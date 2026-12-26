import hashlib
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from slimemold.reviews import poll_stalled, task_list
from slimemold.reviews.poll_delivery import MORE
from slimemold.reviews.poll_memory import Notice
from slimemold.runtime.files import read_file
from slimemold.runtime.layout import valid_name
from slimemold.sessions import terminal

CONFIG = "ready-tasks.toml"
NAME = "poll-ready-tasks.json"
LOCK = "ready-tasks.lock"
KIND = "ready-task"
FORMAT = poll_stalled.Format(KIND, re.compile(r"[0-9a-f]{64}\.(?P<owner>[a-z0-9][a-z0-9_-]{0,63})"))
EXPECTED = (
    "expected only list_command, owner_field and absent_minutes (a whole number of at least 1)"
)


@dataclass(frozen=True)
class Settings:
    command: tuple[str, ...]
    field: str
    minutes: int


def settings(path: Path) -> Settings | None:
    raw = read_file(path, 48 * 1024, follow=True)
    if raw is None:
        return None
    data = tomllib.loads(raw.decode())
    field, minutes = data.get("owner_field"), data.get("absent_minutes")
    if (
        data.keys() != {"list_command", "owner_field", "absent_minutes"}
        or not isinstance(field, str)
        or not field.strip()
        or type(minutes) is not int
        or minutes < 1
    ):
        raise ValueError(EXPECTED)
    return Settings(task_list.argv(data["list_command"], EXPECTED), field, minutes)


@dataclass(frozen=True)
class Task:
    key: str
    owner: str | None


def read(config: Settings, env: Mapping[str, str]) -> dict[str, Task]:
    tasks: dict[str, Task] = {}
    rows = task_list.rows(config.command, env)
    try:
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError
            uid, key, fields = row.get("uid"), row.get("key"), row.get("fields", {})
            if (
                not isinstance(uid, str)
                or not uid.strip()
                or not isinstance(key, str)
                or not task_list.KEY.fullmatch(key)
                or not isinstance(fields, dict)
            ):
                raise ValueError
            owner = fields.get(config.field)
            if owner is not None and not isinstance(owner, str):
                raise ValueError
            digest = hashlib.sha256(uid.encode()).hexdigest()
            if digest in tasks:
                raise ValueError
            tasks[digest] = Task(key, owner if owner and valid_name(owner) else None)
    except (TypeError, ValueError):
        raise task_list.ReadError("invalid list output") from None
    return tasks


@dataclass(frozen=True)
class View:
    tasks: Mapping[str, Task]
    recipients: frozenset[str]
    activity: poll_stalled.Activity | None
    now: int
    minutes: int


def advance(
    ledger: poll_stalled.Ledger, view: View
) -> tuple[poll_stalled.Ledger, tuple[Notice, ...]]:
    sessions = view.activity.sessions if view.activity else {}
    absent = {
        name: min(ledger.absent.get(name, view.now), view.now)
        for name, session in sessions.items()
        if session.phase == terminal.NOT_RUNNING
    }
    off = {name for name, since in absent.items() if view.now - since >= view.minutes * 60}
    marks = {key: mark for key, mark in ledger.marks.items() if key.partition(".")[0] in view.tasks}
    receipts = [n for n in ledger.pending if n.message is not None]
    written = {n.mark for n in receipts}
    unsent = {
        n.mark: n
        for n in ledger.pending
        if n.message is None and n.mark.partition(".")[0] in view.tasks and n.tries
    }
    ready: list[Notice] = []
    for uid, task in sorted(view.tasks.items(), key=lambda item: item[1].key):
        if task.owner not in off or task.owner not in view.recipients:
            continue
        mark = f"{uid}.{task.owner}"
        if mark in marks or mark in written:
            continue
        previous = unsent.pop(mark, None)
        ready.append(
            Notice(task.owner, KIND, task.key, None, mark, tries=previous.tries if previous else 0)
        )
    return poll_stalled.Ledger(absent, marks, (*receipts, *unsent.values(), *ready)), tuple(ready)


def body(notices: Sequence[Notice], waiting: int) -> str:
    return "\n".join(
        [
            "From the clock: these tasks are ready for you to start.",
            *(f"- {n.repo}" for n in notices),
            *([MORE.format(count=waiting)] if waiting else []),
        ]
    )
