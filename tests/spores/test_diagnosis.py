import json
import sqlite3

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

ROWS = [["cause", "Timer expired", "trace.log:4"], ["effect", "Job skipped", "jobs.log:3"]]


def prepare(worker: Worker, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(_cmd_common, "clock_state_dir", lambda _: worker.directory)
    patch.setattr(_cmd_common, "calling_agent", lambda: "lead")
    patch.setattr(attempt_finish, "processes", lambda: worker.table)
    patch.setattr(attempt_readiness, "session_command", worker.call)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"


def test_lead_accepts_and_worker_finishes(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare(worker, monkeypatch)
    accept = ["spore", "accept", worker.attempt]
    finish = ["spore", "finish", "--summary", "Checked both logs"]
    a, b = ROWS
    accepted = [*accept, "--diagnosed", *a, "--diagnosed", *b]
    report = [*finish, "--diagnosed", *b[:2], "--diagnosed", *a[:2]]
    assert cli.main(report) == 1
    assert "missing completion evidence" in capsys.readouterr().err
    with monkeypatch.context() as patch:
        patch.setattr(_cmd_common, "calling_agent", lambda: "other")
        assert cli.main(accepted) == 1
        assert "only the dispatching lead" in capsys.readouterr().err
    assert cli.main(accepted) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["attempt"] == worker.attempt
    assert cli.main([*accept, "--diagnosed", *b, "--diagnosed", *a]) == 0
    assert json.loads(capsys.readouterr().out) == response
    assert cli.main([*accept, "--diagnosed", *b]) == 1
    assert "different acceptance" in capsys.readouterr().err
    assert cli.main([*finish, "--diagnosed", *a[:2]]) == 1
    assert "does not match" in capsys.readouterr().err
    assert cli.main(report) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert len(receipt["receipt"]) == 32
    assert cli.main(report) == 0
    assert json.loads(capsys.readouterr().out) == receipt
    with transaction(worker.directory, initialize=False) as db:
        [(who, when, proof)] = db.execute(
            "SELECT lead,accepted_at,evidence FROM attempt_acceptances"
        )
    assert (who, when) == ("lead", response["accepted_at"])
    assert json.loads(proof) == {key: [result, source] for key, result, source in ROWS}


def test_drop_supersedes_accepted_diagnosis(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare(worker, monkeypatch)
    attempt_accept.accept_diagnosis(worker.directory, worker.attempt, ROWS, lambda: "lead")
    decision = attempt_drop.record_drop(
        worker.directory, worker.attempt, "Withdrawn", lambda: "lead"
    )
    report = attempt_finish.FinishReport("diagnosed", "Summary", {k: v for k, v, _ in ROWS})
    with pytest.raises(ValueError, match="dropped"):
        attempt_finish.finish_attempt(
            worker.directory,
            report,
            worker.call,
            attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
        )
    assert cli.main(["spore", "finish", "--dropped", decision, "--summary", "Withdrawn"]) == 0


def test_claimed_work_cannot_be_accepted_as_diagnosis(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare(worker, monkeypatch)
    with transaction(worker.directory, initialize=False) as db:
        db.execute(attempt_pulls.SCHEMA)
        db.execute(
            "INSERT INTO attempt_pulls VALUES (?,?,?)", ("example/project", 3, worker.attempt)
        )
    with pytest.raises(ValueError, match="claimed pull requests"):
        attempt_accept.accept_diagnosis(worker.directory, worker.attempt, ROWS, lambda: "lead")


def test_acceptance_rejects_duplicate_and_blank_findings() -> None:
    with pytest.raises(ValueError, match="duplicate finding"):
        attempt_accept.findings(ROWS + ROWS, with_sources=True)
    with pytest.raises(ValueError, match="nonempty"):
        attempt_accept.findings([["cause", "Result", " "]], with_sources=True)


def test_prior_claim_writer_respects_saved_acceptance(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare(worker, monkeypatch)
    attempt_accept.accept_diagnosis(worker.directory, worker.attempt, ROWS, lambda: "lead")
    with transaction(worker.directory, initialize=False) as db:
        with pytest.raises(sqlite3.IntegrityError, match="already accepted"):
            db.execute(
                "INSERT INTO attempt_pulls(repo, number, attempt_id) VALUES(?,?,?)",
                ("example/project", 3, worker.attempt),
            )
        assert db.execute("SELECT COUNT(*) FROM attempt_pulls").fetchone() == (0,)


def test_finding_limit_counts_utf8_bytes_across_rows() -> None:
    value = "é" * ((attempt_accept.MAX_FINDING_BYTES - 4) // 2)
    assert attempt_accept.findings([["a", value], ["b", "cd"]], with_sources=False) == {
        "a": [value],
        "b": ["cd"],
    }
    with pytest.raises(ValueError, match="UTF-8 bytes"):
        attempt_accept.findings([["a", value], ["b", "cde"]], with_sources=False)


def test_observer_scopes_reference_to_the_full_task(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare(worker, monkeypatch)
    attempt_accept.accept_diagnosis(worker.directory, worker.attempt, ROWS, lambda: "lead")
    with transaction(worker.directory, initialize=False, read_only=True) as db:
        other = attempt_finish.Task(worker.attempt, "project", "unrelated", "lead")
        assert attempt_accept.observe_diagnosis(db, other) is None
