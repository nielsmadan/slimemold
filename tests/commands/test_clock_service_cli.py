import json
import os
import plistlib
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.commands import clock_exec, clock_service, common
from slimemold.config import clock_install, service_policy
from slimemold.config import clock_service as clock_service_cfg
from slimemold.config.launcher_file import Injector, store_environment
from slimemold.runtime import process_group
from slimemold.scheduler import supervisor, supervisor_state
from slimemold.scheduler.supervisor import SupervisorSpec

PYTHON = sys.executable


def _write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _replace_executable(path: Path, body: str) -> None:
    replacement = path.with_name(path.name + ".new")
    replacement.write_text(body, encoding="utf-8")
    replacement.chmod(stat.S_IMODE(path.stat().st_mode))
    os.replace(replacement, path)


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("timed out waiting for condition")


def _write_store(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("encrypted-placeholder\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_fake_injector(
    path: Path,
    exports: dict[str, str],
    *,
    expect_store: Path | None = None,
    expect_env: dict[str, str] | None = None,
) -> Path:
    body = f"""#!{PYTHON}
import os
import sys

expected_store = {str(expect_store)!r} if {expect_store is not None!r} else None
expected_env = {expect_env or {}!r}
if expected_store is not None and os.environ.get("SECRETS_STORE") != expected_store:
    print(f"injector: bad store {{os.environ.get('SECRETS_STORE')!r}}", file=sys.stderr)
    sys.exit(2)
for k, v in expected_env.items():
    if os.environ.get(k) != v:
        print(f"injector: bad env {{k}}", file=sys.stderr)
        sys.exit(2)
exports = {exports!r}
argv = sys.argv[1:]
if argv[:1] == ["--"]:
    argv = argv[1:]
env = {{**os.environ, **exports}}
os.execve(argv[0], argv, env)
"""
    return _write_executable(path, body)


def _write_fake_slimemold(
    path: Path,
    capture_dir: Path,
    *,
    poll_sleep_secs: float = 0.0,
    forward_collector_stderr: bool = False,
) -> Path:
    body = f"""#!{PYTHON}
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.reviews import waiting, waiting_serve

CAPTURE = Path({str(capture_dir)!r})
POLL_SLEEP = {poll_sleep_secs!r}
FORWARD_COLLECTOR_STDERR = {forward_collector_stderr!r}
CAPTURE.mkdir(parents=True, exist_ok=True)


def record(tag: str, extra: dict[str, object] | None = None) -> None:
    payload = {{
        "argv": sys.argv[1:],
        "env": dict(os.environ),
        "pid": os.getpid(),
        "nice": os.getpriority(os.PRIO_PROCESS, 0),
        "at": time.time(),
        **(extra or {{}}),
    }}
    out = CAPTURE / f"{{tag}}.json"
    tmp = CAPTURE / f".{{tag}}.{{os.getpid()}}.tmp"
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, out)


def find_state_dir(args: list[str]) -> Path:
    for idx, arg in enumerate(args):
        if arg == "--state-dir" and idx + 1 < len(args):
            return Path(args[idx + 1])
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path(os.environ["HOME"]) / ".local/state"
    return base / "slimemold/clock"


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return 2
    cmd = args[0]
    if cmd == "tick":
        record("tick")
        print(json.dumps({{"event": "tick", "status": "ok"}}), flush=True)
        return 0
    if cmd == "nudge":
        record("nudge")
        print(json.dumps({{"event": "nudge", "status": "ok"}}), flush=True)
        return 0
    if cmd == "poll":
        record("poll_started")
        if POLL_SLEEP > 0:
            time.sleep(POLL_SLEEP)
        record("poll")
        print(json.dumps({{"event": "poll", "status": "ok"}}), flush=True)
        return 0
    if cmd == "resources" and len(args) >= 2 and args[1] == "sample":
        record("resources")
        print(json.dumps({{"event": "resources", "status": "ok"}}), flush=True)
        return 0
    if cmd == "waiting" and len(args) >= 2 and args[1] == "collect":
        state_dir = find_state_dir(args)
        record("waiting_collect")
        req_dir = waiting.ensure_requests_dir(state_dir)
        with alerts_lock(state_dir / waiting.COLLECT_LOCK, wait=waiting.COLLECT_LOCK_WAIT):
            waiting.drain_requests(req_dir)
            stored = waiting.Stored(maintainer="alice", collected_at=time.time())
            waiting.save(state_dir / waiting.NAME, stored)
        print(json.dumps({{"event": "waiting-collect", "status": "collected"}}), flush=True)
        return 0
    if cmd == "waiting" and len(args) >= 2 and args[1] == "serve":
        state_dir = find_state_dir(args)
        sep = args.index("--")
        collector = args[sep + 1 :]
        record("waiting_serve", {{"collector": collector}})
        if not FORWARD_COLLECTOR_STDERR:
            runner_fn = (
                waiting_serve.serve_with_parent
                if "--exit-with-parent" in args
                else waiting_serve.serve
            )
            return runner_fn(
                state_dir,
                collector,
                dict(os.environ),
                Path(sys.argv[0]).absolute(),
                timing=waiting_serve.Timing(poll=0.05, retry=0.1, run=15.0, term=0.2),
            )
        stopped = False

        def _stop(_sig: int, _frame: object) -> None:
            nonlocal stopped
            stopped = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        req_dir = state_dir / waiting.REQUESTS_DIR
        while not stopped:
            if waiting_serve.has_request(req_dir, time.time()):
                res = subprocess.run(
                    collector,
                    env=dict(os.environ),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if res.stderr:
                    print(res.stderr.strip(), file=sys.stderr, flush=True)
                record(
                    "waiting_collect_result",
                    {{"returncode": res.returncode, "stderr": res.stderr}},
                )
                with alerts_lock(state_dir / waiting.COLLECT_LOCK, wait=waiting.COLLECT_LOCK_WAIT):
                    waiting.drain_requests(req_dir)
                time.sleep(0.2)
            time.sleep(0.05)
        return 0
    print(f"unexpected fake slimemold args: {{args}}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
"""
    return _write_executable(path, body)


def _write_poll_toml(config_home: Path) -> Path:
    poll_path = config_home / "slimemold" / "poll.toml"
    poll_path.parent.mkdir(parents=True, exist_ok=True)
    poll_path.write_text(
        'maintainer = "alice"\n'
        'dev = "dev-bot"\n'
        'alerts_room = "alerts"\n'
        "\n"
        '[repo."example/repo"]\n'
        'lead = "lead-a"\n'
        'review = "author"\n',
        encoding="utf-8",
    )
    return poll_path


@dataclass(frozen=True)
class _ServiceTomlOptions:
    log_dir: Path
    injector_path: Path | None = None
    store_path: Path | None = None
    poll_required: list[str] | None = None
    waiting_required: list[str] | None = None
    poll_interval: int = 1
    poll_timeout: int = 10
    drain_limit_secs: int = 15
    resources_nice: int = 0
    extra_toml: str = ""


def _write_clock_service_toml(path: Path, opts: _ServiceTomlOptions) -> Path:
    lines = [
        f'path = ["{Path(PYTHON).parent}", "/usr/bin", "/bin"]',
        f'log_dir = "{opts.log_dir}"',
        f"drain_limit_secs = {opts.drain_limit_secs}",
        "",
    ]
    if opts.injector_path is not None:
        lines.extend(
            [
                "[injector]",
                f'command = ["{opts.injector_path}", "--"]',
            ]
        )
        if opts.store_path is not None:
            lines.append(f'store = "{opts.store_path}"')
            lines.append('store_variable = "SECRETS_STORE"')
            lines.append("forbid_caller_store = true")
        lines.extend(
            [
                "",
                "[injector.env]",
                'INJECTOR_ONLY = "injector-only-val"',
                "",
            ]
        )
    lines.extend(
        [
            "[jobs.tick]",
            "interval_secs = 1",
            "timeout_secs = 10",
            "",
            "[jobs.nudge]",
            "timeout_secs = 10",
            "",
            "[jobs.poll]",
            f"interval_secs = {opts.poll_interval}",
            f"timeout_secs = {opts.poll_timeout}",
            "wait_for_tick_secs = 1",
        ]
    )
    if opts.poll_required is not None:
        lines.append(f"required_secrets = {json.dumps(opts.poll_required)}")
    lines.extend(
        [
            "",
            "[jobs.resources]",
            "interval_secs = 1",
            "timeout_secs = 10",
            f"nice = {opts.resources_nice}",
            "low_priority_io = true",
            "",
            "[jobs.waiting]",
            "enabled = true",
        ]
    )
    if opts.waiting_required is not None:
        lines.append(f"required_secrets = {json.dumps(opts.waiting_required)}")
    if opts.extra_toml:
        lines.extend(["", opts.extra_toml])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _supervisor_cmd(
    *,
    config_path: Path,
    state_dir: Path,
    entrypoint: Path,
) -> list[str]:
    return [
        PYTHON,
        "-I",
        "-B",
        "-m",
        "slimemold",
        "clock",
        "run",
        "--config",
        str(config_path),
        "--state-dir",
        str(state_dir),
        "--entrypoint",
        str(entrypoint),
        "--no-conflict-check",
    ]


def _status_json(state_dir: Path, env: dict[str, str]) -> dict[str, object]:
    res = subprocess.run(
        [
            PYTHON,
            "-I",
            "-B",
            "-m",
            "slimemold",
            "clock",
            "status",
            "--state-dir",
            str(state_dir),
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    data: dict[str, object] = json.loads(res.stdout)
    return data


def _stop_process(proc: subprocess.Popen[str]) -> tuple[str, str]:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
    try:
        stdout, stderr = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate(timeout=5)
        raise AssertionError(f"supervisor did not exit after SIGTERM\nstderr:\n{stderr}") from None
    return stdout, stderr


@pytest.mark.host_capability
def test_secret_isolation_nice_and_live_status_end_to_end(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config_home = tmp_path / "xdg-config"
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    capture_dir = tmp_path / "capture"
    home.mkdir()
    _write_poll_toml(config_home)

    expected_secrets = {
        "GH_TOKEN": "secret-gh-1",
        "GH_TOKEN_EXAMPLE": "secret-gh-2",
    }
    store = _write_store(tmp_path / "secrets.sops.yaml")
    injector = _write_fake_injector(
        tmp_path / "fake-injector",
        {
            **expected_secrets,
            "UNRELATED_SECRET": "must-never-leak",
        },
        expect_store=store,
        expect_env={"INJECTOR_ONLY": "injector-only-val"},
    )
    fake_slimemold = _write_fake_slimemold(tmp_path / "fake-slimemold", capture_dir)
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=log_dir,
            injector_path=injector,
            store_path=store,
            poll_required=["GH_TOKEN", "GH_TOKEN_EXAMPLE"],
            waiting_required=["GH_TOKEN", "GH_TOKEN_EXAMPLE"],
            resources_nice=5,
        ),
    )

    sup_env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "XDG_CONFIG_HOME": str(config_home),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        "AMBIENT_SECRET": "must-not-pass",
        "GH_TOKEN": "ambient-must-not-pass",
    }
    proc = subprocess.Popen(
        _supervisor_cmd(config_path=config_path, state_dir=state_dir, entrypoint=fake_slimemold),
        env=sup_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until(
            lambda: all(
                (capture_dir / f"{name}.json").is_file()
                for name in ("tick", "nudge", "poll", "resources", "waiting_serve")
            ),
            timeout=10.0,
        )
        # Trigger waiting collect via real waiting refresh request.
        refresh = subprocess.run(
            [
                PYTHON,
                "-I",
                "-B",
                "-m",
                "slimemold",
                "waiting",
                "refresh",
                "--state-dir",
                str(state_dir),
            ],
            env={
                "HOME": str(home),
                "PATH": os.environ["PATH"],
                "XDG_CONFIG_HOME": str(config_home),
            },
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert refresh.returncode == 0, refresh.stdout + refresh.stderr
        assert json.loads(refresh.stdout)["status"] == "refreshed"
        _wait_until((capture_dir / "waiting_collect.json").is_file, timeout=10.0)

        live_status = _status_json(state_dir, sup_env)
        assert live_status["schema_version"] == 1
        assert live_status["running"] is True
        assert live_status["pid"] == proc.pid
        assert live_status["startup_error"] is None
        jobs = live_status["jobs"]
        assert isinstance(jobs, dict)
        assert {"tick", "nudge", "poll", "resources", "waiting"} <= set(jobs)
    finally:
        _stdout, stderr = _stop_process(proc)

    assert proc.returncode == 0, stderr

    stopped_status = _status_json(state_dir, sup_env)
    assert stopped_status["running"] is False
    assert stopped_status["active"] == []
    assert stopped_status["startup_error"] is None

    for secret_job in ("poll", "waiting_collect"):
        env_seen = json.loads((capture_dir / f"{secret_job}.json").read_text(encoding="utf-8"))[
            "env"
        ]
        for key, value in expected_secrets.items():
            assert env_seen[key] == value
        for forbidden in ("UNRELATED_SECRET", "AMBIENT_SECRET", "INJECTOR_ONLY", "SECRETS_STORE"):
            assert forbidden not in env_seen, f"{secret_job} unexpectedly received {forbidden}"

    for clean_job in ("tick", "nudge", "resources", "waiting_serve"):
        env_seen = json.loads((capture_dir / f"{clean_job}.json").read_text(encoding="utf-8"))[
            "env"
        ]
        for forbidden in (
            "GH_TOKEN",
            "GH_TOKEN_EXAMPLE",
            "UNRELATED_SECRET",
            "AMBIENT_SECRET",
            "INJECTOR_ONLY",
            "SECRETS_STORE",
        ):
            assert forbidden not in env_seen, f"{clean_job} unexpectedly received {forbidden}"

    resources_cap = json.loads((capture_dir / "resources.json").read_text(encoding="utf-8"))
    assert resources_cap["nice"] >= 5

    # Verify zero secret values appear in logs, state, or stderr.
    secret_values = (
        "secret-gh-1",
        "secret-gh-2",
        "must-never-leak",
        "must-not-pass",
        "ambient-must-not-pass",
        "injector-only-val",
    )
    texts = [stderr]
    for path in (
        log_dir / "tick.log",
        log_dir / "resources.log",
        log_dir / "waiting.log",
        state_dir / "clock-supervisor.json",
    ):
        if path.is_file():
            texts.append(path.read_text(encoding="utf-8"))
    combined = "\n".join(texts)
    for secret_val in secret_values:
        assert secret_val not in combined


def test_missing_required_secret_fails_only_affected_jobs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config_home = tmp_path / "xdg-config"
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    capture_dir = tmp_path / "capture"
    home.mkdir()
    _write_poll_toml(config_home)

    injector = _write_fake_injector(
        tmp_path / "fake-injector",
        {
            "GH_TOKEN": "secret-gh-only-one",
            "UNRELATED_SECRET": "must-never-leak",
        },
    )
    fake_slimemold = _write_fake_slimemold(
        tmp_path / "fake-slimemold",
        capture_dir,
        forward_collector_stderr=True,
    )
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=log_dir,
            injector_path=injector,
            poll_required=["GH_TOKEN", "GH_TOKEN_EXAMPLE"],
            waiting_required=["GH_TOKEN", "GH_TOKEN_EXAMPLE"],
        ),
    )

    sup_env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "XDG_CONFIG_HOME": str(config_home),
    }
    proc = subprocess.Popen(
        _supervisor_cmd(config_path=config_path, state_dir=state_dir, entrypoint=fake_slimemold),
        env=sup_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until(
            lambda: all(
                (capture_dir / f"{name}.json").is_file()
                for name in ("tick", "nudge", "resources", "waiting_serve")
            ),
            timeout=10.0,
        )
        # Drop a waiting request so waiting serve invokes the collector.
        req_dir = state_dir / "waiting-requests"
        req_dir.mkdir(parents=True, exist_ok=True)
        (req_dir / "req-1").write_text("1\n", encoding="utf-8")

        def _poll_and_waiting_failed() -> bool:
            state = supervisor_state.load_state(state_dir)
            if state is None:
                return False
            poll_snap = state.jobs.get("poll")
            return (
                poll_snap is not None
                and poll_snap.last_exit == 1
                and (capture_dir / "waiting_collect_result.json").is_file()
            )

        _wait_until(_poll_and_waiting_failed, timeout=10.0)
    finally:
        _stdout, stderr = _stop_process(proc)

    assert proc.returncode == 0, stderr
    state = supervisor_state.load_state(state_dir)
    assert state is not None
    assert state.jobs["tick"].last_exit == 0
    assert state.jobs["nudge"].last_exit == 0
    assert state.jobs["resources"].last_exit == 0
    assert state.jobs["poll"].last_exit == 1
    assert not (capture_dir / "poll.json").exists()
    assert not (capture_dir / "waiting_collect.json").exists()

    tick_log = (log_dir / "tick.log").read_text(encoding="utf-8")
    tick_events = [json.loads(line) for line in tick_log.splitlines() if line.startswith("{")]
    assert any(
        ev.get("event") == "job-missing-secrets" and ev.get("missing") == ["GH_TOKEN_EXAMPLE"]
        for ev in tick_events
    )
    assert "secret-gh-only-one" not in tick_log
    assert "must-never-leak" not in tick_log

    collect_result = json.loads(
        (capture_dir / "waiting_collect_result.json").read_text(encoding="utf-8")
    )
    assert collect_result["returncode"] == 1
    assert "missing required secrets: GH_TOKEN_EXAMPLE" in collect_result["stderr"]
    assert "secret-gh-only-one" not in collect_result["stderr"]


def test_required_secret_without_injector_fails_at_startup_and_ambient_never_leaks(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    config_home = tmp_path / "xdg-config"
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    capture_dir = tmp_path / "capture"
    home.mkdir()
    _write_poll_toml(config_home)

    fake_slimemold = _write_fake_slimemold(tmp_path / "fake-slimemold", capture_dir)
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=log_dir,
            injector_path=None,
            poll_required=["GH_TOKEN"],
        ),
    )
    sup_env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "XDG_CONFIG_HOME": str(config_home),
        "GH_TOKEN": "ambient-must-never-pass",
    }
    res = subprocess.run(
        _supervisor_cmd(config_path=config_path, state_dir=state_dir, entrypoint=fake_slimemold),
        env=sup_env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == 1
    assert "require an [injector] table" in res.stderr
    assert "ambient-must-never-pass" not in res.stderr
    state = supervisor_state.load_state(state_dir)
    assert state is not None
    assert state.startup_error is not None
    assert "require an [injector] table" in state.startup_error.message


def test_waiting_refresh_answered_while_poll_hangs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config_home = tmp_path / "xdg-config"
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    capture_dir = tmp_path / "capture"
    home.mkdir()
    _write_poll_toml(config_home)

    injector = _write_fake_injector(
        tmp_path / "fake-injector",
        {"GH_TOKEN": "secret-refresh-token"},
    )
    fake_slimemold = _write_fake_slimemold(
        tmp_path / "fake-slimemold",
        capture_dir,
        poll_sleep_secs=25.0,
    )
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=log_dir,
            injector_path=injector,
            poll_required=["GH_TOKEN"],
            waiting_required=["GH_TOKEN"],
            poll_interval=60,
            poll_timeout=30,
            drain_limit_secs=2,
        ),
    )
    sup_env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "XDG_CONFIG_HOME": str(config_home),
    }
    proc = subprocess.Popen(
        _supervisor_cmd(config_path=config_path, state_dir=state_dir, entrypoint=fake_slimemold),
        env=sup_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until(
            lambda: (
                (capture_dir / "poll_started.json").is_file()
                and (capture_dir / "waiting_serve.json").is_file()
            ),
            timeout=10.0,
        )
        assert not (capture_dir / "poll.json").exists()

        start = time.monotonic()
        refresh = subprocess.run(
            [
                PYTHON,
                "-I",
                "-B",
                "-m",
                "slimemold",
                "waiting",
                "refresh",
                "--state-dir",
                str(state_dir),
            ],
            env={
                "HOME": str(home),
                "PATH": os.environ["PATH"],
                "XDG_CONFIG_HOME": str(config_home),
            },
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        elapsed = time.monotonic() - start
        assert refresh.returncode == 0, refresh.stdout + refresh.stderr
        assert json.loads(refresh.stdout)["status"] == "refreshed"
        assert elapsed < 15.0
        assert not (capture_dir / "poll.json").exists()
    finally:
        _stdout, stderr = _stop_process(proc)

    assert proc.returncode == 0, stderr


@pytest.mark.host_capability
def test_extra_timed_job_runs_with_own_secrets_log_and_nice(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config_home = tmp_path / "xdg-config"
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    capture_dir = tmp_path / "capture"
    home.mkdir()

    extra_out = tmp_path / "extra-capture.json"
    extra_script = _write_executable(
        tmp_path / "extra-job",
        f"""#!{PYTHON}
import json
import os
from pathlib import Path

Path({str(extra_out)!r}).write_text(
    json.dumps({{"env": dict(os.environ), "nice": os.getpriority(os.PRIO_PROCESS, 0)}}),
    encoding="utf-8",
)
print("extra-job-ran", flush=True)
""",
    )
    injector = _write_fake_injector(
        tmp_path / "fake-injector",
        {
            "BACKUP_KEY": "backup-secret-1",
            "GH_TOKEN": "gh-secret-not-for-backup",
            "OTHER_KEY": "never-leak",
        },
    )
    fake_slimemold = _write_fake_slimemold(tmp_path / "fake-slimemold", capture_dir)
    extra_toml = (
        "[[timed_jobs]]\n"
        'name = "backup"\n'
        f'argv = ["{extra_script}"]\n'
        "interval_secs = 1\n"
        "timeout_secs = 10\n"
        'log_file = "backup.log"\n'
        "nice = 4\n"
        'required_secrets = ["BACKUP_KEY"]\n'
        'optional_secrets = ["BACKUP_OPT"]\n'
    )
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=log_dir,
            injector_path=injector,
            extra_toml=extra_toml,
        ),
    )
    sup_env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "XDG_CONFIG_HOME": str(config_home),
    }
    proc = subprocess.Popen(
        _supervisor_cmd(config_path=config_path, state_dir=state_dir, entrypoint=fake_slimemold),
        env=sup_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until(extra_out.is_file, timeout=10.0)
        _wait_until(
            lambda: (
                (st := supervisor_state.load_state(state_dir)) is not None
                and "backup" in st.jobs
                and st.jobs["backup"].last_exit == 0
            ),
            timeout=10.0,
        )
    finally:
        _stdout, stderr = _stop_process(proc)

    assert proc.returncode == 0, stderr
    recorded = json.loads(extra_out.read_text(encoding="utf-8"))
    assert recorded["nice"] >= 4
    assert recorded["env"]["BACKUP_KEY"] == "backup-secret-1"
    assert "GH_TOKEN" not in recorded["env"]
    assert "OTHER_KEY" not in recorded["env"]
    assert "BACKUP_OPT" not in recorded["env"]

    backup_log = (log_dir / "backup.log").read_text(encoding="utf-8")
    assert "extra-job-ran" in backup_log
    assert "backup-secret-1" not in backup_log


def test_clock_plist_stdout_out_and_symlink_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_dir = tmp_path / "logs"
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(log_dir=log_dir),
    )
    program = Path("/opt/example/slimemold/current/bin/slimemold")
    label = "org.example.slimemold-clock"

    rc = cli.main(
        [
            "clock",
            "plist",
            "--label",
            label,
            "--config",
            str(config_path),
            "--program",
            str(program),
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    parsed = plistlib.loads(captured.out.encode("utf-8"))
    assert parsed["Label"] == label
    assert parsed["ProgramArguments"] == [
        str(program),
        "clock",
        "run",
        "--as-clock",
        "--config",
        str(config_path),
        "--label",
        label,
    ]
    assert parsed["KeepAlive"] is True
    assert parsed["RunAtLoad"] is True
    assert parsed["ProcessType"] == "Interactive"

    out_path = tmp_path / "out" / f"{label}.plist"
    rc = cli.main(
        [
            "clock",
            "plist",
            "--label",
            label,
            "--config",
            str(config_path),
            "--program",
            str(program),
            "--out",
            str(out_path),
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert out_path.is_file()
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o644
    assert plistlib.loads(out_path.read_bytes()) == parsed
    if os.getuid() != 0:
        assert "--as-clock requires the plist" in captured.err

    symlink_target = tmp_path / "target.plist"
    symlink_target.write_text("original", encoding="utf-8")
    symlink_path = tmp_path / "link.plist"
    symlink_path.symlink_to(symlink_target)
    rc = cli.main(
        [
            "clock",
            "plist",
            "--label",
            label,
            "--config",
            str(config_path),
            "--program",
            str(program),
            "--out",
            str(symlink_path),
        ]
    )
    assert rc == 1
    assert "symlink" in capsys.readouterr().err
    assert symlink_target.read_text(encoding="utf-8") == "original"

    rc = cli.main(
        [
            "clock",
            "plist",
            "--label",
            label,
            "--config",
            "relative/clock-service.toml",
            "--program",
            str(program),
        ]
    )
    assert rc == 1
    assert "absolute" in capsys.readouterr().err


def _clock_plist_args(config: Path, target: Path) -> list[str]:
    return [
        "clock",
        "plist",
        "--label",
        "org.example.slimemold-clock",
        "--config",
        str(config),
        "--home",
        str(config.parent),
        "--out",
        str(target),
    ]


def test_clock_plist_retry_preserves_file_and_warnings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "clock-service.toml"
    config.write_text('session_type = "Background"\n', encoding="utf-8")
    target = tmp_path / "clock.plist"
    args = _clock_plist_args(config, target)
    assert cli.main(args) == 0
    first = capsys.readouterr()
    original = target.stat()

    assert cli.main(args) == 0
    assert capsys.readouterr() == first
    assert target.stat().st_ino == original.st_ino
    assert target.stat().st_mtime_ns == original.st_mtime_ns


def test_clock_plist_invalid_config_preserves_output(tmp_path: Path) -> None:
    config = tmp_path / "clock-service.toml"
    config.write_text("invalid [", encoding="utf-8")
    target = tmp_path / "clock.plist"
    target.write_bytes(b"previous")
    original = target.stat()

    assert cli.main(_clock_plist_args(config, target)) == 1
    assert target.stat().st_ino == original.st_ino
    assert target.read_bytes() == b"previous"


def test_as_clock_refuses_user_owned_config_and_records_startup_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "service-home"
    fake_home.mkdir()
    monkeypatch.setattr(service_policy, "service_home", lambda: fake_home)

    user_config = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(log_dir=tmp_path / "logs"),
    )
    rc = cli.main(["clock", "run", "--as-clock", "--config", str(user_config)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "slimemold clock run:" in err

    state_dir = fake_home / ".local/state/slimemold/clock"
    rc_status = cli.main(["clock", "status", "--state-dir", str(state_dir), "--json"])
    assert rc_status == 0
    status_doc = json.loads(capsys.readouterr().out)
    assert status_doc["running"] is False
    assert status_doc["startup_error"] is not None
    assert status_doc["startup_error"]["message"]

    tick_log = (fake_home / "Library/Logs/slimemold/tick.log").read_text(encoding="utf-8")
    assert "supervisor-start-error" in tick_log


def test_as_clock_refuses_conflicting_launchd_and_records_startup_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "service-home"
    fake_home.mkdir()
    log_dir = tmp_path / "logs"
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(log_dir=log_dir),
    )
    loaded = clock_service_cfg.read_clock_service_config(
        config_path,
        fake_home,
        require_protected=False,
    )

    monkeypatch.setattr(service_policy, "service_home", lambda: fake_home)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(frozenset({"alice"}), pause_marker=tmp_path / "pause"),
    )
    monkeypatch.setattr(
        clock_service_cfg,
        "read_clock_service_config",
        lambda path, home, **kwargs: loaded,
    )
    monkeypatch.setattr(
        clock_install,
        "discover",
        lambda home, uid: clock_install.ClockInstallation(
            label="org.example.slimemold-clock",
            supervised=True,
            service_config=config_path,
        ),
    )
    monkeypatch.setattr(
        clock_service_cfg,
        "conflicting_launchd_labels",
        lambda uid, *, own_label=None, replaces=(), timeout_secs=5, runner=None: (
            "org.example.slimemold-tick",
        ),
    )

    rc = cli.main(["clock", "run", "--as-clock", "--config", str(config_path)])
    assert rc == 1
    assert "conflicting LaunchAgents" in capsys.readouterr().err

    state_dir = fake_home / ".local/state/slimemold/clock"
    rc_status = cli.main(["clock", "status", "--state-dir", str(state_dir), "--json"])
    assert rc_status == 0
    status_doc = json.loads(capsys.readouterr().out)
    assert status_doc["running"] is False
    assert status_doc["startup_error"] is not None
    assert "org.example.slimemold-tick" in status_doc["startup_error"]["message"]

    tick_log = (log_dir / "tick.log").read_text(encoding="utf-8")
    assert "supervisor-conflict" in tick_log


def test_as_clock_refuses_interactive_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "service-home"
    fake_home.mkdir()
    monkeypatch.setattr(service_policy, "service_home", lambda: fake_home)

    cases = (
        ["clock", "run", "--as-clock", "--state-dir", str(tmp_path / "other")],
        ["clock", "run", "--as-clock", "--pause-marker", str(tmp_path / "pause")],
        ["clock", "run", "--as-clock", "--no-conflict-check"],
        ["clock", "run", "--as-clock", "--entrypoint", str(tmp_path / "fake-slimemold")],
        ["clock", "run", "--as-clock", "--config", "relative.toml"],
    )
    for argv in cases:
        rc = cli.main(argv)
        assert rc == 1
        assert "slimemold clock run:" in capsys.readouterr().err


def test_clock_exec_refuses_digest_change_store_tamper_and_bad_base_env(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    store = _write_store(tmp_path / "secrets.sops.yaml")
    other_store = _write_store(tmp_path / "other.sops.yaml")
    injector = _write_fake_injector(tmp_path / "fake-injector", {"GH_TOKEN": "tok-1"})
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=tmp_path / "logs",
            injector_path=injector,
            store_path=store,
            poll_required=["GH_TOKEN"],
        ),
    )
    loaded = clock_service_cfg.read_clock_service_config(config_path, home, require_protected=False)
    marker = tmp_path / "must-not-run"
    target = _write_executable(
        tmp_path / "target",
        f"#!{PYTHON}\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
    )
    base_env = clock_exec.clean_base_env(loaded, home, as_clock=False)

    # 1. Wrong digest (config changed during injection) -> refused.
    target_argv = (str(target),)
    bad_digest_argv = list(
        clock_exec.trampoline_argv(
            Path(PYTHON),
            clock_exec.ExecRequest(
                target_argv=target_argv,
                config_path=config_path,
                digest="0" * 64,
                args_digest=clock_exec.args_digest(target_argv),
                job_name="poll",
                base_env=base_env,
            ),
        )
    )
    res = subprocess.run(
        bad_digest_argv,
        env={**base_env, "SECRETS_STORE": str(store), "GH_TOKEN": "tok-1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "changed during injection" in res.stderr
    assert not marker.exists()

    # 2. Tampered SECRETS_STORE -> refused.
    good_argv = list(
        clock_exec.trampoline_argv(
            Path(PYTHON),
            clock_exec.ExecRequest(
                target_argv=target_argv,
                config_path=config_path,
                digest=loaded.digest,
                args_digest=clock_exec.args_digest(target_argv),
                job_name="poll",
                base_env=base_env,
            ),
        )
    )
    res_store = subprocess.run(
        good_argv,
        env={**base_env, "SECRETS_STORE": str(other_store), "GH_TOKEN": "tok-1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_store.returncode == 1
    assert "SECRETS_STORE does not name the configured store" in res_store.stderr
    assert not marker.exists()

    # 3. Smuggled secret in --base-env-json -> refused.
    with pytest.raises(ValueError, match="invalid --base-env-json"):
        clock_exec.decode_base_env(json.dumps({"HOME": str(home), "GH_TOKEN": "smuggled"}))

    # 4. store_environment rejects symlink, group-writable, forbidden, and caller store.
    symlink_store = tmp_path / "link.sops.yaml"
    symlink_store.symlink_to(store)
    with pytest.raises(ValueError, match="symlink"):
        store_environment(
            Injector(
                command=(str(injector),),
                env={},
                store=symlink_store,
                store_variable="SECRETS_STORE",
                forbidden_stores=(),
                forbid_caller_store=False,
            ),
            home,
            {},
        )

    writable_store = _write_store(tmp_path / "writable.sops.yaml")
    writable_store.chmod(0o660)
    with pytest.raises(ValueError, match="only its owner"):
        store_environment(
            Injector(
                command=(str(injector),),
                env={},
                store=writable_store,
                store_variable="SECRETS_STORE",
                forbidden_stores=(),
                forbid_caller_store=False,
            ),
            home,
            {},
        )

    with pytest.raises(ValueError, match="must not use"):
        store_environment(
            Injector(
                command=(str(injector),),
                env={},
                store=store,
                store_variable="SECRETS_STORE",
                forbidden_stores=(store,),
                forbid_caller_store=False,
            ),
            home,
            {},
        )

    with pytest.raises(ValueError, match="must not use"):
        store_environment(
            Injector(
                command=(str(injector),),
                env={},
                store=store,
                store_variable="SECRETS_STORE",
                forbidden_stores=(),
                forbid_caller_store=True,
            ),
            home,
            {"SECRETS_STORE": str(store)},
        )


def test_clock_status_before_any_run_reports_not_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(["clock", "status", "--state-dir", str(tmp_path / "fresh"), "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc == {
        "schema_version": 1,
        "running": False,
        "pid": None,
        "started_at": None,
        "updated_at": None,
        "active": [],
        "jobs": {},
        "startup_error": None,
        "config_error": None,
        "conflict_error": None,
        "held_lanes": [],
    }


def test_clock_exec_in_process_prepare_finish_priority_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    store = _write_store(tmp_path / "secrets.sops.yaml")
    injector = _write_fake_injector(tmp_path / "fake-injector", {})
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=tmp_path / "logs",
            injector_path=injector,
            store_path=store,
            poll_required=["GH_TOKEN"],
            waiting_required=["GH_TOKEN"],
        ),
    )
    loaded = clock_service_cfg.read_clock_service_config(config_path, home, require_protected=False)
    base_env = clock_exec.clean_base_env(
        loaded,
        home,
        as_clock=False,
        caller_env={"XDG_CONFIG_HOME": str(tmp_path / "cfg"), "TMPDIR": str(tmp_path)},
    )
    assert base_env["XDG_CONFIG_HOME"] == str(tmp_path / "cfg")
    assert base_env["TMPDIR"] == str(tmp_path)

    exec_calls: list[tuple[str, list[str], dict[str, str]]] = []

    class _ExecIntercepted(BaseException):
        pass

    def fake_execve(prog: str, argv: list[str], env: dict[str, str]) -> None:
        exec_calls.append((prog, argv, env))
        raise _ExecIntercepted

    priority_calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(os, "execve", fake_execve)
    monkeypatch.setattr(
        process_group,
        "apply_low_priority",
        lambda *, nice=0, low_priority_io=False: priority_calls.append((nice, low_priority_io)),
    )

    # 1. Priority-only mode
    with pytest.raises(_ExecIntercepted):
        clock_exec.main(
            ["--nice", "5", "--low-priority-io", "--", "/bin/echo", "hi"],
            env=base_env,
        )
    assert priority_calls == [(5, True)]
    assert exec_calls[-1][0] == "/bin/echo"

    # 2. Prepare mode with injector
    with pytest.raises(_ExecIntercepted):
        clock_exec.main(
            [
                "--prepare",
                "--config",
                str(config_path),
                "--digest",
                loaded.digest,
                "--job",
                "waiting",
                "--base-env-json",
                clock_exec.encode_base_env(base_env),
                "--",
                "/opt/example/bin/slimemold",
                "waiting",
                "collect",
            ],
            env={},
        )
    prog, argv, env_sent = exec_calls[-1]
    assert prog == str(injector)
    assert env_sent["SECRETS_STORE"] == str(store.resolve())
    assert env_sent["INJECTOR_ONLY"] == "injector-only-val"
    assert "--digest" in argv and loaded.digest in argv

    # 3. Finish mode with injector (strips unrelated + store + injector.env)
    injected_value = "tok-abc"
    poll_target = ("/opt/example/bin/slimemold", "poll", "--apply")
    with pytest.raises(_ExecIntercepted):
        clock_exec.main(
            [
                "--config",
                str(config_path),
                "--digest",
                loaded.digest,
                "--args-digest",
                clock_exec.args_digest(poll_target),
                "--job",
                "poll",
                "--base-env-json",
                clock_exec.encode_base_env(base_env),
                "--",
                *poll_target,
            ],
            env={
                "SECRETS_STORE": str(store.resolve()),
                "INJECTOR_ONLY": "injector-only-val",
                "GH_TOKEN": injected_value,
                "UNRELATED": "drop-me",
            },
        )
    prog, argv, final_env = exec_calls[-1]
    assert prog == "/opt/example/bin/slimemold"
    assert final_env["GH_TOKEN"] == injected_value
    assert "UNRELATED" not in final_env
    assert "SECRETS_STORE" not in final_env
    assert "INJECTOR_ONLY" not in final_env

    # 4. Finish mode missing required secret
    rc = clock_exec.main(
        [
            "--config",
            str(config_path),
            "--digest",
            loaded.digest,
            "--args-digest",
            clock_exec.args_digest(("/opt/example/bin/slimemold", "poll")),
            "--job",
            "poll",
            "--base-env-json",
            clock_exec.encode_base_env(base_env),
            "--",
            "/opt/example/bin/slimemold",
            "poll",
        ],
        env={"SECRETS_STORE": str(store.resolve())},
    )
    assert rc == 1
    assert "missing required secrets: GH_TOKEN" in capsys.readouterr().err

    # 5. Config with secrets and no [injector] is rejected; without secrets ambient env is stripped.
    bad_no_inj_path = _write_clock_service_toml(
        tmp_path / "bad-no-inj.toml",
        _ServiceTomlOptions(log_dir=tmp_path / "logs", poll_required=["GH_TOKEN"]),
    )
    rc = clock_exec.main(
        [
            "--prepare",
            "--config",
            str(bad_no_inj_path),
            "--job",
            "poll",
            "--",
            "/bin/echo",
            "ok",
        ],
        env={"HOME": str(home), "GH_TOKEN": "ambient-ignored"},
    )
    assert rc == 1
    assert "require an [injector] table" in capsys.readouterr().err

    no_inj_path = _write_clock_service_toml(
        tmp_path / "no-inj.toml",
        _ServiceTomlOptions(log_dir=tmp_path / "logs"),
    )
    no_inj = clock_service_cfg.read_clock_service_config(no_inj_path, home, require_protected=False)
    with pytest.raises(_ExecIntercepted):
        clock_exec.main(
            [
                "--config",
                str(no_inj_path),
                "--digest",
                no_inj.digest,
                "--args-digest",
                clock_exec.args_digest(("/bin/echo", "ok")),
                "--job",
                "tick",
                "--",
                "/bin/echo",
                "ok",
            ],
            env={"HOME": str(home), "GH_TOKEN": "ambient-ignored"},
        )
    assert "GH_TOKEN" not in exec_calls[-1][2]


def test_clock_exec_validation_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    store = _write_store(tmp_path / "secrets.sops.yaml")
    injector = _write_fake_injector(tmp_path / "fake-injector", {})
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=tmp_path / "logs",
            injector_path=injector,
            store_path=store,
            poll_required=["GH_TOKEN"],
        ),
    )
    loaded = clock_service_cfg.read_clock_service_config(config_path, home, require_protected=False)
    base_env = clock_exec.clean_base_env(loaded, home, as_clock=False)
    echo_digest = clock_exec.args_digest(("/bin/echo",))
    for bad_argv in (
        ["--nice", "1"],
        ["--nice", "1", "--"],
        ["--nice", "-1", "--", "/bin/echo"],
        ["--config", str(config_path), "--", "/bin/echo"],
        ["--as-clock", "--", "/bin/echo"],
        [
            "--as-clock",
            "--base-env-json",
            clock_exec.encode_base_env(base_env),
            "--config",
            str(config_path),
            "--job",
            "poll",
            "--",
            "/bin/echo",
        ],
        ["--base-env-json", "not-json", "--", "/bin/echo"],
        ["--base-env-json", "[]", "--", "/bin/echo"],
        [
            "--config",
            "rel.toml",
            "--job",
            "poll",
            "--digest",
            "abc",
            "--args-digest",
            echo_digest,
            "--",
            "/bin/echo",
        ],
        ["--config", str(config_path), "--job", "poll", "--", "/bin/echo"],
        [
            "--config",
            str(config_path),
            "--digest",
            loaded.digest,
            "--job",
            "poll",
            "--",
            "/bin/echo",
        ],
        [
            "--config",
            str(config_path),
            "--digest",
            loaded.digest,
            "--args-digest",
            "0" * 64,
            "--job",
            "poll",
            "--",
            "/bin/echo",
        ],
        [
            "--config",
            str(config_path),
            "--digest",
            loaded.digest,
            "--args-digest",
            echo_digest,
            "--job",
            "unknown-job",
            "--",
            "/bin/echo",
        ],
    ):
        assert clock_exec.main(bad_argv, env={"HOME": str(home)}) == 1
        assert "slimemold clock exec:" in capsys.readouterr().err


def test_clock_service_in_process_lanes_lock_probe_and_conflict_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    store = _write_store(tmp_path / "secrets.sops.yaml")
    injector = _write_fake_injector(tmp_path / "fake-injector", {})
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=tmp_path / "logs",
            injector_path=injector,
            store_path=store,
            poll_required=["GH_TOKEN"],
            waiting_required=["GH_TOKEN"],
        ),
    )
    fake_entry = _write_executable(tmp_path / "fake-slimemold", f"#!{PYTHON}\n")
    captured_specs: list[SupervisorSpec] = []

    def _capture_spec(spec: SupervisorSpec) -> int:
        captured_specs.append(spec)
        return 0

    monkeypatch.setattr(supervisor, "run_supervisor", _capture_spec)
    monkeypatch.setattr(
        clock_service_cfg,
        "conflicting_launchd_labels",
        lambda uid, *, own_label=None, replaces=(), timeout_secs=5, runner=None: (),
    )

    rc = cli.main(
        [
            "clock",
            "run",
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--entrypoint",
            str(fake_entry),
            "--label",
            "org.example.slimemold-clock",
            "--pause-marker",
            str(tmp_path / "pause.flag"),
        ]
    )
    assert rc == 0
    assert len(captured_specs) == 1
    spec = captured_specs[0]
    assert spec.pause_marker == (tmp_path / "pause.flag").absolute()
    assert spec.conflict_check is not None
    assert spec.conflict_check() is None
    assert spec.runtime_conflict_check is not None
    assert spec.runtime_conflict_check() is None
    poll_lane = next(lane for lane in spec.timed_lanes if lane.name == "poll")
    builder = poll_lane.steps[0].secret_env_builder
    assert builder is not None
    built_argv, built_env = builder(poll_lane.steps[0], 10, 11)
    assert built_argv[0] == str(injector)
    assert "--log-fd" in built_argv and "10" in built_argv
    assert "--status-fd" in built_argv and "11" in built_argv
    assert built_env["SECRETS_STORE"] == str(store.resolve())

    # Non-executable entrypoint fails startup cleanly.
    bad_entry = tmp_path / "not-exec"
    bad_entry.write_text("hi", encoding="utf-8")
    rc_bad = cli.main(
        [
            "clock",
            "run",
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state-bad"),
            "--entrypoint",
            str(bad_entry),
            "--no-conflict-check",
        ]
    )
    assert rc_bad == 1
    assert "not an executable file" in capsys.readouterr().err

    # Conflict check fails closed at startup; runtime check ignores unreadable launchd output.
    monkeypatch.setattr(
        clock_service_cfg,
        "conflicting_launchd_labels",
        lambda uid, *, own_label=None, replaces=(), timeout_secs=5, runner=None: (
            _ for _ in ()
        ).throw(ValueError("launchctl failed")),
    )
    rc_err = cli.main(
        [
            "clock",
            "run",
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state2"),
            "--entrypoint",
            str(fake_entry),
            "--label",
            "org.example.slimemold-clock",
        ]
    )
    assert rc_err == 0
    assert captured_specs[-1].conflict_check is not None
    assert captured_specs[-1].conflict_check() == "launchctl failed"
    assert captured_specs[-1].runtime_conflict_check is not None
    with pytest.raises(ValueError, match="launchctl failed"):
        captured_specs[-1].runtime_conflict_check()


def test_clock_status_lock_probe_errors_and_plain_lane_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_entry = _write_executable(tmp_path / "fake-slimemold", f"#!{PYTHON}\n")
    captured_specs: list[SupervisorSpec] = []

    def _capture_spec(spec: SupervisorSpec) -> int:
        captured_specs.append(spec)
        return 0

    monkeypatch.setattr(supervisor, "run_supervisor", _capture_spec)

    # Lock probe on symlink lock file and non-regular lock file.
    bad_state = tmp_path / "bad-state"
    bad_state.mkdir()
    (bad_state / supervisor_state.LOCK_FILENAME).symlink_to(tmp_path / "nope")
    assert cli.main(["clock", "status", "--state-dir", str(bad_state), "--json"]) == 1
    assert "symlink" in capsys.readouterr().err

    dir_state = tmp_path / "dir-state"
    dir_state.mkdir()
    (dir_state / supervisor_state.LOCK_FILENAME).mkdir()
    assert cli.main(["clock", "status", "--state-dir", str(dir_state), "--json"]) == 1
    assert "not a regular lock file" in capsys.readouterr().err

    # Waiting disabled & waiting without secrets & resources nice=0 paths.
    plain_config = tmp_path / "plain.toml"
    plain_config.write_text(
        f'log_dir = "{tmp_path / "logs"}"\n'
        'alert_command = "/opt/example/bin/notify"\n'
        "\n"
        "[jobs.resources]\n"
        "nice = 0\n"
        "low_priority_io = false\n"
        "\n"
        "[jobs.waiting]\n"
        "enabled = false\n",
        encoding="utf-8",
    )
    plain_config.chmod(0o600)
    rc_plain = cli.main(
        [
            "clock",
            "run",
            "--config",
            str(plain_config),
            "--state-dir",
            str(tmp_path / "state-plain"),
            "--entrypoint",
            str(fake_entry),
            "--no-conflict-check",
        ]
    )
    assert rc_plain == 0
    plain_spec = captured_specs[-1]
    assert plain_spec.always_on_lanes == ()
    res_lane = next(lane for lane in plain_spec.timed_lanes if lane.name == "resources")
    assert res_lane.steps[0].argv[0] == str(fake_entry.resolve())
    assert res_lane.steps[0].env[clock_install.ALERT_COMMAND] == "/opt/example/bin/notify"


def test_clock_exec_as_clock_and_target_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service_home = tmp_path / "service-home"
    service_home.mkdir()
    store = _write_store(tmp_path / "secrets.sops.yaml")
    injector = _write_fake_injector(tmp_path / "fake-injector", {})
    extra_cmd = _write_executable(tmp_path / "backup-tool", f"#!{PYTHON}\n")
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=tmp_path / "logs",
            injector_path=injector,
            store_path=store,
            poll_required=["GH_TOKEN"],
            waiting_required=["GH_TOKEN"],
            extra_toml=(
                "[[timed_jobs]]\n"
                'name = "backup"\n'
                f'argv = ["{extra_cmd}", "--run"]\n'
                "interval_secs = 10\n"
                "timeout_secs = 5\n"
                'required_secrets = ["BACKUP_KEY"]\n'
            ),
        ),
    )
    loaded = clock_service_cfg.read_clock_service_config(
        config_path, service_home, require_protected=False
    )
    installed = clock_exec.installed_slimemold()

    # trampoline_argv emits --as-clock and --args-digest.
    poll_target = (str(installed), "poll", "--as-clock", "--apply")
    tramp = clock_exec.trampoline_argv(
        Path(PYTHON),
        clock_exec.ExecRequest(
            target_argv=poll_target,
            config_path=config_path,
            digest=loaded.digest,
            args_digest=clock_exec.args_digest(poll_target),
            job_name="poll",
            as_clock=True,
        ),
    )
    assert "--as-clock" in tramp
    assert "--args-digest" in tramp

    # Real user-owned config is rejected under --as-clock (no monkeypatch on read_clock_service_config).
    monkeypatch.setattr(service_policy, "service_home", lambda: service_home)
    rc_untrusted = clock_exec.main(
        [
            "--prepare",
            "--config",
            str(config_path),
            "--job",
            "waiting",
            "--as-clock",
            "--",
            str(installed),
            "waiting",
            "collect",
            "--as-clock",
        ],
        env={"HOME": str(tmp_path / "wrong-home")},
    )
    assert rc_untrusted == 1
    assert "slimemold clock exec:" in capsys.readouterr().err

    monkeypatch.setattr(
        clock_service_cfg,
        "read_clock_service_config",
        lambda path, home, **kwargs: loaded,
    )
    exec_calls: list[tuple[str, list[str], dict[str, str]]] = []

    class _ExecIntercepted(BaseException):
        pass

    def fake_execve(prog: str, argv: list[str], env: dict[str, str]) -> None:
        exec_calls.append((prog, argv, env))
        raise _ExecIntercepted

    monkeypatch.setattr(os, "execve", fake_execve)

    # --as-clock rejects non-installed target commands and altered flags.
    for bad_target in (
        ["/bin/sh", "-c", "env"],
        [str(installed), "poll"],
        [str(installed), "poll", "--apply"],
        ["relative/slimemold", "poll", "--as-clock", "--apply"],
    ):
        rc_bad = clock_exec.main(
            [
                "--config",
                str(config_path),
                "--digest",
                loaded.digest,
                "--args-digest",
                clock_exec.args_digest(bad_target),
                "--job",
                "poll",
                "--as-clock",
                "--",
                *bad_target,
            ],
            env={"SECRETS_STORE": str(store.resolve()), "GH_TOKEN": "tok-1"},
        )
        assert rc_bad == 1
        assert "slimemold clock exec:" in capsys.readouterr().err

    # [[timed_jobs]] rejects modified argv in both --prepare and finish modes.
    for extra_bad_argv in (
        [
            "--prepare",
            "--config",
            str(config_path),
            "--job",
            "backup",
            "--as-clock",
            "--",
            str(extra_cmd),
            "--tampered",
        ],
        [
            "--config",
            str(config_path),
            "--digest",
            loaded.digest,
            "--args-digest",
            clock_exec.args_digest((str(extra_cmd),)),
            "--job",
            "backup",
            "--as-clock",
            "--",
            str(extra_cmd),
        ],
    ):
        assert clock_exec.main(extra_bad_argv, env={"SECRETS_STORE": str(store.resolve())}) == 1
        assert "does not match configured timed job" in capsys.readouterr().err

    # --as-clock prepare uses service_home() and clean_base_env(..., as_clock=True).
    waiting_target = (str(installed), "waiting", "collect", "--as-clock")
    with pytest.raises(_ExecIntercepted):
        clock_exec.main(
            [
                "--prepare",
                "--config",
                str(config_path),
                "--digest",
                loaded.digest,
                "--args-digest",
                clock_exec.args_digest(waiting_target),
                "--job",
                "waiting",
                "--as-clock",
                "--",
                *waiting_target,
            ],
            env={
                "HOME": str(tmp_path / "wrong-home"),
                "XDG_CONFIG_HOME": str(tmp_path / "wrong-xdg"),
                "TMPDIR": str(tmp_path / "wrong-tmp"),
            },
        )
    prog, argv, sent_env = exec_calls[-1]
    assert prog == str(injector)
    assert sent_env["HOME"] == str(service_home)
    assert "XDG_CONFIG_HOME" not in sent_env
    assert "TMPDIR" not in sent_env
    assert "--as-clock" in argv and "--args-digest" in argv

    # --as-clock finish succeeds with installed slimemold binary and strips ambient env.
    injected_val = "val-as-clock"
    with pytest.raises(_ExecIntercepted):
        clock_exec.main(
            [
                "--config",
                str(config_path),
                "--digest",
                loaded.digest,
                "--args-digest",
                clock_exec.args_digest(poll_target),
                "--job",
                "poll",
                "--as-clock",
                "--",
                *poll_target,
            ],
            env={
                "HOME": str(tmp_path / "wrong-home"),
                "XDG_CONFIG_HOME": str(tmp_path / "wrong-xdg"),
                "SECRETS_STORE": str(store.resolve()),
                "GH_TOKEN": injected_val,
                "UNRELATED": "drop",
            },
        )
    prog, _argv, final_env = exec_calls[-1]
    assert prog == str(installed)
    assert final_env["HOME"] == str(service_home)
    assert final_env["GH_TOKEN"] == injected_val
    assert "XDG_CONFIG_HOME" not in final_env
    assert "UNRELATED" not in final_env


def test_as_clock_records_startup_error_when_installed_policy_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "service-home"
    fake_home.mkdir()
    log_dir = tmp_path / "logs"
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(log_dir=log_dir),
    )
    loaded = clock_service_cfg.read_clock_service_config(
        config_path, fake_home, require_protected=False
    )
    monkeypatch.setattr(service_policy, "service_home", lambda: fake_home)
    monkeypatch.setattr(
        clock_service_cfg,
        "read_clock_service_config",
        lambda path, home, **kwargs: loaded,
    )
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: (_ for _ in ()).throw(ValueError("corrupt /etc/slimemold/clock.toml")),
    )

    rc = cli.main(["clock", "run", "--as-clock", "--config", str(config_path)])
    assert rc == 1
    assert "corrupt /etc/slimemold/clock.toml" in capsys.readouterr().err

    state_dir = fake_home / ".local/state/slimemold/clock"
    state = supervisor_state.load_state(state_dir)
    assert state is not None
    assert state.startup_error is not None
    assert "corrupt /etc/slimemold/clock.toml" in state.startup_error.message
    tick_log = (log_dir / "tick.log").read_text(encoding="utf-8")
    assert "supervisor-start-error" in tick_log


def test_clock_plist_defaults_and_home_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    label = "org.example.slimemold-clock"
    service_home = tmp_path / "service-user"
    default_cfg = tmp_path / "etc-clock-service.toml"
    default_cfg.write_text("drain_limit_secs = 10\n", encoding="utf-8")
    monkeypatch.setattr(clock_service_cfg, "SERVICE_CONFIG", default_cfg)

    # Default --config and default --program (under pytest / python -m) with --home.
    rc = cli.main(["clock", "plist", "--label", label, "--home", str(service_home)])
    assert rc == 0
    parsed = plistlib.loads(capsys.readouterr().out.encode("utf-8"))
    assert parsed["ProgramArguments"][0] == str(Path(sys.prefix).absolute() / "bin/slimemold")
    assert "--config" in parsed["ProgramArguments"]
    assert str(default_cfg) in parsed["ProgramArguments"]
    assert parsed["StandardOutPath"] == str(
        service_home / clock_service_cfg.DEFAULT_LOG_DIR / "supervisor.log"
    )

    # Root without --home is refused when log_dir uses default or ~/.
    root_home = tmp_path / "root-home"
    monkeypatch.setattr(os, "getuid", lambda: 0)
    monkeypatch.setenv("HOME", str(root_home))
    assert cli.main(["clock", "plist", "--label", label]) == 1
    assert "--home is required" in capsys.readouterr().err

    tilde_cfg = tmp_path / "tilde.toml"
    tilde_cfg.write_text('log_dir = "~/custom-logs"\n', encoding="utf-8")
    assert cli.main(["clock", "plist", "--label", label, "--config", str(tilde_cfg)]) == 1
    assert "--home is required" in capsys.readouterr().err

    # Root with --home succeeds and expands ~/ against --home.
    assert (
        cli.main(
            [
                "clock",
                "plist",
                "--label",
                label,
                "--config",
                str(tilde_cfg),
                "--home",
                str(service_home),
            ]
        )
        == 0
    )
    tilde_plist = plistlib.loads(capsys.readouterr().out.encode("utf-8"))
    assert tilde_plist["StandardOutPath"] == str(service_home / "custom-logs/supervisor.log")

    # Root without --home succeeds when log_dir is explicit outside root's home.
    explicit_cfg = tmp_path / "explicit.toml"
    explicit_cfg.write_text(f'log_dir = "{tmp_path / "var-log"}"\n', encoding="utf-8")
    assert cli.main(["clock", "plist", "--label", label, "--config", str(explicit_cfg)]) == 0
    explicit_plist = plistlib.loads(capsys.readouterr().out.encode("utf-8"))
    assert explicit_plist["StandardOutPath"] == str(tmp_path / "var-log/supervisor.log")


def test_forbid_caller_store_blocks_waiting_lane_in_interactive_mode(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config_home = tmp_path / "xdg-config"
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    capture_dir = tmp_path / "capture"
    home.mkdir()
    _write_poll_toml(config_home)

    store = _write_store(tmp_path / "secrets.sops.yaml")
    injector = _write_fake_injector(
        tmp_path / "fake-injector",
        {"GH_TOKEN": "secret-1"},
    )
    fake_slimemold = _write_fake_slimemold(tmp_path / "fake-slimemold", capture_dir)
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=log_dir,
            injector_path=injector,
            store_path=store,
            poll_required=["GH_TOKEN"],
            waiting_required=["GH_TOKEN"],
        ),
    )

    sup_env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "XDG_CONFIG_HOME": str(config_home),
        "SECRETS_STORE": str(store),
    }
    proc = subprocess.Popen(
        _supervisor_cmd(config_path=config_path, state_dir=state_dir, entrypoint=fake_slimemold),
        env=sup_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until(
            lambda: (
                all(
                    (capture_dir / f"{name}.json").is_file()
                    for name in ("tick", "nudge", "resources")
                )
                and (log_dir / "waiting.log").is_file()
                and "job-start-failed" in (log_dir / "waiting.log").read_text(encoding="utf-8")
                and (log_dir / "tick.log").is_file()
                and "job-start-failed" in (log_dir / "tick.log").read_text(encoding="utf-8")
            ),
            timeout=10.0,
        )
    finally:
        _stdout, stderr = _stop_process(proc)

    assert proc.returncode == 0, stderr
    assert not (capture_dir / "poll.json").exists()
    assert not (capture_dir / "waiting_serve.json").exists()
    assert "must not use" in (log_dir / "waiting.log").read_text(encoding="utf-8")
    assert "must not use" in (log_dir / "tick.log").read_text(encoding="utf-8")


def test_clock_service_module_exports() -> None:
    assert callable(clock_service.add_clock)
    assert callable(clock_service.run_clock_cli)


def test_installed_paths_reads_clock_service_toml_as_single_source_of_truth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg_path = tmp_path / "clock-service.toml"
    cfg_path.write_text(
        'path = ["/opt/example/new-bin", "/usr/bin", "/bin"]\n'
        'alert_command = "/opt/example/new-alert"\n',
        encoding="utf-8",
    )
    cfg_path.chmod(0o600)
    loaded = clock_service_cfg.read_clock_service_config(cfg_path, home, require_protected=False)
    base = common.ClockPaths(
        home=home,
        config_home=home / ".config",
        state_dir=home / ".local/state/slimemold/clock",
        env={"HOME": str(home), "PATH": os.defpath, "LANG": "en_US.UTF-8"},
    )

    # Supervised install with service_config reads PATH & alert_command from clock-service.toml
    # instead of stale plist EnvironmentVariables.
    monkeypatch.setattr(
        clock_install,
        "discover",
        lambda _home, _uid: clock_install.ClockInstallation(
            "org.example.slimemold-clock",
            path="/opt/stale/bin",
            alert_command="/opt/stale/alert",
            supervised=True,
            service_config=cfg_path,
        ),
    )
    monkeypatch.setattr(
        clock_service_cfg,
        "read_clock_service_config",
        lambda path, _home, **kwargs: (
            loaded
            if path == cfg_path and kwargs.get("require_protected") is True
            else (_ for _ in ()).throw(AssertionError(f"unexpected call: {path}, {kwargs}"))
        ),
    )
    resolved = common.installed_paths(base)
    assert resolved is not None
    assert resolved.env["PATH"] == "/opt/example/new-bin:/usr/bin:/bin"
    assert resolved.alert_command == "/opt/example/new-alert"

    # Fallback when service_config is None and SERVICE_CONFIG does not exist.
    monkeypatch.setattr(clock_service_cfg, "SERVICE_CONFIG", tmp_path / "absent.toml")
    monkeypatch.setattr(
        clock_install,
        "discover",
        lambda _home, _uid: clock_install.ClockInstallation(
            "org.example.slimemold-clock",
            path="/opt/fallback/bin",
            alert_command="/opt/fallback/alert",
            supervised=True,
            service_config=None,
        ),
    )
    fallback = common.installed_paths(base)
    assert fallback is not None
    assert fallback.env["PATH"] == "/opt/fallback/bin"
    assert fallback.alert_command == "/opt/fallback/alert"


def test_as_clock_label_verifies_target_plist_config_and_wires_paused_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "service-home"
    fake_home.mkdir()
    log_dir = tmp_path / "logs"
    extra_cmd = _write_executable(tmp_path / "extra-job", f"#!{PYTHON}\n")
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=log_dir,
            extra_toml=(
                "[[timed_jobs]]\n"
                'name = "extra"\n'
                f'argv = ["{extra_cmd}"]\n'
                "interval_secs = 10\n"
                "timeout_secs = 5\n"
            ),
        ),
    )
    loaded = clock_service_cfg.read_clock_service_config(
        config_path, fake_home, require_protected=False
    )
    monkeypatch.setattr(service_policy, "service_home", lambda: fake_home)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(frozenset({"alice"}), pause_marker=tmp_path / "pause"),
    )
    monkeypatch.setattr(
        clock_service_cfg,
        "read_clock_service_config",
        lambda path, home, **kwargs: loaded,
    )
    monkeypatch.setattr(
        clock_service_cfg,
        "conflicting_launchd_labels",
        lambda uid, *, own_label=None, replaces=(), timeout_secs=5, runner=None: (),
    )

    label = "org.example.slimemold-clock"
    # 1. Missing or non-supervised plist for --label is refused in --as-clock mode.
    monkeypatch.setattr(clock_install, "discover_label", lambda _label, _home, _uid: None)
    assert (
        cli.main(["clock", "run", "--as-clock", "--config", str(config_path), "--label", label])
        == 1
    )
    assert "not an installed supervised service" in capsys.readouterr().err

    # 2. Supervised plist pointing at a different --config is refused.
    other_config = tmp_path / "other-clock-service.toml"
    other_config.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        clock_install,
        "discover_label",
        lambda _label, _home, _uid: clock_install.ClockInstallation(
            label, supervised=True, service_config=other_config
        ),
    )
    assert (
        cli.main(["clock", "run", "--as-clock", "--config", str(config_path), "--label", label])
        == 1
    )
    assert "configures" in capsys.readouterr().err

    # 3. Matching verified supervised plist succeeds and sets paused_check + skip_while_paused.
    captured_specs: list[SupervisorSpec] = []

    def _capture(spec: SupervisorSpec) -> int:
        captured_specs.append(spec)
        return 0

    monkeypatch.setattr(supervisor, "run_supervisor", _capture)
    monkeypatch.setattr(
        clock_install,
        "discover_label",
        lambda _label, _home, _uid: clock_install.ClockInstallation(
            label, supervised=True, service_config=config_path
        ),
    )
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused", "marker present"),
    )
    assert (
        cli.main(["clock", "run", "--as-clock", "--config", str(config_path), "--label", label])
        == 0
    )
    assert len(captured_specs) == 1
    spec = captured_specs[0]
    assert spec.paused_check is not None
    assert spec.paused_check() is True
    extra_lane = next(lane for lane in spec.timed_lanes if lane.name == "extra")
    tick_lane = next(lane for lane in spec.timed_lanes if lane.name == "tick")
    assert extra_lane.skip_while_paused is True
    assert tick_lane.skip_while_paused is False


def test_clock_exec_as_clock_execs_resolved_installed_binary_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_home = tmp_path / "service-home"
    service_home.mkdir()
    store = _write_store(tmp_path / "secrets.enc")
    injector = _write_fake_injector(tmp_path / "fake-injector", {})
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=tmp_path / "logs",
            injector_path=injector,
            store_path=store,
            poll_required=["GH_TOKEN"],
        ),
    )
    loaded = clock_service_cfg.read_clock_service_config(
        config_path, service_home, require_protected=False
    )
    installed = clock_exec.installed_slimemold()
    symlink_bin = tmp_path / "slimemold"
    symlink_bin.symlink_to(installed)

    monkeypatch.setattr(service_policy, "service_home", lambda: service_home)
    monkeypatch.setattr(
        clock_service_cfg,
        "read_clock_service_config",
        lambda path, home, **kwargs: loaded,
    )
    exec_calls: list[tuple[str, list[str]]] = []

    class _Intercepted(BaseException):
        pass

    def fake_execve(prog: str, argv: list[str], _env: dict[str, str]) -> None:
        exec_calls.append((prog, argv))
        raise _Intercepted

    monkeypatch.setattr(os, "execve", fake_execve)
    target = (str(symlink_bin), "poll", "--as-clock", "--apply")
    with pytest.raises(_Intercepted):
        clock_exec.main(
            [
                "--config",
                str(config_path),
                "--digest",
                loaded.digest,
                "--args-digest",
                clock_exec.args_digest(target),
                "--job",
                "poll",
                "--as-clock",
                "--",
                *target,
            ],
            env={"SECRETS_STORE": str(store.resolve()), "GH_TOKEN": "tok-1"},
        )
    assert exec_calls[-1][0] == str(installed)
    assert exec_calls[-1][1][0] == str(installed)


def test_extra_timed_job_fixed_env_narrow_secrets_duration_and_no_stored_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    store = _write_store(tmp_path / "secrets.enc")
    injector_seen = tmp_path / "injector_env.json"
    job_seen = tmp_path / "job_env.json"

    usage_val = "val-usage-only"
    gh_val = "val-github-other"
    unused_val = "val-unused"
    injector = _write_executable(
        tmp_path / "fake-injector",
        f"""#!{PYTHON}
import json, os, sys
from pathlib import Path
Path({str(injector_seen)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
env = dict(os.environ)
env["USAGE_TOKEN"] = {usage_val!r}
env["GH_TOKEN"] = {gh_val!r}
env["UNUSED_SECRET"] = {unused_val!r}
os.execve(sys.argv[1], sys.argv[1:], env)
""",
    )
    extra_job = _write_executable(
        tmp_path / "usage-refresh",
        f"""#!{PYTHON}
import json, os, sys, time
from pathlib import Path
print("LOUD_STDOUT_MUST_NOT_BE_STORED", flush=True)
print("LOUD_STDERR_MUST_NOT_BE_STORED", file=sys.stderr, flush=True)
time.sleep(0.05)
Path({str(job_seen)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
""",
    )
    fake_slimemold = _write_executable(
        tmp_path / "slimemold",
        f"#!{PYTHON}\nimport sys\nsys.exit(0)\n",
    )
    custom_path = "/opt/usage-custom/bin:/usr/bin:/bin"
    config_path = tmp_path / "clock-service.toml"
    config_path.write_text(
        f"""
path = ["/usr/bin", "/bin"]
log_dir = {str(log_dir)!r}

[injector]
command = [{str(injector)!r}]
store = {str(store)!r}
store_variable = "SECRETS_STORE"

[injector.env]
INJECTOR_ONLY_VAR = "strip-me"

[jobs.tick]
interval_secs = 300

[jobs.resources]
interval_secs = 300

[jobs.waiting]
enabled = false

[[timed_jobs]]
name = "usage-refresh"
argv = [{str(extra_job)!r}]
interval_secs = 300
timeout_secs = 30
required_secrets = ["USAGE_TOKEN"]

[timed_jobs.env]
SSH_CONNECTION = "127.0.0.1 1 127.0.0.1 22"
PATH = {custom_path!r}
""",
        encoding="utf-8",
    )
    config_path.chmod(0o600)

    monkeypatch.setenv("HOME", str(home))
    results: list[int] = []
    thread = threading.Thread(
        target=lambda: results.append(
            cli.main(
                [
                    "clock",
                    "run",
                    "--config",
                    str(config_path),
                    "--state-dir",
                    str(state_dir),
                    "--entrypoint",
                    str(fake_slimemold),
                    "--no-conflict-check",
                ]
            )
        ),
        daemon=True,
    )
    thread.start()
    try:
        _wait_until(
            lambda: (
                job_seen.exists()
                and (st := supervisor_state.load_state(state_dir)) is not None
                and "usage-refresh" in st.jobs
                and not st.jobs["usage-refresh"].running
                and st.jobs["usage-refresh"].last_finished_at is not None
            ),
            timeout=10.0,
        )
        assert cli.main(["clock", "status", "--state-dir", str(state_dir), "--json"]) == 0
        status_doc = json.loads(capsys.readouterr().out)
    finally:
        _replace_executable(fake_slimemold, f"#!{PYTHON}\nimport sys\n# v2\nsys.exit(0)\n")
        thread.join(timeout=10)
    assert results == [0]

    job_env = json.loads(job_seen.read_text(encoding="utf-8"))
    assert (job_env["SSH_CONNECTION"], job_env["PATH"], job_env["USAGE_TOKEN"]) == (
        "127.0.0.1 1 127.0.0.1 22",
        custom_path,
        usage_val,
    )
    assert {"GH_TOKEN", "UNUSED_SECRET", "INJECTOR_ONLY_VAR"}.isdisjoint(job_env)

    inj_env = json.loads(injector_seen.read_text(encoding="utf-8"))
    assert inj_env["PATH"] == "/usr/bin:/bin"
    assert "SSH_CONNECTION" not in inj_env

    usage_snap = status_doc["jobs"]["usage-refresh"]
    assert (usage_snap["last_exit"], usage_snap["last_status"]) == (0, "ok")
    assert isinstance(usage_snap["last_duration_secs"], float)
    assert usage_snap["last_duration_secs"] >= 0.04

    for log_file in log_dir.iterdir():
        text = log_file.read_text(encoding="utf-8", errors="replace")
        for forbidden in (
            "LOUD_STDOUT_MUST_NOT_BE_STORED",
            "LOUD_STDERR_MUST_NOT_BE_STORED",
            usage_val,
            gh_val,
            unused_val,
        ):
            assert forbidden not in text


def _read_tick_events(log_dir: Path) -> list[dict[str, object]]:
    events_out: list[dict[str, object]] = []
    for line in (log_dir / "tick.log").read_text(encoding="utf-8").splitlines():
        if line.startswith("{"):
            events_out.append(json.loads(line))
    return events_out


def test_upgrade_during_poll_finishes_poll_records_it_and_starts_nothing_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".config/slimemold").mkdir(parents=True)
    (home / ".config/slimemold/poll.toml").write_text('[repo."example/demo"]\n', encoding="utf-8")
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    poll_started = tmp_path / "poll_started"
    poll_gate = tmp_path / "poll_gate"
    poll_finished = tmp_path / "poll_finished"
    calls_log = tmp_path / "calls.log"

    fake_slimemold = _write_executable(
        tmp_path / "slimemold",
        f"""#!{PYTHON}
import sys, time
from pathlib import Path
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
with Path({str(calls_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(cmd + "\\n")
if cmd == "poll":
    Path({str(poll_started)!r}).touch()
    deadline = time.monotonic() + 25.0
    while not Path({str(poll_gate)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    Path({str(poll_finished)!r}).touch()
sys.exit(0)
""",
    )
    config_path = tmp_path / "clock-service.toml"
    config_path.write_text(
        f"""
log_dir = {str(log_dir)!r}
[jobs.tick]
interval_secs = 1
[jobs.poll]
interval_secs = 1
[jobs.resources]
interval_secs = 1
[jobs.waiting]
enabled = false
""",
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    results: list[int] = []
    thread = threading.Thread(
        target=lambda: results.append(
            cli.main(
                [
                    "clock",
                    "run",
                    "--config",
                    str(config_path),
                    "--state-dir",
                    str(state_dir),
                    "--entrypoint",
                    str(fake_slimemold),
                    "--no-conflict-check",
                ]
            )
        ),
        daemon=True,
    )
    thread.start()
    try:
        _wait_until(poll_started.exists, timeout=10.0)
        _replace_executable(fake_slimemold, f"#!{PYTHON}\nimport sys\n# v2\nsys.exit(0)\n")
        _wait_until(
            lambda: any(
                ev.get("event") == "supervisor-drain" and ev.get("reason") == "upgrade"
                for ev in _read_tick_events(log_dir)
            ),
            timeout=10.0,
        )
        calls_at_drain = calls_log.read_text(encoding="utf-8").splitlines()
        # Wait past interval_secs=1 so due lanes would fire if drain failed to suppress them.
        time.sleep(1.3)
        assert not poll_finished.exists()
        assert thread.is_alive()
        assert calls_log.read_text(encoding="utf-8").splitlines() == calls_at_drain
        poll_gate.touch()
        thread.join(timeout=10.0)
    finally:
        poll_gate.touch()
        if thread.is_alive():
            thread.join(timeout=5.0)

    assert results == [0]
    assert poll_finished.exists()
    assert calls_log.read_text(encoding="utf-8").splitlines() == calls_at_drain
    st = supervisor_state.load_state(state_dir)
    assert st is not None
    assert (st.jobs["poll"].last_exit, st.jobs["poll"].last_status) == (0, "ok")


def test_upgrade_during_tick_finishes_tick_without_starting_nudge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    tick_started = tmp_path / "tick_started"
    tick_gate = tmp_path / "tick_gate"
    tick_finished = tmp_path / "tick_finished"
    nudge_ran = tmp_path / "nudge_ran"

    fake_slimemold = _write_executable(
        tmp_path / "slimemold",
        f"""#!{PYTHON}
import sys, time
from pathlib import Path
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "tick":
    Path({str(tick_started)!r}).touch()
    deadline = time.monotonic() + 25.0
    while not Path({str(tick_gate)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    Path({str(tick_finished)!r}).touch()
elif cmd == "nudge":
    Path({str(nudge_ran)!r}).touch()
sys.exit(0)
""",
    )
    config_path = tmp_path / "clock-service.toml"
    config_path.write_text(
        f"""
log_dir = {str(log_dir)!r}
[jobs.tick]
interval_secs = 300
[jobs.resources]
interval_secs = 300
[jobs.waiting]
enabled = false
""",
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    results: list[int] = []
    thread = threading.Thread(
        target=lambda: results.append(
            cli.main(
                [
                    "clock",
                    "run",
                    "--config",
                    str(config_path),
                    "--state-dir",
                    str(state_dir),
                    "--entrypoint",
                    str(fake_slimemold),
                    "--no-conflict-check",
                ]
            )
        ),
        daemon=True,
    )
    thread.start()
    try:
        _wait_until(tick_started.exists, timeout=10.0)
        _replace_executable(fake_slimemold, f"#!{PYTHON}\nimport sys\n# v2\nsys.exit(0)\n")
        _wait_until(
            lambda: any(
                ev.get("event") == "supervisor-drain" and ev.get("reason") == "upgrade"
                for ev in _read_tick_events(log_dir)
            ),
            timeout=10.0,
        )
        tick_gate.touch()
        thread.join(timeout=10.0)
    finally:
        tick_gate.touch()
        if thread.is_alive():
            thread.join(timeout=5.0)

    assert results == [0]
    assert tick_finished.exists()
    assert not nudge_ran.exists()
    st = supervisor_state.load_state(state_dir)
    assert st is not None
    assert (st.jobs["tick"].last_exit, st.jobs["tick"].last_status) == (0, "ok")
    assert st.jobs["nudge"].last_started_at is None


def _write_config_watch_fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path, str]:
    real_cfg_dir = tmp_path / "real-cfg"
    real_cfg_dir.mkdir(mode=0o700)
    link_cfg_dir = tmp_path / "link-cfg"
    link_cfg_dir.symlink_to(real_cfg_dir)
    store = _write_store(tmp_path / "secrets.enc")
    secret_runs = tmp_path / "secret_runs"
    tok_val = "val-live-reload"
    injector = _write_fake_injector(tmp_path / "fake-injector", {"JOB_TOKEN": tok_val})
    extra_job = _write_executable(
        tmp_path / "secret-job",
        f"""#!{PYTHON}
import os
from pathlib import Path
assert os.environ.get("JOB_TOKEN") == {tok_val!r}
with Path({str(secret_runs)!r}).open("a", encoding="utf-8") as fh:
    fh.write("ok\\n")
""",
    )
    log_dir = tmp_path / "logs"
    base_toml = (
        f"log_dir = {str(log_dir)!r}\n"
        f"[injector]\ncommand = [{str(injector)!r}]\n"
        f"store = {str(store)!r}\nstore_variable = 'SECRETS_STORE'\n"
        "[jobs.tick]\ninterval_secs = 300\n"
        "[jobs.resources]\ninterval_secs = 300\n"
        "[jobs.waiting]\nenabled = false\n"
        "[[timed_jobs]]\nname = 'secret-check'\n"
        f"argv = [{str(extra_job)!r}]\n"
        "interval_secs = 1\ntimeout_secs = 10\n"
        "required_secrets = ['JOB_TOKEN']\n"
    )
    real_cfg = real_cfg_dir / "clock-service.toml"
    real_cfg.write_text(base_toml, encoding="utf-8")
    real_cfg.chmod(0o600)
    return (
        real_cfg_dir,
        real_cfg,
        link_cfg_dir / "clock-service.toml",
        log_dir,
        secret_runs,
        base_toml,
    )


def test_config_watch_handles_invalid_untrusted_plist_only_and_valid_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = tmp_path / "state"
    fake_slimemold = _write_executable(
        tmp_path / "slimemold", f"#!{PYTHON}\nimport sys\nsys.exit(0)\n"
    )
    real_cfg_dir, real_cfg, config_path, log_dir, secret_runs, base_toml = (
        _write_config_watch_fixture(tmp_path)
    )
    monkeypatch.setenv("HOME", str(home))
    results: list[int] = []
    thread = threading.Thread(
        target=lambda: results.append(
            cli.main(
                [
                    "clock",
                    "run",
                    "--config",
                    str(config_path),
                    "--state-dir",
                    str(state_dir),
                    "--entrypoint",
                    str(fake_slimemold),
                    "--no-conflict-check",
                ]
            )
        ),
        daemon=True,
    )
    thread.start()
    try:
        _wait_until(
            lambda: (
                secret_runs.exists()
                and len(secret_runs.read_text(encoding="utf-8").splitlines()) >= 1
            ),
            timeout=10.0,
        )

        # 1. Invalid TOML -> keeps running, logs supervisor-config-error, visible in clock status.
        real_cfg.write_text("not = [valid toml\n", encoding="utf-8")
        _wait_until(
            lambda: (
                (st := supervisor_state.load_state(state_dir)) is not None
                and st.config_error is not None
                and "invalid TOML" in st.config_error.message
            ),
            timeout=10.0,
        )
        assert thread.is_alive()
        assert cli.main(["clock", "status", "--state-dir", str(state_dir), "--json"]) == 0
        invalid_status = json.loads(capsys.readouterr().out)
        assert invalid_status["running"] is True
        assert "invalid TOML" in invalid_status["config_error"]["message"]

        # 2. Untrusted resolved parent dir (through symlinked parent) -> keeps running, reports error.
        real_cfg.write_text(base_toml, encoding="utf-8")
        real_cfg_dir.chmod(0o775)
        _wait_until(
            lambda: (
                (st := supervisor_state.load_state(state_dir)) is not None
                and st.config_error is not None
                and "writable" in st.config_error.message
            ),
            timeout=10.0,
        )
        assert thread.is_alive()

        # 3. Plist-only edit -> clears error, logs notice, and secret-bearing job keeps succeeding.
        real_cfg_dir.chmod(0o700)
        real_cfg.write_text(f'session_type = "Aqua"\n{base_toml}', encoding="utf-8")
        _wait_until(
            lambda: (
                (st := supervisor_state.load_state(state_dir)) is not None
                and st.config_error is None
                and any(
                    ev.get("event") == "supervisor-config-plist-reload-needed"
                    and ev.get("fields") == ["session_type"]
                    for ev in _read_tick_events(log_dir)
                )
            ),
            timeout=10.0,
        )
        runs_before_plist_only = len(secret_runs.read_text(encoding="utf-8").splitlines())
        _wait_until(
            lambda: (
                len(secret_runs.read_text(encoding="utf-8").splitlines()) > runs_before_plist_only
            ),
            timeout=10.0,
        )
        assert thread.is_alive()

        # 4. Valid trusted runtime change -> drains with reason config-change and exits 0.
        real_cfg.write_text(
            f'session_type = "Aqua"\n{base_toml.replace("interval_secs = 300", "interval_secs = 120", 1)}',
            encoding="utf-8",
        )
        thread.join(timeout=10.0)
    finally:
        real_cfg_dir.chmod(0o700)
        if thread.is_alive():
            _replace_executable(fake_slimemold, f"#!{PYTHON}\nimport sys\n# stop\nsys.exit(0)\n")
            thread.join(timeout=5.0)

    assert results == [0]
    events_seen = _read_tick_events(log_dir)
    assert any(ev.get("event") == "supervisor-config-error" for ev in events_seen)
    assert any(ev.get("event") == "supervisor-config-recovered" for ev in events_seen)
    assert any(
        ev.get("event") == "supervisor-drain" and ev.get("reason") == "config-change"
        for ev in events_seen
    )


def test_sigchld_wakes_main_supervisor_for_discarded_output_job(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    fast_job = _write_executable(
        tmp_path / "fast-job",
        f"#!{PYTHON}\nimport sys\nsys.exit(0)\n",
    )
    driver = f"""
import os, sys
from pathlib import Path
from slimemold.scheduler.supervisor import (
    StepSpec, SupervisorSpec, SupervisorTiming, TimedLaneSpec, run_supervisor,
)
spec = SupervisorSpec(
    state_dir=Path({str(state_dir)!r}),
    log_dir=Path({str(log_dir)!r}),
    entrypoint=None,
    timed_lanes=(
        TimedLaneSpec(
            name="fast-discarded",
            interval_secs=3600.0,
            steps=(
                StepSpec(
                    name="fast-discarded",
                    argv=({str(fast_job)!r},),
                    env={{"PATH": os.environ["PATH"]}},
                    timeout_secs=10.0,
                    log_name="tick.log",
                    capture_output=False,
                ),
            ),
            primary_step="fast-discarded",
        ),
    ),
    always_on_lanes=(),
    timing=SupervisorTiming(poll_secs=10.0),
)
sys.exit(run_supervisor(spec))
"""
    proc = subprocess.Popen(
        [PYTHON, "-c", driver],
        env=dict(os.environ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until(
            lambda: (
                (st := supervisor_state.load_state(state_dir)) is not None
                and "fast-discarded" in st.jobs
                and st.jobs["fast-discarded"].last_status == "ok"
            ),
            timeout=15.0,
        )
        st = supervisor_state.load_state(state_dir)
        assert st is not None
        snap = st.jobs["fast-discarded"]
        assert snap.last_exit == 0
        # poll_secs=10.0; finishing well below 10s proves SIGCHLD woke select() immediately.
        assert snap.last_duration_secs is not None and snap.last_duration_secs < 4.0
    finally:
        _stdout, stderr = _stop_process(proc)
    assert proc.returncode == 0, stderr


def _assert_injector_canary_mode(
    mode: str,
    st: supervisor_state.SupervisorState,
    tick_text: str,
    events_seen: list[dict[str, object]],
    capture_dir: Path,
) -> None:
    if mode == "success":
        assert st.jobs["poll"].last_exit == 0
        assert st.jobs["poll"].last_status == "ok"
        assert "POLL_JOB_OWN_STDOUT" in tick_text
        assert "POLL_JOB_OWN_STDERR" in tick_text
    elif mode == "injector_fail":
        assert st.jobs["poll"].last_exit == 42
        assert st.jobs["poll"].last_status == "failed"
        assert any(
            ev.get("event") == "job-injector-failed" and ev.get("exit") == 42 for ev in events_seen
        )
        assert not (capture_dir / "poll.ran").exists()
    elif mode == "injector_zero_exit":
        assert st.jobs["poll"].last_status == "failed"
        assert any(
            ev.get("event") == "job-injector-failed" and ev.get("exit") == 0 for ev in events_seen
        )
        assert any(f.job == "poll" for f in st.recent_failures)
        assert not (capture_dir / "poll.ran").exists()
    elif mode == "exec_fail":
        assert st.jobs["broken-exec"].last_exit == 1
        assert st.jobs["broken-exec"].last_status == "failed"
        assert any(
            ev.get("event") == "job-exec-failed"
            and ev.get("job") == "broken-exec"
            and ev.get("exit") == 1
            for ev in events_seen
        )
    else:
        assert st.jobs["poll"].last_exit == 1
        assert any(
            ev.get("event") == "job-missing-secrets"
            and ev.get("missing") == ["GH_TOKEN"]
            and ev.get("exit") == 1
            for ev in events_seen
        )
        assert not (capture_dir / "poll.ran").exists()


@pytest.mark.parametrize(
    "mode", ["success", "injector_fail", "injector_zero_exit", "missing_secret", "exec_fail"]
)
def test_injector_stdout_and_stderr_canary_isolated_on_success_failure_and_missing_secret(
    tmp_path: Path, mode: str
) -> None:
    canary_out = "INJECTOR_CANARY_STDOUT_SECRET_999"
    canary_err = "INJECTOR_CANARY_STDERR_SECRET_999"
    case_dir = tmp_path / mode
    home = case_dir / "home"
    config_home = case_dir / "xdg-config"
    state_dir = case_dir / "state"
    log_dir = case_dir / "logs"
    capture_dir = case_dir / "capture"
    home.mkdir(parents=True)
    _write_poll_toml(config_home)

    injector = _write_executable(
        case_dir / "loud-injector",
        f"""#!{PYTHON}
import os, sys
print({canary_out!r}, flush=True)
print({canary_err!r}, file=sys.stderr, flush=True)
mode = {mode!r}
if mode == "injector_fail":
    sys.exit(42)
if mode == "injector_zero_exit":
    sys.exit(0)
argv = sys.argv[1:]
if argv[:1] == ["--"]:
    argv = argv[1:]
env = dict(os.environ)
if mode in ("success", "exec_fail"):
    env["GH_TOKEN"] = "tok-real-val"
os.execve(argv[0], argv, env)
""",
    )
    fake_slimemold = _write_executable(
        case_dir / "fake-slimemold",
        f"""#!{PYTHON}
import sys
from pathlib import Path
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "poll":
    print("POLL_JOB_OWN_STDOUT", flush=True)
    print("POLL_JOB_OWN_STDERR", file=sys.stderr, flush=True)
Path({str(capture_dir)!r}).mkdir(parents=True, exist_ok=True)
(Path({str(capture_dir)!r}) / f"{{cmd}}.ran").write_text("ok\\n", encoding="utf-8")
sys.exit(0)
""",
    )
    missing_extra = case_dir / "missing-extra-binary"
    extra_section = (
        "[[timed_jobs]]\n"
        'name = "broken-exec"\n'
        f'argv = ["{missing_extra}"]\n'
        "interval_secs = 60\n"
        "timeout_secs = 10\n"
        'log_file = "tick.log"\n'
        'required_secrets = ["GH_TOKEN"]\n'
        if mode == "exec_fail"
        else ""
    )
    config_path = case_dir / "clock-service.toml"
    config_path.write_text(
        f'path = ["{Path(PYTHON).parent}", "/usr/bin", "/bin"]\n'
        f'log_dir = "{log_dir}"\n'
        f'[injector]\ncommand = ["{injector}", "--"]\n'
        "[jobs.tick]\ninterval_secs = 60\n"
        "[jobs.poll]\ninterval_secs = 60\nwait_for_tick_secs = 1\n"
        'required_secrets = ["GH_TOKEN"]\n'
        "[jobs.resources]\ninterval_secs = 60\n"
        "[jobs.waiting]\nenabled = false\n" + extra_section,
        encoding="utf-8",
    )
    config_path.chmod(0o600)

    sup_env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "XDG_CONFIG_HOME": str(config_home),
    }
    proc = subprocess.Popen(
        _supervisor_cmd(config_path=config_path, state_dir=state_dir, entrypoint=fake_slimemold),
        env=sup_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    target_job = "broken-exec" if mode == "exec_fail" else "poll"

    def _poll_done() -> bool:
        st = supervisor_state.load_state(state_dir)
        return (
            st is not None
            and target_job in st.jobs
            and st.jobs[target_job].last_finished_at is not None
        )

    try:
        _wait_until(_poll_done, timeout=10.0)
    finally:
        _stdout, stderr = _stop_process(proc)
    assert proc.returncode == 0, stderr

    tick_text = (log_dir / "tick.log").read_text(encoding="utf-8")
    assert canary_out not in tick_text
    assert canary_err not in tick_text
    assert canary_out not in stderr
    assert canary_err not in stderr
    assert "tok-real-val" not in tick_text

    events_seen = _read_tick_events(log_dir)
    st = supervisor_state.load_state(state_dir)
    assert st is not None
    _assert_injector_canary_mode(mode, st, tick_text, events_seen, capture_dir)


def _pid_alive(pid: int) -> bool:
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)],
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=5,
    )
    return status.returncode == 0 and not status.stdout.strip().startswith("Z")


def _spawn_waiting_serve_via_parent(
    case_dir: Path,
    *,
    exit_with_parent: bool,
    collector_script: Path,
) -> tuple[subprocess.Popen[str], int, Path]:
    case_dir.mkdir(parents=True, exist_ok=True)
    state_dir = case_dir / "state"
    child_pid_file = case_dir / "child_pid"
    extra_flag = ["--exit-with-parent"] if exit_with_parent else []
    serve_argv = [
        PYTHON,
        "-I",
        "-B",
        "-m",
        "slimemold",
        "waiting",
        "serve",
        "--state-dir",
        str(state_dir),
        *extra_flag,
        "--",
        str(collector_script),
    ]
    parent_code = f"""
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen(
    {serve_argv!r},
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    start_new_session=True,
)
Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
time.sleep(60)
"""
    parent = subprocess.Popen(
        [PYTHON, "-c", parent_code],
        env=dict(os.environ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        _wait_until(
            lambda: (
                child_pid_file.exists() and bool(child_pid_file.read_text(encoding="utf-8").strip())
            ),
            timeout=10.0,
        )
    except BaseException:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=3)
        raise
    return parent, int(child_pid_file.read_text(encoding="utf-8")), state_dir


def test_waiting_serve_exit_with_parent_stops_idle_and_startup_race(tmp_path: Path) -> None:
    fast_collector = _write_executable(
        tmp_path / "fast-collector", f"#!{PYTHON}\nimport sys\nsys.exit(0)\n"
    )
    for name, settle_secs in (("startup-race", 0.0), ("idle", 0.5)):
        parent, child_pid, _ = _spawn_waiting_serve_via_parent(
            tmp_path / name, exit_with_parent=True, collector_script=fast_collector
        )
        try:
            if settle_secs > 0:
                time.sleep(settle_secs)
                assert _pid_alive(child_pid)
            parent.kill()
            parent.wait(timeout=3)

            def _exited(pid: int = child_pid) -> bool:
                return not _pid_alive(pid)

            _wait_until(_exited, timeout=10.0)
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=3)
            process_group.signal_group(child_pid, signal.SIGKILL)


def test_waiting_serve_exit_with_parent_cancels_active_collection_while_standalone_stays(
    tmp_path: Path,
) -> None:
    fast_collector = _write_executable(
        tmp_path / "fast-collector", f"#!{PYTHON}\nimport sys\nsys.exit(0)\n"
    )
    # Active collection is cancelled and waiting serve exits when parent dies.
    collector_pid_file = tmp_path / "active" / "collector_pid"
    slow_collector = _write_executable(
        tmp_path / "slow-collector",
        f"""#!{PYTHON}
import os, time
from pathlib import Path
Path({str(collector_pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
""",
    )
    p2, c2, state2 = _spawn_waiting_serve_via_parent(
        tmp_path / "active", exit_with_parent=True, collector_script=slow_collector
    )
    coll_pid = 0
    try:
        req_dir = state2 / "waiting-requests"
        req_dir.mkdir(parents=True, exist_ok=True)
        (req_dir / "req-1").write_text("1\n", encoding="utf-8")
        _wait_until(
            lambda: (
                collector_pid_file.exists()
                and bool(collector_pid_file.read_text(encoding="utf-8").strip())
            ),
            timeout=10.0,
        )
        coll_pid = int(collector_pid_file.read_text(encoding="utf-8"))
        assert _pid_alive(coll_pid)

        p2.kill()
        p2.wait(timeout=3)
        _wait_until(lambda: not _pid_alive(c2) and not _pid_alive(coll_pid), timeout=10.0)
    finally:
        if p2.poll() is None:
            p2.kill()
            p2.wait(timeout=3)
        for pid in (coll_pid, c2):
            if pid > 0:
                process_group.signal_group(pid, signal.SIGKILL)

    # Case 3: standalone waiting serve (without --exit-with-parent) stays running when parent dies.
    p3, c3, _ = _spawn_waiting_serve_via_parent(
        tmp_path / "standalone", exit_with_parent=False, collector_script=fast_collector
    )
    try:
        p3.kill()
        p3.wait(timeout=3)
        time.sleep(0.4)
        assert _pid_alive(c3)
    finally:
        if p3.poll() is None:
            p3.kill()
            p3.wait(timeout=3)
        process_group.signal_group(c3, signal.SIGKILL)


def test_clock_plist_warns_writable_commands_refuses_duplicate_and_allows_same_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service_home = tmp_path / "service-home"
    user_agents = service_home / "Library/LaunchAgents"
    system_agents = tmp_path / "system-agents"
    user_agents.mkdir(parents=True)
    system_agents.mkdir(parents=True)
    monkeypatch.setattr(clock_install, "SYSTEM_AGENTS", system_agents)

    injector = _write_executable(tmp_path / "writable-injector", f"#!{PYTHON}\n")
    secret_job = _write_executable(tmp_path / "writable-job", f"#!{PYTHON}\n")
    program = _write_executable(tmp_path / "bin" / "slimemold", f"#!{PYTHON}\n")
    config_path = _write_clock_service_toml(
        tmp_path / "clock-service.toml",
        _ServiceTomlOptions(
            log_dir=tmp_path / "logs",
            injector_path=injector,
            poll_required=["GH_TOKEN"],
            extra_toml=(
                "[[timed_jobs]]\n"
                'name = "backup"\n'
                f'argv = ["{secret_job}"]\n'
                "interval_secs = 60\n"
                "timeout_secs = 10\n"
                'required_secrets = ["BACKUP_KEY"]\n'
            ),
        ),
    )

    # 1. Existing old .slimemold-tick plist in LaunchAgents -> writing a second matching plist fails.
    existing_tick = user_agents / "org.example.slimemold-tick.plist"
    existing_tick.write_bytes(
        plistlib.dumps(
            {
                "Label": "org.example.slimemold-tick",
                "ProgramArguments": ["/opt/example/slimemold-clock"],
            }
        )
    )
    second_out = user_agents / "org.example.slimemold-clock.plist"
    rc_dup = cli.main(
        [
            "clock",
            "plist",
            "--label",
            "org.example.slimemold-clock",
            "--config",
            str(config_path),
            "--program",
            str(program),
            "--home",
            str(service_home),
            "--out",
            str(second_out),
        ]
    )
    assert rc_dup == 1
    dup_err = capsys.readouterr().err
    assert "already contains another clock LaunchAgent" in dup_err
    assert not second_out.exists()

    # 1b. Existing plist in user LaunchAgents also blocks writing into system LaunchAgents.
    system_out = system_agents / "org.example.slimemold-tick.plist"
    rc_sys_dup = cli.main(
        [
            "clock",
            "plist",
            "--label",
            "org.example.slimemold-tick",
            "--config",
            str(config_path),
            "--program",
            str(program),
            "--home",
            str(service_home),
            "--out",
            str(system_out),
        ]
    )
    assert rc_sys_dup == 1
    assert "already contains another clock LaunchAgent" in capsys.readouterr().err
    assert not system_out.exists()

    # 2. Replacing under the SAME label/filename in LaunchAgents succeeds and emits writable warnings.
    rc_same = cli.main(
        [
            "clock",
            "plist",
            "--label",
            "org.example.slimemold-tick",
            "--config",
            str(config_path),
            "--program",
            str(program),
            "--home",
            str(service_home),
            "--out",
            str(existing_tick),
        ]
    )
    assert rc_same == 0
    same_err = capsys.readouterr().err
    assert str(injector) in same_err
    assert str(secret_job) in same_err
    assert str(program) in same_err

    # 3. Staging a new label outside LaunchAgents succeeds even while the old plist exists.
    staged = tmp_path / "staging" / "org.example.slimemold-clock.plist"
    rc_staged = cli.main(
        [
            "clock",
            "plist",
            "--label",
            "org.example.slimemold-clock",
            "--config",
            str(config_path),
            "--program",
            str(program),
            "--home",
            str(service_home),
            "--out",
            str(staged),
        ]
    )
    assert rc_staged == 0
    assert staged.is_file()
    capsys.readouterr()


@pytest.mark.parametrize("handoff", ["execve", "subprocess_default", "subprocess_keep_fds"])
def test_injector_descriptor_inheritance_rule_and_descriptors_closed_reason(
    tmp_path: Path, handoff: str
) -> None:
    home = tmp_path / "home"
    config_home = tmp_path / "xdg-config"
    state_dir = tmp_path / "state"
    log_dir = tmp_path / "logs"
    ran = tmp_path / "poll-ran"
    home.mkdir(parents=True)
    _write_poll_toml(config_home)

    marker_val = "dummy-injector-descriptor-value"
    injector = _write_executable(
        tmp_path / "wrapper",
        f"""#!{PYTHON}
import os, subprocess, sys
env = {{**os.environ, "GH_TOKEN": {marker_val!r}}}
args = sys.argv[1:]
mode = {handoff!r}
if mode == "execve":
    os.execve(args[0], args, env)
if mode == "subprocess_keep_fds":
    sys.exit(subprocess.run(args, env=env, close_fds=False, check=False).returncode)
sys.exit(subprocess.run(args, env=env, check=False).returncode)
""",
    )
    target = _write_executable(
        tmp_path / "fake-slimemold",
        f"""#!{PYTHON}
import os, sys
from pathlib import Path
if sys.argv[1] == "poll":
    assert os.environ.get("GH_TOKEN") == {marker_val!r}
    Path({str(ran)!r}).write_text("poll ran", encoding="utf-8")
    print("descriptor-handoff-poll-ok", flush=True)
sys.exit(0)
""",
    )
    config_path = tmp_path / "clock-service.toml"
    config_path.write_text(
        f'path = ["{Path(PYTHON).parent}", "/usr/bin", "/bin"]\n'
        f'log_dir = "{log_dir}"\n'
        f'[injector]\ncommand = ["{injector}"]\n'
        "[jobs.tick]\ninterval_secs = 60\n"
        "[jobs.poll]\ninterval_secs = 60\nwait_for_tick_secs = 1\n"
        'required_secrets = ["GH_TOKEN"]\n'
        "[jobs.resources]\ninterval_secs = 60\n"
        "[jobs.waiting]\nenabled = false\n",
        encoding="utf-8",
    )
    config_path.chmod(0o600)

    proc = subprocess.Popen(
        _supervisor_cmd(config_path=config_path, state_dir=state_dir, entrypoint=target),
        env={
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "XDG_CONFIG_HOME": str(config_home),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def _poll_done() -> bool:
        st = supervisor_state.load_state(state_dir)
        return st is not None and "poll" in st.jobs and st.jobs["poll"].last_finished_at is not None

    try:
        _wait_until(_poll_done, timeout=10.0)
    finally:
        _stdout, stderr = _stop_process(proc)
    assert proc.returncode == 0, stderr

    st = supervisor_state.load_state(state_dir)
    assert st is not None
    tick_text = (log_dir / "tick.log").read_text(encoding="utf-8")
    events_seen = _read_tick_events(log_dir)
    if handoff == "subprocess_default":
        assert not ran.exists()
        assert st.jobs["poll"].last_status == "failed"
        assert st.jobs["poll"].last_exit == supervisor_state.EXIT_DESCRIPTORS_CLOSED
        assert any(
            ev.get("event") == "job-injector-failed"
            and ev.get("reason") == "descriptors-closed"
            and ev.get("exit") == supervisor_state.EXIT_DESCRIPTORS_CLOSED
            for ev in events_seen
        )
    else:
        assert st.jobs["poll"].last_status == "ok"
        assert st.jobs["poll"].last_exit == 0
        assert ran.read_text(encoding="utf-8") == "poll ran"
        assert "descriptor-handoff-poll-ok" in tick_text


def test_clock_exec_rejects_closed_or_non_pipe_extra_fds_silently(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    regular = tmp_path / "regular.txt"
    regular.write_text("untouched", encoding="utf-8")
    fd = os.open(regular, os.O_RDWR)
    r_fd, w_fd = os.pipe()
    sr_fd, sw_fd = os.pipe()
    closed_fd = r_fd
    os.close(closed_fd)
    try:
        # Regular file instead of a pipe -> immediate silent exit 107, file untouched.
        rc_reg = clock_exec.main(
            ["--log-fd", str(w_fd), "--status-fd", str(fd), "--", "/bin/echo", "never"],
            env={},
        )
        assert rc_reg == supervisor_state.EXIT_DESCRIPTORS_CLOSED
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""
        assert regular.read_text(encoding="utf-8") == "untouched"

        # Closed status_fd -> immediate silent exit 107.
        rc_closed = clock_exec.main(
            ["--log-fd", str(w_fd), "--status-fd", str(closed_fd), "--", "/bin/echo", "never"],
            env={},
        )
        assert rc_closed == supervisor_state.EXIT_DESCRIPTORS_CLOSED
        captured2 = capsys.readouterr()
        assert captured2.out == "" and captured2.err == ""

        # Closed log_fd with open status_fd pipe -> silent exit 107, 0 bytes written to status_fd.
        rc_log_closed = clock_exec.main(
            ["--log-fd", str(closed_fd), "--status-fd", str(sw_fd), "--", "/bin/echo", "never"],
            env={},
        )
        assert rc_log_closed == supervisor_state.EXIT_DESCRIPTORS_CLOSED
        os.close(sw_fd)
        sw_fd = -1
        assert os.read(sr_fd, 64) == b""
        captured3 = capsys.readouterr()
        assert captured3.out == "" and captured3.err == ""

        # Invalid status_fd < 3 -> validation error exit 1, not 107.
        rc_invalid = clock_exec.main(
            ["--log-fd", str(w_fd), "--status-fd", "2", "--", "/bin/echo", "never"],
            env={},
        )
        assert rc_invalid == 1
        assert "must be >= 3" in capsys.readouterr().err
    finally:
        os.close(fd)
        os.close(w_fd)
        os.close(sr_fd)
        if sw_fd >= 0:
            os.close(sw_fd)
