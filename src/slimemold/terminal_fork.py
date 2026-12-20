import argparse
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path
from uuid import UUID

from slimemold import cycle_gate, terminal
from slimemold.bindings import binding_store
from slimemold.layout import load_agents
from slimemold.leftover_sessions import store_version
from slimemold.self_exit import ancestors, processes
from slimemold.sync import load_settings

SYNTAX_ERROR = 2


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in launcher response")
        result[key] = value
    return result


def source_file(home: Path, sid: str, reported: object) -> Path:
    store = (home / "sessions").resolve(strict=True)
    matches = list(store.glob(f"*/*_{sid}.jsonl"))
    if len(matches) != 1:
        raise ValueError("expected exactly one Pi session file for the bound session")
    path = matches[0]
    resolved = path.resolve(strict=True)
    if (
        path.is_symlink()
        or path.parent.is_symlink()
        or not resolved.is_relative_to(store)
        or not path.is_file()
    ):
        raise ValueError("Pi session file is not a regular file inside the session store")
    if reported is not None and (
        not isinstance(reported, str) or Path(reported).resolve(strict=True) != resolved
    ):
        raise ValueError("reported Pi session file conflicts with the session store")
    with path.open(encoding="utf-8") as source:
        header = json.loads(source.readline(65537))
    if not isinstance(header, dict) or header.get("type") != "session" or header.get("id") != sid:
        raise ValueError("Pi session file header does not match the bound session")
    return resolved


def report(binding: terminal.Binding) -> terminal.Record:
    sid = binding.session_id
    reported, problems = terminal.reported_sessions(terminal.command, strict=True)
    if problems:
        raise ValueError(f"cannot verify the session report: {terminal.shown(problems[0])}")
    records = [record for (_, route), items in reported.items() if route == sid for record in items]
    if len(records) != 1:
        raise ValueError("cannot uniquely verify the Pi session report")
    record = records[0]
    hostname = socket.gethostname()
    observed = terminal.native_binding("pi", sid or "", record, hostname)
    identity = terminal.process_identity(binding)
    if (
        terminal.text(record, "agent") != "pi"
        or observed is None
        or identity is None
        or terminal.process_identity(observed) != identity
        or not terminal.applies(record, binding.target)
        or sum(
            terminal.process_identity(item) == identity
            for _, item, _ in terminal.native_sessions(reported, hostname)
        )
        != 1
    ):
        raise ValueError("Pi session report does not uniquely match the live binding")
    return record


def unique_binding(name: str, seen: terminal.Seen, binding: terminal.Binding) -> bool:
    if seen.bound is None:
        return False
    others = {key: value for key, value in seen.bound.items() if key != name}
    return not terminal.overlaps_binding(binding, others)


def configured_bellhop(path: Path) -> None:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if path.resolve() != (config_home / "bellhop/config.toml").resolve():
        raise ValueError("bellhop_config does not match the current bellhop instance")


def config_version(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def launch_home(path: Path, name: str, home: Path) -> tuple[int, int, int, int, int]:
    version = config_version(path)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    agents = terminal.part(data, "agents")
    selected = terminal.part(agents, name)
    configured = terminal.text(terminal.part(selected, "env"), "PI_CODING_AGENT_DIR")
    if (
        terminal.text(selected, "harness") != "pi"
        or configured is None
        or not Path(configured).expanduser().is_absolute()
        or Path(configured).expanduser().resolve() != home.resolve()
    ):
        raise ValueError("Bellhop's Pi launch home does not match homes.pi")
    if config_version(path) != version:
        raise ValueError("Bellhop launch settings changed while checking; run it again")
    return version


def require_launch_age(
    version: tuple[int, int, int, int, int],
    binding: terminal.Binding,
    first: terminal.Record,
    second: terminal.Record,
) -> None:
    if (
        terminal.part(first, "session").get("transcriptPath") is not None
        and terminal.part(second, "session").get("transcriptPath") is not None
    ):
        return
    identity = terminal.process_identity(binding)
    if identity is None or max(version[3:]) >= int(identity[1].timestamp()) * 1_000_000_000:
        raise ValueError(
            "Bellhop launch settings do not predate the Pi process; restart the agent "
            "or obtain reporter source-path evidence"
        )


def selection(args: argparse.Namespace) -> tuple[str, Path, Path]:
    settings = load_settings(terminal.config_path(args, os.environ))
    configured_bellhop(settings.bellhop_config)
    agents = load_agents(settings.agents_dir)
    matching = [agent for agent in agents if agent.name == args.name]
    if len(matching) != 1 or matching[0].harness != "pi":
        raise ValueError("name a configured Pi agent")
    agent = matching[0]
    before, problems = terminal.looked(os.environ, terminal.command, probe_agent=args.name)
    if problems:
        raise ValueError(f"cannot verify the live agent binding: {terminal.shown(problems[0])}")
    if before.bound is None or args.name not in before.bound:
        raise ValueError("cannot verify the live agent binding")
    binding = before.bound[args.name]
    sid = binding.session_id
    try:
        if binding.harness != "pi" or sid is None or str(UUID(sid)) != sid:
            raise ValueError
    except ValueError as exc:
        raise ValueError("binding does not name a full Pi session UUID") from exc
    if not unique_binding(args.name, before, binding):
        raise ValueError("session binding overlaps another agent")
    record = report(binding)
    home = settings.homes.get("pi")
    if home is None:
        raise ValueError("homes.pi is not configured")
    config = settings.bellhop_config
    config_seen = launch_home(config, args.name, home)
    path = source_file(home, sid, terminal.part(record, "session").get("transcriptPath"))
    cwd = Path(agent.cwd).expanduser() if agent.cwd else settings.default_cwd
    if not cwd.is_absolute():
        reported_cwd = terminal.text(terminal.part(record, "session"), "cwd")
        if reported_cwd is None or not Path(reported_cwd).is_absolute():
            raise ValueError("cannot determine the agent's absolute working directory")
        cwd = Path(reported_cwd)
    cwd = cwd.resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError("agent working directory is not a directory")
    current_report = report(binding)
    require_launch_age(config_seen, binding, record, current_report)
    if (
        source_file(home, sid, terminal.part(current_report, "session").get("transcriptPath"))
        != path
    ):
        raise ValueError("Pi session source changed while checking; run it again")
    store = binding_store(os.environ)
    version = store_version(store)
    after, problems = terminal.looked(os.environ, terminal.command, probe_agent=args.name)
    if (
        problems
        or not unique_binding(args.name, after, binding)
        or isinstance(terminal.place(args.name, before, after), str)
        or not terminal.bindings_unchanged(store, version)
        or config_version(config) != config_seen
    ):
        raise ValueError("agent binding changed or could not be verified; run it again")
    return sid, path, cwd


def ensure_operator() -> None:
    if not sys.stdin.isatty():
        raise ValueError("an interactive terminal is required")
    if any(
        os.environ.get(key)
        for key in ("PI_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")
    ):
        raise ValueError("called from an agent session; run it from your own terminal")
    table = processes()
    agent = cycle_gate.calling_agent(binding_store(os.environ), os.getpid(), table)
    if agent is not None:
        raise ValueError(f"called from fleet agent {agent!r}; run it from your own terminal")
    chain = set(ancestors(os.getpid(), table))
    reported, problems = terminal.reported_sessions(terminal.command, strict=True)
    if problems:
        raise ValueError("cannot verify the calling terminal")
    if any(
        binding.owner in chain and terminal.process_matches(binding, table)
        for _, binding, _ in terminal.native_sessions(reported, socket.gethostname())
    ):
        raise ValueError("called from an agent session; run it from your own terminal")


def run(args: argparse.Namespace) -> int:
    try:
        ensure_operator()
        sid, source, cwd = selection(args)
    except (OSError, ValueError, RecursionError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"slimemold fork: {exc}", file=sys.stderr)
        return 1
    target: list[str] = []
    try:
        return launch(sid, source, cwd, target)
    except KeyboardInterrupt:
        location = f" ({target[0]})" if target else ""
        print(
            f"slimemold fork: interrupted; a fork may have been created{location}", file=sys.stderr
        )
        raise


def launch(sid: str, source: Path, cwd: Path, known_target: list[str]) -> int:
    try:
        result = subprocess.run(
            ["tmx", "fork", "pi", "--source-id", sid, "--source-file", str(source), "-C", str(cwd)],
            capture_output=True,
            text=True,
            check=False,
            env=dict(os.environ),
        )
    except (FileNotFoundError, PermissionError):
        print(
            "slimemold fork: tmx user launcher unavailable; install the supported ac launcher",
            file=sys.stderr,
        )
        return 1
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        print(
            f"slimemold fork: launcher failed ({exc}); a fork may have been created",
            file=sys.stderr,
        )
        return 1
    if result.returncode == SYNTAX_ERROR:
        print(
            "slimemold fork: tmx does not accept the Pi fork command; update the ac launcher",
            file=sys.stderr,
        )
        return 1
    try:
        reply = json.loads(result.stdout, object_pairs_hook=unique_object)
        if (
            result.returncode == 1
            and isinstance(reply, dict)
            and reply.get("schema_version") == 1
            and reply.get("status") == "error"
            and isinstance(reply.get("error"), dict)
            and reply["error"].get("code")
            in ("invalid_source", "invalid_directory", "launch_failed")
            and isinstance(reply["error"].get("message"), str)
        ):
            message = terminal.shown(reply["error"]["message"][:200])
            suffix = (
                "; a fork may have been created"
                if reply["error"]["code"] == "launch_failed"
                else ""
            )
            print(f"slimemold fork: {message}{suffix}", file=sys.stderr)
            return 1
        if (
            result.returncode != 0
            or not isinstance(reply, dict)
            or type(reply.get("schema_version")) is not int
            or reply["schema_version"] != 1
            or reply.get("status") != "started"
            or reply.get("harness") != "pi"
            or reply.get("source_session_id") != sid
            or not isinstance(reply.get("tmux_session"), str)
            or not reply["tmux_session"]
            or not isinstance(reply.get("tmux_target"), str)
            or re.fullmatch(r"\$[0-9]+", reply["tmux_target"]) is None
        ):
            raise ValueError("invalid or unsuccessful launcher response")
        target = reply["tmux_target"]
        known_target.append(target)
    except (ValueError, KeyError, RecursionError) as exc:
        print(f"slimemold fork: {exc}; a fork may have been created", file=sys.stderr)
        return 1
    try:
        check = subprocess.run(
            ["tmux", "display-message", "-p", "-t", target, "#{session_id} #{session_name}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=dict(os.environ),
        )
        if (
            check.returncode != 0
            or check.stdout.rstrip("\n") != f"{target} {reply['tmux_session']}"
        ):
            raise ValueError("launcher target does not match the tmux session")
        action = "switch-client" if os.environ.get("TMUX") else "attach-session"
        os.execvp("tmux", ["tmux", action, "-t", target])  # noqa: S606
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(
            f"slimemold fork: could not enter {target}: {exc}; the fork may still be running",
            file=sys.stderr,
        )
        return 1
