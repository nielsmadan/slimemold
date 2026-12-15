import json
import os
import select
import sqlite3
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.attempt_members import PinnedLaunch, ProcessPin
from slimemold.attempt_readiness import reports_generation
from slimemold.clock_io import JSON
from slimemold.dispatch import NAME, checked_id, transaction
from slimemold.launch_records import Kind, identity
from slimemold.leftover_sessions import Generation, LaunchKey, companion, database_file
from slimemold.self_exit import Process, ancestors

REPORT_LIMIT = 1024 * 1024


def store_identity(directory: Path) -> tuple[int, int] | None:
    uid = os.getuid()
    for path in (directory, *directory.parents):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in (0, uid)
            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
            or (path == directory and (info.st_uid != uid or info.st_mode & 0o022))
        ):
            raise ValueError("dispatch state directory is not owner-controlled")
    path = directory / NAME
    source = database_file(path)
    sidecars = [database_file(companion(path, suffix)) for suffix in ("-wal", "-shm", "-journal")]
    if source is None and any(sidecars):
        raise ValueError("dispatch database is missing but has sidecars")
    return (source.device, source.inode) if source is not None else None


def recorded_roots(db: sqlite3.Connection, key: LaunchKey) -> dict[Kind, Generation] | None:
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND "
            "name IN ('attempt_starts', 'attempt_roots')"
        )
    }
    if not tables:
        return None
    if tables != {"attempt_starts", "attempt_roots"}:
        raise ValueError("incomplete dispatch start schema")
    start = db.execute(
        "SELECT attempt_id FROM attempt_starts WHERE agent=? AND harness=? AND token=?", key
    ).fetchone()
    if start is None:
        return None
    attempt = checked_id(start[0], "attempt ID")
    if attempt[:8] != key[2]:
        raise ValueError("dispatch launcher token does not match the attempt")
    return {
        Kind(role): Generation(pid, at)
        for role, pid, at in db.execute(
            "SELECT role,pid,started_at FROM attempt_roots WHERE attempt_id=?", (attempt,)
        )
    }


@dataclass(frozen=True)
class DispatchHost:
    directory: Path
    key: LaunchKey

    def pair(
        self, members: Mapping[Kind, tuple[int, int]], table: Mapping[int, Process]
    ) -> "DispatchPair | None":
        directory = self.directory.resolve()
        store = store_identity(directory)
        if store is None:
            return None
        with transaction(directory, initialize=False, read_only=True, timeout=0) as db:
            roots = recorded_roots(db, self.key)
        if store_identity(directory) != store:
            raise ValueError("dispatch store changed during registration")
        if roots is None:
            return None
        root_pids = {r.pid for r in roots.values()}
        if (
            roots.keys() != members.keys()
            or len(root_pids) != len(roots)
            or not all(
                root.live(table)
                and root_pids.intersection(ancestors(members[role][0], table)) == {root.pid}
                for role, root in roots.items()
            )
        ):
            raise ValueError("terminal and server do not match both dispatch roots")
        return DispatchPair(
            directory,
            store,
            self.key,
            frozenset(
                (role, part, Generation(pid, int(table[pid].start.timestamp())))
                for role, pair in members.items()
                for part, pid in zip(("owner", "child"), pair, strict=True)
            ),
        )


@dataclass(frozen=True)
class DispatchPair:
    directory: Path
    store: tuple[int, int]
    key: LaunchKey
    generations: frozenset[tuple[Kind, str, Generation]]

    @property
    def owner(self) -> Generation:
        return next(
            g for role, part, g in self.generations if (role, part) == (Kind.CODEX_SERVER, "owner")
        )

    def check_store(self) -> None:
        if store_identity(self.directory) != self.store:
            raise ValueError("dispatch store changed after registration")

    def matches(self, launch: PinnedLaunch) -> bool:
        pins = {(p.role, p.part, Generation(p.pid, p.started_at)) for p in launch.processes}
        return launch.key == self.key and pins == self.generations


def read_report(
    args: tuple[str, ...], env: Mapping[str, str], remaining: Callable[[], float]
) -> JSON:
    data = bytearray()
    with subprocess.Popen(
        args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as command:
        try:
            if command.stdout is None:
                raise ValueError("native session report has no output pipe")
            while select.select([command.stdout], [], [], remaining())[0]:
                chunk = os.read(command.stdout.fileno(), min(65536, REPORT_LIMIT + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > REPORT_LIMIT:
                    raise ValueError("native session report is too large")
            else:
                raise TimeoutError("native session report timed out")
            if command.wait(timeout=remaining()):
                raise ValueError("native session report failed")
        finally:
            if command.poll() is None:
                command.kill()
    reply = json.loads(data)
    if not isinstance(reply, dict):
        raise TypeError("invalid native session report")
    return reply


def native_matches(
    pin: ProcessPin, session: str, env: Mapping[str, str], remaining: Callable[[], float]
) -> bool:
    native_env = {
        key: env[key]
        for key in ("HOME", "PATH", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME")
        if key in env
    }
    return reports_generation(
        lambda args: read_report(args, native_env, remaining), "codex", session, pin
    )


def dispatch_host(endpoint: Path, env: Mapping[str, str]) -> DispatchHost | None:
    launch = identity(env, Kind.CODEX_SERVER)
    if launch is None or endpoint.name != f"codex-{launch.agent}-{launch.id}.sock":
        return None
    return DispatchHost(launch.directory.parent, (launch.agent, "codex", launch.id))
