import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from slimemold.runtime.layout import valid_name

Action = Literal["launch", "restart"]
WINDOW = 5
RECOVERY_MINUTES = 30
BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))


def parse_field(field: str, lo: int, hi: int) -> frozenset[int]:
    values: set[int] = set()
    for part in field.split(","):
        match = re.fullmatch(r"(\*|[0-9]+(?:-[0-9]+)?)(?:/([0-9]+))?", part)
        if not match:
            raise ValueError(f"invalid cron field: {part!r}")
        span, stride = match.groups()
        step = int(stride or 1)
        if span == "*":
            start, end = lo, hi
        elif "-" in span:
            start, end = map(int, span.split("-"))
        elif stride is None:
            start = end = int(span)
        else:
            raise ValueError(f"step requires a wildcard or range: {part}")
        if step == 0 or not lo <= start <= end <= hi:
            raise ValueError(f"invalid cron range/step: {part}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    fields: tuple[frozenset[int], ...]
    either_day: bool

    @classmethod
    def parse(cls, expr: str) -> "Cron":
        fields = expr.split()
        if len(fields) != len(BOUNDS):
            raise ValueError("expected five cron fields")
        return cls(
            tuple(parse_field(f, *bounds) for f, bounds in zip(fields, BOUNDS, strict=True)),
            not fields[2].startswith("*") and not fields[4].startswith("*"),
        )

    def matches(self, dt: datetime) -> bool:
        minute, hour, dom, month, dow = self.fields
        dates = dt.day in dom, dt.isoweekday() % 7 in dow
        return (
            dt.minute in minute
            and dt.hour in hour
            and dt.month in month
            and (any(dates) if self.either_day else all(dates))
        )


@dataclass(frozen=True)
class Job:
    agent: str
    action: Action
    cron: Cron
    only_idle: bool = False


def slot_end(minute: int) -> int:
    return (minute + WINDOW + 1) * 60


def recovery_deadline(minute: int) -> int:
    return slot_end(minute) + RECOVERY_MINUTES * 60


@dataclass(frozen=True)
class Slot:
    job: Job
    minute: int
    localtime: Callable[[float], datetime] = datetime.fromtimestamp

    @property
    def local(self) -> datetime:
        return self.localtime(self.minute * 60)

    @property
    def expires(self) -> int:
        return slot_end(self.minute)

    @property
    def key(self) -> str:
        return f"{self.job.agent}__{self.local:%Y%m%d-%H%M}"

    @property
    def trigger_id(self) -> str:
        return f"slot:{self.key}"


def parse_row(line: str) -> Job:
    row = json.loads(line)
    required = {"agent", "action", "cron"}
    if not isinstance(row, dict) or not required <= set(row) <= required | {"only_idle"}:
        raise ValueError("expected agent, action and cron")
    name, action, expr = row["agent"], row["action"], row["cron"]
    if not isinstance(name, str) or not valid_name(name):
        raise ValueError("invalid agent name")
    if action not in ("launch", "restart") or not isinstance(expr, str):
        raise ValueError("invalid action or cron")
    only_idle = row.get("only_idle", False)
    if "only_idle" in row and (action != "restart" or type(only_idle) is not bool):
        raise ValueError("only_idle requires a boolean on a restart job")
    return Job(name, action, Cron.parse(expr), only_idle=only_idle)


def parse_schedule(text: str) -> tuple[list[Job], list[str]]:
    jobs: dict[tuple[str, Action], Job] = {}
    duplicates = set()
    errors = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            job = parse_row(line)
            key = (job.agent, job.action)
            if key in jobs:
                duplicates.add(job.agent)
                raise ValueError(f"duplicate job for {job.agent}: {job.action}")
            jobs[key] = job
        except ValueError as exc:
            errors.append(f"line {number}: {exc}")
    return [j for j in jobs.values() if j.agent not in duplicates], errors


def candidates(
    job: Job,
    now: float,
    localtime: Callable[[float], datetime] = datetime.fromtimestamp,
    *,
    past: int = WINDOW,
    through: int = WINDOW,
) -> Iterator[Slot]:
    minute = int(now // 60)
    for target in range(minute - past, minute + through + 1):
        slot = Slot(job, target, localtime)
        if job.cron.matches(slot.local):
            yield slot
