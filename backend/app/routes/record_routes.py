import math
import uuid

from flask import Blueprint, request, jsonify, current_app
from sqlalchemy import event
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from ..models import Activity, ActivityUnitType, ExternalRecordRequest, ExternalRecordRevision, Record, StopwatchSession
from .. import db
from ..transactions import sqlite_transaction

record_bp = Blueprint('record', __name__)


def apply_record_fields(record, data):
    for field in ('activity_id', 'value', 'created_at', 'memo'):
        if field in data:
            setattr(record, field, data[field])


def valid_duration(activity, value):
    if activity.unit != ActivityUnitType.MINUTES:
        return True
    try:
        duration = float(value)
        return math.isfinite(duration) and duration > 0
    except (ValueError, TypeError, OverflowError):
        return False


def find_activity(activity_id):
    if type(activity_id) is int and 0 < activity_id <= 9223372036854775807:
        return db.session.get(Activity, activity_id)
    return None


@event.listens_for(Record, 'after_insert')
@event.listens_for(Record, 'after_update')
def track_record_revision(mapper, connection, record):
    table = ExternalRecordRevision.__table__
    revision = uuid.uuid4().hex
    connection.execute(insert(table).values(record_id=record.id, revision=revision).on_conflict_do_update(
        index_elements=[table.c.record_id], set_={'revision': revision}))


@event.listens_for(Record, 'after_delete')
def unlink_deleted_record(mapper, connection, record):
    # IDが再利用されても、完了計測や再送が別の記録を指さないようにする。
    revisions = ExternalRecordRevision.__table__
    connection.execute(revisions.delete().where(revisions.c.record_id == record.id))
    requests = ExternalRecordRequest.__table__
    connection.execute(requests.update().where(requests.c.record_id == record.id).values(record_id=0))
    sessions = StopwatchSession.__table__
    connection.execute(sessions.update().where(sessions.c.record_id == record.id).values(record_id=None))


# GET /api/records: レコード一覧の取得
@record_bp.route('/api/records', methods=['GET'])
def get_records():
    try:
        records = Record.query.all()
        result = []
        for rec in records:
            tag_list = []
            if rec.activity and rec.activity.tags:
                tag_list = [{
                    "id": t.id,
                    "name": t.name,
                    "color": t.color
                } for t in rec.activity.tags]
            result.append({
                'id': rec.id,
                'activity_id': rec.activity_id,
                'value': rec.value,
                'created_at': rec.created_at.isoformat(),
                'unit': rec.activity.unit.value if rec.activity and rec.activity.unit else None,
                'activity_name': rec.activity.name if rec.activity else None,
                'activity_group': rec.activity.group.name if rec.activity and rec.activity.group else None,
                'activity_group_id': rec.activity.group_id if rec.activity else None,
                'tags': tag_list,
                'memo': rec.memo
            })
        return jsonify(result), 200
    except SQLAlchemyError as e:
        current_app.logger.error("Error in get_records: %s", e, exc_info=True)
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@record_bp.route('/api/records', methods=['POST'])
def create_record():
    data = request.get_json()
    # 必要なフィールドが存在するか確認
    if not data or 'activity_id' not in data or 'value' not in data:
        return jsonify({'error': 'activity_id と value は必須です'}), 400

    try:
        with sqlite_transaction(write=True):
            activity = find_activity(data['activity_id'])
            if activity is None:
                return jsonify({'error': 'Activity not found'}), 404
            if not valid_duration(activity, data['value']):
                return jsonify(error='記録時間は0分より長くしてください。'), 400
            record_kwargs = {
                'activity_id': data['activity_id'],
                'value': data['value'],
                'memo': data.get('memo')
            }
            if 'created_at' in data:
                import datetime
                record_kwargs['created_at'] = datetime.datetime.fromisoformat(data['created_at'])

            new_record = Record(**record_kwargs)
            db.session.add(new_record)
            db.session.commit()
            return jsonify({'message': 'Record created', 'id': new_record.id}), 201
    except SQLAlchemyError as e:
        current_app.logger.error("Error in get_records: %s", e, exc_info=True)
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@record_bp.route('/api/records/<int:record_id>', methods=['PUT'])
def update_record(record_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No input data provided'}), 400

    try:
        with sqlite_transaction(write=True):
            record = db.session.get(Record, record_id)
            if record is None:
                return jsonify({'error': 'Record not found'}), 404
            target = find_activity(data['activity_id']) if 'activity_id' in data else record.activity
            if 'activity_id' in data and target is None:
                return jsonify({'error': 'Activity not found'}), 404
            if 'value' in data or data.get('activity_id', record.activity_id) != record.activity_id:
                if target and not valid_duration(target, data.get('value', record.value)):
                    return jsonify(error='記録時間は0分より長くしてください。'), 400
            if 'created_at' in data:
                import datetime
                # ここでは ISO 8601 形式で送信されることを前提とする
                data['created_at'] = datetime.datetime.fromisoformat(data['created_at'])
            apply_record_fields(record, data)
            db.session.commit()
            return jsonify({'message': 'Record updated'}), 200
    except SQLAlchemyError as e:
        current_app.logger.error("Error in get_records: %s", e, exc_info=True)
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@record_bp.route('/api/records/<int:record_id>', methods=['DELETE'])
def delete_record(record_id):
    try:
        with sqlite_transaction(write=True):
            record = db.session.get(Record, record_id)
            if record is None:
                return jsonify({'error': 'Record not found'}), 404
            db.session.delete(record)
            db.session.commit()
            return jsonify({'message': 'Record deleted'}), 200
    except SQLAlchemyError as e:
        current_app.logger.error("Error in get_records: %s", e, exc_info=True)
        db.session.rollback()
        return jsonify({'error': str(e)}), 500
