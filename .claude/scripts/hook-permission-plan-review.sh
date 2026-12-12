#!/usr/bin/env bash
# Claude Code の PermissionRequest フック（matcher: ExitPlanMode）: 計画の承認を Codex の審査に回す。
#
# tool_input.plan と、トランスクリプトから抜き出した元の指示（ユーザーの発言と AskUserQuestion の回答）を
# plan-review.sh --reviewer codex --source claude に渡し、判定を PermissionRequest の応答に写す。
#   approve  → allow（tool_input をそのまま updatedInput にし、セッションのモードを auto にする）
#   revise   → deny（審査の理由を message に入れ、Claude に計画を直させる）
#   escalate → 何も出力しない（通常の承認画面で人が判断する）
#
# 契約: 承認するのは plan-review.sh が exit 0 で approve を返したときだけ。payload・トランスクリプト・
# 審査の結果のどれかが使えないときは、何も出力せず exit 0 で終える（人の承認画面に至る）。
# そのため `set -e` は使わず、失敗経路を明示的に処理する。stderr には何も出さない。
#
# 環境変数:
#   PLAN_REVIEW_ACTIVE  空でなければ何もしない（審査役の中から起動されたときの再帰の防止）
#   PLAN_REVIEW_SCRIPT  plan-review.sh の場所（テストからの差し替え用。既定はこのスクリプトと同じ場所）
set -uo pipefail

# jq の正規表現と bash の判定をロケールに依存させないための固定。
export LC_ALL=C

# 契約どおり stderr に何も出さない。コマンドの失敗はすべて終了コードで扱う。
exec 2>/dev/null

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

# payload はちょうど 1 つの JSON オブジェクトで、ExitPlanMode の空でない計画本文と、
# 制御文字を含まないセッション ID・トランスクリプトのパスを持つものだけを扱う。
jq -se '
  length == 1
  and (.[0] | type == "object"
    and .tool_name == "ExitPlanMode"
    and (.tool_input | type == "object")
    and (.tool_input.plan | type == "string" and . != "")
    and (.session_id | type == "string" and . != "" and (test("[\\x00-\\x1f\\x7f]") | not))
    and (.transcript_path | type == "string" and . != "" and (test("[\\x00-\\x1f\\x7f]") | not)))
' <"$payload_file" >/dev/null || exit 0

session_id=$(jq -j '.session_id' <"$payload_file") || exit 0
transcript_path=$(jq -j '.transcript_path' <"$payload_file") || exit 0

# トランスクリプトが読めなければ、元の指示と照合できないため審査に回さない。
{ [ -f "$transcript_path" ] && [ -r "$transcript_path" ]; } || exit 0

plan_file="$tmp_dir/plan.md"
request_file="$tmp_dir/request.txt"
jq -j '.tool_input.plan' <"$payload_file" >"$plan_file" || exit 0

# 元の指示: ユーザーが入力したと言える行だけを取り込む許可の判定（除外する種類を列挙しない。
# 未知の種類の行が増えても、指示に混ざらない側に倒れるようにするため）。
#   - type が "user" で、content が文字列
#   - isMeta・isCompactSummary・isVisibleInTranscriptOnly がそれぞれ、キーが無いか値が false
#     （"true"・1・null など真偽値の false 以外は、ユーザーの入力と言い切れないため取り込まない）
#   - 本文の先頭（空白を除かない）が < でない（コマンドの入出力・通知などのタグ付きの行）
# これに加えて、AskUserQuestion の tool_use に対応する tool_result の内容。
# 壊れた行は読み飛ばす（fromjson? が空を返す）。
jq -nRr '
  def flag_off($key): (has($key) | not) or .[$key] == false;
  [inputs | fromjson? | objects] as $lines
  | ([$lines[]
      | select(.type == "assistant")
      | .message.content? | arrays | .[] | objects
      | select(.type == "tool_use" and .name == "AskUserQuestion")
      | .id | strings
      | {key: ., value: true}] | from_entries) as $questions
  | [$lines[]
      | select(.type == "user")
      | (.message.content?) as $content
      | if ($content | type) == "string" then
          select(flag_off("isMeta") and flag_off("isCompactSummary") and flag_off("isVisibleInTranscriptOnly"))
          | $content
          | select(startswith("<") | not)
        elif ($content | type) == "array" then
          $content[] | objects
          | select(.type == "tool_result" and ((.tool_use_id | strings) as $id | $questions[$id] // false))
          | .content
          | if type == "string" then .
            elif type == "array" then [.[] | objects | select(.type == "text") | .text | strings] | join("\n")
            else empty end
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
    # 自動承認後のモードは settings.json の defaultMode と同じ auto に明示する
    # （フックで承認したときのモードはドキュメントに書かれていないため）。
    output=$(jq -c '{hookSpecificOutput: {hookEventName: "PermissionRequest", decision: {
      behavior: "allow",
      updatedInput: .tool_input,
      updatedPermissions: [{type: "setMode", mode: "auto", destination: "session"}]}}}' \
      <"$payload_file") || exit 0
    ;;
  revise)
    output=$(jq -sc '{hookSpecificOutput: {hookEventName: "PermissionRequest", decision: {
      behavior: "deny",
      message: ("計画の審査（Codex）で差し戻されました。次の指摘に対応して計画を直し、ExitPlanMode をもう一度呼んでください。\n\n" + .[0].reason)}}}' \
      <"$review_file") || exit 0
    ;;
  *)
    exit 0
    ;;
esac

[ -n "$output" ] || exit 0
printf '%s\n' "$output"
exit 0
