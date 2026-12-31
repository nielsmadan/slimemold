import hashlib
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import BinaryIO, Protocol

from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import printable
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import processes
from slimemold.sessions import terminal

CHUNK_BYTES = 1024 * 1024
NOTE_CHARS = 200
COPY_NAME = "transcript.jsonl"


class Reason(Enum):
    NOT_RUNNING = "the agent has no live session"
    NOT_CLAUDE = "the agent is not running on Claude Code"
    NOT_PI = "the agent is not running on Pi"
    NOT_CODEX = "the agent is not running on Codex"
    COMPRESSED_PART = "a part of the conversation is compressed, which cannot be copied yet"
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


class ExcludedSession(Exception):
    pass


@dataclass(frozen=True)
class Capture:
    session_id: str
    path: Path
    sha256: str
    size: int
    through: str | None = None
    provider: str | None = None


@dataclass(frozen=True)
class Live:
    session_id: str
    process: tuple[int, datetime]
    transcript: Path | None


@dataclass(frozen=True)
class Ended:
    session_id: str
    home: Path
    pins: frozenset[Generation] = frozenset()


@dataclass(frozen=True)
class LocatedFile:
    path: Path
    place: str
    thread_id: str | None = None
    rollout_id: str | None = None


@dataclass(frozen=True)
class Located:
    state: str
    files: tuple[LocatedFile, ...] = ()
    archived_at: str | None = None


class Locate(Protocol):
    def __call__(
        self,
        source_agent: str,
        session_id: str,
        home: Path,
        /,
        *,
        exact_session: bool = True,
    ) -> Located | None: ...


@dataclass(frozen=True)
class Cut:
    size: int
    sha256: str
    through: str | None = None
    provider: str | None = None


class Tracker(Protocol):
    def follow(self, row: terminal.Record, size: int, sha256: Callable[[], str]) -> None: ...
    def cut(self) -> Cut: ...


class PartTracker(Protocol):
    def enter_part(self, index: int, *, final: bool) -> None: ...
    def follow(self, row: terminal.Record, size: int, sha256: Callable[[], str]) -> None: ...
    def cut(self) -> Cut: ...


@dataclass(frozen=True)
class SingleTracker:
    inner: Tracker

    def enter_part(self, index: int, *, final: bool) -> None:
        pass

    def follow(self, row: terminal.Record, size: int, sha256: Callable[[], str]) -> None:
        self.inner.follow(row, size, sha256)

    def cut(self) -> Cut:
        return self.inner.cut()


@dataclass(frozen=True)
class Part:
    path: Path
    opened: os.stat_result
    source: BinaryIO
    limit: int | None = None


@dataclass(frozen=True)
class CopiedPart:
    path: Path
    opened: os.stat_result
    read: int
    copied: int
    sha256: str
    prefix_only: bool = False


class SessionHarness(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def wrong_harness(self) -> Reason: ...
    @property
    def transcript_message(self) -> str: ...
    @property
    def require_transcript_path(self) -> bool: ...


@dataclass(frozen=True)
class Harness:
    name: str
    wrong_harness: Reason
    transcript_message: str
    require_transcript_path: bool
    max_bytes: int
    locate_transcript: Callable[[Live, Path], Path]
    tracker: Callable[[Live], Tracker]


@dataclass(frozen=True)
class MultiHarness[State]:
    name: str
    wrong_harness: Reason
    transcript_message: str
    require_transcript_path: bool
    max_bytes: int
    open_parts: Callable[
        [Live, Path, Mapping[str, str], Callable[[str, Path], None], ExitStack],
        tuple[Sequence[Part], State],
    ]
    tracker: Callable[[Live, State], PartTracker]
    verify_unchanged: Callable[[Live, Path, Mapping[str, str], State], None]


@dataclass(frozen=True)
class EndedHarness[State]:
    name: str
    transcript_message: str
    max_bytes: int
    open_parts: Callable[
        [Ended, Mapping[str, str], Callable[[str, Path], None], Locate, ExitStack],
        tuple[Sequence[Part], State],
    ]
    tracker: Callable[[Ended, State], PartTracker]
    verify_unchanged: Callable[[Ended, Mapping[str, str], State], None]


def single_ended(
    name: str,
    transcript_message: str,
    max_bytes: int,
    locate_transcript: Callable[[Ended, Locate], Path],
    tracker: Callable[[Ended], Tracker],
) -> EndedHarness[None]:
    def open_single(
        ended: Ended,
        _env: Mapping[str, str],
        allow: Callable[[str, Path], None],
        locate: Locate,
        stack: ExitStack,
    ) -> tuple[Sequence[Part], None]:
        path = locate_transcript(ended, locate)
        allow(ended.session_id, path)
        try:
            source = stack.enter_context(open_regular(path))
            opened = os.fstat(source.fileno())
        except OSError:
            raise Refused(Reason.TRANSCRIPT_PATH, message=transcript_message) from None
        return (Part(path, opened, source),), None

    return EndedHarness(
        name=name,
        transcript_message=transcript_message,
        max_bytes=max_bytes,
        open_parts=open_single,
        tracker=lambda ended, _state: SingleTracker(tracker(ended)),
        verify_unchanged=lambda _ended, _env, _state: None,
    )


def located_regular(path: Path, message: str) -> Path:
    raw = str(path)
    if (
        "\x00" in raw
        or not path.is_absolute()
        or path.name in ("", ".", "..")
        or ".." in path.parts
    ):
        raise Refused(Reason.TRANSCRIPT_PATH, message=message)
    if path.name.endswith(".zst"):
        raise Refused(Reason.COMPRESSED_PART)
    try:
        os.fsencode(raw)
        info = os.lstat(path)
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH, message=message) from None
    if not stat.S_ISREG(info.st_mode):
        raise Refused(Reason.TRANSCRIPT_PATH, message=message)
    return path


def located_single(located: Located | None, message: str) -> Path:
    if located is None:
        raise Refused(Reason.NO_COMPLETED_TURN)
    if located.state == "excluded":
        raise ExcludedSession
    if located.state not in ("live", "archived") or not located.files:
        raise Refused(Reason.NO_COMPLETED_TURN)
    if len(located.files) != 1:
        raise Refused(Reason.TRANSCRIPT_PATH, message=message)
    return located_regular(located.files[0].path, message)


def _as_multi(harness: Harness) -> MultiHarness[None]:
    def open_single(
        live: Live,
        home: Path,
        _env: Mapping[str, str],
        allow: Callable[[str, Path], None],
        stack: ExitStack,
    ) -> tuple[Sequence[Part], None]:
        path = harness.locate_transcript(live, home)
        allow(live.session_id, path)
        try:
            source = stack.enter_context(open_regular(path))
            opened = os.fstat(source.fileno())
        except OSError:
            raise Refused(Reason.TRANSCRIPT_PATH, message=harness.transcript_message) from None
        return (Part(path, opened, source),), None

    return MultiHarness(
        name=harness.name,
        wrong_harness=harness.wrong_harness,
        transcript_message=harness.transcript_message,
        require_transcript_path=harness.require_transcript_path,
        max_bytes=harness.max_bytes,
        open_parts=open_single,
        tracker=lambda live, _state: SingleTracker(harness.tracker(live)),
        verify_unchanged=lambda _live, _home, _env, _state: None,
    )


def live_session(
    agent: str, env: Mapping[str, str], run: terminal.Run, harness: SessionHarness
) -> Live:
    try:
        bound = terminal.bound_sessions(binding_store(env), retry=True)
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
    agent: str, env: Mapping[str, str], run: terminal.Run, before: Live, harness: SessionHarness
) -> None:
    try:
        now = live_session(agent, env, run, harness)
    except Refused as exc:
        if exc.reason == Reason.REPORTER_PROBLEMS:
            raise
        raise Refused(Reason.SESSION_CHANGED) from None
    if now != before:
        raise Refused(Reason.SESSION_CHANGED)


def require_still_ended(ended: Ended, env: Mapping[str, str], harness_name: str) -> None:
    try:
        table = processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused(Reason.SESSION_CHANGED) from None
    if any(pin.live(table) for pin in ended.pins):
        raise Refused(Reason.SESSION_CHANGED)
    store_path = binding_store(env)
    if os.path.lexists(store_path):
        try:
            _, bound = terminal.binding_snapshot(store_path, include_starting=True)
        except (OSError, ValueError, sqlite3.Error):
            raise Refused(Reason.SESSION_CHANGED) from None
        if any(
            binding.harness == harness_name
            and binding.session_id == ended.session_id
            and not terminal.process_ended(binding, table, os.getpid())
            for binding in bound.values()
        ):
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


def _copy_older_part(  # noqa: PLR0913
    part: Part,
    out: BinaryIO,
    *,
    tracker: PartTracker,
    total_digest: "hashlib._Hash",
    size: int,
    max_bytes: int,
) -> tuple[int, CopiedPart]:
    limit = part.limit
    if limit is None:
        raise Refused(Reason.BROKEN_CHAIN)
    if size + limit > max_bytes:
        raise Refused(Reason.TOO_LARGE)
    part.source.seek(0)
    part_digest = hashlib.sha256()
    remaining = limit
    while remaining > 0:
        line = part.source.readline(remaining)
        if not line or not line.endswith(b"\n"):
            raise Refused(Reason.BROKEN_CHAIN)
        if (row := parsed(line)) is None:
            raise Refused(Reason.UNREADABLE_ROW)
        remaining -= len(line)
        size += len(line)
        out.write(line)
        total_digest.update(line)
        part_digest.update(line)
        tracker.follow(row, size, total_digest.hexdigest)
    return size, CopiedPart(
        part.path, part.opened, limit, limit, part_digest.hexdigest(), prefix_only=True
    )


def _copy_final_part(  # noqa: PLR0913
    part: Part,
    out: BinaryIO,
    *,
    tracker: PartTracker,
    total_digest: "hashlib._Hash",
    part_start: int,
    max_bytes: int,
) -> tuple[Cut, CopiedPart]:
    part.source.seek(0)
    part_digest = hashlib.sha256()
    part_digests: dict[int, str] = {}
    size = part_start
    while line := part.source.readline(max_bytes + 1):
        if len(line) > max_bytes:
            raise Refused(Reason.TOO_LARGE)
        if not line.endswith(b"\n"):
            break
        if (row := parsed(line)) is None:
            raise Refused(Reason.UNREADABLE_ROW)
        size += len(line)
        if size <= max_bytes:
            out.write(line)
            total_digest.update(line)
            part_digest.update(line)

        def snapshot(at: int = size) -> str:
            if at <= max_bytes:
                part_digests[at] = part_digest.hexdigest()
            return total_digest.hexdigest()

        tracker.follow(row, size, snapshot)
    cut = tracker.cut()
    if cut.size > max_bytes:
        raise Refused(Reason.TOO_LARGE)
    if cut.size < part_start or cut.size not in part_digests:
        raise Refused(Reason.BROKEN_CHAIN)
    out.truncate(cut.size)
    copied = CopiedPart(
        part.path,
        part.opened,
        part.source.tell(),
        cut.size - part_start,
        part_digests[cut.size],
    )
    return cut, copied


def copy_through_cut(
    parts: Sequence[Part], out: BinaryIO, tracker: PartTracker, max_bytes: int
) -> tuple[Cut, list[CopiedPart]]:
    if not parts or parts[-1].limit is not None:
        raise Refused(Reason.BROKEN_CHAIN)
    total_digest = hashlib.sha256()
    size = 0
    copied: list[CopiedPart] = []
    last = len(parts) - 1
    for index, part in enumerate(parts[:-1]):
        tracker.enter_part(index, final=False)
        size, done = _copy_older_part(
            part, out, tracker=tracker, total_digest=total_digest, size=size, max_bytes=max_bytes
        )
        copied.append(done)
    tracker.enter_part(last, final=True)
    cut, final_done = _copy_final_part(
        parts[last],
        out,
        tracker=tracker,
        total_digest=total_digest,
        part_start=size,
        max_bytes=max_bytes,
    )
    copied.append(final_done)
    return cut, copied


def still_holds(item: CopiedPart, *, exact: bool = False) -> bool:
    digest = hashlib.sha256()
    left = item.copied
    try:
        with open_regular(item.path) as again:
            now = os.fstat(again.fileno())
            while left and (chunk := again.read(min(CHUNK_BYTES, left))):
                digest.update(chunk)
                left -= len(chunk)
    except OSError:
        return False
    if item.prefix_only:
        size_ok = now.st_size >= item.copied
    elif exact:
        size_ok = now.st_size == item.opened.st_size and now.st_mtime_ns == item.opened.st_mtime_ns
    else:
        size_ok = now.st_size >= max(item.read, item.opened.st_size)
    return (
        left == 0
        and (now.st_dev, now.st_ino) == (item.opened.st_dev, item.opened.st_ino)
        and size_ok
        and digest.hexdigest() == item.sha256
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


def seal(
    parts: Sequence[Part], copy: Path, tracker: PartTracker, max_bytes: int
) -> tuple[Cut, list[CopiedPart]]:
    fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        cut, copied = copy_through_cut(parts, out, tracker, max_bytes)
        os.fchmod(out.fileno(), 0o400)
    return cut, copied


# `homes` is every harness home: the transcript must be in homes[harness.name], `parent` in none.
def capture[State](  # noqa: PLR0913
    agent: str,
    parent: Path,
    homes: Mapping[str, Path],
    harness: Harness | MultiHarness[State],
    *,
    env: Mapping[str, str],
    run: terminal.Run,
    allow: Callable[[str, Path], None],
) -> Capture:
    if isinstance(harness, Harness):
        return _capture(agent, parent, homes, _as_multi(harness), env=env, run=run, allow=allow)
    return _capture(agent, parent, homes, harness, env=env, run=run, allow=allow)


def _capture[State](  # noqa: PLR0913
    agent: str,
    parent: Path,
    homes: Mapping[str, Path],
    harness: MultiHarness[State],
    *,
    env: Mapping[str, str],
    run: terminal.Run,
    allow: Callable[[str, Path], None],
) -> Capture:
    live = live_session(agent, env, run, harness)
    spot = destination(parent, homes.values())
    with ExitStack() as stack:
        parts, state = harness.open_parts(live, homes[harness.name], env, allow, stack)
        try:
            copy = Path(tempfile.mkdtemp(prefix="slimemold-fork-", dir=spot)) / COPY_NAME
        except OSError:
            raise Refused(Reason.DESTINATION) from None
        try:
            try:
                drop_inherited_access(copy.parent)
                cut, copied = seal(parts, copy, harness.tracker(live, state), harness.max_bytes)
            except (OSError, subprocess.SubprocessError):
                raise Refused(Reason.COPY_FAILED) from None
            if not all(still_holds(item) for item in copied):
                raise Refused(Reason.TRANSCRIPT_CHANGED)
            harness.verify_unchanged(live, homes[harness.name], env, state)
            require_same_session(agent, env, run, live, harness)
        except BaseException:
            remove(copy)
            raise
    return Capture(live.session_id, copy, cut.sha256, cut.size, cut.through, cut.provider)


def capture_ended[State](  # noqa: PLR0913
    ended: Ended,
    parent: Path,
    homes: Iterable[Path],
    harness: EndedHarness[State],
    *,
    env: Mapping[str, str],
    allow: Callable[[str, Path], None],
    locate: Locate,
) -> Capture:
    spot = destination(parent, homes)
    with ExitStack() as stack:
        parts, state = harness.open_parts(ended, env, allow, locate, stack)
        try:
            copy = Path(tempfile.mkdtemp(prefix="slimemold-fork-", dir=spot)) / COPY_NAME
        except OSError:
            raise Refused(Reason.DESTINATION) from None
        try:
            try:
                drop_inherited_access(copy.parent)
                cut, copied = seal(parts, copy, harness.tracker(ended, state), harness.max_bytes)
            except (OSError, subprocess.SubprocessError):
                raise Refused(Reason.COPY_FAILED) from None
            if not all(still_holds(item, exact=True) for item in copied):
                raise Refused(Reason.TRANSCRIPT_CHANGED)
            harness.verify_unchanged(ended, env, state)
            require_still_ended(ended, env, harness.name)
        except BaseException:
            remove(copy)
            raise
    return Capture(ended.session_id, copy, cut.sha256, cut.size, cut.through, cut.provider)


def discard(captured: Capture) -> None:
    remove(captured.path)
