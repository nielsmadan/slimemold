import json
import os
import time
from pathlib import Path

import pytest
from test_watch_scheduler import _BellhopDouble, _create, _env_setup, _get

from slimemold.cli import main
from slimemold.commands import common as _common
from slimemold.commands import poll as poll_cmd
from slimemold.commands import poll_rounds
from slimemold.config import service_policy
from slimemold.config.sync import load_settings
from slimemold.reviews import github
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.runtime.events import STDOUT
from slimemold.scheduler.clock_io import JSON, ServiceError, Services
from slimemold.watches import checks, scheduler, store


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _setup_split_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ver_script: Path,
    watches_extra: str = "",
) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    cfg_home = tmp_path / "config"
    state_home = tmp_path / "state"
    sm_cfg = cfg_home / "slimemold"
    bh_cfg = cfg_home / "bellhop"
    sm_cfg.mkdir(parents=True, mode=0o700)
    bh_cfg.mkdir(parents=True, mode=0o700)
    agents_dir = tmp_path / "agents"
    (agents_dir / "alice").mkdir(parents=True)
    (agents_dir / "alice" / "agent.toml").write_text(
        'harness = "pi"\nmodel = "provider/m"\neffort = "high"\n', encoding="utf-8"
    )
    schedule_file = tmp_path / "schedule.jsonl"
    schedule_file.write_text("", encoding="utf-8")
    (bh_cfg / "config.toml").write_text("", encoding="utf-8")
    config_path = sm_cfg / "config.toml"
    config_path.write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "wrappers"}"\n'
        f'bellhop_config = "{bh_cfg / "config.toml"}"\n'
        f'default_cwd = "{tmp_path}"\n'
        f'schedule_file = "{schedule_file}"\n'
        'clock_recipients = ["alice"]\n'
        "[homes]\n"
        f'pi = "{tmp_path / "pi-home"}"\n',
        encoding="utf-8",
    )
    (sm_cfg / "poll.toml").write_text(
        'dev = "bot-dev"\n'
        'maintainer = "maint"\n'
        'alerts_room = "alerts"\n\n'
        '[repo."acme/widget"]\n'
        'lead = "alice"\n'
        'review = "author"\n',
        encoding="utf-8",
    )
    (sm_cfg / "watches.toml").write_text(
        "enabled = true\n"
        "min_interval_seconds = 10\n"
        "max_interval_seconds = 3600\n"
        "default_interval_seconds = 10\n"
        "max_ttl_seconds = 86400\n"
        "retry_delay_seconds = 10\n"
        "max_delivery_attempts = 2\n"
        'allowed_repos = ["acme/widget"]\n'
        f"{watches_extra}"
        f'[version_sources.demo]\ncommand = ["{ver_script}", "--version"]\nprefix = "demo "\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    return config_path, state_home / "slimemold" / "clock", home


def _stub_ordinary_poll(monkeypatch: pytest.MonkeyPatch, *, calls: list[str]) -> None:
    def _ordinary(*_a: object, **_k: object) -> tuple[int, bool]:
        calls.append("ordinary")
        return 0, False

    def _flag(name: str) -> object:
        def _run(*_a: object, **_k: object) -> bool:
            calls.append(name)
            return False

        return _run

    def _task(*_a: object, **_k: object) -> None:
        calls.append("task")

    monkeypatch.setattr(poll_cmd, "ordinary_round", _ordinary)
    monkeypatch.setattr(poll_cmd, "waiting_round", _flag("waiting"))
    monkeypatch.setattr(poll_rounds, "run_idle_round", _flag("idle"))
    monkeypatch.setattr(poll_rounds, "task_round", _task)
    monkeypatch.setattr(poll_rounds, "run_stale_round", _flag("stale"))
    monkeypatch.setattr(poll_rounds, "run_owner_rounds", _flag("owners"))


def _fake_github_watch_post(
    poll_order: list[str], graphql_seen: list[tuple[str, str]]
) -> checks.GraphQLPost:
    def fake_post(body: bytes, seen_tok: str, *, timeout: float = 10) -> bytes:
        assert timeout > 0
        req = json.loads(body.decode("utf-8"))
        poll_order.append("watch-graphql")
        graphql_seen.append((seen_tok, str(req["query"])))
        if "pullRequest(" in str(req["query"]):
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "url": "https://github.com/acme/widget/pull/11",
                                "state": "MERGED",
                                "mergeCommit": {"oid": "b" * 40},
                                "mergedAt": "2026-12-27T12:00:00Z",
                            }
                        }
                    }
                }
            ).encode("utf-8")
        return json.dumps(
            {
                "data": {
                    "repository": {
                        "release": {
                            "tagName": "v1.0.0",
                            "isDraft": False,
                            "publishedAt": "2026-12-27T12:00:00Z",
                            "url": "https://github.com/acme/widget/releases/tag/v1.0.0",
                        }
                    }
                }
            }
        ).encode("utf-8")

    return fake_post


def test_real_split_entrypoints_tick_without_gh_or_tokens_and_poll_with_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ver_out = tmp_path / "ver.txt"
    ver_env_dump = tmp_path / "ver-env.json"
    ver_script = _write_exec(
        tmp_path / "demo-ver",
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        f"pathlib.Path({str(ver_env_dump)!r}).write_text(json.dumps(dict(os.environ)))\n"
        f"sys.stdout.write(pathlib.Path({str(ver_out)!r}).read_text())\n",
    )
    ver_out.write_text("demo 1.0.0\n", encoding="utf-8")
    _cfg, state, _home = _setup_split_env(tmp_path, monkeypatch, ver_script=ver_script)

    now = int(time.time())
    w_pr = _create(
        state,
        owner="alice",
        kind="pr-merged",
        target={"repo": "acme/widget", "pr": 11},
        interval=10,
        created_at=now - 20,
        expires_at=now + 600,
    )
    w_rel = _create(
        state,
        owner="alice",
        kind="release-published",
        target={"repo": "acme/widget", "tag": "v1.0.0"},
        interval=10,
        created_at=now - 19,
        expires_at=now + 600,
    )
    w_ver = _create(
        state,
        owner="alice",
        kind="installed-version",
        target={"source": "demo", "version": "2.0.0"},
        interval=10,
        created_at=now - 18,
        expires_at=now + 600,
    )

    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)
    poll_order: list[str] = []
    _stub_ordinary_poll(monkeypatch, calls=poll_order)
    graphql_seen: list[tuple[str, str]] = []
    monkeypatch.setattr(github, "post", _fake_github_watch_post(poll_order, graphql_seen))

    # 1. Tick runs with PATH without gh and without any GH_TOKEN*: evaluates installed-version only
    minimal_path = tmp_path / "no-gh-bin"
    minimal_path.mkdir()
    monkeypatch.setenv("PATH", f"{minimal_path}:/usr/bin:/bin")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN_ACME", raising=False)

    assert main(["tick", "--apply"]) == 0
    assert "dummy-poll-token" not in capsys.readouterr().out
    assert not graphql_seen
    assert _get(state, w_ver.watch_id).check_count == 1
    assert (_get(state, w_pr.watch_id).check_count, _get(state, w_rel.watch_id).check_count) == (
        0,
        0,
    )
    ver_seen_env = json.loads(ver_env_dump.read_text(encoding="utf-8"))
    assert "GH_TOKEN" not in ver_seen_env and "GH_TOKEN_ACME" not in ver_seen_env

    # 2. Poll without --apply (preview) never evaluates or mutates watches
    monkeypatch.setenv("GH_TOKEN_ACME", "dummy-poll-token")
    monkeypatch.setattr(poll_cmd, "run_poll", lambda *_a, **_k: 0)
    assert main(["poll"]) == 0
    capsys.readouterr()
    assert not graphql_seen and _get(state, w_pr.watch_id).check_count == 0

    # 3. Applied poll with dummy token runs watches AFTER ordinary poll work and NEVER calls Bellhop
    assert main(["poll", "--apply"]) == 0
    assert "dummy-poll-token" not in capsys.readouterr().out
    assert poll_order[:6] == ["ordinary", "waiting", "idle", "task", "stale", "owners"]
    assert poll_order[6:] == ["watch-graphql", "watch-graphql"]
    assert [tok for tok, _ in graphql_seen] == ["dummy-poll-token", "dummy-poll-token"]
    assert not bellhop.sends
    assert (_get(state, w_pr.watch_id).state, _get(state, w_pr.watch_id).verdict) == (
        "notifying",
        "passed",
    )
    assert (_get(state, w_rel.watch_id).state, _get(state, w_rel.watch_id).verdict) == (
        "notifying",
        "passed",
    )
    assert _get(state, w_ver.watch_id).check_count == 1

    # 4. Next tick (no tokens, no gh) delivers both GitHub verdicts and installed-version
    monkeypatch.delenv("GH_TOKEN_ACME", raising=False)
    ver_out.write_text("demo 2.0.0\n", encoding="utf-8")
    with store.write_transaction(state) as db:
        db.execute("UPDATE watches SET next_check_at = 0 WHERE watch_id = ?", (w_ver.watch_id,))
    assert main(["tick", "--apply"]) == 0
    capsys.readouterr()
    assert len(bellhop.sends) == 3
    for wid in (w_pr.watch_id, w_rel.watch_id, w_ver.watch_id):
        done = _get(state, wid)
        assert (done.state, done.verdict, done.delivery_state) == ("settled", "passed", "delivered")


def test_stage_eligible_kind_filtering_prevents_cross_kind_starvation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml='allowed_repos = ["acme/widget"]\nmax_checks_per_tick = 1\n',
    )
    # Older GitHub watch, newer installed-version watch
    w_gh = _create(
        state,
        owner="alice",
        kind="pr-merged",
        target={"repo": "acme/widget", "pr": 1},
        created_at=900,
        expires_at=2000,
    )
    w_loc = _create(
        state,
        owner="alice",
        kind="installed-version",
        target={"source": "demo", "version": "1.0.0"},
        created_at=910,
        expires_at=2000,
    )
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)
    seen: list[str] = []

    def check(kind: str, *_a: object, **_k: object) -> checks.CheckResult:
        seen.append(kind)
        return checks.CheckResult("pending", "still waiting")

    # Tick with max_checks_per_tick=1 filters LOCAL_KINDS before limit -> evaluates w_loc, not w_gh
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        token_env=None,
        as_clock=False,
        apply=True,
        kinds=store.LOCAL_KINDS,
        now=1000.0,
        check_fn=check,
    )
    assert seen == ["installed-version"]
    assert _get(state, w_loc.watch_id).check_count == 1
    assert _get(state, w_gh.watch_id).check_count == 0

    # Reverse order: older installed-version, newer release-published -> poll evaluates GitHub only
    w_rel = _create(
        state,
        owner="alice",
        kind="release-published",
        target={"repo": "acme/widget", "tag": "v1.0.0"},
        created_at=920,
        expires_at=2000,
    )
    with store.write_transaction(state) as db:
        db.execute("UPDATE watches SET last_checked_at = 0, next_check_at = 900")
    seen.clear()
    scheduler.poll_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        token_env={"GH_TOKEN_ACME": "dummy"},
        as_clock=False,
        now=1001.0,
        check_fn=check,
    )
    assert seen == ["pr-merged"]
    assert _get(state, w_gh.watch_id).check_count == 1
    assert _get(state, w_rel.watch_id).check_count == 0
    assert _get(state, w_loc.watch_id).check_count == 1


def test_poll_tail_budget_skips_without_charge_and_ttl_crossing_sends_on_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path, monkeypatch, watches_toml='allowed_repos = ["acme/widget"]\n'
    )
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)

    # 1. Zero remaining budget in poll skips without touching state or charging errors
    w_skip = _create(state, owner="alice", created_at=900, expires_at=1200)
    ran: list[str] = []

    def record_check(kind: str, *_a: object, **_kw: object) -> checks.CheckResult:
        ran.append(kind)
        return checks.CheckResult("passed", "ok")

    scheduler.poll_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        token_env={"GH_TOKEN_ACME": "dummy"},
        as_clock=False,
        budget_seconds=0.0,
        now=1000.0,
        check_fn=record_check,
    )
    assert ran == []
    assert _get(state, w_skip.watch_id).check_count == 0
    assert _get(state, w_skip.watch_id).consecutive_errors == 0

    # 2. Already-expired watch is skipped by poll, expired + delivered by next tick
    w_old = _create(state, owner="alice", created_at=900, expires_at=999)
    # 3. Watch whose check crosses TTL during poll records expired (never passed), sends on tick
    w_cross = _create(state, owner="alice", created_at=901, expires_at=1001)
    wall = [1000.0]

    def crossing_check(*_a: object, **kw: object) -> checks.CheckResult:
        if kw["timeout_seconds"] == 1.0:
            wall[0] = 1001.5
            return checks.CheckResult("passed", "too late")
        return checks.CheckResult("pending", "still open")

    scheduler.poll_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        token_env={"GH_TOKEN_ACME": "dummy"},
        as_clock=False,
        now_fn=lambda: wall[0],
        check_fn=crossing_check,
    )
    assert not bellhop.sends  # poll never sends
    assert _get(state, w_old.watch_id).state == "active"  # poll leaves pre-expired for tick
    assert (_get(state, w_cross.watch_id).state, _get(state, w_cross.watch_id).verdict) == (
        "notifying",
        "expired",
    )

    # Next tick expires w_old and delivers both w_old and w_cross as expired
    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        token_env=None,
        as_clock=False,
        apply=True,
        kinds=store.LOCAL_KINDS,
        now=1002.0,
    )
    assert len(bellhop.sends) == 2
    assert all("Outcome: expired" in body for _, _, body in bellhop.sends)
    assert (_get(state, w_old.watch_id).state, _get(state, w_old.watch_id).verdict) == (
        "settled",
        "expired",
    )
    assert (_get(state, w_cross.watch_id).state, _get(state, w_cross.watch_id).verdict) == (
        "settled",
        "expired",
    )


def test_poll_tail_helper_skips_when_deadline_spent_or_no_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ver_script = _write_exec(tmp_path / "ver", "#!/bin/sh\necho demo 1.0.0\n")
    cfg, state, home = _setup_split_env(tmp_path, monkeypatch, ver_script=ver_script)
    w = _create(state, owner="alice", created_at=900, expires_at=5000)
    loaded = load_settings(cfg, account_home=home)
    services = Services(
        {"HOME": str(home), "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8"},
        frozenset({"alice"}),
        cfg.parent,
    )
    poll_settings = load_poll(cfg.with_name("poll.toml"))
    assert poll_settings is not None
    paths = _common.ClockPaths(home, cfg.parent.parent, state, dict(services.env))
    delivery = _common.PollDelivery(poll_settings, services, (), paths, False, [])
    called: list[str] = []

    def fake_poll_watches(*_a: object, **_k: object) -> list[dict[str, object]]:
        called.append("called")
        return []

    monkeypatch.setattr(scheduler, "poll_watches", fake_poll_watches)
    # Expired poll_deadline -> skipped without calling poll_watches
    poll_cmd._poll_watches_tail(
        cfg, loaded, delivery, policy=None, sink=STDOUT, poll_deadline=time.monotonic() - 1.0
    )
    # Missing sync settings -> skipped without calling poll_watches
    poll_cmd._poll_watches_tail(
        cfg, None, delivery, policy=None, sink=STDOUT, poll_deadline=time.monotonic() + 30.0
    )
    assert called == []
    assert _get(state, w.watch_id).check_count == 0


def test_read_receipt_settles_delivered_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path, monkeypatch, watches_toml='allowed_repos = ["acme/widget"]\n'
    )
    w_direct = _create(state, owner="alice", created_at=900, expires_at=5000)
    w_status = _create(state, owner="alice", created_at=901, expires_at=5000)
    calls: list[tuple[str, ...]] = []

    def fake_call(_self: Services, *args: str, timeout: float = 12) -> JSON:
        del timeout
        calls.append(args)
        if args[:2] == ("bellhop", "send"):
            key = args[args.index("--key") + 1]
            if w_direct.watch_id in key:
                return {
                    "status": "ok",
                    "warnings": [],
                    "message": {
                        "id": "bh_111111111111",
                        "key": key,
                        "sender": "slimemold-clock",
                        "state": "read",
                        "detail": None,
                        "target": {"kind": "agent", "agent": "alice"},
                    },
                }
            return {
                "status": "ok",
                "warnings": [],
                "message": {
                    "id": "bh_222222222222",
                    "key": key,
                    "sender": "slimemold-clock",
                    "state": "pending",
                    "detail": None,
                    "target": {"kind": "agent", "agent": "alice"},
                },
            }
        return {
            "status": "ok",
            "warnings": [],
            "messages": [
                {
                    "id": "bh_222222222222",
                    "key": f"slimemold-watch-{w_status.watch_id}-1",
                    "sender": "slimemold-clock",
                    "state": "read",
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
        now=1000.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "ok"),
    )
    d1 = _get(state, w_direct.watch_id)
    assert (d1.state, d1.delivery_state, d1.delivery_message_id, d1.delivery_attempt) == (
        "settled",
        "delivered",
        "bh_111111111111",
        1,
    )
    assert _get(state, w_status.watch_id).delivery_state == "waiting"

    scheduler.tick_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        as_clock=False,
        apply=True,
        now=1400.0,
    )
    d2 = _get(state, w_status.watch_id)
    assert (d2.state, d2.delivery_state, d2.delivery_message_id, d2.delivery_attempt) == (
        "settled",
        "delivered",
        "bh_222222222222",
        1,
    )
    assert sum(1 for c in calls if c[:2] == ("bellhop", "send")) == 2


@pytest.mark.parametrize("stuck_state", ["pending", "sending"])
def test_pending_and_sending_exhaustion_retire_unconfirmed_without_new_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stuck_state: str
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\nmax_delivery_attempts = 2\n'
        ),
    )
    watch = _create(state, owner="alice", created_at=900, expires_at=5000)
    calls: list[tuple[str, ...]] = []

    def fake_call(_self: Services, *args: str, timeout: float = 12) -> JSON:
        del timeout
        calls.append(args)
        msg = {
            "id": "bh_333333333333",
            "key": f"slimemold-watch-{watch.watch_id}-1",
            "sender": "slimemold-clock",
            "state": stuck_state,
            "detail": None,
            "target": {"kind": "agent", "agent": "alice"},
        }
        if args[:2] == ("bellhop", "send"):
            return {"status": "ok", "warnings": [], "message": msg}
        return {"status": "ok", "warnings": [], "messages": [msg]}

    monkeypatch.setattr(Services, "call", fake_call)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    for ts in (1000.0, 1020.0, 1040.0):
        scheduler.tick_watches(
            cfg,
            state,
            services=services,
            settings=sync_settings,
            service_env=svc_env,
            as_clock=False,
            apply=True,
            now=ts,
            check_fn=lambda *_a, **_k: checks.CheckResult("passed", "ok"),
        )
    final = _get(state, watch.watch_id)
    assert (
        final.state,
        final.verdict,
        final.delivery_state,
        final.delivery_message_id,
        final.delivery_attempt,
    ) == ("settled", "passed", "unconfirmed", "bh_333333333333", 1)
    assert sum(1 for c in calls if c[:2] == ("bellhop", "send")) == 1
    assert sum(1 for c in calls if c[:2] == ("bellhop", "status")) == 2


def _setup_as_clock_split_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, watches_extra: str = ""
) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    cfg_home = home / ".config"
    state_dir = home / ".local" / "state" / "slimemold" / "clock"
    sm_cfg = cfg_home / "slimemold"
    bh_cfg = cfg_home / "bellhop"
    sm_cfg.mkdir(parents=True, mode=0o700)
    bh_cfg.mkdir(parents=True, mode=0o700)
    agents_dir = tmp_path / "agents"
    (agents_dir / "alice").mkdir(parents=True)
    (agents_dir / "alice" / "agent.toml").write_text(
        'harness = "pi"\nmodel = "provider/m"\neffort = "high"\n', encoding="utf-8"
    )
    schedule_file = tmp_path / "schedule.jsonl"
    schedule_file.write_text("", encoding="utf-8")
    (bh_cfg / "config.toml").write_text("", encoding="utf-8")
    (sm_cfg / "config.toml").write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "wrappers"}"\n'
        f'bellhop_config = "{bh_cfg / "config.toml"}"\n'
        f'default_cwd = "{tmp_path}"\n'
        f'schedule_file = "{schedule_file}"\n'
        'clock_recipients = ["alice"]\n'
        "[homes]\n"
        f'pi = "{tmp_path / "pi-home"}"\n',
        encoding="utf-8",
    )
    (sm_cfg / "poll.toml").write_text(
        'dev = "bot-dev"\n'
        'maintainer = "maint"\n'
        'alerts_room = "alerts"\n\n'
        '[repo."acme/widget"]\n'
        'lead = "alice"\n'
        'review = "author"\n',
        encoding="utf-8",
    )
    (sm_cfg / "watches.toml").write_text(
        "enabled = true\n"
        "min_interval_seconds = 10\n"
        "max_interval_seconds = 3600\n"
        "default_interval_seconds = 10\n"
        "max_ttl_seconds = 86400\n"
        "retry_delay_seconds = 10\n"
        "max_consecutive_errors = 2\n"
        "max_checks_per_tick = 1\n"
        'allowed_repos = ["acme/widget", "beta/tool"]\n'
        f"{watches_extra}",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(frozenset({"alice"}), None),
    )
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "ok"),
    )
    monkeypatch.setattr(_common, "installed_paths", lambda _paths: None)
    return sm_cfg / "config.toml", state_dir


def test_poll_as_clock_missing_empty_invalid_token_defers_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cfg, state = _setup_as_clock_split_env(tmp_path, monkeypatch)
    now = int(time.time())
    watch = _create(
        state,
        owner="alice",
        kind="pr-merged",
        target={"repo": "acme/widget", "pr": 11},
        interval=10,
        created_at=now - 20,
        expires_at=now + 600,
    )
    bellhop = _BellhopDouble()
    bellhop.install(monkeypatch)
    poll_order: list[str] = []
    _stub_ordinary_poll(monkeypatch, calls=poll_order)
    graphql_seen: list[tuple[str, str]] = []
    monkeypatch.setattr(github, "post", _fake_github_watch_post(poll_order, graphql_seen))

    malformed_val = "bad auth value!"
    scenarios: tuple[tuple[str, dict[str, str], str], ...] = (
        ("absent", {}, "missing_token"),
        ("empty", {"GH_TOKEN_ACME": "", "GH_TOKEN": ""}, "missing_token"),
        ("invalid", {"GH_TOKEN_ACME": malformed_val, "GH_TOKEN": ""}, "invalid_token"),
    )
    for _label, env_patch, expected_reason in scenarios:
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN_ACME", raising=False)
        for key, value in env_patch.items():
            monkeypatch.setenv(key, value)
        assert main(["poll", "--apply", "--as-clock"]) == 0
        captured = capsys.readouterr()
        assert malformed_val not in captured.out and malformed_val not in captured.err
        assert not graphql_seen
        events = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
        deferred = [ev for ev in events if ev.get("status") == "deferred-authority"]
        assert len(deferred) == 1
        assert deferred[0]["reason"] == expected_reason
        current = _get(state, watch.watch_id)
        assert (
            current.state,
            current.verdict,
            current.check_count,
            current.consecutive_errors,
            current.last_error,
        ) == ("active", None, 0, 0, None)

    # Restoring a valid token before TTL allows the same watch to pass and tick delivers it
    monkeypatch.setenv("GH_TOKEN_ACME", "restored-dummy-tok")
    assert main(["poll", "--apply", "--as-clock"]) == 0
    captured = capsys.readouterr()
    assert "restored-dummy-tok" not in captured.out and "restored-dummy-tok" not in captured.err
    assert len(graphql_seen) == 1
    assert (_get(state, watch.watch_id).state, _get(state, watch.watch_id).verdict) == (
        "notifying",
        "passed",
    )
    assert not bellhop.sends

    monkeypatch.delenv("GH_TOKEN_ACME", raising=False)
    assert main(["tick", "--apply", "--as-clock"]) == 0
    capsys.readouterr()
    done = _get(state, watch.watch_id)
    assert (done.state, done.verdict, done.delivery_state) == ("settled", "passed", "delivered")
    assert len(bellhop.sends) == 1


def test_unauthorized_repo_does_not_starve_authorized_and_http_errors_stay_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget", "beta/tool"]\n'
            "max_checks_per_tick = 1\n"
            "max_consecutive_errors = 2\n"
        ),
    )
    w_no_auth = _create(
        state,
        owner="alice",
        kind="pr-merged",
        target={"repo": "beta/tool", "pr": 1},
        created_at=900,
        expires_at=5000,
    )
    w_auth = _create(
        state,
        owner="alice",
        kind="pr-merged",
        target={"repo": "acme/widget", "pr": 11},
        created_at=901,
        expires_at=5000,
    )
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)
    poll_order: list[str] = []
    graphql_seen: list[tuple[str, str]] = []
    monkeypatch.setattr(github, "post", _fake_github_watch_post(poll_order, graphql_seen))

    events = scheduler.poll_watches(
        cfg,
        state,
        services=services,
        settings=sync_settings,
        service_env=svc_env,
        token_env={"GH_TOKEN_ACME": "valid-acme-tok", "GH_TOKEN_BETA": ""},
        as_clock=False,
        now=1000.0,
    )
    assert any(
        ev.get("watch_id") == w_no_auth.watch_id
        and ev.get("status") == "deferred-authority"
        and ev.get("reason") == "missing_token"
        for ev in events
    )
    assert (_get(state, w_no_auth.watch_id).check_count, _get(state, w_no_auth.watch_id).state) == (
        0,
        "active",
    )
    assert (_get(state, w_auth.watch_id).state, _get(state, w_auth.watch_id).verdict) == (
        "notifying",
        "passed",
    )
    assert len(graphql_seen) == 1

    # Legitimate attempted HTTP refusal still counts errors and settles failed at limit
    w_http_err = _create(
        state,
        owner="alice",
        kind="pr-merged",
        target={"repo": "acme/widget", "pr": 12},
        interval=10,
        created_at=902,
        expires_at=5000,
    )

    def fail_403(_body: bytes, _tok: str, *, timeout: float = 10) -> bytes:
        del timeout
        raise ValueError("GitHub refused the query with HTTP 403")

    monkeypatch.setattr(github, "post", fail_403)
    for ts in (1010.0, 1025.0):
        scheduler.poll_watches(
            cfg,
            state,
            services=services,
            settings=sync_settings,
            service_env=svc_env,
            token_env={"GH_TOKEN_ACME": "valid-acme-tok"},
            as_clock=False,
            now=ts,
        )
    failed = _get(state, w_http_err.watch_id)
    assert (failed.state, failed.verdict, failed.consecutive_errors, failed.last_error) == (
        "notifying",
        "failed",
        2,
        "github_refused",
    )


@pytest.mark.parametrize("status_mode", ["transport_error", "empty_messages", "pre_reserved"])
def test_known_id_receipt_lookup_exhaustion_settles_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_mode: str
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\nmax_delivery_attempts = 2\n'
        ),
    )
    watch = _create(state, owner="alice", created_at=900, expires_at=5000)
    calls: list[tuple[str, ...]] = []
    expected_key = f"slimemold-watch-{watch.watch_id}-1"

    def fake_call(_self: Services, *args: str, timeout: float = 12) -> JSON:
        del timeout
        calls.append(args)
        if args[:2] == ("bellhop", "send"):
            return {
                "status": "ok",
                "warnings": [],
                "message": {
                    "id": "bh_444444444444",
                    "key": expected_key,
                    "sender": "slimemold-clock",
                    "state": "pending",
                    "detail": None,
                    "target": {"kind": "agent", "agent": "alice"},
                },
            }
        if status_mode == "transport_error":
            raise ServiceError("bellhop status failed")
        return {"status": "ok", "warnings": [], "messages": []}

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
        now=1000.0,
        check_fn=lambda *_a, **_k: checks.CheckResult("passed", "ok"),
    )
    assert _get(state, watch.watch_id).delivery_message_id == "bh_444444444444"

    if status_mode == "pre_reserved":
        with store.write_transaction(state) as db:
            store.reserve_delivery_error(db, watch.watch_id, 1010, 1020)
            store.reserve_delivery_error(db, watch.watch_id, 1015, 1020)
        scheduler.tick_watches(
            cfg,
            state,
            services=services,
            settings=sync_settings,
            service_env=svc_env,
            as_clock=False,
            apply=True,
            now=1025.0,
        )
        expected_status_calls = 0
    else:
        for ts in (1020.0, 1050.0):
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
        expected_status_calls = 2

    final = _get(state, watch.watch_id)
    assert (
        final.state,
        final.verdict,
        final.delivery_state,
        final.delivery_message_id,
        final.delivery_attempt,
        final.attempt_key,
    ) == ("settled", "passed", "unconfirmed", "bh_444444444444", 1, expected_key)
    assert sum(1 for c in calls if c[:2] == ("bellhop", "send")) == 1
    assert sum(1 for c in calls if c[:2] == ("bellhop", "status")) == expected_status_calls


def test_send_exhaustion_without_id_and_confirmed_failed_receipt_still_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state, sync_settings, svc_env = _env_setup(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\nretry_delay_seconds = 10\nmax_delivery_attempts = 2\n'
        ),
    )
    w_send_err = _create(state, owner="alice", created_at=900, expires_at=5000)
    w_failed_rcpt = _create(state, owner="alice", created_at=901, expires_at=5000)
    services = Services(svc_env, frozenset({"alice"}), cfg.parent)

    def fake_call(_self: Services, *args: str, timeout: float = 12) -> JSON:
        del timeout
        key = args[args.index("--key") + 1]
        if w_send_err.watch_id in key:
            raise ServiceError("bellhop send unreachable")
        return {
            "status": "ok",
            "warnings": [],
            "message": {
                "id": "bh_555555555555",
                "key": key,
                "sender": "slimemold-clock",
                "state": "failed",
                "detail": "delivery rejected",
                "target": {"kind": "agent", "agent": "alice"},
            },
        }

    monkeypatch.setattr(Services, "call", fake_call)
    for ts in (1000.0, 1020.0, 1060.0):
        scheduler.tick_watches(
            cfg,
            state,
            services=services,
            settings=sync_settings,
            service_env=svc_env,
            as_clock=False,
            apply=True,
            now=ts,
            check_fn=lambda *_a, **_k: checks.CheckResult("passed", "ok"),
        )
    err_done = _get(state, w_send_err.watch_id)
    assert (
        err_done.state,
        err_done.verdict,
        err_done.delivery_state,
        err_done.delivery_message_id,
    ) == (
        "settled",
        "passed",
        "failed",
        None,
    )
    rcpt_done = _get(state, w_failed_rcpt.watch_id)
    assert (
        rcpt_done.state,
        rcpt_done.verdict,
        rcpt_done.delivery_state,
        rcpt_done.delivery_attempt,
    ) == ("settled", "passed", "failed", 2)
