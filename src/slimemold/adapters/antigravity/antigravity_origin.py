import json
import os
import re
import stat
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from slimemold.runtime.leftover_sessions import Generation
from slimemold.spores.attempt_origin import (
    RECORD_MODE,
    OriginStart,
    require_private_directory,
    unique_fields,
)

ORIGIN_KEYS = (
    "SLIMEMOLD_ATTEMPT_ID",
    "SLIMEMOLD_LAUNCH_ID",
    "SLIMEMOLD_LAUNCH_AGENT",
    "SLIMEMOLD_ORIGIN_FILE",
)
ORIGIN_DEADLINE = "SLIMEMOLD_ORIGIN_DEADLINE"
ACK_FLAG = "--require-origin-ack"
NS_PER_SECOND = 1_000_000_000
ACK_MAX = 4096
ACK_POLL_NS = 25_000_000


@dataclass(frozen=True)
class OriginDeadline:
    unix_seconds: int
    monotonic_limit_ns: int

    @classmethod
    def until(cls, value: str) -> "OriginDeadline":
        if re.fullmatch(r"[1-9][0-9]*", value) is None:
            raise ValueError(f"{ORIGIN_DEADLINE} must be canonical positive Unix seconds")
        seconds = int(value)
        monotonic = time.monotonic_ns()
        return cls(seconds, monotonic + seconds * NS_PER_SECOND - time.time_ns())

    def remaining_ns(self) -> int:
        remaining = min(
            self.unix_seconds * NS_PER_SECOND - time.time_ns(),
            self.monotonic_limit_ns - time.monotonic_ns(),
        )
        if remaining <= 0:
            raise ValueError("Antigravity origin acknowledgement deadline expired")
        return remaining


def directory_id(info: os.stat_result) -> tuple[int, int]:
    require_private_directory(info)
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class OriginTarget:
    path: Path
    directory_id: tuple[int, int]

    @property
    def attempt(self) -> str:
        return self.path.stem

    def start(self, deadline: int) -> OriginStart:
        return OriginStart(
            self.attempt, (f"spore-{self.attempt}", "antigravity", self.attempt), deadline
        )

    @contextmanager
    def directory(self) -> Iterator[int]:
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if directory_id(os.fstat(fd)) != self.directory_id:
                raise ValueError("the Antigravity origin directory changed after launch")
            yield fd
        finally:
            os.close(fd)

    def verify_publications(self, *entries: tuple[Path, os.stat_result]) -> None:
        if directory_id(self.path.parent.lstat()) != self.directory_id or any(
            not os.path.samestat(path.lstat(), info) for path, info in entries
        ):
            raise ValueError("the Antigravity origin handoff moved")


def capture_origin(
    env: Mapping[str, str], role_file: Path, state_home: Path
) -> OriginTarget | None:
    metadata = {key: env[key] for key in ORIGIN_KEYS if key in env}
    if not metadata:
        return None
    if metadata.keys() != set(ORIGIN_KEYS):
        raise ValueError("incomplete Antigravity origin metadata")
    attempt, launch, handle, requested = (metadata[key] for key in ORIGIN_KEYS)
    if (
        re.fullmatch(r"[0-9a-f]{32}", attempt) is None
        or launch != attempt
        or handle != f"spore-{attempt}"
        or role_file.stem != handle
    ):
        raise ValueError("Antigravity origin metadata does not match the dispatched role")
    if not state_home.is_absolute():
        raise ValueError("the Antigravity clock state home must be absolute")
    clock = state_home / "slimemold/clock"
    canonical = clock.resolve(strict=True) / "attempt-origins"
    name = f"{attempt}.json"
    destination = clock / "attempt-origins" / name
    if requested not in (str(canonical / name), str(destination)):
        raise ValueError(
            "Antigravity origin file must match the configured clock state and attempt"
        )
    if canonical.resolve(strict=True) != canonical:
        raise ValueError("the Antigravity origin directory must stay in the clock state")
    return OriginTarget(destination, directory_id(canonical.lstat()))


def publish_record(directory: int, name: str, record: Mapping[str, object]) -> os.stat_result:
    temp = f".{name}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temp, flags, RECORD_MODE, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), RECORD_MODE)
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
            published = os.fstat(stream.fileno())
        os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=directory)
    os.fsync(directory)
    return published


def publish_origin(target: OriginTarget, process: Generation, conversation: str) -> None:
    attempt = target.attempt
    receipt = {
        "schema_version": 1,
        "attempt_id": attempt,
        "handle": f"spore-{attempt}",
        "harness": "antigravity",
        "launch_id": attempt,
        "process": process.wire(),
        "native_session_id": conversation,
    }
    with target.directory() as directory:
        published = publish_record(directory, target.path.name, receipt)
        target.verify_publications((target.path, published))


def require_unused(directory: int, *names: str) -> None:
    for name in names:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise ValueError("an Antigravity origin handoff file already exists")


def read_ack(directory: int, name: str, expected: str) -> os.stat_result | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != RECORD_MODE
        ):
            raise ValueError("Antigravity origin acknowledgement must be a private regular file")
        contents = stream.read(ACK_MAX + 1)
    if len(contents) > ACK_MAX:
        raise ValueError("Antigravity origin acknowledgement is too large")
    try:
        ack = json.loads(contents.decode("utf-8"), object_pairs_hook=unique_fields)
        echoed = json.dumps(ack, sort_keys=True)
    except (ValueError, RecursionError):
        raise ValueError("invalid Antigravity origin acknowledgement") from None
    if echoed != expected:
        raise ValueError("Antigravity origin acknowledgement does not match the ready record")
    return info


def wait_for_ack(target: OriginTarget, process: Generation, deadline: OriginDeadline) -> None:
    deadline.remaining_ns()
    ready_path = target.path.with_suffix(".ready.json")
    ack_path = target.path.with_suffix(".ack.json")
    agent, harness, launch = target.start(deadline.unix_seconds).key
    ready = {
        "schema_version": 1,
        "attempt_id": target.attempt,
        "handle": agent,
        "harness": harness,
        "launch_id": launch,
        "deadline": deadline.unix_seconds,
        "process": process.wire(),
        "phase_nonce": uuid4().hex,
    }
    expected = json.dumps(ready, sort_keys=True)
    with target.directory() as directory:
        require_unused(directory, target.path.name, ready_path.name, ack_path.name)
        ready_info = publish_record(directory, ready_path.name, ready)
        while True:
            deadline.remaining_ns()
            ack_info = read_ack(directory, ack_path.name, expected)
            if ack_info is not None:
                break
            time.sleep(min(deadline.remaining_ns(), ACK_POLL_NS) / NS_PER_SECOND)
        require_unused(directory, target.path.name)
        target.verify_publications((ready_path, ready_info), (ack_path, ack_info))
        deadline.remaining_ns()
