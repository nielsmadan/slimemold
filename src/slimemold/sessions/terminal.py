import argparse
import json
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Protocol
from uuid import UUID

from slimemold.config import service_policy
from slimemold.config.sync import load_settings
from slimemold.runtime import callboard_routes, start_record
from slimemold.runtime.bindings import binding_store, require_binding_schema
from slimemold.runtime.launch_records import Kind, clock_directory, state_home
from slimemold.runtime.layout import Agent, load_agents, valid_name
from slimemold.runtime.leftover_sessions import (
    STORE_READ_PAUSES,
    Generation,
    StoreChangedError,
    StoreVersion,
    dispatch_attempt,
    generation,
    readable_store,
    retry_store_read,
    store_version,
)
from slimemold.runtime.self_exit import Process, ancestors, processes
from slimemold.sessions import (
    attach_picker,
    attach_routing,
    fork_start,
    recorded_sessions,
    side_records,
)
from slimemold.spores.attempt_snapshot import Snapshot, Version, read_snapshot, read_version

PROTOCOL = 1
STATE_TIMEOUT = 10
PROCESS_TIMEOUT = 3
DIAGNOSTIC_CHARS = 200
MENU_DIGITS = 4
START_TAG = "[start]"
NOT_RUNNING, UNKNOWN = "not running", "unknown"
CHANGED, UNCHECKED = "changed while you chose", "could not be checked again"
PANE_FORMAT = "#{pane_id} #{pane_pid} #{session_id} #{session_name}"
ATTACHED_FORMAT = "#{pane_id} #{session_attached}"
PANE_SESSIONS_FORMAT = "#{pane_id} #{session_id}"
CLIENT_ACTIVITY_FORMAT = "#{session_id} #{client_activity}"
ATTACHED_FIELDS = 2
TERMINAL_ACTIVE_SECONDS = 60 * 60
CLOSED = "closed"
KEPT = "kept"
Run = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
Record = Mapping[str, object]
Reported = Mapping[tuple[str, str], Sequence[Record]]
Table = Mapping[int, Process]
Place = tuple[str, str]


class TimedRun(Protocol):
    def __call__(
        self, argv: Sequence[str], timeout: float = STATE_TIMEOUT
    ) -> "subprocess.CompletedProcess[str]": ...


@dataclass(frozen=True)
class Target:
    socket: str
    session: str
    pane: str


@dataclass(frozen=True)
class Binding:
    harness: str
    session_id: str | None
    target: Target | None
    owner: int | None
    started_at: str | None


@dataclass(frozen=True)
class Pane:
    root: int
    session_id: str
    session: str


Listed = Mapping[str, tuple[Pane, ...]] | None
Panes = Mapping[str, Listed]


@dataclass(frozen=True)
class Seen:
    bound: Mapping[str, Binding] | None
    panes: Panes
    table: Table


@dataclass(frozen=True)
class Row:
    name: str
    harness: str
    state: str
    attachable: bool | None
    session_id: str | None = None
    tmux: Target | None = None
    observed_at: str | None = None
    title: str | None = None
    model: str | None = None
    tool: str | None = None
    problem: str | None = None
    context_percent: int | None = None
    managed: bool = True
    task: str | None = None
    side_of: str | None = None
    fork_of: str | None = None

    @property
    def kind(self) -> str:
        if self.task is not None:
            return "spore"
        if self.side_of is not None:
            return "side"
        if self.fork_of is not None:
            return "fork"
        return "managed" if self.managed else "unmanaged"


@dataclass(frozen=True)
class Unmanaged:
    row: Row
    binding: Binding
    tmux_id: str | None
    handle: str | None
    unique: bool


@dataclass(frozen=True)
class ToStart:
    agent: str


@dataclass(frozen=True)
class SidePlace:
    place: Place


@dataclass(frozen=True)
class Verified:
    place: Place
    cause: str | None


Ready = Callable[[Callable[[], float]], Verified | None]
StartAgent = Callable[[str, Ready], Place | int]


@dataclass(frozen=True)
class Opened:
    place: Place
    line: str
    tmux: str


ForkAgent = Callable[[str, bool], Opened | int]
SideAgent = Callable[[str, str | None], Opened | int]
LINE_MILLISECONDS = "8000"


@dataclass(frozen=True)
class Inventory:
    seen: Seen
    managed: list[Row]
    unmanaged: list[Unmanaged]
    problems: list[str]
    heard: bool = False

    def rows(self) -> list[Row]:
        return [*self.managed, *(item.row for item in self.unmanaged)]


def text(data: Mapping[str, object], key: str) -> str | None:
    value = data.get(key)
    return value if isinstance(value, str) and value else None


def part(record: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = record.get(key)
    return value if isinstance(value, dict) else {}


def target(value: object) -> Target | None:
    if not isinstance(value, str):
        return None
    try:
        words = shlex.split(value)
    except ValueError:
        return None
    match words:
        case ["-S", socket, place] if Path(socket).is_absolute():
            found = re.fullmatch(r"([^:]+):(%[0-9]+)", place)
            return Target(socket, found[1], found[2]) if found else None
        case _:
            return None


def process_identity(binding: Binding) -> tuple[int, datetime] | None:
    if binding.owner is None or binding.started_at is None:
        return None
    try:
        return binding.owner, datetime.fromisoformat(binding.started_at)
    except ValueError:
        return None


def process_matches(binding: Binding, table: Table) -> bool:
    identity = process_identity(binding)
    if identity is None:
        return False
    owner, began = identity
    process = table.get(owner)
    return process is not None and process.start == began


def same_generation(binding: Binding, pane: Pane, table: Table) -> bool:
    if binding.owner is None or not process_matches(binding, table):
        return False
    try:
        return pane.root in ancestors(binding.owner, table)
    except ValueError:
        return False


def tmux_session(binding: Binding, panes: Panes, table: Table) -> tuple[str | None, bool | None]:
    if binding.target is None:
        return None, None
    listed = panes.get(binding.target.socket)
    if listed is None:
        return None, None
    named = [p for p in listed.get(binding.target.pane, ()) if p.session == binding.target.session]
    if not named:
        return None, False
    if len(named) > 1 or not same_generation(binding, named[0], table):
        return None, None
    return named[0].session_id, True


def applies(record: Record, place: Target | None) -> bool:
    reported = part(record, "tmux")
    socket, pane = reported.get("socket"), reported.get("pane")
    if not reported:
        return True
    if place is None or not isinstance(socket, str) or not isinstance(pane, str):
        return False
    name = reported.get("sessionName")
    return (
        os.path.realpath(socket) == os.path.realpath(place.socket)
        and pane == place.pane
        and name in (None, place.session)
    )


def its_record(binding: Binding, reported: Reported) -> Record | None:
    if binding.session_id is None:
        return None
    records = reported.get((binding.harness, binding.session_id), ())
    fitting = [record for record in records if applies(record, binding.target)]
    placed = [record for record in fitting if part(record, "tmux")]
    if len(placed) == 1:
        return placed[0]
    return fitting[0] if len(fitting) == 1 else None


def row(agent: Agent, seen: Seen, reported: Reported) -> Row:
    if seen.bound is None:
        return Row(agent.name, agent.harness, UNKNOWN, None)
    binding = seen.bound.get(agent.name)
    if binding is None:
        return Row(agent.name, agent.harness, NOT_RUNNING, False)
    _, reach = tmux_session(binding, seen.panes, seen.table)
    record = its_record(binding, reported)
    if record is None:
        return Row(agent.name, binding.harness, UNKNOWN, reach, binding.session_id, binding.target)
    return reported_row(agent.name, binding, record, reach, managed=True)


def reported_row(
    name: str, binding: Binding, record: Record, reach: bool | None, *, managed: bool
) -> Row:
    session, activity = part(record, "session"), part(record, "activity")
    percent = activity.get("contextPercent")
    return Row(
        name,
        binding.harness,
        text(record, "phase") or UNKNOWN,
        reach,
        binding.session_id,
        binding.target,
        text(record, "observedAt"),
        text(session, "title"),
        text(session, "model"),
        text(activity, "tool"),
        text(activity, "problem"),
        percent if type(percent) is int else None,
        managed,
    )


def rows(agents: Sequence[Agent], seen: Seen, reported: Reported) -> list[Row]:
    return [row(agent, seen, reported) for agent in sorted(agents, key=lambda a: a.name)]


def said(problem: object) -> str:
    if isinstance(problem, str):
        return problem
    message = problem.get("message") if isinstance(problem, dict) else None
    return message if isinstance(message, str) and message else json.dumps(problem)


def speaks(data: Mapping[str, object]) -> bool:
    version = data.get("protocol")
    return type(version) is int and version == PROTOCOL


def envelope_lists(printed: str) -> tuple[list[object], list[object]]:
    try:
        envelope = json.loads(printed)
    except ValueError:
        raise ValueError("the session reporter did not print JSON") from None
    if not isinstance(envelope, dict) or not speaks(envelope):
        raise ValueError(f"the session reporter does not speak protocol {PROTOCOL}")
    listed, problems = envelope.get("sessions"), envelope.get("problems", [])
    if not isinstance(listed, list) or not isinstance(problems, list):
        raise TypeError("the session reporter's answer has an unexpected shape")
    return listed, problems


def decoded(printed: str) -> tuple[dict[tuple[str, str], list[Record]], list[str]]:
    try:
        listed, problems = envelope_lists(printed)
    except (TypeError, ValueError) as exc:
        return {}, [str(exc)]
    found: dict[tuple[str, str], list[Record]] = {}
    invalid = False
    for record in listed:
        if not isinstance(record, dict) or not speaks(record):
            invalid = True
            continue
        agent, session_id = text(record, "agent"), text(part(record, "session"), "id")
        if agent and session_id:
            found.setdefault((agent, session_id), []).append(record)
        else:
            invalid = True
    noted = [said(problem) for problem in problems]
    if invalid:
        noted.append("the reporter returned an invalid session")
    return found, noted


def answered(result: "subprocess.CompletedProcess[str]") -> bool:
    try:
        envelope_lists(result.stdout)
    except (TypeError, ValueError):
        return False
    return result.returncode == 0


def reporter_answer(
    run: Run,
) -> tuple[dict[tuple[str, str], list[Record]], list[str], bool]:
    try:
        result = run(["hooklinesinker", "sessions", "--json"])
    except UnicodeError:
        return {}, ["the session reporter's output could not be decoded"], False
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, [f"session states unavailable: {exc}"], False
    found, problems = decoded(result.stdout)
    if result.returncode != 0:
        problems.append(f"the session reporter exited {result.returncode}")
    return found, problems, answered(result)


def reported_sessions(
    run: Run,
) -> tuple[dict[tuple[str, str], list[Record]], list[str]]:
    found, problems, _ = reporter_answer(run)
    return found, problems


def panes_on(socket: str, run: Run) -> tuple[Listed, str | None]:
    try:
        result = run(["tmux", "-S", socket, "list-panes", "-a", "-F", PANE_FORMAT])
    except subprocess.TimeoutExpired:
        return None, f"tmux probe timed out on {socket}"
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return None, f"tmux on {socket} unavailable: {exc}"
    if result.returncode != 0:
        stopped = {
            f"no server running on {socket}",
            f"error connecting to {socket} (No such file or directory)",
        }
        if result.stderr.strip() in stopped:
            return {}, None
        return None, f"tmux on {socket} exited {result.returncode}"
    found = [
        re.fullmatch(r"(%[0-9]+) ([1-9][0-9]*) (\$[0-9]+) (.+)", line)
        for line in result.stdout.splitlines()
    ]
    listed = [(line[1], Pane(int(line[2]), line[3], line[4])) for line in found if line]
    lines = list(dict.fromkeys(listed))
    panes: dict[str, tuple[Pane, ...]] = {}
    for pane_id, pane in lines:
        panes[pane_id] = (*panes.get(pane_id, ()), pane)
    plain = all(
        len({pane.root for pane in linked}) == 1
        and len({pane.session_id for pane in linked}) == len(linked)
        for linked in panes.values()
    )
    if len(listed) != len(found) or not plain:
        return None, f"tmux on {socket} listed its panes in an unexpected form"
    return panes, None


def close_pane(socket: str, pane: str, root: int, run: Run) -> tuple[bool | None, str]:
    still_it = f"#{{==:#{{pane_pid}},{root}}}"
    close = f"display-message -p {CLOSED} ; kill-pane -t {pane}"
    keep = f"display-message -p {KEPT}"
    argv = ["tmux", "-S", socket, "if-shell", "-t", pane, "-F", still_it, close, keep]
    try:
        done = run(argv)
    except subprocess.TimeoutExpired:
        return None, f"tmux on {socket} did not answer"
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return None, f"tmux on {socket} unavailable: {exc}"
    said = done.stdout.strip()
    if done.returncode == 0 and said in {CLOSED, KEPT}:
        return said == CLOSED, ""
    return None, f"tmux on {socket} exited {done.returncode}: {done.stderr.strip() or said}"


def panes_at(sockets: Iterable[str], run: Run) -> tuple[dict[str, Listed], list[str]]:
    read = {socket: panes_on(socket, run) for socket in sorted(set(sockets))}
    return (
        {socket: panes for socket, (panes, _) in read.items()},
        [problem for _, problem in read.values() if problem],
    )


def tmux_lines(socket: str, argv: Sequence[str], run: Run) -> tuple[list[str] | None, str | None]:
    try:
        result = run(["tmux", "-S", socket, *argv])
    except subprocess.TimeoutExpired:
        return None, f"tmux probe timed out on {socket}"
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return None, f"tmux on {socket} unavailable: {exc}"
    if result.returncode != 0:
        return None, f"tmux on {socket} exited {result.returncode}"
    return result.stdout.splitlines(), None


def pane_sessions(socket: str, run: Run) -> tuple[dict[str, set[str]] | None, str | None]:
    lines, problem = tmux_lines(socket, ("list-panes", "-a", "-F", PANE_SESSIONS_FORMAT), run)
    if lines is None:
        return None, problem
    sessions: dict[str, set[str]] = {}
    for line in lines:
        parts = line.split()
        if (
            len(parts) != ATTACHED_FIELDS
            or not re.fullmatch(r"%[0-9]+", parts[0])
            or not re.fullmatch(r"\$[0-9]+", parts[1])
        ):
            return None, f"tmux on {socket} listed panes in an unexpected form"
        sessions.setdefault(parts[0], set()).add(parts[1])
    return sessions, None


def client_activities(socket: str, run: Run) -> tuple[list[tuple[str, int]] | None, str | None]:
    lines, problem = tmux_lines(socket, ("list-clients", "-F", CLIENT_ACTIVITY_FORMAT), run)
    if lines is None:
        return None, problem
    clients: list[tuple[str, int]] = []
    for line in lines:
        parts = line.split()
        if (
            len(parts) != ATTACHED_FIELDS
            or not re.fullmatch(r"\$[0-9]+", parts[0])
            or not parts[1].isascii()
            or not parts[1].isdigit()
        ):
            return None, f"tmux on {socket} listed clients in an unexpected form"
        clients.append((parts[0], int(parts[1])))
    return clients, None


def target_attachment(raw_target: object, probe: Run, now: float) -> str | None:
    if raw_target is None:
        return None
    place = target(raw_target)
    if place is None:
        return "terminal state unreadable: unrecognized tmux target"
    sessions, problem = pane_sessions(place.socket, probe)
    if sessions is None:
        return f"terminal state unreadable: {problem}"
    holding = sessions.get(place.pane)
    if not holding:
        return "terminal state unknown: tmux pane not listed"
    clients, problem = client_activities(place.socket, probe)
    if clients is None:
        return f"terminal state unreadable: {problem}"
    active = any(
        sid in holding and now - activity <= TERMINAL_ACTIVE_SECONDS for sid, activity in clients
    )
    return "terminal in use" if active else None


def attached_reason(
    store: Path,
    agent: str,
    session_id: str,
    run: Run | None = None,
    now: Callable[[], float] = time.time,
) -> str | None:
    try:
        _, found = live_rows(store)
    except (OSError, ValueError, sqlite3.Error) as exc:
        return f"terminal state unreadable: bindings unavailable ({exc})"
    line = next((row for row in found if row[0] == agent), None)
    if line is None:
        return "terminal state unknown: live binding not found"
    if line[2] != session_id:
        return "terminal state unknown: binding session changed"
    return target_attachment(line[3], command if run is None else run, now())


def attached_panes(socket: str, run: Run) -> frozenset[str]:
    try:
        result = run(["tmux", "-S", socket, "list-panes", "-a", "-F", ATTACHED_FORMAT])
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return frozenset()
    if result.returncode != 0:
        return frozenset()
    lines = [line.split() for line in result.stdout.splitlines()]
    return frozenset(
        parts[0]
        for parts in lines
        if len(parts) == ATTACHED_FIELDS
        and parts[1].isascii()
        and parts[1].isdigit()
        and parts[1].strip("0") != ""
    )


def attached_agents(bound: Mapping[str, Binding], run: Run) -> frozenset[str]:
    sockets = {item.target.socket for item in bound.values() if item.target}
    panes = {socket: attached_panes(socket, run) for socket in sorted(sockets)}
    return frozenset(
        agent
        for agent, item in bound.items()
        if item.target and item.target.pane in panes[item.target.socket]
    )


def tmux_panes(bound: Mapping[str, Binding], run: Run) -> tuple[dict[str, Listed], list[str]]:
    return panes_at((item.target.socket for item in bound.values() if item.target), run)


LIVE = (
    "SELECT agent, harness, session_id, tmux_target, "
    "CASE WHEN harness='codex' THEN app_server_pid ELSE pid END, process_started_at "
    "FROM bindings WHERE state='live'"
)
LIVE_WITH_CAUSE = (
    "SELECT agent, harness, session_id, tmux_target, "
    "CASE WHEN harness='codex' THEN app_server_pid ELSE pid END, process_started_at, cause "
    "FROM bindings WHERE state='live'"
)
LIVE_OR_STARTING = LIVE.replace(
    "session_id,", "CASE WHEN state='live' THEN session_id END,"
).replace("WHERE state='live'", "WHERE state IN ('live','starting')")
LiveRow = tuple[object, ...]
CAUSE_COLUMN = 6


def live_rows(
    store: Path,
    wait: float = 1,
    *,
    cause: bool = False,
    include_starting: bool = False,
    retry: bool = False,
) -> tuple[StoreVersion, list[LiveRow]]:
    def read() -> tuple[StoreVersion, list[LiveRow]]:
        with readable_store(store) as (source, readable, immutable):
            uri = readable.absolute().as_uri() + (
                "?mode=ro&immutable=1" if immutable else "?mode=ro"
            )
            with closing(sqlite3.connect(uri, uri=True, timeout=wait)) as db:
                db.execute("PRAGMA query_only = ON")
                require_binding_schema(db)
                query = (
                    LIVE_WITH_CAUSE if cause else (LIVE_OR_STARTING if include_starting else LIVE)
                )
                found = db.execute(query).fetchall()
            if store_version(store) != source:
                raise StoreChangedError("Bellhop database changed while it was read")
        return source, found

    source, found = retry_store_read(read) if retry else read()
    names = [line[0] for line in found]
    typed = all(isinstance(value, str) for line in found for value in line[:2])
    if not typed or len(set(names)) != len(names):
        raise ValueError("unexpected Bellhop binding")
    return source, found


def binding_of(line: LiveRow) -> Binding:
    _, harness, session_id, place, owner, started = line[:6]
    return Binding(
        str(harness),
        session_id if isinstance(session_id, str) else None,
        target(place),
        owner if type(owner) is int else None,
        started if isinstance(started, str) else None,
    )


def binding_snapshot(
    store: Path, *, include_starting: bool = False, retry: bool = False
) -> tuple[StoreVersion, dict[str, Binding]]:
    source, found = live_rows(store, include_starting=include_starting, retry=retry)
    return source, {str(line[0]): binding_of(line) for line in found}


def bound_with_cause(
    store: Path, name: str, wait: float, *, retry: bool = False
) -> tuple[Binding, str | None] | None:
    _, found = live_rows(store, wait, cause=True, retry=retry)
    line = next((line for line in found if line[0] == name), None)
    if line is None:
        return None
    cause = line[CAUSE_COLUMN]
    return binding_of(line), cause if isinstance(cause, str) else None


def bound_sessions(store: Path, *, retry: bool = False) -> dict[str, Binding]:
    return binding_snapshot(store, retry=retry)[1]


def bindings_unchanged(store: Path, source: StoreVersion) -> bool:
    try:
        return store_version(store) == source
    except (OSError, ValueError):
        return False


def age(observed_at: str | None, now: float) -> str:
    if observed_at is None:
        return ""
    try:
        seconds = max(0, int(now - datetime.fromisoformat(observed_at).timestamp()))
    except ValueError:
        return ""
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def shown(value: str) -> str:
    return "".join(char if char.isprintable() else " " for char in value)


def table(
    listed: Sequence[Row],
    now: float,
    *,
    show_ids: bool = False,
    startable: Collection[Row] = (),
) -> list[str]:
    reach = {True: "yes", False: "", None: "?"}
    cells = [
        tuple(
            shown(cell)
            for cell in (
                item.name,
                item.harness,
                item.state if item.problem is None else f"{item.state} ({item.problem})",
                age(item.observed_at, now),
                "" if item.context_percent is None else f"{item.context_percent}%",
                "start" if item in startable else reach[item.attachable],
                item.kind,
                *((item.session_id or "",) if show_ids else ()),
                item.title or "",
            )
        )
        for item in listed
    ]
    head: tuple[str, ...] = ("SESSION", "HARNESS", "STATE", "SINCE", "CONTEXT", "TMUX", "KIND")
    head += ("CONVERSATION", "TITLE") if show_ids else ("TITLE",)
    widths = [max(len(line[column]) for line in (head, *cells)) for column in range(len(head))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in (head, *cells)
    ]


def command(
    argv: Sequence[str], timeout: float = STATE_TIMEOUT, env: Mapping[str, str] | None = None
) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        list(argv), capture_output=True, text=True, timeout=timeout, check=False, env=env
    )


def looked(
    env: Mapping[str, str], run: Run, *, probe_panes: bool = True, retry: bool = False
) -> tuple[Seen, list[str]]:
    problems: list[str] = []
    bound: dict[str, Binding] | None
    try:
        bound = bound_sessions(binding_store(env), retry=retry)
    except (OSError, ValueError, sqlite3.Error) as exc:
        bound = None
        problems.append(f"bindings unavailable: {exc}")
    panes, noted = tmux_panes(bound or {}, run) if probe_panes else ({}, [])
    try:
        running: Table = processes()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        running = {}
        noted.append(f"processes unavailable: {exc}")
    return Seen(bound, panes, running), [*problems, *noted]


def observed(
    agents: Sequence[Agent],
    env: Mapping[str, str],
    run: Run,
    *,
    probe_panes: bool = True,
    retry: bool = False,
) -> Inventory:
    seen, problems = looked(env, run, probe_panes=probe_panes, retry=retry)
    reported, noted, usable = reporter_answer(run)
    problems.extend(noted)
    native = native_sessions(reported, socket.gethostname())
    bound = seen.bound
    candidates = [
        (route, binding, record)
        for route, binding, record in native
        if bound is not None
        and process_matches(binding, seen.table)
        and not overlaps_binding(binding, bound, reported_tmux=part(record, "tmux"))
    ]
    if not candidates:
        return Inventory(seen, rows(agents, seen, reported), [], problems, usable)
    reserved = {*(agent.name for agent in agents), *(seen.bound or {})}
    handles, roster_problems = local_handles(env, reserved)
    problems.extend(roster_problems)
    sockets = {
        item.target.socket
        for _, item, _ in candidates
        if item.target and item.target.socket not in seen.panes
    }
    panes, pane_problems = panes_at(sockets, run) if probe_panes and not noted else ({}, [])
    problems.extend(pane_problems)
    seen = Seen(seen.bound, {**seen.panes, **panes}, seen.table)
    counts = Counter(
        route
        for (_, route), items in reported.items()
        for item in items
        if item.get("running") is not False
    )
    owners = Counter(process_identity(binding) for _, binding, _ in native)
    outside = [
        unmanaged_row(
            (route, binding, record),
            handles.get(route),
            seen,
            unique=not noted and counts[route] == 1 and owners[process_identity(binding)] == 1,
        )
        for route, binding, record in candidates
    ]
    return Inventory(
        seen,
        rows(agents, seen, reported),
        sorted(outside, key=lambda item: row_order(item.row)),
        problems,
        usable,
    )


def row_order(item: Row) -> tuple[str, str, str]:
    return item.name, item.harness, item.session_id or ""


DispatchLabel = tuple[Generation, str]
DispatchLabels = Mapping[tuple[str, str], DispatchLabel]


def origin_claim(raw: Record) -> tuple[tuple[str, str], Generation] | None:
    origin = raw.get("origin")
    if not isinstance(origin, dict):
        return None
    session = origin.get("session")
    try:
        pin = generation(origin.get("process"))
        canonical = None if not isinstance(session, str) else str(UUID(session))
    except ValueError:
        return None
    if not isinstance(session, str) or canonical != session:
        return None
    return ("antigravity", session), pin


def dispatch_labels(snapshot: Snapshot, table: Table) -> DispatchLabels:
    claims: Counter[tuple[str, str]] = Counter()
    found: dict[tuple[str, str], DispatchLabel] = {}
    for raw in snapshot["attempts"]:
        attempt = dispatch_attempt(raw)
        task = text(raw, "task")
        if task is None:
            continue
        claim: tuple[tuple[str, str], Generation | None] | None = None
        if (
            attempt.state in ("live", "finish_requested")
            and attempt.key is not None
            and attempt.session is not None
        ):
            harness = attempt.key[1]
            role = Kind.CODEX_SERVER if harness == "codex" else Kind(harness)
            member = attempt.members[role]
            claim = (
                (harness, attempt.session),
                member.owner if role == Kind.PI else member.child,
            )
        elif (origin := origin_claim(raw)) is not None:
            claim = origin
        if claim is None:
            continue
        key, pin = claim
        claims[key] += 1
        if pin is not None and pin.live(table):
            found[key] = (pin, task)
    return {key: label for key, label in found.items() if claims[key] == 1}


def spore_label(item: Unmanaged, labels: DispatchLabels) -> DispatchLabel | None:
    binding = item.binding
    if not item.unique or binding.session_id is None:
        return None
    label = labels.get((binding.harness, binding.session_id))
    return label if label is not None and binding.owner == label[0].pid else None


def spore_row(item: Unmanaged, label: DispatchLabel | None, table: Table) -> Row:
    if label is not None:
        pin, task = label
        if pin.live(table) and process_matches(item.binding, table):
            return replace(item.row, name=task, task=task)
    return item.row


def merge_side_sessions(
    agents: Sequence[Agent],
    managed: Sequence[Row],
    outside: Sequence[Row],
    env: Mapping[str, str],
    problems: Sequence[str],
) -> tuple[list[Row], list[str]]:
    agent_names = {agent.name for agent in agents}
    live, side_problems = side_records.live_side_sessions(env, agents=agent_names)
    live = [item for item in live if item.meta.name not in agent_names]
    all_problems = [*problems, *side_problems]
    if not live:
        return [*managed, *outside], all_problems
    matched: set[int] = set()
    side_rows: list[Row] = []
    for item in live:
        meta, pane = item.meta, item.pane
        place = Target(item.record.socket, pane.session, pane.pane)
        idx = next(
            (
                i
                for i, entry in enumerate(outside)
                if i not in matched and same_pane(entry.tmux, item.record.socket, pane.pane)
            ),
            None,
        )
        base = (
            outside[idx]
            if idx is not None
            else Row(meta.name, meta.harness, UNKNOWN, True, managed=False)
        )
        if idx is not None:
            matched.add(idx)
        side_rows.append(
            replace(
                base,
                name=meta.name,
                harness=meta.harness,
                attachable=True,
                tmux=place,
                title=f"{meta.name}: {meta.topic}" if meta.topic is not None else meta.name,
                managed=False,
                task=None,
                side_of=meta.agent,
                fork_of=None,
            )
        )
    remaining = [entry for i, entry in enumerate(outside) if i not in matched]
    return [*managed, *sorted([*remaining, *side_rows], key=row_order)], all_problems


def merge_fork_sessions(
    agents: Sequence[Agent],
    managed: Sequence[Row],
    outside: Sequence[Row],
    env: Mapping[str, str],
    problems: Sequence[str],
) -> tuple[list[Row], list[str]]:
    agent_names = {agent.name for agent in agents}
    live, fork_problems = fork_start.live_forks(env)
    live = [item for item in live if item.name not in agent_names]
    all_problems = [*problems, *fork_problems]
    if not live:
        return [*managed, *outside], all_problems
    matched: set[int] = set()
    fork_rows: list[Row] = []
    for item in live:
        pane = item.pane
        place = Target(item.record.socket, pane.session, pane.pane)
        idx = next(
            (
                i
                for i, entry in enumerate(outside)
                if i not in matched
                and entry.side_of is None
                and same_pane(entry.tmux, item.record.socket, pane.pane)
            ),
            None,
        )
        base = (
            outside[idx]
            if idx is not None
            else Row(item.name, item.harness, UNKNOWN, True, managed=False)
        )
        if idx is not None:
            matched.add(idx)
        fork_of = item.agent if item.agent in agent_names else None
        fork_rows.append(
            replace(
                base,
                name=item.name,
                harness=item.harness,
                attachable=True,
                tmux=place,
                title=item.name,
                managed=False,
                task=None,
                side_of=None,
                fork_of=fork_of,
            )
        )
    remaining = [entry for i, entry in enumerate(outside) if i not in matched]
    return [*managed, *sorted([*remaining, *fork_rows], key=row_order)], all_problems


def listing_rows(view: Inventory) -> list[Row]:
    bound = view.seen.bound or {}
    return [
        Row(item.name, item.harness, NOT_RUNNING, False)
        if item.name in bound and process_ended(bound[item.name], view.seen.table, os.getpid())
        else item
        for item in view.managed
    ]


def _base_listing(
    agents: Sequence[Agent], env: Mapping[str, str], run: Run
) -> tuple[list[Row], list[Row], list[str]]:
    root = state_home(env)
    clock = clock_directory(root) if root is not None else None
    view: Inventory

    def read() -> tuple[list[Row], list[str]]:
        nonlocal view
        version = read_version(clock) if clock is not None else None
        view = observed(agents, env, run, retry=True)
        return dispatch_rows(view, clock, version)

    try:
        outside, problems = retry_store_read(read, pauses=STORE_READ_PAUSES[:1])
    except StoreChangedError:
        outside = [item.row for item in view.unmanaged]
        problems = [*view.problems, "dispatch session identities unavailable"]
    return listing_rows(view), outside, problems


def dispatch_rows(
    view: Inventory, clock: Path | None, version: Version | None
) -> tuple[list[Row], list[str]]:
    outside = [item.row for item in view.unmanaged]
    if not any(item.unique for item in view.unmanaged):
        return outside, view.problems
    snapshot = (
        read_snapshot(clock, include_jobs=True)
        if clock is not None and version is not None
        else None
    )
    if clock is None or snapshot is None:
        if clock is not None and read_version(clock) != version:
            raise StoreChangedError("dispatch database changed while it was read")
        return outside, [*view.problems, "dispatch session identities unavailable"]
    if snapshot["version"] != version:
        raise StoreChangedError("dispatch database changed while it was read")
    labels = dispatch_labels(snapshot, view.seen.table)
    candidates = [(item, spore_label(item, labels)) for item in view.unmanaged]
    if not any(label is not None for _, label in candidates):
        return outside, view.problems
    try:
        current = processes()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return (
            outside,
            [*view.problems, f"dispatch process verification unavailable: {exc}"],
        )
    if read_version(clock) != version:
        raise StoreChangedError("dispatch database changed while it was read")
    outside = sorted((spore_row(item, label, current) for item, label in candidates), key=row_order)
    return outside, view.problems


def session_listing(
    agents: Sequence[Agent], env: Mapping[str, str], run: Run
) -> tuple[list[Row], list[str]]:
    managed, outside, problems = _base_listing(agents, env, run)
    merged, problems = merge_side_sessions(agents, managed, outside, env, problems)
    return merge_fork_sessions(
        agents, merged[: len(managed)], merged[len(managed) :], env, problems
    )


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    sessions = commands.add_parser("sessions", help="list local sessions and their state")
    sessions.add_argument("--config", type=Path, help="sync config to load")
    sessions.add_argument("--json", action="store_true", help="print one JSON document")
    sessions.add_argument(
        "--recorded",
        action="store_true",
        help="with --json, list every session whose ID Slime Mold recorded, ended ones included (refuses --config)",
    )
    attach = commands.add_parser(
        "attach",
        help="attach to a session's tmux session, starting a configured agent that is not running",
    )
    attach.add_argument(
        "name",
        nargs="?",
        help="agent, project or Callboard handle name; without it, pick from a menu",
    )
    attach.add_argument("--config", type=Path, help="sync config to load")
    attach.add_argument(
        "--fork",
        action="store_true",
        help="attach to a copy of the named agent instead, making it if none is open",
    )
    attach.add_argument(
        "--new", action="store_true", help="with --fork, make another copy even if one is open"
    )
    attach.add_argument(
        "--side",
        action="store_true",
        help="open a fresh side session of the named agent instead",
    )
    attach.add_argument(
        "--topic",
        help="with --side, short topic for the side session",
    )


def config_path(args: argparse.Namespace, env: Mapping[str, str]) -> Path:
    home = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    chosen: Path | None = args.config
    return chosen or home / "slimemold/config.toml"


def configured_agents(args: argparse.Namespace, env: Mapping[str, str]) -> list[Agent]:
    return load_agents(
        load_settings(
            config_path(args, env), account_home=service_policy.account_home(env)
        ).agents_dir
    )


def run_recorded(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    if not args.json or args.config is not None:
        reason = "--recorded needs --json and takes no --config"
        print(f"slimemold sessions: {reason}", file=sys.stderr)
        return 2
    root = state_home(env)
    if root is None:
        print("slimemold sessions: the state home must be an absolute path", file=sys.stderr)
        return 1
    reporter = partial(reporter_answer, command)
    print(json.dumps(recorded_sessions.document(clock_directory(root), reporter, env=env)))
    return 0


def run_sessions(args: argparse.Namespace) -> int:
    if args.recorded:
        return run_recorded(args, os.environ)
    try:
        listed, problems = session_listing(configured_agents(args, os.environ), os.environ, command)
    except (OSError, ValueError) as exc:
        print(f"slimemold sessions: {exc}", file=sys.stderr)
        return 1
    if args.json:
        document = {
            "schema_version": 1,
            "sessions": [asdict(item) for item in listed],
            "problems": problems,
        }
        print(json.dumps(document))
        return 0
    print("\n".join(table(listed, time.time())))
    print_problems(problems)
    return 0


def print_problems(problems: Sequence[str]) -> None:
    for problem in problems:
        print(f"problem: {shown(problem)}", file=sys.stderr)


def refusal(listed: Sequence[Row], name: str) -> str:
    found = next((item for item in listed if item.name == name), None)
    if found is None:
        return f"no session is named {name!r}"
    if found.attachable is None:
        return f"cannot verify a tmux session for {name}"
    return f"{name} has no tmux session"


def asked(prompt: str) -> str | None:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def confirmed(item: Row) -> ToStart | None:
    answer = asked(f"{shown(item.name)} is not running. Start it and attach? [y/N] ")
    if answer is None or answer.lower() not in ("y", "yes"):
        print(f"slimemold attach: {shown(item.name)} was not started", file=sys.stderr)
        return None
    return ToStart(item.name)


def offered_table(offered: Sequence[Row], startable: Sequence[Row], now: float) -> list[str]:
    names = {shown(item.name) for item in offered}
    return table(offered, now, show_ids=len(names) < len(offered), startable=startable)


def settled(chosen: Row, startable: Sequence[Row]) -> Row | ToStart | None:
    return confirmed(chosen) if chosen in startable else chosen


def picked(open_now: Sequence[Row], startable: Sequence[Row], now: float) -> Row | ToStart | None:
    offered = [*open_now, *startable]
    lines = offered_table(offered, startable, now)
    print("\n".join(f"{'' if n == 0 else n:>3}  {line}" for n, line in enumerate(lines)))
    answer = asked("attach to (number): ")
    if answer is None:
        return None
    plain = answer.isascii() and answer.isdigit() and len(answer) <= MENU_DIGITS
    if not plain or not 0 < int(answer) <= len(offered):
        print(f"slimemold attach: {answer!r} is not a number on the list", file=sys.stderr)
        return None
    return settled(offered[int(answer) - 1], startable)


def picked_live(
    open_now: Sequence[Row], startable: Sequence[Row], now: float
) -> Row | ToStart | None:
    offered = [
        item
        for item in (*open_now, *startable)
        if item.managed or item.side_of is not None or item.fork_of is not None
    ]
    if not offered:
        print(
            "slimemold attach: no session to pick from; name one to attach to it", file=sys.stderr
        )
        return None
    head, *lines = offered_table(offered, startable, now)
    tags = [START_TAG if item in startable else "" for item in offered]
    items = [
        attach_picker.Item(n, shown(item.name), f"{tag:<{len(START_TAG)}}  {line}")
        for n, (item, tag, line) in enumerate(zip(offered, tags, lines, strict=True))
    ]
    found = attach_picker.pick(
        items, f"{'':<{len(START_TAG)}}  {head}", sys.stdin.fileno(), sys.stdout.fileno()
    )
    if found is None:
        return None
    return settled(offered[found.key], startable)


def can_start(item: Row) -> bool:
    return (
        item.managed
        and item.task is None
        and item.side_of is None
        and item.fork_of is None
        and item.state == NOT_RUNNING
    )


def choice(listed: Sequence[Row], name: str | None) -> Row | ToStart | None:
    open_now = [item for item in listed if item.attachable]
    if name is not None:
        named = next((item for item in open_now if item.name == name), None)
        if named is not None:
            return named
        if any(item.name == name and can_start(item) for item in listed):
            return ToStart(name)
        print(f"slimemold attach: {refusal(listed, name)}", file=sys.stderr)
        return None
    return menu_choice(open_now, [item for item in listed if can_start(item)])


def menu_choice(open_now: Sequence[Row], startable: Sequence[Row]) -> Row | ToStart | None:
    if not open_now and not startable:
        print("slimemold attach: no verified attachable session", file=sys.stderr)
        return None
    if not sys.stdin.isatty():
        print("slimemold attach: name a session, or run it in a terminal", file=sys.stderr)
        return None
    if attach_picker.usable(os.environ, sys.stdin, sys.stdout):
        return picked_live(open_now, startable, time.time())
    return picked(open_now, startable, time.time())


def place(name: str, before: Seen, now: Seen) -> tuple[str, str] | str:
    was = before.bound.get(name) if before.bound else None
    if now.bound is None:
        return UNCHECKED
    binding = now.bound.get(name)
    if binding is None or binding != was or binding.target is None:
        return CHANGED
    shown_session, _ = tmux_session(binding, before.panes, before.table)
    session, reach = tmux_session(binding, now.panes, now.table)
    if reach is None:
        return UNCHECKED
    return (binding.target.socket, session) if session and session == shown_session else CHANGED


def local_report(record: Record, process: Record, hostname: str) -> bool:
    label = record.get("remoteHost")
    if label is None:
        return "remoteHost" in record
    if not isinstance(label, str):
        return False
    user, _, host = label.rpartition("@")
    short = hostname.partition(".")[0]
    return bool(
        user
        and label.isprintable()
        and short.lower() not in ("", "localhost")
        and host == short
        and text(process, "host") == hostname
    )


def native_target(tmux: Record) -> Target | None:
    socket, session, pane = (text(tmux, key) for key in ("socket", "sessionName", "pane"))
    if (
        not socket
        or not socket.isprintable()
        or not Path(socket).is_absolute()
        or not session
        or not session.isprintable()
        or not pane
        or re.fullmatch(r"%[0-9]+", pane) is None
    ):
        return None
    return Target(socket, session, pane)


def native_binding(harness: str, route: str, record: Record, hostname: str) -> Binding | None:
    process = part(record, "process")
    if record.get("running") is not True or not local_report(record, process, hostname):
        return None
    pin = reported_process(process)
    if pin is None:
        return None
    return Binding(harness, route, native_target(part(record, "tmux")), *pin)


def reported_process(process: Record) -> tuple[int, str] | None:
    pid, started = process.get("pid"), text(process, "startedAt")
    if type(pid) is not int or pid <= 0 or started is None:
        return None
    return pid, started


def same_pane(place: Target | None, sock: str | None, pane: str | None) -> bool:
    return (
        place is not None
        and place.pane == pane
        and sock is not None
        and sock.isprintable()
        and Path(sock).is_absolute()
        and os.path.realpath(place.socket) == os.path.realpath(sock)
    )


def overlaps_binding(
    binding: Binding, bound: Mapping[str, Binding], *, reported_tmux: Record | None = None
) -> bool:
    sock = binding.target.socket if binding.target else text(reported_tmux or {}, "socket")
    pane = binding.target.pane if binding.target else text(reported_tmux or {}, "pane")
    return binding.session_id in bound or any(
        item.session_id == binding.session_id
        or item.owner == binding.owner
        or same_pane(item.target, sock, pane)
        for item in bound.values()
    )


def aware_time(value: str | None) -> datetime | None:
    try:
        stamp = None if value is None else datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp is not None and stamp.tzinfo is not None else None


def claims_process(record: Record, identity: tuple[int, datetime]) -> bool:
    process = part(record, "process")
    pid = process.get("pid")
    if type(pid) is not int or pid != identity[0] or record.get("running") is False:
        return False
    started = aware_time(text(process, "startedAt"))
    return started is None or started == identity[1]


def route_matches(record: Record, target: Target | None) -> bool:
    tmux = record.get("tmux")
    return tmux is None or (
        target is not None
        and target.session.isprintable()
        and isinstance(tmux, dict)
        and tmux.get("sessionName") in (None, target.session)
        and same_pane(target, text(tmux, "socket"), text(tmux, "pane"))
    )


def process_ended(binding: Binding, table: Table, own: int) -> bool:
    return (
        own in table
        and process_identity(binding) is not None
        and not process_matches(binding, table)
    )


def verified_record(
    binding: Binding,
    bound: Mapping[str, Binding],
    table: Table,
    reported: Reported,
    hostname: str,
) -> Record | None:
    identity = process_identity(binding)
    if not binding.session_id or identity is None or not process_matches(binding, table):
        return None
    sharing = sum(
        item.session_id == binding.session_id or item.owner == binding.owner
        for item in bound.values()
    )
    matches = [
        record
        for (_, sid), records in reported.items()
        for record in records
        if sid == binding.session_id or claims_process(record, identity)
    ]
    if sharing != 1 or len(matches) != 1:
        return None
    record = matches[0]
    native = native_binding(binding.harness, binding.session_id, record, hostname)
    if (
        record.get("agent") != binding.harness
        or text(part(record, "session"), "id") != binding.session_id
        or native is None
        or process_identity(native) != identity
        or not route_matches(record, binding.target)
    ):
        return None
    return record


def native_sessions(reported: Reported, hostname: str) -> list[tuple[str, Binding, Record]]:
    return [
        (route, binding, record)
        for (harness, route), items in reported.items()
        for record in items
        if (binding := native_binding(harness, route, record, hostname)) is not None
    ]


def local_handles(env: Mapping[str, str], reserved: set[str]) -> tuple[dict[str, str], list[str]]:
    try:
        roster = callboard_routes.snapshot(env)
    except (OSError, ValueError) as exc:
        return {}, [str(exc)]
    if roster is None:
        return {}, []
    counts = Counter(roster.routes.values())
    return {
        route: handle
        for handle, route in roster.routes.items()
        if handle not in reserved and counts[route] == 1
    }, []


def unmanaged_row(
    candidate: tuple[str, Binding, Record],
    handle: str | None,
    seen: Seen,
    *,
    unique: bool,
) -> Unmanaged:
    route, binding, record = candidate
    name = handle or (binding.target.session if binding.target else route)
    session, reach = tmux_session(binding, seen.panes, seen.table)
    if binding.target is None and record.get("tmux") is None:
        reach = False
    row = reported_row(name, binding, record, reach if unique else None, managed=False)
    return Unmanaged(row, binding, session, handle, unique)


def reported_binding(
    name: str, route: str, run: Run, *, rechecking: bool = False
) -> Binding | None:
    reported, problems = reported_sessions(run)
    if problems:
        problem = shown(problems[0][:DIAGNOSTIC_CHARS])
        raise ValueError(
            f"cannot verify a session for {name!r}: incomplete session report: {problem}"
        )
    matches = [
        (harness, record)
        for (harness, sid), items in reported.items()
        if sid == route
        for record in items
        if record.get("running") is not False
    ]
    if not matches and not rechecking:
        raise attach_routing.NoSession(
            f"{attach_routing.no_session(name)}: nothing running is reported for its Callboard handle"
        )
    if len(matches) != 1:
        return None
    harness, record = matches[0]
    hostname = socket.gethostname()
    binding = native_binding(harness, route, record, hostname)
    identity = process_identity(binding) if binding is not None else None
    if (
        identity is None
        or sum(
            process_identity(item) == identity for _, item, _ in native_sessions(reported, hostname)
        )
        != 1
    ):
        return None
    return binding


def native_place(name: str, binding: Binding, run: Run) -> tuple[str, str] | None:
    if binding.target is None:
        return None
    socket = binding.target.socket
    listed, problem = panes_on(socket, run)
    if problem is not None:
        raise ValueError(
            f"cannot verify a tmux session for {name!r}: {shown(problem[:DIAGNOSTIC_CHARS])}"
        )
    session, _ = tmux_session(binding, {socket: listed}, processes())
    return (socket, session) if session is not None else None


def verified_unmanaged_target(
    name: str,
    route: str,
    env: Mapping[str, str],
    run: Run,
    *,
    expected: Unmanaged | None = None,
) -> tuple[str, str]:
    binding = reported_binding(name, route, run, rechecking=expected is not None)
    if binding is None or (chosen := native_place(name, binding, run)) is None:
        raise ValueError(f"cannot verify a tmux session for {name!r}")
    if expected is not None and (binding, chosen[1]) != (expected.binding, expected.tmux_id):
        raise ValueError(f"{name!r} {CHANGED}; run it again")
    if reported_binding(name, route, run, rechecking=True) != binding:
        raise ValueError(f"the session for {name!r} changed while checking; run it again")
    store = binding_store(env)
    try:
        bound = bound_sessions(store, retry=True)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError(f"cannot verify {name!r}: Bellhop bindings unavailable") from exc
    named = expected is None or expected.handle is not None

    def managed(bound: Mapping[str, Binding]) -> bool:
        return (named and name in bound) or overlaps_binding(binding, bound)

    if managed(bound):
        raise ValueError(f"{name!r} does not identify an unmanaged session")
    if native_place(name, binding, run) != chosen:
        raise ValueError(f"the tmux session for {name!r} changed while checking; run it again")
    try:
        now_managed = managed(bound_sessions(store, retry=True))
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError(f"cannot verify {name!r}: Bellhop bindings unavailable") from exc
    if now_managed:
        raise ValueError(f"Bellhop bindings changed while checking {name!r}; run it again")
    return chosen


def unmanaged_target(
    name: str, env: Mapping[str, str], run: Run, *, expected: Unmanaged | None = None
) -> tuple[str, str]:
    roster = callboard_routes.snapshot(env) if valid_name(name) else None
    route = roster.routes.get(name) if roster is not None else None
    if expected is not None and route != expected.binding.session_id:
        raise ValueError(f"{name!r} {CHANGED}; run it again")
    if roster is None or route is None:
        raise attach_routing.NoSession(attach_routing.no_session(name))
    if roster.sole_route(name) is None:
        raise ValueError(f"{name!r} does not have a unique Callboard route")
    chosen = verified_unmanaged_target(name, route, env, run, expected=expected)
    if not roster.still_routes(name):
        raise ValueError(f"Callboard handles changed while checking {name!r}; run it again")
    return chosen


def menu_target(item: Unmanaged, env: Mapping[str, str], run: Run) -> tuple[str, str]:
    if item.handle is not None:
        return unmanaged_target(item.handle, env, run, expected=item)
    route = item.binding.session_id
    if route is None:
        raise ValueError(f"{item.row.name!r} {UNCHECKED}; run it again")
    return verified_unmanaged_target(item.row.name, route, env, run, expected=item)


def _side_target(name: str, env: Mapping[str, str]) -> SidePlace | None:
    live_side = side_records.find_live_side(name, env)
    if live_side is None:
        return None
    return SidePlace((live_side.record.socket, f"={live_side.pane.session}"))


def _fork_target(name: str, env: Mapping[str, str]) -> SidePlace | None:
    live_fork = fork_start.find_live_fork(name, env)
    if live_fork is None:
        return None
    return SidePlace((live_fork.record.socket, f"={live_fork.pane.session}"))


def _auxiliary_place(
    chosen: Row, live: side_records.LiveSide | fork_start.LiveFork | None
) -> SidePlace | None:
    if (
        live is not None
        and chosen.tmux is not None
        and (live.record.socket, live.pane.pane) == (chosen.tmux.socket, chosen.tmux.pane)
    ):
        return SidePlace((live.record.socket, f"={live.pane.session}"))
    print(f"slimemold attach: {chosen.name} {CHANGED}; run it again", file=sys.stderr)
    return None


def _resolve_chosen(
    chosen: Row | ToStart,
    name: str | None,
    view: Inventory,
    env: Mapping[str, str],
    run: Run,
) -> Place | SidePlace | ToStart | None:
    if isinstance(chosen, ToStart):
        return chosen
    if chosen.side_of is not None:
        return _auxiliary_place(chosen, side_records.find_live_side(chosen.name, env))
    outside = next((item for item in view.unmanaged if item.row is chosen), None)
    if outside is not None:
        return menu_target(outside, env, run)
    if chosen.fork_of is not None or not chosen.managed:
        return _auxiliary_place(chosen, fork_start.find_live_fork(chosen.name, env))
    found = place(chosen.name, view.seen, view.seen if name is not None else looked(env, run)[0])
    if isinstance(found, str):
        print(f"slimemold attach: {chosen.name} {found}; run it again", file=sys.stderr)
        return None
    return found


def attachment(
    args: argparse.Namespace,
    name: str | None,
    env: Mapping[str, str],
    run: Run,
    agents: Sequence[Agent] | None = None,
) -> Place | SidePlace | ToStart | None:
    if agents is None:
        agents = configured_agents(args, env)
    if name is not None:
        seen, problems = looked(env, run)
        view = Inventory(seen, rows(agents, seen, {}), [], problems)
        listed, all_problems = view.rows(), view.problems
    else:
        view = observed(agents, env, run, retry=True)
        merged, all_problems = merge_side_sessions(
            agents, view.managed, [item.row for item in view.unmanaged], env, view.problems
        )
        listed, all_problems = merge_fork_sessions(
            agents,
            merged[: len(view.managed)],
            merged[len(view.managed) :],
            env,
            all_problems,
        )
        print_problems(all_problems)
    chosen = choice(listed, name)
    if chosen is None:
        if name is not None:
            print_problems(all_problems)
        return None
    return _resolve_chosen(chosen, name, view, env, run)


def bound_target(
    name: str, env: Mapping[str, str], wait: float
) -> tuple[Binding, Target, str | None] | None:
    try:
        found = bound_with_cause(binding_store(env), name, wait)
    except (OSError, ValueError, sqlite3.Error):
        return None
    if found is None or found[0].target is None:
        return None
    return found[0], found[0].target, found[1]


def process_table(left: Callable[[], float]) -> Table | None:
    if (wait := left()) <= 0:
        return None
    try:
        return processes(timeout=min(PROCESS_TIMEOUT, wait))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def verified_start(
    name: str, env: Mapping[str, str], run: TimedRun, left: Callable[[], float]
) -> Verified | None:
    if (wait := left()) <= 0:
        return None
    found = bound_target(name, env, min(1.0, wait))
    if found is None or (wait := left()) <= 0:
        return None
    binding, place, cause = found
    listed, _ = panes_on(place.socket, partial(run, timeout=min(STATE_TIMEOUT, wait)))
    running = process_table(left)
    if running is None:
        return None
    session, reach = tmux_session(binding, {place.socket: listed}, running)
    if session is not None:
        config_home = Path(
            env.get("XDG_CONFIG_HOME") or service_policy.account_home(env) / ".config"
        )
        cause = start_record.resolve_cause(
            service_policy.start_state_dir(config_home / "slimemold/config.toml", env),
            name,
            cause,
            session_id=session,
        )
    return Verified((place.socket, session), cause) if reach and session else None


def attach_opened(opened: Opened | int) -> int:
    if isinstance(opened, int):
        return opened
    print(opened.line, flush=True)
    # Without -E, tmux copies the caller's SSH_AUTH_SOCK into the session.
    return attach_to(opened.place, opened.tmux, ("-E", *saying(opened.line)))


def _flag_misuse(args: argparse.Namespace) -> str | None:
    if args.side and (args.fork or args.new):
        return "--side cannot be used with --fork or --new"
    if args.topic is not None and not args.side:
        return "--topic needs --side"
    if args.side and (args.name is None or args.config is not None):
        return "--side needs an agent's name and takes no --config"
    if (args.fork or args.new) and (not args.fork or args.name is None or args.config is not None):
        return "--fork needs an agent's name and takes no --config; --new needs --fork"
    return None


def attach_fork(args: argparse.Namespace, fork: ForkAgent) -> int:
    return attach_opened(fork(args.name, args.new))


def attach_side(args: argparse.Namespace, side: SideAgent) -> int:
    return attach_opened(side(args.name, args.topic))


def _special_attach(args: argparse.Namespace, fork: ForkAgent, side: SideAgent) -> int | None:
    if args.side:
        return attach_side(args, side)
    if args.fork or args.new:
        return attach_fork(args, fork)
    return None


def _named_lookup(name: str, env: Mapping[str, str]) -> tuple[Place | SidePlace | None, str, bool]:
    found = _side_target(name, env) or _fork_target(name, env)
    if found is not None:
        return found, "", False
    try:
        return unmanaged_target(name, env, command), "", False
    except attach_routing.NoSession as exc:
        return None, str(exc), True
    except ValueError as exc:
        return None, str(exc), False


def _resolve_plain(
    args: argparse.Namespace, env: Mapping[str, str]
) -> tuple[Sequence[Agent], str, Place | SidePlace | None]:
    agents = configured_agents(args, env)
    names = [agent.name for agent in agents]
    name: str = args.name
    if name in names:
        return agents, name, None
    found, miss, unknown = _named_lookup(name, env)
    if found is not None:
        return agents, name, found
    return (
        agents,
        attach_routing.plain_miss(name, miss, unknown, names, config_path(args, env)),
        None,
    )


def _attach_choice(
    args: argparse.Namespace, fork: ForkAgent, side: SideAgent
) -> tuple[Place | SidePlace | ToStart | None, int | None]:
    env = os.environ
    agents: Sequence[Agent] | None = None
    chosen: Place | SidePlace | ToStart | None = None
    name = args.name
    if name is not None and not (args.side or args.fork):
        try:
            agents, name, chosen = _resolve_plain(args, env)
        except attach_routing.Failed as stop:
            print(f"slimemold attach: {stop.message}", file=sys.stderr)
            return None, stop.code
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"slimemold attach: {exc}", file=sys.stderr)
            return None, 1
    if chosen is None:
        if (special := _special_attach(args, fork, side)) is not None:
            return None, special
        try:
            chosen = attachment(args, name, env, command, agents)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"slimemold attach: {exc}", file=sys.stderr)
            return None, 1
    return chosen, None


def _settled(chosen: Place | SidePlace | ToStart, start: StartAgent) -> int:
    if isinstance(chosen, SidePlace):
        return attach_to(chosen.place, then=("-E",))
    if isinstance(chosen, ToStart):
        agent = chosen.agent
        outcome = start(agent, lambda left: verified_start(agent, os.environ, command, left))
        if isinstance(outcome, int):
            return outcome
        return attach_to(outcome)
    return attach_to(chosen)


def run_attach(
    args: argparse.Namespace,
    start: StartAgent,
    fork: ForkAgent,
    side: SideAgent,
) -> int:
    if (reason := _flag_misuse(args)) is not None:
        print(f"slimemold attach: {reason}", file=sys.stderr)
        return 2
    chosen, code = _attach_choice(args, fork, side)
    if code is not None:
        return code
    if chosen is None:
        return 1
    return _settled(chosen, start)


def saying(line: str) -> tuple[str, ...]:
    return (";", "display-message", "-d", LINE_MILLISECONDS, line.replace("#", "##"))


def attach_to(place: Place, program: str = "tmux", then: Sequence[str] = ()) -> int:
    socket, session = place
    try:
        os.execvp(program, ["tmux", "-S", socket, "attach-session", "-t", session, *then])  # noqa: S606
    except OSError as exc:
        print(f"slimemold attach: tmux did not start: {exc}", file=sys.stderr)
    return 1
