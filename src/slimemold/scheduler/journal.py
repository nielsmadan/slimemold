import fcntl
import json
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Self

from slimemold.adapters.codex.codex_exit import CodexGeneration
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.schedule import Slot, slot_end

DAY = 24 * 60 * 60
MAX_TICK = 30 * 60
STAMP = re.compile(r"[0-9]{8}-[0-9]{4}\.json")
HARNESS = "old-harness"
SKIPPED = "skipped"


@dataclass(frozen=True)
class Deferred:
    key: str
    minute: int
    reason: str


def decode_skip(path: Path) -> tuple[str, int, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    status = raw.get("status") if isinstance(raw, dict) else None
    minute = raw.get("target_minute") if isinstance(raw, dict) else None
    reason = raw.get("reason") if isinstance(raw, dict) else None
    if (
        status not in ("deferred", "skipped")
        or type(minute) is not int
        or not isinstance(reason, str)
        or not reason.strip()
    ):
        raise ValueError(f"invalid skip record: {path}")
    return status, minute, reason


def message_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"cb_[0-9a-f]{12}", value):
        raise ValueError("invalid Callboard message ID")
    return value


class BusyError(RuntimeError):
    def __init__(self, *, overdue: bool):
        self.overdue = overdue
        super().__init__("tick lock overdue" if overdue else "tick already running")


@contextmanager
def tick_lock(root: Path) -> Iterator[None]:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root / "tick.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            age = time.time() - os.fstat(stream.fileno()).st_mtime
            raise BusyError(overdue=age > MAX_TICK) from exc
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
    generation: CodexGeneration | None = None
    harness: str | None = None

    @property
    def lacks_generation(self) -> bool:
        return self.generation is None and self.harness in (None, "codex")

    def encode(self) -> str:
        data = asdict(self)
        # An older build refuses a pending file with a field it does not know.
        del data["harness"]
        if self.generation is None:
            del data["generation"]
        return json.dumps(data) + "\n"

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls.decode(path.read_text(encoding="utf-8"), path)

    @classmethod
    def decode(cls, text: str, path: Path) -> Self:
        raw = json.loads(text)
        if isinstance(raw, dict):
            raw.setdefault("generation", None)
        if not isinstance(raw, dict) or set(raw) != {f.name for f in fields(cls)} - {"harness"}:
            raise ValueError(f"invalid pending slot: {path}")
        if raw["generation"] is not None:
            value = raw["generation"]
            if not isinstance(value, dict) or not raw["old"]:
                raise ValueError(f"invalid Codex generation: {path}")
            try:
                raw["generation"] = CodexGeneration(**value)
            except TypeError as exc:
                raise ValueError(f"invalid Codex generation: {path}") from exc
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
        if intent.message is not None:
            message_id(intent.message)
        return intent


def issued(intent: Intent | None) -> bool:
    return (
        intent is not None
        and intent.action == "restart"
        and intent.old is not None
        and intent.message is not None
    )


@dataclass(frozen=True)
class Journal:
    root: Path

    def file(self, kind: str, slot: Slot) -> Path:
        return self.root / kind / f"{slot.key}.json"

    def fired(self, slot: Slot) -> bool:
        return self.file("fired", slot).is_file()

    def skipped(self, slot: Slot) -> bool:
        path = self.file(SKIPPED, slot)
        if not path.is_file():
            return False
        try:
            status, _, _ = decode_skip(path)
        except (OSError, ValueError):
            return False
        return status == "skipped"

    def deferred(self, slot: Slot) -> bool:
        path = self.file(SKIPPED, slot)
        if not path.is_file():
            return False
        try:
            status, _, _ = decode_skip(path)
        except (OSError, ValueError):
            return False
        return status == "deferred"

    def settled(self, slot: Slot) -> bool:
        return self.fired(slot) or self.skipped(slot)

    def pending(self, slot: Slot) -> Intent | None:
        path = self.file("pending", slot)
        return self.noted(path.name, Intent.load(path)) if path.exists() else None

    def note_harness(self, slot: Slot, intent: Intent) -> None:
        note = {"session_id": intent.old, "harness": intent.harness}
        replace_file(self.file(HARNESS, slot), json.dumps(note) + "\n", durable=True)

    def noted(self, name: str, intent: Intent) -> Intent:
        try:
            note = json.loads((self.root / HARNESS / name).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return intent
        if (
            not isinstance(note, dict)
            or note.get("session_id") != intent.old
            or not isinstance(note.get("harness"), str)
        ):
            return intent
        return replace(intent, harness=note["harness"])

    def pending_restarts(
        self,
        agent: str,
        apart_from: Slot | None = None,
        *,
        read_text: Callable[[Path], str] | None = None,
    ) -> Iterator[Intent]:
        directory = self.root / "pending"
        try:
            paths = list(directory.iterdir())
        except FileNotFoundError:
            return
        for path in paths:
            name, _, stamp = path.name.rpartition("__")
            if (
                name == agent
                and STAMP.fullmatch(stamp)
                and (apart_from is None or path != self.file("pending", apart_from))
                and not (self.root / "fired" / path.name).is_file()
            ):
                intent = (
                    Intent.load(path) if read_text is None else Intent.decode(read_text(path), path)
                )
                if intent.action == "restart" and intent.old is not None:
                    yield self.noted(path.name, intent)

    def save(self, slot: Slot, intent: Intent) -> None:
        replace_file(self.file("pending", slot), intent.encode(), durable=True)

    def defer(self, slot: Slot, reason: str) -> None:
        replace_file(
            self.file(SKIPPED, slot),
            json.dumps({"status": "deferred", "reason": reason, "target_minute": slot.minute})
            + "\n",
            durable=True,
        )

    def skip(self, slot: Slot, reason: str) -> None:
        self.skip_key(slot.key, slot.minute, reason)

    def skip_key(self, key: str, minute: int, reason: str) -> None:
        replace_file(
            self.root / SKIPPED / f"{key}.json",
            json.dumps({"status": "skipped", "reason": reason, "target_minute": minute}) + "\n",
            durable=True,
        )
        self.withdraw_pending_key(key)

    def finish(self, slot: Slot, sid: str) -> None:
        replace_file(
            self.file("fired", slot),
            json.dumps({"session_id": sid, "target_minute": slot.minute}) + "\n",
            durable=True,
        )
        self.withdraw(slot)

    def withdraw_skip(self, slot: Slot) -> None:
        self.withdraw_skip_key(slot.key)

    def withdraw_skip_key(self, key: str) -> None:
        try:
            (self.root / SKIPPED / f"{key}.json").unlink(missing_ok=True)
        except OSError:
            return

    def withdraw_pending(self, slot: Slot) -> None:
        self.withdraw_pending_key(slot.key)

    def withdraw_pending_key(self, key: str) -> None:
        for kind in ("pending", HARNESS):
            (self.root / kind / f"{key}.json").unlink(missing_ok=True)

    def withdraw(self, slot: Slot) -> None:
        self.withdraw_pending_key(slot.key)
        self.withdraw_skip_key(slot.key)

    def expired_deferred(self, now: float) -> tuple[list[Deferred], list[str], list[str]]:
        directory = self.root / SKIPPED
        try:
            paths = sorted(directory.iterdir())
        except FileNotFoundError:
            return [], [], []
        except OSError as exc:
            return [], [], [f"{directory}: {exc}"]
        expired: list[Deferred] = []
        stale: list[str] = []
        errors: list[str] = []
        for path in paths:
            agent, _, stamp = path.name.rpartition("__")
            if not valid_name(agent) or not STAMP.fullmatch(stamp):
                continue
            key = path.stem
            try:
                status, minute, reason = decode_skip(path)
                if status != "deferred" or slot_end(minute) > now:
                    continue
                if (self.root / "fired" / path.name).is_file():
                    stale.append(key)
                    continue
                pending = self.root / "pending" / path.name
                if pending.is_file() and issued(Intent.load(pending)):
                    stale.append(key)
                    continue
                expired.append(Deferred(key, minute, reason))
            except (OSError, ValueError) as exc:
                errors.append(f"{path}: {exc}")
        return expired, stale, errors

    def prune(self, now: float) -> list[str]:
        errors = []
        for directory in (
            self.root / "fired",
            self.root / "pending",
            self.root / HARNESS,
        ):
            if directory.exists():
                for path in directory.iterdir():
                    agent, _, stamp = path.name.rpartition("__")
                    if valid_name(agent) and STAMP.fullmatch(stamp):
                        try:
                            if path.lstat().st_mtime < now - DAY:
                                path.unlink()
                        except FileNotFoundError:
                            continue
                        except OSError as exc:
                            errors.append(f"{path}: {exc.strerror}")
        return errors

    def prune_skipped(self, now: float) -> list[str]:
        directory = self.root / SKIPPED
        try:
            paths = list(directory.iterdir())
        except FileNotFoundError:
            return []
        except OSError as exc:
            return [f"{directory}: {exc}"]
        errors = []
        for path in paths:
            agent, _, stamp = path.name.rpartition("__")
            if valid_name(agent) and STAMP.fullmatch(stamp):
                try:
                    if path.lstat().st_mtime < now - DAY:
                        path.unlink()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    errors.append(f"{path}: {exc.strerror or exc}")
        return errors
