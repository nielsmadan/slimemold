import errno
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from signal import SIGTERM
from types import SimpleNamespace

import pytest

from fixtures.dispatch_fixture import STAMP, Worker
from slimemold import cli
from slimemold.diagnostics import resource_case_evidence, resource_cases, resource_history
from slimemold.diagnostics import resource_cases_store as store
from slimemold.diagnostics import resource_recorded_run as recorded
from slimemold.diagnostics.resource_lifetime import CheckResult, Lifetime
from slimemold.runtime import launch_records
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation, member
from slimemold.runtime.resource_sample import ProcessReading, Sample
from slimemold.spores import attempt_exit, attempt_finish, attempt_readiness, attempt_start
from slimemold.spores.dispatch import transaction

BOOT = "fixture-boot"
START = int(STAMP.timestamp())
SUPERVISOR = 106
TARGET = 107
KEY = BOOT, TARGET, START * 1_000_000 + TARGET


@dataclass
class Fleet:
    worker: Worker
    bindings: Path
    procs: dict[int, ProcessReading]
    at: int

    @property
    def history(self) -> Path:
        return self.worker.directory / "resources/readings.sqlite3"

    @property
    def launcher(self) -> launch_records.Launch:
        return launch_records.Launch(
            "worker", self.worker.attempt[:8], self.worker.directory / "launches"
        )

    def sample(self) -> Sample:
        return Sample(
            BOOT,
            self.at,
            float(self.at - START),
            "normal",
            tuple(self.procs.values()),
            {},
            (),
            awake=float(self.at - START),
            complete_uid=os.getuid(),
        )

    def read(self, pid: int) -> ProcessReading:
        if pid not in self.procs:
            raise OSError(errno.ESRCH, "process exited")
        return self.procs[pid]

    def observe(self, pid: int, *, boot: str, started_us: int, uid: int) -> Lifetime | None:
        current = self.read(pid)
        if boot == BOOT and (started_us, uid) == (current.started_us, current.uid):
            return Lifetime(BOOT, pid, started_us, uid, pid + 100)
        return None

    def check(self, life: Lifetime) -> CheckResult:
        current = self.procs.get(life.pid)
        if current is None or current.started_us != life.started_us:
            return "gone"
        return "live" if life.version == life.pid + 100 else "unavailable"

    def register(self, generation: store.Generation = KEY) -> recorded.RecordedRun:
        return recorded.register(
            self.history, generation, launch_dir=self.launcher.directory, bindings=self.bindings
        )

    def end(self, *, except_role: Kind | None = None) -> None:
        self.at += 60
        self.procs = {TARGET: replace(self.procs[TARGET], parent=1)}
        for path in self.launcher.directory.iterdir():
            saved = member(path)
            if saved.kind is not except_role:
                item = launch_records.Member(
                    saved.kind, saved.nonce, saved.owner.pid, saved.harness_process.pid
                )
                launch_records.ended(self.launcher, item, self.at)

    def verify(self, record: recorded.RecordedRun) -> resource_case_evidence.Verification:
        return recorded.verify(record, self.launcher.directory, self.bindings)


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    worker = Worker(tmp_path / "clock", "codex", monkeypatch, first_process=(104, STAMP))
    with transaction(worker.directory, initialize=False) as db:
        db.execute(attempt_start.STARTS)
        db.execute(attempt_start.ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?, ?, ?, ?)",
            (worker.attempt, "worker", "codex", worker.attempt[:8]),
        )
        attempt_readiness.load_exchange(db, worker.attempt, START + 10)
    for role, pid in ((Kind.CODEX_SERVER, 103), (Kind.CODEX_TERMINAL, 113)):
        attempt_start.record_root(worker.directory, worker.attempt, role, Generation(pid, START))
    bindings = tmp_path / "bellhop.sqlite"
    with closing(sqlite3.connect(bindings)) as db:
        db.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta VALUES ('schema_version', '3');
            CREATE TABLE bindings (
                agent TEXT PRIMARY KEY, harness TEXT, state TEXT, session_id TEXT,
                pid INTEGER, app_server_pid INTEGER, process_started_at TEXT
            );
            """
        )
    bindings.chmod(0o600)
    procs = {
        pid: ProcessReading(
            pid, parent, START * 1_000_000 + pid, 0, 0, executable, os.getuid(), executable
        )
        for pid, parent, executable in (
            (103, 1, "python"),
            (104, 103, "python"),
            (105, 104, "codex"),
            (SUPERVISOR, 105, "python"),
            (TARGET, SUPERVISOR, "pytest"),
            (113, 1, "tmux"),
            (114, 113, "python"),
            (115, 114, "codex"),
        )
    }
    fixture = Fleet(worker, bindings, procs, START + 5)
    monkeypatch.setattr(os, "getppid", lambda: SUPERVISOR)
    monkeypatch.setattr(recorded, "collect", fixture.sample)
    monkeypatch.setattr(recorded, "observe", fixture.observe)
    monkeypatch.setattr(recorded, "check", fixture.check)
    monkeypatch.setattr(resource_case_evidence, "read_process", fixture.read)
    return fixture


def test_exact_workload_receipt_survives_reopen_and_verifies_the_unnamed_run(fleet: Fleet) -> None:
    run = fleet.register()
    assert run.attempt == fleet.worker.attempt
    assert run.task == "project/work"
    assert run.lifetime == fleet.observe(TARGET, boot=BOOT, started_us=KEY[2], uid=os.getuid())
    assert {root.pid for root in run.roots} == {103, 104, 105, 113, 114, 115}
    assert fleet.register() == run

    fleet.end()
    with store.readable(fleet.history) as db:
        assert db is not None
        saved = recorded.lookup(db, KEY)
    assert saved == run
    proof = fleet.verify(saved)
    assert proof.reason == "owner_absent"
    assert proof.end_evidence == f"recorded_run_end:{run.id}"
    assert proof.workload == (fleet.procs[TARGET],)
    assert proof.awake == fleet.sample().awake


@pytest.mark.parametrize("reason", ["wrong_parent", "prior_boot", "reused_pid", "protected"])
def test_registration_refuses_a_selector_outside_the_live_supervised_workload(
    fleet: Fleet, reason: str
) -> None:
    selection = KEY
    if reason == "wrong_parent":
        fleet.procs[TARGET] = replace(fleet.procs[TARGET], parent=105)
    elif reason == "prior_boot":
        selection = ("earlier-boot", *KEY[1:])
    elif reason == "reused_pid":
        fleet.procs[TARGET] = replace(fleet.procs[TARGET], started_us=KEY[2] + 1)
    else:
        fleet.procs[TARGET] = replace(fleet.procs[TARGET], executable="qemu-system-aarch64")

    with pytest.raises(ValueError, match="selected direct workload"):
        fleet.register(selection)
    with store.readable(fleet.history) as db:
        assert db is not None
        assert recorded.lookup(db, KEY) is None


def test_passed_startup_deadline_and_disappearance_without_full_launcher_end_are_unverified(
    fleet: Fleet,
) -> None:
    run = fleet.register()
    fleet.end(except_role=Kind.CODEX_TERMINAL)

    assert fleet.verify(run).reason == "owner_end_unverified"


def test_a_surviving_supervisor_prevents_verified_end(fleet: Fleet) -> None:
    run = fleet.register()
    supervisor = fleet.procs[SUPERVISOR]
    fleet.end()
    fleet.procs[SUPERVISOR] = replace(supervisor, parent=1)

    assert fleet.verify(run).reason == "owner_end_unverified"


def test_a_different_execution_of_the_same_process_remains_unverified(fleet: Fleet) -> None:
    run = fleet.register()
    fleet.end()
    changed = replace(run, lifetime=replace(run.lifetime, version=run.lifetime.version + 1))

    assert fleet.verify(changed).reason == "current_workload_unverified"


def test_registration_reports_a_retry_when_case_state_is_locked(fleet: Fleet) -> None:
    with store.locked(fleet.history), pytest.raises(ValueError, match="busy, retry"):
        fleet.register()


def test_registered_child_follows_its_dispatch_from_readiness_to_verified_exit(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = fleet.register()
    worker = fleet.worker
    monkeypatch.setattr(attempt_readiness, "time", SimpleNamespace(time=lambda: fleet.at))
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: worker.table)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    owner = ("worker", worker.sid, worker.attempt[:8])
    with pytest.raises(ValueError, match="one unnamed dispatched launch"):
        fleet.register()

    for _ in range(12):
        fleet.at += 60
        current = fleet.procs[TARGET]
        fleet.procs[TARGET] = replace(current, cpu_ns=current.cpu_ns + 54_000_000_000)
        assert resource_history.record(fleet.history, fleet.sample(), {TARGET: owner}, ())
    findings = resource_history.report(fleet.history)["findings"]
    assert isinstance(findings, list)
    (finding,) = [
        item
        for item in findings
        if item["kind"] == "process_cpu"
        and (item["boot"], item["process"]["pid"], item["process"]["started_us"]) == KEY
    ]
    monkeypatch.setattr(resource_cases, "check", fleet.check)
    monkeypatch.setattr(resource_cases, "boot_identity", lambda: BOOT)
    monkeypatch.setattr(resource_cases, "time", SimpleNamespace(time=lambda: fleet.at))

    def follow() -> dict[str, object]:
        return resource_cases.follow_case(
            fleet.history,
            finding["id"],
            launch_dir=fleet.launcher.directory,
            bindings=fleet.bindings,
            authorize=lambda: False,
        )

    fleet.procs[TARGET] = replace(fleet.procs[TARGET], parent=1)
    observation = fleet.verify(run)
    assert (observation.reason, observation.owner) == ("owner_live", owner)
    result = follow()
    assert result["status"] == "owner_live"
    assert result["owner"] == dict(zip(("agent", "session", "launch"), owner, strict=True))
    assert result["adoption"] is None

    receipt = attempt_finish.finish_attempt(
        worker.directory,
        attempt_finish.FinishReport("dropped", "Withdrawn", {"decision": "fixture decision"}),
        worker.call,
        lambda task: attempt_finish.Completion(
            task, attempt_finish.Dropped(task.lead, "fixture decision")
        ),
    )
    fleet.end(except_role=Kind.CODEX_TERMINAL)
    assert fleet.verify(run).reason == "owner_end_unverified"

    for pid in (104, 105, 114, 115):
        del worker.table[pid]
    assert attempt_exit.verify_exit(worker.directory, receipt).exited
    observation = fleet.verify(run)
    assert observation.reason == "owner_absent"
    assert observation.owner == owner
    assert observation.end_evidence == f"recorded_run_end:{run.id}"
    assert follow()["reason"] == "owner_adoption_grace"


def test_registered_child_flows_through_history_action_and_archived_case(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = fleet.register()
    fleet.end()
    monkeypatch.setattr(resource_cases, "check", fleet.check)
    monkeypatch.setattr(resource_cases, "boot_identity", lambda: BOOT)
    monkeypatch.setattr(resource_cases, "time", SimpleNamespace(time=lambda: fleet.at))
    monkeypatch.setattr(resource_cases, "boot_clocks", lambda: (fleet.at - START, fleet.at - START))
    sent: list[tuple[Lifetime, int]] = []

    def signal(lifetime: Lifetime, signum: int) -> str:
        sent.append((lifetime, signum))
        return "sent"

    monkeypatch.setattr(resource_cases, "signal_lifetime", signal)

    def minutes(count: int) -> None:
        for _ in range(count):
            fleet.at += 60
            current = fleet.procs[TARGET]
            fleet.procs[TARGET] = replace(current, cpu_ns=current.cpu_ns + 54_000_000_000)
            assert resource_history.record(fleet.history, fleet.sample(), {}, ())

    minutes(12)
    status = ["resources", "status", "--state-dir", str(fleet.worker.directory), "--json"]
    assert cli.main(status) == 0
    (finding,) = json.loads(capsys.readouterr().out)["findings"]
    ident = finding["id"]

    def follow() -> dict[str, object]:
        return resource_cases.follow_case(
            fleet.history,
            ident,
            launch_dir=fleet.launcher.directory,
            bindings=fleet.bindings,
            disposition="exclusive",
            evidence=run.id,
            authorize=lambda: True,
        )

    assert follow()["reason"] == "owner_adoption_grace"
    minutes(10)
    assert follow()["phase"] == "term_sent"
    assert sent == [(run.lifetime, SIGTERM)]
    del fleet.procs[TARGET]
    assert follow()["reason"] == "exit_after_signal_request"

    fleet.history.unlink()
    assert cli.main([*status, "--finding", ident]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["finding"] is None
    assert report["case"]["recorded_run"] == run.id
    assert report["case"]["status"] == "exited"
