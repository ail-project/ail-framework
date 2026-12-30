#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Flask scenarios run by test_ail_audit in a disposable AIL installation."""

import gzip
import json
import os
import runpy
import sys
import unittest
from contextlib import redirect_stdout
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

import pymupdf
import pyotp
from bs4 import BeautifulSoup
from PIL import Image
from redis.exceptions import RedisError

home = Path(os.environ['AIL_HOME'])
if home != Path.cwd() or not (home / 'audit.sock').is_socket() or not (home / 'redis.sock').is_socket():
    raise RuntimeError('Run tests.test_ail_audit to set up isolated databases')

sys.path.extend([os.environ['AIL_BIN'], os.environ['AIL_FLASK']])
##################################
# Import Project packages
##################################
from Flask_server import app
from blueprints import import_export
from lib import ail_audit as audit
from lib import Investigations, Language, Tag, Tracker, ail_orgs, ail_users, chats_viewer, crawlers, image_similarity, search_engine, submissions
from lib.objects import Chats, Datasets, Domains, Forums, Messages, Ocrs, PDFs, Posts, Subforums, Usernames
from trackers import Retro_Hunt


class AuditActions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.testing = True
        # AIL_FLASK points at the checkout. Stage uploads under the isolated AIL_HOME.
        submissions.UPLOAD_DIR = home / 'submitted'
        ail_users._create_roles()
        cls.org = ail_orgs.create_default_org().get_uuid()
        cls.password = ail_users.gen_password() + 'Aa12'
        cls.admin = 'admin@example.org'
        ail_users.create_user(cls.admin, cls.password, cls.admin, org_uuid=cls.org, role='admin')
        cls.bootstrap_count = audit.count_events()

    def setUp(self):
        self.assertEqual(self.bootstrap_count, 0)
        self.client = app.test_client()
        self.token = ail_users.get_user_token(self.admin)
        self.headers = {'X-AIL-AUTH': self.token}
        last = audit.get_events(reverse=True, count=1)
        self.cursor = last[0]['id'] if last else '0-0'

    def events(self, *actions, ip='127.0.0.1'):
        events = audit.read_events(self.cursor)
        self.assertEqual([event['action'] for event in events], list(actions))
        if events:
            self.cursor = events[-1]['id']
        for event in events:
            self.assertEqual(event['ip'], ip)
            self.assertNotIn(self.password, json.dumps(event))
            self.assertNotIn(self.token, json.dumps(event))
        return events

    def login(self):
        response = self.client.post('/login', data={'username': self.admin, 'password': self.password})
        self.assertEqual(response.status_code, 302)
        event, = self.events('login')
        self.assertEqual(event['user_id'], self.admin)
        self.assertEqual(event['org_uuid'], self.org)

    def test_password_login_and_logout(self):
        self.client.get('/login')
        self.events()
        self.client.post('/login', data={'username': 'someone@example.org private text'})
        invalid, = self.events('login_failed')
        self.assertNotIn('model_id', invalid)
        self.client.post('/login', data={'username': self.admin, 'password': 'wrong-password'})
        failure, = self.events('login_failed')
        self.assertEqual(failure['model_id'], self.admin)
        self.assertNotIn('user_id', failure)
        self.assertNotIn('wrong-password', json.dumps(failure))
        self.login()
        self.client.get('/logout')
        event, = self.events('logout')
        self.assertEqual(event['user_id'], self.admin)

    def test_client_ip_behind_proxyfix(self):
        # The disposable configuration trusts 192.0.2.10 and 2001:db8:ffff::/64.
        cases = (
            ('198.51.100.1', '203.0.113.1', '198.51.100.1'),
            ('192.0.2.10', '198.51.100.2', '198.51.100.2'),
            ('192.0.2.10', '203.0.113.1, 2001:db8::3, 2001:db8:ffff::7', '2001:db8::3'),
            ('2001:db8:ffff::7', '198.51.100.4, unknown', '2001:db8:ffff::7'),
            ('192.0.2.10', '198.51.100.4, ::1%private, 2001:db8:ffff::7', '2001:db8:ffff::7'),
            ('192.0.2.10', None, '192.0.2.10'),
            (None, '203.0.113.1', '0.0.0.0'),
        )
        for peer, forwarded, expected in cases:
            with self.subTest(peer=peer, forwarded=forwarded):
                headers = {'X-Forwarded-For': forwarded} if forwarded else {}
                self.client.get('/api/v1/ping', headers=headers, environ_overrides={'REMOTE_ADDR': peer})
                event, = self.events('login_failed', ip=expected)
                self.assertEqual(event['request_type'], 'api')
                self.assertNotIn('private', json.dumps(event))

        headers = {'X-Forwarded-For': '203.0.113.1, 198.51.100.5'}
        self.client.post('/login', data={'username': self.admin, 'password': self.password},
                         headers=headers, environ_overrides={'REMOTE_ADDR': '192.0.2.10'})
        self.events('login', ip='198.51.100.5')
        self.client.get('/logout', environ_overrides={'REMOTE_ADDR': '198.51.100.6'})
        self.events('logout', ip='198.51.100.6')

    def test_otp_setup_and_verification(self):
        target = 'otp@example.org'
        ail_users.create_user(target, self.password, self.admin, org_uuid=self.org, role='user', otp=True)
        credentials = {'username': target, 'password': self.password}
        self.client.post('/login', data=credentials)
        self.client.get('/2fa/setup')
        self.events()
        secret = ail_users.get_user_otp_secret(target)
        self.client.post('/2fa/setup', data={'otp': pyotp.TOTP(secret).now()})
        setup, login = self.events('setup_2fa', 'login')
        self.assertNotIn(secret, json.dumps(setup))
        self.assertTrue(login['data']['2fa'])
        self.client.get('/logout')
        self.events('logout')
        self.client.post('/login', data=credentials)
        self.events()
        self.client.post('/2fa', data={'otp': 'invalid-code'})
        failure, = self.events('login_failed')
        self.assertEqual(failure['data'], {'reason': 'invalid_otp'})
        self.client.post('/2fa', data={'otp': pyotp.TOTP(secret).now()})
        login, = self.events('login')
        self.assertEqual(login['user_id'], target)
        self.client.get('/settings/users')
        denial, = self.events('access_denied')
        self.assertEqual(denial['user_id'], target)
        self.assertEqual(denial['model_id'], 'settings_b.users_list')

    def test_expired_challenge_and_locked_login(self):
        with self.client.session_transaction() as session:
            session['user_id'] = self.admin
            session['otp_expire'] = 1
        self.client.post('/2fa', data={'otp': 'invalid-code'})
        event, = self.events('login_failed')
        self.assertEqual(event['data']['reason'], 'expired_2fa_challenge')
        with patch('blueprints.root.LOGIN_MAX_FAILED_ATTEMPTS', 1):
            self.client.post('/login', data={'username': self.admin, 'password': 'wrong-password'})
            self.client.get('/login')
            self.client.post('/login', data={'username': self.admin, 'password': self.password})
            events = self.events('login_failed', 'login_failed')
            self.assertEqual(events[-1]['data']['reason'], 'ip_locked')

    def test_cli_reset_skips_bootstrap(self):
        script = os.path.join(os.environ['AIL_FLASK'], 'create_default_user.py')
        with redirect_stdout(StringIO()):
            runpy.run_path(script, run_name='__main__')
            self.events()
            runpy.run_path(script, run_name='__main__')
        event, = self.events('reset_password')
        self.assertEqual(event['request_type'], 'cli')
        self.assertEqual(event['model_id'], 'admin@admin.test')
        self.assertNotIn('user_id', event)

    def test_api_security_and_user_administration(self):
        self.client.get('/api/v1/ping')
        self.client.get('/api/v1/ping', headers={'Authorization': 'invalid-secret'})
        self.client.get('/api/v1/ping', headers={'X-AIL-AUTH': 'x' * 55})
        failures = self.events('login_failed', 'login_failed', 'login_failed')
        self.assertEqual([e['data']['reason'] for e in failures], ['missing_token', 'malformed_token', 'invalid_token'])
        self.assertNotIn('invalid-secret', json.dumps(failures))
        self.assertNotIn('x' * 55, json.dumps(failures))
        self.assertEqual(self.client.get('/api/v1/ping', headers=self.headers).status_code, 200)
        self.events()
        target = 'api@example.org'
        data = {'id': target, 'password': self.password, 'role': 'user', 'org_uuid': self.org, 'otp': False, 'send_email': False}
        self.client.post('/api/v1/user/create', json=data, headers=self.headers, environ_overrides={'REMOTE_ADDR': '198.51.100.7'})
        event, = self.events('create', ip='198.51.100.7')
        self.assertEqual((event['request_type'], event['user_id'], event['model_id']), ('api', self.admin, target))
        self.assertEqual(event['new']['role'], 'user')
        token = ail_users.get_user_token(target)
        self.client.post('/api/v1/user/create', json=data, headers={'X-AIL-AUTH': token})
        denial, = self.events('access_denied')
        self.assertEqual(denial['user_id'], target)
        self.assertNotIn(token, json.dumps(denial))
        data.update(role='read_only', otp=True)
        self.client.post('/api/v1/user/create', json=data, headers=self.headers)
        edit, = self.events('edit')
        self.assertEqual(edit['old'], {'role': 'user', '2fa': False})
        self.assertEqual(edit['new'], {'role': 'read_only', '2fa': True})
        self.assertTrue(edit['data']['password_reset'])
        self.client.post('/api/v1/user/create', json=data, headers=self.headers)
        reset, = self.events('edit')
        self.assertEqual(reset['data'], {'password_reset': True, 'api_key_rotated': True})
        data['role'] = 'bad-role'
        self.client.post('/api/v1/user/create', json=data, headers=self.headers)
        self.events()

    def test_audit_api_requires_admin_token(self):
        self.login()
        target = 'reader@example.org'
        ail_users.create_user(target, self.password, self.admin, org_uuid=self.org, role='user')
        token = ail_users.get_user_token(target)
        paths = ('events', f'event/{self.cursor}', 'stats')
        for path in paths:
            url = f'/api/v1/audit/{path}'
            # Even an administrator's web session does not authenticate an API call.
            self.assertEqual(self.client.get(url).status_code, 401)
            denied = self.client.get(url, headers={'X-AIL-AUTH': token, 'Authorization': self.token})
            self.assertEqual(denied.status_code, 403)
            self.assertTrue(denied.cache_control.no_store)
            self.assertEqual(denied.json['status'], 'error')
            _, event = self.events('login_failed', 'access_denied')
            self.assertEqual(event['user_id'], target)
            self.assertEqual(event['data'], {'required_role': 'admin'})
            self.assertNotIn(token, json.dumps(event))
            self.assertEqual(self.client.post(url, headers=self.headers).status_code, 405)
        self.assertEqual(self.client.post('/api/v1/audit/search', headers=self.headers).status_code, 404)
        self.events()

    def test_audit_api_pagination_and_access_records(self):
        url = '/api/v1/audit/events'
        start = self.cursor
        self.login()
        login_id = self.cursor
        self.client.get('/logout')
        logout, = self.events('logout')
        response = self.client.get(url, query_string={'after': start, 'limit': 1}, headers={'Authorization': self.token})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.cache_control.no_store)
        first = response.json
        self.assertEqual([event['id'] for event in first['events']], [login_id])
        self.assertEqual(first['next_cursor'], login_id)
        self.assertTrue(first['has_more'])
        listed, = self.events('list')
        self.assertEqual(listed['data'], {'first_id': login_id, 'last_id': login_id, 'nb_results': 1})
        response = self.client.get(url, query_string={'after': first['next_cursor']}, headers=self.headers)
        self.assertEqual(response.json, {'events': [logout, listed], 'next_cursor': listed['id'], 'has_more': False})
        second, = self.events('list')

        # Reading the list record and then polling the tail must let the reader catch up.
        response = self.client.get(url, query_string={'after': listed['id']}, headers=self.headers)
        self.assertEqual(response.json['events'], [second])
        response = self.client.get(url, query_string={'after': second['id']}, headers=self.headers)
        self.assertEqual(response.json, {'events': [], 'next_cursor': second['id'], 'has_more': False})
        self.events()

        response = self.client.get(f"/api/v1/audit/event/{logout['id']}", headers=self.headers)
        self.assertTrue(response.cache_control.no_store)
        self.assertEqual(response.json, logout)
        viewed, = self.events('view')
        self.assertEqual(viewed['model_id'], logout['id'])
        for event in (listed, second, viewed):
            self.assertEqual((event['user_id'], event['model'], event['request_type']), (self.admin, 'audit_log', 'api'))

        response = self.client.get('/api/v1/audit/stats', headers=self.headers)
        self.assertTrue(response.cache_control.no_store)
        self.assertEqual(response.json, {'ail_uuid': logout['ail_uuid'], 'count': audit.count_events(),
                                         'first_id': audit.get_events(count=1)[0]['id'], 'last_id': viewed['id']})
        self.events()

    def test_audit_api_errors(self):
        for path in ('events?limit=0', 'events?limit=1001', 'events?limit=-1', 'events?limit=1.5', 'events?limit=',
                     'events?limit=1&limit=2', 'events?after=$', 'events?after=1', 'events?after=-1-0',
                     'events?after=18446744073709551616-0', 'events?model=user', 'stats?limit=1',
                     'event/1-18446744073709551616', 'event/1-2-3', 'event/+', 'event/0-0?foo=bar'):
            with self.subTest(path=path):
                response = self.client.get(f'/api/v1/audit/{path}', headers=self.headers)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json['status'], 'error')
        response = self.client.get('/api/v1/audit/event/1-0', headers=self.headers)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.cache_control.no_store)
        with patch.object(audit.r_audit, 'xinfo_stream', side_effect=RedisError('private')):
            response = self.client.get('/api/v1/audit/stats', headers=self.headers)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn('private', response.get_data(as_text=True))
        with patch.object(audit.r_audit, 'xrange', return_value=[('1-0', {'event': 'private invalid JSON'})]):
            response = self.client.get('/api/v1/audit/event/1-0', headers=self.headers)
            self.assertEqual(response.status_code, 500)
            self.assertNotIn('private', response.get_data(as_text=True))
        self.events()

    def test_unreadable_audit_event_in_flask(self):
        self.login()
        good = (b'12-1', {b'event': b'{"model":"user","action":"login"}'})
        bad = (b'12-2', {b'event': b'private damaged record\xff'})
        log_file = home / 'logs/flask.log'
        start = log_file.stat().st_size
        with patch.object(audit.r_audit, 'xrevrange', return_value=[bad, good]):
            page = self.client.get('/settings/audit')
            self.assertEqual(page.status_code, 200)
            self.assertIn(b'Skipped 1 unreadable audit event', page.data)
            self.assertIn(b'/settings/audit/event/12-1', page.data)
            self.assertNotIn(b'private damaged record', page.data)
        with patch.object(audit.r_audit, 'xrange', return_value=[good, bad]):
            response = self.client.get('/api/v1/audit/events', headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['skipped_ids'], ['12-2'])
            self.assertEqual(response.json['next_cursor'], '12-2')
            self.assertNotIn(b'private damaged record', response.data)
        with patch.object(audit.r_audit, 'xrange', return_value=[bad]):
            self.assertEqual(self.client.get('/settings/audit/event/12-2').status_code, 500)
            self.assertEqual(self.client.get('/api/v1/audit/event/12-2', headers=self.headers).status_code, 500)
        errors = log_file.read_bytes()[start:]
        self.assertEqual(errors.count(b'ERROR:Invalid audit event at stream ID 12-2'), 4)
        self.assertNotIn(b'private damaged record', errors)
        listed, batch = self.events('list', 'list')
        self.assertEqual(listed['data']['nb_results'], 1)
        self.assertEqual(batch['data'], {'first_id': '12-1', 'last_id': '12-1', 'nb_results': 1})

    def test_audit_ui_admin_access(self):
        routes = ('/settings/audit', '/settings/audit/event/1-0')
        for route in routes:
            response = self.client.get(route, headers=self.headers)
            self.assertEqual(response.status_code, 302)
        reader = 'audit-ui@example.org'
        ail_users.create_user(reader, self.password, self.admin, org_uuid=self.org, role='user')
        self.client.post('/login', data={'username': reader, 'password': self.password})
        self.events('login')
        with patch.object(audit, 'browse_events') as browse, patch.object(audit, 'api_get_event') as lookup:
            for route in routes:
                self.assertEqual(self.client.get(route).status_code, 302)
            browse.assert_not_called()
            lookup.assert_not_called()
        self.events('access_denied', 'access_denied')

    def test_object_permissions_do_not_log_role_denials(self):
        other_org = ail_orgs.create_org(self.admin, 'Other organisation', '').get_uuid()
        analyst = 'other-analyst@example.org'
        ail_users.create_user(analyst, self.password, self.admin, org_uuid=other_org, role='user')
        investigation, status = Investigations.api_add_investigation({'name': 'Restricted', 'user_id': self.admin, 'user_org': self.org,
                                                                     'date': '2026-01-02', 'level': 2})
        self.assertEqual(status, 200)
        tracker, status = Tracker.api_add_tracker({'type': 'word', 'tracked': 'restrictedword', 'level': 0}, self.org, self.admin)
        self.assertEqual(status, 200)
        jar = crawlers.create_cookiejar(self.org, self.admin, level=0)
        dataset = Datasets.create('Restricted', self.admin)
        self.client.post('/login', data={'username': analyst, 'password': self.password})
        self.events('login')
        with patch.object(audit, 'ANALYST_ACTIVITY', 2):
            for path, target in (('/investigation', investigation), ('/tracker/show', tracker['uuid']), ('/crawler/cookiejar/show', jar)):
                self.assertEqual(self.client.get(path, query_string={'uuid': target}).status_code, 403)
            self.assertEqual(self.client.get(f'/objects/datasets/{dataset.id}/delete').status_code, 403)
            headers = {'X-AIL-AUTH': ail_users.get_user_token(analyst)}
            self.assertEqual(self.client.get(f'/api/v1/investigation/{investigation}', headers=headers).status_code, 403)
            self.events()
            self.assertEqual(self.client.get('/trackers/admin').status_code, 302)
            denied, = self.events('access_denied')
            self.assertEqual(denied['data'], {'required_role': 'admin'})

    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_audit_ui_detail_and_search(self):
        self.login()
        settings = BeautifulSoup(self.client.get('/settings/users').data, 'html.parser')
        self.assertEqual(settings.select_one('#nav_audit_logs')['href'], '/settings/audit')
        self.events('view')
        marker = '<script>alert("private")</script>'
        event_id = audit.log('administration', self.admin, 'user', 'edit', self.admin, old={'role': 'user'},
                             new={'role': 'admin'}, data={'note': marker, 'nested': {'token': 'secret-value'}})
        self.events('edit')
        response = self.client.get('/settings/audit')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.cache_control.no_store)
        html = BeautifulSoup(response.data, 'html.parser')
        self.assertIsNone(html.select_one('#side_menu'))
        self.assertEqual(html.select_one('#page-options')['href'], '/settings')
        self.assertIn('Indefinite', html.select_one('#audit-config').get_text())
        self.assertNotIn('private', html.get_text())
        self.assertNotIn(self.token, str(html))
        listed, = self.events('list')
        self.assertEqual((listed['model'], listed['request_type']), ('audit_log', 'web'))
        details_url = html.select_one('.audit-open')['data-url']
        self.assertEqual(details_url, f'/settings/audit/event/{event_id}')
        details = self.client.get(details_url)
        self.assertTrue(details.cache_control.no_store)
        self.assertNotIn(b'secret-value', details.data)
        fragment = BeautifulSoup(details.data, 'html.parser')
        self.assertIsNone(fragment.find('script'))
        self.assertEqual(fragment.select_one('.audit-old').get_text(strip=True), 'user')
        self.assertEqual(fragment.select_one('.audit-new').get_text(strip=True), 'admin')
        self.assertEqual(json.loads(fragment.select_one('details pre').get_text())['data']['note'], marker)
        viewed, = self.events('view')
        self.assertEqual((viewed['model'], viewed['model_id'], viewed['request_type']), ('audit_log', event_id, 'web'))
        self.assertEqual(self.client.get('/settings/audit/event/1-0').status_code, 404)
        self.assertEqual(self.client.get('/settings/audit/event/invalid').status_code, 400)

        csrf = html.select_one('input[name=csrf]')['value']
        data = {'csrf': csrf, 'model_id': 'private-target', 'model': 'tracker'}
        self.assertEqual(self.client.post('/settings/audit', data={'model': 'tracker'}).status_code, 403)
        self.assertEqual(self.client.post('/settings/audit', data=dict(data, ip='invalid')).status_code, 400)
        self.assertEqual(self.client.post('/settings/audit', data=dict(data, cursor='bad')).status_code, 400)
        self.events()
        result = self.client.post('/settings/audit', data=data)
        self.assertEqual(result.status_code, 200)
        self.assertIn(b'No matching events', result.data)
        search, = self.events('search')
        self.assertEqual(search['data'], {'filter_fields': ['model', 'model_id'], 'nb_results': 0})
        self.assertNotIn('private-target', json.dumps(search))

    @patch.object(audit, 'EXAMINE_LIMIT', 2)
    def test_audit_ui_manual_continuation(self):
        self.login()
        target = 'mail::test@example.org'
        for action in ('add_object', 'edit', 'pause'):
            audit.log('administration', self.admin, 'tracker', action, data={'object_gid': target})
        match = self.events('add_object', 'edit', 'pause')[0]
        initial = self.client.get('/settings/audit')
        csrf = BeautifulSoup(initial.data, 'html.parser').select_one('input[name=csrf]')['value']
        self.events('list')
        page = self.client.post('/settings/audit', data={'csrf': csrf, 'action': 'add_object', 'object_gid': target})
        self.events('search')
        html = BeautifulSoup(page.data, 'html.parser')
        self.assertIn('Continue searching older events', html.get_text())
        self.assertIsNone(html.select_one('.audit-open'))
        button = html.select_one('button[name=cursor]')
        page = self.client.post('/settings/audit', data={'csrf': csrf, 'cursor': button['value']})
        html = BeautifulSoup(page.data, 'html.parser')
        self.assertEqual(html.select_one('#audit-object_gid')['value'], target)
        self.assertEqual(html.select_one('.audit-open')['data-url'], f"/settings/audit/event/{match['id']}")
        self.assertIn('Newer events', html.get_text())
        self.events()

    def test_user_controls_and_credentials(self):
        self.login()
        target = 'controls@example.org'
        ail_users.create_user(target, self.password, self.admin, org_uuid=self.org, role='user')
        args = {'user_id': target}
        self.client.get('/settings/user/disable', query_string=args)
        self.client.get('/settings/user/disable', query_string=args)
        self.client.get('/settings/user/enable', query_string=args)
        self.client.get('/settings/user/otp/enable', query_string=args)
        self.client.get('/settings/user/otp/disable', query_string=args)
        self.client.get('/settings/new_user_api_key', query_string=args)
        key = ail_users.get_user_token(target)
        self.client.get('/settings/user/logout', query_string=args)
        self.client.get('/settings/delete_user', query_string=args)
        events = self.events('disable', 'enable', 'enable_2fa', 'disable_2fa', 'regenerate_api_key', 'force_logout', 'delete')
        self.assertNotIn(key, json.dumps(events))
        self.assertEqual(events[-1]['old']['org'], self.org)
        for event in events:
            self.assertEqual((event['user_id'], event['model_id']), (self.admin, target))
        self.client.get('/settings/user/api_key/new')
        self.events('regenerate_api_key')
        self.client.post('/change_password', data={'password1': self.password, 'password2': self.password})
        self.events('change_password')

    def test_web_user_creation_and_role_change(self):
        self.login()
        target = 'web@example.org'
        form = {'username': target, 'user_organisation': f'  {self.org}: Example', 'user_role': 'user',
                'password1': self.password, 'password2': self.password}
        self.client.post('/settings/create_user_post', data=form)
        form.update(user_role='read_only', password1='', password2='')
        self.client.post('/settings/create_user_post', data=form)
        self.client.post('/settings/create_user_post', data=form)
        create, edit = self.events('create', 'edit')
        self.assertEqual(create['model_id'], target)
        self.assertEqual(create['request_type'], 'web')
        self.assertEqual(edit['data'], {'changed_fields': ['role']})
        self.assertEqual(edit['old'], {'role': 'user'})
        self.assertEqual(edit['new'], {'role': 'read_only'})
        self.client.get('/settings/users/logout')
        self.events('force_logout_all')

    def test_sync_and_moderation(self):
        self.login()
        peer = str(uuid4())
        form = {'ail_uuid': peer, 'ail_url': 'wss://example.org:5555', 'ail_description': 'private note',
                'ail_key': 'x' * 56, 'register_key': 'true', 'ail_pull': 'true'}
        with patch('core.ail_2_ail.api_create_ail_instance', return_value=(peer, 200)):
            self.client.post('/settings/ail_2_ail/server/add', data=form)
        event, = self.events('create')
        self.assertEqual(event['model_id'], peer)
        self.assertEqual(event['new'], {'pull': True, 'push': False})
        self.assertNotIn('private note', json.dumps(event))
        self.assertNotIn('x' * 56, json.dumps(event))
        with patch('lib.chats_viewer.api_reject_chat_monitoring_request', side_effect=[({}, 404), ({}, 200)]):
            for _ in range(2):
                self.client.get('/chats/explorer/chat/monitoring/request/reject', query_string={'uuid': peer})
        event, = self.events('reject')
        self.assertEqual(event['model'], 'chat_monitoring_request')

    def test_forum_thread_administration(self):
        self.login()
        form = {'subtype': str(uuid4()), 'id': '123', 'url': 'https://example.org/private'}
        for route, operation in (('url/edit', 'api_update_forum_thread_url'), ('crawl', 'api_enqueue_forum_thread_crawl')):
            with patch(f'lib.forums_viewer.{operation}', side_effect=[({'error': 'missing'}, 404), (form, 200)]):
                for _ in range(2):
                    self.assertEqual(self.client.post(f'/forums/explorer/thread/{route}', data=form).status_code, 302)
        edit, queued = self.events('edit', 'enqueue')
        self.assertEqual(edit['data'], {'changed_fields': ['url']})
        gid = f"forum-thread:{form['subtype']}:123"
        self.assertEqual((edit['model_id'], queued['model_id']), (gid, gid))
        self.assertNotIn('private', json.dumps([edit, queued]))
        self.assertEqual(audit.browse_events({'object_gid': gid})['events'], [queued, edit])

    def test_audit_state_reads_each_metadata_hash_once(self):
        def snapshot(obj, db, key):
            with patch.object(db, 'execute_command', wraps=db.execute_command) as execute:
                state = obj.get_audit_state()
            commands = [call.args[0] for call in execute.call_args_list if call.args[1] == key]
            self.assertEqual(commands, ['HMGET'], key)
            return state

        uid = str(uuid4())
        org = ail_orgs.Organisation(uid)
        org.set_name('Example')
        org.set_org_type('Research')
        state = snapshot(org, ail_orgs.r_serv_db, f'ail:org:{uid}')
        self.assertEqual(state, {'name': 'Example', 'description': None, 'nationality': None, 'sector': None, 'org_type': 'Research'})

        user = ail_users.AILUser(self.admin)
        with patch.object(ail_users, 'is_2fa_enabled', return_value=True):
            state = snapshot(user, ail_users.r_serv_db, f'ail:user:metadata:{self.admin}')
        self.assertEqual(state, {'role': 'admin', 'org': self.org, '2fa': True, 'is_disabled': False})

        dataset = Datasets.create('Evidence', self.admin, description='Example')
        state = snapshot(dataset, Datasets.r_object, f'meta:dataset:{dataset.id}')
        self.assertEqual(state, {'name': 'Evidence', 'description': 'Example'})

        investigation = Investigations.Investigation(uid)
        key = f'investigations:data:{uid}'
        Investigations.r_tracking.hset(key, mapping={'info': 'Incident', 'level': 2, 'analysis': 'invalid', 'date': '2026-01-02'})
        state = snapshot(investigation, Investigations.r_tracking, key)
        self.assertEqual(state, {'name': 'Incident', 'description': '', 'level': 2, 'analysis': 0, 'date': '2026-01-02', 'tags': set()})

        with TemporaryDirectory() as root, patch.object(Tracker, 'get_yara_rules_dir', return_value=root):
            rule = f'custom-rules/{uid}.yar'
            (Path(root) / 'custom-rules').mkdir()
            (Path(root) / rule).write_text('rule example { condition: false }')
            (Path(root) / 'exclude.yar').write_text('rule excluded { condition: false }')
            key = f'tracker:{uid}'
            tracker = Tracker.Tracker(uid)
            Tracker.r_tracker.hset(key, mapping={'type': 'yara', 'tracked': rule, 'filters': '{"item":{}}', 'blocklist': 'exclude.yar'})
            tracker.enable_duplicate_notification_filtering()
            state = snapshot(tracker, Tracker.r_tracker, key)
            self.assertEqual(state['rule_content'], tracker.get_rule_content())
            self.assertEqual(state['blocklist_rule'], tracker.get_blocklist_content())
            self.assertEqual(state['filters'], {'item': {}})
            self.assertEqual(state['level'], 0)
            self.assertIs(state['filter_duplicate_notification'], True)

            key = f'retro_hunt:{uid}'
            Tracker.r_tracker.hset(key, mapping={'name': 'Hunt', 'rule': rule, 'level': 0, 'blocklist': 'exclude.yar'})
            hunt = snapshot(Tracker.RetroHunt(uid), Tracker.r_tracker, key)
            self.assertEqual(hunt['rule_content'], state['rule_content'])
            self.assertEqual(hunt['blocklist_rule'], state['blocklist_rule'])
            self.assertEqual((hunt['level'], hunt['timeout'], hunt['filters']), (1, 30, {}))

    def test_org_lifecycle(self):
        self.login()
        uuid = str(uuid4())
        form = {'uuid': uuid, 'name': 'Example', 'description': 'private note', 'sector': 'CSIRT'}
        self.client.post('/settings/create_org_post', data=form)
        self.client.post('/settings/create_org_post', data=form)
        self.client.post('/settings/organisation/edit', query_string={'uuid': uuid}, data=form)
        form.update(sector='Education', name='School')
        self.client.post('/settings/organisation/edit', query_string={'uuid': uuid}, data=form)
        self.client.get('/settings/delete_org', query_string={'uuid': uuid})
        create, edit, delete = self.events('create', 'edit', 'delete')
        self.assertEqual((create['model'], create['model_id']), ('organisation', uuid))
        self.assertNotIn('private note', json.dumps(create))
        self.assertEqual(edit['data']['changed_fields'], ['name', 'sector'])
        self.assertEqual(edit['old'], {'sector': 'CSIRT'})
        self.assertEqual(delete['old']['sector'], 'Education')

    def test_settings_and_category_switches(self):
        with patch.dict(audit.CATEGORIES, authentication=False):
            self.client.post('/login', data={'username': self.admin, 'password': self.password})
            self.events()
            self.client.get('/settings/passivedns/enable')
            event, = self.events('enable')
            self.assertEqual(event['model'], 'passive_dns')
        with patch.dict(audit.CATEGORIES, administration=False):
            self.client.get('/settings/passivedns/disable')
            self.client.get('/logout')
            self.events('logout')

    def test_admin_settings_and_integration_secrets(self):
        self.login()
        self.client.post('/settings/passivessh/edit', data={'url': 'https://private.example.org', 'user': 'private-user', 'password': self.password})
        self.client.post('/settings/user/edit_flowintel_post', data={'flowintel_url': 'https://private.example.org', 'api_key': 'x' * 60, 'description': 'private-description'})
        self.client.post('/settings/user/edit_flowintel_post', data={'flowintel_url': 'https://private.example.org', 'api_key': 'bad-key'})
        ssh, connection = self.events('edit', 'create')
        self.assertEqual(ssh['model'], 'passive_ssh')
        self.assertEqual(connection['model'], 'flowintel_connection')
        self.assertNotIn('private', json.dumps([ssh, connection]))
        self.assertNotIn('x' * 60, json.dumps(connection))
        self.client.get('/settings/user/flowintel/delete', query_string={'uuid': connection['model_id']})
        self.client.get('/tags/auto_push/thehive/disable')
        self.client.post('/crawler/settings/crawlers_to_launch', data={'nb_captures': '4', 'nb_forum_accounts': 'invalid'})
        delete, disable, limit = self.events('delete', 'disable', 'edit')
        self.assertEqual(delete['model_id'], connection['model_id'])
        self.assertEqual(disable['model_id'], 'thehive')
        self.assertEqual(limit['new'], {'limit': 4})

    def test_analyst_activity_disabled(self):
        self.assertEqual(audit.ANALYST_ACTIVITY, 0)
        with patch.object(Tracker.Tracker, 'get_audit_state') as snapshot:
            result, status = Tracker.api_add_tracker({'type': 'word', 'tracked': 'unaudited'}, self.org, self.admin)
            self.assertEqual(status, 200, result)
            Tracker.api_delete_tracker(result, self.org, self.admin, 'admin')
            snapshot.assert_not_called()
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 1)
    def test_tracker_metadata_and_manual_actions(self):
        actor = self.org, self.admin, 'admin'
        data = {'type': 'word', 'tracked': 'privateword', 'description': 'private note', 'filters': {'item': {}}}
        result, status = Tracker.api_add_tracker(data, self.org, self.admin)
        self.assertEqual(status, 200, result)
        uuid = result['uuid']
        data.update(uuid=uuid, description='private edit')
        self.assertEqual(Tracker.api_edit_tracker(data, *actor)[1], 200)
        Tracker.api_edit_tracker(data, *actor)
        created, edited = self.events('create', 'edit')
        self.assertEqual(created['model_id'], uuid)
        self.assertEqual(created['new']['type'], 'word')
        self.assertNotIn('filters', created['new'])
        self.assertNotIn('private', json.dumps([created, edited]))
        self.assertEqual(edited['data']['changed_fields'], ['description'])
        self.assertNotIn('new', edited)
        tracker = Tracker.Tracker(uuid)
        obj = {'uuid': uuid, 'gid': 'item::test/2026/01/01/example.gz'}
        tracker.add(*obj['gid'].split(':', 2))
        self.events()
        for _ in range(2):
            self.assertEqual(Tracker.api_tracker_object_status_done(obj, *actor)[1], 200)
        status, = self.events('object_status')
        self.assertEqual(status['data']['object_gid'], obj['gid'])
        self.assertEqual(status['old'], {'status': 'unread'})
        self.assertEqual(status['new'], {'status': 'done'})
        Tracker.api_tracker_remove_object(obj, *actor)
        Tracker.api_tracker_add_object(obj, *actor)
        Tracker.api_set_tracker_paused({'uuid': uuid, 'paused': True}, *actor)
        Tracker.api_set_tracker_paused({'uuid': uuid, 'paused': False}, *actor)
        Tracker.api_set_tracker_enabled({'uuid': uuid, 'enabled': False}, 'admin', self.admin)
        Tracker.api_set_tracker_enabled({'uuid': uuid, 'enabled': True}, 'admin', self.admin)
        Tracker.api_delete_tracker(result, *actor)
        events = self.events('remove_object', 'add_object', 'pause', 'resume', 'disable', 'enable', 'delete')
        self.assertNotIn('private', json.dumps(events))
        self.assertTrue(all(e['user_id'] == self.admin and e['model_id'] == uuid for e in events))

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_tracker_object_link_writes(self):
        actor = self.org, self.admin, 'admin'
        uid = Tracker.create_tracker('word', 'linktest', self.org, self.admin, 1, filters={'item': {}})
        tracker = Tracker.Tracker(uid)
        gid = 'item::test/2026/01/01/link.gz'
        obj = {'uuid': uid, 'gid': gid}
        db = Tracker.r_tracker
        with patch.object(db, 'execute_command', wraps=db.execute_command) as execute:
            for date in ('20260101', '20260101', '20260102'):
                self.assertEqual(Tracker.api_tracker_add_object(dict(obj, date=date), *actor), (None, 200))
            self.assertEqual(tracker.get_obj_dates(*gid.split(':', 2)), {'20260101', '20260102'})
            for _ in range(2):
                self.assertEqual(Tracker.api_tracker_remove_object(obj, *actor), (None, 200))
        commands = [call.args[0] for call in execute.call_args_list if call.args[1] == f'obj:trackers:{gid}']
        self.assertEqual(commands, ['SADD', 'SADD', 'SADD', 'SREM', 'SREM'])
        self.assertFalse(tracker.get_obj_dates(*gid.split(':', 2)))
        added, removed = self.events('add_object', 'remove_object')
        for event in (added, removed):
            self.assertEqual(event['data'], {'object_gid': gid})
        self.assertEqual((added['old'], added['new']), ({'linked': False}, {'linked': True}))
        self.assertEqual((removed['old'], removed['new']), (added['new'], added['old']))

    @patch.object(audit, 'ANALYST_ACTIVITY', 1)
    def test_tracker_state_writes(self):
        uid = Tracker.create_tracker('word', 'statetest', self.org, self.admin, 1, filters={'item': {}})
        db = Tracker.r_tracker
        cases = (
            ('pause', 'paused', True, 'trackers:paused', 'SADD'),
            ('disable', 'enabled', False, 'trackers:disabled', 'SADD'),
            ('resume', 'paused', False, 'trackers:paused', 'SREM'),
            ('enable', 'enabled', True, 'trackers:disabled', 'SREM'),
        )
        for action, field, value, key, command in cases:
            with self.subTest(action=action), patch.object(Tracker, 'trigger_trackers_refresh') as refresh:
                data = {'uuid': uid, field: str(value)}
                for _ in range(2):
                    with patch.object(db, 'execute_command', wraps=db.execute_command) as execute:
                        if field == 'enabled':
                            result = Tracker.api_set_tracker_enabled(data, 'admin', self.admin)
                            self.assertEqual(result, ({'uuid': uid, 'enabled': value}, 200))
                        else:
                            result = Tracker.api_set_tracker_paused(data, self.org, self.admin, 'admin')
                            self.assertEqual(result, ({'uuid': uid, 'enabled': action == 'pause', 'paused': value, 'active': False}, 200))
                    # Index maintenance and the API response may read the state after the write.
                    commands = [call.args[0] for call in execute.call_args_list if call.args[1] == key]
                    self.assertEqual(commands[0], command)
                refresh.assert_called_once_with('word')
                active = Tracker.get_trackers_by_tracked_obj_type('word', 'item', 'statetest')
                self.assertEqual(uid in active, action == 'enable')
                event, = self.events(action)
                self.assertEqual(event['data'], {'changed_fields': [field]})
                self.assertEqual((event['old'], event['new']), ({field: not value}, {field: value}))

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_tracker_details(self):
        data = {'type': 'word', 'tracked': 'sampleword', 'description': 'initial',
                'mails': ['destination@example.org'], 'webhook': 'https://example.org/destination'}
        with patch.object(Tracker, 'is_public_http_url', return_value=True):
            result, status = Tracker.api_add_tracker(data, self.org, self.admin)
            self.assertEqual(status, 200, result)
            data.update(uuid=result['uuid'], description='revised')
            Tracker.api_edit_tracker(data, self.org, self.admin, 'admin')
            Tracker.api_delete_tracker(data, self.org, self.admin, 'admin')
        created, edited, deleted = self.events('create', 'edit', 'delete')
        self.assertEqual(created['new']['tracked'], 'sampleword')
        self.assertEqual(edited['old'], {'description': 'initial'})
        self.assertEqual(edited['new'], {'description': 'revised'})
        self.assertEqual(deleted['old']['description'], 'revised')
        self.assertNotIn('destination', json.dumps([created, edited, deleted]))

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_retro_hunt(self):
        self.login()
        actor = self.org, self.admin, 'admin'
        data = {'type': 'yara_custom', 'name': 'Exercise', 'rule': 'rule audit_example { condition: false }'}
        with TemporaryDirectory() as root, patch.object(Tracker, 'get_yara_rules_dir', return_value=root):
            (Path(root) / 'custom-rules').mkdir()
            result, status = Tracker.api_create_retro_hunt_task(data, self.org, self.admin)
            self.assertEqual(status, 200, result)
            uuid = result['uuid']
            Tracker.api_edit_retro_hunt_task({'uuid': uuid, 'name': 'New name', 'level': 1}, *actor)
            with patch.object(Tracker.RetroHunt, 'get_state') as read_state:
                self.assertEqual(Tracker.api_pause_retro_hunt_task(*actor, uuid), (uuid, 200))
                self.assertEqual(Tracker.api_resume_retro_hunt_task(*actor, uuid), (uuid, 200))
                read_state.assert_not_called()
            created, edited, paused, resumed = self.events('create', 'edit', 'pause', 'resume')
            hunt = Tracker.RetroHunt(uuid)
            obj = {'uuid': uuid, 'gid': 'item::test/2026/01/01/example.gz'}
            hunt.run()
            hunt.add(*obj['gid'].split(':', 2))
            hunt.set_progress(50)
            hunt.complete()
            self.assertEqual(hunt.get_progress(), 100)
            self.events()
            Tracker.api_retro_hunt_object_status_read(obj, *actor)
            Tracker.api_retro_hunt_object_status_reject(obj, *actor)
            Tracker.api_retro_hunt_object_status_unread(obj, *actor)
            Tracker.api_retro_hunt_remove_object(obj, *actor)
            read, rejected, unread, removed = self.events('object_status', 'object_status', 'object_status', 'remove_object')
            self.assertEqual([event['new']['status'] for event in (read, rejected, unread)], ['read', 'rejected', 'unread'])
            self.assertEqual(removed['data']['object_gid'], obj['gid'])
            response = self.client.get('/retro_hunt/task/delete', query_string={'uuid': uuid})
            self.assertEqual(response.status_code, 302)
        deleted, = self.events('delete')
        self.assertEqual(created['new']['rule_content'], data['rule'])
        self.assertEqual(edited['new']['name'], 'New name')
        self.assertEqual((paused['old'], paused['new']), ({'state': 'pending'}, {'state': 'paused'}))
        self.assertEqual((resumed['old'], resumed['new']), (paused['new'], paused['old']))
        self.assertEqual(deleted['user_id'], self.admin)
        self.assertEqual(deleted['model_id'], uuid)

    def test_retro_hunt_state_sets(self):
        uid = str(uuid4())
        hunt = Tracker.RetroHunt(uid)
        actor = self.org, self.admin, 'admin', uid
        hunt.create(self.org, self.admin, 1, 'State changes', 'test.yar')

        def check_state(expected):
            self.assertEqual(hunt.get_state(), expected)
            for state in ('pending', 'running', 'paused', 'completed'):
                self.assertEqual(Tracker.r_tracker.sismember(f'retro_hunts:{state}', uid), state == expected, state)

        check_state('pending')
        self.assertEqual(Tracker.api_pause_retro_hunt_task(*actor), (uid, 200))
        check_state('paused')
        self.assertFalse(hunt.complete())
        self.assertTrue(hunt.to_pause())
        self.assertIsNone(Tracker.get_retro_hunt_task_to_start())
        self.assertEqual(Tracker.api_resume_retro_hunt_task(*actor), (uid, 200))
        check_state('pending')
        self.assertEqual(Tracker.api_resume_retro_hunt_task(*actor)[1], 400)
        self.assertEqual(Tracker.get_retro_hunt_task_to_start(), uid)
        check_state('running')
        hunt.complete()
        check_state('completed')
        self.assertEqual(Tracker.api_resume_retro_hunt_task(*actor)[1], 400)
        self.assertIsNone(Tracker.get_retro_hunt_task_to_start())
        self.assertEqual(hunt.get_state(), 'completed')
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 1)
    def test_retro_hunt_pause_audits_committed_retry(self):
        uid = str(uuid4())
        hunt = Tracker.RetroHunt(uid)
        hunt.create(self.org, self.admin, 1, 'Starting', 'test.yar')
        db = Tracker.r_tracker
        transaction = db.transaction
        attempts = []

        def start_during_pause(transition, *args, **kwargs):
            def attempt(pipe):
                result = transition(pipe)
                attempts.append(result)
                if len(attempts) == 1:
                    # Let a worker claim the pending hunt between WATCH and EXEC.
                    with db.client() as worker, patch.object(Tracker, 'r_tracker', worker):
                        self.assertEqual(Tracker.get_retro_hunt_task_to_start(), uid)
                return result
            return transaction(attempt, *args, **kwargs)

        with patch.object(db, 'transaction', start_during_pause):
            self.assertEqual(Tracker.api_pause_retro_hunt_task(self.org, self.admin, 'admin', uid), (uid, 200))
        self.assertEqual(attempts, [('pending', 'paused'), ('running', 'paused')])
        paused, = self.events('pause')
        self.assertEqual(paused['data'], {'changed_fields': ['state']})
        self.assertEqual((paused['old'], paused['new']), ({'state': 'running'}, {'state': 'paused'}))

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_retro_hunt_completed_before_pause(self):
        uid = str(uuid4())
        hunt = Tracker.RetroHunt(uid)
        hunt.create(self.org, self.admin, 1, 'Finishing', 'test.yar')
        self.assertEqual(Tracker.get_retro_hunt_task_to_start(), uid)
        pause = Tracker.RetroHunt.pause

        def finish_before_pause(task):
            self.assertTrue(hunt.complete())
            return pause(task)

        with patch.object(Tracker.RetroHunt, 'pause', finish_before_pause):
            self.assertEqual(Tracker.api_pause_retro_hunt_task(self.org, self.admin, 'admin', uid)[1], 400)
        self.assertEqual(hunt.get_state(), 'completed')
        self.assertFalse(hunt.to_pause())
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_retro_hunt_pause_during_processing(self):
        self.login()
        data = {'type': 'yara_custom', 'name': 'Pause test', 'rule': 'rule pause_example { condition: false }', 'filters': {'item': {}}}
        with TemporaryDirectory() as root, patch.object(Tracker, 'get_yara_rules_dir', return_value=root):
            (Path(root) / 'custom-rules').mkdir()
            result, status = Tracker.api_create_retro_hunt_task(data, self.org, self.admin)
            self.assertEqual(status, 200, result)
            uid = result['uuid']
            hunt = Tracker.RetroHunt(uid)
            self.assertEqual(Tracker.get_retro_hunt_task_to_start(), uid)

            def pause_on_first_item(r_type):
                response = self.client.get('/retro_hunt/task/pause', query_string={'uuid': uid})
                self.assertEqual(response.status_code, 302)
                return b'first'

            first, second = Mock(), Mock()
            first.get_id.return_value = 'first'
            first.get_type.return_value = 'item'
            first.get_subtype.return_value = ''
            first.get_content.side_effect = pause_on_first_item
            second.get_content.return_value = b'second'
            with patch('modules.abstract_module.AILQueue'), patch.object(Retro_Hunt, 'ail_objects') as objects:
                objects.card_objs_iterators.return_value = 2
                objects.obj_iterator.return_value = [first, second]
                Retro_Hunt.Retro_Hunt_Module().compute(uid)
            second.get_content.assert_not_called()
            self.assertEqual(hunt.get_state(), 'paused')
            self.assertEqual(hunt.get_last_analyzed(), 'item::first')
            self.assertTrue(hunt.to_pause())
            self.assertFalse(hunt.is_running())
            self.assertEqual(self.client.get('/retro_hunt/task/resume', query_string={'uuid': uid}).status_code, 302)
            self.assertFalse(hunt.to_pause())
            self.assertEqual(Tracker.get_retro_hunt_task_to_start(), uid)
            hunt.complete()
            self.assertEqual(self.client.get('/retro_hunt/task/resume', query_string={'uuid': uid}).status_code, 400)
            self.events('create', 'pause', 'resume')

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_investigation_actions(self):
        actor = self.org, self.admin, 'admin'
        data = {'name': 'Exercise', 'user_id': self.admin, 'user_org': self.org, 'date': '2026-01-02'}
        before = Investigations.get_all_investigations()
        self.assertEqual(Investigations.api_add_investigation(dict(data, analysis='invalid'))[1], 400)
        self.assertEqual(Investigations.get_all_investigations(), before)
        self.events()
        uuid, status = Investigations.api_add_investigation(data)
        self.assertEqual(status, 200, uuid)
        created, = self.events('create')
        self.assertEqual(created['new']['name'], data['name'])
        with patch.object(audit, 'ANALYST_ACTIVITY', 1):
            self.assertEqual(Investigations.api_get_investigation(*actor, uuid)[1], 200)
            self.events()
        data.update(uuid=uuid, analysis=1)
        with patch.object(Tag, 'are_enabled_tags', return_value=False):
            self.assertEqual(Investigations.api_edit_investigation(*actor, data)[1], 400)
        self.assertEqual(Investigations.Investigation(uuid).get_analysis(), 0)
        self.events()
        Investigations.api_edit_investigation(*actor, data)
        obj = {'uuid': uuid, 'type': 'mail', 'id': 'case@example.org', 'comment': 'First note'}
        Investigations.api_register_object(*actor, obj)
        Investigations.api_register_object(*actor, obj)
        Investigations.api_unregister_object(*actor, obj)
        Investigations.api_delete_investigation(*actor, data)
        edit, add, remove, delete = self.events('edit', 'add_object', 'remove_object', 'delete')
        self.assertEqual(edit['new'], {'analysis': 1})
        self.assertEqual(add['data']['object_gid'], 'mail::case@example.org')
        self.assertEqual(add['old'], {'linked': False, 'comment': None})
        self.assertEqual(add['new'], {'linked': True, 'comment': 'First note'})
        self.assertEqual(remove['old'], add['new'])
        self.assertEqual(remove['new'], add['old'])
        self.assertEqual(delete['old']['analysis'], 1)

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_investigation_object_writes_and_comments(self):
        actor = self.org, self.admin, 'admin'
        uid = Investigations.create_investigation(self.org, self.admin, 1, '2026-01-02', 'Links', '', 0)
        obj = {'uuid': uid, 'type': 'username', 'subtype': 'telegram', 'id': 'case-link'}
        gid = 'username:telegram:case-link'
        db = Investigations.r_tracking

        def update(operation, *, comment='', reads=0):
            with patch.object(db, 'execute_command', wraps=db.execute_command) as execute:
                self.assertEqual(operation(*actor, dict(obj, comment=comment)), (None, 200))
            commands = [call.args for call in execute.call_args_list]
            membership = [args[0] for args in commands if args[1] == f'investigations:objs:{uid}']
            self.assertEqual(membership, ['SADD' if operation == Investigations.api_register_object else 'SREM'])
            self.assertEqual(commands.count(('HGET', f'investigations:objs:comment:{uid}', gid)), reads)

        add = Investigations.api_register_object
        remove = Investigations.api_unregister_object
        update(add)
        update(add)
        linked, = self.events('add_object')
        self.assertEqual(linked['data'], {'object_gid': gid})
        self.assertEqual((linked['old'], linked['new']), ({'linked': False}, {'linked': True}))
        self.assertIn(uid, Investigations.get_obj_investigations(obj['id'], obj['type'], obj['subtype']))

        update(add, comment='First', reads=1)
        update(add, comment='First', reads=1)
        update(add)
        update(add, comment='Second', reads=1)
        first, second = self.events('add_object', 'add_object')
        self.assertEqual((first['old'], first['new']), ({'comment': None}, {'comment': 'First'}))
        self.assertEqual((second['old'], second['new']), ({'comment': 'First'}, {'comment': 'Second'}))

        with patch.object(audit, 'ANALYST_ACTIVITY', 1):
            update(add, comment='Private', reads=1)
            update(remove, reads=1)
            update(remove, reads=1)
        edit, removed = self.events('add_object', 'remove_object')
        self.assertEqual(edit['data'], {'object_gid': gid, 'changed_fields': ['comment']})
        self.assertFalse({'old', 'new'} & edit.keys())
        self.assertEqual(removed['data']['changed_fields'], ['comment', 'linked'])
        self.assertEqual((removed['old'], removed['new']), ({'linked': True}, {'linked': False}))
        self.assertNotIn(uid, Investigations.get_obj_investigations(obj['id'], obj['type'], obj['subtype']))

        with patch.object(audit, 'ANALYST_ACTIVITY', 0):
            update(add, comment='Unaudited')
            update(remove)
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_investigation_comment_read_failure_preserves_membership_change(self):
        uid = Investigations.create_investigation(self.org, self.admin, 1, '2026-01-02', 'Links', '', 0)
        obj = {'uuid': uid, 'type': 'mail', 'id': 'linked@example.org', 'comment': 'Saved'}
        with patch.object(Investigations.Investigation, 'get_objects_comment', side_effect=RedisError('private')):
            with self.assertLogs(audit.logger, level='ERROR') as logs:
                self.assertEqual(Investigations.api_register_object(self.org, self.admin, 'admin', obj), (None, 200))
        self.assertNotIn('private', str(logs.output))
        added, = self.events('add_object')
        self.assertEqual((added['old'], added['new']), ({'linked': False}, {'linked': True}))
        investigation = Investigations.Investigation(uid)
        self.assertEqual(investigation.get_objects_comment('mail::linked@example.org'), 'Saved')
        investigation.delete()
        self.events()

    def test_search_activity_levels(self):
        data = {'user_id': self.admin, 'indexes': [next(iter(search_engine.INDEX_NAMES))],
                'search': 'private query', 'forum_ids': ['private forum']}
        with patch.object(search_engine, 'Engine') as engine, patch.object(search_engine.logger, 'warning') as legacy:
            engine.search.return_value = {'hits': []}
            for level in range(3):
                with patch.object(audit, 'ANALYST_ACTIVITY', level):
                    self.assertEqual(search_engine.api_search(data)[1], 200)
            self.assertEqual(legacy.call_count, 3)
            with patch.object(audit, 'ANALYST_ACTIVITY', 2):
                self.assertEqual(search_engine.api_search(dict(data, indexes=['invalid-index']))[1], 404)
        meta, detailed = self.events('query', 'query')
        self.assertNotIn('private', json.dumps(meta))
        self.assertEqual(meta['data']['nb_results'], 0)
        self.assertEqual(meta['data']['scope'], 'fulltext')
        self.assertEqual(detailed['data']['query'], data['search'])
        self.assertEqual(detailed['data']['filters']['forum_ids'], data['forum_ids'])

    def test_domain_and_participant_queries(self):
        self.login()
        instance = chats_viewer.create_chat_service_instance('telegram')
        chat = Chats.Chat('participants', instance)
        chat.update_daterange('20260102', queue_search=False)
        routes = (
            ('/domains/explorer/onion', {}, 'domain_explorer'),
            ('/domains/date', {'date_from': '20260101', 'date_to': '20260102'}, 'domain_date'),
            ('/domains/explorer/vanity', {}, 'vanity_clusters'),
            ('/domains/explorer/vanity/explore', {'vanity': 'abcd'}, 'vanity_domains'),
            ('/chats/explorer/participants', {'type': 'chat', 'subtype': instance, 'id': chat.id}, 'chat_participants'),
        )
        for path, args, scope in routes:
            with self.subTest(path=path):
                with patch.object(audit, 'ANALYST_ACTIVITY', 2):
                    self.assertEqual(self.client.get(path, query_string=args).status_code, 200)
                self.events()
                for level in (0, 1, 2):
                    with patch.object(audit, 'ANALYST_ACTIVITY', level):
                        response = self.client.get(path, query_string=dict(args, q='private', token='omitted'))
                        self.assertEqual(response.status_code, 200)
                summary, detail = self.events('query', 'query')
                self.assertEqual(summary['data']['scope'], scope)
                self.assertNotIn('private', json.dumps(summary))
                self.assertNotIn('filters', summary['data'])
                self.assertEqual(detail['data']['query'], 'private')
                self.assertNotIn('omitted', json.dumps(detail))
                if scope == 'chat_participants':
                    self.assertEqual(detail['data']['object_gid'], chat.get_global_id())

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_status_reads_do_not_generate_analyst_events(self):
        obj = Usernames.Username('status-check', 'telegram')
        obj.update_daterange('20260102', queue_search=False)
        uid, status = Investigations.api_add_investigation({'name': 'Status', 'user_id': self.admin, 'user_org': self.org, 'date': '2026-01-02'})
        self.assertEqual(status, 200)
        link = {'uuid': uid, 'type': obj.type, 'subtype': 'telegram', 'id': obj.id}
        self.assertEqual(Investigations.api_register_object(self.org, self.admin, 'admin', link)[1], 200)
        self.events('create', 'add_object')
        response = self.client.get(f'/api/v1/investigation/{uid}', headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['objects'], [{'type': obj.type, 'subtype': 'telegram', 'id': obj.id}])
        response = self.client.get('/api/v1/object', query_string={'gid': obj.get_global_id()}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['id'], obj.id)
        self.assertEqual(self.client.get('/api/v1/crawler/captures', headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get('/api/v1/crawler/stats', headers=self.headers).status_code, 200)
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 1)
    @patch.object(Tag.r_tags, 'smembers', wraps=Tag.r_tags.smembers)
    def test_manual_tags(self, smembers):
        self.login()
        args = {'type': 'mail', 'id': 'object@example.org', 'tags': 'private'}
        with patch.object(Tag, 'is_custom_tag_enabled', return_value=True):
            for _ in range(2):
                response = self.client.get('/tag/add_tags', query_string=args, headers={'Referer': '/'})
                self.assertEqual(response.status_code, 302)
        event, = self.events('add_tags')
        self.assertEqual(event['model_id'], 'mail::object@example.org')
        self.assertEqual(event['new'], {'count': 1})
        self.assertNotIn('private', json.dumps(event))
        with patch.object(audit, 'ANALYST_ACTIVITY', 2):
            with patch.object(Tag.r_tags, 'sismember', wraps=Tag.r_tags.sismember) as sismember:
                for _ in range(2):
                    response = self.client.get('/tag/delete_tag', query_string=dict(args, tag='private'), headers={'Referer': '/'})
                    self.assertEqual(response.status_code, 302)
                sismember.assert_not_called()
        removed, = self.events('remove_tag')
        self.assertEqual(removed['old'], {'count': 1, 'tags': ['private']})
        self.assertEqual(removed['new'], {'count': 0, 'tags': []})
        smembers.assert_not_called()

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_tag_batch_records_only_new_tags(self):
        self.login()
        obj_id = 'batch@example.org'
        galaxy = 'misp-galaxy:threat-actor="Example"'
        Tag.add_taxonomy_tag_enabled('tlp', 'tlp:green')
        Tag.add_taxonomy_tag_enabled('tlp', 'tlp:amber')
        Tag.add_galaxy_tag_enabled('threat-actor', galaxy)
        args = {'type': 'mail', 'id': obj_id, 'tags': 'tlp:green'}
        with patch.object(audit, 'ANALYST_ACTIVITY', 0):
            self.assertEqual(self.client.get('/tag/add_tags', query_string=args, headers={'Referer': '/'}).status_code, 302)
        self.events()
        args.update(tags='tlp:green,tlp:amber,tlp:amber', tagsgalaxies=galaxy)
        with patch.object(Tag.r_tags, 'smembers', wraps=Tag.r_tags.smembers) as smembers:
            for _ in range(2):
                response = self.client.get('/tag/add_tags', query_string=args, headers={'Referer': '/'})
                self.assertEqual(response.status_code, 302)
            smembers.assert_not_called()
        added, = self.events('add_tags')
        self.assertEqual(added['old'], {'count': 0, 'tags': []})
        self.assertEqual(added['new'], {'count': 2, 'tags': [galaxy, 'tlp:amber']})
        args.update(tags='tlp:amber,disabled')
        self.assertEqual(self.client.get('/tag/add_tags', query_string=args).status_code, 400)
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_tag_api_keeps_requested_tags_separate_from_changes(self):
        obj_id = 'tag-api@example.org'
        tags = ['existing', 'new']
        with patch.object(Tag, 'is_custom_tag_enabled', return_value=True):
            Tag.api_add_obj_tags(['existing'], object_id=obj_id, object_type='mail')
            added = set()
            result = Tag.api_add_obj_tags(tags, object_id=obj_id, object_type='mail', changed_tags=added)
        self.assertEqual(result, ({'id': obj_id, 'type': 'mail', 'tags': tags}, 200))
        self.assertEqual(added, {'new'})
        self.assertIn(obj_id, Tag.get_tag_objects('new', 'mail'))

        removed = set()
        requested = ['missing', 'new', 'new']
        result = Tag.api_delete_obj_tags(requested, object_id=obj_id, object_type='mail', changed_tags=removed)
        self.assertEqual(result, ({'id': obj_id, 'tags': requested}, 200))
        self.assertEqual(removed, {'new'})
        self.assertNotIn(obj_id, Tag.get_tag_objects('new', 'mail'))
        self.assertEqual(Tag.get_object_tags('mail', obj_id), {'existing'})
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_tag_confirmation(self):
        self.login()
        obj = Usernames.Username('tag-check', 'telegram')
        obj.update_daterange('20260102', queue_search=False)
        automatic = 'infoleak:automatic-detection="mail"'
        confirmed = 'infoleak:analyst-detection="mail"'
        obj.add_tag(automatic)
        obj.add_tag('unrelated')
        self.events()
        args = {'type': obj.type, 'subtype': obj.subtype, 'id': obj.id}
        with patch.object(Tag.r_tags, 'smembers', wraps=Tag.r_tags.smembers) as smembers:
            for tag in ('unrelated', automatic, automatic):
                response = self.client.get('/tag/confirm', query_string=dict(args, tag=tag), headers={'Referer': '/'})
                self.assertEqual(response.status_code, 302)
            smembers.assert_not_called()
        event, = self.events('confirm_tag')
        self.assertEqual(event['model_id'], obj.get_global_id())
        self.assertEqual(event['old'], {'count': 0, 'tags': []})
        self.assertEqual(event['new'], {'count': 1, 'tags': [confirmed]})
        self.assertEqual(obj.get_tags(), {automatic, confirmed, 'unrelated'})

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_tracker_rule_replacement(self):
        self.login()
        form = {'tracker_type': 'yara', 'yara_custom_rule': 'rule original { condition: false }', 'level': 1}
        with TemporaryDirectory() as root, patch.object(Tracker, 'get_yara_rules_dir', return_value=root):
            (Path(root) / 'custom-rules').mkdir()
            response = self.client.post('/tracker/add', data=form)
            self.assertEqual(response.status_code, 302)
            created, = self.events('create')
            self.assertEqual(created['new']['rule_content'], form['yara_custom_rule'])
            form.update(tracker_uuid=created['model_id'], yara_custom_rule='rule revised { condition: false }')
            self.assertEqual(self.client.post('/tracker/edit', data=form).status_code, 302)
            edited, = self.events('edit')
            self.assertEqual(edited['old'], {'rule_content': created['new']['rule_content']})
            self.assertEqual(edited['new'], {'rule_content': form['yara_custom_rule']})
            with patch.object(audit, 'ANALYST_ACTIVITY', 1):
                form['yara_custom_rule'] = 'rule sensitive { condition: false }'
                self.assertEqual(self.client.post('/tracker/edit', data=form).status_code, 302)
                self.client.get('/tracker/delete', query_string={'uuid': created['model_id']})
            edited, deleted = self.events('edit', 'delete')
            self.assertEqual(edited['data']['changed_fields'], ['rule_content'])
            self.assertNotIn('condition:', json.dumps([edited, deleted]))

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_analyst_api_requests(self):
        endpoint = '/api/v1/add/crawler/task'
        data = {'url': 'https://example.org/private', 'depth': 2, 'user_id': 'spoofed'}
        with patch.object(crawlers, 'api_validate_global_urls', return_value=None), patch.object(crawlers, 'create_task', return_value='task-id'):
            self.assertEqual(self.client.post(endpoint, json=data, headers=self.headers).status_code, 200)
            self.client.post(endpoint, json={'urls': ['https://example.org/a', 'https://example.org/b']}, headers=self.headers)
            self.assertEqual(self.client.post(endpoint, json={}, headers=self.headers).status_code, 400)
        single, batch = self.events('create', 'create')
        self.assertEqual(single['user_id'], self.admin)
        self.assertEqual(single['request_type'], 'api')
        self.assertEqual(single['model_id'], 'task-id')
        self.assertEqual(single['data'], {'depth': 2, 'count': 1})
        self.assertNotIn('private', json.dumps(single))
        self.assertEqual(batch['data']['count'], 2)
        self.assertNotIn('model_id', batch)
        with patch.object(image_similarity, 'search_phash', return_value=[]):
            phash = '1234567890abcdef'
            result = self.client.post('/api/v1/image/similarity/phash/search', json={'phash': phash}, headers=self.headers)
            self.assertEqual(result.status_code, 200)
        event, = self.events('query')
        self.assertEqual(event['request_type'], 'api')
        self.assertEqual(event['data']['query'], phash)
        self.assertEqual(self.client.get('/api/v1/version', headers=self.headers).status_code, 200)
        self.events()

    def create_pdf(self):
        with pymupdf.open() as document:
            document.new_page().insert_text((60, 60), f'Private PDF text {uuid4()}')
            content = document.tobytes()
        pdf = PDFs.PDF(sha256(content).hexdigest())
        pdf.create(content)
        return pdf

    def test_manual_pdf_extraction(self):
        self.login()
        pdf = self.create_pdf()
        endpoint = '/pdf/markdown/extract'
        self.assertEqual(self.client.post(endpoint, data={'id': '0' * 64}).status_code, 404)
        with patch.object(PDFs.ail_queues, 'send_message_from_module') as send:
            self.assertEqual(self.client.post(endpoint, data={'id': pdf.id}).status_code, 302)
            send.assert_called_once()
            item_gid = send.call_args.args[1]
        event, = self.events('extract_markdown')
        self.assertEqual((event['user_id'], event['model'], event['model_id']), (self.admin, 'object', pdf.get_global_id()))
        self.assertTrue(item_gid.startswith('item::pdf/'))
        self.assertEqual(event['data'], {'object_gid': item_gid})
        self.assertNotIn('Private PDF text', json.dumps(event))
        with patch.dict(audit.CATEGORIES, administration=False), patch.object(audit, 'ANALYST_ACTIVITY', 2):
            with patch.object(PDFs.PDF, 'extract_markdown', return_value=item_gid.split(':', 2)[2]), patch.object(PDFs.ail_queues, 'send_message_from_module'):
                self.assertEqual(self.client.post(endpoint, data={'id': pdf.id}).status_code, 302)
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 1)
    def test_pdf_translation_tasks(self):
        self.login()
        pdf = self.create_pdf()
        pdf.add_language('fr')
        gid = pdf.get_global_id()
        headers = {'Referer': f'http://localhost/pdf/view?id={pdf.id}'}
        form = {'id': pdf.id, 'target': 'EN_us'}
        self.assertEqual(self.client.post('/pdf/translate', data=dict(form, target='invalid'), headers=headers).status_code, 400)
        self.assertEqual(self.client.post('/pdf/translate', data=form, headers=headers).status_code, 302)
        queued, = self.events('translate')
        task_id, = Language.get_object_tasks_uuid(gid)
        self.assertEqual((queued['user_id'], queued['model'], queued['model_id']), (self.admin, 'object', gid))
        languages = {'source_language': 'fr', 'target_language': 'en-US'}
        self.assertEqual(queued['data'], dict(languages, task_uuid=task_id))
        progress = self.client.get('/pdf/translated/progress', query_string={'id': pdf.id})
        self.assertEqual(progress.status_code, 200)
        delete = '/pdf/translate/task/delete'
        for expected in (302, 404):
            self.assertEqual(self.client.get(delete, query_string={'uuid': task_id}, headers=headers).status_code, expected)
        deleted, = self.events('delete')
        self.assertEqual((deleted['model'], deleted['model_id']), ('translation_task', task_id))
        self.assertEqual(deleted['data'], dict(languages, object_gid=gid))
        self.assertEqual(audit.browse_events({'object_gid': gid})['events'], [deleted, queued])
        self.assertEqual(self.client.post('/pdf/translate', data=form, headers=headers).status_code, 302)
        self.events('translate')
        # Replacing a task and the worker completing it do not count as manual deletions.
        self.assertEqual(self.client.post('/pdf/translate', data=form, headers=headers).status_code, 302)
        self.events('translate')
        task_id, = Language.get_object_tasks_uuid(gid)
        Language.TranslationTask(task_id).complete('private-output.pdf')
        self.events()
        page = BeautifulSoup(self.client.get('/settings/audit').data, 'html.parser')
        self.assertIsNotNone(page.select_one('#audit-model option[value=translation_task]'))
        for action in ('translate', 'edit_language', 'edit_preferred_language', 'extract_markdown'):
            self.assertIsNotNone(page.select_one(f'#audit-action option[value={action}]'))
        self.events('list')

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_manual_translation_forms(self):
        self.login()
        cases = (('/languages/object/translate', Ocrs.Ocr), ('/objects/message/translate', Messages.Message), ('/objects/post/translate', Posts.Post))
        headers = {'Referer': 'http://localhost/'}
        for route, cls in cases:
            obj = cls(str(uuid4()))
            gid = obj.get_global_id()
            fields = {'type': obj.type, 'id': obj.id, 'language_target': 'fr', 'target': 'de', 'translation': 'private translation'}
            with self.subTest(route=route), patch.object(cls, 'exists', return_value=True), patch.object(cls, 'get_objs_container', return_value=set()), \
                    patch.object(Language, 'get_translation_languages', return_value=Language.get_all_languages()):
                obj.add_language('en')
                for bad in (dict(fields, language_target='invalid'), dict(fields, target='invalid'), dict(fields, translation='x' * 200001)):
                    self.assertEqual(self.client.post(route, data=bad, headers=headers).status_code, 400)
                self.assertEqual(obj.get_language(), 'en')
                self.events()
                for _ in range(2):
                    self.assertEqual(self.client.post(route, data=fields, headers=headers).status_code, 302)
                edited, translated = self.events('edit_language', 'translate')
                self.assertEqual(edited['old'], {'language': 'en'})
                self.assertEqual(edited['new'], {'language': 'fr'})
                self.assertEqual(translated['data'], {'source_language': 'fr', 'target_language': 'de'})
                fields['translation'] = 'updated private translation'
                self.assertEqual(self.client.post(route, data=fields, headers=headers).status_code, 302)
                updated, = self.events('translate')
                self.assertEqual(Language.get_object_translation_language(gid, 'de'), fields['translation'])
                for event in (edited, translated, updated):
                    self.assertEqual((event['user_id'], event['model'], event['model_id']), (self.admin, 'object', gid))
                    self.assertNotIn('private', json.dumps(event))
                fields.update(translation='', target="Don't Translate", language_target='es')
                self.assertEqual(self.client.post(route, data=fields, headers=headers).status_code, 302)
                self.events('edit_language')

    def test_language_activity_disabled_and_preference_changes(self):
        self.login()
        pdf = self.create_pdf()
        headers = {'Referer': 'http://localhost/'}
        with patch.object(Language, 'get_translation_languages', return_value=Language.get_all_languages()):
            form = {'type': 'pdf', 'id': pdf.id, 'language_target': 'de'}
            self.assertEqual(self.client.post('/languages/object/translate', data=form).location, f'/pdf/view?id={pdf.id}')
        self.assertEqual(pdf.get_language(), 'de')
        self.assertEqual(self.client.post('/pdf/translate', data={'id': pdf.id, 'target': 'fr'}).location, f'/pdf/view?id={pdf.id}')
        task_id, = Language.get_object_tasks_uuid(pdf.get_global_id())
        self.assertEqual(self.client.get('/pdf/translate/task/delete', query_string={'uuid': task_id}).location, '/objects/pdfs')
        path = '/settings/user/preferred_language/edit'
        self.client.post(path, data={'preferred_language': 'de'})
        self.events()
        with patch.object(audit, 'ANALYST_ACTIVITY', 1):
            for value in ('invalid', 'de', 'pt_br', 'pt-BR'):
                self.assertEqual(self.client.post(path, data={'preferred_language': value}).status_code, 302)
            changed, = self.events('edit_preferred_language')
            self.assertEqual((changed['model'], changed['model_id'], changed['user_id']), ('user', self.admin, self.admin))
            self.assertEqual(changed['old'], {'preferred_language': 'de'})
            self.assertEqual(changed['new'], {'preferred_language': 'pt-BR'})
            with patch.object(PDFs.PDF, 'detect_language', return_value='fr'):
                self.assertEqual(self.client.get('/languages/object/detect/language', query_string=form, headers=headers).status_code, 302)
            self.events()
        self.client.post(path, data={'preferred_language': 'en'})

    def submit_form(self):
        self.login()
        page = self.client.get('/submit/')
        self.assertEqual(page.status_code, 200)
        return BeautifulSoup(page.data, 'html.parser').select_one('input[name=csrf_token]')['value']

    def queue_submission(self, csrf, **fields):
        response = self.client.post('/submit/submit', data=dict(fields, csrf_token=csrf))
        self.assertEqual(response.status_code, 303)
        job_id = response.location.rsplit('/', 1)[-1]
        self.assertEqual(response.location, f'/submit/result/{job_id}')
        self.assertEqual(submissions.status(job_id, self.admin, False)['status'], 'Queued')
        event, = self.events('create')
        self.assertEqual((event['user_id'], event['model'], event['model_id']), (self.admin, 'submission', job_id))
        self.assertNotIn('private', json.dumps(event))
        self.assertNotIn(csrf, json.dumps(event))
        return job_id, event['data']

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_submission_receipts_and_navigation(self):
        csrf = self.submit_form()
        job_id, data = self.queue_submission(csrf, paste_content='private pasted text')
        self.assertEqual(data, {'type': 'text'})
        image = BytesIO()
        Image.new('RGB', (1, 1)).save(image, 'PNG')
        image.seek(0)
        with pymupdf.open() as pdf:
            pdf.new_page()
            document = BytesIO(pdf.tobytes())
        for kind, stream, filename in (('text', BytesIO(b'private file'), 'private.txt'), ('image', image, 'private.png'),
                                       ('pdf', document, 'private.pdf')):
            _, data = self.queue_submission(csrf, file=(stream, filename))
            self.assertEqual(data, {'type': kind})
        known = BytesIO()
        Image.new('RGB', (1, 1)).save(known, 'PNG')
        known.seek(0)
        digest = sha256(known.getvalue()).hexdigest()
        with patch.object(submissions.Images.Image, 'exists', return_value=True):
            _, data = self.queue_submission(csrf, file=(known, 'private.png'))
        self.assertEqual(data, {'type': 'image', 'object_gid': f'image::{digest}'})
        with patch.dict(audit.CATEGORIES, navigation=True):
            for path in ('/submit/history', '/submit/all'):
                self.assertEqual(self.client.get(path).status_code, 200)
            self.events('view', 'view')
            url = f'/submit/result/{job_id}'
            headers = {'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-User': '?1'}
            self.assertEqual(self.client.get(url, headers=headers).status_code, 200)
            viewed, = self.events('view')
            self.assertEqual((viewed['model'], viewed['model_id']), ('submission', job_id))
            self.assertNotIn('private', json.dumps(viewed))
            self.assertEqual(self.client.get(url, headers={'Sec-Fetch-Mode': 'navigate'}).status_code, 200)
            self.assertEqual(self.client.get('/submit/status', query_string={'submission': job_id}).json['status'], 'Queued')
            self.assertEqual(self.client.get(f'/submit/result/{uuid4()}').status_code, 404)
            self.events()
        page = self.client.get('/settings/audit')
        self.assertIn(f'href="{url}"', page.get_data(as_text=True))
        self.events('list')

    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_private_submission_access(self):
        job_id = submissions.submit(self.admin, 'private', [])
        analyst = 'submit-user@example.org'
        ail_users.create_user(analyst, self.password, self.admin, org_uuid=self.org, role='user')
        self.client.post('/login', data={'username': analyst, 'password': self.password})
        self.events('login')
        self.assertEqual(self.client.get(f'/submit/result/{job_id}').status_code, 404)
        self.assertEqual(self.client.get('/submit/status', query_string={'submission': job_id}).status_code, 404)
        self.assertEqual(self.client.get('/submit/all').status_code, 403)
        denied, = self.events('access_denied')
        self.assertEqual((denied['user_id'], denied['model_id']), (analyst, 'submit.all_submissions'))
        self.assertEqual(denied['data'], {'required_role': 'admin'})
        self.assertNotIn(job_id, json.dumps(denied))

    def test_submission_disabled_rejected_and_enqueue_failure(self):
        csrf = self.submit_form()
        endpoint = '/submit/submit'
        self.assertEqual(self.client.post(endpoint, data={'csrf_token': csrf, 'paste_content': 'private'}).status_code, 303)
        with patch.object(audit, 'ANALYST_ACTIVITY', 2):
            self.assertEqual(self.client.post(endpoint, data={'paste_content': 'private'}).status_code, 403)
            for fields in ({}, {'paste_content': 'private', 'owner': 'other'}, {'file': (BytesIO(b'invalid'), 'private.png')},
                           {'paste_content': 'private', 'archive_password': 'private'}, {'file': (BytesIO(b'zip'), 'private.zip')}):
                response = self.client.post(endpoint, data=dict(fields, csrf_token=csrf))
                self.assertEqual(response.status_code, 400)
            with patch.object(submissions.db, 'pipeline') as pipeline:
                pipeline.return_value.__enter__.return_value.execute.side_effect = RedisError('unavailable')
                with self.assertRaises(RedisError):
                    self.client.post(endpoint, data={'csrf_token': csrf, 'paste_content': 'private'})
        self.events()

    @patch.object(audit, 'ANALYST_ACTIVITY', 1)
    def test_dataset_submission_and_worker(self):
        csrf = self.submit_form()
        archive = BytesIO()
        with ZipFile(archive, 'w') as bundle:
            bundle.writestr('private.bin', b'private data')
        archive.seek(0)
        files = [(archive, 'private.zip'), (BytesIO(b'private data'), 'private.dat')]
        job_id, data = self.queue_submission(csrf, file=files, dataset_name='private dataset', archive_password='private password')
        gid = submissions.result(job_id, self.admin, False)['root']
        self.assertEqual(data, {'type': 'dataset', 'object_gid': gid, 'new_dataset': True, 'count': 2})
        self.assertTrue(gid.startswith('dataset::'))
        queue = Mock()
        for _ in range(2):
            self.assertTrue(submissions.process(job_id, queue))
        self.assertEqual(submissions.status(job_id, self.admin, False)['status'], 'Ready')
        self.events()
        dataset = Datasets.Dataset(gid.split(':', 2)[2])
        parent = dataset.get_entries()[0]['uuid']
        other, data = self.queue_submission(csrf, file=(BytesIO(b'private'), 'private.txt'), dataset=dataset.id, parent=parent)
        self.assertEqual(data, {'type': 'dataset', 'object_gid': gid, 'new_dataset': False, 'count': 1, 'parent_uuid': parent})
        self.assertEqual([row['model_id'] for row in audit.browse_events({'object_gid': gid})['events']], [other, job_id])

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_dataset_inventory_and_changes(self):
        self.login()
        dataset = Datasets.create('Initial', self.admin)
        entry = dataset.add_entry(str(uuid4()), 'private-file.bin', 'file')
        gid = dataset.get_global_id()
        inventory = f'/objects/dataset/{dataset.id}'
        base = f'/objects/datasets/{dataset.id}'
        with patch.dict(audit.CATEGORIES, navigation=True):
            self.assertEqual(self.client.get(inventory, query_string={'q': 'private'}).status_code, 200)
            self.assertEqual(self.client.get(inventory, query_string={'view': 'submissions'}).status_code, 200)
            self.assertEqual(self.client.get('/submit/status', query_string={'dataset': dataset.id}).status_code, 200)
            self.assertEqual(self.client.get(f'{base}/finding-counts').status_code, 200)
            query, view, history = self.events('query', 'view', 'view')
            self.assertEqual(query['data'], {'scope': 'dataset', 'object_gid': gid, 'query': 'private', 'nb_results': 1})
            for event in (view, history):
                self.assertEqual((event['model'], event['model_id']), ('object', gid))
        page = self.client.get(f'{base}/edit')
        csrf = BeautifulSoup(page.data, 'html.parser').select_one('input[name=csrf_token]')['value']
        fields = {'csrf_token': csrf, 'name': '', 'description': ''}
        self.assertEqual(self.client.post(f'{base}/edit', data=fields).status_code, 400)
        fields['name'] = 'Renamed'
        for _ in range(2):
            self.assertEqual(self.client.post(f'{base}/edit', data=fields).status_code, 303)
        edited, = self.events('edit')
        self.assertEqual((edited['old'], edited['new']), ({'name': 'Initial'}, {'name': 'Renamed'}))
        remove = f'{base}/entries/{entry.uuid}/remove'
        for confirm, expected in (('invalid', 400), (entry.uuid, 303)):
            self.assertEqual(self.client.post(remove, data={'csrf_token': csrf, 'confirm': confirm}).status_code, expected)
        removed, = self.events('remove_entry')
        self.assertEqual(removed['data'], {'entry_uuid': entry.uuid})
        with patch.object(audit, 'ANALYST_ACTIVITY', 0):
            self.assertEqual(self.client.post(f'{base}/delete', data={'csrf_token': csrf, 'confirm': dataset.id}).status_code, 303)
        deleted, = self.events('delete')
        for event in (edited, removed, deleted):
            self.assertEqual((event['model'], event['model_id']), ('object', gid))
            self.assertNotIn('private-file.bin', json.dumps(event))

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_investigation_export(self):
        self.login()
        uuid, status = Investigations.api_add_investigation({'name': 'Export', 'user_id': self.admin, 'user_org': self.org, 'date': '2026-01-02'})
        self.assertEqual(status, 200)
        with patch.object(import_export.misp_exporter_investigation, 'export', return_value='{"info": "private"}'):
            result = self.client.post('/investigation/misp/export', data={'investigation_uuid': uuid})
            self.assertEqual(result.status_code, 200)
            result.close()
        _, exported = self.events('create', 'export')
        self.assertEqual(exported['model_id'], uuid)
        self.assertEqual(exported['data'], {'format': 'json'})
        self.assertNotIn('private', json.dumps(exported))

    def test_navigation_switches_and_background_requests(self):
        self.assertFalse(audit.is_enabled('navigation'))
        self.login()
        self.assertEqual(self.client.get('/search/advanced').status_code, 200)
        with patch.dict(audit.CATEGORIES, navigation=True), patch.object(audit, 'ENABLED', False):
            self.assertEqual(self.client.get('/search/advanced').status_code, 200)
        with patch.dict(audit.CATEGORIES, navigation=True):
            self.assertEqual(app.test_client().get('/search/advanced').status_code, 302)
            for headers in ({'X-Requested-With': 'XMLHttpRequest'}, {'Sec-Fetch-Dest': 'empty'},
                            {'Sec-Fetch-Mode': 'cors'}, {'Sec-Purpose': 'prefetch;prerender'}, {'Purpose': 'prefetch'}):
                self.assertEqual(self.client.get('/search/advanced', headers=headers).status_code, 200)
            self.assertEqual(self.client.head('/search/advanced').status_code, 200)
            self.assertEqual(self.client.get('/api/v1/version', headers=self.headers).status_code, 200)
            self.assertEqual(self.client.get('/investigation/all/selector_json').status_code, 200)
            self.assertEqual(self.client.get('/object/item').status_code, 404)
            self.assertEqual(self.client.get('/role').status_code, 403)
            self.assertEqual(self.client.get('/showsavedpaste/?paste=unknown').status_code, 302)
            self.assertEqual(self.client.get('/change_password').status_code, 200)
            self.events()
            response = self.client.get('/', query_string={'id': 'private', 'token': self.token},
                                       headers={'Sec-Fetch-Dest': 'document', 'Sec-Fetch-Mode': 'navigate', 'Referer': 'https://example.org/private'})
            self.assertEqual(response.status_code, 200)
        event, = self.events('view')
        self.assertEqual(event['user_id'], self.admin)
        self.assertEqual(event['org_uuid'], self.org)
        self.assertEqual(event['request_type'], 'web')
        self.assertEqual((event['model'], event['model_id']), ('endpoint', 'dashboard.index'))
        self.assertNotIn('private', json.dumps(event))
        self.assertNotIn('data', event)

    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_navigation_search_privacy(self):
        self.login()
        self.client.environ_base['REMOTE_ADDR'] = '2001:db8::8'
        query = {'q': 'private search', 'forums': 'private forum', 'token': self.token}
        with patch.object(search_engine, 'Engine') as engine, patch.object(search_engine.logger, 'warning'):
            engine.search.return_value = {'hits': []}
            for level in (0, 1, 2):
                with patch.object(audit, 'ANALYST_ACTIVITY', level):
                    self.assertEqual(self.client.get('/search', query_string=query).status_code, 200)
                actions = ('query', 'view') if level else ('view',)
                events = self.events(*actions, ip='2001:db8::8')
                self.assertEqual(events[-1]['model_id'], 'search_b.search_dashboard')
                self.assertNotIn('private', json.dumps(events[-1]))
                if level == 2:
                    self.assertEqual(events[0]['data']['query'], query['q'])
                else:
                    self.assertNotIn('private', json.dumps(events))

    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_navigation_object_ids(self):
        self.login()
        obj = Usernames.Username('sample:account', 'telegram')
        obj.update_daterange('20260102', queue_search=False)
        gid = obj.get_global_id()
        redirected = self.client.get('/object/gid', query_string={'gid': gid}, follow_redirects=True)
        self.assertEqual(redirected.status_code, 200)
        args = {'type': 'username', 'subtype': 'telegram', 'id': obj.id, 'hidden': 'private'}
        self.assertEqual(self.client.get('/relationship/show', query_string=args).status_code, 200)
        domain = Domains.Domain('sample.example.org')
        domain.update_daterange('20260102')
        self.assertEqual(self.client.post('/crawlers/showDomain', data={'in_show_domain': domain.id}).status_code, 200)
        graph, relations, detail = self.events('view', 'view', 'view')
        for event, target, endpoint in ((graph, gid, 'correlation.show_correlation'),
                                        (relations, gid, 'correlation.show_relationship'),
                                        (detail, domain.get_global_id(), 'crawler_splash.showDomain')):
            self.assertEqual(event['model'], 'object')
            self.assertEqual(event['model_id'], target)
            self.assertEqual(event['data'], {'endpoint': endpoint})
            self.assertNotIn('private', json.dumps(event))

    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_navigation_training_targets(self):
        self.login()
        self.assertFalse(audit.is_enabled('analyst'))
        tracker, status = Tracker.api_add_tracker({'type': 'word', 'tracked': 'privateword'}, self.org, self.admin)
        self.assertEqual(status, 200)
        case, status = Investigations.api_add_investigation({'name': 'private', 'user_id': self.admin, 'user_org': self.org, 'date': '2026-01-02'})
        self.assertEqual(status, 200)
        with TemporaryDirectory() as root, patch.object(Tracker, 'get_yara_rules_dir', return_value=root):
            (Path(root) / 'custom-rules').mkdir()
            hunt, status = Tracker.api_create_retro_hunt_task({'type': 'yara_custom', 'name': 'private', 'rule': 'rule private_example { condition: false }'}, self.org, self.admin)
            self.assertEqual(status, 200)
            self.events()
            for path, model, uuid in (('/tracker/show', 'tracker', tracker['uuid']),
                                      ('/retro_hunt/task/show', 'retro_hunt', hunt['uuid']),
                                      ('/investigation', 'investigation', case)):
                response = self.client.get(path, query_string={'uuid': uuid, 'misp_url': 'https://example.org/private'})
                self.assertEqual(response.status_code, 200)
                event, = self.events('view')
                self.assertEqual((event['model'], event['model_id']), (model, uuid))
                self.assertNotIn('private', json.dumps(event))
            Tracker.api_delete_retro_hunt_task(self.org, self.admin, 'admin', hunt['uuid'])
        self.assertEqual(self.client.get('/tracker/show', query_string={'uuid': str(uuid4())}).status_code, 404)
        with patch.object(Investigations, 'api_check_investigation_acl', return_value=({'reason': 'Access Denied'}, 403)):
            self.assertEqual(self.client.get('/investigation', query_string={'uuid': case}).status_code, 403)
        self.events()

    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_navigation_item_and_preview(self):
        self.login()
        item_id = 'exercise/2026/01/02/sample.gz'
        item_path = home / 'PASTES' / item_id
        item_path.parent.mkdir(parents=True, exist_ok=True)
        item_path.write_bytes(gzip.compress(b'private content'))
        self.assertEqual(self.client.get('/objects/item/preview', query_string={'id': item_id}).status_code, 200)
        with self.client.get('/objects/item/download', query_string={'id': item_id}) as download:
            self.assertEqual(download.status_code, 200)
        self.events()
        response = self.client.get('/showsavedpaste/', query_string={'paste': item_id}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        event, = self.events('view')
        self.assertEqual(event['model_id'], f'item::{item_id}')
        self.assertEqual(event['data'], {'endpoint': 'objects_item.showItem'})
        self.assertNotIn('private', json.dumps(event))

    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_navigation_forum_list_and_details(self):
        self.login()
        forum = Forums.Forum(str(uuid4())).create('manual', name='private name')
        subforum = Subforums.Subforum('training', forum.id).create(name='private subforum', parent_global_id=forum.get_global_id())
        self.assertEqual(self.client.get('/forums/explorer').status_code, 200)
        self.assertEqual(self.client.get('/forums/explorer', query_string={'id': forum.id}).status_code, 200)
        self.assertEqual(self.client.get('/forums/explorer/subforum', query_string={'id': subforum.id, 'subtype': forum.id}).status_code, 200)
        listing, detail, child = self.events('view', 'view', 'view')
        self.assertEqual((listing['model'], listing['model_id']), ('endpoint', 'forums_explorer.forum_explorer_forums'))
        self.assertEqual(detail['model_id'], forum.get_global_id())
        self.assertEqual(child['model_id'], subforum.get_global_id())
        self.assertNotIn('private', json.dumps([listing, detail, child]))

    @patch.dict(audit.CATEGORIES, navigation=True)
    def test_navigation_chat(self):
        self.login()
        instance = chats_viewer.create_chat_service_instance('telegram')
        chat = Chats.Chat('example', instance)
        chat.update_daterange('20260102', queue_search=False)
        chat.set_name('private title')
        self.assertEqual(self.client.get('/chats/explorer/instances', query_string={'subtype': instance}).status_code, 200)
        args = {'subtype': instance, 'id': chat.id}
        self.assertEqual(self.client.get('/chats/explorer/chat', query_string=args).status_code, 200)
        self.assertEqual(self.client.get('/chats/explorer/participants', query_string=dict(args, type='chat', q='private search')).status_code, 200)
        service, conversation, members = self.events('view', 'view', 'view')
        self.assertEqual((service['model'], service['model_id']), ('chat_instance', instance))
        self.assertEqual(conversation['model_id'], chat.get_global_id())
        self.assertEqual(members['model_id'], chat.get_global_id())
        self.assertNotIn('private', json.dumps([service, conversation, members]))

    def test_api_crawler_admin(self):
        endpoint = '/api/v1/crawler/blacklist'
        self.client.post(endpoint + '/add', json={'domain': 'Example.org'}, headers=self.headers)
        self.client.post(endpoint + '/add', json={'domain': 'example.org'}, headers=self.headers)
        self.client.delete(endpoint + '/delete/example.org', headers=self.headers)
        for event in self.events('add', 'delete'):
            self.assertEqual(event['request_type'], 'api')
            self.assertEqual(event['user_id'], self.admin)
            self.assertEqual(event['model_id'], 'example.org')

    @patch.object(audit, 'ANALYST_ACTIVITY', 2)
    def test_cookiejar_activity_omits_browser_data(self):
        self.login()
        with self.client.session_transaction() as session:
            session['cookiejar_import_csrf'] = 'private-csrf'
        form = {'csrf_token': 'private-csrf', 'description': 'private description'}
        response = self.client.post('/crawler/cookiejar/add_post', data=form)
        self.assertEqual(response.status_code, 302)
        created, = self.events('create')
        jar = crawlers.Cookiejar(created['model_id'])
        self.assertTrue(jar.exists())
        args = {'uuid': jar.uuid}
        cookie = {'name': 'private-name', 'value': 'private-value'}
        with patch.object(audit, 'ANALYST_ACTIVITY', 0):
            self.client.get('/crawler/cookiejar/edit', query_string=dict(args, description='disabled'))
        self.assertEqual(self.client.post('/crawler/cookiejar/cookie/manual_add_post', data={'cookiejar_uuid': jar.uuid}).status_code, 400)
        self.events()
        self.client.get('/crawler/cookiejar/edit', query_string=dict(args, description='private note'))
        self.client.post('/crawler/cookiejar/cookie/manual_add_post', data=dict(cookie, cookiejar_uuid=jar.uuid))
        cookie_uuid, = jar.get_cookies_uuid()
        self.client.post('/crawler/cookie/edit_post', data=dict(cookie, cookie_uuid=cookie_uuid, value='private-edit'))
        self.client.get('/crawler/cookie/delete', query_string={'uuid': cookie_uuid})
        export = json.dumps([{'Name raw': 'private-name', 'Content raw': 'private-value'}])
        form = {'cookiejar_uuid': jar.uuid, 'file': (BytesIO(export.encode()), 'cookies.json')}
        response = self.client.post('/crawler/cookiejar/cookie/json_add_post', data=form)
        self.assertIn(f'?uuid={jar.uuid}', response.location)
        with TemporaryDirectory() as root, patch.object(crawlers, 'COOKIEJAR_LOCAL_STORAGE', root):
            endpoint = '/api/v1/lacus/cookiejar/import'
            payload = dict(args, url='https://example.org/private', storage={'cookies': [cookie]})
            self.assertEqual(self.client.post(endpoint, json={}, headers=self.headers).status_code, 400)
            self.assertEqual(self.client.post(endpoint, json=payload, headers=self.headers).status_code, 200)
            self.client.get('/crawler/cookiejar/local_storage/delete', query_string=args)
            self.client.get('/crawler/cookiejar/delete', query_string=args)
        events = self.events('edit', 'add_cookie', 'edit_cookie', 'delete_cookie', 'import', 'import', 'delete_local_storage', 'delete')
        self.assertEqual(events[5]['request_type'], 'api')
        for event in [created, *events]:
            self.assertEqual((event['user_id'], event['model'], event['model_id']), (self.admin, 'cookiejar', jar.uuid))
            self.assertNotIn('private', json.dumps(event))
            self.assertFalse({'data', 'old', 'new'} & event.keys())


if __name__ == '__main__':
    unittest.main()
