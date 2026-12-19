import errno
import fcntl
import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path
from typing import Literal

from slimemold.launch_records import check_directory
from slimemold.resource_lifetime import Lifetime
from slimemold.resource_sample import Sample, read_process

type Owner = tuple[str, str, str]
type Generation = tuple[str, int, int]
type Disposition = Literal["exclusive", "adopted", "excluded", "unresolved"]

SCHEMA = 1
MAX_PAGES = 8192
MAX_PINS = 2048
MAX_PIN_BYTES = 2048
MAX_CASES = 512
MAX_CASE_BYTES = 4096
RETAIN_DEAD_CASES = 128
CASE_HEADROOM = 32
RETIRE_PROBES = 256
SAMPLE_SECONDS = 60
AUDIT_LIMIT = 40
ACTIONS = (
    "eligibility_verified",
    "term_intent",
    "term_result",
    "kill_intent",
    "kill_result",
    "next_cpu",
)
OWNER_FIELDS = 3
MAX_OWNER_FIELD = 128
TABLES = (
    (
        "CREATE TABLE pins (boot TEXT, pid INTEGER, started_us INTEGER, body TEXT NOT NULL, "
        "PRIMARY KEY (boot, pid, started_us)) WITHOUT ROWID"
    ),
    (
        "CREATE TABLE claims (boot TEXT, pid INTEGER, started_us INTEGER, body TEXT NOT NULL, "
        "PRIMARY KEY (boot, pid, started_us)) WITHOUT ROWID"
    ),
    (
        "CREATE TABLE cases (id TEXT PRIMARY KEY, boot TEXT NOT NULL, pid INTEGER NOT NULL, "
        "started_us INTEGER NOT NULL, phase TEXT NOT NULL, next_check_at INTEGER, body TEXT NOT NULL) WITHOUT ROWID"
    ),
    (
        "CREATE TABLE audit (seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at INTEGER NOT NULL, "
        "event TEXT NOT NULL, value TEXT NOT NULL)"
    ),
    "CREATE INDEX case_audit ON audit (id, seq)",
    "CREATE INDEX case_due ON cases (next_check_at) WHERE next_check_at IS NOT NULL",
    "CREATE INDEX case_generation ON cases (boot, pid, started_us)",
)


@dataclass(frozen=True)
class Pin:
    lifetime: Lifetime
    owner: Owner
    observed_at: int
    members: tuple[str, ...]
    roots: tuple[Lifetime, ...]
    exclusion: str | None = None
    exclusion_executable: str | None = None
    protection_checked: bool = False

    @property
    def generation(self) -> Generation:
        return self.lifetime.boot, self.lifetime.pid, self.lifetime.started_us


@dataclass(frozen=True)
class Case:
    id: str
    boot: str
    pid: int
    started_us: int
    owner: Owner | None
    sampled_at: int
    cpu_seconds: float
    cpu_min: float
    cpu_max: float
    last_cpu: float
    uid: int | None = None
    version: int | None = None
    action_elapsed: float | None = None
    action_awake: float | None = None
    action_cpu_ns: int | None = None
    post_cpu: float | None = None
    post_sampled_at: int | None = None
    status: str = "open"
    reason: str = "new"
    next_check_at: int | None = None
    disposition: Disposition | None = None
    evidence: str | None = None
    end_evidence: str | None = None
    recorded_run: str | None = None
    absent_at: int | None = None
    absent_elapsed: float | None = None
    phase: str = "observing"
    phase_at: int | None = None
    phase_elapsed: float | None = None
    phase_awake: float | None = None
    attempts: int = 0
    rechecks: int = 0

    @property
    def generation(self) -> Generation:
        return self.boot, self.pid, self.started_us

    @property
    def lifetime(self) -> Lifetime | None:
        if self.uid is None or self.version is None:
            return None
        return Lifetime(*self.generation, self.uid, self.version)


@dataclass(frozen=True)
class CaseCheck:
    finding_id: str
    due_at: int
    owner_wait: bool = False


class BusyError(RuntimeError):
    pass


class CapacityError(RuntimeError):
    pass


def store_path(history: Path) -> Path:
    return history.with_name("resource-cases.sqlite3")


def private_file(path: Path, *, create: bool = True) -> int:
    flags = os.O_CREAT | os.O_RDWR if create else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        os.close(fd)
        raise ValueError("resource case state is not private")
    return fd


def acquire_lock(descriptor: int, wait: float) -> None:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BusyError("resource case state is busy") from exc
            time.sleep(min(remaining, 0.05))


@contextmanager
def locked(history: Path, *, wait: float = 0) -> Iterator[sqlite3.Connection]:
    path = store_path(history)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(path.parent)
    with os.fdopen(private_file(path.with_suffix(".lock")), "rb") as lock:
        acquire_lock(lock.fileno(), wait)
        os.close(private_file(path))
        with closing(sqlite3.connect(path, timeout=1, isolation_level=None)) as db:
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("PRAGMA synchronous = FULL")
            limit = db.execute(f"PRAGMA max_page_count = {MAX_PAGES}").fetchone()[0]
            if limit != MAX_PAGES:
                raise ValueError("resource case store exceeds its size limit")
            schema = db.execute("PRAGMA user_version").fetchone()[0]
            if schema == 0:
                with transaction(db):
                    for statement in TABLES:
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version = {SCHEMA}")
            elif schema != SCHEMA:
                raise ValueError("unsupported resource case store schema")
            yield db


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[None]:
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield


def owner_value(value: object) -> Owner:
    if (
        not isinstance(value, (tuple, list))
        or len(value) != OWNER_FIELDS
        or any(
            not isinstance(part, str) or not part or len(part) > MAX_OWNER_FIELD for part in value
        )
    ):
        raise ValueError("invalid resource case owner")
    agent, session, launch = value
    return str(agent), str(session), str(launch)


def pin_value(raw: str) -> Pin:
    entry = json.loads(raw)
    return Pin(
        Lifetime(**entry["lifetime"]),
        owner_value(entry["owner"]),
        int(entry["observed_at"]),
        tuple(entry["members"]),
        tuple(Lifetime(**root) for root in entry["roots"]),
        entry.get("exclusion"),
        entry.get("exclusion_executable"),
        entry.get("protection_checked") is True,
    )


def pinned(db: sqlite3.Connection, generation: Generation) -> Pin | None:
    row = db.execute("SELECT body FROM pins WHERE (boot, pid, started_us) = (?, ?, ?)", generation)
    found = row.fetchone()
    return pin_value(found[0]) if found is not None else None


def existing_owners(db: sqlite3.Connection, boot: str) -> dict[Generation, Owner]:
    rows = db.execute(
        "SELECT pid, started_us, json_extract(body, '$.owner') FROM pins WHERE boot = ?", (boot,)
    )
    return {(boot, pid, started_us): owner_value(json.loads(raw)) for pid, started_us, raw in rows}


def used_pages(db: sqlite3.Connection) -> int:
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    free = db.execute("PRAGMA freelist_count").fetchone()[0]
    return int(pages) - int(free)


def count_pins(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT count(*) FROM pins").fetchone()[0])


def pin_room(db: sqlite3.Connection) -> bool:
    return count_pins(db) < MAX_PINS and used_pages(db) < MAX_PAGES // 2


def action_room(db: sqlite3.Connection) -> bool:
    return used_pages(db) < MAX_PAGES * 3 // 4


def encode(body: object) -> str:
    return json.dumps(body, separators=(",", ":"), allow_nan=False)


def store_pins(db: sqlite3.Connection, pins: list[Pin]) -> int:
    remaining = MAX_PINS - count_pins(db)
    if not pins or remaining <= 0:
        return 0
    tracked = set(db.execute("SELECT DISTINCT boot, pid, started_us FROM cases"))
    inserted = 0
    for pin in sorted(pins, key=lambda item: item.generation not in tracked):
        if inserted >= remaining or used_pages(db) >= MAX_PAGES // 2:
            break
        body = encode(asdict(pin))
        if len(body) > MAX_PIN_BYTES:
            continue
        result = db.execute(
            """INSERT OR IGNORE INTO pins
               SELECT ?, ?, ?, ? WHERE NOT EXISTS (
                   SELECT 1 FROM claims WHERE (boot, pid, started_us) = (?, ?, ?)
               )""",
            (*pin.generation, body, *pin.generation),
        )
        inserted += result.rowcount
    return inserted


def gone(generation: Generation, current_boot: str) -> bool:
    boot, pid, started_us = generation
    if boot != current_boot:
        return True
    try:
        process = read_process(pid)
    except OSError as exc:
        return exc.errno == errno.ESRCH
    except ValueError:
        return False
    return process.pid == pid and process.started_us > 0 and process.started_us != started_us


def candidates(
    generations: Iterator[Generation], sample: Sample, present: set[Generation], limit: int
) -> list[Generation]:
    unseen = [generation for generation in generations if generation not in present]
    if len(unseen) <= limit:
        return unseen
    offset = int(sample.elapsed // SAMPLE_SECONDS) * limit % len(unseen)
    return (unseen[offset:] + unseen[:offset])[:limit]


def delete_evidence(db: sqlite3.Connection, dead: set[Generation]) -> None:
    db.executemany("DELETE FROM pins WHERE (boot, pid, started_us) = (?, ?, ?)", dead)
    db.executemany("DELETE FROM claims WHERE (boot, pid, started_us) = (?, ?, ?)", dead)


def trim_archive(db: sqlite3.Connection, dead: set[Generation]) -> set[Generation]:
    cases = db.execute(
        """SELECT id, boot, pid, started_us,
                  phase != 'observing' AND json_extract(body, '$.post_sampled_at') IS NULL
           FROM cases
           ORDER BY json_extract(body, '$.sampled_at') DESC, id"""
    ).fetchall()
    retired = [
        (ident, (boot, pid, started))
        for ident, boot, pid, started, awaiting_reading in cases
        if (boot, pid, started) in dead and not awaiting_reading
    ]
    active = len(cases) - len(retired)
    keep = min(RETAIN_DEAD_CASES, max(0, MAX_CASES - CASE_HEADROOM - active))
    removed = {ident for ident, _ in retired[keep:]}
    db.executemany("DELETE FROM audit WHERE id = ?", ((ident,) for ident in removed))
    db.executemany("DELETE FROM cases WHERE id = ?", ((ident,) for ident in removed))
    return dead - {
        (boot, pid, started) for ident, boot, pid, started, _ in cases if ident not in removed
    }


def trim_optional(db: sqlite3.Connection) -> None:
    while (excess := max(count_pins(db) - MAX_PINS, 2 * (used_pages(db) - MAX_PAGES // 2))) > 0:
        deleted = db.execute(
            """DELETE FROM pins WHERE (boot, pid, started_us) IN (
                   SELECT boot, pid, started_us FROM pins
                   EXCEPT SELECT boot, pid, started_us FROM claims
                   EXCEPT SELECT boot, pid, started_us FROM cases
                   LIMIT ?
               )""",
            (excess,),
        ).rowcount
        if deleted == 0:
            return


def retire(db: sqlite3.Connection, sample: Sample) -> None:
    if not sample.boot:
        return
    present = {(sample.boot, process.pid, process.started_us) for process in sample.processes}
    tracked = db.execute(
        "SELECT DISTINCT boot, pid, started_us FROM cases ORDER BY boot, pid, started_us"
    )
    optional = db.execute(
        """SELECT boot, pid, started_us FROM pins
           UNION SELECT boot, pid, started_us FROM claims
           EXCEPT SELECT boot, pid, started_us FROM cases
           ORDER BY boot, pid, started_us"""
    )
    targets = [
        *candidates(iter(tracked), sample, present, MAX_CASES),
        *candidates(iter(optional), sample, present, RETIRE_PROBES),
    ]
    dead = {generation for generation in targets if gone(generation, sample.boot)}
    if dead:
        delete_evidence(db, trim_archive(db, dead))
    trim_optional(db)


def claim(db: sqlite3.Connection, generation: Generation, owner: Owner, at: int) -> None:
    body = encode({"owner": owner_value(owner), "at": at, "reason": "adopted"})
    db.execute("INSERT OR IGNORE INTO claims VALUES (?, ?, ?, ?)", (*generation, body))


def veto(db: sqlite3.Connection, case: Case, at: int) -> None:
    body = encode({"reason": case.disposition, "evidence": case.evidence, "at": at})
    generation = case.generation
    db.execute("INSERT OR IGNORE INTO claims VALUES (?, ?, ?, ?)", (*generation, body))


def claimant(db: sqlite3.Connection, generation: Generation) -> dict[str, object] | None:
    found = db.execute(
        "SELECT body FROM claims WHERE (boot, pid, started_us) = (?, ?, ?)", generation
    ).fetchone()
    if found is None:
        return None
    data: dict[str, object] = json.loads(found[0])
    return data


def load(db: sqlite3.Connection, finding_id: str) -> Case | None:
    found = db.execute("SELECT body FROM cases WHERE id = ?", (finding_id,)).fetchone()
    if found is None:
        return None
    raw = json.loads(found[0])
    for key in ("sampled_elapsed", "sampled_awake", "cpu_ns"):
        raw.pop(key, None)
    raw["owner"] = owner_value(raw["owner"]) if raw["owner"] is not None else None
    case = Case(**raw)
    if case.id != finding_id:
        raise ValueError("resource case ID changed")
    return case


def awaiting_reading(db: sqlite3.Connection) -> tuple[Case, ...]:
    ids = db.execute(
        "SELECT id FROM cases WHERE phase != 'observing' AND json_extract(body, '$.post_sampled_at') IS NULL"
    ).fetchall()
    return tuple(case for (ident,) in ids if (case := load(db, ident)) is not None)


def save(db: sqlite3.Connection, case: Case) -> None:
    body = encode(asdict(case))
    if len(body) > MAX_CASE_BYTES:
        raise ValueError("resource case record is too large")
    present = db.execute("SELECT 1 FROM cases WHERE id = ?", (case.id,)).fetchone()
    if present is None and (
        db.execute("SELECT count(*) FROM cases").fetchone()[0] >= MAX_CASES or not action_room(db)
    ):
        raise CapacityError("resource case store has no room for a new case")
    db.execute(
        "INSERT INTO cases VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE "
        "SET phase = excluded.phase, next_check_at = excluded.next_check_at, body = excluded.body",
        (case.id, *case.generation, case.phase, case.next_check_at, body),
    )


def previous_action(db: sqlite3.Connection, case: Case) -> str | None:
    row = db.execute(
        "SELECT id FROM cases WHERE (boot, pid, started_us) = (?, ?, ?) "
        "AND phase != 'observing' AND id != ? ORDER BY id LIMIT 1",
        (*case.generation, case.id),
    ).fetchone()
    return str(row[0]) if row is not None else None


def event(db: sqlite3.Connection, case: Case, at: int, name: str, value: str) -> None:
    db.execute(
        "INSERT INTO audit (id, at, event, value) VALUES (?, ?, ?, ?)", (case.id, at, name, value)
    )
    if name not in ACTIONS:
        actions = encode(ACTIONS)
        db.execute(
            """DELETE FROM audit WHERE id = ? AND event NOT IN (SELECT value FROM json_each(?))
               AND seq NOT IN (
                   SELECT seq FROM audit WHERE id = ? AND event NOT IN (SELECT value FROM json_each(?))
                   ORDER BY seq DESC LIMIT ?
               )""",
            (case.id, actions, case.id, actions, AUDIT_LIMIT),
        )


def events(db: sqlite3.Connection, finding_id: str) -> list[dict[str, object]]:
    return [
        {"at": at, "event": event_name, "value": value}
        for at, event_name, value in db.execute(
            "SELECT at, event, value FROM audit WHERE id = ? ORDER BY seq", (finding_id,)
        )
    ]


@contextmanager
def readable(history: Path) -> Iterator[sqlite3.Connection | None]:
    path = store_path(history)
    try:
        os.close(private_file(path, create=False))
    except FileNotFoundError:
        yield None
        return
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema = OFF")
        if db.execute("PRAGMA user_version").fetchone() != (SCHEMA,):
            raise ValueError("unsupported resource case store schema")
        yield db


def due(
    history: Path,
    now: int,
    *,
    limit: int = 32,
    include: Callable[[CaseCheck], bool] | None = None,
) -> tuple[CaseCheck, ...]:
    with readable(history) as db:
        if db is None:
            return ()
        checks = (
            CaseCheck(finding_id, at, status == "owner_live")
            for finding_id, at, status in db.execute(
                "SELECT id, next_check_at, json_extract(body, '$.status') "
                "FROM cases WHERE next_check_at <= ? "
                "ORDER BY json_extract(body, '$.status') = 'owner_live', next_check_at, id LIMIT ?",
                (now, limit if include is None else -1),
            )
        )
        if include is None:
            return tuple(checks)
        return tuple(islice(filter(include, checks), limit))


def tracked(history: Path, ids: tuple[str, ...]) -> frozenset[str]:
    if not ids:
        return frozenset()
    with readable(history) as db:
        if db is None:
            return frozenset()
        rows = db.execute(
            "SELECT id FROM cases WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)
        )
        return frozenset(finding_id for (finding_id,) in rows)
