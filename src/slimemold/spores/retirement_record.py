import sqlite3

from slimemold.spores.dispatch import table_exists

TABLES = {
    "codex": "attempt_retirements",
    "pi": "attempt_pi_retirements",
    "claude": "attempt_claude_retirements",
}

ORIGIN_TABLE = "attempt_antigravity_retirements"
OPENCODE_TABLE = "attempt_opencode_retirements"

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

ORIGIN_SCHEMA = SCHEMA.replace(
    "REFERENCES attempt_readiness", "REFERENCES attempt_origin_starts"
).replace("session TEXT NOT NULL", "session TEXT")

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


def _requested(db: sqlite3.Connection, attempt: str, *, include_failed: bool) -> bool:
    tables = (
        ("attempt_failed_start_retirements", "attempt_unpinned_retirements", ORIGIN_TABLE)
        if include_failed
        else (ORIGIN_TABLE,)
    )
    for table in tables:
        if (
            table_exists(db, table)
            and db.execute(
                f"SELECT 1 FROM {table} WHERE attempt_id=?",  # noqa: S608
                (attempt,),
            ).fetchone()
        ):
            return True
    if table_exists(db, OPENCODE_TABLE):
        query = (
            f"SELECT 1 FROM {OPENCODE_TABLE} WHERE attempt_id=?"  # noqa: S608
            if include_failed
            else f"SELECT 1 FROM {OPENCODE_TABLE} WHERE attempt_id=? AND failed=0"  # noqa: S608
        )
        if db.execute(query, (attempt,)).fetchone():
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


def requested(db: sqlite3.Connection, attempt: str) -> bool:
    return _requested(db, attempt, include_failed=True)


def requested_non_failed(db: sqlite3.Connection, attempt: str) -> bool:
    return _requested(db, attempt, include_failed=False)


def require_not_retired(db: sqlite3.Connection, attempt: str) -> None:
    if requested(db, attempt):
        raise ValueError(REFUSAL)
