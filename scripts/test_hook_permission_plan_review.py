#!/usr/bin/env python3
"""hook-permission-plan-review.sh（Claude の ExitPlanMode を審査に回す PermissionRequest フック）の契約テスト。

フックは payload の tool_input.plan と、トランスクリプトから抜き出した元の指示を
plan-review.sh（PLAN_REVIEW_SCRIPT で差し替え可）に --reviewer codex --source claude で渡す。
approve なら allow とモード auto への切り替えを、revise なら理由付きの deny を出す。
escalate とあらゆる失敗では何も出力せず exit 0 で終わり、人の承認画面に至る。
単体のケースでは plan-review.sh を記録係の代役に差し替え、本番の組み立てを通るケースでは
本物の plan-review.sh と codex のスタブを使う。ハーネスは plan_review_testlib.py にある。
"""

from __future__ import annotations

import json
import os
import shlex
import unittest
from pathlib import Path
from typing import Any

from plan_review_testlib import (
    PERMISSION_HOOK,
    Run,
    PlanReviewHarness,
    plan_text,
    same_text_ignoring_final_newline,
)

SESSION_ID = "5b0d3c1e-7a42-4f0e-9c1a-2e6f7d8b9a10"
PLAN = plan_text(
    "なし",
    extra="引用 \"x\" と \\ と $(date) と `id` と " + chr(0x2028) + " と 絵文字 \U0001f600",
)

REQUEST_FIRST = "README の誤字を直して。指示マーカー-A"
ANSWER = "The user answered: 案 B で進める。回答マーカー-B"
REQUEST_LAST = "テストも足して。指示マーカー-C"
EXCLUDED_MARKERS = (
    "メタ行マーカー",
    "コマンド行マーカー",
    "ローカルコマンド行マーカー",
    "タスク通知マーカー",
    "アシスタント発言マーカー",
    "別ツールの結果マーカー",
)
# payload の識別子に混ぜる制御文字（ラベル, 文字）。
CONTROL_CHARACTERS = (
    ("NUL", chr(0)),
    ("LF", "\n"),
    ("TAB", "\t"),
    ("US", chr(0x1F)),
    ("DEL", chr(0x7F)),
)


def claude_transcript_lines() -> list[Any]:
    """事前検証で実測した形に合わせた、合成の Claude Code トランスクリプト。"""

    def user(content: Any, **extra: Any) -> dict[str, Any]:
        return {"type": "user", "message": {"role": "user", "content": content}, **extra}

    def assistant(content: list[dict[str, Any]]) -> dict[str, Any]:
        return {"type": "assistant", "message": {"role": "assistant", "content": content}}

    return [
        user("<local-command-caveat>メタ行マーカー</local-command-caveat>", isMeta=True),
        user(REQUEST_FIRST),
        user("<command-name>/plan</command-name>コマンド行マーカー"),
        user("<local-command-stdout>ローカルコマンド行マーカー</local-command-stdout>"),
        assistant(
            [
                {"type": "text", "text": "アシスタント発言マーカー"},
                {"type": "tool_use", "id": "toolu_bash", "name": "Bash", "input": {}},
            ]
        ),
        user(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_bash",
                    "content": "別ツールの結果マーカー",
                }
            ]
        ),
        "{this line is broken",
        assistant(
            [{"type": "tool_use", "id": "toolu_ask", "name": "AskUserQuestion", "input": {}}]
        ),
        user([{"type": "tool_result", "tool_use_id": "toolu_ask", "content": ANSWER}]),
        user("<task-notification>タスク通知マーカー</task-notification>"),
        user(REQUEST_LAST),
    ]


class TestHookFile(unittest.TestCase):
    """フック本体のファイル。"""

    def test_hook_is_an_executable_bash_script(self):
        """hook-permission-plan-review.sh は実行権限付きの bash スクリプトである。"""
        self.assertTrue(PERMISSION_HOOK.is_file(), f"missing: {PERMISSION_HOOK}")
        self.assertTrue(os.access(PERMISSION_HOOK, os.X_OK))
        first_line = PERMISSION_HOOK.read_text(encoding="utf-8").splitlines()[0]
        self.assertTrue(first_line.startswith("#!"), first_line)
        self.assertIn("bash", first_line)


class PermissionHookCase(PlanReviewHarness):
    def setUp(self):
        super().setUp()
        self.transcript = self.write_jsonl("transcript.jsonl", claude_transcript_lines())
        self.tool_input = {
            "plan": PLAN,
            "planFilePath": str(self.root / "plans" / "plan.md"),
        }

    def payload(self, **changes: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": SESSION_ID,
            "transcript_path": str(self.transcript),
            "cwd": str(self.workdir),
            "permission_mode": "plan",
            "hook_event_name": "PermissionRequest",
            "tool_name": "ExitPlanMode",
            "tool_input": self.tool_input,
        }
        for key, value in changes.items():
            if value is None:
                payload.pop(key, None)
            else:
                payload[key] = value
        return payload

    def run_hook(
        self, payload: dict[str, Any] | str | None = None, env: dict[str, str] | None = None
    ) -> Run:
        if payload is None:
            payload = self.payload()
        data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return self.run_script(
            PERMISSION_HOOK, [], env or self.hook_env(), stdin=data.encode("utf-8")
        )

    def assert_reviewed_normally(self, env: dict[str, str] | None = None) -> None:
        """前提の観測: 同じ準備で正しい payload なら審査に回り、応答を出力する。

        何も出力しないことを確かめるテストが、常に何も出力しない実装で素通りしないようにする。
        """
        before = len(self.plan_review_calls())
        run = self.run_hook(env=env)
        self.assertNotEqual(run.stdout, "", "the control run produced no output")
        self.assertEqual(len(self.plan_review_calls()), before + 1)

    def expected_allow(self) -> dict[str, Any]:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {
                    "behavior": "allow",
                    "updatedInput": self.tool_input,
                    "updatedPermissions": [
                        {"type": "setMode", "mode": "auto", "destination": "session"}
                    ],
                },
            }
        }


class TestVerdictMapping(PermissionHookCase):
    """plan-review.sh の判定を PermissionRequest の応答に写す。"""

    def test_approve_allows_with_the_original_input_and_switches_to_auto(self):
        """approve なら tool_input をそのまま updatedInput にして allow し、セッションのモードを auto にする。"""
        self.plan_review_says("approve", "指示どおり")

        payload = self.single_json(self.run_hook())

        self.assertEqual(payload, self.expected_allow())

    def test_revise_denies_with_the_reason_in_the_message(self):
        """revise なら deny し、message に審査の理由を入れる。"""
        self.plan_review_says("revise", "完了条件が欠けている-理由マーカー")

        payload = self.single_json(self.run_hook())

        self.assertEqual(list(payload), ["hookSpecificOutput"])
        output = payload["hookSpecificOutput"]
        self.assertEqual(output.get("hookEventName"), "PermissionRequest")
        decision = output.get("decision")
        self.assertIsInstance(decision, dict)
        self.assertEqual(decision.get("behavior"), "deny")
        self.assertIsInstance(decision.get("message"), str)
        self.assertIn("完了条件が欠けている-理由マーカー", decision["message"])
        self.assertNotIn("updatedPermissions", decision)

    def test_escalate_outputs_nothing(self):
        """escalate なら何も出力せず exit 0 で終わる。"""
        self.plan_review_says("escalate", "代替案を採っている")

        run = self.run_hook()

        self.assert_silent(run)
        self.assertEqual(len(self.plan_review_calls()), 1)

    def test_unusable_review_results_output_nothing(self):
        """plan-review.sh の出力が使えない形・非 0 終了なら、何も出力せず exit 0 で終わる。"""
        approve = '{"verdict":"approve","reason":"x"}\n'
        cases = {
            "未知の判定": ('{"verdict":"allow","reason":"x"}\n', 0),
            "判定の欠落": ('{"reason":"x"}\n', 0),
            "判定が配列": ('{"verdict":["approve"],"reason":"x"}\n', 0),
            "JSON でない": ("approve\n", 0),
            "空": ("", 0),
            "approve でも非 0 終了": (approve, 1),
        }
        self.plan_review_says("approve")
        self.assert_reviewed_normally()
        for label, (stdout, exit_code) in cases.items():
            with self.subTest(出力=label):
                self.plan_review_outputs(stdout, exit_code)

                self.assert_silent(self.run_hook())

    def test_plan_with_special_characters_is_echoed_back_unchanged(self):
        """計画に引用符・バックスラッシュ・コマンド置換風の文字列・U+2028 があっても、updatedInput は元のまま。"""
        self.plan_review_says("approve")
        self.tool_input = {"plan": PLAN, "planFilePath": "/x/\"q\"/plan.md", "extra": [1, None]}

        payload = self.single_json(self.run_hook())

        self.assertEqual(payload, self.expected_allow())


class TestInvocation(PermissionHookCase):
    """plan-review.sh への受け渡し。"""

    def test_passes_reviewer_source_session_and_plan(self):
        """plan-review.sh を --reviewer codex --source claude と payload の session_id で呼び、計画本文を渡す。"""
        self.plan_review_says("escalate")

        self.run_hook()

        call = self.only_plan_review_call()
        self.assertEqual(call.option("--reviewer"), "codex")
        self.assertEqual(call.option("--source"), "claude")
        self.assertEqual(call.option("--session-id"), SESSION_ID)
        self.assertTrue(same_text_ignoring_final_newline(call.plan, PLAN), repr(call.plan))

    def test_request_holds_user_instructions_and_question_answers_in_order(self):
        """元の指示にはユーザーの発言と AskUserQuestion の回答が順に入り、メタ行・コマンド行・通知・他の発言は入らない。"""
        self.plan_review_says("escalate")

        self.run_hook()

        request = self.only_plan_review_call().request
        self.assertIsNotNone(request, "--request-file must point to a readable file")
        positions = [request.find(text) for text in (REQUEST_FIRST, "回答マーカー-B", REQUEST_LAST)]
        self.assertTrue(all(p >= 0 for p in positions), (positions, request))
        self.assertEqual(positions, sorted(positions), request)
        for marker in EXCLUDED_MARKERS:
            self.assertNotIn(marker, request)

    def assert_request_without(self, label: str, line: dict[str, Any], marker: str) -> None:
        """``line`` を 1 行足したトランスクリプトで、通常の指示と回答は入り ``marker`` は入らないこと。"""
        before = len(self.plan_review_calls())
        self.transcript = self.write_jsonl(
            f"transcript-{label}.jsonl", [*claude_transcript_lines(), line]
        )

        self.run_hook()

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
            "bash-input": (user("<bash-input>ls bash入力マーカー-3</bash-input>"), "bash入力マーカー-3"),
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

                self.run_hook()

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

        self.run_hook()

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

        self.run_hook()

        self.assertIn(content, self.only_plan_review_call().request or "")

    def test_broken_transcript_lines_are_skipped(self):
        """トランスクリプトに壊れた行があっても、残りの行から指示を抜き出して審査に進む。"""
        self.plan_review_says("approve")

        payload = self.single_json(self.run_hook())

        self.assertEqual(payload, self.expected_allow())
        self.assertIn(REQUEST_LAST, self.only_plan_review_call().request or "")


class TestGuards(PermissionHookCase):
    """審査に回さない・回せない場合は何もせず exit 0 で終わる。"""

    def test_does_nothing_while_plan_review_is_active(self):
        """PLAN_REVIEW_ACTIVE=1 のとき、plan-review.sh も審査役も呼ばずに何も出力しない。"""
        self.plan_review_says("approve")
        self.single_json(self.run_hook())
        self.assertEqual(len(self.plan_review_calls()), 1)

        run = self.run_hook(env=self.hook_env(PLAN_REVIEW_ACTIVE="1"))

        self.assert_silent(run)
        self.assertEqual(len(self.plan_review_calls()), 1)
        self.assertEqual(self.all_reviewer_calls(), [])

    def test_ignores_other_tools(self):
        """tool_name が ExitPlanMode 以外なら plan-review.sh を呼ばずに何も出力しない。"""
        self.plan_review_says("approve")
        for tool in ("Bash", "Write", "exitplanmode", ""):
            with self.subTest(ツール=tool):
                self.assert_silent(self.run_hook(self.payload(tool_name=tool)))
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()

    def test_transcript_that_cannot_be_read_outputs_nothing(self):
        """トランスクリプトが存在しない・読めない・パスの指定が無いときは、承認せず何も出力しない。"""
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
                self.assert_silent(self.run_hook(payload))
        self.assert_reviewed_normally()

    def test_malformed_payloads_output_nothing(self):
        """payload が JSON でない・計画本文が無い・文字列でないときは、承認せず何も出力しない。"""
        self.plan_review_says("approve")
        cases: dict[str, dict[str, Any] | str] = {
            "空の標準入力": "",
            "JSON でない": "{not json",
            "tool_input なし": self.payload(tool_input=None),
            "plan なし": self.payload(tool_input={"planFilePath": "/x"}),
            "plan が null": self.payload(tool_input={"plan": None}),
            "plan が数値": self.payload(tool_input={"plan": 1}),
            "plan が空文字列": self.payload(tool_input={"plan": ""}),
        }
        for label, payload in cases.items():
            with self.subTest(payload=label):
                self.assert_silent(self.run_hook(payload))
        self.assert_reviewed_normally()

    def test_outputs_nothing_when_jq_is_missing(self):
        """jq が PATH に無ければ何も出力せず exit 0 で終わる。"""
        self.plan_review_says("approve")
        env = self.hook_env(PATH=self.path_without_jq())
        self.assert_reviewed_normally()

        run = self.run_hook(env=env)

        self.assert_silent(run)

    def test_any_non_empty_plan_review_active_disables_the_hook(self):
        """PLAN_REVIEW_ACTIVE が空でなければ値が "1" 以外（"0"・"yes"・空白）でも、plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("approve")
        for value in ("0", "yes", "false", " "):
            with self.subTest(PLAN_REVIEW_ACTIVE=repr(value)):
                self.assert_silent(self.run_hook(env=self.hook_env(PLAN_REVIEW_ACTIVE=value)))
        self.assertEqual(self.plan_review_calls(), [])
        # 前提の観測: 空の値なら無効化されず審査に回る。
        self.assert_reviewed_normally(env=self.hook_env(PLAN_REVIEW_ACTIVE=""))

    def test_unusable_session_id_or_transcript_path_outputs_nothing(self):
        """session_id・transcript_path が空・制御文字を含む・文字列でないときは、plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("approve")
        bad_values: dict[str, Any] = {
            "空文字列": "",
            "null": None,
            "数値": 1,
            "真偽値": True,
            "配列": [SESSION_ID],
            "オブジェクト": {"id": SESSION_ID},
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
                self.assert_silent(self.run_hook(payload))
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()


class TestNoStderr(PermissionHookCase):
    """フックはどの経路でも stderr に何も出さない。"""

    def test_stderr_stays_empty_on_every_path(self):
        """判定の写し・plan-review.sh の失敗や雑音・payload の不備・jq なし・再帰の防止のどれでも stderr は空。"""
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
            "plan-review.sh が雑音を出す": (approve, 0, None, {"PLAN_REVIEW_SCRIPT": str(noisy)}),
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

                run = self.run_hook(payload, env=self.hook_env(**overrides))

                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stderr, "")
                if overrides.get("PLAN_REVIEW_SCRIPT") == str(noisy):
                    # 前提の観測: 雑音を出す代役が実際に起動され、判定は写されている。
                    self.assertEqual(len(self.plan_review_calls()), before + 1)
                    self.assertNotEqual(run.stdout, "")
        with self.subTest(経路="jq なし"):
            run = self.run_hook(env=self.hook_env(PATH=self.path_without_jq()))
            self.assertEqual(run.stderr, "")
        with self.subTest(経路="本物の plan-review.sh で審査役が失敗"):
            self.reviewer_says("codex", "approve")
            (self.config / "codex" / "exit-code").write_text("2", encoding="utf-8")
            run = self.run_hook(env=self.hook_env(PLAN_REVIEW_SCRIPT=None))
            self.assert_silent(run)
            self.assertEqual(run.stderr, "")
            self.assertEqual(len(self.reviewer_calls("codex")), 1)


class TestThroughRealPlanReview(PermissionHookCase):
    """本物の plan-review.sh と codex のスタブを通る、本番と同じ組み立て。"""

    def env(self) -> dict[str, str]:
        return self.hook_env(PLAN_REVIEW_SCRIPT=None)

    def test_codex_approval_allows_and_is_logged(self):
        """codex が approve を返せば、フックは allow を出し、判定ログに source claude・reviewer codex の行が残る。"""
        self.reviewer_says("codex", "approve", "指示どおり")

        payload = self.single_json(self.run_hook(env=self.env()))

        self.assertEqual(payload, self.expected_allow())
        call = self.only_reviewer_call("codex")
        self.assertEqual(call.plan_review_active, "1")
        self.assertIn(REQUEST_FIRST, call.prompt)
        entries = self.decision_log()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].get("source"), "claude")
        self.assertEqual(entries[0].get("reviewer"), "codex")
        self.assertEqual(entries[0].get("session_id"), SESSION_ID)
        self.assertEqual(entries[0].get("verdict"), "approve")

    def test_codex_failure_reaches_the_human(self):
        """codex が PATH に無ければ、フックは何も出力しない。"""
        self.reviewer_says("codex", "approve")
        self.assertEqual(self.single_json(self.run_hook(env=self.env())), self.expected_allow())
        (self.stub_bin / "codex").rename(Path(str(self.stub_bin / "codex") + ".discarded"))

        self.assert_silent(self.run_hook(env=self.env()))

    def test_plan_with_listed_deviation_reaches_the_human(self):
        """codex が approve でも、逸脱節に記載のある計画ではフックは何も出力しない。"""
        self.reviewer_says("codex", "approve")
        self.assertEqual(self.single_json(self.run_hook(env=self.env())), self.expected_allow())
        self.tool_input = {"plan": plan_text("- 代替案を採る")}

        self.assert_silent(self.run_hook(env=self.env()))

    def test_codex_approval_reaches_the_human_when_the_decision_log_cannot_be_written(self):
        """codex が approve を返しても、判定ログに書けなければフックは allow を出さず何も出力しない。"""
        # Arrange
        self.reviewer_says("codex", "approve")
        self.assertEqual(self.single_json(self.run_hook(env=self.env())), self.expected_allow())
        blocked = self.root / "state-log-is-dir"
        (blocked / "decisions.jsonl").mkdir(parents=True)
        env = self.hook_env(PLAN_REVIEW_SCRIPT=None, PLAN_REVIEW_STATE_DIR=str(blocked))

        # Act
        run = self.run_hook(env=env)

        # Assert
        self.assert_silent(run)
        self.assertEqual(len(self.reviewer_calls("codex")), 2)

    def test_transcript_with_only_slash_command_lines_reaches_the_human(self):
        """ユーザーの発言がスラッシュコマンドの行（<command-name>…）だけのトランスクリプトでは、codex を起動せず、フックは allow を出さず何も出力しない。"""
        # Arrange
        self.reviewer_says("codex", "approve")
        self.assertEqual(self.single_json(self.run_hook(env=self.env())), self.expected_allow())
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
        run = self.run_hook(env=self.env())

        # Assert
        self.assert_silent(run)
        self.assertEqual(run.stderr, "")
        self.assertEqual(len(self.reviewer_calls("codex")), 1)
        entries = self.decision_log()
        self.assertEqual(len(entries), 2, entries)
        self.assertEqual(entries[-1].get("verdict"), "escalate")
        self.assertEqual(entries[-1].get("session_id"), SESSION_ID)


if __name__ == "__main__":
    unittest.main()
