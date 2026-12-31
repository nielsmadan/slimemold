import concurrent.futures
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from argparse import Namespace
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from fixtures.launch_fixture import SECRETS, Installation, build_runtime
from slimemold import cli
from slimemold.runtime.files import acquire_lock
from slimemold.runtime.layout import Agent
from slimemold.runtime.self_exit import Process
from slimemold.sessions import fork_start, terminal
from slimemold.sessions.fork_pane import ForkRecord, PaneStart, pane_environment, read_record
from slimemold.sessions.fork_start import (
    Refused,
    pi_project_folder,
    project_folder,
    read_options,
    read_receipt,
    start_lock,
)

TMUX = shutil.which("tmux")
OPERATION = "0123456789abcdef0123456789abcdef"
FORK = "5e0c1f2a-9b34-4d56-8e71-2a3b4c5d6e7f"
MODEL = "claude-opus-5-6[1m]"
CODEX_PROVIDER = "openai"
CODEX_MODEL = "gpt-6.2-sol"
CODEX_DATE = ("2026", "12", "26")
CODEX_TIMESTAMP = "2026-12-26T09-00-00"
PI_PROVIDER = "openrouter"
PI_MODEL = "anthropic/claude-opus-5-6:free"
PI_TIMESTAMP = "2026-12-26T09-00-00.000Z"
SERVER_PATH = "/fixture/server:/usr/bin:/bin"
MARKER = "synthetic-marker-text"
FOREIGN = {
    "SLIMEMOLD_LAUNCH_AGENT": "original",
    "SLIMEMOLD_LAUNCH_ID": "f" * 32,
    "SLIMEMOLD_SPORE_HANDLE": "original",
    "SLIMEMOLD_CODEX_SPORE_STARTUP": "1",
    "BELLHOP_RUNTIME_DIR": "/fixture/bellhop",
    "BELLHOP_HOOKLINESINKER": "/fixture/hooklinesinker",
    "CALLBOARD_HANDLE": "original",
    "PRATFALL_RUN_LOG": "/fixture/original.jsonl",
    "CLAUDE_CODE_SESSION_ID": "original",
}
SERVER_ENV = {
    **FOREIGN,
    "LANG": "en_US.UTF-8",
    "LC_ALL": "en_US.UTF-8",
    "USER": "fixture",
    "FIXTURE_PASSED": "from the tmux server",
    "FIXTURE_UNNAMED": "must not pass",
    "SSH_AUTH_SOCK": "/fixture/agent.sock",
}
CLAUDE = """
import json, os, sys
from pathlib import Path
home = Path(os.environ["HOME"])
env = {k: v for k, v in os.environ.items() if k != "__CF_USER_TEXT_ENCODING"}
run = {"argv": sys.argv[1:], "env": env, "cwd": os.getcwd()}
with (home / "claude-runs").open("a") as runs:
    print(json.dumps(run), file=runs)
if (home / "claude-fails").exists():
    sys.exit(5)
wait = "import time; time.sleep(600)"
if (home / "claude-gives-up").exists():
    wait = "import sys, time; time.sleep(0.5); sys.exit('no such conversation')"
os.execv(home / "native/claude", ["claude", "-I", "-S", "-c", wait])
"""
PI = """
import json, os, sys
from pathlib import Path
home = Path(os.environ["HOME"])
env = {k: v for k, v in os.environ.items() if k != "__CF_USER_TEXT_ENCODING"}
run = {"argv": sys.argv[1:], "env": env, "cwd": os.getcwd()}
with (home / "pi-runs").open("a") as runs:
    print(json.dumps(run), file=runs)
if (home / "pi-fails").exists():
    sys.exit(5)
ready = None
for i, arg in enumerate(sys.argv[1:]):
    if arg == "--":
        break
    if arg == "--slimemold-fork-ready" and i + 2 < len(sys.argv):
        ready = sys.argv[i + 2]
if (home / "pi-late-mismatch").exists():
    wait = "import sys, time; time.sleep(0.8); sys.exit('slimemold: Pi resolved wrong model')"
elif (home / "pi-gives-up").exists():
    wait = "import sys, time; time.sleep(0.5); sys.exit('no such pi session')"
else:
    delay = "time.sleep(0.6); " if (home / "pi-slow-ready").exists() else ""
    mark = f"open({ready!r}, 'w').write(str(os.getpid()) + chr(10)); " if ready else ""
    wait = f"import os, time; {delay}{mark}time.sleep(600)"
os.execv(home / "native/pi", ["pi", "-I", "-S", "-c", wait])
"""
CODEX = """
import json, os, sys
from pathlib import Path
home = Path(os.environ["HOME"])
env = {k: v for k, v in os.environ.items() if k != "__CF_USER_TEXT_ENCODING"}
run = {"argv": sys.argv[1:], "env": env, "cwd": os.getcwd()}
with (home / "codex-runs").open("a") as runs:
    print(json.dumps(run), file=runs)
if (home / "codex-fails").exists():
    sys.exit(5)
wait = "import time; time.sleep(600)"
if (home / "codex-gives-up").exists():
    wait = "import sys, time; time.sleep(0.5); sys.exit('no such codex thread')"
os.execv(home / "native/codex", ["codex", "-I", "-S", "-c", wait])
"""
COMMAND = """
import sys
from slimemold import cli
from slimemold.sessions import fork_start
fork_start.SETTLE_SECONDS = {}
sys.exit(cli.main())
"""

Document = dict[str, object]


@pytest.fixture(scope="module")
def runtime(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_runtime(tmp_path_factory.mktemp("runtimes").resolve() / "v1")


class Forks:
    def __init__(self, site: Installation, sockets: Path) -> None:
        self.site = site
        self.sockets = sockets
        self.claude_home = site.home / "homes/claude"
        self.codex_home = site.home / "homes/codex"
        self.pi_home = site.home / "homes/pi/agent"
        self.cwd = site.home / "work tree;"
        self.cwd.mkdir()
        site.program("claude", CLAUDE)
        site.program("codex", CODEX)
        site.program("pi", PI)
        (site.home / "native").mkdir()
        (site.home / "native/claude").symlink_to(Path(sys.executable).resolve())
        (site.home / "native/codex").symlink_to(Path(sys.executable).resolve())
        (site.home / "native/pi").symlink_to(Path(sys.executable).resolve())
        self.socket = self.serve("main")
        self.settle = 0.2

    def serve(self, name: str, **more: str) -> Path:
        socket = self.sockets / name
        env = {"HOME": str(self.site.home), "PATH": SERVER_PATH, **SERVER_ENV, **more}
        command = ("-f", os.devnull, "new-session", "-d", "-s", "keeper", "sleep", "600")
        subprocess.run((str(TMUX), "-S", str(socket), *command), env=env, check=True, timeout=10)
        return socket

    def tmux(self, *command: str, socket: Path | None = None) -> str:
        done = subprocess.run(
            (str(TMUX), "-S", str(socket or self.socket), "-N", *command),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        return done.stdout

    def stop(self, socket: Path) -> None:
        self.tmux("kill-server", socket=socket)
        deadline = time.monotonic() + 5
        while self.tmux("list-sessions", socket=socket) and time.monotonic() < deadline:
            time.sleep(0.02)

    def panes(self) -> list[str]:
        listed = self.tmux("list-panes", "-a", "-F", "#{pane_id} #{session_name}")
        return [line for line in listed.splitlines() if not line.endswith(" keeper")]

    def receipt(self, **changes: object) -> Document:
        folder = self.claude_home / "projects" / project_folder(self.cwd)
        folder.mkdir(parents=True, exist_ok=True)
        native = folder / f"{FORK}.jsonl"
        native.write_text(json.dumps({"type": "user", "message": MARKER}) + "\n")
        return {
            "version": 1,
            "status": "created",
            "operation_id": OPERATION,
            "harness": "claude-code",
            "session_id": FORK,
            "destination_home": str(self.claude_home),
            "cwd": str(self.cwd),
            "native_path": str(native),
            "destination_provider": "anthropic",
            "destination_model": MODEL,
            "omitted_setup": ["system_prompt"],
            "hidden_context": [{"kind": "meta", "count": 1}],
            **changes,
        }

    def codex_receipt(self, **changes: object) -> Document:
        folder = self.codex_home / "sessions" / Path(*CODEX_DATE)
        folder.mkdir(parents=True, exist_ok=True)
        native = folder / f"rollout-{CODEX_TIMESTAMP}-{FORK}.jsonl"
        native.write_text(json.dumps({"type": "session_meta", "message": MARKER}) + "\n")
        return {
            "version": 1,
            "status": "created",
            "operation_id": OPERATION,
            "harness": "codex",
            "session_id": FORK,
            "destination_home": str(self.codex_home),
            "cwd": str(self.cwd),
            "native_path": str(native),
            "destination_provider": CODEX_PROVIDER,
            "destination_model": CODEX_MODEL,
            "omitted_setup": ["base_instructions", "reasoning"],
            "hidden_context": [{"kind": "developer_message:hook", "count": 1}],
            **changes,
        }

    def pi_receipt(self, **changes: object) -> Document:
        folder = self.pi_home / "sessions" / pi_project_folder(self.cwd)
        folder.mkdir(parents=True, exist_ok=True)
        native = folder / f"{PI_TIMESTAMP}_{FORK}.jsonl"
        native.write_text(json.dumps({"type": "session", "id": FORK, "message": MARKER}) + "\n")
        return {
            "version": 1,
            "status": "created",
            "operation_id": OPERATION,
            "harness": "pi",
            "session_id": FORK,
            "destination_home": str(self.pi_home),
            "cwd": str(self.cwd),
            "native_path": str(native),
            "destination_provider": PI_PROVIDER,
            "destination_model": PI_MODEL,
            "omitted_setup": ["system_prompt", "reasoning"],
            "hidden_context": [{"kind": "custom_message:fork-check", "count": 2}],
            **changes,
        }

    def _spawn(
        self,
        payload: Document,
        *options: str,
        socket: Path | None = None,
        effort: str = "high",
        path: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[str]:
        self.site.file("injected.json", json.dumps(self.site.injected))
        python = str(self.site.current / "bin/python")
        named = ("--original", "enki", "--effort", effort, "--socket", str(socket or self.socket))
        process = subprocess.Popen(
            (python, "-c", COMMAND.format(self.settle), "fork", "start", *named, *options),
            env={
                "HOME": str(self.site.home),
                "PATH": path or os.environ["PATH"],
                **dict.fromkeys(FOREIGN, "caller"),
                "FIXTURE_PASSED": "from the caller",
                **(env or {}),
            },
            cwd=self.site.home,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert process.stdin is not None
        process.stdin.write(json.dumps(payload))
        process.stdin.close()
        process.stdin = None
        return process

    def begin(
        self,
        *options: str,
        changes: Mapping[str, object] | None = None,
        socket: Path | None = None,
        effort: str = "high",
        path: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[str]:
        return self._spawn(
            self.receipt(**(changes or {})),
            *options,
            socket=socket,
            effort=effort,
            path=path,
            env=env,
        )

    def ended(self, process: subprocess.Popen[str]) -> tuple[int, Document]:
        out, err = process.communicate(timeout=60)
        assert err == ""
        return process.returncode, json.loads(out)

    def start(
        self,
        *options: str,
        socket: Path | None = None,
        effort: str = "high",
        path: str | None = None,
        env: Mapping[str, str] | None = None,
        **changes: object,
    ) -> Document:
        begun = self.begin(
            *options, changes=changes, socket=socket, effort=effort, path=path, env=env
        )
        code, result = self.ended(begun)
        assert code == 0, result
        return result

    def start_codex(
        self,
        *options: str,
        socket: Path | None = None,
        effort: str = "high",
        path: str | None = None,
        env: Mapping[str, str] | None = None,
        **changes: object,
    ) -> Document:
        begun = self._spawn(
            self.codex_receipt(**changes),
            *options,
            socket=socket,
            effort=effort,
            path=path,
            env=env,
        )
        code, result = self.ended(begun)
        assert code == 0, result
        return result

    def start_pi(
        self,
        *options: str,
        socket: Path | None = None,
        effort: str = "minimal",
        path: str | None = None,
        env: Mapping[str, str] | None = None,
        **changes: object,
    ) -> Document:
        begun = self._spawn(
            self.pi_receipt(**changes),
            *options,
            socket=socket,
            effort=effort,
            path=path,
            env=env,
        )
        code, result = self.ended(begun)
        assert code == 0, result
        return result

    def refused(
        self,
        *options: str,
        code: int = 1,
        effort: str = "high",
        socket: Path | None = None,
        path: str | None = None,
        **changes: object,
    ) -> tuple[str, str]:
        begun = self.begin(*options, changes=changes, effort=effort, socket=socket, path=path)
        exit_code, result = self.ended(begun)
        error = result["error"]
        assert isinstance(error, dict)
        assert (exit_code, result) == (code, {"version": 1, "status": "refused", "error": error})
        assert MARKER not in json.dumps(result)
        return error["code"], error["message"]

    def refused_codex(
        self,
        *options: str,
        code: int = 1,
        effort: str = "high",
        socket: Path | None = None,
        path: str | None = None,
        **changes: object,
    ) -> tuple[str, str]:
        begun = self._spawn(
            self.codex_receipt(**changes),
            *options,
            effort=effort,
            socket=socket,
            path=path,
        )
        exit_code, result = self.ended(begun)
        error = result["error"]
        assert isinstance(error, dict)
        assert (exit_code, result) == (code, {"version": 1, "status": "refused", "error": error})
        assert MARKER not in json.dumps(result)
        return error["code"], error["message"]

    def refused_pi(
        self,
        *options: str,
        code: int = 1,
        effort: str = "minimal",
        socket: Path | None = None,
        path: str | None = None,
        **changes: object,
    ) -> tuple[str, str]:
        begun = self._spawn(
            self.pi_receipt(**changes),
            *options,
            effort=effort,
            socket=socket,
            path=path,
        )
        exit_code, result = self.ended(begun)
        error = result["error"]
        assert isinstance(error, dict)
        assert (exit_code, result) == (code, {"version": 1, "status": "refused", "error": error})
        assert MARKER not in json.dumps(result)
        return error["code"], error["message"]

    @property
    def records(self) -> Path:
        return self.site.home / ".local/state/slimemold/clock/fork-starts"

    @property
    def record(self) -> Path:
        return self.records / f"{OPERATION}.{FORK}.json"

    def runs(self) -> list[Document]:
        runs = self.site.home / "claude-runs"
        return [json.loads(line) for line in runs.read_text().splitlines()] if runs.exists() else []

    def codex_runs(self) -> list[Document]:
        runs = self.site.home / "codex-runs"
        return [json.loads(line) for line in runs.read_text().splitlines()] if runs.exists() else []

    def pi_runs(self) -> list[Document]:
        runs = self.site.home / "pi-runs"
        return [json.loads(line) for line in runs.read_text().splitlines()] if runs.exists() else []


@pytest.fixture
def forks(tmp_path: Path, runtime: Path) -> Iterator[Forks]:
    if TMUX is None:
        pytest.skip("a fork needs tmux")
    # A socket path in tmp_path would be too long.
    with tempfile.TemporaryDirectory(prefix="fork-", dir="/tmp") as directory:
        forks = Forks(Installation(tmp_path, runtime), Path(directory).resolve())
        try:
            yield forks
        finally:
            for socket in list(forks.sockets.iterdir()):
                with suppress(subprocess.SubprocessError):
                    forks.stop(socket)


def without_injector(site: Installation) -> None:
    site.write(site.toml(injector=""))


def test_the_receipts_session_starts_in_a_pane_of_its_own(forks: Forks) -> None:
    result = forks.start()

    name = "enki-fork-1"
    assert result == {
        "version": 1,
        "status": "started",
        "operation_id": OPERATION,
        "session_id": FORK,
        "tmux_socket": str(forks.socket),
        "tmux_session": name,
        "tmux_pane": result["tmux_pane"],
    }
    assert forks.panes() == [f"{result['tmux_pane']} {name}"]
    [run] = forks.runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    assert argv[:-1] == [
        *(
            "--fallback-model",
            "",
            "--resume",
            FORK,
            "--name",
            name,
            "--model",
            MODEL,
            "--effort",
            "high",
        ),
        *("--append-system-prompt-file", str(forks.records / f"{OPERATION}.notice.md")),
        *("--system-prompt-snapshot", "off", "--"),
    ]
    assert f'You are fork "{name}" of "enki"' in argv[-1]
    assert (
        f'Your name towards other agents is "{name}"'
        in (forks.records / f"{OPERATION}.notice.md").read_text()
    )
    assert run["cwd"] == str(forks.cwd)


def test_the_pane_gets_the_named_variables_of_the_tmux_server_only(forks: Forks) -> None:
    result = forks.start()

    [run] = forks.runs()
    env = run["env"]
    assert isinstance(env, dict)
    assert env.pop("TMUX").startswith(f"{forks.socket},")
    assert re.fullmatch(r"(tmux|screen)(-256color)?", env.pop("TERM"))
    home = forks.site.home
    assert env == {
        "HOME": str(home),
        "PATH": f"{forks.site.bins}:{SERVER_PATH}",
        "SHELL": env["SHELL"],
        "USER": "fixture",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TMUX_PANE": result["tmux_pane"],
        "FIXTURE_PASSED": "from the tmux server",
        "FIXTURE_FIXED": "every harness",
        "FIXTURE_GITCONFIG": str(home / "gitconfig"),
        "FIXTURE_STORE": str(forks.site.store),
        "CLAUDE_CONFIG_DIR": str(forks.claude_home),
        "CODEX_HOME": str(home / "homes/codex"),
        "PI_CODING_AGENT_DIR": str(home / "homes/pi/agent"),
        **SECRETS,
    }


def test_the_notice_says_what_a_fork_must_know(forks: Forks) -> None:
    extra = forks.site.file("role.md", "You keep the orchard. {literal}\n")

    forks.start("--notice-file", str(extra))

    notice = (forks.records / f"{OPERATION}.notice.md").read_text()
    assert 'You are a fork: a copy of the session "enki"' in notice
    assert "Never join, answer or send as that handle." in notice
    assert "Write down what is decided where enki will find it" in notice
    assert notice.startswith("You keep the orchard. {literal}\n\nYou are a fork:")
    assert "any other instruction disagree, this notice counts." in notice


def test_a_retry_returns_the_running_pane(forks: Forks) -> None:
    first = forks.start()

    again = forks.start(effort="low", status="already_created")

    assert again == {**first, "status": "already_running"}
    assert len(forks.runs()) == 1


def test_a_retry_finds_the_pane_in_a_session_a_person_renamed(forks: Forks) -> None:
    first = forks.start()
    forks.tmux("rename-session", "-t", f"={first['tmux_session']}", "talk with enki")

    again = forks.start()

    assert again == {**first, "status": "already_running", "tmux_session": "talk with enki"}


def test_two_calls_at_the_same_moment_give_one_pane(forks: Forks) -> None:
    results = [forks.ended(call) for call in [forks.begin() for _ in range(3)]]

    assert [code for code, _ in results] == [0, 0, 0]
    assert sorted(str(result["status"]) for _, result in results) == [
        "already_running",
        "already_running",
        "started",
    ]
    assert len({str(result["tmux_pane"]) for _, result in results}) == 1
    assert (len(forks.panes()), len(forks.runs())) == (1, 1)


def test_a_closed_fork_is_not_reopened(forks: Forks) -> None:
    result = forks.start()
    forks.tmux("kill-pane", "-t", str(result["tmux_pane"]))

    code, message = forks.refused()

    assert code == "fork_gone"
    assert "cannot be reopened" in message
    assert (forks.panes(), len(forks.runs())) == ([], 1)


def test_a_pane_that_was_given_another_process_is_not_the_fork(forks: Forks) -> None:
    result = forks.start()
    forks.tmux("respawn-pane", "-k", "-t", str(result["tmux_pane"]), "sleep", "600")

    assert forks.refused()[0] == "fork_gone"


def test_two_panes_with_the_forks_mark_are_refused(forks: Forks) -> None:
    result = forks.start()
    mark = forks.tmux("show-options", "-pv", "-t", str(result["tmux_pane"]), fork_start.MARK)
    copied = f"{mark.partition(':')[0]}:#{{pane_pid}}"
    forks.tmux("set-option", "-F", "-p", "-t", "=keeper:", fork_start.MARK, copied)

    assert forks.refused()[0] == "unsure"
    assert len(forks.runs()) == 1


def test_a_changed_receipt_is_refused(forks: Forks) -> None:
    forks.start()

    assert forks.refused(destination_model="claude-sonnet-5-6")[0] == "receipt_changed"
    assert forks.refused(hidden_context=[])[0] == "receipt_changed"
    assert len(forks.runs()) == 1


def test_a_session_is_not_started_again_under_another_operation(forks: Forks) -> None:
    forks.start()

    assert forks.refused(operation_id="f" * 32)[0] == "receipt_changed"
    assert len(forks.runs()) == 1


def test_an_operation_is_not_started_again_with_another_session(forks: Forks) -> None:
    forks.start()
    receipt = forks.receipt()
    other = "0d9f7c1e-4a55-4c0e-9b1f-7f2f6f0a1b2c"
    native = Path(str(receipt["native_path"])).with_name(f"{other}.jsonl")
    native.touch()

    refused = forks.refused(session_id=other, native_path=str(native))

    assert (refused[0], len(forks.runs())) == ("receipt_changed", 1)


def test_a_caller_with_another_state_folder_finds_the_same_fork(forks: Forks) -> None:
    first = forks.start()

    again = forks.start(env={"XDG_STATE_HOME": str(forks.site.home / "elsewhere")})

    assert again == {**first, "status": "already_running"}
    assert len(forks.runs()) == 1


@pytest.mark.parametrize("caller", ["another claude first", "a bare ssh command"])
def test_the_pane_has_the_path_of_the_tmux_server_and_not_the_callers(
    forks: Forks, caller: str
) -> None:
    site = forks.site
    tools = Path(str(TMUX)).parent
    first, last = 'path_first = ["~/bin"]', 'path_last = ["/usr/bin", "/bin"]'
    named = f"path_last = {json.dumps([str(tools)])}"
    site.write(site.toml().replace(first, "path_first = []").replace(last, named))
    decoy = site.home / "decoy"
    decoy.mkdir()
    (decoy / "claude").write_text(f"#!/bin/sh\ntouch {shlex.quote(str(decoy / 'ran'))}\n")
    (decoy / "claude").chmod(0o700)
    server = f"{site.bins}:/fixture/server:/usr/bin:/bin"
    path = {
        "another claude first": f"{decoy}:{os.environ['PATH']}",
        "a bare ssh command": "/usr/bin:/bin:/usr/sbin:/sbin",
    }[caller]

    forks.start(socket=forks.serve("server", PATH=server), path=path)

    [run] = forks.runs()
    env = run["env"]
    assert isinstance(env, dict)
    assert (env["PATH"], (decoy / "ran").exists()) == (
        f"{server}:{tools}" if str(tools) not in server.split(":") else server,
        False,
    )


def test_a_tmux_found_nowhere_is_refused(forks: Forks) -> None:
    nowhere = forks.site.home / "nowhere"
    nowhere.mkdir()
    folders = 'path_last = ["/usr/bin", "/bin"]'
    forks.site.write(forks.site.toml().replace(folders, "path_last = []"))

    code, message = forks.refused(path=str(nowhere))

    assert (code, "the launcher file names" in message) == ("tmux_unavailable", True)
    assert not forks.record.exists()


def test_another_tmux_server_is_refused(forks: Forks) -> None:
    forks.start()

    code, message = forks.refused(socket=forks.serve("other"))

    assert (code, str(forks.socket) in message) == ("other_server", True)
    assert len(forks.runs()) == 1


def test_a_server_that_ended_or_was_replaced_is_refused(forks: Forks) -> None:
    forks.start()
    forks.stop(forks.socket)

    assert forks.refused()[0] == "other_server"
    assert forks.serve("main") == forks.socket
    assert forks.refused()[0] == "other_server"
    assert len(forks.runs()) == 1


def test_a_start_cut_off_before_the_pane_is_not_tried_again(forks: Forks) -> None:
    broken = forks.site.home / "broken"
    broken.mkdir()
    script = f'case "$*" in *new-session*) exit 1;; esac\nexec {shlex.quote(str(TMUX))} "$@"\n'
    (broken / "tmux").write_text(f"#!/bin/sh\n{script}")
    (broken / "tmux").chmod(0o700)

    assert forks.refused(path=f"{broken}:{os.environ['PATH']}")[0] == "unsure"
    assert forks.refused()[0] == "fork_gone"
    assert forks.runs() == []


@pytest.mark.parametrize("damage", ["cut short", "readable by others", "linked"])
def test_a_record_that_cannot_be_trusted_is_refused(forks: Forks, damage: str) -> None:
    forks.start()
    match damage:
        case "cut short":
            forks.record.write_text(forks.record.read_text()[:-20])
        case "readable by others":
            forks.record.chmod(0o644)
        case _:
            moved = forks.record.rename(forks.records / "moved")
            forks.record.symlink_to(moved)

    assert forks.refused()[0] == "unsure"
    assert len(forks.runs()) == 1


def test_a_paused_clock_starts_no_fork_and_leaves_the_receipt_usable(forks: Forks) -> None:
    decision = forks.site.file("decision", "paused")

    code, message = forks.refused(code=75)

    assert (code, "the clock is paused" in message) == ("paused", True)
    assert (forks.panes(), forks.runs(), forks.record.exists()) == ([], [], False)
    decision.write_text("allowed")
    first = forks.start()
    decision.write_text("paused")
    assert forks.start() == {**first, "status": "already_running"}


def test_an_unavailable_clock_policy_starts_no_fork(forks: Forks) -> None:
    forks.site.file("decision", "unavailable")

    assert forks.refused(code=69)[0] == "start_unavailable"
    assert not forks.record.exists()


def test_a_fork_that_ends_before_claude_runs_shows_why(forks: Forks) -> None:
    forks.site.file("claude-fails", "")
    forks.settle = fork_start.SETTLE_SECONDS

    assert forks.refused()[0] == "start_failed"
    [pane] = forks.panes()
    dead = forks.tmux("display-message", "-p", "-t", pane.split()[0], "#{pane_dead_status}")
    assert dead == "5\n"
    assert forks.refused()[0] == "fork_gone"
    assert len(forks.runs()) == 1


def test_a_claude_that_gives_up_at_once_is_no_start_and_shows_why(forks: Forks) -> None:
    forks.site.file("claude-gives-up", "")
    forks.settle = fork_start.SETTLE_SECONDS

    assert forks.refused()[0] == "start_failed"

    [pane] = forks.panes()
    shown = forks.tmux("capture-pane", "-p", "-S", "-", "-t", pane.split()[0])
    assert "no such conversation" in shown
    assert forks.refused()[0] == "fork_gone"
    assert len(forks.runs()) == 1


ROOT = 50
BEGAN = datetime(2026, 12, 20, 9, 30, tzinfo=UTC)
CLAUDE_RUNS = {ROOT: Process(0, BEGAN, "/bins/claude")}
SAME_PID = {ROOT: Process(0, BEGAN + timedelta(seconds=1), "/bins/claude")}
LAUNCHER_RUNS = {ROOT: Process(0, BEGAN, "/bins/python")}
OLD = {ROOT: Process(0, BEGAN - timedelta(minutes=5), "/bins/claude")}


class Waiting:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *tables: dict[int, Process]) -> None:
        self.now = 0.0
        self.tables = list(tables)
        self.ends = False
        self.timeouts: list[float] = []
        monkeypatch.setattr(fork_start, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(fork_start, "datetime", SimpleNamespace(now=self.wall_time))
        monkeypatch.setattr(fork_start, "processes", self.processes)
        monkeypatch.setattr(fork_start, "only_pane", self.only_pane)

    def wall_time(self, zone: object) -> datetime:
        return BEGAN + timedelta(seconds=self.now)

    def processes(self, *, timeout: float = fork_start.PROCESS_SECONDS) -> dict[int, Process]:
        self.timeouts.append(timeout)
        return self.tables.pop(0) if len(self.tables) > 1 else self.tables[0]

    def only_pane(self, server: object, record: object, missing: Refused) -> None:
        if self.ends and len(self.tables) == 1:
            raise missing

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def run(self) -> float:
        pane = fork_start.ForkPane("%5", ROOT, "fork")
        fork_start.await_claude(cast("Any", None), cast("Any", None), pane, self.sleep)
        return self.now


def test_await_harness_clamps_process_timeout_to_remaining_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = Waiting(monkeypatch, LAUNCHER_RUNS)

    def advance(seconds: float) -> None:
        if waiting.now == 0.0:
            waiting.now = 25.0
        elif waiting.now == 25.0:
            waiting.now = 29.0
        else:
            waiting.now = 31.0

    monkeypatch.setattr(waiting, "sleep", advance)
    with pytest.raises(ValueError, match="did not stay"):
        waiting.run()

    assert waiting.timeouts == [10.0, 5.0, 3.0, 3.0]


def test_a_claude_counts_once_it_has_stayed(monkeypatch: pytest.MonkeyPatch) -> None:
    waited = Waiting(monkeypatch, LAUNCHER_RUNS, CLAUDE_RUNS).run()

    seen = fork_start.POLL
    assert seen + fork_start.SETTLE_SECONDS <= waited < seen + fork_start.SETTLE_SECONDS + 1


def test_a_claude_whose_pane_ends_before_that_is_a_failed_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = Waiting(monkeypatch, CLAUDE_RUNS, CLAUDE_RUNS, {})
    waiting.ends = True

    with pytest.raises(Refused) as caught:
        waiting.run()

    assert caught.value.code == "start_failed"


def test_another_process_with_the_same_pid_is_waited_for_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = [CLAUDE_RUNS] * 10

    waited = Waiting(monkeypatch, *first, SAME_PID).run()

    assert waited >= 10 * fork_start.POLL + fork_start.SETTLE_SECONDS - 0.01


def test_a_claude_that_never_stays_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    each = [
        {ROOT: Process(0, BEGAN + timedelta(seconds=n * fork_start.POLL), "/bins/claude")}
        for n in range(200)
    ]

    with pytest.raises(ValueError, match="did not stay"):
        Waiting(monkeypatch, *each).run()


def test_a_fork_that_has_long_been_running_is_returned_without_a_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert Waiting(monkeypatch, OLD).run() == 0


def recorded(forks: Forks) -> ForkRecord:
    record = read_record(forks.record)
    assert record is not None
    return record


def test_the_pane_of_a_failed_start_is_found_until_it_is_closed(forks: Forks) -> None:
    forks.site.file("claude-gives-up", "")
    forks.settle = fork_start.SETTLE_SECONDS
    forks.refused()
    env = {"HOME": str(forks.site.home), "PATH": os.environ["PATH"]}

    pane = fork_start.pane_of(recorded(forks), env)
    assert pane is not None
    assert (pane.session, pane.dead) == ("enki-fork-1", True)

    forks.tmux("kill-session", "-t", pane.session)
    assert fork_start.pane_of(recorded(forks), env) is None


@pytest.mark.parametrize(
    ("dead", "pid", "found"),
    [("1", "", True), ("1", "50", True), ("1", "51", False), ("0", "50", True), ("0", "", False)],
)
def test_a_marked_pane_is_found_also_when_tmux_gives_a_dead_one_no_pid(
    monkeypatch: pytest.MonkeyPatch, dead: str, pid: str, *, found: bool
) -> None:
    mark = "a" * 32
    line = f"%5 {dead} {pid} {mark}:50 fork-enki"
    monkeypatch.setattr(fork_start.Server, "ask", lambda self, *command: line)
    server = fork_start.Server(Path("/fixture"), (1, 2), "7 8", cast("Any", None))

    pane = fork_start.ForkPane("%5", 50, "fork-enki", dead=dead == "1")
    assert server.marked_panes(mark) == ([pane] if found else [])


def test_the_way_back_lets_a_fork_close_whose_first_call_died(forks: Forks) -> None:
    pane = str(forks.start()["tmux_pane"])
    forks.tmux("set-option", "-p", "-t", pane, "remain-on-exit", "failed")

    fork_start.pane_of(recorded(forks), {"PATH": os.environ["PATH"]})

    assert forks.tmux("show-options", "-p", "-t", pane, "remain-on-exit") == "remain-on-exit off\n"


def test_a_fork_that_fails_after_claude_ran_leaves_no_pane(forks: Forks) -> None:
    pane = str(forks.start()["tmux_pane"])

    forks.tmux("respawn-pane", "-k", "-t", pane, "exit 7")

    deadline = time.monotonic() + 5
    while forks.panes() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert forks.panes() == []


def test_the_sync_config_names_the_launcher_file(forks: Forks) -> None:
    moved = forks.site.config.rename(forks.site.home / "deployed.toml")
    folder = forks.site.config.parent
    settings = "".join(
        f'{key} = "{folder}"\n'
        for key in ("agents_dir", "prompt_dir", "wrapper_dir", "bellhop_config", "default_cwd")
    )
    config = folder / "config.toml"
    config.write_text(f"{settings}[homes]\n")
    code, message = forks.refused()
    assert (code, "launcher_file in ~/.config/slimemold/config.toml" in message) == (
        "launcher_unusable",
        True,
    )

    config.write_text(f'launcher_file = "~/deployed.toml"\n{settings}[homes]\n')
    forks.start()

    record = read_record(forks.record)
    assert record is not None
    assert str(moved) in record.pane.command


def test_an_option_names_the_launcher_file_before_the_sync_config(forks: Forks) -> None:
    (forks.site.config.parent / "config.toml").write_text("damaged")
    assert forks.refused()[0] == "launcher_unusable"

    assert forks.start("--config", str(forks.site.config))["status"] == "started"


def test_a_home_the_launcher_does_not_use_is_refused_before_the_start(forks: Forks) -> None:
    other = forks.site.home / "homes/other"
    folder = other / "projects" / project_folder(forks.cwd)
    folder.mkdir(parents=True)
    native = folder / f"{FORK}.jsonl"
    native.touch()

    code, message = forks.refused(destination_home=str(other), native_path=str(native))

    assert (code, "names another home" in message) == ("launcher_unusable", True)
    assert not forks.record.exists()


def test_a_missing_claude_is_refused_before_the_start(forks: Forks) -> None:
    (forks.site.bins / "claude").unlink()
    bare = forks.serve("bare", PATH="/usr/bin:/bin")

    code, message = forks.refused(socket=bare)

    assert (code, "not on the PATH" in message) == ("launcher_unusable", True)
    assert not forks.record.exists()


def test_without_an_injector_the_tmux_server_supplies_the_secrets(forks: Forks) -> None:
    without_injector(forks.site)

    code, message = forks.refused()
    assert (code, "FIXTURE_GIT_TOKEN" in message) == ("launcher_unusable", True)
    assert not forks.record.exists()

    forks.start(socket=forks.serve("keys", **SECRETS))
    [run] = forks.runs()
    env = run["env"]
    assert isinstance(env, dict)
    assert {name: env.get(name) for name in SECRETS} == SECRETS
    assert not any(secret in forks.record.read_text() for secret in SECRETS.values())


def test_a_missing_tmux_server_is_not_started(forks: Forks) -> None:
    absent = forks.sockets / "absent"

    assert forks.refused(socket=absent)[0] == "tmux_unavailable"
    assert (absent.exists(), forks.record.exists()) == (False, False)


def test_the_record_and_its_folder_are_private(forks: Forks) -> None:
    forks.start()

    assert forks.records.stat().st_mode & 0o777 == 0o700
    assert forks.record.stat().st_mode & 0o777 == 0o600
    record = read_record(forks.record)
    assert record is not None
    assert record.pane.cwd == str(forks.cwd)
    forks.records.chmod(0o755)
    assert forks.refused()[0] == "state_unusable"


@pytest.fixture
def receipt(tmp_path: Path) -> Document:
    root = tmp_path.resolve()
    cwd = root / "work"
    cwd.mkdir()
    folder = root / "home/projects" / project_folder(cwd)
    folder.mkdir(parents=True)
    native = folder / f"{FORK}.jsonl"
    native.write_text(MARKER)
    return {
        "version": 1,
        "status": "created",
        "operation_id": OPERATION,
        "harness": "claude-code",
        "session_id": FORK,
        "destination_home": str(root / "home"),
        "cwd": str(cwd),
        "native_path": str(native),
        "destination_provider": "anthropic",
        "destination_model": MODEL,
        "omitted_setup": [],
        "hidden_context": [],
    }


def receipt_refusal(raw: bytes) -> str:
    with pytest.raises(Refused) as caught:
        read_receipt(io.BytesIO(raw))
    assert caught.value.code == "invalid_receipt"
    return str(caught.value)


def test_a_complete_receipt_is_read(receipt: Document) -> None:
    read = read_receipt(io.BytesIO(json.dumps(receipt).encode()))

    assert (read.operation, read.session, read.model) == (OPERATION, FORK, MODEL)
    assert (str(read.home), str(read.cwd)) == (receipt["destination_home"], receipt["cwd"])


def test_a_receipt_with_a_field_missing_is_refused(receipt: Document) -> None:
    for name in receipt:
        receipt_refusal(json.dumps({key: receipt[key] for key in receipt if key != name}).encode())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", 2),
        ("version", True),
        ("version", 1.0),
        ("status", "refused"),
        ("operation_id", "../" + "0" * 29),
        ("harness", "pi"),
        ("session_id", FORK.upper()),
        ("session_id", MARKER),
        ("destination_provider", "bedrock"),
        ("destination_model", "opus"),
        ("destination_model", "claude-opus-5-6 --settings x"),
        ("destination_model", "claude-opus-5-6[2m]"),
        ("omitted_setup", None),
        ("hidden_context", "none"),
        ("cwd", "work"),
        ("cwd", 5),
    ],
)
def test_a_receipt_with_a_wrong_value_is_refused(
    receipt: Document, field: str, value: object
) -> None:
    assert MARKER not in receipt_refusal(json.dumps({**receipt, field: value}).encode())


@pytest.mark.parametrize("raw", [b"", b"[]", b"{", b"\xff", b"[" * 100_000, b" " * (1 << 21)])
def test_what_is_no_receipt_is_refused(raw: bytes) -> None:
    receipt_refusal(raw)


def test_a_field_named_twice_is_refused(receipt: Document) -> None:
    receipt_refusal(json.dumps(receipt).replace("{", '{"version": 1, ', 1).encode())


Damage = Callable[[Path, Path, Path], Mapping[str, str]]


def missing_file(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    native.unlink()
    return {}


def missing_folder(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    cwd.rmdir()
    return {}


def linked_file(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    native.symlink_to(native.rename(native.with_name("other.jsonl")))
    return {}


def linked_home(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    link = home.with_name("link")
    link.symlink_to(home)
    return {"destination_home": str(link)}


def other_folder(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    other = cwd.with_name("elsewhere")
    other.mkdir()
    return {"cwd": str(other)}


def other_session(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    other = native.with_name("11111111-2222-4333-8444-555555555555.jsonl")
    other.touch()
    return {"native_path": str(other)}


def outside_the_home(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    other = home.with_name("other-home")
    other.mkdir()
    return {"destination_home": str(other)}


@pytest.mark.parametrize(
    "damage",
    [
        missing_file,
        missing_folder,
        linked_file,
        linked_home,
        other_folder,
        other_session,
        outside_the_home,
    ],
)
def test_paths_that_do_not_exist_or_match_are_refused(receipt: Document, damage: Damage) -> None:
    home, cwd, native = (
        Path(str(receipt[key])) for key in ("destination_home", "cwd", "native_path")
    )
    changes = damage(home, cwd, native)

    receipt_refusal(json.dumps({**receipt, **changes}).encode())


def options(**changes: object) -> Namespace:
    given = {"original": "enki", "effort": "high", "notice_file": None, "config": None}
    return Namespace(**{**given, "socket": None, **changes})


def test_the_callers_tmux_server_is_the_default(tmp_path: Path) -> None:
    socket = tmp_path.resolve() / "with, comma"

    read = read_options(options(), {"TMUX": f"{socket},123,4"}, Path("/home/fixture"))

    assert (read.socket, str(read.config)) == (
        socket,
        "/home/fixture/.config/slimemold/launcher.toml",
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"original": " "},
        {"original": "two\nlines"},
        {"original": "x" * 101},
        {"config": Path("launcher.toml")},
        {"socket": Path("relative")},
        {"socket": None},
        {"notice_file": Path("/nonexistent/notice")},
    ],
)
def test_wrong_options_are_refused(changes: Mapping[str, object]) -> None:
    with pytest.raises(Refused) as caught:
        read_options(options(**{"socket": Path("/fixture"), **changes}), {}, Path("/home"))

    assert (caught.value.code, caught.value.exit_code) == ("invalid_request", 2)


@pytest.mark.parametrize("text", [b"", b" \n", b"\xff", b"a\0b", b"x" * (256 * 1024 + 1)])
def test_an_unusable_notice_file_is_refused(tmp_path: Path, text: bytes) -> None:
    path = tmp_path / "notice"
    path.write_bytes(text)

    with pytest.raises(Refused, match="--notice-file"):
        read_options(options(socket=Path("/fixture"), notice_file=path), {}, Path("/home"))


def test_a_start_that_waits_too_long_for_another_one_is_refused(
    tmp_path: Path, receipt: Document, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_start, "LOCK_SECONDS", 0.05)
    monkeypatch.setattr(fork_start, "service_home", lambda: tmp_path)
    directory = fork_start.private_directory(tmp_path)
    read = read_receipt(io.BytesIO(json.dumps(receipt).encode()))
    chosen = read_options(options(socket=tmp_path / "socket"), {}, Path("/home"))

    with start_lock(directory), pytest.raises(Refused) as caught:
        fork_start.start(read, chosen, {})

    assert caught.value.code == "busy"
    with (directory / "lock").open() as lock:
        acquire_lock(lock.fileno(), 0)


def test_no_variable_of_the_fleet_reaches_the_pane_even_when_named() -> None:
    fleet = {name: value for name, value in FOREIGN.items() if not name.startswith("CLAUDE")}
    env = {**fleet, "LC_TIME": "C", "NAMED": "1", "UNNAMED": "1"}

    kept = pane_environment(env, ("NAMED", *fleet), "/homes/claude")

    assert kept == {"LC_TIME": "C", "NAMED": "1", "CLAUDE_CONFIG_DIR": "/homes/claude"}


def test_a_pi_receipt_starts_the_expected_command_in_its_folder_and_home(forks: Forks) -> None:
    result = forks.start_pi()

    name = "enki-fork-1"
    assert result == {
        "version": 1,
        "status": "started",
        "operation_id": OPERATION,
        "session_id": FORK,
        "tmux_socket": str(forks.socket),
        "tmux_session": name,
        "tmux_pane": result["tmux_pane"],
    }
    assert forks.panes() == [f"{result['tmux_pane']} {name}"]
    [run] = forks.pi_runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    native = str(
        forks.pi_home / "sessions" / pi_project_folder(forks.cwd) / f"{PI_TIMESTAMP}_{FORK}.jsonl"
    )
    assert argv[0] == "-e"
    assert Path(argv[1]).parts[-3:] == ("slimemold", "adapters", "pi.ts")
    notice = forks.records / f"{OPERATION}.notice.md"
    assert argv[2:-1] == [
        "--slimemold-exact-model",
        f"{PI_PROVIDER}/{PI_MODEL}",
        "--slimemold-fork-ready",
        str(forks.records / f"{OPERATION}.notice.md.ready"),
        *("--session", native, "--name", name, "--provider", PI_PROVIDER, "--model", PI_MODEL),
        *("--thinking", "minimal", "--append-system-prompt", str(notice)),
        "--",
    ]
    assert f'You are fork "{name}" of "enki"' in argv[-1]
    assert run["cwd"] == str(forks.cwd)


def test_a_pi_pane_gets_the_named_variables_and_no_fleet_identity(forks: Forks) -> None:
    result = forks.start_pi()

    [run] = forks.pi_runs()
    env = run["env"]
    assert isinstance(env, dict)
    assert env.pop("TMUX").startswith(f"{forks.socket},")
    assert re.fullmatch(r"(tmux|screen)(-256color)?", env.pop("TERM"))
    home = forks.site.home
    assert env == {
        "HOME": str(home),
        "PATH": f"{forks.site.bins}:{SERVER_PATH}",
        "SHELL": env["SHELL"],
        "USER": "fixture",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TMUX_PANE": result["tmux_pane"],
        "FIXTURE_PASSED": "from the tmux server",
        "FIXTURE_FIXED": "pi only",
        "FIXTURE_GITCONFIG": str(home / "gitconfig"),
        "FIXTURE_STORE": str(forks.site.store),
        "CLAUDE_CONFIG_DIR": str(forks.claude_home),
        "CODEX_HOME": str(home / "homes/codex"),
        "PI_CODING_AGENT_DIR": str(forks.pi_home),
        "FIXTURE_GIT_TOKEN": SECRETS["FIXTURE_GIT_TOKEN"],
    }


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("openrouter", "anthropic/claude-opus-5-6:free"),
        ("openrouter", "org/model:high"),
        ("custom/gateway", "custom/gateway/model:max"),
    ],
)
def test_pi_model_ids_with_slash_and_colon_are_passed_verbatim(
    forks: Forks, provider: str, model: str
) -> None:
    forks.start_pi(destination_provider=provider, destination_model=model)

    [run] = forks.pi_runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    assert argv[10:14] == ["--provider", provider, "--model", model]


def test_a_pi_retry_finds_the_running_pane_also_on_already_created(forks: Forks) -> None:
    first = forks.start_pi()

    again = forks.start_pi(effort="off", status="already_created")

    assert again == {**first, "status": "already_running"}
    assert len(forks.pi_runs()) == 1


def test_a_pi_that_ends_at_once_is_refused_and_keeps_the_pane(forks: Forks) -> None:
    forks.site.file("pi-gives-up", "")
    forks.settle = fork_start.SETTLE_SECONDS

    assert forks.refused_pi()[0] == "start_failed"

    [pane] = forks.panes()
    shown = forks.tmux("capture-pane", "-p", "-S", "-", "-t", pane.split()[0])
    assert "no such pi session" in shown
    assert forks.refused_pi()[0] == "fork_gone"
    assert len(forks.pi_runs()) == 1


def test_a_late_pi_mismatch_after_settle_still_fails_and_keeps_the_pane(forks: Forks) -> None:
    forks.site.file("pi-late-mismatch", "")
    forks.settle = 0.2

    assert forks.refused_pi()[0] == "start_failed"

    [pane] = forks.panes()
    shown = forks.tmux("capture-pane", "-p", "-S", "-", "-t", pane.split()[0])
    assert "Pi resolved wrong model" in shown
    assert forks.refused_pi()[0] == "fork_gone"
    assert len(forks.pi_runs()) == 1


def test_a_slow_pi_ready_after_settle_still_starts(forks: Forks) -> None:
    forks.site.file("pi-slow-ready", "")
    forks.settle = 0.2

    result = forks.start_pi()

    assert result["status"] == "started"
    assert (forks.records / f"{OPERATION}.notice.md.ready").is_file()


def test_a_missing_pi_table_in_the_launcher_file_is_refused(forks: Forks) -> None:
    text = forks.site.toml()
    without_pi = re.sub(r"\[pi\].*?(?=\[antigravity\])", "", text, flags=re.DOTALL)
    forks.site.write(without_pi)

    code, message = forks.refused_pi()

    assert (code, "has no [pi] table" in message) == ("launcher_unusable", True)
    assert not forks.record.exists()
    assert forks.pi_runs() == []


def test_a_pi_home_the_launcher_does_not_use_is_refused_before_the_start(forks: Forks) -> None:
    other = forks.site.home / "homes/other-pi"
    folder = other / "sessions" / pi_project_folder(forks.cwd)
    folder.mkdir(parents=True)
    native = folder / f"{PI_TIMESTAMP}_{FORK}.jsonl"
    native.touch()

    code, message = forks.refused_pi(destination_home=str(other), native_path=str(native))

    assert (code, "names another home" in message) == ("launcher_unusable", True)
    assert not forks.record.exists()


@pytest.mark.parametrize("effort", ["off", "minimal"])
def test_a_claude_receipt_with_a_pi_effort_is_refused_and_starts_nothing(
    forks: Forks, effort: str
) -> None:
    code, message = forks.refused(code=2, effort=effort)

    assert (code, "for Claude" in message) == ("invalid_request", True)
    assert (forks.panes(), forks.runs(), forks.record.exists()) == ([], [], False)


@pytest.mark.parametrize("effort", ["turbo", "none", "HIGH"])
def test_a_pi_receipt_with_an_unknown_effort_is_refused_and_starts_nothing(
    forks: Forks, effort: str
) -> None:
    code, message = forks.refused_pi(code=2, effort=effort)

    assert (code, "for Pi" in message) == ("invalid_request", True)
    assert (forks.panes(), forks.pi_runs(), forks.record.exists()) == ([], [], False)


@pytest.mark.parametrize("effort", ["off", "max"])
def test_pi_efforts_off_and_max_are_accepted(forks: Forks, effort: str) -> None:
    forks.start_pi(effort=effort)

    [run] = forks.pi_runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    assert argv[14:16] == ["--thinking", effort]


def test_a_legacy_claude_record_without_home_variable_stays_readable(forks: Forks) -> None:
    first = forks.start()
    raw = json.loads(forks.record.read_text())
    del raw["pane"]["home_variable"]
    forks.record.write_text(json.dumps(raw))
    forks.record.chmod(0o600)

    loaded = read_record(forks.record)
    assert loaded is not None
    assert loaded.pane.home_variable == "CLAUDE_CONFIG_DIR"
    assert forks.start() == {**first, "status": "already_running"}
    assert len(forks.runs()) == 1


def test_a_record_with_an_unknown_home_variable_is_refused(tmp_path: Path) -> None:
    record = tmp_path / "bad.json"
    record.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "receipt": "a" * 64,
                "socket": "/fixture/tmux",
                "socket_file": [1, 2],
                "server": "10 20",
                "mark": "b" * 32,
                "pane": {
                    "home": "/homes/pi",
                    "cwd": "/work",
                    "command": ["/bin/true"],
                    "names": ["PATH"],
                    "home_variable": "LD_PRELOAD",
                },
            }
        )
    )
    record.chmod(0o600)

    with pytest.raises(ValueError, match="not a usable fork record"):
        read_record(record)


@pytest.fixture
def pi_receipt(tmp_path: Path) -> Document:
    root = tmp_path.resolve()
    cwd = root / "work tree;"
    cwd.mkdir()
    folder = root / "pi-home/sessions" / pi_project_folder(cwd)
    folder.mkdir(parents=True)
    native = folder / f"{PI_TIMESTAMP}_{FORK}.jsonl"
    native.write_text(MARKER)
    return {
        "version": 1,
        "status": "created",
        "operation_id": OPERATION,
        "harness": "pi",
        "session_id": FORK,
        "destination_home": str(root / "pi-home"),
        "cwd": str(cwd),
        "native_path": str(native),
        "destination_provider": PI_PROVIDER,
        "destination_model": PI_MODEL,
        "omitted_setup": ["system_prompt", "reasoning"],
        "hidden_context": [{"kind": "custom_message:fork-check", "count": 2}],
    }


def test_a_complete_pi_receipt_is_read(pi_receipt: Document) -> None:
    read = read_receipt(io.BytesIO(json.dumps(pi_receipt).encode()))

    assert (read.harness, read.operation, read.session, read.provider, read.model) == (
        "pi",
        OPERATION,
        FORK,
        PI_PROVIDER,
        PI_MODEL,
    )
    assert (str(read.home), str(read.cwd), str(read.native_path)) == (
        pi_receipt["destination_home"],
        pi_receipt["cwd"],
        pi_receipt["native_path"],
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("harness", "codex"),
        ("destination_provider", ""),
        ("destination_provider", "-bad"),
        ("destination_provider", "has space"),
        ("destination_model", ""),
        ("destination_model", "-bad"),
        ("destination_model", "model --extra"),
        ("omitted_setup", [1]),
        ("hidden_context", [{"kind": "x"}]),
        ("hidden_context", [{"kind": "x", "count": -1}]),
        ("hidden_context", [{"kind": "x", "count": True}]),
    ],
)
def test_a_pi_receipt_with_a_wrong_value_is_refused(
    pi_receipt: Document, field: str, value: object
) -> None:
    assert MARKER not in receipt_refusal(json.dumps({**pi_receipt, field: value}).encode())


def pi_other_session(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    other = native.with_name(f"{PI_TIMESTAMP}_11111111-2222-4333-8444-555555555555.jsonl")
    other.touch()
    return {"native_path": str(other)}


def pi_bare_session_name(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    bare = native.with_name(f"{FORK}.jsonl")
    bare.touch()
    return {"native_path": str(bare)}


@pytest.mark.parametrize(
    "damage",
    [
        missing_file,
        missing_folder,
        linked_file,
        linked_home,
        other_folder,
        pi_other_session,
        pi_bare_session_name,
        outside_the_home,
    ],
)
def test_pi_paths_that_do_not_exist_or_match_are_refused(
    pi_receipt: Document, damage: Damage
) -> None:
    home, cwd, native = (
        Path(str(pi_receipt[key])) for key in ("destination_home", "cwd", "native_path")
    )
    changes = damage(home, cwd, native)

    receipt_refusal(json.dumps({**pi_receipt, **changes}).encode())


def test_await_harness_waits_for_pi_title_not_node(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    node_starting = {ROOT: Process(0, BEGAN, "/usr/local/bin/node")}
    pi_running = {ROOT: Process(0, BEGAN, "pi")}
    ready = tmp_path / "fork.ready"
    ready.write_text(f"{ROOT}\n")
    waiting = Waiting(monkeypatch, node_starting, pi_running)
    pane = fork_start.ForkPane("%5", ROOT, "fork")

    fork_start.await_harness(
        cast("Any", None),
        cast("Any", None),
        pane,
        waiting.sleep,
        fork_start.RunningCheck(fork_start.HARNESSES["pi"], ready),
    )

    seen = fork_start.POLL
    assert seen + fork_start.SETTLE_SECONDS <= waiting.now < seen + fork_start.SETTLE_SECONDS + 1


def test_await_harness_waits_for_ready_marker_matching_pid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pi_running = {ROOT: Process(0, BEGAN, "pi")}
    ready = tmp_path / "fork.ready"
    waiting = Waiting(monkeypatch, pi_running)
    original_sleep = waiting.sleep

    def sleep_and_mark(seconds: float) -> None:
        original_sleep(seconds)
        if waiting.now >= fork_start.SETTLE_SECONDS + 1 and not ready.exists():
            ready.write_text(f"{ROOT}\n")

    pane = fork_start.ForkPane("%5", ROOT, "fork")

    fork_start.await_harness(
        cast("Any", None),
        cast("Any", None),
        pane,
        sleep_and_mark,
        fork_start.RunningCheck(fork_start.HARNESSES["pi"], ready),
    )

    assert waiting.now >= 2 * fork_start.SETTLE_SECONDS + 1


def test_fork_start_help_mentions_all_harnesses_and_efforts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.build_parser().parse_args(["fork", "start", "--help"])
    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    assert "Claude, Codex or Pi" in help_text
    assert "minimal" in help_text
    assert "off" in help_text
    assert "none" in help_text
    assert "ultra" in help_text
    assert "persistent" not in help_text


def test_a_codex_receipt_starts_the_expected_command_in_its_folder_and_home(forks: Forks) -> None:
    result = forks.start_codex()

    name = "enki-fork-1"
    assert result == {
        "version": 1,
        "status": "started",
        "operation_id": OPERATION,
        "session_id": FORK,
        "tmux_socket": str(forks.socket),
        "tmux_session": name,
        "tmux_pane": result["tmux_pane"],
    }
    assert forks.panes() == [f"{result['tmux_pane']} {name}"]
    [run] = forks.codex_runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    notice = (forks.records / f"{OPERATION}.notice.md").read_text()
    assert argv[:-1] == [
        "resume",
        "--dangerously-bypass-hook-trust",
        "--no-daemon",
        "-C",
        str(forks.cwd),
        "-m",
        CODEX_MODEL,
        "-c",
        f'model_provider="{CODEX_PROVIDER}"',
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        "developer_instructions=" + json.dumps(notice, ensure_ascii=False),
        "-c",
        "check_for_update_on_startup=false",
        "-c",
        'tui.resume_cwd="current"',
        "-c",
        "notice.hide_rate_limit_model_nudge=true",
        "--",
        FORK,
    ]
    assert f'You are fork "{name}" of "enki"' in argv[-1]
    assert f'Your name towards other agents is "{name}"' in notice
    assert run["cwd"] == str(forks.cwd)
    assert "You are a fork:" not in forks.record.read_text()


def test_a_codex_pane_gets_the_named_variables_and_no_fleet_identity(forks: Forks) -> None:
    result = forks.start_codex()

    [run] = forks.codex_runs()
    env = run["env"]
    assert isinstance(env, dict)
    assert env.pop("TMUX").startswith(f"{forks.socket},")
    assert re.fullmatch(r"(tmux|screen)(-256color)?", env.pop("TERM"))
    home = forks.site.home
    assert env == {
        "HOME": str(home),
        "PATH": f"{forks.site.bins}:{SERVER_PATH}",
        "SHELL": env["SHELL"],
        "USER": "fixture",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TMUX_PANE": result["tmux_pane"],
        "FIXTURE_PASSED": "from the tmux server",
        "FIXTURE_FIXED": "every harness",
        "FIXTURE_GITCONFIG": str(home / "gitconfig"),
        "FIXTURE_STORE": str(forks.site.store),
        "CLAUDE_CONFIG_DIR": str(forks.claude_home),
        "CODEX_HOME": str(forks.codex_home),
        "PI_CODING_AGENT_DIR": str(forks.pi_home),
        "FIXTURE_GIT_TOKEN": SECRETS["FIXTURE_GIT_TOKEN"],
    }


def test_a_codex_fork_suppresses_a_cached_model_migration(forks: Forks) -> None:
    cache = {
        "models": [
            {"slug": "gpt-5.6-sol", "upgrade": {"model": "gpt-6.2-sol"}},
        ]
    }
    (forks.codex_home / "models_cache.json").write_text(json.dumps(cache))

    forks.start_codex(destination_model="gpt-5.6-sol")

    [run] = forks.codex_runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    assert argv[-5:-3] == ["-c", 'notice.model_migrations={"gpt-5.6-sol" = "gpt-6.2-sol"}']


@pytest.mark.parametrize("cache_kind", ["missing", "corrupt", "symlink", "no-upgrade"])
def test_a_codex_fork_starts_without_migration_override_when_cache_has_none(
    forks: Forks, cache_kind: str
) -> None:
    cache_path = forks.codex_home / "models_cache.json"
    if cache_kind == "corrupt":
        cache_path.write_text("{not json")
    elif cache_kind == "symlink":
        target = forks.codex_home / "real.json"
        target.write_text(
            json.dumps({"models": [{"slug": CODEX_MODEL, "upgrade": {"model": "x"}}]})
        )
        cache_path.symlink_to(target)
    elif cache_kind == "no-upgrade":
        cache_path.write_text(json.dumps({"models": [{"slug": CODEX_MODEL, "upgrade": None}]}))

    forks.start_codex()

    [run] = forks.codex_runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    assert not any("notice.model_migrations" in arg for arg in argv)


def test_a_codex_retry_finds_the_running_pane_also_on_already_created(forks: Forks) -> None:
    first = forks.start_codex()

    again = forks.start_codex(effort="low", status="already_created")

    assert again == {**first, "status": "already_running"}
    assert len(forks.codex_runs()) == 1


def test_a_codex_that_ends_at_once_is_refused_and_keeps_the_pane(forks: Forks) -> None:
    forks.site.file("codex-gives-up", "")
    forks.settle = fork_start.SETTLE_SECONDS

    assert forks.refused_codex()[0] == "start_failed"

    [pane] = forks.panes()
    shown = forks.tmux("capture-pane", "-p", "-S", "-", "-t", pane.split()[0])
    assert "no such codex thread" in shown
    assert forks.refused_codex()[0] == "fork_gone"
    assert len(forks.codex_runs()) == 1


def test_a_codex_that_fails_immediately_is_refused_and_keeps_the_pane(forks: Forks) -> None:
    forks.site.file("codex-fails", "")
    forks.settle = fork_start.SETTLE_SECONDS

    assert forks.refused_codex()[0] == "start_failed"
    [pane] = forks.panes()
    dead = forks.tmux("display-message", "-p", "-t", pane.split()[0], "#{pane_dead_status}")
    assert dead == "5\n"
    assert forks.refused_codex()[0] == "fork_gone"
    assert len(forks.codex_runs()) == 1


def test_a_missing_codex_table_in_the_launcher_file_is_refused(forks: Forks) -> None:
    text = forks.site.toml()
    without_codex = re.sub(r"\[codex\].*?(?=\[pi\])", "", text, flags=re.DOTALL)
    forks.site.write(without_codex)

    code, message = forks.refused_codex()

    assert (code, "has no [codex] table" in message) == ("launcher_unusable", True)
    assert not forks.record.exists()
    assert forks.codex_runs() == []


def test_a_codex_home_the_launcher_does_not_use_is_refused_before_the_start(forks: Forks) -> None:
    other = forks.site.home / "homes/other-codex"
    folder = other / "sessions" / Path(*CODEX_DATE)
    folder.mkdir(parents=True)
    native = folder / f"rollout-{CODEX_TIMESTAMP}-{FORK}.jsonl"
    native.touch()

    code, message = forks.refused_codex(destination_home=str(other), native_path=str(native))

    assert (code, "names another home" in message) == ("launcher_unusable", True)
    assert not forks.record.exists()


@pytest.mark.parametrize("effort", ["none", "ultra"])
def test_codex_efforts_none_and_ultra_are_accepted(forks: Forks, effort: str) -> None:
    forks.start_codex(effort=effort)

    [run] = forks.codex_runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    assert f'model_reasoning_effort="{effort}"' in argv


def test_a_codex_receipt_with_persistent_effort_is_refused_with_a_reason(forks: Forks) -> None:
    code, message = forks.refused_codex(code=2, effort="persistent")

    assert (code, "persistent" in message, "by itself" in message) == (
        "invalid_request",
        True,
        True,
    )
    assert (forks.panes(), forks.codex_runs(), forks.record.exists()) == ([], [], False)


@pytest.mark.parametrize("effort", ["off", "turbo", "HIGH"])
def test_a_codex_receipt_with_an_unknown_effort_is_refused_and_starts_nothing(
    forks: Forks, effort: str
) -> None:
    code, message = forks.refused_codex(code=2, effort=effort)

    assert (code, "for Codex" in message) == ("invalid_request", True)
    assert (forks.panes(), forks.codex_runs(), forks.record.exists()) == ([], [], False)


@pytest.mark.parametrize("effort", ["none", "ultra", "persistent"])
def test_claude_and_pi_refuse_codex_only_efforts(forks: Forks, effort: str) -> None:
    claude_code, claude_msg = forks.refused(code=2, effort=effort)
    pi_code, pi_msg = forks.refused_pi(code=2, effort=effort)

    assert (claude_code, "for Claude" in claude_msg) == ("invalid_request", True)
    assert (pi_code, "for Pi" in pi_msg) == ("invalid_request", True)
    assert (forks.panes(), forks.runs(), forks.pi_runs(), forks.record.exists()) == (
        [],
        [],
        [],
        False,
    )


def test_claude_and_pi_records_keep_the_rollback_pane_schema(forks: Forks) -> None:
    forks.start()
    claude_raw = json.loads(forks.record.read_text())
    assert set(claude_raw["pane"]) == {"home", "cwd", "command", "names", "home_variable"}
    assert claude_raw["pane"]["home_variable"] == "CLAUDE_CONFIG_DIR"

    op2 = "f" * 32
    sid2 = "11111111-2222-4333-8444-555555555555"
    pi_folder = forks.pi_home / "sessions" / pi_project_folder(forks.cwd)
    pi_folder.mkdir(parents=True, exist_ok=True)
    pi_native = pi_folder / f"{PI_TIMESTAMP}_{sid2}.jsonl"
    pi_native.write_text(json.dumps({"type": "session", "id": sid2}) + "\n")
    forks.start_pi(operation_id=op2, session_id=sid2, native_path=str(pi_native))
    pi_raw = json.loads((forks.records / f"{op2}.{sid2}.json").read_text())
    assert set(pi_raw["pane"]) == {"home", "cwd", "command", "names", "home_variable"}
    assert pi_raw["pane"]["home_variable"] == "PI_CODING_AGENT_DIR"


@pytest.fixture
def codex_receipt(tmp_path: Path) -> Document:
    root = tmp_path.resolve()
    cwd = root / "work tree;"
    cwd.mkdir()
    folder = root / "codex-home/sessions" / Path(*CODEX_DATE)
    folder.mkdir(parents=True)
    native = folder / f"rollout-{CODEX_TIMESTAMP}-{FORK}.jsonl"
    native.write_text(MARKER)
    return {
        "version": 1,
        "status": "created",
        "operation_id": OPERATION,
        "harness": "codex",
        "session_id": FORK,
        "destination_home": str(root / "codex-home"),
        "cwd": str(cwd),
        "native_path": str(native),
        "destination_provider": CODEX_PROVIDER,
        "destination_model": CODEX_MODEL,
        "omitted_setup": ["base_instructions", "reasoning"],
        "hidden_context": [{"kind": "developer_message:hook", "count": 1}],
    }


def test_a_complete_codex_receipt_is_read(codex_receipt: Document) -> None:
    read = read_receipt(io.BytesIO(json.dumps(codex_receipt).encode()))

    assert (read.harness, read.operation, read.session, read.provider, read.model) == (
        "codex",
        OPERATION,
        FORK,
        CODEX_PROVIDER,
        CODEX_MODEL,
    )
    assert (str(read.home), str(read.cwd), str(read.native_path)) == (
        codex_receipt["destination_home"],
        codex_receipt["cwd"],
        codex_receipt["native_path"],
    )


def test_a_codex_receipt_with_a_field_missing_is_refused(codex_receipt: Document) -> None:
    for name in codex_receipt:
        receipt_refusal(
            json.dumps({key: codex_receipt[key] for key in codex_receipt if key != name}).encode()
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("harness", "antigravity"),
        ("destination_provider", ""),
        ("destination_provider", "-bad"),
        ("destination_provider", "has space"),
        ("destination_model", ""),
        ("destination_model", "-bad"),
        ("destination_model", "model --extra"),
        ("omitted_setup", [1]),
        ("hidden_context", [{"kind": "x"}]),
        ("hidden_context", [{"kind": "x", "count": -1}]),
        ("hidden_context", [{"kind": "x", "count": True}]),
    ],
)
def test_a_codex_receipt_with_a_wrong_value_is_refused(
    codex_receipt: Document, field: str, value: object
) -> None:
    assert MARKER not in receipt_refusal(json.dumps({**codex_receipt, field: value}).encode())


def codex_other_session(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    other = native.with_name(
        f"rollout-{CODEX_TIMESTAMP}-11111111-2222-4333-8444-555555555555.jsonl"
    )
    other.touch()
    return {"native_path": str(other)}


def codex_bare_session_name(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    bare = native.with_name(f"{FORK}.jsonl")
    bare.touch()
    return {"native_path": str(bare)}


def codex_mismatched_date(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    wrong_day = home / "sessions/2026/12/25"
    wrong_day.mkdir(parents=True)
    moved = wrong_day / native.name
    moved.touch()
    return {"native_path": str(moved)}


def codex_archived_session(home: Path, cwd: Path, native: Path) -> Mapping[str, str]:
    archived = home / "archived_sessions" / Path(*CODEX_DATE)
    archived.mkdir(parents=True)
    moved = archived / native.name
    moved.touch()
    return {"native_path": str(moved)}


@pytest.mark.parametrize(
    "damage",
    [
        missing_file,
        missing_folder,
        linked_file,
        linked_home,
        codex_other_session,
        codex_bare_session_name,
        codex_mismatched_date,
        codex_archived_session,
        outside_the_home,
    ],
)
def test_codex_paths_that_do_not_exist_or_match_are_refused(
    codex_receipt: Document, damage: Damage
) -> None:
    home, cwd, native = (
        Path(str(codex_receipt[key])) for key in ("destination_home", "cwd", "native_path")
    )
    changes = damage(home, cwd, native)

    receipt_refusal(json.dumps({**codex_receipt, **changes}).encode())


def _claude_session_file(forks: Forks, session_id: str) -> str:
    folder = forks.claude_home / "projects" / project_folder(forks.cwd)
    folder.mkdir(parents=True, exist_ok=True)
    native = folder / f"{session_id}.jsonl"
    native.write_text(MARKER)
    return str(native)


def test_fork_counter_never_reuses_ended_number_and_handles_missing_or_damaged(
    forks: Forks,
) -> None:
    first = forks.start(operation_id="a" * 32)
    assert first["tmux_session"] == "enki-fork-1"
    # Retry of the same receipt keeps its name and does not consume a new number
    again = forks.start(operation_id="a" * 32, status="already_created")
    assert again["tmux_session"] == "enki-fork-1"
    assert again["status"] == "already_running"

    # Kill the first fork and remove its record; next fork still gets number 2
    forks.tmux("kill-session", "-t", "=enki-fork-1")
    (forks.records / f"{'a' * 32}.{FORK}.json").unlink()
    sid2 = "22222222-2222-2222-2222-222222222222"
    second = forks.start(
        operation_id="b" * 32, session_id=sid2, native_path=_claude_session_file(forks, sid2)
    )
    assert second["tmux_session"] == "enki-fork-2"

    # Missing counter starts after highest visible number in tmux and records
    (forks.records / fork_start.COUNTERS_FILE).unlink()
    forks.tmux("new-session", "-d", "-s", "enki-fork-9", "sleep", "60")
    sid3 = "33333333-3333-3333-3333-333333333333"
    third = forks.start(
        operation_id="c" * 32, session_id=sid3, native_path=_claude_session_file(forks, sid3)
    )
    assert third["tmux_session"] == "enki-fork-10"

    # Damaged counter is refused clearly and not silently reset
    counters_path = forks.records / fork_start.COUNTERS_FILE
    counters_path.write_text('{"schema_version": 1, "counters": {"enki": 0}}', encoding="utf-8")
    counters_path.chmod(0o600)
    sid4 = "44444444-4444-4444-4444-444444444444"
    code, message = forks.refused(
        operation_id="d" * 32, session_id=sid4, native_path=_claude_session_file(forks, sid4)
    )
    assert code == "state_unusable"
    assert "counter file" in message and "damaged" in message
    assert (
        counters_path.read_text(encoding="utf-8")
        == '{"schema_version": 1, "counters": {"enki": 0}}'
    )


def test_two_fork_starts_at_once_get_different_numbers(forks: Forks) -> None:
    sid1 = "11111111-1111-1111-1111-111111111111"
    sid2 = "22222222-2222-2222-2222-222222222222"
    path1 = _claude_session_file(forks, sid1)
    path2 = _claude_session_file(forks, sid2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(forks.start, operation_id="1" * 32, session_id=sid1, native_path=path1)
        f2 = pool.submit(forks.start, operation_id="2" * 32, session_id=sid2, native_path=path2)
        names = sorted(str(f.result()["tmux_session"]) for f in (f1, f2))

    assert names == ["enki-fork-1", "enki-fork-2"]


def test_codex_fork_title_is_replaced_in_sessions_and_old_fork_name_stays_attachable(
    forks: Forks,
) -> None:
    started = forks.start_codex()
    fork_name = str(started["tmux_session"])
    fork_pane = str(started["tmux_pane"])
    assert fork_name == "enki-fork-1"
    # Simulate a .source file as written by attach --fork
    (forks.records / f"{OPERATION}.{FORK}.source").write_text(
        json.dumps({"schema_version": 1, "agent": "enki", "made": 1_800_000_000.0}),
        encoding="utf-8",
    )
    (forks.records / f"{OPERATION}.{FORK}.source").chmod(0o600)

    # Also seed an old-style running fork record (without "name" field)
    old_name = f"fork-enki-{'f' * 32}"
    base_env = {"HOME": str(forks.site.home), "PATH": os.environ["PATH"]}
    server = fork_start.running_server(forks.socket, base_env)
    assert server is not None
    old_mark = "e" * 32
    old_rec = ForkRecord(
        "d" * 64,
        str(server.socket),
        server.file,
        server.identity,
        old_mark,
        PaneStart(str(forks.codex_home), str(forks.cwd), ("/bin/sleep", "60"), (), "CODEX_HOME"),
    )
    fork_start.write_json_record(forks.records, f"{'f' * 32}.{FORK}.json", old_rec.fields())
    server.ask(
        *("new-session", "-d", "-s", old_name, "sleep", "60"),
        *(
            ";",
            "set-option",
            "-F",
            "-p",
            "-t",
            f"={old_name}:",
            fork_start.MARK,
            f"{old_mark}:#{{pane_pid}}",
        ),
    )

    env = {**base_env, "XDG_STATE_HOME": str(forks.site.home / ".local/state")}
    # Hooklinesinker reports Codex's Ringleader title "Fork of <uuid>"
    codex_outside = [
        terminal.Row(
            fork_name,
            "codex",
            "idle",
            True,
            session_id=FORK,
            tmux=terminal.Target(str(forks.socket), fork_name, fork_pane),
            title=f"Fork of {FORK}",
            managed=False,
        )
    ]
    agents = [Agent("enki", "codex", CODEX_MODEL, "high", str(forks.cwd), "enki.md")]
    rows, problems = terminal.merge_fork_sessions(agents, [], codex_outside, env, [])
    assert problems == []
    by_name = {item.name: item for item in rows}
    assert fork_name in by_name
    assert by_name[fork_name].title == fork_name
    assert by_name[fork_name].fork_of == "enki"
    assert by_name[fork_name].kind == "fork"
    assert old_name in by_name
    assert by_name[old_name].title == old_name

    # Old fork name is still directly attachable via _named_lookup
    found, miss, _ = terminal._named_lookup(old_name, env)
    assert miss == ""
    assert found == terminal.SidePlace((str(forks.socket), f"={old_name}"))


def test_reserve_fork_name_advances_counter_and_start_uses_reserved_name(
    forks: Forks, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"HOME": str(forks.site.home), "PATH": os.environ["PATH"]}
    forks.records.mkdir(mode=0o700, parents=True, exist_ok=True)
    first = fork_start.reserve_fork_name(forks.records, forks.socket, "enki", env)
    assert first == "enki-fork-1"
    # Even if the first copy fails, the next reservation gets 2
    second = fork_start.reserve_fork_name(forks.records, forks.socket, "enki", env)
    assert second == "enki-fork-2"
    # Starting with Options(name=second) uses second without advancing counter to 3
    receipt = fork_start.read_receipt(io.BytesIO(json.dumps(forks.receipt()).encode()))
    options = fork_start.Options(
        "enki",
        "high",
        f"notice {second}",
        forks.site.config,
        forks.socket,
        f"msg {second}",
        name=second,
    )
    monkeypatch.setattr(
        fork_start,
        "plan_pane",
        lambda _r, _o, _s, _n, _name: PaneStart(
            str(forks.claude_home), str(forks.cwd), ("/bin/sleep", "60"), ()
        ),
    )
    with fork_start.start_lock(forks.records):
        status, _, _record, pane = fork_start.placed(forks.records, receipt, options, env)
    assert (status, pane.session) == ("started", "enki-fork-2")
    assert fork_start.read_counters(forks.records, "fork")["enki"] == 2
    assert (forks.records / f"{OPERATION}.notice.md").read_text() == "notice enki-fork-2"


def _write_callboard_handles(
    home: Path, *rows: tuple[str, str, str | None, str | None, str | None]
) -> Path:
    path = home / ".local/share/callboard/callboard.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS participants (handle TEXT PRIMARY KEY, kind TEXT, "
            "route TEXT, pruned_at TEXT, peer TEXT)"
        )
        db.execute("DELETE FROM participants")
        db.executemany("INSERT INTO participants VALUES (?, ?, ?, ?, ?)", rows)
    path.chmod(0o600)
    return path


def test_fork_lost_counter_respects_callboard_and_unreadable_store(forks: Forks) -> None:
    env = {"HOME": str(forks.site.home), "PATH": os.environ["PATH"]}
    forks.records.mkdir(mode=0o700, parents=True, exist_ok=True)
    first = fork_start.reserve_fork_name(forks.records, forks.socket, "enki", env)
    assert first == "enki-fork-1"

    # Lose counter, but Callboard still holds enki-fork-1 (unrouted) and enki-fork-4 (pruned)
    (forks.records / fork_start.COUNTERS_FILE).unlink()
    cb_path = _write_callboard_handles(
        forks.site.home,
        ("enki-fork-1", "agent", None, None, None),
        ("enki-fork-4", "agent", None, "2026-12-29T00:00:00Z", None),
    )
    second = fork_start.reserve_fork_name(forks.records, forks.socket, "enki", env)
    assert second == "enki-fork-5"

    # Even with an intact counter, Callboard handles and existing fork records are skipped
    _write_callboard_handles(
        forks.site.home,
        ("enki-fork-6", "agent", None, "2026-12-29T00:00:00Z", None),
    )
    existing_rec = ForkRecord(
        "d" * 64,
        str(forks.socket),
        (1, 2),
        "1 2",
        "e" * 32,
        PaneStart(str(forks.claude_home), str(forks.cwd), ("claude", "--name", "enki-fork-7"), ()),
    )
    fork_start.write_json_record(forks.records, f"{'9' * 32}.{FORK}.json", existing_rec.fields())
    skipped = fork_start.reserve_fork_name(forks.records, forks.socket, "enki", env)
    assert skipped == "enki-fork-8"

    # Unreadable Callboard store: intact counter goes on, missing counter refuses clearly
    cb_path.write_bytes(b"corrupt sqlite")
    cb_path.chmod(0o600)
    third = fork_start.reserve_fork_name(forks.records, forks.socket, "enki", env)
    assert third == "enki-fork-9"

    (forks.records / fork_start.COUNTERS_FILE).unlink()
    with pytest.raises(Refused) as info:
        fork_start.reserve_fork_name(forks.records, forks.socket, "enki", env)
    assert info.value.code == "state_unusable"
    assert "Callboard's store could not be read" in str(info.value)


def test_fork_long_agents_sharing_prefix_share_counter_alternately_and_concurrently(
    forks: Forks,
) -> None:
    env = {"HOME": str(forks.site.home), "PATH": os.environ["PATH"]}
    forks.records.mkdir(mode=0o700, parents=True, exist_ok=True)
    agent_a = "b" * 36 + "1"
    agent_b = "b" * 36 + "2"
    assert len(agent_a) == 37 and len(agent_b) == 37
    prefix = "b" * 24

    n1 = fork_start.reserve_fork_name(forks.records, forks.socket, agent_a, env)
    n2 = fork_start.reserve_fork_name(forks.records, forks.socket, agent_b, env)
    n3 = fork_start.reserve_fork_name(forks.records, forks.socket, agent_a, env)
    assert [n1, n2, n3] == [f"{prefix}-fork-1", f"{prefix}-fork-2", f"{prefix}-fork-3"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(fork_start.reserve_fork_name, forks.records, forks.socket, agent_a, env)
        f2 = pool.submit(fork_start.reserve_fork_name, forks.records, forks.socket, agent_b, env)
        concurrent_names = sorted(f.result() for f in (f1, f2))
    assert concurrent_names == [f"{prefix}-fork-4", f"{prefix}-fork-5"]


def test_claude_fork_transcript_check_matches_nfc_and_utf16_folder_names(
    tmp_path: Path, receipt: Document
) -> None:
    home = Path("/claude-home")
    assert fork_start._claude_native_matches(
        home, Path("/work/cafe\u0301/run"), FORK, home / f"projects/-work-caf--run/{FORK}.jsonl"
    )
    assert fork_start._claude_native_matches(
        home, Path("/work/caf\u00e9/run"), FORK, home / f"projects/-work-caf--run/{FORK}.jsonl"
    )
    assert fork_start._claude_native_matches(
        home, Path("/work/dog\U0001f415/run"), FORK, home / f"projects/-work-dog---run/{FORK}.jsonl"
    )
    assert not fork_start._claude_native_matches(
        home, Path("/work/dog\U0001f415/run"), FORK, home / f"projects/-work-dog--run/{FORK}.jsonl"
    )

    root = tmp_path.resolve()
    cwd = root / "dog\U0001f415"
    cwd.mkdir()
    base_prefix = re.sub(r"[^a-zA-Z0-9]", "-", str(root))
    correct_dir = root / "home/projects" / f"{base_prefix}-dog--"
    correct_dir.mkdir(parents=True)
    correct_native = correct_dir / f"{FORK}.jsonl"
    correct_native.write_text(MARKER)
    parsed = read_receipt(
        io.BytesIO(
            json.dumps({**receipt, "cwd": str(cwd), "native_path": str(correct_native)}).encode()
        )
    )
    assert parsed.native_path == correct_native

    single_dash_dir = root / "home/projects" / f"{base_prefix}-dog-"
    single_dash_dir.mkdir(parents=True)
    wrong_native = single_dash_dir / f"{FORK}.jsonl"
    wrong_native.write_text(MARKER)
    receipt_refusal(
        json.dumps({**receipt, "cwd": str(cwd), "native_path": str(wrong_native)}).encode()
    )
