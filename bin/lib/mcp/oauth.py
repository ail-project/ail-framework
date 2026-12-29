#!/usr/bin/env python3
# -*-coding:UTF-8 -*

"""
OAuth 2.1 Authorization Server for the AIL MCP endpoint.

- Public clients only (token_endpoint_auth_method=none) with mandatory PKCE (S256)
- Client registration: Client ID Metadata Documents (CIMD) and Dynamic Client Registration (RFC 7591)
- Access tokens: opaque, stored hashed in Redis_Cache with TTL, audience-bound (RFC 8707)
- Refresh tokens: opaque, stored hashed in Kvrocks, rotated at each use (reuse revokes the grant)
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time

from urllib.parse import urlsplit, urlencode, urlunsplit, parse_qsl

import requests

sys.path.append(os.environ['AIL_BIN'])
##################################
# Import Project packages
##################################
from lib.ConfigLoader import ConfigLoader
from lib.mcp import config
from lib import outbound_http

config_loader = ConfigLoader()
r_serv_db = config_loader.get_db_conn("Kvrocks_DB")
r_cache = config_loader.get_redis_conn("Redis_Cache")
config_loader = None

CODE_CHALLENGE_REGEX = re.compile(r'^[A-Za-z0-9_-]{43,128}$')
CODE_VERIFIER_REGEX = re.compile(r'^[A-Za-z0-9._~-]{43,128}$')
FORBIDDEN_REDIRECT_SCHEMES = {'javascript', 'data', 'file', 'vbscript', 'about', 'blob', 'ftp', 'ws', 'wss'}
LOOPBACK_HOSTS = {'localhost', '127.0.0.1', '::1'}
TXN_TTL = 600
PAT_PREFIX = 'ailmcp_'
PAT_DAYS = (7, 30, 90, 365, 0)
PAT_MAX_GRANTS_PER_USER = 40
CIMD_TTL = 3600
CIMD_MAX_BYTES = 65536
DCR_RATE_LIMIT = 20


class OAuthError(Exception):
    def __init__(self, error, description='', status=400):
        super().__init__(error)
        self.error = error
        self.description = description
        self.status = status

    def to_dict(self):
        error = {'error': self.error}
        if self.description:
            error['error_description'] = self.description
        return error


class AuthorizeError(OAuthError):
    """Authorization request error. redirect=False when client_id/redirect_uri can not be trusted."""
    def __init__(self, error, description='', redirect=True, redirect_uri=None, state=None):
        super().__init__(error, description)
        self.redirect = redirect
        self.redirect_uri = redirect_uri
        self.state = state


def _pop(key):
    """Atomic get + delete (Redis 5 compatible, GETDEL needs Redis 6.2)."""
    pipeline = r_cache.pipeline(transaction=True)
    pipeline.get(key)
    pipeline.delete(key)
    return pipeline.execute()[0]

def hash_value(value):
    return hashlib.sha256(value.encode()).hexdigest()

def _now():
    return int(time.time())

#### SCOPES ####

def normalize_scopes(scope, default=True):
    if isinstance(scope, str):
        scope = scope.split()
    scopes = [s for s in (scope or []) if s in config.SCOPES]
    scopes = list(dict.fromkeys(scopes))
    if not scopes and default:
        return list(config.DEFAULT_SCOPES)
    return scopes

def get_role_scopes(role):
    """Scopes that a role may hold. user_no_api has no API/MCP access."""
    if role == 'admin':
        return [config.SCOPE_READ, config.SCOPE_WRITE, config.SCOPE_DELETE, config.SCOPE_ADMIN]
    if role in ('user', 'org_admin'):
        return [config.SCOPE_READ, config.SCOPE_WRITE, config.SCOPE_DELETE]
    if role == 'read_only':
        return [config.SCOPE_READ]
    return []

#### CLIENTS ####

def is_cimd_client_id(client_id):
    parsed = urlsplit(client_id)
    return parsed.scheme == 'https' and bool(parsed.hostname) and parsed.path not in ('', '/') and not parsed.fragment

def is_valid_redirect_uri(uri):
    if not isinstance(uri, str) or len(uri) > 2000 or any(ord(c) < 33 or ord(c) == 127 for c in uri):
        return False
    try:
        parsed = urlsplit(uri)
        parsed.port
    except ValueError:
        return False
    if parsed.fragment or parsed.username is not None or not parsed.scheme:
        return False
    if parsed.scheme == 'https':
        return bool(parsed.hostname)
    if parsed.scheme == 'http':
        return parsed.hostname in LOOPBACK_HOSTS
    return parsed.scheme not in FORBIDDEN_REDIRECT_SCHEMES

def _sanitize_client_name(name):
    if not isinstance(name, str):
        return ''
    return ''.join(c for c in name if c.isprintable())[:100].strip()

def _validate_client_metadata(metadata):
    redirect_uris = metadata.get('redirect_uris')
    if not isinstance(redirect_uris, list) or not 1 <= len(redirect_uris) <= 10:
        raise OAuthError('invalid_client_metadata', 'redirect_uris must be a list of 1 to 10 URIs')
    for uri in redirect_uris:
        if not is_valid_redirect_uri(uri):
            raise OAuthError('invalid_redirect_uri', 'Redirect URIs must use https, loopback http or a private-use scheme')
    if metadata.get('token_endpoint_auth_method', 'none') != 'none':
        raise OAuthError('invalid_client_metadata', 'Only public clients (token_endpoint_auth_method=none) are supported')
    grant_types = metadata.get('grant_types', ['authorization_code'])
    if not isinstance(grant_types, list) or not set(grant_types) <= {'authorization_code', 'refresh_token'}:
        raise OAuthError('invalid_client_metadata', 'Unsupported grant_types')
    response_types = metadata.get('response_types', ['code'])
    if not isinstance(response_types, list) or set(response_types) != {'code'}:
        raise OAuthError('invalid_client_metadata', 'Unsupported response_types')
    return {'client_name': _sanitize_client_name(metadata.get('client_name')) or 'Unnamed MCP client',
            'redirect_uris': redirect_uris,
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'],
            'token_endpoint_auth_method': 'none'}

def register_client(metadata, ip_address):
    if not config.get_settings()['dcr_enabled']:
        raise OAuthError('access_denied', 'Dynamic client registration is disabled', 403)
    key = f'mcp:rl:register:{ip_address}'
    if r_cache.incr(key) == 1:
        r_cache.expire(key, 3600)
    if int(r_cache.get(key)) > DCR_RATE_LIMIT:
        raise OAuthError('temporarily_unavailable', 'Too many registrations, try again later', 429)
    if r_serv_db.hlen('ail:mcp:clients') >= config.MAX_CLIENTS:
        raise OAuthError('temporarily_unavailable', 'Client registration limit reached', 503)
    client = _validate_client_metadata(metadata)
    client_id = secrets.token_urlsafe(24)
    client['client_id'] = client_id
    client['created_at'] = _now()
    client['type'] = 'dcr'
    r_serv_db.hset('ail:mcp:clients', client_id, json.dumps(client))
    return {**client, 'client_id_issued_at': client['created_at'], 'scope': ' '.join(config.get_allowed_scopes())}

def _fetch_cimd(client_id):
    if not outbound_http.is_public_http_url(client_id):
        raise OAuthError('invalid_client', 'Client metadata URL must resolve to public addresses', 401)
    session = requests.Session()
    outbound_http.ExportHTTPAdapter().mount(session)
    try:
        response = session.get(client_id, timeout=outbound_http.EXPORT_HTTP_TIMEOUT, stream=True, headers={'Accept': 'application/json'})
        data = response.raw.read(CIMD_MAX_BYTES + 1, decode_content=True)
        status = response.status_code
        response.close()
    except requests.RequestException:
        raise OAuthError('invalid_client', 'Unable to fetch client metadata document', 401)
    finally:
        session.close()
    if status != 200 or len(data) > CIMD_MAX_BYTES:
        raise OAuthError('invalid_client', 'Invalid client metadata document response', 401)
    try:
        metadata = json.loads(data)
    except ValueError:
        raise OAuthError('invalid_client', 'Client metadata document is not valid JSON', 401)
    if not isinstance(metadata, dict) or metadata.get('client_id') != client_id:
        raise OAuthError('invalid_client', 'client_id does not match the metadata document URL', 401)
    if any(key in metadata for key in ('client_secret', 'client_secret_expires_at')):
        raise OAuthError('invalid_client', 'Client metadata document must not contain secrets', 401)
    try:
        client = _validate_client_metadata(metadata)
    except OAuthError as error:
        raise OAuthError('invalid_client', error.description, 401)
    client['client_id'] = client_id
    client['type'] = 'cimd'
    return client

def get_client(client_id):
    if not isinstance(client_id, str) or not client_id or len(client_id) > 2000:
        return None
    if is_cimd_client_id(client_id):
        if not config.get_settings()['cimd_enabled']:
            return None
        cache_key = f'mcp:cimd:{hash_value(client_id)}'
        cached = r_cache.get(cache_key)
        if cached:
            return json.loads(cached)
        client = _fetch_cimd(client_id)
        r_cache.setex(cache_key, CIMD_TTL, json.dumps(client))
        return client
    client = r_serv_db.hget('ail:mcp:clients', client_id)
    if client:
        return json.loads(client)
    return None

def get_clients():
    clients = []
    for client_id, client in r_serv_db.hgetall('ail:mcp:clients').items():
        client = json.loads(client)
        client['nb_grants'] = r_serv_db.scard(f'ail:mcp:clients:{client_id}:grants')
        clients.append(client)
    return sorted(clients, key=lambda c: c.get('created_at', 0), reverse=True)

def delete_client(client_id):
    for grant_id in r_serv_db.smembers(f'ail:mcp:clients:{client_id}:grants'):
        revoke_grant(grant_id)
    r_serv_db.delete(f'ail:mcp:clients:{client_id}:grants')
    return r_serv_db.hdel('ail:mcp:clients', client_id) > 0

def match_redirect_uri(client, redirect_uri):
    if redirect_uri in client['redirect_uris']:
        return True
    # RFC 8252: loopback redirect URIs may use any port
    parsed = urlsplit(redirect_uri)
    if parsed.scheme == 'http' and parsed.hostname in LOOPBACK_HOSTS:
        for registered in client['redirect_uris']:
            reg = urlsplit(registered)
            if reg.scheme == 'http' and reg.hostname == parsed.hostname and reg.path == parsed.path and reg.query == parsed.query:
                return True
    return False

#### AUTHORIZATION REQUEST ####

def build_redirect(redirect_uri, **params):
    parsed = urlsplit(redirect_uri)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query.extend((k, v) for k, v in params.items() if v is not None)
    query.append(('iss', config.get_issuer()))
    return urlunsplit(parsed._replace(query=urlencode(query)))

def parse_authorize_request(args):
    """Validate an authorization request. Raise AuthorizeError(redirect=False) when the client or redirect URI is untrusted."""
    try:
        client = get_client(args.get('client_id', ''))
    except OAuthError as error:
        raise AuthorizeError('invalid_client', error.description, redirect=False)
    if not client:
        raise AuthorizeError('invalid_client', 'Unknown client_id', redirect=False)
    redirect_uri = args.get('redirect_uri')
    if not redirect_uri or not match_redirect_uri(client, redirect_uri):
        raise AuthorizeError('invalid_request', 'redirect_uri does not match a registered redirect URI', redirect=False)

    state = args.get('state')

    def fail(error, description):
        raise AuthorizeError(error, description, redirect_uri=redirect_uri, state=state)

    if args.get('response_type') != 'code':
        fail('unsupported_response_type', 'response_type must be code')
    challenge = args.get('code_challenge', '')
    if not CODE_CHALLENGE_REGEX.match(challenge) or args.get('code_challenge_method') != 'S256':
        fail('invalid_request', 'PKCE with code_challenge_method=S256 is required')
    resource = args.get('resource') or config.get_resource_uri()
    if resource != config.get_resource_uri():
        fail('invalid_target', 'Unknown resource')
    if state is not None and len(state) > 2000:
        fail('invalid_request', 'state is too long')
    allowed = set(config.get_allowed_scopes())
    scopes = [s for s in normalize_scopes(args.get('scope')) if s in allowed]
    if not scopes:
        fail('invalid_scope', 'None of the requested scopes is available')
    return {'client_id': client['client_id'], 'client_name': client['client_name'], 'redirect_uri': redirect_uri,
            'code_challenge': challenge, 'scopes': scopes, 'resource': resource, 'state': state}

def create_transaction(user_id, params):
    """Store a pending authorization request, the returned token is the consent anti-CSRF token."""
    txn = secrets.token_urlsafe(32)
    r_cache.setex(f'mcp:txn:{hash_value(txn)}', TXN_TTL, json.dumps({'user_id': user_id, 'params': params}))
    return txn

def pop_transaction(txn, user_id):
    if not txn:
        return None
    data = _pop(f'mcp:txn:{hash_value(txn)}')
    if not data:
        return None
    data = json.loads(data)
    if data['user_id'] != user_id:
        return None
    return data['params']

def create_authorization_code(user_id, params, granted_scopes):
    code = secrets.token_urlsafe(32)
    record = {'user_id': user_id, 'client_id': params['client_id'], 'client_name': params['client_name'],
              'redirect_uri': params['redirect_uri'], 'code_challenge': params['code_challenge'],
              'scopes': granted_scopes, 'resource': params['resource']}
    r_cache.setex(f'mcp:authcode:{hash_value(code)}', config.AUTH_CODE_TTL, json.dumps(record))
    return code

#### GRANTS / TOKENS ####

def get_grant(grant_id):
    grant = r_serv_db.hget('ail:mcp:grants', grant_id)
    if grant:
        return json.loads(grant)
    return None

def _save_grant(grant):
    r_serv_db.hset('ail:mcp:grants', grant['grant_id'], json.dumps(grant))

def revoke_grant(grant_id):
    grant = get_grant(grant_id)
    if not grant:
        return False
    for key in ('refresh_hash', 'prev_refresh_hash'):
        if grant.get(key):
            r_serv_db.hdel('ail:mcp:refresh', grant[key])
    if grant.get('token_hash'):
        r_serv_db.hdel('ail:mcp:tokens', grant['token_hash'])
    r_serv_db.hdel('ail:mcp:grants', grant_id)
    r_serv_db.srem(f'ail:mcp:grants:{grant["user_id"]}', grant_id)
    if grant.get('type') != 'pat':
        r_serv_db.srem(f'ail:mcp:clients:{grant["client_id"]}:grants', grant_id)
    return True

def revoke_user_grants(user_id):
    nb = 0
    for grant_id in r_serv_db.smembers(f'ail:mcp:grants:{user_id}'):
        if revoke_grant(grant_id):
            nb += 1
    r_serv_db.delete(f'ail:mcp:grants:{user_id}')
    return nb

def revoke_all_grants():
    nb = 0
    for grant_id in r_serv_db.hkeys('ail:mcp:grants'):
        if revoke_grant(grant_id):
            nb += 1
    return nb

def get_grants(user_id=None):
    if user_id:
        grants = [get_grant(grant_id) for grant_id in r_serv_db.smembers(f'ail:mcp:grants:{user_id}')]
    else:
        grants = [json.loads(grant) for grant in r_serv_db.hvals('ail:mcp:grants')]
    grants = [grant for grant in grants if grant]
    for grant in grants:
        grant.pop('refresh_hash', None)
        grant.pop('prev_refresh_hash', None)
        grant.pop('token_hash', None)
        grant.setdefault('type', 'oauth')
    return sorted(grants, key=lambda g: g.get('created_at', 0), reverse=True)

def get_nb_grants():
    return r_serv_db.hlen('ail:mcp:grants')

def _issue_access_token(grant):
    token = secrets.token_urlsafe(32)
    record = {'grant_id': grant['grant_id'], 'user_id': grant['user_id'], 'client_id': grant['client_id'],
              'scopes': grant['scopes'], 'resource': grant['resource']}
    r_cache.setex(f'mcp:access:{hash_value(token)}', config.ACCESS_TOKEN_TTL, json.dumps(record))
    return token

def _token_response(grant, refresh_token):
    return {'access_token': _issue_access_token(grant), 'token_type': 'Bearer', 'expires_in': config.ACCESS_TOKEN_TTL,
            'refresh_token': refresh_token, 'scope': ' '.join(grant['scopes'])}

def _create_grant(code_record):
    now = _now()
    refresh_token = secrets.token_urlsafe(48)
    grant = {'grant_id': secrets.token_urlsafe(16), 'user_id': code_record['user_id'], 'client_id': code_record['client_id'],
             'client_name': code_record['client_name'], 'scopes': code_record['scopes'], 'resource': code_record['resource'],
             'refresh_hash': hash_value(refresh_token), 'prev_refresh_hash': '', 'created_at': now, 'last_used': now,
             'expires_at': now + config.REFRESH_TOKEN_TTL}
    _save_grant(grant)
    r_serv_db.hset('ail:mcp:refresh', grant['refresh_hash'], grant['grant_id'])
    r_serv_db.sadd(f'ail:mcp:grants:{grant["user_id"]}', grant['grant_id'])
    r_serv_db.sadd(f'ail:mcp:clients:{grant["client_id"]}:grants', grant['grant_id'])
    return grant, refresh_token

def _check_token_attempts(ip_address):
    failed = r_cache.get(f'mcp:failed:token:{ip_address}')
    if failed and int(failed) >= 20:
        raise OAuthError('temporarily_unavailable', 'Too many failed attempts, try again later', 429)

def _incr_token_failure(ip_address):
    key = f'mcp:failed:token:{ip_address}'
    if r_cache.incr(key) == 1:
        r_cache.expire(key, 300)

def _check_resource(resource):
    if resource and resource != config.get_resource_uri():
        raise OAuthError('invalid_target', 'Unknown resource')

def exchange_authorization_code(form, ip_address):
    _check_token_attempts(ip_address)
    code = form.get('code')
    verifier = form.get('code_verifier', '')
    if not code or not CODE_VERIFIER_REGEX.match(verifier):
        raise OAuthError('invalid_request', 'code and a valid code_verifier are required')
    record = _pop(f'mcp:authcode:{hash_value(code)}')
    if not record:
        _incr_token_failure(ip_address)
        raise OAuthError('invalid_grant', 'Invalid or expired authorization code')
    record = json.loads(record)
    expected = hashlib.sha256(verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(expected).rstrip(b'=').decode()
    if (record['client_id'] != form.get('client_id') or record['redirect_uri'] != form.get('redirect_uri')
            or not hmac.compare_digest(computed, record['code_challenge'])):
        _incr_token_failure(ip_address)
        raise OAuthError('invalid_grant', 'Authorization code verification failed')
    _check_resource(form.get('resource'))
    grant, refresh_token = _create_grant(record)
    return _token_response(grant, refresh_token)

def exchange_refresh_token(form, ip_address):
    _check_token_attempts(ip_address)
    refresh_token = form.get('refresh_token')
    if not refresh_token:
        raise OAuthError('invalid_request', 'refresh_token is required')
    token_hash = hash_value(refresh_token)
    grant_id = r_serv_db.hget('ail:mcp:refresh', token_hash)
    grant = get_grant(grant_id) if grant_id else None
    if not grant or grant['client_id'] != form.get('client_id'):
        _incr_token_failure(ip_address)
        raise OAuthError('invalid_grant', 'Invalid refresh token')
    if token_hash == grant['prev_refresh_hash']:
        revoke_grant(grant['grant_id'])
        raise OAuthError('invalid_grant', 'Refresh token reuse detected, the grant has been revoked')
    if token_hash != grant['refresh_hash'] or grant['expires_at'] < _now():
        revoke_grant(grant['grant_id'])
        raise OAuthError('invalid_grant', 'Refresh token expired')
    _check_resource(form.get('resource'))
    scopes = grant['scopes']
    if form.get('scope'):
        requested = normalize_scopes(form['scope'], default=False)
        if not requested or not set(requested) <= set(grant['scopes']):
            raise OAuthError('invalid_scope', 'Requested scope exceeds the granted scope')
        scopes = requested

    now = _now()
    new_refresh = secrets.token_urlsafe(48)
    if grant['prev_refresh_hash']:
        r_serv_db.hdel('ail:mcp:refresh', grant['prev_refresh_hash'])
    grant['prev_refresh_hash'] = grant['refresh_hash']
    grant['refresh_hash'] = hash_value(new_refresh)
    grant['last_used'] = now
    grant['expires_at'] = now + config.REFRESH_TOKEN_TTL
    _save_grant(grant)
    r_serv_db.hset('ail:mcp:refresh', grant['refresh_hash'], grant['grant_id'])
    access_grant = {**grant, 'scopes': scopes}
    return _token_response(access_grant, new_refresh)

def revoke_token(token, client_id):
    """RFC 7009: always succeeds from the client point of view."""
    token_hash = hash_value(token)
    grant_id = r_serv_db.hget('ail:mcp:refresh', token_hash)
    if grant_id:
        grant = get_grant(grant_id)
        if grant and grant['client_id'] == client_id:
            revoke_grant(grant_id)
        return
    record = r_cache.get(f'mcp:access:{token_hash}')
    if record and json.loads(record)['client_id'] == client_id:
        r_cache.delete(f'mcp:access:{token_hash}')

#### ACCESS TOKENS (Bearer) ####

def create_access_token(user_id, name, scopes, days):
    """Create a long-lived Bearer token issued by this server. The token is returned once, only its hash is stored."""
    if days not in PAT_DAYS:
        raise OAuthError('invalid_request', 'Invalid token lifetime')
    if r_serv_db.scard(f'ail:mcp:grants:{user_id}') >= PAT_MAX_GRANTS_PER_USER:
        raise OAuthError('invalid_request', 'Too many MCP connections for this user')
    token = PAT_PREFIX + secrets.token_urlsafe(32)
    now = _now()
    grant = {'grant_id': secrets.token_urlsafe(16), 'type': 'pat', 'user_id': user_id, 'client_id': '', 'client_name': name, 'scopes': scopes,
             'resource': config.get_resource_uri(), 'token_hash': hash_value(token), 'created_at': now, 'last_used': 0, 'expires_at': now + days * 86400 if days else 0}
    _save_grant(grant)
    r_serv_db.hset('ail:mcp:tokens', grant['token_hash'], grant['grant_id'])
    r_serv_db.sadd(f'ail:mcp:grants:{user_id}', grant['grant_id'])
    return grant, token

def get_access_token_record(token):
    """Return the access record of a valid Bearer token created by create_access_token, None otherwise."""
    grant_id = r_serv_db.hget('ail:mcp:tokens', hash_value(token))
    grant = get_grant(grant_id) if grant_id else None
    if not grant or grant.get('type') != 'pat':
        return None
    if grant['expires_at'] and grant['expires_at'] < _now():
        return None
    # last use: written at most once per minute
    if r_cache.set(f'mcp:pat:seen:{grant_id}', 1, ex=60, nx=True):
        grant['last_used'] = _now()
        _save_grant(grant)
    return {'grant_id': grant_id, 'user_id': grant['user_id'], 'client_id': f'token:{grant["client_name"]}', 'scopes': grant['scopes'], 'resource': grant['resource']}

#### METADATA ####

def get_authorization_server_metadata():
    urls = config.get_endpoint_urls()
    settings = config.get_settings()
    metadata = {
        'issuer': urls['issuer'],
        'authorization_endpoint': urls['authorization_endpoint'],
        'token_endpoint': urls['token_endpoint'],
        'revocation_endpoint': urls['revocation_endpoint'],
        'response_types_supported': ['code'],
        'grant_types_supported': ['authorization_code', 'refresh_token'],
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': ['none'],
        'revocation_endpoint_auth_methods_supported': ['none'],
        'scopes_supported': config.get_allowed_scopes(),
        'authorization_response_iss_parameter_supported': True,
        'client_id_metadata_document_supported': settings['cimd_enabled'],
    }
    if settings['dcr_enabled']:
        metadata['registration_endpoint'] = urls['registration_endpoint']
    return metadata

def get_protected_resource_metadata():
    urls = config.get_endpoint_urls()
    return {
        'resource': urls['resource'],
        'authorization_servers': [urls['issuer']],
        'scopes_supported': config.get_allowed_scopes(),
        'bearer_methods_supported': ['header'],
        'resource_name': 'AIL Framework MCP',
    }
