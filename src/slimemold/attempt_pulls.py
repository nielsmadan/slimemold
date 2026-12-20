import sqlite3
from pathlib import Path

from slimemold import claims, retirement_record
from slimemold.attempt_finish import Task, finish_writer, ready_caller
from slimemold.attempt_readiness import Call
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


def claim_pull(
    directory: Path, slug: str, number: int, settings: Settings, call: Call
) -> tuple[Task, bool]:
    task, session, launch = ready_caller(directory)
    repo = check_scope(settings, slug, task)
    with finish_writer(directory, task, session, launch, call) as db:
        db.execute(SCHEMA)
        held = pull_holder(db, slug, number)
        if held != task:
            if held is not None:
                raise ValueError(
                    f"{slug}#{number} is already claimed by the attempt for task {held.task}"
                )
            if reason := closed(db, task):
                raise ValueError(f"this attempt {reason}; it cannot claim another pull request")
            db.execute(
                "INSERT INTO attempt_pulls(repo, number, attempt_id) VALUES(?,?,?)",
                (slug.lower(), number, task.attempt_id),
            )
        if repo.owners:
            path = directory / claims.NAME
            with claims.locked(directory, wait=False):
                current = claims.load(path)
                after = claims.claimed(settings, current, repo.slug, number, task.lead)
                if after != current:
                    claims.save(path, after)
        return task, held is None
