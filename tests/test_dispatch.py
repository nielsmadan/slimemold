import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.dispatch import NAME, Request, record_request

REQUEST = Request("widgets", "fix-title", "widgets-lead", "routine", "Fix the title.\n")


def test_a_restarted_lead_recovers_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "calling_agent", lambda: REQUEST.lead)
    brief = tmp_path / "brief"
    brief.write_text(REQUEST.brief)
    args = [
        "dispatch",
        "--state-dir",
        str(tmp_path),
        "--brief",
        str(brief),
        "--project",
        REQUEST.project,
        "--task",
        REQUEST.task,
        "--profile",
        REQUEST.profile,
    ]
    assert cli.main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "waiting"
    assert receipt["lead"] == REQUEST.lead
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == receipt
    brief.write_text("Another brief.")
    assert cli.main(args) == 1
    assert "already holds" in capsys.readouterr().err
    with closing(sqlite3.connect(tmp_path / NAME)) as db:
        assert db.execute("SELECT brief, receipt FROM requests").fetchall() == [
            (REQUEST.brief, receipt["receipt"])
        ]


def test_overlapping_submissions_share_a_receipt(tmp_path: Path) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(lambda _: record_request(tmp_path, REQUEST), range(16)))
    assert len(set(receipts)) == 1
    for conflict in (replace(REQUEST, lead="another"), replace(REQUEST, profile="stronger")):
        with pytest.raises(ValueError, match="different request"):
            record_request(tmp_path, conflict)
    other = record_request(tmp_path, replace(REQUEST, project="other"))
    assert other != receipts[0]


@pytest.mark.parametrize(
    "request_data", [replace(REQUEST, brief="  "), replace(REQUEST, task="../a")]
)
def test_invalid_requests_leave_no_store(tmp_path: Path, request_data: Request) -> None:
    with pytest.raises(ValueError):
        record_request(tmp_path, request_data)
    assert not (tmp_path / NAME).exists()


def test_a_future_store_is_preserved(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / NAME)) as db:
        db.execute("PRAGMA user_version=2")
    before = (tmp_path / NAME).read_bytes()
    with pytest.raises(ValueError, match="unsupported dispatch schema"):
        record_request(tmp_path, REQUEST)
    assert (tmp_path / NAME).read_bytes() == before
