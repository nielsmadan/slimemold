import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.attempt_members import PinnedLaunch, ProcessPin
from slimemold.attempt_readiness import local_rows, report_problems, reports_generation
from slimemold.clock_io import JSON
from slimemold.dispatch import checked_id, transaction
from slimemold.dispatch_observation import read_report, report_environment, store_identity
from slimemold.launch_records import Kind, identity
from slimemold.leftover_sessions import Generation, LaunchKey
from slimemold.self_exit import Process, ancestors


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


def native_matches(
    pin: ProcessPin, session: str, env: Mapping[str, str], remaining: Callable[[], float]
) -> bool:
    native_env = report_environment(env)
    return reports_generation(
        lambda args: read_report(args, native_env, remaining), "codex", session, pin
    )


REPORT_SECONDS = 5.0


def report_gap(report: JSON, session: str) -> str | None:
    if report_problems(report):
        return (
            "HooklineSinker's session report has problems, "
            "and the worker's host cannot close until it is clean"
        )
    if any(row["session"]["id"] == session for row in local_rows(report, "codex")):
        return None
    return (
        "HooklineSinker has no record of the worker's session, "
        "and the worker's host cannot close without one"
    )


def close_gap(directory: Path, reference: str, env: Mapping[str, str]) -> str | None:
    # `reference` is an attempt ID or its finish receipt.
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            row = db.execute(
                "SELECT r.session FROM attempt_readiness r JOIN attempt_launches l USING(attempt_id) "
                "LEFT JOIN attempt_finishes f USING(attempt_id) "
                "WHERE l.harness='codex' AND ? IN (r.attempt_id, f.receipt)",
                (reference,),
            ).fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None
    if row is None:
        return None
    deadline = time.monotonic() + REPORT_SECONDS
    try:
        report = read_report(
            ("hooklinesinker", "sessions", "--json"),
            report_environment(env),
            lambda: max(0.0, deadline - time.monotonic()),
        )
        return report_gap(report, row[0])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError):
        return (
            "HooklineSinker's session report cannot be read, "
            "and the worker's host cannot close without it"
        )


def dispatch_host(endpoint: Path, env: Mapping[str, str]) -> DispatchHost | None:
    launch = identity(env, Kind.CODEX_SERVER)
    if launch is None or endpoint.name != f"codex-{launch.agent}-{launch.id}.sock":
        return None
    return DispatchHost(launch.directory.parent, (launch.agent, "codex", launch.id))
