import json
import socket
import sqlite3
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from slimemold import terminal
from slimemold.bindings import binding_store
from slimemold.clock_io import ServiceError, Services, rows
from slimemold.self_exit import processes


def observe(names: Sequence[str], env: Mapping[str, str]) -> tuple[str, ...]:
    try:
        return collect(names, env)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        sqlite3.Error,
        subprocess.SubprocessError,
        ServiceError,
    ):
        print(json.dumps({"event": "digest-observation", "status": "unavailable"}), file=sys.stderr)
        return ()


def valid_listing(listing: Mapping[str, object]) -> bool:
    version = listing.get("schema_version")
    return (
        type(version) is int
        and version == 1
        and listing.get("status") == "ok"
        and listing.get("warnings", []) == []
    )


def collect(names: Sequence[str], env: Mapping[str, str]) -> tuple[str, ...]:
    store = binding_store(env)
    version, bindings = terminal.binding_snapshot(store)
    listing = Services(env).call("bellhop", "agents", "--read-only", timeout=5)
    if not valid_listing(listing):
        raise ValueError("unavailable agent inventory")
    agents = rows(listing, "agents")

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(argv),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    reported, problems = terminal.reported_sessions(run, strict=True)
    if problems:
        raise ValueError("unavailable session reporter")
    table = processes()
    hostname = socket.gethostname()
    observed_at = datetime.now(UTC)
    found = []
    for name in names:
        binding = bindings.get(name)
        named = [entry for entry in agents if entry.get("agent") == name]
        if binding is None or binding.harness != "claude" or len(named) != 1:
            continue
        entry = named[0]
        stated = entry.get("binding")
        if (
            entry.get("configured") is not True
            or entry.get("harness") != "claude"
            or not isinstance(stated, dict)
            or stated.get("state") != "live"
            or not binding.session_id
            or stated.get("session_id") != binding.session_id
        ):
            continue
        identity = terminal.process_identity(binding)
        if identity is None or not terminal.process_matches(binding, table):
            continue
        if (
            sum(
                item.session_id == binding.session_id or item.owner == binding.owner
                for item in bindings.values()
            )
            != 1
        ):
            continue
        matches = [
            record
            for (_, sid), records in reported.items()
            for record in records
            if sid == binding.session_id or claims_process(record, identity)
        ]
        if len(matches) != 1:
            continue
        record = matches[0]
        native = terminal.native_binding("claude", binding.session_id, record, hostname)
        if (
            record.get("agent") != "claude"
            or terminal.text(terminal.part(record, "session"), "id") != binding.session_id
            or native is None
            or terminal.process_identity(native) != identity
            or not route_matches(record, binding.target)
            or terminal.part(record, "activity").get("problem") != "rate_limit"
        ):
            continue
        if not valid_timestamp(record, identity[1], observed_at):
            continue
        found.append(name)
    if not terminal.bindings_unchanged(store, version):
        raise ValueError("bindings changed during observation")
    return tuple(found)


def aware_time(value: str | None) -> datetime | None:
    try:
        stamp = None if value is None else datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp is not None and stamp.tzinfo is not None else None


def claims_process(record: terminal.Record, identity: tuple[int, datetime]) -> bool:
    process = terminal.part(record, "process")
    pid = process.get("pid")
    if type(pid) is not int or pid != identity[0] or record.get("running") is False:
        return False
    started = aware_time(terminal.text(process, "startedAt"))
    return started is None or started == identity[1]


def route_matches(record: terminal.Record, target: terminal.Target | None) -> bool:
    tmux = record.get("tmux")
    return tmux is None or (
        target is not None
        and target.session.isprintable()
        and isinstance(tmux, dict)
        and tmux.get("sessionName") in (None, target.session)
        and terminal.same_pane(target, terminal.text(tmux, "socket"), terminal.text(tmux, "pane"))
    )


def valid_timestamp(record: terminal.Record, started: datetime, now: datetime) -> bool:
    stamp = aware_time(terminal.text(record, "observedAt"))
    return stamp is not None and started <= stamp <= now
