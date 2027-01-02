import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from fixtures.dispatch_fixture import Worker, finish_worker
from slimemold import cli
from slimemold.commands import diagnostics as _cmd_diagnostics
from slimemold.diagnostics import leftover_alerts
from slimemold.diagnostics.health import JOBS
from slimemold.runtime import launch_records, leftover_sessions, store
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.self_exit import Process
from slimemold.sessions import leftover_inventory
from slimemold.spores import attempt_exit, attempt_readiness, dispatch
from slimemold.spores.attempt_snapshot import Version, read_snapshot, read_version
from slimemold.spores.attempt_start import ROOTS, STARTS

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

    def inspect(self, *, now: int = NOW) -> dict[str, object]:
        return leftover_inventory.inspect(self.directory, self.database, now)


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    result = Fleet(tmp_path, {os.getpid(): process(os.getpid(), NOW)})
    result.database.parent.mkdir()
    with closing(sqlite3.connect(result.database)) as db:
        db.executescript(SCHEMA)
    result.database.chmod(0o600)
    monkeypatch.setattr(leftover_inventory, "processes", lambda: result.table)
    return result


def test_alert_worker_reads_a_fixture_snapshot_and_leaves_no_copy(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 1_000_001)
    with closing(sqlite3.connect(fleet.database)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute(BIND, binding("pi", "failed", None, None))
        db.commit()
        before = {path: path.read_bytes() for path in fleet.database.parent.iterdir()}
        report = leftover_alerts.observe(
            fleet.directory, fleet.database, {"HOME": str(fleet.root), "PATH": "/usr/bin:/bin"}, 5
        )
        assert report == {"status": "ok", "issues": [], "findings": []}
        assert {path: path.read_bytes() for path in fleet.database.parent.iterdir()} == before
    assert list(fleet.clock.iterdir()) == [fleet.directory]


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


@pytest.mark.parametrize(
    ("kind", "harness", "pid", "session"),
    [
        pytest.param(Kind.CODEX_TERMINAL, "codex", 21, "thread", id="codex-terminal"),
        pytest.param(Kind.PI, "claude", 20, "wrong-harness", id="harness-mismatch"),
        pytest.param(Kind.PI, "pi", 20, None, id="missing-session"),
        pytest.param(Kind.CLAUDE, "claude", 20, "host-not-child", id="host-instead-of-child"),
    ],
)
def test_a_live_binding_must_match_the_recorded_native_process(
    fleet: Fleet, kind: Kind, harness: str, pid: int, session: str | None
) -> None:
    fleet.member(OLD if kind is Kind.CODEX_TERMINAL else PI, kind, 20)
    fleet.bind(harness, "live", pid, session)
    issues = ["binding_conflict", "unmatched_live_binding"]
    if kind is Kind.CODEX_TERMINAL:
        issues.insert(1, "incomplete_codex_launch")
    assert fleet.inspect() == {"status": "partial", "issues": issues, "findings": []}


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


def test_two_live_bindings_claiming_the_same_generation_are_ambiguous(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.bind("pi", "live", 20, "managed-session")
    fleet.bind("pi", "live", 20, "another-session", agent="other-agent")
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["binding_conflict", "unmatched_live_binding"],
        "findings": [],
    }


def test_codex_finding_uses_the_server_when_the_terminal_record_is_read_first(fleet: Fleet) -> None:
    launch, terminal = fleet.member(OLD, Kind.CODEX_TERMINAL, 22)
    _, server = fleet.member(OLD, Kind.CODEX_SERVER, 20, session="server-session")
    members = [leftover_sessions.member(launch.file(item)) for item in (terminal, server)]
    assert leftover_sessions.classify(members, {}, fleet.table, NOW) == {
        "status": "ok",
        "issues": [],
        "findings": [
            {
                "id": finding_id("codex", 20),
                "agent": AGENT,
                "harness": "codex",
                "launch_id": OLD,
                "session_id": "server-session",
                "reason": "unbound",
                "processes": identities(20, 21, 22, 23),
            }
        ],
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


def test_repeating_one_codex_role_is_an_ambiguous_launch(fleet: Fleet) -> None:
    fleet.member(OLD, Kind.CODEX_SERVER, 20)
    fleet.member(OLD, Kind.CODEX_SERVER, 40)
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


def test_a_recorded_end_does_not_establish_that_a_live_native_process_exited(fleet: Fleet) -> None:
    launch, server = fleet.codex(OLD, 20)
    launch_records.ended(launch, server, NOW - 15)
    findings = fleet.inspect()["findings"]
    assert isinstance(findings, list)
    assert [(item["reason"], item["processes"]) for item in findings] == [
        ("unbound", identities(20, 21, 22, 23))
    ]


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

    monkeypatch.setattr(leftover_inventory, "processes", sample)
    assert fleet.inspect() == {"status": "partial", "issues": ["inventory_changed"], "findings": []}


def test_unreadable_record_is_partial_without_echoing_its_contents(fleet: Fleet) -> None:
    launch, member = fleet.member(PI, Kind.PI, 20)
    launch.file(member).write_text("not JSON: fixture-private-content")
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["unreadable_launch_record"],
        "findings": [],
    }


@pytest.mark.parametrize(
    ("kind", "changes"),
    [
        pytest.param(Kind.PI, {"schema_version": 2}, id="unknown-schema"),
        pytest.param(Kind.PI, {"schema_version": True}, id="boolean-schema"),
        pytest.param(Kind.PI, {"harness": "claude"}, id="harness-mismatch"),
        pytest.param(Kind.PI, {"child": {"pid": 21, "started_at": START}}, id="pi-with-child"),
        pytest.param(
            Kind.CLAUDE, {"child": {"pid": 20, "started_at": START}}, id="shared-owner-child-pid"
        ),
        pytest.param(
            Kind.CLAUDE, {"child": {"pid": 21, "started_at": START - 1}}, id="child-predates-owner"
        ),
        pytest.param(Kind.PI, {"owner": {"pid": 0, "started_at": START}}, id="zero-pid"),
        pytest.param(Kind.PI, {"owner": {"pid": -1, "started_at": START}}, id="negative-pid"),
        pytest.param(Kind.PI, {"owner": {"pid": True, "started_at": START}}, id="boolean-pid"),
    ],
)
def test_malformed_launch_record_withholds_the_report(
    fleet: Fleet, kind: Kind, changes: dict[str, object]
) -> None:
    launch, member = fleet.member(PI, kind, 20)
    path = launch.file(member)
    record = json.loads(path.read_text())
    path.write_text(json.dumps({**record, **changes}))
    assert fleet.inspect() == {
        "status": "partial",
        "issues": ["unreadable_launch_record"],
        "findings": [],
    }


def test_a_launch_record_must_match_its_filename(fleet: Fleet) -> None:
    launch, member = fleet.member(PI, Kind.PI, 20)
    path = launch.file(member)
    path.rename(path.with_name("other" + path.name.removeprefix(AGENT)))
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


def test_nonprivate_record_directory_withholds_the_report(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.directory.chmod(0o755)
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["launch_records_unavailable"],
        "findings": [],
    }


def test_excess_launch_records_withhold_the_report(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.member("b" * 32, Kind.PI, 40)
    monkeypatch.setattr(leftover_sessions, "MEMBER_LIMIT", 1)
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["launch_records_unavailable"],
        "findings": [],
    }


def test_missing_binding_store_is_not_an_empty_binding_inventory(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.database.unlink()
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["binding_snapshot_unavailable"],
        "findings": [],
    }
    assert list(fleet.database.parent.iterdir()) == []


@pytest.mark.parametrize("unsafe", ["hard-link", "group-readable"])
def test_nonprivate_binding_store_withholds_the_report(fleet: Fleet, unsafe: str) -> None:
    fleet.member(PI, Kind.PI, 20)
    if unsafe == "hard-link":
        os.link(fleet.database, fleet.database.with_name("another-name.sqlite"))
    else:
        fleet.database.chmod(0o640)
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["binding_snapshot_unavailable"],
        "findings": [],
    }


def test_binding_snapshot_refuses_a_store_owned_by_another_user(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = fleet.database.stat().st_uid + 1
    monkeypatch.setattr(os, "getuid", lambda: other)
    with pytest.raises(ValueError, match="unexpected database file"):
        leftover_sessions.snapshot_bindings(fleet.database)


def test_a_binding_in_a_schema_4_store_covers_its_launch(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20, session="native-pi")
    with closing(sqlite3.connect(fleet.database)) as db, db:
        db.execute("UPDATE meta SET value = '4'")
    assert fleet.inspect()["findings"] != []
    fleet.bind("pi", "live", 20, "native-pi")
    assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}


@pytest.mark.parametrize(
    ("sql", "replacement"),
    [
        pytest.param("UPDATE meta SET value = ?", "5", id="unknown-schema"),
        pytest.param("UPDATE bindings SET harness = ?", "future-harness", id="unknown-harness"),
        pytest.param("UPDATE bindings SET state = ?", "unknown-state", id="unknown-state"),
        pytest.param(
            "UPDATE bindings SET process_started_at = ?",
            datetime.fromtimestamp(START, UTC).strftime("%Y-%m-%dT%H:%M:%S"),
            id="naive-start-time",
        ),
        pytest.param(
            "UPDATE bindings SET process_started_at = ?",
            datetime.fromtimestamp(START, UTC).strftime("%Y-%m-%dT%H:%M:%S.500000Z"),
            id="fractional-start-time",
        ),
    ],
)
def test_unsupported_binding_data_is_not_authoritative(
    fleet: Fleet, sql: str, replacement: str
) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.bind("pi", "live", 20, "recorded-session")
    with closing(sqlite3.connect(fleet.database)) as db, db:
        db.execute(sql, (replacement,))
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["binding_snapshot_unavailable"],
        "findings": [],
    }


def test_excess_bindings_withhold_the_report(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet.member(PI, Kind.PI, 20)
    fleet.bind("pi", "live", 20, "current-session")
    fleet.bind("pi", "failed", agent="other-agent")
    monkeypatch.setattr(leftover_sessions, "BINDING_LIMIT", 1)
    assert fleet.inspect() == {
        "status": "unavailable",
        "issues": ["binding_snapshot_unavailable"],
        "findings": [],
    }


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

    monkeypatch.setattr(leftover_inventory, "processes", timed_out)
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


def test_snapshot_refuses_a_replaced_source_before_writing_a_copy(tmp_path: Path) -> None:
    source, target = tmp_path / "source", tmp_path / "copy"
    source.write_bytes(b"first generation")
    expected = leftover_sessions.version(source.stat())
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"other generation")
    replacement.replace(source)
    with pytest.raises(ValueError, match="changed before copy"):
        leftover_sessions.copy_snapshot_file(source, target, expected)
    assert not target.exists()


def test_snapshot_rejects_a_source_that_changes_during_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, target = tmp_path / "source", tmp_path / "copy"
    original = b"first generation"
    source.write_bytes(original)
    expected = leftover_sessions.version(source.stat())
    fstat = os.fstat

    def append_after_initial_stamp(fd: int) -> os.stat_result:
        info = fstat(fd)
        if leftover_sessions.version(info) == expected:
            with source.open("ab") as writer:
                writer.write(b" and more")
        return info

    monkeypatch.setattr(os, "fstat", append_after_initial_stamp)
    with pytest.raises(ValueError, match="changed during copy"):
        leftover_sessions.copy_snapshot_file(source, target, expected)
    assert target.read_bytes() == original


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


def job_history(path: Path, exit_status: int = 0) -> None:
    with closing(store.connect(path)) as db:
        for job in JOBS:
            start = {"job": job, "service": True, "version": "0.2.0", "pid": 1}
            store.append(db, store.Entry(NOW - 10, job, None, "run-start", start))
            store.append(db, store.Entry(NOW - 9, job, None, "run-finish", {"exit": exit_status}))


def test_health_cli_leftovers_do_not_change_job_or_exit_verdicts(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    job_history(fleet.clock / store.NAME)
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


@pytest.mark.parametrize("expected_exit", [0, 1], ids=["healthy", "unhealthy"])
def test_unexpected_observation_failure_preserves_job_document_and_exit(
    fleet: Fleet,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    expected_exit: int,
) -> None:
    job_history(fleet.clock / store.NAME, exit_status=7 if expected_exit else 0)
    monkeypatch.setenv("XDG_STATE_HOME", str(fleet.root))
    monkeypatch.setattr(time, "time", lambda: NOW)
    args = ["health", "--json", "--launchd-label", "no.such.label"]
    assert cli.main(args) == expected_exit
    before = json.loads(capsys.readouterr().out)
    assert before.pop("leftover_sessions")["status"] == "unavailable"

    def fail(_directory: Path, _database: Path, _now: int) -> dict[str, object]:
        raise RuntimeError("unexpected reader failure with private context")

    monkeypatch.setattr(_cmd_diagnostics, "leftover_sessions", fail)
    assert cli.main(args) == expected_exit
    output = capsys.readouterr()
    after = json.loads(output.out)
    assert after.pop("leftover_sessions") == {
        "status": "unavailable",
        "issues": ["observation_failed"],
        "findings": [],
    }
    assert after == before
    assert output.err == ""


def test_health_cli_does_not_join_different_state_roots(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    isolated = fleet.root / "other-clock"
    job_history(isolated / store.NAME)
    fleet.member(PI, Kind.PI, 20)
    monkeypatch.setenv("XDG_STATE_HOME", str(fleet.root))
    monkeypatch.setattr(time, "time", lambda: NOW)
    args = ["health", "--json", "--state-dir", str(isolated), "--launchd-label", "no.such.label"]
    assert cli.main(args) == 0
    assert "leftover_sessions" not in json.loads(capsys.readouterr().out)


def dispatch_worker(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, harness: str, *, owner: int = 100
) -> Worker:
    worker = Worker(
        fleet.clock,
        harness,
        monkeypatch,
        task=harness,
        first_process=(owner, datetime.fromtimestamp(START, UTC)),
    )
    worker.deadline = NOW + 60
    monkeypatch.setattr(attempt_readiness, "time", SimpleNamespace(time=lambda: NOW))
    fleet.table.update(worker.table)
    return worker


def ready(worker: Worker) -> None:
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"


def test_verified_dispatch_accounts_for_all_harnesses_and_only_their_launches(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)
    baseline = fleet.inspect()
    alerts = leftover_alerts.complete_alerts(baseline)
    assert len(alerts or ()) == 1
    assert baseline["findings"] == [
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
    ready(dispatch_worker(fleet, monkeypatch, "pi", owner=100))
    ready(dispatch_worker(fleet, monkeypatch, "codex", owner=200))
    ready(dispatch_worker(fleet, monkeypatch, "claude", owner=300))
    before = (
        (fleet.clock / dispatch.NAME).read_bytes(),
        files(fleet.database.parent),
        files(fleet.directory),
    )
    report = fleet.inspect()
    assert report == baseline
    assert leftover_alerts.complete_alerts(report) == alerts
    assert (
        (fleet.clock / dispatch.NAME).read_bytes(),
        files(fleet.database.parent),
        files(fleet.directory),
    ) == before
    assert {path.name for path in fleet.clock.iterdir()} == {
        dispatch.NAME,
        "launches",
        "requests",
        "attempts",
    }


def test_a_shared_handle_does_not_make_another_launch_part_of_dispatch(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = launch_records.Launch("worker", PI, fleet.directory)
    fleet.table[20] = process(20, START)
    launch_records.started(launch, launch_records.Member(Kind.PI, PI, 20, 20), fleet.table)
    baseline = fleet.inspect()
    assert len(leftover_alerts.complete_alerts(baseline) or ()) == 1
    ready(dispatch_worker(fleet, monkeypatch, "pi"))
    assert fleet.inspect() == baseline


def test_a_binding_to_another_launch_does_not_contradict_verified_dispatch(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, "pi")
    ready(worker)
    sid = str(uuid4())
    fleet.table[20] = process(20, START)
    launch_records.started(
        launch_records.Launch("worker", PI, fleet.directory),
        launch_records.Member(Kind.PI, PI, 20, 20, sid),
        fleet.table,
    )
    fleet.bind("pi", "live", 20, sid, agent="worker")
    assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}


@pytest.mark.parametrize(
    ("role", "conflict"),
    [
        ("pi", "record-session"),
        ("pi", "binding-session"),
        ("pi", "launch-key"),
        ("pi", "generation"),
        ("codex-terminal", "nonce"),
    ],
)
def test_dispatch_does_not_cover_conflicting_launch_evidence(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, role: str, conflict: str
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, Kind(role).harness)
    ready(worker)
    (path,) = fleet.directory.glob(f"worker.*.{role}.*.json")
    row = json.loads(path.read_bytes())
    if conflict == "record-session":
        row["session_id"] = str(uuid4())
    elif conflict == "binding-session":
        fleet.bind("pi", "live", worker.native, "another-session", agent="worker")
    elif conflict == "nonce":
        row["member_id"] = uuid4().hex
    elif conflict == "launch-key":
        row["launch_id"] = uuid4().hex
    else:
        row["owner"]["started_at"] = START + 1
        fleet.table[worker.native] = replace(
            fleet.table[worker.native], start=datetime.fromtimestamp(START + 1, UTC)
        )
    name = "{agent}.{launch_id}.{member}.{member_id}.json".format(**row)
    path.rename(path.with_name(name)).write_text(json.dumps(row))
    report = fleet.inspect()
    assert (report["status"], report["issues"]) == ("partial", ["dispatch_identity_conflict"])
    assert leftover_alerts.complete_alerts(report) is None


@pytest.mark.parametrize(
    "problem",
    [
        "state",
        "pi-child",
        "extra-role",
        "shared-key",
        "shared-pin",
        "deadline",
        "missing-deadline",
        "missing-start-evidence",
        "wrong-root-role",
        "start-key-mismatch",
        "verified-unknown-state",
        "verified-no-session",
    ],
)
def test_an_invalid_dispatch_projection_withholds_leftover_alerts(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    fleet.member(PI, Kind.PI, 20)
    worker = dispatch_worker(fleet, monkeypatch, "pi")
    ready(worker)
    snapshot = read_snapshot(fleet.clock)
    assert snapshot is not None
    (attempt,) = snapshot["attempts"]
    members = attempt["members"]
    pi = members["pi"]
    if problem in ("shared-key", "shared-pin"):
        other = attempt | {"attempt": uuid4().hex, "task": "project/other"}
        if problem == "shared-key":
            owner = pi["owner"] | {"pid": worker.native + 1}
            other = other | {"members": {"pi": pi | {"owner": owner}}}
        else:
            other = other | {"launch_key": ["another-worker", "pi", uuid4().hex]}
        rows = [attempt, other]
    elif problem in ("wrong-root-role", "start-key-mismatch"):
        start = {
            "agent": "another-worker" if problem == "start-key-mismatch" else "worker",
            "harness": "pi",
            "token": worker.attempt,
            "roots": {"codex-server": pi["owner"]} if problem == "wrong-root-role" else {},
        }
        rows = [attempt | {"start_marked": True, "start": start}]
    else:
        projections: dict[str, dict[str, object]] = {
            "state": {"state": "unknown-state"},
            "deadline": {"readiness_deadline": True},
            "missing-deadline": {"readiness_deadline": None},
            "missing-start-evidence": {"start_marked": True},
            "pi-child": {"members": {"pi": pi | {"child": pi["owner"]}}},
            "extra-role": {"members": members | {"codex-server": pi}},
            "verified-unknown-state": {"state": "unknown"},
            "verified-no-session": {"native_session_id": None},
        }
        rows = [attempt | projections[problem]]
    broken = snapshot | {"attempts": rows}
    monkeypatch.setattr(leftover_inventory, "read_snapshot", lambda *_args, **_kwargs: broken)
    result = fleet.inspect()
    assert result == {"status": "partial", "issues": ["dispatch_snapshot_invalid"], "findings": []}
    assert leftover_alerts.complete_alerts(result) is None


def test_a_pinned_worker_is_unresolved_until_readiness_is_answered(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, "pi")
    report = fleet.inspect(now=worker.deadline + 1)
    assert (report["status"], report["issues"]) == ("partial", ["dispatch_start_unverified"])
    assert leftover_alerts.complete_alerts(report) is None
    assert worker.check().state == "waiting"
    assert fleet.inspect() == report
    assert worker.answer().state == "ready"
    assert fleet.inspect(now=worker.deadline + 1) == {"status": "ok", "issues": [], "findings": []}


def waiting_attempt(fleet: Fleet) -> str:
    receipt = dispatch.record_request(
        fleet.clock, dispatch.Request("project", "task", "lead", "profile", "Fixture")
    )
    return dispatch.begin_attempt(fleet.clock, receipt).id


def mark_start(fleet: Fleet, attempt: str, harness: str) -> str:
    token = attempt[:8] if harness == "codex" else attempt
    with dispatch.transaction(fleet.clock, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?, ?, ?, ?)", (attempt, AGENT, harness, token)
        )
    return token


def test_a_lost_start_without_live_evidence_leaves_unrelated_alerts_eligible(fleet: Fleet) -> None:
    fleet.member(PI, Kind.PI, 20, session=str(uuid4()))
    baseline = fleet.inspect()
    attempt = waiting_attempt(fleet)
    assert fleet.inspect() == baseline
    mark_start(fleet, attempt, "pi")
    assert fleet.inspect() == baseline
    assert len(leftover_alerts.complete_alerts(baseline) or ()) == 1


def test_another_codex_launch_is_not_claimed_by_a_start_marker(fleet: Fleet) -> None:
    attempt = waiting_attempt(fleet)
    fleet.codex(OLD if attempt[:8] != OLD else NEW, 20)
    settling = fleet.inspect(now=START + 119)
    baseline = fleet.inspect()
    mark_start(fleet, attempt, "codex")
    assert fleet.inspect(now=START + 119) == settling
    report = fleet.inspect()
    assert report == baseline
    assert len(leftover_alerts.complete_alerts(report) or ()) == 1


@pytest.mark.parametrize("native", ["matched", "unknown"])
@pytest.mark.parametrize("kind", [Kind.PI, Kind.CLAUDE])
def test_possible_session_start_withholds_only_during_startup_grace(
    fleet: Fleet, native: str, kind: Kind
) -> None:
    fleet.member(PI, Kind.PI, 20, session=str(uuid4()))
    baseline = fleet.inspect()
    token = mark_start(fleet, waiting_attempt(fleet), kind.harness)
    fleet.member(
        uuid4().hex,
        kind,
        40,
        started=NOW - 119,
        session=str(UUID(token)) if native == "matched" else None,
    )
    report = fleet.inspect()
    assert (report["status"], report["issues"]) == (
        "partial",
        ["dispatch_start_unverified", "launch_settling"],
    )
    assert leftover_alerts.complete_alerts(report) is None
    assert len(leftover_alerts.complete_alerts(fleet.inspect(now=NOW + 1)) or ()) == 2
    fleet.table.pop(40)
    if kind is Kind.CLAUDE:
        fleet.table.pop(41)
    assert fleet.inspect() == baseline


def test_a_pi_start_marker_does_not_match_another_agents_session(fleet: Fleet) -> None:
    token = mark_start(fleet, waiting_attempt(fleet), "pi")
    sid = str(UUID(token))
    fleet.table[40] = process(40, START)
    launch_records.started(
        launch_records.Launch("different-agent", PI, fleet.directory),
        launch_records.Member(Kind.PI, PI, 40, 40, sid),
        fleet.table,
    )
    fleet.bind("pi", "live", 40, sid, agent="different-agent")
    assert fleet.inspect(now=START + 119) == {"status": "ok", "issues": [], "findings": []}


def record_root(fleet: Fleet, attempt: str, kind: Kind, pid: int, started: int) -> None:
    with dispatch.transaction(fleet.clock, initialize=False) as db:
        db.execute("INSERT INTO attempt_roots VALUES (?, ?, ?, ?)", (attempt, kind, pid, started))


@pytest.mark.parametrize("has_root", [False, True], ids=["lost-spawn-reply", "one-root"])
def test_a_lone_codex_server_from_an_unpinned_start_alerts_after_grace(
    fleet: Fleet, has_root: bool
) -> None:
    fleet.member(PI, Kind.PI, 20)
    baseline = fleet.inspect()
    attempt = waiting_attempt(fleet)
    token = mark_start(fleet, attempt, "codex")
    fleet.table.update({40: process(40, NOW - 130), 41: process(41, NOW - 119, 40)})
    launch_records.started(
        launch_records.Launch(AGENT, token, fleet.directory),
        launch_records.Member(Kind.CODEX_SERVER, f"{40:032x}", 40, 41),
        fleet.table,
    )
    if has_root:
        record_root(fleet, attempt, Kind.CODEX_SERVER, 40, NOW - 130)
    report = fleet.inspect()
    assert report == {
        **baseline,
        "status": "partial",
        "issues": ["dispatch_start_unverified", "incomplete_codex_launch", "launch_settling"],
    }
    assert leftover_alerts.complete_alerts(report) is None
    fleet.table.pop(40)
    assert fleet.inspect() == report
    settled = fleet.inspect(now=NOW + 1)
    assert (settled["status"], settled["issues"]) == ("ok", [])
    findings = settled["findings"]
    assert isinstance(findings, list)
    assert findings[0] == {
        "id": finding_id("codex", 40),
        "agent": AGENT,
        "harness": "codex",
        "launch_id": token,
        "session_id": None,
        "reason": "unbound",
        "processes": identities(41, started=NOW - 119),
    }
    assert findings[1:] == baseline["findings"]
    assert len(leftover_alerts.complete_alerts(settled) or ()) == 2
    fleet.table.pop(41)
    assert fleet.inspect() == baseline


def test_a_later_terminal_extends_unpinned_startup_grace(fleet: Fleet) -> None:
    token = mark_start(fleet, waiting_attempt(fleet), "codex")
    fleet.member(token, Kind.CODEX_SERVER, 40, started=NOW - 140)
    fleet.member(token, Kind.CODEX_TERMINAL, 50, started=NOW - 119)
    report = fleet.inspect()
    assert report == {
        "status": "partial",
        "issues": ["dispatch_start_unverified", "launch_settling"],
        "findings": [],
    }
    mature = fleet.inspect(now=NOW + 1)
    findings = mature["findings"]
    assert isinstance(findings, list)
    assert [finding["processes"] for finding in findings] == [
        identities(40, 41, started=NOW - 140) + identities(50, 51, started=NOW - 119)
    ]
    assert len(leftover_alerts.complete_alerts(mature) or ()) == 1


def test_a_settled_lone_server_uses_ordinary_binding_rules(fleet: Fleet) -> None:
    token = mark_start(fleet, waiting_attempt(fleet), "codex")
    sid = str(uuid4())
    fleet.member(token, Kind.CODEX_SERVER, 40, session=sid)
    fleet.bind("codex", "live", 41, sid)
    assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}


def test_a_settled_lone_server_still_observes_normal_exit_grace(fleet: Fleet) -> None:
    token = mark_start(fleet, waiting_attempt(fleet), "codex")
    launch, server = fleet.member(token, Kind.CODEX_SERVER, 40)
    launch_records.ended(launch, server, NOW - 1)
    fleet.table.pop(41)
    assert fleet.inspect() == {"status": "partial", "issues": ["launch_settling"], "findings": []}
    report = fleet.inspect(now=NOW + leftover_sessions.EXIT_GRACE)
    findings = report["findings"]
    assert isinstance(findings, list)
    assert [(entry["reason"], entry["processes"]) for entry in findings] == [
        ("ended", identities(40)),
    ]
    assert len(leftover_alerts.complete_alerts(report) or ()) == 1


def test_a_settled_start_does_not_clear_another_incomplete_codex_cohort(fleet: Fleet) -> None:
    token = mark_start(fleet, waiting_attempt(fleet), "codex")
    fleet.member(token, Kind.CODEX_SERVER, 40)
    other = OLD if token != OLD else NEW
    fleet.member(other, Kind.CODEX_SERVER, 50)
    report = fleet.inspect()
    assert (report["status"], report["issues"]) == ("partial", ["incomplete_codex_launch"])
    assert leftover_alerts.complete_alerts(report) is None
    fleet.table.pop(50)
    fleet.table.pop(51)
    assert len(leftover_alerts.complete_alerts(fleet.inspect()) or ()) == 1


def test_a_settled_marker_does_not_explain_a_terminal_only_record(fleet: Fleet) -> None:
    token = mark_start(fleet, waiting_attempt(fleet), "codex")
    fleet.member(token, Kind.CODEX_TERMINAL, 40)
    report = fleet.inspect()
    assert (report["status"], report["issues"]) == ("partial", ["incomplete_codex_launch"])
    assert leftover_alerts.complete_alerts(report) is None


def test_a_settled_marker_does_not_explain_two_server_records_with_one_key(fleet: Fleet) -> None:
    token = mark_start(fleet, waiting_attempt(fleet), "codex")
    fleet.member(token, Kind.CODEX_SERVER, 40)
    fleet.member(token, Kind.CODEX_SERVER, 50)
    report = fleet.inspect()
    assert report == {"status": "partial", "issues": ["ambiguous_launch"], "findings": []}
    assert leftover_alerts.complete_alerts(report) is None


@pytest.mark.parametrize(
    "root",
    [
        "server-ancestor",
        "unrelated-server",
        "unrecorded-terminal",
        "unrelated-child",
        "unreadable-tree",
    ],
)
def test_a_lone_server_needs_consistent_live_root_evidence(fleet: Fleet, root: str) -> None:
    attempt = waiting_attempt(fleet)
    token = mark_start(fleet, attempt, "codex")
    fleet.member(token, Kind.CODEX_SERVER, 40)
    role = Kind.CODEX_TERMINAL if root == "unrecorded-terminal" else Kind.CODEX_SERVER
    record_root(fleet, attempt, role, 30, START)
    fleet.table[1] = process(1, START, 0)
    fleet.table[30] = process(30, START)
    if root in ("server-ancestor", "unrelated-child"):
        fleet.table[40] = process(40, START, 30)
    if root == "unrelated-child":
        fleet.table[41] = process(41, START)
    if root == "unreadable-tree":
        fleet.table[40] = process(40, START, 42)
    if root == "server-ancestor":
        assert len(leftover_alerts.complete_alerts(fleet.inspect()) or ()) == 1
    else:
        report = fleet.inspect()
        assert (report["status"], report["issues"]) == ("partial", ["incomplete_codex_launch"])
        assert leftover_alerts.complete_alerts(report) is None


def test_expired_unpinned_start_still_checks_the_root_generation(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)
    baseline = fleet.inspect()
    attempt = waiting_attempt(fleet)
    mark_start(fleet, attempt, "codex")
    monkeypatch.setattr(attempt_readiness, "time", SimpleNamespace(time=lambda: NOW - 1))
    attempt_readiness.update(fleet.clock, attempt, deadline=NOW)
    record_root(fleet, attempt, Kind.CODEX_SERVER, 40, NOW - 119)
    fleet.table[40] = process(40, NOW - 119)
    assert fleet.inspect() == {
        **baseline,
        "status": "partial",
        "issues": ["dispatch_start_unverified"],
    }
    assert fleet.inspect(now=NOW + 1) == baseline
    assert len(leftover_alerts.complete_alerts(baseline) or ()) == 1
    fleet.table[40] = process(40, NOW - 118)
    assert fleet.inspect() == baseline


@pytest.mark.parametrize("harness", ["pi", "codex", "claude"])
@pytest.mark.parametrize("outcome", ["failed", "expired"])
def test_abandoned_readiness_leaves_exact_processes_alertable(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, harness: str, outcome: str
) -> None:
    fleet.member(PI, Kind.PI, 20)
    worker = dispatch_worker(fleet, monkeypatch, harness)
    assert worker.check().state == "waiting"
    pending = fleet.inspect(now=worker.deadline - 1)
    assert (pending["status"], pending["issues"]) == ("partial", ["dispatch_start_unverified"])
    assert leftover_alerts.complete_alerts(pending) is None
    if outcome == "failed":
        worker.people[0]["route"] = "not-a-uuid"
        assert worker.check().state == "failed"
    before = read_snapshot(fleet.clock)
    assert before is not None
    report = fleet.inspect(now=worker.deadline if outcome == "expired" else NOW)
    assert (report["status"], report["issues"]) == ("ok", [])
    findings = report["findings"]
    assert isinstance(findings, list)
    pids = {"pi": (100,), "claude": (100, 101), "codex": (100, 101, 110, 111)}[harness]
    assert [(entry["agent"], entry["reason"], entry["processes"]) for entry in findings] == [
        (AGENT, "unbound", identities(20)),
        ("worker", "unbound", identities(*pids)),
    ]
    assert len(leftover_alerts.complete_alerts(report) or ()) == 2
    assert read_snapshot(fleet.clock) == before


@pytest.mark.parametrize("conflict", ["missing-record", "nonce"])
def test_expired_readiness_with_unmatched_pins_withholds_alerts(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, conflict: str
) -> None:
    fleet.member(PI, Kind.PI, 20)
    worker = dispatch_worker(fleet, monkeypatch, "pi")
    assert worker.check().state == "waiting"
    (path,) = fleet.directory.glob("worker.*.pi.*.json")
    if conflict == "missing-record":
        path.unlink()
    else:
        row = launch_records.read_member(path)
        row["member_id"] = uuid4().hex
        name = "{agent}.{launch_id}.{member}.{member_id}.json".format(**row)
        path.rename(path.with_name(name)).write_text(json.dumps(row))
    report = fleet.inspect(now=worker.deadline)
    assert (report["status"], report["issues"]) == ("partial", ["dispatch_identity_conflict"])
    assert leftover_alerts.complete_alerts(report) is None


def test_a_ready_codex_attempt_with_a_missing_terminal_child_is_partial(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)
    original = fleet.inspect()
    ready(dispatch_worker(fleet, monkeypatch, "codex"))
    fleet.table.pop(111)
    report = fleet.inspect()
    assert report == {**original, "status": "partial", "issues": ["dispatch_exit_unverified"]}
    assert leftover_alerts.complete_alerts(report) is None


@pytest.mark.parametrize("phase", ["finished", "expired"])
def test_cleared_codex_server_leaves_exact_terminal_pins_reportable_after_recorded_end(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, "codex")
    now = NOW if phase == "finished" else worker.deadline
    if phase == "finished":
        finish_worker(worker, monkeypatch)
    else:
        assert worker.check().state == "waiting"
    for pid in (100, 101):
        fleet.table.pop(pid)
    before_end = fleet.inspect(now=now)
    if phase == "finished":
        assert before_end == {
            "status": "partial",
            "issues": ["dispatch_exit_unverified"],
            "findings": [],
        }
    else:
        findings = before_end["findings"]
        assert isinstance(findings, list)
        assert [(entry["reason"], entry["processes"]) for entry in findings] == [
            ("unbound", identities(110, 111)),
        ]
    (path,) = fleet.directory.glob("worker.*.codex-server.*.json")
    server = leftover_sessions.member(path)
    launch = launch_records.Launch(server.key[0], server.key[2], fleet.directory)
    record = launch_records.Member(Kind.CODEX_SERVER, server.nonce, 100, 101, None)
    launch_records.ended(launch, record, now - 1)
    assert fleet.inspect(now=now) == {
        "status": "partial",
        "issues": ["launch_settling"],
        "findings": [],
    }
    fleet.table.pop(110)
    expected = server.key[0]
    result = fleet.inspect(now=now + leftover_sessions.EXIT_GRACE)
    assert result == {
        "status": "ok",
        "issues": [],
        "findings": [
            {
                "id": f"{expected}.codex.{server.nonce}",
                "agent": expected,
                "harness": "codex",
                "launch_id": server.key[2],
                "session_id": None,
                "reason": "ended",
                "processes": identities(111),
            }
        ],
    }
    assert len(leftover_alerts.complete_alerts(result) or ()) == 1


def test_finished_attempt_with_no_live_pins_leaves_an_unrelated_alert_eligible(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)
    baseline = fleet.inspect()
    worker = dispatch_worker(fleet, monkeypatch, "pi")
    finish_worker(worker, monkeypatch)
    fleet.table.pop(worker.native)
    assert fleet.inspect() == baseline
    assert len(leftover_alerts.complete_alerts(baseline) or ()) == 1


def test_an_end_record_and_a_still_live_ready_attempt_disagree(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, "pi")
    ready(worker)
    (path,) = fleet.directory.glob("worker.*.pi.*.json")
    row = leftover_sessions.member(path)
    launch = launch_records.Launch("worker", row.key[2], fleet.directory)
    record = launch_records.Member(Kind.PI, row.nonce, worker.native, worker.native, worker.sid)
    launch_records.ended(launch, record, NOW - 10)
    result = fleet.inspect()
    assert result == {"status": "partial", "issues": ["dispatch_exit_unverified"], "findings": []}
    assert leftover_alerts.complete_alerts(result) is None


def test_verified_exit_requires_no_matching_live_pin(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, "codex")
    receipt = finish_worker(worker, monkeypatch)
    survivor = fleet.table[111]
    for pid in (100, 101, 110, 111):
        worker.table.pop(pid)
        fleet.table.pop(pid)
    assert attempt_exit.verify_exit(fleet.clock, receipt).exited
    fleet.table[111] = replace(survivor, start=survivor.start + timedelta(seconds=1))
    assert fleet.inspect() == {"status": "ok", "issues": [], "findings": []}
    fleet.table[111] = survivor
    result = fleet.inspect()
    assert (result["status"], result["issues"]) == ("partial", ["dispatch_exit_conflict"])
    assert leftover_alerts.complete_alerts(result) is None


def test_dispatch_appearing_mid_scan_withholds_alerts(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.member(PI, Kind.PI, 20)

    def start_store() -> dict[int, Process]:
        dispatch.record_request(
            fleet.clock, dispatch.Request("project", "task", "lead", "profile", "Fixture")
        )
        return fleet.table

    monkeypatch.setattr(leftover_inventory, "processes", start_store)
    result = fleet.inspect()
    assert result == {"status": "partial", "issues": ["inventory_changed"], "findings": []}
    assert leftover_alerts.complete_alerts(result) is None


@pytest.mark.parametrize("change", ["revision", "incarnation", "unavailable"])
def test_final_dispatch_version_remains_opaque(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    fleet.member(PI, Kind.PI, 20)
    ready(dispatch_worker(fleet, monkeypatch, "pi"))
    version = read_version(fleet.clock)
    assert version is not None
    if change == "revision":
        later: Version | None = {**version, "revision": version["revision"] + 1}
    elif change == "incarnation":
        later = {**version, "incarnation": "replacement"}
    else:
        later = None
    monkeypatch.setattr(leftover_inventory, "read_version", lambda path: later)
    report = fleet.inspect()
    assert report == {"status": "partial", "issues": ["inventory_changed"], "findings": []}
    assert leftover_alerts.complete_alerts(report) is None


def test_damaged_dispatch_snapshot_is_partial_in_both_consumers(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.member(PI, Kind.PI, 20)
    ready(dispatch_worker(fleet, monkeypatch, "pi"))
    job_history(fleet.clock / store.NAME)
    monkeypatch.setenv("XDG_STATE_HOME", str(fleet.root))
    monkeypatch.setattr(time, "time", lambda: NOW)
    args = ["health", "--json", "--launchd-label", "no.such.label"]
    assert cli.main(args) == 0
    baseline = json.loads(capsys.readouterr().out)
    inventory = baseline.pop("leftover_sessions")
    assert inventory["status"] == "ok"
    assert [finding["id"] for finding in inventory["findings"]] == [finding_id("pi", 20)]
    path = fleet.clock / dispatch.NAME
    path.write_bytes(b"not a SQLite store")
    path.chmod(0o600)
    before = path.read_bytes()
    expected: dict[str, object] = {
        "status": "partial",
        "issues": ["dispatch_snapshot_unavailable"],
        "findings": [],
    }
    assert cli.main(args) == 0
    after = json.loads(capsys.readouterr().out)
    assert after.pop("leftover_sessions") == expected
    assert after == baseline
    report = leftover_alerts.observe(
        fleet.directory, fleet.database, {"HOME": str(fleet.root), "PATH": "/usr/bin:/bin"}, 5
    )
    assert report == expected
    assert leftover_alerts.complete_alerts(report) is None
    assert path.read_bytes() == before


@pytest.mark.parametrize("harness", ["pi", "claude", "codex"])
def test_finished_worker_with_all_live_processes_alerts_only_after_grace(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, harness)
    receipt = finish_worker(worker, monkeypatch)
    within_grace = fleet.inspect(now=worker.deadline + leftover_sessions.FINISH_GRACE - 1)
    assert within_grace == {"status": "ok", "issues": [], "findings": []}
    assert leftover_alerts.complete_alerts(within_grace) == []

    after_grace = fleet.inspect(now=worker.deadline + leftover_sessions.FINISH_GRACE)
    assert after_grace["status"] == "ok"
    assert after_grace["issues"] == []
    findings = after_grace["findings"]
    assert isinstance(findings, list)
    assert len(findings) == 1
    finding = findings[0]
    assert finding["agent"] == "worker"
    assert finding["harness"] == harness
    assert finding["reason"] == "finished"
    assert finding["task"] == f"project/{harness}"
    assert finding["lead"] == "lead"
    assert finding["finish_receipt"] == receipt
    alerts = leftover_alerts.complete_alerts(after_grace)
    assert alerts is not None and len(alerts) == 1
    text = alerts[0].text
    assert "worker" in text
    assert f"project/{harness}" in text
    assert "lead" in text
    assert f"slimemold spore close {receipt}" in text


def test_finished_worker_with_partial_processes_or_end_record_stays_an_issue(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, "codex")
    finish_worker(worker, monkeypatch)
    saved = fleet.table.pop(111)
    after = worker.deadline + leftover_sessions.FINISH_GRACE
    partial = fleet.inspect(now=after)
    assert partial == {"status": "partial", "issues": ["dispatch_exit_unverified"], "findings": []}
    assert leftover_alerts.complete_alerts(partial) is None

    fleet.table[111] = saved
    (path,) = fleet.directory.glob("worker.*.codex-terminal.*.json")
    row = leftover_sessions.member(path)
    launch = launch_records.Launch("worker", row.key[2], fleet.directory)
    record = launch_records.Member(Kind.CODEX_TERMINAL, row.nonce, 110, 111, None)
    launch_records.ended(launch, record, after - 10)
    contradictory = fleet.inspect(now=after)
    assert contradictory == {
        "status": "partial",
        "issues": ["dispatch_exit_unverified"],
        "findings": [],
    }
    assert leftover_alerts.complete_alerts(contradictory) is None


def test_accepted_finished_worker_uses_acceptance_time_for_six_hour_grace(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = datetime.fromtimestamp(NOW - 10 * 3600, UTC)
    worker = Worker(fleet.clock, "pi", monkeypatch, first_process=(20, started))
    worker.deadline = NOW - 10 * 3600 + 60
    fleet.table.update(worker.table)
    receipt = finish_worker(worker, monkeypatch)
    with dispatch.transaction(fleet.clock, initialize=False) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempt_acceptances ("
            "attempt_id TEXT PRIMARY KEY, lead TEXT NOT NULL, accepted_at INTEGER NOT NULL, "
            "outcome TEXT NOT NULL, evidence TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO attempt_acceptances VALUES (?,?,?,?,?)",
            (worker.attempt, "lead", NOW - 300, "accepted", "fixture"),
        )
    assert fleet.inspect(now=NOW) == {"status": "ok", "issues": [], "findings": []}

    with dispatch.transaction(fleet.clock, initialize=False) as db:
        db.execute(
            "UPDATE attempt_acceptances SET accepted_at=? WHERE attempt_id=?",
            (NOW - 7 * 3600, worker.attempt),
        )
    after = fleet.inspect(now=NOW)
    assert after["status"] == "ok"
    assert after["issues"] == []
    findings = after["findings"]
    assert isinstance(findings, list)
    assert len(findings) == 1
    assert findings[0]["reason"] == "finished"
    assert findings[0]["finish_receipt"] == receipt


def test_finished_worker_without_acceptance_table_uses_fallback_grace(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = dispatch_worker(fleet, monkeypatch, "pi")
    receipt = finish_worker(worker, monkeypatch)
    with dispatch.transaction(fleet.clock, initialize=False) as db:
        db.execute("DROP TABLE IF EXISTS attempt_acceptances")
    assert fleet.inspect(now=worker.deadline + leftover_sessions.FINISH_GRACE - 1) == {
        "status": "ok",
        "issues": [],
        "findings": [],
    }
    after = fleet.inspect(now=worker.deadline + leftover_sessions.FINISH_GRACE)
    assert after["status"] == "ok"
    assert after["issues"] == []
    findings = after["findings"]
    assert isinstance(findings, list)
    assert len(findings) == 1
    assert findings[0]["reason"] == "finished"
    assert findings[0]["finish_receipt"] == receipt


def test_antigravity_launch_record_and_session_start_times(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "launches"
    fleet_dir.mkdir(mode=0o700)
    launch_id = "c" * 32
    member_id = "d" * 32
    path = fleet_dir / f"{AGENT}.{launch_id}.antigravity.{member_id}.json"
    record = {
        "schema_version": 1,
        "agent": AGENT,
        "launch_id": launch_id,
        "harness": "antigravity",
        "member": "antigravity",
        "member_id": member_id,
        "owner": {"pid": 20, "started_at": START},
        "child": None,
        "session_id": "conv-1",
        "home": str(tmp_path / "ag-home"),
        "ended_at": None,
    }
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    parsed = leftover_sessions.member(path)
    assert parsed.kind is Kind.ANTIGRAVITY
    assert parsed.harness_process == leftover_sessions.Generation(20, START)
    launch_obj = leftover_sessions.Launch(
        (AGENT, "antigravity", launch_id), parsed, (parsed,), (parsed.owner,), START, None
    )
    assert leftover_sessions.session_start_times([launch_obj]) == {
        (AGENT, "antigravity", "conv-1"): START
    }
    path.write_text(json.dumps({**record, "child": {"pid": 21, "started_at": START}}))
    with pytest.raises(ValueError, match="antigravity launch has a child"):
        leftover_sessions.member(path)


def test_retry_store_read_succeeds_after_single_change() -> None:
    calls = 0
    sleeps: list[float] = []
    now = 0.0

    def clock() -> float:
        return now

    def sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    def read() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise leftover_sessions.StoreChangedError("Bellhop database changed while it was read")
        return "ok"

    assert leftover_sessions.retry_store_read(read, clock=clock, sleep=sleep) == "ok"
    assert calls == 2
    assert sleeps == [leftover_sessions.STORE_READ_PAUSES[0]]


def test_retry_store_read_raises_last_error_after_limits_without_waiting() -> None:
    calls = 0
    sleeps: list[float] = []
    now = 0.0

    def clock() -> float:
        return now

    def sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    def always_changing() -> str:
        nonlocal calls
        calls += 1
        raise leftover_sessions.StoreChangedError(f"change #{calls}")

    with pytest.raises(leftover_sessions.StoreChangedError, match="change #5"):
        leftover_sessions.retry_store_read(always_changing, clock=clock, sleep=sleep)
    assert calls == 5
    assert sleeps == list(leftover_sessions.STORE_READ_PAUSES)

    calls = 0
    sleeps.clear()
    now = 0.0

    def slow_changing() -> str:
        nonlocal calls, now
        calls += 1
        now += 0.6
        raise leftover_sessions.StoreChangedError(f"slow #{calls}")

    with pytest.raises(leftover_sessions.StoreChangedError, match="slow #2"):
        leftover_sessions.retry_store_read(slow_changing, clock=clock, sleep=sleep)
    assert calls == 2
    assert sleeps == [leftover_sessions.STORE_READ_PAUSES[0]]

    calls = 0
    sleeps.clear()
    now = 0.0

    def oversleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += 0.04

    def near_deadline() -> str:
        nonlocal calls, now
        calls += 1
        now = 0.99
        raise leftover_sessions.StoreChangedError(f"near #{calls}")

    with pytest.raises(leftover_sessions.StoreChangedError, match="near #1"):
        leftover_sessions.retry_store_read(near_deadline, clock=clock, sleep=oversleep)
    assert calls == 1
    assert sleeps == [pytest.approx(0.01)]


def test_vanished_wal_raises_store_changed(tmp_path: Path) -> None:
    wal = tmp_path / "bellhop.sqlite-wal"
    wal.write_bytes(b"wal-bytes")
    wal.chmod(0o600)
    expected = leftover_sessions.version(wal.stat())
    wal.unlink()
    with pytest.raises(FileNotFoundError):
        leftover_sessions.copy_snapshot_file(wal, tmp_path / "copy-main", expected)
    with pytest.raises(leftover_sessions.StoreChangedError, match="changed before copy"):
        leftover_sessions.copy_snapshot_file(
            wal, tmp_path / "copy-wal", expected, missing_is_change=True
        )


def test_wrong_mode_fails_on_first_try_without_retry(tmp_path: Path) -> None:
    db = tmp_path / "bellhop.sqlite"
    db.write_bytes(b"data")
    db.chmod(0o644)
    calls = 0
    sleeps: list[float] = []

    def read() -> leftover_sessions.StoreVersion:
        nonlocal calls
        calls += 1
        return leftover_sessions.store_version(db)

    with pytest.raises(ValueError, match="unexpected database file") as exc_info:
        leftover_sessions.retry_store_read(read, clock=lambda: 0.0, sleep=sleeps.append)
    assert type(exc_info.value) is ValueError
    assert calls == 1
    assert sleeps == []


def test_nonempty_journal_is_retryable_while_missing_db_is_plain_error(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(ValueError, match=r"database missing\.sqlite3 is missing") as missing_exc:
        leftover_sessions.store_files(missing)
    assert type(missing_exc.value) is ValueError

    db = tmp_path / "dispatch.sqlite3"
    db.write_bytes(b"data")
    db.chmod(0o600)
    journal = tmp_path / "dispatch.sqlite3-journal"
    journal.write_bytes(b"pending")
    journal.chmod(0o600)
    with pytest.raises(
        leftover_sessions.StoreChangedError, match=r"database dispatch\.sqlite3 is being written"
    ):
        leftover_sessions.store_files(db)


def test_database_error_retries_when_store_changed(tmp_path: Path) -> None:
    db = tmp_path / "bellhop.sqlite"
    db.write_bytes(b"v1")
    db.chmod(0o600)
    calls = 0
    sleeps: list[float] = []

    def read() -> str:
        nonlocal calls
        calls += 1
        with leftover_sessions.readable_store(db):
            if calls == 1:
                db.write_bytes(b"v2-longer")
                raise sqlite3.DatabaseError("database disk image is malformed")
            return "ok"

    assert leftover_sessions.retry_store_read(read, clock=lambda: 0.0, sleep=sleeps.append) == "ok"
    assert calls == 2
    assert sleeps == [leftover_sessions.STORE_READ_PAUSES[0]]


def test_database_error_fails_immediately_when_store_unchanged(tmp_path: Path) -> None:
    db = tmp_path / "bellhop.sqlite"
    db.write_bytes(b"corrupt")
    db.chmod(0o600)
    calls = 0
    sleeps: list[float] = []

    def read() -> str:
        nonlocal calls
        calls += 1
        with leftover_sessions.readable_store(db):
            raise sqlite3.DatabaseError("database disk image is malformed")

    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        leftover_sessions.retry_store_read(read, clock=lambda: 0.0, sleep=sleeps.append)
    assert calls == 1
    assert sleeps == []
