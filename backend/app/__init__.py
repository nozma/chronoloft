import os
import secrets
import sys
import logging
from flask import Flask, current_app, has_request_context, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from sqlalchemy import MetaData
from platformdirs import PlatformDirs

# ====================================
# Flask-SQLAlchemy の設定
# ====================================
naming_convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s"
}
metadata = MetaData(naming_convention=naming_convention)
db = SQLAlchemy(metadata=metadata)


def internal_error(error):
    # 例外本文・SQL引数・トレースには記録内容やローカルパスが含まれ得る。
    endpoint = request.endpoint if has_request_context() else None
    current_app.logger.error("Internal error in %s (%s)", endpoint, type(error).__name__)
    return jsonify({"error": "An internal error occurred."}), 500


# ====================================
# OS推奨ディレクトリにDBを配置
# ====================================
def get_os_db_path():
    """
    OS推奨のユーザーデータディレクトリに「app.db」を配置するパスを返す。
    Windows: %APPDATA%/Chronoloft/
    macOS:   ~/Library/Application Support/Chronoloft/
    Linux:   ~/.local/share/Chronoloft/
    """
    dirs = PlatformDirs("Chronoloft")
    db_dir = dirs.user_data_dir
    os.makedirs(db_dir, exist_ok=True)
    return os.path.join(db_dir, "app.db")

# ====================================
# Flaskアプリ生成
# ====================================
def create_app(test_config=None):
    # ログ設定
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s'
    )
    # 開発サーバーのアクセスログには検索語、端末ID、接続元アドレスが含まれる。
    logging.getLogger('werkzeug').setLevel(logging.WARNING)

    # PyInstaller でバンドルした際、_MEIPASS にフロントエンドのdistなどが入る
    if hasattr(sys, '_MEIPASS'):
        base_dir = sys._MEIPASS
    else:
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../'))

    frontend_dist = os.path.join(base_dir, 'frontend', 'dist')

    # 未使用のinstanceフォルダーは作成しない。配布版ではアプリ内を指し、作成すると署名が壊れる。
    app = Flask(
        __name__,
        instance_relative_config=True,
        static_folder=frontend_dist,
        static_url_path='',
        template_folder=frontend_dist
    )

    # テストはメモリ内DBに限定し、通常のDBパスの取得も行わない。
    if test_config is not None:
        if test_config.get('TESTING') is not True or test_config.get('SQLALCHEMY_DATABASE_URI') != 'sqlite:///:memory:':
            raise ValueError('テスト設定には TESTING=True とメモリ内SQLite DBが必要です')
        database_uri = 'sqlite:///:memory:'
    else:
        database_uri = 'sqlite:///' + os.path.abspath(get_os_db_path())

    # SECRET_KEY は都度ランダム生成 (再起動で変わる)
    app.config.from_mapping(
        SECRET_KEY=secrets.token_hex(16),
        SQLALCHEMY_DATABASE_URI=database_uri,
        SQLALCHEMY_ENGINE_OPTIONS={'hide_parameters': True},
        DISCORD_RPC_ENABLED=bool(getattr(sys, 'frozen', False)) or os.environ.get('CHRONOLOFT_DEV_DISCORD') == '1',
        EXTERNAL_API_TOKEN=os.environ.get('CHRONOLOFT_EXTERNAL_API_TOKEN', ''),
        SQLALCHEMY_TRACK_MODIFICATIONS=False
    )

    if test_config is not None:
        app.config.update(test_config)

    from .dot_integration import install_dot_integration
    install_dot_integration(app)

    # CORSとDBを初期化
    db.init_app(app)

    # LAN認証は既存DBのマイグレーションとは独立して初期化する。
    from .lan_auth import install_lan_auth
    install_lan_auth(app, os.path.dirname(database_uri.removeprefix('sqlite:///')))

    # Flask-Migrate
    migrate = Migrate(app, db)

    from .routes.activity_routes import initialize_activity_reading
    initialize_activity_reading(app)

    # Blueprint登録
    from .routes import register_routes
    register_routes(app)
    from .routes.stopwatch_routes import install_stopwatches
    install_stopwatches(app)
    from .routes.external_routes import install_external_api
    install_external_api(app)
    from .routes.settings_routes import install_local_settings
    install_local_settings(app)

    # エラーハンドラ
    app.register_error_handler(Exception, internal_error)

    # ルート
    @app.route("/")
    def index():
        return app.send_static_file("index.html")

    return app
