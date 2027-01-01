import json
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest

from fixtures.origin_seed import PROCESS, SESSION
from slimemold.adapters.antigravity import agy_transcript
from slimemold.adapters.antigravity.agy_transcript import Cursor
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import attempt_origin_exchange
from slimemold.spores import attempt_origin_finish as finish
from slimemold.spores import attempt_origin_shutdown as shutdown
from slimemold.spores.attempt_drop import record_drop
from slimemold.spores.attempt_finish import origin_finish_receipt
from slimemold.spores.attempt_observed import send_command
from slimemold.spores.attempt_origin_exchange import EXCHANGE_SECONDS, ObservedReport, State
from slimemold.spores.attempt_receipt import Exchange
from slimemold.spores.dispatch import table_exists, transaction
from spores.test_attempt_observed import Case, encoded

LEAD = "fixture-lead"
MID = "bh_1023456789ab"
ROWS = [("distinct", "2", "fixture://lead-check")]


class FinishedOrigin(Case):
    finish_send: tuple[str, ...] | None = None
    lost_send = False
    late_send = False
    wrong_receipt = False
    delivery_state = "confirmed"
    status_hook: Callable[[], object] | None = None

    def enter(self) -> None:
        startup = self.run()
        self.tail(*self.turn(startup.exchange.challenge))
        assert self.run().state == "ready"
        self.now = self.deadline + 1

    def step(self, lead: str = LEAD, *, retry: str | None = None) -> finish.Result:
        return finish.FinishController(self.directory, self.app, self.call, lambda: self.now).step(
            self.attempt, lead, retry=retry
        )

    def accept(self, rows: list[tuple[str, str, str]] | None = None) -> int:
        return finish.accept_diagnosis(
            self.directory, self.attempt, ROWS if rows is None else rows, LEAD
        )

    def call(self, cmd: tuple[str, ...], budget: float) -> JSON | None:
        is_finish = (cmd[:2] == ("bellhop", "send") and cmd[3].startswith("finish-")) or cmd == (
            "bellhop",
            "status",
            MID,
            "--json",
        )
        if not is_finish:
            return super().call(cmd, budget)
        self.commands.append(cmd)
        with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
            row = db.execute("SELECT length FROM attempt_origin_finish_exchanges").fetchone()
        assert row[0] > len(self.prefix)
        if cmd[1] == "send":
            self.finish_send = cmd
            if self.late_send:
                self.now += EXCHANGE_SECONDS
            if self.lost_send:
                self.lost_send = False
                return None
        if self.finish_send is None:
            pytest.fail("status must use the recorded message ID")
        key = self.finish_send[3]
        message: JSON = {
            "id": MID,
            "sender": "slimemold",
            "key": key,
            "state": self.delivery_state,
            "target": {
                "kind": "session",
                "agent": None,
                "session_id": str(uuid4()) if self.wrong_receipt else SESSION,
                "harness": "antigravity",
                "process_generation": {"pid": PROCESS.pid, "started_at": self.process["startedAt"]},
            },
        }
        if cmd[1] == "status" and self.status_hook is not None:
            self.status_hook()
        envelope: JSON = {"schema_version": 1, "status": "ok", "warnings": []}
        return envelope | ({"message": message} if cmd[1] == "send" else {"messages": [message]})

    def report(self, **fields: object) -> tuple[JSON, JSON]:
        assert self.finish_send is not None
        challenge = self.finish_send[3].rsplit("-", 1)[-1]
        payload = {
            "outcome": "diagnosed",
            "summary": "Counted distinct labels.",
            "evidence": {"distinct": "2"},
        } | fields
        return (
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n[bellhop {MID} from slimemold] {self.finish_send[5]}\n</USER_REQUEST>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "content": f"FINISH_REPORT {self.attempt} {challenge} " + json.dumps(payload),
            },
        )

    def retire(self) -> shutdown.Result:
        return shutdown.shutdown(
            self.directory,
            shutdown.Action(self.attempt, "retire"),
            lambda: LEAD,
            shutdown.Input({}, lambda _: "busy"),
        )

    def receipt(self) -> str | None:
        with transaction(self.directory, initialize=False, read_only=True) as db:
            return origin_finish_receipt(db, self.attempt)


@pytest.fixture
def origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FinishedOrigin:
    tmp_path.chmod(0o700)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    return FinishedOrigin(tmp_path)


def test_refuses_missing_and_unready_origin(origin: FinishedOrigin) -> None:
    controller = finish.FinishController(origin.directory, origin.app, origin.call)
    with pytest.raises(ValueError, match="verified original-conversation readiness"):
        controller.step(uuid4().hex, LEAD)
    with pytest.raises(ValueError, match="verified original-conversation readiness"):
        origin.step()
    origin.run()
    with pytest.raises(ValueError, match="verified original-conversation readiness"):
        origin.accept()


def test_original_report_needs_independent_lead_acceptance_and_then_recovers_offline(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    with pytest.raises(ValueError, match="only the dispatching lead"):
        origin.step("other")
    with pytest.raises(ValueError, match="only the dispatching lead"):
        finish.accept_diagnosis(origin.directory, origin.attempt, ROWS, "other")
    assert origin.step().state == "waiting"
    user, model = origin.report()
    origin.tail(user)
    assert origin.step().detail == "waiting for the completed original worker report"
    origin.tail(model)
    waiting = origin.step()
    assert waiting.detail == "missing completion evidence for this task attempt"
    assert waiting.report is not None and waiting.report.evidence == {"distinct": "2"}
    origin.tail(user | {"content": "Another message after the finish report."}, model)
    origin.now += EXCHANGE_SECONDS + 1
    accepted = origin.accept()
    result = origin.step()
    assert result.state == "finished" and result.receipt == origin.receipt()
    with pytest.raises(ValueError, match="different acceptance"):
        origin.accept([("distinct", "1", "fixture://wrong-count")])
    assert origin.accept() == accepted
    controller = finish.FinishController(
        origin.directory, origin.app, lambda *_: pytest.fail("committed receipt is offline")
    )
    assert controller.step(origin.attempt, LEAD) == result
    with pytest.raises(ValueError, match="already finished"):
        origin.retire()
    with pytest.raises(ValueError, match="already finished"):
        record_drop(origin.directory, origin.attempt, "finished before drop", lambda: LEAD)
    with (
        transaction(origin.directory, initialize=False) as db,
        pytest.raises(sqlite3.IntegrityError, match="attempt has already finished"),
    ):
        db.execute(
            "INSERT INTO attempt_drops VALUES (?,?,?)",
            (origin.attempt, uuid4().hex, "older writer"),
        )
    with transaction(origin.directory, initialize=False, read_only=True) as db:
        assert not table_exists(db, "attempt_readiness")
        report = db.execute("SELECT report FROM attempt_origin_finish_exchanges").fetchone()[0]
    assert json.loads(report)["summary"] == "Counted distinct labels."


def test_a_worker_with_a_long_transcript_finishes_and_a_changed_prefix_does_not(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    work: JSON = {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE"}
    origin.tail(*(work | {"content": "x" * 1024 * 1024} for _ in range(12)))
    origin.step()
    origin.tail(*origin.report())
    assert origin.step().detail == "missing completion evidence for this task attempt"
    origin.accept()
    intact = origin.path.read_bytes()
    with origin.path.open("r+b") as stream:
        stream.seek(10 * 1024 * 1024)
        stream.write(b"y")
    assert origin.step().detail == "original transcript boundary is not verified"
    with origin.path.open("r+b") as stream:
        stream.write(intact)
    assert origin.step().state == "finished"


def test_mismatched_lead_result_does_not_finish(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept([("distinct", "3", "fixture://count-all")])
    origin.step()
    origin.tail(*origin.report())
    result = origin.step()
    assert (result.state, result.detail) == (
        "failed",
        (
            "report does not match the task's completion evidence: "
            "distinct: accepted '3', reported '2'"
        ),
    )
    assert origin.receipt() is None


def test_drop_supersedes_diagnosis_during_finish(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    origin.tail(*origin.report())
    origin.status_hook = lambda: record_drop(
        origin.directory, origin.attempt, "task no longer needed", lambda: LEAD
    )
    assert origin.step().detail == (
        f"this attempt was dropped by its lead; end the worker with slimemold spore retire {origin.attempt}"
    )
    assert origin.receipt() is None


@pytest.mark.parametrize("correct_decision", [True, False])
def test_worker_drop_report_needs_the_records_exact_decision(
    origin: FinishedOrigin, correct_decision: bool
) -> None:
    origin.enter()
    decision = record_drop(
        origin.directory, origin.attempt, "operator stopped the task", lambda: LEAD
    )
    origin.step()
    origin.tail(
        *origin.report(
            outcome="dropped", evidence={"decision": decision if correct_decision else uuid4().hex}
        )
    )
    result = origin.step()
    assert result.state == ("finished" if correct_decision else "failed")
    assert (result.receipt is not None) == correct_decision


def test_a_finish_report_may_end_in_a_line_break(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    user, model = origin.report()
    origin.tail(user, model | {"content": f"{model['content']}\n"})
    assert origin.step().state == "finished"


def test_merged_report_waits_for_the_leads_verified_acceptance(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.step()
    evidence = {"https://github.com/Example/Repo/pull/1/": "a" * 40}
    origin.tail(*origin.report(outcome="merged", evidence=evidence))
    result = origin.step()
    assert (result.state, result.detail) == (
        "waiting",
        "missing completion evidence for this task attempt",
    )
    assert result.report is not None
    assert result.report.evidence == {"https://github.com/example/repo/pull/1": "a" * 40}
    assert origin.receipt() is None


@pytest.mark.parametrize("evidence", [{}, {"distinct": "2"}, {"not-a-url": "a" * 40}])
def test_merged_report_needs_pull_requests_with_merge_commits(
    origin: FinishedOrigin, evidence: dict[str, str]
) -> None:
    origin.enter()
    origin.step()
    origin.tail(*origin.report(outcome="merged", evidence=evidence))
    assert origin.step().state == "failed"
    assert origin.receipt() is None


def test_wrong_receipt_target_fails_even_with_a_completed_report(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    origin.tail(*origin.report())
    origin.wrong_receipt = True
    assert replace(origin.step(), challenge=None) == finish.Result(
        "failed", "receipt-target-mismatch"
    )
    assert origin.receipt() is None


@pytest.mark.parametrize("other_session", [{"id": "replacement"}, None])
def test_pid_sharing_with_another_live_root_refuses_finish(
    origin: FinishedOrigin, other_session: JSON | None
) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    origin.tail(*origin.report())
    origin.others = [origin.report_row | {"agent": "other-agent", "session": other_session}]
    assert replace(origin.step(), challenge=None) == finish.Result(
        "waiting", "current original root is not verified"
    )
    assert origin.receipt() is None


def test_root_change_after_looking_up_receipt_refuses_original_reply(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    origin.tail(*origin.report())
    origin.status_hook = lambda: origin.session.update(id=str(uuid4()))
    assert replace(origin.step(), challenge=None) == finish.Result(
        "waiting", "current original root or report changed during observation"
    )
    assert origin.receipt() is None


def test_complete_report_cannot_stage_before_confirmed_delivery(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    origin.tail(*origin.report())
    origin.delivery_state = "sent"
    assert replace(origin.step(), challenge=None) == finish.Result(
        "waiting", f"Bellhop has not confirmed the request yet (message {MID})"
    )
    with transaction(origin.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT report,receipt FROM attempt_origin_finish_exchanges"
        ).fetchone() == (None, None)
    origin.delivery_state = "confirmed"
    assert origin.step().state == "finished"


def test_deadline_passing_at_final_observation_cannot_stage_report(
    origin: FinishedOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    origin.tail(*origin.report())
    snapshot = agy_transcript.snapshot
    calls = 0

    def cross_deadline(path: Path) -> agy_transcript.Snapshot | None:
        nonlocal calls
        result = snapshot(path)
        calls += 1
        if calls == 3:
            origin.now += EXCHANGE_SECONDS
        return result

    monkeypatch.setattr(agy_transcript, "snapshot", cross_deadline)
    assert replace(origin.step(), challenge=None) == finish.Result(
        "failed", "finish exchange deadline expired"
    )
    assert calls == 3
    with transaction(origin.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT report,receipt FROM attempt_origin_finish_exchanges"
        ).fetchone() == (None, None)


@pytest.mark.parametrize("trailer", ["1", "12", "foreign text"])
def test_only_known_bellhop_waiting_trailer_is_tolerated(
    origin: FinishedOrigin, trailer: str
) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    user, model = origin.report()
    user["content"] = str(user["content"]).replace(
        "\n</USER_REQUEST>",
        f"\n(bellhop: {trailer} more waiting; run `bellhop inbox`)\n</USER_REQUEST>",
    )
    origin.tail(user, model)
    assert origin.step().state == ("waiting" if trailer == "foreign text" else "finished")


def test_late_send_pins_its_id_but_retries_only_with_a_new_challenge(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    origin.late_send = True
    expired = origin.step()
    assert expired.state == "failed" and expired.challenge is not None
    sent = origin.finish_send
    assert sent is not None
    with transaction(origin.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT message_id,report,receipt FROM attempt_origin_finish_exchanges"
        ).fetchone() == (MID, None, None)
    assert origin.step().detail == f"finish exchange deadline expired (message {MID})"
    assert origin.commands.count(sent) == 1
    origin.late_send = False
    fresh = origin.step(retry=expired.challenge)
    assert fresh.state == "waiting" and fresh.challenge != expired.challenge
    assert origin.step(retry=expired.challenge) == fresh
    assert origin.finish_send is not None and sent[3] != origin.finish_send[3]
    origin.accept()
    origin.tail(*origin.report())
    completed = origin.step()
    assert completed.state == "finished"
    assert origin.step(retry=expired.challenge) == completed
    with pytest.raises(ValueError, match="unfinished existing finish exchange"):
        origin.step(retry=fresh.challenge)


def test_retry_replaces_failed_challenge_and_never_credits_its_old_reply(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    origin.accept()
    first = origin.step()
    assert first.challenge is not None
    with pytest.raises(ValueError, match="failed or expired"):
        origin.step(retry=first.challenge)
    old = origin.report()[1]
    origin.tail(*origin.report(evidence={"distinct": "incorrect"}))
    assert origin.step().state == "failed"
    second = origin.step(retry=first.challenge)
    assert second.challenge is not None
    origin.tail(origin.report()[0], old)
    assert origin.step().detail == "native reply is not a finish report for this challenge"
    third = origin.step(retry=second.challenge)
    assert third.challenge not in (first.challenge, second.challenge)
    with pytest.raises(ValueError, match="challenge changed"):
        origin.step(retry=first.challenge)
    origin.tail(*origin.report())
    assert origin.step().state == "finished"


def test_concurrent_reissues_of_the_same_challenge_get_one_successor(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    first = origin.step()
    assert first.challenge is not None
    origin.now += EXCHANGE_SECONDS
    controller = finish.FinishController(
        origin.directory, origin.app, origin.call, lambda: origin.now
    )

    with transaction(origin.directory, initialize=False, read_only=True) as db:
        original = attempt_origin_exchange.ready(db, origin.attempt, LEAD, "finish")

    def reissue() -> State:
        return controller._begin(original, first.challenge)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(reissue), pool.submit(reissue)
        first_successor, second_successor = a.result(timeout=4), b.result(timeout=4)
    assert first_successor == second_successor
    assert first_successor.previous_challenge == first.challenge
    assert first_successor.exchange.challenge != first.challenge


def test_staged_report_cannot_finish_after_root_change_or_prefix_rewrite(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    origin.step()
    origin.tail(*origin.report())
    assert origin.step().report is not None
    origin.accept()
    origin.others = [origin.report_row | {"session": {"id": str(uuid4())}}]
    assert origin.step().detail == "current original root is not verified"
    origin.others = []
    origin.path.write_bytes(origin.path.read_bytes().replace(b"Counted", b"Checked"))
    assert origin.step().detail == "original report prefix is not verified"
    assert origin.receipt() is None


def test_lost_send_reuses_its_key_and_cursor(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept()
    origin.lost_send = True
    origin.step()
    origin.tail(*origin.report())
    assert origin.step().state == "waiting"
    assert origin.step().state == "finished"
    assert [cmd for cmd in origin.commands if cmd == origin.finish_send] == [
        origin.finish_send,
        origin.finish_send,
    ]


def test_expired_exchange_cannot_be_renewed_by_retry(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    origin.tail(*origin.report())
    origin.now += EXCHANGE_SECONDS
    expired = origin.step()
    assert replace(expired, challenge=None) == finish.Result(
        "failed", f"finish exchange deadline expired (message {MID})"
    )
    assert origin.step() == expired
    assert origin.receipt() is None


def stored_deadline(origin: FinishedOrigin) -> int:
    with transaction(origin.directory, initialize=False, read_only=True) as db:
        return int(db.execute("SELECT deadline FROM attempt_origin_finish_exchanges").fetchone()[0])


def replied_at(origin: FinishedOrigin, seconds: float) -> JSON:
    at = datetime.fromtimestamp(stored_deadline(origin) + seconds, UTC)
    return {"created_at": at.isoformat().replace("+00:00", "Z")}


@pytest.mark.parametrize(
    ("seconds", "state"), [(-59, "finished"), (-1, "finished"), (0, "failed"), (30, "failed")]
)
def test_a_reply_read_after_the_deadline_counts_only_if_it_came_in_time(
    origin: FinishedOrigin, seconds: float, state: str
) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    user, model = origin.report()
    origin.tail(user, model | replied_at(origin, seconds))
    origin.now += 10 * EXCHANGE_SECONDS
    result = origin.step()
    assert (result.state, origin.receipt()) == (state, result.receipt)
    if state == "failed":
        assert result.detail == f"finish exchange deadline expired (message {MID})"


def test_a_punctual_report_read_late_stays_staged_until_the_lead_accepts(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    origin.step()
    user, model = origin.report()
    origin.tail(user, model | replied_at(origin, -30))
    origin.now += 10 * EXCHANGE_SECONDS
    staged = origin.step()
    assert (staged.state, staged.detail) == (
        "waiting",
        "missing completion evidence for this task attempt",
    )
    origin.accept()
    assert origin.step().state == "finished"


def test_a_punctual_malformed_reply_read_late_is_refused_for_its_form(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    origin.step()
    user, model = origin.report()
    wrong = str(model["content"]).replace(origin.attempt, f"spore-{origin.attempt}")
    origin.tail(user, model | {"content": wrong} | replied_at(origin, -30))
    origin.now += 10 * EXCHANGE_SECONDS
    result = origin.step()
    assert (result.state, result.detail) == (
        "failed",
        "native reply is not a finish report for this challenge",
    )


def test_a_late_read_of_another_receipt_or_session_stays_expired(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    user, model = origin.report()
    origin.tail(user, model | replied_at(origin, -30))
    origin.now += 10 * EXCHANGE_SECONDS
    origin.wrong_receipt = True
    assert origin.step().detail == f"finish exchange deadline expired (message {MID})"
    assert origin.receipt() is None
    origin.wrong_receipt = False
    assert origin.step().state == "finished"


@pytest.mark.parametrize("invalid", ["tool-call", "wrong-challenge", "duplicate-key"])
def test_only_a_strict_report_in_a_completed_native_turn_can_finish(
    origin: FinishedOrigin, invalid: str
) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    user, model = origin.report()
    text = str(model["content"])
    if invalid == "tool-call":
        model["tool_calls"] = []
    elif invalid == "wrong-challenge":
        prefix, _, _ = text.split(" ", 2)
        model["content"] = f"{prefix} {origin.attempt} {uuid4().hex} {text.split(' ', 3)[-1]}"
    else:
        model["content"] = text[:-1] + ', "summary": "replacement"}'
    origin.tail(user, model)
    result = origin.step()
    assert result.state == ("waiting" if invalid == "tool-call" else "failed")
    assert origin.receipt() is None


def test_retirement_prevents_send_for_an_already_retired_attempt(origin: FinishedOrigin) -> None:
    origin.enter()
    retired = origin.retire()
    with pytest.raises(ValueError, match="retirement request"):
        origin.step()
    assert origin.retire() == retired
    assert origin.finish_send is None


def test_retirement_during_observation_prevents_finish(origin: FinishedOrigin) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    origin.tail(*origin.report())
    origin.status_hook = origin.retire
    with pytest.raises(ValueError, match="retirement request"):
        origin.step()
    assert origin.receipt() is None


def test_retry_disowns_an_observation_of_the_previous_challenge(
    origin: FinishedOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin.enter()
    origin.accept()
    first = origin.step()
    assert first.challenge is not None
    origin.tail(*origin.report())
    commit = finish.FinishController._commit
    paused, resume = Event(), Event()

    def race(  # noqa: PLR0913
        self: finish.FinishController,
        state: State,
        exchange: Exchange,
        cursor: Cursor,
        observed: ObservedReport | None = None,
        *,
        deadline: int | None = None,
    ) -> finish.Result:
        if observed is not None and not paused.is_set():
            paused.set()
            assert resume.wait(4)
        return commit(self, state, exchange, cursor, observed, deadline=deadline)

    monkeypatch.setattr(finish.FinishController, "_commit", race)
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(origin.step)
        try:
            assert paused.wait(4)
            origin.now += EXCHANGE_SECONDS
            assert origin.step(retry=first.challenge).state == "waiting"
        finally:
            resume.set()
        assert in_flight.result(timeout=4).detail == "finish challenge was replaced; retry"
    assert origin.receipt() is None
    origin.tail(*origin.report())
    assert origin.step().state == "finished"


@pytest.mark.parametrize("conflicting", [False, True])
def test_in_flight_report_cannot_replace_the_first_receipt(
    origin: FinishedOrigin, monkeypatch: pytest.MonkeyPatch, conflicting: bool
) -> None:
    origin.enter()
    origin.accept()
    origin.step()
    old_prefix = origin.path.read_bytes()
    origin.tail(*origin.report())
    commit = finish.FinishController._commit
    paused, resume = Event(), Event()

    def race(  # noqa: PLR0913
        self: finish.FinishController,
        state: State,
        exchange: Exchange,
        cursor: Cursor,
        observed: ObservedReport | None = None,
        *,
        deadline: int | None = None,
    ) -> finish.Result:
        if not paused.is_set():
            paused.set()
            assert resume.wait(4)
        return commit(self, state, exchange, cursor, observed, deadline=deadline)

    monkeypatch.setattr(finish.FinishController, "_commit", race)
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(origin.step)
        try:
            assert paused.wait(4)
            if conflicting:
                origin.path.write_bytes(
                    old_prefix + encoded(*origin.report(summary="Different summary."))
                )
            result = origin.step()
            assert result.state == "finished"
        finally:
            resume.set()
        if conflicting:
            with pytest.raises(ValueError, match="different finish report"):
                in_flight.result(timeout=4)
        else:
            assert in_flight.result(timeout=4) == result
    assert origin.receipt() == result.receipt


def test_finish_sends_nothing_when_deadline_passes_before_send(
    origin: FinishedOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin.enter()
    origin.accept()
    build_send = send_command

    def cross_deadline(key: str, session: str, body: str) -> tuple[str, ...]:
        origin.now += EXCHANGE_SECONDS
        return build_send(key, session, body)

    monkeypatch.setattr(attempt_origin_exchange, "send_command", cross_deadline)
    result = origin.step()
    assert (result.state, result.detail) == ("failed", "finish exchange deadline expired")
    assert not any(
        cmd[:2] == ("bellhop", "send") and cmd[3].startswith("finish-") for cmd in origin.commands
    )


def test_deadline_passing_while_unconfirmed_reports_bellhop_never_confirmed(
    origin: FinishedOrigin,
) -> None:
    origin.enter()
    origin.accept()
    origin.delivery_state = "sent"
    origin.late_send = True
    expired = origin.step()
    assert (expired.state, expired.detail) == (
        "failed",
        f"finish exchange deadline expired; Bellhop never confirmed the request (message {MID})",
    )
    again = origin.step()
    assert (again.state, again.detail) == (
        "failed",
        f"finish exchange deadline expired (message {MID})",
    )
