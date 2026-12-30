import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.jobs import store
from slimemold.runtime.self_exit import Process
from slimemold.spores import attempt_members, dispatch, job_links
from slimemold.spores.dispatch import Choice

NOW = 1_785_000_000


def test_schema_preserves_user_version_one_and_job_links_legacy_empty(tmp_path: Path) -> None:
    legacy_dir = tmp_path / "legacy"
    dispatch.record_request(
        legacy_dir,
        dispatch.Request("widgets", "task-1", "lead", "oak", "Do work.\n"),
        now=NOW,
    )
    with dispatch.transaction(legacy_dir, initialize=False, read_only=True) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert job_links.link_for_attempt(db, "a" * 32) is None
        assert job_links.link_for_receipt(db, "b" * 32) is None
        assert job_links.all_links(db) == {}
        assert job_links.links_by_receipt(db) == {}
        assert job_links.run_outcomes(db) == {}

    with store.job_transaction(legacy_dir, initialize=False) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_create_job_attempt_is_atomic_and_links_tables(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        run = store.create_run(
            db,
            job="nightly",
            source="schedule",
            slot_minute=NOW // 60,
            limit_minutes=30,
            created_at=NOW,
        )

    def fail_choice(_previous: str | None) -> Choice:
        raise ValueError("no profile available")

    with pytest.raises(ValueError, match="no profile available"):
        store.create_job_attempt(
            tmp_path,
            run_id=run.run_id,
            job="nightly",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Check status.\n",
            try_number=1,
            choose=fail_choice,
            now=NOW,
        )

    with dispatch.transaction(tmp_path, initialize=False, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM requests").fetchone() == (0,)
        assert not dispatch.table_exists(db, "attempts")
        assert db.execute("SELECT COUNT(*) FROM job_run_attempts").fetchone() == (0,)

    with pytest.raises(sqlite3.IntegrityError):
        store.create_job_attempt(
            tmp_path,
            run_id="f" * 32,
            job="nightly",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Check status.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW,
        )

    with dispatch.transaction(tmp_path, initialize=False, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM requests").fetchone() == (0,)
        assert not dispatch.table_exists(db, "request_choices")
        assert not dispatch.table_exists(db, "request_callers")
        assert not dispatch.table_exists(db, "attempts")
        assert db.execute("SELECT COUNT(*) FROM job_run_attempts").fetchone() == (0,)

    created = store.create_job_attempt(
        tmp_path,
        run_id=run.run_id,
        job="nightly",
        project="widgets",
        level="mid",
        priority="normal",
        brief="Check status.\n",
        try_number=1,
        choose=lambda _prev: Choice("oak", "openai", "first"),
        last_result_path="/state/jobs/nightly/results/prev.md",
        input_path="/state/jobs/nightly/inputs/in.json",
        now=NOW,
    )

    assert created.task == f"job-{run.run_id[:24]}-1"
    assert created.lead == "job-nightly"
    with closing(sqlite3.connect(tmp_path / dispatch.NAME)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        req = db.execute("SELECT project, task, lead, profile, receipt FROM requests").fetchone()
        assert req == ("widgets", created.task, "job-nightly", "oak", created.receipt)
        choice = db.execute(
            "SELECT level, subscription, priority, reason FROM request_choices WHERE receipt = ?",
            (created.receipt,),
        ).fetchone()
        assert choice == ("mid", "openai", "normal", "first")
        caller = db.execute(
            "SELECT dispatched_at, harness, model, effort FROM request_callers WHERE receipt = ?",
            (created.receipt,),
        ).fetchone()
        assert caller == (NOW, None, None, None)
        attempt = db.execute(
            "SELECT attempt_id FROM attempts WHERE receipt = ?", (created.receipt,)
        ).fetchone()
        assert attempt == (created.attempt_id,)
        link = job_links.link_for_attempt(db, created.attempt_id)
        assert link is not None
        assert link.run_id == run.run_id
        assert link.job == "nightly"
        assert link.try_number == 1
        assert link.last_result_path == "/state/jobs/nightly/results/prev.md"
        assert link.input_path == "/state/jobs/nightly/inputs/in.json"
        assert job_links.link_for_receipt(db, created.receipt) == link
        assert job_links.all_links(db) == {created.attempt_id: link}
        assert job_links.links_by_receipt(db) == {created.receipt: link}
        assert job_links.run_outcomes(db) == {run.run_id: ("starting", None)}


def test_active_index_blocks_same_job_and_allows_different_jobs(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        first = store.create_run(db, job="alpha", source="manual", limit_minutes=10, created_at=NOW)
        second = store.create_run(db, job="beta", source="manual", limit_minutes=10, created_at=NOW)
        assert {run.run_id for run in store.active_runs(db)} == {first.run_id, second.run_id}
        with pytest.raises(store.JobBusyError):
            store.create_run(db, job="alpha", source="manual", limit_minutes=10, created_at=NOW + 1)

        assert store.claim_watcher(db, first.run_id, 123, NOW) is True
        assert (
            store.update_run_fenced(
                db,
                first.run_id,
                watcher_pid=123,
                watcher_started_at=NOW,
                fields={"state": "succeeded", "ended_at": NOW + 5},
            )
            is True
        )
        replacement = store.create_run(
            db, job="alpha", source="manual", limit_minutes=10, created_at=NOW + 10
        )
        assert replacement.run_id != first.run_id


def test_slot_index_collapses_duplicate_slot_events(tmp_path: Path) -> None:
    slot = NOW // 60
    with store.job_transaction(tmp_path, initialize=True) as db:
        first = store.record_slot_event(
            db,
            job="alpha",
            source="schedule",
            slot_minute=slot,
            state="missed",
            reason="superseded",
            limit_minutes=10,
            now=NOW,
        )
        duplicate = store.record_slot_event(
            db,
            job="alpha",
            source="schedule",
            slot_minute=slot,
            state="missed",
            reason="superseded again",
            limit_minutes=10,
            now=NOW + 60,
        )
        assert first is not None
        assert duplicate is None
        assert len(store.pending_run_alerts(db)) == 1
        store.mark_alert_emitted(db, first.run_id)
        assert store.pending_run_alerts(db) == []


def test_fenced_updates_reject_stale_watcher_and_disallowed_fields(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        run = store.create_run(db, job="alpha", source="manual", limit_minutes=10, created_at=NOW)
        assert store.claim_watcher(db, run.run_id, 100, NOW, expected=(None, None)) is True
        assert store.claim_watcher(db, run.run_id, 200, NOW + 1, expected=(None, None)) is False
        assert store.claim_watcher(db, run.run_id, 200, NOW + 1, expected=(100, NOW)) is True
        assert (
            store.update_run_fenced(
                db,
                run.run_id,
                watcher_pid=100,
                watcher_started_at=NOW,
                fields={"state": "running", "started_at": NOW + 2},
            )
            is False
        )
        assert (
            store.update_run_fenced(
                db,
                run.run_id,
                watcher_pid=200,
                watcher_started_at=NOW + 1,
                fields={"state": "running", "started_at": NOW + 2},
                allowed_states={"starting"},
            )
            is True
        )
        assert (
            store.update_run_fenced(
                db,
                run.run_id,
                watcher_pid=200,
                watcher_started_at=NOW + 1,
                fields={"warned_at": NOW + 3},
                allowed_states={"starting"},
            )
            is False
        )
        with pytest.raises(ValueError, match="unsupported"):
            store.update_run_fenced(
                db,
                run.run_id,
                watcher_pid=200,
                watcher_started_at=NOW + 1,
                fields={"watcher_pid": 999},
            )
        reloaded = store.get_run(db, run.run_id)
        assert reloaded is not None
        assert reloaded.state == "running"
        assert reloaded.watcher_pid == 200


def test_schedule_trigger_error_alert_state_and_files(tmp_path: Path) -> None:
    run_id = "c" * 32
    with store.job_transaction(tmp_path, initialize=True) as db:
        sched = store.ScheduleState("alpha", NOW // 60, NOW // 60 - 5, NOW // 60 - 10)
        store.save_schedule_state(db, sched)
        assert store.get_schedule_state(db, "alpha") == sched

        trig = store.TriggerState("alpha", NOW, "boom", NOW - 1)
        store.save_trigger_state(db, trig)
        assert store.get_trigger_state(db, "alpha") == trig

        store.create_run(
            db,
            job="alpha",
            source="trigger",
            limit_minutes=10,
            created_at=NOW,
            input_ids=("item-1", "item-2"),
            run_id=run_id,
        )
        store.record_handed_over_items(db, "alpha", run_id, ("item-1",), NOW)
        assert store.handed_over_items(db, "alpha", ("item-1", "item-2")) == {"item-1"}

        assert (
            store.record_error_alert(
                db, key="def:alpha:1", kind="definition", job="alpha", text="bad", created_at=NOW
            )
            is True
        )
        assert (
            store.record_error_alert(
                db, key="def:alpha:1", kind="definition", job="alpha", text="bad", created_at=NOW
            )
            is False
        )
        alerts = store.pending_error_alerts(db)
        assert [a.key for a in alerts] == ["def:alpha:1"]
        store.mark_error_alert_emitted(db, "def:alpha:1")
        assert store.pending_error_alerts(db) == []

    result_path = store.write_result_file(tmp_path, "alpha", run_id, "done\n")
    input_path = store.write_input_file(tmp_path, "alpha", run_id, [{"id": "item-1", "n": 1}])
    assert result_path.read_text(encoding="utf-8") == "done\n"
    assert json.loads(input_path.read_text(encoding="utf-8")) == [{"id": "item-1", "n": 1}]
    assert result_path == tmp_path.absolute() / "jobs" / "alpha" / "results" / f"{run_id}.md"

    with store.job_transaction(tmp_path, initialize=False) as db:
        assert store.claim_watcher(db, run_id, 55, NOW) and store.update_run_fenced(
            db,
            run_id,
            watcher_pid=55,
            watcher_started_at=NOW,
            fields={"state": "succeeded", "ended_at": NOW + 1, "result_path": str(result_path)},
        )
        assert store.latest_result_path(db, "alpha") == str(result_path)
        latest = store.latest_run(db, "alpha")
        assert latest is not None
        assert latest.input_ids == ("item-1", "item-2")

    symlink_root = tmp_path / "symstate"
    (symlink_root / "jobs").mkdir(parents=True)
    real_job_dir = tmp_path / "real-job"
    real_job_dir.mkdir()
    (symlink_root / "jobs" / "alpha").symlink_to(real_job_dir)
    with pytest.raises(ValueError, match="symlink"):
        store.write_result_file(symlink_root, "alpha", run_id, "nope\n")


def test_store_constraint_and_validation_edges(tmp_path: Path) -> None:
    slot = NOW // 60
    with store.job_transaction(tmp_path, initialize=True) as db:
        with pytest.raises(ValueError, match="invalid dispatch run ID"):
            store.create_run(
                db, job="alpha", source="manual", limit_minutes=5, created_at=NOW, run_id=""
            )

        active = store.create_run(
            db,
            job="alpha",
            source="schedule",
            slot_minute=slot,
            limit_minutes=10,
            created_at=NOW,
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.create_run(
                db,
                job="alpha",
                source="schedule",
                slot_minute=slot,
                limit_minutes=10,
                created_at=NOW + 1,
            )
        with pytest.raises(sqlite3.IntegrityError):
            store.create_run(
                db,
                job="alpha",
                source="bogus",
                limit_minutes=10,
                created_at=NOW + 1,
            )
        with pytest.raises(sqlite3.IntegrityError):
            store.create_run(
                db,
                job="alpha",
                source="manual",
                limit_minutes=10,
                created_at=NOW + 1,
                run_id=active.run_id,
            )

        with pytest.raises(sqlite3.IntegrityError):
            store.record_slot_event(
                db,
                job="beta",
                source="bogus",
                slot_minute=slot,
                state="missed",
                reason="r",
                limit_minutes=10,
                now=NOW,
            )
        with pytest.raises(sqlite3.IntegrityError):
            store.record_slot_event(
                db,
                job="beta",
                source="schedule",
                slot_minute=slot,
                state="missed",
                reason="r",
                limit_minutes=0,
                now=-1,
            )
        with pytest.raises(sqlite3.IntegrityError):
            store.record_error_alert(
                db, key="k1", kind="bogus", job="beta", text="bad", created_at=NOW
            )
        with pytest.raises(sqlite3.IntegrityError):
            store.record_error_alert(
                db, key="k2", kind="definition", job="beta", text="bad", created_at=0
            )
        with pytest.raises(sqlite3.IntegrityError):
            store.record_handed_over_items(db, "alpha", active.run_id, ("item-1",), 0)

        items = [f"item-{i}" for i in range(store.ITEM_CHUNK_SIZE + 55)]
        store.record_handed_over_items(
            db, "alpha", active.run_id, items[: store.ITEM_CHUNK_SIZE + 10], NOW
        )
        found = store.handed_over_items(db, "alpha", items)
        assert found == set(items[: store.ITEM_CHUNK_SIZE + 10])

        choose = lambda _prev: Choice("oak", "openai", "first")  # noqa: E731
        store.insert_job_attempt(
            db,
            run_id=active.run_id,
            job="alpha",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Run check.\n",
            try_number=1,
            choose=choose,
            now=NOW,
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.insert_job_attempt(
                db,
                run_id=active.run_id,
                job="alpha",
                project="widgets",
                level="mid",
                priority="normal",
                brief="Run check.\n",
                try_number=1,
                choose=choose,
                now=NOW,
            )
        with pytest.raises(ValueError, match="try_number"):
            store.insert_job_attempt(
                db,
                run_id=active.run_id,
                job="alpha",
                project="widgets",
                level="mid",
                priority="normal",
                brief="Run check.\n",
                try_number=3,
                choose=choose,
                now=NOW,
            )
        with pytest.raises(ValueError, match="belongs to job"):
            store.insert_job_attempt(
                db,
                run_id=active.run_id,
                job="beta",
                project="widgets",
                level="mid",
                priority="normal",
                brief="Run check.\n",
                try_number=2,
                choose=choose,
                now=NOW,
            )

        assert store.claim_watcher(db, active.run_id, 77, NOW) is True
        assert (
            store.update_run_fenced(
                db,
                active.run_id,
                watcher_pid=77,
                watcher_started_at=NOW,
                fields={"state": "failed", "ended_at": NOW + 1, "alert_emitted": True},
            )
            is True
        )
        reloaded = store.get_run(db, active.run_id)
        assert reloaded is not None
        assert reloaded.alert_emitted is True
        assert store.pending_run_alerts(db) == []
        with pytest.raises(ValueError, match="not active"):
            store.insert_job_attempt(
                db,
                run_id=active.run_id,
                job="alpha",
                project="widgets",
                level="mid",
                priority="normal",
                brief="Run check.\n",
                try_number=2,
                choose=choose,
                now=NOW,
            )


def test_store_validation_and_transaction_rollback(tmp_path: Path) -> None:
    slot = NOW // 60
    with store.job_transaction(tmp_path, initialize=True) as db:
        active = store.create_run(
            db, job="alpha", source="manual", limit_minutes=10, created_at=NOW
        )
        with pytest.raises(ValueError, match="skipped or missed"):
            store.record_slot_event(
                db,
                job="beta",
                source="schedule",
                slot_minute=slot,
                state="failed",
                reason="r",
                limit_minutes=10,
                now=NOW,
            )
        with pytest.raises(ValueError, match="positive integers"):
            store.claim_watcher(db, active.run_id, 0, NOW)
        with pytest.raises(ValueError, match="no fields"):
            store.update_run_fenced(
                db, active.run_id, watcher_pid=77, watcher_started_at=NOW, fields={}
            )
        with pytest.raises(ValueError, match="allowed_states"):
            store.update_run_fenced(
                db,
                active.run_id,
                watcher_pid=77,
                watcher_started_at=NOW,
                fields={"reason": "x"},
                allowed_states=(),
            )

    with (
        pytest.raises(RuntimeError, match="rollback"),
        store.job_transaction(tmp_path, initialize=False) as db,
    ):
        store.create_run(db, job="rolled-back", source="manual", limit_minutes=5, created_at=NOW)
        raise RuntimeError("rollback")
    with store.job_transaction(tmp_path, initialize=False, read_only=True) as db:
        assert store.latest_run(db, "rolled-back") is None


def test_trigger_item_failures_give_up_idempotency_and_clear_on_handover(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        r1 = store.create_run(
            db,
            job="watch",
            source="trigger",
            limit_minutes=5,
            created_at=NOW,
            state="failed",
            ended_at=NOW + 1,
            input_ids=("a", "b"),
        )
        r2 = store.create_run(
            db,
            job="watch",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 2,
            state="failed",
            ended_at=NOW + 3,
            input_ids=("b", "a", "c"),
        )
        r3 = store.create_run(
            db,
            job="watch",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 4,
            state="succeeded",
            ended_at=NOW + 5,
            input_ids=("c",),
        )
        with pytest.raises(ValueError, match="at least 1"):
            store.record_trigger_item_failures(db, "watch", ("a",), r1.run_id, NOW, limit=0)
        assert store.record_trigger_item_failures(db, "watch", (), r1.run_id, NOW) == []

        assert store.record_trigger_item_failures(db, "watch", ("a", "b"), r1.run_id, NOW + 1) == []
        # Repeating the same run_id is idempotent and does not give up early.
        assert store.record_trigger_item_failures(db, "watch", ("a", "b"), r1.run_id, NOW + 1) == []
        assert store.handed_over_items(db, "watch", ("a", "b")) == set()

        given_up = store.record_trigger_item_failures(
            db, "watch", ("b", "a", "c", "b"), r2.run_id, NOW + 3
        )
        assert given_up == ["b", "a"]
        assert store.handed_over_items(db, "watch", ("a", "b", "c")) == {"a", "b"}
        remaining_rows = db.execute(
            "SELECT item_id FROM job_trigger_item_failures WHERE job = 'watch'"
        ).fetchall()
        assert [str(r[0]) for r in remaining_rows] == ["c"]
        # Already handed-over items are excluded and do not re-enter failure tracking.
        assert store.record_trigger_item_failures(db, "watch", ("a", "b"), r3.run_id, NOW + 4) == []
        assert (
            db.execute(
                "SELECT item_id FROM job_trigger_item_failures "
                "WHERE job = 'watch' AND item_id IN ('a', 'b')"
            ).fetchall()
            == []
        )

        # Filing a result clears the failure count for "c".
        store.record_handed_over_items(db, "watch", r3.run_id, ("c",), NOW + 5)
        row = db.execute(
            "SELECT failures FROM job_trigger_item_failures WHERE job = 'watch' AND item_id = 'c'"
        ).fetchone()
        assert row is None

        # fail_unspawned_run records failures and appends give-up suffix on the 2nd failure.
        u1 = store.create_run(
            db,
            job="watch",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 10,
            input_ids=("x", "y"),
        )
        f1 = store.fail_unspawned_run(
            db, u1.run_id, ended_at=NOW + 11, reason="spawn boom", expected_watcher=(None, None)
        )
        assert f1 is not None and f1.reason == "spawn boom"
        assert store.handed_over_items(db, "watch", ("x", "y")) == set()

        u2 = store.create_run(
            db,
            job="watch",
            source="trigger",
            limit_minutes=5,
            created_at=NOW + 12,
            input_ids=("x", "y"),
        )
        f2 = store.fail_unspawned_run(
            db, u2.run_id, ended_at=NOW + 13, reason="spawn boom", expected_watcher=(None, None)
        )
        assert f2 is not None
        assert f2.reason == "spawn boom; gave up trigger items after 2 runs without a result: x, y"
        assert store.handed_over_items(db, "watch", ("x", "y")) == {"x", "y"}


def test_end_kind_constraint_and_summary_queries_omit_result_text(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        with pytest.raises(sqlite3.IntegrityError):
            store.create_run(
                db,
                job="alpha",
                source="manual",
                limit_minutes=5,
                created_at=NOW,
                state="forced",
                end_kind="invalid",
            )
        old = store.create_run(
            db,
            job="alpha",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
            state="succeeded",
            end_kind="forced_close",
            ended_at=NOW + 1,
        )
        db.execute(
            "UPDATE job_runs SET result_text = ?, result_path = ? WHERE run_id = ?",
            ("huge blob\n", "/synthetic/old.md", old.run_id),
        )
        latest = store.create_run(
            db,
            job="alpha",
            source="manual",
            limit_minutes=5,
            created_at=NOW + 2,
            state="finishing",
            end_kind="still_running",
        )
        db.execute(
            "UPDATE job_runs SET result_text = ?, result_path = ? WHERE run_id = ?",
            ("latest blob\n", "/synthetic/latest.md", latest.run_id),
        )
        other = store.create_run(
            db,
            job="beta",
            source="schedule",
            limit_minutes=5,
            created_at=NOW + 3,
            state="succeeded",
            ended_at=NOW + 4,
        )
        db.execute(
            "UPDATE job_runs SET result_text = ?, result_path = ? WHERE run_id = ?",
            ("beta blob\n", "/synthetic/beta.md", other.run_id),
        )

        by_job = store.latest_runs_by_job(db)
        assert by_job["alpha"].run_id == latest.run_id
        assert by_job["alpha"].result_text is None
        assert by_job["alpha"].result_path == "/synthetic/latest.md"
        assert by_job["alpha"].end_kind == "still_running"
        assert by_job["beta"].run_id == other.run_id
        assert by_job["beta"].result_text is None
        assert by_job["beta"].result_path == "/synthetic/beta.md"

        act = store.active_runs(db, include_result_text=False)
        assert len(act) == 1 and act[0].run_id == latest.run_id and act[0].result_text is None
        one_act = store.active_run(db, "alpha", include_result_text=False)
        assert one_act is not None and one_act.result_text is None
        listed = store.list_runs(db, job="alpha", include_result_text=False)
        assert [r.run_id for r in listed] == [latest.run_id, old.run_id]
        assert all(r.result_text is None for r in listed)
        assert listed[1].end_kind == "forced_close"
        full = store.get_run(db, old.run_id)
        assert full is not None and full.result_text == "huge blob\n"


def test_live_prior_attempt_checks_recent_and_leftover_end_kinds(tmp_path: Path) -> None:
    def _proc(started: int) -> Process:
        return Process(1, datetime.fromtimestamp(started, UTC), "python3")

    with store.job_transaction(tmp_path, initialize=True) as db:
        db.execute(attempt_members.LAUNCHES)
        db.execute(attempt_members.PROCESSES)
        db.execute(
            "CREATE TABLE attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        # Old leftover attempt beyond the recent-10 scan limit.
        leftover_run = store.create_run(
            db,
            job="alpha",
            source="manual",
            limit_minutes=5,
            created_at=NOW,
        )
        leftover_att = store.insert_job_attempt(
            db,
            run_id=leftover_run.run_id,
            job="alpha",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "anthropic", "first"),
            now=NOW,
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', end_kind='still_running', ended_at=? "
            "WHERE run_id=?",
            (NOW + 1, leftover_run.run_id),
        )
        db.execute(
            "INSERT INTO attempt_launches VALUES (?,?,?,?)",
            (leftover_att.attempt_id, "job-alpha", "pi", "a" * 32),
        )
        db.execute(
            "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
            (leftover_att.attempt_id, "pi", "owner", "b" * 32, 410, NOW),
        )
        # 10 newer clean attempts push leftover_att out of the recent-10 window.
        for idx in range(10):
            r = store.create_run(
                db,
                job="alpha",
                source="manual",
                limit_minutes=5,
                created_at=NOW + 10 + idx,
            )
            a = store.insert_job_attempt(
                db,
                run_id=r.run_id,
                job="alpha",
                project="widgets",
                level="mid",
                priority="normal",
                brief="Work.\n",
                try_number=1,
                choose=lambda _prev: Choice("oak", "anthropic", "first"),
                now=NOW + 10 + idx,
            )
            db.execute(
                "UPDATE job_runs SET state='succeeded', ended_at=? WHERE run_id=?",
                (NOW + 11 + idx, r.run_id),
            )
            db.execute(
                "INSERT INTO attempt_roots VALUES (?,?,?,?)",
                (a.attempt_id, "pi", 500 + idx, NOW + 10 + idx),
            )
            last_root_run, last_root_att = r, a

        assert store.has_prior_attempts(db, "alpha") is True
        assert store.has_prior_attempts(db, "never-ran") is False
        assert store.live_prior_attempt(db, "alpha", {410: _proc(NOW)}) == (
            leftover_run.run_id,
            leftover_att.attempt_id,
            (410,),
        )
        # Unpinned attempt_roots fallback works for recent attempts.
        assert store.live_prior_attempt(db, "alpha", {509: _proc(NOW + 19)}) == (
            last_root_run.run_id,
            last_root_att.attempt_id,
            (509,),
        )
        # Different start time (PID reuse) or empty table reports None.
        assert store.live_prior_attempt(db, "alpha", {410: _proc(NOW + 999)}) is None
        assert store.live_prior_attempt(db, "alpha", {}) is None

        # Unpinned attempt_sandbox_wrappers also block live prior starts.
        db.execute(
            "CREATE TABLE attempt_sandbox_wrappers ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, "
            "pid INTEGER NOT NULL, started_at INTEGER NOT NULL, "
            "PRIMARY KEY (attempt_id, role)) STRICT"
        )
        wrap_run = store.create_run(
            db, job="wrap-job", source="manual", limit_minutes=5, created_at=NOW + 30
        )
        wrap_att = store.insert_job_attempt(
            db,
            run_id=wrap_run.run_id,
            job="wrap-job",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Work.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "anthropic", "first"),
            now=NOW + 30,
        )
        db.execute(
            "UPDATE job_runs SET state='failed', end_kind='still_running', ended_at=? "
            "WHERE run_id=?",
            (NOW + 31, wrap_run.run_id),
        )
        db.execute(
            "INSERT INTO attempt_sandbox_wrappers VALUES (?,?,?,?)",
            (wrap_att.attempt_id, "sandbox", 620, NOW + 30),
        )
        assert store.live_prior_attempt(db, "wrap-job", {620: _proc(NOW + 30)}) == (
            wrap_run.run_id,
            wrap_att.attempt_id,
            (620,),
        )
        indexes = {
            str(row[0])
            for row in db.execute("SELECT name FROM sqlite_schema WHERE type='index'").fetchall()
        }
        assert "idx_job_run_attempts_job" in indexes
        assert "idx_job_runs_leftover" in indexes


def test_settled_runs_for_downstream_filters_deduplicates_and_orders(tmp_path: Path) -> None:
    with store.job_transaction(tmp_path, initialize=True) as db:
        assert (
            store.settled_runs_for_downstream(
                db, upstream_job="upstream", downstream_job="downstream"
            )
            == []
        )

        res_a = str(tmp_path / "res-a.md")
        res_c = str(tmp_path / "res-c.md")
        res_done = str(tmp_path / "res-done.md")

        # 1. Settled succeeded run with result_path (ended at NOW + 20).
        ok_run = store.create_run(
            db,
            job="upstream",
            source="trigger",
            limit_minutes=10,
            created_at=NOW,
            input_ids=["item-a"],
            item_key="item-a",
            project="widgets",
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=?, result_path=? WHERE run_id=?",
            (NOW + 20, res_a, ok_run.run_id),
        )
        store.record_handed_over_items(db, "upstream", ok_run.run_id, ["item-a"], NOW + 20)

        # 2. First-try failure without result: NOT settled yet (only in failures table).
        fail1_run = store.create_run(
            db,
            job="upstream",
            source="trigger",
            limit_minutes=10,
            created_at=NOW + 1,
            input_ids=["item-b"],
            item_key="item-b",
            project="widgets",
        )
        db.execute(
            "UPDATE job_runs SET state='failed', ended_at=? WHERE run_id=?",
            (NOW + 10, fail1_run.run_id),
        )
        assert (
            store.record_trigger_item_failures(
                db, "upstream", ["item-b"], fail1_run.run_id, NOW + 10, limit=2
            )
            == []
        )

        # 3. Second failure exhausts retries -> settled with result_path=None (ended at NOW + 30).
        fail2_run = store.create_run(
            db,
            job="upstream",
            source="trigger",
            limit_minutes=10,
            created_at=NOW + 15,
            input_ids=["item-b"],
            item_key="item-b",
            project="widgets",
        )
        db.execute(
            "UPDATE job_runs SET state='failed', ended_at=? WHERE run_id=?",
            (NOW + 30, fail2_run.run_id),
        )
        assert store.record_trigger_item_failures(
            db, "upstream", ["item-b"], fail2_run.run_id, NOW + 30, limit=2
        ) == ["item-b"]

        # 4. Shared upstream run handing over multiple items -> deduplicated to one entry (ended at NOW + 15).
        multi_run = store.create_run(
            db,
            job="upstream",
            source="trigger",
            limit_minutes=10,
            created_at=NOW + 2,
            input_ids=["item-c1", "item-c2"],
        )
        db.execute(
            "UPDATE job_runs SET state='forced', ended_at=?, result_path=? WHERE run_id=?",
            (NOW + 15, res_c, multi_run.run_id),
        )
        store.record_handed_over_items(
            db, "upstream", multi_run.run_id, ["item-c1", "item-c2"], NOW + 15
        )

        # 5. Skipped run is excluded even if referenced in job_trigger_items.
        skipped_run = store.create_run(
            db,
            job="upstream",
            source="trigger",
            limit_minutes=10,
            created_at=NOW + 3,
            state="skipped",
            ended_at=NOW + 5,
        )
        store.record_handed_over_items(db, "upstream", skipped_run.run_id, ["item-skip"], NOW + 5)

        # 6. Already-handed-over downstream run is excluded.
        done_run = store.create_run(
            db,
            job="upstream",
            source="trigger",
            limit_minutes=10,
            created_at=NOW + 4,
            input_ids=["item-done"],
            item_key="item-done",
            project="widgets",
        )
        db.execute(
            "UPDATE job_runs SET state='succeeded', ended_at=?, result_path=? WHERE run_id=?",
            (NOW + 12, res_done, done_run.run_id),
        )
        store.record_handed_over_items(db, "upstream", done_run.run_id, ["item-done"], NOW + 12)
        down_run = store.create_run(
            db,
            job="downstream",
            source="trigger",
            limit_minutes=10,
            created_at=NOW + 13,
            state="succeeded",
            ended_at=NOW + 14,
            input_ids=[done_run.run_id],
        )
        store.record_handed_over_items(
            db, "downstream", down_run.run_id, [done_run.run_id], NOW + 14
        )

        settled = store.settled_runs_for_downstream(
            db, upstream_job="upstream", downstream_job="downstream"
        )
        assert settled == [
            store.SettledUpstreamRun(
                run_id=multi_run.run_id,
                item_key="",
                project=None,
                result_path=res_c,
                ended_at=NOW + 15,
            ),
            store.SettledUpstreamRun(
                run_id=ok_run.run_id,
                item_key="item-a",
                project="widgets",
                result_path=res_a,
                ended_at=NOW + 20,
            ),
            store.SettledUpstreamRun(
                run_id=fail2_run.run_id,
                item_key="item-b",
                project="widgets",
                result_path=None,
                ended_at=NOW + 30,
            ),
        ]
