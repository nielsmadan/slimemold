from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dispatch_fixture import STAMP, Worker, finish_worker
from slimemold import attempt_exit, attempt_shutdown
from slimemold.attempt_exit import ExitCheck, verify_exit
from slimemold.attempt_shutdown import accept_shutdown, request_shutdown
from slimemold.self_exit import Process


@pytest.fixture
def receipt(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> str:
    result = finish_worker(worker, monkeypatch)
    monkeypatch.setattr(attempt_shutdown, "processes", lambda: worker.table)
    return result


def test_only_finished_tasks_can_queue_shutdown(worker: Worker) -> None:
    with pytest.raises(ValueError, match="unknown dispatch finish receipt"):
        request_shutdown(worker.directory, worker.attempt)
    assert accept_shutdown(worker.directory, lambda: worker.sid, pytest.fail) is None


def test_lost_replies_and_concurrent_controllers(worker: Worker, receipt: str) -> None:
    directory = worker.directory
    queued: list[str] = []
    assert accept_shutdown(directory, lambda: worker.sid, pytest.fail) is None
    with ThreadPoolExecutor(2) as pool:
        states = list(pool.map(lambda _: request_shutdown(directory, receipt), range(2)))
    assert states == ["requested", "requested"]
    observed = Barrier(2, timeout=5)

    def session() -> str:
        observed.wait()
        return worker.sid

    with pytest.MonkeyPatch.context() as m:
        m.setattr(attempt_shutdown, "getpid", lambda: 10)
        with ThreadPoolExecutor(2) as pool:
            replies = list(
                pool.map(lambda _: accept_shutdown(directory, session, queued.append), range(2))
            )
        if replies == [None, None]:
            assert queued == []
            assert accept_shutdown(directory, lambda: worker.sid, queued.append) == receipt
        else:
            assert replies.count(receipt) == replies.count(None) == 1
        assert queued == [receipt]
        assert accept_shutdown(directory, lambda: worker.sid, pytest.fail) is None
    assert request_shutdown(directory, receipt) == "accepted"
    if worker.harness == "codex":
        del worker.table[20]
        assert request_shutdown(directory, receipt) == "accepted"
    for pid in (10, 11, 21):
        worker.table.pop(pid, None)
    assert request_shutdown(directory, receipt) == "exited"
    assert request_shutdown(directory, receipt) == "exited"


def test_ambiguous_callback_retries_only_the_same_receipt(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    calls: list[str] = []

    def lost(key: str) -> None:
        calls.append(key)
        raise TimeoutError("reply lost")

    with pytest.raises(TimeoutError, match="reply lost"):
        accept_shutdown(worker.directory, lambda: worker.sid, lost)
    assert request_shutdown(worker.directory, receipt) == "requested"
    assert accept_shutdown(worker.directory, lambda: worker.sid, calls.append) == receipt
    assert calls == [receipt, receipt]


def test_wrong_owner_or_changed_session_cannot_accept(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"
    for pid in (worker.native if worker.harness == "codex" else 11, 20, 21, 30):
        monkeypatch.setattr(attempt_shutdown, "getpid", Mock(return_value=pid))
        assert accept_shutdown(worker.directory, lambda: worker.sid, pytest.fail) is None
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    for sid in (None, str(uuid4())):
        assert accept_shutdown(worker.directory, Mock(return_value=sid), pytest.fail) is None
    assert request_shutdown(worker.directory, receipt) == "requested"


def test_reused_or_missing_member_cannot_receive_a_new_close(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    for pid in {"pi": [10], "claude": [10, 11], "codex": [10, 11, 20, 21]}[worker.harness]:
        original = worker.table.pop(pid)
        assert accept_shutdown(worker.directory, lambda: worker.sid, pytest.fail) is None
        worker.table[pid] = replace(original, start=STAMP + timedelta(seconds=1))
        assert accept_shutdown(worker.directory, lambda: worker.sid, pytest.fail) is None
        if original.parent != 1:
            worker.table[pid] = replace(original, parent=1)
            assert accept_shutdown(worker.directory, lambda: worker.sid, pytest.fail) is None
        worker.table[pid] = original
    close = Mock()
    assert accept_shutdown(worker.directory, lambda: worker.sid, close) == receipt
    close.assert_called_once_with(receipt)


def test_two_finished_neighbors_only_consume_their_own_request(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Worker(worker.directory, "pi", monkeypatch, task="neighbor", first_process=(30, STAMP))
    second = finish_worker(other, monkeypatch)
    table = worker.table | other.table
    monkeypatch.setattr(attempt_exit, "processes", lambda: table)
    monkeypatch.setattr(attempt_shutdown, "processes", lambda: table)
    assert request_shutdown(worker.directory, receipt) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 30)
    assert accept_shutdown(worker.directory, lambda: other.sid, pytest.fail) is None
    assert request_shutdown(worker.directory, second) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    close = Mock()
    assert accept_shutdown(worker.directory, lambda: worker.sid, close) == receipt
    close.assert_called_once_with(receipt)
    assert request_shutdown(worker.directory, second) == "requested"


def test_exit_observed_while_request_is_being_saved(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"

    original = dict(worker.table)

    def overlap(directory: Path, key: str) -> ExitCheck:
        live = verify_exit(directory, key)
        for pin in live.remaining:
            del worker.table[pin.pid]
        assert verify_exit(directory, key).exited
        return live

    monkeypatch.setattr(attempt_shutdown, "verify_exit", overlap)
    assert request_shutdown(worker.directory, receipt) == "exited"
    worker.table.update(original)
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    assert accept_shutdown(worker.directory, lambda: worker.sid, pytest.fail) is None


@pytest.mark.parametrize("changed_on", [1, 2])
def test_native_session_changes_during_process_observation(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch, changed_on: int
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    active = worker.sid
    reads = 0

    def snapshot() -> dict[int, Process]:
        nonlocal active, reads
        reads += 1
        if reads == changed_on:
            active = str(uuid4())
        return worker.table

    monkeypatch.setattr(attempt_shutdown, "processes", snapshot)
    assert accept_shutdown(worker.directory, lambda: active, pytest.fail) is None


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_terminal_exit_during_native_session_lookup(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)

    def session() -> str:
        del worker.table[21]
        return worker.sid

    monkeypatch.setattr(attempt_shutdown, "processes", lambda: dict(worker.table))
    assert accept_shutdown(worker.directory, session, pytest.fail) is None
    assert request_shutdown(worker.directory, receipt) == "requested"


def test_reused_owner_pid_can_accept_its_new_attempt_only(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"
    successor = Worker(
        worker.directory,
        "pi",
        monkeypatch,
        task="next",
        first_process=(10, STAMP + timedelta(seconds=1)),
    )
    second = finish_worker(successor, monkeypatch)
    assert request_shutdown(worker.directory, second) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    monkeypatch.setattr(attempt_shutdown, "processes", lambda: successor.table)
    assert accept_shutdown(worker.directory, lambda: worker.sid, pytest.fail) is None
    close = Mock()
    assert accept_shutdown(worker.directory, lambda: successor.sid, close) == second
    close.assert_called_once_with(second)
    assert request_shutdown(worker.directory, receipt) == "exited"
