import hashlib
import json
import math
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from slimemold import task_list
from slimemold.digest import TaskBoard, cut, done_part
from slimemold.layout import required_string
from slimemold.leftover_alerts import read_file
from slimemold.sync import replace_file

CONFIG = "digest-tasks.toml"
STATE = "digest-tasks.json"
DAY = "digest-tasks-day"
UNREADABLE = "The task lists could not be read, so what was finished and the plan are missing."
MAX_ROWS = 5_000
TITLE = 140
MEMORY_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class Settings:
    finished: tuple[str, ...]
    plan: tuple[str, ...]
    owner: str
    order: str


def settings(path: Path) -> Settings | None:
    raw = read_file(path, 48 * 1024)
    if raw is None:
        return None
    data = tomllib.loads(raw.decode())
    if data.keys() != {"finished_command", "plan_command", "owner_field", "order_field"}:
        raise ValueError("invalid digest task settings")
    return Settings(
        task_list.argv(data["finished_command"]),
        task_list.argv(data["plan_command"]),
        required_string(data, "owner_field"),
        required_string(data, "order_field"),
    )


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


def tasks(rows: list[object], config: Settings) -> dict[str, Task]:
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
        item = Task(line, order, int(key.split("-")[1]) if safe_key else math.inf)
        if result.setdefault(hashlib.sha256(uid.encode()).hexdigest(), item) != item:
            raise ValueError("conflicting tasks")
    return result


@dataclass(frozen=True)
class Memory:
    seen: tuple[str, ...]
    batch: str | None = None
    staged: tuple[str, ...] = ()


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
        return Memory(digests(data["seen"]), batch, digests(data["staged"]))
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError("unreadable digest task memory") from None


def save(path: Path, memory: Memory) -> None:
    data = json.dumps(asdict(memory)) + "\n"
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


def prepare(
    switch: Path, path: Path, env: Mapping[str, str], day: str | None, *, initialized: bool
) -> TaskBoard | None:
    try:
        config = settings(switch)
        if config is None:
            return None
        if day is None:
            return TaskBoard((), None)
        previous = load(path)
        if initialized and previous is None:
            return TaskBoard([UNREADABLE], None)
        finished = tasks(task_list.rows(config.finished, env), config)
        plan = tasks(task_list.rows(config.plan, env), config)
        seen = previous.seen if previous is not None else tuple(finished)
        known = set(seen)
        news = [uid for uid in finished if uid not in known]
        lines, held = done_part([finished[uid].line for uid in news])
        shown = tuple(news[: len(news) - len(held)])
        # Bind the saved message to this day's exact batch before the sender can see it.
        batch = hashlib.sha256((day + "".join(shown)).encode()).hexdigest() if shown else None
        memory = Memory(seen, batch, shown)
        if memory != previous:
            save(path, memory)
        ordered = sorted(plan.values(), key=lambda t: (t.order, t.number))
        return TaskBoard(lines, [t.line for t in ordered], batch)
    except (TypeError, ValueError, OSError, RecursionError):
        return TaskBoard([UNREADABLE], None)


def settle(path: Path, batch: str, *, delivered: bool) -> bool:
    try:
        memory = load(path)
    except (OSError, ValueError):
        return False
    if memory and memory.batch == batch:
        save(path, Memory((*memory.seen, *memory.staged) if delivered else memory.seen))
    return memory is not None
