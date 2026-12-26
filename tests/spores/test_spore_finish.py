import json
from uuid import UUID, uuid4

import pytest

from fixtures.dispatch_fixture import Worker
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.spores import attempt_drop, attempt_finish, attempt_readiness
from slimemold.spores.dispatch import transaction


def test_worker_finishes_only_with_its_leads_decision(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda _: worker.directory)
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    summary = f"Withdrawn. Ran on {worker.harness}, fixture-provider, fixture-model."
    args = ["spore", "finish", "--summary", summary, "--dropped"]
    assert cli.main([*args, uuid4().hex]) == 1
    assert "missing completion evidence" in capsys.readouterr().err
    decision = attempt_drop.record_drop(
        worker.directory, worker.attempt, "Withdrawn", lambda: "lead"
    )
    assert cli.main([*args, uuid4().hex]) == 1
    assert "does not match" in capsys.readouterr().err
    assert cli.main([*args, decision]) == 0
    receipt = json.loads(capsys.readouterr().out)["receipt"]
    assert UUID(receipt).hex == receipt
    assert cli.main([*args, decision]) == 0
    assert json.loads(capsys.readouterr().out) == {"receipt": receipt}
    with transaction(worker.directory, initialize=False) as db:
        [(attempt, encoded)] = db.execute("SELECT attempt_id, report FROM attempt_finishes")
    assert attempt == worker.attempt
    assert json.loads(encoded) == {
        "outcome": "dropped",
        "summary": summary,
        "evidence": {"decision": decision},
    }
    worker.you_from = "CALLBOARD_AS"
    assert cli.main([*args, decision]) == 1
    assert "joined session" in capsys.readouterr().err
