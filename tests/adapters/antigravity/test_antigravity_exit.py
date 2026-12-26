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

from slimemold.adapters.antigravity import antigravity_exit_hook
from slimemold.cli import main
from slimemold.fleet_cycle.cycle_record import Asked
from slimemold.fleet_cycle.cycle_shutdown import seen
from slimemold.runtime.self_exit import Process, antigravity_request_dir, request_exit
from slimemold.scheduler.clock_io import snapshot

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


@pytest.fixture(autouse=True)
def forbid_unexpected_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_kill(pid: int, sig: int) -> None:
        pytest.fail(f"unexpected signal {sig} to PID {pid}")

    monkeypatch.setattr("slimemold.adapters.antigravity.antigravity_exit_hook.os.kill", fail_kill)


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


def _stop_event(
    conversation: str = "conv-1",
    *,
    root: str | None = None,
    reason: str = "NO_TOOL_CALL",
    fully_idle: bool = True,
    last_user_input: str = "exit now",
) -> dict[str, object]:
    return {
        "hookEventName": "Stop",
        "conversationId": conversation,
        "rootConversationId": root or conversation,
        "terminationReason": reason,
        "fullyIdle": fully_idle,
        "lastUserInput": last_user_input,
    }


def _pre_invocation(
    conversation: str = "conv-1",
    *,
    invocation_num: int = 1,
    last_user_input: str = "exit now",
) -> dict[str, object]:
    return {
        "hookEventName": "PreInvocation",
        "conversationId": conversation,
        "rootConversationId": conversation,
        "invocationNum": invocation_num,
        "lastUserInput": last_user_input,
    }


def test_antigravity_exit_refuses_in_terminal_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "slimemold.runtime.self_exit.processes",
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
    monkeypatch.setattr("slimemold.runtime.self_exit.processes", lambda: AGY_TABLE)
    monkeypatch.setattr("slimemold.runtime.self_exit.os.getpid", lambda: 4)
    monkeypatch.setattr("slimemold.runtime.self_exit.time.time", lambda: 1000.0)

    out = request_exit(env)
    assert out.startswith("slimemold exit: requested ")
    receipt = out.removeprefix("slimemold exit: requested ")
    assert len(receipt) == 32

    req_file = antigravity_request_dir(env) / "conv-1.json"
    assert req_file.is_file()
    assert (req_file.lstat().st_mode & 0o777) == 0o600
    assert "exit now" not in req_file.read_text(encoding="utf-8")

    # Post-request model call (PreInvocation invocationNum=1) keeps the request and records digest.
    assert (
        antigravity_exit_hook.handle_event(
            _pre_invocation(), env=env, pid=5, table=HOOK_TABLE, now=1010.0
        )
        is None
    )
    assert req_file.exists()
    assert json.loads(req_file.read_text(encoding="utf-8"))["input_digest"] is not None

    stop_event = _stop_event()
    assert antigravity_exit_hook.handle_event(
        stop_event, env=env, pid=5, table=HOOK_TABLE, now=1050.0
    ) == ("conv-1", 2, receipt)
    assert req_file.exists()
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes", lambda: HOOK_TABLE
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.time.sleep", lambda _: None
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )
    assert antigravity_exit_hook.wait_and_signal(
        "conv-1",
        2,
        receipt,
        env=env,
        now=lambda: 1051.0,
    )
    assert killed == [(2, signal.SIGTERM)]
    assert not req_file.exists()
    assert (
        antigravity_exit_hook.handle_event(stop_event, env=env, pid=5, table=HOOK_TABLE, now=1051.0)
        is None
    )


def _request_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], Path]:
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    make_binding_db(tmp_path / "state/bellhop/bellhop.sqlite")
    monkeypatch.setattr("slimemold.runtime.self_exit.processes", lambda: AGY_TABLE)
    monkeypatch.setattr("slimemold.runtime.self_exit.os.getpid", lambda: 4)
    monkeypatch.setattr("slimemold.runtime.self_exit.time.time", lambda: 1000.0)
    request_exit(env)
    return env, antigravity_request_dir(env) / "conv-1.json"


def _receipt(req_file: Path) -> str:
    return str(json.loads(req_file.read_text(encoding="utf-8"))["receipt"])


def test_stop_ignores_other_conversation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    event = _stop_event("conv-other")
    assert (
        antigravity_exit_hook.handle_event(event, env=env, pid=5, table=HOOK_TABLE, now=1010.0)
        is None
    )
    assert req_file.exists()


def test_stop_ignores_subagent_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    event = _stop_event("conv-1", root="root-parent")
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
    event = _stop_event()
    assert (
        antigravity_exit_hook.handle_event(event, env=env, pid=5, table=reused_table, now=1010.0)
        is None
    )
    assert req_file.exists()


def test_stop_ignores_expired_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    event = _stop_event()
    assert (
        antigravity_exit_hook.handle_event(event, env=env, pid=5, table=HOOK_TABLE, now=1120.0)
        is None
    )
    assert req_file.exists()


@pytest.mark.parametrize(
    "bad_stop",
    [
        _stop_event(reason="USER_CANCELED"),
        _stop_event(reason="ERROR"),
        _stop_event(fully_idle=False),
    ],
)
def test_stop_requires_normal_idle_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_stop: dict[str, object]
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    assert (
        antigravity_exit_hook.handle_event(bad_stop, env=env, pid=5, table=HOOK_TABLE, now=1010.0)
        is None
    )
    assert req_file.exists()


@pytest.mark.parametrize(
    "canceller",
    [
        {"hookEventName": "PreToolUse", "conversationId": "conv-1", "toolName": "Bash"},
        {"hookEventName": "UserPromptSubmit", "conversationId": "conv-1"},
        _pre_invocation(invocation_num=0, last_user_input="exit now"),
        _pre_invocation(invocation_num=1, last_user_input="do something else"),
    ],
)
def test_new_input_or_tool_call_cancels_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, canceller: dict[str, object]
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    assert (
        antigravity_exit_hook.handle_event(
            _pre_invocation(), env=env, pid=5, table=HOOK_TABLE, now=1005.0
        )
        is None
    )
    assert req_file.exists()

    assert (
        antigravity_exit_hook.handle_event(canceller, env=env, pid=5, table=HOOK_TABLE, now=1010.0)
        is None
    )
    assert not req_file.exists()

    assert (
        antigravity_exit_hook.handle_event(
            _stop_event(), env=env, pid=5, table=HOOK_TABLE, now=1011.0
        )
        is None
    )


def test_stop_with_changed_input_cancels_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    antigravity_exit_hook.handle_event(
        _pre_invocation(), env=env, pid=5, table=HOOK_TABLE, now=1005.0
    )
    assert (
        antigravity_exit_hook.handle_event(
            _stop_event(last_user_input="changed"),
            env=env,
            pid=5,
            table=HOOK_TABLE,
            now=1010.0,
        )
        is None
    )
    assert not req_file.exists()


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
        json.dumps(
            {
                "version": 1,
                "session": "conv-1",
                "pid": 2,
                "process_started_at": NOW.isoformat(),
                "receipt": "0" * 32,
                "expires_at": 1120.0,
                "input_digest": "short",
            }
        ),
    ],
)
def test_stop_ignores_damaged_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt: str
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    req_file.write_text(corrupt, encoding="utf-8")
    assert (
        antigravity_exit_hook.handle_event(
            _stop_event(), env=env, pid=5, table=HOOK_TABLE, now=1010.0
        )
        is None
    )


def test_hook_main_spawns_waiter_and_stays_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    receipt = _receipt(req_file)
    spawned: list[tuple[str, int, str]] = []
    monkeypatch.setenv("HOME", env["HOME"])
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes", lambda: HOOK_TABLE
    )
    monkeypatch.setattr("slimemold.adapters.antigravity.antigravity_exit_hook.os.getpid", lambda: 5)
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.time.time", lambda: 1050.0
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.spawn_waiter",
        lambda conv, pid, rec, _env: spawned.append((conv, pid, rec)),
    )
    payload = json.dumps(_stop_event()).encode("utf-8")
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.sys.stdin",
        SimpleNamespace(buffer=BytesIO(payload)),
    )

    antigravity_exit_hook.main([])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert spawned == [("conv-1", 2, receipt)]


def test_waiter_cancels_when_new_turn_arrives_during_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    receipt = _receipt(req_file)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )

    def cancel_during_sleep(_: float) -> None:
        antigravity_exit_hook.handle_event(
            _pre_invocation(invocation_num=0),
            env=env,
            pid=5,
            table=HOOK_TABLE,
            now=1010.5,
        )

    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes", lambda: HOOK_TABLE
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.time.sleep", cancel_during_sleep
    )
    assert not antigravity_exit_hook.wait_and_signal(
        "conv-1",
        2,
        receipt,
        env=env,
        now=lambda: 1011.0,
    )
    assert not req_file.exists()
    assert killed == []


def test_waiter_ignores_newer_request_with_different_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    old_receipt = _receipt(req_file)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )

    def re_request_during_sleep(_: float) -> None:
        antigravity_exit_hook.handle_event(
            _pre_invocation(invocation_num=0), env=env, pid=5, table=HOOK_TABLE, now=1010.2
        )
        request_exit(env)

    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes", lambda: HOOK_TABLE
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.time.sleep", re_request_during_sleep
    )
    assert not antigravity_exit_hook.wait_and_signal(
        "conv-1",
        2,
        old_receipt,
        env=env,
        now=lambda: 1011.0,
    )
    assert req_file.exists()
    assert _receipt(req_file) != old_receipt
    assert killed == []


def test_waiter_rechecks_process_start_time_and_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    receipt = _receipt(req_file)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )
    reused = {**HOOK_TABLE, 2: Process(1, NOW + timedelta(seconds=10), "/opt/bin/agy")}
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes", lambda: reused
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.time.sleep", lambda _: None
    )
    assert not antigravity_exit_hook.wait_and_signal(
        "conv-1",
        2,
        receipt,
        env=env,
        now=lambda: 1011.0,
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes", lambda: HOOK_TABLE
    )
    assert not antigravity_exit_hook.wait_and_signal(
        "conv-1",
        2,
        receipt,
        env=env,
        now=lambda: 1121.0,
    )
    assert req_file.exists()
    assert antigravity_exit_hook.wait_and_signal(
        "conv-1",
        2,
        receipt,
        env=env,
        now=lambda: 1011.0,
    )
    assert killed == [(2, signal.SIGTERM)]


def test_stop_ignores_world_readable_request_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, req_file = _request_setup(tmp_path, monkeypatch)
    receipt = _receipt(req_file)
    req_file.chmod(0o644)
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes", lambda: HOOK_TABLE
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.time.sleep", lambda _: None
    )
    assert (
        antigravity_exit_hook.handle_event(
            _stop_event(), env=env, pid=5, table=HOOK_TABLE, now=1010.0
        )
        is None
    )
    assert not antigravity_exit_hook.wait_and_signal(
        "conv-1",
        2,
        receipt,
        env=env,
        now=lambda: 1010.0,
    )


def test_hook_main_ignores_other_events_silently(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )
    payload = json.dumps({"hookEventName": "SessionStart", "conversationId": "conv-1"}).encode(
        "utf-8"
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.sys.stdin",
        SimpleNamespace(buffer=BytesIO(payload)),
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
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes",
        lambda: (_ for _ in ()).throw(subprocess.SubprocessError("ps failed")),
    )
    payload = json.dumps(_stop_event()).encode("utf-8")
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.sys.stdin",
        SimpleNamespace(buffer=BytesIO(payload)),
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
    monkeypatch.setattr("slimemold.runtime.self_exit.processes", lambda: AGY_TABLE)
    monkeypatch.setattr("slimemold.runtime.self_exit.os.getpid", lambda: 4)
    monkeypatch.setattr("slimemold.runtime.self_exit.time.time", lambda: 1000.0)
    request_exit(env)

    # /clear switches the live binding to conv-2 on the same agy process.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE bindings SET session_id='conv-2' WHERE agent='lead'")

    stop_conv2 = _stop_event("conv-2")
    assert (
        antigravity_exit_hook.handle_event(stop_conv2, env=env, pid=5, table=HOOK_TABLE, now=1010.0)
        is None
    )
    assert (antigravity_request_dir(env) / "conv-1.json").exists()

    receipt2 = request_exit(env).removeprefix("slimemold exit: requested ")
    antigravity_exit_hook.handle_event(
        _pre_invocation("conv-2"), env=env, pid=5, table=HOOK_TABLE, now=1015.0
    )
    assert antigravity_exit_hook.handle_event(
        stop_conv2, env=env, pid=5, table=HOOK_TABLE, now=1020.0
    ) == ("conv-2", 2, receipt2)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.processes", lambda: HOOK_TABLE
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.time.sleep", lambda _: None
    )
    monkeypatch.setattr(
        "slimemold.adapters.antigravity.antigravity_exit_hook.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )
    assert antigravity_exit_hook.wait_and_signal(
        "conv-2",
        2,
        receipt2,
        env=env,
        now=lambda: 1021.0,
    )
    assert killed == [(2, signal.SIGTERM)]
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
