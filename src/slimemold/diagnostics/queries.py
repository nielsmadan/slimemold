import re
import sqlite3
import stat
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from slimemold.diagnostics.selfcheck import MAGIC, WAL
from slimemold.providers.provider_record import HELD, UNREADABLE
from slimemold.runtime.store import SCHEMA, SELECT, Record, decode

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_INTEGER = 2**63 - 1
WARNING_LIMIT = 20

type Document = dict[str, Any]


class MissingHistory(FileNotFoundError):
    pass


class QueryError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def text_column(raw: bytes) -> str | bytes:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


@contextmanager
def history(path: Path) -> Iterator[sqlite3.Connection]:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as exc:
        for parent in path.parents:
            try:
                mode = parent.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode):
                parent.stat()
        raise MissingHistory(*exc.args) from exc
    if not stat.S_ISREG(mode):
        raise ValueError("history is not a regular file")
    with path.open("rb") as stream:
        header = stream.read(20)
    if not header.startswith(MAGIC) or WAL in header[18:20]:
        raise ValueError("history is not a rollback-journal SQLite database")
    with closing(
        sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=0.25)
    ) as db:
        db.text_factory = text_column
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA:
            raise ValueError(f"unsupported history schema {version}")
        yield db


def records(cursor: sqlite3.Cursor, warnings: list[str]) -> Iterator[Record]:
    for row in cursor:
        try:
            yield Record(row[0], decode(row))
        except ValueError as exc:
            if len(warnings) < WARNING_LIMIT:
                warnings.append(f"history row {row[0]}: {exc}")
            elif len(warnings) == WARNING_LIMIT:
                warnings.append("Additional unreadable history rows")


def slot_target(trigger: str | None) -> str | None:
    match = re.fullmatch(r"slot:([a-z0-9][a-z0-9_-]{0,63})__[0-9]{8}-[0-9]{4}", trigger or "")
    return match[1] if match else None


def string(body: Mapping[str, object], key: str) -> str | None:
    value = body.get(key)
    return value if isinstance(value, str) else None


def outcome(record: Record) -> tuple[str, str]:
    entry = record.entry
    body = entry.body
    if entry.kind == "run-start":
        return "started", "pending"
    if entry.kind == "run-finish":
        return ("finished", "ok") if body["exit"] == 0 else ("failed", "error")
    raw = string(body, "status") or string(body, "phase")
    if raw is None:
        errors = body.get("errors")
        if "error" in body or (type(errors) is int and errors > 0):
            return "error", "error"
        return ("finished", "ok") if errors == 0 else ("observed", "pending")
    return raw, outcome_class(raw)


FAILURES = ("error", "overdue", "ring-failed", "refused", "failed", "forced", "missed")
RESTART_OK = ("restarted", "started", "already-restarted")
RESTART_FAILED = ("not-restarted", "not-back")
RESTART_SKIPPED = ("not-reached", "not-running", "left-out")


def outcome_class(raw: str) -> str:
    errors = (
        "worker-ledger-unread",
        "worker-ledger-unwritten",
        "worker-idle-error",
        "worker-silent-error",
        "worker-silent-unread",
        "worker-wake-failed",
        "worker-wake-no-effect",
        "stale-nudge-error",
        "stalled-task-error",
        "ready-task-error",
        UNREADABLE,
        "timed-out",
    )
    if raw in (*FAILURES, *RESTART_FAILED, *errors):
        return "error"
    skipped = (
        "paused",
        "busy",
        "busy-lock",
        "disabled",
        "restart-window",
        "attached",
        "skipped",
        HELD,
    )
    if raw in (*skipped, *RESTART_SKIPPED, "preview", "ignored", "interrupted", "retained"):
        return "skipped"
    fine = (
        "sent",
        "worker-wake",
        "fired",
        "ended",
        "back",
        "worker-to-lead",
        "running",
        "found-running",
        "succeeded",
        "removed",
    )
    if raw in (*fine, *RESTART_OK):
        return "ok"
    return "pending"


def action(record: Record) -> Document:
    entry = record.entry
    body = entry.body
    raw, category = outcome(record)
    result: Document = {
        "id": f"event:{record.seq}",
        "at": entry.at,
        "run_id": entry.run_id,
        "trigger_id": entry.trigger_id,
        "action": string(body, "action") or string(body, "event") or entry.kind,
        "target": string(body, "target") or slot_target(entry.trigger_id),
        "outcome": raw,
        "outcome_class": category,
        "detail": string(body, "reason") or string(body, "error"),
    }
    if entry.kind == "run-start":
        result["job"] = string(body, "job")
    elif entry.kind == "run-finish":
        result["exit"] = body["exit"]
        if "duration_ms" in body:
            result["duration_ms"] = body["duration_ms"]
    elif "decision" in body:
        result["decision"] = string(body, "decision")
    for field in ("message", "session_id", "cause", "found_cause"):
        if (reference := string(body, field)) is not None:
            result[field] = reference
    if body.get("event") == "poll":
        result.update(poll_subject(body))
    if body.get("event") == "pace-move":
        result.update(
            {
                key: body.get(key)
                for key in ("night", "decided", "room_after_next_day", "out", "changes")
            }
        )
    if body.get("event") == "provider-request" and isinstance(who := body.get("asked_by"), dict):
        result.update(
            {
                "provider": body.get("provider"),
                "until": body.get("until"),
                "by": who.get("agent") or who.get("user"),
            }
        )
    if body.get("event") == "restart-request" and isinstance(who := body.get("asked_by"), dict):
        result.update(
            {
                "by": who.get("agent") or who.get("user"),
                "ending": body.get("ending"),
            }
        )
    return result


def poll_subject(body: Mapping[str, object]) -> Document:
    repo, number, finding = string(body, "repo"), body.get("number"), string(body, "kind")
    return {
        **({} if repo is None else {"repo": repo}),
        **{k: v for k in ("task", "attempt") if (v := string(body, k)) is not None},
        **({"number": number} if type(number) is int else {}),
        **({} if finding is None else {"finding": finding}),
        **({} if (worker := string(body, "worker")) is None else {"worker": worker}),
        **({"runs": runs} if type(runs := body.get("runs")) is int else {}),
    }


def log(path: Path, limit: int, since: int | None, before: str | None) -> Document:
    try:
        with history(path) as db:
            return log_page(db, limit, since, before)
    except MissingHistory:
        return log_page(None, limit, since, before)


def log_page(
    db: sqlite3.Connection | None, limit: int, since: int | None, before: str | None
) -> Document:
    if not 1 <= limit <= MAX_LIMIT:
        raise QueryError("invalid_limit", f"limit must be between 1 and {MAX_LIMIT}")
    filters = []
    params: list[int] = []
    if since is not None:
        if not -MAX_INTEGER - 1 <= since <= MAX_INTEGER:
            raise QueryError(
                "invalid_since", "since must be a Unix second in SQLite's integer range"
            )
        filters.append("at >= ?")
        params.append(since)
    if before is not None:
        match = re.fullmatch(r"event:([1-9][0-9]{0,18})", before)
        if not match or int(match[1]) > MAX_INTEGER:
            raise QueryError("invalid_cursor", "expected an event ID from a log page")
        seq = int(match[1])
        if db is None:
            raise QueryError("invalid_cursor", "cursor no longer identifies a history row")
        boundary = db.execute("SELECT at FROM events WHERE seq = ?", (seq,)).fetchone()
        if boundary is None or type(boundary[0]) is not int:
            raise QueryError("invalid_cursor", "cursor no longer identifies a history row")
        filters.append("(at, seq) < (?, ?)")
        params.extend([boundary[0], seq])
    if db is None:
        return {"entries": [], "warnings": ["no run history yet"], "next_before": None}
    where = " WHERE " + " AND ".join(filters) if filters else ""
    cursor = db.execute(SELECT + where + " ORDER BY at DESC, seq DESC", params)
    warnings: list[str] = []
    entries: list[Document] = []
    for record in records(cursor, warnings):
        if len(entries) == limit:
            break
        entries.append(action(record))
    else:
        return {"entries": entries, "warnings": warnings, "next_before": None}
    return {"entries": entries, "warnings": warnings, "next_before": entries[-1]["id"]}
