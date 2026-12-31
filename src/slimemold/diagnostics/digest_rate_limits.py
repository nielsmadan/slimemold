import json
import socket
import sqlite3
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from slimemold.runtime.bindings import binding_store
from slimemold.runtime.self_exit import processes
from slimemold.scheduler.clock_io import ServiceError, Services, rows
from slimemold.sessions import terminal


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
    version, bindings = terminal.binding_snapshot(store, retry=True)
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

    reported, problems = terminal.reported_sessions(run)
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
        record = terminal.verified_record(binding, bindings, table, reported, hostname)
        if (
            identity is None
            or record is None
            or terminal.part(record, "activity").get("problem") != "rate_limit"
            or not valid_timestamp(record, identity[1], observed_at)
        ):
            continue
        found.append(name)
    if not terminal.bindings_unchanged(store, version):
        raise ValueError("bindings changed during observation")
    return tuple(found)


def valid_timestamp(record: terminal.Record, started: datetime, now: datetime) -> bool:
    stamp = terminal.aware_time(terminal.text(record, "observedAt"))
    return stamp is not None and started <= stamp <= now
