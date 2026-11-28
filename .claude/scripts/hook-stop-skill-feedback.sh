#!/usr/bin/env bash
# Stop: セッション中に使用されたスキルを usage.jsonl に記録し、
# ユーザー本人の不満・やり直しの発言があればスキルのフィードバックファイルを自動生成する。
# 使われたスキルとその場所は、メインとサブエージェントの transcript にある isMeta の
# "Base directory for this skill: <dir>" 行から決める（Skill ツール経由かスラッシュコマンド経由かを問わない）。
# <dir> の末尾が /.claude/skills/<name> の形で <dir>/SKILL.md があるときだけ <name> として記録し、
# feedback ファイルは <dir>/feedback/ に作る。payload の cwd は記録の中身に残すだけで、判定には使わない。
# transcript の user 行のうち origin.kind が "human" の行だけを本人の発言として扱い、
# 不満シグナル・最初と最後のメッセージ・スキル読み込み後の応答はその発言だけから抽出する。
# Stop は応答のたびに走るため、usage.jsonl の記録と feedback ファイルはセッション×スキルにつき 1 件までにする。
# 重複の判定は ${HOME}/.claude/skills/_tracker の usage.jsonl と feedback.jsonl（feedback ファイルを作った記録）で行う。
# 停止をブロックしないよう、常に exit 0 で終える。

input=$(cat)

session_id=$(printf '%s' "$input" | jq -r '.session_id // empty')
cwd=$(printf '%s' "$input" | jq -r '.cwd // ""')
transcript_path=$(printf '%s' "$input" | jq -r '.transcript_path // empty')

# transcript_path が存在する場合のみ処理（Stop フック）
if [ -z "$transcript_path" ] || [ ! -f "$transcript_path" ]; then
  exit 0
fi

# 全 transcript ファイルの一覧を構築（メイン + サブエージェント）
# パスに空白やグロブ文字が含まれても分割されないよう配列で持つ
all_transcripts=("$transcript_path")
subagents_dir="${transcript_path%.jsonl}/subagents"
if [ -d "$subagents_dir" ]; then
  for sa in "$subagents_dir"/*.jsonl; do
    [ -f "$sa" ] && all_transcripts+=("$sa")
  done
fi

# transcript の行を判定する jq の共通定義。
# スキル本文の注入・system-reminder・コマンドの注記と記録・tool_result・サブエージェントの報告
# （origin.kind が "peer"）も type が "user" の行として現れるため、本人の発言は
# origin.kind が "human" の行だけに限る（origin が無い・object でない・kind が無い行は除く）。
# スキルの読み込みは、Claude Code がスキル本文を注入する isMeta の行で、どれかの text ブロックが
# "Base directory for this skill: <dir>" で始まるものに限る。Skill ツール経由
# （sourceToolUseID あり）とスラッシュコマンド経由（なし）を区別しない。
# ブロックをつないでから判定しないのは、サブエージェント定義の skills: で事前に読み込まれた
# スキルの行が、コマンド注記のブロックの後に Base directory のブロックが続く形をしているため。
# 文言がブロックの途中にあるだけの行や、本人の発言・tool_result に貼られた文言は読み込みとは扱わない。
# 想定外の形の行で jq が止まらないよう、object かどうかを確かめてからフィールドを読む。
jq_defs='
  def is_human:
    type == "object" and .type == "user"
    and ([.origin | objects | .kind] == ["human"]);
  def text_blocks:
    .message | (if type == "object" then .content else null end)
    | if type == "string" then [.]
      elif type == "array" then map(select(type == "object" and .type == "text") | .text | strings)
      else []
      end;
  def text_of: text_blocks | join("");
  def base_dir_prefix: "Base directory for this skill: ";
  def is_skill_load:
    type == "object" and .type == "user" and .isMeta == true
    and any(text_blocks[]; startswith(base_dir_prefix));
  def skill_dirs_of:
    text_blocks[] | select(startswith(base_dir_prefix))
    | ltrimstr(base_dir_prefix) | split("\n")[0];
'

# --- スキル使用の検出（メイン + サブエージェント） ---
# 使われたスキルとその場所は Base directory 行の <dir> から決め、payload の cwd は使わない。
# cwd はセッション中に変わり、Claude Code がスキルを探す場所の規則（親ディレクトリ・入れ子）も
# 再現しきれないため、Claude Code 自身が書いた場所を正とする。
skill_names=()
skill_dirs=()
declare -A seen_skills=()
for t in "${all_transcripts[@]}"; do
  while IFS= read -r dir; do
    # 記録するのは <dir> が絶対パスで末尾が /.claude/skills/<name> の形をしており、
    # <dir>/SKILL.md があるときだけ（plugin・組み込みスキル・消えた場所を除く）
    # 相対パスはフックの実行ディレクトリで解決されてしまうため受け付けない
    case "$dir" in
      /*) ;;
      *) continue ;;
    esac
    case "${dir%/*}" in
      */.claude/skills) ;;
      *) continue ;;
    esac
    name=${dir##*/}
    case "$name" in
      '' | . | ..) continue ;;
    esac
    [ -f "${dir}/SKILL.md" ] || continue
    # 同じセッションで同名のスキルが別の場所から読まれた場合は、最初の場所だけを使う
    [ -n "${seen_skills["$name"]+set}" ] && continue
    seen_skills["$name"]=1
    skill_names+=("$name")
    skill_dirs+=("$dir")
  done < <(jq -r "${jq_defs}"'select(is_skill_load) | skill_dirs_of' "$t" 2>/dev/null)
done

[ "${#skill_names[@]}" -eq 0 ] && exit 0

# --- シグナル抽出 ---

# 1. 不満・やり直しシグナルを含む本人の発言を抽出（全 transcript から）
dissatisfaction_signals=""
for t in "${all_transcripts[@]}"; do
  signals=$(jq -r "${jq_defs}"'
    select(is_human)
    | text_of
    | select(
        test("やり直し|違う|うまくいかない|動かない|おかしい|間違|ダメ|だめ|修正して|直して|そうじゃな|not working|wrong|fix|redo|broken|doesn.t work"; "i")
      )
  ' "$t" 2>/dev/null)
  [ -n "$signals" ] && dissatisfaction_signals="${dissatisfaction_signals}${signals}\n"
done
dissatisfaction_signals=$(printf '%s' "$dissatisfaction_signals" | head -c 2000)

# 2. スキル読み込み後の本人の応答を抽出（承認/却下/修正指示の文脈）
# 起点は Base directory 行。スラッシュコマンド経由では、呼び出した本人の発言
# （command-message）がこの行より前に来るため、応答として拾わずに済む。
# 読み込みから応答までの間に tool_result やスキル本文の行が何行あっても飛ばせるよう、
# 行数で窓を切らず、読み込みより後で最初の本人の発言を取る。
# 連続した読み込みが同じ応答を指す場合は 1 回だけ載せる。
post_skill_responses=$(jq -rs "${jq_defs}"'
  . as $all
  | [range(length) | select($all[.] | is_skill_load)] as $calls
  | [range(length) | select($all[.] | is_human)] as $humans
  | [$calls[] as $si | first($humans[] | select(. > $si))]
  | unique
  | map($all[.] | text_of | select(length > 0))
  | join("\n---\n")
' "$transcript_path" 2>/dev/null | head -c 2000)

# 3. 本人の最初と最後のメッセージ（タスクの概要と結論）
human_messages=$(jq -r "${jq_defs}"'select(is_human) | text_of' "$transcript_path" 2>/dev/null)
first_user_msg=$(printf '%s' "$human_messages" | head -c 500)
last_user_msg=$(printf '%s' "$human_messages" | tail -c 500)

# --- フィードバック品質の判定 ---
# Skill 呼び出し後の応答は承認も含むため判定には使わず、ファイルに文脈として残すだけにする
has_signals="false"
if [ -n "$dissatisfaction_signals" ]; then
  has_signals="true"
fi

# git コンテキストは feedback ファイルを書くときだけ使う
git_branch=""
git_log=""
if [ "$has_signals" = "true" ]; then
  git_branch=$(cd "$cwd" && git branch --show-current 2>/dev/null)
  git_log=$(cd "$cwd" && git log --oneline -5 2>/dev/null)
fi

today=$(date +"%Y-%m-%d")

now_utc=$(date -u +"%Y-%m-%dT%H:%M:%SZ")

# 記録はすべてグローバルに集約する（cwd フィールドでプロジェクト別に絞り込む）
# usage.jsonl: スキルの使用記録。セッション×スキルにつき 1 行で、has_signals は最初に記録した時点の値
# feedback.jsonl: feedback ファイルを作った記録。セッション×スキルにつき 1 行
# 使用頻度の集計（skill-improve）を狂わせないよう、2 つの記録は別のファイルに分ける
tracker_dir="${HOME}/.claude/skills/_tracker"
usage_log="${tracker_dir}/usage.jsonl"
feedback_log="${tracker_dir}/feedback.jsonl"

# 記録ファイル $1 に、このセッション×スキル（$2）の行が既にあるか。
# 手編集などで JSON として読めない行があっても他の行で判定を続けるよう、行ごとに読む。
tracker_has_record() {
  [ -f "$1" ] || return 1
  jq -enR --arg skill "$2" --arg session_id "$session_id" '
    any(inputs | fromjson? | objects; .skill == $skill and .session_id == $session_id)
  ' "$1" >/dev/null 2>&1
}

# $skill の feedback ファイルを $1 のディレクトリに書き、作ったことを feedback.jsonl に記録する
write_feedback() {
  local feedback_dir=$1 existing_count n filepath
  mkdir -p "$feedback_dir"

  # 当日の既存ファイル数から連番を決定（processed/ サブディレクトリを除く）
  existing_count=$(find "$feedback_dir" -maxdepth 1 -name "${today}-*.md" 2>/dev/null | wc -l)
  n=$((existing_count + 1))

  filepath="${feedback_dir}/${today}-${n}.md"

  # 書けなかったファイルを作成済みとして記録しないよう、失敗したらここで抜ける
  cat > "$filepath" << MARKDOWN || return 1
---
skill: ${skill}
date: ${today}
session_id: ${session_id}
auto_generated: true
has_signals: ${has_signals}
---

## 使用コンテキスト
cwd: ${cwd}
branch: ${git_branch}
最近のコミット:
${git_log}

## ユーザータスク
### 最初のリクエスト
${first_user_msg}

### 最後のメッセージ
${last_user_msg}

## 不満・やり直しシグナル
${dissatisfaction_signals:-なし}

## Skill呼び出し後のユーザー応答
${post_skill_responses:-なし}
MARKDOWN

  # 値に引用符やバックスラッシュが含まれても 1 行の JSON になるよう jq で組み立てる
  mkdir -p "$tracker_dir"
  jq -nc \
    --arg timestamp "$now_utc" \
    --arg skill "$skill" \
    --arg cwd "$cwd" \
    --arg session_id "$session_id" \
    --arg path "$filepath" \
    '{timestamp: $timestamp, skill: $skill, cwd: $cwd, session_id: $session_id, path: $path}' \
    >> "$feedback_log"
}

for i in "${!skill_names[@]}"; do
  skill=${skill_names[$i]}

  # 保存先は Base directory 行が指すスキルの場所（cwd 側か HOME 側かを cwd から推測しない）
  feedback_dir="${skill_dirs[$i]}/feedback"

  # 不満シグナルがあり、このセッション×スキルの feedback をまだ作っていないときだけ作る
  # （応答のたびに走る Stop で、後から加わった不満発言も拾えるようにする）。
  # 作ったかどうかは保存先に依存しない feedback.jsonl で判定する。feedback.jsonl の記録が
  # 無い時期に作られたファイルとも重複しないよう、保存先にある同セッションのファイルも見る。
  if [ "$has_signals" = "true" ] && \
     ! tracker_has_record "$feedback_log" "$skill" && \
     ! grep -rlF "session_id: ${session_id}" "$feedback_dir" 2>/dev/null | grep -q .; then
    write_feedback "$feedback_dir"
  fi

  # usage.jsonl への記録。feedback を作らない Stop もあるため、重複は usage.jsonl 自体の記録で防ぐ。
  # 値に引用符やバックスラッシュが含まれても 1 行の JSON になるよう jq で組み立てる。
  if ! tracker_has_record "$usage_log" "$skill"; then
    mkdir -p "$tracker_dir"
    jq -nc \
      --arg timestamp "$now_utc" \
      --arg skill "$skill" \
      --arg cwd "$cwd" \
      --arg session_id "$session_id" \
      --argjson has_signals "$has_signals" \
      '{timestamp: $timestamp, skill: $skill, cwd: $cwd, session_id: $session_id, has_signals: $has_signals}' \
      >> "$usage_log"
  fi

done

exit 0
