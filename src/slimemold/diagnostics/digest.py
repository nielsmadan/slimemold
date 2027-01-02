import json
import math
import re
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time
from pathlib import Path
from typing import cast

from slimemold.diagnostics.digest_kinds import Kinds, parse_kinds, split_result
from slimemold.diagnostics.usage_aggregate import TOKEN_KEYS, closed_day
from slimemold.reviews import pull_list, releases, task_list
from slimemold.runtime.layout import required_string, valid_name, validate_job_name

MESSAGE_LIMIT = 3500
JOB_TEXT_LIMIT = 2000
TOP_REPOS = 5
MAX_UNREAD_NAMES = 3
MAX_USAGE_GROUPS = 10
MAX_GROUP_NAME_LEN = 64
DAY_SECONDS = 86400
TOP_LEVEL_KEYS = frozenset({"room", "at", "markdown", "text_job", "tasks", "kinds"})
TOP_LEVEL_OLD_KEYS = ("backlog", "watch", "next", "rate_limit_sessions")
TASK_OLD_KEYS = ("plan_command", "surplus_command", "owner_field", "order_field")
TASK_ALLOWED_KEYS = frozenset({"finished_command", "asked_field", "asked_value"})
TASKS_EXPECTED = (
    "expected a table with finished_command as a list of text, and optional "
    "asked_field and asked_value as text (asked_field and asked_value together)"
)
UNREADABLE_TASKS = "unavailable"
MD_ESCAPED = frozenset("\\*_[]()`~#|!")
LINK = re.compile(r"!?\[([^\[\]\n]*)\]\([^()\n]*\)")
BARE_URL = re.compile(r"(?i)(?:https?://|www\.)[^\s<>\"']+")
UNESCAPED_BRACKET = re.compile(r"(?<!\\)(?:\\\\)*\[")
UNATTRIBUTED = "unattributed"
MISSING_REASON_MESSAGE_LIMIT = "the job result exceeded the message limit"
MISSING_REASON_FAILED = "the latest run failed"
MISSING_REASON_NONE = "no successful run since the last digest"
MISSING_REASON_EMPTY = "the job result is empty"
MISSING_REASON_UNREADABLE = "the job result could not be read"
BILLION_CUTOFF = 999_950_000
MILLION_CUTOFF = 999_950
THOUSAND_CUTOFF = 1_000
SMALL_COST = 0.01
MIN_TRUNCATE_BUDGET = 2
MIN_ENTITY_BACKUP = 5


@dataclass(frozen=True)
class TaskSettings:
    finished: tuple[str, ...]
    asked_field: str | None = None
    asked_value: str | None = None
    ignored_keys: tuple[str, ...] = ()


def task_settings(data: object) -> TaskSettings:
    if not isinstance(data, dict):
        raise TypeError(TASKS_EXPECTED)
    ignored = tuple(key for key in TASK_OLD_KEYS if key in data)
    active = {key: value for key, value in data.items() if key not in TASK_OLD_KEYS}
    extra = sorted(active.keys() - TASK_ALLOWED_KEYS)
    missing = sorted({"finished_command"} - active.keys())
    if extra or missing:
        raise ValueError(f"{TASKS_EXPECTED}; unexpected {extra}, missing {missing}")
    has_field = "asked_field" in active
    has_value = "asked_value" in active
    if has_field != has_value:
        raise ValueError(f"{TASKS_EXPECTED}; asked_field and asked_value must be set together")
    asked_field = required_string(active, "asked_field") if has_field else None
    asked_value = required_string(active, "asked_value") if has_value else None
    return TaskSettings(
        task_list.argv(active["finished_command"], TASKS_EXPECTED),
        asked_field=asked_field,
        asked_value=asked_value,
        ignored_keys=ignored,
    )


@dataclass(frozen=True)
class DigestSettings:
    room: str
    at: time
    markdown: bool = False
    text_job: str | None = None
    tasks: TaskSettings | None = None
    ignored_keys: tuple[str, ...] = ()
    kinds: Kinds = ()
    kinds_problem: str | None = None


@dataclass(frozen=True)
class TaskCounts:
    done: int
    asked: int | None = None
    batch: str | None = None
    readable: bool = True
    not_asked: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergedRepos:
    total: int
    repos: tuple[tuple[str, int], ...]
    readable: bool = True
    incomplete: bool = False
    through: int | None = None


@dataclass(frozen=True)
class ReleasedRepos:
    repos: tuple[tuple[str, tuple[str, ...]], ...] = ()
    unread: tuple[str, ...] = ()
    readable: bool = True
    through: int | None = None


@dataclass(frozen=True)
class JobText:
    text: str | None = None
    problem: str | None = None
    kinds: Mapping[str, str | None] | None = None


@dataclass(frozen=True)
class GroupUsage:
    group: str
    tokens: int
    cost: float | None


@dataclass(frozen=True)
class UsageSummary:
    status: str
    day: str | None = None
    incomplete: bool = False
    total_tokens: int = 0
    total_cost: float | None = None
    groups: tuple[GroupUsage, ...] = ()


@dataclass(frozen=True)
class Sources:
    tasks: TaskCounts | None = None
    merges: MergedRepos | None = None
    job_text: JobText | None = None
    usage: UsageSummary | None = None
    released: ReleasedRepos | None = None
    kinds: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Pending:
    date: str
    room: str
    text: str
    seen: Mapping[str, Sequence[str]]
    task_batch: str | None = None
    follow_up: str | None = None
    key_suffix: str = ""
    markdown: bool = False
    drafted_at: int | None = None
    merges_at: int | None = None
    releases_at: int | None = None


@dataclass(frozen=True)
class Progress:
    sent: str | None
    seen: Mapping[str, Sequence[str]]
    pending: Pending | None = None
    last_at: int | None = None
    merges_at: int | None = None
    releases_at: int | None = None


@dataclass
class _GroupBucket:
    tokens: int = 0
    costs: list[float] | None = None


def load_settings(path: Path) -> DigestSettings | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = tomllib.loads(text)
    room, at = data.get("room"), data.get("at")
    markdown = data.get("markdown", False)
    text_job = data.get("text_job")
    lists = data.get("tasks")
    ignored = tuple(key for key in TOP_LEVEL_OLD_KEYS if key in data)
    try:
        when = datetime.strptime(at, "%H:%M").time() if isinstance(at, str) else None
    except ValueError:
        when = None
    unknown = data.keys() - TOP_LEVEL_KEYS - set(TOP_LEVEL_OLD_KEYS)
    if (
        unknown
        or not isinstance(room, str)
        or not valid_name(room)
        or when is None
        or type(markdown) is not bool
    ):
        raise ValueError(
            f"{path}: expected room, at as HH:MM, optional markdown as true/false, "
            "optional text_job as a job name, and optional tasks and kinds as tables"
        )
    if text_job is not None:
        if not isinstance(text_job, str):
            raise ValueError(f"{path}: text_job: expected a job name")
        try:
            validate_job_name(text_job)
        except ValueError as exc:
            raise ValueError(f"{path}: text_job: {exc}") from exc
    try:
        tasks = None if lists is None else task_settings(lists)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{path}: tasks: {exc}") from exc
    kinds: Kinds = ()
    kinds_problem: str | None = None
    try:
        kinds = parse_kinds(data.get("kinds", {}))
    except (ValueError, TypeError) as exc:
        kinds_problem = f"kinds: {exc}"
    all_ignored = (*ignored, *(tasks.ignored_keys if tasks is not None else ()))
    return DigestSettings(
        room=room,
        at=when,
        markdown=markdown,
        text_job=text_job,
        tasks=tasks,
        ignored_keys=all_ignored,
        kinds=kinds,
        kinds_problem=kinds_problem,
    )


def load_settings_for_install(path: Path) -> DigestSettings | None:
    settings = load_settings(path)
    if settings is not None and settings.kinds_problem is not None:
        raise ValueError(f"{path}: {settings.kinds_problem}")
    return settings


def names_by_directory(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(directory, str)
        and isinstance(names, list)
        and all(isinstance(name, str) for name in names)
        for directory, names in value.items()
    )


def valid_epoch(value: object) -> bool:
    return type(value) is int and value >= 0


def pending_from(value: object) -> Pending | None:
    if value is None:
        return None
    texts = ("date", "room", "text")
    if (
        not isinstance(value, dict)
        or not all(isinstance(value.get(key), str) for key in texts)
        or not names_by_directory(value.get("seen"))
    ):
        raise ValueError("invalid pending digest")
    batch = value.get("task_batch")
    if batch is not None and not (isinstance(batch, str) and task_list.DIGEST.fullmatch(batch)):
        raise ValueError("invalid pending task batch")
    follow_up = value.get("follow_up")
    if follow_up is not None and not isinstance(follow_up, str):
        raise ValueError("invalid pending follow-up")
    key_suffix = value.get("key_suffix", "")
    if not isinstance(key_suffix, str):
        raise TypeError("invalid pending key suffix")
    markdown = value.get("markdown", False)
    if type(markdown) is not bool:
        raise TypeError("invalid pending markdown flag")
    drafted_at = value.get("drafted_at")
    if drafted_at is not None and not valid_epoch(drafted_at):
        raise ValueError("invalid pending drafted_at")
    merges_at = value.get("merges_at")
    if merges_at is not None and not valid_epoch(merges_at):
        raise ValueError("invalid pending merges_at")
    releases_at = value.get("releases_at")
    if releases_at is not None and not valid_epoch(releases_at):
        raise ValueError("invalid pending releases_at")
    return Pending(
        value["date"],
        value["room"],
        value["text"],
        value["seen"],
        batch,
        follow_up,
        key_suffix,
        markdown,
        drafted_at,
        merges_at,
        releases_at,
    )


def load_progress(path: Path) -> Progress | None:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
        sent, seen = data["sent"], data["seen"]
        last_at = data.get("last_at")
        merges_at = data.get("merges_at")
        releases_at = data.get("releases_at")
        if (
            not (sent is None or isinstance(sent, str))
            or not names_by_directory(seen)
            or (last_at is not None and not valid_epoch(last_at))
            or (merges_at is not None and not valid_epoch(merges_at))
            or (releases_at is not None and not valid_epoch(releases_at))
        ):
            raise ValueError("invalid digest state")
        pending = pending_from(data.get("pending"))
        return Progress(sent, seen, pending, last_at, merges_at, releases_at)
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"{path}: unreadable digest state; nothing sent and the file left alone"
        ) from exc


def save_progress(path: Path, progress: Progress) -> None:
    temporary = path.with_suffix(".tmp")
    data = asdict(progress)
    if progress.last_at is None:
        del data["last_at"]
    if progress.merges_at is None:
        del data["merges_at"]
    if progress.releases_at is None:
        del data["releases_at"]
    if progress.pending:
        if progress.pending.task_batch is None:
            del data["pending"]["task_batch"]
        if progress.pending.follow_up is None:
            del data["pending"]["follow_up"]
        if not progress.pending.key_suffix:
            del data["pending"]["key_suffix"]
        if not progress.pending.markdown:
            del data["pending"]["markdown"]
        if progress.pending.drafted_at is None:
            del data["pending"]["drafted_at"]
        if progress.pending.merges_at is None:
            del data["pending"]["merges_at"]
        if progress.pending.releases_at is None:
            del data["pending"]["releases_at"]
    temporary.write_text(json.dumps(data) + "\n")
    temporary.replace(path)


def due(settings: DigestSettings, progress: Progress, now: datetime) -> bool:
    return now.time() >= settings.at and progress.sent != f"{now:%Y-%m-%d}"


def digest_since(progress: Progress | None, now: datetime) -> int:
    if progress is not None and progress.last_at is not None:
        return progress.last_at
    return int(now.timestamp()) - DAY_SECONDS


def releases_since(progress: Progress | None, now: datetime) -> int:
    if progress is not None and progress.releases_at is not None:
        return progress.releases_at
    return digest_since(progress, now)


def escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_markdown(text: str) -> str:
    escaped = escape_html(text)
    return "".join(f"\\{ch}" if ch in MD_ESCAPED else ch for ch in escaped)


def clean_field(value: str) -> str:
    return " ".join(
        "".join(" " if not ch.isprintable() or ch.isspace() else ch for ch in value).split()
    )


def escape_field(value: str, *, markdown: bool) -> str:
    cleaned = clean_field(value)
    return escape_markdown(cleaned) if markdown else cleaned


def truncate_lines(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    if limit == 1:
        return "…"
    kept: list[str] = []
    used = 0
    for line in text.split("\n"):
        added = len(line) if not kept else len(line) + 1
        if used + added + 2 > limit:
            break
        kept.append(line)
        used += added
    while kept and not kept[-1]:
        kept.pop()
    if kept:
        return "\n".join(kept) + "\n…"
    cut = limit - 1
    amp = text.rfind("&", max(0, cut - MIN_ENTITY_BACKUP), cut)
    if amp != -1 and ";" not in text[amp:cut]:
        cut = amp
    return text[:cut].rstrip() + "…"


def sanitize_job_text(value: str, *, markdown: bool) -> str:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    filtered = "".join(
        " " if ch == "\t" else ch for ch in normalized if ch == "\n" or ch.isprintable()
    )
    if markdown:
        filtered = "\n".join(
            line for line in filtered.split("\n") if not line.lstrip().startswith(("```", "~~~"))
        )
    cleaned = BARE_URL.sub("", LINK.sub(r"\1", filtered))
    if markdown:
        cleaned = UNESCAPED_BRACKET.sub(r"\\\g<0>", escape_html(cleaned))
    stripped = "\n".join(line.rstrip() for line in cleaned.split("\n")).strip()
    return truncate_lines(stripped, JOB_TEXT_LIMIT)


def display_repo_names(slugs: Sequence[str]) -> dict[str, str]:
    short_names = {slug: slug.partition("/")[2] or slug for slug in slugs}
    counts = Counter(short_names.values())
    return {slug: short if counts[short] == 1 else slug for slug, short in short_names.items()}


def merged_repos(
    stored: Mapping[str, pull_list.Entry],
    since: int,
    now_ts: int,
    *,
    configured: Sequence[str] | None = None,
) -> MergedRepos:
    slugs = list(configured) if configured is not None else sorted(stored)
    names = display_repo_names(slugs)
    present_reads = [
        entry.read_at
        for slug in slugs
        if (entry := stored.get(slug)) is not None and entry.read_at is not None
    ]
    incomplete = any(
        (entry := stored.get(slug)) is None or not entry.complete or entry.read_at is None
        for slug in slugs
    )
    if not present_reads and slugs:
        return MergedRepos(total=0, repos=(), incomplete=True, through=since)
    raw_through = min([*present_reads, now_ts]) if present_reads else now_ts
    if raw_through < since:
        return MergedRepos(total=0, repos=(), incomplete=True, through=since)
    counts: dict[str, int] = {}
    for slug in slugs:
        entry = stored.get(slug)
        if entry is None:
            continue
        merged = sum(
            1
            for item in entry.pulls
            if item.state == "merged"
            and item.merged_at is not None
            and since < item.merged_at <= raw_through
        )
        if merged > 0:
            name = names[slug]
            counts[name] = counts.get(name, 0) + merged
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0].lower(), pair[0]))
    return MergedRepos(
        total=sum(counts.values()),
        repos=tuple(ordered[:TOP_REPOS]),
        incomplete=incomplete,
        through=raw_through,
    )


def released_repos(
    stored: releases.Store | None, since: int, now_ts: int, configured: Sequence[str]
) -> ReleasedRepos:
    if stored is None or now_ts - stored.saved_at > DAY_SECONDS:
        return ReleasedRepos(readable=False)
    names = display_repo_names(configured)
    read = {slug: stored.repos[slug] for slug in configured if slug in stored.repos}
    fresh = {
        names[slug]: sorted(
            (r for r in entry.counted if since < r.seen_at <= stored.saved_at),
            key=lambda r: (r.published_at, r.tag),
            reverse=True,
        )
        for slug, entry in read.items()
    }
    unread = [
        names[slug]
        for slug in configured
        if slug not in read or read[slug].read_at <= since < stored.saved_at
    ]
    return ReleasedRepos(
        repos=tuple(
            (name, tuple(r.tag for r in found))
            for name, found in sorted(fresh.items(), key=lambda pair: (pair[0].lower(), pair[0]))
            if found
        ),
        unread=tuple(sorted(unread, key=lambda name: (name.lower(), name))),
        through=stored.saved_at,
    )


def job_text_from_row(row: tuple[object, object, object] | None) -> JobText:
    if row is None:
        return JobText(problem=MISSING_REASON_NONE)
    state, finish_outcome, result_text = row
    if state != "succeeded" or finish_outcome != "succeeded":
        return JobText(problem=MISSING_REASON_FAILED)
    if not isinstance(result_text, str):
        return JobText(problem=MISSING_REASON_UNREADABLE)
    stripped = result_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not stripped:
        return JobText(problem=MISSING_REASON_EMPTY)
    text, kinds = split_result(stripped)
    return JobText(text=text, kinds=kinds)


def summarize_usage(
    doc: Mapping[str, object],
    *,
    now: datetime,
    incomplete_days: frozenset[str] = frozenset(),
) -> UsageSummary:
    status = doc.get("status")
    zone = doc.get("zone")
    target_day = closed_day(now, zone) if isinstance(zone, str) and zone else None
    if not isinstance(status, str) or status != "ok" or target_day is None:
        return UsageSummary(str(status or "unreadable"), day=target_day)
    days = doc.get("days")
    if not isinstance(days, list) or target_day not in days:
        return UsageSummary("stale", day=target_day)
    raw_rows = doc.get("rows")
    raw_coverage = doc.get("coverage")
    if not isinstance(raw_rows, list) or not isinstance(raw_coverage, list):
        return UsageSummary("unreadable", day=target_day)
    day_rows = [r for r in raw_rows if isinstance(r, dict) and r.get("day") == target_day]
    coverage_incomplete = any(
        isinstance(c, dict) and c.get("day") == target_day and not bool(c.get("complete"))
        for c in raw_coverage
    )
    attr_incomplete = target_day in incomplete_days
    buckets: dict[str, _GroupBucket] = {}
    all_costs: list[float] = []
    any_partial = False
    for row in day_rows:
        raw_group = row.get("group")
        group = raw_group if isinstance(raw_group, str) and raw_group else UNATTRIBUTED
        bucket = buckets.setdefault(group, _GroupBucket())
        row_tokens = sum(cast(int, row.get(key, 0)) for key in TOKEN_KEYS)
        bucket.tokens += row_tokens
        cost = row.get("cost")
        if isinstance(cost, int | float) and not isinstance(cost, bool) and math.isfinite(cost):
            value = float(cost)
            if bucket.costs is None:
                bucket.costs = []
            bucket.costs.append(value)
            all_costs.append(value)
            if bool(row.get("cost_partial")):
                any_partial = True
        elif row_tokens > 0 or bool(row.get("cost_partial")):
            any_partial = True
    groups = [
        GroupUsage(
            group=name,
            tokens=bucket.tokens,
            cost=math.fsum(bucket.costs) if bucket.costs is not None else None,
        )
        for name, bucket in buckets.items()
    ]
    groups.sort(
        key=lambda g: (
            -(g.cost if g.cost is not None else -1.0),
            -g.tokens,
            g.group.lower(),
            g.group,
        )
    )
    total_tokens = sum(g.tokens for g in groups)
    total_cost = math.fsum(all_costs) if all_costs else None
    return UsageSummary(
        status="ok",
        day=target_day,
        incomplete=coverage_incomplete or attr_incomplete or any_partial,
        total_tokens=total_tokens,
        total_cost=total_cost,
        groups=tuple(groups),
    )


def format_tokens(count: int) -> str:
    if count >= BILLION_CUTOFF:
        return f"{count / 1_000_000_000:.1f}B"
    if count >= MILLION_CUTOFF:
        return f"{count / 1_000_000:.1f}M"
    if count >= THOUSAND_CUTOFF:
        return f"{count / 1_000:.1f}k"
    return str(count)


def format_cost(cost: float | None, tokens: int) -> str:
    if cost is None:
        return "$0.00" if tokens == 0 else "unpriced"
    if 0 < cost < SMALL_COST:
        return "<$0.01"
    return f"${cost:,.2f}"


def _clip_group_name(name: str) -> str:
    cleaned = clean_field(name)
    if len(cleaned) <= MAX_GROUP_NAME_LEN:
        return cleaned
    return cleaned[: MAX_GROUP_NAME_LEN - 1].rstrip() + "…"


def kinds_heading(tasks: TaskCounts) -> str:
    if not tasks.asked:
        return "What they were for:"
    others = tasks.done - tasks.asked
    return "What the other one was for:" if others == 1 else f"What the other {others} were for:"


def numbers_section(sources: Sources, *, markdown: bool) -> list[str]:
    heading = "## Numbers" if markdown else "Numbers"
    lines = [heading]
    if tasks := sources.tasks:
        if not tasks.readable:
            value = UNREADABLE_TASKS
        elif tasks.asked is not None:
            value = f"{tasks.done} ({tasks.asked} asked for by the operator)"
        else:
            value = str(tasks.done)
        lines.append(f"- **Tasks done:** {value}" if markdown else f"Tasks done: {value}")
        if sources.kinds:
            heading = kinds_heading(tasks)
            lines.append(f"- **{heading}**" if markdown else heading)
        prefix = "  - " if markdown else "- "
        lines.extend(
            f"{prefix}{escape_field(label, markdown=markdown)}: {count}"
            for label, count in sources.kinds
        )
    if merges := sources.merges:
        if not merges.readable:
            lines.append(
                "- **Merged pull requests by the agents:** unavailable"
                if markdown
                else "Merged pull requests by the agents: unavailable"
            )
        else:
            suffix = " (incomplete)" if merges.incomplete else ""
            lines.append(
                f"- **Merged pull requests by the agents:** {merges.total}{suffix}"
                if markdown
                else f"Merged pull requests by the agents: {merges.total}{suffix}"
            )
            prefix = "  - " if markdown else "- "
            lines.extend(
                f"{prefix}{escape_field(repo, markdown=markdown)}: {count}"
                for repo, count in merges.repos
            )
    if len(lines) == 1:
        lines.append("No counts configured.")
    return lines


def released_section(released: ReleasedRepos | None, *, markdown: bool) -> list[str]:
    heading = "## Released" if markdown else "Released"
    if released is None:
        return []
    if not released.readable:
        return [f"{heading}: unavailable"]

    def field(value: str) -> str:
        return escape_field(value, markdown=markdown)

    lines = [
        f"- **{field(name)}:** {', '.join(map(field, tags))}"
        if markdown
        else f"- {field(name)}: {', '.join(map(field, tags))}"
        for name, tags in released.repos
    ]
    if released.unread:
        few = len(released.unread) <= MAX_UNREAD_NAMES
        shown = (
            ", ".join(map(field, released.unread))
            if few
            else f"{len(released.unread)} repositories"
        )
        lines.append(f"Not read since the last digest: {shown}")
    return [heading, *lines] if lines else []


def job_text_section(job_text: JobText | None, *, markdown: bool) -> list[str]:
    if job_text is None:
        return []
    if job_text.text is not None:
        cleaned = sanitize_job_text(job_text.text, markdown=markdown)
        if cleaned:
            return [cleaned]
        return [f"Summary text missing ({MISSING_REASON_EMPTY})."]
    reason = job_text.problem or MISSING_REASON_NONE
    return [f"Summary text missing ({reason})."]


def usage_section(
    usage: UsageSummary | None, *, markdown: bool, max_groups: int = MAX_USAGE_GROUPS
) -> list[str]:
    if usage is None:
        return []
    label = f"Usage ({usage.day})" if usage.day else "Usage"
    if usage.status != "ok":
        heading = f"## {label}" if markdown else label
        detail = (
            "missing (not refreshed yet)"
            if usage.status == "stale"
            else "not configured"
            if usage.status == "unconfigured"
            else f"unavailable ({usage.status})"
        )
        return [f"{heading}: {detail}"]
    suffix = ", incomplete" if usage.incomplete else ""
    heading = f"## Usage ({usage.day}{suffix})" if markdown else f"Usage ({usage.day}{suffix})"
    total_text = (
        f"{format_tokens(usage.total_tokens)} tokens, "
        f"{format_cost(usage.total_cost, usage.total_tokens)}"
    )
    total_line = f"**Total:** {total_text}" if markdown else f"Total: {total_text}"
    shown = usage.groups[:max_groups]
    group_lines = [
        (
            f"- **{escape_markdown(_clip_group_name(item.group))}:** "
            f"{format_tokens(item.tokens)} tokens, {format_cost(item.cost, item.tokens)}"
        )
        if markdown
        else (
            f"- {_clip_group_name(item.group)}: "
            f"{format_tokens(item.tokens)} tokens, {format_cost(item.cost, item.tokens)}"
        )
        for item in shown
    ]
    overflow = len(usage.groups) - len(shown)
    tail = [f"and {overflow} more {'group' if overflow == 1 else 'groups'}"] if overflow > 0 else []
    return [heading, total_line, *group_lines, *tail]


def compose(sources: Sources, now: datetime, *, markdown: bool = False) -> str:
    title = f"# Slime Mold, {now:%A %Y-%m-%d}" if markdown else f"Slime Mold, {now:%A %Y-%m-%d}"
    numbers = numbers_section(sources, markdown=markdown)
    released = released_section(sources.released, markdown=markdown)
    body = job_text_section(sources.job_text, markdown=markdown)

    def render(job_part: list[str], max_groups: int = MAX_USAGE_GROUPS) -> str:
        sections = [
            [title],
            numbers,
            released,
            job_part,
            usage_section(sources.usage, markdown=markdown, max_groups=max_groups),
        ]
        return "\n\n".join("\n".join(part) for part in sections if part)

    text = render(body)
    if len(text) > MESSAGE_LIMIT and sources.kinds:
        return compose(replace(sources, kinds=()), now, markdown=markdown)
    if (
        len(text) > MESSAGE_LIMIT
        and sources.job_text is not None
        and sources.job_text.text is not None
        and body
    ):
        overhead = len(render(["X"])) - 1
        budget = MESSAGE_LIMIT - overhead
        cut = truncate_lines(body[0], budget) if budget >= MIN_TRUNCATE_BUDGET else ""
        if cut:
            fitted = render([cut])
            if len(fitted) <= MESSAGE_LIMIT:
                return fitted
        body = [f"Summary text missing ({MISSING_REASON_MESSAGE_LIMIT})."]
        text = render(body)
    if len(text) > MESSAGE_LIMIT and sources.usage is not None and sources.usage.groups:
        for count in range(min(MAX_USAGE_GROUPS, len(sources.usage.groups)) - 1, -1, -1):
            candidate = render(body, max_groups=count)
            if len(candidate) <= MESSAGE_LIMIT:
                return candidate
        text = render(body, max_groups=0)
    if len(text) > MESSAGE_LIMIT:
        return truncate_lines(text, MESSAGE_LIMIT)
    return text


def draft(
    settings: DigestSettings,
    progress: Progress | None,
    sources: Sources,
    now: datetime,
    *,
    force: bool = False,
) -> Progress:
    base = progress if progress is not None else Progress(None, {})
    if not force and not due(settings, base, now):
        return base
    text = compose(sources, now, markdown=settings.markdown)
    batch = sources.tasks.batch if sources.tasks is not None else None
    merges_at = (
        sources.merges.through
        if sources.merges is not None
        and sources.merges.readable
        and sources.merges.through is not None
        else base.merges_at
        if base.merges_at is not None or sources.merges is None
        else digest_since(base, now)
    )
    releases_at = (
        base.releases_at
        if sources.released is None
        else sources.released.through
        if sources.released.through is not None
        else releases_since(base, now)
    )
    return Progress(
        base.sent,
        {},
        Pending(
            f"{now:%Y-%m-%d}",
            settings.room,
            text,
            {},
            batch,
            markdown=settings.markdown,
            drafted_at=int(now.timestamp()),
            merges_at=merges_at,
            releases_at=releases_at,
        ),
        last_at=base.last_at,
        merges_at=base.merges_at,
        releases_at=base.releases_at,
    )
