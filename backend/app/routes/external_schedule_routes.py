"""外部計測の予約と確認候補をローカル認証の対象にする。"""
import datetime as dt
import uuid
from itertools import islice

from flask import jsonify, request

from .. import db
from ..external_scheduler import now_ms, set_schedule_result
from ..models import Activity, ActivityUnitType, ExternalCheckin, ExternalSchedule, StopwatchSession
from .external_routes import (InvalidInput, activity, body, external_bp, external_transaction,
                              fingerprint, key, memo, query_number, utc_timestamp, visible_activity_ids, visible_session)
from .stopwatch_routes import database_errors, managed_main_device_ids, managed_main_session, milliseconds, valid_id

SCHEDULE_NAMESPACE = uuid.UUID('25632751-886f-4086-ad02-4ebc628a09a7')


def as_utc(value):
    return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc).isoformat() if value is not None else None


def visible_schedule(item, allowed_ids=None):
    if allowed_ids is None:
        allowed_ids = visible_activity_ids()
    if item is None or item.activity_id not in allowed_ids:
        return False
    session = db.session.get(StopwatchSession, item.session_id)
    return session is None or visible_session(session, allowed_ids)


def schedule_info(item):
    session = db.session.get(StopwatchSession, item.session_id) if item.kind == 'finish' and item.status == 'done' else None
    return dict(id=item.id, kind=item.kind, due_at=as_utc(item.due_at), session_id=item.session_id,
                activity_id=item.activity_id, status=item.status, reason=item.reason,
                processed_at=as_utc(item.processed_at), record_id=session.record_id if session else None)


@external_bp.post('/schedules')
@database_errors
def add_schedule():
    data = body(('kind', 'due_at', 'activity_id', 'session_id', 'memo'))
    kind = data.get('kind')
    if kind not in ('start', 'finish'):
        raise InvalidInput('invalid_schedule_kind')
    if (kind == 'start' and 'session_id' in data) or (kind == 'finish' and ('activity_id' in data or 'memo' in data)):
        raise InvalidInput('invalid_schedule_fields')
    text = memo(data) if kind == 'start' else ''
    try:
        text.encode()
    except UnicodeError:
        raise InvalidInput('invalid_memo') from None
    due = utc_timestamp(data.get('due_at')).timestamp() * 1000
    request_key = key()
    schedule_id = str(uuid.uuid5(SCHEDULE_NAMESPACE, request_key))
    digest = fingerprint(data)
    with external_transaction(write=True):
        previous = db.session.get(ExternalSchedule, schedule_id)
        if previous:
            if not visible_schedule(previous):
                return jsonify(error='schedule_not_found'), 404
            if previous.fingerprint != digest:
                return jsonify(error='idempotency_conflict'), 409
            return jsonify(item=schedule_info(previous))
        if not milliseconds(due, allow_future=True) or due <= now_ms():
            raise InvalidInput('future_schedule_required')
        if kind == 'start':
            target = activity(data)
            if target.unit != ActivityUnitType.MINUTES:
                raise InvalidInput('minutes_activity_required')
            session_id = str(uuid.uuid5(SCHEDULE_NAMESPACE, 'session:' + request_key))
            target_id, target_created = target.id, target.created_at
        else:
            session_id = data.get('session_id')
            if not valid_id(session_id):
                raise InvalidInput('session_id_required')
            session = db.session.get(StopwatchSession, session_id)
            if session:
                if not visible_session(session):
                    return jsonify(error='session_not_found'), 404
                if not managed_main_session(session):
                    return jsonify(error='external_session_required'), 403
                if session.status != 'running' or due < session.started_at:
                    return jsonify(error='session_not_schedulable'), 409
                target_id, target_created = session.activity_id, None
            else:
                planned = ExternalSchedule.query.filter_by(session_id=session_id, kind='start', status='pending').first()
                if not visible_schedule(planned):
                    return jsonify(error='session_not_found'), 404
                if due <= planned.due_at:
                    raise InvalidInput('end_before_start')
                target_id, target_created = planned.activity_id, planned.activity_created_at
        schedule = ExternalSchedule(id=schedule_id, fingerprint=digest, kind=kind, due_at=due,
                                    session_id=session_id, activity_id=target_id,
                                    activity_created_at=target_created, memo=text)
        db.session.add(schedule)
        db.session.flush()
        result = schedule_info(schedule)
        db.session.commit()
        return jsonify(item=result), 201


@external_bp.get('/schedules')
@database_errors
@external_transaction(write=False)
def list_schedules():
    status = request.args.get('status', 'pending')
    if status not in ('all', 'pending', 'done', 'skipped', 'cancelled'):
        raise InvalidInput('invalid_schedule_status')
    limit = query_number('limit', 25, maximum=100)
    allowed_ids = visible_activity_ids()
    schedules = ExternalSchedule.query.filter(ExternalSchedule.activity_id.in_(allowed_ids))
    if status != 'all':
        schedules = schedules.filter_by(status=status)
    order = ExternalSchedule.due_at if status == 'pending' else ExternalSchedule.due_at.desc()
    items = (schedule_info(item) for item in schedules.order_by(order, ExternalSchedule.id)
             if visible_schedule(item, allowed_ids))
    return jsonify(items=list(islice(items, limit)))


@external_bp.post('/schedules/<schedule_id>/cancel')
@database_errors
def cancel_schedule(schedule_id):
    if not valid_id(schedule_id):
        raise InvalidInput('schedule_id_required')
    with external_transaction(write=True):
        schedule = db.session.get(ExternalSchedule, schedule_id)
        if not visible_schedule(schedule):
            return jsonify(error='schedule_not_found'), 404
        if schedule.status not in ('pending', 'cancelled'):
            return jsonify(error='schedule_already_processed'), 409
        if schedule.status == 'cancelled':
            return jsonify(item=schedule_info(schedule))
        set_schedule_result(schedule, 'cancelled', now_ms())
        result = schedule_info(schedule)
        db.session.commit()
        return jsonify(item=result)


def pending_checkins():
    return db.session.query(ExternalCheckin, StopwatchSession, Activity).join(
        StopwatchSession, StopwatchSession.id == ExternalCheckin.session_id
    ).join(Activity, Activity.id == StopwatchSession.activity_id).filter(
        StopwatchSession.device_id.in_(managed_main_device_ids()), StopwatchSession.slot == 'main',
        StopwatchSession.status == 'running',
        Activity.id.in_(visible_activity_ids()),
        ExternalCheckin.claimed_at.is_(None))


def checkin_info(checkin, session, activity):
    return dict(session_id=session.id, activity_id=activity.id, activity_name=activity.name,
                started_at=as_utc(session.started_at), detected_at=as_utc(checkin.detected_at),
                typical_minutes=checkin.typical_minutes, threshold_minutes=checkin.threshold_minutes,
                sample_count=checkin.sample_count)


@external_bp.get('/checkins')
@database_errors
@external_transaction(write=False)
def list_checkins():
    return jsonify(items=[checkin_info(*row) for row in pending_checkins().order_by(ExternalCheckin.detected_at)
                          if visible_session(row[1])])


@external_bp.post('/checkins/<session_id>/claim')
@database_errors
def claim_checkin(session_id):
    if not valid_id(session_id):
        raise InvalidInput('session_id_required')
    with external_transaction(write=True):
        row = pending_checkins().filter(ExternalCheckin.session_id == session_id).first()
        if not row or not visible_session(row[1]):
            return jsonify(error='checkin_unavailable'), 409
        checkin = row[0]
        checkin.claimed_at = now_ms()
        result = checkin_info(*row)
        db.session.commit()
        return jsonify(item=result)
