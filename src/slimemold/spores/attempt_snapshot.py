import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict
from uuid import UUID

from slimemold.runtime.launch_records import Kind
from slimemold.runtime.layout import opencode_session, valid_name
from slimemold.runtime.leftover_sessions import (
    Generation,
    StoreChangedError,
    StoreVersion,
    companion,
    copy_snapshot_file,
    database_file,
    positive_int,
    store_version,
)
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import attempt_opencode, failed_start, job_links, retirement_record
from slimemold.spores.attempt_members import PinnedLaunch, has_ownership_tables, stored
from slimemold.spores.dispatch import NAME, checked_id

CLAIMED_REPO = re.compile(r"[a-z0-9_.-]+/[a-z0-9_.-]+")
ORIGINS = "attempt_origin_starts"


class Version(TypedDict):
    incarnation: str
    revision: int


class Snapshot(TypedDict):
    version: Version
    attempts: list[JSON]


def source_version(path: Path) -> StoreVersion | None:
    if database_file(path) is None:
        if any(database_file(companion(path, suffix)) for suffix in ("-wal", "-journal", "-shm")):
            raise ValueError("orphaned dispatch database sidecar")
        return None
    return store_version(path)


def token(source: StoreVersion | None) -> Version:
    if source is None:
        return {"incarnation": "absent", "revision": 0}
    db, _, _ = source
    fingerprint = hashlib.sha256(json.dumps(source).encode()).digest()
    return {
        "incarnation": f"{db.device}:{db.inode}",
        "revision": int.from_bytes(fingerprint, "big"),
    }


def members(launch: PinnedLaunch) -> dict[str, JSON]:
    result: dict[str, JSON] = {}
    for pin in launch.processes:
        role = result.setdefault(pin.role.value, {"member_id": pin.nonce, "child": None})
        role[pin.part] = Generation(pin.pid, pin.started_at).wire()
    return result


def start_evidence(
    db: sqlite3.Connection,
    attempt: str,
    start: tuple[str, str, str] | None,
    launch: PinnedLaunch | None,
) -> JSON | None:
    if (native := attempt_opencode.stored(db, attempt)) is not None:
        if start is not None or (launch is not None and launch.key[1] != "opencode"):
            raise ValueError("conflicting dispatch start records")
        return {
            "agent": f"spore-{attempt}",
            "harness": "opencode",
            "token": attempt,
            "roots": {"opencode": native.terminal.wire()} if native.terminal is not None else {},
        }
    if start is None:
        return None
    agent, harness, marker = start
    if (
        not valid_name(agent)
        or harness not in ("codex", "pi", "claude")
        or marker != (attempt[:8] if harness == "codex" else attempt)
        or (launch and launch.key[:2] != (agent, harness))
        or (launch and harness == "codex" and launch.key[2] != marker)
    ):
        raise ValueError("inconsistent dispatch start marker")
    roots = {
        Kind(role): Generation(positive_int(pid), positive_int(stamp))
        for role, pid, stamp in db.execute(
            "SELECT role,pid,started_at FROM attempt_roots WHERE attempt_id=?", (attempt,)
        )
    }
    if any(role.harness != harness for role in roots) or len(set(roots.values())) != len(roots):
        raise ValueError("inconsistent dispatch start roots")
    return {
        "agent": agent,
        "harness": harness,
        "token": marker,
        "roots": {role.value: root.wire() for role, root in roots.items()},
    }


def readiness_evidence(
    db: sqlite3.Connection, tables: set[str]
) -> dict[str, tuple[str, str | None, int]]:
    evidence: dict[str, tuple[str, str | None, int]] = {}
    sources = [
        f"SELECT attempt_id,session,delivered,answered,failure,deadline FROM {table}"  # noqa: S608
        for table in ("attempt_readiness", "attempt_opencode")
        if table in tables
    ]
    if not sources:
        return evidence
    for attempt, session, delivered, answered, failure, stored_deadline in db.execute(
        " UNION ALL ".join(sources)
    ):
        if attempt in evidence:
            raise ValueError("conflicting dispatch readiness records")
        deadline = positive_int(stored_deadline)
        if failure is not None:
            if not isinstance(failure, str) or not failure.strip():
                raise ValueError("invalid dispatch readiness failure")
            evidence[attempt] = ("failed", None, deadline)
        elif delivered == 1 and answered == 1:
            evidence[attempt] = ("verified", session, deadline)
        else:
            evidence[attempt] = ("pending", None, deadline)
    return evidence


def pull_claims(db: sqlite3.Connection) -> dict[str, list[JSON]]:
    held: dict[str, list[JSON]] = {}
    for attempt, repo, number, known in db.execute(
        "SELECT p.attempt_id,p.repo,p.number,a.attempt_id IS NOT NULL FROM attempt_pulls p "
        "LEFT JOIN attempts a ON a.attempt_id=p.attempt_id ORDER BY p.repo,p.number"
    ):
        if not known or CLAIMED_REPO.fullmatch(repo) is None:
            raise ValueError("invalid dispatch pull claim")
        held.setdefault(attempt, []).append({"repo": repo, "number": positive_int(number)})
    return held


type RetirementEvidence = tuple[object, object, object, object, object, object]


def retirement_evidence(db: sqlite3.Connection) -> dict[str, RetirementEvidence]:
    retirements: dict[str, RetirementEvidence] = {}
    if records := retirement_record.source(db):
        for attempt, receipt, sid, requested, queued, exited, harness in db.execute(
            f"SELECT attempt_id,receipt,session,requested_at,queued_at,exited_at,harness FROM {records}"  # noqa: S608
        ):
            if attempt in retirements:
                raise ValueError("duplicate retirement for a dispatch attempt")
            retirements[attempt] = (receipt, sid, requested, queued, exited, harness)
    if (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
            (attempt_opencode.RETIREMENTS_TABLE,),
        ).fetchone()
        is not None
    ):
        for attempt, receipt, sid, requested, queued, exited in db.execute(
            "SELECT attempt_id,receipt,session,requested_at,queued_at,exited_at "
            "FROM attempt_opencode_retirements WHERE failed=0"
        ):
            if attempt in retirements:
                raise ValueError("duplicate retirement for a dispatch attempt")
            retirements[attempt] = (receipt, sid, requested, queued, exited, "opencode")
    return retirements


def retirement_projection(
    record: RetirementEvidence | None,
    state: str,
    launch: PinnedLaunch | None,
    sid: str | None,
) -> JSON:
    if record is None:
        return {}
    receipt, session, requested, queued, exited, harness = record
    if state != "live" or launch is None or launch.key[1] != harness or session != sid:
        raise ValueError("retirement lacks its pinned session")
    return {"retirement": retirement_state(receipt, requested, queued, exited)}


def retirement_state(receipt: object, requested: object, queued: object, exited: object) -> str:
    checked_id(receipt, "retirement receipt")
    positive_int(requested)
    for stamp in (s for s in (queued, exited) if s is not None):
        positive_int(stamp)
    return "exited" if exited is not None else ("accepted" if queued is not None else "requested")


def failed_evidence(
    db: sqlite3.Connection, tables: set[str], retirements: dict[str, RetirementEvidence]
) -> dict[str, tuple[object, ...]]:
    failed = (
        {
            row[0]: row[1:]
            for row in db.execute(
                "SELECT attempt_id,receipt,requested_at,queued_at,exited_at,session,harness,launch "
                "FROM attempt_failed_start_retirements"
            )
        }
        if failed_start.TABLE in tables
        else {}
    )
    if failed.keys() & retirements.keys():
        raise ValueError("duplicate retirement for a dispatch attempt")
    return failed


def unpinned_failed_evidence(
    db: sqlite3.Connection,
    tables: set[str],
    retirements: dict[str, RetirementEvidence],
    failed: dict[str, tuple[object, ...]],
) -> dict[str, tuple[object, ...]]:
    unpinned = (
        {
            row[0]: row[1:]
            for row in db.execute(
                "SELECT attempt_id,receipt,requested_at,exited_at,harness,processes "
                "FROM attempt_unpinned_retirements"
            )
        }
        if failed_start.UNPINNED_TABLE in tables
        else {}
    )
    if unpinned.keys() & (retirements.keys() | failed.keys()):
        raise ValueError("duplicate retirement for a dispatch attempt")
    return unpinned


def failed_projection(
    db: sqlite3.Connection,
    attempt: str,
    launch: PinnedLaunch | None,
    record: tuple[object, ...] | None,
) -> JSON:
    if record is None:
        return {}
    if launch is None or record[4:] != (
        failed_start.session_for(db, attempt, launch),
        launch.key[1],
        failed_start.signature(launch),
    ):
        raise ValueError("failed-start retirement lacks its original launch")
    return {"failed_start_retirement": retirement_state(record[0], record[1], record[2], record[3])}


def unpinned_failed_projection(
    db: sqlite3.Connection,
    attempt: str,
    launch: PinnedLaunch | None,
    record: tuple[object, ...] | None,
) -> JSON:
    if record is None:
        return {}
    if launch is not None:
        raise ValueError("failed-start retirement conflicts with a pinned launch")
    unpinned = failed_start.unpinned_for(db, attempt)
    if record[3:] != (unpinned.key[1], failed_start.unpinned_signature(unpinned)):
        raise ValueError("failed-start retirement lacks its original launch")
    return {"failed_start_retirement": retirement_state(record[0], record[1], None, record[2])}


def opencode_failed_evidence(
    db: sqlite3.Connection, tables: set[str], retirements: dict[str, RetirementEvidence]
) -> dict[str, tuple[object, ...]]:
    if attempt_opencode.RETIREMENTS_TABLE not in tables:
        return {}
    found = {
        row[0]: row[1:]
        for row in db.execute(
            "SELECT attempt_id,receipt,requested_at,queued_at,exited_at,session,launch "
            "FROM attempt_opencode_retirements WHERE failed=1"
        )
    }
    if found.keys() & retirements.keys():
        raise ValueError("duplicate retirement for a dispatch attempt")
    return found


def opencode_failed_projection(
    db: sqlite3.Connection,
    attempt: str,
    record: tuple[object, ...] | None,
) -> JSON:
    if record is None:
        return {}
    native = attempt_opencode.stored(db, attempt)
    failed = attempt_opencode.failed_row(db, attempt)
    if (
        native is None
        or failed is None
        or record[4:] != (failed[1], attempt_opencode.signature(native))
    ):
        raise ValueError("failed-start retirement lacks its original launch")
    return {"failed_start_retirement": retirement_state(record[0], record[1], record[2], record[3])}


def _merged_finishes(db: sqlite3.Connection, tables: set[str]) -> dict[str, str]:
    finishes = (
        dict(db.execute("SELECT attempt_id,receipt FROM attempt_finishes"))
        if "attempt_finishes" in tables
        else {}
    )
    if attempt_opencode.FINISHES_TABLE in tables:
        for attempt, receipt in db.execute(
            "SELECT attempt_id,receipt FROM attempt_opencode_finishes"
        ):
            if attempt in finishes:
                raise ValueError("conflicting dispatch finish records")
            finishes[attempt] = receipt
    return finishes


def _merged_acceptances(db: sqlite3.Connection, tables: set[str]) -> dict[str, int]:
    acceptances = (
        {
            attempt: positive_int(accepted_at)
            for attempt, accepted_at in db.execute(
                "SELECT attempt_id,accepted_at FROM attempt_acceptances"
            )
        }
        if "attempt_acceptances" in tables
        else {}
    )
    if attempt_opencode.ACCEPTANCES_TABLE in tables:
        for attempt, accepted_at in db.execute(
            "SELECT attempt_id,accepted_at FROM attempt_opencode_acceptances"
        ):
            if attempt in acceptances:
                raise ValueError("conflicting dispatch acceptance records")
            acceptances[attempt] = positive_int(accepted_at)
    return acceptances


def _merged_exits(db: sqlite3.Connection, tables: set[str]) -> set[str]:
    exits = (
        {r[0] for r in db.execute("SELECT finish_receipt FROM attempt_exits")}
        if "attempt_exits" in tables
        else set()
    )
    if attempt_opencode.SHUTDOWNS_TABLE in tables:
        exits.update(
            r[0]
            for r in db.execute(
                "SELECT finish_receipt FROM attempt_opencode_shutdowns WHERE exited_at IS NOT NULL"
            )
        )
    return exits


def origin_pins(db: sqlite3.Connection, tables: set[str]) -> dict[str, JSON]:
    if ORIGINS not in tables:
        return {}
    found: dict[str, JSON] = {}
    columns = "attempt_id,agent,harness,launch_id,pid,started_at,native_session_id,failure"
    for attempt, agent, harness, launch_id, pid, began, sid, failure in db.execute(
        f"SELECT {columns} FROM {ORIGINS}"  # noqa: S608
    ):
        if (
            agent == f"spore-{attempt}"
            and harness == "antigravity"
            and launch_id == attempt
            and failure is None
        ):
            try:
                process = Generation(positive_int(pid), positive_int(began))
                canonical = None if not isinstance(sid, str) else str(UUID(sid))
            except (TypeError, ValueError):
                continue
            if isinstance(sid, str) and canonical == sid:
                found[attempt] = {"process": process.wire(), "session": sid}
    return found


def _attempt_rows(
    db: sqlite3.Connection, jobs: Mapping[str, job_links.JobLink], *, include_jobs: bool
) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = db.execute(
        "SELECT a.attempt_id,r.project,r.task,r.lead FROM attempts a "
        "JOIN requests r USING(receipt) ORDER BY a.attempt_id"
    ).fetchall()
    return [row for row in rows if include_jobs or row[0] not in jobs]


def verify_session(attempt: str, sid: str | None, launch: PinnedLaunch | None) -> None:
    if not isinstance(sid, str) or launch is None:
        raise ValueError("verified readiness lacks a valid launch or native session")
    if launch.key[1] == "opencode":
        if sid != opencode_session(attempt):
            raise ValueError("OpenCode session differs from its attempt")
    elif str(UUID(sid)) != sid:
        raise ValueError("verified readiness lacks a valid native session")
    elif launch.key[1] != "codex" and UUID(sid) != UUID(attempt):
        raise ValueError("native session differs from its attempt")


def inventory(db: sqlite3.Connection, *, include_jobs: bool = False) -> list[JSON]:
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported dispatch schema")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    db.execute("SELECT project,task,lead,profile,brief,receipt FROM requests LIMIT 0")
    ownership = has_ownership_tables(db)
    if ("attempt_starts" in tables) != ("attempt_roots" in tables):
        raise ValueError("incomplete dispatch start schema")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("inconsistent dispatch relationships")
    if "attempts" not in tables:
        if any(name.startswith("attempt_") for name in tables):
            raise ValueError("dispatch attempts table is missing")
        return []
    jobs = job_links.all_links(db)
    starts = (
        {
            attempt: (agent, harness, marker)
            for attempt, agent, harness, marker in db.execute(
                "SELECT attempt_id,agent,harness,token FROM attempt_starts"
            )
        }
        if "attempt_starts" in tables
        else {}
    )
    readiness = readiness_evidence(db, tables)
    finishes = _merged_finishes(db, tables)
    acceptances = _merged_acceptances(db, tables)
    exits = _merged_exits(db, tables)
    retirements = retirement_evidence(db)
    failed = failed_evidence(db, tables, retirements)
    unpinned_failed = unpinned_failed_evidence(db, tables, retirements, failed)
    oc_failed = opencode_failed_evidence(db, tables, retirements)
    if (failed.keys() | unpinned_failed.keys()) & oc_failed.keys():
        raise ValueError("duplicate retirement for a dispatch attempt")
    pulls = pull_claims(db) if "attempt_pulls" in tables else {}
    drops = (
        {r[0] for r in db.execute("SELECT attempt_id FROM attempt_drops")}
        if "attempt_drops" in tables
        else set()
    )
    origins = origin_pins(db, tables)
    result: list[JSON] = []
    for attempt, project, task, lead in _attempt_rows(db, jobs, include_jobs=include_jobs):
        link = jobs.get(attempt)
        checked_id(attempt, "attempt ID")
        if not valid_name(project) or not valid_name(task) or not valid_name(lead):
            raise ValueError("invalid dispatch task identity")
        launch = stored(db, attempt) if ownership else None
        start = start_evidence(db, attempt, starts.get(attempt), launch)
        outcome, sid, deadline = readiness.get(attempt, ("unobserved", None, None))
        finish = finishes.get(attempt)
        state = "unknown"
        if outcome == "verified":
            verify_session(attempt, sid, launch)
            state = "live"
        if attempt in finishes:
            checked_id(finish, "finish receipt")
            if state != "live":
                raise ValueError("finished attempt lacks verified readiness")
            state = "verified_exit" if finish in exits else "finish_requested"
        native_oc = attempt_opencode.stored(db, attempt) if ownership else None
        oc_pane = (
            {"opencode_pane": native_oc.pane.wire()}
            if native_oc is not None and native_oc.pane is not None and native_oc.server is None
            else {}
        )
        failed_info = (
            opencode_failed_projection(db, attempt, oc_failed.get(attempt))
            if attempt in oc_failed
            else unpinned_failed_projection(db, attempt, launch, unpinned_failed.get(attempt))
            if attempt in unpinned_failed
            else failed_projection(db, attempt, launch, failed.get(attempt))
        )
        row: JSON = {
            "task": f"{project}/{task}",
            "lead": lead,
            "attempt": attempt,
            "state": state,
            "state_at": acceptances.get(attempt) if state == "finish_requested" else None,
            "start_marked": start is not None,
            "start": start,
            "readiness": outcome,
            "readiness_deadline": deadline,
            "launch_key": list(launch.key) if launch else None,
            "native_session_id": sid,
            "members": members(launch) if launch else {},
            "pulls": pulls.get(attempt, []),
            "dropped": attempt in drops,
            **oc_pane,
            **({"origin": origins[attempt]} if attempt in origins else {}),
            **({"job": link.job} if link is not None else {}),
            **({"finish_receipt": finish} if finish is not None else {}),
            **failed_info,
            **retirement_projection(retirements.get(attempt), state, launch, sid),
        }
        result.append(row)
    return result


def checkpoint_copy(db: sqlite3.Connection, wal_size: int) -> None:
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    busy, frames, applied = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    # SQLite can silently ignore damaged frames when it rebuilds a WAL index.
    if busy or frames <= 0 or frames != applied or wal_size != 32 + frames * (24 + page_size):
        raise ValueError("dispatch WAL could not be fully recovered")


def snapshot_query[T](
    path: Path,
    read: Callable[[sqlite3.Connection | None], T],
    *,
    scratch_dir: Path | None = None,
) -> tuple[StoreVersion | None, T]:
    source = source_version(path)
    if source is None:
        result = read(None)
    else:
        database, wal, _ = source
        with TemporaryDirectory(prefix="slimemold-dispatch-", dir=scratch_dir) as scratch:
            copy = Path(scratch) / path.name
            copy_snapshot_file(path, copy, database)
            query = "?mode=ro&immutable=1"
            if wal is not None and wal.size:
                copy_snapshot_file(companion(path, "-wal"), companion(copy, "-wal"), wal)
                query = "?mode=rw"
            with closing(sqlite3.connect(copy.as_uri() + query, uri=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                if wal is not None and wal.size:
                    checkpoint_copy(db, wal.size)
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                result = read(db)
    if source != source_version(path):
        raise StoreChangedError("database changed during snapshot")
    return source, result


def read_snapshot(
    directory: Path, *, scratch_dir: Path | None = None, include_jobs: bool = False
) -> Snapshot | None:
    try:
        source, attempts = snapshot_query(
            directory / NAME,
            lambda db: inventory(db, include_jobs=include_jobs) if db is not None else [],
            scratch_dir=scratch_dir,
        )
        return {"version": token(source), "attempts": attempts}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def read_version(directory: Path) -> Version | None:
    try:
        return token(source_version(directory / NAME))
    except (OSError, ValueError):
        return None
