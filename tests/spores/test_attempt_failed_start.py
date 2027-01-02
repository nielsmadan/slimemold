import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, Thread
from unittest.mock import Mock

import pytest

from slimemold.diagnostics.cleanup_use import open_attempts
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, processes
from slimemold.sessions import recorded_sessions
from slimemold.spores import (
    attempt_members,
    attempt_origin,
    attempt_readiness,
    attempt_retire,
    attempt_snapshot,
    attempt_start,
    failed_start,
    spore_checkout,
    spore_diagnostics,
    spore_list,
    spore_sandbox,
)
from slimemold.spores.attempt_readiness import Readiness
from slimemold.spores.attempt_start import FleetLauncher, LaunchPlan, StartResult
from slimemold.spores.dispatch import Request, begin_attempt, record_dispatch, transaction
from slimemold.spores.failed_start import RecordedProcess


def _seed_unpinned_attempt(  # noqa: PLR0913
    directory: Path,
    harness: str,
    roots: Sequence[tuple[str, int, int]],
    *,
    failure: str | None = spore_sandbox.REFUSAL,
    lead: str = "lead",
    session: str | None = None,
) -> str:
    receipt = record_dispatch(directory, Request("proj", "task", lead, "normal", "brief"))[
        "receipt"
    ]
    attempt = begin_attempt(directory, receipt, lead=lead).id
    token = attempt[:8] if harness == "codex" else attempt
    with transaction(directory, initialize=False) as db:
        db.execute(attempt_start.STARTS)
        db.execute(attempt_start.ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)",
            (attempt, f"spore-{attempt}", harness, token),
        )
        failed_start.mark(db, attempt, harness)
        db.executemany(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            [(attempt, role, pid, started_at) for role, pid, started_at in roots],
        )
        db.execute(attempt_readiness.SCHEMA)
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,?,0,0,?)",
            (attempt, int(time.time()) - 1, attempt, session, failure),
        )
    return attempt


@contextmanager
def _private_tmux_prompt(
    script: str, session_name: str
) -> Iterator[tuple[Path, subprocess.Popen[bytes], Generation]]:
    with tempfile.TemporaryDirectory(prefix="sm-retire-", dir="/tmp") as temp:
        runtime = Path(temp).resolve()
        runtime.chmod(0o700)
        sock = runtime / f"pi-{session_name}.tmux"
        server = subprocess.Popen(
            ["tmux", "-S", str(sock), "-f", os.devnull, "-D"],
            cwd=runtime,
            env=os.environ,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            started = False
            while server.poll() is None and time.monotonic() < deadline:
                if sock.exists():
                    launch = subprocess.run(
                        [
                            "tmux",
                            "-S",
                            str(sock),
                            "-N",
                            "set-option",
                            "-s",
                            "exit-empty",
                            "on",
                            ";",
                            "new-session",
                            "-d",
                            "-s",
                            session_name,
                            "-x",
                            "100",
                            "-y",
                            "30",
                            "--",
                            sys.executable,
                            "-u",
                            "-c",
                            script,
                        ],
                        cwd=runtime,
                        env=os.environ,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=3,
                        check=False,
                    )
                    if launch.returncode == 0:
                        started = True
                        break
                time.sleep(0.05)
            assert started
            table = processes()
            root = Generation(server.pid, int(table[server.pid].start.timestamp()))
            yield runtime, server, root
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=3)


def _runtime_env(
    tmp_path: Path, runtime: Path, *, extra: dict[str, str] | None = None
) -> dict[str, str]:
    config_home = tmp_path / "config"
    bellhop_dir = config_home / "bellhop"
    bellhop_dir.mkdir(parents=True, exist_ok=True)
    (bellhop_dir / "config.toml").write_text(f'runtime_dir = "{runtime}"\n', encoding="utf-8")
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", os.defpath),
        "XDG_CONFIG_HOME": str(config_home),
        "BELLHOP_RUNTIME_DIR": str(runtime),
    }
    if extra:
        env.update(extra)
    return env


def _wait_for_text(path: Path, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and (text := path.read_text(encoding="utf-8").strip()):
            return text
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def test_hung_prompt_reports_redacted_terminal_and_retires_via_kill_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture_value = "prompt-fixture-value-123"
    prompt_script = (
        "import signal, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "print('\\x1b[31mTrust this project?\\x1b[0m')\n"
        "print('Source: https://user:urlpass@example.test/repo')\n"
        "print('Authorization: Bearer header-value')\n"
        f"print('Token: {fixture_value}')\n"
        "print('Yes / No')\n"
        "time.sleep(60)\n"
    )
    directory = tmp_path / "state"
    directory.mkdir()
    with _private_tmux_prompt(prompt_script, "placeholder") as (runtime, server, root):
        attempt = _seed_unpinned_attempt(
            directory, "pi", roots=[("pi", root.pid, root.started_at)], failure=None
        )
        agent = f"spore-{attempt}"
        sock = runtime / f"pi-{agent}.tmux"
        (runtime / "pi-placeholder.tmux").rename(sock)
        subprocess.run(
            ["tmux", "-S", str(sock), "-N", "rename-session", "-t", "placeholder", agent],
            cwd=runtime,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=3,
            check=True,
        )
        Thread(target=server.wait, daemon=True).start()
        time.sleep(0.3)
        attempt_start.observe_launch(
            directory, attempt, None, (agent, "pi"), {Kind.PI: root}, deadline=1, sandboxed=True
        )
        with transaction(directory, initialize=False, read_only=True) as db:
            failure = db.execute(
                "SELECT failure FROM attempt_readiness WHERE attempt_id=?", (attempt,)
            ).fetchone()[0]
        assert "spore_sandbox" not in failure
        assert "still running" in failure

        env = _runtime_env(tmp_path, runtime, extra={"FIXTURE_TOKEN": fixture_value})
        monkeypatch.setattr(os, "environ", env)
        recovered = attempt_start.recover_failed_checkout(
            directory, attempt, Readiness("failed", spore_sandbox.REFUSAL, None)
        )
        assert "spore_sandbox" not in recovered.detail
        assert "still running (pi)" in recovered.detail
        assert "Trust this project?" in recovered.detail
        assert "[url]" in recovered.detail
        assert "Authorization: [redacted]" in recovered.detail
        assert "[redacted]" in recovered.detail
        for hidden in (fixture_value, "urlpass", "header-value", "\x1b["):
            assert hidden not in recovered.detail

        kill_spy = Mock(side_effect=os.kill)
        monkeypatch.setattr(os, "kill", kill_spy)
        retired = attempt_retire.retire(directory, attempt, lambda: "lead", env=env)
        assert (retired.state, retired.queued_at) == ("exited", None)
        assert retired.exited_at is not None
        assert server.wait(timeout=3) == 0
        kill_spy.assert_not_called()
        assert attempt_retire.retire(directory, attempt, lambda: "lead", env=env) == retired

    listed = spore_list.list_dispatches(directory)["dispatches"]
    assert (listed[0]["outcome"], listed[0]["exited_at"]) == ("failed", retired.exited_at)
    snapshot = attempt_snapshot.read_snapshot(directory)
    assert snapshot is not None
    assert snapshot["attempts"][0]["failed_start_retirement"] == "exited"
    attempts, problems = recorded_sessions.dispatched(directory)
    assert problems == []
    assert attempts[0].ended == retired.exited_at
    assert open_attempts(directory) == ()


def test_hung_prompt_ignoring_sighup_falls_back_to_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
        "signal.signal(signal.SIGINT, signal.SIG_IGN); print('Stuck?'); time.sleep(60)"
    )
    directory = tmp_path / "state"
    directory.mkdir()
    with _private_tmux_prompt(script, "placeholder") as (runtime, server, root):
        attempt = _seed_unpinned_attempt(
            directory,
            "pi",
            roots=[("pi", root.pid, root.started_at)],
            failure=spore_sandbox.STILL_RUNNING,
        )
        # Align socket name with the generated attempt ID.
        (runtime / "pi-placeholder.tmux").rename(runtime / f"pi-spore-{attempt}.tmux")
        subprocess.run(
            [
                "tmux",
                "-S",
                str(runtime / f"pi-spore-{attempt}.tmux"),
                "-N",
                "rename-session",
                "-t",
                "placeholder",
                f"spore-{attempt}",
            ],
            cwd=runtime,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=3,
            check=True,
        )
        Thread(target=server.wait, daemon=True).start()
        signals: list[tuple[int, int]] = []
        real_kill = os.kill

        def spy_kill(pid: int, sig: int) -> None:
            signals.append((pid, sig))
            real_kill(pid, sig)

        monkeypatch.setattr(os, "kill", spy_kill)
        monkeypatch.setattr(failed_start, "_kill_pane", lambda *_a, **_kw: "closed")
        env = _runtime_env(tmp_path, runtime)
        retired = attempt_retire.retire(directory, attempt, lambda: "lead", env=env)
        assert retired.state == "exited"
        assert signals == [(server.pid, signal.SIGTERM)]
        assert server.wait(timeout=3) is not None


def test_concurrent_retire_returns_one_receipt_and_row(tmp_path: Path) -> None:
    script = "import time; print('Trust?'); time.sleep(60)"
    directory = tmp_path / "state"
    directory.mkdir()
    with _private_tmux_prompt(script, "placeholder") as (runtime, server, root):
        attempt = _seed_unpinned_attempt(
            directory,
            "pi",
            roots=[("pi", root.pid, root.started_at)],
            failure=spore_sandbox.STILL_RUNNING,
        )
        sock = runtime / f"pi-spore-{attempt}.tmux"
        (runtime / "pi-placeholder.tmux").rename(sock)
        subprocess.run(
            [
                "tmux",
                "-S",
                str(sock),
                "-N",
                "rename-session",
                "-t",
                "placeholder",
                f"spore-{attempt}",
            ],
            cwd=runtime,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=3,
            check=True,
        )
        Thread(target=server.wait, daemon=True).start()
        env = _runtime_env(tmp_path, runtime)
        barrier = Barrier(2)

        def call_retire() -> attempt_retire.Retirement:
            barrier.wait(timeout=5)
            return attempt_retire.retire(directory, attempt, lambda: "lead", env=env)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: call_retire(), range(2)))
        assert first == second
        assert first.state == "exited"
        assert server.wait(timeout=3) == 0
    with transaction(directory, initialize=False, read_only=True) as db:
        count = db.execute("SELECT count(*) FROM attempt_unpinned_retirements").fetchone()[0]
    assert count == 1


def test_codex_terminal_gone_server_running_retires_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "child.pid"
    server_script = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "child.wait()\n"
    )
    server = subprocess.Popen(
        [sys.executable, "-c", server_script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    reaper = Thread(target=server.wait, daemon=True)
    reaper.start()
    try:
        child_pid = int(_wait_for_text(pid_file))
        table = processes()
        server_gen = Generation(server.pid, int(table[server.pid].start.timestamp()))
        child_gen = Generation(child_pid, int(table[child_pid].start.timestamp()))
        directory = tmp_path / "state"
        directory.mkdir()
        attempt = _seed_unpinned_attempt(
            directory,
            "codex",
            roots=[
                ("codex-server", server_gen.pid, server_gen.started_at),
                ("codex-terminal", 999_999, int(time.time()) - 10),
            ],
            failure="a pinned process exited before readiness",
        )
        with transaction(directory, initialize=False) as db:
            db.execute(attempt_members.LAUNCHES)
            db.execute(attempt_members.PROCESSES)
            db.execute(
                "INSERT INTO attempt_launches VALUES (?,?,?,?)",
                (attempt, f"spore-{attempt}", "codex", attempt[:8]),
            )
            db.executemany(
                "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
                [
                    (
                        attempt,
                        "codex-server",
                        "owner",
                        "a" * 32,
                        server_gen.pid,
                        server_gen.started_at,
                    ),
                    (
                        attempt,
                        "codex-server",
                        "child",
                        "a" * 32,
                        child_gen.pid,
                        child_gen.started_at,
                    ),
                    (
                        attempt,
                        "codex-terminal",
                        "owner",
                        "b" * 32,
                        999_999,
                        server_gen.started_at,
                    ),
                    (
                        attempt,
                        "codex-terminal",
                        "child",
                        "b" * 32,
                        999_998,
                        server_gen.started_at,
                    ),
                ],
            )
        alive, detail, excerpt = failed_start.describe_live_state(
            directory, attempt, {"PATH": os.defpath}
        )
        assert (alive, detail, excerpt) == (
            True,
            "recorded startup process is still running (codex-server)",
            None,
        )

        signals: list[tuple[int, int]] = []
        real_kill = os.kill

        def spy_kill(pid: int, sig: int) -> None:
            signals.append((pid, sig))
            real_kill(pid, sig)

        monkeypatch.setattr(os, "kill", spy_kill)
        retired = attempt_retire.retire(
            directory, attempt, lambda: "lead", env={"PATH": os.defpath}
        )
        assert (retired.state, retired.queued_at) == ("exited", None)
        assert signals == [(child_pid, signal.SIGTERM)]
        reaper.join(timeout=3)
        assert server.returncode is not None

        listed = spore_list.list_dispatches(directory)["dispatches"]
        assert (listed[0]["outcome"], listed[0]["exited_at"]) == ("failed", retired.exited_at)
    finally:
        if server.poll() is None:
            server.kill()
            reaper.join(timeout=3)


def test_process_already_gone_records_exit_without_signaling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    attempt = _seed_unpinned_attempt(
        directory,
        "pi",
        roots=[("pi", 999_997, int(time.time()) - 30)],
    )
    alive, detail, excerpt = failed_start.describe_live_state(
        directory, attempt, {"PATH": os.defpath}
    )
    assert (alive, detail, excerpt) == (False, "all recorded startup processes have exited", None)

    kill_spy = Mock()
    monkeypatch.setattr(os, "kill", kill_spy)
    retired = attempt_retire.retire(directory, attempt, lambda: "lead", env={"PATH": os.defpath})
    assert (retired.state, retired.queued_at) == ("exited", None)
    kill_spy.assert_not_called()
    assert (
        attempt_retire.retire(directory, attempt, lambda: "lead", env={"PATH": os.defpath})
        == retired
    )
    listed = spore_list.list_dispatches(directory)["dispatches"]
    assert listed[0]["exited_at"] == retired.exited_at


def test_pid_reused_by_another_process_ends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stranger = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        real_start = int(processes()[stranger.pid].start.timestamp())
        directory = tmp_path / "state"
        directory.mkdir()
        attempt = _seed_unpinned_attempt(
            directory,
            "pi",
            roots=[("pi", stranger.pid, real_start - 120)],
        )
        real_kill = os.kill
        kill_spy = Mock()
        monkeypatch.setattr(os, "kill", kill_spy)
        retired = attempt_retire.retire(
            directory, attempt, lambda: "lead", env={"PATH": os.defpath}
        )
        assert retired.state == "exited"
        kill_spy.assert_not_called()
        assert stranger.poll() is None
    finally:
        monkeypatch.setattr(os, "kill", real_kill)
        stranger.terminate()
        stranger.wait(timeout=3)


def test_uncertain_identity_ends_nothing_and_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_kill = os.kill
    victim = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        started_at = int(processes()[victim.pid].start.timestamp())
        directory = tmp_path / "state"
        directory.mkdir()
        attempt = _seed_unpinned_attempt(
            directory,
            "pi",
            roots=[("pi", victim.pid, started_at)],
        )
        monkeypatch.setattr(
            failed_start,
            "_verify_uid_and_birth",
            lambda _gen: ("uncertain", "could not verify owner"),
        )
        kill_spy = Mock()
        monkeypatch.setattr(os, "kill", kill_spy)
        with pytest.raises(ValueError, match="could not verify owner"):
            attempt_retire.retire(directory, attempt, lambda: "lead", env={"PATH": os.defpath})
        kill_spy.assert_not_called()
        assert victim.poll() is None
        with transaction(directory, initialize=False, read_only=True) as db:
            assert (
                db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name=?", (failed_start.UNPINNED_TABLE,)
                ).fetchone()
                is None
            )
    finally:
        monkeypatch.setattr(os, "kill", real_kill)
        victim.terminate()
        victim.wait(timeout=3)


def test_wrong_lead_and_empty_recorded_processes_refused(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    attempt = _seed_unpinned_attempt(
        directory,
        "pi",
        roots=[("pi", 999_995, int(time.time()) - 10)],
    )
    with pytest.raises(ValueError, match="only the dispatching lead"):
        attempt_retire.retire(directory, attempt, lambda: "other", env={"PATH": os.defpath})

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty_attempt = _seed_unpinned_attempt(empty_dir, "pi", roots=[])
    with pytest.raises(ValueError, match="no recorded processes"):
        attempt_retire.retire(empty_dir, empty_attempt, lambda: "lead", env={"PATH": os.defpath})


def test_stop_recorded_refuses_when_child_parent_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    stamp = int(now.timestamp())
    table = {
        os.getpid(): Process(1, now, "python"),
        500: Process(1, now, "owner"),
        501: Process(1, now, "child"),
    }
    records = (
        RecordedProcess("codex-server", "owner", Generation(500, stamp)),
        RecordedProcess("codex-server", "child", Generation(501, stamp)),
    )
    monkeypatch.setattr(failed_start, "_verify_uid_and_birth", lambda _g: ("live", None))
    terminal_spy = Mock()
    kill_pane_spy = Mock()
    monkeypatch.setattr(failed_start, "_try_private_terminal", terminal_spy)
    monkeypatch.setattr(failed_start, "_kill_pane", kill_pane_spy)
    kill_spy = Mock()
    refusal = failed_start.stop_recorded(
        "a" * 32,
        "spore-" + "a" * 32,
        "codex",
        records,
        env={"PATH": os.defpath},
        read_processes=lambda: table,
        send_signal=kill_spy,
    )
    assert refusal is not None
    assert "changed parent" in refusal
    kill_spy.assert_not_called()
    terminal_spy.assert_not_called()
    kill_pane_spy.assert_not_called()


def test_mismatched_private_terminal_ends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_kill = os.kill
    script = "import time; time.sleep(60)"
    with _private_tmux_prompt(script, "other-session") as (runtime, server, root):
        directory = tmp_path / "state"
        directory.mkdir()
        attempt = _seed_unpinned_attempt(directory, "pi", roots=[("pi", root.pid, root.started_at)])
        (runtime / "pi-other-session.tmux").rename(runtime / f"pi-spore-{attempt}.tmux")
        kill_spy = Mock()
        monkeypatch.setattr(os, "kill", kill_spy)
        env = _runtime_env(tmp_path, runtime)
        try:
            with pytest.raises(ValueError, match="private terminal identity mismatch"):
                attempt_retire.retire(directory, attempt, lambda: "lead", env=env)
            kill_spy.assert_not_called()
            assert server.poll() is None
        finally:
            monkeypatch.setattr(os, "kill", real_kill)


def test_redact_lines_redacts_secrets_urls_headers_and_ansi() -> None:
    raw = (
        b"\x1b[32mTrust folder?\x1b[0m\n"
        b"URL https://user:secret@example.test/x\n"
        b"Authorization: Bearer token-value\n"
        b"API key: my-raw-key\n"
        b"\n"
    )
    redacted = spore_diagnostics.redact_lines(raw, {"API_KEY": "my-raw-key"})
    assert redacted == (
        "Trust folder? | URL [url] | Authorization: [redacted] | API key: [redacted]"
    )
    many = b"\n".join(f"line-{i}".encode() for i in range(20))
    capped = spore_diagnostics.redact_lines(many, {}, max_lines=3, max_bytes=20)
    assert capped is not None
    assert "line-0" not in capped
    assert len(capped.encode("utf-8")) <= 20
    assert capped.endswith("...")


def test_failed_antigravity_start_still_recovers_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = "a" * 32
    progress = attempt_origin.OriginProgress("failed", "origin start failed", None, None)
    monkeypatch.setattr(
        attempt_start,
        "start_for_readiness",
        lambda *_a, **_kw: StartResult(attempt, None, origin=progress),
    )
    monkeypatch.setattr(
        attempt_start,
        "observed_readiness",
        lambda *_a, **_kw: Readiness("failed", "origin start failed", None),
    )
    monkeypatch.setattr(
        spore_checkout,
        "cleanup",
        lambda *_a, **_kw: {"path": str(tmp_path / f"spore-{attempt}"), "state": "removed"},
    )
    monkeypatch.setattr(
        spore_diagnostics,
        "diagnostic",
        lambda *_a, **_kw: "origin stderr detail",
    )
    result = attempt_start.advance_startup(
        tmp_path,
        "b" * 32,
        lambda *_a: (_ for _ in ()).throw(AssertionError("unused")),
        lambda _args: {},
        deadline=int(time.time()) + 60,
        origin_call=lambda _args, _timeout: {},
    )
    assert isinstance(result.status, Readiness)
    assert result.status.state == "failed"
    assert result.status.detail == "origin start failed. origin stderr detail"


def test_late_root_after_unpinned_retirement_refused_and_stops_spawned_child(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    retired_attempt = _seed_unpinned_attempt(
        directory, "pi", roots=[("pi", 999_991, int(time.time()) - 30)]
    )
    other_receipt = record_dispatch(directory, Request("proj", "other", "lead", "normal", "brief"))[
        "receipt"
    ]
    other_attempt = begin_attempt(directory, other_receipt, lead="lead").id
    attempt_retire.retire(directory, retired_attempt, lambda: "lead", env={"PATH": os.defpath})

    with pytest.raises(ValueError, match="retirement request"):
        attempt_start.record_root(
            directory, retired_attempt, Kind.CODEX_SERVER, Generation(999_992, int(time.time()))
        )

    spawned: list[subprocess.Popen[bytes]] = []

    def spawn(_argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        spawned.append(child)
        return child

    launcher = FleetLauncher({}, tmp_path / "role.md", tmp_path, spawn)
    launch = LaunchPlan((), ("fleet-pi",), None, Kind.PI)
    assert attempt_start.launch_roots(directory, retired_attempt, launcher, launch) == {}
    assert len(spawned) == 1
    assert spawned[0].poll() is not None

    snapshot = attempt_snapshot.read_snapshot(directory)
    assert snapshot is not None
    by_id = {row["attempt"]: row for row in snapshot["attempts"]}
    assert by_id[retired_attempt]["failed_start_retirement"] == "exited"
    assert other_attempt in by_id


def test_late_pin_after_unpinned_retirement_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    retired_attempt = _seed_unpinned_attempt(
        directory, "pi", roots=[("pi", 999_993, int(time.time()) - 30)]
    )
    other_receipt = record_dispatch(directory, Request("proj", "other", "lead", "normal", "brief"))[
        "receipt"
    ]
    other_attempt = begin_attempt(directory, other_receipt, lead="lead").id
    attempt_retire.retire(directory, retired_attempt, lambda: "lead", env={"PATH": os.defpath})

    fake_key = (f"spore-{retired_attempt}", "pi", "c" * 32)
    fake_pin = attempt_members.ProcessPin(
        Kind.PI, "owner", "d" * 32, 999_993, int(time.time()) - 30
    )
    monkeypatch.setattr(
        attempt_members,
        "observe",
        lambda *_a, **_kw: attempt_members.PinnedLaunch(fake_key, (fake_pin,)),
    )
    with pytest.raises(ValueError, match="retirement request"):
        attempt_members.pin_launch(directory, retired_attempt, fake_key, {})

    snapshot = attempt_snapshot.read_snapshot(directory)
    assert snapshot is not None
    by_id = {row["attempt"]: row for row in snapshot["attempts"]}
    assert by_id[retired_attempt]["failed_start_retirement"] == "exited"
    assert by_id[retired_attempt]["launch_key"] is None
    assert other_attempt in by_id


def test_wrapped_opaque_key_unwrapped_and_redacted_while_paths_stay(tmp_path: Path) -> None:
    long_key = "abCD1234efGH5678ijKL9012mnOP3456qrST7890uvWX1234yzAB5678cdEF9012ghIJ3456klMN7890opQR1234stUV5678wxYZ9012abCD1234efGH5678"
    abs_path = "/var/example/spore-0123456789abcdef0123456789abcdef/file"
    home_path = "~/project/spore-0123456789abcdef0123456789abcdef"
    script = (
        "import time\n"
        f"print('Key: {long_key}')\n"
        f"print('Abs: {abs_path}')\n"
        f"print('Home: {home_path}')\n"
        "time.sleep(60)\n"
    )
    with _private_tmux_prompt(script, "placeholder") as (runtime, server, root):
        attempt = "e" * 32
        agent = f"spore-{attempt}"
        sock = runtime / f"pi-{agent}.tmux"
        (runtime / "pi-placeholder.tmux").rename(sock)
        subprocess.run(
            ["tmux", "-S", str(sock), "-N", "rename-session", "-t", "placeholder", agent],
            cwd=runtime,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=3,
            check=True,
        )
        time.sleep(0.3)
        records = (RecordedProcess("pi", "root", root),)
        excerpt = failed_start.capture_terminal(
            attempt, agent, "pi", records, _runtime_env(tmp_path, runtime), runtime=runtime
        )
        assert excerpt is not None
        assert "Key: [redacted]" in excerpt
        assert long_key[:40] not in excerpt
        assert long_key[-20:] not in excerpt
        assert abs_path in excerpt
        assert home_path in excerpt
        assert server.poll() is None


@pytest.mark.parametrize("mode", ["mismatch", "unconfirmed", "timeout", "list-failed"])
def test_kill_pane_conflicts_and_unclear_outcomes_abort_without_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    real_kill = os.kill
    real_tmux_run = failed_start._tmux_run
    script = "import time; time.sleep(60)"
    with _private_tmux_prompt(script, "placeholder") as (runtime, server, root):
        directory = tmp_path / "state"
        directory.mkdir()
        attempt = _seed_unpinned_attempt(directory, "pi", roots=[("pi", root.pid, root.started_at)])
        (runtime / "pi-placeholder.tmux").rename(runtime / f"pi-spore-{attempt}.tmux")
        subprocess.run(
            [
                "tmux",
                "-S",
                str(runtime / f"pi-spore-{attempt}.tmux"),
                "-N",
                "rename-session",
                "-t",
                "placeholder",
                f"spore-{attempt}",
            ],
            cwd=runtime,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=3,
            check=True,
        )

        def fake_tmux_run(
            tmux: str,
            sock: Path,
            args: Sequence[str],
            env: Mapping[str, str],
            deadline: float,
        ) -> subprocess.CompletedProcess[bytes]:
            if mode == "list-failed" and args[0] == "list-panes":
                return subprocess.CompletedProcess((tmux, *args), 1, b"", b"failed")
            if args[0] == "if-shell":
                if mode == "mismatch":
                    return subprocess.CompletedProcess((tmux, *args), 0, b"mismatch\n", b"")
                if mode == "unconfirmed":
                    return subprocess.CompletedProcess((tmux, *args), 1, b"", b"lost server")
                if mode == "timeout":
                    raise subprocess.TimeoutExpired((tmux, *args), 1.0)
            return real_tmux_run(tmux, sock, args, env, deadline)

        kill_spy = Mock()
        monkeypatch.setattr(failed_start, "_tmux_run", fake_tmux_run)
        monkeypatch.setattr(os, "kill", kill_spy)
        env = _runtime_env(tmp_path, runtime)
        expected = (
            "no SIGTERM sent, run retire again"
            if mode in ("unconfirmed", "timeout")
            else "nothing ended"
        )
        try:
            with pytest.raises(ValueError, match=expected):
                attempt_retire.retire(directory, attempt, lambda: "lead", env=env)
            kill_spy.assert_not_called()
            assert server.poll() is None
            with transaction(directory, initialize=False, read_only=True) as db:
                assert (
                    db.execute(
                        "SELECT 1 FROM sqlite_schema WHERE name=?", (failed_start.UNPINNED_TABLE,)
                    ).fetchone()
                    is None
                )
        finally:
            monkeypatch.setattr(os, "kill", real_kill)


def test_kill_pane_lost_closed_only_accepts_gone_socket_and_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    stamp = int(now.timestamp())
    root = RecordedProcess("pi", "root", Generation(777, stamp))
    sock = tmp_path / "pi.tmux"
    pane = failed_start._TerminalPane("/usr/bin/tmux", sock, (1, 1), "$0", "%0", "1", root)
    table_live = {os.getpid(): Process(1, now, "python"), 777: Process(1, now, "tmux")}
    table_gone = {os.getpid(): Process(1, now, "python")}
    monkeypatch.setattr(failed_start, "_socket_id", lambda _p: (1, 1))
    monkeypatch.setattr(failed_start, "_verify_uid_and_birth", lambda _g: ("live", None))
    monkeypatch.setattr(
        failed_start,
        "_tmux_run",
        lambda *_a, **_kw: subprocess.CompletedProcess(("tmux",), 1, b"", b"lost server"),
    )

    def make_query(table: dict[int, Process]) -> failed_start._PaneQuery:
        return failed_start._PaneQuery("a" * 32, "lead", "pi", (root,), {}, tmp_path, lambda: table)

    monkeypatch.setattr(failed_start, "_socket_state", lambda _p: ("ready", (1, 1)))
    assert (
        failed_start._kill_pane(pane, make_query(table_gone), time.monotonic() + 2) == "unconfirmed"
    )
    monkeypatch.setattr(failed_start, "_socket_state", lambda _p: ("ready", (2, 2)))
    assert failed_start._kill_pane(pane, make_query(table_gone), time.monotonic() + 2) == "replaced"
    monkeypatch.setattr(failed_start, "_socket_state", lambda _p: ("missing", None))
    assert (
        failed_start._kill_pane(pane, make_query(table_live), time.monotonic() + 2) == "unconfirmed"
    )
    assert failed_start._kill_pane(pane, make_query(table_gone), time.monotonic() + 2) == "closed"
    monkeypatch.setattr(
        failed_start,
        "_tmux_run",
        lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(("tmux",), 1.0)),
    )
    assert failed_start._kill_pane(pane, make_query(table_gone), time.monotonic() + 2) == "timeout"


def test_live_terminal_with_unverifiable_runtime_or_missing_tmux_aborts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_kill = os.kill
    script = "import time; time.sleep(60)"
    with _private_tmux_prompt(script, "placeholder") as (runtime, server, root):
        directory = tmp_path / "state"
        directory.mkdir()
        attempt = _seed_unpinned_attempt(directory, "pi", roots=[("pi", root.pid, root.started_at)])
        (runtime / "pi-placeholder.tmux").rename(runtime / f"pi-spore-{attempt}.tmux")
        kill_spy = Mock()
        monkeypatch.setattr(os, "kill", kill_spy)
        try:
            with pytest.raises(ValueError, match="could not verify private terminal"):
                attempt_retire.retire(directory, attempt, lambda: "lead", env={"PATH": os.defpath})
            no_tmux = _runtime_env(tmp_path, runtime)
            no_tmux["PATH"] = ""
            with pytest.raises(ValueError, match="tmux unavailable"):
                attempt_retire.retire(directory, attempt, lambda: "lead", env=no_tmux)
            kill_spy.assert_not_called()
            assert server.poll() is None
        finally:
            monkeypatch.setattr(os, "kill", real_kill)


def test_stop_recorded_refuses_all_when_one_record_uncertain_before_pane_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    stamp = int(now.timestamp())
    table = {
        os.getpid(): Process(1, now, "python"),
        500: Process(1, now, "pi"),
        501: Process(1, now, "wrapper"),
    }
    records = (
        RecordedProcess("pi", "root", Generation(500, stamp)),
        RecordedProcess("pi", "wrapper", Generation(501, stamp)),
    )
    monkeypatch.setattr(
        failed_start,
        "_verify_uid_and_birth",
        lambda gen: ("uncertain", "wrong owner") if gen.pid == 501 else ("live", None),
    )
    terminal_spy = Mock()
    kill_spy = Mock()
    monkeypatch.setattr(failed_start, "_try_private_terminal", terminal_spy)
    refusal = failed_start.stop_recorded(
        "a" * 32,
        "spore-" + "a" * 32,
        "pi",
        records,
        env={"PATH": os.defpath},
        read_processes=lambda: table,
        send_signal=kill_spy,
    )
    assert refusal == "wrong owner"
    terminal_spy.assert_not_called()
    kill_spy.assert_not_called()


def test_stop_recorded_stops_immediately_when_record_becomes_uncertain_mid_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    stamp = int(now.timestamp())
    records = (
        RecordedProcess("codex-server", "root", Generation(499, stamp)),
        RecordedProcess("codex-server", "owner", Generation(500, stamp)),
        RecordedProcess("codex-server", "child", Generation(501, stamp)),
    )
    signals: list[tuple[int, int]] = []

    def read_table() -> dict[int, Process]:
        table = {
            os.getpid(): Process(1, now, "python"),
            1: Process(0, now, "init"),
            499: Process(1, now, "root"),
            500: Process(499, now, "owner"),
        }
        if not signals:
            table[501] = Process(500, now, "child")
        return table

    def verify_birth(gen: Generation) -> tuple[str, str | None]:
        if signals and gen.pid == 500:
            return "uncertain", "owner identity changed"
        return "live", None

    monkeypatch.setattr(failed_start, "_verify_uid_and_birth", verify_birth)
    refusal = failed_start.stop_recorded(
        "a" * 32,
        "spore-" + "a" * 32,
        "codex",
        records,
        env={"PATH": os.defpath},
        read_processes=read_table,
        send_signal=lambda pid, sig: signals.append((pid, sig)),
    )
    assert refusal == "owner identity changed"
    assert signals == [(501, signal.SIGTERM)]


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
def test_unpinned_joined_start_refuses_to_end_live_but_records_exited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    real_kill = os.kill
    server = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        started_at = int(processes()[server.pid].start.timestamp())
        directory = tmp_path / "state"
        directory.mkdir()
        role = "codex-server" if harness == "codex" else harness
        attempt = _seed_unpinned_attempt(
            directory,
            harness,
            roots=[(role, server.pid, started_at)],
            failure="startup timed out",
            session="11111111-1111-1111-1111-111111111111",
        )
        kill_spy = Mock()
        monkeypatch.setattr(os, "kill", kill_spy)
        stop_spy = Mock()
        monkeypatch.setattr(failed_start, "stop_recorded", stop_spy)
        with pytest.raises(
            ValueError,
            match="the session has joined; end it with its own exit command, then run this again",
        ):
            attempt_retire.retire(directory, attempt, lambda: "lead", env={"PATH": os.defpath})
        stop_spy.assert_not_called()
        kill_spy.assert_not_called()
        assert server.poll() is None
        with transaction(directory, initialize=False, read_only=True) as db:
            assert (
                db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name=?", (failed_start.UNPINNED_TABLE,)
                ).fetchone()
                is None
            )
    finally:
        monkeypatch.setattr(os, "kill", real_kill)
        server.terminate()
        server.wait(timeout=3)

    retired = attempt_retire.retire(directory, attempt, lambda: "lead", env={"PATH": os.defpath})
    assert (retired.state, retired.queued_at) == ("exited", None)
    assert (
        attempt_retire.retire(directory, attempt, lambda: "lead", env={"PATH": os.defpath})
        == retired
    )


def test_verify_proc_checks_start_time_and_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    btime = 1_700_000_000
    clk_tck = 100
    started_at = btime + 50
    proc_root = tmp_path / "proc"
    pid_dir = proc_root / "42"
    pid_dir.mkdir(parents=True)
    fields = ["S"] + ["0"] * 18 + ["5000"]
    (pid_dir / "stat").write_text(f"42 (weird ) name) {' '.join(fields)}\n", encoding="ascii")
    (proc_root / "stat").write_text(f"cpu 0\nbtime {btime}\n", encoding="ascii")

    assert failed_start._verify_proc(
        Generation(42, started_at), proc_root=proc_root, clk_tck=clk_tck
    ) == ("live", None)
    assert failed_start._verify_proc(
        Generation(42, started_at - 10), proc_root=proc_root, clk_tck=clk_tck
    ) == ("gone", None)
    assert failed_start._verify_proc(
        Generation(43, started_at), proc_root=proc_root, clk_tck=clk_tck
    ) == ("gone", None)

    monkeypatch.setattr(os, "getuid", lambda: os.stat(pid_dir).st_uid + 1)
    assert failed_start._verify_proc(
        Generation(42, started_at - 10), proc_root=proc_root, clk_tck=clk_tck
    ) == ("gone", None)
    status, reason = failed_start._verify_proc(
        Generation(42, started_at), proc_root=proc_root, clk_tck=clk_tck
    )
    assert status == "uncertain"
    assert reason is not None and "not owned by the current user" in reason

    (pid_dir / "stat").write_text("malformed", encoding="ascii")
    assert (
        failed_start._verify_proc(Generation(42, started_at), proc_root=proc_root, clk_tck=clk_tck)[
            0
        ]
        == "uncertain"
    )
    (proc_root / "stat").unlink()
    (pid_dir / "stat").write_text(f"42 (ok) {' '.join(fields)}\n", encoding="ascii")
    assert (
        failed_start._verify_proc(Generation(42, started_at), proc_root=proc_root, clk_tck=clk_tck)[
            0
        ]
        == "uncertain"
    )
