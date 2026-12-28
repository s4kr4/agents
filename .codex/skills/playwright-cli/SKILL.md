---
name: playwright-cli
description: ブラウザ操作の自動化、Webページのテスト、Playwrightテストの作成・実行。スクリーンショット取得、フォーム操作、E2Eテストを提供。Use when user says "ブラウザで確認", "スクリーンショット", "E2Eテスト", "playwright", "ブラウザテスト", or "/playwright-cli".
allowed-tools: Bash(playwright-cli:*)
compatibility: Requires Node.js and a global `playwright-cli` install (`npm install -g @playwright/cli@latest`).
---

# playwright-cli によるブラウザ操作

コマンドの一覧は `playwright-cli --help`、個々の引数とオプションは `playwright-cli --help <command>` で確かめる。
ここには、ヘルプでは分からないことだけを書く。コマンドの説明を写すと、CLI の更新で古くなるため。

## 基本の流れ

```bash
playwright-cli -s=work open --browser=chromium http://localhost:3000   # 名前付きセッションで開く
playwright-cli -s=work snapshot                     # 要素の ref（e1, e2, ...）を得る
playwright-cli -s=work fill e3 "user@example.com"
playwright-cli -s=work click e5
playwright-cli -s=work screenshot --filename=after.png
playwright-cli -s=work close                        # 終わったら必ず閉じる
```

- `open` の既定は Google Chrome で、入っていない端末では `Chromium distribution 'chrome' is not found` で失敗する。`--browser=chromium` を付けると、Playwright 用の Chromium を使う
- 要素は snapshot の ref で指す。CSS セレクターと Playwright のロケーター（`"getByRole('button', { name: '送信' })"`）も使える
- ref は画面が変わると無効になる。操作のあとは snapshot を取り直す
- 出力を別のコマンドに渡すときは `--raw` を付け、値だけを得る

## 実行の順序

ほかのコマンドは、`open` でセッションを開いてから実行する。

- **ログイン状態の復元**: `open` → `state-load auth.json` → `goto <url>`。プロファイルは既定でメモリ上にあり、`open` をやり直すと読み込んだ状態が消える
- **トレースの記録**: `open` → `tracing-start` → `goto <url>` → 操作 → `tracing-stop`

`state-save` の出力には認証情報が含まれる。コミットしない。

## この環境での制約

- **`npx` は使わない**: `permissions.deny` の対象。CLI のヘルプや同梱の説明が勧めていても従わない
- **自分でインストール・更新しない**: コマンドが無い場合は、`npm install -g @playwright/cli@latest` の実行をユーザーに頼む
- **`playwright-cli install --skills` を実行しない**: 版が合わないという警告が勧めてくるが、このスキルを上書きするおそれがある
- **Playwright Test（`@playwright/test`）の実行**: プロジェクトの `scripts` に定義されたコマンドを使う
