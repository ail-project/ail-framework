#!/usr/bin/env python3
# -*-coding:UTF-8 -*

"""
End-to-end check of the AIL MCP server: OAuth 2.1 flow (dynamic client registration + PKCE + consent), MCP protocol,
every tool without required arguments, and a few create / read / delete lifecycles.

MCP must be enabled (Settings > MCP) with the scopes you want to test.

    python3 tests/mcp_smoke.py --base-url http://127.0.0.1:7000 --user admin@admin.test --password '...'

--base-url is the address of the AIL web interface used to reach AIL (behind the TLS proxy: https://<domain>).
The OAuth resource is the public URL announced in /.well-known/oauth-protected-resource, it does not need to be reachable.
"""

import argparse
import base64
import hashlib
import json
import re
import secrets
import sys

from urllib.parse import urlsplit, parse_qs

import requests

SCOPES = 'ail:read ail:write ail:delete ail:admin'
REDIRECT_URI = 'http://127.0.0.1:53682/callback'
# External calls or very large outputs: not called by the generic sweep
SKIP_TOOLS = {'ail_get_titles', 'ail_crawler_get_settings', 'ail_crawler_run_test', 'ail_test_passive_ssh', 'ail_get_misp_modules_settings', 'ail_misp_list_expansion_modules',
              'ail_get_meilisearch_status', 'ail_crawler_get_status', 'ail_sync_get_dashboard'}


class Client:
    def __init__(self, base_url, verify):
        self.base_url = base_url.rstrip('/')
        self.session = requests.Session()
        self.session.verify = verify
        self.token = None
        self.request_id = 0
        self.resource = None

    def login(self, user, password):
        response = self.session.post(f'{self.base_url}/login', data={'username': user, 'password': password}, allow_redirects=False, timeout=30)
        if response.status_code != 302 or '/login' in response.headers.get('Location', '') or '/2fa' in response.headers.get('Location', ''):
            raise SystemExit(f'Login failed (HTTP {response.status_code}, {response.headers.get("Location")}); 2FA users must be tested with a user without 2FA')

    def oauth(self):
        prm = self.session.get(f'{self.base_url}/.well-known/oauth-protected-resource/mcp', timeout=30)
        prm.raise_for_status()
        prm = prm.json()
        self.resource = prm['resource']
        asm = self.session.get(f'{self.base_url}/.well-known/oauth-authorization-server', timeout=30).json()
        assert asm['code_challenge_methods_supported'] == ['S256'], asm
        registration = self.session.post(f'{self.base_url}/mcp/oauth/register', json={'client_name': 'AIL smoke test', 'redirect_uris': [REDIRECT_URI]}, timeout=30)
        registration.raise_for_status()
        client_id = registration.json()['client_id']
        verifier = secrets.token_urlsafe(64)[:100]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        params = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': REDIRECT_URI, 'code_challenge': challenge, 'code_challenge_method': 'S256',
                  'scope': SCOPES, 'state': 'smoke', 'resource': self.resource}
        page = self.session.get(f'{self.base_url}/mcp/oauth/authorize', params=params, timeout=30)
        page.raise_for_status()
        txn = re.search(r'name="txn" value="([^"]+)"', page.text).group(1)
        granted = re.findall(r'name="scope" value="([^"]+)"', page.text)
        consent = self.session.post(f'{self.base_url}/mcp/oauth/authorize', data={'txn': txn, 'action': 'approve', 'scope': granted}, allow_redirects=False, timeout=30)
        location = consent.headers['Location']
        query = parse_qs(urlsplit(location).query)
        assert query['state'] == ['smoke'] and 'iss' in query, location
        token = self.session.post(f'{self.base_url}/mcp/oauth/token', data={'grant_type': 'authorization_code', 'code': query['code'][0], 'redirect_uri': REDIRECT_URI,
                                                                        'client_id': client_id, 'code_verifier': verifier, 'resource': self.resource}, timeout=30)
        token.raise_for_status()
        tokens = token.json()
        self.token, self.refresh, self.client_id = tokens['access_token'], tokens['refresh_token'], client_id
        return tokens['scope'].split()

    def rpc(self, method, params=None):
        self.request_id += 1
        params = dict(params or {})
        params['_meta'] = {'io.modelcontextprotocol/protocolVersion': '2026-07-28'}
        headers = {'Authorization': f'Bearer {self.token}', 'MCP-Protocol-Version': '2026-07-28', 'Mcp-Method': method}
        if method == 'tools/call':
            headers['Mcp-Name'] = params['name']
        response = self.session.post(f'{self.base_url}/mcp', json={'jsonrpc': '2.0', 'id': self.request_id, 'method': method, 'params': params}, headers=headers, timeout=120)
        return response.status_code, response.json() if response.content else None

    def call(self, tool_name, /, **arguments):
        status, body = self.rpc('tools/call', {'name': tool_name, 'arguments': arguments})
        if status != 200 or 'error' in body:
            return {'ok': False, 'error': body}
        result = body['result']
        text = ''.join(block['text'] for block in result['content'] if block['type'] == 'text')
        if result['isError']:
            return {'ok': False, 'error': text}
        data = text
        for block in result['content']:
            try:
                data = json.loads(block['text'])
            except ValueError:
                continue
        return {'ok': True, 'data': data}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-url', default='http://127.0.0.1:7000')
    parser.add_argument('--user', required=True)
    parser.add_argument('--password', required=True)
    parser.add_argument('--insecure', action='store_true', help='do not verify TLS certificates')
    args = parser.parse_args()

    client = Client(args.base_url, verify=not args.insecure)
    client.login(args.user, args.password)
    scopes = client.oauth()
    print(f'OAuth flow OK, granted scopes: {scopes}, resource: {client.resource}')

    status, body = client.rpc('server/discover')
    assert status == 200 and body['result']['resultType'] == 'complete', body
    print('server/discover OK', body['result']['supportedVersions'])
    tools = []
    cursor = None
    while True:
        status, body = client.rpc('tools/list', {'cursor': cursor} if cursor else {})
        tools.extend(body['result']['tools'])
        cursor = body['result'].get('nextCursor')
        if not cursor:
            break
    print(f'tools/list: {len(tools)} tools')

    failures = []
    print('\n== read-only tools without required arguments ==')
    for tool in tools:
        if tool['annotations']['readOnlyHint'] and not tool['inputSchema'].get('required') and tool['name'] not in SKIP_TOOLS:
            result = client.call(tool['name'])
            if not result['ok'] and 'is required' in str(result['error']):
                print(f'SKIP {tool["name"]}  (needs arguments)')
                continue
            print(f'{"OK  " if result["ok"] else "FAIL"} {tool["name"]}' + ('' if result['ok'] else f'  {str(result["error"])[:200]}'))
            if not result['ok']:
                failures.append(tool['name'])

    print('\n== lifecycles ==')
    names = {tool['name'] for tool in tools}

    def step(label, result):
        print(f'{"OK  " if result["ok"] else "FAIL"} {label}' + ('' if result['ok'] else f'  {str(result["error"])[:300]}'))
        if not result['ok']:
            failures.append(label)
        return result.get('data')

    if 'ail_create_tracker' in names:
        data = step('create tracker', client.call('ail_create_tracker', tracked='mcpsmoketestkeyword', type='word', description='MCP smoke test', level=0))
        if data:
            step('get tracker', client.call('ail_get_tracker', uuid=data['uuid']))
            step('list trackers', client.call('ail_list_trackers'))
            step('pause tracker', client.call('ail_set_tracker_paused', uuid=data['uuid'], paused=True))
            if 'ail_delete_tracker' in names:
                step('delete tracker', client.call('ail_delete_tracker', uuid=data['uuid']))
    if 'ail_create_investigation' in names:
        data = step('create investigation', client.call('ail_create_investigation', name='MCP smoke test', level=1, analysis=0))
        if data:
            step('get investigation', client.call('ail_get_investigation', uuid=data['uuid']))
            if 'ail_delete_investigation' in names:
                step('delete investigation', client.call('ail_delete_investigation', uuid=data['uuid']))
    if 'ail_create_cookiejar' in names:
        data = step('create cookiejar', client.call('ail_create_cookiejar', description='MCP smoke test', level=0, cookies=[{'name': 'a', 'value': 'b'}]))
        if data:
            step('get cookiejar', client.call('ail_get_cookiejar', uuid=data['cookiejar_uuid']))
            if 'ail_delete_cookiejar' in names:
                step('delete cookiejar', client.call('ail_delete_cookiejar', uuid=data['cookiejar_uuid']))
    if 'ail_submit_text' in names:
        data = step('submit text', client.call('ail_submit_text', content='MCP smoke test submission', source='mcp-smoke-test'))
        if data:
            step('submit status', client.call('ail_get_submit_status', uuid=data['uuid']))

    print('\n== access token (Bearer) ==')
    created = client.session.post(f'{client.base_url}/settings/mcp/token/create', data={'name': 'smoke test token', 'days': '7', 'scope': ['ail:read'], 'next': 'admin'}, timeout=30)
    match = re.search(r'id="mcp_token" value="([^"]+)"', created.text)
    if not created.ok or not match:
        print('FAIL create access token (is "Access tokens (Bearer)" enabled in Settings > MCP?)')
        failures.append('create access token')
    else:
        oauth_token, client.token = client.token, match.group(1)
        status, body = client.rpc('ping')
        print('OK  ' if status == 200 else 'FAIL', 'access token accepted')
        whoami = client.call('ail_whoami')
        print('OK  ' if whoami['ok'] and whoami['data']['scopes'] == ['ail:read'] else 'FAIL', 'access token limited to the selected scope')
        grants = client.call('ail_list_my_mcp_grants')
        token_grant = next((g for g in grants['data']['grants'] if g['type'] == 'pat' and g['client_name'] == 'smoke test token'), None) if grants['ok'] else None
        print('OK  ' if token_grant else 'FAIL', 'access token listed in the MCP connections')
        client.token = oauth_token
        revoked = client.call('ail_revoke_my_mcp_grant', grant_id=token_grant['grant_id']) if token_grant else {'ok': False}
        client.token, access_token = match.group(1), client.token
        status, _ = client.rpc('ping')
        print('OK  ' if revoked['ok'] and status == 401 else 'FAIL', 'access token rejected after the revocation')
        client.token = access_token
        if not (status == 401 and revoked['ok'] and token_grant):
            failures.append('access token')

    print('\n== refresh token rotation + revocation ==')
    refreshed = client.session.post(f'{client.base_url}/mcp/oauth/token', data={'grant_type': 'refresh_token', 'refresh_token': client.refresh, 'client_id': client.client_id}, timeout=30)
    print('OK  ' if refreshed.status_code == 200 else 'FAIL', 'refresh token')
    reuse = client.session.post(f'{client.base_url}/mcp/oauth/token', data={'grant_type': 'refresh_token', 'refresh_token': client.refresh, 'client_id': client.client_id}, timeout=30)
    print('OK  ' if reuse.status_code == 400 else 'FAIL', 'refresh token reuse rejected (grant revoked)')
    client.token = refreshed.json()['access_token']
    status, _ = client.rpc('ping')
    print('OK  ' if status == 401 else 'FAIL', 'access token rejected after the grant revocation')

    print(f'\n{len(failures)} failure(s)')
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    main()
