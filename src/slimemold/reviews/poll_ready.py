import hashlib
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from slimemold.providers import pace as pace_state
from slimemold.providers import pace_config, pace_notices, provider_record, provider_started
from slimemold.reviews import poll_stalled, task_list
from slimemold.reviews.poll_delivery import MORE, TRIES
from slimemold.reviews.poll_memory import Notice
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.sessions import terminal
from slimemold.spores import spore_levels

CONFIG = "ready-tasks.toml"
NAME = "poll-ready-tasks.json"
FREE_NAME = "poll-ready-tasks-free.json"
LOCK = "ready-tasks.lock"
KIND = "ready-task"
FORMAT = poll_stalled.Format(KIND, re.compile(r"[0-9a-f]{64}\.(?P<owner>[a-z0-9][a-z0-9_-]{0,63})"))
EXPECTED = (
    "expected only list_command, owner_field, absent_minutes (a whole number of at least 1) "
    "and optional [pace]"
)
PACE_EXPECTED = (
    "[pace]: expected slow and stop priority lists, optional ok priority list, "
    "and optional priority_field; or dispatch_high and optional priority_field"
)
BELLHOP_ID = re.compile(r"bh_[0-9a-f]{12}")
BELLHOP_KEY = re.compile(r"slimemold-ready-[0-9a-f]{32}")
FREE_KEYS = frozenset({"version", "free", "receipts"})
RECEIPT_KEYS = frozenset({"to", "repo", "mark", "session", "key", "message", "text", "tries"})


@dataclass(frozen=True)
class PacePolicy:
    priority_field: str = "priority"
    ok: frozenset[str] | None = None
    slow: frozenset[str] = frozenset()
    stop: frozenset[str] = frozenset()

    def allows(self, level: str, priority: str | None) -> bool:
        allowed = {"ok": self.ok, "slow": self.slow, "stop": self.stop}.get(level)
        if allowed is None:
            return level == "ok"
        return priority is not None and priority in allowed


@dataclass(frozen=True)
class RoomPolicy:
    priority_field: str
    high: frozenset[str]


@dataclass(frozen=True)
class Settings:
    command: tuple[str, ...]
    field: str
    minutes: int
    pace: PacePolicy | RoomPolicy | None = None


def _priorities(value: object, key: str) -> frozenset[str]:
    if (
        not isinstance(value, list)
        or not all(
            isinstance(item, str) and bool(item) and item == item.strip() and "\x00" not in item
            for item in value
        )
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"[pace].{key}: expected a list of distinct non-empty priority names")
    return frozenset(value)


def _pace_policy(value: object) -> PacePolicy | RoomPolicy:
    by_room = isinstance(value, dict) and "dispatch_high" in value
    required = {"dispatch_high"} if by_room else {"slow", "stop"}
    optional = {"priority_field"} if by_room else {"priority_field", "ok"}
    if (
        not isinstance(value, dict)
        or not required <= value.keys()
        or value.keys() - (required | optional)
    ):
        raise ValueError(PACE_EXPECTED)
    priority_field = value.get("priority_field", "priority")
    if (
        not isinstance(priority_field, str)
        or not priority_field
        or priority_field != priority_field.strip()
        or "\x00" in priority_field
    ):
        raise ValueError("[pace].priority_field: expected a non-empty field name")
    if by_room:
        return RoomPolicy(priority_field, _priorities(value["dispatch_high"], "dispatch_high"))
    ok = _priorities(value["ok"], "ok") if "ok" in value else None
    slow = _priorities(value["slow"], "slow")
    stop = _priorities(value["stop"], "stop")
    return PacePolicy(priority_field, ok, slow, stop)


def settings(path: Path) -> Settings | None:
    raw = read_file(path, 48 * 1024, follow=True)
    if raw is None:
        return None
    data = tomllib.loads(raw.decode())
    field, minutes = data.get("owner_field"), data.get("absent_minutes")
    required = {"list_command", "owner_field", "absent_minutes"}
    if (
        not required <= data.keys()
        or data.keys() - (required | {"pace"})
        or not isinstance(field, str)
        or not field.strip()
        or type(minutes) is not int
        or minutes < 1
    ):
        raise ValueError(EXPECTED)
    pace = _pace_policy(data["pace"]) if "pace" in data else None
    return Settings(task_list.argv(data["list_command"], EXPECTED), field, minutes, pace)


@dataclass(frozen=True)
class Task:
    key: str
    owner: str | None
    linked: bool = False
    waiting: bool = False
    priority: str | None = None
    priority_invalid: bool = False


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
            priority: str | None = None
            priority_invalid = False
            if config.pace is not None:
                raw_priority = row.get(config.pace.priority_field)
                if raw_priority is not None and not isinstance(raw_priority, str):
                    priority_invalid = True
                elif isinstance(raw_priority, str) and raw_priority.strip():
                    priority = raw_priority.strip()
            digest = hashlib.sha256(uid.encode()).hexdigest()
            if digest in tasks:
                raise ValueError
            tasks[digest] = Task(
                key,
                owner if owner and valid_name(owner) else None,
                linked=bool(depends_on),
                waiting=bool(waits),
                priority=priority,
                priority_invalid=priority_invalid,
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
class PaceGate:
    policy: PacePolicy
    levels: Mapping[str, str] = field(default_factory=dict)
    held: frozenset[str] = frozenset()
    errors: Mapping[str, str] = field(default_factory=dict)

    def allows(self, owner: str, priority: str | None) -> bool:
        if owner in self.errors or owner in self.held:
            return False
        level = self.levels.get(owner)
        if level is None:
            return True
        return self.policy.allows(level, priority)


def pace_gate(
    policy: PacePolicy,
    config_dir: Path,
    state_dir: Path,
    agents: Sequence[str],
    now: float,
) -> PaceGate:
    try:
        pace_settings = pace_config.load_settings(config_dir / pace_config.CONFIG)
        if pace_settings is None:
            raise ValueError(
                f"{pace_config.CONFIG}: missing pace config required by ready-tasks [pace]"
            )
        standings = pace_state.standings_for(pace_state.load(state_dir), pace_settings, now)
        history = provider_started.read(config_dir)
        record = provider_record.load(config_dir)
    except (ValueError, OSError) as exc:
        return PaceGate(policy, errors=dict.fromkeys(agents, str(exc)))
    levels: dict[str, str] = {}
    held: set[str] = set()
    errors: dict[str, str] = {}
    for agent in agents:
        changes = () if history is None else history.get(agent, ())
        if not changes:
            errors[agent] = f"{agent}: rendered provider assignment is missing"
            continue
        since, provider = changes[-1]
        if since > now:
            errors[agent] = f"{agent}: rendered provider assignment is not settled"
            continue
        if provider is None:
            if agent in record.waiting:
                held.add(agent)
            else:
                errors[agent] = f"{agent}: rendered provider assignment is changing"
            continue
        if provider not in pace_settings.subscriptions:
            continue
        standing = standings.get(provider)
        if standing is not None and pace_notices.current(standing, now):
            levels[agent] = standing.level
    return PaceGate(policy, levels, frozenset(held), errors)


@dataclass(frozen=True)
class RoomGate:
    policy: RoomPolicy
    room: spore_levels.Room | None = None
    error: str | None = None

    def refusal(self, priority: str | None) -> str | None:
        if self.room is None:
            return None
        return self.room.high if priority in self.policy.high else self.room.normal


def room_gate(
    policy: RoomPolicy, agents_dir: Path, config_dir: Path, state_dir: Path, now: float
) -> RoomGate:
    try:
        return RoomGate(policy, spore_levels.room(agents_dir, config_dir, state_dir, now))
    except (ValueError, OSError) as exc:
        return RoomGate(policy, error=str(exc))


@dataclass(frozen=True)
class View:
    tasks: Mapping[str, Task]
    recipients: frozenset[str]
    activity: poll_stalled.Activity | None
    now: int
    minutes: int
    pace: PaceGate | RoomGate | None = None

    def running_session(self, owner: str | None) -> str | None:
        if owner is None or self.activity is None:
            return None
        session = self.activity.sessions.get(owner)
        return session.session_id if session is not None and session.present else None

    def is_running(self, owner: str | None) -> bool:
        return self.running_session(owner) is not None

    def pace_allows(self, task: Task) -> bool:
        if self.pace is None or task.owner is None:
            return True
        if task.priority_invalid:
            return False
        if isinstance(self.pace, RoomGate):
            return self.pace.error is None and self.pace.refusal(task.priority) is None
        return self.pace.allows(task.owner, task.priority)

    def pace_error(self, task: Task) -> str | None:
        if self.pace is None or task.owner is None:
            return None
        if isinstance(self.pace, RoomGate):
            if self.pace.error is not None:
                return self.pace.error
        elif task.owner in self.pace.errors:
            return self.pace.errors[task.owner]
        elif task.owner in self.pace.held:
            return None
        if task.priority_invalid:
            return f"{task.key}: invalid {self.pace.policy.priority_field}"
        return None

    def no_room(self, task: Task) -> str | None:
        if not isinstance(self.pace, RoomGate) or task.priority_invalid:
            return None
        return self.pace.refusal(task.priority)


@dataclass(frozen=True)
class Held:
    owner: str
    task: str
    reason: str


@dataclass(frozen=True)
class Evaluation:
    ledger: Ledger
    ready: tuple[Notice, ...]
    errors: Mapping[str, str]
    held: tuple[Held, ...]


def _keeps_mark(
    key: str, mark: poll_stalled.Mark, eligible: Mapping[str, Task], view: View
) -> bool:
    task = eligible.get(key.partition(".")[0])
    if task is None:
        return False
    # Without its mark, a task still listed is announced again once there is room.
    return mark.reason != poll_stalled.TOLD or view.no_room(task) is None


def _evaluate(ledger: Ledger, view: View) -> Evaluation:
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
    marks = {
        key: mark for key, mark in ledger.marks.items() if _keeps_mark(key, mark, eligible, view)
    }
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
    errors: dict[str, str] = {}
    held: list[Held] = []
    for uid, task in sorted(eligible.items(), key=lambda item: item[1].key):
        if task.owner is None or task.owner not in view.recipients:
            continue
        absent_due = task.owner in off
        running_due = task.owner in running and task.linked and uid not in free
        if not absent_due and not running_due:
            continue
        mark = f"{uid}.{task.owner}"
        if mark in marks or mark in written:
            continue
        if absent_due and not view.pace_allows(task):
            if (error := view.pace_error(task)) is not None:
                errors.setdefault(task.owner, error)
            elif (reason := view.no_room(task)) is not None:
                held.append(Held(task.owner, task.key, reason))
            continue
        previous = unsent.pop(mark, None)
        ready.append(
            Notice(task.owner, KIND, task.key, None, mark, tries=previous.tries if previous else 0)
        )
    base = poll_stalled.Ledger(absent, marks, (*receipts, *unsent.values(), *ready))
    return Evaluation(Ledger(base, free, ledger.receipts), tuple(ready), errors, tuple(held))


def advance(ledger: Ledger, view: View) -> tuple[Ledger, tuple[Notice, ...]]:
    found = _evaluate(ledger, view)
    return found.ledger, found.ready


def pace_errors(ledger: Ledger, view: View) -> Mapping[str, str]:
    return _evaluate(ledger, view).errors


def held_tasks(ledger: Ledger, view: View) -> tuple[Held, ...]:
    return _evaluate(ledger, view).held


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
