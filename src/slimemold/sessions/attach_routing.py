import difflib
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from slimemold.reviews import task_list

REFUSED = 2
UNKNOWN = 1
READABLE, UNREADABLE, ABSENT = "readable", "unreadable", "absent"


class Failed(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class NoSession(ValueError):
    pass


def no_session(name: str) -> str:
    return f"no session is named {name!r}"


def unconfigured(side: bool) -> str:
    action = "open a side session" if side else "be forked by name"
    return f"it is not a configured agent, and only those can {action}"


def no_route(name: str, agent: str) -> str:
    return f"project {name!r} goes to agent {agent!r}, which is not a configured agent"


def routes(config: Path) -> tuple[Mapping[str, str], str]:
    try:
        settings = task_list.settings(config.with_name(task_list.CONFIG))
    except (OSError, ValueError, RecursionError):
        return {}, UNREADABLE
    if settings is None:
        return {}, ABSENT
    return settings.recipients, READABLE


def closeness(name: str, agents: Sequence[str], projects: Mapping[str, str], state: str) -> str:
    seen = {*agents, *projects} if state == READABLE else set(agents)
    close = difflib.get_close_matches(name, sorted(seen), n=3)
    note = f"; close names: {', '.join(close)}" if close else ""
    if state == UNREADABLE:
        note += f"; the project routing in {task_list.CONFIG} could not be read"
    return note


def _mapped(name: str, agent: str, agents: Sequence[str], code: int) -> str:
    if agent not in agents:
        raise Failed(code, no_route(name, agent))
    print(f"slimemold attach: project {name!r} goes to agent {agent!r}", file=sys.stderr)
    return agent


def special_name(name: str, side: bool, agents: Sequence[str], config: Path) -> str:
    if name in agents:
        return name
    projects, state = routes(config)
    if name in projects:
        return _mapped(name, projects[name], agents, REFUSED)
    raise Failed(REFUSED, unconfigured(side) + closeness(name, agents, projects, state))


def plain_miss(name: str, miss: str, unknown: bool, agents: Sequence[str], config: Path) -> str:
    if not unknown:
        raise Failed(UNKNOWN, miss)
    projects, state = routes(config)
    if name in projects:
        return _mapped(name, projects[name], agents, UNKNOWN)
    raise Failed(UNKNOWN, miss + closeness(name, agents, projects, state))
