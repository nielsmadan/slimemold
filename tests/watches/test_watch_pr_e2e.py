import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.config.sync import load_settings
from slimemold.reviews import github
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON, ServiceError, Services
from slimemold.watches import scheduler, store

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CALLER_TABLE = {
    1: Process(0, NOW, "init"),
    2: Process(1, NOW, "pi"),
    3: Process(2, NOW, "/bin/bash"),
    4: Process(3, NOW, "slimemold"),
}


DUMMY_GH_CRED = "readonly-test-cred"


def _make_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, watches_toml: str | None
) -> Path:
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
    (cfg_home / "slimemold" / "config.toml").write_text(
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
    if watches_toml is not None:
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
            ("alice", "pi", "sess-alice", 2, None, NOW.isoformat(), "live"),
        )
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setattr("slimemold.watches.caller.processes", lambda: CALLER_TABLE)
    monkeypatch.setattr("slimemold.watches.caller.os.getpid", lambda: 4)
    return tmp_path


def _pr_graphql_bytes(state: str, *, merged: bool = False) -> bytes:
    payload = {
        "data": {
            "repository": {
                "pullRequest": {
                    "url": "https://github.com/acme/widget/pull/42",
                    "state": state,
                    "mergeCommit": {"oid": "a" * 40} if merged else None,
                    "mergedAt": "2026-01-01T00:05:00Z" if merged else None,
                }
            }
        }
    }
    return json.dumps(payload).encode("utf-8")


def _read_watch(state_dir: Path, watch_id: str) -> store.Watch:
    with store.read_transaction(state_dir) as db:
        assert db is not None
        found = store.get_watch(db, watch_id)
        assert found is not None
        return found


class _FakeBellhop:
    def __init__(self, *, drop_first_reply: bool = False) -> None:
        self.sent_by_key: dict[str, JSON] = {}
        self.calls: list[tuple[str, ...]] = []
        self._drop_first = drop_first_reply

    def call(self, *args: str, timeout: float = 12) -> JSON:
        del timeout
        self.calls.append(args)
        if args[:2] == ("bellhop", "send"):
            key = args[args.index("--key") + 1]
            self.sent_by_key.setdefault(
                key,
                {
                    "id": "bh_111111111111",
                    "key": key,
                    "sender": "slimemold-clock",
                    "state": "pending",
                    "target": {"kind": "agent", "agent": args[2]},
                },
            )
            if self._drop_first:
                self._drop_first = False
                raise ServiceError("bellhop send timed out; outcome unknown")
            return {"status": "ok", "warnings": [], "message": dict(self.sent_by_key[key])}
        if args[:2] == ("bellhop", "status"):
            entry = next(m for m in self.sent_by_key.values() if m["id"] == args[2])
            return {"status": "ok", "warnings": [], "messages": [dict(entry)]}
        raise AssertionError(f"unexpected service call: {args}")


def _pr_register_via_cli(capsys: pytest.CaptureFixture[str]) -> tuple[str, int]:
    assert (
        main(
            [
                "watch",
                "add",
                "pr-merged",
                "--repo",
                "acme/widget",
                "--pr",
                "42",
                "--interval",
                "10",
                "--expires-in",
                "600",
                "--json",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)["watch"]
    watch_id = str(created["watch_id"])
    assert created["owner"] == "alice" and created["state"] == "active"
    assert main(["watch", "list", "--json"]) == 0
    assert [w["watch_id"] for w in json.loads(capsys.readouterr().out)["watches"]] == [watch_id]
    assert main(["watch", "show", watch_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["watch"]["target"] == {
        "repo": "acme/widget",
        "pr": 42,
    }
    return watch_id, int(created["created_at"])


def test_pr_merged_vertical_slice_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_runtime(
        tmp_path,
        monkeypatch,
        watches_toml=(
            'allowed_repos = ["acme/widget"]\n'
            "min_interval_seconds = 10\n"
            "retry_delay_seconds = 10\n"
            "max_delivery_attempts = 3\n"
        ),
    )
    state_dir = tmp_path / "state" / "slimemold" / "clock"
    config_path = tmp_path / "config" / "slimemold" / "config.toml"
    watch_id, t0 = _pr_register_via_cli(capsys)

    with closing(sqlite3.connect(tmp_path / "state/bellhop/bellhop.sqlite")) as conn, conn:
        conn.execute("DELETE FROM bindings")

    pr_reply = {"raw": _pr_graphql_bytes("OPEN")}
    graphql_calls: list[dict[str, object]] = []

    def fake_post(body: bytes, seen_tok: str, *, timeout: float = 10) -> bytes:
        assert seen_tok == DUMMY_GH_CRED
        assert timeout > 0
        graphql_calls.append(json.loads(body.decode("utf-8")))
        return pr_reply["raw"]

    monkeypatch.setattr(github, "post", fake_post)
    service_env = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ["PATH"],
        "LANG": "en_US.UTF-8",
    }
    sync_settings = load_settings(config_path, account_home=tmp_path / "home")
    fake_bh = _FakeBellhop(drop_first_reply=True)
    monkeypatch.setattr(
        Services, "call", lambda _self, *args, timeout=12: fake_bh.call(*args, timeout=timeout)
    )
    services = Services(service_env, frozenset({"alice"}), config_path.parent)

    def run_poll_at(offset: int) -> None:
        scheduler.poll_watches(
            config_path,
            state_dir,
            services=services,
            settings=sync_settings,
            service_env=service_env,
            token_env={"GH_TOKEN_ACME": DUMMY_GH_CRED},
            as_clock=False,
            now=float(t0 + offset),
        )

    def run_tick_at(offset: int) -> None:
        scheduler.tick_watches(
            config_path,
            state_dir,
            services=services,
            settings=sync_settings,
            service_env=service_env,
            token_env=None,
            as_clock=False,
            apply=True,
            kinds=store.LOCAL_KINDS,
            now=float(t0 + offset),
        )

    pr_reply["raw"] = _pr_graphql_bytes("OPEN")
    run_poll_at(1)
    assert _read_watch(state_dir, watch_id).state == "active"
    assert not fake_bh.calls

    pr_reply["raw"] = _pr_graphql_bytes("CLOSED")
    run_poll_at(15)
    assert _read_watch(state_dir, watch_id).check_count == 2
    assert not fake_bh.calls

    pr_reply["raw"] = _pr_graphql_bytes("MERGED", merged=True)
    run_poll_at(30)
    # Poll stores verdict only; never sends to Bellhop
    w_polled = _read_watch(state_dir, watch_id)
    assert (w_polled.state, w_polled.verdict, w_polled.delivery_state) == (
        "notifying",
        "passed",
        "pending",
    )
    assert not fake_bh.calls

    # First tick attempts delivery -> lost reply recorded with 1 error on same key
    run_tick_at(31)
    w3 = _read_watch(state_dir, watch_id)
    assert (
        w3.state,
        w3.verdict,
        w3.delivery_message_id,
        w3.delivery_attempt,
        w3.delivery_errors,
    ) == (
        "notifying",
        "passed",
        None,
        1,
        1,
    )

    run_tick_at(50)
    w4 = _read_watch(state_dir, watch_id)
    assert (w4.state, w4.delivery_state, w4.delivery_message_id) == (
        "notifying",
        "waiting",
        "bh_111111111111",
    )
    assert len(fake_bh.sent_by_key) == 1 and len(graphql_calls) == 3

    fake_bh.sent_by_key[f"slimemold-watch-{watch_id}-1"]["state"] = "confirmed"
    run_tick_at(70)
    w5 = _read_watch(state_dir, watch_id)
    assert (w5.state, w5.delivery_state) == ("settled", "delivered")

    before_bellhop = len(fake_bh.calls)
    run_poll_at(120)
    run_tick_at(121)
    assert len(graphql_calls) == 3 and len(fake_bh.calls) == before_bellhop
