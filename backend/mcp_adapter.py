"""ローカルREST APIへ中継する任意追加のstdio MCPアダプター。"""
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ApiClient:
    def __init__(self, url, token):
        url_error = '接続先にはローカルHTTPサーバーのURLを指定してください。'
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise ValueError(url_error) from None
        host = {'127.0.0.1': '127.0.0.1', 'localhost': '127.0.0.1', '::1': '[::1]'}.get(parsed.hostname)
        if (parsed.scheme != 'http' or host is None or port == 0 or parsed.username is not None
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise ValueError(url_error)
        # HTTPヘッダーに使用できない値は、値そのものをエラーへ含めずに拒否する。
        token_error = 'HTTPヘッダーに使用できる32文字以上の外部APIトークンが必要です。'
        if not isinstance(token, str) or len(token) < 32 or not token.isprintable():
            raise ValueError(token_error)
        try:
            token.encode('latin-1')
        except UnicodeError:
            raise ValueError(token_error) from None
        address = host if port is None else f'{host}:{port}'
        self.url = f'http://{address}/api/external/v1'
        self.token = token
        # ローカル向けの認証情報をプロキシやリダイレクト先へ送らない。
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def call(self, method, path, data=None, key=None):
        headers = {'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'}
        if key is not None:
            headers['Idempotency-Key'] = key
        payload = json.dumps(data, allow_nan=False).encode() if data is not None else None
        request = Request(self.url + path, data=payload, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=15) as response:
                return json.load(response)
        except HTTPError as error:
            # 認証情報や応答本文をMCPのエラーログに含めない。
            raise RuntimeError(f'Chronoloft API error: HTTP {error.code}') from None
        except (URLError, TimeoutError):
            raise RuntimeError('Chronoloft APIに接続できません。起動状態を確認してください。') from None


def create_server(client):
    from mcp.server.fastmcp import FastMCP
    server = FastMCP('Chronoloft')

    @server.tool(annotations={'readOnlyHint': True})
    def search_activities(query: str = '') -> dict:
        """名称・よみがなで候補を検索する。曖昧なら利用者に確認し、操作にはIDを使う。"""
        return client.call('GET', '/activities?' + urlencode({'q': query}))

    @server.tool(annotations={'readOnlyHint': True})
    def get_active_sessions() -> dict:
        """計測状態とrevisionを取得する。externally_managedの計測だけ終了できる。"""
        return client.call('GET', '/sessions/active')

    @server.tool(annotations={'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': True})
    def start_activity(activity_id: int, idempotency_key: str, started_at: str | None = None,
                       memo: str = '') -> dict:
        """時間計測を開始する。再送には同じキーと入力を使う。日時はTZ必須。表示はアプリの設定に従う。"""
        data = dict(activity_id=activity_id, memo=memo)
        if started_at is not None:
            data['started_at'] = started_at
        return client.call('POST', '/sessions', data, idempotency_key)

    @server.tool(annotations={'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': True})
    def finish_activity(session_id: str, revision: int, ended_at: str | None = None) -> dict:
        """externally_managedで示された計測をIDで終了・保存する。曖昧な対象や不明な開始時刻は確認する。"""
        # ツール引数をURLのパスとして解釈させない。
        import uuid
        if str(uuid.UUID(session_id)) != session_id:
            raise ValueError('計測IDが不正です。')
        data = dict(revision=revision)
        if ended_at is not None:
            data['ended_at'] = ended_at
        return client.call('POST', '/sessions/' + session_id + '/finish', data)

    @server.tool(annotations={'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': True})
    def create_record(activity_id: int, value: float, idempotency_key: str,
                      created_at: str | None = None, memo: str = '') -> dict:
        """回数または分数の記録を直接保存する。created_atは終了日時。再送ではキーと入力を固定する。"""
        data = dict(activity_id=activity_id, value=value, memo=memo)
        if created_at is not None:
            data['created_at'] = created_at
        return client.call('POST', '/records', data, idempotency_key)

    return server


if __name__ == '__main__':
    client = ApiClient(os.environ.get('CHRONOLOFT_API_URL', 'http://127.0.0.1:5000'),
                       os.environ.get('CHRONOLOFT_EXTERNAL_API_TOKEN', ''))
    create_server(client).run(transport='stdio')
