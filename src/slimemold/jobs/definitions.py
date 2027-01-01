import calendar
import tomllib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from slimemold.runtime.files import read_file
from slimemold.runtime.layout import load_agents, valid_name
from slimemold.scheduler.schedule import Cron
from slimemold.spores import spore_levels
from slimemold.spores.dispatch import MAX_BRIEF_BYTES

JOBS_DIR = Path("jobs")
ROLE_FILE = Path("jobs/AGENTS.md")
EXCLUDED_HARNESSES = frozenset({"antigravity", "opencode"})
MAX_JOB_NAME_LENGTH = 60
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ROLE_BYTES = 256 * 1024
MAX_LOOKAHEAD_YEARS = 9
MAX_LOOKAHEAD_MINUTES = MAX_LOOKAHEAD_YEARS * 366 * 1440
DST_MARGIN_MINUTES = 180
VALIDATION_EPOCH_MINUTE = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() // 60)
ALLOWED_KEYS = frozenset({"level", "project", "priority", "limit", "cron", "trigger"})
REQUIRED_KEYS = frozenset({"level", "project", "limit"})
TRIGGER_KEYS = frozenset(
    {"command", "every", "at_once", "after_job", "min_items", "max_wait_minutes", "max_items"}
)
AFTER_JOB_ONLY_TRIGGER_KEYS = frozenset({"min_items", "max_wait_minutes", "max_items"})


@dataclass(frozen=True)
class TriggerConfig:
    command: tuple[str, ...] | None
    every_minutes: int
    at_once: int | None = None
    after_job: str | None = None
    min_items: int = 1
    max_wait_minutes: int | None = None
    max_items: int | None = None


@dataclass(frozen=True)
class JobDefinition:
    name: str
    level: str
    project: str
    priority: Literal["normal", "high"]
    limit_minutes: int
    brief: str
    cron_expr: str | None = None
    cron: Cron | None = None
    trigger: TriggerConfig | None = None


@dataclass(frozen=True)
class JobError:
    name: str
    path: Path
    reason: str


@dataclass(frozen=True)
class LoadedJobs:
    present: bool
    jobs: Mapping[str, JobDefinition]
    errors: tuple[JobError, ...]


def _utc_datetime(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, UTC)


def _day_matches(cron: Cron, local: datetime) -> bool:
    _, _, dom, _, dow = cron.fields
    dates = (local.day in dom, local.isoweekday() % 7 in dow)
    return any(dates) if cron.either_day else all(dates)


def _advance_hour(current: int, local: datetime, localtime: Callable[[float], datetime]) -> int:
    step = 60 - local.minute
    cand = localtime((current + step) * 60)
    if (
        step > 1
        and cand.utcoffset() == local.utcoffset()
        and cand.minute == 0
        and (
            (cand.date() == local.date() and cand.hour == local.hour + 1)
            or (cand.date() == local.date() + timedelta(days=1) and cand.hour == 0)
        )
    ):
        return current + step
    return current + 1


def next_cron_minute(
    cron: Cron,
    from_minute: int,
    localtime: Callable[[float], datetime] = datetime.fromtimestamp,
) -> int | None:
    minutes, hours, _, months, _ = cron.fields
    current = from_minute
    limit = from_minute + MAX_LOOKAHEAD_MINUTES
    while current <= limit:
        local = localtime(current * 60)
        if local.month not in months:
            days_left = calendar.monthrange(local.year, local.month)[1] - local.day
            delta = days_left * 1440 + (23 - local.hour) * 60 + (60 - local.minute)
            if delta > DST_MARGIN_MINUTES:
                current += delta - DST_MARGIN_MINUTES
                continue
            current = _advance_hour(current, local, localtime)
            continue
        if not _day_matches(cron, local):
            delta = (23 - local.hour) * 60 + (60 - local.minute)
            if delta > DST_MARGIN_MINUTES:
                current += delta - DST_MARGIN_MINUTES
                continue
            current = _advance_hour(current, local, localtime)
            continue
        if local.hour not in hours:
            current = _advance_hour(current, local, localtime)
            continue
        if local.minute in minutes:
            return current
        next_min = min((m for m in minutes if m > local.minute), default=None)
        if next_min is not None:
            step = next_min - local.minute
            cand = localtime((current + step) * 60)
            if (
                cand.utcoffset() == local.utcoffset()
                and cand.date() == local.date()
                and cand.hour == local.hour
                and cand.minute == next_min
            ):
                current += step
                continue
            current += 1
            continue
        current = _advance_hour(current, local, localtime)
    return None


def cron_matches_between(
    cron: Cron,
    after_minute: int,
    through_minute: int,
    localtime: Callable[[float], datetime] = datetime.fromtimestamp,
) -> list[int]:
    if after_minute >= through_minute:
        return []
    matches: list[int] = []
    cursor = after_minute + 1
    while cursor <= through_minute:
        found = next_cron_minute(cron, cursor, localtime)
        if found is None or found > through_minute:
            break
        matches.append(found)
        cursor = found + 1
    return matches


def validate_job_name(name: str) -> str:
    if not valid_name(name) or len(name) > MAX_JOB_NAME_LENGTH:
        raise ValueError(
            f"job name must be a lowercase fleet name of at most {MAX_JOB_NAME_LENGTH} characters"
        )
    return name


def _read_regular_utf8(path: Path, limit: int, label: str) -> str:
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symlink")
    raw = read_file(path, limit)
    if raw is None:
        raise ValueError(f"missing {label}")
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip() or "\0" in text:
        raise ValueError(f"{label} must contain text")
    return text


def _positive_int(data: Mapping[str, object], key: str) -> int:
    value = data.get(key)
    if type(value) is not int or value < 1:
        raise ValueError(f"{key}: expected a positive integer")
    return value


def _parse_command_trigger(raw_table: Mapping[str, object], every: int) -> TriggerConfig:
    if forbidden := raw_table.keys() & AFTER_JOB_ONLY_TRIGGER_KEYS:
        raise ValueError(f"trigger: {', '.join(sorted(forbidden))} cannot be used with command")
    command = raw_table["command"]
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
        or not command[0].strip()
    ):
        raise ValueError("trigger.command: expected a non-empty list of strings")
    at_once = _positive_int(raw_table, "at_once") if "at_once" in raw_table else None
    return TriggerConfig(tuple(command), every, at_once)


def _parse_after_job_trigger(raw_table: Mapping[str, object], every: int) -> TriggerConfig:
    if "at_once" in raw_table:
        raise ValueError("trigger.at_once cannot be combined with after_job")
    raw_after_job = raw_table["after_job"]
    if not isinstance(raw_after_job, str) or not raw_after_job.strip():
        raise ValueError("trigger.after_job: expected a lowercase fleet job name")
    try:
        after_job = validate_job_name(raw_after_job)
    except ValueError as exc:
        raise ValueError(f"trigger.after_job: {exc}") from exc
    min_items = _positive_int(raw_table, "min_items") if "min_items" in raw_table else 1
    max_wait_minutes = (
        _positive_int(raw_table, "max_wait_minutes") if "max_wait_minutes" in raw_table else None
    )
    max_items = _positive_int(raw_table, "max_items") if "max_items" in raw_table else None
    if max_items is not None and min_items > max_items:
        raise ValueError("trigger.min_items must not exceed trigger.max_items")
    return TriggerConfig(
        None,
        every,
        None,
        after_job=after_job,
        min_items=min_items,
        max_wait_minutes=max_wait_minutes,
        max_items=max_items,
    )


def _parse_trigger(raw: object) -> TriggerConfig:
    raw_table = raw if isinstance(raw, dict) else None
    if raw_table is None:
        raise ValueError("trigger: expected a table with every and either command or after_job")
    if unknown := raw_table.keys() - TRIGGER_KEYS:
        raise ValueError(f"trigger: unknown keys: {', '.join(sorted(unknown))}")
    if "every" not in raw_table:
        raise ValueError("trigger: missing keys: every")
    every = _positive_int(raw_table, "every")
    has_command = "command" in raw_table
    has_after_job = "after_job" in raw_table
    if has_command and has_after_job:
        raise ValueError("trigger: command and after_job cannot both be set")
    if has_command:
        return _parse_command_trigger(raw_table, every)
    if has_after_job:
        return _parse_after_job_trigger(raw_table, every)
    raise ValueError("trigger: expected either command or after_job")


def _parse_priority(data: Mapping[str, object]) -> Literal["normal", "high"]:
    raw = data.get("priority", "normal")
    if raw == "normal":
        return "normal"
    if raw == "high":
        return "high"
    raise ValueError("priority: expected 'normal' or 'high'")


def _load_job(root: Path, folder: Path, agent_names: frozenset[str]) -> JobDefinition | JobError:  # noqa: PLR0912
    name = folder.name
    try:
        validate_job_name(name)
    except ValueError as exc:
        return JobError(name, folder, str(exc))
    if f"job-{name}" in agent_names:
        return JobError(name, folder, f"job name collides with permanent agent 'job-{name}'")

    manifest_path = folder / "job.toml"
    brief_path = folder / "brief.md"
    current_path = manifest_path
    try:
        manifest_text = _read_regular_utf8(manifest_path, MAX_MANIFEST_BYTES, "job.toml")
        try:
            data = tomllib.loads(manifest_text)
        except (tomllib.TOMLDecodeError, RecursionError) as exc:
            raise ValueError(f"invalid TOML: {exc}") from exc
        if unknown := data.keys() - ALLOWED_KEYS:
            raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
        if missing := REQUIRED_KEYS - data.keys():
            raise ValueError(f"missing required keys: {', '.join(sorted(missing))}")

        level = data["level"]
        if not isinstance(level, str) or not valid_name(level):
            raise ValueError("level: expected a lowercase fleet name")
        spore_levels.usable_for_level(root, level, EXCLUDED_HARNESSES)

        project = data["project"]
        if not isinstance(project, str) or not valid_name(project):
            raise ValueError("project: expected a lowercase fleet name")

        priority = _parse_priority(data)
        limit_minutes = _positive_int(data, "limit")

        cron_expr: str | None = None
        cron: Cron | None = None
        if "cron" in data:
            raw_cron = data["cron"]
            if not isinstance(raw_cron, str) or not raw_cron.strip() or not raw_cron.isprintable():
                raise ValueError("cron: expected a non-empty printable string")
            cron_expr = raw_cron
            cron = Cron.parse(cron_expr)
            if next_cron_minute(cron, VALIDATION_EPOCH_MINUTE, _utc_datetime) is None:
                raise ValueError(f"cron never matches: {cron_expr!r}")

        trigger = _parse_trigger(data["trigger"]) if "trigger" in data else None
        if cron is None and trigger is None:
            raise ValueError("job.toml must configure cron, trigger, or both")
        if cron is not None and trigger is not None and trigger.at_once is not None:
            raise ValueError(
                "cron cannot be combined with at_once: at_once gives each trigger item "
                "its own run, and a cron job has no items"
            )

        current_path = brief_path
        brief = _read_regular_utf8(brief_path, MAX_BRIEF_BYTES, "brief.md")
    except (ValueError, OSError) as exc:
        return JobError(name, current_path, str(exc))

    return JobDefinition(
        name=name,
        level=level,
        project=project,
        priority=priority,
        limit_minutes=limit_minutes,
        brief=brief,
        cron_expr=cron_expr,
        cron=cron,
        trigger=trigger,
    )


def _load_known_agents(
    root: Path, agent_names: Collection[str] | None
) -> frozenset[str] | JobError:
    if agent_names is not None:
        return frozenset(agent_names)
    try:
        return frozenset(agent.name for agent in load_agents(root))
    except (ValueError, OSError) as exc:
        return JobError("jobs", root, f"cannot check permanent agent names: {exc}")


def _validate_after_job_refs(
    jobs_dir: Path,
    jobs: dict[str, JobDefinition],
    errored_jobs: Collection[str],
    errors: list[JobError],
) -> None:
    rejected: list[tuple[str, str]] = []
    for name, job in jobs.items():
        if job.trigger is None or job.trigger.after_job is None:
            continue
        target = job.trigger.after_job
        if target == name:
            rejected.append((name, f"trigger.after_job cannot reference itself ({name!r})"))
        elif target in jobs:
            if jobs[target].trigger is None:
                rejected.append((name, f"trigger.after_job target {target!r} has no [trigger]"))
        elif target not in errored_jobs:
            rejected.append((name, f"trigger.after_job references unknown job {target!r}"))
    for name, reason in rejected:
        jobs.pop(name, None)
        errors.append(JobError(name, jobs_dir / name / "job.toml", reason))


def load_jobs(root: Path, *, agent_names: Collection[str] | None = None) -> LoadedJobs:
    jobs_dir = root / JOBS_DIR
    if not jobs_dir.exists(follow_symlinks=False):
        return LoadedJobs(present=False, jobs={}, errors=())
    if jobs_dir.is_symlink() or not jobs_dir.is_dir():
        return LoadedJobs(
            present=True,
            jobs={},
            errors=(JobError("jobs", jobs_dir, "jobs must be a real directory"),),
        )
    role_path = root / ROLE_FILE
    try:
        _read_regular_utf8(role_path, MAX_ROLE_BYTES, str(ROLE_FILE))
    except (ValueError, OSError) as exc:
        return LoadedJobs(present=True, jobs={}, errors=(JobError("jobs", role_path, str(exc)),))

    known_agents = _load_known_agents(root, agent_names)
    if isinstance(known_agents, JobError):
        return LoadedJobs(present=True, jobs={}, errors=(known_agents,))

    jobs: dict[str, JobDefinition] = {}
    errors: list[JobError] = []
    try:
        entries = sorted(jobs_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return LoadedJobs(present=True, jobs={}, errors=(JobError("jobs", jobs_dir, str(exc)),))

    for entry in entries:
        if entry.name in ("AGENTS.md", ".git"):
            continue
        if entry.is_symlink():
            errors.append(JobError(entry.name, entry, "job directory must not be a symlink"))
            continue
        if not entry.is_dir():
            continue
        loaded = _load_job(root, entry, known_agents)
        if isinstance(loaded, JobError):
            errors.append(loaded)
        else:
            jobs[loaded.name] = loaded

    _validate_after_job_refs(jobs_dir, jobs, {err.name for err in errors}, errors)
    return LoadedJobs(present=True, jobs=jobs, errors=tuple(errors))
