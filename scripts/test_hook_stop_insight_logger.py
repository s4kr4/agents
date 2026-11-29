#!/usr/bin/env python3
"""hook-stop-insight-logger.sh（Insight ブロックを記録する Stop フック）の契約テスト。

フックの書き込み先はすべて ${HOME}/.claude/skills/_tracker に揃っており、
スクリプト自身の置き場所には何も書かない。それを確かめるため、本体は
リポジトリと同じ形（<root>/repo/.claude/scripts/）の一時ツリーへ複製して実行し、
HOME は一時ディレクトリの stub に差し替える。スクリプト相対で解決した場合の
書き込み先は <root>/repo/.claude/skills/_tracker になり、実リポジトリには届かない。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
REAL_HOME = Path.home().resolve()

HOOK_NAME = "hook-stop-insight-logger.sh"
# 検査対象は環境変数で差し替えられる（充足可能性チェック・変異試験用）。
HOOK_UNDER_TEST = Path(
    os.environ.get("HOOK_STOP_INSIGHT_LOGGER_TARGET")
    or REPO_ROOT / ".claude" / "scripts" / HOOK_NAME
)

# フックが実行中に新しいエントリを作ってはならない実データの置き場所。
# 実際の Claude Code セッションが並行して追記しうるため、サイズや更新時刻は見ず、
# エントリの名前と種別だけを比べる。
REAL_DATA_DIRS = (
    REPO_ROOT / ".claude" / "skills" / "_tracker",
    REAL_HOME / ".claude" / "skills" / "_tracker",
)

MINIMAL_PATH = "/usr/bin:/bin"
RUN_DEADLINE_SECONDS = 20.0
SESSION_ID = "insight-logger-test-session"


def _working_jq() -> str | None:
    """名前ではなく挙動で判定する: JSON を実際に評価できる jq だけを使う。"""
    path = shutil.which("jq")
    if path is None:
        return None
    try:
        result = subprocess.run(
            [path, "-r", ".a"],
            input='{"a":"ok"}',
            env={"PATH": MINIMAL_PATH},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return path if result.returncode == 0 and result.stdout == "ok\n" else None


JQ_PATH = _working_jq()


def abort_if_unsafe_temp_root(root: Path) -> None:
    """隔離ツリーが実データと重なりうる場合は 1 ケースではなく実行全体を止める。"""
    root = root.resolve()
    temp_base = Path(tempfile.gettempdir()).resolve()
    problems = []
    if root == temp_base or not root.is_relative_to(temp_base):
        problems.append(f"{root} is not inside {temp_base}")
    if root.is_relative_to(REPO_ROOT) or REPO_ROOT.is_relative_to(root):
        problems.append(f"{root} overlaps the repository {REPO_ROOT}")
    if root.is_relative_to(REAL_HOME) or REAL_HOME.is_relative_to(root):
        problems.append(f"{root} overlaps the real home {REAL_HOME}")
    if problems:
        sys.stderr.write("aborting: unsafe test tree: " + "; ".join(problems) + "\n")
        sys.stderr.flush()
        os._exit(3)


def entry_names(path: Path) -> list[tuple[str, int]] | None:
    """path 配下のエントリ（相対パスと種別）。存在しなければ None。"""
    if not os.path.lexists(path):
        return None
    entries = []
    if path.is_dir() and not path.is_symlink():
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames.sort()
            for name in sorted([*dirnames, *filenames]):
                entry = Path(dirpath) / name
                entries.append(
                    (entry.relative_to(path).as_posix(), stat.S_IFMT(entry.lstat().st_mode))
                )
    return entries


def transcript_line(role: str, text: str, *, as_blocks: bool = False) -> str:
    content = [{"type": "text", "text": text}] if as_blocks else text
    return json.dumps({"type": role, "message": {"content": content}}, ensure_ascii=False)


@dataclass
class HookRun:
    returncode: int
    stdout: str
    stderr: str


@unittest.skipUnless(JQ_PATH, "a working jq is not available")
class HookStopInsightLoggerTestBase(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="hook-stop-insight-logger-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        abort_if_unsafe_temp_root(self.root)

        # リポジトリと同じ相対配置に複製する。スクリプト相対の ../skills/_tracker は
        # この一時ツリー内の repo/.claude/skills/_tracker に解決される。
        self.repo = self.root / "repo"
        self.hook = self.repo / ".claude" / "scripts" / HOOK_NAME
        self.hook.parent.mkdir(parents=True)
        shutil.copy2(HOOK_UNDER_TEST, self.hook)
        self.script_relative_skills = self.repo / ".claude" / "skills"

        self.home = self.root / "home"
        self.workdir = self.root / "my-project"
        self.bin_dir = self.root / "bin"
        for directory in (self.home, self.workdir, self.bin_dir):
            directory.mkdir(parents=True)
        assert JQ_PATH is not None
        (self.bin_dir / "jq").symlink_to(JQ_PATH)

        self.transcript = self.root / "transcript.jsonl"
        self.tracker = self.home / ".claude" / "skills" / "_tracker"
        self.debug_log = self.tracker / "debug-stop.log"
        self.insights_log = self.tracker / "insights.jsonl"

    # -- environment -------------------------------------------------------

    def hook_env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": f"{self.bin_dir}:{MINIMAL_PATH}",
            "TMPDIR": str(self.root),
        }

    def abort_if_environment_escapes_tree(self, env: dict[str, str]) -> None:
        """フックはログを書き込むので、隔離ツリーの外を指したまま起動しない。"""
        problems = [
            f"{name}={env[name]}"
            for name in ("HOME", "TMPDIR")
            if not Path(env[name]).resolve().is_relative_to(self.root)
        ]
        if not self.hook.resolve().is_relative_to(self.root):
            problems.append(f"hook={self.hook}")
        if problems:
            sys.stderr.write("aborting: environment escapes the test tree: " + "; ".join(problems))
            sys.stderr.write("\n")
            sys.stderr.flush()
            os._exit(3)

    @contextmanager
    def real_data_unchanged(self) -> Iterator[None]:
        before = {path: entry_names(path) for path in REAL_DATA_DIRS}
        yield
        for path in REAL_DATA_DIRS:
            self.assertEqual(entry_names(path), before[path], f"{path} changed during the run")

    # -- running -----------------------------------------------------------

    def payload(self, **overrides: object) -> str:
        data: dict[str, object] = {"session_id": SESSION_ID, "cwd": str(self.workdir)}
        data.update(overrides)
        return json.dumps(data, ensure_ascii=False)

    def write_transcript(self, lines: list[str]) -> None:
        self.transcript.write_text("".join(line + "\n" for line in lines), encoding="utf-8")

    def run_hook(self, stdin: str) -> HookRun:
        env = self.hook_env()
        self.abort_if_environment_escapes_tree(env)
        with self.real_data_unchanged():
            try:
                result = subprocess.run(
                    [str(self.hook)],
                    input=stdin.encode("utf-8"),
                    capture_output=True,
                    env=env,
                    cwd=str(self.workdir),
                    timeout=RUN_DEADLINE_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                self.fail(f"the hook did not finish within {RUN_DEADLINE_SECONDS} seconds")
        return HookRun(
            result.returncode,
            result.stdout.decode("utf-8", "replace"),
            result.stderr.decode("utf-8", "replace"),
        )

    # -- assertions --------------------------------------------------------

    def assert_finished_silently(self, run: HookRun) -> None:
        # Stop フックの exit 2 は停止をブロックするため、常に 0 で終える。
        self.assertEqual(run.returncode, 0, f"stderr: {run.stderr!r}")
        self.assertEqual(run.stdout, "", "the hook must not write to stdout")
        self.assertEqual(run.stderr, "", "the hook must not write to stderr")

    def assert_nothing_written_beside_the_hook(self) -> None:
        self.assertFalse(
            os.path.lexists(self.script_relative_skills),
            f"created next to the hook: {entry_names(self.script_relative_skills)}",
        )
        self.assertEqual(
            entry_names(self.repo),
            [
                (".claude", stat.S_IFDIR),
                (".claude/scripts", stat.S_IFDIR),
                (f".claude/scripts/{HOOK_NAME}", stat.S_IFREG),
            ],
        )

    def assert_no_debug_log(self) -> None:
        self.assertFalse(
            os.path.lexists(self.debug_log),
            f"debug log was written: {self.debug_log}",
        )

    def assert_tracker_holds_only(self, names: list[str]) -> None:
        """tracker 配下のエントリが names の通常ファイルだけであること。

        names が空のときは、tracker ディレクトリが無いことも空であることも許す。
        """
        actual = entry_names(self.tracker)
        expected = [(name, stat.S_IFREG) for name in sorted(names)]
        if not names and actual is None:
            return
        self.assertEqual(actual, expected, f"entries under {self.tracker}")

    def insight_records(self) -> list[dict[str, object]]:
        self.assertTrue(self.insights_log.is_file(), f"missing: {self.insights_log}")
        return [
            json.loads(line)
            for line in self.insights_log.read_text(encoding="utf-8").splitlines()
        ]

    # -- transcripts -------------------------------------------------------

    def write_transcript_with_insight(self) -> None:
        self.write_transcript(
            [
                transcript_line("user", "質問"),
                transcript_line(
                    "assistant",
                    "前置き\n`★ Insight ─────`\n記録すべき知見\n`─────`\n後書き",
                    as_blocks=True,
                ),
            ]
        )

    def write_transcript_without_insight(self) -> None:
        self.write_transcript(
            [
                transcript_line("user", "質問"),
                transcript_line("assistant", "Insight ブロックの無い応答", as_blocks=True),
            ]
        )


class TestDebugLogIsNotWritten(HookStopInsightLoggerTestBase):
    """フックはどの入力に対しても debug-stop.log を作らない。"""

    def test_no_debug_log_when_payload_has_no_transcript(self) -> None:
        """transcript_path の無い入力では、debug-stop.log を作らず tracker に何も書かない。"""
        # Act
        run = self.run_hook(self.payload())

        # Assert
        self.assert_finished_silently(run)
        self.assert_no_debug_log()
        self.assert_tracker_holds_only([])

    def test_no_debug_log_when_transcript_path_does_not_exist(self) -> None:
        """transcript_path が存在しないファイルを指すとき、debug-stop.log を作らず tracker に何も書かない。"""
        # Act
        run = self.run_hook(
            self.payload(transcript_path=str(self.root / "missing.jsonl"))
        )

        # Assert
        self.assert_finished_silently(run)
        self.assert_no_debug_log()
        self.assert_tracker_holds_only([])

    def test_no_debug_log_when_transcript_has_no_insight(self) -> None:
        """Insight を含まない transcript では、debug-stop.log を作らず tracker に何も書かない。"""
        # Arrange
        self.write_transcript_without_insight()

        # Act
        run = self.run_hook(self.payload(transcript_path=str(self.transcript)))

        # Assert
        self.assert_finished_silently(run)
        self.assert_no_debug_log()
        self.assert_tracker_holds_only([])

    def test_no_debug_log_when_insight_is_recorded(self) -> None:
        """Insight を記録したときも、debug-stop.log は作らない。"""
        # Arrange
        self.write_transcript_with_insight()

        # Act
        run = self.run_hook(self.payload(transcript_path=str(self.transcript)))

        # Assert
        self.assert_finished_silently(run)
        self.assert_no_debug_log()

    def test_no_debug_log_after_repeated_invocations(self) -> None:
        """Insight の有無が異なる呼び出しを繰り返しても、tracker には insights.jsonl だけが残る。"""
        # Arrange
        self.write_transcript_with_insight()
        with_insight = self.payload(transcript_path=str(self.transcript))

        # Act
        runs = [
            self.run_hook(self.payload()),
            self.run_hook(with_insight),
            self.run_hook(self.payload(transcript_path=str(self.root / "missing.jsonl"))),
            self.run_hook(with_insight),
        ]

        # Assert
        for run in runs:
            self.assert_finished_silently(run)
        self.assert_no_debug_log()
        self.assert_tracker_holds_only(["insights.jsonl"])
        self.assertEqual(len(self.insight_records()), 2)

    def test_nothing_is_created_beside_the_hook_when_payload_has_no_transcript(self) -> None:
        """transcript_path の無い入力では、フック本体の隣に何も作らない。"""
        # Act
        run = self.run_hook(self.payload())

        # Assert
        self.assert_finished_silently(run)
        self.assert_nothing_written_beside_the_hook()


class TestExistingDebugLogIsLeftAlone(HookStopInsightLoggerTestBase):
    """過去の版が残した debug-stop.log には触れない。"""

    # 手で編集された過去のログを模す: CRLF・末尾改行なし・UTF-8 として不正なバイトを含む。
    PREVIOUS_CONTENT = b"old line from another run\r\npartial line \xff\xfe without newline"

    def setUp(self) -> None:
        super().setUp()
        self.tracker.mkdir(parents=True)
        self.debug_log.write_bytes(self.PREVIOUS_CONTENT)

    def assert_debug_log_unchanged(self) -> None:
        self.assertTrue(self.debug_log.is_file(), f"missing: {self.debug_log}")
        self.assertEqual(self.debug_log.read_bytes(), self.PREVIOUS_CONTENT)
        self.assertEqual(self.debug_log.stat().st_size, len(self.PREVIOUS_CONTENT))

    def test_existing_debug_log_is_unchanged_when_payload_has_no_transcript(self) -> None:
        """既存の debug-stop.log があっても、transcript_path の無い入力ではその中身とサイズを変えない。"""
        # Act
        run = self.run_hook(self.payload())

        # Assert
        self.assert_finished_silently(run)
        self.assert_debug_log_unchanged()
        self.assert_tracker_holds_only(["debug-stop.log"])

    def test_existing_debug_log_is_unchanged_when_insight_is_recorded(self) -> None:
        """既存の debug-stop.log があっても、Insight を記録するときにその中身とサイズを変えない。"""
        # Arrange
        self.write_transcript_with_insight()

        # Act
        run = self.run_hook(self.payload(transcript_path=str(self.transcript)))

        # Assert
        self.assert_finished_silently(run)
        self.assert_debug_log_unchanged()
        self.assert_tracker_holds_only(["debug-stop.log", "insights.jsonl"])
        self.assertEqual(len(self.insight_records()), 1)


class TestInsightRecording(HookStopInsightLoggerTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.write_transcript_with_insight()

    def test_insight_is_recorded_under_home_tracker(self) -> None:
        """Insight を含む transcript では、session_id・cwd・insights を insights.jsonl に 1 行で記録する。"""
        # Act
        run = self.run_hook(self.payload(transcript_path=str(self.transcript)))

        # Assert
        self.assert_finished_silently(run)
        records = self.insight_records()
        self.assertEqual(len(records), 1, records)
        self.assertEqual(records[0]["session_id"], SESSION_ID)
        self.assertEqual(records[0]["cwd"], str(self.workdir))
        self.assertEqual(records[0]["insights"], ["記録すべき知見"])

    def test_tracker_directory_holds_only_insights_log(self) -> None:
        """Insight を含む transcript を渡したとき、tracker ディレクトリには insights.jsonl だけが作られる。"""
        # Act
        run = self.run_hook(self.payload(transcript_path=str(self.transcript)))

        # Assert
        self.assert_finished_silently(run)
        self.assert_tracker_holds_only(["insights.jsonl"])
        self.assert_nothing_written_beside_the_hook()


class TestHarness(unittest.TestCase):
    def test_entry_names_detects_a_directory_that_did_not_exist_before(self) -> None:
        """entry_names は、存在しなかったディレクトリには None を、作られた後は中身を返す。"""
        with tempfile.TemporaryDirectory() as tmp:
            created = Path(tmp) / "skills" / "_tracker"

            # Arrange
            before = entry_names(created)

            # Act
            created.mkdir(parents=True)
            (created / "debug-stop.log").write_text("x", encoding="utf-8")
            after = entry_names(created)

            # Assert
            self.assertIsNone(before)
            self.assertEqual(after, [("debug-stop.log", stat.S_IFREG)])


if __name__ == "__main__":
    unittest.main()
