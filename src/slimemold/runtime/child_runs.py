import json
import os
import re
from itertools import islice
from pathlib import Path

from slimemold.runtime.files import read_file
from slimemold.runtime.launch_records import check_directory
from slimemold.runtime.layout import HOME_KEYS, valid_name
from slimemold.runtime.leftover_sessions import READ_ERRORS, native_session

RUN_LOG = "PRATFALL_RUN_LOG"
DIRECTORY = "child-runs"
LOG_LIMIT = 8192
LOG_BYTES = 4 * 1024 * 1024
TOTAL_BYTES = 64 * 1024 * 1024
_LOG_NAME = re.compile(r"([a-z0-9_-]+)\.([0-9a-f]{8}|[0-9a-f]{32})\.jsonl")

type LogKey = tuple[str, str]
type ChildSession = tuple[str, str]


def log_path(clock: Path, agent: str, launch_id: str) -> Path:
    return clock / DIRECTORY / f"{agent}.{launch_id}.jsonl"


def log_key(name: str) -> LogKey | None:
    match = _LOG_NAME.fullmatch(name)
    return (match[1], match[2]) if match is not None and valid_name(match[1]) else None


def child_session(line: bytes) -> ChildSession | None:
    row = json.loads(line)
    if not isinstance(row, dict):
        raise TypeError("invalid child run record")
    if type(row.get("schema_version")) is not int or row["schema_version"] != 1:
        raise ValueError("unknown child run schema")
    harness = row.get("agent")
    if not isinstance(harness, str) or "native_session_id" not in row:
        raise ValueError("invalid child run record")
    if harness not in HOME_KEYS:
        return None
    session = native_session(row["native_session_id"])
    return (harness, session) if session is not None else None


def parse_log(raw: bytes) -> tuple[frozenset[ChildSession], bool]:
    found: set[ChildSession] = set()
    damaged = False
    for line in raw.splitlines():
        try:
            session = child_session(line)
        except (TypeError, ValueError, RecursionError):
            damaged = True
        else:
            if session is not None:
                found.add(session)
    return frozenset(found), damaged


def read_logs(clock: Path) -> tuple[dict[LogKey, frozenset[ChildSession]], bool]:
    directory = clock / DIRECTORY
    try:
        check_directory(directory)
        with os.scandir(directory) as entries:
            names = [entry.name for entry in islice(entries, LOG_LIMIT + 1)]
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        return {}, True
    if len(names) > LOG_LIMIT:
        return {}, True
    logs: dict[LogKey, frozenset[ChildSession]] = {}
    damaged = False
    remaining = TOTAL_BYTES
    for name in sorted(names):
        key = log_key(name)
        if key is None:
            damaged = True
            continue
        try:
            raw = read_file(directory / name, min(LOG_BYTES, remaining), private=True)
        except READ_ERRORS:
            damaged = True
            continue
        if raw is None:
            continue
        remaining -= len(raw)
        logs[key], bad = parse_log(raw)
        damaged = damaged or bad
    return logs, damaged
