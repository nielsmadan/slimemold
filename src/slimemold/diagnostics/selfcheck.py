import os
import sqlite3
import stat
import subprocess
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from slimemold.config import clock_service, recipient_list, service_policy
from slimemold.config.sync import load_settings
from slimemold.runtime._build import Build
from slimemold.runtime.store import SCHEMA, SELECT, decode

DOCUMENT_SCHEMA = 1
MAGIC = b"SQLite format 3\x00"
WAL = b"\x02"
PROBE_ERRORS = (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError)


@dataclass(frozen=True)
class ClockSetup:
    policy: service_policy.ClockPolicy | OSError | ValueError
    expected: bool
    service_config: Path | None


def attempt(name: str, probe: Callable[[], str]) -> dict[str, object]:
    try:
        return {"name": name, "pass": True, "message": probe()}
    except PROBE_ERRORS as exc:
        return {"name": name, "pass": False, "message": f"{type(exc).__name__}: {exc}"}


def policy_observation() -> service_policy.ClockPolicy | OSError | ValueError:
    try:
        return service_policy.installed_policy()
    except (OSError, ValueError) as exc:
        return exc


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def clock_setup_evidence(
    home: Path, store: Path, policy: service_policy.ClockPolicy | OSError | ValueError
) -> bool:
    if isinstance(policy, service_policy.ClockPolicy):
        if policy.administrator_list is not None:
            return True
    elif not isinstance(policy, FileNotFoundError):
        return True
    try:
        return (
            _present(clock_service.SERVICE_CONFIG)
            or _present(home / clock_service.USER_CONFIG)
            or _service_history(store)
        )
    except PROBE_ERRORS:
        return True


def config_parses(
    config: Path,
    home: Path,
    *,
    setup: ClockSetup,
    manifest_expects_recipients: Callable[[], bool],
    uid: int,
) -> str:
    settings = load_settings(config, account_home=home)
    policy = setup.policy
    if isinstance(policy, (OSError, ValueError)):
        raise policy
    names = recipient_list.installed(config)
    if (
        names is None
        and policy.administrator_list is None
        and not setup.expected
        and not settings.config_recipients
        and not manifest_expects_recipients()
    ):
        return "config and service policy loaded; recipients not set up"
    recipient_list.bound(names, policy)
    if setup.service_config is not None:
        clock_service.read_clock_service_config(
            setup.service_config, home, uid=uid, require_protected=True
        )
        loaded = "config, service policy, and clock service config loaded"
    else:
        loaded = "config and service policy loaded"
    if names is None or not settings.config_recipients:
        return loaded
    return f"{loaded}; {recipient_list.key_note(names, settings.config_recipients)}"


def _open_history(path: Path) -> sqlite3.Connection:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"run history is not a regular file: {path}")
    if not os.access(path, os.R_OK | os.W_OK) or not os.access(path.parent, os.W_OK | os.X_OK):
        raise PermissionError(f"run history is not writable: {path}")
    with path.open("rb") as stream:
        header = stream.read(20)
    if header and (not header.startswith(MAGIC) or WAL in header[18:20]):
        raise ValueError("run history is not a rollback-journal SQLite database")
    source = f"{path.absolute().as_uri()}?mode=ro"
    return sqlite3.connect(source, uri=True, timeout=5)


def _service_history(path: Path) -> bool:
    if not _present(path):
        return False
    with closing(_open_history(path)) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA:
            raise ValueError(f"store schema {version} is not supported")
        rows = connection.execute(f"{SELECT} WHERE kind = 'run-start' ORDER BY seq DESC")
        return any(decode(row).body["service"] is True for row in rows)


def store_opens(path: Path) -> str:
    if not _present(path):
        parent = next(p for p in path.parents if p.exists())
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            raise PermissionError(f"run history cannot be created under {parent}") from None
        return "no run history yet; it can be created"
    with closing(_open_history(path)) as connection:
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
    lookup = clock_service.query_launchd_label(
        label,
        uid,
        timeout_secs=clock_service.LAUNCHCTL_TIMEOUT_SECS,
        runner=lambda argv: subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=clock_service.LAUNCHCTL_TIMEOUT_SECS,
            check=False,
        ),
    )
    if lookup.conflict:
        raise ValueError(
            f"launchd has loaded 2 of 1 jobs: {label} is loaded in both {lookup.conflict_domains()}"
        )
    if lookup.errors:
        first_error = lookup.errors[0].error
        if (
            not lookup.found
            and first_error is not None
            and all(probe.error is not None for probe in lookup.errors)
        ):
            raise first_error
        raise ValueError(f"could not ask launchd about {label}: {lookup.error_summary()}")
    if not lookup.found:
        if service_policy.installed_start_decision().decision == "paused":
            return f"{label} is not loaded while the pause marker is present"
        raise ValueError(f"launchd has loaded 0 of 1 jobs: {label} is not loaded")
    return "launchd has loaded 1 of 1 jobs"


def document(checks: Sequence[dict[str, object]], now: int, build: Build) -> dict[str, object]:
    return {
        "schema_version": DOCUMENT_SCHEMA,
        "version": build.version,
        "commit": build.commit,
        "generated_at": now,
        "checks": list(checks),
    }
