import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from threading import Event
from unittest.mock import Mock, patch

import redis
import zmq
from flask import Flask

##################################
# Import Project packages
##################################
# Other test modules install their own ConfigLoader in sys.modules.
with patch.object(sys, 'path', [os.environ['AIL_BIN'], *sys.path]), patch.dict(sys.modules):
    sys.modules.pop('lib.ConfigLoader', None)
    from lib.ConfigLoader import ConfigLoader
    from lib import ail_audit as audit
    from core import AuditPublisher

KVROCKS = shutil.which('kvrocks') or shutil.which(os.path.join(os.environ['AIL_HOME'], 'kvrocks/build/kvrocks'))
VALKEY = os.environ.get('AIL_VALKEY') or os.path.join(os.environ['AIL_HOME'], 'valkey/src')
CACHE_SERVER = shutil.which('valkey-server', path=os.pathsep.join((VALKEY, os.environ['PATH']))) or shutil.which('redis-server')


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.db.hget.return_value = 'org-1'
        self.stream = Mock()
        self.stream.xadd.return_value = '123-0'
        self.categories = {'authentication': True, 'administration': True, 'navigation': False}
        settings = patch.multiple(audit, ENABLED=True, CATEGORIES=self.categories, ANALYST_ACTIVITY=0,
                                  RETENTION_DAYS=0, r_audit=self.stream, r_db=self.db)
        settings.start()
        self.addCleanup(settings.stop)
        instance = patch.object(audit.ail_core, 'get_ail_uuid', return_value='instance-1')
        self.instance = instance.start()
        self.addCleanup(instance.stop)

    def event(self):
        stream, fields = self.stream.xadd.call_args.args
        self.assertEqual(stream, 'audit:events')
        self.assertEqual(set(fields), {'event'})
        return json.loads(fields['event'])

    def test_disabled_categories_do_not_access_storage(self):
        for category in ('navigation', 'analyst', 'system', 'unknown'):
            self.assertFalse(audit.is_enabled(category))
            self.assertIsNone(audit.log(category, 'user', 'object', 'view'))
        audit.log('administration', 'user', 'object', 'edit', request_type='system')
        with patch.object(audit, 'ENABLED', False):
            audit.log('authentication', 'user', 'user', 'login')
        self.categories['authentication'] = False
        self.categories['administration'] = False
        audit.log('authentication', 'user', 'user', 'login')
        audit.log('administration', 'user', 'audit_log', 'view')
        self.instance.assert_not_called()
        self.db.hget.assert_not_called()
        self.stream.xadd.assert_not_called()

    def test_automatic_id_and_distinct_actor_and_target(self):
        with patch.object(time, 'time_ns', return_value=123456789):
            result = audit.log('administration', 'admin', 'user', 'disable', 'target', ip='192.0.2.1', request_type='api')
        self.assertEqual(result, '123-0')
        self.db.hget.assert_called_once_with('ail:user:metadata:admin', 'org')
        self.assertEqual(self.event(), {
            'version': 1, 'timestamp': 123, 'ail_uuid': 'instance-1', 'user_id': 'admin',
            'org_uuid': 'org-1', 'ip': '192.0.2.1', 'request_type': 'api', 'model': 'user',
            'model_id': 'target', 'action': 'disable',
        })
        self.assertFalse(self.stream.xadd.call_args.kwargs)

    def test_login_failure_and_audit_access(self):
        audit.log('authentication', None, 'user', 'login_failed')
        self.assertNotIn('org_uuid', self.event())
        self.assertNotIn('user_id', self.event())
        self.assertEqual(self.event()['ip'], '127.0.0.1')
        audit.log('administration', 'admin', 'audit_log', 'export', ip=None, org_uuid='org-2')
        self.assertEqual(self.event()['ip'], '127.0.0.1')
        self.assertEqual(self.event()['org_uuid'], 'org-2')
        self.db.hget.assert_not_called()

    @patch.object(audit, 'TRUSTED_PROXIES', ())
    def test_ip_is_request_local_and_explicit_addresses_are_validated(self):
        app = Flask(__name__)
        headers = {'X-Forwarded-For': '203.0.113.1', 'X-Real-IP': '203.0.113.2'}
        with app.test_request_context(headers=headers, environ_base={'REMOTE_ADDR': '192.0.2.10'}):
            audit.log('authentication', 'user', 'user', 'login')
            self.assertEqual(self.event()['ip'], '192.0.2.10')
            with app.test_request_context(environ_base={'REMOTE_ADDR': '2001:0db8::1'}):
                audit.log('authentication', 'user', 'user', 'login', ip='bad address')
                self.assertEqual(self.event()['ip'], '2001:db8::1')
                audit.log('authentication', 'user', 'user', 'login', ip='198.51.100.1')
                self.assertEqual(self.event()['ip'], '198.51.100.1')
            audit.log('authentication', 'user', 'user', 'logout')
            self.assertEqual(self.event()['ip'], '192.0.2.10')
        audit.log('administration', None, 'user', 'reset_password', request_type='cli')
        self.assertEqual(self.event()['ip'], '127.0.0.1')

    def test_navigation_independent_of_analyst_and_preserves_gid(self):
        self.categories['navigation'] = True
        gid = 'mail::analyst@example.org'
        self.assertIsNone(audit.log('navigation', None, 'object', 'view', gid))
        self.stream.xadd.assert_not_called()
        audit.log('navigation', 'user', 'object', 'view', gid)
        self.assertEqual(self.event()['model_id'], gid)
        self.assertFalse(audit.is_enabled('analyst'))

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_skip_missing_analyst_and_empty_search(self):
        tracker = Mock(uuid='tracker-id')
        audit.analyst_created(None, 'tracker', tracker)
        with audit.change('analyst', None, 'tracker', 'edit', tracker.uuid, tracker.get_audit_state):
            pass
        audit.search(None, 'fulltext', 'background')
        audit.search('user', 'fulltext', '')
        audit.log('analyst', None, 'tracker', 'delete', tracker.uuid)
        tracker.get_audit_state.assert_not_called()
        self.db.hget.assert_not_called()
        self.stream.xadd.assert_not_called()

    def test_search_terms_only_in_detailed_events(self):
        data = {'query': 'Nacre', 'filters': {'forum': 'private'}, 'nb_results': 10, 'object_types': ['message']}
        with patch.object(audit, 'ANALYST_ACTIVITY', 1):
            audit.log('analyst', 'user', 'search', 'query', data=data)
            self.assertEqual(self.event()['data'], {'nb_results': 10, 'object_types': ['message']})
        with patch.object(audit, 'ANALYST_ACTIVITY', 2):
            audit.log('analyst', 'user', 'search', 'query', data=data)
            self.assertEqual(self.event()['data'], data)

    @patch.object(audit, 'ANALYST_ACTIVITY', 1)
    def test_standard_summary(self):
        old = {'tracked': 'Nacre', 'level': 0, 'type': 'word'}
        new = {'tracked': 'Neruva', 'level': 1, 'type': 'word'}
        audit.log('analyst', 'user', 'tracker', 'create', 'uuid', new=old)
        self.assertEqual(self.event()['new'], {'level': 0, 'type': 'word'})
        audit.log('analyst', 'user', 'tracker', 'edit', 'uuid', old=old, new=new)
        self.assertEqual(self.event()['data']['changed_fields'], ['level', 'tracked'])
        self.assertEqual(self.event()['old'], {'level': 0})
        self.assertEqual(self.event()['new'], {'level': 1})

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_creation_edit_and_deletion(self):
        old = {'tracked': 'Nacre', 'tags': {'b', 'a'}, 'obsolete': None}
        new = {'tracked': 'Neruva', 'tags': {'a', 'b'}, 'added': None}
        audit.log('analyst', 'user', 'tracker', 'create', 'uuid', new=old)
        self.assertEqual(self.event()['new'], {'tracked': 'Nacre', 'tags': ['a', 'b'], 'obsolete': None})
        self.assertNotIn('old', self.event())
        audit.log('analyst', 'user', 'tracker', 'edit', 'uuid', old=old, new=new)
        self.assertEqual(self.event()['old'], {'tracked': 'Nacre', 'obsolete': None})
        self.assertEqual(self.event()['new'], {'tracked': 'Neruva', 'added': None})
        audit.log('analyst', 'user', 'tracker', 'delete', 'uuid', old=new)
        self.assertEqual(self.event()['old']['tracked'], 'Neruva')
        self.assertNotIn('new', self.event())

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_recursive_filtering_preserves_input(self):
        secrets = {'Password': 'hidden', 'KEY': 'hidden', 'Rulezet_API_KEY': 'hidden',
                   'X-AIL-AUTH': 'hidden', 'otp_secret': 'hidden', 'rulezet:api_key': 'hidden',
                   'archive_pass': 'hidden', 'archive_password': 'hidden', 'paste_content': 'hidden', 'csrf_token': 'hidden',
                   'translation': 'hidden', 'translations': ['hidden'], 'translation_text': 'hidden',
                   'translated_text': 'hidden', 'translated_content': 'hidden', 'markdown': 'hidden',
                   'sender_pw': 'hidden', 'backup_codes': ['hidden'], 'hotp': 'hidden',
                   'localStorage': [{'name': 'sid', 'value': 'hidden'}], 'storage': {'origins': ['hidden']},
                   'Set-Cookie': 'hidden', 'Proxy-Authorization': 'hidden', 'sessionid': 'hidden',
                   'webhook': 'hidden', 'Authorization': 'hidden', 'cookies': ['hidden']}
        data = {'nested': [dict(secrets, enabled=True)]}
        audit.log('analyst', 'user', 'tracker', 'edit', 'uuid', data=data,
                  old={'settings': dict(secrets, level=0)}, new={'settings': dict(secrets, level=1)})
        self.assertEqual(self.event()['data'], {'nested': [{'enabled': True}]})
        self.assertEqual(self.event()['old'], {'settings': {'level': 0}})
        self.assertEqual(self.event()['new'], {'settings': {'level': 1}})
        self.assertEqual(data['nested'][0]['webhook'], 'hidden')
        legacy = audit.decode_event('1-0', json.dumps({'data': data, 'new': secrets, 'old': secrets}))
        self.assertNotIn('hidden', json.dumps(legacy))

    @patch.object(audit, 'ANALYST_ACTIVITY', 1)
    def test_unchanged_edit_skips_write(self):
        old = {'tags': {'a', 'b'}, 'last_change': 1}
        new = {'tags': {'b', 'a'}, 'last_change': 2}
        self.assertIsNone(audit.log('analyst', 'user', 'tracker', 'edit', old=old, new=new))
        self.stream.xadd.assert_not_called()

    def test_unstructured_payload_cannot_bypass_filtering(self):
        with self.assertLogs(audit.logger, level='ERROR') as logs:
            for field in ('data', 'old', 'new'):
                result = audit.log('administration', 'user', 'user', 'edit', **{field: 'hidden'})
                self.assertIsNone(result)
                with self.assertRaises(ValueError):
                    audit.decode_event('1-0', json.dumps({field: 'hidden'}))
        self.assertNotIn('hidden', str(logs.output))
        self.stream.xadd.assert_not_called()

    def test_failures_do_not_expose_payload_or_raise(self):
        self.stream.xadd.side_effect = redis.ConnectionError('hidden')
        with self.assertLogs(audit.logger, level='ERROR') as logs:
            self.assertIsNone(audit.log('authentication', 'hidden', 'user', 'login'))
            self.assertIsNone(audit.log('administration', 'hidden', 'user', 'edit', data={'bad': object()}))
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn('hidden', str(logs.output))

    def test_admin_change_uses_original_actor_org(self):
        state = {'org': 'org-1', 'role': 'admin'}
        with audit.admin_change('admin', 'user', 'edit', 'admin', state.copy):
            state['org'] = 'org-2'
            self.db.hget.return_value = 'org-2'
        self.assertEqual(self.event()['org_uuid'], 'org-1')
        self.assertEqual(self.event()['old'], {'org': 'org-1'})
        self.assertEqual(self.event()['new'], {'org': 'org-2'})

    def test_admin_change_skips_failed_and_disabled_actions(self):
        snapshot = Mock(return_value={'role': 'user'})
        with self.assertRaises(RuntimeError):
            with audit.admin_change('admin', 'user', 'edit', 'target', snapshot):
                raise RuntimeError('failed operation')
        self.categories['administration'] = False
        with audit.admin_change('admin', 'user', 'edit', 'target', snapshot):
            pass
        snapshot.assert_called_once()
        self.stream.xadd.assert_not_called()

    def test_snapshot_failure_does_not_prevent_edit(self):
        snapshot = Mock(side_effect=[RuntimeError('hidden'), {'role': 'user'}])
        with self.assertLogs(audit.logger, level='ERROR') as logs:
            with audit.admin_change('admin', 'user', 'edit', 'target', snapshot):
                pass
        self.assertNotIn('hidden', str(logs.output))
        self.assertEqual(self.event()['action'], 'edit')
        self.assertNotIn('new', self.event())


class AuditPublisherTest(unittest.TestCase):
    def test_requires_both_switches(self):
        config = ConfigLoader('core.cfg.sample')
        self.assertFalse(config.get_config_boolean('Audit_ZMQ', 'enabled'))
        with patch.object(AuditPublisher, 'ConfigLoader', return_value=config), patch.object(zmq, 'Context') as context:
            for audit_enabled, zmq_enabled in ((True, False), (False, True), (False, False)):
                config.cfg['Audit_ZMQ']['enabled'] = str(zmq_enabled)
                with patch.object(AuditPublisher.audit, 'ENABLED', audit_enabled):
                    self.assertEqual(AuditPublisher.main(), 0)
            context.assert_not_called()

    def test_resume_after_idle_and_disconnect(self):
        for latest, start in (([], b'0-0'), ([(b'10-9', {b'event': b'old'})], b'10-9')):
            with self.subTest(start=start):
                db = Mock()
                db.xrevrange.return_value = latest
                pub = Mock()
                stop = Event()
                cursors = []
                first = {b'event': b'{"ail_uuid":"instance","model":"user","action":"login"}'}
                last = {b'event': b'{"ail_uuid":"instance","model":"user","action":"logout"}'}

                def read(streams, count, block):
                    self.assertGreater(block, 0)
                    self.assertGreater(count, 0)
                    cursors.append(streams['audit:events'])
                    if len(cursors) == 1:
                        return []
                    if len(cursors) == 2:
                        return [(b'audit:events', [(b'11-0', first)])]
                    if len(cursors) == 3:
                        raise redis.ConnectionError('hidden')
                    if len(cursors) == 4:
                        return [(b'audit:events', [(b'11-1', {}), (b'11-2', last)])]
                    stop.set()
                    return []

                db.xread.side_effect = read
                with self.assertLogs(level='WARNING') as logs, patch.object(stop, 'wait') as wait:
                    AuditPublisher.publish(db, pub, stop)
                db.xrevrange.assert_called_once_with('audit:events', count=1)
                self.assertEqual(cursors, [start, start, b'11-0', b'11-0', b'11-2'])
                wait.assert_called_once()
                self.assertNotIn('hidden', str(logs.output))
                self.assertIn('Invalid audit event at stream ID 11-1', str(logs.output))
                messages = [call.args[0].split(' ', 1) for call in pub.send_string.call_args_list]
                self.assertEqual([topic for topic, payload in messages], ['ail_json_audit'] * 2)
                self.assertEqual([json.loads(payload)['id'] for topic, payload in messages], ['11-0', '11-2'])


@unittest.skipUnless(KVROCKS, 'Kvrocks executable unavailable')
class AuditStreamTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = Path(os.environ['AIL_HOME'])
        self.port = self.free_port()
        self.sock = self.root / 'audit.sock'
        config = (self.home / 'configs/6383.conf').read_text()
        namespaces = '\n'.join(line for line in config.splitlines() if line.startswith('namespace.'))
        password = ConfigLoader('core.cfg.sample').get_config_str('Kvrocks_DB', 'password')
        (self.root / 'kvrocks.conf').write_text(
            f'bind 127.0.0.1\nport {self.port}\nunixsocket {self.sock}\ndir {self.root}\n'
            f'workers 1\nlog-level error\nrequirepass {password}\n{namespaces}\n')
        self.start_server([KVROCKS, '-c', 'kvrocks.conf'], self.sock)

    @staticmethod
    def free_port():
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            return listener.getsockname()[1]

    def start_server(self, command, sock):
        server = subprocess.Popen(command, cwd=self.root, stdout=subprocess.DEVNULL)
        self.addCleanup(server.wait, timeout=10)
        self.addCleanup(server.terminate)
        for _ in range(100):
            if sock.exists() or server.poll() is not None:
                break
            time.sleep(0.05)
        self.assertTrue(sock.exists(), f'{command[0]} failed to start')

    def start_isolated_ail(self):
        port = self.free_port()
        sock = self.root / 'redis.sock'
        self.start_server([CACHE_SERVER, '--bind', '127.0.0.1', '--port', str(port), '--unixsocket', str(sock), '--save', ''], sock)
        for name in ('bin', 'files', 'var'):
            (self.root / name).symlink_to(self.home / name)
        (self.root / 'logs').mkdir()
        config = self.root / 'configs'
        config.mkdir()
        for name in ('logging.json', 'modules.cfg'):
            shutil.copyfile(self.home / 'configs' / name, config / name)
        sample = ConfigLoader('core.cfg.sample').cfg
        self.assertNotIn('trusted_proxies', sample['Audit'])
        self.assertEqual(sample['Flask']['trusted_proxies'], '')
        sample['Flask']['trusted_proxies'] = '192.0.2.10, 2001:db8:ffff::/64'
        for section in sample.sections():
            if section.startswith(('Kvrocks', 'Redis')):
                sample[section]['host'] = '127.0.0.1'
                sample[section]['port'] = str(self.port if section.startswith('Kvrocks') else port)
        with (config / 'core.cfg').open('w') as stream:
            sample.write(stream)
        return dict(os.environ, AIL_HOME=str(self.root))

    @unittest.skipUnless(CACHE_SERVER, 'Valkey or Redis executable unavailable')
    def test_flask_actions(self):
        # Flask imports clear sessions. Load the application in a fresh process with its own configuration.
        env = self.start_isolated_ail()
        result = subprocess.run([sys.executable, '-B', str(self.home / 'tests/ail_audit_actions.py')], env=env, cwd=self.root, capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(CACHE_SERVER, 'Valkey or Redis executable unavailable')
    def test_v73_retro_hunt_state_update(self):
        env = self.start_isolated_ail()
        (self.root / 'update').symlink_to(self.home / 'update')
        script = self.root / 'update/v7.3/Update.py'
        sample = ConfigLoader('core.cfg.sample').cfg
        states = {'pending': 'a', 'running': 'b', 'paused': 'c', 'completed': 'd'}
        with redis.Redis(unix_socket_path=str(self.sock), password=sample['Kvrocks_Trackers']['password'], decode_responses=True) as db:
            db.sadd('retro_hunts:all', *states.values())
            for state, uid in states.items():
                db.hset(f'retro_hunt:{uid}', mapping={'state': state, 'last': 'item::checkpoint'})
            db.sadd('retro_hunts:pending', 'a', 'c')
            db.sadd('retro_hunts:running', 'b', 'd', 'deleted')
            db.sadd('retro_hunts:paused', 'd')
            db.sadd('retro_hunts:completed', 'd')

            for _ in range(2):
                subprocess.run([sys.executable, '-B', str(script)], env=env, cwd=self.root, check=True, timeout=30)
                self.assertEqual(db.smembers('retro_hunts:all'), set(states.values()))
                for state, uid in states.items():
                    self.assertEqual(db.smembers(f'retro_hunts:{state}'), {uid})
                    self.assertEqual(db.hgetall(f'retro_hunt:{uid}'), {'state': state, 'last': 'item::checkpoint'})

    @patch.multiple(audit, ENABLED=True, ANALYST_ACTIVITY=2, RETENTION_DAYS=0)
    @patch.object(audit.ail_core, 'get_ail_uuid', return_value='instance')
    def test_live_audit_publisher(self, get_uuid):
        sample = ConfigLoader('core.cfg.sample').cfg
        bind = f'tcp://127.0.0.1:{self.free_port()}'
        sample['Audit_ZMQ'].update(enabled='True', bind=bind)
        sample['Kvrocks_Audit'].update(host='127.0.0.1', port=str(self.port))
        (self.root / 'configs').mkdir()
        (self.root / 'logs').mkdir()
        shutil.copyfile(self.home / 'configs/logging.json', self.root / 'configs/logging.json')
        with (self.root / 'configs/core.cfg').open('w') as stream:
            sample.write(stream)
        db = redis.Redis(unix_socket_path=str(self.sock), password=sample['Kvrocks_Audit']['password'], decode_responses=True)
        with db, patch.object(audit, 'r_audit', db), zmq.Context() as context, context.socket(zmq.SUB) as subscriber:
            subscriber.linger = 0
            subscriber.setsockopt_string(zmq.SUBSCRIBE, 'ail_json_audit ')
            subscriber.connect(bind)

            def record(action, **fields):
                return audit.log('analyst', 'user', 'tracker', action, 'tracker-id', org_uuid='org', **fields)

            historical = record('create')
            env = dict(os.environ, AIL_HOME=str(self.root))
            command = [sys.executable, '-B', str(self.home / 'bin/core/AuditPublisher.py')]

            @contextmanager
            def running_publisher():
                process = subprocess.Popen(command, env=env, cwd=self.root, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                try:
                    # PUB/SUB has no subscription acknowledgement. Wait for a live probe.
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        self.assertIsNone(process.poll())
                        record('probe')
                        if subscriber.poll(150):
                            break
                    else:
                        self.fail('ZeroMQ subscriber did not receive a probe')

                    self.assertEqual(receive()['action'], 'probe')
                    yield
                finally:
                    process.terminate()
                    try:
                        _, errors = process.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
                        raise
                self.assertEqual(process.returncode, 0, errors)
                self.assertNotIn('hidden', errors)

            def receive():
                self.assertTrue(subscriber.poll(3000))
                topic, payload = subscriber.recv_string().split(' ', 1)
                self.assertEqual(topic, 'ail_json_audit')
                self.assertFalse(subscriber.getsockopt(zmq.RCVMORE))
                event = json.loads(payload)
                self.assertNotEqual(event['id'], historical)
                return event

            def next_action():
                event = receive()
                while event['action'] == 'probe':
                    event = receive()
                return event

            with running_publisher():
                binary = db.xadd('audit:events', {'event': b'invalid hidden\xff'})
                invalid = db.xadd('audit:events', {'event': 'not JSON hidden'})
                cursor = db.xadd('audit:events', {'event': '{"ail_uuid":"instance","model":"user","action":"login","data":"hidden"}'})
                legacy = db.xadd('audit:events', {'event': '{"ail_uuid":"instance","model":"user","action":"login","data":{"password":"hidden"}}'})
                with Flask(__name__).test_request_context(environ_base={'REMOTE_ADDR': '2001:db8::20'}):
                    first = record('edit', old={'description': 'old'}, new={'description': 'é with spaces\nnew', 'token': 'hidden'})
                last = record('delete', old={'tracked': 'example', 'webhook': 'hidden'})
                events = [next_action(), receive(), receive()]
                self.assertEqual([event['id'] for event in events], [legacy, first, last])
                self.assertEqual(events[1]['ip'], '2001:db8::20')
                self.assertEqual(events, audit.read_events(cursor))
                self.assertNotIn('hidden', json.dumps(events))
                batch = [record('edit', data={'index': index}) for index in range(110)]
                self.assertEqual([receive()['id'] for _ in batch], batch)
                self.assertFalse(subscriber.poll(100))

            errors = (self.root / 'logs/flask.log').read_text()
            self.assertNotIn('hidden', errors)
            for stream_id in (binary, invalid, cursor):
                self.assertIn(f'ERROR:Invalid audit event at stream ID {stream_id}', errors)

            # The live socket starts at the tail. Replay the outage from the last saved ID.
            missed = [record('pause'), record('resume')]
            with running_publisher(), patch.object(audit, 'r_db', db):
                resumed = record('edit')
                live = next_action()
                self.assertEqual(live['id'], resumed)
                page, status = audit.api_get_events('admin', after=batch[-1])
                self.assertEqual(status, 200)
                replay = [event for event in page['events'] if event['action'] != 'probe']
                self.assertEqual([event['id'] for event in replay], [*missed, resumed])
                self.assertEqual(replay[-1], live)
                self.assertEqual(page['next_cursor'], resumed)

    @patch.object(audit, 'ENABLED', False)
    @patch.object(audit.ail_core, 'get_ail_uuid', return_value='instance')
    def test_audit_api_history_and_retention(self, get_uuid):
        password = ConfigLoader('core.cfg.sample').get_config_str('Kvrocks_Audit', 'password')
        db = redis.Redis(unix_socket_path=str(self.sock), password=password, decode_responses=True)
        with db, patch.object(audit, 'r_audit', db):
            self.assertEqual(audit.api_get_stats(), ({'ail_uuid': 'instance', 'count': 0, 'first_id': None, 'last_id': None}, 200))
            self.assertEqual(audit.api_get_events('admin'), ({'events': [], 'next_cursor': '0-0', 'has_more': False}, 200))
            self.assertEqual(audit.api_get_event('admin', '1-0')[1], 404)

            # Legacy entries must pass through the same redaction on both read paths.
            raw = {'model': 'user', 'action': 'login', 'data': {'nested': [{'X-AIL-AUTH': 'private', 'ok': True}]}}
            with db.pipeline() as pipe:
                for seq in range(101):
                    pipe.xadd('audit:events', {'event': json.dumps(raw)}, id=f'9-{seq}')
                pipe.execute()
            page, status = audit.api_get_events('admin')
            self.assertEqual(status, 200)
            self.assertEqual(len(page['events']), 100)
            self.assertEqual(page['next_cursor'], '9-99')
            self.assertTrue(page['has_more'])
            self.assertNotIn('private', json.dumps(page))
            event, status = audit.api_get_event('admin', '9-100')
            self.assertEqual(status, 200)
            self.assertEqual(event['data'], {'nested': [{'ok': True}]})
            tail, status = audit.api_get_events('admin', page['next_cursor'], '1000')
            self.assertEqual(tail, {'events': [event], 'next_cursor': '9-100', 'has_more': False})
            self.assertEqual(audit.count_events(), 101)

            db.xadd('audit:events', {'event': json.dumps(raw)}, id='10-0', minid='9-100', approximate=False)
            stats, status = audit.api_get_stats()
            self.assertEqual(stats, {'ail_uuid': 'instance', 'count': 2, 'first_id': '9-100', 'last_id': '10-0'})
            self.assertEqual(audit.api_get_event('admin', '9-99')[1], 404)
            replay, status = audit.api_get_events('admin', '9-8')
            self.assertTrue(replay['truncated'])
            self.assertEqual([e['id'] for e in replay['events']], ['9-100', '10-0'])
            # If the last deleted entry was already processed, no subsequent entry is lost.
            replay, status = audit.api_get_events('admin', '9-99')
            self.assertNotIn('truncated', replay)

    @patch.object(audit, 'ENABLED', False)
    def test_unreadable_entries_and_cursors(self):
        password = ConfigLoader('core.cfg.sample').get_config_str('Kvrocks_Audit', 'password')
        db = redis.Redis(unix_socket_path=str(self.sock), password=password, decode_responses=False)
        with db, patch.object(audit, 'r_audit', db), self.assertLogs(audit.logger, level='ERROR') as logs:
            valid = {'event': '{"model":"user","action":"login"}'}
            db.xadd('audit:events', {'event': b'private\xff'}, id='9-0')
            db.xadd('audit:events', {'other': 'private'}, id='9-1')
            db.xadd('audit:events', valid, id='9-2')
            db.xadd('audit:events', {'event': 'private invalid JSON'}, id='9-3')
            db.xadd('audit:events', valid, id='9-4')
            db.xadd('audit:events', {'event': '{"model":"user","action":"login","data":"private"}'}, id='9-5')

            first, status = audit.api_get_events('admin', limit=2)
            self.assertEqual(status, 200)
            self.assertEqual(first, {'events': [], 'skipped_ids': ['9-0', '9-1'], 'next_cursor': '9-1', 'has_more': True})
            tail, status = audit.api_get_events('admin', after=first['next_cursor'])
            self.assertEqual(status, 200)
            self.assertEqual([event['id'] for event in tail['events']], ['9-2', '9-4'])
            self.assertEqual(tail['skipped_ids'], ['9-3', '9-5'])
            self.assertEqual(tail['next_cursor'], '9-5')
            self.assertFalse(tail['has_more'])
            self.assertEqual(audit.api_get_event('admin', '9-5')[1], 500)
            self.assertEqual(audit.api_get_event('admin', '9-4')[1], 200)
            skipped = []
            self.assertEqual(audit.read_events('9-1', skipped_ids=skipped), tail['events'])
            self.assertEqual(skipped, tail['skipped_ids'])
            self.assertEqual(audit.get_events(reverse=True), tail['events'][::-1])
            self.assertEqual(audit.count_events(), 6)

            with patch.object(audit, 'EXAMINE_LIMIT', 3):
                page = audit.browse_events({})
                self.assertEqual((page['examined'], page['skipped'], page['older']), (3, 2, '9-3'))
                self.assertEqual([e['id'] for e in page['events']], ['9-4'])
                older = audit.browse_events({}, before=page['older'], newest=page['newest'])
                self.assertEqual([e['id'] for e in older['events']], ['9-2'])
                self.assertIsNone(older['older'])
                previous = audit.browse_events({}, after=older['newer'], newest=older['newest'])
                self.assertEqual(previous['events'], page['events'])
        self.assertNotIn('private', str(logs.output))
        for stream_id in ('9-0', '9-1', '9-3', '9-5'):
            self.assertIn(f'Invalid audit event at stream ID {stream_id}', str(logs.output))

    def test_browse_events_filters_and_date_bounds(self):
        password = ConfigLoader('core.cfg.sample').get_config_str('Kvrocks_Audit', 'password')
        db = redis.Redis(unix_socket_path=str(self.sock), password=password, decode_responses=True)
        with db, patch.object(audit, 'r_audit', db):
            self.assertEqual(audit.browse_events({})['events'], [])
            gid = 'mail::test@example.org'
            actor = {'user_id': 'example', 'org_uuid': 'org', 'ip': '2001:db8::1', 'request_type': 'api'}
            direct = dict(actor, model='object', model_id=gid, action='view')
            related = dict(actor, model='tracker', model_id='id', action='add_object', data={'object_gid': gid})
            for stream_id, event in (('59999-0', direct), ('60000-0', direct), ('60000-1', dict(related, user_id='other')),
                                     ('119999-1', related), ('120000-0', direct)):
                db.xadd('audit:events', {'event': json.dumps(event)}, id=stream_id)
            filters = {'from': '1970-01-01T00:01', 'to': '1970-01-01T00:01', 'object_gid': gid, **actor}
            filters['ip'] = '2001:0db8::1'
            page = audit.browse_events(filters)
            self.assertEqual(page['examined'], 3)
            self.assertEqual([row['id'] for row in page['events']], ['119999-1', '60000-0'])
            self.assertIsNone(page['older'])
            page = audit.browse_events(dict(filters, model='tracker', model_id='id', action='add_object'))
            self.assertEqual([row['id'] for row in page['events']], ['119999-1'])
            for values in ({'user_id': 'exam'}, {'org_uuid': 'x'}, {'request_type': 'cli'}, {'object_gid': 'other'}):
                self.assertEqual(audit.browse_events(dict(filters, **values))['events'], [])
            for values in ({'from': 'bad'}, {'to': '1970-01-01T00:00'}, {'request_type': 'invalid'}, {'q': 'secret'}):
                with self.assertRaises(audit.InvalidFilter):
                    audit.browse_events(dict(filters, **values))

    @patch.multiple(audit, ENABLED=True, CATEGORIES={'authentication': True}, RETENTION_DAYS=1)
    @patch.object(audit.ail_core, 'get_ail_uuid', return_value='instance')
    def test_retention_cutoff_and_recovery(self, get_uuid):
        password = ConfigLoader('core.cfg.sample').get_config_str('Kvrocks_Audit', 'password')
        db = redis.Redis(unix_socket_path=str(self.sock), password=password, decode_responses=True)
        with db, patch.object(audit, 'r_audit', db):
            payload = audit.encode_event({'model': 'user', 'action': 'login'})
            for stream_id in ('999-0', '999-1', '1000-0', '1000-1'):
                db.xadd('audit:events', {'event': payload}, id=stream_id)
            # Keep all sequence numbers on the cutoff millisecond.
            with patch.object(time, 'time_ns', return_value=(86_400_000 + 1000) * 1_000_000):
                last = audit.log('authentication', 'user', 'user', 'logout', org_uuid='org')
            self.assertIsNotNone(last)
            self.assertEqual(audit.count_events(), 3)
            page, status = audit.api_get_events('admin', after='999-0', limit=1)
            self.assertEqual(status, 200)
            self.assertTrue(page['truncated'])
            self.assertTrue(page['has_more'])
            self.assertEqual(page['next_cursor'], '1000-0')
            tail, status = audit.api_get_events('admin', after=page['next_cursor'])
            self.assertNotIn('truncated', tail)
            self.assertEqual([event['id'] for event in tail['events']], ['1000-1', last])
            self.assertFalse(tail['has_more'])

    @patch.multiple(audit, ENABLED=True, ANALYST_ACTIVITY=2, CATEGORIES={'administration': False}, RETENTION_DAYS=0)
    @patch.object(audit.ail_core, 'get_ail_uuid', return_value='benchmark')
    def benchmark_large_stream(self, get_uuid):
        """Run explicitly with unittest. No timing thresholds in CI."""
        password = ConfigLoader('core.cfg.sample').get_config_str('Kvrocks_Audit', 'password')
        db = redis.Redis(unix_socket_path=str(self.sock), password=password, decode_responses=True)

        def measure(label, operation, repeats=11):
            samples = []
            for _ in range(repeats):
                start = time.perf_counter()
                result = operation()
                samples.append((time.perf_counter() - start) * 1000)
            print(f'{label}: median {median(samples):.2f} ms, max {max(samples):.2f} ms')
            return result

        with db, patch.object(audit, 'r_audit', db):
            def append():
                return audit.log('analyst', 'user@example.org', 'tracker', 'edit', 'tracker-id', org_uuid='org',
                                 old={'tracked': 'before'}, new={'tracked': 'after'})

            ids = [append()]
            payload = db.xrange('audit:events', count=1)[0][1]
            for total in (10_000, 100_000):
                with db.pipeline(transaction=False) as pipe:
                    while len(ids) < total:
                        for _ in range(min(1000, total - len(ids))):
                            pipe.xadd('audit:events', payload)
                        ids.extend(pipe.execute())
                self.assertEqual(audit.count_events(), total)
                print(f'{total} events, {len(payload["event"])} bytes per JSON payload')
                newest = measure('Newest page', lambda: audit.browse_events({}))
                self.assertEqual([e['id'] for e in newest['events']], ids[-50:][::-1])
                rare = measure('No matches', lambda: audit.browse_events({'model': 'investigation'}))
                self.assertTrue(rare['limit_reached'])
                self.assertEqual(rare['examined'], 5000)
                self.assertEqual(rare['older'], ids[-5000])
                page, status = measure('Replay 1000', lambda: audit.api_get_events('admin', ids[total // 2], 1000))
                self.assertEqual(status, 200)
                self.assertEqual(page['next_cursor'], ids[total // 2 + 1000])
            self.assertIsNotNone(measure('Append', append, repeats=1000))
            self.assertEqual(audit.count_events(), total + 1000)

    def test_browse_events_manual_limit_and_pagination(self):
        password = ConfigLoader('core.cfg.sample').get_config_str('Kvrocks_Audit', 'password')
        db = redis.Redis(unix_socket_path=str(self.sock), password=password, decode_responses=True)
        with db, patch.object(audit, 'r_audit', db):
            with db.pipeline() as pipe:
                for seq in range(5001):
                    event = {'model': 'tracker', 'action': 'create' if seq in (0, 1000) else 'edit'}
                    pipe.xadd('audit:events', {'event': json.dumps(event)}, id=f'10-{seq}')
                pipe.execute()
            filters = {'action': 'create'}
            page = audit.browse_events(filters)
            self.assertTrue(page['limit_reached'])
            self.assertEqual(page['examined'], 5000)
            self.assertEqual(page['older'], '10-1')
            self.assertEqual([row['id'] for row in page['events']], ['10-1000'])
            last = audit.browse_events(filters, before=page['older'], newest=page['newest'])
            self.assertEqual(last['examined'], 1)
            self.assertEqual(last['events'][0]['id'], '10-0')
            self.assertIsNone(last['older'])

            first = audit.browse_events({})
            self.assertEqual(len(first['events']), 50)
            db.xadd('audit:events', {'event': json.dumps(event)}, id='11-0')
            older = audit.browse_events({}, before=first['older'], newest=first['newest'])
            self.assertEqual(older['events'][0]['id'], '10-4950')
            previous = audit.browse_events({}, after=older['newer'], newest=older['newest'])
            self.assertEqual(previous['events'], first['events'])
            self.assertIsNone(previous['newer'])

    def test_isolated_kvrocks(self):
        password = ConfigLoader('core.cfg.sample').get_config_str('Kvrocks_Audit', 'password')
        with redis.Redis(unix_socket_path=str(self.sock), password=password, decode_responses=True) as db:
            with patch.object(audit, 'r_audit', db), patch.object(audit.ail_core, 'get_ail_uuid', return_value='instance'):
                self.check_stream(db)

    @patch.multiple(audit, ENABLED=True, CATEGORIES={'authentication': True}, RETENTION_DAYS=0)
    def check_stream(self, db):
        self.assertEqual(audit.get_events(), [])
        db.xadd('audit:events', {'event': '{}'}, id='1-0')
        first = audit.log('authentication', 'user', 'user', 'login', org_uuid='org')
        self.assertEqual(audit.count_events(), 2)
        with patch.object(audit, 'RETENTION_DAYS', 7):
            last = audit.log('authentication', 'user', 'user', 'logout', org_uuid='org')
        self.assertIsNotNone(last)
        self.assertEqual(audit.count_events(), 2)
        self.assertEqual([row['id'] for row in audit.get_events()], [first, last])
        self.assertEqual(audit.get_events(reverse=True, count=1)[0]['action'], 'logout')
        self.assertEqual(audit.get_events(end=first)[0]['action'], 'login')
        self.assertEqual(audit.read_events(first), audit.get_events(start=last))
        self.assertEqual(audit.read_events(last), [])
        self.assertNotIn('id', json.loads(db.xrange('audit:events')[0][1]['event']))
