"""別プロセスのCLIから読み書きする。--serve でDotの手動試験にも使う。"""
import datetime as dt
import json
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from werkzeug.serving import make_server

from app import create_app, db
from app.external_scheduler import run_scheduler_cycle
from app.models import Activity, ActivityGroup, ActivityUnitType, Record, StopwatchSession, LocalSetting

CLI = Path(__file__).resolve().parents[1] / 'local_activity.py'


@contextmanager
def isolated_server():
    token = secrets.token_urlsafe(32)
    with patch('app.get_os_db_path', side_effect=AssertionError('通常DBへのアクセスは禁止')), patch(
            'app.discord_presence_manager.Presence', side_effect=AssertionError('Discord実通信は禁止')) as presence:
        app = create_app(dict(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
                              DISCORD_RPC_ENABLED=False, EXTERNAL_API_TOKEN=token))
        try:
            with app.app_context():
                assert db.engine.url.database == ':memory:'
                db.create_all()
                db.session.add_all([LocalSetting(key=key, value={})
                                    for key in ('groupExclusions', 'activityExclusions')])
                group = ActivityGroup(name='Dot試験用')
                db.session.add_all([
                    Activity(name='読書', reading='どくしょ', group=group, unit=ActivityUnitType.MINUTES),
                    Activity(name='腕立て', reading='うでたて', group=group, unit=ActivityUnitType.COUNT),
                ])
                db.session.commit()
            with make_server('127.0.0.1', 0, app) as server:
                env = {
                    'CHRONOLOFT_API_URL': f'http://127.0.0.1:{server.server_port}',
                    'CHRONOLOFT_EXTERNAL_API_TOKEN': token,
                }
                yield app, server, env
            presence.assert_not_called()
        finally:
            app.extensions['lan_auth_db'].close()
            with app.app_context():
                db.engine.dispose()


class LocalActivityCliTests(unittest.TestCase):
    @contextmanager
    def cli_server(self):
        with isolated_server() as (app, server, env):
            listener = Thread(target=server.serve_forever)
            listener.start()
            try:
                yield app, env
            finally:
                server.shutdown()
                listener.join()

    def test_exclusions_from_external_ai_process(self):
        with self.cli_mac_profile() as (app, _, run, call):
            item, = call('search', '読書')['items']
            aid = str(item['id'])
            record = call('record', aid, '5', '--key', 'privacy-record', '--memo', '秘密の記録')
            session = call('start', aid, '--key', 'privacy-session')['item']
            for key, target in (('activityExclusions', item['id']), ('groupExclusions', item['group_id'])):
                with self.subTest(key=key):
                    response = app.test_client().patch('/api/settings/local', json={key: {str(target): True}})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(call('search', '読書')['items'], [])
                    self.assertEqual(call('records', '--activity-id', aid)['items'], [])
                    self.assertEqual(call('status')['items'], [])
                    for args in (('activity', aid), ('record-detail', str(record['id'])),
                                 ('start', aid, '--key', 'privacy-session'),
                                 ('finish', session['id'], '--revision', str(session['revision']))):
                        denied = run(*args)
                        self.assertNotEqual(denied.returncode, 0, denied.stdout)
                        self.assertNotIn('秘密', denied.stdout + denied.stderr)
                    app.test_client().patch('/api/settings/local', json={key: {}})
                    self.assertEqual(call('activity', aid)['item']['id'], item['id'])

    def test_separate_processes_save_once(self):
        with self.cli_server() as (app, env):
            self.verify_cli(app, env)

    @contextmanager
    def cli_mac_profile(self):
        with self.cli_server() as (app, env), tempfile.TemporaryDirectory() as home:
            # 本物のMac設定を参照せず、プロファイル経由の入口も同じ試験APIにつなぐ。
            profile = Path(home) / 'Library/Application Support/Chronoloft Dot'
            profile.mkdir(mode=0o700, parents=True)
            launcher = profile / 'chronoloft-dot.py'
            launcher.write_text('import os\nfrom mcp_adapter import ApiClient\n'
                                'def client():\n    return ApiClient(os.environ["CHRONOLOFT_API_URL"], '
                                'os.environ["CHRONOLOFT_EXTERNAL_API_TOKEN"])\n')
            launcher.chmod(0o600)

            def run(*args):
                return subprocess.run([sys.executable, str(CLI), '--mac-profile', *args],
                                      env={**os.environ, **env, 'HOME': home},
                                      timeout=10, capture_output=True, text=True)

            def call(*args):
                result = run(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            yield app, launcher, run, call

    def test_activity_management_from_separate_processes(self):
        with self.cli_mac_profile() as (app, launcher, run, call):
            group, = call('groups')['items']
            create = ('activity-create', '--name', '散歩', '--reading', 'さんぽ',
                      '--group-id', str(group['id']), '--unit', 'minutes', '--key', 'create-test')
            item = call(*create)['item']
            aid = str(item['id'])
            self.assertEqual(call(*create)['item']['id'], item['id'])
            candidate, = call('search', 'さんぽ')['items']
            self.assertEqual(candidate['id'], item['id'])
            original = call('activity', aid)['item']
            edit = ('activity-edit', aid, '--revision', original['revision'], '--name', '散歩コース')
            self.assertEqual(call(*edit)['item']['name'], '散歩コース')
            self.assertIn('HTTP 409', run(*edit).stderr)
            preview = call('activity-delete-preview', aid)
            self.assertTrue(preview['can_delete'])
            self.assertEqual(preview['item']['name'], '散歩コース')
            self.assertNotEqual(run('activity-delete', aid).returncode, 0)
            self.assertEqual(call('activity-delete', aid, '--confirm', preview['confirmation']),
                             {'id': item['id'], 'deleted': True})
            self.assertEqual(call('search', 'さんぽ')['items'], [])

            reading, = call('search', '読書')['items']
            reading_id = str(reading['id'])
            saved = call('record', reading_id, '15', '--key', 'history-test')
            blocked = call('activity-delete-preview', reading_id)
            self.assertEqual(blocked['record_count'], 1)
            self.assertEqual(blocked['alternative'], 'set_inactive')
            self.assertNotIn('confirmation', blocked)
            archived = call('activity-edit', reading_id, '--revision', blocked['item']['revision'], '--inactive')
            self.assertFalse(archived['item']['is_active'])
            with app.app_context():
                self.assertEqual(Activity.query.count(), 2)
                self.assertEqual(db.session.get(Record, saved['id']).activity_id, reading['id'])

            launcher.chmod(0o644)
            self.assertNotEqual(run('groups').returncode, 0)

    def test_record_management_from_separate_processes(self):
        with self.cli_mac_profile() as (app, _, run, call):
            activity, = call('search', '腕立て')['items']
            aid = str(activity['id'])
            first = call('record', aid, '15', '--key', 'record-first', '--memo', '一回目',
                         '--created-at', '2026-01-01T18:00:00+09:00')['id']
            other = call('record', aid, '15', '--key', 'record-other', '--memo', '二回目',
                         '--created-at', '2026-01-01T19:00:00+09:00')['id']
            candidates = call('records', '--activity-id', aid, '--from', '2026-01-01T00:00:00+09:00',
                              '--to', '2026-01-02T00:00:00+09:00')['items']
            self.assertEqual([item['id'] for item in candidates], [other, first])
            target = str(first)
            original = call('record-detail', target)['item']
            edit = ('record-edit', target, '--revision', original['revision'], '--value', '20', '--memo', '訂正')
            self.assertEqual(call(*edit)['item']['value'], 20)
            self.assertIn('HTTP 409', run(*edit).stderr)
            preview = call('record-delete-preview', target)
            self.assertEqual((preview['item']['id'], preview['item']['memo']), (first, '訂正'))
            self.assertNotEqual(run('record-delete', target).returncode, 0)
            self.assertIn('HTTP 409', run('record-delete', str(other), '--confirm', preview['confirmation']).stderr)
            self.assertEqual(call('record-delete', target, '--confirm', preview['confirmation']),
                             {'id': first, 'deleted': True})
            self.assertEqual(call('record-detail', str(other))['item']['memo'], '二回目')
            with app.app_context():
                self.assertEqual(Record.query.one().id, other)

    def test_schedule_and_checkin_from_separate_processes(self):
        with self.cli_mac_profile() as (app, _, run, call):
            minute = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
            start = minute + dt.timedelta(minutes=2)
            finish = start + dt.timedelta(minutes=60)
            reading, = call('search', '読書')['items']
            aid = str(reading['id'])
            for i in range(3):
                call('record', aid, '20', '--created-at', (start - dt.timedelta(days=i + 1)).isoformat(),
                     '--key', f'baseline-{i}')
            planned = call('schedule-start', aid, '--at', start.isoformat(), '--key', 'dot-start')['item']
            sid = planned['session_id']
            end = call('schedule-finish', sid, '--at', finish.isoformat(), '--key', 'dot-finish')['item']
            self.assertEqual(end['session_id'], sid)
            self.assertEqual(len(call('schedules')['items']), 2)
            run_scheduler_cycle(app, now=(start + dt.timedelta(minutes=36)).timestamp() * 1000)
            active, = call('status')['items']
            self.assertEqual((active['id'], active['started_at']), (sid, start.timestamp() * 1000))
            checkin, = call('checkins')['items']
            self.assertEqual((checkin['session_id'], checkin['threshold_minutes']), (sid, 35))
            self.assertEqual(call('checkin-claim', sid)['item']['session_id'], sid)
            self.assertIn('HTTP 409', run('checkin-claim', sid).stderr)
            self.assertEqual(call('status')['items'][0]['id'], sid)
            run_scheduler_cycle(app, now=(finish + dt.timedelta(hours=2)).timestamp() * 1000)
            self.assertEqual(call('status')['items'], [])
            done = {item['id']: item for item in call('schedules', '--status', 'done')['items']}
            saved = call('record-detail', str(done[end['id']]['record_id']))['item']
            self.assertEqual((saved['value'], saved['created_at']), (60, finish.isoformat()))

    def verify_cli(self, app, env):
        def run(*args):
            return subprocess.run([sys.executable, str(CLI), *args], env={**os.environ, **env},
                                  timeout=10, capture_output=True, text=True)

        def call(*args):
            result = run(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        self.assertEqual(call('status')['items'], [])
        reading, = call('search', 'どくしょ')['items']
        pushups, = call('search', '腕立て')['items']
        self.assertEqual((reading['name'], reading['unit'], pushups['unit']), ('読書', 'minutes', 'count'))

        start = ('start', str(reading['id']), '--key', 'start-test',
                 '--started-at', '2026-01-01T09:05:00+09:00')
        started = call(*start)['item']
        self.assertEqual(call(*start)['item']['id'], started['id'])
        running, = call('status')['items']
        self.assertEqual((running['id'], running['status']), (started['id'], 'running'))
        self.assertTrue(running['externally_managed'])
        self.assertFalse(running['discord_enabled'])

        finish = ('finish', running['id'], '--revision', str(running['revision']),
                  '--ended-at', '2026-01-01T09:35:00+09:00')
        finished = call(*finish)['item']
        self.assertEqual(finished['status'], 'completed')
        self.assertEqual(call(*finish)['item']['record_id'], finished['record_id'])
        self.assertEqual(call('status')['items'], [])

        record = ('record', str(pushups['id']), '15', '--key', 'record-test',
                  '--created-at', '2026-01-01T18:00:00+09:00')
        direct = call(*record)
        self.assertEqual(call(*record)['id'], direct['id'])
        conflict = run(*record, '--memo', '元の操作とは異なる入力')
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn('HTTP 409', conflict.stderr)
        self.assertEqual(conflict.stdout, '')

        with app.app_context():
            self.assertEqual(StopwatchSession.query.count(), 1)
            records = [(r.id, r.activity_id, r.value, r.created_at) for r in Record.query.order_by(Record.id)]
            self.assertEqual(records, [
                (finished['record_id'], reading['id'], 30, dt.datetime(2026, 1, 1, 0, 35)),
                (direct['id'], pushups['id'], 15, dt.datetime(2026, 1, 1, 9)),
            ])


def serve_fixture():
    with isolated_server() as (_, server, env), tempfile.TemporaryDirectory(prefix='chronoloft-dot-', dir='/tmp') as directory:
        # ターミナルとDotの別プロセスが共有できる、試験専用の設定ファイル。
        path = Path(directory) / 'test-env.sh'
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            for key, value in env.items():
                stream.write(f'export {key}={shlex.quote(value)}\n')
        print(f'試験専用の設定: {path}', flush=True)
        print('Ctrl+C で停止し、DBと試験設定を破棄します。', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    if sys.argv[1:] == ['--serve']:
        serve_fixture()
    else:
        unittest.main()
