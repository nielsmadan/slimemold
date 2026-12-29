import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, ready_worker, request_shutdown
from slimemold import cli
from slimemold.commands import clock as _cmd_clock
from slimemold.commands import common as _cmd_common
from slimemold.diagnostics import queries
from slimemold.runtime.events import Sink
from slimemold.runtime.self_exit import Process, processes
from slimemold.runtime.store import Entry, Record
from slimemold.spores import (
    attempt_accept,
    attempt_checkout_cleanup,
    attempt_drop,
    attempt_exit,
    attempt_finish,
    attempt_origin,
    attempt_origin_acceptance,
    attempt_origin_finish,
    attempt_origin_shutdown,
    attempt_pulls,
    attempt_retire,
    attempt_shutdown,
    job_links,
    spore_checkout,
)
from slimemold.spores.attempt_finish import FinishReport, StoredObservation, finish_attempt
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.spores.origin_terminal import Identity, Pane, TerminalWitness
from spores.test_spore_sandbox import git, squash_on_origin


@dataclass(frozen=True)
class SandboxEnv:
    state: Path
    schedule: Path
    root: Path
    origin: Path
    env: dict[str, str]


@pytest.fixture
def sandbox_env(tmp_path: Path) -> Iterator[SandboxEnv]:
    with tempfile.TemporaryDirectory(prefix="spore-cleanup-", dir="/var/tmp") as storage:
        base = Path(storage).resolve()
        root = base / "checkouts"
        root.mkdir(mode=0o700)
        state = tmp_path / "clock"
        state.mkdir(mode=0o700)
        schedule = tmp_path / "jobs.schedule"
        schedule.write_text("# empty\n", encoding="utf-8")
        origin = tmp_path / "origin"
        origin.mkdir()
        git(origin, "init", "-b", "trunk")
        (origin / "README.md").write_text("hello\n", encoding="utf-8")
        git(origin, "add", "README.md")
        git(origin, "commit", "-m", "initial")
        env = {
            "PATH": os.defpath,
            "HOME": str(tmp_path),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        yield SandboxEnv(state, schedule, root, origin, env)


def _prepare_checkout(senv: SandboxEnv, attempt: str) -> Path:
    checkout = spore_checkout.prepare(
        senv.state, attempt, senv.root, senv.origin.as_uri(), "fixture-digest", senv.env
    )
    return checkout.path


def _make_accepted_closed_worker(
    senv: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    task: str,
    first_pid: int = 10,
    harness: str = "pi",
) -> tuple[Worker, str, Path]:
    worker = Worker(
        senv.state,
        harness,
        monkeypatch,
        task=task,
        first_process=(first_pid, STAMP),
    )
    checkout = _prepare_checkout(senv, worker.attempt)
    ready_worker(worker, monkeypatch)
    attempt_accept.accept_diagnosis(
        senv.state, worker.attempt, [["f1", "verified", "test-source"]], lambda: "lead"
    )
    receipt = finish_attempt(
        senv.state,
        FinishReport("diagnosed", "Completed diagnosis", {"f1": "verified"}),
        worker.call,
        StoredObservation(attempt_accept.observe_diagnosis),
    )
    assert request_shutdown(senv.state, receipt) == "requested"
    return worker, receipt, checkout


def _exit_worker(worker: Worker) -> None:
    worker.table = {
        1: Process(0, STAMP, "/init"),
        os.getpid(): Process(1, STAMP, "tool"),
    }


def _run_tick(
    senv: SandboxEnv,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    apply: bool = True,
) -> tuple[int, list[dict[str, object]], str]:
    monkeypatch.setenv("HOME", senv.env["HOME"])
    monkeypatch.setenv("PATH", senv.env["PATH"])
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", senv.env["GIT_CONFIG_GLOBAL"])
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", senv.env["GIT_CONFIG_NOSYSTEM"])
    argv = ["tick", "--schedule", str(senv.schedule), "--state-dir", str(senv.state)]
    if apply:
        argv.append("--apply")
    code = cli.main(argv)
    captured = capsys.readouterr()
    events = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    return code, events, captured.err


def _cleanup_events(events: list[dict[str, object]]) -> list[dict[str, object]]:
    return [e for e in events if e.get("event") == attempt_checkout_cleanup.EVENT]


@pytest.mark.parametrize("acknowledged", [False, True], ids=["requested", "accepted"])
def test_tick_removes_closed_sandboxed_checkout_after_worker_exits(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    acknowledged: bool,
) -> None:
    worker, receipt, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task=f"remove-after-exit-{int(acknowledged)}"
    )
    if acknowledged:
        with transaction(sandbox_env.state, initialize=False) as db:
            attempt_shutdown.mark_accepted(db, receipt)
    assert checkout.is_dir()

    _exit_worker(worker)
    code, events, err = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code == 0
    assert err == ""
    assert not checkout.exists()
    found = _cleanup_events(events)
    assert len(found) == 1
    assert found[0]["attempt"] == worker.attempt
    assert found[0]["target"] == worker.attempt
    assert found[0]["path"] == str(checkout)
    assert found[0]["status"] == "removed"
    projected = queries.action(Record(1, Entry(1, "run-1", None, "event", found[0])))
    assert (
        projected["action"],
        projected["target"],
        projected["outcome"],
        projected["outcome_class"],
    ) == (
        "spore-checkout-cleanup",
        worker.attempt,
        "removed",
        "ok",
    )
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        recorded = spore_checkout.recorded(db, worker.attempt)
        assert recorded is not None and recorded.state == "removed"
        assert db.execute(
            "SELECT finish_receipt FROM attempt_exits WHERE finish_receipt=?", (receipt,)
        ).fetchone() == (receipt,)

    code2, events2, err2 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code2 == 0
    assert err2 == ""
    assert _cleanup_events(events2) == []


def test_tick_keeps_checkout_with_unpushed_work_and_reports_once(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, receipt, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="unpushed-work"
    )
    git(checkout, "switch", "-c", "unpublished")
    (checkout / "draft.txt").write_text("do not lose\n", encoding="utf-8")
    git(checkout, "add", "draft.txt")
    git(checkout, "commit", "-m", "unpushed commit")

    _exit_worker(worker)
    code1, events1, err1 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code1 == 0
    assert err1 == ""
    assert checkout.is_dir()
    assert (checkout / "draft.txt").read_text(encoding="utf-8") == "do not lose\n"
    found1 = _cleanup_events(events1)
    assert len(found1) == 1
    assert found1[0]["attempt"] == worker.attempt
    assert found1[0]["target"] == worker.attempt
    assert found1[0]["path"] == str(checkout)
    assert found1[0]["status"] == "retained"
    assert "refs/heads/unpublished" in str(found1[0]["reason"])
    projected = queries.action(Record(2, Entry(2, "run-1", None, "event", found1[0])))
    assert (projected["outcome"], projected["outcome_class"], projected["target"]) == (
        "retained",
        "skipped",
        worker.attempt,
    )
    assert "refs/heads/unpublished" in str(projected["detail"])

    code2, events2, err2 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code2 == 0
    assert err2 == ""
    assert checkout.is_dir()
    assert _cleanup_events(events2) == []

    # Manual `spore close` still works once the unpushed work is pushed.
    git(checkout, "push", "origin", "unpublished")
    assert attempt_shutdown.close_spore(sandbox_env.state, receipt, lambda: "lead") == "exited"
    manual = spore_checkout.cleanup(
        sandbox_env.state, worker.attempt, sandbox_env.env, accepted=True
    )
    assert manual == {"path": str(checkout), "state": "removed"}
    assert not checkout.exists()


def test_tick_keeps_checkout_with_mismatched_identity_and_reports_once(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="identity-mismatch"
    )
    backup = checkout.with_suffix(".original")
    checkout.rename(backup)
    checkout.mkdir(mode=0o700)
    (checkout / "sentinel").write_text("keep\n", encoding="utf-8")

    _exit_worker(worker)
    code1, events1, err1 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code1 == 0
    assert err1 == ""
    assert (checkout / "sentinel").read_text(encoding="utf-8") == "keep\n"
    found1 = _cleanup_events(events1)
    assert len(found1) == 1
    assert found1[0]["attempt"] == worker.attempt
    assert found1[0]["status"] == "retained"
    assert "changed identity" in str(found1[0]["reason"])

    code2, events2, err2 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code2 == 0
    assert err2 == ""
    assert (checkout / "sentinel").is_file()
    assert _cleanup_events(events2) == []


def test_tick_keeps_dropped_worker_checkouts_while_cleaning_accepted(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dropped_closed = Worker(
        sandbox_env.state,
        "pi",
        monkeypatch,
        task="dropped-closed",
        first_process=(10, STAMP),
    )
    dropped_closed_dir = _prepare_checkout(sandbox_env, dropped_closed.attempt)
    ready_worker(dropped_closed, monkeypatch)
    decision = attempt_drop.record_drop(
        sandbox_env.state, dropped_closed.attempt, "superseded", lambda: "lead"
    )
    dropped_receipt = finish_attempt(
        sandbox_env.state,
        FinishReport("dropped", "Dropped by lead", {"decision": decision}),
        dropped_closed.call,
        lambda task: attempt_drop.observe_drop(sandbox_env.state, task),
    )
    assert request_shutdown(sandbox_env.state, dropped_receipt) == "requested"

    dropped_retired = Worker(
        sandbox_env.state,
        "pi",
        monkeypatch,
        task="dropped-retired",
        first_process=(20, STAMP),
    )
    dropped_retired_dir = _prepare_checkout(sandbox_env, dropped_retired.attempt)
    ready_worker(dropped_retired, monkeypatch)
    attempt_drop.record_drop(
        sandbox_env.state, dropped_retired.attempt, "cancelled", lambda: "lead"
    )
    attempt_retire.retire(sandbox_env.state, dropped_retired.attempt, lambda: "lead")

    accepted_worker, _, accepted_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="accepted-control", first_pid=30
    )

    # All three workers exit.
    empty_table = {
        1: Process(0, STAMP, "/init"),
        os.getpid(): Process(1, STAMP, "tool"),
    }
    monkeypatch.setattr(attempt_exit, "processes", lambda: empty_table)

    code, events, err = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code == 0
    assert err == ""
    assert not accepted_dir.exists()
    assert dropped_closed_dir.is_dir()
    assert dropped_retired_dir.is_dir()
    found = _cleanup_events(events)
    assert len(found) == 1
    assert found[0]["attempt"] == accepted_worker.attempt
    assert found[0]["status"] == "removed"


def test_tick_keeps_checkout_while_worker_alive_then_removes_after_exit(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="alive-then-gone"
    )

    code1, events1, err1 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code1 == 0
    assert err1 == ""
    assert checkout.is_dir()
    assert _cleanup_events(events1) == []

    _exit_worker(worker)
    code2, events2, err2 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code2 == 0
    assert err2 == ""
    assert not checkout.exists()
    found2 = _cleanup_events(events2)
    assert len(found2) == 1
    assert found2[0]["attempt"] == worker.attempt
    assert found2[0]["status"] == "removed"


def test_tick_keeps_failed_start_and_uncertain_exit_checkouts(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    failed_req = record_request(
        sandbox_env.state, Request("project", "failed-start", "lead", "profile", "Brief")
    )
    failed_attempt = begin_attempt(sandbox_env.state, failed_req).id
    failed_checkout = _prepare_checkout(sandbox_env, failed_attempt)
    with transaction(sandbox_env.state, initialize=False) as db:
        db.execute(
            "UPDATE attempt_checkouts SET state='preparing' WHERE attempt_id=?",
            (failed_attempt,),
        )

    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="uncertain-exit", first_pid=40
    )

    # Incomplete process table (missing observer PID) makes exit uncertain.
    monkeypatch.setattr(attempt_exit, "processes", lambda: {1: Process(0, STAMP, "/init")})
    code1, events1, err1 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code1 == 0
    assert err1 == ""
    assert checkout.is_dir()
    assert failed_checkout.is_dir()
    assert _cleanup_events(events1) == []

    # Once process observation recovers and proves worker gone, next tick cleans it up.
    _exit_worker(worker)
    monkeypatch.setattr(attempt_exit, "processes", lambda: worker.table)
    code2, events2, err2 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code2 == 0
    assert err2 == ""
    assert not checkout.exists()
    assert failed_checkout.is_dir()
    found2 = _cleanup_events(events2)
    assert len(found2) == 1
    assert found2[0]["attempt"] == worker.attempt
    assert found2[0]["status"] == "removed"


def test_tick_preview_does_not_remove_checkout(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(sandbox_env, monkeypatch, task="preview")
    _exit_worker(worker)

    code, events, err = _run_tick(sandbox_env, capsys, monkeypatch, apply=False)
    assert code == 0
    assert err == ""
    assert checkout.is_dir()
    assert _cleanup_events(events) == []

    code2, events2, err2 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code2 == 0
    assert err2 == ""
    assert not checkout.exists()
    found = _cleanup_events(events2)
    assert len(found) == 1
    assert found[0]["attempt"] == worker.attempt
    assert found[0]["status"] == "removed"


def test_isolation_budget_and_contention_retry(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, first_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="iso-first", first_pid=50
    )
    second, _, second_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="iso-second", first_pid=60
    )
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda: empty_table)

    # First: transient lock contention retries on next tick without recording refusal.
    emitted: list[str] = []
    sink = Sink(emit=emitted.append)
    calls: list[str] = []

    def busy_first(
        directory: Path, attempt: str, env: dict[str, str], *, accepted: bool = False
    ) -> dict[str, str] | None:
        calls.append(attempt)
        if attempt == min(first.attempt, second.attempt):
            raise BlockingIOError("checkout lock busy")
        return spore_checkout.cleanup(directory, attempt, env, accepted=accepted)

    events = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, sink=sink, cleanup=busy_first
    )
    earlier = min(first.attempt, second.attempt)
    later = max(first.attempt, second.attempt)
    later_dir = first_dir if later == first.attempt else second_dir
    earlier_dir = first_dir if earlier == first.attempt else second_dir
    assert len(events) == 1
    assert events[0]["attempt"] == later
    assert events[0]["status"] == "removed"
    assert not later_dir.exists()
    assert earlier_dir.is_dir()

    # Budget of 0 stops immediately without running cleanup.
    assert (
        attempt_checkout_cleanup.cleanup_closed_checkouts(
            sandbox_env.state, sandbox_env.env, sink=sink, timeout=0.0
        )
        == []
    )
    assert earlier_dir.is_dir()

    # Next tick with normal budget cleans up the previously contended checkout.
    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, sink=sink
    )
    assert len(events2) == 1
    assert events2[0]["attempt"] == earlier
    assert events2[0]["status"] == "removed"
    assert not earlier_dir.exists()


def test_budget_stops_after_slow_folder_and_finishes_on_next_tick(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, first_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="budget-one", first_pid=70
    )
    second, _, second_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="budget-two", first_pid=80
    )
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda: empty_table)

    clock_value = 0.0

    def fake_monotonic() -> float:
        return clock_value

    def slow_cleanup(
        directory: Path, attempt: str, env: dict[str, str], *, accepted: bool = False
    ) -> dict[str, str] | None:
        nonlocal clock_value
        result = spore_checkout.cleanup(directory, attempt, env, accepted=accepted)
        clock_value += 35.0
        return result

    events1 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state,
        sandbox_env.env,
        monotonic=fake_monotonic,
        timeout=30.0,
        cleanup=slow_cleanup,
    )
    assert len(events1) == 1
    remaining_dirs = [d for d in (first_dir, second_dir) if d.exists()]
    assert len(remaining_dirs) == 1

    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state,
        sandbox_env.env,
        monotonic=fake_monotonic,
        timeout=30.0,
        cleanup=slow_cleanup,
    )
    assert len(events2) == 1
    assert not first_dir.exists()
    assert not second_dir.exists()
    assert {events1[0]["attempt"], events2[0]["attempt"]} == {first.attempt, second.attempt}


def test_one_failure_does_not_block_other_checkouts_and_preserves_store_compatibility(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, first_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="fail-one", first_pid=90
    )
    second, _, second_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="pass-two", first_pid=100
    )
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda: empty_table)

    (first_dir / "untracked.txt").write_text("keep\n", encoding="utf-8")

    events = attempt_checkout_cleanup.cleanup_closed_checkouts(sandbox_env.state, sandbox_env.env)
    by_attempt = {str(e["attempt"]): e for e in events}
    assert by_attempt[first.attempt]["status"] == "retained"
    assert by_attempt[second.attempt]["status"] == "removed"
    assert (first_dir / "untracked.txt").is_file()
    assert not second_dir.exists()

    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        checkout_cols = [
            row[1] for row in db.execute("PRAGMA table_info(attempt_checkouts)").fetchall()
        ]
        shutdown_cols = [
            row[1] for row in db.execute("PRAGMA table_info(attempt_shutdowns)").fetchall()
        ]
        exit_cols = [row[1] for row in db.execute("PRAGMA table_info(attempt_exits)").fetchall()]
    assert checkout_cols == [
        "attempt_id",
        "root",
        "repository",
        "launcher_digest",
        "root_device",
        "root_inode",
        "device",
        "inode",
        "state",
    ]
    assert shutdown_cols == ["finish_receipt", "accepted"]
    assert exit_cols == ["finish_receipt"]
    snapshot = read_snapshot(sandbox_env.state)
    assert snapshot is not None
    assert len(snapshot["attempts"]) == 2


def test_job_attempts_are_skipped_by_spore_checkout_cleanup(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="job-linked", first_pid=110
    )
    spore_worker, _, spore_checkout_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="regular-spore", first_pid=120
    )
    with transaction(sandbox_env.state, initialize=False) as db:
        db.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {job_links.TABLE} (
                attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
                run_id TEXT NOT NULL,
                receipt TEXT NOT NULL,
                job TEXT NOT NULL,
                try_number INTEGER NOT NULL,
                last_result_path TEXT,
                input_path TEXT
            ) STRICT
            """
        )
        db.execute(
            "INSERT INTO job_run_attempts VALUES (?, ?, ?, ?, 1, NULL, NULL)",
            (worker.attempt, uuid4().hex, worker.receipt, "nightly"),
        )
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda: empty_table)

    events = attempt_checkout_cleanup.cleanup_closed_checkouts(sandbox_env.state, sandbox_env.env)
    assert len(events) == 1
    assert events[0]["attempt"] == spore_worker.attempt
    assert events[0]["status"] == "removed"
    assert not spore_checkout_dir.exists()
    assert checkout.is_dir()


def test_unexpected_cleanup_error_is_reported_once_without_blocking_others(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, first_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="err-one", first_pid=130
    )
    second, _, second_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="err-two", first_pid=140
    )
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda: empty_table)
    failing = min(first.attempt, second.attempt)
    succeeding = max(first.attempt, second.attempt)
    failing_dir = first_dir if failing == first.attempt else second_dir
    succeeding_dir = first_dir if succeeding == first.attempt else second_dir

    def raise_for_one(
        directory: Path, attempt: str, env: dict[str, str], *, accepted: bool = False
    ) -> dict[str, str] | None:
        if attempt == failing:
            raise ValueError("worker checkout lock is not private")
        return spore_checkout.cleanup(directory, attempt, env, accepted=accepted)

    events1 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, cleanup=raise_for_one
    )
    by_attempt = {str(e["attempt"]): e for e in events1}
    assert by_attempt[failing]["status"] == "retained"
    assert "worker checkout lock is not private" in str(by_attempt[failing]["reason"])
    assert by_attempt[succeeding]["status"] == "removed"
    assert failing_dir.is_dir()
    assert not succeeding_dir.exists()

    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, cleanup=raise_for_one
    )
    assert events2 == []
    assert failing_dir.is_dir()


def _seed_origin_attempt(
    senv: SandboxEnv,
    *,
    task: str,
    kind: str,
    with_witness: bool,
    accepted: bool,
) -> tuple[str, Path]:
    req = record_request(senv.state, Request("project", task, "lead", "native", "Brief"))
    attempt = begin_attempt(senv.state, req).id
    checkout = _prepare_checkout(senv, attempt)
    name = f"spore-{attempt}"
    start = attempt_origin.OriginStart(
        attempt, (name, "antigravity", attempt), int(time.time()) + 60
    )
    if with_witness:
        witness = TerminalWitness(
            socket=senv.state / f"{attempt}.tmux",
            source=(1, 2),
            server_birth_us=123_455_000_000,
            pane=Pane(
                session=b"$0",
                pane=b"%1",
                process=Identity(pid=999991, parent=999990, birth_us=123_456_000_000),
                name=name,
            ),
            native=Identity(pid=999992, parent=999991, birth_us=123_457_000_000),
            image="/usr/bin/env",
        )
    with transaction(senv.state, initialize=False) as db:
        attempt_origin.reserve(db, senv.state, start, app_home=senv.state / "agy")
    if with_witness:
        attempt_origin.remember(senv.state, attempt, witness)
    with transaction(senv.state, initialize=False) as db:
        db.execute(
            "UPDATE attempt_origin_starts SET pid=?, started_at=?, native_session_id=? "
            "WHERE attempt_id=?",
            (999992, 123457, str(uuid4()), attempt),
        )
        if accepted:
            task_obj = attempt_finish.Task(attempt, "project", task, "lead")
            attempt_origin_acceptance.save_acceptance(
                db, task_obj, "diagnosed", json.dumps({"f1": ["ok", "src"]})
            )
        receipt = uuid4().hex
        db.execute(attempt_origin_finish.SCHEMA)
        if kind == "close":
            report = json.dumps(
                {"outcome": "diagnosed", "summary": "done", "evidence": {"f1": "ok"}},
                sort_keys=True,
            )
            db.execute(
                "INSERT INTO attempt_origin_finish_exchanges "
                "(attempt_id, challenge, body, deadline, message_id, pin, report, report_length, "
                "report_digest, receipt) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    attempt,
                    uuid4().hex,
                    "body",
                    9999999999,
                    uuid4().hex,
                    "present",
                    report,
                    len(report),
                    "0" * 64,
                    receipt,
                ),
            )
        db.execute(attempt_origin_shutdown.SCHEMA)
        db.execute(
            "INSERT INTO attempt_origin_shutdowns(attempt_id, receipt, kind, submission) "
            "VALUES (?, ?, ?, 'submitted')",
            (attempt, receipt, kind),
        )
    return attempt, checkout


def test_tick_removes_closed_antigravity_origin_checkout_and_skips_uncertain_or_retired(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed_attempt, closed_dir = _seed_origin_attempt(
        sandbox_env, task="agy-closed", kind="close", with_witness=True, accepted=True
    )
    uncertain_attempt, uncertain_dir = _seed_origin_attempt(
        sandbox_env, task="agy-uncertain", kind="close", with_witness=False, accepted=True
    )
    retired_attempt, retired_dir = _seed_origin_attempt(
        sandbox_env, task="agy-retired", kind="retire", with_witness=True, accepted=False
    )

    monkeypatch.setattr(
        attempt_origin_shutdown,
        "observe",
        lambda _witness: attempt_origin_shutdown.Processes("gone", "gone", "gone"),
    )

    events = attempt_checkout_cleanup.cleanup_closed_checkouts(sandbox_env.state, sandbox_env.env)
    assert len(events) == 1
    assert events[0]["attempt"] == closed_attempt
    assert events[0]["status"] == "removed"
    assert not closed_dir.exists()
    assert uncertain_dir.is_dir()
    assert retired_dir.is_dir()
    assert closed_attempt not in (uncertain_attempt, retired_attempt)
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        row = db.execute(
            "SELECT exited_at FROM attempt_origin_shutdowns WHERE attempt_id=?",
            (closed_attempt,),
        ).fetchone()
        assert row is not None and row[0] is not None


def test_real_process_close_requested_then_tick_removes_folder(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (sandbox_env.origin / ".gitignore").write_text("build/\n", encoding="utf-8")
    git(sandbox_env.origin, "add", ".gitignore")
    git(sandbox_env.origin, "commit", "-m", "ignore build output")

    worker = Worker(sandbox_env.state, "pi", monkeypatch, task="real-end-to-end")
    checkout = _prepare_checkout(sandbox_env, worker.attempt)
    ready_worker(worker, monkeypatch)
    squash_on_origin(checkout, sandbox_env.origin)
    (checkout / "build").mkdir()
    (checkout / "build/large-artifact.bin").write_text("ignored build output", encoding="utf-8")
    attempt_accept.accept_diagnosis(
        sandbox_env.state, worker.attempt, [["f1", "verified", "real-source"]], lambda: "lead"
    )
    finish_receipt = finish_attempt(
        sandbox_env.state,
        FinishReport("diagnosed", "Completed task", {"f1": "verified"}),
        worker.call,
        StoredObservation(attempt_accept.observe_diagnosis),
    )

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        live_table = processes()
        assert proc.pid in live_table
        started_at = int(live_table[proc.pid].start.timestamp())
        with transaction(sandbox_env.state, initialize=False) as db:
            db.execute(
                "UPDATE attempt_processes SET pid=?, started_at=? WHERE attempt_id=?",
                (proc.pid, started_at, worker.attempt),
            )
        monkeypatch.setattr(attempt_exit, "processes", processes)

        monkeypatch.setenv("XDG_STATE_HOME", str(sandbox_env.state.parent.parent))
        monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda _arg: sandbox_env.state)
        monkeypatch.setattr(_cmd_common, "calling_agent", lambda *_a: "lead")
        monkeypatch.setattr(attempt_shutdown, "close_gap", lambda *_a: None)

        assert cli.main(["spore", "close", finish_receipt]) == 0
        close_out = json.loads(capsys.readouterr().out)
        assert close_out == {"receipt": finish_receipt, "state": "requested"}
        assert checkout.is_dir()

        proc.terminate()
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert checkout.is_dir()
    code, events, err = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code == 0
    assert err == ""
    assert not checkout.exists()
    found = _cleanup_events(events)
    assert len(found) == 1
    assert found[0]["attempt"] == worker.attempt
    assert found[0]["path"] == str(checkout)
    assert found[0]["status"] == "removed"


def test_merged_outcome_cleaned_for_standard_and_antigravity_origin(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = Worker(
        sandbox_env.state, "pi", monkeypatch, task="merged-std", first_process=(200, STAMP)
    )
    std_checkout = _prepare_checkout(sandbox_env, worker.attempt)
    ready_worker(worker, monkeypatch)
    pr_url = "https://github.com/example/widgets/pull/7"
    merge_sha = "a" * 40
    with transaction(sandbox_env.state, initialize=False) as db:
        db.execute(attempt_pulls.SCHEMA)
        db.execute(
            "INSERT INTO attempt_pulls (attempt_id, repo, number) VALUES (?, 'example/widgets', 7)",
            (worker.attempt,),
        )
        attempt_accept.save_acceptance(
            db,
            attempt_finish.Task(worker.attempt, "project", "merged-std", "lead"),
            "merged",
            json.dumps({pr_url: merge_sha}, sort_keys=True),
        )
    receipt = finish_attempt(
        sandbox_env.state,
        FinishReport("merged", "Merged PR", {pr_url: merge_sha}),
        worker.call,
        StoredObservation(attempt_accept.observe_merged_acceptance),
    )
    assert request_shutdown(sandbox_env.state, receipt) == "requested"

    agy_req = record_request(
        sandbox_env.state, Request("project", "merged-agy", "lead", "native", "Brief")
    )
    agy_attempt = begin_attempt(sandbox_env.state, agy_req).id
    agy_checkout = _prepare_checkout(sandbox_env, agy_attempt)
    name = f"spore-{agy_attempt}"
    start = attempt_origin.OriginStart(
        agy_attempt, (name, "antigravity", agy_attempt), int(time.time()) + 60
    )
    witness = TerminalWitness(
        socket=sandbox_env.state / f"{agy_attempt}.tmux",
        source=(1, 2),
        server_birth_us=123_455_000_000,
        pane=Pane(
            session=b"$0",
            pane=b"%1",
            process=Identity(pid=999993, parent=999990, birth_us=123_456_000_000),
            name=name,
        ),
        native=Identity(pid=999994, parent=999993, birth_us=123_457_000_000),
        image="/usr/bin/env",
    )
    with transaction(sandbox_env.state, initialize=False) as db:
        attempt_origin.reserve(db, sandbox_env.state, start, app_home=sandbox_env.state / "agy")
    attempt_origin.remember(sandbox_env.state, agy_attempt, witness)
    agy_receipt = uuid4().hex
    agy_report = json.dumps(
        {"outcome": "merged", "summary": "Merged PR", "evidence": {pr_url: merge_sha}},
        sort_keys=True,
    )
    with transaction(sandbox_env.state, initialize=False) as db:
        db.execute(
            "UPDATE attempt_origin_starts SET native_session_id=? WHERE attempt_id=?",
            (str(uuid4()), agy_attempt),
        )
        attempt_origin_acceptance.save_acceptance(
            db,
            attempt_finish.Task(agy_attempt, "project", "merged-agy", "lead"),
            "merged",
            json.dumps({pr_url: merge_sha}, sort_keys=True),
        )
        db.execute(attempt_origin_finish.SCHEMA)
        db.execute(
            "INSERT INTO attempt_origin_finish_exchanges "
            "(attempt_id, challenge, body, deadline, message_id, pin, report, report_length, "
            "report_digest, receipt) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                agy_attempt,
                uuid4().hex,
                "body",
                9999999999,
                uuid4().hex,
                "present",
                agy_report,
                len(agy_report),
                "0" * 64,
                agy_receipt,
            ),
        )
        db.execute(attempt_origin_shutdown.SCHEMA)
        db.execute(
            "INSERT INTO attempt_origin_shutdowns(attempt_id, receipt, kind, submission) "
            "VALUES (?, ?, 'close', 'submitted')",
            (agy_attempt, agy_receipt),
        )

    _exit_worker(worker)
    monkeypatch.setattr(
        attempt_origin_shutdown,
        "observe",
        lambda _w: attempt_origin_shutdown.Processes("gone", "gone", "gone"),
    )
    events = attempt_checkout_cleanup.cleanup_closed_checkouts(sandbox_env.state, sandbox_env.env)
    assert {(e["attempt"], e["status"]) for e in events} == {
        (worker.attempt, "removed"),
        (agy_attempt, "removed"),
    }
    assert not std_checkout.exists()
    assert not agy_checkout.exists()


def test_transient_clone_failure_retries_then_reports_once_or_recovers(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recovering, _, rec_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="transient-recover", first_pid=210
    )
    failing, _, fail_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="transient-giveup", first_pid=220
    )
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda: empty_table)

    tick_num = 0

    def flaky_cleanup(
        directory: Path, attempt: str, env: dict[str, str], *, accepted: bool = False
    ) -> dict[str, str] | None:
        if attempt == recovering.attempt and tick_num >= 2:
            return spore_checkout.cleanup(directory, attempt, env, accepted=accepted)
        path = rec_dir if attempt == recovering.attempt else fail_dir
        return {
            "path": str(path),
            "state": "retained",
            "detail": (
                "Git could not clone the configured worker repository. "
                "Git timed out while checking the worker checkout or its configured origin"
            ),
        }

    # Tick 1: both fail transiently -> neither is reported yet, both folders stay.
    tick_num = 1
    assert (
        attempt_checkout_cleanup.cleanup_closed_checkouts(
            sandbox_env.state, sandbox_env.env, now=lambda: 1000.0, cleanup=flaky_cleanup
        )
        == []
    )
    assert rec_dir.is_dir() and fail_dir.is_dir()

    # Tick 2: recovering succeeds and is removed; failing fails attempt 2/3 (still silent).
    tick_num = 2
    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, now=lambda: 1300.0, cleanup=flaky_cleanup
    )
    assert len(events2) == 1
    assert events2[0]["attempt"] == recovering.attempt
    assert events2[0]["status"] == "removed"
    assert not rec_dir.exists()
    assert fail_dir.is_dir()

    # Tick 3: failing hits attempt 3/3 -> reported once as retained.
    tick_num = 3
    events3 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, now=lambda: 1600.0, cleanup=flaky_cleanup
    )
    assert len(events3) == 1
    assert events3[0]["attempt"] == failing.attempt
    assert events3[0]["status"] == "retained"
    assert fail_dir.is_dir()

    # Tick 4: failing is now recorded as terminal -> skipped, zero events.
    tick_num = 4
    assert (
        attempt_checkout_cleanup.cleanup_closed_checkouts(
            sandbox_env.state, sandbox_env.env, now=lambda: 1900.0, cleanup=flaky_cleanup
        )
        == []
    )
    assert fail_dir.is_dir()


def test_checkout_cleanup_env_preserves_credentials_safely(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = _cmd_common.ClockPaths(
        sandbox_env.state.parent,
        sandbox_env.state.parent,
        sandbox_env.state,
        {"HOME": "/service/home", "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
    )
    expected = "fixture-cred-value"
    custom_git = str(sandbox_env.state.parent / "custom-gitconfig")
    monkeypatch.setenv("GH_TOKEN", expected)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", custom_git)
    monkeypatch.setenv("SSH_AUTH_SOCK", str(sandbox_env.state.parent / "agent.sock"))
    monkeypatch.setenv("XDG_STATE_HOME", str(sandbox_env.state.parent / "override-state"))
    monkeypatch.setenv("TMPDIR", str(sandbox_env.state.parent / "override-tmp"))
    monkeypatch.setenv("PYTHONPATH", str(sandbox_env.state.parent / "override-py"))

    service_env = _cmd_clock._checkout_cleanup_env(paths, as_clock=True)
    assert service_env["GH_TOKEN"] == expected
    assert service_env["HOME"] == "/service/home"
    assert service_env["PATH"] == "/usr/bin:/bin"
    assert "GIT_CONFIG_GLOBAL" not in service_env
    assert "SSH_AUTH_SOCK" not in service_env
    assert "XDG_STATE_HOME" not in service_env
    assert "TMPDIR" not in service_env
    assert "PYTHONPATH" not in service_env

    interactive_env = _cmd_clock._checkout_cleanup_env(paths, as_clock=False)
    assert interactive_env["GH_TOKEN"] == expected
    assert interactive_env["GIT_CONFIG_GLOBAL"] == custom_git

    seen_envs: list[dict[str, str]] = []
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="env-forward", first_pid=230
    )
    _exit_worker(worker)

    real_cleanup = spore_checkout.cleanup

    def capture_cleanup(
        directory: Path, attempt: str, env: dict[str, str], *, accepted: bool = False
    ) -> dict[str, str] | None:
        seen_envs.append(dict(env))
        return real_cleanup(directory, attempt, env, accepted=accepted)

    monkeypatch.setattr(spore_checkout, "cleanup", capture_cleanup)
    code, events, err = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code == 0 and err == ""
    assert not checkout.exists()
    assert len(_cleanup_events(events)) == 1
    assert len(seen_envs) == 1
    assert seen_envs[0]["GH_TOKEN"] == expected
    assert seen_envs[0]["GIT_CONFIG_GLOBAL"] == os.devnull
