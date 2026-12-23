import datetime as dt
from pathlib import Path
import tempfile
import time
from unittest.mock import Mock, patch
from sqlalchemy.exc import SQLAlchemyError

from app import create_app, db
from app.external_scheduler import run_scheduler_cycle, start_external_scheduler
from app.models import Activity, ActivityGroup, ActivityUnitType, ExternalSchedule, Record, StopwatchSession
from app.routes.stopwatch_routes import bind_desktop_stopwatch_device
from test_backend import TEST_CONFIG, DatabaseTestCase

TOKEN = 'test-scheduler-' + 'x' * 32


def future_minute():
    return (int(time.time() // 60) + 2) * 60000


def iso(epoch_ms):
    return dt.datetime.fromtimestamp(epoch_ms / 1000, dt.timezone.utc).isoformat()


def schedule(app, key, kind, due_at, **fields):
    return app.test_client().post('/api/external/v1/schedules', json=dict(kind=kind, due_at=iso(due_at), **fields),
                                  headers={'Authorization': f'Bearer {TOKEN}', 'Idempotency-Key': key})


class SchedulerTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.app.config['EXTERNAL_API_TOKEN'] = TOKEN
        self.headers = {'Authorization': f'Bearer {TOKEN}', 'Idempotency-Key': 'timer'}
        self.base = future_minute()

    def entries(self, status):
        return self.client.get('/api/external/v1/schedules', headers=self.headers,
                               query_string={'status': status}).json['items']

    def timer(self, **fields):
        return self.client.post('/api/external/v1/sessions', headers=self.headers,
                                json=dict(activity_id=self.activity_id, **fields)).json['item']

    def test_scheduled_start_keeps_due_time_when_a_later_record_exists(self):
        later = dt.datetime.fromtimestamp(self.base / 1000 + 25 * 60, dt.timezone.utc).replace(tzinfo=None)
        db.session.add(Record(activity_id=self.activity_id, value=5, created_at=later))
        db.session.commit()
        response = schedule(self.app, 'start', 'start', self.base, activity_id=self.activity_id)
        self.assertEqual(response.status_code, 201, response.json)
        run_scheduler_cycle(self.app, now=self.base + 1000)
        item = db.session.get(StopwatchSession, response.json['item']['session_id'])
        self.assertEqual(item.started_at, self.base)

    def test_scheduled_finish_during_countdown_closes_without_saving(self):
        end = dt.datetime.fromtimestamp(self.base / 1000 + 60, dt.timezone.utc).replace(tzinfo=None)
        db.session.add(Record(activity_id=self.activity_id, value=5, created_at=end))
        db.session.commit()
        timer = self.timer()
        self.assertEqual(schedule(self.app, 'finish', 'finish', self.base, session_id=timer['id']).status_code, 201)
        run_scheduler_cycle(self.app, now=self.base)
        self.assertEqual(len(self.entries('done')), 1)
        item = db.session.get(StopwatchSession, timer['id'])
        self.assertEqual((item.status, item.record_id), ('completed', None))
        self.assertEqual((Record.query.one().value, Record.query.one().created_at), (5, end))

    def test_catch_up_orders_start_and_exact_finish_and_keeps_retries_idempotent(self):
        created = schedule(self.app, 'start', 'start', self.base, activity_id=self.activity_id)
        self.assertEqual(created.status_code, 201, created.json)
        start = created.json['item']
        self.assertEqual(self.entries('pending')[0]['session_id'], start['session_id'])
        self.assertEqual(schedule(self.app, 'start', 'start', self.base + 1,
                                  activity_id=self.activity_id).status_code, 409)
        self.assertEqual(schedule(self.app, 'finish', 'finish', self.base,
                                  session_id=start['session_id']).status_code, 400)
        end_at = self.base + 35 * 60000
        self.assertEqual(schedule(self.app, 'finish', 'finish', end_at,
                                  session_id=start['session_id']).status_code, 201)
        run_scheduler_cycle(self.app, now=self.base - 1)
        self.assertIsNone(db.session.get(StopwatchSession, start['session_id']))
        for _ in range(2):
            run_scheduler_cycle(self.app, now=end_at + 7200000)
        record = Record.query.one()
        item = db.session.get(StopwatchSession, start['session_id'])
        self.assertEqual((item.started_at, item.status), (self.base, 'completed'))
        self.assertEqual((record.value, record.created_at.isoformat() + '+00:00'), (35, iso(end_at)))
        self.assertEqual(len(self.entries('done')), 2)
        self.assertEqual(schedule(self.app, 'start', 'start', self.base, activity_id=self.activity_id).json['item']['status'],
                         'done')

    def test_already_finished_never_resaves_or_terminates_the_next_timer(self):
        original = self.timer(started_at='2026-01-01T09:00:00Z')
        self.assertEqual(schedule(self.app, 'finish', 'finish', self.base, session_id=original['id']).status_code, 201)
        finished = self.client.post(f"/api/external/v1/sessions/{original['id']}/finish", headers=self.headers,
                                    json=dict(revision=original['revision'], ended_at='2026-01-01T09:30:00Z'))
        self.assertEqual(finished.status_code, 200)
        headers = {**self.headers, 'Idempotency-Key': 'next'}
        next_timer = self.client.post('/api/external/v1/sessions', headers=headers,
                                      json=dict(activity_id=self.activity_id)).json['item']
        run_scheduler_cycle(self.app, now=self.base + 1000)
        self.assertEqual(self.entries('skipped')[0]['reason'], 'session_already_ended')
        self.assertEqual(db.session.get(StopwatchSession, next_timer['id']).status, 'running')
        self.assertEqual(Record.query.count(), 1)

    def test_failure_and_retry_are_atomic_with_the_record_write(self):
        timer = self.timer()
        schedule(self.app, 'finish', 'finish', self.base, session_id=timer['id'])
        with patch.object(db.session, 'commit', side_effect=SQLAlchemyError('保存失敗の試験')):
            with self.assertRaises(SQLAlchemyError):
                run_scheduler_cycle(self.app, now=self.base + 1000)
        self.assertEqual(Record.query.count(), 0)
        self.assertEqual(len(self.entries('pending')), 1)
        self.assertEqual(db.session.get(StopwatchSession, timer['id']).status, 'running')
        for _ in range(2):
            run_scheduler_cycle(self.app, now=self.base + 1000)
        self.assertEqual(Record.query.count(), 1)
        self.assertEqual(len(self.entries('done')), 1)

    def test_cancellation_and_start_conflict_leave_other_timer_running(self):
        timer = self.timer()
        first = schedule(self.app, 'cancel', 'start', self.base, activity_id=self.activity_id).json['item']
        self.assertEqual(self.client.post(f"/api/external/v1/schedules/{first['id']}/cancel",
                                          headers=self.headers).status_code, 200)
        schedule(self.app, 'conflict', 'start', self.base, activity_id=self.activity_id)
        run_scheduler_cycle(self.app, now=self.base + 1)
        self.assertEqual(len(self.entries('cancelled')), 1)
        self.assertEqual(self.entries('skipped')[0]['reason'], 'active_session_conflict')
        self.assertEqual(db.session.get(StopwatchSession, timer['id']).status, 'running')
        self.assertEqual(StopwatchSession.query.count(), 1)

    def test_checkin_uses_that_activity_history_only_and_does_not_stop_on_silence(self):
        started = dt.datetime(2026, 1, 1, 0, 0)
        activity = db.session.get(Activity, self.activity_id)
        other = Activity(name='別の活動', group_id=activity.group_id, unit=ActivityUnitType.MINUTES)
        db.session.add(other)
        db.session.flush()
        db.session.add(Record(activity_id=other.id, value=1, created_at=started - dt.timedelta(days=1)))
        db.session.add_all(Record(activity_id=self.activity_id, value=value,
                                  created_at=started - dt.timedelta(days=i+1))
                           for i, value in enumerate((20, 30, 90)))
        db.session.commit()
        timer = self.timer(started_at=started.isoformat() + 'Z')
        checkins = '/api/external/v1/checkins'
        run_scheduler_cycle(self.app, now=timer['started_at'] + 44 * 60000)
        self.assertEqual(self.client.get(checkins, headers=self.headers).json['items'], [])
        run_scheduler_cycle(self.app, now=timer['started_at'] + 45 * 60000)
        item, = self.client.get(checkins, headers=self.headers).json['items']
        self.assertEqual((item['typical_minutes'], item['threshold_minutes'], item['sample_count']), (30, 45, 3))
        url = f"{checkins}/{timer['id']}/claim"
        self.assertEqual(self.client.post(url, headers=self.headers).status_code, 200)
        run_scheduler_cycle(self.app, now=timer['started_at'] + 300 * 60000)
        self.assertEqual(self.client.get(checkins, headers=self.headers).json['items'], [])
        self.assertEqual(self.client.post(url, headers=self.headers).status_code, 409)
        self.assertEqual(db.session.get(StopwatchSession, timer['id']).status, 'running')
        self.assertEqual(Record.query.count(), 4)

    def test_scheduled_desktop_timer_shares_discord_policy_and_catchup_stays_quiet(self):
        import uuid
        from app.routes import discord_routes
        device = str(uuid.uuid4())
        self.client.put('/api/stopwatch-devices/' + device, json={'name': 'デスクトップ'})
        self.assertTrue(bind_desktop_stopwatch_device(self.app, device))
        for enabled, key, offset in ((True, 'on', 0), (False, 'off', 90), (True, 'catchup', 180)):
            self.client.patch('/api/settings/local', json={'discordEnabled': enabled})
            start_at = self.base + offset * 60000
            end_at = start_at + 30 * 60000
            planned = schedule(self.app, key, 'start', start_at, activity_id=self.activity_id).json['item']
            schedule(self.app, key + 'end', 'finish', end_at, session_id=planned['session_id'])
            manager = Mock()
            manager.is_connected.return_value = True
            with patch.object(discord_routes, 'get_discord_manager_for_group', return_value=manager):
                if key != 'catchup':
                    with patch('app.routes.stopwatch_routes.time.time', return_value=start_at / 1000):
                        run_scheduler_cycle(self.app)
                with patch('app.routes.stopwatch_routes.time.time', return_value=(end_at + 60000) / 1000):
                    run_scheduler_cycle(self.app)
                if key == 'on':
                    manager.update_presence.assert_called_once()
                    manager.close.assert_called_once()
                else:
                    manager.update_presence.assert_not_called()
                    manager.close.assert_not_called()

    def test_disk_reservations_are_processed_at_startup_after_recreating_app(self):
        # 再起動を再現する際も端末に保存された連携許可や認証情報を参照しない。
        with tempfile.TemporaryDirectory() as root, \
                patch('app.get_os_db_path', return_value=str(Path(root) / 'app.db')), \
                patch('app.dot_integration.connection_directory', return_value=Path(root) / 'integration'):
            def open_app():
                app = create_app()
                app.config.update(EXTERNAL_API_TOKEN=TOKEN, DISCORD_RPC_ENABLED=False)
                return app

            first = open_app()
            with first.app_context():
                db.create_all()
                from app.models import LocalSetting
                db.session.add_all([LocalSetting(key=key, value={})
                                    for key in ('groupExclusions', 'activityExclusions')])
                item = Activity(name='保存試験', group=ActivityGroup(name='試験'), unit=ActivityUnitType.MINUTES)
                db.session.add(item)
                db.session.commit()
                activity_id = item.id
            planned = schedule(first, 'disk-start', 'start', self.base, activity_id=activity_id).json['item']
            schedule(first, 'disk-end', 'finish', self.base + 30 * 60000, session_id=planned['session_id'])
            with first.app_context():
                db.engine.dispose()
            first.extensions['lan_auth_db'].close()

            second = open_app()
            with patch('app.external_scheduler.Thread') as thread, patch(
                    'app.external_scheduler.now_ms', return_value=self.base + 2 * 3600000):
                start_external_scheduler(second)
                thread.return_value.start.assert_called_once()
            with second.app_context():
                self.assertEqual(Record.query.one().value, 30)
                self.assertEqual(ExternalSchedule.query.filter_by(status='done').count(), 2)
                db.engine.dispose()
            second.extensions['lan_auth_db'].close()
