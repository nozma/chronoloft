# Chronoloft

Discordへのステータス表示機能を備えた、個人利用向けのアクティビティ記録ツールです。

- アクティビティの記録とストップウォッチによる時間計測
- 計測中のアクティビティをDiscordに表示
- 同じLANのスマートフォンや別PCからの記録・計測操作

## 対応環境

macOS 27以降のApple Silicon搭載Macで利用できます。

## 使い方

起動・終了、LAN接続、ストップウォッチ、アプリの更新については[使い方](docs/usage.md)を参照してください。

## 外部AI連携API（ローカル・任意有効化）

アクティビティの検索、計測開始・終了、状態取得、直接記録作成と、任意のstdio MCPアダプターを用意しています。既定では無効です。認証・日時・再送の扱いと利用手順は [外部AI連携API仕様](docs/external-activity-api.md) を参照してください。

## ライセンス

ソースコードは[MIT License](LICENSE)で公開しています。
依存ライブラリのライセンス一覧は、自動生成の
`third_party_licenses_node.json` と `third_party_licenses_python.json` に同梱しています。
