import json
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from slimemold.reviews.claims import parse
from slimemold.spores import attempt_opencode, job_links
from slimemold.spores.attempt_drop import lead_writer
from slimemold.spores.attempt_finish import Completion, Diagnosis, PullRequests, Task
from slimemold.spores.attempt_pulls import SCHEMA as PULLS
from slimemold.spores.attempt_pulls import claimed_pulls, closed, exists
from slimemold.spores.dispatch import checked_id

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


def ready_task(db: sqlite3.Connection, attempt: str, lead: str) -> Task:
    return ready_task_session(db, attempt, lead, action="accept")[0]


def ready_task_session(
    db: sqlite3.Connection, attempt: str, lead: str, *, action: str
) -> tuple[Task, str]:
    if job_links.link_for_attempt(db, attempt) is not None:
        raise ValueError(f"job attempts cannot be used with spore {action}")
    if attempt_opencode.stored(db, attempt) is not None:
        row = attempt_opencode.ready_row(db, attempt)
        if row is None:
            raise ValueError("expected a ready dispatch attempt")
    else:
        if not exists(db, "attempt_readiness"):
            raise ValueError("expected a ready dispatch attempt")
        row = db.execute(
            "SELECT r.project,r.task,r.lead,v.session FROM attempts a JOIN requests r USING(receipt) "
            "JOIN attempt_readiness v USING(attempt_id) WHERE a.attempt_id=? AND "
            "v.session IS NOT NULL AND v.delivered=1 AND v.answered=1 AND v.failure IS NULL",
            (attempt,),
        ).fetchone()
        if row is None:
            raise ValueError("expected a ready dispatch attempt")
    project, name, owner, session = row
    if owner != lead:
        raise ValueError(f"only the dispatching lead can {action} this attempt")
    return Task(attempt, project, name, owner), str(session)


def prior_acceptance(db: sqlite3.Connection, task: Task) -> tuple[str, str, int] | None:
    if attempt_opencode.stored(db, task.attempt_id) is not None:
        if not exists(db, attempt_opencode.ACCEPTANCES_TABLE):
            return None
        row = db.execute(
            "SELECT lead,outcome,evidence,accepted_at FROM attempt_opencode_acceptances "
            "WHERE attempt_id=?",
            (task.attempt_id,),
        ).fetchone()
    else:
        if not exists(db, "attempt_acceptances"):
            return None
        row = db.execute(
            "SELECT lead,outcome,evidence,accepted_at FROM attempt_acceptances WHERE attempt_id=?",
            (task.attempt_id,),
        ).fetchone()
    if row is None:
        return None
    if row[0] != task.lead:
        raise ValueError("stored acceptance belongs to another lead")
    return row[1], row[2], row[3]


def save_acceptance(db: sqlite3.Connection, task: Task, outcome: str, evidence: str) -> int:
    when = int(time.time())
    if attempt_opencode.stored(db, task.attempt_id) is not None:
        db.execute(attempt_opencode.ACCEPTANCES_SCHEMA)
        db.execute(PULLS)
        db.execute(attempt_opencode.FREEZE_CLAIMS)
        db.execute(
            "INSERT INTO attempt_opencode_acceptances VALUES (?,?,?,?,?)",
            (task.attempt_id, task.lead, when, outcome, evidence),
        )
        return when
    db.execute(SCHEMA)
    db.execute(PULLS)
    db.execute(FREEZE_CLAIMS)
    db.execute(
        "INSERT INTO attempt_acceptances VALUES (?,?,?,?,?)",
        (task.attempt_id, task.lead, when, outcome, evidence),
    )
    return when


def accept_diagnosis(
    directory: Path, attempt: str, rows: Sequence[Sequence[str]], caller: Callable[[], str]
) -> int:
    checked_id(attempt, "attempt ID")
    evidence = json.dumps(findings(rows, with_sources=True), sort_keys=True)
    with lead_writer(directory, caller) as (db, lead):
        task = ready_task(db, attempt, lead)
        prior = prior_acceptance(db, task)
        if prior is not None:
            outcome, stored, when = prior
            if (outcome, stored) != ("diagnosed", evidence):
                raise ValueError("attempt already has a different acceptance")
            return when
        require_diagnosis(db, task)
        return save_acceptance(db, task, "diagnosed", evidence)


def _accepted_evidence(db: sqlite3.Connection, task: Task, outcome: str) -> str | None:
    table = (
        attempt_opencode.ACCEPTANCES_TABLE
        if attempt_opencode.stored(db, task.attempt_id) is not None
        else "attempt_acceptances"
    )
    if not exists(db, table):
        return None
    row = db.execute(
        f"SELECT c.evidence FROM {table} c JOIN attempts a USING(attempt_id) "  # noqa: S608
        "JOIN requests r USING(receipt) WHERE c.attempt_id=? AND c.lead=r.lead "
        "AND r.lead=? AND r.project=? AND r.task=? AND c.outcome=?",
        (task.attempt_id, task.lead, task.project, task.task, outcome),
    ).fetchone()
    return None if row is None else str(row[0])


def observe_diagnosis(db: sqlite3.Connection, task: Task) -> Completion | None:
    require_diagnosis(db, task)
    encoded = _accepted_evidence(db, task, "diagnosed")
    if encoded is None:
        return None
    return Completion(task, decode_diagnosis(encoded))


def decode_diagnosis(encoded: str) -> Diagnosis:
    evidence = json.loads(encoded, object_pairs_hook=_unique_evidence)
    if not isinstance(evidence, dict) or not all(isinstance(v, list) for v in evidence.values()):
        raise ValueError("invalid diagnosis acceptance")
    checked = findings([[k, *v] for k, v in evidence.items()], with_sources=True)
    return Diagnosis(frozenset(checked), {k: v[0] for k, v in checked.items()})


def merge_report(rows: Sequence[Sequence[str]]) -> dict[str, str]:
    commits: dict[str, str] = {}
    for url, oid in rows:
        slug, number = parse(url)
        canonical = f"https://github.com/{slug.lower()}/pull/{number}"
        if canonical in commits:
            raise ValueError(f"{canonical}: duplicate pull request")
        if not isinstance(oid, str) or not re.fullmatch(r"[a-f0-9]{40}", oid) or oid == "0" * 40:
            raise ValueError(f"{canonical}: expected a full lower-case merge commit SHA")
        commits[canonical] = oid
    if not commits:
        raise ValueError("expected at least one merged pull request")
    return commits


def _unique_evidence(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate keys in stored evidence")
    return result


def observe_merged_acceptance(db: sqlite3.Connection, task: Task) -> Completion | None:
    if reason := closed(db, task):
        raise ValueError(f"this attempt {reason}")
    encoded = _accepted_evidence(db, task, "merged")
    if encoded is None:
        return None
    return merged_completion(db, task, encoded)


def merged_completion(db: sqlite3.Connection, task: Task, encoded: str) -> Completion:
    try:
        evidence = json.loads(encoded, object_pairs_hook=_unique_evidence)
    except (ValueError, RecursionError):
        raise ValueError("invalid merged acceptance") from None
    if not isinstance(evidence, dict):
        raise TypeError("invalid merged acceptance")
    commits = merge_report(tuple(evidence.items()))
    if commits.keys() != evidence.keys():
        raise ValueError("merged acceptance must use canonical pull request URLs")
    claimed = claimed_pulls(db, task)
    if claimed != commits.keys():
        raise ValueError("merged acceptance must match the attempt's current claimed pull requests")
    return Completion(task, PullRequests(claimed, commits))
