#!/usr/bin/env bash
# Codex の Stop フック: そのターンに計画（<proposed_plan>）があれば、Claude の審査に回す。
#
# トランスクリプトから、そのターン（payload の turn_id に完全一致する行）の最後の計画と、
# セッション中のユーザーの発言を取り出し、plan-review.sh --reviewer claude --source codex に渡す。
#   revise           → {"decision":"block","reason":…}（Codex に計画を直させる）
#   approve/escalate → {"systemMessage":…}（判定と理由を人に見せるだけ）
# Codex にはフックから計画を承認する手段が無いため、approve でも承認はせず、
# 「Implement this plan?」で人が選ぶ。
#
# 契約: payload・トランスクリプト・審査の結果のどれかが使えないとき、またはそのターンに計画が
# 無いときは、何も出力せず exit 0 で終える。そのため `set -e` は使わず、失敗経路を明示的に処理する。
# stderr には何も出さない。
#
# 環境変数:
#   PLAN_REVIEW_ACTIVE  空でなければ何もしない（審査役の中から起動されたときの再帰の防止。
#                       codex exec でもユーザーの Codex フックが実行されるため必須）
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

# payload はちょうど 1 つの JSON オブジェクトで、制御文字を含まない turn_id・セッション ID・
# トランスクリプトのパスを持つものだけを扱う。
jq -se '
  def clean: type == "string" and . != "" and (test("[\\x00-\\x1f\\x7f]") | not);
  length == 1
  and (.[0] | type == "object"
    and (.turn_id | clean)
    and (.session_id | clean)
    and (.transcript_path | clean))
' <"$payload_file" >/dev/null || exit 0

session_id=$(jq -j '.session_id' <"$payload_file") || exit 0
transcript_path=$(jq -j '.transcript_path' <"$payload_file") || exit 0

# トランスクリプトが読めなければ、計画も元の指示も取り出せないため審査に回さない。
{ [ -f "$transcript_path" ] && [ -r "$transcript_path" ]; } || exit 0

plan_file="$tmp_dir/plan.md"
request_file="$tmp_dir/request.txt"
extract_file="$tmp_dir/extract.json"

# 計画: event_msg / item_completed で item.type が Plan、turn_id がこのターンに完全一致する行のうち最後のもの。
# 元の指示: 同じく item.type が UserMessage の content[].text。response_item の role=user は
# AGENTS.md・環境情報・フックの差し戻し文を含むため使わない。
# 壊れた行は読み飛ばす（fromjson? が空を返す）。
jq -nRc --slurpfile payload "$payload_file" '
  $payload[0].turn_id as $turn
  | [inputs | fromjson? | objects
      | select(.type == "event_msg")
      | .payload | objects
      | select(.type == "item_completed")
      | {turn_id, item: (.item | objects)}] as $items
  | {
      plan: ([$items[] | select(.turn_id == $turn and .item.type == "Plan") | .item.text | strings] | last),
      request: ([$items[]
        | select(.item.type == "UserMessage")
        | [.item.content | arrays | .[] | objects | select(.type == "text") | .text | strings] | join("\n")]
        | join("\n\n"))
    }
' <"$transcript_path" >"$extract_file" || exit 0

# そのターンに計画が無ければ審査しない（Codex の通常の応答の終わりにも Stop は発火する）。
jq -e '.plan | type == "string" and . != ""' <"$extract_file" >/dev/null || exit 0
jq -j '.plan' <"$extract_file" >"$plan_file" || exit 0
jq -j '.request' <"$extract_file" >"$request_file" || exit 0

plan_review=${PLAN_REVIEW_SCRIPT:-"$(dirname -- "${BASH_SOURCE[0]}")/plan-review.sh"}
review_file="$tmp_dir/review.json"
"$plan_review" --reviewer claude --plan-file "$plan_file" --request-file "$request_file" \
  --session-id "$session_id" --source codex </dev/null >"$review_file" || exit 0

# 判定はちょうど 1 つの JSON オブジェクトで、verdict が 3 値のどれかのものだけを使う。
output=$(jq -sc '
  if length == 1 and (.[0] | type == "object")
     and (.[0].verdict | type == "string" and IN("approve", "revise", "escalate"))
     and (.[0].reason | type == "string")
  then .[0] else error("unusable review result") end
  | if .verdict == "revise" then
      {decision: "block",
       reason: ("計画の審査（Claude）で差し戻されました。次の指摘に対応して計画を直してください。\n\n" + .reason)}
    elif .verdict == "approve" then
      {systemMessage: ("計画の審査（Claude）: approve（指示どおりと判定）。実装に進むかは選択肢で選んでください。\n理由: " + .reason)}
    else
      {systemMessage: ("計画の審査（Claude）: escalate（人の判断が必要）。内容を確認してから選んでください。\n理由: " + .reason)}
    end
' <"$review_file") || exit 0

[ -n "$output" ] || exit 0
printf '%s\n' "$output"
exit 0
