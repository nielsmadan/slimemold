import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from fixtures.launch_fixture import Installation, build_runtime
from sessions.test_fork_start import (
    CODEX_MODEL,
    MODEL,
    PI_MODEL,
    PI_PROVIDER,
    Forks,
)
from sessions.test_side_session import AGENT, Sides
from slimemold.cli import main
from slimemold.runtime import launch_records
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, processes
from slimemold.sessions import (
    attached_records,
    fork_attach,
    fork_start,
    launcher,
    recorded_sessions,
    session_capture,
    side_records,
    terminal,
)
from slimemold.sessions.attach_start import REFUSED, Stop
from slimemold.sessions.attached_records import AttachedRecord, PaneProof
from slimemold.sessions.fork_attach import Original
from slimemold.sessions.fork_pane import ForkRecord, PaneStart
from slimemold.sessions.fork_start import ForkPane

TMUX = shutil.which("tmux")
STAMP = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
AT = int(STAMP.timestamp())
SIDE_SID = "bbbbbbbb-0000-4000-8000-000000000001"
FORK_SID = "bbbbbbbb-0000-4000-8000-000000000002"
CODEX_SID = "bbbbbbbb-0000-7000-8000-000000000003"
ORIG_SID = "bbbbbbbb-0000-4000-8000-000000000004"


def _proof(mark: str = "a" * 32) -> PaneProof:
    return PaneProof("/srv/tmux.sock", (1, 2), "42 1700000000", mark)


def _rows(doc: dict[str, object]) -> dict[str, dict[str, object]]:
    sessions = doc["sessions"]
    assert isinstance(sessions, list)
    result: dict[str, dict[str, object]] = {}
    for row in sessions:
        assert isinstance(row, dict)
        sid = row["session_id"]
        assert isinstance(sid, str)
        result[sid] = row
    return result


def _record(  # noqa: PLR0913
    *,
    record_id: str | None = None,
    kind: attached_records.AttachedKind = "side",
    agent: str = "lead-a",
    name: str = "custom-unrelated-name",
    harness: str = "claude",
    session_id: str | None = SIDE_SID,
    home: str | None = "/homes/claude",
    started_at: int = AT,
    pane: PaneProof | None = None,
    process: Generation | None = None,
    ended_at: int | None = None,
    ended_at_observed: bool = False,
) -> AttachedRecord:
    rid = record_id or uuid4().hex
    return AttachedRecord(
        record_id=rid,
        kind=kind,
        agent=agent,
        name=name,
        harness=harness,
        session_id=session_id,
        home=home,
        started_at=started_at,
        pane=_proof(rid) if pane is None else pane,
        process=process,
        ended_at=ended_at,
        ended_at_observed=ended_at_observed,
    )


def test_attached_record_round_trip_and_non_clobbering_updates(tmp_path: Path) -> None:
    clock = tmp_path / "clock"
    rec = _record(session_id=None, process=None, ended_at=None)
    path = attached_records.write_record(clock, rec)
    assert path.stat().st_mode & 0o777 == 0o600
    assert attached_records.read_record(path) == rec

    pin = Generation(4321, AT + 1)
    updated = attached_records.update_record(path, process=pin)
    assert updated is not None
    assert updated.process == pin
    assert updated.session_id is None

    updated = attached_records.update_record(path, session_id=CODEX_SID)
    assert updated is not None
    assert updated.session_id == CODEX_SID
    assert updated.process == pin

    with pytest.raises(ValueError, match="different session id"):
        attached_records.update_record(path, session_id=SIDE_SID)

    ended = attached_records.update_record(path, ended_at=AT + 60, ended_at_observed=True)
    assert ended is not None
    assert ended.ended_at == AT + 60
    assert ended.ended_at_observed is True
    again = attached_records.update_record(path, ended_at=AT + 120, ended_at_observed=False)
    assert again == ended


def test_attached_record_prune_respects_retention_and_live_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    old_dead = _record(
        record_id="1" * 32,
        process=Generation(501, AT),
        ended_at=AT + 10,
        ended_at_observed=True,
    )
    old_live = _record(
        record_id="2" * 32,
        process=Generation(502, AT),
        ended_at=AT + 10,
        ended_at_observed=True,
    )
    recent_dead = _record(
        record_id="3" * 32,
        process=Generation(503, AT),
        ended_at=AT + 1000,
        ended_at_observed=True,
    )
    still_open = _record(record_id="4" * 32, ended_at=None)
    paths = {
        r.record_id: attached_records.write_record(clock, r)
        for r in (old_dead, old_live, recent_dead, still_open)
    }
    table = {
        os.getpid(): Process(1, STAMP, "pytest"),
        502: Process(1, STAMP, "claude"),
    }
    monkeypatch.setattr(attached_records, "processes", lambda: table)

    attached_records.prune(attached_records.attached_directory(clock), before=AT + 500)
    assert not paths["1" * 32].exists()
    assert paths["2" * 32].exists()
    assert paths["3" * 32].exists()
    assert paths["4" * 32].exists()


def test_recorded_lists_side_and_fork_sessions_with_kind_and_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = tmp_path / "slimemold/clock"
    side_open = _record(
        kind="side",
        agent="alder",
        name="alder-go-1",
        harness="claude",
        session_id=SIDE_SID,
        home="/homes/claude",
        process=Generation(700, AT),
        ended_at=None,
    )
    fork_ended = _record(
        kind="fork",
        agent="birch",
        name="birch-fork-1",
        harness="pi",
        session_id=FORK_SID,
        home="/homes/pi",
        process=Generation(701, AT),
        ended_at=AT + 120,
        ended_at_observed=True,
    )
    attached_records.write_record(clock, side_open)
    attached_records.write_record(clock, fork_ended)

    table = {
        os.getpid(): Process(1, STAMP, "pytest"),
        700: Process(1, STAMP, "claude"),
    }
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    monkeypatch.setattr(
        terminal,
        "command",
        lambda argv: subprocess.CompletedProcess(
            list(argv),
            0,
            json.dumps({"protocol": 1, "sessions": [], "problems": []}),
            "",
        ),
    )

    assert main(["sessions", "--recorded", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["problems"] == []
    by_id = {row["session_id"]: row for row in doc["sessions"]}
    assert by_id == {
        SIDE_SID: {
            "harness": "claude",
            "session_id": SIDE_SID,
            "home": "/homes/claude",
            "agent": "alder",
            "spore": None,
            "kind": "side",
            "running": True,
            "ended_at": None,
            "resume": False,
        },
        FORK_SID: {
            "harness": "pi",
            "session_id": FORK_SID,
            "home": "/homes/pi",
            "agent": "birch",
            "spore": None,
            "kind": "fork",
            "running": False,
            "ended_at": "2026-06-01T12:02:00Z",
            "resume": False,
        },
    }


def test_reused_session_name_keeps_both_durable_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    first = _record(
        record_id="a" * 32,
        kind="side",
        agent="alder",
        name="alder-go-1",
        session_id=SIDE_SID,
        ended_at=AT + 60,
        ended_at_observed=True,
    )
    second = _record(
        record_id="b" * 32,
        kind="side",
        agent="alder",
        name="alder-go-1",
        session_id=FORK_SID,
        ended_at=AT + 120,
        ended_at_observed=True,
    )
    attached_records.write_record(clock, first)
    attached_records.write_record(clock, second)
    table = {os.getpid(): Process(1, STAMP, "pytest")}
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    doc = recorded_sessions.document(clock, lambda: ({}, [], True))
    sessions = doc["sessions"]
    assert isinstance(sessions, list)
    assert {row["session_id"] for row in sessions} == {SIDE_SID, FORK_SID}
    assert doc["problems"] == []


def test_fork_colliding_with_agents_own_session_is_a_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    table = {
        os.getpid(): Process(1, STAMP, "pytest"),
        900: Process(1, STAMP, "host"),
        901: Process(900, STAMP, "claude"),
    }
    launch = launch_records.Launch("alder", uuid4().hex, clock / "launches", "/homes/claude")
    item = launch_records.Member(Kind.CLAUDE, uuid4().hex, 900, 901, ORIG_SID)
    launch_records.started(launch, item, table)
    launch_records.ended(launch, item, AT + 30)
    del table[900], table[901]

    attached_records.write_record(
        clock,
        _record(
            kind="fork",
            agent="alder",
            harness="claude",
            session_id=ORIG_SID,
            home="/homes/claude",
            ended_at=AT + 60,
            ended_at_observed=True,
        ),
    )
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    doc = recorded_sessions.document(clock, lambda: ({}, [], True))
    assert doc["sessions"] == []
    problems = doc["problems"]
    assert isinstance(problems, list)
    assert any("more than one owner" in p and "fork of alder" in p for p in problems)


def test_recorded_codex_side_session_accounts_for_live_codex_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    attached_records.write_record(
        clock,
        _record(
            kind="side",
            agent="birch",
            harness="codex",
            session_id=CODEX_SID,
            home="/homes/codex",
            process=Generation(810, AT),
            ended_at=None,
        ),
    )
    attached_records.write_record(
        clock,
        _record(
            kind="fork",
            agent="birch",
            harness="codex",
            session_id=FORK_SID,
            home="/homes/codex",
            process=Generation(811, AT),
            ended_at=AT + 60,
            ended_at_observed=True,
        ),
    )
    table = {
        os.getpid(): Process(1, STAMP, "pytest"),
        810: Process(1, STAMP, "codex"),
    }
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    doc = recorded_sessions.document(clock, lambda: ({}, [], True))
    assert doc["problems"] == []
    by_id = _rows(doc)
    assert by_id[CODEX_SID]["running"] is True
    assert by_id[FORK_SID]["running"] is False
    assert by_id[FORK_SID]["ended_at"] == "2026-06-01T12:01:00Z"


def test_pre_update_side_sessions_and_forks_prove_or_report_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    side_dir = clock / side_records.SIDE_DIRECTORY
    fork_dir = clock / fork_start.DIRECTORY
    side_dir.mkdir(mode=0o700, parents=True)
    fork_dir.mkdir(mode=0o700, parents=True)

    sock_path = tmp_path / "tmux.sock"
    sock_path.write_text("")

    def write_private(path: Path, body: object) -> None:
        path.write_text(json.dumps(body))
        path.chmod(0o600)

    def make_side(name: str, mark: str, harness: str = "codex") -> None:
        write_private(
            side_dir / f"{name}.side",
            {
                "schema_version": 1,
                "agent": "lead-a",
                "name": name,
                "harness": harness,
                "topic": None,
                "started_at": AT,
            },
        )
        write_private(
            side_dir / f"{name}.json",
            ForkRecord(
                f"side:{name}",
                str(sock_path),
                (1, 2),
                "42 1700000000",
                mark,
                PaneStart("/homes/codex", "/work", ("codex",), (), "CODEX_HOME"),
            ).fields(),
        )

    make_side("provable-one", "1" * 32)
    make_side("unprovable-one", "2" * 32)
    make_side("ended-one", "3" * 32)

    op_good, op_nosrc = "a" * 32, "b" * 32
    for op, sid in ((op_good, FORK_SID), (op_nosrc, ORIG_SID)):
        write_private(
            fork_dir / f"{op}.{sid}.json",
            ForkRecord(
                "digest",
                str(sock_path),
                (1, 2),
                "42 1700000000",
                op,
                PaneStart("/homes/claude", "/work", ("claude",), (), "CLAUDE_CONFIG_DIR"),
            ).fields(),
        )
    write_private(
        fork_dir / f"{op_good}.{FORK_SID}.source",
        {"schema_version": 1, "agent": "cedar", "made": AT},
    )

    panes = {
        "1" * 32: ForkPane("%10", 500, "provable-one", dead=False),
        "2" * 32: ForkPane("%11", 501, "unprovable-one", dead=False),
        "3" * 32: None,
    }
    monkeypatch.setattr(
        fork_start,
        "pane_of",
        lambda rec, _env, *, release=True: panes.get(rec.mark),
    )
    table = {
        1: Process(0, STAMP, "launchd"),
        os.getpid(): Process(1, STAMP, "pytest"),
        500: Process(1, STAMP, "python"),
        510: Process(500, STAMP, "codex"),
        501: Process(1, STAMP, "python"),
    }
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    reported = {
        ("codex", CODEX_SID): [
            {
                "protocol": 1,
                "agent": "codex",
                "running": True,
                "remoteHost": None,
                "session": {"id": CODEX_SID},
                "process": {
                    "pid": 510,
                    "startedAt": STAMP.isoformat().replace("+00:00", "Z"),
                    "host": socket.gethostname(),
                },
                "tmux": {
                    "socket": str(sock_path),
                    "pane": "%10",
                    "sessionName": "provable-one",
                },
            }
        ]
    }
    doc = recorded_sessions.document(clock, lambda: (reported, [], True))
    by_id = _rows(doc)
    assert set(by_id) == {CODEX_SID, FORK_SID}
    assert by_id[CODEX_SID]["kind"] == "side"
    assert by_id[CODEX_SID]["agent"] == "lead-a"
    assert by_id[CODEX_SID]["running"] is True
    assert by_id[FORK_SID]["kind"] == "fork"
    assert by_id[FORK_SID]["agent"] == "cedar"
    assert by_id[FORK_SID]["running"] is False

    problems = doc["problems"]
    assert isinstance(problems, list)
    assert any("unprovable-one" in p and "could not be proved" in p for p in problems)
    assert any("ended-one" in p and "without a recorded session ID" in p for p in problems)
    assert any(op_nosrc in p and "missing source agent metadata" in p for p in problems)


def test_reconcile_adopts_legacy_backfills_codex_and_marks_observed_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    open_codex = _record(
        record_id="c" * 32,
        kind="side",
        agent="birch",
        name="birch-side",
        harness="codex",
        session_id=None,
        home="/homes/codex",
        pane=PaneProof("/srv/sock", (1, 2), "42 1700000000", "c" * 32),
        process=Generation(610, AT),
        ended_at=None,
    )
    open_path = attached_records.write_record(clock, open_codex)
    live_pane: dict[str, ForkPane | None] = {
        "c" * 32: ForkPane("%20", 600, "birch-side", dead=False)
    }
    monkeypatch.setattr(
        side_records,
        "pane_of_proof",
        lambda proof, _env: live_pane.get(proof.mark),
    )
    table = {
        1: Process(0, STAMP, "launchd"),
        os.getpid(): Process(1, STAMP, "pytest"),
        600: Process(1, STAMP, "python"),
        610: Process(600, STAMP, "codex"),
    }
    monkeypatch.setattr(side_records, "processes", lambda: table)
    reported = {
        ("codex", CODEX_SID): [
            {
                "protocol": 1,
                "agent": "codex",
                "running": True,
                "remoteHost": None,
                "session": {"id": CODEX_SID},
                "process": {
                    "pid": 610,
                    "startedAt": STAMP.isoformat().replace("+00:00", "Z"),
                    "host": socket.gethostname(),
                },
                "tmux": {
                    "socket": "/srv/sock",
                    "pane": "%20",
                    "sessionName": "birch-side",
                },
            }
        ]
    }
    errors = side_records.reconcile_attached(clock, {}, AT + 30, lambda: (reported, [], True))
    assert errors == []
    backfilled = attached_records.read_record(open_path)
    assert backfilled is not None
    assert backfilled.session_id == CODEX_SID
    assert backfilled.ended_at is None

    # Incomplete reporter must fail closed and NOT mark ended even when process/pane vanish.
    live_pane["c" * 32] = None
    del table[610]
    errors = side_records.reconcile_attached(
        clock, {}, AT + 60, lambda: ({}, ["hooklinesinker failed"], False)
    )
    assert errors == []
    still_open = attached_records.read_record(open_path)
    assert still_open is not None and still_open.ended_at is None

    # Complete clean report observes the end.
    errors = side_records.reconcile_attached(clock, {}, AT + 90, lambda: ({}, [], True))
    assert errors == []
    ended = attached_records.read_record(open_path)
    assert ended is not None
    assert ended.ended_at == AT + 90
    assert ended.ended_at_observed is True


def test_launcher_side_arguments_accept_session_id(tmp_path: Path) -> None:
    prompt = tmp_path / "notice.md"
    prompt.write_text("Notice.\n")
    python = Path("/venv/bin/python")

    claude_args = launcher.claude_side_arguments(
        "lead-a-abc1", MODEL, "high", prompt, "Hello.", session_id=SIDE_SID
    )
    claude_plan = launcher.plan_launch(python, "claude", claude_args)
    assert claude_plan.native_session_id == UUID(SIDE_SID)
    assert "--session-id" in claude_plan.argv
    assert claude_plan.argv[claude_plan.argv.index("--session-id") + 1] == SIDE_SID

    pi_args = launcher.pi_side_arguments(
        "lead-a-abc2", (PI_PROVIDER, PI_MODEL), "high", prompt, "Hello.", session_id=FORK_SID
    )
    pi_plan = launcher.plan_launch(python, "pi", pi_args)
    assert pi_plan.native_session_id == UUID(FORK_SID)
    assert "--session-id" in pi_plan.argv
    assert pi_plan.argv[pi_plan.argv.index("--session-id") + 1] == FORK_SID


def test_make_fork_refuses_receipt_repeating_original_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "claude-home"
    cwd = tmp_path / "work"
    cwd.mkdir()
    project = home / "projects" / fork_start.project_folder(cwd)
    project.mkdir(parents=True)
    native = project / f"{ORIG_SID}.jsonl"
    native.write_text("{}\n")

    prompt = tmp_path / "lead-a.md"
    prompt.write_text("You are lead-a.\n")
    launcher_file = tmp_path / "launcher.toml"
    launcher_file.write_text(
        f'path_first = []\npath_last = ["/usr/bin", "/bin"]\npass = []\n'
        f'[claude]\nhome = "{home}"\nrequired_secrets = []\noptional_secrets = []\n'
    )
    original = Original("lead-a", MODEL, "high", prompt, cwd, "claude", "anthropic")
    edges = fork_attach.Edges(
        tmp_path,
        {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        lambda argv: subprocess.CompletedProcess(list(argv), 0, "", ""),
        lambda _: None,
        now=lambda: float(AT),
    )
    fake_rl = tmp_path / "rl"
    fake_rl.write_text("#!/bin/sh\nexit 0\n")
    fake_rl.chmod(0o700)
    tools = fork_attach.Tools(str(fake_rl), tmp_path / "verified.json", launcher_file)
    monkeypatch.setattr(fork_attach, "original_socket", lambda *_a, **_k: tmp_path / "sock")
    monkeypatch.setattr(fork_start, "launch_path", lambda *_a, **_k: "/usr/bin:/bin")
    monkeypatch.setattr(fork_start, "reserve_fork_name", lambda *_a, **_k: "lead-a-fork-1")
    monkeypatch.setattr(fork_attach, "_live_binding_harness", lambda *_a, **_k: "claude")
    monkeypatch.setattr(
        fork_attach,
        "captured",
        lambda *_a, **_k: session_capture.Capture(
            ORIG_SID, tmp_path / "cap.jsonl", "0" * 64, 10, None, "anthropic"
        ),
    )
    monkeypatch.setattr(session_capture, "discard", lambda *_a, **_k: None)
    monkeypatch.setattr(
        fork_attach,
        "forked",
        lambda *_a, **_k: {
            "version": 1,
            "status": "created",
            "operation_id": "a" * 32,
            "harness": "claude-code",
            "session_id": ORIG_SID,
            "destination_home": str(home),
            "cwd": str(cwd),
            "native_path": str(native),
            "destination_provider": "anthropic",
            "destination_model": MODEL,
            "omitted_setup": [],
            "hidden_context": [],
        },
    )
    with pytest.raises(Stop) as info:
        fork_attach.make_fork(original, tools, tmp_path / "fork-starts", edges)
    assert info.value.code == REFUSED
    assert "original session ID" in str(info.value)


@pytest.fixture(scope="module")
def attached_runtime(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_runtime(tmp_path_factory.mktemp("attached-runtimes").resolve() / "v1")


@pytest.fixture
def private_sides(
    attached_runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Sides]:
    if TMUX is None:
        pytest.skip("tmux not installed")
    site = Installation(tmp_path, attached_runtime)
    sockets = Path(tempfile.mkdtemp(prefix="att-side-", dir="/tmp"))
    monkeypatch.setattr(fork_start, "service_home", lambda: site.home)
    monkeypatch.setattr(fork_start, "SETTLE_SECONDS", 0.2)
    monkeypatch.setattr(
        fork_start,
        "runtime_python",
        lambda _prefix, _origin, *, isolated: site.current / "bin/python",
    )
    monkeypatch.setattr(fork_start, "check_start", lambda _python, _home: None)
    monkeypatch.setattr(sys, "prefix", str(site.current))
    fixture = Sides(site, sockets)
    try:
        yield fixture
    finally:
        fixture.stop()
        shutil.rmtree(sockets, ignore_errors=True)


@pytest.fixture
def private_forks(
    attached_runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Forks]:
    if TMUX is None:
        pytest.skip("tmux not installed")
    site = Installation(tmp_path, attached_runtime)
    sockets = Path(tempfile.mkdtemp(prefix="att-fork-", dir="/tmp"))
    monkeypatch.setattr(fork_start, "service_home", lambda: site.home)
    fixture = Forks(site, sockets)
    try:
        yield fixture
    finally:
        for sock in list(sockets.iterdir()):
            fixture.stop(sock)
        shutil.rmtree(sockets, ignore_errors=True)


def _codex_report_for(
    sides: Sides, rec: AttachedRecord, sid: str
) -> dict[tuple[str, str], list[dict[str, object]]]:
    assert rec.pane is not None and rec.process is not None
    pane = side_records.pane_of_proof(rec.pane, sides.env())
    assert pane is not None and rec.process.pid in processes()
    started_iso = (
        datetime.fromtimestamp(rec.process.started_at, UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    return {
        ("codex", sid): [
            {
                "protocol": 1,
                "agent": "codex",
                "running": True,
                "remoteHost": None,
                "session": {"id": sid},
                "process": {
                    "pid": rec.process.pid,
                    "startedAt": started_iso,
                    "host": socket.gethostname(),
                },
                "tmux": {
                    "socket": str(sides.socket),
                    "pane": pane.pane,
                    "sessionName": pane.session,
                },
            }
        ]
    }


def _side_original(sides: Sides, harness: str) -> Original:
    if harness == "claude":
        return Original("alder", MODEL, "high", sides.prompt, sides.cwd, "claude", "anthropic")
    if harness == "codex":
        return Original("birch", CODEX_MODEL, "high", sides.prompt, sides.cwd, "codex", "")
    return Original("cedar", PI_MODEL, "high", sides.prompt, sides.cwd, "pi", PI_PROVIDER)


def _without_host_codex(allowed_pid: int) -> dict[int, Process]:
    return {
        pid: proc
        for pid, proc in processes().items()
        if pid == allowed_pid or not Path(proc.executable).name.startswith("codex")
    }


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_private_tmux_side_session_opened_and_ended_appears_in_recorded(
    private_sides: Sides, harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper_pane = private_sides.tmux("list-panes", "-t", "keeper", "-F", "#{pane_id}").strip()
    private_sides.write_bindings((AGENT, "live", f"-S {private_sides.socket} keeper:{keeper_pane}"))
    clock = private_sides.site.home / ".local/state/slimemold/clock"
    orig = _side_original(private_sides, harness)

    opened = private_sides.open_original(orig, now=float(AT))
    name = opened.place[1].lstrip("=")

    records, problems = attached_records.list_records(attached_records.attached_directory(clock))
    assert problems == [] and len(records) == 1
    rec = records[0]
    assert (rec.kind, rec.agent, rec.harness, rec.name) == ("side", orig.agent, harness, name)
    assert rec.process is not None
    pinned_pid = rec.process.pid
    monkeypatch.setattr(recorded_sessions, "processes", lambda: _without_host_codex(pinned_pid))
    monkeypatch.setattr(side_records, "processes", lambda: _without_host_codex(pinned_pid))

    reported: dict[tuple[str, str], list[dict[str, object]]] = {}
    if harness == "codex":
        assert rec.session_id is None
        reported = _codex_report_for(private_sides, rec, CODEX_SID)
        assert (
            side_records.reconcile_attached(
                clock, private_sides.env(), AT + 30, lambda: (reported, [], True)
            )
            == []
        )
        expected_sid = CODEX_SID
    else:
        assert rec.session_id is not None
        expected_sid = rec.session_id
        argv = private_sides.runs(harness)[0]["argv"]
        assert isinstance(argv, list) and argv[argv.index("--session-id") + 1] == expected_sid

    live_doc = recorded_sessions.document(
        clock, lambda: (reported, [], True), env=private_sides.env()
    )
    assert live_doc["problems"] == []
    live_rows = _rows(live_doc)
    assert (live_rows[expected_sid]["kind"], live_rows[expected_sid]["agent"]) == (
        "side",
        orig.agent,
    )
    assert (live_rows[expected_sid]["running"], live_rows[expected_sid]["ended_at"]) == (True, None)

    private_sides.tmux("kill-session", "-t", f"={name}")
    deadline = time.monotonic() + 5.0
    while (
        name in private_sides.sessions() or rec.process.live(processes())
    ) and time.monotonic() < deadline:
        time.sleep(0.05)
    side_records.prune_stale_sides(private_sides.side_dir(), private_sides.env())
    assert list(private_sides.side_dir().glob(f"{name}.*")) == []
    assert (
        side_records.reconcile_attached(
            clock, private_sides.env(), AT + 120, lambda: ({}, [], True)
        )
        == []
    )

    ended_doc = recorded_sessions.document(clock, lambda: ({}, [], True), env=private_sides.env())
    assert ended_doc["problems"] == []
    ended_rows = _rows(ended_doc)
    row = ended_rows[expected_sid]
    assert (row["kind"], row["agent"], row["harness"], row["running"]) == (
        "side",
        orig.agent,
        harness,
        False,
    )
    assert row["ended_at"] is not None


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_private_tmux_fork_opened_and_ended_appears_in_recorded(
    private_forks: Forks, harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if harness == "claude":
        result = private_forks.start("--original", "lead-a")
    elif harness == "codex":
        result = private_forks.start_codex("--original", "lead-a")
    else:
        result = private_forks.start_pi("--original", "lead-a")
    expected_sid = str(result["session_id"])
    tmux_session = str(result["tmux_session"])
    clock = private_forks.site.home / ".local/state/slimemold/clock"
    env = {"HOME": str(private_forks.site.home), "PATH": os.environ["PATH"]}

    records, problems = attached_records.list_records(attached_records.attached_directory(clock))
    assert problems == []
    assert len(records) == 1
    rec = records[0]
    assert (rec.kind, rec.agent, rec.harness, rec.session_id) == (
        "fork",
        "lead-a",
        harness,
        expected_sid,
    )
    assert rec.process is not None
    pinned_pid = rec.process.pid
    monkeypatch.setattr(recorded_sessions, "processes", lambda: _without_host_codex(pinned_pid))
    monkeypatch.setattr(side_records, "processes", lambda: _without_host_codex(pinned_pid))

    live_doc = recorded_sessions.document(clock, lambda: ({}, [], True), env=env)
    assert live_doc["problems"] == []
    live_rows = _rows(live_doc)
    assert live_rows[expected_sid]["kind"] == "fork"
    assert live_rows[expected_sid]["agent"] == "lead-a"
    assert live_rows[expected_sid]["running"] is True
    assert live_rows[expected_sid]["ended_at"] is None

    private_forks.tmux("kill-session", "-t", f"={tmux_session}")
    deadline = time.monotonic() + 5.0
    while rec.process.live(processes()) and time.monotonic() < deadline:
        time.sleep(0.05)

    errors = side_records.reconcile_attached(clock, env, AT + 180, lambda: ({}, [], True))
    assert errors == []

    ended_doc = recorded_sessions.document(clock, lambda: ({}, [], True), env=env)
    assert ended_doc["problems"] == []
    ended_rows = _rows(ended_doc)
    assert ended_rows[expected_sid]["kind"] == "fork"
    assert ended_rows[expected_sid]["agent"] == "lead-a"
    assert ended_rows[expected_sid]["harness"] == harness
    assert ended_rows[expected_sid]["running"] is False
    assert ended_rows[expected_sid]["ended_at"] is not None


def test_pruning_does_not_resurrect_forks_or_emit_stale_side_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    fork_dir = clock / fork_start.DIRECTORY
    side_dir = clock / side_records.SIDE_DIRECTORY
    fork_dir.mkdir(mode=0o700, parents=True)
    side_dir.mkdir(mode=0o700, parents=True)

    op = "d" * 32
    mark = "e" * 32
    sock = tmp_path / "tmux.sock"
    sock.write_text("")
    fork_json = fork_dir / f"{op}.{FORK_SID}.json"
    fork_json.write_text(
        json.dumps(
            ForkRecord(
                "digest",
                str(sock),
                (1, 2),
                "42 1700000000",
                op,
                PaneStart("/homes/claude", "/work", ("claude",), (), "CLAUDE_CONFIG_DIR"),
            ).fields()
        )
    )
    fork_json.chmod(0o600)
    fork_src = fork_dir / f"{op}.{FORK_SID}.source"
    fork_src.write_text(json.dumps({"schema_version": 1, "agent": "lead-a", "made": AT}))
    fork_src.chmod(0o600)
    (fork_dir / f"{op}.{FORK_SID}.recorded").write_text("1\n")

    side_json = side_dir / "old-side.json"
    side_json.write_text(
        json.dumps(
            ForkRecord(
                "side:old-side",
                str(sock),
                (1, 2),
                "42 1700000000",
                mark,
                PaneStart("/homes/claude", "/work", ("claude",), (), "CLAUDE_CONFIG_DIR"),
            ).fields()
        )
    )
    side_json.chmod(0o600)
    side_meta = side_dir / "old-side.side"
    side_meta.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "agent": "lead-a",
                "name": "old-side",
                "harness": "claude",
                "topic": None,
                "started_at": AT,
            }
        )
    )
    side_meta.chmod(0o600)

    attached_records.write_record(
        clock,
        _record(
            record_id=op,
            kind="fork",
            agent="lead-a",
            name=f"fork-{op}",
            session_id=FORK_SID,
            pane=PaneProof(str(sock), (1, 2), "42 1700000000", op),
            ended_at=AT + 60,
            ended_at_observed=True,
        ),
    )
    attached_records.write_record(
        clock,
        _record(
            record_id=mark,
            kind="side",
            agent="lead-a",
            name="old-side",
            session_id=SIDE_SID,
            pane=PaneProof(str(sock), (1, 2), "42 1700000000", mark),
            ended_at=AT + 60,
            ended_at_observed=True,
        ),
    )
    table = {1: Process(0, STAMP, "launchd"), os.getpid(): Process(1, STAMP, "pytest")}
    monkeypatch.setattr(attached_records, "processes", lambda: table)
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    monkeypatch.setattr(side_records, "processes", lambda: table)
    monkeypatch.setattr(fork_start, "pane_of", lambda *_a, **_k: None)

    attached_records.prune(attached_records.attached_directory(clock), before=AT + 1000)
    assert attached_records.list_records(attached_records.attached_directory(clock)) == ([], [])
    assert not side_meta.exists()

    assert side_records.reconcile_attached(clock, {}, AT + 2000, lambda: ({}, [], True)) == []
    assert attached_records.list_records(attached_records.attached_directory(clock)) == ([], [])
    doc = recorded_sessions.document(clock, lambda: ({}, [], True))
    assert doc["sessions"] == [] and doc["problems"] == []


def test_reconcile_respects_startup_grace_and_version_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    starting = _record(
        record_id="f" * 32,
        kind="side",
        agent="lead-a",
        name="starting-side",
        session_id=SIDE_SID,
        started_at=AT,
        process=None,
        ended_at=None,
    )
    path = attached_records.write_record(clock, starting)
    table = {1: Process(0, STAMP, "launchd"), os.getpid(): Process(1, STAMP, "pytest")}
    monkeypatch.setattr(side_records, "processes", lambda: table)
    monkeypatch.setattr(side_records, "pane_of_proof", lambda *_a, **_k: None)

    assert side_records.reconcile_attached(clock, {}, AT + 30, lambda: ({}, [], True)) == []
    still = attached_records.read_record(path)
    assert still is not None and still.ended_at is None

    # Past startup grace, if record changes concurrently before lock, expected_version skips end.
    real_pane = side_records.pane_of_proof

    def mutate_during_probe(proof: PaneProof, env: dict[str, str]) -> ForkPane | None:
        attached_records.update_record(path, process=Generation(777, AT + 1))
        return real_pane(proof, env)

    monkeypatch.setattr(side_records, "pane_of_proof", mutate_during_probe)
    assert side_records.reconcile_attached(clock, {}, AT + 300, lambda: ({}, [], True)) == []
    after_race = attached_records.read_record(path)
    assert after_race is not None and after_race.ended_at is None


def test_write_if_missing_does_not_clobber_concurrent_record(tmp_path: Path) -> None:
    clock = tmp_path / "clock"
    real = _record(
        record_id="9" * 32,
        kind="fork",
        agent="lead-a",
        name="real-fork-name",
        session_id=FORK_SID,
        process=Generation(999, AT),
        ended_at=None,
    )
    attached_records.write_record(clock, real)
    synthetic = _record(
        record_id="9" * 32,
        kind="fork",
        agent="lead-a",
        name="fork-" + "9" * 32,
        session_id=FORK_SID,
        process=None,
        ended_at=None,
    )
    actual, _, created = attached_records.write_if_missing(clock, synthetic)
    assert created is False
    assert actual == real
    assert attached_records.read_record(attached_records.record_path(clock, "9" * 32)) == real


def test_prove_session_id_edge_and_negative_cases() -> None:
    proof = _proof("1" * 32)
    pane = ForkPane("%5", 500, "side-one", dead=False)
    host = socket.gethostname()
    table = {
        1: Process(0, STAMP, "launchd"),
        500: Process(1, STAMP, "python"),
        510: Process(500, STAMP, "codex"),
        900: Process(1, STAMP, "codex"),
    }
    started = STAMP.isoformat().replace("+00:00", "Z")

    def entry(
        sid: str,
        *,
        pid: int = 510,
        sock: str = "/srv/tmux.sock",
        remote: object = None,
        protocol: object = 1,
    ) -> dict[str, object]:
        return {
            "protocol": protocol,
            "agent": "codex",
            "running": True,
            "remoteHost": remote,
            "session": {"id": sid},
            "process": {"pid": pid, "startedAt": started, "host": host},
            "tmux": {"socket": sock, "pane": "%5", "sessionName": "side-one"},
        }

    # Malformed session ID + NUL/relative socket do not crash and still let valid record prove.
    mixed = {
        ("codex", "bad/id"): [entry("bad/id")],
        ("codex", SIDE_SID): [
            entry(SIDE_SID, sock="/srv/bad\x00sock"),
            entry(SIDE_SID, sock="rel/sock"),
        ],
        ("codex", CODEX_SID): [entry(CODEX_SID)],
    }
    assert side_records.prove_session_id("codex", proof, pane, mixed, table) == (
        CODEX_SID,
        Generation(510, AT),
    )

    # Multiple valid sessions in same pane -> fail closed.
    ambiguous = {
        ("codex", CODEX_SID): [entry(CODEX_SID)],
        ("codex", SIDE_SID): [entry(SIDE_SID)],
    }
    assert side_records.prove_session_id("codex", proof, pane, ambiguous, table) == (None, None)

    # Foreign remoteHost, non-descendant PID, boolean protocol, dead pin -> fail closed.
    bad_cases = [
        {("codex", CODEX_SID): [entry(CODEX_SID, remote="user@other-host")]},
        {("codex", CODEX_SID): [entry(CODEX_SID, pid=900)]},
        {("codex", CODEX_SID): [entry(CODEX_SID, protocol=True)]},
    ]
    for case in bad_cases:
        assert side_records.prove_session_id("codex", proof, pane, case, table) == (None, None)
    assert side_records.prove_session_id(
        "codex",
        proof,
        pane,
        {("codex", CODEX_SID): [entry(CODEX_SID)]},
        table,
        pinned=Generation(599, AT),
    ) == (None, None)


def test_live_unpinned_fork_and_bad_attached_entry_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    unpinned = _record(
        record_id="8" * 32,
        kind="fork",
        agent="lead-a",
        name="fork-live",
        session_id=FORK_SID,
        process=None,
        ended_at=None,
    )
    attached_records.write_record(clock, unpinned)
    bad_link = attached_records.attached_directory(clock) / f"{'7' * 32}.json"
    bad_link.symlink_to(tmp_path / "missing")

    table = {1: Process(0, STAMP, "launchd"), os.getpid(): Process(1, STAMP, "pytest")}
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    monkeypatch.setattr(
        side_records,
        "pane_of_proof",
        lambda proof, _env: (
            ForkPane("%9", 500, "fork-live", dead=False) if proof.mark == "8" * 32 else None
        ),
    )

    doc = recorded_sessions.document(clock, lambda: ({}, [], True))
    by_id = _rows(doc)
    assert FORK_SID in by_id and by_id[FORK_SID]["running"] is True
    problems = doc["problems"]
    assert isinstance(problems, list) and any(f"{'7' * 32}.json" in p for p in problems)


def test_reconcile_adopts_legacy_and_codex_strays_only_hold_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    side_dir = clock / side_records.SIDE_DIRECTORY
    fork_dir = clock / fork_start.DIRECTORY
    side_dir.mkdir(mode=0o700, parents=True)
    fork_dir.mkdir(mode=0o700, parents=True)
    sock = tmp_path / "sock"
    sock.write_text("")

    op = "6" * 32
    fork_json = fork_dir / f"{op}.{FORK_SID}.json"
    fork_json.write_text(
        json.dumps(
            ForkRecord(
                "digest",
                str(sock),
                (1, 2),
                "42 1700000000",
                op,
                PaneStart("/homes/claude", "/work", ("claude",), (), "CLAUDE_CONFIG_DIR"),
            ).fields()
        )
    )
    fork_json.chmod(0o600)
    fork_src = fork_dir / f"{op}.{FORK_SID}.source"
    fork_src.write_text(json.dumps({"schema_version": 1, "agent": "cedar", "made": AT}))
    fork_src.chmod(0o600)

    codex_rec = _record(
        record_id="5" * 32,
        kind="side",
        agent="birch",
        name="birch-side",
        harness="codex",
        session_id=CODEX_SID,
        pane=PaneProof(str(sock), (1, 2), "42 1700000000", "5" * 32),
        process=Generation(700, AT),
        ended_at=None,
    )
    codex_path = attached_records.write_record(clock, codex_rec)

    table = {
        1: Process(0, STAMP, "launchd"),
        os.getpid(): Process(1, STAMP, "pytest"),
        999: Process(1, STAMP, "codex"),
    }
    monkeypatch.setattr(side_records, "processes", lambda: table)
    monkeypatch.setattr(side_records, "pane_of_proof", lambda *_a, **_k: None)

    assert side_records.reconcile_attached(clock, {}, AT + 300, lambda: ({}, [], True)) == []
    # Adopted Claude fork is marked ended despite stray Codex process; Codex side stays open.
    adopted = attached_records.read_record(attached_records.record_path(clock, op))
    assert adopted is not None and adopted.ended_at == AT + 300 and adopted.ended_at_observed
    assert (fork_dir / f"{op}.{FORK_SID}.recorded").exists()
    codex_after = attached_records.read_record(codex_path)
    assert codex_after is not None and codex_after.ended_at is None


def test_legacy_forks_preserve_visible_names_and_skip_counters_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = tmp_path / "clock"
    fork_dir = clock / fork_start.DIRECTORY
    fork_dir.mkdir(mode=0o700, parents=True)
    counters = fork_dir / fork_start.COUNTERS_FILE
    counters.write_text(json.dumps({"schema_version": 1, "counters": {"cedar": 4}}))
    counters.chmod(0o600)

    def write_fork(op: str, sid: str, agent: str, cmd: tuple[str, ...], home_var: str) -> None:
        rec = ForkRecord(
            "digest",
            "/srv/tmux.sock",
            (1, 2),
            "42 1700000000",
            op,
            PaneStart("/homes/h", "/work", cmd, (), home_var),
        )
        p = fork_dir / f"{op}.{sid}.json"
        p.write_text(json.dumps(rec.fields()))
        p.chmod(0o600)
        s = fork_dir / f"{op}.{sid}.source"
        s.write_text(json.dumps({"schema_version": 1, "agent": agent, "made": AT}))
        s.chmod(0o600)

    op_named = "1" * 32
    op_codex = "2" * 32
    op_live_old = "3" * 32
    # Deliberately make visible name differ from .source agent to prove agent never comes from name.
    write_fork(
        op_named,
        FORK_SID,
        "real-owner",
        (
            "python",
            "-m",
            "slimemold.launch",
            "claude",
            "--resume",
            FORK_SID,
            "--name",
            "other-fork-3",
            "--",
            "hi",
        ),
        "CLAUDE_CONFIG_DIR",
    )
    write_fork(
        op_codex,
        CODEX_SID,
        "codex-owner",
        ("python", "-m", "slimemold.launch", "codex", 'You are fork "other-fork-4" of "x".'),
        "CODEX_HOME",
    )
    write_fork(
        op_live_old,
        SIDE_SID,
        "old-owner",
        ("python", "-m", "slimemold.launch", "claude", "--resume", SIDE_SID, "--", "legacy"),
        "CLAUDE_CONFIG_DIR",
    )
    monkeypatch.setattr(
        side_records,
        "pane_of_proof",
        lambda proof, _env: (
            ForkPane("%9", 500, "fork-old-owner-3333") if proof.mark == op_live_old else None
        ),
    )

    files, errors = side_records.list_fork_files(clock)
    assert errors == []
    assert counters not in files
    found, problems = side_records.legacy_forks(clock, set(), files=files, env={})
    assert problems == []
    by_id = {rec.record_id: rec for rec, _ in found}
    assert (by_id[op_named].name, by_id[op_named].agent, by_id[op_named].kind) == (
        "other-fork-3",
        "real-owner",
        "fork",
    )
    assert (by_id[op_codex].name, by_id[op_codex].agent, by_id[op_codex].kind) == (
        "other-fork-4",
        "codex-owner",
        "fork",
    )
    assert (by_id[op_live_old].name, by_id[op_live_old].agent) == (
        "fork-old-owner-3333",
        "old-owner",
    )


def test_launcher_side_session_id_accepts_titled_name(tmp_path: Path) -> None:
    notice = tmp_path / "notice.txt"
    notice.write_text("side notice")
    claude_args = launcher.claude_side_arguments(
        "alder-go-1: backups", MODEL, "high", notice, "hello", session_id=SIDE_SID
    )
    plan_c = launcher._claude_pane(claude_args, None)
    assert str(plan_c.native_session_id) == SIDE_SID
    pi_args = launcher.pi_side_arguments(
        "alder-go-1: backups", (PI_PROVIDER, PI_MODEL), "high", notice, "hello", session_id=SIDE_SID
    )
    plan_p = launcher._pi_pane(Path(sys.executable), pi_args, None)
    assert str(plan_p.native_session_id) == SIDE_SID
