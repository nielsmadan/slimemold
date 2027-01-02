import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.commands import common as cli_common
from slimemold.config.sync import load_settings
from slimemold.providers import pace, pace_config, provider_record
from slimemold.providers.pace import Standing
from slimemold.providers.provider_record import Outage
from slimemold.spores import spore_levels, spore_policy
from slimemold.spores.dispatch import NAME, Choice, LevelRequest, record_dispatch

NOW = int(datetime(2026, 8, 1, 4, 0, tzinfo=UTC).timestamp())
PROFILES = {"google": "maple", "openai": "oak", "anthropic": "spruce"}
LEVELS = """[mid]
google = "maple"
openai = "oak"
anthropic = "spruce"

[low]
anthropic = "cedar"
openai = "pine"
"""
PACE = """[subscriptions.openai]
provider = "codex"
account = "blue"
weekly = "week"
"""


def figure(
    name: str,
    room: float | None,
    *,
    level: str = "ok",
    reset: int | None = None,
    full_until: int | None = None,
) -> Standing:
    return Standing(
        subscription=name,
        level=level,
        known=room is not None,
        room=room,
        used=40 - room if room is not None else None,
        resets_at=reset,
        fetched_at=NOW if room is not None else None,
        full_until=full_until,
        pinned_until=None,
    )


def pick(
    *readings: Standing,
    previous: str | None = None,
    priority: str = "normal",
    out: dict[str, Outage] | None = None,
) -> Choice:
    return spore_levels.choose(
        PROFILES,
        {s.subscription: s for s in readings},
        out or {},
        previous=previous,
        priority=priority,
        now=NOW,
        settings=pace_config.parse_settings(PACE),
    )


def test_most_room_beats_missing_and_stale_figures_even_when_they_were_chosen_last() -> None:
    selected = pick(figure("google", None), figure("openai", 2), previous="google")
    assert selected.profile == "oak"
    assert "most room" in selected.reason


@pytest.mark.parametrize(
    "blocked",
    [
        figure("google", 25, level="slow"),
        figure("google", 25, level="stop"),
        figure("google", 25, full_until=NOW + 1),
    ],
)
def test_a_blocked_subscription_loses_even_with_high_priority(blocked: Standing) -> None:
    assert pick(blocked, figure("anthropic", 9), priority="high").profile == "spruce"


def test_full_window_expires_at_its_limit() -> None:
    assert pick(figure("google", 25, full_until=NOW), figure("anthropic", 9)).profile == "maple"


def test_earliest_reset_among_those_within_five_points() -> None:
    readings = [
        figure("openai", 20, reset=NOW + 300),
        figure("anthropic", 15, reset=NOW + 200),
        figure("google", 14.9, reset=NOW + 100),
    ]
    assert pick(*readings, previous="google").profile == "spruce"
    assert pick(*readings, previous="openai").profile == "oak"
    assert pick(*readings, previous="anthropic").profile == "spruce"


def test_no_figures_uses_the_order_in_the_level_even_with_a_previous_choice() -> None:
    out = {"google": Outage(NOW + 60, NOW - 60, "test")}
    assert pick(figure("openai", None), previous="anthropic", out=out).profile == "oak"


def test_an_unknown_figure_ranks_last_and_only_a_pin_can_hold_its_last_level() -> None:
    stale = replace(figure("google", None, level="stop"), fetched_at=NOW - 3601, used=80)
    assert pick(stale, figure("openai", 2)).profile == "oak"
    fallback = pick(stale, figure("openai", None))
    assert fallback.profile == "maple" and "unknown" in fallback.reason
    assert pick(replace(stale, pinned_until=NOW + 60), figure("openai", None)).profile == "oak"


def test_high_priority_uses_the_most_room_only_among_slowed_subscriptions() -> None:
    readings = [
        figure("google", 5, full_until=NOW + 100),
        figure("anthropic", -3, level="slow", reset=NOW + 60),
        figure("openai", -1, level="slow", reset=NOW + 300),
    ]
    choice = pick(*readings, priority="high", previous="anthropic")
    assert choice.profile == "oak"
    assert "high priority" in choice.reason


def test_high_priority_cannot_use_an_out_or_full_subscription() -> None:
    out = {"google": Outage(NOW + 60, NOW - 60, "test")}
    with pytest.raises(spore_levels.Deferred, match="out or full"):
        pick(
            figure("openai", 30, full_until=NOW + 120),
            figure("anthropic", None, full_until=NOW + 120),
            priority="high",
            out=out,
        )


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config/slimemold"
    config.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config.parent))
    monkeypatch.setattr(cli_common, "calling_agent", lambda: "lead")
    monkeypatch.setattr("slimemold.commands.spores.time.time", lambda: NOW)
    (config / "config.toml").write_text(
        'agents_dir = "../../agents"\nprompt_dir = "prompts"\nwrapper_dir = "bin"\n'
        'bellhop_config = "bellhop.toml"\ndefault_cwd = "work"\n[homes]\n'
    )
    spores = tmp_path / "agents/spores"
    spores.mkdir(parents=True)
    (spores / "profiles.toml").write_text(
        '[maple]\nharness="antigravity"\nmodel="a"\neffort="medium"\n'
        '[oak]\nharness="codex"\nmodel="b"\neffort="medium"\n'
        '[spruce]\nharness="claude"\nmodel="c"\neffort="medium"\n'
        '[cedar]\nharness="pi"\nmodel="anthropic/d"\neffort="low"\n'
        '[pine]\nharness="codex"\nmodel="e"\neffort="low"\n'
    )
    (spores / "levels.toml").write_text(LEVELS)
    (tmp_path / "brief").write_text("Fix the title.\n")
    return tmp_path


@pytest.fixture
def figures(fleet: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Standing]:
    (fleet / "config/slimemold/pace.toml").write_text(PACE)
    readings: dict[str, Standing] = {}
    monkeypatch.setattr(pace, "standings", lambda directory, settings, now: readings)
    return readings


def dispatch(fleet: Path, task: str, *options: str) -> int:
    return cli.main(
        [
            "dispatch",
            "--state-dir",
            str(fleet / "clock"),
            "--project",
            "widgets",
            "--task",
            task,
            "--brief",
            str(fleet / "brief"),
            *options,
        ]
    )


@pytest.mark.parametrize(
    ("entry", "error"),
    [('google = "missing"', "missing"), ('openai = "cedar"', "is on anthropic")],
)
def test_sync_refuses_bad_references_before_writing(
    fleet: Path, entry: str, error: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (fleet / "agents/spores/levels.toml").write_text(f"[mid]\n{entry}\n")
    config = fleet / "config/slimemold/config.toml"
    assert cli.main(["sync", "--config", str(config)]) == 1
    message = capsys.readouterr().err
    assert "levels.toml" in message and error in message
    assert not (config.parent / "bellhop.toml").exists()


def test_legacy_replay_and_new_profile_refusal(
    fleet: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    levels = fleet / "agents/spores/levels.toml"
    levels.unlink()
    assert dispatch(fleet, "old", "--profile", "oak") == 0
    receipt = capsys.readouterr().out
    levels.write_text(LEVELS)
    assert dispatch(fleet, "old", "--profile", "oak") == 0
    assert capsys.readouterr().out == receipt
    assert dispatch(fleet, "new", "--profile", "oak") == 1
    assert "--level" in capsys.readouterr().err
    assert dispatch(fleet, "new", "--level", "mid") == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "maple"
    assert dispatch(fleet, "new", "--profile", "maple") == 1
    assert "--level" in capsys.readouterr().err


def test_policy_filters_before_pacing_and_rechecks_replays(
    fleet: Path, figures: dict[str, Standing], capsys: pytest.CaptureFixture[str]
) -> None:
    spores = fleet / "agents/spores"
    (spores / "projects.toml").write_text('[projects]\nwidgets="client"\n')
    profiles = spores / "profiles.toml"
    original = profiles.read_text()
    profiles.write_text(original.replace("[oak]", "[oak]\ntrains_on_requests=false"))
    figures["openai"] = figure("openai", 10)
    figures["google"] = figure("google", 40)
    assert dispatch(fleet, "one", "--level", "mid") == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "oak"
    profiles.write_text(original.replace("[maple]", "[maple]\ntrains_on_requests=false"))
    assert dispatch(fleet, "one", "--level", "mid") == 1
    assert "oak trains on requests" in capsys.readouterr().err
    assert dispatch(fleet, "two", "--level", "mid") == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "maple"


def test_policy_uses_previous_subscription_before_checking_sandbox(
    fleet: Path, figures: dict[str, Standing], capsys: pytest.CaptureFixture[str]
) -> None:
    spores = fleet / "agents/spores"
    (spores / "projects.toml").write_text("[projects]\n")
    profiles = spores / "profiles.toml"
    profiles.write_text(
        profiles.read_text().replace('effort="medium"', 'effort="medium"\ntrains_on_requests=false')
    )
    (spores / "levels.toml").write_text(LEVELS + '\n[first]\nopenai="oak"\n')
    config = fleet / "config/slimemold/config.toml"
    config.write_text('launcher_file="launcher.toml"\n' + config.read_text())
    config.with_name("launcher.toml").write_text(
        '[spore_sandbox]\nroot="/checkouts"\n[spore_sandbox.profiles]\n'
        'maple=["/bin/example", "{workdir}"]\n'
    )
    figures["openai"] = figure("openai", 22)
    figures["google"] = figure("google", 25)
    assert dispatch(fleet, "one", "--level", "first") == 0
    capsys.readouterr()
    assert dispatch(fleet, "two", "--level", "mid") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["profile"] == "oak"
    assert result["reason"] == "last choice within 5 points"


def test_policy_rechecks_saved_profile_even_after_level_is_removed(
    fleet: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spores = fleet / "agents/spores"
    projects = spores / "projects.toml"
    projects.write_text('allow_own_private=true\n[projects]\nwidgets="own_private"\n')
    assert dispatch(fleet, "one", "--level", "mid") == 0
    receipt = capsys.readouterr().out
    (spores / "levels.toml").unlink()
    assert dispatch(fleet, "one", "--level", "mid") == 0
    assert capsys.readouterr().out == receipt
    projects.write_text('[projects]\nwidgets="own_private"\n')
    assert dispatch(fleet, "one", "--level", "mid") == 1
    assert "own private code requires" in capsys.readouterr().err
    assert dispatch(fleet, "two", "--level", "mid") == 1
    assert "requires spores/levels.toml" in capsys.readouterr().err


def test_policy_refusal_is_not_a_pacing_hold(
    fleet: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (fleet / "agents/spores/projects.toml").write_text("")
    assert dispatch(fleet, "one", "--level", "mid", "--priority", "high") == 1
    error = capsys.readouterr().err
    assert "client code" in error and all(name in error for name in PROFILES.values())
    assert not (fleet / "clock" / NAME).exists()


def test_unverified_public_repository_drops_training_profiles(
    fleet: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spores = fleet / "agents/spores"
    (spores / "projects.toml").write_text('[projects]\nwidgets="open_source"\n')
    profiles = spores / "profiles.toml"
    profiles.write_text(
        profiles.read_text().replace("[spruce]", "[spruce]\ntrains_on_requests=false")
    )
    calls: list[str] = []
    monkeypatch.setattr(spore_policy, "github_public", calls.append)
    assert dispatch(fleet, "one", "--level", "mid") == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "spruce"
    assert calls == []


def test_selector_without_a_project_cannot_choose_training_profiles(fleet: Path) -> None:
    (fleet / "agents/spores/projects.toml").write_text("allow_own_private=true\n")
    with pytest.raises(ValueError, match="no project: client code"):
        select = spore_levels.selector(
            fleet / "config/slimemold", fleet / "clock", "mid", "high", NOW
        )
        select(None)


def test_no_pace_config_uses_each_levels_order_and_skips_an_out_provider(
    fleet: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet / "config/slimemold"
    provider_record.save(
        config, provider_record.Record(out={"google": Outage(NOW + 100, NOW - 1, "test")})
    )
    assert dispatch(fleet, "one", "--level", "mid") == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "oak"
    assert dispatch(fleet, "two", "--level", "low") == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "cedar"


def test_all_out_or_full_defers_even_high_priority(
    fleet: Path, figures: dict[str, Standing], capsys: pytest.CaptureFixture[str]
) -> None:
    out = {"openai": Outage(NOW + 900, NOW - 5, "test")}
    provider_record.save(fleet / "config/slimemold", provider_record.Record(out=out))
    figures["openai"] = figure("openai", 10, full_until=NOW + 3600)
    figures["anthropic"] = figure("anthropic", 30, full_until=NOW + 1800)
    assert dispatch(fleet, "one", "--level", "low", "--priority", "high") == 3
    assert "2026-08-01 04:30" in capsys.readouterr().err
    assert not (fleet / "clock" / NAME).exists()


def test_new_profile_and_unknown_level_leave_no_request(
    fleet: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert dispatch(fleet, "one", "--profile", "oak") == 1
    assert "--level" in capsys.readouterr().err
    assert dispatch(fleet, "one", "--level", "unknown") == 1
    assert "unknown level" in capsys.readouterr().err
    assert not (fleet / "clock" / NAME).exists()


def test_replay_preserves_the_original_profile_reason_and_priority(
    fleet: Path, figures: dict[str, Standing], capsys: pytest.CaptureFixture[str]
) -> None:
    figures["openai"] = figure("openai", 15)
    assert dispatch(fleet, "one", "--level", "mid") == 0
    first = json.loads(capsys.readouterr().out)
    assert first["profile"] == "oak"
    assert first["level"] == "mid"
    assert first["priority"] == "normal"
    assert "most room" in first["reason"]
    figures["google"] = figure("google", 21)
    assert dispatch(fleet, "one", "--level", "mid", "--priority", "high") == 0
    assert json.loads(capsys.readouterr().out) == first
    assert dispatch(fleet, "one", "--level", "low") == 1
    assert "different request" in capsys.readouterr().err
    assert dispatch(fleet, "two", "--level", "mid") == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "maple"
    assert cli.main(["spore", "list", "--json", "--state-dir", str(fleet / "clock")]) == 0
    rows = json.loads(capsys.readouterr().out)["dispatches"]
    for key in ("profile", "subscription", "level", "priority", "reason", "receipt"):
        assert rows[0][key] == first[key]
    with closing(sqlite3.connect(fleet / "clock" / NAME)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("SELECT profile FROM requests ORDER BY rowid").fetchall() == [
            ("oak",),
            ("maple",),
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_nearly_equal_subscriptions_keep_the_last_choice_across_dispatches(
    fleet: Path, figures: dict[str, Standing], capsys: pytest.CaptureFixture[str]
) -> None:
    for index, (room, expected) in enumerate(
        [(10, "oak"), (15, "oak"), (9, "oak"), (16, "spruce"), (11, "spruce")]
    ):
        figures["openai"] = figure("openai", 10, reset=NOW + 60)
        figures["anthropic"] = figure("anthropic", room, reset=NOW + 300)
        assert dispatch(fleet, f"task-{index}", "--level", "mid") == 0
        assert json.loads(capsys.readouterr().out)["profile"] == expected


@pytest.mark.parametrize(
    ("reset", "retry"), [(NOW + 1800, "2026-08-01 04:30"), (None, "2026-08-01 05:00")]
)
def test_all_slowed_refuse_without_a_record_and_offer_the_first_retry(
    fleet: Path,
    figures: dict[str, Standing],
    capsys: pytest.CaptureFixture[str],
    reset: int | None,
    retry: str,
) -> None:
    figures["openai"] = figure("openai", -17, level="stop")
    figures["anthropic"] = figure("anthropic", -1, level="slow", reset=reset)
    assert dispatch(fleet, "one", "--level", "low") == 3
    message = capsys.readouterr().err
    assert retry in message and "--priority high" in message
    assert not (fleet / "clock" / NAME).exists()
    assert dispatch(fleet, "one", "--level", "low", "--priority", "high") == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["profile"] == "cedar"
    assert receipt["priority"] == "high"
    assert dispatch(fleet, "one", "--level", "low") == 0
    assert json.loads(capsys.readouterr().out) == receipt


@pytest.mark.parametrize("hold", ["out", "full"])
def test_retry_includes_an_earlier_hold_on_an_otherwise_usable_subscription(
    fleet: Path, figures: dict[str, Standing], capsys: pytest.CaptureFixture[str], hold: str
) -> None:
    figures["anthropic"] = figure("anthropic", -3, level="slow")
    release = NOW + 600
    if hold == "out":
        out = {"openai": Outage(release, NOW - 5, "test")}
        provider_record.save(fleet / "config/slimemold", provider_record.Record(out=out))
        figures["openai"] = figure("openai", 10)
    else:
        figures["openai"] = figure("openai", 10, full_until=release)
    assert dispatch(fleet, "one", "--level", "low") == 3
    assert "2026-08-01 04:10 UTC" in capsys.readouterr().err
    assert not (fleet / "clock" / NAME).exists()


def test_retry_uses_the_configured_day_start_and_zone(
    fleet: Path,
    figures: dict[str, Standing],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = fleet / "config/slimemold/pace.toml"
    config.write_text('zone = "Europe/Berlin"\nday_start = "06:20"\n' + PACE)
    figures["openai"] = figure("openai", -1, level="slow", reset=NOW + 3600)
    figures["anthropic"] = figure("anthropic", -17, level="stop")
    assert dispatch(fleet, "one", "--level", "low") == 3
    assert "2026-08-01 06:20 Europe/Berlin" in capsys.readouterr().err
    monkeypatch.setattr("slimemold.commands.spores.time.time", lambda: NOW + 20 * 60)
    figures["openai"] = figure("openai", -1, level="slow")
    assert dispatch(fleet, "one", "--level", "low") == 3
    assert "2026-08-02 06:20 Europe/Berlin" in capsys.readouterr().err


def test_dispatch_reads_the_configured_clock_state(
    fleet: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (fleet / "config/slimemold/pace.toml").write_text(PACE)
    sub = pace_config.parse_settings(PACE).subscriptions["openai"]
    entry = pace.Entry(pace.source(sub), (pace.Figure(4, NOW + 86400, NOW, None),))
    pace.save(fleet / "clock", pace.State({"openai": entry}, {}))
    assert dispatch(fleet, "one", "--level", "mid") == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "oak"


def test_competing_level_requests_use_one_choice(tmp_path: Path) -> None:
    def submit(name: str) -> dict[str, str]:
        choice = Choice(PROFILES[name], name, "most room")
        request = LevelRequest(
            "widgets", "work", "lead", "mid", "Fix it.", "normal", lambda last: choice
        )
        return record_dispatch(tmp_path, request)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(submit, PROFILES))
    assert results == [results[0]] * len(PROFILES)
    assert results[0]["profile"] == PROFILES[results[0]["subscription"]]


def test_selector_excludes_harnesses_and_raises_plain_value_error_when_empty(fleet: Path) -> None:
    config = fleet / "config/slimemold"
    select = spore_levels.selector(
        config,
        fleet / "clock",
        "mid",
        "normal",
        NOW,
        exclude_harnesses={"antigravity"},
    )
    assert select(None).profile == "oak"
    assert spore_levels.usable_for_level(fleet / "agents", "mid", {"antigravity"}) == {
        "openai": "oak",
        "anthropic": "spruce",
    }

    (fleet / "agents/spores/levels.toml").write_text('[agy_only]\ngoogle = "maple"\n')
    empty_select = spore_levels.selector(
        config,
        fleet / "clock",
        "agy_only",
        "normal",
        NOW,
        exclude_harnesses={"antigravity"},
    )
    with pytest.raises(ValueError, match="antigravity") as exc_info:
        empty_select(None)
    assert type(exc_info.value) is ValueError
    assert not isinstance(exc_info.value, spore_levels.Deferred)


def test_selector_account_home_previous_excluded_and_check_profile(
    fleet: Path, figures: dict[str, Standing]
) -> None:
    config = fleet / "config/slimemold"
    (config / "config.toml").write_text(
        'agents_dir = "~/agents"\nprompt_dir = "prompts"\nwrapper_dir = "bin"\n'
        'bellhop_config = "bellhop.toml"\ndefault_cwd = "work"\n[homes]\n'
    )
    figures["google"] = figure("google", 25)
    figures["openai"] = figure("openai", 24)
    figures["anthropic"] = figure("anthropic", 22)
    checked: list[str] = []

    select = spore_levels.selector(
        config,
        fleet / "clock",
        "mid",
        "normal",
        NOW,
        check_profile=checked.append,
        exclude_harnesses={"antigravity"},
        account_home=fleet,
    )
    choice = select("google")
    assert choice.subscription == "openai"
    assert choice.profile == "oak"
    assert checked == ["oak"]

    def reject(_profile: str) -> None:
        raise ValueError("missing repository")

    failing_select = spore_levels.selector(
        config,
        fleet / "clock",
        "mid",
        "normal",
        NOW,
        check_profile=reject,
        exclude_harnesses={"antigravity"},
        account_home=fleet,
    )
    with pytest.raises(ValueError, match="missing repository"):
        failing_select("google")


@pytest.mark.parametrize(
    ("profile", "reason"),
    [
        ("oak", "Codex stores sessions by date"),
        ("maple", "Antigravity stores sessions by conversation ID"),
    ],
)
def test_sync_refuses_session_dir_for_unsupported_harnesses(
    fleet: Path,
    capsys: pytest.CaptureFixture[str],
    profile: str,
    reason: str,
) -> None:
    config = fleet / "config/slimemold/config.toml"
    config.write_text('launcher_file = "launcher.toml"\n' + config.read_text())
    config.with_name("launcher.toml").write_text(
        "[spore_sandbox]\n"
        'root = "/checkouts"\n'
        "[spore_sandbox.profiles]\n"
        f'{profile} = ["/bin/example", "--workdir", "{{workdir}}", "--allow", "{{session_dir}}"]\n'
    )
    assert cli.main(["sync", "--config", str(config)]) == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize(
    ("worker", "reason"),
    [
        (
            'maple = { sandbox = "nono", save_login = true }',
            "save_login is not supported for antigravity",
        ),
        (
            'spruce = { sandbox = "nono", save_login = true }',
            "save_login is not supported for claude",
        ),
        ('sprcue = "nono"', "spore_sandbox.profiles.sprcue: "),
    ],
)
def test_sync_refuses_what_nono_cannot_confine(
    fleet: Path, capsys: pytest.CaptureFixture[str], worker: str, reason: str
) -> None:
    config = fleet / "config/slimemold/config.toml"
    config.write_text('launcher_file = "launcher.toml"\n' + config.read_text())
    config.with_name("launcher.toml").write_text(
        '[spore_sandbox]\nroot = "/checkouts"\n'
        '[spore_sandbox.nono]\nprogram = "/opt/example/bin/nono"\n'
        f"[spore_sandbox.profiles]\n{worker}\n"
    )
    assert cli.main(["sync", "--config", str(config)]) == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize(
    ("secrets", "code", "message"),
    [
        (["TOKEN", "SEARCH"], 0, ""),
        (["TOKEN", "OTHER"], 1, "spruce.secrets: not listed under [claude]: OTHER"),
        (["SEARCH"], 1, "spruce.secrets: [claude] requires TOKEN"),
    ],
    ids=["fits", "of another harness", "without a required one"],
)
def test_sync_checks_the_secrets_of_a_worker_against_its_harness(
    fleet: Path, capsys: pytest.CaptureFixture[str], secrets: list[str], code: int, message: str
) -> None:
    config = fleet / "config/slimemold/config.toml"
    config.write_text('launcher_file = "launcher.toml"\n' + config.read_text())
    config.with_name("launcher.toml").write_text(
        '[claude]\nhome = "/claude"\n'
        'required_secrets = ["TOKEN"]\noptional_secrets = ["SEARCH"]\n'
        '[pi]\nhome = "/pi"\noptional_secrets = ["OTHER"]\n'
        '[spore_sandbox]\nroot = "/checkouts"\n'
        '[spore_sandbox.nono]\nprogram = "/opt/example/bin/nono"\n'
        f'[spore_sandbox.profiles]\nspruce = {{ sandbox = "nono", secrets = {secrets} }}\n'
    )
    assert cli.main(["sync", "--config", str(config)]) == code
    assert message in capsys.readouterr().err


def test_sync_asks_for_the_profiles_that_nono_confines(
    fleet: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet / "config/slimemold/config.toml"
    config.write_text('launcher_file = "launcher.toml"\n' + config.read_text())
    config.with_name("launcher.toml").write_text(
        '[spore_sandbox]\nroot = "/checkouts"\n'
        '[spore_sandbox.nono]\nprogram = "/opt/example/bin/nono"\n'
        '[spore_sandbox.profiles]\nspruce = "nono"\n'
    )
    settings = load_settings(config, account_home=fleet)
    (settings.agents_dir / "spores/profiles.toml").unlink()
    with pytest.raises(ValueError, match="nono needs the profiles in"):
        spore_levels.validate(settings, fleet)


@pytest.mark.parametrize(
    ("root", "code", "message"),
    [("/checkouts", 0, ""), ("/" + "/".join(["segment"] * 22), 1, "spore_sandbox.root")],
    ids=["fits", "too long for claude"],
)
def test_sync_checks_the_checkout_root_for_nono(
    fleet: Path, capsys: pytest.CaptureFixture[str], root: str, code: int, message: str
) -> None:
    config = fleet / "config/slimemold/config.toml"
    config.write_text('launcher_file = "launcher.toml"\n' + config.read_text())
    config.with_name("launcher.toml").write_text(
        f'[spore_sandbox]\nroot = "{root}"\n'
        '[spore_sandbox.nono]\nprogram = "/opt/example/bin/nono"\n'
        '[spore_sandbox.profiles]\nspruce = "nono"\ncedar = "nono"\noak = "nono"\n'
    )
    assert cli.main(["sync", "--config", str(config)]) == code
    assert message in capsys.readouterr().err


def test_sync_accepts_session_dir_for_claude_and_pi_and_refuses_long_claude_root(
    fleet: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet / "config/slimemold/config.toml"
    config.write_text('launcher_file = "launcher.toml"\n' + config.read_text())
    launcher = config.with_name("launcher.toml")
    launcher.write_text(
        "[spore_sandbox]\n"
        'root = "/checkouts"\n'
        "[spore_sandbox.profiles]\n"
        'spruce = ["/bin/example", "--workdir", "{workdir}", "--allow", "{session_dir}"]\n'
        'cedar = ["/bin/example", "--workdir", "{workdir}", "--allow", "{session_dir}"]\n'
    )
    assert cli.main(["sync", "--config", str(config)]) == 0
    capsys.readouterr()

    long_root = "/" + "/".join(["segment"] * 22)
    launcher.write_text(
        "[spore_sandbox]\n"
        f'root = "{long_root}"\n'
        "[spore_sandbox.profiles]\n"
        'spruce = ["/bin/example", "--workdir", "{workdir}", "--allow", "{session_dir}"]\n'
    )
    assert cli.main(["sync", "--config", str(config)]) == 1
    assert "spore_sandbox.root" in capsys.readouterr().err


def using_up(name: str, used: float, reset: int) -> Standing:
    return replace(figure(name, 100 - used, reset=reset), used=used, use_up=True)


@pytest.mark.parametrize("priority", ["normal", "high"])
def test_a_subscription_being_used_up_goes_before_more_room_and_the_last_choice(
    priority: str,
) -> None:
    selected = pick(
        figure("google", 40),
        using_up("openai", 95, NOW + 3 * 3600),
        previous="google",
        priority=priority,
    )
    assert selected == Choice("oak", "openai", "resets in 3 h, 5% left")


def test_an_old_figure_keeps_the_first_place_and_names_its_age() -> None:
    old = replace(
        using_up("openai", 95, NOW + 3 * 3600), known=False, room=None, fetched_at=NOW - 80 * 60
    )
    assert pick(figure("google", 40), old).reason == "resets in 3 h, 5% left 80 min ago"


def test_the_rest_is_kept_from_high_priority_too() -> None:
    settings = pace_config.parse_settings(PACE + "[use_up]\nhours = 6\nleave = 1\n")
    at_rest = replace(
        figure("openai", 1, level="stop", reset=NOW + 7200), used=99, kept_until=NOW + 7200
    )

    def chosen(profiles: dict[str, str]) -> Choice:
        return spore_levels.choose(
            profiles,
            {"openai": at_rest, "google": figure("google", -20, level="stop")},
            {},
            previous=None,
            priority="high",
            now=NOW,
            settings=settings,
        )

    assert chosen({"openai": "oak", "google": "maple"}).subscription == "google"
    with pytest.raises(spore_levels.Deferred, match=r"openai: 1% kept until the reset in 2 h"):
        chosen({"openai": "oak"})


def test_a_refusal_names_the_start_of_using_up() -> None:
    slow = replace(figure("openai", 6, level="slow", reset=NOW + 7 * 3600), opens_at=NOW + 1800)
    with pytest.raises(spore_levels.Deferred, match="Try again at 2026-08-01 04:30 UTC"):
        pick(slow, figure("google", -20, level="stop"), figure("anthropic", -20, level="stop"))


def test_a_refusal_names_the_reset_that_frees_the_rest() -> None:
    at_rest = replace(
        figure("openai", 1, level="stop", reset=NOW + 1800), used=99, kept_until=NOW + 1800
    )
    with pytest.raises(spore_levels.Deferred, match="Try again at 2026-08-01 04:30 UTC"):
        pick(at_rest, figure("google", -20, level="stop"), figure("anthropic", -20, level="stop"))


def test_the_earlier_reset_goes_first_when_two_are_being_used_up() -> None:
    selected = pick(using_up("google", 60, NOW + 3 * 3600), using_up("openai", 97.5, NOW + 40 * 60))
    assert selected == Choice("oak", "openai", "resets in 40 min, 2.5% left")


def test_a_full_short_window_holds_a_subscription_being_used_up() -> None:
    full = replace(using_up("openai", 95, NOW + 3 * 3600), full_until=NOW + 60)
    assert pick(figure("google", 1), full).profile == "maple"


TWO = (
    PACE
    + "reserve = 5\n"
    + '[subscriptions.google]\nprovider = "antigravity"\naccount = "red"\nweekly = "week"\n'
    "reserve = 5\n"
)


def at_reserve(name: str, until: int, *, level: str = "ok") -> Standing:
    return replace(
        figure(name, 30, level=level, reset=until), used=95, kept_until=until, reserve_until=until
    )


def choose_reserve(
    standings: dict[str, Standing], settings: pace_config.Settings, priority: str
) -> Choice:
    return spore_levels.choose(
        {"openai": "oak", "google": "maple"},
        standings,
        {},
        previous=None,
        priority=priority,
        now=NOW,
        settings=settings,
    )


def test_high_priority_skips_a_subscription_at_its_reserve() -> None:
    standings = {
        "openai": at_reserve("openai", NOW + 7200),
        "google": figure("google", -20, level="stop"),
    }
    assert choose_reserve(standings, pace_config.parse_settings(TWO), "high") == Choice(
        "maple", "google", "high priority, most room (-20.0 points)"
    )


@pytest.mark.parametrize("priority", ["normal", "high"])
def test_all_at_their_reserve_refuse_and_name_the_reserve_and_the_time(priority: str) -> None:
    standings = {
        "openai": at_reserve("openai", NOW + 7200),
        "google": at_reserve("google", NOW + 30 * 3600),
    }
    with pytest.raises(
        spore_levels.Deferred,
        match=r"until at least 2026-08-01 06:00 UTC\. openai: 5% reserve kept until the reset"
        " in 2 h\\. google: 5% reserve kept until the reset in 30 h",
    ):
        choose_reserve(standings, pace_config.parse_settings(TWO), priority)


@pytest.mark.parametrize(
    ("reserve_until", "note"),
    [
        pytest.param(NOW + 30 * 3600, "5% reserve kept until the reset in 30 h", id="reserve"),
        pytest.param(NOW + 7200, "1% kept until the reset in 30 h", id="rest"),
    ],
)
def test_a_refusal_names_the_hold_that_lasts_longest(reserve_until: int, note: str) -> None:
    settings = pace_config.parse_settings(TWO + "[use_up]\nhours = 6\nleave = 1\n")
    standings = {
        "openai": replace(at_reserve("openai", NOW + 30 * 3600), reserve_until=reserve_until),
        "google": at_reserve("google", NOW + 30 * 3600),
    }
    with pytest.raises(spore_levels.Deferred, match=f"openai: {note}"):
        choose_reserve(standings, settings, "high")


def test_a_refusal_names_the_reset_that_frees_the_reserve() -> None:
    standings = {
        "openai": at_reserve("openai", NOW + 1800, level="stop"),
        "google": figure("google", -20, level="stop"),
    }
    with pytest.raises(spore_levels.Deferred, match="Try again at 2026-08-01 04:30 UTC"):
        choose_reserve(standings, pace_config.parse_settings(TWO), "normal")


def test_dispatch_skips_a_subscription_at_its_reserve(
    fleet: Path, figures: dict[str, Standing], capsys: pytest.CaptureFixture[str]
) -> None:
    (fleet / "config/slimemold/pace.toml").write_text(PACE + "reserve = 5\n")
    figures["openai"] = at_reserve("openai", NOW + 7200)
    figures["google"] = figure("google", -20, level="stop")
    figures["anthropic"] = figure("anthropic", -30, level="stop")
    assert dispatch(fleet, "one", "--level", "mid", "--priority", "high") == 0
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["profile"], receipt["subscription"]) == ("maple", "google")
