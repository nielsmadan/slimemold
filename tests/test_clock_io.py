import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.clock_io import (
    CLOCK,
    HISTORY_LIMIT,
    JSON,
    START_PROMPT,
    DeliveryFailed,
    ServiceError,
    Services,
    child_environment,
    launch_cause,
    notice,
    request,
    snapshot,
)
from slimemold.codex_exit import server_gone
from slimemold.journal import Intent
from slimemold.schedule import Cron, Job, Slot
from slimemold.self_exit import Process

SLOT = Slot(Job("test", "restart", Cron.parse("30 10 * * *")), 12345678)
MSG = "cb_0123456789ab"


def listing(binding: JSON | None, harness: str = "pi") -> JSON:
    return {
        "agents": [{"agent": "test", "configured": True, "harness": harness, "binding": binding}]
    }


def test_live_view_needs_both_session_id_and_reachable_route() -> None:
    bound = listing({"state": "live", "session_id": "old", "cause": "manual"})
    own = {"agent": "test", "session_id": "old", "reachable": True}
    actual = snapshot("test", bound, {"sessions": [own]})
    assert (actual.live, actual.cause, actual.seen) == ("old", "manual", frozenset({"old"}))
    assert snapshot("test", bound, {"sessions": [{**own, "reachable": False}]}).blocked
    assert snapshot("test", listing(None), {"sessions": [own]}).blocked
    with pytest.raises(ValueError, match="not configured"):
        snapshot("other", bound, {"sessions": []})
    with pytest.raises(ValueError, match="session"):
        snapshot("test", bound, {"sessions": {}})


@pytest.mark.parametrize(
    ("harness", "detail", "gone", "blocked", "retryable"),
    [
        ("pi", "process exited", False, False, False),
        (
            "pi",
            "start failed: the agent's tmux pane closed before it was ready",
            False,
            False,
            True,
        ),
        ("pi", "start failed: stopped at a login screen", False, True, False),
        ("codex", "app server exited", False, True, False),
        ("codex", "app server exited", True, False, False),
        ("codex", "thread no longer listed", False, True, False),
        ("codex", "thread no longer listed", True, False, False),
    ],
)
def test_failed_pane_outcomes(
    harness: str, detail: str, gone: bool, blocked: bool, retryable: bool
) -> None:
    view = snapshot(
        "test",
        listing({"state": "failed", "session_id": "old", "detail": detail}, harness),
        {"sessions": []},
        lambda _: gone,
    )
    assert (bool(view.blocked), view.failed_before_ready) == (blocked, retryable)


@pytest.mark.parametrize(
    ("configured", "detail", "gone", "blocked"),
    [
        ("claude", "app server exited", True, False),
        ("claude", "app server exited", False, True),
        ("pi", "thread no longer listed", True, False),
        ("pi", "thread no longer listed", False, True),
        ("codex", "process exited", False, False),
    ],
)
def test_an_exit_is_judged_by_the_session_that_ended_after_a_harness_change(
    configured: str, detail: str, gone: bool, blocked: bool
) -> None:
    view = snapshot(
        "test",
        listing({"state": "failed", "session_id": "old", "detail": detail}, configured),
        {"sessions": []},
        lambda _: gone,
    )
    assert bool(view.blocked) == blocked
    if not blocked:
        assert view.codex == (detail != "process exited")


@pytest.mark.parametrize(
    ("configured", "running", "codex"),
    [("claude", "codex", True), ("codex", "claude", False), ("codex", "codex", True)],
)
def test_a_live_session_keeps_its_own_harness_after_a_change(
    configured: str, running: str, codex: bool
) -> None:
    own = {"agent": "test", "session_id": "old", "reachable": True, "harness": running}
    view = snapshot(
        "test", listing({"state": "live", "session_id": "old"}, configured), {"sessions": [own]}
    )
    assert (view.live, view.codex) == ("old", codex)


def test_codex_probe_needs_matching_server_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path)}
    d = tmp_path / "bellhop"
    d.mkdir()
    p = d / "bellhop.sqlite"
    assert not server_gone(env, "test", "old") and not p.exists()
    conn = sqlite3.connect(p)
    conn.executescript(
        "CREATE TABLE meta (key,value);INSERT INTO meta VALUES('schema_version','3');CREATE TABLE bindings (app_server_pid,agent,session_id,harness,state,detail,tmux_target,process_started_at,app_server_socket); INSERT INTO bindings VALUES(6789,'test','old','codex','failed','thread no longer listed','-S /test/tmux test:%1',NULL,NULL);"
    )
    conn.close()

    def gone(pid: int, sig: int) -> None:
        assert (pid, sig) == (6789, 0)
        raise ProcessLookupError

    with monkeypatch.context() as m:
        m.setattr(os, "kill", gone)
        m.setattr("slimemold.codex_exit.pane_root", lambda *_: 44)
        assert not server_gone(env, "test", "old")
        m.setattr("slimemold.codex_exit.pane_root", lambda *_: None)
        assert server_gone(env, "test", "old")
        assert not server_gone(env, "test", "different")
    monkeypatch.setattr(os, "kill", lambda *_: None)
    assert not server_gone(env, "test", "old")


def test_a_codex_server_whose_process_id_another_process_now_holds_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path)}
    (tmp_path / "bellhop").mkdir()
    conn = sqlite3.connect(tmp_path / "bellhop/bellhop.sqlite")
    conn.executescript(
        "CREATE TABLE meta (key,value);INSERT INTO meta VALUES('schema_version','3');CREATE TABLE bindings (app_server_pid,agent,session_id,harness,state,detail,tmux_target,process_started_at,app_server_socket); INSERT INTO bindings VALUES(6789,'test','old','codex','failed','app server exited','-S /test/tmux test:%1','2027-01-15T07:00:00+00:00',NULL); INSERT INTO bindings VALUES(6789,'test','bare','codex','failed','app server exited','-S /test/tmux test:%1',NULL,NULL);"
    )
    conn.close()
    began = datetime(2027, 1, 15, 7, tzinfo=UTC)
    table = {6789: Process(1, began, "codex")}
    monkeypatch.setattr(os, "kill", lambda *_: None)
    monkeypatch.setattr("slimemold.codex_exit.pane_root", lambda *_: None)
    monkeypatch.setattr("slimemold.codex_exit.processes", lambda: table)
    assert not server_gone(env, "test", "old")
    table[6789] = Process(1, began.replace(hour=9), "mdworker")
    assert server_gone(env, "test", "old")
    assert not server_gone(env, "test", "bare")
    del table[6789]
    assert not server_gone(env, "test", "old")


def test_partial_inventory_is_not_proof_of_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    incomplete = {
        "sessions": [],
        "warnings": ["skipped an unrecognized hooklinesinker record: ..."],
    }
    with pytest.raises(ServiceError, match="complete bellhop inventory"):
        snapshot("test", listing(None), incomplete)
    monkeypatch.setattr(Services, "call", lambda *_a, **_k: incomplete)
    with pytest.raises(ServiceError, match="complete bellhop inventory"):
        Services({}).listed(1)


def test_child_env_keeps_service_routes_and_omits_injected_credentials_and_caller_claims() -> None:
    env = child_environment(
        {
            "PATH": "/bin",
            "BELLHOP_RUNTIME_DIR": "/private/runtime",
            "GH_TOKEN": "fixture",
            "SSH_AUTH_SOCK": "/fixture",
            "SOPS_SECRETS": "dummy",
            "CLAUDE_CODE_SESSION_ID": "other",
            "CODEX_THREAD_ID": "other",
            "PI_SESSION_ID": "other",
            "CALLBOARD_AS": "other",
        }
    )
    assert env == {"PATH": "/bin", "BELLHOP_RUNTIME_DIR": "/private/runtime"}


def test_request_requires_json_flag_and_rejects_bad_envelopes_or_timeout() -> None:
    assert (
        request(
            [
                sys.executable,
                "-c",
                'import sys; assert sys.argv[1:]==["--json"]; print(\'{"status":"ok","answer":123}\')',
            ],
            {},
            3,
        )["answer"]
        == 123
    )
    with pytest.raises(ServiceError, match="expected JSON object"):
        request([sys.executable, "-c", "print('[]')"], {}, 3)
    with pytest.raises(RuntimeError, match="unknown"):
        request(
            [sys.executable, "-c", 'print(\'{"status":"error","error":{"message":"unknown"}}\')'],
            {},
            3,
        )
    with pytest.raises(RuntimeError, match="outcome unknown"):
        request([sys.executable, "-c", "import time; time.sleep(20)"], {}, 0.05)


class Wire:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.who: JSON = {"you": "operator", "participants": [{"handle": "test", "route": "old"}]}
        self.history: list[JSON] = []

    def request(self, args: Sequence[str], env: Mapping[str, str], timeout: float) -> JSON:
        self.commands.append(list(args))
        cmd = list(args)
        op = cmd[3] if cmd[1] == "--as" else cmd[1]
        responses: dict[str, JSON] = {
            "who": self.who,
            "history": {"messages": self.history},
            "dm": {"message": {"id": MSG}},
            "send": {"message": {"state": "sent"}},
            "launch": {"agent": {}},
            "agents": listing(None),
            "sessions": {"sessions": []},
        }
        return responses[op]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    result = Wire()
    monkeypatch.setattr("slimemold.clock_io.request", result.request)
    return result


def test_recover_notice_posted_by_previous_version(wire: Wire) -> None:
    body = (
        f"Scheduled restart {SLOT.key} for session old. Verify pending/{SLOT.key}.json under your configured scheduler state directory. "
        f"Do not act if the record is missing, names a different session, or Unix time has reached {SLOT.expires}. "
        "At a safe stopping point save memory.md and state/current.md, then exit this session. "
        "If busy, defer. Do not launch a replacement."
    )
    wire.history = [{"id": MSG, "body": body, "sender": "operator"}]
    assert Services({}).post(SLOT, "old", True, lambda: pytest.fail("duplicate notice")) == MSG


def test_invalid_history_body_does_not_authorize_another_notice(wire: Wire) -> None:
    wire.history = [{"sender": "operator", "body": []}]
    with pytest.raises(ServiceError, match="message body"):
        Services({}).post(SLOT, "old", True, lambda: pytest.fail("unexpected notice"))


def test_restart_posts_a_fixed_dm_and_only_rings_old_session(wire: Wire) -> None:
    service = Services({})
    seen: list[str] = []

    def record() -> None:
        seen.append("posting")

    body = notice(SLOT, "old")
    assert SLOT.key in body and "old" in body and f"{SLOT.expires}" in body
    assert "in Codex call the no-argument slimemold.exit tool" in body
    assert "run `slimemold exit` as a standalone Bash tool call" in body
    assert service.post(SLOT, "old", False, record) == MSG
    wire.history = [{"id": MSG, "body": body, "sender": "operator"}]
    assert service.post(SLOT, "old", True, record) == MSG
    assert seen == ["posting"]
    key = SLOT.key + ":notice:0"
    service.notify("old", key, MSG)
    intent = Intent("restart", "old")
    service.launch(SLOT, intent)
    assert [c for c in wire.commands if c[:2] == ["callboard", "dm"]] == [
        ["callboard", "dm", "test", body, "--no-ping"]
    ]
    assert wire.commands[-2] == [
        "bellhop",
        "send",
        "old",
        f"Scheduled restart notice; read: callboard read {MSG}",
        "--key",
        key,
        "--urgency",
        "now",
    ]
    cause = launch_cause(SLOT, intent)
    assert wire.commands[-1] == [
        "bellhop",
        "launch",
        "test",
        "--cause",
        cause,
        "--key",
        cause,
        "--prompt",
        START_PROMPT,
    ]
    assert service.inspect("test").seen == frozenset() and not service.listed(5)


def test_clock_sender_limited_to_configured_targets_and_fixed_handle(wire: Wire) -> None:
    wire.who["you"] = CLOCK
    wire.who["participants"].append({"handle": CLOCK, "kind": "human", "route": None})
    service = Services({}, frozenset({"test"}))
    with pytest.raises(ValueError, match="not in clock_recipients"):
        service.inspect("other")
    assert wire.commands == []
    service.post(SLOT, "old", False, lambda: None)
    assert wire.commands[-1] == [
        "callboard",
        "--as",
        CLOCK,
        "dm",
        "test",
        notice(SLOT, "old"),
        "--no-ping",
    ]
    service.notify("old", "key", MSG)
    service.launch(SLOT, Intent("restart", "old"))
    for cmd in wire.commands[-2:]:
        assert cmd[cmd.index("--from") + 1] == CLOCK


@pytest.mark.parametrize(
    ("you", "kind", "route"),
    [("different", "human", None), (CLOCK, "agent", None), (CLOCK, "human", "live")],
)
def test_bad_clock_identity_stops_before_writing(
    wire: Wire, you: str, kind: str, route: str | None
) -> None:
    wire.who["you"] = you
    wire.who["participants"].append({"handle": CLOCK, "kind": kind, "route": route})
    with pytest.raises(ValueError, match="route-less"):
        Services({}, frozenset({"test"})).post(
            SLOT, "old", False, lambda: pytest.fail("unexpected before_write")
        )
    assert wire.commands == [["callboard", "--as", CLOCK, "who"]]


def test_missing_route_does_not_consume_notice_attempt(wire: Wire) -> None:
    wire.who["participants"][0]["route"] = "different"
    with pytest.raises(ValueError, match="no matching"):
        Services({}).post(SLOT, "old", False, lambda: pytest.fail("unexpected before_write"))


def test_unconfirmed_full_history_never_reposts(wire: Wire) -> None:
    wire.history = [{"sender": "other", "body": "else"}] * HISTORY_LIMIT
    with pytest.raises(ServiceError, match="prior save request not confirmed"):
        Services({}).post(SLOT, "old", True, lambda: pytest.fail("ambiguous write"))
    assert [c[1] for c in wire.commands] == ["who", "history"]


@pytest.mark.parametrize(
    ("code", "posted"), [("conversation_not_found", True), ("not_a_member", False)]
)
def test_real_history_error_envelope(
    monkeypatch: pytest.MonkeyPatch, code: str, posted: bool
) -> None:
    commands = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(argv[1])
        assert argv[-1] == "--json"
        payload = (
            {"status": "error", "error": {"code": code}}
            if argv[1] == "history"
            else {
                "status": "ok",
                "message": {"id": MSG},
                "you": "operator",
                "participants": [{"handle": "test", "route": "old"}],
            }
        )
        return subprocess.CompletedProcess(argv, int(argv[1] == "history"), json.dumps(payload))

    monkeypatch.setattr(subprocess, "run", run)
    if posted:
        assert Services({}).post(SLOT, "old", True, lambda: None) == MSG
    else:
        with pytest.raises(ServiceError):
            Services({}).post(SLOT, "old", True, lambda: None)
    assert ("dm" in commands) == posted


@pytest.mark.parametrize(
    ("actual_key", "state", "expected"),
    [
        ("slot", "failed", DeliveryFailed),
        ("wrong", "failed", ServiceError),
        ("slot", "sending", ServiceError),
    ],
)
def test_nonzero_bellhop_rejection_must_match_notice(
    monkeypatch: pytest.MonkeyPatch, actual_key: str, state: str, expected: type[ServiceError]
) -> None:
    msg = {"key": actual_key, "state": state, "target": {"kind": "session", "session_id": "old"}}
    payload = {"error": {"code": "push_rejected"}, "status": "error", "message": msg}
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, json.dumps(payload))
    )
    with pytest.raises(expected) as info:
        Services({}).notify("old", "slot", MSG)
    assert type(info.value) is expected


def test_bad_message_ids_are_refused_on_response_and_before_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = Services({})
    monkeypatch.setattr(Services, "call", lambda *a, **k: {"message": {"id": "cb_wrong"}})
    monkeypatch.setattr(Services, "participants", lambda *a: "operator")
    with pytest.raises(ValueError, match="Callboard message ID"):
        service.post(SLOT, "old", False, lambda: None)
    monkeypatch.setattr(Services, "call", lambda *a, **k: pytest.fail("unexpected notification"))
    with pytest.raises(ValueError, match="Callboard message ID"):
        service.notify("old", "key", "cb_wrong")
