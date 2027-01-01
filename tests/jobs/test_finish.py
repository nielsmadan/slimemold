from pathlib import Path

import pytest

from fixtures.dispatch_fixture import Worker, ready_worker
from slimemold.jobs import finish, store
from slimemold.spores import (
    attempt_exit,
    attempt_finish,
    attempt_members,
    attempt_readiness,
    attempt_shutdown,
    dispatch,
    retirement_record,
)
from slimemold.spores.dispatch import Choice

NOW = 1_785_000_000


def _job_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    harness: str = "pi",
    state: str = "running",
    input_ids: tuple[str, ...] | None = None,
) -> tuple[Worker, store.JobRun]:
    directory = tmp_path / "clock"
    with store.job_transaction(directory, initialize=True) as db:
        run = store.create_run(
            db,
            job="nightly",
            source="trigger" if input_ids else "manual",
            limit_minutes=30,
            created_at=NOW,
            state=state,
            input_ids=input_ids,
        )
        created = store.insert_job_attempt(
            db,
            run_id=run.run_id,
            job="nightly",
            project="widgets",
            level="mid",
            priority="normal",
            brief="Run check.\n",
            try_number=1,
            choose=lambda _prev: Choice("oak", "openai", "first"),
            now=NOW,
        )
    worker = Worker(
        directory,
        harness,
        monkeypatch,
        existing=(created.receipt, created.attempt_id),
    )
    ready_worker(worker, monkeypatch)
    return worker, run


def test_finish_job_succeeds_and_is_visible_to_shutdown_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, run = _job_worker(tmp_path, monkeypatch, input_ids=("item-1", "item-2"))
    result_file = tmp_path / "result.md"
    result_file.write_text("all good\r\n", encoding="utf-8")

    result = finish.finish_job(worker.directory, result_file, call=worker.call, now=NOW + 10)

    assert result.run_id == run.run_id
    assert result.job == "nightly"
    assert result.outcome == "succeeded"
    assert not (worker.directory / "jobs").exists()

    with dispatch.transaction(worker.directory, initialize=False, read_only=True) as db:
        updated = store.get_run(db, run.run_id)
        assert updated is not None
        assert updated.state == "finishing"
        assert updated.finish_outcome == "succeeded"
        assert updated.result_text == "all good\n"
        assert updated.result_path is None
        assert store.handed_over_items(db, "nightly", ("item-1", "item-2")) == {
            "item-1",
            "item-2",
        }
        assert db.execute("SELECT finish_receipt, accepted FROM attempt_shutdowns").fetchall() == [
            (result.receipt, 0)
        ]
        assert dispatch.table_exists(db, "attempt_exits")
        launch = attempt_members.stored(db, worker.attempt)
        assert launch is not None
        owner_pin = next(p for p in launch.processes if p.part == "owner")
        waiting = attempt_shutdown.pending(db, owner_pin.pid, owner_pin.started_at)
        assert [item.receipt for item in waiting] == [result.receipt]


def test_finish_job_failed_hands_over_trigger_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, run = _job_worker(tmp_path, monkeypatch, state="starting", input_ids=("item-9",))
    result_file = tmp_path / "result.md"
    result_file.write_text("hit a snag\n", encoding="utf-8")

    result = finish.finish_job(
        worker.directory, result_file, failed=True, call=worker.call, now=NOW + 5
    )

    assert result.outcome == "failed"
    with dispatch.transaction(worker.directory, initialize=False, read_only=True) as db:
        updated = store.get_run(db, run.run_id)
        assert updated is not None
        assert updated.state == "finishing"
        assert updated.finish_outcome == "failed"
        assert updated.result_text == "hit a snag\n"
        assert store.handed_over_items(db, "nightly", ("item-9",)) == {"item-9"}
        report = db.execute(
            "SELECT report FROM attempt_finishes WHERE attempt_id=?", (worker.attempt,)
        ).fetchone()
        assert report is not None
        assert '"outcome": "job_failed"' in report[0]


def test_finish_job_idempotent_retry_restores_shutdown_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, _ = _job_worker(tmp_path, monkeypatch)
    result_file = tmp_path / "result.md"
    result_file.write_text("done\n", encoding="utf-8")

    first = finish.finish_job(worker.directory, result_file, call=worker.call, now=NOW + 1)
    with dispatch.transaction(worker.directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_shutdowns WHERE finish_receipt=?", (first.receipt,))

    second = finish.finish_job(worker.directory, result_file, call=worker.call, now=NOW + 2)
    assert second == first
    with dispatch.transaction(worker.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT finish_receipt FROM attempt_shutdowns WHERE finish_receipt=?",
            (first.receipt,),
        ).fetchall() == [(first.receipt,)]

    with pytest.raises(ValueError, match="different finish report"):
        finish.finish_job(worker.directory, result_file, failed=True, call=worker.call)

    other_file = tmp_path / "other.md"
    other_file.write_text("changed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="different result"):
        finish.finish_job(worker.directory, other_file, call=worker.call)


def test_finish_job_rejects_non_job_bad_caller_and_non_active_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    regular = Worker(tmp_path / "regular", "pi", monkeypatch)
    ready_worker(regular, monkeypatch)
    result_file = tmp_path / "result.md"
    result_file.write_text("done\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a job attempt"):
        finish.finish_job(regular.directory, result_file, call=regular.call)

    worker, run = _job_worker(tmp_path / "forced", monkeypatch)
    with store.job_transaction(worker.directory, initialize=False) as db:
        assert store.claim_watcher(db, run.run_id, 55, NOW)
        assert store.update_run_fenced(
            db,
            run.run_id,
            watcher_pid=55,
            watcher_started_at=NOW,
            fields={"state": "forced", "ended_at": NOW + 20, "reason": "limit"},
        )
    with pytest.raises(ValueError, match="not active"):
        finish.finish_job(worker.directory, result_file, call=worker.call)

    retired_worker, _ = _job_worker(tmp_path / "retired", monkeypatch)
    with dispatch.transaction(retired_worker.directory, initialize=False) as db:
        db.execute(retirement_record.SCHEMA.format(table=retirement_record.TABLES["pi"]))
        db.execute(
            "INSERT INTO attempt_pi_retirements(attempt_id, receipt, session, requested_at) "
            "VALUES (?,?,?,?)",
            (retired_worker.attempt, "1" * 32, retired_worker.sid, NOW),
        )
    with pytest.raises(ValueError, match="retirement"):
        finish.finish_job(retired_worker.directory, result_file, call=retired_worker.call)

    monkeypatch.setattr(attempt_finish, "processes", dict)
    with pytest.raises(ValueError, match="incomplete caller ancestry"):
        finish.finish_job(worker.directory, result_file, call=worker.call)


def test_finish_job_validates_result_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker, _ = _job_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(attempt_readiness, "processes", lambda **_: worker.table)
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: worker.table)

    missing = tmp_path / "missing.md"
    with pytest.raises(ValueError, match="does not exist"):
        finish.finish_job(worker.directory, missing, call=worker.call)

    target = tmp_path / "target.md"
    target.write_text("ok\n", encoding="utf-8")
    link = tmp_path / "link.md"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        finish.finish_job(worker.directory, link, call=worker.call)

    empty = tmp_path / "empty.md"
    empty.write_text("   \n\t ", encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty"):
        finish.finish_job(worker.directory, empty, call=worker.call)

    nul = tmp_path / "nul.md"
    nul.write_bytes(b"hello\x00world")
    with pytest.raises(ValueError, match="non-empty"):
        finish.finish_job(worker.directory, nul, call=worker.call)

    bad_utf8 = tmp_path / "bad.md"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(ValueError, match="UTF-8"):
        finish.finish_job(worker.directory, bad_utf8, call=worker.call)

    oversized = tmp_path / "big.md"
    oversized.write_bytes(b"a" * (finish.MAX_RESULT_BYTES + 1))
    with pytest.raises(ValueError, match="size limit"):
        finish.finish_job(worker.directory, oversized, call=worker.call)

    # Non-ELOOP OSError (directory path) raises a readable error.
    with pytest.raises(ValueError, match="cannot read result file"):
        finish.read_result(tmp_path)


def test_finish_job_rejects_prior_receipt_when_terminal_and_job_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, run = _job_worker(tmp_path / "done", monkeypatch)
    result_file = tmp_path / "result.md"
    result_file.write_text("done\n", encoding="utf-8")
    finish.finish_job(worker.directory, result_file, call=worker.call, now=NOW + 1)
    with store.job_transaction(worker.directory, initialize=False) as db:
        assert store.claim_watcher(db, run.run_id, 55, NOW)
        assert store.update_run_fenced(
            db,
            run.run_id,
            watcher_pid=55,
            watcher_started_at=NOW,
            fields={"state": "succeeded", "ended_at": NOW + 2},
        )
    with pytest.raises(ValueError, match="no longer active"):
        finish.finish_job(worker.directory, result_file, call=worker.call, now=NOW + 3)

    mismatch_worker, mismatch_run = _job_worker(tmp_path / "mismatch", monkeypatch)
    with dispatch.transaction(mismatch_worker.directory, initialize=False) as db:
        db.execute("UPDATE job_run_attempts SET job='other' WHERE run_id=?", (mismatch_run.run_id,))
    with pytest.raises(ValueError, match="belongs to"):
        finish.finish_job(mismatch_worker.directory, result_file, call=mismatch_worker.call)
