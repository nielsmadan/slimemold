import fcntl
import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from slimemold.adapters.antigravity.antigravity_startup import (
    PERMANENT_STARTUP_PREFIX,
    STARTUP_LIMIT,
    Startup,
)
from slimemold.config.launcher_file import read_launcher_file
from slimemold.config.sync import load_settings
from slimemold.runtime.files import replace_file
from slimemold.runtime.launch_records import Kind, check_directory, read_member, session_id
from slimemold.runtime.leftover_sessions import FileVersion, Member, member, member_files, version
from slimemold.runtime.self_exit import Process, processes
from slimemold.sessions.launch_retention import SCAN_LIMIT
from slimemold.spores.attempt_origin import RECORD_MODE, unique_fields

SPORE_HANDLE = re.compile(r"spore-[0-9a-f]{32}")
LOCK_BUDGET = 3.0
LOCK_POLL = 0.05
OPEN_RECORD_KEYS = frozenset(
    {
        "schema_version",
        "agent",
        "launch_id",
        "harness",
        "member",
        "member_id",
        "owner",
        "child",
        "session_id",
        "home",
        "ended_at",
    }
)
OWNER_KEYS = frozenset({"pid", "started_at"})
ROOT_RECORD_KEYS = frozenset(
    {
        "schema_version",
        "handle",
        "native_session_id",
        "pid",
        "started_at",
    }
)
READ_ERRORS = (OSError, TypeError, ValueError, RecursionError)


@dataclass(frozen=True)
class Result:
    closed: int
    errors: tuple[str, ...] = ()


def _iso_utc(unix_seconds: int) -> str:
    return (
        datetime.fromtimestamp(unix_seconds, UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _open_permanent_record(path: Path) -> tuple[Member, dict[str, object]] | None:
    try:
        raw = read_member(path)
        item = member(path)
    except READ_ERRORS:
        return None
    if (
        item.kind is not Kind.ANTIGRAVITY
        or item.ended_at is not None
        or SPORE_HANDLE.fullmatch(item.key[0]) is not None
    ):
        return None
    owner = raw.get("owner")
    if (
        raw.keys() != OPEN_RECORD_KEYS
        or raw.get("ended_at") is not None
        or not isinstance(owner, dict)
        or owner.keys() != OWNER_KEYS
    ):
        return None
    return item, raw


def _matches_root_file(data: Mapping[str, object], item: Member) -> bool:
    if data.keys() != ROOT_RECORD_KEYS:
        return False
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
        or data.get("handle") != item.key[0]
        or type(data.get("pid")) is not int
        or data["pid"] != item.owner.pid
        or data.get("started_at") != _iso_utc(item.owner.started_at)
    ):
        return False
    native = data.get("native_session_id")
    if not isinstance(native, str) or session_id(native) is None:
        return False
    return item.session is None or native == item.session


def _matches_slot_file(data: Mapping[str, object], item: Member) -> bool:
    try:
        parsed = Startup.parse(data)
    except (TypeError, ValueError):
        return False
    if parsed.dispatched or parsed.origin is not None or parsed.generation != item.owner:
        return False
    record = parsed.launch_record
    if record is None:
        return False
    return (
        record.get("agent") == item.key[0]
        and record.get("launch_id") == item.key[2]
        and record.get("member_id") == item.nonce
    )


def _same_home(record_home: str | None, dir_info: os.stat_result) -> bool:
    if record_home is None:
        return True
    try:
        info = os.stat(record_home)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return (info.st_dev, info.st_ino) == (dir_info.st_dev, dir_info.st_ino)


def cleanup_startup_files(antigravity_home: Path, item: Member) -> int:
    dir_fd = os.open(antigravity_home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    removed = 0
    try:
        dir_info = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_info.st_mode) or dir_info.st_uid != os.getuid():
            raise ValueError(f"Antigravity home is not owned by this user: {antigravity_home}")
        if not _same_home(item.home, dir_info):
            return 0
        for name in sorted(os.listdir(dir_fd)):
            if not name.startswith(PERMANENT_STARTUP_PREFIX):
                continue
            if _remove_matching_file(dir_fd, name, item):
                removed += 1
    finally:
        os.close(dir_fd)
    return removed


def _read_startup_file(dir_fd: int, name: str) -> tuple[os.stat_result, dict[str, object]] | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != RECORD_MODE
            ):
                return None
            raw = stream.read(STARTUP_LIMIT + 1)
    except OSError:
        return None
    if len(raw) > STARTUP_LIMIT:
        return None
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return (info, data) if isinstance(data, dict) else None


def _remove_matching_file(dir_fd: int, name: str, item: Member) -> bool:
    loaded = _read_startup_file(dir_fd, name)
    if loaded is None:
        return False
    info, data = loaded
    matched = (
        _matches_root_file(data, item)
        if name.endswith(".root.json")
        else _matches_slot_file(data, item)
    )
    if not matched:
        return False
    try:
        current = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return False
    if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
        return False
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    return True


@contextmanager
def _try_launch_lock(directory: Path, deadline: float) -> Iterator[bool]:
    lock_path = directory.parent / "launch.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(lock_path, flags, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    yield False
                    return
                time.sleep(min(LOCK_POLL, remaining))
        yield True
    finally:
        os.close(fd)


@dataclass(frozen=True)
class _Candidate:
    path: Path
    file_version: FileVersion
    item: Member


def _reverify_candidate(candidate: _Candidate) -> tuple[Member, dict[str, object]] | None:
    try:
        current_version = version(candidate.path.lstat())
    except FileNotFoundError:
        return None
    if current_version != candidate.file_version:
        return None
    loaded = _open_permanent_record(candidate.path)
    return loaded if loaded is not None and loaded[0] == candidate.item else None


def _close_candidate(
    launches_dir: Path,
    candidate: _Candidate,
    antigravity_home: Path | None,
    now: int,
    deadline: float,
) -> Literal["closed", "skipped", "busy"]:
    if now < candidate.item.owner.started_at:
        return "skipped"
    with _try_launch_lock(launches_dir, deadline) as acquired:
        if not acquired:
            return "busy"
        loaded = _reverify_candidate(candidate)
        if loaded is None:
            return "skipped"
        item, raw = loaded
        if antigravity_home is not None:
            cleanup_startup_files(antigravity_home, item)
        closed = {**raw, "ended_at": now, "ended_at_observed": True}
        replace_file(candidate.path, json.dumps(closed) + "\n")
    return "closed"


def _snapshot_processes() -> Mapping[int, Process] | None:
    try:
        table = processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return table if os.getpid() in table else None


def reconcile(
    launches_dir: Path,
    antigravity_home: Path | None,
    now: int,
    *,
    lock_timeout: float = LOCK_BUDGET,
) -> Result:
    try:
        files = member_files(launches_dir, limit=SCAN_LIMIT)
    except FileNotFoundError:
        return Result(0)
    check_directory(launches_dir)
    candidates: list[_Candidate] = []
    for path, file_version in sorted(files.items()):
        loaded = _open_permanent_record(path)
        if loaded is not None:
            candidates.append(_Candidate(path, file_version, loaded[0]))
    if not candidates:
        return Result(0)
    table = _snapshot_processes()
    if table is None:
        return Result(0)
    ended_candidates = [
        candidate for candidate in candidates if not candidate.item.owner.live(table)
    ]
    if not ended_candidates:
        return Result(0)
    deadline = time.monotonic() + lock_timeout
    closed_count = 0
    errors: list[str] = []
    for candidate in ended_candidates:
        try:
            outcome = _close_candidate(launches_dir, candidate, antigravity_home, now, deadline)
        except (OSError, ValueError) as exc:
            errors.append(f"{candidate.path.name}: {exc}")
            continue
        if outcome == "busy":
            break
        if outcome == "closed":
            closed_count += 1
    return Result(closed_count, tuple(errors))


def configured_antigravity(
    config_home: Path,
    account_home: Path,
    *,
    config: Path | None = None,
) -> tuple[Path | None, Path | None]:
    sync_path = config or config_home / "slimemold/config.toml"
    sync_home: Path | None = None
    launcher_path = config_home / "slimemold/launcher.toml"
    try:
        settings = load_settings(sync_path, account_home=account_home)
    except FileNotFoundError:
        pass
    else:
        sync_home = settings.homes.get("antigravity")
        if settings.launcher_file is not None:
            launcher_path = settings.launcher_file
    try:
        launcher_file = read_launcher_file(launcher_path, account_home)
    except FileNotFoundError:
        return sync_home, None
    profile = launcher_file.harnesses.get("antigravity")
    antigravity = launcher_file.antigravity
    app_home = profile.home if profile is not None else sync_home
    fleet_root = antigravity.fleet_root if antigravity is not None else None
    return app_home, fleet_root


def health_warning(config_home: Path, account_home: Path) -> str | None:
    try:
        app_home, fleet_root = configured_antigravity(config_home, account_home)
    except (OSError, ValueError) as exc:
        return f"Antigravity fleet root link not checked: {exc}"
    if app_home is None or fleet_root is None:
        return None
    return fleet_root_link_warning(app_home, fleet_root)


def fleet_root_link_warning(app_home: Path, fleet_root: Path) -> str | None:
    link = app_home / fleet_root.name
    try:
        info = link.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"Antigravity fleet root link {link}: {exc}"
    if not stat.S_ISLNK(info.st_mode):
        kind = "a directory" if stat.S_ISDIR(info.st_mode) else "something else"
        return (
            f"Antigravity fleet root link {link} is blocked by {kind} "
            f"(expected a symlink to {fleet_root})"
        )
    try:
        target = link.resolve(strict=True)
    except (OSError, RuntimeError):
        return f"Antigravity fleet root link {link} is broken (expected a symlink to {fleet_root})"
    try:
        expected = fleet_root.resolve(strict=True)
    except OSError:
        expected = fleet_root.resolve()
    if target != expected:
        return f"Antigravity fleet root link {link} points to {target}, not {expected}"
    return None
