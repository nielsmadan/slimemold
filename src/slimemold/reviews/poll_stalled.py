import hashlib
import json
import os
import re
import stat
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from slimemold.diagnostics.alerts import counted
from slimemold.reviews import task_list, work
from slimemold.reviews.poll_delivery import MORE, TRIES
from slimemold.reviews.poll_memory import Notice, pending_notice
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.journal import message_id
from slimemold.sessions import terminal

CONFIG = "stalled-tasks.toml"
NAME = "poll-stalled-tasks.json"
LOCK = "stalled-tasks.lock"
KIND = "stalled-task"
HOUR = 3600
LIMIT = 8 * 1024 * 1024
RULE_LIMIT = 4096
MICROSECOND = 1_000_000
RECEIPT_GROWTH = len('"cb_000000000000"') - len("null")
REVISION = re.compile(r"([0-9a-f]{64})\.(0|[1-9][0-9]{0,17})\.([a-z0-9][a-z0-9_-]{0,63})")
OUTSIDE, TOLD, EXHAUSTED = "outside", "told", "exhausted"


def settings(path: Path) -> int | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"{path}: expected a regular rule file")
        raw = stream.read(RULE_LIMIT + 1)
    if len(raw) > RULE_LIMIT:
        raise ValueError(f"{path}: rule file exceeds its size limit")
    data = tomllib.loads(raw.decode("utf-8"))
    hours = data.get("quiet_hours")
    if data.keys() != {"quiet_hours"} or type(hours) is not int or hours < 1:
        raise ValueError(f"{path}: expected only quiet_hours, a whole number of at least 1")
    return hours


@dataclass(frozen=True)
class Task:
    uid: str
    key: str | None
    owner: str | None
    updated_us: int | None
    phase: str

    @property
    def in_progress(self) -> bool:
        return self.phase == work.IN_PROGRESS

    @property
    def revision(self) -> str | None:
        if self.owner is None or self.updated_us is None:
            return None
        text = f"{self.uid}.{self.updated_us}.{self.owner}"
        return text if REVISION.fullmatch(text) else None


def tasks(found: work.Tasks) -> dict[str, Task]:
    return {
        uid: Task(uid, row.safe_key, row.owner, row.updated_us, row.task.phase)
        for raw, row in found.identified.items()
        for uid in (hashlib.sha256(raw.encode()).hexdigest(),)
    }


@dataclass(frozen=True)
class Session:
    phase: str
    since: int | None = None
    present: bool = False


@dataclass(frozen=True)
class Activity:
    sessions: Mapping[str, Session]
    busy: frozenset[str]


@dataclass(frozen=True)
class Mark:
    at: int
    reason: str


@dataclass(frozen=True)
class Ledger:
    absent: Mapping[str, int] = field(default_factory=dict)
    marks: Mapping[str, Mark] = field(default_factory=dict)
    pending: tuple[Notice, ...] = ()


def quiet(since: int | None, now: int, hours: int) -> bool:
    return since is not None and 0 <= since <= now - hours * HOUR


def absence(
    earlier: Mapping[str, int], agents: frozenset[str], activity: Activity | None, now: int
) -> dict[str, int]:
    kept = {name: since for name, since in earlier.items() if name in agents}
    for name, session in () if activity is None else activity.sessions.items():
        if session.phase == terminal.NOT_RUNNING:
            if name not in kept or kept[name] > now:
                kept[name] = now
        elif session.present:
            kept.pop(name, None)
    return kept


def idle_agents(
    activity: Activity | None, absent: Mapping[str, int], now: int, hours: int
) -> frozenset[str]:
    if activity is None:
        return frozenset()
    return frozenset(
        name
        for name, session in activity.sessions.items()
        if name not in activity.busy
        and (
            (session.phase == "idle" and quiet(session.since, now, hours))
            or (session.phase == terminal.NOT_RUNNING and quiet(absent.get(name), now, hours))
        )
    )


def keep_revision(revision: str, listed: Mapping[str, Task]) -> bool:
    uid, updated, owner = revision.split(".")
    task = listed.get(uid)
    return task is not None and (
        task.phase in (work.IN_PROGRESS, terminal.UNKNOWN)
        and task.updated_us in (None, int(updated))
        and task.owner in (None, owner)
    )


@dataclass(frozen=True)
class View:
    tasks: Mapping[str, Task]
    agents: frozenset[str]
    recipients: frozenset[str]
    activity: Activity | None
    now: int
    hours: int


def advance(ledger: Ledger, view: View) -> tuple[Ledger, tuple[Notice, ...]]:
    absent = absence(ledger.absent, view.agents, view.activity, view.now)
    idle = idle_agents(view.activity, absent, view.now, view.hours)
    marks = {rev: mark for rev, mark in ledger.marks.items() if keep_revision(rev, view.tasks)}
    counts = Counter((task.owner, task.key) for task in view.tasks.values())
    receipts = [n for n in ledger.pending if n.message is not None]
    written = {n.mark for n in receipts}
    unsent = {
        n.mark: n for n in ledger.pending if n.message is None and keep_revision(n.mark, view.tasks)
    }
    ready: list[Notice] = []
    for task in sorted(view.tasks.values(), key=lambda t: (t.updated_us or 0, t.key or "", t.uid)):
        if not (
            task.in_progress
            and task.owner in idle
            and task.key is not None
            and counts[task.owner, task.key] == 1
            and (revision := task.revision) is not None
            and quiet(task.updated_us, view.now * MICROSECOND, view.hours * MICROSECOND)
            and revision not in written
        ):
            continue
        last = marks.get(revision)
        if last is not None and last.reason != OUTSIDE:
            continue
        if task.owner not in view.recipients:
            marks.setdefault(revision, Mark(view.now, OUTSIDE))
            continue
        previous = unsent.pop(revision, None)
        ready.append(
            Notice(
                task.owner, KIND, task.key, None, revision, tries=previous.tries if previous else 0
            )
        )
    return Ledger(
        absent, marks, (*receipts, *(n for n in unsent.values() if n.tries), *ready)
    ), tuple(ready)


def settled(
    ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice], now: int
) -> Ledger:
    marks = dict(ledger.marks)
    for notice in finished:
        marks[notice.mark] = Mark(now, EXHAUSTED if notice.tries >= TRIES else TOLD)
    return replace(ledger, pending=pending, marks=marks)


def hours_old(notice: Notice, now: int) -> int:
    updated = int(notice.mark.split(".")[1])
    return (now * MICROSECOND - updated) // (HOUR * MICROSECOND)


def body(notices: Sequence[Notice], waiting: int, now: int) -> str:
    lines = [f"- {n.repo}: last updated {counted(hours_old(n, now), 'hour')} ago" for n in notices]
    return "\n".join(
        [
            "From the clock: these tasks are in progress and have not been updated recently.",
            *lines,
            *([MORE.format(count=waiting)] if waiting else []),
            "For each task, continue it, mark it blocked with the reason, or close it.",
        ]
    )


def second(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def mark_of(data: object) -> Mark:
    if not isinstance(data, dict) or data.keys() != {"at", "reason"}:
        raise ValueError
    if (reason := data["reason"]) not in (OUTSIDE, TOLD, EXHAUSTED):
        raise ValueError
    return Mark(second(data["at"]), reason)


@dataclass(frozen=True)
class Format:
    kind: str
    revision: re.Pattern[str]


STALLED = Format(KIND, REVISION)


def notice_of(value: object, format_: Format) -> Notice:
    notice = pending_notice(value)
    match = format_.revision.fullmatch(notice.mark)
    if (
        match is None
        or not isinstance(notice.to, str)
        or not valid_name(notice.to)
        or (format_ == STALLED and notice.to != match[3])
        or notice.kind != format_.kind
        or not task_list.KEY.fullmatch(notice.repo)
        or notice.number is not None
        or notice.key is not None
        or type(notice.tries) is not int
        or not 0 <= notice.tries < TRIES
    ):
        raise ValueError
    if notice.message is not None:
        message_id(notice.message)
    return notice


def load(path: Path, format_: Format = STALLED) -> Ledger:
    raw = read_file(path, LIMIT)
    if raw is None:
        return Ledger()
    try:
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or data.keys() != {"version", "absent", "marks", "pending"}
            or type(data["version"]) is not int
            or data["version"] != 1
            or not isinstance(data["absent"], dict)
            or not all(map(valid_name, data["absent"]))
            or not isinstance(data["marks"], dict)
            or not all(map(format_.revision.fullmatch, data["marks"]))
            or not isinstance(data["pending"], list)
        ):
            raise ValueError
        pending = tuple(notice_of(n, format_) for n in data["pending"])
        if len({n.mark for n in pending}) != len(pending):
            raise ValueError
        return Ledger(
            {name: second(at) for name, at in data["absent"].items()},
            {revision: mark_of(row) for revision, row in data["marks"].items()},
            pending,
        )
    except (TypeError, ValueError, RecursionError):
        raise ValueError(
            f"{path.name}: unreadable {format_.kind} ledger; nothing is sent"
        ) from None


def save(path: Path, ledger: Ledger, format_: Format = STALLED) -> None:
    data = asdict(ledger)
    for value in data["pending"]:
        notice_of(value, format_)
    text = json.dumps({"version": 1, **data}, sort_keys=True, separators=(",", ":")) + "\n"
    reserve = RECEIPT_GROWTH * sum(n.message is None for n in ledger.pending)
    if len(text) + reserve > LIMIT:
        raise ValueError(f"{path.name}: {format_.kind} ledger exceeds its size limit")
    replace_file(path, text)
