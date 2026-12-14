import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from slimemold.bindings import binding_store
from slimemold.layout import Agent, load_agents
from slimemold.leftover_sessions import readable_store, store_version
from slimemold.self_exit import Process, ancestors, processes
from slimemold.sync import load_settings

PROTOCOL = 1
STATE_TIMEOUT = 10
MENU_DIGITS = 4
NOT_RUNNING, UNKNOWN = "not running", "unknown"
CHANGED, UNCHECKED = "changed while you chose", "could not be checked again"
PANE_FORMAT = "#{pane_id} #{pane_pid} #{session_id} #{session_name}"
Run = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
Record = Mapping[str, object]
Reported = Mapping[tuple[str, str], Sequence[Record]]
Table = Mapping[int, Process]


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


def same_generation(binding: Binding, pane: Pane, table: Table) -> bool:
    process = table.get(binding.owner) if binding.owner is not None else None
    if process is None or binding.owner is None or binding.started_at is None:
        return False
    try:
        if datetime.fromisoformat(binding.started_at) != process.start:
            return False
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
    session, activity = part(record, "session"), part(record, "activity")
    percent = activity.get("contextPercent")
    return Row(
        agent.name,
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


def decoded(printed: str) -> tuple[dict[tuple[str, str], list[Record]], list[str]]:
    try:
        envelope = json.loads(printed)
    except ValueError:
        return {}, ["the session reporter did not print JSON"]
    if not isinstance(envelope, dict) or not speaks(envelope):
        return {}, [f"the session reporter does not speak protocol {PROTOCOL}"]
    listed, problems = envelope.get("sessions"), envelope.get("problems", [])
    if not isinstance(listed, list) or not isinstance(problems, list):
        return {}, ["the session reporter's answer has an unexpected shape"]
    found: dict[tuple[str, str], list[Record]] = {}
    for record in listed:
        if not isinstance(record, dict) or not speaks(record):
            continue
        agent, session_id = record.get("agent"), part(record, "session").get("id")
        if isinstance(agent, str) and isinstance(session_id, str):
            found.setdefault((agent, session_id), []).append(record)
    return found, [said(problem) for problem in problems]


def reported_sessions(run: Run) -> tuple[dict[tuple[str, str], list[Record]], list[str]]:
    try:
        result = run(["hooklinesinker", "sessions", "--json"])
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, [f"session states unavailable: {exc}"]
    found, problems = decoded(result.stdout)
    if result.returncode != 0:
        problems.append(f"the session reporter exited {result.returncode}")
    return found, problems


def panes_on(socket: str, run: Run) -> tuple[Listed, str | None]:
    try:
        result = run(["tmux", "-S", socket, "list-panes", "-a", "-F", PANE_FORMAT])
    except (OSError, subprocess.SubprocessError) as exc:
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


def tmux_panes(bound: Mapping[str, Binding], run: Run) -> tuple[dict[str, Listed], list[str]]:
    sockets = sorted({binding.target.socket for binding in bound.values() if binding.target})
    read = {socket: panes_on(socket, run) for socket in sockets}
    return (
        {socket: panes for socket, (panes, _) in read.items()},
        [problem for _, problem in read.values() if problem],
    )


def bound_sessions(store: Path) -> dict[str, Binding]:
    with readable_store(store) as (source, readable, immutable):
        uri = readable.absolute().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only = ON")
            if db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() != ("3",):
                raise ValueError("unsupported Bellhop binding schema")
            found = db.execute(
                "SELECT agent, harness, session_id, tmux_target, "
                "CASE WHEN harness='codex' THEN app_server_pid ELSE pid END, process_started_at "
                "FROM bindings WHERE state='live'"
            ).fetchall()
        if store_version(store) != source:
            raise ValueError("Bellhop database changed while it was read")
    names = [agent for agent, *_ in found]
    typed = all(isinstance(value, str) for line in found for value in line[:2])
    if not typed or len(set(names)) != len(names):
        raise ValueError("unexpected Bellhop binding")
    return {
        agent: Binding(
            harness,
            session_id if isinstance(session_id, str) else None,
            target(place),
            owner if type(owner) is int else None,
            started if isinstance(started, str) else None,
        )
        for agent, harness, session_id, place, owner, started in found
    }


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


def table(listed: Sequence[Row], now: float) -> list[str]:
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
                reach[item.attachable],
                item.title or "",
            )
        )
        for item in listed
    ]
    head = ("SESSION", "HARNESS", "STATE", "SINCE", "CONTEXT", "TMUX", "TITLE")
    widths = [max(len(line[column]) for line in (head, *cells)) for column in range(len(head))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in (head, *cells)
    ]


def command(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        list(argv), capture_output=True, text=True, timeout=STATE_TIMEOUT, check=False
    )


def looked(env: Mapping[str, str], run: Run) -> tuple[Seen, list[str]]:
    problems: list[str] = []
    bound: dict[str, Binding] | None
    try:
        bound = bound_sessions(binding_store(env))
    except (OSError, ValueError, sqlite3.Error) as exc:
        bound = None
        problems.append(f"bindings unavailable: {exc}")
    panes, noted = tmux_panes(bound or {}, run)
    try:
        running: Table = processes()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        running = {}
        noted.append(f"processes unavailable: {exc}")
    return Seen(bound, panes, running), [*problems, *noted]


def observed(
    config: Path, env: Mapping[str, str], run: Run, *, states: bool = True
) -> tuple[list[Row], Seen, list[str]]:
    agents = load_agents(load_settings(config).agents_dir)
    seen, problems = looked(env, run)
    reported, heard = reported_sessions(run) if states else ({}, [])
    return rows(agents, seen, reported), seen, [*problems, *heard]


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    sessions = commands.add_parser("sessions", help="list the fleet's sessions and their state")
    sessions.add_argument("--config", type=Path, help="sync config to load")
    sessions.add_argument("--json", action="store_true", help="print one JSON document")
    attach = commands.add_parser("attach", help="attach to a session's tmux session")
    attach.add_argument(
        "name", nargs="?", help="session to attach to; without it, pick from a menu"
    )
    attach.add_argument("--config", type=Path, help="sync config to load")


def config_path(args: argparse.Namespace, env: Mapping[str, str]) -> Path:
    home = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    chosen: Path | None = args.config
    return chosen or home / "slimemold/config.toml"


def run_sessions(args: argparse.Namespace) -> int:
    try:
        listed, _, problems = observed(config_path(args, os.environ), os.environ, command)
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
    for problem in problems:
        print(f"problem: {shown(problem)}", file=sys.stderr)
    return 0


def refusal(listed: Sequence[Row], name: str) -> str:
    found = next((item for item in listed if item.name == name), None)
    if found is None:
        return f"no session is named {name!r}"
    if found.attachable is None:
        return f"cannot verify a tmux session for {name}"
    return f"{name} has no tmux session"


def picked(open_now: Sequence[Row], now: float) -> Row | None:
    lines = table(open_now, now)
    print("\n".join(f"{'' if n == 0 else n:>3}  {line}" for n, line in enumerate(lines)))
    try:
        answer = input("attach to (number): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    plain = answer.isascii() and answer.isdigit() and len(answer) <= MENU_DIGITS
    if not plain or not 0 < int(answer) <= len(open_now):
        print(f"slimemold attach: {answer!r} is not a number on the list", file=sys.stderr)
        return None
    return open_now[int(answer) - 1]


def choice(listed: Sequence[Row], name: str | None) -> Row | None:
    open_now = [item for item in listed if item.attachable]
    if name is not None:
        named = next((item for item in open_now if item.name == name), None)
        if named is None:
            print(f"slimemold attach: {refusal(listed, name)}", file=sys.stderr)
        return named
    if not open_now:
        print("slimemold attach: no session has a tmux session", file=sys.stderr)
        return None
    if not sys.stdin.isatty():
        print("slimemold attach: name a session, or run it in a terminal", file=sys.stderr)
        return None
    return picked(open_now, time.time())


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


def run_attach(args: argparse.Namespace) -> int:
    name: str | None = args.name
    try:
        listed, seen, problems = observed(
            config_path(args, os.environ), os.environ, command, states=name is None
        )
    except (OSError, ValueError) as exc:
        print(f"slimemold attach: {exc}", file=sys.stderr)
        return 1
    chosen = choice(listed, name)
    if chosen is None:
        for problem in problems:
            print(f"problem: {shown(problem)}", file=sys.stderr)
        return 1
    found = place(chosen.name, seen, seen if name is not None else looked(os.environ, command)[0])
    if isinstance(found, str):
        print(f"slimemold attach: {chosen.name} {found}; run it again", file=sys.stderr)
        return 1
    socket, session = found
    try:
        os.execvp("tmux", ["tmux", "-S", socket, "attach-session", "-t", session])  # noqa: S606
    except OSError as exc:
        print(f"slimemold attach: tmux did not start: {exc}", file=sys.stderr)
    return 1
