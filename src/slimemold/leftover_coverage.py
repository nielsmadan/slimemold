import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from slimemold.alerts import Alert
from slimemold.health import INTERVAL
from slimemold.leftover_alerts import read_file
from slimemold.sync import replace_file

CONFIG = "leftover-coverage-alerts.toml"
STATE = "leftover-coverage-alerts.json"
INCOMPLETE_FOR = 4 * 60 * 60
MAX_GAP = 3 * INTERVAL
STATE_LIMIT = 1024
ISSUE_LIMIT = 32
ISSUE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


@dataclass(frozen=True)
class Episode:
    since: int
    last: int
    id: str
    handled: bool = False


@dataclass(frozen=True)
class Incomplete:
    status: Literal["partial", "unavailable"]
    issues: tuple[str, ...]


def load(path: Path) -> Episode | None:
    raw = read_file(path, STATE_LIMIT, private=True)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        if data is None:
            return None
        if isinstance(data, dict) and data.keys() == {"since", "last", "id", "handled"}:
            since, last, identifier, handled = (
                data[key] for key in ("since", "last", "id", "handled")
            )
            if (
                type(since) is int
                and type(last) is int
                and 0 <= since <= last
                and isinstance(identifier, str)
                and re.fullmatch(r"[0-9a-f]{32}", identifier)
                and isinstance(handled, bool)
            ):
                return Episode(since, last, identifier, handled)
    except (ValueError, RecursionError):
        pass
    raise ValueError("unreadable leftover coverage alert state; left alone")


def save(path: Path, episode: Episode | None) -> None:
    data = asdict(episode) if episode is not None else None
    replace_file(path, json.dumps(data) + "\n", durable=True)


def incomplete(report: object) -> Incomplete:
    if not isinstance(report, dict) or (status := report.get("status")) not in (
        "partial",
        "unavailable",
    ):
        raise ValueError("invalid leftover coverage status")
    issues = report.get("issues")
    if (
        not isinstance(issues, list)
        or not 1 <= len(issues) <= ISSUE_LIMIT
        or any(not isinstance(issue, str) or not ISSUE_CODE.fullmatch(issue) for issue in issues)
    ):
        raise ValueError("invalid leftover coverage issue codes")
    return Incomplete(status, tuple(sorted(set(issues))))


def advance(episode: Episode, now: int) -> Episode:
    if episode.handled:
        return episode
    since = episode.since if 0 <= now - episode.last <= MAX_GAP else now
    return replace(episode, since=since, last=now)


def due_alert(episode: Episode, observation: Incomplete) -> Alert | None:
    if episode.handled or episode.last - episode.since < INCOMPLETE_FOR:
        return None
    first = datetime.fromtimestamp(episode.since, UTC)
    return Alert(
        f"slimemold-leftover-coverage-{episode.id}",
        f"Leftover-session coverage is {observation.status}. "
        f"Incomplete coverage first observed {first:%Y-%m-%d %H:%M} UTC. "
        f"Issues: {', '.join(observation.issues)}. Individual leftover alerts are withheld. "
        "See slimemold health --json.",
        0,
    )
