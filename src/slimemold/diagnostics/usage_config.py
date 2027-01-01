import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from slimemold.config import service_policy, sync
from slimemold.diagnostics.usage_attribution import usable_group
from slimemold.runtime.files import read_file
from slimemold.runtime.layout import valid_name
from slimemold.sessions.recorded_sessions import SPORE

CONFIG = "usage.toml"
MAX_CONFIG_BYTES = 64 * 1024
SESSION_PATHS = {
    "antigravity": ".gemini/antigravity-cli",
    "claude": "projects",
    "codex": ".",
    "pi": "sessions",
}
HARNESSES = frozenset(SESSION_PATHS)
DEFAULT_ZONE = "UTC"
DEFAULT_TIMEOUT_SECONDS = 300
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 1800
DEFAULT_MAX_OUTPUT_BYTES = 256 * 1024 * 1024
MIN_MAX_OUTPUT_BYTES = 1024 * 1024
MAX_MAX_OUTPUT_BYTES = 512 * 1024 * 1024
DEFAULT_RINGLEADER = "rl"
KEYS = frozenset(
    {
        "at",
        "recheck_at",
        "zone",
        "paused",
        "timeout_seconds",
        "max_output_bytes",
        "ringleader",
        "roots",
        "agent_groups",
    }
)
HHMM = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


@dataclass(frozen=True)
class Settings:
    at: time
    zone: str
    roots: Mapping[str, tuple[Path, ...]]
    recheck_at: time | None = None
    paused: bool = False
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    ringleader: str = DEFAULT_RINGLEADER
    agent_groups: Mapping[str, str] = field(default_factory=dict)

    @property
    def harnesses(self) -> tuple[str, ...]:
        return tuple(sorted(self.roots))


class ConfigError(ValueError):
    pass


def _parse_time(raw: object, key: str) -> time:
    if not isinstance(raw, str):
        raise ConfigError(f"{key} must be HH:MM")
    match = HHMM.fullmatch(raw)
    if match is None:
        raise ConfigError(f"{key} must be HH:MM")
    return time(int(match[1]), int(match[2]))


def _parse_recheck_at(raw: object, at: time) -> time | None:
    if raw is None:
        return None
    recheck_at = _parse_time(raw, "recheck_at")
    if recheck_at <= at:
        raise ConfigError("recheck_at must be later than at")
    return recheck_at


def _parse_zone(raw: object) -> str:
    if raw is None:
        return DEFAULT_ZONE
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw or raw != raw.strip():
        raise ConfigError("zone must be an IANA time zone name")
    try:
        ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ConfigError("unknown IANA time zone") from exc
    return raw


def _parse_bool(raw: object, key: str, default: bool) -> bool:
    if raw is None:
        return default
    if type(raw) is not bool:
        raise ConfigError(f"{key} must be a boolean")
    return raw


def _parse_bounded_int(raw: object, key: str, default: int, lo: int, hi: int) -> int:
    if raw is None:
        return default
    if type(raw) is not int or not (lo <= raw <= hi):
        raise ConfigError(f"{key} must be an integer between {lo} and {hi}")
    return raw


def _parse_ringleader(raw: object, home: Path | None) -> str:
    if raw is None:
        return DEFAULT_RINGLEADER
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or "\0" in raw
        or not raw.isprintable()
    ):
        raise ConfigError("ringleader must be a command name or absolute path")
    if "/" not in raw and not raw.startswith("~"):
        if raw in (".", ".."):
            raise ConfigError("ringleader must be a command name or absolute path")
        return raw
    if raw.startswith("~") and raw != "~" and not raw.startswith("~/"):
        raise ConfigError("ringleader path must use '~/' or an absolute path")
    expanded = service_policy.expand_account_home(raw, home)
    if not expanded.is_absolute() or ".." in expanded.parts:
        raise ConfigError("ringleader path must be absolute without '..'")
    return os.path.normpath(str(expanded))


def _parse_root(raw: object, home: Path | None) -> Path:
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or "\0" in raw
        or not raw.isprintable()
    ):
        raise ConfigError("root must be a non-empty path")
    if raw.startswith("~") and raw != "~" and not raw.startswith("~/"):
        raise ConfigError("root must use '~/' or an absolute path")
    expanded = service_policy.expand_account_home(raw, home)
    if not expanded.is_absolute() or ".." in expanded.parts:
        raise ConfigError("root must be an absolute path without '..'")
    return Path(os.path.normpath(str(expanded)))


def _load_homes(path: Path, account_home: Path | None) -> Mapping[str, Path]:
    try:
        return sync.load_settings(path, account_home=account_home).homes
    except FileNotFoundError as exc:
        if path.is_symlink():
            raise ConfigError(f"{path}: config link leads to no file") from exc
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _parse_roots(
    raw: object, home: Path | None, load_homes: Callable[[], Mapping[str, Path]]
) -> dict[str, tuple[Path, ...]]:
    if not isinstance(raw, dict):
        raise ConfigError("roots must be a table keyed by harness")
    if raw.keys() - HARNESSES:
        raise ConfigError("roots contains an unsupported harness")
    parsed: dict[str, tuple[Path, ...]] = {}
    for harness in sorted(raw):
        value = raw[harness]
        items: list[object]
        if isinstance(value, str):
            items = [value]
        elif isinstance(value, list) and value:
            items = value
        else:
            raise ConfigError(f"roots.{harness} must be a path or non-empty list of paths")
        roots = tuple(dict.fromkeys(_parse_root(item, home) for item in items))
        parsed[harness] = roots
    if parsed.keys() != HARNESSES:
        homes = load_homes()
        for harness, suffix in SESSION_PATHS.items():
            if harness in homes and harness not in parsed:
                parsed[harness] = (homes[harness] / suffix,)
    if not parsed:
        raise ConfigError("usage config requires [roots] or configured [homes]")
    return parsed


def _parse_agent_groups(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("agent_groups must be a table")
    parsed: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not valid_name(key) or SPORE.fullmatch(key) is not None:
            raise ConfigError("agent_groups keys must be agent names")
        if not isinstance(value, str) or not usable_group(value):
            raise ConfigError("agent_groups values must be printable group labels")
        parsed[key] = value
    return parsed


def parse_settings(
    text: str, *, account_home: Path | None = None, homes: Mapping[str, Path] | None = None
) -> Settings:
    return _parse_settings(text, account_home, lambda: homes or {})


def _parse_settings(
    text: str, account_home: Path | None, load_homes: Callable[[], Mapping[str, Path]]
) -> Settings:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError("invalid TOML in usage config") from exc
    if not isinstance(data, dict) or data.keys() - KEYS:
        raise ConfigError("unknown keys in usage config")
    if "at" not in data:
        raise ConfigError("usage config requires at")
    at = _parse_time(data["at"], "at")
    return Settings(
        at=at,
        recheck_at=_parse_recheck_at(data.get("recheck_at"), at),
        zone=_parse_zone(data.get("zone")),
        roots=_parse_roots(data.get("roots", {}), account_home, load_homes),
        paused=_parse_bool(data.get("paused"), "paused", False),
        timeout_seconds=_parse_bounded_int(
            data.get("timeout_seconds"),
            "timeout_seconds",
            DEFAULT_TIMEOUT_SECONDS,
            MIN_TIMEOUT_SECONDS,
            MAX_TIMEOUT_SECONDS,
        ),
        max_output_bytes=_parse_bounded_int(
            data.get("max_output_bytes"),
            "max_output_bytes",
            DEFAULT_MAX_OUTPUT_BYTES,
            MIN_MAX_OUTPUT_BYTES,
            MAX_MAX_OUTPUT_BYTES,
        ),
        ringleader=_parse_ringleader(data.get("ringleader"), account_home),
        agent_groups=_parse_agent_groups(data.get("agent_groups")),
    )


def load_settings(
    path: Path, *, account_home: Path | None = None, homes: Mapping[str, Path] | None = None
) -> Settings | None:
    try:
        raw = read_file(path, MAX_CONFIG_BYTES, follow=True)
    except (OSError, ValueError) as exc:
        raise ConfigError("usage config is unreadable") from exc
    if raw is None:
        if path.is_symlink():
            raise ConfigError("usage config link leads to no file")
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError("usage config is not valid UTF-8") from exc
    if homes is not None:
        return parse_settings(text, account_home=account_home, homes=homes)
    return _parse_settings(
        text, account_home, lambda: _load_homes(path.with_name("config.toml"), account_home)
    )
