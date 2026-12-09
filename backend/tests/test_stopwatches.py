import uuid
import datetime
from unittest.mock import patch

from test_backend import DatabaseTestCase
from app import db
from app.models import Activity, ActivityUnitType, Record, StopwatchSession
from app.routes import stopwatch_routes


class StopwatchTests(DatabaseTestCase):
    def test_disabled_development_saves_stopwatch_without_discord_connection(self):
        self.app.config['DISCORD_RPC_ENABLED'] = False
        self.discord.stop()
        try:
            with patch('app.discord_presence_manager.Presence') as presence:
                item = self.start(discord_enabled=True).json['item']
                self.assertTrue(item['discord_enabled'])
                self.assertFalse(item['discord_connected'])
                self.assertEqual(self.client.get('/api/stopwatches').json['discord_errors'], {})
                response = self.operate(item, 'cancel')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json['item']['status'], 'cancelled')
                presence.assert_not_called()
        finally:
            self.discord.start()

    def setUp(self):
        super().setUp()
        self.remote = self.app.test_client()
        self.options = dict(base_url='http://192.168.1.10:5180',
                            environ_overrides={'REMOTE_ADDR': '192.168.1.20'},
                            headers={'X-Chronoloft': '1'})
        self.client.put('/api/lan/settings', json=dict(enabled=True, password='test-password'))
        self.remote.post('/api/auth/login', json=dict(password='test-password'), **self.options)
        self.local_id = str(uuid.uuid4())
        self.remote_id = str(uuid.uuid4())
        self.client.put('/api/stopwatch-devices/' + self.local_id, json=dict(name='作業PC'))
        self.remote.put('/api/stopwatch-devices/' + self.remote_id, json=dict(name='スマートフォン'), **self.options)
        self.discord = patch.object(stopwatch_routes, 'sync_discord', return_value=None)
        self.sync = self.discord.start()
        self.addCleanup(self.discord.stop)

    def start(self, remote=False, **kwargs):
        data = dict(id=str(uuid.uuid4()), device_id=self.remote_id if remote else self.local_id,
                    activity_id=self.activity_id, discord_enabled=True)
        data.update(kwargs)
        return (self.remote if remote else self.client).post('/api/stopwatches', json=data,
                                                           **(self.options if remote else {}))

    def operate(self, item, action, remote=False, **kwargs):
        return (self.remote if remote else self.client).post(
            f"/api/stopwatches/{item['id']}/{action}", json=dict(revision=item['revision'], **kwargs),
            **(self.options if remote else {}))

    def test_start_uses_latest_future_record_across_activities(self):
        now = datetime.datetime.fromisoformat('2026-12-09T22:05:00+09:00')
        earlier_end = datetime.datetime.fromisoformat('2026-12-09T22:15:00+09:00')
        latest_end = datetime.datetime.fromisoformat('2026-12-09T22:30:00+09:00')
        activity = db.session.get(Activity, self.activity_id)
        other = Activity(name='別の記録', group=activity.group, unit=ActivityUnitType.COUNT)
        db.session.add(other)
        db.session.commit()
        for activity_id, end in ((other.id, latest_end), (self.activity_id, earlier_end)):
            payload = dict(activity_id=activity_id, value=5, created_at=end.astimezone(datetime.timezone.utc).isoformat())
            self.assertEqual(self.client.post('/api/records', json=payload).status_code, 201)

        with patch.object(stopwatch_routes.time, 'time', return_value=now.timestamp()):
            response = self.start()
            self.assertEqual(response.status_code, 201, response.json)
            item = response.json['item']
            self.assertEqual(item['started_at'], latest_end.timestamp() * 1000)
            self.assertEqual(item['status'], 'running')
            active, = self.client.get('/api/stopwatches').json['items']
            self.assertEqual(active['started_at'], item['started_at'])

    def test_only_future_records_adjust_an_implicit_start(self):
        now = datetime.datetime(2026, 12, 9, 13, 5, 45, tzinfo=datetime.timezone.utc)
        record = Record(activity_id=self.activity_id, value=5, created_at=now.replace(tzinfo=None))
        db.session.add(record)
        db.session.commit()
        now_ms = now.timestamp() * 1000
        with patch.object(stopwatch_routes.time, 'time', return_value=now.timestamp()):
            item = self.start().json['item']
            self.assertEqual(item['started_at'], now_ms)
            self.assertEqual(self.operate(item, 'cancel').status_code, 200)
            record.created_at += datetime.timedelta(minutes=25)
            db.session.commit()
            # 画面による明示指定や旧データの取り込みでは指定時刻を優先する。
            for started_at in (now_ms - 60000, now_ms + 60000):
                with self.subTest(started_at=started_at):
                    item = self.start(started_at=started_at).json['item']
                    self.assertEqual(item['started_at'], started_at)
                    self.assertEqual(self.operate(item, 'cancel').status_code, 200)

    def test_completed_records_use_minute_boundaries(self):
        minute = 1700000040
        with patch('app.routes.stopwatch_routes.time.time', return_value=minute + 10):
            first = self.start().json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=minute + 58.027):
            self.assertEqual(self.operate(first, 'complete', merge_consecutive_records=False).status_code, 200)
            second = self.start().json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=minute + 125):
            self.assertEqual(self.operate(second, 'complete', merge_consecutive_records=False).status_code, 200)
        before, after = Record.query.order_by(Record.created_at).all()
        self.assertEqual(before.value, 0)
        self.assertEqual(after.value, 2)
        self.assertEqual(before.created_at.second, 0)
        self.assertEqual(before.created_at.microsecond, 0)
        self.assertEqual(after.created_at - datetime.timedelta(minutes=after.value), before.created_at)

    def test_completion_keeps_start_set_to_previous_end(self):
        boundary = datetime.datetime(2026, 11, 15, 22)
        started_at = 1794780000000
        previous = Record(activity_id=self.activity_id, value=10, created_at=boundary)
        db.session.add(previous)
        db.session.commit()
        with patch('app.routes.stopwatch_routes.time.time', return_value=1794780024.0632476):
            item = self.start(memo='次の記録').json['item']
            edited = self.operate(item, 'edit', started_at=started_at).json['item']
            result = self.operate(edited, 'complete', merge_consecutive_records=False)
        self.assertEqual(result.status_code, 200)
        saved = db.session.get(Record, result.json['item']['record_id'])
        self.assertEqual((saved.created_at, saved.value), (previous.created_at, 0))

    def test_future_start_can_be_confirmed_resumed_and_saved_before_start(self):
        now = 1700000040
        started_at = (now + 120) * 1000
        with patch('app.routes.stopwatch_routes.time.time', return_value=now):
            item = self.start().json['item']
            edited = self.operate(item, 'edit', started_at=started_at)
            self.assertEqual(edited.status_code, 200)
            confirming = self.operate(edited.json['item'], 'confirm').json['item']
            self.assertEqual(confirming['started_at'], started_at)
            self.assertEqual(confirming['paused_at'], now * 1000)
            resumed = self.operate(confirming, 'resume').json['item']
            self.assertEqual(resumed['started_at'], started_at)
            self.assertIsNone(resumed['paused_at'])
            result = self.operate(resumed, 'complete', merge_consecutive_records=False)

        self.assertEqual(result.status_code, 200)
        saved = db.session.get(Record, result.json['item']['record_id'])
        expected_end = datetime.datetime.fromtimestamp(started_at / 1000, datetime.timezone.utc).replace(tzinfo=None)
        self.assertEqual((saved.created_at, saved.value), (expected_end, 0))

    def test_independent_devices_and_remote_control(self):
        local = self.start().json['item']
        remote = self.start(True).json['item']
        self.assertTrue(local['discord_enabled'])
        self.assertFalse(remote['discord_enabled'])
        self.assertEqual(len(self.client.get('/api/stopwatches').json['items']), 2)
        result = self.operate(local, 'complete', remote=True)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(Record.query.count(), 1)
        self.assertEqual(self.client.get('/api/stopwatches').json['items'][0]['id'], remote['id'])

    def test_local_browser_shares_desktop_session(self):
        browser = self.app.test_client()
        device = browser.put('/api/stopwatch-devices/' + self.local_id, json=dict(name='作業PC')).json
        self.assertEqual(device['id'], self.local_id)
        item = self.start(discord_enabled=False).json['item']
        self.assertEqual(browser.get('/api/stopwatches').json['items'][0]['id'], item['id'])
        duplicate = browser.post('/api/stopwatches', json=dict(
            id=str(uuid.uuid4()), device_id=device['id'], activity_id=self.activity_id))
        self.assertEqual(duplicate.status_code, 409)
        edited = browser.post(f"/api/stopwatches/{item['id']}/edit", json=dict(
            revision=item['revision'], memo='ブラウザーで編集')).json['item']
        self.assertFalse(edited['discord_enabled'])
        self.assertEqual(self.client.get('/api/stopwatches').json['items'][0]['memo'], 'ブラウザーで編集')
        self.assertEqual(self.operate(edited, 'complete').status_code, 200)
        self.assertEqual(browser.get('/api/stopwatches').json['items'], [])
        self.assertEqual(Record.query.count(), 1)

    def test_complete_retry_is_idempotent_and_cannot_resurrect(self):
        item = self.start().json['item']
        first = self.operate(item, 'complete').json['item']
        second = self.operate(item, 'complete', True).json['item']
        self.assertEqual(first['record_id'], second['record_id'])
        self.assertEqual(Record.query.count(), 1)
        replay = self.start(id=item['id']).json['item']
        self.assertEqual(replay['status'], 'completed')
        self.assertEqual(self.client.get('/api/stopwatches').json['items'], [])

    def test_conflict_does_not_overwrite_or_save(self):
        item = self.start().json['item']
        edited = self.operate(item, 'edit', True, memo='別端末で編集')
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(self.operate(item, 'complete').status_code, 409)
        self.assertEqual(self.operate(item, 'edit', memo='古い編集').status_code, 409)
        self.assertEqual(Record.query.count(), 0)
        self.assertEqual(self.client.get('/api/stopwatches').json['items'][0]['memo'], '別端末で編集')

    def test_confirmation_resume_includes_confirmation_time(self):
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000000):
            item = self.start().json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000060):
            confirming = self.operate(item, 'confirm').json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000120):
            resumed = self.operate(confirming, 'resume').json['item']
        self.assertEqual(resumed['started_at'], item['started_at'])
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000180):
            self.operate(resumed, 'complete')
        self.assertEqual(Record.query.one().value, 3)

    def test_confirmation_save_uses_snapshot_and_edited_values(self):
        item = self.start(started_at=1700000000000).json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000060):
            item = self.operate(item, 'confirm').json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000180):
            self.operate(item, 'complete', memo='確認済み', value=2.5, created_at='2026-10-21T10:00:00+09:00')
        record = Record.query.one()
        self.assertEqual((record.value, record.memo, record.created_at.hour), (3, '確認済み', 1))

    def test_cancel_is_idempotent_and_frees_slot(self):
        item = self.start().json['item']
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(self.operate(item, 'cancel').status_code, 200)
        self.assertEqual(self.operate(item, 'cancel').status_code, 200)
        self.assertEqual(self.operate(item, 'complete').status_code, 409)
        self.assertEqual(self.start().status_code, 201)
        self.assertEqual(Record.query.count(), 0)

    def test_remote_cannot_claim_host_or_enable_discord(self):
        result = self.remote.put('/api/stopwatch-devices/' + self.local_id, json=dict(name='偽装'), **self.options)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.start(True, device_id=self.local_id).status_code, 403)
        remote = self.start(True).json['item']
        self.assertEqual(self.operate(remote, 'edit', True, discord_enabled=True).status_code, 403)
        self.assertEqual(self.remote.post('/api/discord_presence/start', json={}, **self.options).status_code, 403)
        self.remote.post('/api/auth/logout', **self.options)
        self.assertEqual(self.remote.get('/api/stopwatches', **self.options).status_code, 401)

    def test_invalid_inputs_leave_timer_unchanged(self):
        item = self.start().json['item']
        for action, data in [('edit', dict(started_at=float('inf'))), ('complete', dict(value=-1)),
                             ('complete', dict(created_at='bad')), ('edit', dict(memo=123))]:
            with self.subTest(action=action, data=data):
                self.assertEqual(self.operate(item, action, **data).status_code, 400)
        self.assertEqual(Record.query.count(), 0)
        self.assertEqual(db.session.get(StopwatchSession, item['id']).status, 'running')

    def test_migration_retains_id_start_memo_and_confirmation(self):
        result = self.start(id=str(uuid.uuid4()), started_at=1700000000000,
                            paused_at=1700000060000, memo='旧計測')
        self.assertEqual(result.status_code, 201)
        item = result.json['item']
        self.assertEqual((item['status'], item['started_at'], item['memo']), ('confirming', 1700000000000, '旧計測'))

    def test_remote_timer_never_calls_discord_and_host_remote_control_does(self):
        self.discord.stop()
        with patch.object(stopwatch_routes.discord_routes, 'discord_presence_start') as start, \
             patch.object(stopwatch_routes.discord_routes, 'discord_presence_stop') as stop:
            remote = self.start(True).json['item']
            self.operate(remote, 'edit', True, memo='端末の計測')
            self.operate(remote, 'complete', True)
            start.assert_not_called()
            stop.assert_not_called()
            start.return_value = (self.app.response_class('{}', mimetype='application/json'), 200)
            local = self.start(memo='公開しない詳細').json['item']
            self.assertEqual(start.call_args.args[0]['session_id'], local['id'])
            self.assertNotIn('details', start.call_args.args[0])
            edited = self.operate(local, 'edit', True, memo='PCを遠隔操作').json['item']
            self.assertEqual(edited['memo'], 'PCを遠隔操作')
            self.assertNotIn('details', start.call_args.args[0])
        self.discord.start()

    def test_moving_start_into_future_clears_discord_until_scheduled_start(self):
        self.discord.stop()
        now = 1700000040
        scheduled = now + 120
        with patch('app.discord_presence_manager.Presence') as presence, \
             patch.object(stopwatch_routes.time, 'time', return_value=now) as clock:
            item = self.start().json['item']
            self.assertTrue(item['discord_connected'])

            edited = self.operate(item, 'edit', started_at=scheduled * 1000)
            self.assertEqual(edited.status_code, 200)
            self.assertFalse(edited.json['item']['discord_connected'])
            presence.return_value.close.assert_called_once()
            presence.return_value.update.reset_mock()

            clock.return_value = scheduled - 1
            self.app.extensions['stopwatch_discord_sync'] = 0
            before = self.client.get('/api/stopwatches').json['items'][0]
            self.assertFalse(before['discord_connected'])
            presence.return_value.update.assert_not_called()

            clock.return_value = scheduled
            self.app.extensions['stopwatch_discord_sync'] = 0
            at_start = self.client.get('/api/stopwatches').json['items'][0]
            self.assertTrue(at_start['discord_connected'])
            presence.return_value.update.assert_called_once()
            activity = presence.return_value.update.call_args.kwargs['payload_override']['args']['activity']
            self.assertEqual(activity['timestamps']['start'], scheduled * 1000)

    def test_memo_is_saved_but_never_published_on_start_poll_edit_or_resume(self):
        self.discord.stop()
        with patch('app.discord_presence_manager.Presence') as presence:
            item = self.start(memo='公開しない詳細').json['item']

            def assert_private():
                self.assertTrue(presence.return_value.update.called)
                for call in presence.return_value.update.call_args_list:
                    activity = call.kwargs['payload_override']['args']['activity']
                    self.assertEqual(activity['details'], '0時間0分/30日')
                    self.assertNotIn('公開しない詳細', str(activity))

            assert_private()
            self.app.extensions['stopwatch_discord_sync'] = 0
            self.assertEqual(self.client.get('/api/stopwatches').status_code, 200)
            assert_private()
            item = self.operate(item, 'edit', memo='公開しない詳細の変更').json['item']
            self.assertEqual(item['memo'], '公開しない詳細の変更')
            assert_private()
            item = self.operate(item, 'confirm').json['item']
            item = self.operate(item, 'resume').json['item']
            assert_private()
            self.operate(item, 'complete')
            self.assertEqual(Record.query.one().memo, '公開しない詳細の変更')
        self.discord.start()

    def test_recent_time_uses_session_activity_and_refreshes_on_poll(self):
        activity = db.session.get(Activity, self.activity_id)
        duplicate = Activity(name=activity.name, group=activity.group, unit=ActivityUnitType.MINUTES)
        db.session.add(duplicate)
        db.session.flush()
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        db.session.add_all([
            Record(activity_id=self.activity_id, value=30, created_at=now),
            Record(activity_id=self.activity_id, value=6000, created_at=now - datetime.timedelta(days=31)),
            Record(activity_id=duplicate.id, value=6000, created_at=now),
        ])
        db.session.commit()
        self.discord.stop()
        with patch('app.discord_presence_manager.Presence') as presence:
            self.assertEqual(self.start(memo='公開しない文章').status_code, 201)
            payload = presence.return_value.update.call_args.kwargs['payload_override']
            self.assertEqual(payload['args']['activity']['details'], '0時間30分/30日')
            db.session.add(Record(activity_id=self.activity_id, value=30, created_at=now))
            db.session.commit()
            self.app.extensions['stopwatch_discord_sync'] = 0
            self.assertEqual(self.client.get('/api/stopwatches').status_code, 200)
            payload = presence.return_value.update.call_args.kwargs['payload_override']
            self.assertEqual(payload['args']['activity']['details'], '1時間0分/30日')
            self.assertNotIn('公開しない文章', str(payload))
        self.discord.start()

    def test_contiguous_records_with_same_memo_keep_existing_merge_behavior(self):
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000000):
            first = self.start(memo='読書').json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000060):
            result = self.operate(first, 'complete').json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000120):
            second = self.start(memo='読書').json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000180):
            merged = self.operate(second, 'complete').json['item']
        self.assertEqual(result['record_id'], merged['record_id'])
        self.assertEqual(Record.query.count(), 1)
        self.assertEqual(Record.query.one().value, 3)

    def test_merge_can_be_disabled(self):
        response = self.client.patch('/api/settings/local', json={'mergeConsecutiveRecords': False})
        self.assertEqual(response.status_code, 200)
        for start in (1700000000, 1700000120):
            with patch('app.routes.stopwatch_routes.time.time', return_value=start):
                item = self.start(memo='読書').json['item']
            with patch('app.routes.stopwatch_routes.time.time', return_value=start + 60):
                self.assertEqual(self.operate(item, 'complete').status_code, 200)
        self.assertEqual(Record.query.count(), 2)

    def test_intervening_record_prevents_merge(self):
        for different_activity in (False, True):
            with self.subTest(different_activity=different_activity):
                Record.query.delete()
                # 計測APIを呼ぶ前に、セットアップの書き込みを確定する。
                db.session.commit()
                with patch('app.routes.stopwatch_routes.time.time', return_value=1700000000):
                    first = self.start(memo='読書').json['item']
                with patch('app.routes.stopwatch_routes.time.time', return_value=1700000060):
                    self.operate(first, 'complete')
                activity_id = self.activity_id
                if different_activity:
                    activity = Activity(name='別の作業', unit=ActivityUnitType.MINUTES,
                                        group_id=db.session.get(Activity, self.activity_id).group_id)
                    db.session.add(activity)
                    db.session.flush()
                    activity_id = activity.id
                db.session.add(Record(activity_id=activity_id, memo='別の詳細', value=0.5,
                                      created_at=datetime.datetime.utcfromtimestamp(1700000090)))
                db.session.commit()
                with patch('app.routes.stopwatch_routes.time.time', return_value=1700000120):
                    second = self.start(memo='読書').json['item']
                with patch('app.routes.stopwatch_routes.time.time', return_value=1700000180):
                    self.assertEqual(self.operate(second, 'complete').status_code, 200)
                self.assertEqual(Record.query.count(), 3)

    def test_legacy_record_in_completion_minute_prevents_merge(self):
        boundary = datetime.datetime(2026, 11, 15, 10)
        timestamp = boundary.replace(tzinfo=datetime.timezone.utc).timestamp()
        for confirm in (False, True):
            with self.subTest(confirm=confirm):
                Record.query.delete()
                prior_end = boundary - datetime.timedelta(minutes=10)
                other_end = boundary + datetime.timedelta(seconds=30)
                prior = Record(activity_id=self.activity_id, memo='読書', value=10, created_at=prior_end)
                other = Record(activity_id=self.activity_id, memo='別の詳細', value=1, created_at=other_end)
                db.session.add(prior)
                db.session.commit()
                with patch('app.routes.stopwatch_routes.time.time', return_value=timestamp - 360):
                    item = self.start(memo='読書').json['item']
                # 開始後にほかの画面から追加された記録が、結合を妨げることを確認する。
                db.session.add(other)
                db.session.commit()
                with patch('app.routes.stopwatch_routes.time.time', return_value=timestamp + 58):
                    payload = {}
                    if confirm:
                        item = self.operate(item, 'confirm').json['item']
                        payload = dict(value=6, created_at=boundary.isoformat() + 'Z')
                    response = self.operate(item, 'complete', merge_consecutive_records=True, **payload)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Record.query.count(), 3)
                self.assertEqual((prior.created_at, prior.value), (prior_end, 10))
                self.assertEqual((other.created_at, other.value), (other_end, 1))
                saved = db.session.get(Record, response.json['item']['record_id'])
                self.assertEqual((saved.created_at, saved.value), (boundary, 6))

    def test_parallel_finishes_save_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        item = self.start().json['item']
        barrier = Barrier(2)

        def finish():
            with self.app.test_client() as client:
                barrier.wait(timeout=5)
                return client.post(f"/api/stopwatches/{item['id']}/complete", json=dict(revision=item['revision'])).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: finish(), range(2)))
        self.assertEqual(results, [200, 200])
        db.session.expire_all()
        self.assertEqual(Record.query.count(), 1)

    def test_active_activity_is_protected_from_other_device_edits(self):
        item = self.start().json['item']
        self.assertEqual(self.remote.delete(f'/api/activities/{self.activity_id}', **self.options).status_code, 409)
        self.assertEqual(self.remote.put(f'/api/activities/{self.activity_id}', json=dict(unit='count'), **self.options).status_code, 409)
        self.assertEqual(self.operate(item, 'complete').status_code, 200)

    def test_running_and_confirming_activity_tags_cannot_be_changed(self):
        item = self.start().json['item']
        activity = db.session.get(Activity, self.activity_id)
        original_tags = [tag.id for tag in activity.tags]
        for status in ('running', 'confirming'):
            db.session.get(StopwatchSession, item['id']).status = status
            db.session.commit()
            response = self.remote.put(f'/api/activities/{self.activity_id}/tags', json={'tag_ids': []}, **self.options)
            self.assertEqual(response.status_code, 409)
            db.session.refresh(activity)
            self.assertEqual([tag.id for tag in activity.tags], original_tags)
        db.session.get(StopwatchSession, item['id']).status = 'cancelled'
        db.session.commit()
        self.assertEqual(self.remote.put(f'/api/activities/{self.activity_id}/tags', json={'tag_ids': []}, **self.options).status_code, 200)
        self.assertEqual(activity.tags, [])

    def test_save_failure_rolls_back_record_and_session_together(self):
        from sqlalchemy.exc import SQLAlchemyError
        item = self.start().json['item']
        with patch.object(db.session, 'commit', side_effect=SQLAlchemyError('保存失敗')):
            with self.assertLogs(self.app.logger, level='ERROR'):
                self.assertEqual(self.operate(item, 'complete').status_code, 500)
        self.assertEqual(Record.query.count(), 0)
        db.session.expire_all()
        stored = db.session.get(StopwatchSession, item['id'])
        self.assertEqual((stored.status, stored.revision), ('running', item['revision']))
        self.assertEqual(self.operate(item, 'complete').status_code, 200)

    def test_overlapping_device_records_remain_separate(self):
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000000):
            local = self.start().json['item']
            remote = self.start(True).json['item']
        with patch('app.routes.stopwatch_routes.time.time', return_value=1700000060):
            self.operate(local, 'complete')
            self.operate(remote, 'complete', True)
        self.assertEqual(Record.query.count(), 2)

    def test_startup_upgrades_older_table_without_losing_measurements(self):
        from sqlalchemy import inspect
        session_id = str(uuid.uuid4())
        with db.engine.begin() as connection:
            connection.exec_driver_sql('DROP TABLE stopwatch_session')
            connection.exec_driver_sql('''CREATE TABLE stopwatch_session (
                id VARCHAR(36) PRIMARY KEY, device_id VARCHAR(36) NOT NULL,
                slot VARCHAR(8) NOT NULL, activity_id INTEGER NOT NULL,
                started_at FLOAT NOT NULL, paused_at FLOAT, memo TEXT NOT NULL,
                status VARCHAR(12) NOT NULL, revision INTEGER NOT NULL,
                discord_enabled BOOLEAN NOT NULL, record_id INTEGER)''')
            connection.exec_driver_sql(
                'INSERT INTO stopwatch_session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (session_id, self.local_id, 'main', self.activity_id, 1700000000000,
                 1700000060000, '移行前のメモ', 'confirming', 3, False, None))
        stopwatch_routes.initialize_stopwatch_tables()
        stopwatch_routes.initialize_stopwatch_tables()
        self.assertIn('active_key', {column['name'] for column in inspect(db.engine).get_columns('stopwatch_session')})
        response = self.client.get('/api/stopwatches')
        self.assertEqual(response.status_code, 200)
        item = response.json['items'][0]
        self.assertEqual((item['id'], item['memo'], item['revision'], item['status']),
                         (session_id, '移行前のメモ', 3, 'confirming'))
        self.assertEqual(db.session.get(StopwatchSession, session_id).active_key, self.local_id + ':main')
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(self.operate(item, 'complete').status_code, 200)
        self.assertEqual(Record.query.one().memo, '移行前のメモ')
        self.assertEqual(self.start().status_code, 201)

    def test_polling_reports_discord_failure_and_clears_it_on_recovery(self):
        self.start()
        self.app.extensions['stopwatch_discord_sync'] = 0
        self.sync.return_value = 'Failed to connect to Discord'
        response = self.client.get('/api/stopwatches')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.json['discord_errors'].values()), ['Failed to connect to Discord'])
        self.assertEqual(len(response.json['items']), 1)
        self.app.extensions['stopwatch_discord_sync'] = 0
        self.sync.return_value = None
        self.assertEqual(self.client.get('/api/stopwatches').json['discord_errors'], {})

    def test_partial_schema_upgrade_completes_index_and_active_keys(self):
        from sqlalchemy import inspect
        with db.engine.begin() as connection:
            connection.exec_driver_sql('DROP TABLE stopwatch_session')
            connection.exec_driver_sql('''CREATE TABLE stopwatch_session (
                id VARCHAR(36) PRIMARY KEY, device_id VARCHAR(36) NOT NULL,
                slot VARCHAR(8) NOT NULL, active_key VARCHAR(48), activity_id INTEGER NOT NULL,
                started_at FLOAT NOT NULL, paused_at FLOAT, memo TEXT NOT NULL,
                status VARCHAR(12) NOT NULL, revision INTEGER NOT NULL,
                discord_enabled BOOLEAN NOT NULL, record_id INTEGER)''')
            connection.exec_driver_sql(
                'INSERT INTO stopwatch_session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (str(uuid.uuid4()), self.local_id, 'main', None, self.activity_id,
                 1700000000000, None, '', 'running', 1, False, None))
        stopwatch_routes.initialize_stopwatch_tables()
        stopwatch_routes.initialize_stopwatch_tables()
        self.assertEqual(StopwatchSession.query.one().active_key, self.local_id + ':main')
        self.assertTrue(any(index['unique'] and index['column_names'] == ['active_key']
                            for index in inspect(db.engine).get_indexes('stopwatch_session')))

    def test_manual_discord_recovery_clears_cached_warning(self):
        item = self.start().json['item']
        self.discord.stop()
        self.app.extensions['stopwatch_discord_errors'] = {item['id']: '以前のエラー'}
        with patch.object(stopwatch_routes, '_sync_discord', return_value=None):
            self.assertEqual(self.operate(item, 'edit').status_code, 200)
        self.assertNotIn(item['id'], self.app.extensions['stopwatch_discord_errors'])
        self.discord.start()
