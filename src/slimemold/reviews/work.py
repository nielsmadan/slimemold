import re
import sqlite3
import subprocess
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from slimemold.providers import pace, pace_config
from slimemold.providers.provider_plan import outage_object
from slimemold.reviews import poll, task_list
from slimemold.reviews.pull_list import linked_pull, plain
from slimemold.runtime.files import read_file
from slimemold.runtime.layout import Agent, required_string, valid_name
from slimemold.runtime.leftover_sessions import DispatchAttempt, dispatch_attempt, retry_store_read
from slimemold.runtime.self_exit import Process, processes
from slimemold.scheduler.clock_io import JSON
from slimemold.sessions import terminal
from slimemold.spores import dispatch
from slimemold.spores.attempt_snapshot import inventory, snapshot_query

CONFIG = "work.toml"
KEYS = frozenset(
    (
        "list_command",
        "owner_field",
        "hold_field",
        "link_field",
        "step_field",
        "in_progress_states",
        "blocked_states",
        "maintainer_tag",
        "decision_tag",
        "parked_tag",
        "confirm_tag",
        "push_tag",
        "asked_by_field",
        "detail_field",
        "answer_command",
        "answer_fallback",
        "text_command",
        "stale_after_days",
        "extra_owners",
        "projects",
    )
)
SCHEMA = 1
MAX_ROWS = 5_000
MAX_WAITS = 20
UNOWNED_SHOWN = 50
TITLE = 140
REASON = 1000
LINK = 500
DAY = 86400
OK, UNCONFIGURED, UNREADABLE = "ok", "unconfigured", "unreadable"
IN_PROGRESS, BLOCKED, OTHER = "in_progress", "blocked", "other"
OPEN_PULLS = ("draft", "open")
SESSION_STATES = frozenset(
    ("working", "idle", "compacting", "permission", terminal.NOT_RUNNING, terminal.UNKNOWN)
)
TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})",
    re.IGNORECASE,
)
WARNINGS = {
    ("tasks", UNCONFIGURED): "No task source is configured.",
    ("tasks", UNREADABLE): "The task list could not be read.",
    ("pulls", UNREADABLE): "The pull request list could not be read.",
    ("workers", UNREADABLE): "The dispatched spores could not be read.",
    ("sessions", UNREADABLE): "Session state could not be read.",
}
NO_CLOCK = "The clock's LaunchAgent could not be found or read."
BAD_CONFIG = "The task source's config could not be read."
WAITING_GROUPS = ("pull", "decision", "action", "confirm", "on_hold")
TASKS_UNVERIFIED = "The task list is unavailable, so blocked tasks could not be classified."
PARTIAL_PULLS = "Some repositories of the pull request list have not been read in full."


@dataclass(frozen=True)
class Source[T]:
    status: str
    value: T | None = None
    read_at: int | None = None
    note: str | None = None


@dataclass(frozen=True)
class Settings:
    command: tuple[str, ...]
    owner_field: str | None
    hold_field: str | None
    link_field: str | None
    step_field: str | None
    in_progress: frozenset[str]
    blocked: frozenset[str]
    maintainer_tag: str | None
    stale_after_days: int | None
    extra_owners: tuple[str, ...]
    projects: tuple[tuple[str, str], ...] = ()
    decision_tag: str | None = None
    parked_tag: str | None = None
    confirm_tag: str | None = None
    asked_by_field: str | None = None
    detail_field: str | None = None
    answer_command: tuple[str, ...] | None = None
    answer_fallback: str | None = None
    text_command: tuple[str, ...] | None = None
    push_tag: str | None = None


def word_list(data: Mapping[str, object], key: str) -> list[str]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(word, str) and word for word in value):
        raise ValueError(f"{key}: expected a list of words")
    return value


def project_table(data: Mapping[str, object]) -> tuple[tuple[str, str], ...]:
    value = data.get("projects")
    if value is None:
        return ()
    if not isinstance(value, dict) or not all(
        isinstance(name, str)
        and name
        and plain(name, TITLE) == name
        and isinstance(owner, str)
        and valid_name(owner)
        for name, owner in value.items()
    ):
        raise ValueError("projects: expected a table of project names to agent names")
    return tuple(value.items())


def settings(path: Path) -> Settings | None:
    raw = read_file(path, 48 * 1024, follow=True)
    if raw is None:
        if path.is_symlink():
            raise ValueError("its link leads to no file")
        return None
    data = tomllib.loads(raw.decode())
    if data.keys() - KEYS:
        raise ValueError("invalid work settings")
    owner, hold, link, step, tag, decision_tag, parked_tag, confirm, asked_by, detail, fallback = (
        required_string(data, key) if key in data else None
        for key in (
            "owner_field",
            "hold_field",
            "link_field",
            "step_field",
            "maintainer_tag",
            "decision_tag",
            "parked_tag",
            "confirm_tag",
            "asked_by_field",
            "detail_field",
            "answer_fallback",
        )
    )
    in_progress, blocked = (
        frozenset(word_list(data, key)) for key in ("in_progress_states", "blocked_states")
    )
    days, extras, configured_projects = (
        data.get("stale_after_days"),
        word_list(data, "extra_owners"),
        project_table(data),
    )
    if (
        (days is not None and (type(days) is not int or days < 1))
        or not all(map(valid_name, extras))
        or (fallback is not None and not valid_name(fallback))
        or in_progress & blocked
    ):
        raise ValueError("invalid work settings")
    return Settings(
        task_list.argv(data.get("list_command")),
        owner,
        hold,
        link,
        step,
        in_progress,
        blocked,
        tag,
        days,
        tuple(dict.fromkeys(extras)),
        configured_projects,
        decision_tag,
        parked_tag,
        confirm,
        asked_by,
        detail,
        task_list.argv(data["answer_command"]) if "answer_command" in data else None,
        fallback,
        task_list.argv(data["text_command"]) if "text_command" in data else None,
        required_string(data, "push_tag") if "push_tag" in data else None,
    )


def text(value: object, limit: int = TITLE) -> str | None:
    return (plain(value, limit) or None) if isinstance(value, str) else None


def whole_link(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > LINK or len(value.split()) != 1:
        return None
    return value if plain(value) == value else None


def updated_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value.upper()).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def timestamp(value: object) -> int | None:
    date = updated_time(value)
    return None if date is None else int(date.timestamp())


@dataclass(frozen=True)
class Wait:
    key: str
    title: str
    state: str | None


def whole_step(value: object) -> int | None:
    return value if type(value) is int else None


def wait_entry(item: object) -> Wait | None:
    if not isinstance(item, dict):
        return None
    key = text(item.get("key"))
    raw_title, raw_state = item.get("title"), item.get("state")
    if key is None or not isinstance(raw_title, str) or not isinstance(raw_state, str | None):
        return None
    return Wait(key, plain(raw_title, TITLE), text(raw_state))


def waits_list(value: object) -> tuple[Wait, ...] | None:
    if not isinstance(value, list):
        return None
    found: list[Wait] = []
    for item in value:
        entry = wait_entry(item)
        if entry is not None:
            found.append(entry)
            if len(found) == MAX_WAITS:
                break
    return tuple(found)


@dataclass(frozen=True)
class Task:
    key: str
    title: str
    state: str | None
    phase: str
    hold_reason: str | None
    link: str | None
    updated_at: int | None
    for_maintainer: bool
    stale: bool | None
    step: int | None = None
    waits_for: tuple[Wait, ...] | None = None
    project: str | None = None


def task_dict(task: Task) -> dict[str, object]:
    data = asdict(task)
    if data["waits_for"] is not None:
        data["waits_for"] = list(data["waits_for"])
    return data


@dataclass(frozen=True)
class Parsed:
    owner: str | None
    task: Task
    bad_update: bool
    safe_key: str | None = field(compare=False)
    updated_us: int | None = field(compare=False)
    full_hold: str | None = field(compare=False)
    needs: str | None = None
    only_pushes: bool = False
    asked_by: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class Tasks:
    owned: tuple[tuple[str | None, Task], ...]
    bad_updates: int
    identified: Mapping[str, Parsed]


def phase(word: object, state: str | None, config: Settings) -> str:
    if state is None:
        return "unknown"
    if word in config.in_progress:
        return IN_PROGRESS
    return BLOCKED if word in config.blocked else OTHER


def stale(
    task_phase: str, hold: str | None, updated: int | None, days: int, now: int
) -> bool | None:
    if task_phase == BLOCKED and hold is not None:
        return False
    return None if updated is None else now - updated >= days * DAY


def task_needs(tags: Sequence[object], config: Settings) -> str | None:
    if not (config.decision_tag or config.parked_tag or config.confirm_tag):
        return None
    if config.parked_tag is not None and config.parked_tag in tags:
        return "parked"
    if config.decision_tag is not None and config.decision_tag in tags:
        return "decision"
    if config.confirm_tag is not None and config.confirm_tag in tags:
        return "confirm"
    return "action"


def only_pushes(tags: Sequence[object], config: Settings) -> bool:
    return (
        config.push_tag is not None
        and config.push_tag in tags
        and config.decision_tag not in tags
        and config.confirm_tag not in tags
    )


def parsed(row: object, config: Settings, now: int) -> tuple[str, Parsed]:
    if not isinstance(row, dict):
        raise TypeError("invalid task")
    uid, key, title = (row.get(name) for name in ("uid", "key", "title"))
    fields, tags = row.get("fields"), row.get("tags")
    fields = {} if fields is None else fields
    tags = [] if tags is None else tags
    word, stamp = row.get("state"), row.get("updated")
    if not (
        isinstance(uid, str)
        and uid.strip()
        and isinstance(key, str)
        and isinstance(title, str)
        and isinstance(fields, dict)
        and isinstance(tags, list)
        and isinstance(word, str | None)
    ):
        raise ValueError("invalid task")
    date = updated_time(stamp)
    state, updated, days = (
        text(word),
        None if date is None else int(date.timestamp()),
        config.stale_after_days,
    )
    task_phase = phase(word, state, config)
    held = fields.get(config.hold_field) if config.hold_field else None
    hold = text(held, REASON)
    owner = fields.get(config.owner_field) if config.owner_field else None
    task = Task(
        plain(key, TITLE),
        plain(title, TITLE),
        state,
        task_phase,
        hold,
        whole_link(fields.get(config.link_field)) if config.link_field else None,
        updated,
        config.maintainer_tag is not None and config.maintainer_tag in tags,
        None if days is None else stale(task_phase, hold, updated, days, now),
        whole_step(fields.get(config.step_field)) if config.step_field else None,
        waits_list(row.get("waits")),
        text(row.get("project")),
    )
    bad_update = stamp is not None and updated is None
    needs = task_needs(tags, config)
    asker = (
        fields.get(config.asked_by_field) if needs == "confirm" and config.asked_by_field else None
    )
    separate = config.detail_field if config.detail_field != config.hold_field else None
    detail = fields.get(separate) if needs == "confirm" and separate else None
    return uid, Parsed(
        owner if isinstance(owner, str) else None,
        task,
        bad_update,
        key if task_list.KEY.fullmatch(key) else None,
        None if date is None else (date - datetime(1970, 1, 1, tzinfo=UTC)) // datetime.resolution,
        held if isinstance(held, str) else None,
        needs,
        only_pushes(tags, config),
        asker if isinstance(asker, str) and valid_name(asker) else None,
        text(detail, REASON),
    )


def tasks(rows: Sequence[object], config: Settings, now: int) -> Tasks:
    if len(rows) > MAX_ROWS:
        raise ValueError("too many tasks")
    found: dict[str, Parsed] = {}
    for row in rows:
        uid, item = parsed(row, config, now)
        before = found.setdefault(uid, item)
        if before != item:
            raise ValueError("conflicting tasks")
        if (before.safe_key, before.updated_us) != (item.safe_key, item.updated_us):
            found[uid] = replace(before, safe_key=None, updated_us=None)
    return Tasks(
        tuple((item.owner, item.task) for item in found.values()),
        sum(item.bad_update for item in found.values()),
        found,
    )


def read_tasks(
    path: Path, env: Mapping[str, str], now: int
) -> tuple[Source[Tasks], Settings | None]:
    try:
        config = settings(path)
    except (OSError, ValueError, TypeError, RecursionError):
        return Source(UNREADABLE, note=BAD_CONFIG), None
    if config is None:
        return Source(UNCONFIGURED), None
    try:
        found = tasks(task_list.rows(config.command, env), config, now)
    except (OSError, ValueError, TypeError, RecursionError):
        return Source(UNREADABLE), config
    return Source(OK, found, now), config


Pull = dict[str, Any]


@dataclass(frozen=True)
class Pulls:
    rows: list[Pull]
    partial: bool
    states: Mapping[str, str] = field(default_factory=dict)


def read_pulls(listing: Callable[[], Mapping[str, Any]]) -> Source[Pulls]:
    try:
        repos = listing()["repos"]
    except (OSError, ValueError, TypeError, RecursionError):
        return Source(UNREADABLE)
    rows = [
        {"repo": repo["repo"], **pull, "title": plain(pull["title"], TITLE)}
        for repo in repos
        for pull in repo["pulls"]
        if pull["state"] in OPEN_PULLS
    ]
    states = {
        f"{repo['repo']}#{pull['number']}".lower(): pull["state"]
        for repo in repos
        for pull in repo["pulls"]
    }
    read = [repo["read_at"] for repo in repos if repo["read_at"] is not None]
    if repos and not read:
        return Source(UNREADABLE)
    partial = any(repo["read_at"] is None or not repo["complete"] for repo in repos)
    return Source(OK, Pulls(rows, partial, states), min(read, default=None))


@dataclass(frozen=True)
class Worker:
    project: str
    task: str
    profile: str
    state: str
    since: int | None


def worker_state(
    row: JSON, attempt: DispatchAttempt, table: Mapping[int, Process], now: int
) -> tuple[str, int | None] | None:
    retiring = [
        found
        for key in ("retirement", "failed_start_retirement")
        if (found := row.get(key)) is not None
    ]
    if attempt.state == "verified_exit" or "exited" in retiring:
        return None
    roots = attempt.start.roots.values() if attempt.start else ()
    pins = attempt.generations or frozenset(roots)
    if pins:
        if not any(pin.live(table) for pin in pins):
            return None
    elif not (
        attempt.start and attempt.readiness == "pending" and now < (attempt.readiness_deadline or 0)
    ):
        return None
    if attempt.state == "finish_requested" or retiring or attempt.readiness == "failed":
        state = "closing"
    else:
        state = "running" if attempt.state == "live" else "starting"
    return state, min((pin.started_at for pin in pins), default=None)


def worker(row: JSON, profile: str, table: Mapping[int, Process], now: int) -> Worker | None:
    lifecycle = worker_state(row, dispatch_attempt(row), table, now)
    if lifecycle is None:
        return None
    project, _, name = str(row["task"]).partition("/")
    return Worker(project, name, plain(profile, TITLE), *lifecycle)


def dispatched(directory: Path) -> list[tuple[JSON, str]]:
    def read(db: sqlite3.Connection | None) -> list[tuple[JSON, str]]:
        found = [] if db is None else inventory(db)
        if db is None or not found:
            return []
        profiles = dict(
            db.execute(
                "SELECT a.attempt_id,r.profile FROM attempts a JOIN requests r USING(receipt)"
            )
        )
        return [(row, str(profiles[row["attempt"]])) for row in found]

    return retry_store_read(lambda: snapshot_query(directory / dispatch.NAME, read)[1])


def read_workers(directory: Path, now: int) -> Source[dict[str, list[Worker]]]:
    try:
        rows, table = dispatched(directory), processes()
        found = [(str(row["lead"]), worker(row, profile, table, now)) for row, profile in rows]
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return Source(UNREADABLE)
    held: dict[str, list[Worker]] = {}
    for lead, item in found:
        if item is not None:
            held.setdefault(lead, []).append(item)
    ordered = {
        lead: sorted(items, key=lambda w: (w.project, w.task)) for lead, items in held.items()
    }
    return Source(OK, ordered, now)


def session(matches: Sequence[terminal.Row], *, complete: bool = True) -> dict[str, object]:
    if len(matches) != 1:
        state = terminal.UNKNOWN if matches or not complete else terminal.NOT_RUNNING
        return {"state": state, "since": None, "title": None}
    row = matches[0]
    return {
        "state": row.state if row.state in SESSION_STATES else terminal.UNKNOWN,
        "since": timestamp(row.observed_at),
        "title": text(row.title),
    }


def read_sessions(
    agents: Sequence[Agent],
    extras: Sequence[str],
    env: Mapping[str, str],
    run: terminal.Run,
    now: int,
) -> Source[dict[str, dict[str, object]]]:
    try:
        view = terminal.observed(agents, env, run, probe_panes=False)
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        TypeError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        return Source(UNREADABLE)
    if view.seen.bound is None or not view.heard:
        return Source(UNREADABLE)
    found = {row.name: session([row]) for row in view.managed}
    for name in extras:
        matches = [item.row for item in view.unmanaged if item.row.name == name]
        found[name] = session(matches, complete=not view.problems)
    return Source(OK, found, now)


@dataclass(frozen=True)
class Owner:
    name: str
    group: str | None
    kind: str


def total[T](items: Sequence[T] | None, holds: Callable[[T], bool]) -> int | None:
    return None if items is None else sum(map(holds, items))


def waits_for_maintainer(pull: Pull) -> bool:
    return bool(pull["waiting_for"]["kind"] == "maintainer")


def pull_states(source: Source[Pulls]) -> Mapping[str, str]:
    return {} if source.value is None else source.value.states


def linked_state(link: object, states: Mapping[str, str]) -> str | None:
    key = linked_pull(link) if isinstance(link, str) else None
    return None if key is None else states.get(key)


def task_entry(task: Task, states: Mapping[str, str]) -> dict[str, object]:
    return {**task_dict(task), "pull_state": linked_state(task.link, states)}


def waiting_states(found: Mapping[str, object], states: Mapping[str, str]) -> dict[str, object]:
    def mark(item: object) -> object:
        if isinstance(item, dict) and item.get("kind") == "task":
            return {**item, "pull_state": linked_state(item.get("url"), states)}
        return item

    marked = dict(found)
    for name in ("items", "snoozed"):
        if isinstance(rows := marked.get(name), list):
            marked[name] = [mark(row) for row in rows]
    return marked


def blocked_task_keys(listed: Tasks | None) -> frozenset[str]:
    if listed is None:
        return frozenset()
    phases: dict[str, list[str]] = {}
    for _, task in listed.owned:
        phases.setdefault(task.key, []).append(task.phase)
    return frozenset(
        key for key, found in phases.items() if found and all(p == BLOCKED for p in found)
    )


def classify_waiting_item(item: Mapping[str, object], blocked: Callable[[str], bool]) -> str:
    if item.get("kind") == "pull":
        return "pull"
    needs = item.get("needs")
    if needs == "parked":
        return "on_hold"
    if needs == "confirm":
        return "confirm"
    if needs == "decision":
        return "decision"
    if needs is None and item.get("kind") == "task":
        key = item.get("key")
        if isinstance(key, str) and blocked(key):
            return "on_hold"
    return "action"


def waiting_group_counts(items: Sequence[Mapping[str, object]]) -> dict[str, int]:
    counts = dict.fromkeys(WAITING_GROUPS, 0)
    for item in items:
        group = item.get("group")
        if isinstance(group, str) and group in counts:
            counts[group] += 1
    return counts


def enrich_waiting(
    found: Mapping[str, object],
    tasks_source: Source[Tasks],
    states: Mapping[str, str],
) -> dict[str, object]:
    marked = waiting_states(found, states)
    blocked_keys = blocked_task_keys(tasks_source.value)
    raw_items = marked.get("items")
    items_list = raw_items if isinstance(raw_items, list) else []
    classified = [
        {**row, "group": classify_waiting_item(row, blocked_keys.__contains__)}
        if isinstance(row, dict)
        else row
        for row in items_list
    ]
    dict_items = [row for row in classified if isinstance(row, dict)]
    group_counts = waiting_group_counts(dict_items)
    needs_fallback = any(
        row.get("kind") == "task" and row.get("needs") is None for row in dict_items
    )
    unverified = tasks_source.status != OK and needs_fallback
    complete = bool(marked.get("complete")) and not unverified
    raw_problems = marked.get("problems")
    problems = list(raw_problems) if isinstance(raw_problems, list) else []
    if (
        unverified
        and TASKS_UNVERIFIED not in problems
        and "The task list could not be read." not in problems
    ):
        problems.append(TASKS_UNVERIFIED)
    return {
        **marked,
        "complete": complete,
        "problems": problems,
        "items": classified,
        "counts": group_counts,
        "waiting_count": len(dict_items) - group_counts["on_hold"],
    }


def pull_repo_of_key(key: str) -> str | None:
    hash_pos = key.find("#")
    return key[:hash_pos] if hash_pos > 0 else None


def project_task_counts(project_tasks: Sequence[Task]) -> dict[str, object]:
    in_progress = sum(1 for t in project_tasks if t.phase == IN_PROGRESS)
    blocked = sum(1 for t in project_tasks if t.phase == BLOCKED)
    not_started_tasks = [t for t in project_tasks if t.phase not in (IN_PROGRESS, BLOCKED)]
    state_totals: dict[str | None, int] = {}
    for t in not_started_tasks:
        state_totals[t.state] = state_totals.get(t.state, 0) + 1
    by_state = [
        {"state": state, "count": count}
        for state, count in sorted(
            state_totals.items(),
            key=lambda pair: (
                -pair[1],
                pair[0] is None,
                (pair[0] or "").lower(),
                pair[0] or "",
            ),
        )
    ]
    return {
        "in_progress": in_progress,
        "blocked": blocked,
        "not_started": len(not_started_tasks),
        "by_state": by_state,
    }


def empty_project_counts() -> dict[str, object]:
    return {
        "in_progress": None,
        "blocked": None,
        "not_started": None,
        "by_state": None,
    }


def project_waiting_count(
    items: Sequence[Mapping[str, object]],
    repos: Sequence[str] | None,
    task_keys: frozenset[str],
) -> int:
    repo_set = frozenset(r.lower() for r in repos) if repos is not None else frozenset()
    count = 0
    for item in items:
        if item.get("group") == "on_hold":
            continue
        key = item.get("key")
        if not isinstance(key, str):
            continue
        if item.get("kind") == "pull":
            repo = pull_repo_of_key(key)
            if repo is not None and repo.lower() in repo_set:
                count += 1
        elif key in task_keys:
            count += 1
    return count


def summarize_projects(
    projects: Sequence[Mapping[str, object]],
    tasks_source: Source[Tasks],
    waiting_doc: Mapping[str, object],
) -> list[dict[str, object]]:
    listed = tasks_source.value
    all_tasks = [task for _, task in listed.owned] if listed is not None else []
    raw_items = waiting_doc.get("items")
    waiting_items = (
        [row for row in raw_items if isinstance(row, dict)] if isinstance(raw_items, list) else []
    )
    list_complete = bool(waiting_doc.get("complete"))
    tasks_ok = tasks_source.status == OK
    summaries: list[dict[str, object]] = []
    for project in projects:
        name = project["name"]
        repos = project["repos"]
        repo_list = repos if isinstance(repos, list) else None
        if listed is not None:
            proj_tasks = [t for t in all_tasks if t.project == name]
            proj_counts = project_task_counts(proj_tasks)
            task_keys = frozenset(t.key for t in proj_tasks)
        else:
            proj_counts = empty_project_counts()
            task_keys = frozenset()
        summaries.append(
            {
                **project,
                "waiting_count": project_waiting_count(waiting_items, repo_list, task_keys),
                "waiting_complete": list_complete and tasks_ok and repo_list is not None,
                "counts": proj_counts,
            }
        )
    return summaries


def counts(
    found: Sequence[Task] | None,
    days: int | None,
    *,
    for_maintainer: int | None,
    pulls: int | None,
    workers: int | None,
) -> dict[str, int | None]:
    return {
        "in_progress": total(found, lambda t: t.phase == IN_PROGRESS),
        "blocked": total(found, lambda t: t.phase == BLOCKED),
        "for_maintainer": for_maintainer,
        "pulls": pulls,
        "workers": workers,
        "stale": None if days is None else total(found, lambda t: t.stale is True),
    }


def tier(task: Task) -> int:
    if task.for_maintainer:
        return 0
    return 1 if task.phase == BLOCKED else 2


def unowned(
    found: Sequence[Task] | None, days: int | None, states: Mapping[str, str]
) -> dict[str, object]:
    shown = sorted(found or (), key=tier)
    return {
        "count": None if found is None else len(found),
        "counts": counts(
            found,
            days,
            for_maintainer=total(found, lambda t: t.for_maintainer),
            pulls=None,
            workers=None,
        ),
        "tasks": [task_entry(t, states) for t in shown[:UNOWNED_SHOWN]],
    }


@dataclass(frozen=True)
class Sources:
    tasks: Source[Tasks]
    pulls: Source[Pulls]
    workers: Source[dict[str, list[Worker]]]
    sessions: Source[dict[str, dict[str, object]]]

    def named(self) -> tuple[tuple[str, Source[Any]], ...]:
        return tuple((f.name, getattr(self, f.name)) for f in fields(self))


def owner_entry(owner: Owner, sources: Sources, days: int | None) -> dict[str, object]:
    listed, read = sources.tasks.value, sources.pulls.value
    rows = None if read is None else read.rows
    running, seen = sources.workers.value, sources.sessions.value
    found = None if listed is None else [t for name, t in listed.owned if name == owner.name]
    pulls = None if rows is None else [p for p in rows if p.get("agent") == owner.name]
    workers = None if running is None else running.get(owner.name, [])
    waiting = None
    if sources.tasks.status != UNREADABLE and pulls is not None:
        tagged = sum(t.for_maintainer for t in found or ())
        waiting = sum(map(waits_for_maintainer, pulls)) + tagged
    return {
        "name": owner.name,
        "group": owner.group,
        "kind": owner.kind,
        "session": None if seen is None else seen[owner.name],
        "counts": counts(
            found,
            days,
            for_maintainer=waiting,
            pulls=None if pulls is None else len(pulls),
            workers=None if workers is None else len(workers),
        ),
        "tasks": [task_entry(t, pull_states(sources.pulls)) for t in found or ()],
        "pulls": pulls or [],
        "workers": [asdict(w) for w in workers or ()],
    }


def warnings(sources: Sources, skipped: Sequence[str], *, clock_unseen: bool) -> list[str]:
    found = [NO_CLOCK] if clock_unseen else []
    found += [
        source.note or WARNINGS[name, source.status]
        for name, source in sources.named()
        if source.status != OK
    ]
    if sources.pulls.value and sources.pulls.value.partial:
        found.append(PARTIAL_PULLS)
    bad = sources.tasks.value.bad_updates if sources.tasks.value else 0
    if bad:
        tasks_have = "task has" if bad == 1 else "tasks have"
        found.append(f"{bad} {tasks_have} an unreadable update time.")
    if skipped:
        names = ", ".join(skipped)
        found.append(f"Extra owners skipped because a configured agent has the name: {names}.")
    return found


def document(  # noqa: PLR0913
    owners: Sequence[Owner],
    sources: Sources,
    skipped: Sequence[str],
    days: int | None,
    now: int,
    *,
    clock_unseen: bool,
) -> dict[str, object]:
    listed = sources.tasks.value
    names = {owner.name for owner in owners}
    loose = None if listed is None else [t for name, t in listed.owned if name not in names]
    return {
        "schema_version": SCHEMA,
        "generated_at": now,
        "stale_after_days": days,
        "warnings": warnings(sources, skipped, clock_unseen=clock_unseen),
        "sources": {
            name: {"status": source.status, "read_at": source.read_at}
            for name, source in sources.named()
        },
        "owners": [owner_entry(owner, sources, days) for owner in owners],
        "unowned": unowned(loose, days, pull_states(sources.pulls)),
    }


def read_projects(config: Settings | None, poll_path: Path) -> list[dict[str, object]]:
    if config is None or not config.projects:
        return []
    try:
        poll_settings = poll.load_settings(poll_path)
    except (OSError, ValueError, RecursionError):
        poll_readable = False
        poll_settings = None
    else:
        poll_readable = not (poll_settings is None and poll_path.is_symlink())
    return [
        {
            "name": name,
            "owner": owner,
            "repos": (
                None
                if not poll_readable
                else (
                    []
                    if poll_settings is None
                    else [repo.slug for repo in poll_settings.repos if repo.owned_by(owner)]
                )
            ),
        }
        for name, owner in config.projects
    ]


def report(  # noqa: PLR0913
    agents: Sequence[Agent],
    config_dir: Path,
    state_dir: Path,
    *,
    env: Mapping[str, str],
    task_env: Mapping[str, str],
    run: terminal.Run,
    listing: Callable[[], Mapping[str, Any]],
    waiting: Callable[[], Mapping[str, object]],
    now: int,
    clock_unseen: bool,
) -> dict[str, object]:
    found_tasks, config = read_tasks(config_dir / CONFIG, task_env, now)
    configured = config.extra_owners if config else ()
    agent_names = {agent.name for agent in agents}
    extras = [name for name in configured if name not in agent_names]
    owners = [
        *(Owner(a.name, text(a.group), "managed") for a in agents),
        *(Owner(name, None, "extra") for name in extras),
    ]
    sources = Sources(
        found_tasks,
        read_pulls(listing),
        read_workers(state_dir, now),
        read_sessions(agents, extras, env, run, now),
    )
    skipped = [name for name in configured if name in agent_names]
    days = config.stale_after_days if config else None
    result = document(owners, sources, skipped, days, now, clock_unseen=clock_unseen)
    try:
        pacing = pace_config.load_settings(config_dir / pace_config.CONFIG)
        subscriptions = pace.subscriptions(state_dir, pacing, now)
    except (OSError, ValueError, RecursionError):
        subscriptions = None
        result["warnings"] = [
            *warnings(sources, skipped, clock_unseen=clock_unseen),
            "The subscription settings could not be read.",
        ]
    waiting_doc = enrich_waiting(waiting(), sources.tasks, pull_states(sources.pulls))
    return {
        **result,
        "projects": summarize_projects(
            read_projects(config, config_dir / "poll.toml"),
            sources.tasks,
            waiting_doc,
        ),
        "waiting_for_maintainer": waiting_doc,
        "providers": outage_object(config_dir, now),
        "subscriptions": subscriptions,
    }
