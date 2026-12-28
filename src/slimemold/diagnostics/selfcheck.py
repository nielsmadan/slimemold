import os
import sqlite3
import stat
import subprocess
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path

from slimemold.config import clock_service, recipient_list, service_policy
from slimemold.config.sync import load_settings
from slimemold.runtime._build import Build
from slimemold.runtime.store import SCHEMA

DOCUMENT_SCHEMA = 1
NOT_FOUND = 113
MAGIC = b"SQLite format 3\x00"
WAL = b"\x02"
PROBE_ERRORS = (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError)


def attempt(name: str, probe: Callable[[], str]) -> dict[str, object]:
    try:
        return {"name": name, "pass": True, "message": probe()}
    except PROBE_ERRORS as exc:
        return {"name": name, "pass": False, "message": f"{type(exc).__name__}: {exc}"}


def config_parses(
    config: Path,
    home: Path,
    *,
    service_config: Path | None = None,
    uid: int | None = None,
) -> str:
    settings = load_settings(config, account_home=home)
    policy = service_policy.installed_policy()
    names = recipient_list.installed(config)
    recipient_list.bound(names, policy)
    if service_config is not None:
        clock_service.read_clock_service_config(
            service_config,
            home,
            uid=uid,
            require_protected=True,
        )
        loaded = "config, service policy, and clock service config loaded"
    else:
        loaded = "config and service policy loaded"
    if names is None or not settings.config_recipients:
        return loaded
    return f"{loaded}; {recipient_list.key_note(names, settings.config_recipients)}"


def store_opens(path: Path) -> str:
    try:
        attrs = path.lstat()
    except FileNotFoundError:
        parent = next(p for p in path.parents if p.exists())
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            raise PermissionError(f"run history cannot be created under {parent}") from None
        return "no run history yet; it can be created"
    if not stat.S_ISREG(attrs.st_mode):
        raise ValueError(f"run history is not a regular file: {path}")
    if not os.access(path, os.R_OK | os.W_OK) or not os.access(path.parent, os.W_OK | os.X_OK):
        raise PermissionError(f"run history is not writable: {path}")
    with path.open("rb") as stream:
        header = stream.read(20)
    if header and (not header.startswith(MAGIC) or WAL in header[18:20]):
        raise ValueError("run history is not a rollback-journal SQLite database")
    source = f"{path.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(source, uri=True, timeout=5)) as connection:
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            raise ValueError(
                "run history has an unfinished write; the next clock run recovers it"
            ) from exc
    if version not in (0, SCHEMA):
        raise ValueError(f"store schema {version} is not supported")
    return "run history is readable and writable by this user"


def jobs_loaded(label: str, uid: int) -> str:
    result = subprocess.run(
        ["/bin/launchctl", "print", f"gui/{uid}/{label}"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if result.returncode == NOT_FOUND:
        if service_policy.installed_start_decision().decision == "paused":
            return f"{label} is not loaded while the pause marker is present"
        raise ValueError(f"launchd has loaded 0 of 1 jobs: {label} is not loaded")
    if result.returncode != 0:
        raise ValueError(
            f"could not ask launchd about {label}: launchctl exited {result.returncode}"
        )
    return "launchd has loaded 1 of 1 jobs"


def document(checks: Sequence[dict[str, object]], now: int, build: Build) -> dict[str, object]:
    return {
        "schema_version": DOCUMENT_SCHEMA,
        "version": build.version,
        "commit": build.commit,
        "generated_at": now,
        "checks": list(checks),
    }
