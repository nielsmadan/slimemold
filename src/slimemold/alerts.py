import contextlib
import fcntl
import json
import os
import signal
import subprocess
import tomllib
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from slimemold.health import reported_error
from slimemold.layout import valid_name
from slimemold.store import Page

SENDER = "stagedoor"
LABEL = "slimemold"
BATCH = 3
SEND_TIMEOUT = 10
CLEANUP_TIMEOUT = 2
TEXT_LIMIT = 300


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
            f"slimemold-history-row-{p.seq}",
            f"clock history row {p.seq} is unreadable ({p.message}); a failed run may be hidden",
            p.seq,
        )
        for p in page.problems
        if p.seq > after
    ]
    return sorted([*failures, *unreadable], key=lambda alert: alert.through)


RETAINED = {"send_failed": "undeliverable", "send_uncertain": "uncertain"}


class Retained(Exception):
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def lock(path: Path) -> AbstractContextManager[IO[str]]:
    stream = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
