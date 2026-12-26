import json
import sqlite3
import subprocess
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import Worker
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.scheduler.clock_io import JSON, ServiceError
from slimemold.spores import (
    attempt_drop,
    attempt_readiness,
    attempt_snapshot,
    attempt_start_notice,
    retirement_record,
    spore_start,
)
from slimemold.spores.dispatch import transaction
from spores.test_managed_origin_start import Site, runtime

_ = runtime


def prepare_worker(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    with transaction(worker.directory, initialize=False) as db:
        attempt_readiness.load_exchange(db, worker.attempt, worker.deadline)
    monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda _: worker.directory)
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr(attempt_readiness, "session_command", worker.call)


def test_start_notice_sent_once_on_ready_for_pinned_harnesses(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    sent: list[tuple[str, ...]] = []

    def call(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send"):
            sent.append(args)
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    assert [args[3] for args in sent] == [f"startup-{worker.attempt}-{worker.challenge}"]

    assert worker.answer().state == "ready"
    assert cli.main(["spore", "start", worker.receipt]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    assert [args[3] for args in sent] == [
        f"startup-{worker.attempt}-{worker.challenge}",
        f"start-{worker.attempt}",
    ]
    assert sent[1][4] == worker.sid
    assert sent[1][5] == attempt_start_notice.NOTICE_BODY
    assert sent[1][6:] == ("--session-only", "--json")

    assert cli.main(["spore", "start", worker.receipt]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == first
    assert len(sent) == 2


def test_failed_start_notice_leaves_attempt_ready_and_retries(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    fail_notice = True
    notice_attempts = 0

    def call(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send") and args[3].startswith("start-"):
            nonlocal notice_attempts
            notice_attempts += 1
            if fail_notice:
                raise ServiceError("bellhop send failed")
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["state"] == "ready"
    assert first["session"] == worker.sid
    assert "worker was not told" in first["detail"]
    assert "write to it" in first["detail"]
    assert notice_attempts == 1

    fail_notice = False
    assert cli.main(["spore", "start", worker.receipt]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    assert notice_attempts == 2

    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out) == second
    assert notice_attempts == 2


def test_rejected_start_notice_stays_ready_and_keeps_telling_lead_on_retry(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    def call(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send") and args[3].startswith("start-"):
            return {
                "schema_version": 1,
                "status": "error",
                "warnings": [],
                "error": {"code": "push_rejected", "message": "busy"},
                "message": {"state": "failed", "key": args[3]},
            }
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    for _ in range(2):
        assert cli.main(["spore", "start", worker.receipt]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["state"] == "ready"
        assert "worker was not told" in out["detail"]
        assert "write to it" in out["detail"]


def test_record_notice_store_error_still_succeeds(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    def locked(_directory: Path, _attempt: str, _mid: str | None) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(attempt_start_notice, "record_notice", locked)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }


def test_nothing_sent_for_failed_start(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    worker.people.clear()
    attempt_readiness.record_start_failure(worker.directory, worker.attempt, "failed")
    assert cli.main(["spore", "start", worker.receipt]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "failed"
    assert worker.keys == []


def test_start_notice_refuses_different_route(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    worker.people[0]["route"] = str(uuid4())

    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert "worker was not told" in out["detail"]
    assert all(not key.startswith("start-") for key in worker.keys)


def test_antigravity_start_notice_sent_once_and_retries_on_failure(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    receipt = site.dispatch(capsys)
    args = ["spore", "start", receipt]
    assert cli.main(args) == 0
    attempt, _, _ = site.launches[0]
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    assert len(site.sends) == 1

    site.append_reply()
    fail_notice = True
    original_call = site.call

    def failing_call(env: Mapping[str, str], cmd: tuple[str, ...], budget: float) -> JSON:
        if cmd[:2] == ("bellhop", "send") and cmd[3].startswith("start-") and fail_notice:
            raise subprocess.CalledProcessError(1, cmd)
        return original_call(env, cmd, budget)

    monkeypatch.setattr(spore_start, "native_command", failing_call)
    assert cli.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["attempt"] == attempt
    assert first["state"] == "ready"
    assert first["session"] == site.session
    assert "worker was not told" in first["detail"]
    assert "write to it" in first["detail"]
    assert len(site.sends) == 1

    fail_notice = False
    (tmp_path.resolve() / "agents/spores/profiles.toml").write_text(
        '[native-diagnosis]\nharness = "antigravity"\nmodel = "changed-model"\neffort = "high"\n'
    )
    assert cli.main(args) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == {
        "attempt": attempt,
        "state": "ready",
        "session": site.session,
        "detail": "original session answered the startup check",
    }
    assert len(site.sends) == 2
    assert site.sends[1][3] == f"start-{attempt}"
    assert site.sends[1][4] == site.session
    expected = (
        f"{attempt_start_notice.NOTICE_BODY} "
        "You were started with model example-native and reasoning effort medium."
    )
    assert site.sends[1][5] == expected

    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == second
    assert len(site.sends) == 2


def test_claude_start_notice_includes_stored_engine_and_repeats_identically(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if worker.harness != "claude":
        pytest.skip("claude-specific check")
    prepare_worker(worker, monkeypatch)
    with transaction(worker.directory, initialize=False) as db:
        attempt_start_notice.record_engine(db, worker.attempt, "claude-sonnet-4-6", "high")
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    bodies: list[str] = []
    fail_first = True

    def call(args: tuple[str, ...]) -> JSON:
        nonlocal fail_first
        if args[:2] == ("bellhop", "send") and args[3].startswith("start-"):
            bodies.append(args[5])
            if fail_first:
                fail_first = False
                raise ServiceError("bellhop send failed")
        return worker.call(args)

    monkeypatch.setattr(attempt_readiness, "session_command", call)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert "worker was not told" in json.loads(capsys.readouterr().out)["detail"]
    assert cli.main(["spore", "start", worker.receipt]) == 0
    assert json.loads(capsys.readouterr().out)["detail"] == "startup reply verified"

    expected = (
        f"{attempt_start_notice.NOTICE_BODY} "
        "You were started with model claude-sonnet-4-6 and reasoning effort high."
    )
    assert bodies == [expected, expected]


def test_antigravity_start_notice_falls_back_when_engine_missing(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    receipt = site.dispatch(capsys)
    args = ["spore", "start", receipt]
    assert cli.main(args) == 0
    attempt, _, _ = site.launches[0]
    capsys.readouterr()

    with transaction(site.directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_start_engines WHERE attempt_id=?", (attempt,))

    site.append_reply()
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
    assert len(site.sends) == 2
    assert site.sends[1][5] == attempt_start_notice.NOTICE_BODY


def test_store_with_start_notices_remains_readable_by_snapshot(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    assert cli.main(["spore", "start", worker.receipt]) == 0
    capsys.readouterr()

    snap = attempt_snapshot.read_snapshot(worker.directory)
    assert snap is not None
    assert any(item["attempt"] == worker.attempt for item in snap["attempts"])


@pytest.mark.parametrize("reason", ["finished", "dropped", "retired"])
def test_ended_attempt_gets_no_start_notice(
    worker: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    with transaction(worker.directory, initialize=False) as db:
        if reason == "finished":
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempt_finishes ("
                "attempt_id TEXT PRIMARY KEY REFERENCES attempt_readiness(attempt_id), "
                "receipt TEXT NOT NULL UNIQUE, report TEXT NOT NULL) STRICT"
            )
            db.execute(
                "INSERT INTO attempt_finishes VALUES (?,?,?)",
                (worker.attempt, uuid4().hex, "{}"),
            )
        elif reason == "dropped":
            db.execute(attempt_drop.SCHEMA)
            db.execute(
                "INSERT INTO attempt_drops VALUES (?,?,?)",
                (worker.attempt, uuid4().hex, "no longer needed"),
            )
        else:
            table = retirement_record.TABLES[worker.harness]
            db.execute(retirement_record.SCHEMA.format(table=table))
            db.execute(
                f"INSERT INTO {table} VALUES (?,?,?,1,NULL,NULL)",  # noqa: S608
                (worker.attempt, uuid4().hex, worker.sid),
            )
            assert retirement_record.requested(db, worker.attempt)

    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "attempt": worker.attempt,
        "state": "ready",
        "detail": "startup reply verified",
        "session": worker.sid,
    }
    assert all(not key.startswith("start-") for key in worker.keys)


def test_start_notice_lookup_error_leaves_attempt_ready(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    del worker.people[0]["route"]

    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert "worker was not told" in out["detail"]
    assert "write to it" in out["detail"]


def test_start_notice_initial_store_error_leaves_attempt_ready(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_worker(worker, monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"

    def locked(_db: sqlite3.Connection, _attempt: str) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(attempt_start_notice, "notice_sent", locked)
    assert cli.main(["spore", "start", worker.receipt]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ready"
    assert "worker was not told" in out["detail"]
    assert "write to it" in out["detail"]
