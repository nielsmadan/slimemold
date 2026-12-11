import os
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path

from slimemold.service_policy import installed_recipients
from slimemold.store import SCHEMA
from slimemold.sync import load_settings

DOCUMENT_SCHEMA = 1
PROBE_ERRORS = (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError)


def attempt(name: str, probe: Callable[[], str]) -> dict[str, object]:
    try:
        return {"name": name, "pass": True, "message": probe()}
    except PROBE_ERRORS as exc:
        return {"name": name, "pass": False, "message": f"{type(exc).__name__}: {exc}"}


def config_parses(config: Path, home: Path) -> str:
    load_settings(config, account_home=home)
    installed_recipients()
    return "config and service policy loaded"


def store_opens(path: Path) -> str:
    try:
        path.lstat()
    except FileNotFoundError:
        parent = next(p for p in path.parents if p.exists())
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            raise PermissionError(f"run history cannot be created under {parent}") from None
        return "no run history yet; it can be created"
    if not os.access(path, os.R_OK | os.W_OK) or not os.access(path.parent, os.W_OK | os.X_OK):
        raise PermissionError(f"run history is not writable: {path}")
    source = f"{path.absolute().as_uri()}?mode=rw"
    with closing(sqlite3.connect(source, uri=True, timeout=5, isolation_level=None)) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA):
            raise ValueError(f"store schema {version} is not supported")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("ROLLBACK")
    return "run history opened for reading and writing"


def jobs_loaded(label: str, uid: int) -> str:
    result = subprocess.run(
        ["/bin/launchctl", "print", f"gui/{uid}/{label}"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"launchd has loaded 0 of 1 jobs: {label} is not loaded")
    return "launchd has loaded 1 of 1 jobs"


def document(checks: Sequence[dict[str, object]], now: int, version: str) -> dict[str, object]:
    return {
        "schema_version": DOCUMENT_SCHEMA,
        "version": version,
        "generated_at": now,
        "checks": list(checks),
    }
