import hashlib
import json
import os
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from slimemold.cli import main
from slimemold.commands import common as cli_common
from slimemold.commands import providers
from slimemold.commands import restart as cli_restart
from slimemold.providers import pace, pace_config, pace_move, provider_out, provider_record
from slimemold.runtime.events import STDOUT
from slimemold.scheduler.clock_io import CLOCK
from slimemold.spores import spore_levels

REPORT = Path(__file__).parents[1] / "fixtures" / "usage_limits.json"
CONFIG = """zone = "Europe/Berlin"
[subscriptions.blue]
provider = "claude"
account = "account-1"
weekly = "seven_day"
[subscriptions.green]
provider = "codex"
account = "account-3"
weekly = "codex:primary"
[subscriptions.red]
provider = "antigravity"
account = "account-4"
weekly = "gemini-weekly"
short = "gemini-5h"
"""
NOW = datetime(2026, 12, 26, 15, 50, tzinfo=UTC).timestamp()


def report() -> dict[str, Any]:
    value: dict[str, Any] = json.loads(REPORT.read_bytes())
    return value


def read(
    directory: Path, settings: pace_config.Settings, now: float, doc: object
) -> dict[str, pace.Standing]:
    directory.mkdir(exist_ok=True)
    path = directory / "limits.json"
    path.write_text(json.dumps(doc))
    source = replace(settings, command=("cat", str(path)))
    pace.refresh(directory, source, os.environ, lambda: now)
    return pace.standings(directory, settings, now)


@pytest.mark.parametrize(
    ("provider", "windows"),
    [
        ("claude", 'weekly = "seven_day"'),
        ("codex", 'weekly = "codex:*"\nshort = "codex:*"'),
        ("antigravity", 'weekly = "gemini-weekly"\nshort = "gemini-5h"'),
        ("opencode-go", 'weekly = "weekly"\nmonthly = "monthly"\nshort = "rolling"'),
    ],
)
def test_provider_defaults_match_explicit_windows_in_saved_reports(
    tmp_path: Path, provider: str, windows: str
) -> None:
    base = f'[subscriptions.test]\nprovider = "{provider}"\naccount = "example"\nslow = 1\nstop = -10\n'
    default = pace_config.parse_settings(base)
    explicit = pace_config.parse_settings(base + windows + "\n")
    doc = report()
    row = doc["results"][0]
    row["provider"] = provider
    row["account"]["id"] = "example"
    row["data"]["windows"] = [
        {"key": key, "duration_minutes": duration, "used_percent": used, "resets_at": reset}
        for key, duration, used, reset in [
            (
                "seven_day"
                if provider == "claude"
                else "codex:weekly"
                if provider == "codex"
                else "gemini-weekly"
                if provider == "antigravity"
                else "weekly",
                10080,
                12,
                "2027-01-02T08:00:00Z",
            ),
            (
                "codex:short"
                if provider == "codex"
                else "gemini-5h"
                if provider == "antigravity"
                else "rolling",
                300,
                95,
                "2026-12-26T18:00:00Z",
            ),
            ("monthly", 43200, 25, "2027-01-26T08:00:00Z"),
        ]
    ]
    actual = read(tmp_path / "default", default, NOW, doc)["test"]
    expected = read(tmp_path / "explicit", explicit, NOW, doc)["test"]
    assert actual.known
    assert actual == expected


def test_explicit_window_subset_does_not_add_provider_windows() -> None:
    settings = pace_config.parse_settings(
        '[subscriptions.test]\nprovider = "opencode-go"\naccount = "example"\nweekly = "custom"\n'
    )
    assert settings.subscriptions["test"] == pace_config.Subscription(
        "opencode-go", "example", weekly="custom"
    )


def test_explicit_window_override_reads_its_matching_report(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(
        '[subscriptions.red]\nprovider = "antigravity"\naccount = "account-4"\n'
        'weekly = "3p-weekly"\nshort = "3p-5h"\n'
    )
    doc = report()
    doc["results"][3]["data"]["windows"][3].update(
        used_percent=95, resets_at="2026-12-26T18:00:00Z"
    )
    item = read(tmp_path, settings, NOW, doc)["red"]
    assert item.known and item.used == 0
    assert item.full_until == datetime(2026, 12, 26, 18, tzinfo=UTC).timestamp()


def test_the_saved_report_uses_the_account_id_and_each_weeks_own_start(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG)
    pace.refresh(tmp_path, replace(settings, command=("cat", str(REPORT))), os.environ, lambda: NOW)
    found = pace.standings(tmp_path, settings, NOW)
    assert list(found) == ["blue", "green", "red"]
    assert all(item.known and item.level == "ok" for item in found.values())
    assert found["blue"].room == pytest.approx(100 / 7 - 12)
    assert found["green"].room == pytest.approx(200 / 7 - 4)
    assert found["red"].room == pytest.approx(300 / 7 - 26.95)
    assert found["green"].fetched_at == NOW - 102
    assert (tmp_path / pace.NAME).stat().st_mode & 0o777 == 0o600
    assert (tmp_path / pace.LOCK).stat().st_mode & 0o777 == 0o600


def test_a_failed_refresh_with_a_recent_figure_still_counts_after_a_rename(tmp_path: Path) -> None:
    doc = report()
    row = doc["results"][2]
    row["status"] = "error"
    row["account"]["label"] = "new name"
    settings = pace_config.parse_settings(CONFIG)
    item = read(tmp_path, settings, NOW, doc)["green"]
    assert item.known and item.used == 4 and item.fetched_at == NOW - 102


def test_a_lower_reading_must_outlast_the_highest_one_with_the_same_reset(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG)
    doc = report()
    row = doc["results"][0]
    window = row["data"]["windows"][0]
    for offset, used, expected in [(0, 40, 40), (300, 31, 40), (600, 41, 41), (900, 20, 41)]:
        row["fetched_at"] = datetime.fromtimestamp(NOW + offset, UTC).isoformat()
        window["used_percent"] = used
        item = read(tmp_path, settings, NOW + offset, doc)["blue"]
        assert item.used == expected
        assert item.fetched_at == NOW + offset
    assert pace.standings(tmp_path, settings, NOW + 4200)["blue"].used == 41
    assert pace.standings(tmp_path, settings, NOW + 4201)["blue"].used == 20
    window.update(resets_at="2027-01-01T10:00:00Z", used_percent=5)
    row["fetched_at"] = datetime.fromtimestamp(NOW + 1000, UTC).isoformat()
    assert read(tmp_path, settings, NOW + 1000, doc)["blue"].used == 5


@pytest.mark.parametrize(
    ("before", "reset"),
    [
        ("2026-03-29T04:59:59+02:00", "2026-04-04T11:00:00+02:00"),
        ("2026-10-25T04:59:59+01:00", "2026-10-31T11:00:00+01:00"),
    ],
)
def test_a_local_day_starts_at_five_even_when_the_clocks_change(
    tmp_path: Path, before: str, reset: str
) -> None:
    now = datetime.fromisoformat(before).timestamp()
    doc = report()
    row = doc["results"][0]
    row["fetched_at"] = before
    row["data"]["windows"][0].update(resets_at=reset, used_percent=20)
    settings = pace_config.parse_settings(CONFIG)
    first = read(tmp_path, settings, now, doc)["blue"]
    second = pace.standings(tmp_path, settings, now + 1)["blue"]
    assert first.level == "slow"
    assert first.room == pytest.approx(100 / 7 - 20)
    assert second.level == "ok"
    assert second.room == pytest.approx(200 / 7 - 20)
    assert pace.room_after_next_day(first, settings, now) == second.room


@pytest.mark.parametrize(
    ("day", "used", "level"),
    [
        (1, 100 / 7 - 0.01, "ok"),
        (1, 100 / 7, "slow"),
        (1, 100 / 7 + 13.99, "slow"),
        (1, 100 / 7 + 14, "stop"),
        (7, 100, "slow"),
        (7, 90, "ok"),
    ],
)
def test_levels_use_the_unrounded_room_and_the_inclusive_limits(
    tmp_path: Path, day: int, used: float, level: str
) -> None:
    settings = pace_config.parse_settings(CONFIG)
    doc = report()
    row = doc["results"][0]
    now = datetime(2026, 12, 26, 12, tzinfo=UTC) + timedelta(days=day - 1)
    row["fetched_at"] = now.isoformat()
    row["data"]["windows"][0]["used_percent"] = used
    item = read(tmp_path, settings, now.timestamp(), doc)["blue"]
    assert item.room == pytest.approx(day * 100 / 7 - used)
    assert item.level == level
    assert pace.room_after_next_day(item, settings, now.timestamp()) == pytest.approx(
        min(7, day + 1) * 100 / 7 - used
    )


def test_day_start_thresholds_short_limit_and_maximum_age_are_configurable(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(
        'day_start = "02:30"\nmax_age_minutes = 2\n'
        + CONFIG.replace('weekly = "seven_day"', 'weekly = "seven_day"\nslow = 3\nstop = 2')
        + "short_limit = 20.3\n"
    )
    items = read(tmp_path, settings, NOW, report())
    assert items["blue"].level == "slow"
    assert items["green"].room == pytest.approx(100 / 7 - 4)
    assert items["red"].full_until == datetime(2026, 12, 26, 18, 1, 15, tzinfo=UTC).timestamp()
    assert pace.standings(tmp_path, settings, NOW + 19)["green"].known is False


def test_a_full_short_window_times_out_independently_of_the_week(tmp_path: Path) -> None:
    settings = pace_config.parse_settings("max_age_minutes = 240\n" + CONFIG)
    doc = report()
    doc["results"][3]["data"]["windows"][1]["used_percent"] = 90
    item = read(tmp_path, settings, NOW, doc)["red"]
    assert item.level == "ok"
    assert item.full_until is not None
    assert (
        pace.standings(tmp_path, settings, item.full_until - 1)["red"].full_until == item.full_until
    )
    expired = pace.standings(tmp_path, settings, item.full_until)["red"]
    assert expired.known and expired.full_until is None


def test_an_old_figure_keeps_its_last_level_until_the_week_resets(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG)
    doc = report()
    doc["results"][0]["data"]["windows"][0]["used_percent"] = 70
    first = read(tmp_path, settings, NOW, doc)["blue"]
    assert first.known and first.level == "stop"
    assert first.fetched_at is not None and first.resets_at is not None
    limit = first.fetched_at + 3600
    assert pace.standings(tmp_path, settings, limit)["blue"].known
    old = pace.standings(tmp_path, settings, limit + 1)["blue"]
    assert not old.known and old.level == "stop" and old.room is None
    assert pace.room_after_next_day(old, settings, limit + 1) is None
    assert read(tmp_path, settings, limit + 1, doc)["blue"] == old
    reset = pace.standings(tmp_path, settings, first.resets_at)["blue"]
    assert reset.known and reset.level == "ok" and reset.used == 0
    assert reset.room == pytest.approx(100 / 7)
    assert reset.resets_at == first.resets_at + 7 * 86400
    assert read(tmp_path, settings, first.resets_at + 60, doc)["blue"] == reset
    doc["results"][0]["fetched_at"] = datetime.fromtimestamp(first.resets_at + 90, UTC).isoformat()
    doc["results"][0]["data"]["windows"][0]["resets_at"] = datetime.fromtimestamp(
        reset.resets_at, UTC
    ).isoformat()
    updated = read(tmp_path, settings, first.resets_at + 100, doc)["blue"]
    assert updated.known and updated.level == "stop" and updated.used == 70


@pytest.mark.parametrize(
    "change",
    [
        {"used_percent": None},
        {"used_percent": True},
        {"used_percent": "0"},
        {"used_percent": -1},
        {"resets_at": None},
        {"resets_at": "2027-01-02T08:00:00"},
        {"key": "other"},
    ],
)
def test_a_missing_or_bad_window_is_unknown_for_that_subscription_only(
    tmp_path: Path, change: dict[str, object]
) -> None:
    settings = pace_config.parse_settings(CONFIG)
    doc = report()
    doc["results"][2]["data"]["windows"][0].update(change)
    items = read(tmp_path, settings, NOW, doc)
    assert items["blue"].known and items["red"].known
    assert not items["green"].known and items["green"].room is None


def test_usage_above_one_hundred_counts_as_full(tmp_path: Path) -> None:
    doc = report()
    doc["results"][0]["data"]["windows"][0]["used_percent"] = 101.5
    item = read(tmp_path, pace_config.parse_settings(CONFIG), NOW, doc)["blue"]
    assert item.known and item.level == "stop" and item.used == 100
    assert item.room == pytest.approx(100 / 7 - 100)


def test_an_unused_week_without_a_reset_starts_at_the_fetch_time(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG.replace("gemini-weekly", "3p-weekly"))
    item = read(tmp_path, settings, NOW, report())["red"]
    assert item.known and item.level == "ok" and item.used == 0
    assert item.room == pytest.approx(100 / 7)
    assert item.fetched_at is not None and item.resets_at == item.fetched_at + 7 * 86400


@pytest.mark.parametrize(
    "short",
    [
        None,
        {"used_percent": 0, "resets_at": None},
        {"used_percent": 90, "resets_at": None},
        {"used_percent": None},
        {"used_percent": 99, "resets_at": "bad"},
    ],
)
def test_a_missing_unused_or_broken_short_window_leaves_the_week_known(
    tmp_path: Path, short: dict[str, object] | None
) -> None:
    settings = pace_config.parse_settings(CONFIG)
    doc = report()
    windows = doc["results"][3]["data"]["windows"]
    if short is None:
        windows.pop(1)
    else:
        windows[1].update(short)
    item = read(tmp_path, settings, NOW, doc)["red"]
    assert item.known and item.used == 26.95 and item.full_until is None


def test_a_prefix_follows_the_weekly_and_short_windows_when_their_keys_swap(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(
        CONFIG.replace('weekly = "codex:primary"', 'weekly = "codex:*"\nshort = "codex:*"')
    )
    doc = report()
    windows = doc["results"][2]["data"]["windows"]
    windows[0]["key"] = "codex:secondary"
    windows.append(
        {
            "key": "codex:primary",
            "duration_minutes": 300,
            "used_percent": 97,
            "resets_at": "2026-12-26T17:00:00Z",
        }
    )
    item = read(tmp_path, settings, NOW, doc)["green"]
    assert item.known and item.used == 4 and item.room == pytest.approx(200 / 7 - 4)
    assert item.full_until == datetime(2026, 12, 26, 17, tzinfo=UTC).timestamp()
    windows[1]["duration_minutes"] = None
    assert read(tmp_path, settings, NOW, doc)["green"].full_until is None
    windows[1]["duration_minutes"] = 10080
    assert not read(tmp_path / "ambiguous", settings, NOW, doc)["green"].known


def test_an_ambiguous_account_is_unknown(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG)
    doc = report()
    doc["results"].append(doc["results"][2])
    items = read(tmp_path, settings, NOW, doc)
    assert items["blue"].known
    assert not items["green"].known and items["red"].known


@pytest.mark.parametrize(
    "change", [{"version": True}, {"kind": "other"}, {"results": None}, {"diagnostic": {}}]
)
def test_a_bad_envelope_cannot_give_a_level(tmp_path: Path, change: dict[str, object]) -> None:
    values = read(tmp_path, pace_config.parse_settings(CONFIG), NOW, {**report(), **change})
    assert all(not value.known and value.room is None for value in values.values())


def test_changing_the_account_does_not_inherit_usage(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG)
    read(tmp_path, settings, NOW, report())
    other = pace_config.parse_settings(CONFIG.replace("account-3", "account-2"))
    values = pace.standings(tmp_path, other, NOW)
    assert values["blue"].known and not values["green"].known
    assert values["green"].used is None


def test_move_before_sync_explains_the_prerequisite(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "pace.toml"
    config.write_text(CONFIG + "[move]\n")
    assert main(["pace", "move", "--config", str(config), "--state-dir", str(tmp_path)]) == 1
    assert capsys.readouterr().err == (
        f"slimemold pace: cannot preview the nightly move without "
        f"{tmp_path}/provider-out.sides.json (it is missing); run `slimemold sync` first\n"
    )


def test_the_cli_reads_the_clock_state_and_a_pin_expires_without_a_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "pace.toml"
    config.write_text(CONFIG)
    settings = pace_config.parse_settings(CONFIG)
    read(tmp_path, settings, NOW, report())
    monkeypatch.setattr(time, "time", lambda: NOW)
    args = ["--config", str(config), "--state-dir", str(tmp_path)]
    assert main(["pace", *args]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "blue  ok  12% used  +2.3 points  resets 2027-01-02 09:00  0m 7s old",
        "green  ok  4% used  +24.6 points  resets 2027-01-02 02:46  1m 42s old",
        "red  ok  26.95% used  +15.9 points  resets 2026-12-31 17:38  0m 28s old",
    ]
    assert main(["pace", "pin", "green", "stop", "--until", "2026-12-26 17:00", *args]) == 0
    assert "pinned stop until 2026-12-26 17:00" in capsys.readouterr().out
    read(tmp_path, settings, NOW, report())
    assert main(["pace", *args, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == 1 and doc["generated_at"] == NOW
    green = doc["subscriptions"][1]
    assert green["level"] == "stop" and green["pinned_until"] == NOW + 600
    assert green["room"] == pytest.approx(200 / 7 - 4)
    assert pace.standings(tmp_path, settings, NOW + 600)["green"].level == "ok"
    assert main(["pace", *args, "unpin", "green"]) == 0
    assert pace.standings(tmp_path, settings, NOW)["green"].pinned_until is None


@pytest.mark.parametrize(
    ("name", "until"),
    [
        ("other", "2026-12-26 17:00"),
        ("blue", "2026-12-26 16:50"),
        ("blue", "2027-03-28 02:30"),
        ("blue", "2027-1-2 2:30"),
        ("blue", "tomorrow"),
    ],
)
def test_a_pin_needs_a_configured_subscription_and_a_future_local_minute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, until: str
) -> None:
    config = tmp_path / "pace.toml"
    config.write_text(CONFIG)
    monkeypatch.setattr(time, "time", lambda: NOW)
    assert (
        main(
            [
                "pace",
                "pin",
                name,
                "slow",
                "--until",
                until,
                "--config",
                str(config),
                "--state-dir",
                str(tmp_path),
            ]
        )
        == 1
    )
    assert list(tmp_path.iterdir()) == [config]


def test_no_configuration_explains_how_to_start_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["pace", "--config", str(tmp_path / "pace.toml"), "--state-dir", str(tmp_path)]
    assert main(args) == 0
    assert "Supported providers supply window defaults" in capsys.readouterr().out
    assert main([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["subscriptions"] is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "bad",
    [
        "zone = 'Not/A/Zone'\n",
        "day_start = '05:90'\n",
        "max_age_minutes = 0\n",
        "alert_after_minutes = 59\n",
        "command = []\n",
        "other = 1\n",
        "[subscriptions.test]\naccount = 'blue'\n",
        "[subscriptions.test]\nprovider = 'test'\naccount = 'blue'\nweekly = 'week'\nslow = nan\n",
        "[subscriptions.test]\nprovider = 'test'\naccount = 'blue'\nweekly = 'week'\nshort_limit = 90\n",
    ],
)
def test_toml_checks_the_clock_and_the_subscription(tmp_path: Path, bad: str) -> None:
    config = tmp_path / "pace.toml"
    config.write_text(bad if bad.startswith("[") else bad + CONFIG.split("\n", 1)[1])
    with pytest.raises(ValueError):
        pace_config.load_settings(config)


def test_bad_commands_keep_the_last_figure_until_it_ages_out(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG)
    first = read(tmp_path, settings, NOW, report())["blue"]
    for script in ('print("private detail")', 'print("{}"); raise SystemExit(1)', 'print("null")'):
        source = replace(settings, command=(sys.executable, "-c", script))
        pace.refresh(tmp_path, source, os.environ, lambda: NOW)
        current = pace.standings(tmp_path, settings, NOW)["blue"]
        assert current == first
        assert "private detail" not in (tmp_path / pace.NAME).read_text()
    expired = pace.standings(tmp_path, settings, NOW + 3600)["blue"]
    assert expired == replace(first, known=False, room=None)


def opencode_go_doc(  # noqa: PLR0913
    fetched: str,
    *,
    weekly_used: float | None = 10.0,
    weekly_reset: str | None = "2027-01-08T00:00:00Z",
    monthly_used: float | None = 5.0,
    monthly_reset: str | None = "2027-02-01T00:00:00Z",
    rolling_used: float | None = 20.0,
    rolling_reset: str | None = "2027-01-01T15:00:00Z",
    include_monthly: bool = True,
    monthly_duration: int | None = None,
) -> dict[str, Any]:
    windows: list[dict[str, object]] = []
    if rolling_used is not None:
        windows.append(
            {
                "key": "rolling",
                "label": "5-hour",
                "used_percent": rolling_used,
                "duration_minutes": 300,
                "resets_at": rolling_reset,
            }
        )
    if weekly_used is not None:
        windows.append(
            {
                "key": "weekly",
                "label": "Weekly",
                "used_percent": weekly_used,
                "duration_minutes": 10080,
                "resets_at": weekly_reset,
            }
        )
    if include_monthly:
        windows.append(
            {
                "key": "monthly",
                "label": "Monthly",
                "used_percent": monthly_used,
                "duration_minutes": monthly_duration,
                "resets_at": monthly_reset,
            }
        )
    return {
        "version": 1,
        "kind": "usage_limits",
        "diagnostic": None,
        "results": [
            {
                "provider": "opencode-go",
                "scope": "subscription",
                "identity": None,
                "status": "ok",
                "fetched_at": fetched,
                "cached": True,
                "stale": False,
                "data": {"plan": "Go", "account_label": None, "windows": windows},
                "diagnostic": None,
                "account": {
                    "id": "account-go",
                    "label": "Go",
                    "provider": "opencode-go",
                    "origin": "added",
                },
            }
        ],
    }


MONTHLY_ONLY = """zone = "UTC"
[subscriptions.plum]
provider = "opencode-go"
account = "account-go"
monthly = "monthly"
short = "rolling"
"""

WEEKLY_AND_MONTHLY = """zone = "UTC"
[subscriptions.gold]
provider = "opencode-go"
account = "account-go"
weekly = "weekly"
monthly = "monthly"
short = "rolling"
"""


def test_monthly_only_subscription_counts_days_and_supports_short_window_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = pace_config.parse_settings(MONTHLY_ONLY)
    now = datetime(2027, 1, 10, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-10T11:59:00Z",
        weekly_used=None,
        monthly_used=25.0,
        monthly_reset="2027-02-01T00:00:00Z",
        rolling_used=95.0,
        rolling_reset="2027-01-10T16:00:00Z",
    )
    item = read(tmp_path, settings, now, doc)["plum"]
    assert item.known and item.window == "monthly" and item.level == "ok"
    assert item.used == 25.0
    # Start is 2027-01-01 00:00Z (before day_start 05:00 -> pacing day 2026-12-31),
    # 2027-01-10 12:00Z is day 11 of 31.
    assert item.room == pytest.approx(11 * 100 / 31 - 25.0)
    assert item.resets_at == int(datetime(2027, 2, 1, 0, 0, tzinfo=UTC).timestamp())
    assert item.full_until == int(datetime(2027, 1, 10, 16, 0, tzinfo=UTC).timestamp())
    assert pace.room_after_next_day(item, settings, now) == pytest.approx(12 * 100 / 31 - 25.0)

    config = tmp_path / "pace.toml"
    config.write_text(MONTHLY_ONLY)
    monkeypatch.setattr(time, "time", lambda: now)
    args = ["--config", str(config), "--state-dir", str(tmp_path)]
    assert main(["pace", *args]) == 0
    out = capsys.readouterr().out.strip()
    assert "plum  ok  monthly  25% used" in out
    assert main(["pace", *args, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["subscriptions"][0]["window"] == "monthly"
    assert payload["subscriptions"][0]["used"] == 25.0


def test_unused_monthly_window_without_reset_starts_at_fetch_time(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(MONTHLY_ONLY)
    now = datetime(2027, 1, 15, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-15T12:00:00Z",
        weekly_used=None,
        monthly_used=0.0,
        monthly_reset=None,
        rolling_used=None,
    )
    item = read(tmp_path, settings, now, doc)["plum"]
    assert item.known and item.window == "monthly" and item.used == 0.0
    assert item.resets_at == int(datetime(2027, 2, 15, 12, 0, tzinfo=UTC).timestamp())
    assert item.room == pytest.approx(100 / 31)


def test_weekly_and_monthly_each_win_when_tighter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = pace_config.parse_settings(WEEKLY_AND_MONTHLY)
    config = tmp_path / "pace.toml"
    config.write_text(WEEKLY_AND_MONTHLY)
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC).timestamp()

    # Day 2 of week (share 28.57%), day 2 of 31-day month (share 6.45%).
    # Monthly is tighter: 10% used (room -3.55, slow) vs weekly 20% used (room +8.57, ok).
    monthly_tighter = opencode_go_doc(
        "2027-01-02T11:59:00Z",
        weekly_used=20.0,
        weekly_reset="2027-01-08T05:00:00Z",
        monthly_used=10.0,
        monthly_reset="2027-02-01T05:00:00Z",
    )
    first = read(tmp_path, settings, now, monthly_tighter)["gold"]
    assert first.known and first.window == "monthly" and first.level == "slow"
    assert first.used == 10.0
    assert first.room == pytest.approx(2 * 100 / 31 - 10.0)
    assert first.resets_at == int(datetime(2027, 2, 1, 5, 0, tzinfo=UTC).timestamp())

    monkeypatch.setattr(time, "time", lambda: now)
    assert main(["pace", "--config", str(config), "--state-dir", str(tmp_path)]) == 0
    assert "gold  slow  monthly  10% used" in capsys.readouterr().out

    # Now weekly is tighter: 45% used on day 2/7 (room -16.43, stop) vs monthly 10% (room -3.55).
    weekly_tighter = opencode_go_doc(
        "2027-01-02T12:00:00Z",
        weekly_used=45.0,
        weekly_reset="2027-01-08T05:00:00Z",
        monthly_used=10.0,
        monthly_reset="2027-02-01T05:00:00Z",
    )
    second = read(tmp_path, settings, now, weekly_tighter)["gold"]
    assert second.known and second.window == "weekly" and second.level == "stop"
    assert second.used == 45.0
    assert second.room == pytest.approx(2 * 100 / 7 - 45.0)
    assert second.resets_at == int(datetime(2027, 1, 8, 5, 0, tzinfo=UTC).timestamp())

    assert main(["pace", "--config", str(config), "--state-dir", str(tmp_path)]) == 0
    assert "gold  stop  weekly  45% used" in capsys.readouterr().out
    assert main(["pace", "--config", str(config), "--state-dir", str(tmp_path), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["subscriptions"][0]["window"] == "weekly"


def test_a_full_month_wins_even_when_weekly_room_is_more_negative(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(WEEKLY_AND_MONTHLY)
    # Last day of 31-day month (day 31/31 -> share 100%, used 100% -> room 0.0),
    # while day 1 of week (share 14.29%, used 30% -> room -15.71, stop).
    now = datetime(2027, 1, 31, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-31T11:59:00Z",
        weekly_used=30.0,
        weekly_reset="2027-02-07T05:00:00Z",
        monthly_used=100.0,
        monthly_reset="2027-02-01T05:00:00Z",
    )
    item = read(tmp_path, settings, now, doc)["gold"]
    assert item.known and item.window == "monthly"
    assert item.used == 100.0
    assert item.level == "stop"
    assert item.resets_at == int(datetime(2027, 2, 1, 5, 0, tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    ("now_iso", "reset_iso", "expected_day", "expected_total"),
    [
        ("2027-02-14T12:00:00Z", "2027-03-01T05:00:00Z", 14, 28),
        ("2028-02-14T12:00:00Z", "2028-03-01T05:00:00Z", 14, 29),
        ("2027-04-15T12:00:00Z", "2027-05-01T05:00:00Z", 15, 30),
        ("2027-03-15T12:00:00Z", "2027-04-01T05:00:00Z", 15, 31),
        ("2027-03-01T12:00:00Z", "2027-03-31T05:00:00Z", 2, 31),
        ("2028-03-01T12:00:00Z", "2028-03-31T05:00:00Z", 2, 31),
        ("2027-01-15T12:00:00Z", "2027-01-31T05:00:00Z", 16, 31),
    ],
)
def test_month_lengths_and_resets_on_the_31st(
    tmp_path: Path, now_iso: str, reset_iso: str, expected_day: int, expected_total: int
) -> None:
    settings = pace_config.parse_settings(MONTHLY_ONLY)
    now = datetime.fromisoformat(now_iso).timestamp()
    doc = opencode_go_doc(
        now_iso, weekly_used=None, monthly_used=10.0, monthly_reset=reset_iso, rolling_used=None
    )
    item = read(tmp_path, settings, now, doc)["plum"]
    assert item.known and item.window == "monthly"
    assert item.room == pytest.approx(expected_day * 100 / expected_total - 10.0)


def test_turn_of_the_month_resets_to_zero_before_a_new_figure_arrives(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(MONTHLY_ONLY)
    # Reset on Jan 31 -> next reset clamps to Feb 28 (28-day month).
    before = datetime(2027, 1, 30, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-30T12:00:00Z",
        weekly_used=None,
        monthly_used=95.0,
        monthly_reset="2027-01-31T05:00:00Z",
        rolling_used=None,
    )
    first = read(tmp_path, settings, before, doc)["plum"]
    assert first.known and first.used == 95.0

    turn = datetime(2027, 1, 31, 5, 0, tzinfo=UTC).timestamp()
    rolled = pace.standings(tmp_path, settings, turn)["plum"]
    assert rolled.known and rolled.window == "monthly"
    assert rolled.level == "ok" and rolled.used == 0.0
    assert rolled.resets_at == int(datetime(2027, 2, 28, 5, 0, tzinfo=UTC).timestamp())
    assert rolled.room == pytest.approx(100 / 28)

    # New figure arrives for February (start follows from 2027-02-28 reset -> 2027-01-28, 31 days;
    # Jan 31 is day 4 of that 31-day span).
    fresh = opencode_go_doc(
        "2027-01-31T05:10:00Z",
        weekly_used=None,
        monthly_used=3.0,
        monthly_reset="2027-02-28T05:00:00Z",
        rolling_used=None,
    )
    updated = read(tmp_path, settings, turn + 600, fresh)["plum"]
    assert updated.known and updated.used == 3.0
    assert updated.room == pytest.approx(4 * 100 / 31 - 3.0)


@pytest.mark.parametrize(
    "doc_kwargs",
    [
        {"include_monthly": False},
        {"monthly_used": None},
        {"monthly_reset": None},
        {"monthly_reset": "not-a-time"},
        {"monthly_duration": 300},
    ],
)
def test_a_missing_or_unreadable_month_never_looks_like_free_room(
    tmp_path: Path, doc_kwargs: dict[str, Any]
) -> None:
    settings = pace_config.parse_settings(WEEKLY_AND_MONTHLY)
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-02T11:59:00Z",
        weekly_used=5.0,
        weekly_reset="2027-01-08T05:00:00Z",
        **doc_kwargs,
    )
    item = read(tmp_path, settings, now, doc)["gold"]
    assert not item.known and item.room is None
    assert pace.room_after_next_day(item, settings, now) is None


def test_source_hash_is_unchanged_without_monthly_and_changes_with_monthly() -> None:
    weekly_only = pace_config.Subscription("codex", "account-3", "codex:*", short="codex:*")
    legacy = hashlib.sha256(
        json.dumps(["codex", "account-3", "codex:*", "codex:*", 90]).encode()
    ).hexdigest()
    assert pace.source(weekly_only) == legacy

    with_monthly = pace_config.Subscription(
        "codex", "account-3", "codex:*", short="codex:*", monthly="monthly"
    )
    assert pace.source(with_monthly) != legacy


def test_pace_json_without_monthly_is_readable_by_the_previous_build(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG)
    read(tmp_path, settings, NOW, report())
    pace.set_pin(tmp_path, "blue", pace.Pin("slow", int(NOW) + 3600))
    raw = json.loads((tmp_path / pace.NAME).read_text())
    assert raw["version"] == 1
    old_entry_keys = {"source", "figures", "level", "unknown_since", "pending"}
    old_figure_keys = {"used", "resets_at", "fetched_at", "full_until"}
    for entry in raw["entries"].values():
        assert set(entry) == old_entry_keys
        for fig in entry["figures"]:
            assert set(fig) == old_figure_keys
    assert set(raw["pins"]) == {"blue"}


def test_monthly_config_validation() -> None:
    with pytest.raises(ValueError, match="expected weekly or monthly"):
        pace_config.parse_settings('[subscriptions.test]\nprovider = "droid"\naccount = "a"\n')
    with pytest.raises(ValueError, match="distinct window keys"):
        pace_config.parse_settings(
            '[subscriptions.test]\nprovider = "opencode-go"\naccount = "a"\n'
            'weekly = "same"\nmonthly = "same"\n'
        )
    shared = pace_config.parse_settings(
        '[subscriptions.test]\nprovider = "droid"\naccount = "a"\n'
        'weekly = "standard:*"\nmonthly = "standard:*"\nshort = "standard:*"\n'
    )
    assert shared.subscriptions["test"].monthly == "standard:*"


def test_both_weekly_and_monthly_full_picks_later_reset(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(WEEKLY_AND_MONTHLY)
    now = datetime(2027, 1, 10, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-10T11:59:00Z",
        weekly_used=100.0,
        weekly_reset="2027-01-15T05:00:00Z",
        monthly_used=100.0,
        monthly_reset="2027-02-01T05:00:00Z",
    )
    item = read(tmp_path, settings, now, doc)["gold"]
    assert item.known and item.window == "monthly" and item.used == 100.0
    assert item.resets_at == int(datetime(2027, 2, 1, 5, 0, tzinfo=UTC).timestamp())


def test_stale_monthly_with_fresh_weekly_is_unknown_and_triggers_alert(tmp_path: Path) -> None:
    config_path = tmp_path / "pace.toml"
    config_path.write_text("max_age_minutes = 60\nalert_after_minutes = 60\n" + WEEKLY_AND_MONTHLY)
    settings = pace_config.load_settings(config_path)
    assert settings is not None
    t0 = datetime(2027, 1, 10, 12, 0, tzinfo=UTC).timestamp()
    both = opencode_go_doc(
        "2027-01-10T12:00:00Z",
        weekly_used=10.0,
        weekly_reset="2027-01-15T05:00:00Z",
        monthly_used=10.0,
        monthly_reset="2027-02-01T05:00:00Z",
    )
    assert read(tmp_path, settings, t0, both)["gold"].known

    # Two hours later: weekly refreshes, monthly is missing -> monthly is stale.
    t1 = t0 + 7200
    weekly_only_doc = opencode_go_doc(
        "2027-01-10T14:00:00Z",
        weekly_used=12.0,
        weekly_reset="2027-01-15T05:00:00Z",
        include_monthly=False,
    )
    stale = read(tmp_path, settings, t1, weekly_only_doc)["gold"]
    assert not stale.known and stale.room is None and stale.window == "monthly"
    assert stale.fetched_at == int(t0)
    alerts = pace.pending(config_path, tmp_path, t1)
    assert len(alerts) == 1 and "gold" in alerts[0].text


@pytest.mark.parametrize(
    ("zone", "now_iso", "reset_iso", "expected_day", "expected_total"),
    [
        ("Europe/Berlin", "2027-03-31T12:00:00+02:00", "2027-04-01T03:30:00Z", 31, 31),
        ("Europe/Berlin", "2026-11-01T12:00:00+01:00", "2026-11-01T23:00:00Z", 31, 31),
        ("UTC", "2027-01-01T12:00:00Z", "2027-01-15T05:00:00Z", 18, 31),
    ],
)
def test_monthly_day_handles_dst_and_year_boundaries(
    zone: str, now_iso: str, reset_iso: str, expected_day: int, expected_total: int
) -> None:
    settings = pace_config.parse_settings(MONTHLY_ONLY.replace('zone = "UTC"', f'zone = "{zone}"'))
    now = datetime.fromisoformat(now_iso).timestamp()
    reset = int(datetime.fromisoformat(reset_iso).timestamp())
    assert pace.month_day(settings, now, reset) == (expected_day, expected_total)


def test_removing_monthly_and_refreshing_drops_monthly_figures_while_keeping_pins(
    tmp_path: Path,
) -> None:
    dual = pace_config.parse_settings(WEEKLY_AND_MONTHLY)
    now = datetime(2027, 1, 10, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-10T11:59:00Z",
        weekly_used=10.0,
        weekly_reset="2027-01-15T05:00:00Z",
        monthly_used=10.0,
        monthly_reset="2027-02-01T05:00:00Z",
    )
    read(tmp_path, dual, now, doc)
    pace.set_pin(tmp_path, "gold", pace.Pin("slow", int(now) + 3600))
    assert "monthly_figures" in json.loads((tmp_path / pace.NAME).read_text())["entries"]["gold"]

    weekly_only = pace_config.parse_settings(
        WEEKLY_AND_MONTHLY.replace('monthly = "monthly"\n', "")
    )
    read(tmp_path, weekly_only, now, doc)
    raw = json.loads((tmp_path / pace.NAME).read_text())
    assert "monthly_figures" not in raw["entries"]["gold"]
    assert set(raw["pins"]) == {"gold"}


@pytest.mark.parametrize(("used", "expected"), [(30.0, "slow"), (50.0, "stop")])
def test_known_week_at_slow_or_stop_keeps_counting_while_month_is_unknown(
    tmp_path: Path, used: float, expected: str
) -> None:
    settings = pace_config.parse_settings(WEEKLY_AND_MONTHLY)
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-02T11:59:00Z",
        weekly_used=used,
        weekly_reset="2027-01-08T05:00:00Z",
        include_monthly=False,
    )
    item = read(tmp_path, settings, now, doc)["gold"]
    assert item.known and item.window == "weekly" and item.level == expected
    assert item.used == used
    assert not spore_levels.usable(item)


@pytest.mark.parametrize(("used", "expected"), [(10.0, "slow"), (25.0, "stop")])
def test_known_month_at_slow_or_stop_keeps_counting_while_week_is_unknown(
    tmp_path: Path, used: float, expected: str
) -> None:
    settings = pace_config.parse_settings(WEEKLY_AND_MONTHLY)
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-02T11:59:00Z",
        weekly_used=None,
        monthly_used=used,
        monthly_reset="2027-02-01T05:00:00Z",
    )
    item = read(tmp_path, settings, now, doc)["gold"]
    assert item.known and item.window == "monthly" and item.level == expected
    assert item.used == used
    assert not spore_levels.usable(item)


@pytest.mark.parametrize(
    ("doc_kwargs", "expected_window", "expected_reset"),
    [
        (
            {"weekly_used": 100.0, "include_monthly": False, "monthly_used": None},
            "weekly",
            "2027-01-08T05:00:00Z",
        ),
        (
            {"weekly_used": None, "include_monthly": True, "monthly_used": 100.0},
            "monthly",
            "2027-02-01T05:00:00Z",
        ),
    ],
)
def test_full_window_puts_subscription_out_while_other_window_is_unknown(
    tmp_path: Path,
    doc_kwargs: dict[str, Any],
    expected_window: str,
    expected_reset: str,
) -> None:
    settings = pace_config.parse_settings(WEEKLY_AND_MONTHLY)
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC).timestamp()
    doc = opencode_go_doc(
        "2027-01-02T11:59:00Z",
        weekly_reset="2027-01-08T05:00:00Z",
        monthly_reset="2027-02-01T05:00:00Z",
        **doc_kwargs,
    )
    items = read(tmp_path, settings, now, doc)
    item = items["gold"]
    expected_ts = int(datetime.fromisoformat(expected_reset).timestamp())
    assert item.known and item.window == expected_window and item.used == 100.0
    assert pace_move.full(items, now) == {"gold": expected_ts}


def test_unknown_alert_and_nightly_room_hold_while_one_window_is_unreadable(tmp_path: Path) -> None:
    config_path = tmp_path / "pace.toml"
    config_path.write_text(
        "max_age_minutes = 60\nalert_after_minutes = 60\n" + WEEKLY_AND_MONTHLY + "[move]\n"
    )
    settings = pace_config.load_settings(config_path)
    assert settings is not None
    t0 = datetime(2027, 1, 2, 4, 0, tzinfo=UTC).timestamp()
    weekly_stop_only = opencode_go_doc(
        "2027-01-02T03:59:00Z",
        weekly_used=50.0,
        weekly_reset="2027-01-08T05:00:00Z",
        include_monthly=False,
    )
    first = read(tmp_path, settings, t0, weekly_stop_only)["gold"]
    assert first.known and first.level == "stop" and first.window == "weekly"
    tonight = pace_move.tonight(settings, tmp_path, t0, preview=True)
    assert tonight is not None and tonight.room["gold"] is None
    assert pace.pending(config_path, tmp_path, t0 + 3599) == []

    t1 = t0 + 3600
    later_stop_only = opencode_go_doc(
        "2027-01-02T04:59:00Z",
        weekly_used=50.0,
        weekly_reset="2027-01-08T05:00:00Z",
        include_monthly=False,
    )
    second = read(tmp_path, settings, t1, later_stop_only)["gold"]
    assert second.known and second.level == "stop"
    alerts = pace.pending(config_path, tmp_path, t1)
    assert len(alerts) == 1 and "gold" in alerts[0].text


def test_manual_override_and_hold_survive_a_missing_monthly_window(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    config_dir.mkdir()
    state_dir.mkdir()
    config = config_dir / pace_config.CONFIG
    config.write_text(WEEKLY_AND_MONTHLY + "[move]\n")
    settings = pace_config.load_settings(config)
    assert settings is not None

    month_reset = "2027-02-01T05:00:00Z"
    week_reset = "2027-01-21T05:00:00Z"
    reset_ts = int(datetime.fromisoformat(month_reset).timestamp())

    t0 = datetime(2027, 1, 15, 10, 0, tzinfo=UTC).timestamp()
    doc0 = opencode_go_doc(
        "2027-01-15T10:00:00Z",
        weekly_used=80.0,
        weekly_reset=week_reset,
        monthly_used=100.0,
        monthly_reset=month_reset,
    )
    items0 = read(state_dir, settings, t0, doc0)
    assert pace_move.full(items0, t0) == {"gold": reset_ts}
    provider_record.save(
        config_dir,
        provider_record.Record(out={"gold": provider_record.Outage(reset_ts, int(t0), CLOCK)}),
    )
    assert pace_move.hold_until(config_dir, state_dir, "gold", t0) == reset_ts
    pace_move.save(config_dir, pace_move.State(held={"gold": reset_ts}))

    # Monthly disappears while week at 80% keeps the subscription at stop.
    t1 = datetime(2027, 1, 15, 12, 0, tzinfo=UTC).timestamp()
    doc1 = opencode_go_doc(
        "2027-01-15T12:00:00Z",
        weekly_used=80.0,
        weekly_reset=week_reset,
        include_monthly=False,
    )
    items1 = read(state_dir, settings, t1, doc1)
    assert items1["gold"].known and not items1["gold"].complete
    assert items1["gold"].window == "weekly" and items1["gold"].level == "stop"
    assert pace_move.hold_until(config_dir, state_dir, "gold", t1) == reset_ts
    pace_move.clear_changed(
        config_dir,
        {name for name, item in items1.items() if item.known and item.complete},
        pace_move.full(items1, t1),
    )
    assert pace_move.load(config_dir).held == {"gold": reset_ts}


def test_monthly_rollover_bridge_expires_after_max_age_and_keeps_alert(tmp_path: Path) -> None:
    config = tmp_path / pace_config.CONFIG
    config.write_text(WEEKLY_AND_MONTHLY + "[move]\n")
    settings = pace_config.load_settings(config)
    assert settings is not None

    t0 = datetime(2027, 1, 31, 2, 45, tzinfo=UTC).timestamp()
    read(
        tmp_path,
        settings,
        t0,
        opencode_go_doc(
            "2027-01-31T02:45:00Z",
            weekly_used=10.0,
            weekly_reset="2027-02-03T05:00:00Z",
            monthly_used=80.0,
            monthly_reset="2027-01-31T05:00:00Z",
        ),
    )
    before = datetime(2027, 1, 31, 4, 50, tzinfo=UTC).timestamp()
    first = read(
        tmp_path,
        settings,
        before,
        opencode_go_doc(
            "2027-01-31T04:50:00Z",
            weekly_used=10.0,
            weekly_reset="2027-02-03T05:00:00Z",
            include_monthly=False,
        ),
    )["gold"]
    assert not first.known and len(pace.pending(config, tmp_path, before)) == 1

    # Within max_age_minutes of the reset: assumed zero bridge, alert stays pending.
    bridge_t = datetime(2027, 1, 31, 5, 30, tzinfo=UTC).timestamp()
    bridged = read(
        tmp_path,
        settings,
        bridge_t,
        opencode_go_doc(
            "2027-01-31T05:30:00Z",
            weekly_used=10.0,
            weekly_reset="2027-02-03T05:00:00Z",
            include_monthly=False,
        ),
    )["gold"]
    assert bridged.known and bridged.used == 0.0
    assert len(pace.pending(config, tmp_path, bridge_t)) == 1

    # Two weeks later with no monthly reading: unknown, no room, alert still pending.
    later = datetime(2027, 2, 13, 4, 0, tzinfo=UTC).timestamp()
    stale = read(
        tmp_path,
        settings,
        later,
        opencode_go_doc(
            "2027-02-13T04:00:00Z",
            weekly_used=10.0,
            weekly_reset="2027-02-15T05:00:00Z",
            include_monthly=False,
        ),
    )["gold"]
    assert not stale.known and stale.room is None and stale.used == 80.0
    assert len(pace.pending(config, tmp_path, later)) == 1
    move = pace_move.tonight(settings, tmp_path, later)
    assert move is not None and move.room["gold"] is None


def test_nightly_move_reads_pace_state_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = pace_config.parse_settings(WEEKLY_AND_MONTHLY + "[move]\n")
    now = datetime(2027, 1, 2, 3, 59, tzinfo=UTC).timestamp()
    read(
        tmp_path,
        settings,
        now,
        opencode_go_doc(
            "2027-01-02T03:59:00Z",
            weekly_used=16.0,
            weekly_reset="2027-01-08T05:00:00Z",
            include_monthly=False,
        ),
    )
    original = pace.load
    reads = 0

    def load_once(directory: Path) -> pace.State:
        nonlocal reads
        reads += 1
        snap = original(directory)
        if reads == 1:
            (directory / pace.NAME).write_text("unreadable after first load\n")
        return snap

    monkeypatch.setattr(pace, "load", load_once)
    tonight = pace_move.tonight(settings, tmp_path, now)
    assert tonight is not None
    assert reads == 1 and tonight.room["gold"] is None
    decision, _ = tonight.decide([], pace_move.State(), [])
    assert not decision.decided


def test_clamped_jan31_zero_fetch_and_rollover_carry_start_into_projection(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(MONTHLY_ONLY + "[move]\n")
    when = "2027-01-31T05:00:00Z"
    now = datetime.fromisoformat(when).timestamp()
    zero_dir = tmp_path / "zero"
    started = read(
        zero_dir,
        settings,
        now,
        opencode_go_doc(when, weekly_used=None, monthly_used=0.0, monthly_reset=None),
    )["plum"]
    assert started.known and started.room == pytest.approx(100 / 28)
    zero_tomorrow = pace_move.tonight(settings, zero_dir, now, preview=True)
    assert zero_tomorrow is not None and zero_tomorrow.room["plum"] == pytest.approx(200 / 28)

    roll_dir = tmp_path / "roll"
    read(
        roll_dir,
        settings,
        datetime(2027, 1, 31, 4, 50, tzinfo=UTC).timestamp(),
        opencode_go_doc(
            "2027-01-31T04:50:00Z", weekly_used=None, monthly_used=94.0, monthly_reset=when
        ),
    )
    rolled = pace.standings(roll_dir, settings, now)["plum"]
    assert rolled.known and rolled.room == pytest.approx(100 / 28)
    roll_tomorrow = pace_move.tonight(settings, roll_dir, now, preview=True)
    assert roll_tomorrow is not None and roll_tomorrow.room["plum"] == pytest.approx(200 / 28)


def test_full_window_covered_by_later_recorded_reset_keeps_hold_and_skips_new_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_home = tmp_path / "config"
    config_dir = config_home / "slimemold"
    state_dir = tmp_path / "state"
    config_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    config = config_dir / pace_config.CONFIG
    config.write_text(WEEKLY_AND_MONTHLY + "[move]\n")
    settings = pace_config.load_settings(config)
    assert settings is not None
    sub = settings.subscriptions["gold"]

    t0 = int(datetime(2027, 1, 15, 10, 0, tzinfo=UTC).timestamp())
    t1 = t0 + 7200
    week = int(datetime(2027, 1, 21, 5, 0, tzinfo=UTC).timestamp())
    month = int(datetime(2027, 2, 1, 5, 0, tzinfo=UTC).timestamp())
    later = int(datetime(2027, 2, 10, 5, 0, tzinfo=UTC).timestamp())

    # Both windows 100% full at t0 -> recorded outage/override uses Feb 1.
    pace.save(
        state_dir,
        pace.State(
            {
                "gold": pace.Entry(
                    pace.source(sub),
                    (pace.Figure(100.0, week, t0, None),),
                    monthly_figures=(pace.Figure(100.0, month, t0, None),),
                )
            },
            {},
        ),
    )
    provider_record.save(
        config_dir,
        provider_record.Record(out={"gold": provider_record.Outage(month, t0, CLOCK)}),
    )
    assert pace_move.hold_until(config_dir, state_dir, "gold", t0) == month

    # At t1 monthly is stale; weekly is still 100% until Jan 21 (<= Feb 1).
    pace.save(
        state_dir,
        pace.State(
            {
                "gold": pace.Entry(
                    pace.source(sub),
                    (pace.Figure(100.0, week, t1, None),),
                    monthly_figures=(pace.Figure(100.0, month, t0, None),),
                )
            },
            {},
        ),
    )
    items = pace.standings(state_dir, settings, t1)
    assert items["gold"].known and not items["gold"].complete
    assert pace_move.hold_until(config_dir, state_dir, "gold", t1) == month

    # After manual back with held={'gold': month}, automatic_outages checks uncovered inside due().
    provider_record.save(config_dir, provider_record.Record())
    pace_move.save(config_dir, pace_move.State(held={"gold": month}))
    full = pace_move.full(items, t1)
    assert full == {"gold": week}
    called = False

    def fail_if_called(*_args: object, **_kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError("should not request an outage turn")

    monkeypatch.setattr(time, "time", lambda: t1)
    monkeypatch.setattr(cli_restart, "restart_turn", fail_if_called)
    paths = cast("cli_common.ClockPaths", type("Paths", (), {"config_home": config_home})())
    assert providers.automatic_outages(paths, full, STDOUT, items=items) == 0
    assert not called

    # A full window with a reset AFTER the recorded Feb 1 IS new and counts for both hold and outage.
    pace.save(
        state_dir,
        pace.State(
            {
                "gold": pace.Entry(
                    pace.source(sub),
                    (pace.Figure(100.0, later, t1, None),),
                    monthly_figures=(pace.Figure(100.0, month, t0, None),),
                )
            },
            {},
        ),
    )
    provider_record.save(
        config_dir,
        provider_record.Record(out={"gold": provider_record.Outage(month, t0, CLOCK)}),
    )
    items_later = pace.standings(state_dir, settings, t1)
    assert pace_move.hold_until(config_dir, state_dir, "gold", t1) == later
    assert pace_move.uncovered(
        pace_move.full(items_later, t1), items_later, pace_move.load(config_dir).held
    ) == {"gold": later}


def test_automatic_outages_rechecks_uncovered_hold_under_restart_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_home = tmp_path / "config"
    config_dir = config_home / "slimemold"
    config_dir.mkdir(parents=True)
    t1 = int(datetime(2027, 1, 15, 12, 0, tzinfo=UTC).timestamp())
    week = int(datetime(2027, 1, 21, 5, 0, tzinfo=UTC).timestamp())
    month = int(datetime(2027, 2, 1, 5, 0, tzinfo=UTC).timestamp())
    items = {
        "gold": pace.Standing(
            "gold", "stop", True, 100.0, -85.7, week, t1, None, None, "weekly", complete=False
        )
    }
    full = pace_move.full(items, t1)
    paths = cast("cli_common.ClockPaths", type("Paths", (), {"config_home": config_home})())

    class RacingTurn:
        def __enter__(self) -> None:
            pace_move.save(config_dir, pace_move.State(held={"gold": month}))

        def __exit__(self, *_args: object) -> None:
            return None

    fake_view = type("View", (), {"fleet": type("Fleet", (), {"providers": {"gold"}})()})()
    took_out = False

    def fail_take_out(*_args: object, **_kwargs: object) -> object:
        nonlocal took_out
        took_out = True
        raise AssertionError("should not take out after racing manual back")

    monkeypatch.setattr(time, "time", lambda: t1)
    monkeypatch.setattr(cli_restart, "restart_turn", lambda _paths: RacingTurn())
    monkeypatch.setattr(providers, "provider_view", lambda *_args, **_kwargs: fake_view)
    monkeypatch.setattr(provider_out, "take_out_all", fail_take_out)
    assert providers.automatic_outages(paths, full, STDOUT, items=items) == 0
    assert not took_out


@pytest.mark.parametrize(
    "extra",
    [
        "surplus_end = 24\n",
        "surplus = 24\nsurplus_end = 34\n",
        "surplus = true\n",
        "surplus = 34\nsurplus_end = '24'\n",
        "surplus = nan\n",
    ],
)
def test_surplus_config_rejects_invalid_thresholds(extra: str) -> None:
    with pytest.raises(ValueError):
        pace_config.parse_settings(CONFIG + extra)


def test_surplus_config_defaults_off_and_allows_single_or_pair() -> None:
    plain = pace_config.parse_settings(CONFIG)
    assert plain.subscriptions["blue"].surplus is None
    assert plain.subscriptions["blue"].surplus_end is None

    single = pace_config.parse_settings(CONFIG + "surplus = 34\n")
    assert single.subscriptions["red"].surplus == 34.0
    assert single.subscriptions["red"].surplus_end == 34.0

    pair = pace_config.parse_settings(CONFIG + "surplus = 34\nsurplus_end = 24\n")
    assert pair.subscriptions["red"].surplus == 34.0
    assert pair.subscriptions["red"].surplus_end == 24.0


def test_surplus_hysteresis_and_read_only_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_text = CONFIG + "surplus = 34\nsurplus_end = 24\n"
    settings = pace_config.parse_settings(config_text)
    config_path = tmp_path / "pace.toml"
    config_path.write_text(config_text)
    state_dir = tmp_path / "state"
    doc = report()
    row = doc["results"][3]
    weekly = row["data"]["windows"][0]
    day3 = datetime(2026, 12, 26, 15, 50, tzinfo=UTC).timestamp()
    day4 = day3 + 86400
    day5 = day4 + 86400

    def sample(at: float, used: float) -> pace.Standing:
        row["fetched_at"] = datetime.fromtimestamp(at, UTC).isoformat()
        weekly["used_percent"] = used
        return read(state_dir, settings, at, doc)["red"]

    # Day 3 (share 42.86): used 12 -> room ~30.9 (between 24 and 34), not in surplus yet.
    assert not sample(day3, 12.0).surplus
    assert "surplus" not in json.loads((state_dir / pace.NAME).read_text())

    # Day 4 (share 57.14): used 12 -> room ~45.1 (>= 34), enters surplus and persists.
    entered = sample(day4, 12.0)
    assert entered.level == "ok" and entered.surplus
    assert json.loads((state_dir / pace.NAME).read_text())["surplus"] == ["red"]

    # Day 4: used 30 -> room ~27.1 (between 24 and 34), stays in surplus via stored memory.
    assert sample(day4 + 60, 30.0).surplus

    # CLI output shows 'surplus' in text and JSON, and never writes pace.json.
    monkeypatch.setattr(time, "time", lambda: day4 + 60)
    before_bytes = (state_dir / pace.NAME).read_bytes()
    assert main(["pace", "--config", str(config_path), "--state-dir", str(state_dir)]) == 0
    red_line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("red "))
    assert "surplus" in red_line
    assert (state_dir / pace.NAME).read_bytes() == before_bytes

    assert (
        main(["pace", "--json", "--config", str(config_path), "--state-dir", str(state_dir)]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    by_name = {item["subscription"]: item for item in payload["subscriptions"]}
    assert by_name["blue"]["surplus"] is False
    assert by_name["red"]["level"] == "ok" and by_name["red"]["surplus"] is True
    assert (state_dir / pace.NAME).read_bytes() == before_bytes

    # Day 4: used 35 -> room ~22.1 (< 24), exits surplus and clears stored memory.
    assert not sample(day4 + 120, 35.0).surplus
    assert "surplus" not in json.loads((state_dir / pace.NAME).read_text())

    # Day 5 (share 71.43): used 44 -> room ~27.4 (between 24 and 34), stays out until >= 34.
    assert not sample(day5, 44.0).surplus


def test_surplus_requires_ok_current_figure_and_open_short_window(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(CONFIG + "surplus = 34\nsurplus_end = 24\n")
    doc = report()
    row = doc["results"][3]
    weekly = row["data"]["windows"][0]
    short = row["data"]["windows"][1]
    day4 = datetime(2026, 12, 27, 15, 50, tzinfo=UTC).timestamp()

    row["fetched_at"] = datetime.fromtimestamp(day4, UTC).isoformat()
    weekly["used_percent"] = 20.0
    short["used_percent"] = 0.0
    short["resets_at"] = datetime.fromtimestamp(day4 + 7200, UTC).isoformat()
    assert read(tmp_path, settings, day4, doc)["red"].surplus

    # Pinning to slow clears surplus; unpinning restores it.
    pace.set_pin(tmp_path, "red", pace.Pin("slow", int(day4 + 3600)))
    pinned = pace.standings(tmp_path, settings, day4 + 10)["red"]
    assert pinned.level == "slow" and not pinned.surplus
    pace.set_pin(tmp_path, "red", None)
    assert pace.standings(tmp_path, settings, day4 + 10)["red"].surplus

    # Stale reading (> max_age_minutes) clears surplus without modifying pace.json.
    before_bytes = (tmp_path / pace.NAME).read_bytes()
    stale_at = day4 + settings.max_age_minutes * 60 + 1
    assert not pace.standings(tmp_path, settings, stale_at)["red"].surplus
    assert (tmp_path / pace.NAME).read_bytes() == before_bytes

    # Full short window blocks surplus even when room >= 34.
    row["fetched_at"] = datetime.fromtimestamp(day4 + 60, UTC).isoformat()
    weekly["used_percent"] = 20.0
    short["used_percent"] = 95.0
    short_full = read(tmp_path, settings, day4 + 60, doc)["red"]
    assert short_full.level == "ok" and short_full.full_until is not None
    assert not short_full.surplus


def test_surplus_clears_when_subscription_source_changes_and_rejects_bad_state(
    tmp_path: Path,
) -> None:
    settings = pace_config.parse_settings(CONFIG + "surplus = 34\nsurplus_end = 24\n")
    doc = report()
    day4 = datetime(2026, 12, 27, 15, 50, tzinfo=UTC).timestamp()
    doc["results"][3]["fetched_at"] = datetime.fromtimestamp(day4, UTC).isoformat()
    doc["results"][3]["data"]["windows"][0]["used_percent"] = 10.0
    assert read(tmp_path, settings, day4, doc)["red"].surplus

    changed = pace_config.parse_settings(
        CONFIG.replace('account = "account-4"', 'account = "account-9"')
        + "surplus = 34\nsurplus_end = 24\n"
    )
    doc["results"][3]["account"]["id"] = "account-9"
    doc["results"][3]["data"]["windows"][0]["used_percent"] = 30.0
    assert not read(tmp_path, changed, day4 + 60, doc)["red"].surplus

    raw = json.loads((tmp_path / pace.NAME).read_text())
    raw["surplus"] = [123]
    (tmp_path / pace.NAME).write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="unreadable pace state"):
        pace.load(tmp_path)


def test_dual_window_surplus_requires_both_windows_to_be_current(tmp_path: Path) -> None:
    settings = pace_config.parse_settings(
        'zone = "UTC"\n'
        "[subscriptions.gold]\n"
        'provider = "opencode-go"\n'
        'account = "account-5"\n'
        'weekly = "weekly"\n'
        'monthly = "monthly"\n'
        "surplus = 34\n"
        "surplus_end = 24\n"
    )
    sub = settings.subscriptions["gold"]
    # Weekly window reset 3 days ago with a stale reading from before the reset;
    # monthly window has a fresh reading with room ~40 (>= 34) and tighter than weekly (~42.9).
    now = int(datetime(2027, 1, 20, 12, 0, tzinfo=UTC).timestamp())
    old_week_reset = int(datetime(2027, 1, 18, 0, 0, tzinfo=UTC).timestamp())
    stale_fetch = old_week_reset - 600
    month_reset = int(datetime(2027, 2, 1, 0, 0, tzinfo=UTC).timestamp())
    pace.save(
        tmp_path,
        pace.State(
            {
                "gold": pace.Entry(
                    pace.source(sub),
                    (pace.Figure(50.0, old_week_reset, stale_fetch, None),),
                    monthly_figures=(pace.Figure(20.0, month_reset, now - 60, None),),
                )
            },
            {},
        ),
    )
    item = pace.standings(tmp_path, settings, now)["gold"]
    assert item.known and item.level == "ok" and item.window == "monthly"
    assert item.room is not None and item.room >= 34
    assert not item.surplus


USE_UP = "\n[use_up]\nhours = 6\nleave = 1\n"
RESERVE = "reserve = 5\n"
WEEK_END = int(datetime(2027, 1, 2, 8, tzinfo=UTC).timestamp())


def near_settings(rule: str, *, monthly: bool = False) -> pace_config.Settings:
    return pace_config.parse_settings(
        '[subscriptions.blue]\nprovider = "claude"\naccount = "one"\nweekly = "week"\n'
        + ('monthly = "month"\n' if monthly else "")
        + "slow = 10\nstop = 2\n"
        + rule
    )


def near_reset(  # noqa: PLR0913
    used: float,
    *,
    monthly_age: int | None = None,
    before: float = 3 * 3600,
    age: int = 0,
    monthly: tuple[float, int] | None = None,
    pins: dict[str, pace.Pin] | None = None,
    rule: str = USE_UP,
) -> pace.Standing:
    settings = near_settings(rule, monthly=bool(monthly))
    now = WEEK_END - before
    fetched = int(now) - age
    entry = pace.Entry(
        pace.source(settings.subscriptions["blue"]),
        (pace.Figure(used, WEEK_END, fetched, None),),
        monthly_figures=(
            pace.Figure(*monthly, fetched if monthly_age is None else int(now) - monthly_age, None),
        )
        if monthly
        else (),
    )
    return pace.standings_for(pace.State({"blue": entry}, pins or {}), settings, now)["blue"]


@pytest.mark.parametrize(
    ("used", "before", "level", "use_up"),
    [
        pytest.param(94, 6 * 3600 + 1, "slow", False, id="just-outside-the-hours"),
        pytest.param(94, 6 * 3600, "ok", True, id="just-inside-the-hours"),
        pytest.param(98.9, 3600, "ok", True, id="above-the-rest"),
        pytest.param(99, 3600, "stop", False, id="at-the-rest"),
        pytest.param(99.5, 3600, "stop", False, id="below-the-rest"),
    ],
)
def test_a_window_is_used_up_to_the_rest_shortly_before_its_reset(
    used: float, before: float, level: str, use_up: bool
) -> None:
    item = near_reset(used, before=before)
    assert (item.level, item.use_up) == (level, use_up)


@pytest.mark.parametrize(
    ("used", "use_up"),
    [pytest.param(94, True, id="above-the-rest"), pytest.param(99, False, id="at-the-rest")],
)
def test_an_old_figure_from_before_the_same_reset_is_unknown_but_still_used_up(
    used: float, use_up: bool
) -> None:
    item = near_reset(used, age=80 * 60)
    assert (item.known, item.use_up, item.used) == (False, use_up, used)


@pytest.mark.parametrize(
    ("used", "age", "pins", "kept_until"),
    [
        pytest.param(98.9, 0, {}, None, id="above-the-rest"),
        pytest.param(99, 0, {}, WEEK_END, id="at-the-rest"),
        pytest.param(99, 80 * 60, {}, WEEK_END, id="old-figure"),
        pytest.param(99, 0, {"blue": pace.Pin("ok", WEEK_END)}, None, id="pinned"),
    ],
)
def test_the_rest_is_kept_until_the_reset(
    used: float, age: int, pins: dict[str, pace.Pin], kept_until: int | None
) -> None:
    assert near_reset(used, age=age, pins=pins).kept_until == kept_until


MONTH_END = int(datetime(2027, 1, 20, 8, tzinfo=UTC).timestamp())


@pytest.mark.parametrize("used", [94, 99])
def test_a_reset_that_has_passed_never_counts(used: float) -> None:
    item = near_reset(used, before=-169 * 3600, age=10_500 * 60)
    assert (item.known, item.use_up, item.kept_until) == (False, False, None)


def refuse_high_priority(item: pace.Standing, now: float) -> None:
    with pytest.raises(spore_levels.Deferred, match="blue: 1% kept until the reset"):
        spore_levels.choose(
            {"blue": "oak"},
            {"blue": item},
            {},
            previous=None,
            priority="high",
            now=now,
            settings=pace_config.parse_settings(CONFIG + USE_UP),
        )


def test_an_old_week_at_the_rest_holds_beside_a_fresh_slow_month() -> None:
    item = near_reset(99, age=80 * 60, monthly=(40, MONTH_END), monthly_age=0)
    assert (item.known, item.level, item.window) == (True, "slow", "monthly")
    refuse_high_priority(item, WEEK_END - 3 * 3600)


def test_an_old_month_at_the_rest_holds_beside_a_fresh_week() -> None:
    month_end = WEEK_END - 3600
    item = near_reset(99, before=7 * 3600, monthly=(99, month_end), monthly_age=80 * 60)
    assert (item.known, item.window) == (True, "weekly")
    refuse_high_priority(item, WEEK_END - 7 * 3600)


@pytest.mark.parametrize(
    ("used", "monthly", "opens_at"),
    [
        pytest.param(94, None, WEEK_END - 6 * 3600, id="above-the-rest"),
        pytest.param(99, None, None, id="at-the-rest"),
        pytest.param(94, (90, MONTH_END), None, id="month-still-at-stop"),
    ],
)
def test_the_start_of_using_up_is_known_only_where_it_opens_the_subscription(
    used: float, monthly: tuple[float, int] | None, opens_at: int | None
) -> None:
    assert near_reset(used, before=7 * 3600, monthly=monthly).opens_at == opens_at


def test_a_tighter_month_decides_with_an_old_figure_too() -> None:
    month_end = int(datetime(2027, 1, 20, 8, tzinfo=UTC).timestamp())
    assert near_reset(94, age=80 * 60, monthly=(90, month_end)).use_up is False


def test_without_the_table_the_last_hours_keep_the_usual_level() -> None:
    item = near_reset(94, rule="")
    assert (item.level, item.use_up) == ("slow", False)


def test_a_tighter_month_decides_over_a_week_being_used_up() -> None:
    month_end = int(datetime(2027, 1, 20, 8, tzinfo=UTC).timestamp())
    item = near_reset(94, monthly=(90, month_end))
    assert (item.level, item.use_up, item.window) == ("stop", False, "monthly")


def test_the_window_with_the_stricter_level_supplies_the_figures() -> None:
    month_end = int(datetime(2027, 1, 20, 8, tzinfo=UTC).timestamp())
    item = near_reset(97, monthly=(36, month_end))
    assert item.room == pytest.approx(14 * 100 / 31 - 36)
    assert (item.level, item.use_up, item.window) == ("slow", False, "monthly")


def test_a_month_is_used_up_before_its_reset() -> None:
    item = near_reset(50, monthly=(94, WEEK_END))
    assert (item.level, item.use_up, item.window) == ("ok", True, "monthly")


def test_a_pinned_level_wins_over_using_up() -> None:
    item = near_reset(94, pins={"blue": pace.Pin("slow", WEEK_END)})
    assert (item.level, item.use_up) == ("slow", False)


@pytest.mark.parametrize(
    "table",
    [
        "hours = 6",
        "leave = 1",
        "hours = 0\nleave = 1",
        "hours = 24\nleave = 1",
        "hours = 6\nleave = -1",
        "hours = 6\nleave = 100",
        "hours = true\nleave = 1",
        "hours = 6\nleave = 1\nother = 1",
    ],
)
def test_a_bad_use_up_table_is_refused(table: str) -> None:
    with pytest.raises(ValueError, match=r"use_up|hours|leave"):
        pace_config.parse_settings(f"{CONFIG}[use_up]\n{table}\n")


def test_pace_shows_a_subscription_being_used_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "pace.toml"
    config.write_text(CONFIG + USE_UP)
    settings = pace_config.parse_settings(config.read_text())
    doc = report()
    now = WEEK_END - 3 * 3600
    doc["results"][0]["fetched_at"] = datetime.fromtimestamp(now, UTC).isoformat()
    doc["results"][0]["data"]["windows"][0]["used_percent"] = 94
    read(tmp_path, settings, now, doc)
    monkeypatch.setattr(time, "time", lambda: now)
    args = ["pace", "--config", str(config), "--state-dir", str(tmp_path)]
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        "blue  ok  use up  94% used  +6.0 points  resets 2027-01-02 09:00  0m 0s old"
    )
    assert main([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["subscriptions"][0]["use_up"] is True


@pytest.mark.parametrize(
    ("used", "monthly", "until"),
    [
        pytest.param(94.9, None, None, id="week-just-below"),
        pytest.param(95, None, WEEK_END, id="week-at-the-limit"),
        pytest.param(40, (94.9, MONTH_END), None, id="month-just-below"),
        pytest.param(40, (95, MONTH_END), MONTH_END, id="month-at-the-limit"),
    ],
)
def test_a_window_at_its_reserve_is_kept_until_its_reset(
    used: float, monthly: tuple[float, int] | None, until: int | None
) -> None:
    item = near_reset(used, before=7 * 3600, monthly=monthly, rule=RESERVE)
    assert (item.known, item.kept_until, item.reserve_until) == (True, until, until)


@pytest.mark.parametrize("used", [94.9, 95, 99])
def test_the_reserve_changes_no_level(used: float) -> None:
    plain = near_reset(used, before=7 * 3600, rule="")
    assert near_reset(used, before=7 * 3600, rule=RESERVE).level == plain.level


@pytest.mark.parametrize(
    ("monthly", "level", "use_up", "until"),
    [
        pytest.param(None, "ok", True, None, id="week-gives-way-to-leave"),
        pytest.param((30, MONTH_END), "ok", True, None, id="month-free"),
        pytest.param((96, MONTH_END), "stop", False, MONTH_END, id="month-reached"),
    ],
)
def test_in_the_last_hours_the_weeks_reserve_gives_way_and_the_months_holds(
    monthly: tuple[float, int] | None, level: str, use_up: bool, until: int | None
) -> None:
    item = near_reset(97, monthly=monthly, rule=RESERVE + USE_UP)
    assert (item.level, item.use_up, item.kept_until, item.reserve_until) == (
        level,
        use_up,
        until,
        until,
    )


def test_the_week_at_its_rest_still_counts_over_the_reserve() -> None:
    item = near_reset(99, rule=RESERVE + USE_UP)
    assert (item.level, item.kept_until, item.reserve_until) == ("stop", WEEK_END, None)


def test_the_months_reserve_gives_way_in_its_own_last_hours() -> None:
    item = near_reset(40, monthly=(97, WEEK_END - 3600), before=7 * 3600, rule=RESERVE + USE_UP)
    assert (item.level, item.use_up, item.kept_until) == ("ok", True, None)


@pytest.mark.parametrize(
    ("used", "before", "until"),
    [
        pytest.param(96, 7 * 3600, None, id="at-the-reserve"),
        pytest.param(99, 3 * 3600, WEEK_END, id="at-the-rest"),
    ],
)
def test_an_old_figure_never_holds_through_the_reserve_but_keeps_the_rest(
    used: float, before: float, until: int | None
) -> None:
    item = near_reset(used, before=before, age=80 * 60, rule=RESERVE + USE_UP)
    assert (item.known, item.kept_until, item.reserve_until) == (False, until, None)


def test_a_pin_wins_over_the_reserve() -> None:
    item = near_reset(96, before=7 * 3600, pins={"blue": pace.Pin("ok", WEEK_END)}, rule=RESERVE)
    assert (item.level, item.kept_until, item.reserve_until) == ("ok", None, None)


@pytest.mark.parametrize("value", ["-1", "100", "true", '"5"'])
def test_a_bad_reserve_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="reserve"):
        pace_config.parse_settings(f"{CONFIG}reserve = {value}\n")


def test_high_priority_is_refused_at_the_reserve() -> None:
    now = WEEK_END - 7 * 3600
    with pytest.raises(spore_levels.Deferred, match="blue: 5% reserve kept until the reset in 7 h"):
        spore_levels.choose(
            {"blue": "oak"},
            {"blue": near_reset(95, before=7 * 3600, rule=RESERVE)},
            {},
            previous=None,
            priority="high",
            now=now,
            settings=near_settings(RESERVE),
        )


def test_pace_shows_a_subscription_at_its_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "pace.toml"
    config.write_text(
        CONFIG.replace('weekly = "seven_day"\n', 'weekly = "seven_day"\nreserve = 5\n')
    )
    settings = pace_config.parse_settings(config.read_text())
    doc = report()
    now = WEEK_END - 7 * 3600
    doc["results"][0]["fetched_at"] = datetime.fromtimestamp(now, UTC).isoformat()
    doc["results"][0]["data"]["windows"][0]["used_percent"] = 96
    read(tmp_path, settings, now, doc)
    monkeypatch.setattr(time, "time", lambda: now)
    args = ["pace", "--config", str(config), "--state-dir", str(tmp_path)]
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        "blue  ok  reserve until 2027-01-02 09:00  96% used  +4.0 points  "
        "resets 2027-01-02 09:00  0m 0s old"
    )
    assert main([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["subscriptions"][0]["reserve_until"] == WEEK_END


LATE_MONTH = WEEK_END + 27 * 3600
LATE = (
    '[subscriptions.blue]\nprovider = "claude"\naccount = "one"\nweekly = "week"\nmonthly = "month"\n'
    "slow = 7\nstop = 2\nreserve = 15\n[use_up]\nhours = 6\nleave = 1\n"
)


def late_month(before: float, *, week: float = 90, settings_text: str = LATE) -> pace.Standing:
    settings = pace_config.parse_settings(settings_text)
    now = WEEK_END - before
    fetched = int(now)
    entry = pace.Entry(
        pace.source(settings.subscriptions["blue"]),
        (pace.Figure(week, WEEK_END, fetched, None),),
        monthly_figures=(pace.Figure(86, LATE_MONTH, fetched, None),),
    )
    return pace.standings_for(pace.State({"blue": entry}, {}), settings, now)["blue"]


def test_use_up_is_off_while_the_months_reserve_holds() -> None:
    item = late_month(3 * 3600)
    assert (item.level, item.use_up, item.kept_until, item.reserve_until) == (
        "ok",
        False,
        LATE_MONTH,
        LATE_MONTH,
    )


def test_the_start_of_using_up_skips_a_time_at_which_a_hold_applies() -> None:
    assert late_month(8 * 3600).opens_at == LATE_MONTH - 6 * 3600


def test_no_surplus_while_a_hold_applies() -> None:
    settings = LATE.replace("reserve = 15\n", "reserve = 15\nsurplus = 10\nsurplus_end = 5\n")
    item = late_month(8 * 3600, week=70, settings_text=settings)
    assert item.room == pytest.approx(30 * 100 / 31 - 86)
    assert (item.kept_until, item.surplus) == (LATE_MONTH, False)
