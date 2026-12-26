import os
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from slimemold.sessions import session_capture, terminal
from slimemold.sessions.session_capture import (
    Capture,
    Cut,
    Ended,
    Harness,
    Live,
    Locate,
    Reason,
    Refused,
    inside,
)

MAX_BYTES = 128 * 1024 * 1024
SESSION_VERSION = 3
TRANSCRIPT_MESSAGE = "the session has no usable transcript in the Pi home"


def valid_header(row: terminal.Record, session_id: str) -> bool:
    return (
        row.get("type") == "session"
        and type(row.get("version")) is int
        and row.get("version") == SESSION_VERSION
        and row.get("id") == session_id
    )


def answers(message: terminal.Record) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(text := block.get("text"), str)
        and bool(text.strip())
        for block in content
    )


@dataclass(frozen=True)
class Node:
    order: int
    parent: str | None
    damaged: bool


@dataclass
class Turns:
    session_id: str
    header_seen: bool = False
    order: int = 0
    nodes: dict[str, Node] = field(default_factory=dict)
    cuts: dict[str, Cut] = field(default_factory=dict)
    leaf: str | None = None
    leaf_damaged: bool = False
    duplicate_id: bool = False

    def follow(self, row: terminal.Record, size: int, sha256: Callable[[], str]) -> None:
        if not self.header_seen:
            if not valid_header(row, self.session_id):
                raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
            self.header_seen = True
            return
        entry_id = row.get("id")
        if not isinstance(entry_id, str) or not entry_id:
            self.leaf = None
            self.leaf_damaged = True
            return
        if entry_id in self.nodes:
            self.duplicate_id = True
            return
        raw_parent = row.get("parentId")
        valid_parent = "parentId" in row and (
            raw_parent is None or (isinstance(raw_parent, str) and bool(raw_parent))
        )
        damaged = not valid_parent or row.get("type") == "session"
        parent = raw_parent if isinstance(raw_parent, str) and not damaged else None
        self.order += 1
        self.nodes[entry_id] = Node(self.order, parent, damaged)
        self.leaf = entry_id
        self.leaf_damaged = False
        if damaged or row.get("type") != "message":
            return
        message = terminal.part(row, "message")
        if (
            message.get("role") == "assistant"
            and message.get("stopReason") == "stop"
            and answers(message)
        ):
            through = terminal.text(row, "timestamp")
            self.cuts[entry_id] = Cut(size, sha256(), through)

    def cut(self) -> Cut:
        if not self.header_seen:
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        if self.duplicate_id or self.leaf_damaged:
            raise Refused(Reason.BROKEN_CHAIN)
        current = self.leaf
        chosen: Cut | None = None
        while current is not None:
            node = self.nodes.get(current)
            if node is None or node.damaged:
                raise Refused(Reason.BROKEN_CHAIN)
            if chosen is None:
                chosen = self.cuts.get(current)
            parent = node.parent
            if parent is not None:
                parent_node = self.nodes.get(parent)
                if parent_node is None or parent_node.order >= node.order:
                    raise Refused(Reason.BROKEN_CHAIN)
            current = parent
        if chosen is None:
            raise Refused(Reason.NO_COMPLETED_TURN)
        if chosen.size > MAX_BYTES:
            raise Refused(Reason.TOO_LARGE)
        return chosen


def locate_in_home(candidate: Path, home_real: Path) -> Path:
    raw = str(candidate)
    if (
        "\x00" in raw
        or not candidate.is_absolute()
        or candidate.name in ("", ".", "..")
        or ".." in candidate.parts
    ):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    os.fsencode(raw)
    try:
        info = os.lstat(candidate)
    except FileNotFoundError:
        ancestor = candidate.parent
        while True:
            try:
                os.lstat(ancestor)
                break
            except FileNotFoundError:
                if ancestor == ancestor.parent:
                    raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
                ancestor = ancestor.parent
        ancestor_real = ancestor.resolve(strict=True)
        if ancestor_real.is_dir() and inside(ancestor_real, home_real):
            raise Refused(Reason.NO_COMPLETED_TURN) from None
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    if not stat.S_ISREG(info.st_mode):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    parent_real = candidate.parent.resolve(strict=True)
    if not inside(parent_real, home_real):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    return parent_real / candidate.name


def find_in_sessions(sessions: Path, suffix: str) -> Path | None:
    found: Path | None = None
    pending = [sessions]
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.name.endswith(suffix):
                    if found is not None:
                        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
                    found = Path(entry.path)
    return found


def transcript_path(live: Live, home: Path) -> Path:
    try:
        home_real = home.resolve(strict=True)
        if not home_real.is_dir():
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        if live.transcript is not None:
            return locate_in_home(live.transcript, home_real)
        if not live.session_id or "/" in live.session_id or "\x00" in live.session_id:
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        sessions_raw = home_real / "sessions"
        try:
            os.lstat(sessions_raw)
        except FileNotFoundError:
            raise Refused(Reason.NO_COMPLETED_TURN) from None
        sessions = sessions_raw.resolve(strict=True)
        if not (sessions.is_dir() and inside(sessions, home_real)):
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        found = find_in_sessions(sessions, f"_{live.session_id}.jsonl")
        if found is None:
            raise Refused(Reason.NO_COMPLETED_TURN)
        return locate_in_home(found, home_real)
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None


def ended_transcript_path(ended: Ended, locate: Locate) -> Path:
    if not ended.session_id or "/" in ended.session_id or "\x00" in ended.session_id:
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    try:
        home_real: Path | None = ended.home.resolve(strict=True)
    except FileNotFoundError:
        home_real = None
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    if home_real is not None:
        if not home_real.is_dir():
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        sessions_raw = home_real / "sessions"
        try:
            os.lstat(sessions_raw)
        except FileNotFoundError:
            found = None
        else:
            try:
                sessions = sessions_raw.resolve(strict=True)
                if not (sessions.is_dir() and inside(sessions, home_real)):
                    raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
                found = find_in_sessions(sessions, f"_{ended.session_id}.jsonl")
                if found is not None:
                    return locate_in_home(found, home_real)
            except (OSError, ValueError):
                raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    return session_capture.located_single(
        locate("pi", ended.session_id, ended.home), TRANSCRIPT_MESSAGE
    )


def capture(  # noqa: PLR0913
    agent: str,
    parent: Path,
    homes: Mapping[str, Path],
    *,
    env: Mapping[str, str],
    run: terminal.Run,
    allow: Callable[[str, Path], None],
) -> Capture:
    harness = Harness(
        name="pi",
        wrong_harness=Reason.NOT_PI,
        transcript_message=TRANSCRIPT_MESSAGE,
        require_transcript_path=False,
        max_bytes=MAX_BYTES,
        locate_transcript=transcript_path,
        tracker=lambda live: Turns(live.session_id),
    )
    return session_capture.capture(agent, parent, homes, harness, env=env, run=run, allow=allow)


def capture_ended(  # noqa: PLR0913
    ended: Ended,
    parent: Path,
    homes: Iterable[Path],
    *,
    env: Mapping[str, str],
    allow: Callable[[str, Path], None],
    locate: Locate,
) -> Capture:
    harness = session_capture.single_ended(
        name="pi",
        transcript_message=TRANSCRIPT_MESSAGE,
        max_bytes=MAX_BYTES,
        locate_transcript=ended_transcript_path,
        tracker=lambda item: Turns(item.session_id),
    )
    return session_capture.capture_ended(
        ended, parent, homes, harness, env=env, allow=allow, locate=locate
    )
