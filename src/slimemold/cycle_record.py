import json
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal, get_args

from slimemold.clock_io import identifier
from slimemold.journal import message_id
from slimemold.layout import valid_name
from slimemold.leftover_alerts import read_file
from slimemold.sync import replace_file

NAME = "cycle.json"
PREVIOUS = "cycle.previous.json"
LOCK = "cycle.lock"
VERSION = 1
LIMIT = 256 * 1024
DETAIL_LIMIT = 200
ID = r"[0-9a-f]{32}"
State = Literal["listed", "posting", "posted", "rung", "ring-failed", "refused"]
STATES = get_args(State)


@dataclass(frozen=True)
class Asked:
    agent: str
    session_id: str
    harness: str
    pid: int | None
    process_started_at: str | None
    state: State = "listed"
    message: str | None = None
    attempt: int = 0
    asked_at: int | None = None
    detail: str | None = None


@dataclass(frozen=True)
class Cycle:
    id: str
    started_at: int
    sessions: tuple[Asked, ...] = ()


def printable(text: object) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


def plain(text: object) -> str:
    cleaned = printable(text)
    return cleaned if len(cleaned) <= DETAIL_LIMIT else cleaned[: DETAIL_LIMIT - 1] + "…"


def count(value: object) -> bool:
    return type(value) is int and value >= 0


def asked(value: object) -> Asked:
    if not isinstance(value, dict) or value.keys() != Asked.__dataclass_fields__.keys():
        raise ValueError("unexpected session record")
    agent, harness, state = value["agent"], value["harness"], value["state"]
    pid, started, message = value["pid"], value["process_started_at"], value["message"]
    attempt, asked_at, detail = value["attempt"], value["asked_at"], value["detail"]
    if (
        not isinstance(agent, str)
        or not valid_name(agent)
        or not isinstance(harness, str)
        or not valid_name(harness)
        or state not in STATES
        or not (pid is None or (count(pid) and pid > 0))
        or not (started is None or (isinstance(started, str) and started.isprintable()))
        or not count(attempt)
        or not (asked_at is None or count(asked_at))
        or not (detail is None or (isinstance(detail, str) and detail == plain(detail)))
    ):
        raise ValueError("unexpected session record")
    return Asked(
        agent,
        identifier(value["session_id"]),
        harness,
        pid,
        started,
        state,
        None if message is None else message_id(message),
        attempt,
        asked_at,
        detail,
    )


def decode(text: str) -> Cycle:
    data = json.loads(text)
    if not isinstance(data, dict) or "version" not in data:
        raise ValueError("unexpected cycle record")
    if data["version"] != VERSION:
        raise ValueError(f"written by another version of this command ({plain(data['version'])})")
    if data.keys() != {"version", "id", "started_at", "sessions"}:
        raise ValueError("unexpected cycle record")
    cycle_id, started_at, sessions = data["id"], data["started_at"], data["sessions"]
    if (
        not isinstance(cycle_id, str)
        or not re.fullmatch(ID, cycle_id)
        or not count(started_at)
        or not isinstance(sessions, list)
    ):
        raise ValueError("unexpected cycle record")
    found = tuple(asked(item) for item in sessions)
    if len({item.session_id for item in found}) != len(found):
        raise ValueError("a session is recorded twice")
    return Cycle(cycle_id, started_at, found)


SHUTDOWN_REMEDY = "Move it away to begin a new shutdown."


def read[Decoded](
    path: Path, decode: Callable[[str], Decoded], what: str, remedy: str, limit: int = LIMIT
) -> Decoded | None:
    try:
        raw = read_file(path, limit, private=True)
        return None if raw is None else decode(raw.decode("utf-8"))
    except (ValueError, TypeError, KeyError, RecursionError, OSError) as exc:
        raise ValueError(
            f"{path}: unreadable {what} ({plain(exc)}); it is left as it is. {remedy}"
        ) from None


def write(path: Path, text: str, what: str, limit: int = LIMIT) -> None:
    if len(text.encode("utf-8")) > limit:
        raise ValueError(f"{path}: the {what} would exceed its size limit")
    replace_file(path, text, durable=True)


def load(path: Path, remedy: str = SHUTDOWN_REMEDY) -> Cycle | None:
    return read(path, decode, "cycle record", remedy)


def encode(cycle: Cycle) -> str:
    document = {
        "version": VERSION,
        "id": cycle.id,
        "started_at": cycle.started_at,
        "sessions": [asdict(item) for item in cycle.sessions],
    }
    return json.dumps(document, sort_keys=True) + "\n"


def save(path: Path, cycle: Cycle) -> None:
    write(path, encode(cycle), "cycle record")


def updated(cycle: Cycle, item: Asked) -> Cycle:
    return replace(
        cycle,
        sessions=tuple(
            item if old.session_id == item.session_id else old for old in cycle.sessions
        ),
    )


def with_new(cycle: Cycle, found: Sequence[Asked]) -> Cycle:
    known = {item.session_id for item in cycle.sessions}
    return replace(
        cycle, sessions=(*cycle.sessions, *(i for i in found if i.session_id not in known))
    )
