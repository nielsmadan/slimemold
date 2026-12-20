import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_retirements (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    session TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    queued_at INTEGER,
    exited_at INTEGER
) STRICT
"""

REFUSAL = "this attempt has a retirement request"


def requested(db: sqlite3.Connection, attempt: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempt_retirements'"
        ).fetchone()
        is not None
        and db.execute(
            "SELECT 1 FROM attempt_retirements WHERE attempt_id=?", (attempt,)
        ).fetchone()
        is not None
    )


def require_not_retired(db: sqlite3.Connection, attempt: str) -> None:
    if requested(db, attempt):
        raise ValueError(REFUSAL)
