import sqlite3

TABLES = {
    "codex": "attempt_retirements",
    "pi": "attempt_pi_retirements",
    "claude": "attempt_claude_retirements",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS {table} (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    session TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    queued_at INTEGER,
    exited_at INTEGER
) STRICT
"""

REFUSAL = "this attempt has a retirement request"


def source(db: sqlite3.Connection) -> str | None:
    placeholders = ", ".join("?" for _ in TABLES)
    present = {
        row[0]
        for row in db.execute(
            f"SELECT name FROM sqlite_schema WHERE type='table' AND name IN ({placeholders})",  # noqa: S608
            tuple(TABLES.values()),
        )
    }
    # Each harness has its own table for compatibility with preceding inventory readers.
    parts = [
        f"SELECT attempt_id,receipt,session,requested_at,queued_at,exited_at,'{harness}' AS harness FROM {table}"  # noqa: S608
        for harness, table in TABLES.items()
        if table in present
    ]
    return "(" + " UNION ALL ".join(parts) + ")" if parts else None


def requested(db: sqlite3.Connection, attempt: str) -> bool:
    if (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='attempt_failed_start_retirements'"
        ).fetchone()
        and db.execute(
            "SELECT 1 FROM attempt_failed_start_retirements WHERE attempt_id=?", (attempt,)
        ).fetchone()
    ):
        return True
    records = source(db)
    return (
        records is not None
        and db.execute(
            f"SELECT 1 FROM {records} WHERE attempt_id=?",  # noqa: S608
            (attempt,),
        ).fetchone()
        is not None
    )


def require_not_retired(db: sqlite3.Connection, attempt: str) -> None:
    if requested(db, attempt):
        raise ValueError(REFUSAL)
