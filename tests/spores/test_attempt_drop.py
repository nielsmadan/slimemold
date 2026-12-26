import json
import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

import pytest

from fixtures.dispatch_fixture import Worker, finish_worker
from runtime.test_self_exit import NOW, store
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.runtime.self_exit import Process
from slimemold.spores import attempt_drop, attempt_finish
from slimemold.spores.attempt_drop import observe_drop, record_drop
from slimemold.spores.attempt_finish import Completion, Dropped, FinishReport, Task, finish_attempt
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction

LEAD = "lead"
OTHER = "other-lead"
REASON = "The upstream change made this task unnecessary."


@dataclass(frozen=True)
class LeadSession:
    directory: Path
    bindings: Path
    table: dict[int, Process]
    other_pid: int


@pytest.fixture
def lead_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LeadSession:
    tool = os.getpid()
    leader, other = tool + 10, tool + 11
    table = {
        1: Process(0, NOW, "init"),
        leader: Process(1, NOW, "pi"),
        other: Process(1, NOW, "pi"),
        tool: Process(leader, NOW, "slimemold"),
    }
    bindings = store(
        tmp_path / BINDINGS_FILE,
        (LEAD, "pi", "lead-session", leader, leader, NOW.isoformat(), "live"),
        (OTHER, "pi", "other-session", other, other, NOW.isoformat(), "live"),
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(_cmd_common, "processes", lambda: table)
    return LeadSession(tmp_path / "slimemold" / "clock", bindings, table, other)


def make_task(directory: Path, task: str = "work", lead: str = LEAD) -> Task:
    request = Request("project", task, lead, "profile", "Fixture")
    receipt = record_request(directory, request)
    return Task(begin_attempt(directory, receipt).id, request.project, task, lead)


def drop_command(attempt: str, reason: str = REASON) -> list[str]:
    return ["spore", "drop", attempt, "--reason", reason]


def drop(task: Task, capsys: pytest.CaptureFixture[str]) -> str:
    assert cli.main(drop_command(task.attempt_id)) == 0
    response = json.loads(capsys.readouterr().out)
    decision = response["decision"]
    assert isinstance(decision, str)
    assert response == {"attempt": task.attempt_id, "decision": decision}
    return decision


def test_the_bound_dispatcher_recovers_the_same_drop_decision(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    assert observe_drop(directory, task) is None
    decision = drop(task, capsys)
    assert observe_drop(directory, task) == Completion(task, Dropped(LEAD, decision))
    assert drop(task, capsys) == decision


@pytest.mark.parametrize("recorded", [False, True])
def test_a_lead_can_drop_or_retry_after_rebinding(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str], recorded: bool
) -> None:
    task = make_task(lead_session.directory)
    prior = drop(task, capsys) if recorded else None
    tool = os.getpid()
    replacement, start = tool + 12, NOW.replace(day=2)
    del lead_session.table[lead_session.table[tool].parent]
    lead_session.table[replacement] = Process(1, start, "pi")
    lead_session.table[tool] = Process(replacement, start, "slimemold")
    with closing(sqlite3.connect(lead_session.bindings)) as db, db:
        db.execute(
            "UPDATE bindings SET session_id=?, pid=?, app_server_pid=?, process_started_at=? WHERE agent=?",
            ("replacement", replacement, replacement, start.isoformat(), LEAD),
        )

    decision = drop(task, capsys)
    if prior is not None:
        assert decision == prior
    assert observe_drop(lead_session.directory, task) == Completion(task, Dropped(LEAD, decision))


def test_a_conflicting_reason_does_not_replace_the_decision(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    decision = drop(task, capsys)
    assert cli.main(drop_command(task.attempt_id, "Different reason.")) == 1
    assert "already has a different drop decision" in capsys.readouterr().err
    assert observe_drop(directory, task) == Completion(task, Dropped(LEAD, decision))
    assert drop(task, capsys) == decision


@pytest.mark.parametrize("prior", [False, True])
def test_another_bound_lead_cannot_create_or_recover_the_decision(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str], prior: bool
) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    decision = drop(task, capsys) if prior else None
    tool = os.getpid()
    lead_session.table[tool] = replace(lead_session.table[tool], parent=lead_session.other_pid)

    assert cli.main(drop_command(task.attempt_id)) == 1
    assert "only the dispatching lead can drop this attempt" in capsys.readouterr().err
    expected = None if decision is None else Completion(task, Dropped(LEAD, decision))
    assert observe_drop(directory, task) == expected

    other = make_task(directory, task="other-work", lead=OTHER)
    other_decision = drop(other, capsys)
    assert observe_drop(directory, other) == Completion(other, Dropped(OTHER, other_decision))


def test_an_unbound_caller_cannot_drop_an_attempt(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str]
) -> None:
    task = make_task(lead_session.directory)
    tool = os.getpid()
    lead_session.table[tool] = replace(lead_session.table[tool], parent=1)

    assert cli.main(drop_command(task.attempt_id)) == 1
    assert "no fleet agent's session is calling" in capsys.readouterr().err
    assert observe_drop(lead_session.directory, task) is None


def test_an_observer_requires_the_exact_attempt_and_task(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    decision = drop(task, capsys)
    other = make_task(directory, task="other-work")
    for different in (
        replace(task, attempt_id=other.attempt_id),
        replace(task, project="other"),
        replace(task, task=other.task),
        replace(task, lead=OTHER),
        other,
    ):
        assert observe_drop(directory, different) is None
    assert observe_drop(directory, task) == Completion(task, Dropped(LEAD, decision))


def test_a_waiting_request_is_not_an_attempt(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str]
) -> None:
    receipt = record_request(
        lead_session.directory, Request("project", "work", LEAD, "profile", "Fixture")
    )
    assert cli.main(drop_command(receipt)) == 1
    assert "unknown dispatch attempt" in capsys.readouterr().err


@pytest.mark.parametrize("reason", [" ", "not\0text"])
def test_a_drop_needs_a_reason(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    assert cli.main(drop_command(task.attempt_id, reason)) == 1
    assert "drop reason" in capsys.readouterr().err
    assert observe_drop(directory, task) is None


def test_the_reason_limit_counts_utf8_bytes(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    limit = "é" * 8192
    assert cli.main(drop_command(task.attempt_id, limit + "é")) == 1
    assert "drop reason exceeds 16384 UTF-8 bytes" in capsys.readouterr().err
    assert observe_drop(directory, task) is None
    assert cli.main(drop_command(task.attempt_id, limit)) == 0
    decision = json.loads(capsys.readouterr().out)["decision"]
    assert observe_drop(directory, task) == Completion(task, Dropped(LEAD, decision))


def test_another_writer_can_use_the_store_during_caller_resolution(
    lead_session: LeadSession,
) -> None:
    directory = lead_session.directory
    task = make_task(directory)

    def resolve() -> str:
        with transaction(directory, initialize=False, exclusive=True, timeout=0) as db:
            request = db.execute("SELECT lead FROM requests WHERE task=?", (task.task,)).fetchone()
            assert request == (LEAD,)
        return _cmd_common.calling_agent()

    decision = record_drop(directory, task.attempt_id, REASON, resolve)
    assert observe_drop(directory, task) == Completion(task, Dropped(LEAD, decision))


def test_a_lead_change_while_waiting_for_the_writer_refuses_the_drop(
    lead_session: LeadSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    contended = False

    @contextmanager
    def contend(
        path: Path, *, initialize: bool, exclusive: bool = False, timeout: float = 5.0
    ) -> Iterator[sqlite3.Connection]:
        nonlocal contended
        if not contended and timeout == 0:
            with (
                transaction(path, initialize=False),
                pytest.raises(sqlite3.OperationalError) as error,
                transaction(
                    path, initialize=initialize, exclusive=exclusive, timeout=timeout
                ) as db,
            ):
                yield db
            assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            contended = True
            raise error.value
        with transaction(path, initialize=initialize, exclusive=exclusive, timeout=timeout) as db:
            if timeout > 0:
                tool = os.getpid()
                lead_session.table[tool] = replace(
                    lead_session.table[tool], parent=lead_session.other_pid
                )
            yield db

    with monkeypatch.context() as patch:
        patch.setattr(attempt_drop, "transaction", contend)
        with pytest.raises(ValueError, match="calling lead changed while waiting"):
            record_drop(directory, task.attempt_id, REASON, _cmd_common.calling_agent)
    assert observe_drop(directory, task) is None


def test_an_observer_reads_a_committed_drop_while_a_writer_holds_the_slot(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    decision = drop(task, capsys)
    with transaction(directory, initialize=False):
        assert observe_drop(directory, task) == Completion(task, Dropped(LEAD, decision))


def test_overlapping_retries_share_one_decision(lead_session: LeadSession) -> None:
    directory = lead_session.directory
    task = make_task(directory)
    with ThreadPoolExecutor(max_workers=4) as pool:
        decisions = set(
            pool.map(
                lambda _: record_drop(
                    directory, task.attempt_id, REASON, _cmd_common.calling_agent
                ),
                range(8),
            )
        )
    [decision] = decisions
    assert observe_drop(directory, task) == Completion(task, Dropped(LEAD, decision))


def test_a_ready_worker_can_finish_using_the_recorded_drop(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = lead_session.directory
    worker = Worker(directory, "pi", monkeypatch)
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    task = Task(worker.attempt, "project", "work", LEAD)
    decision = drop(task, capsys)
    observe = partial(observe_drop, directory)
    report = FinishReport("dropped", "Withdrawn", {"decision": decision})
    wrong = replace(report, evidence={"decision": "a different decision"})
    with pytest.raises(ValueError, match="report does not match"):
        finish_attempt(directory, wrong, worker.call, observe)
    receipt = finish_attempt(directory, report, worker.call, observe)
    assert finish_attempt(directory, report, worker.call, observe) == receipt
    assert drop(task, capsys) == decision


def test_a_new_decision_cannot_drop_an_already_finished_attempt(
    lead_session: LeadSession, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = lead_session.directory
    worker = Worker(directory, "pi", monkeypatch)
    finish_worker(worker, monkeypatch)
    assert cli.main(drop_command(worker.attempt)) == 1
    assert "attempt has already finished" in capsys.readouterr().err
    assert observe_drop(directory, Task(worker.attempt, "project", "work", LEAD)) is None
