import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from slimemold.adapters.codex.codex_dispatch import recorded_roots
from slimemold.adapters.codex.codex_spawn import CodexSpawner
from slimemold.config import service_policy
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.layout import Engine
from slimemold.runtime.self_exit import ancestors, processes
from slimemold.spores import attempt_start
from slimemold.spores.attempt_readiness import Readiness
from slimemold.spores.attempt_start import FleetLauncher, advance_startup, plan, start_for_readiness
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction

REQUEST = Request(
    "widgets", "small-fix", "lead", "normal", "A quote ' and a semicolon ;\nBoth literal."
)
PROFILE = Engine("codex", "model", "medium")
STUB = r"""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from slimemold.runtime.launch_records import Kind, Member, identity, started
from slimemold.runtime.self_exit import processes
from slimemold.runtime.files import replace_file

folder = Path.cwd()
args = sys.argv[1:]
terminal = args[3] == "--remote"
role = Kind.CODEX_TERMINAL if terminal else Kind.CODEX_SERVER
endpoint = Path(args[4 if terminal else 5].removeprefix("unix://"))
env = {**os.environ, "SLIMEMOLD_LAUNCH_AGENT": Path(args[2]).stem,
       "SLIMEMOLD_LAUNCH_ID": endpoint.stem.rsplit("-", 1)[-1]}
launch = identity(env, role)
assert launch is not None
listener = None if terminal else socket.socket(socket.AF_UNIX)
if listener is not None:
    listener.bind(str(endpoint))
    listener.listen()
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(20)"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    replace_file(folder / (role + ".json"), json.dumps({
        "argv": args, "cwd": str(folder), "clock": str(launch.directory.parent),
        "tmux": os.environ.get("TMUX"), "pid": os.getpid(), "child": child.pid,
        "tty": [os.isatty(fd) for fd in (0, 1, 2)],
        "inherited_extra": "FIXTURE_EXTRA" in os.environ,
        "codex_home": os.environ.get("CODEX_HOME"),
    }))
    deadline = time.monotonic() + 16
    while folder.is_dir() and not (folder / "record").exists() and time.monotonic() < deadline:
        time.sleep(.025)
    if (folder / "record").exists():
        if role == Kind.CODEX_SERVER:
            os.write(2, b"server still running after controller exit\n")
            (folder / "server-stderr-ok").touch()
        started(launch, Member(role, uuid4().hex, os.getpid(), child.pid), processes())
        (folder / (role + ".ready")).touch()
    while folder.is_dir() and not (folder / "stop").exists() and time.monotonic() < deadline:
        time.sleep(.025)
finally:
    child.terminate()
    child.wait(timeout=3)
    if listener is not None:
        listener.close()
        endpoint.unlink()
    (folder / (role + ".ended")).touch()
"""
CONTROLLER = """
import json
import os
import sys
import time
from pathlib import Path

from slimemold.config import service_policy
from slimemold.spores.attempt_start import FleetLauncher, start_for_readiness
from slimemold.adapters.codex.codex_spawn import CodexSpawner
from slimemold.runtime.layout import Engine

directory, cwd, role, runtime = map(Path, sys.argv[1:5])
spawn = CodexSpawner(directory, cwd, os.environ)
launcher = FleetLauncher({"normal": Engine("codex", "model", "medium")}, role, runtime, spawn)
service_policy.installed_start_decision = lambda: service_policy.StartDecision("allowed", "fixture")
result = start_for_readiness(
    directory, sys.argv[5], lambda *_: launcher, deadline=int(time.time()) + 60)
print(json.dumps({"attempt": result.attempt_id, "pinned": result.launch is not None,
                  "controller": os.getpid()}))
"""


@dataclass(frozen=True)
class Fixture:
    root: Path
    work: Path
    runtime: Path
    state: Path
    role: Path
    env: dict[str, str]


def shim(path: Path, contents: str) -> None:
    path.write_text("#!/bin/sh\n" + contents + "\n")
    path.chmod(0o700)


@pytest.fixture
def fixture(monkeypatch: pytest.MonkeyPatch) -> Iterator[Fixture]:
    with tempfile.TemporaryDirectory(prefix="codex-spawn-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        work = root / "work dir's"
        runtime = root / "run dir's"
        bins = root / "bin"
        for path in (work, runtime, bins):
            path.mkdir(mode=0o700)
        role = work / "work-item.md"
        role.write_text("Fixture role.")
        fixture = root / "fixture.py"
        fixture.write_text(STUB)
        shim(
            bins / "fleet-codex",
            "exec " + shlex.join([sys.executable, "-I", str(fixture)]) + ' "$@"',
        )
        tmux = shutil.which("tmux")
        paths = [str(bins), *([str(Path(tmux).parent)] if tmux else []), os.defpath]
        state_home = root / "state"
        env = {
            "PATH": os.pathsep.join(paths),
            "HOME": str(root),
            "XDG_STATE_HOME": str(state_home),
            "BELLHOP_RUNTIME_DIR": str(runtime),
            "CODEX_HOME": str(root / "codex-home"),
            "TERM": "xterm-256color",
            "TMUX": "/controller/socket,1234,0",
            "TMUX_PANE": "%7",
            "FIXTURE_EXTRA": "outer environment only",
        }
        monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
        try:
            yield Fixture(root, work, runtime, state_home / "slimemold/clock", role, env)
        finally:
            (work / "record").touch()
            (work / "stop").touch()
            observed = [work / f"{path.stem}.ended" for path in work.glob("codex-*.json")]
            wait_until(lambda: all(path.is_file() for path in observed))


def wait_until(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 6
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.025)


def missing_root_outcome(f: Fixture, attempt: str, payload: Path) -> None:
    refusal = f.state / "codex-start-failures" / f"{attempt}.json"
    wait_until(refusal.is_file)
    owner = json.loads(refusal.read_text())["ancestry"][0][0]
    wait_until(lambda: owner not in processes())
    with transaction(f.state, initialize=False) as db:
        db.execute("UPDATE attempt_readiness SET deadline=?", (int(time.time()) - 1,))
    assert not payload.exists()
    assert list(f.runtime.iterdir()) == []


@pytest.mark.skipif(sys.platform != "darwin", reason="Codex adapter requires macOS")
@pytest.mark.skipif(shutil.which("tmux") is None, reason="private tmux fixture needs tmux")
@pytest.mark.parametrize("scenario", ["normal", "recover-after-deadline", "missing-root"])
def test_refused_version_reaches_dispatch_readiness(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    f = fixture
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    bins = f.root / "bin"
    payload = f.work / "payload"
    shim(
        bins / "codex",
        f'if [ "$1" = --version ]; then echo "codex-cli 0.171.9"; exit; fi\ntouch {shlex.quote(str(payload))}',
    )
    shim(
        bins / "fleet-codex",
        "exec "
        + shlex.join(
            [
                sys.executable,
                "-I",
                "-c",
                (
                    "import os,sys; from pathlib import Path; "
                    "agent=Path(sys.argv[3]).stem; "
                    "os.environ['SLIMEMOLD_LAUNCH_AGENT']=agent; "
                    "os.environ['SLIMEMOLD_LAUNCH_ID']=agent[-32:-24]; "
                    "from slimemold.adapters.codex.codex_host import main; raise SystemExit(main(sys.argv[4:]))"
                ),
            ]
        )
        + ' "$@"',
    )
    receipt = record_request(f.state, REQUEST)
    attempt = begin_attempt(f.state, receipt).id
    role = f.work / f"spore-{attempt}.md"
    role.write_text("Fixture role.")
    spawner = CodexSpawner(f.state, f.work, f.env)
    launcher = FleetLauncher({"normal": PROFILE}, role, f.runtime, spawner)

    def no_call(*args: object, **kwargs: object) -> dict[str, object]:
        pytest.fail("a refused launch must not send a startup challenge")

    deadline = int(time.time()) + 60
    if scenario == "missing-root":
        monkeypatch.setattr(attempt_start, "generation", lambda child: None)
        pending = advance_startup(
            f.state, receipt, lambda *_: launcher, no_call, deadline=deadline, origin_call=no_call
        )
        assert isinstance(pending.status, Readiness)
        assert pending.status.state == "waiting"
        missing_root_outcome(f, attempt, payload)
        final = advance_startup(
            f.state, receipt, lambda *_: launcher, no_call, deadline=deadline, origin_call=no_call
        )
        assert final.status == Readiness("failed", "no verified join by deadline", None)
        return
    if scenario == "recover-after-deadline":
        crash = """
import os, sys
from pathlib import Path
from slimemold.spores import attempt_start
from slimemold.config import service_policy
from slimemold.adapters.codex.codex_spawn import CodexSpawner
from slimemold.runtime.layout import Engine
state, work, role, runtime = map(Path, sys.argv[1:5])
service_policy.installed_start_decision = lambda: service_policy.StartDecision("allowed", "fixture")
attempt_start.record_refusal = lambda *a, **k: os._exit(77)
spawn = CodexSpawner(state, work, os.environ)
launcher = attempt_start.FleetLauncher({"normal": Engine("codex", "model", "medium")}, role, runtime, spawn)
attempt_start.start_for_readiness(state, sys.argv[5], lambda *_: launcher, deadline=int(sys.argv[6]))
"""
        crashed = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                crash,
                str(f.state),
                str(f.work),
                str(role),
                str(f.runtime),
                receipt,
                str(deadline),
            ],
            env=f.env,
            cwd=f.root,
            capture_output=True,
            timeout=12,
            check=False,
        )
        assert crashed.returncode == 77
        assert (f.state / "codex-start-failures" / f"{attempt}.json").is_file()
        with transaction(f.state, initialize=False) as db:
            db.execute("UPDATE attempt_readiness SET deadline=?", (int(time.time()) - 1,))
    result = advance_startup(
        f.state, receipt, lambda *_: launcher, no_call, deadline=deadline, origin_call=no_call
    )
    assert isinstance(result.status, Readiness)
    assert result.status.state == "failed"
    assert result.status.detail == (
        "slimemold: unsupported Codex version: codex-cli 0.171.9; "
        "minimum: codex-cli 0.172.0; "
        "tested: codex-cli 0.172.0, codex-cli 0.179.0, codex-cli 0.180.0. "
        "all recorded startup processes have exited"
    )
    retry = advance_startup(
        f.state, receipt, lambda *_: launcher, no_call, deadline=deadline, origin_call=no_call
    )
    assert retry == result
    with transaction(f.state, initialize=False, read_only=True) as db:
        roots = recorded_roots(db, (role.stem, "codex", attempt[:8]))
    assert roots is not None
    assert not roots[Kind.CODEX_SERVER].live(processes())
    assert not payload.exists()
    assert list(f.runtime.iterdir()) == []
    assert not (f.state / "launches").exists()
    assert list((f.state / "codex-start-failures").iterdir()) == []


def never_spawn(_: tuple[str, ...]) -> subprocess.Popen[bytes]:
    pytest.fail("the existing receipt must not launch again")


def observe_pair(f: Fixture, roles: list[Kind]) -> tuple[dict[str, Any], dict[str, Any]]:
    observations = [f.work / (kind + ".json") for kind in roles]
    wait_until(lambda: all(path.is_file() for path in observations))
    server, terminal = [json.loads(path.read_text()) for path in observations]
    assert (server["tty"], terminal["tty"]) == ([False] * 3, [True] * 3)
    assert [row["cwd"] for row in (server, terminal)] == [str(f.work)] * 2
    assert [row["clock"] for row in (server, terminal)] == [str(f.state)] * 2
    assert [row["inherited_extra"] for row in (server, terminal)] == [False, False]
    assert [row["codex_home"] for row in (server, terminal)] == [f.env["CODEX_HOME"]] * 2
    return server, terminal


@pytest.mark.skipif(shutil.which("tmux") is None, reason="private tmux fixture needs tmux")
@pytest.mark.parametrize("replace_socket", [False, True], ids=["socket-owned", "socket-replaced"])
def test_pair_is_pinned_and_recoverable_after_its_controller_exits(
    fixture: Fixture, *, replace_socket: bool
) -> None:
    f = fixture
    request = replace(REQUEST, brief=REQUEST.brief.ljust(16_384, "'"))
    receipt = record_request(f.state, request)
    attempt = begin_attempt(f.state, receipt).id
    launch = plan(request, attempt, PROFILE, f.role, f.runtime)
    assert launch.socket is not None
    sock = launch.socket.with_suffix(".tmux")
    controller = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            CONTROLLER,
            str(f.state),
            str(f.work),
            str(f.role),
            str(f.runtime),
            receipt,
        ],
        env=f.env,
        cwd=f.root,
        capture_output=True,
        text=True,
        timeout=12,
        check=True,
    )
    status = json.loads(controller.stdout)
    assert (status["attempt"], status["pinned"]) == (attempt, False)
    roles = [Kind.CODEX_SERVER, Kind.CODEX_TERMINAL]
    try:
        server, terminal = observe_pair(f, roles)
        assert (server["argv"], terminal["argv"]) == (
            list(launch.server[1:]),
            list(launch.terminal[1:]),
        )
        assert (server["tmux"], terminal["tmux"].split(",")[0]) == (None, str(sock))
        assert list(f.runtime.glob(".pane-*")) == []
        with transaction(f.state, initialize=False, read_only=True) as db:
            roots = recorded_roots(db, (f.role.stem, "codex", attempt[:8]))
        assert roots is not None and set(roots) == set(roles)
        table = processes()
        for kind, member in zip(roles, (server, terminal), strict=True):
            owner = roots[kind]
            chain = ancestors(member["pid"], table)
            assert owner.live(table) and owner.pid in chain
            assert status["controller"] not in chain
            assert table[member["child"]].parent == member["pid"]
        assert roots[Kind.CODEX_SERVER].pid == server["pid"]
        assert roots[Kind.CODEX_TERMINAL].pid == table[terminal["pid"]].parent
        (f.work / "record").touch()
        wait_until(lambda: all((f.work / (kind + ".ready")).exists() for kind in roles))
        assert (f.work / "server-stderr-ok").is_file()
        assert roots[Kind.CODEX_SERVER].live(processes())
        retry = FleetLauncher({}, f.role, f.runtime, never_spawn)
        deadline = int(time.time()) + 60
        result = start_for_readiness(f.state, receipt, lambda *_: retry, deadline=deadline)
        assert result.launch is not None
        assert {(pin.role, pin.part, pin.pid) for pin in result.launch.processes} == {
            (kind, part, member[field])
            for kind, member in zip(roles, (server, terminal), strict=True)
            for part, field in (("owner", "pid"), ("child", "child"))
        }
        if replace_socket:
            sock.unlink()
            sock.write_bytes(b"replacement entry")
    finally:
        (f.work / "stop").touch()
        (f.work / "record").touch()
        wait_until(lambda: all((f.work / (kind + ".ended")).exists() for kind in roles))
    wait_until(lambda: not roots[Kind.CODEX_TERMINAL].live(processes()))
    if replace_socket:
        assert sock.read_bytes() == b"replacement entry"
    else:
        assert not sock.exists()
    assert start_for_readiness(f.state, receipt, lambda *_: retry, deadline=deadline) == result


def test_constructor_refuses_a_mismatched_clock_state(fixture: Fixture) -> None:
    with pytest.raises(ValueError, match="same clock state"):
        CodexSpawner(fixture.root / "other/clock", fixture.work, fixture.env)


def test_refuses_to_replace_an_existing_terminal_endpoint(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    stub_tmux = f.root / "bin/tmux"
    shim(stub_tmux, 'test "$*" = "-N -V"')
    spawn = CodexSpawner(f.state, f.work, f.env)
    receipt = record_request(f.state, REQUEST)
    attempt = begin_attempt(f.state, receipt).id
    launch = plan(REQUEST, attempt, PROFILE, f.role, f.runtime)
    assert launch.socket is not None
    sock = launch.socket.with_suffix(".tmux")
    sock.write_bytes(b"existing endpoint")
    launcher = FleetLauncher({"normal": PROFILE}, f.role, f.runtime, never_spawn)
    with pytest.raises(ValueError, match="dispatch endpoint already exists"):
        start_for_readiness(f.state, receipt, lambda *_: launcher, deadline=int(time.time()) + 60)
    for argv in (launch.server, launch.terminal):
        with pytest.raises(FileExistsError, match="terminal socket already exists"):
            spawn(argv)
    assert sock.read_bytes() == b"existing endpoint"


def test_refuses_a_tmux_without_no_start_support(fixture: Fixture) -> None:
    f = fixture
    shim(f.root / "bin/tmux", "exit 97")
    with pytest.raises(ValueError, match="expected tmux with -N support"):
        CodexSpawner(f.state, f.work, f.env)


def test_requires_tmux_before_starting_a_pair(fixture: Fixture) -> None:
    with pytest.raises(FileNotFoundError, match="tmux executable"):
        CodexSpawner(
            fixture.state, fixture.work, {**fixture.env, "PATH": str(fixture.root / "bin")}
        )


@pytest.mark.skipif(shutil.which("tmux") is None, reason="private tmux fixture needs tmux")
def test_reaps_its_own_server_when_pane_setup_fails(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    spawn = CodexSpawner(f.state, f.work, f.env)
    launch = plan(REQUEST, "abcd1234", PROFILE, f.role, f.runtime)
    assert launch.socket is not None
    sock = launch.socket.with_suffix(".tmux")
    roots: list[subprocess.Popen[bytes]] = []
    calls: list[str] = []
    detached, client = spawn._detached, spawn._client

    def start(args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        owner = detached(args)
        roots.append(owner)
        return owner

    def refuse(
        path: Path, command: tuple[str, ...], deadline: float
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(command[0])
        if command[0] == "set-option":
            return subprocess.CompletedProcess(command, 7, b"")
        return client(path, command, deadline)

    monkeypatch.setattr(spawn, "_detached", start)
    monkeypatch.setattr(spawn, "_client", refuse)
    with pytest.raises(OSError, match="could not open the private Codex terminal"):
        spawn(launch.terminal)
    (root,) = roots
    assert calls[-2:] == ["display-message", "set-option"]
    assert root.poll() is not None and not sock.exists()
    assert list(f.runtime.glob(".pane-*")) == []


FAKE_NEWER_CODEX = """import socket
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args[3:] == ["--version"]:
    print("codex-cli 0.181.0")
    raise SystemExit(0)
started_server, started_terminal, stop_flag = map(Path, args[:3])
rest = args[3:]
listener = None
accepted = []
client = None
if "--listen" in rest:
    endpoint = Path(rest[rest.index("--listen") + 1].removeprefix("unix://"))
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(endpoint))
    listener.listen()
    listener.setblocking(False)
    started_server.touch()
else:
    endpoint = Path(rest[rest.index("--remote") + 1].removeprefix("unix://"))
    client = socket.socket(socket.AF_UNIX)
    client.connect(str(endpoint))
    started_terminal.touch()
try:
    deadline = time.monotonic() + 8
    while not stop_flag.exists() and time.monotonic() < deadline:
        if listener is not None:
            try:
                conn, _ = listener.accept()
                accepted.append(conn)
            except BlockingIOError:
                pass
        time.sleep(0.05)
finally:
    for conn in accepted:
        conn.close()
    if client is not None:
        client.close()
    if listener is not None:
        listener.close()
        endpoint.unlink(missing_ok=True)
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="Codex adapter requires macOS")
@pytest.mark.skipif(shutil.which("tmux") is None, reason="private tmux fixture needs tmux")
def test_newer_codex_that_never_joins_fails_at_readiness_deadline(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    bins = f.root / "bin"
    started_server = f.work / "started-server"
    started_terminal = f.work / "started-terminal"
    stop_flag = f.work / "stop"
    server_stderr = f.work / "server.stderr"
    terminal_stderr = f.work / "terminal.stderr"
    fake_codex = f.root / "fake_codex.py"
    fake_codex.write_text(FAKE_NEWER_CODEX)
    codex_entry = shlex.join(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import os,sys; from pathlib import Path; "
                "agent=Path(sys.argv[3]).stem; "
                "os.environ['SLIMEMOLD_LAUNCH_AGENT']=agent; "
                "os.environ['SLIMEMOLD_LAUNCH_ID']=agent[-32:-24]; "
                "from slimemold.adapters.codex.codex_host import main; raise SystemExit(main(sys.argv[4:]))"
            ),
        ]
    )
    shim(
        bins / "codex",
        "exec "
        + shlex.join(
            [
                sys.executable,
                "-I",
                str(fake_codex),
                str(started_server),
                str(started_terminal),
                str(stop_flag),
            ]
        )
        + ' "$@"',
    )
    shim(
        bins / "fleet-codex",
        f'if [ "$4" = app-server ]; then exec {codex_entry} "$@" 2>{shlex.quote(str(server_stderr))}; '
        f'else exec {codex_entry} "$@" 2>{shlex.quote(str(terminal_stderr))}; fi',
    )
    receipt = record_request(f.state, REQUEST)
    attempt = begin_attempt(f.state, receipt).id
    role = f.work / f"spore-{attempt}.md"
    role.write_text("Fixture role.")
    spawner = CodexSpawner(f.state, f.work, f.env)
    launcher = FleetLauncher({"normal": PROFILE}, role, f.runtime, spawner)

    def no_origin(*args: object, **kwargs: object) -> dict[str, object]:
        pytest.fail("a newer Codex launch must not call the origin path")

    calls: list[tuple[str, ...]] = []

    def board_without_join(args: tuple[str, ...]) -> dict[str, object]:
        calls.append(args)
        if args == ("callboard", "who", "--json"):
            return {"schema_version": 1, "status": "ok", "warnings": [], "participants": []}
        pytest.fail(f"an unjoined newer Codex must not send {args!r}")

    deadline = int(time.time()) + 60
    try:
        pending = start_for_readiness(f.state, receipt, lambda *_: launcher, deadline=deadline)
        assert pending.held is None
        wait_until(lambda: started_server.is_file() and started_terminal.is_file())
        wait_until(
            lambda: (
                start_for_readiness(f.state, receipt, lambda *_: launcher, deadline=deadline).launch
                is not None
            )
        )
        server_lines = [
            line
            for line in server_stderr.read_text().splitlines()
            if not line.startswith("slimemold: Codex lifecycle request refused: ")
        ]
        assert server_lines == [
            (
                "slimemold: untested Codex version: codex-cli 0.181.0; "
                "tested: codex-cli 0.172.0, codex-cli 0.179.0, codex-cli 0.180.0"
            )
        ]
        assert terminal_stderr.read_text() == ""
        waiting = advance_startup(
            f.state,
            receipt,
            lambda *_: launcher,
            board_without_join,
            deadline=deadline,
            origin_call=no_origin,
        )
        assert waiting.status == Readiness("waiting", "waiting for joined session", None)
        with transaction(f.state, initialize=False) as db:
            db.execute("UPDATE attempt_readiness SET deadline=?", (int(time.time()) - 1,))
        final = advance_startup(
            f.state,
            receipt,
            lambda *_: launcher,
            board_without_join,
            deadline=deadline,
            origin_call=no_origin,
        )
        assert final.status == Readiness(
            "failed",
            "no verified join by deadline. "
            "recorded startup process is still running (codex-server, codex-terminal)",
            None,
        )
        assert calls == [("callboard", "who", "--json"), ("callboard", "who", "--json")]
    finally:
        stop_flag.touch()
        with transaction(f.state, initialize=False, read_only=True) as db:
            roots = recorded_roots(db, (role.stem, "codex", attempt[:8]))
        if roots is not None:
            wait_until(lambda: not any(root.live(processes()) for root in roots.values()))
