import os
import re
import sqlite3
import stat
import tomllib
from collections.abc import Callable, Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from slimemold.sessions import session_capture, terminal
from slimemold.sessions.session_capture import (
    Capture,
    Cut,
    Live,
    MultiHarness,
    Part,
    Reason,
    Refused,
)

MAX_BYTES = 128 * 1024 * 1024
STATE_DB_VERSION = 5
STATE_DB = f"state_{STATE_DB_VERSION}.sqlite"
STATE_DB_NAME = re.compile(r"^state_(\d+)\.sqlite$")
ROLLOUT_DIRS = ("sessions", "archived_sessions")
ROLLOUT_NAME = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-"
    r"(?P<thread_id>[^_/]+?)(?:_(?P<rollout_id>[^_/]+))?\.jsonl(?P<zst>\.zst)?$"
)
EVENT_ALIASES = {"turn_started": "task_started", "turn_complete": "task_complete"}
CONVERSATION_ROWS = frozenset({"response_item", "compacted", "inter_agent_communication"})
TRANSCRIPT_MESSAGE = "the session has no usable transcript in the Codex home"
UNINITIALIZED_HOME_MESSAGE = (
    "the Codex home has no state_5.sqlite yet; start Codex in that home first"
)
MISSING_PROVIDER_MESSAGE = "the session has no model provider recorded in the Codex state database"
SQLITE_HOME_MESSAGE = (
    "Codex is configured to keep its database outside the Codex home "
    "(sqlite_home or CODEX_SQLITE_HOME)"
)
NEWER_DB_MESSAGE = (
    "the Codex home has a newer state database than this version of Slime Mold supports"
)
MIN_ROLLOUT_PARTS = 2


@dataclass(frozen=True)
class RolloutName:
    thread_id: str
    rollout_id: str
    compressed: bool


@dataclass(frozen=True)
class OpenedChain:
    current_path: Path
    thread_ids: tuple[str, ...]
    provider: str


def parse_rollout_name(name: str) -> RolloutName | None:
    match = ROLLOUT_NAME.fullmatch(name)
    if match is None:
        return None
    thread_id = match.group("thread_id")
    rollout_id = match.group("rollout_id") or thread_id
    if "\x00" in thread_id or "\x00" in rollout_id:
        return None
    return RolloutName(thread_id, rollout_id, match.group("zst") is not None)


def _has_sqlite_home(value: object) -> bool:
    if isinstance(value, dict):
        return "sqlite_home" in value or any(_has_sqlite_home(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_sqlite_home(item) for item in value)
    return False


def _check_config(home_real: Path) -> None:
    config = home_real / "config.toml"
    try:
        info = os.lstat(config)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    try:
        with session_capture.open_regular(config) as stream:
            data = tomllib.loads(stream.read().decode("utf-8"))
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    if _has_sqlite_home(data):
        raise Refused(Reason.TRANSCRIPT_PATH, message=SQLITE_HOME_MESSAGE)


def _database(home: Path, env: Mapping[str, str]) -> tuple[Path, Path]:
    if env.get("CODEX_SQLITE_HOME", "").strip():
        raise Refused(Reason.TRANSCRIPT_PATH, message=SQLITE_HOME_MESSAGE)
    try:
        home_real = home.resolve(strict=True)
        if not home_real.is_dir():
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        _check_config(home_real)
        with os.scandir(home_real) as entries:
            for entry in entries:
                match = STATE_DB_NAME.fullmatch(entry.name)
                if match is not None and int(match.group(1)) > STATE_DB_VERSION:
                    raise Refused(Reason.TRANSCRIPT_PATH, message=NEWER_DB_MESSAGE)
        db_path = home_real / STATE_DB
        try:
            db_info = os.lstat(db_path)
        except FileNotFoundError:
            raise Refused(Reason.TRANSCRIPT_PATH, message=UNINITIALIZED_HOME_MESSAGE) from None
        if not stat.S_ISREG(db_info.st_mode):
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    return home_real, db_path


def _thread_in_db(db_path: Path, session_id: str) -> tuple[str, str]:
    try:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)) as db:
            row = db.execute(
                "SELECT rollout_path, model_provider FROM threads WHERE id = ?", (session_id,)
            ).fetchone()
    except (OSError, ValueError, sqlite3.Error):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    if row is None:
        raise Refused(Reason.NO_COMPLETED_TURN)
    raw, provider = row
    if not isinstance(raw, str) or not raw:
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    if (
        not isinstance(provider, str)
        or not provider
        or provider != provider.strip()
        or "\x00" in provider
    ):
        raise Refused(Reason.TRANSCRIPT_PATH, message=MISSING_PROVIDER_MESSAGE)
    return raw, provider


def _home_ancestor(candidate: Path, home_real: Path) -> Path | None:
    for parent in candidate.parents:
        try:
            if parent.samefile(home_real):
                return parent
        except OSError:
            continue
    return None


def _locate_in_home(raw: str, home_real: Path) -> tuple[Path, RolloutName]:
    candidate = Path(raw)
    if (
        "\x00" in raw
        or not candidate.is_absolute()
        or candidate.name in ("", ".", "..")
        or ".." in candidate.parts
    ):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    try:
        os.fsencode(raw)
        anchor = _home_ancestor(candidate, home_real)
        if anchor is None:
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        rel = candidate.relative_to(anchor)
        if len(rel.parts) < MIN_ROLLOUT_PARTS or rel.parts[0] not in ROLLOUT_DIRS:
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        step = anchor
        for segment in rel.parts[:-1]:
            step = step / segment
            if not stat.S_ISDIR(os.lstat(step).st_mode):
                raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
        if not stat.S_ISREG(os.lstat(candidate).st_mode):
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    parsed = parse_rollout_name(candidate.name)
    if parsed is None:
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    return home_real / rel, parsed


def _find_rollout(home_real: Path, target_rollout_id: str) -> tuple[Path, RolloutName]:
    found: tuple[Path, RolloutName] | None = None
    try:
        for root_name in ROLLOUT_DIRS:
            folder = home_real / root_name
            try:
                info = os.lstat(folder)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
            pending = [folder]
            while pending:
                current = pending.pop()
                with os.scandir(current) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                            continue
                        parsed = parse_rollout_name(entry.name)
                        if parsed is None or parsed.rollout_id != target_rollout_id:
                            continue
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
                        if found is not None:
                            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
                        found = (Path(entry.path), parsed)
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    if found is None:
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    return found


def _check_allow(
    allow: Callable[[str, Path], None], live_session_id: str, thread_id: str, path: Path
) -> set[str]:
    allow(thread_id, path)
    checked = {thread_id}
    if thread_id != live_session_id:
        allow(live_session_id, path)
        checked.add(live_session_id)
    return checked


def _require_id(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or "\x00" in value:
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    return value


def _header_sessions(payload: terminal.Record) -> tuple[str, ...]:
    ids: list[str] = []
    for key in ("session_id", "forked_from_id", "parent_thread_id"):
        val = payload.get(key)
        if val is not None:
            ids.append(_require_id(val))
    source_meta = payload.get("source")
    if source_meta is not None and not isinstance(source_meta, (str, dict)):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    if isinstance(source_meta, dict):
        subagent = source_meta.get("subagent")
        if subagent is not None and not isinstance(subagent, str):
            if not isinstance(subagent, dict):
                raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
            spawn = subagent.get("thread_spawn")
            if spawn is not None:
                if not isinstance(spawn, dict):
                    raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
                val = spawn.get("parent_thread_id")
                if val is not None:
                    ids.append(_require_id(val))
    return tuple(ids)


def _read_header(
    source: BinaryIO, expected_thread_id: str, max_bytes: int, limit: int | None
) -> terminal.Record:
    cap = max_bytes if limit is None else min(limit, max_bytes)
    line = source.readline(cap + 1)
    if len(line) > max_bytes:
        raise Refused(Reason.TOO_LARGE)
    if limit is not None and len(line) > limit:
        raise Refused(Reason.BROKEN_CHAIN)
    if not line or not line.endswith(b"\n"):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    if (row := session_capture.parsed(line)) is None:
        raise Refused(Reason.UNREADABLE_ROW)
    payload = row.get("payload")
    if (
        row.get("type") != "session_meta"
        or not isinstance(payload, dict)
        or payload.get("id") != expected_thread_id
    ):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    return payload


def _history_base(payload: terminal.Record) -> tuple[str, int] | None:
    base = payload.get("history_base")
    if base is None:
        return None
    if not isinstance(base, dict):
        raise Refused(Reason.BROKEN_CHAIN)
    rollout_id = base.get("thread_id")
    end_offset = base.get("end_byte_offset")
    if (
        not isinstance(rollout_id, str)
        or not rollout_id
        or "/" in rollout_id
        or "\x00" in rollout_id
        or type(end_offset) is not int
        or end_offset <= 0
    ):
        raise Refused(Reason.BROKEN_CHAIN)
    return rollout_id, end_offset


def _open_chain(
    live: Live,
    home: Path,
    env: Mapping[str, str],
    allow: Callable[[str, Path], None],
    stack: ExitStack,
) -> tuple[list[Part], OpenedChain]:
    home_real, db_path = _database(home, env)
    raw, provider = _thread_in_db(db_path, live.session_id)
    current_path, name = _locate_in_home(raw, home_real)
    if name.thread_id != live.session_id:
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    if name.compressed:
        raise Refused(Reason.COMPRESSED_PART)

    reversed_parts: list[Part] = []
    reversed_threads: list[str] = []
    seen_rollouts: set[str] = set()
    seen_inodes: set[tuple[int, int]] = set()
    prefix_bytes = 0
    limit: int | None = None
    path = current_path

    while True:
        if name.compressed:
            raise Refused(Reason.COMPRESSED_PART)
        if name.rollout_id in seen_rollouts:
            raise Refused(Reason.BROKEN_CHAIN)
        seen_rollouts.add(name.rollout_id)
        checked = _check_allow(allow, live.session_id, name.thread_id, path)
        try:
            source = stack.enter_context(session_capture.open_regular(path))
            opened = os.fstat(source.fileno())
        except OSError:
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
        inode = (opened.st_dev, opened.st_ino)
        if inode in seen_inodes:
            raise Refused(Reason.BROKEN_CHAIN)
        seen_inodes.add(inode)
        header = _read_header(source, name.thread_id, MAX_BYTES, limit)
        for named_id in _header_sessions(header):
            if named_id not in checked:
                allow(named_id, path)
                checked.add(named_id)
        reversed_parts.append(Part(path, opened, source, limit))
        reversed_threads.append(name.thread_id)
        parent = _history_base(header)
        if parent is None:
            break
        parent_rollout_id, end_offset = parent
        prefix_bytes += end_offset
        if prefix_bytes > MAX_BYTES:
            raise Refused(Reason.TOO_LARGE)
        if parent_rollout_id in seen_rollouts:
            raise Refused(Reason.BROKEN_CHAIN)
        path, name = _find_rollout(home_real, parent_rollout_id)
        limit = end_offset

    reversed_parts.reverse()
    reversed_threads.reverse()
    return reversed_parts, OpenedChain(current_path, tuple(reversed_threads), provider)


def _verify_unchanged(live: Live, home: Path, env: Mapping[str, str], state: OpenedChain) -> None:
    try:
        home_real, db_path = _database(home, env)
        raw, provider = _thread_in_db(db_path, live.session_id)
        current_path, name = _locate_in_home(raw, home_real)
    except Refused:
        raise Refused(Reason.SESSION_CHANGED) from None
    if (
        current_path != state.current_path
        or name.thread_id != live.session_id
        or provider != state.provider
    ):
        raise Refused(Reason.SESSION_CHANGED)


def _event(kind: str, payload: terminal.Record) -> str | None:
    if kind != "event_msg":
        return None
    raw = payload.get("type")
    if not isinstance(raw, str):
        return None
    return EVENT_ALIASES.get(raw, raw)


@dataclass
class Turns:
    expected_threads: tuple[str, ...]
    provider: str
    part_index: int = 0
    in_final: bool = False
    row_in_part: int = 0
    active_turn: str | None = None
    completed_clean: bool = False
    completed_through: str | None = None
    best_cut: Cut | None = None
    last_rollback_size: int | None = None

    def enter_part(self, index: int, *, final: bool) -> None:
        self.part_index = index
        self.in_final = final
        self.row_in_part = 0

    def _follow_event(
        self,
        event: str,
        row: terminal.Record,
        payload: terminal.Record,
        size: int,
        sha256: Callable[[], str],
    ) -> None:
        if event == "thread_rolled_back":
            self.last_rollback_size = size
            self.active_turn = None
            self.completed_clean = False
        elif event == "task_started":
            turn_id = payload.get("turn_id")
            self.active_turn = turn_id if isinstance(turn_id, str) and turn_id else None
            self.completed_clean = False
        elif event == "turn_aborted":
            if self.active_turn is not None and payload.get("turn_id") in (None, self.active_turn):
                self.active_turn = None
            self.completed_clean = False
        elif event == "task_complete":
            if self.active_turn is None or payload.get("turn_id") != self.active_turn:
                return
            self.active_turn = None
            if payload.get("error"):
                self.completed_clean = False
                return
            self.completed_clean = True
            self.completed_through = terminal.text(row, "timestamp")
            if self.in_final:
                self.best_cut = Cut(size, sha256(), self.completed_through, self.provider)
        elif event == "item_completed":
            self.completed_clean = False

    def follow(self, row: terminal.Record, size: int, sha256: Callable[[], str]) -> None:
        row_num = self.row_in_part
        self.row_in_part += 1
        kind = row.get("type")
        payload = row.get("payload")
        if row_num == 0:
            if (
                kind != "session_meta"
                or not isinstance(payload, dict)
                or payload.get("id") != self.expected_threads[self.part_index]
            ):
                raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
            if self.in_final and self.completed_clean:
                self.best_cut = Cut(size, sha256(), self.completed_through, self.provider)
            return
        if not isinstance(kind, str) or not isinstance(payload, dict):
            return
        event = _event(kind, payload)
        if event is not None:
            self._follow_event(event, row, payload, size, sha256)
        elif kind in CONVERSATION_ROWS:
            self.completed_clean = False

    def cut(self) -> Cut:
        if self.best_cut is None:
            raise Refused(Reason.NO_COMPLETED_TURN)
        if self.last_rollback_size is not None and self.last_rollback_size > self.best_cut.size:
            raise Refused(Reason.BROKEN_CHAIN)
        if self.best_cut.size > MAX_BYTES:
            raise Refused(Reason.TOO_LARGE)
        return self.best_cut


def capture(  # noqa: PLR0913
    agent: str,
    parent: Path,
    homes: Mapping[str, Path],
    *,
    env: Mapping[str, str],
    run: terminal.Run,
    allow: Callable[[str, Path], None],
) -> Capture:
    harness: MultiHarness[OpenedChain] = MultiHarness(
        name="codex",
        wrong_harness=Reason.NOT_CODEX,
        transcript_message=TRANSCRIPT_MESSAGE,
        require_transcript_path=False,
        max_bytes=MAX_BYTES,
        open_parts=_open_chain,
        tracker=lambda _live, state: Turns(state.thread_ids, state.provider),
        verify_unchanged=_verify_unchanged,
    )
    return session_capture.capture(agent, parent, homes, harness, env=env, run=run, allow=allow)
