import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from slimemold import attempt_members, attempt_readiness, launch_records
from slimemold.attempt_members import StartedMember, pin_launch
from slimemold.attempt_readiness import Readiness, answer_startup, check_readiness
from slimemold.clock_io import JSON
from slimemold.dispatch import Request, begin_attempt, record_request
from slimemold.launch_records import Kind
from slimemold.leftover_sessions import Generation
from slimemold.self_exit import Process

STAMP = datetime(2026, 1, 1, tzinfo=UTC)


class Worker:
    def __init__(self, directory: Path, harness: str, patch: pytest.MonkeyPatch) -> None:
        self.directory = directory
        receipt = record_request(
            directory, Request("project", "work", "lead", "profile", "Fixture")
        )
        self.attempt = begin_attempt(directory, receipt).id
        self.deadline = int(time.time()) + 60
        self.harness = harness
        self.sid = str(UUID(self.attempt)) if harness == "pi" else str(uuid4())
        self.native = 11 if harness == "codex" else 10
        self.table = {
            1: Process(0, STAMP, "/init"),
            os.getpid(): Process(self.native, STAMP, "tool"),
        }
        patch.setattr(attempt_members, "processes", lambda: self.table)
        patch.setattr(attempt_readiness, "processes", lambda: self.table)
        members = {}
        token = self.attempt[:8] if harness == "codex" else uuid4().hex
        launch = launch_records.Launch("worker", token, directory / "launches")
        for kind, pid in (
            [(Kind.PI, 10)]
            if harness == "pi"
            else [(Kind.CODEX_SERVER, 10), (Kind.CODEX_TERMINAL, 20)]
        ):
            self.table[pid] = Process(1, STAMP, "fixture")
            owner = Generation(pid, int(STAMP.timestamp()))
            child = None
            if kind != Kind.PI:
                self.table[pid + 1] = Process(pid, STAMP, "fixture")
                child = Generation(pid + 1, owner.started_at)
            members[kind] = StartedMember(owner, child)
            record = launch_records.Member(
                kind,
                uuid4().hex,
                pid,
                child.pid if child else pid,
                self.sid if kind == Kind.PI else None,
            )
            launch_records.started(launch, record, self.table)
        pin_launch(directory, self.attempt, ("worker", harness, token), members)
        self.people: list[JSON] = [{"kind": "agent", "handle": "worker", "route": self.sid}]
        self.report: JSON = {
            "protocol": 1,
            "remoteHost": None,
            "running": True,
            "agent": harness,
            "session": {"id": self.sid},
            "process": {
                "pid": self.native,
                "host": "fixture-host",
                "startedAt": STAMP.isoformat(),
            },
        }
        self.routes: list[JSON] = [
            {
                "session_id": self.sid,
                "agent": None,
                "harness": harness,
                "reachable": True,
                "route": "pi-extension" if harness == "pi" else "codex-app-server",
            }
        ]
        self.you_from = "session"
        self.keys: list[str] = []
        self.challenge = ""
        self.confirmation = "confirmed"
        self.target = self.sid

    def call(self, args: tuple[str, ...]) -> JSON:
        ok = {"schema_version": 1, "status": "ok"}
        if args == ("callboard", "who", "--json"):
            return {**ok, "participants": self.people, "you": "worker", "you_from": self.you_from}
        if args == ("hooklinesinker", "sessions", "--json"):
            return {"protocol": 1, "sessions": [self.report], "problems": []}
        if args == ("bellhop", "agents", "--json"):
            return {**ok, "agents": []}
        if args == ("bellhop", "whoami", "--json"):
            return {
                **ok,
                "session": {"session_id": self.sid, "harness": self.harness, "agent": None},
            }
        if args == ("bellhop", "sessions", "--json"):
            return {
                **ok,
                "sessions": self.routes,
                "warnings": ["stopped checking routes after 5s; 1 skipped"],
            }
        assert (
            args[:3] == ("bellhop", "send", "--key")
            and args[4] == self.sid
            and args[6:] == ("--json",)
        )
        self.keys.append(args[3])
        self.challenge = args[5].split()[-1].removesuffix(".")
        return {
            **ok,
            "message": {
                "state": self.confirmation,
                "key": args[3],
                "target": {"kind": "session", "harness": self.harness, "session_id": self.target},
            },
        }

    def move_handle_to(self, sid: str) -> None:
        self.sid = sid
        self.people[0]["route"] = sid
        self.report["session"]["id"] = sid
        self.routes[0]["session_id"] = sid
        self.target = sid

    def check(self) -> Readiness:
        return check_readiness(self.directory, self.attempt, self.deadline, self.call)

    def answer(self) -> Readiness:
        return answer_startup(self.directory, self.attempt, self.challenge, self.call)


@pytest.fixture(params=["pi", "codex"])
def worker(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Worker:
    return Worker(tmp_path, request.param, monkeypatch)


@pytest.mark.parametrize("answer_first", [False, True])
def test_both_orders_require_a_confirmed_delivery_and_answer(
    worker: Worker, answer_first: bool
) -> None:
    w = worker
    w.confirmation = "pending" if answer_first else "confirmed"
    assert w.check() == Readiness("waiting", "waiting for startup reply", w.sid)
    if answer_first:
        assert w.answer().state == "waiting"
        w.confirmation = "confirmed"
        ready = w.check()
    else:
        assert w.check() == Readiness("waiting", "waiting for startup reply", w.sid)
        assert len(w.keys) == 1
        ready = w.answer()
    assert ready == Readiness("ready", "startup reply verified", w.sid)
    assert w.check() == ready
    assert len(set(w.keys)) == 1


def test_racing_checks_reuse_one_delivery_key(worker: Worker) -> None:
    w = worker
    w.confirmation = "sent"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: w.check(), range(2)))
    assert all(r == Readiness("waiting", "waiting for startup reply", w.sid) for r in results)
    assert len(w.keys) == 2 and len(set(w.keys)) == 1
    w.confirmation = "confirmed"
    assert w.check().state == "waiting"
    assert w.answer().state == "ready"


@pytest.mark.parametrize("joined", [False, True])
def test_original_deadline_survives_retry(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, joined: bool
) -> None:
    w = worker
    if not joined:
        w.people.clear()
    assert w.check().state == "waiting"
    deadline = w.deadline
    monkeypatch.setattr(time, "time", lambda: deadline)
    w.deadline += 3600
    reason = "startup reply timed out" if joined else "no verified join by deadline"
    assert w.check() == Readiness("failed", reason, w.sid if joined else None)
    if joined:
        assert w.answer().state == "failed"
    else:
        assert w.keys == []


@pytest.mark.parametrize("problem", ["route", "generation", "target", "exit"])
def test_failed_check_explains_the_reason_and_stays_failed(worker: Worker, problem: str) -> None:
    w = worker
    if problem == "route":
        w.people[0]["route"] = str(uuid4())
    elif problem == "generation":
        w.report["process"]["startedAt"] = "2026-01-01T00:00:01Z"
    elif problem == "target":
        w.target = str(uuid4())
    else:
        del w.table[20 if w.harness == "codex" else w.native]
    failed = w.check()
    assert failed.state == "failed"
    assert any(
        word in failed.detail
        for word in {
            "route": ("session",),
            "generation": ("generation",),
            "target": ("receipt",),
            "exit": ("exited",),
        }[problem]
    )
    assert len(w.keys) == int(problem == "target")
    assert w.check() == failed


def test_handle_and_challenge_are_insufficient_for_an_outside_reply(worker: Worker) -> None:
    w = worker
    assert w.check().state == "waiting"
    with pytest.raises(ValueError, match="challenge"):
        answer_startup(w.directory, w.attempt, "other", w.call)
    w.you_from = "CALLBOARD_AS"
    with pytest.raises(ValueError, match="joined session"):
        w.answer()
    w.you_from = "session"
    w.table[os.getpid()] = Process(1, STAMP, "other")
    with pytest.raises(ValueError, match="outside"):
        w.answer()
    assert w.check().state == "waiting"


def test_lost_delivery_receipt_reuses_challenge_after_answer(worker: Worker) -> None:
    w = worker

    def lost(args: tuple[str, ...]) -> JSON:
        data = w.call(args)
        if args[:2] == ("bellhop", "send"):
            raise TimeoutError("lost delivery receipt")
        return data

    with pytest.raises(TimeoutError, match="lost delivery receipt"):
        check_readiness(w.directory, w.attempt, w.deadline, lost)
    assert w.answer() == Readiness("waiting", "waiting for delivery confirmation", w.sid)
    assert w.check() == Readiness("ready", "startup reply verified", w.sid)
    assert len(w.keys) == 2 and len(set(w.keys)) == 1


def test_rejected_receipt_persists_delivery_failure(worker: Worker) -> None:
    w = worker

    def reject(args: tuple[str, ...]) -> JSON:
        data = w.call(args)
        if args[:2] == ("bellhop", "send"):
            data.update(status="error", error={"code": "push_rejected"})
            data["message"]["state"] = "failed"
        return data

    assert check_readiness(w.directory, w.attempt, w.deadline, reject) == Readiness(
        "failed", "startup message delivery failed", w.sid
    )
    assert w.check().state == "failed"
    assert len(w.keys) == 1


def test_exit_during_confirmation_cannot_complete_early_answer(worker: Worker) -> None:
    w = worker
    w.confirmation = "sending"
    assert w.check().state == "waiting"
    assert w.answer().state == "waiting"
    w.confirmation = "confirmed"

    def exits(args: tuple[str, ...]) -> JSON:
        data = w.call(args)
        if args[:2] == ("bellhop", "send"):
            del w.table[w.native]
        return data

    assert check_readiness(w.directory, w.attempt, w.deadline, exits) == Readiness(
        "failed", "a pinned process exited before readiness", w.sid
    )


def test_vacant_handle_and_transient_probe_miss_can_recover(worker: Worker) -> None:
    w = worker
    w.people[0]["route"] = None
    assert w.check() == Readiness("waiting", "waiting for joined session", None)
    w.people[0]["route"] = w.sid
    probes = 0

    def misses_once(args: tuple[str, ...]) -> JSON:
        nonlocal probes
        data = w.call(args)
        if args[:2] == ("bellhop", "sessions"):
            probes += 1
            if probes == 2:
                return {**data, "sessions": []}
        return data

    assert check_readiness(w.directory, w.attempt, w.deadline, misses_once).state == "waiting"
    assert w.answer() == Readiness("waiting", "waiting for delivery confirmation", w.sid)
    assert w.check() == Readiness("ready", "startup reply verified", w.sid)
    assert len(set(w.keys)) == 1


def test_named_worker_collision_blocks_send(worker: Worker) -> None:
    w = worker

    def collision(args: tuple[str, ...]) -> JSON:
        data = w.call(args)
        if args[:2] == ("bellhop", "agents"):
            return {**data, "agents": [{"agent": "worker", "configured": True}]}
        return data

    assert check_readiness(w.directory, w.attempt, w.deadline, collision) == Readiness(
        "failed", "a named Bellhop agent overlaps the task handle or native route", None
    )
    assert w.keys == []


def test_second_native_thread_on_one_process_is_ambiguous(worker: Worker) -> None:
    w = worker

    def ambiguous(args: tuple[str, ...]) -> JSON:
        data = w.call(args)
        if args[0] == "hooklinesinker":
            return {**data, "sessions": [w.report, {**w.report, "session": {"id": str(uuid4())}}]}
        return data

    assert check_readiness(w.directory, w.attempt, w.deadline, ambiguous) == Readiness(
        "failed", "native session does not uniquely match the pinned harness process", None
    )
    assert w.keys == []


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
@pytest.mark.parametrize("during_send", [False, True])
def test_handle_cannot_move_to_another_thread_after_challenge_is_bound(
    worker: Worker, during_send: bool
) -> None:
    w = worker
    original = w.sid
    if during_send:

        def moved(args: tuple[str, ...]) -> JSON:
            data = w.call(args)
            if args[:2] == ("bellhop", "send"):
                w.move_handle_to(str(uuid4()))
            return data

        failed = check_readiness(w.directory, w.attempt, w.deadline, moved)
        reason = "task handle changed during startup delivery"
    else:
        assert w.check() == Readiness("waiting", "waiting for startup reply", original)
        w.move_handle_to(str(uuid4()))
        failed = w.check()
        reason = "task handle changed its native session"
    assert failed == Readiness("failed", reason, original)
    assert w.check() == failed
    assert len(w.keys) == 1


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("agent", "another-worker", "native session has a different Bellhop route"),
        ("harness", "claude", "native session has a different Bellhop route"),
        ("route", "claude-relay", "unexpected Bellhop transport for the native session"),
    ],
)
def test_bellhop_must_route_to_the_unnamed_session_of_the_expected_harness(
    worker: Worker, field: str, value: str, reason: str
) -> None:
    worker.routes[0][field] = value
    assert worker.check() == Readiness("failed", reason, None)
    assert worker.keys == []


def test_unreachable_session_can_answer_after_its_route_is_ready(worker: Worker) -> None:
    worker.routes[0]["reachable"] = False
    assert worker.check() == Readiness("waiting", "waiting for joined session", None)
    assert worker.keys == []
    worker.routes[0]["reachable"] = True
    assert worker.check().state == "waiting"
    assert worker.answer() == Readiness("ready", "startup reply verified", worker.sid)


@pytest.mark.parametrize("another_handle", [False, True], ids=["human", "shared-route"])
def test_join_requires_one_agent_handle_for_the_route(worker: Worker, another_handle: bool) -> None:
    if another_handle:
        worker.people.append({"kind": "agent", "handle": "neighbor", "route": worker.sid})
        reason = "task handle has no unique native route"
    else:
        worker.people[0]["kind"] = "human"
        reason = "task handle is ambiguous or belongs to a different participant"
    assert worker.check() == Readiness("failed", reason, None)
    assert worker.keys == []


@pytest.mark.parametrize("worker", ["pi"], indirect=True)
def test_pi_reports_must_name_the_session_requested_at_launch(worker: Worker) -> None:
    worker.move_handle_to(str(uuid4()))
    assert worker.check() == Readiness(
        "failed", "task handle routes to a different Pi session", None
    )
    assert worker.keys == []


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_reparented_terminal_child_fails_before_accepting_a_reply(worker: Worker) -> None:
    assert worker.check().state == "waiting"
    worker.table[21] = Process(1, STAMP, "fixture")
    assert worker.check() == Readiness("failed", "a pinned process changed parent", worker.sid)
    assert worker.answer().state == "failed"


@pytest.mark.parametrize(("field", "value"), [("remoteHost", "remote"), ("running", False)])
def test_only_a_local_running_report_can_start_the_exchange(
    worker: Worker, field: str, value: str | bool
) -> None:
    worker.report[field] = value
    assert worker.check() == Readiness("waiting", "waiting for joined session", None)
    assert worker.keys == []


@pytest.mark.parametrize(
    ("command", "bad_field", "bad_value"),
    [
        ("hooklinesinker", "problems", ["inventory incomplete"]),
        ("callboard", "warnings", ["participant lookup incomplete"]),
    ],
)
def test_partial_inventory_is_retryable(
    worker: Worker, command: str, bad_field: str, bad_value: list[str]
) -> None:
    def partial(args: tuple[str, ...]) -> JSON:
        data = worker.call(args)
        return {**data, bad_field: bad_value} if args[0] == command else data

    with pytest.raises(ValueError, match="incomplete"):
        check_readiness(worker.directory, worker.attempt, worker.deadline, partial)
    assert worker.keys == []
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"


def test_unsupported_report_row_cannot_verify_a_generation(worker: Worker) -> None:
    worker.report["protocol"] = 2
    assert worker.check() == Readiness(
        "failed", "native session reports a different process generation", None
    )
    assert worker.keys == []


def test_unrecognized_delivery_state_cannot_confirm_an_answer(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker.confirmation = "unknown"
    with pytest.raises(ValueError, match="unexpected startup message state"):
        worker.check()
    assert worker.answer() == Readiness("waiting", "waiting for delivery confirmation", worker.sid)
    monkeypatch.setattr(time, "time", lambda: worker.deadline)
    assert worker.check() == Readiness(
        "failed", "startup delivery was not confirmed by deadline", worker.sid
    )
