import hashlib
import json
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from slimemold.diagnostics.digest import TaskCounts, TaskSettings, task_settings
from slimemold.reviews import task_list
from slimemold.runtime.files import read_file, replace_file

CONFIG = "digest-tasks.toml"
STATE = "digest-tasks.json"
DAY = "digest-tasks-day"
MAX_ROWS = 5_000
MEMORY_BYTES = 64 * 1024 * 1024


def settings(path: Path) -> TaskSettings | None:
    raw = read_file(path, 48 * 1024)
    return None if raw is None else task_settings(tomllib.loads(raw.decode()))


@dataclass(frozen=True)
class Task:
    asked: bool | None = None
    key: str = field(default="", compare=False)
    title: str = field(default="", compare=False)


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
        raw_asked = (
            fields.get(config.asked_field)
            if config.asked_field is not None and config.asked_value is not None
            else None
        )
        is_asked: bool | None = (
            raw_asked == config.asked_value
            if isinstance(raw_asked, str) and bool(raw_asked.strip())
            else None
        )
        item = Task(asked=is_asked, key=key, title=name)
        digest = hashlib.sha256(uid.encode()).hexdigest()
        if result.setdefault(digest, item) != item:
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


@dataclass(frozen=True)
class Found:
    previous: Memory | None
    finished: dict[str, Task]
    seen: tuple[str, ...]
    staged: tuple[str, ...]


def find(config: TaskSettings, path: Path, env: Mapping[str, str], *, initialized: bool) -> Found:
    previous = load(path)
    if initialized and previous is None:
        raise ValueError("digest task memory is missing")
    finished = tasks(task_list.rows(config.finished, env), config)
    seen = previous.seen if previous is not None else tuple(finished)
    known = set(seen)
    return Found(previous, finished, seen, tuple(sorted(finished.keys() - known)))


def not_asked(found: Found) -> list[Task]:
    staged = set(found.staged)
    return [
        task for uid, task in found.finished.items() if uid in staged and task.asked is not True
    ]


def prepare(  # noqa: PLR0913
    source: Path | TaskSettings,
    path: Path,
    env: Mapping[str, str],
    day: str,
    *,
    initialized: bool,
    write: bool = True,
) -> TaskCounts | None:
    try:
        config = settings(source) if isinstance(source, Path) else source
        if config is None:
            return None
        found = find(config, path, env, initialized=initialized)
        finished, staged = found.finished, found.staged
        asked = (
            sum(1 for uid in staged if finished[uid].asked is True)
            if config.asked_field is not None
            and any(finished[uid].asked is not None for uid in staged)
            else None
        )
        batch = hashlib.sha256((day + "".join(staged)).encode()).hexdigest() if staged else None
        memory = Memory(found.seen, batch, staged)
        if write and memory != found.previous:
            save(path, memory)
        return TaskCounts(
            done=len(staged),
            asked=asked,
            batch=batch,
            readable=True,
            not_asked=tuple(task.key for task in not_asked(found)),
        )
    except (TypeError, ValueError, OSError, RecursionError):
        return TaskCounts(0, readable=False)


def settle(path: Path, batch: str, *, delivered: bool) -> bool:
    try:
        memory = load(path)
    except (OSError, ValueError):
        return False
    if memory and memory.batch == batch:
        save(
            path,
            Memory((*memory.seen, *memory.staged) if delivered else memory.seen),
        )
    return memory is not None
