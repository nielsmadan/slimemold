import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal

from slimemold.adapters.antigravity import agy_transcript
from slimemold.adapters.antigravity.agy_transcript import Cursor
from slimemold.reviews.claims import parse
from slimemold.reviews.poll import Settings
from slimemold.spores import attempt_origin, attempt_origin_exchange
from slimemold.spores.attempt_finish import Task
from slimemold.spores.attempt_observed import Controller
from slimemold.spores.attempt_origin_acceptance import prior_acceptance
from slimemold.spores.attempt_origin_exchange import ObservedReport, Ready, State
from slimemold.spores.attempt_pulls import (
    Pull,
    Unavailable,
    claim_pulls,
    closed,
    pull_holder,
    require_claimable,
)
from slimemold.spores.dispatch import transaction

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_origin_claim_exchanges (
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
    recorded INTEGER,
    CHECK ((report IS NULL) = (report_length IS NULL) AND (report IS NULL) = (report_digest IS NULL)),
    CHECK (report IS NULL OR (message_id IS NOT NULL AND pin='present' AND failure IS NULL)),
    CHECK (recorded IS NULL OR (report IS NOT NULL AND rejection IS NULL))
) STRICT
"""
MAX_PULLS = 8


def canonical(url: str) -> str:
    slug, number = parse(url)
    return f"https://github.com/{slug.lower()}/pull/{number}"


def decode_report(text: str) -> tuple[str, ...]:
    raw = json.loads(text, object_pairs_hook=attempt_origin.unique_fields)
    pulls = raw.get("pulls") if isinstance(raw, dict) and raw.keys() == {"pulls"} else None
    if (
        not isinstance(pulls, list)
        or not 0 < len(pulls) <= MAX_PULLS
        or not all(isinstance(url, str) for url in pulls)
    ):
        raise ValueError(f"a claim report names between 1 and {MAX_PULLS} pull requests")
    urls = tuple(canonical(url) for url in pulls)
    if len(set(urls)) != len(urls):
        raise ValueError("a claim report names each pull request once")
    return urls


def claim_refusal(db: sqlite3.Connection, task: Task) -> str | None:
    if reason := closed(db, task):
        return reason
    return "was already accepted by its lead" if prior_acceptance(db, task) else None


@dataclass(frozen=True)
class Result:
    state: Literal["waiting", "claimed", "failed"]
    detail: str
    pulls: tuple[str, ...] | None = None
    challenge: str | None = None


@dataclass(frozen=True, kw_only=True)
class ClaimController(attempt_origin_exchange.OriginExchange[Result]):
    settings: Settings
    config_current: Callable[[], bool]

    action = "claim"
    table = "attempt_origin_claim_exchanges"
    schema = SCHEMA
    settled_column = "recorded"
    replaces_settled = True

    def body(self, original: Ready, challenge: str) -> str:
        attempt = original.task.attempt_id
        return (
            "Claim check. Name every open or merged pull request "
            "you opened for this task. Do not call tools in this reply. "
            f"Return one plain-text line: CLAIM_REPORT {attempt} {challenge} "
            "followed by a space and a JSON object with one field, pulls, holding an array of "
            "the full URL of each pull request."
        )

    def parse(self, payload: str) -> str:
        urls = decode_report(payload)
        return json.dumps({"pulls": urls})

    def reply(self, state: Literal["waiting", "failed"], detail: str, report: str | None) -> Result:
        return Result(state, detail, decode_report(report) if report else None)

    def stamped(self, result: Result, challenge: str) -> Result:
        return replace(result, challenge=challenge)

    def succeeded(self, state: State) -> Result:
        return Result(
            "claimed",
            "original worker claim verified with GitHub and recorded",
            decode_report(state.report) if state.report else None,
        )

    def staged(self, db: sqlite3.Connection, state: State, observed: ObservedReport) -> Result:
        return Result("waiting", "claim report staged", decode_report(observed.encoded))

    def resolve(self, state: State, deadline: int) -> Result:
        return self._record(state)

    def _start(
        self, db: sqlite3.Connection, original: Ready, now: float, *, previous: str | None = None
    ) -> State:
        require_claimable(db, original.task)
        return super()._start(db, original, now, previous=previous)

    def _send(
        self,
        native: Controller,
        state: State,
        session: str,
        baseline: agy_transcript.Snapshot,
    ) -> Result:
        with transaction(self.directory, initialize=False, read_only=True) as db:
            require_claimable(db, state.ready.task)
        return super()._send(native, state, session, baseline)

    def _receive(  # noqa: PLR0913
        self,
        native: Controller,
        state: State,
        path: Path,
        cursor: Cursor,
        mid: str,
        *,
        deadline: int,
    ) -> Result:
        result = super()._receive(native, state, path, cursor, mid, deadline=deadline)
        with transaction(self.directory, initialize=False, read_only=True) as db:
            current = self.saved(db, state.ready)
        if (
            current is None
            or current.exchange.challenge != state.exchange.challenge
            or current.report is None
            or current.settled is not None
            or current.rejection is not None
        ):
            return result
        return self._advance(current)

    def _advance(self, state: State) -> Result:
        # Rows committed by an interrupted call finish claims.json without the worker.
        if (
            state.settled is None
            and state.report is not None
            and state.rejection is None
            and self._held(state.ready.task, decode_report(state.report))
        ):
            return self._record(state)
        return super()._advance(state)

    def _held(self, task: Task, urls: tuple[str, ...]) -> bool:
        with transaction(self.directory, initialize=False, read_only=True) as db:
            return all(pull_holder(db, *parse(url)) == task for url in urls)

    @contextmanager
    def _writer(self, state: State) -> Iterator[sqlite3.Connection]:
        with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
            current = self._current(db, state)
            if (
                (current.exchange.challenge, current.report)
                != (state.exchange.challenge, state.report)
                or current.rejection is not None
                or current.settled is not None
            ):
                raise Unavailable("claim exchange changed; retry")
            yield db

    def _record(self, state: State) -> Result:
        if state.report is None:
            raise ValueError("no claim report is staged")
        urls = decode_report(state.report)
        pulls: list[Pull] = [parse(url) for url in urls]
        task = state.ready.task
        process = state.ready.origin.process
        if process is None:
            raise ValueError("the original process is unavailable")
        settled = False

        def mark_recorded(db: sqlite3.Connection) -> None:
            nonlocal settled
            db.execute(
                "UPDATE attempt_origin_claim_exchanges SET recorded=? WHERE attempt_id=?",
                (int(self.clock()), task.attempt_id),
            )
            settled = True

        try:
            claim_pulls(
                self.directory,
                task,
                pulls,
                self.settings,
                partial(self._writer, state),
                config_current=self.config_current,
                started=lambda *_: process.started_at,
                refusal=claim_refusal,
                check_state=True,
                on_settled=mark_recorded,
            )
        except Unavailable as exc:
            return Result("waiting", str(exc), urls)
        except ValueError as exc:
            return self._reject(state, str(exc))
        if not settled:
            with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
                current = self._current(db, state)
                if current.exchange.challenge != state.exchange.challenge:
                    return Result("waiting", "claim challenge was replaced; retry", urls)
                db.execute(
                    "UPDATE attempt_origin_claim_exchanges SET recorded=? WHERE attempt_id=?",
                    (int(self.clock()), task.attempt_id),
                )
        return self.succeeded(state)
