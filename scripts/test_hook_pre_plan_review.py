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
元の指示の末尾には、同じセッションの審査で escalate になり、人が承認した計画の「指示からの逸脱」節を
見出し付きで足す。自動承認と人の承認は、判定ログ（<状態ディレクトリ>/decisions.jsonl）で見分ける。
あらゆる失敗では何も出力せず exit 0 で終わり、承認の記録も残さない。
単体のケースでは plan-review.sh を記録係の代役に差し替え、本番の組み立てを通るケースでは
本物の plan-review.sh と codex のスタブを使う。ハーネスは plan_review_testlib.py にある。
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import unittest
from pathlib import Path
from typing import Any

from plan_review_testlib import (
    ABSENT,
    ANSWER,
    APPROVED_DEVIATIONS_HEADING,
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
    answers_result,
    claude_transcript_lines,
    decision_entry,
    exit_plan_lines,
    human_forms,
    human_message,
    human_text,
    plan_text,
    rejected_plan_lines,
    same_text_ignoring_final_newline,
    text_block,
    tool_result_lines,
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
        """origin.kind が "human" でも、圧縮の要約・表示専用の行・本文が < で始まる行は元の指示に入らない。

        < で始まる行は、!コマンドの入出力・メモリ入力・未知のタグなど。
        """
        self.plan_review_says("escalate")
        cases = {
            "圧縮の要約": (
                human_forms("これまでの会話の要約です。要約マーカー-1", isCompactSummary=True),
                "要約マーカー-1",
            ),
            "トランスクリプト専用": (
                human_forms(
                    "画面にだけ出す行です。表示専用マーカー-2", isVisibleInTranscriptOnly=True
                ),
                "表示専用マーカー-2",
            ),
            "bash-input": (
                human_forms("<bash-input>ls bash入力マーカー-3</bash-input>"),
                "bash入力マーカー-3",
            ),
            "bash-stdout": (
                human_forms("<bash-stdout>出力 bash出力マーカー-4</bash-stdout>"),
                "bash出力マーカー-4",
            ),
            "bash-stderr": (
                human_forms("<bash-stderr>エラー bashエラーマーカー-5</bash-stderr>"),
                "bashエラーマーカー-5",
            ),
            "user-memory-input": (
                human_forms("<user-memory-input>覚えて メモリ入力マーカー-6</user-memory-input>"),
                "メモリ入力マーカー-6",
            ),
            "未知のタグ": (
                human_forms("<foo-bar>未知タグマーカー-7</foo-bar>"),
                "未知タグマーカー-7",
            ),
        }
        for label, (forms, marker) in cases.items():
            for form, line in forms.items():
                with self.subTest(行=label, content=form):
                    self.assert_request_without(f"{label}-{form}", line, marker)

    def test_request_keeps_lines_whose_body_starts_with_whitespace_before_angle_bracket(self):
        """本文の先頭が空白で、その後に < が続く行は、先頭が < ではないため元の指示に入る。"""
        self.plan_review_says("escalate")
        lines = {
            "空白と既知のタグ": " <command-name>空白始まりマーカー-8</command-name>",
            "タブと未知のタグ": "\t<foo-bar>タブ始まりマーカー-9</foo-bar>",
        }
        for label, content in lines.items():
            for form, line in human_forms(content).items():
                with self.subTest(行=label, content=form):
                    before = len(self.plan_review_calls())
                    self.transcript = self.write_jsonl(
                        f"transcript-{label}-{form}.jsonl", [*claude_transcript_lines(), line]
                    )

                    self.run_pre()

                    calls = self.plan_review_calls()
                    self.assertEqual(len(calls), before + 1)
                    self.assertIn(content, calls[-1].request or "")

    def test_request_excludes_lines_whose_flags_are_not_exactly_false(self):
        """origin.kind が "human" でも、除外のフラグが真偽値の false 以外の行は元の指示に入らない。

        除外のフラグは isMeta・isCompactSummary・isVisibleInTranscriptOnly。
        """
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
                forms = human_forms(f"指示に見える行 {marker}", **{flag: value})
                for form, line in forms.items():
                    with self.subTest(キー=flag, 値=value_label, content=form):
                        self.assert_request_without(f"{flag}-{value_index}-{form}", line, marker)

    def test_request_excludes_lines_whose_type_is_not_exactly_user(self):
        """type が "User" や ["user"] のように文字列 "user" ちょうどでない行は、元の指示に入らない。"""
        self.plan_review_says("escalate")
        cases = {
            "大文字始まり": ("User", "型違いマーカー-1"),
            "配列": (["user"], "型違いマーカー-2"),
        }
        for label, (type_value, marker) in cases.items():
            for form, line in human_forms(f"指示に見える行 {marker}", type=type_value).items():
                with self.subTest(type=label, content=form):
                    self.assert_request_without(f"{label}-{form}", line, marker)

    def test_request_keeps_lines_whose_flags_are_absent_or_false(self):
        """isMeta・isCompactSummary・isVisibleInTranscriptOnly がキーごと無い行と、3 つとも false の行は元の指示に入る。"""
        self.plan_review_says("escalate")
        absent = "フラグ無しマーカー-1"
        all_false = "フラグ false マーカー-2"
        self.transcript = self.write_jsonl(
            "transcript-flags-off.jsonl",
            [
                *claude_transcript_lines(),
                human_text(absent),
                human_text(
                    all_false,
                    isMeta=False,
                    isCompactSummary=False,
                    isVisibleInTranscriptOnly=False,
                ),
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
            "transcript-newline.jsonl", [*claude_transcript_lines(), human_text(content)]
        )

        self.run_pre()

        self.assertIn(content, self.only_plan_review_call().request or "")

    def test_broken_transcript_lines_are_skipped(self):
        """トランスクリプトに壊れた行があっても、残りの行から指示を抜き出して審査に進む。"""
        self.plan_review_says("approve")

        self.assert_silent(self.run_pre())

        self.assert_approval_records_plan()
        self.assertIn(REQUEST_LAST, self.only_plan_review_call().request or "")


class RequestCase(PreHookCase):
    """トランスクリプトの行から抜き出された元の指示を調べる土台。"""

    def setUp(self) -> None:
        super().setUp()
        self.plan_review_says("escalate")

    def request_from(self, *lines: dict[str, Any], env: dict[str, str] | None = None) -> str:
        """通常の発言と回答に ``lines`` を足したトランスクリプトで審査に回し、渡された元の指示を返す。

        ``lines`` の形に関わらず審査に進み、通常の発言と回答が入っていることも確かめる。
        """
        before = len(self.plan_review_calls())
        self.transcript = self.write_jsonl(
            "transcript-request.jsonl", [*claude_transcript_lines(), *lines]
        )

        run = self.run_pre(env=env)

        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.pre_decision(run, "ask")
        calls = self.plan_review_calls()
        self.assertEqual(len(calls), before + 1, "the transcript must reach plan-review.sh")
        request = calls[-1].request
        assert request is not None, "--request-file must point to a readable file"
        for expected in (REQUEST_FIRST, "回答マーカー-B", REQUEST_LAST):
            self.assertIn(expected, request)
        return request

    def assert_in_order(self, request: str, *texts: str) -> None:
        """``texts`` がすべて、この順で入っている。"""
        positions = [request.find(text) for text in texts]
        self.assertNotIn(-1, positions, (texts, request))
        self.assertEqual(positions, sorted(positions), (texts, request))


class TestStructuredAnswers(RequestCase):
    """AskUserQuestion の回答が toolUseResult に入っている行。"""

    def test_answers_are_used_when_the_body_is_blank(self):
        """回答の本文が空か空白だけのとき、toolUseResult.answers の質問と回答が組で元の指示に入る。"""
        result = answers_result({"保存先はどこ？": "一時領域"}, {})
        bodies = {
            "空文字列": "",
            "空白と改行だけ": " \t\r\n ",
            "空の配列": [],
            "空白だけの text ブロック": [text_block(" \n")],
            "本文のキーが無い": ABSENT,
        }
        for label, body in bodies.items():
            with self.subTest(本文=label):
                request = self.request_from(*tool_result_lines(result, body=body))
                self.assert_in_order(request, "保存先はどこ？", "一時領域")

    def test_each_question_is_paired_with_its_own_answer(self):
        """1 回に複数の質問へ答えたとき、どの質問の直後にもその質問の回答が続く。"""
        request = self.request_from(
            *tool_result_lines(answers_result({"質問-い": "回答-い", "質問-ろ": "回答-ろ"}))
        )

        texts = ("質問-い", "回答-い", "質問-ろ", "回答-ろ")
        found = sorted((text for text in texts if text in request), key=request.find)
        # 質問どうしの順は決めない。
        self.assertIn(found, (list(texts), [*texts[2:], *texts[:2]]), request)

    def test_unselected_options_are_left_out(self):
        """選ばれなかった選択肢の名前と説明は元の指示に入らない。"""
        result = answers_result({"どの案？": "採用した案"})
        result["questions"] = [
            {
                "question": "どの案？",
                "options": [
                    {"label": "採用した案", "description": "採用案の説明"},
                    {"label": "見送った案", "description": "見送り案の説明"},
                ],
            }
        ]
        request = self.request_from(*tool_result_lines(result))

        with self.subTest(確認="選んだ回答は入る"):
            self.assert_in_order(request, "どの案？", "採用した案")
        with self.subTest(確認="選ばれなかった選択肢は入らない"):
            self.assertNotIn("見送った案", request)
            self.assertNotIn("見送り案の説明", request)

    def test_answers_are_not_repeated_when_the_body_has_text(self):
        """回答の本文があるとき、本文が 1 回だけ入り、toolUseResult の内容は重ねて入らない。"""
        text = 'User has answered your questions: "色は？"="青マーカー"'
        # 本文に無い回答も toolUseResult に置き、本文だけが使われたことを見分ける。
        result = answers_result({"色は？": "青マーカー", "形は？": "丸マーカー"})
        for label, body in {"文字列": text, "text ブロックの配列": [text_block(text)]}.items():
            with self.subTest(本文=label):
                request = self.request_from(*tool_result_lines(result, body=body))
                self.assertEqual(request.count(text), 1, request)
                self.assertEqual(request.count("青マーカー"), 1, request)
                self.assertNotIn("丸マーカー", request)

    def test_every_selection_of_a_multi_select_answer_is_included(self):
        """複数選択の回答（配列）は、選んだものがすべて質問の後に入る。"""
        request = self.request_from(
            *tool_result_lines(
                answers_result({"対象はどれ？": ["対象マーカー-い", "対象マーカー-ろ"]})
            )
        )

        self.assert_in_order(request, "対象はどれ？", "対象マーカー-い")
        self.assert_in_order(request, "対象はどれ？", "対象マーカー-ろ")

    def test_notes_are_included_without_previews(self):
        """回答に添えた補足（annotations の notes）は元の指示に入り、preview は入らない。"""
        request = self.request_from(
            *tool_result_lines(
                answers_result(
                    {"配置は？": "右側"},
                    {"配置は？": {"notes": "補足マーカー", "preview": "プレビューマーカー"}},
                )
            )
        )

        with self.subTest(確認="回答と補足は入る"):
            self.assert_in_order(request, "配置は？", "右側")
            self.assertIn("補足マーカー", request)
        with self.subTest(確認="preview は入らない"):
            self.assertNotIn("プレビューマーカー", request)

    def test_results_of_other_tools_are_left_out(self):
        """AskUserQuestion 以外のツールの結果は、toolUseResult に answers があっても元の指示に入らない。"""
        result = answers_result({"他の質問マーカー": "他の回答マーカー"})
        with self.subTest(確認="同じ結果でも AskUserQuestion なら入る"):
            request = self.request_from(*tool_result_lines(result))
            self.assert_in_order(request, "他の質問マーカー", "他の回答マーカー")

        other_tool = tool_result_lines(result, tool_name="Bash", tool_use_id="repl_other")
        cases = {
            "本文が空": other_tool,
            "本文がある": tool_result_lines(
                result, body="他の本文マーカー", tool_name="Bash", tool_use_id="repl_other"
            ),
            "対応するツールの呼び出しが無い": other_tool[1:],
        }
        for label, lines in cases.items():
            with self.subTest(結果=label):
                request = self.request_from(*lines)
                for marker in ("他の質問マーカー", "他の回答マーカー", "他の本文マーカー"):
                    self.assertNotIn(marker, request)

    def test_unusable_results_do_not_affect_other_instructions(self):
        """toolUseResult や answers が想定外の形でも審査に進み、ほかの発言と回答は元の指示に入る。"""
        results: dict[str, Any] = {
            "toolUseResult が文字列": "Error: interrupted",
            "toolUseResult が null": None,
            "toolUseResult が無い": ABSENT,
            "toolUseResult が配列": [{"answers": {"質問": "回答"}}],
            "answers が無い": answers_result(ABSENT),
            "answers が null": answers_result(None),
            "answers が文字列": answers_result("回答"),
            "answers が配列": answers_result(["回答"]),
            "answers が空": answers_result({}),
            "回答が数値": answers_result({"質問": 3}),
            "回答が null": answers_result({"質問": None}),
            "回答がオブジェクト": answers_result({"質問": {"label": "回答"}}),
            "回答が文字列以外を含む配列": answers_result({"質問": [3, None]}),
        }
        for label, result in results.items():
            with self.subTest(形=label):
                request = self.request_from(
                    *tool_result_lines(result), human_text("後続の発言マーカー")
                )
                self.assertIn("後続の発言マーカー", request)

    def test_usable_answers_survive_next_to_unusable_values(self):
        """想定外の形の値と並んでいても、読み取れる回答は元の指示に入る。"""
        results = {
            "別の質問の回答が数値": answers_result({"数の質問": 3, "読める質問": "読める回答"}),
            "選択の一部が数値": answers_result({"読める質問": [3, "読める回答"]}),
            "annotations が文字列": answers_result({"読める質問": "読める回答"}, "補足"),
            "annotations の値が文字列": answers_result(
                {"読める質問": "読める回答"}, {"読める質問": "補足"}
            ),
            "notes が数値": answers_result(
                {"読める質問": "読める回答"}, {"読める質問": {"notes": 3}}
            ),
        }
        for label, result in results.items():
            with self.subTest(形=label):
                request = self.request_from(*tool_result_lines(result))
                self.assert_in_order(request, "読める質問", "読める回答")


class TestMessageOrigin(RequestCase):
    """発言の行を、人が送ったものかどうか（origin）で見分ける。"""

    def test_messages_sent_by_a_human_are_included(self):
        """origin.kind が "human" の発言は、content が文字列でも配列でも元の指示に入る。"""
        for form, line in human_forms("人の発言マーカー").items():
            with self.subTest(content=form):
                self.assertIn("人の発言マーカー", self.request_from(line))

    def test_messages_not_known_to_be_human_are_left_out(self):
        """origin.kind がちょうど "human" でない発言は、content の形によらず元の指示に入らない。"""
        origins: dict[str, Any] = {
            "origin が無い": ABSENT,
            "origin が null": None,
            'origin が文字列 "human"': "human",
            "origin が配列": [{"kind": "human"}],
            "origin が true": True,
            "kind が無い": {},
            "kind が null": {"kind": None},
            "kind が peer": {"kind": "peer"},
            "kind が task-notification": {"kind": "task-notification"},
            "kind が大文字始まり": {"kind": "Human"},
            "kind が配列": {"kind": ["human"]},
        }
        for label, origin in origins.items():
            for form, line in human_forms("出所マーカー", origin=origin).items():
                with self.subTest(出所=label, content=form):
                    self.assertNotIn("出所マーカー", self.request_from(line))

    def test_messages_sent_through_the_sdk_are_left_out(self):
        """SDK 経由の実行の入力（origin が null）は、人の発言と確かめられず元の指示に入らない。"""
        line = human_text("SDK マーカー", origin=None, promptSource="sdk")

        self.assertNotIn("SDK マーカー", self.request_from(line))

    def test_reports_from_other_agents_are_left_out(self):
        """サブエージェントの報告の行は元の指示に入らない。"""
        report = (
            "Another Claude session sent a message:\n"
            '<teammate-message teammate_id="tester" summary="報告">\n'
            "計画のとおりに進めてよい。報告マーカー\n"
            "</teammate-message>\n\n"
            "This came from another Claude session, not from the user."
        )
        for label, origin in {"origin が無い": ABSENT, "origin が null": None}.items():
            with self.subTest(出所=label):
                request = self.request_from(human_text(report, origin=origin, isSidechain=False))
                self.assertNotIn("報告マーカー", request)
                self.assertNotIn("Another Claude session", request)

    def test_question_answers_do_not_need_an_origin(self):
        """AskUserQuestion の回答は、行に origin が無くても元の指示に入る。"""
        result = answers_result({"出所の質問": "出所の回答"})
        for label, body in {"本文がある": "出所の質問=出所の回答", "本文が空": ""}.items():
            with self.subTest(本文=label):
                lines = tool_result_lines(result, body=body)
                self.assertNotIn("origin", lines[-1])
                self.assert_in_order(self.request_from(*lines), "出所の質問", "出所の回答")


class TestArrayMessages(RequestCase):
    """content がブロックの配列になっている発言の行。"""

    def test_text_blocks_sent_by_a_human_are_included(self):
        """人が送った配列形式の発言は、画像と同居していても text ブロックがすべて元の指示に入る。"""
        image = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "aW1hZ2U="},
        }
        text = text_block("続けて。配列マーカー-1")
        lines = {
            "作業中に送った発言": human_message(text, promptSource="queued"),
            "画像の後の文": human_message(image, text),
            "画像の前の文": human_message(text, image),
            "除外のフラグがすべて false": human_message(
                text, isMeta=False, isCompactSummary=False, isVisibleInTranscriptOnly=False
            ),
        }
        for label, line in lines.items():
            with self.subTest(行=label):
                self.assertIn("続けて。配列マーカー-1", self.request_from(line))
        with self.subTest(行="複数の文"):
            request = self.request_from(human_message(text, image, text_block("配列マーカー-2")))
            self.assert_in_order(request, "続けて。配列マーカー-1", "配列マーカー-2")

    def test_only_blocks_starting_with_an_angle_bracket_are_left_out(self):
        """text ブロックが複数ある発言では、< で始まるブロックだけが元の指示に入らない。"""
        request = self.request_from(
            human_message(
                text_block("普通の文マーカー"),
                text_block("<system-reminder>タグ付きマーカー</system-reminder>"),
            )
        )

        self.assertIn("普通の文マーカー", request)
        self.assertNotIn("タグ付きマーカー", request)

    def test_messages_and_answers_keep_the_transcript_order(self):
        """文字列の発言・配列形式の発言・回答は、トランスクリプトに現れた順で元の指示に入る。"""
        request = self.request_from(
            human_message(text_block("順序マーカー-1")),
            human_text("順序マーカー-2"),
            *tool_result_lines(answers_result({"順序の質問-3": "順序の回答-3"})),
            human_text("順序マーカー-4"),
            *tool_result_lines({}, body="順序の本文-5", tool_use_id="toolu_order"),
            human_message(text_block("順序マーカー-6")),
        )

        self.assert_in_order(
            request,
            REQUEST_LAST,
            "順序マーカー-1",
            "順序マーカー-2",
            "順序の質問-3",
            "順序の回答-3",
            "順序マーカー-4",
            "順序の本文-5",
            "順序マーカー-6",
        )


class ApprovedDeviationCase(RequestCase):
    """逸脱節に目印を持つ計画と、その承認・判定ログを組み立てる土台。"""

    MARKER = "逸脱マーカー-甲"
    PLAN = plan_text(f"- {MARKER}")

    def assert_added(self, request: str, *markers: str) -> None:
        """発言と回答の後ろに見出しが 1 つ以上あり、その後ろに ``markers`` がこの順で入っている。"""
        self.assert_in_order(request, REQUEST_LAST, APPROVED_DEVIATIONS_HEADING, *markers)

    def assert_not_added(self, request: str, marker: str = MARKER) -> None:
        """見出しも ``marker`` も入っていない。"""
        self.assertNotIn(marker, request)
        self.assertNotIn(APPROVED_DEVIATIONS_HEADING, request)


class TestApprovedDeviations(ApprovedDeviationCase):
    """人が承認した計画の「指示からの逸脱」節を、元の指示に足す。"""

    def test_deviation_of_a_plan_approved_by_the_human_is_added(self):
        """審査で escalate になり、人が承認した計画の逸脱節は、見出し付きで元の指示に入る。"""
        self.write_decisions(decision_entry(self.PLAN))
        for input_label, input_has_plan in (("plan あり", True), ("空のオブジェクト", False)):
            for error_label, is_error in (("無い", ABSENT), ("false", False)):
                with self.subTest(tool_useのinput=input_label, is_error=error_label):
                    request = self.request_from(
                        *exit_plan_lines(
                            self.PLAN, input_has_plan=input_has_plan, is_error=is_error
                        )
                    )

                    self.assert_added(request, self.MARKER)

    def test_approved_deviations_come_after_later_messages(self):
        """計画の承認より後に発言や回答があっても、逸脱節は元の指示の最後に入る。"""
        self.write_decisions(decision_entry(self.PLAN))

        request = self.request_from(
            *exit_plan_lines(self.PLAN),
            human_text("承認後の発言マーカー"),
            *tool_result_lines(answers_result({"承認後の質問": "承認後の回答"})),
        )

        self.assert_in_order(
            request,
            "承認後の発言マーカー",
            "承認後の回答",
            APPROVED_DEVIATIONS_HEADING,
            self.MARKER,
        )

    def test_every_approved_plan_is_added_in_the_transcript_order(self):
        """人が承認した計画が複数あれば、判定ログの順によらず、トランスクリプトの順にすべて入る。"""
        first, automatic, second, third = (
            plan_text(f"- 複数マーカー-{name}") for name in ("一", "自動", "二", "三")
        )
        self.write_decisions(
            decision_entry(third),
            decision_entry(automatic, "approve"),
            decision_entry(first),
            decision_entry(second),
        )

        request = self.request_from(
            *exit_plan_lines(first, tool_use_id="toolu_1"),
            *exit_plan_lines(automatic, tool_use_id="toolu_2"),
            *exit_plan_lines(second, tool_use_id="toolu_3"),
            *exit_plan_lines(third, tool_use_id="toolu_4"),
        )

        self.assert_added(request, "複数マーカー-一", "複数マーカー-二", "複数マーカー-三")
        self.assertNotIn("複数マーカー-自動", request)

    def test_each_approved_plan_has_its_own_heading(self):
        """人が承認した計画が複数あれば、見出しは計画ごとに 1 つ付き、その計画の逸脱節が続く。"""
        plans = [plan_text(f"- 見出しごとのマーカー-{name}") for name in ("一", "二")]
        self.write_decisions(*(decision_entry(plan) for plan in plans))

        request = self.request_from(
            *exit_plan_lines(plans[0], tool_use_id="toolu_1"),
            *exit_plan_lines(plans[1], tool_use_id="toolu_2"),
        )

        sections = request.split(f"## {APPROVED_DEVIATIONS_HEADING}\n")[1:]
        self.assertEqual(
            [section.strip() for section in sections],
            ["- 見出しごとのマーカー-一", "- 見出しごとのマーカー-二"],
        )

    def test_fifty_large_plans_in_a_session_are_all_added(self):
        """1 セッションで人が承認した計画が 50 件あっても、逸脱節がすべてトランスクリプトの順に入る。"""
        # 1 件 10KB を超える本文にし、計画の合計がコマンドの引数 1 つの上限（128KiB）に収まらないようにする。
        filler = "\n".join(f"- 変更する箇所 {number}" for number in range(400))
        plans = [plan_text(f"- 大量マーカー-{n:02d}", extra=filler) for n in range(50)]
        self.assertGreater(len(plans[0].encode("utf-8")), 10_000)
        self.write_decisions(*(decision_entry(plan) for plan in plans))
        lines = [
            line
            for number, plan in enumerate(plans)
            for line in exit_plan_lines(plan, tool_use_id=f"toolu_{number}")
        ]

        request = self.request_from(*lines)

        self.assert_added(request, *(f"大量マーカー-{n:02d}" for n in range(50)))
        self.assertNotIn("変更する箇所", request)

    def test_plan_is_matched_by_its_exact_bytes(self):
        """計画は、末尾の改行や特殊な文字も含めた UTF-8 のバイト列そのままの sha256 で判定ログと照合する。"""
        body = self.PLAN.rstrip("\n")
        special = plan_text(f'- {self.MARKER} "引用" \\n $(date) ' + chr(0x2028) + chr(0x1F600))
        plans = {
            "末尾の改行なし": body,
            "末尾の改行が 1 つ": body + "\n",
            "末尾の改行が 3 つ": body + "\n\n\n",
            "CRLF": self.PLAN.replace("\n", "\r\n"),
            "引用符・バックスラッシュ・絵文字": special,
        }
        for label, plan in plans.items():
            with self.subTest(計画=label):
                self.write_decisions(decision_entry(plan))

                self.assert_added(self.request_from(*exit_plan_lines(plan)), self.MARKER)
        with self.subTest(計画="判定ログの計画と末尾の改行の数が違う"):
            self.write_decisions(decision_entry(body))

            self.assert_not_added(self.request_from(*exit_plan_lines(body + "\n")))


class TestApprovedDeviationSection(ApprovedDeviationCase):
    """承認済みの計画から取り出す範囲。"""

    SECTION = (
        "- 節の一行目マーカー\n"
        "  - 入れ子の行マーカー\n"
        "\n"
        "### 補足の見出しマーカー\n"
        "\n"
        "#12 で始まる行マーカー\n"
        "節の最終行マーカー"
    )

    def test_only_the_deviation_section_is_added(self):
        """逸脱節は次の # か ## の見出しの前まで、### の見出しも含めて入り、計画のほかの部分は入らない。"""
        for heading in ("# 付録", "## 検証"):
            for label, newline in (("LF", "\n"), ("CRLF", "\r\n")):
                with self.subTest(次の見出し=heading, 改行=label):
                    plan = plan_text(
                        self.SECTION, title="題名マーカー", extra="節より前の本文マーカー"
                    )
                    plan = f"{plan}\n{heading}\n\n節より後の本文マーカー\n".replace("\n", newline)
                    self.write_decisions(decision_entry(plan))

                    request = self.request_from(*exit_plan_lines(plan))

                    self.assert_added(request, *filter(None, self.SECTION.split("\n")))
                    for outside in (
                        "題名マーカー",
                        "節より前の本文マーカー",
                        "節より後の本文マーカー",
                        heading,
                    ):
                        self.assertNotIn(outside, request)

    def test_none_with_other_text_is_added(self):
        """逸脱節に「なし」とほかの記載があれば、記載ありとして入る。"""
        plan = plan_text(f"なし\n\n{self.MARKER}")
        self.write_decisions(decision_entry(plan))

        self.assert_added(self.request_from(*exit_plan_lines(plan)), self.MARKER)

    def test_plans_without_a_listed_deviation_are_not_added(self):
        """逸脱節が「なし」だけ・空・無い計画は、人が承認していても見出しごと入らない。"""
        outside = "節の外マーカー"
        head = plan_text(None, extra=outside)
        plans = {
            "なし": plan_text("なし", extra=outside),
            "なし（CRLF）": plan_text("なし", extra=outside).replace("\n", "\r\n"),
            "なしの前後に空白": plan_text("\n \tなし\t \n", extra=outside),
            "なしの後に別の節": plan_text("なし") + f"\n## 検証\n\n{outside}\n",
            "空": head + "\n## 指示からの逸脱\n",
            "空白だけ": head + "\n## 指示からの逸脱\n\n  \n\t\r\n",
            "すぐ次の節": head + f"\n## 指示からの逸脱\n\n## 検証\n\n{outside}\n",
            "節が無い": head,
        }
        for label, plan in plans.items():
            with self.subTest(逸脱節=label):
                self.write_decisions(decision_entry(plan))

                self.assert_not_added(self.request_from(*exit_plan_lines(plan)), outside)
        with self.subTest(逸脱節="なしの計画と記載のある計画"):
            none = plans["なし"]
            self.write_decisions(decision_entry(none), decision_entry(self.PLAN))

            request = self.request_from(
                *exit_plan_lines(none, tool_use_id="toolu_1"),
                *exit_plan_lines(self.PLAN, tool_use_id="toolu_2"),
            )

            self.assert_added(request, self.MARKER)
            self.assertNotIn(outside, request)

    def test_plans_with_several_deviation_sections_are_not_added(self):
        """「指示からの逸脱」節が 2 つ以上ある計画は、人が承認していても、どの節も入らない。"""
        plan = f"{self.PLAN}\n{{heading}}\n\n- 後ろの節のマーカー\n"
        with self.subTest(後ろの見出し="別の節（逸脱節は 1 つ）"):
            single = plan.format(heading="## 検証")
            self.write_decisions(decision_entry(single))

            self.assert_added(self.request_from(*exit_plan_lines(single)), self.MARKER)
        for heading in ("## 指示からの逸脱", "### 指示からの逸脱"):
            with self.subTest(後ろの見出し=heading):
                several = plan.format(heading=heading)
                self.write_decisions(decision_entry(several))

                request = self.request_from(*exit_plan_lines(several))

                self.assert_not_added(request)
                self.assertNotIn("後ろの節のマーカー", request)

    def test_plans_with_another_form_of_heading_are_not_added(self):
        """逸脱節の見出しが「## 指示からの逸脱」と違う形の計画は、人が承認していても入らない。"""
        expected = "## 指示からの逸脱"
        with self.subTest(見出し=expected):
            self.write_decisions(decision_entry(self.PLAN))

            self.assert_added(self.request_from(*exit_plan_lines(self.PLAN)), self.MARKER)
        for heading in (
            "# 指示からの逸脱",
            "### 指示からの逸脱",
            "##指示からの逸脱",
            "## 指示からの逸脱（1 件）",
        ):
            with self.subTest(見出し=heading):
                plan = self.PLAN.replace(expected, heading)
                self.assertIn(f"\n{heading}\n", plan)
                self.write_decisions(decision_entry(plan))

                self.assert_not_added(self.request_from(*exit_plan_lines(plan)))


class TestUnapprovedDeviations(ApprovedDeviationCase):
    """人が承認したと確かめられない計画の逸脱節は、元の指示に入らない。"""

    def assert_only_other_plan_added(self, *lines: dict[str, Any]) -> None:
        """``lines`` の計画は入らず、同じトランスクリプトにある承認済みの別の計画だけが入る。

        判定ログには ``PLAN`` が escalate として記録されている。別の計画が入ることは、何も足さない
        実装で素通りしないための前提の観測。
        """
        other = plan_text("- 対照マーカー")
        self.write_decisions(decision_entry(self.PLAN), decision_entry(other))

        request = self.request_from(*lines, *exit_plan_lines(other, tool_use_id="toolu_other"))

        with self.subTest(観測="確かめられない計画は入らない"):
            self.assertNotIn(self.MARKER, request)
        with self.subTest(観測="承認済みの別の計画は入る"):
            self.assert_added(request, "対照マーカー")

    def test_rejected_plans_are_not_added(self):
        """人が却下した計画（is_error が true）の逸脱節は、結果に計画の本文があっても入らない。"""
        cases = {
            "結果が文字列": rejected_plan_lines(self.PLAN),
            "結果に計画の本文がある": exit_plan_lines(self.PLAN, is_error=True),
        }
        for label, lines in cases.items():
            with self.subTest(却下=label):
                self.assert_only_other_plan_added(*lines)

    def test_plans_whose_error_flag_is_null_are_not_added(self):
        """結果の is_error が null の計画は、承認されたとみなさず、逸脱節は入らない。"""
        lines = exit_plan_lines(self.PLAN, is_error=None)
        [block] = lines[1]["message"]["content"]
        self.assertIsNone(block["is_error"])

        self.assert_only_other_plan_added(*lines)

    def test_plans_without_a_usable_result_are_not_added(self):
        """toolUseResult から計画の本文を読めなければ、呼び出しの input に本文があっても入らない。"""
        results: dict[str, Any] = {
            "toolUseResult が無い": ABSENT,
            "toolUseResult が文字列": self.PLAN,
            "plan が無い": {"filePath": "/plans/plan.md"},
            "plan が空文字列": {"plan": ""},
            "plan が null": {"plan": None},
            "plan が数値": {"plan": 1},
            "plan が配列": {"plan": [self.PLAN]},
            "plan がオブジェクト": {"plan": {"text": self.PLAN}},
        }
        for label, result in results.items():
            with self.subTest(結果=label):
                self.assert_only_other_plan_added(
                    *exit_plan_lines(self.PLAN, tool_use_result=result)
                )

    def test_plans_without_a_matching_result_are_not_added(self):
        """対応する ExitPlanMode の呼び出しと結果がそろわない計画は入らない。"""
        call, result = exit_plan_lines(self.PLAN)
        cases = {
            "結果がまだ無い": [call],
            "呼び出しが無い": [result],
            "別のツールの結果": exit_plan_lines(self.PLAN, tool_name="Agent"),
        }
        for label, lines in cases.items():
            with self.subTest(行=label):
                self.assert_only_other_plan_added(*lines)

    def test_plan_approved_after_a_rejection_is_added(self):
        """却下された計画と同じ本文の計画を人が後で承認すれば、その逸脱節は入る。"""
        self.write_decisions(decision_entry(self.PLAN), decision_entry(self.PLAN))

        request = self.request_from(
            *rejected_plan_lines(self.PLAN, tool_use_id="toolu_1"),
            *exit_plan_lines(self.PLAN, tool_use_id="toolu_2"),
        )

        self.assert_added(request, self.MARKER)

    def test_decision_log_decides_whether_the_human_approved(self):
        """同じセッションの判定ログに、その計画の escalate があり approve が無いときだけ入る。"""
        escalate = decision_entry(self.PLAN)
        revise = decision_entry(self.PLAN, "revise")
        approve = decision_entry(self.PLAN, "approve")
        other_session_escalate = decision_entry(self.PLAN, session_id=OTHER_SESSION_ID)
        other_session_approve = decision_entry(self.PLAN, "approve", OTHER_SESSION_ID)
        other_plan = decision_entry(plan_text("- 別の計画"))
        cases: dict[str, tuple[list[Any], bool]] = {
            "escalate が 1 件": ([escalate], True),
            "escalate が 2 件": ([escalate, escalate], True),
            "revise の後に escalate": ([revise, escalate], True),
            "別のセッションに approve": ([escalate, other_session_approve], True),
            "approve だけ": ([approve], False),
            "revise だけ": ([revise], False),
            "escalate の後に approve": ([escalate, approve], False),
            "approve の後に escalate": ([approve, escalate], False),
            "別のセッションの escalate だけ": ([other_session_escalate], False),
            "同じセッションは revise だけ": ([revise, other_session_escalate], False),
            "別の計画の escalate だけ": ([other_plan], False),
            "記録が 0 件": ([], False),
        }
        for label, (entries, added) in cases.items():
            with self.subTest(判定ログ=label):
                self.write_decisions(*entries)

                request = self.request_from(*exit_plan_lines(self.PLAN))

                if added:
                    self.assert_added(request, self.MARKER)
                else:
                    self.assert_not_added(request)


class TestDecisionLogReading(ApprovedDeviationCase):
    """判定ログの場所と、使えない判定ログの扱い。"""

    def test_review_continues_without_a_readable_decision_log(self):
        """判定ログが無い・読めないときも審査は続き、計画の逸脱節は入らない。"""
        lines = exit_plan_lines(self.PLAN)
        with self.subTest(判定ログ="状態ディレクトリごと無い"):
            self.assertFalse(self.state_dir.exists())
            self.assert_not_added(self.request_from(*lines))
        log = self.write_decisions(decision_entry(self.PLAN))
        with self.subTest(判定ログ="読める"):
            self.assert_added(self.request_from(*lines), self.MARKER)
        with self.subTest(判定ログ="読み取りの権限が無い"):
            if os.geteuid() == 0:
                self.skipTest("running as root; permission bits do not make a file unreadable")
            log.chmod(0)
            self.assert_not_added(self.request_from(*lines))
        log.rename(log.with_name("decisions.jsonl.discarded"))
        with self.subTest(判定ログ="ファイルだけ無い"):
            self.assert_not_added(self.request_from(*lines))
        log.mkdir()
        with self.subTest(判定ログ="ディレクトリ"):
            self.assert_not_added(self.request_from(*lines))

    def test_unusable_log_lines_do_not_hide_usable_ones(self):
        """判定ログに壊れた行・オブジェクト以外の行・値が欠けた行があっても審査は続き、正しい行で確かめられる計画だけが入る。"""
        unverified = plan_text("- 未確認マーカー")
        usable = decision_entry(self.PLAN)
        truncated = json.dumps(decision_entry(unverified))[:-2]
        lines = {
            "壊れた行": "{broken",
            "途中で切れた行": truncated,
            "空行": "",
            "null": "null",
            "数値": "1",
            "文字列": '"escalate"',
            "真偽値": "true",
            "配列": json.dumps([decision_entry(unverified)]),
            "空のオブジェクト": "{}",
            "plan_sha256 が null": json.dumps({**usable, "plan_sha256": None}),
            "plan_sha256 が配列": json.dumps({**usable, "plan_sha256": [usable["plan_sha256"]]}),
            "session_id が数値": json.dumps({**usable, "session_id": 1}),
        }
        transcript = [
            *exit_plan_lines(unverified, tool_use_id="toolu_1"),
            *exit_plan_lines(self.PLAN, tool_use_id="toolu_2"),
        ]
        for label, line in lines.items():
            for order, entries in (("前", [line, usable]), ("後", [usable, line])):
                with self.subTest(行=label, 正しい行より=order):
                    self.write_decisions(*entries)

                    request = self.request_from(*transcript)

                    self.assert_added(request, self.MARKER)
                    self.assertNotIn("未確認マーカー", request)
        with self.subTest(行="使えない行だけ"):
            self.write_decisions(*lines.values())

            self.assert_not_added(self.request_from(*transcript))

    def test_decision_log_follows_the_state_directory_rule(self):
        """判定ログは PLAN_REVIEW_STATE_DIR、$XDG_STATE_HOME/plan-review、$HOME/.local/state/plan-review の順に決まる 1 か所から読む。"""
        xdg = self.xdg_state / "plan-review"
        home = self.home / ".local" / "state" / "plan-review"
        no_state_dir: dict[str, str | None] = {"PLAN_REVIEW_STATE_DIR": None}
        home_only: dict[str, str | None] = {**no_state_dir, "XDG_STATE_HOME": None}
        # 上から順に判定ログを増やす。優先される場所に記録が無ければ、ほかの場所の記録は使わない。
        steps: tuple[tuple[str, Path, dict[str, str | None], bool], ...] = (
            ("HOME の記録を HOME の規則で読む", home, home_only, True),
            ("HOME の記録を XDG_STATE_HOME の規則で読む", home, no_state_dir, False),
            ("XDG_STATE_HOME の記録を XDG_STATE_HOME の規則で読む", xdg, no_state_dir, True),
            ("ほかの場所の記録を PLAN_REVIEW_STATE_DIR の規則で読む", xdg, {}, False),
            ("PLAN_REVIEW_STATE_DIR の記録を読む", self.state_dir, {}, True),
        )
        for label, state_dir, overrides, added in steps:
            with self.subTest(場所=label):
                self.write_decisions(decision_entry(self.PLAN), state_dir=state_dir)

                request = self.request_from(
                    *exit_plan_lines(self.PLAN), env=self.hook_env(**overrides)
                )

                if added:
                    self.assert_added(request, self.MARKER)
                else:
                    self.assert_not_added(request)

    def test_relative_state_directory_is_not_read(self):
        """状態ディレクトリの指定が相対パスなら、作業ディレクトリの下に判定ログがあっても使わず、審査は続く。"""
        self.write_decisions(decision_entry(self.PLAN), state_dir=self.workdir / "relative-state")
        env = self.hook_env(PLAN_REVIEW_STATE_DIR="relative-state")

        self.assert_not_added(self.request_from(*exit_plan_lines(self.PLAN), env=env))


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

    def test_approved_plan_with_listed_deviation_is_recorded_and_logged(self):
        """逸脱節に記載のある計画も、codex が approve を返せば、フックは何も出力せずに承認の記録を書き、判定ログに残る。"""
        plan = plan_text("- 補助関数を足す")
        self.tool_input = {"plan": plan}
        self.reviewer_says("codex", "approve", "認めた逸脱: 補助関数")

        run = self.run_pre(env=self.env())

        self.assert_silent(run)
        self.assertEqual(run.stderr, "")
        self.assert_approval_records_plan(plan)
        entries = self.decision_log()
        self.assertEqual(
            [(e.get("session_id"), e.get("verdict"), e.get("plan_sha256")) for e in entries],
            [(CLAUDE_SESSION_ID, "approve", self.plan_sha(plan))],
        )
        self.assertIn("認めた逸脱: 補助関数", entries[0]["reason"])

    def prompt_after_approval_of(self, plan: str, verdict: str) -> str:
        """codex が ``plan`` に ``verdict`` を返し、計画が承認された後の、次の計画の審査のプロンプト。"""
        self.reviewer_says("codex", verdict)
        self.tool_input = {"plan": plan}
        self.run_pre(env=self.env())
        self.assertEqual(len(self.reviewer_calls("codex")), 1)
        self.transcript = self.write_jsonl(
            "transcript-approved.jsonl", [*claude_transcript_lines(), *exit_plan_lines(plan)]
        )
        self.tool_input = {"plan": CLAUDE_PLAN}

        run = self.run_pre(env=self.env())

        self.assertEqual((run.returncode, run.stderr), (0, ""))
        calls = self.reviewer_calls("codex")
        self.assertEqual(len(calls), 2)
        self.assertIn(REQUEST_LAST, calls[-1].prompt)
        return calls[-1].prompt

    def test_deviation_approved_by_the_human_reaches_the_next_review(self):
        """codex が escalate にして人が承認した計画の逸脱節は、次の計画を審査する codex に見出し付きで渡る。"""
        prompt = self.prompt_after_approval_of(plan_text("- 承認済みマーカー-1"), "escalate")

        self.assertIn(APPROVED_DEVIATIONS_HEADING, prompt)
        self.assertIn("- 承認済みマーカー-1", prompt)

    def test_deviation_approved_automatically_does_not_reach_the_next_review(self):
        """codex が approve にして自動承認された計画の逸脱節は、次の計画を審査する codex に渡らない。"""
        prompt = self.prompt_after_approval_of(plan_text("- 自動承認マーカー-1"), "approve")

        self.assertNotIn("自動承認マーカー-1", prompt)
        self.assertNotIn(APPROVED_DEVIATIONS_HEADING, prompt)

    def test_approved_deviation_alone_asks_the_human_without_a_review(self):
        """発言も回答も無ければ、人が承認した逸脱があっても、codex を起動せず、承認の記録を書かず ask を返す。"""
        plan = plan_text("- 承認済みマーカー-2")
        self.reviewer_says("codex", "approve")
        cases: dict[str, list[dict[str, Any]]] = {
            "発言の行が無い": [],
            "発言が空白だけ": [human_text(" \n\t\n")],
            "コマンドの行だけ": [human_text("<command-name>/plan</command-name>")],
        }
        for label, lines in cases.items():
            with self.subTest(発言=label):
                self.write_decisions(decision_entry(plan))
                self.transcript = self.write_jsonl(
                    "transcript-approved-only.jsonl", [*lines, *exit_plan_lines(plan)]
                )

                run = self.run_pre(env=self.env())

                self.pre_decision(run, "ask")
                self.assertEqual(run.stderr, "")
                self.assertEqual(self.reviewer_calls("codex"), [])
                self.assert_no_approval()
                self.assertEqual(
                    [e.get("verdict") for e in self.decision_log()], ["escalate", "escalate"]
                )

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

    def assert_asks_the_human_without_instructions(self, *lines: dict[str, Any]) -> None:
        """``lines`` だけのトランスクリプトでは codex を起動せず、承認の記録も書かず ask を返す。"""
        # Arrange
        self.reviewer_says("codex", "approve")
        self.assert_silent(self.run_pre(env=self.env()))
        self.assert_approval_records_plan()
        self.transcript = self.write_jsonl("transcript-no-instructions.jsonl", list(lines))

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

    def test_transcript_with_only_slash_command_lines_asks_the_human(self):
        """発言がスラッシュコマンドの行だけなら、codex を起動せず、承認の記録を書かず ask を返す。"""
        self.assert_asks_the_human_without_instructions(
            human_text("注意書き", isMeta=True),
            human_text(
                "<command-name>/plan</command-name>"
                "<command-message>plan</command-message><command-args></command-args>"
            ),
        )

    def test_transcript_with_only_lines_without_origin_asks_the_human(self):
        """origin の無い文字列の行だけなら、codex を起動せず、承認の記録を書かず ask を返す。"""
        self.assert_asks_the_human_without_instructions(
            human_text("README の誤字を直して。", origin=ABSENT),
            human_text("テストも足して。", origin=ABSENT),
        )


if __name__ == "__main__":
    unittest.main()
