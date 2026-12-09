from flask import Blueprint, request, jsonify, current_app
from ..models import StopwatchSession, Activity, ActivityUnitType, Record, Tag
from .. import db
from ..transactions import sqlite_transaction
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import SQLAlchemyError 
from sqlalchemy import func, desc, inspect
import re

activity_bp = Blueprint('activity', __name__)


def initialize_activity_reading(app):
    # 開発起動でも既存データを保持したまま、任意のよみがな列を追加する。
    with app.app_context(), db.engine.begin() as connection:
        inspector = inspect(connection)
        if inspector.has_table('activity') and 'reading' not in {c['name'] for c in inspector.get_columns('activity')}:
            connection.exec_driver_sql("ALTER TABLE activity ADD COLUMN reading VARCHAR(160) NOT NULL DEFAULT ''")


def valid_reading(value):
    return isinstance(value, str) and len(value) <= 160 and re.fullmatch(r'[ぁ-ゖゝゞー]*', value) is not None


def has_active_stopwatch(activity_id):
    return StopwatchSession.query.filter_by(activity_id=activity_id).filter(
        StopwatchSession.status.in_(('running', 'confirming'))).first() is not None


def new_activity_item(data, unit):
    return Activity(name=data['name'], reading=data.get('reading', ''), group_id=data['group_id'],
                    unit=unit, asset_key=data.get('asset_key'), is_active=True)


def apply_activity_fields(activity, data):
    # 単位などは呼び出し側で検証・変換してから渡す。
    for field in ('name', 'reading', 'group_id', 'asset_key', 'unit', 'is_active'):
        if field in data:
            setattr(activity, field, data[field])


@activity_bp.route('/api/activities', methods=['GET'])
def get_activities():
    try:
        # Activity と Record を外部結合して、各 Activity に対して最新の Record.created_at を取得
        query = db.session.query(
            Activity,
            func.max(Record.created_at).label('last_record')
        ).outerjoin(Record).group_by(Activity.id).order_by(desc('last_record'))
        
        activities_with_last = query.all()

        result = []
        for activity, last_record in activities_with_last:
            tag_list = []
            for t in activity.tags:
                tag_list.append({
                    'id': t.id,
                    'name': t.name,
                    'color': t.color
                })
            result.append({
                'id': activity.id,
                'name': activity.name,
                'reading': activity.reading,
                'tags': tag_list,  # ここで付与
                'is_active': activity.is_active,
                'group_id': activity.group_id,
                'group_name': activity.group.name if activity.group else None,
                'unit': activity.unit.value if activity.unit else None,
                'asset_key': activity.asset_key,
                'created_at': activity.created_at.isoformat(),
                'last_record': last_record.isoformat() if last_record else None,
            })
        return jsonify(result), 200
    except SQLAlchemyError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@activity_bp.route('/api/activities', methods=['POST'])
def add_activity():
    data = request.get_json()
    if not data or 'name' not in data or 'group_id' not in data:
        return jsonify({'error': '必要な情報が不足しています'}), 400

    if not valid_reading(data.get('reading', '')):
        return jsonify(error='よみがなは160文字以内のひらがなで入力してください。'), 400

    unit = data.get('unit')
    if unit:
        try:
            unit = ActivityUnitType(unit)
        except ValueError:
            return jsonify({'error': 'unit の値が不正です'}), 400
    else:
        unit = None

    new_activity = new_activity_item(data, unit)
    try:
        db.session.add(new_activity)
        db.session.commit()
        return jsonify({'message': 'Activity created', 'id': new_activity.id}), 201
    except SQLAlchemyError as e:
        current_app.logger.error("Error in add_activity: %s", e, exc_info=True)
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@activity_bp.route('/api/activities/<int:activity_id>', methods=['PUT'])
def update_activity(activity_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No input data provided'}), 400
    if 'reading' in data and not valid_reading(data['reading']):
        return jsonify(error='よみがなは160文字以内のひらがなで入力してください。'), 400
    try:
        with sqlite_transaction(write=True):
            activity = db.session.get(Activity, activity_id)
            if activity is None:
                return jsonify({'error': 'Activity not found'}), 404
            if has_active_stopwatch(activity_id):
                return jsonify(error='計測中のアクティビティは変更・削除できません。'), 409
            if 'unit' in data and data['unit'] is not None:
                try:
                    data['unit'] = ActivityUnitType(data['unit'])
                except ValueError:
                    return jsonify({'error': 'unit の値が不正です'}), 400
            apply_activity_fields(activity, data)
            db.session.commit()
            return jsonify({'message': 'Activity updated'})
    except SQLAlchemyError as e:
        current_app.logger.error("Error in update_activity: %s", e, exc_info=True)
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@activity_bp.route('/api/activities/<int:activity_id>', methods=['DELETE'])
def delete_activity(activity_id):
    try:
        with sqlite_transaction(write=True):
            activity = db.session.get(Activity, activity_id)
            if activity is None:
                return jsonify({'error': 'Activity not found'}), 404
            if has_active_stopwatch(activity_id):
                return jsonify(error='計測中のアクティビティは変更・削除できません。'), 409
            db.session.delete(activity)
            db.session.commit()
            return jsonify({'message': 'Activity deleted'}), 200
    except IntegrityError as e:
        current_app.logger.error("Error in add_activity: %s", e, exc_info=True)
        db.session.rollback()
        # 外部キー制約により削除できない場合のエラーメッセージを返す
        return jsonify({'error': 'Cannot delete activity: associated records exist.'}), 400

# タグの管理
@activity_bp.route('/api/activities/<int:activity_id>/tags', methods=['PUT'])
def set_activity_tags(activity_id):
    """ リクエストボディ: {'tag_ids': [1, 3, 5]} など """
    data = request.get_json()
    if not data or 'tag_ids' not in data:
        return jsonify({'error': 'tag_ids is required'}), 400

    try:
        with sqlite_transaction(write=True):
            activity = db.session.get(Activity, activity_id)
            if not activity:
                return jsonify({'error': 'Activity not found'}), 404
            if has_active_stopwatch(activity_id):
                return jsonify(error='計測中のアクティビティは変更・削除できません。'), 409
            # 受け取ったタグIDで関連付けを上書きする。
            activity.tags = Tag.query.filter(Tag.id.in_(data['tag_ids'])).all()
            db.session.commit()
            return jsonify({'message': 'Tags updated successfully'}), 200
    except SQLAlchemyError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500    
