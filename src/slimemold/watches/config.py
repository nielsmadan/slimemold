import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from slimemold.runtime.files import read_file
from slimemold.runtime.layout import valid_name

CONFIG = "watches.toml"
MAX_CONFIG_BYTES = 64 * 1024

MIN_INTERVAL_FLOOR = 10
MAX_INTERVAL_CEILING = 7 * 86400
DEFAULT_MIN_INTERVAL = 60
DEFAULT_MAX_INTERVAL = 86400
DEFAULT_INTERVAL = 300

MIN_TTL_SECONDS = 60
MAX_TTL_CEILING = 30 * 86400
DEFAULT_MAX_TTL = 7 * 86400

MIN_CHECK_TIMEOUT = 1
MAX_CHECK_TIMEOUT = 60
DEFAULT_CHECK_TIMEOUT = 15

MIN_TICK_BUDGET = 1
MAX_TICK_BUDGET = 120
DEFAULT_TICK_BUDGET = 30

MIN_CHECKS_PER_TICK = 1
MAX_CHECKS_PER_TICK = 100
DEFAULT_MAX_CHECKS_PER_TICK = 10

MIN_DELIVERIES_PER_TICK = 1
MAX_DELIVERIES_PER_TICK = 100
DEFAULT_MAX_DELIVERIES_PER_TICK = 10

MIN_ACTIVE_WATCHES = 1
MAX_ACTIVE_WATCHES_CEILING = 512
DEFAULT_MAX_ACTIVE_WATCHES = 64
DEFAULT_MAX_ACTIVE_PER_OWNER = 16

MIN_HISTORY_ENTRIES = 1
MAX_HISTORY_ENTRIES_CEILING = 4096
DEFAULT_MAX_HISTORY_ENTRIES = 256

MIN_CONSECUTIVE_ERRORS = 1
MAX_CONSECUTIVE_ERRORS_CEILING = 50
DEFAULT_MAX_CONSECUTIVE_ERRORS = 5

MIN_DELIVERY_ATTEMPTS = 1
MAX_DELIVERY_ATTEMPTS_CEILING = 20
DEFAULT_MAX_DELIVERY_ATTEMPTS = 5

MIN_RETRY_DELAY = 10
MAX_RETRY_DELAY = 86400
DEFAULT_RETRY_DELAY = 300

OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
REPO_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+~-]{0,127}")
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")

TOP_KEYS = frozenset(
    {
        "enabled",
        "min_interval_seconds",
        "max_interval_seconds",
        "default_interval_seconds",
        "max_ttl_seconds",
        "check_timeout_seconds",
        "tick_budget_seconds",
        "max_checks_per_tick",
        "max_deliveries_per_tick",
        "max_active_watches",
        "max_active_per_owner",
        "max_history_entries",
        "max_consecutive_errors",
        "max_delivery_attempts",
        "retry_delay_seconds",
        "allowed_repos",
        "version_sources",
    }
)
VERSION_SOURCE_KEYS = frozenset({"command", "prefix"})


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class VersionSource:
    name: str
    command: tuple[str, ...]
    prefix: str | None = None


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    min_interval_seconds: int = DEFAULT_MIN_INTERVAL
    max_interval_seconds: int = DEFAULT_MAX_INTERVAL
    default_interval_seconds: int = DEFAULT_INTERVAL
    max_ttl_seconds: int = DEFAULT_MAX_TTL
    check_timeout_seconds: int = DEFAULT_CHECK_TIMEOUT
    tick_budget_seconds: int = DEFAULT_TICK_BUDGET
    max_checks_per_tick: int = DEFAULT_MAX_CHECKS_PER_TICK
    max_deliveries_per_tick: int = DEFAULT_MAX_DELIVERIES_PER_TICK
    max_active_watches: int = DEFAULT_MAX_ACTIVE_WATCHES
    max_active_per_owner: int = DEFAULT_MAX_ACTIVE_PER_OWNER
    max_history_entries: int = DEFAULT_MAX_HISTORY_ENTRIES
    max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS
    max_delivery_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS
    retry_delay_seconds: int = DEFAULT_RETRY_DELAY
    allowed_repos: frozenset[str] = frozenset()
    version_sources: Mapping[str, VersionSource] = field(default_factory=dict)


def validate_repo_slug(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("repository must be a string in owner/name form")
    owner, sep, name = value.partition("/")
    if (
        not sep
        or "/" in name
        or OWNER_RE.fullmatch(owner) is None
        or REPO_NAME_RE.fullmatch(name) is None
        or name in (".", "..")
        or ".." in name
    ):
        raise ValueError(f"invalid GitHub repository slug: {value!r}")
    return value


def validate_pr_number(value: object) -> int:
    if type(value) is not int or value < 1 or value > 2**31 - 1:
        raise ValueError("pull request number must be a positive integer")
    return value


def validate_release_tag(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("release tag must be a string")
    if TAG_RE.fullmatch(value) is None or ".." in value or value.endswith(("/", ".")):
        raise ValueError(f"invalid release tag: {value!r}")
    return value


def validate_version_value(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("version must be a string")
    if VERSION_RE.fullmatch(value) is None:
        raise ValueError(f"invalid version string: {value!r}")
    return value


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


def _parse_command(raw: object, key: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{key} must be a non-empty list of strings")
    if not all(isinstance(item, str) for item in raw):
        raise ConfigError(f"{key} entries must be strings")
    program = raw[0]
    if not program or program != program.strip() or "\0" in program or not program.isprintable():
        raise ConfigError(f"{key}[0] must be an absolute executable path")
    program_path = Path(program)
    if not program_path.is_absolute() or ".." in program_path.parts:
        raise ConfigError(f"{key}[0] must be an absolute path without '..'")
    args: list[str] = [os.path.normpath(program)]
    for item in raw[1:]:
        if "\0" in item or not item.isprintable():
            raise ConfigError(f"{key} arguments must be printable strings without NUL")
        args.append(item)
    return tuple(args)


def _parse_allowed_repos(raw: object) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        raise ConfigError("allowed_repos must be a list of owner/name slugs")
    try:
        validated = [validate_repo_slug(item).lower() for item in raw]
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"allowed_repos: {exc}") from exc
    if len(set(validated)) != len(validated):
        raise ConfigError("allowed_repos must not contain duplicate repositories")
    return frozenset(validated)


def _parse_version_sources(raw: object) -> dict[str, VersionSource]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("version_sources must be a table")
    sources: dict[str, VersionSource] = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not valid_name(name):
            raise ConfigError(f"version_sources.{name!r}: invalid source name")
        if not isinstance(entry, dict):
            raise ConfigError(f"version_sources.{name} must be a table")
        if unknown := entry.keys() - VERSION_SOURCE_KEYS:
            raise ConfigError(
                f"unknown keys in [version_sources.{name}]: {', '.join(sorted(unknown))}"
            )
        if "command" not in entry:
            raise ConfigError(f"version_sources.{name} requires command")
        command = _parse_command(entry["command"], f"version_sources.{name}.command")
        prefix: str | None = None
        if "prefix" in entry:
            raw_prefix = entry["prefix"]
            if (
                not isinstance(raw_prefix, str)
                or not raw_prefix
                or "\0" in raw_prefix
                or "\n" in raw_prefix
                or "\r" in raw_prefix
                or not raw_prefix.isprintable()
            ):
                raise ConfigError(
                    f"version_sources.{name}.prefix must be a non-empty single-line printable string"
                )
            prefix = raw_prefix
        sources[name] = VersionSource(name=name, command=command, prefix=prefix)
    return sources


def parse_settings(text: str) -> Settings:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML: {exc}") from exc
    if unknown := data.keys() - TOP_KEYS:
        raise ConfigError(f"unknown keys in watches config: {', '.join(sorted(unknown))}")
    enabled = _parse_bool(data.get("enabled"), "enabled", True)
    min_interval = _parse_bounded_int(
        data.get("min_interval_seconds"),
        "min_interval_seconds",
        DEFAULT_MIN_INTERVAL,
        MIN_INTERVAL_FLOOR,
        MAX_INTERVAL_CEILING,
    )
    max_interval = _parse_bounded_int(
        data.get("max_interval_seconds"),
        "max_interval_seconds",
        max(DEFAULT_MAX_INTERVAL, min_interval),
        min_interval,
        MAX_INTERVAL_CEILING,
    )
    default_interval = _parse_bounded_int(
        data.get("default_interval_seconds"),
        "default_interval_seconds",
        min(max(DEFAULT_INTERVAL, min_interval), max_interval),
        min_interval,
        max_interval,
    )
    max_ttl = _parse_bounded_int(
        data.get("max_ttl_seconds"),
        "max_ttl_seconds",
        DEFAULT_MAX_TTL,
        MIN_TTL_SECONDS,
        MAX_TTL_CEILING,
    )
    check_timeout = _parse_bounded_int(
        data.get("check_timeout_seconds"),
        "check_timeout_seconds",
        DEFAULT_CHECK_TIMEOUT,
        MIN_CHECK_TIMEOUT,
        MAX_CHECK_TIMEOUT,
    )
    tick_budget = _parse_bounded_int(
        data.get("tick_budget_seconds"),
        "tick_budget_seconds",
        DEFAULT_TICK_BUDGET,
        MIN_TICK_BUDGET,
        MAX_TICK_BUDGET,
    )
    max_checks = _parse_bounded_int(
        data.get("max_checks_per_tick"),
        "max_checks_per_tick",
        DEFAULT_MAX_CHECKS_PER_TICK,
        MIN_CHECKS_PER_TICK,
        MAX_CHECKS_PER_TICK,
    )
    max_deliveries = _parse_bounded_int(
        data.get("max_deliveries_per_tick"),
        "max_deliveries_per_tick",
        DEFAULT_MAX_DELIVERIES_PER_TICK,
        MIN_DELIVERIES_PER_TICK,
        MAX_DELIVERIES_PER_TICK,
    )
    max_active = _parse_bounded_int(
        data.get("max_active_watches"),
        "max_active_watches",
        DEFAULT_MAX_ACTIVE_WATCHES,
        MIN_ACTIVE_WATCHES,
        MAX_ACTIVE_WATCHES_CEILING,
    )
    max_per_owner = _parse_bounded_int(
        data.get("max_active_per_owner"),
        "max_active_per_owner",
        min(DEFAULT_MAX_ACTIVE_PER_OWNER, max_active),
        1,
        max_active,
    )
    max_history = _parse_bounded_int(
        data.get("max_history_entries"),
        "max_history_entries",
        DEFAULT_MAX_HISTORY_ENTRIES,
        MIN_HISTORY_ENTRIES,
        MAX_HISTORY_ENTRIES_CEILING,
    )
    max_errors = _parse_bounded_int(
        data.get("max_consecutive_errors"),
        "max_consecutive_errors",
        DEFAULT_MAX_CONSECUTIVE_ERRORS,
        MIN_CONSECUTIVE_ERRORS,
        MAX_CONSECUTIVE_ERRORS_CEILING,
    )
    max_delivery_attempts = _parse_bounded_int(
        data.get("max_delivery_attempts"),
        "max_delivery_attempts",
        DEFAULT_MAX_DELIVERY_ATTEMPTS,
        MIN_DELIVERY_ATTEMPTS,
        MAX_DELIVERY_ATTEMPTS_CEILING,
    )
    retry_delay = _parse_bounded_int(
        data.get("retry_delay_seconds"),
        "retry_delay_seconds",
        DEFAULT_RETRY_DELAY,
        MIN_RETRY_DELAY,
        MAX_RETRY_DELAY,
    )
    allowed_repos = _parse_allowed_repos(data.get("allowed_repos"))
    return Settings(
        enabled=enabled,
        min_interval_seconds=min_interval,
        max_interval_seconds=max_interval,
        default_interval_seconds=default_interval,
        max_ttl_seconds=max_ttl,
        check_timeout_seconds=check_timeout,
        tick_budget_seconds=tick_budget,
        max_checks_per_tick=max_checks,
        max_deliveries_per_tick=max_deliveries,
        max_active_watches=max_active,
        max_active_per_owner=max_per_owner,
        max_history_entries=max_history,
        max_consecutive_errors=max_errors,
        max_delivery_attempts=max_delivery_attempts,
        retry_delay_seconds=retry_delay,
        allowed_repos=allowed_repos,
        version_sources=_parse_version_sources(data.get("version_sources")),
    )


def load_settings(path: Path) -> Settings | None:
    try:
        raw = read_file(path, MAX_CONFIG_BYTES, follow=False)
    except (OSError, ValueError) as exc:
        raise ConfigError(str(exc)) from exc
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError("watches config must be valid UTF-8") from exc
    return parse_settings(text)
