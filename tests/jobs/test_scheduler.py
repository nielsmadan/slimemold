import argparse
import json
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fixtures.dispatch_fixture import Worker, ready_worker
from slimemold.commands import clock as cmd_clock
from slimemold.commands import common as cmd_common
from slimemold.commands import cycle as cmd_cycle
from slimemold.config import service_policy
from slimemold.jobs import alerts, definitions, finish, runner, scheduler, store, triggers
from slimemold.runtime import store as history_store
from slimemold.runtime.events import Sink
from slimemold.runtime.self_exit import Process, startup_process_table
from slimemold.spores import attempt_start, dispatch, spore_levels
from slimemold.spores.attempt_exit import ExitCheck
from slimemold.spores.attempt_readiness import Readiness
from slimemold.spores.attempt_start import StartupProgress
from slimemold.spores.dispatch import Choice

BASE_NOW = int(datetime(2026, 12, 26, 10, 0, tzinfo=UTC).timestamp())
BASE_MINUTE = BASE_NOW // 60
OWN_PID = 888


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def _proc(_pid: int, started_at: int) -> Process:
    return Process(1, datetime.fromtimestamp(started_at, UTC), "python3")


def _own_pid() -> int:
    return OWN_PID


def _fake_procs(
    extra: Mapping[int, Process] | None = None,
) -> Callable[[], Mapping[int, Process]]:
    table: dict[int, Process] = {OWN_PID: _proc(OWN_PID, BASE_NOW - 10)}
    if extra is not None:
        table.update(extra)
    return lambda: dict(table)


def _noop_spawn(_argv: Sequence[str], _env: Mapping[str, str]) -> None:
    return None


def _recover_watchers(  # noqa: PLR0913
    state_dir: Path,
    config_path: Path | None,
    *,
    env: Mapping[str, str],
    as_clock: bool,
    apply: bool,
    spawner: scheduler.Spawner = _noop_spawn,
    proc_table: Callable[[], Mapping[int, Process]] | None = None,
    own_pid: Callable[[], int] = _own_pid,
    config_dir: Path | None = None,
    alert_command: object = None,
    now: int | None = None,
    clock: Callable[[], float] | None = None,
    sink: Sink | None = None,
) -> list[dict[str, object]]:
    return scheduler.recover_orphaned_watchers(
        state_dir,
        config_path,
        env=env,
        as_clock=as_clock,
        apply=apply,
        spawner=spawner,
        proc_table=_fake_procs() if proc_table is None else proc_table,
        own_pid=own_pid,
        config_dir=config_dir,
        alert_command=alert_command,
        now=now,
        clock=clock,
        sink=sink,
    )


def _tick_jobs(  # noqa: PLR0913
    config_path: Path,
    state_dir: Path,
    *,
    env: Mapping[str, str],
    account_home: Path | None,
    as_clock: bool,
    apply: bool,
    now: float | None = None,
    alert_command: object = None,
    sink: Sink | None = None,
    spawner: scheduler.Spawner = _noop_spawn,
    proc_table: Callable[[], Mapping[int, Process]] | None = None,
    own_pid: Callable[[], int] = _own_pid,
    availability: scheduler.AvailabilityFn = scheduler._check_availability,
    trigger_runner: Callable[..., list[dict[str, object]]] = triggers.run_trigger,
    start_decision: Callable[[], service_policy.StartDecision] = (
        service_policy.installed_start_decision
    ),
    localtime: scheduler.LocalTimeFn = datetime.fromtimestamp,
    trigger_budget_seconds: float = scheduler.DEFAULT_TRIGGER_TICK_BUDGET_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[dict[str, object]]:
    return scheduler.tick_jobs(
        config_path,
        state_dir,
        env=env,
        account_home=account_home,
        as_clock=as_clock,
        apply=apply,
        now=now,
        alert_command=alert_command,
        sink=sink,
        spawner=spawner,
        proc_table=_fake_procs() if proc_table is None else proc_table,
        own_pid=own_pid,
        availability=availability,
        trigger_runner=trigger_runner,
        start_decision=start_decision,
        localtime=localtime,
        trigger_budget_seconds=trigger_budget_seconds,
        monotonic=monotonic,
    )


def _allowed() -> service_policy.StartDecision:
    return service_policy.StartDecision("allowed", "ok")


def _write_fake_sender(tmp_path: Path, log_path: Path) -> Path:
    script = tmp_path / "fake-alert"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "body = sys.stdin.read()\n"
        f"log = pathlib.Path({str(log_path)!r})\n"
        "with log.open('a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'body': body}) + '\\n')\n"
        "print(json.dumps({'ok': True, 'id': 1}))\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _read_sent(log_path: Path) -> list[dict[str, object]]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]


def _setup_fleet(
    tmp_path: Path, *, with_jobs: bool = True, with_alerts: bool = False
) -> tuple[Path, Path, Path, Path]:
    config_dir = tmp_path / "config/slimemold"
    config_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir(parents=True)
    spores_dir = agents_dir / "spores"
    spores_dir.mkdir(parents=True)
    (spores_dir / "profiles.toml").write_text(
        '[oak]\nharness = "claude"\nmodel = "sonnet"\neffort = "medium"\n',
        encoding="utf-8",
    )
    (spores_dir / "levels.toml").write_text('[mid]\nanthropic = "oak"\n', encoding="utf-8")
    bellhop_config = tmp_path / "config/bellhop/config.toml"
    bellhop_config.parent.mkdir(parents=True, exist_ok=True)
    bellhop_config.write_text("[agents]\n", encoding="utf-8")
    schedule = tmp_path / "schedule.jsonl"
    schedule.write_text("", encoding="utf-8")
    config_path = config_dir / "config.toml"
    config_path.write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "wrappers"}"\n'
        f'bellhop_config = "{bellhop_config}"\n'
        f'default_cwd = "{tmp_path}"\n'
        f'schedule_file = "{schedule}"\n'
        "[homes]\n",
        encoding="utf-8",
    )
    if with_jobs:
        jobs_dir = agents_dir / "jobs"
        jobs_dir.mkdir()
        (jobs_dir / "AGENTS.md").write_text("Follow job rules.\n", encoding="utf-8")
    if with_alerts:
        (config_dir / "alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
    return config_path, state_dir, agents_dir, config_dir


def _write_job(
    agents_dir: Path,
    name: str,
    *,
    cron: str | None = None,
    trigger_every: int | None = None,
    limit: int = 30,
) -> Path:
    folder = agents_dir / "jobs" / name
    folder.mkdir(parents=True, exist_ok=True)
    lines = ['level = "mid"', 'project = "widgets"', f"limit = {limit}"]
    if cron is not None:
        lines.append(f'cron = "{cron}"')
    if trigger_every is not None:
        cmd_json = json.dumps(["trigger-cmd", name])
        lines.append(f"[trigger]\ncommand = {cmd_json}\nevery = {trigger_every}")
    (folder / "job.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "brief.md").write_text("Run checks.\n", encoding="utf-8")
    return folder


def test_absent_jobs_dir_is_noop_without_creating_state(tmp_path: Path) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False)
    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        availability=lambda *_a: None,
        localtime=_utc,
    )
    assert events == []
    assert not (state_dir / dispatch.NAME).exists()
    assert not (state_dir / scheduler.LOCK_NAME).exists()


def test_bad_definition_isolated_beside_good_job_and_alerted_once(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    _write_job(agents_dir, "good", cron="0 10 * * *")
    bad = agents_dir / "jobs" / "broken"
    bad.mkdir()
    (bad / "job.toml").write_text("not valid toml = [\n", encoding="utf-8")
    spawned: list[tuple[list[str], Mapping[str, str]]] = []

    def spawn(argv: Sequence[str], env: Mapping[str, str]) -> None:
        spawned.append((list(argv), env))

    first = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        alert_command=str(sender),
        spawner=spawn,
        availability=lambda *_a: None,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert any(e["event"] == "job-definition-error" and e["job"] == "broken" for e in first)
    assert any(e["event"] == "job-schedule" and e["job"] == "good" for e in first)
    assert len(spawned) == 1
    assert "--resume" in spawned[0][0]
    assert len(_read_sent(log_path)) == 1
    sent_argv = _read_sent(log_path)[0]["argv"]
    assert isinstance(sent_argv, list)
    assert sent_argv[sent_argv.index("--key") + 1].startswith("slimemold-job-def-broken-")
    with store.job_transaction(state_dir, initialize=False) as db:
        good_run = store.active_run(db, "good")
        assert good_run is not None
        assert store.claim_watcher(db, good_run.run_id, OWN_PID, BASE_NOW - 10)

    history = history_store.read(state_dir / history_store.NAME)
    assert any(r.entry.body.get("event") == "job-definition-error" for r in history.records)

    second = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 60,
        alert_command=str(sender),
        spawner=spawn,
        availability=lambda *_a: None,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert not any(e["event"] == "job-definition-error" for e in second)
    assert len(_read_sent(log_path)) == 1

    _write_job(agents_dir, "broken", cron="30 10 * * *")
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 120,
        alert_command=str(sender),
        spawner=spawn,
        availability=lambda *_a: None,
        start_decision=_allowed,
        localtime=_utc,
    )
    (bad / "job.toml").write_text("not valid toml = [\n", encoding="utf-8")
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 180,
        alert_command=str(sender),
        spawner=spawn,
        availability=lambda *_a: None,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(_read_sent(log_path)) == 2


def test_orphaned_watcher_recovered_when_paused_and_definition_removed(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_jobs=False)
    with store.job_transaction(state_dir, initialize=True) as db:
        dead = store.create_run(
            db, job="orphan", source="schedule", limit_minutes=10, created_at=BASE_NOW - 60
        )
        store.claim_watcher(db, dead.run_id, 111, BASE_NOW - 60)
        unclaimed = store.create_run(
            db, job="fresh", source="manual", limit_minutes=10, created_at=BASE_NOW - 30
        )
        live = store.create_run(
            db, job="active", source="manual", limit_minutes=10, created_at=BASE_NOW - 20
        )
        store.claim_watcher(db, live.run_id, 222, BASE_NOW - 20)
    assert not (agents_dir / "jobs").exists()

    def broken_procs() -> Mapping[int, Process]:
        raise OSError("ps failed")

    unavailable = _recover_watchers(
        state_dir, config_path, env={}, as_clock=False, apply=True, proc_table=broken_procs
    )
    assert unavailable[0]["status"] == "unavailable"

    spawned: list[list[str]] = []
    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=True,
        apply=True,
        now=BASE_NOW,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        proc_table=_fake_procs({222: _proc(222, BASE_NOW - 20)}),
        start_decision=lambda: service_policy.StartDecision("paused", "maintenance"),
        localtime=_utc,
    )
    assert {e["run_id"] for e in events if e["status"] == "restarted"} == {
        dead.run_id,
        unclaimed.run_id,
    }
    assert len(spawned) == 2
    assert all("--as-clock" in argv and "--resume" in argv for argv in spawned)


def test_orphaned_watcher_spawn_oserror_marks_failed_and_alerts(tmp_path: Path) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    with store.job_transaction(state_dir, initialize=True) as db:
        run = store.create_run(
            db, job="orphan", source="schedule", limit_minutes=10, created_at=BASE_NOW - 60
        )

    def fail_spawn(_argv: Sequence[str], _env: Mapping[str, str]) -> None:
        raise OSError("fork denied")

    events = _recover_watchers(
        state_dir,
        config_path,
        env={},
        as_clock=False,
        apply=True,
        spawner=fail_spawn,
        alert_command=str(sender),
        now=BASE_NOW,
    )
    assert events[0]["status"] == "error"
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        updated = store.get_run(db, run.run_id)
        assert updated is not None and updated.state == "failed"
        assert updated.alert_emitted is True
        assert store.active_run(db, "orphan") is None
    assert len(_read_sent(log_path)) == 1


def test_scheduled_job_cannot_start_a_training_profile_on_client_code(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "nightly", cron="0 10 * * *")
    (agents_dir / "spores/projects.toml").write_text('[projects]\nwidgets="client"\n')
    spawned: list[list[str]] = []
    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=True,
        apply=True,
        now=BASE_NOW,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        start_decision=_allowed,
        localtime=_utc,
    )
    assert "oak trains on requests" in str(events)
    assert spawned == []


def test_late_slot_held_while_paused_or_deferred_then_made_up_once(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "nightly", cron="0 10 * * *")
    spawned: list[list[str]] = []

    paused = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=True,
        apply=True,
        now=BASE_NOW,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        start_decision=lambda: service_policy.StartDecision("paused", "paused"),
        localtime=_utc,
    )
    assert paused[0]["status"] == "deferred"
    assert spawned == []
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        sched = store.get_schedule_state(db, "nightly")
        assert sched is not None and sched.pending_slot_minute == BASE_MINUTE

    deferred = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=True,
        apply=True,
        now=BASE_NOW + 120,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: ("deferred", "all subscriptions full"),
        start_decision=lambda: service_policy.StartDecision("allowed", "ok"),
        localtime=_utc,
    )
    assert deferred[0]["status"] == "deferred"
    assert spawned == []

    started = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=True,
        apply=True,
        now=BASE_NOW + 240,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        start_decision=lambda: service_policy.StartDecision("allowed", "ok"),
        localtime=_utc,
    )
    assert started[0]["status"] == "started"
    assert started[0]["slot_minute"] == BASE_MINUTE
    assert len(spawned) == 1
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        sched = store.get_schedule_state(db, "nightly")
        assert sched is not None
        assert sched.pending_slot_minute is None
        assert sched.last_slot_minute == BASE_MINUTE


@pytest.mark.parametrize("source", ["schedule", "trigger"])
@pytest.mark.parametrize("hold", ["paused", "deferred", "retry-deferred"])
def test_late_start_hold_leaves_work_for_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, hold: str
) -> None:
    config_path, state_dir, agents_dir, config_dir = _setup_fleet(tmp_path, with_alerts=True)
    if source == "schedule":
        _write_job(agents_dir, "weekly", cron="0 10 * * 6")
    else:
        _write_job(agents_dir, "weekly", trigger_every=1)
    job = definitions.load_jobs(agents_dir).jobs["weekly"]
    items: list[dict[str, object]] = [{"id": "one"}, {"id": "two"}]
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    on_event, on_terminal = alerts.runner_callbacks(
        config_dir, state_dir, {}, alert_command=str(sender)
    )

    def tick(offset: int) -> list[dict[str, object]]:
        return _tick_jobs(
            config_path,
            state_dir,
            env={},
            account_home=tmp_path,
            as_clock=True,
            apply=True,
            now=BASE_NOW + offset,
            availability=lambda *_a: None,
            start_decision=_allowed,
            trigger_runner=lambda *_a, **_kw: items,
            localtime=_utc,
        )

    def choose(previous: str | None) -> Choice:
        if hold == "deferred" or (hold == "retry-deferred" and previous is not None):
            raise spore_levels.Deferred("all subscriptions full")
        return Choice("oak", "anthropic", "first")

    def failed_start(directory: Path, receipt: str, *_a: object, **_kw: object) -> StartupProgress:
        attempt = dispatch.begin_attempt(directory, receipt).id
        return StartupProgress(attempt, Readiness("failed", "worker refused", None))

    def complete(directory: Path, receipt: str, *_a: object, **_kw: object) -> StartupProgress:
        attempt = dispatch.begin_attempt(directory, receipt).id
        worker = Worker(directory, "pi", monkeypatch, existing=(receipt, attempt))
        ready_worker(worker, monkeypatch)
        result = tmp_path / "result.md"
        result.write_text("done\n")
        finish.finish_job(directory, result, call=worker.call, now=BASE_NOW + 60)
        return StartupProgress(attempt, Readiness("ready", "ready", worker.sid))

    (first,) = tick(0)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused", "maintenance"),
    )
    held = runner.resume_run(
        state_dir,
        str(first["run_id"]),
        {},
        job=job,
        config=runner.RunnerConfig(
            clock=lambda: BASE_NOW,
            own_pid=_own_pid,
            processes=_fake_procs(),
            claim_processes=_fake_procs(),
            choose_factory=lambda *_a: choose,
            on_event=on_event,
            on_terminal=on_terminal,
            advance=failed_start if hold == "retry-deferred" else attempt_start.advance_startup,
        ),
    )
    assert held is not None
    assert held.state == "skipped"
    assert _read_sent(log_path) == []
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.get_run(db, held.run_id) == held
        assert store.pending_run_alerts(db) == []
        schedule = store.get_schedule_state(db, job.name)
        assert (
            db.execute("SELECT item_id, failures FROM job_trigger_item_failures").fetchall() == []
        )
        assert store.handed_over_items(db, job.name, ["one", "two"]) == set()
    if source == "schedule":
        assert schedule is not None and schedule.pending_slot_minute == BASE_MINUTE
    else:
        assert held.input_ids == ("one", "two")

    monkeypatch.setattr(service_policy, "installed_start_decision", _allowed)
    (second,) = tick(60)
    assert second["status"] == "started"
    assert second["slot_minute"] == first["slot_minute"]
    assert second["run_id"] != first["run_id"]
    finished = runner.resume_run(
        state_dir,
        str(second["run_id"]),
        {},
        job=job,
        config=runner.RunnerConfig(
            clock=lambda: BASE_NOW + 60,
            own_pid=_own_pid,
            processes=_fake_procs(),
            claim_processes=_fake_procs(),
            choose_factory=lambda *_a: lambda _prev: Choice("oak", "anthropic", "first"),
            advance=complete,
            verify_exit=lambda _d, r: ExitCheck(r, ()),
            on_event=on_event,
            on_terminal=on_terminal,
        ),
    )
    assert finished is not None and finished.state == "succeeded"
    assert finished.input_ids == held.input_ids
    assert tick(120) == []
    assert _read_sent(log_path) == []


def test_multi_slot_gap_collapses_into_one_missed_and_catches_up_latest(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    _write_job(agents_dir, "hourly", cron="0 * * * *")
    with store.job_transaction(state_dir, initialize=True) as db:
        store.save_schedule_state(
            db, store.ScheduleState("hourly", BASE_MINUTE - 60, BASE_MINUTE - 60, None)
        )
    spawned: list[list[str]] = []
    later = BASE_NOW + 3 * 3600
    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=later,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        start_decision=_allowed,
        localtime=_utc,
    )
    missed = [e for e in events if e.get("status") == "missed"]
    assert len(missed) == 2
    assert missed[0]["slot_minute"] == BASE_MINUTE - 60
    assert missed[0]["reason"] == "superseded by next scheduled slot"
    assert missed[1]["slot_minute"] == BASE_MINUTE + 120
    assert missed[1]["reason"] == "missed scheduled slot (and 2 earlier slots)"
    assert any(
        e.get("status") == "started" and e["slot_minute"] == BASE_MINUTE + 180 for e in events
    )
    assert len(spawned) == 1
    assert len(_read_sent(log_path)) == 2


def test_active_run_skips_schedule_and_trigger_without_handing_over(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    _write_job(agents_dir, "combo", cron="0 10 * * *", trigger_every=5)
    with store.job_transaction(state_dir, initialize=True) as db:
        active = store.create_run(
            db, job="combo", source="manual", limit_minutes=30, created_at=BASE_NOW - 10
        )
        store.claim_watcher(db, active.run_id, 222, BASE_NOW - 10)
    spawned: list[list[str]] = []
    trigger_calls = 0

    def fail_if_polled(
        _cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        nonlocal trigger_calls
        trigger_calls += 1
        return [{"id": "item-1"}]

    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(list(argv)),
        proc_table=_fake_procs({222: _proc(222, BASE_NOW - 10)}),
        availability=lambda *_a: None,
        trigger_runner=fail_if_polled,
        start_decision=_allowed,
        localtime=_utc,
    )
    skipped = [e for e in events if e.get("status") == "skipped"]
    assert len(skipped) == 1
    assert skipped[0]["source"] == "schedule"
    assert trigger_calls == 0
    assert spawned == []
    assert _read_sent(log_path) == []
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "combo", ["item-1"]) == set()
        assert store.get_trigger_state(db, "combo") is None
        assert [r.source for r in store.list_runs(db, job="combo") if r.state == "skipped"] == [
            "schedule"
        ]
        sched = store.get_schedule_state(db, "combo")
        assert sched is not None and sched.pending_slot_minute is None


def test_trigger_interval_handover_and_error_recovery(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    _write_job(agents_dir, "watcher", trigger_every=10)
    calls = 0
    spawned: list[list[str]] = []

    def fail_trigger(
        _cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        raise triggers.TriggerError("source down")

    err_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=fail_trigger,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert err_events[0]["status"] == "error"
    assert calls == 1
    assert len(_read_sent(log_path)) == 1
    assert spawned == []

    # Within interval: trigger command not called again.
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 60,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=fail_trigger,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert calls == 1

    # After interval: same error is deduplicated.
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 600,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=fail_trigger,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert calls == 2
    assert len(_read_sent(log_path)) == 1

    # Success starts run, writes input file, and clears resolved error alert.
    ok_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 1200,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=lambda _cmd, env, timeout_seconds=30.0: [{"id": "t1", "v": 1}],
        start_decision=_allowed,
        localtime=_utc,
    )
    assert ok_events[0]["status"] == "started"
    assert len(spawned) == 1
    run_id = str(ok_events[0]["run_id"])
    with store.job_transaction(state_dir, initialize=False) as db:
        tstate = store.get_trigger_state(db, "watcher")
        assert tstate is not None and tstate.last_error is None
        run = store.get_run(db, run_id)
        assert run is not None and run.input_path is not None
        assert json.loads(Path(run.input_path).read_text(encoding="utf-8")) == [
            {"id": "t1", "v": 1}
        ]
        db.execute(
            "UPDATE job_runs SET state = 'succeeded', ended_at = ? WHERE run_id = ?",
            (BASE_NOW + 1210, run_id),
        )
        store.record_handed_over_items(db, "watcher", run_id, ["t1"], BASE_NOW + 1210)

    # Handed-over item starts nothing.
    repeat = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 1800,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=lambda _cmd, env, timeout_seconds=30.0: [{"id": "t1", "v": 1}],
        start_decision=_allowed,
        localtime=_utc,
    )
    assert repeat == []
    assert len(spawned) == 1

    # Recurrence of the same trigger error alerts again because previous error resolved.
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 2400,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=fail_trigger,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(_read_sent(log_path)) == 2


def test_dry_run_touches_nothing(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "both", cron="0 10 * * *", trigger_every=5)
    bad = agents_dir / "jobs" / "bad"
    bad.mkdir()
    (bad / "job.toml").write_text("bad = [\n", encoding="utf-8")
    triggered = False

    def fail_if_called(
        _cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        nonlocal triggered
        triggered = True
        return [{"id": "x"}]

    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=False,
        now=BASE_NOW,
        trigger_runner=fail_if_called,
        spawner=lambda *_a: (_ for _ in ()).throw(AssertionError("should not spawn")),
        localtime=_utc,
    )
    assert not triggered
    assert not (state_dir / dispatch.NAME).exists()
    assert not (state_dir / scheduler.LOCK_NAME).exists()
    statuses = {(e["event"], e["status"]) for e in events}
    assert ("job-definition-error", "error") in statuses
    assert ("job-schedule", "planned") in statuses
    assert ("job-trigger", "due") in statuses


def test_busy_lock_returns_without_running(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "nightly", cron="0 10 * * *")
    with scheduler._jobs_tick_lock(state_dir) as held:
        assert held is True
        events = _tick_jobs(
            config_path,
            state_dir,
            env={},
            account_home=tmp_path,
            as_clock=False,
            apply=True,
            now=BASE_NOW,
            availability=lambda *_a: None,
            localtime=_utc,
        )
        assert events == []


def test_runner_callbacks_record_history_and_emit_fault_alerts(tmp_path: Path) -> None:
    _config_path, state_dir, _, config_dir = _setup_fleet(
        tmp_path, with_jobs=False, with_alerts=True
    )
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    on_event, on_terminal = alerts.runner_callbacks(
        config_dir, state_dir, {}, alert_command=str(sender)
    )
    on_event("job-started", {"at": BASE_NOW, "run_id": "a" * 32, "job": "nightly"})
    with store.job_transaction(state_dir, initialize=True) as db:
        ok = store.create_run(
            db,
            job="ok",
            source="manual",
            limit_minutes=5,
            created_at=BASE_NOW,
            state="succeeded",
            ended_at=BASE_NOW + 5,
        )
        bad = store.create_run(
            db,
            job="bad",
            source="manual",
            limit_minutes=5,
            created_at=BASE_NOW,
            state="failed",
            reason="boom",
            ended_at=BASE_NOW + 5,
        )
    on_terminal(ok)
    on_terminal(bad)
    assert len(_read_sent(log_path)) == 1
    assert f"slimemold-job-{bad.run_id}" in str(_read_sent(log_path)[0]["argv"])
    page = history_store.read(state_dir / history_store.NAME)
    assert page.records[0].entry.body["event"] == "job-started"


def test_clock_integration_runs_jobs_and_recovers_while_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    _write_job(agents_dir, "nightly", cron="0 10 * * *")
    calls: list[str] = []

    def fake_tick_jobs(*_a: object, **_kw: object) -> list[dict[str, object]]:
        calls.append("tick_jobs")
        return []

    def fake_recover(*_a: object, **_kw: object) -> list[dict[str, object]]:
        calls.append("recover")
        return []

    monkeypatch.setattr(cmd_clock, "tick", lambda *_a, **_kw: 0)
    monkeypatch.setattr(scheduler, "tick_jobs", fake_tick_jobs)
    monkeypatch.setattr(scheduler, "recover_orphaned_watchers", fake_recover)
    args = argparse.Namespace(
        command="tick",
        as_clock=False,
        config=config_path,
        schedule=None,
        state_dir=state_dir,
        apply=True,
    )
    assert cmd_clock.run_clock(args) == 0
    assert calls == ["tick_jobs"]

    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(frozenset({"lead"}), tmp_path / "pause"),
    )
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _marker: service_policy.StartDecision("paused", "maintenance"),
    )
    monkeypatch.setattr(cmd_cycle, "serve_cycle_request", lambda *_a: None)
    monkeypatch.setattr(cmd_common, "service_paths", lambda paths: paths)
    paused_args = argparse.Namespace(
        command="tick",
        as_clock=True,
        config=None,
        schedule=None,
        state_dir=None,
        apply=True,
    )
    monkeypatch.setattr(
        cmd_common,
        "clock_paths",
        lambda _a: cmd_common.ClockPaths(tmp_path, tmp_path / "config", state_dir, {}, None),
    )
    assert cmd_clock.run_clock(paused_args) == 0
    assert calls == ["tick_jobs", "recover"]

    schedule_file = tmp_path / "custom-schedule.jsonl"
    schedule_file.write_text("", encoding="utf-8")
    sched_args = argparse.Namespace(
        command="tick",
        as_clock=False,
        config=config_path,
        schedule=schedule_file,
        state_dir=state_dir,
        apply=True,
    )
    assert cmd_clock.run_clock(sched_args) == 0
    assert calls == ["tick_jobs", "recover"]

    def explode(*_a: object, **_kw: object) -> list[dict[str, object]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(scheduler, "tick_jobs", explode)
    assert cmd_clock.clock_command(args) == 0


def test_non_as_clock_tick_holds_slot_and_skips_trigger_when_paused(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "combo", cron="0 10 * * *", trigger_every=5)
    spawned: list[list[str]] = []
    trigger_calls = 0

    def fail_if_called(
        _cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        nonlocal trigger_calls
        trigger_calls += 1
        return [{"id": "item-1"}]

    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=fail_if_called,
        start_decision=lambda: service_policy.StartDecision("paused", "maintenance"),
        localtime=_utc,
    )
    assert [e["status"] for e in events] == ["deferred"]
    assert trigger_calls == 0
    assert spawned == []
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        sched = store.get_schedule_state(db, "combo")
        assert sched is not None and sched.pending_slot_minute == BASE_MINUTE
        assert store.get_trigger_state(db, "combo") is None
        assert store.active_run(db, "combo") is None


def test_recover_orphaned_watchers_respects_lock_and_unclaimed_grace(tmp_path: Path) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False)
    dispatch.record_request(
        state_dir,
        dispatch.Request("widgets", "task-1", "lead", "oak", "Work.\n"),
        now=BASE_NOW,
    )
    assert (
        _recover_watchers(state_dir, config_path, env={}, as_clock=False, apply=True, now=BASE_NOW)
        == []
    )
    assert not (state_dir / scheduler.LOCK_NAME).exists()

    with store.job_transaction(state_dir, initialize=True) as db:
        fresh = store.create_run(
            db, job="fresh", source="manual", limit_minutes=10, created_at=BASE_NOW - 5
        )
        stale = store.create_run(
            db, job="stale", source="manual", limit_minutes=10, created_at=BASE_NOW - 20
        )

    spawned: list[list[str]] = []
    with scheduler._jobs_tick_lock(state_dir) as held:
        assert held is True
        assert (
            _recover_watchers(
                state_dir,
                config_path,
                env={},
                as_clock=False,
                apply=True,
                spawner=lambda argv, _env: spawned.append(list(argv)),
                now=BASE_NOW,
            )
            == []
        )
    assert spawned == []

    events = _recover_watchers(
        state_dir,
        config_path,
        env={},
        as_clock=False,
        apply=True,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        now=BASE_NOW,
    )
    assert [e["run_id"] for e in events] == [stale.run_id]
    assert fresh.run_id not in {e["run_id"] for e in events}


def test_absent_jobs_dir_with_existing_dispatch_db_does_not_create_lock(tmp_path: Path) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False)
    dispatch.record_request(
        state_dir,
        dispatch.Request("widgets", "task-1", "lead", "oak", "Work.\n"),
        now=BASE_NOW,
    )
    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        localtime=_utc,
    )
    assert events == []
    assert not (state_dir / scheduler.LOCK_NAME).exists()


def test_runtime_availability_error_records_history_and_alerts_then_clears(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    _write_job(agents_dir, "nightly", cron="0 10 * * *", trigger_every=5)
    avail: list[tuple[str, str] | None] = [("error", "unknown project")]

    first = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        alert_command=str(sender),
        availability=lambda *_a: avail[0],
        trigger_runner=lambda _cmd, env, timeout_seconds=30.0: [{"id": "i1"}],
        start_decision=_allowed,
        localtime=_utc,
    )
    assert [e["status"] for e in first] == ["error", "error"]
    assert len(_read_sent(log_path)) == 1
    history = history_store.read(state_dir / history_store.NAME)
    assert any(r.entry.body.get("reason") == "unknown project" for r in history.records)

    avail[0] = None
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 60,
        alert_command=str(sender),
        availability=lambda *_a: avail[0],
        trigger_runner=lambda _cmd, env, timeout_seconds=30.0: [{"id": "i1"}],
        start_decision=_allowed,
        localtime=_utc,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert not store.has_error_alerts(db)


def test_deleted_broken_job_and_fixed_agents_md_clear_error_alerts(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    bad = agents_dir / "jobs" / "broken"
    bad.mkdir()
    (bad / "job.toml").write_text("bad = [\n", encoding="utf-8")
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        start_decision=_allowed,
        localtime=_utc,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.has_error_alerts(db)

    for child in bad.iterdir():
        child.unlink()
    bad.rmdir()
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 60,
        start_decision=_allowed,
        localtime=_utc,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert not store.has_error_alerts(db)

    role = agents_dir / "jobs" / "AGENTS.md"
    role.unlink()
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 120,
        start_decision=_allowed,
        localtime=_utc,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.has_error_alerts(db)

    role.write_text("Follow job rules.\n", encoding="utf-8")
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 180,
        start_decision=_allowed,
        localtime=_utc,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert not store.has_error_alerts(db)


def test_scheduler_rollback_spawn_error_dedup_history_and_empty_jobs_legacy_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Empty jobs/ dir alongside legacy dispatch.sqlite3 does not create job_* tables.
    legacy_cfg, legacy_state, _legacy_agents, _ = _setup_fleet(tmp_path / "legacy", with_jobs=True)
    dispatch.record_request(
        legacy_state, dispatch.Request("widgets", "t1", "lead", "oak", "Work.\n"), now=BASE_NOW
    )
    _tick_jobs(
        legacy_cfg,
        legacy_state,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        start_decision=_allowed,
        localtime=_utc,
    )
    with dispatch.transaction(legacy_state, initialize=False, read_only=True) as db:
        assert not dispatch.table_exists(db, "job_runs")
        assert not dispatch.table_exists(db, "job_error_alerts")

    # Repeated availability and trigger errors do not duplicate history rows.
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path / "dedup", with_alerts=True)
    _write_job(agents_dir, "combo", cron="0 10 * * *", trigger_every=1)
    log_path = tmp_path / "dedup-alerts.jsonl"
    sender = _write_fake_sender(tmp_path / "dedup", log_path)

    class _FakeSink:
        def __init__(self) -> None:
            self.written: list[Mapping[str, object]] = []
            self.emitted: list[str] = []

        def write(self, event: Mapping[str, object]) -> None:
            self.written.append(event)

        def emit(self, line: str) -> None:
            self.emitted.append(line)

    sink = _FakeSink()

    def bad_trigger(
        _cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        raise triggers.TriggerError("trig fail")

    for offset in (0, 60):
        _tick_jobs(
            config_path,
            state_dir,
            env={},
            account_home=tmp_path,
            as_clock=False,
            apply=True,
            now=BASE_NOW + offset,
            alert_command=str(sender),
            sink=sink,  # type: ignore[arg-type]
            availability=lambda *_a: ("error", "bad project"),
            trigger_runner=bad_trigger,
            start_decision=_allowed,
            localtime=_utc,
        )
    assert sink.written == []
    assert len(sink.emitted) >= 4
    history = history_store.read(state_dir / history_store.NAME)
    assert (
        len([r for r in history.records if r.entry.body.get("event") == "job-trigger-error"]) == 1
    )
    assert len([r for r in history.records if r.entry.body.get("reason") == "bad project"]) == 1


def test_scheduler_rollback_spawn_error_prune_and_recover_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path / "rb", with_alerts=True)
    _write_job(agents_dir, "combo", cron="30 10 * * *", trigger_every=1)
    log_path = tmp_path / "rb-alerts.jsonl"
    sender = _write_fake_sender(tmp_path / "rb", log_path)

    def bad_trigger(
        _cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        raise triggers.TriggerError("trig fail")

    # Seed a trigger error alert so deleting jobs/ below verifies pruning.
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        alert_command=str(sender),
        availability=lambda *_a: None,
        trigger_runner=bad_trigger,
        start_decision=_allowed,
        localtime=_utc,
    )

    # _create_trigger_run unlinks input_path when DB write raises or active run races in.
    job_def = next(iter(definitions.load_jobs(agents_dir).jobs.values()))
    ctx = scheduler._TickContext(
        config_dir=config_path.parent,
        config_path=config_path,
        base_dir=state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        alert_command=str(sender),
        spawner=_noop_spawn,
        availability=lambda *_a: None,
        trigger_runner=bad_trigger,
        localtime=_utc,
        sink=None,
        proc_table=_fake_procs(),
        own_pid=_own_pid,
    )
    with store.job_transaction(state_dir, initialize=True) as db:
        active = store.create_run(
            db, job="combo", source="manual", limit_minutes=5, created_at=BASE_NOW
        )
    skipped = scheduler._create_trigger_run(ctx, job_def, [{"id": "race-1"}], BASE_NOW)
    assert skipped["status"] == "skipped"
    assert list((state_dir / "jobs").rglob("*.json")) == []

    def boom_create(*_a: object, **_k: object) -> store.JobRun:
        raise RuntimeError("db boom")

    with store.job_transaction(state_dir, initialize=False) as db:
        assert store.claim_watcher(db, active.run_id, 55, BASE_NOW)
        assert store.update_run_fenced(
            db,
            active.run_id,
            watcher_pid=55,
            watcher_started_at=BASE_NOW,
            fields={"state": "succeeded", "ended_at": BASE_NOW + 1},
        )
    monkeypatch.setattr(store, "create_run", boom_create)
    with pytest.raises(RuntimeError, match="db boom"):
        scheduler._create_trigger_run(ctx, job_def, [{"id": "err-1"}], BASE_NOW + 2)
    assert list((state_dir / "jobs").rglob("*.json")) == []
    monkeypatch.undo()

    # _spawn_new_run OSError fails run cleanly and alerts.
    with store.job_transaction(state_dir, initialize=False) as db:
        unspawned = store.create_run(
            db, job="combo", source="schedule", limit_minutes=5, created_at=BASE_NOW + 3
        )

    def fail_spawn(*_a: object, **_k: object) -> None:
        raise OSError("no python")

    err_ctx = scheduler._TickContext(
        config_dir=config_path.parent,
        config_path=config_path,
        base_dir=state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        alert_command=str(sender),
        spawner=fail_spawn,
        availability=lambda *_a: None,
        trigger_runner=bad_trigger,
        localtime=_utc,
        sink=None,
        proc_table=_fake_procs(),
        own_pid=_own_pid,
    )
    spawn_err = scheduler._spawn_new_run(err_ctx, unspawned, BASE_NOW + 3)
    assert spawn_err["status"] == "error"
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        failed_run = store.get_run(db, unspawned.run_id)
        assert failed_run is not None and failed_run.state == "failed"

    # recover_orphaned_watchers apply=False reports planned without spawning.
    with store.job_transaction(state_dir, initialize=False) as db:
        orphan = store.create_run(
            db, job="combo", source="manual", limit_minutes=5, created_at=BASE_NOW - 60
        )
    planned = _recover_watchers(
        state_dir,
        config_path,
        env={},
        as_clock=False,
        apply=False,
        now=BASE_NOW,
    )
    assert [e["run_id"] for e in planned] == [orphan.run_id]
    assert planned[0]["status"] == "planned"

    # Deleting entire jobs/ dir prunes leftover job_error_alerts.
    shutil.rmtree(agents_dir / "jobs")
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 120,
        start_decision=_allowed,
        localtime=_utc,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert not store.has_error_alerts(db)

    # Error containment in clock._recover_job_watchers.
    def recover_boom(*_a: object, **_k: object) -> list[dict[str, object]]:
        raise RuntimeError("recover exploded")

    monkeypatch.setattr(scheduler, "recover_orphaned_watchers", recover_boom)
    cmd_clock._recover_job_watchers(
        cmd_common.ClockPaths(tmp_path, tmp_path / "config", state_dir, {}, None),
        config_path,
        as_clock=False,
    )
    assert json.loads(capsys.readouterr().err)["event"] == "job-recover"


def test_trigger_budget_round_robin_fairness_and_cron_runs_first(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    for name in ("alpha", "beta", "gamma"):
        _write_job(agents_dir, name, trigger_every=5)
    _write_job(agents_dir, "zeta", cron="0 10 * * *")
    with store.job_transaction(state_dir, initialize=True) as db:
        for name, age in (("alpha", 400), ("beta", 600), ("gamma", 600)):
            store.save_trigger_state(db, store.TriggerState(name, BASE_NOW - age, None, None))

    dry_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=False,
        now=BASE_NOW,
        trigger_runner=lambda *_a, **_k: pytest.fail("dry-run should not run triggers"),
        start_decision=_allowed,
        localtime=_utc,
        trigger_budget_seconds=1.0,
    )
    assert [(e["job"], e["status"]) for e in dry_events if e.get("event") == "job-trigger"] == [
        ("beta", "due"),
        ("gamma", "due"),
        ("alpha", "due"),
    ]
    assert not any(e.get("status") == "deferred-budget" for e in dry_events)

    order: list[str] = []
    timeouts: list[float] = []
    mono = [0.0]

    def avail(
        _cfg_dir: Path,
        _state_dir: Path,
        job: definitions.JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account: Path | None,
    ) -> tuple[str, str] | None:
        order.append(f"cron:{job.name}")
        return ("deferred", "hold")

    def run_trig(
        cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        timeouts.append(timeout_seconds)
        order.append(f"trig:{cmd[1]}")
        mono[0] = 35.0 if len(timeouts) == 1 else 50.0
        return []

    class _Sink:
        def __init__(self) -> None:
            self.written: list[Mapping[str, object]] = []

        def write(self, event: Mapping[str, object]) -> None:
            self.written.append(event)

        def emit(self, _line: str) -> None:
            pass

    sink = _Sink()
    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        sink=sink,  # type: ignore[arg-type]
        availability=avail,
        trigger_runner=run_trig,
        start_decision=_allowed,
        localtime=_utc,
        trigger_budget_seconds=50.0,
        monotonic=lambda: mono[0],
    )
    assert order == ["cron:zeta", "trig:beta", "trig:gamma"]
    assert timeouts == [30.0, 15.0]
    assert [e["job"] for e in events if e.get("status") == "deferred-budget"] == ["alpha"]
    assert any(
        w.get("event") == "job-trigger"
        and w.get("job") == "alpha"
        and w.get("status") == "deferred-budget"
        for w in sink.written
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        checked = {
            name: (state.last_checked_at if (state := store.get_trigger_state(db, name)) else -1)
            for name in ("alpha", "beta", "gamma")
        }
    assert checked == {"alpha": BASE_NOW - 400, "beta": BASE_NOW, "gamma": BASE_NOW}

    mono[0] = 0.0
    timeouts.clear()
    second_tick = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 300,
        availability=lambda *_a: ("deferred", "hold"),
        trigger_runner=run_trig,
        start_decision=_allowed,
        localtime=_utc,
        trigger_budget_seconds=10.0,
        monotonic=lambda: mono[0],
    )
    assert timeouts == [10.0]
    assert [e["job"] for e in second_tick if e.get("status") == "deferred-budget"] == [
        "beta",
        "gamma",
    ]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        checked2 = {
            name: (state.last_checked_at if (state := store.get_trigger_state(db, name)) else -1)
            for name in ("alpha", "beta", "gamma")
        }
    assert checked2 == {"alpha": BASE_NOW + 300, "beta": BASE_NOW, "gamma": BASE_NOW}


def test_spawn_failure_gives_up_trigger_items_after_two_runs_and_alerts(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    _write_job(agents_dir, "watch", trigger_every=5)
    log_path = tmp_path / "spawn-alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)

    def fail_spawn(_argv: Sequence[str], _env: Mapping[str, str]) -> None:
        raise OSError("cannot exec")

    for offset in (0, 300):
        _tick_jobs(
            config_path,
            state_dir,
            env={},
            account_home=tmp_path,
            as_clock=False,
            apply=True,
            now=BASE_NOW + offset,
            alert_command=str(sender),
            spawner=fail_spawn,
            availability=lambda *_a: None,
            trigger_runner=lambda _cmd, env, timeout_seconds=30.0: [{"id": "bad-1"}],
            start_decision=_allowed,
            localtime=_utc,
        )
    sent = _read_sent(log_path)
    assert len(sent) == 2
    assert "gave up trigger items after 2 runs without a result: bad-1" in str(sent[1]["body"])
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "watch", ("bad-1",)) == {"bad-1"}
        latest = store.latest_run(db, "watch")
        assert latest is not None
        assert (
            latest.reason == "failed to spawn watcher: cannot exec; "
            "gave up trigger items after 2 runs without a result: bad-1"
        )


def test_trigger_budget_clipped_timeout_defers_without_error(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    _write_job(agents_dir, "alpha", trigger_every=5)
    _write_job(agents_dir, "beta", trigger_every=5)
    with store.job_transaction(state_dir, initialize=True) as db:
        store.save_trigger_state(db, store.TriggerState("alpha", BASE_NOW - 600, None, None))
        store.save_trigger_state(db, store.TriggerState("beta", BASE_NOW - 400, None, None))

    seen: list[tuple[str, float]] = []

    def timeout_runner(
        cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        seen.append((cmd[1], timeout_seconds))
        raise triggers.TriggerTimeoutError("trigger timeout")

    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        trigger_runner=timeout_runner,
        start_decision=_allowed,
        localtime=_utc,
        trigger_budget_seconds=10.0,
        monotonic=lambda: 0.0,
    )
    assert seen == [("alpha", 10.0)]
    assert events == [
        {"event": "job-trigger", "job": "alpha", "status": "deferred-budget", "at": BASE_NOW},
        {"event": "job-trigger", "job": "beta", "status": "deferred-budget", "at": BASE_NOW},
    ]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        alpha_state = store.get_trigger_state(db, "alpha")
        beta_state = store.get_trigger_state(db, "beta")
        assert alpha_state is not None and alpha_state.last_checked_at == BASE_NOW - 600
        assert beta_state is not None and beta_state.last_checked_at == BASE_NOW - 400
        assert not store.has_error_alerts(db)
    assert not (state_dir / history_store.NAME).exists()

    # A full 30s TriggerTimeoutError still records a trigger error and advances last_checked_at.
    err_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        trigger_runner=timeout_runner,
        start_decision=_allowed,
        localtime=_utc,
        trigger_budget_seconds=60.0,
        monotonic=lambda: 0.0,
    )
    assert [e["status"] for e in err_events] == ["error", "error"]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        alpha_after = store.get_trigger_state(db, "alpha")
        assert alpha_after is not None and alpha_after.last_checked_at == BASE_NOW
        assert store.has_error_alerts(db)


def test_default_trigger_budget_is_sixty_seconds(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    for name in ("alpha", "beta", "gamma"):
        _write_job(agents_dir, name, trigger_every=5)
    mono = [0.0]
    seen: list[tuple[str, float]] = []

    def run_trig(
        cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        seen.append((cmd[1], timeout_seconds))
        mono[0] += 35.0
        return []

    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        trigger_runner=run_trig,
        start_decision=_allowed,
        localtime=_utc,
        monotonic=lambda: mono[0],
    )
    assert seen == [("alpha", 30.0), ("beta", 25.0)]
    assert [e["job"] for e in events if e.get("status") == "deferred-budget"] == ["gamma"]


def test_live_prior_attempt_blocks_schedule_and_trigger_and_fails_closed(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "combo", cron="0 10 * * *", trigger_every=5)
    with store.job_transaction(state_dir, initialize=True) as db:
        db.execute(
            "CREATE TABLE attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        prior = store.create_run(
            db,
            job="combo",
            source="manual",
            limit_minutes=5,
            created_at=BASE_NOW - 100,
        )
        att = store.insert_job_attempt(
            db,
            run_id=prior.run_id,
            job="combo",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: dispatch.Choice("oak", "anthropic", "first"),
            now=BASE_NOW - 100,
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', end_kind='still_running', ended_at=? "
            "WHERE run_id=?",
            (BASE_NOW - 90, prior.run_id),
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            (att.attempt_id, "pi", 901, BASE_NOW - 100),
        )
    spawned: list[list[str]] = []
    trigger_calls = 0

    def fail_if_polled(
        _cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        nonlocal trigger_calls
        trigger_calls += 1
        return [{"id": "item-1"}]

    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        proc_table=_fake_procs({901: _proc(901, BASE_NOW - 100)}),
        availability=lambda *_a: pytest.fail("should not check availability when prior is live"),
        trigger_runner=fail_if_polled,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(events) == 1
    assert events[0]["status"] == "skipped"
    assert events[0]["source"] == "schedule"
    assert (
        events[0]["reason"]
        == f"previous run {prior.run_id} still has live processes (attempt {att.attempt_id}, pids 901)"
    )
    assert spawned == []
    assert trigger_calls == 0
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        sched = store.get_schedule_state(db, "combo")
        assert sched is not None and sched.pending_slot_minute is None
        assert store.get_trigger_state(db, "combo") is None

    # Unreadable process table also fails closed.
    def broken_procs() -> Mapping[int, Process]:
        raise OSError("ps failed")

    unverified = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 60,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        proc_table=broken_procs,
        availability=lambda *_a: pytest.fail("should not check availability when ps fails"),
        trigger_runner=fail_if_polled,
        start_decision=_allowed,
        localtime=_utc,
    )
    # 0 10 * * * does not match 10:01, so trigger stays silent with no skipped row.
    assert unverified == []
    assert spawned == []
    assert trigger_calls == 0
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert len([r for r in store.list_runs(db, job="combo") if r.state == "skipped"]) == 1

    # On a matching cron slot, unreadable proc_table records skipped with unverified reason.
    unverified_cron = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 24 * 3600,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        proc_table=broken_procs,
        availability=lambda *_a: pytest.fail("should not check availability when ps fails"),
        trigger_runner=fail_if_polled,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(unverified_cron) == 1
    assert unverified_cron[0]["status"] == "skipped"
    assert unverified_cron[0]["reason"] == store.UNVERIFIED_PRIOR_REASON
    assert spawned == []
    assert trigger_calls == 0


def test_per_job_exception_isolation_reports_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path, with_alerts=True)
    log_path = tmp_path / "iso-alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    _write_job(agents_dir, "bad-sched", cron="0 10 * * *")
    _write_job(agents_dir, "good-sched", cron="0 10 * * *")
    _write_job(agents_dir, "bad-trig", trigger_every=5)
    _write_job(agents_dir, "good-trig", trigger_every=5)

    def avail(
        _cfg_dir: Path,
        _state_dir: Path,
        job: definitions.JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account: Path | None,
    ) -> tuple[str, str] | None:
        if job.name == "bad-sched":
            raise RuntimeError("sched boom")
        return None

    def trig(
        cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        if cmd[1] == "bad-trig":
            raise ValueError("trig boom")
        return [{"id": "ok-1"}]

    spawned: list[str] = []
    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(argv[6]),
        availability=avail,
        trigger_runner=trig,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert sorted(spawned) == ["good-sched", "good-trig"]
    errors = [e for e in events if e.get("status") == "error"]
    assert {e["job"] for e in errors} == {"bad-sched", "bad-trig"}
    assert len(_read_sent(log_path)) == 2
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        alerts_rows = store.recent_error_alerts(db, BASE_NOW - 1)
        assert {a.job for a in alerts_rows} == {"bad-sched", "bad-trig"}
        assert all(a.emitted for a in alerts_rows)
        assert store.pending_error_alerts(db) == []

    # Complete good-trig's first run and claim good-sched's active run with a live fake watcher.
    with store.job_transaction(state_dir, initialize=False) as db:
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=? WHERE job='good-trig'",
            (BASE_NOW + 10,),
        )
        sched_run = store.active_run(db, "good-sched", include_result_text=False)
        assert sched_run is not None
        assert store.claim_watcher(db, sched_run.run_id, 333, BASE_NOW)

    # Reporting failure itself falls back to stderr JSON and still runs good jobs.
    def boom_record(*_a: object, **_k: object) -> bool:
        raise sqlite3.OperationalError("db locked")

    monkeypatch.setattr(store, "record_error_alert", boom_record)
    spawned.clear()
    events2 = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 600,
        alert_command=str(sender),
        spawner=lambda argv, _env: spawned.append(argv[6]),
        proc_table=_fake_procs({333: _proc(333, BASE_NOW)}),
        availability=avail,
        trigger_runner=trig,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert spawned == ["good-trig"]
    err_lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert any(
        line.get("job") == "bad-trig" and line.get("report_error") == "db locked"
        for line in err_lines
    )
    assert any(e.get("job") == "bad-trig" and e.get("report_error") == "db locked" for e in events2)


def test_incomplete_proc_table_fails_closed_and_proc_table_cached_per_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "cron-job", cron="0 10 * * *")
    for name in ("trig-a", "trig-b"):
        _write_job(agents_dir, name, trigger_every=5)
    with store.job_transaction(state_dir, initialize=True) as db:
        db.execute(
            "CREATE TABLE attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        for job_name, pid in (("cron-job", 901), ("trig-a", 902), ("trig-b", 903)):
            prior = store.create_run(
                db,
                job=job_name,
                source="manual",
                limit_minutes=5,
                created_at=BASE_NOW - 100,
            )
            att = store.insert_job_attempt(
                db,
                run_id=prior.run_id,
                job=job_name,
                project="widgets",
                level="mid",
                priority="normal",
                brief="Work.\n",
                try_number=1,
                choose=lambda _prev: dispatch.Choice("oak", "anthropic", "first"),
                now=BASE_NOW - 100,
            )
            db.execute(
                "UPDATE job_runs SET state='succeeded', end_kind='still_running', ended_at=? "
                "WHERE run_id=?",
                (BASE_NOW - 90, prior.run_id),
            )
            db.execute(
                "INSERT INTO attempt_roots VALUES (?,?,?,?)",
                (att.attempt_id, "pi", pid, BASE_NOW - 100),
            )

    # Empty snapshot missing own_pid fails closed in both recover_orphaned_watchers and tick_jobs.
    with store.job_transaction(state_dir, initialize=False) as db:
        orphan = store.create_run(
            db, job="orphan", source="manual", limit_minutes=5, created_at=BASE_NOW - 60
        )
    recover_empty = _recover_watchers(
        state_dir, config_path, env={}, as_clock=False, apply=True, proc_table=dict, now=BASE_NOW
    )
    assert recover_empty[0]["status"] == "unavailable"
    with store.job_transaction(state_dir, initialize=False) as db:
        db.execute("DELETE FROM job_runs WHERE run_id = ?", (orphan.run_id,))

    spawned: list[list[str]] = []
    empty_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        proc_table=dict,
        availability=lambda *_a: pytest.fail("must not check availability on incomplete snapshot"),
        trigger_runner=lambda *_a, **_k: pytest.fail(
            "must not poll triggers on incomplete snapshot"
        ),
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(empty_events) == 1
    assert empty_events[0]["status"] == "skipped"
    assert empty_events[0]["reason"] == store.UNVERIFIED_PRIOR_REASON
    assert spawned == []

    # Valid proc_table is captured at most once per tick across cron + multiple busy triggers.
    calls = [0]

    def counted_procs() -> Mapping[int, Process]:
        calls[0] += 1
        return {
            OWN_PID: _proc(OWN_PID, BASE_NOW - 10),
            901: _proc(901, BASE_NOW - 100),
            902: _proc(902, BASE_NOW - 100),
            903: _proc(903, BASE_NOW - 100),
        }

    cached_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 24 * 3600,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        proc_table=counted_procs,
        availability=lambda *_a: None,
        trigger_runner=lambda *_a, **_k: pytest.fail("must not poll triggers when prior is live"),
        start_decision=_allowed,
        localtime=_utc,
    )
    assert calls[0] == 1
    assert len(cached_events) == 1
    assert cached_events[0]["status"] == "skipped"

    # Non-due trigger skips without calling proc_table.
    calls[0] = 0
    with store.job_transaction(state_dir, initialize=False) as db:
        store.save_trigger_state(db, store.TriggerState("trig-a", BASE_NOW + 24 * 3600, None, None))
    ctx = scheduler._TickContext(
        config_dir=config_path.parent,
        config_path=config_path,
        base_dir=state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        alert_command=None,
        spawner=_noop_spawn,
        availability=lambda *_a: None,
        trigger_runner=lambda *_a, **_k: [],
        localtime=_utc,
        sink=None,
        proc_table=counted_procs,
        own_pid=_own_pid,
    )
    trig_a = definitions.load_jobs(agents_dir).jobs["trig-a"]
    assert trig_a.trigger is not None
    assert (
        scheduler._advance_trigger(ctx, trig_a, trig_a.trigger, BASE_NOW + 24 * 3600 + 30, None)
        == []
    )
    assert calls[0] == 0


def test_isolation_catches_subprocess_lookup_read_checked_and_clears_schedule_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "sched-sub", cron="0 10 * * *")
    _write_job(agents_dir, "trig-key", trigger_every=5)
    _write_job(agents_dir, "good-trig", trigger_every=5)

    def avail(
        _cfg_dir: Path,
        _state_dir: Path,
        job: definitions.JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account: Path | None,
    ) -> tuple[str, str] | None:
        if job.name == "sched-sub":
            raise subprocess.TimeoutExpired(["probe"], 5)
        return None

    def trig(
        cmd: Sequence[str], env: Mapping[str, str], timeout_seconds: float = 30.0
    ) -> list[dict[str, object]]:
        if cmd[1] == "trig-key":
            raise KeyError("missing key")
        return [{"id": "ok-1"}]

    spawned: list[str] = []
    events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        spawner=lambda argv, _env: spawned.append(argv[6]),
        availability=avail,
        trigger_runner=trig,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert spawned == ["good-trig"]
    assert {(e["job"], e["status"]) for e in events if e.get("status") == "error"} == {
        ("sched-sub", "error"),
        ("trig-key", "error"),
    }
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        sched_alerts = [a for a in store.pending_error_alerts(db) if a.job == "sched-sub"]
        assert len(sched_alerts) == 1
        assert sched_alerts[0].key.startswith("slimemold-job-sched-")
        assert "schedule error: schedule failed:" in sched_alerts[0].text

    # Next non-due schedule tick still clears the schedule error alert.
    _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 60,
        spawner=lambda argv, _env: spawned.append(argv[6]),
        availability=lambda *_a: None,
        trigger_runner=lambda *_a, **_k: [],
        start_decision=_allowed,
        localtime=_utc,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert [a for a in store.pending_error_alerts(db) if a.job == "sched-sub"] == []

    # Failure in _read_trigger_last_checked is guarded and does not abort the tick.
    monkeypatch.setattr(
        scheduler,
        "_read_trigger_last_checked",
        lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError("read failed")),
    )
    guarded_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=False,
        now=BASE_NOW + 600,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert {e["job"] for e in guarded_events if e.get("event") == "job-trigger-error"} == {
        "trig-key",
        "good-trig",
    }


def _write_after_job(  # noqa: PLR0913
    agents_dir: Path,
    name: str,
    *,
    after_job: str,
    every: int = 5,
    min_items: int | None = None,
    max_wait_minutes: int | None = None,
    max_items: int | None = None,
    limit: int = 30,
) -> Path:
    folder = agents_dir / "jobs" / name
    folder.mkdir(parents=True, exist_ok=True)
    lines = [
        'level = "mid"',
        'project = "widgets"',
        f"limit = {limit}",
        "",
        "[trigger]",
        f'after_job = "{after_job}"',
        f"every = {every}",
    ]
    if min_items is not None:
        lines.append(f"min_items = {min_items}")
    if max_wait_minutes is not None:
        lines.append(f"max_wait_minutes = {max_wait_minutes}")
    if max_items is not None:
        lines.append(f"max_items = {max_items}")
    (folder / "job.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "brief.md").write_text("Review settled upstream runs.\n", encoding="utf-8")
    return folder


def _seed_settled_upstream(  # noqa: PLR0913
    state_dir: Path,
    *,
    upstream: str,
    item_id: str,
    ended_at: int,
    state: str = "succeeded",
    result_path: str | None = None,
    project: str | None = "widgets",
) -> str:
    with store.job_transaction(state_dir, initialize=True) as db:
        run = store.create_run(
            db,
            job=upstream,
            source="trigger",
            limit_minutes=10,
            created_at=ended_at - 10,
            input_ids=[item_id],
            item_key=item_id,
            project=project,
        )
        db.execute(
            "UPDATE job_runs SET state=?, ended_at=?, result_path=? WHERE run_id=?",
            (state, ended_at, result_path, run.run_id),
        )
        store.record_handed_over_items(db, upstream, run.run_id, [item_id], ended_at)
        return run.run_id


def test_after_job_batches_by_min_items_max_items_and_active_overlap(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "queue", trigger_every=60)
    _write_after_job(
        agents_dir,
        "review",
        after_job="queue",
        every=5,
        min_items=2,
        max_wait_minutes=30,
        max_items=2,
    )
    with store.job_transaction(state_dir, initialize=True) as db:
        store.save_trigger_state(db, store.TriggerState("queue", BASE_NOW + 10_000, None, None))

    r1_path = str(tmp_path / "r1.md")
    r1 = _seed_settled_upstream(
        state_dir,
        upstream="queue",
        item_id="task-1",
        ended_at=BASE_NOW - 60,
        result_path=r1_path,
        project="alpha",
    )

    def forbid_runner(*_a: object, **_k: object) -> list[dict[str, object]]:
        raise AssertionError("after_job must not invoke trigger_runner")

    spawned: list[list[str]] = []
    # Only 1 settled run and age is 1m (< max_wait_minutes=30) -> nothing starts.
    assert (
        _tick_jobs(
            config_path,
            state_dir,
            env={},
            account_home=tmp_path,
            as_clock=False,
            apply=True,
            now=BASE_NOW,
            spawner=lambda argv, _env: spawned.append(list(argv)),
            availability=lambda *_a: None,
            trigger_runner=forbid_runner,
            start_decision=_allowed,
            localtime=_utc,
        )
        == []
    )
    assert spawned == []

    # Add two more settled runs -> 3 unread, min_items=2 met, max_items=2 caps oldest-first.
    r2 = _seed_settled_upstream(
        state_dir,
        upstream="queue",
        item_id="task-2",
        ended_at=BASE_NOW + 10,
        state="failed",
        result_path=None,
        project="beta",
    )
    r3 = _seed_settled_upstream(
        state_dir,
        upstream="queue",
        item_id="task-3",
        ended_at=BASE_NOW + 20,
        result_path=str(tmp_path / "r3.md"),
        project="gamma",
    )

    events2 = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 300,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=forbid_runner,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(events2) == 1
    assert events2[0]["job"] == "review"
    assert events2[0]["status"] == "started"
    batch1_run_id = str(events2[0]["run_id"])
    with store.job_transaction(state_dir, initialize=False) as db:
        run1 = store.get_run(db, batch1_run_id)
        assert run1 is not None
        assert run1.input_ids == (r1, r2)
        assert run1.input_path is not None
        payload = json.loads(Path(run1.input_path).read_text(encoding="utf-8"))
        assert payload == [
            {"id": r1, "item": "task-1", "project": "alpha", "result": r1_path},
            {"id": r2, "item": "task-2", "project": "beta", "result": None},
        ]
        assert store.claim_watcher(db, batch1_run_id, 333, BASE_NOW + 300)

    # A 4th upstream run settles while review is active; it waits until review finishes.
    r4 = _seed_settled_upstream(
        state_dir,
        upstream="queue",
        item_id="task-4",
        ended_at=BASE_NOW + 350,
        result_path=str(tmp_path / "r4.md"),
        project="delta",
    )
    spawned.clear()
    active_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 600,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        proc_table=_fake_procs({333: _proc(333, BASE_NOW + 300)}),
        availability=lambda *_a: None,
        trigger_runner=forbid_runner,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert active_events == []
    assert spawned == []

    # Finish batch 1 and hand over r1, r2; next tick picks up r3 and r4.
    with store.job_transaction(state_dir, initialize=False) as db:
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=? WHERE run_id=?",
            (BASE_NOW + 610, batch1_run_id),
        )
        store.record_handed_over_items(db, "review", batch1_run_id, [r1, r2], BASE_NOW + 610)

    events3 = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 620,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        availability=lambda *_a: None,
        trigger_runner=forbid_runner,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(events3) == 1
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        run2 = store.get_run(db, str(events3[0]["run_id"]))
        assert run2 is not None
        assert run2.input_ids == (r3, r4)


def test_after_job_starts_partial_batch_on_max_wait_minutes(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "queue", trigger_every=60)
    _write_after_job(
        agents_dir,
        "review",
        after_job="queue",
        every=5,
        min_items=3,
        max_wait_minutes=30,
    )
    with store.job_transaction(state_dir, initialize=True) as db:
        store.save_trigger_state(db, store.TriggerState("queue", BASE_NOW + 10_000, None, None))
    r1 = _seed_settled_upstream(
        state_dir,
        upstream="queue",
        item_id="task-1",
        ended_at=BASE_NOW,
        result_path=str(tmp_path / "r1.md"),
        project="epsilon",
    )

    def forbid_runner(*_a: object, **_k: object) -> list[dict[str, object]]:
        raise AssertionError("after_job must not invoke trigger_runner")

    assert (
        _tick_jobs(
            config_path,
            state_dir,
            env={},
            account_home=tmp_path,
            as_clock=False,
            apply=True,
            now=BASE_NOW + 29 * 60,
            spawner=_noop_spawn,
            availability=lambda *_a: None,
            trigger_runner=forbid_runner,
            start_decision=_allowed,
            localtime=_utc,
        )
        == []
    )
    wait_events = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 34 * 60,
        spawner=_noop_spawn,
        availability=lambda *_a: None,
        trigger_runner=forbid_runner,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(wait_events) == 1
    assert wait_events[0]["status"] == "started"
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        run = store.get_run(db, str(wait_events[0]["run_id"]))
        assert run is not None
        assert run.input_ids == (r1,)


def test_after_job_retries_downstream_failure_and_settles_after_second(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "queue", trigger_every=60)
    _write_after_job(agents_dir, "review", after_job="queue", every=5, min_items=1)
    with store.job_transaction(state_dir, initialize=True) as db:
        store.save_trigger_state(db, store.TriggerState("queue", BASE_NOW + 10_000, None, None))
    r1 = _seed_settled_upstream(
        state_dir,
        upstream="queue",
        item_id="task-1",
        ended_at=BASE_NOW - 10,
        result_path=str(tmp_path / "r1.md"),
    )

    def forbid_runner(*_a: object, **_k: object) -> list[dict[str, object]]:
        raise AssertionError("after_job must not invoke trigger_runner")

    # 1st downstream run starts and fails without filing a result.
    first = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW,
        spawner=_noop_spawn,
        availability=lambda *_a: None,
        trigger_runner=forbid_runner,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(first) == 1
    run1_id = str(first[0]["run_id"])
    with store.job_transaction(state_dir, initialize=False) as db:
        failed1 = store.fail_unspawned_run(
            db, run1_id, ended_at=BASE_NOW + 5, reason="boom 1", expected_watcher=(None, None)
        )
        assert failed1 is not None
        assert store.handed_over_items(db, "review", [r1]) == set()

    # 2nd downstream run retries r1 and fails again without a result -> settles r1.
    second = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 300,
        spawner=_noop_spawn,
        availability=lambda *_a: None,
        trigger_runner=forbid_runner,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert len(second) == 1
    run2_id = str(second[0]["run_id"])
    with store.job_transaction(state_dir, initialize=False) as db:
        run2 = store.get_run(db, run2_id)
        assert run2 is not None
        assert run2.input_ids == (r1,)
        failed2 = store.fail_unspawned_run(
            db, run2_id, ended_at=BASE_NOW + 305, reason="boom 2", expected_watcher=(None, None)
        )
        assert failed2 is not None
        assert store.handed_over_items(db, "review", [r1]) == {r1}

    # 3rd tick sees r1 already settled -> nothing starts.
    third = _tick_jobs(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        as_clock=False,
        apply=True,
        now=BASE_NOW + 600,
        spawner=_noop_spawn,
        availability=lambda *_a: None,
        trigger_runner=forbid_runner,
        start_decision=_allowed,
        localtime=_utc,
    )
    assert third == []


def test_recover_orphaned_watchers_records_reason_and_fails_after_two_restarts(
    tmp_path: Path,
) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    with store.job_transaction(state_dir, initialize=True) as db:
        hours_old = store.create_run(
            db, job="hours-old", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )
        noted = store.create_run(
            db,
            job="noted",
            source="schedule",
            limit_minutes=5,
            created_at=BASE_NOW - 20,
            reason="could not read the process list: timed out after 3 seconds",
        )
        with_attempt = store.create_run(
            db,
            job="with-attempt",
            source="schedule",
            limit_minutes=5,
            created_at=BASE_NOW - 7200,
        )
        store.insert_job_attempt(
            db,
            run_id=with_attempt.run_id,
            job="with-attempt",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=BASE_NOW - 7200,
        )

    spawned: list[list[str]] = []

    def tick_recover(now: int) -> dict[str, dict[str, object]]:
        return {
            str(event["run_id"]): event
            for event in _recover_watchers(
                state_dir,
                config_path,
                env={},
                as_clock=False,
                apply=True,
                spawner=lambda argv, _env: spawned.append(list(argv)),
                alert_command=str(sender),
                now=now,
            )
        }

    first = tick_recover(BASE_NOW)
    assert first[hours_old.run_id]["status"] == "restarted"
    assert first[hours_old.run_id]["reason"] == "watcher did not register within 15s"
    assert first[noted.run_id]["reason"] == (
        "could not read the process list: timed out after 3 seconds"
    )
    assert first[with_attempt.run_id]["status"] == "restarted"
    assert len(spawned) == 3
    assert not log_path.exists()

    with store.job_transaction(state_dir, initialize=False) as db:
        assert not store.note_unclaimed_watcher_reason(
            db, noted.run_id, "watcher did not register within 15s", only_if_empty=True
        )
        kept = store.get_run(db, noted.run_id)
    assert kept is not None
    assert kept.reason == "could not read the process list: timed out after 3 seconds"

    second = tick_recover(BASE_NOW + 60)
    assert all(event["status"] == "restarted" for event in second.values())
    assert len(spawned) == 6
    assert not log_path.exists()

    assert tick_recover(BASE_NOW + 65) == {}
    assert len(spawned) == 6
    assert not log_path.exists()

    third = tick_recover(BASE_NOW + 60 + scheduler.UNCLAIMED_GRACE_SECONDS)
    assert third[hours_old.run_id]["status"] == "error"
    assert third[hours_old.run_id]["reason"] == "watcher did not register after 3 starts"
    assert "after 3 starts: could not read the process list: timed out after 3 seconds" in str(
        third[noted.run_id]["reason"]
    )
    assert third[with_attempt.run_id]["status"] == "restarted"
    assert len(spawned) == 7

    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        stored_old = store.get_run(db, hours_old.run_id)
        stored_noted = store.get_run(db, noted.run_id)
    assert stored_old is not None and stored_old.state == "failed"
    assert stored_noted is not None and stored_noted.state == "failed"

    sent = _read_sent(log_path)
    keys = {
        entry["argv"][entry["argv"].index("--key") + 1]
        for entry in sent
        if isinstance(entry["argv"], list)
    }
    assert keys == {
        f"slimemold-job-{hours_old.run_id}",
        f"slimemold-job-{noted.run_id}",
    }

    assert set(tick_recover(BASE_NOW + 180)) == {with_attempt.run_id}
    assert len([line for line in log_path.read_text(encoding="utf-8").splitlines() if line]) == 2


def test_recover_orphaned_watchers_concurrent_claim_beats_final_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    with store.job_transaction(state_dir, initialize=True) as db:
        raced = store.create_run(
            db, job="raced", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )
        raced_open = store.create_run(
            db, job="raced-open", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )

    spawned: list[list[str]] = []
    for offset in (0, 60):
        events = _recover_watchers(
            state_dir,
            config_path,
            env={},
            as_clock=False,
            apply=True,
            spawner=lambda argv, _env: spawned.append(list(argv)),
            alert_command=str(sender),
            now=BASE_NOW + offset,
        )
        assert [event["status"] for event in events] == ["restarted", "restarted"]

    orig_fail = store.fail_unspawned_run
    orig_get_run = store.get_run

    def claim_before_fail(
        db: sqlite3.Connection,
        run_id: str,
        **kwargs: object,
    ) -> store.JobRun | None:
        if run_id == raced.run_id:
            assert store.claim_watcher(db, raced.run_id, 555, BASE_NOW + 120)
        return orig_fail(db, run_id, **kwargs)  # type: ignore[arg-type]

    inserted_open = [False]

    def open_row_before_recheck(
        db: sqlite3.Connection,
        run_id: str,
    ) -> store.JobRun | None:
        if run_id == raced_open.run_id and not inserted_open[0]:
            inserted_open[0] = True
            assert (
                store.begin_watcher_restart(
                    db,
                    raced_open.run_id,
                    requested_at=BASE_NOW + 120,
                    expected_watcher=(None, None),
                )
                is not None
            )
        return orig_get_run(db, run_id)

    monkeypatch.setattr(store, "fail_unspawned_run", claim_before_fail)
    monkeypatch.setattr(store, "get_run", open_row_before_recheck)
    third = _recover_watchers(
        state_dir,
        config_path,
        env={},
        as_clock=False,
        apply=True,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        alert_command=str(sender),
        now=BASE_NOW + 120,
    )
    assert third == []
    assert inserted_open[0] is True
    assert len(spawned) == 4
    assert not log_path.exists()
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        stored = store.get_run(db, raced.run_id)
        stored_open = store.get_run(db, raced_open.run_id)
    assert stored is not None and stored.state == "starting" and stored.watcher_pid == 555
    assert stored_open is not None and stored_open.state == "starting"


def test_recover_orphaned_watchers_measures_grace_from_spawn_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    with store.job_transaction(state_dir, initialize=True) as db:
        run = store.create_run(
            db, job="slow-spawn", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )

    clock_now = [float(BASE_NOW)]
    monkeypatch.setattr(time, "time", lambda: clock_now[0])

    def slow_second_spawn(_argv: Sequence[str], _env: Mapping[str, str]) -> None:
        if clock_now[0] == float(BASE_NOW + 60):
            clock_now[0] = BASE_NOW + 74.95

    def tick(*, apply: bool = True) -> list[dict[str, object]]:
        return _recover_watchers(
            state_dir,
            config_path,
            env={},
            as_clock=False,
            apply=apply,
            spawner=slow_second_spawn,
            alert_command=str(sender),
        )

    assert [event["status"] for event in tick()] == ["restarted"]
    clock_now[0] = float(BASE_NOW + 60)
    assert [event["status"] for event in tick()] == ["restarted"]
    assert clock_now[0] == BASE_NOW + 74.95

    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        rows = store.watcher_restarts_for_run(db, run.run_id)
    assert [(r.requested_at, r.spawned_at) for r in rows] == [
        (BASE_NOW, BASE_NOW),
        (BASE_NOW + 60, BASE_NOW + 75),
    ]

    clock_now[0] = float(BASE_NOW + 89)
    assert tick(apply=False) == []
    assert tick(apply=True) == []
    assert not log_path.exists()

    clock_now[0] = float(BASE_NOW + 90)
    preview = tick(apply=False)
    assert [(event["status"], event["action"]) for event in preview] == [("planned", "end")]
    ended = tick(apply=True)
    assert [event["status"] for event in ended] == ["error"]
    assert ended[0]["reason"] == "watcher did not register after 3 starts"
    assert len(_read_sent(log_path)) == 1


def test_recover_orphaned_watchers_ignores_locked_and_corrupt_history(
    tmp_path: Path,
) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False, with_alerts=True)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    with store.job_transaction(state_dir, initialize=True) as db:
        run = store.create_run(
            db, job="locked-hist", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )

    history_path = state_dir / history_store.NAME
    alerts.record_history_event(state_dir, "seed", {"ok": True}, at=BASE_NOW - 10)
    locker = sqlite3.connect(str(history_path), isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        for offset in (0, 60):
            events = _recover_watchers(
                state_dir,
                config_path,
                env={},
                as_clock=False,
                apply=True,
                alert_command=str(sender),
                now=BASE_NOW + offset,
            )
            assert [event["status"] for event in events] == ["restarted"]
        assert (
            _recover_watchers(
                state_dir,
                config_path,
                env={},
                as_clock=False,
                apply=True,
                alert_command=str(sender),
                now=BASE_NOW + 65,
            )
            == []
        )
        ended = _recover_watchers(
            state_dir,
            config_path,
            env={},
            as_clock=False,
            apply=True,
            alert_command=str(sender),
            now=BASE_NOW + 60 + scheduler.UNCLAIMED_GRACE_SECONDS,
        )
        assert [event["status"] for event in ended] == ["error"]
    finally:
        locker.execute("ROLLBACK")
        locker.close()
    assert len(_read_sent(log_path)) == 1
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        stored = store.get_run(db, run.run_id)
    assert stored is not None and stored.state == "failed"

    corrupt_state = tmp_path / "corrupt"
    corrupt_cfg, corrupt_dir, _, _ = _setup_fleet(corrupt_state, with_jobs=False)
    with store.job_transaction(corrupt_dir, initialize=True) as db:
        corrupt_run = store.create_run(
            db, job="corrupt-hist", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )
    (corrupt_dir / history_store.NAME).write_bytes(b"not a sqlite database")
    assert [
        e["status"]
        for e in _recover_watchers(
            corrupt_dir, corrupt_cfg, env={}, as_clock=False, apply=True, now=BASE_NOW
        )
    ] == ["restarted"]
    assert [
        e["status"]
        for e in _recover_watchers(
            corrupt_dir, corrupt_cfg, env={}, as_clock=False, apply=True, now=BASE_NOW + 60
        )
    ] == ["restarted"]
    assert [
        e["status"]
        for e in _recover_watchers(
            corrupt_dir,
            corrupt_cfg,
            env={},
            as_clock=False,
            apply=True,
            now=BASE_NOW + 60 + scheduler.UNCLAIMED_GRACE_SECONDS,
        )
    ] == ["error"]
    with store.job_transaction(corrupt_dir, initialize=False, read_only=True) as db:
        stored_corrupt = store.get_run(db, corrupt_run.run_id)
    assert stored_corrupt is not None and stored_corrupt.state == "failed"


def test_recover_orphaned_watchers_open_row_and_begin_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False)
    with store.job_transaction(state_dir, initialize=True) as db:
        single_open = store.create_run(
            db, job="single-open", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )
        assert (
            store.begin_watcher_restart(
                db, single_open.run_id, requested_at=BASE_NOW, expected_watcher=(None, None)
            )
            is not None
        )
        after_two = store.create_run(
            db, job="after-two", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )
        for ts in (BASE_NOW - 120, BASE_NOW - 60):
            rid = store.begin_watcher_restart(
                db, after_two.run_id, requested_at=ts, expected_watcher=(None, None)
            )
            assert rid is not None and store.complete_watcher_restart(db, rid, spawned_at=ts)
        assert (
            store.begin_watcher_restart(
                db, after_two.run_id, requested_at=BASE_NOW, expected_watcher=(None, None)
            )
            is not None
        )

    assert (
        _recover_watchers(
            state_dir, config_path, env={}, as_clock=False, apply=False, now=BASE_NOW + 6
        )
        == []
    )
    assert (
        _recover_watchers(
            state_dir, config_path, env={}, as_clock=False, apply=True, now=BASE_NOW + 6
        )
        == []
    )

    preview = _recover_watchers(
        state_dir, config_path, env={}, as_clock=False, apply=False, now=BASE_NOW + 15
    )
    assert {(e["run_id"], e["status"], e["action"]) for e in preview} == {
        (single_open.run_id, "planned", "restart"),
        (after_two.run_id, "planned", "restart"),
    }
    applied = _recover_watchers(
        state_dir, config_path, env={}, as_clock=False, apply=True, now=BASE_NOW + 15
    )
    assert {(e["run_id"], e["status"]) for e in applied} == {
        (single_open.run_id, "restarted"),
        (after_two.run_id, "restarted"),
    }

    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.get_run(db, after_two.run_id) is not None
        stored_after_two = store.get_run(db, after_two.run_id)
        assert stored_after_two is not None and stored_after_two.state == "starting"

    def fail_begin(*_a: object, **_k: object) -> int | None:
        raise sqlite3.OperationalError("database is locked")

    spawned: list[list[str]] = []
    monkeypatch.setattr(store, "begin_watcher_restart", fail_begin)
    blocked = {
        str(e["run_id"]): e
        for e in _recover_watchers(
            state_dir,
            config_path,
            env={},
            as_clock=False,
            apply=True,
            spawner=lambda argv, _env: spawned.append(list(argv)),
            now=BASE_NOW + 60,
        )
    }
    assert spawned == []
    assert blocked[single_open.run_id]["status"] == "error"
    assert "could not record watcher restart" in str(blocked[single_open.run_id]["reason"])
    assert blocked[after_two.run_id]["status"] == "error"
    assert blocked[after_two.run_id]["reason"] == "watcher did not register after 3 starts"


def test_recover_orphaned_watchers_preview_matches_apply_for_all_decisions(
    tmp_path: Path,
) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False)
    with store.job_transaction(state_dir, initialize=True) as db:
        waiting = store.create_run(
            db, job="wait-job", source="schedule", limit_minutes=5, created_at=BASE_NOW - 5
        )
        restarting = store.create_run(
            db, job="restart-job", source="schedule", limit_minutes=5, created_at=BASE_NOW - 60
        )
        ending = store.create_run(
            db, job="end-job", source="schedule", limit_minutes=5, created_at=BASE_NOW - 7200
        )
        for ts in (BASE_NOW - 120, BASE_NOW - 60):
            rid = store.begin_watcher_restart(
                db, ending.run_id, requested_at=ts, expected_watcher=(None, None)
            )
            assert rid is not None and store.complete_watcher_restart(db, rid, spawned_at=ts)

    preview = {
        str(e["run_id"]): e
        for e in _recover_watchers(
            state_dir, config_path, env={}, as_clock=False, apply=False, now=BASE_NOW
        )
    }
    assert waiting.run_id not in preview
    assert preview[restarting.run_id]["status"] == "planned"
    assert preview[restarting.run_id]["action"] == "restart"
    assert preview[ending.run_id]["status"] == "planned"
    assert preview[ending.run_id]["action"] == "end"

    applied = {
        str(e["run_id"]): e
        for e in _recover_watchers(
            state_dir, config_path, env={}, as_clock=False, apply=True, now=BASE_NOW
        )
    }
    assert waiting.run_id not in applied
    assert applied[restarting.run_id]["status"] == "restarted"
    assert applied[ending.run_id]["status"] == "error"
    assert applied[ending.run_id]["reason"] == preview[ending.run_id]["reason"]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert (ended := store.get_run(db, ending.run_id)) is not None and ended.state == "failed"
        assert (
            restarted := store.get_run(db, restarting.run_id)
        ) is not None and restarted.state == "starting"


def test_recover_orphaned_watchers_retries_ps_and_reports_incomplete_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, _, _ = _setup_fleet(tmp_path, with_jobs=False)
    with store.job_transaction(state_dir, initialize=True) as db:
        store.create_run(
            db, job="orphan", source="schedule", limit_minutes=5, created_at=BASE_NOW - 20
        )

    ps_calls = [0]
    always_fail = [False]
    stdout = (
        "1 0 Thu Jan 01 00:00:00 1970 /sbin/launchd\n"
        f"{OWN_PID} 1 Thu Jan 01 00:00:00 1970 /usr/bin/python3\n"
    )

    class FakePs:
        def __init__(self, args: Sequence[str], **_kw: object) -> None:
            self.args = list(args)
            self.returncode = 0
            self.stdout = None
            self.stderr = None

        def communicate(self, *, timeout: float) -> tuple[str, str]:
            ps_calls[0] += 1
            if always_fail[0] or ps_calls[0] == 1:
                raise subprocess.TimeoutExpired(self.args, timeout)
            return stdout, ""

        def kill(self) -> None:
            pass

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "Popen", FakePs)
    table = scheduler._checked_proc_table(startup_process_table, lambda: OWN_PID)
    assert OWN_PID in table and ps_calls[0] == 2

    always_fail[0] = True
    unavailable = scheduler.recover_orphaned_watchers(
        state_dir,
        config_path,
        env={},
        as_clock=False,
        apply=True,
        own_pid=lambda: OWN_PID,
        now=BASE_NOW,
    )
    assert unavailable[0]["status"] == "unavailable"
    assert unavailable[0]["reason"] == "could not read the process list: timed out after 3 seconds"

    always_fail[0] = False
    stdout = "1 0 Thu Jan 01 00:00:00 1970 /sbin/launchd\n"
    incomplete = scheduler.recover_orphaned_watchers(
        state_dir,
        config_path,
        env={},
        as_clock=False,
        apply=True,
        own_pid=lambda: OWN_PID,
        now=BASE_NOW,
    )
    assert incomplete[0]["status"] == "unavailable"
    assert incomplete[0]["reason"] == "could not read the process list: incomplete process snapshot"

    history = history_store.read(state_dir / history_store.NAME)
    recover_events = [
        record.entry.body
        for record in history.records
        if record.entry.body.get("event") == "job-recover"
    ]
    assert any(
        item.get("status") == "unavailable"
        and item.get("reason") == "could not read the process list: timed out after 3 seconds"
        for item in recover_events
    )
    assert any(
        item.get("status") == "unavailable"
        and item.get("reason") == "could not read the process list: incomplete process snapshot"
        for item in recover_events
    )
