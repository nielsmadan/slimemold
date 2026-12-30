import contextlib
import json
import math
import os
import re
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name

NAME = "waiting-answers.json"
LOCK = "waiting-answers.lock"
VERSION = 1
LIMIT = 4 * 1024 * 1024
TEXT_LIMIT = 4096
SECONDS = 30
REAP_SECONDS = 5


@dataclass(frozen=True)
class Answer:
    id: str
    key: str
    outcome: str
    at: str
    text: str | None
    asked_by: str | None
    written_at: float | None = None
    notify: bool = False
    sender: str | None = None

    def payload(self) -> bytes:
        body = {
            "schema_version": VERSION,
            "id": self.id,
            "key": self.key,
            "outcome": self.outcome,
            "at": self.at,
            "text": self.text,
        }
        if self.outcome == "error":
            body["asked_by"] = self.asked_by
        return (json.dumps(body) + "\n").encode()

    def written(self, now: float) -> "Answer":
        return replace(self, text=None, written_at=now, notify=self.asked_by is not None)

    def covers(self, started_at: float | None) -> bool:
        return self.written_at is not None and (started_at is None or started_at <= self.written_at)


type Answers = dict[str, Answer]


def decode(row: object) -> Answer:
    if not isinstance(row, dict):
        raise TypeError
    answer = Answer(**row)
    if (
        not re.fullmatch(r"[a-f0-9]{32}", answer.id)
        or not isinstance(answer.key, str)
        or not answer.key
        or not isinstance(answer.at, str)
        or answer.outcome not in ("confirm", "error")
        or (answer.asked_by is not None and not valid_name(answer.asked_by))
        or (answer.outcome == "confirm" and answer.asked_by is not None)
        or type(answer.notify) is not bool
        or (answer.notify and not answer.asked_by)
        or (answer.sender is not None and not valid_name(answer.sender))
    ):
        raise ValueError
    if answer.written_at is None:
        if not isinstance(answer.text, str) or answer.notify:
            raise ValueError
    elif (
        type(answer.written_at) not in (int, float)
        or not math.isfinite(answer.written_at)
        or answer.text is not None
    ):
        raise ValueError
    return answer


def load(state: Path) -> Answers:
    raw = read_file(state / NAME, LIMIT, private=True)
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
        if data["version"] != VERSION or not isinstance(data["answers"], list):
            raise ValueError
        entries = [decode(row) for row in data["answers"]]
        answers = {entry.id: entry for entry in entries}
        if len(answers) != len(entries):
            raise ValueError
        return answers
    except (KeyError, ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError("unreadable waiting answers") from None


def save(state: Path, answers: Answers) -> None:
    data = {"version": VERSION, "answers": [asdict(answer) for answer in answers.values()]}
    contents = json.dumps(data) + "\n"
    if len(contents) > LIMIT:
        raise ValueError("too many waiting answers")
    replace_file(state / NAME, contents, durable=True)


def hidden(answers: Answers, started_at: float | None) -> set[str]:
    return {answer.key for answer in answers.values() if answer.covers(started_at)}


def prune(state: Path, answers: Answers, started_at: float | None) -> None:
    kept = {
        key: answer
        for key, answer in answers.items()
        if answer.written_at is None or answer.notify or answer.covers(started_at)
    }
    if kept != answers:
        save(state, kept)


def write(command: tuple[str, ...], env: Mapping[str, str], answer: Answer) -> str | None:
    try:
        child = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={k: env[k] for k in ("PATH", "HOME", "LANG") if k in env},
            start_new_session=True,
        )
        try:
            child.communicate(answer.payload(), timeout=SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=REAP_SECONDS)
            return "answer-command-timeout"
    except (OSError, ValueError):
        return "answer-command-unavailable"
    return None if child.returncode == 0 else "answer-command-failed"
