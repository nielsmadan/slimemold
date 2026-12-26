import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from slimemold.diagnostics.alerts import counted
from slimemold.diagnostics.health import INTERVAL
from slimemold.reviews import github, poll, pull_list, work
from slimemold.reviews.poll import Settings, load_settings
from slimemold.runtime.files import read_file, replace_file

FAILING_CHECKS = "checks fail; nobody is assigned"

CONFIG = "waiting.toml"
NAME = "waiting.json"
SNOOZES = "waiting-snoozes.json"
LOCK = "waiting.lock"
VERSION = 1
SNOOZE_VERSION = 1
LIMIT = 4 * 1024 * 1024
SNOOZE_LIMIT = 1024 * 1024
STALE_AFTER = 4 * INTERVAL
HOUR = 3600
SNOOZE_MAX_DAYS = 7
SNOOZE_MAX_SECONDS = SNOOZE_MAX_DAYS * 24 * HOUR
LOCK_WAIT = 5.0
PULL, TASK, WAIT = "pull", "task", "wait"
PULL_LINK = re.compile(
    r"https://github\.com/([^/\s]+/[^/\s]+)/pull/([0-9]+)(?:[/?#]\S*)?", re.IGNORECASE
)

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


@dataclass(frozen=True)
class Part:
    items: tuple[Item, ...] = ()
    read_at: int | None = None
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class Stored:
    maintainer: str
    search: Part = Part()
    listed: Part = Part()
    tasks: Part = Part()


@dataclass(frozen=True)
class Snooze:
    kind: str
    key: str
    until: str
    snoozed_at: str
    since: str | None = None
    reason: str | None = None


def names(path: Path) -> tuple[str, ...]:
    raw = read_file(path, 48 * 1024)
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


def linked_pull(link: str | None) -> str | None:
    found = PULL_LINK.fullmatch(link) if link else None
    return None if found is None else ref(found[1], int(found[2])).lower()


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
) -> tuple[Item, ...]:
    since = {item.key: item.since for item in before}
    waited = {item.key for item in before if item.kind == WAIT}

    def kind(row: work.Parsed) -> str | None:
        if wanted is not None:
            return kind_of(row, wanted)
        # Without the names, an earlier wait stays while its task is still blocked.
        kept = row.task.phase == work.BLOCKED and row.task.key in waited
        return TASK if row.task.for_maintainer else (WAIT if kept else None)

    return tuple(
        Item(
            found_kind,
            row.task.key,
            row.task.title,
            web_link(row.task.link),
            row.owner,
            since.get(row.task.key) or moment(now),
            row.task.hold_reason,
        )
        for row in found.identified.values()
        if (found_kind := kind(row)) is not None
    )


def read_tasks(config_dir: Path, env: Mapping[str, str], before: Part, now: int) -> Part:
    found, _ = work.read_tasks(config_dir / work.CONFIG, env, now)
    if found.status == work.UNCONFIGURED:
        return Part(read_at=now)
    if found.value is None:
        return replace(before, problems=(TASKS_UNREAD,))
    try:
        wanted: tuple[str, ...] | None = names(config_dir / CONFIG)
    except (OSError, ValueError, RecursionError):
        wanted = None
    problems = (NAMES_UNREAD,) if wanted is None else ()
    return Part(task_items(found.value, wanted, before.items, now), now, problems)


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


def read_listed(
    settings: Settings, path: Path, now: int
) -> tuple[Part, Mapping[str, pull_list.Entry]]:
    try:
        stored = pull_list.load(path, settings.dev)
    except (OSError, ValueError):
        stored = None
    if stored is None:
        return Part(problems=(PULLS_UNREAD,)), {}
    entries = [stored.get(repo.slug) for repo in settings.repos]
    whole = all(read_in_full(entry, now) for entry in entries)
    problems = () if whole else (PULLS_PARTIAL,)
    oldest = min((e.read_at for e in entries if e and e.read_at is not None), default=None)
    return Part(listed_items(settings, stored), oldest if whole else None, problems), stored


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
    tasks = {item.key: item for item in stored.tasks.items if linked_pull(item.url) not in listed}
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
    if item.since != snooze.since or item.reason != snooze.reason:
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


def snoozed_entry(item: Item, snooze: Snooze) -> dict[str, object]:
    return {**asdict(item), "until": snooze.until, "snoozed_at": snooze.snoozed_at}


def listing(
    complete: bool,
    problems: Sequence[str],
    items: Sequence[Item],
    snoozed: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    return {
        "complete": complete,
        "problems": list(problems),
        "items": [asdict(item) for item in items],
        "snoozed": [dict(entry) for entry in snoozed],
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
        return listing(False, problems, items, ())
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
    snoozed_rows = [snoozed_entry(item, snooze) for snooze, item in snoozed_pairs]
    return listing(not problems, problems, shown, snoozed_rows)


def part_from(data: object) -> Part:
    if not isinstance(data, dict):
        raise TypeError("invalid part")
    items = tuple(Item(**item) for item in data["items"])
    read_at, problems = data["read_at"], data["problems"]
    texts = [
        value
        for item in items
        for value in (item.url, item.owner, item.since, item.reason)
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


def load(path: Path) -> Stored | None:
    try:
        raw = read_file(path, LIMIT)
        if raw is None:
            return None
        data = json.loads(raw)
        if data["version"] != VERSION or not isinstance(data["maintainer"], str):
            raise ValueError
        search, listed, tasks = (part_from(data[name]) for name in ("search", "listed", "tasks"))
        return Stored(data["maintainer"], search, listed, tasks)
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError(f"{path}: unreadable list of what waits") from None


def save(path: Path, stored: Stored) -> None:
    replace_file(path, json.dumps({"version": VERSION, **asdict(stored)}) + "\n", durable=True)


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
    replace_file(path, json.dumps(payload) + "\n", durable=True)


def current(poll_config: Path, state: Path, now: int) -> dict[str, object] | None:
    try:
        settings = load_settings(poll_config)
    except (OSError, ValueError, RecursionError):
        return incomplete(BAD_POLL_CONFIG)
    if settings is None:
        return None
    try:
        stored = load(state / NAME)
    except (OSError, ValueError):
        return incomplete(UNREADABLE)
    if stored is None or stored.maintainer != settings.maintainer:
        return incomplete(NOT_COLLECTED)
    try:
        snoozes: tuple[Snooze, ...] | None = load_snoozes(state / SNOOZES)
    except (OSError, ValueError):
        snoozes = None
    return document(stored, now, snoozes)
