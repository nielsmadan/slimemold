import contextlib
import sqlite3
import subprocess
import time
from collections.abc import Set as AbstractSet
from pathlib import Path

from slimemold.adapters.antigravity import agy_transcript
from slimemold.scheduler.clock_io import JSON, ServiceError, message_object
from slimemold.spores import (
    attempt_drop,
    attempt_finish,
    attempt_observed,
    attempt_opencode,
    attempt_origin,
    attempt_receipt,
    job_links,
    retirement_record,
)
from slimemold.spores.attempt_members import recover_launch
from slimemold.spores.attempt_readiness import (
    Call,
    envelope,
    joined,
    live,
    opencode_receipt,
    rejected_push,
)
from slimemold.spores.dispatch import table_exists, transaction

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_start_notices (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    message_id TEXT
) STRICT
"""
ENGINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_start_engines (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    model TEXT NOT NULL,
    effort TEXT NOT NULL
) STRICT
"""
NOTICE_BODY = (
    "The startup check is done. Send your plan to your lead and begin with the brief in this "
    "turn; if you have begun already, just go on."
)
JOB_NOTICE_BODY = (
    "The startup check is done. Begin with the brief in this turn and finish with "
    "slimemold job finish --result <file>; if you have begun already, just go on."
)
OPENCODE_NOTICE_BODY = (
    "The startup check is done. If your answer reported waiting, repeat the same "
    "slimemold spore answer command to read the brief. If you already have the brief, "
    "continue with the task."
)
SEND_TIMEOUT = 10


def record_engine(db: sqlite3.Connection, attempt: str, model: str, effort: str) -> None:
    with contextlib.suppress(sqlite3.Error):
        db.execute(ENGINE_SCHEMA)
        db.execute(
            "INSERT OR IGNORE INTO attempt_start_engines VALUES (?,?,?)",
            (attempt, model, effort),
        )


def stored_engine(db: sqlite3.Connection, attempt: str) -> tuple[str, str] | None:
    try:
        if not table_exists(db, "attempt_start_engines"):
            return None
        row = db.execute(
            "SELECT model, effort FROM attempt_start_engines WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or not row[0] or not row[1]:
        return None
    return (row[0], row[1])


def notice_body(
    engine: tuple[str, str] | None = None, *, is_job: bool = False, opencode: bool = False
) -> str:
    base = OPENCODE_NOTICE_BODY if opencode else JOB_NOTICE_BODY if is_job else NOTICE_BODY
    if engine is None:
        return base
    model, effort = engine
    if not model or not effort:
        return base
    return f"{base} You were started with model {model} and reasoning effort {effort}."


def notice_key(attempt: str) -> str:
    return f"start-{attempt}"


def notice_sent(db: sqlite3.Connection, attempt: str) -> bool:
    if not table_exists(db, "attempt_start_notices"):
        return False
    return (
        db.execute("SELECT 1 FROM attempt_start_notices WHERE attempt_id=?", (attempt,)).fetchone()
        is not None
    )


def record_notice(directory: Path, attempt: str, message_id: str | None) -> None:
    with transaction(directory, initialize=False) as db:
        db.execute(SCHEMA)
        db.execute(
            "INSERT OR IGNORE INTO attempt_start_notices VALUES (?,?)",
            (attempt, message_id),
        )


def _valid_message(response: JSON, session: str, harness: str, key: str) -> tuple[bool, str | None]:
    msg = message_object(response)
    target = msg.get("target")
    if (
        not isinstance(target, dict)
        or target.get("kind") != "session"
        or target.get("session_id") != session
        or target.get("harness") != harness
        or target.get("agent") is not None
        or msg.get("key") != key
        or msg.get("state") not in ("pending", "sending", "sent", "confirmed")
    ):
        return False, None
    mid = msg.get("id")
    return True, mid if isinstance(mid, str) else None


def _send_native(
    directory: Path, attempt: str, session: str, body: str, call: attempt_observed.Call
) -> tuple[bool, str | None]:
    with transaction(directory, initialize=False, read_only=True) as db:
        origin = attempt_origin.stored(db, attempt)
        app_home = attempt_origin.managed_home(db, attempt)
    if (
        origin is None
        or origin.key[1] != "antigravity"
        or origin.session != session
        or origin.process is None
        or app_home is None
        or not app_home.is_absolute()
    ):
        return False, None
    path = agy_transcript.transcript_path(app_home, session)
    controller = attempt_observed.Controller(directory, app_home, call)
    deadline = int(time.time()) + SEND_TIMEOUT
    if not controller.bound(origin, path, finish_deadline=deadline):
        return False, None
    key = notice_key(attempt)
    args = attempt_observed.send_command(key, session, body)
    receipt = controller.request(deadline, args)
    if receipt is None or rejected_push(receipt):
        return False, None
    envelope(receipt, args)
    target = message_object(receipt).get("target")
    if (
        isinstance(target, dict)
        and "process_generation" in target
        and attempt_receipt.generation_matches(target.get("process_generation"), origin.process)
        is False
    ):
        return False, None
    return _valid_message(receipt, session, "antigravity", key)


class PinnedRejectedError(ValueError):
    pass


def send_pinned_message(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    session: str,
    call: Call,
    *,
    key: str,
    body: str,
    phase: str = "start notice",
    settled: bool = False,
    harnesses: AbstractSet[str] | None = None,
    sender: str | None = None,
    timeout: float = SEND_TIMEOUT,
) -> tuple[bool, str | None]:
    deadline = time.monotonic() + min(SEND_TIMEOUT, timeout)
    launch = recover_launch(directory, attempt)
    if launch is None:
        return False, None
    if harnesses is not None and launch.key[1] not in harnesses:
        return False, None
    live(launch, phase=phase)
    if (
        time.monotonic() >= deadline
        or joined(call, launch, attempt, caller=False, settled=settled) != session
    ):
        return False, None
    if time.monotonic() >= deadline:
        return False, None
    sender_args = ("--from", sender) if sender is not None else ()
    args = (
        "bellhop",
        "send",
        "--key",
        key,
        *sender_args,
        session,
        body,
        "--session-only",
        "--json",
    )
    response = call(args)
    if rejected_push(response):
        raise PinnedRejectedError("bellhop rejected push")
    envelope(response, args)
    valid, mid = _valid_message(response, session, launch.key[1], key)
    if valid and launch.key[1] == "opencode":
        opencode_receipt(message_object(response), launch, None)
    if not valid and message_object(response).get("state") == "failed":
        raise PinnedRejectedError("bellhop delivery failed")
    return valid, mid


def _send_pinned(
    directory: Path, attempt: str, session: str, body: str, call: Call
) -> tuple[bool, str | None]:
    try:
        return send_pinned_message(
            directory,
            attempt,
            session,
            call,
            key=notice_key(attempt),
            body=body,
        )
    except PinnedRejectedError:
        return False, None


def attempt_ended(db: sqlite3.Connection, attempt: str) -> bool:
    if attempt_drop.dropped(db, attempt) or retirement_record.requested(db, attempt):
        return True
    if attempt_finish.origin_finish_receipt(db, attempt) is not None:
        return True
    if attempt_opencode.has_finish(db, attempt):
        return True
    return (
        table_exists(db, "attempt_finishes")
        and db.execute("SELECT 1 FROM attempt_finishes WHERE attempt_id=?", (attempt,)).fetchone()
        is not None
    )


def send_start_notice(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    session: str,
    *,
    origin: bool,
    call: Call,
    origin_call: attempt_observed.Call,
) -> bool:
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            if notice_sent(db, attempt) or attempt_ended(db, attempt):
                return True
            is_job = job_links.link_for_attempt(db, attempt) is not None
            body = notice_body(
                stored_engine(db, attempt),
                is_job=is_job,
                opencode=attempt_opencode.stored(db, attempt) is not None,
            )
        sent, mid = (
            _send_native(directory, attempt, session, body, origin_call)
            if origin
            else _send_pinned(directory, attempt, session, body, call)
        )
    except (
        OSError,
        LookupError,
        ValueError,
        TypeError,
        sqlite3.Error,
        subprocess.SubprocessError,
        ServiceError,
        attempt_receipt.JoinMismatch,
    ):
        return False
    if not sent:
        return False
    with contextlib.suppress(OSError, sqlite3.Error):
        record_notice(directory, attempt, mid)
    return True
