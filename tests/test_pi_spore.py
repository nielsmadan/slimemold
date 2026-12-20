import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from dispatch_fixture import Worker, finish_worker
from slimemold.attempt_shutdown import request_shutdown
from slimemold.dispatch import begin_attempt, transaction
from slimemold.self_exit import processes

URL = "https://github.com/example/widgets/pull/42"
MERGE = "b" * 40
MODEL = "fixture/provider-model"
EFFORT = "high"

CONTROLLER = """
import sys
from pathlib import Path
from slimemold import cli, service_policy

cli.calling_agent = lambda: Path('lead').read_text() if Path('lead').exists() else 'lead'
service_policy.installed_start_decision = lambda: service_policy.StartDecision('allowed', 'fixture')
raise SystemExit(cli.main(sys.argv[1:]))
"""

WORKER_COMMAND = """
import json
import os
import sys
from slimemold import cli, github

os.environ['GH_TOKEN'] = 'fixture'
github.post = lambda *_: json.dumps({
    'data': {'repository': {'pullRequest': {
        'author': {'login': 'fixture-dev'}, 'createdAt': '2099-01-01T00:00:00Z'
    }}}
}).encode()
raise SystemExit(cli.main(sys.argv[1:]))
"""

SERVICES = r"""
import json
import sys
from pathlib import Path

from slimemold.self_exit import processes

program = Path(sys.argv[0]).name
args = sys.argv[1:]
ok = {"schema_version": 1, "status": "ok"}
if program == "gh":
    assert args == ["pr", "view", "42", "--repo", "github.com/example/widgets",
                    "--json", "url,state,mergeCommit"]
    print(json.dumps({"url": "https://github.com/example/widgets/pull/42",
                      "state": "MERGED", "mergeCommit": {"oid": "b" * 40}}))
    raise SystemExit(0)

info = json.loads(Path("native.json").read_text())
agent, sid, pid = (info[key] for key in ("agent", "session", "pid"))
match program, args:
    case "callboard", ["who", "--json"]:
        reply = {**ok, "participants": [{"kind": "agent", "handle": agent, "route": sid}],
                 "you": agent, "you_from": "session"}
    case "hooklinesinker", ["sessions", "--json"]:
        report = {"protocol": 1, "remoteHost": None, "running": True, "agent": "pi",
                  "session": {"id": sid}, "process": {"pid": pid,
                  "startedAt": processes()[pid].start.isoformat()}}
        reply = {"protocol": 1, "problems": [], "sessions": [report]}
    case "bellhop", ["whoami", "--json"]:
        reply = {**ok, "session": {"session_id": sid, "harness": "pi", "agent": None}}
    case "bellhop", ["agents", "--json"]:
        reply = {**ok, "agents": []}
    case "bellhop", ["sessions", "--session", target, "--json"] if target == sid:
        reply = {**ok, "sessions": [{"session_id": sid, "agent": None, "harness": "pi",
                                    "reachable": True, "route": "pi-extension"}]}
    case "bellhop", ["send", "--key", key, target, body, "--json"] if target == sid:
        Path("delivery.json").write_text(json.dumps({"key": key, "body": body, "session": target}))
        if not Path("start-confirmed").exists():
            raise SystemExit(1)
        reply = {**ok, "message": {"state": "confirmed", "key": key,
                                  "target": {"kind": "session", "harness": "pi", "session_id": sid}}}
    case _:
        raise AssertionError((program, args))
print(json.dumps(reply))
"""


def shim(path: Path, shell: str) -> None:
    path.write_text(f"#!/bin/sh\n{shell}\n")
    path.chmod(0o700)


def wait_until(predicate: Callable[[], bool], seconds: int = 12) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.025)


def document(value: str) -> dict[str, Any]:
    result = json.loads(value)
    assert isinstance(result, dict)
    return result


@dataclass(frozen=True)
class Fleet:
    path: Path
    config: Path
    state: Path
    runtime: Path
    env: dict[str, str]

    def controller(self, *args: str, ok: bool = True) -> dict[str, Any]:
        result = subprocess.run(
            [sys.executable, "-I", "-c", CONTROLLER, *args],
            cwd=self.path,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == (0 if ok else 1), result.stderr
        return document(result.stdout) if ok else {"error": result.stderr}

    def worker(self, *args: str) -> dict[str, Any]:
        staged, command, reply = (
            self.path / name for name in ("command.tmp", "command.json", "reply.json")
        )
        staged.write_text(json.dumps(args))
        staged.replace(command)
        wait_until(reply.exists)
        status, stdout, stderr = json.loads(reply.read_text())
        reply.unlink()
        assert status == 0, stderr
        return document(stdout)

    def json(self, file: str) -> dict[str, Any]:
        return document((self.path / file).read_text())


@pytest.fixture
def fleet() -> Iterator[Fleet]:
    node, tmux = shutil.which("node"), shutil.which("tmux")
    if not node or not tmux:
        pytest.skip("Pi spore fixture needs Node and tmux")
    with tempfile.TemporaryDirectory(prefix="pi-spore-", dir="/tmp") as directory:
        path = Path(directory).resolve()
        bins, config, state, runtime = (path / name for name in ("bin", "config", "state", "run"))
        for folder in (
            bins,
            config / "slimemold",
            config / "bellhop",
            path / "agents/spores",
            path / "pi/agent",
        ):
            folder.mkdir(parents=True)
        env = {
            "PATH": os.pathsep.join((str(bins), str(Path(tmux).parent), os.defpath)),
            "HOME": str(path),
            "XDG_STATE_HOME": str(state),
            "XDG_CONFIG_HOME": str(config),
            "BELLHOP_RUNTIME_DIR": str(runtime),
            "TERM": "xterm-256color",
            "FIXTURE_EXTRA": "fixture canary",
        }
        version = subprocess.check_output(
            [node, "--version"], env=env, text=True, timeout=3
        ).strip()
        if tuple(map(int, version.removeprefix("v").split(".")[:2])) < (22, 18):
            pytest.skip("Pi spore fixture needs Node 22.18 or newer")
        (path / "worker-command.py").write_text(WORKER_COMMAND)
        (path / "agents/AGENTS.md").write_text("Fleet rules.\n")
        (path / "agents/spores/AGENTS.md").write_text("Worker role.\n")
        (path / "agents/spores/profiles.toml").write_text(
            f'[normal]\nharness="pi"\nmodel="{MODEL}"\neffort="{EFFORT}"\n'
        )
        (config / "slimemold/config.toml").write_text(
            'agents_dir="../../agents"\nprompt_dir="prompts"\nwrapper_dir="../../bin"\n'
            'bellhop_config="../bellhop/config.toml"\ndefault_cwd="../.."\n[homes]\npi="../../pi/agent"\n'
        )
        (config / "slimemold/poll.toml").write_text(
            'dev="fixture-dev"\nmaintainer="fixture-maintainer"\nalerts_room="alerts"\n'
            '[repo."example/widgets"]\nlead="lead"\nreview="maintainer"\n'
        )
        for program in ("gh", "bellhop", "callboard", "hooklinesinker"):
            executable = bins / program
            executable.write_text(f"#!{sys.executable} -I\n{SERVICES}")
            executable.chmod(0o700)
        shim(
            bins / "fixture-python",
            """
if [ "$2" = "-m" ] && [ "$3" = "slimemold.pi_shutdown" ] && [ "$#" = 7 ]; then
    touch ack-attempted
    [ -f ack-allowed ] || exit 1
fi
exec """
            + shlex.quote(sys.executable)
            + ' "$@"',
        )
        adapter = Path(__file__).resolve().parents[1] / "src/slimemold/adapters/pi.ts"
        node_fixture = Path(__file__).with_name("pi-spore-fixture.mjs").resolve()
        shim(
            bins / "fleet-pi",
            'printf "launched\\n" >> launches\n'
            "export SLIMEMOLD_LAUNCH_ID=" + uuid4().hex + "\n"
            'export SLIMEMOLD_LAUNCH_AGENT="$(basename "$3" .md)"\n'
            "export SLIMEMOLD_PYTHON=" + shlex.quote(str(bins / "fixture-python")) + "\n"
            "exec " + shlex.join((node, str(node_fixture), str(adapter), sys.executable)) + ' "$@"',
        )
        f = Fleet(path, config, state / "slimemold/clock", runtime, env)
        try:
            yield f
        finally:
            (path / "stop").touch()
            wait_until(lambda: not list(runtime.glob("*.tmux")))


def dispatch(f: Fleet, profile: str = "normal") -> str:
    (f.path / "brief.md").write_text("A quote ' and a semicolon ;\nBoth literal.")
    return str(
        f.controller(
            "dispatch",
            "--project",
            "widgets",
            "--task",
            "title",
            "--profile",
            profile,
            "--brief",
            "brief.md",
        )["receipt"]
    )


@pytest.mark.parametrize("unsupported", [False, True])
def test_an_unavailable_profile_does_not_spawn(fleet: Fleet, *, unsupported: bool) -> None:
    if unsupported:
        (fleet.path / "agents/spores/profiles.toml").write_text(
            '[normal]\nharness="claude"\nmodel="example"\neffort="low"\n'
        )
        receipt = dispatch(fleet)
        expected = "unsupported spore start harness: claude"
    else:
        receipt = dispatch(fleet, "missing")
        expected = "unknown or invalid dispatch profile: missing"
    for _ in range(2):
        result = fleet.controller("spore", "start", receipt, ok=False)
        assert expected in result["error"]
    with transaction(fleet.state, initialize=False, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone() == (1,)
        assert (
            db.execute("SELECT name FROM sqlite_schema WHERE name='attempt_starts'").fetchone()
            is None
        )
    assert not (fleet.path / "launches").exists()


def finish_pi(f: Fleet, attempt: str) -> str:
    assert f.worker("spore", "claim", URL) == {
        "attempt": attempt,
        "repo": "example/widgets",
        "number": 42,
        "status": "claimed",
    }
    f.controller("spore", "accept", attempt, "--merged", URL)
    finish = (
        "spore",
        "finish",
        "--merged",
        URL,
        MERGE,
        "--summary",
        f"Pi fixture {MODEL} {EFFORT}",
    )
    result = f.worker(*finish)
    assert f.worker(*finish) == result
    return str(result["receipt"])


def start_pi(f: Fleet) -> tuple[str, str, int]:
    request = dispatch(f)
    start = f.controller("spore", "start", request)
    assert start["state"] == "waiting"
    attempt = start["attempt"]
    sid = str(UUID(attempt))
    wait_until(
        lambda: (
            (f.path / "native.json").is_file() and bool(list((f.state / "launches").glob("*.json")))
        )
    )
    info = f.json("native.json")
    assert (info["session"], info["model"], info["effort"]) == (sid, MODEL, EFFORT)
    assert (info["tty"], info["inherited"]) == (True, False)
    assert Path(info["home"]).resolve() == f.path / "pi/agent"
    assert Path(info["role"]).name == f"spore-{attempt}.md"
    assert (f.path / "brief.md").read_text() in info["brief"]
    assert "Worker role." in Path(info["role"]).read_text()

    (f.config / "slimemold/config.toml").unlink()
    error = f.controller("spore", "start", request, ok=False)
    assert "bellhop" in error["error"]
    delivery = f.json("delivery.json")
    assert delivery["session"] == sid
    challenge = delivery["body"].split()[-1].removesuffix(".")
    assert f.worker("spore", "answer", attempt, challenge)["state"] == "waiting"
    (f.path / "start-confirmed").touch()
    ready = f.controller("spore", "start", request)
    assert (ready["attempt"], ready["state"], ready["session"]) == (attempt, "ready", sid)
    assert f.json("delivery.json") == delivery
    assert (f.path / "launches").read_text() == "launched\n"

    return str(attempt), sid, int(info["pid"])


def check_unrelated_parent(f: Fleet, sid: str) -> None:
    with transaction(f.state, initialize=False, read_only=True) as db:
        agent, token = db.execute("SELECT agent, token FROM attempt_starts").fetchone()
        launch_id = db.execute(
            "SELECT launch_id FROM attempt_launches WHERE agent=?", (agent,)
        ).fetchone()[0]
    assert token == UUID(sid).hex
    attempted = subprocess.run(
        [sys.executable, "-I", "-m", "slimemold.pi_shutdown", agent, launch_id, sid],
        cwd=f.path,
        env=f.env,
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    assert attempted.stdout == ""


def queue_stale_close(f: Fleet, pid: int, monkeypatch: pytest.MonkeyPatch) -> str:
    earlier = processes()[pid].start - timedelta(seconds=1)
    with monkeypatch.context() as patch:
        stale = Worker(f.state, "pi", patch, task="stale", first_process=(pid, earlier))
        receipt = finish_worker(stale, patch)
        assert request_shutdown(f.state, receipt) == "requested"
    return receipt


def start_transition(f: Fleet, event: str) -> str:
    for name in ("before.json", "allow-transition", "transition-result.json"):
        (f.path / name).unlink(missing_ok=True)
    target = str(uuid4())
    staged = f.path / "transition.tmp"
    staged.write_text(json.dumps({"event": event, "target": target}))
    staged.replace(f.path / "transition.json")
    wait_until((f.path / "before.json").is_file)
    assert f.json("before.json")["event"] == event
    return target


def allow_transition(f: Fleet) -> dict[str, Any]:
    (f.path / "allow-transition").touch()
    wait_until((f.path / "transition-result.json").is_file)
    return f.json("transition-result.json")


def finish_queued_close(f: Fleet, attempt: str, sid: str, pid: int, close: tuple[str, ...]) -> None:
    assert (f.path / "shutdowns").read_text() == sid + "\n"
    assert f.controller(*close)["state"] == "requested"
    records = set((f.state / "launches").glob(f"spore-{attempt}.*"))
    assert len(records) == 1
    (f.path / "reload").touch()
    wait_until((f.path / "reloaded.json").is_file)
    assert f.json("reloaded.json") == {"session": sid, "agentInEnv": False, "launchIdInEnv": False}
    start_transition(f, "session_before_switch")
    assert allow_transition(f) == {"cancelled": True, "session": sid}
    (f.path / "ack-allowed").touch()
    wait_until(lambda: f.controller(*close)["state"] == "accepted")
    assert pid in processes()
    assert (f.path / "shutdowns").read_text() == sid + "\n"
    assert set((f.state / "launches").glob(f"spore-{attempt}.*")) == records
    (f.path / "allow-exit").touch()


@pytest.mark.parametrize("order", ["close-first", "cancel-first", "unexpected-replacement"])
def test_pi_spore_dispatch_through_verified_close(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, *, order: str
) -> None:
    f = fleet
    attempt, sid, pid = start_pi(f)
    receipt = finish_pi(f, attempt)
    close = ("spore", "close", receipt)
    stale = queue_stale_close(f, pid, monkeypatch)
    (f.path / "lead").write_text("other")
    assert "only the dispatching lead" in f.controller(*close, ok=False)["error"]
    (f.path / "lead").unlink()

    if order == "unexpected-replacement":
        staged = f.path / "switch.tmp"
        staged.write_text(str(uuid4()))
        staged.replace(f.path / "switch")
    event = "session_before_fork" if order == "close-first" else "session_before_switch"
    target = start_transition(f, event)
    if order == "cancel-first":
        assert allow_transition(f) == {"cancelled": True, "session": sid}
    elif order == "unexpected-replacement":
        assert allow_transition(f) == {"cancelled": False, "session": target}

    assert f.controller(*close)["state"] == "requested"
    check_unrelated_parent(f, sid)
    (f.path / "idle").touch()
    if order == "unexpected-replacement":
        time.sleep(5.5)
        assert f.controller(*close)["state"] == "requested"
        assert not (f.path / "shutdowns").exists()
        (f.path / "stop").touch()
    else:
        wait_until((f.path / "ack-attempted").exists)
        if order == "close-first":
            assert allow_transition(f) == {"cancelled": True, "session": sid}
        assert "must stay in its original native session" in (f.path / "notifications").read_text()
        finish_queued_close(f, attempt, sid, pid, close)

    wait_until(lambda: f.controller(*close)["state"] == "exited")
    assert f.controller(*close)["receipt"] == receipt
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT accepted FROM attempt_shutdowns WHERE finish_receipt=?", (stale,)
        ).fetchone() == (0,)
    wait_until(lambda: not list(f.runtime.glob("*.tmux")))


def test_a_stale_pi_socket_can_be_cleared_before_launch(fleet: Fleet) -> None:
    receipt = dispatch(fleet)
    attempt = begin_attempt(fleet.state, receipt).id
    fleet.runtime.mkdir(mode=0o700)
    stale = fleet.runtime / f"pi-spore-{attempt}.tmux"
    stale.write_text("fixture obstruction")
    try:
        error = fleet.controller("spore", "start", receipt, ok=False)
        assert "Pi terminal socket already exists" in error["error"]
    finally:
        stale.unlink()
    start = fleet.controller("spore", "start", receipt)
    assert (start["attempt"], start["state"]) == (attempt, "waiting")
    wait_until((fleet.path / "native.json").is_file)
    assert (fleet.path / "launches").read_text() == "launched\n"
