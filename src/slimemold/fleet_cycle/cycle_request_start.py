import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from slimemold.fleet_cycle import cycle_record, cycle_start
from slimemold.fleet_cycle.cycle_record import plain
from slimemold.fleet_cycle.cycle_shutdown import Console
from slimemold.runtime.files import read_file, replace_file

NAME = "cycle.requested.json"
VERSION = 1
LIMIT = 1024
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


def arm(path: Path, cycle_id: str) -> None:
    wanted = Note(cycle_id)
    try:
        armed = load(path) == wanted
    except (OSError, ValueError):
        drop(path)
        armed = False
    if not armed:
        save(path, wanted)


def drop(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        if path.is_symlink() or not path.is_dir():
            raise
        os.replace(path, tempfile.mkdtemp(prefix=f"{path.name}.", dir=path.parent))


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


def concluded(note: Note, status: int, verdict: str, now: int) -> Step | None:
    advice = verdict.replace(cycle_start.AGAIN, BY_HAND)
    if status == 0:
        return Step(
            {"cycle": note.cycle, "status": BACK, "reason": verdict},
            f"The clock's start after the requested shutdown is complete. {advice}",
        )
    if note.asked_at is not None and 0 <= now - note.asked_at < BACK_WITHIN:
        return None
    return Step(
        {"cycle": note.cycle, "status": "overdue", "reason": verdict},
        f"The clock's start after the requested shutdown is not complete after {BACK_WITHIN} "
        f"seconds, and it does not go on with it. {advice}",
    )


def step(
    services: cycle_start.Starter,
    directory: Path,
    console: Console,
    run: str,
    held: Callable[[], str | None],
) -> Step | None:
    path = directory / NAME
    try:
        note = load(path)
    except ValueError as exc:
        drop(path)
        return Step({"status": "ignored", "reason": plain(exc)})
    if note is None:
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
    pace = replace(console, wait=0, ask_within=ASKS_WITHIN if asking else 0)
    status, verdict = cycle_start.start(services, directory, pace, run, held)
    found = concluded(note, status, verdict, now)
    if found is not None:
        drop(path)
        return found
    return Step({"cycle": note.cycle, "status": "requested"}) if asking else None
