import hashlib
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from slimemold.reviews import poll_stalled, task_list
from slimemold.reviews.poll_delivery import MORE, TRIES
from slimemold.reviews.poll_memory import Notice
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.sessions import terminal

CONFIG = "ready-tasks.toml"
NAME = "poll-ready-tasks.json"
FREE_NAME = "poll-ready-tasks-free.json"
LOCK = "ready-tasks.lock"
KIND = "ready-task"
FORMAT = poll_stalled.Format(KIND, re.compile(r"[0-9a-f]{64}\.(?P<owner>[a-z0-9][a-z0-9_-]{0,63})"))
EXPECTED = (
    "expected only list_command, owner_field and absent_minutes (a whole number of at least 1)"
)
BELLHOP_ID = re.compile(r"bh_[0-9a-f]{12}")
BELLHOP_KEY = re.compile(r"slimemold-ready-[0-9a-f]{32}")
FREE_KEYS = frozenset({"version", "free", "receipts"})
RECEIPT_KEYS = frozenset({"to", "repo", "mark", "session", "key", "message", "text", "tries"})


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
    linked: bool = False
    waiting: bool = False


def read(config: Settings, env: Mapping[str, str]) -> dict[str, Task]:
    tasks: dict[str, Task] = {}
    rows = task_list.rows(config.command, env)
    try:
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError
            uid, key, fields = row.get("uid"), row.get("key"), row.get("fields", {})
            depends_on = row.get("depends_on", [])
            waits = row.get("waits", [])
            if (
                not isinstance(uid, str)
                or not uid.strip()
                or not isinstance(key, str)
                or not task_list.KEY.fullmatch(key)
                or not isinstance(fields, dict)
                or not isinstance(depends_on, list)
                or not isinstance(waits, list)
            ):
                raise ValueError
            owner = fields.get(config.field)
            if owner is not None and not isinstance(owner, str):
                raise ValueError
            digest = hashlib.sha256(uid.encode()).hexdigest()
            if digest in tasks:
                raise ValueError
            tasks[digest] = Task(
                key,
                owner if owner and valid_name(owner) else None,
                linked=bool(depends_on),
                waiting=bool(waits),
            )
    except (TypeError, ValueError):
        raise task_list.ReadError("invalid list output") from None
    return tasks


@dataclass(frozen=True)
class Receipt:
    to: str
    repo: str
    mark: str
    session: str
    key: str
    message: str | None
    text: str
    tries: int = 0

    def notice(self) -> Notice:
        return Notice(self.to, KIND, self.repo, None, self.mark, tries=self.tries)


@dataclass(frozen=True)
class Ledger:
    base: poll_stalled.Ledger = field(default_factory=poll_stalled.Ledger)
    free: frozenset[str] | None = None
    receipts: tuple[Receipt, ...] = ()

    @property
    def absent(self) -> Mapping[str, int]:
        return self.base.absent

    @property
    def marks(self) -> Mapping[str, poll_stalled.Mark]:
        return self.base.marks

    @property
    def pending(self) -> tuple[Notice, ...]:
        return self.base.pending


@dataclass(frozen=True)
class View:
    tasks: Mapping[str, Task]
    recipients: frozenset[str]
    activity: poll_stalled.Activity | None
    now: int
    minutes: int

    def running_session(self, owner: str | None) -> str | None:
        if owner is None or self.activity is None:
            return None
        session = self.activity.sessions.get(owner)
        return session.session_id if session is not None and session.present else None

    def is_running(self, owner: str | None) -> bool:
        return self.running_session(owner) is not None


def advance(ledger: Ledger, view: View) -> tuple[Ledger, tuple[Notice, ...]]:
    sessions = view.activity.sessions if view.activity else {}
    absent = {
        name: min(ledger.absent.get(name, view.now), view.now)
        for name, session in sessions.items()
        if session.phase == terminal.NOT_RUNNING
    }
    off = {name for name, since in absent.items() if view.now - since >= view.minutes * 60}
    running = {
        name
        for name, session in sessions.items()
        if session.present and session.session_id is not None
    }
    eligible = {uid: task for uid, task in view.tasks.items() if not task.waiting}
    marks = {key: mark for key, mark in ledger.marks.items() if key.partition(".")[0] in eligible}
    free = (
        frozenset(uid for uid, task in eligible.items() if task.linked)
        if ledger.free is None
        else ledger.free
    )
    receipts = [n for n in ledger.pending if n.message is not None]
    written = {n.mark for n in receipts} | {r.mark for r in ledger.receipts}
    unsent = {
        n.mark: n
        for n in ledger.pending
        if n.message is None and n.mark.partition(".")[0] in eligible and n.tries
    }
    ready: list[Notice] = []
    for uid, task in sorted(eligible.items(), key=lambda item: item[1].key):
        if task.owner is None or task.owner not in view.recipients:
            continue
        if task.owner not in off and not (
            task.owner in running and task.linked and uid not in free
        ):
            continue
        mark = f"{uid}.{task.owner}"
        if mark in marks or mark in written:
            continue
        previous = unsent.pop(mark, None)
        ready.append(
            Notice(task.owner, KIND, task.key, None, mark, tries=previous.tries if previous else 0)
        )
    base = poll_stalled.Ledger(absent, marks, (*receipts, *unsent.values(), *ready))
    return Ledger(base, free, ledger.receipts), tuple(ready)


def settled(
    ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice], now: int
) -> Ledger:
    base = poll_stalled.settled(ledger.base, pending, finished, now)
    free = (
        ledger.free | {notice.mark.partition(".")[0] for notice in finished}
        if ledger.free is not None
        else None
    )
    return replace(ledger, base=base, free=free)


def body(notices: Sequence[Notice], waiting: int, *, running: bool = False) -> str:
    heading = (
        "From the clock: these tasks have no outstanding prerequisites and are ready to start."
        if running
        else "From the clock: these tasks are ready for you to start."
    )
    return "\n".join(
        [
            heading,
            *(f"- {n.repo}" for n in notices),
            *([MORE.format(count=waiting)] if waiting else []),
        ]
    )


def receipt_of(value: object) -> Receipt:
    if not isinstance(value, dict) or value.keys() != RECEIPT_KEYS:
        raise ValueError
    to, repo, mark = value["to"], value["repo"], value["mark"]
    session, key, message, text, tries = (
        value["session"],
        value["key"],
        value["message"],
        value["text"],
        value["tries"],
    )
    if (
        not isinstance(to, str)
        or not isinstance(repo, str)
        or not isinstance(mark, str)
        or not isinstance(session, str)
        or not session.strip()
        or not isinstance(key, str)
        or not BELLHOP_KEY.fullmatch(key)
        or not (message is None or (isinstance(message, str) and BELLHOP_ID.fullmatch(message)))
        or not isinstance(text, str)
        or not text
        or type(tries) is not int
        or not 0 <= tries < TRIES
    ):
        raise ValueError
    match = FORMAT.revision.fullmatch(mark)
    if match is None or to != match["owner"] or not task_list.KEY.fullmatch(repo):
        raise ValueError
    return Receipt(to, repo, mark, session, key, message, text, tries)


def load_free(path: Path) -> tuple[frozenset[str] | None, tuple[Receipt, ...]]:
    raw = read_file(path, poll_stalled.LIMIT)
    if raw is None:
        return None, ()
    try:
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or data.keys() != FREE_KEYS
            or type(data["version"]) is not int
            or data["version"] != 1
            or not isinstance(data["free"], list)
            or not all(
                isinstance(uid, str) and task_list.DIGEST.fullmatch(uid) for uid in data["free"]
            )
            or len(set(data["free"])) != len(data["free"])
            or not isinstance(data["receipts"], list)
        ):
            raise ValueError
        receipts = tuple(receipt_of(row) for row in data["receipts"])
        if len({r.mark for r in receipts}) != len(receipts):
            raise ValueError
        return frozenset(data["free"]), receipts
    except (TypeError, ValueError, RecursionError):
        raise ValueError(f"{path.name}: unreadable {KIND} baseline; nothing is sent") from None


def save_free(path: Path, free: frozenset[str], receipts: Sequence[Receipt]) -> None:
    rows = [asdict(r) for r in receipts]
    for row in rows:
        receipt_of(row)
    payload = {"version": 1, "free": sorted(free), "receipts": rows}
    text = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    if len(text) > poll_stalled.LIMIT:
        raise ValueError(f"{path.name}: {KIND} baseline exceeds its size limit")
    replace_file(path, text)


def load(path: Path) -> Ledger:
    base = poll_stalled.load(path, FORMAT)
    free, receipts = load_free(path.with_name(FREE_NAME))
    return Ledger(base, free, receipts)


def save(path: Path, ledger: Ledger) -> None:
    poll_stalled.save(path, ledger.base, FORMAT)
    if ledger.free is not None or ledger.receipts:
        save_free(path.with_name(FREE_NAME), ledger.free or frozenset(), ledger.receipts)
