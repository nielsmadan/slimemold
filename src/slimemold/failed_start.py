import json
import sqlite3
from uuid import UUID

from slimemold.attempt_members import PinnedLaunch
from slimemold.attempt_pulls import exists

TABLE = "attempt_failed_start_retirements"
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_failed_start_retirements (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    session TEXT,
    harness TEXT NOT NULL,
    launch TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    queued_at INTEGER,
    exited_at INTEGER,
    CHECK (session IS NOT NULL OR (queued_at IS NULL AND exited_at IS NOT NULL))
) STRICT
"""

IDENTITIES = """
CREATE TABLE IF NOT EXISTS attempt_start_identities (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    session TEXT
) STRICT
"""


def mark(db: sqlite3.Connection, attempt: str, harness: str) -> None:
    db.execute(IDENTITIES)
    db.execute(
        "INSERT INTO attempt_start_identities VALUES (?,?)",
        (attempt, None if harness == "codex" else str(UUID(attempt))),
    )


def signature(launch: PinnedLaunch) -> str:
    return json.dumps((launch.key, launch.processes), separators=(",", ":"))


def session_for(db: sqlite3.Connection, attempt: str, launch: PinnedLaunch) -> str | None:
    if not exists(db, "attempt_start_identities"):
        raise ValueError("the launcher did not record failed-start retirement support")
    row = db.execute(
        "SELECT i.session,r.session,s.agent,s.harness,s.token,r.failure FROM attempt_start_identities i "
        "JOIN attempt_starts s USING(attempt_id) JOIN attempt_readiness r USING(attempt_id) "
        "WHERE i.attempt_id=? AND r.failure IS NOT NULL",
        (attempt,),
    ).fetchone()
    if row is None:
        raise ValueError("the launch has no failed-start retirement identity")
    assigned, joined, agent, harness, marker, failure = row
    if not isinstance(failure, str) or not failure.strip():
        raise ValueError("invalid dispatch readiness failure")
    if (
        launch.key[:2] != (agent, harness)
        or marker != (attempt[:8] if harness == "codex" else attempt)
        or (harness == "codex" and launch.key[2] != marker)
    ):
        raise ValueError("failed startup has a different launch marker")
    if harness == "codex":
        if assigned is not None:
            raise ValueError("the Codex launcher cannot assign an original thread")
        session = joined
    else:
        if assigned != str(UUID(attempt)):
            raise ValueError("failed startup has a different assigned session")
        if joined is not None and joined != assigned:
            raise ValueError("failed startup has conflicting native identities")
        session = assigned
    if session is None:
        return None
    if not isinstance(session, str) or str(UUID(session)) != session:
        raise ValueError("failed startup lacks a verified original native session")
    return session
