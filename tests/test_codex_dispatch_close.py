import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dispatch_fixture import STAMP, Worker, finish_worker
from slimemold import attempt_exit, attempt_shutdown, cli, codex_dispatch
from slimemold import codex_host as host
from slimemold.attempt_shutdown import request_shutdown
from slimemold.attempt_start import ROOTS, STARTS
from slimemold.bindings import binding_store
from slimemold.clock_io import JSON
from slimemold.dispatch import NAME, transaction
from slimemold.launch_records import AGENT, LAUNCH
from slimemold.self_exit import Process

SERVER_OWNER, SERVER, TERMINAL_OWNER, TERMINAL = 10, 11, 20, 21

CLOSE_WITH_SNAPSHOT = """
import json, os, sys
from datetime import datetime
from slimemold import attempt_exit, cli
from slimemold.self_exit import Process

parent = int(sys.argv[1])
table = {pid: Process(ppid, datetime.fromisoformat(start), exe)
         for pid, ppid, start, exe in json.load(sys.stdin)}
table[os.getpid()] = Process(parent, table[parent].start, 'slimemold')
cli.processes = attempt_exit.processes = lambda: table
raise SystemExit(cli.main(sys.argv[2:]))
"""


@dataclass
class Case:
    worker: Worker
    launch: host.Launch
    child: Mock
    receipt: str
    native: Mock
    transport: Mock

    @contextmanager
    def registered(self) -> Iterator[socket.socket]:
        ui, peer = socket.socketpair()
        with ui, peer:
            ui.settimeout(2)
            self.launch.register(peer, TERMINAL)
            assert ui.recv(128) == b"paired\n"
            yield ui

    def poll(self) -> None:
        assert self.launch.terminal and self.launch.terminal.dispatch
        self.launch.poll_shutdown()


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, "codex", monkeypatch)
    token = worker.attempt[:8]
    path = tmp_path / f"codex-worker-{token}.sock"
    env = {AGENT: "worker", LAUNCH: token, "XDG_STATE_HOME": str(tmp_path)}
    with transaction(directory, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?, 'worker','codex',?)", (worker.attempt, token)
        )
        db.executemany(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            [
                (worker.attempt, "codex-server", SERVER_OWNER, int(STAMP.timestamp())),
                (worker.attempt, "codex-terminal", TERMINAL_OWNER, int(STAMP.timestamp())),
            ],
        )
    db_path = binding_store(env)
    db_path.parent.mkdir()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(
            "CREATE TABLE meta(key,value); INSERT INTO meta VALUES('schema_version','3');"
            "CREATE TABLE bindings(agent,harness,state,session_id,app_server_pid,"
            "app_server_socket,tmux_target,pid,process_started_at);"
        )
    receipt = finish_worker(worker, monkeypatch)
    monkeypatch.setattr(host, "os", SimpleNamespace(getpid=lambda: SERVER_OWNER))
    monkeypatch.setattr(host, "processes", lambda **_: dict(worker.table))
    monkeypatch.setattr(host, "peer_pid", lambda _: TERMINAL_OWNER)
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: SERVER_OWNER)
    monkeypatch.setattr(attempt_shutdown, "processes", lambda: dict(worker.table))
    transport = Mock(side_effect=lambda p, s, **_: (p, s) == (TERMINAL, SERVER))
    monkeypatch.setattr(host, "connected_terminal", transport)

    @contextmanager
    def watch(pids: tuple[int, ...]) -> Iterator[Callable[[], bool]]:
        original = {pid: worker.table[pid] for pid in pids}
        yield lambda: any(worker.table.get(pid) != p for pid, p in original.items())

    monkeypatch.setattr(host, "watch_exits", watch)

    def native_session(
        args: tuple[str, ...], env: Mapping[str, str], remaining: Callable[[], float]
    ) -> JSON:
        assert args == ("hooklinesinker", "sessions", "--json")
        assert env == {"XDG_STATE_HOME": str(tmp_path)}
        assert 0 < remaining() <= host.SHUTDOWN_BUDGET
        with transaction(directory, initialize=False, exclusive=True, timeout=0):
            return worker.call(args)

    native = Mock(side_effect=native_session)
    monkeypatch.setattr(codex_dispatch, "read_report", native)
    child = Mock(spec=subprocess.Popen, pid=SERVER, returncode=None)
    child.poll.side_effect = lambda: child.returncode
    launch = host.Launch(child, path, db_path, env, codex_dispatch.dispatch_host(path, env))
    return Case(worker, launch, child, receipt, native, transport)


def bind_lead(case: Case, pid: int, name: str) -> None:
    case.worker.table[pid] = Process(1, STAMP, "fixture lead")
    with closing(sqlite3.connect(case.launch.db)) as db, db:
        db.execute(
            "INSERT INTO bindings(agent,harness,state,session_id,pid,process_started_at) "
            "VALUES (?,'pi','live',?,?,?)",
            (name, f"{name}-{pid}", pid, STAMP.isoformat()),
        )


def invoke_close(case: Case, parent: int, receipt: str) -> subprocess.CompletedProcess[str]:
    snapshot = [
        (pid, p.parent, p.start.isoformat(), p.executable) for pid, p in case.worker.table.items()
    ]
    return subprocess.run(
        [sys.executable, "-I", "-c", CLOSE_WITH_SNAPSHOT, str(parent), "spore", "close", receipt],
        env={"PATH": os.defpath, "XDG_STATE_HOME": case.launch.env["XDG_STATE_HOME"]},
        input=json.dumps(snapshot),
        capture_output=True,
        check=False,
        text=True,
        timeout=8,
    )


def test_spore_close_recovers_the_original_receipt_after_a_lead_restart(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = case.worker.directory
    table = case.worker.table
    neighbor = Worker(directory, "codex", monkeypatch, task="neighbor", first_process=(70, STAMP))
    neighbor_receipt = finish_worker(neighbor, monkeypatch)
    witness = {pid: p for pid, p in neighbor.table.items() if pid not in table}
    table.update(witness)
    bind_lead(case, 50, "lead")

    def close(parent: int, state: str) -> None:
        reply = invoke_close(case, parent, case.receipt)
        assert reply.returncode == 0, reply.stderr
        assert json.loads(reply.stdout) == {"receipt": case.receipt, "state": state}

    close(50, "requested")
    with closing(sqlite3.connect(case.launch.db)) as db, db:
        db.execute("UPDATE bindings SET state='ended' WHERE agent='lead'")
    del table[50]
    bind_lead(case, 51, "lead")
    close(51, "requested")

    with case.registered():
        case.poll()
        case.poll()
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    close(51, "accepted")

    del table[SERVER_OWNER], table[SERVER], table[TERMINAL_OWNER]
    table[TERMINAL] = Process(1, STAMP, "surviving terminal")
    close(51, "accepted")
    with transaction(directory, initialize=False, read_only=True) as db:
        assert db.execute("SELECT finish_receipt FROM attempt_exits").fetchall() == []

    del table[TERMINAL]
    table[SERVER] = Process(1, STAMP.replace(day=2), "unrelated reused pid")
    close(51, "exited")
    close(51, "exited")
    bind_lead(case, 60, "another-lead")
    refused = invoke_close(case, 60, case.receipt)
    assert refused.returncode == 1
    assert "only the dispatching lead" in refused.stderr
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    with transaction(directory, initialize=False, read_only=True) as db:
        assert db.execute("SELECT finish_receipt, accepted FROM attempt_shutdowns").fetchall() == [
            (case.receipt, 1)
        ]
        assert db.execute("SELECT finish_receipt FROM attempt_exits").fetchall() == [
            (case.receipt,)
        ]
        assert db.execute(
            "SELECT attempt_id FROM attempt_finishes WHERE receipt=?", (neighbor_receipt,)
        ).fetchone() == (neighbor.attempt,)
    assert {pid: table[pid] for pid in witness} == witness


@pytest.mark.parametrize(
    ("caller", "kind", "reason"),
    [
        (1, "finish", "no fleet agent's session is calling"),
        (60, "finish", "only the dispatching lead"),
        (50, "dispatch", "unknown dispatch finish receipt"),
        (50, "attempt", "unknown dispatch finish receipt"),
        (50, "claude", "requires a Codex or Pi spore"),
    ],
)
def test_spore_close_refuses_before_recording_shutdown_or_exit(
    case: Case, monkeypatch: pytest.MonkeyPatch, caller: int, kind: str, reason: str
) -> None:
    bind_lead(case, 50, "lead")
    bind_lead(case, 60, "another-lead")
    receipts = {
        "finish": case.receipt,
        "dispatch": case.worker.receipt,
        "attempt": case.worker.attempt,
    }
    if kind == "claude":
        directory = case.worker.directory
        worker = Worker(
            directory, "claude", monkeypatch, task="claude-task", first_process=(70, STAMP)
        )
        receipts["claude"] = finish_worker(worker, monkeypatch)
        case.worker.table.update(
            {pid: p for pid, p in worker.table.items() if pid not in case.worker.table}
        )
    reply = invoke_close(case, caller, receipts[kind])
    assert reply.returncode == 1
    assert reason in reply.stderr
    with transaction(case.worker.directory, initialize=False, read_only=True) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('attempt_shutdowns', 'attempt_exits')"
            ).fetchall()
            == []
        )


def test_spore_close_rechecks_the_lead_after_waiting_for_the_writer(
    case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bind_lead(case, 50, "lead")
    case.worker.table[os.getpid()] = Process(50, STAMP, "fixture tool")
    monkeypatch.setenv("XDG_STATE_HOME", case.launch.env["XDG_STATE_HOME"])
    monkeypatch.setattr(cli, "processes", lambda: case.worker.table)

    @contextmanager
    def lose_binding(
        path: Path, *, initialize: bool, read_only: bool = False
    ) -> Iterator[sqlite3.Connection]:
        if not read_only:
            with transaction(path, initialize=False):
                with (
                    pytest.raises(sqlite3.OperationalError, match="database is locked"),
                    transaction(path, initialize=False, timeout=0),
                ):
                    pytest.fail("the writer is already held")
                with closing(sqlite3.connect(case.launch.db)) as db, db:
                    db.execute("UPDATE bindings SET state='ended' WHERE agent='lead'")
        with transaction(path, initialize=initialize, read_only=read_only) as db:
            yield db

    monkeypatch.setattr(attempt_shutdown, "transaction", lose_binding)
    assert cli.main(["spore", "close", case.receipt]) == 1
    assert "no fleet agent's session is calling" in capsys.readouterr().err
    with transaction(case.worker.directory, initialize=False, read_only=True) as db:
        assert attempt_shutdown.pending(db, SERVER_OWNER) == []


def test_idle_host_finds_its_close_and_keeps_exit_pending(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = case.worker.directory
    table = case.worker.table
    neighbor = {pid: Process(parent, STAMP, "fixture") for pid, parent in [(70, 1), (71, 70)]}
    table.update(neighbor)
    with case.registered() as ui, socket.socket(socket.AF_UNIX) as listener:
        now = 0.0

        def wait(
            child: object, *streams: socket.socket, timeout: float | None = None
        ) -> list[socket.socket]:
            nonlocal now
            if case.child.send_signal.called:
                assert timeout is None
                del table[SERVER]
                return []
            case.native.assert_not_called()
            assert timeout is not None and timeout > 0
            assert request_shutdown(directory, case.receipt) == "requested"
            assert request_shutdown(directory, case.receipt) == "requested"
            now += timeout
            return []

        def poll_child() -> int | None:
            if SERVER in table:
                return None
            case.child.returncode = 0
            return 0

        monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(host, "readable", wait)
        case.child.poll.side_effect = poll_child
        assert case.launch.serve(listener) == 0
        assert ui.recv(128) == b"drained\n"
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    assert request_shutdown(directory, case.receipt) == "accepted"
    assert {pin.pid for pin in attempt_exit.verify_exit(directory, case.receipt).remaining} == {
        SERVER_OWNER,
        TERMINAL_OWNER,
        TERMINAL,
    }
    for pid in (SERVER_OWNER, TERMINAL_OWNER, TERMINAL):
        del table[pid]
    assert request_shutdown(directory, case.receipt) == "exited"
    assert {pid: table[pid] for pid in neighbor} == neighbor


@pytest.mark.parametrize("server_exits", [False, True])
def test_lost_accept_commit_retries_the_same_drain(case: Case, server_exits: bool) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with transaction(directory, initialize=False) as db:
        db.execute("""
            CREATE TABLE acceptance_fault (
                receipt TEXT REFERENCES attempt_finishes(receipt) DEFERRABLE INITIALLY DEFERRED
            ) STRICT
        """)
        db.execute("""
            CREATE TRIGGER lose_accept AFTER UPDATE ON attempt_shutdowns BEGIN
                INSERT INTO acceptance_fault VALUES ('fixture-invalid-reference');
            END
        """)
    with case.registered() as ui:
        case.poll()
        case.child.send_signal.assert_called_once_with(signal.SIGHUP)
        assert request_shutdown(directory, case.receipt) == "requested"
        with transaction(directory, initialize=False) as db:
            assert db.execute("SELECT COUNT(*) FROM acceptance_fault").fetchone() == (0,)
            db.execute("DROP TRIGGER lose_accept")
        if server_exits:
            case.child.returncode = 0
            del case.worker.table[SERVER]
            with socket.socket(socket.AF_UNIX) as listener:
                assert case.launch.serve(listener) == 0
                assert ui.recv(128) == b"drained\n"
        else:
            case.poll()
            case.poll()
    case.native.assert_called_once()
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    assert request_shutdown(directory, case.receipt) == "accepted"


def test_shutdown_writer_contention_requires_a_new_native_observation(case: Case) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    native = case.native.side_effect
    with case.registered(), closing(sqlite3.connect(directory / "dispatch.sqlite3")) as reader:

        def observe(*args: object, **kwargs: object) -> JSON:
            reply: JSON = native(*args, **kwargs)
            if case.native.call_count == 1:
                reader.execute("BEGIN")
                assert reader.execute("SELECT 1 FROM attempt_shutdowns").fetchone() == (1,)
            return reply

        case.native.side_effect = observe
        case.poll()
        reader.rollback()
        assert request_shutdown(directory, case.receipt) == "requested"
        sid = case.worker.sid
        case.worker.move_handle_to(str(uuid4()))
        case.poll()
        assert request_shutdown(directory, case.receipt) == "requested"
        case.child.send_signal.assert_not_called()
        case.worker.move_handle_to(sid)
        case.poll()
    assert request_shutdown(directory, case.receipt) == "accepted"
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)


@pytest.mark.parametrize(
    "changed", ["terminal-exit", "different-pair", "thread", "disconnected", "transport"]
)
def test_uncertain_dispatch_pair_cannot_accept_close(case: Case, changed: str) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered() as ui:
        match changed:
            case "terminal-exit":
                del case.worker.table[TERMINAL]
            case "different-pair":
                case.worker.table[22] = Process(TERMINAL_OWNER, STAMP, "fixture")
                with transaction(directory, initialize=False) as db:
                    db.execute("UPDATE attempt_processes SET pid=22 WHERE pid=?", (TERMINAL,))
            case "thread":
                case.worker.move_handle_to(str(uuid4()))
            case "disconnected":
                ui.close()
            case "transport":
                case.transport.side_effect = None
                case.transport.return_value = False
            case _:
                pytest.fail(f"unknown test case {changed}")
        case.poll()
    assert request_shutdown(directory, case.receipt) == "requested"
    case.child.send_signal.assert_not_called()
    if changed == "terminal-exit":
        assert {p.pid for p in attempt_exit.verify_exit(directory, case.receipt).remaining} == {
            SERVER_OWNER,
            SERVER,
            TERMINAL_OWNER,
        }


def test_terminal_outside_saved_root_cannot_register(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = case.worker.table
    table[30] = Process(1, STAMP, "fixture")
    table[31] = Process(30, STAMP, "fixture")
    monkeypatch.setattr(host, "peer_pid", lambda _: 30)
    case.transport.side_effect = None
    case.transport.return_value = True
    ui, peer = socket.socketpair()
    with ui, peer, pytest.raises(ValueError, match="do not match both dispatch roots"):
        case.launch.register(peer, 31)
    monkeypatch.setattr(host, "peer_pid", lambda _: TERMINAL_OWNER)
    with case.registered():
        assert request_shutdown(case.worker.directory, case.receipt) == "requested"
        case.poll()
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)


@pytest.mark.parametrize("problem", ["busy", "missing-root", "reused-root", "unsafe-store"])
def test_uncertain_dispatch_does_not_fall_back_to_valid_named_binding(
    case: Case, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    directory = case.worker.directory
    with closing(sqlite3.connect(case.launch.db)) as db, db:
        db.execute(
            "INSERT INTO bindings(agent,harness,state,session_id,app_server_pid,app_server_socket,"
            "tmux_target) VALUES ('worker','codex','live',?,?,?,?)",
            (case.worker.sid, SERVER, str(case.launch.endpoint), "fixture"),
        )
    monkeypatch.setattr(host, "pane_root", lambda *_: 1)
    with closing(sqlite3.connect(directory / NAME)) as locker:
        if problem == "busy":
            locker.execute("BEGIN EXCLUSIVE")
        elif problem == "missing-root":
            with locker:
                locker.execute("DELETE FROM attempt_roots WHERE pid=?", (TERMINAL_OWNER,))
        elif problem == "reused-root":
            with locker:
                locker.execute(
                    "UPDATE attempt_roots SET started_at=started_at+1 WHERE pid=?",
                    (TERMINAL_OWNER,),
                )
        else:
            (directory / NAME).chmod(0o666)
        caller, peer = socket.socketpair()
        with caller, peer, pytest.raises((ValueError, sqlite3.OperationalError)):
            case.launch.register(peer, TERMINAL)
    assert case.launch.terminal is None
    if problem == "busy":
        with case.registered():
            assert case.launch.dispatched


def test_native_tool_cannot_close_a_dispatched_pair(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host, "caller", lambda *_: pytest.fail("looked up a named caller"))
    with (
        case.registered(),
        socket.socket(socket.AF_UNIX) as conn,
        pytest.raises(ValueError, match="close from stored finish receipts"),
    ):
        case.launch.request(conn, case.worker.sid)
    case.child.send_signal.assert_not_called()


def test_replaced_dispatch_store_cannot_authorize_close(case: Case) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered():
        replacement = directory / "replacement"
        shutil.copy2(directory / NAME, replacement)
        replacement.replace(directory / NAME)
        case.poll()
    case.child.send_signal.assert_not_called()
    assert request_shutdown(directory, case.receipt) == "requested"


@pytest.mark.parametrize(
    "changes_during", ["transport", "processes", "final-native", "receipt-reread", "deadline"]
)
def test_close_requires_fresh_observations_and_a_pending_request(
    case: Case, monkeypatch: pytest.MonkeyPatch, changes_during: str
) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered():
        if changes_during in ("transport", "processes"):

            def change_thread(*_: object, **__: object) -> dict[int, Process]:
                case.worker.move_handle_to(str(uuid4()))
                return dict(case.worker.table)

            if changes_during == "processes":
                monkeypatch.setattr(host, "processes", change_thread)
            else:
                case.transport.side_effect = lambda *a, **k: bool(change_thread(*a, **k))
        else:
            native = case.native.side_effect
            now = 0.0

            def change_after_native(*args: object, **kwargs: object) -> JSON:
                nonlocal now
                observed: JSON = native(*args, **kwargs)
                if changes_during == "final-native":
                    del case.worker.table[TERMINAL]
                elif changes_during == "receipt-reread":
                    with transaction(directory, initialize=False) as db:
                        db.execute(
                            "UPDATE attempt_shutdowns SET accepted=1 WHERE finish_receipt=?",
                            (case.receipt,),
                        )
                else:
                    now = host.SHUTDOWN_BUDGET
                return observed

            monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: now))
            case.native.side_effect = change_after_native
        case.poll()
    case.child.send_signal.assert_not_called()
    expected = "accepted" if changes_during == "receipt-reread" else "requested"
    assert request_shutdown(directory, case.receipt) == expected


def test_signal_error_leaves_close_pending_and_retryable(case: Case) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered():
        case.child.send_signal.side_effect = OSError("fixture signal failure")
        case.poll()
        assert request_shutdown(directory, case.receipt) == "requested"
        assert not case.launch.closing
        case.child.send_signal.side_effect = None
        case.poll()
    assert request_shutdown(directory, case.receipt) == "accepted"
    assert case.child.send_signal.call_count == 2


def test_child_reaped_by_send_signal_does_not_ack_or_close_terminal(case: Case) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered() as ui, socket.socket(socket.AF_UNIX) as listener:

        def reap(_sig: int) -> None:
            case.child.returncode = 0
            del case.worker.table[SERVER]

        case.child.send_signal.side_effect = reap
        assert case.launch.serve(listener) == 0
        assert ui.recv(128) == b""
    assert request_shutdown(directory, case.receipt) == "requested"
    assert {pin.pid for pin in attempt_exit.verify_exit(directory, case.receipt).remaining} == {
        SERVER_OWNER,
        TERMINAL_OWNER,
        TERMINAL,
    }


def test_disconnected_pair_is_cleared_even_without_a_receipt(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    with case.registered() as ui, socket.socket(socket.AF_UNIX) as listener:
        terminal = case.launch.terminal
        assert terminal is not None
        stream = terminal.stream

        def wait(
            child: object, *streams: socket.socket, timeout: float | None = None
        ) -> list[socket.socket]:
            if timeout is not None:
                assert streams == (listener, stream)
                ui.close()
                return [stream]
            assert streams == (listener,)
            case.child.returncode = 0
            return []

        monkeypatch.setattr(host, "readable", wait)
        assert case.launch.serve(listener) == 0
        assert terminal.stream.fileno() == -1
        assert case.launch.terminal is None
    case.native.assert_not_called()


@pytest.mark.parametrize(
    ("code", "budget", "error", "reason"),
    [
        ("import json; print(json.dumps({'body': 'x' * 40}))", 2.0, ValueError, "is too large"),
        ("import time; time.sleep(5)", 0.2, TimeoutError, "timed out"),
    ],
)
def test_native_report_refuses_oversize_or_timeout(
    monkeypatch: pytest.MonkeyPatch, code: str, budget: float, error: type[Exception], reason: str
) -> None:
    monkeypatch.setattr(codex_dispatch, "REPORT_LIMIT", 32)
    deadline = time.monotonic() + budget
    with pytest.raises(error, match=reason):
        codex_dispatch.read_report(
            (sys.executable, "-I", "-c", code), {}, lambda: host.time_left(deadline)
        )
