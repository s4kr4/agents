#!/usr/bin/env python3
"""hook-stop-skill-feedback.sh（スキルの feedback を記録する Stop フック）の契約テスト。

Stop フックはセッション終了時ではなく、メインエージェントの応答が終わるたびに走る。
使われたスキルとその保存先は、Claude Code が transcript に書く isMeta の
「Base directory for this skill: <dir>」行から決まり、Stop ごとの cwd には依存しない。
フックは <dir>/feedback と ${HOME}/.claude/skills/_tracker に書き込むため、本体を一時ツリーへ
複製して実行し、HOME・cwd・フック入力の cwd・transcript・スキルの置き場所をすべて
一時ディレクトリに置く。スキル名はテスト専用の名前にし、実データのスキルとは重ならないようにする。

transcript の user 行のうち、ユーザー本人の発言は origin.kind が "human" の行だけである。
スキル本文の注入・system-reminder・コマンドの注記と記録・ツール結果・サブエージェントの報告や
通知も type が "user" の行として現れるが、これらは本人の発言ではない。
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
REAL_HOME = Path.home().resolve()

HOOK_NAME = "hook-stop-skill-feedback.sh"
# 検査対象は環境変数で差し替えられる（充足可能性チェック・変異試験用）。
HOOK_UNDER_TEST = Path(
    os.environ.get("HOOK_STOP_SKILL_FEEDBACK_TARGET")
    or REPO_ROOT / ".claude" / "scripts" / HOOK_NAME
)

# テスト専用のスキル名。実データの skills 配下には存在しない名前にする。
# スラッシュコマンドの行は本人の発言として現れるため、名前は不満の語（"fix" 等）を含まない。
SKILL = "sample-skill-alpha"
OTHER_SKILL = "sample-skill-beta"
UNUSED_SKILL = "sample-skill-gamma"
FIXTURE_SKILLS = (SKILL, OTHER_SKILL, UNUSED_SKILL)

# フックが実行中に新しいエントリを作ってはならない実データの置き場所。
# 実際の Claude Code セッションが並行して追記しうるため、サイズや更新時刻は見ず、
# エントリの名前と種別だけを比べる。実スキルの feedback は並行セッションが増やしうるため
# 対象にせず、テスト専用のスキル名の置き場所（存在しないことが正常）を見る。
REAL_DATA_DIRS = (
    REAL_HOME / ".claude" / "skills" / "_tracker",
    *(REAL_HOME / ".claude" / "skills" / name for name in FIXTURE_SKILLS),
    *(REPO_ROOT / ".claude" / "skills" / name for name in FIXTURE_SKILLS),
)

MINIMAL_PATH = "/usr/bin:/bin"
RUN_DEADLINE_SECONDS = 30.0
SESSION_ID = "0b7c2f9e-6a51-4d3e-9f0a-1c2d3e4f5a6b"
OTHER_SESSION_ID = "9e8d7c6b-5a49-4382-a716-f5e4d3c2b1a0"

# フック本体が不満シグナルの判定に使う正規表現の写し。fixture が判定に掛かる文言で
# できていること（掛からない文言で空振りしていないこと）を確かめるためだけに使う。
DISSATISFACTION_RE = re.compile(
    "やり直し|違う|うまくいかない|動かない|おかしい|間違|ダメ|だめ|修正して|直して"
    "|そうじゃな|not working|wrong|fix|redo|broken|doesn.t work",
    re.IGNORECASE,
)

BASE_DIRECTORY_PREFIX = "Base directory for this skill: "

# ユーザー本人の発言。不満の語を含まないものと含むものを分け、識別用の目印を先頭に置く。
FIRST_REQUEST = "HUMAN-FIRST 設定画面を追加してください"
NEUTRAL_REPLY = "HUMAN-REPLY その方針で進めてください"
LAST_MESSAGE = "HUMAN-LAST ありがとうございます"
COMPLAINT = "HUMAN-COMPLAINT それは違う、やり直して"
LATER_COMPLAINT = "HUMAN-LATER-COMPLAINT まだ動かない"
NEUTRAL_TEXTS = (FIRST_REQUEST, NEUTRAL_REPLY, LAST_MESSAGE)
COMPLAINT_TEXTS = (COMPLAINT, LATER_COMPLAINT)

# 本人の発言ではない行の本文。どれも不満の語を含み、目印で出どころを識別できる。
NONHUMAN_COMPLAINT = "それは違う、やり直して。動かない"
# 読み込んだスキルの本文（Base directory 行）に入れる目印。
LOADED_SKILL_BODY_MARKER = "NONHUMAN-LOADED-SKILL-BODY"

# transcript を書き出すときに、ケースごとの一時ツリーのパスへ置き換える文字列。
# 本人以外の行の fixture はケースに依存せずに作るため、パスにはこれを使う。
SANDBOX_ROOT = "@SANDBOX_ROOT@"

Line = dict[str, Any]
_call_ids = itertools.count(1)


# -- transcript の行 -------------------------------------------------------


def human(text: str, *, as_blocks: bool = False) -> Line:
    content: object = [{"type": "text", "text": text}] if as_blocks else text
    return {
        "type": "user",
        "origin": {"kind": "human"},
        "message": {"role": "user", "content": content},
    }


def assistant_text(text: str) -> Line:
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def assistant_tool_use(name: str) -> Line:
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": f"toolu_{name}", "name": name, "input": {}}
            ],
        },
    }


def skill_tool_use(name: str, call_id: str) -> Line:
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": call_id,
                    "name": "Skill",
                    "input": {"skill": name},
                }
            ],
        },
    }


def skill_launch_result(name: str, call_id: str) -> Line:
    block = {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": f"Launching skill: {name}",
    }
    return {"type": "user", "message": {"role": "user", "content": [block]}}


def base_directory_line(skill_dir: Path | str, source_tool_use_id: str | None) -> Line:
    """Claude Code がスキルを読み込んだときに書く isMeta の行。"""
    name = Path(skill_dir).name
    text = (
        f"{BASE_DIRECTORY_PREFIX}{skill_dir}\n\n# {name}\n\n"
        f"{LOADED_SKILL_BODY_MARKER} {NONHUMAN_COMPLAINT}"
    )
    line: Line = {
        "type": "user",
        "isMeta": True,
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    if source_tool_use_id is not None:
        line["sourceToolUseID"] = source_tool_use_id
    return line


def slash_command(name: str) -> Line:
    """本人がスラッシュコマンドでスキルを呼んだ行。"""
    return human(
        f"<command-message>{name}</command-message>\n<command-name>/{name}</command-name>"
    )


def via_tool(skill_dir: Path, name: str | None = None) -> list[Line]:
    """Skill ツール経由の読み込み。呼び出し・tool_result・Base directory 行の順に並ぶ。"""
    skill = skill_dir.name if name is None else name
    call_id = f"toolu_skill_{next(_call_ids)}"
    return [
        skill_tool_use(skill, call_id),
        skill_launch_result(skill, call_id),
        base_directory_line(skill_dir, call_id),
    ]


def via_command(skill_dir: Path) -> list[Line]:
    """スラッシュコマンド経由の読み込み。sourceToolUseID を持たない。"""
    return [slash_command(skill_dir.name), base_directory_line(skill_dir, None)]


def meta_text_blocks(texts: list[str]) -> Line:
    """origin も sourceToolUseID も持たない、text ブロックを並べた isMeta の行。"""
    return {
        "type": "user",
        "isMeta": True,
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": text} for text in texts],
        },
    }


def preload_command_block(name: str) -> str:
    return (
        f"<command-message>{name}</command-message>\n"
        f"<command-name>{name}</command-name>\n"
        "<skill-format>true</skill-format>"
    )


def preloaded_skill_line(skill_dir: Path, extra_blocks: tuple[str, ...] = ()) -> Line:
    """サブエージェント定義の skills: で事前に読み込まれたスキルの行。

    コマンド注記の text ブロックの後に、Base directory 行で始まる text ブロックが続く。
    extra_blocks は 2 つのブロックの間に挟む（実在の形では空）。
    """
    body = base_directory_line(skill_dir, None)["message"]["content"][0]["text"]
    return meta_text_blocks(
        [preload_command_block(skill_dir.name), *extra_blocks, body]
    )


SkillLoader = Callable[[Path], list[Line]]
LOADERS: tuple[tuple[str, SkillLoader], ...] = (
    ("Skill ツール経由", via_tool),
    ("スラッシュコマンド経由", via_command),
)


def skill_body(marker: str) -> Line:
    # 記録の対象にならない場所（plugin のキャッシュ）のスキル本文。
    text = (
        f"{BASE_DIRECTORY_PREFIX}{SANDBOX_ROOT}/plugins/cache/sample/skills/unused\n\n"
        f"# Unused skill\n\n{marker} {NONHUMAN_COMPLAINT}"
    )
    return {
        "type": "user",
        "isMeta": True,
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def command_caveat(marker: str) -> Line:
    text = (
        "<local-command-caveat>Caveat: "
        f"{marker} {NONHUMAN_COMPLAINT}</local-command-caveat>"
    )
    return {
        "type": "user",
        "isMeta": True,
        "message": {"role": "user", "content": text},
    }


def command_record(marker: str) -> Line:
    text = (
        "<command-name>/clear</command-name>\n"
        f"<command-message>{marker} {NONHUMAN_COMPLAINT}</command-message>\n"
        "<command-args></command-args>"
    )
    return {"type": "user", "message": {"role": "user", "content": text}}


def tool_result_blocks(marker: str) -> Line:
    block = {
        "type": "tool_result",
        "tool_use_id": "toolu_fixture",
        "content": [{"type": "text", "text": f"{marker} {NONHUMAN_COMPLAINT}"}],
    }
    return {"type": "user", "message": {"role": "user", "content": [block]}}


def tool_result_string(marker: str) -> Line:
    block = {
        "type": "tool_result",
        "tool_use_id": "toolu_fixture",
        "content": f"{marker} {NONHUMAN_COMPLAINT}",
    }
    return {"type": "user", "message": {"role": "user", "content": [block]}}


def task_notification(marker: str) -> Line:
    text = f"<task-notification>{marker} {NONHUMAN_COMPLAINT}</task-notification>"
    return {"type": "user", "message": {"role": "user", "content": text}}


def agent_message(marker: str) -> Line:
    body = f"{marker} {NONHUMAN_COMPLAINT}"
    text = (
        "Another Claude session sent a message:\n"
        f'<agent-message from="a1b2c3d4e5f6">{body}</agent-message>'
    )
    return {
        "type": "user",
        "isMeta": True,
        "origin": {
            "kind": "peer",
            "from": "a1b2c3d4e5f6",
            "name": "tester",
            "body": body,
        },
        "message": {"role": "user", "content": text},
    }


def system_reminder(marker: str) -> Line:
    text = f"<system-reminder>\n{marker} {NONHUMAN_COMPLAINT}\n</system-reminder>"
    return {
        "type": "user",
        "isMeta": True,
        "message": {"role": "user", "content": text},
    }


# 以下の 2 つは実在の transcript では観測されていない形。origin.kind が human 以外の
# 任意の値、または kind の欠落でも本人の発言として扱わないことを確かめるために置く。
def non_human_origin_blocks(marker: str) -> Line:
    return {
        "type": "user",
        "origin": {"kind": "system"},
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": f"{marker} {NONHUMAN_COMPLAINT}"}],
        },
    }


def empty_origin(marker: str) -> Line:
    return {
        "type": "user",
        "origin": {},
        "message": {"role": "user", "content": f"{marker} {NONHUMAN_COMPLAINT}"},
    }


@dataclass(frozen=True)
class NonHumanKind:
    label: str
    marker: str
    build: Callable[[str], Line]

    def line(self) -> Line:
        return self.build(self.marker)


NON_HUMAN_KINDS = (
    NonHumanKind("isMeta のスキル本文（text 配列）", "NONHUMAN-SKILL-BODY", skill_body),
    NonHumanKind(
        "isMeta のコマンド注記（文字列）", "NONHUMAN-COMMAND-CAVEAT", command_caveat
    ),
    NonHumanKind(
        "origin の無いコマンド記録（文字列）", "NONHUMAN-COMMAND-RECORD", command_record
    ),
    NonHumanKind(
        "tool_result（content が text 配列）",
        "NONHUMAN-TOOL-RESULT-BLOCKS",
        tool_result_blocks,
    ),
    NonHumanKind(
        "tool_result（content が文字列）",
        "NONHUMAN-TOOL-RESULT-STRING",
        tool_result_string,
    ),
    NonHumanKind(
        "origin の無いタスク通知（文字列）",
        "NONHUMAN-TASK-NOTIFICATION",
        task_notification,
    ),
    NonHumanKind(
        "origin.kind が peer の isMeta サブエージェント報告（文字列）",
        "NONHUMAN-AGENT-MESSAGE",
        agent_message,
    ),
    NonHumanKind(
        "origin の無い isMeta の system-reminder 注入（文字列）",
        "NONHUMAN-SYSTEM-REMINDER",
        system_reminder,
    ),
    NonHumanKind(
        "origin.kind が system の行（text 配列・実在しない値）",
        "NONHUMAN-SYSTEM-ORIGIN",
        non_human_origin_blocks,
    ),
    NonHumanKind(
        "origin が kind を持たない行（文字列・実在しない形）",
        "NONHUMAN-EMPTY-ORIGIN",
        empty_origin,
    ),
)
NON_HUMAN_MARKERS = (
    *(kind.marker for kind in NON_HUMAN_KINDS),
    LOADED_SKILL_BODY_MARKER,
)


def all_non_human_lines() -> list[Line]:
    return [kind.line() for kind in NON_HUMAN_KINDS]


# -- 環境と観測 ------------------------------------------------------------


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
                    (
                        entry.relative_to(path).as_posix(),
                        stat.S_IFMT(entry.lstat().st_mode),
                    )
                )
    return entries


def base_directories_in(serialized: str) -> list[str]:
    """JSONL のテキストから、Base directory 行が指すパスを取り出す。"""
    pattern = re.escape(BASE_DIRECTORY_PREFIX) + r'([^"\\]+)'
    return re.findall(pattern, serialized)


def utc_today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


FEEDBACK_HEADINGS = (
    "## 使用コンテキスト",
    "## ユーザータスク",
    "### 最初のリクエスト",
    "### 最後のメッセージ",
    "## 不満・やり直しシグナル",
    "## Skill呼び出し後のユーザー応答",
)


@dataclass
class FeedbackDoc:
    path: Path
    text: str
    frontmatter: dict[str, str]
    sections: dict[str, str]

    @property
    def first_request(self) -> str:
        return self.sections["### 最初のリクエスト"]

    @property
    def last_message(self) -> str:
        return self.sections["### 最後のメッセージ"]

    @property
    def signals(self) -> str:
        return self.sections["## 不満・やり直しシグナル"]

    @property
    def post_skill_response(self) -> str:
        return self.sections["## Skill呼び出し後のユーザー応答"]


def read_feedback_text(path: Path) -> str:
    # 欄の本文はバイト数で切り詰められるため、文字の途中で切れていても読めるようにする。
    return path.read_bytes().decode("utf-8", "replace")


def frontmatter_session_id(path: Path) -> str | None:
    """front matter の session_id。改行コードを問わずに読む。"""
    lines = read_feedback_text(path).splitlines()
    if not lines or lines[0] != "---":
        return None
    for line in lines[1:]:
        if line == "---":
            break
        key, sep, value = line.partition(": ")
        if sep and key == "session_id":
            return value
    return None


def parse_feedback(path: Path) -> FeedbackDoc:
    """feedback ファイルを front matter と見出しごとの本文に分ける。"""
    text = read_feedback_text(path)
    lines = text.split("\n")
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise AssertionError(f"{path} has no front matter:\n{text}")
    end = lines.index("---", 1)
    frontmatter: dict[str, str] = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(": ")
        if sep:
            frontmatter[key] = value
    sections: dict[str, str] = {}
    current: str | None = None
    for line in lines[end + 1 :]:
        if line in FEEDBACK_HEADINGS:
            current = line
            sections[current] = ""
        elif current is not None:
            sections[current] += line + "\n"
    missing = [heading for heading in FEEDBACK_HEADINGS if heading not in sections]
    if missing:
        raise AssertionError(f"{path} lacks sections {missing}:\n{text}")
    return FeedbackDoc(path, text, frontmatter, sections)


@dataclass
class HookRun:
    returncode: int
    stdout: str
    stderr: str


@dataclass
class Sandbox:
    """1 ケース分の HOME・プロジェクト・transcript。ケースごとに作り直す。"""

    root: Path
    hook: Path
    bin_dir: Path
    home: Path = field(init=False)
    workdir: Path = field(init=False)
    transcript: Path = field(init=False)

    def __post_init__(self) -> None:
        self.home = self.root / "home"
        self.workdir = self.root / "my-project"
        self.transcript = self.root / "sessions" / f"{SESSION_ID}.jsonl"
        for directory in (self.home, self.workdir, self.transcript.parent):
            directory.mkdir(parents=True)

    @property
    def tracker(self) -> Path:
        return self.home / ".claude" / "skills" / "_tracker"

    @property
    def usage_log(self) -> Path:
        return self.tracker / "usage.jsonl"

    @property
    def subagents_dir(self) -> Path:
        return self.transcript.with_suffix("") / "subagents"

    # -- スキルの置き場所 -------------------------------------------------

    @staticmethod
    def skills_dir_of(base: Path, name: str) -> Path:
        return base / ".claude" / "skills" / name

    @staticmethod
    def install_skill(skill_dir: Path) -> Path:
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill_dir.name}\n---\n# {skill_dir.name}\n", encoding="utf-8"
        )
        return skill_dir

    def home_skill(self, name: str = SKILL) -> Path:
        return self.install_skill(self.skills_dir_of(self.home, name))

    def project_skill(self, name: str = SKILL, project: Path | None = None) -> Path:
        base = self.workdir if project is None else project
        return self.install_skill(self.skills_dir_of(base, name))

    # -- 観測 -------------------------------------------------------------

    def all_feedback_files(self) -> list[Path]:
        """一時ツリー全体で、feedback ディレクトリの配下にあるファイル。"""
        return sorted(
            path
            for path in self.root.rglob("*")
            if path.is_file() and "feedback" in path.relative_to(self.root).parts
        )

    def session_feedback(self, session_id: str = SESSION_ID) -> list[FeedbackDoc]:
        # 手で置かれた別セッションのファイルは形式を問わないため、session_id だけで選ぶ。
        return [
            parse_feedback(path)
            for path in self.all_feedback_files()
            if frontmatter_session_id(path) == session_id
        ]

    def usage_records(self) -> list[dict[str, Any]]:
        if not self.usage_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.usage_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def usage_for(
        self, skill: str, session_id: str = SESSION_ID
    ) -> list[dict[str, Any]]:
        return [
            record
            for record in self.usage_records()
            if record.get("skill") == skill and record.get("session_id") == session_id
        ]

    def recorded_skills(self) -> set[str]:
        return {str(record.get("skill")) for record in self.usage_records()}

    # -- transcript -------------------------------------------------------

    def _jsonl(self, lines: list[Line]) -> str:
        text = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
        return text.replace(SANDBOX_ROOT, str(self.root))

    def write_transcript(self, lines: list[Line]) -> None:
        self.transcript.write_text(self._jsonl(lines), encoding="utf-8")

    def append_transcript(self, lines: list[Line]) -> None:
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write(self._jsonl(lines))

    def write_subagent_transcript(self, name: str, lines: list[Line]) -> None:
        self.subagents_dir.mkdir(parents=True, exist_ok=True)
        (self.subagents_dir / f"{name}.jsonl").write_text(
            self._jsonl(lines), encoding="utf-8"
        )

    def transcript_files(self) -> list[Path]:
        files = [self.transcript] if self.transcript.exists() else []
        if self.subagents_dir.is_dir():
            files += sorted(self.subagents_dir.glob("*.jsonl"))
        return files

    # -- running ----------------------------------------------------------

    def payload(self, session_id: str, cwd: Path) -> str:
        return json.dumps(
            {
                "session_id": session_id,
                "cwd": str(cwd),
                "transcript_path": str(self.transcript),
            },
            ensure_ascii=False,
        )

    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": f"{self.bin_dir}:{MINIMAL_PATH}",
            "TMPDIR": str(self.root),
            "TZ": "UTC",
            "GIT_CEILING_DIRECTORIES": str(self.root),
        }


@unittest.skipUnless(JQ_PATH, "a working jq is not available")
class SkillFeedbackTestBase(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="hook-stop-skill-feedback-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        abort_if_unsafe_temp_root(self.root)

        self.hook = self.root / "repo" / ".claude" / "scripts" / HOOK_NAME
        self.hook.parent.mkdir(parents=True)
        shutil.copy2(HOOK_UNDER_TEST, self.hook)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        assert JQ_PATH is not None
        (self.bin_dir / "jq").symlink_to(JQ_PATH)
        self._boxes = 0

    def new_box(self) -> Sandbox:
        self._boxes += 1
        return Sandbox(self.root / f"case-{self._boxes}", self.hook, self.bin_dir)

    # -- running -----------------------------------------------------------

    def abort_if_environment_escapes_tree(self, box: Sandbox, cwd: Path) -> None:
        """フックはファイルを書き込むので、隔離ツリーの外を指したまま起動しない。

        feedback は Base directory 行が指す場所に書かれるため、transcript 中の
        Base directory のパスもすべて隔離ツリーの中にあることを確かめる。
        """
        env = box.env()
        paths = {
            "HOME": Path(env["HOME"]),
            "TMPDIR": Path(env["TMPDIR"]),
            "cwd": cwd,
            "transcript": box.transcript,
            "hook": box.hook,
        }
        for transcript in box.transcript_files():
            text = transcript.read_text(encoding="utf-8")
            for index, skill_dir in enumerate(base_directories_in(text)):
                paths[f"base-directory[{transcript.name}:{index}]"] = Path(skill_dir)
        problems = [
            f"{name}={path}"
            for name, path in paths.items()
            if not path.is_absolute() or not path.resolve().is_relative_to(self.root)
        ]
        if problems:
            sys.stderr.write(
                "aborting: environment escapes the test tree: " + "; ".join(problems)
            )
            sys.stderr.write("\n")
            sys.stderr.flush()
            os._exit(3)

    @contextmanager
    def real_data_unchanged(self) -> Iterator[None]:
        before = {path: entry_names(path) for path in REAL_DATA_DIRS}
        yield
        for path in REAL_DATA_DIRS:
            self.assertEqual(
                entry_names(path), before[path], f"{path} changed during the run"
            )

    def run_hook(
        self, box: Sandbox, session_id: str = SESSION_ID, cwd: Path | None = None
    ) -> HookRun:
        """cwd はフック入力の cwd とプロセスの cwd の両方に使う。既定はプロジェクト。"""
        workdir = box.workdir if cwd is None else cwd
        self.abort_if_environment_escapes_tree(box, workdir)
        with self.real_data_unchanged():
            try:
                result = subprocess.run(
                    [str(box.hook)],
                    input=box.payload(session_id, workdir).encode("utf-8"),
                    capture_output=True,
                    env=box.env(),
                    cwd=str(workdir),
                    timeout=RUN_DEADLINE_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                self.fail(
                    f"the hook did not finish within {RUN_DEADLINE_SECONDS} seconds"
                )
        return HookRun(
            result.returncode,
            result.stdout.decode("utf-8", "replace"),
            result.stderr.decode("utf-8", "replace"),
        )

    def stop(
        self, box: Sandbox, session_id: str = SESSION_ID, cwd: Path | None = None
    ) -> None:
        """Stop フックを 1 回走らせ、黙って正常終了したことを確かめる。"""
        run = self.run_hook(box, session_id, cwd)
        # Stop フックの exit 2 は停止をブロックするため、常に 0 で終える。
        self.assertEqual(run.returncode, 0, f"stderr: {run.stderr!r}")
        self.assertEqual(run.stdout, "", "the hook must not write to stdout")
        self.assertEqual(run.stderr, "", "the hook must not write to stderr")

    # -- assertions --------------------------------------------------------

    def only_feedback(self, box: Sandbox, skill_dir: Path) -> FeedbackDoc:
        """このセッション×スキルの feedback がツリー全体で 1 件だけ、<dir>/feedback にある。"""
        docs = [
            doc
            for doc in box.session_feedback()
            if doc.frontmatter.get("skill") == skill_dir.name
        ]
        self.assertEqual(
            len(docs), 1, f"feedback files in the tree: {box.all_feedback_files()}"
        )
        self.assertEqual(docs[0].path.parent, skill_dir / "feedback")
        return docs[0]

    def assert_no_feedback(self, box: Sandbox) -> None:
        files = box.all_feedback_files()
        contents = {str(path): read_feedback_text(path) for path in files}
        self.assertEqual(files, [], f"unexpected feedback: {contents}")

    def assert_usage_recorded(self, box: Sandbox, skill: str = SKILL) -> None:
        """フックがそのスキルを処理したこと（早期終了で空振りしていないこと）を確かめる。"""
        self.assertEqual(
            len(box.usage_for(skill)), 1, f"usage records: {box.usage_records()}"
        )

    def assert_mentions_no_non_human_text(self, doc: FeedbackDoc) -> None:
        for marker in NON_HUMAN_MARKERS:
            self.assertNotIn(marker, doc.text, f"{marker} leaked into {doc.path}")


# ==========================================================================
# 仕様
# ==========================================================================


class TestNonHumanLinesAreNotUserMessages(SkillFeedbackTestBase):
    """origin.kind が human でない user 行は、ユーザーの発言として扱わない。"""

    def test_non_human_lines_do_not_appear_in_any_field(self) -> None:
        """origin.kind が human でない user 行は、feedback ファイルのどの欄にも入らない。"""
        for kind in NON_HUMAN_KINDS:
            with self.subTest(kind.label):
                # Arrange: 本人の発言の前・スキルの読み込みの直後・最後の発言の後に置く
                box = self.new_box()
                alpha = box.home_skill()
                box.write_transcript(
                    [
                        kind.line(),
                        human(FIRST_REQUEST),
                        *via_tool(alpha),
                        kind.line(),
                        human(COMPLAINT),
                        assistant_text("修正します"),
                        human(LAST_MESSAGE),
                        kind.line(),
                    ]
                )

                # Act
                self.stop(box)

                # Assert
                doc = self.only_feedback(box, alpha)
                self.assert_mentions_no_non_human_text(doc)
                self.assertIn(COMPLAINT, doc.signals)
                self.assertIn(FIRST_REQUEST, doc.first_request)
                self.assertIn(LAST_MESSAGE, doc.last_message)
                self.assertIn(COMPLAINT, doc.post_skill_response)

    def test_non_human_complaint_words_do_not_create_feedback(self) -> None:
        """不満の語が origin.kind が human でない行にだけあるとき、feedback ファイルを作らない。"""
        for kind in NON_HUMAN_KINDS:
            with self.subTest(kind.label):
                # Arrange
                box = self.new_box()
                alpha = box.home_skill()
                box.write_transcript(
                    [
                        kind.line(),
                        human(FIRST_REQUEST),
                        *via_tool(alpha),
                        kind.line(),
                        assistant_text("作業しました"),
                        kind.line(),
                    ]
                )

                # Act
                self.stop(box)

                # Assert
                self.assert_no_feedback(box)
                self.assert_usage_recorded(box)
                self.assertIs(box.usage_for(SKILL)[0]["has_signals"], False)

    def test_all_non_human_kinds_together_do_not_create_feedback(self) -> None:
        """本人の発言ではない行が全種類混在していても、それだけでは feedback ファイルを作らない。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript(
            [
                *all_non_human_lines(),
                human(FIRST_REQUEST),
                *via_tool(alpha),
                *all_non_human_lines(),
                human(LAST_MESSAGE),
                *all_non_human_lines(),
            ]
        )

        # Act
        self.stop(box)

        # Assert
        self.assert_no_feedback(box)
        self.assert_usage_recorded(box)


class TestHumanComplaintCreatesFeedback(SkillFeedbackTestBase):
    """origin.kind が human の発言に不満の語があれば、feedback ファイルを作る。"""

    def test_complaint_creates_feedback_with_signals(self) -> None:
        """human の発言に不満の語が含まれるとき、その発言をシグナル欄に入れ has_signals: true で作る。"""
        cases = (
            ("文字列の発言（日本語）", human(COMPLAINT), COMPLAINT),
            (
                "text 配列の発言（日本語）",
                human(COMPLAINT, as_blocks=True),
                COMPLAINT,
            ),
            (
                "文字列の発言（英語）",
                human("HUMAN-ENGLISH this is wrong"),
                "HUMAN-ENGLISH this is wrong",
            ),
        )
        for label, line, text in cases:
            with self.subTest(label):
                # Arrange
                box = self.new_box()
                alpha = box.home_skill()
                box.write_transcript(
                    [
                        human(FIRST_REQUEST),
                        *via_tool(alpha),
                        assistant_text("実装しました"),
                        line,
                    ]
                )

                # Act
                self.stop(box)

                # Assert
                doc = self.only_feedback(box, alpha)
                self.assertRegex(doc.path.name, r"^\d{4}-\d{2}-\d{2}-1\.md$")
                self.assertEqual(doc.frontmatter.get("skill"), SKILL)
                self.assertEqual(doc.frontmatter.get("has_signals"), "true")
                self.assertIn(text, doc.signals)

    def test_complaint_is_recorded_in_usage_with_signals(self) -> None:
        """human の不満発言があるセッションは、usage.jsonl に has_signals: true で記録する。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha), human(COMPLAINT)])

        # Act
        self.stop(box)

        # Assert
        records = box.usage_for(SKILL)
        self.assertEqual(len(records), 1, box.usage_records())
        self.assertIs(records[0]["has_signals"], True)
        self.assertEqual(records[0]["cwd"], str(box.workdir))

    def test_neutral_messages_are_not_signals(self) -> None:
        """不満の語を含まない human の発言は、シグナル欄に入れない。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript(
            [
                human(FIRST_REQUEST),
                *via_tool(alpha),
                human(NEUTRAL_REPLY),
                human(COMPLAINT),
                human(LAST_MESSAGE),
            ]
        )

        # Act
        self.stop(box)

        # Assert
        doc = self.only_feedback(box, alpha)
        self.assertIn(COMPLAINT, doc.signals)
        for text in NEUTRAL_TEXTS:
            self.assertNotIn(text, doc.signals)


class TestNoFeedbackWithoutSignals(SkillFeedbackTestBase):
    """不満シグナルが無いセッションでは feedback ファイルを作らない。"""

    def test_no_feedback_without_signals(self) -> None:
        """不満シグナルが無いセッションでは、スキル読み込み後の human 応答の有無に関わらず feedback ファイルを作らない。"""
        cases: tuple[tuple[str, Callable[[Path], list[Line]]], ...] = (
            (
                "読み込みの後に human の発言が無い",
                lambda alpha: [
                    human(FIRST_REQUEST),
                    *via_tool(alpha),
                    assistant_text("完了"),
                ],
            ),
            (
                "読み込みの直後に human の応答がある",
                lambda alpha: [
                    human(FIRST_REQUEST),
                    *via_tool(alpha),
                    human(NEUTRAL_REPLY),
                    human(LAST_MESSAGE),
                ],
            ),
            (
                "スラッシュコマンドで読み込んだ後に human の応答がある",
                lambda alpha: [
                    human(FIRST_REQUEST),
                    *via_command(alpha),
                    assistant_text("進めます"),
                    human(NEUTRAL_REPLY),
                ],
            ),
        )
        for label, build in cases:
            with self.subTest(label):
                # Arrange
                box = self.new_box()
                alpha = box.home_skill()
                box.write_transcript(build(alpha))

                # Act
                self.stop(box)

                # Assert
                self.assert_no_feedback(box)
                self.assert_usage_recorded(box)


class TestUsageWithoutSignals(SkillFeedbackTestBase):
    """不満シグナルが無くても、使われたスキルは usage.jsonl に記録する。"""

    def test_usage_is_recorded_without_signals(self) -> None:
        """不満シグナルが無いセッションでも、使われたスキルを usage.jsonl に has_signals: false で記録する。"""
        cases: tuple[tuple[str, Callable[[Path], list[Line]]], ...] = (
            (
                "読み込みの後に human の発言が無い",
                lambda alpha: [human(FIRST_REQUEST), *via_tool(alpha)],
            ),
            (
                "読み込みの後に human の応答がある",
                lambda alpha: [
                    human(FIRST_REQUEST),
                    *via_tool(alpha),
                    human(NEUTRAL_REPLY),
                ],
            ),
        )
        for label, build in cases:
            with self.subTest(label):
                # Arrange
                box = self.new_box()
                alpha = box.home_skill()
                box.write_transcript(build(alpha))

                # Act
                self.stop(box)

                # Assert
                records = box.usage_for(SKILL)
                self.assertEqual(len(records), 1, box.usage_records())
                record = records[0]
                self.assertIs(record["has_signals"], False)
                self.assertEqual(record["cwd"], str(box.workdir))
                self.assertRegex(
                    record["timestamp"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
                )

    def test_usage_lines_are_valid_json(self) -> None:
        """usage.jsonl の各行は、それぞれ 1 つの JSON オブジェクトとして読める。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        beta = box.home_skill(OTHER_SKILL)
        box.write_transcript(
            [
                human(FIRST_REQUEST),
                *via_tool(alpha),
                *via_tool(beta),
                human(NEUTRAL_REPLY),
            ]
        )

        # Act
        self.stop(box)

        # Assert
        lines = box.usage_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2, lines)
        for line in lines:
            self.assertIsInstance(json.loads(line), dict, line)


class TestRepeatedStop(SkillFeedbackTestBase):
    """同じセッションで Stop が何度走っても、usage はセッション×スキルにつき 1 件にする。"""

    def test_usage_once_per_session_without_signals(self) -> None:
        """不満シグナルが無いまま同じセッションで Stop が 3 回走っても、usage.jsonl の記録は 1 件。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha)])

        # Act
        self.stop(box)
        box.append_transcript([assistant_text("進めます"), human(NEUTRAL_REPLY)])
        self.stop(box)
        box.append_transcript([assistant_text("完了"), human(LAST_MESSAGE)])
        self.stop(box)

        # Assert
        self.assertEqual(len(box.usage_for(SKILL)), 1, box.usage_records())

    def test_usage_once_per_session_when_signal_appears_later(self) -> None:
        """シグナルの無い Stop の後にシグナルのある Stop が走っても、usage.jsonl の記録は最初の Stop の has_signals: false の 1 件のまま更新しない。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha)])

        # Act
        self.stop(box)
        box.append_transcript([human(COMPLAINT)])
        self.stop(box)

        # Assert
        records = box.usage_for(SKILL)
        self.assertEqual(len(records), 1, box.usage_records())
        self.assertIs(records[0]["has_signals"], False)
        self.only_feedback(box, alpha)

    def test_usage_once_per_skill(self) -> None:
        """2 つのスキルを使ったセッションで Stop が 2 回走ると、usage.jsonl の記録はスキルごとに 1 件。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        beta = box.home_skill(OTHER_SKILL)
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha)])

        # Act
        self.stop(box)
        box.append_transcript([*via_tool(beta), human(NEUTRAL_REPLY)])
        self.stop(box)

        # Assert
        self.assertEqual(len(box.usage_for(SKILL)), 1, box.usage_records())
        self.assertEqual(len(box.usage_for(OTHER_SKILL)), 1, box.usage_records())

    def test_other_session_is_recorded_separately(self) -> None:
        """別のセッションの記録が既にあっても、同じスキルを使ったこのセッションは別に 1 件記録する。"""
        # Arrange: 別セッションが同じスキルを使った記録が既にある
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha)])
        self.stop(box, session_id=OTHER_SESSION_ID)
        previous_usage = box.usage_log.read_bytes()

        # Act
        self.stop(box)
        self.stop(box)

        # Assert
        self.assertTrue(box.usage_log.read_bytes().startswith(previous_usage))
        self.assertEqual(len(box.usage_for(SKILL)), 1, box.usage_records())
        self.assertEqual(
            len(box.usage_for(SKILL, OTHER_SESSION_ID)), 1, box.usage_records()
        )


class TestLaterComplaint(SkillFeedbackTestBase):
    """後の Stop で不満発言が加わったら、その時点で feedback ファイルを作る。"""

    def test_feedback_is_created_when_complaint_appears_later(self) -> None:
        """最初の Stop でシグナルが無く、後の Stop までに human の不満発言が加われば、その Stop で feedback ファイルを作る。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript(
            [human(FIRST_REQUEST), *via_tool(alpha), human(NEUTRAL_REPLY)]
        )
        self.stop(box)
        self.assert_no_feedback(box)

        # Act
        box.append_transcript([assistant_text("実装しました"), human(COMPLAINT)])
        self.stop(box)

        # Assert
        doc = self.only_feedback(box, alpha)
        self.assertEqual(doc.frontmatter.get("has_signals"), "true")
        self.assertIn(COMPLAINT, doc.signals)
        self.assert_mentions_no_non_human_text(doc)

    def test_at_most_one_feedback_per_session_and_skill(self) -> None:
        """不満発言のある Stop が何度走っても、同じセッション×スキルの feedback ファイルは合計 1 件まで。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha)])
        self.stop(box)
        box.append_transcript([human(COMPLAINT)])

        # Act
        self.stop(box)
        box.append_transcript(
            [assistant_text("直しました"), *via_tool(alpha), human(LATER_COMPLAINT)]
        )
        self.stop(box)
        self.stop(box)

        # Assert
        self.only_feedback(box, alpha)

    def test_feedback_of_other_session_is_kept(self) -> None:
        """同じ日に別セッションの feedback ファイルが手で置かれていても、それを書き換えずに別ファイルを作る。"""
        # Arrange: 手編集された別セッションのファイル（CRLF・末尾改行なし）
        box = self.new_box()
        alpha = box.home_skill()
        (alpha / "feedback").mkdir()
        existing = alpha / "feedback" / f"{utc_today()}-1.md"
        existing_bytes = (
            f"---\r\nskill: {SKILL}\r\nsession_id: {OTHER_SESSION_ID}\r\n"
            "has_signals: true\r\n---\r\n\r\n手で書いたメモ"
        ).encode()
        existing.write_bytes(existing_bytes)
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha)])
        self.stop(box)

        # Act
        box.append_transcript([human(COMPLAINT)])
        self.stop(box)

        # Assert
        self.assertEqual(existing.read_bytes(), existing_bytes)
        doc = self.only_feedback(box, alpha)
        self.assertNotEqual(doc.path, existing)
        self.assertIn(COMPLAINT, doc.signals)


class TestPostSkillResponse(SkillFeedbackTestBase):
    """「Skill呼び出し後のユーザー応答」欄には、スキルを読み込んだ行より後で最初の human 発言を入れる。"""

    def test_first_human_message_after_base_directory_line(self) -> None:
        """Base directory 行と human の発言の間に本人以外の行が何行あっても、それらを飛ばして最初の human 発言を入れる。"""
        many_lines: list[Line] = []
        for index in range(6):
            many_lines += [
                assistant_tool_use(f"Read{index}"),
                tool_result_blocks("NONHUMAN-TOOL-RESULT-BLOCKS"),
                tool_result_string("NONHUMAN-TOOL-RESULT-STRING"),
            ]
        many_lines += [
            skill_body("NONHUMAN-SKILL-BODY"),
            agent_message("NONHUMAN-AGENT-MESSAGE"),
            system_reminder("NONHUMAN-SYSTEM-REMINDER"),
            task_notification("NONHUMAN-TASK-NOTIFICATION"),
        ]
        cases: tuple[tuple[str, SkillLoader, list[Line]], ...] = (
            ("Skill ツール経由で間に行が無い", via_tool, []),
            (
                "Skill ツール経由でツール結果と system-reminder が 1 行ずつある",
                via_tool,
                [
                    tool_result_blocks("NONHUMAN-TOOL-RESULT-BLOCKS"),
                    system_reminder("NONHUMAN-SYSTEM-REMINDER"),
                ],
            ),
            (
                f"Skill ツール経由で本人以外の行が {len(many_lines)} 行ある",
                via_tool,
                many_lines,
            ),
            ("スラッシュコマンド経由で間に行が無い", via_command, []),
            (
                f"スラッシュコマンド経由で本人以外の行が {len(many_lines)} 行ある",
                via_command,
                many_lines,
            ),
        )
        for label, load, between in cases:
            with self.subTest(label):
                # Arrange: 応答自体は不満を含まず、後の発言が feedback を作らせる
                box = self.new_box()
                alpha = box.home_skill()
                box.write_transcript(
                    [
                        human(FIRST_REQUEST),
                        *load(alpha),
                        *between,
                        human(NEUTRAL_REPLY),
                        assistant_text("実装しました"),
                        human(COMPLAINT),
                    ]
                )

                # Act
                self.stop(box)

                # Assert
                doc = self.only_feedback(box, alpha)
                self.assertIn(NEUTRAL_REPLY, doc.post_skill_response)
                self.assertNotIn(FIRST_REQUEST, doc.post_skill_response)
                self.assertNotIn(COMPLAINT, doc.post_skill_response)
                self.assertNotIn("<command-message>", doc.post_skill_response)
                self.assert_mentions_no_non_human_text(doc)

    def test_response_after_consecutive_loads_appears_once(self) -> None:
        """連続した 2 回のスキル読み込みの後に human の発言が 1 件あるとき、応答欄にその発言は 1 回だけ載る。"""
        cases: tuple[tuple[str, str, list[Line]], ...] = (
            ("同じスキルを 2 回読み込む", SKILL, []),
            ("別のスキルを続けて読み込む", OTHER_SKILL, []),
            (
                "読み込みごとにツール結果と system-reminder が挟まる",
                OTHER_SKILL,
                [
                    tool_result_blocks("NONHUMAN-TOOL-RESULT-BLOCKS"),
                    system_reminder("NONHUMAN-SYSTEM-REMINDER"),
                ],
            ),
        )
        for label, second_skill, after_each_load in cases:
            with self.subTest(label):
                # Arrange
                box = self.new_box()
                alpha = box.home_skill()
                second = box.home_skill(second_skill)
                box.write_transcript(
                    [
                        human(FIRST_REQUEST),
                        *via_tool(alpha),
                        *after_each_load,
                        *via_tool(second),
                        *after_each_load,
                        human(COMPLAINT),
                    ]
                )

                # Act
                self.stop(box)

                # Assert
                for skill_dir in sorted({alpha, second}):
                    doc = self.only_feedback(box, skill_dir)
                    self.assertEqual(
                        doc.post_skill_response.count(COMPLAINT),
                        1,
                        doc.post_skill_response,
                    )


class TestSubagentTranscripts(SkillFeedbackTestBase):
    """サブエージェントの transcript にも、本人の発言かどうかの判定を同じく適用する。"""

    def test_subagent_non_human_lines_are_not_signals(self) -> None:
        """サブエージェント transcript 内の、origin.kind が human でない user 行は不満シグナルにしない。"""
        cases = (
            ("スキルをメインで読み込む", True),
            ("スキルをサブエージェントで読み込む", False),
        )
        for label, load_in_main in cases:
            with self.subTest(label):
                # Arrange
                box = self.new_box()
                alpha = box.home_skill()
                main_load = via_tool(alpha) if load_in_main else []
                subagent_load = [] if load_in_main else via_tool(alpha)
                box.write_transcript(
                    [human(FIRST_REQUEST), *main_load, human(NEUTRAL_REPLY)]
                )
                box.write_subagent_transcript(
                    "agent-fixture",
                    [*all_non_human_lines(), *subagent_load, *all_non_human_lines()],
                )

                # Act
                self.stop(box)

                # Assert
                self.assert_no_feedback(box)
                self.assert_usage_recorded(box)

    def test_subagent_non_human_lines_do_not_appear_in_feedback(self) -> None:
        """メインに human の不満発言があっても、サブエージェント transcript の本人以外の行は feedback ファイルに入れない。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha), human(COMPLAINT)])
        box.write_subagent_transcript(
            "agent-fixture", [*all_non_human_lines(), *via_tool(alpha)]
        )

        # Act
        self.stop(box)

        # Assert
        doc = self.only_feedback(box, alpha)
        self.assertIn(COMPLAINT, doc.signals)
        self.assert_mentions_no_non_human_text(doc)

    def test_subagent_human_complaint_is_signal(self) -> None:
        """サブエージェント transcript 内でも、origin.kind が human の不満発言は不満シグナルにする。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), *via_tool(alpha)])
        box.write_subagent_transcript(
            "agent-fixture", [skill_body("NONHUMAN-SKILL-BODY"), human(COMPLAINT)]
        )

        # Act
        self.stop(box)

        # Assert
        doc = self.only_feedback(box, alpha)
        self.assertEqual(doc.frontmatter.get("has_signals"), "true")
        self.assertIn(COMPLAINT, doc.signals)


class TestUsedSkillsComeFromBaseDirectoryLines(SkillFeedbackTestBase):
    """使われたスキルは、isMeta の Base directory 行から決める。"""

    def test_skill_loaded_by_any_route_is_recorded(self) -> None:
        """メインとサブエージェントの transcript にある isMeta の Base directory 行のスキルを、Skill ツール経由かスラッシュコマンド経由かを問わず usage に記録する。"""
        cases: tuple[tuple[str, SkillLoader, bool], ...] = (
            ("メインで Skill ツール経由", via_tool, False),
            ("メインでスラッシュコマンド経由", via_command, False),
            ("サブエージェントで Skill ツール経由", via_tool, True),
        )
        for label, load, in_subagent in cases:
            with self.subTest(label):
                # Arrange
                box = self.new_box()
                alpha = box.home_skill()
                if in_subagent:
                    box.write_transcript([human(FIRST_REQUEST), human(NEUTRAL_REPLY)])
                    box.write_subagent_transcript(
                        "agent-fixture", [*load(alpha), assistant_text("完了")]
                    )
                else:
                    box.write_transcript(
                        [human(FIRST_REQUEST), *load(alpha), human(NEUTRAL_REPLY)]
                    )

                # Act
                self.stop(box)

                # Assert
                records = box.usage_for(SKILL)
                self.assertEqual(len(records), 1, box.usage_records())
                self.assertIs(records[0]["has_signals"], False)

    def test_skill_loaded_by_slash_command_gets_feedback(self) -> None:
        """スラッシュコマンドで読み込んだスキルにも、human の不満発言があれば feedback ファイルを作る。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript(
            [human(FIRST_REQUEST), *via_command(alpha), human(COMPLAINT)]
        )

        # Act
        self.stop(box)

        # Assert
        doc = self.only_feedback(box, alpha)
        self.assertIn(COMPLAINT, doc.signals)
        self.assert_usage_recorded(box)

    def test_preloaded_skill_in_subagent_is_recorded(self) -> None:
        """サブエージェント transcript にある、コマンド注記と Base directory の 2 ブロック形式の isMeta 行で読み込まれたスキルは、usage に記録する。"""
        # Arrange: サブエージェント定義の skills: による事前読み込み。Skill の tool_use は無い
        box = self.new_box()
        alpha = box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), human(NEUTRAL_REPLY)])
        box.write_subagent_transcript(
            "agent-fixture",
            [preloaded_skill_line(alpha), assistant_text("テストを書きます")],
        )

        # Act
        self.stop(box)

        # Assert
        records = box.usage_for(SKILL)
        self.assertEqual(len(records), 1, box.usage_records())
        self.assertIs(records[0]["has_signals"], False)
        self.assertEqual(box.recorded_skills(), {SKILL})

    def test_preloaded_skill_gets_feedback_in_its_directory(self) -> None:
        """サブエージェントで 2 ブロック形式の行により読み込まれたスキルは、本人の不満発言があれば <dir>/feedback/ に feedback を作る。"""
        # Arrange: <dir> は cwd とも HOME とも異なる入れ子の場所。HOME に同名の囮を置く
        box = self.new_box()
        nested = box.install_skill(
            box.skills_dir_of(box.workdir / "packages" / "web", SKILL)
        )
        box.home_skill()
        box.write_transcript([human(FIRST_REQUEST), human(COMPLAINT)])
        box.write_subagent_transcript("agent-fixture", [preloaded_skill_line(nested)])

        # Act
        self.stop(box)

        # Assert
        doc = self.only_feedback(box, nested)
        self.assertEqual(box.all_feedback_files(), [doc.path])
        self.assertIn(COMPLAINT, doc.signals)
        self.assert_usage_recorded(box)

    def test_base_directory_block_after_other_blocks(self) -> None:
        """Base directory 行が 2 つ目以降の text ブロックにあっても <dir> はそのブロックの 1 行目から取り、前のブロックの中身は <dir> にも応答欄にも入らない。"""
        cases: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("2 ブロックの 2 つ目（実在の形）", ()),
            (
                "3 ブロックの 3 つ目（実在しない形）",
                ("<system-reminder>PRELOAD-EXTRA-BLOCK</system-reminder>",),
            ),
        )
        for label, extra_blocks in cases:
            with self.subTest(label):
                # Arrange: 応答欄を観測できるよう、メインの transcript で読み込む
                box = self.new_box()
                alpha = box.project_skill()
                box.write_transcript(
                    [
                        human(FIRST_REQUEST),
                        preloaded_skill_line(alpha, extra_blocks),
                        assistant_text("読み込みました"),
                        human(COMPLAINT),
                    ]
                )

                # Act
                self.stop(box)

                # Assert
                self.assertEqual(box.recorded_skills(), {SKILL})
                doc = self.only_feedback(box, alpha)
                self.assertEqual(box.all_feedback_files(), [doc.path])
                self.assertIn(COMPLAINT, doc.post_skill_response)
                for leaked in (
                    "<command-message>",
                    "<skill-format>",
                    "PRELOAD-EXTRA-BLOCK",
                ):
                    self.assertNotIn(leaked, doc.text)
                self.assert_mentions_no_non_human_text(doc)

    def test_base_directory_text_inside_a_block_is_not_recorded(self) -> None:
        """isMeta の行でも、どの text ブロックも Base directory の文言で始まらず途中に含むだけのときは、そのスキルを記録しない。"""

        def mid_block(skill_dir: Path) -> str:
            return f"{BASE_DIRECTORY_PREFIX}{skill_dir}\n\n# {skill_dir.name}"

        cases: tuple[tuple[str, Callable[[Path], Line]], ...] = (
            (
                "1 ブロック目のコマンド注記の後の行にある",
                lambda path: meta_text_blocks(
                    [f"{preload_command_block(path.name)}\n{mid_block(path)}"]
                ),
            ),
            (
                "2 ブロック目の先頭以外にある",
                lambda path: meta_text_blocks(
                    [
                        preload_command_block(path.name),
                        f"引用: {mid_block(path)}",
                    ]
                ),
            ),
        )
        for label, build in cases:
            with self.subTest(label):
                # Arrange: 文言が指す場所は、記録の対象になりうる形の正しいスキル
                box = self.new_box()
                alpha = box.home_skill()
                gamma = box.home_skill(UNUSED_SKILL)
                box.write_transcript(
                    [
                        human(FIRST_REQUEST),
                        build(gamma),
                        *via_tool(alpha),
                        human(COMPLAINT),
                    ]
                )
                before = entry_names(gamma)

                # Act
                self.stop(box)

                # Assert
                self.assertEqual(box.recorded_skills(), {SKILL})
                self.only_feedback(box, alpha)
                self.assertEqual(entry_names(gamma), before)

    def test_skill_call_without_base_directory_is_not_recorded(self) -> None:
        """Base directory 行の無いスキルは、Skill の tool_use があり HOME 側や payload の cwd 側に同名の SKILL.md があっても記録しない。"""
        cases: tuple[tuple[str, Callable[[], list[Line]]], ...] = (
            ("Skill の tool_use だけ", lambda: [skill_tool_use(UNUSED_SKILL, "t1")]),
            (
                "Skill の tool_use と tool_result",
                lambda: [
                    skill_tool_use(UNUSED_SKILL, "t2"),
                    skill_launch_result(UNUSED_SKILL, "t2"),
                ],
            ),
        )
        for label, build in cases:
            with self.subTest(label):
                # Arrange: 同名の SKILL.md を HOME 側と cwd 側の両方に置く。
                # 正しく読み込んだスキルも同時に使い、フックが処理を進めたことを確かめる。
                box = self.new_box()
                alpha = box.home_skill()
                decoys = (box.home_skill(UNUSED_SKILL), box.project_skill(UNUSED_SKILL))
                box.write_transcript(
                    [human(FIRST_REQUEST), *build(), *via_tool(alpha), human(COMPLAINT)]
                )
                before = [entry_names(decoy) for decoy in decoys]

                # Act
                self.stop(box)

                # Assert
                self.assertEqual(box.recorded_skills(), {SKILL})
                self.only_feedback(box, alpha)
                self.assertEqual([entry_names(decoy) for decoy in decoys], before)

    def test_base_directory_text_outside_meta_lines_is_not_recorded(self) -> None:
        """Base directory の文言が isMeta でない行（human の発言・tool_result・assistant の本文）にあっても、そのスキルを記録しない。"""

        def mention(skill_dir: Path) -> str:
            return f"{BASE_DIRECTORY_PREFIX}{skill_dir}\n\n# {skill_dir.name}"

        cases: tuple[tuple[str, Callable[[Path], Line]], ...] = (
            ("human の発言に貼り付けた", lambda path: human(mention(path))),
            (
                "tool_result の本文（transcript を読んだ結果など）",
                lambda path: {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_read",
                                "content": [{"type": "text", "text": mention(path)}],
                            }
                        ],
                    },
                },
            ),
            ("assistant の本文", lambda path: assistant_text(mention(path))),
        )
        for label, build in cases:
            with self.subTest(label):
                # Arrange: 文言が指す場所は、記録の対象になりうる形の正しいスキル
                box = self.new_box()
                alpha = box.home_skill()
                gamma = box.home_skill(UNUSED_SKILL)
                box.write_transcript(
                    [
                        human(FIRST_REQUEST),
                        build(gamma),
                        *via_tool(alpha),
                        human(COMPLAINT),
                    ]
                )
                before = entry_names(gamma)

                # Act
                self.stop(box)

                # Assert
                self.assertEqual(box.recorded_skills(), {SKILL})
                self.only_feedback(box, alpha)
                self.assertEqual(entry_names(gamma), before)


SkillDirForm = Callable[[Sandbox], tuple[Path, Path]]


def _home_form(box: Sandbox) -> tuple[Path, Path]:
    return box.home_skill(), box.workdir


def _project_form(box: Sandbox) -> tuple[Path, Path]:
    return box.project_skill(), box.workdir


def _nested_form(box: Sandbox) -> tuple[Path, Path]:
    nested = box.skills_dir_of(box.workdir / "packages" / "web", SKILL)
    return box.install_skill(nested), box.workdir


def _spaced_project_form(box: Sandbox) -> tuple[Path, Path]:
    project = box.root / "My Projects" / "app"
    return box.project_skill(project=project), project


# 記録の対象になる <dir> の形。各要素は <dir> にスキルを置き、<dir> と payload の cwd を返す。
SKILL_DIR_FORMS: tuple[tuple[str, SkillDirForm], ...] = (
    ("HOME の ~/.claude/skills/<name>", _home_form),
    ("プロジェクトの .claude/skills/<name>", _project_form),
    ("プロジェクトのサブディレクトリに入れ子の .claude/skills/<name>", _nested_form),
    ("空白を含むプロジェクトの .claude/skills/<name>", _spaced_project_form),
)


class TestRecordedSkillDirectories(SkillFeedbackTestBase):
    """<dir> が .claude/skills/<name> の形で SKILL.md があるときだけ、<name> として記録する。"""

    def test_skill_directory_forms_are_recorded(self) -> None:
        """<dir> の末尾が /.claude/skills/<name> で <dir>/SKILL.md があるとき、<name> として usage に記録する。"""
        for label, form in SKILL_DIR_FORMS:
            with self.subTest(label):
                # Arrange: 読み込む <dir> にだけスキルを置く
                box = self.new_box()
                skill_dir, cwd = form(box)
                box.write_transcript(
                    [human(FIRST_REQUEST), *via_tool(skill_dir), human(NEUTRAL_REPLY)]
                )

                # Act
                self.stop(box, cwd=cwd)

                # Assert
                self.assertEqual(box.recorded_skills(), {SKILL})
                self.assert_usage_recorded(box)

    def test_feedback_is_created_in_base_directory(self) -> None:
        """feedback ファイルは、Base directory 行が指す <dir> の feedback/ に作り、他の場所には作らない。"""
        for index, (label, _) in enumerate(SKILL_DIR_FORMS):
            with self.subTest(label):
                # Arrange: すべての形に同名のスキルを置き、読み込んだ 1 つにだけ作ることを確かめる
                box = self.new_box()
                placed = [form(box) for _, form in SKILL_DIR_FORMS]
                skill_dir, cwd = placed[index]
                box.write_transcript(
                    [human(FIRST_REQUEST), *via_tool(skill_dir), human(COMPLAINT)]
                )

                # Act
                self.stop(box, cwd=cwd)

                # Assert
                doc = self.only_feedback(box, skill_dir)
                self.assertEqual(box.all_feedback_files(), [doc.path])

    def test_other_directories_are_not_recorded(self) -> None:
        """<dir> の末尾が /.claude/skills/<name> の形でないか <dir>/SKILL.md が無いときは、usage も feedback も記録しない。"""

        def plugin_cache(box: Sandbox) -> Path:
            return box.install_skill(
                box.home
                / ".claude"
                / "plugins"
                / "cache"
                / "market"
                / "sample-plugin"
                / "1.0.0"
                / "skills"
                / UNUSED_SKILL
            )

        def without_skill_md(box: Sandbox) -> Path:
            skill_dir = box.skills_dir_of(box.workdir, UNUSED_SKILL)
            skill_dir.mkdir(parents=True)
            (skill_dir / "README.md").write_text("not a skill\n", encoding="utf-8")
            return skill_dir

        def missing(box: Sandbox) -> Path:
            return box.skills_dir_of(box.root / "removed-project", UNUSED_SKILL)

        def skills_root_itself(box: Sandbox) -> Path:
            skills_root = box.workdir / "vendor" / ".claude" / "skills"
            skills_root.mkdir(parents=True)
            (skills_root / "SKILL.md").write_text("# stray\n", encoding="utf-8")
            return skills_root

        cases: tuple[tuple[str, Callable[[Sandbox], Path]], ...] = (
            ("plugin のキャッシュ（SKILL.md あり）", plugin_cache),
            ("SKILL.md の無い .claude/skills/<name>", without_skill_md),
            ("存在しないディレクトリ", missing),
            (
                "末尾が .claude/skills で <name> が無い（SKILL.md あり）",
                skills_root_itself,
            ),
        )
        for label, make_dir in cases:
            with self.subTest(label):
                # Arrange: 同名の SKILL.md を HOME 側に置き、場所の判定を Base directory 行に限る。
                # 正しく読み込んだスキルも同時に使い、フックが処理を進めたことを確かめる。
                box = self.new_box()
                alpha = box.home_skill()
                decoy = box.home_skill(UNUSED_SKILL)
                odd_dir = make_dir(box)
                box.write_transcript(
                    [
                        human(FIRST_REQUEST),
                        *via_tool(odd_dir, name=UNUSED_SKILL),
                        *via_tool(alpha),
                        human(COMPLAINT),
                    ]
                )
                odd_before = entry_names(odd_dir)
                decoy_before = entry_names(decoy)

                # Act
                self.stop(box)

                # Assert
                self.assertEqual(box.recorded_skills(), {SKILL})
                doc = self.only_feedback(box, alpha)
                self.assertEqual(box.all_feedback_files(), [doc.path])
                self.assertEqual(entry_names(odd_dir), odd_before)
                self.assertEqual(entry_names(decoy), decoy_before)


class TestCwdIndependence(SkillFeedbackTestBase):
    """Stop の間に cwd がどう変わっても、記録対象と保存先は変わらない。"""

    def test_cwd_changes_keep_target_and_location(self) -> None:
        """Stop の間に cwd がサブディレクトリ・同名スキルを持つ別プロジェクト・スキルの無いディレクトリへ変わっても、記録対象と保存先は変わらない。"""
        # 各ケースは (ラベル, スキルの場所, Stop ごとの cwd, 同名スキルを他の場所に置くか)。
        # 不満発言は最後の Stop の直前に加え、feedback が最後の cwd で作られるようにする。
        cases: tuple[tuple[str, str, tuple[str, ...], bool], ...] = (
            ("プロジェクト → サブディレクトリ", "project", ("project", "sub"), True),
            (
                "プロジェクト → 同名スキルを持つ別プロジェクト",
                "project",
                ("project", "other"),
                True,
            ),
            (
                "プロジェクト → スキルの無いディレクトリ",
                "project",
                ("project", "plain"),
                True,
            ),
            (
                "プロジェクトにだけあるスキルを、最初からサブディレクトリで",
                "project",
                ("sub",),
                False,
            ),
            (
                "プロジェクトにだけあるスキルを、サブディレクトリ → スキルの無いディレクトリで",
                "project",
                ("sub", "plain"),
                False,
            ),
            (
                "HOME のスキルを、同名スキルを持つプロジェクト → 別プロジェクトで",
                "home",
                ("project", "other"),
                True,
            ),
        )
        for label, location, cwd_keys, with_decoys in cases:
            with self.subTest(label):
                # Arrange
                box = self.new_box()
                other_project = box.root / "other-project"
                cwds = {
                    "project": box.workdir,
                    "sub": box.workdir / "src" / "sub",
                    "other": other_project,
                    "plain": box.root / "plain",
                }
                for directory in cwds.values():
                    directory.mkdir(parents=True, exist_ok=True)
                skill_dir = (
                    box.project_skill() if location == "project" else box.home_skill()
                )
                if with_decoys:
                    box.project_skill(project=other_project)
                    if location == "project":
                        box.home_skill()
                    else:
                        box.project_skill()
                box.write_transcript([human(FIRST_REQUEST), *via_tool(skill_dir)])

                # Act
                for key in cwd_keys[:-1]:
                    self.stop(box, cwd=cwds[key])
                box.append_transcript([human(COMPLAINT)])
                self.stop(box, cwd=cwds[cwd_keys[-1]])

                # Assert
                records = box.usage_for(SKILL)
                self.assertEqual(len(records), 1, box.usage_records())
                self.assertEqual(records[0]["cwd"], str(cwds[cwd_keys[0]]))
                self.assertEqual(box.recorded_skills(), {SKILL})
                doc = self.only_feedback(box, skill_dir)
                self.assertEqual(box.all_feedback_files(), [doc.path])

    def test_cwd_skill_without_base_directory_is_not_recorded(self) -> None:
        """payload の cwd に .claude/skills/<name>/SKILL.md があっても、Base directory 行の無いスキルは記録しない。"""
        # Arrange
        box = self.new_box()
        alpha = box.home_skill()
        cwd_skill = box.project_skill(UNUSED_SKILL)
        box.write_transcript(
            [
                human(FIRST_REQUEST),
                skill_tool_use(UNUSED_SKILL, "toolu_cwd_only"),
                *via_tool(alpha),
                human(COMPLAINT),
            ]
        )
        before = entry_names(cwd_skill)

        # Act
        self.stop(box, cwd=box.workdir)

        # Assert
        self.assertEqual(box.recorded_skills(), {SKILL})
        self.only_feedback(box, alpha)
        self.assertEqual(entry_names(cwd_skill), before)


# ==========================================================================
# ハーネスの自己検査
# ==========================================================================


class TestHarness(unittest.TestCase):
    def test_non_human_fixtures_contain_complaint_words(self) -> None:
        """本人の発言ではない行の fixture は、どれも不満の語と識別用の目印を含む。"""
        for kind in NON_HUMAN_KINDS:
            with self.subTest(kind.label):
                serialized = json.dumps(kind.line(), ensure_ascii=False)
                self.assertIn(kind.marker, serialized)
                self.assertRegex(serialized, DISSATISFACTION_RE)
                self.assertNotEqual(kind.line().get("origin", {}).get("kind"), "human")
                self.assertEqual(kind.line()["type"], "user")

    def test_human_fixtures_match_only_when_complaining(self) -> None:
        """本人の発言の fixture（スラッシュコマンドの行を含む）は、不満のものだけが不満の語に一致する。"""
        neutral = (
            *NEUTRAL_TEXTS,
            *(slash_command(name)["message"]["content"] for name in FIXTURE_SKILLS),
        )
        for text in neutral:
            with self.subTest(text):
                self.assertIsNone(DISSATISFACTION_RE.search(text))
        for text in COMPLAINT_TEXTS:
            with self.subTest(text):
                self.assertIsNotNone(DISSATISFACTION_RE.search(text))
        for marker in NON_HUMAN_MARKERS:
            with self.subTest(marker):
                self.assertIsNone(DISSATISFACTION_RE.search(marker))

    def test_skill_loaders_follow_the_observed_shape(self) -> None:
        """スキル読み込みの fixture は、実在の transcript と同じ形の行を作る。"""
        skill_dir = Path("/sandbox/home/.claude/skills") / SKILL
        tool_lines = via_tool(skill_dir)
        call = tool_lines[0]["message"]["content"][0]
        base = tool_lines[-1]
        self.assertEqual((call["name"], call["input"]), ("Skill", {"skill": SKILL}))
        self.assertEqual(tool_lines[1]["message"]["content"][0]["type"], "tool_result")
        self.assertIs(base["isMeta"], True)
        self.assertEqual(base["sourceToolUseID"], call["id"])
        self.assertTrue(
            base["message"]["content"][0]["text"].startswith(
                f"{BASE_DIRECTORY_PREFIX}{skill_dir}\n"
            )
        )
        self.assertNotIn("origin", base)
        self.assertNotEqual(
            via_tool(skill_dir)[0]["message"]["content"][0]["id"], call["id"]
        )

        command_lines = via_command(skill_dir)
        self.assertEqual(command_lines[0]["origin"], {"kind": "human"})
        self.assertIs(command_lines[1]["isMeta"], True)
        self.assertNotIn("sourceToolUseID", command_lines[1])

        preloaded = preloaded_skill_line(skill_dir)
        blocks = preloaded["message"]["content"]
        self.assertEqual(preloaded["type"], "user")
        self.assertIs(preloaded["isMeta"], True)
        self.assertNotIn("sourceToolUseID", preloaded)
        self.assertNotIn("origin", preloaded)
        self.assertEqual([block["type"] for block in blocks], ["text", "text"])
        self.assertEqual(
            blocks[0]["text"],
            f"<command-message>{SKILL}</command-message>\n"
            f"<command-name>{SKILL}</command-name>\n"
            "<skill-format>true</skill-format>",
        )
        self.assertTrue(
            blocks[1]["text"].startswith(f"{BASE_DIRECTORY_PREFIX}{skill_dir}\n\n# ")
        )
        self.assertEqual(
            base_directories_in(json.dumps(preloaded, ensure_ascii=False)),
            [str(skill_dir)],
        )

    def test_base_directories_in_reads_paths_with_spaces(self) -> None:
        """隔離の確認に使う Base directory の抽出は、空白を含むパスも行の中から取り出す。"""
        lines = [
            base_directory_line("/tmp/x/My Projects/app/.claude/skills/a", "t1"),
            human("no directory here"),
            skill_body("M"),
        ]
        serialized = "".join(
            json.dumps(line, ensure_ascii=False) + "\n" for line in lines
        )
        self.assertEqual(
            base_directories_in(serialized),
            [
                "/tmp/x/My Projects/app/.claude/skills/a",
                f"{SANDBOX_ROOT}/plugins/cache/sample/skills/unused",
            ],
        )

    def test_sandbox_replaces_root_placeholder(self) -> None:
        """transcript を書き出すとき、fixture のパスの目印はケースの一時ツリーに置き換わる。"""
        with tempfile.TemporaryDirectory() as tmp:
            box = Sandbox(Path(tmp) / "case", Path(tmp) / "hook", Path(tmp) / "bin")
            box.write_transcript([skill_body("M")])
            text = box.transcript.read_text(encoding="utf-8")
            self.assertNotIn(SANDBOX_ROOT, text)
            self.assertEqual(
                base_directories_in(text),
                [f"{box.root}/plugins/cache/sample/skills/unused"],
            )

    def test_entry_names_detects_a_directory_that_did_not_exist_before(self) -> None:
        """実データの比較に使う一覧は、存在しなかったディレクトリの出現を検出する。"""
        with tempfile.TemporaryDirectory() as tmp:
            created = Path(tmp) / "skills" / "_tracker"
            before = entry_names(created)
            created.mkdir(parents=True)
            (created / "usage.jsonl").write_text("x", encoding="utf-8")
            self.assertIsNone(before)
            self.assertEqual(entry_names(created), [("usage.jsonl", stat.S_IFREG)])

    def test_all_feedback_files_finds_feedback_anywhere_in_the_tree(self) -> None:
        """feedback の収集は、ツリーのどこにある feedback ディレクトリのファイルも拾う。"""
        with tempfile.TemporaryDirectory() as tmp:
            box = Sandbox(Path(tmp) / "case", Path(tmp) / "hook", Path(tmp) / "bin")
            places = [
                box.home / ".claude" / "skills" / SKILL / "feedback" / "a.md",
                box.workdir / "x" / ".claude" / "skills" / SKILL / "feedback" / "b.md",
                box.root / "elsewhere" / "feedback" / "c.md",
            ]
            for path in places:
                path.parent.mkdir(parents=True)
                path.write_text("x", encoding="utf-8")
            (box.home / "not-feedback.md").write_text("x", encoding="utf-8")
            self.assertEqual(box.all_feedback_files(), sorted(places))

    def test_parse_feedback_reads_every_section(self) -> None:
        """feedback の読み取りは、フックが書く形式の各欄を取り出す。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-01-01-1.md"
            path.write_text(
                "---\nskill: s\nsession_id: x\nhas_signals: true\n---\n\n"
                "## 使用コンテキスト\ncwd: /p\n\n## ユーザータスク\n"
                "### 最初のリクエスト\nA\n\n### 最後のメッセージ\nB\n\n"
                "## 不満・やり直しシグナル\nC\n\n"
                "## Skill呼び出し後のユーザー応答\nD\n",
                encoding="utf-8",
            )
            doc = parse_feedback(path)
            self.assertEqual(doc.frontmatter["has_signals"], "true")
            self.assertEqual(doc.frontmatter["session_id"], "x")
            self.assertEqual(doc.first_request.strip(), "A")
            self.assertEqual(doc.last_message.strip(), "B")
            self.assertEqual(doc.signals.strip(), "C")
            self.assertEqual(doc.post_skill_response.strip(), "D")

    def test_frontmatter_session_id_reads_crlf_files(self) -> None:
        """feedback の session_id は、CRLF の手編集ファイルからも読み取れる。"""
        with tempfile.TemporaryDirectory() as tmp:
            crlf = Path(tmp) / "crlf.md"
            crlf.write_bytes(b"---\r\nskill: s\r\nsession_id: abc\r\n---\r\nbody")
            plain = Path(tmp) / "plain.md"
            plain.write_bytes(b"no front matter\nsession_id: abc\n")
            self.assertEqual(frontmatter_session_id(crlf), "abc")
            self.assertIsNone(frontmatter_session_id(plain))

    @unittest.skipUnless(JQ_PATH, "a working jq is not available")
    def test_hook_environment_runs_bash_and_jq(self) -> None:
        """テストが作る PATH と HOME の中で、bash と jq が起動し、HOME が伝わる。"""
        with tempfile.TemporaryDirectory(prefix="hook-stop-skill-feedback-") as tmp:
            root = Path(tmp).resolve()
            abort_if_unsafe_temp_root(root)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            assert JQ_PATH is not None
            (bin_dir / "jq").symlink_to(JQ_PATH)
            box = Sandbox(root / "case", root / "hook", bin_dir)
            probe = root / "probe.sh"
            probe.write_text(
                '#!/usr/bin/env bash\nprintf \'{"home":"%s"}\' "$HOME" | jq -r .home\n',
                encoding="utf-8",
            )
            probe.chmod(0o755)
            result = subprocess.run(
                [str(probe)],
                env=box.env(),
                cwd=str(box.workdir),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, f"{box.home}\n")
            self.assertEqual(result.stderr, "")

    def test_hook_under_test_exists(self) -> None:
        """検査対象のフック本体が存在し、実行できる。"""
        self.assertTrue(HOOK_UNDER_TEST.is_file(), HOOK_UNDER_TEST)
        self.assertTrue(os.access(HOOK_UNDER_TEST, os.X_OK), HOOK_UNDER_TEST)


if __name__ == "__main__":
    unittest.main()
