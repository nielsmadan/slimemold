import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from slimemold.diagnostics.health import reported_error
from slimemold.runtime.events import printable
from slimemold.runtime.files import acquire_lock
from slimemold.runtime.layout import valid_name
from slimemold.runtime.store import Page
from slimemold.sessions import attached_idle

SENDER = "stagedoor"
LABEL = "slimemold"
BATCH = 3
SEND_TIMEOUT = 10
CLEANUP_TIMEOUT = 2
TEXT_LIMIT = 300
UNSAVED_SHOWN = 3
CYCLE = r"[0-9a-f]{32}"
SESSION = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"
RUNGS = ("confirmed", "unseen")
DURING = ("shutdown", "restart")
LATEST = 2**32
FORCED = {
    ("ended", True): "was ended by force: its pane was closed and its processes are gone",
    ("ended", False): (
        "is gone after an attempt to end it by force, though tmux did not confirm closing its pane"
    ),
    ("still running", True): (
        "was not ended by force: its pane was closed, but processes of it still run"
    ),
    ("still running", False): (
        "was not ended by force: tmux did not confirm closing its pane, and it still runs"
    ),
    ("not observed", True): (
        "had its pane closed by force, and its processes could not be observed since"
    ),
    ("not observed", False): (
        "may have been ended by force: closing its pane was not confirmed, and what became of "
        "its processes was not seen"
    ),
}


def load_room(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = tomllib.loads(text)
    room = data.get("room") if data.keys() == {"room"} else None
    if not isinstance(room, str) or not valid_name(room):
        raise ValueError(f"{path}: expected only room, the name of the room alerts go to")
    return room


class DamagedPosition(ValueError):
    def __init__(self, message: str, key: str) -> None:
        super().__init__(message)
        self.key = key


def load_position(path: Path) -> int | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        after = json.loads(raw.decode("utf-8"))["after"]
    except (ValueError, KeyError, TypeError, RecursionError):
        after = None
    if type(after) is not int:
        sample = f"{path.stat().st_mtime_ns}:".encode() + raw
        token = hashlib.sha256(sample).hexdigest()[:32]
        raise DamagedPosition(
            f"{path}: unreadable alert position", f"slimemold-alerts-reset-{token}"
        )
    return after


def save_position(path: Path, after: int) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"after": after}) + "\n")
    temporary.replace(path)


@dataclass(frozen=True)
class Alert:
    key: str
    text: str
    through: int


def reset_alert(key: str, after: int) -> Alert:
    return Alert(
        key,
        "The clock's alert position (alerts.json) was damaged and has been reset. "
        "Failures from just before may not have been reported.",
        after,
    )


def failed_run(job: str, at: int, exit: int, error: str | None) -> str:
    when = datetime.fromtimestamp(at, UTC)
    reason = f": {error[:TEXT_LIMIT]}" if error else ""
    return f"{job} failed with exit {exit} at {when:%Y-%m-%d %H:%M} UTC{reason}"


def alerts(page: Page, after: int) -> list[Alert]:
    records = page.records
    jobs = {
        r.entry.run_id: str(r.entry.body["job"])
        for r in records
        if r.entry.kind == "run-start" and r.entry.body.get("service") is True
    }
    errors = {
        r.entry.run_id: error
        for r in records
        if (error := reported_error(r.entry.body)) is not None
    }
    starts = {r.entry.run_id for r in records if r.entry.kind == "run-start"}
    failures = [
        Alert(
            f"slimemold-run-{r.entry.run_id}",
            failed_run(jobs[r.entry.run_id], r.entry.at, exit, errors.get(r.entry.run_id))
            if r.entry.run_id in jobs
            else f"a clock run failed with exit {exit} and its start row is unreadable or missing"
            f" ({r.entry.run_id})",
            r.seq,
        )
        for r in records
        if r.entry.kind == "run-finish"
        and r.seq > after
        and (r.entry.run_id in jobs or r.entry.run_id not in starts)
        and isinstance(exit := r.entry.body.get("exit"), int)
        and exit != 0
    ]
    unreadable = [
        Alert(
            row_key(p.seq),
            f"clock history row {p.seq} is unreadable ({p.message}); a failed run may be hidden",
            p.seq,
        )
        for p in page.problems
        if p.seq > after
    ]
    return sorted([*failures, *unreadable], key=lambda alert: alert.through)


def counted(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def unsaved_words(lines: Sequence[str], unread: int) -> str:
    shown = "; ".join(printable(line)[:TEXT_LIMIT] for line in lines[:UNSAVED_SHOWN])
    more = f" and {len(lines) - UNSAVED_SHOWN} more" if len(lines) > UNSAVED_SHOWN else ""
    places = f" {counted(unread, 'place')} could not be read." if unread else ""
    return (
        "Work in the fleet's worktrees that was on no remote when that run began to end sessions: "
        f"{shown or 'none found'}{more}.{places}"
    )


def row_key(seq: int) -> str:
    return f"slimemold-history-row-{seq}"


def forced_end(seq: int, body: Mapping[str, object]) -> Alert | None:
    cycle, agent, session = body.get("cycle"), body.get("agent"), body.get("session")
    shown, lines, unread = body.get("shown_for"), body.get("unsaved"), body.get("unread_places")
    status, closed, began = body.get("status"), body.get("closed"), body.get("began")
    rung, during = body.get("rung"), body.get("during", "shutdown")
    if not (
        isinstance(cycle, str)
        and re.fullmatch(CYCLE, cycle)
        and isinstance(session, str)
        and re.fullmatch(SESSION, session)
        and isinstance(agent, str)
        and valid_name(agent)
        and isinstance(status, str)
        and type(closed) is bool
        and (status, closed) in FORCED
        and isinstance(rung, str)
        and rung in RUNGS
        and during in DURING
        and type(began) is int
        and 0 <= began < LATEST
        and type(unread) is int
        and unread >= 0
        and (shown is None or (type(shown) is int and shown >= 0))
        and isinstance(lines, list)
        and all(isinstance(line, str) for line in lines)
    ):
        return None
    notice = (
        "its notice was never found in its transcript"
        if shown is None
        else f"it had its notice for {counted(shown, 'second')}"
    )
    when = datetime.fromtimestamp(began, UTC)
    text = (
        f"{agent} ({session[:8]}) {FORCED[status, closed]} ({during} {cycle[:8]}, "
        f"{when:%Y-%m-%d %H:%M} UTC). Rung: {rung}; {notice}. {unsaved_words(lines, unread)} "
        "Find out why it did not leave."
    )
    return Alert(f"slimemold-forced-{cycle}-{session}-{seq}", text, seq)


def forced_alerts(page: Page) -> list[Alert]:
    read = {r.seq: forced_end(r.seq, r.entry.body) for r in page.records}
    unreadable = [
        *(seq for seq, alert in read.items() if alert is None),
        *(problem.seq for problem in page.problems),
    ]
    lost = [
        Alert(
            row_key(seq),
            f"clock history row {seq} records a forced end of a session and cannot be read",
            seq,
        )
        for seq in unreadable
    ]
    found = [alert for alert in read.values() if alert is not None]
    return sorted([*found, *lost], key=lambda alert: alert.through)


def attached_idle_alerts(page: Page) -> list[Alert]:
    found: list[Alert] = []
    for record in page.records:
        body = record.entry.body
        status = body.get("status")
        if status == "ledger-unreadable":
            line = attached_idle.format_event_line(body)
            if line is not None:
                found.append(
                    Alert(f"slimemold-attached-idle-ledger-{record.seq}", line, record.seq)
                )
                continue
        if status not in ("stuck", "ledger-unreadable"):
            continue
        rid = body.get("record_id")
        line = attached_idle.format_event_line(body)
        if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid) or line is None:
            found.append(
                Alert(
                    row_key(record.seq),
                    f"clock history row {record.seq} records an idle side-session event and cannot be read",
                    record.seq,
                )
            )
            continue
        found.append(
            Alert(f"slimemold-attached-idle-{status}-{rid}-{record.seq}", line, record.seq)
        )
    for problem in page.problems:
        found.append(
            Alert(
                row_key(problem.seq),
                f"clock history row {problem.seq} records an idle side-session event and cannot be read",
                problem.seq,
            )
        )
    return sorted(found, key=lambda alert: alert.through)


RETAINED = {"send_failed": "undeliverable", "send_uncertain": "uncertain"}


class Retained(Exception):
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def lock(path: Path, *, wait: float = 0) -> AbstractContextManager[IO[str]]:
    stream = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+")
    try:
        acquire_lock(stream.fileno(), wait)
    except BaseException:
        stream.close()
        raise
    return stream


def outcome(code: int, printed: str, problem: str, *, sender: str | None = None) -> None:
    try:
        reply = json.loads(printed)
    except ValueError:
        reply = None
    error = reply.get("error") if isinstance(reply, dict) else None
    if code == 0 and isinstance(reply, dict) and reply.get("ok") is True:
        return
    name = error.get("code") if isinstance(error, dict) else None
    final = isinstance(error, dict) and error.get("permanent") is True
    if isinstance(error, dict) and final and isinstance(name, str) and name in RETAINED:
        raise Retained(RETAINED[name], f"{name}: {str(error.get('message'))[:TEXT_LIMIT]}")
    raise RuntimeError(
        f"{sender or SENDER} send exited {code}: {name or problem.strip()[:TEXT_LIMIT]}"
    )


def exchange(
    argv: list[str], env: Mapping[str, str], text: str | None, timeout: float
) -> tuple[int, str, str]:
    child = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.PIPE if text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        printed, problem = child.communicate(text, timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        for stream in (child.stdin, child.stdout, child.stderr):
            if stream is not None:
                stream.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(CLEANUP_TIMEOUT)
        raise
    return child.returncode, printed, problem


class SenderConfigurationError(ValueError):
    pass


def sender_executable(command: object) -> str:
    if command is None:
        return SENDER
    if isinstance(command, str) and "\0" not in command:
        path = Path(command)
        if path.is_absolute() and path.name and ".." not in path.parts:
            return command
    raise SenderConfigurationError(
        "SLIMEMOLD_ALERT_COMMAND must be an absolute executable path without '..'"
    )


def send(  # noqa: PLR0913
    room: str,
    alert: Alert,
    env: Mapping[str, str],
    *,
    timeout: float | None = None,
    command: object = None,
    markdown: bool = False,
) -> None:
    sender = sender_executable(command)
    argv = [sender, "send", room, "--from", LABEL, "--key", alert.key]
    if markdown:
        argv.append("--markdown")
    argv.append("--json")
    wait = SEND_TIMEOUT if timeout is None else min(SEND_TIMEOUT, timeout)
    try:
        code, printed, problem = exchange(argv, env, alert.text, wait)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{sender} send timed out after {wait:g} seconds") from None
    outcome(code, printed, problem, sender=sender)
