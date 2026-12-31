import os
import shutil
import signal
import socket
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold.jobs import force_end
from slimemold.jobs.force_end import ForceHooks
from slimemold.runtime import bindings, launch_records, leftover_sessions
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.sessions import terminal
from slimemold.sessions.terminal import Pane
from slimemold.spores import attempt_members, attempt_origin, dispatch
from slimemold.spores.attempt_members import StartedMember, pin_launch
from slimemold.spores.dispatch import Request, begin_attempt, record_request

STAMP = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
OWN_PID = 900


def _make_env(tmp_path: Path, runtime: Path | None = None) -> dict[str, str]:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(state)}
    if runtime is not None:
        env["BELLHOP_RUNTIME_DIR"] = str(runtime)
    return env


def _seed_binding_db(
    env: dict[str, str],
    rows: list[tuple[str, str, str, str | None, str | None, int | None, str | None]],
) -> Path:
    db_path = bindings.binding_store(env)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '4')")
        db.execute(
            "CREATE TABLE bindings ("
            "agent TEXT PRIMARY KEY, harness TEXT NOT NULL, state TEXT NOT NULL, "
            "session_id TEXT, tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, "
            "process_started_at TEXT)"
        )
        for agent, harness, state, sid, target, owner, started in rows:
            pid = None if harness == "codex" else owner
            app_pid = owner if harness == "codex" else None
            db.execute(
                "INSERT INTO bindings VALUES (?,?,?,?,?,?,?,?)",
                (agent, harness, state, sid, target, pid, app_pid, started),
            )
        db.commit()
    db_path.chmod(0o600)
    return db_path


def _pin_attempt(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    *,
    task: str = "task-1",
    base_pid: int = 100,
) -> tuple[str, dict[int, Process], str]:
    stamp = STAMP
    receipt = record_request(directory, Request("widgets", task, "job-nightly", "oak", "Brief.\n"))
    attempt_id = begin_attempt(directory, receipt).id
    agent = f"spore-{attempt_id}"
    token = attempt_id[:8] if harness == "codex" else attempt_id
    table: dict[int, Process] = {
        1: Process(0, stamp, "/sbin/launchd"),
        OWN_PID: Process(1, stamp, "/usr/bin/python3"),
    }
    members: dict[Kind, StartedMember] = {}
    launch = launch_records.Launch(agent, token, directory / "launches")
    roles = (
        [(Kind.CODEX_SERVER, base_pid), (Kind.CODEX_TERMINAL, base_pid + 10)]
        if harness == "codex"
        else [(Kind(harness), base_pid)]
    )
    for kind, pid in roles:
        table[pid] = Process(1, stamp, "/bin/owner")
        owner = Generation(pid, int(stamp.timestamp()))
        child = None
        if kind != Kind.PI:
            table[pid + 1] = Process(pid, stamp, "/bin/child")
            child = Generation(pid + 1, owner.started_at)
        members[kind] = StartedMember(owner, child)
        record = launch_records.Member(
            kind,
            uuid4().hex,
            pid,
            child.pid if child else pid,
            attempt_id if harness != "codex" else None,
        )
        launch_records.started(launch, record, table)
    monkeypatch.setattr(attempt_members, "processes", lambda: table)
    pin_launch(directory, attempt_id, (agent, harness, token), members)
    return attempt_id, table, agent


def _make_unix_socket(path: Path) -> socket.socket:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    return sock


@contextmanager
def _short_runtime() -> Iterator[Path]:
    folder = Path(tempfile.mkdtemp(prefix="smrt-", dir="/tmp"))
    os.chmod(folder, 0o700)
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_force_end_closes_pane_and_ends_codex_server_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _short_runtime() as runtime:
        directory = tmp_path / "clock"
        env = _make_env(tmp_path, runtime)
        attempt_id, table, agent = _pin_attempt(directory, monkeypatch, "codex", base_pid=100)
        # Attach pane root above codex-terminal owner and a grandchild beneath codex-server child.
        table[90] = Process(1, STAMP, "/bin/sh")
        table[110] = Process(90, STAMP, "/bin/owner")
        table[150] = Process(101, STAMP, "/bin/grandchild")

        sock_path = runtime / f"codex-{agent}-{attempt_id[:8]}.tmux"
        sock = _make_unix_socket(sock_path)
        try:
            closed_calls: list[tuple[str, str, int]] = []
            killed: list[tuple[int, int]] = []
            clock_now = [0.0]

            def fake_kill(pid: int, sig: int) -> None:
                killed.append((pid, sig))
                table.pop(pid, None)

            def fake_close(path: str, pane_id: str, root: int) -> tuple[bool | None, str]:
                closed_calls.append((path, pane_id, root))
                table.pop(110, None)
                table.pop(111, None)
                return True, ""

            hooks = ForceHooks(
                processes=lambda: dict(table),
                panes=lambda _s: ({"%1": (Pane(90, "$1", agent),)}, None),
                close=fake_close,
                kill=fake_kill,
                clock=lambda: clock_now[0],
                sleep=lambda s: clock_now.__setitem__(0, clock_now[0] + s),
                own_pid=lambda: OWN_PID,
            )
            outcome = force_end.force_end(directory, attempt_id, env, hooks=hooks)
        finally:
            sock.close()

    assert outcome.status == "ended"
    assert outcome.pane_closed is True
    assert closed_calls == [(str(sock_path), "%1", 90)]
    assert (100, signal.SIGTERM) in killed
    assert (101, signal.SIGTERM) in killed
    assert (150, signal.SIGTERM) in killed


def test_force_end_escalates_sigterm_to_sigkill_and_reports_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = _make_env(tmp_path)
    attempt_id, table, _ = _pin_attempt(directory, monkeypatch, "pi", base_pid=200)
    signals: list[tuple[int, int]] = []
    clock_now = [0.0]

    def kill_only_on_sigkill(pid: int, sig: int) -> None:
        signals.append((pid, sig))
        if sig == signal.SIGKILL:
            table.pop(pid, None)

    hooks = ForceHooks(
        processes=lambda: dict(table),
        kill=kill_only_on_sigkill,
        clock=lambda: clock_now[0],
        sleep=lambda s: clock_now.__setitem__(0, clock_now[0] + s),
        own_pid=lambda: OWN_PID,
        term_grace=2.0,
        settle_seconds=2.0,
        poll_seconds=1.0,
    )
    outcome = force_end.force_end(directory, attempt_id, env, hooks=hooks)
    assert outcome.status == "ended"
    assert signals == [(200, signal.SIGTERM), (200, signal.SIGKILL)]

    attempt2, table2, _ = _pin_attempt(directory, monkeypatch, "pi", task="task-2", base_pid=210)
    clock_now[0] = 0.0
    immortal_hooks = ForceHooks(
        processes=lambda: dict(table2),
        kill=lambda _pid, _sig: None,
        clock=lambda: clock_now[0],
        sleep=lambda s: clock_now.__setitem__(0, clock_now[0] + s),
        own_pid=lambda: OWN_PID,
        term_grace=1.0,
        settle_seconds=1.0,
        poll_seconds=1.0,
    )
    stuck = force_end.force_end(directory, attempt2, env, hooks=immortal_hooks)
    assert stuck.status == "still_running"
    assert stuck.remaining == (210,)


def test_force_end_not_observed_when_processes_fail_after_signaling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = _make_env(tmp_path)
    attempt_id, table, _ = _pin_attempt(directory, monkeypatch, "pi", base_pid=220)
    calls = [0]
    clock_now = [0.0]

    def flaky_processes() -> dict[int, Process]:
        calls[0] += 1
        if calls[0] <= 2:
            return dict(table)
        raise OSError("ps failed")

    hooks = ForceHooks(
        processes=flaky_processes,
        kill=lambda _pid, _sig: None,
        clock=lambda: clock_now[0],
        sleep=lambda s: clock_now.__setitem__(0, clock_now[0] + s),
        own_pid=lambda: OWN_PID,
        term_grace=1.0,
        settle_seconds=1.0,
        poll_seconds=1.0,
    )
    outcome = force_end.force_end(directory, attempt_id, env, hooks=hooks)
    assert outcome.status == "not_observed"


def test_force_end_refuses_unsafe_conditions_and_kills_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = _make_env(tmp_path)
    killed: list[tuple[int, int]] = []

    def forbid_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))

    assert (
        force_end.force_end(
            directory, "a" * 32, env, hooks=ForceHooks(kill=forbid_kill, own_pid=lambda: OWN_PID)
        ).status
        == "refused"
    )

    attempt_id, table, _ = _pin_attempt(directory, monkeypatch, "pi", base_pid=300)

    def bad_ps() -> dict[int, Process]:
        raise OSError("boom")

    assert (
        force_end.force_end(
            directory,
            attempt_id,
            env,
            hooks=ForceHooks(processes=bad_ps, kill=forbid_kill, own_pid=lambda: OWN_PID),
        ).status
        == "refused"
    )

    assert (
        force_end.force_end(
            directory,
            attempt_id,
            env,
            hooks=ForceHooks(
                processes=lambda: {300: table[300]}, kill=forbid_kill, own_pid=lambda: OWN_PID
            ),
        ).status
        == "refused"
    )

    # Self/ancestor overlap.
    ancestor_table = dict(table)
    ancestor_table[OWN_PID] = Process(300, STAMP, "/usr/bin/python3")
    res = force_end.force_end(
        directory,
        attempt_id,
        env,
        hooks=ForceHooks(
            processes=lambda: ancestor_table, kill=forbid_kill, own_pid=lambda: OWN_PID
        ),
    )
    assert res.status == "refused"
    assert "ancestor" in res.detail

    # PID reused -> already_ended, kills nothing.
    reused_table = dict(table)
    reused_table[300] = Process(1, STAMP + timedelta(seconds=60), "/bin/other")
    reused = force_end.force_end(
        directory,
        attempt_id,
        env,
        hooks=ForceHooks(processes=lambda: reused_table, kill=forbid_kill, own_pid=lambda: OWN_PID),
    )
    assert reused.status == "already_ended"

    # Unreadable Bellhop bindings.
    bad_db = bindings.binding_store(env)
    bad_db.parent.mkdir(parents=True, exist_ok=True)
    bad_db.write_text("not sqlite", encoding="utf-8")
    assert (
        force_end.force_end(
            directory,
            attempt_id,
            env,
            hooks=ForceHooks(processes=lambda: table, kill=forbid_kill, own_pid=lambda: OWN_PID),
        ).status
        == "refused"
    )
    bad_db.unlink()

    # Live binding with owner is None.
    _seed_binding_db(env, [("lead", "claude", "live", "sid-1", None, None, STAMP.isoformat())])
    ownerless = force_end.force_end(
        directory,
        attempt_id,
        env,
        hooks=ForceHooks(processes=lambda: table, kill=forbid_kill, own_pid=lambda: OWN_PID),
    )
    assert ownerless.status == "refused"
    assert "lack a recorded process" in ownerless.detail

    # Live binding overlapping target PID.
    _seed_binding_db(env, [("lead", "pi", "live", "sid-1", None, 300, STAMP.isoformat())])
    overlap = force_end.force_end(
        directory,
        attempt_id,
        env,
        hooks=ForceHooks(processes=lambda: table, kill=forbid_kill, own_pid=lambda: OWN_PID),
    )
    assert overlap.status == "refused"
    assert "Bellhop binding" in overlap.detail
    bindings.binding_store(env).unlink()

    # Overlap with another live attempt.
    other_attempt, other_table, _ = _pin_attempt(
        directory, monkeypatch, "pi", task="task-other", base_pid=400
    )
    table[400] = Process(300, STAMP, "/bin/shared")
    other_overlap = force_end.force_end(
        directory,
        attempt_id,
        env,
        hooks=ForceHooks(processes=lambda: table, kill=forbid_kill, own_pid=lambda: OWN_PID),
    )
    assert other_overlap.status == "refused"
    assert "another live dispatch attempt" in other_overlap.detail
    del table[400]
    assert other_attempt != attempt_id
    assert 400 in other_table
    assert killed == []


def test_force_end_refuses_bad_socket_and_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    killed: list[tuple[int, int]] = []

    def forbid_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))

    attempt_id, table, agent = _pin_attempt(directory, monkeypatch, "pi", base_pid=300)
    with _short_runtime() as runtime:
        env_sym = _make_env(tmp_path, runtime)
        sock_path = runtime / f"pi-{agent}.tmux"
        sock_path.symlink_to(tmp_path / "fake")
        sym_res = force_end.force_end(
            directory,
            attempt_id,
            env_sym,
            hooks=ForceHooks(processes=lambda: table, kill=forbid_kill, own_pid=lambda: OWN_PID),
        )
        assert sym_res.status == "refused"
        sock_path.unlink()

        # Pane root not ancestor of owner refused.
        sock = _make_unix_socket(sock_path)
        try:
            bad_pane = force_end.force_end(
                directory,
                attempt_id,
                env_sym,
                hooks=ForceHooks(
                    processes=lambda: table,
                    panes=lambda _s: ({"%1": (Pane(777, "$1", agent),)}, None),
                    kill=forbid_kill,
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert bad_pane.status == "refused"
            assert "not an ancestor" in bad_pane.detail

            unreadable_pane = force_end.force_end(
                directory,
                attempt_id,
                env_sym,
                hooks=ForceHooks(
                    processes=lambda: table,
                    panes=lambda _s: (None, "timeout"),
                    kill=forbid_kill,
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert unreadable_pane.status == "refused"
        finally:
            sock.close()

    assert killed == []


def test_force_end_reuses_terminal_binding_check_on_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _short_runtime() as runtime:
        directory = tmp_path / "clock"
        env = _make_env(tmp_path, runtime)
        attempt_id, table, agent = _pin_attempt(directory, monkeypatch, "pi", base_pid=500)
        table[490] = Process(1, STAMP, "/bin/sh")
        table[500] = Process(490, STAMP, "/bin/pi")
        sock_path = runtime / f"pi-{agent}.tmux"
        sock = _make_unix_socket(sock_path)
        try:
            _seed_binding_db(
                env,
                [
                    (
                        "lead",
                        "pi",
                        "live",
                        "sid-x",
                        f"-S {sock_path} {agent}:%1",
                        999,
                        STAMP.isoformat(),
                    )
                ],
            )
            assert "lead" in terminal.bound_sessions(bindings.binding_store(env))
            closed: list[tuple[str, str, int]] = []
            killed: list[tuple[int, int]] = []

            def record_close(s: str, p: str, r: int) -> tuple[bool | None, str]:
                closed.append((s, p, r))
                return True, ""

            outcome = force_end.force_end(
                directory,
                attempt_id,
                env,
                hooks=ForceHooks(
                    processes=lambda: table,
                    panes=lambda _s: ({"%1": (Pane(490, "$1", agent),)}, None),
                    close=record_close,
                    kill=lambda p, s: killed.append((p, s)),
                    own_pid=lambda: OWN_PID,
                ),
            )
        finally:
            sock.close()

    assert outcome.status == "refused"
    assert closed == []
    assert killed == []


def test_force_end_pane_close_not_observed_on_sigterm_abort_and_refuses_shared_or_swapped_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _short_runtime() as runtime:
        directory = tmp_path / "clock"
        env = _make_env(tmp_path, runtime)
        attempt_id, table, agent = _pin_attempt(directory, monkeypatch, "pi", base_pid=510)
        table[509] = Process(1, STAMP, "/bin/sh")
        table[510] = Process(509, STAMP, "/bin/pi")
        sock_path = runtime / f"pi-{agent}.tmux"
        sock = _make_unix_socket(sock_path)
        try:
            # Shared pane across two tmux sessions is refused.
            killed: list[tuple[int, int]] = []
            shared = force_end.force_end(
                directory,
                attempt_id,
                env,
                hooks=ForceHooks(
                    processes=lambda: table,
                    panes=lambda _s: (
                        {"%1": (Pane(509, "$1", agent), Pane(509, "$2", "other"))},
                        None,
                    ),
                    kill=lambda p, s: killed.append((p, s)),
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert shared.status == "refused"
            assert "shared across 2 tmux sessions" in shared.detail
            assert killed == []

            # TOCTOU: binding claimed between _prepare_target and _close_verified_pane refuses.
            ps_calls = [0]
            closed_calls: list[tuple[str, str, int]] = []

            def ps_claim_binding() -> dict[int, Process]:
                ps_calls[0] += 1
                if ps_calls[0] == 2:
                    _seed_binding_db(
                        env,
                        [("lead", "pi", "live", "sid-1", None, 510, STAMP.isoformat())],
                    )
                return table

            def record_close(s: str, p: str, r: int) -> tuple[bool | None, str]:
                closed_calls.append((s, p, r))
                return True, ""

            toctou = force_end.force_end(
                directory,
                attempt_id,
                env,
                hooks=ForceHooks(
                    processes=ps_claim_binding,
                    panes=lambda _s: ({"%1": (Pane(509, "$1", agent),)}, None),
                    close=record_close,
                    kill=lambda p, s: killed.append((p, s)),
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert toctou.status == "refused"
            assert "Bellhop binding" in toctou.detail
            assert closed_calls == []
            assert killed == []
            bindings.binding_store(env).unlink()

            # Pane closed, then SIGTERM process-table check fails -> not_observed (not refused).
            ps_calls[0] = 0

            def ps_fail_on_sigterm() -> dict[int, Process]:
                ps_calls[0] += 1
                if ps_calls[0] <= 2:
                    return dict(table)
                raise OSError("ps vanished")

            partial = force_end.force_end(
                directory,
                attempt_id,
                env,
                hooks=ForceHooks(
                    processes=ps_fail_on_sigterm,
                    panes=lambda _s: ({"%1": (Pane(509, "$1", agent),)}, None),
                    close=lambda _s, _p, _r: (True, ""),
                    kill=lambda p, s: killed.append((p, s)),
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert partial.status == "not_observed"
            assert partial.pane_closed is True
            assert "cannot verify process table" in partial.detail
        finally:
            sock.close()


def test_force_end_detects_origin_attempt_overlap_and_uses_env_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    alt_home = tmp_path / "alt-home"
    alt_cfg = alt_home / ".config" / "bellhop"
    alt_cfg.mkdir(parents=True)
    # Point alt_home's bellhop config to a symlink runtime path so _configured_runtime triggers error.
    bad_runtime = tmp_path / "bad-runtime"
    bad_runtime.symlink_to(tmp_path / "missing")
    (alt_cfg / "config.toml").write_text(f'runtime_dir = "{bad_runtime}"\n', encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    env_home_only = {"HOME": str(alt_home), "XDG_STATE_HOME": str(state)}

    attempt_id, table, _ = _pin_attempt(directory, monkeypatch, "pi", base_pid=610)
    receipt = record_request(
        directory, Request("widgets", "origin-task", "lead", "oak", "Brief.\n")
    )
    origin_attempt = begin_attempt(directory, receipt).id
    birth_us = int(STAMP.timestamp()) * 1_000_000
    with dispatch.transaction(directory, initialize=False) as db:
        db.execute(attempt_origin.SCHEMA)
        db.execute(attempt_origin.TERMINAL_SCHEMA)
        db.execute(
            "INSERT INTO attempt_origin_starts"
            "(attempt_id, agent, harness, launch_id, deadline, pid, started_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                origin_attempt,
                f"spore-{origin_attempt}",
                "antigravity",
                origin_attempt,
                9999999999,
                610,
                int(STAMP.timestamp()),
            ),
        )
    killed: list[tuple[int, int]] = []
    origin_overlap = force_end.force_end(
        directory,
        attempt_id,
        _make_env(tmp_path),
        hooks=ForceHooks(
            processes=lambda: table,
            kill=lambda p, s: killed.append((p, s)),
            own_pid=lambda: OWN_PID,
        ),
    )
    assert origin_overlap.status == "refused"
    assert "another live dispatch attempt" in origin_overlap.detail

    with dispatch.transaction(directory, initialize=False) as db:
        db.execute("UPDATE attempt_origin_starts SET pid=699 WHERE attempt_id=?", (origin_attempt,))
        db.execute(
            "INSERT INTO attempt_origin_terminals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                origin_attempt,
                str(tmp_path / "agy.tmux"),
                1,
                2,
                690,
                birth_us,
                b"$1",
                b"%1",
                691,
                birth_us,
                610,
                691,
                birth_us,
                "Antigravity",
            ),
        )
    term_overlap = force_end.force_end(
        directory,
        attempt_id,
        _make_env(tmp_path),
        hooks=ForceHooks(
            processes=lambda: table,
            kill=lambda p, s: killed.append((p, s)),
            own_pid=lambda: OWN_PID,
        ),
    )
    assert term_overlap.status == "refused"
    assert "another live dispatch attempt" in term_overlap.detail
    assert killed == []

    # Verify env["HOME"]/.config is consulted when XDG_CONFIG_HOME and config_home are unset.
    with dispatch.transaction(directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_origin_terminals WHERE attempt_id=?", (origin_attempt,))
        db.execute("DELETE FROM attempt_origin_starts WHERE attempt_id=?", (origin_attempt,))
    env_home_res = force_end.force_end(
        directory,
        attempt_id,
        env_home_only,
        hooks=ForceHooks(
            processes=lambda: table,
            kill=lambda p, s: killed.append((p, s)),
            own_pid=lambda: OWN_PID,
        ),
    )
    assert env_home_res.status == "refused"
    assert "cannot verify terminal pane" in env_home_res.detail
    assert killed == []


def test_force_end_socket_pane_kill_and_reverify_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _short_runtime() as runtime:
        directory = tmp_path / "clock"
        env = _make_env(tmp_path, runtime)
        attempt_id, table, agent = _pin_attempt(directory, monkeypatch, "pi", base_pid=700)
        table[690] = Process(1, STAMP, "/bin/sh")
        table[700] = Process(690, STAMP, "/bin/pi")
        sock_path = runtime / f"pi-{agent}.tmux"
        sock = _make_unix_socket(sock_path)
        try:
            # Multiple panes matching session refused.
            multi = force_end.force_end(
                directory,
                attempt_id,
                env,
                hooks=ForceHooks(
                    processes=lambda: table,
                    panes=lambda _s: (
                        {"%1": (Pane(690, "$1", agent),), "%2": (Pane(690, "$2", agent),)},
                        None,
                    ),
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert multi.status == "refused" and "found 2" in multi.detail

            # Pane outlived owner refused.
            dead_owner = {k: v for k, v in table.items() if k != 700}
            dead_owner[700] = Process(690, STAMP + timedelta(seconds=10), "/bin/other")
            assert (
                force_end.force_end(
                    directory,
                    attempt_id,
                    env,
                    hooks=ForceHooks(
                        processes=lambda: dead_owner,
                        panes=lambda _s: ({"%1": (Pane(690, "$1", agent),)}, None),
                        own_pid=lambda: OWN_PID,
                    ),
                ).status
                == "already_ended"
            )

            # Socket deleted before close refuses.
            ps_calls = [0]

            def unlink_before_close() -> dict[int, Process]:
                ps_calls[0] += 1
                if ps_calls[0] == 2:
                    sock.close()
                    sock_path.unlink()
                return table

            deleted_res = force_end.force_end(
                directory,
                attempt_id,
                env,
                hooks=ForceHooks(
                    processes=unlink_before_close,
                    panes=lambda _s: ({"%1": (Pane(690, "$1", agent),)}, None),
                    close=lambda _s, _p, _r: (True, ""),
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert deleted_res.status == "refused"
            assert "cannot re-verify terminal socket" in deleted_res.detail
        finally:
            sock.close()

        # Recreate socket and test close returning (False, "") vs (None, "timeout").
        sock2 = _make_unix_socket(sock_path)
        try:
            ps_calls = [0]

            def fail_sigterm_ps() -> dict[int, Process]:
                ps_calls[0] += 1
                if ps_calls[0] <= 2:
                    return dict(table)
                raise OSError("ps down")

            not_acted = force_end.force_end(
                directory,
                attempt_id,
                env,
                hooks=ForceHooks(
                    processes=fail_sigterm_ps,
                    panes=lambda _s: ({"%1": (Pane(690, "$1", agent),)}, None),
                    close=lambda _s, _p, _r: (False, ""),
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert not_acted.status == "refused"

            ps_calls = [0]
            maybe_acted = force_end.force_end(
                directory,
                attempt_id,
                env,
                hooks=ForceHooks(
                    processes=fail_sigterm_ps,
                    panes=lambda _s: ({"%1": (Pane(690, "$1", agent),)}, None),
                    close=lambda _s, _p, _r: (None, "timeout"),
                    own_pid=lambda: OWN_PID,
                ),
            )
            assert maybe_acted.status == "not_observed"
        finally:
            sock2.close()


def test_force_end_kill_errors_finish_wait_and_paneless_reverify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    clock_now = [0.0]
    # Pane-less path: kill raising ProcessLookupError / OSError and _finish_wait losing ps.
    no_pane_env = _make_env(tmp_path)
    attempt2, table2, _ = _pin_attempt(directory, monkeypatch, "pi", task="task-kill", base_pid=720)
    clock_now = [0.0]

    def kill_lookup(_pid: int, _sig: int) -> None:
        table2.pop(720, None)
        raise ProcessLookupError

    assert (
        force_end.force_end(
            directory,
            attempt2,
            no_pane_env,
            hooks=ForceHooks(
                processes=lambda: dict(table2),
                kill=kill_lookup,
                clock=lambda: clock_now[0],
                sleep=lambda s: clock_now.__setitem__(0, clock_now[0] + s),
                own_pid=lambda: OWN_PID,
            ),
        ).status
        == "ended"
    )

    attempt3, table3, _ = _pin_attempt(
        directory, monkeypatch, "pi", task="task-oserr", base_pid=730
    )
    ps_count = [0]
    clock_now[0] = 0.0

    def ps_drop_after_sigkill() -> dict[int, Process]:
        ps_count[0] += 1
        if ps_count[0] <= 5:
            return dict(table3)
        raise OSError("ps vanished")

    def kill_perm(_pid: int, _sig: int) -> None:
        raise PermissionError("denied")

    lost_after_kill = force_end.force_end(
        directory,
        attempt3,
        no_pane_env,
        hooks=ForceHooks(
            processes=ps_drop_after_sigkill,
            kill=kill_perm,
            clock=lambda: clock_now[0],
            sleep=lambda s: clock_now.__setitem__(0, clock_now[0] + s),
            own_pid=lambda: OWN_PID,
            term_grace=1.0,
            settle_seconds=1.0,
            poll_seconds=1.0,
        ),
    )
    assert lost_after_kill.status == "not_observed"
    assert "denied" in lost_after_kill.detail

    # Pane-less TOCTOU binding before SIGTERM refuses without signaling; before SIGKILL returns not_observed.
    attempt4, table4, _ = _pin_attempt(
        directory, monkeypatch, "pi", task="task-toctou", base_pid=740
    )
    ps_count = [0]
    killed4: list[tuple[int, int]] = []

    def bind_before_sigterm() -> dict[int, Process]:
        ps_count[0] += 1
        if ps_count[0] == 2:
            _seed_binding_db(
                no_pane_env, [("lead", "pi", "live", "sid-t", None, 740, STAMP.isoformat())]
            )
        return dict(table4)

    refused_term = force_end.force_end(
        directory,
        attempt4,
        no_pane_env,
        hooks=ForceHooks(
            processes=bind_before_sigterm,
            kill=lambda p, s: killed4.append((p, s)),
            own_pid=lambda: OWN_PID,
        ),
    )
    assert refused_term.status == "refused"
    assert killed4 == []
    bindings.binding_store(no_pane_env).unlink()

    ps_count = [0]
    clock_now[0] = 0.0

    def bind_before_sigkill() -> dict[int, Process]:
        ps_count[0] += 1
        if ps_count[0] == 4:
            _seed_binding_db(
                no_pane_env, [("lead", "pi", "live", "sid-k", None, 740, STAMP.isoformat())]
            )
        return dict(table4)

    aborted_kill = force_end.force_end(
        directory,
        attempt4,
        no_pane_env,
        hooks=ForceHooks(
            processes=bind_before_sigkill,
            kill=lambda p, s: killed4.append((p, s)),
            clock=lambda: clock_now[0],
            sleep=lambda s: clock_now.__setitem__(0, clock_now[0] + s),
            own_pid=lambda: OWN_PID,
            term_grace=0.0,
            settle_seconds=1.0,
            poll_seconds=1.0,
        ),
    )
    assert aborted_kill.status == "not_observed"
    assert killed4 == [(740, signal.SIGTERM)]


def test_force_end_stops_when_store_changes_during_final_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "clock"
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    attempt, table, _ = _pin_attempt(
        directory, monkeypatch, "pi", task="task-store-change", base_pid=760
    )
    _seed_binding_db(env, [])
    real_version = leftover_sessions.store_version
    calls = 0

    def changed_on_final_check(path: Path) -> leftover_sessions.StoreVersion:
        nonlocal calls
        calls += 1
        version = real_version(path)
        if calls == 2:
            db, wal, journal = version
            return (db._replace(size=db.size + 1), wal, journal)
        return version

    monkeypatch.setattr(terminal, "store_version", changed_on_final_check)
    killed: list[tuple[int, int]] = []
    closed: list[tuple[str, str, int]] = []

    def record_close(socket: str, pane: str, pid: int) -> tuple[bool | None, str]:
        closed.append((socket, pane, pid))
        return True, "closed"

    result = force_end.force_end(
        directory,
        attempt,
        env,
        hooks=ForceHooks(
            processes=lambda: dict(table),
            kill=lambda pid, sig: killed.append((pid, sig)),
            close=record_close,
            own_pid=lambda: OWN_PID,
        ),
    )
    assert result.status == "refused"
    assert killed == []
    assert closed == []
    assert calls == 2
