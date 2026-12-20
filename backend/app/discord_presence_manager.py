import asyncio
import logging
import time
from flask import current_app, has_app_context

from pypresence import Presence as BasePresence
from pypresence.payloads import Payload
from pypresence.utils import remove_none
from pypresence.types import StatusDisplayType

from .models import ActivityGroup
from . import db

DISCORD_HANDSHAKE_TIMEOUT = 5


class Presence(BasePresence):
    """初回接続の応答待ちにも上限を設け、次回の再接続を可能にする。"""
    async def handshake(self):
        return await asyncio.wait_for(super().handshake(), timeout=DISCORD_HANDSHAKE_TIMEOUT)


def presence_text(value):
    # Discord表示だけを2〜128文字に整え、保存する項目名は変更しない。
    if not value or not value.strip():
        return None
    return value[:128].ljust(2)


logger = logging.getLogger(__name__)
# アプリ全体で常に1つのインスタンスのみを使用するためのグローバル変数
_instance = None

class DiscordRPCManager:
    def __init__(self, client_id):
        self.client_id = client_id
        self.rpc = None
        self.last_error = None
        self.start_time = None  # 接続開始時刻を管理

    def connect(self):
        # 開発時はAPI以外から呼ばれても、明示的な許可なしで接続しない。
        if has_app_context() and not current_app.config['DISCORD_RPC_ENABLED']:
            return
        if not self.rpc:
            try:
                self.rpc = Presence(self.client_id)
                self.rpc.connect()
                self.start_time = time.time()  # 接続成功時に開始時刻を記録
                self.last_error = None
                print("Discord RPC connected")
            except Exception as e:
                # 接続失敗を接続済みと誤判定せず、次回の再接続を可能にする。
                self.close(clear=False)
                # 例外本文に接続先のパス等が含まれても、APIには既存の定型エラーだけを返す。
                self.last_error = (f'Discordから{DISCORD_HANDSHAKE_TIMEOUT}秒以内に接続応答がありませんでした。'
                                   if isinstance(e, TimeoutError) else None)
                logger.error("Failed to connect to Discord RPC (%s)", type(e).__name__)

    def update_presence(self, state, large_text, large_image, application_name=None, recent_minutes=None):
        if self.rpc:
            try:
                # 詳細欄の文章は受け取らず、サーバーで集計した30日間の時間だけを表示する。
                recent_time = (f'{recent_minutes // 60}時間{recent_minutes % 60}分/30日'
                               if type(recent_minutes) is int and recent_minutes >= 0 else None)
                state = presence_text(state)
                large_text = presence_text(large_text)
                application_name = presence_text(application_name)
                if application_name:
                    payload = Payload.set_activity(
                        state=state,
                        details=recent_time,
                        start=int(self.start_time) * 1000,
                        large_image=large_image,
                        large_text=large_text,
                        instance=True,
                        activity=True
                    ).data
                    activity_payload = payload.get("args", {}).get("activity")
                    if activity_payload is not None:
                        activity_payload["name"] = application_name
                        activity_payload["status_display_type"] = StatusDisplayType.NAME.value
                        payload["args"]["activity"] = remove_none(activity_payload)
                    self.rpc.update(payload_override=payload)
                else:
                    self.rpc.update(
                        state=state,
                        **({'details': recent_time} if recent_time is not None else {}),
                        large_text=large_text,
                        large_image=large_image,
                        start=self.start_time,  # 接続開始時刻を利用
                    )
            except Exception as e:
                self.close(clear=False)
                logger.error("Failed to update Discord RPC (%s)", type(e).__name__)
                raise

    def close(self, clear=True):
        rpc, self.rpc = self.rpc, None
        self.start_time = None
        if rpc is None:
            return
        try:
            if clear:
                rpc.clear()
        except Exception as e:
            logger.error("Failed to clear Discord RPC (%s)", type(e).__name__)
        finally:
            try:
                rpc.close()
            except Exception as e:
                logger.error("Failed to close Discord RPC (%s)", type(e).__name__)
                # 接続前の失敗などでライブラリの終了処理が中断してもループを解放する。
                if getattr(rpc, 'loop', None) is not None and not rpc.loop.is_closed():
                    rpc.loop.close()

    def is_connected(self):
        # 通信失敗時には接続を破棄し、次の開始要求で再接続する。
        return self.rpc is not None

def get_discord_manager_for_group(group):
    global _instance
    # 指定された group に該当する ActivityGroup を取得
    activity_group = ActivityGroup.query.filter_by(name=group).first()
    if activity_group and activity_group.client_id:
        if _instance is None or _instance.client_id != activity_group.client_id:
            _instance = DiscordRPCManager(activity_group.client_id)
        return _instance
    else:
        return None
