import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from adapters.pi.test_pi_spore import EFFORT, MODEL
from fixtures.dispatch_cli_fixture import (
    CONTROLLER,
    Fleet,
    launch_writer_owners,
    prepare_fleet,
    running_launch_writers,
    shim,
    wait_until,
)
from fixtures.launch_fixture import build_runtime
from fixtures.non_temp import non_temp_dir
from slimemold.jobs import runner as job_runner
from slimemold.jobs import store as job_store
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.runtime.self_exit import processes as read_processes
from slimemold.spores import attempt_members, attempt_snapshot, dispatch

pytestmark = pytest.mark.host_capability

EXPECTED_TABLES: dict[str, set[str]] = {
    "requests": {"project", "task", "lead", "profile", "brief", "receipt"},
    "request_callers": {"receipt", "dispatched_at", "harness", "model", "effort"},
    "request_choices": {"receipt", "level", "subscription", "priority", "reason"},
    "attempts": {"receipt", "attempt_id"},
    "attempt_starts": {"attempt_id", "agent", "harness", "token"},
    "attempt_roots": {"attempt_id", "role", "pid", "started_at"},
    "attempt_launches": {"attempt_id", "agent", "harness", "launch_id"},
    "attempt_processes": {"attempt_id", "role", "part", "nonce", "pid", "started_at"},
    "attempt_readiness": {
        "attempt_id",
        "deadline",
        "challenge",
        "session",
        "delivered",
        "answered",
        "failure",
    },
    "attempt_start_notices": {"attempt_id", "message_id"},
    "attempt_start_engines": {"attempt_id", "model", "effort"},
    "attempt_start_identities": {"attempt_id", "session"},
    "attempt_sandbox_wrappers": {"attempt_id", "role", "pid", "started_at"},
    "attempt_checkouts": {
        "attempt_id",
        "root",
        "repository",
        "launcher_digest",
        "root_device",
        "root_inode",
        "device",
        "inode",
        "state",
    },
    "attempt_finishes": {"attempt_id", "receipt", "report"},
    "attempt_shutdowns": {"finish_receipt", "accepted"},
    "attempt_exits": {"finish_receipt"},
    "attempt_exit_times": {"finish_receipt", "exited_at"},
}


@dataclass(frozen=True)
class JobFleet:
    fleet: Fleet
    origin: Path
    seed: Path
    checkout_root: Path
    outside: Path
    config_path: Path
    result_dir: Path
    tmux: str
    gadgets_origin: Path = Path("/nonexistent")
    gadgets_seed: Path = Path("/nonexistent")

    def tick(self, *extra: str, ok: bool = True) -> dict[str, Any]:
        args = (
            "tick",
            "--config",
            str(self.config_path),
            "--state-dir",
            str(self.fleet.state),
            *extra,
        )
        result = subprocess.run(
            [self.fleet.python, "-I", "-c", CONTROLLER, *args],
            cwd=self.fleet.path,
            env=self.fleet.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == (0 if ok else 1), self.fleet.explained(result.stderr)
        return {"stdout": result.stdout, "stderr": result.stderr, "returncode": result.returncode}

    def job_json(self, *args: str, expected_exit: int = 0) -> dict[str, Any]:
        result = subprocess.run(
            [
                self.fleet.python,
                "-I",
                "-c",
                CONTROLLER,
                "job",
                *args,
                "--config",
                str(self.config_path),
                "--state-dir",
                str(self.fleet.state),
                "--json",
            ],
            cwd=self.fleet.path,
            env=self.fleet.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == expected_exit, f"{result.stdout}\n{result.stderr}"
        data = json.loads(result.stdout)
        assert isinstance(data, dict)
        return data

    def spore_list(self) -> list[dict[str, Any]]:
        result = self.fleet.controller(
            "spore", "list", "--state-dir", str(self.fleet.state), "--json"
        )
        dispatches = result["dispatches"]
        assert isinstance(dispatches, list)
        return dispatches

    def log_entries(self) -> list[dict[str, Any]]:
        result = self.fleet.controller("log", "--state-dir", str(self.fleet.state), "--json")
        entries = result["entries"]
        assert isinstance(entries, list)
        return entries

    def alerts(self) -> list[dict[str, Any]]:
        path = self.fleet.path / "alerts.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def deliveries(self) -> list[list[str]]:
        path = self.fleet.path / "delivery-log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def write_job(
        self, name: str, manifest: str, brief: str = "Run the autonomous fixture job.\n"
    ) -> Path:
        folder = self.fleet.path / "agents/jobs" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "job.toml").write_text(manifest, encoding="utf-8")
        if brief:
            (folder / "brief.md").write_text(brief, encoding="utf-8")
        return folder

    def runs_for(self, job: str) -> list[dict[str, Any]]:
        return list(self.job_json("show", job)["runs"])

    def latest_run(self, job: str) -> dict[str, Any] | None:
        runs = self.runs_for(job)
        return runs[0] if runs else None

    def clear_turn_files(self) -> None:
        for name in (
            "native.json",
            "delivery.json",
            "delivery-log",
            "shutdowns",
            "allow-exit",
            "idle",
            "start-confirmed",
            "sandbox-cwd",
            "command.json",
            "command.used",
            "reply.json",
            "stop",
        ):
            (self.fleet.path / name).unlink(missing_ok=True)

    def startup_diagnostics(self, run_id: str) -> str:
        native = (self.fleet.path / "native.json").is_file()
        delivered = (self.fleet.path / "delivery.json").is_file()
        records = len(list((self.fleet.state / "launches").glob("*.json")))
        snapshot = attempt_snapshot.read_snapshot(self.fleet.state, include_jobs=True)
        attempts = snapshot["attempts"] if snapshot is not None else "unavailable"
        with dispatch.transaction(self.fleet.state, initialize=False, read_only=True) as db:
            run = job_store.get_run(db, run_id)
        return self.fleet.explained(
            f"startup still incomplete after 60s: native={native}, delivery={delivered}, "
            f"launch records={records}, run={run}, attempts={attempts}"
        )

    def answer_startup_and_wait_running(self, run_id: str) -> tuple[str, str, dict[str, Any]]:
        try:
            wait_until(
                lambda: (
                    (self.fleet.path / "native.json").is_file()
                    and (self.fleet.path / "delivery.json").is_file()
                    and bool(list((self.fleet.state / "launches").glob("*.json")))
                ),
                seconds=60,
            )
        except AssertionError as exc:
            raise AssertionError(self.startup_diagnostics(run_id)) from exc
        delivery = self.fleet.json("delivery.json")
        challenge = delivery["body"].split()[-1].removesuffix(".")
        info = self.fleet.json("native.json")
        attempt = _attempt_for_run(self.fleet.state, run_id)
        assert info["session"] == str(UUID(attempt))
        assert self.fleet.worker("spore", "answer", attempt, challenge)["state"] == "waiting"
        (self.fleet.path / "start-confirmed").touch()
        wait_until(lambda: self.job_json("show", run_id)["state"] == "running", seconds=60)
        return attempt, str(info["session"]), info

    def finish_worker_and_wait_terminal(
        self, run_id: str, result_name: str, body: str, *, failed: bool = False
    ) -> dict[str, Any]:
        result_file = self.result_dir / result_name
        result_file.write_text(body, encoding="utf-8")
        args = ["job", "finish", "--result", str(result_file), "--json"]
        if failed:
            args.append("--failed")
        finished = self.fleet.worker(*args)
        assert finished["run_id"] == run_id
        assert finished["outcome"] == ("failed" if failed else "succeeded")
        (self.fleet.path / "idle").touch()
        wait_until((self.fleet.path / "shutdowns").is_file, seconds=60)
        (self.fleet.path / "allow-exit").touch()
        expected = "failed" if failed else "succeeded"
        wait_until(lambda: self.job_json("show", run_id)["state"] == expected, seconds=60)
        return self.job_json("show", run_id)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
        cwd=cwd,
        env={
            "PATH": os.defpath,
            "HOME": str(cwd),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        text=True,
        timeout=10,
    ).strip()


def _install_pi(f: Fleet, node: str, tmux: str, outside: Path) -> None:
    bin_path = f.path / "bin/pi"
    fixture = Path(__file__).resolve().parents[1] / "adapters/pi/pi-spore-fixture.mjs"
    bin_path.write_text(
        f"""#!{f.python} -I
import errno, os, socket, stat, subprocess, sys, time
from pathlib import Path

target = Path({str(f.path)!r})
if (target / "fail-start").exists():
    print("simulated startup failure", file=sys.stderr)
    sys.exit(1)

assert os.environ["FIXTURE_STAGE"] == "injected"
assert "SLIMEMOLD_SPORE_SANDBOX_ATTEMPT" not in os.environ
assert "TMUX" not in os.environ and "TMUX_PANE" not in os.environ
tmux_dir = Path(os.environ["TMUX_TMPDIR"])
assert tmux_dir.parent == Path("/tmp").resolve()
assert stat.S_IMODE(tmux_dir.stat().st_mode) == 0o700
outside = Path({str(outside)!r})
assert subprocess.run(
    ["/bin/rm", "-f", str(outside)], stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
).returncode != 0
assert outside.read_text() == "outside"
try:
    os.kill({os.getpid()}, 0)
except PermissionError as exc:
    assert exc.errno == errno.EPERM
else:
    raise AssertionError("an outside process accepted the signal probe")
arguments = [value for value in sys.argv if value != "--no-approve"]
assert len(arguments) == len(sys.argv) - 1
extension, model, effort, role, sid, message = arguments[2::2] + arguments[-1:]
terminal_socket = target / "run" / ("pi-" + Path(role).stem + ".tmux")
assert terminal_socket.is_socket()
with socket.socket(socket.AF_UNIX) as probe:
    probe.settimeout(3)
    try:
        probe.connect(str(terminal_socket))
    except PermissionError:
        pass
    else:
        raise AssertionError("the worker can connect to the controller's terminal socket")
(target / "sandbox-cwd").write_text(str(Path.cwd()))
gate_all = target / "gate-all"
gate = target / ("gate-" + Path(role).stem)
while (gate_all.exists() or gate.exists()) and not (target / "stop").exists():
    time.sleep(0.05)
os.environ["SLIMEMOLD_PYTHON"] = {f.python!r}
os.chdir(target)
os.execv({node!r}, [{node!r}, {str(fixture)!r}, extension, {f.python!r}, model, effort,
                     role, "--session-id", sid, message])
""",
        encoding="utf-8",
    )
    bin_path.chmod(0o700)


def _install_stagedoor(f: Fleet) -> None:
    stagedoor = f.path / "bin/stagedoor"
    stagedoor.write_text(
        f"""#!{sys.executable} -I
import contextlib
import json, sys
from pathlib import Path

args = sys.argv[1:]
assert len(args) == 7 and args[0] == "send" and args[2] == "--from" and args[4] == "--key" and args[6] == "--json", args
record = {{"room": args[1], "sender": args[3], "key": args[5], "text": sys.stdin.read()}}
with Path({str(f.path / "alerts.jsonl")!r}).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\\n")
print(json.dumps({{"ok": True}}))
""",
        encoding="utf-8",
    )
    stagedoor.chmod(0o700)


def _attempt_for_run(state_dir: Path, run_id: str) -> str:
    with dispatch.transaction(state_dir, initialize=False, read_only=True) as db:
        attempts = job_store.attempts_for_run(db, run_id)
    assert attempts
    return attempts[-1].attempt_id


def _attempt_or_none(state_dir: Path, run_id: str) -> str | None:
    with dispatch.transaction(state_dir, initialize=False, read_only=True) as db:
        attempts = job_store.attempts_for_run(db, run_id)
    return attempts[-1].attempt_id if attempts else None


def _pinned_live(state_dir: Path, attempt_id: str) -> bool:
    with dispatch.transaction(state_dir, initialize=False, read_only=True) as db:
        if not attempt_members.has_ownership_tables(db):
            return False
        launch = attempt_members.stored(db, attempt_id)
    if launch is None:
        return False
    table = processes()
    return any(Generation(pin.pid, pin.started_at).live(table) for pin in launch.processes)


def processes() -> dict[int, Process]:
    return read_processes(timeout=10)


def _safe_processes() -> dict[int, Process] | None:
    try:
        return processes()
    except (OSError, subprocess.SubprocessError):
        return None


def _recorded_watchers(state_dir: Path) -> list[tuple[int, int]]:
    db_path = state_dir / dispatch.NAME
    if not db_path.exists():
        return []
    with dispatch.transaction(state_dir, initialize=False, read_only=True) as db:
        if not dispatch.table_exists(db, "job_runs"):
            return []
        rows = db.execute(
            "SELECT watcher_pid, watcher_started_at FROM job_runs "
            "WHERE watcher_pid IS NOT NULL AND watcher_started_at IS NOT NULL"
        ).fetchall()
    return [(int(pid), int(started)) for pid, started in rows]


def _safe_recorded_watchers(state_dir: Path) -> list[tuple[int, int]] | None:
    try:
        return _recorded_watchers(state_dir)
    except (OSError, sqlite3.Error, ValueError):
        return None


def _live_watchers(state_dir: Path) -> list[tuple[int, int]]:
    table = processes()
    return [w for w in _recorded_watchers(state_dir) if Generation(w[0], w[1]).live(table)]


def _unclaimed_watchers(state_dir: Path) -> list[int] | None:
    try:
        report = subprocess.run(
            ["/bin/ps", "-axww", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    pattern = re.compile(
        rf"^\s*(\d+)\s+.*\s-m\s+slimemold\s+job\s+run\s+\S+\s+--resume\s+[0-9a-f]{{32}}\b"
        rf".*\s--state-dir\s+{re.escape(str(state_dir))}(?:\s|$)"
    )
    pids: list[int] = []
    for line in report.stdout.splitlines():
        match = pattern.match(line)
        if match:
            pids.append(int(match.group(1)))
    return pids


def _live_fleet_watchers(
    state_dir: Path, table: dict[int, Process] | None
) -> list[tuple[int, int]] | None:
    watchers = _safe_recorded_watchers(state_dir)
    if table is None or watchers is None:
        return None
    return [w for w in watchers if Generation(w[0], w[1]).live(table)]


def _signal_pids(pids: list[int], sig: int) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, sig)


def _kill_tmux_sockets(sockets: list[Path], tmux: str, env: dict[str, str]) -> None:
    for sock in sockets:
        subprocess.run(
            [tmux, "-S", str(sock), "-N", "kill-server"],
            env=env,
            capture_output=True,
            timeout=5,
            check=False,
        )


def _cleanup_fleet(f: Fleet, tmux: str) -> None:
    (f.path / "stop").touch()
    deadline = time.monotonic() + 8
    killed: set[tuple[int, int]] = set()
    killed_unclaimed: set[int] = set()
    while time.monotonic() < deadline:
        table = _safe_processes()
        live_watchers = _live_fleet_watchers(f.state, table) or []
        unclaimed = _unclaimed_watchers(f.state) or []
        new_watchers = [w for w in live_watchers if w not in killed]
        _signal_pids([pid for pid, _ in new_watchers], signal.SIGTERM)
        killed.update(new_watchers)
        new_unclaimed = [pid for pid in unclaimed if pid not in killed_unclaimed]
        _signal_pids(new_unclaimed, signal.SIGTERM)
        killed_unclaimed.update(new_unclaimed)
        sockets = list(f.runtime.glob("*.tmux"))
        if not sockets and not live_watchers and not unclaimed:
            break
        if time.monotonic() + 3 > deadline:
            _kill_tmux_sockets(sockets, tmux, f.env)
            _signal_pids([pid for pid, _ in live_watchers] + unclaimed, signal.SIGKILL)
        time.sleep(0.05)
    assert not list(f.runtime.glob("*.tmux"))
    table = _safe_processes()
    live_watchers_after = _live_fleet_watchers(f.state, table)
    if live_watchers_after is not None:
        assert not live_watchers_after
    unclaimed_after = _unclaimed_watchers(f.state)
    if unclaimed_after is not None:
        assert not unclaimed_after
    if table is not None and (f.state / "launches").exists():
        owners = launch_writer_owners(f)
        wait_until(lambda: not running_launch_writers(owners), seconds=5)
    if (f.state / dispatch.NAME).exists():
        with dispatch.transaction(f.state, initialize=False, read_only=True) as db:
            if dispatch.table_exists(db, "attempt_launches"):
                attempt_ids = [
                    str(row[0])
                    for row in db.execute("SELECT attempt_id FROM attempt_launches").fetchall()
                ]
                for aid in attempt_ids:

                    def _gone(target: str = aid) -> bool:
                        return not _pinned_live(f.state, target)

                    wait_until(_gone, seconds=5)


@pytest.fixture(scope="module")
def e2e_runtime(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_runtime(tmp_path_factory.mktemp("jobs-e2e-runtime").resolve() / "installed")


def _configure_sandbox_repo(f: Fleet, storage: Path) -> tuple[Path, Path, Path, Path, Path, Path]:
    base = storage.resolve()
    checkout_root, outside = base / "checkouts", base / "outside"
    checkout_root.mkdir(mode=0o700)
    outside.write_text("outside", encoding="utf-8")
    origin = f.path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "trunk")
    (origin / "README.md").write_text("fixture repo\n", encoding="utf-8")
    _git(origin, "add", "README.md")
    _git(origin, "commit", "-m", "initial")
    seed = f.path / "seed"
    _git(f.path, "clone", "--no-local", str(origin), str(seed))
    gadgets_origin = f.path / "gadgets-origin"
    gadgets_origin.mkdir()
    _git(gadgets_origin, "init", "-b", "trunk")
    (gadgets_origin / "GADGETS.md").write_text("fixture gadgets repo\n", encoding="utf-8")
    _git(gadgets_origin, "add", "GADGETS.md")
    _git(gadgets_origin, "commit", "-m", "initial")
    gadgets_seed = f.path / "gadgets-seed"
    _git(f.path, "clone", "--no-local", str(gadgets_origin), str(gadgets_seed))
    sandbox = f.path / "bin/sandbox"
    rule = (
        "(version 1) (allow default) (deny file-write*) (deny signal) "
        '(allow file-write* (subpath (param "CHECKOUT")) (subpath (param "STATE")) '
        '(subpath (param "TMUXDIR")) (literal "/dev/null") '
        '(regex #"^/dev/(ptmx|ttys[0-9]+)$")) '
        '(deny network-outbound (remote unix-socket (regex #"^/private/tmp/tmux-[^/]+(/|$)"))) '
        f'(deny network-outbound (remote unix-socket (regex #"^{f.runtime}/[^/]*[.]tmux$"))) '
        '(allow process-exec (literal "/bin/ps") (with no-sandbox))'
    )
    shim(
        sandbox,
        f"exec 2>>{shlex.quote(str(f.path / 'services-stderr.log'))}\n"
        'set -eu\n[ "$FIXTURE_STAGE" = injected ]\ncheckout="$1"\nshift\n'
        'exec /usr/bin/sandbox-exec -D "CHECKOUT=$checkout" '
        '-D "TMUXDIR=$TMUX_TMPDIR" '
        f'-D {shlex.quote("STATE=" + str(f.path))} -p {shlex.quote(rule)} "$@"',
    )
    (f.path / "launcher.toml").write_text(
        f"""
[injector]
command = ["/bin/sh", {json.dumps(str(f.path / "inject"))}]
[pi]
home = {json.dumps(str(f.path / "pi/agent"))}
required_secrets = ["FIXTURE_STAGE"]
[spore_sandbox]
root = {json.dumps(str(checkout_root))}
[spore_sandbox.profiles]
normal = [{json.dumps(str(sandbox))}, "{{workdir}}"]
[spore_sandbox.repositories]
widgets = {json.dumps(str(seed))}
gadgets = {json.dumps(str(gadgets_seed))}
""",
        encoding="utf-8",
    )
    return origin, seed, checkout_root, outside, gadgets_origin, gadgets_seed


def _assert_clean_exit(jf: JobFleet, *attempts: str, remove_checkout: bool = True) -> None:
    wait_until(lambda: not list(jf.fleet.runtime.glob("*.tmux")), seconds=10)
    wait_until(lambda: not _live_watchers(jf.fleet.state), seconds=10)
    for attempt in attempts:
        assert not _pinned_live(jf.fleet.state, attempt)
        if remove_checkout:
            assert not (jf.checkout_root / f"spore-{attempt}").exists()


@pytest.fixture
def job_fleet(e2e_runtime: Path) -> Iterator[JobFleet]:
    if sys.platform != "darwin":
        pytest.skip("requires macOS sandbox-exec")
    node, tmux = shutil.which("node"), shutil.which("tmux")
    if node is None or tmux is None:
        pytest.skip("sandboxed Pi fixture requires Node and tmux")
    version = subprocess.check_output([node, "--version"], text=True, timeout=3).strip()
    if tuple(map(int, version.removeprefix("v").split(".")[:2])) < (22, 18):
        pytest.skip("sandboxed Pi fixture requires Node 22.18 or newer")
    with (
        tempfile.TemporaryDirectory(prefix="jobs-e2e-", dir="/tmp") as work,
        non_temp_dir("jobs-checkouts-") as storage,
    ):
        f = prepare_fleet(
            Path(work).resolve(),
            tmux,
            "pi",
            "pi/agent",
            f'[normal]\nharness="pi"\nmodel="{MODEL}"\neffort="{EFFORT}"\n',
        )
        f = replace(f, python=str(e2e_runtime / "bin/python"))
        (f.path / "agents/spores/levels.toml").write_text(
            '[small]\nfixture = "normal"\n', encoding="utf-8"
        )
        (f.path / "agents/jobs").mkdir(parents=True)
        (f.path / "agents/jobs/AGENTS.md").write_text(
            "Autonomous job worker rules.\n", encoding="utf-8"
        )
        result_dir = f.path / "tmp"
        result_dir.mkdir(mode=0o700)
        config_path = f.config / "slimemold/config.toml"
        config_path.write_text(
            'launcher_file = "../../launcher.toml"\n'
            'schedule_file = "schedule.jsonl"\n' + config_path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (f.config / "slimemold/schedule.jsonl").write_text(
            "# Generated by slimemold sync\n", encoding="utf-8"
        )
        (f.config / "slimemold/alerts.toml").write_text('room = "alerts"\n', encoding="utf-8")
        (f.config / "bellhop/config.toml").write_text("", encoding="utf-8")
        (f.path / "inject").write_text(
            'export FIXTURE_STAGE=injected\nexec "$@"\n', encoding="utf-8"
        )
        bindings = binding_store(f.env)
        bindings.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(bindings)) as bdb:
            bdb.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            bdb.execute("INSERT INTO meta VALUES ('schema_version', '4')")
            bdb.execute(
                "CREATE TABLE bindings ("
                "agent TEXT PRIMARY KEY, harness TEXT NOT NULL, state TEXT NOT NULL, "
                "session_id TEXT, tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, "
                "process_started_at TEXT)"
            )
            bdb.commit()
        bindings.chmod(0o600)
        origin, seed, checkout_root, outside, gadgets_origin, gadgets_seed = (
            _configure_sandbox_repo(f, Path(storage))
        )
        _install_pi(f, node, tmux, outside)
        _install_stagedoor(f)
        f = replace(f, env={**f.env, "TMPDIR": str(result_dir)})
        jf = JobFleet(
            f,
            origin,
            seed,
            checkout_root,
            outside,
            config_path,
            result_dir,
            tmux,
            gadgets_origin,
            gadgets_seed,
        )
        try:
            yield jf
        finally:
            _cleanup_fleet(f, tmux)


def test_scheduled_job_lifecycle_and_last_result_handoff(job_fleet: JobFleet) -> None:
    jf = job_fleet
    jf.write_job(
        "nightly",
        'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "* * * * *"\n',
        "Check widget status and write a summary.\n",
    )
    jf.tick("--apply")
    wait_until(lambda: jf.latest_run("nightly") is not None, seconds=10)
    run1 = jf.latest_run("nightly")
    assert run1 is not None
    run1_id = str(run1["run_id"])
    attempt1, sid1, info1 = jf.answer_startup_and_wait_running(run1_id)
    checkout1 = jf.checkout_root / f"spore-{attempt1}"
    assert (jf.fleet.path / "sandbox-cwd").read_text(encoding="utf-8") == str(checkout1)
    assert "Autonomous job worker rules." in Path(info1["role"]).read_text(encoding="utf-8")
    assert "Job nightly" in info1["brief"]
    assert "Check widget status" in info1["brief"]
    assert "from lead" not in info1["brief"]
    assert "Last result file:" not in info1["brief"]
    assert any(
        entry[2] == f"start-{attempt1}"
        and entry[3] == sid1
        and "Send your plan to your lead" not in entry[4]
        for entry in jf.deliveries()
    )

    detail1 = jf.finish_worker_and_wait_terminal(run1_id, "run1.md", "First run ok.\n")
    result1_path = detail1["result_path"]
    assert isinstance(result1_path, str) and Path(result1_path).read_text() == "First run ok.\n"
    assert detail1["result"] == "First run ok.\n"
    _assert_clean_exit(jf, attempt1)
    assert jf.outside.read_text(encoding="utf-8") == "outside"
    assert jf.alerts() == []

    listed = {item["name"]: item for item in jf.job_json("list")["jobs"]}
    assert listed["nightly"]["status"] == "ok"
    assert listed["nightly"]["last_run"]["state"] == "succeeded"
    assert listed["nightly"]["last_run"]["result_path"] == result1_path
    assert "result" not in listed["nightly"]["last_run"]
    shown_nightly = jf.job_json("show", "nightly")
    assert "result" not in shown_nightly["runs"][0]
    assert shown_nightly["runs"][0]["result_path"] == result1_path

    [spore] = jf.spore_list()
    assert (spore["kind"], spore["job"], spore["job_run"], spore["outcome"]) == (
        "job",
        "nightly",
        run1_id,
        "succeeded",
    )
    assert isinstance(spore["exited_at"], int)

    jf.clear_turn_files()
    _backdate_schedule_slot(jf.fleet.state, "nightly", run1_id)
    jf.tick("--apply")
    wait_until(lambda: len(jf.runs_for("nightly")) == 2, seconds=10)
    run2 = jf.latest_run("nightly")
    assert run2 is not None
    run2_id = str(run2["run_id"])
    assert run2_id != run1_id
    attempt2, _sid2, info2 = jf.answer_startup_and_wait_running(run2_id)
    assert f"Last result file: {result1_path}" in info2["brief"]
    detail2 = jf.finish_worker_and_wait_terminal(run2_id, "run2.md", "Second run ok.\n")
    assert detail2["state"] == "succeeded"
    _assert_clean_exit(jf, attempt2)
    assert jf.alerts() == []
    assert any(
        entry["action"] == "job-finished"
        and entry["outcome"] == "succeeded"
        and entry["outcome_class"] == "ok"
        for entry in jf.log_entries()
    )


def test_triggered_job_hands_over_items_and_ignores_repeats(job_fleet: JobFleet) -> None:
    jf = job_fleet
    trigger_script = jf.fleet.path / "emit-items.py"
    trigger_script.write_text(
        "from pathlib import Path\n"
        "with (Path.home() / 'trigger-runs').open('a', encoding='utf-8') as log:\n"
        "    log.write('run\\n')\n"
        "print((Path.home() / 'trigger-items.json').read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    items = [{"id": "item-1", "title": "check"}]
    (jf.fleet.path / "trigger-items.json").write_text(json.dumps(items), encoding="utf-8")
    jf.write_job(
        "watcher",
        f'level = "small"\nproject = "widgets"\nlimit = 5\n'
        f"[trigger]\n"
        f"command = [{json.dumps(sys.executable)}, '-I', {json.dumps(str(trigger_script))}]\n"
        f"every = 1\n",
        "Inspect the triggered items.\n",
    )
    jf.tick("--apply")
    wait_until(lambda: jf.latest_run("watcher") is not None, seconds=10)
    run = jf.latest_run("watcher")
    assert run is not None
    run_id = str(run["run_id"])
    attempt, _sid, info = jf.answer_startup_and_wait_running(run_id)
    run_detail = jf.job_json("show", run_id)
    input_path = run_detail["input_path"]
    assert isinstance(input_path, str)
    assert f"Trigger input file: {input_path}" in info["brief"]
    assert json.loads(Path(input_path).read_text(encoding="utf-8")) == items

    detail = jf.finish_worker_and_wait_terminal(run_id, "trigger.md", "Handled item-1.\n")
    assert detail["state"] == "succeeded"
    _assert_clean_exit(jf, attempt)
    assert jf.alerts() == []

    with job_store.job_transaction(jf.fleet.state, initialize=False) as db:
        db.execute(
            "UPDATE job_trigger_state SET last_checked_at = ? WHERE job = ?",
            (int(time.time()) - 120, "watcher"),
        )
    jf.tick("--apply")
    assert (jf.fleet.path / "trigger-runs").read_text(encoding="utf-8") == "run\nrun\n"
    assert len(jf.runs_for("watcher")) == 1
    assert jf.alerts() == []


def test_over_limit_warns_once_then_force_ends_and_alerts_once(job_fleet: JobFleet) -> None:
    jf = job_fleet
    jf.write_job(
        "slowpoke",
        'level = "small"\nproject = "widgets"\nlimit = 1\ncron = "* * * * *"\n',
        "Take longer than the limit.\n",
    )
    jf.tick("--apply")
    wait_until(lambda: jf.latest_run("slowpoke") is not None, seconds=10)
    run = jf.latest_run("slowpoke")
    assert run is not None
    run_id = str(run["run_id"])
    attempt, sid, _info = jf.answer_startup_and_wait_running(run_id)
    assert _pinned_live(jf.fleet.state, attempt)

    with job_store.job_transaction(jf.fleet.state, initialize=False) as db:
        db.execute(
            "UPDATE job_runs SET started_at = ? WHERE run_id = ?",
            (int(time.time()) - 65, run_id),
        )

    def _warned() -> bool:
        with dispatch.transaction(jf.fleet.state, initialize=False, read_only=True) as db:
            found = job_store.get_run(db, run_id)
        return found is not None and found.warned_at is not None

    wait_until(_warned, seconds=15)
    warnings = [
        entry for entry in jf.deliveries() if entry[2] == f"job-limit-{run_id}" and entry[3] == sid
    ]
    assert len(warnings) == 1

    with job_store.job_transaction(jf.fleet.state, initialize=False) as db:
        db.execute(
            "UPDATE job_runs SET warned_at = ? WHERE run_id = ?",
            (int(time.time()) - (job_runner.GRACE_SECONDS + 5), run_id),
        )
    wait_until(
        lambda: jf.job_json("show", run_id)["state"] in ("forced", "failed", "succeeded"),
        seconds=20,
    )
    forced = jf.job_json("show", run_id)
    assert forced["state"] == "forced", forced["reason"]
    _assert_clean_exit(jf, attempt)
    warnings_after = [entry for entry in jf.deliveries() if entry[2] == f"job-limit-{run_id}"]
    assert len(warnings_after) == 1
    alerts = jf.alerts()
    assert len(alerts) == 1
    assert alerts[0]["key"] == f"slimemold-job-{run_id}"
    assert alerts[0]["room"] == "alerts"
    assert "slowpoke" in alerts[0]["text"]
    assert "force" in alerts[0]["text"]


def test_start_failing_twice_retries_once_then_alerts(job_fleet: JobFleet) -> None:
    jf = job_fleet
    (jf.fleet.path / "fail-start").touch()
    jf.write_job(
        "flaky",
        'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "* * * * *"\n',
        "Startup fails twice.\n",
    )
    jf.tick("--apply")
    wait_until(lambda: jf.latest_run("flaky") is not None, seconds=10)
    run = jf.latest_run("flaky")
    assert run is not None
    run_id = str(run["run_id"])
    wait_until(lambda: jf.job_json("show", run_id)["state"] == "failed", seconds=25)
    detail = jf.job_json("show", run_id)
    attempts = detail["attempts"]
    assert [item["try_number"] for item in attempts] == [1, 2]
    assert "twice" in str(detail["reason"])
    _assert_clean_exit(jf, *(str(item["attempt_id"]) for item in attempts), remove_checkout=False)
    assert not list(jf.checkout_root.iterdir())
    alerts = jf.alerts()
    assert len(alerts) == 1
    assert alerts[0]["key"] == f"slimemold-job-{run_id}"
    assert any(entry["action"] == "job-start-retry" for entry in jf.log_entries())


def test_killed_watcher_is_restarted_by_next_tick_and_finishes(job_fleet: JobFleet) -> None:
    jf = job_fleet
    jf.write_job(
        "resilient",
        'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "* * * * *"\n',
        "Survive watcher kill.\n",
    )
    jf.tick("--apply")
    wait_until(lambda: jf.latest_run("resilient") is not None, seconds=10)
    run = jf.latest_run("resilient")
    assert run is not None
    run_id = str(run["run_id"])
    attempt, _sid, _info = jf.answer_startup_and_wait_running(run_id)

    with dispatch.transaction(jf.fleet.state, initialize=False, read_only=True) as db:
        stored = job_store.get_run(db, run_id)
    assert stored is not None
    assert stored.watcher_pid is not None and stored.watcher_started_at is not None
    old_watcher = Generation(stored.watcher_pid, stored.watcher_started_at)
    assert old_watcher.live(processes())

    os.kill(old_watcher.pid, signal.SIGKILL)
    wait_until(lambda: not old_watcher.live(processes()), seconds=10)

    tick_result = jf.tick("--apply")

    def _reclaimed() -> bool:
        with dispatch.transaction(jf.fleet.state, initialize=False, read_only=True) as db:
            current = job_store.get_run(db, run_id)
        return (
            current is not None
            and current.watcher_pid is not None
            and current.watcher_started_at is not None
            and Generation(current.watcher_pid, current.watcher_started_at) != old_watcher
            and Generation(current.watcher_pid, current.watcher_started_at).live(processes())
        )

    try:
        wait_until(_reclaimed, seconds=15)
    except AssertionError as exc:
        with dispatch.transaction(jf.fleet.state, initialize=False, read_only=True) as db:
            current = job_store.get_run(db, run_id)
        raise AssertionError(
            jf.fleet.explained(
                f"watcher not reclaimed after 15s: old={old_watcher}, run={current}, "
                f"tick_stdout={tick_result['stdout']!r}, tick_stderr={tick_result['stderr']!r}"
            )
        ) from exc
    detail = jf.finish_worker_and_wait_terminal(run_id, "resumed.md", "Finished after resume.\n")
    assert detail["state"] == "succeeded"
    assert detail["result"] == "Finished after resume.\n"
    _assert_clean_exit(jf, attempt)
    assert jf.alerts() == []


def _backdate_schedule_slot(state_dir: Path, job: str, run_id: str) -> None:
    remainder = time.time() % 60
    if remainder >= 45:
        time.sleep(60 - remainder + 0.05)
    with job_store.job_transaction(state_dir, initialize=False) as db:
        now_minute = int(time.time()) // 60
        db.execute(
            "UPDATE job_schedule_state SET last_checked_minute = ?, last_slot_minute = ? "
            "WHERE job = ?",
            (now_minute - 1, now_minute - 1, job),
        )
        db.execute("UPDATE job_runs SET slot_minute = ? WHERE run_id = ?", (now_minute - 1, run_id))


def test_due_schedule_and_manual_run_skip_while_active(job_fleet: JobFleet) -> None:
    jf = job_fleet
    jf.write_job(
        "singleton",
        'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "* * * * *"\n',
        "Only one instance at a time.\n",
    )
    jf.tick("--apply")
    wait_until(lambda: jf.latest_run("singleton") is not None, seconds=10)
    run = jf.latest_run("singleton")
    assert run is not None
    run_id = str(run["run_id"])
    attempt, _sid, _info = jf.answer_startup_and_wait_running(run_id)

    _backdate_schedule_slot(jf.fleet.state, "singleton", run_id)
    jf.tick("--apply")
    manual = jf.job_json("run", "singleton", expected_exit=2)
    assert manual["status"] == "busy"
    assert "active run" in manual["reason"]

    detail = jf.finish_worker_and_wait_terminal(run_id, "singleton.md", "Completed once.\n")
    assert detail["state"] == "succeeded"
    _assert_clean_exit(jf, attempt)

    runs = jf.runs_for("singleton")
    assert sorted(item["state"] for item in runs) == ["skipped", "succeeded"]
    skipped = next(item for item in runs if item["state"] == "skipped")
    assert "already in progress" in str(skipped["reason"])
    assert jf.alerts() == []


def _hourly_slot_cron(jf: JobFleet, epoch_minute: int) -> str:
    script = (
        "from datetime import datetime; import sys; "
        "print(datetime.fromtimestamp(int(sys.argv[1]) * 60).minute)"
    )
    minute = subprocess.check_output(
        [jf.fleet.python, "-I", "-c", script, str(epoch_minute)],
        env=jf.fleet.env,
        text=True,
        timeout=5,
    ).strip()
    return f"{minute} * * * *"


def test_missed_slot_is_reported_once_and_latest_slot_runs(job_fleet: JobFleet) -> None:
    jf = job_fleet
    now_minute = int(time.time()) // 60
    cron = _hourly_slot_cron(jf, now_minute - 1)
    jf.write_job(
        "catchup",
        f'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "{cron}"\n',
        "Run the latest due slot.\n",
    )
    with job_store.job_transaction(jf.fleet.state, initialize=True) as db:
        job_store.save_schedule_state(
            db, job_store.ScheduleState("catchup", now_minute - 181, None, None)
        )
    jf.tick("--apply")
    wait_until(
        lambda: any(item["state"] == "starting" for item in jf.runs_for("catchup")),
        seconds=10,
    )
    runs = jf.runs_for("catchup")
    missed = [item for item in runs if item["state"] == "missed"]
    started = [item for item in runs if item["state"] == "starting"]
    assert len(missed) == 1
    assert len(started) == 1
    missed_id = str(missed[0]["run_id"])
    started_id = str(started[0]["run_id"])
    assert "missed scheduled slot" in str(missed[0]["reason"])

    attempt, _sid, _info = jf.answer_startup_and_wait_running(started_id)
    detail = jf.finish_worker_and_wait_terminal(started_id, "catchup.md", "Caught up.\n")
    assert detail["state"] == "succeeded"
    _assert_clean_exit(jf, attempt)

    alerts = jf.alerts()
    assert len(alerts) == 1
    assert alerts[0]["key"] == f"slimemold-job-{missed_id}"

    jf.tick("--apply")
    assert len(jf.alerts()) == 1
    runs_after = jf.runs_for("catchup")
    assert sorted(item["state"] for item in runs_after) == ["missed", "succeeded"]
    assert not list(jf.fleet.runtime.glob("*.tmux"))
    assert not _live_watchers(jf.fleet.state)


def test_bad_definition_is_isolated_and_reported_beside_good_job(job_fleet: JobFleet) -> None:
    jf = job_fleet
    now_minute = int(time.time()) // 60
    cron = _hourly_slot_cron(jf, now_minute - 1)
    jf.write_job("broken", "level = [\n", brief="")
    jf.write_job(
        "good",
        f'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "{cron}"\n',
        "Still runs beside a broken job.\n",
    )
    with job_store.job_transaction(jf.fleet.state, initialize=True) as db:
        job_store.save_schedule_state(
            db, job_store.ScheduleState("good", now_minute - 2, None, None)
        )
    jf.tick("--apply")
    wait_until(lambda: jf.latest_run("good") is not None, seconds=10)
    run = jf.latest_run("good")
    assert run is not None
    run_id = str(run["run_id"])
    attempt, _sid, _info = jf.answer_startup_and_wait_running(run_id)
    detail = jf.finish_worker_and_wait_terminal(run_id, "good.md", "Good job succeeded.\n")
    assert detail["state"] == "succeeded"
    _assert_clean_exit(jf, attempt)

    listed = {item["name"]: item for item in jf.job_json("list")["jobs"]}
    assert listed["broken"]["status"] == "error"
    assert listed["good"]["status"] == "ok"
    assert listed["good"]["last_run"]["state"] == "succeeded"

    alerts = jf.alerts()
    assert len(alerts) == 1
    assert alerts[0]["key"].startswith("slimemold-job-def-broken-")
    assert "broken" in alerts[0]["text"]
    entries = jf.log_entries()
    assert any(entry["action"] == "job-definition-error" for entry in entries)
    assert any(
        entry["action"] == "job-finished" and entry["outcome"] == "succeeded" for entry in entries
    )

    jf.tick("--apply")
    assert len(jf.alerts()) == 1
    assert [item["state"] for item in jf.runs_for("good")] == ["succeeded"]
    assert not list(jf.fleet.runtime.glob("*.tmux"))
    assert not _live_watchers(jf.fleet.state)


def test_rollback_invariants_and_absent_jobs_dir(job_fleet: JobFleet, tmp_path: Path) -> None:
    jf = job_fleet
    jf.write_job(
        "schema",
        'level = "small"\nproject = "widgets"\nlimit = 5\ncron = "* * * * *"\n',
        "Verify rollback schema invariants.\n",
    )
    jf.tick("--apply")
    wait_until(lambda: jf.latest_run("schema") is not None, seconds=10)
    run = jf.latest_run("schema")
    assert run is not None
    run_id = str(run["run_id"])
    attempt, _sid, _info = jf.answer_startup_and_wait_running(run_id)
    detail = jf.finish_worker_and_wait_terminal(run_id, "schema.md", "Schema ok.\n")
    assert detail["state"] == "succeeded"
    _assert_clean_exit(jf, attempt)

    db_path = jf.fleet.state / dispatch.NAME
    with contextlib.closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        tables = {
            str(row[0]) for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
        assert {t for t in tables if not t.startswith("job_")} == set(EXPECTED_TABLES)
        assert {t for t in tables if t.startswith("job_")} == {
            "job_runs",
            "job_run_attempts",
            "job_schedule_state",
            "job_trigger_state",
            "job_trigger_items",
            "job_trigger_item_failures",
            "job_error_alerts",
        }
        for table, expected_cols in EXPECTED_TABLES.items():
            assert table in tables
            actual_cols = {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})")}
            assert actual_cols == expected_cols

    without_jobs = attempt_snapshot.read_snapshot(jf.fleet.state, include_jobs=False)
    assert without_jobs is not None
    assert without_jobs["attempts"] == []
    with_jobs = attempt_snapshot.read_snapshot(jf.fleet.state, include_jobs=True)
    assert with_jobs is not None
    assert len(with_jobs["attempts"]) == 1
    assert with_jobs["attempts"][0]["job"] == "schema"

    absent_root = tmp_path / "no-jobs"
    absent_config_dir = absent_root / "config/slimemold"
    absent_agents = absent_root / "agents"
    absent_state = absent_root / "state/slimemold/clock"
    absent_bellhop = absent_root / "config/bellhop"
    for folder in (absent_config_dir, absent_agents, absent_bellhop):
        folder.mkdir(parents=True)
    (absent_bellhop / "config.toml").write_text("", encoding="utf-8")
    (absent_config_dir / "schedule.jsonl").write_text(
        "# Generated by slimemold sync\n", encoding="utf-8"
    )
    absent_config = absent_config_dir / "config.toml"
    absent_config.write_text(
        f"agents_dir = {json.dumps(str(absent_agents))}\n"
        f"prompt_dir = {json.dumps(str(absent_root / 'prompts'))}\n"
        f"wrapper_dir = {json.dumps(str(absent_root / 'bin'))}\n"
        f"bellhop_config = {json.dumps(str(absent_bellhop / 'config.toml'))}\n"
        f"default_cwd = {json.dumps(str(absent_root))}\n"
        f"schedule_file = {json.dumps(str(absent_config_dir / 'schedule.jsonl'))}\n"
        "[homes]\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            jf.fleet.python,
            "-I",
            "-c",
            CONTROLLER,
            "tick",
            "--apply",
            "--config",
            str(absent_config),
            "--state-dir",
            str(absent_state),
        ],
        cwd=absent_root,
        env={
            **jf.fleet.env,
            "HOME": str(absent_root),
            "XDG_CONFIG_HOME": str(absent_root / "config"),
            "XDG_STATE_HOME": str(absent_root / "state"),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not (absent_state / dispatch.NAME).exists()
    assert not (absent_state / "jobs-tick.lock").exists()


def test_at_once_runs_one_item_per_run_over_two_projects(  # noqa: PLR0915
    job_fleet: JobFleet,
) -> None:
    jf = job_fleet
    trigger_script = jf.fleet.path / "emit-queue-items.py"
    trigger_script.write_text(
        "from pathlib import Path\n"
        "print((Path.home() / 'queue-items.json').read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    items = [
        {"id": "W-1", "title": "first"},
        {"id": "W-2", "project": "gadgets", "title": "second"},
        {"id": "W-3", "project": "gadgets", "title": "third"},
    ]
    (jf.fleet.path / "queue-items.json").write_text(json.dumps(items), encoding="utf-8")
    jf.write_job(
        "queue",
        f'level = "small"\nproject = "widgets"\nlimit = 5\n'
        f"[trigger]\n"
        f"command = [{json.dumps(sys.executable)}, '-I', {json.dumps(str(trigger_script))}]\n"
        f"every = 1\n"
        f"at_once = 2\n",
        "Work the single queue item from the trigger input file.\n",
    )

    # Freeze both workers until the test can gate item W-2's worker alone.
    (jf.fleet.path / "gate-all").touch()
    jf.tick("--apply")
    wait_until(
        lambda: (
            sorted(str(run["item"]) for run in jf.runs_for("queue") if run["state"] == "starting")
            == ["W-1", "W-2"]
        ),
        seconds=10,
    )
    run_ids = {
        str(run["item"]): str(run["run_id"])
        for run in jf.runs_for("queue")
        if run["state"] == "starting"
    }
    wait_until(
        lambda: all(
            _attempt_or_none(jf.fleet.state, run_ids[key]) is not None for key in ("W-1", "W-2")
        ),
        seconds=10,
    )
    gated_attempt = _attempt_or_none(jf.fleet.state, run_ids["W-2"])
    assert gated_attempt is not None
    (jf.fleet.path / f"gate-spore-{gated_attempt}").touch()
    (jf.fleet.path / "gate-all").unlink()

    shown = jf.job_json("show", "queue")
    active_items = sorted(run["item"] for run in shown["active_runs"])
    assert active_items == ["W-1", "W-2"]
    assert all(run["item"] is not None for run in shown["active_runs"])
    assert "W-3" not in {run["item"] for run in jf.runs_for("queue") if run["item"] is not None}

    attempt1, _sid1, info1 = jf.answer_startup_and_wait_running(run_ids["W-1"])
    run1_detail = jf.job_json("show", run_ids["W-1"])
    assert run1_detail["item"] == "W-1"
    assert run1_detail["project"] is None
    assert json.loads(Path(run1_detail["input_path"]).read_text(encoding="utf-8")) == [items[0]]
    assert f"Trigger input file: {run1_detail['input_path']}" in info1["brief"]
    checkout1 = jf.checkout_root / f"spore-{attempt1}"
    assert subprocess.check_output(
        ["git", "remote", "get-url", "origin"],
        cwd=checkout1,
        env={"PATH": os.defpath, "HOME": str(jf.fleet.path)},
        text=True,
        timeout=10,
    ).strip() == str(jf.origin)

    detail1 = jf.finish_worker_and_wait_terminal(run_ids["W-1"], "queue-1.md", "Handled W-1.\n")
    assert detail1["state"] == "succeeded"
    wait_until(lambda: not checkout1.exists(), seconds=10)

    # The gated second run stayed active beside the first the whole time.
    assert jf.job_json("show", run_ids["W-2"])["state"] == "starting"
    jf.clear_turn_files()
    (jf.fleet.path / f"gate-spore-{gated_attempt}").unlink()

    attempt2, _sid2, info2 = jf.answer_startup_and_wait_running(run_ids["W-2"])
    run2_detail = jf.job_json("show", run_ids["W-2"])
    assert run2_detail["item"] == "W-2"
    assert run2_detail["project"] == "gadgets"
    assert json.loads(Path(run2_detail["input_path"]).read_text(encoding="utf-8")) == [items[1]]
    assert f"Trigger input file: {run2_detail['input_path']}" in info2["brief"]
    checkout2 = jf.checkout_root / f"spore-{attempt2}"
    assert subprocess.check_output(
        ["git", "remote", "get-url", "origin"],
        cwd=checkout2,
        env={"PATH": os.defpath, "HOME": str(jf.fleet.path)},
        text=True,
        timeout=10,
    ).strip() == str(jf.gadgets_origin)

    detail2 = jf.finish_worker_and_wait_terminal(run_ids["W-2"], "queue-2.md", "Handled W-2.\n")
    assert detail2["state"] == "succeeded"
    _assert_clean_exit(jf, attempt1, attempt2)
    jf.clear_turn_files()

    # The third item starts into a free slot on the next poll.
    with job_store.job_transaction(jf.fleet.state, initialize=False) as db:
        db.execute(
            "UPDATE job_trigger_state SET last_checked_at = ? WHERE job = ?",
            (int(time.time()) - 120, "queue"),
        )
    jf.tick("--apply")
    wait_until(
        lambda: any(
            run["item"] == "W-3" and run["state"] == "starting" for run in jf.runs_for("queue")
        ),
        seconds=10,
    )
    run3_id = str(next(run["run_id"] for run in jf.runs_for("queue") if run["item"] == "W-3"))
    attempt3, _sid3, info3 = jf.answer_startup_and_wait_running(run3_id)
    run3_detail = jf.job_json("show", run3_id)
    assert run3_detail["project"] == "gadgets"
    assert json.loads(Path(run3_detail["input_path"]).read_text(encoding="utf-8")) == [items[2]]
    assert f"Trigger input file: {run3_detail['input_path']}" in info3["brief"]
    detail3 = jf.finish_worker_and_wait_terminal(run3_id, "queue-3.md", "Handled W-3.\n")
    assert detail3["state"] == "succeeded"
    _assert_clean_exit(jf, attempt3)

    with job_store.job_transaction(jf.fleet.state, initialize=False, read_only=True) as db:
        handed_over = job_store.handed_over_items(db, "queue", [item["id"] for item in items])
    assert handed_over == {"W-1", "W-2", "W-3"}
    assert jf.alerts() == []
    spore_runs = {spore["job_run"] for spore in jf.spore_list()}
    assert spore_runs == {run_ids["W-1"], run_ids["W-2"], run3_id}
