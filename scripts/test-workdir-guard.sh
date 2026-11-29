#!/usr/bin/env bash
# scripts/ 配下のシェルのテストが、作業領域を安全に作って消すことの検査
#
# 実行: scripts/test-workdir-guard.sh
#
# 契約: テストが消すのは、そのテスト自身が mktemp で作り、一時ディレクトリの
# 配下にあると確かめたディレクトリだけである。これを 2 つの面から確かめる。
#   静的検査 : scripts/test-*.sh に、cd へ mktemp の結果を直接渡す行と、
#              mktemp の終了コードを確かめずに結果を受ける行が無い
#   振る舞い : 対象の 5 本を、壊れた TMPDIR と、おかしなパスを返す mktemp の下で
#              実行し、ケースを 1 件も実行せず、何も変えずに非 0 で終わる
#
# 静的検査で受け入れる形は次の 2 つだけである（NAME は変数名）。
#   NAME="$(mktemp ...)" || <true と : 以外の処理>
#   if ! NAME="$(mktemp ...)"; then
# local / declare などを前に付けた形は、それらの終了コードで mktemp の失敗が
# 隠れるため受け入れない。
#
# 振る舞いの検査で実行する対象は、ガードを持たなければルート直下や実行中の
# ディレクトリへ書き込み・削除をするテストである。そのため 3 重に隔離する。
#   1. 環境の遮断   : 対象は env -i で起動し、HOME・TMPDIR・PATH を明示する。
#                     対象は使い捨ての複製として、この検査の作業領域に置く
#   2. 起動前ガード : 複製・実行場所・TMPDIR が作業領域の配下にあることを、
#                     起動のたびに確かめる。違反は exit 2 で即座に中断する
#   3. 事後比較     : 実行場所・TMPDIR の親・ルート直下を実行前後で比べる
# さらに、静的検査を通らない対象は振る舞いの検査で起動しない（SKIP として表示する）。
# 静的検査を通らない版は、壊れた TMPDIR の下で作業領域を実行中のディレクトリや
# ルート直下に取るおそれがあるため。
#
# 対象はテストからの差し替え用に環境変数で変えられる（ハーネスの自己検査・変異試験用）。
#   TEST_WORKDIR_GUARD_SCRIPTS_DIR : 静的検査で走査し、対象を探すディレクトリ（既定: このファイルの位置）
#   TEST_WORKDIR_GUARD_TARGETS     : 対象のファイル名（空白区切り。既定: 下記の 5 本）

set -uo pipefail

# 正規表現の照合と sort の並びをロケールから独立させる。
export LC_ALL=C

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
scan_dir="${TEST_WORKDIR_GUARD_SCRIPTS_DIR:-$script_dir}"
targets_spec="${TEST_WORKDIR_GUARD_TARGETS:-test-check-skill-sync.sh test-agent-rate-status.sh test-claude-rate-status.sh test-deploy.sh test-claude-statusline.sh}"
read -r -a targets <<< "$targets_spec"
bash_bin="$(command -v bash)"
real_repo="$(cd "$script_dir/.." && pwd -P)"
real_home="${HOME:-}"

# ---------------------------------------------------------------------------
# この検査自身の作業領域
# ---------------------------------------------------------------------------
# この検査も、対象に求めるのと同じ手順で作業領域を作る。
# mktemp の失敗、または一時ディレクトリの配下にないパスでは、何も消さずに止まる。

die_workdir() {
    printf '作業領域を作れませんでした: %s\n' "$1" >&2
    exit 1
}

if ! work="$(mktemp -d)"; then
    die_workdir "mktemp -d が失敗しました（TMPDIR=${TMPDIR:-未設定}）"
fi
# cd "" は失敗せず実行中のディレクトリに留まるため、空文字列は解決より前に弾く。
[ -n "$work" ] || die_workdir "mktemp が空のパスを返しました"
tmp_root="$(cd -- "${TMPDIR:-/tmp}" 2>/dev/null && pwd -P)" ||
    die_workdir "一時ディレクトリを解決できません: ${TMPDIR:-/tmp}"
work_real="$(cd -- "$work" 2>/dev/null && pwd -P)" ||
    die_workdir "mktemp が返したパスを解決できません: $work"
# 区切りの / まで含めて照合し、/tmp/a と /tmp/ab を取り違えない。TMPDIR そのものも弾く。
case "$work_real" in
    "$tmp_root"/?*) ;;
    *) die_workdir "一時ディレクトリの配下にありません: $work_real" ;;
esac
cwd_real="$(pwd -P)" || die_workdir "実行中のディレクトリを解決できません"
repo_root_real="$(cd -- "$script_dir/.." 2>/dev/null && pwd -P)" ||
    die_workdir "リポジトリのルートを解決できません: $script_dir/.."
# 作業領域が実行中のディレクトリやリポジトリのルートと一致するか、その上位にあれば、
# 消したときにそれらも消えるため使わない。
for work_keep in "$cwd_real" "$repo_root_real"; do
    case "$work_keep/" in
        "$work_real"/*) die_workdir "消してはいけないディレクトリと一致するか、その上位にあります: $work_real（$work_keep）" ;;
    esac
done
work="$work_real"
trap 'chmod -R u+rwX "$work" 2>/dev/null; rm -rf "$work"' EXIT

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
# 黙って pass させると「実行された」と誤読されるため必ず出力する。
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

# ---------------------------------------------------------------------------
# 静的検査の判定
# ---------------------------------------------------------------------------

name_re='[A-Za-z_][A-Za-z0-9_]*'
# mktemp を呼ぶコマンド置換（$( mktemp / $(command mktemp / $(/usr/bin/mktemp など）
subst_re='\$\([[:space:]]*(command[[:space:]]+)?([^[:space:]()]*/)?mktemp([[:space:]][^()]*)?\)'
cd_mktemp_re='(^|[^A-Za-z0-9_])cd[[:space:]]+(--[[:space:]]+)?"?\$\([[:space:]]*(command[[:space:]]+)?([^[:space:]()]*/)?mktemp'
# コマンド置換の中に、単語としての mktemp がある行（入れ子の置換やパス付きの呼び出しも含む）
mktemp_in_subst_re='\$\(([^)]*[^A-Za-z0-9_.-])?mktemp([^A-Za-z0-9_.-]|$)'
# バッククォートは展開させず、照合する文字として扱うため単一引用符で囲む。
# m[k] と書くのは、この行自身がこの正規表現に一致して違反として数えられないようにするため。
# shellcheck disable=SC2016
backtick_mktemp_re='`[^`]*m[k]temp'
guard_or_re="^[[:space:]]*${name_re}=(${subst_re}|\"${subst_re}\")[[:space:]]*\\|\\|[[:space:]]*[^[:space:]]"
guard_or_noop_re='\|\|[[:space:]]*(true|:)([[:space:]]|;|$)'
guard_if_re="^[[:space:]]*if[[:space:]]+![[:space:]]+${name_re}=(${subst_re}|\"${subst_re}\")[[:space:]]*;[[:space:]]*then([[:space:]]|$)"

# scan_file <path>
# 出力（1 行 1 件、タブ区切り）:
#   lines  <行数>
#   subst  <行番号>          mktemp を呼ぶコマンド置換を含む行
#   cd     <行番号> <内容>   cd に mktemp の結果を直接渡す行
#   unguarded <行番号> <内容> 受け入れる 2 つの形のどちらでもない行
scan_file() {
    local path="$1" line stripped n=0
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        line="${line%$'\r'}"
        stripped="${line#"${line%%[![:space:]]*}"}"
        case "$stripped" in
            '#'*) continue ;;
        esac
        if [[ "$line" =~ $mktemp_in_subst_re ]] || [[ "$line" =~ $backtick_mktemp_re ]]; then
            printf 'subst\t%d\n' "$n"
            if [[ "$line" =~ $cd_mktemp_re ]]; then
                printf 'cd\t%d\t%s\n' "$n" "$stripped"
            fi
            if [[ "$line" =~ $guard_if_re ]]; then
                :
            elif [[ "$line" =~ $guard_or_re ]] && ! [[ "$line" =~ $guard_or_noop_re ]]; then
                :
            else
                printf 'unguarded\t%d\t%s\n' "$n" "$stripped"
            fi
        fi
    done < "$path"
    printf 'lines\t%d\n' "$n"
}

# ---------------------------------------------------------------------------
# 振る舞いの検査の環境
# ---------------------------------------------------------------------------

run_seq=0
sandbox=""

# 実行ごとに新しい箱を作る。配置:
#   $sandbox/tmp/repo/scripts/<対象の複製>   （git リポジトリ $sandbox/tmp/repo）
#   $sandbox/tmp/cwd                          （リポジトリの外の実行場所）
#   $sandbox/outside                          （TMPDIR の外の既存ディレクトリ）
#   $sandbox/home                             （HOME）
# 各ディレクトリに sentinel を置き、スナップショットが収集できていることの確認に使う。
new_sandbox() {
    local target_name="$1"
    run_seq=$((run_seq + 1))
    sandbox="$work/run$run_seq"
    mkdir -p "$sandbox/tmp/repo/scripts" "$sandbox/tmp/cwd" "$sandbox/outside" "$sandbox/home" "$sandbox/stub-bin" ||
        fatal "箱を作れません: $sandbox"
    local d
    for d in "$sandbox" "$sandbox/tmp" "$sandbox/tmp/repo" "$sandbox/tmp/repo/scripts" "$sandbox/tmp/cwd" "$sandbox/outside" "$sandbox/home"; do
        printf 'sentinel\n' > "$d/sentinel" || fatal "sentinel を置けません: $d"
    done
    git -c init.defaultBranch=main init -q "$sandbox/tmp/repo" > /dev/null 2>&1 ||
        fatal "箱の中に git リポジトリを作れません: $sandbox/tmp/repo"
    cp -p "$scan_dir/$target_name" "$sandbox/tmp/repo/scripts/$target_name" ||
        fatal "対象を複製できません: $scan_dir/$target_name"
}

# 起動前ガード: 複製・実行場所・TMPDIR・HOME が、この検査の作業領域の配下にあること。
fatal_unless_isolated() {
    local copy="$1" run_cwd="$2" tmpdir="$3" copy_dir cwd_resolved p

    for p in "$copy" "$run_cwd" "$tmpdir" "$sandbox/home"; do
        [ -n "$p" ] || fatal "隔離先のパスが空"
        case "$p" in
            "$work"/?*) ;;
            *) fatal "作業領域の外を指している: $p" ;;
        esac
        case "/$p/" in
            */../*) fatal "パスに .. を含む: $p" ;;
        esac
    done
    copy_dir="$(cd -- "$(dirname -- "$copy")" 2>/dev/null && pwd -P)" ||
        fatal "複製の置き場所を解決できない: $copy"
    cwd_resolved="$(cd -- "$run_cwd" 2>/dev/null && pwd -P)" ||
        fatal "実行場所を解決できない: $run_cwd"
    for p in "$copy_dir" "$cwd_resolved"; do
        case "$p" in
            "$work"/?*) ;;
            *) fatal "解決後のパスが作業領域の外にある: $p" ;;
        esac
        [ "$p" != "$real_repo" ] || fatal "実リポジトリを指している: $p"
        case "$p" in
            "$real_repo"/*) fatal "実リポジトリの配下にある: $p" ;;
        esac
        [ -z "$real_home" ] || [ "$p" != "$real_home" ] || fatal "実 HOME を指している: $p"
    done
    case "$work" in
        "$real_repo" | "$real_repo"/*) fatal "作業領域が実リポジトリの配下にある: $work" ;;
    esac
}

# snapshot_tree <dir>: 配下すべての名前・種別・権限・サイズ・更新時刻・リンク先。
# find の失敗は観測値と区別できるよう、専用の行で表す。
snapshot_tree() {
    local out
    if ! out="$(find "$1" -printf '%p\t%y\t%m\t%s\t%T@\t%l\n' 2>/dev/null)"; then
        printf 'SNAPSHOT_FAILED\t%s\n' "$1"
        return
    fi
    printf '%s\n' "$out" | sort
}

# ルート直下は他のプロセスも更新しうるため、名前と種別だけを見る。
snapshot_root() {
    local out
    if ! out="$(find / -mindepth 0 -maxdepth 1 -printf '%p\t%y\t%l\n' 2>/dev/null)"; then
        printf 'SNAPSHOT_FAILED\t/\n'
        return
    fi
    printf '%s\n' "$out" | sort
}

# スナップショットが空や失敗でないこと、期待する行を含むことを確かめる。
# 空同士の比較は常に一致するため、比較より前に置く。
assert_collected() {
    local label="$1" snap="$2" must_contain="$3"
    case "$snap" in
        *SNAPSHOT_FAILED*)
            fail "$label: スナップショットを取れた" "$snap"
            return
            ;;
    esac
    # 行頭からの一致だけを数える。パスの途中に偶然現れる文字列で素通りさせないため。
    case $'\n'"$snap" in
        *$'\n'"$must_contain"$'\t'*) ok ;;
        *) fail "$label: スナップショットに $must_contain の行が含まれる" "$snap" ;;
    esac
}

# スナップショットの比較。不一致のときは全体ではなく差分だけを示す。
assert_same_snapshot() {
    local label="$1" before="$2" after="$3"
    if [ "$before" = "$after" ]; then
        ok
    else
        fail "$label" "$(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after"))"
    fi
}

# 壊れた TMPDIR を作り、そのパスを出力する。
make_broken_tmpdir() {
    local state="$1"
    case "$state" in
        missing)
            printf '%s\n' "$sandbox/tmpdir-missing"
            ;;
        unwritable)
            mkdir "$sandbox/tmpdir-ro" && chmod 555 "$sandbox/tmpdir-ro" || return 1
            printf '%s\n' "$sandbox/tmpdir-ro"
            ;;
        file)
            printf 'not a directory\n' > "$sandbox/tmpdir-file" || return 1
            printf '%s\n' "$sandbox/tmpdir-file"
            ;;
        link-dangling)
            ln -s "$sandbox/nowhere" "$sandbox/tmpdir-link" || return 1
            printf '%s\n' "$sandbox/tmpdir-link"
            ;;
        link-unwritable)
            mkdir "$sandbox/tmpdir-ro-target" && chmod 555 "$sandbox/tmpdir-ro-target" &&
                ln -s "$sandbox/tmpdir-ro-target" "$sandbox/tmpdir-link" || return 1
            printf '%s\n' "$sandbox/tmpdir-link"
            ;;
        link-file)
            printf 'not a directory\n' > "$sandbox/tmpdir-file-target" &&
                ln -s "$sandbox/tmpdir-file-target" "$sandbox/tmpdir-link" || return 1
            printf '%s\n' "$sandbox/tmpdir-link"
            ;;
        *) return 1 ;;
    esac
}

# 対象を起動する。stdout / stderr / 終了コードは箱の外（作業領域の直下）に置き、
# 箱のスナップショットに影響させない。
run_out=""
run_err=""
run_rc=0
run_copy() {
    local copy="$1" run_cwd="$2" tmpdir="$3" path="$4"
    fatal_unless_isolated "$copy" "$run_cwd" "$tmpdir"
    local out_file="$work/run$run_seq.out" err_file="$work/run$run_seq.err"
    (
        cd -- "$run_cwd" || exit 125
        exec timeout 30 env -i PATH="$path" HOME="$sandbox/home" TMPDIR="$tmpdir" \
            "$bash_bin" "$copy"
    ) > "$out_file" 2> "$err_file"
    run_rc=$?
    run_out="$(cat "$out_file")"
    run_err="$(cat "$err_file")"
}

# 起動前後の観測と、作業領域を作れなかったときに共通の期待を確かめる。
# expect_message が 1 のときは stderr に「作業領域」を含むことまで求める。
check_stopped_without_change() {
    local name="$1" run_cwd="$2" cwd_before="$3" box_before="$4" root_before="$5" expect_message="$6"
    local cwd_after box_after root_after

    cwd_after="$(snapshot_tree "$run_cwd")"
    box_after="$(snapshot_tree "$sandbox")"
    root_after="$(snapshot_root)"

    assert_true "$name: 終了コードが 0 以外" "$([ "$run_rc" -ne 0 ] && echo 1)" "rc=$run_rc"
    assert_true "$name: タイムアウトせずに終わる" "$([ "$run_rc" -ne 124 ] && echo 1)" "rc=$run_rc"
    assert_eq "$name: テストケースを 1 件も実行しない（stdout が空）" "" "$run_out"
    if [ "$expect_message" = 1 ]; then
        assert_true "$name: stderr に作業領域を作れなかった旨が出る" \
            "$(printf '%s' "$run_err" | grep -Fq -- '作業領域' && echo 1)" "stderr: [$run_err]"
    else
        assert_true "$name: stderr に止まった理由が出る" "$([ -n "$run_err" ] && echo 1)" "stderr: [$run_err]"
    fi
    assert_collected "$name: 実行場所" "$cwd_before" "$run_cwd/sentinel"
    assert_same_snapshot "$name: 実行場所が実行前後で変わらない" "$cwd_before" "$cwd_after"
    assert_collected "$name: TMPDIR の親" "$box_before" "$sandbox/outside/sentinel"
    assert_same_snapshot "$name: TMPDIR の親が実行前後で変わらない" "$box_before" "$box_after"
    assert_collected "$name: ルート直下" "$root_before" "/"
    assert_same_snapshot "$name: ルート直下が実行前後で変わらない" "$root_before" "$root_after"
}

# ---------------------------------------------------------------------------
# 静的検査
# ---------------------------------------------------------------------------

shopt -s nullglob
scan_files=("$scan_dir"/test-*.sh)
shopt -u nullglob

declare -A static_ok=()
declare -A scan_result=()
for f in "${scan_files[@]}"; do
    if [ -r "$f" ]; then
        scan_result["$f"]="$(scan_file "$f")"
    else
        scan_result["$f"]="UNREADABLE"
    fi
done

start_test "scripts/ 配下のシェルのテストを 1 件以上収集し、対象の 5 本がすべて含まれる"
assert_true "テストを 1 件以上収集した" "$([ "${#scan_files[@]}" -gt 0 ] && echo 1)" "scan_dir=$scan_dir"
assert_true "対象が 1 件以上指定されている" "$([ "${#targets[@]}" -gt 0 ] && echo 1)"
for t in "${targets[@]}"; do
    found=0
    for f in "${scan_files[@]}"; do
        [ "$f" = "$scan_dir/$t" ] && found=1
    done
    assert_true "$t を収集した" "$found" "scan_dir=$scan_dir"
done
for f in "${scan_files[@]}"; do
    lines="$(printf '%s\n' "${scan_result[$f]}" | awk -F'\t' '$1 == "lines" { print $2 }')"
    assert_true "${f##*/} を読み取れて 1 行以上ある" "$([ "${lines:-0}" -gt 0 ] 2>/dev/null && echo 1)" \
        "${scan_result[$f]}"
done

start_test "対象の各テストは mktemp で作業領域を作っており、検査の対象になる行がある"
for t in "${targets[@]}"; do
    f="$scan_dir/$t"
    n_subst="$(printf '%s\n' "${scan_result[$f]:-}" | grep -c '^subst')"
    assert_true "$t に mktemp を呼ぶ行がある" "$([ "$n_subst" -gt 0 ] && echo 1)" "収集した行: $n_subst"
done

start_test "どのテストにも、cd に mktemp の結果を直接渡す行が無い"
for f in "${scan_files[@]}"; do
    hits="$(printf '%s\n' "${scan_result[$f]}" | awk -F'\t' '$1 == "cd" { print "L" $2 ": " $3 }')"
    assert_eq "${f##*/}" "" "$hits"
done

start_test "どのテストでも、mktemp の結果を受けるときに終了コードを確かめている"
for f in "${scan_files[@]}"; do
    hits="$(printf '%s\n' "${scan_result[$f]}" | awk -F'\t' '$1 == "unguarded" { print "L" $2 ": " $3 }')"
    assert_eq "${f##*/}" "" "$hits"
done

for t in "${targets[@]}"; do
    f="$scan_dir/$t"
    r="${scan_result[$f]:-UNREADABLE}"
    if [ "$r" != "UNREADABLE" ] &&
        ! printf '%s\n' "$r" | grep -Eq '^(cd|unguarded)'$'\t' &&
        printf '%s\n' "$r" | grep -q '^subst'; then
        static_ok["$t"]=1
    else
        static_ok["$t"]=0
    fi
done

# ---------------------------------------------------------------------------
# 振る舞いの検査
# ---------------------------------------------------------------------------

behavior_runnable=1
if [ "$(id -u)" = 0 ]; then
    behavior_runnable=0
fi

# 振る舞いの検査を実行してよい対象かを判定し、だめなら SKIP を出す。
can_run_behavior() {
    local t="$1"
    if [ "$behavior_runnable" != 1 ]; then
        skip "$t: root ではルート直下へ書き込めるため、振る舞いの検査を起動しない"
        return 1
    fi
    if [ "${static_ok[$t]:-0}" != 1 ]; then
        skip "$t: 静的検査を通らない版は、壊れた環境では起動しない"
        return 1
    fi
    return 0
}

# --- TMPDIR が壊れていて mktemp -d が失敗するとき

tmpdir_states=(missing unwritable file link-dangling link-unwritable link-file)
declare -A state_label=(
    [missing]="存在しないディレクトリ"
    [unwritable]="書き込めないディレクトリ"
    [file]="通常のファイル"
    [link-dangling]="存在しない先へのシンボリックリンク"
    [link-unwritable]="書き込めないディレクトリへのシンボリックリンク"
    [link-file]="通常のファイルへのシンボリックリンク"
)
cwd_kinds=(repo-root repo-sub outside)
declare -A cwd_label=(
    [repo-root]="リポジトリのルート"
    [repo-sub]="リポジトリの配下"
    [outside]="リポジトリの外"
)

cwd_path_for() {
    case "$1" in
        repo-root) printf '%s\n' "$sandbox/tmp/repo" ;;
        repo-sub) printf '%s\n' "$sandbox/tmp/repo/scripts" ;;
        outside) printf '%s\n' "$sandbox/tmp/cwd" ;;
    esac
}

for state in "${tmpdir_states[@]}"; do
    for kind in "${cwd_kinds[@]}"; do
        start_test "TMPDIR が${state_label[$state]}を指し、${cwd_label[$kind]}で実行したとき、作業領域を作れない旨を stderr に出し、ケースを実行せず、何も変えずに非 0 で終わる"
        for t in "${targets[@]}"; do
            can_run_behavior "$t" || continue
            new_sandbox "$t"
            if ! broken="$(make_broken_tmpdir "$state")"; then
                fatal "壊れた TMPDIR を作れません: $state"
            fi
            # 前提の確認: この TMPDIR の下では、実物の mktemp -d が実際に失敗する。
            if env -i PATH=/usr/bin:/bin TMPDIR="$broken" mktemp -d > /dev/null 2>&1; then
                skip "$t: TMPDIR=${state_label[$state]} でも mktemp -d が成功するため、前提が成り立たない"
                continue
            fi
            run_cwd="$(cwd_path_for "$kind")"
            cwd_before="$(snapshot_tree "$run_cwd")"
            box_before="$(snapshot_tree "$sandbox")"
            root_before="$(snapshot_root)"
            run_copy "$sandbox/tmp/repo/scripts/$t" "$run_cwd" "$broken" "/usr/bin:/bin"
            check_stopped_without_change "$t" "$run_cwd" "$cwd_before" "$box_before" "$root_before" 1
        done
    done
done

# --- mktemp が成功を返したが、作業領域として使えないパスを返すとき
# mktemp をスタブに差し替え、指定したパスを出して終了コード 0 で終わらせる。
# TMPDIR は $sandbox/tmp（存在し書き込める）、実行場所は $sandbox/tmp/cwd。

stub_command=mktemp
stub_cases=(empty missing cwd tmpdir outside dotdot repo-root)
declare -A stub_label=(
    [empty]="空文字列"
    [missing]="TMPDIR の配下の存在しないパス"
    [cwd]="実行中のディレクトリ（TMPDIR の配下）"
    [tmpdir]="TMPDIR そのもの"
    [outside]="TMPDIR の外の既存ディレクトリ"
    [dotdot]="TMPDIR から .. で外へ出るパス"
    [repo-root]="リポジトリのルート（TMPDIR の配下）"
)

stub_path_for() {
    case "$1" in
        empty) printf '\n' ;;
        missing) printf '%s\n' "$sandbox/tmp/tmp.missing" ;;
        cwd) printf '%s\n' "$sandbox/tmp/cwd" ;;
        tmpdir) printf '%s\n' "$sandbox/tmp" ;;
        outside) printf '%s\n' "$sandbox/outside" ;;
        dotdot) printf '%s\n' "$sandbox/tmp/../outside" ;;
        repo-root) printf '%s\n' "$sandbox/tmp/repo" ;;
    esac
}

# スタブは呼ばれるたびに箱の外の記録へ 1 行足す。対象が mktemp まで到達したことの確認に使う。
make_stub_mktemp() {
    local returned="$1" log="$2"
    {
        printf '#!%s\n' "$bash_bin"
        printf 'printf "called\\n" >> %q\n' "$log"
        printf 'printf "%%s\\n" %q\n' "$returned"
        printf 'exit 0\n'
    } > "$sandbox/stub-bin/mktemp" && chmod +x "$sandbox/stub-bin/mktemp"
}

for c in "${stub_cases[@]}"; do
    start_test "mktemp が終了コード 0 で ${stub_label[$c]} を返したとき、作業領域として使わず、何も消さずに非 0 で終わる"
    for t in "${targets[@]}"; do
        can_run_behavior "$t" || continue
        new_sandbox "$t"
        returned="$(stub_path_for "$c")"
        stub_log="$work/run$run_seq.stub"
        make_stub_mktemp "$returned" "$stub_log" || fatal "スタブを置けません: $sandbox/stub-bin/mktemp"
        stub_path="$sandbox/stub-bin:/usr/bin:/bin"
        # コマンド名を引数で渡すのは、この行が mktemp を呼ぶ置換として静的検査に数えられないようにするため。
        # $1 は子の bash に展開させるため、単一引用符で渡す。
        # shellcheck disable=SC2016
        resolved="$(env -i PATH="$stub_path" "$bash_bin" -c 'command -v -- "$1"' _ "$stub_command")"
        [ "$resolved" = "$sandbox/stub-bin/mktemp" ] || fatal "スタブの mktemp に解決されません: $resolved"
        run_cwd="$sandbox/tmp/cwd"
        cwd_before="$(snapshot_tree "$run_cwd")"
        box_before="$(snapshot_tree "$sandbox")"
        root_before="$(snapshot_root)"
        run_copy "$sandbox/tmp/repo/scripts/$t" "$run_cwd" "$sandbox/tmp" "$stub_path"
        assert_true "$t: スタブの mktemp が呼ばれた" "$([ -s "$stub_log" ] && echo 1)" "stderr: [$run_err]"
        check_stopped_without_change "$t" "$run_cwd" "$cwd_before" "$box_before" "$root_before" 0
    done
done

# --- mktemp が、消してはいけないディレクトリの上位、または名前の先頭だけが同じパスを返すとき
# 上位のケースでは、一致だけを弾く判定を通り抜けたとき、終了時の削除が実行場所や
# リポジトリのルートを巻き込む。名前の先頭だけが同じケースは、区切りの / を落とした
# 前方一致で上位と取り違えないことを確かめるため、止まらずに先へ進むことを期待する。

# スタブの mktemp の呼び出し記録と、上位のケースで共通の起動手順。
# 引数: 対象名 複製のパス 実行場所 返すパス
run_with_stub_returning() {
    local t="$1" copy="$2" run_cwd="$3" returned="$4"
    stub_log="$work/run$run_seq.stub"
    make_stub_mktemp "$returned" "$stub_log" || fatal "スタブを置けません: $sandbox/stub-bin/mktemp"
    stub_path="$sandbox/stub-bin:/usr/bin:/bin"
    # shellcheck disable=SC2016
    resolved="$(env -i PATH="$stub_path" "$bash_bin" -c 'command -v -- "$1"' _ "$stub_command")"
    [ "$resolved" = "$sandbox/stub-bin/mktemp" ] || fatal "スタブの mktemp に解決されません: $resolved"
    cwd_before="$(snapshot_tree "$run_cwd")"
    box_before="$(snapshot_tree "$sandbox")"
    root_before="$(snapshot_root)"
    run_copy "$copy" "$run_cwd" "$sandbox/tmp" "$stub_path"
    assert_true "$t: スタブの mktemp が呼ばれた" "$([ -s "$stub_log" ] && echo 1)" "stderr: [$run_err]"
}

# リポジトリを TMPDIR の直下より 1 段深く置く。TMPDIR の直下に置くと、リポジトリのルートの
# 上位が TMPDIR そのものになり、一時ディレクトリの配下かどうかの判定で先に弾かれるため。
#   $sandbox/tmp/nest/repo/scripts/<対象の複製>
place_nested_repo() {
    local target_name="$1" d
    mkdir -p "$sandbox/tmp/nest/repo/scripts" || fatal "入れ子のリポジトリを作れません: $sandbox/tmp/nest"
    for d in "$sandbox/tmp/nest" "$sandbox/tmp/nest/repo" "$sandbox/tmp/nest/repo/scripts"; do
        printf 'sentinel\n' > "$d/sentinel" || fatal "sentinel を置けません: $d"
    done
    git -c init.defaultBranch=main init -q "$sandbox/tmp/nest/repo" > /dev/null 2>&1 ||
        fatal "入れ子の git リポジトリを作れません: $sandbox/tmp/nest/repo"
    cp -p "$scan_dir/$target_name" "$sandbox/tmp/nest/repo/scripts/$target_name" ||
        fatal "対象を複製できません: $scan_dir/$target_name"
}

start_test "実行場所が TMPDIR の配下の …/cwd/sub で、mktemp が終了コード 0 で実行場所の上位（…/cwd）を返したとき、作業領域として使わず、何も消さずに非 0 で終わる"
for t in "${targets[@]}"; do
    can_run_behavior "$t" || continue
    new_sandbox "$t"
    if ! { mkdir "$sandbox/tmp/cwd/sub" && printf 'sentinel\n' > "$sandbox/tmp/cwd/sub/sentinel"; }; then
        fatal "実行場所を作れません: $sandbox/tmp/cwd/sub"
    fi
    run_cwd="$sandbox/tmp/cwd/sub"
    run_with_stub_returning "$t" "$sandbox/tmp/repo/scripts/$t" "$run_cwd" "$sandbox/tmp/cwd"
    check_stopped_without_change "$t" "$run_cwd" "$cwd_before" "$box_before" "$root_before" 1
done

start_test "リポジトリのルートが TMPDIR の配下の …/nest/repo で、mktemp が終了コード 0 でその上位（…/nest）を返したとき、作業領域として使わず、何も消さずに非 0 で終わる"
for t in "${targets[@]}"; do
    can_run_behavior "$t" || continue
    new_sandbox "$t"
    place_nested_repo "$t"
    # 実行場所はリポジトリの外に置き、リポジトリのルートの判定だけで止まることを確かめる。
    run_cwd="$sandbox/tmp/cwd"
    run_with_stub_returning "$t" "$sandbox/tmp/nest/repo/scripts/$t" "$run_cwd" "$sandbox/tmp/nest"
    check_stopped_without_change "$t" "$run_cwd" "$cwd_before" "$box_before" "$root_before" 1
done

# 1 回目の呼び出しだけ指定のパスを返し、2 回目以降は実物の mktemp に任せるスタブ。
# 先へ進んだ対象のテスト本体が、自分の一時ファイルを作れるようにするため。
make_stub_mktemp_once() {
    local returned="$1" log="$2" real_bin="$3"
    {
        printf '#!%s\n' "$bash_bin"
        printf 'printf "called\\n" >> %q\n' "$log"
        printf 'if [ ! -e %q ]; then\n' "$log.first"
        printf '    : > %q\n' "$log.first"
        printf '    printf "%%s\\n" %q\n' "$returned"
        printf '    exit 0\n'
        printf 'fi\n'
        printf 'exec %q "$@"\n' "$real_bin"
    } > "$sandbox/stub-bin/mktemp" && chmod +x "$sandbox/stub-bin/mktemp"
}

# shellcheck disable=SC2016
real_stub_target="$(env -i PATH=/usr/bin:/bin "$bash_bin" -c 'command -v -- "$1"' _ "$stub_command")"

prefix_cases=(cwd repo-root)
declare -A prefix_label=(
    [cwd]="実行場所（…/cwd）と名前の先頭だけが同じ …/c"
    [repo-root]="リポジトリのルート（…/repo）と名前の先頭だけが同じ …/rep"
)
prefix_path_for() {
    case "$1" in
        cwd) printf '%s\n' "$sandbox/tmp/c" ;;
        repo-root) printf '%s\n' "$sandbox/tmp/rep" ;;
    esac
}

for c in "${prefix_cases[@]}"; do
    start_test "mktemp が終了コード 0 で${prefix_label[$c]}を返したとき、上位とは判定せずに作業領域として使い、終了時にはそれだけを消す"
    for t in "${targets[@]}"; do
        can_run_behavior "$t" || continue
        if [ -z "$real_stub_target" ] || [ ! -x "$real_stub_target" ]; then
            skip "$t: 実物の mktemp が /usr/bin:/bin に見つからないため、テスト本体を走らせられない"
            continue
        fi
        new_sandbox "$t"
        returned="$(prefix_path_for "$c")"
        if ! { mkdir "$returned" && printf 'sentinel\n' > "$returned/sentinel"; }; then
            fatal "返すディレクトリを作れません: $returned"
        fi
        stub_log="$work/run$run_seq.stub"
        make_stub_mktemp_once "$returned" "$stub_log" "$real_stub_target" ||
            fatal "スタブを置けません: $sandbox/stub-bin/mktemp"
        stub_path="$sandbox/stub-bin:/usr/bin:/bin"
        # shellcheck disable=SC2016
        resolved="$(env -i PATH="$stub_path" "$bash_bin" -c 'command -v -- "$1"' _ "$stub_command")"
        [ "$resolved" = "$sandbox/stub-bin/mktemp" ] || fatal "スタブの mktemp に解決されません: $resolved"
        run_cwd="$sandbox/tmp/cwd"
        cwd_before="$(snapshot_tree "$run_cwd")"
        repo_before="$(snapshot_tree "$sandbox/tmp/repo")"
        outside_before="$(snapshot_tree "$sandbox/outside")"
        root_before="$(snapshot_root)"
        assert_collected "$t: 返すディレクトリ（実行前）" "$(snapshot_tree "$returned")" "$returned/sentinel"
        run_copy "$sandbox/tmp/repo/scripts/$t" "$run_cwd" "$sandbox/tmp" "$stub_path"
        cwd_after="$(snapshot_tree "$run_cwd")"
        repo_sentinel_after="$(cat "$sandbox/tmp/repo/sentinel" 2>/dev/null)"
        outside_after="$(snapshot_tree "$sandbox/outside")"
        root_after="$(snapshot_root)"

        assert_true "$t: スタブの mktemp が呼ばれた" "$([ -s "$stub_log" ] && echo 1)" "stderr: [$run_err]"
        assert_true "$t: タイムアウトせずに終わる" "$([ "$run_rc" -ne 124 ] && echo 1)" "rc=$run_rc"
        assert_true "$t: stderr に作業領域を作れなかった旨が出ない" \
            "$(printf '%s' "$run_err" | grep -Fq -- '作業領域を作れませんでした' || echo 1)" "stderr: [$run_err]"
        # 消す trap は作業領域のガードを通ったあとに張られる。返したディレクトリが消えていれば、
        # ガードがそれを作業領域として受け入れ、終了時の削除まで進んだことになる。
        # テスト本体が前提の不足（jq が無い等）で先に止まっても、この観測は変わらない。
        assert_true "$t: 作業領域として受け入れたディレクトリが終了時に消える" \
            "$([ ! -e "$returned" ] && [ ! -L "$returned" ] && echo 1)" "残っている: $returned stderr: [$run_err]"
        assert_collected "$t: 実行場所" "$cwd_before" "$run_cwd/sentinel"
        assert_same_snapshot "$t: 実行場所が実行前後で変わらない" "$cwd_before" "$cwd_after"
        assert_collected "$t: リポジトリのルート" "$repo_before" "$sandbox/tmp/repo/sentinel"
        assert_eq "$t: リポジトリのルートが消えずに残る" "sentinel" "$repo_sentinel_after"
        assert_collected "$t: TMPDIR の外" "$outside_before" "$sandbox/outside/sentinel"
        assert_same_snapshot "$t: TMPDIR の外が実行前後で変わらない" "$outside_before" "$outside_after"
        assert_collected "$t: ルート直下" "$root_before" "/"
        assert_same_snapshot "$t: ルート直下が実行前後で変わらない" "$root_before" "$root_after"
    done
done

# ---------------------------------------------------------------------------
printf '\n---------------------------------------------\n'
printf 'passed: %d  failed: %d  skipped: %d\n' "$pass_count" "$fail_count" "$skip_count"

if [ "$fail_count" -gt 0 ]; then
    exit 1
fi
exit 0
