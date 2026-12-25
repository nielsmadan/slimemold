import json
import signal
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold import antigravity_exit_hook
from slimemold.cli import main
from slimemold.clock_io import snapshot
from slimemold.cycle_record import Asked
from slimemold.cycle_shutdown import seen
from slimemold.self_exit import Process, antigravity_request_dir, request_exit

NOW = datetime(2026, 1, 1, tzinfo=UTC)
AGY_TABLE = {
    1: Process(0, NOW, "init"),
    2: Process(1, NOW, "/opt/bin/agy"),
    3: Process(2, NOW, "/bin/zsh"),
    4: Process(3, NOW, "slimemold"),
}
HOOK_TABLE = {
    1: Process(0, NOW, "init"),
    2: Process(1, NOW, "/opt/bin/agy"),
    5: Process(2, NOW, "python3"),
}


def make_binding_db(path: Path, pid: int = 2, sid: str = "conv-1", stamp: datetime = NOW) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE meta (key,value)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '4')")
        conn.execute(
            "CREATE TABLE bindings (agent,harness,session_id,pid,app_server_pid,process_started_at,state)"
        )
        conn.execute(
            "INSERT INTO bindings VALUES (?,?,?,?,?,?,?)",
            ("lead", "antigravity", sid, pid, None, stamp.isoformat(), "live"),
        )
    return path


def test_antigravity_exit_refuses_in_terminal_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "slimemold.self_exit.processes",
        lambda: (_ for _ in ()).throw(PermissionError(1, "Operation not permitted", "/bin/ps")),
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["exit"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "terminal sandbox" in captured.err


def test_antigravity_exit_writes_request_and_honors_once_at_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    make_binding_db(tmp_path / "state/bellhop/bellhop.sqlite")
    monkeypatch.setattr("slimemold.self_exit.processes", lambda: AGY_TABLE)
    monkeypatch.setattr("slimemold.self_exit.os.getpid", lambda: 4)
    monkeypatch.setattr("slimemold.self_exit.time.time", lambda: 1000.0)

    out = request_exit(env)
    assert out.startswith("slimemold exit: requested ")
    receipt = out.removeprefix("slimemold exit: requested ")
    assert len(receipt) == 32

    req_file = antigravity_request_dir(env) / "conv-1.json"
    assert req_file.is_file()
    assert (req_file.lstat().st_mode & 0o777) == 0o600

    stop_event = {
        "hookEventName": "Stop",
        "conversationId": "conv-1",
        "rootConversationId": "conv-1",
    }
    assert (
        antigravity_exit_hook.handle_event(stop_event, env=env, pid=5, table=HOOK_TABLE, now=1050.0)
        == 2
    )
    assert not req_file.exists()
    # Second Stop in the same session does not fire again.
    assert (
        antigravity_exit_hook.handle_event(stop_event, env=env, pid=5, table=HOOK_TABLE, now=1051.0)
        is None
    )


def _request_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], Path]:
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    make_binding_db(tmp_path / "state/bellhop/bellhop.sqlite")
    monkeypatch.setattr("slimemold.self_exit.processes", lambda: AGY_TABLE)
    monkeypatch.setattr("slimemold.self_exit.os.getpid", lambda: 4)
    monkeypatch.setattr("slimemold.self_exit.time.time", lambda: 1000.0)
    request_exit(env)
    return env, antigravity_request_dir(env) / "conv-1.json"


def test_stop_ignores_other_conversation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    event = {
        "hookEventName": "Stop",
        "conversationId": "conv-other",
        "rootConversationId": "conv-other",
    }
    assert (
        antigravity_exit_hook.handle_event(event, env=env, pid=5, table=HOOK_TABLE, now=1010.0)
        is None
    )
    assert req_file.exists()


def test_stop_ignores_subagent_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    event = {
        "hookEventName": "Stop",
        "conversationId": "conv-1",
        "rootConversationId": "root-parent",
    }
    assert (
        antigravity_exit_hook.handle_event(event, env=env, pid=5, table=HOOK_TABLE, now=1010.0)
        is None
    )
    assert req_file.exists()


def test_stop_ignores_reused_pid_with_different_start_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    reused_table = {
        **HOOK_TABLE,
        2: Process(1, NOW + timedelta(seconds=10), "/opt/bin/agy"),
    }
    event = {"hookEventName": "Stop", "conversationId": "conv-1", "rootConversationId": "conv-1"}
    assert (
        antigravity_exit_hook.handle_event(event, env=env, pid=5, table=reused_table, now=1010.0)
        is None
    )
    assert req_file.exists()


def test_stop_ignores_expired_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    event = {"hookEventName": "Stop", "conversationId": "conv-1", "rootConversationId": "conv-1"}
    assert (
        antigravity_exit_hook.handle_event(event, env=env, pid=5, table=HOOK_TABLE, now=1120.0)
        is None
    )
    assert req_file.exists()


@pytest.mark.parametrize("cancel_event", ["PreInvocation", "UserPromptSubmit"])
def test_new_input_cancels_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_event: str
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    prompt_event = {"hookEventName": cancel_event, "conversationId": "conv-1"}
    assert (
        antigravity_exit_hook.handle_event(
            prompt_event, env=env, pid=5, table=HOOK_TABLE, now=1010.0
        )
        is None
    )
    assert not req_file.exists()

    stop_event = {"hookEventName": "Stop", "conversationId": "conv-1"}
    assert (
        antigravity_exit_hook.handle_event(stop_event, env=env, pid=5, table=HOOK_TABLE, now=1011.0)
        is None
    )


@pytest.mark.parametrize(
    "corrupt",
    [
        "{not json",
        json.dumps(
            {
                "version": 2,
                "session": "conv-1",
                "pid": 2,
                "process_started_at": NOW.isoformat(),
                "receipt": "0" * 32,
                "expires_at": 1120.0,
            }
        ),
        json.dumps(
            {
                "version": 1,
                "session": "conv-1",
                "pid": True,
                "process_started_at": NOW.isoformat(),
                "receipt": "0" * 32,
                "expires_at": 1120.0,
            }
        ),
        json.dumps(
            {
                "version": 1,
                "session": "conv-1",
                "pid": 2,
                "process_started_at": "bad",
                "receipt": "0" * 32,
                "expires_at": 1120.0,
            }
        ),
        json.dumps(
            {
                "version": 1,
                "session": "conv-1",
                "pid": 2,
                "process_started_at": NOW.isoformat(),
                "receipt": "bad",
                "expires_at": 1120.0,
            }
        ),
        json.dumps(
            {
                "version": 1,
                "session": "conv-1",
                "pid": 2,
                "process_started_at": NOW.isoformat(),
                "receipt": "0" * 32,
                "expires_at": float("nan"),
            }
        ),
    ],
)
def test_stop_ignores_damaged_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt: str
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    req_file.write_text(corrupt, encoding="utf-8")
    stop_event = {"hookEventName": "Stop", "conversationId": "conv-1"}
    assert (
        antigravity_exit_hook.handle_event(stop_event, env=env, pid=5, table=HOOK_TABLE, now=1010.0)
        is None
    )


def test_hook_main_signals_and_stays_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env, _ = _request_setup(tmp_path, monkeypatch)
    killed: list[tuple[int, int]] = []
    monkeypatch.setenv("HOME", env["HOME"])
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    monkeypatch.setattr("slimemold.antigravity_exit_hook.processes", lambda: HOOK_TABLE)
    monkeypatch.setattr("slimemold.antigravity_exit_hook.os.getpid", lambda: 5)
    monkeypatch.setattr("slimemold.antigravity_exit_hook.time.time", lambda: 1050.0)
    monkeypatch.setattr(
        "slimemold.antigravity_exit_hook.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )
    payload = json.dumps({"hookEventName": "Stop", "conversationId": "conv-1"}).encode("utf-8")
    monkeypatch.setattr(
        "slimemold.antigravity_exit_hook.sys.stdin", SimpleNamespace(buffer=BytesIO(payload))
    )

    antigravity_exit_hook.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert killed == [(2, signal.SIGTERM)]


def test_hook_main_ignores_other_events_silently(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "slimemold.antigravity_exit_hook.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )
    payload = json.dumps({"hookEventName": "SessionStart", "conversationId": "conv-1"}).encode(
        "utf-8"
    )
    monkeypatch.setattr(
        "slimemold.antigravity_exit_hook.sys.stdin", SimpleNamespace(buffer=BytesIO(payload))
    )
    antigravity_exit_hook.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert killed == []


def test_hook_main_ignores_ps_failure_silently(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "slimemold.antigravity_exit_hook.processes",
        lambda: (_ for _ in ()).throw(subprocess.SubprocessError("ps failed")),
    )
    payload = json.dumps({"hookEventName": "Stop", "conversationId": "conv-1"}).encode("utf-8")
    monkeypatch.setattr(
        "slimemold.antigravity_exit_hook.sys.stdin", SimpleNamespace(buffer=BytesIO(payload))
    )
    antigravity_exit_hook.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_exit_after_clear_honors_current_conversation_and_ignores_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    db = make_binding_db(tmp_path / "state/bellhop/bellhop.sqlite", sid="conv-1")
    monkeypatch.setattr("slimemold.self_exit.processes", lambda: AGY_TABLE)
    monkeypatch.setattr("slimemold.self_exit.os.getpid", lambda: 4)
    monkeypatch.setattr("slimemold.self_exit.time.time", lambda: 1000.0)
    request_exit(env)

    # /clear switches the live binding to conv-2 on the same agy process.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE bindings SET session_id='conv-2' WHERE agent='lead'")

    # A Stop for conv-2 must not honor the stale conv-1 request.
    stop_conv2 = {
        "hookEventName": "Stop",
        "conversationId": "conv-2",
        "rootConversationId": "conv-2",
    }
    assert (
        antigravity_exit_hook.handle_event(stop_conv2, env=env, pid=5, table=HOOK_TABLE, now=1010.0)
        is None
    )
    assert (antigravity_request_dir(env) / "conv-1.json").exists()

    # Requesting exit in conv-2 honors conv-2's Stop.
    request_exit(env)
    assert (
        antigravity_exit_hook.handle_event(stop_conv2, env=env, pid=5, table=HOOK_TABLE, now=1020.0)
        == 2
    )
    assert not (antigravity_request_dir(env) / "conv-2.json").exists()


def test_session_gone_decided_by_process_and_start_time() -> None:
    asked = Asked("lead", "conv-1", "antigravity", 2, NOW.isoformat())
    assert seen(asked, HOOK_TABLE) == "running"
    assert seen(asked, {1: Process(0, NOW, "init")}) == "ended"
    assert (
        seen(asked, {**HOOK_TABLE, 2: Process(1, NOW + timedelta(seconds=5), "/opt/bin/agy")})
        == "ended"
    )

    live_agents = {
        "agents": [
            {
                "agent": "lead",
                "configured": True,
                "harness": "antigravity",
                "binding": {"session_id": "conv-2", "state": "live", "cause": None},
            }
        ]
    }
    both_listed = {
        "sessions": [
            {"session_id": "conv-1", "agent": "lead", "harness": "antigravity", "reachable": True},
            {"session_id": "conv-2", "agent": "lead", "harness": "antigravity", "reachable": True},
        ]
    }
    snap = snapshot("lead", live_agents, both_listed)
    assert snap.live == "conv-2"
    assert snap.seen == frozenset({"conv-1", "conv-2"})

    exited_agents = {
        "agents": [
            {
                "agent": "lead",
                "configured": True,
                "harness": "antigravity",
                "binding": {"session_id": "conv-2", "state": "failed", "detail": "process exited"},
            }
        ]
    }
    assert snapshot("lead", exited_agents, {"sessions": []}).live is None
    assert snapshot("lead", exited_agents, {"sessions": []}).blocked is None
