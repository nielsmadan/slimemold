import fcntl
import json
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Self

from slimemold.schedule import Slot
from slimemold.sync import replace_file

DAY = 24 * 60 * 60
MAX_TICK = 30 * 60
MARKER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}__[0-9]{8}-[0-9]{4}\.json")


class BusyError(RuntimeError):
    pass


@contextmanager
def tick_lock(root: Path) -> Iterator[None]:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root / "tick.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            age = time.time() - os.fstat(stream.fileno()).st_mtime
            raise BusyError(
                "tick lock overdue" if age > MAX_TICK else "tick already running"
            ) from exc
        stream.seek(0)
        stream.write(f"{os.getpid()}\n")
        stream.truncate()
        stream.flush()
        yield


@dataclass(frozen=True)
class Intent:
    action: str
    old: str | None
    sending: bool = False
    message: str | None = None
    attempt: int = 0
    notice_attempt: int = 0

    @classmethod
    def load(cls, path: Path) -> Self:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) != {
            "action",
            "old",
            "sending",
            "message",
            "attempt",
            "notice_attempt",
        }:
            raise ValueError(f"invalid pending slot: {path}")
        intent = cls(**raw)
        if (
            intent.action not in ("launch", "restart")
            or type(intent.sending) is not bool
            or type(intent.attempt) is not int
            or intent.attempt < 0
            or type(intent.notice_attempt) is not int
            or intent.notice_attempt < 0
            or any(
                v is not None and (not isinstance(v, str) or not v)
                for v in (intent.old, intent.message)
            )
        ):
            raise ValueError(f"invalid pending slot: {path}")
        return intent


@dataclass(frozen=True)
class Journal:
    root: Path

    def file(self, kind: str, slot: Slot) -> Path:
        return self.root / kind / f"{slot.key}.json"

    def fired(self, slot: Slot) -> bool:
        return self.file("fired", slot).is_file()

    def pending(self, slot: Slot) -> Intent | None:
        path = self.file("pending", slot)
        return Intent.load(path) if path.exists() else None

    def save(self, slot: Slot, intent: Intent) -> None:
        replace_file(self.file("pending", slot), json.dumps(asdict(intent)) + "\n", durable=True)

    def finish(self, slot: Slot, sid: str) -> None:
        replace_file(
            self.file("fired", slot),
            json.dumps({"session_id": sid, "target_minute": slot.minute}) + "\n",
            durable=True,
        )
        self.file("pending", slot).unlink(missing_ok=True)

    def prune(self, now: float) -> None:
        for directory in (self.root / "fired", self.root / "pending"):
            if directory.exists():
                for path in directory.iterdir():
                    if MARKER.fullmatch(path.name) and path.lstat().st_mtime < now - DAY:
                        path.unlink()
