"""外部AI向けのローカル操作API。計測はデスクトップの設定に従う。"""
import datetime as dt
import hashlib
import json
import math
import re
import secrets
import time
import unicodedata
import uuid

from flask import Blueprint, current_app, g, jsonify, request
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import func
from sqlalchemy.orm import joinedload
from .. import db
from ..models import (Activity, ActivityGroup, ActivityUnitType, ExternalActivityRequest,
                      ExternalRecordRequest, ExternalRecordRevision, ExternalSessionRequest,
                      Record, StopwatchSession, LocalSetting)
from ..transactions import sqlite_transaction as external_transaction
from .activity_routes import apply_activity_fields, has_active_stopwatch, new_activity_item, valid_reading
from .record_routes import apply_record_fields
from .settings_routes import normalize_exclusions, valid as valid_local_setting
from .stopwatch_routes import (_lock, database_errors, default_start_time, managed_main_device_ids, managed_main_session, managed_start_values,
                               operate_session, serialize, start_session)

external_bp = Blueprint('external', __name__, url_prefix='/api/external/v1')
NAMESPACE = uuid.UUID('d0783918-b7c2-4a82-aac2-d335cd3b71ce')
ACTIVITY_FIELDS = ('name', 'reading', 'group_id', 'unit')
DELETE_CONFIRMATION_SECONDS = 300


class InvalidInput(ValueError):
    pass


def install_external_api(app):
    from . import external_schedule_routes  # 予約と長時間確認のルートを登録する。
    from ..external_scheduler import initialize_scheduler_tables
    with app.app_context(), db.engine.begin() as connection:
        ExternalRecordRequest.__table__.create(connection, checkfirst=True)
        ExternalRecordRevision.__table__.create(connection, checkfirst=True)
        ExternalSessionRequest.__table__.create(connection, checkfirst=True)
        ExternalActivityRequest.__table__.create(connection, checkfirst=True)
        initialize_scheduler_tables(connection)
    app.register_blueprint(external_bp)


@external_bp.before_request
def authenticate():
    # LAN共有やブラウザーのログインだけでは利用できない。
    if not g.chronoloft_local or request.headers.get('Origin'):
        return jsonify(error='external_api_local_only'), 403
    from ..dot_integration import external_token
    token = external_token(current_app)
    if not isinstance(token, str) or len(token) < 32:
        return jsonify(error='external_api_disabled'), 503
    supplied = request.headers.get('Authorization', '')
    if not secrets.compare_digest(supplied.encode(), ('Bearer ' + token).encode()):
        return jsonify(error='unauthorized'), 401
    settings = {row.key: row.value for row in LocalSetting.query.filter(
        LocalSetting.key.in_(('groupExclusions', 'activityExclusions')))}
    if len(settings) != 2 or not all(valid_local_setting(key, value) for key, value in settings.items()):
        return jsonify(error='exclusion_settings_unavailable'), 503


def visible_activity_ids():
    # 起動端末の設定だけを使い、取り込み前や破損時は公開しない。
    settings = {row.key: row.value for row in LocalSetting.query.filter(
        LocalSetting.key.in_(('groupExclusions', 'activityExclusions')))}
    if len(settings) != 2 or not all(valid_local_setting(key, value) for key, value in settings.items()):
        return set()
    groups = normalize_exclusions(settings['groupExclusions'])
    activities = normalize_exclusions(settings['activityExclusions'])
    return {item.id for item in db.session.query(Activity.id, Activity.group_id)
            if not activities.get(str(item.id))
            and not groups.get(str(item.group_id))}


def excluded_group_ids():
    groups = db.session.get(LocalSetting, 'groupExclusions')
    if groups and valid_local_setting('groupExclusions', groups.value):
        return {key for key, value in normalize_exclusions(groups.value).items() if value}
    return {str(item.id) for item in ActivityGroup.query}


def visible(item):
    return item is not None and item.id in visible_activity_ids()


def visible_session(item, allowed_ids=None):
    if allowed_ids is None:
        allowed_ids = visible_activity_ids()
    if item is None or item.activity_id not in allowed_ids:
        return False
    # 記録の移動後も、計測経由で除外記録のIDを公開しない。
    record = db.session.get(Record, item.record_id) if item.record_id else None
    return record is None or record.activity_id in allowed_ids


@external_bp.errorhandler(InvalidInput)
def invalid(error):
    return jsonify(error=str(error)), 400


def body(allowed):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) - set(allowed):
        raise InvalidInput('invalid_fields')
    return data


def utc_timestamp(value):
    try:
        if not isinstance(value, str):
            raise ValueError()
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError, TypeError):
        raise InvalidInput('invalid_timestamp')


def timestamp(value):
    # 計測開始・終了と直接記録は未来を指定できない。既存記録編集では画面と同様に指定できる。
    parsed = utc_timestamp(value)
    if not 0 < parsed.timestamp() <= time.time():
        raise InvalidInput('invalid_timestamp')
    return parsed


def memo(data):
    value = data.get('memo', '')
    if not isinstance(value, str) or len(value) > 10000:
        raise InvalidInput('invalid_memo')
    return value


def activity(data):
    value = data.get('activity_id')
    if not valid_db_id(value):
        raise InvalidInput('activity_id_required')
    item = db.session.get(Activity, value)
    if not visible(item) or not item.is_active or item.unit is None:
        raise InvalidInput('activity_unavailable')
    return item


def key():
    value = request.headers.get('Idempotency-Key', '')
    if not 1 <= len(value) <= 200 or not value.isascii() or not value.isprintable():
        raise InvalidInput('idempotency_key_required')
    return hashlib.sha256(value.encode()).hexdigest()


def fingerprint(data):
    try:
        encoded = json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    except UnicodeError:
        raise InvalidInput('invalid_text') from None
    return hashlib.sha256(encoded).hexdigest()


def normalize(value):
    return unicodedata.normalize('NFKC', value).casefold().strip()


def valid_db_id(value):
    return type(value) is int and 0 < value <= 9223372036854775807


def activity_fields(data):
    fields = dict(data)
    if 'name' in fields:
        name = fields['name']
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise InvalidInput('invalid_activity_name')
        try:
            name.encode()
        except UnicodeError:
            raise InvalidInput('invalid_activity_name') from None
    if 'reading' in fields and not valid_reading(fields['reading']):
        raise InvalidInput('invalid_activity_reading')
    if 'group_id' in fields:
        group_id = fields['group_id']
        if (not valid_db_id(group_id) or not db.session.get(ActivityGroup, group_id)
                or str(group_id) in excluded_group_ids()):
            raise InvalidInput('activity_group_not_found')
    if 'unit' in fields:
        try:
            fields['unit'] = ActivityUnitType(fields['unit'])
        except ValueError:
            raise InvalidInput('invalid_activity_unit') from None
    if 'is_active' in fields and type(fields['is_active']) is not bool:
        raise InvalidInput('invalid_activity_state')
    return fields


def activity_summary(item):
    return dict(id=item.id, name=item.name, reading=item.reading,
                group_id=item.group_id, group_name=item.group.name if item.group else None,
                unit=item.unit.value if item.unit else None)


def activity_details(item):
    state = dict(activity_summary(item), is_active=item.is_active, tag_ids=sorted(tag.id for tag in item.tags))
    identity = dict(state, created_at=item.created_at.isoformat() if item.created_at else None,
                    asset_key=item.asset_key)
    return dict(state, revision=fingerprint(identity))


def load_activity(activity_id):
    item = db.session.get(Activity, activity_id) if valid_db_id(activity_id) else None
    return item if visible(item) else None


def delete_impact(item):
    record_count = Record.query.filter_by(activity_id=item.id).count()
    sessions = dict(db.session.query(StopwatchSession.status, func.count(StopwatchSession.id))
                    .filter_by(activity_id=item.id).group_by(StopwatchSession.status).all())
    active_count = sessions.get('running', 0) + sessions.get('confirming', 0)
    past_count = sum(sessions.values()) - active_count
    blocked_by = [reason for count, reason in ((record_count, 'records_exist'),
                  (active_count, 'active_sessions_exist'), (past_count, 'session_history_exists')) if count]
    return dict(item=activity_details(item), record_count=record_count,
                active_session_count=active_count, past_session_count=past_count,
                blocked_by=blocked_by, can_delete=not blocked_by)


def delete_serializer(resource):
    return URLSafeTimedSerializer(current_app.secret_key, salt=f'external-{resource}-delete-v1')


def delete_confirmation(resource):
    confirmation = body(('confirmation',)).get('confirmation')
    if not isinstance(confirmation, str) or not 1 <= len(confirmation) <= 512:
        raise InvalidInput('delete_confirmation_required')
    try:
        return delete_serializer(resource).loads(confirmation, max_age=DELETE_CONFIRMATION_SECONDS)
    except BadData:
        return None


@external_bp.get('/activities')
@database_errors
@external_transaction(write=False)
def search():
    query = normalize(request.args.get('q', ''))
    if len(query) > 160:
        raise InvalidInput('query_too_long')
    include_inactive = request.args.get('include_inactive', '0')
    if include_inactive not in ('0', '1'):
        raise InvalidInput('invalid_include_inactive')
    activities = Activity.query.order_by(Activity.id)
    if include_inactive == '0':
        activities = activities.filter_by(is_active=True)
    allowed_ids = visible_activity_ids()
    items = [item for item in activities if item.id in allowed_ids and any(query in normalize(v) for v in (item.name, item.reading))]
    if include_inactive == '1':
        return jsonify(items=[dict(activity_summary(item), is_active=item.is_active) for item in items])
    return jsonify(items=[activity_summary(item) for item in items])


@external_bp.get('/activity-groups')
@database_errors
@external_transaction(write=False)
def activity_groups():
    excluded = excluded_group_ids()
    return jsonify(items=[dict(id=group.id, name=group.name)
                          for group in ActivityGroup.query.order_by(ActivityGroup.position, ActivityGroup.id)
                          if str(group.id) not in excluded])


@external_bp.get('/activities/<int:activity_id>')
@database_errors
@external_transaction(write=False)
def get_external_activity(activity_id):
    item = load_activity(activity_id)
    if item is None:
        return jsonify(error='activity_not_found'), 404
    return jsonify(item=activity_details(item))


@external_bp.post('/activities')
@database_errors
def create_external_activity():
    data = body(ACTIVITY_FIELDS)
    if not {'name', 'group_id', 'unit'} <= data.keys():
        raise InvalidInput('activity_fields_required')
    with external_transaction(write=True):
        request_key, digest = key(), fingerprint(data)
        previous = db.session.get(ExternalActivityRequest, request_key)
        if previous:
            if previous.fingerprint != digest:
                return jsonify(error='idempotency_conflict'), 409
            item = load_activity(previous.activity_id)
            if (not item or item.created_at != previous.activity_created_at
                    or str(data['group_id']) in excluded_group_ids()):
                return jsonify(error='created_activity_deleted'), 409
            return jsonify(item=activity_details(item))

        fields = activity_fields(data)
        item = new_activity_item(fields, fields['unit'])
        db.session.add(item)
        db.session.flush()
        if not visible(item):
            raise InvalidInput('activity_unavailable')
        db.session.add(ExternalActivityRequest(key=request_key, fingerprint=digest,
                                                activity_id=item.id, activity_created_at=item.created_at))
        result = activity_details(item)
        db.session.commit()
        return jsonify(item=result), 201


@external_bp.patch('/activities/<int:activity_id>')
@database_errors
def edit_external_activity(activity_id):
    data = body((*ACTIVITY_FIELDS, 'is_active', 'revision'))
    revision = data.pop('revision', None)
    if not data or not isinstance(revision, str):
        raise InvalidInput('activity_changes_and_revision_required')
    with external_transaction(write=True):
        item = load_activity(activity_id)
        if item is None:
            return jsonify(error='activity_not_found'), 404
        if activity_details(item)['revision'] != revision:
            return jsonify(error='activity_changed'), 409
        if has_active_stopwatch(activity_id):
            return jsonify(error='active_sessions_exist'), 409
        fields = activity_fields(data)
        if 'unit' in fields and fields['unit'] != item.unit and not delete_impact(item)['can_delete']:
            return jsonify(error='unit_change_has_history'), 409
        apply_activity_fields(item, fields)
        db.session.flush()
        # グループ変更後にORMの関連オブジェクトを読み直す。
        if 'group_id' in fields:
            db.session.expire(item, ['group'])
        result = activity_details(item)
        db.session.commit()
        return jsonify(item=result)


@external_bp.get('/activities/<int:activity_id>/delete-preview')
@database_errors
def preview_external_activity_delete(activity_id):
    with external_transaction(write=False):
        item = load_activity(activity_id)
        if item is None:
            return jsonify(error='activity_not_found'), 404
        impact = delete_impact(item)
        if impact['can_delete']:
            impact['confirmation'] = delete_serializer('activity').dumps(fingerprint(impact))
            impact['confirmation_valid_seconds'] = DELETE_CONFIRMATION_SECONDS
        else:
            impact['alternative'] = 'set_inactive' if not impact['active_session_count'] else 'finish_in_chronoloft_first'
        return jsonify(impact)


@external_bp.delete('/activities/<int:activity_id>')
@database_errors
def delete_external_activity(activity_id):
    expected = delete_confirmation('activity')
    if expected is None:
        return jsonify(error='delete_confirmation_invalid'), 409
    with external_transaction(write=True):
        item = load_activity(activity_id)
        if item is None:
            return jsonify(error='activity_not_found'), 404
        impact = delete_impact(item)
        if not impact['can_delete'] or fingerprint(impact) != expected:
            return jsonify(error='delete_preview_changed', blocked_by=impact['blocked_by']), 409
        db.session.delete(item)
        db.session.commit()
        return jsonify(id=activity_id, deleted=True)


@external_bp.get('/sessions/active')
@database_errors
def active():
    with _lock, external_transaction(write=False):
        items = StopwatchSession.query.filter(StopwatchSession.status.in_(['running', 'confirming'])).all()
        managed_ids = managed_main_device_ids()
        allowed_ids = visible_activity_ids()
        return jsonify(items=[dict(serialize(a), externally_managed=a.slot == 'main' and a.device_id in managed_ids)
                              for a in items if visible_session(a, allowed_ids)],
                       server_now=time.time() * 1000)


@external_bp.post('/sessions')
@database_errors
def start():
    data = body(('activity_id', 'started_at', 'memo'))
    request_key = key()
    digest = fingerprint(data)
    session_id = str(uuid.uuid5(NAMESPACE, request_key))
    with _lock, external_transaction(write=True):
        existing = db.session.get(StopwatchSession, session_id)
        if existing:
            if not visible_session(existing):
                return jsonify(error='session_not_found'), 404
            previous = db.session.get(ExternalSessionRequest, request_key)
            if not previous or previous.fingerprint != digest:
                return jsonify(error='idempotency_conflict'), 409
            return jsonify(item=serialize(existing), server_now=time.time() * 1000)
        item = activity(data)
        if item.unit != ActivityUnitType.MINUTES:
            raise InvalidInput('minutes_activity_required')
        text = memo(data)
        started = timestamp(data['started_at']).timestamp() * 1000 if 'started_at' in data else None
        # 画面で計測中の項目を外部操作へ暗黙に移さない。
        if StopwatchSession.query.filter_by(activity_id=item.id).filter(StopwatchSession.status.in_(['running', 'confirming'])).first():
            return jsonify(error='activity_already_running'), 409
        if StopwatchSession.query.filter(StopwatchSession.device_id.in_(managed_main_device_ids()),
                StopwatchSession.slot == 'main', StopwatchSession.status.in_(['running', 'confirming'])).first():
            return jsonify(error='desktop_stopwatch_already_running'), 409
        if started is None:
            started = default_start_time(activity_ids=visible_activity_ids())
        values, is_local = managed_start_values(session_id, item.id, started, text)
        # 入力ハッシュも共通処理のコミットで同時に保存する。
        db.session.add(ExternalSessionRequest(key=request_key, fingerprint=digest))
        return start_session(values, is_local=is_local, snapshot_response=True)


@external_bp.post('/sessions/<session_id>/finish')
@database_errors
def finish(session_id):
    data = body(('revision', 'ended_at'))
    if type(data.get('revision')) is not int:
        raise InvalidInput('revision_required')
    ended = timestamp(data['ended_at']) if 'ended_at' in data else None
    with _lock, external_transaction(write=True):
        item = db.session.get(StopwatchSession, session_id)
        if not visible_session(item):
            return jsonify(error='session_not_found'), 404
        if not managed_main_session(item):
            return jsonify(error='external_session_required'), 403
        end_ms = ended.timestamp() * 1000 if ended is not None else None
        if ended is not None:
            if end_ms < item.started_at:
                raise InvalidInput('end_before_start')
        elif item.started_at > time.time() * 1000:
            raise InvalidInput('end_before_start')
        # 指定された停止時刻以後の記録を、同じ分にあっても結合判定に含めない。
        return operate_session(session_id, 'complete', dict(revision=data['revision']), measured_end_ms=end_ms, snapshot_response=True)


def record_value(value):
    try:
        valid = not isinstance(value, bool) and isinstance(value, (float, int)) and math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid:
        raise InvalidInput('invalid_value')
    return value


def record_start(end, value):
    try:
        return end - dt.timedelta(minutes=value)
    except OverflowError:
        raise InvalidInput('invalid_value') from None


def repeat_record(previous, digest, original_activity_id):
    if previous.fingerprint != digest:
        return jsonify(error='idempotency_conflict'), 409
    if (previous.record_id == 0 or load_activity(original_activity_id) is None
            or load_record(previous.record_id) is None):
        return jsonify(error='created_record_deleted'), 410
    return jsonify(id=previous.record_id)


@external_bp.post('/records')
@database_errors
def create_record():
    data = body(('activity_id', 'value', 'created_at', 'memo'))
    request_key = key()
    digest = fingerprint(data)
    with _lock, external_transaction(write=True):
        previous = db.session.get(ExternalRecordRequest, request_key)
        if previous:
            return repeat_record(previous, digest, data.get('activity_id'))
        item = activity(data)
        value = record_value(data.get('value'))
        text = memo(data)
        created = timestamp(data['created_at']) if 'created_at' in data else None
        if item.unit == ActivityUnitType.MINUTES:
            record_start(created or dt.datetime.now(dt.timezone.utc), value)
        record = Record(activity_id=item.id, value=value, memo=text)
        if created is not None:
            record.created_at = created.replace(tzinfo=None)
        db.session.add(record)
        db.session.flush()
        db.session.add(ExternalRecordRequest(key=request_key, fingerprint=digest, record_id=record.id))
        db.session.commit()
        return jsonify(id=record.id), 201


def load_record(record_id):
    item = db.session.get(Record, record_id) if valid_db_id(record_id) else None
    return item if item and item.activity_id in visible_activity_ids() else None


def record_details(record, generation):
    activity = record.activity
    unit = activity.unit if activity else None
    end = record.created_at.replace(tzinfo=dt.timezone.utc)
    value = record.value
    start = None
    if unit == ActivityUnitType.MINUTES and value is not None and math.isfinite(value) and value >= 0:
        try:
            start = record_start(end, value).isoformat()
        except InvalidInput:
            # 旧版に例外的な値が保存されていても、候補取得や削除はできるようにする。
            pass
    result = dict(id=record.id, activity_id=record.activity_id,
                  activity_name=activity.name if activity else None,
                  group_name=activity.group.name if activity and activity.group else None,
                  unit=unit.value if unit else None,
                  value=value if value is None or math.isfinite(value) else None,
                  created_at=end.isoformat(), started_at=start, memo=record.memo)
    return dict(result, revision=fingerprint(dict(result, generation=generation)))


def current_record_details(record):
    generation = db.session.query(ExternalRecordRevision.revision).filter_by(record_id=record.id).scalar()
    return record_details(record, generation)


def query_number(field, default=None, *, minimum=1, maximum=9223372036854775807):
    raw = request.args.get(field)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise InvalidInput(f'invalid_{field}') from None
    if not minimum <= value <= maximum:
        raise InvalidInput(f'invalid_{field}')
    return value


@external_bp.get('/records')
@database_errors
@external_transaction(write=False)
def list_external_records():
    activity_id = query_number('activity_id')
    limit = query_number('limit', 25, maximum=100)
    offset = query_number('offset', 0, minimum=0)
    query = db.session.query(Record, ExternalRecordRevision.revision).outerjoin(
        ExternalRecordRevision, ExternalRecordRevision.record_id == Record.id
    ).options(joinedload(Record.activity).joinedload(Activity.group))
    query = query.filter(Record.activity_id.in_(visible_activity_ids()))
    if activity_id is not None:
        query = query.filter(Record.activity_id == activity_id)
    lower = utc_timestamp(request.args['from']) if 'from' in request.args else None
    upper = utc_timestamp(request.args['to']) if 'to' in request.args else None
    if lower is not None and upper is not None and lower >= upper:
        raise InvalidInput('invalid_record_date_range')
    if lower is not None:
        query = query.filter(Record.created_at >= lower.replace(tzinfo=None))
    if upper is not None:
        query = query.filter(Record.created_at < upper.replace(tzinfo=None))
    rows = query.order_by(Record.created_at.desc(), Record.id.desc()).offset(offset).limit(limit + 1).all()
    return jsonify(items=[record_details(record, generation) for record, generation in rows[:limit]],
                   next_offset=offset + limit if len(rows) > limit else None)


@external_bp.get('/records/<int:record_id>')
@database_errors
def get_external_record(record_id):
    with external_transaction(write=False):
        record = load_record(record_id)
        if record is None:
            return jsonify(error='record_not_found'), 404
        return jsonify(item=current_record_details(record))


def record_edits(record, data):
    fields = {}
    unit = record.activity.unit if record.activity else None
    if 'activity_id' in data:
        target_id = data['activity_id']
        target = load_activity(target_id)
        if target is None or unit is None or target.unit != unit:
            raise InvalidInput('compatible_activity_required')
        fields['activity_id'] = target.id
    if 'memo' in data:
        text = memo(data)
        try:
            text.encode()
        except UnicodeError:
            raise InvalidInput('invalid_memo') from None
        fields['memo'] = re.sub(r'[\r\n\u2028\u2029]+', ' ', text)
    if 'value' in data:
        fields['value'] = record_value(data['value'])
    if 'created_at' in data:
        fields['created_at'] = utc_timestamp(data['created_at']).replace(tzinfo=None)
    end = fields.get('created_at', record.created_at)
    if 'started_at' in data:
        if unit != ActivityUnitType.MINUTES or 'value' in data:
            raise InvalidInput('invalid_record_start')
        start = utc_timestamp(data['started_at']).replace(tzinfo=None)
        if start > end:
            raise InvalidInput('end_before_start')
        fields['value'] = (end - start).total_seconds() / 60
    if unit == ActivityUnitType.MINUTES and ('value' in fields or 'created_at' in fields):
        duration = record_value(fields.get('value', record.value))
        record_start(end, duration)
    return fields


@external_bp.patch('/records/<int:record_id>')
@database_errors
def edit_external_record(record_id):
    data = body(('activity_id', 'value', 'created_at', 'started_at', 'memo', 'revision'))
    revision = data.pop('revision', None)
    if not data or not isinstance(revision, str):
        raise InvalidInput('record_changes_and_revision_required')
    with external_transaction(write=True):
        record = load_record(record_id)
        if record is None:
            return jsonify(error='record_not_found'), 404
        if current_record_details(record)['revision'] != revision:
            return jsonify(error='record_changed'), 409
        fields = record_edits(record, data)
        apply_record_fields(record, fields)
        db.session.flush()
        if 'activity_id' in fields:
            db.session.expire(record, ['activity'])
        result = current_record_details(record)
        db.session.commit()
        return jsonify(item=result)


def record_delete_impact(record):
    references = StopwatchSession.query.filter_by(record_id=record.id).filter(
        StopwatchSession.activity_id.in_(visible_activity_ids())).count()
    return dict(item=current_record_details(record), linked_session_count=references, removes_from_totals=True)


@external_bp.get('/records/<int:record_id>/delete-preview')
@database_errors
def preview_external_record_delete(record_id):
    with external_transaction(write=False):
        record = load_record(record_id)
        if record is None:
            return jsonify(error='record_not_found'), 404
        impact = record_delete_impact(record)
        return jsonify(**impact, confirmation=delete_serializer('record').dumps(fingerprint(impact)),
                       confirmation_valid_seconds=DELETE_CONFIRMATION_SECONDS)


@external_bp.delete('/records/<int:record_id>')
@database_errors
def delete_external_record(record_id):
    expected = delete_confirmation('record')
    if expected is None:
        return jsonify(error='delete_confirmation_invalid'), 409
    with external_transaction(write=True):
        record = load_record(record_id)
        if record is None:
            return jsonify(error='record_not_found'), 404
        if fingerprint(record_delete_impact(record)) != expected:
            return jsonify(error='delete_preview_changed'), 409
        db.session.delete(record)
        db.session.commit()
        return jsonify(id=record_id, deleted=True)
