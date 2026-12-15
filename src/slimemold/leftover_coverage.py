import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from slimemold.alerts import Alert
from slimemold.leftover_alerts import read_file
from slimemold.sync import replace_file

CONFIG = "leftover-coverage-alerts.toml"
STATE = "leftover-coverage-alerts.json"
PARTIAL_FOR = 4 * 60 * 60
STATE_LIMIT = 1024
ISSUE_LIMIT = 32
ISSUE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


@dataclass(frozen=True)
class Episode:
    since: int
    id: str
    handled: bool = False


def load(path: Path) -> Episode | None:
    raw = read_file(path, STATE_LIMIT, private=True)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        if data is None:
            return None
        if isinstance(data, dict) and data.keys() == {"since", "id", "handled"}:
            since, identifier, handled = data["since"], data["id"], data["handled"]
            if (
                type(since) is int
                and since >= 0
                and isinstance(identifier, str)
                and re.fullmatch(r"[0-9a-f]{32}", identifier)
                and isinstance(handled, bool)
            ):
                return Episode(since, identifier, handled)
    except (ValueError, RecursionError):
        pass
    raise ValueError("unreadable leftover coverage alert state; left alone")


def save(path: Path, episode: Episode | None) -> None:
    data = asdict(episode) if episode is not None else None
    replace_file(path, json.dumps(data) + "\n", durable=True)


def partial_issues(report: object) -> tuple[str, ...]:
    if not isinstance(report, dict) or report.get("status") != "partial":
        return ()
    issues = report.get("issues")
    if (
        not isinstance(issues, list)
        or not 1 <= len(issues) <= ISSUE_LIMIT
        or any(not isinstance(issue, str) or not ISSUE_CODE.fullmatch(issue) for issue in issues)
    ):
        raise ValueError("invalid leftover coverage issue codes")
    return tuple(sorted(set(issues)))


def due_alert(episode: Episode, now: int, issues: tuple[str, ...]) -> Alert | None:
    if episode.handled or now - episode.since < PARTIAL_FOR:
        return None
    first = datetime.fromtimestamp(episode.since, UTC)
    return Alert(
        f"slimemold-leftover-coverage-{episode.id}",
        f"Leftover-session coverage is partial, first observed {first:%Y-%m-%d %H:%M} UTC. "
        f"Issues: {', '.join(issues)}. Individual leftover alerts are withheld. "
        "See slimemold health --json.",
        0,
    )
