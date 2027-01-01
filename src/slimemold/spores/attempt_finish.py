import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from slimemold.reviews.claims import parse
from slimemold.runtime.events import printable
from slimemold.runtime.self_exit import ancestors, processes
from slimemold.spores import attempt_opencode, job_links
from slimemold.spores.attempt_members import PinnedLaunch, stored
from slimemold.spores.attempt_readiness import Call, verify_caller_session, verify_process_caller
from slimemold.spores.dispatch import checked_id, table_exists, transaction
from slimemold.spores.retirement_record import require_not_retired

TEXT_CHARS = 500
MISMATCH = "report does not match the task's completion evidence"


def _shown(value: object) -> str:
    return "nothing" if value is None else f"'{printable(value)[:TEXT_CHARS]}'"


def _named(text: object) -> str:
    return printable(text)[:TEXT_CHARS]


def mismatch_text(
    accepted_outcome: str,
    reported_outcome: str,
    accepted: Mapping[str, str | None],
    reported: Mapping[str, str | None],
) -> str:
    parts: list[str] = []
    if accepted_outcome != reported_outcome:
        parts.append(
            f"outcome: accepted {_shown(accepted_outcome)}, reported {_shown(reported_outcome)}"
        )
    parts.extend(
        f"{_named(key)}: accepted {_shown(value)}, reported nothing"
        for key, value in accepted.items()
        if key not in reported
    )
    parts.extend(
        f"{_named(key)}: accepted nothing, reported {_shown(value)}"
        for key, value in reported.items()
        if key not in accepted
    )
    parts.extend(
        f"{_named(key)}: accepted {_shown(value)}, reported {_shown(reported[key])}"
        for key, value in accepted.items()
        if key in reported and reported[key] != value
    )
    return MISMATCH if not parts else f"{MISMATCH}: {'; '.join(parts)}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_finishes (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id),
    receipt TEXT NOT NULL UNIQUE, report TEXT NOT NULL
) STRICT
"""


@dataclass(frozen=True)
class Task:
    attempt_id: str
    project: str
    task: str
    lead: str


@dataclass(frozen=True)
class FinishReport:
    outcome: str
    summary: str
    evidence: Mapping[str, str]


@dataclass(frozen=True)
class PullRequests:
    required: frozenset[str]
    merge_commits: Mapping[str, str | None]


@dataclass(frozen=True)
class Diagnosis:
    required: frozenset[str]
    findings: Mapping[str, str | None]


@dataclass(frozen=True)
class Dropped:
    lead: str
    decision: str


@dataclass(frozen=True)
class Completion:
    task: Task
    evidence: PullRequests | Diagnosis | Dropped


def verify_evidence(task: Task, report: FinishReport, observed: Completion | None) -> None:
    if observed is None or observed.task != task:
        raise ValueError("missing completion evidence for this task attempt")
    evidence = observed.evidence
    expected: Mapping[str, str | None]
    if isinstance(evidence, PullRequests):
        outcome, expected = "merged", dict(evidence.merge_commits)
        for url, oid in expected.items():
            parse(url)
            if not isinstance(oid, str) or not re.fullmatch(r"[a-f0-9]{40}", oid):
                raise ValueError("task pull request has no verified merge commit")
    elif isinstance(evidence, Diagnosis):
        outcome, expected = "diagnosed", dict(evidence.findings)
    elif isinstance(evidence, Dropped) and evidence.lead == task.lead:
        outcome, expected = "dropped", {"decision": evidence.decision}
    else:
        raise ValueError("missing drop decision from the task lead")
    if isinstance(evidence, (PullRequests, Diagnosis)) and evidence.required != expected.keys():
        raise ValueError("incomplete observations for the task's required evidence")
    if not expected or report.outcome != outcome or report.evidence != expected:
        raise ValueError(mismatch_text(outcome, report.outcome, expected, report.evidence))


def encode_report(report: FinishReport) -> str:
    fields = (report.summary, *report.evidence.keys(), *report.evidence.values())
    if not all(isinstance(s, str) and s.strip() and "\0" not in s for s in fields):
        raise ValueError("finish report requires text and nonempty evidence fields")
    return json.dumps(
        {"outcome": report.outcome, "summary": report.summary, "evidence": report.evidence},
        sort_keys=True,
    )


def origin_finish_receipt(db: sqlite3.Connection, attempt: str) -> str | None:
    if not table_exists(db, "attempt_origin_finish_exchanges"):
        return None
    row = db.execute(
        "SELECT receipt FROM attempt_origin_finish_exchanges WHERE attempt_id=?", (attempt,)
    ).fetchone()
    return checked_id(row[0], "finish receipt") if row is not None and row[0] is not None else None


def origin_finish_attempt(db: sqlite3.Connection, receipt: str) -> str | None:
    checked_id(receipt, "finish receipt")
    if not table_exists(db, "attempt_origin_finish_exchanges"):
        return None
    row = db.execute(
        "SELECT attempt_id FROM attempt_origin_finish_exchanges WHERE receipt=?", (receipt,)
    ).fetchone()
    if row is None:
        return None
    if (
        table_exists(db, "attempt_finishes")
        and db.execute("SELECT 1 FROM attempt_finishes WHERE receipt=?", (receipt,)).fetchone()
    ) or attempt_opencode.finish_attempt_for_receipt(db, receipt) is not None:
        raise ValueError("finish receipt identifies more than one attempt")
    return checked_id(row[0], "attempt ID")


def ready_caller(directory: Path) -> tuple[Task, str, PinnedLaunch]:
    table = processes()
    chain = ancestors(os.getpid(), table)
    encoded_chain = json.dumps(chain)
    with transaction(directory, initialize=False) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        owners: list[tuple[Task, str]] = []
        if {"attempt_readiness", "attempt_processes", "attempt_launches"} <= tables:
            rows = db.execute(
                "SELECT a.attempt_id, q.project, q.task, q.lead, r.session, p.pid, p.started_at "
                "FROM attempts a JOIN requests q USING(receipt) JOIN attempt_readiness r USING(attempt_id) "
                "JOIN attempt_processes p USING(attempt_id) WHERE r.delivered=1 AND r.answered=1 "
                "AND r.failure IS NULL AND r.session IS NOT NULL AND "
                "((p.role='pi' AND p.part='owner') OR (p.role IN ('codex-server','claude') AND p.part='child')) "
                "AND p.pid IN (SELECT value FROM json_each(?))",
                (encoded_chain,),
            )
            owners.extend(
                (Task(a, project, name, lead), sid)
                for a, project, name, lead, sid, pid, stamp in rows
                if table[pid].start.timestamp() == stamp
            )
        if "attempt_opencode" in tables:
            oc_rows = db.execute(
                "SELECT a.attempt_id, q.project, q.task, q.lead, r.session, r.pid, r.started_at "
                "FROM attempts a JOIN requests q USING(receipt) JOIN attempt_opencode r USING(attempt_id) "
                "WHERE r.delivered=1 AND r.answered=1 AND r.failure IS NULL AND r.session IS NOT NULL "
                "AND r.pid IS NOT NULL AND r.pid IN (SELECT value FROM json_each(?))",
                (encoded_chain,),
            )
            owners.extend(
                (Task(a, project, name, lead), sid)
                for a, project, name, lead, sid, pid, stamp in oc_rows
                if table[pid].start.timestamp() == stamp
            )
        if not (
            {"attempt_readiness", "attempt_processes", "attempt_launches"} <= tables
            or "attempt_opencode" in tables
        ):
            raise ValueError("caller does not own a ready dispatch attempt")
        if len(owners) != 1:
            raise ValueError("caller does not own exactly one ready dispatch attempt")
        task, session = owners[0]
        launch = stored(db, task.attempt_id)
        if launch is None:
            raise ValueError("ready attempt has no pinned launch")
        return task, session, launch


@contextmanager
def finish_writer(
    directory: Path, task: Task, session: str, launch: PinnedLaunch, call: Call
) -> Iterator[sqlite3.Connection]:
    expires = time.monotonic() + 5
    with ExitStack() as stack:
        while True:
            verify_caller_session(call, launch, task.attempt_id, session)
            try:
                db = stack.enter_context(
                    transaction(directory, initialize=False, timeout=0, exclusive=True)
                )
                break
            except sqlite3.OperationalError as exc:
                remaining = expires - time.monotonic()
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or remaining <= 0:
                    raise
                # Acquire the commit lock before trusting a fresh session observation.
                with transaction(directory, initialize=False, timeout=remaining, exclusive=True):
                    pass
        verify_process_caller(launch, phase="finish")
        yield db


def prior_receipt(db: sqlite3.Connection, attempt: str, encoded: str) -> str | None:
    table = (
        attempt_opencode.FINISHES_TABLE
        if attempt_opencode.stored(db, attempt) is not None
        else "attempt_finishes"
    )
    if not table_exists(db, table):
        return None
    row = db.execute(
        f"SELECT report, receipt FROM {table} WHERE attempt_id=?",  # noqa: S608
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    if row[0] != encoded:
        raise ValueError("attempt already has a different finish report")
    return checked_id(row[1], "finish receipt")


@dataclass(frozen=True)
class StoredObservation:
    read: Callable[[sqlite3.Connection, Task], Completion | None]


def record_report(
    db: sqlite3.Connection,
    task: Task,
    report: FinishReport,
    observed: Completion | None,
    encoded: str,
) -> str:
    require_not_retired(db, task.attempt_id)
    verify_evidence(task, report, observed)
    receipt = uuid4().hex
    if attempt_opencode.stored(db, task.attempt_id) is not None:
        db.execute(attempt_opencode.FINISHES_SCHEMA)
        db.execute(attempt_opencode.DROPS_SCHEMA)
        db.execute(attempt_opencode.FREEZE_DROPS)
        db.execute(
            "INSERT INTO attempt_opencode_finishes(attempt_id, receipt, report) VALUES(?,?,?)",
            (task.attempt_id, receipt, encoded),
        )
        return receipt
    db.execute(SCHEMA)
    db.execute(
        "INSERT INTO attempt_finishes(attempt_id, receipt, report) VALUES(?,?,?)",
        (task.attempt_id, receipt, encoded),
    )
    return receipt


def finish_attempt(
    directory: Path,
    report: FinishReport,
    call: Call,
    observe: Callable[[Task], Completion | None] | StoredObservation,
) -> str:
    task, session, launch = ready_caller(directory)
    with transaction(directory, initialize=False, read_only=True) as db:
        if job_links.link_for_attempt(db, task.attempt_id) is not None:
            raise ValueError("job attempts must finish with slimemold job finish")
    report = FinishReport(report.outcome, report.summary, dict(report.evidence))
    encoded = encode_report(report)
    with finish_writer(directory, task, session, launch, call) as db:
        if receipt := prior_receipt(db, task.attempt_id, encoded):
            return receipt
        require_not_retired(db, task.attempt_id)
        if isinstance(observe, StoredObservation):
            return record_report(db, task, report, observe.read(db, task), encoded)
    evidence = observe(task)
    with finish_writer(directory, task, session, launch, call) as db:
        if receipt := prior_receipt(db, task.attempt_id, encoded):
            return receipt
        return record_report(db, task, report, evidence, encoded)
