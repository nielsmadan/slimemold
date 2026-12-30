import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from slimemold.scheduler.clock_io import JSON
from slimemold.spores.attempt_origin import unique_fields

MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class Cursor:
    path: Path
    device: int
    inode: int
    length: int
    digest: str


@dataclass(frozen=True)
class Snapshot:
    path: Path
    device: int
    inode: int
    data: bytes

    def cursor(self) -> Cursor:
        return Cursor(
            self.path, self.device, self.inode, len(self.data), sha256(self.data).hexdigest()
        )

    def suffix(self, cursor: Cursor) -> bytes | None:
        if (
            (self.path, self.device, self.inode) != (cursor.path, cursor.device, cursor.inode)
            or len(self.data) < cursor.length
            or sha256(self.data[: cursor.length]).hexdigest() != cursor.digest
        ):
            return None
        return self.data[cursor.length :]


def transcript_path(app_home: Path, session: str) -> Path:
    return (
        app_home
        / ".gemini/antigravity-cli/brain"
        / session
        / ".system_generated/logs/transcript_full.jsonl"
    )


def snapshot(path: Path) -> Snapshot | None:
    try:
        if path.resolve(strict=True) != path:
            return None
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_BYTES:
                return None
            data = stream.read(before.st_size + 1)
            after = os.fstat(stream.fileno())
        if (
            fingerprint(before) != fingerprint(after)
            or len(data) != before.st_size
            or not data.endswith(b"\n")
            or path.resolve(strict=True) != path
            or fingerprint(path.lstat()) != fingerprint(after)
        ):
            return None
        return Snapshot(path, after.st_dev, after.st_ino, data)
    except (OSError, RuntimeError, ValueError):
        return None


def fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def record(line: bytes) -> JSON:
    row = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(row, dict):
        raise TypeError("bad native transcript row")
    return row


def finished_non_user_row(row: JSON) -> bool:
    kind, source = row.get("type"), row.get("source")
    return (
        isinstance(kind, str)
        and kind != "USER_INPUT"
        and isinstance(source, str)
        and source != "USER_EXPLICIT"
        and (
            row.get("status") == "DONE"
            or (kind, source, row.get("status")) == ("GENERIC", "MODEL", "ERROR")
        )
    )


def completed(row: JSON, kind: str, source: str) -> bool:
    return (row.get("type"), row.get("source"), row.get("status")) == (kind, source, "DONE")


def finished_input(row: JSON) -> bool:
    return completed(row, "USER_INPUT", "USER_EXPLICIT")


def completed_reply(
    tail: bytes | None, envelope: str, *, queued_messages: bool = False
) -> str | None:
    if tail is None or not tail.endswith(b"\n"):
        return None
    try:
        *prelude, user_line, model_line, _ = tail.rsplit(b"\n", 3)
        before = [record(line) for line in BytesIO(prelude[0])] if prelude else []
        if not all(
            finished_non_user_row(row) or (queued_messages and finished_input(row))
            for row in before
        ):
            return None
        user, model = record(user_line), record(model_line)
    except (TypeError, ValueError, RecursionError):
        return None
    content, reply = user.get("content"), model.get("content")
    if (
        finished_input(user)
        and isinstance(content, str)
        and matching_request(content, envelope, bellhop_waiting=queued_messages)
        and completed(model, "PLANNER_RESPONSE", "MODEL")
        and "tool_calls" not in model
        and isinstance(reply, str)
    ):
        return reply.rstrip("\r\n")
    return None


def last_row_at(tail: bytes) -> float | None:
    try:
        created = datetime.fromisoformat(str(record(tail.splitlines()[-1])["created_at"]))
    except (IndexError, KeyError, TypeError, ValueError, RecursionError):
        return None
    return created.timestamp() if created.tzinfo is not None else None


def matching_request(content: str, envelope: str, *, bellhop_waiting: bool) -> bool:
    prefix = f"<USER_REQUEST>\n{envelope}"
    if not content.startswith(prefix):
        return False
    tail = content[len(prefix) :]
    if bellhop_waiting:
        tail = re.sub(
            r"^\n\(bellhop: [1-9][0-9]* more waiting; run `bellhop inbox`\)", "", tail, count=1
        )
    return tail == "\n</USER_REQUEST>" or (
        tail.startswith("\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n")
        and tail.rstrip("\n").endswith("</ADDITIONAL_METADATA>")
    )
