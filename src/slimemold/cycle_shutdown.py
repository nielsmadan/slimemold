import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol

from slimemold.clock_io import EXIT_STEP, ServiceError, identifier, message_object
from slimemold.journal import message_id
from slimemold.layout import valid_name
from slimemold.sync import replace_file

STATE = "cycle.json"
VERSION = 1
STATE_LIMIT = 256 * 1024
WAIT = 600
POLL = 5
SERVICE_TIMEOUT = 12
EXIT_UNFINISHED = 3
ASK_ERRORS = (ServiceError, ValueError, OSError)


@dataclass(frozen=True)
class Running:
    session_id: str
    agent: str | None
    title: str | None = None


def running(row: Mapping[str, object]) -> Running:
    agent, title = row.get("agent"), row.get("title")
    if agent is not None and not (isinstance(agent, str) and valid_name(agent)):
        raise ValueError("invalid agent name in the session inventory")
    shown = title if isinstance(title, str) and title.isprintable() else None
    return Running(identifier(row.get("session_id")), agent, shown)


@dataclass(frozen=True)
class Asked:
    agent: str
    session_id: str
    message: str | None = None
    rung: bool = False
    gone_at: int | None = None
    problem: str | None = None


@dataclass(frozen=True)
class Cycle:
    id: str
    began: int
    sessions: tuple[Asked, ...] = ()


class Board(Protocol):
    def check_recipient(self, agent: str) -> None: ...
    def participants(self, agent: str, old: str) -> str: ...
    def board(self, *args: str) -> dict[str, object]: ...
    def call(self, *args: str, timeout: float = ...) -> dict[str, object]: ...
    def listed(self, timeout: float) -> frozenset[str]: ...
    @property
    def sender(self) -> tuple[str, ...]: ...


def asked(value: object) -> Asked:
    if not isinstance(value, dict) or value.keys() != Asked.__dataclass_fields__.keys():
        raise ValueError("unexpected session record")
    agent, sid, message = value["agent"], value["session_id"], value["message"]
    rung, gone_at, problem = value["rung"], value["gone_at"], value["problem"]
    if (
        not isinstance(agent, str)
        or not valid_name(agent)
        or type(rung) is not bool
        or not (gone_at is None or (type(gone_at) is int and gone_at >= 0))
        or not (problem is None or isinstance(problem, str))
    ):
        raise ValueError("unexpected session record")
    return Asked(
        agent,
        identifier(sid),
        None if message is None else message_id(message),
        rung,
        gone_at,
        problem,
    )


def decode(text: str) -> Cycle:
    data = json.loads(text)
    if not isinstance(data, dict) or data.keys() != {"version", "id", "began", "sessions"}:
        raise ValueError("unexpected cycle record")
    cycle_id, began, sessions = data["id"], data["began"], data["sessions"]
    if (
        data["version"] != VERSION
        or not isinstance(cycle_id, str)
        or not re.fullmatch(r"[0-9a-f]{12}", cycle_id)
        or type(began) is not int
        or began < 0
        or not isinstance(sessions, list)
    ):
        raise ValueError("unexpected cycle record")
    found = tuple(asked(item) for item in sessions)
    if len({item.session_id for item in found}) != len(found):
        raise ValueError("a session is recorded twice")
    return Cycle(cycle_id, began, found)


def load(path: Path) -> Cycle | None:
    try:
        with path.open("rb") as stream:
            raw = stream.read(STATE_LIMIT + 1)
    except FileNotFoundError:
        return None
    try:
        if len(raw) > STATE_LIMIT:
            raise ValueError("too large")
        return decode(raw.decode("utf-8"))
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"{path}: unreadable cycle record ({exc}); left alone") from None


def save(path: Path, cycle: Cycle) -> None:
    document = {
        "version": VERSION,
        "id": cycle.id,
        "began": cycle.began,
        "sessions": [asdict(item) for item in cycle.sessions],
    }
    replace_file(path, json.dumps(document, sort_keys=True) + "\n", durable=True)


def joined(cycle: Cycle, running: Sequence[Running]) -> Cycle:
    known = {item.session_id for item in cycle.sessions}
    new = [
        Asked(item.agent, item.session_id)
        for item in sorted(running, key=lambda s: (s.agent or "", s.session_id))
        if item.agent and item.session_id not in known
    ]
    return replace(cycle, sessions=(*cycle.sessions, *new))


def marked(cycle: Cycle, listed: frozenset[str], now: int) -> Cycle:
    return replace(
        cycle,
        sessions=tuple(
            replace(item, gone_at=now)
            if item.gone_at is None and item.session_id not in listed
            else item
            for item in cycle.sessions
        ),
    )


def remaining(cycle: Cycle) -> list[Asked]:
    return [item for item in cycle.sessions if item.gone_at is None]


def notice(cycle_id: str, session_id: str) -> str:
    return (
        f"Fleet shutdown {cycle_id} for session {identifier(session_id)}. The person who looks "
        "after this fleet is shutting all of it down in order and asks every session to save and "
        f"exit. Verify that {STATE} under your configured scheduler state directory carries this "
        "ID and names this session; do not act if it does not. At a safe stopping point: commit "
        "and push your branches, save memory.md and state/current.md, mark yourself away on "
        f"Callboard, then {EXIT_STEP} Start no new work. Do not launch a replacement: the fleet "
        "is started again afterwards."
    )


def ring_key(cycle_id: str, session_id: str) -> str:
    return f"cycle-{cycle_id}-{session_id}"


def posted(services: Board, cycle_id: str, item: Asked) -> str:
    services.check_recipient(item.agent)
    services.participants(item.agent, item.session_id)
    reply = services.board("dm", item.agent, notice(cycle_id, item.session_id), "--no-ping")
    return message_id(message_object(reply).get("id"))


def rang(services: Board, cycle_id: str, item: Asked, message: str) -> None:
    reply = services.call(
        "bellhop",
        "send",
        item.session_id,
        f"Fleet shutdown notice; read: callboard read {message}",
        "--key",
        ring_key(cycle_id, item.session_id),
        *services.sender,
    )
    if message_object(reply).get("state") not in ("pending", "sent", "confirmed", "sending"):
        raise ServiceError("the notice was stored but its ring was not accepted")


def put(cycle: Cycle, item: Asked) -> Cycle:
    return replace(
        cycle,
        sessions=tuple(
            item if old.session_id == item.session_id else old for old in cycle.sessions
        ),
    )


def ask(services: Board, cycle: Cycle, keep: Callable[[Cycle], None]) -> Cycle:
    for item in remaining(cycle):
        if item.rung:
            continue
        try:
            message = item.message or posted(services, cycle.id, item)
            cycle = put(cycle, replace(item, message=message, problem=None))
            keep(cycle)
            rang(services, cycle.id, replace(item, message=message), message)
            cycle = put(cycle, replace(item, message=message, rung=True, problem=None))
        except ASK_ERRORS as exc:
            current = next(s for s in cycle.sessions if s.session_id == item.session_id)
            cycle = put(cycle, replace(current, problem=str(exc)))
        keep(cycle)
    return cycle


def line(item: Asked) -> str:
    if item.gone_at is not None:
        return f"{item.agent}: gone"
    if item.problem:
        return f"{item.agent}: not asked ({item.problem})"
    return f"{item.agent}: asked, still running" if item.rung else f"{item.agent}: not asked yet"


def report(cycle: Cycle) -> list[str]:
    left = remaining(cycle)
    last = max((item.gone_at or 0 for item in cycle.sessions), default=cycle.began)
    verdict = (
        f"Fleet shutdown {cycle.id}: every asked session is gone (last at Unix time {last})."
        if not left
        else f"Fleet shutdown {cycle.id}: still running: {', '.join(item.agent for item in left)}."
    )
    return [*(line(item) for item in cycle.sessions), verdict]


def others(running: Sequence[Running]) -> list[str]:
    return [
        f"no named binding, not asked: {item.title or item.session_id}"
        for item in running
        if not item.agent
    ]


def changes(before: Cycle, after: Cycle) -> list[str]:
    earlier: Mapping[str, Asked] = {item.session_id: item for item in before.sessions}
    return [line(item) for item in after.sessions if earlier.get(item.session_id) != item]


@dataclass(frozen=True)
class Console:
    say: Callable[[str], None]
    now: Callable[[], float]
    sleep: Callable[[float], None]
    wait: float = WAIT


def refusal(terminal: bool, agent: str | None, decision: str) -> str | None:
    if not terminal:
        return "run it yourself from a terminal"
    if agent is not None:
        return f"refusing inside an agent's session ({agent}); run it from your own terminal"
    if decision != "paused":
        return (
            "starts are not paused; set the pause first, "
            "so that nothing restarts a session that exits"
        )
    return None


def shut_down(
    services: Board, state: Path, running: Sequence[Running], console: Console, new_id: str
) -> int:
    cycle = joined(load(state) or Cycle(new_id, int(console.now())), running)
    cycle = marked(cycle, frozenset(item.session_id for item in running), int(console.now()))
    save(state, cycle)
    for text in others(running):
        console.say(text)
    cycle = ask(services, cycle, lambda current: save(state, current))
    for item in cycle.sessions:
        console.say(line(item))
    if remaining(cycle):
        console.say(f"Waiting up to {int(console.wait)} seconds for these sessions to go.")
    deadline = console.now() + console.wait
    while remaining(cycle) and console.now() < deadline:
        console.sleep(POLL)
        try:
            listed = services.listed(SERVICE_TIMEOUT)
        except ASK_ERRORS as exc:
            console.say(f"sessions could not be listed: {exc}")
            continue
        after = marked(cycle, listed, int(console.now()))
        if after != cycle:
            save(state, after)
            for text in changes(cycle, after):
                console.say(text)
        cycle = after
    console.say(report(cycle)[-1])
    return 0 if not remaining(cycle) else EXIT_UNFINISHED
