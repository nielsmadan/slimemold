import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal

from slimemold.fleet_cycle import cycle_record, cycle_start
from slimemold.fleet_cycle.cycle_record import plain
from slimemold.fleet_cycle.cycle_shutdown import Console
from slimemold.runtime import start_record
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.launch_records import Kind, check_directory
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import READ_ERRORS as LAUNCH_READ_ERRORS
from slimemold.runtime.leftover_sessions import Member, member, retried
from slimemold.scheduler.clock_io import Snapshot, identifier

NAME = "cycle.requested.json"
SEEN_NAME = "cycle.requested.seen.json"
VERSION = 1
LIMIT = 1024
SEEN_LIMIT = 64 * 1024
ASKS_WITHIN = 120
BACK = "back"
BACK_WITHIN = 300
BY_HAND = "Run `slimemold cycle start`"


@dataclass(frozen=True)
class Note:
    cycle: str
    asked_at: int | None = None


@dataclass(frozen=True)
class Step:
    event: dict[str, object]
    alert: str | None = None


def decode(text: str) -> Note:
    data = json.loads(text)
    if not isinstance(data, dict) or "version" not in data:
        raise ValueError("unexpected note")
    if data["version"] != VERSION:
        raise ValueError(f"written by another version of this command ({plain(data['version'])})")
    if data.keys() != {"version", "cycle", "asked_at"}:
        raise ValueError("unexpected note")
    cycle_id, asked_at = data["cycle"], data["asked_at"]
    if (
        not isinstance(cycle_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", cycle_id)
        or not (asked_at is None or cycle_record.count(asked_at))
    ):
        raise ValueError("unexpected note")
    return Note(cycle_id, asked_at)


def load(path: Path) -> Note | None:
    try:
        raw = read_file(path, LIMIT, private=True)
        return None if raw is None else decode(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"unreadable {path.name} ({plain(exc)})") from None


def encode(note: Note) -> str:
    document = {"version": VERSION, "cycle": note.cycle, "asked_at": note.asked_at}
    return json.dumps(document, sort_keys=True) + "\n"


def save(path: Path, note: Note) -> None:
    replace_file(path, encode(note), durable=True)


def pending(directory: Path) -> bool:
    return os.path.lexists(directory / NAME)


def decode_seen(text: str) -> tuple[str, int, dict[str, str]]:
    data = json.loads(text)
    if (
        not isinstance(data, dict)
        or data.get("version") != VERSION
        or data.keys() != {"version", "cycle", "asked_at", "returned"}
    ):
        raise ValueError("unexpected seen note")
    cycle_id, asked_at, returned = data["cycle"], data["asked_at"], data["returned"]
    if (
        not isinstance(cycle_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", cycle_id)
        or not cycle_record.count(asked_at)
        or not isinstance(returned, dict)
    ):
        raise ValueError("unexpected seen note")
    verified: dict[str, str] = {}
    for agent, sid in returned.items():
        if not isinstance(agent, str) or not valid_name(agent):
            raise ValueError("unexpected seen note")
        verified[agent] = identifier(sid)
    return cycle_id, asked_at, verified


def load_seen(directory: Path, cycle_id: str, asked_at: int) -> dict[str, str]:
    try:
        raw = read_file(directory / SEEN_NAME, SEEN_LIMIT, private=True)
        if raw is None:
            return {}
        seen_cycle, seen_asked, verified = decode_seen(raw.decode("utf-8"))
    except (OSError, ValueError, TypeError, RecursionError):
        return {}
    return verified if (seen_cycle, seen_asked) == (cycle_id, asked_at) else {}


def save_seen(directory: Path, cycle_id: str, asked_at: int, returned: Mapping[str, str]) -> None:
    document = {
        "version": VERSION,
        "cycle": cycle_id,
        "asked_at": asked_at,
        "returned": dict(sorted(returned.items())),
    }
    text = json.dumps(document, sort_keys=True) + "\n"
    if len(text.encode("utf-8")) <= SEEN_LIMIT:
        replace_file(directory / SEEN_NAME, text, durable=True)


def _drop_path(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        if path.is_symlink() or not path.is_dir():
            raise
        os.replace(path, tempfile.mkdtemp(prefix=f"{path.name}.", dir=path.parent))


def arm(path: Path, cycle_id: str) -> None:
    wanted = Note(cycle_id)
    try:
        armed = load(path) == wanted
    except (OSError, ValueError):
        drop(path)
        armed = False
    if not armed:
        save(path, wanted)
    if path.name == NAME:
        with suppress(OSError):
            _drop_path(path.parent / SEEN_NAME)


def drop(path: Path) -> None:
    _drop_path(path)
    if path.name == NAME:
        with suppress(OSError):
            _drop_path(path.parent / SEEN_NAME)


def launch_state(
    launches_dir: Path, agent: str, session_id: str, asked_at: int
) -> Literal["closed", "open", "none"]:
    if not os.path.lexists(launches_dir):
        return "none"
    try:
        check_directory(launches_dir)
        prefix = f"{agent}."
        with os.scandir(launches_dir) as entries:
            paths = sorted(
                Path(entry.path)
                for entry in entries
                if entry.name.startswith(prefix) and entry.name.endswith(".json")
            )
    except (OSError, ValueError):
        return "open"
    matched: list[Member] = []
    for path in paths:
        try:
            item = retried(partial(member, path))
        except LAUNCH_READ_ERRORS:
            return "open"
        if (
            item.key[0] == agent
            and item.session == session_id
            and item.kind is not Kind.CODEX_TERMINAL
            and item.harness_process.started_at >= asked_at
        ):
            matched.append(item)
    if not matched:
        return "none"
    return "closed" if all(item.ended_at is not None for item in matched) else "open"


def _start_record_for(directory: Path, agent: str) -> tuple[start_record.StartRecord | None, bool]:
    try:
        return start_record.load(directory, agent), False
    except (OSError, ValueError, RecursionError):
        return None, True


class _Evidence:
    def __init__(self, directory: Path, cycle_id: str, asked_at: int, seen: dict[str, str]) -> None:
        self.directory = directory
        self.cycle_id = cycle_id
        self.asked_at = asked_at
        self.seen = seen
        self.exited: list[str] = []
        self.dirty = False

    def note_live(self, agent: str, session_id: str) -> None:
        if self.seen.get(agent) != session_id:
            self.seen[agent] = session_id
            self.dirty = True

    def exited_session(self, agent: str, view: Snapshot, earlier: frozenset[str]) -> str | None:
        cycle_cause = f"cycle {self.cycle_id[:8]}"
        rec, unreadable = _start_record_for(self.directory, agent)
        if rec is not None and rec.created_at >= self.asked_at and rec.state != "live":
            return None
        launches_dir = self.directory / "launches"
        seen_sid = self.seen.get(agent)
        if (
            seen_sid is not None
            and seen_sid not in earlier
            and (rec is None or rec.created_at < self.asked_at or rec.session_id == seen_sid)
            and view.ended in (None, seen_sid)
        ):
            state = launch_state(launches_dir, agent, seen_sid, self.asked_at)
            if state != "open" and (view.ended == seen_sid or state == "closed"):
                return seen_sid
        if unreadable:
            return None
        if (
            rec is not None
            and rec.agent == agent
            and rec.state == "live"
            and rec.session_id is not None
            and rec.session_id not in earlier
            and rec.source == "cycle"
            and rec.cause == cycle_cause
            and rec.created_at >= self.asked_at
            and view.cause in (None, cycle_cause, f"start {rec.attempt_id}")
            and view.ended in (None, rec.session_id)
        ):
            state = launch_state(launches_dir, agent, rec.session_id, self.asked_at)
            if state != "open" and (view.ended == rec.session_id or state == "closed"):
                return rec.session_id
        if (
            rec is None
            and view.codex
            and view.ended is not None
            and view.ended not in earlier
            and view.cause == cycle_cause
            and launch_state(launches_dir, agent, view.ended, self.asked_at) == "closed"
        ):
            return view.ended
        return None

    def set_exited(self, agents: Sequence[str]) -> None:
        self.exited = list(agents)


def gave_up(directory: Path, status: str, exc: Exception) -> Step:
    why = plain(exc)
    try:
        drop(directory / NAME)
    except OSError as stuck:
        return Step({"status": status, "reason": plain(f"its note stays ({stuck}); {why}")})
    return Step(
        {"status": status, "reason": why},
        f"The clock's start after the requested shutdown failed: {why.rstrip('.')}. "
        f"It does not go on with it. {BY_HAND} to see which agents are running.",
    )


def concluded(
    note: Note, status: int, verdict: str, now: int, exited: Sequence[str] = ()
) -> Step | None:
    advice = verdict.replace(cycle_start.AGAIN, BY_HAND)
    extra: dict[str, object] = {"exited": list(exited)} if exited else {}
    if status == 0:
        lead = (
            "The clock's start after the requested shutdown is complete, though some returned "
            "agents have since exited (exit reason unknown)."
            if exited
            else "The clock's start after the requested shutdown is complete."
        )
        return Step(
            {"cycle": note.cycle, "status": BACK, "reason": verdict, **extra},
            f"{lead} {advice}",
        )
    if note.asked_at is not None and 0 <= now - note.asked_at < BACK_WITHIN:
        return None
    return Step(
        {"cycle": note.cycle, "status": "overdue", "reason": verdict, **extra},
        f"The clock's start after the requested shutdown is not complete after {BACK_WITHIN} "
        f"seconds, and it does not go on with it. {advice}",
    )


def step(  # noqa: PLR0913
    services: cycle_start.Starter,
    directory: Path,
    console: Console,
    run: str,
    held: Callable[[], str | None],
    *,
    only_recheck: bool = False,
) -> Step | None:
    path = directory / NAME
    try:
        note = load(path)
    except ValueError as exc:
        drop(path)
        return Step({"status": "ignored", "reason": plain(exc)})
    if note is None:
        return None
    if only_recheck and note.asked_at is None:
        return None
    record = cycle_record.load(directory / cycle_record.NAME, cycle_start.NO_RECORD_REMEDY)
    if record is None or record.id != note.cycle:
        drop(path)
        reason = "the shutdown it names is no longer the one on record"
        return Step({"cycle": note.cycle, "status": "ignored", "reason": reason})
    now = int(console.now())
    asking = note.asked_at is None
    if asking:
        note = replace(note, asked_at=now)
        save(path, note)
    assert note.asked_at is not None  # noqa: S101
    seen = {} if asking else load_seen(directory, note.cycle, note.asked_at)
    evidence = _Evidence(directory, note.cycle, note.asked_at, seen)
    pace = replace(console, wait=0, ask_within=ASKS_WITHIN if asking else 0)
    status, verdict = cycle_start.start(services, directory, pace, run, held, evidence=evidence)
    found = concluded(note, status, verdict, now, exited=evidence.exited)
    if found is not None:
        drop(path)
        return found
    if evidence.dirty:
        with suppress(OSError, ValueError):
            save_seen(directory, note.cycle, note.asked_at, evidence.seen)
    return Step({"cycle": note.cycle, "status": "requested"}) if asking else None
