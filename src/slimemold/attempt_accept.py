import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from slimemold.attempt_drop import lead_writer
from slimemold.attempt_finish import Completion, Diagnosis, Task
from slimemold.attempt_pulls import SCHEMA as PULLS
from slimemold.attempt_pulls import claimed_pulls, closed, exists
from slimemold.dispatch import checked_id

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_acceptances (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id),
    lead TEXT NOT NULL, accepted_at INTEGER NOT NULL,
    outcome TEXT NOT NULL, evidence TEXT NOT NULL
) STRICT
"""


MAX_FINDING_BYTES = 16 * 1024

# Prior versions can write claims to a store that already holds an acceptance.
FREEZE_CLAIMS = """
CREATE TRIGGER IF NOT EXISTS freeze_accepted_claims BEFORE INSERT ON attempt_pulls
WHEN EXISTS (SELECT 1 FROM attempt_acceptances WHERE attempt_id=NEW.attempt_id)
BEGIN
    SELECT RAISE(ABORT, 'the lead already accepted this attempt; it cannot claim another pull request');
END
"""


def findings(rows: Sequence[Sequence[str]], *, with_sources: bool) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    size = 0
    for row in rows:
        if (
            isinstance(row, str)
            or len(row) != (3 if with_sources else 2)
            or not all(
                isinstance(field, str) and field.strip() and "\0" not in field for field in row
            )
        ):
            raise ValueError("each finding needs a nonempty ID, result and any required source")
        size += sum(len(field.encode("utf-8")) for field in row)
        if size > MAX_FINDING_BYTES:
            raise ValueError(f"finding fields exceed {MAX_FINDING_BYTES} UTF-8 bytes")
        key, *values = row
        if key in result:
            raise ValueError(f"duplicate finding ID: {key}")
        result[key] = values
    if not result:
        raise ValueError("expected at least one finding")
    return result


def require_diagnosis(db: sqlite3.Connection, task: Task) -> None:
    if reason := closed(db, task):
        raise ValueError(f"this attempt {reason}")
    if claimed_pulls(db, task):
        raise ValueError("a task with claimed pull requests cannot finish as a diagnosis")


def accept_diagnosis(
    directory: Path, attempt: str, rows: Sequence[Sequence[str]], caller: Callable[[], str]
) -> int:
    checked_id(attempt, "attempt ID")
    evidence = json.dumps(findings(rows, with_sources=True), sort_keys=True)
    with lead_writer(directory, caller) as (db, lead):
        if not exists(db, "attempt_readiness"):
            raise ValueError("expected a ready dispatch attempt")
        row = db.execute(
            "SELECT r.project,r.task,r.lead FROM attempts a JOIN requests r USING(receipt) "
            "JOIN attempt_readiness v USING(attempt_id) WHERE a.attempt_id=? AND "
            "v.session IS NOT NULL AND v.delivered=1 AND v.answered=1 AND v.failure IS NULL",
            (attempt,),
        ).fetchone()
        if row is None:
            raise ValueError("expected a ready dispatch attempt")
        task = Task(attempt, *row)
        if task.lead != lead:
            raise ValueError("only the dispatching lead can accept this attempt")
        db.execute(SCHEMA)
        prior = db.execute(
            "SELECT lead,accepted_at,outcome,evidence FROM attempt_acceptances WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
        if prior is not None:
            if (prior[0], prior[2], prior[3]) != (lead, "diagnosed", evidence):
                raise ValueError("attempt already has a different acceptance")
            return int(prior[1])
        require_diagnosis(db, task)
        db.execute(PULLS)
        db.execute(FREEZE_CLAIMS)
        when = int(time.time())
        db.execute(
            "INSERT INTO attempt_acceptances VALUES (?,?,?,?,?)",
            (attempt, lead, when, "diagnosed", evidence),
        )
        return when


def observe_diagnosis(db: sqlite3.Connection, task: Task) -> Completion | None:
    require_diagnosis(db, task)
    if not exists(db, "attempt_acceptances"):
        return None
    row = db.execute(
        "SELECT c.evidence FROM attempt_acceptances c JOIN attempts a USING(attempt_id) "
        "JOIN requests r USING(receipt) WHERE c.attempt_id=? AND c.lead=r.lead "
        "AND r.lead=? AND r.project=? AND r.task=? AND c.outcome='diagnosed'",
        (task.attempt_id, task.lead, task.project, task.task),
    ).fetchone()
    if row is None:
        return None
    evidence = json.loads(row[0])
    if not isinstance(evidence, dict) or not all(isinstance(v, list) for v in evidence.values()):
        raise ValueError("invalid diagnosis acceptance")
    checked = findings([[k, *v] for k, v in evidence.items()], with_sources=True)
    return Completion(task, Diagnosis(frozenset(checked), {k: v[0] for k, v in checked.items()}))
