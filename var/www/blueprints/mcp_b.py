#!/usr/bin/env python3
# -*-coding:UTF-8 -*

'''
    Blueprint Flask: MCP (Model Context Protocol) endpoint and OAuth 2.1 authorization server
'''

import json
import os
import sys

from urllib.parse import urlsplit

from flask import render_template, request, Blueprint, Response, redirect, current_app
from flask_login import current_user

sys.path.append(os.environ['AIL_BIN'])
##################################
# Import Project packages
##################################
from lib import ail_logger
from lib.mcp import auth
from lib.mcp import config
from lib.mcp import oauth
from lib.mcp import server
from lib.mcp.registry import InsufficientScope

access_logger = ail_logger.get_access_config()

MAX_REQUEST_BYTES = 1000000
CORS_ALLOW_HEADERS = 'Authorization, Content-Type, MCP-Protocol-Version, Mcp-Method, Mcp-Name'

# ============ BLUEPRINTS ============
mcp_b = Blueprint('mcp_b', __name__)
mcp_wellknown = Blueprint('mcp_wellknown', __name__)


# ============ FUNCTIONS ============

def json_response(data, status=200, headers=None):
    response = Response(json.dumps(data) + '\n', status=status, mimetype='application/json')
    for name, value in (headers or {}).items():
        response.headers[name] = value
    return response

def no_store(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Pragma'] = 'no-cache'
    return response

def get_allowed_origins():
    origins = set(config.ALLOWED_ORIGINS)
    public = urlsplit(config.PUBLIC_URL)
    origins.add(f'{public.scheme}://{public.netloc}')
    return origins

def is_origin_allowed():
    origin = request.headers.get('Origin')
    return origin is None or origin.rstrip('/') in get_allowed_origins()

def add_cors(response):
    origin = request.headers.get('Origin')
    if origin and origin.rstrip('/') in get_allowed_origins():
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Headers'] = CORS_ALLOW_HEADERS
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Expose-Headers'] = 'WWW-Authenticate'
        response.headers['Vary'] = 'Origin'
    return response

def not_found():
    return json_response({'error': 'not_found'}, 404)

def oauth_error_response(error):
    return add_cors(no_store(json_response(error.to_dict(), error.status)))

def auth_error_response(error):
    body = {'error': error.error or 'unauthorized', 'error_description': error.description or 'Authentication required'}
    return add_cors(json_response(body, error.status, {'WWW-Authenticate': error.www_authenticate()}))

def get_ip():
    return request.access_route[0]

# ============ WELL-KNOWN ============

def _metadata_response(data):
    response = json_response(data)
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Cache-Control'] = 'public, max-age=300'
    return response

@mcp_wellknown.route('/.well-known/oauth-protected-resource', methods=['GET'])
@mcp_wellknown.route('/.well-known/oauth-protected-resource/<path:suffix>', methods=['GET'])
def protected_resource_metadata(suffix=None):
    if not config.is_enabled():
        return not_found()
    return _metadata_response(oauth.get_protected_resource_metadata())

@mcp_wellknown.route('/.well-known/oauth-authorization-server', methods=['GET'])
@mcp_wellknown.route('/.well-known/oauth-authorization-server/<path:suffix>', methods=['GET'])
def authorization_server_metadata(suffix=None):
    if not config.is_enabled():
        return not_found()
    return _metadata_response(oauth.get_authorization_server_metadata())

# ============ MCP ENDPOINT ============

@mcp_b.route('/mcp', methods=['POST', 'GET', 'DELETE', 'OPTIONS'])
def mcp_endpoint():
    if not config.is_enabled():
        return not_found()
    if not is_origin_allowed():
        return json_response({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32000, 'message': 'Origin not allowed'}}, 403)
    if request.method == 'OPTIONS':
        return add_cors(Response(status=204))
    if request.method != 'POST':
        return json_response({'error': 'method_not_allowed'}, 405, {'Allow': 'POST, OPTIONS'})

    try:
        ctx = auth.authenticate(request.headers.get('Authorization'), get_ip(), str(request.user_agent))
    except auth.AuthError as error:
        return auth_error_response(error)

    if config.is_rate_limited(ctx.user_id):
        return add_cors(json_response({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32000, 'message': 'Rate limit exceeded'}}, 429, {'Retry-After': '60'}))
    if request.content_length is not None and request.content_length > MAX_REQUEST_BYTES:
        return add_cors(json_response({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Request too large'}}, 413))
    raw = request.get_data(cache=False)
    if len(raw) > MAX_REQUEST_BYTES:
        return add_cors(json_response({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Request too large'}}, 413))
    try:
        payload = json.loads(raw)
    except ValueError:
        return add_cors(json_response({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}}, 400))

    try:
        status, body = server.handle_message(payload, request.headers, ctx)
    except InsufficientScope as error:
        return auth_error_response(auth.AuthError('insufficient_scope', 'The access token does not grant the required scope', 403, ' '.join(error.scopes)))
    if body is None:
        return add_cors(Response(status=status))
    return add_cors(no_store(json_response(body, status)))

# ============ OAUTH ============

@mcp_b.route('/mcp/oauth/register', methods=['POST', 'OPTIONS'])
def oauth_register():
    if not config.is_enabled():
        return not_found()
    if request.method == 'OPTIONS':
        return add_cors(Response(status=204))
    metadata = request.get_json(silent=True)
    if not isinstance(metadata, dict):
        return oauth_error_response(oauth.OAuthError('invalid_client_metadata', 'A JSON object is required'))
    try:
        client = oauth.register_client(metadata, get_ip())
    except oauth.OAuthError as error:
        return oauth_error_response(error)
    return add_cors(no_store(json_response(client, 201)))

@mcp_b.route('/mcp/oauth/token', methods=['POST', 'OPTIONS'])
def oauth_token():
    if not config.is_enabled():
        return not_found()
    if request.method == 'OPTIONS':
        return add_cors(Response(status=204))
    form = request.form
    grant_type = form.get('grant_type')
    try:
        if grant_type == 'authorization_code':
            tokens = oauth.exchange_authorization_code(form, get_ip())
        elif grant_type == 'refresh_token':
            tokens = oauth.exchange_refresh_token(form, get_ip())
        else:
            raise oauth.OAuthError('unsupported_grant_type', 'grant_type must be authorization_code or refresh_token')
    except oauth.OAuthError as error:
        return oauth_error_response(error)
    return add_cors(no_store(json_response(tokens)))

@mcp_b.route('/mcp/oauth/revoke', methods=['POST', 'OPTIONS'])
def oauth_revoke():
    if not config.is_enabled():
        return not_found()
    if request.method == 'OPTIONS':
        return add_cors(Response(status=204))
    token = request.form.get('token')
    if token:
        oauth.revoke_token(token, request.form.get('client_id'))
    return add_cors(no_store(Response(status=200)))

def render_authorize_page(template, **kwargs):
    response = Response(render_template(template, **kwargs))
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Content-Security-Policy'] = "frame-ancestors 'none'"
    return no_store(response)

def authorize_redirect(error, redirect_uri, state):
    return no_store(redirect(oauth.build_redirect(redirect_uri, error=error.error, error_description=error.description, state=state), 302))

@mcp_b.route('/mcp/oauth/authorize', methods=['GET', 'POST'])
def oauth_authorize():
    if not config.is_enabled():
        return not_found()
    if not current_user.is_authenticated:
        return current_app.login_manager.unauthorized()

    user_id = current_user.get_user_id()
    role_scopes = auth.get_user_scopes(user_id)
    if not role_scopes:
        return render_authorize_page('mcp/authorize_error.html', error='Your AIL account is not allowed to use MCP.'), 403

    if request.method == 'GET':
        try:
            params = oauth.parse_authorize_request(request.args)
        except oauth.AuthorizeError as error:
            if error.redirect:
                return authorize_redirect(error, error.redirect_uri, error.state)
            return render_authorize_page('mcp/authorize_error.html', error=error.description), 400
        scopes = [s for s in params['scopes'] if s in role_scopes]
        if not scopes:
            error = oauth.AuthorizeError('access_denied', 'Your AIL role does not allow the requested scopes')
            return authorize_redirect(error, params['redirect_uri'], params['state'])
        params['scopes'] = scopes
        txn = oauth.create_transaction(user_id, params)
        redirect_host = urlsplit(params['redirect_uri']).netloc or urlsplit(params['redirect_uri']).scheme + ':'
        scope_list = [{'name': s, 'description': config.SCOPES[s], 'destructive': s in config.DESTRUCTIVE_SCOPES} for s in scopes]
        return render_authorize_page('mcp/authorize.html', client_name=params['client_name'], client_id=params['client_id'], redirect_host=redirect_host,
                                     scopes=scope_list, txn=txn, user_id=user_id, is_cimd=oauth.is_cimd_client_id(params['client_id']))

    params = oauth.pop_transaction(request.form.get('txn'), user_id)
    if not params:
        return render_authorize_page('mcp/authorize_error.html', error='The authorization request expired or is invalid. Please restart the connection from your MCP client.'), 400
    if request.form.get('action') != 'approve':
        access_logger.info(f'MCP authorization denied: client={params["client_id"]}', extra={'user_id': user_id, 'ip_address': get_ip(), 'user_agent': request.user_agent})
        error = oauth.AuthorizeError('access_denied', 'The user denied the request')
        return authorize_redirect(error, params['redirect_uri'], params['state'])
    granted = [s for s in params['scopes'] if s in request.form.getlist('scope') and s in role_scopes]
    if not granted:
        error = oauth.AuthorizeError('access_denied', 'No scope was granted')
        return authorize_redirect(error, params['redirect_uri'], params['state'])
    code = oauth.create_authorization_code(user_id, params, granted)
    access_logger.info(f'MCP authorization granted: client={params["client_id"]} scopes={" ".join(granted)}', extra={'user_id': user_id, 'ip_address': get_ip(), 'user_agent': request.user_agent})
    return no_store(redirect(oauth.build_redirect(params['redirect_uri'], code=code, state=params['state']), 302))
