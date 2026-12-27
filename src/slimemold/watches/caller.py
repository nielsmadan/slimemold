import json
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import load_settings
from slimemold.runtime.bindings import BINDINGS_FILE, binding_store
from slimemold.runtime.layout import load_agents, valid_name
from slimemold.runtime.self_exit import (
    SIDE_SESSION,
    Owner,
    Process,
    ancestors,
    bound_ancestor,
    processes,
)
from slimemold.spores import dispatch

SUPPORTED_HARNESSES = frozenset({"claude", "codex", "pi", "antigravity"})
SPORE_NAME_RE = re.compile(r"spore-[0-9a-f]{32}")


class CallerRefused(ValueError):
    pass


@dataclass(frozen=True)
class VerifiedCaller:
    agent: str
    harness: str
    session: str
    pid: int
    start: datetime


def _reject_dispatched_worker(
    state_dir: Path,
    chain: Sequence[int],
    table: Mapping[int, Process],
    owner: Owner,
) -> None:
    db_path = state_dir / dispatch.NAME
    if not db_path.exists(follow_symlinks=False):
        return
    try:
        with dispatch.transaction(state_dir, initialize=False, read_only=True, timeout=5.0) as db:
            if db.execute("PRAGMA user_version").fetchone() != (1,):
                raise CallerRefused("unsupported dispatch store schema")
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if "attempt_processes" in tables:
                rows = db.execute(
                    "SELECT pid, started_at FROM attempt_processes "
                    "WHERE pid IN (SELECT value FROM json_each(?))",
                    (json.dumps(list(chain)),),
                ).fetchall()
                for proc_pid, started_at in rows:
                    if (
                        isinstance(proc_pid, int)
                        and proc_pid in table
                        and int(table[proc_pid].start.timestamp()) == started_at
                    ):
                        raise CallerRefused(
                            "dispatched workers and job workers may not use watches"
                        )
            if "attempt_readiness" in tables:
                found = db.execute(
                    "SELECT 1 FROM attempt_readiness WHERE session = ? LIMIT 1",
                    (owner.session,),
                ).fetchone()
                if found is not None:
                    raise CallerRefused("dispatched workers and job workers may not use watches")
            if "attempt_origin_starts" in tables:
                rows = db.execute(
                    "SELECT pid, started_at, native_session_id FROM attempt_origin_starts "
                    "WHERE native_session_id = ? "
                    "OR pid IN (SELECT value FROM json_each(?))",
                    (owner.session, json.dumps(list(chain))),
                ).fetchall()
                for proc_pid, started_at, native_sid in rows:
                    if native_sid == owner.session or (
                        isinstance(proc_pid, int)
                        and proc_pid in table
                        and int(table[proc_pid].start.timestamp()) == started_at
                    ):
                        raise CallerRefused(
                            "dispatched workers and job workers may not use watches"
                        )
    except CallerRefused:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise CallerRefused(f"cannot verify caller against dispatch store ({exc})") from exc


def _resolve_bindings(env: Mapping[str, str], home: Path, bindings_path: Path | None) -> Path:
    if bindings_path is not None:
        return bindings_path
    return (
        binding_store(env) if env.get("XDG_STATE_HOME") else home / ".local/state" / BINDINGS_FILE
    )


def verify_caller(  # noqa: PLR0913
    env: Mapping[str, str],
    config_path: Path,
    state_dir: Path,
    *,
    pid: int | None = None,
    proc_table: Callable[[], Mapping[int, Process]] | None = None,
    bindings_path: Path | None = None,
    account_home: Path | None = None,
) -> VerifiedCaller:
    if env.get(SIDE_SESSION):
        raise CallerRefused("side sessions may not use watches")
    try:
        table = (processes if proc_table is None else proc_table)()
    except PermissionError as exc:
        raise CallerRefused(
            "process list is blocked by the terminal sandbox; watches require a bound named session"
        ) from exc
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise CallerRefused(f"cannot inspect calling process ({exc})") from exc
    caller_pid = os.getpid() if pid is None else pid
    home = service_policy.account_home(env) if account_home is None else account_home
    resolved_bindings = _resolve_bindings(env, home, bindings_path)
    try:
        chain = ancestors(caller_pid, table)[1:]
        owner = bound_ancestor(resolved_bindings, chain, table)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise CallerRefused(f"caller is not a verified bound session ({exc})") from exc
    if owner.harness not in SUPPORTED_HARNESSES:
        raise CallerRefused(f"unsupported harness for watches: {owner.harness}")
    if not isinstance(owner.agent, str) or not valid_name(owner.agent):
        raise CallerRefused("bound session has no usable configured agent name")
    if SPORE_NAME_RE.fullmatch(owner.agent):
        raise CallerRefused("dispatched workers may not use watches")
    _reject_dispatched_worker(state_dir, [caller_pid, *chain], table, owner)
    try:
        settings = load_settings(config_path, account_home=home)
        configured = {agent.name for agent in load_agents(settings.agents_dir)}
        listed = recipient_list.listed(config_path, settings)
    except (OSError, ValueError) as exc:
        raise CallerRefused(f"cannot verify configured named agents ({exc})") from exc
    if owner.agent not in configured:
        raise CallerRefused(f"{owner.agent} is not a configured named agent")
    if owner.agent not in listed:
        raise CallerRefused(f"{owner.agent} is not permitted by clock_recipients")
    return VerifiedCaller(
        agent=owner.agent,
        harness=owner.harness,
        session=owner.session,
        pid=owner.pid,
        start=owner.start,
    )
