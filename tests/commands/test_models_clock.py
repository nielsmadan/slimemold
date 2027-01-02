import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from slimemold.commands import clock_exec, clock_service
from slimemold.config import clock_service as clock_service_cfg
from slimemold.providers import models
from slimemold.scheduler import supervisor_state
from slimemold.scheduler.supervisor import TimedLaneSpec

FAKE_KEY = "test-only-placeholder-key-do-not-leak"
OLD_MODEL = models.ModelRecord("Acme Old", "acme-old", "acme-old", "acme", "high", 1.0, 0.1)


@dataclass
class _Api:
    status: int = 200
    url: str = ""
    keys: list[str | None] = field(default_factory=list)


@pytest.fixture
def api() -> Iterator[_Api]:
    fake = _Api()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            fake.keys.append(self.headers.get("x-api-key"))
            body = json.dumps({"data": [], "pagination": {"has_more": False}}).encode()
            self.send_response(fake.status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}/models"
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _install(root: Path, api: _Api, store: Mapping[str, str]) -> None:
    (root / "home").mkdir()
    _script(
        root / "slimemold",
        f"""import functools
import sys
from slimemold import cli
from slimemold.commands import models_cli

if sys.argv[1] != "models":
    sys.exit(0)
models_cli._run_refresh = functools.partial(
    models_cli._run_refresh, api_url={api.url!r}, allow_insecure_local=True
)
sys.exit(cli.main(sys.argv[1:]))
""",
    )
    _script(
        root / "inject",
        f"""import os
import sys
os.execve(sys.argv[1], sys.argv[1:], {{**os.environ, **{dict(store)!r}}})
""",
    )
    config = root / "clock-service.toml"
    config.write_text(
        f"""log_dir = "{root / "logs"}"
[injector]
command = ["{root / "inject"}"]
[jobs.waiting]
enabled = false
[jobs.models]
optional_secrets = ["{models.API_KEY_ENV}"]
""",
        encoding="utf-8",
    )
    config.chmod(0o600)


@contextmanager
def _clock(root: Path) -> Iterator[int]:
    proc = subprocess.Popen(
        [
            *(sys.executable, "-I", "-B", "-m", "slimemold", "clock", "run"),
            *("--config", str(root / "clock-service.toml")),
            *("--state-dir", str(root / "state")),
            *("--entrypoint", str(root / "slimemold")),
            "--no-conflict-check",
        ],
        env={"HOME": str(root / "home"), "PATH": os.environ["PATH"]},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield proc.pid
    finally:
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=20)
    assert proc.returncode == 0, err


def _snapshot(root: Path, job: str) -> supervisor_state.JobSnapshot | None:
    state = supervisor_state.load_state(root / "state")
    return state.jobs.get(job) if state is not None else None


def _wait_for(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 20
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _run_until_finished(root: Path, job: str) -> None:
    with _clock(root) as pid:

        def finished() -> bool:
            state = supervisor_state.load_state(root / "state")
            return (
                state is not None
                and state.pid == pid
                and state.jobs[job].last_finished_at is not None
            )

        _wait_for(finished)


def _models_status(root: Path) -> str | None:
    snapshot = _snapshot(root, "models")
    assert snapshot is not None
    return snapshot.last_status


def test_clock_fetches_once_and_not_again_after_a_restart(tmp_path: Path, api: _Api) -> None:
    _install(tmp_path, api, {models.API_KEY_ENV: FAKE_KEY})
    _run_until_finished(tmp_path, "models")
    assert _models_status(tmp_path) == "ok"
    assert api.keys == [FAKE_KEY]

    _run_until_finished(tmp_path, "resources")
    assert _models_status(tmp_path) is None
    assert api.keys == [FAKE_KEY]


def test_clock_keeps_old_values_after_a_failed_fetch_and_waits(tmp_path: Path, api: _Api) -> None:
    _install(tmp_path, api, {models.API_KEY_ENV: FAKE_KEY})
    (tmp_path / "state").mkdir(mode=0o700)
    models.save_state(
        tmp_path / "state", models.ModelsState(1_700_000_000, "v1", None, (OLD_MODEL,))
    )
    api.status = 500
    _run_until_finished(tmp_path, "models")
    assert _models_status(tmp_path) == "ok"
    stored = models.load_state(tmp_path / "state")
    assert stored is not None
    assert stored.models == (OLD_MODEL,)
    assert stored.problem == "Artificial Analysis returned HTTP 500."

    _run_until_finished(tmp_path, "resources")
    assert api.keys == [FAKE_KEY]


def test_clock_treats_a_key_missing_from_the_store_as_normal(tmp_path: Path, api: _Api) -> None:
    _install(tmp_path, api, {})
    _run_until_finished(tmp_path, "models")
    assert _models_status(tmp_path) == "ok"
    assert not (tmp_path / "state" / models.NAME).exists()
    assert not (tmp_path / "logs" / "models.log").exists()
    assert api.keys == []


def _service_lanes(root: Path, jobs: dict[str, object]) -> dict[str, TimedLaneSpec]:
    config = clock_service_cfg.parse_clock_service_config(
        {"injector": {"command": ["/opt/example/bin/inject"]}, "jobs": jobs}, root, "d"
    )
    installed = clock_exec.installed_slimemold()
    ctx = clock_service._StepBuildContext(
        config=config,
        config_path=root / "clock-service.toml",
        home=root,
        as_clock=True,
        base_env={},
        caller_env={},
        python=Path(sys.executable),
        active_digest=clock_service._ActiveConfigDigest("d"),
    )
    runtime = clock_service._RuntimeCommands(
        python=Path(sys.executable),
        monitored_entrypoint=installed,
        pinned_cmd=(str(installed),),
        waiting_serve_cmd=(str(installed),),
    )
    timed, _always_on = clock_service._build_lanes(ctx, runtime, root / ".config", root / "state")
    return {lane.name: lane for lane in timed}


@pytest.mark.parametrize(
    ("jobs", "expected"),
    [
        pytest.param({}, ["tick", "poll", "resources", "cycle-start"], id="no-table"),
        pytest.param({"models": {}}, ["tick", "poll", "resources", "cycle-start"], id="no-key"),
        pytest.param(
            {"models": {"optional_secrets": ["EXAMPLE_KEY"]}},
            ["tick", "poll", "resources", "cycle-start"],
            id="another-key",
        ),
        pytest.param(
            {"models": {"optional_secrets": [models.API_KEY_ENV]}},
            ["tick", "poll", "resources", "cycle-start", "models"],
            id="key-named",
        ),
    ],
)
def test_models_lane_exists_only_when_the_table_names_the_key(
    tmp_path: Path, jobs: dict[str, object], expected: list[str]
) -> None:
    assert list(_service_lanes(tmp_path, jobs)) == expected


def test_service_models_lane_passes_the_exec_contract_and_waits_while_paused(
    tmp_path: Path,
) -> None:
    jobs: dict[str, object] = {"models": {"optional_secrets": [models.API_KEY_ENV]}}
    lane = _service_lanes(tmp_path, jobs)["models"]
    config = clock_service_cfg.parse_clock_service_config(
        {"injector": {"command": ["/opt/example/bin/inject"]}, "jobs": jobs}, tmp_path, "d"
    )
    argv = lane.steps[0].argv
    assert clock_exec._validate_target_argv(config, "models", argv, as_clock=True) == argv
    assert lane.skip_while_paused is True
