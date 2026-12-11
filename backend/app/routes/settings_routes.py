"""起動PC専用の設定保存と、既存のブラウザー設定の取り込み。"""
from flask import g, jsonify, request
from sqlalchemy.dialects.sqlite import insert

from .. import db
from ..models import LocalSetting, StopwatchDevice
from ..transactions import sqlite_transaction
from .stopwatch_routes import DESKTOP_DEVICE_SETTING, database_errors, _lock


EXCLUSION_KEYS = ('groupExclusions', 'activityExclusions')
MISSING = object()


def exclusion_value(key):
    try:
        item = db.session.get(LocalSetting, key)
    except (ValueError, RecursionError):
        # 破損と未登録を区別し、初回取り込みで破損した値を上書きしない。
        return None
    return item.value if item is not None else MISSING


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
                    if key in EXCLUSION_KEYS:
                        value = normalize_exclusions(value)
                        if request.method == 'POST':
                            # 初回取り込みは除外の追加だけを対象にする。
                            value = {item: True for item, excluded in value.items() if excluded}
                            previous = exclusion_value(key)
                            if previous is not MISSING:
                                if not valid(key, previous):
                                    return jsonify(error='exclusion_settings_unavailable'), 503
                                # 古い画面を開いても、保存済みの解除を取り消さない。
                                value.update(normalize_exclusions(previous))
                    statement = insert(LocalSetting).values(key=key, value=value)
                    # 初回取り込みでは、他の画面が保存済みの値を上書きしない。
                    statement = (statement.on_conflict_do_nothing(index_elements=['key'])
                                 if request.method == 'POST' and key not in EXCLUSION_KEYS else
                                 statement.on_conflict_do_update(index_elements=['key'], set_={'value': value}))
                    db.session.execute(statement)
                name = db.session.get(LocalSetting, 'deviceName')
                if name:
                    StopwatchDevice.query.filter_by(is_local=True).update({'name': name.value})
                db.session.commit()
            rows = LocalSetting.query.filter(LocalSetting.key.notin_((*EXCLUSION_KEYS, DESKTOP_DEVICE_SETTING)))
            settings = {item.key: item.value for item in rows}
            for key in EXCLUSION_KEYS:
                value = exclusion_value(key)
                if valid(key, value):
                    settings[key] = value
            return jsonify(settings=settings)

    @app.patch('/api/settings/local/exclusions')
    @database_errors
    def update_local_exclusions():
        if not g.chronoloft_local:
            return jsonify(error='起動PCの設定は、そのPCからのみ操作できます。'), 403
        data = request.get_json(silent=True)
        if (not isinstance(data, dict) or set(data) != {'key', 'changes'}
                or data['key'] not in EXCLUSION_KEYS
                or not valid(data['key'], data['changes'])):
            return jsonify(error='設定の項目または値が不正です。'), 400
        with _lock, sqlite_transaction(write=True):
            key = data['key']
            previous = exclusion_value(key)
            if not valid(key, previous):
                return jsonify(error='exclusion_settings_unavailable'), 503
            value = normalize_exclusions(previous)
            # 画面の古い全件スナップショットではなく、操作したIDだけを反映する。
            # False も保持して、未取り込みのIDと明示的に解除したIDを区別する。
            value.update(normalize_exclusions(data['changes']))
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
    if key in EXCLUSION_KEYS:
        return isinstance(value, dict) and all(isinstance(k, str) and k.isascii() and k.isdecimal() and len(k) <= 19
                                               and 0 < int(k) <= 9223372036854775807
                                               and type(v) is bool for k, v in value.items())
    if key in ('autoFilterOnSelect', 'discordEnabled', 'showDockIcon', 'mergeConsecutiveRecords'):
        return type(value) is bool
    if key == 'deviceName':
        return isinstance(value, str) and 1 <= len(value.strip()) <= 80 and value == value.strip()
    return key in CHOICES and isinstance(value, str) and value in CHOICES[key]
