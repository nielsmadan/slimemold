from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, finish_worker, request_shutdown
from slimemold.runtime.leftover_sessions import Generation
from slimemold.spores import attempt_exit, attempt_shutdown
from slimemold.spores.attempt_exit import ExitCheck, verify_exit
from slimemold.spores.attempt_shutdown import accept_pinned_shutdown


@pytest.fixture
def receipt(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> str:
    return finish_worker(worker, monkeypatch)


OWNER = Generation(10, int(STAMP.timestamp()))


def accept(
    directory: Path,
    session: Callable[[], str | None],
    close: Callable[[str], None],
    owner: Generation = OWNER,
) -> str | None:
    return accept_pinned_shutdown(
        directory,
        lambda request: session() == request.session,
        lambda request: close(request.receipt),
        owner=owner,
    )


def test_only_finished_tasks_can_queue_shutdown(worker: Worker) -> None:
    with pytest.raises(ValueError, match="unknown dispatch finish receipt"):
        request_shutdown(worker.directory, worker.attempt)
    assert accept(worker.directory, lambda: worker.sid, pytest.fail) is None


def test_lost_replies_and_concurrent_controllers(worker: Worker, receipt: str) -> None:
    directory = worker.directory
    queued: list[str] = []
    assert accept(directory, lambda: worker.sid, pytest.fail) is None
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
            replies = list(pool.map(lambda _: accept(directory, session, queued.append), range(2)))
        if replies == [None, None]:
            assert queued == []
            assert accept(directory, lambda: worker.sid, queued.append) == receipt
        else:
            assert replies.count(receipt) == replies.count(None) == 1
        assert queued == [receipt]
        assert accept(directory, lambda: worker.sid, pytest.fail) is None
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
        accept(worker.directory, lambda: worker.sid, lost)
    assert request_shutdown(worker.directory, receipt) == "requested"
    assert accept(worker.directory, lambda: worker.sid, calls.append) == receipt
    assert calls == [receipt, receipt]


def test_wrong_owner_or_changed_session_cannot_accept(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert request_shutdown(worker.directory, receipt) == "requested"
    for pid in (worker.native if worker.harness == "codex" else 11, 20, 21, 30):
        monkeypatch.setattr(attempt_shutdown, "getpid", Mock(return_value=pid))
        assert accept(worker.directory, lambda: worker.sid, pytest.fail) is None
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    for sid in (None, str(uuid4())):
        assert accept(worker.directory, Mock(return_value=sid), pytest.fail) is None
    assert request_shutdown(worker.directory, receipt) == "requested"


def test_two_finished_neighbors_only_consume_their_own_request(
    worker: Worker, receipt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Worker(worker.directory, "pi", monkeypatch, task="neighbor", first_process=(30, STAMP))
    second = finish_worker(other, monkeypatch)
    table = worker.table | other.table
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: table)
    assert request_shutdown(worker.directory, receipt) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 30)
    neighbor = Generation(30, OWNER.started_at)
    assert accept(worker.directory, lambda: other.sid, pytest.fail, neighbor) is None
    assert request_shutdown(worker.directory, second) == "requested"
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: 10)
    close = Mock()
    assert accept(worker.directory, lambda: worker.sid, close) == receipt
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
    assert accept(worker.directory, lambda: worker.sid, pytest.fail) is None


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
    owner = Generation(10, OWNER.started_at + 1)
    assert accept(worker.directory, lambda: worker.sid, pytest.fail, owner) is None
    close = Mock()
    assert accept(worker.directory, lambda: successor.sid, close, owner) == second
    close.assert_called_once_with(second)
    assert request_shutdown(worker.directory, receipt) == "exited"
