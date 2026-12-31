import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from slimemold.reviews.waiting_pushes import Push, Record, Records, parse_line
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name

NAME = "waiting-pushed.json"
LOCK = "waiting-pushed.lock"
VERSION = 1
LIMIT = 4 * 1024 * 1024
KEEP_SECONDS = 90 * 86400

type Ident = tuple[str, str, str, str]


@dataclass(frozen=True)
class Pushed:
    id: str
    key: str
    repository: str
    branch: str
    commit: str
    title: str
    to: str | None
    seen_at: float
    notify: bool
    sender: str | None = None

    @property
    def ident(self) -> Ident:
        return (self.key, self.repository.lower(), self.branch, self.commit)

    @property
    def body(self) -> str:
        title = self.title.replace('"', "'")
        return (
            f'{self.key} ("{title}"): the maintainer pushed {self.branch} of '
            f"{self.repository} at {self.commit[:9]}. Open the pull request, then update the "
            f"task. Notice {self.id}."
        )


type Ledger = Mapping[Ident, Pushed]


@dataclass(frozen=True)
class Told:
    title: str
    to: str | None


@dataclass(frozen=True)
class Tasks:
    told: Mapping[str, Told]
    current: bool


@dataclass(frozen=True)
class Seen:
    on_github: Collection[tuple[str, str, str]] = ()
    pulled: Collection[tuple[str, str]] = ()


def ident(key: str, push: Push) -> Ident:
    return (key, push.repository.lower(), push.branch, push.commit)


def recipient(owner: str | None, fallback: str | None) -> str | None:
    return owner if owner is not None and valid_name(owner) else fallback


def followed(entry: Pushed, records: Records, told: Mapping[str, Told]) -> Pushed:
    if not entry.notify or entry.sender is not None:
        return entry
    task, record = told.get(entry.key), records.get(entry.key)
    dropped = (
        record is not None
        and record.read
        and entry.ident not in {ident(entry.key, push) for push in record.pushes}
    )
    if task is None or dropped:
        return replace(entry, notify=False)
    return replace(entry, title=task.title, to=task.to)


def advanced(
    ledger: Ledger,
    records: Records,
    seen: Seen,
    tasks: Tasks,
    now: float,
) -> dict[Ident, Pushed]:
    # Once the first try to send has begun, the message may exist, so it is always finished.
    if tasks.current:
        ledger = {name: followed(entry, records, tasks.told) for name, entry in ledger.items()}
    kept = {
        name: replace(entry, notify=False)
        if entry.notify and entry.sender is None and (name[1], name[3]) in seen.pulled
        else entry
        for name, entry in ledger.items()
    }
    for key, record in records.items():
        for push in record.pushes:
            name = ident(key, push)
            if name in kept:
                continue
            listed = push.pulled or (name[1], name[3]) in seen.pulled
            task = tasks.told.get(key)
            if listed:
                task = Told("", None)
            elif task is None or not record.read or name[1:] not in seen.on_github:
                continue
            kept[name] = Pushed(
                uuid4().hex,
                key,
                push.repository,
                push.branch,
                push.commit,
                task.title,
                task.to,
                now,
                not listed,
            )
    return kept


def pruned(ledger: Ledger, asking: Collection[str], now: float) -> dict[Ident, Pushed]:
    return {
        name: entry
        for name, entry in ledger.items()
        if entry.key in asking or now - entry.seen_at <= KEEP_SECONDS
    }


def finished(record: Record | None) -> bool:
    return (
        record is not None
        and record.read
        and record.whole is True
        and bool(record.pushes)
        and all(push.pulled for push in record.pushes)
    )


def decode(row: object) -> Pushed:
    if not isinstance(row, dict):
        raise TypeError
    entry = Pushed(**row)
    push = Push("/clone", entry.repository, entry.commit, entry.branch)
    if (
        not re.fullmatch(r"[a-f0-9]{32}", entry.id)
        or not isinstance(entry.key, str)
        or not entry.key
        or not isinstance(entry.title, str)
        or parse_line(push.command) != push
        or (entry.to is not None and not valid_name(entry.to))
        or type(entry.seen_at) not in (int, float)
        or not math.isfinite(entry.seen_at)
        or type(entry.notify) is not bool
        or (entry.sender is not None and not valid_name(entry.sender))
    ):
        raise ValueError
    return entry


def load(state: Path) -> dict[Ident, Pushed]:
    raw = read_file(state / NAME, LIMIT, private=True)
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
        if data["version"] != VERSION or not isinstance(data["pushed"], list):
            raise ValueError
        entries = [decode(row) for row in data["pushed"]]
        ledger = {entry.ident: entry for entry in entries}
        if len(ledger) != len(entries):
            raise ValueError
        return ledger
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        raise ValueError("unreadable record of finished pushes") from None


def save(state: Path, ledger: Ledger) -> None:
    data = {"version": VERSION, "pushed": [asdict(entry) for entry in ledger.values()]}
    contents = json.dumps(data) + "\n"
    if len(contents) > LIMIT:
        raise ValueError("too many finished pushes")
    replace_file(state / NAME, contents, durable=True)


def pending(ledger: Ledger) -> Sequence[Pushed]:
    return sorted((e for e in ledger.values() if e.notify), key=lambda e: (e.seen_at, e.ident))
