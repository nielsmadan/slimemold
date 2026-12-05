import sys
from collections.abc import Mapping, Sequence
from datetime import datetime

import pytest

from slimemold.clock_io import (
    JSON,
    NoConversation,
    ServiceError,
    Services,
    child_environment,
    request,
    snapshot,
)
from slimemold.journal import Intent
from slimemold.schedule import Cron, Job, Slot


def listing(binding: JSON | None) -> JSON:
    return {"agents": [{"agent": "test", "configured": True, "binding": binding}]}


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
    ("detail", "blocked", "retryable"),
    [
        ("process exited", False, False),
        ("start failed: the agent's tmux pane closed before it was ready", False, True),
        ("start failed: stopped at a login screen", True, False),
    ],
)
def test_failed_pane_outcomes(detail: str, blocked: bool, retryable: bool) -> None:
    view = snapshot(
        "test",
        listing({"state": "failed", "session_id": "old", "detail": detail}),
        {"sessions": []},
    )
    assert (bool(view.blocked), view.failed_before_ready) == (blocked, retryable)


def test_child_env_keeps_service_routes_and_omits_injected_credentials() -> None:
    env = child_environment(
        {
            "PATH": "/bin",
            "BELLHOP_RUNTIME_DIR": "/private/runtime",
            "GH_TOKEN": "fixture",
            "SSH_AUTH_SOCK": "/fixture",
            "SOPS_SECRETS": "dummy",
        }
    )
    assert env == {"PATH": "/bin", "BELLHOP_RUNTIME_DIR": "/private/runtime"}


def test_request_rejects_failed_json_and_timeout() -> None:
    assert (
        request([sys.executable, "-c", 'print(\'{"status":"ok","answer":123}\')'], {}, 3)["answer"]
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


def test_restart_posts_a_dm_but_only_rings_the_old_session(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []
    slot = Slot(Job("test", "restart", Cron.parse("30 10 * * *")), 0, datetime(2026, 1, 1, 10, 30))

    def respond(args: Sequence[str], env: Mapping[str, str], timeout: float) -> JSON:
        commands.append(list(args))
        responses: dict[tuple[str, ...], JSON] = {
            ("callboard", "who"): {
                "you": "operator",
                "participants": [{"handle": "test", "route": "old"}],
            },
            ("callboard", "history"): {
                "messages": [{"id": "cb_1", "body": "save and exit", "sender": "operator"}]
            },
            ("callboard", "dm"): {"message": {"id": "cb_1"}},
            ("bellhop", "send"): {"message": {"state": "sent"}},
            ("bellhop", "launch"): {"agent": {}},
            ("bellhop", "agents"): listing(None),
            ("bellhop", "sessions"): {"sessions": []},
        }
        return responses[tuple(args[:2])]

    monkeypatch.setattr("slimemold.clock_io.request", respond)
    service = Services({})
    seen: list[str] = []

    def record() -> None:
        seen.append("posting")

    for recovery in (False, True):
        assert service.post(slot, "old", "save and exit", recovery, record) == "cb_1"
    assert seen == ["posting"]
    service.notify("old", slot.key + ":notice:0", "cb_1")
    service.launch(slot, Intent("restart", "old"))
    assert [cmd for cmd in commands if cmd[:2] == ["callboard", "dm"]] == [
        ["callboard", "dm", "test", "save and exit", "--no-ping"]
    ]
    assert [cmd for cmd in commands if cmd[:2] == ["bellhop", "send"]] == [
        [
            "bellhop",
            "send",
            "old",
            "Scheduled restart notice; read: callboard read cb_1",
            "--key",
            slot.key + ":notice:0",
            "--from",
            "slimemold-clock",
        ]
    ]
    launch = commands[-1]
    assert launch[:3] == ["bellhop", "launch", "test"]
    assert launch[launch.index("--key") + 1] == f"schedule {slot.key}:0"
    assert service.inspect("test").seen == frozenset()
    assert not service.present("old", 5)


def test_clock_sender_limited_to_configured_targets_and_fixed_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, ...]] = []

    def respond(args: Sequence[str], env: Mapping[str, str], timeout: float) -> JSON:
        seen.append(tuple(args))
        if list(args) == ["callboard", "--as", "slimemold-clock", "who"]:
            return {
                "you": "slimemold-clock",
                "participants": [
                    {"handle": "slimemold-clock", "kind": "human", "route": None},
                    {"handle": "allowed", "kind": "agent", "route": "old"},
                ],
            }
        if list(args) == [
            "callboard",
            "--as",
            "slimemold-clock",
            "dm",
            "allowed",
            "save",
            "--no-ping",
        ]:
            return {"message": {"id": "cb_test"}}
        raise AssertionError(args)

    monkeypatch.setattr("slimemold.clock_io.request", respond)
    service = Services({}, frozenset({"allowed"}))
    with pytest.raises(ValueError, match="not in clock_recipients"):
        service.inspect("other")
    assert seen == []
    slot = Slot(Job("allowed", "restart", Cron.parse("* * * * *")), 0, datetime.now())
    assert service.post(slot, "old", "save", False, lambda: None) == "cb_test"


def test_interrupted_before_first_post_can_recover(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(args: Sequence[str], env: Mapping[str, str], timeout: float) -> JSON:
        if args[1] == "who":
            return {"you": "operator", "participants": [{"handle": "test", "route": "old"}]}
        if args[1] == "history":
            raise NoConversation("no prior conversation")
        assert args == ("callboard", "dm", "test", "save", "--no-ping")
        return {"message": {"id": "cb_recovered"}}

    monkeypatch.setattr("slimemold.clock_io.request", respond)
    slot = Slot(Job("test", "restart", Cron.parse("* * * * *")), 0, datetime.now())
    assert Services({}).post(slot, "old", "save", True, lambda: None) == "cb_recovered"


def test_missing_route_does_not_consume_notice_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(args: Sequence[str], env: Mapping[str, str], timeout: float) -> JSON:
        return {"you": "operator", "participants": [{"handle": "test", "route": "different"}]}

    def no_write() -> None:
        pytest.fail("must validate recipient before recording a send")

    monkeypatch.setattr("slimemold.clock_io.request", respond)
    slot = Slot(Job("test", "restart", Cron.parse("* * * * *")), 0, datetime.now())
    with pytest.raises(ValueError, match="no matching"):
        Services({}).post(slot, "old", "save", False, no_write)
