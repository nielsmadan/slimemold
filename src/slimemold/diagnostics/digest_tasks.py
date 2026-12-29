import hashlib
import json
import math
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from slimemold.diagnostics.digest import TaskBoard, TaskSettings, cut, done_part, task_settings
from slimemold.reviews import task_list
from slimemold.reviews.work import updated_time
from slimemold.runtime.files import read_file, replace_file

CONFIG = "digest-tasks.toml"
STATE = "digest-tasks.json"
DAY = "digest-tasks-day"
UNREADABLE = "The task lists could not be read, so what was finished and the plan are missing."
MAX_ROWS = 5_000
TITLE = 140
MEMORY_BYTES = 64 * 1024 * 1024


def settings(path: Path) -> TaskSettings | None:
    raw = read_file(path, 48 * 1024)
    return None if raw is None else task_settings(tomllib.loads(raw.decode()))


def title(value: str) -> str:
    words = "".join(
        " " if ch.isspace() else ch
        for ch in value
        if ch != "`" and (ch.isprintable() or ch.isspace())
    ).split()
    return cut(" ".join(words), TITLE)


@dataclass(frozen=True)
class Task:
    line: str
    order: int | float
    number: int | float
    updated: datetime | None = None


def tasks(rows: list[object], config: TaskSettings) -> dict[str, Task]:
    if len(rows) > MAX_ROWS:
        raise ValueError("too many tasks")
    result: dict[str, Task] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("invalid task")
        uid, key, name, fields = (row.get(k) for k in ("uid", "key", "title", "fields"))
        if not (
            isinstance(uid, str)
            and uid.strip()
            and isinstance(key, str)
            and isinstance(name, str)
            and isinstance(fields, dict)
        ):
            raise ValueError("invalid task")
        safe_key = key if task_list.KEY.fullmatch(key) else ""
        summary = title(name)
        owner = fields.get(config.owner)
        line = " ".join(s for s in (safe_key, summary) if s) or "Unnamed task"
        if summary and isinstance(owner, str) and task_list.TAG.fullmatch(owner):
            line += f" ({owner})"
        value = fields.get(config.order)
        order = (
            value
            if type(value) is int or (type(value) is float and math.isfinite(value))
            else math.inf
        )
        item = Task(
            line,
            order,
            int(key.split("-")[1]) if safe_key else math.inf,
            updated_time(row.get("updated")),
        )
        if result.setdefault(hashlib.sha256(uid.encode()).hexdigest(), item) != item:
            raise ValueError("conflicting tasks")
    return result


@dataclass(frozen=True)
class Memory:
    seen: tuple[str, ...]
    batch: str | None = None
    staged: tuple[str, ...] = ()
    surplus_seen: tuple[str, ...] = ()
    surplus_staged: tuple[str, ...] = ()


def digests(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(s, str) and task_list.DIGEST.fullmatch(s) for s in value
    ):
        raise ValueError("invalid digest task memory")
    return tuple(value)


def load(path: Path) -> Memory | None:
    try:
        raw = read_file(path, MEMORY_BYTES)
        if raw is None:
            return None
        data = json.loads(raw)
        batch = data["batch"]
        if batch is not None and not (isinstance(batch, str) and task_list.DIGEST.fullmatch(batch)):
            raise ValueError
        surplus_seen = digests(data["surplus_seen"]) if "surplus_seen" in data else ()
        surplus_staged = digests(data["surplus_staged"]) if "surplus_staged" in data else ()
        return Memory(
            digests(data["seen"]), batch, digests(data["staged"]), surplus_seen, surplus_staged
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError("unreadable digest task memory") from None


def save(path: Path, memory: Memory) -> None:
    payload = asdict(memory)
    if not memory.surplus_seen:
        del payload["surplus_seen"]
    if not memory.surplus_staged:
        del payload["surplus_staged"]
    data = json.dumps(payload) + "\n"
    if len(data) > MEMORY_BYTES:
        raise ValueError("digest task memory exceeds size limit")
    replace_file(path, data, durable=True)


def reserved_day(path: Path) -> str | None:
    raw = read_file(path, 11)
    if raw is None:
        return None
    day = raw.decode("ascii").strip()
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("unreadable digest task day")
    return day


def newest_first(items: Mapping[str, Task], uids: list[str]) -> list[str]:
    earliest = datetime.min.replace(tzinfo=UTC)
    return [
        uid
        for _, uid in sorted(
            enumerate(uids),
            key=lambda pair: (
                items[pair[1]].updated is not None,
                items[pair[1]].updated or earliest,
                pair[0],
            ),
            reverse=True,
        )
    ]


def bound_surplus_seen(
    seen: tuple[str, ...], current: Mapping[str, Task], limit: int = MAX_ROWS
) -> tuple[str, ...]:
    if len(seen) <= limit:
        return seen
    active = sum(1 for uid in seen if uid in current)
    gone_budget = max(0, limit - active)
    gone = [uid for uid in seen if uid not in current]
    keep = set(current) | set(gone[-gone_budget:] if gone_budget else ())
    return tuple(uid for uid in seen if uid in keep)


def prepare(
    source: Path | TaskSettings,
    path: Path,
    env: Mapping[str, str],
    day: str | None,
    *,
    initialized: bool,
) -> TaskBoard | None:
    try:
        config = settings(source) if isinstance(source, Path) else source
        if config is None:
            return None
        if day is None:
            return TaskBoard((), None)
        previous = load(path)
        if initialized and previous is None:
            return TaskBoard([UNREADABLE], None)
        finished = tasks(task_list.rows(config.finished, env), config)
        plan = tasks(task_list.rows(config.plan, env), config)
        surplus = (
            tasks(task_list.rows(config.surplus, env), config)
            if config.surplus is not None
            else None
        )
        seen = previous.seen if previous is not None else tuple(finished)
        known = set(seen)
        ordered_news = newest_first(finished, [uid for uid in finished if uid not in known])
        lines = done_part([finished[uid].line for uid in ordered_news])
        staged = tuple(ordered_news)
        if surplus is None:
            surplus_seen = previous.surplus_seen if previous is not None else ()
            surplus_staged: tuple[str, ...] = ()
            surplus_lines: tuple[str, ...] = ()
        else:
            raw_surplus_seen = previous.surplus_seen if previous is not None else tuple(surplus)
            known_surplus = set(raw_surplus_seen)
            ordered_surplus = newest_first(
                surplus, [uid for uid in surplus if uid not in known_surplus]
            )
            surplus_seen = bound_surplus_seen(
                raw_surplus_seen, surplus, max(0, MAX_ROWS - len(ordered_surplus))
            )
            surplus_staged = tuple(ordered_surplus)
            surplus_lines = tuple(surplus[uid].line for uid in ordered_surplus)
        # Bind the saved message to this day's exact batch before the sender can see it.
        batch_input = day + "".join(staged)
        if surplus_staged:
            batch_input += "|" + "".join(surplus_staged)
        batch = (
            hashlib.sha256(batch_input.encode()).hexdigest() if staged or surplus_staged else None
        )
        memory = Memory(seen, batch, staged, surplus_seen, surplus_staged)
        if memory != previous:
            save(path, memory)
        ordered = sorted(plan.values(), key=lambda t: (t.order, t.number))
        return TaskBoard(lines, [t.line for t in ordered], batch, surplus_lines)
    except (TypeError, ValueError, OSError, RecursionError):
        return TaskBoard([UNREADABLE], None)


def settle(path: Path, batch: str, *, delivered: bool) -> bool:
    try:
        memory = load(path)
    except (OSError, ValueError):
        return False
    if memory and memory.batch == batch:
        save(
            path,
            Memory(
                (*memory.seen, *memory.staged) if delivered else memory.seen,
                surplus_seen=(
                    (*memory.surplus_seen, *memory.surplus_staged)
                    if delivered
                    else memory.surplus_seen
                ),
            ),
        )
    return memory is not None
