"""設定画面のMac別許可を、通常起動とローカル認証に共用する。"""
from pathlib import Path

from flask import g, jsonify, request

# 開発サーバーとデスクトップではパッケージの起点が異なる。
if __package__ == 'app':
    from dot_connection import connection_directory, permission, set_permission, write_private
else:
    from backend.dot_connection import connection_directory, permission, set_permission, write_private


def external_token(app):
    if app.config.get('DOT_CONNECTION_ERROR'):
        return ''
    directory = app.extensions.get('dot_directory')
    if directory is not None:
        try:
            saved = permission(directory)
        except (OSError, ValueError):
            return ''
        if saved is not None:
            return saved['token'] if saved['enabled'] else ''
    return app.config['EXTERNAL_API_TOKEN']


def register_connection(app, port):
    directory = app.extensions.get('dot_directory')
    if directory is not None and len(external_token(app)) >= 32:
        import os
        try:
            write_private(directory, 'connection.json', dict(pid=os.getpid(), port=port))
        except (OSError, ValueError):
            app.config['DOT_CONNECTION_ERROR'] = True
            app.logger.warning('Dot接続情報を保存できませんでした。Mac内のアクセス権を確認してください。')


def install_dot_integration(app):
    # テストは明示した隔離先だけを使い、通常のMac設定へアクセスしない。
    directory = app.config.get('DOT_INTEGRATION_DIR')
    if directory is not None or not app.testing:
        app.extensions['dot_directory'] = Path(directory) if directory is not None else connection_directory()

    @app.route('/api/settings/dot', methods=['GET', 'PATCH'])
    def dot_settings():
        if not g.chronoloft_local:
            return jsonify(error='起動PCの設定は、そのPCからのみ操作できます。'), 403
        from .routes.stopwatch_routes import _lock
        directory = app.extensions.get('dot_directory')
        if directory is None:
            return jsonify(error='外部AI連携の設定の保存先がありません。'), 503
        with _lock:
            try:
                if request.method == 'PATCH':
                    data = request.get_json(silent=True)
                    if (not isinstance(data, dict) or set(data) != {'enabled'}
                            or type(data['enabled']) is not bool):
                        return jsonify(error='外部AI連携の設定値が不正です。'), 400
                    if data['enabled']:
                        import os
                        write_private(directory, 'connection.json',
                                      dict(pid=os.getpid(), port=app.config.get('API_PORT', 5180)))
                    set_permission(directory, data['enabled'])
                    app.config['DOT_CONNECTION_ERROR'] = False
                    if data['enabled']:
                        from .external_scheduler import start_external_scheduler
                        start_external_scheduler(app)
                saved = permission(directory)
                return jsonify(enabled=bool(saved and saved['enabled']))
            except (OSError, ValueError):
                return jsonify(error='外部AI連携の設定を保存・読み込みできませんでした。アクセス権を確認してください。'), 503
