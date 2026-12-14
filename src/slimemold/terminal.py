import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from slimemold.bindings import binding_db, binding_store
from slimemold.layout import Agent, load_agents
from slimemold.sync import load_settings

PROTOCOL = 1
STATE_TIMEOUT = 10
NOT_RUNNING, UNKNOWN, AMBIGUOUS = "not running", "unknown", "ambiguous"
Run = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
Bound = Mapping[str, Sequence[tuple[str, str]]]
Reported = Mapping[tuple[str, str], Mapping[str, object]]


@dataclass(frozen=True)
class Row:
    name: str
    harness: str
    state: str
    attachable: bool
    session_id: str | None = None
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


def row(agent: Agent, bound: Bound, reported: Reported, tmux: frozenset[str]) -> Row:
    sessions = bound.get(agent.name, ())
    attachable = agent.name in tmux
    if len(sessions) != 1:
        state = AMBIGUOUS if sessions else NOT_RUNNING
        return Row(agent.name, agent.harness, state, attachable)
    harness, session_id = sessions[0]
    record = reported.get((harness, session_id))
    if record is None:
        return Row(agent.name, harness, UNKNOWN, attachable, session_id)
    session, activity = part(record, "session"), part(record, "activity")
    percent = activity.get("contextPercent")
    return Row(
        agent.name,
        harness,
        text(record, "phase") or UNKNOWN,
        attachable,
        session_id,
        text(record, "observedAt"),
        text(session, "title"),
        text(session, "model"),
        text(activity, "tool"),
        text(activity, "problem"),
        percent if type(percent) is int else None,
    )


def rows(
    agents: Sequence[Agent], bound: Bound, reported: Reported, tmux: frozenset[str]
) -> list[Row]:
    return [row(agent, bound, reported, tmux) for agent in sorted(agents, key=lambda a: a.name)]


def decoded(printed: str) -> tuple[dict[tuple[str, str], Mapping[str, object]], list[str]]:
    try:
        envelope = json.loads(printed)
    except ValueError:
        return {}, ["the session reporter did not print JSON"]
    if not isinstance(envelope, dict) or envelope.get("protocol") != PROTOCOL:
        return {}, [f"the session reporter does not speak protocol {PROTOCOL}"]
    listed = envelope.get("sessions")
    problems = envelope.get("problems")
    found: dict[tuple[str, str], Mapping[str, object]] = {
        (agent, session_id): record
        for record in (listed if isinstance(listed, list) else [])
        if isinstance(record, dict) and record.get("protocol") == PROTOCOL
        for agent, session_id in [(record.get("agent"), part(record, "session").get("id"))]
        if isinstance(agent, str) and isinstance(session_id, str)
    }
    return found, [str(problem) for problem in (problems if isinstance(problems, list) else [])]


def reported_sessions(
    run: Run,
) -> tuple[dict[tuple[str, str], Mapping[str, object]], list[str]]:
    try:
        result = run(["hooklinesinker", "sessions", "--json"])
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, [f"session states unavailable: {exc}"]
    found, problems = decoded(result.stdout)
    if result.returncode != 0:
        problems.append(f"the session reporter exited {result.returncode}")
    return found, problems


def tmux_sessions(run: Run) -> frozenset[str]:
    try:
        result = run(["tmux", "list-sessions", "-F", "#{session_name}"])
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(result.stdout.split("\n")) - {""} if result.returncode == 0 else frozenset()


def bound_sessions(store: Path) -> dict[str, list[tuple[str, str]]]:
    with binding_db(store) as db:
        found = db.execute(
            "SELECT agent, harness, session_id FROM bindings WHERE state='live'"
        ).fetchall()
    bound: dict[str, list[tuple[str, str]]] = {}
    for agent, harness, session_id in found:
        if all(isinstance(value, str) for value in (agent, harness, session_id)):
            bound.setdefault(agent, []).append((harness, session_id))
    return bound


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


def table(listed: Sequence[Row], now: float) -> list[str]:
    cells = [
        (
            item.name,
            item.harness,
            item.state if item.problem is None else f"{item.state} ({item.problem})",
            age(item.observed_at, now),
            "" if item.context_percent is None else f"{item.context_percent}%",
            "yes" if item.attachable else "",
            item.title or "",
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


def observed(config: Path, env: Mapping[str, str], run: Run) -> tuple[list[Row], list[str]]:
    agents = load_agents(load_settings(config).agents_dir)
    problems: list[str] = []
    try:
        bound: Bound = bound_sessions(binding_store(env))
    except (OSError, ValueError, sqlite3.Error) as exc:
        bound = {}
        problems.append(f"bindings unavailable: {exc}")
    reported, noted = reported_sessions(run)
    return rows(agents, bound, reported, tmux_sessions(run)), [*problems, *noted]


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
        listed, problems = observed(config_path(args, os.environ), os.environ, command)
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
        print(f"problem: {problem}", file=sys.stderr)
    return 0


def chosen(listed: Sequence[Row], answer: str) -> Row | None:
    by_name = {item.name: item for item in listed}
    if answer in by_name:
        return by_name[answer]
    return listed[int(answer) - 1] if answer.isdigit() and 0 < int(answer) <= len(listed) else None


def run_attach(args: argparse.Namespace) -> int:
    try:
        listed, _ = observed(config_path(args, os.environ), os.environ, command)
    except (OSError, ValueError) as exc:
        print(f"slimemold attach: {exc}", file=sys.stderr)
        return 1
    open_now = [item for item in listed if item.attachable]
    answer: str | None = args.name
    if answer is None:
        if not open_now:
            print("slimemold attach: no session has a tmux session", file=sys.stderr)
            return 1
        if not sys.stdin.isatty():
            print("slimemold attach: name a session, or run it in a terminal", file=sys.stderr)
            return 1
        lines = table(open_now, time.time())
        print("\n".join(f"{'' if n == 0 else n:>3}  {line}" for n, line in enumerate(lines)))
        answer = input("attach to (number or name): ").strip()
    picked = chosen(open_now, answer)
    if picked is None:
        print(f"slimemold attach: no tmux session for {answer!r}", file=sys.stderr)
        return 1
    os.execvp("tmux", ["tmux", "attach-session", "-t", f"={picked.name}"])  # noqa: S606
