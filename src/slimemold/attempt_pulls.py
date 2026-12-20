import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from slimemold import claims, github, retirement_record
from slimemold.attempt_finish import Task, finish_writer, ready_caller
from slimemold.attempt_readiness import Call
from slimemold.dispatch import transaction
from slimemold.poll import Repo, Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_pulls (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    PRIMARY KEY (repo, number)
) STRICT
"""


def exists(db: sqlite3.Connection, table: str) -> bool:
    found = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,))
    return found.fetchone() is not None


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


def check_scope(settings: Settings, slug: str, task: Task) -> Repo:
    repo = next((repo for repo in settings.repos if repo.slug.lower() == slug.lower()), None)
    if repo is None:
        raise ValueError(f"{slug} is not a repository the poll watches")
    if not repo.owned_by(task.lead) or repo.slug.partition("/")[2].lower() != task.project:
        raise ValueError(
            f"{slug} is not the repository of this attempt's task "
            f"({task.project}, dispatched by {task.lead})"
        )
    return repo


def closed(db: sqlite3.Connection, task: Task) -> str | None:
    attempt = (task.attempt_id,)
    if (
        exists(db, "attempt_finishes")
        and db.execute("SELECT 1 FROM attempt_finishes WHERE attempt_id=?", attempt).fetchone()
    ):
        return "has finished"
    if retirement_record.requested(db, task.attempt_id):
        return "has a retirement request"
    if (
        exists(db, "attempt_drops")
        and db.execute("SELECT 1 FROM attempt_drops WHERE attempt_id=?", attempt).fetchone()
    ):
        return "was dropped by its lead"
    return None


def start_time(db: sqlite3.Connection, task: Task) -> int:
    if not exists(db, "attempt_starts") or not exists(db, "attempt_roots"):
        raise ValueError("attempt start time is unavailable; cannot verify the pull request")
    row = db.execute(
        "SELECT MIN(started_at) FROM attempt_roots WHERE attempt_id=?", (task.attempt_id,)
    ).fetchone()
    if row is None or type(row[0]) is not int or row[0] <= 0:
        raise ValueError("attempt start time is unavailable; cannot verify the pull request")
    return int(row[0])


def verify_github(slug: str, number: int, settings: Settings, started: int) -> None:
    token = github.token_for(slug, os.environ)
    try:
        author, created = github.claim_evidence(slug, number, token)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", created) is None:
            raise ValueError("invalid timestamp")
        stamp = datetime.fromisoformat(created)
    except github.Unreachable:
        raise ValueError("GitHub could not be reached; try again") from None
    except ValueError as exc:
        if str(exc).startswith("GitHub refused the query with HTTP "):
            raise ValueError("GitHub refused the query; try again") from None
        raise ValueError("GitHub returned an incomplete answer; try again") from None
    except (TypeError, OverflowError):
        raise ValueError("GitHub returned an incomplete answer; try again") from None
    if author != settings.dev:
        raise ValueError("pull request was not opened by the configured dev account")
    if stamp.timestamp() < started:
        raise ValueError("pull request was created before this attempt started")


def claim_pull(
    directory: Path,
    pull: tuple[str, int],
    settings: Settings,
    call: Call,
    config_current: Callable[[], bool] = lambda: True,
) -> tuple[Task, bool]:
    slug, number = pull
    task, session, launch = ready_caller(directory)
    repo = check_scope(settings, slug, task)
    with transaction(directory, initialize=False, read_only=True) as db:
        held = pull_holder(db, slug, number)
        if held is None and (reason := closed(db, task)):
            raise ValueError(f"this attempt {reason}; it cannot claim another pull request")
        started = start_time(db, task) if held is None else None
    if started is not None:
        verify_github(slug, number, settings, started)

    def record(db: sqlite3.Connection, current: claims.Claims | None) -> bool:
        held = pull_holder(db, slug, number)
        if held is not None and held != task:
            raise ValueError(
                f"{slug}#{number} is already claimed by the attempt for task {held.task}"
            )
        if held is None:
            if not config_current():
                raise ValueError(
                    "the poll configuration changed during claim verification; try again"
                )
            if started is None:
                raise ValueError("claim changed during verification; try again")
            if reason := closed(db, task):
                raise ValueError(f"this attempt {reason}; it cannot claim another pull request")
            if current is not None and any(
                name.lower() == slug.lower() and number in pulls for name, pulls in current.items()
            ):
                raise ValueError("pull request is already claimed by an agent")
            db.execute(SCHEMA)
            db.execute(
                "INSERT INTO attempt_pulls(repo, number, attempt_id) VALUES(?,?,?)",
                (slug.lower(), number, task.attempt_id),
            )
        return held is None

    if not repo.owners:
        with finish_writer(directory, task, session, launch, call) as db:
            return task, record(db, None)
    with ExitStack() as locks:
        with finish_writer(directory, task, session, launch, call) as db:
            locks.enter_context(claims.locked(directory, wait=False))
            path = directory / claims.NAME
            current = claims.load(path)
            if pull_holder(db, slug, number) == task and any(
                name.lower() == slug.lower() and number in pulls and pulls[number] != task.lead
                for name, pulls in current.items()
            ):
                raise ValueError("another agent holds the pull request and gets its findings")
            new = record(db, current)
            after = claims.claimed(settings, current, repo.slug, number, task.lead)
            if after != current and not config_current():
                raise ValueError(
                    "the poll configuration changed during claim verification; try again"
                )
        if after != current:
            claims.save(path, after)
        return task, new
