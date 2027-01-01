from datetime import time
from pathlib import Path

import pytest

from slimemold.diagnostics.usage_config import ConfigError, load_settings, parse_settings


def test_parse_minimal_settings() -> None:
    settings = parse_settings('at = "06:15"\n[roots]\nclaude = "/synthetic/claude/projects"\n')
    assert settings.at == time(6, 15)
    assert settings.recheck_at is None
    assert settings.zone == "UTC"
    assert settings.paused is False
    assert settings.timeout_seconds == 300
    assert settings.max_output_bytes == 256 * 1024 * 1024
    assert settings.ringleader == "rl"
    assert settings.roots == {"claude": (Path("/synthetic/claude/projects"),)}
    assert settings.harnesses == ("claude",)
    assert settings.agent_groups == {}


def test_parse_full_settings_with_multiple_roots_and_tilde(tmp_path: Path) -> None:
    text = """
at = "00:30"
recheck_at = "08:30"
zone = "Europe/Berlin"
paused = true
timeout_seconds = 120
max_output_bytes = 67108864
ringleader = "~/tools/rl"

[roots]
claude = "~/stores/claude/projects"
codex = ["/synthetic/codex-a", "/synthetic/codex-b", "/synthetic/codex-a"]
pi = "/synthetic/pi/sessions"
antigravity = "/synthetic/antigravity"
"""
    settings = parse_settings(text, account_home=tmp_path)
    assert settings.at == time(0, 30)
    assert settings.recheck_at == time(8, 30)
    assert settings.zone == "Europe/Berlin"
    assert settings.paused is True
    assert settings.timeout_seconds == 120
    assert settings.max_output_bytes == 67108864
    assert settings.ringleader == str(tmp_path / "tools/rl")
    assert settings.harnesses == ("antigravity", "claude", "codex", "pi")
    assert settings.roots["claude"] == (tmp_path / "stores/claude/projects",)
    assert settings.roots["codex"] == (Path("/synthetic/codex-a"), Path("/synthetic/codex-b"))


@pytest.mark.parametrize(
    "text",
    [
        "not valid toml =",
        'zone = "UTC"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "25:00"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "6:00"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nrecheck_at = "25:00"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nrecheck_at = "8:30"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nrecheck_at = 830\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nrecheck_at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nrecheck_at = "05:59"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nzone = "UTC"\n',
        'at = "06:00"\nunknown = 1\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nzone = "Not/A_Zone"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\npaused = "yes"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\ntimeout_seconds = 0\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\ntimeout_seconds = true\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nmax_output_bytes = 100\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nringleader = "relative/rl"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nringleader = ".."\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nringleader = " rl "\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\nringleader = "~other/rl"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\n[roots]\n',
        'at = "06:00"\n[roots]\ndroid = "/synthetic/droid"\n',
        'at = "06:00"\n[roots]\nclaude = "relative/path"\n',
        'at = "06:00"\n[roots]\nclaude = "~other/claude"\n',
        'at = "06:00"\n[roots]\nclaude = " /synthetic/claude "\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/../escape"\n',
        'at = "06:00"\n[roots]\nclaude = ["/synthetic/claude", "relative"]\n',
        'at = "06:00"\n[roots]\nclaude = [""]\n',
        'at = "06:00"\nagent_groups = "ops"\n[roots]\nclaude = "/synthetic/claude"\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nBad_Name = "ops"\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\n"ops desk" = "group"\n',
        (
            'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n'
            '[agent_groups]\n"spore-00000000000000000000000000000000" = "ops"\n'
        ),
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = 7\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = true\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = ""\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = " ops"\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = "ops "\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = "ops\\n"\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = "\\u007f"\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = "spore"\n',
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\nalpha-lead = "Spore"\n',
        (
            'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n'
            '[agent_groups]\nalpha-lead = "spore-00000000000000000000000000000000"\n'
        ),
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n'
        '[agent_groups]\nalpha-lead = "' + "a" * 65 + '"\n',
    ],
)
def test_parse_invalid_settings_rejected(text: str) -> None:
    with pytest.raises(ConfigError):
        parse_settings(text)


def test_parse_recheck_at_error_messages() -> None:
    with pytest.raises(ConfigError, match="recheck_at must be HH:MM"):
        parse_settings('at = "00:30"\nrecheck_at = "8:30"\n[roots]\nclaude = "/synthetic/c"\n')
    with pytest.raises(ConfigError, match="recheck_at must be later than at"):
        parse_settings('at = "08:30"\nrecheck_at = "08:30"\n[roots]\nclaude = "/synthetic/c"\n')
    with pytest.raises(ConfigError, match="recheck_at must be later than at"):
        parse_settings('at = "08:30"\nrecheck_at = "00:30"\n[roots]\nclaude = "/synthetic/c"\n')


def test_parse_agent_groups_table() -> None:
    text = (
        'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n'
        '[agent_groups]\ngamma-lead = "ops desk"\ndelta-keeper = "keepers"\n'
    )
    settings = parse_settings(text)
    assert settings.agent_groups == {"gamma-lead": "ops desk", "delta-keeper": "keepers"}


def test_parse_empty_agent_groups_table_is_empty() -> None:
    text = 'at = "06:00"\n[roots]\nclaude = "/synthetic/claude"\n[agent_groups]\n'
    assert parse_settings(text).agent_groups == {}


def test_parse_agent_groups_error_messages() -> None:
    head = 'at = "06:00"\n'
    roots = '[roots]\nclaude = "/synthetic/claude"\n'
    with pytest.raises(ConfigError, match="agent_groups must be a table"):
        parse_settings(head + 'agent_groups = "ops"\n' + roots)
    with pytest.raises(ConfigError, match="agent_groups keys must be agent names"):
        parse_settings(head + roots + '[agent_groups]\nBad_Name = "ops"\n')
    with pytest.raises(ConfigError, match="agent_groups values must be printable group labels"):
        parse_settings(head + roots + '[agent_groups]\nalpha-lead = "spore"\n')


def test_missing_homes_add_no_sources(tmp_path: Path) -> None:
    settings = parse_settings(
        'at = "06:00"\n[roots]\npi = "/synthetic/pi"\n',
        homes={"codex": tmp_path / "codex"},
    )
    assert settings.roots == {"codex": (tmp_path / "codex",), "pi": (Path("/synthetic/pi"),)}


def test_unusable_explicit_root_does_not_fall_back_to_home(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"roots\.pi"):
        parse_settings('at = "06:00"\n[roots]\npi = false\n', homes={"pi": tmp_path})


def test_excluding_every_available_home_requires_another_root(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="requires"):
        parse_settings('at = "06:00"\n[roots]\npi = []\n', homes={"pi": tmp_path})


def test_missing_usage_stays_disabled_with_homes(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "usage.toml", homes={"pi": tmp_path}) is None


def test_load_missing_returns_none(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "usage.toml") is None


def test_missing_config_never_supplies_a_root_from_process_home(tmp_path: Path) -> None:
    usage = tmp_path / "usage.toml"
    usage.write_text('at = "06:00"\n')
    with pytest.raises(ConfigError, match="requires"):
        load_settings(usage)


def test_partial_roots_reject_invalid_sibling_config(tmp_path: Path) -> None:
    usage = tmp_path / "usage.toml"
    usage.write_text('at = "06:00"\n[roots]\npi = "/synthetic/pi"\n')
    config = tmp_path / "config.toml"
    config.write_text('unexpected = 1\n[homes]\ncodex = "codex"\n')
    with pytest.raises(ConfigError) as error:
        load_settings(usage)
    assert str(error.value) == f"{config}: unknown settings: unexpected"


def test_explicit_exclusions_count_as_overrides_with_invalid_sibling(tmp_path: Path) -> None:
    usage = tmp_path / "usage.toml"
    usage.write_text(
        'at = "06:00"\n[roots]\npi = "/synthetic/pi"\nclaude = []\ncodex = []\nantigravity = []\n'
    )
    (tmp_path / "config.toml").write_text("invalid = [")
    settings = load_settings(usage)
    assert settings is not None
    assert settings.roots == {"pi": (Path("/synthetic/pi"),)}
    assert settings.harnesses == ("pi",)


def test_partial_roots_work_without_sibling_config(tmp_path: Path) -> None:
    usage = tmp_path / "usage.toml"
    usage.write_text('at = "06:00"\n[roots]\npi = "/synthetic/pi"\n')
    settings = load_settings(usage)
    assert settings is not None
    assert settings.roots == {"pi": (Path("/synthetic/pi"),)}


def test_load_follows_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.toml"
    target.write_text('at = "01:00"\n[roots]\npi = "/synthetic/pi"\n', encoding="utf-8")
    link = tmp_path / "usage.toml"
    link.symlink_to(target)
    loaded = load_settings(link)
    assert loaded is not None
    assert loaded.roots == {"pi": (Path("/synthetic/pi"),)}


def test_load_dangling_symlink_raises(tmp_path: Path) -> None:
    link = tmp_path / "usage.toml"
    link.symlink_to(tmp_path / "missing.toml")
    with pytest.raises(ConfigError):
        load_settings(link)
