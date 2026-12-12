#!/usr/bin/env python3
"""hook-codex-stop-plan-review.sh（Codex の計画を審査に回す Stop フック）の契約テスト。

フックは payload の turn_id・transcript_path・session_id から、そのターンの最後の計画
（event_msg / item_completed / item.type=="Plan"）と、ユーザーの発言（item.type=="UserMessage"）を
取り出し、plan-review.sh（PLAN_REVIEW_SCRIPT で差し替え可）に --reviewer claude --source codex で渡す。
Codex にはフックから承認する手段が無いため、revise のときだけ block で続行させ、approve と
escalate では判定と理由を systemMessage で人に見せるだけにする。失敗は何も出力せず exit 0。
ハーネスは plan_review_testlib.py にある。
"""

from __future__ import annotations

import json
import os
import shlex
import unittest
from typing import Any

from plan_review_testlib import (
    CODEX_STOP_HOOK,
    PlanReviewHarness,
    Run,
    plan_text,
    same_text_ignoring_final_newline,
)

SESSION_ID = "019a7c2e-4b1d-7f30-9e55-0c1d2e3f4a5b"
# 別のターンの ID は、このターンの ID を接頭辞に持つ形にして、部分一致での取り違えを検出する。
TURN_ID = "turn-0001"
PREFIXED_OTHER_TURN = "turn-00012"
EARLIER_TURN = "turn-0000"

FIRST_PLAN = plan_text("なし", title="最初の計画")
LAST_PLAN = plan_text("なし", title="最後の計画")
OTHER_TURN_PLAN = "別ターンの計画マーカー"
LATER_TURN_PLAN = "後のターンの計画マーカー"
USER_REQUEST = "README の誤字を直す計画を立てて。Codex 指示マーカー"
EXCLUDED_MARKERS = ("AGENTS マーカー", "フック差し戻しマーカー", "エージェント発言マーカー")
# payload の識別子に混ぜる制御文字（ラベル, 文字）。
CONTROL_CHARACTERS = (
    ("NUL", chr(0)),
    ("LF", "\n"),
    ("TAB", "\t"),
    ("US", chr(0x1F)),
    ("DEL", chr(0x7F)),
)


def item_completed(turn_id: str, item: dict[str, Any]) -> dict[str, Any]:
    return {
        "timestamp": "2026-12-12T00:00:00.000Z",
        "type": "event_msg",
        "payload": {"type": "item_completed", "turn_id": turn_id, "item": item},
    }


def plan_item(text: str) -> dict[str, Any]:
    return {"type": "Plan", "id": "plan-item", "text": text}


def user_message_item(text: str) -> dict[str, Any]:
    return {"type": "UserMessage", "id": "user-item", "content": [{"type": "text", "text": text}]}


def response_item_user(text: str) -> dict[str, Any]:
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def turn_with_plan(turn_id: Any) -> list[Any]:
    """``turn_id`` のターンにユーザー発言と計画だけがあるトランスクリプト。"""
    return [
        item_completed(turn_id, user_message_item(USER_REQUEST)),
        item_completed(turn_id, plan_item(LAST_PLAN)),
    ]


def codex_transcript_lines(*, include_turn_plan: bool = True) -> list[Any]:
    """事前検証で実測した形に合わせた、合成の Codex のトランスクリプト。"""
    lines: list[Any] = [
        {"type": "session_meta", "payload": {"id": SESSION_ID}},
        response_item_user("# AGENTS.md instructions\nAGENTS マーカー"),
        item_completed(EARLIER_TURN, plan_item(OTHER_TURN_PLAN)),
        item_completed(TURN_ID, user_message_item(USER_REQUEST)),
        response_item_user("<hook_prompt>フック差し戻しマーカー</hook_prompt>"),
        "{broken line",
        {
            "type": "event_msg",
            "payload": {"type": "agent_message", "message": "エージェント発言マーカー"},
        },
    ]
    if include_turn_plan:
        lines += [
            item_completed(TURN_ID, plan_item(FIRST_PLAN)),
            item_completed(TURN_ID, plan_item(LAST_PLAN)),
        ]
    lines.append(item_completed(PREFIXED_OTHER_TURN, plan_item(LATER_TURN_PLAN)))
    return lines


class TestHookFile(unittest.TestCase):
    """フック本体のファイル。"""

    def test_hook_is_an_executable_bash_script(self):
        """hook-codex-stop-plan-review.sh は実行権限付きの bash スクリプトである。"""
        self.assertTrue(CODEX_STOP_HOOK.is_file(), f"missing: {CODEX_STOP_HOOK}")
        self.assertTrue(os.access(CODEX_STOP_HOOK, os.X_OK))
        first_line = CODEX_STOP_HOOK.read_text(encoding="utf-8").splitlines()[0]
        self.assertTrue(first_line.startswith("#!"), first_line)
        self.assertIn("bash", first_line)


class CodexStopHookCase(PlanReviewHarness):
    def setUp(self):
        super().setUp()
        self.transcript = self.write_jsonl("rollout.jsonl", codex_transcript_lines())

    def payload(self, **changes: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": SESSION_ID,
            "turn_id": TURN_ID,
            "transcript_path": str(self.transcript),
            "cwd": str(self.workdir),
            "hook_event_name": "Stop",
            "model": "gpt-5",
            "permission_mode": "default",
            "stop_hook_active": False,
            "last_assistant_message": None,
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
            CODEX_STOP_HOOK, [], env or self.hook_env(), stdin=data.encode("utf-8")
        )

    def assert_reviewed_normally(self, env: dict[str, str] | None = None) -> None:
        """前提の観測: 同じ準備で正しい payload なら審査に回り、応答を出力する。

        何も出力しないことを確かめるテストが、常に何も出力しない実装で素通りしないようにする。
        """
        before = len(self.plan_review_calls())
        run = self.run_hook(env=env)
        self.assertNotEqual(run.stdout, "", "the control run produced no output")
        self.assertEqual(len(self.plan_review_calls()), before + 1)

    def system_message(self, run: Run) -> str:
        payload = self.single_json(run)
        self.assertEqual(list(payload), ["systemMessage"], payload)
        self.assertIsInstance(payload["systemMessage"], str)
        return payload["systemMessage"]


class TestVerdictMapping(CodexStopHookCase):
    """plan-review.sh の判定を Stop の応答に写す。"""

    def test_revise_blocks_with_the_reason(self):
        """revise なら decision=block と、審査の理由を含む reason を返す。"""
        self.plan_review_says("revise", "完了条件が欠けている-理由マーカー")

        payload = self.single_json(self.run_hook())

        self.assertEqual(sorted(payload), ["decision", "reason"], payload)
        self.assertEqual(payload["decision"], "block")
        self.assertIsInstance(payload["reason"], str)
        self.assertIn("完了条件が欠けている-理由マーカー", payload["reason"])

    def test_approve_and_escalate_only_show_the_verdict_and_reason(self):
        """approve と escalate では block せず、判定と理由を systemMessage に出すだけにする。"""
        messages = {}
        for verdict in ("approve", "escalate"):
            with self.subTest(判定=verdict):
                self.plan_review_says(verdict, "共通の理由マーカー")

                messages[verdict] = self.system_message(self.run_hook())

                self.assertIn("共通の理由マーカー", messages[verdict])
        self.assertNotEqual(messages.get("approve"), messages.get("escalate"))

    def test_unusable_review_results_output_nothing(self):
        """plan-review.sh の出力が使えない形・非 0 終了なら、何も出力せず exit 0 で終わる。"""
        revise = '{"verdict":"revise","reason":"x"}\n'
        cases = {
            "未知の判定": ('{"verdict":"block","reason":"x"}\n', 0),
            "判定の欠落": ('{"reason":"x"}\n', 0),
            "JSON でない": ("revise\n", 0),
            "空": ("", 0),
            "revise でも非 0 終了": (revise, 1),
        }
        self.plan_review_says("revise")
        self.assert_reviewed_normally()
        for label, (stdout, exit_code) in cases.items():
            with self.subTest(出力=label):
                self.plan_review_outputs(stdout, exit_code)

                self.assert_silent(self.run_hook())


class TestPlanExtraction(CodexStopHookCase):
    """トランスクリプトからそのターンの計画と元の指示を取り出す。"""

    def test_passes_reviewer_source_session_and_the_last_plan_of_the_turn(self):
        """plan-review.sh を --reviewer claude --source codex で呼び、そのターンの最後の計画を渡す。"""
        self.plan_review_says("escalate")

        self.run_hook()

        call = self.only_plan_review_call()
        self.assertEqual(call.option("--reviewer"), "claude")
        self.assertEqual(call.option("--source"), "codex")
        self.assertEqual(call.option("--session-id"), SESSION_ID)
        self.assertTrue(same_text_ignoring_final_newline(call.plan, LAST_PLAN), repr(call.plan))

    def test_request_holds_user_messages_but_not_injected_user_items(self):
        """元の指示にはセッションのユーザー発言が入り、response_item の user 行・エージェントの発言・計画は入らない。"""
        self.plan_review_says("escalate")

        self.run_hook()

        request = self.only_plan_review_call().request
        self.assertIsNotNone(request, "--request-file must point to a readable file")
        self.assertIn(USER_REQUEST, request)
        for marker in (*EXCLUDED_MARKERS, OTHER_TURN_PLAN, LATER_TURN_PLAN):
            self.assertNotIn(marker, request)

    def test_request_collects_user_messages_from_every_turn_in_order(self):
        """元の指示には、このターンに限らずセッション全体のユーザー発言が、トランスクリプトの順に入る。"""
        # Arrange
        earlier = "最初のターンの発言マーカー"
        later = "後のターンの発言マーカー"
        lines = codex_transcript_lines()
        lines.insert(1, item_completed(EARLIER_TURN, user_message_item(earlier)))
        lines.append(item_completed(PREFIXED_OTHER_TURN, user_message_item(later)))
        self.transcript = self.write_jsonl("multi-turn.jsonl", lines)
        self.plan_review_says("escalate")

        # Act
        self.run_hook()

        # Assert
        call = self.only_plan_review_call()
        self.assertTrue(same_text_ignoring_final_newline(call.plan, LAST_PLAN), repr(call.plan))
        request = call.request or ""
        positions = [request.find(text) for text in (earlier, USER_REQUEST, later)]
        self.assertTrue(all(p >= 0 for p in positions), (positions, request))
        self.assertEqual(positions, sorted(positions), request)

    def test_does_not_review_when_the_turn_has_no_plan(self):
        """そのターンに計画が無ければ、別のターンに計画があっても plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("revise")
        self.transcript = self.write_jsonl(
            "no-plan.jsonl", codex_transcript_lines(include_turn_plan=False)
        )

        run = self.run_hook()

        self.assert_silent(run)
        self.assertEqual(self.plan_review_calls(), [])
        self.transcript = self.write_jsonl("with-plan.jsonl", codex_transcript_lines())
        self.assert_reviewed_normally()

    def test_does_not_review_when_the_turn_cannot_be_identified(self):
        """turn_id が無い・どの行にも一致しないときは、plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("revise")
        for label, payload in {
            "turn_id なし": self.payload(turn_id=None),
            "一致しない turn_id": self.payload(turn_id="turn-9999"),
            "接頭辞だけ一致する turn_id": self.payload(turn_id="turn-000"),
        }.items():
            with self.subTest(turn_id=label):
                self.assert_silent(self.run_hook(payload))
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()


class TestGuards(CodexStopHookCase):
    """審査に回さない・回せない場合は何もせず exit 0 で終わる。"""

    def test_does_nothing_while_plan_review_is_active(self):
        """PLAN_REVIEW_ACTIVE=1 のとき、plan-review.sh も審査役も呼ばずに何も出力しない。"""
        self.plan_review_says("revise")
        self.single_json(self.run_hook())
        self.assertEqual(len(self.plan_review_calls()), 1)

        run = self.run_hook(env=self.hook_env(PLAN_REVIEW_ACTIVE="1"))

        self.assert_silent(run)
        self.assertEqual(len(self.plan_review_calls()), 1)
        self.assertEqual(self.all_reviewer_calls(), [])

    def test_transcript_that_cannot_be_read_outputs_nothing(self):
        """トランスクリプトが存在しない・読めない・パスの指定が無いときは、plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("revise")
        unreadable = self.write_jsonl("unreadable.jsonl", codex_transcript_lines())
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o600)
        cases = {
            "存在しない": self.payload(transcript_path=str(self.root / "missing.jsonl")),
            "パスの指定なし": self.payload(transcript_path=None),
        }
        if os.geteuid() != 0:
            cases["読めない"] = self.payload(transcript_path=str(unreadable))
        else:
            self.skipTest("running as root; permission bits do not make a file unreadable")
        for label, payload in cases.items():
            with self.subTest(トランスクリプト=label):
                self.assert_silent(self.run_hook(payload))
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()

    def test_malformed_payloads_output_nothing(self):
        """payload が空・JSON でないときは何も出力せず exit 0 で終わる。"""
        self.plan_review_says("revise")
        for label, payload in {"空の標準入力": "", "JSON でない": "{not json"}.items():
            with self.subTest(payload=label):
                self.assert_silent(self.run_hook(payload))
        self.assert_reviewed_normally()

    def test_outputs_nothing_when_jq_is_missing(self):
        """jq が PATH に無ければ何も出力せず exit 0 で終わる。"""
        self.plan_review_says("revise")
        env = self.hook_env(PATH=self.path_without_jq())
        self.assert_reviewed_normally()

        self.assert_silent(self.run_hook(env=env))

    def test_any_non_empty_plan_review_active_disables_the_hook(self):
        """PLAN_REVIEW_ACTIVE が空でなければ値が "1" 以外（"0"・"yes"・空白）でも、plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("revise")
        for value in ("0", "yes", "false", " "):
            with self.subTest(PLAN_REVIEW_ACTIVE=repr(value)):
                self.assert_silent(self.run_hook(env=self.hook_env(PLAN_REVIEW_ACTIVE=value)))
        self.assertEqual(self.plan_review_calls(), [])
        # 前提の観測: 空の値なら無効化されず審査に回る。
        self.assert_reviewed_normally(env=self.hook_env(PLAN_REVIEW_ACTIVE=""))

    def test_unusable_identifiers_output_nothing(self):
        """turn_id・session_id・transcript_path が空・制御文字を含む・文字列でないときは、plan-review.sh を呼ばず何も出力しない。"""
        self.plan_review_says("revise")
        bad_values: dict[str, Any] = {
            "空文字列": "",
            "null": None,
            "真偽値": True,
            "配列": [TURN_ID],
            "オブジェクト": {"id": TURN_ID},
        }
        cases: dict[str, dict[str, Any]] = {}
        for label, value in bad_values.items():
            for field in ("turn_id", "session_id", "transcript_path"):
                payload = self.payload()
                payload[field] = value
                cases[f"{field} が{label}"] = payload
        # turn_id が数値でも、同じ数値の turn_id を持つ計画がトランスクリプトにある状態で確かめる。
        numeric = self.write_jsonl("numeric-turn.jsonl", turn_with_plan(7))
        cases["turn_id が数値"] = self.payload(turn_id=7, transcript_path=str(numeric))
        # 制御文字は、それ以外は正しい値に混ぜる。turn_id はその値のターンに計画があり、
        # トランスクリプトは制御文字を含む名前で実在させる。
        for label, char in CONTROL_CHARACTERS:
            payload = self.payload()
            payload["session_id"] = "session" + char + "id"
            cases[f"session_id に {label}"] = payload
            turn = "turn" + char + "0001"
            turn_transcript = self.write_jsonl(f"turn-{label}.jsonl", turn_with_plan(turn))
            cases[f"turn_id に {label}"] = self.payload(
                turn_id=turn, transcript_path=str(turn_transcript)
            )
            if char != chr(0):
                transcript = self.write_jsonl(f"roll{char}out.jsonl", codex_transcript_lines())
                self.assertTrue(transcript.is_file())
                cases[f"transcript_path に {label}"] = self.payload(transcript_path=str(transcript))
        for label, payload in cases.items():
            with self.subTest(payload=label):
                self.assert_silent(self.run_hook(payload))
        self.assertEqual(self.plan_review_calls(), [])
        self.assert_reviewed_normally()
        # 前提の観測: 同じ形のトランスクリプトは、制御文字の無い turn_id なら審査に回る。
        clean = self.write_jsonl("clean-turn.jsonl", turn_with_plan("turn-clean"))
        run = self.run_hook(self.payload(turn_id="turn-clean", transcript_path=str(clean)))
        self.assertNotEqual(run.stdout, "")
        self.assertEqual(len(self.plan_review_calls()), 2)


class TestNoStderr(CodexStopHookCase):
    """フックはどの経路でも stderr に何も出さない。"""

    def test_stderr_stays_empty_on_every_path(self):
        """判定の写し・plan-review.sh の失敗や雑音・計画なし・payload の不備・jq なし・再帰の防止のどれでも stderr は空。"""
        noisy = self.write_executable(
            self.root / "fake" / "noisy-plan-review.sh",
            "printf 'plan-review noise\\n' >&2\n"
            f'exec {shlex.quote(str(self.fake_plan_review))} "$@"\n',
        )
        no_plan = self.write_jsonl("no-plan.jsonl", codex_transcript_lines(include_turn_plan=False))
        revise = '{"verdict":"revise","reason":"x"}\n'
        scenarios: dict[str, tuple[str, int, Any, dict[str, str | None]]] = {
            "revise": (revise, 0, None, {}),
            "approve": ('{"verdict":"approve","reason":"x"}\n', 0, None, {}),
            "escalate": ('{"verdict":"escalate","reason":"x"}\n', 0, None, {}),
            "plan-review.sh が雑音を出す": (revise, 0, None, {"PLAN_REVIEW_SCRIPT": str(noisy)}),
            "plan-review.sh が非 0 終了": (revise, 3, None, {}),
            "plan-review.sh が無い": (
                revise,
                0,
                None,
                {"PLAN_REVIEW_SCRIPT": str(self.root / "fake" / "missing.sh")},
            ),
            "そのターンに計画が無い": (revise, 0, self.payload(transcript_path=str(no_plan)), {}),
            "JSON でない payload": (revise, 0, "{not json", {}),
            "トランスクリプトが無い": (
                revise,
                0,
                self.payload(transcript_path=str(self.root / "missing.jsonl")),
                {},
            ),
            "PLAN_REVIEW_ACTIVE": (revise, 0, None, {"PLAN_REVIEW_ACTIVE": "1"}),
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
            self.reviewer_says("claude", "revise")
            (self.config / "claude" / "exit-code").write_text("2", encoding="utf-8")
            run = self.run_hook(env=self.hook_env(PLAN_REVIEW_SCRIPT=None))
            self.assertEqual(run.stderr, "")
            self.assertEqual(len(self.reviewer_calls("claude")), 1)
            self.assertIn("escalate", self.system_message(run))


class TestThroughRealPlanReview(CodexStopHookCase):
    """本物の plan-review.sh と claude のスタブを通る、本番と同じ組み立て。"""

    def env(self) -> dict[str, str]:
        return self.hook_env(PLAN_REVIEW_SCRIPT=None)

    def test_claude_revise_blocks_and_is_logged(self):
        """claude が revise を返せば、フックは block を出し、判定ログに source codex・reviewer claude の行が残る。"""
        self.reviewer_says("claude", "revise", "抜けがある-理由マーカー")

        payload = self.single_json(self.run_hook(env=self.env()))

        self.assertEqual(payload.get("decision"), "block")
        self.assertIn("抜けがある-理由マーカー", payload.get("reason", ""))
        call = self.only_reviewer_call("claude")
        self.assertEqual(call.plan_review_active, "1")
        self.assertIn(LAST_PLAN.rstrip("\n"), call.prompt)
        self.assertIn(USER_REQUEST, call.prompt)
        entries = self.decision_log()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].get("source"), "codex")
        self.assertEqual(entries[0].get("reviewer"), "claude")
        self.assertEqual(entries[0].get("session_id"), SESSION_ID)

    def test_claude_approval_does_not_block(self):
        """claude が approve を返しても、フックは block せず systemMessage を出すだけにする。"""
        self.reviewer_says("claude", "approve", "指示どおり-理由マーカー")

        message = self.system_message(self.run_hook(env=self.env()))

        self.assertIn("指示どおり-理由マーカー", message)


if __name__ == "__main__":
    unittest.main()
