import sqlite3
import time

from slimemold.spores.attempt_finish import Task
from slimemold.spores.dispatch import table_exists

TABLES = {"diagnosed": "attempt_origin_diagnoses", "merged": "attempt_origin_merges"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS {table} (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    lead TEXT NOT NULL, evidence TEXT NOT NULL, accepted_at INTEGER NOT NULL
) STRICT
"""


def prior_acceptance(db: sqlite3.Connection, task: Task) -> tuple[str, str, int] | None:
    for outcome, table in TABLES.items():
        if not table_exists(db, table):
            continue
        row = db.execute(
            f"SELECT lead,evidence,accepted_at FROM {table} WHERE attempt_id=?",  # noqa: S608
            (task.attempt_id,),
        ).fetchone()
        if row is not None:
            if row[0] != task.lead:
                raise ValueError("stored acceptance belongs to another lead")
            return outcome, row[1], row[2]
    return None


def save_acceptance(db: sqlite3.Connection, task: Task, outcome: str, evidence: str) -> int:
    table = TABLES[outcome]
    db.execute(SCHEMA.format(table=table))
    when = int(time.time())
    db.execute(
        f"INSERT INTO {table} VALUES (?,?,?,?)",  # noqa: S608
        (task.attempt_id, task.lead, evidence, when),
    )
    return when
