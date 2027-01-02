import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slimemold.spores.dispatch import transaction

CONTROLLER = """
import sys
from pathlib import Path
from slimemold import cli
from slimemold.commands import common
from slimemold.config import service_policy

common.calling_agent = lambda *_: Path('lead').read_text() if Path('lead').exists() else 'lead'
service_policy.installed_start_decision = lambda: service_policy.StartDecision('allowed', 'fixture')
raise SystemExit(cli.main(sys.argv[1:]))
"""

WORKER_COMMAND = """
import json
import os
import sys
from slimemold import cli
from slimemold.reviews import github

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
import os
import sys
import traceback
from pathlib import Path

from slimemold.runtime.files import replace_file
from slimemold.runtime.self_exit import ancestors, processes

program = Path(sys.argv[0]).name
args = sys.argv[1:]
ok = {"schema_version": 1, "status": "ok"}
PS_SECONDS = 10  # below the 12 seconds Slime Mold waits for a program


def _log_failure(detail: str) -> None:
    with Path("services-stderr.log").open("a") as log:
        log.write(f"[{program} {args}] {detail}\n")


try:
    if program == "gh":
        assert args == ["pr", "view", "42", "--repo", "github.com/example/widgets",
                        "--json", "url,state,mergeCommit"]
        merge = Path("merge-commit")
        oid = merge.read_text().strip() if merge.is_file() else "b" * 40
        print(json.dumps({"url": "https://github.com/example/widgets/pull/42",
                          "state": "MERGED", "mergeCommit": {"oid": oid}}))
        raise SystemExit(0)

    if program == "bellhop" and args[:3] == ["integration", "export", "claude"]:
        assert args[3] == "--to" and len(args) == 5
        if Path("relay-unavailable").exists():
            raise SystemExit(1)
        (Path(args[4]) / "bellhop-mcp.json").write_text(json.dumps({
            "mcpServers": {"bellhop": {"command": "bellhop", "args": ["_relay"]}}
        }))
        raise SystemExit(0)

    if program == "bellhop" and args and args[0] == "send":
        with Path("delivery-log").open("a") as log:
            print(json.dumps(args), file=log)

    info = json.loads(Path("native.json").read_text())
    harness = info.get("harness", "pi")
    agent, sid, pid = (info[key] for key in ("agent", "session", "pid"))
    match program, args:
        case "callboard", ["join", handle] if harness == "claude":
            assert handle == agent and pid in ancestors(os.getpid(), processes(timeout=PS_SECONDS))
            Path("joined").touch()
            reply = {**ok, "handle": agent}
        case "callboard", ["who", "--json"] if Path("without-join").exists() or (harness == "claude" and not Path("joined").exists()):
            reply = {**ok, "participants": [], "you": None, "you_from": None}
        case "callboard", ["who", "--json"]:
            reply = {**ok, "participants": [{"kind": "agent", "handle": agent, "route": sid}],
                     "you": agent, "you_from": "session"}
        case "hooklinesinker", ["sessions", "--json"]:
            report = {"protocol": 1, "remoteHost": None, "running": True, "agent": harness, "phase": info.get("phase", "idle"),
                      "activity": {"subagents": info.get("subagents", 0)},
                      "session": {"id": sid}, "process": {"pid": pid,
                      "startedAt": processes(timeout=PS_SECONDS)[pid].start.isoformat()}}
            reports = [report]
            if harness == "claude" and Path("ambiguous-report").exists():
                reports.append(report)
                Path("ambiguity-observed").touch()
            reply = {"protocol": 1, "problems": [], "sessions": reports}
        case "bellhop", ["whoami", "--json"]:
            reply = {**ok, "session": {"session_id": sid, "harness": harness, "agent": None}}
        case "bellhop", ["agents", "--json"]:
            reply = {**ok, "agents": []}
        case "bellhop", ["sessions", "--session", target, "--json"] if target == sid:
            reply = {**ok, "sessions": [{"session_id": sid, "agent": None, "harness": harness,
                                        "reachable": True, "route": {"pi": "pi-extension",
                                        "claude": "claude-relay"}[harness]}]}
        case "bellhop", ["send", "--key", key, target, body, "--session-only", "--json"] if target == sid:
            if key.startswith("startup-"):
                replace_file(
                    Path("delivery.json"),
                    json.dumps({"key": key, "body": body, "session": target}),
                )
            if Path("start-unavailable").exists():
                raise SystemExit(1)
            state = "confirmed" if Path("start-confirmed").exists() else "pending"
            reply = {**ok, "message": {"state": state, "key": key,
                                      "target": {"kind": "session", "harness": harness, "session_id": sid}}}
        case _:
            raise AssertionError((program, args))
    print(json.dumps(reply))
except SystemExit as exc:
    if exc.code not in (None, 0):
        _log_failure(f"SystemExit({exc.code!r})")
    raise
except BaseException:
    _log_failure(traceback.format_exc())
    raise
"""


def shim(path: Path, shell: str) -> None:
    path.write_text(f"#!/bin/sh\n{shell}\n")
    path.chmod(0o700)


def wait_until(predicate: Callable[[], bool], seconds: int = 30) -> None:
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
    python: str = sys.executable

    def explained(self, message: str) -> str:
        log = self.path / "services-stderr.log"
        details = log.read_text() if log.exists() else ""
        return f"{message}\n--- services stderr ---\n{details}" if details else message

    def controller(self, *args: str, ok: bool = True) -> dict[str, Any]:
        result = subprocess.run(
            [self.python, "-I", "-c", CONTROLLER, *args],
            cwd=self.path,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == (0 if ok else 1), self.explained(result.stderr)
        return document(result.stdout) if ok else {"error": result.stderr or result.stdout}

    def worker(self, *args: str, ok: bool = True) -> dict[str, Any]:
        staged, command, reply = (
            self.path / name for name in ("command.tmp", "command.json", "reply.json")
        )
        staged.write_text(json.dumps(args))
        staged.replace(command)
        wait_until(reply.exists)
        payload = json.loads(reply.read_text())
        reply.unlink()
        assert isinstance(payload, list) and len(payload) in (3, 4)
        status, stdout, stderr = payload[:3]
        if len(payload) == 4:
            meta = payload[3]
            assert isinstance(meta, dict) and set(meta) == {"signal", "error"}
            sig, err = meta["signal"], meta["error"]
        else:
            sig = err = None
        expected = 0 if ok else 1
        if status != expected or sig is not None or err is not None:
            parts = [f"status={status!r}"]
            if sig is not None:
                parts.append(f"signal={sig!r}")
            if err is not None:
                parts.append(f"error={err!r}")
            detail = ": ".join(part for part in (", ".join(parts), stdout, stderr) if part)
            raise AssertionError(self.explained(detail))
        assert isinstance(stdout, str) and isinstance(stderr, str)
        return document(stdout) if ok else {"error": stderr}

    def json(self, file: str) -> dict[str, Any]:
        return document((self.path / file).read_text())


LAUNCH_WRITER = re.compile(
    r" -I -m slimemold\.launch_records (?:start|session|end) \S+ [0-9a-f]{32} (\d+) (\d+)(?: \S+)?$"
)


def launch_writer_owners(f: Fleet) -> set[str]:
    owners: set[str] = set()
    for record in (f.state / "launches").glob("*.json"):
        data = json.loads(record.read_text())
        owners |= {str(data[side]["pid"]) for side in ("owner", "child") if data[side]}
    if (f.path / "native.json").exists():
        owners.add(str(f.json("native.json")["pid"]))
    return owners


def running_launch_writers(owners: set[str]) -> bool:
    # With no pid to scope by, any writer counts.
    listing = subprocess.run(
        ["ps", "-axww", "-o", "command="],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    writers = filter(None, map(LAUNCH_WRITER.search, listing.splitlines()))
    return any(not owners or owners & set(writer.groups()) for writer in writers)


def stop_fleet(f: Fleet) -> None:
    (f.path / "stop").touch()
    wait_until(lambda: not list(f.runtime.glob("*.tmux")))
    # The launch-record writers are detached from the sessions that spawned them.
    if (f.path / "launches").exists():
        owners = launch_writer_owners(f)
        wait_until(lambda: not running_launch_writers(owners))


def fail_before_join(f: Fleet, profile: str) -> str:
    (f.path / "without-join").touch()
    request = dispatch(f, profile)
    attempt = str(f.controller("spore", "start", request)["attempt"])
    wait_until(
        lambda: (
            (f.path / "native.json").is_file() and bool(list((f.state / "launches").glob("*.json")))
        )
    )
    assert f.controller("spore", "start", request)["state"] == "waiting"
    assert (
        "expected a ready dispatch attempt"
        in f.controller("spore", "retire", attempt, ok=False)["error"]
    )
    with transaction(f.state, initialize=False) as db:
        db.execute(
            "UPDATE attempt_readiness SET deadline=? WHERE attempt_id=?",
            (int(time.time()) - 1, attempt),
        )
    f.controller("spore", "start", request, ok=False)
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT session,failure FROM attempt_readiness WHERE attempt_id=?", (attempt,)
        ).fetchone() == (None, "no verified join by deadline")
    return attempt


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


def prepare_fleet(path: Path, tmux: str, harness: str, home: str, profiles: str) -> Fleet:
    bins, config, state, runtime = (path / name for name in ("bin", "config", "state", "run"))
    for folder in (
        bins,
        config / "slimemold",
        config / "bellhop",
        path / "agents/spores",
        path / home,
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
    (path / "worker-command.py").write_text(WORKER_COMMAND)
    (path / "agents/AGENTS.md").write_text("Fleet rules.\n")
    (path / "agents/spores/AGENTS.md").write_text("Worker role.\n")
    (path / "agents/spores/profiles.toml").write_text(profiles)
    (config / "slimemold/config.toml").write_text(
        'agents_dir="../../agents"\nprompt_dir="prompts"\nwrapper_dir="../../bin"\n'
        'bellhop_config="../bellhop/config.toml"\ndefault_cwd="../.."\n[homes]\n'
        f'{harness}="../../{home}"\n'
    )
    for program in ("gh", "bellhop", "callboard", "hooklinesinker"):
        executable = bins / program
        executable.write_text(f"#!{sys.executable} -I\n{SERVICES}")
        executable.chmod(0o700)
    return Fleet(path, config, state / "slimemold/clock", runtime, env)
