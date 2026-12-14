import sqlite3
from collections.abc import Sequence

from slimemold.queries import MAX_LIMIT, Document, QueryError, action, records, slot_target, string
from slimemold.store import SELECT, Record


def describe(rows: Sequence[Record]) -> Document:
    first = rows[0].entry
    target = slot_target(first.trigger_id)
    kind = "schedule" if target else None
    if (
        first.trigger_id
        and first.trigger_id.startswith("nudge:")
        and first.body.get("event") == "nudge"
        and first.body.get("status") == "sent"
    ):
        kind = "idle"
    return {
        "id": first.trigger_id,
        "at": first.at,
        "kind": kind,
        "source": "clock" if kind else None,
        "target": target or action(rows[-1])["target"],
        "actions": [f"event:{row.seq}" for row in rows],
    }


def observations(
    db: sqlite3.Connection, triggers: Sequence[str], warnings: list[str]
) -> list[Record]:
    marks = ", ".join("?" for _ in triggers)
    cursor = db.execute(
        SELECT + f" WHERE trigger_id IN ({marks}) ORDER BY at, seq", tuple(triggers)
    )
    return list(records(cursor, warnings))


def trace(
    db: sqlite3.Connection, trigger: str, also: Sequence[str] = ()
) -> tuple[Document, list[Record]]:
    warnings: list[str] = []
    observed = observations(db, (trigger, *also), warnings)
    if not observed:
        if warnings:
            raise QueryError(
                "trigger_unreadable", f"No readable observations for {trigger}: {warnings[0]}"
            )
        raise QueryError("trigger_not_found", f"No observations for trigger {trigger}")
    return {
        "warnings": warnings,
        "trigger": {**describe(observed), "id": trigger},
        "actions": [action(row) for row in observed],
    }, observed


def status(db: sqlite3.Connection, limit: int) -> Document:
    if not 1 <= limit <= MAX_LIMIT:
        raise QueryError("invalid_limit", f"limit must be between 1 and {MAX_LIMIT}")
    warnings: list[str] = []
    groups: list[Document] = []
    latest: dict[str, Document] = {}
    seen: set[str] = set()
    cursor = db.execute(
        SELECT + " WHERE trigger_id IS NOT NULL OR kind = 'event' ORDER BY at DESC, seq DESC"
    )
    for record in records(cursor, warnings):
        key = record.entry.trigger_id
        target = string(record.entry.body, "target") or slot_target(key)
        if target and target not in latest:
            latest[target] = {
                "agent": target,
                "phase": None,
                "session_id": None,
                "last_trigger_id": key,
                "last_action_at": record.entry.at,
            }
        elif target and latest[target]["last_trigger_id"] is None and key:
            latest[target]["last_trigger_id"] = key
        if key and key not in seen and len(groups) < limit:
            seen.add(key)
            groups.append(describe(observations(db, (key,), [])))
    if latest:
        warnings.append("Live session inventory unavailable from a read-only Bellhop interface")
    return {
        "agents": [latest[name] for name in sorted(latest)],
        "triggers": groups,
        "warnings": warnings,
    }
