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
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from slimemold.cli import main
from slimemold.commands import usage_cli
from slimemold.commands.usage_cli import BACKUP_NAME, LOCK_NAME, REPORT_NAME, schedule_refresh_with
from slimemold.config import service_policy
from slimemold.runtime import launch_records
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.self_exit import Process
from slimemold.runtime.store import NAME as HISTORY_NAME
from slimemold.spores import dispatch

BERLIN = ZoneInfo("Europe/Berlin")


def _write_fake_rl(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _write_config(
    path: Path,
    *,
    rl_path: Path | str,
    at: str = "06:00",
    paused: bool = False,
    timeout: int = 30,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'at = "{at}"\n'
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
