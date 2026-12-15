#!/usr/bin/env python3
"""hook-pre-plan-review.sh（Claude の ExitPlanMode を審査に回す PreToolUse フック）の契約テスト。

フックは payload の tool_input.plan と、トランスクリプトから抜き出した元の指示を
plan-review.sh（PLAN_REVIEW_SCRIPT で差し替え可）に --reviewer codex --source claude で渡す。
審査の前にそのセッションの承認の記録を消し、判定に応じて次のように振る舞う。
  approve  → 何も出力せず、承認の記録（<状態ディレクトリ>/approvals/<sha256(session_id)>）に
             計画の sha256 を書く。自動承認は PermissionRequest のフックがこの記録を見て行う
  revise   → permissionDecision: deny と、指摘を含む理由
  escalate → permissionDecision: ask と、審査の理由と、tool_input と同じ updatedInput
             （updatedInput を返したときだけ理由が承認画面に表示される）
あらゆる失敗では何も出力せず exit 0 で終わり、承認の記録も残さない。
単体のケースでは plan-review.sh を記録係の代役に差し替え、本番の組み立てを通るケースでは
本物の plan-review.sh と codex のスタブを使う。ハーネスは plan_review_testlib.py にある。
"""

from __future__ import annotations

import os
import shlex
import stat
import unittest
from pathlib import Path
from typing import Any

from plan_review_testlib import (
    ANSWER,
    CLAUDE_PLAN,
    CLAUDE_SESSION_ID,
    ESCALATE_REASON_HEADING,
    EXCLUDED_MARKERS,
    OTHER_SESSION_ID,
    PRE_HOOK,
    REQUEST_FIRST,
    REQUEST_LAST,
    UNRESOLVED_STATE_ENVIRONMENTS,
    ExitPlanModeHookCase,
    claude_transcript_lines,
    plan_text,
    same_text_ignoring_final_newline,
    verdict_json,
)

# payload の識別子に混ぜる制御文字（ラベル, 文字）。
CONTROL_CHARACTERS = (
    ("NUL", chr(0)),
    ("LF", "\n"),
    ("TAB", "\t"),
    ("US", chr(0x1F)),
    ("DEL", chr(0x7F)),
)

# 理由に混ぜる、JSON の文字列としてエスケープが要る文字・非 ASCII の文字（ラベル, 文字列）。
REASON_CHARACTERS = (
    ("改行", "一行目\n二行目"),
    ("CRLF", "一行目\r\n二行目"),
    ("引用符", 'これは "引用" です'),
    ("バックスラッシュ", "C:\\path\\to と \\n という 2 文字"),
    ("非 ASCII", "日本語と絵文字 \U0001f600 と U+2028 の" + chr(0x2028) + "区切り"),
)


class TestHookFile(unittest.TestCase):
    """フック本体のファイル。"""

    def test_hook_is_an_executable_bash_script(self):
        """hook-pre-plan-review.sh は実行権限付きの bash スクリプトである。"""
        self.assertTrue(PRE_HOOK.is_file(), f"missing: {PRE_HOOK}")
        self.assertTrue(os.access(PRE_HOOK, os.X_OK))
        first_line = PRE_HOOK.read_text(encoding="utf-8").splitlines()[0]
        self.assertTrue(first_line.startswith("#!"), first_line)
        self.assertIn("bash", first_line)


class PreHookCase(ExitPlanModeHookCase):
    def assert_reviewed_normally(self, env: dict[str, str] | None = None) -> None:
        """前提の観測: 同じ準備で正しい payload なら審査に回り、応答か承認の記録が残る。

        何も出力しないことを確かめるテストが、常に何もしない実装で素通りしないようにする。
        """
        before = len(self.plan_review_calls())
        run = self.run_pre(env=env)
        self.assertEqual(len(self.plan_review_calls()), before + 1)
        self.assertTrue(
            run.stdout != "" or self.approval_path().is_file(),
            "the control run neither produced output nor wrote an approval record",
        )

    def assert_silent_without_approval(self, run: Any) -> None:
        self.assert_silent(run)
        self.assert_no_approval()


class TestVerdictOutput(PreHookCase):
    """plan-review.sh の判定を PreToolUse の応答と承認の記録に写す。"""

    def test_approve_outputs_nothing_and_records_the_plan_hash(self):
        """approve なら何も出力せず、そのセッションの承認の記録に計画の sha256 の 1 行を書く。"""
        self.plan_review_says("approve", "指示どおり")

        run = self.run_pre()

        self.assert_silent(run)
        self.assertEqual(run.stderr, "")
        self.assert_approval_records_plan()

    def test_approval_record_is_private_to_the_user(self):
        """承認の記録とその置き場所（approvals）は、本人以外に読み書きの権限が無い。"""
        self.plan_review_says("approve")

        self.assert_silent(self.run_pre())

        record = self.approval_path()
        self.assertTrue(record.is_file())
        self.assertEqual(stat.S_IMODE(record.stat().st_mode) & 0o077, 0, oct(record.stat().st_mode))
        directory = self.approvals_dir()
        self.assertEqual(
            stat.S_IMODE(directory.stat().st_mode) & 0o077, 0, oct(directory.stat().st_mode)
        )

    def test_approve_replaces_the_record_with_the_latest_plan(self):
        """同じセッションで別の計画が approve されると、承認の記録は後の計画の sha256 になる。"""
        self.plan_review_says("approve")
        self.assert_silent(self.run_pre())
        self.assert_approval_records_plan()
        second_plan = plan_text("なし", title="二つ目の計画")
        self.tool_input = {"plan": second_plan}

        self.assert_silent(self.run_pre())

        self.assert_approval_records_plan(second_plan)

    def test_approve_records_only_its_own_session(self):
        """approve の記録はそのセッションの分だけで、別のセッションの記録には触れない。"""
        other = self.write_approval(self.plan_sha() + "\n", session_id=OTHER_SESSION_ID)
        other_bytes = other.read_bytes()
        self.plan_review_says("approve")

        self.assert_silent(self.run_pre())

        self.assert_approval_records_plan()
        self.assertEqual(other.read_bytes(), other_bytes)

    def test_revise_denies_with_the_reason(self):
        """revise なら permissionDecision: deny を返し、permissionDecisionReason に審査の指摘を入れる。承認の記録は書かない。"""
        self.plan_review_says("revise", "完了条件が欠けている-理由マーカー")

        output = self.pre_decision(self.run_pre(), "deny")

        self.assertIn("完了条件が欠けている-理由マーカー", output["permissionDecisionReason"])
        self.assert_no_approval()

    def test_escalate_asks_with_the_reason_and_the_original_input(self):
        """escalate なら permissionDecision: ask を返し、審査の理由と、tool_input と同じ updatedInput を入れる。承認の記録は書かない。"""
        self.plan_review_says("escalate", "代替案を採っている-理由マーカー")

        output = self.pre_decision(self.run_pre(), "ask")

        self.assertIn("代替案を採っている-理由マーカー", output["permissionDecisionReason"])
        self.assertEqual(output.get("updatedInput"), self.tool_input)
        self.assert_no_approval()
        self.assertEqual(len(self.plan_review_calls()), 1)

    def test_escalate_echoes_an_input_with_special_characters_unchanged(self):
        """計画とその他のキーに引用符・バックスラッシュ・コマンド置換風の文字列・U+2028 があっても、updatedInput は tool_input のまま。"""
        self.plan_review_says("escalate")
        self.tool_input = {
            "plan": CLAUDE_PLAN,
            "planFilePath": '/x/"q"/\\plan.md',
            "extra": [1, None, {"k": "v" + chr(0x2028)}],
        }

        output = self.pre_decision(self.run_pre(), "ask")

        self.assertEqual(output.get("updatedInput"), self.tool_input)

    def test_reasons_with_characters_that_need_escaping_stay_valid_json(self):
        """理由が改行・CRLF・引用符・バックスラッシュ・非 ASCII を含んでも、応答は 1 つの JSON で、理由はそのまま入る。"""
        for verdict, decision in (("revise", "deny"), ("escalate", "ask")):
            for label, text in REASON_CHARACTERS:
                with self.subTest(判定=verdict, 文字=label):
                    reason = f"前-{label}-{text}-後"
                    self.plan_review_says(verdict, reason)

                    output = self.pre_decision(self.run_pre(), decision)

                    self.assertIn(reason, output["permissionDecisionReason"])

    def test_unusable_review_results_output_nothing(self):
        """plan-review.sh の出力が使えない形・非 0 終了なら、何も出力せず exit 0 で終わり、承認の記録も残さない。"""
        approve = '{"verdict":"approve","reason":"x"}\n'
        cases = {
            "未知の判定": ('{"verdict":"allow","reason":"x"}\n', 0),
            "判定の欠落": ('{"reason":"x"}\n', 0),
            "判定が配列": ('{"verdict":["approve"],"reason":"x"}\n', 0),
            "理由が文字列でない": ('{"verdict":"escalate","reason":null}\n', 0),
            "JSON が 2 つ": (approve + approve, 0),
            "JSON でない": ("approve\n", 0),
            "空": ("", 0),
            "approve でも非 0 終了": (approve, 1),
        }
        self.plan_review_says("approve")
        self.assert_reviewed_normally()
        for label, (stdout, exit_code) in cases.items():
            with self.subTest(出力=label):
                self.plan_review_outputs(stdout, exit_code)

                self.assert_silent_without_approval(self.run_pre())


class TestStaleApproval(PreHookCase):
    """審査の前に、そのセッションの古い承認の記録を消す。"""

    def approve_first(self) -> None:
        """前提: 同じ計画が一度 approve され、承認の記録が残っている。"""
        self.plan_review_says("approve")
        self.assert_silent(self.run_pre())
        self.assert_approval_records_plan()

    def test_non_approve_verdicts_remove_the_previous_approval(self):
        """前の審査が approve でも、次の審査が revise・escalate なら、そのセッションの承認の記録は残らない。"""
        for verdict in ("revise", "escalate"):
            with self.subTest(判定=verdict):
                self.approve_first()
                self.plan_review_says(verdict)

                self.assertNotEqual(self.run_pre().stdout, "")

                self.assert_no_approval()

    def test_review_failures_remove_the_previous_approval(self):
        """前の審査が approve でも、次の審査の結果が使えない・plan-review.sh が失敗するなら、承認の記録は残らない。"""
        cases = {
            "使えない出力": ("approve\n", 0),
            "非 0 終了": ('{"verdict":"approve","reason":"x"}\n', 1),
            "空": ("", 0),
        }
        for label, (stdout, exit_code) in cases.items():
            with self.subTest(結果=label):
                self.approve_first()
                self.plan_review_outputs(stdout, exit_code)

                self.assert_silent_without_approval(self.run_pre())

    def test_missing_plan_review_script_removes_the_previous_approval(self):
        """前の審査が approve でも、次に plan-review.sh を起動できなければ、承認の記録は残らない。"""
        self.approve_first()
        env = self.hook_env(PLAN_REVIEW_SCRIPT=str(self.root / "fake" / "missing.sh"))

        self.assert_silent_without_approval(self.run_pre(env=env))

    def test_unreadable_transcript_removes_the_previous_approval(self):
        """前の審査が approve でも、次の呼び出しでトランスクリプトが存在しない・読めない・ディレクトリ・パスの指定が無いなら、承認の記録は残らない。"""
        unreadable = self.write_jsonl("unreadable.jsonl", claude_transcript_lines())
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o600)
        cases = {
            "存在しない": self.payload(transcript_path=str(self.root / "missing.jsonl")),
            "ディレクトリ": self.payload(transcript_path=str(self.root)),
            "パスの指定なし": self.payload(transcript_path=None),
        }
        if os.geteuid() != 0:
            cases["読めない"] = self.payload(transcript_path=str(unreadable))
        for label, payload in cases.items():
            with self.subTest(トランスクリプト=label):
                self.approve_first()

                self.assert_silent_without_approval(self.run_pre(payload))
        if os.geteuid() == 0:
            self.skipTest("running as root; permission bits do not make a file unreadable")

    def test_unusable_transcript_path_removes_the_previous_approval(self):
        """前の審査が approve でも、次の payload の transcript_path が空・制御文字を含む・文字列でない（null・数値・真偽値・配列・オブジェクト）なら、承認の記録は残らない。"""
        cases: dict[str, Any] = {
            "空文字列": "",
            "null": None,
            "数値": 1,
            "真偽値": True,
            "配列": [str(self.transcript)],
            "オブジェクト": {"path": str(self.transcript)},
        }
        lines = claude_transcript_lines()
        for label, char in CONTROL_CHARACTERS:
            if char == chr(0):
                # NUL はファイル名に使えないため、実在しないパスの値として混ぜる。
                cases[f"{label} を含む"] = str(self.root / f"trans{char}cript.jsonl")
            else:
                transcript = self.write_jsonl(f"trans{char}cript.jsonl", lines)
                self.assertTrue(transcript.is_file())
                cases[f"{label} を含む"] = str(transcript)
        for label, value in cases.items():
            with self.subTest(transcript_path=label):
                self.approve_first()
                payload = self.payload()
                # payload() は None のキーを取り除くため、JSON の null は直接入れる。
                payload["transcript_path"] = value

                self.assert_silent_without_approval(self.run_pre(payload))

    def test_unusable_plan_removes_the_previous_approval(self):
        """前の審査が approve でも、次の payload の tool_input がオブジェクトでない・計画本文が無い・空・文字列でないなら、承認の記録は残らない。"""
        without_tool_input = self.payload(tool_input=None)
        null_tool_input = self.payload()
        # payload() は None のキーを取り除くため、JSON の null は直接入れる。
        null_tool_input["tool_input"] = None
        cases: dict[str, dict[str, Any]] = {
            "tool_input なし": without_tool_input,
            "tool_input が null": null_tool_input,
            "tool_input が文字列": self.payload(tool_input=CLAUDE_PLAN),
            "tool_input が配列": self.payload(tool_input=[CLAUDE_PLAN]),
            "plan なし": self.payload(tool_input={"planFilePath": "/x"}),
            "plan が null": self.payload(tool_input={"plan": None}),
            "plan が数値": self.payload(tool_input={"plan": 1}),
            "plan が配列": self.payload(tool_input={"plan": [CLAUDE_PLAN]}),
            "plan が空文字列": self.payload(tool_input={"plan": ""}),
        }
        for label, payload in cases.items():
            with self.subTest(payload=label):
                self.approve_first()

                self.assert_silent_without_approval(self.run_pre(payload))

    def test_other_tools_keep_the_approval(self):
        """tool_name が ExitPlanMode 以外の呼び出しでは、そのセッションの承認の記録に触れず、続く ExitPlanMode の PermissionRequest はその記録で承認する。"""
        for tool in ("Bash", "Write", "exitplanmode", ""):
            with self.subTest(ツール=tool):
                self.approve_first()
                record_bytes = self.approval_path().read_bytes()

                self.assert_silent(self.run_pre(self.payload(tool_name=tool)))

                self.assertEqual(self.approval_path().read_bytes(), record_bytes)
                self.assertEqual(self.single_json(self.run_perm()), self.expected_allow())
        # 前提の観測: 同じ準備で ExitPlanMode の呼び出しなら、審査が失敗しても記録は消える。
        self.approve_first()
        self.plan_review_outputs("", 1)
        self.assert_silent_without_approval(self.run_pre())

    def test_other_sessions_keep_their_approval(self):
        """古い記録を消すのは同じセッションの分だけで、別のセッションの承認の記録は残る。"""
        other = self.write_approval(self.plan_sha() + "\n", session_id=OTHER_SESSION_ID)
        other_bytes = other.read_bytes()
        self.plan_review_says("escalate")

        self.pre_decision(self.run_pre(), "ask")

        self.assertEqual(other.read_bytes(), other_bytes)


class TestStateDirectory(PreHookCase):
    """承認の記録の置き場所は plan-review.sh の状態ディレクトリと同じ規則で決まる。"""

    def test_falls_back_to_xdg_state_home(self):
        """PLAN_REVIEW_STATE_DIR が無ければ、承認の記録は $XDG_STATE_HOME/plan-review/approvals に置く。"""
        self.plan_review_says("approve")
        env = self.hook_env(PLAN_REVIEW_STATE_DIR=None)

        self.assert_silent(self.run_pre(env=env))

        expected = self.approval_path(state_dir=self.xdg_state / "plan-review")
        self.assertTrue(expected.is_file(), f"missing: {expected}")
        self.assertEqual(expected.read_bytes().strip(), self.plan_sha().encode("ascii"))
        self.assertFalse(os.path.lexists(self.state_dir))

    def test_falls_back_to_home_without_xdg_state_home(self):
        """PLAN_REVIEW_STATE_DIR も XDG_STATE_HOME も無ければ、$HOME/.local/state/plan-review/approvals に置く。"""
        self.plan_review_says("approve")
        env = self.hook_env(PLAN_REVIEW_STATE_DIR=None, XDG_STATE_HOME=None)

        self.assert_silent(self.run_pre(env=env))

        expected = self.approval_path(state_dir=self.home / ".local" / "state" / "plan-review")
        self.assertTrue(expected.is_file(), f"missing: {expected}")
        self.assertEqual(expected.read_bytes().strip(), self.plan_sha().encode("ascii"))


class TestUndeletableStaleApproval(PreHookCase):
    """そのセッションの古い承認の記録を消せないときは、審査役を起動せず何も出力しない。"""

    def assert_stopped_before_review(self, run: Any) -> None:
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        self.assertEqual(self.plan_review_calls(), [], "plan-review.sh must not be invoked")
        self.assertEqual(self.all_reviewer_calls(), [], "no reviewer may be launched")

    def test_record_path_that_is_a_directory_stops_before_review(self):
        """承認の記録のパスがディレクトリになっていると、判定が approve・revise・escalate のどれでも、審査役を起動せず何も出力せず、そのディレクトリにも触れない。"""
        directory = self.approval_path()
        directory.mkdir(parents=True)
        inner = directory / "inner"
        inner.write_text(self.plan_sha() + "\n", encoding="utf-8")
        inner_bytes = inner.read_bytes()
        for verdict in ("approve", "revise", "escalate"):
            with self.subTest(判定=verdict):
                self.plan_review_says(verdict)

                self.assert_stopped_before_review(self.run_pre())

                self.assertTrue(directory.is_dir())
                self.assertEqual(inner.read_bytes(), inner_bytes)
        with self.subTest(組み立て="本物の plan-review.sh"):
            self.reviewer_says("codex", "escalate")

            self.assert_stopped_before_review(
                self.run_pre(env=self.hook_env(PLAN_REVIEW_SCRIPT=None))
            )

            self.assertEqual(self.decision_log(), [])
        # 前提の観測: 記録の場所が空けば、同じ準備で審査に回る。
        directory.rename(directory.with_name(directory.name + ".discarded"))
        self.plan_review_says("escalate")
        self.assert_reviewed_normally()

    def test_record_in_an_unwritable_approvals_directory_stops_before_review(self):
        """承認の記録の置き場所（approvals）に書き込めず記録を消せないと、審査役を起動せず何も出力せず、記録はそのまま残る。"""
        if os.geteuid() == 0:
            self.skipTest("running as root; permission bits do not block removal")
        record = self.write_approval(self.plan_sha() + "\n")
        record_bytes = record.read_bytes()
        approvals = self.approvals_dir()
        approvals.chmod(0o500)
        self.addCleanup(approvals.chmod, 0o700)
        self.plan_review_says("escalate")

        self.assert_stopped_before_review(self.run_pre())

        self.assertEqual(record.read_bytes(), record_bytes)
        self.assertEqual(sorted(os.listdir(approvals)), [record.name])
        # 前提の観測: 書き込めるようになれば、同じ準備で記録を消して審査に回る。
        approvals.chmod(0o700)
        self.assert_reviewed_normally()
        self.assert_no_approval()


class TestUnresolvedStateDirectory(PreHookCase):
    """状態ディレクトリが決まらないときも審査はするが、承認の記録は書かない。"""

    def assert_no_state_written(self) -> None:
        """どの候補の場所にも状態ディレクトリを作らず、作業ディレクトリにも何も置かない。"""
        for candidate in (
            self.state_dir,
            self.xdg_state / "plan-review",
            self.home / ".local" / "state" / "plan-review",
            self.home / "state",
        ):
            self.assertFalse(os.path.lexists(candidate), f"must not be created: {candidate}")
        self.assertEqual(sorted(os.listdir(self.workdir)), [])

    def test_revise_and_escalate_are_returned_as_usual(self):
        """状態ディレクトリが決まらない（PLAN_REVIEW_STATE_DIR・XDG_STATE_HOME が絶対パスでない、HOME も無い）ときも審査し、revise は deny、escalate は ask と updatedInput を理由とともに返す。"""
        for label, overrides in UNRESOLVED_STATE_ENVIRONMENTS:
            for verdict, decision in (("revise", "deny"), ("escalate", "ask")):
                with self.subTest(環境=label, 判定=verdict):
                    reason = f"理由マーカー-{verdict}-{label}"
                    self.plan_review_says(verdict, reason)
                    before = len(self.plan_review_calls())

                    run = self.run_pre(env=self.hook_env(**overrides))

                    self.assertEqual(run.stderr, "")
                    output = self.pre_decision(run, decision)
                    self.assertIn(reason, output["permissionDecisionReason"])
                    if decision == "ask":
                        self.assertEqual(output.get("updatedInput"), self.tool_input)
                    self.assertEqual(len(self.plan_review_calls()), before + 1)
        self.assert_no_state_written()

    def test_approve_outputs_nothing_and_writes_no_record(self):
        """状態ディレクトリが決まらないときに approve なら、審査はしたうえで何も出力せず、承認の記録をどこにも書かない（人の承認画面に至る）。"""
        self.plan_review_says("approve")
        for label, overrides in UNRESOLVED_STATE_ENVIRONMENTS:
            with self.subTest(環境=label):
                before = len(self.plan_review_calls())

                run = self.run_pre(env=self.hook_env(**overrides))

                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
                self.assertEqual(len(self.plan_review_calls()), before + 1)
        self.assert_no_state_written()
        # 前提の観測: 状態ディレクトリが決まれば、同じ approve で承認の記録を書く。
        self.assert_silent(self.run_pre())
        self.assert_approval_records_plan()


class TestApprovalsDirectoryCreation(PreHookCase):
    """承認の記録の置き場所（approvals）は approve のときだけ本人専用で作る。"""

    def test_non_approve_outcomes_do_not_create_the_approvals_directory(self):
        """revise・escalate・使えない審査結果・plan-review.sh の失敗では、状態ディレクトリも approvals も作らない。"""
        cases = {
            "revise": (verdict_json("revise") + "\n", 0),
            "escalate": (verdict_json("escalate") + "\n", 0),
            "使えない出力": ("approve\n", 0),
            "approve でも非 0 終了": (verdict_json("approve") + "\n", 1),
        }
        for label, (stdout, exit_code) in cases.items():
            with self.subTest(結果=label):
                self.plan_review_outputs(stdout, exit_code)

                self.assertEqual(self.run_pre().returncode, 0)

                self.assertFalse(os.path.lexists(self.approvals_dir()))
                self.assertFalse(os.path.lexists(self.state_dir))
        # 前提の観測: approve なら同じ場所に approvals を作る。
        self.plan_review_says("approve")
        self.assert_silent(self.run_pre())
        self.assertTrue(self.approvals_dir().is_dir())

    def test_approve_creates_approvals_as_0700_under_a_permissive_umask(self):
        """呼び出し元の umask が 002 でも、approve で作る approvals は 700 で、新しく作る状態ディレクトリも本人以外の権限を持たない。"""
        self.plan_review_says("approve")
        previous = os.umask(0o002)
        try:
            run = self.run_pre()
        finally:
            os.umask(previous)

        self.assert_silent(run)
        self.assert_approval_records_plan()
        self.assertEqual(stat.S_IMODE(self.approvals_dir().stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.state_dir.stat().st_mode) & 0o077, 0)

    def test_existing_state_directory_keeps_its_mode(self):
        """既にある状態ディレクトリ（755・750・711）の権限は approve の後も変わらず、その中に approvals を 700 で作る。"""
        self.plan_review_says("approve")
        for mode in (0o755, 0o750, 0o711):
            with self.subTest(権限=oct(mode)):
                state = self.root / f"state-{mode:o}"
                state.mkdir()
                state.chmod(mode)

                run = self.run_pre(env=self.hook_env(PLAN_REVIEW_STATE_DIR=str(state)))

                self.assert_silent(run)
                self.assertTrue(self.approval_path(state_dir=state).is_file())
                self.assertEqual(stat.S_IMODE(state.stat().st_mode), mode)
                self.assertEqual(stat.S_IMODE(self.approvals_dir(state).stat().st_mode), 0o700)


class TestEscalationReason(PreHookCase):
    """escalate の理由の書式。"""

    def test_escalate_reason_starts_with_the_heading_and_holds_the_review_reason(self):
        """escalate の permissionDecisionReason は「計画の審査（Codex）: escalate（人の判断が必要）」で始まり、その後に審査の理由を含む。"""
        with self.subTest(組み立て="plan-review.sh の代役"):
            self.plan_review_says("escalate", "代役の理由マーカー-6")

            reason = self.pre_decision(self.run_pre(), "ask")["permissionDecisionReason"]

            self.assertTrue(reason.startswith(ESCALATE_REASON_HEADING), reason)
            self.assertIn("代役の理由マーカー-6", reason[len(ESCALATE_REASON_HEADING) :])
        with self.subTest(組み立て="本物の plan-review.sh"):
            self.reviewer_says("codex", "escalate", "codex の理由マーカー-6")
            env = self.hook_env(PLAN_REVIEW_SCRIPT=None)

            reason = self.pre_decision(self.run_pre(env=env), "ask")["permissionDecisionReason"]

            self.assertTrue(reason.startswith(ESCALATE_REASON_HEADING), reason)
            self.assertIn("codex の理由マーカー-6", reason[len(ESCALATE_REASON_HEADING) :])


class TestInvocation(PreHookCase):
    """plan-review.sh への受け渡し。"""

    def test_passes_reviewer_source_session_and_plan(self):
        """plan-review.sh を --reviewer codex --source claude と payload の session_id で呼び、計画本文を渡す。"""
        self.plan_review_says("escalate")

        self.run_pre()

        call = self.only_plan_review_call()
        self.assertEqual(call.option("--reviewer"), "codex")
        self.assertEqual(call.option("--source"), "claude")
        self.assertEqual(call.option("--session-id"), CLAUDE_SESSION_ID)
        self.assertTrue(same_text_ignoring_final_newline(call.plan, CLAUDE_PLAN), repr(call.plan))

    def test_request_holds_user_instructions_and_question_answers_in_order(self):
        """元の指示にはユーザーの発言と AskUserQuestion の回答が順に入り、メタ行・コマンド行・通知・他の発言は入らない。"""
        self.plan_review_says("escalate")

        self.run_pre()

        request = self.only_plan_review_call().request
        self.assertIsNotNone(request, "--request-file must point to a readable file")
        assert request is not None
        positions = [request.find(text) for text in (REQUEST_FIRST, "回答マーカー-B", REQUEST_LAST)]
        self.assertTrue(all(p >= 0 for p in positions), (positions, request))
        self.assertEqual(positions, sorted(positions), request)
        self.assertIn(ANSWER, request)
        for marker in EXCLUDED_MARKERS:
            self.assertNotIn(marker, request)

    def assert_request_without(self, label: str, line: dict[str, Any], marker: str) -> None:
        """``line`` を 1 行足したトランスクリプトで、通常の指示と回答は入り ``marker`` は入らないこと。"""
        before = len(self.plan_review_calls())
        self.transcript = self.write_jsonl(
            f"transcript-{label}.jsonl", [*claude_transcript_lines(), line]
        )

        self.run_pre()

        calls = self.plan_review_calls()
        self.assertEqual(len(calls), before + 1)
        request = calls[-1].request
        self.assertIsNotNone(request, "--request-file must point to a readable file")
        assert request is not None
        # 前提の観測: 同じトランスクリプトの通常の発言と回答は入る。
        for expected in (REQUEST_FIRST, "回答マーカー-B", REQUEST_LAST):
            self.assertIn(expected, request)
        self.assertNotIn(marker, request)

    def test_request_excludes_lines_not_typed_by_the_user(self):
        """圧縮の要約・トランスクリプト専用の行・本文が < で始まる行（!コマンドの入出力・メモリ入力・未知のタグ）は、それぞれ単独で入っても元の指示に入らない。"""
        self.plan_review_says("escalate")

        def user(content: str, **extra: Any) -> dict[str, Any]:
            return {"type": "user", "message": {"role": "user", "content": content}, **extra}

        cases = {
            "圧縮の要約": (
                user("これまでの会話の要約です。要約マーカー-1", isCompactSummary=True),
                "要約マーカー-1",
            ),
            "トランスクリプト専用": (
                user("画面にだけ出す行です。表示専用マーカー-2", isVisibleInTranscriptOnly=True),
                "表示専用マーカー-2",
            ),
            "bash-input": (
                user("<bash-input>ls bash入力マーカー-3</bash-input>"),
                "bash入力マーカー-3",
            ),
            "bash-stdout": (
                user("<bash-stdout>出力 bash出力マーカー-4</bash-stdout>"),
                "bash出力マーカー-4",
            ),
            "bash-stderr": (
                user("<bash-stderr>エラー bashエラーマーカー-5</bash-stderr>"),
                "bashエラーマーカー-5",
            ),
            "user-memory-input": (
                user("<user-memory-input>覚えて メモリ入力マーカー-6</user-memory-input>"),
                "メモリ入力マーカー-6",
            ),
            "未知のタグ": (user("<foo-bar>未知タグマーカー-7</foo-bar>"), "未知タグマーカー-7"),
        }
        for label, (line, marker) in cases.items():
            with self.subTest(行=label):
                self.assert_request_without(label, line, marker)

    def test_request_keeps_lines_whose_body_starts_with_whitespace_before_angle_bracket(self):
        """本文の先頭が空白で、その後に < が続く行は、先頭が < ではないため元の指示に入る。"""
        self.plan_review_says("escalate")
        lines = {
            "空白と既知のタグ": " <command-name>空白始まりマーカー-8</command-name>",
            "タブと未知のタグ": "\t<foo-bar>タブ始まりマーカー-9</foo-bar>",
        }
        for label, content in lines.items():
            with self.subTest(行=label):
                before = len(self.plan_review_calls())
                self.transcript = self.write_jsonl(
                    f"transcript-{label}.jsonl",
                    [
                        *claude_transcript_lines(),
                        {"type": "user", "message": {"role": "user", "content": content}},
                    ],
                )

                self.run_pre()

                calls = self.plan_review_calls()
                self.assertEqual(len(calls), before + 1)
                self.assertIn(content, calls[-1].request or "")

    def test_request_excludes_lines_whose_flags_are_not_exactly_false(self):
        """isMeta・isCompactSummary・isVisibleInTranscriptOnly のどれかが true や真偽値の false 以外の値（"true"・"false"・1・0・null）なら、その行は元の指示に入らない。"""
        self.plan_review_says("escalate")
        values = {
            "true": True,
            '文字列 "true"': "true",
            '文字列 "false"': "false",
            "1": 1,
            "0": 0,
            "null": None,
        }
        for index, flag in enumerate(("isMeta", "isCompactSummary", "isVisibleInTranscriptOnly")):
            for value_index, (value_label, value) in enumerate(values.items()):
                marker = f"フラグ値マーカー-{index}-{value_index}"
                line = {
                    "type": "user",
                    "message": {"role": "user", "content": f"指示に見える行 {marker}"},
                    flag: value,
                }
                with self.subTest(キー=flag, 値=value_label):
                    self.assert_request_without(f"{flag}-{value_index}", line, marker)

    def test_request_excludes_lines_whose_type_is_not_exactly_user(self):
        """type が "User" や ["user"] のように文字列 "user" ちょうどでない行は、元の指示に入らない。"""
        self.plan_review_says("escalate")
        cases = {
            "大文字始まり": ("User", "型違いマーカー-1"),
            "配列": (["user"], "型違いマーカー-2"),
        }
        for label, (type_value, marker) in cases.items():
            line = {
                "type": type_value,
                "message": {"role": "user", "content": f"指示に見える行 {marker}"},
            }
            with self.subTest(type=label):
                self.assert_request_without(label, line, marker)

    def test_request_keeps_lines_whose_flags_are_absent_or_false(self):
        """isMeta・isCompactSummary・isVisibleInTranscriptOnly がキーごと無い行と、3 つとも false の行は元の指示に入る。"""
        self.plan_review_says("escalate")
        absent = "フラグ無しマーカー-1"
        all_false = "フラグ false マーカー-2"
        self.transcript = self.write_jsonl(
            "transcript-flags-off.jsonl",
            [
                *claude_transcript_lines(),
                {"type": "user", "message": {"role": "user", "content": absent}},
                {
                    "type": "user",
                    "message": {"role": "user", "content": all_false},
                    "isMeta": False,
                    "isCompactSummary": False,
                    "isVisibleInTranscriptOnly": False,
                },
            ],
        )

        self.run_pre()

        request = self.only_plan_review_call().request or ""
        self.assertIn(absent, request)
        self.assertIn(all_false, request)

    def test_request_keeps_lines_whose_body_starts_with_a_newline_before_angle_bracket(self):
        """本文の先頭が改行で、その後に < が続く行は、先頭が < ではないため元の指示に入る。"""
        self.plan_review_says("escalate")
        content = "\n<command-name>改行始まりマーカー-10</command-name>"
        self.transcript = self.write_jsonl(
            "transcript-newline.jsonl",
            [
                *claude_transcript_lines(),
                {"type": "user", "message": {"role": "user", "content": content}},
            ],
        )

        self.run_pre()

        self.assertIn(content, self.only_plan_review_call().request or "")

    def test_broken_transcript_lines_are_skipped(self):
        """トランスクリプトに壊れた行があっても、残りの行から指示を抜き出して審査に進む。"""
        self.plan_review_says("approve")

        self.assert_silent(self.run_pre())

        self.assert_approval_records_plan()
        self.assertIn(REQUEST_LAST, self.only_plan_review_call().request or "")


class TestGuards(PreHookCase):
    """審査に回さない・回せない場合は何もせず exit 0 で終わる。"""

    def test_does_nothing_while_plan_review_is_active(self):
        """PLAN_REVIEW_ACTIVE=1 のとき、plan-review.sh も審査役も呼ばず、何も出力せず、承認の記録にも触れない。"""
        self.plan_review_says("approve")
        self.assert_silent(self.run_pre())
        self.assertEqual(len(self.plan_review_calls()), 1)
        record = self.approval_path()
        record_bytes = record.read_bytes()
        self.plan_review_says("escalate")

        run = self.run_pre(env=self.hook_env(PLAN_REVIEW_ACTIVE="1"))

        self.assert_silent(run)
        self.assertEqual(len(self.plan_review_calls()), 1)
        self.assertEqual(self.all_reviewer_calls(), [])
        self.assertEqual(record.read_bytes(), record_bytes)

    def test_any_non_empty_plan_review_active_disables_the_hook(self):
        """PLAN_REVIEW_ACTIVE が空でなければ値が "1" 以外（"0"・"yes"・空白）でも、plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("approve")
        for value in ("0", "yes", "false", " "):
            with self.subTest(PLAN_REVIEW_ACTIVE=repr(value)):
                self.assert_silent_without_approval(
                    self.run_pre(env=self.hook_env(PLAN_REVIEW_ACTIVE=value))
                )
        self.assertEqual(self.plan_review_calls(), [])
        # 前提の観測: 空の値なら無効化されず審査に回る。
        self.assert_reviewed_normally(env=self.hook_env(PLAN_REVIEW_ACTIVE=""))

    def test_ignores_other_tools(self):
        """tool_name が ExitPlanMode 以外なら plan-review.sh を呼ばずに何も出力しない。"""
        self.plan_review_says("approve")
        for tool in ("Bash", "Write", "exitplanmode", ""):
            with self.subTest(ツール=tool):
                self.assert_silent_without_approval(self.run_pre(self.payload(tool_name=tool)))
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()

    def test_transcript_that_cannot_be_read_outputs_nothing(self):
        """トランスクリプトが存在しない・読めない・パスの指定が無いときは、審査に回さず何も出力しない。"""
        self.plan_review_says("approve")
        unreadable = self.write_jsonl("unreadable.jsonl", claude_transcript_lines())
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o600)
        cases = {
            "存在しない": self.payload(transcript_path=str(self.root / "missing.jsonl")),
            "パスの指定なし": self.payload(transcript_path=None),
            "ディレクトリ": self.payload(transcript_path=str(self.root)),
        }
        if os.geteuid() != 0:
            cases["読めない"] = self.payload(transcript_path=str(unreadable))
        else:
            self.skipTest("running as root; permission bits do not make a file unreadable")
        for label, payload in cases.items():
            with self.subTest(トランスクリプト=label):
                self.assert_silent_without_approval(self.run_pre(payload))
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()

    def test_malformed_payloads_output_nothing(self):
        """payload が JSON でない・計画本文が無い・文字列でないときは、審査に回さず何も出力しない。"""
        self.plan_review_says("approve")
        cases: dict[str, dict[str, Any] | str] = {
            "空の標準入力": "",
            "JSON でない": "{not json",
            "JSON が 2 つ": '{"a":1}\n{"b":2}',
            "tool_input なし": self.payload(tool_input=None),
            "plan なし": self.payload(tool_input={"planFilePath": "/x"}),
            "plan が null": self.payload(tool_input={"plan": None}),
            "plan が数値": self.payload(tool_input={"plan": 1}),
            "plan が空文字列": self.payload(tool_input={"plan": ""}),
        }
        for label, payload in cases.items():
            with self.subTest(payload=label):
                self.assert_silent_without_approval(self.run_pre(payload))
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()

    def test_outputs_nothing_when_jq_is_missing(self):
        """jq が PATH に無ければ何も出力せず exit 0 で終わる。"""
        self.plan_review_says("approve")
        env = self.hook_env(PATH=self.path_without_jq())

        run = self.run_pre(env=env)

        self.assert_silent_without_approval(run)
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()

    def test_unusable_session_id_or_transcript_path_outputs_nothing(self):
        """session_id・transcript_path が空・制御文字を含む・文字列でないときは、plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("approve")
        bad_values: dict[str, Any] = {
            "空文字列": "",
            "null": None,
            "数値": 1,
            "真偽値": True,
            "配列": [CLAUDE_SESSION_ID],
            "オブジェクト": {"id": CLAUDE_SESSION_ID},
        }
        cases: dict[str, dict[str, Any]] = {}
        for label, value in bad_values.items():
            for field in ("session_id", "transcript_path"):
                payload = self.payload()
                payload[field] = value
                cases[f"{field} が{label}"] = payload
        # 制御文字は、それ以外は正しい値に混ぜる。トランスクリプトは制御文字を含む名前で実在させる。
        lines = claude_transcript_lines()
        for label, char in CONTROL_CHARACTERS:
            payload = self.payload()
            payload["session_id"] = "session" + char + "id"
            cases[f"session_id に {label}"] = payload
            if char != chr(0):
                transcript = self.write_jsonl(f"trans{char}cript.jsonl", lines)
                self.assertTrue(transcript.is_file())
                cases[f"transcript_path に {label}"] = self.payload(transcript_path=str(transcript))
        for label, payload in cases.items():
            with self.subTest(payload=label):
                self.assert_silent(self.run_pre(payload))
        self.assertEqual(self.plan_review_calls(), [])
        self.assertFalse(
            os.path.lexists(self.approvals_dir()) and any(self.approvals_dir().iterdir()),
            "no approval record may be written for an unusable payload",
        )
        self.assert_reviewed_normally()


class TestNoStderr(PreHookCase):
    """フックはどの経路でも stderr に何も出さず、exit 0 で終わる。"""

    def test_stderr_stays_empty_on_every_path(self):
        """判定の写し・plan-review.sh の失敗や雑音・payload の不備・jq なし・再帰の防止のどれでも stderr は空で exit 0。"""
        noisy = self.write_executable(
            self.root / "fake" / "noisy-plan-review.sh",
            "printf 'plan-review noise\\n' >&2\n"
            f'exec {shlex.quote(str(self.fake_plan_review))} "$@"\n',
        )
        approve = '{"verdict":"approve","reason":"x"}\n'
        scenarios: dict[str, tuple[str, int, Any, dict[str, str | None]]] = {
            "approve": (approve, 0, None, {}),
            "revise": ('{"verdict":"revise","reason":"x"}\n', 0, None, {}),
            "escalate": ('{"verdict":"escalate","reason":"x"}\n', 0, None, {}),
            "plan-review.sh が雑音を出す": (
                '{"verdict":"escalate","reason":"x"}\n',
                0,
                None,
                {"PLAN_REVIEW_SCRIPT": str(noisy)},
            ),
            "plan-review.sh が非 0 終了": (approve, 3, None, {}),
            "plan-review.sh が無い": (
                approve,
                0,
                None,
                {"PLAN_REVIEW_SCRIPT": str(self.root / "fake" / "missing.sh")},
            ),
            "JSON でない payload": (approve, 0, "{not json", {}),
            "トランスクリプトが無い": (
                approve,
                0,
                self.payload(transcript_path=str(self.root / "missing.jsonl")),
                {},
            ),
            "PLAN_REVIEW_ACTIVE": (approve, 0, None, {"PLAN_REVIEW_ACTIVE": "1"}),
        }
        for label, (stdout, exit_code, payload, overrides) in scenarios.items():
            with self.subTest(経路=label):
                self.plan_review_outputs(stdout, exit_code)
                before = len(self.plan_review_calls())

                run = self.run_pre(payload, env=self.hook_env(**overrides))

                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stderr, "")
                if overrides.get("PLAN_REVIEW_SCRIPT") == str(noisy):
                    # 前提の観測: 雑音を出す代役が実際に起動され、判定は写されている。
                    self.assertEqual(len(self.plan_review_calls()), before + 1)
                    self.assertNotEqual(run.stdout, "")
        with self.subTest(経路="jq なし"):
            run = self.run_pre(env=self.hook_env(PATH=self.path_without_jq()))
            self.assertEqual(run.returncode, 0)
            self.assertEqual(run.stderr, "")
        with self.subTest(経路="本物の plan-review.sh で審査役が失敗"):
            self.reviewer_says("codex", "approve")
            (self.config / "codex" / "exit-code").write_text("2", encoding="utf-8")
            run = self.run_pre(env=self.hook_env(PLAN_REVIEW_SCRIPT=None))
            self.assertEqual(run.returncode, 0)
            self.assertEqual(run.stderr, "")
            self.pre_decision(run, "ask")
            self.assertEqual(len(self.reviewer_calls("codex")), 1)


class TestThroughRealPlanReview(PreHookCase):
    """本物の plan-review.sh と codex のスタブを通る、本番と同じ組み立て。"""

    def env(self) -> dict[str, str]:
        return self.hook_env(PLAN_REVIEW_SCRIPT=None)

    def test_codex_approval_records_the_plan_and_is_logged(self):
        """codex が approve を返せば、フックは何も出力せずに承認の記録を書き、判定ログに source claude・reviewer codex の行が残る。"""
        self.reviewer_says("codex", "approve", "指示どおり")

        run = self.run_pre(env=self.env())

        self.assert_silent(run)
        self.assertEqual(run.stderr, "")
        self.assert_approval_records_plan()
        call = self.only_reviewer_call("codex")
        self.assertEqual(call.plan_review_active, "1")
        self.assertIn(REQUEST_FIRST, call.prompt)
        entries = self.decision_log()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].get("source"), "claude")
        self.assertEqual(entries[0].get("reviewer"), "codex")
        self.assertEqual(entries[0].get("session_id"), CLAUDE_SESSION_ID)
        self.assertEqual(entries[0].get("verdict"), "approve")
        self.assertEqual(entries[0].get("plan_sha256"), self.plan_sha())

    def test_codex_revise_denies_with_the_reviewer_reason(self):
        """codex が revise を返せば、フックは deny と codex の指摘を返す。"""
        self.reviewer_says("codex", "revise", "検証の手順が無い-codex理由マーカー")

        output = self.pre_decision(self.run_pre(env=self.env()), "deny")

        self.assertIn("検証の手順が無い-codex理由マーカー", output["permissionDecisionReason"])
        self.assert_no_approval()

    def test_codex_escalation_reason_reaches_the_approval_prompt(self):
        """codex が escalate を返せば、フックは ask と codex の理由と updatedInput を返す。"""
        self.reviewer_says("codex", "escalate", "判断に迷う-codex理由マーカー")

        output = self.pre_decision(self.run_pre(env=self.env()), "ask")

        self.assertIn("判断に迷う-codex理由マーカー", output["permissionDecisionReason"])
        self.assertEqual(output.get("updatedInput"), self.tool_input)
        self.assert_no_approval()

    def test_codex_failure_asks_the_human(self):
        """codex が PATH に無ければ、plan-review.sh の escalate を受けて、フックは承認の記録を書かず ask を返す。"""
        self.reviewer_says("codex", "approve")
        self.assert_silent(self.run_pre(env=self.env()))
        self.assert_approval_records_plan()
        (self.stub_bin / "codex").rename(Path(str(self.stub_bin / "codex") + ".discarded"))

        output = self.pre_decision(self.run_pre(env=self.env()), "ask")

        self.assertEqual(output.get("updatedInput"), self.tool_input)
        self.assert_no_approval()

    def test_plan_with_listed_deviation_asks_the_human(self):
        """codex が approve でも、逸脱節に記載のある計画では、フックは承認の記録を書かず ask を返す。"""
        self.reviewer_says("codex", "approve")
        self.assert_silent(self.run_pre(env=self.env()))
        self.assert_approval_records_plan()
        self.tool_input = {"plan": plan_text("- 代替案を採る-逸脱マーカー")}

        output = self.pre_decision(self.run_pre(env=self.env()), "ask")

        self.assertEqual(output.get("updatedInput"), self.tool_input)
        self.assert_no_approval()

    def test_codex_approval_asks_the_human_when_the_decision_log_cannot_be_written(self):
        """codex が approve を返しても、判定ログに書けなければ、フックは承認の記録を書かず ask を返す。"""
        # Arrange
        self.reviewer_says("codex", "approve")
        self.assert_silent(self.run_pre(env=self.env()))
        blocked = self.root / "state-log-is-dir"
        (blocked / "decisions.jsonl").mkdir(parents=True)
        env = self.hook_env(PLAN_REVIEW_SCRIPT=None, PLAN_REVIEW_STATE_DIR=str(blocked))

        # Act
        run = self.run_pre(env=env)

        # Assert
        self.pre_decision(run, "ask")
        self.assertFalse(os.path.lexists(self.approval_path(state_dir=blocked)))
        self.assertEqual(len(self.reviewer_calls("codex")), 2)

    def test_transcript_with_only_slash_command_lines_asks_the_human(self):
        """ユーザーの発言がスラッシュコマンドの行（<command-name>…）だけのトランスクリプトでは、codex を起動せず、フックは承認の記録を書かず ask を返す。"""
        # Arrange
        self.reviewer_says("codex", "approve")
        self.assert_silent(self.run_pre(env=self.env()))
        self.assert_approval_records_plan()
        self.transcript = self.write_jsonl(
            "transcript-command-only.jsonl",
            [
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": "<local-command-caveat>注意書き</local-command-caveat>",
                    },
                    "isMeta": True,
                },
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": "<command-name>/plan</command-name>"
                        "<command-message>plan</command-message><command-args></command-args>",
                    },
                },
            ],
        )

        # Act
        run = self.run_pre(env=self.env())

        # Assert
        self.pre_decision(run, "ask")
        self.assertEqual(run.stderr, "")
        self.assert_no_approval()
        self.assertEqual(len(self.reviewer_calls("codex")), 1)
        entries = self.decision_log()
        self.assertEqual(len(entries), 2, entries)
        self.assertEqual(entries[-1].get("verdict"), "escalate")
        self.assertEqual(entries[-1].get("session_id"), CLAUDE_SESSION_ID)


if __name__ == "__main__":
    unittest.main()
