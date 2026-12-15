#!/usr/bin/env python3
"""hook-permission-plan-review.sh（Claude の ExitPlanMode の承認要求に答える PermissionRequest フック）の契約テスト。

審査は PreToolUse のフック（hook-pre-plan-review.sh）が行い、approve のときだけ
<状態ディレクトリ>/approvals/<sha256(session_id)> に計画の sha256 を書く。
このフックは審査役を起動せず、その記録を取り出して（1 回だけ使える）、中身が今の
tool_input.plan の sha256 と一致するときだけ allow・updatedInput（= tool_input）・モード auto への
切り替えを返す。それ以外はすべて何も出力せず exit 0 で終わり、人の承認画面に至る。
後半では 2 本のフックを本番と同じ順序でつなぎ、承認が直前の審査の approve に限られることを確かめる。
ハーネスは plan_review_testlib.py にある。
"""

from __future__ import annotations

import os
import shlex
import unittest
from typing import Any

from plan_review_testlib import (
    CLAUDE_SESSION_ID,
    OTHER_SESSION_ID,
    PERMISSION_HOOK,
    UNRESOLVED_STATE_ENVIRONMENTS,
    ExitPlanModeHookCase,
    plan_text,
)


class TestHookFile(unittest.TestCase):
    """フック本体のファイル。"""

    def test_hook_is_an_executable_bash_script(self):
        """hook-permission-plan-review.sh は実行権限付きの bash スクリプトである。"""
        self.assertTrue(PERMISSION_HOOK.is_file(), f"missing: {PERMISSION_HOOK}")
        self.assertTrue(os.access(PERMISSION_HOOK, os.X_OK))
        first_line = PERMISSION_HOOK.read_text(encoding="utf-8").splitlines()[0]
        self.assertTrue(first_line.startswith("#!"), first_line)
        self.assertIn("bash", first_line)


class PermissionHookCase(ExitPlanModeHookCase):
    def setUp(self):
        super().setUp()
        # 代役は承認を返す設定にしておく。このフックが審査に回すと、呼び出しの記録に現れる。
        self.plan_review_says("approve")
        self.reviewer_says("codex", "approve")

    def assert_no_review_started(self) -> None:
        self.assertEqual(self.plan_review_calls(), [], "plan-review.sh must not be invoked")
        self.assertEqual(self.all_reviewer_calls(), [], "no reviewer may be launched")

    def assert_allowed(self) -> None:
        """前提の観測: 一致する記録があれば、審査を起動せず記録を使って承認する。

        何も出力しないことの確認が、常に何も出力しない実装や、自分で審査して承認する実装で
        素通りしないようにする。
        """
        self.write_approval(self.plan_sha() + "\n")
        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())
        self.assert_no_approval()
        self.assert_no_review_started()


class TestApprovalRecord(PermissionHookCase):
    """承認の記録と今の計画を照らし合わせて答える。"""

    def test_matching_record_allows_with_the_original_input_and_switches_to_auto(self):
        """記録が今の計画の sha256 と一致すれば、tool_input をそのまま updatedInput にして allow し、セッションのモードを auto にする。"""
        self.write_approval(self.plan_sha() + "\n")

        run = self.run_perm()

        self.assertEqual(self.single_json(run), self.expected_allow())
        self.assertEqual(run.stderr, "")
        self.assert_no_review_started()

    def test_matching_record_is_consumed(self):
        """承認に使った記録は消え、承認の記録の置き場所に何も残さない。"""
        self.write_approval(self.plan_sha() + "\n")

        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())

        self.assert_no_approval()
        self.assertEqual(sorted(os.listdir(self.approvals_dir())), [])

    def test_record_can_be_used_only_once(self):
        """同じ記録で 2 回目の PermissionRequest が来ても承認せず、何も出力しない。"""
        self.write_approval(self.plan_sha() + "\n")
        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())

        self.assert_silent(self.run_perm())

    def test_special_characters_in_the_input_are_echoed_back_unchanged(self):
        """計画とその他のキーに引用符・バックスラッシュ・コマンド置換風の文字列・U+2028・絵文字があっても、updatedInput は tool_input のまま。"""
        self.tool_input = {
            "plan": self.tool_input["plan"],
            "planFilePath": '/x/"q"/\\plan.md',
            "extra": [1, None, {"k": "v" + chr(0x2028)}],
        }
        self.write_approval(self.plan_sha() + "\n")

        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())
        self.assert_no_review_started()

    def test_missing_record_outputs_nothing(self):
        """そのセッションの記録が無ければ、何も出力しない。"""
        self.assert_silent(self.run_perm())
        self.assert_allowed()

    def test_records_that_do_not_match_output_nothing(self):
        """記録が空・別の計画の sha256・改行を足した計画の sha256・sha256 でない文字列なら、何も出力しない。"""
        cases = {
            "空": "",
            "改行だけ": "\n",
            "別の計画": self.plan_sha(plan_text("なし", title="別の計画")) + "\n",
            "末尾に改行を足した計画": self.plan_sha(self.tool_input["plan"] + "\n") + "\n",
            "CRLF にした計画": self.plan_sha(self.tool_input["plan"].replace("\n", "\r\n")) + "\n",
            "sha256 でない": "approved\n",
        }
        for label, content in cases.items():
            with self.subTest(記録=label):
                self.write_approval(content)

                self.assert_silent(self.run_perm())
        self.assert_allowed()

    def test_plan_that_differs_from_the_approved_one_outputs_nothing(self):
        """承認されたのと別の計画で PermissionRequest が来たら、何も出力しない。"""
        self.write_approval(self.plan_sha() + "\n")
        approved_input = self.tool_input
        self.tool_input = {"plan": plan_text("なし", title="差し替えた計画")}

        self.assert_silent(self.run_perm())

        self.tool_input = approved_input
        self.assert_allowed()

    def test_record_is_used_up_even_when_it_does_not_match(self):
        """一致しなかった呼び出しでも記録は取り出されて消え、後から一致する計画が来ても承認しない。"""
        self.write_approval(self.plan_sha() + "\n")
        approved_input = self.tool_input
        self.tool_input = {"plan": plan_text("なし", title="差し替えた計画")}
        self.assert_silent(self.run_perm())
        self.tool_input = approved_input

        self.assert_silent(self.run_perm())

        self.assert_no_approval()

    def test_unreadable_records_output_nothing(self):
        """記録が読めない（権限が無い・ディレクトリになっている）なら、何も出力しない。"""
        if os.geteuid() == 0:
            self.skipTest("running as root; permission bits do not make a file unreadable")
        record = self.write_approval(self.plan_sha() + "\n")
        record.chmod(0)
        self.addCleanup(lambda: record.exists() and record.chmod(0o600))
        with self.subTest(記録="権限が無い"):
            self.assert_silent(self.run_perm())
        if record.exists():
            record.chmod(0o600)
            record.rename(record.with_name(record.name + ".discarded"))
        directory = self.approval_path()
        directory.mkdir()
        (directory / "inner").write_text(self.plan_sha() + "\n", encoding="utf-8")
        with self.subTest(記録="ディレクトリ"):
            self.assert_silent(self.run_perm())
        if os.path.lexists(directory):
            directory.rename(directory.with_name(directory.name + ".dir.discarded"))
        self.assert_allowed()

    def test_record_of_another_session_outputs_nothing_and_is_kept(self):
        """別のセッションの記録が今の計画と一致していても承認せず、その記録にも触れない。"""
        other = self.write_approval(self.plan_sha() + "\n", session_id=OTHER_SESSION_ID)
        other_bytes = other.read_bytes()

        self.assert_silent(self.run_perm())

        self.assertEqual(other.read_bytes(), other_bytes)
        # 前提の観測: 同じ計画でも自分のセッションの記録なら承認する。
        self.assert_allowed()

    def test_never_starts_a_review(self):
        """記録の有無・一致に関わらず、plan-review.sh も審査役も起動しない。"""
        self.assert_silent(self.run_perm())
        self.write_approval("approved\n")
        self.assert_silent(self.run_perm())
        self.write_approval(self.plan_sha() + "\n")
        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())

        self.assert_no_review_started()

    def test_never_starts_a_review_through_the_real_plan_review(self):
        """PLAN_REVIEW_SCRIPT を差し替えない本番の組み立てでも、審査役を起動しない。"""
        env = self.hook_env(PLAN_REVIEW_SCRIPT=None)

        self.assert_silent(self.run_perm(env=env))
        self.write_approval(self.plan_sha() + "\n")
        self.assertEqual(self.single_json(self.run_perm(env=env)), self.expected_allow())

        self.assert_no_review_started()
        self.assertEqual(self.decision_log(), [])


class TestRecordFormat(PermissionHookCase):
    """記録として受け付けるのは「<64 桁の小文字 16 進>」に改行 0 か 1 つだけを続けた通常のファイル。"""

    def test_record_without_a_trailing_newline_allows(self):
        """記録が計画の sha256 だけで末尾に改行が無くても、一致すれば承認する。"""
        self.write_approval(self.plan_sha())

        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())
        self.assert_no_approval()

    def test_records_that_differ_from_the_exact_form_output_nothing(self):
        """sha256 が大文字・前後に空白・改行が 2 つ・CR・NUL の混入した記録は、中身の 16 進が今の計画と一致していても承認しない。"""
        digest = self.plan_sha().encode("ascii")
        # 前提: 大文字にすると別のバイト列になる（16 進に英字を含む）。
        self.assertNotEqual(digest.upper(), digest)
        nul = bytes([0])
        cases = {
            "大文字": digest.upper() + b"\n",
            "先頭に空白": b" " + digest + b"\n",
            "末尾に空白": digest + b" \n",
            "末尾にタブ": digest + b"\t",
            "先頭に改行": b"\n" + digest,
            "改行が 2 つ": digest + b"\n\n",
            "CRLF": digest + b"\r\n",
            "CR で終わる": digest + b"\r",
            "末尾に NUL": digest + nul,
            "NUL と改行が続く": digest + nul + b"\n",
            "途中に NUL": digest[:32] + nul + digest[32:],
            "最後の 1 文字が NUL": digest[:-1] + nul,
            "最後の 1 文字が NUL で改行が続く": digest[:-1] + nul + b"\n",
        }
        for label, content in cases.items():
            with self.subTest(記録=label):
                self.write_approval(content)

                run = self.run_perm()

                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
                self.assert_no_review_started()
        self.assert_allowed()

    def test_symlinked_records_output_nothing_and_leave_the_target(self):
        """記録がシンボリックリンクなら、リンク先が今の計画の sha256 でも承認せず、リンク先にも触れない。"""
        outside = self.write_input("approval-elsewhere", self.plan_sha() + "\n")
        other_session = self.write_approval(self.plan_sha() + "\n", session_id=OTHER_SESSION_ID)
        for label, target in (
            ("隔離ツリーの別の場所", outside),
            ("別のセッションの記録", other_session),
        ):
            with self.subTest(リンク先=label):
                target_bytes = target.read_bytes()
                link = self.approval_path()
                link.symlink_to(target)

                run = self.run_perm()

                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
                self.assertEqual(target.read_bytes(), target_bytes)
                if os.path.lexists(link):
                    link.rename(link.with_name(link.name + ".discarded"))
        self.assert_allowed()


class TestUnwritableApprovals(PermissionHookCase):
    """approvals に書き込めないと記録を取り出せないため、承認しない。"""

    def test_record_in_an_unwritable_approvals_directory_is_not_used_and_stays(self):
        """approvals に書き込めないときは、一致する記録があっても何も出力せず、記録はそのまま残り、取り出し用の一時ディレクトリも残さない。"""
        if os.geteuid() == 0:
            self.skipTest("running as root; permission bits do not block writing")
        record = self.write_approval(self.plan_sha() + "\n")
        record_bytes = record.read_bytes()
        approvals = self.approvals_dir()
        approvals.chmod(0o500)
        self.addCleanup(approvals.chmod, 0o700)

        for attempt in ("1 回目", "2 回目"):
            with self.subTest(呼び出し=attempt):
                run = self.run_perm()

                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
                self.assertEqual(record.read_bytes(), record_bytes)
                self.assertEqual(sorted(os.listdir(approvals)), [record.name])
        self.assert_no_review_started()
        # 前提の観測: 書き込めるようになれば、残っていた同じ記録で承認し、記録は消える。
        approvals.chmod(0o700)
        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())
        self.assert_no_approval()


class TestUnresolvedStateDirectory(PermissionHookCase):
    """状態ディレクトリが決まらないときは、どこの記録も使わず何も出力しない。"""

    def test_outputs_nothing_and_touches_no_record(self):
        """PLAN_REVIEW_STATE_DIR・XDG_STATE_HOME が絶対パスでない、HOME も無いときは、相対パスや既定の場所に一致する記録があっても何も出力せず、どの記録も消費しない。"""
        match = self.plan_sha() + "\n"
        records = [
            self.write_approval(match, state_dir=state)
            for state in (
                self.state_dir,
                self.xdg_state / "plan-review",
                self.home / ".local" / "state" / "plan-review",
                self.workdir / "relative-state",
                self.workdir / "~" / "state",
                self.home / "state",
                self.workdir / "relative-xdg" / "plan-review",
            )
        ]
        for label, overrides in UNRESOLVED_STATE_ENVIRONMENTS:
            with self.subTest(環境=label):
                run = self.run_perm(env=self.hook_env(**overrides))

                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
                for record in records:
                    self.assertEqual(record.read_bytes(), match.encode("ascii"), str(record))
        self.assert_no_review_started()
        # 前提の観測: 状態ディレクトリが決まれば、そこにある同じ記録で承認する。
        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())
        self.assert_no_approval()


class TestStateDirectory(PermissionHookCase):
    """記録を探す場所は plan-review.sh の状態ディレクトリと同じ規則で決まる。"""

    def test_reads_from_xdg_state_home_without_plan_review_state_dir(self):
        """PLAN_REVIEW_STATE_DIR が無ければ、$XDG_STATE_HOME/plan-review/approvals の記録を使う。"""
        state = self.xdg_state / "plan-review"
        record = self.approval_path(state_dir=state)
        record.parent.mkdir(parents=True)
        state.chmod(0o700)
        record.parent.chmod(0o700)
        record.write_text(self.plan_sha() + "\n", encoding="utf-8")

        run = self.run_perm(env=self.hook_env(PLAN_REVIEW_STATE_DIR=None))

        self.assertEqual(self.single_json(run), self.expected_allow())
        self.assertFalse(os.path.lexists(record))

    def test_reads_from_home_without_xdg_state_home(self):
        """PLAN_REVIEW_STATE_DIR も XDG_STATE_HOME も無ければ、$HOME/.local/state/plan-review/approvals の記録を使う。"""
        state = self.home / ".local" / "state" / "plan-review"
        record = self.approval_path(state_dir=state)
        record.parent.mkdir(parents=True)
        state.chmod(0o700)
        record.parent.chmod(0o700)
        record.write_text(self.plan_sha() + "\n", encoding="utf-8")

        run = self.run_perm(env=self.hook_env(PLAN_REVIEW_STATE_DIR=None, XDG_STATE_HOME=None))

        self.assertEqual(self.single_json(run), self.expected_allow())
        self.assertFalse(os.path.lexists(record))


class TestGuards(PermissionHookCase):
    """承認できない・するべきでない場合は何もせず exit 0 で終わる。"""

    def test_does_nothing_while_plan_review_is_active(self):
        """PLAN_REVIEW_ACTIVE が空でなければ（"1"・"0"・空白）、一致する記録があっても何も出力せず、記録も消費しない。"""
        record = self.write_approval(self.plan_sha() + "\n")
        for value in ("1", "0", " "):
            with self.subTest(PLAN_REVIEW_ACTIVE=repr(value)):
                self.assert_silent(self.run_perm(env=self.hook_env(PLAN_REVIEW_ACTIVE=value)))
                self.assertTrue(record.is_file())
        # 前提の観測: 空の値なら無効化されず、同じ記録で承認する。
        run = self.run_perm(env=self.hook_env(PLAN_REVIEW_ACTIVE=""))
        self.assertEqual(self.single_json(run), self.expected_allow())
        self.assert_no_approval()
        self.assert_no_review_started()

    def test_ignores_other_tools(self):
        """tool_name が ExitPlanMode 以外なら、一致する記録があっても何も出力しない。"""
        for tool in ("Bash", "Write", "exitplanmode", ""):
            with self.subTest(ツール=tool):
                self.write_approval(self.plan_sha() + "\n")

                self.assert_silent(self.run_perm(self.payload("PermissionRequest", tool_name=tool)))
        self.assert_allowed()

    def test_malformed_payloads_output_nothing(self):
        """payload が JSON でない・計画本文やセッション ID が使えないときは、一致する記録があっても何も出力しない。"""
        event = "PermissionRequest"
        cases: dict[str, dict[str, Any] | str] = {
            "空の標準入力": "",
            "JSON でない": "{not json",
            "JSON が 2 つ": '{"a":1}\n{"b":2}',
            "tool_input なし": self.payload(event, tool_input=None),
            "plan なし": self.payload(event, tool_input={"planFilePath": "/x"}),
            "plan が null": self.payload(event, tool_input={"plan": None}),
            "plan が数値": self.payload(event, tool_input={"plan": 1}),
            "plan が空文字列": self.payload(event, tool_input={"plan": ""}),
            "session_id なし": self.payload(event, session_id=None),
            "session_id が空文字列": self.payload(event, session_id=""),
            "session_id が数値": self.payload(event, session_id=1),
            "session_id が配列": self.payload(event, session_id=[CLAUDE_SESSION_ID]),
        }
        for label, payload in cases.items():
            with self.subTest(payload=label):
                self.write_approval(self.plan_sha() + "\n")

                self.assert_silent(self.run_perm(payload))
        self.assert_allowed()

    def test_outputs_nothing_when_jq_is_missing(self):
        """jq が PATH に無ければ、一致する記録があっても何も出力せず exit 0 で終わる。"""
        self.write_approval(self.plan_sha() + "\n")
        env = self.hook_env(PATH=self.path_without_jq())

        self.assert_silent(self.run_perm(env=env))

        self.assert_allowed()


class TestNoStderr(PermissionHookCase):
    """フックはどの経路でも stderr に何も出さず、exit 0 で終わる。"""

    def test_stderr_stays_empty_on_every_path(self):
        """承認・記録なし・不一致・読めない記録・payload の不備・jq なし・再帰の防止のどれでも stderr は空で exit 0。"""
        match = self.plan_sha() + "\n"
        scenarios: dict[str, tuple[str | None, Any, dict[str, str | None]]] = {
            "承認": (match, None, {}),
            "記録なし": (None, None, {}),
            "不一致": ("approved\n", None, {}),
            "空の記録": ("", None, {}),
            "JSON でない payload": (match, "{not json", {}),
            "PLAN_REVIEW_ACTIVE": (match, None, {"PLAN_REVIEW_ACTIVE": "1"}),
        }
        for label, (record, payload, overrides) in scenarios.items():
            with self.subTest(経路=label):
                if record is not None:
                    self.write_approval(record)

                run = self.run_perm(payload, env=self.hook_env(**overrides))

                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stderr, "")
                if label == "承認":
                    # 前提の観測: 承認の経路を実際に通っている。
                    self.assertEqual(self.single_json(run), self.expected_allow())
        with self.subTest(経路="ディレクトリになった記録"):
            directory = self.approval_path()
            if os.path.lexists(directory):
                directory.rename(directory.with_name(directory.name + ".discarded"))
            directory.mkdir()
            run = self.run_perm()
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        with self.subTest(経路="jq なし"):
            run = self.run_perm(env=self.hook_env(PATH=self.path_without_jq()))
            self.assertEqual((run.returncode, run.stderr), (0, ""))


class TestWithPreToolUse(PermissionHookCase):
    """PreToolUse と PermissionRequest を本番と同じ順序でつないだときの承認。"""

    def test_pre_approve_then_permission_request_allows(self):
        """PreToolUse で approve → PermissionRequest の順なら、PermissionRequest が承認する。"""
        self.assert_silent(self.run_pre())

        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())

    def test_resubmitted_plan_that_escalates_is_not_auto_approved(self):
        """PreToolUse で approve → 同じセッションで再提出した計画が escalate → PermissionRequest の順なら、承認しない。"""
        self.assert_silent(self.run_pre())
        self.plan_review_says("escalate", "再提出で判断が要る")
        self.assertEqual(
            self.single_json(self.run_pre())["hookSpecificOutput"].get("permissionDecision"), "ask"
        )

        self.assert_silent(self.run_perm())

    def test_resubmitted_same_plan_that_escalates_is_not_auto_approved(self):
        """前の計画と同じ本文を再提出して escalate になったときも、PermissionRequest は承認しない。"""
        self.assert_silent(self.run_pre())
        self.assertTrue(self.approval_path().is_file())
        self.plan_review_says("escalate")

        self.run_pre()

        self.assert_silent(self.run_perm())

    def test_resubmitted_plan_whose_review_fails_is_not_auto_approved(self):
        """PreToolUse で approve → 再提出の審査が失敗（plan-review.sh の非 0 終了・トランスクリプトなし）→ PermissionRequest の順なら、承認しない。"""
        failures: dict[str, tuple[dict[str, Any] | None, int]] = {
            "plan-review.sh の非 0 終了": (None, 1),
            "トランスクリプトなし": (
                self.payload(transcript_path=str(self.root / "missing.jsonl")),
                0,
            ),
        }
        for label, (payload, exit_code) in failures.items():
            with self.subTest(失敗=label):
                self.plan_review_says("approve")
                self.assert_silent(self.run_pre())
                # 前提の観測: 前の審査の承認の記録ができている。
                self.assertTrue(self.approval_path().is_file())
                self.plan_review_outputs('{"verdict":"approve","reason":"x"}\n', exit_code)
                self.assert_silent(self.run_pre(payload))

                self.assert_silent(self.run_perm())

    def test_resubmitted_payload_without_usable_transcript_path_is_not_auto_approved(self):
        """PreToolUse で approve → 同じセッション・同じ計画で transcript_path が無い・空・制御文字を含む・文字列でない payload の PreToolUse → PermissionRequest の順なら、承認しない。"""
        values: dict[str, Any] = {
            "空文字列": "",
            "null": None,
            "数値": 1,
            "配列": [str(self.transcript)],
            "LF を含む": str(self.transcript) + "\n",
            "DEL を含む": str(self.transcript) + chr(0x7F),
        }
        cases: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
            "キーなし": (
                self.payload(transcript_path=None),
                self.payload("PermissionRequest", transcript_path=None),
            ),
        }
        for label, value in values.items():
            pre = self.payload()
            perm = self.payload("PermissionRequest")
            # payload() は None のキーを取り除くため、JSON の null は直接入れる。
            pre["transcript_path"] = value
            perm["transcript_path"] = value
            cases[label] = (pre, perm)
        for label, (pre, perm) in cases.items():
            with self.subTest(transcript_path=label):
                self.plan_review_says("approve")
                self.assert_silent(self.run_pre())
                # 前提の観測: 前の審査の承認の記録ができている。
                self.assertTrue(self.approval_path().is_file())
                self.plan_review_says("escalate", "再提出で判断が要る")
                self.assert_silent(self.run_pre(pre))

                self.assert_silent(self.run_perm(perm))
        # 前提の観測: 同じ payload でも、直前の PreToolUse が approve なら PermissionRequest は承認する。
        self.plan_review_says("approve")
        self.assert_silent(self.run_pre())
        self.assertEqual(
            self.single_json(self.run_perm(cases["キーなし"][1])), self.expected_allow()
        )

    def test_approval_without_a_state_directory_falls_back_to_the_human(self):
        """状態ディレクトリが決まらない環境では、PreToolUse で approve → PermissionRequest の順でも承認せず、人の承認画面に至る。"""
        for label, overrides in UNRESOLVED_STATE_ENVIRONMENTS:
            with self.subTest(環境=label):
                env = self.hook_env(**overrides)
                before = len(self.plan_review_calls())

                self.assert_silent(self.run_pre(env=env))
                run = self.run_perm(env=env)

                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
                self.assertEqual(len(self.plan_review_calls()), before + 1)
        # 前提の観測: 状態ディレクトリが決まれば、同じ順序で承認する。
        self.assert_silent(self.run_pre())
        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())

    def test_second_permission_request_after_one_approval_is_not_approved(self):
        """PreToolUse で approve → PermissionRequest → PermissionRequest の順なら、2 回目は承認しない。"""
        self.assert_silent(self.run_pre())
        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())

        self.assert_silent(self.run_perm())

    def test_pre_escalate_then_permission_request_outputs_nothing(self):
        """PreToolUse で escalate → PermissionRequest の順なら、PermissionRequest は何も出力しない。"""
        self.plan_review_says("escalate", "人の判断が要る")
        self.assertEqual(
            self.single_json(self.run_pre())["hookSpecificOutput"].get("permissionDecision"), "ask"
        )

        self.assert_silent(self.run_perm())

    def test_approval_in_one_session_does_not_approve_another(self):
        """あるセッションの PreToolUse の approve は、別のセッションの PermissionRequest を承認しない。"""
        self.assert_silent(self.run_pre())

        self.assert_silent(
            self.run_perm(self.payload("PermissionRequest", session_id=OTHER_SESSION_ID))
        )
        self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())

    def test_codex_approval_through_the_real_plan_review_is_auto_approved(self):
        """本物の plan-review.sh で codex が approve を返したときも、次の PermissionRequest が承認する。"""
        env = self.hook_env(PLAN_REVIEW_SCRIPT=None)
        self.reviewer_says("codex", "approve", "指示どおり")

        self.assert_silent(self.run_pre(env=env))

        self.assertEqual(self.single_json(self.run_perm(env=env)), self.expected_allow())
        self.assertEqual(len(self.reviewer_calls("codex")), 1)

    def test_hooks_never_write_to_stderr_along_the_chain(self):
        """つないだどの順序でも、両方のフックの stderr は空で exit 0。"""
        noisy = self.write_executable(
            self.root / "fake" / "noisy-plan-review.sh",
            "printf 'plan-review noise\\n' >&2\n"
            f'exec {shlex.quote(str(self.fake_plan_review))} "$@"\n',
        )
        env = self.hook_env(PLAN_REVIEW_SCRIPT=str(noisy))
        runs = [self.run_pre(env=env), self.run_perm(env=env), self.run_perm(env=env)]

        self.assertEqual([(run.returncode, run.stderr) for run in runs], [(0, "")] * 3)
        # 前提の観測: 雑音を出す代役が実際に起動され、承認まで進んでいる。
        self.assertEqual(len(self.plan_review_calls()), 1)
        self.assertEqual(self.single_json(runs[1]), self.expected_allow())
        self.assertEqual(runs[2].stdout, "")


if __name__ == "__main__":
    unittest.main()
