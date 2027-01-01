import os
import re
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, ExitStack
from datetime import datetime
from functools import partial
from pathlib import Path

from slimemold.reviews import claims, github
from slimemold.reviews.poll import Repo, Settings, watched
from slimemold.spores import attempt_opencode, job_links, retirement_record
from slimemold.spores.attempt_finish import Task, finish_writer, origin_finish_receipt, ready_caller
from slimemold.spores.attempt_readiness import Call
from slimemold.spores.dispatch import table_exists, transaction

exists = table_exists
Pull = tuple[str, int]
Writer = Callable[[], AbstractContextManager[sqlite3.Connection]]
Refusal = Callable[[sqlite3.Connection, Task], str | None]
Started = Callable[[sqlite3.Connection, Task], int]

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_pulls (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    PRIMARY KEY (repo, number)
) STRICT
"""


def claimed_pulls(db: sqlite3.Connection, task: Task) -> frozenset[str]:
    if not exists(db, "attempt_pulls"):
        return frozenset()
    rows = db.execute(
        "SELECT repo, number FROM attempt_pulls WHERE attempt_id=?", (task.attempt_id,)
    )
    return frozenset(f"https://github.com/{repo}/pull/{number}" for repo, number in rows)


def pull_holder(db: sqlite3.Connection, slug: str, number: int) -> Task | None:
    if not exists(db, "attempt_pulls"):
        return None
    row = db.execute(
        "SELECT a.attempt_id, q.project, q.task, q.lead FROM attempt_pulls p "
        "JOIN attempts a USING(attempt_id) JOIN requests q USING(receipt) "
        "WHERE p.repo=? AND p.number=?",
        (slug.lower(), number),
    ).fetchone()
    return None if row is None else Task(*row)


def require_unclaimed(directory: Path, slug: str, number: int, agent: str) -> None:
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            holder = pull_holder(db, slug, number)
    except FileNotFoundError:
        return
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise ValueError(
            f"cannot check dispatched pull request claims ({exc}); nothing changed"
        ) from None
    if holder is not None and holder.lead != agent:
        raise ValueError(
            f"{slug}#{number} is already claimed by the attempt for task {holder.task}"
        )


def check_scope(settings: Settings, slug: str, task: Task) -> Repo:
    repo = watched(settings, slug)
    if repo.slug.partition("/")[2].lower() != task.project:
        raise ValueError(
            f"{slug} is not the repository of this attempt's task "
            f"({task.project}, dispatched by {task.lead})"
        )
    return repo


class Unavailable(ValueError):
    pass


DROPPED = "was dropped by its lead"


def closed(db: sqlite3.Connection, task: Task) -> str | None:
    attempt = (task.attempt_id,)
    if (
        origin_finish_receipt(db, task.attempt_id) is not None
        or (attempt_opencode.has_finish(db, task.attempt_id))
        or (
            exists(db, "attempt_finishes")
            and db.execute("SELECT 1 FROM attempt_finishes WHERE attempt_id=?", attempt).fetchone()
        )
    ):
        return "has finished"
    if retirement_record.requested(db, task.attempt_id):
        return "has a retirement request"
    if (
        exists(db, "attempt_drops")
        and db.execute("SELECT 1 FROM attempt_drops WHERE attempt_id=?", attempt).fetchone()
    ):
        return DROPPED
    return None


def require_claimable(db: sqlite3.Connection, task: Task, refusal: Refusal = closed) -> None:
    if reason := refusal(db, task):
        raise ValueError(f"this attempt {reason}; it cannot claim another pull request")


def start_time(db: sqlite3.Connection, task: Task) -> int:
    if attempt_opencode.stored(db, task.attempt_id) is not None:
        started = attempt_opencode.start_timestamp(db, task.attempt_id)
        if started is None:
            raise ValueError("attempt start time is unavailable; cannot verify the pull request")
        return started
    if not exists(db, "attempt_starts") or not exists(db, "attempt_roots"):
        raise ValueError("attempt start time is unavailable; cannot verify the pull request")
    row = db.execute(
        "SELECT MIN(started_at) FROM attempt_roots WHERE attempt_id=?", (task.attempt_id,)
    ).fetchone()
    if row is None or type(row[0]) is not int or row[0] <= 0:
        raise ValueError("attempt start time is unavailable; cannot verify the pull request")
    return int(row[0])


def _claim_holders(current: claims.Claims, slug: str, number: int) -> frozenset[str]:
    return frozenset(
        held[number]
        for name, held in current.items()
        if name.lower() == slug.lower() and number in held
    )


def _has_claim(current: claims.Claims, slug: str, number: int) -> bool:
    return bool(_claim_holders(current, slug, number))


def _github_evidence(
    slug: str, number: int, *, check_state: bool
) -> tuple[str, datetime, str | None]:
    token = github.token_for(slug, os.environ)
    state: str | None = None
    try:
        if check_state:
            author, created, state = github.claim_state_evidence(slug, number, token)
        else:
            author, created = github.claim_evidence(slug, number, token)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", created) is None:
            raise ValueError("invalid timestamp")
        stamp = datetime.fromisoformat(created)
    except github.Unreachable:
        raise Unavailable("GitHub could not be reached; try again") from None
    except github.NoSuchPull:
        raise ValueError(f"GitHub found no pull request {slug}#{number}") from None
    except ValueError as exc:
        if str(exc).startswith("GitHub refused the query with HTTP "):
            raise Unavailable("GitHub refused the query; try again") from None
        raise Unavailable("GitHub returned an incomplete answer; try again") from None
    except (TypeError, OverflowError):
        raise Unavailable("GitHub returned an incomplete answer; try again") from None
    return author, stamp, state


def verify_github(
    slug: str, number: int, settings: Settings, started: int, *, check_state: bool = False
) -> str | None:
    author, stamp, state = _github_evidence(slug, number, check_state=check_state)
    if author != settings.dev:
        raise ValueError("pull request was not opened by the configured dev account")
    if stamp.timestamp() < started:
        raise ValueError("pull request was created before this attempt started")
    if check_state and state not in ("OPEN", "MERGED"):
        raise ValueError(
            f"{slug}#{number} is closed without merging; only open or merged pull requests can be claimed"
        )
    return state


def _routed_claims(
    shared: Sequence[Pull],
    current: claims.Claims,
    states: dict[Pull, str | None],
    *,
    check_state: bool,
) -> list[Pull]:
    if not check_state:
        return list(shared)
    unrouted = [pull for pull in shared if not _has_claim(current, *pull)]
    if any(pull not in states for pull in unrouted):
        raise Unavailable("claim changed during verification; try again")
    return [pull for pull in unrouted if states[pull] == "OPEN"]


def _missing_shared_states(
    held_shared: Sequence[Pull], claims_path: Path
) -> dict[Pull, str | None]:
    if not held_shared:
        return {}
    existing = claims.load(claims_path)
    return {
        (slug, number): _github_evidence(slug, number, check_state=True)[2]
        for slug, number in held_shared
        if not _has_claim(existing, slug, number)
    }


def claim_pulls(  # noqa: PLR0913
    directory: Path,
    task: Task,
    pulls: Sequence[Pull],
    settings: Settings,
    writer: Writer,
    *,
    config_current: Callable[[], bool],
    started: Started = start_time,
    refusal: Refusal = closed,
    check_state: bool = False,
    on_settled: Callable[[sqlite3.Connection], None] | None = None,
) -> frozenset[Pull]:
    with transaction(directory, initialize=False, read_only=True) as db:
        if job_links.link_for_attempt(db, task.attempt_id) is not None:
            raise ValueError("job attempts cannot claim pull requests")
        initial_holders = {pull: pull_holder(db, *pull) for pull in pulls}
        unheld = [pull for pull, held in initial_holders.items() if held is None]
        if unheld:
            require_claimable(db, task, refusal)
        since = started(db, task) if unheld else 0
    repos = {pull: check_scope(settings, pull[0], task) for pull in pulls}
    shared = [pull for pull in pulls if repos[pull].owners]
    held_shared = [pull for pull in shared if initial_holders[pull] == task]
    states = {
        (slug, number): verify_github(slug, number, settings, since, check_state=check_state)
        for slug, number in unheld
    }
    if check_state:
        states.update(_missing_shared_states(held_shared, directory / claims.NAME))

    def record(db: sqlite3.Connection, current: claims.Claims | None) -> frozenset[Pull]:
        holders = {pull: pull_holder(db, *pull) for pull in pulls}
        for (slug, number), held in holders.items():
            if held is not None and held != task:
                raise ValueError(
                    f"{slug}#{number} is already claimed by the attempt for task {held.task}"
                )
        new = [pull for pull, held in holders.items() if held is None]
        if not new:
            return frozenset()
        if not config_current():
            raise Unavailable("the poll configuration changed during claim verification; try again")
        if not set(new) <= set(unheld):
            raise Unavailable("claim changed during verification; try again")
        require_claimable(db, task, refusal)
        # With check_state the lead runs the command, so the lead's own claim is no conflict.
        if current is not None and any(
            _claim_holders(current, *pull) - ({task.lead} if check_state else set()) for pull in new
        ):
            raise ValueError("pull request is already claimed by an agent")
        db.execute(SCHEMA)
        db.executemany(
            "INSERT INTO attempt_pulls(repo, number, attempt_id) VALUES(?,?,?)",
            [(slug.lower(), number, task.attempt_id) for slug, number in new],
        )
        return frozenset(new)

    if not shared:
        with writer() as db:
            new = record(db, None)
            if on_settled is not None:
                on_settled(db)
            return new
    with ExitStack() as locks:
        with writer() as db:
            locks.enter_context(claims.locked(directory, wait=False))
            path = directory / claims.NAME
            current = claims.load(path)
            if any(
                pull_holder(db, slug, number) == task
                and name.lower() == slug.lower()
                and held.get(number, task.lead) != task.lead
                for slug, number in shared
                for name, held in current.items()
            ):
                raise ValueError("another agent holds the pull request and gets its findings")
            new = record(db, current)
            after: claims.Claims = current
            for slug, number in _routed_claims(shared, current, states, check_state=check_state):
                after = claims.claimed(settings, after, repos[slug, number].slug, number, task.lead)
            if after != current and not config_current():
                raise Unavailable(
                    "the poll configuration changed during claim verification; try again"
                )
            if after == current and on_settled is not None:
                on_settled(db)
        if after != current:
            claims.save(path, after)
        return new


def claim_pull(
    directory: Path,
    pull: Pull,
    settings: Settings,
    call: Call,
    config_current: Callable[[], bool] = lambda: True,
) -> tuple[Task, bool]:
    task, session, launch = ready_caller(directory)
    writer = partial(finish_writer, directory, task, session, launch, call)
    new = claim_pulls(directory, task, (pull,), settings, writer, config_current=config_current)
    return task, bool(new)
