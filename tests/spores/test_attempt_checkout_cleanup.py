import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, ready_worker, request_shutdown
from fixtures.non_temp import non_temp_dir
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.diagnostics import queries
from slimemold.runtime.bounded_run import BoundedTimeoutError, Deadline, run_bounded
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
    with non_temp_dir("spore-cleanup-") as base:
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
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)

    code, events, err = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code == 0
    assert err == ""
    assert not accepted_dir.exists()
    assert dropped_closed_dir.is_dir()
    assert dropped_retired_dir.is_dir()
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        assert (
            db.execute(
                "SELECT exited_at FROM attempt_exit_times WHERE finish_receipt=?",
                (dropped_receipt,),
            ).fetchone()
            is not None
        )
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
    monkeypatch.setattr(
        attempt_exit, "processes", lambda *, timeout=3: {1: Process(0, STAMP, "/init")}
    )
    code1, events1, err1 = _run_tick(sandbox_env, capsys, monkeypatch, apply=True)
    assert code1 == 0
    assert err1 == ""
    assert checkout.is_dir()
    assert failed_checkout.is_dir()
    assert _cleanup_events(events1) == []

    # Once process observation recovers and proves worker gone, next tick cleans it up.
    _exit_worker(worker)
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: worker.table)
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
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)

    # First: transient lock contention retries on next tick without recording refusal.
    emitted: list[str] = []
    sink = Sink(emit=emitted.append)
    calls: list[str] = []

    def busy_first(
        directory: Path,
        attempt: str,
        env: Mapping[str, str],
        *,
        accepted: bool = False,
        deadline: Deadline | None = None,
    ) -> dict[str, str] | None:
        calls.append(attempt)
        if attempt == min(first.attempt, second.attempt):
            raise BlockingIOError("checkout lock busy")
        return spore_checkout.cleanup(directory, attempt, env, accepted=accepted, deadline=deadline)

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


def _write_git_wrapper(directory: Path, body: str) -> Path:
    real_git = shutil.which("git", path=os.defpath)
    assert real_git is not None
    wrapper = directory / "git"
    wrapper.write_text(f"#!/bin/sh\nREAL_GIT={real_git}\n{body}\n", encoding="utf-8")
    wrapper.chmod(0o700)
    return wrapper


def test_single_slow_clone_is_cut_off_within_budget_and_retried_next_tick(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="slow-clone", first_pid=70
    )
    _exit_worker(worker)

    bin_dir = tmp_path / "slow-clone-bin"
    bin_dir.mkdir(mode=0o700)
    _write_git_wrapper(
        bin_dir,
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "clone" ]; then\n'
        "    sleep 60\n"
        "    break\n"
        "  fi\n"
        "done\n"
        'exec "$REAL_GIT" "$@"',
    )
    slow_env = {**sandbox_env.env, "PATH": f"{bin_dir}:{sandbox_env.env['PATH']}"}

    started = time.monotonic()
    events1 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, timeout=2.0
    )
    elapsed = time.monotonic() - started
    assert events1 == []
    assert elapsed < 30
    assert checkout.is_dir()
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        recorded = spore_checkout.recorded(db, worker.attempt)
        assert recorded is not None and recorded.state == "ready"
        row = db.execute(
            "SELECT attempts, reported_at FROM attempt_checkout_cleanups WHERE attempt_id=?",
            (worker.attempt,),
        ).fetchone()
        assert row == (1, None)

    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, timeout=10.0
    )
    assert len(events2) == 1
    assert events2[0]["attempt"] == worker.attempt
    assert events2[0]["status"] == "removed"
    assert not checkout.exists()
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        assert (
            db.execute(
                "SELECT 1 FROM attempt_checkout_cleanups WHERE attempt_id=?",
                (worker.attempt,),
            ).fetchone()
            is None
        )


def _clone_origin_repo(source: Path, dest: Path) -> Path:
    git(source, "clone", "--bare", str(source), str(dest))
    return dest


def _retarget_checkout_repository(state: Path, attempt: str, repository: str) -> None:
    with transaction(state, initialize=False) as db:
        db.execute(
            "UPDATE attempt_checkouts SET repository=? WHERE attempt_id=?",
            (repository, attempt),
        )
    record_path = state / "checkouts" / f"{attempt}.json"
    if record_path.exists():
        data = json.loads(record_path.read_text())
        data["repository"] = repository
        record_path.write_text(json.dumps(data, sort_keys=True) + "\n")


def test_always_slow_first_candidate_rotates_behind_fast_and_reports_once_after_three_tries(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    slow_origin = _clone_origin_repo(sandbox_env.origin, tmp_path / "slow-origin")
    first, _, first_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="rotate-a", first_pid=71
    )
    second, _, second_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="rotate-b", first_pid=72
    )
    slow, fast = (first, second) if first.attempt < second.attempt else (second, first)
    slow_dir, fast_dir = (
        (first_dir, second_dir) if first.attempt < second.attempt else (second_dir, first_dir)
    )
    # Point the alphabetically first attempt at slow_origin so it starts at index 0.
    _retarget_checkout_repository(sandbox_env.state, slow.attempt, slow_origin.as_uri())
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)

    bin_dir = tmp_path / "selective-slow-bin"
    bin_dir.mkdir(mode=0o700)
    slow_marker = tmp_path / "slow-hit.txt"
    _write_git_wrapper(
        bin_dir,
        f'for arg in "$@"; do\n'
        f'  if [ "$arg" = "{slow_origin.as_uri()}" ]; then\n'
        f'    echo hit >> "{slow_marker}"\n'
        f"    sleep 60\n"
        f"    break\n"
        f"  fi\n"
        f"done\n"
        f'exec "$REAL_GIT" "$@"',
    )
    slow_env = {**sandbox_env.env, "PATH": f"{bin_dir}:{sandbox_env.env['PATH']}"}

    # Tick 1: slow is first, exhausts the budget -> recorded as try 1/3, neither removed.
    events1 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, now=lambda: 1000.0, timeout=2.0
    )
    assert events1 == []
    assert slow_dir.is_dir() and fast_dir.is_dir()
    assert len(slow_marker.read_text(encoding="utf-8").splitlines()) == 1

    # Tick 2: fast rotates ahead of slow and is removed; slow is now second so cutoff is not counted.
    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, now=lambda: 1300.0, timeout=8.0
    )
    assert len(events2) == 1
    assert events2[0]["attempt"] == fast.attempt
    assert events2[0]["status"] == "removed"
    assert not fast_dir.exists()
    assert slow_dir.is_dir()
    assert len(slow_marker.read_text(encoding="utf-8").splitlines()) == 2
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT attempts, reported_at FROM attempt_checkout_cleanups WHERE attempt_id=?",
            (slow.attempt,),
        ).fetchone() == (1, None)

    # Tick 3: slow has the full budget again -> try 2/3, still silent.
    events3 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, now=lambda: 1600.0, timeout=2.0
    )
    assert events3 == []
    assert slow_dir.is_dir()

    # Tick 4: slow has the full budget again -> try 3/3 -> reported once as retained.
    events4 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, now=lambda: 1900.0, timeout=2.0
    )
    assert len(events4) == 1
    assert events4[0]["attempt"] == slow.attempt
    assert events4[0]["status"] == "retained"
    assert events4[0]["path"] == str(slow_dir)
    assert "time limit" in str(events4[0]["reason"])
    assert slow_dir.is_dir()

    # Tick 5: slow is skipped without further logs.
    events5 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, now=lambda: 2200.0, timeout=2.0
    )
    assert events5 == []
    assert slow_dir.is_dir()

    # Manual `spore close` cleanup still removes it once Git runs normally.
    manual = spore_checkout.cleanup(sandbox_env.state, slow.attempt, sandbox_env.env, accepted=True)
    assert manual == {"path": str(slow_dir), "state": "removed"}
    assert not slow_dir.exists()


def test_later_candidate_cut_off_by_budget_leaves_no_record(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    slow_origin = _clone_origin_repo(sandbox_env.origin, tmp_path / "later-slow-origin")
    first, _, first_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="later-a", first_pid=73
    )
    second, _, second_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="later-b", first_pid=74
    )
    earlier, later = (first, second) if first.attempt < second.attempt else (second, first)
    earlier_dir, later_dir = (
        (first_dir, second_dir) if first.attempt < second.attempt else (second_dir, first_dir)
    )
    _retarget_checkout_repository(sandbox_env.state, later.attempt, slow_origin.as_uri())
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)

    bin_dir = tmp_path / "later-slow-bin"
    bin_dir.mkdir(mode=0o700)
    later_marker = tmp_path / "later-hit.txt"
    _write_git_wrapper(
        bin_dir,
        f'for arg in "$@"; do\n'
        f'  if [ "$arg" = "{slow_origin.as_uri()}" ]; then\n'
        f'    echo hit >> "{later_marker}"\n'
        f"    sleep 60\n"
        f"    break\n"
        f"  fi\n"
        f"done\n"
        f'exec "$REAL_GIT" "$@"',
    )
    slow_env = {**sandbox_env.env, "PATH": f"{bin_dir}:{sandbox_env.env['PATH']}"}

    events1 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, now=lambda: 1000.0, timeout=8.0
    )
    assert len(events1) == 1
    assert events1[0]["attempt"] == earlier.attempt
    assert events1[0]["status"] == "removed"
    assert not earlier_dir.exists()
    assert later_dir.is_dir()
    assert later_marker.exists()
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
            (attempt_checkout_cleanup.TABLE,),
        ).fetchone()

    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, now=lambda: 1300.0, timeout=10.0
    )
    assert len(events2) == 1
    assert events2[0]["attempt"] == later.attempt
    assert events2[0]["status"] == "removed"
    assert not later_dir.exists()


def test_alive_candidate_before_slow_does_not_prevent_rotation_and_failed_post_write_retries(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    slow_origin = _clone_origin_repo(sandbox_env.origin, tmp_path / "alive-slow-origin")
    workers = [
        _make_accepted_closed_worker(sandbox_env, monkeypatch, task=f"trio-{i}", first_pid=76 + i)
        for i in range(3)
    ]
    workers.sort(key=lambda entry: entry[0].attempt)
    (alive, _, alive_dir), (slow, _, slow_dir), (fast, _, fast_dir) = workers
    _retarget_checkout_repository(sandbox_env.state, slow.attempt, slow_origin.as_uri())
    # Keep `alive` running while `slow` and `fast` have exited.
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: alive.table)

    bin_dir = tmp_path / "alive-slow-bin"
    bin_dir.mkdir(mode=0o700)
    _write_git_wrapper(
        bin_dir,
        f'for arg in "$@"; do\n'
        f'  if [ "$arg" = "{slow_origin.as_uri()}" ]; then\n'
        f"    sleep 60\n"
        f"    break\n"
        f"  fi\n"
        f"done\n"
        f'exec "$REAL_GIT" "$@"',
    )
    slow_env = {**sandbox_env.env, "PATH": f"{bin_dir}:{sandbox_env.env['PATH']}"}

    # If the post-deadline timeout write fails, the sweep returns [] silently and next tick retries.
    logged: list[Exception] = []
    real_record = attempt_checkout_cleanup._record_refusal

    def failing_record(*_args: object, **_kwargs: object) -> bool:
        raise BlockingIOError("db locked")

    monkeypatch.setattr(attempt_checkout_cleanup, "_record_refusal", failing_record)
    assert (
        attempt_checkout_cleanup.cleanup_closed_checkouts(
            sandbox_env.state, slow_env, now=lambda: 900.0, timeout=2.0, error_log=logged.append
        )
        == []
    )
    assert logged == []
    assert alive_dir.is_dir() and slow_dir.is_dir() and fast_dir.is_dir()

    # With normal persistence, slow (after alive) gets try 1/3, rotating behind fast on next tick.
    monkeypatch.setattr(attempt_checkout_cleanup, "_record_refusal", real_record)
    assert (
        attempt_checkout_cleanup.cleanup_closed_checkouts(
            sandbox_env.state, slow_env, now=lambda: 1000.0, timeout=2.0, error_log=logged.append
        )
        == []
    )
    assert logged == []
    assert alive_dir.is_dir() and slow_dir.is_dir() and fast_dir.is_dir()

    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, now=lambda: 1300.0, timeout=8.0, error_log=logged.append
    )
    assert len(events2) == 1
    assert events2[0]["attempt"] == fast.attempt
    assert events2[0]["status"] == "removed"
    assert not fast_dir.exists()
    assert alive_dir.is_dir() and slow_dir.is_dir()
    assert logged == []


def test_completed_refusal_at_deadline_preserves_real_reason(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="refusal-at-deadline", first_pid=79
    )
    _exit_worker(worker)
    (checkout / "untracked.txt").write_text("keep\n", encoding="utf-8")

    clock_value = 0.0

    def expire_during_refusal(
        directory: Path,
        attempt: str,
        env: Mapping[str, str],
        *,
        accepted: bool = False,
        deadline: Deadline | None = None,
    ) -> dict[str, str] | None:
        nonlocal clock_value
        result = spore_checkout.cleanup(
            directory, attempt, env, accepted=accepted, deadline=deadline
        )
        clock_value = 40.0
        return result

    events = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state,
        sandbox_env.env,
        monotonic=lambda: clock_value,
        timeout=30.0,
        cleanup=expire_during_refusal,
    )
    assert len(events) == 1
    assert events[0]["attempt"] == worker.attempt
    assert events[0]["status"] == "retained"
    assert "uncommitted changes" in str(events[0]["reason"])
    assert checkout.is_dir()


def test_slow_verification_after_clone_never_authorises_deletion(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="slow-status", first_pid=75
    )
    _exit_worker(worker)

    bin_dir = tmp_path / "slow-status-bin"
    bin_dir.mkdir(mode=0o700)
    status_marker = tmp_path / "status-hit.txt"
    _write_git_wrapper(
        bin_dir,
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "status" ]; then\n'
        f'    echo hit > "{status_marker}"\n'
        "    sleep 60\n"
        "    break\n"
        "  fi\n"
        "done\n"
        'exec "$REAL_GIT" "$@"',
    )
    slow_env = {**sandbox_env.env, "PATH": f"{bin_dir}:{sandbox_env.env['PATH']}"}

    started = time.monotonic()
    events1 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, slow_env, timeout=8.0
    )
    elapsed = time.monotonic() - started
    assert events1 == []
    assert elapsed < 30
    assert status_marker.exists()
    assert checkout.is_dir()

    # Budget expiring right after verification and before remove must also keep the folder.
    clock_value = 0.0
    real_verify = spore_checkout.verify

    def expire_before_remove(item: spore_checkout.Checkout) -> None:
        nonlocal clock_value
        real_verify(item)
        clock_value = 10.0

    monkeypatch.setattr(spore_checkout, "verify", expire_before_remove)
    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state,
        sandbox_env.env,
        monotonic=lambda: clock_value,
        timeout=5.0,
    )
    assert events2 == []
    assert checkout.is_dir()

    monkeypatch.setattr(spore_checkout, "verify", real_verify)
    events3 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, timeout=10.0
    )
    assert len(events3) == 1
    assert events3[0]["attempt"] == worker.attempt
    assert events3[0]["status"] == "removed"
    assert not checkout.exists()


def test_removal_already_begun_finishes_cleanly_then_stops_before_next_candidate(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, first_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="budget-one", first_pid=80
    )
    second, _, second_dir = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="budget-two", first_pid=82
    )
    empty_table = {1: Process(0, STAMP, "/init"), os.getpid(): Process(1, STAMP, "tool")}
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)

    clock_value = 0.0
    real_remove = spore_checkout.remove

    def slow_remove(checkout: spore_checkout.Checkout, parent: int) -> None:
        nonlocal clock_value
        clock_value += 35.0
        real_remove(checkout, parent)

    monkeypatch.setattr(spore_checkout, "remove", slow_remove)
    events1 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state,
        sandbox_env.env,
        monotonic=lambda: clock_value,
        timeout=30.0,
    )
    assert len(events1) == 1
    assert events1[0]["status"] == "removed"
    removed_id = str(events1[0]["attempt"])
    removed_dir = first_dir if removed_id == first.attempt else second_dir
    kept_dir = second_dir if removed_id == first.attempt else first_dir
    assert not removed_dir.exists()
    assert kept_dir.is_dir()
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        rec = spore_checkout.recorded(db, removed_id)
        assert rec is not None and rec.state == "removed"

    events2 = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state,
        sandbox_env.env,
        monotonic=lambda: clock_value,
        timeout=30.0,
    )
    assert len(events2) == 1
    assert not first_dir.exists()
    assert not second_dir.exists()
    assert {events1[0]["attempt"], events2[0]["attempt"]} == {first.attempt, second.attempt}


def test_concurrent_sweep_lock_and_bounded_attempt_lock_wait(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="lock-bounds", first_pid=85
    )
    _exit_worker(worker)

    # Holding the sweep lock prevents a second sweep from running at the same time.
    sweep_lock_path = sandbox_env.state / attempt_checkout_cleanup.SWEEP_LOCK
    fd = os.open(sweep_lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        events = attempt_checkout_cleanup.cleanup_closed_checkouts(
            sandbox_env.state, sandbox_env.env, timeout=10.0
        )
        assert events == []
        assert time.monotonic() - started < 0.25
        assert checkout.is_dir()
    finally:
        os.close(fd)

    # Holding the per-attempt checkout lock respects the sweep's remaining budget (< 5s).
    locks_dir = sandbox_env.state / "attempt-checkout-locks"
    locks_dir.mkdir(mode=0o700, exist_ok=True)
    attempt_fd = os.open(locks_dir / worker.attempt, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(attempt_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        events_locked = attempt_checkout_cleanup.cleanup_closed_checkouts(
            sandbox_env.state, sandbox_env.env, timeout=0.15
        )
        assert events_locked == []
        assert time.monotonic() - started < 4
        assert checkout.is_dir()
    finally:
        os.close(attempt_fd)

    # Once unlocked, the next sweep cleans up the folder.
    events_after = attempt_checkout_cleanup.cleanup_closed_checkouts(
        sandbox_env.state, sandbox_env.env, timeout=10.0
    )
    assert len(events_after) == 1
    assert events_after[0]["attempt"] == worker.attempt
    assert events_after[0]["status"] == "removed"
    assert not checkout.exists()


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
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)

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
    assert shutdown_cols == ["finish_receipt", "accepted", "requested_at"]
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
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)

    events = attempt_checkout_cleanup.cleanup_closed_checkouts(sandbox_env.state, sandbox_env.env)
    assert len(events) == 1
    assert events[0]["attempt"] == spore_worker.attempt
    assert events[0]["status"] == "removed"
    assert not spore_checkout_dir.exists()
    assert checkout.is_dir()
    with transaction(sandbox_env.state, initialize=False, read_only=True) as db:
        assert (
            db.execute(
                "SELECT 1 FROM attempt_exits e JOIN attempt_finishes f ON f.receipt=e.finish_receipt "
                "WHERE f.attempt_id=?",
                (worker.attempt,),
            ).fetchone()
            is None
        )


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
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)
    failing = min(first.attempt, second.attempt)
    succeeding = max(first.attempt, second.attempt)
    failing_dir = first_dir if failing == first.attempt else second_dir
    succeeding_dir = first_dir if succeeding == first.attempt else second_dir

    def raise_for_one(
        directory: Path,
        attempt: str,
        env: Mapping[str, str],
        *,
        accepted: bool = False,
        deadline: Deadline | None = None,
    ) -> dict[str, str] | None:
        if attempt == failing:
            raise ValueError("worker checkout lock is not private")
        return spore_checkout.cleanup(directory, attempt, env, accepted=accepted, deadline=deadline)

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
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: empty_table)

    tick_num = 0

    def flaky_cleanup(
        directory: Path,
        attempt: str,
        env: Mapping[str, str],
        *,
        accepted: bool = False,
        deadline: Deadline | None = None,
    ) -> dict[str, str] | None:
        if attempt == recovering.attempt and tick_num >= 2:
            return spore_checkout.cleanup(
                directory, attempt, env, accepted=accepted, deadline=deadline
            )
        path = rec_dir if attempt == recovering.attempt else fail_dir
        return {
            "path": str(path),
            "state": "retained",
            "detail": (
                "Git could not clone the configured spore repository. "
                "Git timed out while checking the spore checkout or its configured origin"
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


def test_tick_cleanup_uses_child_environment_without_leaking_vars_or_credentials(
    sandbox_env: SandboxEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    worker, _, checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="env-isolation", first_pid=230
    )
    _exit_worker(worker)

    seen_file = tmp_path / "git-env.txt"
    bin_dir = tmp_path / "record-git-bin"
    bin_dir.mkdir(mode=0o700)
    _write_git_wrapper(
        bin_dir,
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "clone" ]; then\n'
        f'    printf "%s\\n" ${{HOME+HOME}} ${{PATH+PATH}} ${{UNRELATED_CLOCK_VAR+UNRELATED_CLOCK_VAR}}'
        f' ${{GH_TOKEN+GH_TOKEN}} > "{seen_file}"\n'
        "    break\n"
        "  fi\n"
        "done\n"
        'exec "$REAL_GIT" "$@"',
    )

    monkeypatch.setenv("UNRELATED_CLOCK_VAR", "must-not-reach-git")
    monkeypatch.setenv("GH_TOKEN", "must-not-reach-git")
    monkeypatch.setenv("HOME", sandbox_env.env["HOME"])
    monkeypatch.setenv("PATH", f"{bin_dir}:{sandbox_env.env['PATH']}")
    code = cli.main(
        [
            "tick",
            "--schedule",
            str(sandbox_env.schedule),
            "--state-dir",
            str(sandbox_env.state),
            "--apply",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0 and captured.err == ""
    assert not checkout.exists()
    events = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    assert len(_cleanup_events(events)) == 1

    assert seen_file.read_text(encoding="utf-8").split() == ["HOME", "PATH"]

    # A private repository requiring an unpassed credential keeps its folder and reports once after 3 ticks.
    private_worker, _, private_checkout = _make_accepted_closed_worker(
        sandbox_env, monkeypatch, task="private-origin", first_pid=240
    )
    _exit_worker(private_worker)
    private_bin = tmp_path / "private-git-bin"
    private_bin.mkdir(mode=0o700)
    _write_git_wrapper(
        private_bin,
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "clone" ] && [ "${GH_TOKEN:-}" != "allowed-token" ]; then\n'
        '    echo "fatal: could not read Username for private origin" >&2\n'
        "    exit 128\n"
        "  fi\n"
        "done\n"
        'exec "$REAL_GIT" "$@"',
    )
    monkeypatch.setenv("GH_TOKEN", "allowed-token")
    monkeypatch.setenv("PATH", f"{private_bin}:{sandbox_env.env['PATH']}")

    for tick_index in (1, 2):
        code_t = cli.main(
            [
                "tick",
                "--schedule",
                str(sandbox_env.schedule),
                "--state-dir",
                str(sandbox_env.state),
                "--apply",
            ]
        )
        out_t = capsys.readouterr()
        assert code_t == 0 and out_t.err == ""
        assert private_checkout.is_dir()
        events_t = [json.loads(line) for line in out_t.out.splitlines() if line.strip()]
        assert _cleanup_events(events_t) == [], f"tick {tick_index} should retry silently"

    code_3 = cli.main(
        [
            "tick",
            "--schedule",
            str(sandbox_env.schedule),
            "--state-dir",
            str(sandbox_env.state),
            "--apply",
        ]
    )
    out_3 = capsys.readouterr()
    assert code_3 == 0 and out_3.err == ""
    assert private_checkout.is_dir()
    events_3 = _cleanup_events(
        [json.loads(line) for line in out_3.out.splitlines() if line.strip()]
    )
    assert len(events_3) == 1
    assert events_3[0]["attempt"] == private_worker.attempt
    assert events_3[0]["status"] == "retained"

    # Manual cleanup from a session that supplies the credential still removes it.
    manual_env = {
        **sandbox_env.env,
        "PATH": f"{private_bin}:{sandbox_env.env['PATH']}",
        "GH_TOKEN": "allowed-token",
    }
    manual = spore_checkout.cleanup(
        sandbox_env.state, private_worker.attempt, manual_env, accepted=True
    )
    assert manual == {"path": str(private_checkout), "state": "removed"}
    assert not private_checkout.exists()


def test_bounded_run_cwd_and_timeout_stderr(tmp_path: Path) -> None:
    sub = tmp_path / "workdir"
    sub.mkdir(mode=0o700)
    res = run_bounded(
        [sys.executable, "-c", "import os; print(os.getcwd())"],
        cwd=sub,
        env={"PATH": os.defpath},
        timeout_seconds=5.0,
        max_stdout_bytes=4096,
        max_stderr_bytes=4096,
    )
    assert res.returncode == 0
    assert Path(res.stdout.decode("utf-8").strip()).resolve() == sub.resolve()

    with pytest.raises(BoundedTimeoutError) as caught:
        run_bounded(
            [
                sys.executable,
                "-c",
                "import sys, time; sys.stderr.write('partial error line\\n'); sys.stderr.flush(); time.sleep(5)",
            ],
            cwd=sub,
            env={"PATH": os.defpath},
            timeout_seconds=0.2,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
        )
    assert b"partial error line" in caught.value.stderr
