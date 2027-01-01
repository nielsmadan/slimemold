from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from slimemold.runtime.files import acquire_lock, read_file, replace_file
from slimemold.runtime.launch_records import check_directory
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process

SCHEMA_VERSION = 1
DIRECTORY = "starts"
REQUESTS_DIR = ".requests"
RECORD_LIMIT = 16 * 1024
ATTEMPT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
RFC3339_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")

StartState = Literal["requested", "announced", "opening", "live", "failed"]
StartSource = Literal["wake", "clock", "attach", "restart", "cycle", "provider-return", "manual"]
StartHarness = Literal["claude", "codex", "pi", "antigravity"]

ALL_STATES: frozenset[str] = frozenset({"requested", "announced", "opening", "live", "failed"})
ACTIVE_STATES: frozenset[str] = frozenset({"requested", "announced", "opening"})
SETTLED_STATES: frozenset[str] = frozenset({"live", "failed"})
ALL_SOURCES: frozenset[str] = frozenset(
    {"wake", "clock", "attach", "restart", "cycle", "provider-return", "manual"}
)
ALL_HARNESSES: frozenset[str] = frozenset({"claude", "codex", "pi", "antigravity"})
TRANSITIONS: Mapping[StartState, frozenset[StartState]] = {
    "requested": frozenset({"announced", "live", "failed"}),
    "announced": frozenset({"opening", "live", "failed"}),
    "opening": frozenset({"opening", "live", "failed"}),
    "live": frozenset(),
    "failed": frozenset(),
}
RECORD_KEYS = frozenset(
    {
        "schema_version",
        "agent",
        "attempt_id",
        "state",
        "source",
        "harness",
        "created_at",
        "deadline",
        "updated_at",
        "request_id",
        "cause",
        "session_id",
        "marker",
        "socket",
        "tmux_server",
        "starter",
        "reason",
        "message",
        "for_wake",
        "sandboxed_request",
    }
)


class StartBusyError(BlockingIOError):
    pass


class StartActiveError(ValueError):
    def __init__(self, record: StartRecord) -> None:
        super().__init__(f"start attempt {record.attempt_id} for {record.agent} is still active")
        self.record = record


class SupersededError(ValueError):
    pass


class InvalidTransitionError(ValueError):
    pass


@dataclass(frozen=True)
class StartRecord:
    agent: str
    attempt_id: str
    state: StartState
    source: StartSource
    harness: StartHarness
    created_at: int
    deadline: int
    updated_at: int
    request_id: str | None = None
    cause: str | None = None
    session_id: str | None = None
    marker: str | None = None
    socket: str | None = None
    tmux_server: Generation | None = None
    starter: Generation | None = None
    reason: str | None = None
    message: str | None = None
    for_wake: bool = False
    sandboxed_request: bool = False
    schema_version: int = SCHEMA_VERSION


def _is_int(value: object) -> bool:
    return type(value) is int


def has_control_char(value: str) -> bool:
    return any(
        ord(ch) < ord(" ") or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029"  # noqa: PLR2004
        for ch in value
    )


def _valid_text(value: object, name: str, *, allow_empty: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"{name}: expected a non-empty string")
    if has_control_char(value):
        raise ValueError(f"{name}: contains control characters")
    return value


def _parse_generation(value: object, name: str) -> Generation | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() != {"pid", "started_at"}:
        raise ValueError(f"{name}: expected pid and started_at")
    pid, started_at = value["pid"], value["started_at"]
    if not _is_int(pid) or not _is_int(started_at) or pid <= 0 or started_at <= 0:
        raise ValueError(f"{name}: pid and started_at must be positive integers")
    return Generation(pid, started_at)


def _validate_timestamps(record: StartRecord) -> None:
    for field_name in ("created_at", "deadline", "updated_at"):
        value = getattr(record, field_name)
        if not _is_int(value) or value <= 0:
            raise ValueError(f"{field_name}: expected a positive integer timestamp")
    if record.deadline < record.created_at:
        raise ValueError("deadline must not precede created_at")


def _validate_identity_and_flags(record: StartRecord) -> None:
    for field_name in ("request_id", "cause", "session_id", "marker", "reason", "message"):
        _valid_text(getattr(record, field_name), field_name)
    if record.socket is not None:
        socket_path = _valid_text(record.socket, "socket")
        if socket_path is None or not Path(socket_path).is_absolute():
            raise ValueError("socket: expected an absolute path")
    for field_name in ("tmux_server", "starter"):
        gen = getattr(record, field_name)
        if gen is not None and (
            not _is_int(gen.pid)
            or not _is_int(gen.started_at)
            or gen.pid <= 0
            or gen.started_at <= 0
        ):
            raise ValueError(f"{field_name}: pid and started_at must be positive integers")
    if type(record.for_wake) is not bool or type(record.sandboxed_request) is not bool:
        raise ValueError("for_wake and sandboxed_request must be booleans")


def _validate_state_invariants(record: StartRecord) -> None:
    if record.state == "live" and (record.session_id is None or record.reason is not None):
        raise ValueError("live record requires session_id and no failure reason")
    if record.state == "failed" and record.reason is None:
        raise ValueError("failed record requires a reason code")
    if record.sandboxed_request and record.state not in ("requested", "failed"):
        raise ValueError("sandboxed_request applies only to requested or failed records")


def validate_record(record: StartRecord) -> StartRecord:
    if not _is_int(record.schema_version) or record.schema_version != SCHEMA_VERSION:
        raise ValueError(f"unsupported start record schema_version: {record.schema_version!r}")
    if not isinstance(record.agent, str) or not valid_name(record.agent):
        raise ValueError(f"invalid agent name: {record.agent!r}")
    if not isinstance(record.attempt_id, str) or ATTEMPT_ID.fullmatch(record.attempt_id) is None:
        raise ValueError(f"invalid attempt_id: {record.attempt_id!r}")
    if not isinstance(record.state, str) or record.state not in ALL_STATES:
        raise ValueError(f"invalid start state: {record.state!r}")
    if not isinstance(record.source, str) or record.source not in ALL_SOURCES:
        raise ValueError(f"invalid start source: {record.source!r}")
    if not isinstance(record.harness, str) or record.harness not in ALL_HARNESSES:
        raise ValueError(f"invalid start harness: {record.harness!r}")
    _validate_timestamps(record)
    _validate_identity_and_flags(record)
    _validate_state_invariants(record)
    return record


def is_active(record: StartRecord) -> bool:
    return record.state in ACTIVE_STATES


def is_settled(record: StartRecord) -> bool:
    return record.state in SETTLED_STATES


def is_expired(record: StartRecord, now: float) -> bool:
    return now >= record.deadline


def needs_settlement(record: StartRecord, table: Mapping[int, Process], now: float) -> bool:
    if is_settled(record):
        return False
    if is_expired(record, now):
        return True
    if record.state == "requested" and record.sandboxed_request:
        return False
    if record.tmux_server is not None:
        return not record.tmux_server.live(table)
    return record.starter is None or not record.starter.live(table)


def begin_record(existing: StartRecord | None, candidate: StartRecord) -> StartRecord:
    if existing is not None and is_active(existing):
        raise StartActiveError(existing)
    if candidate.state not in ("requested", "announced"):
        raise InvalidTransitionError(f"cannot start a new record in state {candidate.state!r}")
    return validate_record(candidate)


def _same_terminal(existing: StartRecord, state: StartState, session_id: str | None) -> StartRecord:
    if state == "live":
        if session_id is not None and session_id != existing.session_id:
            raise InvalidTransitionError(
                f"attempt {existing.attempt_id} already settled live with a different session"
            )
        return existing
    return existing


def transition_record(  # noqa: PLR0913
    existing: StartRecord,
    *,
    attempt_id: str,
    state: StartState,
    now: int,
    session_id: str | None = None,
    marker: str | None = None,
    socket: str | None = None,
    tmux_server: Generation | None = None,
    starter: Generation | None = None,
    clear_starter: bool = False,
    reason: str | None = None,
    message: str | None = None,
    sandboxed_request: bool | None = None,
) -> StartRecord:
    if existing.attempt_id != attempt_id:
        raise SupersededError(
            f"attempt {attempt_id} does not match current attempt {existing.attempt_id}"
        )
    if existing.state == state and is_settled(existing):
        return _same_terminal(existing, state, session_id)
    if state not in TRANSITIONS[existing.state]:
        raise InvalidTransitionError(
            f"cannot transition start {attempt_id} from {existing.state!r} to {state!r}"
        )
    next_starter = None if clear_starter else (existing.starter if starter is None else starter)
    next_sandboxed = existing.sandboxed_request if sandboxed_request is None else sandboxed_request
    updated = replace(
        existing,
        state=state,
        updated_at=now,
        session_id=existing.session_id if session_id is None else session_id,
        marker=existing.marker if marker is None else marker,
        socket=existing.socket if socket is None else socket,
        tmux_server=existing.tmux_server if tmux_server is None else tmux_server,
        starter=next_starter,
        reason=None if state == "live" else (existing.reason if reason is None else reason),
        message=existing.message if message is None else message,
        sandboxed_request=next_sandboxed,
    )
    return validate_record(updated)


def format_utc(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: object) -> int:
    if not isinstance(text, str) or RFC3339_UTC.fullmatch(text) is None:
        raise ValueError("expected a UTC RFC 3339 timestamp ending with Z")
    return int(datetime.fromisoformat(text).timestamp())


def encode(record: StartRecord) -> str:
    validated = validate_record(record)
    payload: dict[str, object] = {
        "schema_version": validated.schema_version,
        "agent": validated.agent,
        "attempt_id": validated.attempt_id,
        "state": validated.state,
        "source": validated.source,
        "harness": validated.harness,
        "created_at": validated.created_at,
        "deadline": validated.deadline,
        "updated_at": validated.updated_at,
        "request_id": validated.request_id,
        "cause": validated.cause,
        "session_id": validated.session_id,
        "marker": validated.marker,
        "socket": validated.socket,
        "tmux_server": validated.tmux_server.wire() if validated.tmux_server is not None else None,
        "starter": validated.starter.wire() if validated.starter is not None else None,
        "reason": validated.reason,
        "message": validated.message,
        "for_wake": validated.for_wake,
        "sandboxed_request": validated.sandboxed_request,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n"
    if len(encoded.encode("utf-8")) > RECORD_LIMIT:
        raise ValueError("start record exceeds size limit")
    return encoded


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate start record field")
    return data


def decode(text: str) -> StartRecord:
    data = json.loads(text, object_pairs_hook=_unique_object)
    if type(data) is not dict:
        raise ValueError("start record must be a JSON object")
    if data.get("schema_version") != SCHEMA_VERSION or not _is_int(data.get("schema_version")):
        raise ValueError(f"unsupported start record schema_version: {data.get('schema_version')!r}")
    if data.keys() != RECORD_KEYS:
        extra = sorted(data.keys() - RECORD_KEYS)
        missing = sorted(RECORD_KEYS - data.keys())
        raise ValueError(f"unexpected start record keys (missing={missing}, extra={extra})")
    record = StartRecord(
        schema_version=SCHEMA_VERSION,
        agent=cast("str", data["agent"]),
        attempt_id=cast("str", data["attempt_id"]),
        state=cast("StartState", data["state"]),
        source=cast("StartSource", data["source"]),
        harness=cast("StartHarness", data["harness"]),
        created_at=cast("int", data["created_at"]),
        deadline=cast("int", data["deadline"]),
        updated_at=cast("int", data["updated_at"]),
        request_id=cast("str | None", data["request_id"]),
        cause=cast("str | None", data["cause"]),
        session_id=cast("str | None", data["session_id"]),
        marker=cast("str | None", data["marker"]),
        socket=cast("str | None", data["socket"]),
        tmux_server=_parse_generation(data["tmux_server"], "tmux_server"),
        starter=_parse_generation(data["starter"], "starter"),
        reason=cast("str | None", data["reason"]),
        message=cast("str | None", data["message"]),
        for_wake=cast("bool", data["for_wake"]),
        sandboxed_request=cast("bool", data["sandboxed_request"]),
    )
    return validate_record(record)


def starts_dir(state_dir: Path) -> Path:
    return state_dir / DIRECTORY


def requests_dir(state_dir: Path) -> Path:
    return starts_dir(state_dir) / REQUESTS_DIR


def record_path(state_dir: Path, agent: str) -> Path:
    if not valid_name(agent):
        raise ValueError(f"invalid agent name: {agent!r}")
    return starts_dir(state_dir) / f"{agent}.json"


def request_path(state_dir: Path, agent: str) -> Path:
    if not valid_name(agent):
        raise ValueError(f"invalid agent name: {agent!r}")
    return requests_dir(state_dir) / f"{agent}.json"


def lock_path(state_dir: Path, agent: str) -> Path:
    if not valid_name(agent):
        raise ValueError(f"invalid agent name: {agent!r}")
    return starts_dir(state_dir) / f"{agent}.lock"


def _ensure_private_dir(state_dir: Path) -> Path:
    directory = starts_dir(state_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(directory)
    return directory


def _check_requests_dir(state_dir: Path) -> Path | None:
    root = starts_dir(state_dir)
    if root.is_symlink():
        raise ValueError(f"start directory is a symlink: {root}")
    if root.exists():
        check_directory(root)
    folder = requests_dir(state_dir)
    if folder.is_symlink():
        raise ValueError(f"start requests directory is a symlink: {folder}")
    if not folder.exists():
        return None
    check_directory(folder)
    return folder


def _ensure_requests_dir(state_dir: Path) -> Path:
    _ensure_private_dir(state_dir)
    folder = requests_dir(state_dir)
    if folder.is_symlink():
        raise ValueError(f"start requests directory is a symlink: {folder}")
    folder.mkdir(mode=0o700, exist_ok=True)
    check_directory(folder)
    return folder


@contextmanager
def start_lock(state_dir: Path, agent: str, *, wait: float = 0.0) -> Iterator[None]:
    if not valid_name(agent):
        raise ValueError(f"invalid agent name: {agent!r}")
    directory = _ensure_private_dir(state_dir)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(directory / f"{agent}.lock", flags, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise ValueError("start lock file is not private")
        try:
            acquire_lock(fd, wait)
        except BlockingIOError:
            raise StartBusyError(f"start lock for {agent} is busy") from None
        yield
    finally:
        os.close(fd)


def load(state_dir: Path, agent: str) -> StartRecord | None:
    path = record_path(state_dir, agent)
    raw = read_file(path, RECORD_LIMIT, private=True)
    if raw is None:
        return None
    record = decode(raw.decode("utf-8"))
    if record.agent != agent:
        raise ValueError(f"start record for {agent} names {record.agent}")
    return record


def save(state_dir: Path, record: StartRecord) -> None:
    validated = validate_record(record)
    _ensure_private_dir(state_dir)
    replace_file(record_path(state_dir, validated.agent), encode(validated), durable=True)


def load_request(state_dir: Path, agent: str) -> StartRecord | None:
    path = request_path(state_dir, agent)
    if _check_requests_dir(state_dir) is None:
        return None
    raw = read_file(path, RECORD_LIMIT, private=True)
    if raw is None:
        return None
    record = decode(raw.decode("utf-8"))
    if record.agent != agent:
        raise ValueError(f"start request for {agent} names {record.agent}")
    if record.state != "requested" or not record.sandboxed_request:
        raise ValueError(f"start request for {agent} is not a queued sandboxed request")
    return record


def save_request(state_dir: Path, record: StartRecord) -> None:
    validated = validate_record(record)
    if validated.state != "requested" or not validated.sandboxed_request:
        raise ValueError("queued start request must be requested with sandboxed_request=True")
    _ensure_requests_dir(state_dir)
    replace_file(request_path(state_dir, validated.agent), encode(validated), durable=True)


def remove_request(state_dir: Path, agent: str) -> None:
    path = request_path(state_dir, agent)
    if _check_requests_dir(state_dir) is None:
        return
    path.unlink(missing_ok=True)


def resolve_cause(
    state_dir: Path | None,
    agent: str,
    cause: str | None,
    *,
    session_id: str | None = None,
    failed: bool = False,
) -> str | None:
    if state_dir is None or (cause is not None and not cause.startswith("start ")):
        return cause
    attempt = cause.removeprefix("start ") if cause is not None else None
    try:
        rec = load(state_dir, agent)
    except (OSError, ValueError, RecursionError):
        return cause
    live_states: frozenset[str] = (
        frozenset({"announced", "opening", "live"}) if attempt is not None else frozenset({"live"})
    )
    matches = (
        rec is not None
        and rec.cause is not None
        and (attempt is None or rec.attempt_id == attempt)
        and (
            (session_id is not None and rec.state in live_states and rec.session_id == session_id)
            or (failed and rec.state == "failed")
        )
    )
    return rec.cause if matches and rec is not None else cause
