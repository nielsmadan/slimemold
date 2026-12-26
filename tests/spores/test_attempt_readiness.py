import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import STAMP, Worker
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import attempt_readiness, attempt_start
from slimemold.spores.attempt_members import recover_launch
from slimemold.spores.attempt_readiness import Readiness, answer_startup, check_readiness
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction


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


def test_receipt_recovers_the_startup_challenge_after_pin(worker: Worker) -> None:
    w = worker
    with transaction(w.directory, initialize=False) as db:
        attempt_readiness.load_exchange(db, w.attempt, w.deadline)

    def refuse(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        pytest.fail(f"unexpected second launch: {args[0]}")

    launcher = attempt_start.FleetLauncher({}, w.directory / "worker.md", w.directory, refuse)

    def advance() -> attempt_start.StartupProgress:
        return attempt_start.advance_startup(
            w.directory,
            w.receipt,
            lambda *_: launcher,
            w.call,
            deadline=w.deadline + 60,
            origin_call=lambda *_: pytest.fail("unexpected original-session lookup"),
        )

    w.confirmation = "sent"
    first = advance()
    assert first.attempt_id == w.attempt
    assert first.status == Readiness("waiting", "waiting for startup reply", w.sid)
    assert w.answer() == Readiness("waiting", "waiting for delivery confirmation", w.sid)
    w.confirmation = "confirmed"
    ready = advance()
    assert ready.status == Readiness("ready", "startup reply verified", w.sid)
    assert advance() == ready
    assert w.keys == [
        f"startup-{w.attempt}-{w.challenge}",
        f"startup-{w.attempt}-{w.challenge}",
        f"start-{w.attempt}",
    ]


def test_racing_checks_reuse_one_delivery_key(worker: Worker) -> None:
    w = worker
    w.confirmation = "sent"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: w.check(), range(2)))
    assert all(r == Readiness("waiting", "waiting for startup reply", w.sid) for r in results)
    assert w.keys == [
        f"startup-{w.attempt}-{w.challenge}",
        f"startup-{w.attempt}-{w.challenge}",
    ]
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


def test_late_start_failure_does_not_replace_a_terminal_result(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = worker
    w.people.clear()
    assert w.check().state == "waiting"
    monkeypatch.setattr(time, "time", lambda: w.deadline)
    terminal = w.check()
    assert terminal == Readiness("failed", "no verified join by deadline", None)
    assert (
        attempt_readiness.record_start_failure(w.directory, w.attempt, "other failure").result()
        == terminal
    )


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
    assert w.keys == [
        f"startup-{w.attempt}-{w.challenge}",
        f"startup-{w.attempt}-{w.challenge}",
    ]


def test_rejected_receipt_persists_delivery_failure(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = worker
    bellhop = w.directory / "bellhop"
    bellhop.write_text(
        "#!/bin/sh\nprintf '%s' \"$FIXTURE_BELLHOP_REPLY\"\nexit 1\n", encoding="utf-8"
    )
    bellhop.chmod(0o700)
    monkeypatch.setenv("PATH", str(w.directory))

    def reject(args: tuple[str, ...]) -> JSON:
        data = w.call(args)
        if args[:2] == ("bellhop", "send"):
            data.update(status="error", error={"code": "push_rejected"})
            data["message"]["state"] = "failed"
            monkeypatch.setenv("FIXTURE_BELLHOP_REPLY", json.dumps(data))
            return attempt_readiness.session_command(args)
        return data

    assert check_readiness(w.directory, w.attempt, w.deadline, reject) == Readiness(
        "failed", "startup message delivery failed", w.sid
    )
    assert w.check().state == "failed"
    assert len(w.keys) == 1


@pytest.mark.parametrize(
    "case",
    [
        ("no_route", "failed", 1, 1),
        ("push_rejected", "confirmed", 1, 1),
        ("push_rejected", "failed", 2, 1),
        ("push_rejected", "failed", 1, 2),
    ],
)
def test_send_command_preserves_other_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: tuple[str, str, int, int]
) -> None:
    code, state, version, exit_code = case
    reply = {
        "schema_version": version,
        "status": "error",
        "error": {"code": code},
        "message": {"state": state},
    }
    tool = tmp_path / "bellhop"
    tool.write_text(f"#!/bin/sh\nprintf '%s' '{json.dumps(reply)}'\nexit {exit_code}\n")
    tool.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(subprocess.CalledProcessError) as error:
        attempt_readiness.session_command(("bellhop", "send", "--json"))
    assert error.value.returncode == exit_code


@pytest.mark.parametrize("output", ["", "truncated", "[]"])
def test_unreadable_failed_send_keeps_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    tool = tmp_path / "bellhop"
    tool.write_text(
        "#!/bin/sh\nprintf '%s' \"$FIXTURE_REPLY\"\necho 'store unavailable' >&2\nexit 1\n"
    )
    tool.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("FIXTURE_REPLY", output)
    with pytest.raises(subprocess.CalledProcessError) as error:
        attempt_readiness.session_command(("bellhop", "send", "--json"))
    assert (error.value.returncode, error.value.stdout, error.value.stderr) == (
        1,
        output,
        "store unavailable\n",
    )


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
        ("harness", "other", "native session has a different Bellhop route"),
        ("route", "other", "unexpected Bellhop transport for the native session"),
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


@pytest.mark.parametrize("worker", ["pi", "claude"], indirect=True)
def test_reports_must_name_the_session_requested_at_launch(worker: Worker) -> None:
    worker.move_handle_to(str(uuid4()))
    assert worker.check() == Readiness(
        "failed", f"task handle routes to a different {worker.harness.capitalize()} session", None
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
    ("command", "bad_field", "bad_value", "reason"),
    [
        (
            "hooklinesinker",
            "problems",
            [{"observedAt": "2026-12-22T10:04:41Z", "message": "hook input too large"}],
            r"hooklinesinker sessions answered with problems, .* First: hook input too large$",
        ),
        (
            "callboard",
            "warnings",
            ["lookup\x1b[2J" + "x" * 300, "another"],
            r"callboard who answered with warnings, .* First: lookup\?\[2Jx{190}$",
        ),
        ("hooklinesinker", "problems", None, "incomplete native session report"),
        ("hooklinesinker", "protocol", 2, "incomplete native session report"),
        ("callboard", "warnings", "unreadable", "incomplete callboard who response"),
        ("callboard", "status", "error", "incomplete callboard who response"),
    ],
)
def test_partial_inventory_is_retryable(
    worker: Worker, command: str, bad_field: str, bad_value: object, reason: str
) -> None:
    def partial(args: tuple[str, ...]) -> JSON:
        data = worker.call(args)
        return {**data, bad_field: bad_value} if args[0] == command else data

    with pytest.raises(ValueError, match=reason):
        check_readiness(worker.directory, worker.attempt, worker.deadline, partial)
    assert worker.keys == []
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"


def test_a_caller_lookup_with_warnings_names_the_check_to_retry(worker: Worker) -> None:
    assert worker.check().state == "waiting"

    def warned(args: tuple[str, ...]) -> JSON:
        data = worker.call(args)
        return {**data, "warnings": ["a hook event was dropped"]} if "whoami" in args else data

    reason = r"bellhop whoami answered with warnings, .* First: a hook event was dropped$"
    with pytest.raises(ValueError, match=reason):
        answer_startup(worker.directory, worker.attempt, worker.challenge, warned)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"


def test_a_send_with_warnings_is_retried_under_the_same_key(worker: Worker) -> None:
    def warned(args: tuple[str, ...]) -> JSON:
        data = worker.call(args)
        return {**data, "warnings": ["the drainer is slow"]} if args[1] == "send" else data

    with pytest.raises(ValueError, match=r"bellhop send answered with warnings"):
        check_readiness(worker.directory, worker.attempt, worker.deadline, warned)
    assert worker.check().state == "waiting"
    assert len(worker.keys) == 2
    assert len(set(worker.keys)) == 1
    assert worker.answer().state == "ready"


def test_null_warnings_count_as_none(worker: Worker) -> None:
    def unset(args: tuple[str, ...]) -> JSON:
        data = worker.call(args)
        return {**data, "warnings": None} if args == ("callboard", "who", "--json") else data

    assert check_readiness(worker.directory, worker.attempt, worker.deadline, unset) == Readiness(
        "waiting", "waiting for startup reply", worker.sid
    )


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
    with pytest.raises(ValueError, match="unexpected startup message state"):
        worker.check()
    worker.confirmation = "sent"
    assert worker.check() == Readiness(
        "failed", "startup delivery was not confirmed by deadline", worker.sid
    )


@pytest.mark.parametrize("worker", ["claude"], indirect=True)
def test_claude_socket_route_needs_confirmed_delivery_and_answer(worker: Worker) -> None:
    worker.routes[0]["route"] = "claude-socket"
    worker.confirmation = "sent"
    assert worker.check().state == "waiting"
    assert worker.answer().state == "waiting"
    worker.confirmation = "confirmed"
    assert worker.check().state == "ready"


@pytest.mark.parametrize("worker", ["claude"], indirect=True)
def test_claude_report_cannot_name_the_launcher_host(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = recover_launch(worker.directory, worker.attempt)
    assert launch is not None
    host = worker.table[worker.native].parent
    worker.report["process"]["pid"] = host
    host_first = replace(
        launch, processes=tuple(sorted(launch.processes, key=lambda pin: pin.pid != host))
    )
    monkeypatch.setattr(attempt_readiness, "recover_launch", lambda *_: host_first)
    assert worker.check() == Readiness(
        "failed", "native session does not uniquely match the pinned harness process", None
    )
    assert worker.keys == []


def test_joined_worker_with_unreadable_report_past_deadline_recovers_as_ready(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def troubled(args: tuple[str, ...]) -> JSON:
        data = worker.call(args)
        if args == ("hooklinesinker", "sessions", "--json"):
            return {**data, "problems": [{"message": "unrelated session problem"}]}
        return data

    with pytest.raises(ValueError, match=r"hooklinesinker sessions answered with problems"):
        check_readiness(worker.directory, worker.attempt, worker.deadline, troubled)

    monkeypatch.setattr(time, "time", lambda: worker.deadline + 10)
    try:
        unreadable = check_readiness(worker.directory, worker.attempt, worker.deadline, troubled)
    except ValueError:
        pass
    else:
        assert unreadable.state == "waiting"

    started = worker.check()
    assert started == Readiness("waiting", "waiting for startup reply", worker.sid)
    assert worker.answer() == Readiness("ready", "startup reply verified", worker.sid)


@pytest.mark.parametrize("worker", ["pi"], indirect=True)
@pytest.mark.parametrize(
    ("service_name", "failure_kind"),
    [
        ("hooklinesinker", "problems"),
        ("callboard", "warnings"),
        ("bellhop", "error"),
        ("hooklinesinker", "timeout"),
    ],
)
def test_unreadable_report_past_deadline_keeps_waiting_until_clean_check(
    worker: Worker,
    monkeypatch: pytest.MonkeyPatch,
    service_name: str,
    failure_kind: str,
) -> None:
    def failing(args: tuple[str, ...]) -> JSON:
        data = worker.call(args)
        if args[0] != service_name:
            return data
        if failure_kind == "problems":
            return {**data, "problems": [{"message": "unrelated session problem"}]}
        if failure_kind == "warnings":
            return {**data, "warnings": ["transient warning"]}
        if failure_kind == "error":
            raise subprocess.CalledProcessError(1, args)
        raise subprocess.TimeoutExpired(args, 12)

    monkeypatch.setattr(time, "time", lambda: worker.deadline + 10)
    with pytest.raises((ValueError, subprocess.SubprocessError)):
        check_readiness(worker.directory, worker.attempt, worker.deadline, failing)

    with transaction(worker.directory, initialize=False, read_only=True) as db:
        saved = attempt_readiness.saved_exchange(db, worker.attempt)
    assert saved is not None and saved.failure is None and saved.result().state == "waiting"

    worker.people.clear()
    assert worker.check() == Readiness("failed", "no verified join by deadline", None)


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_route_mismatch_past_deadline_fails_at_once(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker.people[0]["route"] = str(uuid4())
    worker.report["session"]["id"] = str(uuid4())
    monkeypatch.setattr(time, "time", lambda: worker.deadline + 10)
    failed = worker.check()
    assert failed.state == "failed"
    assert "does not uniquely match" in failed.detail


@pytest.mark.parametrize("worker", ["pi"], indirect=True)
def test_already_failed_attempt_stays_failed_with_unreadable_report(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker.people.clear()
    monkeypatch.setattr(time, "time", lambda: worker.deadline + 10)
    assert worker.check() == Readiness("failed", "no verified join by deadline", None)

    def unreadable(args: tuple[str, ...]) -> JSON:
        raise subprocess.TimeoutExpired(args, 12)

    assert check_readiness(worker.directory, worker.attempt, worker.deadline, unreadable) == (
        Readiness("failed", "no verified join by deadline", None)
    )


@pytest.mark.parametrize("worker", ["claude"], indirect=True)
@pytest.mark.parametrize("answered", [True, False])
def test_late_delivery_confirmation_grants_answer_window_once(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    worker.routes[0]["route"] = "claude-socket"
    worker.confirmation = "sent"
    assert worker.check() == Readiness("waiting", "waiting for startup reply", worker.sid)

    monkeypatch.setattr(time, "time", lambda: worker.deadline + 10)
    worker.confirmation = "confirmed"
    assert worker.check() == Readiness("waiting", "waiting for startup reply", worker.sid)
    if answered:
        assert worker.answer() == Readiness("ready", "startup reply verified", worker.sid)
    else:
        monkeypatch.setattr(
            time, "time", lambda: worker.deadline + 10 + attempt_readiness.LATE_RECOVERY_GRACE
        )
        assert worker.check() == Readiness("failed", "startup reply timed out", worker.sid)


def test_unpinned_launch_still_fails_at_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = record_request(tmp_path, Request("project", "work", "lead", "profile", "Fixture"))
    attempt = begin_attempt(tmp_path, receipt).id
    deadline = int(time.time()) + 60
    assert check_readiness(tmp_path, attempt, deadline, lambda _: {}) == Readiness(
        "waiting", "waiting for joined session", None
    )
    monkeypatch.setattr(time, "time", lambda: deadline)
    assert check_readiness(tmp_path, attempt, deadline, lambda _: {}) == Readiness(
        "failed", "no verified join by deadline", None
    )


@pytest.mark.parametrize("worker", ["pi", "codex", "claude"], indirect=True)
@pytest.mark.parametrize("service_name", ["hooklinesinker", "bellhop", "callboard"])
def test_late_answer_while_reports_unreadable_across_deadline_still_recovers(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, service_name: str
) -> None:
    worker.confirmation = "sent"
    assert worker.check() == Readiness("waiting", "waiting for startup reply", worker.sid)

    def timed_out(args: tuple[str, ...]) -> JSON:
        if args[0] == service_name:
            raise subprocess.TimeoutExpired(args, 12)
        return worker.call(args)

    monkeypatch.setattr(time, "time", lambda: worker.deadline + 5)
    with pytest.raises(subprocess.TimeoutExpired):
        check_readiness(worker.directory, worker.attempt, worker.deadline, timed_out)

    with pytest.raises(ValueError, match="no matching startup challenge"):
        answer_startup(worker.directory, worker.attempt, "wrong-challenge", worker.call)

    assert worker.answer() == Readiness("waiting", "waiting for delivery confirmation", worker.sid)
    worker.confirmation = "confirmed"
    assert worker.check() == Readiness("ready", "startup reply verified", worker.sid)
