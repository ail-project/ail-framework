#!/usr/bin/env python3
"""Record explicit user actions in the AIL audit stream."""

import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from ipaddress import ip_address, ip_network

from flask import has_request_context, request
from redis.exceptions import ResponseError
from redis.utils import str_if_bytes

##################################
# Import Project packages
##################################
from lib import ail_core
from lib.ConfigLoader import ConfigLoader

logger = logging.getLogger(__name__)

config_loader = ConfigLoader()
# Decode one payload at a time. Even XINFO can include a damaged first or last entry.
r_audit = config_loader.get_db_conn('Kvrocks_Audit', decode_responses=False)
r_db = config_loader.get_db_conn('Kvrocks_DB')
ENABLED = config_loader.get_config_boolean('Audit', 'enabled')
ANALYST_ACTIVITY = config_loader.get_config_int('Audit', 'analyst_activity')
RETENTION_DAYS = config_loader.get_config_int('Audit', 'retention_days')
proxy_list = config_loader.cfg.get('Flask', 'trusted_proxies', fallback='')
TRUSTED_PROXIES = tuple(ip_network(value.strip()) for value in proxy_list.split(',') if value.strip())
CATEGORIES = {
    'authentication': config_loader.get_config_boolean('Audit', 'authentication'),
    'administration': config_loader.get_config_boolean('Audit', 'administration'),
    'navigation': config_loader.get_config_boolean('Audit', 'navigation'),
}
config_loader = None

if ANALYST_ACTIVITY not in (0, 1, 2):
    raise ValueError('Audit.analyst_activity must be 0, 1 or 2')
if RETENTION_DAYS < 0:
    raise ValueError('Audit.retention_days must be non-negative')

# Match case-insensitively, including fields nested in lists or settings.
FORBIDDEN_FIELDS = {
    'password', 'password1', 'password2', 'password_hash', 'passwd', 'archive_pass', 'sender_pw',
    'token', 'key', 'apikey', 'authkey', 'otp', 'totp', 'hotp', 'secret',
    'otp_uri', 'hotp_code', 'hotp_codes', 'backup_codes', 'recovery_codes',
    'cookie', 'cookies', 'cookiejar', 'cookiejar_local_storage',
    'storage', 'local_storage', 'localstorage', 'browser_state', 'set_cookie',
    'session', 'session_id', 'sessionid', 'csrf', 'authorization', 'proxy_authorization', 'x_ail_auth', 'headers',
    'webhook', 'webhooks', 'webhook_url', 'webhookurl', 'mails', 'paste_content',
    'translation', 'translations', 'translation_text', 'translated_text', 'translated_content', 'markdown',
}
FORBIDDEN_SUFFIXES = ('_key', '_password', '_secret', '_token')

# These values belong to detailed analyst events only.
DETAIL_FIELDS = {
    'query', 'q', 'search', 'to_search', 'search_query', 'query_string', 'search_terms',
    'tracked', 'to_track', 'filters', 'description',
    'name', 'info', 'tags', 'tag', 'comment', 'content', 'rule', 'blocklist_rule',
    'rule_content', 'blocklist', 'payload', 'body', 'url',
}


def is_enabled(category):
    """Call before collecting optional snapshots or other expensive metadata."""
    if category == 'analyst':
        return ENABLED and ANALYST_ACTIVITY > 0
    return ENABLED and CATEGORIES.get(category, False)


def _parse_ip(value):
    # IPv6 scope IDs can contain arbitrary text and have no meaning outside the host.
    if not isinstance(value, str) or '%' in value:
        return None
    try:
        return ip_address(value.strip())
    except ValueError:
        return None


def _client_ip(ip, request_type):
    explicit = _parse_ip(ip)
    if explicit is not None:
        return str(explicit)
    if request_type == 'cli' or not has_request_context():
        return '127.0.0.1'

    # ProxyFix can replace request.remote_addr even for a direct, untrusted caller.
    original = request.environ.get('werkzeug.proxy_fix.orig', request.environ)
    address = _parse_ip(original.get('REMOTE_ADDR'))
    if address is None:
        return '0.0.0.0'

    # Each trusted proxy vouches only for the hop immediately before it.
    if TRUSTED_PROXIES:
        for value in reversed(request.headers.get('X-Forwarded-For', '').split(',')):
            if not any(address in network for network in TRUSTED_PROXIES):
                break
            forwarded = _parse_ip(value)
            if forwarded is None:
                break
            address = forwarded
    return str(address)


def read_snapshot(snapshot):
    """Keep failures in optional audit reads from blocking the user's action."""
    try:
        return snapshot()
    except Exception as error:
        logger.error('Failed to read audit state (%s)', type(error).__name__)
        return None


def analyst_created(user_id, model, obj):
    """Capture initial state after the application has assigned the object's ID."""
    if is_enabled('analyst') and user_id:
        log('analyst', user_id, model, 'create', obj.uuid, new=read_snapshot(obj.get_audit_state))


def search(user_id, scope, query, *, count=None, filters=None, request_type='web', **metadata):
    """Keep query text and filter values together under the detailed activity policy."""
    if not is_enabled('analyst') or not query:
        return
    data = {'scope': scope, **metadata}
    if count is not None:
        data['nb_results'] = count
    if ANALYST_ACTIVITY == 2:
        data['query'] = query
        if filters:
            data['filters'] = filters
    return log('analyst', user_id, 'search', 'query', data=data, request_type=request_type)


def _clean(value, detailed):
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            field = key.rsplit(':', 1)[-1].strip().lower().replace('-', '_')
            if field in FORBIDDEN_FIELDS or field.endswith(FORBIDDEN_SUFFIXES):
                continue
            if not detailed and field in DETAIL_FIELDS:
                continue
            cleaned[key] = _clean(item, detailed)
        return cleaned
    if isinstance(value, (set, frozenset)):
        value = sorted(value)
    if isinstance(value, (list, tuple)):
        return [_clean(item, detailed) for item in value]
    return value


def _changes(old, new):
    """Keep absent fields distinct from fields explicitly set to null."""
    missing = object()
    fields = {key for key in old.keys() | new.keys() if old.get(key, missing) != new.get(key, missing)}
    fields.difference_update({'timestamp', 'last_change', 'first_seen', 'last_seen', 'objs_stats', 'sparkline'})
    before = {key: old[key] for key in old if key in fields}
    after = {key: new[key] for key in new if key in fields}
    return before, after


def admin_change(user_id, model, action, model_id, snapshot, *, data=None, request_type='web'):
    return change('administration', user_id, model, action, model_id, snapshot, data=data, request_type=request_type)


@contextmanager
def change(category, user_id, model, action, model_id, snapshot, *, data=None, request_type='web'):
    """Capture persisted state around an authorised mutation. Exceptions skip the write."""
    if not is_enabled(category) or (category == 'analyst' and not user_id):
        yield
        return

    # An administrator can move or delete their own account or organisation.
    org_uuid = None
    if category == 'administration':
        org_uuid = read_snapshot(lambda: r_db.hget(f'ail:user:metadata:{user_id}', 'org'))
    old = read_snapshot(snapshot) if action != 'create' else None

    yield

    new = read_snapshot(snapshot) if action != 'delete' else None
    if action not in ('create', 'delete') and (old is None or new is None):
        old = new = None
    log(category, user_id, model, action, model_id, data=data, old=old, new=new, org_uuid=org_uuid, request_type=request_type)


def log(category, user_id, model, action, model_id=None, data=None, old=None, new=None, ip=None, *, request_type='web', org_uuid=None):
    """Append a user action. Return its stream ID or None if skipped or unsuccessful.

    Pass new for creation, old for deletion and both for an edit. user_id is
    the actor. For user administration the affected user goes in model_id.
    """
    if not is_enabled(category) or request_type not in ('web', 'api', 'cli'):
        return None
    if category in ('analyst', 'navigation') and not user_id:
        return None

    try:
        if any(value is not None and not isinstance(value, dict) for value in (data, old, new)):
            raise TypeError('Audit data and snapshots must be dictionaries')
        detailed = category == 'analyst' and ANALYST_ACTIVITY == 2
        metadata = _clean(data or {}, detailed)
        editing = old is not None and new is not None
        before = _clean(old or {}, detailed or editing)
        after = _clean(new or {}, detailed or editing)
        if editing:
            before, after = _changes(before, after)
            # A credential reset can change only fields that must never be collected.
            if not before and not after and not (category == 'administration' and metadata):
                return None
            if not detailed and (before or after):
                metadata['changed_fields'] = sorted(before.keys() | after.keys())
                before = _clean(before, False)
                after = _clean(after, False)

        timestamp = time.time_ns() // 1_000_000
        event = {
            'version': 1,
            'timestamp': timestamp,
            'ail_uuid': ail_core.get_ail_uuid(),
            'ip': _client_ip(ip, request_type),
            'request_type': request_type,
            'model': model,
            'action': action,
        }
        if user_id:
            event['user_id'] = user_id
            if org_uuid is None:
                org_uuid = r_db.hget(f'ail:user:metadata:{user_id}', 'org')
        if org_uuid:
            event['org_uuid'] = org_uuid
        if model_id is not None:
            event['model_id'] = model_id
        if metadata:
            event['data'] = metadata
        if before:
            event['old'] = before
        if after:
            event['new'] = after

        payload = encode_event(event)
        if RETENTION_DAYS:
            cutoff = max(0, timestamp - RETENTION_DAYS * 86_400_000)
            return str_if_bytes(r_audit.xadd('audit:events', {'event': payload}, minid=f'{cutoff}-0', approximate=False))
        return str_if_bytes(r_audit.xadd('audit:events', {'event': payload}))
    except Exception as error:
        # Never put the payload or exception text (possibly containing secrets) in error logs.
        logger.error('Failed to record AIL audit event (%s)', type(error).__name__)
        return None


def encode_event(event):
    return json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def decode_event(stream_id, payload):
    # Enforce the forbidden fields on read as well, including for older entries.
    event = _clean(json.loads(payload), detailed=True)
    if not isinstance(event, dict) or any(field in event and not isinstance(event[field], dict) for field in ('data', 'old', 'new')):
        raise ValueError('Invalid audit event structure')
    event['id'] = stream_id
    return event


def decode_entry(stream_id, fields):
    """Report only the Kvrocks ID. Payloads and decoder errors can contain private data."""
    stream_id = str_if_bytes(stream_id)
    try:
        payload = fields[b'event'] if b'event' in fields else fields['event']
        event = decode_event(stream_id, payload)
        if not all(isinstance(event.get(key), str) and event[key] for key in ('model', 'action')):
            raise ValueError('Missing audit fields')
        if any(isinstance(event.get(key), (dict, list)) for key in ('user_id', 'org_uuid', 'model_id')):
            raise ValueError('Invalid audit identifier')
        return event
    except (KeyError, TypeError, ValueError, RecursionError):
        logger.error('Invalid audit event at stream ID %s', stream_id)
        return None


def _decode_events(entries, skipped_ids=None):
    events = []
    for stream_id, fields in entries:
        event = decode_entry(stream_id, fields)
        if event is not None:
            events.append(event)
        elif skipped_ids is not None:
            skipped_ids.append(str_if_bytes(stream_id))
    return events


def get_events(start='-', end='+', count=100, reverse=False, *, skipped_ids=None):
    """Read an inclusive range of stream IDs, oldest first unless reversed."""
    if reverse:
        entries = r_audit.xrevrange('audit:events', max=end, min=start, count=count)
    else:
        entries = r_audit.xrange('audit:events', min=start, max=end, count=count)
    return _decode_events(entries, skipped_ids)


def read_events(after_id='0-0', count=100, *, skipped_ids=None):
    """Read a batch strictly after a saved stream ID, without blocking."""
    streams = r_audit.xread({'audit:events': after_id}, count=count)
    return _decode_events(streams[0][1], skipped_ids) if streams else []


def count_events():
    return r_audit.xlen('audit:events')


def _stream_info():
    # The stream is created by the first write. XINFO reports a missing key before then.
    try:
        info = r_audit.xinfo_stream('audit:events')
    except ResponseError as error:
        if str(error).lower() != 'no such key':
            raise
        info = {'length': 0, 'first-entry': None, 'last-entry': None}
    return {
        'length': info['length'],
        'first_id': str_if_bytes(info['first-entry'][0]) if info['first-entry'] else None,
        'last_id': str_if_bytes(info['last-entry'][0]) if info['last-entry'] else None,
        'deleted_id': str_if_bytes(info.get('max-deleted-entry-id', '0-0')),
    }


def _stream_id_parts(value):
    """Kvrocks stream IDs are ordered pairs of unsigned 64-bit integers."""
    if not isinstance(value, str) or not re.fullmatch(r'(?:0|[1-9][0-9]{0,19})-(?:0|[1-9][0-9]{0,19})', value):
        return None
    parts = tuple(map(int, value.split('-')))
    if max(parts) >= 2 ** 64:
        return None
    return parts


def api_get_events(admin_id, after='0-0', limit=100):
    cursor = _stream_id_parts(after)
    if cursor is None:
        return {'status': 'error', 'reason': 'Invalid audit cursor'}, 400
    if not re.fullmatch(r'[1-9][0-9]{0,3}', str(limit)) or int(limit) > 1000:
        return {'status': 'error', 'reason': 'Limit must be between 1 and 1000'}, 400

    # Bound this page by the tail before recording the read itself.
    info = _stream_info()
    last_id = info['last_id']
    entries = r_audit.xrange('audit:events', min=f'({after}', max=last_id, count=int(limit)) if last_id else []
    skipped_ids = []
    events = _decode_events(entries, skipped_ids)
    # Advance past every examined entry, even a page containing only damaged records.
    next_cursor = str_if_bytes(entries[-1][0]) if entries else after
    page = {'events': events, 'next_cursor': next_cursor, 'has_more': bool(entries and next_cursor != last_id)}
    if skipped_ids:
        page['skipped_ids'] = skipped_ids
    if cursor < _stream_id_parts(info['deleted_id']):
        page['truncated'] = True

    # A poll that only consumes previous list records must not create another one.
    if any(event.get('model') != 'audit_log' or event.get('action') != 'list' for event in events):
        data = {'first_id': events[0]['id'], 'last_id': events[-1]['id'], 'nb_results': len(events)}
        log('administration', admin_id, 'audit_log', 'list', data=data, request_type='api')
    return page, 200


def api_get_event(admin_id, event_id, *, request_type='api'):
    if _stream_id_parts(event_id) is None:
        return {'status': 'error', 'reason': 'Invalid audit event ID'}, 400
    skipped_ids = []
    events = get_events(start=event_id, end=event_id, count=1, skipped_ids=skipped_ids)
    if skipped_ids:
        return {'status': 'error', 'reason': 'Invalid stored audit event'}, 500
    if not events:
        return {'status': 'error', 'reason': 'Audit event not found'}, 404
    log('administration', admin_id, 'audit_log', 'view', event_id, request_type=request_type)
    return events[0], 200


def api_get_stats():
    info = _stream_info()
    return {
        'ail_uuid': ail_core.get_ail_uuid(),
        'count': info['length'],
        'first_id': info['first_id'],
        'last_id': info['last_id'],
    }, 200


PAGE_SIZE = 50
EXAMINE_LIMIT = 5000
FILTER_FIELDS = {'from', 'to', 'user_id', 'org_uuid', 'model', 'action', 'model_id', 'object_gid', 'ip', 'request_type'}


class InvalidFilter(ValueError):
    """An invalid search parameter that can be explained to the administrator."""


def _date_bound(value):
    try:
        minute = datetime.strptime(value, '%Y-%m-%dT%H:%M').replace(tzinfo=timezone.utc)
    except ValueError:
        raise InvalidFilter('Enter a valid UTC date and time.') from None
    if minute.year < 1970:
        raise InvalidFilter('Choose a date in 1970 or later.')
    return int(minute.timestamp()) * 1000


def _matches(event, criteria):
    for field, expected in criteria.items():
        if field == 'object_gid':
            if event.get('model') in ('object', 'forum', 'forum_crawler', 'forum_crawl_queue') and event.get('model_id') == expected:
                continue
            actual = event.get('data', {}).get('object_gid')
        else:
            actual = event.get(field)
        if actual is None or str(actual) != expected:
            return False
    return True


def browse_events(filters, *, before=None, after=None, newest=None):
    """Return one newest-first window. Cursors refer to examined entries, including nonmatches."""
    if filters.keys() - FILTER_FIELDS:
        raise InvalidFilter('Unknown audit filter.')
    if (before and after) or any(_stream_id_parts(value) is None for value in (before, after, newest) if value is not None):
        raise InvalidFilter('Invalid audit cursor.')
    criteria = dict(filters)
    if 'ip' in criteria:
        address = _parse_ip(criteria['ip'])
        if address is None:
            raise InvalidFilter('Enter an IPv4 or IPv6 address.')
        criteria['ip'] = str(address)
    if 'request_type' in criteria and criteria['request_type'] not in ('web', 'api', 'cli'):
        raise InvalidFilter('Choose Web, API or CLI.')
    start = _date_bound(criteria.pop('from')) if 'from' in criteria else 0
    # "Through" includes the entire selected minute and all its sequence numbers.
    stop = _date_bound(criteria.pop('to')) + 60_000 if 'to' in criteria else None
    if stop is not None and start >= stop:
        raise InvalidFilter('The start time must be before or equal to the end time.')

    # Freeze the upper bound so our own audit entries cannot move earlier pages.
    info = _stream_info()
    if newest is None:
        newest = info['last_id']
    low = f'({after}' if after else f'{start}-0'
    high = f'({before}' if before else newest
    if not before and stop is not None and newest and stop <= _stream_id_parts(newest)[0]:
        high = f'({stop}-0'

    events = []
    examined = 0
    skipped = 0
    first = last = None
    more = False
    while high:
        count = min(100, EXAMINE_LIMIT - examined)
        if after:
            entries = r_audit.xrange('audit:events', min=low, max=high, count=count)
        else:
            entries = r_audit.xrevrange('audit:events', max=high, min=low, count=count)
        if not entries:
            break
        first = first or str_if_bytes(entries[0][0])
        for index, (stream_id, fields) in enumerate(entries):
            last = str_if_bytes(stream_id)
            event = decode_entry(last, fields)
            examined += 1
            if event is None:
                skipped += 1
                continue
            if _matches(event, criteria):
                events.append(event)
                if len(events) == PAGE_SIZE:
                    break
        if after:
            low = f'({last}'
        else:
            high = f'({last}'
        if len(events) == PAGE_SIZE or examined == EXAMINE_LIMIT:
            # Only check for another ID at the boundary. Never filter a 5,001st event.
            more = index + 1 < len(entries) or bool(r_audit.xrange('audit:events', min=low, max=high, count=1))
            break
        if len(entries) < count:
            break

    if after:
        events.reverse()
        older = first
        newer = last if more else None
    else:
        older = last if more else None
        newer = first if before else None
    return {
        'events': events, 'examined': examined, 'skipped': skipped, 'count': info['length'], 'newest': newest,
        'older': older, 'newer': newer,
        'limit_reached': examined == EXAMINE_LIMIT and more,
    }
