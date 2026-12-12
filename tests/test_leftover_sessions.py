import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold import cli, launch_records, leftover_sessions, store
from slimemold.health import JOBS
from slimemold.launch_records import Kind
from slimemold.self_exit import Process

NOW = 1_800_000_900
START = NOW - 400
OLD = "f0a00001"
NEW = "f0a00002"
PI = "a" * 32
AGENT = "example"
SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
INSERT INTO meta VALUES ('schema_version', '3');
CREATE TABLE bindings (
    agent TEXT PRIMARY KEY,
    harness TEXT,
    state TEXT,
    session_id TEXT,
    pid INTEGER,
    app_server_pid INTEGER,
    process_started_at TEXT
);
"""
BIND = "INSERT OR REPLACE INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?)"


def process(pid: int, started: int, parent: int = 1) -> Process:
    return Process(parent, datetime.fromtimestamp(started, UTC), f"fixture-{pid}")


def identities(*pids: int, started: int = START) -> list[dict[str, int]]:
    return [{"pid": pid, "started_at": started} for pid in pids]


def finding_id(harness: str, owner: int) -> str:
    return f"{AGENT}.{harness}.{owner:032x}"


def binding(
    harness: str, state: str, pid: int | None, session: str | None, *, agent: str = AGENT
) -> tuple[object, ...]:
    stamp = (
        datetime.fromtimestamp(START, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if pid is not None
        else None
    )
    return (
        agent,
        harness,
        state,
        session,
        None if harness == "codex" else pid,
        pid if harness == "codex" else None,
        stamp,
    )


@dataclass
class Fleet:
    root: Path
    table: dict[int, Process] = field(default_factory=dict)

    @property
    def clock(self) -> Path:
        return self.root / "slimemold/clock"

    @property
    def directory(self) -> Path:
        return self.clock / "launches"

    @property
    def database(self) -> Path:
        return self.root / "bellhop/bellhop.sqlite"

    def bind(
        self,
        harness: str,
        state: str,
        pid: int | None = None,
        session: str | None = None,
        *,
        agent: str = AGENT,
    ) -> None:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(BIND, binding(harness, state, pid, session, agent=agent))

    def member(
        self,
        launch_id: str,
        kind: Kind,
        owner: int,
        *,
        started: int = START,
        session: str | None = None,
    ) -> tuple[launch_records.Launch, launch_records.Member]:
        child = owner if kind is Kind.PI else owner + 1
        self.table[owner] = process(owner, started)
        if child != owner:
            self.table[child] = process(child, started, owner)
        launch = launch_records.Launch(AGENT, launch_id, self.directory)
        member = launch_records.Member(kind, f"{owner:032x}", owner, child, session)
        launch_records.started(launch, member, self.table)
        return launch, member

    def codex(
        self, launch_id: str, owner: int
    ) -> tuple[launch_records.Launch, launch_records.Member]:
        server = self.member(launch_id, Kind.CODEX_SERVER, owner)
        self.member(launch_id, Kind.CODEX_TERMINAL, owner + 2)
        return server

    def inspect(self) -> dict[str, object]:
        return leftover_sessions.inspect(self.directory, self.database, NOW)


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    result = Fleet(tmp_path, {os.getpid(): process(os.getpid(), NOW)})
    result.database.parent.mkdir()
    with closing(sqlite3.connect(result.database)) as db:
        db.executescript(SCHEMA)
    result.database.chmod(0o600)
    monkeypatch.setattr(leftover_sessions, "processes", lambda: result.table)
    return result


def test_bound_codex_pair_is_one_launch_and_interactive_processes_are_ignored(fleet: Fleet) -> None:
    fleet.codex(NEW, 40)
    fleet.bind("codex", "live", 41, "codex-thread")
    fleet.table[80] = Process(1, datetime.fromtimestamp(START, UTC), "codex")
    assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}


def test_only_the_other_codex_launch_is_a_duplicate(fleet: Fleet) -> None:
    fleet.codex(OLD, 20)
    fleet.codex(NEW, 40)
    fleet.bind("codex", "live", 41, "codex-thread")
    assert fleet.inspect() == {
        "status": "ok",
        "issues": [],
        "findings": [
            {
                "id": finding_id("codex", 20),
                "agent": AGENT,
                "harness": "codex",
                "launch_id": OLD,
                "session_id": None,
                "reason": "duplicate",
                "processes": identities(20, 21, 22, 23),
            }
        ],
    }


@pytest.mark.parametrize("state", [None, "failed"], ids=["no-binding", "failed-start"])
def test_managed_live_process_without_a_binding_is_reported(
    fleet: Fleet, state: str | None
) -> None:
    fleet.member(PI, Kind.PI, 20, session="native-pi")
    if state is not None:
        fleet.bind("pi", state, 20, "native-pi")
    assert fleet.inspect() == {
        "status": "ok",
        "issues": [],
        "findings": [
            {
                "id": finding_id("pi", 20),
                "agent": AGENT,
                "harness": "pi",
                "launch_id": PI,
                "session_id": "native-pi",
                "reason": "unbound",
                "processes": identities(20),
            }
        ],
    }


@pytest.mark.parametrize(("end_observed", "reason"), [(True, "ended"), (False, "unbound")])
def test_surviving_terminal_needs_verified_server_exit_for_ended(
    fleet: Fleet, end_observed: bool, reason: str
) -> None:
    launch, server = fleet.codex(OLD, 20)
    if end_observed:
        launch_records.ended(launch, server, NOW - 9)
    del fleet.table[20], fleet.table[21]
    result = fleet.inspect()
    assert result["findings"] == [
        {
            "id": finding_id("codex", 20),
            "agent": AGENT,
            "harness": "codex",
            "launch_id": OLD,
            "session_id": None,
            "reason": reason,
            "processes": identities(22, 23),
        }
    ]


def test_finding_identity_survives_a_change_of_reason_and_live_processes(fleet: Fleet) -> None:
    launch, server = fleet.codex(OLD, 20)
    fleet.codex(NEW, 40)
    fleet.bind("codex", "live", 41, "replacement")
    before = fleet.inspect()["findings"]
    assert isinstance(before, list)
    assert [(item["id"], item["reason"]) for item in before] == [
        (finding_id("codex", 20), "duplicate")
    ]
    launch_records.ended(launch, server, NOW - 10)
    del fleet.table[21]
    after = fleet.inspect()["findings"]
    assert isinstance(after, list)
    assert [(item["id"], item["reason"], item["processes"]) for item in after] == [
        (before[0]["id"], "ended", identities(20, 22, 23))
    ]


def test_terminal_exit_does_not_end_the_bound_codex_server(fleet: Fleet) -> None:
    fleet.member(OLD, Kind.CODEX_SERVER, 20)
    launch, terminal = fleet.member(OLD, Kind.CODEX_TERMINAL, 22)
    launch_records.ended(launch, terminal, NOW - 15)
    del fleet.table[22], fleet.table[23]
    fleet.bind("codex", "live", 21, "codex-thread")
    assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}


def test_pi_session_switch_is_still_the_bound_process(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20, session="before-switch")
    fleet.bind("pi", "live", 20, "after-switch")
    assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}


def test_pid_reuse_is_not_a_live_match(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.table[20] = process(20, START + 1)
    assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}


def test_a_binding_from_another_process_generation_does_not_cover_a_launch(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20, started=START + 1)
    fleet.bind("pi", "live", 20, "prior-generation")
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["unmatched_live_binding"],
        "findings": [],
    }


def test_pre_recorder_binding_is_incomplete_not_a_clean_inventory(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.table[40] = process(40, START)
    fleet.bind("pi", "live", 40, "legacy-launch")
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["unmatched_live_binding"],
        "findings": [],
    }


def test_generation_bound_to_another_agent_is_not_reported_unbound(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.bind("pi", "live", 20, "adopted-session", agent="other-agent")
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["binding_conflict", "unmatched_live_binding"],
        "findings": [],
    }


def test_missing_codex_partner_does_not_hide_a_proven_unbound_member(fleet: Fleet) -> None:
    fleet.member(OLD, Kind.CODEX_TERMINAL, 20)
    result = fleet.inspect()
    assert (result["status"], result["issues"]) == ("partial", ["incomplete_codex_launch"])
    assert result["findings"] == [
        {
            "id": finding_id("codex", 20),
            "agent": AGENT,
            "harness": "codex",
            "launch_id": OLD,
            "session_id": None,
            "reason": "unbound",
            "processes": identities(20, 21),
        }
    ]


def test_terminal_exit_without_server_record_cannot_verify_the_session_end(fleet: Fleet) -> None:
    launch, terminal = fleet.member(OLD, Kind.CODEX_TERMINAL, 20)
    launch_records.ended(launch, terminal, NOW - 10)
    del fleet.table[21]
    findings = fleet.inspect()["findings"]
    assert isinstance(findings, list)
    assert [(item["reason"], item["processes"]) for item in findings] == [
        ("unbound", identities(20))
    ]


def test_reused_codex_token_with_two_generations_is_ambiguous(fleet: Fleet) -> None:
    fleet.codex(OLD, 20)
    fleet.codex(OLD, 40)
    del fleet.table[20], fleet.table[21], fleet.table[22], fleet.table[23]
    assert fleet.inspect() == {"status": "partial", "issues": ["ambiguous_launch"], "findings": []}


def test_reused_token_after_retention_has_a_distinct_alert_identity(fleet: Fleet) -> None:
    fleet.codex(OLD, 20)
    before = fleet.inspect()["findings"]
    assert isinstance(before, list)
    for expired in fleet.directory.iterdir():
        expired.unlink()
    del fleet.table[20], fleet.table[21], fleet.table[22], fleet.table[23]
    fleet.codex(OLD, 40)
    after = fleet.inspect()["findings"]
    assert isinstance(after, list)
    assert [(item["launch_id"], item["id"]) for item in [*before, *after]] == [
        (OLD, finding_id("codex", 20)),
        (OLD, finding_id("codex", 40)),
    ]


def test_codex_members_started_in_different_launch_windows_withhold_verdict(fleet: Fleet) -> None:
    fleet.member(OLD, Kind.CODEX_SERVER, 20, started=START - 600)
    del fleet.table[20], fleet.table[21]
    fleet.member(OLD, Kind.CODEX_TERMINAL, 40)
    assert fleet.inspect() == {"status": "partial", "issues": ["ambiguous_launch"], "findings": []}


def test_competing_records_for_the_same_generation_are_ambiguous(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.member("b" * 32, Kind.PI, 20)
    assert fleet.inspect() == {"status": "partial", "issues": ["ambiguous_process"], "findings": []}


def test_a_terminal_started_after_the_server_ended_is_an_ambiguous_pair(fleet: Fleet) -> None:
    launch, server = fleet.member(OLD, Kind.CODEX_SERVER, 20)
    launch_records.ended(launch, server, START + 1)
    del fleet.table[20], fleet.table[21]
    fleet.member(OLD, Kind.CODEX_TERMINAL, 40, started=START + 2)
    assert fleet.inspect() == {"status": "partial", "issues": ["ambiguous_launch"], "findings": []}


def test_start_in_progress_suppresses_the_finding(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.bind("pi", "starting", session="native-pi")
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["launch_in_progress"],
        "findings": [],
    }


def test_start_in_progress_withholds_even_a_prior_member_end(fleet: Fleet) -> None:
    launch, member = fleet.member(PI, Kind.CLAUDE, 20)
    launch_records.ended(launch, member, NOW - 10)
    del fleet.table[21]
    fleet.bind("claude", "starting", session="replacement")
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["launch_in_progress"],
        "findings": [],
    }


def test_young_unbound_launch_is_still_settling(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20, started=NOW - 3)
    assert fleet.inspect() == {"status": "partial", "issues": ["launch_settling"], "findings": []}


def test_late_marker_does_not_report_normal_cleanup_as_a_leftover(fleet: Fleet) -> None:
    launch, member = fleet.member(PI, Kind.CLAUDE, 20)
    launch_records.ended(launch, member, NOW - 1)
    del fleet.table[21]
    assert fleet.inspect() == {"status": "partial", "issues": ["launch_settling"], "findings": []}


def test_pi_entering_process_exit_is_still_settling(fleet: Fleet) -> None:
    launch, member = fleet.member(PI, Kind.PI, 20)
    launch_records.ended(launch, member, NOW - 1)
    assert fleet.inspect() == {"status": "partial", "issues": ["launch_settling"], "findings": []}


@pytest.mark.parametrize("changed", ["binding", "record"])
def test_changes_during_sampling_withhold_the_report(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    launch, member = fleet.member(PI, Kind.PI, 20)

    def sample() -> dict[int, Process]:
        if changed == "binding":
            fleet.bind("pi", "live", 20, "now-bound")
        else:
            launch_records.ended(launch, member, NOW)
        return fleet.table

    monkeypatch.setattr(leftover_sessions, "processes", sample)
    assert fleet.inspect() == {"status": "partial", "issues": ["inventory_changed"], "findings": []}


def test_unreadable_record_is_partial_without_echoing_its_contents(fleet: Fleet) -> None:
    launch, member = fleet.member(PI, Kind.PI, 20)
    launch.file(member).write_text("not JSON: fixture-private-content")
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["unreadable_launch_record"],
        "findings": [],
    }


def test_end_worker_before_start_record_does_not_invent_an_end(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(OLD, Kind.CODEX_TERMINAL, 22)
    monkeypatch.setenv(launch_records.AGENT, AGENT)
    monkeypatch.setenv(launch_records.LAUNCH, OLD)
    monkeypatch.setenv("XDG_STATE_HOME", str(fleet.root))
    args = [Kind.CODEX_SERVER, f"{20:032x}", "20", "21"]
    launch_records.main(["end", *args])
    fleet.member(OLD, Kind.CODEX_SERVER, 20)
    del fleet.table[21]
    findings = fleet.inspect()["findings"]
    assert isinstance(findings, list)
    assert [(item["reason"], item["processes"]) for item in findings] == [
        ("unbound", identities(20, 22, 23))
    ]


def test_end_marker_cannot_precede_its_recorded_start(fleet: Fleet) -> None:
    launch, server = fleet.codex(OLD, 20)
    launch_records.ended(launch, server, START - 1)
    del fleet.table[20], fleet.table[21]
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["unreadable_launch_record"],
        "findings": [],
    }


def test_absent_record_directory_is_unavailable_without_creating_it(fleet: Fleet) -> None:
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["launch_records_unavailable"],
        "findings": [],
    }
    assert not fleet.directory.exists()


def test_missing_binding_store_is_not_an_empty_binding_inventory(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.database.unlink()
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["binding_snapshot_unavailable"],
        "findings": [],
    }
    assert list(fleet.database.parent.iterdir()) == []


def test_incomplete_process_sample_is_unavailable(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    del fleet.table[os.getpid()]
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["process_snapshot_unavailable"],
        "findings": [],
    }


def test_timed_out_process_sample_is_unavailable(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)

    def timed_out() -> dict[int, Process]:
        raise subprocess.TimeoutExpired("ps", 3)

    monkeypatch.setattr(leftover_sessions, "processes", timed_out)
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["process_snapshot_unavailable"],
        "findings": [],
    }


def files(path: Path) -> dict[str, bytes]:
    return {entry.name: entry.read_bytes() for entry in path.iterdir()}


def test_closed_wal_read_does_not_create_sidecars(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    with closing(sqlite3.connect(fleet.database)) as db:
        db.execute("PRAGMA journal_mode = WAL")
    before = files(fleet.database.parent)
    assert fleet.inspect()["findings"] == [
        {
            "id": finding_id("pi", 20),
            "agent": AGENT,
            "harness": "pi",
            "launch_id": PI,
            "session_id": None,
            "reason": "unbound",
            "processes": identities(20),
        }
    ]
    assert files(fleet.database.parent) == before


def test_active_wal_read_sees_committed_binding_without_touching_live_store(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    root = fleet.database.parent
    with closing(sqlite3.connect(fleet.database)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        with db:
            db.execute(BIND, binding("pi", "live", 20, "live-in-wal"))
        before = files(root)
        timestamps = {path.name: path.stat().st_ctime_ns for path in root.iterdir()}
        assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}
        assert files(root) == before
        assert {path.name: path.stat().st_ctime_ns for path in root.iterdir()} == timestamps


def test_active_wal_changing_during_copy_withholds_the_report(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)
    copy = leftover_sessions.copy_snapshot_file
    with closing(sqlite3.connect(fleet.database)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        with db:
            db.execute(BIND, binding("pi", "failed", None, None))

        def copy_then_commit(
            path: Path, target: Path, source: leftover_sessions.FileVersion
        ) -> None:
            copy(path, target, source)
            if path.name.endswith("-wal"):
                with db:
                    db.execute(BIND, binding("pi", "live", 20, "new-commit"))

        monkeypatch.setattr(leftover_sessions, "copy_snapshot_file", copy_then_commit)
        assert fleet.inspect() == {
            "status": "unavailable",
            "issues": ["binding_snapshot_unavailable"],
            "findings": [],
        }


def test_nonempty_rollback_journal_withholds_without_repairing(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    journal = fleet.database.with_name(fleet.database.name + "-journal")
    journal.write_bytes(b"pending transaction fixture")
    journal.chmod(0o600)
    before = files(fleet.database.parent)
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["binding_snapshot_unavailable"],
        "findings": [],
    }
    assert files(fleet.database.parent) == before


def test_oversized_binding_snapshot_withholds_the_report(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)
    monkeypatch.setattr(leftover_sessions, "STORE_LIMIT", fleet.database.stat().st_size - 1)
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["binding_snapshot_unavailable"],
        "findings": [],
    }


def test_truncated_findings_are_explicitly_partial(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.member("b" * 32, Kind.PI, 40)
    monkeypatch.setattr(leftover_sessions, "FINDING_LIMIT", 1)
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["finding_limit"],
        "findings": [
            {
                "id": finding_id("pi", 20),
                "agent": AGENT,
                "harness": "pi",
                "launch_id": PI,
                "session_id": None,
                "reason": "unbound",
                "processes": identities(20),
            }
        ],
    }


def healthy_history(path: Path) -> None:
    with closing(store.connect(path)) as db:
        for job in JOBS:
            start = {"job": job, "service": True, "version": "0.2.0", "pid": 1}
            store.append(db, store.Entry(NOW - 10, job, None, "run-start", start))
            store.append(db, store.Entry(NOW - 9, job, None, "run-finish", {"exit": 0}))


def test_health_cli_leftovers_do_not_change_job_or_exit_verdicts(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy_history(fleet.clock / store.NAME)
    monkeypatch.setenv("XDG_STATE_HOME", str(fleet.root))
    monkeypatch.setattr(time, "time", lambda: NOW)
    before_state = files(fleet.clock)
    args = ["health", "--json", "--launchd-label", "no.such.label"]
    assert cli.main(args) == 0
    before = json.loads(capsys.readouterr().out)
    assert before.pop("leftover_sessions")["status"] == "unavailable"
    fleet.member(PI, Kind.PI, 20)
    assert cli.main(args) == 0
    after = json.loads(capsys.readouterr().out)
    findings = after.pop("leftover_sessions")["findings"]
    assert [(item["agent"], item["reason"]) for item in findings] == [(AGENT, "unbound")]
    assert after == before
    assert (fleet.clock / store.NAME).read_bytes() == before_state[store.NAME]


def test_health_cli_does_not_join_different_state_roots(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    isolated = fleet.root / "other-clock"
    healthy_history(isolated / store.NAME)
    fleet.member(PI, Kind.PI, 20)
    monkeypatch.setenv("XDG_STATE_HOME", str(fleet.root))
    monkeypatch.setattr(time, "time", lambda: NOW)
    args = ["health", "--json", "--state-dir", str(isolated), "--launchd-label", "no.such.label"]
    assert cli.main(args) == 0
    assert "leftover_sessions" not in json.loads(capsys.readouterr().out)
