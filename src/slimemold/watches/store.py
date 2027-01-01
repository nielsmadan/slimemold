import contextlib
import fcntl
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from slimemold.runtime.files import acquire_lock
from slimemold.runtime.launch_records import check_directory

DB_NAME = "watches.sqlite3"
LOCK_NAME = "watches.lock"
SCHEMA_VERSION = 1
MAX_PAGES = 4096
DEFAULT_LOCK_WAIT = 5.0

WATCH_ID_RE = re.compile(r"[0-9a-f]{32}")
ACTIVE = "active"
NOTIFYING = "notifying"
SETTLED = "settled"
CANCELLED = "cancelled"
STATES = frozenset({ACTIVE, NOTIFYING, SETTLED, CANCELLED})
INACTIVE_STATES = frozenset({SETTLED, CANCELLED})
VERDICTS = frozenset({"passed", "expired", "failed"})
DELIVERY_STATES = frozenset({"pending", "waiting", "delivered", "unconfirmed", "failed"})
GITHUB_KINDS = frozenset({"pr-merged", "release-published"})
LOCAL_KINDS = frozenset({"installed-version"})
KINDS = GITHUB_KINDS | LOCAL_KINDS

SCHEMA = """
CREATE TABLE IF NOT EXISTS watches (
    watch_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('pr-merged', 'release-published', 'installed-version')),
    target_json TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL CHECK (interval_seconds >= 1),
    created_at INTEGER NOT NULL CHECK (created_at > 0),
    expires_at INTEGER NOT NULL CHECK (expires_at > created_at),
    state TEXT NOT NULL CHECK (state IN ('active', 'notifying', 'settled', 'cancelled')),
    last_checked_at INTEGER NOT NULL DEFAULT 0 CHECK (last_checked_at >= 0),
    next_check_at INTEGER NOT NULL CHECK (next_check_at >= 0),
    check_count INTEGER NOT NULL DEFAULT 0 CHECK (check_count >= 0),
    consecutive_errors INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_errors >= 0),
    last_error TEXT,
    verdict TEXT CHECK (
        verdict IS NULL OR verdict IN ('passed', 'expired', 'failed')
    ),
    verdict_at INTEGER CHECK (verdict_at IS NULL OR verdict_at > 0),
    verdict_detail TEXT,
    notice_body TEXT,
    delivery_key TEXT NOT NULL UNIQUE,
    delivery_state TEXT CHECK (
        delivery_state IS NULL
        OR delivery_state IN ('pending', 'waiting', 'delivered', 'unconfirmed', 'failed')
    ),
    delivery_attempt INTEGER NOT NULL DEFAULT 1 CHECK (delivery_attempt >= 1),
    delivery_errors INTEGER NOT NULL DEFAULT 0 CHECK (delivery_errors >= 0),
    delivery_message_id TEXT,
    last_delivery_attempt_at INTEGER,
    next_delivery_at INTEGER,
    last_delivery_error TEXT,
    settled_at INTEGER,
    updated_at INTEGER NOT NULL CHECK (updated_at > 0),
    CHECK (
        (state IN ('active', 'cancelled') AND verdict IS NULL AND delivery_state IS NULL)
        OR (
            state IN ('notifying', 'settled')
            AND verdict IS NOT NULL
            AND verdict_at IS NOT NULL
            AND notice_body IS NOT NULL
            AND delivery_state IS NOT NULL
        )
    )
) STRICT;
CREATE INDEX IF NOT EXISTS idx_watches_owner_state
    ON watches(owner, state, created_at);
CREATE INDEX IF NOT EXISTS idx_watches_active_due
    ON watches(state, next_check_at, last_checked_at, created_at)
    WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_watches_notifying_due
    ON watches(state, next_delivery_at, verdict_at)
    WHERE state = 'notifying';
CREATE INDEX IF NOT EXISTS idx_watches_history
    ON watches(state, settled_at, updated_at)
    WHERE state IN ('settled', 'cancelled');
PRAGMA user_version = 1;
"""

_SELECT_PREFIX = (
    "SELECT watch_id, owner, kind, target_json, interval_seconds, created_at, expires_at, state, "
    "last_checked_at, next_check_at, check_count, consecutive_errors, last_error, "
    "verdict, verdict_at, verdict_detail, notice_body, delivery_key, delivery_state, "
    "delivery_attempt, delivery_errors, delivery_message_id, last_delivery_attempt_at, "
    "next_delivery_at, last_delivery_error, settled_at, updated_at FROM watches "
)
_INSERT_SQL = (
    "INSERT INTO watches ("
    "watch_id, owner, kind, target_json, interval_seconds, created_at, expires_at, state, "
    "last_checked_at, next_check_at, check_count, consecutive_errors, last_error, "
    "verdict, verdict_at, verdict_detail, notice_body, delivery_key, delivery_state, "
    "delivery_attempt, delivery_errors, delivery_message_id, last_delivery_attempt_at, "
    "next_delivery_at, last_delivery_error, settled_at, updated_at"
    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)
_SELECT_ONE_SQL = _SELECT_PREFIX + "WHERE watch_id = ?"
_SELECT_OWNER_ALL_SQL = _SELECT_PREFIX + "WHERE owner = ? ORDER BY created_at DESC, watch_id ASC"
_SELECT_OWNER_LIVE_SQL = (
    _SELECT_PREFIX + "WHERE owner = ? AND state IN (?, ?) ORDER BY created_at DESC, watch_id ASC"
)
_SELECT_EXPIRED_SQL = (
    _SELECT_PREFIX
    + "WHERE state = ? AND expires_at <= ? ORDER BY expires_at ASC, created_at ASC, watch_id ASC"
)
_SELECT_DUE_ACTIVE_SQL = (
    _SELECT_PREFIX
    + "WHERE state = ? AND expires_at > ? AND next_check_at <= ? "
    + "ORDER BY last_checked_at ASC, created_at ASC, watch_id ASC"
)
_SELECT_DUE_ACTIVE_KINDS_SQL = (
    "SELECT watch_id, owner, kind, target_json, interval_seconds, created_at, expires_at, state, "
    "last_checked_at, next_check_at, check_count, consecutive_errors, last_error, "
    "verdict, verdict_at, verdict_detail, notice_body, delivery_key, delivery_state, "
    "delivery_attempt, delivery_errors, delivery_message_id, last_delivery_attempt_at, "
    "next_delivery_at, last_delivery_error, settled_at, updated_at FROM watches "
    "WHERE state = ? AND expires_at > ? AND next_check_at <= ? "
    "AND kind IN (SELECT value FROM json_each(?)) "
    "ORDER BY last_checked_at ASC, created_at ASC, watch_id ASC"
)
_SELECT_DUE_NOTIFYING_SQL = (
    _SELECT_PREFIX
    + "WHERE state = ? AND (next_delivery_at IS NULL OR next_delivery_at <= ?) "
    + "ORDER BY COALESCE(next_delivery_at, verdict_at) ASC, verdict_at ASC, watch_id ASC"
)


class WatchStoreError(ValueError):
    pass


class WatchCapacityError(WatchStoreError):
    pass


@dataclass(frozen=True)
class Watch:
    watch_id: str
    owner: str
    kind: str
    target: Mapping[str, object]
    interval_seconds: int
    created_at: int
    expires_at: int
    state: str
    last_checked_at: int
    next_check_at: int
    check_count: int
    consecutive_errors: int
    last_error: str | None
    verdict: str | None
    verdict_at: int | None
    verdict_detail: str | None
    notice_body: str | None
    delivery_key: str
    delivery_state: str | None
    delivery_attempt: int
    delivery_errors: int
    delivery_message_id: str | None
    last_delivery_attempt_at: int | None
    next_delivery_at: int | None
    last_delivery_error: str | None
    settled_at: int | None
    updated_at: int

    @property
    def attempt_key(self) -> str:
        return f"{self.delivery_key}-{self.delivery_attempt}"


def checked_watch_id(value: str) -> str:
    if not isinstance(value, str) or WATCH_ID_RE.fullmatch(value) is None:
        raise ValueError("watch ID must be a 32-character lowercase hex string")
    return value


def _row_to_watch(row: tuple[object, ...]) -> Watch:
    target = json.loads(str(row[3]))
    if not isinstance(target, dict):
        raise WatchStoreError("stored watch target is malformed")
    return Watch(
        watch_id=str(row[0]),
        owner=str(row[1]),
        kind=str(row[2]),
        target=target,
        interval_seconds=int(row[4]),  # type: ignore[call-overload]
        created_at=int(row[5]),  # type: ignore[call-overload]
        expires_at=int(row[6]),  # type: ignore[call-overload]
        state=str(row[7]),
        last_checked_at=int(row[8]),  # type: ignore[call-overload]
        next_check_at=int(row[9]),  # type: ignore[call-overload]
        check_count=int(row[10]),  # type: ignore[call-overload]
        consecutive_errors=int(row[11]),  # type: ignore[call-overload]
        last_error=str(row[12]) if row[12] is not None else None,
        verdict=str(row[13]) if row[13] is not None else None,
        verdict_at=int(row[14]) if isinstance(row[14], int) else None,
        verdict_detail=str(row[15]) if row[15] is not None else None,
        notice_body=str(row[16]) if row[16] is not None else None,
        delivery_key=str(row[17]),
        delivery_state=str(row[18]) if row[18] is not None else None,
        delivery_attempt=int(row[19]),  # type: ignore[call-overload]
        delivery_errors=int(row[20]),  # type: ignore[call-overload]
        delivery_message_id=str(row[21]) if row[21] is not None else None,
        last_delivery_attempt_at=int(row[22]) if isinstance(row[22], int) else None,
        next_delivery_at=int(row[23]) if isinstance(row[23], int) else None,
        last_delivery_error=str(row[24]) if row[24] is not None else None,
        settled_at=int(row[25]) if isinstance(row[25], int) else None,
        updated_at=int(row[26]),  # type: ignore[call-overload]
    )


def _check_private_file(fd: int, label: str) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        raise WatchStoreError(f"{label} must be a private regular file")


def _open_rw(state_dir: Path) -> sqlite3.Connection:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(state_dir)
    path = state_dir / DB_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _check_private_file(fd, DB_NAME)
    finally:
        os.close(fd)
    db = sqlite3.connect(path, timeout=5.0)
    try:
        db.execute("PRAGMA trusted_schema = OFF")
        if db.execute(f"PRAGMA max_page_count = {MAX_PAGES}").fetchone()[0] != MAX_PAGES:
            raise WatchStoreError("watches database exceeds its size limit")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(SCHEMA)
        elif version != SCHEMA_VERSION:
            raise WatchStoreError(f"unsupported watches schema version {version}")
    except BaseException:
        db.close()
        raise
    return db


def _open_ro(state_dir: Path) -> sqlite3.Connection | None:
    path = state_dir / DB_NAME
    if not path.exists(follow_symlinks=False):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        _check_private_file(fd, DB_NAME)
    finally:
        os.close(fd)
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise WatchStoreError(f"unsupported watches schema version {version}")
    except BaseException:
        db.close()
        raise
    return db


@contextlib.contextmanager
def watch_lock(state_dir: Path, *, wait: float = DEFAULT_LOCK_WAIT) -> Iterator[bool]:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(state_dir)
    fd = os.open(state_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        _check_private_file(fd, LOCK_NAME)
        if wait <= 0:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        else:
            try:
                acquire_lock(fd, wait)
            except BlockingIOError:
                yield False
                return
        yield True
    finally:
        os.close(fd)


@contextlib.contextmanager
def write_transaction(state_dir: Path) -> Iterator[sqlite3.Connection]:
    db = _open_rw(state_dir)
    try:
        with db:
            yield db
    finally:
        db.close()


@contextlib.contextmanager
def read_transaction(state_dir: Path) -> Iterator[sqlite3.Connection | None]:
    db = _open_ro(state_dir)
    if db is None:
        yield None
        return
    try:
        yield db
    finally:
        db.close()


def create_watch(  # noqa: PLR0913
    db: sqlite3.Connection,
    *,
    owner: str,
    kind: str,
    target: Mapping[str, object],
    interval_seconds: int,
    created_at: int,
    expires_at: int,
    max_active: int,
    max_per_owner: int,
    max_history: int,
) -> Watch:
    if kind not in KINDS:
        raise ValueError(f"unsupported watch kind: {kind!r}")
    total_live = db.execute(
        "SELECT COUNT(*) FROM watches WHERE state IN (?, ?)", (ACTIVE, NOTIFYING)
    ).fetchone()[0]
    if total_live >= max_active:
        raise WatchCapacityError(f"active watch limit reached ({max_active})")
    owner_live = db.execute(
        "SELECT COUNT(*) FROM watches WHERE owner = ? AND state IN (?, ?)",
        (owner, ACTIVE, NOTIFYING),
    ).fetchone()[0]
    if owner_live >= max_per_owner:
        raise WatchCapacityError(f"active watch limit per owner reached ({max_per_owner})")
    watch_id = uuid4().hex
    delivery_key = f"slimemold-watch-{watch_id}"
    target_json = json.dumps(target, sort_keys=True, separators=(",", ":"))
    db.execute(
        _INSERT_SQL,
        (
            watch_id,
            owner,
            kind,
            target_json,
            interval_seconds,
            created_at,
            expires_at,
            ACTIVE,
            0,
            created_at,
            0,
            0,
            None,
            None,
            None,
            None,
            None,
            delivery_key,
            None,
            1,
            0,
            None,
            None,
            None,
            None,
            None,
            created_at,
        ),
    )
    prune_history(db, max_history)
    created = get_watch(db, watch_id)
    if created is None:
        raise WatchStoreError("created watch could not be read back")
    return created


def get_watch(db: sqlite3.Connection, watch_id: str) -> Watch | None:
    checked_watch_id(watch_id)
    row = db.execute(_SELECT_ONE_SQL, (watch_id,)).fetchone()
    return _row_to_watch(row) if row is not None else None


def list_owner_watches(
    db: sqlite3.Connection, owner: str, *, include_inactive: bool = False
) -> list[Watch]:
    if include_inactive:
        rows = db.execute(_SELECT_OWNER_ALL_SQL, (owner,)).fetchall()
    else:
        rows = db.execute(_SELECT_OWNER_LIVE_SQL, (owner, ACTIVE, NOTIFYING)).fetchall()
    return [_row_to_watch(row) for row in rows]


def cancel_watch(
    db: sqlite3.Connection, watch_id: str, owner: str, now: int, *, max_history: int
) -> Watch:
    watch = get_watch(db, watch_id)
    if watch is None or watch.owner != owner:
        raise ValueError(f"unknown watch {watch_id}")
    if watch.state != ACTIVE:
        raise ValueError(f"watch {watch_id} is not active (state={watch.state})")
    updated = db.execute(
        "UPDATE watches SET state = ?, settled_at = ?, updated_at = ? "
        "WHERE watch_id = ? AND owner = ? AND state = ?",
        (CANCELLED, now, now, watch_id, owner, ACTIVE),
    ).rowcount
    if updated != 1:
        raise ValueError(f"watch {watch_id} is no longer active")
    prune_history(db, max_history)
    result = get_watch(db, watch_id)
    if result is None:
        raise WatchStoreError("cancelled watch could not be read back")
    return result


def retire_removed_owner(
    db: sqlite3.Connection, watch_id: str, now: int, *, max_history: int
) -> Watch | None:
    updated = db.execute(
        "UPDATE watches SET state = ?, last_error = ?, settled_at = ?, updated_at = ? "
        "WHERE watch_id = ? AND state = ?",
        (CANCELLED, "recipient-removed", now, now, watch_id, ACTIVE),
    ).rowcount
    if updated != 1:
        return None
    prune_history(db, max_history)
    return get_watch(db, watch_id)


def active_watches_expired(db: sqlite3.Connection, now: int) -> list[Watch]:
    rows = db.execute(_SELECT_EXPIRED_SQL, (ACTIVE, now)).fetchall()
    return [_row_to_watch(row) for row in rows]


def due_active_watches(
    db: sqlite3.Connection, now: int, *, kinds: AbstractSet[str] | None = None
) -> list[Watch]:
    if kinds is None:
        rows = db.execute(_SELECT_DUE_ACTIVE_SQL, (ACTIVE, now, now)).fetchall()
    else:
        if not kinds:
            return []
        if not set(kinds) <= KINDS:
            raise ValueError("unsupported watch kind filter")
        rows = db.execute(
            _SELECT_DUE_ACTIVE_KINDS_SQL, (ACTIVE, now, now, json.dumps(sorted(kinds)))
        ).fetchall()
    return [_row_to_watch(row) for row in rows]


def due_notifying_watches(db: sqlite3.Connection, now: int) -> list[Watch]:
    rows = db.execute(_SELECT_DUE_NOTIFYING_SQL, (NOTIFYING, now)).fetchall()
    return [_row_to_watch(row) for row in rows]


def record_pending_check(db: sqlite3.Connection, watch: Watch, now: int) -> Watch | None:
    updated = db.execute(
        "UPDATE watches SET last_checked_at = ?, next_check_at = ?, check_count = check_count + 1, "
        "consecutive_errors = 0, last_error = NULL, updated_at = ? "
        "WHERE watch_id = ? AND state = ?",
        (now, now + watch.interval_seconds, now, watch.watch_id, ACTIVE),
    ).rowcount
    return get_watch(db, watch.watch_id) if updated == 1 else None


def record_error_check(
    db: sqlite3.Connection, watch: Watch, now: int, error_code: str
) -> Watch | None:
    updated = db.execute(
        "UPDATE watches SET last_checked_at = ?, next_check_at = ?, check_count = check_count + 1, "
        "consecutive_errors = consecutive_errors + 1, last_error = ?, updated_at = ? "
        "WHERE watch_id = ? AND state = ?",
        (now, now + watch.interval_seconds, error_code, now, watch.watch_id, ACTIVE),
    ).rowcount
    return get_watch(db, watch.watch_id) if updated == 1 else None


def _notice_with_attempt_key(body: str, delivery_key: str, attempt: int) -> str:
    text, separator, last_line = body.rpartition("\n")
    key_prefix = f"Key: {delivery_key}"
    if separator and re.fullmatch(rf"{re.escape(key_prefix)}(?:-[0-9]+)?", last_line):
        body = text
    return f"{body}\n{key_prefix}-{attempt}"


def persist_verdict(  # noqa: PLR0913
    db: sqlite3.Connection,
    watch: Watch,
    *,
    verdict: str,
    verdict_at: int,
    verdict_detail: str,
    notice_body: str,
    count_check: bool,
    last_error: str | None = None,
) -> Watch | None:
    if verdict not in VERDICTS:
        raise ValueError(f"invalid verdict: {verdict!r}")
    check_inc = 1 if count_check else 0
    err_inc = 1 if verdict == "failed" and count_check else 0
    checked_at = verdict_at if count_check else watch.last_checked_at
    updated = db.execute(
        "UPDATE watches SET state = ?, last_checked_at = ?, check_count = check_count + ?, "
        "consecutive_errors = consecutive_errors + ?, last_error = ?, "
        "verdict = ?, verdict_at = ?, verdict_detail = ?, notice_body = ?, "
        "delivery_state = ?, delivery_attempt = 1, delivery_errors = 0, "
        "delivery_message_id = NULL, next_delivery_at = ?, updated_at = ? "
        "WHERE watch_id = ? AND state = ? AND verdict IS NULL",
        (
            NOTIFYING,
            checked_at,
            check_inc,
            err_inc,
            last_error if verdict == "failed" else None,
            verdict,
            verdict_at,
            verdict_detail,
            _notice_with_attempt_key(notice_body, watch.delivery_key, 1),
            "pending",
            verdict_at,
            verdict_at,
            watch.watch_id,
            ACTIVE,
        ),
    ).rowcount
    return get_watch(db, watch.watch_id) if updated == 1 else None


def reserve_delivery_error(
    db: sqlite3.Connection, watch_id: str, now: int, next_due: int
) -> Watch | None:
    # Once reserved, the body must remain identical for every send under this attempt key.
    fresh_notice = db.execute(
        "SELECT notice_body, delivery_key, delivery_attempt FROM watches "
        "WHERE watch_id = ? AND state = ? AND delivery_errors = 0 AND delivery_message_id IS NULL",
        (watch_id, NOTIFYING),
    ).fetchone()
    body = _notice_with_attempt_key(*fresh_notice) if fresh_notice is not None else None
    updated = db.execute(
        "UPDATE watches SET delivery_errors = delivery_errors + 1, "
        "notice_body = COALESCE(?, notice_body), last_delivery_attempt_at = ?, "
        "next_delivery_at = ?, updated_at = ? "
        "WHERE watch_id = ? AND state = ?",
        (body, now, next_due, now, watch_id, NOTIFYING),
    ).rowcount
    return get_watch(db, watch_id) if updated == 1 else None


def mark_delivery_waiting(  # noqa: PLR0913
    db: sqlite3.Connection,
    watch_id: str,
    *,
    message_id: str,
    now: int,
    next_due: int,
    reset_errors: bool,
) -> Watch | None:
    if reset_errors:
        sql = (
            "UPDATE watches SET delivery_state = 'waiting', delivery_message_id = ?, "
            "delivery_errors = 0, next_delivery_at = ?, last_delivery_error = NULL, updated_at = ? "
            "WHERE watch_id = ? AND state = ?"
        )
    else:
        sql = (
            "UPDATE watches SET delivery_state = 'waiting', delivery_message_id = ?, "
            "next_delivery_at = ?, last_delivery_error = NULL, updated_at = ? "
            "WHERE watch_id = ? AND state = ?"
        )
    updated = db.execute(sql, (message_id, next_due, now, watch_id, NOTIFYING)).rowcount
    return get_watch(db, watch_id) if updated == 1 else None


def record_delivery_error(
    db: sqlite3.Connection,
    watch_id: str,
    *,
    now: int,
    next_due: int,
    error: str,
) -> Watch | None:
    updated = db.execute(
        "UPDATE watches SET next_delivery_at = ?, last_delivery_error = ?, updated_at = ? "
        "WHERE watch_id = ? AND state = ?",
        (next_due, error, now, watch_id, NOTIFYING),
    ).rowcount
    return get_watch(db, watch_id) if updated == 1 else None


def advance_delivery_attempt(
    db: sqlite3.Connection,
    watch: Watch,
    *,
    now: int,
    next_due: int,
    error: str,
) -> Watch | None:
    if watch.notice_body is None:
        raise ValueError("watch notice body missing before retry")
    body = _notice_with_attempt_key(
        watch.notice_body, watch.delivery_key, watch.delivery_attempt + 1
    )
    updated = db.execute(
        "UPDATE watches SET delivery_state = 'pending', delivery_attempt = delivery_attempt + 1, "
        "delivery_errors = 0, delivery_message_id = NULL, next_delivery_at = ?, "
        "notice_body = ?, last_delivery_error = ?, updated_at = ? "
        "WHERE watch_id = ? AND state = ?",
        (next_due, body, error, now, watch.watch_id, NOTIFYING),
    ).rowcount
    return get_watch(db, watch.watch_id) if updated == 1 else None


def settle_delivery(  # noqa: PLR0913
    db: sqlite3.Connection,
    watch_id: str,
    *,
    delivery_state: str,
    now: int,
    max_history: int,
    message_id: str | None = None,
    error: str | None = None,
) -> Watch | None:
    if delivery_state not in ("delivered", "unconfirmed", "failed"):
        raise ValueError(f"invalid terminal delivery state: {delivery_state!r}")
    updated = db.execute(
        "UPDATE watches SET state = ?, delivery_state = ?, "
        "delivery_message_id = COALESCE(?, delivery_message_id), "
        "next_delivery_at = NULL, last_delivery_error = ?, settled_at = ?, updated_at = ? "
        "WHERE watch_id = ? AND state = ?",
        (SETTLED, delivery_state, message_id, error, now, now, watch_id, NOTIFYING),
    ).rowcount
    if updated == 1:
        prune_history(db, max_history)
        return get_watch(db, watch_id)
    return None


def prune_history(db: sqlite3.Connection, max_history: int) -> int:
    total = db.execute(
        "SELECT COUNT(*) FROM watches WHERE state IN (?, ?)", (SETTLED, CANCELLED)
    ).fetchone()[0]
    excess = total - max_history
    if excess <= 0:
        return 0
    return db.execute(
        "DELETE FROM watches WHERE watch_id IN ("
        "SELECT watch_id FROM watches WHERE state IN (?, ?) "
        "ORDER BY COALESCE(settled_at, updated_at) ASC, created_at ASC, watch_id ASC LIMIT ?"
        ")",
        (SETTLED, CANCELLED, excess),
    ).rowcount
