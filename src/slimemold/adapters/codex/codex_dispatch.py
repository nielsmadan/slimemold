import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.launch_records import Kind, identity
from slimemold.runtime.leftover_sessions import Generation, LaunchKey
from slimemold.runtime.self_exit import Process, ancestors
from slimemold.spores.attempt_members import PinnedLaunch, ProcessPin
from slimemold.spores.attempt_readiness import reports_generation
from slimemold.spores.dispatch import checked_id, transaction
from slimemold.spores.dispatch_observation import read_report, report_environment, store_identity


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

    def untracked(self) -> bool:
        directory = self.directory.resolve()
        store = store_identity(directory)
        if store is None:
            return False
        with transaction(directory, initialize=False, read_only=True, timeout=0) as db:
            roots = recorded_roots(db, self.key)
        if store_identity(directory) != store:
            raise ValueError("dispatch store changed during lookup")
        return roots is None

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


def native_matches(
    pin: ProcessPin, session: str, env: Mapping[str, str], remaining: Callable[[], float]
) -> bool:
    native_env = report_environment(env)
    return reports_generation(
        lambda args: read_report(args, native_env, remaining), "codex", session, pin
    )


def dispatch_host(endpoint: Path, env: Mapping[str, str]) -> DispatchHost | None:
    launch = identity(env, Kind.CODEX_SERVER)
    if launch is None or endpoint.name != f"codex-{launch.agent}-{launch.id}.sock":
        return None
    return DispatchHost(launch.directory.parent, (launch.agent, "codex", launch.id))
