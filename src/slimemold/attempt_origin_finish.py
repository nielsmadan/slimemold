import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

from slimemold import agy_transcript, attempt_origin
from slimemold.agy_transcript import Cursor
from slimemold.attempt_accept import decode_diagnosis, findings, require_diagnosis
from slimemold.attempt_drop import SCHEMA as DROPS
from slimemold.attempt_drop import read_drop
from slimemold.attempt_finish import (
    Completion,
    FinishReport,
    Task,
    encode_report,
    origin_finish_receipt,
    verify_evidence,
)
from slimemold.attempt_observed import Call, Controller, observed_receipt, send_command
from slimemold.attempt_receipt import Exchange, Failure, JoinMismatch, Pin
from slimemold.dispatch import checked_id, table_exists, transaction
from slimemold.retirement_record import require_not_retired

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
DIAGNOSES = """
CREATE TABLE IF NOT EXISTS attempt_origin_diagnoses (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    lead TEXT NOT NULL, evidence TEXT NOT NULL, accepted_at INTEGER NOT NULL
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
FINISH_SECONDS = 60
RECHECK_SECONDS = 8
MAX_REPORT_BYTES = 16 * 1024


@dataclass(frozen=True)
class Ready:
    task: Task
    origin: attempt_origin.OriginStart
    cursor: Cursor


def ready(db: sqlite3.Connection, attempt: str, lead: str) -> Ready:
    origin = attempt_origin.stored(db, attempt)
    if (
        origin is None
        or origin.key != (f"spore-{attempt}", "antigravity", attempt)
        or origin.failure is not None
        or origin.session is None
        or origin.process is None
        or not all(
            table_exists(db, name)
            for name in ("attempt_receipt_exchanges", "attempt_answer_cursors")
        )
    ):
        raise ValueError("finish requires verified original-conversation readiness")
    row = db.execute(
        "SELECT q.project,q.task,q.lead,c.path,c.device,c.inode,c.length,c.digest "
        "FROM attempts a JOIN requests q USING(receipt) "
        "JOIN attempt_receipt_exchanges e USING(attempt_id) "
        "JOIN attempt_answer_cursors c USING(attempt_id) "
        "WHERE a.attempt_id=? AND e.delivered=1 AND e.answered=1 AND e.failure IS NULL "
        "AND c.path IS NOT NULL AND c.device IS NOT NULL AND c.inode IS NOT NULL "
        "AND c.length>0 AND c.digest IS NOT NULL",
        (attempt,),
    ).fetchone()
    mixed = (
        table_exists(db, "attempt_readiness")
        and db.execute("SELECT 1 FROM attempt_readiness WHERE attempt_id=?", (attempt,)).fetchone()
        is not None
    )
    if row is None or mixed:
        raise ValueError("finish requires verified original-conversation readiness")
    project, task, owner, path, device, inode, length, digest = row
    if lead != owner:
        raise ValueError("only the dispatching lead can control this finish exchange")
    return Ready(
        Task(attempt, project, task, owner),
        origin,
        Cursor(Path(path), device, inode, length, digest),
    )


def accept_diagnosis(
    directory: Path, attempt: str, rows: Sequence[Sequence[str]], lead: str
) -> int:
    checked_id(attempt, "attempt ID")
    evidence = json.dumps(findings(rows, with_sources=True), sort_keys=True)
    with transaction(directory, initialize=False) as db:
        task = ready(db, attempt, lead).task
        db.execute(DIAGNOSES)
        prior = db.execute(
            "SELECT lead,evidence,accepted_at FROM attempt_origin_diagnoses WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
        if prior is not None:
            if prior[:2] != (task.lead, evidence):
                raise ValueError("attempt already has a different acceptance")
            return int(prior[2])
        if origin_finish_receipt(db, attempt) is not None:
            raise ValueError("attempt has already finished")
        require_diagnosis(db, task)
        when = int(time.time())
        db.execute(
            "INSERT INTO attempt_origin_diagnoses VALUES (?,?,?,?)", (attempt, lead, evidence, when)
        )
        return when


def completion(db: sqlite3.Connection, task: Task, outcome: str) -> Completion | None:
    if outcome == "dropped":
        return read_drop(db, task)
    require_diagnosis(db, task)
    if not table_exists(db, "attempt_origin_diagnoses"):
        return None
    row = db.execute(
        "SELECT evidence FROM attempt_origin_diagnoses WHERE attempt_id=? AND lead=?",
        (task.attempt_id, task.lead),
    ).fetchone()
    return Completion(task, decode_diagnosis(row[0])) if row is not None else None


@dataclass(frozen=True)
class State:
    ready: Ready
    exchange: Exchange
    body: str
    deadline: int
    cursor: Cursor | None = None
    report: str | None = None
    proof: Cursor | None = None
    rejection: str | None = None
    receipt: str | None = None
    previous_challenge: str | None = None

    @property
    def key(self) -> str:
        return f"finish-{self.ready.task.attempt_id}-{self.exchange.challenge}"


def saved(db: sqlite3.Connection, original: Ready) -> State | None:
    if not table_exists(db, "attempt_origin_finish_exchanges"):
        return None
    row = db.execute(
        "SELECT challenge,message_id,pin,failure,body,deadline,path,device,inode,length,digest,"
        "report,report_length,report_digest,rejection,receipt,previous_challenge "
        "FROM attempt_origin_finish_exchanges WHERE attempt_id=?",
        (original.task.attempt_id,),
    ).fetchone()
    if row is None:
        return None
    (
        challenge,
        mid,
        pin,
        failure,
        body,
        deadline,
        path,
        device,
        inode,
        length,
        digest,
        report,
        report_length,
        report_digest,
        rejection,
        receipt,
        previous_challenge,
    ) = row
    return State(
        original,
        Exchange(challenge, mid, Pin(pin), failure=Failure(failure) if failure else None),
        body,
        deadline,
        Cursor(Path(path), device, inode, length, digest) if path is not None else None,
        report,
        Cursor(Path(path), device, inode, report_length, report_digest)
        if report is not None
        else None,
        rejection,
        checked_id(receipt, "finish receipt") if receipt is not None else None,
        previous_challenge,
    )


def start(
    db: sqlite3.Connection, original: Ready, now: float, *, previous: str | None = None
) -> State:
    attempt = original.task.attempt_id
    challenge = uuid4().hex
    body = (
        f"Finish check for {original.origin.key[0]}. Author your own completion report using the "
        "outcome and evidence from your assigned work. Do not call tools in this reply. "
        f"Return one plain-text line: FINISH_REPORT {attempt} {challenge} "
        "followed by a space and a JSON object with outcome (diagnosed or dropped), summary (text), "
        "and evidence (an object mapping finding IDs to results, or decision to the lead drop ID)."
    )
    deadline = int(now) + FINISH_SECONDS
    db.execute(SCHEMA)
    if previous is not None:
        db.execute("DELETE FROM attempt_origin_finish_exchanges WHERE attempt_id=?", (attempt,))
    db.execute(
        "INSERT INTO attempt_origin_finish_exchanges "
        "(attempt_id,challenge,body,deadline,pin,previous_challenge) VALUES (?,?,?,?,'unknown',?)",
        (attempt, challenge, body, deadline, previous),
    )
    return State(original, Exchange(challenge), body, deadline, previous_challenge=previous)


def parse_report(state: State, text: str) -> FinishReport:
    attempt = state.ready.task.attempt_id
    header = f"FINISH_REPORT {attempt} {state.exchange.challenge} "
    if not text.startswith(header) or "\n" in text or "\r" in text:
        raise ValueError("native reply is not a finish report for this challenge")
    if len(text.encode("utf-8")) > MAX_REPORT_BYTES:
        raise ValueError("native finish report is too large")
    return decode_report(text[len(header) :])


def decode_report(text: str) -> FinishReport:
    raw = json.loads(text, object_pairs_hook=attempt_origin.unique_fields)
    if not isinstance(raw, dict) or raw.keys() != {"outcome", "summary", "evidence"}:
        raise ValueError("invalid native finish report fields")
    outcome, summary, evidence = raw["outcome"], raw["summary"], raw["evidence"]
    if outcome == "merged":
        raise ValueError("origin merged finish is blocked: no verified origin claim path")
    if (
        outcome not in ("diagnosed", "dropped")
        or not isinstance(summary, str)
        or not isinstance(evidence, dict)
    ):
        raise ValueError("invalid native finish report fields")
    return FinishReport(outcome, summary, evidence)


@dataclass(frozen=True)
class Result:
    state: Literal["waiting", "finished", "failed"]
    detail: str
    receipt: str | None = None
    report: FinishReport | None = None
    challenge: str | None = None


def finished(receipt: str) -> Result:
    return Result("finished", "original worker report and lead evidence verified", receipt)


def save_exchange(db: sqlite3.Connection, state: State, exchange: Exchange, cursor: Cursor) -> None:
    db.execute(
        "UPDATE attempt_origin_finish_exchanges SET message_id=?,pin=?,failure=?,"
        "path=?,device=?,inode=?,length=?,digest=? WHERE attempt_id=?",
        (
            exchange.message_id,
            exchange.pin,
            exchange.failure,
            str(cursor.path),
            cursor.device,
            cursor.inode,
            cursor.length,
            cursor.digest,
            state.ready.task.attempt_id,
        ),
    )


def reject_report(db: sqlite3.Connection, task: Task, detail: str) -> None:
    db.execute(
        "UPDATE attempt_origin_finish_exchanges SET rejection=? WHERE attempt_id=?",
        (detail, task.attempt_id),
    )


def resolve_report(db: sqlite3.Connection, task: Task, report: FinishReport) -> Result:
    try:
        observed = completion(db, task, report.outcome)
        if observed is None:
            return Result(
                "waiting", "missing completion evidence for this task attempt", report=report
            )
        verify_evidence(task, report, observed)
    except ValueError as exc:
        reject_report(db, task, str(exc))
        return Result("failed", str(exc), report=report)
    receipt = uuid4().hex
    db.execute(
        "UPDATE attempt_origin_finish_exchanges SET receipt=? WHERE attempt_id=?",
        (receipt, task.attempt_id),
    )
    db.execute(DROPS)
    db.execute(FREEZE_DROPS)
    return finished(receipt)


@dataclass(frozen=True)
class ObservedReport:
    report: FinishReport
    encoded: str
    proof: Cursor


def stage_report(db: sqlite3.Connection, task: Task, observed: ObservedReport) -> Result:
    db.execute(
        "UPDATE attempt_origin_finish_exchanges SET report=?,report_length=?,report_digest=? "
        "WHERE attempt_id=?",
        (observed.encoded, observed.proof.length, observed.proof.digest, task.attempt_id),
    )
    return resolve_report(db, task, observed.report)


@dataclass(frozen=True)
class FinishController:
    directory: Path
    app_home: Path
    call: Call
    clock: Callable[[], float] = time.time

    def _current(self, db: sqlite3.Connection, before: State) -> State:
        task = before.ready.task
        original = ready(db, task.attempt_id, task.lead)
        current = saved(db, original)
        if current is None or original != before.ready:
            raise ValueError("original finish state changed during observation")
        require_not_retired(db, task.attempt_id)
        return current

    def _commit(
        self,
        before: State,
        exchange: Exchange,
        cursor: Cursor,
        observed: ObservedReport | None = None,
    ) -> Result:
        with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
            current = self._current(db, before)
            if current.exchange.challenge != before.exchange.challenge:
                return Result("waiting", "finish challenge was replaced; retry")
            if (
                observed is not None
                and current.report is not None
                and current.report != observed.encoded
            ):
                raise ValueError("attempt already has a different finish report")
            if current.receipt is not None:
                return finished(current.receipt)
            if current != before:
                return Result("waiting", "finish exchange changed; retry")
            if self.clock() >= current.deadline:
                if before.exchange.message_id is None and exchange.message_id is not None:
                    save_exchange(db, before, exchange, cursor)
                return Result("failed", "finish exchange deadline expired")
            if exchange != before.exchange:
                save_exchange(db, before, exchange, cursor)
            if observed is not None:
                return stage_report(db, current.ready.task, observed)
            return (
                Result("failed", exchange.failure)
                if exchange.failure is not None
                else Result("waiting", "waiting for the completed original worker report")
            )

    def _reject(self, before: State, detail: str) -> Result:
        with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
            current = self._current(db, before)
            if current != before:
                return Result("waiting", "finish exchange changed; retry")
            reject_report(db, current.ready.task, detail)
            return Result("failed", detail)

    def _begin(self, attempt: str, lead: str, *, retry: str | None) -> State:
        with transaction(self.directory, initialize=False) as db:
            original = ready(db, attempt, lead)
            require_not_retired(db, attempt)
            state = saved(db, original)
            now = self.clock()
            if retry is None:
                return state or start(db, original, now)
            if state is not None and retry == state.previous_challenge:
                return state
            if state is None or state.receipt is not None:
                raise ValueError("retry requires an unfinished existing finish exchange")
            if retry != state.exchange.challenge:
                raise ValueError("finish challenge changed; poll the current exchange")
            if state.exchange.failure is None and state.rejection is None and now < state.deadline:
                raise ValueError("retry requires a failed or expired finish exchange")
            return start(db, original, now, previous=retry)

    def step(self, attempt: str, lead: str, *, retry: str | None = None) -> Result:
        checked_id(attempt, "attempt ID")
        if retry is not None:
            checked_id(retry, "finish challenge")
        state = self._begin(attempt, lead, retry=retry)
        return replace(self._advance(state), challenge=state.exchange.challenge)

    def _advance(self, state: State) -> Result:
        if state.receipt is not None:
            return finished(state.receipt)
        if reason := state.exchange.failure or state.rejection:
            return Result(
                "failed", reason, report=decode_report(state.report) if state.report else None
            )
        deadline = (
            int(self.clock()) + RECHECK_SECONDS if state.proof is not None else state.deadline
        )
        if self.clock() >= deadline:
            return Result("failed", "finish exchange deadline expired")
        origin, session = state.ready.origin, state.ready.origin.session
        if session is None:
            raise ValueError("the original session is unavailable")
        path = agy_transcript.transcript_path(self.app_home, session)
        native = Controller(self.directory, self.app_home, self.call, self.clock)
        try:
            if state.ready.cursor.path != path or not native.bound(
                origin, path, finish_deadline=deadline
            ):
                return Result("waiting", "current original root is not verified")
            return self._observe(native, state, path, session, deadline=deadline)
        except JoinMismatch:
            return Result("waiting", "current original root is not verified")

    def _observe(
        self, native: Controller, state: State, path: Path, session: str, *, deadline: int
    ) -> Result:
        exchange, cursor = state.exchange, state.cursor
        baseline = agy_transcript.snapshot(path)
        if (
            baseline is None
            or baseline.suffix(state.ready.cursor) is None
            or (cursor is not None and baseline.suffix(cursor) is None)
        ):
            return Result("waiting", "original transcript boundary is not verified")
        if state.proof is not None:
            return self._resume(native, state, baseline, deadline)
        if exchange.message_id is None:
            return self._send(native, state, session, baseline)
        if cursor is None:
            raise ValueError("the finish message has no pre-send transcript boundary")
        return self._receive(native, state, path, cursor, exchange.message_id)

    def _resume(
        self, native: Controller, state: State, baseline: agy_transcript.Snapshot, deadline: int
    ) -> Result:
        if state.report is None or state.proof is None or baseline.suffix(state.proof) is None:
            return Result("waiting", "original report prefix is not verified")
        if (
            not native.bound(state.ready.origin, baseline.path, finish_deadline=deadline)
            or agy_transcript.snapshot(baseline.path) != baseline
        ):
            return Result("waiting", "current original root or report changed during observation")
        report = decode_report(state.report)
        with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
            current = self._current(db, state)
            if (
                current.receipt is not None
                and current.exchange.challenge == state.exchange.challenge
            ):
                return finished(current.receipt)
            if current != state or self.clock() >= deadline:
                return Result("waiting", "finish exchange changed or recheck expired; retry")
            return resolve_report(db, current.ready.task, report)

    def _send(
        self, native: Controller, state: State, session: str, baseline: agy_transcript.Snapshot
    ) -> Result:
        exchange, cursor = state.exchange, state.cursor
        if cursor is None:
            cursor = baseline.cursor()
            with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
                if self._current(db, state) != state or self.clock() >= state.deadline:
                    return Result("waiting", "finish exchange changed; retry")
                save_exchange(db, state, exchange, cursor)
            state = replace(state, cursor=cursor)
        receipt = native.request(state.deadline, send_command(state.key, session, state.body))
        fresh = observed_receipt(state.ready.origin, exchange, receipt, key=state.key)
        return self._commit(state, fresh, cursor)

    def _receive(
        self, native: Controller, state: State, path: Path, cursor: Cursor, mid: str
    ) -> Result:
        origin, exchange = state.ready.origin, state.exchange
        receipt = native.request(state.deadline, ("bellhop", "status", mid, "--json"))
        fresh = observed_receipt(origin, exchange, receipt, key=state.key)
        if not fresh.delivered:
            return self._commit(state, fresh, cursor)
        current = agy_transcript.snapshot(path)
        envelope = f"[bellhop {mid} from slimemold] {state.body}"
        text = agy_transcript.completed_reply(
            current.suffix(cursor) if current else None, envelope, bellhop_waiting=True
        )
        if current is None or text is None:
            return self._commit(state, fresh, cursor)
        if (
            not native.bound(origin, path, finish_deadline=state.deadline)
            or agy_transcript.snapshot(path) != current
        ):
            return Result("waiting", "current original root or report changed during observation")
        try:
            report = parse_report(state, text)
            observed = ObservedReport(report, encode_report(report), current.cursor())
        except (ValueError, RecursionError) as exc:
            return self._reject(state, str(exc))
        return self._commit(state, fresh, cursor, observed)
