#!/usr/bin/env python3
# -*-coding:UTF-8 -*

"""
Resource server side: validation of the OAuth access tokens presented to the MCP endpoint.
Only tokens issued by the AIL authorization server for this resource are accepted.
"""

import json
import os
import sys

sys.path.append(os.environ['AIL_BIN'])
##################################
# Import Project packages
##################################
from lib import ail_users
from lib.ConfigLoader import ConfigLoader
from lib.mcp import config
from lib.mcp import oauth
from lib.mcp.registry import Ctx

config_loader = ConfigLoader()
r_cache = config_loader.get_redis_conn("Redis_Cache")
config_loader = None

MAX_FAILED = 30
FAILED_TTL = 300


class AuthError(Exception):
    def __init__(self, error=None, description='', status=401, scope=None):
        super().__init__(error or 'unauthorized')
        self.error = error
        self.description = description
        self.status = status
        self.scope = scope

    def www_authenticate(self):
        params = [f'resource_metadata="{config.get_endpoint_urls()["protected_resource_metadata"]}"']
        if self.error:
            params.append(f'error="{self.error}"')
        if self.description:
            params.append(f'error_description="{self.description}"')
        scope = self.scope if self.scope is not None else ' '.join(config.DEFAULT_SCOPES)
        params.append(f'scope="{scope}"')
        return 'Bearer ' + ', '.join(params)


def get_bearer_token(authorization_header):
    if not authorization_header:
        return None
    parts = authorization_header.split(' ', 1)
    if len(parts) != 2 or parts[0].lower() != 'bearer' or not parts[1].strip():
        return None
    return parts[1].strip()

def get_user_scopes(user_id):
    """Scopes allowed by the user role (None if the user can not use MCP)."""
    if not ail_users.exists_user(user_id) or ail_users.AILUser(user_id).is_disabled():
        return None
    return oauth.get_role_scopes(ail_users.get_user_role(user_id))

def authenticate(authorization_header, ip_address='', user_agent=''):
    failed = r_cache.get(f'mcp:failed:bearer:{ip_address}')
    if failed and int(failed) >= MAX_FAILED:
        raise AuthError('invalid_token', 'Too many failed attempts', 429)

    token = get_bearer_token(authorization_header)
    if not token:
        raise AuthError()
    try:
        if token.startswith(oauth.PAT_PREFIX):
            data = oauth.get_access_token_record(token) if config.get_settings()['allow_pat'] else None
        else:
            record = r_cache.get(f'mcp:access:{oauth.hash_value(token)}')
            data = json.loads(record) if record else None
        grant = oauth.get_grant(data['grant_id']) if data else None
        if not data or not grant or data['resource'] != config.get_resource_uri():
            raise AuthError('invalid_token', 'The access token is invalid or expired')
    except AuthError:
        key = f'mcp:failed:bearer:{ip_address}'
        if r_cache.incr(key) == 1:
            r_cache.expire(key, FAILED_TTL)
        raise

    user_id = data['user_id']
    role_scopes = get_user_scopes(user_id)
    if not role_scopes:
        raise AuthError('invalid_token', 'The user is not allowed to use MCP')
    allowed = set(config.get_allowed_scopes()) & set(role_scopes) & set(data['scopes'])
    if not allowed:
        raise AuthError('insufficient_scope', 'No granted scope is currently allowed', 403)
    return Ctx(user_id=user_id, org=ail_users.get_user_org(user_id), role=ail_users.get_user_role(user_id),
               scopes=allowed, client_id=data['client_id'], ip_address=ip_address, user_agent=user_agent)
