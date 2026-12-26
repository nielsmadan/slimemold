import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.files import read_file

CONFIG = "standards.toml"
MAX_CONFIG_BYTES = 64 * 1024
DEFAULT_STALE_AFTER_DAYS = 8
MIN_STALE_AFTER_DAYS = 1
MAX_STALE_AFTER_DAYS = 3650
DEFAULT_TIMEOUT_SECONDS = 120
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 1800
KEYS = frozenset({"command", "stale_after_days", "timeout_seconds"})


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    command: tuple[str, ...]
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS


def _parse_bounded_int(raw: object, key: str, default: int, lo: int, hi: int) -> int:
    if raw is None:
        return default
    if type(raw) is not int or not (lo <= raw <= hi):
        raise ConfigError(f"{key} must be an integer between {lo} and {hi}")
    return raw


def _parse_command(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError("command must be a non-empty list of strings")
    if not all(isinstance(item, str) for item in raw):
        raise ConfigError("command entries must be strings")
    program = raw[0]
    if not program or program != program.strip() or "\0" in program or not program.isprintable():
        raise ConfigError("command[0] must be an absolute executable path")
    program_path = Path(program)
    if not program_path.is_absolute() or ".." in program_path.parts:
        raise ConfigError("command[0] must be an absolute path without '..'")
    args: list[str] = [os.path.normpath(program)]
    for item in raw[1:]:
        if "\0" in item or not item.isprintable():
            raise ConfigError("command arguments must be printable strings without NUL")
        args.append(item)
    return tuple(args)


def parse_settings(text: str) -> Settings:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML: {exc}") from exc
    if unknown := data.keys() - KEYS:
        raise ConfigError(f"unknown keys in standards config: {', '.join(sorted(unknown))}")
    if "command" not in data:
        raise ConfigError("standards config requires command")
    return Settings(
        command=_parse_command(data["command"]),
        stale_after_days=_parse_bounded_int(
            data.get("stale_after_days"),
            "stale_after_days",
            DEFAULT_STALE_AFTER_DAYS,
            MIN_STALE_AFTER_DAYS,
            MAX_STALE_AFTER_DAYS,
        ),
        timeout_seconds=_parse_bounded_int(
            data.get("timeout_seconds"),
            "timeout_seconds",
            DEFAULT_TIMEOUT_SECONDS,
            MIN_TIMEOUT_SECONDS,
            MAX_TIMEOUT_SECONDS,
        ),
    )


def load_settings(path: Path) -> Settings | None:
    try:
        raw = read_file(path, MAX_CONFIG_BYTES, follow=True)
    except (OSError, ValueError) as exc:
        raise ConfigError(str(exc)) from exc
    if raw is None:
        if path.is_symlink():
            raise ConfigError("standards config link leads to no file")
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError("standards config must be valid UTF-8") from exc
    return parse_settings(text)
