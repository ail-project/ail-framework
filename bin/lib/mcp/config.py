#!/usr/bin/env python3
# -*-coding:UTF-8 -*

import os
import sys

sys.path.append(os.environ['AIL_BIN'])
##################################
# Import Project packages
##################################
from lib.ConfigLoader import ConfigLoader

config_loader = ConfigLoader()
r_serv_db = config_loader.get_db_conn("Kvrocks_DB")
r_cache = config_loader.get_redis_conn("Redis_Cache")

_flask_baseurl = config_loader.get_config_str('Flask', 'baseurl').replace('/', '')
BASE_URL = f'/{_flask_baseurl}' if _flask_baseurl else ''


def _get_cfg(key, default):
    if config_loader.has_section('MCP') and config_loader.has_option('MCP', key):
        return config_loader.get_config_str('MCP', key).strip()
    return default


PUBLIC_URL = _get_cfg('public_url', '') or config_loader.get_config_str('Notifications', 'ail_domain').strip()
PUBLIC_URL = PUBLIC_URL.rstrip('/')
ACCESS_TOKEN_TTL = int(_get_cfg('access_token_ttl', '900'))
REFRESH_TOKEN_TTL = int(_get_cfg('refresh_token_ttl', '2592000'))
AUTH_CODE_TTL = int(_get_cfg('auth_code_ttl', '60'))
MAX_RESPONSE_BYTES = int(_get_cfg('max_response_bytes', '1000000'))
MAX_CLIENTS = int(_get_cfg('max_clients', '500'))
RATE_LIMIT_PER_MINUTE = int(_get_cfg('rate_limit_per_minute', '300'))
ALLOWED_ORIGINS = {origin.strip().rstrip('/') for origin in _get_cfg('allowed_origins', '').replace('\n', ',').split(',') if origin.strip()}
config_loader = None

MCP_PATH = '/mcp'

PROTOCOL_VERSIONS_MODERN = ['2026-07-28']
PROTOCOL_VERSIONS_LEGACY = ['2025-11-25', '2025-06-18', '2025-03-26']

SCOPE_READ = 'ail:read'
SCOPE_WRITE = 'ail:write'
SCOPE_DELETE = 'ail:delete'
SCOPE_ADMIN = 'ail:admin'

SCOPES = {
    SCOPE_READ: 'Read objects, search, correlations, trackers, statistics',
    SCOPE_WRITE: 'Create and edit: crawler tasks, tags, trackers, investigations, imports',
    SCOPE_DELETE: 'Delete objects, trackers, investigations and other data (destructive)',
    SCOPE_ADMIN: 'Administration: users, organisations, system settings, synchronisation (destructive)',
}
DEFAULT_SCOPES = [SCOPE_READ]
DESTRUCTIVE_SCOPES = {SCOPE_DELETE, SCOPE_ADMIN}

SETTINGS_DEFAULT = {
    'enabled': False,
    'dcr_enabled': True,
    'cimd_enabled': True,
    'allow_pat': True,
    'allow_write': True,
    'allow_delete': False,
    'allow_admin': False,
}

#### URLs ####

def get_issuer():
    return f'{PUBLIC_URL}{BASE_URL}'

def get_resource_uri():
    return f'{PUBLIC_URL}{BASE_URL}{MCP_PATH}'

def get_endpoint_urls():
    issuer = get_issuer()
    return {
        'issuer': issuer,
        'resource': get_resource_uri(),
        'protected_resource_metadata': f'{PUBLIC_URL}/.well-known/oauth-protected-resource{BASE_URL}{MCP_PATH}',
        'authorization_server_metadata': f'{PUBLIC_URL}/.well-known/oauth-authorization-server{BASE_URL}',
        'authorization_endpoint': f'{issuer}{MCP_PATH}/oauth/authorize',
        'token_endpoint': f'{issuer}{MCP_PATH}/oauth/token',
        'registration_endpoint': f'{issuer}{MCP_PATH}/oauth/register',
        'revocation_endpoint': f'{issuer}{MCP_PATH}/oauth/revoke',
    }

#### SETTINGS ####

def _str_to_bool(value, default):
    if value is None:
        return default
    return value == '1'

def get_settings():
    raw = r_serv_db.hgetall('ail:mcp:config')
    return {key: _str_to_bool(raw.get(key), default) for key, default in SETTINGS_DEFAULT.items()}

def is_enabled():
    enabled = r_cache.get('mcp:enabled')
    if enabled is None:
        enabled = '1' if _str_to_bool(r_serv_db.hget('ail:mcp:config', 'enabled'), SETTINGS_DEFAULT['enabled']) else '0'
        r_cache.set('mcp:enabled', enabled, nx=True)
        enabled = r_cache.get('mcp:enabled')
    return enabled == '1'

def set_enabled(enabled):
    value = '1' if enabled else '0'
    r_serv_db.hset('ail:mcp:config', 'enabled', value)
    r_cache.set('mcp:enabled', value)

def set_setting(name, enabled):
    if name == 'enabled':
        set_enabled(enabled)
    elif name in SETTINGS_DEFAULT:
        r_serv_db.hset('ail:mcp:config', name, '1' if enabled else '0')
    else:
        raise ValueError(f'Invalid MCP setting: {name}')

def get_allowed_scopes():
    """Scopes that the instance allows to be granted."""
    settings = get_settings()
    scopes = [SCOPE_READ]
    if settings['allow_write']:
        scopes.append(SCOPE_WRITE)
    if settings['allow_delete']:
        scopes.append(SCOPE_DELETE)
    if settings['allow_admin']:
        scopes.append(SCOPE_ADMIN)
    return scopes

def get_ttl_settings():
    return {'access_token_ttl': ACCESS_TOKEN_TTL, 'refresh_token_ttl': REFRESH_TOKEN_TTL, 'auth_code_ttl': AUTH_CODE_TTL}

def is_rate_limited(user_id):
    key = f'mcp:rl:calls:{user_id}'
    if r_cache.incr(key) == 1:
        r_cache.expire(key, 60)
    return int(r_cache.get(key) or 0) > RATE_LIMIT_PER_MINUTE

#### STATS ####

def incr_stats(tool_name=None, error=False):
    r_cache.incr('mcp:stats:calls')
    if error:
        r_cache.incr('mcp:stats:errors')
    if tool_name:
        r_cache.hincrby('mcp:stats:tools', tool_name, 1)

def get_stats():
    return {
        'calls': int(r_cache.get('mcp:stats:calls') or 0),
        'errors': int(r_cache.get('mcp:stats:errors') or 0),
        'tools': {name: int(nb) for name, nb in r_cache.hgetall('mcp:stats:tools').items()},
    }

def reset_stats():
    r_cache.delete('mcp:stats:calls')
    r_cache.delete('mcp:stats:errors')
    r_cache.delete('mcp:stats:tools')
