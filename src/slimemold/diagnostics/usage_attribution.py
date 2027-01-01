import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from slimemold.runtime import child_runs
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.layout import load_agents, valid_name
from slimemold.runtime.leftover_sessions import (
    READ_ERRORS,
    LaunchKey,
    Member,
    native_session,
    retried,
)
from slimemold.sessions import attached_records, recorded_sessions
from slimemold.spores import attempt_members, attempt_origin
from slimemold.spores.attempt_readiness import saved_exchange
from slimemold.spores.attempt_snapshot import snapshot_query
from slimemold.spores.dispatch import NAME as DISPATCH_NAME
from slimemold.spores.dispatch import checked_id, table_exists


@dataclass(frozen=True)
class Attribution:
    agent: str | None
    project: str | None


@dataclass(frozen=True)
class AttributionTable:
    by_session: Mapping[tuple[str, str], Attribution]
    incomplete: bool = False

    def lookup(
        self,
        harness: str,
        session_id: str,
        root_session_id: str | None = None,
        parent_session_id: str | None = None,
    ) -> Attribution:
        for candidate in (session_id, root_session_id, parent_session_id):
            if candidate is not None and (match := self.by_session.get((harness, candidate))):
                return match
        return Attribution(None, None)


@dataclass(frozen=True)
class _DispatchRecord:
    attempt: str
    lead: str
    project: str
    harness: str | None
    session: str | None
    launch: LaunchKey | None


def _attempt_session(db: sqlite3.Connection, attempt: str, harness: str) -> str | None:
    exchange = saved_exchange(db, attempt)
    joined = exchange.session if exchange is not None else None
    if harness in ("codex", "opencode"):
        ready = exchange is not None and exchange.result().state == "ready"
        return native_session(joined) if ready else None
    assigned = str(UUID(attempt))
    if joined not in (None, assigned):
        raise ValueError("startup joined a different session than the one assigned")
    return assigned


def _read_dispatch_record(
    db: sqlite3.Connection, attempt: str, lead: str, project: str, *, pinned: bool
) -> _DispatchRecord:
    origin = attempt_origin.stored(db, attempt)
    if origin is not None:
        if origin.key != (f"spore-{attempt}", "antigravity", attempt):
            raise ValueError("invalid original-session identity")
        return _DispatchRecord(
            attempt, lead, project, origin.key[1], native_session(origin.session), origin.key
        )
    launch = attempt_members.stored(db, attempt) if pinned else None
    if launch is not None:
        harness = launch.key[1]
        return _DispatchRecord(
            attempt,
            lead,
            project,
            harness,
            _attempt_session(db, attempt, harness),
            launch.key,
        )
    started = (
        db.execute("SELECT harness FROM attempt_starts WHERE attempt_id=?", (attempt,)).fetchone()
        if table_exists(db, "attempt_starts")
        else None
    )
    if started is not None and isinstance(started[0], str):
        harness = started[0]
        session = (
            _attempt_session(db, attempt, harness) if harness in ("claude", "pi", "codex") else None
        )
        return _DispatchRecord(attempt, lead, project, harness, session, None)
    return _DispatchRecord(attempt, lead, project, None, None, None)


def _read_dispatch(db: sqlite3.Connection | None) -> tuple[list[_DispatchRecord], bool]:
    if db is None:
        return [], False
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported dispatch schema")
    if not table_exists(db, "attempts"):
        return [], False
    pinned = attempt_members.has_ownership_tables(db)
    found: list[_DispatchRecord] = []
    incomplete = False
    rows = db.execute(
        "SELECT a.attempt_id, r.lead, r.project FROM attempts a "
        "LEFT JOIN requests r USING(receipt) ORDER BY a.attempt_id"
    ).fetchall()
    for attempt, lead, project in rows:
        try:
            checked_id(attempt, "attempt ID")
            if (
                lead is None
                or project is None
                or not valid_name(lead)
                or recorded_sessions.SPORE.fullmatch(lead) is not None
                or not valid_name(project)
            ):
                raise ValueError("invalid request owner or project")
            found.append(_read_dispatch_record(db, attempt, lead, project, pinned=pinned))
        except (TypeError, ValueError):
            incomplete = True
    return found, incomplete


def _load_dispatches(clock_dir: Path) -> tuple[list[_DispatchRecord], bool]:
    try:
        return retried(lambda: snapshot_query(clock_dir / DISPATCH_NAME, _read_dispatch)[1])
    except (*READ_ERRORS, sqlite3.Error):
        return [], True


def _apply_spore_member(
    member: Member,
    record: _DispatchRecord | None,
    claims: dict[tuple[str, str], set[Attribution]],
    doubtful: set[tuple[str, str]],
) -> bool:
    _, harness, _ = member.key
    if record is None:
        if member.session is not None:
            doubtful.add((harness, member.session))
        return True
    uses_native = harness in ("codex", "antigravity", "opencode")
    assigned = record.session if uses_native else str(UUID(record.attempt))
    other_launch = (record.launch is not None and record.launch != member.key) or (
        record.harness is not None and record.harness != harness
    )
    other_session = member.session != assigned and not (
        uses_native and None in (member.session, assigned)
    )
    if other_launch or other_session:
        for name in (harness, record.harness):
            for value in (member.session, assigned, record.session):
                if name is not None and value is not None:
                    doubtful.add((name, value))
        return True
    session = assigned or member.session
    if session is not None:
        claims[harness, session].add(Attribution(record.lead, record.project))
    return False


def _owner(agent: str, by_attempt: Mapping[str, _DispatchRecord]) -> Attribution | None:
    match = recorded_sessions.SPORE.fullmatch(agent)
    if match is None:
        return Attribution(agent, None) if valid_name(agent) else None
    record = by_attempt.get(match[1])
    return Attribution(record.lead, record.project) if record is not None else None


def load_attribution(clock_dir: Path) -> AttributionTable:
    members, launch_problems = recorded_sessions.launched(clock_dir / "launches")
    dispatches, dispatch_incomplete = _load_dispatches(clock_dir)
    incomplete = bool(launch_problems) or dispatch_incomplete
    by_attempt = {item.attempt: item for item in dispatches}

    claims: dict[tuple[str, str], set[Attribution]] = defaultdict(set)
    doubtful: set[tuple[str, str]] = set()

    for item in dispatches:
        if item.harness is not None and item.session is not None:
            claims[item.harness, item.session].add(Attribution(item.lead, item.project))

    for member in members:
        if member.kind is Kind.CODEX_TERMINAL:
            continue
        agent, harness, _ = member.key
        match = recorded_sessions.SPORE.fullmatch(agent)
        if match is not None:
            incomplete = (
                _apply_spore_member(member, by_attempt.get(match[1]), claims, doubtful)
                or incomplete
            )
        elif member.session is not None and valid_name(agent):
            claims[harness, member.session].add(Attribution(agent, None))

    logs, logs_damaged = child_runs.read_logs(clock_dir)
    incomplete = incomplete or logs_damaged
    attached, attached_problems = attached_records.list_records(
        attached_records.attached_directory(clock_dir)
    )
    incomplete = incomplete or bool(attached_problems)
    owned = [(agent, sessions) for (agent, _), sessions in logs.items()] + [
        (record.agent, frozenset({(record.harness, record.session_id)}))
        for record in attached
        if record.session_id is not None
    ]
    for agent, sessions in owned:
        owner = _owner(agent, by_attempt)
        if owner is None:
            doubtful |= sessions
            incomplete = True
            continue
        for session in sessions:
            claims[session].add(owner)

    by_session = dict.fromkeys(doubtful, Attribution(None, None))
    by_session.update(
        {
            key: next(iter(values)) if len(values) == 1 else Attribution(None, None)
            for key, values in claims.items()
            if key not in doubtful
        }
    )
    return AttributionTable(by_session, incomplete=incomplete)


MAX_GROUP_LEN = 64


def usable_group(label: str) -> bool:
    return (
        bool(label)
        and len(label) <= MAX_GROUP_LEN
        and label.isprintable()
        and label == label.strip()
        and label.lower() != "spore"
        and recorded_sessions.SPORE.fullmatch(label.lower()) is None
    )


def load_agent_groups(agents_dir: Path) -> dict[str, str]:
    return {
        agent.name: agent.group
        for agent in load_agents(agents_dir, ignore_errors=True)
        if agent.group is not None
        and recorded_sessions.SPORE.fullmatch(agent.name) is None
        and usable_group(agent.group)
    }
