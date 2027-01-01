import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

from slimemold.spores import attempt_origin, attempt_origin_exchange
from slimemold.spores.accept_merges import Store
from slimemold.spores.attempt_accept import (
    decode_diagnosis,
    findings,
    merge_report,
    merged_completion,
    require_diagnosis,
)
from slimemold.spores.attempt_drop import SCHEMA as DROPS
from slimemold.spores.attempt_drop import read_drop
from slimemold.spores.attempt_finish import (
    Completion,
    FinishReport,
    Task,
    encode_report,
    origin_finish_receipt,
    verify_evidence,
)
from slimemold.spores.attempt_origin_acceptance import prior_acceptance, save_acceptance
from slimemold.spores.attempt_origin_exchange import ObservedReport, Ready, ReplyState, State
from slimemold.spores.attempt_pulls import DROPPED, closed
from slimemold.spores.dispatch import checked_id, transaction

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_origin_finish_exchanges (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    challenge TEXT NOT NULL UNIQUE,
    previous_challenge TEXT,
    body TEXT NOT NULL,
    deadline INTEGER NOT NULL,
    message_id TEXT UNIQUE,
    pin TEXT NOT NULL CHECK (pin IN ('unknown','present','missing')),
    failure TEXT,
    path TEXT, device INTEGER, inode INTEGER, length INTEGER, digest TEXT,
    report TEXT, report_length INTEGER, report_digest TEXT, rejection TEXT,
    receipt TEXT UNIQUE,
    CHECK ((report IS NULL) = (report_length IS NULL) AND (report IS NULL) = (report_digest IS NULL)),
    CHECK (report IS NULL OR (message_id IS NOT NULL AND pin='present' AND failure IS NULL)),
    CHECK (receipt IS NULL OR (report IS NOT NULL AND rejection IS NULL))
) STRICT
"""
FREEZE_DROPS = """
CREATE TRIGGER IF NOT EXISTS freeze_origin_finish_drops BEFORE INSERT ON attempt_drops
WHEN EXISTS (
    SELECT 1 FROM attempt_origin_finish_exchanges
    WHERE attempt_id=NEW.attempt_id AND receipt IS NOT NULL
)
BEGIN
    SELECT RAISE(ABORT, 'attempt has already finished');
END
"""


def accept_diagnosis(
    directory: Path, attempt: str, rows: Sequence[Sequence[str]], lead: str
) -> int:
    checked_id(attempt, "attempt ID")
    evidence = json.dumps(findings(rows, with_sources=True), sort_keys=True)
    with transaction(directory, initialize=False) as db:
        task = attempt_origin_exchange.ready(db, attempt, lead, "finish").task
        prior = prior_acceptance(db, task)
        if prior is not None:
            if prior[:2] != ("diagnosed", evidence):
                raise ValueError("attempt already has a different acceptance")
            return prior[2]
        if origin_finish_receipt(db, attempt) is not None:
            raise ValueError("attempt has already finished")
        require_diagnosis(db, task)
        return save_acceptance(db, task, "diagnosed", evidence)


def accepting(db: sqlite3.Connection, attempt: str, lead: str) -> Task:
    return attempt_origin_exchange.ready(db, attempt, lead, "accept").task


MERGES = Store(accepting, prior_acceptance, save_acceptance)


def _require_open_for_finish(db: sqlite3.Connection, task: Task) -> None:
    reason = closed(db, task)
    if reason is None:
        return
    if reason == DROPPED:
        raise ValueError(
            f"this attempt {reason}; end the worker with slimemold spore retire {task.attempt_id}"
        )
    raise ValueError(f"this attempt {reason}")


def completion(db: sqlite3.Connection, task: Task, outcome: str) -> Completion | None:
    if outcome == "dropped":
        return read_drop(db, task)
    _require_open_for_finish(db, task)
    if outcome != "merged":
        require_diagnosis(db, task)
    accepted = prior_acceptance(db, task)
    if accepted is None or accepted[0] != outcome:
        return None
    if outcome == "merged":
        return merged_completion(db, task, accepted[1])
    return Completion(task, decode_diagnosis(accepted[1]))


def decode_report(text: str) -> FinishReport:
    raw = json.loads(text, object_pairs_hook=attempt_origin.unique_fields)
    if not isinstance(raw, dict) or raw.keys() != {"outcome", "summary", "evidence"}:
        raise ValueError("invalid native finish report fields")
    outcome, summary, evidence = raw["outcome"], raw["summary"], raw["evidence"]
    if (
        outcome not in ("diagnosed", "merged", "dropped")
        or not isinstance(summary, str)
        or not isinstance(evidence, dict)
    ):
        raise ValueError("invalid native finish report fields")
    if outcome == "merged":
        evidence = merge_report(tuple(evidence.items()))
    return FinishReport(outcome, summary, evidence)


@dataclass(frozen=True)
class Result:
    state: ReplyState | Literal["finished"]
    detail: str
    receipt: str | None = None
    report: FinishReport | None = None
    challenge: str | None = None


def finished(receipt: str) -> Result:
    return Result("finished", "original worker report and lead evidence verified", receipt)


def resolve_report(db: sqlite3.Connection, task: Task, report: FinishReport) -> Result:
    table = FinishController.table
    try:
        observed = completion(db, task, report.outcome)
        if observed is None:
            return Result(
                "waiting", "missing completion evidence for this task attempt", report=report
            )
        verify_evidence(task, report, observed)
    except ValueError as exc:
        attempt_origin_exchange.reject_report(db, table, task, str(exc))
        return Result("failed", str(exc), report=report)
    receipt = uuid4().hex
    db.execute(
        f"UPDATE {table} SET receipt=? WHERE attempt_id=?",  # noqa: S608
        (receipt, task.attempt_id),
    )
    db.execute(DROPS)
    db.execute(FREEZE_DROPS)
    return finished(receipt)


class FinishController(attempt_origin_exchange.OriginExchange[Result]):
    action = "finish"
    table = "attempt_origin_finish_exchanges"
    schema = SCHEMA
    settled_column = "receipt"
    replaces_settled = False

    def require_startable(self, db: sqlite3.Connection, original: Ready) -> None:
        pass

    def body(self, original: Ready, challenge: str) -> str:
        attempt = original.task.attempt_id
        return (
            "Finish check. Author your own completion report using "
            "the outcome and evidence from your assigned work. Do not call tools in this reply. "
            f"Return one plain-text line: FINISH_REPORT {attempt} {challenge} "
            "followed by a space and a JSON object with outcome (diagnosed, merged or dropped), "
            "summary (text), and evidence (an object mapping finding IDs to results, or each "
            "merged pull request URL to its full merge commit SHA, or decision to the lead drop ID)."
        )

    def parse(self, payload: str) -> str:
        return encode_report(decode_report(payload))

    def reply(self, state: ReplyState, detail: str, report: str | None) -> Result:
        return Result(state, detail, report=decode_report(report) if report else None)

    def stamped(self, result: Result, challenge: str) -> Result:
        return replace(result, challenge=challenge)

    def succeeded(self, state: State) -> Result:
        return finished(checked_id(state.settled, "finish receipt"))

    def staged(self, db: sqlite3.Connection, state: State, observed: ObservedReport) -> Result:
        return resolve_report(db, state.ready.task, decode_report(observed.encoded))

    def resolve(self, state: State, deadline: int) -> Result:
        if state.report is None:
            raise ValueError("no finish report is staged")
        report = decode_report(state.report)
        with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
            current = self._current(db, state)
            if (
                current.settled is not None
                and current.exchange.challenge == state.exchange.challenge
            ):
                return self.succeeded(current)
            if current != state or self.clock() >= deadline:
                return Result("waiting", "finish exchange changed or recheck expired; retry")
            return resolve_report(db, current.ready.task, report)
