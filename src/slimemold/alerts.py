import json
import os
import signal
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from slimemold.health import reported_error
from slimemold.store import Record

KEY = "{key}"
BATCH = 3
SEND_TIMEOUT = 10
TEXT_LIMIT = 300


def load_position(path: Path) -> int | None:
    try:
        after = json.loads(path.read_text())["after"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return after if type(after) is int else None


def save_position(path: Path, after: int) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"after": after}) + "\n")
    temporary.replace(path)


@dataclass(frozen=True)
class Failure:
    seq: int
    run_id: str
    job: str
    at: int
    exit: int
    error: str | None


@dataclass(frozen=True)
class Alert:
    key: str
    text: str
    through: int


def load_command(path: Path) -> tuple[str, ...] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = tomllib.loads(text)
    command = data.get("command") if data.keys() == {"command"} else None
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) for arg in command)
        or not Path(command[0]).is_absolute()
        or sum(KEY in arg for arg in command) != 1
    ):
        raise ValueError(
            f"{path}: expected command, an argv list with an absolute program and one {KEY}"
        )
    return tuple(command)


def failures(records: Sequence[Record], after: int) -> list[Failure]:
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
    return [
        Failure(
            r.seq,
            r.entry.run_id,
            jobs[r.entry.run_id],
            r.entry.at,
            exit,
            errors.get(r.entry.run_id),
        )
        for r in records
        if r.entry.kind == "run-finish"
        and r.seq > after
        and r.entry.run_id in jobs
        and isinstance(exit := r.entry.body.get("exit"), int)
        and exit != 0
    ]


def describe(failure: Failure) -> str:
    when = datetime.fromtimestamp(failure.at, UTC)
    reason = f": {failure.error[:TEXT_LIMIT]}" if failure.error else ""
    return f"{failure.job} failed with exit {failure.exit} at {when:%Y-%m-%d %H:%M} UTC{reason}"


def alerts(failed: Sequence[Failure]) -> list[Alert]:
    first = [Alert(f"slimemold-run-{f.run_id}", describe(f), f.seq) for f in failed[:BATCH]]
    rest = failed[BATCH:]
    if not rest:
        return first
    more = f"{len(rest)} more clock runs failed since; the latest: {describe(rest[-1])}"
    return [*first, Alert(f"slimemold-runs-through-{rest[-1].run_id}", more, rest[-1].seq)]


def send(command: Sequence[str], alert: Alert, env: Mapping[str, str]) -> None:
    argv = [arg.replace(KEY, alert.key) for arg in command]
    with subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as child:
        try:
            _, problem = child.communicate(alert.text, timeout=SEND_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.communicate()
            raise RuntimeError(f"alert command timed out after {SEND_TIMEOUT} seconds") from None
    if child.returncode != 0:
        raise RuntimeError(
            f"alert command exited {child.returncode}: {problem.strip()[:TEXT_LIMIT]}"
        )
