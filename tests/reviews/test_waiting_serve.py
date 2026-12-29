import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold.cli import main
from slimemold.reviews import waiting, waiting_serve
from slimemold.runtime import process_group
from slimemold.runtime.self_exit import Process

SHORT_TIMING = "Timing(poll=0.02, retry=0.10, run=15, term=0.25)"
ROOM_TO_START_HELPERS = "Timing(poll=0.02, retry=0.10, run={run}, term=1.5)"


def eventually[T](check: Callable[[], T]) -> T:
    until = time.monotonic() + 15
    while not (value := check()):
        assert time.monotonic() < until, "condition did not become true before the deadline"
        time.sleep(0.01)
    return value


class Service:
    def __init__(self, path: Path) -> None:
        self.home = path
        self.state = path / "state"
        self.requests = self.state / waiting.REQUESTS_DIR
        self.current = path / "current"
        self.entrypoint = self.current / "bin/slimemold"
        self.install("first")
        self.install("second")
        self.current.symlink_to(path / "first")
        self.stdout = path / "stdout"
        self.stderr = path / "stderr"

    def install(self, build: str, setup: str = "") -> None:
        entrypoint = self.home / build / "bin/slimemold"
        entrypoint.parent.mkdir(parents=True, exist_ok=True)
        entrypoint.write_text(
            f"#!{sys.executable}\n"
            "from slimemold.reviews import waiting_serve\n"
            "from slimemold.reviews.waiting_serve import Timing\n"
            "from functools import partial\n"
            "from slimemold.cli import main\n"
            f"waiting_serve.serve = partial(waiting_serve.serve, timing={SHORT_TIMING})\n"
            f"{setup}\n"
            "raise SystemExit(main())\n"
        )
        entrypoint.chmod(0o700)

    def request(self, name: str = "fresh.req") -> Path:
        request = waiting.ensure_requests_dir(self.state) / name
        request.touch()
        return request

    @contextmanager
    def run(self, *argv: str) -> Iterator[subprocess.Popen[bytes]]:
        env = {
            "HOME": str(self.home),
            "PATH": os.defpath,
            "GH_TOKEN": "synthetic-token",
        }
        with (
            self.stdout.open("wb") as out,
            self.stderr.open("wb") as err,
            subprocess.Popen(
                [
                    str(self.entrypoint),
                    "waiting",
                    "serve",
                    "--state-dir",
                    str(self.state),
                    "--",
                    *argv,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
            ) as child,
        ):
            try:
                yield child
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=15)

    def records(self) -> list[dict[str, object]]:
        return [
            json.loads(line)
            for line in self.stdout.read_text().splitlines(keepends=True)
            if line.endswith("\n")
        ]


@pytest.fixture
def service(tmp_path: Path) -> Service:
    return Service(tmp_path)


def test_serve_requires_a_collector_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["waiting", "serve", "--"]) == 2
    assert "expected -- <command>" in capsys.readouterr().err


def test_only_fresh_files_run_the_command_once(service: Service) -> None:
    old = service.state / waiting.REQUESTS_DIR / "old.req"
    marker = service.home / "ran"
    fresh = old.with_name("fresh.req")
    command = """
import os, sys
from pathlib import Path
assert sys.argv[3] == '--example-argument'
assert sys.stdin.read() == ''
assert 'GH_TOKEN' not in os.environ
with Path(sys.argv[1]).open('a') as marker:
    marker.write('ran\\n')
Path(sys.argv[2]).unlink()
print('private stdout')
print('private stderr', file=sys.stderr)
"""
    with service.run(
        sys.executable, "-c", command, str(marker), str(fresh), "--example-argument"
    ) as child:
        time.sleep(0.08)
        assert not marker.exists()
        assert not service.requests.exists()
        waiting.ensure_requests_dir(service.state)
        stale = service.home / "stale"
        stale.touch()
        age = time.time() - waiting.STALE_REQUEST_SECONDS - 2
        os.utime(stale, (age, age))
        stale.rename(old)
        service.requests.joinpath("nested.req").mkdir()
        service.requests.joinpath("alias.req").symlink_to(service.entrypoint)
        time.sleep(0.20)
        assert service.records() == []
        service.request()
        (record,) = eventually(service.records)
        assert record["event"] == "waiting-serve"
        assert record["status"] == "ok"
        assert isinstance(record["at"], int)
        assert isinstance(record["duration_ms"], int)
        time.sleep(0.15)
        assert child.poll() is None
        assert service.records() == [record]
        assert marker.read_text() == "ran\n"
        assert service.stderr.read_text() == ""


@pytest.mark.parametrize("startable", [True, False])
def test_failure_retries_a_fresh_request_and_stops_retrying_when_it_ages(
    service: Service, startable: bool
) -> None:
    request = service.request()
    command = (
        [sys.executable, "-c", "raise SystemExit(7)"]
        if startable
        else [str(service.home / "missing")]
    )
    status = "failed" if startable else "unavailable"
    with service.run(*command) as child:
        records = eventually(lambda: rows if len(rows := service.records()) >= 2 else [])
        assert {row["status"] for row in records} == {status}
        if startable:
            assert {row["exit"] for row in records} == {7}
        age = time.time() - waiting.STALE_REQUEST_SECONDS - 2
        os.utime(request, (age, age))
        seen = len(service.records())
        time.sleep(0.5)
        assert child.poll() is None
        # One attempt may have been under way when the request aged.
        assert len(service.records()) <= seen + 1


WRITE_WHOLE = """
def write_whole(path, text):
    part = path.with_name(path.name + '.part')
    part.write_text(text)
    part.replace(path)
"""
CHILD = f"""
import os, signal, subprocess, sys, time
from pathlib import Path
{WRITE_WHOLE}
pid, term, helper = map(Path, sys.argv[1:])

def stop(*_):
    term.touch()
    if helper.name == 'helper':
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        write_whole(helper, str(process.pid))
        os._exit(0)

signal.signal(signal.SIGTERM, stop)
write_whole(pid, str(os.getpid()))
time.sleep(60)
"""
PARENT = f"""
import os, signal, subprocess, sys
from pathlib import Path
{WRITE_WHOLE}
request, pid, detached, child_code, *child_args = sys.argv[1:]
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(request).unlink()
write_whole(Path(pid), str(os.getpid()))
subprocess.run([sys.executable, '-c', child_code, *child_args], timeout=70,
               start_new_session=detached == "True")
"""


def gone(pid: int) -> bool:
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)],
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=15,
    )
    return status.returncode == 1 or status.stdout.strip().startswith("Z")


@pytest.mark.parametrize("stop", [None, signal.SIGTERM, signal.SIGINT])
def test_stopping_ends_the_process_and_its_child(
    service: Service, stop: signal.Signals | None
) -> None:
    timing = ROOM_TO_START_HELPERS.format(run=5 if stop is None else 15)
    service.install("first", f"waiting_serve.serve = partial(waiting_serve.serve, timing={timing})")
    request = service.request()
    parent_pid = service.home / "parent"
    child_pid = service.home / "child"
    term = service.home / "term"
    helper = service.home / ("unused" if stop is None else "helper")
    with service.run(
        sys.executable,
        "-c",
        PARENT,
        str(request),
        str(parent_pid),
        str(stop is not None),
        CHILD,
        str(child_pid),
        str(term),
        str(helper),
    ) as child:
        pid = eventually(lambda: int(child_pid.read_text()) if child_pid.exists() else 0)
        if stop is not None:
            child.send_signal(stop)
            assert child.wait(timeout=15) == 0
        (record,) = eventually(service.records)
        assert record["status"] == ("timeout" if stop is None else "interrupted")
        assert term.is_file()
        eventually(lambda: gone(pid) and gone(int(parent_pid.read_text())))
        if stop is None:
            assert child.poll() is None
        else:
            assert helper.is_file()
            eventually(lambda: gone(int(helper.read_text())))


@pytest.mark.parametrize("fail_at", [1, 2, None], ids=["discovery", "verification", "exhausted"])
def test_cleanup_retries_failed_process_lookups(service: Service, fail_at: int | None) -> None:
    service.install(
        "first",
        f"""
from subprocess import TimeoutExpired
read_processes = waiting_serve.processes
reads = 0

def read(*, timeout):
    global reads
    reads += 1
    fail_at = {fail_at!r}
    if fail_at is None or reads == fail_at:
        raise TimeoutExpired("/bin/ps", timeout)
    return read_processes(timeout=timeout)

waiting_serve.processes = read
waiting_serve.serve = partial(waiting_serve.serve, timing={ROOM_TO_START_HELPERS.format(run=15)})
""",
    )
    request = service.request()
    parent_pid = service.home / "parent"
    child_pid = service.home / "child"
    term = service.home / "term"
    with service.run(
        sys.executable,
        "-c",
        PARENT,
        str(request),
        str(parent_pid),
        str(fail_at is not None),
        CHILD,
        str(child_pid),
        str(term),
        str(service.home / "unused"),
    ) as child:
        pid = eventually(lambda: int(child_pid.read_text()) if child_pid.exists() else 0)
        child.send_signal(signal.SIGTERM)
        assert child.wait(timeout=15) == 0
        (record,) = service.records()
        assert record["status"] == "interrupted"
        if fail_at is None:
            assert record["cleanup_incomplete"] is True
        else:
            assert "cleanup_incomplete" not in record
        assert term.is_file()
        eventually(lambda: gone(pid) and gone(int(parent_pid.read_text())))


def test_moved_installation_link_exits_after_the_active_run(service: Service) -> None:
    started = service.home / "started"
    release = service.home / "release"
    command = """
import sys, time
from pathlib import Path
request, started, release = map(Path, sys.argv[1:])
request.unlink()
started.touch()
while not release.exists():
    time.sleep(0.01)
"""
    with service.run(
        sys.executable, "-c", command, str(service.request()), str(started), str(release)
    ) as child:
        eventually(started.exists)
        service.current.unlink()
        (service.home / "next").symlink_to(service.home / "second")
        (service.home / "next").replace(service.current)
        time.sleep(0.06)
        assert child.poll() is None
        release.touch()
        assert child.wait(timeout=15) == 0
        (record,) = service.records()
        assert record["status"] == "ok"


def test_unreadable_installation_link_keeps_serving(service: Service) -> None:
    marker = service.home / "marker"
    command = "from pathlib import Path; import sys; Path(sys.argv[1]).rename(sys.argv[2])"
    request = service.request()
    with service.run(sys.executable, "-c", command, str(request), str(marker)) as child:
        eventually(marker.exists)
        service.current.unlink()
        marker.unlink()
        service.request()
        eventually(marker.exists)
        assert child.poll() is None


def test_update_detection_recovers_after_a_failed_initial_lookup(service: Service) -> None:
    seen = service.home / "identities"
    service.install(
        "first",
        f"""
from pathlib import Path
seen = Path({str(seen)!r})
read_identity = waiting_serve.executable_identity

def identity(path):
    value = read_identity(path) if seen.exists() else None
    with seen.open("a") as out:
        print(value, file=out)
    return value

waiting_serve.executable_identity = identity
""",
    )
    with service.run(sys.executable, "-c", "raise SystemExit(1)") as child:

        def identities() -> list[str]:
            return seen.read_text().splitlines() if seen.exists() else []

        observed = eventually(lambda: rows if len(rows := identities()) >= 3 else [])
        assert observed[0] == "None"
        assert observed[1] != "None" and observed[1] == observed[2]
        assert child.poll() is None
        next_link = service.home / "next"
        next_link.symlink_to(service.home / "second")
        next_link.replace(service.current)
        assert child.wait(timeout=15) == 0
        assert identities()[-1] not in ("None", observed[1])


@pytest.mark.parametrize("trigger", ["parent_loss", "sigterm"])
def test_serve_with_parent_only_signals_own_unreaped_collector_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    initial_parent, collector, other_group = 1001, 2001, 3001
    parent = initial_parent
    calls: list[tuple[int, str]] = []
    summary: list[dict[str, object]] = []
    real_wait = waiting_serve.wait_status
    snapshot = {other_group: Process(collector, datetime.now(UTC), "fixture-child")}
    installed_handlers: dict[int, object] = {}

    real_signal = signal.signal

    def capture_signal(signum: int, handler: object) -> object:
        prev = installed_handlers.get(signum, signal.SIG_DFL)
        installed_handlers[signum] = handler
        return prev

    def trigger_stop(pid: int, deadline: float, stopping: Callable[[], bool]) -> str:
        nonlocal parent
        assert pid == collector
        if trigger == "parent_loss":
            parent = 1
        else:
            handler = installed_handlers[signal.SIGTERM]
            assert callable(handler)
            handler(signal.SIGTERM, None)
        return real_wait(pid, deadline, stopping)

    def fake_render(event: dict[str, object], _at: float) -> str:
        summary.append(event)
        return "synthetic waiter event"

    def fake_wait(**_kw: object) -> int:
        calls.append((collector, "wait"))
        return 0

    monkeypatch.setattr(signal, "signal", capture_signal)
    monkeypatch.setattr(os, "getppid", lambda: parent)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "waitid", lambda *_a, **_kw: object())
    monkeypatch.setattr(waiting_serve, "has_request", lambda *_: True)
    monkeypatch.setattr(waiting_serve, "wait_status", trigger_stop)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_a, **_k: SimpleNamespace(pid=collector, wait=fake_wait),
    )
    monkeypatch.setattr(waiting_serve, "processes", lambda **_: snapshot)
    monkeypatch.setattr(
        process_group, "signal_group", lambda pgid, sig: calls.append((pgid, sig.name))
    )
    monkeypatch.setattr(
        waiting_serve, "signal_group", lambda pgid, sig: calls.append((pgid, sig.name))
    )
    monkeypatch.setattr(waiting_serve, "render", fake_render)
    try:
        rc = waiting_serve.serve_with_parent(
            tmp_path,
            ("/not-a-real-collector",),
            {},
            Path(sys.executable),
            timing=waiting_serve.Timing(term=0.05),
        )
    finally:
        monkeypatch.setattr(signal, "signal", real_signal)

    assert rc == 0
    assert [event["status"] for event in summary] == ["interrupted"]
    assert summary[0]["other_groups_left"] == [other_group]
    assert calls == [(collector, "SIGTERM"), (collector, "SIGKILL"), (collector, "wait")]


def test_serve_with_parent_ownership_loss_at_first_wait_sends_no_signals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial_parent, collector = 1001, 2001
    parent = initial_parent
    calls: list[tuple[int, str]] = []
    summary: list[dict[str, object]] = []

    def fail_first_wait(_idtype: int, _pid: int, _opts: int) -> None:
        nonlocal parent
        parent = 1
        raise ChildProcessError("already reaped")

    monkeypatch.setattr(os, "getppid", lambda: parent)
    monkeypatch.setattr(os, "waitid", fail_first_wait)
    monkeypatch.setattr(waiting_serve, "has_request", lambda *_: True)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_a, **_k: SimpleNamespace(
            pid=collector, wait=lambda **_kw: calls.append((collector, "wait"))
        ),
    )
    monkeypatch.setattr(
        process_group, "signal_group", lambda pgid, sig: calls.append((pgid, sig.name))
    )
    monkeypatch.setattr(
        waiting_serve, "signal_group", lambda pgid, sig: calls.append((pgid, sig.name))
    )

    def record_render(event: dict[str, object], _at: object) -> str:
        summary.append(event)
        return "synthetic"

    monkeypatch.setattr(waiting_serve, "render", record_render)

    rc = waiting_serve.serve_with_parent(
        tmp_path,
        ("/not-a-real-collector",),
        {},
        Path(sys.executable),
        timing=waiting_serve.Timing(term=0.05),
    )
    assert rc == 0
    assert calls == []
    assert [event["status"] for event in summary] == ["ownership_lost"]


def test_serve_with_parent_ownership_loss_after_term_skips_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial_parent, collector = 1001, 2001
    parent = initial_parent
    calls: list[tuple[int, str]] = []
    summary: list[dict[str, object]] = []
    waitid_calls = 0
    real_wait = waiting_serve.wait_status

    def lose_parent(pid: int, deadline: float, stopping: Callable[[], bool]) -> str:
        nonlocal parent
        parent = 1
        return real_wait(pid, deadline, stopping)

    def waitid_lose_after_term(_idtype: int, _pid: int, _opts: int) -> None:
        nonlocal waitid_calls
        waitid_calls += 1
        if waitid_calls == 1:
            return
        raise ChildProcessError("reaped after SIGTERM")

    monkeypatch.setattr(os, "getppid", lambda: parent)
    monkeypatch.setattr(os, "waitid", waitid_lose_after_term)
    monkeypatch.setattr(waiting_serve, "has_request", lambda *_: True)
    monkeypatch.setattr(waiting_serve, "wait_status", lose_parent)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_a, **_k: SimpleNamespace(
            pid=collector, wait=lambda **_kw: calls.append((collector, "wait"))
        ),
    )
    monkeypatch.setattr(waiting_serve, "processes", lambda **_: {})
    monkeypatch.setattr(
        process_group, "signal_group", lambda pgid, sig: calls.append((pgid, sig.name))
    )
    monkeypatch.setattr(
        waiting_serve, "signal_group", lambda pgid, sig: calls.append((pgid, sig.name))
    )

    def record_render(event: dict[str, object], _at: object) -> str:
        summary.append(event)
        return "synthetic"

    monkeypatch.setattr(waiting_serve, "render", record_render)

    rc = waiting_serve.serve_with_parent(
        tmp_path,
        ("/not-a-real-collector",),
        {},
        Path(sys.executable),
        timing=waiting_serve.Timing(term=0.05),
    )
    assert rc == 0
    assert calls == [(collector, "SIGTERM")]
    assert len(summary) == 1
    assert summary[0]["status"] == "interrupted"
    assert summary[0]["ownership_lost"] is True


def test_serve_with_parent_resets_inherited_ignored_sigchld(tmp_path: Path) -> None:
    state = tmp_path / "state"
    req_dir = state / waiting.REQUESTS_DIR
    req_dir.mkdir(parents=True)
    done_file = tmp_path / "done"
    collector = tmp_path / "collector.py"
    collector.write_text(
        f"from pathlib import Path\nPath({str(done_file)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (req_dir / "req-1").write_text("1\n", encoding="utf-8")

    launcher_code = f"""
import signal, subprocess, sys
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
proc = subprocess.Popen(
    [
        sys.executable, "-I", "-B", "-m", "slimemold",
        "waiting", "serve", "--state-dir", {str(state)!r}, "--exit-with-parent",
        "--", sys.executable, {str(collector)!r},
    ],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
)
signal.signal(signal.SIGCHLD, signal.SIG_DFL)
assert proc.stdout is not None
line = proc.stdout.readline()
proc.terminate()
out, err = proc.communicate(timeout=10)
print(line.strip())
assert proc.returncode == 0, err
"""
    res = subprocess.run(
        [sys.executable, "-c", launcher_code],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert done_file.read_text(encoding="utf-8") == "ran"
    event = json.loads(res.stdout.strip().splitlines()[0])
    assert event["status"] == "ok"
    assert event["exit"] == 0
    assert "ownership_lost" not in event
