import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast

from slimemold import service_policy, terminal
from slimemold.bindings import BINDINGS_FILE
from slimemold.cycle_force import FORCE_AFTER, LEAST_WAIT
from slimemold.events import printable
from slimemold.layout import Agent, load_agents
from slimemold.leftover_inventory import inspect as leftover_sessions
from slimemold.sync import load_settings

SCHEMA = 1
SHUTDOWN_WAIT = 600
START_WAIT = 300
GIT_TIMEOUT = 10
TEXT_LIMIT = 60
UNCHECKED = (
    "unmanaged sessions not reported by hooklinesinker or not verified against a local process",
    "whether the remotes still hold the branches: commits are compared with what was last fetched",
    "tmux servers and other processes the sessions left running",
    "repositories outside the configured working directories unless --repo or --split-repo names them",
)
Run = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
Document = dict[str, object]


@dataclass(frozen=True)
class Session:
    agent: str
    harness: str
    session_id: str | None
    managed: bool = True
    ended: bool = False


@dataclass(frozen=True)
class Tree:
    path: str
    branch: str | None
    changed: int
    unpushed: int


def checkouts(place: Path) -> list[Path]:
    inside = sorted(child.resolve() for child in place.iterdir() if (child / ".git").exists())
    return [*([place.resolve()] if (place / ".git").exists() else []), *inside]


def repositories(places: Sequence[Path]) -> tuple[list[Path], list[str]]:
    found: dict[Path, None] = {}
    problems: list[str] = []
    for place in dict.fromkeys(places):
        try:
            found.update(dict.fromkeys(checkouts(place)))
        except OSError as exc:
            problems.append(f"{place}: {exc.strerror or exc}")
    return list(found), problems


def worktree_paths(listing: str) -> list[str]:
    return [
        line.removeprefix("worktree ") for line in listing.split("\0") if line[:9] == "worktree "
    ]


def branch_of(status: Sequence[str]) -> str | None:
    head = next((line[14:] for line in status if line.startswith("# branch.head ")), None)
    return None if head in (None, "(detached)") else head


def tree(path: str, git: Sequence[str], run: Run) -> Tree:
    status = run([*git, "status", "--porcelain=v2", "--branch", "--untracked-files=all"])
    ahead = run([*git, "rev-list", "--count", "HEAD", "--not", "--remotes"])
    if status.returncode or not ahead.stdout.strip().isdecimal():
        raise ValueError("git could not read it")
    lines = status.stdout.splitlines()
    changed = sum(1 for line in lines if line and not line.startswith("#"))
    return Tree(path, branch_of(lines), changed, int(ahead.stdout))


def trees(repository: Path, run: Run) -> tuple[list[Tree], list[str]]:
    try:
        listed = run(["git", "-C", str(repository), "worktree", "list", "--porcelain", "-z"])
    except (OSError, subprocess.SubprocessError) as exc:
        return [], [f"{repository}: {exc}"]
    if listed.returncode:
        return [], [f"{repository}: git could not list its worktrees"]
    found: list[Tree] = []
    problems: list[str] = []
    for path in worktree_paths(listed.stdout):
        more, noted = checked(path, ["git", "-C", path], run)
        found.extend(more)
        problems.extend(noted)
    return found, problems


def checked(path: str, git: Sequence[str], run: Run) -> tuple[list[Tree], list[str]]:
    try:
        return [tree(path, git, run)], []
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [], [f"{path}: {exc}"]


def split_tree(git_dir: Path, work_tree: Path, run: Run) -> tuple[list[Tree], list[str]]:
    git = ["git", "--git-dir", str(git_dir), "--work-tree", str(work_tree)]
    return checked(str(work_tree), git, run)


def unsaved(found: Sequence[Tree]) -> list[Tree]:
    return [item for item in found if item.changed or item.unpushed]


def places(default_cwd: Path, agents: Sequence[Agent]) -> list[Path]:
    return [default_cwd, *(Path(agent.cwd).expanduser() for agent in agents if agent.cwd)]


def holding(path: object, branch: object, changed: object, unpushed: object) -> str:
    return (
        f"{printable(path)}  {shown(branch or 'detached')}  "
        f"{changed} changed, {unpushed} commits on no remote"
    )


def held_work(found: Sequence[Path], run: Run) -> tuple[list[str], list[str]]:
    discovered, problems = repositories(found)
    read = [trees(repository, run) for repository in discovered]
    held = [
        holding(item.path, item.branch, item.changed, item.unpushed)
        for listed, _ in read
        for item in unsaved(listed)
    ]
    unread = [*problems, *(problem for _, noted in read for problem in noted)]
    return list(dict.fromkeys(held)), list(dict.fromkeys(printable(p) for p in unread))


def open_points(document: Mapping[str, object]) -> list[str]:
    sessions: list[Mapping[str, object]] = document["sessions"]  # type: ignore[assignment]
    leftovers: Mapping[str, object] = document["leftovers"]  # type: ignore[assignment]
    work: list[Mapping[str, object]] = document["worktrees"]  # type: ignore[assignment]
    problems: list[str] = document["problems"]  # type: ignore[assignment]
    unmanaged = cast(list[Mapping[str, object]], document["unmanaged_sessions"])
    bound = [str(item["agent"]) for item in sessions]
    outside = [str(item["agent"]) for item in unmanaged]
    points = [
        *([f"sessions still bound: {', '.join(bound)}"] if bound else []),
        *([f"unmanaged sessions still running: {', '.join(outside)}"] if outside else []),
        *(
            [f"leftover observation is {leftovers['status']}"]
            if leftovers["status"] != "ok" or leftovers["issues"]
            else []
        ),
        *(
            [f"leftover sessions reported: {leftovers['findings']}"]
            if leftovers["findings"]
            else []
        ),
        *([f"worktrees holding work that is on no remote: {len(work)}"] if work else []),
        *([f"could not be read: {len(problems)}"] if problems else []),
    ]
    return points if document["paused"] is True else ["starts are not paused", *points]


def session_fields(item: Session) -> dict[str, str | None]:
    return {"agent": item.agent, "harness": item.harness, "session_id": item.session_id}


def picture(
    listed: Sequence[Session],
    paused: bool | None,
    leftovers: Mapping[str, object],
    found: Sequence[Tree],
    problems: Sequence[str],
) -> Document:
    findings = leftovers.get("findings")
    ordered = sorted(listed, key=lambda item: item.agent)
    document: Document = {
        "schema_version": SCHEMA,
        "paused": paused,
        "sessions": [session_fields(i) for i in ordered if i.managed and not i.ended],
        "ended_sessions": [session_fields(i) for i in ordered if i.ended],
        "unmanaged_sessions": [session_fields(item) for item in ordered if not item.managed],
        "leftovers": {
            "status": leftovers.get("status"),
            "issues": leftovers.get("issues"),
            "findings": len(findings) if isinstance(findings, list) else 0,
        },
        "worktrees": [asdict(item) for item in unsaved(found)],
        "problems": list(problems),
        "unchecked": list(UNCHECKED),
    }
    return {**document, "open": open_points(document)}


def shown(value: object) -> str:
    cleaned = printable(value)
    return cleaned if len(cleaned) <= TEXT_LIMIT else cleaned[: TEXT_LIMIT - 1] + "…"


def session_line(item: Mapping[str, object]) -> str:
    return f"  {shown(item['agent'])}  {shown(item['harness'])}  {shown(item['session_id'] or '?')}"


def lines(document: Mapping[str, object]) -> list[str]:
    sessions: list[Mapping[str, object]] = document["sessions"]  # type: ignore[assignment]
    work: list[Mapping[str, object]] = document["worktrees"]  # type: ignore[assignment]
    points: list[str] = document["open"]  # type: ignore[assignment]
    paused = {True: "paused", False: "not paused", None: "unknown"}[document["paused"]]  # type: ignore[index]
    unmanaged = cast(list[Mapping[str, object]], document["unmanaged_sessions"])
    running = [session_line(item) for item in sessions]
    gone = [
        session_line(item) for item in cast(list[Mapping[str, object]], document["ended_sessions"])
    ]
    leftovers = cast(Mapping[str, object], document["leftovers"])
    codes = ", ".join(printable(code) for code in cast(list[object], leftovers["issues"] or []))
    observation = f"Leftover observation: {printable(leftovers['status'])}" + (
        f" ({codes})" if codes else ""
    )
    outside = [session_line(item) for item in unmanaged]
    held = [
        "  " + holding(item["path"], item["branch"], item["changed"], item["unpushed"])
        for item in work
    ]
    unchecked: list[str] = document["unchecked"]  # type: ignore[assignment]
    verdict = [
        *(
            ["Nothing is open among what was checked."]
            if not points
            else ["Open:", *(f"  {shown(point)}" for point in points)]
        ),
        "Not checked, look yourself:",
        *(f"  {point}" for point in unchecked),
    ]
    return [
        f"Starts: {paused}",
        f"Sessions bound: {len(running)}",
        *running,
        *([f"Bindings whose process has ended: {len(gone)}", *gone] if gone else []),
        *([f"Unmanaged sessions: {len(outside)}", *outside] if outside else []),
        *([observation] if leftovers["status"] != "ok" or codes else []),
        f"Worktrees with unsaved work: {len(work)}",
        *held,
        *verdict,
    ]


def git(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [argv[0], "-c", "core.fsmonitor=false", *argv[1:]],
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
        check=False,
    )


def seconds(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("expected zero or more seconds")
    return value


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    cycle = commands.add_parser("cycle", help="bring the whole fleet down in order and back up")
    steps = cycle.add_subparsers(dest="cycle_command", required=True)
    status = steps.add_parser("status", help="show what still runs and what is not saved")
    status.add_argument("--config", type=Path, help="sync config to load")
    status.add_argument("--json", action="store_true", help="print one JSON document")
    status.add_argument(
        "--repo", type=Path, action="append", default=[], help="another repository to check"
    )
    status.add_argument(
        "--split-repo",
        type=Path,
        nargs=2,
        action="append",
        default=[],
        metavar=("GIT_DIR", "WORK_TREE"),
        help="a repository whose git directory is kept apart from its files",
    )
    shutdown = steps.add_parser(
        "shutdown",
        help="ask every fleet session to save and exit, and wait for them",
        description="Ask every fleet session to save and exit, and wait for them. With --force "
        "or --force-unseen, sessions that still run after the wait are ended by closing their "
        "tmux panes, which cannot be undone.",
        allow_abbrev=False,
    )
    shutdown.add_argument(
        "--wait",
        type=seconds,
        default=SHUTDOWN_WAIT,
        metavar="SECONDS",
        help=f"how long to wait for the asked sessions to end (default {SHUTDOWN_WAIT})",
    )
    ending = shutdown.add_mutually_exclusive_group()
    ending.add_argument(
        "--force",
        action="store_true",
        help="after the wait, close the tmux pane of each asked session that still runs and has "
        f"had its notice for at least {FORCE_AFTER} seconds; cannot be undone; needs --wait of "
        f"at least {LEAST_WAIT} seconds",
    )
    ending.add_argument(
        "--force-unseen",
        action="store_true",
        help="as --force, but end every asked session that still runs, however briefly it had "
        "its notice and also when the notice was never found in its transcript; for a shutdown "
        "nobody watches",
    )
    start = steps.add_parser(
        "start",
        help="start the agents the shutdown recorded",
        description="Start the agents recorded in the shutdown's cycle.json that are not "
        "running. Starts must not be paused. Exit status 3 means not every agent is running.",
    )
    start.add_argument(
        "--wait",
        type=seconds,
        default=START_WAIT,
        metavar="SECONDS",
        help=f"how long the requests and the wait may take together (default {START_WAIT})",
    )


def process_ended(binding: terminal.Binding, table: terminal.Table, own: int) -> bool:
    return (
        own in table
        and terminal.process_identity(binding) is not None
        and not terminal.process_matches(binding, table)
    )


def observed_sessions(
    agents: Sequence[Agent], env: Mapping[str, str], own: int
) -> tuple[list[Session], list[str]]:
    view = terminal.observed(agents, env, terminal.command, probe_panes=False)
    bound = [
        Session(
            agent,
            item.harness,
            item.session_id,
            ended=process_ended(item, view.seen.table, own),
        )
        for agent, item in (view.seen.bound or {}).items()
    ]
    outside = [
        Session(item.row.name, item.binding.harness, item.binding.session_id, managed=False)
        for item in view.unmanaged
    ]
    return [*bound, *outside], view.problems


def observed_leftovers(env: Mapping[str, str], now: int) -> dict[str, object]:
    state_home = Path(env.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    try:
        return leftover_sessions(
            state_home / "slimemold/clock/launches", state_home / BINDINGS_FILE, now
        )
    except Exception:  # noqa: BLE001
        return {"status": "unavailable", "issues": ["observation_failed"], "findings": []}


def run_status(args: argparse.Namespace) -> int:
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    config: Path = args.config or home / "slimemold/config.toml"
    try:
        settings = load_settings(config)
        agents = load_agents(settings.agents_dir)
    except (OSError, ValueError) as exc:
        print(f"slimemold cycle status: {exc}", file=sys.stderr)
        return 1
    listed, problems = observed_sessions(agents, os.environ, os.getpid())
    decision = service_policy.installed_start_decision().decision
    paused = {"paused": True, "allowed": False}.get(decision)
    found: list[Tree] = []
    discovered, unread = repositories(places(settings.default_cwd, agents))
    problems.extend(unread)
    for repository in dict.fromkeys([*discovered, *(p.resolve() for p in args.repo)]):
        more, noted = trees(repository, git)
        found.extend(more)
        problems.extend(noted)
    for git_dir, work_tree in args.split_repo:
        more, noted = split_tree(git_dir.resolve(), work_tree.resolve(), git)
        found.extend(more)
        problems.extend(noted)
    document = picture(
        listed, paused, observed_leftovers(os.environ, int(time.time())), found, problems
    )
    print(json.dumps(document) if args.json else "\n".join(lines(document)))
    for problem in [] if args.json else problems:
        print(f"problem: {printable(problem)}", file=sys.stderr)
    return 0
