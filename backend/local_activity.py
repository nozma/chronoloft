"""接続済みMacのローカルタスクからChronoloftを操作する。"""
import argparse
import json
import os
from pathlib import Path
import runpy
import stat
import sys
import uuid
from urllib.parse import urlencode

from mcp_adapter import ApiClient


def session_id(value):
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError('計測IDは標準形式のUUIDを指定してください。')


def call(client, args):
    if args.command == 'search':
        query = {'q': args.query}
        if args.include_inactive:
            query['include_inactive'] = '1'
        return client.call('GET', '/activities?' + urlencode(query))
    if args.command == 'groups':
        return client.call('GET', '/activity-groups')
    if args.command == 'records':
        query = {'activity_id': args.activity_id, 'from': args.from_time, 'to': args.to_time,
                 'limit': args.limit, 'offset': args.offset}
        return client.call('GET', '/records?' + urlencode({key: value for key, value in query.items()
                                                           if value is not None}))
    if args.command in ('record-detail', 'record-edit', 'record-delete-preview', 'record-delete'):
        path = f'/records/{args.record_id}'
        if args.command == 'record-detail':
            return client.call('GET', path)
        if args.command == 'record-delete-preview':
            return client.call('GET', path + '/delete-preview')
        if args.command == 'record-delete':
            return client.call('DELETE', path, {'confirmation': args.confirm})
        fields = {field: getattr(args, field) for field in ('activity_id', 'value', 'started_at', 'created_at', 'memo')
                  if getattr(args, field) is not None}
        if not fields:
            raise ValueError('編集する項目を指定してください。')
        return client.call('PATCH', path, dict(fields, revision=args.revision))
    if args.command == 'activity-create':
        fields = dict(name=args.name, group_id=args.group_id, unit=args.unit)
        if args.reading is not None:
            fields['reading'] = args.reading
        return client.call('POST', '/activities', fields, args.key)
    if args.command in ('activity', 'activity-edit', 'activity-delete-preview', 'activity-delete'):
        path = f'/activities/{args.activity_id}'
        if args.command == 'activity':
            return client.call('GET', path)
        if args.command == 'activity-delete-preview':
            return client.call('GET', path + '/delete-preview')
        if args.command == 'activity-delete':
            return client.call('DELETE', path, {'confirmation': args.confirm})
        fields = {field: getattr(args, field) for field in ('name', 'reading', 'group_id', 'unit', 'is_active')
                  if getattr(args, field) is not None}
        if not fields:
            raise ValueError('編集する項目を指定してください。')
        return client.call('PATCH', path, dict(fields, revision=args.revision))
    if args.command == 'status':
        return client.call('GET', '/sessions/active')
    if args.command in ('schedule-start', 'schedule-finish'):
        if args.command == 'schedule-start':
            data = dict(kind='start', activity_id=args.activity_id, memo=args.memo)
        else:
            data = dict(kind='finish', session_id=args.session_id)
        return client.call('POST', '/schedules', dict(data, due_at=args.at), args.key)
    if args.command == 'schedules':
        return client.call('GET', '/schedules?' + urlencode({'status': args.status}))
    if args.command == 'schedule-cancel':
        return client.call('POST', f'/schedules/{args.schedule_id}/cancel', {})
    if args.command == 'checkins':
        return client.call('GET', '/checkins')
    if args.command == 'checkin-claim':
        return client.call('POST', f'/checkins/{args.session_id}/claim', {})
    if args.command == 'finish':
        data = {'revision': args.revision}
        if args.ended_at is not None:
            data['ended_at'] = args.ended_at
        return client.call('POST', f'/sessions/{args.session_id}/finish', data)

    data = {'activity_id': args.activity_id, 'memo': args.memo}
    if args.command == 'start':
        if args.started_at is not None:
            data['started_at'] = args.started_at
        return client.call('POST', '/sessions', data, args.key)

    data['value'] = args.value
    if args.created_at is not None:
        data['created_at'] = args.created_at
    return client.call('POST', '/records', data, args.key)


def activity_edit_options(parser, *, required=False):
    parser.add_argument('--name', required=required)
    parser.add_argument('--reading', help='ひらがなのよみがな。空文字で消去')
    parser.add_argument('--group-id', type=int, required=required)
    parser.add_argument('--unit', choices=('minutes', 'count'), required=required)


def mac_profile_client():
    from dot_connection import local_app_connection
    connection = local_app_connection()
    if connection is not None:
        return ApiClient(*connection)
    # 既存ランチャーが確認した起動先と認証情報を、そのままプロセス内で使う。
    root = Path.home() / 'Library/Application Support/Chronoloft Dot'
    path = root / 'chronoloft-dot.py'
    for target, kind in ((root, stat.S_ISDIR), (path, stat.S_ISREG)):
        info = target.lstat()
        if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError('Mac内のDot設定の所有者または権限を確認してください。')
    return runpy.run_path(str(path))['client']()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mac-profile', action='store_true', help='同じMacにある既存のDot用ランチャー設定を使う')
    commands = parser.add_subparsers(dest='command', required=True)
    search = commands.add_parser('search', help='名称・よみがなを検索')
    search.add_argument('query', nargs='?', default='')
    search.add_argument('--include-inactive', action='store_true', help='無効なアクティビティも含める')
    commands.add_parser('groups', help='既存グループの一覧を取得')
    detail = commands.add_parser('activity', help='IDから設定と最新の更新番号を取得')
    detail.add_argument('activity_id', type=int)

    create = commands.add_parser('activity-create', help='アクティビティを登録')
    activity_edit_options(create, required=True)
    create.add_argument('--key', required=True, help='同じ操作の再送には同じキーを指定')

    edit = commands.add_parser('activity-edit', help='IDを指定してアクティビティを編集')
    edit.add_argument('activity_id', type=int)
    edit.add_argument('--revision', required=True, help='詳細取得で返された更新番号')
    activity_edit_options(edit)
    state = edit.add_mutually_exclusive_group()
    state.add_argument('--active', dest='is_active', action='store_const', const=True)
    state.add_argument('--inactive', dest='is_active', action='store_const', const=False,
                       help='利用を止め、既存の記録と履歴を保持')

    preview = commands.add_parser('activity-delete-preview', help='削除対象と履歴への影響を確認')
    preview.add_argument('activity_id', type=int)
    delete = commands.add_parser('activity-delete', help='利用者の了承後にアクティビティを削除')
    delete.add_argument('activity_id', type=int)
    delete.add_argument('--confirm', required=True, help='削除確認で返された短時間有効な確認値')
    commands.add_parser('status', help='実行中・確認中の計測を取得')

    schedule_start = commands.add_parser('schedule-start', help='指定日時から外部計測を開始する予約')
    schedule_start.add_argument('activity_id', type=int)
    schedule_start.add_argument('--memo', default='')
    schedule_finish = commands.add_parser('schedule-finish', help='同じ外部計測だけを指定日時で終了する予約')
    schedule_finish.add_argument('session_id', type=session_id)
    for command in (schedule_start, schedule_finish):
        command.add_argument('--at', required=True, help='タイムゾーン付きの予約日時')
        command.add_argument('--key', required=True, help='同じ操作の再送には同じキーを指定')
    schedules = commands.add_parser('schedules', help='予約とその結果を取得')
    schedules.add_argument('--status', default='pending', choices=('pending', 'done', 'skipped', 'cancelled', 'all'))
    schedule_cancel = commands.add_parser('schedule-cancel', help='未処理の予約だけを取り消す')
    schedule_cancel.add_argument('schedule_id', type=session_id)
    commands.add_parser('checkins', help='普段より長い外部計測の未取得の確認候補を取得')
    claim = commands.add_parser('checkin-claim', help='通知の重複を避けるため確認候補を一度だけ取得')
    claim.add_argument('session_id', type=session_id)

    start = commands.add_parser('start', help='時間計測を開始')
    start.add_argument('activity_id', type=int)
    start.add_argument('--key', required=True, help='同じ操作を再送する際は同じキーを指定')
    start.add_argument('--started-at', help='タイムゾーン付きの開始日時')
    start.add_argument('--memo', default='')

    finish = commands.add_parser('finish', help='状態取得でexternally_managedがtrueの計測を終了して保存')
    finish.add_argument('session_id', type=session_id)
    finish.add_argument('--revision', required=True, type=int, help='状態取得で返された更新番号')
    finish.add_argument('--ended-at', help='タイムゾーン付きの終了日時')

    record = commands.add_parser('record', help='分数・回数を直接記録')
    record.add_argument('activity_id', type=int)
    record.add_argument('value', type=float)
    record.add_argument('--key', required=True, help='同じ操作を再送する際は同じキーを指定')
    record.add_argument('--created-at', help='タイムゾーン付きの記録終了日時')
    record.add_argument('--memo', default='')

    records = commands.add_parser('records', help='保存済みの記録候補を検索')
    records.add_argument('--activity-id', type=int)
    records.add_argument('--from', dest='from_time', help='検索開始日時（タイムゾーン付き、含む）')
    records.add_argument('--to', dest='to_time', help='検索終了日時（タイムゾーン付き、含まない）')
    records.add_argument('--limit', type=int)
    records.add_argument('--offset', type=int)

    record_detail = commands.add_parser('record-detail', help='記録IDから最新内容と更新番号を取得')
    record_detail.add_argument('record_id', type=int)
    record_edit = commands.add_parser('record-edit', help='IDを指定して保存済み記録を編集')
    record_edit.add_argument('record_id', type=int)
    record_edit.add_argument('--revision', required=True)
    record_edit.add_argument('--activity-id', type=int, help='付け替え先の同一単位のアクティビティID')
    record_edit.add_argument('--created-at', help='タイムゾーン付きの記録日時（時間計測の場合は終了日時）')
    record_edit.add_argument('--memo', help='記録のメモ。空文字で消去')
    duration = record_edit.add_mutually_exclusive_group()
    duration.add_argument('--value', type=float, help='回数または分数')
    duration.add_argument('--started-at', help='時間記録の開始日時（タイムゾーン付き）')

    record_preview = commands.add_parser('record-delete-preview', help='削除する記録と集計・計測履歴への影響を確認')
    record_preview.add_argument('record_id', type=int)
    record_delete = commands.add_parser('record-delete', help='利用者の了承後に保存済み記録を削除')
    record_delete.add_argument('record_id', type=int)
    record_delete.add_argument('--confirm', required=True, help='削除確認で返された短時間有効な確認値')

    args = parser.parse_args()
    try:
        if args.mac_profile:
            client = mac_profile_client()
        else:
            client = ApiClient(os.environ.get('CHRONOLOFT_API_URL', 'http://127.0.0.1:5000'),
                               os.environ.get('CHRONOLOFT_EXTERNAL_API_TOKEN', ''))
        result = call(client, args)
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
