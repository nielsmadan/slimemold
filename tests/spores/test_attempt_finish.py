import json
import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from typing import cast

import pytest

from fixtures.dispatch_fixture import STAMP, Worker
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import attempt_finish
from slimemold.spores.attempt_finish import (
    Completion,
    Diagnosis,
    Dropped,
    FinishReport,
    PullRequests,
    Task,
    finish_attempt,
    mismatch_text,
)
from slimemold.spores.dispatch import NAME, transaction

PULL = "https://github.com/example/widgets/pull/12"
OTHER = "https://github.com/example/docs/pull/3"
MERGES = {PULL: "a" * 40, OTHER: "b" * 40}
REPORT = FinishReport("merged", "Updated both projects.", MERGES)


def merges(task: Task) -> Completion:
    return Completion(task, PullRequests(frozenset(MERGES), MERGES))


def unexpected(task: Task) -> Completion:
    pytest.fail(f"unexpected evidence lookup for {task.task}")


@pytest.fixture
def ready(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> Worker:
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    return worker


def test_lost_reply_recovers_committed_report_from_original_worker(ready: Worker) -> None:
    w = ready

    def observe(task: Task) -> Completion:
        assert task == Task(w.attempt, "project", "work", "lead")
        return merges(task)

    finish_attempt(w.directory, REPORT, w.call, observe)
    with transaction(w.directory, initialize=False) as db:
        [(attempt, receipt, encoded)] = db.execute(
            "SELECT attempt_id,receipt,report FROM attempt_finishes"
        )
    assert attempt == w.attempt
    assert json.loads(encoded) == {
        "outcome": "merged",
        "summary": REPORT.summary,
        "evidence": MERGES,
    }
    reordered = replace(REPORT, evidence=dict(reversed(list(MERGES.items()))))
    assert finish_attempt(w.directory, reordered, w.call, unexpected) == receipt
    for conflict in (
        replace(REPORT, summary="Other work."),
        replace(REPORT, evidence={PULL: MERGES[PULL]}),
        replace(REPORT, outcome="diagnosed"),
    ):
        with pytest.raises(ValueError, match="different finish report"):
            finish_attempt(w.directory, conflict, w.call, unexpected)
    assert finish_attempt(w.directory, REPORT, w.call, unexpected) == receipt


@pytest.mark.parametrize("same_report", [True, False])
def test_concurrent_finish_requests_share_one_durable_result(
    ready: Worker, same_report: bool
) -> None:
    w = ready
    gate = Barrier(2)

    def observe(task: Task) -> Completion:
        gate.wait(timeout=5)
        return merges(task)

    def finish(report: FinishReport) -> str:
        try:
            return finish_attempt(w.directory, report, w.call, observe)
        except ValueError as exc:
            assert "different finish report" in str(exc)
            return "conflict"

    other = REPORT if same_report else replace(REPORT, summary="Different report.")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(finish, (REPORT, other)))
    with transaction(w.directory, initialize=False) as db:
        [(receipt,)] = db.execute("SELECT receipt FROM attempt_finishes")
    assert sorted(results) == sorted([receipt, receipt if same_report else "conflict"])


@pytest.mark.parametrize("has_receipt", [True, False])
def test_outside_caller_cannot_finish_or_recover(ready: Worker, has_receipt: bool) -> None:
    w = ready
    if has_receipt:
        receipt = finish_attempt(w.directory, REPORT, w.call, merges)
    original = w.table[os.getpid()]
    w.table[os.getpid()] = Process(1, STAMP, "other")
    with pytest.raises(ValueError, match="ready dispatch attempt"):
        finish_attempt(w.directory, REPORT, w.call, unexpected)
    w.table[os.getpid()] = original
    if has_receipt:
        assert finish_attempt(w.directory, REPORT, w.call, unexpected) == receipt
    else:
        assert finish_attempt(w.directory, REPORT, w.call, merges)


def test_pinned_worker_must_complete_readiness(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    with pytest.raises(ValueError, match="ready dispatch attempt"):
        finish_attempt(worker.directory, REPORT, worker.call, unexpected)
    assert worker.check().state == "waiting"
    with pytest.raises(ValueError, match="ready dispatch attempt"):
        finish_attempt(worker.directory, REPORT, worker.call, unexpected)


@pytest.mark.parametrize("bad", [None, "not-a-merge-commit", "c" * 40])
def test_report_requires_all_independently_observed_merges(ready: Worker, bad: str | None) -> None:
    w = ready
    with pytest.raises(ValueError, match=r"merge commit|completion evidence"):
        finish_attempt(
            w.directory,
            REPORT,
            w.call,
            lambda t: Completion(
                t, PullRequests(frozenset(MERGES), {PULL: MERGES[PULL], OTHER: bad})
            ),
        )
    with pytest.raises(ValueError, match="completion evidence"):
        finish_attempt(w.directory, replace(REPORT, evidence={PULL: MERGES[PULL]}), w.call, merges)
    with pytest.raises(ValueError, match="this task attempt"):
        finish_attempt(
            w.directory, REPORT, w.call, lambda t: merges(replace(t, attempt_id="c" * 32))
        )
    assert finish_attempt(w.directory, REPORT, w.call, merges)


def test_diagnosis_requires_all_observed_findings(ready: Worker) -> None:
    w = ready
    report = FinishReport("diagnosed", "Found the failing check.", {"log": "fixture evidence"})
    with pytest.raises(ValueError, match="completion evidence"):
        finish_attempt(
            w.directory,
            report,
            w.call,
            lambda t: Completion(t, Diagnosis(frozenset({"log"}), {"log": None})),
        )
    with pytest.raises(ValueError, match="completion evidence"):
        finish_attempt(
            w.directory,
            report,
            w.call,
            lambda t: Completion(t, Diagnosis(frozenset({"log"}), {"log": "different"})),
        )
    assert finish_attempt(
        w.directory,
        report,
        w.call,
        lambda t: Completion(t, Diagnosis(frozenset({"log"}), report.evidence)),
    )


def test_diagnosed_report_requires_diagnosis_evidence(ready: Worker) -> None:
    report = replace(REPORT, outcome="diagnosed")
    with pytest.raises(ValueError, match="completion evidence"):
        finish_attempt(ready.directory, report, ready.call, merges)


def test_empty_assignment_and_report_cannot_finish_a_diagnosis(ready: Worker) -> None:
    report = FinishReport("diagnosed", "Nothing to report.", {})
    with pytest.raises(ValueError, match="completion evidence"):
        finish_attempt(
            ready.directory, report, ready.call, lambda t: Completion(t, Diagnosis(frozenset(), {}))
        )


@pytest.mark.parametrize(
    ("url", "oid", "error"),
    [
        (PULL, "a" * 39, "merge commit"),
        (PULL, "g" * 40, "merge commit"),
        (PULL.replace("/pull/", "/issues/"), MERGES[PULL], "expected https://github.com"),
    ],
)
def test_matching_merge_evidence_requires_a_pr_url_and_full_oid(
    ready: Worker, url: str, oid: str, error: str
) -> None:
    evidence = PullRequests(frozenset({url}), {url: oid})
    report = replace(REPORT, evidence={url: oid})
    with pytest.raises(ValueError, match=error):
        finish_attempt(ready.directory, report, ready.call, lambda t: Completion(t, evidence))


@pytest.mark.parametrize(
    ("summary", "key", "value"),
    [
        ("  ", "log", "observed error"),
        ("Found the cause.", "lo\0g", "observed error"),
        ("Found the cause.", "log", None),
    ],
)
def test_finish_report_requires_text_in_each_field(
    ready: Worker, summary: str, key: str, value: str | None
) -> None:
    report = FinishReport("diagnosed", summary, {key: cast(str, value)})
    evidence = Diagnosis(frozenset({key}), {key: value})
    with pytest.raises(ValueError, match="finish report requires text"):
        finish_attempt(ready.directory, report, ready.call, lambda t: Completion(t, evidence))


def test_only_the_tasks_lead_can_drop_it(ready: Worker) -> None:
    w = ready
    report = FinishReport("dropped", "Lead withdrew the task.", {"decision": "decision-2"})
    with pytest.raises(ValueError, match="task lead"):
        finish_attempt(
            w.directory, report, w.call, lambda t: Completion(t, Dropped("other", "decision-2"))
        )
    with pytest.raises(ValueError, match="completion evidence"):
        finish_attempt(
            w.directory, report, w.call, lambda t: Completion(t, Dropped(t.lead, "decision-1"))
        )
    assert finish_attempt(
        w.directory, report, w.call, lambda t: Completion(t, Dropped(t.lead, "decision-2"))
    )


@pytest.mark.parametrize("change", ["reparent", "session"])
def test_worker_changes_during_evidence_lookup(ready: Worker, change: str) -> None:
    w = ready

    def moved(task: Task) -> Completion:
        if change == "reparent":
            w.table[os.getpid()] = Process(1, STAMP, "neighbor")
        else:
            w.people[0]["route"] = None
        return merges(task)

    with pytest.raises(ValueError, match=r"outside|native session"):
        finish_attempt(w.directory, REPORT, w.call, moved)
    w.people[0]["route"] = w.sid
    w.table[os.getpid()] = Process(w.native, STAMP, "tool")
    assert finish_attempt(w.directory, replace(REPORT, summary="Recovered."), w.call, merges)


@pytest.mark.parametrize("kind", ["merged", "diagnosed"])
def test_worker_and_observer_cannot_both_omit_a_requirement(ready: Worker, kind: str) -> None:
    if kind == "merged":
        results = {PULL: MERGES[PULL]}
        evidence: PullRequests | Diagnosis = PullRequests(frozenset(MERGES), results)
    else:
        results = {"log": "observed error"}
        evidence = Diagnosis(frozenset({"log", "recovery"}), results)
    report = FinishReport(kind, "Partial result.", results)
    with pytest.raises(ValueError, match="required evidence"):
        finish_attempt(ready.directory, report, ready.call, lambda t: Completion(t, evidence))


@pytest.mark.parametrize("blocker", ["BEGIN", "BEGIN IMMEDIATE"], ids=["reader", "writer"])
def test_session_moves_while_finish_waits_for_a_database_lock(
    ready: Worker, monkeypatch: pytest.MonkeyPatch, blocker: str
) -> None:
    w = ready
    evidence_checked = False
    contended = False

    def observe(task: Task) -> Completion:
        nonlocal evidence_checked
        evidence_checked = True
        return merges(task)

    @contextmanager
    def contend(
        directory: Path,
        *,
        initialize: bool,
        timeout: float = 5.0,
        exclusive: bool = False,
        read_only: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        nonlocal contended
        if evidence_checked and not contended:
            with closing(sqlite3.connect(directory / NAME)) as peer:
                peer.execute(blocker)
                peer.execute("SELECT receipt FROM requests").fetchall()
                try:
                    with transaction(
                        directory,
                        initialize=initialize,
                        timeout=timeout,
                        exclusive=exclusive,
                        read_only=read_only,
                    ) as db:
                        yield db
                except sqlite3.OperationalError as exc:
                    assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    w.people[0]["route"] = None
                    contended = True
                    raise
        else:
            with transaction(
                directory,
                initialize=initialize,
                timeout=timeout,
                exclusive=exclusive,
                read_only=read_only,
            ) as db:
                yield db

    monkeypatch.setattr(attempt_finish, "transaction", contend)
    with pytest.raises(ValueError, match="different native session"):
        finish_attempt(w.directory, REPORT, w.call, observe)
    assert contended
    w.people[0]["route"] = w.sid
    assert finish_attempt(w.directory, replace(REPORT, summary="After rejoining."), w.call, merges)


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_finish_times_out_without_repeated_session_checks_while_a_reader_holds_the_lock(
    ready: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(ready.directory / NAME)) as reader:

        def observe(task: Task) -> Completion:
            reader.execute("BEGIN")
            reader.execute("SELECT receipt FROM requests").fetchall()
            return merges(task)

        checks = 0

        def call(args: tuple[str, ...]) -> JSON:
            nonlocal checks
            if reader.in_transaction and args == ("callboard", "who", "--json"):
                checks += 1
                assert checks == 1
            return ready.call(args)

        @contextmanager
        def short_wait(
            directory: Path,
            *,
            initialize: bool,
            timeout: float = 5.0,
            exclusive: bool = False,
            read_only: bool = False,
        ) -> Iterator[sqlite3.Connection]:
            with transaction(
                directory,
                initialize=initialize,
                timeout=min(timeout, 0.05),
                exclusive=exclusive,
                read_only=read_only,
            ) as db:
                yield db

        monkeypatch.setattr(attempt_finish, "transaction", short_wait)
        with pytest.raises(sqlite3.OperationalError) as error:
            finish_attempt(ready.directory, REPORT, call, observe)
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert checks == 1
    receipt = finish_attempt(ready.directory, REPORT, ready.call, merges)
    assert finish_attempt(ready.directory, REPORT, ready.call, unexpected) == receipt


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_partial_exit_blocks_finish_even_with_a_ready_session(ready: Worker) -> None:
    del ready.table[21]
    with pytest.raises(ValueError, match="pinned process exited before finish"):
        finish_attempt(ready.directory, REPORT, ready.call, unexpected)


def test_worker_answer_without_delivery_confirmation_cannot_finish(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    worker.confirmation = "sent"
    assert worker.check().state == "waiting"
    assert worker.answer().state == "waiting"
    with pytest.raises(ValueError, match="ready dispatch attempt"):
        finish_attempt(worker.directory, REPORT, worker.call, unexpected)


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_terminal_process_cannot_finish_for_the_native_app_server(ready: Worker) -> None:
    ready.table[os.getpid()] = Process(21, STAMP, "terminal helper")
    with pytest.raises(ValueError, match="ready dispatch attempt"):
        finish_attempt(ready.directory, REPORT, ready.call, unexpected)


def test_changed_session_cannot_recover_the_original_receipt(ready: Worker) -> None:
    receipt = finish_attempt(ready.directory, REPORT, ready.call, merges)
    ready.people[0]["route"] = None
    with pytest.raises(ValueError, match="different native session"):
        finish_attempt(ready.directory, REPORT, ready.call, unexpected)
    ready.people[0]["route"] = ready.sid
    assert finish_attempt(ready.directory, REPORT, ready.call, unexpected) == receipt


@pytest.mark.parametrize("worker", ["claude"], indirect=True)
def test_claude_host_sibling_cannot_report_for_the_native_child(ready: Worker) -> None:
    ready.table[os.getpid()] = replace(
        ready.table[os.getpid()], parent=ready.table[ready.native].parent
    )
    with pytest.raises(ValueError, match="caller does not own exactly one ready dispatch attempt"):
        finish_attempt(ready.directory, REPORT, ready.call, unexpected)


def test_mismatch_names_the_outcome_the_lead_accepted() -> None:
    assert mismatch_text("merged", "diagnosed", {"cause": "Timer expired"}, {}) == (
        "report does not match the task's completion evidence: "
        "outcome: accepted 'merged', reported 'diagnosed'; "
        "cause: accepted 'Timer expired', reported nothing"
    )


def test_mismatch_shows_the_accepted_and_reported_text() -> None:
    assert mismatch_text(
        "diagnosed", "diagnosed", {"march": "Carrot, leek and pea"}, {"march": "carrot, leek, pea"}
    ) == (
        "report does not match the task's completion evidence: "
        "march: accepted 'Carrot, leek and pea', reported 'carrot, leek, pea'"
    )


def test_mismatch_names_missing_and_extra_evidence() -> None:
    assert mismatch_text(
        "diagnosed", "diagnosed", {"cause": "Timer expired"}, {"effect": "Job skipped"}
    ) == (
        "report does not match the task's completion evidence: "
        "cause: accepted 'Timer expired', reported nothing; "
        "effect: accepted nothing, reported 'Job skipped'"
    )


def test_mismatch_cuts_each_text_at_five_hundred_characters() -> None:
    accepted, reported = "e" * 600, "r" * 600
    assert mismatch_text("diagnosed", "diagnosed", {"note": accepted}, {"note": reported}) == (
        "report does not match the task's completion evidence: "
        f"note: accepted '{accepted[:500]}', reported '{reported[:500]}'"
    )


def test_mismatch_keeps_control_characters_out_of_the_text() -> None:
    assert mismatch_text("diagnosed", "diagnosed", {"note": "done\x1b[2K"}, {"note": "done"}) == (
        "report does not match the task's completion evidence: "
        "note: accepted 'done?[2K', reported 'done'"
    )
