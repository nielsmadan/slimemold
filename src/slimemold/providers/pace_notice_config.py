from collections.abc import Mapping
from dataclasses import dataclass

from slimemold.runtime.layout import valid_name

DEFAULT_TEXT = {
    "slow": "Work on normal or high priority tasks, or assist others.",
    "stop": "Work on high priority tasks only and pass assistance to others when possible.",
    "ok": "Resume work at any priority.",
}


@dataclass(frozen=True)
class Settings:
    text: Mapping[str, str]
    exempt: frozenset[str]
    skip_at_stop: frozenset[str]


class ConfigError(ValueError):
    pass


def names(value: object, key: str) -> frozenset[str]:
    if not isinstance(value, list) or not all(isinstance(s, str) and valid_name(s) for s in value):
        raise ConfigError(f"pace.toml [notices].{key} must list agent names")
    return frozenset(value)


def parse_notices(table: object) -> Settings:
    if not isinstance(table, dict):
        raise ConfigError("pace.toml notices must be a table")
    if unknown := table.keys() - {*DEFAULT_TEXT, "exempt", "skip_at_stop"}:
        raise ConfigError(f"pace.toml [notices] has unknown keys: {', '.join(sorted(unknown))}")
    text = {}
    for level, default in DEFAULT_TEXT.items():
        value = table.get(level, default)
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise ConfigError(f"pace.toml [notices].{level} must be nonempty text")
        text[level] = value.strip()
    return Settings(
        text,
        names(table.get("exempt", []), "exempt"),
        names(table.get("skip_at_stop", []), "skip_at_stop"),
    )
