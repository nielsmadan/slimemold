import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fixtures.dispatch_fixture import Worker, finish_worker
from slimemold.diagnostics import resource_owners
from slimemold.runtime import launch_records
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Binding, StoreVersion, member, snapshot_bindings
from slimemold.runtime.resource_sample import ProcessReading, Sample
from slimemold.runtime.self_exit import Process
from slimemold.spores.attempt_snapshot import Snapshot, read_snapshot
from slimemold.spores.dispatch import Request, record_request

START = 1_767_225_600
MICROSECOND = 1_000_000
TOKEN = "a" * 32
CODEX_LAUNCH = "abcd0123"
SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
INSERT INTO meta VALUES ('schema_version', '3');
CREATE TABLE bindings (
    agent TEXT PRIMARY KEY, harness TEXT, state TEXT, session_id TEXT,
    pid INTEGER, app_server_pid INTEGER, process_started_at TEXT
);
"""


@dataclass
class Fleet:
    clock: Path
    store: Path
    processes: dict[int, ProcessReading] = field(default_factory=dict)

    @property
    def launches(self) -> Path:
        return self.clock / "launches"

    def process(
        self, pid: int, parent: int, name: str, *, start: int = 0, uid: int | None = None
    ) -> None:
        self.processes[pid] = ProcessReading(
            pid,
            parent,
            START * MICROSECOND + start,
            0,
            0,
            name,
            os.getuid() if uid is None else uid,
        )

    def record(
        self,
        agent: str,
        token: str,
        kind: Kind,
        processes: tuple[int, int],
        session: str | None = None,
    ) -> Path:
        owner, child = processes
        launch = launch_records.Launch(agent, token, self.launches)
        item = launch_records.Member(kind, f"{owner:032x}", owner, child, session)
        table = {
            pid: Process(
                reading.parent,
                datetime.fromtimestamp(reading.started_us // MICROSECOND, UTC),
                reading.name,
            )
            for pid, reading in self.processes.items()
        }
        launch_records.started(launch, item, table)
        return launch.file(item)

    def bind(self, agent: str, kind: Kind, session: str, pid: int, *, state: str = "live") -> None:
        stamp = datetime.fromtimestamp(self.processes[pid].started_us // MICROSECOND, UTC)
        codex = kind is Kind.CODEX_SERVER
        with closing(sqlite3.connect(self.store)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    agent,
                    kind.harness,
                    state,
                    session,
                    None if codex else pid,
                    pid if codex else None,
                    stamp.isoformat(),
                ),
            )

    def pi(self, pid: int, parent: int, agent: str, session: str, *, token: str = TOKEN) -> Path:
        self.process(pid, parent, "pi", start=pid)
        path = self.record(agent, token, Kind.PI, (pid, pid), session)
        self.bind(agent, Kind.PI, session, pid)
        return path

    @property
    def sample(self) -> Sample:
        return Sample(
            "test-boot", START + 15, 60.0, "normal", tuple(self.processes.values()), {}, ()
        )

    def owners(self) -> resource_owners.Result:
        return resource_owners.owners(self.sample, self.launches, self.store)


@pytest.fixture
def fleet(tmp_path: Path) -> Fleet:
    result = Fleet(tmp_path / "clock", tmp_path / "bellhop.sqlite")
    with closing(sqlite3.connect(result.store)) as db:
        db.executescript(SCHEMA)
    result.store.chmod(0o600)
    result.process(1, 0, "init")
    return result


def test_current_owner_stops_at_unmanaged_and_human_boundaries(fleet: Fleet) -> None:
    fleet.process(2, 1, "tmux")
    fleet.pi(10, 2, "managed", "native")
    fleet.process(11, 10, "zsh", start=11)
    fleet.process(12, 11, "worker", start=12)
    fleet.process(20, 2, "codex", start=20)
    fleet.process(21, 20, "human-work", start=21)
    fleet.process(30, 11, "claude", start=30)
    fleet.process(31, 30, "unmanaged-work", start=31)
    fleet.process(40, 11, "login", start=40)
    fleet.process(41, 40, "human-work", start=41)
    fleet.process(50, 11, "privileged-helper", start=50, uid=os.getuid() + 1)
    fleet.process(51, 50, "shared-work", start=51)

    current, issues = fleet.owners()

    assert current == dict.fromkeys((10, 11, 12), ("managed", "native", TOKEN))
    assert issues == ("unverified_session_boundary",)


def test_unrecorded_binding_blocks_inheritance_to_node_and_its_workers(fleet: Fleet) -> None:
    fleet.pi(10, 1, "managed", "native")
    fleet.process(20, 10, "node", start=20)
    fleet.bind("unrecorded", Kind.PI, "other", 20)
    fleet.process(21, 20, "worker", start=21)

    assert fleet.owners() == (
        {10: ("managed", "native", TOKEN)},
        ("unmatched_live_binding", "unverified_session_boundary"),
    )


def test_nested_managed_launches_withhold_conflicting_subtree(fleet: Fleet) -> None:
    fleet.pi(10, 1, "outer", "outer-native")
    fleet.process(11, 10, "worker", start=11)
    fleet.pi(20, 11, "inner", "inner-native", token="b" * 32)
    fleet.process(21, 20, "worker", start=21)

    assert fleet.owners() == (
        dict.fromkeys((10, 11), ("outer", "outer-native", TOKEN)),
        ("nested_launch_conflict",),
    )


def test_ambiguous_generation_claims_withhold_both_launches(fleet: Fleet) -> None:
    fleet.pi(10, 1, "first", "native")
    fleet.record("second", "b" * 32, Kind.PI, (10, 10), "other")
    fleet.process(11, 10, "worker", start=11)

    assert fleet.owners() == ({}, ("ambiguous_process", "unmatched_live_binding"))


def test_duplicate_native_session_cannot_attribute_two_generations(fleet: Fleet) -> None:
    fleet.pi(10, 1, "first", "native")
    fleet.pi(20, 1, "second", "native", token="b" * 32)

    assert fleet.owners() == ({}, ("binding_conflict",))


def test_stale_process_number_does_not_inherit_the_old_owner(fleet: Fleet) -> None:
    fleet.pi(10, 1, "managed", "native")
    fleet.process(10, 1, "new-pi", start=MICROSECOND + 1)
    fleet.process(11, 10, "worker", start=MICROSECOND + 2)

    assert fleet.owners() == ({}, ("unmatched_live_binding",))


def test_launch_record_that_predates_same_second_pid_reuse_is_rejected(fleet: Fleet) -> None:
    path = fleet.pi(10, 1, "managed", "native")
    modified = (START * MICROSECOND + 25) * 1000
    os.utime(path, ns=(modified, modified))
    assert fleet.owners() == ({10: ("managed", "native", TOKEN)}, ())

    fleet.process(10, 1, "new-pi", start=50)

    assert fleet.owners() == ({}, ("launch_record_predates_process",))


def test_reparented_descendant_loses_current_ownership(fleet: Fleet) -> None:
    fleet.pi(10, 1, "managed", "native")
    fleet.process(11, 10, "worker", start=11)
    assert fleet.owners() == (dict.fromkeys((10, 11), ("managed", "native", TOKEN)), ())

    fleet.processes[11] = replace(fleet.processes[11], parent=1)

    assert fleet.owners() == ({10: ("managed", "native", TOKEN)}, ())


def test_missing_or_newer_parent_does_not_connect_a_worker_to_an_owner(fleet: Fleet) -> None:
    fleet.pi(10, 1, "managed", "native")
    fleet.process(11, 10, "reused-parent", start=25)
    fleet.process(12, 11, "older-worker", start=20)
    fleet.process(14, 13, "worker-with-missing-parent", start=30)
    fleet.process(16, 15, "cycle", start=40)
    fleet.process(15, 16, "cycle", start=40)

    assert fleet.owners() == (
        dict.fromkeys((10, 11), ("managed", "native", TOKEN)),
        ("process_ancestry_conflict",),
    )


def test_codex_pair_requires_both_roles_and_uses_the_native_binding(fleet: Fleet) -> None:
    fleet.process(10, 1, "server-adapter", start=10)
    fleet.process(11, 10, "codex", start=11)
    fleet.process(12, 11, "server-work", start=12)
    fleet.process(13, 10, "other-adapter-child", start=13)
    fleet.record("managed", CODEX_LAUNCH, Kind.CODEX_SERVER, (10, 11))
    fleet.bind("managed", Kind.CODEX_SERVER, "thread", 11)
    assert fleet.owners() == ({}, ("incomplete_codex_launch",))

    fleet.process(20, 1, "terminal-adapter", start=20)
    fleet.process(21, 20, "codex", start=21)
    fleet.process(22, 21, "terminal-work", start=22)
    fleet.record("managed", CODEX_LAUNCH, Kind.CODEX_TERMINAL, (20, 21))

    assert fleet.owners() == (
        dict.fromkeys((10, 11, 12, 20, 21, 22), ("managed", "thread", CODEX_LAUNCH)),
        (),
    )


def test_live_binding_must_agree_with_the_recorded_native_session(fleet: Fleet) -> None:
    fleet.pi(10, 1, "managed", "original-native")
    fleet.bind("managed", Kind.PI, "replacement-native", 10)

    assert fleet.owners() == ({}, ("binding_conflict",))


def test_codex_pair_with_a_reparented_member_is_unverified(fleet: Fleet) -> None:
    for pid, parent in ((10, 1), (11, 10), (20, 1), (21, 20)):
        fleet.process(pid, parent, "codex", start=pid)
    fleet.record("managed", CODEX_LAUNCH, Kind.CODEX_SERVER, (10, 11))
    fleet.record("managed", CODEX_LAUNCH, Kind.CODEX_TERMINAL, (20, 21))
    fleet.bind("managed", Kind.CODEX_SERVER, "thread", 11)
    fleet.processes[21] = replace(fleet.processes[21], parent=1)

    assert fleet.owners() == ({}, ("launch_ancestry_conflict",))


@pytest.mark.parametrize("harness", ["pi", "claude", "codex"])
def test_dispatch_worker_needs_verified_readiness_and_matching_pins(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    worker = Worker(fleet.clock, harness, monkeypatch)
    for pid, row in worker.table.items():
        fleet.process(pid, row.parent, row.executable, start=pid)
    assert fleet.owners() == ({}, ("dispatch_start_unverified",))

    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    token = member(next(fleet.launches.iterdir())).key[2]

    assert fleet.owners() == (
        dict.fromkeys(worker.table.keys() - {1}, ("worker", worker.sid, token)),
        (),
    )


def test_binding_snapshot_changed_during_attribution_is_withheld(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.pi(10, 1, "managed", "native")

    def snapshot(path: Path, *, retry: bool = False) -> tuple[StoreVersion, dict[str, Binding]]:
        seen = snapshot_bindings(path, retry=retry)
        fleet.bind("managed", Kind.PI, "changed", 10)
        return seen

    monkeypatch.setattr(resource_owners, "snapshot_bindings", snapshot)

    assert fleet.owners() == ({}, ("inventory_changed",))


def test_dispatch_snapshot_changed_during_attribution_is_withheld(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.pi(10, 1, "managed", "native")

    def snapshot(directory: Path, *, include_jobs: bool = False) -> Snapshot | None:
        assert include_jobs is True
        seen = read_snapshot(directory, include_jobs=include_jobs)
        record_request(directory, Request("project", "task", "lead", "profile", "Fixture"))
        return seen

    monkeypatch.setattr(resource_owners, "read_snapshot", snapshot)

    assert fleet.owners() == ({}, ("inventory_changed",))


def test_launch_record_removed_during_attribution_is_withheld(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = fleet.pi(10, 1, "managed", "native")

    def snapshot(store: Path, *, retry: bool = False) -> tuple[StoreVersion, dict[str, Binding]]:
        seen = snapshot_bindings(store, retry=retry)
        path.unlink()
        return seen

    monkeypatch.setattr(resource_owners, "snapshot_bindings", snapshot)

    assert fleet.owners() == ({}, ("inventory_changed",))


@pytest.mark.parametrize("phase", ["live", "finish_requested"])
def test_settled_attempt_with_all_processes_gone_has_no_owner_and_no_issue(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    worker = Worker(fleet.clock, "codex", monkeypatch)
    if phase == "finish_requested":
        finish_worker(worker, monkeypatch)
    else:
        assert worker.check().state == "waiting"
        assert worker.answer().state == "ready"
    assert fleet.owners() == ({}, ())


def test_attempt_with_partial_surviving_processes_keeps_dispatch_live_unverified(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(fleet.clock, "codex", monkeypatch)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    for pid in (20, 21):
        row = worker.table[pid]
        fleet.process(pid, row.parent, row.executable, start=pid)
    owners, issues = fleet.owners()
    assert owners == {}
    assert "dispatch_live_unverified" in issues
