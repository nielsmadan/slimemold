import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.config import service_policy
from slimemold.config.sync import load_settings
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON, Services
from slimemold.scheduler.schedule import parse_schedule
from slimemold.spores import attempt_origin, attempt_readiness, dispatch
from slimemold.watches import caller, checks, scheduler, store

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CALLER_TABLE = {
    1: Process(0, NOW, "init"),
    2: Process(1, NOW, "pi"),
    3: Process(2, NOW, "/bin/zsh"),
    4: Process(3, NOW, "slimemold"),
}


def _setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    watches_toml: str | None = None,
) -> tuple[Path, Path]:
    home = tmp_path / "home"
    cfg_home = tmp_path / "config"
    state_home = tmp_path / "state"
    agents_dir = tmp_path / "agents"
    (agents_dir / "alice").mkdir(parents=True)
    (agents_dir / "alice" / "agent.toml").write_text(
        'harness = "pi"\nmodel = "provider/m"\neffort = "high"\n', encoding="utf-8"
    )
    (cfg_home / "slimemold").mkdir(parents=True)
    (cfg_home / "bellhop").mkdir(parents=True)
    (cfg_home / "bellhop" / "config.toml").write_text("", encoding="utf-8")
    config_path = cfg_home / "slimemold" / "config.toml"
    config_path.write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "bin"}"\n'
        f'bellhop_config = "{cfg_home / "bellhop" / "config.toml"}"\n'
        f'default_cwd = "{tmp_path}"\n'
        'clock_recipients = ["alice"]\n'
        "[homes]\n"
        f'pi = "{tmp_path / "pi-home"}"\n',
        encoding="utf-8",
    )
    toml = (
        'allowed_repos = ["acme/widget"]\n'
        "min_interval_seconds = 10\n"
        "max_interval_seconds = 600\n"
        "max_ttl_seconds = 3600\n"
        "retry_delay_seconds = 10\n"
        "max_delivery_attempts = 2\n"
        if watches_toml is None
        else watches_toml
    )
    (cfg_home / "slimemold" / "watches.toml").write_text(toml, encoding="utf-8")
    bindings_db = state_home / "bellhop" / "bellhop.sqlite"
    bindings_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(bindings_db)) as conn, conn:
        conn.execute("CREATE TABLE meta (key,value)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '4')")
        conn.execute(
            "CREATE TABLE bindings (agent,harness,session_id,pid,app_server_pid,process_started_at,state)"
        )
        conn.execute(
            "INSERT INTO bindings VALUES (?,?,?,?,?,?,?)",
            ("alice", "pi", "sess-alice", 2, None, NOW.isoformat(), "live"),
        )
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setattr("slimemold.watches.caller.processes", lambda: CALLER_TABLE)
    monkeypatch.setattr("slimemold.watches.caller.os.getpid", lambda: 4)
    return config_path, state_home / "slimemold" / "clock"


def test_cli_text_outputs_expiry_parsing_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, state = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr("slimemold.commands.watches.time.time", lambda: 1_700_000_000.0)

    # Empty list in text mode does not create watches.sqlite3
    assert main(["watch", "list"]) == 0
    assert "No watches found." in capsys.readouterr().out
    assert not (state / store.DB_NAME).exists()

    # Reject bad interval, past expiry, naive ISO expiry, over-max TTL
    for bad in (
        [
            "watch",
            "add",
            "pr-merged",
            "--repo",
            "acme/widget",
            "--pr",
            "1",
            "--interval",
            "5",
            "--expires-in",
            "100",
        ],
        ["watch", "add", "pr-merged", "--repo", "acme/widget", "--pr", "1", "--expires-in", "0"],
        ["watch", "add", "pr-merged", "--repo", "acme/widget", "--pr", "1", "--expires-in", "9999"],
        [
            "watch",
            "add",
            "pr-merged",
            "--repo",
            "acme/widget",
            "--pr",
            "1",
            "--expires-at",
            "2026-01-01T00:00:00",
        ],
        [
            "watch",
            "add",
            "pr-merged",
            "--repo",
            "acme/widget",
            "--pr",
            "1",
            "--expires-at",
            "not-a-time",
        ],
        [
            "watch",
            "add",
            "pr-merged",
            "--repo",
            "acme/widget",
            "--pr",
            "1",
            "--expires-at",
            "1699999000",
        ],
    ):
        assert main(bad) == 1
        assert "slimemold watch add:" in capsys.readouterr().err

    # Register release-published with ISO --expires-at
    iso_end = datetime.fromtimestamp(1_700_001_000, tz=UTC).isoformat()
    assert (
        main(
            [
                "watch",
                "add",
                "release-published",
                "--repo",
                "acme/widget",
                "--tag",
                "v1.0.0",
                "--expires-at",
                iso_end,
            ]
        )
        == 0
    )
    add_out = capsys.readouterr().out
    assert "registered for alice" in add_out
    watch_id = add_out.split()[1]

    # Text list and show (with check error + verdict + delivery metadata)
    assert main(["watch", "list"]) == 0
    list_out = capsys.readouterr().out
    assert watch_id in list_out and "acme/widget@v1.0.0" in list_out

    with store.write_transaction(state) as db:
        w = store.get_watch(db, watch_id)
        assert w is not None
        store.record_error_check(db, w, 1_700_000_010, "command_failed")
        w2 = store.get_watch(db, watch_id)
        assert w2 is not None
        store.persist_verdict(
            db,
            w2,
            verdict="passed",
            verdict_at=1_700_000_020,
            verdict_detail="Release acme/widget tag v1.0.0 published",
            notice_body="notice",
            count_check=True,
        )
    assert main(["watch", "show", watch_id]) == 0
    show_out = capsys.readouterr().out
    assert "Verdict:  passed" in show_out and "Delivery: pending" in show_out

    # Register with epoch --expires-at and cancel in text mode
    assert (
        main(
            [
                "watch",
                "add",
                "pr-merged",
                "--repo",
                "acme/widget",
                "--pr",
                "9",
                "--expires-at",
                "1700001200",
            ]
        )
        == 0
    )
    watch_id_2 = capsys.readouterr().out.split()[1]
    assert main(["watch", "cancel", watch_id_2]) == 0
    assert f"Watch {watch_id_2} cancelled." in capsys.readouterr().out


def test_default_send_gate_pause_restart_and_provider_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state = _setup(tmp_path, monkeypatch)
    settings = load_settings(cfg, account_home=tmp_path / "home")
    svc_env = {"HOME": str(tmp_path / "home"), "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8"}
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)

    marker = tmp_path / "paused"
    marker.write_text("", encoding="utf-8")
    paused_policy = service_policy.ClockPolicy(frozenset({"alice"}), marker)
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _m: service_policy.StartDecision("paused", "marker present"),
    )
    gate_paused = scheduler.default_send_gate(
        cfg,
        state,
        settings,
        services,
        (),
        as_clock=True,
        now_fn=lambda: 1000.0,
        policy_fn=lambda: paused_policy,
    )
    assert gate_paused("alice") == "paused"

    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _m: service_policy.StartDecision("allowed", "ok"),
    )
    gate_ok = scheduler.default_send_gate(
        cfg,
        state,
        settings,
        services,
        (),
        as_clock=True,
        now_fn=lambda: 1000.0,
        policy_fn=lambda: paused_policy,
    )
    assert gate_ok("alice") is None
    assert gate_ok("bob") == "recipient-removed"

    # Restart window holds delivery
    job = parse_schedule('{"agent": "alice", "action": "restart", "cron": "0 0 * * *"}\n')[0][0]
    monkeypatch.setattr(scheduler, "restart_near", lambda *_a, **_k: True)
    gate_restart = scheduler.default_send_gate(
        cfg, state, settings, services, (job,), as_clock=False, now_fn=lambda: 1000.0
    )
    assert gate_restart("alice") == "restart-window"

    # Provider hold holds delivery
    monkeypatch.setattr(scheduler, "restart_near", lambda *_a, **_k: False)
    monkeypatch.setattr(Services, "provider_hold", lambda _s, _a: "provider out")
    assert gate_restart("alice") == "provider-held"


def test_budget_truncated_timeout_defers_and_stuck_pending_receipt_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state = _setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\n'
            "check_timeout_seconds = 15\n"
            "tick_budget_seconds = 10\n"
            "retry_delay_seconds = 10\n"
            "max_delivery_attempts = 2\n"
        ),
    )
    settings = load_settings(cfg, account_home=tmp_path / "home")
    svc_env = {"HOME": str(tmp_path / "home"), "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8"}
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    with store.write_transaction(state) as db:
        watch = store.create_watch(
            db,
            owner="alice",
            kind="pr-merged",
            target={"repo": "acme/widget", "pr": 1},
            interval_seconds=10,
            created_at=1000,
            expires_at=5000,
            max_active=10,
            max_per_owner=10,
            max_history=10,
        )

    # Budget (10s) < check_timeout (15s), so CheckTimeoutError defers cleanly without counting error
    events = scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1000.0,
        check_fn=lambda *_a, **_k: (_ for _ in ()).throw(checks.CheckTimeoutError()),
    )
    assert any(e["status"] == "deferred-budget" for e in events)
    with store.read_transaction(state) as ro_db:
        assert ro_db is not None
        after_defer = store.get_watch(ro_db, watch.watch_id)
        assert after_defer is not None and after_defer.consecutive_errors == 0

    # Stuck pending Bellhop receipt settles failed after bounded retries
    def always_pending(_self: Services, *args: str, timeout: float = 12) -> JSON:
        del timeout
        if args[:2] == ("bellhop", "send"):
            key = args[args.index("--key") + 1]
            return {
                "status": "ok",
                "warnings": [],
                "message": {
                    "id": "bh_aaaaaaaaaaaa",
                    "key": key,
                    "sender": "slimemold-clock",
                    "state": "pending",
                    "target": {"kind": "agent", "agent": "alice"},
                },
            }
        return {
            "status": "ok",
            "warnings": [],
            "messages": [
                {
                    "id": "bh_aaaaaaaaaaaa",
                    "key": f"slimemold-watch-{watch.watch_id}-1",
                    "sender": "slimemold-clock",
                    "state": "pending",
                    "target": {"kind": "agent", "agent": "alice"},
                }
            ],
        }

    monkeypatch.setattr(Services, "call", always_pending)
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1010.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "merged"),
    )
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1030.0,
    )
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1060.0,
    )
    with store.read_transaction(state) as ro_db:
        assert ro_db is not None
        final = store.get_watch(ro_db, watch.watch_id)
        assert final is not None and (
            final.state,
            final.delivery_state,
            final.delivery_message_id,
            final.delivery_attempt,
        ) == ("settled", "unconfirmed", "bh_aaaaaaaaaaaa", 1)


def test_caller_rejects_attempt_readiness_and_origin_session_and_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state = _setup(tmp_path, monkeypatch)
    env = {"HOME": str(tmp_path / "home"), "XDG_STATE_HOME": str(tmp_path / "state")}

    # Sandbox PermissionError fails closed
    with pytest.raises(caller.CallerRefused, match="terminal sandbox"):
        caller.verify_caller(
            env,
            cfg,
            state,
            pid=4,
            proc_table=lambda: (_ for _ in ()).throw(PermissionError("denied")),
        )

    # Session recorded in attempt_readiness (without matching PID) still rejected
    receipt = dispatch.record_request(state, dispatch.Request("p", "t1", "alice", "prof", "brief"))
    attempt = dispatch.begin_attempt(state, receipt)
    with dispatch.transaction(state, initialize=False) as db:
        db.execute(attempt_readiness.SCHEMA)
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?, 999, 'ch1', 'sess-alice', 1, 1, NULL)",
            (attempt.id,),
        )
    with pytest.raises(caller.CallerRefused, match="dispatched workers"):
        caller.verify_caller(env, cfg, state, pid=4, proc_table=lambda: CALLER_TABLE)

    # Session or PID recorded in attempt_origin_starts also rejected
    with dispatch.transaction(state, initialize=False) as db:
        db.execute("DELETE FROM attempt_readiness")
        db.execute(attempt_origin.SCHEMA)
        db.execute(
            "INSERT INTO attempt_origin_starts("
            "attempt_id, agent, harness, launch_id, deadline, pid, started_at, native_session_id, failure"
            ") VALUES (?, 'spore-1', 'antigravity', ?, 999, 99, 100, 'sess-alice', NULL)",
            (attempt.id, "c" * 32),
        )
    with pytest.raises(caller.CallerRefused, match="dispatched workers"):
        caller.verify_caller(env, cfg, state, pid=4, proc_table=lambda: CALLER_TABLE)
