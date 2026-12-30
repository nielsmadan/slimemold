import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from slimemold.diagnostics.usage_attribution import (
    Attribution,
    load_agent_groups,
    load_attribution,
)
from slimemold.runtime import child_runs, launch_records
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.sessions import attached_records
from slimemold.spores import attempt_origin
from slimemold.spores.attempt_members import StartedMember, pin_launch
from slimemold.spores.attempt_readiness import SCHEMA as READINESS
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
AT = int(STAMP.timestamp())


class _Factory:
    def __init__(self, clock: Path) -> None:
        self.clock = clock
        self.table: dict[int, Process] = {os.getpid(): Process(1, STAMP, "test")}
        self.next_pid = 200

    def add_launch(self, agent: str, kind: Kind, session: str | None) -> launch_records.Launch:
        harness = kind.harness
        token = uuid4().hex[:8] if harness == "codex" else uuid4().hex
        launch = launch_records.Launch(agent, token, self.clock / "launches")
        self._add_member(launch, kind, session)
        return launch

    def _add_member(
        self, launch: launch_records.Launch, kind: Kind, session: str | None
    ) -> StartedMember:
        owner = self.next_pid
        child = owner if kind in (Kind.PI, Kind.ANTIGRAVITY) else owner + 1
        self.next_pid += 10
        self.table[owner] = Process(1, STAMP, "host")
        if child != owner:
            self.table[child] = Process(owner, STAMP, "harness")
        item = launch_records.Member(kind, uuid4().hex, owner, child, session)
        launch_records.started(launch, item, self.table)
        return StartedMember(
            Generation(owner, AT), None if child == owner else Generation(child, AT)
        )

    def add_spore(
        self, project: str, lead: str, harness: str, session_override: str | None = None
    ) -> tuple[str, str]:
        receipt = record_request(self.clock, Request(project, uuid4().hex[:8], lead, "mid", "B"))
        attempt = begin_attempt(self.clock, receipt).id
        if harness == "antigravity":
            session = session_override or str(uuid4())
            ag_home = self.clock / f"ag-{attempt}"
            ag_home.mkdir(mode=0o700, parents=True, exist_ok=True)
            with transaction(self.clock, initialize=False) as db:
                attempt_origin.reserve(
                    db,
                    self.clock,
                    attempt_origin.OriginStart(
                        attempt,
                        (f"spore-{attempt}", "antigravity", attempt),
                        deadline=AT + 60,
                    ),
                    app_home=ag_home,
                )
                db.execute(
                    "UPDATE attempt_origin_starts SET pid=?, started_at=?, native_session_id=? "
                    "WHERE attempt_id=?",
                    (400, AT, session, attempt),
                )
            return attempt, session
        session = session_override or (
            f"codex-{attempt[:8]}" if harness == "codex" else str(UUID(attempt))
        )
        token = attempt[:8] if harness == "codex" else attempt
        launch = launch_records.Launch(f"spore-{attempt}", token, self.clock / "launches")
        started = {
            kind: self._add_member(launch, kind, None if harness == "codex" else session)
            for kind in launch_records.dispatch_roles(harness)
        }
        pin_launch(self.clock, attempt, (launch.agent, harness, launch.id), started)
        with transaction(self.clock, initialize=False) as db:
            db.execute(READINESS)
            db.execute(
                "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
                (attempt, 1, uuid4().hex, session, True, True, None),
            )
        return attempt, session


def test_attribution_joins_permanent_agents_and_spores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = _Factory(tmp_path)
    monkeypatch.setattr("slimemold.spores.attempt_members.processes", lambda: factory.table)
    factory.add_launch("alpha-lead", Kind.CLAUDE, "claude-perm-1")
    factory.add_launch("beta-lead", Kind.CODEX_SERVER, "codex-perm-1")
    factory.add_launch("beta-lead", Kind.CODEX_TERMINAL, "codex-term-ignored")
    _, claude_sid = factory.add_spore("proj-a", "alpha-lead", "claude")
    _, codex_sid = factory.add_spore("proj-b", "beta-lead", "codex", "codex-spore-1")
    _, pi_sid = factory.add_spore("proj-c", "gamma-lead", "pi")
    _, ag_sid = factory.add_spore(
        "proj-d", "delta-lead", "antigravity", "66666666-6666-4666-8666-666666666666"
    )

    table = load_attribution(tmp_path)
    assert table.incomplete is False
    assert table.lookup("claude", "claude-perm-1") == Attribution("alpha-lead", None)
    assert table.lookup("codex", "codex-perm-1") == Attribution("beta-lead", None)
    assert table.lookup("codex", "codex-term-ignored") == Attribution(None, None)
    assert table.lookup("claude", claude_sid) == Attribution("alpha-lead", "proj-a")
    assert table.lookup("codex", codex_sid) == Attribution("beta-lead", "proj-b")
    assert table.lookup("pi", pi_sid) == Attribution("gamma-lead", "proj-c")
    assert table.lookup("antigravity", ag_sid) == Attribution("delta-lead", "proj-d")
    assert table.lookup("claude", "unknown-session") == Attribution(None, None)
    assert table.lookup("pi", "claude-perm-1") == Attribution(None, None)


def test_attribution_never_leaks_orphan_spore_handle_and_drops_conflicts(tmp_path: Path) -> None:
    factory = _Factory(tmp_path)
    orphan = "a" * 32
    factory.add_launch(f"spore-{orphan}", Kind.CLAUDE, str(UUID(orphan)))
    factory.add_launch("alpha-lead", Kind.PI, "conflict-sid")
    factory.add_launch("beta-lead", Kind.PI, "conflict-sid")
    factory.add_launch("alpha-lead", Kind.PI, "known-root")

    table = load_attribution(tmp_path)
    assert table.incomplete is True
    assert table.lookup("claude", str(UUID(orphan))) == Attribution(None, None)
    assert table.lookup("pi", "conflict-sid", "known-root") == Attribution(None, None)


def test_attribution_empty_clock_dir_is_complete(tmp_path: Path) -> None:
    table = load_attribution(tmp_path)
    assert table.incomplete is False
    assert table.lookup("claude", "anything") == Attribution(None, None)


def test_attribution_damaged_dispatch_marks_incomplete_and_keeps_launches(tmp_path: Path) -> None:
    factory = _Factory(tmp_path)
    factory.add_launch("alpha-lead", Kind.CLAUDE, "claude-ok")
    bad_db = tmp_path / "dispatch.sqlite3"
    fd = os.open(bad_db, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(b"not a sqlite database")

    table = load_attribution(tmp_path)
    assert table.incomplete is True
    assert table.lookup("claude", "claude-ok") == Attribution("alpha-lead", None)


def test_attribution_rejects_spore_lead_damaged_launch_and_cross_harness_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = _Factory(tmp_path)
    monkeypatch.setattr("slimemold.spores.attempt_members.processes", lambda: factory.table)

    # A spore handle stored as requests.lead is rejected and never emitted
    _, bad_lead_sid = factory.add_spore("proj-x", f"spore-{'9' * 32}", "claude")

    # Conflicting launch record with different harness quarantines the dispatch claim too
    codex_attempt, codex_sid = factory.add_spore("proj-y", "beta-lead", "codex", "codex-conflict-1")
    factory.add_launch(f"spore-{codex_attempt}", Kind.CLAUDE, "claude-mismatch-sid")

    # Damaged file in launches/ marks incomplete while preserving valid records
    factory.add_launch("alpha-lead", Kind.PI, "pi-ok")
    damaged = tmp_path / "launches/damaged.json"
    fd = os.open(damaged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("{not valid json")

    table = load_attribution(tmp_path)
    assert table.incomplete is True
    assert table.lookup("claude", bad_lead_sid) == Attribution(None, None)
    assert table.lookup("codex", codex_sid) == Attribution(None, None)
    assert table.lookup("claude", "claude-mismatch-sid") == Attribution(None, None)
    assert table.lookup("pi", "pi-ok") == Attribution("alpha-lead", None)


def _line(harness: str, session: str | None, **changed: object) -> str:
    row = {"schema_version": 1, "agent": harness, "native_session_id": session, "status": "success"}
    return json.dumps({**row, **changed})


def _log(clock: Path, name: str, *lines: str) -> Path:
    path = clock / child_runs.DIRECTORY / name
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.touch(mode=0o600)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def test_child_runs_belong_to_the_launch_that_names_their_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = _Factory(tmp_path)
    monkeypatch.setattr("slimemold.spores.attempt_members.processes", lambda: factory.table)
    attempt, _ = factory.add_spore("proj-a", "alpha-lead", "claude")
    _log(
        tmp_path,
        f"beta-lead.{'1' * 32}.jsonl",
        _line("claude", "child-1", owner="gamma-lead"),
        _line("claude", "child-1"),
        _line("codex", None, status="timeout"),
        _line("opencode", "ses/unsupported:1"),
    )
    _log(tmp_path, "beta-lead.0123abcd.jsonl", _line("antigravity", "child-2"))
    _log(tmp_path, f"spore-{attempt}.{'2' * 32}.jsonl", _line("pi", "child-3"))

    table = load_attribution(tmp_path)
    assert table.incomplete is False
    assert table.lookup("claude", "child-1") == Attribution("beta-lead", None)
    assert table.lookup("antigravity", "child-2") == Attribution("beta-lead", None)
    assert table.lookup("pi", "child-3") == Attribution("alpha-lead", "proj-a")
    assert table.lookup("claude", "nested", "child-1") == Attribution("beta-lead", None)


def test_a_child_run_of_two_owners_or_an_unknown_worker_stays_unowned(tmp_path: Path) -> None:
    factory = _Factory(tmp_path)
    factory.add_launch("alpha-lead", Kind.CLAUDE, "direct")
    beta = f"beta-lead.{'1' * 32}.jsonl"
    _log(tmp_path, beta, _line("claude", "direct"), _line("pi", "shared"), _line("pi", "orphan"))
    _log(tmp_path, f"gamma-lead.{'2' * 32}.jsonl", _line("pi", "shared"))
    assert load_attribution(tmp_path).incomplete is False
    _log(tmp_path, f"spore-{'9' * 32}.{'3' * 32}.jsonl", _line("pi", "orphan"))

    table = load_attribution(tmp_path)
    assert table.incomplete is True
    assert table.lookup("claude", "direct") == Attribution(None, None)
    assert table.lookup("pi", "shared") == Attribution(None, None)
    assert table.lookup("pi", "orphan") == Attribution(None, None)


@pytest.mark.parametrize(
    "bad",
    [
        "{not json",
        "[]",
        _line("pi", "bad", schema_version=2),
        _line("pi", "bad", schema_version=True),
        _line("pi", "bad", agent=7),
        _line("pi", "../bad"),
        '{"schema_version": 1, "agent": "pi"}',
    ],
)
def test_a_damaged_child_run_line_is_reported_and_the_others_count(
    tmp_path: Path, bad: str
) -> None:
    _log(tmp_path, f"beta-lead.{'1' * 32}.jsonl", bad, _line("pi", "good"))
    table = load_attribution(tmp_path)
    assert table.incomplete is True
    assert table.by_session == {("pi", "good"): Attribution("beta-lead", None)}


@pytest.mark.parametrize(
    "damage",
    ["name", "link", "folder", "size", "total", "open", "mode", "hardlink", "count"],
)
def test_an_unusable_child_run_log_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    line = _line("pi", "child")
    path = _log(tmp_path, f"beta-lead.{'1' * 32}.jsonl", line)
    assert load_attribution(tmp_path).incomplete is False
    match damage:
        case "name":
            path.rename(path.with_name("Beta.jsonl"))
        case "link":
            path.rename(tmp_path / "elsewhere")
            path.symlink_to(tmp_path / "elsewhere")
        case "folder":
            path.unlink()
            path.mkdir()
        case "size":
            monkeypatch.setattr(child_runs, "LOG_BYTES", len(line))
        case "total":
            monkeypatch.setattr(child_runs, "TOTAL_BYTES", len(line))
        case "open":
            path.parent.chmod(0o755)
        case "mode":
            path.chmod(0o644)
        case "hardlink":
            (tmp_path / "elsewhere").hardlink_to(path)
        case "count":
            monkeypatch.setattr(child_runs, "LOG_LIMIT", 0)
    table = load_attribution(tmp_path)
    assert table.incomplete is True
    assert table.lookup("pi", "child") == Attribution(None, None)


def _attach(
    clock: Path,
    agent: str,
    session: str | None,
    *,
    kind: attached_records.AttachedKind = "side",
    harness: str = "claude",
) -> Path:
    record = attached_records.AttachedRecord(
        record_id=uuid4().hex,
        kind=kind,
        agent=agent,
        name="unrelated-name",
        harness=harness,
        session_id=session,
        home=None,
        started_at=AT,
        pane=None,
        process=None,
        ended_at=None,
    )
    return attached_records.write_record(clock, record)


@pytest.mark.parametrize("kind", ["side", "fork"])
def test_an_attached_session_belongs_to_the_agent_it_was_started_from(
    tmp_path: Path, kind: attached_records.AttachedKind
) -> None:
    _attach(tmp_path, "alpha-lead", "attached-1", kind=kind, harness="pi")

    table = load_attribution(tmp_path)
    assert table.incomplete is False
    assert table.by_session == {("pi", "attached-1"): Attribution("alpha-lead", None)}


def test_an_attached_session_of_a_worker_belongs_to_its_lead_and_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = _Factory(tmp_path)
    monkeypatch.setattr("slimemold.spores.attempt_members.processes", lambda: factory.table)
    attempt, _ = factory.add_spore("proj-a", "alpha-lead", "claude")
    _attach(tmp_path, f"spore-{attempt}", "worker-fork", kind="fork")

    table = load_attribution(tmp_path)
    assert table.incomplete is False
    assert table.lookup("claude", "worker-fork") == Attribution("alpha-lead", "proj-a")


@pytest.mark.parametrize("agent", [f"spore-{'9' * 32}", "Not A Name"])
def test_an_attached_session_without_a_usable_owner_stays_unowned(
    tmp_path: Path, agent: str
) -> None:
    factory = _Factory(tmp_path)
    factory.add_launch("alpha-lead", Kind.CLAUDE, "attached-1")
    _attach(tmp_path, agent, "attached-1")

    table = load_attribution(tmp_path)
    assert table.incomplete is True
    assert table.by_session == {("claude", "attached-1"): Attribution(None, None)}


def test_an_attached_session_without_a_native_id_is_skipped(tmp_path: Path) -> None:
    _attach(tmp_path, "alpha-lead", None, harness="codex")

    table = load_attribution(tmp_path)
    assert table.incomplete is False
    assert table.by_session == {}


@pytest.mark.parametrize("source", ["attached", "launch", "dispatch", "child-run"])
def test_an_attached_session_claimed_by_another_owner_stays_unowned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    factory = _Factory(tmp_path)
    monkeypatch.setattr("slimemold.spores.attempt_members.processes", lambda: factory.table)
    session = "shared"
    match source:
        case "attached":
            _attach(tmp_path, "beta-lead", session)
        case "launch":
            factory.add_launch("beta-lead", Kind.CLAUDE, session)
        case "dispatch":
            _, session = factory.add_spore("proj-b", "beta-lead", "claude")
        case "child-run":
            _log(tmp_path, f"beta-lead.{'1' * 32}.jsonl", _line("claude", session))
    before = load_attribution(tmp_path).lookup("claude", session)
    assert before.agent == "beta-lead"
    _attach(tmp_path, "alpha-lead", session)

    table = load_attribution(tmp_path)
    assert table.incomplete is False
    assert table.lookup("claude", session) == Attribution(None, None)


@pytest.mark.parametrize("damage", ["malformed", "mode", "symlink"])
def test_a_damaged_attached_record_is_reported_and_the_others_count(
    tmp_path: Path, damage: str
) -> None:
    _attach(tmp_path, "alpha-lead", "good")
    path = _attach(tmp_path, "beta-lead", "bad")
    match damage:
        case "malformed":
            path.write_text("{not json", encoding="utf-8")
        case "mode":
            path.chmod(0o644)
        case "symlink":
            path.rename(tmp_path / "elsewhere")
            path.symlink_to(tmp_path / "elsewhere")

    table = load_attribution(tmp_path)
    assert table.incomplete is True
    assert table.by_session == {("claude", "good"): Attribution("alpha-lead", None)}


def test_load_agent_groups_discovers_folders_and_tolerates_unreadable_or_ambiguous(
    tmp_path: Path,
) -> None:
    manifest = 'harness = "claude"\nmodel = "claude-sonnet"\neffort = "medium"\n'
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "strengths.toml").write_text("not = [valid", encoding="utf-8")
    for rel in (
        "leads/alpha-lead/agent.toml",
        "keepers/beta-keeper/agent.toml",
        "solo/agent.toml",
        "spore/reserved-agent/agent.toml",
        "leads/dup-agent/agent.toml",
        "keepers/dup-agent/agent.toml",
        "z-valid/broken-dup/agent.toml",
    ):
        path = agents / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(manifest, encoding="utf-8")

    # Broken definition sorted before a valid duplicate still marks the name ambiguous
    broken_dup = agents / "a-broken/broken-dup/agent.toml"
    broken_dup.parent.mkdir(parents=True, exist_ok=True)
    broken_dup.write_text("not = [valid", encoding="utf-8")

    broken = agents / "leads/broken-agent/agent.toml"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("not = [valid", encoding="utf-8")

    linked_dir = agents / "keepers/linked-agent"
    linked_dir.mkdir(parents=True, exist_ok=True)
    (linked_dir / "agent.toml").symlink_to(agents / "leads/alpha-lead/agent.toml")

    locked = agents / "locked"
    (locked / "hidden").mkdir(parents=True, exist_ok=True)
    (locked / "hidden/agent.toml").write_text(manifest, encoding="utf-8")
    locked.chmod(0o000)
    try:
        groups = load_agent_groups(agents)
    finally:
        locked.chmod(0o700)

    assert groups == {"alpha-lead": "leads", "beta-keeper": "keepers"}
    assert load_agent_groups(tmp_path / "does-not-exist") == {}

    unreadable_root = tmp_path / "unreadable-agents"
    unreadable_root.mkdir()
    unreadable_root.chmod(0o000)
    try:
        assert load_agent_groups(unreadable_root) == {}
    finally:
        unreadable_root.chmod(0o700)
