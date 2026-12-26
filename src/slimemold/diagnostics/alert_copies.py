import json
import tomllib
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from slimemold.diagnostics.alerts import Alert, lock
from slimemold.diagnostics.health import DAY
from slimemold.reviews.poll_delivery import FAILED
from slimemold.runtime.events import printable
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name

CONFIG = "alert-copies.toml"
STATE = "alert-copies.json"
LOCK = "alert-copies.lock"
VERSION = 1
LIMIT = 6
HOURS = 6
WINDOW = HOURS * 60 * 60
REMEMBERED = 90 * DAY
SECONDS = 20
RELEASE_SECONDS = 1
STATE_LIMIT = 16 * 1024 * 1024
LATEST = 2**32
EVENT = "alert-copy"
HEAD = "From the clock, a copy of an alert to the room:"


@dataclass(frozen=True)
class Copy:
    key: str
    agent: str
    at: int


@dataclass(frozen=True)
class Claim:
    status: Literal["new", "known", "limit"]
    full_until: int | None = None


@dataclass(frozen=True)
class Reach:
    way: Literal["ring", "store", "hold"]
    reason: str = ""


class Refused(RuntimeError):
    pass


class Withheld(Exception):
    pass


def load_agents(path: Path) -> tuple[str, ...]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    agents = data.get("agents")
    if (
        data.keys() != {"agents"}
        or not isinstance(agents, list)
        or not all(isinstance(name, str) and valid_name(name) for name in agents)
        or len(set(agents)) != len(agents)
    ):
        raise ValueError(f"{path}: expected only agents, a list of different agent names")
    return tuple(agents)


def notes(path: Path, allowed: frozenset[str]) -> list[str]:
    try:
        agents = load_agents(path)
    except (OSError, ValueError) as exc:
        return [f"{exc}. Until then no agent gets a copy of an alert"]
    return [
        f"{agent} is in {CONFIG} but not on the recipient list, so it gets no copy"
        for agent in agents
        if agent not in allowed
    ]


def load(path: Path) -> tuple[Copy, ...]:
    raw = read_file(path, STATE_LIMIT, private=True)
    if raw is None:
        return ()
    try:
        data = json.loads(raw)
        if (
            isinstance(data, dict)
            and data.keys() == {"version", "copies"}
            and type(data["version"]) is int
            and data["version"] == VERSION
            and isinstance(data["copies"], list)
        ):
            copies = tuple(Copy(**row) for row in data["copies"])
            if all(
                isinstance(c.key, str)
                and isinstance(c.agent, str)
                and valid_name(c.agent)
                and type(c.at) is int
                and 0 <= c.at < LATEST
                for c in copies
            ):
                return copies
    except (ValueError, TypeError, RecursionError):
        pass
    raise ValueError(f"unreadable {path.name}; no copy sent and the file left alone")


def save(path: Path, copies: Sequence[Copy]) -> None:
    document = {"version": VERSION, "copies": [asdict(copy) for copy in copies]}
    replace_file(path, json.dumps(document) + "\n", durable=True)


def read_ledger(state_dir: Path, wait: float) -> tuple[Copy, ...]:
    with lock(state_dir / LOCK, wait=wait):
        return load(state_dir / STATE)


def untold(
    alerts: Sequence[Alert], agents: Sequence[str], copies: Sequence[Copy]
) -> list[tuple[Alert, str]]:
    known = {(copy.key, copy.agent) for copy in copies}
    return [
        (alert, agent) for alert in alerts for agent in agents if (alert.key, agent) not in known
    ]


def judge(copies: Sequence[Copy], key: str, agent: str, now: int) -> Claim:
    mine = [copy for copy in copies if copy.agent == agent]
    if any(copy.key == key for copy in mine):
        return Claim("known")
    recent = sorted(copy.at for copy in mine if abs(now - copy.at) < WINDOW)
    if len(recent) >= LIMIT:
        return Claim("limit")
    full = len(recent) == LIMIT - 1
    return Claim("new", recent[0] + WINDOW if full else None)


def claim(state_dir: Path, key: str, agent: str, now: Callable[[], float], wait: float) -> Claim:
    path = state_dir / STATE
    with lock(state_dir / LOCK, wait=wait):
        at = int(now())
        copies = load(path)
        found = judge(copies, key, agent, at)
        if found.status == "new":
            kept = [copy for copy in copies if at - copy.at < REMEMBERED]
            save(path, [*kept, Copy(key, agent, at)])
    return found


def release(state_dir: Path, key: str, agent: str) -> None:
    path = state_dir / STATE
    with lock(state_dir / LOCK, wait=RELEASE_SECONDS):
        save(path, [c for c in load(path) if (c.key, c.agent) != (key, agent)])


def body(alert: Alert, full_until: int | None) -> str:
    text = " ".join(printable(line) for line in alert.text.splitlines())
    lines = [HEAD, text, f"Alert key: {alert.key}"]
    if full_until is None:
        return "\n".join(lines)
    until = datetime.fromtimestamp(full_until, UTC)
    last = (
        f"This is copy {LIMIT} to you within {HOURS} hours. Until {until:%Y-%m-%d %H:%M} UTC "
        "further alerts go to the room only."
    )
    return "\n".join([*lines, last])


@dataclass(frozen=True)
class Edges:
    gate: Callable[[str], Reach]
    post: Callable[[str, str, bool], tuple[str | None, str]]
    report: Callable[[dict[str, object]], None]
    now: Callable[[], float]
    elapsed: Callable[[], float]


def attempt(
    alert: Alert, agent: str, state_dir: Path, edges: Edges, deadline: float
) -> dict[str, object] | None:
    reach = edges.gate(agent)
    if reach.way == "hold":
        raise Withheld(reach.reason)
    found = claim(state_dir, alert.key, agent, edges.now, deadline - edges.elapsed())
    if found.status == "limit":
        raise Withheld("limit")
    if found.status == "known":
        return None
    ring = reach.way == "ring"
    try:
        message, woken = edges.post(agent, body(alert, found.full_until), ring)
    except Refused as exc:
        try:
            release(state_dir, alert.key, agent)
        except (OSError, ValueError) as kept:
            raise RuntimeError(f"refused ({exc}), and its note was not taken back: {kept}") from exc
        return {"status": "refused", "error": str(exc)}
    return {"status": "not-woken", "message": message} if ring and woken == FAILED else None


def deliver(
    copies: Sequence[tuple[Alert, str]], state_dir: Path, edges: Edges, deadline: float
) -> None:
    withheld: Counter[tuple[str, str]] = Counter()
    for index, (alert, agent) in enumerate(copies):
        row: dict[str, object] = {"event": EVENT, "key": alert.key, "agent": agent}
        if edges.elapsed() >= deadline:
            edges.report({**row, "status": "out-of-time", "waiting": len(copies) - index})
            break
        try:
            problem = attempt(alert, agent, state_dir, edges, deadline)
        except Withheld as exc:
            withheld[agent, str(exc)] += 1
            continue
        except Exception as exc:  # noqa: BLE001
            problem = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
        if problem is not None:
            edges.report({**row, **problem})
    for (agent, status), count in withheld.items():
        edges.report({"event": EVENT, "agent": agent, "status": status, "waiting": count})
