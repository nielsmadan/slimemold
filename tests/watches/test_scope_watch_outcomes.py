import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_watch_scheduler import _BellhopDouble, _create, _env_setup, _get

from slimemold.scheduler.clock_io import Services
from slimemold.watches import checks, scheduler, store
from slimemold.watches.config import Settings


def test_held_notice_does_not_consume_only_delivery_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, settings, env = _env_setup(
        tmp_path, monkeypatch, watches_toml="max_deliveries_per_tick = 1\n"
    )
    held = _create(state, owner="alice", created_at=990, expires_at=1000)
    deliverable = _create(state, owner="bob", created_at=1001, expires_at=1200)
    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)
    for now in (1000.0, 1002.0, 1012.0, 1022.0):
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
            send_gate=lambda owner: "provider-held" if owner == "alice" else None,
        )
    assert _get(state, held.watch_id).delivery_errors == 0
    assert _get(state, deliverable.watch_id).delivery_state == "delivered"
    assert [owner for owner, _, _ in bellhop.sends] == ["bob"]


def test_watch_expiring_during_another_check_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, settings, env = _env_setup(tmp_path, monkeypatch, watches_toml="enabled = true\n")
    _create(state, target={"repo": "acme/widget", "pr": 1}, created_at=899, expires_at=1200)
    expires = _create(
        state, target={"repo": "acme/widget", "pr": 2}, created_at=900, expires_at=1001
    )
    wall = [1000.0]
    seen: list[object] = []
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=lambda: wall[0]))
    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)

    def check(
        _kind: str, target: dict[str, object], _cfg: Settings, **_kw: object
    ) -> checks.CheckResult:
        wall[0] = 1002.0
        seen.append(target["pr"])
        return checks.CheckResult("passed", "merged")

    scheduler.tick_watches(
        cfg,
        state,
        services=Services(env, frozenset({"alice", "bob"}), cfg.parent),
        settings=settings,
        service_env=env,
        as_clock=False,
        apply=True,
        check_fn=check,
        send_gate=lambda _: None,
    )
    assert (seen, _get(state, expires.watch_id).verdict) == ([1], "expired")


def test_inflight_expiry_truncation_vs_budget_deferral_vs_check_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, settings, env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            "check_timeout_seconds = 10\ntick_budget_seconds = 15\nmax_consecutive_errors = 3\n"
        ),
    )
    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)
    services = Services(env, frozenset({"alice"}), cfg.parent)

    # 1. Expiry truncation (until_expiry=3s < cfg_timeout=10s < budget=15s): settles as expired
    w_exp = _create(state, target={"repo": "acme/widget", "pr": 1}, created_at=900, expires_at=1003)
    seen_timeouts: list[float] = []

    def timeout_check(
        _kind: str, _target: dict[str, object], _cfg: Settings, **kw: object
    ) -> checks.CheckResult:
        seen_timeouts.append(float(kw["timeout_seconds"]))  # type: ignore[arg-type]
        raise checks.CheckTimeoutError

    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=settings,
        service_env=env,
        as_clock=False,
        apply=True,
        now_fn=lambda: 1000.0,
        monotonic=lambda: 50.0,
        check_fn=timeout_check,
        send_gate=lambda _: None,
    )
    assert seen_timeouts == [3.0]
    done_exp = _get(state, w_exp.watch_id)
    assert (done_exp.state, done_exp.verdict, done_exp.consecutive_errors) == (
        "settled",
        "expired",
        0,
    )

    # 2. Budget deferral (budget=4s < cfg_timeout=10s < until_expiry=100s): deferred, 0 errors
    w_bud = _create(state, target={"repo": "acme/widget", "pr": 2}, created_at=900, expires_at=1100)
    mono = iter([100.0, 111.0, 111.0, 111.0])
    seen_timeouts.clear()
    events = scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=settings,
        service_env=env,
        as_clock=False,
        apply=True,
        now_fn=lambda: 1000.0,
        monotonic=lambda: next(mono, 111.0),
        check_fn=timeout_check,
        send_gate=lambda _: None,
    )
    assert seen_timeouts == [4.0]
    still_bud = _get(state, w_bud.watch_id)
    assert (still_bud.state, still_bud.consecutive_errors) == ("active", 0)
    assert any(e.get("status") == "deferred-budget" for e in events)

    # 3. Normal check timeout (cfg_timeout=10s < budget=15s and < until_expiry=100s): records error
    seen_timeouts.clear()
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=settings,
        service_env=env,
        as_clock=False,
        apply=True,
        now_fn=lambda: 1000.0,
        monotonic=lambda: 200.0,
        check_fn=timeout_check,
        send_gate=lambda _: None,
    )
    assert seen_timeouts == [10.0]
    erred = _get(state, w_bud.watch_id)
    assert (erred.state, erred.consecutive_errors, erred.last_error) == ("active", 1, "timeout")


def test_release_missing_is_pending_but_missing_publication_evidence_is_an_error() -> None:
    def lookup(obj: object) -> checks.CheckResult:
        raw = json.dumps({"data": {"repository": {"release": obj}}}).encode()
        return checks._parse_release_reply("acme/widget", "v1.0.0", raw)

    assert lookup(None).outcome == "pending"
    assert (
        lookup(
            {
                "tagName": "v1.0.0",
                "isDraft": True,
                "publishedAt": None,
                "url": "https://github.com/acme/widget/releases/tag/v1.0.0",
            }
        ).outcome
        == "pending"
    )
    for bad in (
        {"tagName": "v1.0.0", "isDraft": False, "publishedAt": "2026-01-01T10:00:00+00:00"},
        {
            "tagName": "v1.0.0",
            "isDraft": False,
            "publishedAt": "2026-01-01T10:00:00+00:00",
            "url": None,
        },
        {
            "tagName": "v1.0.0",
            "isDraft": False,
            "publishedAt": "2026-01-01T10:00:00+00:00",
            "url": "https://github.com/other/repo/releases/tag/v1.0.0",
        },
        {
            "tagName": "v1.0.0",
            "isDraft": False,
            "publishedAt": None,
            "url": "https://github.com/acme/widget/releases/tag/v1.0.0",
        },
        {
            "tagName": "v1.0.0",
            "isDraft": False,
            "publishedAt": "2026-01-01T10:00:00",
            "url": "https://github.com/acme/widget/releases/tag/v1.0.0",
        },
    ):
        with pytest.raises(checks.CheckError):
            lookup(bad)


def test_removed_recipient_retires_live_watches_without_send_and_frees_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, settings, env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml="max_active_watches = 2\nmax_active_per_owner = 2\nmax_deliveries_per_tick = 1\n",
        recipients=("bob",),
    )
    w_active = _create(
        state, owner="alice", created_at=900, expires_at=2000, max_active=2, max_per_owner=2
    )
    w_notify = _create(
        state, owner="alice", created_at=901, expires_at=950, max_active=2, max_per_owner=2
    )
    with store.write_transaction(state) as db:
        store.persist_verdict(
            db,
            w_notify,
            verdict="passed",
            verdict_at=940,
            verdict_detail="PR merged",
            notice_body="notice",
            count_check=True,
        )
    # Registry is full while Alice's active + notifying rows remain live
    with pytest.raises(store.WatchCapacityError), store.write_transaction(state) as db:
        store.create_watch(
            db,
            owner="bob",
            kind="pr-merged",
            target={"repo": "acme/widget", "pr": 9},
            interval_seconds=10,
            created_at=960,
            expires_at=2000,
            max_active=2,
            max_per_owner=2,
            max_history=10,
        )

    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)
    checks_ran: list[str] = []

    def check_fn(kind: str, *_a: object, **_k: object) -> checks.CheckResult:
        checks_ran.append(kind)
        return checks.CheckResult("passed", "merged")

    scheduler.tick_watches(
        cfg,
        state,
        services=Services(env, frozenset({"bob"}), cfg.parent),
        settings=settings,
        service_env=env,
        as_clock=False,
        apply=True,
        now=1000.0,
        check_fn=check_fn,
    )
    assert checks_ran == []
    assert bellhop.sends == []
    retired_active = _get(state, w_active.watch_id)
    retired_notify = _get(state, w_notify.watch_id)
    assert (retired_active.state, retired_active.last_error) == ("cancelled", "recipient-removed")
    assert (retired_notify.state, retired_notify.verdict, retired_notify.delivery_state) == (
        "settled",
        "passed",
        "failed",
    )
    # Capacity is immediately freed for Bob
    bob_watch = _create(
        state, owner="bob", created_at=1001, expires_at=2000, max_active=2, max_per_owner=2
    )
    assert bob_watch.state == "active"


def test_github_builtins_fail_closed_when_service_token_absent(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    invoked = tmp_path / "gh-invoked"
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!/usr/bin/env python3\nimport pathlib\npathlib.Path({str(invoked)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    fake_home = tmp_path / "home"
    (fake_home / ".config/gh").mkdir(parents=True)
    (fake_home / ".config/gh/hosts.yml").write_text("github.com:\n  oauth_token: ambient\n")
    svc_env = {
        "HOME": str(fake_home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "LANG": "en_US.UTF-8",
    }
    cfg = Settings(allowed_repos=frozenset({"acme/widget"}))
    post_calls: list[bytes] = []

    def fail_post(body: bytes, _token: str, *, timeout: float = 10) -> bytes:
        del timeout
        post_calls.append(body)
        raise AssertionError("network post must not be called without service token")

    for kind, target in (
        ("pr-merged", {"repo": "acme/widget", "pr": 1}),
        ("release-published", {"repo": "acme/widget", "tag": "v1.0.0"}),
    ):
        for token_env in (None, {}, {"GH_TOKEN_OTHER": "tok"}):
            res = checks.evaluate_watch(
                kind,
                target,
                cfg,
                service_env=svc_env,
                token_env=token_env,
                timeout_seconds=5.0,
                post_fn=fail_post,
            )
            assert res.outcome == "error"
            assert res.error_code == "missing_token"
    assert not invoked.exists()
    assert not post_calls


_WAKE_BELLHOP_SCRIPT = """#!/usr/bin/env python3
import json, sqlite3, subprocess, sys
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
        if "--wake" in args:
            subprocess.run([__RECEIVER__, mid, agent, body], check=True)
        row = conn.execute("SELECT id, sender, agent, body, state FROM messages WHERE key=?", (key,)).fetchone()
    msg = {
        "id": row[0],
        "key": key,
        "sender": row[1],
        "state": row[4],
        "route": "launch",
        "detail": None,
        "target": {"kind": "agent", "agent": row[2]},
    }
    print(json.dumps({"schema_version": 1, "status": "ok", "warnings": [], "message": msg}))
elif args[0] == "status":
    mid = args[1]
    row = conn.execute("SELECT id, key, sender, agent, state FROM messages WHERE id=?", (mid,)).fetchone()
    msgs = (
        []
        if row is None
        else [
            {
                "id": row[0],
                "key": row[1],
                "sender": row[2],
                "state": row[4],
                "route": "launch",
                "detail": None,
                "target": {"kind": "agent", "agent": row[3]},
            }
        ]
    )
    print(json.dumps({"schema_version": 1, "status": "ok", "warnings": [], "messages": msgs}))
else:
    raise SystemExit(2)
"""


def test_absent_poster_wake_receiver_fixture_reaches_terminal_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bh_db = tmp_path / "wake-bellhop.sqlite"
    received_log = tmp_path / "received.jsonl"
    bin_dir = tmp_path / "wake-bin"
    bin_dir.mkdir()
    receiver = bin_dir / "receiver-fixture"
    receiver_src = (
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sqlite3, sys\n"
        "mid, agent, body = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "with pathlib.Path(__LOG__).open('a') as f:\n"
        "    f.write(json.dumps({'id': mid, 'agent': agent, 'body': body}) + '\\n')\n"
        "conn = sqlite3.connect(__DB__)\n"
        "conn.execute(\"UPDATE messages SET state = 'confirmed' WHERE id = ?\", (mid,))\n"
        "conn.commit()\n"
    )
    receiver.write_text(
        receiver_src.replace("__LOG__", repr(str(received_log))).replace(
            "__DB__", repr(str(bh_db))
        ),
        encoding="utf-8",
    )
    receiver.chmod(0o755)
    bh_bin = bin_dir / "bellhop"
    bh_bin.write_text(
        _WAKE_BELLHOP_SCRIPT.replace("__DB__", repr(str(bh_db))).replace(
            "__RECEIVER__", repr(str(receiver))
        ),
        encoding="utf-8",
    )
    bh_bin.chmod(0o755)

    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml='allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\n',
        recipients=("alice",),
    )
    private_env = {**svc_env, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    watch = _create(state, owner="alice", created_at=1000, expires_at=5000)

    scheduler.tick_watches(
        cfg,
        state,
        services=Services(private_env, frozenset({"alice"}), cfg.parent),
        settings=sync_settings,
        service_env=private_env,
        as_clock=False,
        apply=True,
        now=1001.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "PR acme/widget#1 merged"),
    )
    settled = _get(state, watch.watch_id)
    assert (settled.state, settled.verdict, settled.delivery_state) == (
        "settled",
        "passed",
        "delivered",
    )
    deliveries = [
        json.loads(line) for line in received_log.read_text(encoding="utf-8").splitlines()
    ]
    assert len(deliveries) == 1
    assert deliveries[0]["agent"] == "alice"
    assert watch.watch_id in deliveries[0]["body"]
    with closing(sqlite3.connect(bh_db)) as conn:
        rows = conn.execute("SELECT id, state FROM messages").fetchall()
    assert rows == [("bh_000000000001", "confirmed")]


@pytest.mark.parametrize(
    "detail",
    ["outcome unknown", "outcome unknown; launch check timed out"],
)
def test_sent_outcome_unknown_never_resends_or_claims_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detail: str
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\nmax_delivery_attempts = 2\n'
        ),
        recipients=("alice",),
    )
    watch = _create(state, owner="alice", created_at=1000, expires_at=5000)
    calls: list[tuple[str, ...]] = []

    def fake_call(_self: Services, *args: str, timeout: float = 12) -> dict[str, object]:
        del timeout
        calls.append(args)
        msg = {
            "id": "bh_abcdef012345",
            "key": f"slimemold-watch-{watch.watch_id}-1",
            "sender": "slimemold-clock",
            "state": "sent",
            "detail": detail,
            "target": {"kind": "agent", "agent": "alice"},
        }
        if args[:2] == ("bellhop", "send"):
            return {"status": "ok", "warnings": [], "message": msg}
        if args[:2] == ("bellhop", "status"):
            return {"status": "ok", "warnings": [], "messages": [msg]}
        raise AssertionError(args)

    monkeypatch.setattr(Services, "call", fake_call)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)

    # Tick 1: initial send gets sent + outcome unknown -> stays notifying/waiting tied to stored ID
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1001.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "PR merged"),
    )
    w1 = _get(state, watch.watch_id)
    assert (w1.state, w1.delivery_state, w1.delivery_message_id, w1.delivery_attempt) == (
        "notifying",
        "waiting",
        "bh_abcdef012345",
        1,
    )

    # Tick 2 & Tick 3: polls bellhop status on the stored ID, never calls send again,
    # and retires explicitly as unconfirmed once max_delivery_attempts polls elapse
    for ts in (1015.0, 1030.0):
        scheduler.tick_watches(
            cfg,
            state,
            services=services,
            settings=sync_settings,
            service_env=svc_env,
            as_clock=False,
            apply=True,
            now=ts,
        )
    w_end = _get(state, watch.watch_id)
    assert (
        w_end.state,
        w_end.delivery_state,
        w_end.delivery_message_id,
        w_end.delivery_attempt,
    ) == (
        "settled",
        "unconfirmed",
        "bh_abcdef012345",
        1,
    )
    assert sum(1 for c in calls if c[:2] == ("bellhop", "send")) == 1
    assert sum(1 for c in calls if c[:2] == ("bellhop", "status")) == 2


def test_sent_outcome_unknown_upgrades_to_delivered_if_later_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml='allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\n',
        recipients=("alice",),
    )
    watch = _create(state, owner="alice", created_at=1000, expires_at=5000)
    calls: list[tuple[str, ...]] = []

    def fake_call(_self: Services, *args: str, timeout: float = 12) -> dict[str, object]:
        del timeout
        calls.append(args)
        if args[:2] == ("bellhop", "send"):
            return {
                "status": "ok",
                "warnings": [],
                "message": {
                    "id": "bh_abcdef012346",
                    "key": f"slimemold-watch-{watch.watch_id}-1",
                    "sender": "slimemold-clock",
                    "state": "sent",
                    "detail": "outcome unknown",
                    "target": {"kind": "agent", "agent": "alice"},
                },
            }
        return {
            "status": "ok",
            "warnings": [],
            "messages": [
                {
                    "id": "bh_abcdef012346",
                    "key": f"slimemold-watch-{watch.watch_id}-1",
                    "sender": "slimemold-clock",
                    "state": "confirmed",
                    "detail": None,
                    "target": {"kind": "agent", "agent": "alice"},
                }
            ],
        }

    monkeypatch.setattr(Services, "call", fake_call)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1001.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "PR merged"),
    )
    assert _get(state, watch.watch_id).delivery_state == "waiting"

    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1015.0,
    )
    settled = _get(state, watch.watch_id)
    assert (settled.state, settled.delivery_state, settled.delivery_message_id) == (
        "settled",
        "delivered",
        "bh_abcdef012346",
    )
    assert sum(1 for c in calls if c[:2] == ("bellhop", "send")) == 1
