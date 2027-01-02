import json
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from slimemold.reviews.poll import PASSED, Repo, Snapshot, commit_id, slug
from slimemold.reviews.poll_delivery import MORE, TRIES
from slimemold.reviews.poll_memory import Notice, pending_notice
from slimemold.reviews.releases import Known
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.journal import message_id

CONFIG = "releases.toml"
NAME = "poll-releases.json"
LOCK = "releases.lock"
KIND = "release-due"
VERSION = 1
DAY = 86400
READ_SECONDS = 15.0
PREVIEW_SECONDS = 30.0
DEADLINE_RESERVE = 15.0
LEDGER_BYTES = 1024 * 1024
KEYS = {"commits", "days", "min_days_between", "remind_days", "repos"}
EXPECTED = (
    "expected only commits, days, min_days_between and remind_days, each a whole number of at "
    "least 1, and repos, a list of different repositories as owner/name"
)


@dataclass(frozen=True)
class Settings:
    commits: int
    days: int
    min_days_between: int
    remind_days: int
    repos: tuple[str, ...]


def load_settings(path: Path) -> Settings | None:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    try:
        return settings(data)
    except (ValueError, TypeError, AttributeError):
        raise ValueError(f"{path}: {EXPECTED}") from None


def settings(data: Mapping[str, object]) -> Settings:
    def whole(key: str) -> int:
        number = data[key]
        if type(number) is not int or number < 1:
            raise ValueError(EXPECTED)
        return number

    repos = data.get("repos")
    if (
        data.keys() != KEYS
        or not isinstance(repos, list)
        or not repos
        or len({slug(name).lower() for name in repos}) != len(repos)
    ):
        raise ValueError(EXPECTED)
    return Settings(
        commits=whole("commits"),
        days=whole("days"),
        min_days_between=whole("min_days_between"),
        remind_days=whole("remind_days"),
        repos=tuple(repos),
    )


@dataclass(frozen=True)
class Count:
    """How many commits of the default branch at `head` the release's `commit` does not have."""

    commit: str
    head: str
    commits: int


@dataclass(frozen=True)
class Seen:
    """What a round found out about one repository; a repository it could not read has none."""

    release: Known | None
    to: str = ""
    count: Count | None = None
    checks_passed: bool = False


@dataclass(frozen=True)
class State:
    tag: str
    count: Count | None = None
    to: str | None = None
    told_at: int | None = None
    round: int = 0


@dataclass(frozen=True)
class Ledger:
    repos: Mapping[str, State] = field(default_factory=dict)
    pending: tuple[Notice, ...] = ()


def checks_passed(snapshot: Snapshot) -> bool:
    return snapshot.main_checks is None or snapshot.main_checks in PASSED


def quiet(rule: Settings, state: State | None, release: Known, now: int) -> bool:
    """Whether nothing is said now whatever the count: too soon after the release or a notice."""
    told_at = state.told_at if state is not None and state.tag == release.tag else None
    return now - release.published_at < rule.min_days_between * DAY or (
        told_at is not None and now - told_at < rule.remind_days * DAY
    )


def remembered(state: State | None, release: Known, head: str) -> Count | None:
    count = state.count if state is not None else None
    return count if count and (count.commit, count.head) == (release.commit, head) else None


def due(rule: Settings, release: Known, commits: int, now: int) -> bool:
    old = now - release.published_at >= rule.days * DAY
    return commits >= rule.commits or (commits >= 1 and old)


def recipient(repo: Repo, state: State | None, chosen: str) -> str:
    """The agent already told of this due release, as long as it still answers for `repo`."""
    told = state.to if state is not None else None
    return repo.lead or (told if told in repo.owners else None) or chosen


def notice_mark(tag: str, turn: int) -> str:
    return f"{tag}:{turn}"


def parse_mark(mark: str) -> tuple[str, int]:
    # Git allows no colon in a tag.
    tag, _, turn = mark.rpartition(":")
    if not tag or not turn.isascii() or not turn.isdecimal() or int(turn) < 1:
        raise ValueError("invalid release notice mark")
    return tag, int(turn)


def updated(before: State | None, seen: Seen, release: Known) -> State:
    state = before if before is not None and before.tag == release.tag else State(release.tag)
    return replace(state, count=seen.count or state.count)


def advance(
    ledger: Ledger, rule: Settings, seen: Mapping[str, Seen], now: int
) -> tuple[Ledger, tuple[Notice, ...]]:
    repos: dict[str, State] = {}
    ready: list[Notice] = []
    unsent = {n.repo: n for n in ledger.pending if n.message is None}
    receipts = tuple(n for n in ledger.pending if n.message is not None)
    stored = {(n.repo, parse_mark(n.mark)[0]) for n in receipts}
    for name in rule.repos:
        before, found = ledger.repos.get(name), seen.get(name)
        if found is None:
            if before is not None:
                repos[name] = before
            continue
        if found.release is None:
            continue
        state = updated(before, found, found.release)
        repos[name] = state
        if (
            not found.checks_passed
            or found.count is None
            or quiet(rule, state, found.release, now)
            or not due(rule, found.release, found.count.commits, now)
            or (name, state.tag) in stored
        ):
            continue
        fresh = Notice(found.to, KIND, name, None, notice_mark(state.tag, state.round + 1))
        old = unsent.get(name)
        same = old is not None and (old.to, old.mark) == (fresh.to, fresh.mark)
        ready.append(old if old is not None and same else fresh)
        repos[name] = replace(state, to=found.to)
    unread = tuple(n for name, n in unsent.items() if name in repos and name not in seen)
    return Ledger(repos, (*receipts, *unread, *ready)), tuple(ready)


def settled(
    ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice], now: int
) -> Ledger:
    repos = dict(ledger.repos)
    for notice in finished:
        tag, turn = parse_mark(notice.mark)
        state = repos.get(notice.repo)
        if state is not None and state.tag == tag:
            repos[notice.repo] = replace(state, told_at=now, round=max(state.round, turn))
    return Ledger(repos, pending)


def amount(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def sentence(notice: Notice, seen: Seen, now: int) -> str:
    release, count = seen.release, seen.count
    if release is None or count is None:
        raise ValueError(f"nothing is known about {notice.repo}")
    days = max(0, now - release.published_at) // DAY
    still = "still " if parse_mark(notice.mark)[1] > 1 else ""
    return (
        f"a release of {notice.repo} is {still}due: "
        f"{amount(count.commits, 'commit')} since the last one, {release.tag}, "
        f"{amount(days, 'day')} ago."
    )


def body(notices: Sequence[Notice], seen: Mapping[str, Seen], now: int, waiting: int) -> str:
    found = [sentence(notice, seen[notice.repo], now) for notice in notices]
    if len(found) == 1:
        return f"From the clock: {found[0]}"
    rows = [f"- {text[0].upper()}{text[1:]}" for text in found]
    rest = [MORE.format(count=waiting)] if waiting else []
    return "\n".join(["From the clock:", *rows, *rest])


def _count(data: object) -> Count | None:
    if data is None:
        return None
    if not isinstance(data, dict) or data.keys() != {"commit", "head", "commits"}:
        raise ValueError("invalid commit count")
    commits = data["commits"]
    if not commit_id(data["commit"]) or not commit_id(data["head"]) or type(commits) is not int:
        raise ValueError("invalid commit count")
    return Count(data["commit"], data["head"], commits)


def _state(data: object) -> State:
    if not isinstance(data, dict) or data.keys() != {"tag", "count", "to", "told_at", "round"}:
        raise ValueError("invalid release state")
    tag, to, told_at, turn = data["tag"], data["to"], data["told_at"], data["round"]
    if (
        not isinstance(tag, str)
        or not tag
        or not (to is None or (isinstance(to, str) and valid_name(to)))
        or not (told_at is None or type(told_at) is int)
        or type(turn) is not int
    ):
        raise ValueError("invalid release state")
    return State(tag, _count(data["count"]), to, told_at, turn)


def _notice(data: object) -> Notice:
    notice = pending_notice(data)
    if notice.message is not None:
        message_id(notice.message)
    if (
        notice.kind != KIND
        or notice.number is not None
        or notice.key is not None
        or not notice.to
        or not valid_name(notice.to)
        or not 0 <= notice.tries < TRIES
    ):
        raise ValueError("invalid release notice")
    slug(notice.repo)
    parse_mark(notice.mark)
    return notice


def decode(data: object) -> Ledger:
    if not isinstance(data, dict) or data.keys() != {"version", "repos", "pending"}:
        raise ValueError("invalid release ledger")
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise ValueError("invalid release ledger version")
    repos = {slug(name): _state(row) for name, row in data["repos"].items()}
    return Ledger(repos, tuple(_notice(row) for row in data["pending"]))


def load(path: Path) -> Ledger:
    raw = read_file(path, LEDGER_BYTES)
    if raw is None:
        return Ledger()
    try:
        return decode(json.loads(raw))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError(f"{path}: unreadable record of due releases; nothing is sent") from None


def save(path: Path, ledger: Ledger) -> None:
    if not ledger.repos and not ledger.pending:
        path.unlink(missing_ok=True)
        return
    data = {
        "version": VERSION,
        "repos": {name: asdict(state) for name, state in ledger.repos.items()},
        "pending": [asdict(notice) for notice in ledger.pending],
    }
    replace_file(path, json.dumps(data, sort_keys=True) + "\n")
