"""Public datasets. Only Dataset is an AIL object. Entries describe occurrences in its inventory."""

##################################
# Import External packages
##################################
import re
import time
from dataclasses import dataclass

from flask import url_for

##################################
# Import Project packages
##################################
from lib import ail_core, correlations_engine
from lib.ConfigLoader import ConfigLoader
from lib.objects.abstract_object import AbstractObject, r_object
from packages import Date

baseurl = ConfigLoader().get_config_str('Notifications', 'ail_domain')
ENTRY_COUNTERS = {'file': 'files', 'directory': 'directories', 'archive': 'archives'}
FILE_TYPES = ('item', 'image', 'pdf')
INVENTORY_TYPES = {'file': 'All files', 'item': 'Items', 'image': 'Images', 'pdf': 'PDFs', 'unlinked': 'Unlinked files', 'archive': 'Archives', 'directory': 'Directories'}
FINDING_TYPES = ('mail', 'domain', 'ip', 'cve', 'cryptocurrency', 'username', 'pgp')
PAGE_LIMIT = 500


def _uuid(value):
    """Only canonical UUIDv4 strings may be used as parts of dataset keys."""
    value = str(value)
    if not ail_core.is_valid_uuid_v4(value, canonical=True):
        raise ValueError('Invalid UUID')
    return value


def _name(value):
    value = value.strip()
    if not value or len(value) > 200:
        raise ValueError('Enter a dataset name of 1 to 200 characters.')
    return value


def _entry_meta(entry_uuid, fields, created):
    if fields and created is not None:
        return dict(fields, uuid=entry_uuid, created=int(created))


def _breadcrumbs(dataset_uuid, entry_ids, submission=None, *, full_path=False):
    """Fetch shared ancestors once per page, one pipeline per level."""
    pending = set(entry_ids) - {'root'}
    ancestors = {}
    while pending:
        with r_object.pipeline(transaction=False) as pipe:
            for eid in pending:
                pipe.hmget(f'dataset:entry:{dataset_uuid}:{eid}', 'name', 'parent')
            ancestors.update(zip(pending, pipe.execute()))
        pending = {ancestors[eid][1] for eid in pending} - ancestors.keys() - {None, 'root'}

    if submission:
        index = f'dataset:submission:entries:{dataset_uuid}:{submission}'
        with r_object.pipeline(transaction=False) as pipe:
            for eid in ancestors:
                pipe.zscore(index, eid)
            members = {eid for eid, score in zip(ancestors, pipe.execute()) if score is not None}
    paths = {}
    for eid in entry_ids:
        parts = []
        current = eid
        while current and current != 'root':
            if submission and current not in members and not full_path:
                break
            name, parent = ancestors[current]
            parts.append({'uuid': current, 'name': name or '[Removed]'})
            if submission and current in members:
                parts[-1]['submission'] = submission
            current = parent
        paths[eid] = list(reversed(parts)) if current else None
    return paths


def _matches_entry(row, query, digest, kind):
    if not row['name']:  # Retain removed ancestors in paths only.
        return False
    if kind:
        entry_kind = row['type']
        if entry_kind == 'file' and kind != 'file':
            entry_kind = row.get('object', 'unlinked').partition(':')[0]
        if entry_kind != kind:
            return False
    if digest:
        return row.get('sha256') == digest
    return query in row['name'].casefold()


@dataclass(frozen=True)
class DatasetEntry:
    """An inventory handle. The same object may occur under many different parents."""

    dataset_uuid: str
    uuid: str

    def __post_init__(self):
        object.__setattr__(self, 'dataset_uuid', _uuid(self.dataset_uuid))
        object.__setattr__(self, 'uuid', _uuid(self.uuid))

    def exists(self):
        return bool(r_object.exists(f'dataset:entry:{self.dataset_uuid}:{self.uuid}'))

    def get_meta(self):
        with r_object.pipeline() as pipe:
            pipe.hgetall(f'dataset:entry:{self.dataset_uuid}:{self.uuid}')
            pipe.zscore(f'dataset:entries:{self.dataset_uuid}', self.uuid)
            return _entry_meta(self.uuid, *pipe.execute())

    def get_parent(self):
        parent = r_object.hget(f'dataset:entry:{self.dataset_uuid}:{self.uuid}', 'parent')
        if parent and parent != 'root':
            return DatasetEntry(self.dataset_uuid, parent)

    def get_children(self, page=1, nb=50):
        return Dataset(self.dataset_uuid).get_children(self.uuid, page, nb)

    def get_breadcrumbs(self, submission=None):
        if submission:
            submission = _uuid(submission)
        return _breadcrumbs(self.dataset_uuid, {self.uuid}, submission)[self.uuid]

    def get_path(self):
        parts = self.get_breadcrumbs()
        if parts:
            return '/'.join(part['name'] for part in parts)

    def get_object(self):
        from lib.objects import ail_objects

        gid = r_object.hget(f'dataset:entry:{self.dataset_uuid}:{self.uuid}', 'object')
        if gid:
            return ail_objects.get_obj_from_global_id(gid)


class Dataset(AbstractObject):

    def __init__(self, dataset_uuid):
        # The object registry also constructs an empty instance to look up its icon.
        super().__init__('dataset', str(dataset_uuid))

    def exists(self):
        return bool(self.id and r_object.zscore('dataset:all', self.id) is not None)

    def is_deleting(self):
        return self._exists_field('deleting')

    def create(self, name, creator, description=''):
        _uuid(self.id)
        if not creator:
            raise ValueError('A dataset needs a creator.')
        created = int(time.time())
        fields = {'name': _name(name), 'creator': creator, 'description': description or '', 'created': created, 'updated': created}

        def insert(pipe):
            if pipe.exists(f'meta:dataset:{self.id}'):
                raise ValueError('Dataset already exists.')
            pipe.multi()
            pipe.hset(f'meta:dataset:{self.id}', mapping=fields)
            pipe.zadd('dataset:all', {self.id: created})

        r_object.transaction(insert, f'meta:dataset:{self.id}')
        return self

    def _write(self, change, *, missing_ok=False):
        """Serialize changes for a validated dataset ID. Retry all dependent reads on conflicts."""
        key = f'meta:dataset:{self.id}'

        def update(pipe):
            updated, deleting = pipe.hmget(key, 'updated', 'deleting')
            if not updated or deleting:
                if missing_ok:
                    return None
                raise ValueError('Dataset is missing or being deleted.')
            now = max(int(updated), int(time.time()))
            result = change(pipe, now)
            if result is not None:
                pipe.hset(key, 'updated', now)
            return result

        return r_object.transaction(update, key, value_from_callable=True)

    def get_name(self):
        return self._get_field('name')

    def get_description(self):
        return self._get_field('description')

    def get_audit_state(self):
        name, description = r_object.hmget(f'meta:dataset:{self.id}', 'name', 'description')
        return {'name': name, 'description': description}

    def get_creator(self):
        return self._get_field('creator')

    def get_created(self):
        return int(self._get_field('created') or 0)

    def get_updated(self):
        return int(self._get_field('updated') or 0)

    def _edit(self, **fields):
        _uuid(self.id)

        def update(pipe, now):
            pipe.multi()
            pipe.hset(f'meta:dataset:{self.id}', mapping=fields)
            return True

        self._write(update)

    def edit(self, name, description):
        self._edit(name=_name(name), description=description or '')

    def set_name(self, name):
        self._edit(name=_name(name))

    def set_description(self, description):
        self._edit(description=description or '')

    # User-facing operations use the authenticated AIL user. Workers operate on the model directly.
    def can_add(self, user_id):
        return bool(user_id)

    def can_edit(self, user_id):
        return bool(user_id)

    def can_remove(self, user_id):
        return bool(user_id and (user_id == self.get_creator() or self.can_delete(user_id)))

    def can_delete(self, user_id):
        from lib import ail_users

        return bool(user_id and ail_users.is_in_role(user_id, 'admin'))

    def get_meta(self, options=(), flask_context=False):
        meta = self.get_default_meta(tags='tags' in options, link='link' in options, options=options, flask_context=flask_context)
        fields = r_object.hgetall(f'meta:dataset:{self.id}')
        if 'created' in fields:
            meta.update(name=fields['name'], description=fields['description'], creator=fields['creator'],
                        created=int(fields['created']), updated=int(fields['updated']))
        if 'stats' in options:
            meta['stats'] = self.get_stats()
        return meta

    def get_content(self, r_type='str'):
        # The dataset has no file payload, including when downloading an investigation.
        return None

    def get_misp_object(self):
        return None

    def get_svg_icon(self):
        return {'style': 'fas', 'icon': '\uf1c0', 'color': '#2A9DAD', 'radius': 5}

    def get_link(self, flask_context=False):
        if flask_context:
            return url_for('objects_browse.dataset', dataset_id=self.id)
        return f'{baseurl}/objects/dataset/{self.id}'

    def get_stats(self):
        with r_object.pipeline() as pipe:
            pipe.hgetall(f'dataset:stats:{self.id}')
            pipe.zcard(f'dataset:entries:{self.id}')
            pipe.zcard(f'dataset:objects:{self.id}')
            pipe.hlen(f'dataset:hashes:{self.id}')
            pipe.zcard(f'dataset:submissions:{self.id}')
            counters, entries, objects, unique, submissions = pipe.execute()
        stats = {field: int(counters.get(field, 0)) for field in (*ENTRY_COUNTERS.values(), 'hashed')}
        for kind in FILE_TYPES:
            stats[f'type:{kind}'] = int(counters.get(f'type:{kind}', 0))
        stats['unlinked'] = stats['files'] - sum(stats[f'type:{kind}'] for kind in FILE_TYPES)
        stats.update(entries=entries, objects=objects, unique=unique, duplicates=stats['hashed'] - unique, submissions=submissions)
        return stats

    def get_entry(self, entry_uuid):
        entry = DatasetEntry(self.id, entry_uuid)
        if entry.exists():
            return entry

    def _list_entries(self, index, page, nb):
        return self._entry_range(index, *ail_core.get_pagination_range(page, nb, max_nb=PAGE_LIMIT))

    def _entry_range(self, index, start, end):
        rows = r_object.zrange(index, start, end, withscores=True)
        return self._entry_rows(rows)

    def _entry_rows(self, rows):
        with r_object.pipeline(transaction=False) as pipe:
            for entry_id, _ in rows:
                pipe.hgetall(f'dataset:entry:{self.id}:{entry_id}')
            return [_entry_meta(e, data, created) for (e, created), data in zip(rows, pipe.execute()) if data]

    def get_entries(self, page=1, nb=50):
        return self._list_entries(f'dataset:entries:{self.id}', page, nb)

    def get_children(self, parent=None, page=1, nb=50):
        parent = 'root' if parent in (None, 'root') else _uuid(parent)
        return self._list_entries(f'dataset:children:{self.id}:{parent}', page, nb)

    def get_objects(self, page=1, nb=50):
        start, end = ail_core.get_pagination_range(page, nb, max_nb=PAGE_LIMIT)
        return r_object.zrevrange(f'dataset:objects:{self.id}', start, end, withscores=True, score_cast_func=int)

    def get_object_count(self, obj_global_id):
        return int(r_object.zscore(f'dataset:objects:{self.id}', obj_global_id) or 0)

    def get_finding_counts(self):
        """Return distinct counts only. Multiple files can contain the same finding."""
        findings = {kind: set() for kind in FINDING_TYPES}
        page = 1
        while rows := self.get_objects(page, PAGE_LIMIT):
            sources = {gid for gid, _ in rows}
            images = [gid.split(':', 2)[2] for gid in sources if gid.startswith('image::')]
            pdfs = [gid for gid in sources if gid.startswith('pdf::')]
            with r_object.pipeline(transaction=False) as pipe:
                for image_id in images:
                    pipe.exists(f'ocr:{image_id}')
                for pdf in pdfs:
                    pipe.smembers(f'child:{pdf}')
                results = iter(pipe.execute())
            for image_id in images:
                if next(results):
                    sources.add(f'ocr::{image_id}')
            for pdf in pdfs:
                digest = pdf.split(':', 2)[2]
                sources.update(gid for gid in next(results) if gid.startswith('item::pdf/') and gid.endswith(f'/{digest}.gz'))
            for kind, members in correlations_engine.get_correlations_union(sources, FINDING_TYPES).items():
                findings[kind].update(members)
            page += 1
        return {kind: len(members) for kind, members in findings.items()}

    def get_object_occurrences(self, obj_global_id, page=1, nb=50):
        start, end = ail_core.get_pagination_range(page, nb, max_nb=PAGE_LIMIT)
        refs = r_object.zrangebylex(f'dataset:refs:{obj_global_id}', f'[{self.id}:', f'[{self.id}:~', start, end - start + 1)
        return [DatasetEntry(self.id, ref.split(':', 1)[1]) for ref in refs]

    def get_item_id(self, sha256):
        return r_object.hget(f'dataset:items:{self.id}', sha256)

    def get_hash_count(self, sha256):
        return int(r_object.hget(f'dataset:hashes:{self.id}', sha256) or 0)

    def add_submission(self, submission_uuid, total=None):
        """Start a public import record, independent of the private submit:job receipt."""
        _uuid(self.id)
        submission_uuid = _uuid(submission_uuid)

        def register(pipe, now):
            pipe.multi()
            pipe.zadd(f'dataset:submissions:{self.id}', {submission_uuid: now}, nx=True)
            pipe.hsetnx(f'dataset:submission:{self.id}:{submission_uuid}', 'created', now)
            if total is not None:
                pipe.hsetnx(f'dataset:submission:{self.id}:{submission_uuid}', 'total', total)
                pipe.hsetnx(f'dataset:submission:{self.id}:{submission_uuid}', 'status', 'Analyzing')
            return submission_uuid

        return self._write(register)

    def finish_submission(self, submission_uuid, failed, file_errors=0):
        """Publish the outcome without copying the owner or private error messages."""
        _uuid(self.id)
        key = f'dataset:submission:{self.id}:{_uuid(submission_uuid)}'

        def finish(pipe, now):
            if not pipe.exists(key):
                return None
            pipe.multi()
            pipe.hset(key, mapping={'status': 'Failed' if failed else 'Ready', 'file_errors': int(file_errors)})
            return True

        return self._write(finish, missing_ok=True)

    def get_submissions(self, page=1, nb=50):
        start, end = ail_core.get_pagination_range(page, nb, max_nb=PAGE_LIMIT)
        submissions = r_object.zrevrange(f'dataset:submissions:{self.id}', start, end)
        with r_object.pipeline(transaction=False) as pipe:
            for sid in submissions:
                pipe.hgetall(f'dataset:submission:{self.id}:{sid}')
                pipe.zcard(f'dataset:submission:entries:{self.id}:{sid}')
            rows = pipe.execute()
        return [{'uuid': sid, 'created': int(data['created']), 'imported': int(data.get('imported', 0)), 'entries': count,
                 'total': int(data.get('total', 0)), 'status': data.get('status', 'Imported'), 'file_errors': int(data.get('file_errors', 0))}
                for sid, data, count in zip(submissions, rows[::2], rows[1::2]) if data]

    def get_submission_entries(self, submission_uuid, page=1, nb=50):
        return self._list_entries(f'dataset:submission:entries:{self.id}:{_uuid(submission_uuid)}', page, nb)

    def has_submission_entry(self, submission_uuid, entry_uuid):
        return r_object.zscore(f'dataset:submission:entries:{self.id}:{_uuid(submission_uuid)}', _uuid(entry_uuid)) is not None

    def _submission_level(self, submission, parent, page, nb):
        """Show only direct children in this import, including imports under older entries."""
        index = f'dataset:submission:entries:{self.id}:{submission}'
        start, end = ail_core.get_pagination_range(page, nb, max_nb=PAGE_LIMIT)
        if parent:
            parent = _uuid(parent)
            if r_object.zscore(index, parent) is None:
                raise ValueError('Entry is outside this submission.')
            # Both sorted sets use the entry creation time as their score.
            children = f'dataset:children:{self.id}:{parent}'
            entries = r_object.zinter([children, index], aggregate='MIN', withscores=True)
            return self._entry_rows(entries[start:end + 1]), len(entries)

        # A submission root has no parent in this import. This also covers
        # later additions and children of removed entries. Page after filtering.
        visible = []
        total = 0
        for offset in range(0, r_object.zcard(index), PAGE_LIMIT):
            batch = r_object.zrange(index, offset, offset + PAGE_LIMIT - 1, withscores=True)
            with r_object.pipeline(transaction=False) as pipe:
                for eid, _ in batch:
                    pipe.hget(f'dataset:entry:{self.id}:{eid}', 'parent')
                parents = pipe.execute()
                candidates = set(parents) - {'root', None}
                for pid in candidates:
                    pipe.zscore(index, pid)
                nested = {pid for pid, score in zip(candidates, pipe.execute()) if score is not None}
            for member, pid in zip(batch, parents):
                if pid and pid not in nested:
                    if start <= total <= end:
                        visible.append(member)
                    total += 1
        return self._entry_rows(visible), total

    def get_inventory(self, parent=None, submission=None, page=1, nb=50):
        """Page the direct children at one level of a dataset or submission."""
        if submission:
            submission = _uuid(submission)
            rows, total = self._submission_level(submission, parent, page, nb)
            self._inventory_details(rows, paths=False, submission=submission)
            return rows, total
        parent = _uuid(parent) if parent else 'root'
        index = f'dataset:children:{self.id}:{parent}'
        rows = self._list_entries(index, page, nb)
        total = self._inventory_details(rows, paths=False, index=index)
        return rows, total

    def _inventory_details(self, rows, *, paths, index=None, submission=None):
        if paths:
            parents = _breadcrumbs(self.id, {row['parent'] for row in rows}, submission, full_path=True)
            for row in rows:
                row['breadcrumbs'] = parents[row['parent']]
        files = [row for row in rows if row['type'] == 'file' and row.get('sha256') and 'copies' not in row]
        with r_object.pipeline(transaction=False) as pipe:
            if index:
                pipe.zcard(index)
            if files:
                pipe.hmget(f'dataset:hashes:{self.id}', [row['sha256'] for row in files])
            for row in rows:
                children = f"dataset:children:{self.id}:{row['uuid']}"
                if submission:
                    pipe.zintercard(2, [children, f'dataset:submission:entries:{self.id}:{submission}'])
                else:
                    pipe.zcard(children)
            results = iter(pipe.execute())
        total = next(results) if index else None
        if files:
            for row, count in zip(files, next(results)):
                row['copies'] = int(count or 0)
        for row, children in zip(rows, results):
            row['children'] = children
        return total

    def _duplicates(self, rows):
        files = [row for row in rows if row['type'] == 'file' and row.get('sha256')]
        if not files:
            return []
        hashes = list(dict.fromkeys(row['sha256'] for row in files))
        counts = dict(zip(hashes, r_object.hmget(f'dataset:hashes:{self.id}', hashes)))
        for row in files:
            row['copies'] = int(counts[row['sha256']] or 0)
        return [row for row in files if row['copies'] > 1]

    def search_inventory(self, *, query='', kind='', duplicates=False, submission=None, after=None, before=None, nb=50):
        """Return one page and navigation flags, seeking from an occurrence in the ordered inventory."""
        if (after and before) or (kind and kind not in INVENTORY_TYPES):
            raise ValueError('Invalid inventory filters.')
        if submission:
            submission = _uuid(submission)
            index = f'dataset:submission:entries:{self.id}:{submission}'
        else:
            index = f'dataset:entries:{self.id}'
        query = query.strip().casefold()
        digest = query if re.fullmatch('[a-f0-9]{64}', query) else None
        _, nb = ail_core.validate_pagination(1, nb, max_nb=PAGE_LIMIT)
        start, stop = 0, r_object.zcard(index)
        if after or before:
            rank = r_object.zrank(index, _uuid(after or before))
            if rank is None:
                return [], False, False
            if after:
                start = rank + 1
            else:
                stop = rank

        # One extra match tells us whether another page exists. Avoid counting
        # the entire inventory or revisiting earlier pages for common filters.
        matches = []
        while start < stop and len(matches) <= nb:
            if before:
                lower = max(start, stop - PAGE_LIMIT)
                batch = self._entry_range(index, lower, stop - 1)
                batch.reverse()
                stop = lower
            else:
                upper = min(start + PAGE_LIMIT, stop)
                batch = self._entry_range(index, start, upper - 1)
                start = upper
            candidates = [row for row in batch if _matches_entry(row, query, digest, kind)]
            matches.extend(self._duplicates(candidates) if duplicates else candidates)

        rows = matches[:nb]
        if not rows:
            return [], False, False
        if before:
            rows.reverse()
        self._inventory_details(rows, paths=True, submission=submission)
        more = len(matches) > nb
        if before:
            return rows, more, True
        return rows, bool(after), more

    def add_entry(self, submission_uuid, name, entry_type, parent=None, *, sha256=None, obj=None, entry_uuid=None):
        """Record one occurrence. Reuse entry_uuid on retries, even for repeated filenames."""
        sid = _uuid(submission_uuid)
        entry = DatasetEntry(self.id, entry_uuid if entry_uuid is not None else ail_core.generate_uuid())
        parent = 'root' if parent in (None, 'root') else _uuid(parent)
        if entry_type not in ENTRY_COUNTERS:
            raise ValueError('Invalid entry type.')
        if not name or name in ('.', '..') or any(c in name for c in ('/', '\\', '\x00')):
            raise ValueError('Expected a single filename.')
        fields = {'name': name, 'parent': parent, 'type': entry_type}

        def insert(pipe, now):
            key = f'dataset:entry:{self.id}:{entry.uuid}'
            current = pipe.hgetall(key)
            if current:
                if any(current[k] != value for k, value in fields.items()) or pipe.zscore(f'dataset:submission:entries:{self.id}:{sid}', entry.uuid) is None:
                    raise ValueError('Entry already exists with different provenance.')
            elif parent != 'root' and not pipe.hget(f'dataset:entry:{self.id}:{parent}', 'name'):
                raise ValueError('Missing parent in this dataset.')
            self._bind(pipe, entry.uuid, current or fields, sha256, obj)
            if not current:
                pipe.hset(key, mapping=fields)
                pipe.zadd(f'dataset:entries:{self.id}', {entry.uuid: now})
                pipe.zadd(f'dataset:children:{self.id}:{parent}', {entry.uuid: now})
                pipe.zadd(f'dataset:submissions:{self.id}', {sid: now}, nx=True)
                pipe.hsetnx(f'dataset:submission:{self.id}:{sid}', 'created', now)
                pipe.hincrby(f'dataset:submission:{self.id}:{sid}', 'imported', 1)
                pipe.zadd(f'dataset:submission:entries:{self.id}:{sid}', {entry.uuid: now})
                pipe.hincrby(f'dataset:stats:{self.id}', ENTRY_COUNTERS[entry_type], 1)
            return entry

        return self._write(insert)

    def complete_entry(self, entry_uuid, *, sha256=None, obj=None):
        """Supply a digest and/or the resulting AIL object after discovery."""
        entry = DatasetEntry(self.id, entry_uuid)

        def complete(pipe, now):
            current = pipe.hgetall(f'dataset:entry:{self.id}:{entry.uuid}')
            if not current:
                raise ValueError('Unknown dataset entry.')
            self._bind(pipe, entry.uuid, current, sha256, obj)
            return entry

        return self._write(complete)

    def _bind(self, pipe, entry_uuid, fields, digest, obj):
        """Validate before MULTI. Only newly supplied fields contribute to the counters."""
        if digest is not None:
            if fields['type'] == 'directory' or not re.fullmatch('[a-f0-9]{64}', digest):
                raise ValueError('Invalid SHA-256 for this entry.')
            if 'sha256' in fields and digest != fields['sha256']:
                raise ValueError('Cannot change entry content.')
        digest = digest or fields.get('sha256')
        gid = fields.get('object')
        if obj is not None:
            if fields['type'] != 'file' or obj.type not in FILE_TYPES or obj.subtype:
                raise ValueError('Expected a supported file object.')
            if obj.type in ('pdf', 'image'):
                if (digest and obj.id != digest) or not re.fullmatch('[a-f0-9]{64}', obj.id):
                    raise ValueError('Object does not match the SHA-256.')
                digest = obj.id
            if gid and gid != obj.get_global_id():
                raise ValueError('Cannot replace the linked object.')
            gid = obj.get_global_id()
            if not obj.exists():
                raise ValueError('The linked object must exist.')

        if gid and gid.startswith('item::') and 'object' not in fields:
            if not digest:
                raise ValueError('Linking an Item requires the SHA-256 of the original file.')
            item_id = pipe.hget(f'dataset:items:{self.id}', digest)
            if item_id and gid != f'item::{item_id}':
                raise ValueError('Use the existing dataset Item for this SHA-256.')
            if not item_id and pipe.zscore(f'dataset:objects:{self.id}', gid) is not None:
                raise ValueError('This Item is already linked to a different SHA-256.')

        pipe.multi()
        key = f'dataset:entry:{self.id}:{entry_uuid}'
        if digest and 'sha256' not in fields:
            pipe.hset(key, 'sha256', digest)
            if fields['type'] == 'file':
                pipe.hincrby(f'dataset:hashes:{self.id}', digest, 1)
                pipe.hincrby(f'dataset:stats:{self.id}', 'hashed', 1)
        if gid and 'object' not in fields:
            pipe.hset(key, 'object', gid)
            pipe.zincrby(f'dataset:objects:{self.id}', 1, gid)
            pipe.zadd(f'dataset:refs:{gid}', {f'{self.id}:{entry_uuid}': 0})
            pipe.hincrby(f'dataset:stats:{self.id}', f'type:{obj.type}', 1)
            if obj.type == 'item':
                pipe.hset(f'dataset:items:{self.id}', digest, obj.id)

    def _find_submission(self, entry_uuid):
        # Entries deliberately store no submission ID. Probe the maintained import
        # indexes in bounded batches only on individual removal, never on listing.
        created = r_object.zscore(f'dataset:entries:{self.id}', entry_uuid)
        if created is None:
            return None
        start = 0
        while True:
            batch = r_object.zrevrangebyscore(f'dataset:submissions:{self.id}', created, '-inf', start=start, num=PAGE_LIMIT)
            with r_object.pipeline(transaction=False) as pipe:
                for sid in batch:
                    pipe.zscore(f'dataset:submission:entries:{self.id}:{sid}', entry_uuid)
                for sid, score in zip(batch, pipe.execute()):
                    if score is not None:
                        return sid
            if len(batch) < PAGE_LIMIT:
                return None
            start += PAGE_LIMIT

    def _empty_ancestors(self, pipe, parent):
        """Find placeholders that will become empty when removing their only child."""
        ancestors = []
        while parent != 'root':
            name, grandparent = pipe.hmget(f'dataset:entry:{self.id}:{parent}', 'name', 'parent')
            if name != '' or pipe.zcard(f'dataset:children:{self.id}:{parent}') != 1:
                break
            ancestors.append((parent, grandparent))
            parent = grandparent
        return ancestors

    def remove_entry(self, entry_uuid, *, expected_object=None):
        """Remove an occurrence, preserving any children under an anonymous directory."""
        _uuid(self.id)
        entry_uuid = _uuid(entry_uuid)
        key = f'dataset:entry:{self.id}:{entry_uuid}'

        def remove(pipe, now):
            fields = pipe.hgetall(key)
            if not fields or (expected_object and fields.get('object') != expected_object):
                return None
            parent = fields['parent']
            has_children = pipe.zcard(f'dataset:children:{self.id}:{entry_uuid}')
            if has_children and not fields['name']:
                return None
            if not has_children:
                ancestors = self._empty_ancestors(pipe, parent)
            sid = self._find_submission(entry_uuid)
            gid = fields.get('object')
            digest = fields.get('sha256') if fields['type'] == 'file' else None
            if gid:
                last_object = pipe.zscore(f'dataset:objects:{self.id}', gid) == 1
            if digest:
                last_hash = pipe.hget(f'dataset:hashes:{self.id}', digest) == '1'
            pipe.multi()
            if sid:
                pipe.zrem(f'dataset:submission:entries:{self.id}:{sid}', entry_uuid)
            pipe.hincrby(f'dataset:stats:{self.id}', ENTRY_COUNTERS[fields['type']], -1)
            if gid:
                pipe.zrem(f'dataset:refs:{gid}', f'{self.id}:{entry_uuid}')
                kind = gid.split(':', 1)[0]
                pipe.hincrby(f'dataset:stats:{self.id}', f'type:{kind}', -1)
                if last_object:
                    pipe.zrem(f'dataset:objects:{self.id}', gid)
                    if kind == 'item' and digest:
                        pipe.hdel(f'dataset:items:{self.id}', digest)
                else:
                    pipe.zincrby(f'dataset:objects:{self.id}', -1, gid)
            if digest:
                pipe.hincrby(f'dataset:stats:{self.id}', 'hashed', -1)
                if last_hash:
                    pipe.hdel(f'dataset:hashes:{self.id}', digest)
                else:
                    pipe.hincrby(f'dataset:hashes:{self.id}', digest, -1)

            pipe.delete(key)
            if has_children:
                # An empty name is reserved for a removed ancestor. No object or digest survives.
                pipe.hset(key, mapping={'type': 'directory', 'parent': parent, 'name': ''})
                pipe.hincrby(f'dataset:stats:{self.id}', 'directories', 1)
            else:
                for eid, pid in [(entry_uuid, parent), *ancestors]:
                    pipe.zrem(f'dataset:children:{self.id}:{pid}', eid)
                    pipe.zrem(f'dataset:entries:{self.id}', eid)
                if ancestors:
                    pipe.delete(*(f'dataset:entry:{self.id}:{eid}' for eid, _ in ancestors))
                    pipe.hincrby(f'dataset:stats:{self.id}', 'directories', -len(ancestors))
            return True

        return bool(self._write(remove, missing_ok=True))

    def delete(self):
        """Drain a closed inventory in restartable batches, leaving the AIL objects intact."""
        _uuid(self.id)
        key = f'meta:dataset:{self.id}'

        def close(pipe):
            if not pipe.exists(key):
                return False
            pipe.multi()
            pipe.hset(key, 'deleting', 1)
            pipe.zrem('dataset:all', self.id)
            return True

        if not r_object.transaction(close, key, value_from_callable=True):
            return False

        while entries := self.get_entries(nb=PAGE_LIMIT):
            with r_object.pipeline() as pipe:
                for entry in entries:
                    eid = entry['uuid']
                    if 'object' in entry:
                        pipe.zrem(f"dataset:refs:{entry['object']}", f'{self.id}:{eid}')
                    pipe.delete(f'dataset:entry:{self.id}:{eid}', f'dataset:children:{self.id}:{eid}')
                pipe.zrem(f'dataset:entries:{self.id}', *(entry['uuid'] for entry in entries))
                pipe.execute()

        while submissions := r_object.zrange(f'dataset:submissions:{self.id}', 0, PAGE_LIMIT - 1):
            with r_object.pipeline() as pipe:
                for sid in submissions:
                    pipe.delete(f'dataset:submission:{self.id}:{sid}', f'dataset:submission:entries:{self.id}:{sid}')
                pipe.zrem(f'dataset:submissions:{self.id}', *submissions)
                pipe.execute()

        self._delete_object(meta=False)
        r_object.delete(key, f'dataset:children:{self.id}:root', f'dataset:stats:{self.id}', f'dataset:objects:{self.id}',
                        f'dataset:hashes:{self.id}', f'dataset:items:{self.id}')
        return True


def create(name, creator, description=''):
    return Dataset(ail_core.generate_uuid()).create(name, creator, description)


class Datasets:
    """Datasets are listed by creation time, independent of object sightings."""

    type = 'dataset'
    obj_class = Dataset

    def get_name(self):
        return 'Datasets'

    def get_icon(self):
        return {'fa': 'fas', 'icon': 'database'}

    def get_link(self, flask_context=False):
        if flask_context:
            return url_for('objects_browse.datasets')
        return f'{baseurl}/objects/datasets'

    def get_nb(self):
        return r_object.zcard('dataset:all')

    def get_nb_by_date(self, date):
        date = str(date)
        return r_object.zcount('dataset:all', Date.convert_str_date_to_epoch(date), Date.convert_str_date_to_epoch_end(date))

    def get_nb_sightings_by_date(self, date):
        return self.get_nb_by_date(date)

    def get_ids(self, page=1, nb=50):
        return r_object.zrevrange('dataset:all', *ail_core.get_pagination_range(page, nb, max_nb=PAGE_LIMIT))
