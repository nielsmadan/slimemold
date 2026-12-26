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
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import BinaryIO, Protocol

from slimemold import terminal
from slimemold.bindings import binding_store
from slimemold.events import printable
from slimemold.self_exit import processes

CHUNK_BYTES = 1024 * 1024
NOTE_CHARS = 200
COPY_NAME = "transcript.jsonl"


class Reason(Enum):
    NOT_RUNNING = "the agent has no live session"
    NOT_CLAUDE = "the agent is not running on Claude Code"
    NOT_PI = "the agent is not running on Pi"
    UNVERIFIED = "the live session could not be verified"
    REPORTER_PROBLEMS = (
        "hooklinesinker reported problems, so the session cannot be verified; "
        "try again shortly, and if they stay, look at the reporter"
    )
    TRANSCRIPT_PATH = "the session has no usable transcript in the harness home"
    DESTINATION = (
        "the copy needs a writable directory outside every harness home, "
        "with permission bits that keep other users from replacing it"
    )
    UNREADABLE_ROW = "the transcript has a complete line that is not a JSON object"
    BROKEN_CHAIN = "the transcript has a broken entry chain"
    NO_COMPLETED_TURN = "the session has no completed turn yet"
    UNANSWERED_TOOL_CALL = "a tool call before the last completed turn has no result"
    TOO_LARGE = "the transcript is too large to copy"
    TRANSCRIPT_CHANGED = "the transcript was replaced or rewritten while it was copied"
    SESSION_CHANGED = (
        "the session changed, or could not be verified again, while its transcript was copied"
    )
    COPY_FAILED = "the transcript could not be copied"


class Refused(Exception):
    def __init__(
        self, reason: Reason, note: str | None = None, *, message: str | None = None
    ) -> None:
        text = reason.value if message is None else message
        super().__init__(text if note is None else f"{text}. First: {note}")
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
    transcript: Path | None


@dataclass(frozen=True)
class Cut:
    size: int
    sha256: str
    through: str | None = None


class Tracker(Protocol):
    def follow(self, row: terminal.Record, size: int, sha256: Callable[[], str]) -> None: ...
    def cut(self) -> Cut: ...


@dataclass(frozen=True)
class Harness:
    name: str
    wrong_harness: Reason
    transcript_message: str
    require_transcript_path: bool
    max_bytes: int
    locate_transcript: Callable[[Live, Path], Path]
    tracker: Callable[[Live], Tracker]


def live_session(agent: str, env: Mapping[str, str], run: terminal.Run, harness: Harness) -> Live:
    try:
        bound = terminal.bound_sessions(binding_store(env))
    except (OSError, ValueError, sqlite3.Error):
        raise Refused(Reason.UNVERIFIED) from None
    binding = bound.get(agent)
    if binding is None:
        raise Refused(Reason.NOT_RUNNING)
    if binding.harness != harness.name:
        raise Refused(harness.wrong_harness)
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
    raw_path = terminal.part(record, "session").get("transcriptPath")
    if raw_path is None:
        if harness.require_transcript_path:
            raise Refused(Reason.TRANSCRIPT_PATH, message=harness.transcript_message)
        transcript: Path | None = None
    elif isinstance(raw_path, str) and raw_path:
        transcript = Path(raw_path)
    else:
        raise Refused(Reason.TRANSCRIPT_PATH, message=harness.transcript_message)
    return Live(session_id, identity, transcript)


def require_same_session(
    agent: str, env: Mapping[str, str], run: terminal.Run, before: Live, harness: Harness
) -> None:
    try:
        now = live_session(agent, env, run, harness)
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


def copy_through_cut(source: BinaryIO, out: BinaryIO, tracker: Tracker, max_bytes: int) -> Cut:
    digest = hashlib.sha256()
    size = 0
    while line := source.readline(max_bytes + 1):
        if len(line) > max_bytes:
            raise Refused(Reason.TOO_LARGE)
        if not line.endswith(b"\n"):
            break
        if (row := parsed(line)) is None:
            raise Refused(Reason.UNREADABLE_ROW)
        size += len(line)
        if size <= max_bytes:
            out.write(line)
            digest.update(line)
        tracker.follow(row, size, digest.hexdigest)
    cut = tracker.cut()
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


def seal(source: BinaryIO, copy: Path, tracker: Tracker, max_bytes: int) -> Cut:
    fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        cut = copy_through_cut(source, out, tracker, max_bytes)
        os.fchmod(out.fileno(), 0o400)
    return cut


# `homes` is every harness home: the transcript must be in homes[harness.name], `parent` in none.
def capture(  # noqa: PLR0913
    agent: str,
    parent: Path,
    homes: Mapping[str, Path],
    harness: Harness,
    *,
    env: Mapping[str, str],
    run: terminal.Run,
    allow: Callable[[str, Path], None],
) -> Capture:
    live = live_session(agent, env, run, harness)
    spot = destination(parent, homes.values())
    path = harness.locate_transcript(live, homes[harness.name])
    allow(live.session_id, path)
    try:
        source = open_regular(path)
    except OSError:
        raise Refused(Reason.TRANSCRIPT_PATH, message=harness.transcript_message) from None
    with source:
        opened = os.fstat(source.fileno())
        try:
            copy = Path(tempfile.mkdtemp(prefix="slimemold-fork-", dir=spot)) / COPY_NAME
        except OSError:
            raise Refused(Reason.DESTINATION) from None
        try:
            try:
                drop_inherited_access(copy.parent)
                cut = seal(source, copy, harness.tracker(live), harness.max_bytes)
            except (OSError, subprocess.SubprocessError):
                raise Refused(Reason.COPY_FAILED) from None
            if not still_holds(path, opened, source.tell(), cut):
                raise Refused(Reason.TRANSCRIPT_CHANGED)
            require_same_session(agent, env, run, live, harness)
        except BaseException:
            remove(copy)
            raise
    return Capture(live.session_id, copy, cut.sha256, cut.size, cut.through)


def discard(captured: Capture) -> None:
    remove(captured.path)
