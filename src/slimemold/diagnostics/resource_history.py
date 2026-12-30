import json
import math
import os
import sqlite3
import stat
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import cast

from slimemold.diagnostics.resource_findings import (
    INCOMPLETE_INVENTORY,
    TOP_PROCESSES,
    Owner,
    OwnerRow,
    ProcessFinding,
    ProcessRow,
    Reading,
    Snapshot,
    Subject,
    Window,
    advance,
    continuity,
    owner_key,
)
from slimemold.diagnostics.resource_policy import DiskPolicy, disk_row
from slimemold.runtime.resource_sample import ProcessReading, Sample

SCHEMA_VERSION = 1
BUSY_SECONDS = 0.25
MIN_SAMPLE_SECONDS = 45
RETAIN_SAMPLES = 360
RETAIN_SECONDS = 6 * 60 * 60
RETAIN_BYTES = 64 * 1024 * 1024
MAX_PROCESS_BYTES = 64 * 1024 * 1024
RETAIN_UNSEEN_OWNERS = 65_536
RETAIN_BOOTS = 32
RETAIN_CLOSED = 256
REPORT_CLOSED = 20
REPORT_ACTIVE = 256
MAX_QUERY = 360

SCHEMA = (
    """CREATE TABLE samples (
        seq INTEGER PRIMARY KEY,
        boot TEXT NOT NULL,
        at INTEGER NOT NULL,
        elapsed REAL NOT NULL,
        summary TEXT NOT NULL,
        pids TEXT NOT NULL,
        processes BLOB NOT NULL
    )""",
    "CREATE TABLE boots (seq INTEGER PRIMARY KEY, boot TEXT NOT NULL UNIQUE)",
    """CREATE TABLE ownership (
        boot TEXT NOT NULL,
        pid INTEGER NOT NULL,
        started_us INTEGER NOT NULL,
        uid INTEGER NOT NULL,
        agent TEXT NOT NULL,
        session TEXT NOT NULL,
        launch TEXT NOT NULL,
        verified_at INTEGER NOT NULL,
        seen INTEGER NOT NULL,
        PRIMARY KEY (boot, pid, started_us)
    )""",
    """CREATE TABLE windows (
        subject TEXT PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        started_elapsed REAL NOT NULL,
        body TEXT NOT NULL
    )""",
    "CREATE TABLE closed (seq INTEGER PRIMARY KEY, body TEXT NOT NULL)",
)
PROCESS_DATA = "SELECT summary, processes FROM samples ORDER BY seq DESC LIMIT 1"
SUMMARY = "SELECT summary FROM samples ORDER BY seq DESC LIMIT 1"


def _private_file(path: Path, *, writing: bool) -> None:
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    if writing:
        try:
            fd = os.open(path, flags | os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            fd = os.open(path, flags | os.O_RDWR)
    else:
        fd = os.open(path, flags | os.O_RDONLY)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError(f"{path}: resource history must be a private regular file")
    finally:
        os.close(fd)


def _supported(connection: sqlite3.Connection, path: Path) -> bool:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return True
    if version == 0 and not connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        return False
    raise ValueError(f"{path}: resource history schema {version} is not supported")


@contextmanager
def _reader(path: Path) -> Iterator[sqlite3.Connection | None]:
    try:
        _private_file(path, writing=False)
    except FileNotFoundError:
        yield None
        return
    source = f"{path.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(source, uri=True, timeout=BUSY_SECONDS)) as connection, connection:
        connection.execute("BEGIN")
        yield connection if _supported(connection, path) else None


def _json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _snapshot(summary: str, packed: bytes) -> Snapshot:
    reading = cast(Reading, json.loads(summary))
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(packed, MAX_PROCESS_BYTES + 1)
    except zlib.error as exc:
        raise ValueError("unreadable resource process snapshot") from exc
    if not decoder.eof or decoder.unused_data or len(raw) > MAX_PROCESS_BYTES:
        raise ValueError("invalid or oversized resource process snapshot")
    processes = cast(list[ProcessRow], json.loads(raw))
    return Snapshot(reading, {process["pid"]: process for process in processes})


def _pack(processes: dict[int, ProcessRow]) -> tuple[str, bytes]:
    raw = _json(list(processes.values())).encode()
    if len(raw) > MAX_PROCESS_BYTES:
        raise ValueError("resource process snapshot is too large")
    return "," + ",".join(map(str, processes)) + ",", zlib.compress(raw, level=1)


def _owner(values: Owner, at: int) -> OwnerRow:
    return {"agent": values[0], "session": values[1], "launch": values[2], "verified_at": at}


def _process(
    reading: ProcessReading, owner: OwnerRow | None, historical: OwnerRow | None
) -> ProcessRow:
    return {
        "pid": reading.pid,
        "parent": reading.parent,
        "started_us": reading.started_us,
        "uid": reading.uid,
        "name": reading.name,
        "cpu_ns": reading.cpu_ns,
        "rss_bytes": reading.rss_bytes,
        "current_owner": owner,
        "historical_owner": historical,
    }


def _ownership(connection: sqlite3.Connection, boot: str) -> dict[tuple[int, int], OwnerRow]:
    return {
        (pid, started): _owner((agent, session, launch), verified)
        for pid, started, agent, session, launch, verified in connection.execute(
            """SELECT pid, started_us, agent, session, launch, verified_at
               FROM ownership WHERE boot = ?""",
            (boot,),
        )
    }


def _observe(
    connection: sqlite3.Connection, sample: Sample, owners: dict[int, Owner], seq: int
) -> dict[int, ProcessRow]:
    recorded = _ownership(connection, sample.boot)
    processes = {
        process.pid: _process(
            process,
            _owner(owners[process.pid], sample.at) if process.pid in owners else None,
            recorded.get((process.pid, process.started_us)),
        )
        for process in sample.processes
    }
    connection.executemany(
        """INSERT INTO ownership VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (boot, pid, started_us) DO UPDATE SET
               uid = excluded.uid, agent = excluded.agent, session = excluded.session,
               launch = excluded.launch, verified_at = excluded.verified_at, seen = excluded.seen""",
        (
            (
                sample.boot,
                process["pid"],
                process["started_us"],
                process["uid"],
                *owner_key(known),
                known["verified_at"],
                seq,
            )
            for process in processes.values()
            if (known := process["current_owner"] or process["historical_owner"]) is not None
        ),
    )
    return processes


def _reading(
    sample: Sample,
    processes: dict[int, ProcessRow],
    issues: tuple[str, ...],
    previous: Reading | None,
    disk_policy: DiskPolicy | None,
) -> Reading:
    ranked = sorted(processes.values(), key=lambda process: (-process["rss_bytes"], process["pid"]))
    reading: Reading = {
        "boot": sample.boot,
        "at": sample.at,
        "elapsed": sample.elapsed,
        "awake": sample.awake,
        "pressure": sample.pressure,
        "counters": {
            key: {"observed": value, "ceiling": ceiling}
            for key, (value, ceiling) in sample.counters.items()
        },
        "issues": list(dict.fromkeys((*sample.issues, *issues))),
        "ownership_issues": list(issues),
        "compressed_bytes": sample.compressed_bytes,
        "swap_used_bytes": sample.swap_used_bytes,
        "process_count": len(processes),
        "process_inventory_complete": INCOMPLETE_INVENTORY.isdisjoint(sample.issues),
        "complete_uid": sample.complete_uid,
        "continuity": continuity(previous, sample.boot, sample.elapsed, sample.awake),
        "processes": ranked[:TOP_PROCESSES],
    }
    if sample.memory_processes:
        reading["memory_processes"] = [
            {
                "pid": process.pid,
                "name": process.name,
                "footprint_bytes": process.footprint_bytes,
                "compressed_bytes": process.compressed_bytes,
            }
            for process in sample.memory_processes
        ]
    if sample.disk is not None:
        reading["disk"] = disk_row(sample.disk, disk_policy)
    return reading


def _save_findings(
    connection: sqlite3.Connection, previous: Snapshot | None, current: Snapshot
) -> None:
    known: dict[Subject, Window] = {
        tuple(json.loads(subject)): Window(**json.loads(body))
        for subject, body in connection.execute("SELECT subject, body FROM windows")
    }
    open_windows, closed = advance(previous, current, known)
    connection.execute("DELETE FROM windows")
    connection.executemany(
        "INSERT INTO windows VALUES (?, ?, ?, ?, ?, ?)",
        (
            (
                _json(subject),
                window.id,
                subject[0],
                window.status,
                window.started_elapsed,
                _json(asdict(window)),
            )
            for subject, window in open_windows.items()
        ),
    )
    connection.executemany(
        "INSERT INTO closed (body) VALUES (?)", ((_json(row),) for row in closed)
    )


def _prune(connection: sqlite3.Connection, seq: int, latest: Reading) -> None:
    connection.execute(
        """DELETE FROM samples
           WHERE (boot = ? AND elapsed < ?) OR (boot != ? AND at < ?)""",
        (
            latest["boot"],
            latest["elapsed"] - RETAIN_SECONDS,
            latest["boot"],
            latest["at"] - RETAIN_SECONDS,
        ),
    )
    connection.execute(
        """DELETE FROM samples WHERE seq IN (
               SELECT seq FROM (
                   SELECT seq, row_number() OVER newest AS position,
                          sum(length(summary) + length(pids) + length(processes)) OVER newest AS bytes
                   FROM samples WINDOW newest AS (ORDER BY seq DESC)
               ) WHERE position > ? OR (position > 1 AND bytes > ?)
           )""",
        (RETAIN_SAMPLES, RETAIN_BYTES),
    )
    connection.execute(
        """DELETE FROM ownership WHERE boot != ? OR seen <= ?
           OR (seen < ? AND (? OR uid = ?))""",
        (
            latest["boot"],
            seq - RETAIN_SAMPLES,
            seq,
            latest["process_inventory_complete"],
            latest["complete_uid"],
        ),
    )
    connection.execute(
        """DELETE FROM ownership WHERE rowid IN (
               SELECT rowid FROM ownership WHERE seen < ?
               ORDER BY seen DESC, rowid DESC LIMIT -1 OFFSET ?
           )""",
        (seq, RETAIN_UNSEEN_OWNERS),
    )
    connection.execute(
        "DELETE FROM boots WHERE seq <= (SELECT max(seq) - ? FROM boots)", (RETAIN_BOOTS,)
    )
    connection.execute(
        "DELETE FROM closed WHERE seq <= (SELECT max(seq) - ? FROM closed)", (RETAIN_CLOSED,)
    )


def _next_sequence(connection: sqlite3.Connection, sample: Sample) -> int | None:
    last = connection.execute(
        "SELECT seq, boot, elapsed FROM samples ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    if last is None or sample.boot != last[1]:
        registered = connection.execute(
            "INSERT OR IGNORE INTO boots (boot) VALUES (?)", (sample.boot,)
        )
        if registered.rowcount == 0:
            return None
    elif sample.elapsed - last[2] < MIN_SAMPLE_SECONDS:
        return None
    return 1 if last is None else int(last[0]) + 1


def record(
    path: Path,
    sample: Sample,
    owners: dict[int, Owner],
    issues: tuple[str, ...],
    disk_policy: DiskPolicy | None = None,
) -> bool:
    if (
        not math.isfinite(sample.elapsed)
        or sample.elapsed < 0
        or (sample.awake is not None and (not math.isfinite(sample.awake) or sample.awake < 0))
    ):
        raise ValueError("resource sample has an invalid monotonic timestamp")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_file(path, writing=True)
    with closing(sqlite3.connect(path, timeout=BUSY_SECONDS)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if not _supported(connection, path):
            for statement in SCHEMA:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        seq = _next_sequence(connection, sample)
        if seq is None:
            return False
        row = connection.execute(PROCESS_DATA).fetchone()
        previous = _snapshot(*row) if row is not None else None
        processes = _observe(connection, sample, owners, seq)
        latest = _reading(
            sample, processes, issues, previous.reading if previous else None, disk_policy
        )
        connection.execute(
            "INSERT INTO samples VALUES (?, ?, ?, ?, ?, ?, ?)",
            (seq, sample.boot, sample.at, sample.elapsed, _json(latest), *_pack(processes)),
        )
        _save_findings(connection, previous, Snapshot(latest, processes))
        _prune(connection, seq, latest)
    return True


def _document(kind: str, body: str) -> dict[str, object]:
    return Window(**json.loads(body)).document(kind)


def report(path: Path) -> dict[str, object]:
    finding_rows: list[tuple[str, str]] = []
    closed: list[tuple[str]] = []
    active_count = 0
    row: tuple[str] | None = None
    with _reader(path) as connection:
        if connection is not None:
            row = connection.execute(SUMMARY).fetchone()
            active_count = connection.execute(
                "SELECT count(*) FROM windows WHERE status = 'active'"
            ).fetchone()[0]
            finding_rows = connection.execute(
                """SELECT kind, body FROM windows WHERE status = 'active'
                   ORDER BY started_elapsed, id LIMIT ?""",
                (REPORT_ACTIVE,),
            ).fetchall()
            closed = connection.execute(
                "SELECT body FROM closed ORDER BY seq DESC LIMIT ?", (REPORT_CLOSED,)
            ).fetchall()
    return {
        "schema_version": SCHEMA_VERSION,
        "latest": json.loads(row[0]) if row is not None else None,
        "findings": [_document(kind, body) for kind, body in finding_rows],
        "active_finding_count": active_count,
        "recent_findings": [json.loads(body) for (body,) in closed],
    }


def delivery_report(path: Path) -> dict[str, object]:
    with _reader(path) as connection:
        if connection is None:
            return {"latest": None, "findings": [], "recent_findings": []}
        latest = connection.execute(SUMMARY).fetchone()
        active: list[dict[str, object]] = []
        for (
            ident,
            kind,
            pressure,
            recovering,
            memory_unavailable,
            severity,
            critical_since,
        ) in connection.execute(
            """SELECT id, kind, json_extract(body, '$.details.pressure'),
                      json_extract(body, '$.recovering'),
                      json_type(body, '$.details.memory_processes_unavailable') = 'true',
                      json_extract(body, '$.details.severity'),
                      json_extract(body, '$.details.critical_since')
               FROM windows
               WHERE status = 'active' ORDER BY started_elapsed, id"""
        ):
            item: dict[str, object] = {
                "id": ident,
                "kind": kind,
                "pressure": pressure,
                "recovering": bool(recovering),
            }
            if memory_unavailable:
                item["memory_processes_unavailable"] = True
            if kind == "disk":
                item.update(severity=severity, critical_since=critical_since)
            active.append(item)
        resolved = [
            {"id": ident, "status": "resolved"}
            for (ident,) in connection.execute(
                "SELECT json_extract(body, '$.id') FROM closed WHERE json_extract(body, '$.status') = 'resolved'"
            )
        ]
    return {
        "latest": json.loads(latest[0]) if latest is not None else None,
        "findings": active,
        "recent_findings": resolved,
    }


def finding(path: Path, finding_id: str) -> dict[str, object] | None:
    with _reader(path) as connection:
        if connection is None:
            return None
        active = connection.execute(
            "SELECT kind, body FROM windows WHERE status = 'active' AND id = ?", (finding_id,)
        ).fetchone()
        if active is not None:
            return _document(*active)
        closed = connection.execute(
            "SELECT body FROM closed WHERE json_extract(body, '$.id') = ? ORDER BY seq DESC LIMIT 1",
            (finding_id,),
        ).fetchone()
    return cast(dict[str, object], json.loads(closed[0])) if closed is not None else None


def history(
    path: Path, *, limit: int = 60, since: int | None = None, pid: int | None = None
) -> dict[str, object]:
    if not 1 <= limit <= MAX_QUERY:
        raise ValueError(f"resource history limit must be between 1 and {MAX_QUERY}")
    if since is not None and not -(2**63) <= since < 2**63:
        raise ValueError("resource history timestamp is out of range")
    if pid is not None and pid <= 0:
        raise ValueError("resource history PID must be positive")
    readings: list[Reading] = []
    token = f",{pid}," if pid is not None else None
    with _reader(path) as connection:
        if connection is None:
            return {"schema_version": SCHEMA_VERSION, "readings": readings}
        rows = connection.execute(
            """SELECT summary, CASE WHEN ? THEN processes ELSE NULL END FROM samples
               WHERE (? IS NULL OR at >= ?) AND (? IS NULL OR instr(pids, ?) > 0)
               ORDER BY seq DESC LIMIT ?""",
            (pid is not None, since, since, token, token, limit),
        ).fetchall()
    for summary, packed in rows:
        if pid is None:
            readings.append(json.loads(summary))
        else:
            snapshot = _snapshot(summary, packed)
            if (process := snapshot.processes.get(pid)) is not None:
                readings.append({**snapshot.reading, "processes": [process]})
    return {"schema_version": SCHEMA_VERSION, "readings": readings}


def process_finding(path: Path, finding_id: str) -> ProcessFinding | None:
    with _reader(path) as connection:
        if connection is None:
            return None
        row = connection.execute(
            """SELECT body FROM windows
               WHERE kind = 'process_cpu' AND status = 'active' AND id = ?""",
            (finding_id,),
        ).fetchone()
    return cast(ProcessFinding, _document("process_cpu", row[0])) if row is not None else None
