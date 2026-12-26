import sqlite3
from dataclasses import dataclass

from slimemold.spores.dispatch import table_exists

TABLE = "job_run_attempts"
RUNS_TABLE = "job_runs"
_SELECT = (
    "SELECT attempt_id, run_id, receipt, job, try_number, last_result_path, input_path "
    "FROM job_run_attempts"
)


@dataclass(frozen=True)
class JobLink:
    attempt_id: str
    run_id: str
    receipt: str
    job: str
    try_number: int
    last_result_path: str | None = None
    input_path: str | None = None


def _row_to_link(row: tuple[str, str, str, str, int, str | None, str | None]) -> JobLink:
    return JobLink(row[0], row[1], row[2], row[3], row[4], row[5], row[6])


def link_for_attempt(db: sqlite3.Connection, attempt_id: str) -> JobLink | None:
    if not table_exists(db, TABLE):
        return None
    row = db.execute(_SELECT + " WHERE attempt_id = ?", (attempt_id,)).fetchone()
    return _row_to_link(row) if row is not None else None


def link_for_receipt(db: sqlite3.Connection, receipt: str) -> JobLink | None:
    if not table_exists(db, TABLE):
        return None
    row = db.execute(_SELECT + " WHERE receipt = ?", (receipt,)).fetchone()
    return _row_to_link(row) if row is not None else None


def links_for_run(db: sqlite3.Connection, run_id: str) -> list[JobLink]:
    if not table_exists(db, TABLE):
        return []
    rows = db.execute(_SELECT + " WHERE run_id = ? ORDER BY try_number", (run_id,)).fetchall()
    return [_row_to_link(row) for row in rows]


def all_links(db: sqlite3.Connection) -> dict[str, JobLink]:
    if not table_exists(db, TABLE):
        return {}
    rows = db.execute(_SELECT).fetchall()
    return {row[0]: _row_to_link(row) for row in rows}


def links_by_receipt(db: sqlite3.Connection) -> dict[str, JobLink]:
    if not table_exists(db, TABLE):
        return {}
    rows = db.execute(_SELECT).fetchall()
    return {row[2]: _row_to_link(row) for row in rows}


def run_outcomes(db: sqlite3.Connection) -> dict[str, tuple[str, int | None]]:
    if not table_exists(db, RUNS_TABLE):
        return {}
    rows = db.execute("SELECT run_id, state, ended_at FROM job_runs").fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}
