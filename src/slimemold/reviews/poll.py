import re
import tomllib
from binascii import crc32
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path

from slimemold.runtime.layout import valid_name

FAILED = ("FAILURE", "ERROR")
WITHHELD = "WITHHELD"
UNREAD = "UNREAD"
UNKNOWN = (WITHHELD, UNREAD)
CANCELLED = "CANCELLED"
PASSED = ("SUCCESS", "NEUTRAL", "SKIPPED")
UNFINISHED = ("PENDING", "EXPECTED", "IN_PROGRESS", "QUEUED", "WAITING")
APPROVED, CHANGES = "APPROVED", "CHANGES_REQUESTED"
DECIDED = (APPROVED, CHANGES)
STEWARD, MAINTAINER, AUTHOR = "steward", "maintainer", "author"
AFTER, ALONE = "after", "alone"
UNCLAIMED_RUNS = 3
READ_WORKERS = 4
TOP = {
    "dev",
    "review",
    "maintainer",
    "alerts_room",
    "maintainer_notices",
    "commit_emails",
    "reviewers",
    "repo",
}
BOT_EMAIL = re.compile(r"^(?:\d+\+)?[^@\s]+\[bot\]@users\.noreply\.github\.com$", re.IGNORECASE)
BOT_EMAILS = frozenset({"bot@renovateapp.com"})
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")
ACTOR_TEXT_LIMIT = 80
REPO = {
    "lead",
    "owners",
    "review",
    "requested",
    "merged",
    "ignored_status",
    "ignored_workflows",
}


@dataclass(frozen=True)
class CommitStatus:
    context: str
    description: str


@dataclass(frozen=True)
class Checks:
    statuses: tuple[tuple[CommitStatus, str], ...]
    runs: Mapping[str, int]
    suite_running: bool = False
    tag_failed: bool = False


def judged_without(ignored: CommitStatus | None, failed: str, checks: Checks) -> str | None:
    """What a commit whose overall state is `failed` would show without the `ignored` status,
    without the runs of a tag, or when only cancelled checks are unsuccessful."""
    left_out = ignored is not None and any(
        status == ignored and state in FAILED for status, state in checks.statuses
    )
    rest = [
        *(state for status, state in checks.statuses if not left_out or status != ignored),
        *(state for state, count in checks.runs.items() if count),
    ]
    if any(state not in (*PASSED, *UNFINISHED, CANCELLED) for state in rest):
        return failed
    has_cancelled = CANCELLED in rest
    if not left_out and not checks.tag_failed and not has_cancelled:
        return failed
    if checks.suite_running or any(state in UNFINISHED for state in rest):
        return "PENDING"
    if has_cancelled:
        return CANCELLED
    return "SUCCESS" if rest else None


@dataclass(frozen=True)
class Repo:
    slug: str
    lead: str | None
    owners: tuple[str, ...]
    review: str
    merged: tuple[str, ...]
    requested: str = AFTER
    ignored_status: CommitStatus | None = None
    ignored_workflows: tuple[str, ...] = ()

    def owned_by(self, agent: str | None) -> bool:
        return agent is not None and (agent == self.lead or agent in self.owners)


@dataclass(frozen=True)
class Settings:
    dev: str
    review: str | None
    maintainer: str
    alerts_room: str
    reviewers: Mapping[str, tuple[str, ...]]
    repos: tuple[Repo, ...]
    commit_emails: tuple[str, ...] = ()
    maintainer_notices: bool = True


def watched(settings: Settings, slug: str) -> Repo:
    repo = next((repo for repo in settings.repos if repo.slug.lower() == slug.lower()), None)
    if repo is None:
        raise ValueError(f"{slug} is not a repository the poll watches")
    return repo


def login(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or not value.replace("-", "").isalnum():
        raise ValueError(f"{key}: expected a GitHub login")
    return value


def names(value: object, key: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not all(isinstance(name, str) and valid_name(name) for name in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"{key}: expected a list of distinct agent names")
    return tuple(value)


def slug(value: str) -> str:
    owner, _, name = value.partition("/")
    if not all(part and part.replace("-", "").replace("_", "").isalnum() for part in (owner, name)):
        raise ValueError(f"repo.{value!r}: expected owner/name")
    return value


def commit_status(value: object, key: str) -> CommitStatus:
    if (
        not isinstance(value, dict)
        or value.keys() != {"context", "description"}
        or not all(isinstance(text, str) and text for text in value.values())
    ):
        raise ValueError(f"{key}: expected a context and a description, both non-empty text")
    return CommitStatus(value["context"], value["description"])


def workflow_names(value: object, key: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not all(
            isinstance(name, str) and name.strip() and not re.search(r"[\x00-\x1f\x7f]", name)
            for name in value
        )
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"{key}: expected a list of distinct non-empty workflow names")
    return tuple(value)


def valid_email(value: object) -> bool:
    if not isinstance(value, str) or not value or re.search(r"[\s\x00-\x1f\x7f]", value):
        return False
    local, sep, domain = value.partition("@")
    return bool(sep and local and domain and "@" not in domain)


def email_addresses(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(valid_email(item) for item in value):
        raise ValueError(f"{key}: expected a non-empty list of distinct e-mail addresses")
    lowered = tuple(item.lower() for item in value)
    if len(set(lowered)) != len(lowered):
        raise ValueError(f"{key}: expected a non-empty list of distinct e-mail addresses")
    return lowered


def parse_repo(name: str, value: object) -> Repo:
    key = f"repo.{slug(name)!r}"
    if not isinstance(value, dict) or value.keys() - REPO:
        raise ValueError(
            f"{key}: expected lead or owners, review, requested, merged, "
            "ignored_status, ignored_workflows"
        )
    lead, review = value.get("lead"), value.get("review", STEWARD)
    requested = value.get("requested", AFTER)
    owners = names(value.get("owners", []), f"{key}.owners")
    if lead is not None and (not isinstance(lead, str) or not valid_name(lead)):
        raise ValueError(f"{key}.lead: expected an agent name")
    if (lead is None) == (not owners):
        raise ValueError(f"{key}: expected exactly one of lead and owners")
    if review not in (STEWARD, MAINTAINER, AUTHOR):
        raise ValueError(f"{key}.review: expected {STEWARD!r}, {MAINTAINER!r} or {AUTHOR!r}")
    if requested not in (AFTER, ALONE):
        raise ValueError(f"{key}.requested: expected {AFTER!r} or {ALONE!r}")
    if review != STEWARD and "requested" in value:
        raise ValueError(f"{key}.requested: only where a steward reviews; remove it")
    merged = names(value.get("merged", []), f"{key}.merged")
    ignored = value.get("ignored_status")
    if ignored is not None:
        ignored = commit_status(ignored, f"{key}.ignored_status")
    ignored_workflows = workflow_names(
        value.get("ignored_workflows", []), f"{key}.ignored_workflows"
    )
    return Repo(name, lead, owners, review, merged, requested, ignored, ignored_workflows)


def parse_settings(data: Mapping[str, object]) -> Settings:
    reviewers, repos, room = data.get("reviewers", {}), data.get("repo"), data.get("alerts_room")
    if data.keys() - TOP:
        raise ValueError(f"unknown keys: {', '.join(sorted(data.keys() - TOP))}")
    if not isinstance(room, str) or not valid_name(room):
        raise ValueError("alerts_room: expected the name of the room that reaches the maintainer")
    if not isinstance(reviewers, dict) or not all(valid_name(name) for name in reviewers):
        raise ValueError("reviewers: expected a table of agent names")
    if not isinstance(repos, dict) or not repos:
        raise ValueError("repo: expected at least one repository table")
    allowed = {name: names(value, f"reviewers.{name}") for name, value in reviewers.items()}
    if own := [name for name, value in allowed.items() if name in value or not value]:
        raise ValueError(f"reviewers.{own[0]}: expected other agents")
    listed = tuple(parse_repo(name, value) for name, value in repos.items())
    short = [repo.slug.partition("/")[2].lower() for repo in listed]
    if twice := sorted({name for name in short if short.count(name) > 1}):
        raise ValueError(f"repo: two repositories are named {twice[0]}; alert keys would collide")
    stewarded = {a: r.slug for r in listed if r.review == STEWARD for a in (r.lead, *r.owners) if a}
    authors = set(stewarded)
    if missing := sorted(authors - allowed.keys()):
        raise ValueError(
            f"reviewers.{missing[0]}: expected the stewards who may review it, since "
            f"{stewarded[missing[0]]} has review = {STEWARD!r} (the default); "
            f"or set review = {AUTHOR!r} there"
        )
    maintainer_notices = data.get("maintainer_notices", True)
    if type(maintainer_notices) is not bool:
        raise ValueError("maintainer_notices: expected true or false")
    commit_emails = (
        email_addresses(data["commit_emails"], "commit_emails") if "commit_emails" in data else ()
    )
    return Settings(
        login(data, "dev"),
        login(data, "review") if authors or "review" in data else None,
        login(data, "maintainer"),
        room,
        allowed,
        listed,
        commit_emails,
        maintainer_notices,
    )


def load_settings(path: Path) -> Settings | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        return parse_settings(tomllib.loads(text))
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


@dataclass(frozen=True)
class Review:
    author: str
    state: str
    commit: str | None


def branch_name(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._/-]+", value):
        return None
    if value.startswith("-") or any(part in ("", ".", "..") for part in value.split("/")):
        return None
    return value


def commit_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


@dataclass(frozen=True)
class Listed:
    title: str
    body: str | None
    created: str
    updated: str
    head: str | None = None
    closed: str | None = None
    closed_by: str | None = None
    merged_by: str | None = None
    comment: str | None = None


@dataclass(frozen=True)
class Closed:
    number: int
    author: str
    listed: Listed


@dataclass(frozen=True)
class Actor:
    name: str
    email: str
    user: str | None = None


@dataclass(frozen=True)
class Commit:
    oid: str
    author: Actor
    committer: Actor
    via_web: bool = False


@dataclass(frozen=True)
class Pull:
    number: int
    author: str
    draft: bool
    head: str
    checks: str | None
    mergeable: str
    requested: frozenset[str]
    reviews: tuple[Review, ...]
    complete: bool = True
    title: str = ""
    auto_merge: bool = False
    paths: tuple[str, ...] = ()
    paths_cut: bool = False
    requested_cut: bool = False
    created: float | None = None
    base: str | None = None
    listed: Listed | None = None
    commits: tuple[Commit, ...] = ()
    commits_cut: bool = False


class ReadDeadline(Exception):
    pass


@dataclass(frozen=True)
class ReviewAnswers:
    maintainer: bool
    look_closer: bool | None


@dataclass(frozen=True)
class Merge:
    number: int
    author: str
    at: str
    listed: Listed | None = None


@dataclass(frozen=True)
class Release:
    tag: str
    commit: str | None
    published: str
    prerelease: bool = False


@dataclass(frozen=True)
class Snapshot:
    main: str
    main_checks: str | None
    main_pull: int | None
    pulls: tuple[Pull, ...]
    merges: tuple[Merge, ...]
    truncated: bool = False
    merges_cut: bool = False
    branch: str | None = None
    has_listing: bool = False
    closed: tuple[Closed, ...] = ()
    closed_cut_at: str | None = None
    merged_cut_at: str | None = None
    status_unread: tuple[str, ...] = ()
    releases: tuple[Release, ...] | None = None

    def commits_in(self, wanted: str) -> int:
        commits = [
            (self.main, self.main_checks),
            *((pull.head, pull.checks) for pull in self.pulls),
        ]
        return len({commit for commit, state in commits if state == wanted})

    @property
    def withheld_commits(self) -> int:
        return self.commits_in(WITHHELD)

    @property
    def out_of_time(self) -> bool:
        return self.commits_in(UNREAD) > 0


def resolve_cancelled(
    snapshot: Snapshot, remembered: frozenset[str]
) -> tuple[Snapshot, frozenset[str]]:
    cancelled_now: set[str] = set()

    def resolved(oid: str, checks: str | None) -> str | None:
        if checks in UNKNOWN and oid in remembered:
            cancelled_now.add(oid)
        if checks != CANCELLED:
            return checks
        cancelled_now.add(oid)
        return "FAILURE" if oid in remembered else "PENDING"

    main_checks = resolved(snapshot.main, snapshot.main_checks)
    pulls = tuple(replace(p, checks=resolved(p.head, p.checks)) for p in snapshot.pulls)
    return replace(snapshot, main_checks=main_checks, pulls=pulls), frozenset(cancelled_now)


@dataclass(frozen=True)
class Seen:
    agent: str | None = None
    reviewer: str | None = None
    review_head: str | None = None
    red_head: str | None = None
    conflicted: bool = False
    answered: tuple[str, ...] = ()
    maintainer_head: str | None = None
    maintainer_rounds: int = 0
    maintainer_involved: bool = False
    maintainer_asked: bool = False
    maintainer_renewed: bool = False
    unclaimed: int = 0


@dataclass(frozen=True)
class PullState:
    seen: Seen
    finding_to: str | None
    identity_told: frozenset[str] = frozenset()
    approved_head: str | None = None
    red_told: tuple[str, frozenset[str]] | None = None
    conflict_told: frozenset[str] = frozenset()
    red_pending: frozenset[str] = frozenset()
    conflict_pending: bool = False


@dataclass(frozen=True)
class RepoMemory:
    red_main: str | None = None
    merged_at: str = ""
    pulls: Mapping[int, Seen] = field(default_factory=dict)
    red_main_told: tuple[str, ...] = ()
    red_main_assigned: tuple[str, ...] = ()
    finding_targets: Mapping[int, str] | None = field(default_factory=dict)
    cancelled: frozenset[str] = frozenset()
    identity_told: Mapping[int, frozenset[str]] = field(default_factory=dict)
    approved_heads: Mapping[int, str] = field(default_factory=dict)
    red_told: Mapping[int, tuple[str, frozenset[str]]] = field(default_factory=dict)
    conflict_told: Mapping[int, frozenset[str]] = field(default_factory=dict)
    red_pending: Mapping[int, frozenset[str]] = field(default_factory=dict)
    conflict_pending: frozenset[int] = frozenset()

    def pull_state(self, number: int) -> PullState:
        return PullState(
            self.pulls.get(number, Seen()),
            (self.finding_targets or {}).get(number),
            self.identity_told.get(number, frozenset()),
            self.approved_heads.get(number),
            self.red_told.get(number),
            self.conflict_told.get(number, frozenset()),
            self.red_pending.get(number, frozenset()),
            number in self.conflict_pending,
        )


@dataclass(frozen=True)
class Event:
    kind: str
    repo: str
    number: int | None
    mark: str
    to: tuple[str, ...] = ()
    alert: str | None = None
    detail: str | None = None

    @property
    def trigger_id(self) -> str:
        subject = self.repo if self.number is None else f"{self.repo}#{self.number}"
        return f"poll:{subject}:{self.kind}:{self.mark}"


@dataclass(frozen=True)
class Outcome:
    events: tuple[Event, ...]
    memory: RepoMemory
    turns: Mapping[str, int]
    unread: tuple[int, ...] = ()


def review_by(pull: Pull, author: str | None) -> Review | None:
    return next((review for review in pull.reviews if review.author == author), None)


def decided_on_head(pull: Pull, review: Review | None) -> bool:
    return review is not None and review.commit == pull.head and review.state in DECIDED


def reviewer_for(
    settings: Settings, agent: str, seen: Seen, turns: Mapping[str, int]
) -> tuple[str | None, Mapping[str, int]]:
    allowed = settings.reviewers.get(agent, ())
    if not allowed:
        return None, turns
    if seen.reviewer in allowed:
        return seen.reviewer, turns
    turn = turns.get(agent, 0)
    return allowed[turn % len(allowed)], {**turns, agent: turn + 1}


def involves_maintainer(settings: Settings, repo: Repo, pull: Pull, seen: Seen) -> bool:
    return (
        repo.review == MAINTAINER
        or seen.maintainer_involved
        or settings.maintainer in pull.requested
        or review_by(pull, settings.maintainer) is not None
    )


def steward_first(repo: Repo, involved: bool) -> bool:
    return repo.review == STEWARD and not (involved and repo.requested == ALONE)


def in_conflict(pull: Pull, seen: Seen) -> bool:
    return pull.mergeable == "CONFLICTING" or (pull.mergeable == "UNKNOWN" and seen.conflicted)


def waits_for_maintainer(settings: Settings, repo: Repo, pull: Pull, seen: Seen) -> bool:
    steward, maintainer = review_by(pull, settings.review), review_by(pull, settings.maintainer)
    involved = involves_maintainer(settings, repo, pull, seen)
    approved = decided_on_head(pull, steward) and steward is not None and steward.state == APPROVED
    ready = (
        not pull.draft
        and not in_conflict(pull, seen)
        and pull.checks in ("SUCCESS", None)
        and (approved or not steward_first(repo, involved))
    )
    return involved and ready and not decided_on_head(pull, maintainer)


def review_due(settings: Settings, repo: Repo, pull: Pull, seen: Seen) -> bool:
    return (
        steward_first(repo, involves_maintainer(settings, repo, pull, seen))
        and not pull.draft
        and pull.checks not in (*FAILED, UNREAD)
        and not decided_on_head(pull, review_by(pull, settings.review))
    )


def changes_on_head(settings: Settings, pull: Pull) -> bool:
    return any(
        review is not None and review.state == CHANGES and review.commit == pull.head
        for review in (review_by(pull, settings.review), review_by(pull, settings.maintainer))
    )


def approved_to_merge(settings: Settings, repo: Repo, pull: Pull, seen: Seen) -> bool:
    maintainer = review_by(pull, settings.maintainer)
    return (
        repo.review != MAINTAINER
        and not pull.draft
        and not pull.auto_merge
        and pull.mergeable == "MERGEABLE"
        and pull.checks in ("SUCCESS", None)
        and settings.maintainer not in pull.requested
        and not review_due(settings, repo, pull, seen)
        and not changes_on_head(settings, pull)
        and decided_on_head(pull, maintainer)
        and maintainer is not None
        and maintainer.state == APPROVED
    )


def maintainer_due(settings: Settings, repo: Repo, pull: Pull, seen: Seen) -> bool:
    maintainer = review_by(pull, settings.maintainer)
    asked = (
        maintainer is None
        or maintainer.commit != pull.head
        or settings.maintainer in pull.requested
    )
    return asked and waits_for_maintainer(settings, repo, pull, seen)


def is_bot_actor(actor: Actor) -> bool:
    email = actor.email.lower()
    return bool(BOT_EMAIL.fullmatch(email)) or email in BOT_EMAILS


def actor_ok(actor: Actor, maintainer: str, allowed: frozenset[str]) -> bool:
    if actor.email.lower() in allowed:
        return True
    if actor.user is not None and actor.user.lower() == maintainer.lower():
        return True
    return is_bot_actor(actor)


def foreign_commits(settings: Settings, pull: Pull) -> tuple[tuple[Commit, tuple[str, ...]], ...]:
    if not settings.commit_emails:
        return ()
    allowed = frozenset(email.lower() for email in settings.commit_emails)
    found: list[tuple[Commit, tuple[str, ...]]] = []
    for commit in pull.commits:
        if commit.via_web:
            continue
        roles = tuple(
            role
            for role, actor in (("author", commit.author), ("committer", commit.committer))
            if not actor_ok(actor, settings.maintainer, allowed)
        )
        if roles:
            found.append((commit, roles))
    return tuple(found)


def _clean_actor_text(value: str) -> str:
    cleaned = CONTROL_CHARS.sub(" ", value).strip()
    return cleaned[:ACTOR_TEXT_LIMIT]


def format_actor(actor: Actor) -> str:
    name = _clean_actor_text(actor.name)
    email = _clean_actor_text(actor.email)
    if name and email:
        return f"{name} <{email}>"
    if email:
        return f"<{email}>"
    if name:
        return f"{name} <>"
    return "unknown"


def format_foreign_commit(commit: Commit, roles: tuple[str, ...]) -> str:
    short = commit.oid[:12]
    if roles == ("author", "committer") and (
        commit.author.name,
        commit.author.email,
    ) == (commit.committer.name, commit.committer.email):
        who = f"author and committer: {format_actor(commit.author)}"
    else:
        who = ", ".join(
            f"{role}: {format_actor(commit.author if role == 'author' else commit.committer)}"
            for role in roles
        )
    return f"{short} ({who})"


def identity_detail(settings: Settings, snapshot: Snapshot, number: int, mark: str) -> str | None:
    pull = next((p for p in snapshot.pulls if p.number == number), None)
    if pull is None:
        return None
    for commit, roles in foreign_commits(settings, pull):
        if commit.oid == mark:
            return format_foreign_commit(commit, roles)
    return None


def _identity_events(
    settings: Settings,
    repo: Repo,
    pull: Pull,
    told: frozenset[str],
    finding_agent: str | None,
) -> list[Event]:
    if not settings.commit_emails or finding_agent is None:
        return []
    return [
        Event(
            "commit-identity",
            repo.slug,
            pull.number,
            commit.oid,
            (finding_agent,),
            detail=format_foreign_commit(commit, roles),
        )
        for commit, roles in foreign_commits(settings, pull)
        if commit.oid not in told
    ]


def observe_pull(
    settings: Settings,
    repo: Repo,
    pull: Pull,
    state: PullState,
    turns: Mapping[str, int],
) -> tuple[list[Event], Seen, Mapping[str, int]]:
    events: list[Event] = []
    seen = state.seen
    agent = repo.lead or seen.agent
    finding_agent = repo.lead or state.finding_to or seen.agent
    steward, maintainer = review_by(pull, settings.review), review_by(pull, settings.maintainer)
    involved = involves_maintainer(settings, repo, pull, seen)
    seen = replace(seen, maintainer_involved=involved and repo.review != MAINTAINER)

    def event(
        kind: str,
        mark: str,
        to: Sequence[str] = (),
        alert: str | None = None,
        detail: str | None = None,
    ) -> None:
        events.append(Event(kind, repo.slug, pull.number, mark, tuple(to), alert, detail))

    if agent is not None:
        allowed = settings.reviewers.get(agent, ())
        if review_due(settings, repo, pull, seen) and (
            seen.review_head != pull.head or seen.reviewer not in allowed
        ):
            reviewer, turns = reviewer_for(settings, agent, seen, turns)
            if reviewer is None:
                event("no-reviewer", pull.head)
            else:
                event("review", pull.head, [reviewer])
                seen = replace(seen, reviewer=reviewer, review_head=pull.head)
    if finding_agent is not None:
        asked = [
            f"{review.author}:{review.commit}"
            for review in (steward, maintainer)
            if review is not None
            and review.state == CHANGES
            and review.commit == pull.head
            and f"{review.author}:{review.commit}" not in seen.answered
        ]
        if asked:
            event("changes", pull.head, [finding_agent])
            seen = replace(seen, answered=(*seen.answered, *asked))
        red_for_head = (
            state.red_told[1]
            if state.red_told is not None and state.red_told[0] == pull.head
            else frozenset()
        )
        red_waiting = (
            seen.red_head == pull.head and not red_for_head and pull.head in state.red_pending
        )
        if (
            pull.checks in FAILED
            and not red_waiting
            and finding_agent not in red_for_head
            and (seen.red_head != pull.head or bool(red_for_head))
        ):
            event("red", pull.head, [finding_agent])
            seen = replace(seen, red_head=pull.head)
        conflict_waiting = seen.conflicted and not state.conflict_told and state.conflict_pending
        if (
            pull.mergeable == "CONFLICTING"
            and not conflict_waiting
            and finding_agent not in state.conflict_told
            and (not seen.conflicted or bool(state.conflict_told))
        ):
            event("conflict", pull.head, [finding_agent])
            seen = replace(seen, conflicted=True)
        if approved_to_merge(settings, repo, pull, seen) and state.approved_head != pull.head:
            event("approved", pull.head, [finding_agent])
    events.extend(_identity_events(settings, repo, pull, state.identity_told, finding_agent))
    if agent is None and seen.unclaimed < UNCLAIMED_RUNS:
        runs = seen.unclaimed + 1
        event("unclaimed", pull.head, repo.owners if runs == UNCLAIMED_RUNS else ())
        seen = replace(seen, unclaimed=runs)
    if pull.mergeable == "MERGEABLE":
        seen = replace(seen, conflicted=False)
    requested = settings.maintainer in pull.requested
    renewed = seen.maintainer_renewed or (requested and not seen.maintainer_asked)
    seen = replace(seen, maintainer_asked=requested, maintainer_renewed=renewed)
    if maintainer_due(settings, repo, pull, seen) and (
        renewed or seen.maintainer_head != pull.head
    ):
        round_ = seen.maintainer_rounds + 1
        name = repo.slug.partition("/")[2]
        key = f"{name}-pr-{pull.number}-review" + ("" if round_ == 1 else f"-{round_}")
        events.extend(
            [Event("maintainer", repo.slug, pull.number, str(round_), (), key)]
            if settings.maintainer_notices
            else ()
        )
        seen = replace(
            seen, maintainer_head=pull.head, maintainer_rounds=round_, maintainer_renewed=False
        )
    return events, seen, turns


def owner_for(repo: Repo, head: str, assigned: Sequence[str]) -> str:
    return next(
        (name for name in assigned if name in repo.owners),
        max(repo.owners, key=lambda name: crc32(f"{head}:{name}".encode())),
    )


def main_recipients(repo: Repo, known: RepoMemory, snapshot: Snapshot) -> tuple[str, ...]:
    author = None if snapshot.main_pull is None else known.pulls.get(snapshot.main_pull)
    agent = repo.lead or (author.agent if author else None)
    if agent:
        return (agent,)
    told = known.red_main_told if known.red_main == snapshot.main else ()
    return (owner_for(repo, snapshot.main, (*told, *known.red_main_assigned)),)


def told_of(memory: RepoMemory, event: Event) -> RepoMemory:
    if event.kind == "red-main" and memory.red_main == event.mark:
        return replace(
            memory, red_main_told=tuple(dict.fromkeys([*memory.red_main_told, *event.to]))
        )
    if event.kind == "red" and event.number is not None and event.to:
        seen = memory.pulls.get(event.number)
        if seen is None or seen.red_head != event.mark:
            return memory
        prev = memory.red_told.get(event.number)
        names = prev[1] if prev is not None and prev[0] == event.mark else frozenset()
        return replace(
            memory,
            red_told={**memory.red_told, event.number: (event.mark, names | frozenset(event.to))},
        )
    if event.kind == "conflict" and event.number is not None and event.to:
        seen = memory.pulls.get(event.number)
        if seen is None or not seen.conflicted:
            return memory
        names = memory.conflict_told.get(event.number, frozenset())
        return replace(
            memory,
            conflict_told={**memory.conflict_told, event.number: names | frozenset(event.to)},
        )
    return memory


def _next_red_told(
    state: PullState,
    seen: Seen,
    pull: Pull,
    finding_agent: str | None,
    emitted: bool,
) -> tuple[str, frozenset[str]] | None:
    if state.red_told is not None and state.red_told[0] == seen.red_head:
        return state.red_told
    if (
        seen.red_head is not None
        and seen.red_head == pull.head
        and finding_agent is not None
        and not emitted
        and state.seen.red_head == pull.head
        and pull.head not in state.red_pending
    ):
        return (pull.head, frozenset({finding_agent}))
    return None


def _next_conflict_told(
    state: PullState,
    seen: Seen,
    finding_agent: str | None,
    emitted: bool,
) -> frozenset[str] | None:
    if not seen.conflicted:
        return None
    if state.conflict_told:
        return state.conflict_told
    if (
        finding_agent is not None
        and not emitted
        and state.seen.conflicted
        and not state.conflict_pending
    ):
        return frozenset({finding_agent})
    return None


def _updated_approved(
    known: Mapping[int, str],
    current: dict[int, str],
    pull: Pull,
    found: Sequence[Event],
) -> None:
    if any(ev.kind == "approved" for ev in found) or known.get(pull.number) == pull.head:
        current[pull.number] = pull.head
    else:
        current.pop(pull.number, None)


def _updated_finding_told(
    state: PullState,
    seen: Seen,
    pull: Pull,
    finding_agent: str | None,
    found: Sequence[Event] | None,
) -> tuple[tuple[str, frozenset[str]] | None, frozenset[str] | None]:
    if found is None:
        if finding_agent is None:
            return None, None
        return (
            (pull.head, frozenset({finding_agent})) if seen.red_head == pull.head else None,
            frozenset({finding_agent}) if seen.conflicted else None,
        )
    return (
        _next_red_told(state, seen, pull, finding_agent, any(ev.kind == "red" for ev in found)),
        _next_conflict_told(state, seen, finding_agent, any(ev.kind == "conflict" for ev in found)),
    )


def _copy_if_present[V](source: Mapping[int, V], target: dict[int, V], key: int) -> None:
    if key in source:
        target[key] = source[key]


def _put_or_pop[V](target: dict[int, V], key: int, value: V | None) -> None:
    if value is None:
        target.pop(key, None)
    else:
        target[key] = value


def observe(
    settings: Settings,
    repo: Repo,
    memory: RepoMemory | None,
    turns: Mapping[str, int],
    snapshot: Snapshot,
) -> Outcome:
    known = memory or RepoMemory()
    snapshot, cancelled = resolve_cancelled(snapshot, known.cancelled)
    events: list[Event] = []
    pulls: dict[int, Seen] = dict(known.pulls) if snapshot.truncated else {}
    identity_told: dict[int, frozenset[str]] = (
        dict(known.identity_told) if settings.commit_emails and snapshot.truncated else {}
    )
    approved_heads: dict[int, str] = dict(known.approved_heads) if snapshot.truncated else {}
    red_told: dict[int, tuple[str, frozenset[str]]] = (
        dict(known.red_told) if snapshot.truncated else {}
    )
    conflict_told: dict[int, frozenset[str]] = (
        dict(known.conflict_told) if snapshot.truncated else {}
    )
    mine = [pull for pull in snapshot.pulls if pull.author == settings.dev]
    unread = tuple(pull.number for pull in mine if not pull.complete)
    for pull in mine:
        if not pull.complete:
            pulls[pull.number] = known.pulls.get(pull.number, Seen())
            if settings.commit_emails:
                _copy_if_present(known.identity_told, identity_told, pull.number)
            _copy_if_present(known.approved_heads, approved_heads, pull.number)
            _copy_if_present(known.red_told, red_told, pull.number)
            _copy_if_present(known.conflict_told, conflict_told, pull.number)
            continue
        state = known.pull_state(pull.number)
        finding_agent = repo.lead or state.finding_to or state.seen.agent
        found, pulls[pull.number], turns = observe_pull(settings, repo, pull, state, turns)
        events.extend(found)
        _updated_approved(known.approved_heads, approved_heads, pull, found)
        next_red, next_conflict = _updated_finding_told(
            state,
            pulls[pull.number],
            pull,
            finding_agent,
            None if memory is None else found,
        )
        _put_or_pop(red_told, pull.number, next_red)
        _put_or_pop(conflict_told, pull.number, next_conflict)
        if settings.commit_emails:
            current = {commit.oid for commit, _ in foreign_commits(settings, pull)}
            kept_told = known.identity_told.get(pull.number, frozenset()) & current
            if kept_told:
                identity_told[pull.number] = kept_told
            else:
                identity_told.pop(pull.number, None)
    whole = () if snapshot.merges_cut else snapshot.merges
    merges = sorted(
        (m for m in whole if m.author == settings.dev and m.at > known.merged_at),
        key=lambda merge: merge.at,
    )
    for merge in merges:
        agent = repo.lead or known.pulls.get(merge.number, Seen()).agent
        to = tuple(dict.fromkeys([*([agent] if agent else []), *repo.merged]))
        if to:
            events.append(Event("merged", repo.slug, merge.number, merge.at, to))
    red_main, told = known.red_main, known.red_main_told
    if snapshot.main_checks in FAILED:
        told = told if red_main == snapshot.main else ()
        due = tuple(name for name in main_recipients(repo, known, snapshot) if name not in told)
        if due:
            events.append(Event("red-main", repo.slug, None, snapshot.main, due))
        red_main = snapshot.main
        told = main_recipients(repo, known, snapshot) if memory is None else told
    remembered = RepoMemory(
        red_main,
        max([known.merged_at, *(m.at for m in whole)]),
        pulls,
        told,
        cancelled=cancelled,
        identity_told=identity_told,
        approved_heads=approved_heads,
        red_told=red_told,
        conflict_told=conflict_told,
    )
    return Outcome(() if memory is None else tuple(events), remembered, turns, unread)


def pull_stands(settings: Settings, repo: Repo, pull: Pull, state: PullState, event: Event) -> bool:
    seen = state.seen
    agent = repo.lead or seen.agent
    finding_agent = repo.lead or state.finding_to or seen.agent
    if event.kind == "maintainer":
        return (
            maintainer_due(settings, repo, pull, seen) and str(seen.maintainer_rounds) == event.mark
        )
    if event.kind == "unclaimed":
        return agent is None
    held = {
        "review": review_due(settings, repo, pull, seen)
        and event.to == ((seen.reviewer,) if seen.reviewer else ())
        and seen.reviewer in settings.reviewers.get(agent or "", ()),
        "changes": changes_on_head(settings, pull),
        "approved": approved_to_merge(settings, repo, pull, seen),
        "red": pull.checks in FAILED,
        "conflict": pull.mergeable == "CONFLICTING",
        "commit-identity": bool(settings.commit_emails)
        and any(commit.oid == event.mark for commit, _ in foreign_commits(settings, pull)),
    }
    author = event.kind == "review" or event.to == ((finding_agent,) if finding_agent else ())
    current = event.kind in ("conflict", "commit-identity") or pull.head == event.mark
    return current and author and held.get(event.kind, False)


def routed(repo: Repo, event: Event, claimant: str | None = None) -> bool:
    allowed = {"merged": (repo.lead or claimant, *repo.merged), "unclaimed": repo.owners}
    return event.kind not in allowed or all(name in allowed[event.kind] for name in event.to)


def _forget_red(memory: RepoMemory, seen: Seen, number: int, mark: str) -> Seen:
    told = memory.red_told.get(number)
    if told is not None and told[0] == mark and told[1]:
        return seen
    return replace(seen, red_head=None) if seen.red_head == mark else seen


def _forget_conflict(memory: RepoMemory, seen: Seen, number: int) -> Seen:
    if memory.conflict_told.get(number):
        return seen
    return replace(seen, conflicted=False)


def forgotten(memory: RepoMemory, event: Event) -> RepoMemory:
    if event.kind == "approved" and event.number is not None:
        if memory.approved_heads.get(event.number) != event.mark:
            return memory
        return replace(
            memory,
            approved_heads={n: h for n, h in memory.approved_heads.items() if n != event.number},
        )
    seen = memory.pulls.get(event.number) if event.number is not None else None
    if seen is None or event.number is None:
        return memory
    undone = {
        "review": replace(seen, review_head=None) if seen.review_head == event.mark else seen,
        "red": _forget_red(memory, seen, event.number, event.mark),
        "conflict": _forget_conflict(memory, seen, event.number),
        "changes": replace(
            seen, answered=tuple(a for a in seen.answered if not a.endswith(f":{event.mark}"))
        ),
        "maintainer": replace(seen, maintainer_head=None)
        if str(seen.maintainer_rounds) == event.mark
        else seen,
    }
    return replace(memory, pulls={**memory.pulls, event.number: undone.get(event.kind, seen)})


def main_stands(snapshot: Snapshot, event: Event) -> bool | None:
    if snapshot.main != event.mark:
        return False
    return None if snapshot.main_checks in UNKNOWN else snapshot.main_checks in FAILED


def stands(
    settings: Settings, repo: Repo, snapshot: Snapshot, memory: RepoMemory, event: Event
) -> bool | None:
    if event.kind == "merged":
        return True
    if event.kind == "red-main":
        return main_stands(snapshot, event)
    pull = next((pull for pull in snapshot.pulls if pull.number == event.number), None)
    if pull is None:
        return None if snapshot.truncated else False
    undecided = {
        "conflict": pull.mergeable == "UNKNOWN",
        "red": pull.checks in UNKNOWN,
        "maintainer": pull.checks in UNKNOWN,
        "review": pull.checks == UNREAD,
        "approved": pull.checks in UNKNOWN or pull.mergeable == "UNKNOWN",
    }
    if not pull.complete or undecided.get(event.kind, False):
        return None
    return pull_stands(settings, repo, pull, memory.pull_state(pull.number), event)


def with_claims(memory: RepoMemory, claims: Mapping[int, str | None]) -> RepoMemory:
    claimed = {
        number: replace(memory.pulls.get(number, Seen()), agent=agent)
        for number, agent in claims.items()
    }
    return replace(memory, pulls={**memory.pulls, **claimed})


def withheld_line(repo: Repo, snapshot: Snapshot) -> dict[str, object] | None:
    if not snapshot.withheld_commits:
        return None
    return {
        "event": "poll",
        "status": "checks-withheld",
        "repo": repo.slug,
        "commits": snapshot.withheld_commits,
    }


def status_unread_line(repo: Repo, snapshot: Snapshot) -> dict[str, object] | None:
    if not snapshot.status_unread:
        return None
    return {
        "event": "poll",
        "status": "status-unread",
        "repo": repo.slug,
        "commits": len(snapshot.status_unread),
        "error": "; ".join(sorted(set(snapshot.status_unread))),
    }


def commits_cut_lines(
    repo: Repo, settings: Settings, snapshot: Snapshot
) -> list[dict[str, object]]:
    if not settings.commit_emails:
        return []
    return [
        {
            "event": "poll",
            "status": "commits-cut",
            "repo": repo.slug,
            "number": pull.number,
            "read": len(pull.commits),
        }
        for pull in snapshot.pulls
        if pull.author == settings.dev and pull.commits_cut
    ]


def describe(event: Event) -> dict[str, object]:
    return {
        "event": "poll",
        "status": "preview",
        "kind": event.kind,
        "repo": event.repo,
        "number": event.number,
        "to": list(event.to),
        "alert": event.alert,
        "trigger": event.trigger_id,
        **({"detail": event.detail} if event.detail is not None else {}),
    }


@dataclass(frozen=True)
class Known:
    claims: Mapping[str, Mapping[int, str | None]] = field(default_factory=dict)
    pulls: Mapping[str, Mapping[int, Seen]] = field(default_factory=dict)
    turns: Mapping[str, int] = field(default_factory=dict)
    resume: str | None = None
    finding_targets: Mapping[str, Mapping[int, str]] = field(default_factory=dict)
    cancelled: Mapping[str, frozenset[str]] = field(default_factory=dict)


def in_turn(settings: Settings, resume: str | None) -> list[Repo]:
    slugs = [repo.slug for repo in settings.repos]
    start = slugs.index(resume) if resume in slugs else 0
    return [*settings.repos[start:], *settings.repos[:start]]


def read_together[K, T](
    wanted: Sequence[K], read: Callable[[K], T], workers: int
) -> list[tuple[K, Future[T]]]:
    """One finished read each, in the order given, whichever answer came first."""
    executor = ThreadPoolExecutor(max_workers=workers)
    try:
        reads = [(item, executor.submit(read, item)) for item in wanted]
        wait([answer for _, answer in reads])
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return reads


def read_in_turn(
    settings: Settings,
    resume: str | None,
    read: Callable[[Repo], Snapshot],
    expired: Callable[[], bool],
    workers: int,
) -> list[tuple[Repo, Future[Snapshot]]]:
    def read_in_time(repo: Repo) -> Snapshot:
        if expired():
            raise ReadDeadline
        return read(repo)

    return read_together(in_turn(settings, resume), read_in_time, workers)


def survey(  # noqa: PLR0913
    settings: Settings,
    read: Callable[[Repo], Snapshot],
    unreachable: type[Exception],
    expired: Callable[[], bool],
    known: Known = Known(),
    *,
    workers: int = 1,
) -> tuple[list[dict[str, object]], bool]:
    lines: list[dict[str, object]] = []
    turns = known.turns
    failed = False
    for repo, answer in read_in_turn(settings, known.resume, read, expired, workers):
        try:
            snapshot = answer.result()
        except ReadDeadline:
            lines.append({"event": "poll", "status": "skipped", "repo": repo.slug})
            continue
        except unreachable as exc:
            lines.append(
                {"event": "poll", "status": "unreachable", "repo": repo.slug, "error": str(exc)}
            )
            continue
        except ValueError as exc:
            failed = True
            lines.append({"event": "poll", "status": "error", "repo": repo.slug, "error": str(exc)})
            continue
        merged = max((merge.at for merge in snapshot.merges), default="")
        memory = with_claims(
            RepoMemory(
                merged_at=merged,
                pulls=known.pulls.get(repo.slug, {}),
                finding_targets=known.finding_targets.get(repo.slug, {}),
                cancelled=known.cancelled.get(repo.slug, frozenset()),
            ),
            known.claims.get(repo.slug, {}),
        )
        outcome = observe(settings, repo, memory, turns, snapshot)
        turns = outcome.turns
        if (withheld := withheld_line(repo, snapshot)) is not None:
            failed = True
            lines.append(withheld)
        if (unread := status_unread_line(repo, snapshot)) is not None:
            lines.append(unread)
        lines.extend(commits_cut_lines(repo, settings, snapshot))
        if outcome.unread or snapshot.truncated:
            lines.append(
                {
                    "event": "poll",
                    "status": "incomplete",
                    "repo": repo.slug,
                    "more_open": snapshot.truncated,
                    "unread": list(outcome.unread),
                }
            )
        lines.extend(describe(event) for event in outcome.events)
    return lines, failed
