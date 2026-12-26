from pathlib import Path

import pytest

from slimemold.diagnostics.standards_config import (
    DEFAULT_STALE_AFTER_DAYS,
    DEFAULT_TIMEOUT_SECONDS,
    ConfigError,
    load_settings,
    parse_settings,
)


def test_parse_minimal_and_full_settings() -> None:
    minimal = parse_settings('command = ["/usr/local/bin/check-standards"]\n')
    assert minimal.command == ("/usr/local/bin/check-standards",)
    assert minimal.stale_after_days == DEFAULT_STALE_AFTER_DAYS
    assert minimal.timeout_seconds == DEFAULT_TIMEOUT_SECONDS

    full = parse_settings(
        'command = ["/usr/local/bin/check-standards", "--mode", "strict"]\n'
        "stale_after_days = 14\n"
        "timeout_seconds = 45\n"
    )
    assert full.command == ("/usr/local/bin/check-standards", "--mode", "strict")
    assert full.stale_after_days == 14
    assert full.timeout_seconds == 45


@pytest.mark.parametrize(
    "text",
    [
        "",
        "command = []\n",
        'command = "not-a-list"\n',
        "command = [123]\n",
        'command = ["relative/check"]\n',
        'command = ["/usr/local/../bin/check"]\n',
        'command = [" /usr/local/bin/check "]\n',
        'command = ["/usr/local/bin/check\\n"]\n',
        'command = ["/usr/local/bin/check", "bad\\x00arg"]\n',
        'command = ["/usr/local/bin/check", "line\\nbreak"]\n',
        'command = ["/usr/local/bin/check"]\nstale_after_days = 0\n',
        'command = ["/usr/local/bin/check"]\nstale_after_days = true\n',
        'command = ["/usr/local/bin/check"]\ntimeout_seconds = 0\n',
        'command = ["/usr/local/bin/check"]\ntimeout_seconds = 9999\n',
        'command = ["/usr/local/bin/check"]\nextra = 1\n',
        "not = [valid toml\n",
    ],
)
def test_parse_invalid_settings_rejected(text: str) -> None:
    with pytest.raises(ConfigError):
        parse_settings(text)


def test_load_settings_missing_valid_and_errors(tmp_path: Path) -> None:
    missing = tmp_path / "standards.toml"
    assert load_settings(missing) is None

    valid = tmp_path / "valid.toml"
    valid.write_text('command = ["/usr/local/bin/check-standards"]\n', encoding="utf-8")
    loaded = load_settings(valid)
    assert loaded is not None
    assert loaded.command == ("/usr/local/bin/check-standards",)

    dangling = tmp_path / "dangling.toml"
    dangling.symlink_to(tmp_path / "absent.toml")
    with pytest.raises(ConfigError, match="no file"):
        load_settings(dangling)

    bad_utf8 = tmp_path / "bad.toml"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError, match="UTF-8"):
        load_settings(bad_utf8)

    oversized = tmp_path / "big.toml"
    oversized.write_bytes(b"a" * (65 * 1024))
    with pytest.raises(ConfigError):
        load_settings(oversized)
