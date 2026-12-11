"""起動PC専用の設定保存と、既存のブラウザー設定の取り込み。"""
from flask import g, jsonify, request
from sqlalchemy.dialects.sqlite import insert

from .. import db
from ..models import LocalSetting, StopwatchDevice
from ..transactions import sqlite_transaction
from .stopwatch_routes import DESKTOP_DEVICE_SETTING, database_errors, _lock


CHOICES = {
    'language': ('ja', 'en'),
    'themeMode': ('system', 'light', 'dark'),
    'layoutMode': ('one-column', 'two-column'),
    'activitySelectionMode': ('buttons', 'autocomplete'),
    'recentDays': ('7', '14', '30', 'all'),
    'recentLimit': ('5', '15', '30', 'all'),
    'recentMinimum': ('1', '5', '15', '30'),
    'recordSaveMode': ('auto', 'confirm'),
}


def install_local_settings(app):
    # 既存DBにも追加できるよう、計測用テーブルと同様に起動時に初期化する。
    with app.app_context(), db.engine.begin() as connection:
        LocalSetting.__table__.create(connection, checkfirst=True)

    @app.route('/api/settings/local', methods=['GET', 'POST', 'PATCH'])
    @database_errors
    def local_settings():
        if not g.chronoloft_local:
            return jsonify(error='起動PCの設定は、そのPCからのみ操作できます。'), 403
        with _lock, sqlite_transaction(write=request.method != 'GET'):
            if request.method != 'GET':
                data = request.get_json(silent=True)
                if not isinstance(data, dict) or not all(valid(key, value) for key, value in data.items()):
                    return jsonify(error='設定の項目または値が不正です。'), 400
                for key, value in data.items():
                    if key in ('groupExclusions', 'activityExclusions'):
                        value = normalize_exclusions(value)
                        previous = db.session.get(LocalSetting, key)
                        if request.method == 'POST' and previous:
                            if not valid(key, previous.value):
                                return jsonify(error='exclusion_settings_unavailable'), 503
                            # 初回取り込みは除外の追加だけを反映し、別画面の除外を解除しない。
                            stored = normalize_exclusions(previous.value)
                            value = {item: stored.get(item, False) or value.get(item, False)
                                     for item in stored.keys() | value.keys()}
                    statement = insert(LocalSetting).values(key=key, value=value)
                    # 初回取り込みでは、他の画面が保存済みの値を上書きしない。
                    statement = (statement.on_conflict_do_nothing(index_elements=['key'])
                                 if request.method == 'POST' and key not in ('groupExclusions', 'activityExclusions') else
                                 statement.on_conflict_do_update(index_elements=['key'], set_={'value': value}))
                    db.session.execute(statement)
                name = db.session.get(LocalSetting, 'deviceName')
                if name:
                    StopwatchDevice.query.filter_by(is_local=True).update({'name': name.value})
                db.session.commit()
            settings = LocalSetting.query.filter(LocalSetting.key != DESKTOP_DEVICE_SETTING)
            return jsonify(settings={item.key: item.value for item in settings})

    @app.patch('/api/settings/local/exclusions')
    @database_errors
    def update_local_exclusions():
        if not g.chronoloft_local:
            return jsonify(error='起動PCの設定は、そのPCからのみ操作できます。'), 403
        data = request.get_json(silent=True)
        if (not isinstance(data, dict) or set(data) != {'key', 'changes'}
                or data['key'] not in ('groupExclusions', 'activityExclusions')
                or not valid(data['key'], data['changes'])):
            return jsonify(error='設定の項目または値が不正です。'), 400
        with _lock, sqlite_transaction(write=True):
            key = data['key']
            previous = db.session.get(LocalSetting, key)
            if previous and not valid(key, previous.value):
                return jsonify(error='exclusion_settings_unavailable'), 503
            value = normalize_exclusions(previous.value) if previous else {}
            # 画面の古い全件スナップショットではなく、操作したIDだけを反映する。
            for item, excluded in normalize_exclusions(data['changes']).items():
                if excluded:
                    value[item] = True
                else:
                    value.pop(item, None)
            db.session.execute(insert(LocalSetting).values(key=key, value=value).on_conflict_do_update(
                index_elements=['key'], set_={'value': value}))
            db.session.commit()
            return jsonify(settings={key: value})


def normalize_exclusions(value):
    result = {}
    for key, excluded in value.items():
        canonical = str(int(key))
        result[canonical] = result.get(canonical, False) or excluded
    return result


def valid(key, value):
    if key in ('groupExclusions', 'activityExclusions'):
        return isinstance(value, dict) and all(isinstance(k, str) and k.isascii() and k.isdecimal() and len(k) <= 19
                                               and 0 < int(k) <= 9223372036854775807
                                               and type(v) is bool for k, v in value.items())
    if key in ('autoFilterOnSelect', 'discordEnabled', 'showDockIcon', 'mergeConsecutiveRecords'):
        return type(value) is bool
    if key == 'deviceName':
        return isinstance(value, str) and 1 <= len(value.strip()) <= 80 and value == value.strip()
    return key in CHOICES and isinstance(value, str) and value in CHOICES[key]
