# スキル改善用の Stop フック 2 本を廃止する

## Context

スキル改善の材料を集める Stop フックが 2 本ある。

- `hook-stop-skill-feedback.sh`: 本人の発言を正規表現（「直して」「おかしい」「fix」等）で判定し、feedback ファイルを自動で作る。あわせて `usage.jsonl` にスキルの使用を記録する
- `hook-stop-insight-logger.sh`: 応答の Insight ブロックを `insights.jsonl` に記録する

どちらも消費するのは `/skill-improve` だけで、実際には役に立っていない。

- 自動収集の feedback 47 件のうち、実際の不満と読めるのは 1 件だけ。残りは誤検出で、`/skill-improve` のたびに手で振り分けている
- 改善に使われているのは orchestrator 由来（109 件）。その記録イベントには「ユーザーからの訂正・やり直し指示」がすでにある
- `usage.jsonl`・`insights.jsonl` は、2026-11-29 の `/skill-improve` で読まれなかった。どちらも transcript から作った派生データで、必要になれば `~/.claude/projects/*/*.jsonl` から数え直せる
- 自動収集の連番が `processed/` へ移したファイルと衝突しうる

ユーザーの判断（2026-11-29）: 記録ごとやめる。廃止後のフィードバックの入口は、オーケストレーターモード・手動の `/skill-feedback`・hikidashi からの昇格の 3 つ。

## 完了条件

設定（`@tester` が期待値を更新 → オーケストレーターが値を変更。軽微）:

1. `.claude/settings.json` に `Stop` フックの登録が無く、`scripts/test-session-start-hooks-config.sh` は Stop フックが登録されていないことを確かめる。
2. 他のフック（PreToolUse・PostToolUse・SessionStart）の登録は変わらず、`scripts/test-session-start-hooks-config.sh` は変更前と同じくそれらを確かめる。

ファイルの廃止（オーケストレーター。`git rm`）:

3. `.claude/scripts/hook-stop-skill-feedback.sh`・`.claude/scripts/hook-stop-insight-logger.sh` と、そのテスト `scripts/test_hook_stop_skill_feedback.py`・`scripts/test_hook_stop_insight_logger.py` がリポジトリに無い。

文書（オーケストレーターが直接編集）:

4. skill-feedback の SKILL.md に自動収集モードと Stop フックの記述が無く、description は手動モードとオーケストレーターモードを説明している。
5. skill-feedback の手動モードで作るファイルは、frontmatter に `has_signals: true` を持つ。
6. skill-feedback の連番は、`feedback/` と `feedback/processed/` にある同じ日付のファイルの連番の最大値 + 1 で決める。
7. skill-improve の SKILL.md に、`auto_generated` ファイル・正規表現の誤検出・tracker（`usage.jsonl`・`insights.jsonl`）を読む手順が無い。
8. 2 本のフック・`usage.jsonl`・`insights.jsonl`・`feedback.jsonl`・「自動収集」を参照する記述が、`.claude/`・`.codex/`・README・CLAUDE.md に残っていない（`plans/` と、実行時データの `_tracker` を保護する処理は除く）。

## 🛡️ 想定入力範囲

| 項目             | 内容 |
| ---------------- | ---- |
| 信頼境界         | settings.json は自分たちが書く設定。テストは既存の jq による検査の形を使う |
| 想定する入力の軸 | settings.json の hooks の各イベント（PreToolUse・PostToolUse・SessionStart・Stop）の有無と内容 |
| 規模の上限       | 既存テストの範囲 |
| 実行環境の前提   | 既存テストと同じ（bash・jq） |
| 想定しない条件   | 各端末の `~/.claude/skills/_tracker/` に残る既存データの移行・削除（触らない。読む処理が無くなるだけで影響が無いため） |
| 判定の不変条件   | settings.json に登録されているフックは、PreToolUse・PostToolUse・SessionStart の既存のものだけである |

## 除外範囲

- `~/.claude/skills/_tracker/` の既存データと、`_tracker` を同期・デプロイ・境界チェックから守る既存の処理（`scripts/deploy.sh`・`scripts/sync-claude-codex-skills.sh`・`scripts/check-skill-sync.sh`・`hook-pre-boundary.sh`・`.gitignore`）は変えない。他の端末にも同じデータが残っているため
- `processed/` の過去のフィードバックファイル
- `plans/` の過去の計画
- `claude-statusline` の FB 件数（別タスク #4 で、frontmatter の `has_signals` を見る形に直す）
- 作業ツリーにある `scripts/test_hook_stop_insight_logger.py` の整理（#5）は、ファイルごと廃止するので破棄する（`git restore` で戻してから `git rm`）

## 進め方

1. `@tester`（/sh-implement）: `scripts/test-session-start-hooks-config.sh` を完了条件 1・2 に合わせて更新する（RED: Stop の登録が残っているので失敗する）
2. オーケストレーター: settings.json から Stop フックの登録を除く（軽微）。2 本のフックとテストを `git rm` する
3. オーケストレーター: skill-feedback・skill-improve の SKILL.md を直し、Codex ミラーを同期する
4. `@code-safety-inspector`: 想定入力範囲で検証する。あわせて完了条件 8 の grep を確かめる

## 検証

- `bash scripts/test-session-start-hooks-config.sh` が通る
- `jq '.hooks | keys' .claude/settings.json` が `["PostToolUse","PreToolUse","SessionStart"]`
- 完了条件 8 の grep（`hook-stop-skill-feedback|hook-stop-insight-logger|usage.jsonl|insights.jsonl|feedback.jsonl|自動収集|auto_generated`）が、除外範囲以外で 0 件
- 他のテストスイート（`scripts/test-*.sh`・`scripts/test_*.py`）が、削除したテスト以外は変更前と同じ結果になる
- ステージした状態で `scripts/check-skill-sync.sh` が exit 0
- 実環境: 変更後のセッションで Stop が走っても、`~/.claude/skills/*/feedback/` と `_tracker/` に新しい書き込みが無い
