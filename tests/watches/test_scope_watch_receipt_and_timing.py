from pathlib import Path

import pytest
from test_watch_scheduler import _BellhopDouble, _create, _env_setup, _get

from slimemold.scheduler.clock_io import JSON, Services
from slimemold.watches import checks, scheduler


def test_a_match_observed_after_expiry_does_not_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, settings, env = _env_setup(tmp_path, monkeypatch, watches_toml="enabled = true\n")
    watch = _create(state, created_at=900, expires_at=1001)
    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)
    wall = [1000.0]

    def check(*_args: object, **kwargs: object) -> checks.CheckResult:
        assert kwargs["timeout_seconds"] == 1.0
        wall[0] = 1001.1
        return checks.CheckResult("passed", "merged")

    scheduler.tick_watches(
        cfg,
        state,
        services=Services(env, frozenset({"alice", "bob"}), cfg.parent),
        settings=settings,
        service_env=env,
        as_clock=False,
        apply=True,
        now_fn=lambda: wall[0],
        check_fn=check,
        send_gate=lambda _: None,
    )
    assert _get(state, watch.watch_id).verdict == "expired"
    assert "Outcome: expired" in bellhop.sends[0][2]


def test_a_second_notice_rechecks_recipient_after_the_first_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, settings, env = _env_setup(tmp_path, monkeypatch, watches_toml="enabled = true\n")
    first = _create(state, created_at=899, expires_at=1200)
    second = _create(state, created_at=900, expires_at=1200)
    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)

    def gate(_owner: str) -> str | None:
        return "recipient-removed" if bellhop.sends else None

    scheduler.tick_watches(
        cfg,
        state,
        services=Services(env, frozenset({"alice", "bob"}), cfg.parent),
        settings=settings,
        service_env=env,
        as_clock=False,
        apply=True,
        now=1000.0,
        check_fn=lambda *a, **k: checks.CheckResult("passed", "merged"),
        send_gate=gate,
    )
    assert [key for _, key, _ in bellhop.sends] == [first.attempt_key]
    assert _get(state, second.watch_id).delivery_state == "failed"


def test_outcome_unknown_is_not_reported_as_delivered_or_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, settings, env = _env_setup(tmp_path, monkeypatch, watches_toml="enabled = true\n")
    watch = _create(state, created_at=900, expires_at=1200)
    bellhop = _BellhopDouble(initial_state="sent")
    real = bellhop.call

    def unknown(*args: str, timeout: float = 12) -> JSON:
        reply = real(*args, timeout=timeout)
        message = reply.get("message")
        if isinstance(message, dict):
            message["detail"] = "outcome unknown; start failed: receiver pane closed"
        else:
            messages = reply.get("messages")
            if isinstance(messages, list):
                for msg in messages:
                    if isinstance(msg, dict):
                        msg["detail"] = "outcome unknown; start failed: receiver pane closed"
        return reply

    bellhop.call = unknown  # type: ignore[method-assign]
    bellhop.install(monkeypatch)
    steps = (1000.0, 1300.0, 1900.0, 3000.0, 8200.0, 15000.0, 40000.0)
    for now in steps:
        scheduler.tick_watches(
            cfg,
            state,
            services=Services(env, frozenset({"alice", "bob"}), cfg.parent),
            settings=settings,
            service_env=env,
            as_clock=False,
            apply=True,
            now=now,
            check_fn=lambda *a, **k: checks.CheckResult("passed", "merged"),
            send_gate=lambda _: None,
        )
    final = _get(state, watch.watch_id)
    assert (final.state, final.verdict) == ("settled", "passed")
    assert final.delivery_state == "unconfirmed"
    assert [key for _, key, _ in bellhop.sends] == [watch.attempt_key]
