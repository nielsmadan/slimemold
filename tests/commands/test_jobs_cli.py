import json
import os
import shutil
import sqlite3
import stat
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import Worker, ready_worker
from slimemold.cli import main
from slimemold.commands import common as _common
from slimemold.config import clock_install, service_policy
from slimemold.jobs import force_end, runner, store
from slimemold.jobs.definitions import JobDefinition
from slimemold.jobs.runner import RunnerConfig
from slimemold.jobs.store import JobBusyError, JobRun, ScheduleState, TriggerState
from slimemold.runtime import store as history_store
from slimemold.runtime.self_exit import Process
from slimemold.spores import dispatch, spore_levels
from slimemold.spores.dispatch import Choice

NOW = 1_798_000_000


def _setup_fleet(tmp_path: Path, *, with_alerts: bool = False) -> tuple[Path, Path, Path, Path]:
    config_dir = tmp_path / "config/slimemold"
    config_dir.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"
    agents_dir = tmp_path / "agents"
    spores_dir = agents_dir / "spores"
    spores_dir.mkdir(parents=True, exist_ok=True)
    (spores_dir / "profiles.toml").write_text(
        '[oak]\nharness = "claude"\nmodel = "sonnet"\neffort = "medium"\n',
        encoding="utf-8",
    )
    (spores_dir / "levels.toml").write_text('[mid]\nanthropic = "oak"\n', encoding="utf-8")
    bellhop_config = tmp_path / "config/bellhop/config.toml"
    bellhop_config.parent.mkdir(parents=True, exist_ok=True)
    bellhop_config.write_text("[agents]\n", encoding="utf-8")
    config_path = config_dir / "config.toml"
    config_path.write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "wrappers"}"\n'
        f'bellhop_config = "{bellhop_config}"\n'
        f'default_cwd = "{tmp_path}"\n'
        "[homes]\n",
        encoding="utf-8",
    )
    jobs_dir = agents_dir / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    (jobs_dir / "AGENTS.md").write_text("Follow job instructions.\n", encoding="utf-8")
    if with_alerts:
        (config_dir / "alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
    return config_path, state_dir, agents_dir, config_dir


def _write_job(  # noqa: PLR0913
    agents_dir: Path,
    name: str,
    *,
    cron: str | None = None,
    trigger_every: int | None = None,
    opts: Mapping[str, object] | None = None,
    at_once: int | None = None,
    command: Sequence[str] | None = None,
) -> Path:
    folder = agents_dir / "jobs" / name
    folder.mkdir(parents=True, exist_ok=True)
    values = opts or {}
    level = values.get("level", "mid")
    priority = values.get("priority", "normal")
    limit = values.get("limit", 30)
    lines = [
        f'level = "{level}"',
        'project = "widgets"',
        f'priority = "{priority}"',
        f"limit = {limit}",
    ]
    if cron is not None:
        lines.append(f'cron = "{cron}"')
    if trigger_every is not None:
        trigger_command = command or ["check-inbox", "--json"]
        lines.append(
            f"[trigger]\ncommand = {json.dumps(list(trigger_command))}\nevery = {trigger_every}"
        )
        if at_once is not None:
            lines.append(f"at_once = {at_once}")
    (folder / "job.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "brief.md").write_text(f"Run {name}.\n", encoding="utf-8")
    return folder


def _fake_run(  # noqa: PLR0913
    job: str = "nightly",
    state: str = "succeeded",
    *,
    run_id: str | None = None,
    reason: str | None = None,
    result_text: str | None = "done\n",
    result_path: str | None = "/synthetic/result.md",
) -> JobRun:
    return JobRun(
        run_id=uuid4().hex if run_id is None else run_id,
        job=job,
        source="manual",
        slot_minute=None,
        state=state,
        finish_outcome=state if state in ("succeeded", "failed") else None,
        reason=reason,
        limit_minutes=30,
        created_at=NOW,
        started_at=NOW + 1,
        ended_at=NOW + 10,
        watcher_pid=None,
        watcher_started_at=None,
        warned_at=None,
        result_text=result_text,
        result_path=result_path,
        input_ids=None,
        input_path=None,
        alert_emitted=False,
    )


def _seed_sample_runs(state_dir: Path) -> tuple[JobRun, JobRun, JobRun]:
    with store.job_transaction(state_dir, initialize=True) as db:
        old_run = store.create_run(
            db,
            job="alpha",
            source="schedule",
            slot_minute=(NOW - 3600) // 60,
            limit_minutes=25,
            created_at=NOW - 3600,
            state="succeeded",
            ended_at=NOW - 3500,
        )
        db.execute(
            "UPDATE job_runs SET started_at=?, result_text=?, result_path=? WHERE run_id=?",
            (NOW - 3590, "first report\n", "/synthetic/old.md", old_run.run_id),
        )
        active = store.create_run(
            db,
            job="alpha",
            source="manual",
            limit_minutes=25,
            created_at=NOW - 30,
            state="running",
            input_ids=("item-1",),
            input_path="/synthetic/input.json",
        )
        db.execute("UPDATE job_runs SET started_at=? WHERE run_id=?", (NOW - 20, active.run_id))
        store.insert_job_attempt(
            db,
            run_id=active.run_id,
            job="alpha",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Run alpha.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "anthropic", "first"),
            input_path="/synthetic/input.json",
            now=NOW - 25,
        )
        broken_old = store.create_run(
            db,
            job="broken",
            source="manual",
            limit_minutes=30,
            created_at=NOW - 100,
            state="failed",
            reason="crashed",
            ended_at=NOW - 80,
        )
        store.save_schedule_state(db, ScheduleState("alpha", NOW // 60, None, (NOW - 3600) // 60))
    return old_run, active, broken_old


def test_job_list_does_not_create_db_and_reports_valid_and_bad_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="*/15 * * * *", opts={"limit": 20})
    _write_job(agents_dir, "beta", trigger_every=10, opts={"limit": 15, "priority": "high"})
    bad = _write_job(agents_dir, "broken", cron="0 9 * * *")
    (bad / "job.toml").write_text(
        'level = 123\nproject = "widgets"\nlimit = 10\ncron = "0 9 * * *"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(time, "time", lambda: float(NOW))
    db_file = state_dir / dispatch.NAME
    assert not db_file.exists()

    code = main(
        ["job", "list", "--config", str(config_path), "--state-dir", str(state_dir), "--json"]
    )
    assert code == 0
    assert not db_file.exists()
    assert not state_dir.exists()

    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == 1
    by_name = {entry["name"]: entry for entry in doc["jobs"]}
    assert set(by_name) == {"alpha", "beta", "broken"}

    alpha = by_name["alpha"]
    assert alpha["status"] == "ok"
    assert alpha["level"] == "mid"
    assert alpha["project"] == "widgets"
    assert alpha["priority"] == "normal"
    assert alpha["limit_minutes"] == 20
    assert alpha["cron"] == "*/15 * * * *"
    assert alpha["trigger"] is None
    assert isinstance(alpha["next_slot"], int)
    assert alpha["next_slot"] > NOW
    assert alpha["next_slot"] % 900 == 0
    assert alpha["active_run"] is None
    assert alpha["last_run"] is None

    beta = by_name["beta"]
    assert beta["status"] == "ok"
    assert beta["priority"] == "high"
    assert beta["cron"] is None
    assert beta["trigger"] == {"command": ["check-inbox", "--json"], "every_minutes": 10}
    assert beta["next_slot"] is None

    broken = by_name["broken"]
    assert broken["status"] == "error"
    assert broken["path"] == str(bad / "job.toml")
    assert "level" in broken["error"]
    assert broken["last_run"] is None

    assert main(["job", "list", "--config", str(config_path), "--state-dir", str(state_dir)]) == 0
    table = capsys.readouterr().out
    assert "alpha" in table
    assert "beta" in table
    assert "broken" in table
    assert "error" in table
    assert not db_file.exists()


def test_job_list_reports_trigger_error_until_the_check_recovers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "watcher", trigger_every=1, cron="0 9 * * *")
    args = ["job", "list", "--config", str(config_path), "--state-dir", str(state_dir)]
    with store.job_transaction(state_dir, initialize=True) as db:
        store.save_trigger_state(db, TriggerState("watcher", NOW, "source down", NOW))

    assert main(args) == 0
    table = capsys.readouterr().out
    assert table.splitlines()[1].split()[:3] == ["watcher", "trigger-error", "cron"]
    assert "source down" in table
    assert main([*args, "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["jobs"][0]
    assert listed["status"] == "trigger-error"
    assert listed["trigger_error"] == "source down"
    assert listed["cron"] == "0 9 * * *"

    with store.job_transaction(state_dir, initialize=False) as db:
        store.save_trigger_state(db, TriggerState("watcher", NOW + 60, None, None))

    assert main(args) == 0
    table = capsys.readouterr().out
    assert table.splitlines()[1].split()[:3] == ["watcher", "ok", "cron"]
    assert "mid / widgets" in table
    assert main([*args, "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["jobs"][0]
    assert listed["status"] == "ok"
    assert "trigger_error" not in listed


def test_job_list_and_show_job_runs_and_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *", opts={"limit": 25})
    bad = _write_job(agents_dir, "broken", cron="0 9 * * *")
    (bad / "brief.md").unlink()
    old_run, active, broken_old = _seed_sample_runs(state_dir)
    monkeypatch.setattr(time, "time", lambda: float(NOW))

    assert (
        main(["job", "list", "--config", str(config_path), "--state-dir", str(state_dir), "--json"])
        == 0
    )
    listed = {item["name"]: item for item in json.loads(capsys.readouterr().out)["jobs"]}
    assert listed["alpha"]["active_run"]["run_id"] == active.run_id
    assert listed["alpha"]["last_run"]["run_id"] == active.run_id
    assert listed["broken"]["last_run"]["run_id"] == broken_old.run_id

    assert (
        main(
            [
                "job",
                "show",
                "alpha",
                "--limit",
                "1",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    shown_job = json.loads(capsys.readouterr().out)
    assert shown_job["schema_version"] == 1
    assert shown_job["name"] == "alpha"
    assert shown_job["status"] == "ok"
    assert isinstance(shown_job["next_slot"], int)
    assert [r["run_id"] for r in shown_job["runs"]] == [active.run_id]

    assert (
        main(
            [
                "job",
                "show",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    shown_all = json.loads(capsys.readouterr().out)
    assert [r["run_id"] for r in shown_all["runs"]] == [active.run_id, old_run.run_id]
    assert "result" not in shown_all["runs"][1]
    assert shown_all["runs"][1]["result_path"] == "/synthetic/old.md"
    assert "end_kind" in shown_all["runs"][1]

    assert (
        main(["job", "show", "alpha", "--config", str(config_path), "--state-dir", str(state_dir)])
        == 0
    )
    text_job = capsys.readouterr().out
    assert "alpha" in text_job
    assert active.run_id in text_job


def test_job_show_single_run_details_and_bad_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *", opts={"limit": 25})
    bad = _write_job(agents_dir, "broken", cron="0 9 * * *")
    (bad / "brief.md").unlink()
    old_run, active, broken_old = _seed_sample_runs(state_dir)
    monkeypatch.setattr(time, "time", lambda: float(NOW))

    assert (
        main(
            [
                "job",
                "show",
                active.run_id,
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    shown_run = json.loads(capsys.readouterr().out)
    assert shown_run["run_id"] == active.run_id
    assert shown_run["job"] == "alpha"
    assert shown_run["source"] == "manual"
    assert shown_run["state"] == "running"
    assert shown_run["limit_minutes"] == 25
    assert shown_run["input_path"] == "/synthetic/input.json"
    assert len(shown_run["attempts"]) == 1
    assert shown_run["attempts"][0]["try_number"] == 1
    assert shown_run["attempts"][0]["profile"] == "oak"

    assert (
        main(
            [
                "job",
                "show",
                old_run.run_id,
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 0
    )
    text_run = capsys.readouterr().out
    assert old_run.run_id in text_run
    assert "first report" in text_run

    assert (
        main(
            [
                "job",
                "show",
                "broken",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    broken_doc = json.loads(capsys.readouterr().out)
    assert broken_doc["status"] == "error"
    assert [r["run_id"] for r in broken_doc["runs"]] == [broken_old.run_id]


def test_job_show_absent_db_and_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *")
    db_file = state_dir / dispatch.NAME

    assert (
        main(
            [
                "job",
                "show",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    assert not db_file.exists()
    assert json.loads(capsys.readouterr().out)["runs"] == []

    assert (
        main(
            ["job", "show", "missing", "--config", str(config_path), "--state-dir", str(state_dir)]
        )
        == 1
    )
    assert "unknown job or run" in capsys.readouterr().err
    assert not db_file.exists()

    assert (
        main(
            [
                "job",
                "show",
                "alpha",
                "--limit",
                "0",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 1
    )
    assert "--limit" in capsys.readouterr().err


def test_job_run_manual_callbacks_and_non_resolved_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, _, agents_dir, config_dir = _setup_fleet(tmp_path, with_alerts=True)
    _write_job(agents_dir, "alpha", cron="0 * * * *", opts={"limit": 15})

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    link_parent = tmp_path / "link-parent"
    link_parent.symlink_to(real_parent)
    sym_state = link_parent / "clock-state"

    sender_log = tmp_path / "alerts.jsonl"
    sender = tmp_path / "fake-alert"
    sender.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "body = sys.stdin.read()\n"
        f"with pathlib.Path({str(sender_log)!r}).open('a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'body': body}) + '\\n')\n"
        "print(json.dumps({'ok': True, 'id': 1}))\n",
        encoding="utf-8",
    )
    sender.chmod(sender.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("SLIMEMOLD_ALERT_COMMAND", str(sender))

    captured: list[tuple[Path, JobDefinition, RunnerConfig]] = []

    def fake_run_ok(
        directory: Path,
        job: JobDefinition,
        _env: Mapping[str, str],
        *,
        source: str = "manual",
        config: RunnerConfig | None = None,
        **_kw: object,
    ) -> JobRun:
        assert source == "manual"
        assert config is not None
        captured.append((directory, job, config))
        assert config.on_event is not None
        assert config.on_terminal is not None
        config.on_event("job-started", {"at": NOW, "run_id": "a" * 32, "job": job.name})
        done = _fake_run(run_id="a" * 32, job=job.name, state="succeeded")
        config.on_terminal(done)
        return done

    monkeypatch.setattr(runner, "run_job", fake_run_ok)
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(sym_state),
                "--json",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "succeeded"
    assert out["job"] == "alpha"
    assert captured[0][0] == sym_state.absolute()
    assert str(captured[0][0]).startswith(str(link_parent))
    assert captured[0][2].config_home == config_dir.parent.absolute()
    assert not sender_log.exists()
    with closing(history_store.connect(sym_state / history_store.NAME)) as db:
        rows = db.execute("SELECT body FROM events WHERE kind='event'").fetchall()
    assert any(json.loads(r[0]).get("event") == "job-started" for r in rows)

    def fake_run_failed(
        _directory: Path,
        job: JobDefinition,
        _env: Mapping[str, str],
        *,
        config: RunnerConfig | None = None,
        **_kw: object,
    ) -> JobRun:
        failed = _fake_run(
            run_id="b" * 32,
            job=job.name,
            state="failed",
            reason="boom",
            result_path=None,
            result_text=None,
        )
        assert config is not None and config.on_terminal is not None
        config.on_terminal(failed)
        return failed

    monkeypatch.setattr(runner, "run_job", fake_run_failed)
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(sym_state),
                "--json",
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["state"] == "failed"
    sent = [json.loads(line) for line in sender_log.read_text(encoding="utf-8").splitlines()]
    assert len(sent) == 1
    assert f"slimemold-job-{'b' * 32}" in sent[0]["argv"]


def test_job_run_refuses_training_on_client_code_before_recording_a_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *")
    (agents_dir / "spores/projects.toml").write_text('[projects]\nwidgets="client"\n')
    assert (
        main(["job", "run", "alpha", "--config", str(config_path), "--state-dir", str(state_dir)])
        == 1
    )
    assert "oak trains on requests" in capsys.readouterr().err
    assert not (state_dir / "dispatch.sqlite3").exists()


def test_job_run_busy_deferred_and_interrupted_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *")

    def fake_busy(*_args: object, **_kwargs: object) -> JobRun:
        raise JobBusyError("job 'alpha' already has an active run")

    monkeypatch.setattr(runner, "run_job", fake_busy)
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == _common.REFUSED
    )
    assert json.loads(capsys.readouterr().out)["status"] == "busy"

    def fake_deferred(*_args: object, **_kwargs: object) -> JobRun:
        raise spore_levels.Deferred("all subscriptions at stop")

    monkeypatch.setattr(runner, "run_job", fake_deferred)
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == _common.UNREADABLE
    )
    assert json.loads(capsys.readouterr().out)["status"] == "deferred"

    def fake_interrupt(*_args: object, **_kwargs: object) -> JobRun:
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "run_job", fake_interrupt)
    assert (
        main(["job", "run", "alpha", "--config", str(config_path), "--state-dir", str(state_dir)])
        == _common.INTERRUPTED
    )
    assert "interrupted" in capsys.readouterr().err


def test_job_run_resume_and_as_clock_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "service-home"
    config_dir = home / ".config/slimemold"
    config_dir.mkdir(parents=True)
    state_dir = (home / ".local/state/slimemold/clock").absolute()
    agents_dir = tmp_path / "agents"
    spores_dir = agents_dir / "spores"
    spores_dir.mkdir(parents=True)
    (spores_dir / "profiles.toml").write_text(
        '[oak]\nharness = "claude"\nmodel = "sonnet"\neffort = "medium"\n',
        encoding="utf-8",
    )
    (spores_dir / "levels.toml").write_text('[mid]\nanthropic = "oak"\n', encoding="utf-8")
    bellhop = home / ".config/bellhop/config.toml"
    bellhop.parent.mkdir(parents=True)
    bellhop.write_text("[agents]\n", encoding="utf-8")
    (config_dir / "config.toml").write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "wrappers"}"\n'
        f'bellhop_config = "{bellhop}"\n'
        f'default_cwd = "{tmp_path}"\n'
        "[homes]\n",
        encoding="utf-8",
    )
    (agents_dir / "jobs").mkdir()
    (agents_dir / "jobs/AGENTS.md").write_text("Follow job rules.\n", encoding="utf-8")
    _write_job(agents_dir, "alpha", cron="0 * * * *")

    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(
        clock_install,
        "discover",
        lambda _home, _uid: clock_install.ClockInstallation(
            "org.example.slimemold-tick",
            "/usr/local/bin:/usr/bin",
            "/usr/local/bin/custom-alert",
        ),
    )

    assert main(["job", "run", "alpha", "--as-clock", "--state-dir", str(state_dir)]) == 1
    assert "--as-clock" in capsys.readouterr().err

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused", "pause marker present"),
    )
    assert main(["job", "run", "alpha", "--as-clock", "--json"]) == _common.REFUSED
    assert json.loads(capsys.readouterr().out)["status"] == "paused"

    with store.job_transaction(state_dir, initialize=True) as db:
        active = store.create_run(
            db,
            job="alpha",
            source="schedule",
            slot_minute=NOW // 60,
            limit_minutes=30,
            created_at=NOW,
            state="running",
        )

    (agents_dir / "jobs/alpha/job.toml").unlink()
    resumed_calls: list[tuple[Path, str, Mapping[str, str], JobDefinition | None]] = []

    def fake_resume(
        directory: Path,
        run_id: str,
        env: Mapping[str, str],
        *,
        job: JobDefinition | None = None,
        config: RunnerConfig | None = None,
    ) -> runner.ResumeResult:
        del config
        resumed_calls.append((directory, run_id, env, job))
        return runner.ResumeResult(_fake_run(run_id=run_id, job="alpha", state="succeeded"))

    monkeypatch.setattr(runner, "resume_run_with_status", fake_resume)
    assert main(["job", "run", "alpha", "--resume", active.run_id, "--as-clock", "--json"]) == 0
    resumed_doc = json.loads(capsys.readouterr().out)
    assert resumed_doc["run_id"] == active.run_id
    assert resumed_doc["state"] == "succeeded"
    assert resumed_calls[0][0] == state_dir
    assert "/usr/local/bin" in resumed_calls[0][2]["PATH"]
    assert resumed_calls[0][3] is None

    monkeypatch.setattr(
        runner, "resume_run_with_status", lambda *_a, **_kw: runner.ResumeResult(None)
    )
    assert main(["job", "run", "alpha", "--resume", active.run_id, "--as-clock", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already_watched"

    monkeypatch.setattr(
        runner,
        "resume_run_with_status",
        lambda *_a, **_kw: runner.ResumeResult(
            None, "could not read the process list: timed out after 3 seconds"
        ),
    )
    assert main(["job", "run", "alpha", "--resume", active.run_id, "--as-clock", "--json"]) == 1
    failed_doc = json.loads(capsys.readouterr().out)
    assert failed_doc["status"] == "error"
    assert "timed out after 3 seconds" in failed_doc["error"]

    assert main(["job", "run", "other", "--resume", active.run_id, "--as-clock"]) == 1
    assert "belongs to" in capsys.readouterr().err
    assert main(["job", "run", "alpha", "--resume", "f" * 32, "--as-clock"]) == 1
    assert "unknown job run" in capsys.readouterr().err


def test_job_finish_cli_succeeds_and_validates_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "clock"
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(
            db,
            job="nightly",
            source="manual",
            limit_minutes=30,
            created_at=NOW,
            state="running",
        )
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job="nightly",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Check.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "anthropic", "first"),
            now=NOW,
        )
    worker = Worker(
        directory,
        "pi",
        monkeypatch,
        existing=(created.receipt, created.attempt_id),
    )
    ready_worker(worker, monkeypatch)
    monkeypatch.setattr("slimemold.spores.attempt_readiness.session_command", worker.call)

    result_file = tmp_path / "result.md"
    result_file.write_text("completed checks\n", encoding="utf-8")

    assert (
        main(
            [
                "job",
                "finish",
                "--result",
                str(tmp_path / "missing.md"),
                "--state-dir",
                str(directory),
            ]
        )
        == 1
    )
    assert "does not exist" in capsys.readouterr().err

    assert (
        main(
            [
                "job",
                "finish",
                "--result",
                str(result_file),
                "--failed",
                "--state-dir",
                str(directory),
                "--json",
            ]
        )
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == 1
    assert doc["status"] == "ok"
    assert doc["run_id"] == run.run_id
    assert doc["job"] == "nightly"
    assert doc["outcome"] == "failed"
    assert len(doc["receipt"]) == 32

    with pytest.raises(SystemExit) as exc:
        main(["job", "finish", "--state-dir", str(directory)])
    assert exc.value.code == 2
    capsys.readouterr()


def test_job_run_skipped_forced_unavailable_and_as_clock_alert_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *")

    monkeypatch.setattr(
        runner, "run_job", lambda *_a, **_kw: _fake_run(job="alpha", state="skipped")
    )
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == _common.REFUSED
    )
    assert json.loads(capsys.readouterr().out)["state"] == "skipped"

    monkeypatch.setattr(
        runner,
        "run_job",
        lambda *_a, **_kw: _fake_run(
            job="alpha",
            state="forced",
            reason="limit reached",
            result_path=None,
            result_text=None,
        ),
    )
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["state"] == "forced"

    home = tmp_path / "service-home"
    service_config_dir = home / ".config/slimemold"
    service_config_dir.mkdir(parents=True)
    bellhop = home / ".config/bellhop/config.toml"
    bellhop.parent.mkdir(parents=True)
    bellhop.write_text("[agents]\n", encoding="utf-8")
    (service_config_dir / "alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
    (service_config_dir / "config.toml").write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "wrappers"}"\n'
        f'bellhop_config = "{bellhop}"\n'
        f'default_cwd = "{tmp_path}"\n'
        "[homes]\n",
        encoding="utf-8",
    )

    alert_log = tmp_path / "service-alerts.jsonl"
    alert_script = tmp_path / "service-alert"
    alert_script.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "body = sys.stdin.read()\n"
        f"with pathlib.Path({str(alert_log)!r}).open('a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'body': body}) + '\\n')\n"
        "print(json.dumps({'ok': True, 'id': 1}))\n",
        encoding="utf-8",
    )
    alert_script.chmod(alert_script.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(
        clock_install,
        "discover",
        lambda _home, _uid: clock_install.ClockInstallation(
            "org.example.slimemold-tick",
            "/usr/local/bin:/usr/bin",
            str(alert_script),
        ),
    )

    assert main(["job", "run", "alpha", "--as-clock", "--config", str(config_path)]) == 1
    assert "--as-clock" in capsys.readouterr().err

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("unavailable", "service missing"),
    )
    assert main(["job", "run", "alpha", "--as-clock", "--json"]) == _common.REFUSED
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"

    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "ok"),
    )

    def fake_clock_failed(
        _directory: Path,
        job: JobDefinition,
        _env: Mapping[str, str],
        *,
        config: RunnerConfig | None = None,
        **_kw: object,
    ) -> JobRun:
        failed = _fake_run(
            run_id="c" * 32,
            job=job.name,
            state="failed",
            reason="boom",
            result_path=None,
            result_text=None,
        )
        assert config is not None and config.on_terminal is not None
        config.on_terminal(failed)
        return failed

    monkeypatch.setattr(runner, "run_job", fake_clock_failed)
    assert main(["job", "run", "alpha", "--as-clock", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "failed"
    sent = [json.loads(line) for line in alert_log.read_text(encoding="utf-8").splitlines()]
    assert len(sent) == 1
    assert f"slimemold-job-{'c' * 32}" in sent[0]["argv"]


def test_job_run_custom_non_slimemold_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    custom_dir = tmp_path / "custom-cfg"
    custom_dir.mkdir()
    agents_dir = tmp_path / "custom-agents"
    spores_dir = agents_dir / "spores"
    spores_dir.mkdir(parents=True)
    (spores_dir / "profiles.toml").write_text(
        '[birch]\nharness = "claude"\nmodel = "sonnet"\neffort = "medium"\n',
        encoding="utf-8",
    )
    (spores_dir / "levels.toml").write_text('[mid]\nanthropic = "birch"\n', encoding="utf-8")
    custom_bellhop = tmp_path / "custom-bellhop/config.toml"
    custom_bellhop.parent.mkdir()
    custom_bellhop.write_text("[agents]\n", encoding="utf-8")
    custom_config = custom_dir / "config.toml"
    custom_config.write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "wrappers"}"\n'
        f'bellhop_config = "{custom_bellhop}"\n'
        f'default_cwd = "{tmp_path}"\n'
        "[homes]\n",
        encoding="utf-8",
    )
    (agents_dir / "jobs").mkdir()
    (agents_dir / "jobs/AGENTS.md").write_text("Follow custom rules.\n", encoding="utf-8")
    _write_job(agents_dir, "alpha", cron="0 * * * *")

    default_home = tmp_path / "default-xdg"
    (default_home / "slimemold").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(default_home))

    captured_configs: list[RunnerConfig] = []

    def fake_run(
        _directory: Path,
        job: JobDefinition,
        env: Mapping[str, str],
        *,
        config: RunnerConfig | None = None,
        **_kw: object,
    ) -> JobRun:
        assert config is not None
        captured_configs.append(config)
        select = runner._make_selector(
            tmp_path / "state",
            default_home,
            job,
            float(NOW),
            env=env,
            config=config,
        )
        assert select(None).profile == "birch"
        assert (
            force_end._bellhop_config(default_home, env, config_dir=config.config_dir)
            == custom_bellhop
        )
        assert (
            force_end._socket_name(
                "codex", "a" * 32, "spore", default_home, env, config_dir=config.config_dir
            )
            == f"codex-spore-{'a' * 8}.tmux"
        )
        return _fake_run(job=job.name, state="succeeded")

    monkeypatch.setattr(runner, "run_job", fake_run)
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(custom_config),
                "--state-dir",
                str(tmp_path / "state"),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["state"] == "succeeded"
    assert captured_configs[0].config_dir == custom_dir.absolute()


def test_job_list_and_show_json_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *")

    assert (
        main(
            [
                "job",
                "show",
                "missing",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    unknown_doc = json.loads(capsys.readouterr().out)
    assert unknown_doc["schema_version"] == 1
    assert unknown_doc["status"] == "error"
    assert "unknown job or run" in unknown_doc["error"]

    assert (
        main(
            [
                "job",
                "show",
                "alpha",
                "--limit",
                "0",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    limit_doc = json.loads(capsys.readouterr().out)
    assert limit_doc["schema_version"] == 1
    assert limit_doc["status"] == "error"
    assert "--limit" in limit_doc["error"]

    bad_config = tmp_path / "bad-config.toml"
    bad_config.write_text("not = [valid\n", encoding="utf-8")
    assert (
        main(
            [
                "job",
                "list",
                "--config",
                str(bad_config),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    list_cfg_doc = json.loads(capsys.readouterr().out)
    assert list_cfg_doc["schema_version"] == 1
    assert list_cfg_doc["status"] == "error"
    assert list_cfg_doc["error"]

    assert (
        main(
            [
                "job",
                "show",
                "alpha",
                "--config",
                str(bad_config),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    show_cfg_doc = json.loads(capsys.readouterr().out)
    assert show_cfg_doc["schema_version"] == 1
    assert show_cfg_doc["status"] == "error"
    assert show_cfg_doc["error"]

    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / dispatch.NAME).write_text("not sqlite", encoding="utf-8")
    assert (
        main(
            [
                "job",
                "list",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    list_db_doc = json.loads(capsys.readouterr().out)
    assert list_db_doc["schema_version"] == 1
    assert list_db_doc["status"] == "error"
    assert list_db_doc["error"]


def test_job_next_slot_matches_scheduler_for_untracked_and_lagging_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="*/2 * * * *")

    # Even minute + 30s: int(now) % 60 != 0, matching cron on current minute.
    even_minute_start = (NOW // 120) * 120
    mid_minute_now = float(even_minute_start + 30)
    monkeypatch.setattr(time, "time", lambda: mid_minute_now)

    assert (
        main(["job", "list", "--config", str(config_path), "--state-dir", str(state_dir), "--json"])
        == 0
    )
    listed = json.loads(capsys.readouterr().out)["jobs"]
    assert listed[0]["next_slot"] == even_minute_start

    # Lagging schedule_state without pending_slot_minute should still surface overdue slot.
    with store.job_transaction(state_dir, initialize=True) as db:
        store.save_schedule_state(
            db, ScheduleState("alpha", (even_minute_start // 60) - 3, None, None)
        )
    odd_minute_now = float(even_minute_start + 90)
    monkeypatch.setattr(time, "time", lambda: odd_minute_now)

    assert (
        main(
            [
                "job",
                "show",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["next_slot"] == even_minute_start


def test_job_cli_additional_error_schema_and_text_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, config_dir = _setup_fleet(tmp_path)

    # Empty job list prints text message.
    assert main(["job", "list", "--config", str(config_path), "--state-dir", str(state_dir)]) == 0
    assert "No jobs configured." in capsys.readouterr().out

    # job run with invalid definition, unknown job, non-config.toml, and absent jobs/.
    bad_cfg = config_dir / "custom.toml"
    bad_cfg.write_text(config_path.read_text(encoding="utf-8"), encoding="utf-8")
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(bad_cfg),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    bad_cfg_doc = json.loads(capsys.readouterr().out)
    assert bad_cfg_doc["job"] == "alpha" and "config.toml" in bad_cfg_doc["reason"]

    _write_job(agents_dir, "broken", cron="0 * * * *")
    (agents_dir / "jobs/broken/job.toml").write_text("level = [\n", encoding="utf-8")
    assert (
        main(
            [
                "job",
                "run",
                "broken",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    assert "invalid job definition" in json.loads(capsys.readouterr().out)["reason"]

    assert (
        main(
            [
                "job",
                "run",
                "unknown",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 1
    )
    assert "unknown job" in json.loads(capsys.readouterr().out)["reason"]

    # Missing jobs/AGENTS.md surfaces clearly in job show instead of masking as unknown/unconfigured.
    (agents_dir / "jobs/AGENTS.md").unlink()
    assert (
        main(
            ["job", "show", "missing", "--config", str(config_path), "--state-dir", str(state_dir)]
        )
        == 1
    )
    assert "AGENTS.md" in capsys.readouterr().err

    # Absent jobs/ directory reports error on job run.
    shutil.rmtree(agents_dir / "jobs")
    assert (
        main(["job", "run", "alpha", "--config", str(config_path), "--state-dir", str(state_dir)])
        == 1
    )
    assert "no jobs directory" in capsys.readouterr().err

    # Restore jobs/ and test unconfigured job with past runs, terminal --resume, and text outputs.
    (agents_dir / "jobs").mkdir()
    (agents_dir / "jobs/AGENTS.md").write_text("Follow rules.\n", encoding="utf-8")
    _write_job(agents_dir, "alpha", cron="0 * * * *")
    with store.job_transaction(state_dir, initialize=True) as db:
        term = store.create_run(
            db,
            job="retired-job",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="succeeded",
            ended_at=NOW + 1,
        )
    assert (
        main(
            [
                "job",
                "show",
                "retired-job",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "unconfigured"

    monkeypatch.setattr(
        runner, "resume_run_with_status", lambda *_a, **_k: runner.ResumeResult(None)
    )
    assert (
        main(
            [
                "job",
                "run",
                "retired-job",
                "--resume",
                term.run_id,
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 0
    )
    assert f"Job retired-job succeeded (run {term.run_id})" in capsys.readouterr().out

    monkeypatch.setattr(
        runner, "run_job", lambda *_a, **_k: _fake_run(job="alpha", state="succeeded")
    )
    assert (
        main(["job", "run", "alpha", "--config", str(config_path), "--state-dir", str(state_dir)])
        == 0
    )
    assert "Job alpha succeeded" in capsys.readouterr().out

    # Unsupported PRAGMA user_version fails cleanly across list/show/run --resume.
    bad_state = tmp_path / "bad-schema"
    with dispatch.transaction(bad_state, initialize=True) as db:
        db.execute("PRAGMA user_version = 99")
    for argv in (
        ["job", "list", "--config", str(config_path), "--state-dir", str(bad_state)],
        ["job", "show", "alpha", "--config", str(config_path), "--state-dir", str(bad_state)],
        [
            "job",
            "run",
            "alpha",
            "--resume",
            "a" * 32,
            "--config",
            str(config_path),
            "--state-dir",
            str(bad_state),
        ],
    ):
        assert main(argv) == 1
        assert "unsupported dispatch schema" in capsys.readouterr().err


def test_job_list_and_show_avoid_result_text_and_include_end_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *")
    with store.job_transaction(state_dir, initialize=True) as db:
        run = store.create_run(
            db,
            job="alpha",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="succeeded",
            end_kind="still_running",
            ended_at=NOW + 1,
        )
        db.execute(
            "UPDATE job_runs SET result_text = ?, result_path = ? WHERE run_id = ?",
            ("big body\n", "/synthetic/big.md", run.run_id),
        )
    seen_list_flags: list[bool] = []
    seen_active_runs_flags: list[bool] = []
    seen_active_run_flags: list[bool] = []
    orig_list_runs = store.list_runs
    orig_active_runs = store.active_runs
    orig_active_run = store.active_run

    def spy_list_runs(
        db: sqlite3.Connection,
        *,
        job: str | None = None,
        limit: int | None = None,
        include_result_text: bool = True,
    ) -> list[JobRun]:
        seen_list_flags.append(include_result_text)
        return orig_list_runs(db, job=job, limit=limit, include_result_text=include_result_text)

    def spy_active_runs(
        db: sqlite3.Connection,
        *,
        include_result_text: bool = True,
    ) -> list[JobRun]:
        seen_active_runs_flags.append(include_result_text)
        return orig_active_runs(db, include_result_text=include_result_text)

    def spy_active_run(
        db: sqlite3.Connection,
        job: str,
        *,
        include_result_text: bool = True,
    ) -> JobRun | None:
        seen_active_run_flags.append(include_result_text)
        return orig_active_run(db, job, include_result_text=include_result_text)

    monkeypatch.setattr(store, "list_runs", spy_list_runs)
    monkeypatch.setattr(store, "active_runs", spy_active_runs)
    monkeypatch.setattr(store, "active_run", spy_active_run)
    assert (
        main(["job", "list", "--config", str(config_path), "--state-dir", str(state_dir), "--json"])
        == 0
    )
    listed = json.loads(capsys.readouterr().out)["jobs"][0]
    assert listed["last_run"]["end_kind"] == "still_running"
    assert listed["last_run"]["result_path"] == "/synthetic/big.md"
    assert "result" not in listed["last_run"]
    assert seen_list_flags == []
    assert seen_active_runs_flags == [False]
    assert seen_active_run_flags == []

    assert (
        main(
            [
                "job",
                "show",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    shown_job = json.loads(capsys.readouterr().out)
    assert seen_list_flags == [False]
    assert seen_active_run_flags == [False]
    assert shown_job["runs"][0]["end_kind"] == "still_running"
    assert shown_job["runs"][0]["result_path"] == "/synthetic/big.md"
    assert "result" not in shown_job["runs"][0]

    assert (
        main(
            [
                "job",
                "show",
                run.run_id,
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    shown_run = json.loads(capsys.readouterr().out)
    assert shown_run["end_kind"] == "still_running"
    assert shown_run["result"] == "big body\n"
    assert shown_run["result_path"] == "/synthetic/big.md"

    assert (
        main(
            ["job", "show", run.run_id, "--config", str(config_path), "--state-dir", str(state_dir)]
        )
        == 0
    )
    assert "End kind: still_running" in capsys.readouterr().out


def test_job_run_live_prior_attempt_exits_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _ = _setup_fleet(tmp_path)
    _write_job(agents_dir, "alpha", cron="0 * * * *")
    with store.job_transaction(state_dir, initialize=True) as db:
        db.execute(
            "CREATE TABLE attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        prior = store.create_run(
            db,
            job="alpha",
            source="manual",
            limit_minutes=5,
            created_at=NOW - 10,
        )
        att = store.insert_job_attempt(
            db,
            run_id=prior.run_id,
            job="alpha",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "anthropic", "first"),
            now=NOW - 10,
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', end_kind='still_running', ended_at=? "
            "WHERE run_id=?",
            (NOW - 5, prior.run_id),
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            (att.attempt_id, "pi", 901, NOW - 10),
        )

    table = {
        os.getpid(): Process(1, datetime.fromtimestamp(NOW - 10, UTC), "python3"),
        901: Process(1, datetime.fromtimestamp(NOW - 10, UTC), "python3"),
    }
    orig_cfg = runner.RunnerConfig
    monkeypatch.setattr(
        runner, "RunnerConfig", lambda **kw: orig_cfg(processes=lambda: table, **kw)
    )
    assert (
        main(
            [
                "job",
                "run",
                "alpha",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == _common.REFUSED
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["state"] == "skipped"
    assert f"previous run {prior.run_id} still has live processes" in doc["reason"]


def _emit_items_script(tmp_path: Path, items: object) -> tuple[Path, Sequence[str]]:
    script = tmp_path / "emit-items.py"
    script.write_text(f"import json\nprint(json.dumps({json.dumps(items)}))\n", encoding="utf-8")
    return script, (sys.executable, "-I", str(script))


def test_job_run_manual_at_once_takes_the_first_new_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path, with_alerts=True)
    _script, command = _emit_items_script(
        tmp_path, [{"id": "W-1", "project": "gadgets"}, {"id": "W-2"}]
    )
    _write_job(agents_dir, "queue", trigger_every=5, at_once=2, command=command)
    captured: list[object] = []

    def fake_run(
        _directory: Path,
        job: JobDefinition,
        _env: Mapping[str, str],
        *,
        source: str = "manual",
        config: RunnerConfig | None = None,
        item: object = None,
        **_kw: object,
    ) -> JobRun:
        assert source == "manual"
        assert config is not None and config.on_event is not None and config.on_terminal is not None
        captured.append(item)
        return _fake_run(run_id="a" * 32, job=job.name, state="succeeded")

    monkeypatch.setattr(runner, "run_job", fake_run)
    assert (
        main(
            [
                "job",
                "run",
                "queue",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["state"] == "succeeded"
    assert captured == [{"id": "W-1", "project": "gadgets"}]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-1", "W-2"]) == set()


def test_job_run_manual_at_once_without_new_items_reports_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _script, command = _emit_items_script(tmp_path, [])
    _write_job(agents_dir, "queue", trigger_every=5, at_once=2, command=command)
    called = False

    def fake_run(*_a: object, **_kw: object) -> JobRun:
        nonlocal called
        called = True
        raise AssertionError("no run should start without a new item")

    monkeypatch.setattr(runner, "run_job", fake_run)
    assert (
        main(
            [
                "job",
                "run",
                "queue",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == _common.REFUSED
    )
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "skipped"
    assert out["reason"] == "no new trigger items"
    assert called is False
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        skipped = [run for run in store.list_runs(db, job="queue") if run.state == "skipped"]
    assert len(skipped) == 1
    assert skipped[0].source == "manual"


def test_job_run_manual_at_once_busy_when_all_slots_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _script, command = _emit_items_script(tmp_path, [{"id": "W-3"}])
    _write_job(agents_dir, "queue", trigger_every=5, at_once=2, command=command)
    with store.job_transaction(state_dir, initialize=True) as db:
        for key in ("W-1", "W-2"):
            run = store.create_run(
                db,
                job="queue",
                source="trigger",
                limit_minutes=30,
                created_at=NOW,
                item_key=key,
                input_ids=[key],
            )
            store.claim_watcher(db, run.run_id, 222, NOW)
    monkeypatch.setattr(
        runner,
        "run_job",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("busy job must not start a run")),
    )
    assert (
        main(
            [
                "job",
                "run",
                "queue",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == _common.REFUSED
    )
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "busy"
    assert "at_once" in out["reason"]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert len(store.list_runs(db, job="queue")) == 2


def test_job_run_manual_at_once_rejects_invalid_project_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path, with_alerts=True)
    _script, command = _emit_items_script(
        tmp_path, [{"id": "W-BAD", "project": "My Project"}, {"id": "W-1"}]
    )
    _write_job(agents_dir, "queue", trigger_every=5, at_once=1, command=command)
    sender_log = tmp_path / "alerts.jsonl"
    sender = tmp_path / "fake-alert"
    sender.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "body = sys.stdin.read()\n"
        f"with pathlib.Path({str(sender_log)!r}).open('a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'body': body}) + '\\n')\n"
        "print(json.dumps({'ok': True, 'id': 1}))\n",
        encoding="utf-8",
    )
    sender.chmod(sender.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("SLIMEMOLD_ALERT_COMMAND", str(sender))
    captured: list[object] = []

    def fake_run(
        _directory: Path,
        job: JobDefinition,
        _env: Mapping[str, str],
        *,
        item: object = None,
        **_kw: object,
    ) -> JobRun:
        captured.append(item)
        return _fake_run(run_id="a" * 32, job=job.name, state="succeeded")

    monkeypatch.setattr(runner, "run_job", fake_run)
    assert (
        main(
            [
                "job",
                "run",
                "queue",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    assert captured == [{"id": "W-1"}]
    sent = [json.loads(line) for line in sender_log.read_text(encoding="utf-8").splitlines()]
    assert len(sent) == 1
    assert "W-BAD" in sent[0]["body"]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-BAD"]) == {"W-BAD"}
        skipped = [run for run in store.list_runs(db, job="queue") if run.state == "skipped"]
    assert [run.item_key for run in skipped] == ["W-BAD"]


def test_job_run_manual_at_once_busy_when_only_running_items_offered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _script, command = _emit_items_script(tmp_path, [{"id": "W-1"}, {"id": "W-2"}])
    _write_job(agents_dir, "queue", trigger_every=5, at_once=2, command=command)
    with store.job_transaction(state_dir, initialize=True) as db:
        for index, key in enumerate(("W-1", "W-2")):
            run = store.create_run(
                db,
                job="queue",
                source="trigger",
                limit_minutes=30,
                created_at=NOW + index,
                item_key=key,
                input_ids=[key],
            )
            store.claim_watcher(db, run.run_id, 222, NOW + index)
    monkeypatch.setattr(
        runner,
        "run_job",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("busy job must not start a run")),
    )
    assert (
        main(
            [
                "job",
                "run",
                "queue",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == _common.REFUSED
    )
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "busy"
    assert "already in active runs" in out["reason"]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert len(store.list_runs(db, job="queue")) == 2


def test_job_list_and_show_report_active_runs_and_items(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_job(agents_dir, "queue", trigger_every=5, at_once=2)
    with store.job_transaction(state_dir, initialize=True) as db:
        for index, key in enumerate(("W-1", "W-2")):
            run = store.create_run(
                db,
                job="queue",
                source="trigger",
                limit_minutes=30,
                created_at=NOW + index,
                item_key=key,
                input_ids=[key],
            )
            store.claim_watcher(db, run.run_id, 222, NOW + index)
    assert (
        main(["job", "list", "--config", str(config_path), "--state-dir", str(state_dir), "--json"])
        == 0
    )
    listed = json.loads(capsys.readouterr().out)["jobs"][0]
    assert listed["trigger"]["at_once"] == 2
    active_runs = listed["active_runs"]
    assert sorted(run["item"] for run in active_runs) == ["W-1", "W-2"]
    assert listed["active_run"]["item"] in ("W-1", "W-2")

    main(["job", "list", "--config", str(config_path), "--state-dir", str(state_dir)])
    list_text = capsys.readouterr().out
    assert "2 runs (W-1, W-2)" in list_text

    assert (
        main(
            [
                "job",
                "show",
                "queue",
                "--config",
                str(config_path),
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    shown = json.loads(capsys.readouterr().out)
    assert sorted(run["item"] for run in shown["active_runs"]) == ["W-1", "W-2"]
    assert sorted(run["item"] for run in shown["runs"] if run["state"] == "starting") == [
        "W-1",
        "W-2",
    ]

    main(["job", "show", "queue", "--config", str(config_path), "--state-dir", str(state_dir)])
    show_text = capsys.readouterr().out
    assert "Active:   2 runs (W-1, W-2)" in show_text


def test_job_show_text_formats_after_job_trigger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_job(agents_dir, "queue", trigger_every=5)

    for name, trigger_toml, expected in (
        (
            "review-default",
            '[trigger]\nafter_job = "queue"\nevery = 5\n',
            "Trigger:  every 5m (after_job queue, min_items 1)",
        ),
        (
            "review-batched",
            '[trigger]\nafter_job = "queue"\nevery = 15\nmin_items = 3\nmax_wait_minutes = 1440\nmax_items = 6\n',
            "Trigger:  every 15m (after_job queue, min_items 3, max_wait 1440m, max_items 6)",
        ),
    ):
        folder = agents_dir / "jobs" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "job.toml").write_text(
            'level = "mid"\nproject = "demo"\nlimit = 30\n' + trigger_toml,
            encoding="utf-8",
        )
        (folder / "brief.md").write_text(f"Brief for {name}.\n", encoding="utf-8")
        assert (
            main(["job", "show", name, "--config", str(config_path), "--state-dir", str(state_dir)])
            == 0
        )
        text = capsys.readouterr().out
        assert expected in text
