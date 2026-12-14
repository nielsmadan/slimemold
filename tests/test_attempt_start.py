import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from slimemold.attempt_members import PinnedLaunch
from slimemold.attempt_start import FleetLauncher, Profile, start_waiting
from slimemold.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.launch_records import Kind

REQUEST = Request(
    "widgets", "title", "widgets-lead", "routine", "Check /tmp/codex-task-one-deadbeef.sock"
)
HARNESS = """
import os, re, socket, subprocess, sys, time
from pathlib import Path
from uuid import uuid4
from slimemold.launch_records import Kind, Launch, Member, started
from slimemold.self_exit import processes

root = Path.cwd()
program, model, effort, prompt, *args = sys.argv[1:]
agent = Path(prompt).stem
pi = program == "fleet-pi"
role = Kind.PI if pi else Kind.CODEX_SERVER if args[0] == "app-server" else Kind.CODEX_TERMINAL
if pi:
    token = uuid4().hex
else:
    pattern = re.compile(r"/codex-" + re.escape(agent) + r"-([0-9a-f]{6,64})[.]sock$")
    tokens = {match[1] for arg in args if (match := pattern.search(arg))}
    assert len(tokens) == 1
    token = tokens.pop()
session = args[1] if pi else None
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
        self.calls: list[tuple[str, ...]] = []
        self.children: list[subprocess.Popen[bytes]] = []

    def spawn(self, args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        self.calls.append(args)
        child = subprocess.Popen(
            [sys.executable, "-c", HARNESS, *args],
            cwd=self.directory,
            env={
                "PATH": os.defpath,
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            },
        )
        self.children.append(child)
        return child

    def launcher(self, harness: str) -> FleetLauncher:
        return FleetLauncher(
            {"routine": Profile(harness, "vendor/model", "medium")},
            self.role,
            self.directory,
            self.spawn,
        )

    def stop(self) -> None:
        (self.directory / "finish").touch()
        (self.directory / "records").touch()
        for child in self.children:
            assert child.wait(timeout=8) == 0


@pytest.fixture
def fixture() -> Iterator[Fixture]:
    with tempfile.TemporaryDirectory(prefix="task-", dir="/tmp") as directory:
        result = Fixture(Path(directory))
        try:
            yield result
        finally:
            result.stop()


def no_start(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
    pytest.fail(f"unexpected second start of {args[0]}")


@pytest.mark.parametrize("harness", ["pi", "codex"])
def test_racing_starts_and_recovery_from_original_fleet_processes(
    fixture: Fixture, harness: str
) -> None:
    f = fixture
    receipt = f.receipt
    expected = begin_attempt(f.directory, receipt).id
    launcher = f.launcher(harness)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: start_waiting(f.directory, receipt, launcher), range(2)))
    assert [(r.attempt_id, r.launch) for r in results] == [(expected, None)] * 2
    prefix = (f"fleet-{harness}", "vendor/model", "medium", str(f.role))
    message = f"Task widgets/title from widgets-lead:\n{REQUEST.brief}"
    uri = f"unix://{f.directory}/codex-task-one-{expected[:8]}.sock"
    assert f.calls == (
        [(*prefix, "--session-id", str(UUID(expected)), message)]
        if harness == "pi"
        else [
            (*prefix, "app-server", "--listen", uri),
            (*prefix, "--remote", uri, message + "\n\n"),
        ]
    )
    (f.directory / "records").touch()
    roles = [Kind.PI] if harness == "pi" else [Kind.CODEX_SERVER, Kind.CODEX_TERMINAL]
    deadline = time.monotonic() + 8
    while not all((f.directory / f"{role}.seen").exists() for role in roles):
        assert time.monotonic() < deadline
        time.sleep(0.02)

    retry = replace(launcher, profiles={}, spawn=no_start)
    result = start_waiting(f.directory, receipt, retry)
    assert result.attempt_id == expected
    assert isinstance(result.launch, PinnedLaunch)
    assert {(p.role, p.pid) for p in result.launch.processes if p.part == "owner"} == {
        (role, child.pid) for role, child in zip(roles, f.children, strict=True)
    }
    assert len(result.launch.processes) == (1 if harness == "pi" else 4)
    f.stop()
    assert start_waiting(f.directory, receipt, retry) == result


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
        start_waiting(f.directory, f.receipt, launcher)
    again = start_waiting(f.directory, f.receipt, replace(launcher, spawn=no_start))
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
    result = start_waiting(f.directory, f.receipt, launcher)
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
    assert start_waiting(f.directory, f.receipt, replace(launcher, spawn=no_start)) == result


def test_reused_root_pid_cannot_pin_the_current_pi_generation(fixture: Fixture) -> None:
    f = fixture
    launcher = f.launcher("pi")
    result = start_waiting(f.directory, f.receipt, launcher)
    assert result.launch is None
    with transaction(f.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_roots SET started_at = started_at - 1 WHERE attempt_id=?",
            (result.attempt_id,),
        )
    (f.directory / "records").touch()
    wait_for_pi_record(f.directory)
    assert start_waiting(f.directory, f.receipt, replace(launcher, spawn=no_start)) == result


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
    result = start_waiting(f.directory, f.receipt, launcher)
    assert result.launch is None
    with transaction(f.directory, initialize=False) as db:
        roots = db.execute(
            "SELECT role, pid FROM attempt_roots WHERE attempt_id=?", (result.attempt_id,)
        ).fetchall()
    assert roots == (
        [(Kind.CODEX_SERVER, f.children[0].pid)] if role == Kind.CODEX_TERMINAL else []
    )
    assert start_waiting(f.directory, f.receipt, replace(launcher, spawn=no_start)) == result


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
        result = start_waiting(f.directory, f.receipt, launcher)
        assert result.launch is None
        with transaction(f.directory, initialize=False) as db:
            assert db.execute(
                "SELECT role, pid FROM attempt_roots WHERE attempt_id=?", (result.attempt_id,)
            ).fetchall() == [(Kind.CODEX_SERVER, server.pid)]
        assert start_waiting(f.directory, f.receipt, replace(launcher, spawn=no_start)) == result


def test_a_partial_codex_start_is_never_replayed(fixture: Fixture) -> None:
    f = fixture
    (f.directory / "records").touch()

    def partial(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        if "--remote" in args:
            raise OSError("fixture terminal unavailable")
        return f.spawn(args)

    launcher = replace(f.launcher("codex"), spawn=partial)
    with pytest.raises(OSError, match="fixture terminal unavailable"):
        start_waiting(f.directory, f.receipt, launcher)
    result = start_waiting(f.directory, f.receipt, replace(launcher, spawn=no_start))
    assert result.launch is None
    assert len(f.children) == 1
    assert f.children[0].poll() is None


def test_missing_start_marker_table_cannot_authorize_another_launch(fixture: Fixture) -> None:
    f = fixture

    def lost(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        raise TimeoutError("lost launch reply")

    launcher = replace(f.launcher("pi"), spawn=lost)
    with pytest.raises(TimeoutError):
        start_waiting(f.directory, f.receipt, launcher)
    with transaction(f.directory, initialize=False) as db:
        db.execute("DROP TABLE attempt_starts")
    with pytest.raises(ValueError, match="incomplete dispatch start schema"):
        start_waiting(f.directory, f.receipt, replace(launcher, spawn=no_start))


def test_bad_codex_runtime_can_be_corrected_before_start(fixture: Fixture) -> None:
    f = fixture
    launcher = f.launcher("codex")
    runtime = f.directory / "runtime"
    with pytest.raises(ValueError, match="existing absolute"):
        start_waiting(f.directory, f.receipt, replace(launcher, runtime=runtime, spawn=no_start))
    runtime.mkdir()
    runtime.chmod(0o755)
    with pytest.raises(ValueError, match="not private"):
        start_waiting(f.directory, f.receipt, replace(launcher, runtime=runtime, spawn=no_start))
    runtime.chmod(0o700)
    assert start_waiting(f.directory, f.receipt, replace(launcher, runtime=runtime)).launch is None
    assert len(f.children) == 2
