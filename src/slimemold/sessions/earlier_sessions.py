import os
import sqlite3
import subprocess
from collections import defaultdict
from collections.abc import Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from slimemold.runtime.bindings import binding_store
from slimemold.runtime.launch_records import Kind, check_directory, clock_directory, state_home
from slimemold.runtime.leftover_sessions import (
    READ_ERRORS as LAUNCH_READ_ERRORS,
)
from slimemold.runtime.leftover_sessions import (
    Generation,
    LaunchKey,
    Member,
    member,
    retried,
)
from slimemold.runtime.self_exit import Process, processes
from slimemold.sessions import terminal
from slimemold.sessions.attach_start import REFUSED, Stop


@dataclass(frozen=True)
class EarlierSession:
    harness: str
    session_id: str | None
    home: Path | None
    ended_at: int | None
    started_at: int
    pins: frozenset[Generation] = frozenset()


def launches_directory(account: Path, env: Mapping[str, str]) -> Path:
    root = state_home(env) or account / ".local/state"
    return clock_directory(root) / "launches"


def read_agent_members(launches_dir: Path, agent: str) -> list[Member]:
    if not os.path.lexists(launches_dir):
        return []
    try:
        check_directory(launches_dir)
        prefix = f"{agent}."
        with os.scandir(launches_dir) as entries:
            paths = sorted(
                Path(entry.path)
                for entry in entries
                if entry.name.startswith(prefix) and entry.name.endswith(".json")
            )
    except (OSError, ValueError):
        raise Stop(REFUSED, "the launch records directory could not be read safely") from None
    found: list[Member] = []
    for path in paths:
        with suppress(*LAUNCH_READ_ERRORS):
            item = retried(partial(member, path))
            if item.key[0] == agent:
                found.append(item)
    return found


def live_session_keys(table: Mapping[int, Process], env: Mapping[str, str]) -> set[tuple[str, str]]:
    live_keys: set[tuple[str, str]] = set()
    store_path = binding_store(env)
    if os.path.lexists(store_path):
        try:
            _, bound = terminal.binding_snapshot(store_path, include_starting=True)
        except (OSError, ValueError, sqlite3.Error):
            raise Stop(
                REFUSED, "Bellhop's bindings could not be read to check earlier sessions"
            ) from None
        for binding in bound.values():
            if binding.session_id is not None and not terminal.process_ended(
                binding, table, os.getpid()
            ):
                live_keys.add((binding.harness, binding.session_id))
    return live_keys


def collapse_group(
    harness: str,
    sid: str,
    group: list[Member],
    pins_by_launch: Mapping[LaunchKey, frozenset[Generation]],
    table: Mapping[int, Process],
) -> EarlierSession | None:
    all_pins = frozenset().union(*(pins_by_launch[item.key] for item in group))
    if any(pin.live(table) for pin in all_pins):
        return None
    homes = {item.home for item in group if item.home is not None}
    if len(homes) > 1:
        return None
    newest = max(
        group,
        key=lambda item: (
            item.ended_at or item.harness_process.started_at,
            item.harness_process.started_at,
        ),
    )
    ended_at = (
        max(item.ended_at for item in group if item.ended_at is not None)
        if all(item.ended_at is not None for item in group)
        else newest.ended_at
    )
    started_at = max(item.harness_process.started_at for item in group)
    home_str = next(iter(homes), None)
    return EarlierSession(
        harness,
        sid,
        Path(home_str) if home_str is not None else None,
        ended_at,
        started_at,
        all_pins,
    )


def find_earlier(
    agent: str,
    account: Path,
    env: Mapping[str, str],
    supported_harnesses: Collection[str],
) -> list[EarlierSession]:
    members = read_agent_members(launches_directory(account, env), agent)
    if not members:
        return []
    try:
        table = processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Stop(
            REFUSED, "running processes could not be read to check earlier sessions"
        ) from None
    live_keys = live_session_keys(table, env)

    pins_by_launch: dict[LaunchKey, frozenset[Generation]] = defaultdict(frozenset)
    for item in members:
        pins_by_launch[item.key] |= item.generations

    grouped: dict[tuple[str, str], list[Member]] = defaultdict(list)
    sessions: list[EarlierSession] = []
    for item in members:
        if item.kind is Kind.CODEX_TERMINAL:
            continue
        pins = pins_by_launch[item.key]
        if any(pin.live(table) for pin in pins):
            continue
        harness = item.key[1]
        if item.session is not None and (harness, item.session) in live_keys:
            continue
        if harness not in supported_harnesses:
            sessions.append(
                EarlierSession(
                    harness,
                    item.session,
                    Path(item.home) if item.home is not None else None,
                    item.ended_at,
                    item.harness_process.started_at,
                    pins,
                )
            )
            continue
        if item.session is not None:
            grouped[harness, item.session].append(item)

    for (harness, sid), group in grouped.items():
        if (collapsed := collapse_group(harness, sid, group, pins_by_launch, table)) is not None:
            sessions.append(collapsed)
    sessions.sort(
        key=lambda item: (item.started_at, item.ended_at or 0, item.session_id or ""),
        reverse=True,
    )
    return sessions
