import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path
from typing import Literal

from slimemold.runtime.events import printable
from slimemold.runtime.files import acquire_lock, read_file, replace_file
from slimemold.runtime.launch_records import check_directory
from slimemold.runtime.leftover_sessions import (
    READ_ERRORS,
    FileVersion,
    Generation,
    native_home,
    native_session,
    positive_int,
    retried,
    version,
)
from slimemold.runtime.self_exit import processes
from slimemold.sessions.launch_retention import SCAN_LIMIT
from slimemold.spores.attempt_origin import unique_fields

DIRECTORY = "attached-sessions"
LOCK = "attached.lock"
RECORD_BYTES = 16 * 1024
LOCK_SECONDS = 5.0
PRUNE_LIMIT = 200
AGENT_CHARS = 100
NAME_CHARS = 128
RECORD_ID = re.compile(r"[0-9a-f]{32}")
SERVER_IDENTITY = re.compile(r"[1-9][0-9]* [1-9][0-9]*")
KINDS = frozenset({"side", "fork"})
HARNESSES = frozenset({"claude", "codex", "pi"})
HOME_VAR_HARNESS: Mapping[str, str] = {
    "CLAUDE_CONFIG_DIR": "claude",
    "CODEX_HOME": "codex",
    "PI_CODING_AGENT_DIR": "pi",
}
REQUIRED_KEYS = frozenset(
    {
        "schema_version",
        "record_id",
        "kind",
        "agent",
        "name",
        "harness",
        "session_id",
        "home",
        "started_at",
        "pane",
        "process",
        "ended_at",
    }
)
OPTIONAL_KEYS = frozenset({"ended_at_observed"})
PANE_KEYS = frozenset({"socket", "socket_file", "server", "mark"})
PROCESS_KEYS = frozenset({"pid", "started_at"})

type AttachedKind = Literal["side", "fork"]


@dataclass(frozen=True)
class PaneProof:
    socket: str
    socket_file: tuple[int, int]
    server: str
    mark: str


@dataclass(frozen=True)
class AttachedRecord:
    record_id: str
    kind: AttachedKind
    agent: str
    name: str
    harness: str
    session_id: str | None
    home: str | None
    started_at: int
    pane: PaneProof | None
    process: Generation | None
    ended_at: int | None
    ended_at_observed: bool = False

    def fields(self) -> dict[str, object]:
        body: dict[str, object] = {
            "schema_version": 1,
            "record_id": self.record_id,
            "kind": self.kind,
            "agent": self.agent,
            "name": self.name,
            "harness": self.harness,
            "session_id": self.session_id,
            "home": self.home,
            "started_at": self.started_at,
            "pane": None if self.pane is None else asdict(self.pane),
            "process": None
            if self.process is None
            else {"pid": self.process.pid, "started_at": self.process.started_at},
            "ended_at": self.ended_at,
        }
        if self.ended_at_observed:
            body["ended_at_observed"] = True
        return body


@dataclass(frozen=True)
class LoadedRecord:
    path: Path
    file_version: FileVersion
    record: AttachedRecord


def attached_directory(clock: Path) -> Path:
    return clock / DIRECTORY


def record_path(clock: Path, record_id: str) -> Path:
    if RECORD_ID.fullmatch(record_id) is None:
        raise ValueError(f"invalid attached session record id: {record_id!r}")
    return attached_directory(clock) / f"{record_id}.json"


def ensure_directory(clock: Path) -> Path:
    directory = attached_directory(clock)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(directory)
    return directory


@contextmanager
def _lock(clock: Path) -> Iterator[None]:
    clock.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(clock / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        acquire_lock(fd, LOCK_SECONDS)
        yield
    finally:
        os.close(fd)


def _valid_text(value: object, limit: int) -> str | None:
    if isinstance(value, str) and value.strip() and value.isprintable() and len(value) <= limit:
        return value
    return None


def make_pane_proof(socket: str, socket_file: tuple[int, int], server: str, mark: str) -> PaneProof:
    device, inode = socket_file
    if not (
        isinstance(socket, str)
        and native_home(socket) == socket
        and type(device) is int
        and type(inode) is int
        and isinstance(server, str)
        and SERVER_IDENTITY.fullmatch(server) is not None
        and isinstance(mark, str)
        and RECORD_ID.fullmatch(mark) is not None
    ):
        raise ValueError("invalid pane proof in attached session record")
    return PaneProof(socket, (device, inode), server, mark)


def _parse_pane(value: object) -> PaneProof | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != PANE_KEYS:
        raise ValueError("invalid pane proof in attached session record")
    match value:
        case {
            "socket": str(socket),
            "socket_file": [int(device), int(inode)],
            "server": str(server),
            "mark": str(mark),
        }:
            return make_pane_proof(socket, (device, inode), server, mark)
        case _:
            raise ValueError("invalid pane proof in attached session record")


def _parse_process(value: object) -> Generation | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != PROCESS_KEYS:
        raise ValueError("invalid process pin in attached session record")
    return Generation(positive_int(value["pid"]), positive_int(value["started_at"]))


def parse_record(raw: bytes, expected_id: str) -> AttachedRecord:
    data = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise TypeError("attached session record is not a JSON object")
    keys = set(data)
    if not (REQUIRED_KEYS <= keys <= REQUIRED_KEYS | OPTIONAL_KEYS):
        raise ValueError("attached session record has unexpected fields")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported attached session record version")
    record_id = data["record_id"]
    if (
        not isinstance(record_id, str)
        or RECORD_ID.fullmatch(record_id) is None
        or record_id != expected_id
    ):
        raise ValueError("invalid attached session record id")
    kind = data["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("invalid attached session kind")
    agent = _valid_text(data["agent"], AGENT_CHARS)
    name = _valid_text(data["name"], NAME_CHARS)
    harness = data["harness"]
    if agent is None or name is None or not isinstance(harness, str) or harness not in HARNESSES:
        raise ValueError("invalid attached session identity")
    raw_session = data["session_id"]
    session = None if raw_session is None else native_session(raw_session)
    if raw_session is not None and session != raw_session:
        raise ValueError("invalid attached session id")
    raw_home = data["home"]
    home = None if raw_home is None else native_home(raw_home)
    if raw_home is not None and home != raw_home:
        raise ValueError("invalid attached session home")
    started_at = positive_int(data["started_at"])
    pane = _parse_pane(data["pane"])
    process = _parse_process(data["process"])
    raw_ended = data["ended_at"]
    ended_at = None if raw_ended is None else positive_int(raw_ended)
    if ended_at is not None and ended_at < started_at:
        raise ValueError("attached session end precedes its start")
    observed = data.get("ended_at_observed", False)
    if type(observed) is not bool or (observed and ended_at is None):
        raise ValueError("invalid ended_at_observed marker")
    kind_typed: AttachedKind = "side" if kind == "side" else "fork"
    return AttachedRecord(
        record_id=record_id,
        kind=kind_typed,
        agent=agent,
        name=name,
        harness=harness,
        session_id=session,
        home=home,
        started_at=started_at,
        pane=pane,
        process=process,
        ended_at=ended_at,
        ended_at_observed=observed,
    )


def read_record(path: Path) -> AttachedRecord | None:
    raw = read_file(path, RECORD_BYTES, private=True)
    if raw is None:
        return None
    return parse_record(raw, path.stem)


def _publish(directory: Path, record: AttachedRecord) -> Path:
    path = directory / f"{record.record_id}.json"
    replace_file(path, json.dumps(record.fields()) + "\n", durable=True)
    return path


def write_record(clock: Path, record: AttachedRecord) -> Path:
    if RECORD_ID.fullmatch(record.record_id) is None:
        raise ValueError(f"invalid attached session record id: {record.record_id!r}")
    with _lock(clock):
        directory = ensure_directory(clock)
        return _publish(directory, record)


def write_if_missing(
    clock: Path, record: AttachedRecord
) -> tuple[AttachedRecord, FileVersion, bool]:
    if RECORD_ID.fullmatch(record.record_id) is None:
        raise ValueError(f"invalid attached session record id: {record.record_id!r}")
    with _lock(clock):
        directory = ensure_directory(clock)
        path = directory / f"{record.record_id}.json"
        if os.path.lexists(path):
            existing = read_record(path)
            if existing is None:
                path = _publish(directory, record)
                return record, version(path.lstat()), True
            return existing, version(path.lstat()), False
        path = _publish(directory, record)
        return record, version(path.lstat()), True


def update_record(  # noqa: PLR0913
    path: Path,
    *,
    process: Generation | None = None,
    session_id: str | None = None,
    ended_at: int | None = None,
    ended_at_observed: bool = False,
    expected_version: FileVersion | None = None,
) -> AttachedRecord | None:
    clock = path.parent.parent
    with _lock(clock):
        if expected_version is not None:
            try:
                if version(path.lstat()) != expected_version:
                    return None
            except FileNotFoundError:
                return None
        existing = read_record(path)
        if existing is None:
            return None
        if session_id is not None:
            checked = native_session(session_id)
            if checked != session_id:
                raise ValueError("invalid attached session id")
            if existing.session_id is not None and existing.session_id != session_id:
                raise ValueError("attached session already recorded a different session id")
        next_session = existing.session_id if existing.session_id is not None else session_id
        next_process = existing.process if existing.process is not None else process
        if existing.ended_at is not None:
            next_ended = existing.ended_at
            next_observed = existing.ended_at_observed
        elif ended_at is not None:
            floor = max(
                existing.started_at,
                next_process.started_at if next_process is not None else 0,
            )
            next_ended = max(positive_int(ended_at), floor)
            next_observed = ended_at_observed
        else:
            next_ended = None
            next_observed = False
        updated = AttachedRecord(
            record_id=existing.record_id,
            kind=existing.kind,
            agent=existing.agent,
            name=existing.name,
            harness=existing.harness,
            session_id=next_session,
            home=existing.home,
            started_at=existing.started_at,
            pane=existing.pane,
            process=next_process,
            ended_at=next_ended,
            ended_at_observed=next_observed,
        )
        if updated != existing:
            check_directory(path.parent)
            _publish(path.parent, updated)
        return updated


def remove_record(path: Path) -> None:
    clock = path.parent.parent
    with _lock(clock), suppress(OSError):
        path.unlink(missing_ok=True)


def remove_if_open(path: Path) -> None:
    clock = path.parent.parent
    with _lock(clock), suppress(*READ_ERRORS):
        existing = read_record(path)
        if existing is not None and existing.ended_at is None:
            path.unlink(missing_ok=True)


def _record_files(directory: Path, *, limit: int = SCAN_LIMIT) -> dict[Path, FileVersion]:
    check_directory(directory)
    with os.scandir(directory) as entries:
        listed = list(islice(entries, limit + 1))
    if len(listed) > limit:
        raise ValueError(f"more than {limit} entries in {directory.name}")
    found: dict[Path, FileVersion] = {}
    for entry in listed:
        if not entry.name.endswith(".json"):
            continue
        found[Path(entry.path)] = version(entry.stat(follow_symlinks=False))
    return found


def list_loaded(directory: Path) -> tuple[list[LoadedRecord], list[str]]:
    if not os.path.lexists(directory):
        return [], []
    try:
        files = retried(lambda: _record_files(directory, limit=SCAN_LIMIT))
    except (OSError, ValueError) as exc:
        return [], [f"attached session records unavailable: {printable(exc)}"]
    found: list[LoadedRecord] = []
    problems: list[str] = []
    for path in sorted(files):
        try:
            record = read_record(path)
        except READ_ERRORS as exc:
            problems.append(f"attached session record {printable(path.name)}: {printable(exc)}")
            continue
        if record is not None:
            found.append(LoadedRecord(path, files[path], record))
    return found, problems


def list_records(directory: Path) -> tuple[list[AttachedRecord], list[str]]:
    loaded, problems = list_loaded(directory)
    return [item.record for item in loaded], problems


def _expired(path: Path, before: int) -> AttachedRecord | None:
    try:
        record = read_record(path)
    except READ_ERRORS:
        return None
    if record is None or record.ended_at is None or record.ended_at >= before:
        return None
    return record


def _unchanged(path: Path, expected: FileVersion) -> bool:
    try:
        return version(path.lstat()) == expected
    except FileNotFoundError:
        return False


def _cleanup_stale_side_files(clock: Path, record: AttachedRecord) -> None:
    if record.kind != "side" or record.pane is None:
        return
    side_dir = clock / "side-sessions"
    if not os.path.lexists(side_dir):
        return
    with suppress(*READ_ERRORS):
        check_directory(side_dir)
        json_path = side_dir / f"{record.name}.json"
        raw = read_file(json_path, 64 * 1024, private=True)
        if raw is None:
            return
        data = json.loads(raw, object_pairs_hook=unique_fields)
        if not isinstance(data, dict) or data.get("mark") != record.pane.mark:
            return
        for suffix in (".json", ".side", ".notice.md", ".notice.md.ready"):
            with suppress(OSError):
                (side_dir / f"{record.name}{suffix}").unlink(missing_ok=True)


def prune(directory: Path, before: int) -> None:
    if not os.path.lexists(directory):
        return
    try:
        files = _record_files(directory, limit=SCAN_LIMIT)
    except FileNotFoundError:
        return
    candidates = [
        (path, record) for path in sorted(files) if (record := _expired(path, before)) is not None
    ]
    if not candidates:
        return
    table = processes()
    if os.getpid() not in table:
        raise ValueError("incomplete process snapshot")
    if files != _record_files(directory, limit=SCAN_LIMIT):
        return
    dead = [
        (path, record)
        for path, record in candidates
        if record.process is None or not record.process.live(table)
    ]
    clock = directory.parent
    with _lock(clock):
        check_directory(directory)
        for path, record in islice(dead, PRUNE_LIMIT):
            if _unchanged(path, files[path]):
                _cleanup_stale_side_files(clock, record)
                path.unlink(missing_ok=True)
