import os
import re
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from slimemold import attempt_members, attempt_origin, failed_start, retirement_record
from slimemold.attempt_drop import dropped
from slimemold.attempt_origin_acceptance import TABLES as ORIGIN_ACCEPTANCES
from slimemold.attempt_readiness import saved_exchange
from slimemold.attempt_snapshot import snapshot_query
from slimemold.dispatch import NAME, checked_id, table_exists
from slimemold.events import printable
from slimemold.launch_records import Kind
from slimemold.launch_retention import SCAN_LIMIT
from slimemold.layout import valid_name
from slimemold.leftover_sessions import (
    Generation,
    LaunchKey,
    Member,
    member,
    member_files,
    native_home,
    native_session,
    positive_int,
)
from slimemold.self_exit import Process, processes

SPORE = re.compile(r"spore-([0-9a-f]{32})")
SHUTDOWNS = "attempt_origin_shutdowns"
# Every start opens a new session. True only for one that the agent's next start would reopen.
RESUMES = False
READ_TRIES = 3
READ_WAIT = 0.2
UNSURE = (
    "running and ended_at are null for every session not seen alive, because hooklinesinker could "
    "not answer in full; try again later"
)
READ_ERRORS = (OSError, TypeError, ValueError, RecursionError)

type Key = tuple[str, str]
type Outcome = Literal["open", "accepted", "dropped"]
type Reported = Mapping[Key, Sequence[Mapping[str, object]]]
type Reporter = Callable[[], tuple[Reported, list[str], bool]]


@dataclass(frozen=True)
class Spore:
    attempt: str
    project: str
    task: str
    outcome: Outcome


@dataclass(frozen=True)
class Claim:
    harness: str
    session: str
    owner: str | Spore
    launch: LaunchKey | None
    pins: frozenset[Generation]
    home: str | None
    ended: int | None
    whole_launch: bool


@dataclass(frozen=True)
class Attempt:
    spore: Spore
    harness: str | None = None
    session: str | None = None
    launch: LaunchKey | None = None
    pins: frozenset[Generation] = frozenset()
    home: str | None = None
    ended: int | None = None


@dataclass(frozen=True)
class Observation:
    table: Mapping[int, Process] | None
    reported: Reported
    complete: bool
    strays: int = 0

    def running(self, key: Key, pins: Iterable[Generation]) -> bool | None:
        if self.table is not None and any(pin.live(self.table) for pin in pins):
            return True
        if any(record.get("running") is not False for record in self.reported.get(key, ())):
            return True
        if self.table is None or not self.complete or (key[0] == "codex" and self.strays):
            return None
        return False


def outcome(db: sqlite3.Connection, attempt: str) -> Outcome:
    def recorded(table: str) -> bool:
        return (
            table_exists(db, table)
            and db.execute(
                f"SELECT 1 FROM {table} WHERE attempt_id=?",  # noqa: S608
                (attempt,),
            ).fetchone()
            is not None
        )

    if dropped(db, attempt):
        return "dropped"
    accepted = any(map(recorded, ("attempt_acceptances", *ORIGIN_ACCEPTANCES.values())))
    return "accepted" if accepted else "open"


def verified_exit(
    db: sqlite3.Connection,
    attempt: str,
    tables: Iterable[str],
    session: str | None,
    pins: Iterable[Generation],
) -> int | None:
    stored = [
        (named, positive_int(at))
        for table in tables
        if table_exists(db, table)
        for named, at in db.execute(
            f"SELECT {'NULL' if table == SHUTDOWNS else 'session'},exited_at FROM {table} "  # noqa: S608
            "WHERE attempt_id=? AND exited_at IS NOT NULL",
            (attempt,),
        )
    ]
    started = max((pin.started_at for pin in pins), default=0)
    if any(named not in (None, session) or at < started for named, at in stored):
        raise ValueError("a recorded exit does not belong to this session")
    return min((at for _, at in stored), default=None)


def stored_session(db: sqlite3.Connection, attempt: str, harness: str) -> str | None:
    exchange = saved_exchange(db, attempt)
    joined = exchange.session if exchange is not None else None
    if harness == "codex":
        ready = exchange is not None and exchange.result().state == "ready"
        return native_session(joined) if ready else None
    assigned = str(UUID(attempt))
    if joined not in (None, assigned):
        raise ValueError("startup joined a different session than the one assigned")
    return assigned


def read_attempt(db: sqlite3.Connection, spore: Spore, *, pinned: bool) -> Attempt:
    attempt = spore.attempt
    origin = attempt_origin.stored(db, attempt)
    if origin is not None:
        if origin.key != (f"spore-{attempt}", "antigravity", attempt):
            raise ValueError("invalid original-session identity")
        home = attempt_origin.managed_home(db, attempt)
        session = native_session(origin.session)
        pins = frozenset({origin.process} if origin.process is not None else ())
        return Attempt(
            spore,
            origin.key[1],
            session,
            origin.key,
            pins,
            native_home(str(home)) if home is not None else None,
            verified_exit(db, attempt, (retirement_record.ORIGIN_TABLE, SHUTDOWNS), session, pins),
        )
    launch = attempt_members.stored(db, attempt) if pinned else None
    if launch is not None:
        harness = launch.key[1]
        pins = frozenset(Generation(pin.pid, pin.started_at) for pin in launch.processes)
        session = stored_session(db, attempt, harness)
        exits = (retirement_record.TABLES[harness], failed_start.TABLE)
        return Attempt(
            spore,
            harness,
            session,
            launch.key,
            pins,
            ended=verified_exit(db, attempt, exits, session, pins),
        )
    started = (
        db.execute("SELECT harness FROM attempt_starts WHERE attempt_id=?", (attempt,)).fetchone()
        if table_exists(db, "attempt_starts")
        else None
    )
    return Attempt(spore, started[0] if started is not None else None)


def read_attempts(db: sqlite3.Connection | None) -> tuple[list[Attempt], list[str]]:
    if db is None:
        return [], []
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported dispatch schema")
    if not table_exists(db, "attempts"):
        return [], []
    pinned = attempt_members.has_ownership_tables(db)
    found: list[Attempt] = []
    problems: list[str] = []
    for attempt, project, task in db.execute(
        "SELECT a.attempt_id,r.project,r.task FROM attempts a LEFT JOIN requests r USING(receipt) "
        "ORDER BY a.attempt_id"
    ).fetchall():
        try:
            checked_id(attempt, "attempt ID")
            if project is None or not valid_name(project) or not valid_name(task):
                raise ValueError("no valid request for this attempt")
            spore = Spore(attempt, project, task, outcome(db, attempt))
            found.append(read_attempt(db, spore, pinned=pinned))
        except (TypeError, ValueError) as exc:
            problems.append(f"dispatch attempt {printable(attempt)}: {printable(exc)}")
    return found, problems


def retried[T](read: Callable[[], T]) -> T:
    for _ in range(READ_TRIES - 1):
        with suppress(*READ_ERRORS, sqlite3.Error):
            return read()
        time.sleep(READ_WAIT)
    return read()


def dispatched(directory: Path) -> tuple[list[Attempt], list[str]]:
    try:
        return retried(lambda: snapshot_query(directory / NAME, read_attempts)[1])
    except (*READ_ERRORS, sqlite3.Error) as exc:
        return [], [f"dispatch store unavailable: {printable(exc)}"]


def launched(directory: Path) -> tuple[list[Member], list[str]]:
    if not os.path.lexists(directory):
        return [], []
    try:
        files = retried(lambda: member_files(directory, limit=SCAN_LIMIT))
    except (OSError, ValueError) as exc:
        return [], [f"launch records unavailable: {printable(exc)}"]
    found: list[Member] = []
    problems: list[str] = []
    for path in sorted(files):
        try:
            found.append(member(path))
        except READ_ERRORS as exc:
            problems.append(f"launch record {printable(path.name)}: {printable(exc)}")
    return found, problems


def launch_claims(
    members: Sequence[Member], attempts: Sequence[Attempt]
) -> tuple[list[Claim], set[Key], list[str]]:
    pins: dict[LaunchKey, frozenset[Generation]] = defaultdict(frozenset)
    for item in members:
        pins[item.key] |= item.generations
    by_id = {item.spore.attempt: item for item in attempts}
    claims: list[Claim] = []
    doubtful: set[Key] = set()
    problems: list[str] = []
    unnamed: Counter[str] = Counter()
    for item in members:
        if item.kind is Kind.CODEX_TERMINAL:
            continue
        agent, harness, launch_id = item.key
        handle = SPORE.fullmatch(agent)
        attempt = by_id.get(handle[1]) if handle else None
        where = f"launch record {agent}.{launch_id}"
        if attempt is None and handle is not None:
            problems.append(f"{where}: its dispatch attempt could not be read")
            continue
        item_sessions = item.sessions or ((item.session,) if item.session is not None else ())
        if attempt is not None:
            codex = harness == "codex"
            assigned = attempt.session if codex else str(UUID(attempt.spore.attempt))
            other_launch = attempt.launch is not None and attempt.launch != item.key
            other_session = item.session != assigned and not (
                codex and None in (item.session, assigned)
            )
            other_process = attempt.launch is not None and not item.generations <= attempt.pins
            if other_launch or other_session or other_process:
                doubtful |= {
                    (name, value)
                    for name in (harness, attempt.harness)
                    for value in (item.session, assigned)
                    if name is not None and value is not None
                }
                what = "launch" if other_launch else "session" if other_session else "process"
                problems.append(f"{where}: its {what} is not the one recorded for the attempt")
                continue
            if assigned is None:
                continue
            item_sessions = (assigned,)
        if not item_sessions:
            unnamed[harness] += 1
            continue
        owner = attempt.spore if attempt is not None else agent
        for session in item_sessions:
            claims.append(
                Claim(
                    harness,
                    session,
                    owner,
                    item.key,
                    pins[item.key],
                    item.home,
                    item.ended_at,
                    whole_launch=False,
                )
            )
    return claims, doubtful, [*problems, *missing(unnamed, "permanent agents")]


def missing(counts: Mapping[str, int], whose: str) -> list[str]:
    return [
        f"no session ID was recorded for {count} {harness} "
        f"{'launch' if count == 1 else 'launches'} of {whose}"
        for harness, count in sorted(counts.items())
    ]


def attempt_claims(
    attempts: Iterable[Attempt], known: Collection[Spore]
) -> tuple[list[Claim], list[str]]:
    listed = list(attempts)
    claims = [
        Claim(
            item.harness,
            item.session,
            item.spore,
            item.launch,
            item.pins,
            item.home,
            item.ended,
            whole_launch=True,
        )
        for item in listed
        if item.harness is not None and item.session is not None
    ]
    unnamed = Counter(
        item.harness
        for item in listed
        if item.harness is not None and item.session is None and item.spore not in known
    )
    return claims, missing(unnamed, "spores")


def launch_end(held: Sequence[Claim]) -> int | None:
    exits = [item.ended for item in held if item.whole_launch and item.ended is not None]
    members = [item.ended for item in held if not item.whole_launch]
    ends = [ended for ended in members if ended is not None]
    every_member = [max(ends)] if ends and len(ends) == len(members) else []
    return min([*exits, *every_member], default=None)


def recorded_end(held: Iterable[Claim]) -> str | None:
    by_launch: dict[LaunchKey | None, list[Claim]] = defaultdict(list)
    for claim in held:
        by_launch[claim.launch].append(claim)
    last = 0
    for claims in by_launch.values():
        ended = launch_end(claims)
        if ended is None:
            return None
        last = max(last, ended)
    return datetime.fromtimestamp(last, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def owner_name(owner: str | Spore) -> str:
    return owner if isinstance(owner, str) else f"spore-{owner.attempt}"


def unaccounted(strays: int, listed: Iterable[Mapping[str, object]]) -> list[str]:
    if not strays or all(row["harness"] != "codex" or row["running"] for row in listed):
        return []
    problem = (
        "running and ended_at are null for every Codex session not seen alive, because neither "
        f"Slime Mold's records nor hooklinesinker account for {strays} live Codex "
        f"{'process' if strays == 1 else 'processes'}"
    )
    return [problem]


def rows(claims: Iterable[Claim], look: Observation) -> tuple[list[dict[str, object]], list[str]]:
    grouped: dict[Key, list[Claim]] = defaultdict(list)
    for claim in claims:
        grouped[claim.harness, claim.session].append(claim)
    found: list[dict[str, object]] = []
    problems: list[str] = []
    for key, held in sorted(grouped.items()):
        harness, session = key
        owners = {claim.owner for claim in held}
        homes = {claim.home for claim in held if claim.home is not None}
        if len(owners) != 1:
            names = ", ".join(sorted(map(owner_name, owners)))
            problems.append(
                f"{harness} session {session}: recorded for more than one owner: {names}"
            )
            continue
        if len(homes) > 1:
            problems.append(
                f"{harness} session {session}: recorded with more than one harness home"
            )
            continue
        [owner] = owners
        try:
            ended_at = recorded_end(held)
        except (OSError, OverflowError, ValueError):
            problems.append(f"{harness} session {session}: its recorded end is not a time")
            continue
        running = look.running(key, {pin for claim in held for pin in claim.pins})
        found.append(
            {
                "harness": harness,
                "session_id": session,
                "home": next(iter(homes), None),
                "agent": owner if isinstance(owner, str) else None,
                "spore": asdict(owner) if isinstance(owner, Spore) else None,
                "running": running,
                "ended_at": ended_at if running is False else None,
                "resume": RESUMES,
            }
        )
    return found, problems


def reported_process(record: Mapping[str, object]) -> Generation | None:
    process = record.get("process")
    if not isinstance(process, dict):
        return None
    try:
        started = datetime.fromisoformat(process["startedAt"])
        return Generation(positive_int(process["pid"]), int(started.timestamp()))
    except (KeyError, OverflowError, TypeError, ValueError):
        return None


def codex_processes(table: Mapping[int, Process]) -> set[Generation]:
    named = {
        pid: Path(item.executable).name
        for pid, item in table.items()
        if Path(item.executable).name.startswith("codex")
    }
    return {
        Generation(pid, int(table[pid].start.timestamp()))
        for pid, name in named.items()
        if name == "codex" or table[pid].parent not in named
    }


# hooklinesinker drops the record of an idle Codex app-server session after a day, without a problem.
def stray_codex(
    table: Mapping[int, Process], reported: Reported, recorded: Collection[Generation]
) -> int:
    listed = {
        reported_process(record)
        for (harness, _), records in reported.items()
        if harness == "codex"
        for record in records
    }
    return len(codex_processes(table) - listed - set(recorded))


def observe(reporter: Reporter, recorded: Collection[Generation]) -> tuple[Observation, list[str]]:
    table: Mapping[int, Process] | None = None
    unseen: list[str] = []
    try:
        table = processes()
        if os.getpid() not in table:
            raise ValueError("incomplete process snapshot")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        table = None
        unseen = [f"processes unavailable: {exc}"]
    # Only the reporter can see a session resumed elsewhere, so it is asked last.
    reported, problems, usable = reporter()
    complete = usable and not problems
    unsure = [] if complete else [UNSURE]
    strays = stray_codex(table, reported, recorded) if table is not None else 0
    return Observation(table, reported, complete, strays), [*unsure, *problems, *unseen]


def document(clock: Path, reporter: Reporter) -> dict[str, object]:
    # An attempt is stored before its launch record, so records are read first.
    members, damaged = launched(clock / "launches")
    attempts, unread = dispatched(clock)
    recorded = {pin for item in members if item.key[1] == "codex" for pin in item.generations}
    recorded |= {pin for item in attempts if item.harness == "codex" for pin in item.pins}
    look, unseen = observe(reporter, recorded)
    from_launches, doubtful, unnamed = launch_claims(members, attempts)
    known = {claim.owner for claim in from_launches if isinstance(claim.owner, Spore)}
    from_attempts, unverified = attempt_claims(attempts, known)
    claims = [
        claim
        for claim in (*from_launches, *from_attempts)
        if (claim.harness, claim.session) not in doubtful
    ]
    sessions, conflicts = rows(claims, look)
    return {
        "schema_version": 1,
        "sessions": sessions,
        "problems": [
            *damaged,
            *unread,
            *unnamed,
            *unverified,
            *conflicts,
            *unaccounted(look.strays, sessions),
            *unseen,
        ],
    }
