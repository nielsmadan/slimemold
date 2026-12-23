import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from textwrap import indent
from uuid import uuid4

import pytest

from slimemold.dispatch import transaction
from slimemold.private_terminal import socket_id
from slimemold.resource_sample import read_process
from test_origin_observer import PRODUCER

FIXTURE = Path(__file__).with_name("origin_observer_fixture.py")
SOURCE = FIXTURE.parents[1] / "src"
LAUNCHER = """import subprocess, sys

def main(argv, env, home):
    launch = [sys.executable, '-I', '-S', __file__, '--fleet-injected', 'antigravity',
              *[''] * 9, *argv[1:]]
    raise SystemExit(subprocess.call(launch))

if __name__ == '__main__':
"""
PROBE_FAULT = """import runpy, sys
from types import SimpleNamespace
from slimemold import origin_terminal

def unavailable(pid):
    raise PermissionError('synthetic process read failure')

def exited(pid):
    raise ProcessLookupError('synthetic process exit')

def socket_gone(path):
    origin_terminal.read_process = exited
    return None

read_pane = origin_terminal.read_pane

def late_pane(socket, source, server, client, deadline):
    pane = read_pane(socket, source, server, client, deadline)
    origin_terminal.time = SimpleNamespace(monotonic=lambda: deadline)
    return pane

match sys.argv[1]:
    case 'failed-read':
        origin_terminal.read_process = unavailable
    case 'exit-during-probe':
        origin_terminal.socket_id = socket_gone
    case 'expired-probe':
        origin_terminal.read_pane = late_pane
    case other:
        raise AssertionError(other)
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""


@contextmanager
def terminal_edit(directory: Path, update: str, column: str) -> Iterator[None]:
    with transaction(directory, initialize=False) as db:
        previous = db.execute(f"SELECT {column} FROM attempt_origin_terminals").fetchone()[0]  # noqa: S608
        db.execute(update)
    try:
        yield
    finally:
        with transaction(directory, initialize=False) as db:
            db.execute(f"UPDATE attempt_origin_terminals SET {column}=?", (previous,))  # noqa: S608


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin kqueue process observation")
def test_fresh_fixture_controller_checks_terminal_ownership() -> None:
    if (tmux := shutil.which("tmux")) is None:
        pytest.skip("private tmux unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        exercise_fixture(Path(temp).resolve(), tmux)


def exercise_fixture(home: Path, tmux: str) -> None:
    env = {
        "HOME": str(home),
        "PATH": os.pathsep.join((str(Path(tmux).parent), os.defpath)),
        "PYTHONPATH": str(SOURCE),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    launcher = home / "launch"
    launcher.write_text(
        LAUNCHER + indent(PRODUCER.replace("'sleep', '8'", "'sleep', '30'"), "    ")
    )
    brief, role = home / "brief", home / "role"
    brief.write_text("disposable exec")
    role.write_text("fixture role")
    origin_socket = home / "origin.sock"
    evidence = home / "origin-evidence"
    directory = home / "state/slimemold/clock"
    deadline = str(int(time.time()) + 8)

    def invoke(phase: str, *args: str, fault: str | None = None) -> dict[str, object]:
        prefix = ("-c", PROBE_FAULT, fault) if fault is not None else ()
        result = subprocess.run(
            (sys.executable, *prefix, str(FIXTURE), phase, "--home", str(home), *args),
            env=env,
            cwd=home,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        payload: dict[str, object] = json.loads(result.stdout)
        return payload

    def owned_tmux(*argv: str) -> str:
        terminal = json.loads((evidence / "terminal.json").read_bytes())
        source = tuple(terminal["socket_id"])
        assert socket_id(origin_socket) == source
        command = (tmux, "-S", str(origin_socket), "-N")
        server = subprocess.check_output(
            (*command, "display-message", "-p", "#{pid}"), env=env, timeout=1, text=True
        )
        assert server.strip() == str(terminal["server"]) and socket_id(origin_socket) == source
        return subprocess.check_output((*command, *argv), env=env, timeout=1, text=True).strip()

    try:
        first = invoke(
            "start",
            "--deadline",
            deadline,
            "--app-home",
            str(home),
            "--launcher",
            str(launcher),
            "--python",
            sys.executable,
            "--native",
            "/bin/sleep",
            "--role",
            str(role),
            "--brief-file",
            str(brief),
            "--model",
            "fixture",
            "--effort",
            "medium",
        )
        pid, native_id = publish_receipt(directory, first)
        bound = invoke("recover", "--deadline", deadline)["origin"]
        assert isinstance(bound, dict) and bound["state"] == "bound"
        assert bound["native_session_id"] == native_id

        def check(state: str, *, fault: str | None = None) -> None:
            before = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
            assert invoke("ownership", fault=fault) == {
                "attempt_id": first["attempt_id"],
                "ownership": state,
            }
            assert {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()} == before

        for state, fault in (
            ("owned", None),
            ("unverified", "failed-read"),
            ("native-exited", "exit-during-probe"),
            ("unverified", "expired-probe"),
        ):
            check(state, fault=fault)
        check_faults(directory, origin_socket, check, owned_tmux)
        check("owned")

        pane = owned_tmux("display-message", "-p", "#{pane_id}")
        owned_tmux("send-keys", "-t", pane, "C-c")
        wait_for_exit(pid)
        check("native-exited")
        check("unverified", fault="failed-read")

        with transaction(directory, initialize=False) as db:
            db.execute("DROP TABLE attempt_origin_terminals")
        check("unverified")
        assert invoke("recover", "--deadline", deadline)["origin"] == bound
    finally:
        if (evidence / "terminal.json").exists() and socket_id(origin_socket) is not None:
            with suppress(subprocess.CalledProcessError):
                owned_tmux("kill-server")


def wait_for_exit(pid: int) -> None:
    until = time.monotonic() + 2
    while time.monotonic() < until:
        try:
            read_process(pid)
        except ProcessLookupError:
            return
        time.sleep(0.01)
    pytest.fail("fixture native process did not exit")


def publish_receipt(directory: Path, first: dict[str, object]) -> tuple[int, str]:
    attempt = first["attempt_id"]
    origin = first["origin"]
    assert isinstance(origin, dict) and origin["state"] == "waiting" and origin["process"]
    assigned = directory / "attempt-origins" / f"{attempt}.json"
    native_id = str(uuid4())
    record = {
        "schema_version": 1,
        "attempt_id": attempt,
        "handle": f"spore-{attempt}",
        "harness": "antigravity",
        "launch_id": attempt,
        "process": origin["process"],
        "native_session_id": native_id,
    }
    assigned.write_text(json.dumps(record))
    assigned.chmod(0o600)
    pid: int = origin["process"]["pid"]
    return pid, native_id


def check_faults(
    directory: Path,
    origin_socket: Path,
    check: Callable[[str], None],
    owned_tmux: Callable[..., str],
) -> None:
    for update, column, expected in (
        ("UPDATE attempt_origin_terminals SET socket=''", "socket", "unverified"),
        (
            "UPDATE attempt_origin_terminals SET server_birth_us=server_birth_us+1",
            "server_birth_us",
            "mismatch",
        ),
        ("UPDATE attempt_origin_terminals SET pane=x'2539393939'", "pane", "mismatch"),
        ("UPDATE attempt_origin_terminals SET image='/bin/false'", "image", "mismatch"),
        (
            (
                "UPDATE attempt_origin_terminals SET native_birth_us=native_birth_us "
                "+ CASE WHEN native_birth_us%1000000=999999 THEN -1 ELSE 1 END"
            ),
            "native_birth_us",
            "mismatch",
        ),
    ):
        with terminal_edit(directory, update, column):
            check(expected)

    original_pane = owned_tmux("display-message", "-p", "#{pane_id}")
    owned_tmux("rename-session", "-t", original_pane, "other-attempt")
    try:
        check("mismatch")
    finally:
        with transaction(directory, initialize=False, read_only=True) as db:
            (agent,) = db.execute("SELECT agent FROM attempt_origin_starts").fetchone()
        owned_tmux("rename-session", "-t", original_pane, agent)

    extra_pane = owned_tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "/bin/sleep 10")
    try:
        check("mismatch")
    finally:
        owned_tmux("kill-pane", "-t", extra_pane)

    renamed = origin_socket.with_name("original.sock")
    origin_socket.rename(renamed)
    try:
        check("mismatch")
        with socket.socket(socket.AF_UNIX) as replacement:
            replacement.bind(str(origin_socket))
            try:
                check("mismatch")
            finally:
                origin_socket.unlink()
    finally:
        renamed.rename(origin_socket)
