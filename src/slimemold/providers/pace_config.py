import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from slimemold.providers.pace_notice_config import Settings as NoticeSettings
from slimemold.providers.pace_notice_config import parse_notices
from slimemold.providers.pace_placement import Move, parse_move
from slimemold.providers.provider_record import valid_provider
from slimemold.reviews import task_list
from slimemold.runtime.files import read_file
from slimemold.runtime.layout import daily_time, required_string

CONFIG = "pace.toml"
COMMAND = ("rl", "usage", "limits", "--json")
PERCENT = 100
DAY_HOURS = 24
WINDOW_DEFAULTS: Mapping[str, Mapping[str, str]] = {
    "claude": {"weekly": "seven_day"},
    "codex": {"weekly": "codex:*", "short": "codex:*"},
    "antigravity": {"weekly": "gemini-weekly", "short": "gemini-5h"},
    "opencode-go": {"weekly": "weekly", "monthly": "monthly", "short": "rolling"},
}


@dataclass(frozen=True)
class Subscription:
    provider: str
    account: str
    weekly: str | None = None
    slow: float = 0
    stop: float = -14
    short: str | None = None
    short_limit: float = 90
    monthly: str | None = None
    surplus: float | None = None
    surplus_end: float | None = None
    reserve: float | None = None


@dataclass(frozen=True)
class UseUp:
    hours: float
    leave: float


@dataclass(frozen=True)
class Settings:
    subscriptions: Mapping[str, Subscription]
    zone: ZoneInfo
    day_start: time = time(5)
    max_age_minutes: int = 60
    alert_after_minutes: int = 60
    command: tuple[str, ...] = COMMAND
    notices: NoticeSettings | None = None
    move: Move | None = None
    use_up: UseUp | None = None


def number(data: Mapping[str, object], key: str, default: float) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key}: expected a finite number")
    return float(value)


def subscription(name: str, data: object) -> Subscription:
    if (
        not valid_provider(name)
        or not isinstance(data, dict)
        or data.keys()
        - {
            "provider",
            "account",
            "weekly",
            "monthly",
            "slow",
            "stop",
            "short",
            "short_limit",
            "surplus",
            "surplus_end",
            "reserve",
        }
    ):
        raise ValueError("invalid subscription settings")
    provider = required_string(data, "provider")
    defaults = (
        WINDOW_DEFAULTS.get(provider, {})
        if not {"weekly", "monthly", "short"} & data.keys()
        else {}
    )
    weekly = required_string(data, "weekly") if "weekly" in data else defaults.get("weekly")
    monthly = required_string(data, "monthly") if "monthly" in data else defaults.get("monthly")
    if weekly is None and monthly is None:
        raise ValueError(f"{name}: expected weekly or monthly")
    short = required_string(data, "short") if "short" in data else defaults.get("short")
    slow, stop = number(data, "slow", 0), number(data, "stop", -14)
    limit = number(data, "short_limit", 90)
    if stop > slow:
        raise ValueError(f"{name}: stop must be at or below slow")
    if "surplus_end" in data and "surplus" not in data:
        raise ValueError(f"{name}: surplus_end requires surplus")
    surplus = number(data, "surplus", 0) if "surplus" in data else None
    surplus_end = (
        number(data, "surplus_end", surplus)
        if surplus is not None and "surplus_end" in data
        else surplus
    )
    if surplus is not None and surplus_end is not None and surplus_end > surplus:
        raise ValueError(f"{name}: surplus_end must be at or below surplus")
    reserve = number(data, "reserve", 0) if "reserve" in data else None
    if reserve is not None and not 0 <= reserve < PERCENT:
        raise ValueError(f"{name}: reserve must be from 0 to below 100")
    keys = [key for key in (weekly, monthly, short) if key is not None]
    if any(
        left == right and not left.endswith("*")
        for index, left in enumerate(keys)
        for right in keys[index + 1 :]
    ):
        raise ValueError(f"{name}: use distinct window keys or a shared prefix ending in *")
    if ("short_limit" in data and short is None) or not 0 <= limit <= PERCENT:
        raise ValueError(f"{name}: expected a short window and a limit from 0 to 100")
    return Subscription(
        provider,
        required_string(data, "account"),
        weekly,
        slow,
        stop,
        short,
        limit,
        monthly,
        surplus,
        surplus_end,
        reserve,
    )


def parse_use_up(data: object) -> UseUp:
    if not isinstance(data, dict) or data.keys() != {"hours", "leave"}:
        raise ValueError("use_up: expected a table of hours and leave")
    hours, leave = number(data, "hours", 0), number(data, "leave", 0)
    if not 0 < hours < DAY_HOURS:
        raise ValueError("use_up: hours must be above 0 and below 24")
    if not 0 <= leave < PERCENT:
        raise ValueError("use_up: leave must be from 0 to below 100")
    return UseUp(hours, leave)


def parse_settings(text: str) -> Settings:
    data = tomllib.loads(text)
    if data.keys() - {
        "command",
        "zone",
        "day_start",
        "max_age_minutes",
        "alert_after_minutes",
        "subscriptions",
        "notices",
        "move",
        "use_up",
    }:
        raise ValueError("unknown keys in pace config")
    rows = data.get("subscriptions")
    if not isinstance(rows, dict) or not rows:
        raise ValueError("pace config requires [subscriptions.NAME]")
    age = data.get("max_age_minutes", 60)
    if type(age) is not int or age < 1:
        raise ValueError("max_age_minutes must be a positive whole number")
    alert_after = data.get("alert_after_minutes", age)
    if type(alert_after) is not int or alert_after < age:
        raise ValueError("alert_after_minutes must be a whole number at least max_age_minutes")
    try:
        zone = ZoneInfo(required_string(data, "zone") if "zone" in data else "UTC")
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("zone: expected an IANA time zone name") from exc
    return Settings(
        {name: subscription(name, row) for name, row in rows.items()},
        zone,
        time.fromisoformat(daily_time(data, "day_start") or "05:00"),
        age,
        alert_after,
        task_list.argv(data["command"], "command: expected a list of words")
        if "command" in data
        else COMMAND,
        parse_notices(data["notices"]) if "notices" in data else None,
        parse_move(data["move"]) if "move" in data else None,
        parse_use_up(data["use_up"]) if "use_up" in data else None,
    )


def load_settings(path: Path) -> Settings | None:
    raw = read_file(path, 64 * 1024, follow=True)
    if raw is None:
        if path.is_symlink():
            raise ValueError("pace config link leads to no file")
        return None
    return parse_settings(raw.decode())
