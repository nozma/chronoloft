"""このMac内のDot接続設定を、DBと分けて所有者限定で保存する。"""
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import tempfile

from platformdirs import PlatformDirs


def connection_directory():
    return Path(PlatformDirs('Chronoloft Dot').user_data_dir)


def private_directory(directory, *, create=False):
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('外部AI連携の設定の所有者とアクセス権を確認してください。')


def read_private(directory, name, *, missing=None):
    try:
        directory.lstat()
    except FileNotFoundError:
        return missing
    private_directory(directory)
    try:
        descriptor = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return missing
    with os.fdopen(descriptor, encoding='utf-8') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('外部AI連携の設定の所有者とアクセス権を確認してください。')
        try:
            return json.load(stream)
        except (ValueError, UnicodeError):
            raise ValueError('外部AI連携の設定を読み込めませんでした。') from None


def write_private(directory, name, data):
    private_directory(directory, create=True)
    descriptor, temporary = tempfile.mkstemp(prefix='.connection-', dir=directory)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / name)
    finally:
        Path(temporary).unlink(missing_ok=True)


def permission(directory):
    # JSONのnullを未保存と取り違え、環境変数の認証へ戻らないようにする。
    missing = object()
    data = read_private(directory, 'permission.json', missing=missing)
    if data is missing:
        return None
    if (not isinstance(data, dict) or type(data.get('enabled')) is not bool
            or not isinstance(data.get('token'), str)):
        raise ValueError('外部AI連携の設定を読み込めませんでした。')
    token = data['token']
    if data['enabled'] and (len(token) < 32 or not token.isascii() or not token.isalnum()):
        raise ValueError('外部AI連携の設定を読み込めませんでした。')
    return data


def set_permission(directory, enabled):
    current = permission(directory) if enabled else None
    token = ''
    if enabled:
        token = current['token'] if current and current['enabled'] else secrets.token_hex(32)
    write_private(directory, 'permission.json', dict(enabled=enabled, token=token))


def local_app_connection():
    directory = connection_directory()
    allowed = permission(directory)
    if allowed is None:
        return None
    if not allowed['enabled']:
        raise ValueError('アプリの設定で「このMacで外部AI連携を許可する」をオンにしてください。')
    running = read_private(directory, 'connection.json')
    if (not isinstance(running, dict) or type(running.get('pid')) is not int or running['pid'] <= 0
            or type(running.get('port')) is not int or not 1 <= running['port'] <= 65535):
        raise ValueError('Chronoloftを通常起動してから接続してください。')
    try:
        os.kill(running['pid'], 0)
        # 終了後に別のサービスが同じポートを使っていても、認証情報を送らない。
        listener = subprocess.run(['/usr/sbin/lsof', '-nP', '-a', '-p', str(running['pid']),
                                   '-iTCP:' + str(running['port']), '-sTCP:LISTEN', '-Fp'],
                                  capture_output=True, text=True, timeout=5)
        if listener.returncode or f"p{running['pid']}" not in listener.stdout.splitlines():
            raise ValueError('Chronoloftを通常起動してから接続してください。')
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('Chronoloftを通常起動してから接続してください。') from None
    return f"http://127.0.0.1:{running['port']}", allowed['token']
