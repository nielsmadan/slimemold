import sqlite3
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar, Literal
from uuid import uuid4

from slimemold.adapters.antigravity import agy_transcript
from slimemold.adapters.antigravity.agy_transcript import Cursor
from slimemold.scheduler.clock_io import JSON, ServiceError
from slimemold.spores import attempt_origin
from slimemold.spores.attempt_finish import Task
from slimemold.spores.attempt_observed import Call, Controller, observed_receipt, send_command
from slimemold.spores.attempt_receipt import Exchange, Failure, JoinMismatch, Pin
from slimemold.spores.dispatch import checked_id, table_exists, transaction
from slimemold.spores.retirement_record import require_not_retired

EXCHANGE_SECONDS = 60
ACTIVITY_SECONDS = 2.0
RECHECK_SECONDS = 8
MAX_REPORT_BYTES = 16 * 1024
ReplyState = Literal["waiting", "failed", "busy"]


@dataclass(frozen=True)
class Ready:
    task: Task
    origin: attempt_origin.OriginStart
    cursor: Cursor


def ready(db: sqlite3.Connection, attempt: str, lead: str, action: str) -> Ready:
    unready = f"{action} requires verified original-conversation readiness"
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
        raise ValueError(unready)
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
        raise ValueError(unready)
    project, task, owner, path, device, inode, length, digest = row
    if lead != owner:
        raise ValueError(f"only the dispatching lead can control this {action} exchange")
    return Ready(
        Task(attempt, project, task, owner),
        origin,
        Cursor(Path(path), device, inode, length, digest),
    )


@dataclass(frozen=True)
class State:
    ready: Ready
    exchange: Exchange
    body: str
    deadline: int
    key: str
    cursor: Cursor | None = None
    report: str | None = None
    proof: Cursor | None = None
    rejection: str | None = None
    settled: str | int | None = None
    previous_challenge: str | None = None


@dataclass(frozen=True)
class ObservedReport:
    encoded: str
    proof: Cursor


def save_exchange(
    db: sqlite3.Connection, table: str, state: State, exchange: Exchange, cursor: Cursor
) -> None:
    db.execute(
        f"UPDATE {table} SET message_id=?,pin=?,failure=?,"  # noqa: S608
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


def reject_report(db: sqlite3.Connection, table: str, task: Task, detail: str) -> None:
    db.execute(
        f"UPDATE {table} SET rejection=? WHERE attempt_id=?",  # noqa: S608
        (detail, task.attempt_id),
    )


@dataclass(frozen=True)
class OriginExchange[R](ABC):
    directory: Path
    app_home: Path
    call: Call
    clock: Callable[[], float] = time.time

    action: ClassVar[str]
    table: ClassVar[str]
    schema: ClassVar[str]
    settled_column: ClassVar[str]
    replaces_settled: ClassVar[bool]

    @abstractmethod
    def body(self, original: Ready, challenge: str) -> str: ...

    @abstractmethod
    def parse(self, payload: str) -> str: ...

    @abstractmethod
    def reply(self, state: ReplyState, detail: str, report: str | None) -> R: ...

    @abstractmethod
    def stamped(self, result: R, challenge: str) -> R: ...

    @abstractmethod
    def succeeded(self, state: State) -> R: ...

    @abstractmethod
    def staged(self, db: sqlite3.Connection, state: State, observed: ObservedReport) -> R: ...

    @abstractmethod
    def resolve(self, state: State, deadline: int) -> R: ...

    @abstractmethod
    def require_startable(self, db: sqlite3.Connection, original: Ready) -> None: ...

    def _waiting(self, detail: str) -> R:
        return self.reply("waiting", detail, None)

    def _expired(self, exchange: Exchange, *, fresh: bool = False) -> R:
        detail = f"{self.action} exchange deadline expired"
        if fresh and exchange.message_id is not None and not exchange.delivered:
            detail = (
                f"{detail}; Bellhop never confirmed the request (message {exchange.message_id})"
            )
        elif not fresh and exchange.message_id is not None:
            detail = f"{detail} (message {exchange.message_id})"
        return self.reply("failed", detail, None)

    def _unconfirmed_waiting(self, exchange: Exchange) -> str:
        detail = "Bellhop has not confirmed the request yet"
        if exchange.message_id is not None:
            return f"{detail} (message {exchange.message_id})"
        return detail

    def _key(self, original: Ready, challenge: str) -> str:
        return f"{self.action}-{original.task.attempt_id}-{challenge}"

    def saved(self, db: sqlite3.Connection, original: Ready) -> State | None:
        if not table_exists(db, self.table):
            return None
        row = db.execute(
            "SELECT challenge,message_id,pin,failure,body,deadline,path,device,inode,length,digest,"  # noqa: S608
            f"report,report_length,report_digest,rejection,{self.settled_column},previous_challenge "
            f"FROM {self.table} WHERE attempt_id=?",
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
            settled,
            previous_challenge,
        ) = row
        return State(
            original,
            Exchange(challenge, mid, Pin(pin), failure=Failure(failure) if failure else None),
            body,
            deadline,
            self._key(original, challenge),
            Cursor(Path(path), device, inode, length, digest) if path is not None else None,
            report,
            Cursor(Path(path), device, inode, report_length, report_digest)
            if report is not None
            else None,
            rejection,
            settled,
            previous_challenge,
        )

    def _start(
        self, db: sqlite3.Connection, original: Ready, now: float, *, previous: str | None = None
    ) -> State:
        attempt = original.task.attempt_id
        challenge = uuid4().hex
        body = self.body(original, challenge)
        deadline = int(now) + EXCHANGE_SECONDS
        db.execute(self.schema)
        if previous is not None:
            db.execute(f"DELETE FROM {self.table} WHERE attempt_id=?", (attempt,))  # noqa: S608
        db.execute(
            f"INSERT INTO {self.table} "  # noqa: S608
            "(attempt_id,challenge,body,deadline,pin,previous_challenge) "
            "VALUES (?,?,?,?,'unknown',?)",
            (attempt, challenge, body, deadline, previous),
        )
        return State(
            original,
            Exchange(challenge),
            body,
            deadline,
            self._key(original, challenge),
            previous_challenge=previous,
        )

    def _current(self, db: sqlite3.Connection, before: State) -> State:
        task = before.ready.task
        original = ready(db, task.attempt_id, task.lead, self.action)
        current = self.saved(db, original)
        if current is None or original != before.ready:
            raise ValueError(f"original {self.action} state changed during observation")
        require_not_retired(db, task.attempt_id)
        return current

    def _commit(
        self,
        before: State,
        exchange: Exchange,
        cursor: Cursor,
        observed: ObservedReport | None = None,
        *,
        deadline: int | None = None,
    ) -> R:
        with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
            current = self._current(db, before)
            if current.exchange.challenge != before.exchange.challenge:
                return self._waiting(f"{self.action} challenge was replaced; retry")
            if (
                observed is not None
                and current.report is not None
                and current.report != observed.encoded
            ):
                raise ValueError(f"attempt already has a different {self.action} report")
            if current.settled is not None:
                return self.succeeded(current)
            if current != before:
                return self._waiting(f"{self.action} exchange changed; retry")
            if self.clock() >= (current.deadline if deadline is None else deadline):
                if before.exchange.message_id is None and exchange.message_id is not None:
                    save_exchange(db, self.table, before, exchange, cursor)
                return self._expired(exchange, fresh=True)
            if exchange != before.exchange:
                save_exchange(db, self.table, before, exchange, cursor)
            if observed is not None:
                db.execute(
                    f"UPDATE {self.table} SET report=?,report_length=?,report_digest=? "  # noqa: S608
                    "WHERE attempt_id=?",
                    (
                        observed.encoded,
                        observed.proof.length,
                        observed.proof.digest,
                        current.ready.task.attempt_id,
                    ),
                )
                return self.staged(db, current, observed)
            return (
                self.reply("failed", exchange.failure, None)
                if exchange.failure is not None
                else self._waiting(
                    "waiting for the completed original worker report"
                    if exchange.delivered
                    else self._unconfirmed_waiting(exchange)
                )
            )

    def _reject(self, before: State, detail: str) -> R:
        with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
            current = self._current(db, before)
            if current != before:
                return self._waiting(f"{self.action} exchange changed; retry")
            reject_report(db, self.table, current.ready.task, detail)
            return self.reply("failed", detail, current.report)

    def _load(
        self, db: sqlite3.Connection, attempt: str, lead: str, retry: str | None
    ) -> tuple[Ready, State | None]:
        original = ready(db, attempt, lead, self.action)
        require_not_retired(db, attempt)
        state = self.saved(db, original)
        if retry is not None and (state is None or retry != state.previous_challenge):
            if state is None or (state.settled is not None and not self.replaces_settled):
                raise ValueError(f"retry requires an unfinished existing {self.action} exchange")
            if retry != state.exchange.challenge:
                raise ValueError(f"{self.action} challenge changed; poll the current exchange")
            if (
                state.settled is None
                and state.exchange.failure is None
                and state.rejection is None
                and self.clock() < state.deadline
            ):
                raise ValueError(f"retry requires a failed or expired {self.action} exchange")
            state = None
        if state is None:
            self.require_startable(db, original)
        return original, state

    def _activity(self, original: Ready) -> JSON:
        native = Controller(self.directory, self.app_home, self.call, self.clock)
        try:
            row = native.original_session(
                original.origin, original.cursor.path, self.clock() + ACTIVITY_SECONDS
            )
        except (OSError, ValueError, TypeError, KeyError, ServiceError, subprocess.SubprocessError):
            return {}
        return row or {}

    def _begin(self, original: Ready, retry: str | None) -> State:
        task = original.task
        with transaction(self.directory, initialize=False) as db:
            current, state = self._load(db, task.attempt_id, task.lead, retry)
            if current != original:
                raise ValueError(f"original {self.action} state changed; retry")
            return state or self._start(db, original, self.clock(), previous=retry)

    def step(
        self,
        attempt: str,
        lead: str,
        *,
        retry: str | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> R:
        checked_id(attempt, "attempt ID")
        if retry is not None:
            checked_id(retry, f"{self.action} challenge")
        with transaction(self.directory, initialize=False, read_only=True) as db:
            original, state = self._load(db, attempt, lead, retry)
        if state is None:
            activity = self._activity(original)
            phase, observed = activity.get("phase"), activity.get("observedAt")
            if phase in ("working", "compacting", "permission", "waiting"):
                when = f" at {observed}" if isinstance(observed, str) and observed else ""
                return self.reply(
                    "busy",
                    f"Worker is busy (reported {phase}{when}). "
                    "If the worker is already idle, send it one message asking for a one-line reply "
                    "to record a fresh Stop. Run the same command once the worker is idle.",
                    None,
                )
            if phase != "idle" and warn is not None:
                warn("Continuing because HooklineSinker could not confirm the worker's activity.")
            state = self._begin(original, retry)
        return self.stamped(self._advance(state), state.exchange.challenge)

    def _advance(self, state: State) -> R:
        if state.settled is not None:
            return self.succeeded(state)
        if reason := state.exchange.failure or state.rejection:
            return self.reply("failed", reason, state.report)
        now = self.clock()
        late = state.proof is None and now >= state.deadline
        if late and state.exchange.message_id is None:
            return self._expired(state.exchange)
        recheck = late or state.proof is not None
        deadline = int(now) + RECHECK_SECONDS if recheck else state.deadline
        result = self._read(state, deadline)
        return self._expired(state.exchange) if late and self._unanswered(state) else result

    def _unanswered(self, before: State) -> bool:
        with transaction(self.directory, initialize=False, read_only=True) as db:
            current = self.saved(db, before.ready)
        return current == before

    def _read(self, state: State, deadline: int) -> R:
        origin, session = state.ready.origin, state.ready.origin.session
        if session is None:
            raise ValueError("the original session is unavailable")
        path = agy_transcript.transcript_path(self.app_home, session)
        native = Controller(self.directory, self.app_home, self.call, self.clock)
        try:
            if state.ready.cursor.path != path or not native.bound(
                origin, path, finish_deadline=deadline
            ):
                return self._waiting("current original root is not verified")
            return self._observe(native, state, path, session, deadline=deadline)
        except JoinMismatch:
            return self._waiting("current original root is not verified")

    def _observe(
        self, native: Controller, state: State, path: Path, session: str, *, deadline: int
    ) -> R:
        exchange, cursor = state.exchange, state.cursor
        baseline = agy_transcript.snapshot(path)
        if (
            baseline is None
            or baseline.suffix(state.ready.cursor) is None
            or (cursor is not None and baseline.suffix(cursor) is None)
        ):
            return self._waiting("original transcript boundary is not verified")
        if state.proof is not None:
            return self._resume(native, state, baseline, deadline)
        if exchange.message_id is None:
            return self._send(native, state, session, baseline)
        if cursor is None:
            raise ValueError(f"the {self.action} message has no pre-send transcript boundary")
        return self._receive(native, state, path, cursor, exchange.message_id, deadline=deadline)

    def _resume(
        self, native: Controller, state: State, baseline: agy_transcript.Snapshot, deadline: int
    ) -> R:
        if state.report is None or state.proof is None or baseline.suffix(state.proof) is None:
            return self._waiting("original report prefix is not verified")
        if (
            not native.bound(state.ready.origin, baseline.path, finish_deadline=deadline)
            or agy_transcript.snapshot(baseline.path) != baseline
        ):
            return self._waiting("current original root or report changed during observation")
        return self.resolve(state, deadline)

    def _send(
        self, native: Controller, state: State, session: str, baseline: agy_transcript.Snapshot
    ) -> R:
        exchange, cursor = state.exchange, state.cursor
        if cursor is None:
            cursor = baseline.cursor()
            with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
                if self._current(db, state) != state or self.clock() >= state.deadline:
                    return self._waiting(f"{self.action} exchange changed; retry")
                save_exchange(db, self.table, state, exchange, cursor)
            state = replace(state, cursor=cursor)
        receipt = native.request(state.deadline, send_command(state.key, session, state.body))
        fresh = observed_receipt(state.ready.origin, exchange, receipt, key=state.key)
        return self._commit(state, fresh, cursor)

    def _receive(  # noqa: PLR0913
        self,
        native: Controller,
        state: State,
        path: Path,
        cursor: Cursor,
        mid: str,
        *,
        deadline: int,
    ) -> R:
        origin, exchange = state.ready.origin, state.exchange
        receipt = native.request(deadline, ("bellhop", "status", mid, "--json"))
        fresh = observed_receipt(origin, exchange, receipt, key=state.key)
        if not fresh.delivered:
            return self._commit(state, fresh, cursor)
        current = agy_transcript.snapshot(path)
        envelope = f"[bellhop {mid} from slimemold] {state.body}"
        tail = current.suffix(cursor) if current else None
        text = agy_transcript.completed_reply(tail, envelope, queued_messages=True)
        if current is None or tail is None or text is None:
            return self._commit(state, fresh, cursor)
        if deadline > state.deadline:
            replied = agy_transcript.last_row_at(tail)
            if replied is None or replied >= state.deadline:
                return self._expired(fresh)
        if (
            not native.bound(origin, path, finish_deadline=deadline)
            or agy_transcript.snapshot(path) != current
        ):
            return self._waiting("current original root or report changed during observation")
        try:
            observed = ObservedReport(self._parsed(state, text), current.cursor())
        except (ValueError, RecursionError) as exc:
            return self._reject(state, str(exc))
        return self._commit(state, fresh, cursor, observed, deadline=deadline)

    def _parsed(self, state: State, text: str) -> str:
        attempt = state.ready.task.attempt_id
        header = f"{self.action.upper()}_REPORT {attempt} {state.exchange.challenge} "
        if not text.startswith(header) or "\n" in text or "\r" in text:
            raise ValueError(f"native reply is not a {self.action} report for this challenge")
        if len(text.encode("utf-8")) > MAX_REPORT_BYTES:
            raise ValueError(f"native {self.action} report is too large")
        return self.parse(text[len(header) :])
