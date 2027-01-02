import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import Worker, finish_worker
from slimemold.runtime.launch_records import read_member
from slimemold.runtime.leftover_sessions import FileVersion, copy_snapshot_file
from slimemold.spores import attempt_exit, attempt_finish, attempt_snapshot
from slimemold.spores.attempt_drop import SCHEMA as DROPS
from slimemold.spores.attempt_exit import verify_exit
from slimemold.spores.attempt_finish import Completion, Dropped, FinishReport, finish_attempt
from slimemold.spores.attempt_pulls import SCHEMA as PULLS
from slimemold.spores.attempt_snapshot import Snapshot, read_snapshot, read_version
from slimemold.spores.attempt_start import ROOTS, STARTS
from slimemold.spores.dispatch import NAME, Request, begin_attempt, record_request, transaction

REQ = Request("project", "work", "lead", "profile", "Fixture")


def snapshot(directory: Path) -> Snapshot:
    result = read_snapshot(directory)
    assert result is not None
    assert result["version"] == read_version(directory)
    return result


def test_absent_initialized_empty_and_unavailable_are_distinct(tmp_path: Path) -> None:
    absent = snapshot(tmp_path)
    expected: Snapshot = {"version": {"incarnation": "absent", "revision": 0}, "attempts": []}
    assert absent == expected
    assert list(tmp_path.iterdir()) == []
    record_request(tmp_path, REQ)
    empty = snapshot(tmp_path)
    assert empty["attempts"] == []
    assert empty["version"] != absent["version"]
    (tmp_path / NAME).write_bytes(b"damaged")
    assert read_snapshot(tmp_path) is None
    assert read_version(tmp_path) != empty["version"]


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_sidecar_without_store_is_unavailable(tmp_path: Path, suffix: str) -> None:
    sidecar = tmp_path / (NAME + suffix)
    sidecar.touch(mode=0o600)
    assert read_snapshot(tmp_path) is None
    assert read_version(tmp_path) is None
    assert list(tmp_path.iterdir()) == [sidecar]


def test_requests_are_not_attempts_and_a_start_intent_survives_without_pins(tmp_path: Path) -> None:
    receipt = record_request(tmp_path, REQ)
    version = snapshot(tmp_path)["version"]
    attempt = begin_attempt(tmp_path, receipt).id
    plain = snapshot(tmp_path)
    [row] = plain["attempts"]
    assert row == {
        "task": "project/work",
        "lead": "lead",
        "attempt": attempt,
        "pulls": [],
        "dropped": False,
        "state": "unknown",
        "state_at": None,
        "launch_key": None,
        "native_session_id": None,
        "members": {},
        "start_marked": False,
        "start": None,
        "readiness": "unobserved",
        "readiness_deadline": None,
    }
    assert plain["version"] != version
    with transaction(tmp_path, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)", (attempt, "worker", "pi", attempt)
        )
    marked = snapshot(tmp_path)
    assert marked["version"] != plain["version"]
    start = {"agent": "worker", "harness": "pi", "token": attempt, "roots": {}}
    assert marked["attempts"] == [row | {"start_marked": True, "start": start}]


def test_lifecycle_and_exact_member_evidence(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = worker.directory
    pinned = snapshot(directory)
    [row] = pinned["attempts"]
    records = [read_member(path) for path in (directory / "launches").iterdir()]
    assert row["launch_key"] == ["worker", worker.harness, records[0]["launch_id"]]
    assert row["members"] == {
        r["member"]: {"member_id": r["member_id"], "owner": r["owner"], "child": r["child"]}
        for r in records
    }
    assert (row["state"], row["native_session_id"], row["readiness"]) == (
        "unknown",
        None,
        "unobserved",
    )
    assert worker.check().state == "waiting"
    pending = row | {"readiness": "pending", "readiness_deadline": worker.deadline}
    assert snapshot(directory)["attempts"] == [pending]
    assert worker.answer().state == "ready"
    live = snapshot(directory)
    assert live["attempts"] == [
        pending | {"state": "live", "readiness": "verified", "native_session_id": worker.sid}
    ]
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    report = FinishReport("dropped", "Withdrawn", {"decision": "fixture"})
    receipt = finish_attempt(
        directory, report, worker.call, lambda t: Completion(t, Dropped(t.lead, "fixture"))
    )
    finish = snapshot(directory)
    assert finish["attempts"] == [
        live["attempts"][0] | {"state": "finish_requested", "finish_receipt": receipt}
    ]
    monkeypatch.setattr(
        attempt_exit, "processes", lambda *, timeout=3: {os.getpid(): worker.table[os.getpid()]}
    )
    assert verify_exit(directory, receipt).exited
    exited = snapshot(directory)
    assert exited["attempts"] == [
        live["attempts"][0] | {"state": "verified_exit", "finish_receipt": receipt}
    ]
    assert len({tuple(s["version"].items()) for s in (pinned, live, finish, exited)}) == 4


def test_unconfirmed_delivery_and_failure_withhold_native_identity(worker: Worker) -> None:
    worker.confirmation = "sent"
    assert worker.check().state == worker.answer().state == "waiting"
    [row] = snapshot(worker.directory)["attempts"]
    assert (row["state"], row["native_session_id"]) == ("unknown", None)
    with transaction(worker.directory, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET delivered=1,failure='failed'")
    assert row["readiness"] == "pending"
    assert snapshot(worker.directory)["attempts"] == [row | {"readiness": "failed"}]


def test_incomplete_pins_and_bad_ready_identity_fail_closed(worker: Worker) -> None:
    assert worker.check().state == "waiting" and worker.answer().state == "ready"
    with transaction(worker.directory, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET session='not-a-full-session-id'")
    assert read_snapshot(worker.directory) is None
    with transaction(worker.directory, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET session=?", (worker.sid,))
        db.execute("DELETE FROM attempt_processes WHERE pid=10")
    assert read_snapshot(worker.directory) is None


def test_cross_project_task_names_remain_distinct(tmp_path: Path) -> None:
    for project in ("one", "two"):
        r = record_request(tmp_path, Request(project, "work", "lead", "profile", "Brief"))
        begin_attempt(tmp_path, r)
    assert sorted(row["task"] for row in snapshot(tmp_path)["attempts"]) == ["one/work", "two/work"]


def test_wal_commit_is_visible_without_recreating_source_sidecars(tmp_path: Path) -> None:
    receipt = record_request(tmp_path, REQ)
    path = tmp_path / NAME
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("BEGIN")
        writer.execute("SELECT receipt FROM requests").fetchall()
        empty = snapshot(tmp_path)
        attempt = begin_attempt(tmp_path, receipt)

        def files() -> dict[str, tuple[int, bytes]]:
            return {
                p.name: (p.stat().st_mtime_ns, p.read_bytes())
                for p in tmp_path.iterdir()
                if p.is_file()
            }

        assert (tmp_path / (NAME + "-wal")).stat().st_size > 32
        before = files()
        found = snapshot(tmp_path)
        assert [r["attempt"] for r in found["attempts"]] == [attempt.id]
        assert found["version"] != empty["version"]
        assert files() == before


def test_replacement_and_concurrent_write_invalidate_original_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = record_request(tmp_path, REQ)
    path = tmp_path / NAME
    original = snapshot(tmp_path)
    replacement = tmp_path / "restored"
    shutil.copy2(path, replacement)
    replacement.replace(path)
    restored = snapshot(tmp_path)
    assert original["attempts"] == restored["attempts"]
    assert original["version"]["incarnation"] != restored["version"]["incarnation"]

    def raced(source: Path, target: Path, version: FileVersion) -> None:
        copy_snapshot_file(source, target, version)
        begin_attempt(tmp_path, receipt)

    monkeypatch.setattr(attempt_snapshot, "copy_snapshot_file", raced)
    assert read_snapshot(tmp_path) is None
    assert read_version(tmp_path) != restored["version"]


@pytest.mark.parametrize("problem", ["journal", "schema", "foreign-key", "symlink"])
def test_unsafe_or_inconsistent_store_cannot_hide_attempts(tmp_path: Path, problem: str) -> None:
    receipt = record_request(tmp_path, REQ)
    begin_attempt(tmp_path, receipt)
    path = tmp_path / NAME
    if problem == "journal":
        (tmp_path / (NAME + "-journal")).write_bytes(b"recovery")
    elif problem == "symlink":
        saved = path.rename(tmp_path / "saved")
        path.symlink_to(saved)
    else:
        with closing(sqlite3.connect(path)) as db, db:
            if problem == "schema":
                db.execute("PRAGMA user_version=9")
            else:
                db.execute("UPDATE attempts SET receipt=?", (uuid4().hex,))
    assert read_snapshot(tmp_path) is None


@pytest.mark.parametrize("damage", ["header", "frame", "truncated"])
def test_damage_to_uncheckpointed_attempt_is_unavailable(tmp_path: Path, damage: str) -> None:
    receipt = record_request(tmp_path, REQ)
    second = record_request(tmp_path, Request("project", "second", "lead", "profile", "Fixture"))
    path = tmp_path / NAME
    copied = tmp_path / "copy"
    copied.mkdir()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("BEGIN")
        writer.execute("SELECT receipt FROM requests").fetchall()
        attempt = begin_attempt(tmp_path, receipt)
        later = begin_attempt(tmp_path, second)
        for name in (NAME, NAME + "-wal"):
            shutil.copy2(tmp_path / name, copied / name)
    assert {r["attempt"] for r in snapshot(copied)["attempts"]} == {attempt.id, later.id}
    wal = copied / (NAME + "-wal")
    data = bytearray(wal.read_bytes())
    if damage == "truncated":
        data.pop()
    else:
        data[0 if damage == "header" else -1] ^= 1
    wal.write_bytes(data)
    assert read_snapshot(copied) is None
    assert wal.read_bytes() == data


@pytest.mark.parametrize("conflict", ["agent", "harness", "token"])
def test_start_marker_must_agree_with_pins(worker: Worker, conflict: str) -> None:
    attempt = worker.attempt
    marker = attempt[:8] if worker.harness == "codex" else attempt
    with transaction(worker.directory, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)",
            (attempt, "worker", worker.harness, marker),
        )
    assert snapshot(worker.directory)["attempts"][0]["start_marked"] is True
    with transaction(worker.directory, initialize=False) as db:
        if conflict == "agent":
            db.execute("UPDATE attempt_starts SET agent='other'")
        elif conflict == "harness":
            other = "pi" if worker.harness == "codex" else "codex"
            token = attempt if other == "pi" else attempt[:8]
            db.execute("UPDATE attempt_starts SET harness=?, token=?", (other, token))
        else:
            db.execute("UPDATE attempt_starts SET token='invalid'")
    assert read_snapshot(worker.directory) is None


@pytest.mark.parametrize("harness", ["pi", "claude"])
def test_readiness_requires_its_requested_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    worker = Worker(tmp_path, harness, monkeypatch)
    assert worker.check().state == "waiting" and worker.answer().state == "ready"
    with transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET session=?", (str(uuid4()),))
    assert read_snapshot(tmp_path) is None


def test_finished_attempt_with_unverified_readiness_is_unavailable(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    finish_worker(worker, monkeypatch)
    with transaction(worker.directory, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET answered=0")
    assert read_snapshot(worker.directory) is None


def test_verified_readiness_without_a_pinned_launch_is_unavailable(worker: Worker) -> None:
    assert worker.check().state == "waiting" and worker.answer().state == "ready"
    with transaction(worker.directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_processes")
        db.execute("DELETE FROM attempt_launches")
    assert read_snapshot(worker.directory) is None


def test_start_schema_requires_both_tables(tmp_path: Path) -> None:
    begin_attempt(tmp_path, record_request(tmp_path, REQ))
    with transaction(tmp_path, initialize=False) as db:
        db.execute(STARTS)
    assert read_snapshot(tmp_path) is None


def test_attempt_tables_without_attempts_are_unavailable(tmp_path: Path) -> None:
    record_request(tmp_path, REQ)
    with transaction(tmp_path, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
    assert read_snapshot(tmp_path) is None


def test_codex_launch_id_must_match_start_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    marker = worker.attempt[:8]
    with transaction(tmp_path, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)",
            (worker.attempt, "worker", "codex", marker),
        )
        different_id = f"{int(marker, 16) ^ 1:08x}"
        db.execute("UPDATE attempt_launches SET launch_id=?", (different_id,))
    assert read_snapshot(tmp_path) is None


def test_start_roots_stay_with_their_own_role_and_attempt(tmp_path: Path) -> None:
    pi = begin_attempt(tmp_path, record_request(tmp_path, REQ)).id
    codex = begin_attempt(
        tmp_path,
        record_request(tmp_path, Request("project", "second", "lead", "profile", "Fixture")),
    ).id
    with transaction(tmp_path, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.executemany(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)",
            [(pi, "first", "pi", pi), (codex, "second", "codex", codex[:8])],
        )
        db.executemany(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            [(pi, "pi", 31, 170), (codex, "codex-server", 32, 180)],
        )
    partial = snapshot(tmp_path)
    starts = {r["attempt"]: r["start"] for r in partial["attempts"]}
    assert starts == {
        pi: {
            "harness": "pi",
            "agent": "first",
            "token": pi,
            "roots": {"pi": {"pid": 31, "started_at": 170}},
        },
        codex: {
            "harness": "codex",
            "agent": "second",
            "token": codex[:8],
            "roots": {"codex-server": {"pid": 32, "started_at": 180}},
        },
    }
    assert all(
        r["launch_key"] is None and r["native_session_id"] is None for r in partial["attempts"]
    )
    with transaction(tmp_path, initialize=False) as db:
        db.execute("INSERT INTO attempt_roots VALUES (?,?,?,?)", (codex, "codex-terminal", 33, 190))
    complete = snapshot(tmp_path)
    assert complete["version"] != partial["version"]
    [row] = [r for r in complete["attempts"] if r["attempt"] == codex]
    assert row["start"]["roots"] == {
        "codex-server": {"pid": 32, "started_at": 180},
        "codex-terminal": {"pid": 33, "started_at": 190},
    }
    assert row["state"] == "unknown"


@pytest.mark.parametrize("role,pid,stamp", [("pi", 22, 400), ("codex-terminal", 21, 400)])
def test_contradictory_roots_make_snapshot_unavailable(
    tmp_path: Path, role: str, pid: int, stamp: int
) -> None:
    attempt = begin_attempt(tmp_path, record_request(tmp_path, REQ)).id
    with transaction(tmp_path, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)", (attempt, "worker", "codex", attempt[:8])
        )
        db.executemany(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            [(attempt, "codex-server", 21, 400), (attempt, role, pid, stamp)],
        )
    assert read_snapshot(tmp_path) is None


def test_elapsed_deadline_stays_pending_until_writer_records_failure(worker: Worker) -> None:
    assert worker.check().state == "waiting"
    with transaction(worker.directory, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET deadline=1")
    pending = snapshot(worker.directory)
    [row] = pending["attempts"]
    assert (row["readiness"], row["native_session_id"], row["readiness_deadline"]) == (
        "pending",
        None,
        1,
    )
    assert worker.check().state == "failed"
    failed = snapshot(worker.directory)
    assert failed["version"] != pending["version"]
    assert failed["attempts"] == [row | {"readiness": "failed"}]


def test_empty_readiness_failure_is_inconsistent(worker: Worker) -> None:
    assert worker.check().state == "waiting"
    with transaction(worker.directory, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET failure=' '")
    assert read_snapshot(worker.directory) is None


def test_invalid_readiness_deadline_makes_evidence_unavailable(worker: Worker) -> None:
    assert worker.check().state == "waiting"
    with transaction(worker.directory, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET deadline=0")
    assert read_snapshot(worker.directory) is None


def test_each_attempt_carries_its_lead_and_the_pull_requests_it_claimed(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = worker.directory
    other_receipt = record_request(directory, Request("second", "work", "boss", "profile", "Brief"))
    other = begin_attempt(directory, other_receipt).id
    before = snapshot(directory)
    with transaction(directory, initialize=False) as db:
        db.execute(PULLS)
    assert snapshot(directory)["attempts"] == before["attempts"]
    with transaction(directory, initialize=False) as db:
        db.executemany(
            "INSERT INTO attempt_pulls(repo, number, attempt_id) VALUES(?,?,?)",
            [
                ("example/project", 13, worker.attempt),
                ("example/second", 7, other),
                ("example/project", 12, worker.attempt),
            ],
        )
    claimed = snapshot(directory)
    assert claimed["version"] != before["version"]
    held = [
        {"repo": "example/project", "number": 12},
        {"repo": "example/project", "number": 13},
    ]
    assert {row["attempt"]: (row["lead"], row["pulls"]) for row in claimed["attempts"]} == {
        worker.attempt: ("lead", held),
        other: ("boss", [{"repo": "example/second", "number": 7}]),
    }
    finish_worker(worker, monkeypatch)
    [finished] = [r for r in snapshot(directory)["attempts"] if r["attempt"] == worker.attempt]
    assert (finished["state"], finished["pulls"]) == ("finish_requested", held)


@pytest.mark.parametrize("problem", ["repo", "number", "attempt", "lead"])
def test_an_invalid_claim_or_lead_makes_the_snapshot_unavailable(
    tmp_path: Path, problem: str
) -> None:
    attempt = begin_attempt(tmp_path, record_request(tmp_path, REQ)).id
    row = {
        "repo": ("Example/Project", 12, attempt),
        "number": ("example/project", 0, attempt),
        "attempt": ("example/project", 12, uuid4().hex),
        "lead": ("example/project", 12, attempt),
    }[problem]
    with transaction(tmp_path, initialize=False) as db:
        db.execute("CREATE TABLE attempt_pulls (repo TEXT, number INTEGER, attempt_id TEXT) STRICT")
        db.execute("INSERT INTO attempt_pulls VALUES(?,?,?)", ("example/project", 12, attempt))
    assert snapshot(tmp_path)["attempts"][0]["pulls"] == [{"repo": "example/project", "number": 12}]
    with transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE attempt_pulls SET repo=?, number=?, attempt_id=?", row)
        if problem == "lead":
            db.execute("UPDATE requests SET lead='Not A Name'")
    assert read_snapshot(tmp_path) is None


def test_a_recorded_drop_shows_on_its_attempt_only(tmp_path: Path) -> None:
    dropped = begin_attempt(tmp_path, record_request(tmp_path, REQ)).id
    other = begin_attempt(
        tmp_path, record_request(tmp_path, Request("project", "more", "lead", "profile", "Fixture"))
    ).id
    with transaction(tmp_path, initialize=False) as db:
        db.execute(DROPS)
    assert [row["dropped"] for row in snapshot(tmp_path)["attempts"]] == [False, False]
    with transaction(tmp_path, initialize=False) as db:
        db.execute("INSERT INTO attempt_drops VALUES(?,?,?)", (dropped, uuid4().hex, "Withdrawn"))
    assert {row["attempt"]: row["dropped"] for row in snapshot(tmp_path)["attempts"]} == {
        dropped: True,
        other: False,
    }
