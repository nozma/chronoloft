"""合成データを認証済みの外部AI入口から読み、集計除外の漏れを検証する。"""
import datetime as dt
from test_backend import DatabaseTestCase
from app import db
from app.models import Activity, ActivityGroup, ActivityUnitType, ExternalCheckin, LocalSetting, Record


class ExternalExclusionTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.app.config['EXTERNAL_API_TOKEN'] = 'synthetic-token-' + 'x' * 32
        self.headers = {'Authorization': 'Bearer ' + self.app.config['EXTERNAL_API_TOKEN'],
                        'Idempotency-Key': 'synthetic'}

    def call(self, method, path, data=None, key='synthetic'):
        return self.client.open('/api/external/v1' + path, method=method, json=data,
                                headers={**self.headers, 'Idempotency-Key': key})

    def exclude(self, group=False, enabled=True):
        item = db.session.get(Activity, self.activity_id)
        key = 'groupExclusions' if group else 'activityExclusions'
        value = {str(item.group_id if group else item.id): enabled}
        response = self.client.patch('/api/settings/local', json={key: value})
        self.assertEqual(response.status_code, 200)

    def test_activity_and_group_exclusions_cover_every_resource_and_retries(self):
        for group in (False, True):
            with self.subTest(group=group):
                self.exclude(group, False)
                record = self.call('POST', '/records', {'activity_id': self.activity_id, 'value': 2,
                                   'memo': '秘密の記録'}, key=f'record-{group}').json['id']
                session = self.call('POST', '/sessions', {'activity_id': self.activity_id,
                                    'memo': '秘密の計測'}, key=f'session-{group}').json['item']
                due = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat()
                schedule = self.call('POST', '/schedules', {'kind': 'finish', 'due_at': due,
                                     'session_id': session['id']}, key=f'schedule-{group}').json['item']
                db.session.add(ExternalCheckin(session_id=session['id'], detected_at=1,
                               typical_minutes=10, threshold_minutes=30, sample_count=3))
                db.session.commit()
                self.exclude(group)
                for path in ('/activities', '/activities?include_inactive=1', '/activities?q=読書',
                             '/records', f'/records?activity_id={self.activity_id}', '/sessions/active',
                             '/schedules?status=all', '/checkins'):
                    response = self.call('GET', path)
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertEqual(response.json['items'], [], path)
                if group:
                    self.assertEqual(self.call('GET', '/activity-groups').json['items'], [])
                for method, path, data in (
                    ('GET', f'/activities/{self.activity_id}', None),
                    ('GET', f'/activities/{self.activity_id}/delete-preview', None),
                    ('PATCH', f'/activities/{self.activity_id}', {'revision': 'x', 'name': '変更'}),
                    ('GET', f'/records/{record}', None),
                    ('GET', f'/records/{record}/delete-preview', None),
                    ('PATCH', f'/records/{record}', {'revision': 'x', 'memo': '変更'}),
                    ('POST', f'/sessions/{session["id"]}/finish', {'revision': session['revision']}),
                    ('POST', f'/schedules/{schedule["id"]}/cancel', {}),
                ):
                    response = self.call(method, path, data)
                    self.assertEqual(response.status_code, 404, (path, response.json))
                self.assertEqual(self.call('POST', '/checkins/' + session['id'] + '/claim', {}).status_code, 409)
                self.assertEqual(self.call('POST', '/sessions', {'activity_id': self.activity_id,
                                 'memo': '秘密の計測'}, key=f'session-{group}').status_code, 404)
                self.assertEqual(self.call('POST', '/records', {'activity_id': self.activity_id, 'value': 2,
                                 'memo': '秘密の記録'}, key=f'record-{group}').status_code, 410)
                self.assertEqual(self.call('POST', '/schedules', {'kind': 'finish', 'due_at': due,
                                 'session_id': session['id']}, key=f'schedule-{group}').status_code, 404)
                self.assertEqual(self.call('POST', '/records', {'activity_id': self.activity_id,
                                 'value': 1}, key='hidden-write').status_code, 400)
                # 通常画面の取得と保存済みデータは変わらない。
                self.assertTrue(self.client.get('/api/activities').json)
                self.assertIsNotNone(db.session.get(Record, record))
                self.exclude(group, False)
                self.assertEqual(self.call('GET', f'/records/{record}').status_code, 200)
                self.call('POST', f'/sessions/{session["id"]}/finish', {'revision': session['revision']})

    def test_group_descendants_pagination_and_other_terminal_settings(self):
        group = ActivityGroup(name='秘密グループ')
        hidden = Activity(name='秘密子項目', group=group, unit=ActivityUnitType.COUNT)
        db.session.add(hidden)
        db.session.flush()
        db.session.add_all([Record(activity_id=hidden.id, value=1, memo='非公開') for _ in range(3)])
        db.session.add(Record(activity_id=self.activity_id, value=1, memo='公開'))
        db.session.commit()
        self.client.patch('/api/settings/local', json={'groupExclusions': {str(group.id): True}})
        remote = self.client.patch('/api/settings/local', json={'groupExclusions': {}},
                                   environ_overrides={'REMOTE_ADDR': '192.168.1.2'})
        self.assertEqual(remote.status_code, 403)
        response = self.call('GET', '/records?limit=1')
        self.assertEqual([row['memo'] for row in response.json['items']], ['公開'])
        self.assertIsNone(response.json['next_offset'])
        self.assertNotIn('秘密', str(self.call('GET', '/activities').json))
        self.assertEqual(self.call('POST', '/activities', {'name': '追加', 'group_id': group.id,
                         'unit': 'count'}).status_code, 400)

    def test_missing_settings_fail_closed(self):
        db.session.delete(db.session.get(LocalSetting, 'activityExclusions'))
        db.session.commit()
        self.assertEqual(self.call('GET', '/activities').status_code, 503)
        self.assertEqual(self.call('POST', '/sessions', {'activity_id': self.activity_id}).status_code, 503)

    def test_mutation_targets_and_preissued_confirmations_cannot_bypass_exclusion(self):
        group_id = db.session.get(Activity, self.activity_id).group_id
        target = Activity(name='除外先', group_id=group_id, unit=ActivityUnitType.MINUTES)
        db.session.add(target)
        db.session.commit()
        record_id = self.make_record()
        original = self.call('GET', f'/records/{record_id}').json['item']
        db.session.get(LocalSetting, 'activityExclusions').value = {str(target.id): True}
        db.session.commit()
        denied = self.call('PATCH', f'/records/{record_id}', {'revision': original['revision'],
                           'activity_id': target.id})
        self.assertEqual(denied.status_code, 400)
        self.assertEqual(db.session.get(Record, record_id).activity_id, self.activity_id)
        preview = self.call('GET', f'/records/{record_id}/delete-preview').json
        self.exclude()
        self.assertEqual(self.call('DELETE', f'/records/{record_id}',
                         {'confirmation': preview['confirmation']}).status_code, 404)
        self.assertIsNotNone(db.session.get(Record, record_id))

    def test_activity_creation_retry_and_moved_session_record_are_hidden(self):
        group_id = db.session.get(Activity, self.activity_id).group_id
        data = {'name': '作成後に除外', 'group_id': group_id, 'unit': 'minutes'}
        created = self.call('POST', '/activities', data).json['item']
        start = {'activity_id': self.activity_id, 'started_at': '2026-01-01T09:00:00Z'}
        started = self.call('POST', '/sessions', start, key='start').json['item']
        finished = self.call('POST', '/sessions/' + started['id'] + '/finish',
                             {'revision': started['revision'], 'ended_at': '2026-01-01T09:15:00Z'}).json['item']
        self.assertIsNotNone(finished['record_id'])
        db.session.get(Record, finished['record_id']).activity_id = created['id']
        db.session.get(LocalSetting, 'activityExclusions').value = {str(created['id']): True}
        db.session.commit()
        self.assertEqual(self.call('POST', '/activities', data).status_code, 409)
        self.assertEqual(self.call('POST', '/sessions', start, key='start').status_code, 404)
        self.assertEqual(self.call('POST', '/sessions/' + started['id'] + '/finish',
                         {'revision': finished['revision']}).status_code, 404)

    def test_malformed_settings_fail_closed(self):
        for value in (None, [], {'1': 'false'}, {'invalid': False}):
            with self.subTest(value=value):
                # JSON nullも含めて、旧データや破損を想定する。
                db.session.get(LocalSetting, 'groupExclusions').value = value
                db.session.commit()
                self.assertEqual(self.call('GET', '/activities').status_code, 503)

    def test_initial_import_and_partial_edits_preserve_other_exclusions(self):
        for key in ('groupExclusions', 'activityExclusions'):
            with self.subTest(key=key):
                # 空の別画面が先に起動していても、既存画面の除外を追加で取り込む。
                self.client.post('/api/settings/local', json={key: {}})
                self.client.post('/api/settings/local', json={key: {'01': True}})
                response = self.client.patch('/api/settings/local/exclusions',
                                             json={'key': key, 'changes': {'2': True}})
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json['settings'][key], {'1': True, '2': True})
                self.client.post('/api/settings/local', json={key: {}})
                self.client.patch('/api/settings/local/exclusions', json={'key': key, 'changes': {'2': False}})
                self.assertEqual(db.session.get(LocalSetting, key).value, {'1': True, '2': False})
                self.assertEqual(self.call('GET', '/activities').json['items'], [])
                denied = self.client.patch('/api/settings/local/exclusions',
                                          json={'key': key, 'changes': {'1': False}},
                                          environ_overrides={'REMOTE_ADDR': '192.168.1.2'})
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(self.call('GET', '/activities').json['items'], [])
                self.client.patch('/api/settings/local', json={key: {}})

    def test_legacy_id_alias_is_excluded_even_before_reimport(self):
        for key in ('groupExclusions', 'activityExclusions'):
            with self.subTest(key=key):
                db.session.get(LocalSetting, key).value = {'01': True, '1': False}
                db.session.commit()
                self.assertEqual(self.call('GET', '/activities').json['items'], [])
                self.assertEqual(self.call('GET', '/activities/1').status_code, 404)
                if key == 'groupExclusions':
                    self.assertEqual(self.call('GET', '/activity-groups').json['items'], [])
                self.client.patch('/api/settings/local', json={key: {}})

    def test_initial_import_does_not_clear_corrupt_saved_exclusions(self):
        db.session.get(LocalSetting, 'activityExclusions').value = ['1']
        db.session.commit()
        response = self.client.post('/api/settings/local', json={'activityExclusions': {}})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.call('GET', '/activities').status_code, 503)

    def test_record_preview_does_not_count_sessions_of_excluded_activities(self):
        hidden = Activity(name='除外された計測元', group_id=1, unit=ActivityUnitType.MINUTES)
        db.session.add(hidden)
        db.session.commit()
        session = self.call('POST', '/sessions', {'activity_id': hidden.id,
                            'started_at': '2026-01-01T09:00:00Z'}).json['item']
        finished = self.call('POST', '/sessions/' + session['id'] + '/finish',
                             {'revision': session['revision'], 'ended_at': '2026-01-01T09:15:00Z'}).json['item']
        self.assertIsNotNone(finished['record_id'])
        record = db.session.get(Record, finished['record_id'])
        record.activity_id = self.activity_id
        db.session.get(LocalSetting, 'activityExclusions').value = {str(hidden.id): True}
        db.session.commit()
        preview = self.call('GET', f'/records/{record.id}/delete-preview')
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json['linked_session_count'], 0)

    def test_partial_update_cannot_initialize_missing_exclusions(self):
        db.session.delete(db.session.get(LocalSetting, 'activityExclusions'))
        db.session.commit()
        response = self.client.patch('/api/settings/local/exclusions',
                                     json={'key': 'activityExclusions', 'changes': {'2': True}})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.call('GET', '/activities').status_code, 503)
        self.assertIsNone(db.session.get(LocalSetting, 'activityExclusions'))
        imported = self.client.post('/api/settings/local', json={'activityExclusions': {'1': True}})
        self.assertEqual(imported.status_code, 200)
        response = self.client.patch('/api/settings/local/exclusions',
                                     json={'key': 'activityExclusions', 'changes': {'2': True}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['settings']['activityExclusions'], {'1': True, '2': True})
        self.assertEqual(self.call('GET', '/activities').json['items'], [])

    def test_implicit_external_start_uses_only_visible_record_times(self):
        hidden = Activity(name='除外対象', group=ActivityGroup(name='除外グループ'),
                          unit=ActivityUnitType.MINUTES)
        visible_end = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(hours=1)
        hidden_end = visible_end + dt.timedelta(hours=1)
        db.session.add(hidden)
        db.session.flush()
        db.session.add_all([Record(activity_id=self.activity_id, value=1, created_at=visible_end),
                            Record(activity_id=hidden.id, value=1, created_at=hidden_end)])
        db.session.commit()
        self.client.patch('/api/settings/local', json={'groupExclusions': {str(hidden.group_id): True}})
        response = self.call('POST', '/sessions', {'activity_id': self.activity_id})
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(response.json['item']['started_at'],
                         visible_end.replace(tzinfo=dt.timezone.utc).timestamp() * 1000)

    def test_retries_do_not_link_excluded_original_targets_to_visible_destinations(self):
        original = db.session.get(Activity, self.activity_id)
        other = ActivityGroup(name='移動先')
        target = Activity(name='移動先項目', group=other, unit=ActivityUnitType.MINUTES)
        db.session.add(target)
        db.session.commit()
        create = {'name': '移動する項目', 'group_id': original.group_id, 'unit': 'minutes'}
        record = {'activity_id': original.id, 'value': 1}
        created_id = self.call('POST', '/activities', create).json['item']['id']
        record_id = self.call('POST', '/records', record).json['id']
        db.session.get(Activity, created_id).group_id = other.id
        db.session.get(Record, record_id).activity_id = target.id
        db.session.commit()
        self.exclude(group=True)
        self.assertEqual(self.call('GET', f'/activities/{created_id}').status_code, 200)
        self.assertEqual(self.call('GET', f'/records/{record_id}').status_code, 200)
        self.assertEqual(self.call('POST', '/activities', create).status_code, 409)
        self.assertEqual(self.call('POST', '/records', record).status_code, 410)
        self.exclude(group=True, enabled=False)
        self.assertEqual(self.call('POST', '/activities', create).json['item']['id'], created_id)
        self.assertEqual(self.call('POST', '/records', record).json['id'], record_id)

    def test_search_during_move_never_returns_excluded_group(self):
        import sqlite3
        import tempfile
        from contextlib import closing
        from pathlib import Path
        from unittest.mock import patch
        from app import create_app
        from app.routes import external_routes

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'synthetic.db'
            with patch('app.get_os_db_path', return_value=str(path)), \
                    patch('app.dot_integration.connection_directory', return_value=Path(root) / 'integration'):
                app = create_app()
            app.config.update(EXTERNAL_API_TOKEN=self.app.config['EXTERNAL_API_TOKEN'], DISCORD_RPC_ENABLED=False)
            try:
                with app.app_context():
                    db.create_all()
                    visible = Activity(name='公開項目', group=ActivityGroup(name='公開グループ'),
                                       unit=ActivityUnitType.COUNT)
                    hidden = ActivityGroup(name='非公開グループ')
                    db.session.add_all([visible, hidden])
                    db.session.commit()
                    item_id, hidden_id = visible.id, hidden.id
                    db.session.remove()
                    client = app.test_client()
                    api = '/api/external/v1/activities'
                    client.patch('/api/settings/local', json={
                        'groupExclusions': {str(hidden_id): True}, 'activityExclusions': {}})
                    allowed = external_routes.visible_activity_ids
                    with closing(sqlite3.connect(path)) as writer:
                        writer.execute('PRAGMA journal_mode=WAL')

                        def move_after_visibility_check():
                            ids = allowed()
                            writer.execute('UPDATE activity SET group_id=? WHERE id=?', (hidden_id, item_id))
                            writer.commit()
                            return ids

                        with patch.object(external_routes, 'visible_activity_ids', move_after_visibility_check):
                            result = client.get(api, headers=self.headers)
                        self.assertEqual(result.status_code, 200, result.json)
                        self.assertEqual([item['group_name'] for item in result.json['items']], ['公開グループ'])
                        self.assertEqual(client.get(api, headers=self.headers).json['items'], [])
            finally:
                app.extensions['lan_auth_db'].close()
                with app.app_context():
                    db.session.remove()
                    db.engine.dispose()

    def test_start_response_does_not_read_group_again_after_commit(self):
        from unittest.mock import patch

        hidden = ActivityGroup(name='非公開グループ')
        db.session.add(hidden)
        db.session.commit()
        hidden_id = hidden.id
        self.client.patch('/api/settings/local', json={'groupExclusions': {str(hidden_id): True}})

        def move_after_commit(session):
            db.session.get(Activity, self.activity_id).group_id = hidden_id
            db.session.commit()

        with patch('app.routes.stopwatch_routes.sync_discord', side_effect=move_after_commit):
            response = self.call('POST', '/sessions', {'activity_id': self.activity_id})
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(response.json['item']['activity_group'], '学習')
        self.assertEqual(self.call('GET', '/sessions/active').json['items'], [])

    def test_stale_import_cannot_reverse_explicit_unexclude(self):
        for key in ('activityExclusions', 'groupExclusions'):
            with self.subTest(key=key):
                item = db.session.get(Activity, self.activity_id)
                target = str(item.id if key == 'activityExclusions' else item.group_id)
                stale = {key: {target: True}}
                self.client.post('/api/settings/local', json=stale)
                self.assertEqual(self.call('GET', '/activities').json['items'], [])
                def change(excluded):
                    response = self.client.patch('/api/settings/local/exclusions',
                                                 json={'key': key, 'changes': {target: excluded}})
                    self.assertEqual(response.status_code, 200, response.json)
                change(False)
                self.client.post('/api/settings/local', json=stale)
                self.assertEqual(self.call('GET', f'/activities/{item.id}').status_code, 200)
                change(True)
                self.assertEqual(self.call('GET', f'/activities/{item.id}').status_code, 404)
                change(False)

    def test_unreadable_exclusion_json_blocks_reads_and_writes_until_repaired(self):
        for key in ('activityExclusions', 'groupExclusions'):
            with self.subTest(key=key):
                def store_raw(value):
                    db.session.connection().exec_driver_sql(
                        'UPDATE local_setting SET value = ? WHERE key = ?', (value, key))
                    db.session.commit()

                store_raw('{"1":')
                for response in (self.call('GET', '/activities'),
                                 self.call('POST', '/records', {'activity_id': self.activity_id, 'value': 1})):
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json, {'error': 'exclusion_settings_unavailable'})
                self.assertEqual(Record.query.count(), 0)
                store_raw('{}')
                self.assertEqual(self.call('GET', '/activities').status_code, 200)

    def test_corrupt_exclusion_does_not_break_other_settings_or_block_explicit_repair(self):
        key = 'activityExclusions'
        db.session.connection().exec_driver_sql(
            'UPDATE local_setting SET value = ? WHERE key = ?', ('{"1":', key))
        db.session.commit()
        settings = '/api/settings/local'
        self.assertEqual(self.client.get(settings).status_code, 200)
        saved = self.client.patch(settings, json={'language': 'en'})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.get(settings).json['settings']['language'], 'en')
        self.assertEqual(self.client.post(settings, json={key: {}}).status_code, 503)
        self.assertEqual(self.client.patch(settings + '/exclusions',
                         json={'key': key, 'changes': {'1': False}}).status_code, 503)
        self.assertEqual(self.call('GET', '/activities').status_code, 503)
        self.assertEqual(self.client.patch(settings, json={key: {'1': True}}).status_code, 200)
        result = self.call('GET', '/activities')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json['items'], [])
