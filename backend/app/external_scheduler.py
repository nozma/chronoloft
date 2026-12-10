"""外部計測の予約を処理し、長時間の計測を確認候補として保存する。"""
import datetime as dt
import math
from statistics import median
from threading import Thread
import time

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

from . import db
from .models import Activity, ActivityUnitType, ExternalCheckin, ExternalSchedule, Record, StopwatchSession
from .routes.stopwatch_routes import (_lock, managed_main_device_ids, managed_main_session,
                                      managed_start_values, operate_session, start_session, sync_discord)

CHECK_INTERVAL_SECONDS = 1
HISTORY_LIMIT = 10
MIN_HISTORY = 3


def initialize_scheduler_tables(connection):
    ExternalSchedule.__table__.create(connection, checkfirst=True)
    ExternalCheckin.__table__.create(connection, checkfirst=True)


def now_ms():
    return time.time() * 1000


def set_schedule_result(schedule, status, now, reason=None):
    schedule.status = status
    schedule.processed_at = now
    schedule.reason = reason


def execute_schedule(schedule, now):
    def done():
        # 予約と計測の変更を同じトランザクションで保存する。
        set_schedule_result(schedule, 'done', now)

    if schedule.kind == 'start':
        activity = db.session.get(Activity, schedule.activity_id)
        if (not activity or not activity.is_active or activity.unit != ActivityUnitType.MINUTES
                or activity.created_at != schedule.activity_created_at):
            return 'activity_unavailable'
        if db.session.get(StopwatchSession, schedule.session_id):
            return 'session_id_used'
        conflict = StopwatchSession.query.filter(
            StopwatchSession.status.in_(('running', 'confirming')),
            (StopwatchSession.activity_id == schedule.activity_id)
            | ((StopwatchSession.device_id.in_(managed_main_device_ids())) & (StopwatchSession.slot == 'main'))).first()
        if conflict:
            return 'active_session_conflict'
        values, is_local = managed_start_values(schedule.session_id, activity.id, schedule.due_at, schedule.memo)
        start_session(values, is_local=is_local, before_commit=done, sync_after=False)
    else:
        item = db.session.get(StopwatchSession, schedule.session_id)
        if not item or not managed_main_session(item):
            return 'session_unavailable'
        if item.status in ('completed', 'cancelled'):
            return 'session_already_ended'
        if item.status != 'running':
            return 'session_not_running'
        if item.started_at > schedule.due_at:
            return 'end_before_start'
        operate_session(item.id, 'complete', dict(revision=item.revision),
                        measured_end_ms=schedule.due_at, before_commit=done)

    return None if schedule.status == 'done' else 'stopwatch_rejected'


def process_due_schedules(now):
    ids = [row.id for row in db.session.query(ExternalSchedule.id).filter(
        ExternalSchedule.status == 'pending', ExternalSchedule.due_at <= now
    ).order_by(ExternalSchedule.due_at, ExternalSchedule.kind, ExternalSchedule.id).limit(100)]
    db.session.rollback()
    started = []
    for schedule_id in ids:
        try:
            db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            schedule = db.session.get(ExternalSchedule, schedule_id)
            if not schedule or schedule.status != 'pending':
                continue
            reason = execute_schedule(schedule, now)
            if reason:
                if reason == 'stopwatch_rejected':
                    # 共通処理のロールバック後は、書き込み権限を取り直して状態を再確認する。
                    db.session.rollback()
                    db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
                    schedule = db.session.get(ExternalSchedule, schedule_id)
                if schedule.status == 'pending':
                    set_schedule_result(schedule, 'skipped', now, reason)
                    db.session.commit()
            elif schedule.kind == 'start':
                started.append(schedule.session_id)
        finally:
            db.session.rollback()
    for session_id in started:
        item = db.session.get(StopwatchSession, session_id)
        # 復帰時に開始・終了がともに過ぎている計測を、一瞬だけDiscordに表示しない。
        pending_end = ExternalSchedule.query.filter_by(session_id=session_id, kind='finish', status='pending').filter(
            ExternalSchedule.due_at <= now).first()
        if item and item.status == 'running' and not pending_end:
            sync_discord(item)
    db.session.rollback()


def detect_long_sessions(now):
    items = StopwatchSession.query.join(Activity, Activity.id == StopwatchSession.activity_id).outerjoin(
        ExternalCheckin, ExternalCheckin.session_id == StopwatchSession.id
    ).filter(StopwatchSession.device_id.in_(managed_main_device_ids()), StopwatchSession.slot == 'main',
             StopwatchSession.status == 'running',
             StopwatchSession.started_at < now, Activity.unit == ActivityUnitType.MINUTES,
             ExternalCheckin.session_id.is_(None)).all()
    for item in items:
        started = dt.datetime.fromtimestamp(item.started_at / 1000, dt.timezone.utc).replace(tzinfo=None)
        values = [value for value, in db.session.query(Record.value).filter(
            Record.activity_id == item.activity_id, Record.created_at <= started,
            Record.value > 0, Record.value < math.inf).order_by(Record.created_at.desc(), Record.id.desc()).limit(HISTORY_LIMIT)
                  if math.isfinite(value)]
        if len(values) < MIN_HISTORY:
            continue
        typical = median(values)
        threshold = max(typical * 1.5, typical + 15)
        if (now - item.started_at) / 60000 < threshold:
            continue
        # 複数の確認処理が競合しても、同じ計測について確認は1件だけ残す。
        checkin = insert(ExternalCheckin).values(session_id=item.id, detected_at=now,
                                               typical_minutes=typical, threshold_minutes=threshold,
                                               sample_count=len(values)).on_conflict_do_nothing()
        db.session.execute(checkin)
    db.session.commit()


def run_scheduler_cycle(app, *, now=None):
    with app.app_context(), _lock:
        from .dot_integration import external_token
        if app.extensions.get('dot_directory') is not None and len(external_token(app)) < 32:
            return
        gate = app.extensions.get('desktop_update_gate')
        if gate and gate.pending:
            return
        now = now_ms() if now is None else now
        process_due_schedules(now)
        detect_long_sessions(now)


def start_external_scheduler(app):
    from .dot_integration import external_token
    token = external_token(app)
    if not isinstance(token, str) or len(token) < 32 or app.extensions.get('external_scheduler'):
        return

    def cycle():
        try:
            run_scheduler_cycle(app)
        except SQLAlchemyError:
            app.logger.warning('外部計測の予約処理を完了できませんでした。次の周期で再試行します。')

    def worker():
        while True:
            time.sleep(CHECK_INTERVAL_SECONDS)
            cycle()

    # 起動時点ですでに期限を過ぎた予約を、通常のリクエスト受付前に処理する。
    cycle()
    thread = Thread(target=worker, name='ChronoloftExternalScheduler', daemon=True)
    app.extensions['external_scheduler'] = thread
    thread.start()
