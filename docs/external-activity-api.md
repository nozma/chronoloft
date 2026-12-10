# 外部AI連携API（2.4.0）

外部AIがアクティビティを検索・管理し、時間計測を開始・終了したり、分数・回数を直接記録するためのローカルAPIです。自然言語の解釈と利用者への確認は呼び出し側が担当します。

## 有効化と安全な接続

既定では無効です。アプリの設定で「このMacではDot連携を許可する」をオンにして「適用」を押すと、このMacの通常起動でも接続できます。再起動後も許可を保持します。設定からオフにすると、その時点から外部APIの接続を拒否します。再度オンにした場合は認証情報を更新します。

許可と自動生成した認証情報は、Macの `~/Library/Application Support/Chronoloft Dot/permission.json` に所有者だけが読める権限で保存します。起動中のPIDとポートは同じフォルダーの `connection.json` に保存します。記録DBを別のMacへコピーしても、連携許可は引き継ぎません。通常画面やLAN向けAPIの応答にはトークンを含めません。

Dotからは、この版のソースに含まれるCLIを `backend/venv/bin/python backend/local_activity.py --mac-profile status` のように使います。CLIには `dot_connection.py` と `mcp_adapter.py` も必要です。専用 `.command` での起動や、トークンのコマンド引数への指定は不要です。検索・書き込みも同じ `--mac-profile` を付けます。

許可設定をまだ保存していない場合に限り、従来の環境変数 `CHRONOLOFT_EXTERNAL_API_TOKEN` と専用ランチャーによる接続も利用できます。設定から明示的にオフにした場合は、環境変数よりオフを優先します。トークンをGit、URL、ログへ記載しないでください。

許可をオフにしても進行中の計測は継続します。開始・終了予約は保持し、オフの間は処理を休止します。再度オンにすると期限を過ぎた予約も既存の予約処理に従って実行します。

- 基点: `http://127.0.0.1:5000/api/external/v1`（ソース開発時）。配布アプリは実際のローカル待受ポートを使用します。
- 全要求: `Authorization: Bearer <利用者が設定したトークン>`。
- JSON書き込み: `Content-Type: application/json`。
- アクティビティ作成・計測開始・直接記録・予約: `Idempotency-Key` 必須。1〜200文字の印字可能ASCII。同じ操作の再送にはキーとJSON入力を固定してください。
- ローカル接続のみ。LANログインでは利用できず、Origin付きのブラウザー要求も拒否します。既存LAN認証・同一オリジン検証を緩和しません。
- トンネル、インターネット公開、Muse / dots側の接続・認証設定は含みません。
- デスクトップアプリに端末IDが登録されている場合、Dotからも画面と同じメイン計測枠を使います。メニューバーの表示とDiscord連携は、同じ計測と既存の表示設定を使います。同じMacの他のブラウザーやLAN端末の計測は、引き続き別扱いです。
- 状態取得はDiscordへ送信しません。新しい計測のDiscord表示は、配布アプリがDiscord RPCを有効にし、Macに保存済みのDiscord設定がオンで、グループにDiscordのClient IDがある場合に限ります。手動計測と同様、活動名・グループ名・画像・経過時間・直近30日間の合計時間を表示し、メモは含みません。終了時に表示を解除します。
- デスクトップ端末をまだ登録していない場合は、従来の非ローカル端末 `External API` の計測枠を使い、Discordには送信しません。旧方式で開始済みの計測もこの扱いを保ち、メニューバーではデスクトップのメイン計測が空のときに表示します。

## エンドポイント

| メソッド・パス | 入力 | 応答 |
| --- | --- | --- |
| `GET /activities?q=読書` | 任意の検索語（160文字以内） | `items`: ID、名称、よみがな、グループ、単位 |
| `GET /activity-groups` | なし | `items`: 既存グループのIDと名称 |
| `GET /activities/{id}` | なし | `item`: アクティビティの現在の設定と `revision` |
| `POST /activities` | `name`、`group_id`、`unit`、任意の `reading` | `item`。新規201、再送200 |
| `PATCH /activities/{id}` | `revision` と変更する項目 | 編集後の `item` |
| `GET /activities/{id}/delete-preview` | なし | 対象と影響件数。削除可能な場合は `confirmation` |
| `DELETE /activities/{id}` | `confirmation` を含むJSON | `id` と `deleted: true` |
| `GET /sessions/active` | なし | `items`: 計測状態、`revision`、Dotから終了できるかを示す `externally_managed`、`server_now`（UTCミリ秒） |
| `POST /sessions` | `activity_id`、任意の `started_at`、`memo` | `item`、`server_now`。新規201、再送200 |
| `POST /sessions/{id}/finish` | 最新の `revision`、任意の `ended_at` | 完了した `item`（`record_id` を含む）、`server_now` |
| `POST /records` | `activity_id`、`value`、任意の `created_at`、`memo` | 保存した記録の `id`。新規201、再送200 |
| `GET /records` | 任意の `activity_id`、`from`、`to`、`limit`、`offset` | 保存済み候補の `items` と `next_offset` |
| `GET /records/{id}` | なし | 記録の現在の内容と `revision` |
| `PATCH /records/{id}` | `revision` と変更する項目 | 編集後の記録 |
| `GET /records/{id}/delete-preview` | なし | 削除対象、集計・完了計測への影響、`confirmation` |
| `DELETE /records/{id}` | `confirmation` を含むJSON | `id` と `deleted: true` |
| `POST /schedules` | `kind`、`due_at`、開始の `activity_id` または終了の `session_id` | 予約した `item`。開始予約は計測IDも返す |
| `GET /schedules` | `status`、任意の `limit` | 予約と実行結果、見送り理由 |
| `POST /schedules/{id}/cancel` | なし | 未処理予約の取り消し結果 |
| `GET /checkins` | なし | 長時間になった計測の未取得の確認候補 |
| `POST /checkins/{session_id}/claim` | なし | 他の呼び出しと重複しないよう候補を1回取得 |

パスは上記の基点からの相対パスです。未定義のJSONフィールドは400で拒否します。アクティビティは明示的な作成要求でのみ登録します。

### 名称と計測対象

検索は名称・既存のよみがなの部分一致で、Unicode NFKC正規化と大文字小文字の統一を行います。無効なアクティビティは候補に含めません。候補が複数あればグループ・単位も示して利用者へ確認し、確定した整数IDを操作に使ってください。名称からの自動確定は行いません。任意の別名の登録・検索は未実装です。

時間計測は `minutes` のみです。同じアクティビティが別端末で計測中、または共用のメイン計測枠が使用中なら409を返します。Dotで終了できるのは、デスクトップのメイン計測か従来の外部計測枠の指定した計測IDです。

### アクティビティの登録・編集・削除

- 登録は空白だけを除く80文字以内の名称、既存のグループID、`minutes` または `count` を指定します。よみがなは160文字以内のひらがなで、空欄にできます。作成の再送には同じキーを使います。作成済みの項目が削除されていた場合は409を返します。
- 編集は対象IDと詳細取得時の `revision` が必須です。名称・よみがな・グループ・単位・有効状態だけを更新できます。記録や計測履歴がある項目では単位の変更を拒否します。名称・所属の変更は、そのアクティビティを参照する既存記録の表示にも反映されます。変更内容を利用者に示してから保存してください。
- 計測中・確認中の項目は編集も削除もできません。操作のために計測を終了・取り消ししないでください。
- 削除の事前確認には、対象ID・名称・所属と記録件数、進行中・過去の計測件数が含まれます。記録または計測履歴がある場合は削除できません。進行中の計測がなければ、利用者の明示的な指示で無効化できます。無効化は履歴を残します。無効な項目を探すには検索に `include_inactive=1` を付けます。
- 削除可能な場合は、事前確認の内容を利用者に提示し、明示的な了承を得てから `confirmation` を使います。確認値は最大5分間有効です。対象の内容または影響が変わった場合や有効期限切れの場合は409になるため、事前確認からやり直します。確認値を得ただけで削除の了承とみなさないでください。

管理操作そのものはDiscordへの送信を行いません。タグ、Discordのアセット、グループ自体はこの管理APIの編集対象外です。

### 日時と値

- 日時は `2026-12-01T18:05:00+09:00` または `2026-12-01T09:05:00Z` のような、タイムゾーン付きISO 8601形式です。計測開始・終了と直接記録では、未来またはUnix時刻の起点以前の日時を拒否します。保存済み記録の検索・編集では画面と同様に未来も指定できます。
- 開始日時を省略すると、現在より未来の保存済み記録がある場合は、全アクティビティで最も遅い記録日時から計測を始めます。該当する記録がなければサーバーの現在時刻を使います。開始日時を指定した場合や開始を予約した場合は、その日時を使います。同じキーで再送しても初回の開始時刻が使われます。
- 終了と直接記録の日時を省略した場合はサーバーの現在時刻を使います。同じキーで直接記録の要求を再送しても初回の結果が使われます。
- 開始予定時刻の前に終了した場合や、開始・終了を分単位に切り捨てた結果が0分の場合は、記録を作成・結合せず計測を終了します（`record_id: null`）。分単位の直接記録には正の値が必要です。開始していない計測の終了は404。開始時刻を推測して記録を作りません。
- `value` は有限の非負数。`minutes` は分数、`count` は回数です。小数も許可します。単位未設定・無効な項目は操作できません。
- `created_at` は記録の**終了日時**です。UTCへ変換して既存のRecord形式（タイムゾーンなしUTC）に保存します。
- 計測終了は既存処理を共用し、開始・終了を分単位に切り捨て、既存の連続記録の結合設定に従います。`record_id` が既存記録を指す場合があります。
- 直接記録は指定した分数・回数をそのまま保存し、連続記録の自動結合は行いません。
- メモは最大10,000文字。計測メモは既存計測処理と同様に改行を空白へ変換します。

### Dotで計測を開始・終了・予約する

Dotは利用者の言葉をアクティビティIDと日時に変換します。「何分前」「何分後」は指示を受けた時点に換算し、「何時ごろ」で日付や午前・午後が曖昧な場合は確認します。可能なら実際に使う日時とタイムゾーンを利用者に示します。以下はローカルCLIのサブコマンドです。

| 指示 | 操作 |
| --- | --- |
| 「読書を始めた」 | `start <活動ID> --key <キー>` |
| 「15分前から始めた」「20時ごろから始めた」 | 過去の時刻を確定し、`start <活動ID> --started-at <日時> --key <キー>` |
| 「10分後から始める」 | `schedule-start <活動ID> --at <未来日時> --key <キー>` |
| 「読書が終わった」「20時に終わった」 | `status` で対象の計測IDと更新番号を確認し、`finish <計測ID> --revision <更新番号>`。過去の終了日時は `--ended-at` で指定 |
| 「10分後に終了して」 | `schedule-finish <計測ID> --at <未来日時> --key <キー>`。開始予約で返った計測IDも使えます |

予約後は `schedules`、実行結果は `schedules --status all` で確認します。`schedule-cancel <予約ID>` は未処理の予約を取り消します。再送には同じ日時とキーを使います。画面で先に計測を終了・取り消しした場合は、その計測を再保存しません。終了確認中の場合は、画面での判断を尊重して予約の実行を見送ります。

Dot用ランチャーでChronoloftを起動すると、スリープからの復帰時や再起動時に期限を過ぎた予約を順番に処理します。保存する時刻は予約時刻です。Macがスリープ・停止中にアプリを起こす仕組みはありません。計測枠が使用中だった場合などの見送りは、予約一覧で理由を確認できます。

### 普段より長い計測の確認

同じアクティビティの開始前に保存された直近10件までの正の分数（3件以上）の中央値を使います。「中央値の1.5倍」と「中央値＋15分」のうち、長い方に達したメイン計測を確認候補にします。候補は計測IDごとに1件までで、持続中の計測だけを表示します。

Dotに自動で通知する経路は未接続です。同じMac上でDotが `checkins` を実行し、`checkin-claim <計測ID>` に成功したときだけ「まだ続けていますか？」と尋ねる運用ができます。取得済みの候補は再取得できません。回答がなくても計測は継続します。終了と記録保存は利用者が明示した場合にだけ依頼します。

### 保存済み記録の候補確認・編集・削除

- 候補一覧は記録日時の新しい順です。同時刻ではIDの大きい順になります。通常は先にアクティビティ検索でIDを確定し、記録の `activity_id` と日時を絞ります。`from` は含み、`to` は含みません。日時は画面に表示される記録日時で、分数記録では**終了日時**です。`limit` の既定は25、最大100です。続きは `next_offset` を使います。
- 候補を日時、名称、分数・回数、メモで見分け、曖昧なら利用者に選んでもらいます。詳細で得た**記録ID**と `revision` が編集に必要です。別のアクティビティへ付け替える場合は同じ単位を選びます。
- 編集できる項目は `activity_id`、`memo`、`value` と日時です。時間記録では `started_at` から分数を計算するか、`value` で分数を指定します。終了日時だけを指定すると既存の分数を保って時間帯を移動します。変更を指定しない日時や値はそのまま保持します。編集後は同じ記録を集計に使います。
- 削除前に `record-delete-preview` で、記録ID、日時、アクティビティ、分数・回数、メモを利用者に提示します。削除すると集計対象から除かれます。関連する完了計測がある場合は記録とのひも付けだけを外し、計測履歴は保持します。
- **利用者がその記録を明示的に了承した後**、別の操作として確認値を使って削除します。確認値は最大5分間有効です。画面での変更などがあれば編集・削除は409になるため、最新の対象を確認し直します。直接作成した記録を削除した後、同じキーで作成を再送すると410を返します。

### 再送と競合

開始はキーから固定の計測IDを作り、開始入力のハッシュを同じDBトランザクションに保存します。直接記録は記録本体・キー・入力ハッシュを同一トランザクションで保存します。同一キーで入力を変えると409です。キーは開始と直接記録で別の名前空間です。DB再接続・アプリ再起動後も保持し、自動期限切れはありません。

終了は計測IDが重複防止の単位です。初回は最新 `revision` が必要です。完了後の再送は同じ記録結果を返し、入力で終了済みの記録を修正しません。画面で変更された計測を終了する場合は状態を取得し直してください。終了済み計測や削除された記録に対応するキーを新規操作へ再利用しないでください。

| ステータス | 意味 |
| --- | --- |
| 400 | 入力、日時、値、キーが不正 |
| 401 | トークンが不正・未指定 |
| 403 | ローカル以外、Origin付き要求、外部管理以外の終了 |
| 404 | 終了対象の計測なし |
| 409 | 計測枠、キーの入力、revisionの競合 |
| 410 | 直接作成した記録は削除済み |
| 500 | 保存失敗。状態を確認し、同じキー・入力で再送可能 |
| 503 | API無効（トークン未設定・32文字未満）、またはアプリ更新中 |

既存の共通計測処理が返すエラーは日本語の `error`、外部APIでの検証エラーは機械向けの `error` コードです。成功・失敗ともAPI応答は `Cache-Control: no-store` です。

## 呼び出し例

以下の環境変数は利用者が設定したものを使用します。

```sh
curl -H "Authorization: Bearer $CHRONOLOFT_EXTERNAL_API_TOKEN" \
  'http://127.0.0.1:5000/api/external/v1/activities?q=読書'

curl -X POST -H "Authorization: Bearer $CHRONOLOFT_EXTERNAL_API_TOKEN" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: reading-20261201-1' \
  -d '{"activity_id":1}' http://127.0.0.1:5000/api/external/v1/sessions
```

応答の計測 `id` と `revision` を確認し、`POST /sessions/{id}/finish` に `{"revision":1}` を送って終了します。実際の応答のID・revisionを使ってください。

## 個人のDotから接続済みMacで試す

Dotのプロフィールで、このMacがコンピュータとして接続済みであることを確認します。Dotには、クラウド上の作業ではなく、このMacでローカルタスクを起動するよう指定します。そのタスクから `backend/local_activity.py` を実行すると、同じMacのREST APIを使えます。この経路ではMCP SDK、カスタムMCPプラグイン、トンネルは不要です。Dotがローカルタスクを実行できることは[OpenAIの案内](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot)に記載されています。Chronoloftへの実接続は未検証です。

### 本番データを使わない手動試験

リポジトリのルートで次を実行し、ターミナルを開いたままにします。試験サーバーは `127.0.0.1` の空きポートで待ち受けます。読み書きするデータはメモリ内SQLiteの試験用「読書」「腕立て」だけです。

```sh
PYTHONPATH=backend backend/venv/bin/python backend/tests/test_local_activity_cli.py --serve
```

試験サーバーを起動する側にはポートで待ち受ける許可が必要です。起動済みなら、Dotのローカルタスクに必要なのは、リポジトリと試験設定ファイルを読めること、CLIを実行できること、表示された `127.0.0.1` の試験ポートへ接続できることです。サーバー起動時の許可はCLIに引き継がれません。CLI自身はポートで待ち受けず、DBファイルへの直接アクセスも不要です。

表示された `test-env.sh` のパスとリポジトリの絶対パスをDotに指定します。Dotには各コマンドを実行するシェルで設定ファイルを読み込ませます。環境変数は別プロセスへ自動で引き継がれないため、ファイルのパスだけを渡します。

1. まず通常の権限で、Dotに `search '腕立て'` と `status` を依頼します。グループが「Dot試験用」の「腕立て」が1件見つかり、試験開始前の計測一覧が空なら接続できています。設定ファイルの読み込みに失敗したら中止します。
2. 起動済みでも接続が制限される場合があります。実行画面で承認を求められたら、対象が試験ポートへの特定のCLIコマンドであることを確認し、その実行だけを承認します。承認できない場合はそこで止めます。HTTP 401が返った場合はAPIには到達しているので、接続権限ではなく試験用トークンの読み込みを確認します。
3. 最小の書き込み試験は、検索結果のIDを使って `record <ID> 15 --key dot-permissions-check` を1回実行し、同じ入力で再送して同じ `id` が返ることを確かめる方法です。書き込みも試験用だと明示して依頼します。必要なら同じサーバーで「読書を開始 → 状態取得 → 終了」も試します。終了には状態取得で得た `id` と `revision` を使います。
4. 最後に `status` が空であることを確認します。試験後にターミナルで Ctrl+C を押すと、メモリ内DBと試験設定ファイルは破棄されます。

ローカルタスクで実行するコマンドの例です。IDと設定ファイルのパスは実際に返された値を使ってください。Dotがコマンドごとに新しいシェルを起動する場合は、その都度設定ファイルを読み込みます。

```sh
cd /path/to/activity-tracker || exit 1
. /tmp/chronoloft-dot-EXAMPLE/test-env.sh || exit 1
backend/venv/bin/python backend/local_activity.py search 'どくしょ'
backend/venv/bin/python backend/local_activity.py start 1 --key dot-reading-1
backend/venv/bin/python backend/local_activity.py status
backend/venv/bin/python backend/local_activity.py finish "$SESSION_ID" --revision "$REVISION"
backend/venv/bin/python backend/local_activity.py search '腕立て'
backend/venv/bin/python backend/local_activity.py record 2 15 --key dot-pushups-1
```

CLIは成功時にJSONを標準出力へ返します。失敗時は標準エラーと終了コードで知らせます。接続先とトークンは、それぞれ `CHRONOLOFT_API_URL` と `CHRONOLOFT_EXTERNAL_API_TOKEN` から受け取ります。通常運用でAPIを使う場合は、バックエンド起動時とCLI実行時に同じ認証情報が必要です。

### Dotでアクティビティ管理を試す

上記の隔離試験サーバーと、その試験専用の設定を使います。接続済みMacのローカルタスクで、次の順に進めます。

1. `groups` と `search '散歩' --include-inactive` を使い、所属先と同名候補を確認します。登録なら `activity-create --name '散歩' --reading 'さんぽ' --group-id <ID> --unit minutes --key <新しいキー>` を実行します。
2. 編集なら `activity <活動ID>` で現在の値と `revision` を取得し、対象と変更内容を確定してから `activity-edit <活動ID> --revision <revision> --name '散歩コース'` を実行します。候補が複数の場合は利用者に選んでもらいます。
3. 削除なら `activity-delete-preview <活動ID>` で対象・件数を利用者に提示します。削除可能で、利用者がその対象を明示的に了承した場合にだけ、別の操作として `activity-delete <活動ID> --confirm <confirmation>` を実行します。削除不可の場合は、必要なら履歴を残す無効化（`activity-edit <活動ID> --revision <revision> --inactive`）を提案し、了承を待ちます。

これらは `backend/venv/bin/python backend/local_activity.py <サブコマンド>` の形式です。既存のMac内ランチャーを使う環境では、管理APIを含む版を別途導入した後、サブコマンドの前に `--mac-profile` を付けると、接続先と認証を既存の設定から取得できます。トークンの値をチャット・コマンド引数へ渡す必要はありません。管理APIを含まない稼働版では、これらの管理コマンドは使えません。

### Dotで保存済み記録の編集・削除を試す

同じ隔離試験サーバーに、`record` で例えば「腕立て15回」を日時とメモを変えて2件用意すると、候補選びも試せます。Dotには次の順でローカルタスクを依頼します。各行は前節と同じCLIのサブコマンドです。

1. `search '腕立て'` でアクティビティIDを確認し、`records --activity-id <活動ID> --from <日時> --to <日時>` で候補を出します。同じ活動に複数の記録があれば、日時・値・メモを利用者に示して選択を待ちます。
2. `record-detail <記録ID>` で詳細と更新番号を読み、`record-edit <記録ID> --revision <revision> --value 20 --memo '訂正'` で対象だけを直します。
3. `record-delete-preview <記録ID>` で対象と集計・計測への影響を提示します。利用者の明示的な了承後に `record-delete <記録ID> --confirm <confirmation>` を実行します。残す予定のもう1件を詳細取得し、変更されていないことを確かめます。

### Macとアプリの稼働条件

- Dotのローカルタスクには、Macが起きてオンラインであり、ChatGPTデスクトップアプリが起動している必要があります。Macのスリープ、オフライン、ChatGPTアプリの終了中はローカル操作ができません。画面の消灯とMac本体のスリープは別の設定です。 [Dotのローカルアクセス](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot) · [Macのスリープ設定](https://support.apple.com/ja-jp/guide/mac-help/mchle41a6ccd/mac)
- APIにはChronoloftのバックエンドも必要です。配布アプリは赤い閉じるボタンでウィンドウを閉じても常駐します。メニューや⌘Qでアプリを終了した場合、または開発バックエンドを停止した場合は、再起動までAPIを使えません。 [Chronoloftの使い方](usage.md)
- 通常のDBに保存済みの計測はバックエンド停止後も残ります。終了日時を省略して再開後に終了すると、保存済みの開始時刻から終了要求までが計測に含まれます。実際の終了時刻が分かっている場合は `--ended-at` で指定できます。手動試験のメモリ内DBはサーバー停止時に消えます。

## 任意のMCPアダプター

`backend/mcp_adapter.py` はstdio専用の薄い中継です。HTTP待受を作らず、DBには直接接続しません。公式Python SDKのv1系を別途導入します（[公式v1ドキュメント](https://py.sdk.modelcontextprotocol.io/v1/)）。SDK 1.30.0で検証しています。アプリ本体の依存関係とは分離しています。

```sh
backend/venv/bin/python -m pip install -r backend/requirements-mcp.txt
backend/venv/bin/python backend/mcp_adapter.py
```

MCPクライアントのプロセス環境に、バックエンドと同じ `CHRONOLOFT_EXTERNAL_API_TOKEN` を渡します。接続先を変える場合は `CHRONOLOFT_API_URL` に `http://127.0.0.1:<実際のポート>` を指定します。既定は `http://127.0.0.1:5000` です。ローカルHTTP以外のURL、プロキシ、HTTPリダイレクトへの認証情報の転送を拒否します。

提供ツール: `search_activities`、`get_active_sessions`、`start_activity`、`finish_activity`、`create_record`。開始・直接記録の `idempotency_key` は呼び出し側で用意して再送時にも保持します。予約と長時間確認、アクティビティ・記録の管理にはローカルCLIを使います。

ChatGPTのカスタムMCPプラグインは、[Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)でこのstdioアダプターへ接続できる構成です。カスタムMCP経由の書き込みには[対応するプランと権限](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)が必要です。ここではローカルMCPクライアントからの接続までを検証しています。

## Museで外部公開を避ける候補

[Muse Home Link](https://gadgets.muse.ai/home-link)は、Museから宅内HTTP APIに到達する経路です。公式案内では米国の対象加入者向けです。Chronoloftで使うには、同じMac上に専用の認証付き中継を追加して宅内からの要求を受ける必要があります。既存APIは同じMacからの接続に限ります。

[MuseのLinux Device SDK](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/linux/README.md)でRaspberry PiなどをMuseに登録し、固定したChronoloft操作を機器のコマンドとして定義する方法も候補です。対応するLinux機器とSDKトークン、Museへの登録、Mac上の認証付き中継が要ります。Home LinkとSDKのどちらもChronoloftとの実接続は未検証です。

## 検証

```sh
npm run test:backend
# ローカルCLIだけを検証する場合は、リポジトリのルートから実行
PYTHONPATH=backend backend/venv/bin/python backend/tests/test_local_activity_cli.py -v
# SDKも検証する場合は、任意依存を導入したPython環境で実行
cd backend
venv/bin/python -m unittest discover -s tests -p 'test_mcp_adapter.py' -v
```

テストはメモリ内DBを使用し、通常DBへの接近とDiscord実通信を禁止します。任意SDKがない環境ではMCPツール登録テストだけをスキップします。
