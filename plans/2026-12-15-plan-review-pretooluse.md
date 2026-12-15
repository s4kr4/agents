# 計画の審査を PreToolUse に移し、エスカレーションの理由を承認画面に出す（中程度）

## Context

hikidashi-mcp のセッション（2026-12-15）で、Codex は計画を審査してエスカレーションと判定した。
しかしその理由が画面に出なかったため、ユーザーには「審査されずに素通りした」ように見えた。
理由は判定ログ（`decisions.jsonl`）に残るだけだった。

ユーザーの依頼は「エスカレーションのとき Codex の理由を承認画面と一緒に表示する」こと。
当初は PermissionRequest の `systemMessage` で出す案だったが、実機（Claude Code v2.1.347、tmux、2026-12-15）で表示されないことが分かった。

| フックの出力 | 計画の承認画面に表示されるか |
| --- | --- |
| PermissionRequest の `systemMessage` | されない（トランスクリプトにも残らない） |
| PreToolUse の `systemMessage`、`ask` と理由だけ | されない |
| PreToolUse の `ask` と `permissionDecisionReason` に、入力をそのまま返す `updatedInput` を加える | **される**（複数行のまま、`Hook PreToolUse:ExitPlanMode requires confirmation…` の枠の中） |
| PreToolUse の `updatedInput` で計画の本文を書き換える | 反映されない |

PreToolUse が `ask` を返した後も、PermissionRequest のフックは毎回動く（実行時刻の記録で確認）。

## 方針

審査は PreToolUse で行い、PermissionRequest は「審査が承認した計画か」を確かめて自動承認するだけにする。
自動承認とモードの切り替え（`setMode: auto`）は、検証済みの PermissionRequest の経路をそのまま使う。

| 判定 | PreToolUse（新規 `hook-pre-plan-review.sh`） | PermissionRequest（`hook-permission-plan-review.sh` を書き換え） |
| --- | --- | --- |
| approve | 承認の記録を書き、何も出力しない | 記録があれば消費して allow + setMode auto |
| revise | `permissionDecision: deny` と理由（Claude に届き、計画を直させる） | （呼ばれない） |
| escalate | `ask` と理由と `updatedInput`（= tool_input）。理由が承認画面に出る | 記録が無いので何も出力しない（通常の承認画面） |
| 失敗・使えない入力 | 何も出力しない | 記録が無いので何も出力しない |

### 承認の記録

- 置き場所: `<状態ディレクトリ>/approvals/<sha256(session_id)>`（状態ディレクトリは plan-review.sh と同じ。`umask 077`）
- 中身: 承認した計画（`tool_input.plan`）の sha256 の 1 行
- PreToolUse は審査の前に、そのセッションの記録を必ず消す。古い承認が、別の判定になった計画に使われないようにするため
- PermissionRequest は、記録を `mv` で取り出してから（1 回だけ使える）、中身が今の `tool_input.plan` の sha256 と一致するときだけ承認する

### 移すもの

- 元の指示の抽出（トランスクリプトの許可の判定）と plan-review.sh の呼び出しは、`hook-permission-plan-review.sh` から `hook-pre-plan-review.sh` へそのまま移す
- 再帰の防止（`PLAN_REVIEW_ACTIVE`）、`exec 2>/dev/null`、失敗時は何も出さない契約は両方のフックで守る

### 設定

`.claude/settings.json`:
- `PreToolUse` に `{"matcher":"ExitPlanMode","hooks":[{"type":"command","command":"~/.agents/.claude/scripts/hook-pre-plan-review.sh","timeout":900,"statusMessage":"計画を Codex が審査中..."}]}` を追加
- `PermissionRequest` の既存エントリは timeout を 30 にし、statusMessage を外す（審査をしなくなるため）

settings.json の hooks の変更は、前回と同じく、差分を示してユーザーが手で入れる（前回は auto mode で拒否された）。
`"model": "opus"` の行は今回も触らない・コミットしない。

## 変更するファイル

| ファイル | 担当 |
| --- | --- |
| `.claude/scripts/hook-pre-plan-review.sh`（新規） | implementer |
| `.claude/scripts/hook-permission-plan-review.sh`（書き換え） | implementer |
| `scripts/test_hook_pre_plan_review.py`（新規。既存の抽出のテストを移す）、`scripts/test_hook_permission_plan_review.py`（記録の消費のテストに書き換え）、`scripts/plan_review_testlib.py` | tester |
| `scripts/test-session-start-hooks-config.sh`（PreToolUse の ExitPlanMode エントリと、PermissionRequest の新しい期待値） | tester |
| `.claude/settings.json` | ユーザーが手で適用 |
| `README.md`、`.claude/rules/development-workflow.md`（「計画の承認」の表と説明） | オーケストレーター |

`plan-review.sh`（審査の本体）と Codex 側（`hook-codex-stop-plan-review.sh`）は変更しない。

## 完了条件

- 審査役が approve を返すと、PreToolUse は何も出力せず、そのセッションの承認の記録に計画の sha256 を書く
- 承認の記録が今の計画と一致するとき、PermissionRequest は allow・`updatedInput`（= tool_input）・`setMode: auto` を返し、記録を消費する
- 同じ記録で 2 回目の PermissionRequest が来ても承認しない（1 回だけ使える）
- 記録が無い・計画の sha256 が一致しない・記録が読めない・別のセッションの記録のとき、PermissionRequest は何も出力しない
- 審査役が revise を返すと、PreToolUse は `permissionDecision: deny` と、指摘を含む理由を返す
- 審査役が escalate を返すと、PreToolUse は `permissionDecision: ask`、審査の理由を含む `permissionDecisionReason`、tool_input と同じ `updatedInput` を返す
- 審査の前に、そのセッションの古い承認の記録が消える（前の計画が approve、次の計画が escalate のとき、次の PermissionRequest は承認しない）
- payload・トランスクリプト・審査の結果のどれかが使えないとき、PreToolUse は何も出力せず exit 0 で終える。承認の記録は残らない
- `PLAN_REVIEW_ACTIVE` が空でなければ、どちらのフックも何もしない
- どちらのフックも stderr に何も出さず、常に exit 0
- 元の指示の抽出は、移す前と同じ振る舞いをする（既存のテストが新しいフックで通る）
- settings.json の検査: PreToolUse に ExitPlanMode のエントリがちょうど 1 件、PermissionRequest のエントリが新しい期待値どおり

## 🛡️ 想定入力範囲

| 項目 | 内容 |
| --- | --- |
| 信頼境界 | フックの payload（Claude Code が生成するがモデルの出力を含む: tool_input.plan）、トランスクリプト、審査役の出力は信頼しない。承認の記録は自分が書いたもので、状態ディレクトリは 700 |
| 想定する入力の軸 | 判定 × {approve, revise, escalate, 壊れた出力, 審査の失敗}。承認の記録 × {無い, 一致, 不一致, 空, 読めない, 消費済み}。PreToolUse と PermissionRequest の順序 × {Pre→Perm, Pre のみ（Perm が呼ばれない）, Pre→Pre→Perm（計画の再提出）}。session_id × {同じ, 別}。理由の文字 × {改行, 引用符, バックスラッシュ, 非 ASCII} |
| 規模の上限 | 計画のサイズは plan-review.sh の上限（128KiB）のまま。PreToolUse の timeout 900 秒、審査役の打ち切り 600 秒 |
| 実行環境の前提 | 既存のフックと同じ（bash・jq・LC_ALL=C・GNU coreutils） |
| 想定しない条件 | 同じセッションで ExitPlanMode が並行して呼ばれる場合（Claude Code は 1 つずつ呼ぶ）。状態ディレクトリへの他人の書き込み（700 のため） |
| 判定の不変条件 | PermissionRequest が承認するのは、同じセッションの直前の PreToolUse で審査役が approve を返した、その計画と sha256 が一致するときだけで、1 回の審査につき 1 回まで |

## 指示からの逸脱

- 理由の表示方法を、提案した PermissionRequest の `systemMessage` から、PreToolUse の `ask` の理由に変える（実機で `systemMessage` が表示されなかったため）
- そのために審査を PermissionRequest から PreToolUse に移し、2 つのフックの間で承認の記録を受け渡す（変更が数ファイルに広がる）
- revise の差し戻しも PreToolUse の deny に移る（Claude に届く経路は変わらない想定。実機で確かめる）
- settings.json の hooks の変更はユーザーが手で入れる

## 段取り

1. `@tester`（RED、`/py-implement` と `/sh-implement`）
2. ユーザーに settings.json の差分を示し、手で入れてもらう
3. `@implementer`（GREEN）
4. オーケストレーター: README と development-workflow.md
5. `@code-safety-inspector`
6. 実機の確認（tmux、スクラッチパッドの空のフォルダ、審査役は Codex の本物）:
   - escalate になる計画で、理由が承認画面に出る
   - approve になる計画で、承認画面が出ずに auto mode へ進む
   - revise になる計画で、Claude に指摘が届き、計画モードのまま直す
7. ユーザーにコミットを確認

## 検証

- `cd scripts && python3 -m unittest test_plan_review test_hook_pre_plan_review test_hook_permission_plan_review test_hook_codex_stop_plan_review` がすべて通る
- `scripts/test-session-start-hooks-config.sh` がすべて通る
- shellcheck 0
- 段取り 6 の実機の確認

## 結果（2026-12-15）

- 検証: イテレーション 1 で不合格（PreToolUse が payload の検証に落ちると古い承認の記録を消す前に終わり、PermissionRequest が古い記録で承認しうる）。検証を 2 段に分け、記録のパスが決まった時点で記録を消すよう直し、イテレーション 2 で合格
- 実機（Claude Code v2.1.347、審査役は本物の Codex）:
  - approve: 承認画面を出さず「Allowed by PermissionRequest hook」で auto mode に進み、承認の記録は消費された
  - escalate: 承認画面に「計画の審査（Codex）: escalate（人の判断が必要）」と理由が表示された
  - revise: 指摘が Claude に届き（表示は「PreToolUse:ExitPlanMode hook error:」）、計画モードのまま直して出し直した
