import contextlib
import json
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from slimemold.runtime.files import acquire_lock, read_file, replace_file
from slimemold.runtime.launch_records import check_directory

DIRECTORY = "cleanup"
RUNS = "runs"
LOCK = "cleanup.lock"
SCHEDULE_LOCK = "schedule.lock"
SCHEDULE_WAIT = 5.0
SCHEDULE = "schedule.json"
SCHEMA_VERSION = 1
RETENTION_DAYS = 90
PRUNE_LIMIT = 200
MAX_RECORD = 64 * 1024 * 1024
MAX_SCHEDULE = 4096
RUN_FILE = re.compile(r"([0-9]{8}T[0-9]{6}Z)-run_[0-9a-f]{16}\.json")
RUN_STAMP = "%Y%m%dT%H%M%SZ"

type Record = dict[str, object]


@dataclass(frozen=True)
class Stored:
    records: tuple[Record, ...]
    problems: tuple[str, ...]


def ensure_runs_directory(clock: Path) -> Path:
    folder = clock / DIRECTORY
    clock.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in (folder, folder / RUNS):
        path.mkdir(mode=0o700, exist_ok=True)
        check_directory(path)
    return folder / RUNS


def run_path(clock: Path, started: datetime, run_id: str) -> Path:
    name = f"{started.astimezone(UTC).strftime(RUN_STAMP)}-{run_id}.json"
    if RUN_FILE.fullmatch(name) is None:
        raise ValueError("invalid cleanup run ID")
    return ensure_runs_directory(clock) / name


def save(path: Path, record: Record) -> None:
    replace_file(path, json.dumps(record, indent=1, allow_nan=False) + "\n", durable=True)


@contextlib.contextmanager
def lock(clock: Path, name: str = LOCK, wait: float = 0.0) -> Iterator[None]:
    folder = ensure_runs_directory(clock).parent
    fd = os.open(folder / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        acquire_lock(fd, wait)
        yield
    finally:
        os.close(fd)


def started_at(name: str) -> datetime | None:
    found = RUN_FILE.fullmatch(name)
    if found is None:
        return None
    try:
        return datetime.strptime(found[1], RUN_STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


def prune(clock: Path, now: datetime, *, limit: int = PRUNE_LIMIT) -> int:
    folder = clock / DIRECTORY / RUNS
    if not os.path.lexists(folder):
        return 0
    check_directory(folder)
    before = now - timedelta(days=RETENTION_DAYS)
    old = sorted(
        name for name in os.listdir(folder) if (at := started_at(name)) is not None and at < before
    )[:limit]
    for name in old:
        (folder / name).unlink(missing_ok=True)
    return len(old)


def _claimed(path: Path) -> date | None:
    try:
        raw = read_file(path, MAX_SCHEDULE, private=True)
        return date.fromisoformat(json.loads(raw)["day"]) if raw is not None else None
    except (ValueError, TypeError, KeyError):
        return None


def claim_slot(clock: Path, day: date, *, today: date) -> bool:
    path = ensure_runs_directory(clock).parent / SCHEDULE
    with lock(clock, SCHEDULE_LOCK, SCHEDULE_WAIT):
        saved = _claimed(path)
        if saved is not None and saved >= day:
            return False
        replace_file(path, json.dumps({"day": day.isoformat()}) + "\n", durable=True)
    # Yesterday is caught up only by a schedule that ran the day before, not by one just set up.
    return day == today or saved == day - timedelta(days=1)


def _no_constant(name: str) -> object:
    raise ValueError(f"invalid number {name}")


def _valid(value: object) -> Record:
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported cleanup record")
    if not all(
        isinstance(value.get(key), list) and all(isinstance(item, dict) for item in value[key])
        for key in ("deleted", "kept")
    ):
        raise ValueError("invalid cleanup record")
    return value


def load(clock: Path, since: datetime) -> Stored:
    folder = clock / DIRECTORY / RUNS
    if not os.path.lexists(folder):
        return Stored((), ())
    check_directory(folder)
    records: list[Record] = []
    problems: list[str] = []
    for name in sorted(os.listdir(folder)):
        at = started_at(name)
        if at is None or at < since:
            continue
        try:
            raw = read_file(folder / name, MAX_RECORD, private=True)
            if raw is not None:
                records.append(_valid(json.loads(raw, parse_constant=_no_constant)))
        except (OSError, ValueError, RecursionError) as exc:
            problems.append(f"{name}: {exc}")
    return Stored(tuple(records), tuple(problems))


def _rows(record: Mapping[str, object], key: str) -> list[dict[str, object]]:
    rows = record[key]
    return rows if isinstance(rows, list) else []


def _bytes(row: Mapping[str, object]) -> int:
    size = row.get("allocated_bytes")
    return size if type(size) is int else 0


def _totals(records: Sequence[Record]) -> dict[str, object]:
    deleted = [row for record in records for row in _rows(record, "deleted")]
    kinds: dict[str, dict[str, int]] = {}
    for row in deleted:
        kind = kinds.setdefault(str(row.get("kind")), {"count": 0, "allocated_bytes": 0})
        kind["count"] += 1
        kind["allocated_bytes"] += _bytes(row)
    return {
        "count": len(deleted),
        "allocated_bytes": sum(map(_bytes, deleted)),
        "by_kind": dict(sorted(kinds.items())),
    }


def _growing(records: Sequence[Record]) -> list[dict[str, object]]:
    # A run that was cut off, or is still going, has not listed everything.
    whole = [record for record in records if record.get("finished_at") is not None]
    first: dict[str, int] = {}
    for record in whole:
        for row in _rows(record, "kept"):
            if type(row.get("allocated_bytes")) is int:
                first.setdefault(str(row.get("path")), _bytes(row))
    grown = [
        {
            "path": row["path"],
            "reason": row.get("reason"),
            "first_bytes": first[str(row["path"])],
            "latest_bytes": _bytes(row),
            "growth_bytes": _bytes(row) - first[str(row["path"])],
        }
        for row in (_rows(whole[-1], "kept") if whole else [])
        if str(row.get("path")) in first and _bytes(row) > first[str(row["path"])]
    ]
    return sorted(grown, key=lambda row: (-int(str(row["growth_bytes"])), str(row["path"])))


def report(stored: Stored, *, now: datetime, days: int) -> Record:
    applied = [record for record in stored.records if record.get("mode") == "apply"]
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": int(now.timestamp()),
        "days": days,
        "runs": {
            "count": len(stored.records),
            "applied": len(applied),
            "unfinished": sum(record.get("finished_at") is None for record in stored.records),
            "with_errors": sum(bool(record.get("errors")) for record in stored.records),
        },
        "deleted": _totals(applied),
        "growing": _growing(stored.records),
        "latest": stored.records[-1] if stored.records else None,
        "problems": list(stored.problems),
    }
