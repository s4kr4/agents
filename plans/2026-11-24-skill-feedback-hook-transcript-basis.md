# Stop フック（スキルフィードバック）の場所の基準を transcript に固定する

## Context

`.claude/scripts/hook-stop-skill-feedback.sh` の誤検出（スキル本文やサブエージェント報告を不満シグナルとして拾う）を直す作業で、`origin.kind == "human"` のホワイトリスト判定と「シグナルが無ければファイルを作らない」は実装済み・テスト済み（31件 pass）。

ところが検証で、同じ根本原因による不合格が2回続いた（アプローチ差し戻し）。

- 根本原因: スキルの場所に関わる判定（ユーザー導入スキルか・保存先・作成済みか）を、Stop ごとに渡される payload の `cwd` から毎回やり直している。cwd はセッション中に変わる（実 transcript で最大7種類）
- 1周目: 作成済み判定が cwd で変わる → feedback が重複（`_tracker/feedback.jsonl` で修正済み）
- 2周目: スキルの存在確認と保存先が cwd で変わる → プロジェクトにだけあるスキルが、cwd がサブディレクトリの Stop で usage ごと黙って欠落

Claude Code がスキルを読む場所の規則は、起動ディレクトリ＋親をリポジトリのルートまで、入れ子のディレクトリは触れた時点で読む、と複雑（[公式ドキュメント](https://code.claude.com/docs/en/skills)）。フックでこの規則を真似ると、また別の軸で漏れる。

## 方針

**スキルの特定と保存先を、Claude Code 自身が transcript に書いた「`Base directory for this skill: <絶対パス>`」行から決める。** cwd からは決めない。

実データでの確認（直近40日の transcript）:
- Skill ツールの呼び出し 9 回（サブエージェント 2 回を含む）すべてに、`isMeta: true` の行が 1 行付いていた。本文は `Base directory for this skill: /home/.../.claude/skills/<name>` で始まり、`sourceToolUseID` が呼び出しの id と一致する
- スラッシュコマンドで呼んだ場合も同じ行が付く（`sourceToolUseID` は無い）
- 未確認の点: サンプルはすべてグローバルスキルで、プロジェクトスキルの例は無かった

この行は Skill ツール経由とスラッシュコマンド経由を区別しないので、**使われたスキル = Base directory 行があるスキル** という1つの規則にまとめる。

- 振る舞いの変化: 今はスラッシュコマンドで呼んだスキルは記録されていない（Skill の tool_use だけを数えている）。今後はそれも記録する
- 区別する条件を足すより単純なので、こちらを採る（philosophy: avoid-overengineering）

## 完了条件（テストの仕様文にする）

1〜8 は前回の計画から変えない。9 を置き換え、10〜12 を加える。

1. origin.kind が human でない user 行は、不満シグナル・最初のリクエスト・最後のメッセージ・Skill 呼び出し後の応答のどの欄にも使わない
2. human の発言に不満の語が含まれるとき、その発言を不満シグナル欄に入れ、has_signals: true の feedback ファイルを作る
3. 不満シグナルが無いセッションでは feedback ファイルを作らない。応答の有無は判定に使わない
4. シグナルが無くても usage.jsonl に has_signals:false で記録する
5. usage.jsonl の記録は、セッション×スキルにつき1件。has_signals は最初に記録した Stop の値のまま
6. 後の Stop で不満が加われば、その Stop で作る。feedback はセッション×スキルにつき合計1件まで
7. 応答欄には、スキルを読み込んだ行（Base directory 行）より後で最初の human 発言を入れる。連続した呼び出しで同じ発言は1回だけ載せる
8. サブエージェント transcript にも 1 と同じ判定を適用する
9. **（置き換え）** 使われたスキルは、メインとサブエージェントの transcript にある、isMeta の「Base directory for this skill: <dir>」行から決める。Skill ツール経由か、スラッシュコマンド経由かを問わない
10. **（新規）** `<dir>` の末尾が `/.claude/skills/<name>` の形で、`<dir>/SKILL.md` があるときだけ、`<name>` として記録する。それ以外は usage も feedback も記録しない。対象は plugin のスキル・組み込みスキル・SKILL.md の無い場所など
11. **（新規）** feedback ファイルは `<dir>/feedback/` に作る
12. **（新規）** Stop の間に cwd がどう変わっても、記録対象と保存先は変わらない。変わり方は、サブディレクトリへ・同名スキルを持つ別プロジェクトへ・スキルの無いディレクトリへ、のいずれか

## 🛡️ 想定入力範囲

| 項目 | 内容 |
| --- | --- |
| 信頼境界 | transcript の形式（`origin`・`isMeta`・Base directory 行）は Claude Code が生成するもので信頼する。発言・スキル本文の本文は任意の文字列として扱う |
| 想定する入力の軸 | user 行の種類 {human, isMeta 文字列, isMeta の text 配列, origin なし, tool_result, origin.kind が peer}。<br>Base directory 行 {Skill ツール経由（sourceToolUseID あり）, スラッシュコマンド経由（なし）, サブエージェント内}。<br>`<dir>` の形 {`~/.claude/skills/<name>`, `<project>/.claude/skills/<name>`, 入れ子の `<project>/<sub>/.claude/skills/<name>`, `.claude/skills/` で終わらないパス（plugin 等）, SKILL.md が無い}。<br>cwd の変化 {変化なし, サブディレクトリへ, 別プロジェクトへ, スキルの無いディレクトリへ}。<br>Stop の回数 {1, 2以上}。シグナル {なし, 不満のみ, 応答のみ, 両方} |
| 規模の上限 | transcript は数 MB。フック全体で数秒以内 |
| 実行環境の前提 | bash・jq あり（無ければ従来どおり exit 0） |
| 想定しない条件 | 1つ目: Base directory 行を持たない旧形式の transcript。何も記録しないだけで、実害が小さい。<br>2つ目: 同じセッションで、同名の別の場所のスキルを両方使う場合。たとえばルートと入れ子の `deploy`。2件目の記録が落ちるだけで、まれ。<br>3つ目: 不満の語の正規表現そのもの。<br>4つ目: UTF-8 の途中で切れる問題と、`\n` が文字列のまま出る問題（既知）。<br>5つ目: feedback.jsonl より前に作られたファイルとの一時的な重複。<br>6つ目: 並行して走る Stop の競合 |
| 判定の不変条件 | 記録対象のスキルと保存先は、transcript の Base directory 行だけから決まる。feedback の各欄と has_signals は、human の発言だけから決まる。どちらも Stop 時点の cwd には依存しない |

payload の `cwd` は、記録の中身として残すだけにする（usage の `cwd` 欄、feedback の git の文脈）。判定には使わない。

## 進め方（パターン3を Phase 2a から再開。イテレーションは1から数え直す）

1. **RED（@tester）**: `scripts/test_hook_stop_skill_feedback.py` の fixture を作り直し、9〜12 のテストを加える
   - Skill の呼び出しには Base directory 行を付ける。スラッシュコマンド経由の fixture も作る
   - SKILL.md の置き場所は、cwd ではなく Base directory 行のパスで決める
   - 既存の 1〜8 のテストは、新しい fixture の上で保つ
2. **GREEN（@implementer）**: `.claude/scripts/hook-stop-skill-feedback.sh` を書き換える
   - スキルの検出と絞り込み、保存先の決定を、Base directory 行から行う
   - `cwd/.claude/skills` と `HOME/.claude/skills` の存在確認は削除する
   - そのまま使うもの: `is_human` などの `jq_defs`、`tracker_has_record`、`write_feedback`、`feedback.jsonl`
3. **検証（@code-safety-inspector）**: 上の範囲で行う。変異試験はしない
4. **ドキュメント（オーケストレーター。コードが合格してから）**
   - `.claude/skills/skill-feedback/SKILL.md`: Stop は「応答のたび」に走ると直す。自動収集はシグナルがあるときだけ作る。スラッシュコマンドで呼んだスキルも対象になる
   - `.claude/skills/skill-improve/SKILL.md`: `has_signals: false` のファイルの記述を直す。tracker の一覧に `feedback.jsonl` を加える
   - `.codex` のミラーを同期する

## 検証

- `python3 -m unittest -v scripts/test_hook_stop_skill_feedback.py` が全件 pass。ERROR・SKIP は0件
- `bash -n`、`shellcheck` の警告ゼロ。テストファイルは `ruff format --check`・`ruff check`・`mypy --strict` を通る
- inspector が、実 transcript の複製で新しいフックを Stop 2回分走らせる。HOME はスクラッチパッドに差し替える。確かめること:
  - 記録されたスキルと保存先が、Base directory 行と一致する
  - 2回目の Stop で usage が増えない
- ドキュメント: 参照の整合性を確かめ、`scripts/check-skill-sync.sh` をステージした状態で通す
