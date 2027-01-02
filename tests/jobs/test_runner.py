import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from slimemold.config import service_policy
from slimemold.jobs import runner, store
from slimemold.jobs.definitions import JobDefinition
from slimemold.jobs.force_end import ForceOutcome
from slimemold.jobs.runner import RunnerConfig
from slimemold.jobs.store import JobBusyError, JobRun
from slimemold.runtime import launch_records
from slimemold.runtime import store as history_store
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.spores import (
    attempt_exit,
    attempt_finish,
    attempt_members,
    attempt_observed,
    attempt_readiness,
    attempt_start,
    dispatch,
    spore_levels,
    spore_start,
)
from slimemold.spores.attempt_exit import ExitCheck
from slimemold.spores.attempt_members import StartedMember, pin_launch
from slimemold.spores.attempt_readiness import Call, Readiness
from slimemold.spores.attempt_start import LauncherSource, StartupProgress
from slimemold.spores.dispatch import Choice

NOW = 1_785_000_000
STAMP = datetime.fromtimestamp(NOW, UTC)
OWN_PID = 888
WORKER_PID = 500


def _job(name: str = "nightly", limit_minutes: int = 5) -> JobDefinition:
    return JobDefinition(
        name=name,
        level="mid",
        project="widgets",
        priority="normal",
        limit_minutes=limit_minutes,
        brief="Check status.\n",
        cron_expr="0 * * * *",
    )


def _pin_job_attempt(  # noqa: PLR0913
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt: str,
    table: dict[int, Process],
    *,
    harness: str = "pi",
    pid: int = WORKER_PID,
) -> tuple[str, str]:
    attempt_id = dispatch.begin_attempt(directory, receipt).id
    sid = str(UUID(attempt_id)) if harness in ("pi", "claude") else str(uuid4())
    token = attempt_id[:8] if harness == "codex" else attempt_id
    agent = f"spore-{attempt_id}"
    table[pid] = Process(1, STAMP, "/bin/worker")
    owner = Generation(pid, int(STAMP.timestamp()))
    child = None
    if harness != "pi":
        table[pid + 1] = Process(pid, STAMP, "/bin/child")
        child = Generation(pid + 1, owner.started_at)
    launch = launch_records.Launch(agent, token, directory / "launches")
    launch_records.started(
        launch,
        launch_records.Member(Kind(harness), uuid4().hex, pid, child.pid if child else pid, sid),
        table,
    )
    monkeypatch.setattr(attempt_members, "processes", lambda: table)
    pin_launch(
        directory, attempt_id, (agent, harness, token), {Kind(harness): StartedMember(owner, child)}
    )
    with dispatch.transaction(directory, initialize=False) as db:
        db.execute(attempt_readiness.SCHEMA)
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?, ?,1,1,NULL)",
            (attempt_id, NOW + 300, uuid4().hex, sid),
        )
    return attempt_id, sid


def _mark_finishing(
    directory: Path,
    attempt_id: str,
    run_id: str,
    *,
    outcome: str = "succeeded",
    text: str = "done\n",
) -> str:
    receipt = uuid4().hex
    with dispatch.transaction(directory, initialize=False) as db:
        db.execute(attempt_finish.SCHEMA)
        db.execute(attempt_exit.SCHEMA)
        db.execute(
            "INSERT INTO attempt_finishes(attempt_id, receipt, report) VALUES (?,?,?)",
            (
                attempt_id,
                receipt,
                attempt_finish.encode_report(
                    attempt_finish.FinishReport(
                        "job_failed" if outcome == "failed" else "job_succeeded",
                        "summary",
                        {"run_id": run_id, "job": "nightly"},
                    )
                ),
            ),
        )
        db.execute(
            "UPDATE job_runs SET state='finishing', finish_outcome=?, result_text=? WHERE run_id=?",
            (outcome, text, run_id),
        )
    return receipt


def _choose_factory(
    _config_dir: Path,
    _directory: Path,
    _job: JobDefinition,
    _now: float,
    _env: Mapping[str, str],
) -> Callable[[str | None], Choice]:
    return lambda _prev: Choice("oak", "openai", "first")


def test_runner_happy_path_materializes_result_and_passes_last_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_dir = tmp_path / "real-clock"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym-clock"
    sym_dir.symlink_to(real_dir)
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table: dict[int, Process] = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    clock_now = [float(NOW)]
    events: list[tuple[str, Mapping[str, object]]] = []
    terminals: list[JobRun] = []
    cleanups: list[tuple[str, bool]] = []
    captured_attempt: list[str] = []
    finish_receipt_box: list[str] = []
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: table)
    monkeypatch.setattr(os, "getpid", lambda: OWN_PID)

    def advance(
        directory: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        assert directory == sym_dir.absolute()
        assert lead == "job-nightly"
        assert deadline == int(clock_now[0]) + 300
        assert origin_call is not None
        aid, sid = _pin_job_attempt(
            directory, monkeypatch, receipt, table, pid=WORKER_PID + len(terminals)
        )
        captured_attempt.append(aid)
        return StartupProgress(aid, Readiness("ready", "ready", sid))

    def on_sleep(_seconds: float) -> None:
        clock_now[0] += 1.0
        if not finish_receipt_box and captured_attempt:
            with dispatch.transaction(sym_dir.absolute(), initialize=False, read_only=True) as db:
                run = store.latest_run(db, "nightly")
            assert run is not None
            finish_receipt_box.append(
                _mark_finishing(sym_dir.absolute(), captured_attempt[-1], run.run_id)
            )
            table.pop(WORKER_PID + len(terminals), None)

    def cleanup(
        _directory: Path,
        attempt: str,
        _env: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        assert exited is not None and exited(tmp_path)
        cleanups.append((attempt, accepted))
        return {"path": str(tmp_path / "checkout"), "state": "removed"}

    cfg = RunnerConfig(
        clock=lambda: clock_now[0],
        sleep=on_sleep,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance,
        cleanup=cleanup,
        choose_factory=_choose_factory,
        on_event=lambda name, payload: events.append((name, payload)),
        on_terminal=terminals.append,
    )
    run = runner.run_job(sym_dir, _job(), env, config=cfg)

    assert run.state == "succeeded"
    assert run.reason is None
    assert run.result_text == "done\n"
    expected_result = sym_dir.absolute() / "jobs" / "nightly" / "results" / f"{run.run_id}.md"
    assert run.result_path == str(expected_result)
    assert expected_result.read_text(encoding="utf-8") == "done\n"
    assert cleanups == [(captured_attempt[0], True)]
    assert [name for name, _ in events] == ["job-started", "job-finished"]
    assert terminals == [run]

    # Next run receives last_result_path pointing at previous run's result file.
    finish_receipt_box.clear()
    second = runner.run_job(sym_dir, _job(), env, config=cfg)
    assert second.state == "succeeded"
    with dispatch.transaction(sym_dir.absolute(), initialize=False, read_only=True) as db:
        links = store.attempts_for_run(db, second.run_id)
        assert [links[0].last_result_path] == [str(expected_result)]
        assert db.execute(
            "SELECT finish_receipt FROM attempt_exits WHERE finish_receipt=?",
            (finish_receipt_box[0],),
        ).fetchone() == (finish_receipt_box[0],)


def test_runner_failed_outcome_cleans_checkout_unaccepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    cleanups: list[bool] = []
    attempt_box: list[str] = []
    finished = [False]

    def advance(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table)
        attempt_box.append(aid)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def on_sleep(_s: float) -> None:
        if not finished[0] and attempt_box:
            finished[0] = True
            with dispatch.transaction(directory, initialize=False, read_only=True) as db:
                run = store.latest_run(db, "nightly")
            assert run is not None
            _mark_finishing(directory, attempt_box[0], run.run_id, outcome="failed", text="bad\n")

    def cleanup_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(accepted)
        return {"state": "removed"}

    cfg = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=on_sleep,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        advance=advance,
        verify_exit=lambda _d, r: ExitCheck(r, ()),
        cleanup=cleanup_record,
        choose_factory=_choose_factory,
    )
    run = runner.run_job(directory, _job(), env, config=cfg)
    assert run.state == "failed"
    assert run.reason == "job session reported failure"
    assert run.result_text == "bad\n"
    assert cleanups == [False]


def test_runner_worker_exit_without_result_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    cleanups: list[bool] = []

    def advance(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table)
        table.pop(WORKER_PID)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def cleanup_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(accepted)
        return {"state": "removed"}

    cfg = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=lambda _s: None,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance,
        cleanup=cleanup_record,
        choose_factory=_choose_factory,
    )
    run = runner.run_job(
        directory,
        _job(),
        env,
        source="trigger",
        input_ids=("item-exit-1",),
        config=cfg,
    )
    assert run.state == "failed"
    assert run.reason == "job session exited without filing a result"
    assert cleanups == [False]
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "nightly", ("item-exit-1",)) == set()


def test_runner_retries_once_then_succeeds_and_fails_on_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    seen_deadlines: list[int] = []
    calls = [0]
    events: list[str] = []
    attempt_box: list[str] = []

    def advance_flaky(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        seen_deadlines.append(deadline)
        calls[0] += 1
        aid = dispatch.begin_attempt(d, receipt).id
        if calls[0] == 1:
            return StartupProgress(aid, Readiness("failed", "boom 1", None))
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table)
        attempt_box.append(aid)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def on_sleep(_s: float) -> None:
        if attempt_box:
            with dispatch.transaction(directory, initialize=False, read_only=True) as db:
                run = store.latest_run(db, "nightly")
            assert run is not None
            _mark_finishing(directory, attempt_box[0], run.run_id)

    cfg = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=on_sleep,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_flaky,
        verify_exit=lambda _d, r: ExitCheck(r, ()),
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
        choose_factory=_choose_factory,
        on_event=lambda name, _p: events.append(name),
    )
    run = runner.run_job(directory, _job(), env, config=cfg)
    assert run.state == "succeeded"
    assert seen_deadlines == [NOW + 300, NOW + 300]
    assert "job-start-retry" in events
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert [a.try_number for a in store.attempts_for_run(db, run.run_id)] == [1, 2]

    # Start fails twice.
    fail_calls = [0]

    def advance_always_fail(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        fail_calls[0] += 1
        aid = dispatch.begin_attempt(d, receipt).id
        return StartupProgress(aid, Readiness("failed", f"boom {fail_calls[0]}", None))

    cfg2 = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=lambda _s: None,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_always_fail,
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
        choose_factory=_choose_factory,
    )
    failed = runner.run_job(directory, _job("twice"), env, config=cfg2)
    assert failed.state == "failed"
    assert failed.reason == "start failed twice: try 1: boom 1; try 2: boom 2"


def test_runner_refuses_retry_when_unpinned_roots_still_live(tmp_path: Path) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
        777: Process(1, STAMP, "/bin/stray"),
    }
    calls = [0]

    def advance(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        calls[0] += 1
        aid = dispatch.begin_attempt(d, receipt).id
        with dispatch.transaction(d, initialize=False) as db:
            db.execute(attempt_start.STARTS)
            db.execute(attempt_start.ROOTS)
            db.execute(
                "INSERT INTO attempt_starts VALUES (?,?,?,?)", (aid, f"spore-{aid}", "pi", aid)
            )
            db.execute(
                "INSERT INTO attempt_roots VALUES (?,?,?,?)",
                (aid, "pi", 777, int(STAMP.timestamp())),
            )
        return StartupProgress(aid, Readiness("failed", "wrapper stuck", None))

    cfg = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=lambda _s: None,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance,
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
        choose_factory=_choose_factory,
    )
    run = runner.run_job(directory, _job(), env, config=cfg)
    assert run.state == "failed"
    assert "unpinned startup processes still running" in (run.reason or "")
    assert calls[0] == 1


def test_stale_watcher_cannot_requeue_a_paused_slot(tmp_path: Path) -> None:
    job = _job()
    slot = NOW // 60
    with store.job_transaction(tmp_path, initialize=True) as db:
        run = store.create_run(
            db, job=job.name, source="schedule", slot_minute=slot, limit_minutes=5, created_at=NOW
        )
        store.save_schedule_state(db, store.ScheduleState(job.name, slot, None, slot))

    def lose_ownership(
        directory: Path, receipt: str, *_a: object, **_kw: object
    ) -> StartupProgress:
        attempt = dispatch.begin_attempt(directory, receipt).id
        with store.job_transaction(directory, initialize=False) as db:
            assert store.claim_watcher(db, run.run_id, 999, NOW + 1)
        return StartupProgress(attempt, service_policy.StartDecision("paused", "maintenance"))

    result = runner.resume_run(
        tmp_path,
        run.run_id,
        {},
        job=job,
        config=RunnerConfig(
            clock=lambda: NOW,
            own_pid=lambda: OWN_PID,
            processes=lambda: {OWN_PID: Process(1, STAMP, "watcher")},
            claim_processes=lambda: {OWN_PID: Process(1, STAMP, "watcher")},
            choose_factory=_choose_factory,
            advance=lose_ownership,
        ),
    )
    assert result is not None and result.state == "starting" and result.watcher_pid == 999
    with store.job_transaction(tmp_path, initialize=False, read_only=True) as db:
        assert store.get_run(db, run.run_id) == result
        assert store.get_schedule_state(db, job.name) == store.ScheduleState(
            job.name, slot, None, slot
        )


def test_pause_between_real_failures_preserves_one_trigger_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job()
    cfg = RunnerConfig(
        clock=lambda: NOW,
        own_pid=lambda: OWN_PID,
        processes=lambda: {OWN_PID: Process(1, STAMP, "watcher")},
        claim_processes=lambda: {OWN_PID: Process(1, STAMP, "watcher")},
        choose_factory=_choose_factory,
    )

    def run_with_policy(decision: service_policy.StartDecision) -> JobRun:
        with store.job_transaction(tmp_path, initialize=True) as db:
            run = store.create_run(
                db,
                job=job.name,
                source="trigger",
                input_ids=["one"],
                limit_minutes=5,
                created_at=NOW,
            )
        monkeypatch.setattr(service_policy, "installed_start_decision", lambda: decision)
        result = runner.resume_run(tmp_path, run.run_id, {}, job=job, config=cfg)
        assert result is not None
        return result

    unavailable = service_policy.StartDecision("unavailable", "cannot read policy")
    assert run_with_policy(unavailable).state == "failed"
    assert run_with_policy(service_policy.StartDecision("paused", "maintenance")).state == "skipped"
    with store.job_transaction(tmp_path, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, job.name, ["one"]) == set()
        assert db.execute("SELECT failures FROM job_trigger_item_failures").fetchall() == [(1,)]

    assert run_with_policy(unavailable).state == "failed"
    with store.job_transaction(tmp_path, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, job.name, ["one"]) == {"one"}


def test_runner_handles_start_decision_and_retries_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }

    def advance_paused(
        d: Path,
        r: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        return StartupProgress(
            dispatch.begin_attempt(d, r).id,
            service_policy.StartDecision("paused", "maintenance"),
        )

    cfg_paused = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=lambda _s: None,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_paused,
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
        choose_factory=_choose_factory,
    )
    paused = runner.run_job(directory, _job("paused"), env, config=cfg_paused)
    assert paused.state == "failed"
    assert paused.reason == "start paused: maintenance"

    notice_calls = [0]
    attempt_box: list[str] = []

    def send_notice(*_a: object, **_k: object) -> bool:
        notice_calls[0] += 1
        return notice_calls[0] >= 2

    def advance_notice(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table)
        attempt_box.append(aid)
        return StartupProgress(aid, Readiness("ready", "ok", sid), notice_failed=True)

    def on_sleep(_s: float) -> None:
        if notice_calls[0] >= 2 and attempt_box:
            with dispatch.transaction(directory, initialize=False, read_only=True) as db:
                run = store.latest_run(db, "notice")
            assert run is not None
            _mark_finishing(directory, attempt_box[0], run.run_id)

    cfg_notice = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=on_sleep,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_notice,
        send_notice=send_notice,
        verify_exit=lambda _d, r: ExitCheck(r, ()),
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
        choose_factory=_choose_factory,
    )
    res = runner.run_job(directory, _job("notice"), env, config=cfg_notice)
    assert res.state == "succeeded"
    assert notice_calls[0] == 2


def test_runner_limit_warning_grace_force_end_and_finish_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    clock_now = [float(NOW)]
    messages: list[tuple[str, str]] = []
    forced_calls: list[str] = []
    cleanups: list[str] = []

    def advance(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def send_message(  # noqa: PLR0913
        _d: Path,
        _a: str,
        _s: str,
        _call: Call,
        *,
        key: str,
        body: str,
        phase: str = "start notice",
        settled: bool = False,
        harnesses: frozenset[str] | None = None,
        sender: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[bool, str | None]:
        messages.append((key, phase))
        return True, "msg-1"

    def fake_force(
        _d: Path,
        attempt_id: str,
        _env: Mapping[str, str],
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome:
        forced_calls.append(attempt_id)
        return ForceOutcome("ended", "ended by force")

    def on_sleep(_s: float) -> None:
        clock_now[0] += 30.0

    def cleanup_limit(
        _d: Path,
        a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(a)
        return {"state": "removed"}

    cfg = RunnerConfig(
        grace_seconds=60,
        clock=lambda: clock_now[0],
        sleep=on_sleep,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance,
        send_message=send_message,
        force_end=fake_force,
        cleanup=cleanup_limit,
        choose_factory=_choose_factory,
    )
    forced_run = runner.run_job(
        directory,
        _job("slow", limit_minutes=1),
        env,
        source="trigger",
        input_ids=("item-force-1",),
        config=cfg,
    )
    assert forced_run.state == "forced"
    assert forced_run.warned_at == NOW + 60
    assert messages == [(f"job-limit-{forced_run.run_id}", "job limit")]
    assert len(forced_calls) == 1
    assert len(cleanups) == 1
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "slow", ("item-force-1",)) == set()

    # Race: worker finishes just before grace expires -> succeeded, never forced!
    clock_now[0] = float(NOW)
    messages.clear()
    forced_calls.clear()
    attempt_box: list[str] = []

    def advance_race(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table, pid=501)
        attempt_box.append(aid)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def on_sleep_race(_s: float) -> None:
        clock_now[0] += 60.0
        if messages and attempt_box:
            with dispatch.transaction(directory, initialize=False, read_only=True) as db:
                run = store.latest_run(db, "race")
            assert run is not None
            _mark_finishing(directory, attempt_box[0], run.run_id, text="just in time\n")

    cfg_race = RunnerConfig(
        grace_seconds=60,
        clock=lambda: clock_now[0],
        sleep=on_sleep_race,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_race,
        send_message=send_message,
        force_end=fake_force,
        verify_exit=lambda _d, r: ExitCheck(r, ()),
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: {"state": "removed"},
        choose_factory=_choose_factory,
    )
    raced = runner.run_job(directory, _job("race", limit_minutes=1), env, config=cfg_race)
    assert raced.state == "succeeded"
    assert forced_calls == []


def test_runner_limit_refused_and_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    clock_now = [float(NOW)]
    cleanups: list[str] = []

    def advance(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def cleanup_record(
        _d: Path,
        a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(a)
        return {"state": "removed"}

    refused_events: list[tuple[str, Mapping[str, object]]] = []
    cfg_refused = RunnerConfig(
        grace_seconds=60,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 60.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance,
        send_message=lambda *_a, **_k: (True, "m"),
        force_end=lambda _d, _a, _e, *, config_home=None, config_dir=None: ForceOutcome(
            "refused", "overlap"
        ),
        cleanup=cleanup_record,
        on_event=lambda name, payload: refused_events.append((name, payload)),
        choose_factory=_choose_factory,
    )
    refused = runner.run_job(directory, _job("refused", limit_minutes=1), env, config=cfg_refused)
    assert refused.state == "failed"
    assert refused.end_kind == "refused"
    assert "force-end refused: overlap" in (refused.reason or "")
    assert cleanups == []
    assert any(
        name == "job-finished" and payload.get("end_kind") == "refused"
        for name, payload in refused_events
    )

    clock_now[0] = float(NOW)
    next_pid = [501]

    def advance_still(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table, pid=next_pid[0])
        next_pid[0] += 1
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    still_events: list[tuple[str, Mapping[str, object]]] = []
    cfg_still = RunnerConfig(
        grace_seconds=60,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 60.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_still,
        send_message=lambda *_a, **_k: (True, "m"),
        force_end=lambda _d, _a, _e, *, config_home=None, config_dir=None: ForceOutcome(
            "still_running", "1 alive", (500,)
        ),
        cleanup=cleanup_record,
        on_event=lambda name, payload: still_events.append((name, payload)),
        choose_factory=_choose_factory,
    )
    still = runner.run_job(directory, _job("still", limit_minutes=1), env, config=cfg_still)
    assert still.state == "forced"
    assert still.end_kind == "still_running"
    assert "still_running" in (still.reason or "")
    assert cleanups == []
    assert any(
        name == "job-finished" and payload.get("end_kind") == "still_running"
        for name, payload in still_events
    )


def test_runner_finishing_nudges_claude_and_forces_if_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(
            db,
            job="claude-job",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="starting",
            input_ids=("item-1",),
        )
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job="claude-job",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "anthropic", "first"),
            now=NOW,
        )
        store.record_handed_over_items(db, "claude-job", run.run_id, ("item-1",), NOW)
    attempt_id, _ = _pin_job_attempt(
        directory, monkeypatch, created.receipt, table, harness="claude", pid=600
    )
    finish_receipt = _mark_finishing(directory, attempt_id, run.run_id, text="saved\n")

    clock_now = [float(NOW)]
    nudges: list[str] = []
    forced: list[str] = []
    verified_calls: list[str] = []
    cleanups: list[bool] = []
    events: list[tuple[str, Mapping[str, object]]] = []

    def send_nudge(  # noqa: PLR0913
        _d: Path,
        _a: str,
        _s: str,
        _c: Call,
        *,
        key: str,
        body: str,
        phase: str = "start notice",
        settled: bool = False,
        harnesses: frozenset[str] | None = None,
        sender: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[bool, str | None]:
        nudges.append(key)
        return True, "n1"

    def force_record(
        _d: Path,
        a: str,
        _e: Mapping[str, str],
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome:
        forced.append(a)
        return ForceOutcome("ended", "ended by force")

    def verify_stuck(_d: Path, r: str) -> ExitCheck:
        verified_calls.append(r)
        if forced:
            return ExitCheck(r, ())
        with dispatch.transaction(directory, initialize=False, read_only=True) as db:
            launch = attempt_members.stored(db, attempt_id)
        assert launch is not None
        return ExitCheck(r, (launch.processes[0],))

    def record_cleanup(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(accepted)
        return {"state": "removed"}

    cfg_stuck = RunnerConfig(
        close_wait_seconds=60,
        claude_nudge_after=30,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 30.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        send_message=send_nudge,
        verify_exit=verify_stuck,
        force_end=force_record,
        cleanup=record_cleanup,
        on_event=lambda name, payload: events.append((name, payload)),
    )
    resumed = runner.resume_run(directory, run.run_id, env, job=None, config=cfg_stuck)
    assert resumed is not None
    assert resumed.state == "succeeded"
    assert resumed.end_kind == "forced_close"
    assert resumed.reason == "result stood; processes were ended by force after failing to exit"
    assert resumed.result_text == "saved\n"
    assert resumed.result_path is not None
    assert Path(resumed.result_path).read_text(encoding="utf-8") == "saved\n"
    assert nudges == [f"job-close-{finish_receipt}"]
    assert forced == [attempt_id]
    assert cleanups == [True]
    assert len(events) == 1 and events[0][0] == "job-finished"
    assert events[0][1]["forced_close"] is True
    assert events[0][1]["end_kind"] == "forced_close"
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "claude-job", ("item-1",)) == {"item-1"}


def test_runner_resume_guards_and_reuses_attempt_and_warned_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    assert runner.resume_run(directory, "a" * 32, env) is None

    live_watcher_pid = 700
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
        live_watcher_pid: Process(1, STAMP, "/usr/bin/python3"),
    }
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(db, job="nightly", source="manual", limit_minutes=1, created_at=NOW)
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job="nightly",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW,
        )
        assert store.claim_watcher(db, run.run_id, live_watcher_pid, int(STAMP.timestamp()))

    cfg_base = RunnerConfig(
        own_pid=lambda: OWN_PID, processes=lambda: table, claim_processes=lambda: table
    )
    # Live watcher blocks resume.
    assert runner.resume_run(directory, run.run_id, env, job=_job(), config=cfg_base) is None

    # Dead watcher allows resume and reuses existing attempt without duplicating.
    table.pop(live_watcher_pid)
    clock_now = [float(NOW + 90)]
    warnings: list[str] = []
    attempt_id, _ = _pin_job_attempt(directory, monkeypatch, created.receipt, table)
    with store.job_transaction(directory, initialize=False) as db:
        assert store.claim_watcher(db, run.run_id, live_watcher_pid, int(STAMP.timestamp()))
        assert store.update_run_fenced(
            db,
            run.run_id,
            watcher_pid=live_watcher_pid,
            watcher_started_at=int(STAMP.timestamp()),
            fields={"state": "running", "started_at": NOW, "warned_at": NOW + 60},
        )

    def send_warning(  # noqa: PLR0913
        _d: Path,
        _a: str,
        _s: str,
        _c: Call,
        *,
        key: str,
        body: str,
        phase: str = "start notice",
        settled: bool = False,
        harnesses: frozenset[str] | None = None,
        sender: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[bool, str | None]:
        warnings.append(key)
        return True, "w"

    cfg_resume = RunnerConfig(
        grace_seconds=60,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 30.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        send_message=send_warning,
        force_end=lambda _d, _a, _e, *, config_home=None, config_dir=None: ForceOutcome(
            "ended", "ended by force"
        ),
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: {"state": "removed"},
    )
    resumed = runner.resume_run(directory, run.run_id, env, job=None, config=cfg_resume)
    assert resumed is not None
    assert resumed.state == "forced"
    assert warnings == []
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert [a.attempt_id for a in store.attempts_for_run(db, run.run_id)] == [attempt_id]

    # Resuming a starting run reuses existing attempt through _phase_start without duplicating.
    with store.job_transaction(directory, initialize=False) as db:
        starting_run = store.create_run(
            db, job="nightly", source="manual", limit_minutes=5, created_at=NOW
        )
        starting_created = store.insert_job_attempt(
            db,
            run_id=starting_run.run_id,
            job="nightly",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Start resume.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW,
        )
    seen_receipts: list[str] = []
    starting_attempt_box: list[str] = []

    def advance_resumed_start(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        seen_receipts.append(receipt)
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table, pid=520)
        starting_attempt_box.append(aid)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def on_sleep_starting(_s: float) -> None:
        if starting_attempt_box:
            _mark_finishing(
                directory, starting_attempt_box[0], starting_run.run_id, text="resumed\n"
            )

    cfg_start_resume = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=on_sleep_starting,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        advance=advance_resumed_start,
        verify_exit=lambda _d, r: ExitCheck(r, ()),
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: {"state": "removed"},
    )
    resumed_start = runner.resume_run(
        directory, starting_run.run_id, env, job=_job(), config=cfg_start_resume
    )
    assert resumed_start is not None
    assert resumed_start.state == "succeeded"
    assert seen_receipts == [starting_created.receipt]
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert [a.attempt_id for a in store.attempts_for_run(db, starting_run.run_id)] == [
            starting_created.attempt_id
        ]


def test_runner_deferred_rolls_back_and_busy_cleans_input_file(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }

    def defer_factory(
        _config_dir: Path,
        _directory: Path,
        _job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
    ) -> Callable[[str | None], Choice]:
        def choose(_prev: str | None) -> Choice:
            raise spore_levels.Deferred("paused by pacing")

        return choose

    cfg_defer = RunnerConfig(
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        choose_factory=defer_factory,
    )
    with pytest.raises(spore_levels.Deferred, match="paused by pacing"):
        runner.run_job(
            directory,
            _job(),
            env,
            source="trigger",
            input_ids=("item-1",),
            input_items=[{"id": "item-1"}],
            config=cfg_defer,
        )
    assert not (directory / dispatch.NAME).exists()
    assert list((directory / "jobs").rglob("*.json")) == []

    # Busy run rejects and cleans up newly written input file.
    with store.job_transaction(directory, initialize=True) as db:
        store.create_run(db, job="nightly", source="manual", limit_minutes=5, created_at=NOW)
    cfg_ok = RunnerConfig(
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        choose_factory=_choose_factory,
    )
    with pytest.raises(JobBusyError):
        runner.run_job(
            directory,
            _job(),
            env,
            source="trigger",
            input_ids=("item-2",),
            input_items=[{"id": "item-2"}],
            config=cfg_ok,
        )
    assert list((directory / "jobs").rglob("*.json")) == []


@pytest.mark.parametrize(
    ("finish_outcome", "outcome_status", "expected"),
    [
        ("succeeded", "already_ended", ("succeeded", None, True)),
        ("succeeded", "ended", ("succeeded", "forced_close", True)),
        ("succeeded", "still_running", ("succeeded", "still_running", None)),
        ("succeeded", "not_observed", ("succeeded", "not_observed", None)),
        ("succeeded", "refused", ("succeeded", "refused", None)),
        ("failed", "already_ended", ("failed", None, False)),
        ("failed", "ended", ("failed", "forced_close", False)),
        ("failed", "still_running", ("failed", "still_running", None)),
        ("failed", "not_observed", ("failed", "not_observed", None)),
        ("failed", "refused", ("failed", "refused", None)),
    ],
)
def test_runner_enforce_limit_finish_race_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    finish_outcome: str,
    outcome_status: str,
    expected: tuple[str, str | None, bool | None],
) -> None:
    expected_state, expected_end_kind, expected_accepted = expected
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: table)
    monkeypatch.setattr(os, "getpid", lambda: OWN_PID)

    job_name = f"race-{finish_outcome}-{outcome_status.replace('_', '-')}"
    clock_now = [float(NOW)]
    cleanups: list[bool] = []
    finish_receipts: list[str] = []
    events: list[tuple[str, Mapping[str, object]]] = []
    pid = 540

    def advance(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table, pid=pid)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def slow_warning(  # noqa: PLR0913
        _d: Path,
        _a: str,
        _s: str,
        _c: Call,
        *,
        key: str,
        body: str,
        phase: str = "start notice",
        settled: bool = False,
        harnesses: frozenset[str] | None = None,
        sender: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[bool, str | None]:
        clock_now[0] += 10.0
        return True, "warn-1"

    def race_force(
        _d: Path,
        attempt_id: str,
        _e: Mapping[str, str],
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome:
        with dispatch.transaction(directory, initialize=False, read_only=True) as db:
            current = store.latest_run(db, job_name)
        assert current is not None
        finish_receipts.append(
            _mark_finishing(
                directory,
                attempt_id,
                current.run_id,
                outcome=finish_outcome,
                text=f"{outcome_status}\n",
            )
        )
        if outcome_status in ("already_ended", "ended"):
            table.pop(pid, None)
        return ForceOutcome(outcome_status, f"status={outcome_status}")  # type: ignore[arg-type]

    def cleanup_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(accepted)
        return {"state": "removed"}

    cfg = RunnerConfig(
        grace_seconds=60,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 60.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance,
        send_message=slow_warning,
        force_end=race_force,
        cleanup=cleanup_record,
        on_event=lambda name, payload: events.append((name, payload)),
        choose_factory=_choose_factory,
    )
    finished = runner.run_job(directory, _job(job_name, limit_minutes=1), env, config=cfg)
    assert finished.state == expected_state
    assert finished.end_kind == expected_end_kind
    assert finished.warned_at == NOW + 70
    assert finished.result_path is not None
    assert Path(finished.result_path).read_text(encoding="utf-8") == f"{outcome_status}\n"
    if outcome_status == "ended":
        expected_prefix = (
            "result stood" if finish_outcome == "succeeded" else "job session reported failure"
        )
        assert (
            finished.reason
            == f"{expected_prefix}; processes were ended by force after failing to exit"
        )
        assert any(
            name == "job-finished"
            and payload.get("forced_close") is True
            and payload.get("end_kind") == "forced_close"
            for name, payload in events
        )
    elif outcome_status in ("still_running", "not_observed", "refused"):
        assert any(
            name == "job-finished" and payload.get("end_kind") == outcome_status
            for name, payload in events
        )
    if expected_accepted is None:
        assert cleanups == []
    else:
        assert cleanups == [expected_accepted]
        with dispatch.transaction(directory, initialize=False, read_only=True) as db:
            assert db.execute(
                "SELECT finish_receipt FROM attempt_exits WHERE finish_receipt=?",
                (finish_receipts[0],),
            ).fetchone() == (finish_receipts[0],)


def test_runner_retries_claude_nudge_and_fails_closed_on_corrupted_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(
            db, job="claude-retry", source="manual", limit_minutes=5, created_at=NOW
        )
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job="claude-retry",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "anthropic", "first"),
            now=NOW,
        )
    attempt_id, _ = _pin_job_attempt(
        directory, monkeypatch, created.receipt, table, harness="claude", pid=610
    )
    finish_receipt = _mark_finishing(directory, attempt_id, run.run_id, text="ok\n")
    # Clear finish_outcome and corrupt report JSON to verify fail-closed outcome decoding.
    with dispatch.transaction(directory, initialize=False) as db:
        db.execute("UPDATE job_runs SET finish_outcome=NULL WHERE run_id=?", (run.run_id,))
        db.execute(
            "UPDATE attempt_finishes SET report='not-json' WHERE attempt_id=?", (attempt_id,)
        )

    clock_now = [float(NOW)]
    nudge_attempts = [0]
    exited = [False]
    cleanups: list[bool] = []

    def flaky_nudge(  # noqa: PLR0913
        _d: Path,
        _a: str,
        _s: str,
        _c: Call,
        *,
        key: str,
        body: str,
        phase: str = "start notice",
        settled: bool = False,
        harnesses: frozenset[str] | None = None,
        sender: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[bool, str | None]:
        nudge_attempts[0] += 1
        if nudge_attempts[0] == 1:
            return False, None
        if nudge_attempts[0] == 2:
            raise OSError("transient send error")
        exited[0] = True
        return True, "n1"

    def verify_on_exit(_d: Path, r: str) -> ExitCheck:
        assert r == finish_receipt
        if exited[0]:
            return ExitCheck(r, ())
        with dispatch.transaction(directory, initialize=False, read_only=True) as db:
            launch = attempt_members.stored(db, attempt_id)
        assert launch is not None
        return ExitCheck(r, (launch.processes[0],))

    def record_cleanup(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(accepted)
        return {"state": "removed"}

    cfg = RunnerConfig(
        close_wait_seconds=120,
        claude_nudge_after=30,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 10.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        send_message=flaky_nudge,
        verify_exit=verify_on_exit,
        cleanup=record_cleanup,
    )
    resumed = runner.resume_run(directory, run.run_id, env, job=None, config=cfg)
    assert resumed is not None
    assert nudge_attempts[0] == 3
    assert resumed.state == "failed"
    assert cleanups == [False]


def test_runner_start_deadline_skips_try2_retries_sqlite_and_uses_env_home(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "clock"
    alt_home = tmp_path / "alt-home"
    env = {"HOME": str(alt_home)}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    clock_now = [float(NOW)]
    advance_calls = [0]
    seen_config_dirs: list[Path] = []

    def tracking_choose_factory(
        config_dir: Path,
        _directory: Path,
        _job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
    ) -> Callable[[str | None], Choice]:
        seen_config_dirs.append(config_dir)
        return lambda _prev: Choice("oak", "openai", "first")

    def advance_transient_then_fail(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        advance_calls[0] += 1
        if advance_calls[0] == 1:
            raise sqlite3.OperationalError("database is locked")
        aid = dispatch.begin_attempt(d, receipt).id
        clock_now[0] = float(deadline + 1)
        return StartupProgress(aid, Readiness("failed", "boom 1", None))

    cfg = RunnerConfig(
        start_timeout=60,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 5.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_transient_then_fail,
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
        choose_factory=tracking_choose_factory,
    )
    run = runner.run_job(directory, _job("deadline-test"), env, config=cfg)
    assert seen_config_dirs == [alt_home / ".config" / "slimemold"]
    assert advance_calls[0] == 2
    assert run.state == "failed"
    assert run.reason == "start failed on try 1 (boom 1); start deadline elapsed"
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert [a.try_number for a in store.attempts_for_run(db, run.run_id)] == [1]


def test_runner_resume_zero_attempt_starting_run_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    prev_result = tmp_path / "prev-result.md"
    prev_result.write_text("prior\n", encoding="utf-8")
    with store.job_transaction(directory, initialize=True) as db:
        prior = store.create_run(
            db,
            job="sched",
            source="schedule",
            slot_minute=NOW // 60 - 1,
            limit_minutes=5,
            created_at=NOW - 60,
            state="running",
        )
        assert store.claim_watcher(db, prior.run_id, 55, NOW - 60)
        assert store.update_run_fenced(
            db,
            prior.run_id,
            watcher_pid=55,
            watcher_started_at=NOW - 60,
            fields={"state": "succeeded", "ended_at": NOW - 30, "result_path": str(prev_result)},
        )
        zero_run = store.create_run(
            db,
            job="sched",
            source="schedule",
            slot_minute=NOW // 60,
            limit_minutes=5,
            created_at=NOW,
        )

    events: list[tuple[str, Mapping[str, object]]] = []
    attempt_box: list[str] = []

    def advance(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table, pid=530)
        attempt_box.append(aid)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    def on_sleep(_s: float) -> None:
        if attempt_box:
            _mark_finishing(directory, attempt_box[0], zero_run.run_id, text="fresh\n")

    cfg = RunnerConfig(
        clock=lambda: float(NOW),
        sleep=on_sleep,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        advance=advance,
        verify_exit=lambda _d, r: ExitCheck(r, ()),
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: {"state": "removed"},
        choose_factory=_choose_factory,
        on_event=lambda name, payload: events.append((name, payload)),
    )
    resumed = runner.resume_run(directory, zero_run.run_id, env, job=_job("sched"), config=cfg)
    assert resumed is not None
    assert resumed.state == "succeeded"
    assert [name for name, _ in events] == ["job-started", "job-finished"]
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        links = store.attempts_for_run(db, zero_run.run_id)
        assert len(links) == 1
        assert links[0].last_result_path == str(prev_result)

    # Zero-attempt run with job=None fails cleanly.
    with store.job_transaction(directory, initialize=False) as db:
        no_job_run = store.create_run(
            db, job="sched", source="schedule", limit_minutes=5, created_at=NOW
        )
    failed_no_job = runner.resume_run(
        directory,
        no_job_run.run_id,
        env,
        job=None,
        config=RunnerConfig(
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            claim_processes=lambda: table,
        ),
    )
    assert failed_no_job is not None
    assert failed_no_job.state == "failed"
    assert "job definition unavailable" in (failed_no_job.reason or "")

    # Zero-attempt run whose selector raises ValueError fails cleanly.
    with store.job_transaction(directory, initialize=False) as db:
        bad_sel_run = store.create_run(
            db, job="sched", source="schedule", limit_minutes=5, created_at=NOW
        )

    def fail_factory(
        _config_dir: Path,
        _directory: Path,
        _job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
    ) -> Callable[[str | None], Choice]:
        raise ValueError("no matching level")

    failed_sel = runner.resume_run(
        directory,
        bad_sel_run.run_id,
        env,
        job=_job("sched"),
        config=RunnerConfig(
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            claim_processes=lambda: table,
            choose_factory=fail_factory,
        ),
    )
    assert failed_sel is not None
    assert failed_sel.state == "failed"
    assert "start failed: no matching level" in (failed_sel.reason or "")


def test_runner_claim_rechecks_stale_snapshot_before_stealing(tmp_path: Path) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(db, job="race", source="manual", limit_minutes=5, created_at=NOW)
        assert store.claim_watcher(db, run.run_id, 701, int(STAMP.timestamp()))
    stale_table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    fresh_table = {
        **stale_table,
        701: Process(1, STAMP, "/usr/bin/python3"),
    }
    calls = [0]

    def progressive_procs() -> Mapping[int, Process]:
        calls[0] += 1
        return stale_table if calls[0] == 1 else fresh_table

    resumed = runner.resume_run(
        directory,
        run.run_id,
        env,
        config=RunnerConfig(
            own_pid=lambda: OWN_PID,
            processes=progressive_procs,
            claim_processes=progressive_procs,
        ),
    )
    assert resumed is None
    assert calls[0] == 2
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        current = store.get_run(db, run.run_id)
        assert current is not None and current.watcher_pid == 701


def test_runner_finishing_outcomes_and_missing_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }

    # Finishing run with no finish receipt fails cleanly.
    with store.job_transaction(directory, initialize=True) as db:
        no_receipt = store.create_run(
            db, job="norec", source="manual", limit_minutes=5, created_at=NOW, state="finishing"
        )
    res_no_receipt = runner.resume_run(
        directory,
        no_receipt.run_id,
        env,
        config=RunnerConfig(
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            claim_processes=lambda: table,
        ),
    )
    assert res_no_receipt is not None
    assert res_no_receipt.state == "failed"
    assert "no finish receipt" in (res_no_receipt.reason or "")

    # Filed results always stand: already_ended clears end_kind and cleans up; ended sets forced_close; leftover outcomes keep filed state, set end_kind, and skip cleanup.
    for idx, (
        finish_outcome,
        force_status,
        expected_state,
        expected_end_kind,
        expected_cleanup,
    ) in enumerate(
        (
            ("succeeded", "already_ended", "succeeded", None, True),
            ("succeeded", "refused", "succeeded", "refused", None),
            ("succeeded", "still_running", "succeeded", "still_running", None),
            ("succeeded", "not_observed", "succeeded", "not_observed", None),
            ("failed", "already_ended", "failed", None, False),
            ("failed", "ended", "failed", "forced_close", False),
            ("failed", "refused", "failed", "refused", None),
            ("failed", "still_running", "failed", "still_running", None),
            ("failed", "not_observed", "failed", "not_observed", None),
        )
    ):
        job_name = f"fin-{finish_outcome}-{force_status.replace('_', '-')}"
        with store.job_transaction(directory, initialize=False) as db:
            run = store.create_run(
                db, job=job_name, source="manual", limit_minutes=5, created_at=NOW
            )
            created = store.insert_job_attempt(
                db,
                run_id=run.run_id,
                job=job_name,
                project="widgets",
                level="mid",
                priority="normal",
                brief="Work.\n",
                try_number=1,
                choose=lambda _prev: Choice("oak", "openai", "first"),
                now=NOW,
            )
        aid, _ = _pin_job_attempt(directory, monkeypatch, created.receipt, table, pid=640 + idx)
        _mark_finishing(
            directory,
            aid,
            run.run_id,
            outcome=finish_outcome,
            text=f"{force_status}\n",
        )
        clock_now = [float(NOW)]
        cleanups: list[bool] = []
        force_called = [False]

        def make_verify(
            aid_val: str, called: list[bool], status: str
        ) -> Callable[[Path, str], ExitCheck]:
            def verify(_d: Path, r: str) -> ExitCheck:
                if called[0] and status in ("already_ended", "ended"):
                    return ExitCheck(r, ())
                with dispatch.transaction(directory, initialize=False, read_only=True) as db:
                    launch = attempt_members.stored(db, aid_val)
                assert launch is not None
                return ExitCheck(r, (launch.processes[0],))

            return verify

        def make_force(status: str, called: list[bool]) -> runner.ForceEndFn:
            def f(
                _d: Path,
                _a: str,
                _e: Mapping[str, str],
                *,
                config_home: Path | None = None,
                config_dir: Path | None = None,
            ) -> ForceOutcome:
                called[0] = True
                return ForceOutcome(status, f"detail-{status}")  # type: ignore[arg-type]

            return f

        def make_cleanup(log: list[bool]) -> runner.CleanupFn:
            def record_cleanup(
                _d: Path,
                _a: str,
                _e: Mapping[str, str],
                *,
                accepted: bool = False,
                exited: Callable[[Path], bool] | None = None,
            ) -> dict[str, str] | None:
                log.append(accepted)
                return {"state": "removed"}

            return record_cleanup

        cfg = RunnerConfig(
            close_wait_seconds=30,
            clock=lambda now_box=clock_now: now_box[0],  # type: ignore[misc]
            sleep=lambda _s, now_box=clock_now: now_box.__setitem__(0, now_box[0] + 30.0),  # type: ignore[misc]
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            claim_processes=lambda: table,
            verify_exit=make_verify(aid, force_called, force_status),
            force_end=make_force(force_status, force_called),
            cleanup=make_cleanup(cleanups),
        )
        out = runner.resume_run(directory, run.run_id, env, config=cfg)
        assert out is not None
        assert out.state == expected_state
        assert out.end_kind == expected_end_kind
        if expected_cleanup is None:
            assert cleanups == []
        else:
            assert cleanups == [expected_cleanup]


def test_runner_launcher_forwards_config_home_and_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    alt_cfg_dir = tmp_path / "alt-cfg/slimemold"
    seen_launcher_dirs: list[tuple[Path | None, Path | None]] = []

    def fake_launcher_for(
        _directory: Path,
        _env: Mapping[str, str],
        _request: object,
        _attempt: str,
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> object:
        seen_launcher_dirs.append((config_home, config_dir))
        return None

    monkeypatch.setattr(spore_start, "launcher_for", fake_launcher_for)
    probe_ctx = runner._Context(
        directory,
        env,
        alt_cfg_dir.parent,
        alt_cfg_dir,
        RunnerConfig(config_home=alt_cfg_dir.parent, config_dir=alt_cfg_dir),
        (OWN_PID, int(STAMP.timestamp())),
        None,
    )
    probe_ctx.launcher(None, "a" * 32)  # type: ignore[arg-type]
    assert seen_launcher_dirs == [(alt_cfg_dir.parent, alt_cfg_dir)]


def test_runner_failure_cleanup_retry_and_race_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }

    # Pinned try-1 failure where force_end refuses stops retry.
    seen_force_dirs: list[Path | None] = []

    def advance_pinned_fail(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, _ = _pin_job_attempt(d, monkeypatch, receipt, table, pid=660)
        return StartupProgress(aid, Readiness("failed", "bad start", None))

    def refuse_force(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome:
        seen_force_dirs.append(config_dir)
        return ForceOutcome("refused", "overlap")

    alt_cfg_dir = tmp_path / "alt-cfg/slimemold"
    pinned_fail_events: list[tuple[str, Mapping[str, object]]] = []
    pinned_fail = runner.run_job(
        directory,
        _job("pinned-fail"),
        env,
        config=RunnerConfig(
            config_home=alt_cfg_dir.parent,
            config_dir=alt_cfg_dir,
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            advance=advance_pinned_fail,
            force_end=refuse_force,
            cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
            on_event=lambda name, payload: pinned_fail_events.append((name, payload)),
            choose_factory=_choose_factory,
        ),
    )
    assert pinned_fail.state == "failed" and pinned_fail.end_kind == "refused"
    assert "cleanup refused: overlap" in (pinned_fail.reason or "")
    assert seen_force_dirs == [alt_cfg_dir] and any(
        name == "job-finished" and payload.get("end_kind") == "refused"
        for name, payload in pinned_fail_events
    )

    # Retry with job=None fails cleanly after try-1 cleanup.
    with store.job_transaction(directory, initialize=False) as db:
        no_job_retry = store.create_run(
            db, job="retry-none", source="manual", limit_minutes=5, created_at=NOW
        )
        store.insert_job_attempt(
            db,
            run_id=no_job_retry.run_id,
            job="retry-none",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW,
        )

    def advance_val_err(
        _d: Path,
        _r: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        raise ValueError("fatal launch error")

    res_retry_none = runner.resume_run(
        directory,
        no_job_retry.run_id,
        env,
        job=None,
        config=RunnerConfig(
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            claim_processes=lambda: table,
            advance=advance_val_err,
            cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
        ),
    )
    assert res_retry_none is not None
    assert res_retry_none.state == "failed"
    assert "job definition unavailable for retry" in (res_retry_none.reason or "")

    # _advance_once deadline-expired retryable error stops without waiting.
    def advance_timeout(
        _d: Path,
        _r: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        raise OSError("timed out")

    res_deadline = runner.run_job(
        directory,
        _job("deadline-err"),
        env,
        config=RunnerConfig(
            start_timeout=0,
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            advance=advance_timeout,
            cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: None,
            choose_factory=_choose_factory,
        ),
    )
    assert res_deadline.state == "failed"
    assert "timed out" in (res_deadline.reason or "")

    # _handle_exited_worker losing race to concurrent finish returns finishing run untouched.
    with store.job_transaction(directory, initialize=False) as db:
        race_run = store.create_run(
            db, job="exit-race", source="manual", limit_minutes=5, created_at=NOW, state="running"
        )
        race_created = store.insert_job_attempt(
            db,
            run_id=race_run.run_id,
            job="exit-race",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW,
        )
        assert store.claim_watcher(db, race_run.run_id, OWN_PID, int(STAMP.timestamp()))
    race_aid, _ = _pin_job_attempt(directory, monkeypatch, race_created.receipt, table, pid=670)
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        race_launch = attempt_members.stored(db, race_aid)
    assert race_launch is not None
    _mark_finishing(directory, race_aid, race_run.run_id, text="beat exit\n")
    race_ctx = runner._Context(
        directory,
        env,
        tmp_path / "cfg",
        tmp_path / "cfg/slimemold",
        RunnerConfig(
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: (_ for _ in ()).throw(
                AssertionError("should not clean up")
            ),
        ),
        (OWN_PID, int(STAMP.timestamp())),
        None,
    )
    race_out = runner._handle_exited_worker(race_ctx, race_run, race_aid, race_launch)
    assert race_out.state == "finishing"

    # _enforce_limit seeing finish row while state=='running' returns without calling force_end.
    with store.job_transaction(directory, initialize=False) as db:
        lim_run = store.create_run(
            db, job="lim-race", source="manual", limit_minutes=1, created_at=NOW, state="running"
        )
        lim_created = store.insert_job_attempt(
            db,
            run_id=lim_run.run_id,
            job="lim-race",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW,
        )
        assert store.claim_watcher(db, lim_run.run_id, OWN_PID, int(STAMP.timestamp()))
    lim_aid, _ = _pin_job_attempt(directory, monkeypatch, lim_created.receipt, table, pid=671)
    _mark_finishing(directory, lim_aid, lim_run.run_id, text="just finished\n")
    with dispatch.transaction(directory, initialize=False) as db:
        db.execute("UPDATE job_runs SET state='running' WHERE run_id=?", (lim_run.run_id,))
    lim_ctx = runner._Context(
        directory,
        env,
        tmp_path / "cfg",
        tmp_path / "cfg/slimemold",
        RunnerConfig(
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=lambda: table,
            force_end=lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("should not force-end")
            ),
        ),
        (OWN_PID, int(STAMP.timestamp())),
        None,
    )
    assert runner._enforce_limit(lim_ctx, lim_run, lim_aid).state == "running"


def test_runner_gives_up_trigger_items_after_two_resultless_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    clock_now = [float(NOW)]

    def advance_exit(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table, pid=710)
        table.pop(710)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    cfg_exit = RunnerConfig(
        clock=lambda: clock_now[0],
        sleep=lambda _s: None,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_exit,
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: {"state": "removed"},
        choose_factory=_choose_factory,
    )
    first = runner.run_job(
        directory,
        _job("flaky-trig", limit_minutes=1),
        env,
        source="trigger",
        input_ids=("item-a", "item-b"),
        config=cfg_exit,
    )
    assert first.state == "failed"
    assert first.reason == "job session exited without filing a result"
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "flaky-trig", ("item-a", "item-b")) == set()

    def advance_live(
        d: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: attempt_observed.Call,
    ) -> StartupProgress:
        aid, sid = _pin_job_attempt(d, monkeypatch, receipt, table, pid=711)
        return StartupProgress(aid, Readiness("ready", "ok", sid))

    cfg_force = RunnerConfig(
        grace_seconds=60,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 60.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        advance=advance_live,
        send_message=lambda *_a, **_k: (True, "w"),
        force_end=lambda _d, _a, _e, *, config_home=None, config_dir=None: ForceOutcome(
            "ended", "ended by force"
        ),
        cleanup=lambda _d, _a, _e, *, accepted=False, exited=None: {"state": "removed"},
        choose_factory=_choose_factory,
    )
    second = runner.run_job(
        directory,
        _job("flaky-trig", limit_minutes=1),
        env,
        source="trigger",
        input_ids=("item-a", "item-b"),
        config=cfg_force,
    )
    assert second.state == "forced"
    assert second.reason is not None and second.reason.endswith(
        "; gave up trigger items after 2 runs without a result: item-a, item-b"
    )
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "flaky-trig", ("item-a", "item-b")) == {
            "item-a",
            "item-b",
        }


def test_runner_finishing_limit_deadline_and_failed_forced_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }

    # warned_at + grace_seconds (NOW + 30) beats close_wait_seconds (NOW + 120).
    # Failed outcome stands with forced_close=True and accepted=False.
    with store.job_transaction(directory, initialize=True) as db:
        warned_run = store.create_run(
            db, job="warned-fin", source="manual", limit_minutes=1, created_at=NOW - 60
        )
        created = store.insert_job_attempt(
            db,
            run_id=warned_run.run_id,
            job="warned-fin",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW - 60,
        )
        db.execute(
            "UPDATE job_runs SET started_at=?, warned_at=? WHERE run_id=?",
            (NOW - 60, NOW - 30, warned_run.run_id),
        )
    aid, _ = _pin_job_attempt(directory, monkeypatch, created.receipt, table, pid=720)
    _mark_finishing(directory, aid, warned_run.run_id, outcome="failed", text="failed result\n")

    clock_now = [float(NOW)]
    cleanups: list[bool] = []
    events: list[tuple[str, Mapping[str, object]]] = []
    forced_at: list[float] = []

    def verify_live(_d: Path, r: str) -> ExitCheck:
        if forced_at:
            return ExitCheck(r, ())
        with dispatch.transaction(directory, initialize=False, read_only=True) as db:
            launch = attempt_members.stored(db, aid)
        assert launch is not None
        return ExitCheck(r, (launch.processes[0],))

    def force_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome:
        forced_at.append(clock_now[0])
        return ForceOutcome("ended", "ended by force")

    def cleanup_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(accepted)
        return {"state": "removed"}

    cfg = RunnerConfig(
        close_wait_seconds=120,
        grace_seconds=60,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 10.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        verify_exit=verify_live,
        force_end=force_record,
        cleanup=cleanup_record,
        on_event=lambda name, payload: events.append((name, payload)),
    )
    out = runner.resume_run(directory, warned_run.run_id, env, config=cfg)
    assert out is not None
    assert forced_at == [float(NOW + 30)]
    assert out.state == "failed"
    assert (
        out.reason
        == "job session reported failure; processes were ended by force after failing to exit"
    )
    assert cleanups == [False]
    assert events == [
        (
            "job-finished",
            {
                "at": NOW + 30,
                "run_id": warned_run.run_id,
                "job": "warned-fin",
                "state": "failed",
                "reason": (
                    "job session reported failure; processes were ended by force after failing to exit"
                ),
                "result_path": out.result_path,
                "forced_close": True,
                "end_kind": "forced_close",
            },
        )
    ]


def test_runner_finishing_unwarned_limit_deadline_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    with store.job_transaction(directory, initialize=True) as db:
        unwarned_run = store.create_run(
            db, job="unwarned-fin", source="manual", limit_minutes=1, created_at=NOW - 120
        )
        created2 = store.insert_job_attempt(
            db,
            run_id=unwarned_run.run_id,
            job="unwarned-fin",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW - 120,
        )
        db.execute(
            "UPDATE job_runs SET started_at=? WHERE run_id=?", (NOW - 120, unwarned_run.run_id)
        )
    aid2, _ = _pin_job_attempt(directory, monkeypatch, created2.receipt, table, pid=721)
    _mark_finishing(directory, aid2, unwarned_run.run_id, outcome="succeeded", text="ok\n")
    clock_now = [float(NOW)]
    forced_at: list[float] = []
    cleanups: list[bool] = []
    events2: list[tuple[str, Mapping[str, object]]] = []

    def verify_live2(_d: Path, r: str) -> ExitCheck:
        if forced_at:
            return ExitCheck(r, ())
        with dispatch.transaction(directory, initialize=False, read_only=True) as db:
            launch = attempt_members.stored(db, aid2)
        assert launch is not None
        return ExitCheck(r, (launch.processes[0],))

    def force_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome:
        forced_at.append(clock_now[0])
        return ForceOutcome("ended", "ended by force")

    def cleanup_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(accepted)
        return {"state": "removed"}

    cfg2 = RunnerConfig(
        close_wait_seconds=120,
        grace_seconds=45,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 15.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        verify_exit=verify_live2,
        force_end=force_record,
        cleanup=cleanup_record,
        on_event=lambda name, payload: events2.append((name, payload)),
    )
    out2 = runner.resume_run(directory, unwarned_run.run_id, env, config=cfg2)
    assert out2 is not None
    assert forced_at == [float(NOW + 45)]
    assert out2.state == "succeeded"
    assert out2.reason == "result stood; processes were ended by force after failing to exit"
    assert cleanups == [True]
    assert events2 == [
        (
            "job-finished",
            {
                "at": NOW + 45,
                "run_id": unwarned_run.run_id,
                "job": "unwarned-fin",
                "state": "succeeded",
                "reason": "result stood; processes were ended by force after failing to exit",
                "result_path": out2.result_path,
                "forced_close": True,
                "end_kind": "forced_close",
            },
        )
    ]


def test_runner_enforce_limit_finish_race_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(
            db, job="race-fin", source="manual", limit_minutes=1, created_at=NOW - 120
        )
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job="race-fin",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW - 120,
        )
        db.execute(
            "UPDATE job_runs SET state='running', started_at=?, warned_at=? WHERE run_id=?",
            (NOW - 120, NOW - 60, run.run_id),
        )
    aid, _ = _pin_job_attempt(directory, monkeypatch, created.receipt, table, pid=730)

    cleanups: list[bool] = []
    events: list[tuple[str, Mapping[str, object]]] = []
    forced = [False]

    def force_with_finish_race(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome:
        # Simulate worker running `slimemold job finish --failed` between _enforce_limit's check and force-end.
        _mark_finishing(directory, aid, run.run_id, outcome="failed", text="raced fail\n")
        forced[0] = True
        return ForceOutcome("ended", "ended by force")

    def verify_after_force(_d: Path, r: str) -> ExitCheck:
        assert forced[0] is True
        return ExitCheck(r, ())

    def cleanup_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: Callable[[Path], bool] | None = None,
    ) -> dict[str, str] | None:
        cleanups.append(accepted)
        return {"state": "removed"}

    cfg = RunnerConfig(
        grace_seconds=60,
        clock=lambda: float(NOW),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        verify_exit=verify_after_force,
        force_end=force_with_finish_race,
        cleanup=cleanup_record,
        on_event=lambda name, payload: events.append((name, payload)),
    )
    out = runner.resume_run(directory, run.run_id, env, config=cfg)
    assert out is not None
    assert out.state == "failed"
    assert (
        out.reason
        == "job session reported failure; processes were ended by force after failing to exit"
    )
    assert out.result_path is not None
    assert Path(out.result_path).read_text(encoding="utf-8") == "raced fail\n"
    assert cleanups == [False]
    assert events == [
        (
            "job-finished",
            {
                "at": NOW,
                "run_id": run.run_id,
                "job": "race-fin",
                "state": "failed",
                "reason": (
                    "job session reported failure; processes were ended by force after failing to exit"
                ),
                "result_path": out.result_path,
                "forced_close": True,
                "end_kind": "forced_close",
            },
        )
    ]


def test_runner_finishing_skips_claude_nudge_at_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(
            db, job="claude-deadline", source="manual", limit_minutes=1, created_at=NOW - 60
        )
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job="claude-deadline",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "anthropic", "first"),
            now=NOW - 60,
        )
        db.execute(
            "UPDATE job_runs SET started_at=?, warned_at=? WHERE run_id=?",
            (NOW - 60, NOW - 30, run.run_id),
        )
    aid, _ = _pin_job_attempt(
        directory, monkeypatch, created.receipt, table, harness="claude", pid=731
    )
    _mark_finishing(directory, aid, run.run_id, outcome="succeeded", text="ok\n")

    clock_now = [float(NOW)]
    nudges: list[str] = []
    forced = [False]

    def record_nudge(  # noqa: PLR0913
        _d: Path,
        _a: str,
        _s: str,
        _c: Call,
        *,
        key: str,
        body: str,
        phase: str = "start notice",
        settled: bool = False,
        harnesses: frozenset[str] | None = None,
        sender: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[bool, str | None]:
        nudges.append(key)
        return True, "n1"

    def verify_live(_d: Path, r: str) -> ExitCheck:
        if forced[0]:
            return ExitCheck(r, ())
        with dispatch.transaction(directory, initialize=False, read_only=True) as db:
            launch = attempt_members.stored(db, aid)
        assert launch is not None
        return ExitCheck(r, (launch.processes[0],))

    def force_record(
        _d: Path,
        _a: str,
        _e: Mapping[str, str],
        *,
        config_home: Path | None = None,
        config_dir: Path | None = None,
    ) -> ForceOutcome:
        forced[0] = True
        return ForceOutcome("ended", "ended by force")

    cfg = RunnerConfig(
        close_wait_seconds=120,
        grace_seconds=60,
        claude_nudge_after=30,
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 30.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        send_message=record_nudge,
        verify_exit=verify_live,
        force_end=force_record,
        cleanup=lambda *_a, **_k: {"state": "removed"},
    )
    out = runner.resume_run(directory, run.run_id, env, config=cfg)
    assert out is not None and out.state == "succeeded"
    assert forced[0] is True
    assert nudges == []


def test_runner_manual_skips_on_live_prior_attempt_and_unreadable_procs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table = {
        1: Process(0, STAMP, "/sbin/launchd"),
        OWN_PID: Process(1, STAMP, "/usr/bin/python3"),
    }
    with store.job_transaction(directory, initialize=True) as db:
        prior = store.create_run(
            db,
            job="nightly",
            source="manual",
            limit_minutes=5,
            created_at=NOW - 10,
        )
        created = store.insert_job_attempt(
            db,
            run_id=prior.run_id,
            job="nightly",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW - 10,
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', end_kind='still_running', ended_at=? "
            "WHERE run_id=?",
            (NOW - 5, prior.run_id),
        )
    aid, _ = _pin_job_attempt(directory, monkeypatch, created.receipt, table, pid=810)

    def fail_advance(*_a: object, **_k: object) -> StartupProgress:
        raise AssertionError("must not start a second attempt")

    proc_calls = [0]

    def counted_procs() -> Mapping[int, Process]:
        proc_calls[0] += 1
        return table

    skipped = runner.run_job(
        directory,
        _job("nightly"),
        env,
        source="manual",
        config=RunnerConfig(
            clock=lambda: float(NOW),
            own_pid=lambda: OWN_PID,
            processes=counted_procs,
            advance=fail_advance,
            choose_factory=_choose_factory,
        ),
    )
    assert skipped.state == "skipped"
    assert skipped.source == "manual"
    assert proc_calls[0] == 2
    assert (
        skipped.reason
        == f"previous run {prior.run_id} still has live processes (attempt {aid}, pids 810)"
    )

    # Fails closed if process table becomes unreadable when prior attempts exist.
    calls = [0]

    def flaky_procs() -> Mapping[int, Process]:
        calls[0] += 1
        if calls[0] == 1:
            return table
        raise OSError("ps broken")

    unverified = runner.run_job(
        directory,
        _job("nightly"),
        env,
        source="manual",
        config=RunnerConfig(
            clock=lambda: float(NOW + 1),
            own_pid=lambda: OWN_PID,
            processes=flaky_procs,
            advance=fail_advance,
            choose_factory=_choose_factory,
        ),
    )
    assert unverified.state == "skipped"
    assert unverified.reason == store.UNVERIFIED_PRIOR_REASON


def _install_fake_ps(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[int, list[str], float], str],
) -> list[int]:
    calls = [0]

    class FakePs:
        def __init__(self, args: Sequence[str], **_kw: object) -> None:
            self.args = list(args)
            self.returncode = 0
            self.stdout = None
            self.stderr = None

        def communicate(self, *, timeout: float) -> tuple[str, str]:
            calls[0] += 1
            return respond(calls[0], self.args, timeout), ""

        def kill(self) -> None:
            pass

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "Popen", FakePs)
    return calls


def test_resume_run_retries_slow_process_list_and_records_unclaimed_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    stamp_text = STAMP.strftime("%a %b %d %H:%M:%S %Y")
    full_stdout = f"1 0 {stamp_text} /sbin/launchd\n{OWN_PID} 1 {stamp_text} /usr/bin/python3\n"
    incomplete_stdout = "1 0 Thu Jan 01 00:00:00 1970 /sbin/launchd\n"

    with store.job_transaction(directory, initialize=True) as db:
        first = store.create_run(
            db, job="nightly", source="schedule", limit_minutes=5, created_at=NOW
        )
        second = store.create_run(
            db, job="other", source="schedule", limit_minutes=5, created_at=NOW
        )
        missing = store.create_run(
            db, job="missing", source="schedule", limit_minutes=5, created_at=NOW
        )

    def fail_once(call: int, args: list[str], timeout: float) -> str:
        if call == 1:
            raise subprocess.TimeoutExpired(args, timeout)
        return full_stdout

    read_calls = _install_fake_ps(monkeypatch, fail_once)
    resumed = runner.resume_run_with_status(
        directory,
        first.run_id,
        env,
        job=None,
        config=RunnerConfig(
            clock=lambda: float(NOW + 1),
            own_pid=lambda: OWN_PID,
            choose_factory=_choose_factory,
        ),
    )
    assert resumed.error is None
    assert resumed.run is not None and resumed.run.state == "failed"
    assert read_calls[0] == 2

    def always_timeout(_call: int, args: list[str], timeout: float) -> str:
        raise subprocess.TimeoutExpired(args, timeout)

    _install_fake_ps(monkeypatch, always_timeout)
    failed = runner.resume_run_with_status(
        directory,
        second.run_id,
        env,
        job=None,
        config=RunnerConfig(clock=lambda: float(NOW + 2), own_pid=lambda: OWN_PID),
    )
    assert failed.run is None
    assert failed.error == "could not read the process list: timed out after 3 seconds"
    with store.job_transaction(directory, initialize=False, read_only=True) as db:
        stored_second = store.get_run(db, second.run_id)
    assert stored_second is not None and stored_second.watcher_pid is None
    assert stored_second.reason == failed.error

    _install_fake_ps(monkeypatch, lambda _call, _args, _timeout: incomplete_stdout)
    incomplete = runner.resume_run_with_status(
        directory,
        missing.run_id,
        env,
        job=None,
        config=RunnerConfig(clock=lambda: float(NOW + 4), own_pid=lambda: OWN_PID),
    )
    assert incomplete.run is None
    assert incomplete.error == "could not read the process list: incomplete process snapshot"
    with store.job_transaction(directory, initialize=False, read_only=True) as db:
        stored_missing = store.get_run(db, missing.run_id)
    assert stored_missing is not None and stored_missing.reason == incomplete.error

    history = history_store.read(directory / history_store.NAME)
    recover_errors = [
        record.entry.body
        for record in history.records
        if record.entry.body.get("event") == "job-recover"
        and record.entry.body.get("status") == "error"
    ]
    assert {item["run_id"] for item in recover_errors} == {second.run_id, missing.run_id}


def test_resume_run_fails_closed_without_overwriting_reason_on_fresh_ps_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    stamp_text = STAMP.strftime("%a %b %d %H:%M:%S %Y")
    full_stdout = f"1 0 {stamp_text} /sbin/launchd\n{OWN_PID} 1 {stamp_text} /usr/bin/python3\n"

    with store.job_transaction(directory, initialize=True) as db:
        claimed_dead = store.create_run(
            db, job="resilient", source="schedule", limit_minutes=5, created_at=NOW
        )
        assert store.claim_watcher(db, claimed_dead.run_id, 999999, int(STAMP.timestamp()))
        terminal = store.create_run(
            db,
            job="done",
            source="schedule",
            state="succeeded",
            limit_minutes=5,
            created_at=NOW,
            ended_at=NOW,
        )

    wrote_during_fresh = [False]

    def fail_second_read(call: int, args: list[str], timeout: float) -> str:
        if call == 1:
            return full_stdout
        if not wrote_during_fresh[0]:
            with store.job_transaction(directory, initialize=False, timeout=0.5) as db:
                db.execute(
                    "UPDATE job_runs SET reason = 'concurrent' WHERE run_id = ?", (terminal.run_id,)
                )
                wrote_during_fresh[0] = True
        raise subprocess.TimeoutExpired(args, timeout)

    _install_fake_ps(monkeypatch, fail_second_read)
    blocked = runner.resume_run_with_status(
        directory,
        claimed_dead.run_id,
        env,
        job=None,
        config=RunnerConfig(clock=lambda: float(NOW + 3), own_pid=lambda: OWN_PID),
    )
    assert wrote_during_fresh[0] is True
    assert blocked.run is None
    assert blocked.error == "could not read the process list: timed out after 3 seconds"

    def forbid_ps() -> dict[int, Process]:
        raise AssertionError("must not read ps for terminal run")

    done = runner.resume_run_with_status(
        directory,
        terminal.run_id,
        env,
        job=None,
        config=RunnerConfig(
            clock=lambda: float(NOW + 4),
            own_pid=lambda: OWN_PID,
            processes=forbid_ps,
            claim_processes=forbid_ps,
        ),
    )
    assert done == runner.ResumeResult(None, None)
    with store.job_transaction(directory, initialize=False, read_only=True) as db:
        stored_dead = store.get_run(db, claimed_dead.run_id)
    assert stored_dead is not None
    assert stored_dead.watcher_pid == 999999
    assert stored_dead.reason is None

    history = history_store.read(directory / history_store.NAME)
    assert any(
        record.entry.body.get("event") == "job-recover"
        and record.entry.body.get("status") == "error"
        and record.entry.body.get("run_id") == claimed_dead.run_id
        for record in history.records
    )


def test_claim_watcher_and_mark_started_clear_only_watcher_reasons(tmp_path: Path) -> None:
    directory = tmp_path / "clock"
    with store.job_transaction(directory, initialize=True) as db:
        watcher_run = store.create_run(
            db, job="alpha", source="schedule", limit_minutes=5, created_at=NOW
        )
        assert store.note_unclaimed_watcher_reason(
            db, watcher_run.run_id, "could not read the process list: timed out after 3 seconds"
        )
        assert store.claim_watcher(db, watcher_run.run_id, 42, NOW, expected=(None, None))
        after_claim = store.get_run(db, watcher_run.run_id)
        assert after_claim is not None and after_claim.reason is None

        kept = store.create_run(
            db,
            job="beta",
            source="schedule",
            limit_minutes=5,
            created_at=NOW,
            reason="custom note",
        )
        assert store.claim_watcher(db, kept.run_id, 43, NOW, expected=(None, None))
        started_kept = store.mark_started(
            db, kept.run_id, watcher_pid=43, watcher_started_at=NOW, started_at=NOW + 1
        )
        assert started_kept is not None and started_kept.reason == "custom note"

        stale_started = store.create_run(
            db,
            job="gamma",
            source="schedule",
            limit_minutes=5,
            created_at=NOW,
            reason="watcher did not register within 15s",
        )
        assert store.claim_watcher(db, stale_started.run_id, 44, NOW)
        claimed_gamma = store.get_run(db, stale_started.run_id)
        assert claimed_gamma is not None and claimed_gamma.reason is None

        dead_takeover = store.create_run(
            db,
            job="delta",
            source="schedule",
            limit_minutes=5,
            created_at=NOW,
            reason="watcher did not register within 15s",
        )
        assert store.claim_watcher(db, dead_takeover.run_id, 45, NOW)
        assert store.note_unclaimed_watcher_reason(db, dead_takeover.run_id, "watcher") is False
        db.execute(
            "UPDATE job_runs SET reason = ? WHERE run_id = ?",
            ("watcher pid 45 exited", dead_takeover.run_id),
        )
        assert store.claim_watcher(db, dead_takeover.run_id, 46, NOW + 1, expected=(45, NOW))
        taken = store.get_run(db, dead_takeover.run_id)
        assert taken is not None and taken.reason is None
