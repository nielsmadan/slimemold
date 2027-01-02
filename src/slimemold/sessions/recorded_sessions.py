import os
import re
import sqlite3
import subprocess
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from slimemold.runtime.events import printable
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import (
    READ_ERRORS,
    Generation,
    LaunchKey,
    Member,
    member,
    member_files,
    native_home,
    native_session,
    positive_int,
    retried,
)
from slimemold.runtime.self_exit import Process, processes
from slimemold.sessions import attached_records, side_records
from slimemold.sessions.attached_records import AttachedRecord
from slimemold.sessions.launch_retention import SCAN_LIMIT
from slimemold.spores import (
    attempt_members,
    attempt_opencode,
    attempt_origin,
    failed_start,
    retirement_record,
)
from slimemold.spores.attempt_drop import dropped
from slimemold.spores.attempt_origin_acceptance import TABLES as ORIGIN_ACCEPTANCES
from slimemold.spores.attempt_readiness import saved_exchange
from slimemold.spores.attempt_snapshot import snapshot_query
from slimemold.spores.dispatch import NAME, checked_id, table_exists

SPORE = re.compile(r"spore-([0-9a-f]{32})")
SHUTDOWNS = "attempt_origin_shutdowns"
# Every start opens a new session. True only for one that the agent's next start would reopen.
RESUMES = False
UNSURE = (
    "running and ended_at are null for every session not seen alive, because hooklinesinker could "
    "not answer in full; try again later"
)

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
class AgentOwner:
    kind: Literal["agent", "side", "fork"]
    agent: str


@dataclass(frozen=True)
class Claim:
    harness: str
    session: str
    owner: AgentOwner | Spore
    launch: LaunchKey | None
    pins: frozenset[Generation]
    home: str | None
    ended: int | None
    whole_launch: bool
    pane_live: bool | None = False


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
    accepted = any(
        map(
            recorded,
            (
                "attempt_acceptances",
                attempt_opencode.ACCEPTANCES_TABLE,
                *ORIGIN_ACCEPTANCES.values(),
            ),
        )
    )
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
    if harness in ("codex", "opencode"):
        ready = exchange is not None and exchange.result().state == "ready"
        return native_session(joined) if ready else None
    assigned = str(UUID(attempt))
    if joined not in (None, assigned):
        raise ValueError("startup joined a different session than the one assigned")
    return assigned


def _opencode_exit(
    db: sqlite3.Connection,
    attempt: str,
    session: str | None,
    pins: Iterable[Generation],
) -> int | None:
    stored: list[tuple[str | None, int]] = []
    if table_exists(db, attempt_opencode.RETIREMENTS_TABLE):
        stored.extend(
            (named, positive_int(at))
            for named, at in db.execute(
                "SELECT session,exited_at FROM attempt_opencode_retirements "
                "WHERE attempt_id=? AND exited_at IS NOT NULL",
                (attempt,),
            )
        )
    if table_exists(db, attempt_opencode.SHUTDOWNS_TABLE) and table_exists(
        db, attempt_opencode.FINISHES_TABLE
    ):
        stored.extend(
            (None, positive_int(at))
            for (at,) in db.execute(
                "SELECT s.exited_at FROM attempt_opencode_shutdowns s "
                "JOIN attempt_opencode_finishes f ON f.receipt=s.finish_receipt "
                "WHERE f.attempt_id=? AND s.exited_at IS NOT NULL",
                (attempt,),
            )
        )
    started = max((pin.started_at for pin in pins), default=0)
    allowed = {None, session}
    if session is None:
        exchange = saved_exchange(db, attempt)
        if exchange is not None and exchange.session is not None:
            allowed.add(exchange.session)
    if any(named not in allowed or at < started for named, at in stored):
        raise ValueError("a recorded exit does not belong to this session")
    return min((at for _, at in stored), default=None)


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
        pin_set = {Generation(pin.pid, pin.started_at) for pin in launch.processes}
        if launch.terminal is not None:
            pin_set.add(launch.terminal)
        pins = frozenset(pin_set)
        session = stored_session(db, attempt, harness)
        ended = (
            _opencode_exit(db, attempt, session, pins)
            if harness == "opencode"
            else verified_exit(
                db,
                attempt,
                (retirement_record.TABLES[harness], failed_start.TABLE),
                session,
                pins,
            )
        )
        return Attempt(
            spore,
            harness,
            session,
            launch.key,
            pins,
            ended=ended,
        )
    if (native_oc := attempt_opencode.stored(db, attempt)) is not None:
        pins = frozenset(attempt_opencode.pinned_generations(native_oc))
        return Attempt(
            spore,
            "opencode",
            None,
            (f"spore-{attempt}", "opencode", attempt) if pins else None,
            pins,
            ended=_opencode_exit(db, attempt, None, pins),
        )
    if table_exists(db, failed_start.UNPINNED_TABLE):
        row = db.execute(
            "SELECT harness, processes, exited_at FROM attempt_unpinned_retirements "
            "WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
        if row is not None:
            unpinned = failed_start.unpinned_for(db, attempt)
            if row[:2] != (unpinned.key[1], failed_start.unpinned_signature(unpinned)):
                raise ValueError("a recorded exit does not belong to this failed start")
            pins = frozenset(unpinned.generations)
            ended = positive_int(row[2])
            if ended < max(pin.started_at for pin in pins):
                raise ValueError("a recorded exit precedes the recorded startup processes")
            return Attempt(spore, unpinned.key[1], None, unpinned.key, pins, ended=ended)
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
        session = item.session
        if attempt is not None:
            codex = harness == "codex"
            assigned = attempt.session if codex else str(UUID(attempt.spore.attempt))
            other_launch = attempt.launch is not None and attempt.launch != item.key
            other_session = session != assigned and not (codex and None in (session, assigned))
            other_process = attempt.launch is not None and not item.generations <= attempt.pins
            if other_launch or other_session or other_process:
                doubtful |= {
                    (name, value)
                    for name in (harness, attempt.harness)
                    for value in (session, assigned)
                    if name is not None and value is not None
                }
                what = "launch" if other_launch else "session" if other_session else "process"
                problems.append(f"{where}: its {what} is not the one recorded for the attempt")
                continue
            if assigned is None:
                continue
            session = assigned
        if session is None:
            unnamed[harness] += 1
            continue
        owner: AgentOwner | Spore = (
            attempt.spore if attempt is not None else AgentOwner("agent", agent)
        )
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


def owner_name(owner: AgentOwner | Spore) -> str:
    if isinstance(owner, Spore):
        return f"spore-{owner.attempt}"
    if owner.kind == "agent":
        return owner.agent
    label = "side session" if owner.kind == "side" else "fork"
    return f"{label} of {owner.agent}"


def _attached_label(rec: AttachedRecord) -> str:
    prefix = "side session" if rec.kind == "side" else "fork"
    return f"{prefix} {printable(rec.name)}"


def attached_claims(
    records: Iterable[AttachedRecord],
    look: Observation,
    env: Mapping[str, str],
) -> tuple[list[Claim], list[str]]:
    claims: list[Claim] = []
    problems: list[str] = []
    for rec in records:
        label = _attached_label(rec)
        sid = rec.session_id
        gen = rec.process
        pane_live: bool | None = False
        if sid is None:
            if rec.ended_at is not None or rec.pane is None:
                problems.append(f"{label}: ended without a recorded session ID")
                continue
            try:
                pane = side_records.pane_of_proof(rec.pane, env)
            except (*READ_ERRORS, subprocess.SubprocessError) as exc:
                problems.append(f"{label}: {printable(exc)}")
                continue
            if pane is None or pane.dead:
                problems.append(f"{label}: ended without a recorded session ID")
                continue
            if look.table is None or not look.complete:
                problems.append(f"{label}: its session ID could not be proved")
                continue
            sid, proved_gen = side_records.prove_session_id(
                rec.harness, rec.pane, pane, look.reported, look.table, pinned=rec.process
            )
            if sid is None:
                problems.append(f"{label}: its session ID could not be proved while running")
                continue
            gen = proved_gen or gen
            pane_live = True
        elif rec.ended_at is None and gen is None and rec.pane is not None:
            try:
                pane = side_records.pane_of_proof(rec.pane, env)
            except (*READ_ERRORS, subprocess.SubprocessError) as exc:
                problems.append(f"{label}: {printable(exc)}")
                pane_live = None
            else:
                pane_live = pane is not None and not pane.dead
        pins = frozenset({gen}) if gen is not None else frozenset()
        claims.append(
            Claim(
                rec.harness,
                sid,
                AgentOwner(rec.kind, rec.agent),
                (f"attached-{rec.kind}", rec.harness, rec.record_id),
                pins,
                rec.home,
                rec.ended_at,
                whole_launch=True,
                pane_live=pane_live,
            )
        )
    return claims, problems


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
        if running is not True and any(claim.pane_live is True for claim in held):
            running = True
        elif running is False and any(claim.pane_live is None for claim in held):
            running = None
        found.append(
            {
                "harness": harness,
                "session_id": session,
                "home": next(iter(homes), None),
                "agent": owner.agent if isinstance(owner, AgentOwner) else None,
                "spore": asdict(owner) if isinstance(owner, Spore) else None,
                "kind": owner.kind if isinstance(owner, AgentOwner) else "spore",
                "running": running,
                "ended_at": ended_at if running is False else None,
                "resume": RESUMES,
            }
        )
    return found, problems


def reported_process(record: Mapping[str, object]) -> Generation | None:
    return side_records.reported_generation(record)


def codex_processes(table: Mapping[int, Process]) -> set[Generation]:
    return side_records.codex_processes(table)


def stray_codex(
    table: Mapping[int, Process], reported: Reported, recorded: Collection[Generation]
) -> int:
    return side_records.stray_codex(table, reported, recorded)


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


def document(
    clock: Path, reporter: Reporter, *, env: Mapping[str, str] | None = None
) -> dict[str, object]:
    # An attempt is stored before its launch record, so records are read first.
    # Snapshot legacy dirs before attached-sessions so concurrent starts stay covered.
    side_files, side_dir_errors = side_records.list_side_files(clock)
    fork_files, fork_dir_errors = side_records.list_fork_files(clock)
    members, damaged = launched(clock / "launches")
    attempts, unread = dispatched(clock)
    attached, attached_damaged = attached_records.list_records(
        attached_records.attached_directory(clock)
    )
    covered_ids = {item.record_id for item in attached}
    covered_marks = {item.pane.mark for item in attached if item.pane is not None}
    older_forks_pairs, fork_problems = side_records.legacy_forks(
        clock, covered_ids, files=fork_files, env=env
    )
    older_forks = [rec for rec, _ in older_forks_pairs]
    recorded = {pin for item in members if item.key[1] == "codex" for pin in item.generations}
    recorded |= {pin for item in attempts if item.harness == "codex" for pin in item.pins}
    recorded |= {
        item.process for item in attached if item.harness == "codex" and item.process is not None
    }
    look, unseen = observe(reporter, recorded)
    runtime_env = os.environ if env is None else env
    older_sides, side_problems = side_records.legacy_sides(
        clock,
        covered_marks,
        runtime_env,
        look.table,
        look.reported,
        complete=look.complete,
        files=side_files,
    )
    from_launches, doubtful, unnamed = launch_claims(members, attempts)
    known = {claim.owner for claim in from_launches if isinstance(claim.owner, Spore)}
    from_attempts, unverified = attempt_claims(attempts, known)
    from_attached, attached_unproved = attached_claims(
        (*attached, *older_forks, *older_sides), look, runtime_env
    )
    claims = [
        claim
        for claim in (*from_launches, *from_attempts, *from_attached)
        if (claim.harness, claim.session) not in doubtful
    ]
    sessions, conflicts = rows(claims, look)
    return {
        "schema_version": 1,
        "sessions": sessions,
        "problems": [
            *damaged,
            *unread,
            *attached_damaged,
            *fork_dir_errors,
            *fork_problems,
            *side_dir_errors,
            *side_problems,
            *unnamed,
            *unverified,
            *attached_unproved,
            *conflicts,
            *unaccounted(look.strays, sessions),
            *unseen,
        ],
    }
