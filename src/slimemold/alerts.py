import contextlib
import json
import os
import re
import signal
import subprocess
import tomllib
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from slimemold.events import printable
from slimemold.files import acquire_lock
from slimemold.health import reported_error
from slimemold.layout import valid_name
from slimemold.store import Page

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


def load_position(path: Path) -> int | None:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    try:
        after = json.loads(text)["after"]
    except (ValueError, KeyError, TypeError):
        after = None
    if type(after) is not int:
        raise ValueError(f"{path}: unreadable alert position; nothing sent and the file left alone")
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


def _event_alerts(
    page: Page, parse: Callable[[int, Mapping[str, object], int], Alert | None], what: str
) -> list[Alert]:
    read = {r.seq: parse(r.seq, r.entry.body, r.entry.at) for r in page.records}
    unreadable = [
        *(seq for seq, alert in read.items() if alert is None),
        *(problem.seq for problem in page.problems),
    ]
    lost = [
        Alert(row_key(seq), f"clock history row {seq} records {what} and cannot be read", seq)
        for seq in unreadable
    ]
    found = [alert for alert in read.values() if alert is not None]
    return sorted([*found, *lost], key=lambda alert: alert.through)


def forced_alerts(page: Page) -> list[Alert]:
    return _event_alerts(
        page, lambda seq, body, _at: forced_end(seq, body), "a forced end of a session"
    )


FINGERPRINT = re.compile(r"[0-9a-f]{16}")
STATE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def damaged_state_alert(seq: int, body: Mapping[str, object], at: int) -> Alert | None:
    name, rule = body.get("file"), body.get("rule")
    reason, fingerprint, moved = body.get("reason"), body.get("fingerprint"), body.get("moved_to")
    if not (
        isinstance(name, str)
        and STATE_NAME.fullmatch(name)
        and rule in ("stop", "start-empty")
        and isinstance(reason, str)
        and isinstance(fingerprint, str)
        and FINGERPRINT.fullmatch(fingerprint)
        and (moved is None or (isinstance(moved, str) and STATE_NAME.fullmatch(moved)))
    ):
        return None
    shown = printable(reason)[:TEXT_LIMIT]
    if rule == "start-empty":
        if moved is None:
            return None
        text = f"{name} is damaged ({shown}); moved aside to {moved} and started empty."
    else:
        text = f"{name} is damaged ({shown}); its round stopped and the file was left alone."
    day = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d")
    return Alert(f"slimemold-state-{name}-{fingerprint}-{day}", text, seq)


def damaged_alerts(page: Page) -> list[Alert]:
    by_key: dict[str, Alert] = {}
    for alert in _event_alerts(page, damaged_state_alert, "a damaged state file"):
        by_key[alert.key] = alert
    return sorted(by_key.values(), key=lambda alert: alert.through)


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


def send(
    room: str,
    alert: Alert,
    env: Mapping[str, str],
    *,
    timeout: float | None = None,
    command: object = None,
) -> None:
    sender = sender_executable(command)
    argv = [sender, "send", room, "--from", LABEL, "--key", alert.key, "--json"]
    wait = SEND_TIMEOUT if timeout is None else min(SEND_TIMEOUT, timeout)
    try:
        code, printed, problem = exchange(argv, env, alert.text, wait)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{sender} send timed out after {wait:g} seconds") from None
    outcome(code, printed, problem, sender=sender)
