#!/usr/bin/env bash
# Claude Code の PreToolUse フック（matcher: ExitPlanMode）: 計画を Codex の審査に回す。
#
# tool_input.plan と、トランスクリプトから抜き出した元の指示（ユーザーの発言と AskUserQuestion の回答）を
# plan-review.sh --reviewer codex --source claude に渡し、判定を PreToolUse の応答に写す。
#   approve  → 何も出力せず、承認の記録を書く。自動承認は PermissionRequest のフック
#              （hook-permission-plan-review.sh）がこの記録を 1 回だけ使って行う
#   revise   → deny（審査の理由を permissionDecisionReason に入れ、Claude に計画を直させる）
#   escalate → ask（審査の理由を permissionDecisionReason に入れ、tool_input をそのまま updatedInput に返す。
#              updatedInput を返したときだけ、理由が承認画面に表示されるため）
#
# 承認の記録: <状態ディレクトリ>/approvals/<sha256(session_id)> に、承認した計画（tool_input.plan の
# UTF-8 バイト列）の sha256 の 1 行を書く。状態ディレクトリは plan-review.sh と同じ規則で決まる。
# 審査の前に、そのセッションの記録を必ず消す。古い承認が、別の判定になった計画に使われないようにするため。
#
# 契約: 承認の記録を書くのは plan-review.sh が exit 0 で approve を返したときだけ。payload・トランスクリプト・
# 審査の結果のどれかが使えないときは、何も出力せず exit 0 で終える（人の承認画面に至る）。
# そのため `set -e` は使わず、失敗経路を明示的に処理する。stderr には何も出さない。
#
# 環境変数:
#   PLAN_REVIEW_ACTIVE     空でなければ何もしない（審査役の中から起動されたときの再帰の防止）
#   PLAN_REVIEW_SCRIPT     plan-review.sh の場所（テストからの差し替え用。既定はこのスクリプトと同じ場所）
#   PLAN_REVIEW_STATE_DIR  状態ディレクトリ（既定は ${XDG_STATE_HOME:-$HOME/.local/state}/plan-review）
set -uo pipefail

# jq の正規表現と bash の判定をロケールに依存させないための固定。
export LC_ALL=C

# 契約どおり stderr に何も出さない。コマンドの失敗はすべて終了コードで扱う。
exec 2>/dev/null

# 承認の記録とその置き場所は、呼び出し元の umask に関わらず本人専用で作る。
umask 077

tmp_dir=""
# trap から間接的に呼ばれるため、shellcheck は到達しないと誤認する。
# shellcheck disable=SC2317
cleanup() {
  [ -n "$tmp_dir" ] && rm -rf -- "$tmp_dir"
}
trap cleanup EXIT

# 一時ディレクトリが作れなくても標準入力は読み切る（読まずに終了すると、書き込み側がパイプの切断を受けうるため）。
if ! tmp_dir=$(mktemp -d); then
  tmp_dir=""
  cat >/dev/null
  exit 0
fi
payload_file="$tmp_dir/payload.json"
# NUL を含みうるため変数ではなくファイルで受け取る。
cat >"$payload_file" || exit 0

[ -z "${PLAN_REVIEW_ACTIVE:-}" ] || exit 0

jq -n 'empty' >/dev/null 2>&1 || exit 0

# payload はちょうど 1 つの JSON オブジェクトで、ExitPlanMode の呼び出しと、制御文字を含まない
# セッション ID を持つものだけを扱う。計画本文とトランスクリプトのパスは、古い承認の記録を消してから確かめる
# （ここで確かめると、それらが使えない呼び出しで古い記録が残り、PermissionRequest がそれを使いうるため）。
jq -se '
  length == 1
  and (.[0] | type == "object"
    and .tool_name == "ExitPlanMode"
    and (.session_id | type == "string" and . != "" and (test("[\\x00-\\x1f\\x7f]") | not)))
' <"$payload_file" >/dev/null || exit 0

session_id=$(jq -j '.session_id' <"$payload_file") || exit 0

# --- 承認の記録の場所 ---------------------------------------------------------
# plan-review.sh の状態ディレクトリと同じ規則で決める。相対パスは呼び出し元の作業ディレクトリ次第で
# 別の場所を指すため、絶対パスでなければ記録を扱わない（approve でも人の承認画面に至る）。
if [ -n "${PLAN_REVIEW_STATE_DIR:-}" ]; then
  state_dir=$PLAN_REVIEW_STATE_DIR
elif [ -n "${XDG_STATE_HOME:-}" ]; then
  state_dir="$XDG_STATE_HOME/plan-review"
elif [ -n "${HOME:-}" ]; then
  state_dir="$HOME/.local/state/plan-review"
else
  state_dir=""
fi
case "$state_dir" in
  /*) ;;
  *) state_dir="" ;;
esac

approvals_dir=""
record=""
if [ -n "$state_dir" ]; then
  approvals_dir="$state_dir/approvals"
  session_hash=$(printf '%s' "$session_id" | sha256sum) || exit 0
  session_hash=${session_hash%% *}
  [[ "$session_hash" =~ ^[0-9a-f]{64}$ ]] || exit 0
  record="$approvals_dir/$session_hash"

  # 審査の結果にかかわらず、前の審査の承認をこの計画に持ち越さない。
  # 消せないまま残ると PermissionRequest がそれを使いうるため、審査に進まない。
  rm -f -- "$record"
  if [ -e "$record" ] || [ -L "$record" ]; then
    exit 0
  fi
fi

# 空でない計画本文と、制御文字を含まないトランスクリプトのパスが無ければ、審査に回さない。
jq -se '
  .[0]
  | (.tool_input | type == "object")
    and (.tool_input.plan | type == "string" and . != "")
    and (.transcript_path | type == "string" and . != "" and (test("[\\x00-\\x1f\\x7f]") | not))
' <"$payload_file" >/dev/null || exit 0

transcript_path=$(jq -j '.transcript_path' <"$payload_file") || exit 0

# トランスクリプトが読めなければ、元の指示と照合できないため審査に回さない。
{ [ -f "$transcript_path" ] && [ -r "$transcript_path" ]; } || exit 0

plan_file="$tmp_dir/plan.md"
request_file="$tmp_dir/request.txt"
jq -j '.tool_input.plan' <"$payload_file" >"$plan_file" || exit 0

# 元の指示: ユーザーが入力したと言える行だけを取り込む許可の判定（除外する種類を列挙しない。
# 未知の種類の行が増えても、指示に混ざらない側に倒れるようにするため）。
#   - type が "user" で、origin がオブジェクトで origin.kind が "human"。サブエージェントの報告・中断の通知・
#     SDK 経由の入力も同じ type の行になるため、人が送ったと示されていない行は取り込まない
#   - content が文字列、または配列（配列は text ブロックだけを取り込む）
#   - isMeta・isCompactSummary・isVisibleInTranscriptOnly がそれぞれ、キーが無いか値が false
#     （"true"・1・null など真偽値の false 以外は、ユーザーの入力と言い切れないため取り込まない）
#   - 本文の先頭（空白を除かない）が < でない（コマンドの入出力・通知などのタグ付きの行）
# これに加えて、AskUserQuestion の tool_use に対応する tool_result の内容。回答の行には origin が無いことが
# あるため、origin は求めない。本文が空か空白だけなら、同じ行の
# toolUseResult.answers の質問と回答（と annotations の notes）を使う。Claude Code 2.1.347 以降は、本文が空で
# 回答が toolUseResult だけに入ることが多いため。
# 壊れた行は読み飛ばす（fromjson? が空を返す）。
jq -nRr '
  def flag_off($key): (has($key) | not) or .[$key] == false;
  def typed_line:
    (.origin | type == "object" and .kind == "human")
    and flag_off("isMeta") and flag_off("isCompactSummary")
    and flag_off("isVisibleInTranscriptOnly");
  def typed_text: strings | select(startswith("<") | not);
  def blocks_text: [.[] | objects | select(.type == "text") | .text | strings] | join("\n");
  def structured_answers:
    (.toolUseResult | objects) as $result
    | [$result.answers | objects | to_entries[]
        | .key as $question
        | ([.value | if type == "array" then .[] else . end | strings] | join(", ")) as $answer
        | select($answer != "")
        | ([$result.annotations | objects | .[$question] | objects | .notes | strings | select(test("\\S"))] | first) as $notes
        | "\($question) = \($answer)" + (if $notes then "\n補足: \($notes)" else "" end)]
    | select(length > 0)
    | join("\n");
  [inputs | fromjson? | objects] as $lines
  | ([$lines[]
      | select(.type == "assistant")
      | .message.content? | arrays | .[] | objects
      | select(.type == "tool_use" and .name == "AskUserQuestion")
      | .id | strings
      | {key: ., value: true}] | from_entries) as $questions
  | [$lines[]
      | select(.type == "user")
      | . as $line
      | (.message.content?) as $content
      | if ($content | type) == "string" then
          select(typed_line) | $content | typed_text
        elif ($content | type) == "array" then
          ($content[] | objects
            | select(.type == "tool_result" and ((.tool_use_id | strings) as $id | $questions[$id] // false))
            | (.content | if type == "string" then . elif type == "array" then blocks_text else "" end) as $body
            | if ($body | test("\\S")) then $body else ($line | structured_answers) end),
          (select(typed_line) | $content[] | objects | select(.type == "text") | .text | typed_text)
        else empty end]
  | join("\n\n")
' <"$transcript_path" >"$request_file" || exit 0

plan_review=${PLAN_REVIEW_SCRIPT:-"$(dirname -- "${BASH_SOURCE[0]}")/plan-review.sh"}
review_file="$tmp_dir/review.json"
"$plan_review" --reviewer codex --plan-file "$plan_file" --request-file "$request_file" \
  --session-id "$session_id" --source claude </dev/null >"$review_file" || exit 0

# 判定はちょうど 1 つの JSON オブジェクトで、verdict が 3 値のどれかのものだけを使う。
verdict=$(jq -sr '
  if length == 1 and (.[0] | type == "object")
     and (.[0].verdict | type == "string" and IN("approve", "revise", "escalate"))
     and (.[0].reason | type == "string")
  then .[0].verdict else error("unusable review result") end
' <"$review_file") || exit 0

case "$verdict" in
  approve)
    [ -n "$record" ] || exit 0
    plan_hash=$(sha256sum <"$plan_file") || exit 0
    plan_hash=${plan_hash%% *}
    [[ "$plan_hash" =~ ^[0-9a-f]{64}$ ]] || exit 0
    # shellcheck disable=SC2174
    mkdir -p -m 700 -- "$approvals_dir" && [ -d "$approvals_dir" ] || exit 0
    # 書きかけの記録を PermissionRequest に読ませないよう、同じディレクトリで書いてから置き換える。
    partial=$(mktemp "$approvals_dir/.partial.XXXXXX") || exit 0
    if ! { printf '%s\n' "$plan_hash" >"$partial" && mv -f -- "$partial" "$record"; }; then
      rm -f -- "$partial"
      exit 0
    fi
    exit 0
    ;;
  revise)
    output=$(jq -sc '{hookSpecificOutput: {hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: ("計画の審査（Codex）で差し戻されました。次の指摘に対応して計画を直し、ExitPlanMode をもう一度呼んでください。\n\n" + .[0].reason)}}' \
      <"$review_file") || exit 0
    ;;
  escalate)
    output=$(jq -c --slurpfile review "$review_file" '{hookSpecificOutput: {hookEventName: "PreToolUse",
      permissionDecision: "ask",
      permissionDecisionReason: ("計画の審査（Codex）: escalate（人の判断が必要）\n\n" + $review[0].reason),
      updatedInput: .tool_input}}' \
      <"$payload_file") || exit 0
    ;;
  *)
    exit 0
    ;;
esac

[ -n "$output" ] || exit 0
printf '%s\n' "$output"
exit 0
