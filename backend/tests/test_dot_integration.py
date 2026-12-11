"""Mac別の許可、認証の失効と通常起動からの復元を隔離して確認する。"""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app import create_app, db
from dot_connection import permission
from test_backend import DatabaseTestCase


class DotIntegrationTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / 'private'
        self.app.extensions['dot_directory'] = self.directory
        self.scheduler = patch('app.external_scheduler.start_external_scheduler')
        self.scheduler.start()
        self.addCleanup(self.scheduler.stop)

    def set_enabled(self, enabled):
        return self.client.patch('/api/settings/dot', json={'enabled': enabled})

    def test_disabled_by_default_then_authenticated_and_revoked(self):
        self.assertEqual(self.client.get('/api/settings/dot').json, {'enabled': False})
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.set_enabled(True).json, {'enabled': True})
        saved = permission(self.directory)
        token = saved['token']
        headers = {'Authorization': 'Bearer ' + token}
        self.assertEqual(self.client.get('/api/external/v1/activities', headers=headers).status_code, 200)
        self.assertEqual(self.client.get('/api/external/v1/activities').status_code, 401)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.directory / 'permission.json').stat().st_mode), 0o600)
        self.assertNotIn(token, self.client.get('/api/settings/dot').get_data(as_text=True))
        self.assertNotIn(token, self.client.get('/api/settings/local').get_data(as_text=True))
        self.assertEqual(self.set_enabled(False).json, {'enabled': False})
        self.app.config['EXTERNAL_API_TOKEN'] = token
        self.assertEqual(self.client.get('/api/external/v1/activities', headers=headers).status_code, 503)
        self.assertEqual(self.set_enabled(True).status_code, 200)
        self.assertNotEqual(permission(self.directory)['token'], token)
        self.assertEqual(self.client.get('/api/external/v1/activities', headers=headers).status_code, 401)

    def test_browser_origins_remote_clients_and_invalid_values_cannot_enable(self):
        for data in ({'enabled': 'true'}, {'enabled': True, 'token': 'supplied'}, None):
            self.assertEqual(self.client.patch('/api/settings/dot', json=data).status_code, 400)
        response = self.client.patch('/api/settings/dot', json={'enabled': True},
                                     headers={'Origin': 'https://example.com'})
        self.assertEqual(response.status_code, 403)
        self.client.put('/api/lan/settings', json={'enabled': True, 'password': 'test-password'})
        remote = dict(environ_overrides={'REMOTE_ADDR': '192.168.1.2'},
                      base_url='http://192.168.1.1', headers={'X-Chronoloft': '1'})
        self.client.post('/api/auth/login', json={'password': 'test-password'}, **remote)
        self.assertEqual(self.client.patch('/api/settings/dot', json={'enabled': True}, **remote).status_code, 403)
        self.assertFalse(self.directory.exists())

    def test_unsafe_or_corrupted_credentials_fail_closed(self):
        self.set_enabled(True)
        token = permission(self.directory)['token']
        self.app.config['EXTERNAL_API_TOKEN'] = token
        file = self.directory / 'permission.json'
        for contents in ('null', '{', json.dumps({'enabled': True, 'token': 123}),
                         json.dumps({'enabled': True, 'token': 'short'})):
            file.write_text(contents)
            self.assertEqual(self.client.get('/api/external/v1/activities',
                headers={'Authorization': 'Bearer ' + token}).status_code, 503)
            self.assertEqual(self.client.get('/api/settings/dot').status_code, 503)
        self.assertEqual(self.set_enabled(False).json, {'enabled': False})

    def test_disabled_permission_suspends_scheduled_operations(self):
        from app.external_scheduler import run_scheduler_cycle
        self.set_enabled(False)
        with patch('app.external_scheduler.process_due_schedules') as process:
            run_scheduler_cycle(self.app)
            process.assert_not_called()

    def test_failed_connection_save_does_not_grant_permission(self):
        with patch('app.dot_integration.write_private', side_effect=OSError('試験用の保存失敗')):
            self.assertEqual(self.set_enabled(True).status_code, 503)
        self.assertIsNone(permission(self.directory))
        self.assertEqual(self.client.get('/api/settings/dot').json, {'enabled': False})

    def test_disabling_keeps_the_current_timer_running(self):
        from app.models import StopwatchSession
        self.set_enabled(True)
        token = permission(self.directory)['token']
        response = self.client.post('/api/external/v1/sessions', json={'activity_id': self.activity_id},
                                    headers={'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'test-permission'})
        self.assertEqual(response.status_code, 201, response.json)
        before = response.json['item']
        self.assertEqual(self.set_enabled(False).status_code, 200)
        timer = db.session.get(StopwatchSession, before['id'])
        self.assertEqual((timer.status, timer.started_at, timer.revision),
                         ('running', before['started_at'], before['revision']))

    def test_cli_rejects_a_port_not_owned_by_the_registered_process(self):
        from types import SimpleNamespace
        from dot_connection import local_app_connection
        self.set_enabled(True)
        with patch('dot_connection.connection_directory', return_value=self.directory), \
                patch('dot_connection.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='p999999\n')):
            with self.assertRaisesRegex(ValueError, '通常起動'):
                local_app_connection()


class NormalStartupTests(unittest.TestCase):
    def test_normal_main_startup_reuses_permission_and_disable_survives_restart(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(__file__).resolve().parents[2]
            env = {**os.environ, 'HOME': home, 'CFFIXED_USER_HOME': home}
            env['PYTHONPATH'] = os.pathsep.join((str(root / 'backend'), env.get('PYTHONPATH', '')))
            env.pop('CHRONOLOFT_EXTERNAL_API_TOKEN', None)
            env.pop('CHRONOLOFT_DEV_DISCORD', None)
            for mode in ('enable', 'reconnect', 'disable', 'disabled'):
                with self.subTest(mode=mode):
                    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--normal-start', mode],
                                            cwd=root, env=env, capture_output=True, text=True, timeout=25)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn('normal-start-ok', result.stdout)


def run_normal_start(mode):
    import runpy
    from types import SimpleNamespace
    from flask import Flask
    from unittest.mock import Mock

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    import backend.app as app_module
    import backend.dot_connection as credentials
    import dot_connection
    from backend.app.dot_integration import external_token

    assert Path(app_module.get_os_db_path()).is_relative_to(Path(os.environ['HOME']))
    assert credentials.connection_directory().is_relative_to(Path(os.environ['HOME']))
    captured = []
    original_create = app_module.create_app

    def create():
        app = original_create()
        captured.append(app)
        return app

    class Event:
        def __iadd__(self, callback):
            return self

    def exercise(**kwargs):
        app, = captured
        client = app.test_client()
        client.patch('/api/settings/local', json={'groupExclusions': {}, 'activityExclusions': {}})
        assert not os.environ.get('CHRONOLOFT_EXTERNAL_API_TOKEN')
        expected_port = 5181 if mode == 'reconnect' else 5180
        assert app.config['API_PORT'] == expected_port
        assert client.get('/api/settings/dot').json == {'enabled': mode in ('reconnect', 'disable')}
        if mode in ('enable', 'disable'):
            response = client.patch('/api/settings/dot', json={'enabled': mode == 'enable'})
            assert response.status_code == 200, response.json
        token = external_token(app)
        if mode in ('enable', 'reconnect'):
            # TCP待受は代替しているため、PIDとポートの照合結果も試験用に与える。
            listener = SimpleNamespace(returncode=0, stdout=f'p{os.getpid()}\n')
            with patch.object(dot_connection.subprocess, 'run', return_value=listener):
                url, secret = dot_connection.local_app_connection()
                from local_activity import mac_profile_client
                cli = mac_profile_client()
            assert url == f'http://127.0.0.1:{expected_port}' and secret == token
            assert cli.url == url + '/api/external/v1' and cli.token == token
            assert client.get('/api/external/v1/activities', headers={'Authorization': 'Bearer ' + secret}).status_code == 200
            assert client.get('/api/external/v1/activities').status_code == 401
        else:
            assert client.get('/api/external/v1/activities').status_code == 503
            assert not token
        print('normal-start-ok')

    webview = SimpleNamespace(create_window=Mock(return_value=SimpleNamespace(events=SimpleNamespace(before_show=Event()))),
                              start=exercise)
    with patch.object(app_module, 'create_app', side_effect=create), \
            patch.object(Flask, 'run'), patch.dict(sys.modules, webview=webview), \
            patch('backend.app.discord_presence_manager.Presence', side_effect=AssertionError('実通信は禁止')), \
            patch('backend.app.external_scheduler.start_external_scheduler'), \
            patch('socket.socket.bind'), \
            patch('socket.socket.getsockname', return_value=('127.0.0.1', 5181 if mode == 'reconnect' else 5180)):
        runpy.run_path(str(root / 'main.py'), run_name='__main__')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--normal-start':
        run_normal_start(sys.argv[2])
    else:
        unittest.main()
