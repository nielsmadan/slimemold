import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from uuid import UUID, uuid4

import pytest

from fixtures.dispatch_cli_fixture import dispatch, prepare_fleet, shim, wait_until
from slimemold.config import service_policy
from slimemold.runtime import leftover_sessions
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.layout import Engine
from slimemold.runtime.self_exit import processes
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import attempt_readiness, attempt_retire, attempt_start, attempt_start_notice
from slimemold.spores.attempt_exit import remaining_processes
from slimemold.spores.attempt_members import PinnedLaunch, ProcessPin, recover_launch
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.attempt_start import FleetLauncher, StartResult
from slimemold.spores.dispatch import NAME, Request, begin_attempt, record_request, transaction

REQUEST = Request(
    "widgets", "title", "widgets-lead", "routine", "Check /tmp/codex-task-one-deadbeef.sock"
)
HARNESS = """
import os, re, socket, subprocess, sys, time
from pathlib import Path
from uuid import uuid4
from slimemold.runtime.launch_records import Kind, Launch, Member, started
from slimemold.runtime.self_exit import processes

root = Path.cwd()
program, model, effort, prompt, *args = sys.argv[1:]
agent = Path(prompt).stem
pi = program == "fleet-pi"
claude = program == "fleet-claude"
role = Kind.PI if pi else Kind.CLAUDE if claude else Kind.CODEX_SERVER if args[0] == "app-server" else Kind.CODEX_TERMINAL
if pi or claude:
    token = uuid4().hex
else:
    pattern = re.compile(r"/codex-" + re.escape(agent) + r"-([0-9a-f]{6,64})[.]sock$")
    tokens = {match[1] for arg in args if (match := pattern.search(arg))}
    assert len(tokens) == 1
    token = tokens.pop()
session = args[1] if pi or claude else None
launch = Launch(agent, token, root / "launches")
owner = os.getpid()
listener = socket.socket(socket.AF_UNIX) if role == Kind.CODEX_SERVER else None
if listener:
    listener.bind(args[-1].removeprefix("unix://"))
    listener.listen()
child = None if pi else subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
try:
    deadline = time.monotonic() + 20
    gates = [root / "records", root / f"records-{owner}"]
    while not any(gate.exists() for gate in gates) and time.monotonic() < deadline:
        time.sleep(0.01)
    record = Member(role, uuid4().hex, owner, child.pid if child else owner, session)
    started(launch, record, processes())
    (root / (role + ".seen")).touch()
    while not (root / "finish").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
finally:
    if listener:
        listener.close()
    if child:
        child.terminate()
        child.wait(timeout=3)
"""


class Fixture:
    def __init__(self, path: Path) -> None:
        self.directory = path
        self.receipt = record_request(path, REQUEST)
        self.role = path / "task-one.md"
        self.role.write_text("Fixture role.")
        self.relay = path / "bellhop-mcp.json"
        self.relay.write_text('{"mcpServers":{}}')
        self.calls: list[tuple[str, ...]] = []
        self.children: list[subprocess.Popen[bytes]] = []

    def spawn(self, args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        self.calls.append(args)
        child = subprocess.Popen(
            [sys.executable, "-c", HARNESS, *args],
            cwd=self.directory,
            env={
                "PATH": os.defpath,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            },
        )
        self.children.append(child)
        return child

    def launcher(self, harness: str) -> FleetLauncher:
        return FleetLauncher(
            {"routine": Engine(harness, "vendor/model", "medium")},
            self.role,
            self.directory,
            self.spawn,
            self.relay,
        )

    def stop(self) -> None:
        (self.directory / "finish").touch()
        (self.directory / "records").touch()
        for child in self.children:
            assert child.wait(timeout=8) == 0


@pytest.fixture
def fixture(monkeypatch: pytest.MonkeyPatch) -> Iterator[Fixture]:
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    with tempfile.TemporaryDirectory(prefix="task-", dir="/tmp") as directory:
        runtime = Path(directory) / "bellhop-runtime"
        runtime.mkdir(mode=0o700)
        runtime.chmod(0o700)
        monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
        result = Fixture(Path(directory))
        try:
            yield result
        finally:
            result.stop()


def no_start(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
    pytest.fail(f"unexpected second start of {args[0]}")


def no_origin(*_args: object) -> JSON:
    pytest.fail("unexpected original-session lookup")


def start(
    directory: Path, receipt: str, launcher: FleetLauncher, deadline: int = 4_000_000_000
) -> StartResult:
    return attempt_start.start_for_readiness(
        directory, receipt, lambda *_: launcher, deadline=deadline
    )


@pytest.mark.parametrize("harness", ["pi", "codex", "claude"])
def test_racing_starts_and_recovery_from_original_fleet_processes(
    fixture: Fixture, harness: str
) -> None:
    f = fixture
    receipt = f.receipt
    expected = begin_attempt(f.directory, receipt).id
    launcher = f.launcher(harness)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: start(f.directory, receipt, launcher), range(2)))
    assert [(r.attempt_id, r.launch) for r in results] == [(expected, None)] * 2
    prefix = (f"fleet-{harness}", "vendor/model", "medium", str(f.role))
    message = (
        f"{attempt_start.opening('task-one')}\n"
        f"Task widgets/title from widgets-lead:\n{REQUEST.brief}"
    )
    uri = f"unix://{f.directory}/codex-task-one-{expected[:8]}.sock"
    if harness == "claude":
        assert f.calls == [
            (
                *prefix,
                "--session-id",
                str(UUID(expected)),
                "--mcp-config",
                str(f.relay),
                "--",
                message,
            )
        ]
    elif harness == "pi":
        assert f.calls == [(*prefix, "--session-id", str(UUID(expected)), message)]
    else:
        assert f.calls == [
            (*prefix, "app-server", "--listen", uri),
            (*prefix, "--remote", uri, message + "\n\n"),
        ]
    (f.directory / "records").touch()
    roles = [Kind(harness)] if harness != "codex" else [Kind.CODEX_SERVER, Kind.CODEX_TERMINAL]
    deadline = time.monotonic() + 8
    while not all((f.directory / f"{role}.seen").exists() for role in roles):
        assert time.monotonic() < deadline
        time.sleep(0.02)

    retry = replace(launcher, profiles={}, spawn=no_start)
    result = start(f.directory, receipt, retry)
    assert result.attempt_id == expected
    assert isinstance(result.launch, PinnedLaunch)
    assert {(p.role, p.pid) for p in result.launch.processes if p.part == "owner"} == {
        (role, child.pid) for role, child in zip(roles, f.children, strict=True)
    }
    assert len(result.launch.processes) == {"pi": 1, "claude": 2, "codex": 4}[harness]
    f.stop()
    assert start(f.directory, receipt, retry) == result


def assert_synthetic_root_inventory(native: ProcessPin, started_at: datetime) -> None:
    original_id, replacement_id = str(uuid4()), str(uuid4())

    def report_row(session: str, *, age: int = 0) -> JSON:
        return {
            "protocol": 1,
            "agent": "antigravity",
            "remoteHost": None,
            "running": True,
            "session": {"id": session},
            "process": {
                "pid": native.pid,
                "startedAt": (started_at - timedelta(seconds=age)).isoformat(),
            },
        }

    def match(session: str, *rows: JSON) -> JSON | None:
        return attempt_readiness.generation_row(
            {"protocol": 1, "problems": [], "sessions": list(rows)}, "antigravity", session, native
        )

    original, replacement = report_row(original_id), report_row(replacement_id)
    assert match(original_id) is None
    assert match(original_id, original) == original
    assert match(replacement_id, replacement) == replacement
    for rows in ((replacement,), (original, replacement), (replacement, original)):
        with pytest.raises(attempt_readiness.RouteMismatch, match="does not uniquely match"):
            match(original_id, *rows)
    with pytest.raises(attempt_readiness.RouteMismatch, match="different process generation"):
        match(original_id, report_row(original_id, age=1))


def test_process_pins_recover_without_a_join_or_original_root(fixture: Fixture) -> None:
    f = fixture
    launcher = f.launcher("claude")
    deadline = int(time.time()) + 300
    first = start(f.directory, f.receipt, launcher, deadline=deadline)
    assert first.launch is None
    (f.directory / "records").touch()
    wait_until((f.directory / "claude.seen").exists)

    retry = replace(launcher, spawn=no_start)
    result = start(f.directory, f.receipt, retry, deadline=deadline + 600)
    launch = recover_launch(f.directory, first.attempt_id)
    assert launch is not None
    assert result == attempt_start.StartResult(first.attempt_id, launch)
    owner = next(pin for pin in launch.processes if pin.part == "owner")
    native = next(pin for pin in launch.processes if pin.part == "child")
    table = processes()
    assert owner.pid == f.children[0].pid
    assert table[native.pid].parent == owner.pid
    assert (owner.started_at, native.started_at) == (
        int(table[owner.pid].start.timestamp()),
        int(table[native.pid].start.timestamp()),
    )
    assert_synthetic_root_inventory(native, table[native.pid].start)

    calls: list[tuple[str, ...]] = []

    def no_join(args: tuple[str, ...]) -> JSON:
        calls.append(args)
        return {"schema_version": 1, "status": "ok", "participants": []}

    progress = attempt_start.advance_startup(
        f.directory,
        f.receipt,
        lambda *_: retry,
        no_join,
        deadline=deadline + 600,
        origin_call=no_origin,
    )
    assert calls == [("callboard", "who", "--json")]
    assert progress.status == attempt_readiness.Readiness(
        "waiting", "waiting for joined session", None
    )
    with transaction(f.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT deadline, session, delivered, answered FROM attempt_readiness"
        ).fetchone() == (deadline, None, 0, 0)
    assert set(remaining_processes(launch)) == {owner, native}
    f.stop()
    assert start(f.directory, f.receipt, retry, deadline=deadline + 600) == result
    assert remaining_processes(launch) == ()


def test_antigravity_profile_refused_before_invoking_wrapper(tmp_path: Path) -> None:
    f = prepare_fleet(
        tmp_path,
        "/usr/bin/false",
        "claude",
        "claude",
        '[candidate]\nharness="antigravity"\nmodel="fixture-model"\neffort="medium"\n',
    )
    shim(f.path / "bin/fleet-antigravity", "touch launched")
    request = dispatch(f, "candidate")
    with tempfile.TemporaryDirectory(prefix="task-", dir="/tmp") as runtime:
        f.env["BELLHOP_RUNTIME_DIR"] = runtime
        error = f.controller("spore", "start", request, ok=False)
        assert "requires [antigravity_spore] configuration" in error["error"]
        assert f.controller("spore", "start", request, ok=False) == error
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('attempt_starts', 'attempt_origin_starts')"
            ).fetchall()
            == []
        )
    assert not (f.path / "launched").exists()


def test_lost_start_reply_stays_pending_without_trusting_an_unattributed_process(
    fixture: Fixture,
) -> None:
    f = fixture
    (f.directory / "records").touch()

    def lost(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        f.spawn(args)
        raise TimeoutError("lost launch reply")

    launcher = replace(f.launcher("pi"), spawn=lost)
    with pytest.raises(TimeoutError, match="lost launch reply"):
        start(f.directory, f.receipt, launcher)
    again = start(f.directory, f.receipt, replace(launcher, spawn=no_start))
    assert again.attempt_id == begin_attempt(f.directory, f.receipt).id
    assert again.launch is None
    assert len(f.calls) == 1


def wait_for_pi_record(directory: Path) -> None:
    deadline = time.monotonic() + 8
    while not (directory / "pi.seen").exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.parametrize("original_exited", [False, True])
def test_matching_pi_session_outside_the_launcher_tree_stays_pending(
    fixture: Fixture, original_exited: bool
) -> None:
    f = fixture
    launcher = f.launcher("pi")
    result = start(f.directory, f.receipt, launcher)
    assert result.launch is None
    original = f.children[0]
    other = f.spawn(f.calls[0])
    if original_exited:
        original.terminate()
        original.wait(timeout=3)
        f.children.remove(original)
    (f.directory / f"records-{other.pid}").touch()
    wait_for_pi_record(f.directory)
    assert (original.poll() is not None) == original_exited
    assert other.poll() is None
    assert start(f.directory, f.receipt, replace(launcher, spawn=no_start)) == result


def test_reused_root_pid_cannot_pin_the_current_pi_generation(fixture: Fixture) -> None:
    f = fixture
    launcher = f.launcher("pi")
    result = start(f.directory, f.receipt, launcher)
    assert result.launch is None
    with transaction(f.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_roots SET started_at = started_at - 1 WHERE attempt_id=?",
            (result.attempt_id,),
        )
    (f.directory / "records").touch()
    wait_for_pi_record(f.directory)
    assert start(f.directory, f.receipt, replace(launcher, spawn=no_start)) == result


@pytest.mark.parametrize("role", [Kind.CODEX_SERVER, Kind.CODEX_TERMINAL])
def test_codex_member_already_exited_when_spawn_returns(fixture: Fixture, role: Kind) -> None:
    f = fixture

    def spawn(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        if "app-server" in args and role == Kind.CODEX_TERMINAL:
            return f.spawn(args)
        if "--remote" in args and role == Kind.CODEX_SERVER:
            pytest.fail("terminal started after the server exited")
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        assert child.wait(timeout=3) == 0
        return child

    launcher = replace(f.launcher("codex"), spawn=spawn)
    result = start(f.directory, f.receipt, launcher)
    assert result.launch is None
    with transaction(f.directory, initialize=False) as db:
        roots = db.execute(
            "SELECT role, pid FROM attempt_roots WHERE attempt_id=?", (result.attempt_id,)
        ).fetchall()
    assert roots == (
        [(Kind.CODEX_SERVER, f.children[0].pid)] if role == Kind.CODEX_TERMINAL else []
    )
    assert start(f.directory, f.receipt, replace(launcher, spawn=no_start)) == result


def test_codex_server_exits_while_waiting_for_its_socket(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as server:

        def spawn(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
            assert "app-server" in args, "terminal started before the socket was ready"
            return server

        def socket_probe(path: Path) -> bool:
            assert path.parent == f.directory
            assert server.stdin is not None
            server.stdin.write(b"\n")
            server.stdin.flush()
            assert server.wait(timeout=3) == 0
            return False

        monkeypatch.setattr(Path, "is_socket", socket_probe)
        launcher = replace(f.launcher("codex"), spawn=spawn)
        result = start(f.directory, f.receipt, launcher)
        assert result.launch is None
        with transaction(f.directory, initialize=False) as db:
            assert db.execute(
                "SELECT role, pid FROM attempt_roots WHERE attempt_id=?", (result.attempt_id,)
            ).fetchall() == [(Kind.CODEX_SERVER, server.pid)]
        assert start(f.directory, f.receipt, replace(launcher, spawn=no_start)) == result


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt], ids=["refused", "interrupted"])
def test_a_partial_codex_start_is_never_replayed(
    fixture: Fixture, failure: type[BaseException]
) -> None:
    f = fixture
    (f.directory / "records").touch()
    attempt = begin_attempt(f.directory, f.receipt).id

    def partial(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        if "--remote" in args:
            with transaction(f.directory, initialize=False, read_only=True) as db:
                assert db.execute(
                    "SELECT role, pid FROM attempt_roots WHERE attempt_id=?", (attempt,)
                ).fetchall() == [(Kind.CODEX_SERVER, f.children[0].pid)]
            raise failure("fixture terminal unavailable")
        return f.spawn(args)

    launcher = replace(f.launcher("codex"), spawn=partial)
    with pytest.raises(failure, match="fixture terminal unavailable"):
        start(f.directory, f.receipt, launcher)
    result = start(f.directory, f.receipt, replace(launcher, spawn=no_start))
    assert result.launch is None
    assert len(f.children) == 1
    assert f.children[0].poll() is None
    with transaction(f.directory, initialize=False) as db:
        assert db.execute(
            "SELECT role, pid FROM attempt_roots WHERE attempt_id=?", (result.attempt_id,)
        ).fetchall() == [(Kind.CODEX_SERVER, f.children[0].pid)]


def test_missing_start_marker_table_cannot_authorize_another_launch(fixture: Fixture) -> None:
    f = fixture

    def lost(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        raise TimeoutError("lost launch reply")

    launcher = replace(f.launcher("pi"), spawn=lost)
    with pytest.raises(TimeoutError):
        start(f.directory, f.receipt, launcher)
    with transaction(f.directory, initialize=False) as db:
        db.execute("DROP TABLE attempt_starts")
    with pytest.raises(ValueError, match="incomplete dispatch start schema"):
        start(f.directory, f.receipt, replace(launcher, spawn=no_start))


def test_bad_codex_runtime_can_be_corrected_before_start(fixture: Fixture) -> None:
    f = fixture
    launcher = f.launcher("codex")
    runtime = f.directory / "runtime"
    with pytest.raises(ValueError, match="existing absolute"):
        start(f.directory, f.receipt, replace(launcher, runtime=runtime, spawn=no_start))
    runtime.mkdir()
    runtime.chmod(0o755)
    with pytest.raises(ValueError, match="not private"):
        start(f.directory, f.receipt, replace(launcher, runtime=runtime, spawn=no_start))
    runtime.chmod(0o700)
    assert start(f.directory, f.receipt, replace(launcher, runtime=runtime)).launch is None
    assert len(f.children) == 2


@pytest.mark.parametrize("harness", ["pi", "codex", "claude"])
def test_controller_crash_after_pin_keeps_deadline_and_generations(
    fixture: Fixture, harness: str
) -> None:
    f = fixture
    deadline = int(time.time()) + 300

    def spawn(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        snap = read_snapshot(f.directory)
        assert snap is not None
        [row] = snap["attempts"]
        assert (row["start_marked"], row["readiness"], row["readiness_deadline"]) == (
            True,
            "pending",
            deadline,
        )
        return f.spawn(args)

    launcher = replace(f.launcher(harness), spawn=spawn)
    first = start(f.directory, f.receipt, launcher, deadline=deadline)
    assert first.launch is None
    (f.directory / "records").touch()
    roles = [Kind(harness)] if harness != "codex" else [Kind.CODEX_SERVER, Kind.CODEX_TERMINAL]
    until = time.monotonic() + 8
    while not all((f.directory / f"{role}.seen").exists() for role in roles):
        assert time.monotonic() < until
        time.sleep(0.02)

    crash = """
import os, sys
from pathlib import Path
from slimemold.spores.attempt_start import FleetLauncher, start_for_readiness
def refuse(args):
    raise AssertionError(args)
directory = Path(sys.argv[1])
launcher = FleetLauncher({}, directory / "task-one.md", directory, refuse)
result = start_for_readiness(
    directory, sys.argv[2], lambda *_: launcher, deadline=int(sys.argv[3])
)
assert result.launch is not None
os._exit(79)
"""
    stopped = subprocess.run(
        [sys.executable, "-c", crash, str(f.directory), f.receipt, str(deadline + 30)],
        check=False,
        timeout=10,
    )
    assert stopped.returncode == 79
    pins = recover_launch(f.directory, first.attempt_id)
    assert pins is not None
    assert {p.pid for p in pins.processes if p.part == "owner"} == {c.pid for c in f.children}
    snap = read_snapshot(f.directory)
    assert snap is not None
    [row] = snap["attempts"]
    assert (row["readiness"], row["readiness_deadline"]) == ("pending", deadline)
    members = [leftover_sessions.member(p) for p in (f.directory / "launches").iterdir()]
    table = processes()
    before = leftover_sessions.classify(members, {}, table, deadline - 1, attempts=[row])
    assert before["issues"] == ["dispatch_start_unverified"]
    at = leftover_sessions.classify(members, {}, table, deadline, attempts=[row])
    assert (at["status"], at["issues"]) == ("ok", [])
    findings = at["findings"]
    assert isinstance(findings, list)
    [finding] = findings
    assert (finding["reason"], finding["launch_id"]) == ("unbound", pins.key[2])
    assert {p["pid"] for p in finding["processes"]} == {p.pid for p in pins.processes}

    retry = start(f.directory, f.receipt, replace(launcher, spawn=no_start), deadline=deadline + 60)
    assert (retry.attempt_id, retry.launch) == (first.attempt_id, pins)
    assert read_snapshot(f.directory) == snap


def test_advancing_receipt_waits_through_hold_and_expires_an_unpinned_start(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    deadline = int(time.time()) + 60

    def no_message(args: tuple[str, ...]) -> JSON:
        pytest.fail(f"unexpected readiness lookup: {args[:2]}")

    def advance() -> attempt_start.StartupProgress:
        return attempt_start.advance_startup(
            f.directory,
            f.receipt,
            lambda *_: f.launcher("pi"),
            no_message,
            deadline=deadline,
            origin_call=no_origin,
        )

    hold = service_policy.StartDecision("paused", "fixture hold")
    with monkeypatch.context() as patch:
        patch.setattr(service_policy, "installed_start_decision", lambda: hold)
        held = advance()
        assert held.status == hold
        assert not f.calls
        with transaction(f.directory, initialize=False) as db:
            assert attempt_readiness.saved_exchange(db, held.attempt_id) is None
    started = advance()
    assert started.attempt_id == held.attempt_id
    assert started.status == attempt_readiness.Readiness(
        "waiting", "waiting for joined session", None
    )
    with monkeypatch.context() as patch:
        patch.setattr(attempt_readiness, "time", SimpleNamespace(time=lambda: deadline))
        expired = advance()
    assert expired.status == attempt_readiness.Readiness(
        "failed",
        "no verified join by deadline. recorded startup process is still running (pi)",
        None,
    )
    assert len(f.calls) == 1


@pytest.mark.parametrize("decision", ["paused", "unavailable"])
def test_controller_retries_a_held_receipt_after_admission(
    fixture: Fixture, decision: Literal["paused", "unavailable"], monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    deadline = int(time.time()) + 300
    hold = service_policy.StartDecision(decision, "fixture start held")
    with monkeypatch.context() as patch:
        patch.setattr(service_policy, "installed_start_decision", lambda: hold)
        held = start(
            f.directory, f.receipt, replace(f.launcher("pi"), spawn=no_start), deadline=deadline
        )
        assert held.held == hold
        snap = read_snapshot(f.directory)
        assert snap is not None
        [row] = snap["attempts"]
        assert (row["start_marked"], row["readiness_deadline"]) == (False, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        resumed = list(
            pool.map(
                lambda _: start(f.directory, f.receipt, f.launcher("pi"), deadline=deadline + 60),
                range(2),
            )
        )
    assert all(result.attempt_id == held.attempt_id and result.held is None for result in resumed)
    assert len(f.children) == 1
    (f.directory / "records").touch()
    wait_for_pi_record(f.directory)
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: hold)
    recovered = start(
        f.directory, f.receipt, replace(f.launcher("pi"), spawn=no_start), deadline=deadline + 120
    )
    assert recovered.launch is not None and recovered.held is None
    snap = read_snapshot(f.directory)
    assert snap is not None
    assert snap["attempts"][0]["readiness_deadline"] == deadline + 60


@pytest.mark.parametrize("state", ["waiting", "failed", "expired"])
def test_hold_preserves_an_unmarked_readiness_exchange(
    fixture: Fixture, state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    attempt = begin_attempt(f.directory, f.receipt)
    deadline = int(time.time()) + (-60 if state == "expired" else 60)
    with transaction(f.directory, initialize=False) as db:
        original = attempt_readiness.load_exchange(db, attempt.id, deadline)
        if state == "failed":
            db.execute(
                "UPDATE attempt_readiness SET failure='earlier failure' WHERE attempt_id=?",
                (attempt.id,),
            )
            original = attempt_readiness.load_exchange(db, attempt.id, None)
    hold = service_policy.StartDecision("paused", "fixture pause")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: hold)
    result = start(
        f.directory, f.receipt, replace(f.launcher("pi"), spawn=no_start), deadline=deadline + 300
    )
    assert result.held == (hold if state == "waiting" else None)
    assert result.launch is None
    with transaction(f.directory, initialize=False) as db:
        assert attempt_readiness.load_exchange(db, attempt.id, None) == original


@pytest.mark.parametrize(
    "trigger",
    [
        (
            "CREATE TRIGGER fail_commit AFTER INSERT ON attempt_readiness "
            "BEGIN INSERT INTO fault VALUES ('missing'); END"
        ),
        (
            "CREATE TRIGGER fail_commit AFTER INSERT ON attempt_starts "
            "BEGIN INSERT INTO fault VALUES ('missing'); END"
        ),
    ],
    ids=["readiness", "start-marker"],
)
def test_controller_commit_failure_prevents_launch(fixture: Fixture, trigger: str) -> None:
    f = fixture
    with transaction(f.directory, initialize=False) as db:
        db.execute(attempt_readiness.SCHEMA)
        db.execute(attempt_start.STARTS)
        db.execute(attempt_start.ROOTS)
        db.execute(
            "CREATE TABLE fault (id TEXT REFERENCES requests(receipt) "
            "DEFERRABLE INITIALLY DEFERRED)"
        )
        db.execute(trigger)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        start(
            f.directory,
            f.receipt,
            replace(f.launcher("pi"), spawn=no_start),
            deadline=int(time.time()) + 300,
        )
    snap = read_snapshot(f.directory)
    assert snap is not None
    [row] = snap["attempts"]
    assert (row["start_marked"], row["readiness"]) == (False, "unobserved")
    with transaction(f.directory, initialize=False) as db:
        db.execute("DROP TRIGGER fail_commit")
    result = start(f.directory, f.receipt, f.launcher("pi"), deadline=int(time.time()) + 300)
    assert result.attempt_id == row["attempt"] and len(f.children) == 1


def test_expired_controller_start_cannot_be_extended_on_retry(fixture: Fixture) -> None:
    f = fixture
    launcher = replace(f.launcher("pi"), spawn=no_start)
    deadline = int(time.time()) - 1
    original = start(f.directory, f.receipt, launcher, deadline=deadline)
    assert start(f.directory, f.receipt, launcher, deadline=deadline + 300) == original
    snap = read_snapshot(f.directory)
    assert snap is not None
    [row] = snap["attempts"]
    assert (row["start_marked"], row["readiness_deadline"]) == (False, deadline)


def test_controller_refuses_start_with_missing_original_deadline(fixture: Fixture) -> None:
    f = fixture
    assert start(f.directory, f.receipt, f.launcher("pi")).launch is None
    launcher = replace(f.launcher("pi"), spawn=no_start)
    (f.directory / "records").touch()
    wait_for_pi_record(f.directory)
    with transaction(f.directory, initialize=False) as db:
        saved = db.execute("SELECT * FROM attempt_readiness").fetchone()
        db.execute("DELETE FROM attempt_readiness")
    with pytest.raises(ValueError, match="initialized startup check"):
        start(f.directory, f.receipt, launcher)
    with transaction(f.directory, initialize=False) as db:
        db.execute(
            f"INSERT INTO attempt_readiness VALUES ({','.join('?' * len(saved))})",  # noqa: S608
            saved,
        )
    assert start(f.directory, f.receipt, launcher).launch is not None
    with transaction(f.directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_readiness")
    with pytest.raises(ValueError, match="initialized startup check"):
        start(f.directory, f.receipt, launcher)


@pytest.mark.parametrize("deadline", [0, -1, True])
def test_controller_requires_a_positive_integer_deadline(fixture: Fixture, deadline: int) -> None:
    def no_launcher(*_args: object) -> FleetLauncher:
        pytest.fail("unexpected launcher preparation")

    with pytest.raises(ValueError, match="positive readiness deadline"):
        attempt_start.advance_startup(
            fixture.directory,
            fixture.receipt,
            no_launcher,
            no_origin,
            deadline=deadline,
            origin_call=no_origin,
        )


def test_controller_respects_failed_exchange_before_start(fixture: Fixture) -> None:
    f = fixture
    attempt = begin_attempt(f.directory, f.receipt)
    deadline = int(time.time()) + 300
    failed = attempt_readiness.update(
        f.directory,
        attempt.id,
        deadline=deadline,
        change=lambda exchange: replace(exchange, failure="fixture startup failure"),
    )
    assert failed.result().state == "failed"
    result = start(
        f.directory, f.receipt, replace(f.launcher("pi"), spawn=no_start), deadline=deadline + 30
    )
    assert (result.attempt_id, result.launch) == (attempt.id, None)
    snap = read_snapshot(f.directory)
    assert snap is not None
    [row] = snap["attempts"]
    assert (row["start_marked"], row["readiness"], row["readiness_deadline"]) == (
        False,
        "failed",
        deadline,
    )


def test_controller_checks_original_deadline_after_marker_commit(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    deadline = int(time.time()) + 300
    attempt = begin_attempt(f.directory, f.receipt)
    attempt_readiness.update(f.directory, attempt.id, deadline=deadline)
    with transaction(f.directory, initialize=False) as db:
        db.execute(attempt_start.STARTS)
        db.execute(attempt_start.ROOTS)

    with closing(sqlite3.connect(f.directory / NAME)) as reader:

        def clock() -> int:
            committed = reader.execute(
                "SELECT 1 FROM attempt_starts WHERE attempt_id=?", (attempt.id,)
            ).fetchone()
            return deadline if committed else deadline - 1

        launcher = replace(f.launcher("pi"), spawn=no_start)
        with monkeypatch.context() as patch:
            patch.setattr(attempt_start, "time", SimpleNamespace(time=clock))
            result = start(f.directory, f.receipt, launcher, deadline=deadline + 30)
        assert clock() == deadline
    assert (result.attempt_id, result.launch) == (attempt.id, None)
    assert start(f.directory, f.receipt, launcher, deadline=deadline + 60) == result
    snap = read_snapshot(f.directory)
    assert snap is not None
    [row] = snap["attempts"]
    assert (row["start_marked"], row["readiness_deadline"]) == (True, deadline)


@pytest.mark.parametrize("config", ["absent", "missing", "relative", "directory", "symlink"])
def test_claude_requires_relay_config_before_spawning(fixture: Fixture, config: str) -> None:
    link = fixture.directory / "link.json"
    link.symlink_to(fixture.relay)
    sources = {
        "absent": None,
        "missing": fixture.directory / "missing",
        "relative": Path("relay.json"),
        "directory": fixture.directory,
        "symlink": link,
    }
    launcher = replace(
        fixture.launcher("claude"), claude_mcp_config=sources[config], spawn=no_start
    )
    with pytest.raises(ValueError, match="Bellhop Claude MCP config"):
        start(fixture.directory, fixture.receipt, launcher)
    snapshot = read_snapshot(fixture.directory)
    assert snapshot is not None
    assert snapshot["attempts"][0]["start_marked"] is False


def test_verified_join_does_not_authorize_failed_codex_drain(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    (f.directory / "records").touch()
    deadline = int(time.time()) + 120
    launcher = f.launcher("codex")
    first = start(f.directory, f.receipt, launcher, deadline=deadline)
    until = time.monotonic() + 8
    while not all(
        (f.directory / f"{role}.seen").exists() for role in (Kind.CODEX_SERVER, Kind.CODEX_TERMINAL)
    ):
        assert time.monotonic() < until
        time.sleep(0.02)
    result = start(f.directory, f.receipt, launcher, deadline=deadline)
    assert result.launch is not None
    pin = attempt_readiness.harness_process(result.launch)
    sid = str(uuid4())
    ok = {"schema_version": 1, "status": "ok"}
    route = {
        "session_id": sid,
        "harness": "codex",
        "agent": None,
        "reachable": True,
        "route": "codex-app-server",
    }
    reports: dict[tuple[str, str], JSON] = {
        ("callboard", "who"): {
            **ok,
            "participants": [{"kind": "agent", "handle": f.role.stem, "route": sid}],
        },
        ("bellhop", "agents"): {**ok, "agents": []},
        ("bellhop", "sessions"): {**ok, "sessions": [route]},
        ("hooklinesinker", "sessions"): {
            "protocol": 1,
            "problems": [],
            "sessions": [
                {
                    "protocol": 1,
                    "agent": "codex",
                    "running": True,
                    "remoteHost": None,
                    "process": {
                        "pid": pin.pid,
                        "startedAt": processes()[pin.pid].start.isoformat(),
                    },
                    "session": {"id": sid},
                }
            ],
        },
    }

    def lookup(args: tuple[str, ...]) -> JSON:
        if args[:2] == ("bellhop", "send"):
            return {
                **ok,
                "message": {
                    "target": {**route, "kind": "session"},
                    "key": args[3],
                    "state": "pending",
                },
            }
        return reports[args[0], args[1]]

    def check() -> attempt_readiness.Readiness:
        return attempt_readiness.check_readiness(f.directory, first.attempt_id, deadline, lookup)

    assert check() == attempt_readiness.Readiness("waiting", "waiting for startup reply", sid)
    with monkeypatch.context() as patch:
        patch.setattr(attempt_readiness, "time", SimpleNamespace(time=lambda: deadline))
        assert check() == attempt_readiness.Readiness("failed", "startup reply timed out", sid)
    with pytest.raises(ValueError, match="did not pin the original Codex thread"):
        attempt_retire.retire(f.directory, first.attempt_id, lambda: REQUEST.lead)
    f.stop()
    exited = attempt_retire.retire(f.directory, first.attempt_id, lambda: REQUEST.lead)
    assert (exited.state, exited.queued_at) == ("exited", None)
    assert attempt_retire.retire(f.directory, first.attempt_id, lambda: REQUEST.lead) == exited


@pytest.mark.parametrize("harness", ["pi", "codex", "claude"])
def test_pinned_start_records_profile_model_and_effort(fixture: Fixture, harness: str) -> None:
    f = fixture
    launcher = f.launcher(harness)
    result = start(f.directory, f.receipt, launcher)
    with transaction(f.directory, initialize=False, read_only=True) as db:
        assert attempt_start_notice.stored_engine(db, result.attempt_id) == (
            "vendor/model",
            "medium",
        )


@pytest.mark.parametrize("harness", ["pi", "codex", "claude", "antigravity"])
def test_start_message_asks_for_the_startup_check_before_the_brief(
    fixture: Fixture, harness: str
) -> None:
    _, message = attempt_start.wrapper_args(
        REQUEST, Engine(harness, "vendor/model", "medium"), fixture.role
    )
    first_turn, brief, _ = message.partition(REQUEST.brief)
    assert brief
    assert "join Callboard under it if you have not joined yet, then end this turn" in first_turn
    assert "If the answer command reports ready, begin the work below." in first_turn
