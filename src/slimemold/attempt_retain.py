import contextlib
import json
import sqlite3
import subprocess
import time
from pathlib import Path

from slimemold import (
    agy_transcript,
    attempt_observed,
    attempt_origin,
    attempt_readiness,
    attempt_start_notice,
)
from slimemold.attempt_members import PinnedLaunch, has_ownership_tables, stored
from slimemold.attempt_readiness import (
    NOTE_CHARS,
    Call,
    generation_row,
    harness_process,
    live,
)
from slimemold.clock_io import JSON, ServiceError
from slimemold.dispatch import table_exists, transaction
from slimemold.events import printable

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_session_retentions (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    binding_id TEXT NOT NULL
) STRICT
"""
UNSUPPORTED_EXIT = 2
_SESSION_COMMAND = attempt_readiness.session_command


def retained(db: sqlite3.Connection, attempt: str) -> bool:
    if not table_exists(db, "attempt_session_retentions"):
        return False
    return (
        db.execute(
            "SELECT 1 FROM attempt_session_retentions WHERE attempt_id=?", (attempt,)
        ).fetchone()
        is not None
    )


def record_retention(directory: Path, attempt: str, binding_id: str) -> None:
    with transaction(directory, initialize=False) as db:
        db.execute(SCHEMA)
        db.execute(
            "INSERT OR IGNORE INTO attempt_session_retentions VALUES (?,?)",
            (attempt, binding_id),
        )


def _recorded_harness(db: sqlite3.Connection, attempt: str) -> str | None:
    if not table_exists(db, "attempt_starts"):
        return None
    row = db.execute("SELECT harness FROM attempt_starts WHERE attempt_id=?", (attempt,)).fetchone()
    return str(row[0]) if row is not None and isinstance(row[0], str) else None


def _binding_id(row: JSON) -> str | None:
    value = row.get("bindingId")
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("-")
        or not value.isprintable()
        or any(ch.isspace() for ch in value)
    ):
        return None
    return value


def _retain_result(response: JSON | None, binding_id: str) -> tuple[bool, str | None]:
    if not isinstance(response, dict):
        return False, "incomplete hooklinesinker retain response"
    problems = response.get("problems")
    if (
        type(response.get("protocol")) is not int
        or response["protocol"] != 1
        or response.get("bindingId") != binding_id
        or not isinstance(response.get("retained"), bool)
        or not isinstance(problems, list)
    ):
        return False, "incomplete hooklinesinker retain response"
    if response["retained"] is True and not problems:
        return True, None
    if response["retained"] is False:
        if problems:
            raw = problems[0]
            first = raw.get("message") if isinstance(raw, dict) else raw
            note = printable(first).strip()[:NOTE_CHARS] if first is not None else ""
            if note:
                return False, note
        return False, "refused by hooklinesinker"
    return False, "incomplete hooklinesinker retain response"


def _called_process_reason(exc: subprocess.CalledProcessError) -> str:
    stderr = exc.stderr if isinstance(exc.stderr, str) else ""
    if exc.returncode == UNSUPPORTED_EXIT and (
        "unrecognized subcommand" in stderr or "unknown subcommand" in stderr
    ):
        return "hooklinesinker does not support sessions retain"
    first_line = next((line.strip() for line in stderr.splitlines() if line.strip()), "")
    if first_line:
        return printable(first_line)[:NOTE_CHARS]
    return f"hooklinesinker exited with status {exc.returncode}"


def _error_reason(exc: Exception) -> str:
    if isinstance(exc, FileNotFoundError):
        return "hooklinesinker not found"
    if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
        return "hooklinesinker timed out"
    if isinstance(exc, json.JSONDecodeError):
        return (
            "hooklinesinker returned invalid JSON"
            if exc.doc.strip()
            else "hooklinesinker sessions retain failed"
        )
    if isinstance(exc, subprocess.CalledProcessError):
        return _called_process_reason(exc)
    detail = printable(exc).strip()[:NOTE_CHARS]
    if not detail or detail == "native session report failed":
        return "hooklinesinker sessions retain failed"
    return detail


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("hooklinesinker timed out")
    return left


def _call_codex(call: Call, args: tuple[str, ...], deadline: float) -> JSON:
    left = _remaining(deadline)
    if call is _SESSION_COMMAND:
        return _SESSION_COMMAND(args, timeout=left)
    return call(args)


def _codex_retain(launch: PinnedLaunch, session: str, call: Call) -> tuple[str | None, str | None]:
    deadline = time.monotonic() + attempt_readiness.RETAIN_TIMEOUT
    live(launch, phase="session retention")
    report = _call_codex(call, ("hooklinesinker", "sessions", "--json"), deadline)
    row = generation_row(report, "codex", session, harness_process(launch))
    if row is None:
        return None, "hooklinesinker has no matching live session"
    binding_id = _binding_id(row)
    if binding_id is None:
        return None, "hooklinesinker session report has no bindingId"
    response = _call_codex(
        call, ("hooklinesinker", "sessions", "retain", binding_id, "--json"), deadline
    )
    ok, reason = _retain_result(response, binding_id)
    return (binding_id, None) if ok else (None, reason)


def _antigravity_retain(
    origin_start: attempt_origin.OriginStart,
    app_home: Path,
    session: str,
    origin_call: attempt_observed.Call,
) -> tuple[str | None, str | None]:
    deadline = time.monotonic() + attempt_readiness.RETAIN_TIMEOUT
    path = agy_transcript.transcript_path(app_home, session)
    report = origin_call(("hooklinesinker", "sessions", "--json"), _remaining(deadline))
    validated = attempt_observed.require_hooklinesinker(report)
    row = attempt_observed.original_row(origin_start, validated, path, unique_pid=False)
    if row is None:
        return None, "hooklinesinker has no matching live session"
    binding_id = _binding_id(row)
    if binding_id is None:
        return None, "hooklinesinker session report has no bindingId"
    response = origin_call(
        ("hooklinesinker", "sessions", "retain", binding_id, "--json"), _remaining(deadline)
    )
    ok, reason = _retain_result(response, binding_id)
    return (binding_id, None) if ok else (None, reason)


def retain_session(  # noqa: PLR0911, PLR0913
    directory: Path,
    attempt: str,
    session: str,
    *,
    origin: bool,
    call: Call,
    origin_call: attempt_observed.Call,
) -> str | None:
    try:
        recorded: str | None = None
        with transaction(directory, initialize=False, read_only=True) as db:
            if retained(db, attempt) or attempt_start_notice.attempt_ended(db, attempt):
                return None
            if origin:
                origin_start = attempt_origin.stored(db, attempt)
                app_home = attempt_origin.managed_home(db, attempt)
                launch = None
            else:
                origin_start = None
                app_home = None
                launch = stored(db, attempt) if has_ownership_tables(db) else None
                recorded = _recorded_harness(db, attempt) if launch is None else None
        if origin:
            if origin_start is None:
                return "missing original-session record"
            if origin_start.key[1] != "antigravity":
                return None
            if (
                origin_start.session != session
                or origin_start.process is None
                or app_home is None
                or not app_home.is_absolute()
            ):
                return "incomplete original-session record"
            binding_id, reason = _antigravity_retain(origin_start, app_home, session, origin_call)
        else:
            if launch is None:
                return "missing pinned launch" if recorded == "codex" else None
            if launch.key[1] != "codex":
                return None
            binding_id, reason = _codex_retain(launch, session, call)
    except (
        OSError,
        LookupError,
        ValueError,
        TypeError,
        sqlite3.Error,
        subprocess.SubprocessError,
        ServiceError,
    ) as exc:
        return _error_reason(exc)
    if binding_id is None:
        return reason or "hooklinesinker sessions retain failed"
    with contextlib.suppress(OSError, sqlite3.Error):
        record_retention(directory, attempt, binding_id)
    return None
