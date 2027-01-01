import os
import time
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, finish_worker, request_shutdown
from slimemold.runtime.self_exit import Process
from slimemold.spores import attempt_exit
from slimemold.spores.attempt_exit import ExitCheck, verify_exit
from slimemold.spores.dispatch import transaction
from slimemold.spores.spore_list import list_dispatches


@pytest.fixture
def receipt(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> str:
    return finish_worker(worker, monkeypatch)


def test_one_exit_preserves_the_other_finished_workers_pins(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Worker(worker.directory, "pi", monkeypatch, task="other", first_process=(30, STAMP))
    other_receipt = finish_worker(other, monkeypatch)
    assert verify_exit(worker.directory, receipt).exited
    live = verify_exit(worker.directory, other_receipt)
    assert live.finish_receipt == other_receipt
    assert [pin.pid for pin in live.remaining] == [30]
    assert verify_exit(worker.directory, receipt).exited


def test_close_records_the_first_verified_exit_in_spore_list(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"
    assert list_dispatches(worker.directory)["dispatches"][0]["exited_at"] is None
    worker.table = {os.getpid(): worker.table[os.getpid()]}
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000)
    assert request_shutdown(worker.directory, receipt) == "exited"
    monkeypatch.setattr(time, "time", lambda: 1_800_000_100)
    assert request_shutdown(worker.directory, receipt) == "exited"
    assert list_dispatches(worker.directory)["dispatches"][0]["exited_at"] == 1_800_000_000


def test_a_receipt_written_by_an_older_version_keeps_its_unknown_time(
    worker: Worker, receipt: str
) -> None:
    with transaction(worker.directory, initialize=False) as db:
        db.execute(attempt_exit.SCHEMA)
        db.execute("INSERT INTO attempt_exits VALUES (?)", (receipt,))
    assert request_shutdown(worker.directory, receipt) == "exited"
    assert list_dispatches(worker.directory)["dispatches"][0]["exited_at"] is None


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
    origins = {"pi": {10}, "claude": {10, 11}, "codex": {10, 11, 20, 21}}[worker.harness]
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

    def unavailable(*, timeout: float = 3.0) -> dict[int, Process]:
        raise OSError("process table unavailable")

    monkeypatch.setattr(attempt_exit, "processes", unavailable)
    assert verify_exit(worker.directory, receipt) == verified


@pytest.mark.parametrize("error", [False, True])
def test_failed_observation_can_be_retried(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch, error: bool
) -> None:
    def unavailable(*, timeout: float = 3.0) -> dict[int, Process]:
        if error:
            raise OSError("process table unavailable")
        return {1: worker.table[1]}

    monkeypatch.setattr(attempt_exit, "processes", unavailable)
    with pytest.raises((ValueError, OSError), match=r"incomplete process|table unavailable"):
        verify_exit(worker.directory, receipt)
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: worker.table)
    assert not verify_exit(worker.directory, receipt).exited


@pytest.mark.parametrize("stale_live", [False, True])
def test_an_overlapping_observation_recovers_the_committed_exit(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch, stale_live: bool
) -> None:
    gone = {os.getpid(): worker.table[os.getpid()]}

    def overlap(*, timeout: float = 3.0) -> dict[int, Process]:
        monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: gone)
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
