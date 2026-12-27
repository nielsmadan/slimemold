import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.runtime.self_exit import SIDE_SESSION, Process
from slimemold.spores import attempt_members, attempt_origin, attempt_readiness, dispatch
from slimemold.watches import caller, store

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _setup_env(  # noqa: PLR0913
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    agents: tuple[str, ...] = ("alice", "bob"),
    recipients: tuple[str, ...] = ("alice",),
    watches_toml: str | None = 'allowed_repos = ["acme/widget"]\n',
    bindings: list[tuple[str, str, str, int | None, int | None, str, str]] | None = None,
    schema: str = "4",
) -> tuple[Path, Path]:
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
    rec_list = ", ".join(f'"{name}"' for name in recipients)
    (cfg_home / "slimemold" / "config.toml").write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{tmp_path / "prompts"}"\n'
        f'wrapper_dir = "{tmp_path / "bin"}"\n'
        f'bellhop_config = "{cfg_home / "bellhop" / "config.toml"}"\n'
        f'default_cwd = "{tmp_path}"\n'
        f"clock_recipients = [{rec_list}]\n"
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
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (schema,))
        conn.execute(
            "CREATE TABLE bindings (agent,harness,session_id,pid,app_server_pid,process_started_at,state)"
        )
        rows = (
            [("alice", "pi", "sess-alice", 2, None, NOW.isoformat(), "live")]
            if bindings is None
            else bindings
        )
        conn.executemany("INSERT INTO bindings VALUES (?,?,?,?,?,?,?)", rows)
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    return cfg_home / "slimemold" / "config.toml", state_home / "slimemold" / "clock"


def _table(harness_exe: str = "pi", *, parent_exe: str = "/bin/zsh") -> dict[int, Process]:
    return {
        1: Process(0, NOW, "init"),
        2: Process(1, NOW, harness_exe),
        3: Process(2, NOW, parent_exe),
        4: Process(3, NOW, "slimemold"),
    }


@pytest.mark.parametrize(
    ("harness", "exe", "pid", "app_server_pid"),
    [
        ("pi", "pi", 2, None),
        ("claude", "claude", 2, None),
        ("codex", "codex", None, 2),
        ("antigravity", "/opt/bin/agy", 2, None),
    ],
)
def test_supported_named_session_harnesses_verify(  # noqa: PLR0913, PLR0917
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    exe: str,
    pid: int | None,
    app_server_pid: int | None,
) -> None:
    cfg, state = _setup_env(
        tmp_path,
        monkeypatch,
        bindings=[("alice", harness, "sess-1", pid, app_server_pid, NOW.isoformat(), "live")],
    )
    verified = caller.verify_caller(
        {"HOME": str(tmp_path / "home"), "XDG_STATE_HOME": str(tmp_path / "state")},
        cfg,
        state,
        pid=4,
        proc_table=lambda: _table(exe),
    )
    assert (verified.agent, verified.harness, verified.session) == ("alice", harness, "sess-1")


def test_unconfigured_and_disabled_refuse_without_writing_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, state = _setup_env(tmp_path, monkeypatch, watches_toml=None)
    monkeypatch.setattr("slimemold.watches.caller.processes", _table)
    monkeypatch.setattr("slimemold.watches.caller.os.getpid", lambda: 4)
    assert (
        main(
            [
                "watch",
                "add",
                "pr-merged",
                "--repo",
                "acme/widget",
                "--pr",
                "1",
                "--expires-in",
                "300",
                "--json",
            ]
        )
        == 1
    )
    out = json.loads(capsys.readouterr().out)
    assert "watches are off" in out["error"]
    assert not (state / store.DB_NAME).exists()

    (tmp_path / "config/slimemold/watches.toml").write_text("enabled = false\n", encoding="utf-8")
    assert main(["watch", "list", "--json"]) == 1
    assert "watches are off" in json.loads(capsys.readouterr().out)["error"]
    assert not (state / store.DB_NAME).exists()


@pytest.mark.parametrize(
    ("bindings", "table", "extra_env", "schema", "match"),
    [
        ([], _table(), {}, "4", "exactly one bound session"),
        (
            [
                ("alice", "pi", "s1", 2, None, NOW.isoformat(), "live"),
                ("bob", "pi", "s2", 1, None, NOW.isoformat(), "live"),
            ],
            _table(),
            {},
            "4",
            "exactly one bound session",
        ),
        (
            [
                ("alice", "pi", "s1", 2, None, NOW.isoformat(), "live"),
                ("bob", "pi", "s1", 9, None, NOW.isoformat(), "live"),
            ],
            _table(),
            {},
            "4",
            "bound more than once",
        ),
        (
            [("alice", "pi", "s1", 2, None, NOW.replace(year=2025).isoformat(), "live")],
            _table(),
            {},
            "4",
            "start does not match",
        ),
        (
            [("alice", "pi", "s1", 2, None, NOW.isoformat(), "live")],
            _table(parent_exe="python3"),
            {},
            "4",
            "not a direct harness tool",
        ),
        (
            [("alice", "pi", "s1", 2, None, NOW.isoformat(), "live")],
            _table(),
            {SIDE_SESSION: "1"},
            "4",
            "side sessions",
        ),
        (
            [("alice", "pi", "s1", 2, None, NOW.isoformat(), "live")],
            _table(),
            {},
            "2",
            "unsupported Bellhop binding schema",
        ),
        (
            [("spore-" + "a" * 32, "pi", "s1", 2, None, NOW.isoformat(), "live")],
            _table(),
            {},
            "4",
            "dispatched workers",
        ),
        (
            [("stranger", "pi", "s1", 2, None, NOW.isoformat(), "live")],
            _table(),
            {},
            "4",
            "not a configured named agent",
        ),
        (
            [("bob", "pi", "s1", 2, None, NOW.isoformat(), "live")],
            _table(),
            {},
            "4",
            "not permitted by clock_recipients",
        ),
    ],
)
def test_invalid_callers_refused_before_any_write(  # noqa: PLR0913, PLR0917
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bindings: list[tuple[str, str, str, int | None, int | None, str, str]],
    table: dict[int, Process],
    extra_env: dict[str, str],
    schema: str,
    match: str,
) -> None:
    cfg, state = _setup_env(tmp_path, monkeypatch, bindings=bindings, schema=schema)
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "CALLBOARD_AS": "alice",
        "SLIMEMOLD_LAUNCH_AGENT": "alice",
        **extra_env,
    }
    with pytest.raises(caller.CallerRefused, match=match):
        caller.verify_caller(env, cfg, state, pid=4, proc_table=lambda: table)
    assert not (state / store.DB_NAME).exists()


def _seed_dispatch_worker(state_dir: Path, *, lead: str, pid: int, session: str) -> None:
    receipt = dispatch.record_request(state_dir, dispatch.Request("p", "t", lead, "prof", "brief"))
    attempt = dispatch.begin_attempt(state_dir, receipt)
    with dispatch.transaction(state_dir, initialize=False) as db:
        db.execute(attempt_members.LAUNCHES)
        db.execute(attempt_members.PROCESSES)
        db.execute(
            "INSERT INTO attempt_launches VALUES (?, 'spore-1', 'pi', ?)",
            (attempt.id, "a" * 32),
        )
        db.execute(
            "INSERT INTO attempt_processes VALUES (?, 'pi', 'owner', ?, ?, ?)",
            (attempt.id, "b" * 32, pid, int(NOW.timestamp())),
        )
        db.execute(attempt_readiness.SCHEMA)
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?, 999, 'ch1', ?, 1, 1, NULL)",
            (attempt.id, session),
        )
        db.execute(attempt_origin.SCHEMA)


@pytest.mark.parametrize("lead", ["alice", "job-nightly"])
def test_spore_and_job_worker_pinned_in_dispatch_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lead: str
) -> None:
    cfg, state = _setup_env(tmp_path, monkeypatch)
    _seed_dispatch_worker(state, lead=lead, pid=2, session="sess-alice")
    env = {"HOME": str(tmp_path / "home"), "XDG_STATE_HOME": str(tmp_path / "state")}
    with pytest.raises(caller.CallerRefused, match="dispatched workers and job workers"):
        caller.verify_caller(env, cfg, state, pid=4, proc_table=_table)
    assert not (state / store.DB_NAME).exists()


def test_corrupt_dispatch_store_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, state = _setup_env(tmp_path, monkeypatch)
    state.mkdir(parents=True, exist_ok=True)
    (state / dispatch.NAME).write_text("not sqlite", encoding="utf-8")
    env = {"HOME": str(tmp_path / "home"), "XDG_STATE_HOME": str(tmp_path / "state")}
    with pytest.raises(caller.CallerRefused, match="dispatch store"):
        caller.verify_caller(env, cfg, state, pid=4, proc_table=_table)


@pytest.mark.parametrize(
    "bad_argv",
    [
        [
            "watch",
            "add",
            "pr-merged",
            "--repo",
            "acme/widget",
            "--pr",
            "1",
            "--owner",
            "bob",
            "--expires-in",
            "300",
        ],
        [
            "watch",
            "add",
            "pr-merged",
            "--repo",
            "acme/widget",
            "--pr",
            "1",
            "--config",
            "/nonexistent/c",
            "--expires-in",
            "300",
        ],
        [
            "watch",
            "add",
            "pr-merged",
            "--repo",
            "acme/widget",
            "--pr",
            "1",
            "--state-dir",
            "/nonexistent/s",
            "--expires-in",
            "300",
        ],
        [
            "watch",
            "add",
            "installed-version",
            "--source",
            "demo",
            "--version",
            "1.0",
            "--command",
            "/bin/true",
            "--expires-in",
            "300",
        ],
        ["watch", "list", "--owner", "bob"],
        ["watch", "cancel", "a" * 32, "--state-dir", "/nonexistent/s"],
    ],
)
def test_cli_rejects_caller_override_flags(bad_argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(bad_argv)
    assert exc.value.code == 2
