import datetime as dt
import uuid
from unittest.mock import patch
from sqlalchemy import event
from test_backend import DatabaseTestCase
from app import db
from app.models import Activity, ActivityGroup, ActivityUnitType, ExternalRecordRequest, ExternalRecordRevision, Record
from app.routes.stopwatch_routes import bind_desktop_stopwatch_device


class ExternalApiTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.app.config['EXTERNAL_API_TOKEN'] = 'test-token-' + 'x' * 32
        self.headers = {'Authorization': 'Bearer ' + self.app.config['EXTERNAL_API_TOKEN'],
                        'Idempotency-Key': 'request-1'}

    def get(self, path, **kwargs):
        return self.client.get('/api/external/v1' + path, headers=self.headers, **kwargs)

    def post(self, path, data, key='request-1'):
        return self.client.post('/api/external/v1' + path, json=data,
                                headers={**self.headers, 'Idempotency-Key': key})

    def start(self, **data):
        return self.post('/sessions', dict(activity_id=self.activity_id, **data))

    def test_implicit_start_uses_future_record_end_and_retry_keeps_first_start(self):
        now = dt.datetime(2026, 12, 9, 13, 5, tzinfo=dt.timezone.utc)
        end = now + dt.timedelta(minutes=25, seconds=45)
        record = Record(activity_id=self.activity_id, value=5, created_at=end.replace(tzinfo=None))
        db.session.add(record)
        db.session.commit()
        with patch('app.routes.stopwatch_routes.time.time', return_value=now.timestamp()):
            response = self.start()
            self.assertEqual(response.status_code, 201, response.json)
            item = response.json['item']
            self.assertEqual(item['started_at'], end.timestamp() * 1000)
            record.created_at += dt.timedelta(minutes=10)
            db.session.commit()
            retried = self.start()
            self.assertEqual(retried.status_code, 200)
            self.assertEqual(retried.json['item']['started_at'], item['started_at'])
            for _ in range(2):
                finished = self.post(f"/sessions/{item['id']}/finish", dict(revision=item['revision']))
                self.assertEqual(finished.json['item']['status'], 'completed')
                self.assertIsNone(finished.json['item']['record_id'])
            self.assertEqual(Record.query.one().value, 5)

    def test_disabled_and_authentication(self):
        url = '/api/external/v1/activities'
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, headers={'Authorization': 'Bearer wrong'}).status_code, 401)
        self.app.config['EXTERNAL_API_TOKEN'] = ''
        self.assertEqual(self.get('/activities').status_code, 503)

    def test_browser_and_remote_access_denied(self):
        self.assertEqual(self.client.get('/api/external/v1/activities', headers={
            **self.headers, 'Origin': 'http://localhost'}).status_code, 403)
        self.assertEqual(self.get('/activities', environ_overrides={'REMOTE_ADDR': '192.168.1.2'}).status_code, 403)

    def test_search_reading_and_ambiguous_names(self):
        first = db.session.get(Activity, self.activity_id)
        first.reading = 'どくしょ'
        db.session.add(Activity(name='読書', group_id=first.group_id, unit=ActivityUnitType.COUNT))
        db.session.commit()
        self.assertEqual(len(self.get('/activities?q=読書').json['items']), 2)
        self.assertEqual(len(self.get('/activities?q=どく').json['items']), 1)
        self.assertEqual(self.post('/sessions', {'name': '読書'}).status_code, 400)

    def test_start_finish_and_retry_without_discord(self):
        with patch('app.routes.discord_routes.discord_presence_start') as presence:
            response = self.start(started_at='2026-01-01T09:00:00+09:00')
            self.assertEqual(response.status_code, 201, response.json)
            item = response.json['item']
            self.assertFalse(item['discord_enabled'])
            self.assertFalse(item['is_local'])
            again = self.start(started_at='2026-01-01T09:00:00+09:00')
            self.assertEqual(again.json['item']['id'], item['id'])
            self.assertEqual(self.start(memo='different').status_code, 409)
            self.assertEqual(len(self.get('/sessions/active').json['items']), 1)
            url = '/sessions/' + item['id'] + '/finish'
            data = {'revision': item['revision'], 'ended_at': '2026-01-01T09:30:00+09:00'}
            saved = self.post(url, data)
            self.assertEqual(saved.status_code, 200, saved.json)
            self.assertEqual(self.post(url, data).json['item']['record_id'], saved.json['item']['record_id'])
            record = db.session.get(Record, saved.json['item']['record_id'])
            self.assertEqual(record.value, 30)
            self.assertEqual(record.created_at, dt.datetime(2026, 1, 1, 0, 30))
            self.assertEqual(Record.query.count(), 1)
            presence.assert_not_called()

    def test_slot_conflict_and_revision(self):
        first = self.start().json['item']
        self.assertEqual(self.post('/sessions', {'activity_id': self.activity_id}, key='second').status_code, 409)
        self.assertEqual(self.post('/sessions/' + first['id'] + '/finish', {'revision': 999}).status_code, 409)
        self.assertEqual(Record.query.count(), 0)

    def test_screen_activity_mutations_check_running_session_inside_write_transaction(self):
        item = self.start().json['item']
        self.assertEqual(item['activity_id'], self.activity_id)
        url = f'/api/activities/{self.activity_id}'
        for method, path, data in [('PUT', url, {'unit': 'count'}), ('DELETE', url, None),
                                   ('PUT', url + '/tags', {'tag_ids': []})]:
            with self.subTest(method=method, path=path):
                statements = []

                def capture(connection, cursor, statement, parameters, context, executemany):
                    statements.append(statement)

                engine = db.engine
                event.listen(engine, 'before_cursor_execute', capture)
                try:
                    response = self.client.open(path, method=method, json=data)
                finally:
                    event.remove(engine, 'before_cursor_execute', capture)
                self.assertEqual(response.status_code, 409, response.json)
                session_read = next(i for i, statement in enumerate(statements) if 'FROM stopwatch_session' in statement)
                self.assertLess(statements.index('BEGIN IMMEDIATE'), session_read)
        self.assertEqual(self.get('/sessions/active').json['items'][0]['id'], item['id'])

    def test_explicit_end_does_not_treat_later_record_in_same_minute_as_intervening(self):
        previous = Record(activity_id=self.activity_id, value=10, memo='同じ',
                          created_at=dt.datetime(2026, 1, 1, 9, 59))
        after_end = Record(activity_id=self.activity_id, value=1, memo='終了より後',
                           created_at=dt.datetime(2026, 1, 1, 10, 30, 45))
        db.session.add_all((previous, after_end))
        db.session.commit()
        now = dt.datetime(2026, 1, 1, 10, 30, 55, tzinfo=dt.timezone.utc).timestamp()
        with patch('app.routes.stopwatch_routes.time.time', return_value=now):
            item = self.start(started_at='2026-01-01T10:01:00Z', memo='同じ').json['item']
            result = self.post(f"/sessions/{item['id']}/finish", {
                'revision': item['revision'], 'ended_at': '2026-01-01T10:30:15Z'})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['item']['record_id'], previous.id)
        self.assertEqual((previous.value, after_end.value, Record.query.count()), (41, 1, 2))

    def test_invalid_dates(self):
        for value in ('2026-01-01T10:00:00', 'yesterday', '9999-01-01T00:00:00Z', None, 123):
            with self.subTest(value=value):
                self.assertEqual(self.start(started_at=value).status_code, 400)
        item = self.start(started_at='2026-01-01T10:00:00Z').json['item']
        result = self.post('/sessions/' + item['id'] + '/finish', {
            'revision': 1, 'ended_at': '2026-01-01T09:00:00Z'})
        self.assertEqual(result.status_code, 200)
        self.assertIsNone(result.json['item']['record_id'])
        self.assertEqual(Record.query.count(), 0)

    def test_direct_record_idempotency_and_validation(self):
        data = dict(activity_id=self.activity_id, value=30, created_at='2026-01-01T10:00:00+09:00', memo='本')
        response = self.post('/records', data)
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(self.post('/records', data).json['id'], response.json['id'])
        self.assertEqual(self.post('/records', {**data, 'value': 31}).status_code, 409)
        self.assertEqual(Record.query.count(), 1)
        self.assertEqual(ExternalRecordRequest.query.count(), 1)
        self.assertEqual(db.session.get(Record, response.json['id']).created_at, dt.datetime(2026, 1, 1, 1))
        for value in (True, 0, -1, '30', None, float('inf'), 1e100, 10**400):
            self.assertEqual(self.post('/records', {**data, 'value': value}, key='invalid').status_code, 400)

    def test_count_records_and_inactive_activity(self):
        item = db.session.get(Activity, self.activity_id)
        item.unit = ActivityUnitType.COUNT
        db.session.commit()
        self.assertEqual(self.start().status_code, 400)
        self.assertEqual(self.post('/records', dict(activity_id=item.id, value=15)).status_code, 201)
        item.is_active = False
        db.session.commit()
        self.assertEqual(self.post('/records', dict(activity_id=item.id, value=15), key='new').status_code, 400)

    def test_missing_key_and_unknown_fields(self):
        self.assertEqual(self.client.post('/api/external/v1/records',
                                         headers={'Authorization': self.headers['Authorization']},
                                         json=dict(activity_id=self.activity_id, value=1)).status_code, 400)
        self.assertEqual(self.start(discord_enabled=True).status_code, 400)

    def test_bound_desktop_uses_same_timer_and_discord_settings_as_manual(self):
        from app.routes import discord_routes
        from unittest.mock import Mock
        device = str(uuid.uuid4())
        self.client.put('/api/stopwatch-devices/' + device, json={'name': 'デスクトップ'})
        self.assertTrue(bind_desktop_stopwatch_device(self.app, device))
        self.make_record(memo='非公開にするメモ')

        for enabled, key in ((False, 'off'), (True, 'on')):
            with self.subTest(enabled=enabled):
                self.assertEqual(self.client.patch('/api/settings/local', json={'discordEnabled': enabled}).status_code, 200)
                manager = Mock()
                manager.is_connected.return_value = True
                with patch.object(discord_routes, 'get_discord_manager_for_group', return_value=manager):
                    dot = self.post('/sessions', dict(activity_id=self.activity_id, memo='Dot非公開メモ'), key=key)
                    self.assertEqual(dot.status_code, 201, dot.json)
                    item = dot.json['item']
                    self.assertEqual(item['device_id'], device)
                    self.assertEqual(item['discord_enabled'], enabled)
                    same, = self.get('/sessions/active').json['items']
                    self.assertEqual(same['id'], item['id'])
                    self.assertTrue(same['externally_managed'])
                    manual = self.client.post('/api/stopwatches', json={
                        'id': str(uuid.uuid4()), 'device_id': device, 'activity_id': self.activity_id})
                    self.assertEqual(manual.status_code, 409)
                    if enabled:
                        manager.update_presence.assert_called_once()
                        args = manager.update_presence.call_args.kwargs
                        self.assertEqual((args['state'], args['large_text'], args['application_name']),
                                         ('学習', '読書', '読書'))
                        self.assertIn('recent_minutes', args)
                        self.assertNotIn('Dot非公開メモ', str(args))
                        self.assertNotIn('非公開にするメモ', str(args))
                    else:
                        manager.connect.assert_not_called()
                        manager.update_presence.assert_not_called()
                    url = '/sessions/' + item['id'] + '/finish'
                    self.assertEqual(self.post(url, {'revision': item['revision']}).status_code, 200)
                    if enabled:
                        manager.close.assert_called_once()
                    else:
                        manager.close.assert_not_called()

    def test_dot_can_finish_the_exact_desktop_manual_session(self):
        device = str(uuid.uuid4())
        self.client.put('/api/stopwatch-devices/' + device, json={'name': 'アプリ'})
        self.assertTrue(bind_desktop_stopwatch_device(self.app, device))
        manual = self.client.post('/api/stopwatches', json={
            'id': str(uuid.uuid4()), 'device_id': device, 'activity_id': self.activity_id}).json['item']
        result = self.post(f"/sessions/{manual['id']}/finish", {'revision': manual['revision']})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['item']['status'], 'completed')

    def test_saved_discord_off_stops_shared_desktop_presence_without_waiting_for_ui_edit(self):
        from app.routes import discord_routes
        from unittest.mock import Mock
        device = str(uuid.uuid4())
        self.client.put('/api/stopwatch-devices/' + device, json={'name': 'アプリ'})
        self.assertTrue(bind_desktop_stopwatch_device(self.app, device))
        self.client.patch('/api/settings/local', json={'discordEnabled': True})
        manager = Mock()
        manager.is_connected.return_value = True
        with patch.object(discord_routes, 'get_discord_manager_for_group', return_value=manager):
            timer = self.start().json['item']
            manager.update_presence.assert_called_once()
            self.client.patch('/api/settings/local', json={'discordEnabled': False})
            self.app.extensions['stopwatch_discord_sync'] = -float('inf')
            current, = self.client.get('/api/stopwatches').json['items']
            self.assertEqual(current['id'], timer['id'])
            self.assertFalse(current['discord_connected'])
            manager.update_presence.assert_called_once()
            manager.close.assert_called_once()

    def test_update_gate_blocks_external_writes(self):
        gate = self.app.extensions['desktop_update_gate']
        self.assertTrue(gate.prepare())
        self.assertEqual(self.start().status_code, 503)
        self.assertEqual(self.get('/sessions/active').status_code, 200)
        gate.cancel()
        self.assertEqual(self.start().status_code, 201)
        self.assertFalse(gate.prepare())

    def test_cannot_finish_ui_session(self):
        device = str(uuid.uuid4())
        self.client.put('/api/stopwatch-devices/' + device, json={'name': 'PC'})
        response = self.client.post('/api/stopwatches', json={
            'id': str(uuid.uuid4()), 'device_id': device, 'activity_id': self.activity_id})
        item = response.json['item']
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(self.post('/sessions/' + item['id'] + '/finish', {'revision': 1}).status_code, 403)
        self.assertEqual(self.get('/sessions/active').json['items'][0]['externally_managed'], False)

    def test_failed_save_rolls_back_record_and_key(self):
        from sqlalchemy.exc import SQLAlchemyError
        data = dict(activity_id=self.activity_id, value=30)
        with patch.object(db.session, 'commit', side_effect=SQLAlchemyError('test')):
            self.assertEqual(self.post('/records', data).status_code, 500)
        self.assertEqual(Record.query.count(), 0)
        self.assertEqual(ExternalRecordRequest.query.count(), 0)
        self.assertEqual(self.post('/records', data).status_code, 201)

    def test_invalid_activity_ids(self):
        for value in (True, -1, 0, '1', 10**400):
            self.assertEqual(self.post('/records', dict(activity_id=value, value=1)).status_code, 400)

    def test_replayed_starts_and_records_survive_activity_deactivation(self):
        begin = dict(activity_id=self.activity_id, started_at='2026-01-01T09:00:00Z')
        session = self.post('/sessions', begin, key='start-replay').json['item']
        self.assertEqual(self.post(f"/sessions/{session['id']}/finish",
                                   dict(revision=session['revision'], ended_at='2026-01-01T09:30:00Z')).status_code, 200)
        payload = dict(activity_id=self.activity_id, value=20)
        record = self.post('/records', payload, key='record-replay').json['id']
        item = self.get(f'/activities/{self.activity_id}').json['item']
        self.assertEqual(self.manage('PATCH', self.activity_id,
                                     dict(revision=item['revision'], is_active=False)).status_code, 200)
        replay = self.post('/sessions', begin, key='start-replay')
        self.assertEqual(replay.status_code, 200, replay.json)
        self.assertEqual((replay.json['item']['id'], replay.json['item']['status']), (session['id'], 'completed'))
        replay = self.post('/records', payload, key='record-replay')
        self.assertEqual((replay.status_code, replay.json['id']), (200, record))
        self.assertEqual(Record.query.count(), 2)

    def test_unpaired_unicode_is_rejected_without_consuming_the_request_key(self):
        for path, data in (('/sessions', {}), ('/records', {'value': 10})):
            body = dict(activity_id=self.activity_id, **data)
            invalid = self.post(path, {**body, 'memo': '\ud800'}, key='unicode-test')
            self.assertEqual(invalid.status_code, 400, invalid.json)
            self.assertEqual(self.post(path, body, key='unicode-test').status_code, 201)

    def test_old_screen_cannot_save_a_record_for_an_activity_deleted_by_external_api(self):
        target = self.create_activity().json['item']['id']
        preview = self.preview(target)
        existing = self.make_record()
        self.assertEqual(self.manage('DELETE', target, dict(confirmation=preview['confirmation'])).status_code, 200)
        self.assertEqual(self.client.post('/api/records', json=dict(activity_id=target, value=12)).status_code, 404)
        self.assertEqual(self.client.put(f'/api/records/{existing}', json=dict(activity_id=target)).status_code, 404)
        self.assertEqual(Record.query.one().activity_id, self.activity_id)

    def manage(self, method, activity_id, data):
        return self.client.open(f'/api/external/v1/activities/{activity_id}', method=method,
                                headers=self.headers, json=data)

    def create_activity(self, **values):
        activity = db.session.get(Activity, self.activity_id)
        data = dict(name='散歩', reading='さんぽ', group_id=activity.group_id, unit='minutes')
        return self.post('/activities', {**data, **values})

    def preview(self, activity_id):
        return self.get(f'/activities/{activity_id}/delete-preview').json

    def test_manage_by_id_with_creation_retry_and_revision(self):
        original = self.create_activity()
        self.assertEqual(original.status_code, 201, original.json)
        item = original.json['item']
        self.assertEqual(self.create_activity().json['item']['id'], item['id'])
        self.assertEqual(self.create_activity(name='違う名前').status_code, 409)
        self.assertEqual(Activity.query.count(), 2)
        new_group = ActivityGroup(name='運動')
        db.session.add(new_group)
        db.session.commit()
        self.assertIn(dict(id=new_group.id, name='運動'), self.get('/activity-groups').json['items'])
        updated = self.manage('PATCH', item['id'], dict(revision=item['revision'], group_id=new_group.id,
                                                       name='ウォーキング', reading='うぉーきんぐ', is_active=False))
        self.assertEqual(updated.status_code, 200, updated.json)
        self.assertEqual(updated.json['item']['group_name'], '運動')
        self.assertEqual(self.get('/activities?q=うぉ').json['items'], [])
        self.assertEqual(self.get('/activities?q=うぉ&include_inactive=1').json['items'][0]['id'], item['id'])
        self.assertEqual(self.manage('PATCH', item['id'], dict(revision=item['revision'], name='上書き')).status_code, 409)

    def test_activity_field_validation(self):
        for fields in (dict(name='   '), dict(reading='サンポ'), dict(name='長' * 81),
                       dict(group_id=999999), dict(group_id=True), dict(unit='seconds'), dict(asset_key='abc')):
            with self.subTest(fields=fields):
                self.assertEqual(self.create_activity(**fields).status_code, 400)
        self.assertEqual(Activity.query.count(), 1)

    def test_delete_confirmation_bound_to_id_and_current_data(self):
        item = self.create_activity().json['item']
        confirmation = self.preview(item['id'])['confirmation']
        self.assertEqual(self.manage('DELETE', item['id'], {}).status_code, 400)
        self.assertEqual(self.manage('DELETE', self.activity_id, dict(confirmation=confirmation)).status_code, 409)
        self.assertEqual(self.client.put(f"/api/activities/{item['id']}", json={'name': '散歩コース'}).status_code, 200)
        self.assertEqual(self.manage('DELETE', item['id'], dict(confirmation=confirmation)).status_code, 409)
        fresh = self.preview(item['id'])
        self.assertEqual(fresh['item']['name'], '散歩コース')
        response = self.manage('DELETE', item['id'], dict(confirmation=fresh['confirmation']))
        self.assertEqual(response.json, dict(id=item['id'], deleted=True))
        self.assertEqual(self.manage('DELETE', item['id'], dict(confirmation=fresh['confirmation'])).status_code, 404)
        self.assertEqual(self.create_activity().status_code, 409)
        self.assertEqual(Activity.query.count(), 1)

    def test_delete_confirmation_expires(self):
        from itsdangerous import TimestampSigner
        with patch.object(TimestampSigner, 'get_timestamp', return_value=100):
            confirmation = self.preview(self.activity_id)['confirmation']
        with patch.object(TimestampSigner, 'get_timestamp', return_value=401):
            self.assertEqual(self.manage('DELETE', self.activity_id, dict(confirmation=confirmation)).status_code, 409)
        self.assertIsNotNone(db.session.get(Activity, self.activity_id))

    def test_delete_rechecks_records_and_offers_inactivation(self):
        preview = self.preview(self.activity_id)
        record_id = self.make_record()
        denied = self.manage('DELETE', self.activity_id, dict(confirmation=preview['confirmation']))
        self.assertEqual(denied.status_code, 409)
        self.assertIn('records_exist', denied.json['blocked_by'])
        current = self.preview(self.activity_id)
        self.assertFalse(current['can_delete'])
        self.assertEqual(current['record_count'], 1)
        self.assertEqual(current['alternative'], 'set_inactive')
        self.assertNotIn('confirmation', current)
        revision = current['item']['revision']
        self.assertEqual(self.manage('PATCH', self.activity_id, dict(revision=revision, unit='count')).status_code, 409)
        self.assertEqual(self.manage('PATCH', self.activity_id, dict(revision=revision, is_active=False)).status_code, 200)
        self.assertEqual(db.session.get(Record, record_id).activity_id, self.activity_id)

    def test_delete_rechecks_sessions_and_blocks_edits_during_measurement(self):
        before = self.preview(self.activity_id)
        timer = self.start().json['item']
        running = self.preview(self.activity_id)
        self.assertEqual(running['active_session_count'], 1)
        self.assertEqual(running['alternative'], 'finish_in_chronoloft_first')
        self.assertNotIn('confirmation', running)
        self.assertEqual(self.manage('PATCH', self.activity_id,
                         dict(revision=before['item']['revision'], name='変更')).status_code, 409)
        self.assertEqual(self.manage('DELETE', self.activity_id, dict(confirmation=before['confirmation'])).status_code, 409)
        # キャンセルの履歴だけでも、使用済みIDを別の項目へ付け替えない。
        self.assertEqual(self.client.post(f"/api/stopwatches/{timer['id']}/cancel",
                                         json={'revision': timer['revision']}).status_code, 200)
        after = self.preview(self.activity_id)
        self.assertEqual(after['past_session_count'], 1)
        self.assertIn('session_history_exists', after['blocked_by'])
        self.assertEqual(Record.query.count(), 0)

    def test_activity_management_requires_local_bearer(self):
        path = f'/api/external/v1/activities/{self.activity_id}/delete-preview'
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path, headers=self.headers,
                         environ_overrides={'REMOTE_ADDR': '192.0.2.123'}).status_code, 403)

    def manage_record(self, method, record_id, data):
        return self.client.open(f'/api/external/v1/records/{record_id}', method=method,
                                headers=self.headers, json=data)

    def record_detail(self, record_id):
        return self.get(f'/records/{record_id}').json['item']

    def record_preview(self, record_id):
        return self.get(f'/records/{record_id}/delete-preview').json

    def test_record_candidates_filter_dates_and_page_stable_ties(self):
        item = db.session.get(Activity, self.activity_id)
        other = Activity(name='腕立て', group_id=item.group_id, unit=ActivityUnitType.COUNT)
        db.session.add(other)
        db.session.flush()
        date = dt.datetime(2026, 1, 1, 15)
        records = [Record(activity_id=owner, created_at=when, value=30) for owner, when in (
            (item.id, date), (item.id, date), (other.id, date), (item.id, date + dt.timedelta(days=1))
        )]
        db.session.add_all(records)
        db.session.commit()
        query = dict(activity_id=item.id, **{'from': '2026-01-02T00:00:00+09:00', 'to': '2026-01-03T00:00:00+09:00'},
                     limit=1)
        first = self.get('/records', query_string=query).json
        self.assertEqual(first['next_offset'], 1)
        self.assertEqual(first['items'][0]['id'], records[1].id)
        self.assertEqual(first['items'][0]['started_at'], '2026-01-01T14:30:00+00:00')
        second = self.get('/records', query_string={**query, 'offset': first['next_offset']}).json
        self.assertEqual(second['items'][0]['id'], records[0].id)
        self.assertIsNone(second['next_offset'])
        for invalid in (dict(limit=101), dict(activity_id=True), dict(offset=-1), {'from': '2026-01-02'}):
            self.assertEqual(self.get('/records', query_string=invalid).status_code, 400)

    def test_record_edit_matches_units_and_uses_utc(self):
        record_id = self.make_record()
        # 既存DBに更新番号がない場合も編集できる。
        db.session.execute(ExternalRecordRevision.__table__.delete())
        source = db.session.get(Activity, self.activity_id)
        target = Activity(name='調査', group_id=source.group_id, unit=ActivityUnitType.MINUTES)
        incompatible = Activity(name='腕立て', group_id=source.group_id, unit=ActivityUnitType.COUNT)
        db.session.add_all([target, incompatible])
        db.session.commit()
        revision = self.record_detail(record_id)['revision']
        rejected = self.manage_record('PATCH', record_id, dict(revision=revision, activity_id=incompatible.id))
        self.assertEqual(rejected.status_code, 400)
        edited = self.manage_record('PATCH', record_id, dict(
            revision=revision, activity_id=target.id, started_at='2026-01-02T09:00:00+09:00',
            created_at='2026-01-02T09:35:00+09:00', memo='上\n下'))
        self.assertEqual(edited.status_code, 200, edited.json)
        row = edited.json['item']
        self.assertEqual((row['activity_name'], row['value'], row['memo']), ('調査', 35, '上 下'))
        self.assertEqual(row['created_at'], '2026-01-02T00:35:00+00:00')
        self.assertEqual(row['started_at'], '2026-01-02T00:00:00+00:00')
        self.assertEqual(db.session.get(Record, record_id).created_at, dt.datetime(2026, 1, 2, 0, 35))
        self.assertEqual(self.manage_record('PATCH', record_id,
                         dict(revision=revision, memo='古い内容')).status_code, 409)
        for invalid in (dict(value=-1), dict(value=True), dict(value=1e100),
                        dict(created_at='2026-01-02T09:35:00'),
                        dict(started_at='2026-01-02T10:00:00+09:00')):
            self.assertEqual(self.manage_record('PATCH', record_id,
                             dict(revision=row['revision'], **invalid)).status_code, 400)

    def test_record_delete_consent_rechecks_screen_edits_and_exact_id(self):
        first, other = self.make_record(), self.make_record()
        preview = self.record_preview(first)
        self.assertEqual(preview['item']['id'], first)
        self.assertTrue(preview['removes_from_totals'])
        token = dict(confirmation=preview['confirmation'])
        self.assertEqual(self.manage_record('DELETE', first, {}).status_code, 400)
        self.assertEqual(self.manage_record('DELETE', other, token).status_code, 409)
        activity_token = self.preview(self.create_activity().json['item']['id'])['confirmation']
        self.assertEqual(self.manage_record('DELETE', first, dict(confirmation=activity_token)).status_code, 409)
        self.assertEqual(self.client.put(f'/api/records/{first}', json={'memo': '画面で更新'}).status_code, 200)
        self.assertEqual(self.manage_record('DELETE', first, token).status_code, 409)
        stale_edit = self.manage_record('PATCH', first, dict(revision=preview['item']['revision'], value=5))
        self.assertEqual(stale_edit.status_code, 409)
        fresh = self.record_preview(first)
        self.assertEqual(self.manage_record('DELETE', first, dict(confirmation=fresh['confirmation'])).json,
                         {'id': first, 'deleted': True})
        self.assertEqual(Record.query.one().id, other)

    def test_reused_record_id_cannot_apply_old_confirmation_or_retry(self):
        data = dict(activity_id=self.activity_id, value=15, created_at='2026-01-01T12:00:00Z', memo='同じ内容')
        saved_id = self.post('/records', data).json['id']
        preview = self.record_preview(saved_id)
        self.assertEqual(self.client.delete(f'/api/records/{saved_id}').status_code, 200)
        replacement_id = self.post('/records', data, key='replacement').json['id']
        self.assertEqual(saved_id, replacement_id)
        self.assertEqual(self.post('/records', data).status_code, 410)
        self.assertEqual(self.manage_record('DELETE', saved_id, dict(confirmation=preview['confirmation'])).status_code, 409)
        self.assertEqual(self.manage_record('PATCH', saved_id,
                         dict(revision=preview['item']['revision'], value=1)).status_code, 409)
        self.assertEqual(Record.query.one().value, 15)

    def test_record_delete_unlinks_completed_session_without_resaving(self):
        session = self.start(started_at='2026-01-01T09:00:00Z').json['item']
        url = f"/sessions/{session['id']}/finish"
        finish = dict(revision=session['revision'], ended_at='2026-01-01T09:30:00Z')
        record_id = self.post(url, finish).json['item']['record_id']
        impact = self.record_preview(record_id)
        self.assertEqual(impact['linked_session_count'], 1)
        self.assertEqual(self.manage_record('DELETE', record_id, dict(confirmation=impact['confirmation'])).status_code, 200)
        replay = self.post(url, finish).json['item']
        self.assertEqual(replay['status'], 'completed')
        self.assertIsNone(replay['record_id'])
        self.assertEqual(Record.query.count(), 0)
