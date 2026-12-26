import json
import os
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from slimemold.cli import main
from slimemold.providers import pace, pace_config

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
    assert "provider, account (ID) and weekly" in capsys.readouterr().out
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
