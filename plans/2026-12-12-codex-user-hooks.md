# Codex のユーザーフックをリポジトリで管理し、~/.codex/hooks.json をリンクにする（中程度）

## Context

`~/.codex/hooks.json` はリポジトリの外で手作業で管理しており、計画審査の Stop フックも README の手順で手で追記した。
Claude 側の `settings.json` と同じく、リポジトリで管理して `make deploy` でリンクする形にしたい（ユーザーの依頼）。

ただし、リポジトリの `.codex/hooks.json` という名前は使えない。
Codex は設定フォルダの `hooks.json` だけを読む（codex-rs 0.177.3 `hooks/src/engine/discovery.rs` の `load_hooks_json`）ため、このリポジトリで Codex を開くとプロジェクト層としても読まれ、同じフックが二重に動く。
別の名前で置けばプロジェクト層には読まれない。

フックのコマンドは `$SHELL -lc` で実行される（`hooks/src/engine/command_runner.rs` の `build_command`）ため、`~` が展開される。
Claude の settings.json と同じく `~/.agents/...` で書ける。

## 変更内容

| ファイル | 変更 |
| --- | --- |
| `.codex/user-hooks.json`（新規） | Codex のユーザー層のフック定義。中身は下記の 3 件 |
| `scripts/deploy.sh` | Codex の配置に `link_file "$AGENTSPATH/.codex/user-hooks.json" "$HOME/.codex/hooks.json"` を加える。既存の `link_file` が、実体のファイルを `hooks.json.backup` に退避してからリンクを作る |
| `scripts/test-deploy.sh` | 上記の配置のテスト |
| `scripts/test-session-start-hooks-config.sh` | `.codex/user-hooks.json` の内容の検査を加える。`.codex/hooks.json` が無いことの検査は残す |
| `README.md` | 「作業方針の自動注入」と「計画の相互審査」の Codex の手順を、手動追記から「リポジトリの `.codex/user-hooks.json` を `make deploy` でリンクする」に書き換える |

`.codex/user-hooks.json` の中身（`hooks` の下にイベントごとの配列）:

- `SessionStart`: herdr（`bash '/home/s4kr4/.codex/herdr-agent-state.sh' session`、timeout 10。現行のまま。Claude の settings.json の herdr と同じく端末固有の絶対パス）
- `SessionStart`: 作業方針の注入（matcher `^(startup|clear|compact)$`、command `~/.agents/.claude/scripts/hook-session-start-philosophy.sh`、timeout 10、statusMessage「作業方針を読み込み中...」。README の手順にあったもの。ユーザーの選択で加える）
- `Stop`: 計画審査（command `~/.agents/.claude/scripts/hook-codex-stop-plan-review.sh`、timeout 900、statusMessage「計画を Claude が審査中...」。現行は絶対パスなので `~` に揃える）

### ユーザーが作った `.codex/hooks.json` の扱い

ユーザーが作った未追跡の `.codex/hooks.json`（中身は `~/.codex/hooks.json` と同じ、herdr と計画審査の正しい定義）は、今回の `.codex/user-hooks.json` に置き換わる。
このファイルはプロジェクト層としても読まれるため、置いたままだとこのリポジトリで Codex を開いたときにフックが二重に動く（検証で判明。2026-12-12）。
規則どおり削除せず、`.codex/hooks.json.bak` にリネームする（プロジェクト層は `hooks.json` しか読まないため、`.bak` は読まれない）。
これはこの計画の承認をもってユーザーの確認とする。

### 配置の実行

実装と検証の後、オーケストレーターが `scripts/deploy.sh` を実行してリンクを作る（ユーザーの依頼「シンボリックリンクにして」による）。
既存の `~/.codex/hooks.json` は `~/.codex/hooks.json.backup` に退避される。
フックの定義が変わる（philosophy の追加、Stop のパスの書き方）ため、ユーザーが Codex の `/hooks` で信頼し直す。

### 段取り

1. `@tester`（RED、`/sh-implement`）: `test-deploy.sh` と `test-session-start-hooks-config.sh` に追加
2. `@implementer`（GREEN、`/sh-implement`）: `deploy.sh` の 1 行と `.codex/user-hooks.json`
3. オーケストレーター（ドキュメント）: README
4. `@code-safety-inspector`: 検証
5. ユーザーにコミットを確認 → `.codex/hooks.json` のリネーム → `deploy.sh` の実行 → ユーザーが `/hooks` で信頼

## 完了条件

- `deploy.sh` を実行すると、`~/.codex/hooks.json` がリポジトリの `.codex/user-hooks.json` を指すシンボリックリンクになる
- `~/.codex/hooks.json` が実体のファイルなら、`~/.codex/hooks.json.backup` に退避してからリンクを作る
- `deploy.sh` を 2 回続けて実行しても、リンクは壊れず、退避が重ならない（既存の `link_file` の冪等性）
- `.codex/user-hooks.json` は正しい JSON で、`hooks.SessionStart` に herdr と作業方針の 2 件、`hooks.Stop` に計画審査の 1 件がある
- `.codex/user-hooks.json` の command が指すリポジトリのスクリプトは、実行権限付きで実在する
- リポジトリに `.codex/hooks.json` は無い（既存の検査を維持）
- 既存のテスト（`test-deploy.sh`・`test-session-start-hooks-config.sh` の既存分・plan-review の 3 本）が退行しない

## 🛡️ 想定入力範囲

| 項目 | 内容 |
| --- | --- |
| 信頼境界 | `~/.codex/hooks.json` の既存の状態（ユーザーの環境）は信頼しない |
| 想定する入力の軸 | `~/.codex/hooks.json` × {存在しない, 実体のファイル, 正しいリンク, 別の場所を指すリンク, 壊れたリンク}。`~/.codex` × {存在しない, ある} |
| 規模の上限 | ファイル 1 件 |
| 実行環境の前提 | bash（Linux / WSL / macOS）。既存の `deploy.sh` と同じ |
| 想定しない条件 | `~/.codex/hooks.json` がディレクトリの場合（既存の `link_file` の扱いのまま）／Windows の `deploy-skills.ps1`（今回は対象外。Codex のフックは bash 前提のため）／`hooks.json.backup` が既にある場合の上書き（既存の `link_file` の扱いのまま） |
| 判定の不変条件 | 配置後、`~/.codex/hooks.json` はリポジトリの `.codex/user-hooks.json` を指すリンクで、配置前にあった実体のファイルの内容は `hooks.json.backup` に残っている |

## 指示からの逸脱

- 作業方針（philosophy）の注入フックを Codex に加える（ユーザーが選択済み）
- リポジトリでのファイル名を `.codex/hooks.json` ではなく `.codex/user-hooks.json` にする（プロジェクト層での二重読み込みを避けるため）
- 計画審査の Stop のパスを絶対パスから `~/.agents/...` に変える（端末をまたいで使えるようにするため。信頼のし直しが要る）
- ユーザーが作った `.codex/hooks.json` を `.codex/hooks.json.bak` にリネームする

## 検証

- `scripts/test-deploy.sh`、`scripts/test-session-start-hooks-config.sh`、plan-review の 3 本の unittest がすべて通る
- 配置後、`readlink ~/.codex/hooks.json` がリポジトリの `.codex/user-hooks.json` を指し、`~/.codex/hooks.json.backup` が配置前の内容と一致する
- Codex を起動し、`/hooks` に SessionStart 2 件と Stop 1 件が出ること（信頼はユーザー）
