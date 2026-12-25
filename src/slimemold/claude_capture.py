import hashlib
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import BinaryIO

from slimemold import terminal
from slimemold.bindings import binding_store
from slimemold.events import printable
from slimemold.self_exit import processes

MAX_BYTES = 128 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024
NOTE_CHARS = 200
COPY_NAME = "transcript.jsonl"
THINKING = ("thinking", "redacted_thinking")


class Reason(Enum):
    NOT_RUNNING = "the agent has no live session"
    NOT_CLAUDE = "the agent is not running on Claude Code"
    UNVERIFIED = "the live session could not be verified"
    REPORTER_PROBLEMS = (
        "hooklinesinker reported problems, so the session cannot be verified; "
        "try again shortly, and if they stay, look at the reporter"
    )
    TRANSCRIPT_PATH = "the session has no usable transcript in the Claude home"
    DESTINATION = (
        "the copy needs a writable directory outside every harness home, "
        "with permission bits that keep other users from replacing it"
    )
    UNREADABLE_ROW = "the transcript has a complete line that is not a JSON object"
    NO_COMPLETED_TURN = "the session has no completed turn yet"
    UNANSWERED_TOOL_CALL = "a tool call before the last completed turn has no result"
    TOO_LARGE = "the transcript is too large to copy"
    TRANSCRIPT_CHANGED = "the transcript was replaced or rewritten while it was copied"
    SESSION_CHANGED = (
        "the session changed, or could not be verified again, while its transcript was copied"
    )
    COPY_FAILED = "the transcript could not be copied"


class Refused(Exception):
    def __init__(self, reason: Reason, note: str | None = None) -> None:
        super().__init__(reason.value if note is None else f"{reason.value}. First: {note}")
        self.reason = reason


@dataclass(frozen=True)
class Capture:
    session_id: str
    path: Path
    sha256: str
    size: int
    through: str | None = None


@dataclass(frozen=True)
class Live:
    session_id: str
    process: tuple[int, datetime]
    transcript: Path


@dataclass(frozen=True)
class Cut:
    size: int
    sha256: str
    unanswered: bool
    through: str | None = None


def live_session(agent: str, env: Mapping[str, str], run: terminal.Run) -> Live:
    try:
        bound = terminal.bound_sessions(binding_store(env))
    except (OSError, ValueError, sqlite3.Error):
        raise Refused(Reason.UNVERIFIED) from None
    binding = bound.get(agent)
    if binding is None:
        raise Refused(Reason.NOT_RUNNING)
    if binding.harness != "claude":
        raise Refused(Reason.NOT_CLAUDE)
    found, problems, answered = terminal.reporter_answer(run)
    try:
        table = processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused(Reason.UNVERIFIED) from None
    if terminal.process_ended(binding, table, os.getpid()):
        raise Refused(Reason.NOT_RUNNING)
    if problems:
        reason = Reason.REPORTER_PROBLEMS if answered else Reason.UNVERIFIED
        raise Refused(reason, printable(problems[0])[:NOTE_CHARS])
    record = terminal.verified_record(binding, bound, table, found, socket.gethostname())
    session_id, identity = binding.session_id, terminal.process_identity(binding)
    if record is None or session_id is None or identity is None:
        raise Refused(Reason.UNVERIFIED)
    transcript = terminal.text(terminal.part(record, "session"), "transcriptPath")
    if transcript is None:
        raise Refused(Reason.TRANSCRIPT_PATH)
    return Live(session_id, identity, Path(transcript))


def require_same_session(
    agent: str, env: Mapping[str, str], run: terminal.Run, before: Live
) -> None:
    try:
        now = live_session(agent, env, run)
    except Refused as exc:
        if exc.reason == Reason.REPORTER_PROBLEMS:
            raise
        raise Refused(Reason.SESSION_CHANGED) from None
    if now != before:
        raise Refused(Reason.SESSION_CHANGED)


def inside(path: Path, root: Path) -> bool:
    return root.is_dir() and any(place.samefile(root) for place in (path, *path.parents))


def replaceable(folder: Path) -> bool:
    mode = folder.stat().st_mode
    return bool(mode & (stat.S_IWGRP | stat.S_IWOTH)) and not mode & stat.S_ISVTX


def destination(parent: Path, homes: Iterable[Path]) -> Path:
    try:
        spot = parent.resolve(strict=True)
        others_write = spot.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        if (
            others_write
            or any(map(replaceable, spot.parents))
            or any(inside(spot, home) for home in homes)
        ):
            raise Refused(Reason.DESTINATION)
    except (OSError, ValueError):
        raise Refused(Reason.DESTINATION) from None
    return spot


def transcript_file(live: Live, home: Path) -> tuple[Path, BinaryIO]:
    name = f"{live.session_id}.jsonl"
    reported = live.transcript
    try:
        path = reported.resolve(strict=True)
        if not (
            reported.is_absolute() and reported.name == name == path.name and inside(path, home)
        ):
            raise Refused(Reason.TRANSCRIPT_PATH)
        source = open_regular(path)
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH) from None
    return path, source


def open_regular(path: Path) -> BinaryIO:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a regular file")
    return os.fdopen(fd, "rb")


def parsed(line: bytes) -> dict[str, object] | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return row if isinstance(row, dict) else None


def block_ids(message: terminal.Record, kind: str, key: str) -> set[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return set()
    return {
        value
        for block in content
        if isinstance(block, dict)
        and block.get("type") == kind
        and isinstance(value := block.get(key), str)
    }


# A final message is often a thinking row, then its answer, both already marked end_turn.
def answers(message: terminal.Record) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") not in THINKING for block in content
    )


@dataclass
class Turns:
    ends: dict[str, Cut] = field(default_factory=dict)
    calls: set[str] = field(default_factory=set)

    def follow(self, row: terminal.Record, size: int, sha256: Callable[[], str]) -> None:
        if row.get("isSidechain") is True:
            return
        message = terminal.part(row, "message")
        match row.get("type"):
            case "user":
                self.calls -= block_ids(message, "tool_result", "tool_use_id")
            case "assistant":
                self.calls |= block_ids(message, "tool_use", "id")
                if (turn := terminal.text(message, "id")) is None:
                    return
                # Re-inserting keeps the dict ordered by where each message ends.
                self.ends.pop(turn, None)
                if message.get("stop_reason") == "end_turn" and answers(message):
                    through = terminal.text(row, "timestamp")
                    self.ends[turn] = Cut(size, sha256(), bool(self.calls), through)

    def cut(self) -> Cut:
        if not self.ends:
            raise Refused(Reason.NO_COMPLETED_TURN)
        last = next(reversed(self.ends.values()))
        if last.size > MAX_BYTES:
            raise Refused(Reason.TOO_LARGE)
        if last.unanswered:
            raise Refused(Reason.UNANSWERED_TOOL_CALL)
        return last


def copy_through_cut(source: BinaryIO, out: BinaryIO) -> Cut:
    turns = Turns()
    digest = hashlib.sha256()
    size = 0
    while line := source.readline(MAX_BYTES + 1):
        if len(line) > MAX_BYTES:
            raise Refused(Reason.TOO_LARGE)
        if not line.endswith(b"\n"):
            break
        if (row := parsed(line)) is None:
            raise Refused(Reason.UNREADABLE_ROW)
        size += len(line)
        if size <= MAX_BYTES:
            out.write(line)
            digest.update(line)
        turns.follow(row, size, digest.hexdigest)
    cut = turns.cut()
    out.truncate(cut.size)
    return cut


def still_holds(path: Path, opened: os.stat_result, read: int, cut: Cut) -> bool:
    digest = hashlib.sha256()
    left = cut.size
    try:
        with open_regular(path) as again:
            now = os.fstat(again.fileno())
            while left and (chunk := again.read(min(CHUNK_BYTES, left))):
                digest.update(chunk)
                left -= len(chunk)
    except OSError:
        return False
    return (
        (now.st_dev, now.st_ino) == (opened.st_dev, opened.st_ino)
        and now.st_size >= max(read, opened.st_size)
        and digest.hexdigest() == cut.sha256
    )


def remove(copy: Path) -> None:
    copy.unlink(missing_ok=True)
    with suppress(FileNotFoundError):
        copy.parent.rmdir()


# macOS grants inherited ACL entries whatever the mode says.
def drop_inherited_access(folder: Path) -> None:
    if sys.platform == "darwin":
        subprocess.run(
            ["/bin/chmod", "-N", str(folder)], check=True, capture_output=True, timeout=10
        )


def seal(source: BinaryIO, copy: Path) -> Cut:
    fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        cut = copy_through_cut(source, out)
        os.fchmod(out.fileno(), 0o400)
    return cut


# `homes` is every harness home: the transcript must be in homes["claude"], `parent` in none.
def capture(
    agent: str,
    parent: Path,
    homes: Mapping[str, Path],
    *,
    env: Mapping[str, str],
    run: terminal.Run,
) -> Capture:
    live = live_session(agent, env, run)
    spot = destination(parent, homes.values())
    path, source = transcript_file(live, homes["claude"])
    with source:
        opened = os.fstat(source.fileno())
        try:
            copy = Path(tempfile.mkdtemp(prefix="slimemold-fork-", dir=spot)) / COPY_NAME
        except OSError:
            raise Refused(Reason.DESTINATION) from None
        try:
            try:
                drop_inherited_access(copy.parent)
                cut = seal(source, copy)
            except (OSError, subprocess.SubprocessError):
                raise Refused(Reason.COPY_FAILED) from None
            if not still_holds(path, opened, source.tell(), cut):
                raise Refused(Reason.TRANSCRIPT_CHANGED)
            require_same_session(agent, env, run, live)
        except BaseException:
            remove(copy)
            raise
    return Capture(live.session_id, copy, cut.sha256, cut.size, cut.through)


def discard(captured: Capture) -> None:
    remove(captured.path)
