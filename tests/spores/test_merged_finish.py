import json
import sqlite3
from dataclasses import replace

import pytest

from fixtures.dispatch_fixture import Worker
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.spores import (
    attempt_accept,
    attempt_drop,
    attempt_finish,
    attempt_pulls,
    attempt_readiness,
)
from slimemold.spores.dispatch import transaction

PULL = "https://github.com/example/project/pull/12"
NEXT = "https://github.com/example/project/pull/13"
HEAD = "c" * 40
MERGES = {PULL: "a" * 40, NEXT: "b" * 40}
REPORT = ["spore", "finish", "--summary", "Merged the changes."]
CODEX_ONLY = pytest.mark.parametrize("worker", ["codex"], indirect=True)


@pytest.fixture
def ready(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> Worker:
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda _: worker.directory)
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    monkeypatch.setenv("PATH", str(worker.directory / "no-gh"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(worker.directory / "no-config"))
    return worker


def claim(db: sqlite3.Connection, attempt: str, *numbers: int) -> None:
    db.execute(attempt_pulls.SCHEMA)
    db.executemany(
        "INSERT INTO attempt_pulls VALUES (?,?,?)",
        [("example/project", number, attempt) for number in numbers],
    )


def accept(
    db: sqlite3.Connection,
    attempt: str,
    evidence: str = json.dumps(MERGES),
    *,
    lead: str = "lead",
    outcome: str = "merged",
) -> None:
    db.execute(attempt_accept.SCHEMA)
    db.execute(
        "INSERT INTO attempt_acceptances VALUES (?,?,?,?,?)", (attempt, lead, 42, outcome, evidence)
    )


def report_args(evidence: dict[str, str] = MERGES) -> list[str]:
    return [*REPORT, *(arg for url, oid in evidence.items() for arg in ("--merged", url, oid))]


def assert_unfinished(worker: Worker) -> None:
    with transaction(worker.directory, initialize=False, read_only=True) as db:
        if attempt_pulls.exists(db, "attempt_finishes"):
            assert db.execute("SELECT count(*) FROM attempt_finishes").fetchone() == (0,)


def test_merged_worker_finishes_and_recovers_the_original_receipt_offline(
    ready: Worker, capsys: pytest.CaptureFixture[str]
) -> None:
    report = report_args()
    assert cli.main(report) == 1
    assert "missing completion evidence" in capsys.readouterr().err
    assert_unfinished(ready)
    with transaction(ready.directory, initialize=False) as db:
        claim(db, ready.attempt, 12, 13)
        accept(db, ready.attempt)

    assert cli.main(report_args({PULL: MERGES[PULL]})) == 1
    assert "report does not match" in capsys.readouterr().err
    assert cli.main(report_args({**MERGES, NEXT: HEAD})) == 1
    assert "report does not match" in capsys.readouterr().err
    assert_unfinished(ready)

    alias = PULL.replace("example/project", "Example/Project") + "/"
    assert cli.main(report_args({NEXT: MERGES[NEXT], alias: MERGES[PULL]})) == 0
    reply = json.loads(capsys.readouterr().out)
    with transaction(ready.directory, initialize=False) as db:
        [(saved_id, saved_report)] = db.execute(
            "SELECT receipt,report FROM attempt_finishes WHERE attempt_id=?", (ready.attempt,)
        )
        assert reply == {"receipt": saved_id}
        assert json.loads(saved_report) == {
            "outcome": "merged",
            "summary": "Merged the changes.",
            "evidence": MERGES,
        }
        db.execute("DELETE FROM attempt_acceptances WHERE attempt_id=?", (ready.attempt,))
    assert cli.main(report) == 0
    assert json.loads(capsys.readouterr().out) == reply
    assert cli.main(report_args({**MERGES, NEXT: HEAD})) == 1
    assert "different finish report" in capsys.readouterr().err


@CODEX_ONLY
@pytest.mark.parametrize("numbers", [(12,), (12, 13, 14), (12, 14)])
def test_the_current_claim_set_must_match_at_finish(
    ready: Worker, capsys: pytest.CaptureFixture[str], numbers: tuple[int, ...]
) -> None:
    with transaction(ready.directory, initialize=False) as db:
        claim(db, ready.attempt, 12, 13)
        accept(db, ready.attempt)
    with transaction(ready.directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_pulls WHERE attempt_id=?", (ready.attempt,))
        claim(db, ready.attempt, *numbers)
    assert cli.main(report_args()) == 1
    assert "current claimed pull requests" in capsys.readouterr().err
    assert_unfinished(ready)


@CODEX_ONLY
def test_merge_evidence_is_read_while_holding_the_receipt_writer(
    ready: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with transaction(ready.directory, initialize=False) as db:
        claim(db, ready.attempt, 12, 13)
        accept(db, ready.attempt)

    observe = attempt_accept.observe_merged_acceptance
    statements: list[str] = []

    def observe_under_lock(
        db: sqlite3.Connection, task: attempt_finish.Task
    ) -> attempt_finish.Completion | None:
        with (
            pytest.raises(sqlite3.OperationalError, match="database is locked"),
            transaction(ready.directory, initialize=False, timeout=0) as contender,
        ):
            claim(contender, ready.attempt, 14)
        db.set_trace_callback(statements.append)
        return observe(db, task)

    monkeypatch.setattr(attempt_accept, "observe_merged_acceptance", observe_under_lock)
    assert cli.main(report_args()) == 0
    assert len(json.loads(capsys.readouterr().out)["receipt"]) == 32
    assert any(statement.startswith("INSERT INTO attempt_finishes") for statement in statements)


def test_drop_after_acceptance_supersedes_a_merged_report(
    ready: Worker, capsys: pytest.CaptureFixture[str]
) -> None:
    with transaction(ready.directory, initialize=False) as db:
        claim(db, ready.attempt, 12, 13)
        accept(db, ready.attempt)
    decision = attempt_drop.record_drop(ready.directory, ready.attempt, "Withdrawn", lambda: "lead")
    assert cli.main(report_args()) == 1
    assert "dropped by its lead" in capsys.readouterr().err
    assert_unfinished(ready)
    assert cli.main([*REPORT, "--dropped", decision]) == 0
    reply = json.loads(capsys.readouterr().out)
    with transaction(ready.directory, initialize=False, read_only=True) as db:
        row = db.execute("SELECT report FROM attempt_finishes WHERE receipt=?", (reply["receipt"],))
        assert json.loads(row.fetchone()[0])["evidence"] == {"decision": decision}


@CODEX_ONLY
def test_merged_acceptance_is_scoped_to_the_dispatching_lead_and_exact_task(
    ready: Worker,
) -> None:
    task = attempt_finish.Task(ready.attempt, "project", "work", "lead")
    with transaction(ready.directory, initialize=False) as db:
        claim(db, ready.attempt, 12, 13)
        accept(db, ready.attempt, lead="another-lead")
        assert attempt_accept.observe_merged_acceptance(db, task) is None
        db.execute("UPDATE attempt_acceptances SET lead='lead',outcome='diagnosed'")
        assert attempt_accept.observe_merged_acceptance(db, task) is None
        db.execute("UPDATE attempt_acceptances SET outcome='merged'")
        for other in (
            replace(task, attempt_id="f" * 32),
            replace(task, project="another-project"),
            replace(task, task="another-task"),
            replace(task, lead="another-lead"),
        ):
            assert attempt_accept.observe_merged_acceptance(db, other) is None
        assert attempt_accept.observe_merged_acceptance(db, task) == attempt_finish.Completion(
            task, attempt_finish.PullRequests(frozenset(MERGES), MERGES)
        )


@CODEX_ONLY
@pytest.mark.parametrize(
    ("evidence", "message"),
    [
        ('{"truncated":', "invalid merged acceptance"),
        ("[" * 1500 + "]" * 1500, "invalid merged acceptance"),
        (json.dumps(list(MERGES.items())), "invalid merged acceptance"),
        (f'{{"{PULL}":"{MERGES[PULL]}","{PULL}":"{MERGES[PULL]}"}}', "invalid merged acceptance"),
        ("{}", "at least one merged pull request"),
        (json.dumps({PULL: None, NEXT: MERGES[NEXT]}), "full lower-case merge commit SHA"),
        (json.dumps({PULL + "/": MERGES[PULL], NEXT: MERGES[NEXT]}), "canonical pull request URLs"),
    ],
)
def test_corrupt_acceptance_cannot_produce_a_receipt(
    ready: Worker, capsys: pytest.CaptureFixture[str], evidence: str, message: str
) -> None:
    with transaction(ready.directory, initialize=False) as db:
        claim(db, ready.attempt, 12, 13)
        accept(db, ready.attempt, evidence)
    assert cli.main(report_args()) == 1
    assert message in capsys.readouterr().err
    assert_unfinished(ready)


@CODEX_ONLY
@pytest.mark.parametrize(
    ("evidence", "message"),
    [
        ({PULL: "abc123"}, "full lower-case merge commit SHA"),
        ({PULL: "A" * 40}, "full lower-case merge commit SHA"),
        ({PULL: "0" * 40}, "full lower-case merge commit SHA"),
        ({PULL.replace("github.com", "elsewhere.example"): HEAD}, "expected https://github.com"),
        ({PULL: MERGES[PULL], PULL + "/": MERGES[PULL]}, "duplicate pull request"),
    ],
)
def test_invalid_merge_reports_are_refused(
    ready: Worker, capsys: pytest.CaptureFixture[str], evidence: dict[str, str], message: str
) -> None:
    assert cli.main(report_args(evidence)) == 1
    assert message in capsys.readouterr().err
    assert_unfinished(ready)


def test_merged_cannot_be_combined_with_another_outcome() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main([*report_args(), "--dropped", "fixture-decision"])
    assert exc.value.code == 2
