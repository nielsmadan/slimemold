import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from slimemold.jobs.definitions import validate_job_name
from slimemold.runtime.files import replace_file
from slimemold.runtime.launch_records import PROCESS_LIST_PREFIX
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.spores import attempt_members, dispatch, job_links
from slimemold.spores.dispatch import Choice, check_brief_size, checked_id, table_exists
from slimemold.spores.job_links import JobLink

ACTIVE_STATES = frozenset({"starting", "running", "finishing"})
TERMINAL_STATES = frozenset({"succeeded", "failed", "forced", "skipped", "missed"})
END_KINDS = frozenset({"forced", "forced_close", "still_running", "not_observed", "refused"})
LEFT_OVER_END_KINDS = frozenset({"still_running", "not_observed", "refused"})
UNVERIFIED_PRIOR_REASON = "could not verify whether previous run processes exited"
PRIOR_ATTEMPT_SCAN_LIMIT = 10
UPDATABLE_RUN_FIELDS = frozenset(
    {
        "state",
        "finish_outcome",
        "end_kind",
        "reason",
        "started_at",
        "ended_at",
        "warned_at",
        "result_text",
        "result_path",
        "alert_emitted",
    }
)
ITEM_CHUNK_SIZE = 500

JOB_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_runs (
    run_id TEXT PRIMARY KEY,
    job TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('manual', 'schedule', 'trigger')),
    slot_minute INTEGER,
    state TEXT NOT NULL CHECK (state IN (
        'starting', 'running', 'finishing', 'succeeded', 'failed', 'forced', 'skipped', 'missed'
    )),
    finish_outcome TEXT CHECK (finish_outcome IS NULL OR finish_outcome IN ('succeeded', 'failed')),
    end_kind TEXT CHECK (end_kind IS NULL OR end_kind IN ('forced', 'forced_close', 'still_running', 'not_observed', 'refused')),
    reason TEXT,
    limit_minutes INTEGER NOT NULL CHECK (limit_minutes >= 1),
    created_at INTEGER NOT NULL CHECK (created_at > 0),
    started_at INTEGER,
    ended_at INTEGER,
    watcher_pid INTEGER,
    watcher_started_at INTEGER,
    warned_at INTEGER,
    result_text TEXT,
    result_path TEXT,
    input_ids_json TEXT,
    input_path TEXT,
    alert_emitted INTEGER NOT NULL DEFAULT 0 CHECK (alert_emitted IN (0, 1)),
    item_key TEXT NOT NULL DEFAULT '',
    project TEXT
) STRICT
"""

JOB_RUNS_ACTIVE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_job_runs_active
    ON job_runs(job, item_key)
    WHERE state IN ('starting', 'running', 'finishing')
"""

JOB_RUNS_SLOT_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_job_runs_slot
    ON job_runs(job, slot_minute)
    WHERE slot_minute IS NOT NULL
"""

JOB_RUNS_LEFTOVER_INDEX = """
CREATE INDEX IF NOT EXISTS idx_job_runs_leftover
    ON job_runs(job, run_id)
    WHERE end_kind IN ('still_running', 'not_observed', 'refused')
"""

JOB_RUNS_DIGEST_INDEX = """
CREATE INDEX IF NOT EXISTS idx_job_runs_digest
    ON job_runs(job, ended_at DESC, created_at DESC)
    WHERE state IN ('succeeded', 'failed', 'forced', 'missed') AND ended_at IS NOT NULL
"""

JOB_RUN_ATTEMPTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_run_attempts (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    run_id TEXT NOT NULL REFERENCES job_runs(run_id),
    receipt TEXT NOT NULL UNIQUE REFERENCES requests(receipt),
    job TEXT NOT NULL,
    try_number INTEGER NOT NULL CHECK (try_number IN (1, 2)),
    last_result_path TEXT,
    input_path TEXT,
    UNIQUE (run_id, try_number)
) STRICT
"""

JOB_RUN_ATTEMPTS_JOB_INDEX = """
CREATE INDEX IF NOT EXISTS idx_job_run_attempts_job
    ON job_run_attempts(job)
"""

JOB_SCHEDULE_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_schedule_state (
    job TEXT PRIMARY KEY,
    last_checked_minute INTEGER NOT NULL CHECK (last_checked_minute > 0),
    pending_slot_minute INTEGER,
    last_slot_minute INTEGER
) STRICT
"""

JOB_TRIGGER_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_trigger_state (
    job TEXT PRIMARY KEY,
    last_checked_at INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    last_error_at INTEGER
) STRICT
"""

JOB_TRIGGER_ITEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_trigger_items (
    job TEXT NOT NULL,
    item_id TEXT NOT NULL,
    handed_over_run_id TEXT NOT NULL REFERENCES job_runs(run_id),
    handed_over_at INTEGER NOT NULL CHECK (handed_over_at > 0),
    PRIMARY KEY (job, item_id)
) STRICT
"""

JOB_TRIGGER_ITEM_FAILURES_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_trigger_item_failures (
    job TEXT NOT NULL,
    item_id TEXT NOT NULL,
    failures INTEGER NOT NULL CHECK (failures >= 1),
    last_run_id TEXT NOT NULL REFERENCES job_runs(run_id),
    PRIMARY KEY (job, item_id)
) STRICT
"""

JOB_ERROR_ALERTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_error_alerts (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('definition', 'trigger', 'item')),
    job TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL CHECK (created_at > 0),
    emitted INTEGER NOT NULL DEFAULT 0 CHECK (emitted IN (0, 1))
) STRICT
"""

JOB_WATCHER_RESTARTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_watcher_restarts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES job_runs(run_id) ON DELETE CASCADE,
    requested_at INTEGER NOT NULL CHECK (requested_at > 0),
    spawned_at INTEGER CHECK (spawned_at IS NULL OR spawned_at > 0)
) STRICT
"""

JOB_WATCHER_RESTARTS_RUN_INDEX = """
CREATE INDEX IF NOT EXISTS idx_job_watcher_restarts_run
    ON job_watcher_restarts(run_id, id)
"""

_RUN_COLUMNS = (
    "run_id, job, source, slot_minute, state, finish_outcome, end_kind, reason, limit_minutes, "
    "created_at, started_at, ended_at, watcher_pid, watcher_started_at, warned_at, "
    "result_text, result_path, input_ids_json, input_path, alert_emitted, item_key, project"
)
_SELECT_RUNS = (
    "SELECT run_id, job, source, slot_minute, state, finish_outcome, end_kind, reason, "
    "limit_minutes, created_at, started_at, ended_at, watcher_pid, watcher_started_at, "
    "warned_at, result_text, result_path, input_ids_json, input_path, alert_emitted, "
    "{extra} FROM job_runs"
)
_SELECT_RUNS_SUMMARY = (
    "SELECT run_id, job, source, slot_minute, state, finish_outcome, end_kind, reason, "
    "limit_minutes, created_at, started_at, ended_at, watcher_pid, watcher_started_at, "
    "warned_at, NULL, result_path, input_ids_json, input_path, alert_emitted, "
    "{extra} FROM job_runs"
)
_ITEM_COLUMNS = "item_key, project"
_LEGACY_ITEM_COLUMNS = "'' AS item_key, NULL AS project"


def _run_extra_columns(db: sqlite3.Connection) -> str:
    columns = {str(row[1]) for row in db.execute("PRAGMA table_info(job_runs)")}
    return _ITEM_COLUMNS if {"item_key", "project"} <= columns else _LEGACY_ITEM_COLUMNS


def _select_runs_sql(db: sqlite3.Connection, *, include_result_text: bool = True) -> str:
    template = _SELECT_RUNS if include_result_text else _SELECT_RUNS_SUMMARY
    return template.format(extra=_run_extra_columns(db))


class JobBusyError(ValueError):
    pass


@dataclass(frozen=True)
class ProcSnapshot:
    """A process table and the time stamped before the table was read."""

    table: Mapping[int, Process] | None
    taken_at: float


@dataclass(frozen=True)
class JobRun:
    run_id: str
    job: str
    source: str
    slot_minute: int | None
    state: str
    finish_outcome: str | None
    reason: str | None
    limit_minutes: int
    created_at: int
    started_at: int | None
    ended_at: int | None
    watcher_pid: int | None
    watcher_started_at: int | None
    warned_at: int | None
    result_text: str | None
    result_path: str | None
    input_ids: tuple[str, ...] | None
    input_path: str | None
    alert_emitted: bool
    end_kind: str | None = None
    item_key: str = ""
    project: str | None = None


@dataclass(frozen=True)
class SettledUpstreamRun:
    run_id: str
    item_key: str
    project: str | None
    result_path: str | None
    ended_at: int


@dataclass(frozen=True)
class CreatedAttempt:
    run_id: str
    receipt: str
    attempt_id: str
    try_number: int
    task: str
    lead: str
    profile: str
    level: str
    subscription: str
    priority: str
    reason: str
    last_result_path: str | None
    input_path: str | None


@dataclass(frozen=True)
class ScheduleState:
    job: str
    last_checked_minute: int
    pending_slot_minute: int | None
    last_slot_minute: int | None


@dataclass(frozen=True)
class TriggerState:
    job: str
    last_checked_at: int
    last_error: str | None
    last_error_at: int | None


@dataclass(frozen=True)
class ErrorAlert:
    key: str
    kind: str
    job: str
    text: str
    created_at: int
    emitted: bool


@dataclass(frozen=True)
class WatcherRestart:
    restart_id: int
    run_id: str
    requested_at: int
    spawned_at: int | None


def ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(JOB_RUNS_SCHEMA)
    _migrate_run_item_columns(db)
    _migrate_active_index(db)
    db.execute(JOB_ERROR_ALERTS_SCHEMA)
    _migrate_error_alert_kinds(db)
    db.execute(JOB_RUNS_ACTIVE_INDEX)
    db.execute(JOB_RUNS_SLOT_INDEX)
    db.execute(JOB_RUNS_LEFTOVER_INDEX)
    db.execute(JOB_RUNS_DIGEST_INDEX)
    db.execute(JOB_RUN_ATTEMPTS_SCHEMA)
    db.execute(JOB_RUN_ATTEMPTS_JOB_INDEX)
    db.execute(JOB_SCHEDULE_STATE_SCHEMA)
    db.execute(JOB_TRIGGER_STATE_SCHEMA)
    db.execute(JOB_TRIGGER_ITEMS_SCHEMA)
    db.execute(JOB_TRIGGER_ITEM_FAILURES_SCHEMA)
    db.execute(JOB_ERROR_ALERTS_SCHEMA)


@contextmanager
def job_transaction(
    directory: Path,
    *,
    initialize: bool = True,
    timeout: float = 5.0,
    exclusive: bool = False,
    read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    with dispatch.transaction(
        directory,
        initialize=initialize,
        timeout=timeout,
        exclusive=exclusive,
        read_only=read_only,
    ) as db:
        if not read_only:
            ensure_schema(db)
        yield db


def _require_int(value: object, field: str) -> int:
    if type(value) is not int:
        raise ValueError(f"invalid job_runs.{field}: expected int")
    return value


def _migrate_run_item_columns(db: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in db.execute("PRAGMA table_info(job_runs)")}
    if "item_key" not in columns:
        db.execute("ALTER TABLE job_runs ADD COLUMN item_key TEXT NOT NULL DEFAULT ''")
    if "project" not in columns:
        db.execute("ALTER TABLE job_runs ADD COLUMN project TEXT")


def _migrate_active_index(db: sqlite3.Connection) -> None:
    index_columns = [str(row[2]) for row in db.execute("PRAGMA index_info(idx_job_runs_active)")]
    if index_columns == ["job"]:
        db.execute("DROP INDEX idx_job_runs_active")


def _migrate_error_alert_kinds(db: sqlite3.Connection) -> None:
    row = db.execute(
        "SELECT sql FROM sqlite_schema WHERE type='table' AND name='job_error_alerts'"
    ).fetchone()
    if row is None or "'item'" in str(row[0]):
        return
    db.execute("ALTER TABLE job_error_alerts RENAME TO job_error_alerts_migrated")
    db.execute(JOB_ERROR_ALERTS_SCHEMA)
    db.execute(
        "INSERT INTO job_error_alerts(key, kind, job, text, created_at, emitted) "
        "SELECT key, kind, job, text, created_at, emitted FROM job_error_alerts_migrated"
    )
    db.execute("DROP TABLE job_error_alerts_migrated")


def _row_to_run(row: tuple[object, ...]) -> JobRun:
    raw_ids = row[17]
    input_ids = tuple(json.loads(raw_ids)) if isinstance(raw_ids, str) else None
    return JobRun(
        run_id=str(row[0]),
        job=str(row[1]),
        source=str(row[2]),
        slot_minute=row[3] if isinstance(row[3], int) else None,
        state=str(row[4]),
        finish_outcome=str(row[5]) if isinstance(row[5], str) else None,
        end_kind=str(row[6]) if isinstance(row[6], str) else None,
        reason=str(row[7]) if isinstance(row[7], str) else None,
        limit_minutes=_require_int(row[8], "limit_minutes"),
        created_at=_require_int(row[9], "created_at"),
        started_at=row[10] if isinstance(row[10], int) else None,
        ended_at=row[11] if isinstance(row[11], int) else None,
        watcher_pid=row[12] if isinstance(row[12], int) else None,
        watcher_started_at=row[13] if isinstance(row[13], int) else None,
        warned_at=row[14] if isinstance(row[14], int) else None,
        result_text=str(row[15]) if isinstance(row[15], str) else None,
        result_path=str(row[16]) if isinstance(row[16], str) else None,
        input_ids=input_ids,
        input_path=str(row[18]) if isinstance(row[18], str) else None,
        alert_emitted=bool(row[19]),
        item_key=str(row[20]) if isinstance(row[20], str) else "",
        project=str(row[21]) if isinstance(row[21], str) else None,
    )


def create_run(  # noqa: PLR0913
    db: sqlite3.Connection,
    *,
    job: str,
    source: str,
    limit_minutes: int,
    created_at: int,
    slot_minute: int | None = None,
    state: str = "starting",
    end_kind: str | None = None,
    reason: str | None = None,
    ended_at: int | None = None,
    input_ids: Sequence[str] | None = None,
    input_path: str | None = None,
    run_id: str | None = None,
    item_key: str = "",
    project: str | None = None,
) -> JobRun:
    validate_job_name(job)
    identifier = checked_id(uuid.uuid4().hex if run_id is None else run_id, "run ID")
    input_ids_json = json.dumps(list(input_ids)) if input_ids is not None else None
    try:
        db.execute(
            "INSERT INTO job_runs(" + _RUN_COLUMNS + ") "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identifier,
                job,
                source,
                slot_minute,
                state,
                None,
                end_kind,
                reason,
                limit_minutes,
                created_at,
                None,
                ended_at,
                None,
                None,
                None,
                None,
                None,
                input_ids_json,
                input_path,
                0,
                item_key,
                project,
            ),
        )
    except sqlite3.IntegrityError as exc:
        if (
            state in ACTIVE_STATES
            and str(exc)
            in (
                "UNIQUE constraint failed: job_runs.job",
                "UNIQUE constraint failed: job_runs.job, job_runs.item_key",
            )
            and get_run(db, identifier) is None
            and _conflicting_active_run(db, job, item_key) is not None
        ):
            raise JobBusyError(_busy_reason(job, item_key)) from exc
        raise
    created = get_run(db, identifier)
    if created is None:
        raise ValueError(f"failed to load created run {identifier}")
    return created


def record_slot_event(  # noqa: PLR0913
    db: sqlite3.Connection,
    *,
    job: str,
    source: str,
    slot_minute: int | None,
    state: str,
    reason: str,
    limit_minutes: int,
    now: int,
) -> JobRun | None:
    if state not in ("skipped", "missed"):
        raise ValueError(f"expected skipped or missed state, got {state!r}")
    validate_job_name(job)
    identifier = uuid.uuid4().hex
    cursor = db.execute(
        "INSERT INTO job_runs(" + _RUN_COLUMNS + ") "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(job, slot_minute) WHERE slot_minute IS NOT NULL DO NOTHING",
        (
            identifier,
            job,
            source,
            slot_minute,
            state,
            None,
            None,
            reason,
            limit_minutes,
            now,
            None,
            now,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            0,
            "",
            None,
        ),
    )
    if cursor.rowcount == 0:
        return None
    return get_run(db, identifier)


def get_run(db: sqlite3.Connection, run_id: str) -> JobRun | None:
    if not table_exists(db, "job_runs"):
        return None
    row = db.execute(_select_runs_sql(db) + " WHERE run_id = ?", (run_id,)).fetchone()
    return _row_to_run(row) if row is not None else None


def _conflicting_active_run(db: sqlite3.Connection, job: str, item_key: str) -> JobRun | None:
    if item_key:
        return active_run_for_item(db, job, item_key)
    return active_run(db, job)


def _busy_reason(job: str, item_key: str) -> str:
    if item_key:
        return f"item {item_key!r} of job {job!r} already has an active run"
    return f"job {job!r} already has an active run"


def active_run(
    db: sqlite3.Connection, job: str, *, include_result_text: bool = True
) -> JobRun | None:
    if not table_exists(db, "job_runs"):
        return None
    row = db.execute(
        _select_runs_sql(db, include_result_text=include_result_text)
        + " WHERE job = ? AND state IN ('starting', 'running', 'finishing')",
        (job,),
    ).fetchone()
    return _row_to_run(row) if row is not None else None


def active_runs_for_job(
    db: sqlite3.Connection, job: str, *, include_result_text: bool = True
) -> list[JobRun]:
    if not table_exists(db, "job_runs"):
        return []
    rows = db.execute(
        _select_runs_sql(db, include_result_text=include_result_text)
        + " WHERE job = ? AND state IN ('starting', 'running', 'finishing') "
        "ORDER BY created_at, run_id",
        (job,),
    ).fetchall()
    return [_row_to_run(row) for row in rows]


def active_run_for_item(
    db: sqlite3.Connection, job: str, item_id: str, *, include_result_text: bool = True
) -> JobRun | None:
    if not item_id or not table_exists(db, "job_runs"):
        return None
    row = db.execute(
        _select_runs_sql(db, include_result_text=include_result_text)
        + " WHERE job = ? AND item_key = ? AND state IN ('starting', 'running', 'finishing')",
        (job, item_id),
    ).fetchone()
    return _row_to_run(row) if row is not None else None


def busy_item_ids(db: sqlite3.Connection, job: str) -> set[str]:
    """Ids of items in any active run, shared runs' input lists included."""
    if not table_exists(db, "job_runs"):
        return set()
    rows = db.execute(
        "SELECT item_key, input_ids_json FROM job_runs "
        "WHERE job = ? AND state IN ('starting', 'running', 'finishing')",
        (job,),
    ).fetchall()
    busy: set[str] = set()
    for key, raw_ids in rows:
        if isinstance(key, str) and key:
            busy.add(key)
        if isinstance(raw_ids, str):
            for item_id in json.loads(raw_ids):
                if isinstance(item_id, str) and item_id:
                    busy.add(item_id)
    return busy


def item_in_active_run(db: sqlite3.Connection, job: str, item_id: str) -> bool:
    return bool(item_id) and item_id in busy_item_ids(db, job)


def active_runs(db: sqlite3.Connection, *, include_result_text: bool = True) -> list[JobRun]:
    if not table_exists(db, "job_runs"):
        return []
    rows = db.execute(
        _select_runs_sql(db, include_result_text=include_result_text)
        + " WHERE state IN ('starting', 'running', 'finishing') "
        "ORDER BY created_at, run_id"
    ).fetchall()
    return [_row_to_run(row) for row in rows]


def list_runs(
    db: sqlite3.Connection,
    *,
    job: str | None = None,
    limit: int | None = None,
    include_result_text: bool = True,
) -> list[JobRun]:
    if not table_exists(db, "job_runs"):
        return []
    query = _select_runs_sql(db, include_result_text=include_result_text)
    params: list[object] = []
    if job is not None:
        query += " WHERE job = ?"
        params.append(job)
    query += " ORDER BY created_at DESC, rowid DESC"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    return [_row_to_run(row) for row in db.execute(query, params).fetchall()]


def latest_runs_by_job(db: sqlite3.Connection) -> dict[str, JobRun]:
    if not table_exists(db, "job_runs"):
        return {}
    extra = _run_extra_columns(db)
    inner = (
        "SELECT run_id, job, source, slot_minute, state, finish_outcome, end_kind, reason, "  # noqa: S608
        "limit_minutes, created_at, started_at, ended_at, watcher_pid, watcher_started_at, "
        "warned_at, result_path, input_ids_json, input_path, alert_emitted, "
        f"{extra}, ROW_NUMBER() OVER (PARTITION BY job ORDER BY created_at DESC, rowid DESC) AS rn "
        "FROM job_runs"
    )
    outer = (
        "SELECT run_id, job, source, slot_minute, state, finish_outcome, end_kind, reason, "  # noqa: S608
        "limit_minutes, created_at, started_at, ended_at, watcher_pid, watcher_started_at, "
        "warned_at, NULL, result_path, input_ids_json, input_path, alert_emitted, "
        f"{extra} FROM ({inner}) WHERE rn = 1"
    )
    rows = db.execute(outer).fetchall()
    return {run.job: run for row in rows if (run := _row_to_run(row))}


def latest_run(db: sqlite3.Connection, job: str) -> JobRun | None:
    runs = list_runs(db, job=job, limit=1)
    return runs[0] if runs else None


def latest_result_path(db: sqlite3.Connection, job: str) -> str | None:
    """Latest result of the job's shared runs; item runs' results stay private to them."""
    if not table_exists(db, "job_runs"):
        return None
    row = db.execute(
        "SELECT result_path FROM job_runs "
        "WHERE job = ? AND result_path IS NOT NULL AND item_key = '' "
        "ORDER BY ended_at DESC, created_at DESC, rowid DESC LIMIT 1",
        (job,),
    ).fetchone()
    return str(row[0]) if row is not None else None


UNCLAIMED_REASON_PREFIX = "watcher did not register "
DEAD_WATCHER_REASON_PREFIX = "watcher pid "
_CLEAR_WATCHER_REASON_SQL = (
    "CASE WHEN reason LIKE ? OR reason LIKE ? OR reason LIKE ? THEN NULL ELSE reason END"
)
_CLEAR_WATCHER_REASON_PARAMS = (
    f"{PROCESS_LIST_PREFIX}%",
    f"{UNCLAIMED_REASON_PREFIX}%",
    f"{DEAD_WATCHER_REASON_PREFIX}%",
)


def note_unclaimed_watcher_reason(
    db: sqlite3.Connection, run_id: str, reason: str, *, only_if_empty: bool = False
) -> bool:
    empty_clause = " AND reason IS NULL" if only_if_empty else ""
    cursor = db.execute(
        "UPDATE job_runs SET reason = ? "  # noqa: S608
        "WHERE run_id = ? AND state IN ('starting', 'running', 'finishing') "
        f"AND watcher_pid IS NULL AND watcher_started_at IS NULL{empty_clause}",
        (reason, run_id),
    )
    return cursor.rowcount == 1


def watcher_restarts_for_run(db: sqlite3.Connection, run_id: str) -> tuple[WatcherRestart, ...]:
    if not table_exists(db, "job_watcher_restarts"):
        return ()
    rows = db.execute(
        "SELECT id, run_id, requested_at, spawned_at FROM job_watcher_restarts "
        "WHERE run_id = ? ORDER BY id",
        (run_id,),
    ).fetchall()
    return tuple(
        WatcherRestart(
            restart_id=int(row[0]),
            run_id=str(row[1]),
            requested_at=int(row[2]),
            spawned_at=row[3] if isinstance(row[3], int) else None,
        )
        for row in rows
    )


def begin_watcher_restart(
    db: sqlite3.Connection,
    run_id: str,
    *,
    requested_at: int,
    expected_watcher: tuple[int | None, int | None],
) -> int | None:
    row = db.execute(
        "SELECT 1 FROM job_runs WHERE run_id = ? "
        "AND state IN ('starting', 'running', 'finishing') "
        "AND watcher_pid IS ? AND watcher_started_at IS ?",
        (run_id, expected_watcher[0], expected_watcher[1]),
    ).fetchone()
    if row is None:
        return None
    db.execute(JOB_WATCHER_RESTARTS_SCHEMA)
    db.execute(JOB_WATCHER_RESTARTS_RUN_INDEX)
    cursor = db.execute(
        "INSERT INTO job_watcher_restarts(run_id, requested_at, spawned_at) VALUES (?, ?, NULL)",
        (run_id, requested_at),
    )
    if cursor.lastrowid is None:
        raise sqlite3.OperationalError("missing job_watcher_restarts row id")
    return int(cursor.lastrowid)


def complete_watcher_restart(db: sqlite3.Connection, restart_id: int, *, spawned_at: int) -> bool:
    cursor = db.execute(
        "UPDATE job_watcher_restarts SET spawned_at = ? WHERE id = ? AND spawned_at IS NULL",
        (spawned_at, restart_id),
    )
    return cursor.rowcount == 1


def claim_watcher(
    db: sqlite3.Connection,
    run_id: str,
    pid: int,
    started_at: int,
    *,
    expected: tuple[int | None, int | None] | None = None,
) -> bool:
    if type(pid) is not int or pid <= 0 or type(started_at) is not int or started_at <= 0:
        raise ValueError("watcher PID and start time must be positive integers")
    if expected is None:
        cursor = db.execute(
            "UPDATE job_runs SET watcher_pid = ?, watcher_started_at = ?, "  # noqa: S608
            f"reason = {_CLEAR_WATCHER_REASON_SQL} "
            "WHERE run_id = ? AND state IN ('starting', 'running', 'finishing')",
            (pid, started_at, *_CLEAR_WATCHER_REASON_PARAMS, run_id),
        )
    else:
        cursor = db.execute(
            "UPDATE job_runs SET watcher_pid = ?, watcher_started_at = ?, "  # noqa: S608
            f"reason = {_CLEAR_WATCHER_REASON_SQL} "
            "WHERE run_id = ? AND state IN ('starting', 'running', 'finishing') "
            "AND watcher_pid IS ? AND watcher_started_at IS ?",
            (pid, started_at, *_CLEAR_WATCHER_REASON_PARAMS, run_id, expected[0], expected[1]),
        )
    return cursor.rowcount == 1


def update_run_fenced(  # noqa: PLR0913
    db: sqlite3.Connection,
    run_id: str,
    *,
    watcher_pid: int,
    watcher_started_at: int,
    fields: Mapping[str, object],
    allowed_states: Collection[str] | None = None,
) -> bool:
    if not fields:
        raise ValueError("no fields to update")
    unknown = fields.keys() - UPDATABLE_RUN_FIELDS
    if unknown:
        raise ValueError(f"unsupported job_runs update fields: {', '.join(sorted(unknown))}")
    columns = sorted(fields)
    assignments = ", ".join(f"{col} = ?" for col in columns)
    params: list[object] = [
        int(value)
        if col == "alert_emitted" and isinstance(value := fields[col], bool)
        else fields[col]
        for col in columns
    ]
    where = "WHERE run_id = ? AND watcher_pid = ? AND watcher_started_at = ?"
    params.extend((run_id, watcher_pid, watcher_started_at))
    if allowed_states is not None:
        if not allowed_states:
            raise ValueError("allowed_states must not be empty")
        states = sorted(allowed_states)
        placeholders = ", ".join("?" for _ in states)
        where += f" AND state IN ({placeholders})"
        params.extend(states)
    cursor = db.execute(f"UPDATE job_runs SET {assignments} {where}", params)  # noqa: S608
    return cursor.rowcount == 1


def pending_run_alerts(db: sqlite3.Connection) -> list[JobRun]:
    if not table_exists(db, "job_runs"):
        return []
    rows = db.execute(
        _select_runs_sql(db) + " WHERE alert_emitted = 0 AND "
        "(state IN ('failed', 'forced', 'missed') OR "
        "end_kind IN ('still_running', 'not_observed', 'refused')) "
        "ORDER BY created_at, run_id"
    ).fetchall()
    return [_row_to_run(row) for row in rows]


def mark_alert_emitted(db: sqlite3.Connection, run_id: str) -> None:
    db.execute("UPDATE job_runs SET alert_emitted = 1 WHERE run_id = ?", (run_id,))


def insert_job_attempt(  # noqa: PLR0913
    db: sqlite3.Connection,
    *,
    run_id: str,
    job: str,
    project: str,
    level: str,
    priority: str,
    brief: str,
    try_number: int,
    choose: Callable[[str | None], Choice],
    last_result_path: str | None = None,
    input_path: str | None = None,
    now: int | None = None,
) -> CreatedAttempt:
    checked_id(run_id, "run ID")
    validate_job_name(job)
    if not valid_name(project):
        raise ValueError("project must be a lowercase fleet name")
    if not valid_name(level):
        raise ValueError("level must be a lowercase fleet name")
    if priority not in ("normal", "high"):
        raise ValueError("priority must be 'normal' or 'high'")
    if try_number not in (1, 2):
        raise ValueError("try_number must be 1 or 2")
    check_brief_size(len(brief.encode("utf-8")))
    if not brief.strip() or "\0" in brief:
        raise ValueError("the brief must contain text")
    dispatched_at = int(time.time()) if now is None else now
    if type(dispatched_at) is not int or dispatched_at <= 0:
        raise ValueError("invalid dispatch timestamp")

    db.execute(dispatch.CHOICES_SCHEMA)
    db.execute(dispatch.CALLERS_SCHEMA)
    db.execute(dispatch.ATTEMPTS_SCHEMA)
    ensure_schema(db)

    run = get_run(db, run_id)
    if run is not None:
        if run.job != job:
            raise ValueError(f"run {run_id} belongs to job {run.job!r}, not {job!r}")
        if run.state not in ACTIVE_STATES:
            raise ValueError(f"run {run_id} is not active (state={run.state!r})")

    last = db.execute(
        "SELECT subscription FROM request_choices ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    selected = choose(last[0] if last else None)

    task = f"job-{run_id[:24]}-{try_number}"
    lead = f"job-{job}"
    receipt = uuid.uuid4().hex
    attempt_id = uuid.uuid4().hex

    db.execute(
        "INSERT INTO requests(project, task, lead, profile, brief, receipt) VALUES (?,?,?,?,?,?)",
        (project, task, lead, selected.profile, brief, receipt),
    )
    db.execute(
        "INSERT INTO request_choices(receipt, level, subscription, priority, reason) "
        "VALUES (?,?,?,?,?)",
        (receipt, level, selected.subscription, priority, selected.reason),
    )
    db.execute(
        "INSERT INTO request_callers(receipt, dispatched_at, harness, model, effort) "
        "VALUES (?,?,?,?,?)",
        (receipt, dispatched_at, None, None, None),
    )
    db.execute("INSERT INTO attempts(receipt, attempt_id) VALUES (?, ?)", (receipt, attempt_id))
    db.execute(
        "INSERT INTO job_run_attempts("
        "attempt_id, run_id, receipt, job, try_number, last_result_path, input_path"
        ") VALUES (?,?,?,?,?,?,?)",
        (attempt_id, run_id, receipt, job, try_number, last_result_path, input_path),
    )
    return CreatedAttempt(
        run_id=run_id,
        receipt=receipt,
        attempt_id=attempt_id,
        try_number=try_number,
        task=task,
        lead=lead,
        profile=selected.profile,
        level=level,
        subscription=selected.subscription,
        priority=priority,
        reason=selected.reason,
        last_result_path=last_result_path,
        input_path=input_path,
    )


def create_job_attempt(  # noqa: PLR0913
    directory: Path,
    *,
    run_id: str,
    job: str,
    project: str,
    level: str,
    priority: str,
    brief: str,
    try_number: int,
    choose: Callable[[str | None], Choice],
    last_result_path: str | None = None,
    input_path: str | None = None,
    now: int | None = None,
) -> CreatedAttempt:
    with job_transaction(directory, initialize=True) as db:
        return insert_job_attempt(
            db,
            run_id=run_id,
            job=job,
            project=project,
            level=level,
            priority=priority,
            brief=brief,
            try_number=try_number,
            choose=choose,
            last_result_path=last_result_path,
            input_path=input_path,
            now=now,
        )


def attempts_for_run(db: sqlite3.Connection, run_id: str) -> list[JobLink]:
    return job_links.links_for_run(db, run_id)


def has_prior_attempts(db: sqlite3.Connection, job: str) -> bool:
    if not table_exists(db, "job_run_attempts"):
        return False
    return (
        db.execute("SELECT 1 FROM job_run_attempts WHERE job = ? LIMIT 1", (job,)).fetchone()
        is not None
    )


def _attempt_generations(
    db: sqlite3.Connection,
    attempt_id: str,
    has_ownership: bool,
    has_roots: bool,
    has_wrappers: bool,
) -> list[tuple[int, int]]:
    if has_ownership:
        launch = attempt_members.stored(db, attempt_id)
        if launch is not None:
            return [(pin.pid, pin.started_at) for pin in launch.processes]
    generations: list[tuple[int, int]] = []
    if has_roots:
        rows = db.execute(
            "SELECT pid, started_at FROM attempt_roots WHERE attempt_id = ?", (attempt_id,)
        ).fetchall()
        generations.extend((int(pid), int(started_at)) for pid, started_at in rows)
    if has_wrappers:
        rows = db.execute(
            "SELECT pid, started_at FROM attempt_sandbox_wrappers WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchall()
        generations.extend((int(pid), int(started_at)) for pid, started_at in rows)
    return generations


def _prior_candidates(db: sqlite3.Connection, job: str) -> list[tuple[str, str]]:
    recent = db.execute(
        "SELECT run_id, attempt_id FROM job_run_attempts WHERE job = ? ORDER BY rowid DESC LIMIT ?",
        (job, PRIOR_ATTEMPT_SCAN_LIMIT),
    ).fetchall()
    leftover = db.execute(
        "SELECT a.run_id, a.attempt_id FROM job_run_attempts a "
        "JOIN job_runs r ON r.run_id = a.run_id "
        "WHERE a.job = ? AND r.end_kind IN ('still_running', 'not_observed', 'refused') "
        "ORDER BY a.rowid DESC",
        (job,),
    ).fetchall()
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for run_id, attempt_id in (*recent, *leftover):
        aid = str(attempt_id)
        if aid not in seen:
            seen.add(aid)
            candidates.append((str(run_id), aid))
    return candidates


def _run_carries_item(run: JobRun, item_id: str) -> bool:
    return run.item_key == item_id or (run.input_ids is not None and item_id in run.input_ids)


def _scan_live_prior(
    db: sqlite3.Connection,
    job: str,
    table: Mapping[int, Process],
    *,
    item_id: str | None = None,
) -> tuple[str, str, tuple[int, ...]] | None:
    candidates = _prior_candidates(db, job)
    if not candidates:
        return None
    if item_id is not None:
        checked: list[tuple[str, str]] = []
        for run_id, attempt_id in candidates:
            run = get_run(db, run_id)
            if run is not None and _run_carries_item(run, item_id):
                checked.append((run_id, attempt_id))
        candidates = checked
        if not candidates:
            return None
    has_ownership = attempt_members.has_ownership_tables(db)
    has_roots = table_exists(db, "attempt_roots")
    has_wrappers = table_exists(db, "attempt_sandbox_wrappers")
    for run_id, attempt_id in candidates:
        generations = _attempt_generations(db, attempt_id, has_ownership, has_roots, has_wrappers)
        live_pids = sorted(
            {pid for pid, started_at in generations if Generation(pid, started_at).live(table)}
        )
        if live_pids:
            return (run_id, attempt_id, tuple(live_pids))
    return None


def live_prior_attempt(
    db: sqlite3.Connection, job: str, table: Mapping[int, Process]
) -> tuple[str, str, tuple[int, ...]] | None:
    if not table_exists(db, "job_run_attempts") or not table_exists(db, "job_runs"):
        return None
    return _scan_live_prior(db, job, table)


def run_carries_item(db: sqlite3.Connection, job: str, item_id: str) -> bool:
    if not table_exists(db, "job_run_attempts") or not table_exists(db, "job_runs"):
        return False
    for run_id, _attempt_id in _prior_candidates(db, job):
        run = get_run(db, run_id)
        if run is not None and _run_carries_item(run, item_id):
            return True
    return False


def live_prior_attempt_for_item(
    db: sqlite3.Connection, job: str, item_id: str, table: Mapping[int, Process]
) -> tuple[str, str, tuple[int, ...]] | None:
    if not table_exists(db, "job_run_attempts") or not table_exists(db, "job_runs"):
        return None
    return _scan_live_prior(db, job, table, item_id=item_id)


def prior_attempt_newer_than(
    db: sqlite3.Connection, job: str, item_id: str, taken_at: float
) -> bool:
    """Whether an attempt carrying the item was recorded after the snapshot.

    A process table only proves liveness for processes that existed when it
    was taken; an attempt newer than the snapshot is evidence the table
    cannot judge, so the caller leaves the item for the next look.
    """
    if not table_exists(db, "job_run_attempts") or not table_exists(db, "job_runs"):
        return False
    has_ownership = attempt_members.has_ownership_tables(db)
    has_roots = table_exists(db, "attempt_roots")
    has_wrappers = table_exists(db, "attempt_sandbox_wrappers")
    for run_id, attempt_id in _prior_candidates(db, job):
        run = get_run(db, run_id)
        if run is None or not _run_carries_item(run, item_id):
            continue
        generations = _attempt_generations(db, attempt_id, has_ownership, has_roots, has_wrappers)
        if any(started_at >= int(taken_at) for _pid, started_at in generations):
            return True
    return False


def live_prior_reason(prev_run_id: str, prev_attempt_id: str, pids: Sequence[int]) -> str:
    joined = ", ".join(str(pid) for pid in pids)
    return f"previous run {prev_run_id} still has live processes (attempt {prev_attempt_id}, pids {joined})"


def mark_started(
    db: sqlite3.Connection,
    run_id: str,
    *,
    watcher_pid: int,
    watcher_started_at: int,
    started_at: int,
) -> JobRun | None:
    db.execute(
        "UPDATE job_runs SET state='running', started_at=COALESCE(started_at, ?), "  # noqa: S608
        f"reason={_CLEAR_WATCHER_REASON_SQL} "
        "WHERE run_id=? AND watcher_pid=? AND watcher_started_at=? AND state='starting'",
        (started_at, *_CLEAR_WATCHER_REASON_PARAMS, run_id, watcher_pid, watcher_started_at),
    )
    return get_run(db, run_id)


def mark_finishing(db: sqlite3.Connection, run_id: str, outcome: str, result_text: str) -> None:
    db.execute(
        "UPDATE job_runs SET state='finishing', finish_outcome=?, result_text=? WHERE run_id=?",
        (outcome, result_text, run_id),
    )


GIVE_UP_PREFIX = "gave up trigger items after 2 runs without a result: "
MAX_GIVE_UP_ITEMS = 10
MAX_GIVE_UP_CHARS = 160


def _format_given_up_items(given_up: Sequence[str]) -> str:
    shown: list[str] = []
    used = 0
    for item_id in given_up:
        if len(shown) >= MAX_GIVE_UP_ITEMS:
            break
        added = len(item_id) if not shown else len(item_id) + 2
        if shown and used + added > MAX_GIVE_UP_CHARS:
            break
        if not shown and len(item_id) > MAX_GIVE_UP_CHARS:
            shown.append(f"{item_id[: MAX_GIVE_UP_CHARS - 3]}...")
            break
        shown.append(item_id)
        used += added
    remaining = len(given_up) - len(shown)
    joined = ", ".join(shown)
    return f"{joined} (+{remaining} more)" if remaining > 0 else joined


def append_give_up_reason(reason: str | None, given_up: Sequence[str]) -> str:
    note = f"{GIVE_UP_PREFIX}{_format_given_up_items(given_up)}"
    return f"{reason}; {note}" if reason else note


def fail_unspawned_run(  # noqa: PLR0913
    db: sqlite3.Connection,
    run_id: str,
    *,
    ended_at: int,
    reason: str,
    expected_watcher: tuple[int | None, int | None],
    allowed_states: Collection[str] | None = None,
    require_no_attempts: bool = False,
) -> JobRun | None:
    states = sorted(allowed_states) if allowed_states is not None else sorted(ACTIVE_STATES)
    if not states:
        raise ValueError("allowed_states must not be empty")
    placeholders = ", ".join("?" for _ in states)
    where = (
        f"WHERE run_id = ? AND state IN ({placeholders}) "
        "AND watcher_pid IS ? AND watcher_started_at IS ?"
    )
    params: list[object] = [ended_at, reason, run_id, *states, *expected_watcher]
    if require_no_attempts and table_exists(db, "job_run_attempts"):
        where += " AND NOT EXISTS (SELECT 1 FROM job_run_attempts WHERE run_id = ?)"
        params.append(run_id)
    cursor = db.execute(
        f"UPDATE job_runs SET state = 'failed', ended_at = ?, reason = ? {where}",  # noqa: S608
        params,
    )
    if cursor.rowcount != 1:
        return None
    updated = get_run(db, run_id)
    if updated is not None and updated.input_ids and updated.result_text is None:
        given_up = record_trigger_item_failures(
            db, updated.job, updated.input_ids, run_id, ended_at, limit=2
        )
        if given_up:
            new_reason = append_give_up_reason(updated.reason, given_up)
            db.execute("UPDATE job_runs SET reason = ? WHERE run_id = ?", (new_reason, run_id))
            return get_run(db, run_id)
    return updated


def list_schedule_states(db: sqlite3.Connection) -> dict[str, ScheduleState]:
    if not table_exists(db, "job_schedule_state"):
        return {}
    return {
        str(row[0]): ScheduleState(str(row[0]), row[1], row[2], row[3])
        for row in db.execute(
            "SELECT job, last_checked_minute, pending_slot_minute, last_slot_minute "
            "FROM job_schedule_state"
        )
    }


def recent_fault_runs(db: sqlite3.Connection, since: int) -> list[JobRun]:
    if not table_exists(db, "job_runs"):
        return []
    rows = db.execute(
        _select_runs_sql(db) + " WHERE (state IN ('failed', 'forced', 'missed') OR "
        "end_kind IN ('still_running', 'not_observed', 'refused')) "
        "AND COALESCE(ended_at, created_at) >= ? "
        "ORDER BY created_at, run_id",
        (since,),
    ).fetchall()
    return [_row_to_run(row) for row in rows]


def recent_error_alerts(db: sqlite3.Connection, since: int) -> list[ErrorAlert]:
    if not table_exists(db, "job_error_alerts"):
        return []
    rows = db.execute(
        "SELECT key, kind, job, text, created_at, emitted FROM job_error_alerts "
        "WHERE created_at >= ? ORDER BY created_at, key",
        (since,),
    ).fetchall()
    return [ErrorAlert(row[0], row[1], row[2], row[3], row[4], bool(row[5])) for row in rows]


def clear_error_alerts(db: sqlite3.Connection, kind: str, job: str) -> None:
    if table_exists(db, "job_error_alerts"):
        db.execute("DELETE FROM job_error_alerts WHERE kind = ? AND job = ?", (kind, job))


def _clear_prefixed_definition_alerts(
    db: sqlite3.Connection, job: str, prefix: str, *, keep_key: str | None = None
) -> None:
    if not table_exists(db, "job_error_alerts"):
        return
    if keep_key is None:
        db.execute(
            "DELETE FROM job_error_alerts WHERE kind = 'definition' AND job = ? AND key LIKE ?",
            (job, prefix),
        )
    else:
        db.execute(
            "DELETE FROM job_error_alerts "
            "WHERE kind = 'definition' AND job = ? AND key LIKE ? AND key != ?",
            (job, prefix, keep_key),
        )


def clear_availability_error_alerts(
    db: sqlite3.Connection, job: str, *, keep_key: str | None = None
) -> None:
    _clear_prefixed_definition_alerts(db, job, "slimemold-job-avail-%", keep_key=keep_key)


def clear_project_availability_error_alerts(
    db: sqlite3.Connection, job: str, *, key_prefix: str, keep_key: str | None = None
) -> None:
    """Clears the availability alerts under one project's key prefix."""
    _clear_prefixed_definition_alerts(db, job, f"{key_prefix}%", keep_key=keep_key)


def clear_schedule_error_alerts(
    db: sqlite3.Connection, job: str, *, keep_key: str | None = None
) -> None:
    _clear_prefixed_definition_alerts(db, job, "slimemold-job-sched-%", keep_key=keep_key)


def prune_error_alerts(
    db: sqlite3.Connection,
    *,
    active_definition_keys: Collection[str],
    live_jobs: Collection[str] | None,
) -> None:
    if not table_exists(db, "job_error_alerts"):
        return
    if active_definition_keys:
        placeholders = ", ".join("?" for _ in active_definition_keys)
        db.execute(
            "DELETE FROM job_error_alerts "  # noqa: S608
            "WHERE kind = 'definition' AND key LIKE 'slimemold-job-def-%' "
            f"AND key NOT IN ({placeholders})",
            tuple(sorted(active_definition_keys)),
        )
    else:
        db.execute(
            "DELETE FROM job_error_alerts "
            "WHERE kind = 'definition' AND key LIKE 'slimemold-job-def-%'"
        )
    if live_jobs is not None:
        if live_jobs:
            placeholders = ", ".join("?" for _ in live_jobs)
            db.execute(
                "DELETE FROM job_error_alerts "  # noqa: S608
                "WHERE (kind IN ('trigger', 'item') OR key LIKE 'slimemold-job-avail-%' "
                "OR key LIKE 'slimemold-job-sched-%') "
                f"AND job NOT IN ({placeholders})",
                tuple(sorted(live_jobs)),
            )
        else:
            db.execute(
                "DELETE FROM job_error_alerts "
                "WHERE kind IN ('trigger', 'item') OR key LIKE 'slimemold-job-avail-%' "
                "OR key LIKE 'slimemold-job-sched-%'"
            )


def get_schedule_state(db: sqlite3.Connection, job: str) -> ScheduleState | None:
    if not table_exists(db, "job_schedule_state"):
        return None
    row = db.execute(
        "SELECT job, last_checked_minute, pending_slot_minute, last_slot_minute "
        "FROM job_schedule_state WHERE job = ?",
        (job,),
    ).fetchone()
    return ScheduleState(row[0], row[1], row[2], row[3]) if row is not None else None


def save_schedule_state(db: sqlite3.Connection, state: ScheduleState) -> None:
    db.execute(
        "INSERT INTO job_schedule_state("
        "job, last_checked_minute, pending_slot_minute, last_slot_minute"
        ") VALUES (?,?,?,?) "
        "ON CONFLICT(job) DO UPDATE SET "
        "last_checked_minute = excluded.last_checked_minute, "
        "pending_slot_minute = excluded.pending_slot_minute, "
        "last_slot_minute = excluded.last_slot_minute",
        (state.job, state.last_checked_minute, state.pending_slot_minute, state.last_slot_minute),
    )


def requeue_skipped_slot(db: sqlite3.Connection, run: JobRun) -> JobRun:
    if run.slot_minute is None:
        return run
    state = get_schedule_state(db, run.job) or ScheduleState(
        run.job, run.slot_minute, None, run.slot_minute
    )
    if state.pending_slot_minute is not None or state.last_slot_minute != run.slot_minute:
        return run
    # Free the unique slot key before the scheduler creates a fresh run for it.
    db.execute("UPDATE job_runs SET slot_minute = NULL WHERE run_id = ?", (run.run_id,))
    save_schedule_state(db, replace(state, pending_slot_minute=run.slot_minute))
    return replace(run, slot_minute=None)


def get_trigger_state(db: sqlite3.Connection, job: str) -> TriggerState | None:
    if not table_exists(db, "job_trigger_state"):
        return None
    row = db.execute(
        "SELECT job, last_checked_at, last_error, last_error_at "
        "FROM job_trigger_state WHERE job = ?",
        (job,),
    ).fetchone()
    return TriggerState(row[0], row[1], row[2], row[3]) if row is not None else None


def list_trigger_errors(db: sqlite3.Connection) -> dict[str, str]:
    if not table_exists(db, "job_trigger_state"):
        return {}
    return dict(
        db.execute("SELECT job, last_error FROM job_trigger_state WHERE last_error IS NOT NULL")
    )


def save_trigger_state(db: sqlite3.Connection, state: TriggerState) -> None:
    db.execute(
        "INSERT INTO job_trigger_state(job, last_checked_at, last_error, last_error_at) "
        "VALUES (?,?,?,?) "
        "ON CONFLICT(job) DO UPDATE SET "
        "last_checked_at = excluded.last_checked_at, "
        "last_error = excluded.last_error, "
        "last_error_at = excluded.last_error_at",
        (state.job, state.last_checked_at, state.last_error, state.last_error_at),
    )


def handed_over_items(db: sqlite3.Connection, job: str, item_ids: Collection[str]) -> set[str]:
    if not item_ids or not table_exists(db, "job_trigger_items"):
        return set()
    items = list(item_ids)
    found: set[str] = set()
    for offset in range(0, len(items), ITEM_CHUNK_SIZE):
        chunk = items[offset : offset + ITEM_CHUNK_SIZE]
        placeholders = ", ".join("?" for _ in chunk)
        rows = db.execute(
            f"SELECT item_id FROM job_trigger_items WHERE job = ? AND item_id IN ({placeholders})",  # noqa: S608
            [job, *chunk],
        ).fetchall()
        found.update(str(row[0]) for row in rows)
    return found


def settled_runs_for_downstream(
    db: sqlite3.Connection,
    *,
    upstream_job: str,
    downstream_job: str,
) -> list[SettledUpstreamRun]:
    if not table_exists(db, "job_trigger_items") or not table_exists(db, "job_runs"):
        return []
    rows = db.execute(
        "SELECT DISTINCT r.run_id, r.item_key, r.project, r.result_path, r.ended_at "
        "FROM job_trigger_items u "
        "JOIN job_runs r ON r.run_id = u.handed_over_run_id AND r.job = u.job "
        "WHERE u.job = ? "
        "AND r.ended_at IS NOT NULL "
        "AND r.state IN ('succeeded', 'failed', 'forced') "
        "AND NOT EXISTS ("
        "SELECT 1 FROM job_trigger_items d WHERE d.job = ? AND d.item_id = r.run_id"
        ") "
        "ORDER BY r.ended_at ASC, r.run_id ASC",
        (upstream_job, downstream_job),
    ).fetchall()
    return [
        SettledUpstreamRun(
            run_id=str(row[0]),
            item_key=str(row[1]) if isinstance(row[1], str) else "",
            project=str(row[2]) if isinstance(row[2], str) else None,
            result_path=str(row[3]) if isinstance(row[3], str) else None,
            ended_at=_require_int(row[4], "ended_at"),
        )
        for row in rows
    ]


def record_trigger_item_failures(  # noqa: PLR0913
    db: sqlite3.Connection,
    job: str,
    item_ids: Sequence[str],
    run_id: str,
    now: int,
    *,
    limit: int = 2,
) -> list[str]:
    if limit < 1:
        raise ValueError("trigger item failure limit must be at least 1")
    unique_ids = list(dict.fromkeys(item_ids))
    if not unique_ids:
        return []
    already_handed_over = handed_over_items(db, job, unique_ids)
    pending_ids = [item_id for item_id in unique_ids if item_id not in already_handed_over]
    if not pending_ids:
        return []
    db.executemany(
        "INSERT INTO job_trigger_item_failures(job, item_id, failures, last_run_id) "
        "VALUES (?, ?, 1, ?) "
        "ON CONFLICT(job, item_id) DO UPDATE SET "
        "failures = failures + 1, "
        "last_run_id = excluded.last_run_id "
        "WHERE last_run_id != excluded.last_run_id",
        [(job, item_id, run_id) for item_id in pending_ids],
    )
    counts: dict[str, int] = {}
    for offset in range(0, len(pending_ids), ITEM_CHUNK_SIZE):
        chunk = pending_ids[offset : offset + ITEM_CHUNK_SIZE]
        placeholders = ", ".join("?" for _ in chunk)
        rows = db.execute(
            "SELECT item_id, failures FROM job_trigger_item_failures "  # noqa: S608
            f"WHERE job = ? AND item_id IN ({placeholders})",
            [job, *chunk],
        ).fetchall()
        counts.update((str(row[0]), int(row[1])) for row in rows)
    given_up = [item_id for item_id in pending_ids if counts.get(item_id, 0) >= limit]
    if given_up:
        db.executemany(
            "INSERT INTO job_trigger_items(job, item_id, handed_over_run_id, handed_over_at) "
            "VALUES (?,?,?,?) ON CONFLICT(job, item_id) DO NOTHING",
            [(job, item_id, run_id, now) for item_id in given_up],
        )
        db.executemany(
            "DELETE FROM job_trigger_item_failures WHERE job = ? AND item_id = ?",
            [(job, item_id) for item_id in given_up],
        )
    return given_up


def record_handed_over_items(
    db: sqlite3.Connection,
    job: str,
    run_id: str,
    item_ids: Collection[str],
    now: int,
) -> None:
    db.executemany(
        "INSERT INTO job_trigger_items(job, item_id, handed_over_run_id, handed_over_at) "
        "VALUES (?,?,?,?) ON CONFLICT(job, item_id) DO NOTHING",
        [(job, item_id, run_id, now) for item_id in item_ids],
    )
    if item_ids and table_exists(db, "job_trigger_item_failures"):
        db.executemany(
            "DELETE FROM job_trigger_item_failures WHERE job = ? AND item_id = ?",
            [(job, item_id) for item_id in item_ids],
        )


def record_error_alert(  # noqa: PLR0913
    db: sqlite3.Connection,
    *,
    key: str,
    kind: str,
    job: str,
    text: str,
    created_at: int,
) -> bool:
    cursor = db.execute(
        "INSERT INTO job_error_alerts(key, kind, job, text, created_at, emitted) "
        "VALUES (?,?,?,?,?,0) ON CONFLICT(key) DO NOTHING",
        (key, kind, job, text, created_at),
    )
    return cursor.rowcount == 1


def pending_error_alerts(db: sqlite3.Connection) -> list[ErrorAlert]:
    if not table_exists(db, "job_error_alerts"):
        return []
    rows = db.execute(
        "SELECT key, kind, job, text, created_at, emitted FROM job_error_alerts "
        "WHERE emitted = 0 ORDER BY created_at, key"
    ).fetchall()
    return [ErrorAlert(row[0], row[1], row[2], row[3], row[4], bool(row[5])) for row in rows]


def has_error_alerts(db: sqlite3.Connection) -> bool:
    if not table_exists(db, "job_error_alerts"):
        return False
    return db.execute("SELECT 1 FROM job_error_alerts LIMIT 1").fetchone() is not None


def mark_error_alert_emitted(db: sqlite3.Connection, key: str) -> None:
    db.execute("UPDATE job_error_alerts SET emitted = 1 WHERE key = ?", (key,))


def _checked_directory(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink directory: {path}")


def _job_subdir(directory: Path, job: str, sub: str) -> Path:
    validate_job_name(job)
    base = directory.absolute()
    jobs_root = base / "jobs"
    job_root = jobs_root / job
    target = job_root / sub
    for folder in (jobs_root, job_root, target):
        _checked_directory(folder)
    return target


def write_result_file(directory: Path, job: str, run_id: str, text: str) -> Path:
    checked_id(run_id, "run ID")
    target = _job_subdir(directory, job, "results") / f"{run_id}.md"
    replace_file(target, text, durable=True)
    return target


def write_input_file(
    directory: Path,
    job: str,
    run_id: str,
    items: Sequence[Mapping[str, object]],
) -> Path:
    checked_id(run_id, "run ID")
    target = _job_subdir(directory, job, "inputs") / f"{run_id}.json"
    replace_file(target, json.dumps(list(items), indent=2, sort_keys=True) + "\n", durable=True)
    return target


def latest_shared_run_summary(
    directory: Path, job: str, since: int, now_ts: int
) -> tuple[str, str | None, str | None] | None:
    with job_transaction(directory, initialize=False, read_only=True, timeout=5.0) as db:
        if not table_exists(db, "job_runs"):
            return None
        columns = {str(row[1]) for row in db.execute("PRAGMA table_info(job_runs)")}
        if "item_key" in columns:
            row = db.execute(
                "SELECT state, finish_outcome, result_text FROM job_runs "
                "WHERE job = ? "
                "AND state IN ('succeeded', 'failed', 'forced', 'missed') "
                "AND ended_at IS NOT NULL AND ended_at > ? AND ended_at <= ? "
                "AND item_key = '' "
                "ORDER BY ended_at DESC, created_at DESC, rowid DESC LIMIT 1",
                (job, since, now_ts),
            ).fetchone()
        else:
            row = db.execute(
                "SELECT state, finish_outcome, result_text FROM job_runs "
                "WHERE job = ? "
                "AND state IN ('succeeded', 'failed', 'forced', 'missed') "
                "AND ended_at IS NOT NULL AND ended_at > ? AND ended_at <= ? "
                "ORDER BY ended_at DESC, created_at DESC, rowid DESC LIMIT 1",
                (job, since, now_ts),
            ).fetchone()
    if row is None:
        return None
    state, outcome, result_text = row
    return (
        str(state),
        str(outcome) if outcome is not None else None,
        str(result_text) if result_text is not None else None,
    )
