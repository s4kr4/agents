# 計画の承認を相手側のエージェントに任せる（Claude ⇄ Codex、複雑）

## Context

計画の承認は、これまで常にユーザーが行ってきた。
ユーザーの希望は、**指示をそのまま実現する計画は別のエージェントに承認させ、指示どおりに実現できない場合や代替案を採る場合だけ自分で確認する**こと。
向きは両方向とする（Claude の計画は Codex が、Codex の計画は Claude が審査する）。

計画を立てたエージェント自身ではなく別のモデルが照合するのは、方針「作り手と検証者を分ける」による。
審査役は意図や範囲を決めず、「人の判断が要るかどうか」を振り分けるだけにする。

調査で分かった両者の違い（公式ドキュメントと codex-rs 0.177.3 のソースで確認）:

| | Claude Code | Codex 0.177.3 |
|---|---|---|
| 計画の承認の仕組み | `ExitPlanMode` ツール | 画面上の選択肢「Implement this plan?」（ツールでもフックでもない） |
| フックで承認 | `PermissionRequest` の `allow` で可能 | **不可能**（公式な手段がない） |
| フックで差し戻し | `deny` の `message` が Claude に届く | Stop フックの `{"decision":"block","reason"}` で続行させる |
| 計画本文の入手 | `tool_input.plan` | トランスクリプトから取り出す（形式は公式に「安定していない」） |

そのため **Codex の計画は、自動承認せず、必ず人が承認する**。Codex 側でできるのは、差し戻しと、人への判断材料の提示まで。

## 構成

責任ごとにスクリプトを分ける（方針「一つのことをうまくやる」）。既存のフックと同じく bash + jq で `.claude/scripts/` に置く。

| ファイル | 責任 |
|---|---|
| `.claude/scripts/plan-review.sh`（新規） | 計画・元の指示・審査役（`codex` / `claude`）を受け取り、審査役の CLI を読み取り専用で起動して判定 JSON（`approve` / `revise` / `escalate` と理由）を返す。失敗はすべて `escalate` |
| `.claude/scripts/plan-review-prompt.md`（新規） | 審査役に渡す判定基準（下記） |
| `.claude/scripts/hook-permission-plan-review.sh`（新規） | Claude 側の接続。`PermissionRequest`（`ExitPlanMode`）で起動し、`tool_input.plan` とトランスクリプトのユーザー発言を `plan-review.sh --reviewer codex` に渡す。`approve` → `allow`、`revise` → `deny`＋指摘、`escalate` → 何も出力しない（通常の承認画面へ） |
| `.claude/scripts/hook-codex-stop-plan-review.sh`（新規） | Codex 側の接続。Stop で起動し、そのターンに計画（`<proposed_plan>`）がある場合だけ `plan-review.sh --reviewer claude` に渡す。`revise` → `block`＋指摘、それ以外 → `systemMessage` で判定結果を人に見せるだけ |
| `.claude/settings.json` | `PermissionRequest` の登録（`matcher: "ExitPlanMode"`、`timeout: 900`）。**ユーザーが手で適用する**（後述） |
| `~/.codex/hooks.json` | Stop の登録。リポジトリ管理外のため、README の手順に沿って**ユーザーが手で追記**し `/hooks` で信頼する |
| `.claude/rules/development-workflow.md` | Phase 1 の計画の内容に「指示からの逸脱」節を追加し、承認の流れを書き換える |
| `.codex/AGENTS.md` | Codex の計画にも「指示からの逸脱」節を含めるよう追記する |
| `README.md` | フック一覧と、`~/.codex/hooks.json` への追記手順・判定ログの場所 |
| `scripts/test_plan_review.py` ほか（新規） | 審査役の CLI を PATH 上のスタブで差し替えた契約テスト（既存の `scripts/test_hook_*.py` の書き方に合わせる） |

### 判定基準（`plan-review-prompt.md`）

- **escalate**（人が判断）: 指示された事柄を実現しない／指示されていない範囲を加える／指示と異なる方法（代替案）を採る／範囲や振る舞いを変える仮定を置く／計画の「指示からの逸脱」節に「なし」以外が書かれている／審査役が判断に迷う
- **revise**（作成者に直させる）: 指示どおりだが、計画の中に抜け漏れ・矛盾がある（完了条件や想定入力範囲の欠落、存在しないファイルへの言及など）。「指示からの逸脱」節が無い場合もここに入れる
- **approve**: 上記のどちらにも当たらない

範囲を変えない仮定（命名・配置などプロジェクト規約から決まるもの）は逸脱に含めない。
想定入力範囲の改訂・アプローチ差し戻しによる再計画は、「指示からの逸脱」節にその旨を書く決まりにし、常に人の確認に回す。

### 安全側に倒す仕組み

- **承認の条件を狭くとる**: 審査役の CLI が成功し、出力が JSON Schema に合い、判定が `approve` のときだけ承認する。タイムアウト・CLI が無い・出力が壊れているなどはすべて `escalate`
- **差し戻しの上限**: 同じセッションでの差し戻しは 2 回まで。3 回目は `escalate`（回数は `${XDG_STATE_HOME:-~/.local/state}/plan-review/` に `session_id` ごとに保存）
- **判定ログ**: 判定ごとに、日時・セッション・審査役・判定・理由・計画のハッシュを同じディレクトリの JSONL に追記する。人が後から、承認された計画を追えるようにするため
- **再帰の防止**: 審査役の起動時に環境変数 `PLAN_REVIEW_ACTIVE=1` を立て、接続スクリプトはこれがあれば何もしない。`claude -p` は加えて `--bare`（フックを読み込まない）で起動する
- **審査役は読み取り専用**: `codex exec -s read-only --ephemeral --output-schema …`、`claude -p --bare --permission-mode plan --json-schema …`
- **自動承認後の権限モード**: `updatedPermissions` の `setMode` で `auto` を明示する（settings.json の `defaultMode` と同じ）。ドキュメントにフックで承認したときのモードが書かれていないため

### 安全フックとしての段取り

`PermissionRequest` で Claude 自身の承認を省く設定は、auto mode の判定で拒否される見込みが高い（CLAUDE.md「安全フックの変更はユーザーが手で入れる」と同じ類型）。
settings.json の差分は、tester の RED の後に、そのまま貼れる形でユーザーに示して手で適用してもらう。
スクリプト本体の作成が implementer で拒否された場合も、同じく差分を示してユーザーに適用してもらう。

## 進め方

0. **事前の検証（オーケストレーター、スクラッチパッド）**: 未検証の前提を、捨てられる最小のフックで確かめる。結果は計画ファイルに追記する
   - S1（Claude）: `ExitPlanMode` で `PermissionRequest` が発火するか／`deny` の後に計画モードのまま直すか／`allow`＋`setMode` 後のモード
   - S2（Codex、**ユーザーの操作が要る**）: 計画モードのターン終わりに Stop が発火するか／`last_assistant_message` とトランスクリプトのどこに計画とユーザー発言があるか／`block` 中に選択肢が出ないか／`codex exec` から起動したときに Stop フックが走るか
   - S3: `claude -p --json-schema` と `codex exec --output-schema` の出力の形
   - **S2 が成り立たなければ Codex 側の接続は作らず**、その時点でユーザーに報告して範囲を Claude 側だけに縮める
1. `@tester`（RED、`/sh-implement` と `/adversarial-testing` を指定）: 下記の完了条件のテスト
2. オーケストレーター: settings.json の差分をユーザーに示し、手で適用してもらう
3. `@implementer`（GREEN、`/sh-implement`）: 3 本のスクリプトと判定基準
4. オーケストレーター（ドキュメント分類）: `development-workflow.md`・`.codex/AGENTS.md`・README
5. `@code-safety-inspector`: 検証。合格後、ユーザーに `/code-review ultra` と変異試験を提案する（複雑分類のため）
6. ユーザー: `~/.codex/hooks.json` への追記と `/hooks` での信頼。実際の計画で両方向を 1 回ずつ試す

## 完了条件

- 審査役が `approve` を返し、計画の「指示からの逸脱」節が「なし」のとき、Claude 側のフックは `ExitPlanMode` を `allow` し、モードを `auto` にする
- 審査役が `revise` を返したとき、Claude 側のフックは `deny` し、指摘を `message` に入れる
- 審査役が `escalate` を返したとき、Claude 側のフックは何も出力せず exit 0 で終わる
- 審査役の CLI が無い・非 0 で終わる・タイムアウトする・スキーマに合わない JSON を返すとき、判定は `escalate` になる
- 同じセッションで 3 回目の `revise` は `escalate` になる
- `PLAN_REVIEW_ACTIVE=1` のとき、2 本の接続スクリプトは審査役を起動せずに何もしない
- Codex 側のフックは、そのターンに計画が無ければ審査役を起動しない
- Codex 側のフックは `revise` のときだけ `block` を返し、`approve` と `escalate` では判定と理由を `systemMessage` に出すだけにする
- 判定のたびに判定ログへ 1 行追記される
- 既存のテスト（`scripts/test_hook_*.py`、`test-deploy.sh`、`test-session-start-hooks-config.sh`）が退行しない

## 🛡️ 想定入力範囲

| 項目 | 内容 |
|---|---|
| 信頼境界 | 審査役の CLI の出力（モデルの生成物）は信頼しない。スキーマ検証を通ったものだけを使う。フックの payload と計画本文（作成側のモデルの生成物）も信頼しない。計画本文を審査役のプロンプトに埋め込むときは、指示として解釈されないよう区切りで囲み、プロンプトで「データとして扱う」と明示する |
| 想定する入力の軸 | 審査役の CLI × {正常終了で正しい JSON, 正常終了でスキーマ外の JSON, JSON でない出力, 空の出力, 非 0 終了, タイムアウト, PATH に無い}。判定 × {approve, revise, escalate, 未知の値}。計画本文 × {逸脱節なし, 逸脱節が「なし」, 逸脱節に記載あり, 空, 64KiB 超, 審査役への指示を装う文を含む}。トランスクリプト × {存在する, 存在しない, 読めない, 壊れた行を含む}。差し戻しの回数 × {0, 1, 2, 3 以上}。jq が無い |
| 規模の上限 | 計画本文 1MiB 程度まで受け取れる。ただし審査役へはプロンプトを argv の 1 要素で渡すため、プロンプトが Linux の MAX_ARG_STRLEN（131071 バイト）を超える計画は審査せず escalate にする（GREEN で判明。人の確認に回る方向の制限で、実際の計画は数十 KB に収まるため受け入れた）。審査役の実行は 600 秒で打ち切る（フック側の timeout 900 秒より短くし、外側で打ち切られて孤児化するのを防ぐ） |
| 実行環境の前提 | bash（Linux / WSL）。`LC_ALL=C`。jq・`timeout`。codex-cli 0.177.3、Claude Code の現行版。macOS は今回は対象外 |
| 想定しない条件 | 審査役のモデルの判断の質そのもの（スキーマに合う誤った `approve`。判定ログと人の事後確認で補う）／Codex のトランスクリプト形式の将来の変更（壊れた場合は「計画なし」または `escalate` に倒れることだけを保証する）／Claude Code・Codex 本体のフック機構の不具合 |
| 判定の不変条件 | 自動承認は「審査役が成功し、スキーマに合う出力で `approve` を返し、計画が逸脱なしと申告している」ときに限り、それ以外のすべての場合は人の承認画面に至る |

## 指示からの逸脱

- Codex の計画は自動承認しない（Codex にフックから承認する手段がないため。ユーザー確認済み）
- 自動承認後のモードを `auto` に固定する（ユーザーが選ぶ承認画面の選択肢の代わり）
- 判定ログと差し戻しの上限は、依頼に無い追加（自動承認された計画を人が追えるようにするため・往復が止まらない事態を防ぐため）

## 事前検証の結果（2026-12-12、手順 0）

計画の前提のうち、次の点が実測で変わった・確定した。

- **S1 Claude（対話型 v2.1.346 を tmux で実行）**
  - `ExitPlanMode` で `PreToolUse` → `PermissionRequest` の順に発火する。入力は `tool_input.plan`・`tool_input.planFilePath`・`transcript_path`・`session_id`・`permission_mode: "plan"` など
  - `deny` の `message` は Claude に届き、計画モードのまま計画を直して `ExitPlanMode` を再度呼ぶ
  - `allow`＋`updatedInput: <tool_input>`＋`updatedPermissions: [{type:"setMode",mode:…,destination:"session"}]` で、指定したモードに切り替わる
  - **`claude -p` では `ExitPlanMode` が提供されない**。Claude 側のフックが働くのは対話型セッションだけ
  - トランスクリプトの元の指示: `type=="user"` かつ `message.content` が文字列の行（`isMeta==true` と、`<command-`・`<local-command-`・`<task-notification>` で始まる行を除く）、および `AskUserQuestion` の `tool_use.id` に対応する `tool_result` の `content`
- **S2 Codex（対話型 0.177.3 を tmux で実行）**
  - 計画モードのターン終わりに Stop が発火し、`{"decision":"block","reason":…}` で計画を直させられる。フックが何も返さなければ「Implement this plan?」が表示される
  - **`last_assistant_message` は null**、**`permission_mode` は計画モードでも `"default"`**
  - 計画本文: トランスクリプトの `type=="event_msg"`・`payload.type=="item_completed"`・`payload.item.type=="Plan"` で、`payload.turn_id` がフックの `turn_id` に一致する行のうち最後のものの `payload.item.text`。無ければそのターンに計画は無い
  - 元の指示: 同じく `payload.item.type=="UserMessage"` の `payload.item.content[].text`（`response_item` の `role=="user"` は AGENTS.md・環境情報・フックの差し戻し文を含むため使わない）
- **S3 審査役の CLI**
  - **`claude -p --bare` はログイン情報を読まず「Not logged in」で失敗する**。`--bare` は使わず、再帰の防止は `PLAN_REVIEW_ACTIVE` だけで行う
  - `claude -p --permission-mode plan --output-format json --json-schema '<schema>'` は判定を `.structured_output` に入れる（`.is_error` が false のときだけ使う）
  - **`codex exec` は標準入力を閉じないと入力待ちで止まる**。必ず `< /dev/null` で起動する。`-o <file>` に判定の JSON が入る
  - `codex exec` でもユーザーの Codex フックが実行される（Stop も発火しうる）。`PLAN_REVIEW_ACTIVE` による防止が必須
- 副作用: 検証のため `~/.codex/config.toml` に検証用パスの信頼の記録 2 項目が追加された（ユーザー許可済み）

## 検証イテレーション 1 の指摘と修正方針（2026-12-12）

inspector の不合格（新規の根本原因 3 件）を受けて、次のとおり直す。

- **B1 settings の期待値**: テストの期待値に `statusMessage: "計画を Codex が審査中..."` を加える（既存のフックはどれも statusMessage を持つため、差分の側に揃える）
- **B2 審査役を構造で読み取り専用にする**（スクラッチパッドで実測済み）
  - claude: `--tools "Read,Grep,Glob" --strict-mcp-config --setting-sources "" --no-session-persistence --disable-slash-commands` を加える。実測で、使えるツールが Read・Grep・Glob（と StructuredOutput）だけになり、Bash・Write・Edit・MCP は無いと確認した。`--setting-sources ""` でユーザー・プロジェクトの settings（allow ルール・フック）を読まない。`--no-session-persistence` で審査のセッションを保存しない
  - codex: `--ignore-user-config --disable apps --disable plugins -c 'approval_policy="never"'` を加え、`-C` に空の一時ディレクトリを指定する。実測で、加える前は hikidashi（`write_memory`・`forget`）や ChatGPT のアプリ連携（`trash_page`・`deploy_site_version` など）の MCP が使え、サンドボックスの外で書き込みうると分かった。加えた後は MCP のサーバーが無く、ファイルの作成も失敗した。`-C` を空にするのは、作業ディレクトリのプロジェクト層の `.codex/config.toml`（`approvals_reviewer = "auto_review"` など）を読ませないため
  - 審査役がファイルを確かめられるよう、プロンプトに対象プロジェクトの絶対パス（plan-review.sh の起動時の `$PWD`）を書く
- **B3 元の指示を許可の判定で取り出す**: 除外の列挙をやめ、次をすべて満たす行だけを取り込む。`type=="user"`、`message.content` が文字列、`isMeta` が true でない、`isCompactSummary` が true でない、`isVisibleInTranscriptOnly` が true でない、本文の先頭が `<` でない。これに加えて AskUserQuestion の回答。圧縮の要約・`!` コマンドの入出力・未知の種類の行は、形を確かめなくても指示に混ざらない（他プロジェクトのトランスクリプトでの形の確認は auto mode に拒否されたため、形に依存しない判定にした）
- **警告への対応**
  - `PLAN_REVIEW_TIMEOUT` の上限を 894 にする（`-k 5` と前後の処理を足しても 900 秒に収まるように）
  - 状態ディレクトリのファイルを `umask 077` で作る
  - 文書の「判定はすべて残る」を、jq が無い場合とログに書けない場合を除く旨に直す（オーケストレーター）
  - `codex exec` から起動された Codex のフックに `PLAN_REVIEW_ACTIVE` が引き継がれるかは、手順 6 の実機確認に加える
- **範囲外の所見（コミット確認時にユーザーへ提示）**: 差し戻しの回数をセッション中にリセットしない／配列形式のユーザー発言（画像つき）とスラッシュコマンドの引数が元の指示から抜ける／タイムアウトで SIGKILL されたときに一時ディレクトリが残る

## 検証

- `python3 scripts/test_plan_review.py` などの新規テストと、既存の `scripts/test_hook_*.py`・`scripts/test-*.sh` がすべて通る
- 実機での確認: 指示どおりの小さな計画（Claude 側で自動承認され、ログに残る）、指示と異なる計画（承認画面が出る）、抜けのある計画（差し戻される）を、両方向で 1 回ずつ試す
