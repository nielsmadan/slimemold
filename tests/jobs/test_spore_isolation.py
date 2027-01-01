import json
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, ready_worker
from slimemold.config import service_policy
from slimemold.diagnostics import resource_owners, resource_recorded_run
from slimemold.jobs import store
from slimemold.reviews import poll_idle, poll_worker, stalled_probe, work
from slimemold.reviews.poll import Repo, Settings
from slimemold.reviews.poll_memory import Notice
from slimemold.runtime.layout import Engine
from slimemold.runtime.leftover_sessions import dispatch_attempt
from slimemold.scheduler.clock_io import JSON
from slimemold.sessions import leftover_inventory, terminal
from slimemold.spores import (
    attempt_accept,
    attempt_drop,
    attempt_finish,
    attempt_pulls,
    attempt_retire,
    attempt_shutdown,
    attempt_snapshot,
    attempt_start,
    attempt_start_notice,
    dispatch,
    spore_list,
    spore_start,
)
from slimemold.spores.attempt_finish import Completion, Dropped, FinishReport
from slimemold.spores.dispatch import Choice, Request, begin_attempt, record_request, transaction
from slimemold.spores.job_links import JobLink

NOW = 1_785_000_000


def _create_job_attempt(  # noqa: PLR0913
    directory: Path,
    *,
    job: str = "nightly",
    project: str = "widgets",
    profile: str = "oak",
    brief: str = "Inspect repository status.\n",
    last_result_path: str | None = None,
    input_path: str | None = None,
) -> tuple[store.JobRun, store.CreatedAttempt]:
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(
            db,
            job=job,
            source="schedule",
            slot_minute=NOW // 60,
            limit_minutes=30,
            created_at=NOW,
            input_path=input_path,
        )
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job=job,
            project=project,
            level="mid",
            priority="normal",
            brief=brief,
            try_number=1,
            choose=lambda _prev: Choice(profile, "openai", "chosen"),
            last_result_path=last_result_path,
            input_path=input_path,
            now=NOW,
        )
    return run, created


def _write_fleet_env(tmp_path: Path, profiles_toml: str) -> tuple[Path, Path, dict[str, str]]:
    config_home = tmp_path / "config"
    sm_config = config_home / "slimemold"
    sm_config.mkdir(parents=True)
    bellhop_config = config_home / "bellhop" / "config.toml"
    bellhop_config.parent.mkdir(parents=True)
    bellhop_config.write_text("", encoding="utf-8")

    agents = tmp_path / "agents"
    (agents / "spores").mkdir(parents=True)
    (agents / "jobs").mkdir(parents=True)
    (agents / "AGENTS.md").write_text("Fleet rules.\n", encoding="utf-8")
    (agents / "APPROVAL.md").write_text("Approval rules.\n", encoding="utf-8")
    (agents / "spores" / "AGENTS.md").write_text("Spore rules.\n", encoding="utf-8")
    (agents / "jobs" / "AGENTS.md").write_text("Job rules.\n", encoding="utf-8")
    (agents / "spores" / "profiles.toml").write_text(profiles_toml, encoding="utf-8")

    wrapper_dir = tmp_path / "bin"
    wrapper_dir.mkdir()
    for harness in ("codex", "pi", "claude"):
        wrapper = wrapper_dir / f"fleet-{harness}"
        wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        wrapper.chmod(0o700)
    tmux = wrapper_dir / "tmux"
    tmux.write_text('#!/bin/sh\n[ "$*" = "-N -V" ]\n', encoding="utf-8")
    tmux.chmod(0o700)

    home = tmp_path / "codex-home"
    home.mkdir()
    (sm_config / "config.toml").write_text(
        f'agents_dir = "{agents}"\n'
        'prompt_dir = "prompts"\n'
        f'wrapper_dir = "{wrapper_dir}"\n'
        f'bellhop_config = "{bellhop_config}"\n'
        f'default_cwd = "{tmp_path}"\n'
        "[homes]\n"
        f'codex = "{home}"\n',
        encoding="utf-8",
    )
    state_home = tmp_path / "state"
    directory = state_home / "slimemold" / "clock"
    env = {
        "XDG_CONFIG_HOME": str(config_home),
        "XDG_STATE_HOME": str(state_home),
        "PATH": "/usr/bin:/bin",
    }
    return directory, agents, env


def _ready_job_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, harness: str = "pi"
) -> tuple[store.JobRun, store.CreatedAttempt, Worker]:
    run, created = _create_job_attempt(tmp_path)
    worker = Worker(
        tmp_path,
        harness,
        monkeypatch,
        task=created.task,
        existing=(created.receipt, created.attempt_id),
    )
    ready_worker(worker, monkeypatch)
    return run, created, worker


def test_prepare_role_and_launcher_for_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles = (
        '[oak]\nharness = "codex"\nmodel = "gpt-5"\neffort = "medium"\n'
        '[agy]\nharness = "antigravity"\nmodel = "gemini"\neffort = "medium"\n'
    )
    directory, agents, env = _write_fleet_env(tmp_path, profiles)
    _, job_created = _create_job_attempt(directory, job="nightly", profile="oak")
    regular_receipt = record_request(
        directory, Request("widgets", "task-1", "lead", "oak", "Do work.\n")
    )
    regular_attempt = begin_attempt(directory, regular_receipt).id
    _, agy_created = _create_job_attempt(directory, job="forbidden", profile="agy")

    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        env = {**env, "BELLHOP_RUNTIME_DIR": runtime}
        job_launcher = spore_start.launcher_for(
            directory,
            env,
            Request("widgets", job_created.task, job_created.lead, "oak", "Brief.\n"),
            job_created.attempt_id,
        )
        assert job_launcher.role.parent.parent == directory / "spores"
        assert job_launcher.role.name == f"spore-{job_created.attempt_id}.md"
        job_role_text = job_launcher.role.read_text(encoding="utf-8")
        assert "Fleet rules." in job_role_text
        assert "Approval rules." in job_role_text
        assert "Job rules." in job_role_text
        assert "Spore rules." not in job_role_text

        regular_launcher = spore_start.launcher_for(
            directory,
            env,
            Request("widgets", "task-1", "lead", "oak", "Do work.\n"),
            regular_attempt,
        )
        regular_role_text = regular_launcher.role.read_text(encoding="utf-8")
        assert "Spore rules." in regular_role_text
        assert "Job rules." not in regular_role_text

        with pytest.raises(ValueError, match="antigravity"):
            spore_start.launcher_for(
                directory,
                env,
                Request("widgets", agy_created.task, agy_created.lead, "agy", "Brief.\n"),
                agy_created.attempt_id,
            )

    direct = spore_start.prepare_role(
        directory, agents, "spore-direct", role_file=Path("jobs/AGENTS.md")
    )
    assert direct.parent.parent == directory / "spores"
    assert "Job rules." in direct.read_text(encoding="utf-8")


def test_job_start_checks_the_stored_project_again(tmp_path: Path) -> None:
    directory, agents, env = _write_fleet_env(
        tmp_path, '[oak]\nharness="codex"\nmodel="sample"\neffort="low"\n'
    )
    _, created = _create_job_attempt(directory)
    (agents / "spores/projects.toml").write_text('[projects]\nwidgets="client"\n')
    with dispatch.transaction(directory, initialize=False, read_only=True) as db:
        request = attempt_start.request_for(db, created.receipt)
    with pytest.raises(ValueError, match=r"oak trains on requests.*client code"):
        spore_start.launcher_for(directory, env, request, created.attempt_id)
    assert not (directory / "spores").exists()


def test_attempt_start_job_prompt_and_origin_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = tmp_path / "spore-abc123.md"
    role.write_text("role\n", encoding="utf-8")
    profile = Engine("pi", "openai/gpt-5", "medium")
    req = Request("widgets", "job-run-1", "job-nightly", "oak", "Check builds.\n")
    link = JobLink(
        attempt_id="a" * 32,
        run_id="b" * 32,
        receipt="c" * 32,
        job="nightly",
        try_number=1,
        last_result_path="/state/jobs/nightly/results/prev.md",
        input_path="/state/jobs/nightly/inputs/in.json",
    )

    _, msg = attempt_start.wrapper_args(req, profile, role, job=link)
    assert msg.startswith(attempt_start.opening("spore-abc123"))
    assert "Job nightly (run " + "b" * 32 + "):" in msg
    assert "Check builds." in msg
    assert "Last result file: /state/jobs/nightly/results/prev.md" in msg
    assert "Trigger input file: /state/jobs/nightly/inputs/in.json" in msg
    assert "${TMPDIR:-/tmp}" in msg
    assert "slimemold job finish --result <file>" in msg
    assert "--failed" in msg
    assert "Task " not in msg
    assert " from " not in msg

    bare_link = JobLink(
        attempt_id="a" * 32, run_id="b" * 32, receipt="c" * 32, job="nightly", try_number=1
    )
    _, bare_msg = attempt_start.wrapper_args(req, profile, role, job=bare_link)
    assert "Last result file:" not in bare_msg
    assert "Trigger input file:" not in bare_msg

    _, regular_msg = attempt_start.wrapper_args(req, profile, role)
    assert "Task widgets/job-run-1 from job-nightly:" in regular_msg

    state = tmp_path / "state"
    run, created = _create_job_attempt(
        state,
        last_result_path="/state/jobs/nightly/results/prev.md",
        input_path="/state/jobs/nightly/inputs/items.json",
    )
    job_role = state / f"spore-{created.attempt_id}.md"
    job_role.write_text("job role\n", encoding="utf-8")
    spawned: list[tuple[str, ...]] = []

    def fake_spawn(argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        spawned.append(argv)
        proc = MagicMock(spec=subprocess.Popen)
        proc.pid = 4242
        proc.poll.return_value = 0
        return proc

    launcher = attempt_start.FleetLauncher(
        {"oak": profile}, job_role, tmp_path, fake_spawn, sandboxed=False
    )
    monkeypatch.setattr(attempt_start, "generation", lambda _child: None)
    monkeypatch.setattr(attempt_start, "processes", dict)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "ok"),
    )
    deadline = int(time.time()) + 60
    attempt_start._try_start(state, created.receipt, created.attempt_id, launcher, deadline)
    assert len(spawned) == 1
    prompt = spawned[0][-1]
    assert f"Job nightly (run {run.run_id}):" in prompt
    assert "Last result file: /state/jobs/nightly/results/prev.md" in prompt
    assert "Trigger input file: /state/jobs/nightly/inputs/items.json" in prompt
    assert "Task " not in prompt

    origin_launcher = attempt_start.FleetLauncher(
        {"oak": Engine("antigravity", "gemini", "medium")},
        job_role,
        tmp_path,
        fake_spawn,
        observe_origin=lambda *_args: None,
        origin_app_home=tmp_path,
    )
    with pytest.raises(ValueError, match="antigravity"):
        attempt_start._try_start(
            state, created.receipt, created.attempt_id, origin_launcher, deadline
        )


def test_start_notice_uses_job_body_without_lead_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_text = attempt_start_notice.notice_body(("gpt-5", "medium"), is_job=True)
    assert "slimemold job finish --result <file>" in job_text
    assert "model gpt-5 and reasoning effort medium" in job_text
    assert "Send your plan to your lead" not in job_text

    regular_text = attempt_start_notice.notice_body(("gpt-5", "medium"))
    assert "Send your plan to your lead" in regular_text

    job_dir = tmp_path / "job"
    _, _, job_worker = _ready_job_worker(job_dir, monkeypatch)
    sent: list[str] = []

    def capture(call_worker: Worker, args: tuple[str, ...]) -> JSON:
        if args[:3] == ("bellhop", "send", "--key"):
            rest = args[4:] if args[4] != "--from" else args[6:]
            sent.append(rest[1])
        return call_worker.call(args)

    assert attempt_start_notice.send_start_notice(
        job_dir,
        job_worker.attempt,
        job_worker.sid,
        origin=False,
        call=lambda args: capture(job_worker, args),
        origin_call=lambda *_args: None,
    )
    assert len(sent) == 1
    assert "slimemold job finish --result <file>" in sent[0]
    assert "Send your plan to your lead" not in sent[0]

    regular_dir = tmp_path / "regular"
    regular_worker = Worker(regular_dir, "pi", monkeypatch)
    ready_worker(regular_worker, monkeypatch)
    regular_sent: list[str] = []

    def capture_regular(args: tuple[str, ...]) -> JSON:
        if args[:3] == ("bellhop", "send", "--key"):
            rest = args[4:] if args[4] != "--from" else args[6:]
            regular_sent.append(rest[1])
        return regular_worker.call(args)

    assert attempt_start_notice.send_start_notice(
        regular_dir,
        regular_worker.attempt,
        regular_worker.sid,
        origin=False,
        call=capture_regular,
        origin_call=lambda *_args: None,
    )
    assert len(regular_sent) == 1
    assert "Send your plan to your lead" in regular_sent[0]


def test_spore_commands_reject_job_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, created, worker = _ready_job_worker(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="slimemold job finish"):
        attempt_finish.finish_attempt(
            tmp_path,
            FinishReport("dropped", "nope", {"decision": "d1"}),
            worker.call,
            lambda task: Completion(task, Dropped(task.lead, "d1")),
        )

    poll_settings = Settings(
        "dev", None, "maintainer", "alerts", {}, (Repo("org/widgets", "lead", (), "rev", ()),)
    )
    with pytest.raises(ValueError, match="cannot claim pull requests"):
        attempt_pulls.claim_pull(tmp_path, ("org/widgets", 7), poll_settings, worker.call)
    with pytest.raises(ValueError, match="cannot claim pull requests"):
        attempt_pulls.claim_pull(tmp_path, ("org/other", 7), poll_settings, worker.call)

    with pytest.raises(ValueError, match="spore drop"):
        attempt_drop.record_drop(tmp_path, created.attempt_id, "no longer needed", lambda: "lead")
    with pytest.raises(ValueError, match="spore drop"):
        attempt_drop.record_drop(
            tmp_path, created.attempt_id, "no longer needed", lambda: created.lead
        )

    with pytest.raises(ValueError, match="spore accept"):
        attempt_accept.accept_diagnosis(
            tmp_path, created.attempt_id, [["f1", "ok", "src"]], lambda: created.lead
        )

    with pytest.raises(ValueError, match="spore retire"):
        attempt_retire.retire(tmp_path, created.attempt_id, lambda: created.lead)

    finish_receipt = "f" * 32
    with transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_finish.SCHEMA)
        db.execute(
            "INSERT INTO attempt_finishes(attempt_id, receipt, report) VALUES (?, ?, ?)",
            (created.attempt_id, finish_receipt, "{}"),
        )
    with pytest.raises(ValueError, match="spore close"):
        attempt_shutdown.close_spore(tmp_path, finish_receipt, lambda: created.lead)

    failed_dir = tmp_path / "failed"
    _, failed_created = _create_job_attempt(failed_dir)
    with pytest.raises(ValueError, match="spore retire"):
        attempt_retire.retire(failed_dir, failed_created.attempt_id, lambda: failed_created.lead)


def test_close_spore_rejects_job_even_without_launch_row(tmp_path: Path) -> None:
    _, created = _create_job_attempt(tmp_path)
    finish_receipt = "e" * 32
    with transaction(tmp_path, initialize=False) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempt_readiness ("
            "attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), "
            "session TEXT, delivered INTEGER NOT NULL, answered INTEGER NOT NULL, "
            "failure TEXT, deadline INTEGER NOT NULL) STRICT"
        )
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?, ?, 1, 1, NULL, ?)",
            (created.attempt_id, "sid-1", NOW + 60),
        )
        db.execute(attempt_finish.SCHEMA)
        db.execute(
            "INSERT INTO attempt_finishes(attempt_id, receipt, report) VALUES (?, ?, ?)",
            (created.attempt_id, finish_receipt, "{}"),
        )
    with pytest.raises(ValueError, match="spore close"):
        attempt_shutdown.close_spore(tmp_path, finish_receipt, lambda: created.lead)


def test_snapshot_isolation_and_lead_readers_ignore_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, job_created, job_worker = _ready_job_worker(tmp_path, monkeypatch)
    regular_worker = Worker(
        tmp_path, "pi", monkeypatch, task="regular-task", first_process=(20, STAMP)
    )
    ready_worker(regular_worker, monkeypatch)

    with transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_pulls.SCHEMA)
        db.execute(
            "INSERT INTO attempt_pulls(repo, number, attempt_id) VALUES (?, ?, ?)",
            ("org/widgets", 12, job_created.attempt_id),
        )

    default_snap = attempt_snapshot.read_snapshot(tmp_path)
    assert default_snap is not None
    assert [row["attempt"] for row in default_snap["attempts"]] == [regular_worker.attempt]
    assert "job" not in default_snap["attempts"][0]

    full_snap = attempt_snapshot.read_snapshot(tmp_path, include_jobs=True)
    assert full_snap is not None
    by_id = {row["attempt"]: row for row in full_snap["attempts"]}
    assert set(by_id) == {regular_worker.attempt, job_created.attempt_id}
    assert "job" not in by_id[regular_worker.attempt]
    assert by_id[job_created.attempt_id]["job"] == "nightly"

    parsed_job = dispatch_attempt(by_id[job_created.attempt_id])
    assert parsed_job.state == "live"
    assert parsed_job.lead == "job-nightly"

    with transaction(tmp_path, initialize=False, read_only=True) as db:
        assert [r["attempt"] for r in attempt_snapshot.inventory(db)] == [regular_worker.attempt]
        assert {r["attempt"] for r in attempt_snapshot.inventory(db, include_jobs=True)} == {
            regular_worker.attempt,
            job_created.attempt_id,
        }

    watch = poll_idle.Watch.open(tmp_path, {}, time.monotonic() + 30)
    assert watch is not None
    assert set(watch.attempts) == {regular_worker.attempt}

    notice = Notice("job-nightly", "red", "org/widgets", 12, "h1")
    routed = poll_worker.route(default_snap, notice)
    assert routed == poll_worker.Route(poll_worker.LEAD, poll_worker.UNHELD)

    monkeypatch.setattr(work, "processes", lambda: {**job_worker.table, **regular_worker.table})
    dispatched_rows = work.dispatched(tmp_path)
    assert [row["attempt"] for row, _ in dispatched_rows] == [regular_worker.attempt]
    workers = work.read_workers(tmp_path, NOW)
    assert workers.value is not None
    assert set(workers.value) == {"lead"}
    assert [item.task for item in workers.value["lead"]] == ["regular-task"]

    state_home = tmp_path / "xdg-state"
    binding_db = state_home / "bellhop" / "bellhop.sqlite"
    binding_db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(binding_db)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute(
            "CREATE TABLE bindings (agent TEXT, harness TEXT, session_id TEXT, state TEXT, "
            "tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, process_started_at TEXT)"
        )
    binding_db.chmod(0o600)
    monkeypatch.setattr(
        stalled_probe, "processes", lambda: {**job_worker.table, **regular_worker.table}
    )
    monkeypatch.setattr(
        terminal,
        "command",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, json.dumps({"protocol": 1, "sessions": [], "problems": []}), ""
        ),
    )
    obs = stalled_probe.observe([], tmp_path, {"XDG_STATE_HOME": str(state_home)}, 1, 1e18)
    assert obs is not None
    assert "job-nightly" not in obs.activity.busy
    assert "lead" in obs.activity.busy


def test_process_ownership_callers_include_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_home = tmp_path / "xdg-state"
    clock_dir = state_home / "slimemold" / "clock"
    _, job_created, job_worker = _ready_job_worker(clock_dir, monkeypatch)

    binding_db = state_home / "bellhop" / "bellhop.sqlite"
    binding_db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(binding_db)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute(
            "CREATE TABLE bindings (agent TEXT, harness TEXT, session_id TEXT, state TEXT, "
            "tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, process_started_at TEXT)"
        )
    binding_db.chmod(0o600)

    monkeypatch.setattr(leftover_inventory, "processes", lambda: job_worker.table)
    leftover = leftover_inventory.inspect(
        clock_dir / "launches", binding_db, int(STAMP.timestamp()) + 10_000
    )
    assert leftover == {"status": "ok", "issues": [], "findings": []}

    inventory, issues = resource_owners.read_inventory(clock_dir / "launches", binding_db)
    assert issues == ()
    assert inventory is not None
    assert {attempt.task for attempt in inventory.attempts} == {f"widgets/{job_created.task}"}
    (job_attempt,) = inventory.attempts
    assert job_attempt.key is not None
    assert resource_recorded_run.dispatch_reference(
        clock_dir / "launches", inventory, job_attempt.key
    ) == (job_created.attempt_id, f"widgets/{job_created.task}")

    monkeypatch.setattr(socket, "gethostname", lambda: "fixture-host")
    monkeypatch.setattr(terminal, "processes", lambda: job_worker.table)
    envelope = json.dumps({"protocol": 1, "sessions": [job_worker.report], "problems": []})
    rows, problems = terminal.session_listing(
        (),
        {"XDG_STATE_HOME": str(state_home)},
        lambda argv: subprocess.CompletedProcess(list(argv), 0, envelope, ""),
    )
    assert problems == []
    assert len(rows) == 1
    assert (rows[0].name, rows[0].task) == (
        f"widgets/{job_created.task}",
        f"widgets/{job_created.task}",
    )


def test_spore_list_marks_jobs_and_leaves_regular_rows_unchanged(tmp_path: Path) -> None:
    regular_receipt = dispatch.record_request(
        tmp_path, Request("widgets", "task-1", "lead", "oak", "Regular brief.\n"), now=NOW
    )
    regular_attempt = dispatch.begin_attempt(tmp_path, regular_receipt).id
    before = spore_list.list_dispatches(tmp_path)["dispatches"]
    assert len(before) == 1
    assert before[0]["attempt"] == regular_attempt

    run, created = _create_job_attempt(tmp_path, job="nightly")
    with store.job_transaction(tmp_path, initialize=False) as db:
        assert store.claim_watcher(db, run.run_id, 99, NOW)
        assert store.update_run_fenced(
            db,
            run.run_id,
            watcher_pid=99,
            watcher_started_at=NOW,
            fields={"state": "succeeded", "ended_at": NOW + 42},
        )

    after = spore_list.list_dispatches(tmp_path)["dispatches"]
    assert after[0] == before[0]
    assert "kind" not in after[0]
    assert "job" not in after[0]
    assert "job_run" not in after[0]

    job_row = after[1]
    assert job_row["receipt"] == created.receipt
    assert job_row["attempt"] == created.attempt_id
    assert job_row["kind"] == "job"
    assert job_row["job"] == "nightly"
    assert job_row["job_run"] == run.run_id
    assert job_row["outcome"] == "succeeded"
    assert job_row["exited_at"] == NOW + 42
