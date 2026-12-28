from pathlib import Path

import pytest

from slimemold.watches import config
from slimemold.watches.config import (
    ConfigError,
    load_settings,
    parse_settings,
    validate_pr_number,
    validate_release_tag,
    validate_repo_slug,
    validate_version_value,
)


def test_missing_config_returns_none(tmp_path: Path) -> None:
    assert load_settings(tmp_path / config.CONFIG) is None


def test_symlink_config_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "real.toml"
    target.write_text('allowed_repos = ["acme/widget"]\n', encoding="utf-8")
    link = tmp_path / config.CONFIG
    link.symlink_to(target)
    with pytest.raises(ConfigError):
        load_settings(link)


def test_parse_valid_full_config() -> None:
    settings = parse_settings(
        """
enabled = true
min_interval_seconds = 30
max_interval_seconds = 3600
default_interval_seconds = 120
max_ttl_seconds = 86400
check_timeout_seconds = 10
tick_budget_seconds = 45
max_checks_per_tick = 8
max_deliveries_per_tick = 6
max_active_watches = 32
max_active_per_owner = 8
max_history_entries = 128
max_consecutive_errors = 4
max_delivery_attempts = 6
retry_delay_seconds = 60
allowed_repos = ["Acme/Widget", "org/tool"]

[version_sources.demo]
command = ["/usr/bin/demo", "--version"]
prefix = "demo "
"""
    )
    assert settings.enabled is True
    assert settings.allowed_repos == frozenset({"acme/widget", "org/tool"})
    assert settings.version_sources["demo"].command == ("/usr/bin/demo", "--version")
    assert settings.version_sources["demo"].prefix == "demo "


@pytest.mark.parametrize(
    "toml_text",
    [
        "unknown_key = 1\n",
        'enabled = "yes"\n',
        "min_interval_seconds = true\n",
        "min_interval_seconds = 5\n",
        "min_interval_seconds = 100\nmax_interval_seconds = 60\n",
        "min_interval_seconds = 60\ndefault_interval_seconds = 30\n",
        "max_ttl_seconds = 10\n",
        "max_active_watches = 4\nmax_active_per_owner = 5\n",
        'allowed_repos = ["acme/widget", "ACME/WIDGET"]\n',
        'allowed_repos = ["-bad/repo"]\n',
        'allowed_repos = ["acme/widget"]\n[release_workflows]\n"other/repo" = "release.yml"\n',
        '[version_sources.demo]\ncommand = ["relative/bin", "--version"]\n',
        '[version_sources.demo]\ncommand = ["/opt/../bin/demo"]\n',
        '[version_sources.demo]\ncommand = ["/bin/demo"]\nprefix = "line1\\nline2"\n',
        '[version_sources.demo]\ncommand = ["/bin/demo"]\nextra = 1\n',
        '[version_sources."Bad Name"]\ncommand = ["/bin/demo"]\n',
        '[github]\ncommand = ["/bin/gh"]\n',
    ],
)
def test_invalid_configs_fail_closed(toml_text: str) -> None:
    with pytest.raises(ConfigError):
        parse_settings(toml_text)


@pytest.mark.parametrize(
    "bad_repo",
    ["", "noslash", "a/b/c", "-owner/repo", "owner/-repo", "owner/..", "owner/a..b", "o w/r"],
)
def test_validate_repo_slug_rejects_bad_inputs(bad_repo: str) -> None:
    with pytest.raises(ValueError):
        validate_repo_slug(bad_repo)


@pytest.mark.parametrize("bad_pr", [0, -1, True, "42"])
def test_validate_pr_number_rejects_bad_inputs(bad_pr: object) -> None:
    with pytest.raises(ValueError):
        validate_pr_number(bad_pr)


@pytest.mark.parametrize("bad_tag", ["", "-v1.0", "v1..2", "v1.0/", "v1.0.", "v1 0", "v1\n0"])
def test_validate_release_tag_rejects_bad_inputs(bad_tag: str) -> None:
    with pytest.raises(ValueError):
        validate_release_tag(bad_tag)


@pytest.mark.parametrize("bad_ver", ["", "-1.0", "1.0 2", "1.0\n", "$(id)", "v1/2"])
def test_validate_version_value_rejects_bad_inputs(bad_ver: str) -> None:
    with pytest.raises(ValueError):
        validate_version_value(bad_ver)
