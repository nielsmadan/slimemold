import contextlib
import json
import sqlite3
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from slimemold.config import service_policy
from slimemold.jobs import definitions, items, runner, scheduler, store
from slimemold.jobs.definitions import JobDefinition, TriggerConfig
from slimemold.jobs.runner import RunnerConfig
from slimemold.jobs.store import JobBusyError, JobRun
from slimemold.runtime.self_exit import Process
from slimemold.spores import attempt_finish, attempt_readiness, dispatch, spore_levels
from slimemold.spores.attempt_exit import ExitCheck
from slimemold.spores.attempt_readiness import Call, Readiness
from slimemold.spores.attempt_start import LauncherSource, StartupProgress
from slimemold.spores.dispatch import Choice

NOW = int(datetime(2026, 12, 26, 10, 0, tzinfo=UTC).timestamp())
OWN_PID = 888
WORKER_PID = 500

PROFILES = '[oak]\nharness = "pi"\nmodel = "example/one"\neffort = "low"\n'
LEVELS = '[small]\nexample = "oak"\n[mid]\nexample = "oak"\n'

LEGACY_JOB_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_runs (
    run_id TEXT PRIMARY KEY,
    job TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('manual', 'schedule', 'trigger')),
    slot_minute INTEGER,
    state TEXT NOT NULL CHECK (state IN (
        'starting', 'running', 'finishing', 'succeeded', 'failed', 'forced', 'skipped', 'missed'
    )),
    finish_outcome TEXT CHECK (finish_outcome IS NULL OR finish_outcome IN ('succeeded', 'failed')),
    end_kind TEXT CHECK (end_kind IS NULL OR end_kind IN ('forced', 'forced_close', 'still_running', 'not_observed', 'refused')),
    reason TEXT,
    limit_minutes INTEGER NOT NULL CHECK (limit_minutes >= 1),
    created_at INTEGER NOT NULL CHECK (created_at > 0),
    started_at INTEGER,
    ended_at INTEGER,
    watcher_pid INTEGER,
    watcher_started_at INTEGER,
    warned_at INTEGER,
    result_text TEXT,
    result_path TEXT,
    input_ids_json TEXT,
    input_path TEXT,
    alert_emitted INTEGER NOT NULL DEFAULT 0 CHECK (alert_emitted IN (0, 1))
) STRICT
"""
LEGACY_JOB_RUNS_ACTIVE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_job_runs_active
    ON job_runs(job)
    WHERE state IN ('starting', 'running', 'finishing')
"""
LEGACY_ERROR_ALERTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_error_alerts (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('definition', 'trigger')),
    job TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL CHECK (created_at > 0),
    emitted INTEGER NOT NULL DEFAULT 0 CHECK (emitted IN (0, 1))
) STRICT
"""

LEGACY_RUN_INSERT = (
    "INSERT INTO job_runs(run_id, job, source, slot_minute, state, finish_outcome, end_kind, "
    "reason, limit_minutes, created_at, started_at, ended_at, watcher_pid, watcher_started_at, "
    "warned_at, result_text, result_path, input_ids_json, input_path, alert_emitted) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


def _setup_fleet(tmp_path: Path, *, with_alerts: bool = False) -> tuple[Path, Path, Path, Path]:
    config_dir = tmp_path / "config/slimemold"
    config_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    agents_dir = tmp_path / "agents"
    spores_dir = agents_dir / "spores"
    spores_dir.mkdir(parents=True)
    (spores_dir / "profiles.toml").write_text(PROFILES, encoding="utf-8")
    (spores_dir / "levels.toml").write_text(LEVELS, encoding="utf-8")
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
    jobs_dir.mkdir()
    (jobs_dir / "AGENTS.md").write_text("Follow job rules.\n", encoding="utf-8")
    if with_alerts:
        (config_dir / "alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
    return config_path, state_dir, agents_dir, config_dir


def _write_at_once_job(
    agents_dir: Path,
    name: str,
    *,
    at_once: int | None = 2,
    every: int = 1,
    level: str = "small",
) -> Path:
    folder = agents_dir / "jobs" / name
    folder.mkdir(parents=True, exist_ok=True)
    lines = [f'level = "{level}"', 'project = "widgets"', "limit = 5"]
    if at_once is not None:
        lines.append(
            f'[trigger]\ncommand = ["queue-cmd", "{name}"]\nevery = {every}\nat_once = {at_once}'
        )
    else:
        lines.append(f'[trigger]\ncommand = ["queue-cmd", "{name}"]\nevery = {every}')
    (folder / "job.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "brief.md").write_text("Handle one queue item.\n", encoding="utf-8")
    return folder


def _at_once_job(name: str = "queue", *, at_once: int | None = 2) -> JobDefinition:
    trigger = None
    if at_once is not None:
        trigger = TriggerConfig(("queue-cmd", name), 1, at_once)
    return JobDefinition(
        name=name,
        level="small",
        project="widgets",
        priority="normal",
        limit_minutes=5,
        brief="Handle one queue item.\n",
        trigger=trigger,
    )


def _proc(started: int) -> Process:
    return Process(1, datetime.fromtimestamp(started, UTC), "python3")


def _fake_procs(extra: Mapping[int, Process] | None = None) -> Callable[[], Mapping[int, Process]]:
    table: dict[int, Process] = {OWN_PID: _proc(NOW - 10)}
    if extra is not None:
        table.update(extra)
    return lambda: dict(table)


def _noop_spawn(_argv: Sequence[str], _env: Mapping[str, str]) -> None:
    return None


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
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]


def _tick(  # noqa: PLR0913
    config_path: Path,
    state_dir: Path,
    *,
    env: Mapping[str, str],
    account_home: Path | None,
    now: float,
    alert_command: object = None,
    spawner: scheduler.Spawner = _noop_spawn,
    proc_table: Callable[[], Mapping[int, Process]] | None = None,
    availability: scheduler.AvailabilityFn = lambda *_a: None,
    trigger_runner: Callable[..., list[dict[str, object]]] = lambda *_a, **_k: [],
) -> list[dict[str, object]]:
    return scheduler.tick_jobs(
        config_path,
        state_dir,
        env=env,
        account_home=account_home,
        as_clock=False,
        apply=True,
        now=now,
        alert_command=alert_command,
        spawner=spawner,
        proc_table=proc_table if proc_table is not None else _fake_procs(),
        own_pid=lambda: OWN_PID,
        availability=availability,
        trigger_runner=trigger_runner,
        start_decision=lambda: service_policy.StartDecision("allowed", "test"),
        localtime=datetime.fromtimestamp,
    )


def _active_runs(state_dir: Path, job: str) -> list[JobRun]:
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        return store.active_runs_for_job(db, job, include_result_text=False)


def _runs(state_dir: Path, job: str) -> list[JobRun]:
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        return store.list_runs(db, job=job)


def _spawned_run_ids(argvs: Sequence[Sequence[str]]) -> set[str]:
    ids = set()
    for argv in argvs:
        if "--resume" in argv:
            ids.add(str(argv[argv.index("--resume") + 1]))
    return ids


# --- definitions ---


def test_at_once_is_parsed_and_optional() -> None:
    job = _at_once_job(at_once=4)
    assert job.trigger is not None
    assert job.trigger.at_once == 4
    shared = _at_once_job(at_once=None)
    assert shared.trigger is None
    bare = JobDefinition(
        name="queue",
        level="small",
        project="widgets",
        priority="normal",
        limit_minutes=5,
        brief="Handle one queue item.\n",
        trigger=TriggerConfig(("queue-cmd", "queue"), 1, None),
    )
    assert bare.trigger is not None
    assert bare.trigger.at_once is None


def test_at_once_definition_rules(tmp_path: Path) -> None:
    _config, _state, agents_dir, _cfg = _setup_fleet(tmp_path)

    def _load(manifest: str) -> definitions.LoadedJobs:
        folder = agents_dir / "jobs" / "queue"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "job.toml").write_text(manifest, encoding="utf-8")
        (folder / "brief.md").write_text("Brief.\n", encoding="utf-8")
        return definitions.load_jobs(agents_dir)

    good = _load(
        'level = "small"\nproject = "widgets"\nlimit = 5\n'
        '[trigger]\ncommand = ["q"]\nevery = 1\nat_once = 3\n'
    )
    assert good.errors == ()
    assert good.jobs["queue"].trigger is not None
    assert good.jobs["queue"].trigger is not None and good.jobs["queue"].trigger.at_once == 3

    zero = _load(
        'level = "small"\nproject = "widgets"\nlimit = 5\n'
        '[trigger]\ncommand = ["q"]\nevery = 1\nat_once = 0\n'
    )
    assert len(zero.errors) == 1
    assert "at_once: expected a positive integer" in zero.errors[0].reason

    stringy = _load(
        'level = "small"\nproject = "widgets"\nlimit = 5\n'
        '[trigger]\ncommand = ["q"]\nevery = 1\nat_once = "3"\n'
    )
    assert len(stringy.errors) == 1
    assert "at_once: expected a positive integer" in stringy.errors[0].reason

    unknown = _load(
        'level = "small"\nproject = "widgets"\nlimit = 5\n'
        '[trigger]\ncommand = ["q"]\nevery = 1\nat_once = 2\nburst = 9\n'
    )
    assert len(unknown.errors) == 1
    assert "unknown keys: burst" in unknown.errors[0].reason

    cron_both = _load(
        'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "0 9 * * *"\n'
        '[trigger]\ncommand = ["q"]\nevery = 1\nat_once = 2\n'
    )
    assert len(cron_both.errors) == 1
    assert "cron cannot be combined with at_once" in cron_both.errors[0].reason


# --- store: migration, rollback, index ---


def _legacy_db(tmp_path: Path) -> tuple[Path, str, str]:
    state = tmp_path / "state"
    with dispatch.transaction(state, initialize=True) as db:
        db.execute(LEGACY_JOB_RUNS_SCHEMA)
        db.execute(LEGACY_JOB_RUNS_ACTIVE_INDEX)
        db.execute(
            LEGACY_RUN_INSERT,
            (
                "a" * 32,
                "legacy",
                "manual",
                None,
                "running",
                None,
                None,
                None,
                5,
                NOW,
                NOW,
                None,
                111,
                NOW,
                None,
                None,
                None,
                None,
                None,
                0,
            ),
        )
    return state, "a" * 32, "legacy"


def test_store_migrates_legacy_columns_and_index_in_place(tmp_path: Path) -> None:
    state, run_id, job = _legacy_db(tmp_path)
    with store.job_transaction(state, initialize=False, read_only=True) as db:
        legacy = store.get_run(db, run_id)
        assert legacy is not None
        assert legacy.item_key == ""
        assert legacy.project is None
        assert store.active_run(db, job) is not None
        assert len(store.list_runs(db, job=job)) == 1

    with store.job_transaction(state, initialize=False) as db:
        db.execute(store.JOB_RUNS_ACTIVE_INDEX)

    with contextlib.closing(
        sqlite3.connect(f"file:{state / dispatch.NAME}?mode=ro", uri=True)
    ) as raw:
        columns = {str(row[1]) for row in raw.execute("PRAGMA table_info(job_runs)")}
        assert {"item_key", "project"} <= columns
        index_columns = [
            str(row[2]) for row in raw.execute("PRAGMA index_info(idx_job_runs_active)")
        ]
        assert index_columns == ["job", "item_key"]
        assert raw.execute("PRAGMA user_version").fetchone() == (1,)

    with store.job_transaction(state, initialize=False) as db:
        first = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 1,
            item_key="W-1",
            input_ids=["W-1"],
        )
        second = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 2,
            item_key="W-2",
            input_ids=["W-2"],
            project="gadgets",
        )
        assert (first.item_key, second.item_key) == ("W-1", "W-2")
        assert (first.project, second.project) == (None, "gadgets")
        runs = store.active_runs_for_job(db, "queue", include_result_text=False)
        assert [r.item_key for r in runs] == ["W-1", "W-2"]  # ORDER BY created_at


def test_older_build_opens_migrated_db_with_several_active_runs(tmp_path: Path) -> None:
    state, _run_id, job = _legacy_db(tmp_path)
    with store.job_transaction(state, initialize=False) as db:
        store.create_run(
            db, job=job, source="trigger", limit_minutes=5, created_at=NOW + 1, item_key="W-1"
        )
        store.create_run(
            db, job=job, source="trigger", limit_minutes=5, created_at=NOW + 2, item_key="W-2"
        )

    # The legacy shared run ends; the older build's own ensure_schema statements
    # must still succeed on this file.
    with store.job_transaction(state, initialize=False) as db:
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=? WHERE run_id=?", (NOW, _run_id)
        )
    with contextlib.closing(sqlite3.connect(state / dispatch.NAME)) as raw:
        raw.execute(LEGACY_JOB_RUNS_SCHEMA)
        raw.execute(LEGACY_JOB_RUNS_ACTIVE_INDEX)
        raw.execute(
            LEGACY_RUN_INSERT,
            (
                "b" * 32,
                job,
                "manual",
                None,
                "starting",
                None,
                None,
                None,
                5,
                NOW + 3,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                0,
            ),
        )
        raw.commit()
        assert raw.execute("PRAGMA user_version").fetchone() == (1,)
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                LEGACY_RUN_INSERT,
                (
                    "c" * 32,
                    job,
                    "manual",
                    None,
                    "starting",
                    None,
                    None,
                    None,
                    5,
                    NOW + 4,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    0,
                ),
            )

    # An older build still sees the job as busy: exactly one active row is returned.
    with store.job_transaction(state, initialize=False, read_only=True) as db:
        busy = store.active_run(db, job, include_result_text=False)
        assert busy is not None
        assert len(store.active_runs_for_job(db, job, include_result_text=False)) == 3


def test_active_index_rules_for_items_and_shared_runs(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        first = store.create_run(
            db, job="queue", source="trigger", limit_minutes=5, created_at=NOW, item_key="W-1"
        )
        second = store.create_run(
            db, job="queue", source="trigger", limit_minutes=5, created_at=NOW + 1, item_key="W-2"
        )
        assert first.item_key == "W-1" and second.item_key == "W-2"
        with pytest.raises(store.JobBusyError, match="item 'W-1' of job 'queue'"):
            store.create_run(
                db,
                job="queue",
                source="trigger",
                limit_minutes=5,
                created_at=NOW + 2,
                item_key="W-1",
            )
        shared = store.create_run(
            db, job="other", source="trigger", limit_minutes=5, created_at=NOW + 3
        )
        assert shared.item_key == ""
        with pytest.raises(store.JobBusyError, match="job 'other' already has an active run"):
            store.create_run(db, job="other", source="trigger", limit_minutes=5, created_at=NOW + 4)


def test_item_queries_and_prior_attempt_scan(tmp_path: Path) -> None:
    def _choice(_prev: str | None) -> Choice:
        return Choice("oak", "example", "first")

    with store.job_transaction(tmp_path, initialize=True) as db:
        run = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            item_key="W-1",
            input_ids=["W-1"],
        )
        attempt = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job="queue",
            project="widgets",
            level="small",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=_choice,
            now=NOW,
        )
        db.execute(
            "CREATE TABLE attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            (attempt.attempt_id, "pi", 410, NOW),
        )
        store.claim_watcher(db, run.run_id, 111, NOW)

        assert store.active_run_for_item(db, "queue", "W-1") is not None
        assert store.active_run_for_item(db, "queue", "W-2") is None
        assert store.busy_item_ids(db, "queue") == {"W-1"}
        assert store.run_carries_item(db, "queue", "W-1") is True
        assert store.run_carries_item(db, "queue", "W-9") is False

        db.execute(
            "UPDATE job_runs SET state='failed', end_kind='still_running', ended_at=? WHERE run_id=?",
            (NOW + 1, run.run_id),
        )
        live = {410: _proc(NOW)}
        assert store.live_prior_attempt_for_item(db, "queue", "W-1", live) == (
            run.run_id,
            attempt.attempt_id,
            (410,),
        )
        assert store.live_prior_attempt_for_item(db, "queue", "W-2", live) is None
        assert store.live_prior_attempt_for_item(db, "queue", "W-1", {}) is None
        # A shared run carrying the item by input_ids also counts.
        shared = store.create_run(
            db,
            job="shared",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 2,
            input_ids=["W-7"],
        )
        shared_attempt = store.insert_job_attempt(
            db,
            run_id=shared.run_id,
            job="shared",
            project="widgets",
            level="small",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=_choice,
            now=NOW + 2,
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            (shared_attempt.attempt_id, "pi", 411, NOW + 2),
        )
        assert store.run_carries_item(db, "shared", "W-7") is True
        assert store.live_prior_attempt_for_item(db, "shared", "W-7", {411: _proc(NOW + 2)}) == (
            shared.run_id,
            shared_attempt.attempt_id,
            (411,),
        )


def test_item_given_up_after_two_failed_runs_by_itself(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        run = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            item_key="W-1",
            input_ids=["W-1"],
        )
        store.claim_watcher(db, run.run_id, 111, NOW)
        first = store.fail_unspawned_run(
            db,
            run.run_id,
            ended_at=NOW + 1,
            reason="spawn failed",
            expected_watcher=(111, NOW),
        )
        assert first is not None and first.reason is not None
        assert "gave up" not in first.reason

        second = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 2,
            item_key="W-1",
            input_ids=["W-1"],
        )
        store.claim_watcher(db, second.run_id, 112, NOW + 2)
        second_failed = store.fail_unspawned_run(
            db,
            second.run_id,
            ended_at=NOW + 3,
            reason="spawn failed again",
            expected_watcher=(112, NOW + 2),
        )
        assert second_failed is not None and second_failed.reason is not None
        assert "gave up trigger items after 2 runs without a result: W-1" in second_failed.reason
        assert store.handed_over_items(db, "queue", ["W-1"]) == {"W-1"}


# --- items intake ---


def test_item_project_rules() -> None:
    assert items.item_project({"id": "W-1"}) == (None, None)
    assert items.item_project({"id": "W-1", "project": "gadgets"}) == ("gadgets", None)
    project, error = items.item_project({"id": "W-1", "project": "My Project"})
    assert project is None and error is not None and "invalid project" in error
    project, error = items.item_project({"id": "W-1", "project": 7})
    assert project is None and error is not None and "invalid project" in error


def test_separate_items_rejects_invalid_project_once(tmp_path: Path) -> None:
    good = {"id": "W-1", "project": "gadgets"}
    bad = {"id": "W-2", "project": "My Project"}
    plain = {"id": "W-3"}
    with store.job_transaction(tmp_path, initialize=True) as db:
        accepted, rejected = items.separate_items(
            db, job="queue", limit_minutes=5, items=[good, bad, plain], now=NOW
        )
        assert accepted == [(good, "gadgets"), (plain, None)]
        assert len(rejected) == 1
        rejection = rejected[0]
        assert rejection.item_id == "W-2"
        assert rejection.inserted is True
        assert "W-2" in rejection.alert_text
        assert rejection.alert_key.startswith("slimemold-job-item-queue-")

        skipped = store.get_run(db, rejection.run_id)
        assert skipped is not None
        assert skipped.state == "skipped"
        assert skipped.item_key == "W-2"
        assert skipped.reason is not None and "invalid project" in skipped.reason
        assert store.handed_over_items(db, "queue", ["W-2"]) == {"W-2"}

    with store.job_transaction(tmp_path, initialize=False, read_only=True) as ro:
        pending = store.pending_error_alerts(ro)
    assert [alert.key for alert in pending] == [rejection.alert_key]

    # A repeated intake of the same item records nothing new.
    with store.job_transaction(tmp_path, initialize=False) as db:
        _again, rejected_again = items.separate_items(
            db, job="queue", limit_minutes=5, items=[bad], now=NOW + 60
        )
        assert rejected_again == []
        assert len([run for run in store.list_runs(db, job="queue") if run.state == "skipped"]) == 1


# --- scheduler ---


def test_at_once_starts_one_run_per_item_up_to_the_limit(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    polled = [
        {"id": "W-1"},
        {"id": "W-2", "project": "gadgets"},
        {"id": "W-3", "project": "gadgets"},
    ]
    spawned: list[list[str]] = []
    events = _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        trigger_runner=lambda *_a, **_k: list(polled),
    )
    active = _active_runs(state_dir, "queue")
    assert sorted(run.item_key for run in active) == ["W-1", "W-2"]
    projects = {run.item_key: run.project for run in active}
    assert projects["W-1"] is None
    assert projects["W-2"] == "gadgets"
    assert len(_runs(state_dir, "queue")) == 2
    for run in active:
        assert run.input_path is not None
        stored_input = json.loads(Path(run.input_path).read_text(encoding="utf-8"))
        assert stored_input == [next(item for item in polled if item["id"] == run.item_key)]
        assert run.input_ids == (run.item_key,)
    assert _spawned_run_ids(spawned) == {run.run_id for run in active}
    started = [event for event in events if event.get("status") == "started"]
    assert sorted(str(event["item"]) for event in started) == ["W-1", "W-2"]


def test_at_once_trigger_not_asked_without_room_and_asked_with_room(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=1)
    calls = 0

    def _poll(*_a: object, **_k: object) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        return [{"id": "W-2"}]

    with store.job_transaction(state_dir, initialize=True) as db:
        busy = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW - 10,
            item_key="W-1",
            input_ids=["W-1"],
        )
        store.claim_watcher(db, busy.run_id, 222, NOW - 10)

    events = _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        proc_table=_fake_procs({222: _proc(NOW - 10)}),
        trigger_runner=_poll,
    )
    assert calls == 0
    assert events == []
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.get_trigger_state(db, "queue") is None
    assert len(_runs(state_dir, "queue")) == 1

    with store.job_transaction(state_dir, initialize=False) as db:
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=? WHERE run_id=?",
            (NOW - 5, busy.run_id),
        )
    _run_second_tick = False

    def _second_poll(*_a: object, **_k: object) -> list[dict[str, object]]:
        nonlocal _run_second_tick
        _run_second_tick = True
        return [{"id": "W-2"}]

    spawned: list[list[str]] = []
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 60,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        trigger_runner=_second_poll,
    )
    assert _run_second_tick is True
    active = _active_runs(state_dir, "queue")
    assert [run.item_key for run in active] == ["W-2"]
    assert len(spawned) == 1


def test_at_once_busy_item_not_offered_to_another_run(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    with store.job_transaction(state_dir, initialize=True) as db:
        busy = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW - 10,
            item_key="W-1",
            input_ids=["W-1"],
        )
        store.claim_watcher(db, busy.run_id, 222, NOW - 10)
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}, {"id": "W-3"}],
    )
    active = _active_runs(state_dir, "queue")
    assert sorted(run.item_key for run in active) == ["W-1", "W-2"]
    # W-3 stays new: not handed over, no skipped row.
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-1", "W-2", "W-3"]) == set()


def test_at_once_prior_block_skips_only_that_item(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)

    def _choice(_prev: str | None) -> Choice:
        return Choice("oak", "example", "first")

    with store.job_transaction(state_dir, initialize=True) as db:
        stale = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW - 100,
            item_key="W-1",
            input_ids=["W-1"],
        )
        attempt = store.insert_job_attempt(
            db,
            run_id=stale.run_id,
            job="queue",
            project="widgets",
            level="small",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=_choice,
            now=NOW - 100,
        )
        db.execute(
            "CREATE TABLE attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)", (attempt.attempt_id, "pi", 410, NOW - 100)
        )
        db.execute(
            "UPDATE job_runs SET state='failed', end_kind='still_running', ended_at=? "
            "WHERE run_id=?",
            (NOW - 90, stale.run_id),
        )

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        proc_table=_fake_procs({410: _proc(NOW - 100)}),
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}],
    )
    active = _active_runs(state_dir, "queue")
    assert [run.item_key for run in active] == ["W-2"]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        # W-1 recorded no busy duplicate and was not handed over: it waits for the next poll.
        assert store.handed_over_items(db, "queue", ["W-1"]) == set()
    assert len(_runs(state_dir, "queue")) == 2  # stale failed run + W-2


def test_at_once_pacing_blocked_nothing_is_lost(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    events = _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=lambda *_a: ("deferred", "pacing full"),
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}],
    )
    assert [event["status"] for event in events] == ["deferred"]
    assert events[0]["items"] == 1
    assert _active_runs(state_dir, "queue") == []
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-1"]) == set()

    spawned: list[list[str]] = []
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 61,
        spawner=lambda argv, _env: spawned.append(list(argv)),
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}],
    )
    active = _active_runs(state_dir, "queue")
    assert [run.item_key for run in active] == ["W-1"]
    assert len(spawned) == 1


def test_at_once_rejects_invalid_project_item_and_stops_no_other_item(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path, with_alerts=True)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    log_path = tmp_path / "alerts.jsonl"
    sender = _write_fake_sender(tmp_path, log_path)
    polled = [
        {"id": "W-1"},
        {"id": "W-BAD", "project": "My Project"},
    ]
    events = _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        alert_command=str(sender),
        trigger_runner=lambda *_a, **_k: list(polled),
    )
    active = _active_runs(state_dir, "queue")
    assert [run.item_key for run in active] == ["W-1"]
    assert len([event for event in events if event.get("status") == "started"]) == 1

    sent = _read_sent(log_path)
    assert len(sent) == 1
    assert "W-BAD" in str(sent[0])
    assert "invalid project" in str(sent[0])

    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-BAD"]) == {"W-BAD"}
        assert len(store.pending_error_alerts(db)) == 0  # emitted alert is marked
    runs = _runs(state_dir, "queue")
    skipped = [run for run in runs if run.state == "skipped"]
    assert [run.item_key for run in skipped] == ["W-BAD"]
    assert skipped[0].reason is not None and "invalid project" in skipped[0].reason

    # The next poll does not re-reject or re-alert the same item.
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 60,
        alert_command=str(sender),
        trigger_runner=lambda *_a, **_k: list(polled),
    )
    assert len(_read_sent(log_path)) == 1
    assert [run.item_key for run in _active_runs(state_dir, "queue")] == ["W-1"]


def test_at_once_handover_per_item_on_filed_results(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}],
    )
    active = _active_runs(state_dir, "queue")
    # Only W-1's worker files a result; W-2 stays active.
    with store.job_transaction(state_dir, initialize=False) as db:
        for run in active:
            if run.item_key == "W-1":
                store.mark_finishing(db, run.run_id, "succeeded", "done\n")
        finished = [run for run in active if run.item_key == "W-1"]
        assert finished
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=? WHERE run_id=?",
            (NOW + 1, finished[0].run_id),
        )
        store.record_handed_over_items(db, "queue", finished[0].run_id, ["W-1"], NOW + 1)
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-1"]) == {"W-1"}
        assert store.handed_over_items(db, "queue", ["W-2"]) == set()
    # The next poll does not restart W-1 and starts W-3 into the free slot.
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 60,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}, {"id": "W-3"}],
    )
    runs_now = _runs(state_dir, "queue")
    assert sorted(run.item_key for run in runs_now if run.state in ("starting", "running")) == [
        "W-2",
        "W-3",
    ]


# --- runner manual run ---


def _manual_item_config(
    state_dir: Path,
    table: dict[int, Process],
    clock_now: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> RunnerConfig:
    events: list[tuple[str, Mapping[str, object]]] = []
    terminals: list[JobRun] = []
    finish_receipts: list[str] = []
    monkeypatch.setattr("os.getpid", lambda: OWN_PID)

    def advance(
        directory: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: object,
    ) -> StartupProgress:
        attempt_id = dispatch.begin_attempt(directory, receipt).id
        sid = str(UUID(attempt_id))
        table[WORKER_PID] = Process(
            1, datetime.fromtimestamp(int(clock_now[0]), UTC), "/bin/worker"
        )
        with dispatch.transaction(directory, initialize=False) as db:
            db.execute(attempt_readiness.SCHEMA)
            db.execute(
                "INSERT INTO attempt_readiness VALUES (?,?,?, ?,1,1,NULL)",
                (attempt_id, deadline, uuid4().hex, sid),
            )
        return StartupProgress(attempt_id, Readiness("ready", "ready", sid))

    def on_sleep(_seconds: float) -> None:
        clock_now[0] += 1.0
        if finish_receipts or not events:
            return
        with dispatch.transaction(state_dir, initialize=False, read_only=True) as db:
            current = store.latest_run(db, "queue")
            assert current is not None
            attempt_id = _latest_attempt_in(db, current.run_id)
        receipt = uuid4().hex
        with dispatch.transaction(state_dir, initialize=False) as db:
            db.execute(attempt_finish.SCHEMA)
            db.execute(
                "INSERT INTO attempt_finishes(attempt_id, receipt, report) VALUES (?,?,?)",
                (
                    attempt_id,
                    receipt,
                    attempt_finish.encode_report(
                        attempt_finish.FinishReport(
                            "job_succeeded", "summary", {"run_id": current.run_id, "job": "queue"}
                        )
                    ),
                ),
            )
            db.execute(
                "UPDATE job_runs SET state='finishing', finish_outcome='succeeded', "
                "result_text=? WHERE run_id=?",
                ("item done\n", current.run_id),
            )
        finish_receipts.append(receipt)
        table.pop(WORKER_PID, None)

    def cleanup(
        _directory: Path,
        _attempt: str,
        _env: Mapping[str, str],
        *,
        accepted: bool = False,
        exited: object = None,
    ) -> dict[str, str] | None:
        return {"path": str(state_dir.parent / "checkout"), "state": "removed"}

    return RunnerConfig(
        clock=lambda: clock_now[0],
        sleep=on_sleep,
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        advance=advance,
        cleanup=cleanup,
        verify_exit=lambda _d, r: ExitCheck(r, ()),
        choose_factory=lambda *_a: lambda _prev: Choice("oak", "example", "first"),
        on_event=lambda name, payload: events.append((name, payload)),
        on_terminal=terminals.append,
    )


def _latest_attempt_in(db: sqlite3.Connection, run_id: str) -> str:
    attempts = store.attempts_for_run(db, run_id)
    assert attempts
    return attempts[-1].attempt_id


def test_manual_run_with_item_uses_the_items_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    table: dict[int, Process] = {
        1: Process(0, datetime.fromtimestamp(NOW - 100, UTC), "/sbin/launchd"),
        OWN_PID: Process(1, datetime.fromtimestamp(NOW - 100, UTC), "/usr/bin/python3"),
    }
    clock_now = [float(NOW)]
    cfg = _manual_item_config(state_dir, table, clock_now, monkeypatch)
    item = {"id": "W-42", "project": "gadgets", "title": "polish"}
    run = runner.run_job(state_dir, _at_once_job(), env, item=item, config=cfg)
    assert run.state == "succeeded"
    assert run.item_key == "W-42"
    assert run.input_ids == ("W-42",)
    assert run.project == "gadgets"
    assert run.input_path is not None
    stored = json.loads(Path(run.input_path).read_text(encoding="utf-8"))
    assert stored == [item]
    with dispatch.transaction(state_dir, initialize=False, read_only=True) as db:
        row = db.execute(
            "SELECT project FROM requests WHERE receipt = "
            "(SELECT receipt FROM job_run_attempts WHERE run_id = ?)",
            (run.run_id,),
        ).fetchone()
    assert row is not None and row[0] == "gadgets"


def test_drained_at_once_file_is_inert_under_the_old_rules(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with store.job_transaction(state_dir, initialize=True) as db:
        done = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            item_key="W-1",
            input_ids=["W-1"],
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=?, result_path=? WHERE run_id=?",
            (NOW + 1, "/synthetic/queue-1.md", done.run_id),
        )
        store.record_handed_over_items(db, "queue", done.run_id, ["W-1"], NOW + 1)
        failed_once = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 2,
            item_key="W-2",
            input_ids=["W-2"],
        )
        store.claim_watcher(db, failed_once.run_id, 222, NOW + 2)
        store.fail_unspawned_run(
            db,
            failed_once.run_id,
            ended_at=NOW + 3,
            reason="spawn failed",
            expected_watcher=(222, NOW + 2),
        )

    with contextlib.closing(sqlite3.connect(state_dir / dispatch.NAME)) as raw:
        raw.execute(LEGACY_JOB_RUNS_SCHEMA)
        raw.execute(LEGACY_JOB_RUNS_ACTIVE_INDEX)
        raw.execute(LEGACY_ERROR_ALERTS_SCHEMA)
        raw.commit()
        active = raw.execute(
            "SELECT COUNT(*) FROM job_runs WHERE job='queue' "
            "AND state IN ('starting','running','finishing')"
        ).fetchone()[0]
        assert active == 0
        assert raw.execute("PRAGMA user_version").fetchone() == (1,)
        raw.execute(
            "INSERT INTO job_error_alerts(key, kind, job, text, created_at, emitted) "
            "VALUES ('old-build-key', 'trigger', 'queue', 'old build alert', 1, 0)"
        )
        raw.commit()

    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.active_run(db, "queue") is None
        assert store.handed_over_items(db, "queue", ["W-1"]) == {"W-1"}
        failures = db.execute(
            "SELECT item_id, failures FROM job_trigger_item_failures WHERE job='queue'"
        ).fetchall()
        assert failures == [("W-2", 1)]
        assert db.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 2
        pending = [err.key for err in store.pending_error_alerts(db)]
        assert pending == ["old-build-key"]


def test_manual_run_same_item_twice_is_busy(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with store.job_transaction(state_dir, initialize=True) as db:
        active = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            item_key="W-1",
            input_ids=["W-1"],
        )
        store.claim_watcher(db, active.run_id, 222, NOW)
    with pytest.raises(JobBusyError, match="item 'W-1' of job 'queue'"):
        runner.run_job(
            state_dir,
            _at_once_job(),
            {"HOME": str(tmp_path)},
            item={"id": "W-1"},
            config=_observer_config(),
        )


def test_manual_run_without_room_is_busy_and_at_once_required(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with store.job_transaction(state_dir, initialize=True) as db:
        for key in ("W-1", "W-2"):
            run = store.create_run(
                db, job="queue", source="trigger", limit_minutes=5, created_at=NOW, item_key=key
            )
            store.claim_watcher(db, run.run_id, 222, NOW)
    with pytest.raises(JobBusyError, match="at_once"):
        runner.run_job(
            state_dir,
            _at_once_job(),
            {"HOME": str(tmp_path)},
            item={"id": "W-3"},
            config=_observer_config(),
        )
    with pytest.raises(ValueError, match="at_once"):
        runner.run_job(
            state_dir,
            _at_once_job(at_once=None),
            {"HOME": str(tmp_path)},
            item={"id": "W-3"},
            config=_observer_config(),
        )


def test_tick_does_not_restart_an_item_a_manual_run_finished_during_availability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    manual_table: dict[int, Process] = {
        1: Process(0, datetime.fromtimestamp(NOW - 100, UTC), "/sbin/launchd"),
        OWN_PID: Process(1, datetime.fromtimestamp(NOW - 100, UTC), "/usr/bin/python3"),
    }
    clock_now = [float(NOW)]
    manual_cfg = _manual_item_config(state_dir, manual_table, clock_now, monkeypatch)

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        completed = runner.run_job(
            state_dir,
            job,
            {},
            item={"id": "W-1"},
            config=manual_cfg,
        )
        assert completed.state == "succeeded"
        with store.job_transaction(state_dir, initialize=False) as db:
            store.record_handed_over_items(db, "queue", completed.run_id, ["W-1"], NOW + 1)
        return None

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}],
    )
    runs = _runs(state_dir, "queue")
    by_item: dict[str, list[JobRun]] = {}
    for run in runs:
        by_item.setdefault(run.item_key, []).append(run)
    assert len(by_item.get("W-1", [])) == 1
    assert by_item["W-1"][0].state == "succeeded"
    assert by_item["W-1"][0].source == "manual"
    assert [run.state for run in by_item.get("W-2", [])] == ["starting"]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-1"]) == {"W-1"}


def test_shared_run_input_ids_count_as_busy_items(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    with store.job_transaction(state_dir, initialize=True) as db:
        shared = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW - 10,
            input_ids=["W-1", "W-old"],
        )
        store.claim_watcher(db, shared.run_id, 222, NOW - 10)
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.busy_item_ids(db, "queue") == {"W-1", "W-old"}
        assert store.item_in_active_run(db, "queue", "W-1") is True
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}],
    )
    active_items = [run.item_key for run in _active_runs(state_dir, "queue") if run.item_key]
    assert active_items == ["W-2"]


def test_availability_is_asked_per_effective_project(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        if job.project == "client":
            return ("deferred", "subscription full until later")
        return None

    events = _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2", "project": "client"}],
    )
    active = _active_runs(state_dir, "queue")
    assert [run.item_key for run in active] == ["W-1"]
    deferred = [event for event in events if event.get("status") == "deferred"]
    assert len(deferred) == 1
    assert deferred[0]["project"] == "client"
    assert deferred[0]["items"] == 1
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-2"]) == set()

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 61,
        availability=lambda *_a: None,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2", "project": "client"}],
    )
    active = _active_runs(state_dir, "queue")
    assert sorted(run.item_key for run in active) == ["W-1", "W-2"]


def test_deferred_default_project_does_not_block_a_named_valid_project(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=1)

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        if job.project == "widgets":
            return ("deferred", "no room on the default project")
        return None

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1", "project": "gadgets"}],
    )
    active = _active_runs(state_dir, "queue")
    assert [run.item_key for run in active] == ["W-1"]
    assert active[0].project == "gadgets"


def test_tick_does_not_restart_an_item_added_after_the_process_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)

    def _choice(_prev: str | None) -> Choice:
        return Choice("oak", "example", "first")

    # A finished item Z makes the job carry prior attempts, so the tick judges
    # prior processes from its snapshot.
    with store.job_transaction(state_dir, initialize=True) as db:
        done = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW - 200,
            item_key="W-Z",
            input_ids=["W-Z"],
        )
        z_attempt = store.insert_job_attempt(
            db,
            run_id=done.run_id,
            job="queue",
            project="widgets",
            level="small",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=_choice,
            now=NOW - 200,
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            (z_attempt.attempt_id, "pi", 409, NOW - 200),
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=? WHERE run_id=?",
            (NOW - 199, done.run_id),
        )
        store.record_handed_over_items(db, "queue", done.run_id, ["W-Z"], NOW - 199)

    live_table: dict[int, Process] = {OWN_PID: _proc(NOW - 10)}

    def availability(*_a: object, **_kw: object) -> tuple[str, str] | None:
        # A manual run of W-1 starts during the availability check, fails with
        # still_running, and leaves a process that the tick's snapshot predates.
        with store.job_transaction(state_dir, initialize=True) as db:
            manual = store.create_run(
                db,
                job="queue",
                source="manual",
                limit_minutes=5,
                created_at=NOW,
                item_key="W-1",
                input_ids=["W-1"],
            )
            attempt = store.insert_job_attempt(
                db,
                run_id=manual.run_id,
                job="queue",
                project="widgets",
                level="small",
                priority="normal",
                brief="Work.\n",
                try_number=1,
                choose=_choice,
                now=NOW,
            )
            db.execute(
                "INSERT INTO attempt_roots VALUES (?,?,?,?)",
                (attempt.attempt_id, "pi", 410, NOW + 5),
            )
            store.claim_watcher(db, manual.run_id, 222, NOW)
            db.execute(
                "UPDATE job_runs SET state='failed', end_kind='still_running', ended_at=? "
                "WHERE run_id=?",
                (NOW + 6, manual.run_id),
            )
        live_table[410] = _proc(NOW + 5)
        return None

    monkeypatch.setattr("os.getpid", lambda: OWN_PID)
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        proc_table=lambda: dict(live_table),
        availability=availability,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}],
    )
    w1_runs = [run for run in _runs(state_dir, "queue") if run.item_key == "W-1"]
    assert len(w1_runs) == 1
    assert w1_runs[0].state == "failed"
    assert [run.item_key for run in _active_runs(state_dir, "queue")] == ["W-2"]


def test_manual_run_is_busy_for_an_item_newer_than_its_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    monkeypatch.setattr("os.getpid", lambda: OWN_PID)
    table: dict[int, Process] = {
        1: Process(0, datetime.fromtimestamp(NOW - 100, UTC), "/sbin/launchd"),
        OWN_PID: Process(1, datetime.fromtimestamp(NOW - 100, UTC), "/usr/bin/python3"),
    }

    def factory(*_a: object) -> Callable[[str | None], Choice]:
        # The tick takes W-1 while the manual run stands between its snapshot
        # and the run reservation; the attempt postdates the snapshot.
        with store.job_transaction(state_dir, initialize=True) as db:
            tick_run = store.create_run(
                db,
                job="queue",
                source="trigger",
                limit_minutes=5,
                created_at=NOW,
                item_key="W-1",
                input_ids=["W-1"],
            )
            attempt = store.insert_job_attempt(
                db,
                run_id=tick_run.run_id,
                job="queue",
                project="widgets",
                level="small",
                priority="normal",
                brief="Work.\n",
                try_number=1,
                choose=lambda _p: Choice("oak", "example", "first"),
                now=NOW,
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempt_roots ("
                "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
                "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
                "PRIMARY KEY (attempt_id, role)) STRICT"
            )
            db.execute(
                "INSERT INTO attempt_roots VALUES (?,?,?,?)",
                (attempt.attempt_id, "pi", 410, NOW + 5),
            )
            store.claim_watcher(db, tick_run.run_id, 222, NOW)
            db.execute(
                "UPDATE job_runs SET state='failed', end_kind='still_running', ended_at=? "
                "WHERE run_id=?",
                (NOW + 6, tick_run.run_id),
            )
        return lambda _p: Choice("oak", "example", "first")

    cfg = RunnerConfig(
        clock=lambda: float(NOW),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        choose_factory=factory,
    )
    with pytest.raises(JobBusyError, match="newer than this command's process snapshot"):
        runner.run_job(state_dir, _at_once_job(), {}, item={"id": "W-1"}, config=cfg)
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        w1_runs = [run for run in store.list_runs(db, job="queue") if run.item_key == "W-1"]
    assert len(w1_runs) == 1


def test_availability_stops_being_asked_once_the_room_is_filled(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=1)
    asked: list[str] = []

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        asked.append(job.project)
        return None

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2", "project": "gadgets"}],
    )
    assert asked == ["widgets"]
    assert [run.item_key for run in _active_runs(state_dir, "queue")] == ["W-1"]
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-2"]) == set()


def test_snapshot_staleness_judges_in_whole_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)

    def _choice(_prev: str | None) -> Choice:
        return Choice("oak", "example", "first")

    with store.job_transaction(state_dir, initialize=True) as db:
        done = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=5,
            item_key="W-Z",
            input_ids=["W-Z"],
        )
        z_attempt = store.insert_job_attempt(
            db,
            run_id=done.run_id,
            job="queue",
            project="widgets",
            level="small",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=_choice,
            now=5,
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)", (z_attempt.attempt_id, "pi", 409, 5)
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=? WHERE run_id=?", (6, done.run_id)
        )
        store.record_handed_over_items(db, "queue", done.run_id, ["W-Z"], 6)
        assert store.prior_attempt_newer_than(db, "queue", "W-Z", 100.2) is False

    live_table: dict[int, Process] = {OWN_PID: _proc(NOW - 10)}

    def availability(*_a: object, **_kw: object) -> tuple[str, str] | None:
        # A manual run of W-1 starts at stamp 100.2; its process began inside
        # that second, so the record says only 100, and the snapshot predates it.
        with store.job_transaction(state_dir, initialize=True) as db:
            manual = store.create_run(
                db,
                job="queue",
                source="manual",
                limit_minutes=5,
                created_at=100,
                item_key="W-1",
                input_ids=["W-1"],
            )
            attempt = store.insert_job_attempt(
                db,
                run_id=manual.run_id,
                job="queue",
                project="widgets",
                level="small",
                priority="normal",
                brief="Work.\n",
                try_number=1,
                choose=_choice,
                now=100,
            )
            db.execute(
                "INSERT INTO attempt_roots VALUES (?,?,?,?)", (attempt.attempt_id, "pi", 410, 100)
            )
            store.claim_watcher(db, manual.run_id, 222, 100)
            db.execute(
                "UPDATE job_runs SET state='failed', end_kind='still_running', ended_at=? "
                "WHERE run_id=?",
                (101, manual.run_id),
            )
        live_table[410] = _proc(100)
        return None

    monkeypatch.setattr("os.getpid", lambda: OWN_PID)
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=100.2,
        proc_table=lambda: dict(live_table),
        availability=availability,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}],
    )
    w1_runs = [run for run in _runs(state_dir, "queue") if run.item_key == "W-1"]
    assert len(w1_runs) == 1
    assert w1_runs[0].state == "failed"
    assert [run.item_key for run in _active_runs(state_dir, "queue")] == ["W-2"]


def test_availability_alert_keys_of_hyphenated_pairs_stay_apart(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=1)
    _write_at_once_job(agents_dir, "queue-red", at_once=1)
    plain = agents_dir / "jobs" / "queue-red-blue"
    plain.mkdir(parents=True)
    (plain / "job.toml").write_text(
        'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "* * * * *"\n',
        encoding="utf-8",
    )
    (plain / "brief.md").write_text("Plain job.\n", encoding="utf-8")

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        if job.project in ("red-blue", "blue", "widgets"):
            return ("error", "missing repository")
        return None

    def polled(command: Sequence[str], *_a: object, **_k: object) -> list[dict[str, object]]:
        items: dict[str, list[dict[str, object]]] = {
            "queue": [{"id": "W-1", "project": "red-blue"}],
            "queue-red": [{"id": "W-2", "project": "blue"}],
        }
        return items[str(command[1])]

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=polled,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        pending = {err.key: err.text for err in store.pending_error_alerts(db)}
    assert len(pending) == 3
    assert sum("for project red-blue" in text for text in pending.values()) == 1
    assert sum("for project blue" in text for text in pending.values()) == 1
    assert sum("queue-red-blue availability error" in text for text in pending.values()) == 1

    # Clearing one pair leaves the other two alerts pending.
    def recovered(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        if job.project == "red-blue":
            return None
        return ("error", "missing repository")

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 61,
        availability=recovered,
        trigger_runner=polled,
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        pending = {err.key: err.text for err in store.pending_error_alerts(db)}
    assert len(pending) == 2
    assert all("for project red-blue" not in text for text in pending.values())


def test_changed_availability_error_replaces_only_its_projects_alert(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    errors: dict[str, str | None] = {"client": "missing repository", "internal": "no profile"}

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        error = errors.get(job.project)
        return None if error is None else ("error", error)

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [
            {"id": "W-1", "project": "client"},
            {"id": "W-2", "project": "internal"},
        ],
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        pending = {err.key: err.text for err in store.pending_error_alerts(db)}
    assert len(pending) == 2
    assert any("missing repository" in text for text in pending.values())

    # The client project's error text changes; its old alert is replaced, the
    # internal project's stays.
    errors["client"] = "subscription withdrawn"
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 61,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [
            {"id": "W-1", "project": "client"},
            {"id": "W-2", "project": "internal"},
        ],
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        texts = sorted(err.text for err in store.pending_error_alerts(db))
    assert texts == [
        "job queue availability error for project client: subscription withdrawn",
        "job queue availability error for project internal: no profile",
    ]


def _resume_config(
    table: dict[int, Process],
    clock_now: list[float],
    chooser: Callable[[str | None], Choice],
    *,
    advance: Callable[..., StartupProgress] | None = None,
) -> RunnerConfig:
    def _default_advance(*_a: object, **_kw: object) -> StartupProgress:
        return StartupProgress("f" * 32, Readiness("failed", "no worker in this test", None))

    return RunnerConfig(
        clock=lambda: clock_now[0],
        sleep=lambda _s: clock_now.__setitem__(0, clock_now[0] + 1.0),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        advance=advance if advance is not None else _default_advance,
        cleanup=lambda *_a, **_kw: {"path": str(Path.cwd() / "checkout"), "state": "removed"},
        verify_exit=lambda _d, r: ExitCheck(r, ()),
        choose_factory=lambda *_a: chooser,
    )


def _deferred_chooser(_previous: str | None) -> Choice:
    raise spore_levels.Deferred("all subscriptions are out or full until at least later")


def test_pacing_at_first_choice_holds_the_item_run_without_failure(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with store.job_transaction(state_dir, initialize=True) as db:
        run = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            item_key="W-1",
            input_ids=["W-1"],
        )
    table: dict[int, Process] = {
        1: Process(0, datetime.fromtimestamp(NOW - 100, UTC), "/sbin/launchd"),
        OWN_PID: Process(1, datetime.fromtimestamp(NOW - 100, UTC), "/usr/bin/python3"),
    }
    cfg = _resume_config(table, [float(NOW)], _deferred_chooser)
    result = runner.resume_run(state_dir, run.run_id, {}, job=_at_once_job(), config=cfg)
    assert result is not None
    assert result.state == "skipped"
    assert result.reason is not None and "deferred by subscription pacing" in result.reason
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-1"]) == set()
        if dispatch.table_exists(db, "job_trigger_item_failures"):
            assert db.execute("SELECT COUNT(*) FROM job_trigger_item_failures").fetchone()[0] == 0


def test_pacing_at_second_choice_holds_the_item_run_without_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    with store.job_transaction(state_dir, initialize=True) as db:
        run = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            item_key="W-1",
            input_ids=["W-1"],
        )
    monkeypatch.setattr("os.getpid", lambda: OWN_PID)
    table: dict[int, Process] = {
        1: Process(0, datetime.fromtimestamp(NOW - 100, UTC), "/sbin/launchd"),
        OWN_PID: Process(1, datetime.fromtimestamp(NOW - 100, UTC), "/usr/bin/python3"),
    }
    calls = {"choose": 0}

    def chooser(_previous: str | None) -> Choice:
        calls["choose"] += 1
        if calls["choose"] == 1:
            return Choice("oak", "example", "first")
        return _deferred_chooser(_previous)

    def advance(
        directory: Path,
        receipt: str,
        _launcher: LauncherSource,
        _call: Call,
        *,
        deadline: int,
        lead: str | None = None,
        origin_call: object,
    ) -> StartupProgress:
        attempt_id = dispatch.begin_attempt(directory, receipt).id
        return StartupProgress(attempt_id, Readiness("failed", "harness refused the start", None))

    clock_now = [float(NOW)]
    cfg = _resume_config(table, clock_now, chooser, advance=advance)
    result = runner.resume_run(state_dir, run.run_id, {}, job=_at_once_job(), config=cfg)
    assert result is not None
    assert result.state == "skipped"
    assert result.reason is not None and "deferred by subscription pacing" in result.reason
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        attempts = store.attempts_for_run(db, run.run_id)
        assert [link.try_number for link in attempts] == [1]
        assert store.handed_over_items(db, "queue", ["W-1"]) == set()


def test_blocked_projects_do_not_hold_back_later_items(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        if job.project == "client":
            return ("deferred", "subscription full until later")
        return None

    events = _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [
            {"id": "W-1", "project": "client"},
            {"id": "W-2", "project": "client"},
            {"id": "W-3"},
        ],
    )
    active = _active_runs(state_dir, "queue")
    assert [run.item_key for run in active] == ["W-3"]
    assert active[0].project is None
    deferred = [event for event in events if event.get("status") == "deferred"]
    assert len(deferred) == 1
    assert deferred[0]["project"] == "client"
    assert deferred[0]["items"] == 2
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert store.handed_over_items(db, "queue", ["W-1", "W-2"]) == set()


def test_error_project_does_not_stop_later_items(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=1)

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        if job.project == "nosuch":
            return ("error", "missing spore_sandbox.repositories.nosuch")
        return None

    events = _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1", "project": "nosuch"}, {"id": "W-2"}],
    )
    active = _active_runs(state_dir, "queue")
    assert [run.item_key for run in active] == ["W-2"]
    errors = [event for event in events if event.get("status") == "error"]
    assert len(errors) == 1
    assert errors[0]["project"] == "nosuch"


def test_availability_alerts_of_two_projects_do_not_clear_each_other(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    answers: dict[str, tuple[str, str] | None] = {
        "client": ("error", "missing repository"),
        "internal": ("error", "missing repository"),
    }

    def availability(
        _config_dir: Path,
        _state_dir: Path,
        job: JobDefinition,
        _now: float,
        _env: Mapping[str, str],
        _account_home: Path | None,
    ) -> tuple[str, str] | None:
        return answers.get(job.project)

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [
            {"id": "W-1", "project": "client"},
            {"id": "W-2", "project": "internal"},
        ],
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        pending = {err.key: err.text for err in store.pending_error_alerts(db)}
    assert len(pending) == 2
    assert all("availability error" in text for text in pending.values())

    # The client project recovers; the internal project's alert stays pending.
    answers["client"] = None
    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 61,
        availability=availability,
        trigger_runner=lambda *_a, **_k: [
            {"id": "W-1", "project": "client"},
            {"id": "W-2", "project": "internal"},
        ],
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        pending = {err.key: err.text for err in store.pending_error_alerts(db)}
    assert len(pending) == 1
    (text,) = pending.values()
    assert "internal" in text
    assert "client" not in text


def test_rejected_item_alert_survives_a_good_poll_and_hides_the_raw_id(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)
    bad = {"id": "W-BAD", "project": "My Project"}
    first = _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        trigger_runner=lambda *_a, **_k: [bad, {"id": "W-1"}],
    )
    assert any(event.get("status") == "started" for event in first)
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        pending = store.pending_error_alerts(db)
    assert len(pending) == 1
    alert = pending[0]
    assert "W-BAD" not in alert.key
    assert "W-BAD" in alert.text

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW + 61,
        trigger_runner=lambda *_a, **_k: [],
    )
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        assert [err.key for err in store.pending_error_alerts(db)] == [alert.key]


def test_item_runs_get_no_previous_result_across_projects(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with store.job_transaction(state_dir, initialize=True) as db:
        client = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            item_key="W-1",
            input_ids=["W-1"],
            project="client",
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=?, result_path=?, result_text=? "
            "WHERE run_id=?",
            (NOW + 1, "/synthetic/client-result.md", "client secret\n", client.run_id),
        )
        waiting = store.create_run(
            db,
            job="queue",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 2,
            item_key="W-2",
            input_ids=["W-2"],
            project="gadgets",
        )
        assert store.latest_result_path(db, "queue") is None
    table: dict[int, Process] = {
        1: Process(0, datetime.fromtimestamp(NOW - 100, UTC), "/sbin/launchd"),
        OWN_PID: Process(1, datetime.fromtimestamp(NOW - 100, UTC), "/usr/bin/python3"),
    }
    cfg = _resume_config(table, [float(NOW + 2)], lambda _p: Choice("oak", "example", "first"))
    result = runner.resume_run(state_dir, waiting.run_id, {}, job=_at_once_job(), config=cfg)
    assert result is not None
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        links = store.attempts_for_run(db, waiting.run_id)
        assert links and links[-1].last_result_path is None

    manual_state = tmp_path / "manual-state"
    manual = runner.run_job(
        manual_state,
        _at_once_job(),
        {},
        item={"id": "W-3", "project": "gadgets"},
        config=_manual_table_config(table),
    )
    with store.job_transaction(manual_state, initialize=False, read_only=True) as db:
        links = store.attempts_for_run(db, manual.run_id)
        assert links and links[-1].last_result_path is None


def _manual_table_config(table: dict[int, Process]) -> RunnerConfig:
    return RunnerConfig(
        clock=lambda: float(NOW),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        choose_factory=lambda *_a: lambda _p: Choice("oak", "example", "first"),
    )


def test_manual_run_refuses_an_item_the_tick_already_handed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    monkeypatch.setattr("os.getpid", lambda: OWN_PID)
    table: dict[int, Process] = {
        1: Process(0, datetime.fromtimestamp(NOW - 100, UTC), "/sbin/launchd"),
        OWN_PID: Process(1, datetime.fromtimestamp(NOW - 100, UTC), "/usr/bin/python3"),
    }

    def factory(*_a: object) -> Callable[[str | None], Choice]:
        with store.job_transaction(state_dir, initialize=True) as db:
            tick_run = store.create_run(
                db,
                job="queue",
                source="trigger",
                limit_minutes=5,
                created_at=NOW,
                item_key="W-1",
                input_ids=["W-1"],
            )
            store.claim_watcher(db, tick_run.run_id, 222, NOW)
            db.execute(
                "UPDATE job_runs SET state='succeeded', ended_at=? WHERE run_id=?",
                (NOW + 1, tick_run.run_id),
            )
            store.record_handed_over_items(db, "queue", tick_run.run_id, ["W-1"], NOW + 1)
        return lambda _p: Choice("oak", "example", "first")

    cfg = RunnerConfig(
        clock=lambda: float(NOW),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        choose_factory=factory,
    )
    with pytest.raises(JobBusyError, match="handed over"):
        runner.run_job(state_dir, _at_once_job(), {}, item={"id": "W-1"}, config=cfg)
    with store.job_transaction(state_dir, initialize=False, read_only=True) as db:
        w1_runs = [run for run in store.list_runs(db, job="queue") if run.item_key == "W-1"]
    assert len(w1_runs) == 1
    assert w1_runs[0].state == "succeeded"


def test_tick_does_not_restart_an_item_with_a_live_still_running_leftover(tmp_path: Path) -> None:
    config_path, state_dir, agents_dir, _cfg = _setup_fleet(tmp_path)
    _write_at_once_job(agents_dir, "queue", at_once=2)

    def availability(*_a: object, **_kw: object) -> tuple[str, str] | None:
        with store.job_transaction(state_dir, initialize=True) as db:
            stale = store.create_run(
                db,
                job="queue",
                source="trigger",
                limit_minutes=5,
                created_at=NOW - 100,
                item_key="W-1",
                input_ids=["W-1"],
            )
            attempt = store.insert_job_attempt(
                db,
                run_id=stale.run_id,
                job="queue",
                project="widgets",
                level="small",
                priority="normal",
                brief="Work.\n",
                try_number=1,
                choose=lambda _p: Choice("oak", "example", "first"),
                now=NOW - 100,
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempt_roots ("
                "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
                "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
                "PRIMARY KEY (attempt_id, role)) STRICT"
            )
            db.execute(
                "INSERT INTO attempt_roots VALUES (?,?,?,?)",
                (attempt.attempt_id, "pi", 410, NOW - 100),
            )
            store.claim_watcher(db, stale.run_id, 222, NOW - 100)
            db.execute(
                "UPDATE job_runs SET state='failed', end_kind='still_running', ended_at=? "
                "WHERE run_id=?",
                (NOW - 90, stale.run_id),
            )
        return None

    _tick(
        config_path,
        state_dir,
        env={},
        account_home=tmp_path,
        now=NOW,
        proc_table=_fake_procs({410: _proc(NOW - 100)}),
        availability=availability,
        trigger_runner=lambda *_a, **_k: [{"id": "W-1"}, {"id": "W-2"}],
    )
    w1_runs = [run for run in _runs(state_dir, "queue") if run.item_key == "W-1"]
    assert len(w1_runs) == 1
    assert w1_runs[0].state == "failed"
    assert [run.item_key for run in _active_runs(state_dir, "queue")] == ["W-2"]


def _observer_config() -> RunnerConfig:
    table: dict[int, Process] = {
        1: Process(0, datetime.fromtimestamp(NOW - 100, UTC), "/sbin/launchd"),
        OWN_PID: Process(1, datetime.fromtimestamp(NOW - 100, UTC), "/usr/bin/python3"),
    }
    return RunnerConfig(
        clock=lambda: float(NOW),
        own_pid=lambda: OWN_PID,
        processes=lambda: table,
        claim_processes=lambda: table,
        choose_factory=lambda *_a: lambda _prev: Choice("oak", "example", "first"),
    )
