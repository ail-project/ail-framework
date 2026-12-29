import base64
import hashlib
import json
import os
import sys
import types
from urllib.parse import urlsplit, parse_qs

import tempfile
HOME = tempfile.mkdtemp(prefix='ail_mcp_test_')
os.makedirs(f'{HOME}/configs', exist_ok=True)
with open(f'{HOME}/configs/core.cfg', 'w') as f:
    f.write('''[Directories]
pastes = PASTES
har = CRAWLED_SCREENSHOT
screenshot = CRAWLED_SCREENSHOT/screenshot
[Flask]
baseurl = /
[Notifications]
ail_domain = https://ail.example.com
[Kvrocks_DB]
host = localhost
port = 1
password = x
[Redis_Cache]
host = localhost
port = 2
db = 0
[SubmitPaste]
TEXT_MAX_SIZE = 1000000
FILE_MAX_SIZE = 1000000000
FILE_ALLOWED_EXTENSIONS = txt,pdf
[Redis_Log_submit]
host = localhost
port = 3
db = 1
[MCP]
public_url = https://ail.example.com
''')
os.environ['AIL_HOME'] = HOME
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
os.environ['AIL_BIN'] = os.path.join(REPO, 'bin')
os.environ['AIL_FLASK'] = os.path.join(REPO, 'var', 'www')
sys.path.insert(0, os.environ['AIL_BIN'])
sys.path.insert(0, os.environ['AIL_FLASK'])

sys.path.insert(0, os.path.dirname(__file__))
import stubs
stubs.install()
import pytest
fakeredis = pytest.importorskip('fakeredis')
from flask import Flask
from werkzeug.datastructures import MultiDict
from flask_login import LoginManager, UserMixin

SERVER = fakeredis.FakeServer()
DB = fakeredis.FakeRedis(server=SERVER, db=0, decode_responses=True)
CACHE = fakeredis.FakeRedis(server=SERVER, db=1, decode_responses=True)

from lib import ConfigLoader as CL
CL.ConfigLoader.get_db_conn = lambda self, name, decode_responses=True: DB
CL.ConfigLoader.get_redis_conn = lambda self, name, decode_responses=True: CACHE

USERS = {'admin@test': 'admin', 'reader@test': 'read_only', 'plain@test': 'user_no_api', 'user@test': 'user'}

def stub(name, **attrs):
    mod = stubs.Stub(name)
    mod.__path__ = []
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    parent, _, child = name.rpartition('.')
    if parent and parent in sys.modules:
        setattr(sys.modules[parent], child, mod)
    return mod

import lib
class AILUser:
    def __init__(self, user_id):
        self.user_id = user_id
    def is_disabled(self):
        return False

stub('lib.ail_users', exists_user=lambda u: u in USERS, AILUser=AILUser, get_user_role=lambda u: USERS.get(u), get_user_org=lambda u: 'org1')
class FakeLogger:
    def info(self, *a, **k): pass
    error = warning = info
stub('lib.ail_logger', get_access_config=lambda create=False: FakeLogger())
stub('lib.ail_core', get_ail_uuid=lambda: 'uuid-1')
stub('lib.ail_stats', get_global_stats=lambda: {'users': 1})
stub('lib.ail_updates', get_ail_version=lambda: 'v-test')
stub('lib.objects', )
stub('lib.objects.ail_objects', api_get_object_global_id=lambda gid: ({'id': gid}, 200))

from lib.mcp import config, oauth, auth, registry, server
from blueprints.mcp_b import mcp_b, mcp_wellknown


class TUser(UserMixin):
    def __init__(self, uid):
        self.id = uid
    def get_user_id(self):
        return self.id


@pytest.fixture
def client():
    DB.flushall()
    CACHE.flushall()
    app = Flask('t', template_folder=os.path.join(os.environ['AIL_FLASK'], 'templates'), static_folder=os.path.join(os.environ['AIL_FLASK'], 'static'))
    app.secret_key = 'x'
    lm = LoginManager()
    lm.login_view = 'login'
    lm.init_app(app)

    @app.route('/login')
    def login():
        return 'login'

    @lm.request_loader
    def loader(request):
        uid = request.headers.get('X-Test-User')
        return TUser(uid) if uid else None

    app.register_blueprint(mcp_b)
    app.register_blueprint(mcp_wellknown)
    return app.test_client()


def pkce():
    verifier = base64.urlsafe_b64encode(os.urandom(40)).rstrip(b'=').decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    return verifier, challenge

RES = 'https://ail.example.com/mcp'
REDIRECT = 'http://127.0.0.1:33333/cb'

def register(c):
    r = c.post('/mcp/oauth/register', json={'client_name': 'T', 'redirect_uris': [REDIRECT]})
    assert r.status_code == 201, r.data
    return r.get_json()['client_id']

def full_flow(c, user='admin@test', scope='ail:read ail:write ail:delete ail:admin', client_id=None):
    client_id = client_id or register(c)
    verifier, challenge = pkce()
    q = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': REDIRECT, 'code_challenge': challenge,
         'code_challenge_method': 'S256', 'scope': scope, 'state': 'st', 'resource': RES}
    h = {'X-Test-User': user}
    r = c.get('/mcp/oauth/authorize', query_string=q, headers=h)
    assert r.status_code == 200, r.data
    html = r.get_data(as_text=True)
    txn = html.split('name="txn" value="')[1].split('"')[0]
    form = {'txn': txn, 'action': 'approve'}
    form_items = [('txn', txn), ('action', 'approve')] + [('scope', s) for s in scope.split()]
    r = c.post('/mcp/oauth/authorize', data=MultiDict(form_items), headers=h)
    assert r.status_code == 302, r.data
    loc = urlsplit(r.headers['Location'])
    params = parse_qs(loc.query)
    assert params['state'] == ['st'] and params['iss'] == ['https://ail.example.com']
    code = params['code'][0]
    r = c.post('/mcp/oauth/token', data={'grant_type': 'authorization_code', 'code': code, 'redirect_uri': REDIRECT,
                                          'client_id': client_id, 'code_verifier': verifier, 'resource': RES})
    return client_id, code, verifier, r


def rpc(c, token, method, params=None, modern=True, extra_headers=None, id=1):
    params = dict(params or {})
    headers = {'Authorization': f'Bearer {token}'}
    if modern:
        params['_meta'] = {'io.modelcontextprotocol/protocolVersion': '2026-07-28'}
        headers['MCP-Protocol-Version'] = '2026-07-28'
        headers['Mcp-Method'] = method
        if method == 'tools/call':
            headers['Mcp-Name'] = params['name']
    headers.update(extra_headers or {})
    return c.post('/mcp', json={'jsonrpc': '2.0', 'id': id, 'method': method, 'params': params}, headers=headers)


def enable():
    config.set_enabled(True)
    config.set_setting('allow_delete', True)
    config.set_setting('allow_admin', True)


