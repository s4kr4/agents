#!/usr/bin/env bash
# Claude Code の PermissionRequest フック（matcher: ExitPlanMode）: 審査が承認した計画だけを自動承認する。
#
# 審査は PreToolUse のフック（hook-pre-plan-review.sh）が行い、approve のときだけ承認の記録
# <状態ディレクトリ>/approvals/<sha256(session_id)> に計画の sha256 を書く。このフックは審査をせず、
# その記録を取り出し（1 回だけ使える。一致しなくても消える）、中身が今の tool_input.plan の
# UTF-8 バイト列の sha256 と一致するときだけ allow を返す（tool_input をそのまま updatedInput にし、
# セッションのモードを auto にする）。状態ディレクトリは plan-review.sh と同じ規則で決まる。
#
# 契約: 記録が無い・一致しない・読めない、payload が使えないときは、何も出力せず exit 0 で終える
# （人の承認画面に至る）。そのため `set -e` は使わず、失敗経路を明示的に処理する。stderr には何も出さない。
#
# 環境変数:
#   PLAN_REVIEW_ACTIVE     空でなければ何もしない（審査役の中から起動されたときの再帰の防止）
#   PLAN_REVIEW_STATE_DIR  状態ディレクトリ（既定は ${XDG_STATE_HOME:-$HOME/.local/state}/plan-review）
set -uo pipefail

# jq の正規表現と bash の判定をロケールに依存させないための固定。
# ${#var} をバイト数として数えるためにも要る。
export LC_ALL=C

# 契約どおり stderr に何も出さない。コマンドの失敗はすべて終了コードで扱う。
exec 2>/dev/null

umask 077

tmp_dir=""
taken_dir=""
# trap から間接的に呼ばれるため、shellcheck は到達しないと誤認する。
# shellcheck disable=SC2317
cleanup() {
  [ -n "$tmp_dir" ] && rm -rf -- "$tmp_dir"
  [ -n "$taken_dir" ] && rm -rf -- "$taken_dir"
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
# 制御文字を含まないセッション ID を持つものだけを扱う。
jq -se '
  length == 1
  and (.[0] | type == "object"
    and .tool_name == "ExitPlanMode"
    and (.tool_input | type == "object")
    and (.tool_input.plan | type == "string" and . != "")
    and (.session_id | type == "string" and . != "" and (test("[\\x00-\\x1f\\x7f]") | not)))
' <"$payload_file" >/dev/null || exit 0

session_id=$(jq -j '.session_id' <"$payload_file") || exit 0

# --- 承認の記録の場所（hook-pre-plan-review.sh と同じ規則） -------------------
if [ -n "${PLAN_REVIEW_STATE_DIR:-}" ]; then
  state_dir=$PLAN_REVIEW_STATE_DIR
elif [ -n "${XDG_STATE_HOME:-}" ]; then
  state_dir="$XDG_STATE_HOME/plan-review"
elif [ -n "${HOME:-}" ]; then
  state_dir="$HOME/.local/state/plan-review"
else
  exit 0
fi
case "$state_dir" in
  /*) ;;
  *) exit 0 ;;
esac
approvals_dir="$state_dir/approvals"
session_hash=$(printf '%s' "$session_id" | sha256sum) || exit 0
session_hash=${session_hash%% *}
[[ "$session_hash" =~ ^[0-9a-f]{64}$ ]] || exit 0
record="$approvals_dir/$session_hash"

{ [ -e "$record" ] || [ -L "$record" ]; } || exit 0

# 記録は読む前に取り出す。同じディレクトリの中での改名なので、取り出せるのは 1 回だけになり、
# 一致しなかった記録も後から使われない。取り出したものは終了時に消す。
taken_dir=$(mktemp -d "$approvals_dir/.taken.XXXXXX") || { taken_dir=""; exit 0; }
mv -f -- "$record" "$taken_dir/record" || exit 0
taken="$taken_dir/record"

{ [ -f "$taken" ] && [ ! -L "$taken" ] && [ -r "$taken" ]; } || exit 0

plan_file="$tmp_dir/plan.md"
jq -j '.tool_input.plan' <"$payload_file" >"$plan_file" || exit 0
plan_hash=$(sha256sum <"$plan_file") || exit 0
plan_hash=${plan_hash%% *}
[[ "$plan_hash" =~ ^[0-9a-f]{64}$ ]] || exit 0

# 記録はちょうど「<sha256>」か「<sha256>\n」。コマンド置換は NUL と末尾の改行を落とすため、
# バイト数を先に確かめ、末尾に印を付けて読んだ中身の長さと突き合わせる。
size=$(wc -c <"$taken") || exit 0
size=${size//[[:space:]]/}
case "$size" in
  64 | 65) ;;
  *) exit 0 ;;
esac
content=$(cat -- "$taken" && printf x) || exit 0
content=${content%x}
[ "${#content}" = "$size" ] || exit 0
case "$content" in
  "$plan_hash" | "$plan_hash"$'\n') ;;
  *) exit 0 ;;
esac

# 自動承認後のモードは settings.json の defaultMode と同じ auto に明示する
# （フックで承認したときのモードはドキュメントに書かれていないため）。
output=$(jq -c '{hookSpecificOutput: {hookEventName: "PermissionRequest", decision: {
  behavior: "allow",
  updatedInput: .tool_input,
  updatedPermissions: [{type: "setMode", mode: "auto", destination: "session"}]}}}' \
  <"$payload_file") || exit 0

[ -n "$output" ] || exit 0
printf '%s\n' "$output"
exit 0
