import json
import os
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.config import service_policy
from slimemold.providers import provider_record
from slimemold.spores import dispatch
from slimemold.spores.dispatch import (
    MAX_BRIEF_BYTES,
    NAME,
    Request,
    read_brief,
    record_request,
    transaction,
)

REQUEST = Request("widgets", "fix-title", "widgets-lead", "routine", "Fix the title.\n")


def dispatch_args(tmp_path: Path, brief: Path) -> list[str]:
    return [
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


def test_cli_rejects_raw_overflow_before_newline_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: REQUEST.lead)
    brief = tmp_path / "brief"
    brief.write_bytes(("é" * (MAX_BRIEF_BYTES // 2 - 1) + "\r\nx").encode())
    assert cli.main(dispatch_args(tmp_path, brief)) == 1
    assert "exceeds" in capsys.readouterr().err
    assert not (tmp_path / NAME).exists()


def test_a_restarted_lead_recovers_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: REQUEST.lead)
    brief = tmp_path / "brief"
    args = dispatch_args(tmp_path, brief)
    brief.write_text(REQUEST.brief)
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
    "request_data",
    [
        replace(REQUEST, brief="  "),
        replace(REQUEST, brief="abc\0def"),
        replace(REQUEST, task="../a"),
        replace(REQUEST, project="../a"),
        replace(REQUEST, lead="Bad-Lead"),
        replace(REQUEST, profile="Bad Profile"),
        replace(REQUEST, brief="é" * (MAX_BRIEF_BYTES // 2) + "a"),
    ],
)
def test_invalid_requests_leave_no_store(tmp_path: Path, request_data: Request) -> None:
    with pytest.raises(ValueError):
        record_request(tmp_path, request_data)
    assert not (tmp_path / NAME).exists()


@pytest.mark.parametrize("setup", ["PRAGMA user_version=2", "CREATE TABLE unrelated (id INTEGER)"])
def test_an_unknown_store_is_preserved(tmp_path: Path, setup: str) -> None:
    with closing(sqlite3.connect(tmp_path / NAME)) as db:
        db.execute(setup)
    before = (tmp_path / NAME).read_bytes()
    with pytest.raises(ValueError, match="unsupported dispatch schema"):
        record_request(tmp_path, REQUEST)
    assert (tmp_path / NAME).read_bytes() == before


def test_brief_limit_counts_file_bytes_before_newline_conversion(tmp_path: Path) -> None:
    path = tmp_path / "brief"
    text = "é" * ((MAX_BRIEF_BYTES - 2) // 2) + "\r\n"
    path.write_bytes(text.encode("utf-8"))
    assert read_brief(path) == text.replace("\r\n", "\n")
    with path.open("ab") as stream:
        stream.write(b"x")
    with pytest.raises(ValueError, match="exceeds"):
        read_brief(path)


def test_symlinked_store_leaves_its_target_untouched(tmp_path: Path) -> None:
    target = tmp_path / "other"
    target.touch()
    (tmp_path / NAME).symlink_to(target)
    with pytest.raises(OSError):
        record_request(tmp_path, REQUEST)
    assert target.read_bytes() == b""


def test_new_store_is_private_under_a_permissive_umask(tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        record_request(tmp_path, REQUEST)
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / NAME).stat().st_mode) == 0o600


def test_corrupt_receipt_is_refused_on_retry(tmp_path: Path) -> None:
    record_request(tmp_path, REQUEST)
    with closing(sqlite3.connect(tmp_path / NAME)) as db, db:
        db.execute("UPDATE requests SET receipt = 'broken'")
    with pytest.raises(ValueError, match="invalid dispatch receipt"):
        record_request(tmp_path, REQUEST)


def test_dispatch_profile_check_resolves_tilde_against_account_home_when_home_is_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    account = tmp_path / "account"
    foreign = tmp_path / "harness-home"
    monkeypatch.setenv("HOME", str(foreign))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(foreign))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(account / ".config"))
    monkeypatch.setattr(service_policy, "service_home", lambda: account)
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: REQUEST.lead)
    config = account / ".config/slimemold"
    (account / "agents/spores").mkdir(parents=True)
    config.mkdir(parents=True)
    (config / "config.toml").write_text(
        'agents_dir="~/agents"\nprompt_dir="~/prompts"\nwrapper_dir="~/bin"\n'
        'bellhop_config="~/.config/bellhop/config.toml"\ndefault_cwd="~/work"\n'
        '[homes]\ncodex="~/homes/codex"\n'
    )
    (account / "agents/spores/profiles.toml").write_text(
        '[routine]\nharness="claude"\nmodel="opus"\neffort="high"\n'
        '[other]\nharness="codex"\nmodel="mini"\neffort="low"\n'
    )
    provider_record.save(
        config,
        provider_record.Record(
            out={
                "openai": provider_record.Outage(
                    int(time.time()) + 3600, int(time.time()) - 60, "test"
                )
            },
            moved={},
            waiting={},
            returned=(),
        ),
    )
    brief = tmp_path / "brief"
    brief.write_text(REQUEST.brief)
    assert cli.main(dispatch_args(tmp_path, brief)) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "waiting"


def leave_journal(directory: Path) -> Path:
    record_request(directory, REQUEST)
    store, journal = directory / NAME, directory / f"{NAME}-journal"
    with closing(sqlite3.connect(store, isolation_level=None)) as db:
        db.execute("PRAGMA cache_spill = 1")
        db.execute("PRAGMA cache_size = 1")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE filler (body TEXT)")
        db.executemany("INSERT INTO filler VALUES (?)", [("x" * 3000,)] * 50)
        saved = store.read_bytes(), journal.read_bytes()
        db.execute("ROLLBACK")
    store.write_bytes(saved[0])
    journal.write_bytes(saved[1])
    return journal


def test_a_reader_waits_out_a_writer_that_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = leave_journal(tmp_path)

    def writer_finishes(_seconds: float) -> None:
        with closing(sqlite3.connect(tmp_path / NAME)) as db:
            db.execute("SELECT count(*) FROM requests").fetchone()

    monkeypatch.setattr(time, "sleep", writer_finishes)
    with transaction(tmp_path, initialize=False, read_only=True) as db:
        assert db.execute("SELECT task FROM requests").fetchall() == [(REQUEST.task,)]
    assert not journal.exists()


def test_a_reader_reports_a_journal_that_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = leave_journal(tmp_path)
    before = journal.read_bytes()
    pauses: list[float] = []
    monkeypatch.setattr(time, "sleep", pauses.append)
    with (
        pytest.raises(sqlite3.OperationalError) as caught,
        transaction(tmp_path, initialize=False, read_only=True),
    ):
        pass
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK
    assert len(pauses) == dispatch.READ_TRIES - 1
    assert journal.read_bytes() == before
