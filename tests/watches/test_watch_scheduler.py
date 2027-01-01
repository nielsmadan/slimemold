import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.config import service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.config.sync import load_settings
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON, ServiceError, Services
from slimemold.watches import checks, scheduler, store

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CALLER_TABLE = {
    1: Process(0, NOW, "init"),
    2: Process(1, NOW, "pi"),
    3: Process(2, NOW, "/bin/zsh"),
    4: Process(3, NOW, "slimemold"),
}


def _env_setup(  # noqa: PLR0913
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    watches_toml: str,
    agents: tuple[str, ...] = ("alice", "bob"),
    recipients: tuple[str, ...] = ("alice", "bob"),
    caller_agent: str = "alice",
) -> tuple[Path, Path, SyncSettings, dict[str, str]]:
    home = tmp_path / "home"
    cfg_home = tmp_path / "config"
    state_home = tmp_path / "state"
    agents_dir = tmp_path / "agents"
    for name in agents:
        (agents_dir / name).mkdir(parents=True, exist_ok=True)
        (agents_dir / name / "agent.toml").write_text(
            'harness = "pi"\nmodel = "provider/m"\neffort = "high"\n', encoding="utf-8"
        )
    (cfg_home / "slimemold").mkdir(parents=True, exist_ok=True)
    (cfg_home / "bellhop").mkdir(parents=True, exist_ok=True)
    (cfg_home / "bellhop" / "config.toml").write_text("", encoding="utf-8")
    schedule = cfg_home / "slimemold" / "schedule"
    schedule.write_text("", encoding="utf-8")
    rec_list = ", ".join(f'"{name}"' for name in recipients)
    config_path = cfg_home / "slimemold" / "config.toml"
    config_path.write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "bin"}"\n'
        f'bellhop_config = "{cfg_home / "bellhop" / "config.toml"}"\n'
        f'default_cwd = "{tmp_path}"\n'
        f'schedule_file = "{schedule}"\n'
        f"clock_recipients = [{rec_list}]\n"
        "[homes]\n"
        f'pi = "{tmp_path / "pi-home"}"\n',
        encoding="utf-8",
    )
    (cfg_home / "slimemold" / "watches.toml").write_text(watches_toml, encoding="utf-8")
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
            (caller_agent, "pi", f"sess-{caller_agent}", 2, None, NOW.isoformat(), "live"),
        )
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setattr("slimemold.watches.caller.processes", lambda: CALLER_TABLE)
    monkeypatch.setattr("slimemold.watches.caller.os.getpid", lambda: 4)
    service_env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(cfg_home),
        "XDG_STATE_HOME": str(state_home),
        "PATH": os.environ["PATH"],
        "LANG": "en_US.UTF-8",
    }
    return (
        config_path,
        state_home / "slimemold" / "clock",
        load_settings(config_path, account_home=home),
        service_env,
    )


def _create(  # noqa: PLR0913
    state_dir: Path,
    *,
    owner: str = "alice",
    kind: str = "pr-merged",
    target: dict[str, object] | None = None,
    interval: int = 10,
    created_at: int = 1000,
    expires_at: int = 2000,
    max_active: int = 64,
    max_per_owner: int = 16,
    max_history: int = 256,
) -> store.Watch:
    with store.write_transaction(state_dir) as db:
        return store.create_watch(
            db,
            owner=owner,
            kind=kind,
            target=target or {"repo": "acme/widget", "pr": 1},
            interval_seconds=interval,
            created_at=created_at,
            expires_at=expires_at,
            max_active=max_active,
            max_per_owner=max_per_owner,
            max_history=max_history,
        )


def _get(state_dir: Path, watch_id: str) -> store.Watch:
    with store.read_transaction(state_dir) as db:
        assert db is not None
        found = store.get_watch(db, watch_id)
        assert found is not None
        return found


class _BellhopDouble:
    def __init__(self, *, initial_state: str = "confirmed") -> None:
        self.initial_state = initial_state
        self.messages: dict[str, JSON] = {}
        self.sends: list[tuple[str, str, str]] = []
        self.statuses: list[str] = []
        self.fail_sends = 0
        self._counter = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            Services, "call", lambda _self, *args, timeout=12: self.call(*args, timeout=timeout)
        )

    def call(self, *args: str, timeout: float = 12) -> JSON:
        del timeout
        if args[:2] == ("bellhop", "send"):
            owner, body = args[2], args[3]
            key = args[args.index("--key") + 1]
            first_send = next((send for send in self.sends if send[1] == key), None)
            self.sends.append((owner, key, body))
            if key not in self.messages:
                self._counter += 1
                self.messages[key] = {
                    "id": f"bh_{self._counter:012x}",
                    "key": key,
                    "sender": "slimemold-clock",
                    "state": self.initial_state,
                    "target": {"kind": "agent", "agent": owner},
                }
            if self.fail_sends > 0:
                self.fail_sends -= 1
                raise ServiceError("bellhop send timed out; outcome unknown")
            warnings = []
            if first_send is not None and (owner, key, body) != first_send:
                msg_id = self.messages[key]["id"]
                warnings.append(
                    f"key '{key}' is already stored for {msg_id} with another target or text"
                )
            return {"status": "ok", "warnings": warnings, "message": dict(self.messages[key])}
        if args[:2] == ("bellhop", "status"):
            msg_id = args[2]
            self.statuses.append(msg_id)
            entry = next(m for m in self.messages.values() if m["id"] == msg_id)
            return {"status": "ok", "warnings": [], "messages": [dict(entry)]}
        raise AssertionError(f"unexpected service call: {args}")


def test_expiry_never_runs_check_and_notifies_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path, monkeypatch, watches_toml='allowed_repos = ["acme/widget"]\n'
    )
    watch = _create(state, created_at=1000, expires_at=1100)
    bh = _BellhopDouble()
    bh.install(monkeypatch)
    checked = {"count": 0}

    def fail_if_called(*_args: object, **_kwargs: object) -> checks.CheckResult:
        checked["count"] += 1
        raise AssertionError("expired watch must not execute check")

    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1100.0,
        check_fn=fail_if_called,
    )
    assert checked["count"] == 0
    done = _get(state, watch.watch_id)
    assert (done.state, done.verdict, done.delivery_state) == ("settled", "expired", "delivered")
    assert len(bh.sends) == 1
    assert "Outcome: expired" in bh.sends[0][2]


def test_repeated_errors_and_release_published_verdict_notify_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\n'
            "min_interval_seconds = 10\n"
            "max_consecutive_errors = 3\n"
        ),
    )
    w_err = _create(state, target={"repo": "acme/widget", "pr": 1}, interval=10, created_at=1000)
    w_rel = _create(
        state,
        kind="release-published",
        target={"repo": "acme/widget", "tag": "v0.1.1"},
        interval=10,
        created_at=1000,
    )
    bh = _BellhopDouble()
    bh.install(monkeypatch)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    rel_ticks = {"n": 0}

    def check_fn(kind: str, *_args: object, **_kwargs: object) -> checks.CheckResult:
        if kind == "release-published":
            rel_ticks["n"] += 1
            if rel_ticks["n"] == 1:
                return checks.CheckResult(
                    "pending", "Release acme/widget tag v0.1.1 is not published"
                )
            return checks.CheckResult("passed", "Release acme/widget tag v0.1.1 published")
        return checks.CheckResult("error", "GitHub read failed", "command_failed")

    for ts in (1000, 1015, 1030, 1060):
        scheduler.tick_watches(
            cfg,
            state,
            services=services,
            settings=sync_settings,
            service_env=svc_env,
            as_clock=False,
            apply=True,
            now=float(ts),
            check_fn=check_fn,
        )
    rel_done = _get(state, w_rel.watch_id)
    err_done = _get(state, w_err.watch_id)
    assert (rel_done.state, rel_done.verdict, rel_done.check_count) == (
        "settled",
        "passed",
        2,
    )
    assert (err_done.state, err_done.verdict, err_done.check_count) == ("settled", "failed", 3)
    assert len(bh.sends) == 2
    bodies = {body for _, _, body in bh.sends}
    assert any("Outcome: passed" in b and "v0.1.1 published" in b for b in bodies)
    assert any("Outcome: failed" in b and "command_failed" in b for b in bodies)


def test_pause_recipient_and_provider_hold_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml='allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\n',
        recipients=("alice",),
    )
    watch = _create(state, owner="alice", created_at=1000, expires_at=5000)
    bh = _BellhopDouble()
    bh.install(monkeypatch)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)

    # Paused under --as-clock: neither checks nor deliveries run
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=True,
        apply=True,
        now=1001.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "merged"),
        start_decision=lambda: service_policy.StartDecision("paused", "pause marker present"),
    )
    assert _get(state, watch.watch_id).state == "active"
    assert not bh.sends

    # Provider hold allows check -> persists verdict, holds delivery without consuming retries
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1002.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "merged"),
        send_gate=lambda _owner: "provider-held",
    )
    w_held = _get(state, watch.watch_id)
    assert (w_held.state, w_held.verdict, w_held.delivery_errors) == ("notifying", "passed", 0)
    assert not bh.sends

    # Restart window holds delivery without consuming retries
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1005.0,
        send_gate=lambda _owner: "restart-window",
    )
    w_restart = _get(state, watch.watch_id)
    assert (w_restart.state, w_restart.delivery_errors) == ("notifying", 0)
    assert not bh.sends

    # Once gate clears, delivers once and settles
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1010.0,
        send_gate=lambda _owner: None,
    )
    assert _get(state, watch.watch_id).state == "settled"
    assert len(bh.sends) == 1


def test_failed_bellhop_receipt_advances_attempt_key_and_bounds_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\nmax_delivery_attempts = 2\n'
        ),
    )
    watch = _create(state, created_at=1000, expires_at=5000)
    bh = _BellhopDouble(initial_state="failed")
    bh.install(monkeypatch)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    check_calls = {"n": 0}

    def check_fn(*_a: object, **_k: object) -> checks.CheckResult:
        check_calls["n"] += 1
        return checks.CheckResult("passed", "PR acme/widget#1 merged")

    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1000.0,
        check_fn=check_fn,
    )
    mid = _get(state, watch.watch_id)
    assert (mid.state, mid.delivery_attempt) == ("notifying", 2)
    assert main(["watch", "show", watch.watch_id]) == 0
    out = capsys.readouterr().out
    assert "Delivery: pending (attempt=2, message=-)" in out
    assert "Delivery error: Bellhop delivery failed" in out

    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1020.0,
        check_fn=check_fn,
    )
    end = _get(state, watch.watch_id)
    assert (end.state, end.delivery_state) == ("settled", "failed")
    assert check_calls["n"] == 1
    assert [k for _, k, _ in bh.sends] == [
        f"slimemold-watch-{watch.watch_id}-1",
        f"slimemold-watch-{watch.watch_id}-2",
    ]
    assert [body.splitlines()[-1] for _, _, body in bh.sends] == [
        f"Key: slimemold-watch-{watch.watch_id}-1",
        f"Key: slimemold-watch-{watch.watch_id}-2",
    ]


def test_retry_recovers_receipt_for_notice_sent_before_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path, monkeypatch, watches_toml='allowed_repos = ["acme/widget"]\n'
    )
    watch = _create(state)
    legacy_body = f"Watch passed\nKey: {watch.delivery_key}"
    with store.write_transaction(state) as db:
        pending = store.persist_verdict(
            db,
            watch,
            verdict="passed",
            verdict_at=1000,
            verdict_detail="merged",
            notice_body=legacy_body,
            count_check=True,
        )
        assert pending is not None
        store.reserve_delivery_error(db, watch.watch_id, 1000, 1010)
        db.execute(
            "UPDATE watches SET notice_body = ? WHERE watch_id = ?", (legacy_body, watch.watch_id)
        )
    bh = _BellhopDouble()
    key = pending.attempt_key
    bh.call("bellhop", "send", watch.owner, legacy_body, "--key", key)
    bh.install(monkeypatch)

    scheduler.tick_watches(
        cfg,
        state,
        services=Services(svc_env, frozenset({"alice"}), cfg.parent),
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1010.0,
    )
    delivered = _get(state, watch.watch_id)
    assert (delivered.delivery_state, delivered.delivery_message_id) == (
        "delivered",
        "bh_000000000001",
    )
    assert len(bh.messages) == 1
    assert bh.sends == [(watch.owner, key, legacy_body)] * 2
    assert delivered.notice_body == legacy_body


@pytest.mark.parametrize(
    ("first_receipt_state", "delivered_attempt"),
    [
        pytest.param("confirmed", 1, id="confirmed-first-attempt"),
        pytest.param("failed", 2, id="failed-first-attempt"),
    ],
)
def test_stored_notice_can_be_replayed_after_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_receipt_state: str,
    delivered_attempt: int,
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\nmax_delivery_attempts = 2\n'
        ),
    )
    watch = _create(state)
    bh = _BellhopDouble(initial_state=first_receipt_state)
    bh.fail_sends = 1
    bh.install(monkeypatch)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)

    def tick(now: float) -> None:
        scheduler.tick_watches(
            cfg,
            state,
            services=services,
            settings=sync_settings,
            service_env=svc_env,
            as_clock=False,
            apply=True,
            now=now,
            check_fn=lambda *_a, **_k: checks.CheckResult("passed", "PR merged"),
        )

    tick(1000.0)
    pending = _get(state, watch.watch_id)
    first_key = f"{watch.delivery_key}-1"
    assert pending.delivery_message_id is None
    assert pending.notice_body is not None
    assert pending.notice_body.splitlines()[-1] == f"Key: {first_key}"
    assert bh.sends == [(watch.owner, first_key, pending.notice_body)]
    # Older schedulers replay the stored body verbatim under the attempt key.
    replay = bh.call(
        "bellhop", "send", watch.owner, pending.notice_body, "--key", pending.attempt_key
    )
    assert replay["warnings"] == []
    assert replay["message"] == bh.messages[first_key]

    bh.initial_state = "confirmed"
    tick(1010.0)
    tick(1020.0)
    delivered = _get(state, watch.watch_id)
    final_key = f"{watch.delivery_key}-{delivered_attempt}"
    assert (delivered.delivery_state, delivered.delivery_attempt) == (
        "delivered",
        delivered_attempt,
    )
    assert delivered.delivery_message_id == bh.messages[final_key]["id"]
    assert len(bh.messages) == delivered_attempt
    assert delivered.notice_body is not None
    assert delivered.notice_body.splitlines()[-1] == f"Key: {final_key}"
    assert bh.sends[-1] == (watch.owner, final_key, delivered.notice_body)


def test_fresh_legacy_notice_is_updated_at_reservation_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path, monkeypatch, watches_toml='allowed_repos = ["acme/widget"]\n'
    )
    watch = _create(state)
    with store.write_transaction(state) as db:
        store.persist_verdict(
            db,
            watch,
            verdict="passed",
            verdict_at=1000,
            verdict_detail="merged",
            notice_body="Watch passed",
            count_check=True,
        )
        db.execute(
            "UPDATE watches SET notice_body = ? WHERE watch_id = ?",
            (f"Watch passed\nKey: {watch.delivery_key}", watch.watch_id),
        )
        reserved = store.reserve_delivery_error(db, watch.watch_id, 1000, 1010)
        assert reserved is not None
    key = f"{watch.delivery_key}-1"
    assert _get(state, watch.watch_id).notice_body == f"Watch passed\nKey: {key}"

    bh = _BellhopDouble()
    bh.install(monkeypatch)
    scheduler.tick_watches(
        cfg,
        state,
        services=Services(svc_env, frozenset({"alice"}), cfg.parent),
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1010.0,
    )
    assert bh.sends == [(watch.owner, key, f"Watch passed\nKey: {key}")]


def test_multiple_due_watches_fairness_budget_and_fault_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\n'
            "min_interval_seconds = 10\n"
            "max_checks_per_tick = 2\n"
            "tick_budget_seconds = 30\n"
        ),
    )
    _create(state, target={"repo": "acme/widget", "pr": 1}, created_at=1000)
    w2 = _create(state, target={"repo": "acme/widget", "pr": 2}, created_at=1001)
    w3 = _create(state, target={"repo": "acme/widget", "pr": 3}, created_at=1002)
    bh = _BellhopDouble()
    bh.install(monkeypatch)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    seen_prs: list[int] = []

    def check_fn(
        _kind: str, target: dict[str, object], *_a: object, **_k: object
    ) -> checks.CheckResult:
        pr = int(target["pr"])  # type: ignore[call-overload]
        seen_prs.append(pr)
        if pr == 1:
            raise RuntimeError("boom isolated")
        return checks.CheckResult("pending", "waiting")

    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1010.0,
        check_fn=check_fn,
    )
    # w1 crashed (isolated), w2 ran and updated last_checked_at=1010; w3 deferred by max_checks_per_tick=2
    assert seen_prs == [1, 2]
    assert _get(state, w2.watch_id).last_checked_at == 1010
    assert _get(state, w3.watch_id).last_checked_at == 0

    # Next tick: w1 (last_checked=0) and w3 (last_checked=0) run ahead of w2 (last_checked=1010)!
    seen_prs.clear()
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1025.0,
        check_fn=check_fn,
    )
    assert seen_prs == [1, 3]
    assert _get(state, w3.watch_id).last_checked_at == 1025


def test_concurrent_tick_lock_skips_cleanly_and_cancel_stops_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path, monkeypatch, watches_toml='allowed_repos = ["acme/widget"]\n'
    )
    watch = _create(state, owner="alice", created_at=1000, expires_at=5000)
    other = _create(state, owner="bob", created_at=1001, expires_at=5000)
    services = Services(svc_env, frozenset({"alice", "bob"}), cfg.parent)

    # Preview tick is read-only
    preview = scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=False,
        now=1010.0,
    )
    assert len(preview) == 2 and all(e["status"] == "due" for e in preview)

    # Held lock returns busy-lock without executing checks
    with store.watch_lock(state) as held:
        assert held is True
        busy = scheduler.tick_watches(
            cfg,
            state,
            services=services,
            settings=sync_settings,
            service_env=svc_env,
            as_clock=False,
            apply=True,
            now=1010.0,
            check_fn=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not check")),
        )
        assert busy[0]["status"] == "busy-lock"

    # Alice cannot inspect or cancel Bob's watch
    assert main(["watch", "show", other.watch_id, "--json"]) == 1
    assert "unknown watch" in json.loads(capsys.readouterr().out)["error"]
    assert main(["watch", "cancel", other.watch_id, "--json"]) == 1
    capsys.readouterr()

    # Alice cancels her own active watch; cancelling twice is refused
    assert main(["watch", "cancel", watch.watch_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "cancelled"
    assert main(["watch", "cancel", watch.watch_id, "--json"]) == 1
    capsys.readouterr()


def test_capacity_limits_and_history_pruning(tmp_path: Path) -> None:
    state = tmp_path / "clock"
    w1 = _create(state, owner="alice", max_active=2, max_per_owner=2, max_history=2, created_at=100)
    w2 = _create(state, owner="alice", max_active=2, max_per_owner=2, max_history=2, created_at=101)
    with pytest.raises(store.WatchCapacityError), store.write_transaction(state) as db:
        store.create_watch(
            db,
            owner="alice",
            kind="pr-merged",
            target={"repo": "acme/widget", "pr": 3},
            interval_seconds=10,
            created_at=102,
            expires_at=500,
            max_active=2,
            max_per_owner=2,
            max_history=2,
        )
    with store.write_transaction(state) as db:
        store.persist_verdict(
            db,
            w1,
            verdict="passed",
            verdict_at=105,
            verdict_detail="PR acme/widget#1 merged",
            notice_body="notice",
            count_check=True,
        )
    with pytest.raises(store.WatchCapacityError), store.write_transaction(state) as db:
        store.create_watch(
            db,
            owner="alice",
            kind="pr-merged",
            target={"repo": "acme/widget", "pr": 4},
            interval_seconds=10,
            created_at=106,
            expires_at=500,
            max_active=2,
            max_per_owner=2,
            max_history=2,
        )
    with store.write_transaction(state) as db:
        store.settle_delivery(
            db,
            w1.watch_id,
            delivery_state="delivered",
            now=110,
            max_history=2,
            message_id="bh_000000000001",
        )
        store.cancel_watch(db, w2.watch_id, "alice", 111, max_history=2)
    w3 = _create(state, owner="alice", max_active=2, max_per_owner=2, max_history=2, created_at=120)
    with store.write_transaction(state) as db:
        store.cancel_watch(db, w3.watch_id, "alice", 121, max_history=2)
        remaining = store.list_owner_watches(db, "alice", include_inactive=True)
    assert [item.watch_id for item in remaining] == [w3.watch_id, w2.watch_id]


_FAKE_BELLHOP_SCRIPT = """#!/usr/bin/env python3
import json, sqlite3, sys
conn = sqlite3.connect(__DB__)
conn.execute(
    "CREATE TABLE IF NOT EXISTS messages ("
    "id TEXT PRIMARY KEY, key TEXT UNIQUE, sender TEXT, agent TEXT, body TEXT, state TEXT)"
)
args = sys.argv[1:]
if args[0] == "send":
    agent, body = args[1], args[2]
    key = args[args.index("--key") + 1]
    sender = args[args.index("--from") + 1] if "--from" in args else "user"
    row = conn.execute("SELECT id, sender, agent, body, state FROM messages WHERE key=?", (key,)).fetchone()
    if row is None:
        n = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] + 1
        mid = f"bh_{n:012x}"
        conn.execute("INSERT INTO messages VALUES (?,?,?,?,?,?)", (mid, key, sender, agent, body, "pending"))
        conn.commit()
        row = (mid, sender, agent, body, "pending")
    msg = {"id": row[0], "key": key, "sender": row[1], "state": row[4], "target": {"kind": "agent", "agent": row[2]}}
    print(json.dumps({"schema_version": 1, "status": "ok", "warnings": [], "message": msg}))
elif args[0] == "status":
    mid = args[1]
    row = conn.execute("SELECT id, key, sender, agent, state FROM messages WHERE id=?", (mid,)).fetchone()
    msgs = [] if row is None else [{"id": row[0], "key": row[1], "sender": row[2], "state": row[4], "target": {"kind": "agent", "agent": row[3]}}]
    print(json.dumps({"schema_version": 1, "status": "ok", "warnings": [], "messages": msgs}))
else:
    raise SystemExit(2)
"""


def _install_fake_bellhop(tmp_path: Path, db_path: Path) -> Path:
    bin_dir = tmp_path / "fake-bellhop-bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "bellhop"
    script.write_text(_FAKE_BELLHOP_SCRIPT.replace("__DB__", repr(str(db_path))), encoding="utf-8")
    script.chmod(0o755)
    return bin_dir


def test_fake_bellhop_lost_reply_retry_deduplicates_by_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bh_db = tmp_path / "fake-bellhop.sqlite"
    bin_dir = _install_fake_bellhop(tmp_path, bh_db)
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml='allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\n',
        recipients=("alice",),
    )
    private_env = {**svc_env, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    watch = _create(state, owner="alice", created_at=1000, expires_at=5000)

    real_call = Services.call
    dropped = {"once": True}

    def drop_first_send(self: Services, *args: str, timeout: float = 12) -> JSON:
        reply = real_call(self, *args, timeout=timeout)
        if args[:2] == ("bellhop", "send") and dropped["once"]:
            dropped["once"] = False
            raise ServiceError("simulated lost reply after Bellhop stored message")
        return reply

    monkeypatch.setattr(Services, "call", drop_first_send)
    services = Services(private_env, frozenset({"alice"}), cfg.parent)

    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=private_env,
        as_clock=False,
        apply=True,
        now=1000.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "PR acme/widget#1 merged"),
    )
    after_lost = _get(state, watch.watch_id)
    assert (after_lost.state, after_lost.delivery_message_id, after_lost.delivery_attempt) == (
        "notifying",
        None,
        1,
    )

    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=private_env,
        as_clock=False,
        apply=True,
        now=1030.0,
    )
    after_retry = _get(state, watch.watch_id)
    assert after_retry.delivery_message_id == "bh_000000000001"
    assert after_retry.delivery_state == "waiting"

    with closing(sqlite3.connect(bh_db)) as conn, conn:
        conn.execute("UPDATE messages SET state = 'confirmed' WHERE id = 'bh_000000000001'")
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=private_env,
        as_clock=False,
        apply=True,
        now=1050.0,
    )
    final = _get(state, watch.watch_id)
    assert (final.state, final.delivery_state) == ("settled", "delivered")
    with closing(sqlite3.connect(bh_db)) as conn:
        count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert count == 1


def test_tick_cli_runs_watches_with_installed_version_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tool = tmp_path / "ver-tool"
    ver_file = tmp_path / "ver.txt"
    ver_file.write_text("tool 1.0.0\n", encoding="utf-8")
    tool.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        f"sys.stdout.write(pathlib.Path({str(ver_file)!r}).read_text())\n",
        encoding="utf-8",
    )
    tool.chmod(0o755)
    cfg, state, _, _ = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            "min_interval_seconds = 10\n"
            "[version_sources.tool]\n"
            f'command = ["{tool}"]\n'
            'prefix = "tool "\n'
        ),
        recipients=("alice",),
    )
    bh = _BellhopDouble()
    bh.install(monkeypatch)

    assert (
        main(
            [
                "watch",
                "add",
                "installed-version",
                "--source",
                "tool",
                "--version",
                "2.0.0",
                "--interval",
                "10",
                "--expires-in",
                "600",
                "--json",
            ]
        )
        == 0
    )
    watch_id = json.loads(capsys.readouterr().out)["watch"]["watch_id"]

    # Preview tick does not evaluate or mutate watch state
    assert main(["tick", "--config", str(cfg), "--state-dir", str(state)]) == 0
    preview_out = capsys.readouterr().out
    assert '"status": "due"' in preview_out
    assert _get(state, watch_id).check_count == 0

    # Applied tick with wrong version stays pending
    assert main(["tick", "--config", str(cfg), "--state-dir", str(state), "--apply"]) == 0
    capsys.readouterr()
    assert _get(state, watch_id).state == "active"
    assert _get(state, watch_id).check_count == 1
    assert not bh.sends

    # Upgrade version and advance next_check_at -> applied tick passes and delivers once
    ver_file.write_text("tool 2.0.0\n", encoding="utf-8")
    with store.write_transaction(state) as db:
        db.execute("UPDATE watches SET next_check_at = 0 WHERE watch_id = ?", (watch_id,))
    assert main(["tick", "--config", str(cfg), "--state-dir", str(state), "--apply"]) == 0
    capsys.readouterr()
    done = _get(state, watch_id)
    assert (done.state, done.verdict, done.delivery_state) == ("settled", "passed", "delivered")
    assert len(bh.sends) == 1
    assert "Installed version tool matched 2.0.0" in bh.sends[0][2]
    assert bh.sends[0][2].splitlines()[-1] == f"Key: slimemold-watch-{watch_id}-1"
    assert main(["watch", "show", watch_id]) == 0
    out = capsys.readouterr().out
    assert "Delivery: delivered (attempt=1, message=bh_000000000001)" in out
    assert "Delivery error:" not in out

    assert main(["watch", "show", watch_id, "--json"]) == 0
    delivery = json.loads(capsys.readouterr().out)["watch"]
    assert delivery["delivery_state"] == "delivered"
    assert delivery["delivery_attempt"] == 1
    assert delivery["delivery_errors"] == 1
    assert delivery["last_delivery_error"] is None
