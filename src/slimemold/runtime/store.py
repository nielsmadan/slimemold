import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

SCHEMA = 1
NAME = "history.sqlite3"
FINISH_WAIT = 5.0
KINDS = ("run-start", "event", "run-finish")
TABLE = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    trigger_id TEXT,
    kind TEXT NOT NULL,
    body TEXT NOT NULL
)
"""
INDEXES = (
    "CREATE INDEX IF NOT EXISTS events_run ON events (run_id)",
    "CREATE INDEX IF NOT EXISTS events_trigger ON events (trigger_id)",
    "CREATE INDEX IF NOT EXISTS events_at ON events (at)",
)
STORE_ERRORS = (sqlite3.Error, OSError, ValueError)


@dataclass(frozen=True)
class Entry:
    at: int
    run_id: str
    trigger_id: str | None
    kind: str
    body: Mapping[str, object]


@dataclass(frozen=True)
class Record:
    seq: int
    entry: Entry


@dataclass(frozen=True)
class Problem:
    seq: int
    message: str


@dataclass(frozen=True)
class Page:
    records: list[Record]
    problems: list[Problem]
    last: int


def typed(body: Mapping[str, object], required: Mapping[str, type], optional: str = "") -> bool:
    return all(type(body.get(key)) is kind for key, kind in required.items()) and (
        not optional or type(body.get(optional, "")) is str
    )


def valid_body(kind: str, at: int, body: Mapping[str, object]) -> bool:
    if kind == "run-start":
        return typed(body, {"job": str, "version": str, "service": bool, "pid": int})
    if kind == "run-finish":
        return typed(body, {"exit": int}, "error") and type(body.get("duration_ms", 0)) is int
    return typed(body, {"event": str}) and body.get("at") == at and type(body["at"]) is int


def invalid_constant(value: str) -> object:
    raise ValueError(f"{value} is not JSON")


def decode(row: tuple[object, ...]) -> Entry:
    _, at, run_id, trigger_id, kind, body = row
    if (
        type(at) is not int
        or not isinstance(run_id, str)
        or not run_id
        or not (trigger_id is None or (isinstance(trigger_id, str) and trigger_id))
        or kind not in KINDS
        or not isinstance(body, str)
    ):
        raise ValueError("invalid columns")
    try:
        parsed = json.loads(body, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError("body is not JSON") from exc
    if type(parsed) is not dict:
        raise ValueError("body is not an object")
    if not valid_body(str(kind), at, parsed):
        raise ValueError(f"invalid {kind} body")
    return Entry(at, run_id, trigger_id, str(kind), parsed)


def connect(path: Path, wait: float = 0) -> sqlite3.Connection:
    if path.is_symlink():
        raise ValueError(f"refusing to open symlink: {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    connection = sqlite3.connect(path, timeout=wait, isolation_level=None)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA):
            raise ValueError(f"{path}: store schema {version} is not supported")
        if version == 0:
            connection.execute(TABLE)
            for index in INDEXES:
                connection.execute(index)
            connection.execute(f"PRAGMA user_version = {SCHEMA}")
    except BaseException:
        connection.close()
        raise
    return connection


def append(connection: sqlite3.Connection, entry: Entry) -> None:
    connection.execute(
        "INSERT INTO events (at, run_id, trigger_id, kind, body) VALUES (?, ?, ?, ?, ?)",
        (entry.at, entry.run_id, entry.trigger_id, entry.kind, json.dumps(entry.body)),
    )


SELECT = "SELECT seq, at, run_id, trigger_id, kind, body FROM events"


def scan(path: Path, where: str, values: tuple[int | str, ...], start: int) -> Page:
    page = Page([], [], start)
    source = f"{path.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(source, uri=True, timeout=5)) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA:
            raise ValueError(f"{path}: store schema {version} is not supported")
        for row in connection.execute(f"{SELECT} WHERE {where}", values):
            page = replace(page, last=row[0])
            try:
                page.records.append(Record(row[0], decode(row)))
            except ValueError as exc:
                page.problems.append(Problem(row[0], str(exc)))
    return page


def read(path: Path, *, after: int = 0, limit: int = 1000) -> Page:
    return scan(path, "seq > ? ORDER BY seq LIMIT ?", (after, limit), after)


IN_WINDOW = "run_id IN (SELECT run_id FROM events WHERE at >= ?) ORDER BY seq"
LATEST_START = """SELECT run_id FROM events WHERE seq = (
    SELECT s.seq FROM events s
    WHERE s.kind = 'run-start'
    AND CASE WHEN json_valid(s.body) THEN json_extract(s.body, '$.job') END = ?
    AND CASE WHEN json_valid(s.body) THEN json_extract(s.body, '$.service') END = 1
    ORDER BY s.at DESC, s.seq DESC LIMIT 1
)"""
LATEST_SUCCESS = """SELECT run_id FROM events WHERE seq = (
    SELECT f.seq FROM events f JOIN events s ON s.run_id = f.run_id
    WHERE f.kind = 'run-finish' AND s.kind = 'run-start'
    AND CASE WHEN json_valid(f.body) THEN json_extract(f.body, '$.exit') END = 0
    AND CASE WHEN json_valid(s.body) THEN json_extract(s.body, '$.job') END = ?
    AND CASE WHEN json_valid(s.body) THEN json_extract(s.body, '$.service') END = 1
    ORDER BY f.at DESC, f.seq DESC LIMIT 1
)"""
LATEST_FAILURE = """SELECT run_id FROM events WHERE seq = (
    SELECT f.seq FROM events f JOIN events s ON s.run_id = f.run_id
    WHERE f.kind = 'run-finish' AND s.kind = 'run-start'
    AND CASE WHEN json_valid(f.body) THEN json_extract(f.body, '$.exit') END != 0
    AND CASE WHEN json_valid(s.body) THEN json_extract(s.body, '$.job') END = ?
    AND CASE WHEN json_valid(s.body) THEN json_extract(s.body, '$.service') END = 1
    ORDER BY f.at DESC, f.seq DESC LIMIT 1
)"""
LATEST = (LATEST_START, LATEST_SUCCESS, LATEST_FAILURE)


FINISHED_AFTER = (
    "run_id IN (SELECT run_id FROM events WHERE seq > ? AND kind = 'run-finish') ORDER BY seq"
)


def finished_after(path: Path, after: int) -> Page:
    return scan(path, FINISHED_AFTER, (after,), after)


NAMED_AFTER = (
    "seq > ? AND kind = 'event' "
    "AND CASE WHEN json_valid(body) THEN json_extract(body, '$.event') END = ? ORDER BY seq"
)


def events_after(path: Path, after: int, name: str) -> Page:
    return scan(path, NAMED_AFTER, (after, name), after)


def named_since(
    path: Path, name: str, since: int, *, after: int = 0, until: int = 2**63 - 1
) -> Page:
    return scan(path, "at BETWEEN ? AND ? AND " + NAMED_AFTER, (since, until, after, name), after)


def latest_seq(path: Path) -> int:
    return scan(path, "seq = (SELECT max(seq) FROM events)", (), 0).last


def window(path: Path, since: int, jobs: Sequence[str], *, events_since: int | None = None) -> Page:
    pages = [
        scan(path, IN_WINDOW, (since,), 0),
        *(
            scan(path, f"run_id IN ({latest}) ORDER BY seq", (job,), 0)
            for job in jobs
            for latest in LATEST
        ),
    ]
    if events_since is not None and events_since < since:
        pages.append(
            scan(
                path, "kind = 'event' AND at >= ? AND at < ? ORDER BY seq", (events_since, since), 0
            )
        )
    records = {r.seq: r for page in pages for r in page.records}
    problems = {p.seq: p for page in pages for p in page.problems}
    return Page(
        [records[seq] for seq in sorted(records)],
        [problems[seq] for seq in sorted(problems)],
        max((page.last for page in pages), default=0),
    )


ENDED_BEFORE = (
    "SELECT run_id FROM events WHERE at < ? EXCEPT SELECT run_id FROM events WHERE at >= ?"
)
DELETE_RUNS = "DELETE FROM events WHERE run_id IN ({runs} LIMIT ?)"


def prune(connection: sqlite3.Connection, before: int, jobs: Sequence[str], runs: int) -> int:
    kept = [(latest, job) for job in jobs for latest in LATEST]
    old = ENDED_BEFORE + "".join(f" EXCEPT {latest}" for latest, _ in kept)
    connection.execute("BEGIN IMMEDIATE")
    try:
        for latest, job in kept:
            for row in connection.execute(f"{SELECT} WHERE run_id IN ({latest})", (job,)):
                check_kept(row)
        deleted = connection.execute(
            DELETE_RUNS.format(runs=old), (before, before, *(job for _, job in kept), runs)
        ).rowcount
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    return deleted


def check_kept(row: tuple[object, ...]) -> None:
    try:
        decode(row)
    except ValueError as exc:
        raise ValueError(f"history row {row[0]}: {exc}; nothing pruned") from exc


def new_run_id() -> str:
    return f"run_{os.urandom(8).hex()}"


def record_observation(path: Path, at: int, body: Mapping[str, object], wait: float = 0) -> None:
    with closing(connect(path, wait)) as connection:
        append(connection, Entry(at, new_run_id(), None, "event", body))


def contended(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and exc.sqlite_errorcode in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


@dataclass
class Run:
    run_id: str
    path: Path
    job: str
    connection: sqlite3.Connection | None = None
    failure: str | None = None
    exit: int = 0
    pending: list[Entry] = field(default_factory=list)

    def append(
        self, kind: str, body: Mapping[str, object], at: int, trigger_id: str | None = None
    ) -> None:
        self.pending.append(Entry(at, self.run_id, trigger_id, kind, body))
        self.flush(0)

    def flush(self, wait: float) -> None:
        if self.failure is not None:
            return
        try:
            if self.connection is None:
                self.connection = connect(self.path, wait)
            self.connection.execute(f"PRAGMA busy_timeout = {int(wait * 1000)}")
            while self.pending:
                append(self.connection, self.pending[0])
                del self.pending[0]
        except STORE_ERRORS as exc:
            if wait or not contended(exc):
                self.fail(exc)

    def fail(self, exc: BaseException) -> None:
        self.failure = self.failure or f"{type(exc).__name__}: {exc}"
        self.close()

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def record(self, event: Mapping[str, object], trigger_id: str | None = None) -> None:
        at = event.get("at")
        if type(at) is int:
            self.append("event", event, at, trigger_id)
        else:
            self.fail(ValueError("event has no integer at"))


@dataclass(frozen=True)
class Clock:
    wall: Callable[[], float] = time.time
    elapsed: Callable[[], float] = time.monotonic


@contextmanager
def recording(
    path: Path,
    start: Mapping[str, object],
    run_id: str,
    clock: Clock,
    report: Callable[[Run], None],
) -> Iterator[Run]:
    run = Run(run_id, path, str(start.get("job", "")))
    began = clock.elapsed()
    run.append("run-start", start, int(clock.wall()))

    def finish(body: Mapping[str, object]) -> None:
        duration = int((clock.elapsed() - began) * 1000)
        run.append("run-finish", {**body, "duration_ms": duration}, int(clock.wall()))

    try:
        yield run
    except Exception as exc:
        finish({"exit": 1, "error": str(exc)})
        raise
    else:
        finish({"exit": run.exit})
    finally:
        run.flush(FINISH_WAIT)
        run.close()
        if run.failure is not None:
            report(run)
