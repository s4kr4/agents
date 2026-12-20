#!/usr/bin/env bash
# .claude/settings.json と .codex/user-hooks.json のフック登録の検証
#
# 実行: scripts/test-session-start-hooks-config.sh
#
# 契約: settings.json・user-hooks.json にも作業ツリーにも一切書き込まない。
# 書き込むのは、herdr エントリの command を実行して確かめるために自分で作る一時ディレクトリだけで、
# 終了時に消す。最後に両ファイルのハッシュを実行前後で比較し、それを確かめる。
#
# 検証する内容:
#   - 作業方針フック（このリポジトリの .claude/scripts/hook-session-start-philosophy.sh）が
#     SessionStart に 1 件だけ登録され、matcher / type / command / timeout / statusMessage が仕様どおり
#   - herdr エントリの command が「スクリプトがあるときだけ実行する」形で、matcher / type / timeout は変わらない。
#     PreToolUse の境界チェック（Write|Edit）・PostToolUse の内容が変わらない
#   - herdr エントリの command はスクリプトを ~ で始まるパスで指し、どちらの設定ファイルにも
#     /home/ で始まる herdr のパスが現れない
#   - herdr エントリの command は、HOME の下にスクリプトが無いときは何も出力せず終了コード 0 で終わり、
#     あるときは引数 session だけを付けて実行し、標準入力を渡し、終了コードをそのまま返す。
#     HOME を別のディレクトリに変えると、そのディレクトリの下のスクリプトを実行する。
#     設定から取り出した command を一字も変えずに、HOME を一時ディレクトリ内に向けて sh と bash で実行し、
#     実機の ~/.claude/hooks や ~/.codex には触れない
#   - 計画審査フック（hook-pre-plan-review.sh）が PreToolUse に ExitPlanMode を対象として 1 件だけ登録され、
#     matcher / type / command / timeout / statusMessage が仕様どおり
#   - 計画の自動承認フック（hook-permission-plan-review.sh）が PermissionRequest に 1 件だけ登録され、
#     matcher / type / command / timeout が仕様どおりで、statusMessage を持たない
#   - hooks に登録されているイベントは PermissionRequest / PostToolUse / PreToolUse / SessionStart の
#     4 つだけで、Stop フックはどのイベントにも登録されていない
#   - command が指すフック本体が、このリポジトリに実行権限付きで実在する
#   - settings.json のどこにも hikidashi-mcp の clone のパスと HIKIDASHI_MCP_PATH が現れない
#     （改名前の memory-mcp の clone のパスと MEMORY_MCP_PATH も同様）
#     （CLI の位置はシェル環境から供給する決定のため）
#   - Codex のユーザー層のフック定義 .codex/user-hooks.json（deploy.sh が ~/.codex/hooks.json として
#     リンクする）が正しい JSON で、hooks のイベントは SessionStart と Stop のちょうど 2 つ。
#     SessionStart は herdr と作業方針フックの 2 件、Stop は計画審査フックの 1 件で、各エントリが仕様どおり
#   - user-hooks.json の command のうち ~/.agents/ で始まるものが指すスクリプトが、
#     このリポジトリに実行権限付きで実在する
#   - リポジトリに .codex/hooks.json が無い（Codex は設定フォルダの hooks.json だけを読むため、
#     このリポジトリで Codex を開くとプロジェクト層としても読まれ、ユーザー層の定義と重複して
#     動く。ユーザー層の定義を user-hooks.json という別の名前で置くのはこのため）
#
# 比較は jq で正規化したうえで行い、キーの順序には依存しない。
#
# 検査対象は環境変数で差し替えられる（充足可能性チェック・変異試験用）。
#   SESSION_START_HOOKS_REPO_ROOT : リポジトリルート（既定: このファイルの親ディレクトリ）
#   SESSION_START_HOOKS_SETTINGS  : settings.json（既定: <リポジトリルート>/.claude/settings.json）
#   user-hooks.json は常に <リポジトリルート>/.codex/user-hooks.json を見る。

set -uo pipefail

# jq の正規表現と出力の比較をロケールから独立させる。
export LC_ALL=C

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
repo_root="${SESSION_START_HOOKS_REPO_ROOT:-$script_dir/..}"

# settings.json に書かれる文字列そのものと比較するため、~ は展開させない。
# shellcheck disable=SC2088
hook_command='~/.agents/.claude/scripts/hook-session-start-philosophy.sh'
hook_relative_path='.claude/scripts/hook-session-start-philosophy.sh'
hook_matcher='startup|clear|compact'
# settings.json に現れてはならない文字列。フック本体はこのリポジトリにあり、
# 共有メモリ CLI の位置は HIKIDASHI_MCP_PATH としてシェル環境から供給する。
# 改名前の clone と変数名も、旧構成の名残として同様に禁止する。
forbidden_in_settings='worktrees/github.com/s4kr4/hikidashi-mcp
HIKIDASHI_MCP_PATH
worktrees/github.com/s4kr4/memory-mcp
MEMORY_MCP_PATH'

# herdr への状態通知のスクリプトの、HOME からの相対パス。端末ごとに置かれるもので、置かれていない端末もある。
herdr_script_rel='.claude/hooks/herdr-agent-state.sh'
codex_herdr_script_rel='.codex/herdr-agent-state.sh'

# スクリプトが無い端末でセッション開始のたびにフックのエラーを出さないよう、
# 存在するときだけ実行する。ユーザー名に依存しないよう ~ で指し、
# 引用符の中では ~ が展開されないため、パスは引用符で囲まない。
herdr_entry='{
  "matcher": "*",
  "hooks": [
    {
      "type": "command",
      "command": "if [ -f ~/.claude/hooks/herdr-agent-state.sh ]; then bash ~/.claude/hooks/herdr-agent-state.sh session; fi",
      "timeout": 10
    }
  ]
}'

pre_boundary_entry='{
  "matcher": "Write|Edit",
  "hooks": [
    {
      "type": "command",
      "command": "~/.agents/.claude/scripts/hook-pre-boundary.sh",
      "statusMessage": "プロジェクト境界チェック中..."
    }
  ]
}'

# 計画審査フック。ExitPlanMode の呼び出しを審査役に回し、判定を PreToolUse の応答に写す。
# 審査役の打ち切り（600 秒）より長くとり、外側で打ち切られて審査役が孤児化するのを防ぐ。
# shellcheck disable=SC2088
pre_plan_review_command='~/.agents/.claude/scripts/hook-pre-plan-review.sh'
pre_plan_review_relative_path='.claude/scripts/hook-pre-plan-review.sh'
pre_plan_review_entry='{
  "matcher": "ExitPlanMode",
  "hooks": [
    {
      "type": "command",
      "command": "~/.agents/.claude/scripts/hook-pre-plan-review.sh",
      "timeout": 900,
      "statusMessage": "計画を Codex が審査中..."
    }
  ]
}'

expected_post_tool_use='[
  {
    "matcher": "Write|Edit",
    "hooks": [
      {
        "type": "command",
        "command": "~/.agents/.claude/scripts/hook-post-secret-scan.sh",
        "statusMessage": "シークレットスキャン中..."
      }
    ]
  }
]'

# 計画の自動承認フック。審査はせず、PreToolUse の審査が残した承認の記録を照らし合わせるだけなので、
# 審査役の打ち切りに合わせた長い timeout も、審査中の表示も要らない。
# shellcheck disable=SC2088
plan_review_command='~/.agents/.claude/scripts/hook-permission-plan-review.sh'
plan_review_relative_path='.claude/scripts/hook-permission-plan-review.sh'
expected_permission_request='[
  {
    "matcher": "ExitPlanMode",
    "hooks": [
      {
        "type": "command",
        "command": "~/.agents/.claude/scripts/hook-permission-plan-review.sh",
        "timeout": 30
      }
    ]
  }
]'

# hooks に登録してよいイベント名（jq の keys が返す昇順で並べる）。
expected_hook_events='PermissionRequest,PostToolUse,PreToolUse,SessionStart'

# Codex のユーザー層のフック定義（.codex/user-hooks.json）の期待値。
# herdr は matcher を持たない。Claude 側と同じく、~ で指したスクリプトが存在するときだけ実行する。
codex_herdr_entry='{
  "hooks": [
    {
      "type": "command",
      "command": "if [ -f ~/.codex/herdr-agent-state.sh ]; then bash ~/.codex/herdr-agent-state.sh session; fi",
      "timeout": 10
    }
  ]
}'
codex_philosophy_entry='{
  "matcher": "^(startup|clear|compact)$",
  "hooks": [
    {
      "type": "command",
      "command": "~/.agents/.claude/scripts/hook-session-start-philosophy.sh",
      "timeout": 10,
      "statusMessage": "作業方針を読み込み中..."
    }
  ]
}'
# 計画審査は Stop のたびに起動するため matcher を持たない。
# 審査役の打ち切りより長い 900 秒をとる。
expected_codex_stop='[
  {
    "hooks": [
      {
        "type": "command",
        "command": "~/.agents/.claude/scripts/hook-codex-stop-plan-review.sh",
        "timeout": 900,
        "statusMessage": "計画を Claude が審査中..."
      }
    ]
  }
]'
expected_codex_hook_events='SessionStart,Stop'
# user-hooks.json の command のうち、このリポジトリのスクリプトを指すもの（~/.agents/ で始まるもの）の件数。
expected_codex_repo_commands=2

pass_count=0
fail_count=0
skip_count=0
current_test=""

fail() {
    printf '  FAIL: %s\n' "$1"
    printf '%s' "${2:-}" | sed 's/^/        /'
    [ -n "${2:-}" ] && printf '\n'
    fail_count=$((fail_count + 1))
}

ok() {
    pass_count=$((pass_count + 1))
}

# 前提条件が満たせずケースを実行できなかったことを明示する。
# 黙って pass させると「検証された」と誤読されるため必ず出力する。
skip() {
    printf '  SKIP: %s\n' "$1"
    skip_count=$((skip_count + 1))
}

start_test() {
    current_test="$1"
    printf '\n== %s\n' "$current_test"
}

assert_eq() {
    local label="$1" expected="$2" actual="$3"
    if [ "$expected" = "$actual" ]; then
        ok
    else
        fail "$label" "expected: [$expected]
actual  : [$actual]"
    fi
}

assert_true() {
    local label="$1"
    if [ "$2" = "1" ]; then
        ok
    else
        fail "$label" "${3:-}"
    fi
}

fatal() {
    printf 'FATAL: %s\n' "$1" >&2
    exit 2
}

[ -d "$repo_root" ] || fatal "リポジトリルートがディレクトリではない: $repo_root"
repo_root="$(cd "$repo_root" && pwd -P)"
settings="${SESSION_START_HOOKS_SETTINGS:-$repo_root/.claude/settings.json}"
codex_hooks="$repo_root/.codex/user-hooks.json"
# command の "~/.agents/" はこのリポジトリを指す。
hook_file="$repo_root/$hook_relative_path"

# herdr エントリの command を実行する作業領域。
# 作業領域は、mktemp の終了コードと返したパスを確かめてから使い、消す trap はそのあとに張る。
# 確かめずに進むと、mktemp が失敗したときに作業領域が空文字列や実行中のディレクトリになり、
# 終了時の rm -rf がルート直下の相対パスや実行中のディレクトリを消すため。
if ! work="$(mktemp -d)"; then
    fatal "mktemp -d が失敗した（TMPDIR=${TMPDIR:-未設定}）"
fi
# cd "" は失敗せず実行中のディレクトリに留まるため、空文字列は解決より前に弾く。
[ -n "$work" ] || fatal "mktemp が空のパスを返した"
work_tmp_root="$(cd -- "${TMPDIR:-/tmp}" 2>/dev/null && pwd -P)" ||
    fatal "一時ディレクトリを解決できない: ${TMPDIR:-/tmp}"
work_real="$(cd -- "$work" 2>/dev/null && pwd -P)" ||
    fatal "mktemp が返したパスを解決できない: $work"
# 区切りの / まで含めて照合し、/tmp/a と /tmp/ab を取り違えない。TMPDIR そのものも弾く。
case "$work_real" in
    "$work_tmp_root"/?*) ;;
    *) fatal "一時ディレクトリの配下にない: $work_real" ;;
esac
# 作業領域が実行中のディレクトリやリポジトリのルートと一致するか、その上位にあれば、
# 消したときにそれらも消えるため使わない。
for work_keep in "$(pwd -P)" "$repo_root"; do
    case "$work_keep/" in
        "$work_real"/*) fatal "消してはいけないディレクトリと一致するか、その上位にある: $work_real（$work_keep）" ;;
    esac
done
# 作業領域の下を HOME として command を実行し、スタブの中にも記録先のパスを単引用符で埋め込む。
# 想定する HOME は空白・グロブ文字・引用符を含まない絶対パスなので、作業領域もそれに限る。
case "$work_real" in
    *[!A-Za-z0-9/._-]*) fatal "作業領域のパスに、HOME として想定しない文字がある: $work_real" ;;
esac
work="$work_real"
trap 'rm -rf "$work"' EXIT
case_seq=0

# 検査対象のファイルのバイト列。ファイルが無い場合も、比較が空文字列同士で
# 素通りしないよう明示的な値を返す。
snapshot_file() {
    if [ -f "$1" ]; then
        sha1sum < "$1"
    else
        printf 'missing: %s\n' "$1"
    fi
}

snapshot_settings() {
    snapshot_file "$settings"
    snapshot_file "$codex_hooks"
}

settings_before="$(snapshot_settings)"

# 前提の判定は名前の存在確認だけで済ませず、本テストが使う機能
# （any/2・正規表現・オブジェクトの順序非依存な等価比較）を実際に評価させる。
jq_usable=0
if command -v jq >/dev/null 2>&1; then
    probe="$(jq -n -c '[("a b" | test("\\S")), ("  " | test("\\S") | not),
        any([1, 2][]; . == 2), ({"a": 1, "b": 2} == {"b": 2, "a": 1})] | all' 2>/dev/null)"
    [ "$probe" = "true" ] && jq_usable=1
fi

# jq の失敗（JSON の破損など）は stderr ごと実測値に含め、期待値との不一致として現れるようにする。
jq_settings() {
    jq "$@" "$settings" 2>&1
}

jq_codex_hooks() {
    jq "$@" "$codex_hooks" 2>&1
}

canonical() {
    jq -S -c . <<<"$1"
}

# 作業方針フックを含む SessionStart エントリの一覧。$c は jq の変数。
# shellcheck disable=SC2016
entries_def='def entries:
    [.hooks.SessionStart[]?
     | select(type == "object")
     | select(any(.hooks[]?; type == "object" and .command == $c))];'

# ---------------------------------------------------------------------------
# 前提
# ---------------------------------------------------------------------------

start_test "前提: jq が使える"
if [ "$jq_usable" = "1" ]; then
    ok
else
    skip "jq が使える状態でないため、settings.json の内容を検査するケースをすべて実行できない"
fi

# ---------------------------------------------------------------------------
# settings.json の構造
# ---------------------------------------------------------------------------

start_test "settings.json がただ 1 つの JSON オブジェクトとして読める"
if [ "$jq_usable" = "1" ]; then
    assert_eq "JSON 値が 1 つで、オブジェクトである" "true" \
        "$(jq_settings -s -c 'length == 1 and (.[0] | type == "object")')"
else
    skip "jq が使えない"
fi

start_test "hooks.SessionStart が配列である"
if [ "$jq_usable" = "1" ]; then
    assert_eq "SessionStart の型" "array" "$(jq_settings -r '.hooks.SessionStart | type')"
else
    skip "jq が使えない"
fi

start_test "SessionStart に、スクリプトがあるときだけ実行する herdr エントリが、matcher \"*\"・timeout 10 のままちょうど 1 件ある"
if [ "$jq_usable" = "1" ]; then
    # $e は jq の変数。
    # shellcheck disable=SC2016
    assert_eq "herdr エントリと等しいエントリの件数" "1" \
        "$(jq_settings -r --argjson e "$herdr_entry" \
            '[.hooks.SessionStart[]? | select(. == $e)] | length')"
else
    skip "jq が使えない"
fi

# ---------------------------------------------------------------------------
# 作業方針フックの登録
# ---------------------------------------------------------------------------

start_test "SessionStart に作業方針フックのエントリがちょうど 1 件ある"
if [ "$jq_usable" = "1" ]; then
    assert_eq "作業方針フックを含むエントリの件数" "1" \
        "$(jq_settings -r --arg c "$hook_command" "$entries_def"' entries | length')"
else
    skip "jq が使えない"
fi

start_test "作業方針フックのエントリが仕様どおりの値を持つ"
if [ "$jq_usable" = "1" ]; then
    assert_eq "matcher が完全一致する" "$hook_matcher" \
        "$(jq_settings -r --arg c "$hook_command" "$entries_def"' entries[0].matcher')"
    assert_eq "hooks の要素が 1 つ" "1" \
        "$(jq_settings -r --arg c "$hook_command" "$entries_def"' entries[0].hooks | length')"
    assert_eq "type が command" "command" \
        "$(jq_settings -r --arg c "$hook_command" "$entries_def"' entries[0].hooks[0].type')"
    assert_eq "先頭の hook の command が作業方針フック" "$hook_command" \
        "$(jq_settings -r --arg c "$hook_command" "$entries_def"' entries[0].hooks[0].command')"
    assert_eq "timeout が数値の 10" "true" \
        "$(jq_settings -r --arg c "$hook_command" "$entries_def"'
            entries[0].hooks[0].timeout | type == "number" and . == 10')"
    assert_eq "statusMessage が空白以外の文字を含む文字列" "true" \
        "$(jq_settings -r --arg c "$hook_command" "$entries_def"'
            entries[0].hooks[0].statusMessage
            | if type == "string" then test("\\S") else false end')"
else
    skip "jq が使えない"
fi

start_test "作業方針フックの command が hooks 全体で 1 回だけ現れる"
# 別のイベントへの重複登録や、絶対パス表記での二重登録も二重注入になる。
if [ "$jq_usable" = "1" ]; then
    assert_eq "hook-session-start-philosophy.sh を含む command の件数" "1" \
        "$(jq_settings -r '[.hooks | .. | objects | .command? | strings
            | select(contains("hook-session-start-philosophy.sh"))] | length')"
else
    skip "jq が使えない"
fi

# ---------------------------------------------------------------------------
# 他の hooks の不変性
# ---------------------------------------------------------------------------

start_test "PreToolUse は境界チェックと計画審査フックの 2 件だけである"
# 個別のエントリの検査だけでは、3 件目のエントリが足されても気づけないため件数も固定する。
if [ "$jq_usable" = "1" ]; then
    assert_eq "PreToolUse の型" "array" "$(jq_settings -r '.hooks.PreToolUse | type')"
    assert_eq "PreToolUse の件数" "2" "$(jq_settings -r '.hooks.PreToolUse | length')"
else
    skip "jq が使えない"
fi

start_test "PreToolUse の境界チェック（Write|Edit）のエントリが内容を変えずにちょうど 1 件ある"
if [ "$jq_usable" = "1" ]; then
    # $e は jq の変数。
    # shellcheck disable=SC2016
    assert_eq "境界チェックのエントリと等しいエントリの件数" "1" \
        "$(jq_settings -r --argjson e "$pre_boundary_entry" \
            '[.hooks.PreToolUse[]? | select(. == $e)] | length')"
else
    skip "jq が使えない"
fi

start_test "PostToolUse の件数と内容が変わらない"
if [ "$jq_usable" = "1" ]; then
    assert_eq "PostToolUse の件数" "1" "$(jq_settings -r '.hooks.PostToolUse | length')"
    assert_eq "PostToolUse の内容" "$(canonical "$expected_post_tool_use")" \
        "$(jq_settings -S -c '.hooks.PostToolUse')"
else
    skip "jq が使えない"
fi

# ---------------------------------------------------------------------------
# 計画審査フックの登録
# ---------------------------------------------------------------------------

start_test "PreToolUse に ExitPlanMode を対象とする計画審査フックのエントリが仕様どおりちょうど 1 件ある"
# matcher の拡大（全ツールの呼び出しを審査に回す）や、審査役の打ち切りより短い timeout も、
# エントリ全体の等価比較で不一致として現れる。
if [ "$jq_usable" = "1" ]; then
    # $e は jq の変数。
    # shellcheck disable=SC2016
    assert_eq "計画審査フックのエントリと等しいエントリの件数" "1" \
        "$(jq_settings -r --argjson e "$pre_plan_review_entry" \
            '[.hooks.PreToolUse[]? | select(. == $e)] | length')"
    assert_eq "matcher が ExitPlanMode の PreToolUse エントリの件数" "1" \
        "$(jq_settings -r '[.hooks.PreToolUse[]? | select(type == "object" and .matcher == "ExitPlanMode")] | length')"
else
    skip "jq が使えない"
fi

start_test "計画審査フックの command が hooks 全体で 1 回だけ現れる"
if [ "$jq_usable" = "1" ]; then
    assert_eq "hook-pre-plan-review.sh を含む command の件数" "1" \
        "$(jq_settings -r '[.hooks | .. | objects | .command? | strings
            | select(contains("hook-pre-plan-review.sh"))] | length')"
else
    skip "jq が使えない"
fi

start_test "計画審査フックの command が指す本体がリポジトリに実行権限付きで実在する"
assert_true "通常ファイルとして存在し、実行権限がある" \
    "$([ -f "$repo_root/$pre_plan_review_relative_path" ] && [ -x "$repo_root/$pre_plan_review_relative_path" ] && echo 1 || echo 0)" \
    "path: $repo_root/$pre_plan_review_relative_path (command: $pre_plan_review_command)"

start_test "PermissionRequest に ExitPlanMode を対象とする計画の自動承認フックのエントリが、timeout 30・statusMessage なしでちょうど 1 件だけある"
# 件数と内容をまとめて固定する。matcher の拡大（全ツールの承認を自動承認の対象にする）も、
# ここで不一致として現れる。
if [ "$jq_usable" = "1" ]; then
    assert_eq "PermissionRequest の型" "array" "$(jq_settings -r '.hooks.PermissionRequest | type')"
    assert_eq "PermissionRequest の件数" "1" "$(jq_settings -r '.hooks.PermissionRequest | length')"
    assert_eq "PermissionRequest の内容" "$(canonical "$expected_permission_request")" \
        "$(jq_settings -S -c '.hooks.PermissionRequest')"
else
    skip "jq が使えない"
fi

start_test "計画の自動承認フックの command が hooks 全体で 1 回だけ現れる"
if [ "$jq_usable" = "1" ]; then
    assert_eq "hook-permission-plan-review.sh を含む command の件数" "1" \
        "$(jq_settings -r '[.hooks | .. | objects | .command? | strings
            | select(contains("hook-permission-plan-review.sh"))] | length')"
else
    skip "jq が使えない"
fi

start_test "計画の自動承認フックの command が指す本体がリポジトリに実行権限付きで実在する"
assert_true "通常ファイルとして存在し、実行権限がある" \
    "$([ -f "$repo_root/$plan_review_relative_path" ] && [ -x "$repo_root/$plan_review_relative_path" ] && echo 1 || echo 0)" \
    "path: $repo_root/$plan_review_relative_path (command: $plan_review_command)"

start_test "SessionStart のエントリは herdr と作業方針フックの 2 件だけである"
# 個別のエントリの検査だけでは、3 件目のエントリが足されても気づけないため件数も固定する。
if [ "$jq_usable" = "1" ]; then
    assert_eq "SessionStart の件数" "2" "$(jq_settings -r '.hooks.SessionStart | length')"
else
    skip "jq が使えない"
fi

# ---------------------------------------------------------------------------
# Stop フックの非登録
# ---------------------------------------------------------------------------

start_test "hooks に Stop のキーが無い"
# 空配列や null の Stop も、登録が残っているものとして扱う。キーごと無い状態だけを正とする。
if [ "$jq_usable" = "1" ]; then
    assert_eq "hooks が Stop のキーを持たない" "false" \
        "$(jq_settings -r '.hooks | has("Stop")')"
else
    skip "jq が使えない"
fi

start_test "hooks に登録されているイベントは PermissionRequest・PostToolUse・PreToolUse・SessionStart のちょうど 4 つである"
# hooks がオブジェクトでない場合、keys は jq のエラーになり、期待値との不一致として現れる。
if [ "$jq_usable" = "1" ]; then
    assert_eq "hooks のキーの集合" "$expected_hook_events" \
        "$(jq_settings -r '.hooks | keys | join(",")')"
else
    skip "jq が使えない"
fi

start_test "Stop フックのスクリプトが hooks のどのイベントにも登録されていない"
# Stop のキーを消しても、同じスクリプトを別のイベントへ移せば記録は続くため、command 全体を見る。
if [ "$jq_usable" = "1" ]; then
    assert_eq "hook-stop- を含む command の件数" "0" \
        "$(jq_settings -r '[.hooks | .. | objects | .command? | strings
            | select(contains("hook-stop-"))] | length')"
else
    skip "jq が使えない"
fi

# ---------------------------------------------------------------------------
# フック本体と Codex 側の構成
# ---------------------------------------------------------------------------

start_test "command が指すフック本体がリポジトリに実行権限付きで実在する"
assert_true "通常ファイルとして存在する" \
    "$([ -f "$hook_file" ] && echo 1 || echo 0)" "path: $hook_file"
assert_true "実行権限がある" \
    "$([ -f "$hook_file" ] && [ -x "$hook_file" ] && echo 1 || echo 0)" "path: $hook_file"

start_test "settings.json に共有メモリ基盤の clone のパスと、その位置を渡す変数名が現れない"
# jq を通さず生のバイト列を見る: hooks 以外のキーやコメント風の文字列も含めて、
# どこにも残っていないことを確かめる。
if [ -f "$settings" ]; then
    while IFS= read -r needle; do
        [ -n "$needle" ] || continue
        assert_eq "\"$needle\" を含む行の数" "0" \
            "$(grep -c -F -- "$needle" "$settings" || true)"
    done <<EOF
$forbidden_in_settings
EOF
else
    fail "settings.json が無い" "path: $settings"
fi

start_test "settings.json と .codex/user-hooks.json のどちらにも /home/ で始まる herdr のパスが現れない"
# jq を通さず生のバイト列を見る: ユーザー名を直書きした絶対パスが、どのキーにも残っていないことを確かめる。
for herdr_config in "$settings" "$codex_hooks"; do
    if [ -f "$herdr_config" ]; then
        assert_eq "$herdr_config で /home/ に続けて herdr を含む行の数" "0" \
            "$(grep -c -E -- '/home/[^"]*herdr' "$herdr_config" || true)"
    else
        fail "設定ファイルが無い" "path: $herdr_config"
    fi
done

start_test "リポジトリに .codex/hooks.json が存在しない"
# -e はリンク切れのシンボリックリンクを見逃すため -L も確かめる。
assert_true ".codex/hooks.json が無い" \
    "$([ ! -e "$repo_root/.codex/hooks.json" ] && [ ! -L "$repo_root/.codex/hooks.json" ] && echo 1 || echo 0)" \
    "path: $repo_root/.codex/hooks.json"

# ---------------------------------------------------------------------------
# Codex のユーザー層のフック定義（.codex/user-hooks.json）
# ---------------------------------------------------------------------------

start_test ".codex/user-hooks.json がただ 1 つの JSON オブジェクトとして読める"
# ファイルが無い・壊れている場合は jq のエラー文が実測値に入り、不一致として現れる。
if [ "$jq_usable" = "1" ]; then
    assert_eq "JSON 値が 1 つで、オブジェクトである" "true" \
        "$(jq_codex_hooks -s -c 'length == 1 and (.[0] | type == "object")')"
else
    skip "jq が使えない"
fi

start_test ".codex/user-hooks.json の hooks に登録されているイベントは SessionStart と Stop のちょうど 2 つである"
if [ "$jq_usable" = "1" ]; then
    assert_eq "hooks のキーの集合" "$expected_codex_hook_events" \
        "$(jq_codex_hooks -r '.hooks | keys | join(",")')"
else
    skip "jq が使えない"
fi

start_test ".codex/user-hooks.json の SessionStart は herdr と作業方針フックの 2 件だけである"
if [ "$jq_usable" = "1" ]; then
    assert_eq "SessionStart の型" "array" "$(jq_codex_hooks -r '.hooks.SessionStart | type')"
    assert_eq "SessionStart の件数" "2" "$(jq_codex_hooks -r '.hooks.SessionStart | length')"
else
    skip "jq が使えない"
fi

start_test ".codex/user-hooks.json の SessionStart に、スクリプトがあるときだけ実行する herdr のエントリが、matcher を持たず timeout 10 のままちょうど 1 件ある"
if [ "$jq_usable" = "1" ]; then
    # $e は jq の変数。
    # shellcheck disable=SC2016
    assert_eq "herdr エントリと等しいエントリの件数" "1" \
        "$(jq_codex_hooks -r --argjson e "$codex_herdr_entry" \
            '[.hooks.SessionStart[]? | select(. == $e)] | length')"
else
    skip "jq が使えない"
fi

start_test ".codex/user-hooks.json の SessionStart に、startup・clear・compact を対象とする作業方針フックのエントリが仕様どおりちょうど 1 件ある"
if [ "$jq_usable" = "1" ]; then
    # $e は jq の変数。
    # shellcheck disable=SC2016
    assert_eq "作業方針フックのエントリと等しいエントリの件数" "1" \
        "$(jq_codex_hooks -r --argjson e "$codex_philosophy_entry" \
            '[.hooks.SessionStart[]? | select(. == $e)] | length')"
else
    skip "jq が使えない"
fi

start_test ".codex/user-hooks.json の Stop は、matcher を持たない計画審査フックのエントリ 1 件だけである"
if [ "$jq_usable" = "1" ]; then
    assert_eq "Stop の型" "array" "$(jq_codex_hooks -r '.hooks.Stop | type')"
    assert_eq "Stop の件数" "1" "$(jq_codex_hooks -r '.hooks.Stop | length')"
    assert_eq "Stop の内容" "$(canonical "$expected_codex_stop")" \
        "$(jq_codex_hooks -S -c '.hooks.Stop')"
else
    skip "jq が使えない"
fi

start_test ".codex/user-hooks.json の ~/.agents/ で始まる command が指すスクリプトが、リポジトリに実行権限付きで実在する"
if [ "$jq_usable" = "1" ]; then
    codex_repo_command_count=0
    # 1 行に 1 つ、~/.agents/ を除いたリポジトリ内の相対パスを出す。
    # jq の失敗時はエラー文をパスとして数えないよう、終了コードで分ける。
    if codex_repo_commands="$(jq_codex_hooks -r '[.hooks | .. | objects | .command? | strings
        | select(startswith("~/.agents/")) | ltrimstr("~/.agents/")] | .[]')"; then
        while IFS= read -r rel; do
            [ -n "$rel" ] || continue
            codex_repo_command_count=$((codex_repo_command_count + 1))
            assert_true "$rel が通常ファイルとして存在し、実行権限がある" \
                "$([ -f "$repo_root/$rel" ] && [ -x "$repo_root/$rel" ] && echo 1 || echo 0)" \
                "path: $repo_root/$rel"
        done <<EOF
$codex_repo_commands
EOF
    else
        fail "user-hooks.json から command を取り出せる" "$codex_repo_commands"
    fi
    # 収集が壊れて 0 件になると上のループは素通りするため、件数も固定する。
    assert_eq "command のうち ~/.agents/ で始まるものの件数" "$expected_codex_repo_commands" "$codex_repo_command_count"
else
    skip "jq が使えない"
fi

# ---------------------------------------------------------------------------
# herdr エントリの command の振る舞い
# ---------------------------------------------------------------------------
# 設定から取り出した command を一字も変えずに、HOME を作業領域内のディレクトリへ向けて
# sh と bash で実行する。command が ~ で指すスクリプトは HOME の下に解決されるため、
# HOME の下にスタブを置くかどうかで「スクリプトがある」「無い」の両方を作れる。
# 実機のスクリプトを起動しないよう、command がスクリプトを ~ で始まるパスだけで指していることを
# 確かめてから実行する。

# hooks 全体から herdr のスクリプトを含む command をすべて取り出す（1 行に 1 つ）。
# $1 は jq_settings か jq_codex_hooks。
herdr_commands() {
    "$1" -r '[.hooks | .. | objects | .command? | strings
        | select(contains("herdr-agent-state.sh"))] | .[]'
}

# 新しいケース用の作業ディレクトリを作り、パスを出力する。
# コマンド置換の中で呼ぶと連番の更新が呼び出し元に残らないため、
# 呼び出し元で case_seq を進めてから呼ぶ。
new_case_dir() {
    mkdir "$work/case-$case_seq" && printf '%s\n' "$work/case-$case_seq"
}

# 受け取った引数・標準入力を記録し、指定の終了コードで終わるスタブを書く。
# 呼ばれるたびに calls へ 1 行足し、呼ばれた回数を数えられるようにする。
# $1: スタブのパス  $2: 記録先ディレクトリ  $3: 終了コード
write_herdr_stub() {
    {
        printf '#!/bin/sh\n'
        printf 'echo called >> '"'"'%s/calls'"'"'\n' "$2"
        printf 'printf '"'"'%%s\\n'"'"' "$#" > '"'"'%s/args'"'"'\n' "$2"
        # スタブの本文として "$@" と "$a" をそのまま書き出すため、展開させない。
        # shellcheck disable=SC2016
        printf 'for a in "$@"; do printf '"'"'%%s\\n'"'"' "$a"; done >> '"'"'%s/args'"'"'\n' "$2"
        printf 'cat > '"'"'%s/stdin'"'"'\n' "$2"
        printf 'exit %s\n' "$3"
    } > "$1" && chmod +x "$1"
}

# HOME の下の所定の位置にスタブを置く。
# $1: HOME  $2: HOME からの相対パス  $3: 記録先ディレクトリ  $4: 終了コード
place_herdr_stub() {
    mkdir -p "$(dirname "$1/$2")" "$3" && write_herdr_stub "$1/$2" "$3" "$4"
}

# HOME の下に、スクリプトの親ディレクトリだけを作る（スクリプトは置かない）。
# $1: HOME  $2: HOME からの相対パス
prepare_empty_home() {
    mkdir -p "$(dirname "$1/$2")"
}

# command を一字も変えずに実行し、終了コードを出力する。
# 環境は継承させず、HOME だけを作業領域内のディレクトリにして渡す。
# $1: シェル  $2: command  $3: 標準入力のファイル  $4: HOME  $5: 標準出力・標準エラーの記録先ディレクトリ
run_herdr_command() {
    mkdir -p "$5"
    env -i PATH="$PATH" HOME="$4" "$1" -c "$2" \
        < "$3" > "$5/stdout" 2> "$5/stderr"
    printf '%s\n' "$?"
}

# 記録先の calls の行数（スタブが呼ばれた回数）。calls が無ければ 0。
herdr_call_count() {
    if [ -f "$1/calls" ]; then
        grep -c '' < "$1/calls"
    else
        printf '0\n'
    fi
}

# フックが受け取る標準入力の例。複数行と非 ASCII を含め、途中で切れたら比較で現れるようにする。
herdr_stdin="$work/herdr-stdin.json"
printf '{"session_id":"abc","hook_event_name":"SessionStart","source":"startup"}\n2 行目の値\n' > "$herdr_stdin"

# $1: 表示名  $2: jq_settings か jq_codex_hooks  $3: スクリプトの HOME からの相対パス
check_herdr_command() {
    local side="$1" reader="$2" rel="$3"
    local commands command tilde_path rest runnable=1 not_runnable shell
    local case_dir home other_home rc expected_rc

    # command に書かれる文字列そのものと比較するため、~ は展開させない。
    # shellcheck disable=SC2088
    tilde_path="~/$rel"
    not_runnable="command がスクリプトを $tilde_path だけで指していないため、実機のスクリプトを起動しないよう実行しない"

    start_test "$side の herdr エントリの command がちょうど 1 つあり、スクリプトを ~ で始まるパスだけで指す"
    if ! commands="$(herdr_commands "$reader")"; then
        fail "command を取り出せる" "$commands"
        runnable=0
    fi
    assert_eq "herdr-agent-state.sh を含む command の件数" "1" \
        "$(printf '%s' "$commands" | grep -c '' || true)"
    [ "$(printf '%s' "$commands" | grep -c '' || true)" = "1" ] || runnable=0
    command="$(printf '%s\n' "$commands" | head -n 1)"
    assert_true "command が空でない" \
        "$([ -n "$command" ] && echo 1 || echo 0)"
    [ -n "$command" ] || runnable=0
    assert_true "command が $tilde_path を含む" \
        "$(case "$command" in *"$tilde_path"*) echo 1 ;; *) echo 0 ;; esac)" \
        "command: $command"
    case "$command" in
        *"$tilde_path"*) ;;
        *) runnable=0 ;;
    esac
    # ~ で始まるパスをすべて取り除いても herdr のスクリプト名が残るなら、別の書き方の参照がある。
    rest="${command//"$tilde_path"/}"
    assert_true "command の中のスクリプトへの参照がすべて $tilde_path である" \
        "$(case "$rest" in *herdr-agent-state.sh*) echo 0 ;; *) echo 1 ;; esac)" \
        "command: $command"
    case "$rest" in
        *herdr-agent-state.sh*) runnable=0 ;;
    esac

    for shell in sh bash; do
        if ! command -v "$shell" >/dev/null 2>&1 || [ "$("$shell" -c 'echo ok' 2>/dev/null)" != "ok" ]; then
            skip "$shell が使えないため、$side の herdr エントリの command を $shell で実行できない"
            continue
        fi

        start_test "$side の herdr エントリの command は、HOME の下にスクリプトが無いとき $shell で何も出力せず終了コード 0 で終わる"
        if [ "$runnable" = "1" ]; then
            case_seq=$((case_seq + 1))
            case_dir="$(new_case_dir)" || fatal "ケースのディレクトリを作れない"
            home="$case_dir/home"
            prepare_empty_home "$home" "$rel" || fatal "HOME を作れない: $home"
            # ディレクトリはあり、スクリプトだけが無い状態にする。
            assert_true "HOME の下のスクリプトの位置に何も無く、その親ディレクトリはある" \
                "$([ -d "$(dirname "$home/$rel")" ] && [ ! -e "$home/$rel" ] && [ ! -L "$home/$rel" ] && echo 1 || echo 0)" \
                "path: $home/$rel"
            rc="$(run_herdr_command "$shell" "$command" "$herdr_stdin" "$home" "$case_dir/run")"
            assert_eq "終了コード" "0" "$rc"
            assert_eq "標準出力" "" "$(cat "$case_dir/run/stdout")"
            assert_eq "標準エラー" "" "$(cat "$case_dir/run/stderr")"
        else
            fail "$not_runnable" "command: $command"
        fi

        for expected_rc in 0 3; do
            start_test "$side の herdr エントリの command は、HOME の下にスクリプトがあるとき $shell で引数 session だけを付けて実行し、標準入力を渡し、終了コード $expected_rc をそのまま返す"
            if [ "$runnable" != "1" ]; then
                fail "$not_runnable" "command: $command"
                continue
            fi
            case_seq=$((case_seq + 1))
            case_dir="$(new_case_dir)" || fatal "ケースのディレクトリを作れない"
            home="$case_dir/home"
            place_herdr_stub "$home" "$rel" "$case_dir/record" "$expected_rc" ||
                fatal "スタブを書けない: $home/$rel"
            rc="$(run_herdr_command "$shell" "$command" "$herdr_stdin" "$home" "$case_dir/run")"
            assert_eq "終了コード" "$expected_rc" "$rc"
            assert_eq "スクリプトが呼ばれた回数" "1" "$(herdr_call_count "$case_dir/record")"
            # 1 行目が引数の個数、続く行が各引数。
            assert_eq "スクリプトが受け取った引数" "1
session" "$(cat "$case_dir/record/args" 2>&1)"
            assert_true "スクリプトが受け取った標準入力がフックの標準入力とバイト単位で一致する" \
                "$(cmp -s "$herdr_stdin" "$case_dir/record/stdin" && echo 1 || echo 0)" \
                "stdin: $(cat "$case_dir/record/stdin" 2>&1)"
        done

        start_test "$side の herdr エントリの command は、HOME を別のディレクトリに変えると $shell でそのディレクトリの下のスクリプトを実行し、他の HOME のスクリプトは実行しない"
        if [ "$runnable" != "1" ]; then
            fail "$not_runnable" "command: $command"
            continue
        fi
        # スタブを置いた HOME（終了コード 5）、置いていない HOME、別のスタブを置いた HOME（終了コード 6）を並べ、
        # どの HOME で実行したかによって、呼ばれるスタブと終了コードが変わることを確かめる。
        case_seq=$((case_seq + 1))
        case_dir="$(new_case_dir)" || fatal "ケースのディレクトリを作れない"
        home="$case_dir/home-with-stub"
        other_home="$case_dir/home-with-other-stub"
        place_herdr_stub "$home" "$rel" "$case_dir/record" 5 || fatal "スタブを書けない: $home/$rel"
        place_herdr_stub "$other_home" "$rel" "$case_dir/other-record" 6 ||
            fatal "スタブを書けない: $other_home/$rel"
        prepare_empty_home "$case_dir/home-without-stub" "$rel" ||
            fatal "HOME を作れない: $case_dir/home-without-stub"
        assert_true "スタブを置いていない HOME の下のスクリプトの位置に何も無い" \
            "$([ ! -e "$case_dir/home-without-stub/$rel" ] && [ ! -L "$case_dir/home-without-stub/$rel" ] && echo 1 || echo 0)" \
            "path: $case_dir/home-without-stub/$rel"

        rc="$(run_herdr_command "$shell" "$command" "$herdr_stdin" "$case_dir/home-without-stub" "$case_dir/run-without-stub")"
        assert_eq "スタブを置いていない HOME で実行したときの終了コード" "0" "$rc"
        assert_eq "スタブを置いていない HOME で実行したときの標準出力" "" "$(cat "$case_dir/run-without-stub/stdout")"
        assert_eq "スタブを置いていない HOME で実行したときの標準エラー" "" "$(cat "$case_dir/run-without-stub/stderr")"
        assert_eq "スタブを置いていない HOME で実行したとき、他の HOME のスタブが呼ばれた回数" "0 0" \
            "$(herdr_call_count "$case_dir/record") $(herdr_call_count "$case_dir/other-record")"

        rc="$(run_herdr_command "$shell" "$command" "$herdr_stdin" "$home" "$case_dir/run-with-stub")"
        assert_eq "スタブを置いた HOME で実行したときの終了コード" "5" "$rc"
        assert_eq "スタブを置いた HOME で実行したとき、その HOME と別の HOME のスタブが呼ばれた回数" "1 0" \
            "$(herdr_call_count "$case_dir/record") $(herdr_call_count "$case_dir/other-record")"

        rc="$(run_herdr_command "$shell" "$command" "$herdr_stdin" "$other_home" "$case_dir/run-with-other-stub")"
        assert_eq "別のスタブを置いた HOME で実行したときの終了コード" "6" "$rc"
        assert_eq "別のスタブを置いた HOME で実行したとき、最初の HOME と別の HOME のスタブが呼ばれた回数" "1 1" \
            "$(herdr_call_count "$case_dir/record") $(herdr_call_count "$case_dir/other-record")"
        assert_eq "別のスタブを置いた HOME のスクリプトが受け取った引数" "1
session" "$(cat "$case_dir/other-record/args" 2>&1)"
    done
}

if [ "$jq_usable" = "1" ]; then
    check_herdr_command "settings.json" jq_settings "$herdr_script_rel"
    check_herdr_command ".codex/user-hooks.json" jq_codex_hooks "$codex_herdr_script_rel"
else
    start_test "herdr エントリの command の振る舞い"
    skip "jq が使えない"
fi

# ---------------------------------------------------------------------------
# 事後スナップショット比較
# ---------------------------------------------------------------------------

start_test "テスト実行を通じて settings.json と .codex/user-hooks.json が変化しない"
assert_eq "settings.json と user-hooks.json のハッシュが実行前後で一致" "$settings_before" "$(snapshot_settings)"

# ---------------------------------------------------------------------------
printf '\n---------------------------------------------\n'
printf 'passed: %d  failed: %d  skipped: %d\n' "$pass_count" "$fail_count" "$skip_count"

if [ "$fail_count" -gt 0 ]; then
    exit 1
fi
exit 0
