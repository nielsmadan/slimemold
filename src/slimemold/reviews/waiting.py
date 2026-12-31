import contextlib
import json
import math
import os
import re
import stat
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from slimemold.diagnostics.alerts import counted
from slimemold.diagnostics.health import INTERVAL
from slimemold.reviews import (
    github,
    poll,
    pull_list,
    waiting_answers,
    waiting_pushed,
    waiting_pushes,
    work,
)
from slimemold.reviews.poll import Settings, load_settings
from slimemold.runtime.files import read_file, replace_file

FAILING_CHECKS = "checks fail; nobody is assigned"

CONFIG = "waiting.toml"
NAME = "waiting.json"
SNOOZES = "waiting-snoozes.json"
LOCK = "waiting.lock"
REQUESTS_DIR = "waiting-requests"
REQUESTS_MODE = 0o700
COLLECT_LOCK = "waiting-collect.lock"
COLLECT_WORKERS = 4
COLLECT_DEADLINE = 20.0
COLLECT_LOCK_WAIT = 20.0
REFRESH_TIMEOUT = 28.0
PICKUP_TIMEOUT = 12.0
REFRESH_POLL = 0.05
STALE_REQUEST_SECONDS = 120.0
VERSION = 1
SNOOZE_VERSION = 1
EARLIER_REASON = 200
LIMIT = 4 * 1024 * 1024
SNOOZE_LIMIT = 1024 * 1024
STALE_AFTER = 4 * INTERVAL
HOUR = 3600
SNOOZE_MAX_DAYS = 7
SNOOZE_MAX_SECONDS = SNOOZE_MAX_DAYS * 24 * HOUR
LOCK_WAIT = 5.0
PULL, TASK, WAIT = "pull", "task", "wait"
NEEDS = frozenset(("decision", "action", "parked", "confirm"))

NOT_CONFIGURED = "The GitHub poll is not configured, so nothing is collected."
BAD_POLL_CONFIG = "The poll's config could not be read."
NOT_COLLECTED = "Nothing has been collected yet."
UNREADABLE = "The stored list could not be read."
SEARCH_FAILED = "The search for review requests failed."
SEARCH_CUT = "More pull requests request a review than the search read."
SEARCH_PARTIAL = "GitHub answered the search for review requests only in part."
PULLS_UNREAD = "The pull request list could not be read."
PULLS_PARTIAL = "Some repositories of the pull request list have not been read lately or in full."
TASKS_UNREAD = "The task list could not be read."
NAMES_UNREAD = "The maintainer's names could not be read, so waits may be out of date."
SNOOZES_UNREAD = "The snoozed list could not be read."


@dataclass(frozen=True)
class Item:
    kind: str
    key: str
    title: str
    url: str | None = None
    owner: str | None = None
    since: str | None = None
    reason: str | None = None
    asked_by: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class Part:
    items: tuple[Item, ...] = ()
    read_at: int | None = None
    problems: tuple[str, ...] = ()
    needs: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Stored:
    maintainer: str
    search: Part = Part()
    listed: Part = Part()
    tasks: Part = Part()
    collected_at: float | None = None
    gone: Mapping[str, int] = field(default_factory=dict)
    search_started_at: float | None = None
    tasks_started_at: float | None = None
    bots: Mapping[str, str] = field(default_factory=dict)
    listed_read_at: Mapping[str, int] = field(default_factory=dict)
    pushes: waiting_pushes.Records = field(default_factory=dict)


@dataclass(frozen=True)
class Snooze:
    kind: str
    key: str
    until: str
    snoozed_at: str
    since: str | None = None
    reason: str | None = None


def names(path: Path) -> tuple[str, ...]:
    raw = read_file(path, 48 * 1024, follow=True)
    if raw is None:
        return ()
    data = tomllib.loads(raw.decode())
    found = data.get("maintainer_names")
    if data.keys() != {"maintainer_names"} or not isinstance(found, list):
        raise ValueError(f"{path}: expected only maintainer_names, a list of names")
    if not all(isinstance(name, str) and name.strip() for name in found):
        raise ValueError(f"{path}: maintainer_names holds something that is not a name")
    return tuple(name.strip() for name in found)


def moment(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def ref(slug: str, number: int) -> str:
    return f"{slug}#{number}"


def web_link(link: str | None) -> str | None:
    return link if link and link.startswith(("https://", "http://")) else None


def named(reason: str | None, wanted: Sequence[str]) -> bool:
    return reason is not None and any(
        re.search(rf"(?<!\w){re.escape(name)}(?!\w)", reason, re.IGNORECASE) for name in wanted
    )


def kind_of(row: work.Parsed, wanted: Sequence[str]) -> str | None:
    if row.task.for_maintainer:
        return TASK
    return WAIT if row.task.phase == work.BLOCKED and named(row.full_hold, wanted) else None


def task_items(
    found: work.Tasks, wanted: Sequence[str] | None, before: Sequence[Item], now: int
) -> tuple[tuple[Item, ...], dict[str, str]]:
    since = {item.key: item.since for item in before}
    waited = {item.key for item in before if item.kind == WAIT}

    def kind(row: work.Parsed) -> str | None:
        if wanted is not None:
            return kind_of(row, wanted)
        # Without the names, an earlier wait stays while its task is still blocked.
        kept = row.task.phase == work.BLOCKED and row.task.key in waited
        return TASK if row.task.for_maintainer else (WAIT if kept else None)

    selected = [
        (row, found_kind)
        for row in found.identified.values()
        if (found_kind := kind(row)) is not None
    ]
    items = tuple(
        Item(
            found_kind,
            row.task.key,
            row.task.title,
            web_link(row.task.link),
            row.owner,
            since.get(row.task.key) or moment(now),
            row.task.hold_reason,
            row.asked_by,
            row.detail,
        )
        for row, found_kind in selected
    )
    needs = {row.task.key: row.needs for row, _ in selected if row.needs is not None}
    return items, needs


@dataclass(frozen=True)
class TaskRead:
    at: int
    found: work.Tasks | None = None
    wanted: tuple[str, ...] | None = None
    failed: bool = False
    text_command: tuple[str, ...] | None = None
    fallback: str | None = None

    def for_maintainer(self) -> dict[str, int | None]:
        rows = self.found.identified.values() if self.found else ()
        return {
            row.safe_key: row.updated_us
            for row in rows
            if row.task.for_maintainer and row.safe_key is not None
        }


def without_finished(part: Part, read: TaskRead, records: waiting_pushes.Records) -> Part:
    rows = read.found.identified.values() if read.found else ()
    left = {
        row.safe_key
        for row in rows
        if row.only_pushes
        and row.safe_key is not None
        and waiting_pushed.finished(records.get(row.safe_key))
    }
    return Part(
        tuple(item for item in part.items if item.kind != TASK or item.key not in left),
        part.read_at,
        part.problems,
        {key: needs for key, needs in part.needs.items() if key not in left},
    )


def read_tasks(config_dir: Path, env: Mapping[str, str], now: int) -> TaskRead:
    found, config = work.read_tasks(config_dir / work.CONFIG, env, now)
    if found.value is None:
        return TaskRead(now, failed=found.status != work.UNCONFIGURED)
    try:
        wanted: tuple[str, ...] | None = names(config_dir / CONFIG)
    except (OSError, ValueError, RecursionError):
        wanted = None
    command = config.text_command if config else None
    fallback = config.answer_fallback if config else None
    return TaskRead(now, found.value, wanted, text_command=command, fallback=fallback)


def tasks_part(
    read: TaskRead, before: Part, answers: waiting_answers.Answers | None = None
) -> Part:
    if read.failed:
        return replace(before, problems=(TASKS_UNREAD,))
    if read.found is None:
        return Part(read_at=read.at)
    problems = (NAMES_UNREAD,) if read.wanted is None else ()
    items, needs = task_items(read.found, read.wanted, before.items, read.at)
    if answers:
        # A writer may have removed the tag before its reply was lost.
        pending = {a.key for a in answers.values() if a.written_at is None}
        missing = pending - {item.key for item in items}
        for item in before.items:
            if item.key in missing and before.needs.get(item.key) == "confirm":
                items += (item,)
                needs[item.key] = "confirm"
    return Part(items, read.at, problems, needs)


def search_tokens(
    settings: Settings, env: Mapping[str, str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    tokens = [env["GH_TOKEN"]] if env.get("GH_TOKEN") else []
    missing = []
    for repo in settings.repos:
        try:
            tokens.append(github.token_for(repo.slug, env))
        except ValueError as exc:
            missing.append(str(exc))
    return tuple(dict.fromkeys(tokens)), tuple(missing)


def stored_checks_map(
    stored: Mapping[str, pull_list.Entry],
) -> dict[tuple[str, int], str]:
    return {
        (slug.lower(), pull.number): pull.checks
        for slug, entry in stored.items()
        for pull in entry.pulls
        if pull.state in pull_list.OPEN
    }


def request_item(
    found: github.Requested,
    watched: frozenset[str] = frozenset(),
    *,
    repos: Mapping[str, poll.Repo] = {},
    stored_checks: Mapping[tuple[str, int], str] = {},
) -> Item | None:
    if found.draft:
        return None
    slug = found.repo.lower()
    repo = repos.get(slug)
    is_watched = repo is not None or slug in watched
    if is_watched:
        judged = stored_checks.get((slug, found.number))
        if judged is not None:
            if judged in ("failing", "running"):
                return None
        elif found.checks in pull_list.RUNNING or (
            found.checks in poll.FAILED and (repo is None or repo.ignored_status is None)
        ):
            return None
    reason = FAILING_CHECKS if (not is_watched and found.checks in poll.FAILED) else None
    at = work.updated_time(found.requested_at)
    return Item(
        PULL,
        ref(found.repo, found.number),
        pull_list.plain(found.title, work.TITLE),
        found.url,
        since=None if at is None else moment(int(at.timestamp())),
        reason=reason,
    )


def check_rank(state: str | None) -> int:
    if state in poll.FAILED:
        return 4
    if state in pull_list.RUNNING:
        return 3
    if state == "SUCCESS":
        return 2
    return 0 if state == poll.WITHHELD else 1


def combined_requests(answers: Sequence[github.Requests]) -> tuple[github.Requested, ...]:
    merged_reqs: dict[tuple[str, int], github.Requested] = {}
    for answer in answers:
        for found in answer.found:
            key = (found.repo.lower(), found.number)
            prev = merged_reqs.get(key)
            if prev is None:
                merged_reqs[key] = found
                continue
            checks = (
                found.checks if check_rank(found.checks) > check_rank(prev.checks) else prev.checks
            )
            requested_at = max(
                (t for t in (prev.requested_at, found.requested_at) if t is not None),
                default=None,
            )
            merged_reqs[key] = replace(
                prev,
                draft=prev.draft or found.draft,
                checks=checks,
                requested_at=requested_at,
                bot=prev.bot or found.bot,
            )
    return tuple(merged_reqs.values())


def search_part(
    answers: Sequence[github.Requests],
    *,
    failed: bool,
    before: Part,
    now: int,
    context: tuple[Settings, Mapping[str, pull_list.Entry]] | None = None,
) -> Part:
    repos = {repo.slug.lower(): repo for repo in context[0].repos} if context else {}
    stored_checks = stored_checks_map(context[1]) if context else {}
    items = tuple(
        item
        for found in combined_requests(answers)
        if (
            item := request_item(
                found,
                repos=repos,
                stored_checks=stored_checks,
            )
        )
        is not None
    )
    problems = (
        *([SEARCH_CUT] if any(answer.cut for answer in answers) else []),
        *([SEARCH_PARTIAL] if any(answer.partial for answer in answers) else []),
    )
    if failed and not answers:
        return replace(before, problems=(SEARCH_FAILED,))
    return Part(items, now, (*([SEARCH_FAILED] if failed else []), *problems))


def listed_items(settings: Settings, stored: Mapping[str, pull_list.Entry]) -> tuple[Item, ...]:
    return tuple(
        Item(PULL, ref(repo.slug, pull.number), pull.title[: work.TITLE], pull.url, pull.agent)
        for repo in settings.repos
        if repo.slug in stored
        for pull in stored[repo.slug].pulls
        if pull.state == "open"
        and pull.checks not in ("failing", "running")
        and pull.waiting_for.kind == "maintainer"
    )


def owned(
    items: Iterable[Item], settings: Settings, stored: Mapping[str, pull_list.Entry]
) -> tuple[Item, ...]:
    agents = {
        ref(slug, pull.number).lower(): pull.agent
        for slug, entry in stored.items()
        for pull in entry.pulls
    }
    leads = {repo.slug.lower(): repo.lead for repo in settings.repos}

    def owner(key: str) -> str | None:
        return agents.get(key.lower()) or leads.get(key.partition("#")[0].lower())

    return tuple(replace(item, owner=owner(item.key)) for item in items)


def read_in_full(entry: pull_list.Entry | None, now: int) -> bool:
    if entry is None or entry.read_at is None:
        return False
    return entry.complete and now - entry.read_at <= STALE_AFTER


def listed_part(settings: Settings, stored: Mapping[str, pull_list.Entry], now: int) -> Part:
    entries = [stored.get(repo.slug) for repo in settings.repos]
    whole = all(read_in_full(entry, now) for entry in entries)
    oldest = min((e.read_at for e in entries if e and e.read_at is not None), default=None)
    return Part(
        listed_items(settings, stored), oldest if whole else None, () if whole else (PULLS_PARTIAL,)
    )


def read_listed(
    settings: Settings, path: Path, now: int
) -> tuple[Part, Mapping[str, pull_list.Entry]]:
    try:
        stored = pull_list.load(path, settings.dev)
    except (OSError, ValueError):
        stored = None
    if stored is None:
        return Part(problems=(PULLS_UNREAD,)), {}
    return listed_part(settings, stored, now), stored


def target_repos(
    settings: Settings,
    before: Stored,
    pulls: Mapping[str, pull_list.Entry],
    extra_keys: Iterable[str] = (),
) -> tuple[poll.Repo, ...]:
    gone = prune_gone(before.gone, settings, pulls)
    present = {
        key.partition("#")[0].lower()
        for key in (
            *(i.key for i in (*before.search.items, *before.listed.items) if i.kind == PULL),
            *(i.key for i in listed_items(settings, pulls) if i.key.lower() not in gone),
            *(k for k in extra_keys if k.lower() in gone),
        )
    }
    return tuple(repo for repo in settings.repos if repo.slug.lower() in present)


def still_waiting(pull: poll.Pull | None, maintainer: str) -> bool:
    if (
        pull is None
        or pull.draft
        or pull.checks in (*poll.FAILED, *pull_list.RUNNING, poll.CANCELLED)
    ):
        return False
    wanted = maintainer.lower()
    if pull.requested_cut or any(name.lower() == wanted for name in pull.requested):
        return True
    return not poll.decided_on_head(
        pull, next((r for r in pull.reviews if r.author.lower() == wanted), None)
    )


def drop_lagging(part: Part, snapshots: Mapping[str, poll.Snapshot], maintainer: str) -> Part:
    by_repo = {
        s.lower(): {p.number: p for p in snap.pulls}
        for s, snap in snapshots.items()
        if not snap.truncated
    }
    if not by_repo:
        return part
    return replace(
        part,
        items=tuple(
            item
            for item in part.items
            if (pulls := by_repo.get(item.key.partition("#")[0].lower())) is None
            or (
                (num := item.key.partition("#")[2]).isdigit()
                and still_waiting(pulls.get(int(num)), maintainer)
            )
        ),
    )


def prune_gone(
    gone: Mapping[str, int], settings: Settings, pulls: Mapping[str, pull_list.Entry]
) -> dict[str, int]:
    repos = {repo.slug.lower(): repo.slug for repo in settings.repos}
    return {
        k.lower(): at
        for k, at in gone.items()
        if (slug := repos.get(k.partition("#")[0].lower())) is not None
        and ((e := pulls.get(slug)) is None or e.read_at is None or e.read_at <= at)
    }


def prune_listed_read_at(
    listed_read_at: Mapping[str, int], settings: Settings, pulls: Mapping[str, pull_list.Entry]
) -> dict[str, int]:
    repos = {repo.slug.lower(): repo.slug for repo in settings.repos}
    return {
        k.lower(): at
        for k, at in listed_read_at.items()
        if (slug := repos.get(k.lower())) is not None
        and ((e := pulls.get(slug)) is None or e.read_at is None or e.read_at <= at)
    }


def keep_newer_listed(listed: Part, before: Part, newer_repos: Iterable[str]) -> Part:
    keep = {slug.lower() for slug in newer_repos}
    if not keep:
        return listed
    return replace(
        listed,
        items=(
            *(i for i in listed.items if i.key.partition("#")[0].lower() not in keep),
            *(i for i in before.items if i.key.partition("#")[0].lower() in keep),
        ),
    )


def without_gone(part: Part, gone: Mapping[str, int], *, check_since: bool = False) -> Part:
    if not gone:
        return part
    return replace(
        part,
        items=tuple(
            item
            for item in part.items
            if (at := gone.get(item.key.lower())) is None
            or (
                check_since
                and item.since is not None
                and (ts := work.timestamp(item.since)) is not None
                and ts > at
            )
        ),
    )


def learned_bots(
    before: Mapping[str, str],
    answers: Sequence[github.Requests],
    items: Sequence[Item],
    *,
    whole: bool,
) -> dict[str, str]:
    found = dict(before)
    for answer in answers:
        for request in answer.found:
            if request.bot:
                found[ref(request.repo, request.number).lower()] = request.bot
    if whole:
        waiting_now = {item.key.lower() for item in items if item.kind == PULL}
        found = {key: bot for key, bot in found.items() if key in waiting_now}
    return dict(sorted(found.items()))


def open_requests_dir(directory: Path) -> int:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError(f"refusing to use request folder: {directory}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def ensure_requests_dir(state: Path) -> Path:
    state.mkdir(mode=REQUESTS_MODE, parents=True, exist_ok=True)
    directory = state / REQUESTS_DIR
    with contextlib.suppress(FileExistsError):
        directory.mkdir(mode=REQUESTS_MODE)
    fd = open_requests_dir(directory)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != REQUESTS_MODE:
            os.fchmod(fd, REQUESTS_MODE)
    finally:
        os.close(fd)
    return directory


def write_request(directory: Path, now: float) -> Path:
    fd = open_requests_dir(directory)
    try:
        for name in os.listdir(fd):
            with contextlib.suppress(OSError):
                info = os.lstat(name, dir_fd=fd)
                if stat.S_ISREG(info.st_mode) and now - info.st_mtime > STALE_REQUEST_SECONDS:
                    os.unlink(name, dir_fd=fd)
        name = f"{uuid4().hex}.req"
        os.close(
            os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        )
    finally:
        os.close(fd)
    return directory / name


def drain_requests(directory: Path) -> None:
    try:
        fd = open_requests_dir(directory)
    except FileNotFoundError:
        return
    try:
        for name in os.listdir(fd):
            with contextlib.suppress(OSError):
                if not stat.S_ISDIR(os.lstat(name, dir_fd=fd).st_mode):
                    os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)


def merged(items: Iterable[Item]) -> list[Item]:
    found: dict[str, Item] = {}
    for item in items:
        key = item.key.lower()
        first = found.setdefault(key, item)
        if first.owner is None:
            found[key] = replace(first, owner=item.owner)
    return list(found.values())


def ordered(items: Iterable[Item]) -> list[Item]:
    return sorted(items, key=lambda item: (item.since is None, item.since or "", item.key))


def outdated(part: Part, what: str, now: int) -> tuple[str, ...]:
    if part.read_at is None:
        return () if part.problems else (f"{what} have not been read yet.",)
    age = now - part.read_at
    if age <= STALE_AFTER:
        return ()
    hours = age // HOUR
    passed = counted(hours, "hour") if hours else counted(age // 60, "minute")
    return (f"{what} were last read {passed} ago.",)


def canonical_key(kind: str, key: str) -> str:
    return key.lower() if kind == PULL else key


def key_matches(kind: str, item_key: str, given: str) -> bool:
    return item_key.lower() == given.lower() if kind == PULL else item_key == given


def all_items(stored: Stored) -> list[Item]:
    pulls = merged((*stored.search.items, *stored.listed.items))
    listed = {item.key.lower() for item in pulls}
    tasks = {
        item.key: item
        for item in stored.tasks.items
        if pull_list.linked_pull(item.url) not in listed
    }
    return ordered([*pulls, *tasks.values()])


def find_item(stored: Stored, given: str) -> Item | None:
    return next(
        (item for item in all_items(stored) if key_matches(item.kind, item.key, given)), None
    )


def pulls_complete(stored: Stored) -> bool:
    return (
        stored.search.read_at is not None
        and not stored.search.problems
        and not stored.listed.problems
    )


def tasks_complete(stored: Stored) -> bool:
    return stored.tasks.read_at is not None and not stored.tasks.problems


def same_reason(snoozed: str | None, reason: str | None) -> bool:
    if snoozed == reason:
        return True
    # Earlier builds stored the reason cut to this length.
    return (
        snoozed is not None
        and reason is not None
        and len(snoozed) == EARLIER_REASON
        and pull_list.plain(reason, EARLIER_REASON) == snoozed
    )


def end_reason(snooze: Snooze, stored: Stored, by_key: Mapping[str, Item], now: int) -> str | None:
    until = work.timestamp(snooze.until)
    if until is None or now >= until:
        return "expired"
    complete = pulls_complete(stored) if snooze.kind == PULL else tasks_complete(stored)
    if not complete:
        return None
    item = by_key.get(canonical_key(snooze.kind, snooze.key))
    if item is None:
        return "left"
    if item.since != snooze.since or not same_reason(snooze.reason, item.reason):
        return "changed"
    return None


def prune_snoozes(
    stored: Stored, snoozes: Sequence[Snooze], now: int
) -> tuple[tuple[Snooze, ...], list[tuple[Snooze, str]]]:
    by_key = {canonical_key(item.kind, item.key): item for item in all_items(stored)}
    kept: list[Snooze] = []
    ended: list[tuple[Snooze, str]] = []
    for snooze in snoozes:
        why = end_reason(snooze, stored, by_key, now)
        if why is None:
            kept.append(snooze)
        else:
            ended.append((snooze, why))
    return tuple(kept), ended


def with_snooze(snoozes: Sequence[Snooze], entry: Snooze) -> tuple[Snooze, ...]:
    target = canonical_key(entry.kind, entry.key)
    kept = [s for s in snoozes if canonical_key(s.kind, s.key) != target]
    return tuple(sorted([*kept, entry], key=lambda s: (s.until, s.key)))


def without_snooze(
    snoozes: Sequence[Snooze], given: str
) -> tuple[tuple[Snooze, ...], Snooze | None]:
    removed: Snooze | None = None
    kept: list[Snooze] = []
    for snooze in snoozes:
        if removed is None and key_matches(snooze.kind, snooze.key, given):
            removed = snooze
        else:
            kept.append(snooze)
    return tuple(kept), removed


def item_data(item: Item) -> dict[str, object]:
    data = asdict(item)
    for name in ("asked_by", "detail"):
        if data[name] is None:
            del data[name]
    return data


def item_dict(
    item: Item, task_needs: Mapping[str, str], bots: Mapping[str, str] = {}
) -> dict[str, object]:
    data = {**item_data(item), "needs": None if item.kind == PULL else task_needs.get(item.key)}
    if item.kind == PULL and (bot := bots.get(item.key.lower())) is not None:
        data["bot"] = bot
    return data


def snoozed_entry(
    item: Item,
    snooze: Snooze,
    task_needs: Mapping[str, str] = {},
    bots: Mapping[str, str] = {},
) -> dict[str, object]:
    return {
        **item_dict(item, task_needs, bots),
        "until": snooze.until,
        "snoozed_at": snooze.snoozed_at,
    }


def with_pushes(
    rows: Sequence[Mapping[str, object]], records: waiting_pushes.Records
) -> list[dict[str, object]]:
    def pushes(row: Mapping[str, object]) -> list[dict[str, object]]:
        record = records.get(str(row["key"])) if row["kind"] == TASK else None
        return waiting_pushes.entries(record)

    return [{**row, **({"pushes": found} if (found := pushes(row)) else {})} for row in rows]


def listing(  # noqa: PLR0913
    complete: bool,
    problems: Sequence[str],
    items: Sequence[Item],
    snoozed: Sequence[Mapping[str, object]] = (),
    task_needs: Mapping[str, str] = {},
    *,
    bots: Mapping[str, str] = {},
    pushes: Mapping[str, waiting_pushes.Record] = {},
) -> dict[str, object]:
    return {
        "complete": complete,
        "problems": list(problems),
        "items": with_pushes([item_dict(item, task_needs, bots) for item in items], pushes),
        "snoozed": with_pushes(snoozed, pushes),
    }


def incomplete(problem: str) -> dict[str, object]:
    return listing(False, [problem], [])


def document(stored: Stored, now: int, snoozes: Sequence[Snooze] | None = ()) -> dict[str, object]:
    items = all_items(stored)
    old_search = outdated(stored.search, "Review requests", now)
    old_listed = (
        () if stored.listed.read_at is None else outdated(stored.listed, "Pull requests", now)
    )
    problems = [
        *stored.search.problems,
        *(old_search or old_listed),
        *stored.listed.problems,
        *stored.tasks.problems,
        *outdated(stored.tasks, "Tasks", now),
    ]
    if snoozes is None:
        problems.append(SNOOZES_UNREAD)
        return listing(
            False,
            problems,
            items,
            (),
            stored.tasks.needs,
            bots=stored.bots,
            pushes=stored.pushes,
        )
    by_key = {canonical_key(item.kind, item.key): item for item in items}
    active = {
        canonical_key(s.kind, s.key): s
        for s in snoozes
        if end_reason(s, stored, by_key, now) is None
    }
    shown = [item for item in items if canonical_key(item.kind, item.key) not in active]
    snoozed_pairs = sorted(
        (
            (active[key], item)
            for item in items
            if (key := canonical_key(item.kind, item.key)) in active
        ),
        key=lambda pair: (pair[0].until, pair[1].key),
    )
    snoozed_rows = [
        snoozed_entry(item, snooze, stored.tasks.needs, stored.bots)
        for snooze, item in snoozed_pairs
    ]
    return listing(
        not problems,
        problems,
        shown,
        snoozed_rows,
        stored.tasks.needs,
        bots=stored.bots,
        pushes=stored.pushes,
    )


def part_from(data: object) -> Part:
    if not isinstance(data, dict):
        raise TypeError("invalid part")
    items = tuple(Item(**item) for item in data["items"])
    read_at, problems = data["read_at"], data["problems"]
    texts = [
        value
        for item in items
        for value in (item.url, item.owner, item.since, item.reason, item.asked_by, item.detail)
        if value is not None
    ]
    if (
        not (read_at is None or type(read_at) is int)
        or not isinstance(problems, list)
        or not all(isinstance(text, str) for text in (*texts, *problems))
        or not all(isinstance(item.key, str) and isinstance(item.title, str) for item in items)
        or not all(item.kind in (PULL, TASK, WAIT) for item in items)
        or not all(
            item.since is None
            or (item.since == item.since.upper() and work.updated_time(item.since))
            for item in items
        )
    ):
        raise ValueError("invalid part")
    return Part(items, read_at, tuple(problems))


def finite_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError
    return float(value)


def load(path: Path) -> Stored | None:
    try:
        raw = read_file(path, LIMIT)
        if raw is None:
            return None
        data = json.loads(raw)
        if data["version"] != VERSION or not isinstance(data["maintainer"], str):
            raise ValueError
        search, listed, tasks = (part_from(data[name]) for name in ("search", "listed", "tasks"))
        collected_at = finite_float(data.get("collected_at"))
        search_started_at = finite_float(data.get("search_started_at"))
        tasks_started_at = finite_float(data.get("tasks_started_at"))
        raw_gone = data.get("gone")
        if raw_gone is not None and (
            not isinstance(raw_gone, dict)
            or not all(isinstance(k, str) and type(v) is int for k, v in raw_gone.items())
        ):
            raise ValueError
        gone = {k.lower(): v for k, v in (raw_gone or {}).items()}
        raw_bots = data.get("bots")
        if raw_bots is not None and (
            not isinstance(raw_bots, dict)
            or not all(isinstance(k, str) and isinstance(v, str) and v for k, v in raw_bots.items())
        ):
            raise ValueError
        bots = {k.lower(): v for k, v in (raw_bots or {}).items()}
        raw_listed_read_at = data.get("listed_read_at")
        if raw_listed_read_at is not None and (
            not isinstance(raw_listed_read_at, dict)
            or not all(isinstance(k, str) and type(v) is int for k, v in raw_listed_read_at.items())
        ):
            raise ValueError
        listed_read_at = {k.lower(): v for k, v in (raw_listed_read_at or {}).items()}
        raw_needs = data.get("task_needs")
        if raw_needs is not None and (
            not isinstance(raw_needs, dict)
            or not all(
                isinstance(k, str) and isinstance(v, str) and v in NEEDS
                for k, v in raw_needs.items()
            )
        ):
            raise ValueError
        if raw_needs:
            tasks = replace(tasks, needs=dict(raw_needs))
        return Stored(
            data["maintainer"],
            search,
            listed,
            tasks,
            collected_at,
            gone,
            search_started_at,
            tasks_started_at,
            bots,
            listed_read_at,
            waiting_pushes.decode(data.get("pushes")),
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError(f"{path}: unreadable list of what waits") from None


def part_dict(part: Part) -> dict[str, object]:
    return {
        "items": [item_data(item) for item in part.items],
        "read_at": part.read_at,
        "problems": list(part.problems),
    }


def save(path: Path, stored: Stored) -> None:
    data: dict[str, object] = {
        "version": VERSION,
        "maintainer": stored.maintainer,
        "search": part_dict(stored.search),
        "listed": part_dict(stored.listed),
        "tasks": part_dict(stored.tasks),
        **({"task_needs": dict(sorted(stored.tasks.needs.items()))} if stored.tasks.needs else {}),
        **({} if stored.collected_at is None else {"collected_at": stored.collected_at}),
        **({"gone": dict(sorted(stored.gone.items()))} if stored.gone else {}),
        **(
            {}
            if stored.search_started_at is None
            else {"search_started_at": stored.search_started_at}
        ),
        **(
            {} if stored.tasks_started_at is None else {"tasks_started_at": stored.tasks_started_at}
        ),
        **({"bots": dict(sorted(stored.bots.items()))} if stored.bots else {}),
        **(
            {"listed_read_at": dict(sorted(stored.listed_read_at.items()))}
            if stored.listed_read_at
            else {}
        ),
    }
    room = LIMIT - len(json.dumps(data) + "\n" + ', "pushes": ')
    if pushes := waiting_pushes.encode(stored.pushes, room):
        data["pushes"] = pushes
    replace_file(path, json.dumps(data) + "\n", durable=True)


def utc_stamp(value: object) -> bool:
    return (
        isinstance(value, str)
        and value == value.upper()
        and value.endswith("Z")
        and work.updated_time(value) is not None
    )


def snooze_from(data: object) -> Snooze:
    keys = {"kind", "key", "until", "snoozed_at", "since", "reason"}
    if not isinstance(data, dict) or data.keys() != keys:
        raise ValueError("invalid snooze")
    kind, key = data["kind"], data["key"]
    until, snoozed_at = data["until"], data["snoozed_at"]
    since, reason = data["since"], data["reason"]
    if (
        kind not in (PULL, TASK, WAIT)
        or not isinstance(key, str)
        or not key
        or not utc_stamp(until)
        or not utc_stamp(snoozed_at)
        or not (
            since is None
            or (isinstance(since, str) and since == since.upper() and work.updated_time(since))
        )
        or not (reason is None or isinstance(reason, str))
    ):
        raise ValueError("invalid snooze")
    return Snooze(kind, key, until, snoozed_at, since, reason)


class SnoozeError(ValueError):
    pass


class SnoozeDamaged(SnoozeError):
    pass


def load_snoozes(path: Path) -> tuple[Snooze, ...]:
    try:
        raw = read_file(path, SNOOZE_LIMIT)
    except (OSError, ValueError) as exc:
        raise SnoozeError(f"{path}: {exc}") from None
    if raw is None:
        return ()
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise SnoozeDamaged(f"{path}: unreadable snoozed list") from None
    if (
        isinstance(data, dict)
        and "version" in data
        and (type(data["version"]) is not int or data["version"] != SNOOZE_VERSION)
    ):
        raise SnoozeError(f"{path}: unsupported snoozed list version")
    try:
        if (
            not isinstance(data, dict)
            or data.keys() != {"version", "snoozes"}
            or not isinstance(data["snoozes"], list)
        ):
            raise ValueError
        entries = tuple(snooze_from(entry) for entry in data["snoozes"])
        seen = {canonical_key(entry.kind, entry.key) for entry in entries}
        if len(seen) != len(entries):
            raise ValueError
        return entries
    except (ValueError, KeyError, TypeError, RecursionError):
        raise SnoozeDamaged(f"{path}: unreadable snoozed list") from None


def save_snoozes(path: Path, snoozes: Sequence[Snooze]) -> None:
    if not snoozes:
        path.unlink(missing_ok=True)
        return
    payload = {"version": SNOOZE_VERSION, "snoozes": [asdict(entry) for entry in snoozes]}
    contents = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    if len(contents.encode()) > SNOOZE_LIMIT:
        raise SnoozeError(f"{path}: no room for another snoozed item; bring one back first")
    replace_file(path, contents, durable=True)


def visible(stored: Stored, answers: waiting_answers.Answers) -> Stored:
    hidden = waiting_answers.hidden(answers, stored.tasks_started_at)
    if not hidden:
        return stored
    tasks = replace(stored.tasks, items=tuple(i for i in stored.tasks.items if i.key not in hidden))
    return replace(stored, tasks=tasks)


def current(poll_config: Path, state: Path, now: int) -> dict[str, object] | None:
    try:
        settings = load_settings(poll_config)
    except (OSError, ValueError, RecursionError):
        return incomplete(BAD_POLL_CONFIG)
    if settings is None:
        return None
    try:
        # Poll saves the new list before pruning answers that hide the previous one.
        answers = waiting_answers.load(state)
        stored = load(state / NAME)
    except (OSError, ValueError):
        return incomplete(UNREADABLE)
    if stored is None or stored.maintainer != settings.maintainer:
        return incomplete(NOT_COLLECTED)
    try:
        snoozes: tuple[Snooze, ...] | None = load_snoozes(state / SNOOZES)
    except (OSError, ValueError):
        snoozes = None
    return document(visible(stored, answers), now, snoozes)
