import fcntl
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from slimemold.cli import main
from slimemold.commands import usage_cli
from slimemold.commands.usage_cli import BACKUP_NAME, LOCK_NAME, REPORT_NAME, schedule_refresh_with
from slimemold.config import service_policy
from slimemold.runtime import files, launch_records
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.self_exit import Process
from slimemold.runtime.store import NAME as HISTORY_NAME
from slimemold.spores import dispatch

BERLIN = ZoneInfo("Europe/Berlin")


def _write_fake_rl(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _write_config(  # noqa: PLR0913
    path: Path,
    *,
    rl_path: Path | str,
    at: str = "06:00",
    recheck_at: str | None = None,
    paused: bool = False,
    timeout: int = 30,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    recheck_line = f'recheck_at = "{recheck_at}"\n' if recheck_at is not None else ""
    path.write_text(
        f'at = "{at}"\n'
        f"{recheck_line}"
        'zone = "Europe/Berlin"\n'
        f"paused = {'true' if paused else 'false'}\n"
        f"timeout_seconds = {timeout}\n"
        f'ringleader = "{rl_path}"\n'
        "\n[roots]\n"
        'claude = "/synthetic/CANARY_CLAUDE_ROOT"\n'
        'antigravity = "/synthetic/CANARY_AG_ROOT"\n',
        encoding="utf-8",
    )
    return path


def _sample_daily_export(day: str = "2026-03-29") -> dict[str, object]:
    return {
        "version": 1,
        "kind": "usage_daily_totals",
        "day": day,
        "zone": "Europe/Berlin",
        "filter": None,
        "complete": False,
        "day_complete": True,
        "excluded_sessions": None,
        "coverage": [
            {
                "harness": "antigravity",
                "complete": False,
                "reason": "missing_usage",
                "day_complete": True,
                "undated_gaps": 0,
                "day_missing_usage": 1,
                "undated_missing_usage": 0,
                "excluded_sessions": None,
                "gaps": {"missing_usage": 1},
            },
            {
                "harness": "claude",
                "complete": True,
                "reason": None,
                "day_complete": True,
                "undated_gaps": 0,
                "day_missing_usage": 0,
                "undated_missing_usage": 0,
                "excluded_sessions": 2,
                "gaps": {},
            },
        ],
        "excluded_ids": ["CANARY_EXCLUDED_ID"],
        "totals": [
            {
                "harness": "claude",
                "session_id": "CANARY_SESSION_ID_CLAUDE",
                "root_session_id": "CANARY_ROOT_SESSION_ID",
                "parent_session_id": "CANARY_PARENT_SESSION_ID",
                "model": "claude-opus-5-6",
                "input": 250,
                "output": 40,
                "cache_read": 100,
                "cache_write": 15,
                "requests": 1,
            }
        ],
        "unknown_folder_facts": 0,
    }


def _history_dump(state_dir: Path) -> str:
    db_path = state_dir / HISTORY_NAME
    if not db_path.exists():
        return ""
    with closing(sqlite3.connect(db_path)) as db:
        rows = db.execute("SELECT kind, body FROM events").fetchall()
    return "\n".join(f"{k}:{b}" for k, b in rows)


def test_refresh_report_and_zero_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    config = _write_config(
        tmp_path / "cfg/usage.toml",
        rl_path=_write_fake_rl(
            tmp_path / "fake-rl",
            "import json, sys\n"
            "sys.stderr.write('CANARY_STDERR_SECRET /synthetic/CANARY_STDERR_PATH\\n')\n"
            f"print(json.dumps({_sample_daily_export('2026-03-29')!r}))\n"
            "sys.exit(1)\n",
        ),
    )
    state = tmp_path / "state"
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )

    # Before refresh => visible missing state, never scans
    assert (
        main(["usage", "report", "--config", str(config), "--state-dir", str(state), "--json"]) == 0
    )
    missing = json.loads(capsys.readouterr().out)
    assert missing["status"] == "missing"
    assert missing["warnings"] == ["snapshot_missing"]
    assert missing["rows"] == []
    assert not (state / REPORT_NAME).exists()

    # Refresh with exit-1 + JSON => succeeds, saves partial report
    assert (
        main(["usage", "refresh", "--config", str(config), "--state-dir", str(state), "--json"])
        == 0
    )
    out_err = capsys.readouterr()
    refresh_event = json.loads(out_err.out)
    assert refresh_event["status"] == "partial"
    assert refresh_event["day"] == "2026-03-29"
    assert refresh_event["warnings"] == ["coverage_partial"]

    # Read-only report returns saved data
    assert (
        main(["usage", "report", "--config", str(config), "--state-dir", str(state), "--json"]) == 0
    )
    rep_io = capsys.readouterr()
    report = json.loads(rep_io.out)
    assert report == {
        "schema_version": 1,
        "status": "ok",
        "generated_at": 1774846800,
        "zone": "Europe/Berlin",
        "days": ["2026-03-29"],
        "warnings": ["coverage_partial"],
        "rows": [
            {
                "day": "2026-03-29",
                "agent": None,
                "group": None,
                "project": None,
                "harness": "claude",
                "model": "claude-opus-5-6",
                "input": 250,
                "output": 40,
                "cache_read": 100,
                "cache_write": 15,
                "cost": None,
                "cost_partial": False,
            }
        ],
        "coverage": [
            {
                "day": "2026-03-29",
                "harness": "antigravity",
                "complete": False,
                "reason": "missing_usage",
                "excluded_sessions": None,
            },
            {
                "day": "2026-03-29",
                "harness": "claude",
                "complete": True,
                "reason": None,
                "excluded_sessions": 2,
            },
        ],
    }

    # Check report file mode is private (0600)
    mode = stat.S_IMODE((state / REPORT_NAME).stat().st_mode)
    assert mode == 0o600

    # Zero leakage into saved report, stdout, stderr, or history.sqlite3
    combined = "\n".join(
        [
            (state / REPORT_NAME).read_text(encoding="utf-8"),
            out_err.out,
            out_err.err,
            rep_io.out,
            rep_io.err,
            _history_dump(state),
        ]
    )
    for secret in (
        "CANARY_CLAUDE_ROOT",
        "CANARY_AG_ROOT",
        "CANARY_SESSION_ID_CLAUDE",
        "CANARY_ROOT_SESSION_ID",
        "CANARY_PARENT_SESSION_ID",
        "CANARY_EXCLUDED_ID",
        "CANARY_STDERR_SECRET",
        "CANARY_STDERR_PATH",
    ):
        assert secret not in combined


def test_refresh_attributes_a_logged_child_run_to_its_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    body = f"import json\nprint(json.dumps({_sample_daily_export('2026-03-29')!r}))\n"
    config = _write_config(
        tmp_path / "cfg/usage.toml", rl_path=_write_fake_rl(tmp_path / "fake-rl", body)
    )
    state = tmp_path / "state"
    logs = state / "child-runs"
    logs.mkdir(mode=0o700, parents=True)
    line = {
        "schema_version": 1,
        "agent": "claude",
        "native_session_id": "CANARY_SESSION_ID_CLAUDE",
        "status": "success",
    }
    log = logs / f"alpha-lead.{'1' * 32}.jsonl"
    log.touch(mode=0o600)
    log.write_text(json.dumps(line) + "\n", encoding="utf-8")
    monkeypatch.setattr(usage_cli, "run", lambda args: usage_cli._run_refresh(args, lambda: now))

    assert main(["usage", "refresh", "--config", str(config), "--state-dir", str(state)]) == 0
    capsys.readouterr()
    saved = (state / REPORT_NAME).read_text(encoding="utf-8")
    report = json.loads(saved)
    assert [(row["agent"], row["project"], row["input"]) for row in report["rows"]] == [
        ("alpha-lead", None, 250)
    ]
    assert "attribution_incomplete" not in report["warnings"]
    assert "CANARY_SESSION_ID_CLAUDE" not in saved


def test_missing_ringleader_says_so_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )
    state = tmp_path / "state"
    state.mkdir(parents=True)
    report_path = state / REPORT_NAME
    original = '{"sentinel": true}\n'
    fd = os.open(report_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(original)

    config = _write_config(tmp_path / "cfg/usage.toml", rl_path=tmp_path / "no-such-rl")
    assert main(["usage", "refresh", "--config", str(config), "--state-dir", str(state)]) == 1
    err = capsys.readouterr().err
    assert "ringleader (rl) is not installed" in err
    assert str(tmp_path) not in err
    assert report_path.read_text(encoding="utf-8") == original


def test_failed_malformed_and_timed_out_rl_preserve_prior_report_and_leak_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )
    state = tmp_path / "state"
    good_rl = _write_fake_rl(
        tmp_path / "good-rl",
        f"import json; print(json.dumps({_sample_daily_export('2026-03-29')!r}))",
    )
    config = _write_config(tmp_path / "cfg/usage.toml", rl_path=good_rl)
    assert (
        main(["usage", "refresh", "--config", str(config), "--state-dir", str(state), "--json"])
        == 0
    )
    capsys.readouterr()
    saved_before = (state / REPORT_NAME).read_text(encoding="utf-8")

    cases = [
        (
            "totals-unsupported",
            (
                "import argparse\n"
                "parser = argparse.ArgumentParser(prog='rl usage daily')\n"
                "parser.add_argument('command', nargs=2)\n"
                "parser.add_argument('--day')\n"
                "parser.add_argument('--zone')\n"
                "parser.add_argument('--source', nargs=3, action='append')\n"
                "parser.usage = '%(prog)s CANARY_ERR'\n"
                "parser.parse_args()\n"
            ),
            "ringleader_totals_unsupported",
        ),
        *(
            (
                name,
                f"import json; print(json.dumps({dict(_sample_daily_export(), **change)!r}))",
                "ringleader_malformed",
            )
            for name, change in (
                ("unknown-version", {"version": 2}),
                ("unknown-kind", {"kind": "CANARY_ERR unknown kind"}),
            )
        ),
        (
            "exit1-no-json",
            "import sys; sys.stderr.write('CANARY_ERR_1\\n'); sys.exit(1)",
            "ringleader_failed",
        ),
        (
            "malformed",
            "import sys; sys.stdout.write('{bad json CANARY_ERR_2'); sys.exit(0)",
            "ringleader_malformed",
        ),
        (
            "timeout",
            "import time; time.sleep(5)",
            "ringleader_timeout",
        ),
    ]
    for name, body, expected_reason in cases:
        bad_rl = _write_fake_rl(tmp_path / f"rl-{name}", body)
        _write_config(config, rl_path=bad_rl, timeout=1)
        assert (
            main(["usage", "refresh", "--config", str(config), "--state-dir", str(state), "--json"])
            == 1
        )
        io = capsys.readouterr()
        payload = json.loads(io.out)
        assert payload["reason"] == expected_reason
        assert "CANARY_ERR" not in io.out + io.err + _history_dump(state)
        assert (state / REPORT_NAME).read_text(encoding="utf-8") == saved_before


def test_read_never_starts_a_scan_and_reports_unconfigured_paused_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )
    marker = tmp_path / "scan-ran"
    rl = _write_fake_rl(
        tmp_path / "rl-bomb",
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
    )
    state = tmp_path / "state"
    missing_cfg = tmp_path / "cfg/usage.toml"

    # Unconfigured
    assert main(["usage", "report", "--config", str(missing_cfg), "--state-dir", str(state)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unconfigured"

    # Paused in config
    cfg = _write_config(missing_cfg, rl_path=rl, paused=True)
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert not marker.exists()

    # Unreadable config
    cfg.write_text("invalid = [toml", encoding="utf-8")
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unreadable"
    assert not marker.exists()


def test_refresh_rejects_non_closed_day_and_respects_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: usage_cli._run_refresh(args, now),
    )
    state = tmp_path / "state"
    rl = _write_fake_rl(tmp_path / "rl", "import sys; sys.exit(99)")
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path=rl)

    # Today is not closed
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg),
                "--state-dir",
                str(state),
                "--day",
                "2026-03-30",
                "--json",
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_day"

    # Lock held => busy, exits 0 without invoking rl
    state.mkdir(parents=True, exist_ok=True)
    fd = os.open(state / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (
            main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"])
            == 0
        )
        assert json.loads(capsys.readouterr().out)["status"] == "busy"


def test_schedule_refresh_respects_time_lock_done_and_retry_throttle(tmp_path: Path) -> None:
    state = tmp_path / "state"
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path="/synthetic/rl", at="06:00")
    spawned: list[list[str]] = []

    def fake_spawn(argv: Sequence[str], _env: Mapping[str, str]) -> None:
        spawned.append(list(argv))

    # Before 06:00 Berlin => not-due
    early = datetime(2026, 3, 30, 5, 55, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=early, spawner=fake_spawn)
        == "not-due"
    )
    assert not spawned

    # At 06:00 Berlin => spawns once
    due = datetime(2026, 3, 30, 6, 0, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=due, spawner=fake_spawn)
        == "started"
    )
    assert len(spawned) == 1
    assert spawned[0] == [
        sys.executable,
        "-I",
        "-m",
        "slimemold",
        "usage",
        "refresh",
        "--as-clock",
        "--day",
        "2026-03-29",
    ]

    # Five minutes later before report exists => throttled (no 5-min spam)
    assert (
        schedule_refresh_with(
            cfg, state, home=tmp_path, env={}, now=due + timedelta(minutes=5), spawner=fake_spawn
        )
        == "throttled"
    )
    assert len(spawned) == 1

    # One hour later => retries (attempt 2)
    assert (
        schedule_refresh_with(
            cfg, state, home=tmp_path, env={}, now=due + timedelta(hours=1), spawner=fake_spawn
        )
        == "started"
    )
    assert len(spawned) == 2

    # When usage.lock is held => busy, never two at once
    fd = os.open(state / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (
            schedule_refresh_with(
                cfg, state, home=tmp_path, env={}, now=due + timedelta(hours=2), spawner=fake_spawn
            )
            == "busy"
        )
    assert len(spawned) == 2

    # Attempt 3 succeeds in spawning, then attempt 4 is throttled by the daily cap
    assert (
        schedule_refresh_with(
            cfg, state, home=tmp_path, env={}, now=due + timedelta(hours=2), spawner=fake_spawn
        )
        == "started"
    )
    assert len(spawned) == 3
    assert (
        schedule_refresh_with(
            cfg, state, home=tmp_path, env={}, now=due + timedelta(hours=4), spawner=fake_spawn
        )
        == "throttled"
    )
    assert len(spawned) == 3

    # Once yesterday is saved in usage-report.json => returns "done" and never spawns
    saved = {
        "schema_version": 1,
        "status": "ok",
        "generated_at": int(due.timestamp()),
        "zone": "Europe/Berlin",
        "days": ["2026-03-29"],
        "warnings": [],
        "rows": [],
        "coverage": [
            {
                "day": "2026-03-29",
                "harness": "claude",
                "complete": True,
                "reason": None,
                "excluded_sessions": 0,
            }
        ],
    }
    report_path = state / REPORT_NAME
    fd2 = os.open(report_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd2, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(saved) + "\n")
    assert (
        schedule_refresh_with(
            cfg, state, home=tmp_path, env={}, now=due + timedelta(hours=5), spawner=fake_spawn
        )
        == "done"
    )
    assert len(spawned) == 3


@pytest.mark.parametrize(
    ("gap", "recover"),
    [
        ("source_changed", True),
        ("source_unavailable", False),
        (None, False),
    ],
)
def test_clock_retries_source_gaps_in_saved_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gap: str | None,
    recover: bool,
) -> None:
    due = datetime(2026, 3, 30, 6, 0, tzinfo=BERLIN)
    now = due
    state = tmp_path / ".local/state/slimemold/clock"
    export = tmp_path / "export.json"
    cfg = _write_config(
        tmp_path / ".config/slimemold/usage.toml",
        rl_path=_write_fake_rl(
            tmp_path / "rl",
            f"from pathlib import Path; print(Path({str(export)!r}).read_text())",
        ),
    )
    monkeypatch.setattr(service_policy, "service_home", lambda: tmp_path)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(None, tmp_path / "pause"),
    )
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _marker: service_policy.StartDecision("allowed", "test clock is running"),
    )
    monkeypatch.setattr("slimemold.config.clock_install.discover", lambda _home, _uid: None)
    run = usage_cli.run
    monkeypatch.setattr(usage_cli, "run", lambda args: run(args, now=lambda: now))

    def write_export(tokens: int, ag_tokens: int, *, dirty: bool) -> None:
        doc = _sample_daily_export()
        coverage = doc["coverage"]
        totals = doc["totals"]
        assert isinstance(coverage, list) and isinstance(totals, list)
        antigravity, claude = coverage
        antigravity.update(complete=True, reason=None, day_missing_usage=0, gaps={})
        if gap is None:
            antigravity.pop("gaps")
            claude.pop("gaps")
            claude.update(complete=False, reason="source_changed", undated_gaps=1)
        elif dirty:
            claude.update(
                complete=False,
                reason="malformed_record",
                day_complete=gap == "source_changed",
                undated_gaps=1,
                gaps={gap: 1},
            )
        totals[0]["input"] = tokens
        totals.append({**totals[0], "harness": "antigravity", "input": ag_tokens})
        export.write_text(json.dumps(doc), encoding="utf-8")

    def refresh(argv: Sequence[str], _env: Mapping[str, str]) -> None:
        assert main([*argv[4:], "--json"]) == 0
        event = json.loads(capsys.readouterr().out)
        assert event["day"] == "2026-03-29"

    def tick(minutes: int) -> str:
        nonlocal now
        now = due + timedelta(minutes=minutes)
        return schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=refresh)

    def report() -> tuple[dict[str, int], dict[str, tuple[bool, str | None]]]:
        assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state)]) == 0
        doc = json.loads(capsys.readouterr().out)
        return (
            {r["harness"]: r["input"] for r in doc["rows"]},
            {c["harness"]: (c["complete"], c["reason"]) for c in doc["coverage"]},
        )

    write_export(250, 50, dirty=True)
    assert tick(0) == "started"
    assert report() == (
        {"antigravity": 50, "claude": 250},
        {"antigravity": (True, None), "claude": (gap is None, gap)},
    )
    if gap is None:
        assert tick(60) == "done"
        return

    write_export(150, 40, dirty=True)
    assert tick(59) == "throttled"
    assert tick(60) == "started"
    assert report() == (
        {"antigravity": 40, "claude": 250},
        {"antigravity": (True, None), "claude": (False, gap)},
    )

    write_export(200 if recover else 300, 30, dirty=not recover)
    assert tick(120) == "started"
    assert report() == (
        {"antigravity": 30, "claude": 200 if recover else 300},
        {"antigravity": (True, None), "claude": (True, None) if recover else (False, gap)},
    )
    assert tick(180) == ("done" if recover else "throttled")


@pytest.mark.parametrize("dirty_claude_tokens", [150, 250, 300])
def test_refresh_preserves_clean_harness_when_source_gaps_alternate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dirty_claude_tokens: int,
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    state = tmp_path / "state"
    rl = tmp_path / "rl"
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path=rl)
    args = ["--config", str(cfg), "--state-dir", str(state), "--json"]
    run = usage_cli.run
    monkeypatch.setattr(usage_cli, "run", lambda args: run(args, now=lambda: now))

    def refresh(gapped_harness: str, claude_tokens: int, ag_tokens: int) -> dict[str, object]:
        doc = _sample_daily_export()
        coverage = doc["coverage"]
        totals = doc["totals"]
        assert isinstance(coverage, list) and isinstance(totals, list)
        antigravity, claude = coverage
        antigravity.update(complete=True, reason=None, day_missing_usage=0, gaps={})
        gapped = antigravity if gapped_harness == "antigravity" else claude
        gapped.update(complete=False, reason="source_changed", gaps={"source_changed": 1})
        totals[0]["input"] = claude_tokens
        totals.append({**totals[0], "harness": "antigravity", "input": ag_tokens})
        _write_fake_rl(rl, f"import json; print(json.dumps({doc!r}))")
        assert main(["usage", "refresh", *args]) == 0
        capsys.readouterr()
        assert main(["usage", "report", *args]) == 0
        report: dict[str, object] = json.loads(capsys.readouterr().out)
        return report

    first = refresh("antigravity", 250, 100)
    first_coverage = first["coverage"]
    assert isinstance(first_coverage, list)
    assert [(c["harness"], c["reason"]) for c in first_coverage] == [
        ("antigravity", "source_changed"),
        ("claude", None),
    ]

    second = refresh("claude", dirty_claude_tokens, 80)
    second_rows = second["rows"]
    assert isinstance(second_rows, list)
    assert [(r["harness"], r["input"]) for r in second_rows] == [
        ("antigravity", 80),
        ("claude", 250),
    ]
    assert second["coverage"] == [
        {**first_coverage[0], "complete": True, "reason": None},
        first_coverage[1],
    ]
    assert second["warnings"] == []
    assert (
        schedule_refresh_with(
            cfg, state, home=tmp_path, env={}, now=now, spawner=lambda _argv, _env: None
        )
        == "done"
    )


def test_as_clock_pause_marker_hides_report_and_skips_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    home = tmp_path / "home"
    _write_config(home / ".config/slimemold/usage.toml", rl_path="/synthetic/rl")
    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(None, tmp_path / "pause"),
    )
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _marker: service_policy.StartDecision("paused", "pause marker present"),
    )
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("paused", "pause marker present"),
    )
    monkeypatch.setattr("slimemold.config.clock_install.discover", lambda _home, _uid: None)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )

    assert main(["usage", "refresh", "--as-clock", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "paused"

    assert main(["usage", "report", "--as-clock", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["status"] == "paused"
    assert rep["warnings"] == ["snapshot_paused"]
    assert rep["rows"] == []


def test_output_limit_preserves_prior_report_and_30_day_retention_trims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    day1 = "2026-03-01"
    day31 = "2026-03-31"
    now_day1 = datetime(2026, 3, 2, 7, 0, tzinfo=BERLIN)
    now_day31 = datetime(2026, 4, 1, 7, 0, tzinfo=BERLIN)
    state = tmp_path / "state"
    rl1 = _write_fake_rl(
        tmp_path / "rl1",
        f"import json; print(json.dumps({_sample_daily_export(day1)!r}))",
    )
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path=rl1)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now_day1: usage_cli._run_refresh(args, now),
    )
    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    )
    capsys.readouterr()

    # Day 31 trims day 1 (31 days before 2026-04-01) so at most 30 closed days are retained
    rl31 = _write_fake_rl(
        tmp_path / "rl31",
        f"import json; print(json.dumps({_sample_daily_export(day31)!r}))",
    )
    _write_config(cfg, rl_path=rl31)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now_day31: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )
    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    )
    capsys.readouterr()
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["days"] == [day31]

    # Output limit failure preserves prior saved report
    before = (state / REPORT_NAME).read_text(encoding="utf-8")
    big_rl = _write_fake_rl(tmp_path / "rl-big", "import sys; sys.stdout.write('x' * 2_000_000)")
    cfg.write_text(
        'at = "06:00"\nzone = "Europe/Berlin"\nmax_output_bytes = 1048576\n'
        f'ringleader = "{big_rl}"\n[roots]\nclaude = "/synthetic/claude"\n',
        encoding="utf-8",
    )
    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 1
    )
    out = json.loads(capsys.readouterr().out)
    assert out["reason"] == "ringleader_output_limit"
    assert (state / REPORT_NAME).read_text(encoding="utf-8") == before


def test_tick_as_clock_apply_triggers_schedule_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".config/slimemold").mkdir(parents=True)
    sched = home / ".config/slimemold/jobs.schedule"
    sched.write_text("", encoding="utf-8")
    bellhop = home / ".config/bellhop/config.toml"
    bellhop.parent.mkdir(parents=True)
    bellhop.write_text("", encoding="utf-8")
    (home / ".config/slimemold/config.toml").write_text(
        f'agents_dir = "{home / "agents"}"\n'
        f'prompt_dir = "{home / "prompts"}"\n'
        f'wrapper_dir = "{home / "wrappers"}"\n'
        f'bellhop_config = "{bellhop}"\n'
        f'default_cwd = "{home}"\n'
        f'schedule_file = "{sched}"\n'
        'clock_recipients = ["alpha"]\n'
        "[homes]\n",
        encoding="utf-8",
    )
    called: list[tuple[Path, Path]] = []
    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(frozenset({"alpha"}), None),
    )
    monkeypatch.setattr("slimemold.config.clock_install.discover", lambda _home, _uid: None)

    def fake_schedule(config_path: Path, state_dir: Path, **_kw: object) -> str:
        called.append((config_path, state_dir))
        return "skipped"

    monkeypatch.setattr(usage_cli, "schedule_refresh", fake_schedule)
    assert main(["tick", "--as-clock", "--apply"]) == 0
    assert called == [
        (
            home / ".config/slimemold/usage.toml",
            (home / ".local/state/slimemold/clock").absolute(),
        )
    ]


def test_symlink_lock_invalid_as_clock_args_and_unhashable_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )
    state = tmp_path / "state"
    state.mkdir(parents=True)
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path="/synthetic/rl")

    # Symlink usage.lock causes OSError -> sanitized report_write_failed, zero path leakage
    (state / LOCK_NAME).symlink_to(tmp_path / "CANARY_LOCK_TARGET")
    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 1
    )
    io = capsys.readouterr()
    assert json.loads(io.out)["reason"] == "report_write_failed"
    assert "CANARY_LOCK_TARGET" not in io.out + io.err + _history_dump(state)
    assert str(tmp_path) not in io.out + io.err + _history_dump(state)

    # Invalid --as-clock + --config on refresh and report
    assert main(["usage", "refresh", "--as-clock", "--config", str(cfg), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_args"
    assert main(["usage", "report", "--as-clock", "--config", str(cfg)]) == 1
    assert "--as-clock" in capsys.readouterr().err

    # Unhashable JSON inside usage-report.json returns visible unreadable state with exit 0
    bad_report = state / REPORT_NAME
    fd = os.open(bad_report, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": "ok",
                    "generated_at": 1700000000,
                    "zone": "Europe/Berlin",
                    "days": ["2026-03-29"],
                    "warnings": [{}],
                    "rows": [],
                    "coverage": [],
                }
            )
            + "\n"
        )
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state)]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["status"] == "unreadable"
    assert rep["zone"] == "Europe/Berlin"
    assert rep["warnings"] == ["snapshot_unreadable"]


@pytest.mark.parametrize(("cost", "cost_partial"), [(0, False), (1.25, True)])
def test_refresh_keeps_saved_costs_on_retained_days(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cost: float,
    cost_partial: bool,
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    run_usage = usage_cli.run
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))
    rl = _write_fake_rl(
        tmp_path / "fake-rl",
        "import json, sys\n"
        f"doc = {_sample_daily_export()!r}\n"
        "doc['day'] = sys.argv[sys.argv.index('--day') + 1]\n"
        "print(json.dumps(doc))",
    )
    config = _write_config(tmp_path / "cfg/usage.toml", rl_path=rl)
    state = tmp_path / "state"
    args = ["--config", str(config), "--state-dir", str(state), "--json"]
    old_day, new_day = "2026-03-28", "2026-03-29"

    assert main(["usage", "refresh", *args, "--day", old_day]) == 0
    capsys.readouterr()
    report_path = state / REPORT_NAME
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    saved_row = saved["rows"][0]
    saved_row.update(cost=cost, cost_partial=cost_partial)
    report_path.write_text(json.dumps(saved), encoding="utf-8")

    assert main(["usage", "report", *args]) == 0
    prior = json.loads(capsys.readouterr().out)
    assert prior["status"] == "stale"
    assert prior["rows"] == [{**saved_row, "group": None}]

    assert main(["usage", "refresh", *args, "--day", new_day]) == 0
    refresh = json.loads(capsys.readouterr().out)
    assert refresh["warnings"] == ["coverage_partial"]
    assert not (state / BACKUP_NAME).exists()
    assert main(["usage", "report", *args]) == 0
    current = json.loads(capsys.readouterr().out)
    assert current["status"] == "ok"
    assert current["days"] == [old_day, new_day]
    assert current["rows"] == [
        {**saved_row, "group": None},
        {**saved_row, "day": new_day, "group": None, "cost": None, "cost_partial": False},
    ]


@pytest.mark.parametrize("case", ["wrong_mode", "newer_schema"])
def test_refresh_archives_unreadable_or_unrecognized_prior_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )
    state = tmp_path / "state"
    state.mkdir(parents=True)
    report_path = state / REPORT_NAME
    if case == "wrong_mode":
        original = '{"prior_days": ["2026-03-01"]}\n'
        report_path.write_text(original, encoding="utf-8")
        report_path.chmod(0o644)
    else:
        original = json.dumps({"schema_version": 2, "days": ["2026-03-01", "2026-03-28"]}) + "\n"
        fd = os.open(report_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(original)

    rl = _write_fake_rl(
        tmp_path / "good-rl",
        f"import json; print(json.dumps({_sample_daily_export('2026-03-29')!r}))",
    )
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path=rl)

    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    )
    refresh_out = json.loads(capsys.readouterr().out)
    assert refresh_out["prior_report_archived"] is True
    assert "prior_report_archived" in refresh_out["warnings"]

    # Original file was preserved verbatim under fixed backup name
    backup = state / BACKUP_NAME
    assert backup.read_text(encoding="utf-8") == original

    # Run history records prior_report_archived
    history = _history_dump(state)
    assert '"prior_report_archived": true' in history
    assert "prior_report_archived" in history

    # Read-only report surfaces prior_report_archived in warnings
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["status"] == "ok"
    assert rep["days"] == ["2026-03-29"]
    assert "prior_report_archived" in rep["warnings"]

    # Next clean refresh clears prior_report_archived
    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    )
    clean_out = json.loads(capsys.readouterr().out)
    assert "prior_report_archived" not in clean_out
    assert "prior_report_archived" not in clean_out["warnings"]


def test_archive_refuses_non_regular_paths_and_leaves_report_intact_on_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: usage_cli._run_refresh(args, now),
    )
    rl = _write_fake_rl(
        tmp_path / "good-rl",
        f"import json; print(json.dumps({_sample_daily_export('2026-03-29')!r}))",
    )
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path=rl)

    # Symlink usage-report.json is refused and never moved to backup
    s1 = tmp_path / "state-symlink-report"
    s1.mkdir()
    (s1 / REPORT_NAME).symlink_to(tmp_path / "CANARY_REPORT_TARGET")
    assert main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(s1), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "report_write_failed"
    assert (s1 / REPORT_NAME).is_symlink()
    assert not (s1 / BACKUP_NAME).exists()

    # Directory usage-report.json is refused and never moved to backup
    s2 = tmp_path / "state-dir-report"
    s2.mkdir()
    (s2 / REPORT_NAME).mkdir()
    assert main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(s2), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "report_write_failed"
    assert (s2 / REPORT_NAME).is_dir()
    assert not (s2 / BACKUP_NAME).exists()

    # Symlink or directory backup is refused while leaving original report intact
    for backup_kind in ("symlink", "dir"):
        s3 = tmp_path / f"state-bad-backup-{backup_kind}"
        s3.mkdir()
        (s3 / REPORT_NAME).write_text('{"corrupt": true}\n', encoding="utf-8")
        (s3 / REPORT_NAME).chmod(0o644)
        if backup_kind == "symlink":
            (s3 / BACKUP_NAME).symlink_to(tmp_path / "CANARY_BACKUP_TARGET")
        else:
            (s3 / BACKUP_NAME).mkdir()
        assert (
            main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(s3), "--json"]) == 1
        )
        assert json.loads(capsys.readouterr().out)["reason"] == "report_write_failed"
        assert (s3 / REPORT_NAME).read_text(encoding="utf-8") == '{"corrupt": true}\n'

    # Pre-existing regular backup is replaced cleanly; oversized report leaves prior untouched
    s4 = tmp_path / "state-existing-backup"
    s4.mkdir()
    (s4 / REPORT_NAME).write_text('{"corrupt": 1}\n', encoding="utf-8")
    (s4 / REPORT_NAME).chmod(0o644)
    (s4 / BACKUP_NAME).write_text('{"older": 0}\n', encoding="utf-8")
    monkeypatch.setattr(usage_cli, "MAX_REPORT_BYTES", 10)
    assert main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(s4), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "report_write_failed"
    assert (s4 / REPORT_NAME).read_text(encoding="utf-8") == '{"corrupt": 1}\n'
    assert (s4 / BACKUP_NAME).read_text(encoding="utf-8") == '{"older": 0}\n'

    monkeypatch.setattr(usage_cli, "MAX_REPORT_BYTES", 16 * 1024 * 1024)
    assert main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(s4), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["prior_report_archived"] is True
    assert (s4 / BACKUP_NAME).read_text(encoding="utf-8") == '{"corrupt": 1}\n'
    assert (s4 / REPORT_NAME).stat().st_nlink == 1
    assert (s4 / BACKUP_NAME).stat().st_nlink == 1


def test_zone_change_drops_prior_history_without_archiving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 9, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )
    state = tmp_path / "state"
    rl_berlin = _write_fake_rl(
        tmp_path / "rl-berlin",
        f"import json; print(json.dumps({_sample_daily_export('2026-03-29')!r}))",
    )
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path=rl_berlin)
    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    )
    capsys.readouterr()

    # Switch configured zone to UTC: report shows missing for UTC and refresh drops prior zone
    utc_export = {**_sample_daily_export("2026-03-29"), "zone": "UTC"}
    rl_utc = _write_fake_rl(
        tmp_path / "rl-utc",
        f"import json; print(json.dumps({utc_export!r}))",
    )
    cfg.write_text(
        'at = "06:00"\nzone = "UTC"\n'
        f'ringleader = "{rl_utc}"\n'
        '[roots]\nclaude = "/synthetic/CANARY_CLAUDE_ROOT"\n'
        'antigravity = "/synthetic/CANARY_AG_ROOT"\n',
        encoding="utf-8",
    )
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    missing = json.loads(capsys.readouterr().out)
    assert missing["status"] == "missing"
    assert missing["zone"] == "UTC"
    assert missing["days"] == []

    # Scheduler treats old-zone report as not yet refreshed for the new zone
    spawned: list[list[str]] = []
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=now,
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "started"
    )
    assert len(spawned) == 1

    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    )
    refreshed = json.loads(capsys.readouterr().out)
    assert "prior_report_archived" not in refreshed
    assert not (state / BACKUP_NAME).exists()
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["status"] == "ok"
    assert rep["zone"] == "UTC"
    assert rep["days"] == ["2026-03-29"]


def _write_sync_config(path: Path, agents_dir: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'agents_dir = "{agents_dir}"\n'
        f'prompt_dir = "{path.parent / "prompts"}"\n'
        f'wrapper_dir = "{path.parent / "wrappers"}"\n'
        f'bellhop_config = "{path.parent / "bellhop.toml"}"\n'
        f'default_cwd = "{path.parent}"\n'
        "[homes]\n",
        encoding="utf-8",
    )
    return path


def test_invalid_homes_config_blocks_partial_usage_before_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _write_sync_config(tmp_path / "config.toml", tmp_path / "agents")
    config.write_text("unexpected = 1\n" + config.read_text() + 'codex = "codex"\n')
    marker = tmp_path / "ran"
    rl = _write_fake_rl(
        tmp_path / "fake-rl", f"from pathlib import Path; Path({str(marker)!r}).touch()"
    )
    usage = tmp_path / "usage.toml"
    usage.write_text(
        f'at = "06:00"\nringleader = "{rl}"\n[roots]\npi = "{tmp_path}/pi"\nclaude = []\n'
    )
    options = ["--config", str(usage), "--state-dir", str(tmp_path / "state"), "--json"]
    assert main(["usage", "refresh", *options]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "config_unreadable"
    assert main(["usage", "report", *options]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unreadable"
    assert not marker.exists()


def test_usage_schedule_uses_configured_homes(tmp_path: Path) -> None:
    config = _write_sync_config(tmp_path / "config.toml", tmp_path / "agents")
    config.write_text(config.read_text() + 'pi = "~/pi"\n')
    usage = tmp_path / "usage.toml"
    usage.write_text('at = "06:00"\n')
    calls: list[Sequence[str]] = []
    assert (
        schedule_refresh_with(
            usage,
            tmp_path / "state",
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 7, tzinfo=UTC),
            spawner=lambda argv, env: calls.append(argv),
        )
        == "started"
    )
    assert calls == [
        [
            sys.executable,
            "-I",
            "-m",
            "slimemold",
            "usage",
            "refresh",
            "--as-clock",
            "--day",
            "2026-03-29",
        ]
    ]


@pytest.mark.parametrize(
    ("roots", "expected"),
    [
        pytest.param(
            "",
            [
                ("antigravity", "ag/.gemini/antigravity-cli"),
                ("claude", "claude/projects"),
                ("codex", "codex"),
                ("pi", "pi/sessions"),
            ],
            id="derived",
        ),
        pytest.param(
            '[roots]\nclaude = ["{0}/one", "{0}/two", "{0}/one"]\n',
            [
                ("antigravity", "ag/.gemini/antigravity-cli"),
                ("claude", "one"),
                ("claude", "two"),
                ("codex", "codex"),
                ("pi", "pi/sessions"),
            ],
            id="partial",
        ),
        pytest.param(
            "[roots]\npi = []\n",
            [
                ("antigravity", "ag/.gemini/antigravity-cli"),
                ("claude", "claude/projects"),
                ("codex", "codex"),
            ],
            id="excluded",
        ),
        pytest.param(
            '[roots]\nantigravity = "{0}/a"\nclaude = "{0}/b"\ncodex = "{0}/c"\npi = "{0}/d"\n',
            [("antigravity", "a"), ("claude", "b"), ("codex", "c"), ("pi", "d")],
            id="explicit",
        ),
    ],
)
def test_usage_sources_from_config_homes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], roots: str, expected: list[tuple[str, str]]
) -> None:
    config = _write_sync_config(tmp_path / "config.toml", tmp_path / "agents")
    config.write_text(
        config.read_text() + 'antigravity = "ag"\nclaude = "claude"\ncodex = "codex"\npi = "pi"\n'
    )
    args = tmp_path / "args.json"
    harnesses = sorted({harness for harness, _ in expected})
    rl = _write_fake_rl(
        tmp_path / "fake-rl",
        "import json, sys\n"
        f"with open({str(args)!r}, 'w') as f: json.dump(sys.argv[1:], f)\n"
        f"doc = {_sample_daily_export()!r}\n"
        "doc['day'] = sys.argv[sys.argv.index('--day') + 1]\n"
        f"doc['coverage'].extend(dict(doc['coverage'][1], harness=h) for h in {harnesses[2:]!r})\n"
        "print(json.dumps(doc))",
    )
    usage = tmp_path / "usage.toml"
    usage.write_text(
        f'at = "06:00"\nzone = "Europe/Berlin"\nringleader = "{rl}"\n' + roots.format(tmp_path)
    )
    options = ["--config", str(usage), "--state-dir", str(tmp_path / "state"), "--json"]
    assert main(["usage", "refresh", *options]) == 0
    refresh = json.loads(capsys.readouterr().out)
    assert refresh["status"] == "partial"
    argv = json.loads(args.read_text())
    assert argv[:7] == [
        "usage",
        "daily",
        "--zone",
        "Europe/Berlin",
        "--day",
        refresh["day"],
        "--totals",
    ]
    sources = [argv[i : i + 4] for i in range(7, len(argv), 4)]
    assert sources == [
        ["--source", harness, "exclusive", str(tmp_path / path)] for harness, path in expected
    ]
    assert main(["usage", "report", *options]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok"
    assert [item["harness"] for item in report["coverage"]] == harnesses


def _write_explicit_group_roots(path: Path, extra: str = "") -> None:
    path.write_text(
        path.read_text().split("[roots]")[0]
        + '[roots]\nclaude = "/synthetic/claude"\ncodex = "/synthetic/codex"\n'
        'pi = "/synthetic/pi"\nantigravity = "/synthetic/ag"\n' + extra
    )


def test_report_emits_groups_and_costs_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 8, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )

    manifest = 'harness = "claude"\nmodel = "claude-sonnet"\neffort = "medium"\n'
    agents = tmp_path / "agents"
    for rel in ("leads/alpha-lead/agent.toml", "keepers/beta-keeper/agent.toml"):
        p = agents / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(manifest, encoding="utf-8")

    cfg_dir = tmp_path / "cfg"
    _write_sync_config(cfg_dir / "config.toml", agents)
    state = tmp_path / "state"
    launches = state / "launches"

    stamp = datetime(2026, 3, 29, 10, 0, tzinfo=UTC)
    procs = {
        100: Process(1, stamp, "host"),
        101: Process(100, stamp, "claude"),
        200: Process(1, stamp, "host"),
        201: Process(200, stamp, "claude"),
        300: Process(1, stamp, "host"),
        301: Process(300, stamp, "claude"),
    }

    receipt = dispatch.record_request(
        state, dispatch.Request("proj-x", "t1", "alpha-lead", "mid", "B")
    )
    attempt = dispatch.begin_attempt(state, receipt).id
    spore_sid = str(UUID(attempt))
    launch_records.started(
        launch_records.Launch(f"spore-{attempt}", attempt, launches),
        launch_records.Member(Kind.CLAUDE, "1" * 32, 100, 101, spore_sid),
        procs,
    )
    launch_records.started(
        launch_records.Launch("alpha-lead", "2" * 32, launches),
        launch_records.Member(Kind.CLAUDE, "3" * 32, 200, 201, "lead-sid"),
        procs,
    )
    launch_records.started(
        launch_records.Launch("beta-keeper", "4" * 32, launches),
        launch_records.Member(Kind.CLAUDE, "5" * 32, 300, 301, "keeper-sid"),
        procs,
    )

    export = {
        **_sample_daily_export("2026-03-29"),
        "totals": [
            {
                "harness": "claude",
                "session_id": spore_sid,
                "root_session_id": None,
                "parent_session_id": None,
                "model": "claude-sonnet",
                "input": 100,
                "output": 20,
                "cache_read": 0,
                "cache_write": 0,
                "cost": 0.4,
            },
            {
                "harness": "claude",
                "session_id": "spore-sub-sid",
                "root_session_id": spore_sid,
                "parent_session_id": spore_sid,
                "model": "claude-sonnet",
                "input": 50,
                "output": 10,
                "cache_read": 0,
                "cache_write": 0,
                "cost": 0.1,
            },
            {
                "harness": "claude",
                "session_id": "lead-sid",
                "root_session_id": None,
                "parent_session_id": None,
                "model": "claude-sonnet",
                "input": 40,
                "output": 8,
                "cache_read": 0,
                "cache_write": 0,
                "cost": 0.25,
            },
            {
                "harness": "claude",
                "session_id": "lead-sub-sid",
                "root_session_id": "lead-sid",
                "parent_session_id": "lead-sid",
                "model": "claude-sonnet",
                "input": 10,
                "output": 2,
                "cache_read": 0,
                "cache_write": 0,
                "cost": None,
            },
            {
                "harness": "claude",
                "session_id": "keeper-sid",
                "root_session_id": None,
                "parent_session_id": None,
                "model": "claude-sonnet",
                "input": 30,
                "output": 5,
                "cache_read": 0,
                "cache_write": 0,
                "cost": None,
            },
            {
                "harness": "claude",
                "session_id": "unknown-sid",
                "root_session_id": None,
                "parent_session_id": None,
                "model": "claude-sonnet",
                "input": 12,
                "output": 3,
                "cache_read": 0,
                "cache_write": 0,
            },
        ],
    }
    rl = _write_fake_rl(
        tmp_path / "rl-groups",
        f"import json; print(json.dumps({export!r}))",
    )
    cfg = _write_config(cfg_dir / "usage.toml", rl_path=rl)
    assert (
        main(["usage", "refresh", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    )
    capsys.readouterr()

    # Saved report on disk omits group so #287 can read it without archiving
    saved_on_disk = json.loads((state / REPORT_NAME).read_text(encoding="utf-8"))
    assert all("group" not in row for row in saved_on_disk["rows"])

    # Both --json and plain usage report carry group, cost, and cost_partial
    for flag in (["--json"], []):
        assert (
            main(["usage", "report", "--config", str(cfg), "--state-dir", str(state), *flag]) == 0
        )
        rep = json.loads(capsys.readouterr().out)
        assert rep["status"] == "ok"
        by_key = {
            (r["agent"], r["project"]): (r["group"], r["input"], r["cost"], r["cost_partial"])
            for r in rep["rows"]
        }
        assert by_key == {
            ("alpha-lead", "proj-x"): ("spore", 150, pytest.approx(0.5), False),
            ("alpha-lead", None): ("leads", 50, 0.25, True),
            ("beta-keeper", None): ("keepers", 30, None, False),
            (None, None): (None, 12, None, False),
        }

    # Unreadable sync config keeps all rows and spores, setting permanent-agent groups to null
    _write_explicit_group_roots(cfg)
    (cfg_dir / "config.toml").write_text("not = [valid", encoding="utf-8")
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state), "--json"]) == 0
    degraded = json.loads(capsys.readouterr().out)
    assert degraded["status"] == "ok"
    degraded_groups = {(r["agent"], r["project"]): r["group"] for r in degraded["rows"]}
    assert degraded_groups == {
        ("alpha-lead", "proj-x"): "spore",
        ("alpha-lead", None): None,
        ("beta-keeper", None): None,
        (None, None): None,
    }


def _group_row(
    agent: str | None, project: str | None, model: str, tokens: int
) -> dict[str, object]:
    return {
        "day": "2026-03-29",
        "agent": agent,
        "project": project,
        "harness": "claude",
        "model": model,
        "input": tokens,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "cost": None,
        "cost_partial": False,
    }


def _write_saved_group_report(state: Path) -> Path:
    doc = {
        "schema_version": 1,
        "status": "ok",
        "generated_at": 1774846800,
        "zone": "Europe/Berlin",
        "days": ["2026-03-29"],
        "warnings": [],
        "rows": [
            _group_row("gamma-lead", None, "model-main", 40),
            _group_row("gamma-lead", None, "model-child", 10),
            _group_row("delta-keeper", None, "model-main", 30),
            _group_row("epsilon-lead", None, "model-main", 12),
            _group_row("epsilon-lead", "proj-y", "model-main", 15),
            _group_row("eta-keeper", None, "model-main", 20),
            _group_row(None, None, "model-main", 12),
        ],
        "coverage": [
            {
                "day": "2026-03-29",
                "harness": "claude",
                "complete": True,
                "reason": None,
                "excluded_sessions": 0,
            }
        ],
    }
    path = state / REPORT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_group_config(
    path: Path, rl_path: Path, *, extra: str = "", paused: bool = False
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'at = "06:00"\n'
        'zone = "Europe/Berlin"\n'
        f"paused = {'true' if paused else 'false'}\n"
        "timeout_seconds = 30\n"
        f'ringleader = "{rl_path}"\n'
        "\n[roots]\n"
        'claude = "/synthetic/CANARY_CLAUDE_ROOT"\n'
        f"{extra}",
        encoding="utf-8",
    )
    return path


def test_report_configured_agent_groups_override_folders_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 3, 30, 8, 0, tzinfo=BERLIN)
    monkeypatch.setattr(
        usage_cli,
        "run",
        lambda args, *, now=lambda: now: (
            usage_cli._run_refresh(args, now)
            if args.usage_command == "refresh"
            else usage_cli._run_report(args, now)
        ),
    )
    manifest = 'harness = "claude"\nmodel = "claude-sonnet"\neffort = "medium"\n'
    agents = tmp_path / "agents"
    for rel in (
        "gamma-lead/agent.toml",
        "delta-keeper/agent.toml",
        "leads/epsilon-lead/agent.toml",
        "vaults/eta-keeper/agent.toml",
    ):
        p = agents / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(manifest, encoding="utf-8")

    cfg_dir = tmp_path / "cfg"
    _write_sync_config(cfg_dir / "config.toml", agents)
    state = tmp_path / "state"
    _write_saved_group_report(state)
    saved_bytes = (state / REPORT_NAME).read_bytes()
    marker = tmp_path / "rl-ran"
    rl = _write_fake_rl(
        tmp_path / "rl-bomb",
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
    )
    cfg = cfg_dir / "usage.toml"

    def report() -> Any:
        assert (
            main(["usage", "report", "--config", str(cfg), "--state-dir", str(state), "--json"])
            == 0
        )
        return json.loads(capsys.readouterr().out)

    def groups(rep: Any) -> dict[tuple[Any, ...], Any]:
        assert rep["status"] == "ok"
        return {(r["agent"], r["project"], r["model"]): r["group"] for r in rep["rows"]}

    # Baseline without [agent_groups]: root-level agents carry no group
    _write_group_config(cfg, rl)
    baseline = report()
    assert groups(baseline) == {
        ("gamma-lead", None, "model-main"): None,
        ("gamma-lead", None, "model-child"): None,
        ("delta-keeper", None, "model-main"): None,
        ("epsilon-lead", None, "model-main"): "leads",
        ("epsilon-lead", "proj-y", "model-main"): "spore",
        ("eta-keeper", None, "model-main"): "vaults",
        (None, None, "model-main"): None,
    }

    # Two root-level agents get different configured groups without moving them;
    # a configured alias overrides the folder; spore, unowned and unmatched stay as they are
    _write_group_config(
        cfg,
        rl,
        extra=(
            "[agent_groups]\n"
            'gamma-lead = "alpha group"\n'
            'delta-keeper = "beta group"\n'
            'epsilon-lead = "ops desk"\n'
            'phantom-agent = "ghosts"\n'
        ),
    )
    grouped = report()
    assert groups(grouped) == {
        ("gamma-lead", None, "model-main"): "alpha group",
        ("gamma-lead", None, "model-child"): "alpha group",
        ("delta-keeper", None, "model-main"): "beta group",
        ("epsilon-lead", None, "model-main"): "ops desk",
        ("epsilon-lead", "proj-y", "model-main"): "spore",
        ("eta-keeper", None, "model-main"): "vaults",
        (None, None, "model-main"): None,
    }
    # A derived token of the configured agent joins its group; the unknown row stays unknown
    alpha_inputs = sorted(r["input"] for r in grouped["rows"] if r["group"] == "alpha group")
    assert alpha_inputs == [10, 40]
    assert [r["input"] for r in grouped["rows"] if r["group"] is None] == [12]

    # Grouping is the only difference from the baseline projection
    def strip(doc: Any) -> str:
        return json.dumps({**doc, "rows": [{**r, "group": None} for r in doc["rows"]]})

    assert strip(grouped) == strip(baseline)

    # An empty or removed table restores the folder results exactly
    _write_group_config(cfg, rl, extra="[agent_groups]\n")
    assert report() == baseline
    _write_group_config(cfg, rl)
    assert report() == baseline

    # A configured alias still applies when the agents dir cannot be read
    (cfg_dir / "config.toml").write_text("not = [valid", encoding="utf-8")
    _write_explicit_group_roots(cfg, '[agent_groups]\ngamma-lead = "alpha group"\n')
    degraded = groups(report())
    assert degraded[("gamma-lead", None, "model-main")] == "alpha group"
    assert degraded[("epsilon-lead", None, "model-main")] is None
    assert degraded[("eta-keeper", None, "model-main")] is None
    assert degraded[("epsilon-lead", "proj-y", "model-main")] == "spore"

    # A paused config with a table still projects the paused state
    _write_sync_config(cfg_dir / "config.toml", agents)
    _write_group_config(cfg, rl, paused=True, extra='[agent_groups]\ngamma-lead = "alpha group"\n')
    paused_rep = report()
    assert paused_rep["status"] == "paused"
    assert paused_rep["rows"] == []

    # A malformed table makes the config unreadable, exactly like any other bad key
    _write_group_config(cfg, rl, extra='[agent_groups]\nbad name = "ops"\n')
    assert report()["status"] == "unreadable"

    # The report read invoked no Ringleader and rewrote no saved bytes
    assert not marker.exists()
    assert (state / REPORT_NAME).read_bytes() == saved_bytes


def _clean_export(day: str, claude_tokens: int, ag_tokens: int = 50) -> dict[str, object]:
    doc = _sample_daily_export(day)
    coverage = doc["coverage"]
    totals = doc["totals"]
    assert isinstance(coverage, list) and isinstance(totals, list)
    coverage[0].update(complete=True, reason=None, day_missing_usage=0, gaps={})
    totals[0]["input"] = claude_tokens
    totals.append({**totals[0], "harness": "antigravity", "input": ag_tokens})
    return doc


def _stub_as_clock(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(None, home / "pause"),
    )
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _marker: service_policy.StartDecision("allowed", "test clock is running"),
    )
    monkeypatch.setattr("slimemold.config.clock_install.discover", lambda _home, _uid: None)


@pytest.mark.parametrize("later_tokens", [230, 120])
def test_schedule_recheck_replaces_early_clean_snapshot_higher_and_lower(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    later_tokens: int,
) -> None:
    now = datetime(2026, 3, 30, 0, 30, tzinfo=BERLIN)
    state = tmp_path / ".local/state/slimemold/clock"
    export = tmp_path / "export.json"
    rl = _write_fake_rl(
        tmp_path / "rl",
        f"from pathlib import Path; print(Path({str(export)!r}).read_text())",
    )
    cfg = _write_config(
        tmp_path / ".config/slimemold/usage.toml",
        rl_path=rl,
        at="00:30",
        recheck_at="08:30",
    )
    _stub_as_clock(monkeypatch, tmp_path)
    run_usage = usage_cli.run
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))

    spawned: list[list[str]] = []

    def spawn_refresh(argv: Sequence[str], _env: Mapping[str, str]) -> None:
        spawned.append(list(argv))
        assert main([*argv[4:], "--json"]) == 0
        capsys.readouterr()

    def claude_input() -> int:
        assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state)]) == 0
        doc = json.loads(capsys.readouterr().out)
        return next(int(r["input"]) for r in doc["rows"] if r["harness"] == "claude")

    export.write_text(json.dumps(_clean_export("2026-03-29", 160)), encoding="utf-8")
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    assert claude_input() == 160

    export.write_text(json.dumps(_clean_export("2026-03-29", later_tokens)), encoding="utf-8")
    now = datetime(2026, 3, 30, 8, 25, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "done"
    )
    assert claude_input() == 160
    assert len(spawned) == 1

    now = datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    assert claude_input() == later_tokens
    assert len(spawned) == 2

    for hour, minute in ((8, 35), (9, 30), (14, 0)):
        now = datetime(2026, 3, 30, hour, minute, tzinfo=BERLIN)
        assert (
            schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
            == "done"
        )
    assert len(spawned) == 2

    saved_on_disk = json.loads((state / REPORT_NAME).read_text(encoding="utf-8"))
    assert set(saved_on_disk) <= {
        "schema_version",
        "status",
        "generated_at",
        "zone",
        "days",
        "warnings",
        "rows",
        "coverage",
        "attribution_incomplete_days",
    }


def test_schedule_recheck_missed_early_slot_and_manual_refreshes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stub_as_clock(monkeypatch, tmp_path)
    run_usage = usage_cli.run
    now = datetime(2026, 3, 30, 9, 0, tzinfo=BERLIN)
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))

    export = tmp_path / "export.json"
    rl = _write_fake_rl(
        tmp_path / "rl",
        f"from pathlib import Path; print(Path({str(export)!r}).read_text())",
    )
    cfg = _write_config(
        tmp_path / ".config/slimemold/usage.toml",
        rl_path=rl,
        at="00:30",
        recheck_at="08:30",
    )
    state = tmp_path / ".local/state/slimemold/clock"
    spawned: list[list[str]] = []

    def spawn_refresh(argv: Sequence[str], _env: Mapping[str, str]) -> None:
        spawned.append(list(argv))
        assert main([*argv[4:], "--json"]) == 0
        capsys.readouterr()

    # Early slot missed: first clean read starts after recheck_at -> runs once, not twice
    export.write_text(json.dumps(_clean_export("2026-03-29", 210)), encoding="utf-8")
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    assert len(spawned) == 1
    now = datetime(2026, 3, 30, 10, 0, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "done"
    )
    assert len(spawned) == 1

    # Fresh state: early clean read + manual different-day refresh after cutoff does not suppress
    state2 = tmp_path / "state2"
    now = datetime(2026, 3, 30, 0, 30, tzinfo=BERLIN)
    export.write_text(json.dumps(_clean_export("2026-03-29", 160)), encoding="utf-8")
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg),
                "--state-dir",
                str(state2),
                "--day",
                "2026-03-29",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    now = datetime(2026, 3, 30, 9, 0, tzinfo=BERLIN)
    export.write_text(json.dumps(_clean_export("2026-03-28", 90)), encoding="utf-8")
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg),
                "--state-dir",
                str(state2),
                "--day",
                "2026-03-28",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        schedule_refresh_with(
            cfg,
            state2,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 9, 5, tzinfo=BERLIN),
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "started"
    )
    assert len(spawned) == 2

    # Manual same-day refresh started BEFORE cutoff (08:29) does not satisfy 08:30 cutoff
    state3 = tmp_path / "state3"
    now = datetime(2026, 3, 30, 8, 29, tzinfo=BERLIN)
    export.write_text(json.dumps(_clean_export("2026-03-29", 180)), encoding="utf-8")
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg),
                "--state-dir",
                str(state3),
                "--day",
                "2026-03-29",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        schedule_refresh_with(
            cfg,
            state3,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 8, 35, tzinfo=BERLIN),
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "started"
    )
    assert len(spawned) == 3

    # Manual same-day refresh started AT/AFTER cutoff (08:30) counts for the recheck slot
    now = datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN)
    export.write_text(json.dumps(_clean_export("2026-03-29", 240)), encoding="utf-8")
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg),
                "--state-dir",
                str(state3),
                "--day",
                "2026-03-29",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        schedule_refresh_with(
            cfg,
            state3,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 8, 35, tzinfo=BERLIN),
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "done"
    )
    assert len(spawned) == 3


def test_schedule_recheck_exhausted_early_retries_and_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stub_as_clock(monkeypatch, tmp_path)
    run_usage = usage_cli.run
    now = datetime(2026, 3, 30, 0, 30, tzinfo=BERLIN)
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))

    export = tmp_path / "export.json"
    fail_flag = tmp_path / "fail"
    rl = _write_fake_rl(
        tmp_path / "rl",
        f"import sys; from pathlib import Path\n"
        f"if Path({str(fail_flag)!r}).exists(): sys.exit(1)\n"
        f"print(Path({str(export)!r}).read_text())\n",
    )
    cfg = _write_config(
        tmp_path / ".config/slimemold/usage.toml",
        rl_path=rl,
        at="00:30",
        recheck_at="08:30",
    )
    state = tmp_path / ".local/state/slimemold/clock"

    def spawn_refresh(argv: Sequence[str], _env: Mapping[str, str]) -> None:
        main([*argv[4:], "--json"])
        capsys.readouterr()

    # Early slot fails 3 times and is throttled; recheck slot still gets a bounded chance
    fail_flag.write_text("1", encoding="utf-8")
    for hour in (0, 1, 2):
        now = datetime(2026, 3, 30, hour, 30, tzinfo=BERLIN)
        assert (
            schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
            == "started"
        )
    now = datetime(2026, 3, 30, 3, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "throttled"
    )

    # Recheck opens at 08:30: fails attempt 1, throttles at 08:35, recovers at 09:30
    now = datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    now = datetime(2026, 3, 30, 8, 35, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "throttled"
    )
    fail_flag.unlink()
    export.write_text(json.dumps(_clean_export("2026-03-29", 190)), encoding="utf-8")
    now = datetime(2026, 3, 30, 9, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    now = datetime(2026, 3, 30, 10, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "done"
    )


def test_schedule_recheck_source_gap_preserves_clean_figures_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_usage = usage_cli.run
    now = datetime(2026, 3, 30, 0, 30, tzinfo=BERLIN)
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))

    export = tmp_path / "export.json"
    rl = _write_fake_rl(
        tmp_path / "rl",
        f"from pathlib import Path; print(Path({str(export)!r}).read_text())",
    )
    cfg = _write_config(
        tmp_path / ".config/slimemold/usage.toml",
        rl_path=rl,
        at="00:30",
        recheck_at="08:30",
    )
    state_gap = tmp_path / "state-gap"
    export.write_text(json.dumps(_clean_export("2026-03-29", 250, 50)), encoding="utf-8")
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg),
                "--state-dir",
                str(state_gap),
                "--day",
                "2026-03-29",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    gapped = _clean_export("2026-03-29", 150, 40)
    cov = gapped["coverage"]
    assert isinstance(cov, list)
    cov[1].update(complete=False, reason="source_changed", gaps={"source_changed": 1})
    export.write_text(json.dumps(gapped), encoding="utf-8")

    def spawn_state_gap(argv: Sequence[str], _env: Mapping[str, str]) -> None:
        assert (
            main(
                [
                    "usage",
                    "refresh",
                    "--config",
                    str(cfg),
                    "--state-dir",
                    str(state_gap),
                    "--day",
                    argv[-1],
                    "--json",
                ]
            )
            == 0
        )
        capsys.readouterr()

    now = datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(
            cfg, state_gap, home=tmp_path, env={}, now=now, spawner=spawn_state_gap
        )
        == "started"
    )
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state_gap)]) == 0
    after_gap = json.loads(capsys.readouterr().out)
    assert {r["harness"]: r["input"] for r in after_gap["rows"]} == {
        "antigravity": 40,
        "claude": 250,
    }
    now = datetime(2026, 3, 30, 8, 35, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(
            cfg, state_gap, home=tmp_path, env={}, now=now, spawner=spawn_state_gap
        )
        == "throttled"
    )
    export.write_text(json.dumps(_clean_export("2026-03-29", 310, 45)), encoding="utf-8")
    now = datetime(2026, 3, 30, 9, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(
            cfg, state_gap, home=tmp_path, env={}, now=now, spawner=spawn_state_gap
        )
        == "started"
    )
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state_gap)]) == 0
    recovered = json.loads(capsys.readouterr().out)
    assert {r["harness"]: r["input"] for r in recovered["rows"]} == {
        "antigravity": 45,
        "claude": 310,
    }
    now = datetime(2026, 3, 30, 10, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(
            cfg, state_gap, home=tmp_path, env={}, now=now, spawner=spawn_state_gap
        )
        == "done"
    )


def test_schedule_recheck_dst_transitions_and_local_day_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stub_as_clock(monkeypatch, tmp_path)
    run_usage = usage_cli.run
    now = datetime(2026, 10, 25, 0, 30, tzinfo=BERLIN)
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))

    export = tmp_path / "export.json"
    rl = _write_fake_rl(
        tmp_path / "rl",
        f"from pathlib import Path; print(Path({str(export)!r}).read_text())",
    )
    cfg = _write_config(
        tmp_path / ".config/slimemold/usage.toml",
        rl_path=rl,
        at="00:30",
        recheck_at="02:30",
    )
    state = tmp_path / ".local/state/slimemold/clock"
    spawned: list[list[str]] = []

    def spawn_refresh(argv: Sequence[str], _env: Mapping[str, str]) -> None:
        spawned.append(list(argv))
        assert main([*argv[4:], "--json"]) == 0
        capsys.readouterr()

    # Fall-back repeated 02:30 in Europe/Berlin (2026-10-25): no DST double-read
    export.write_text(json.dumps(_clean_export("2026-10-24", 100)), encoding="utf-8")
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    now = datetime(2026, 10, 25, 2, 30, tzinfo=BERLIN, fold=0)
    export.write_text(json.dumps(_clean_export("2026-10-24", 150)), encoding="utf-8")
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    for repeated in (
        datetime(2026, 10, 25, 2, 15, tzinfo=BERLIN, fold=1),
        datetime(2026, 10, 25, 2, 30, tzinfo=BERLIN, fold=1),
        datetime(2026, 10, 25, 3, 30, tzinfo=BERLIN),
    ):
        now = repeated
        assert (
            schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
            == "done"
        )
    assert len(spawned) == 2

    # Spring-forward skipped 02:30 in Europe/Berlin (2026-03-29): due at 03:00 CEST, once
    now = datetime(2026, 3, 29, 0, 30, tzinfo=BERLIN)
    export.write_text(json.dumps(_clean_export("2026-03-28", 110)), encoding="utf-8")
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    now = datetime(2026, 3, 29, 1, 59, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "done"
    )
    now = datetime(2026, 3, 29, 3, 0, tzinfo=BERLIN)
    export.write_text(json.dumps(_clean_export("2026-03-28", 170)), encoding="utf-8")
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    now = datetime(2026, 3, 29, 3, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "done"
    )
    assert len(spawned) == 4

    # Local-day boundary: no catch-up of older closed days
    now = datetime(2026, 3, 30, 0, 5, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "not-due"
    )
    now = datetime(2026, 3, 30, 0, 30, tzinfo=BERLIN)
    export.write_text(json.dumps(_clean_export("2026-03-29", 200)), encoding="utf-8")
    assert (
        schedule_refresh_with(cfg, state, home=tmp_path, env={}, now=now, spawner=spawn_refresh)
        == "started"
    )
    assert spawned[-1][-1] == "2026-03-29"


def test_schedule_recheck_old_format_default_off_busy_and_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "state"
    state.mkdir(parents=True)
    early_ts = int(datetime(2026, 3, 30, 0, 30, tzinfo=BERLIN).timestamp())
    saved = {
        "schema_version": 1,
        "status": "ok",
        "generated_at": early_ts,
        "zone": "Europe/Berlin",
        "days": ["2026-03-29"],
        "warnings": [],
        "rows": [],
        "coverage": [
            {
                "day": "2026-03-29",
                "harness": "claude",
                "complete": True,
                "reason": None,
                "excluded_sessions": 0,
            }
        ],
    }
    fd = os.open(state / REPORT_NAME, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(saved) + "\n")
    fd_sched = os.open(
        state / usage_cli.SCHEDULE_STATE_NAME, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
    )
    with os.fdopen(fd_sched, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"day": "2026-03-29", "last_attempt_at": early_ts, "attempts": 1}))

    spawned: list[list[str]] = []
    # Default-off control (no recheck_at): old format stays done
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path="/synthetic/rl", at="00:30")
    at_recheck = datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=at_recheck,
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "done"
    )
    assert not spawned

    # Opt-in recheck_at: paused skips, busy does not burn an attempt, then starts
    _write_config(cfg, rl_path="/synthetic/rl", at="00:30", recheck_at="08:30", paused=True)
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=at_recheck,
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "skipped"
    )
    _write_config(cfg, rl_path="/synthetic/rl", at="00:30", recheck_at="08:30", paused=False)
    fd_lock = os.open(state / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd_lock, "r+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (
            schedule_refresh_with(
                cfg,
                state,
                home=tmp_path,
                env={},
                now=at_recheck,
                spawner=lambda argv, _env: spawned.append(list(argv)),
            )
            == "busy"
        )
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=at_recheck,
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "started"
    )
    assert len(spawned) == 1

    # Bad recheck_at in usage.toml: scheduler errors and read-only report shows unreadable
    cfg.write_text(
        'at = "08:30"\nrecheck_at = "08:30"\nzone = "Europe/Berlin"\n'
        '[roots]\nclaude = "/synthetic/claude"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        usage_cli, "run", lambda args, *, now=lambda: at_recheck: usage_cli._run_report(args, now)
    )
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=at_recheck,
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "error"
    )
    capsys.readouterr()
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unreadable"


def test_default_off_controls_and_schedule_state_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime(2026, 3, 30, 9, 0, tzinfo=BERLIN)
    run_usage = usage_cli.run
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))
    rl = _write_fake_rl(
        tmp_path / "rl",
        f"import json; print(json.dumps({_clean_export('2026-03-29', 125)!r}))",
    )

    # Default-off: refresh never creates or requires usage-refresh.json (even if blocked by a dir)
    cfg_off = _write_config(tmp_path / "off/usage.toml", rl_path=rl, at="00:30")
    for blocked in (False, True):
        state = tmp_path / f"state-off-{blocked}"
        state.mkdir(parents=True)
        sched = state / usage_cli.SCHEDULE_STATE_NAME
        if blocked:
            sched.mkdir()
        assert (
            main(
                [
                    "usage",
                    "refresh",
                    "--config",
                    str(cfg_off),
                    "--state-dir",
                    str(state),
                    "--day",
                    "2026-03-29",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["status"] == "ok"
        assert not sched.is_file()

    # Default-off DST control: second fold 02:01 before at="02:30" stays not-due
    cfg_dst = _write_config(tmp_path / "dst/usage.toml", rl_path=rl, at="02:30")
    fall_back = datetime(2026, 10, 25, 2, 1, tzinfo=BERLIN, fold=1)
    assert (
        schedule_refresh_with(
            cfg_dst,
            tmp_path / "state-dst",
            home=tmp_path,
            env={},
            now=fall_back,
            spawner=lambda _argv, _env: None,
        )
        == "not-due"
    )

    # Opt-in: if usage-refresh.json fails after report commit, distinguish the error
    cfg_on = _write_config(tmp_path / "on/usage.toml", rl_path=rl, at="00:30", recheck_at="08:30")
    state_on = tmp_path / "state-on"
    state_on.mkdir()
    (state_on / usage_cli.SCHEDULE_STATE_NAME).mkdir()
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg_on),
                "--state-dir",
                str(state_on),
                "--day",
                "2026-03-29",
                "--json",
            ]
        )
        == 1
    )
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["reason"] == "schedule_state_unreadable"
    assert main(["usage", "report", "--config", str(cfg_on), "--state-dir", str(state_on)]) == 0
    assert json.loads(capsys.readouterr().out)["days"] == ["2026-03-29"]
    # Without recorded freshness evidence, late slot is not silently treated as done
    (state_on / usage_cli.SCHEDULE_STATE_NAME).rmdir()
    spawned: list[list[str]] = []
    assert (
        schedule_refresh_with(
            cfg_on,
            state_on,
            home=tmp_path,
            env={},
            now=now,
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "started"
    )
    assert len(spawned) == 1

    # Opt-in: write failure when saving schedule state after commit is also distinguished
    state_write_err = tmp_path / "state-write-err"
    orig_replace = files.replace_file

    def fail_schedule_write(path: Path, contents: str, *, durable: bool = False) -> None:
        if path.name == usage_cli.SCHEDULE_STATE_NAME:
            raise OSError("disk full")
        orig_replace(path, contents, durable=durable)

    monkeypatch.setattr(usage_cli, "replace_file", fail_schedule_write)
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg_on),
                "--state-dir",
                str(state_write_err),
                "--day",
                "2026-03-29",
                "--json",
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["reason"] == "schedule_state_write_failed"
    assert (
        main(["usage", "report", "--config", str(cfg_on), "--state-dir", str(state_write_err)]) == 0
    )
    assert json.loads(capsys.readouterr().out)["days"] == ["2026-03-29"]


def test_schedule_recheck_retains_hour_throttle_across_slot_boundary(tmp_path: Path) -> None:
    cfg = _write_config(
        tmp_path / "cfg/usage.toml", rl_path="/synthetic/rl", at="00:30", recheck_at="08:30"
    )
    state = tmp_path / "state"
    spawned: list[list[str]] = []
    cutoff = datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN)

    # Early tick at 08:29 starts; 08:30 and 08:31 throttle; 09:29 starts recheck slot
    outcomes = [
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=when,
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        for when in (
            cutoff - timedelta(minutes=1),
            cutoff,
            cutoff + timedelta(minutes=1),
            cutoff + timedelta(minutes=59),
        )
    ]
    assert outcomes == ["started", "throttled", "throttled", "started"]
    assert len(spawned) == 2

    # Exhausted early attempts at 06:00/07:00/08:00 throttle at 08:30 and allow recheck at 09:00
    state2 = tmp_path / "state2"
    spawned2: list[list[str]] = []
    for hour in (6, 7, 8):
        assert (
            schedule_refresh_with(
                cfg,
                state2,
                home=tmp_path,
                env={},
                now=datetime(2026, 3, 30, hour, 0, tzinfo=BERLIN),
                spawner=lambda argv, _env: spawned2.append(list(argv)),
            )
            == "started"
        )
    assert (
        schedule_refresh_with(
            cfg,
            state2,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN),
            spawner=lambda argv, _env: spawned2.append(list(argv)),
        )
        == "throttled"
    )
    assert (
        schedule_refresh_with(
            cfg,
            state2,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 9, 0, tzinfo=BERLIN),
            spawner=lambda argv, _env: spawned2.append(list(argv)),
        )
        == "started"
    )
    assert len(spawned2) == 4


def test_delayed_scheduled_child_skips_after_concurrent_clean_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stub_as_clock(monkeypatch, tmp_path)
    run_usage = usage_cli.run
    now = datetime(2026, 3, 30, 0, 30, tzinfo=BERLIN)
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))

    export = tmp_path / "export.json"
    scans = tmp_path / "scans.txt"
    scans.write_text("0", encoding="utf-8")
    rl = _write_fake_rl(
        tmp_path / "rl",
        "from pathlib import Path\n"
        f"c = Path({str(scans)!r})\n"
        "c.write_text(str(int(c.read_text()) + 1))\n"
        f"print(Path({str(export)!r}).read_text())\n",
    )
    cfg = _write_config(
        tmp_path / ".config/slimemold/usage.toml",
        rl_path=rl,
        at="00:30",
        recheck_at="08:30",
    )
    state = tmp_path / ".local/state/slimemold/clock"

    def claude_input() -> int:
        assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state)]) == 0
        doc = json.loads(capsys.readouterr().out)
        return next(int(r["input"]) for r in doc["rows"] if r["harness"] == "claude")

    # 1. Early clean report at 00:30 saves 160
    export.write_text(json.dumps(_clean_export("2026-03-29", 160)), encoding="utf-8")
    detained: list[list[str]] = []
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=now,
            spawner=lambda argv, _env: detained.append(list(argv)),
        )
        == "started"
    )
    assert "--scheduled" in detained[0]
    assert main([*detained[0][4:], "--json"]) == 0
    capsys.readouterr()
    assert claude_input() == 160 and scans.read_text() == "1"

    # 2. Scheduled 08:30 child is detained; concurrent clean manual refresh saves 230
    now = datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=now,
            spawner=lambda argv, _env: detained.append(list(argv)),
        )
        == "started"
    )
    export.write_text(json.dumps(_clean_export("2026-03-29", 230)), encoding="utf-8")
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg),
                "--state-dir",
                str(state),
                "--day",
                "2026-03-29",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert claude_input() == 230 and scans.read_text() == "2"

    # Tick at 08:31 sees done; detained child runs with 120 export and skips without scanning
    now = datetime(2026, 3, 30, 8, 31, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=now,
            spawner=lambda argv, _env: detained.append(list(argv)),
        )
        == "done"
    )
    export.write_text(json.dumps(_clean_export("2026-03-29", 120)), encoding="utf-8")
    assert main([*detained[1][4:], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "done"
    assert claude_input() == 230 and scans.read_text() == "2"

    # 3. Explicit --as-clock --day (without --scheduled) still runs and replaces with 120
    now = datetime(2026, 3, 30, 8, 35, tzinfo=BERLIN)
    assert main(["usage", "refresh", "--as-clock", "--day", "2026-03-29", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert claude_input() == 120 and scans.read_text() == "3"

    # 4. --scheduled does not bypass pause or day validation
    assert (
        main(["usage", "refresh", "--as-clock", "--scheduled", "--day", "2026-03-30", "--json"])
        == 1
    )
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_day"
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda _marker: service_policy.StartDecision("paused", "paused"),
    )
    assert (
        main(["usage", "refresh", "--as-clock", "--scheduled", "--day", "2026-03-29", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert scans.read_text() == "3"


def test_delayed_scheduled_child_skips_when_recheck_opt_in_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stub_as_clock(monkeypatch, tmp_path)
    run_usage = usage_cli.run
    now = datetime(2026, 3, 30, 0, 30, tzinfo=BERLIN)
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))

    export = tmp_path / "export.json"
    scans = tmp_path / "scans.txt"
    scans.write_text("0", encoding="utf-8")
    rl = _write_fake_rl(
        tmp_path / "rl",
        "from pathlib import Path\n"
        f"c = Path({str(scans)!r})\n"
        "c.write_text(str(int(c.read_text()) + 1))\n"
        f"print(Path({str(export)!r}).read_text())\n",
    )
    cfg = _write_config(
        tmp_path / ".config/slimemold/usage.toml", rl_path=rl, at="00:30", recheck_at="08:30"
    )
    state = tmp_path / ".local/state/slimemold/clock"
    export.write_text(json.dumps(_clean_export("2026-03-29", 160)), encoding="utf-8")
    detained: list[list[str]] = []
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=now,
            spawner=lambda argv, _env: detained.append(list(argv)),
        )
        == "started"
    )
    assert main([*detained[0][4:], "--json"]) == 0
    capsys.readouterr()

    # Hold the 08:30 --scheduled child, remove recheck_at, make schedule state unreadable
    now = datetime(2026, 3, 30, 8, 30, tzinfo=BERLIN)
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=now,
            spawner=lambda argv, _env: detained.append(list(argv)),
        )
        == "started"
    )
    _write_config(cfg, rl_path=rl, at="00:30")
    (state / usage_cli.SCHEDULE_STATE_NAME).chmod(0o644)
    export.write_text(json.dumps(_clean_export("2026-03-29", 120)), encoding="utf-8")
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=now,
            spawner=lambda argv, _env: detained.append(list(argv)),
        )
        == "done"
    )
    assert main([*detained[1][4:], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "done"
    assert scans.read_text() == "1"
    assert main(["usage", "report", "--config", str(cfg), "--state-dir", str(state)]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert next(int(r["input"]) for r in doc["rows"] if r["harness"] == "claude") == 160


def test_unreadable_schedule_state_fails_closed_without_reset_or_rescan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_usage = usage_cli.run
    now = datetime(2026, 3, 30, 10, 31, tzinfo=BERLIN)
    monkeypatch.setattr(usage_cli, "run", lambda args: run_usage(args, now=lambda: now))

    rl = _write_fake_rl(
        tmp_path / "rl",
        f"import json; print(json.dumps({_clean_export('2026-03-28', 90)!r}))",
    )
    cfg = _write_config(tmp_path / "cfg/usage.toml", rl_path=rl, at="00:30", recheck_at="08:30")
    state = tmp_path / "state"
    spawned: list[list[str]] = []

    # Three late attempts at 08:30, 09:30, 10:30; 10:31 is throttled
    for hour in (8, 9, 10):
        assert (
            schedule_refresh_with(
                cfg,
                state,
                home=tmp_path,
                env={},
                now=datetime(2026, 3, 30, hour, 30, tzinfo=BERLIN),
                spawner=lambda argv, _env: spawned.append(list(argv)),
            )
            == "started"
        )
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 10, 31, tzinfo=BERLIN),
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "throttled"
    )
    sched_path = state / usage_cli.SCHEDULE_STATE_NAME
    original_bytes = sched_path.read_bytes()

    # Unreadable schedule state (0o644) + manual refresh of another day must NOT reset attempts
    sched_path.chmod(0o644)
    assert (
        main(
            [
                "usage",
                "refresh",
                "--config",
                str(cfg),
                "--state-dir",
                str(state),
                "--day",
                "2026-03-28",
                "--json",
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["reason"] == "schedule_state_unreadable"
    assert sched_path.read_bytes() == original_bytes
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 10, 32, tzinfo=BERLIN),
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "error"
    )
    capsys.readouterr()
    assert len(spawned) == 3

    # Fixing permissions preserves all 3 prior attempts -> 10:33 remains throttled
    sched_path.chmod(0o600)
    assert (
        schedule_refresh_with(
            cfg,
            state,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 10, 33, tzinfo=BERLIN),
            spawner=lambda argv, _env: spawned.append(list(argv)),
        )
        == "throttled"
    )
    assert len(spawned) == 3

    # Persistent read failure on a writable schedule path never loops or spawns
    state_loop = tmp_path / "state-loop"
    orig_read = files.read_file

    def fail_schedule_read(
        path: Path,
        limit: int,
        *,
        private: bool = False,
        follow: bool = False,
        dir_fd: int | None = None,
    ) -> bytes | None:
        if path.name == usage_cli.SCHEDULE_STATE_NAME:
            raise OSError("transient read failure")
        return orig_read(path, limit, private=private, follow=follow, dir_fd=dir_fd)

    monkeypatch.setattr(usage_cli, "read_file", fail_schedule_read)
    loop_spawns: list[list[str]] = []
    outcomes = [
        schedule_refresh_with(
            cfg,
            state_loop,
            home=tmp_path,
            env={},
            now=datetime(2026, 3, 30, 8, 30 + minute, tzinfo=BERLIN),
            spawner=lambda argv, _env: loop_spawns.append(list(argv)),
        )
        for minute in range(5)
    ]
    capsys.readouterr()
    assert outcomes == ["error"] * 5
    assert loop_spawns == []
