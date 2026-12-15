import os
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from dispatch_fixture import STAMP, Worker
from slimemold import attempt_exit, attempt_finish
from slimemold.attempt_exit import ExitCheck, verify_exit
from slimemold.attempt_finish import Completion, Dropped, FinishReport, finish_attempt
from slimemold.dispatch import transaction
from slimemold.self_exit import Process


def finish(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    monkeypatch.setattr(attempt_exit, "processes", lambda: worker.table)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    report = FinishReport("dropped", "Withdrawn", {"decision": "fixture decision"})
    return finish_attempt(
        worker.directory,
        report,
        worker.call,
        lambda task: Completion(task, Dropped(task.lead, "fixture decision")),
    )


@pytest.fixture
def receipt(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> str:
    return finish(worker, monkeypatch)


def test_one_exit_preserves_the_other_finished_workers_pins(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Worker(worker.directory, "pi", monkeypatch, task="other", first_pid=30)
    other_receipt = finish(other, monkeypatch)
    assert verify_exit(worker.directory, receipt).exited
    live = verify_exit(worker.directory, other_receipt)
    assert live.finish_receipt == other_receipt
    assert [pin.pid for pin in live.remaining] == [30]
    assert verify_exit(worker.directory, receipt).exited


def test_exit_requires_the_attempts_finish_receipt(worker: Worker) -> None:
    with pytest.raises(ValueError, match="unknown dispatch finish receipt"):
        verify_exit(worker.directory, worker.attempt)


def test_another_receipt_cannot_verify_this_exit(worker: Worker, receipt: str) -> None:
    with pytest.raises(ValueError, match="unknown dispatch finish receipt"):
        verify_exit(worker.directory, uuid4().hex)
    assert verify_exit(worker.directory, receipt).finish_receipt == receipt


def test_each_original_generation_keeps_the_attempt_pending(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    origins = {10} if worker.harness == "pi" else {10, 11, 20, 21}
    first = verify_exit(worker.directory, receipt)
    assert not first.exited
    assert {pin.pid for pin in first.remaining} == origins
    for survivor in origins:
        for pid in origins:
            worker.table[pid] = replace(
                worker.table[pid], start=STAMP if pid == survivor else STAMP + timedelta(seconds=1)
            )
        pending = verify_exit(worker.directory, receipt)
        assert not pending.exited
        assert [(pin.pid, pin.started_at) for pin in pending.remaining] == [
            (survivor, int(STAMP.timestamp()))
        ]
    for pid in origins:
        worker.table[pid] = replace(worker.table[pid], start=STAMP + timedelta(seconds=1))
    verified = verify_exit(worker.directory, receipt)
    assert verified == ExitCheck(receipt, ())
    assert verified.exited

    def unavailable() -> dict[int, Process]:
        raise OSError("process table unavailable")

    monkeypatch.setattr(attempt_exit, "processes", unavailable)
    assert verify_exit(worker.directory, receipt) == verified


@pytest.mark.parametrize("error", [False, True])
def test_failed_observation_can_be_retried(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch, error: bool
) -> None:
    def unavailable() -> dict[int, Process]:
        if error:
            raise OSError("process table unavailable")
        return {1: worker.table[1]}

    monkeypatch.setattr(attempt_exit, "processes", unavailable)
    with pytest.raises((ValueError, OSError), match=r"incomplete process|table unavailable"):
        verify_exit(worker.directory, receipt)
    monkeypatch.setattr(attempt_exit, "processes", lambda: worker.table)
    assert not verify_exit(worker.directory, receipt).exited


@pytest.mark.parametrize("stale_live", [False, True])
def test_an_overlapping_observation_recovers_the_committed_exit(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch, stale_live: bool
) -> None:
    gone = {os.getpid(): worker.table[os.getpid()]}

    def overlap() -> dict[int, Process]:
        monkeypatch.setattr(attempt_exit, "processes", lambda: gone)
        assert verify_exit(worker.directory, receipt).exited
        return worker.table if stale_live else gone

    monkeypatch.setattr(attempt_exit, "processes", overlap)
    assert verify_exit(worker.directory, receipt) == ExitCheck(receipt, ())
    with transaction(worker.directory, initialize=False) as db:
        assert db.execute("SELECT finish_receipt FROM attempt_exits").fetchall() == [(receipt,)]


def test_missing_pin_cannot_be_evidence_of_exit(worker: Worker, receipt: str) -> None:
    with transaction(worker.directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_processes WHERE attempt_id=? AND pid=10", (worker.attempt,))
    with pytest.raises(ValueError, match="incomplete or duplicate launch members"):
        verify_exit(worker.directory, receipt)
