import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, finish_worker
from slimemold.diagnostics import resource_workload
from slimemold.diagnostics.resource_case_evidence import member_name
from slimemold.diagnostics.resource_cases_store import Pin
from slimemold.diagnostics.resource_lifetime import Lifetime
from slimemold.diagnostics.resource_owners import Inventory, read_inventory
from slimemold.spores import attempt_exit
from slimemold.spores.dispatch import Request, record_request

BOOT = "e31df089-03da-4a56-886a-5ecbac087ff6"


@pytest.fixture
def bindings(tmp_path: Path) -> Path:
    path = tmp_path / "bellhop.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO meta VALUES ('schema_version', '3');"
            "CREATE TABLE bindings (agent TEXT PRIMARY KEY, harness TEXT, state TEXT, "
            "session_id TEXT, pid INTEGER, app_server_pid INTEGER, process_started_at TEXT);"
        )
    path.chmod(0o600)
    return path


def workload(worker: Worker, bindings: Path) -> tuple[Pin, Inventory, Path]:
    launches = worker.directory / "launches"
    inventory, issues = read_inventory(launches, bindings)
    assert inventory is not None, issues
    primary = next(item for item in inventory.members if item.harness_process.pid == worker.native)
    records = [item for item in inventory.members if item.key == primary.key]
    uid = os.getuid()
    life = Lifetime(BOOT, 9999, int(STAMP.timestamp()) * 1_000_000 + 900, uid, 13)
    roots = tuple(
        Lifetime(BOOT, entry.pid, entry.started_at * 1_000_000 + 100, uid, 12)
        for item in records
        for entry in sorted(item.generations)
    )
    names = tuple(sorted(map(member_name, records)))
    owner = primary.key[0], worker.sid, primary.key[2]
    return Pin(life, owner, int(STAMP.timestamp()) + 5, names, roots), inventory, launches


def test_run_reference_matches_recorded_member_and_launch(
    tmp_path: Path, bindings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(tmp_path / "clock", "pi", monkeypatch)
    pin, snapshot, launches = workload(worker, bindings)
    member_nonce = next(iter(snapshot.members)).nonce

    assert resource_workload.validate(f"run:{member_nonce}", pin, snapshot, launches)
    assert resource_workload.validate(f"run:{pin.owner[2]}", pin, snapshot, launches)


def test_codex_run_reference_uses_full_recorded_member_nonce(
    tmp_path: Path, bindings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(tmp_path / "clock", "codex", monkeypatch)
    pin, snapshot, launches = workload(worker, bindings)
    reference = "run:" + next(iter(snapshot.members)).nonce

    assert resource_workload.validate(reference, pin, snapshot, launches)

    with_wrong_boot = replace(pin.roots[0], boot="another-boot")
    assert not resource_workload.validate(
        reference, replace(pin, roots=(with_wrong_boot, *pin.roots[1:])), snapshot, launches
    )
    assert not resource_workload.validate(reference, replace(pin, members=()), snapshot, launches)


@pytest.mark.parametrize("reference", ["run:" + "a" * 32, "cb_0123456789ab", "f" * 32])
def test_message_or_unrelated_identifier_cannot_support_a_stop(
    tmp_path: Path, bindings: Path, monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    worker = Worker(tmp_path / "clock", "pi", monkeypatch)
    pin, snapshot, launches = workload(worker, bindings)

    assert not resource_workload.validate(reference, pin, snapshot, launches)


def test_dispatch_receipts_resolve_to_the_same_exited_attempt_and_exact_owner(
    tmp_path: Path, bindings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(tmp_path / "clock", "claude", monkeypatch)
    finish = finish_worker(worker, monkeypatch)
    pin, snapshot, launches = workload(worker, bindings)
    assert not resource_workload.validate(f"dispatch:{finish}", pin, snapshot, launches)

    monkeypatch.setattr(
        attempt_exit, "processes", lambda *, timeout=3: {os.getpid(): worker.table[os.getpid()]}
    )
    assert attempt_exit.verify_exit(worker.directory, finish).exited
    pin, snapshot, launches = workload(worker, bindings)

    for identifier in (worker.receipt, worker.attempt, finish):
        assert resource_workload.validate(f"dispatch:{identifier}", pin, snapshot, launches)
    unrelated = record_request(
        worker.directory, Request("project", "another", "lead", "profile", "New")
    )
    pin, snapshot, launches = workload(worker, bindings)

    assert not resource_workload.validate(f"dispatch:{unrelated}", pin, snapshot, launches)
    assert not resource_workload.validate(
        f"dispatch:{finish}",
        replace(pin, owner=(pin.owner[0], "another", pin.owner[2])),
        snapshot,
        launches,
    )


def test_dispatch_database_change_invalidates_the_previously_matched_reference(
    tmp_path: Path, bindings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(tmp_path / "clock", "pi", monkeypatch)
    finish = finish_worker(worker, monkeypatch)
    monkeypatch.setattr(
        attempt_exit, "processes", lambda *, timeout=3: {os.getpid(): worker.table[os.getpid()]}
    )
    assert attempt_exit.verify_exit(worker.directory, finish).exited
    pin, snapshot, launches = workload(worker, bindings)
    assert resource_workload.validate(f"dispatch:{finish}", pin, snapshot, launches)

    record_request(worker.directory, Request("project", "another", "lead", "profile", "New"))

    assert not resource_workload.validate(f"dispatch:{finish}", pin, snapshot, launches)
