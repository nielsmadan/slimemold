import contextlib
import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.files import read_file
from slimemold.runtime.layout import valid_name

CONFIG = "tasks.toml"
LIMIT = 1024 * 1024
SECONDS = 5
REAP_SECONDS = 0.1
KEY = re.compile(r"[A-Z][A-Z0-9]{0,15}-[0-9]{1,10}")
TAG = re.compile(r"[a-z][a-z0-9_-]{0,23}")
DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Settings:
    command: tuple[str, ...]
    field: str
    recipients: dict[str, str]
    triage: str
    tags: frozenset[str]
    fingerprint: str


EXPECTED = (
    "expected only list_command as a list of text, area_field as text, recipients as a table "
    "of agent names, triage_recipient as an agent name and allowed_tags as a list of tags"
)


def argv(value: object, problem: str = "invalid task settings") -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(s, str) and "\x00" not in s for s in value)
        or not value[0]
    ):
        raise ValueError(problem)
    return tuple(value)


def settings(path: Path) -> Settings | None:
    raw = read_file(path, 48 * 1024, follow=True)
    if raw is None:
        return None
    data = tomllib.loads(raw.decode())
    keys = ("list_command", "area_field", "recipients", "triage_recipient", "allowed_tags")
    command, field, routes, triage, tags = (data.get(k) for k in keys)
    if (
        data.keys() != set(keys)
        or not isinstance(field, str)
        or not field
        or not isinstance(routes, dict)
        or not all(isinstance(v, str) and valid_name(v) for v in routes.values())
        or not isinstance(triage, str)
        or not valid_name(triage)
        or not isinstance(tags, list)
        or not all(isinstance(t, str) and TAG.fullmatch(t) for t in tags)
    ):
        raise ValueError(EXPECTED)
    return Settings(
        argv(command, EXPECTED),
        field,
        routes,
        triage,
        frozenset(tags),
        hashlib.sha256(raw).hexdigest(),
    )


class ReadError(ValueError):
    pass


def output(command: tuple[str, ...], env: Mapping[str, str]) -> bytes:
    until = time.monotonic() + SECONDS - REAP_SECONDS
    child = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={k: env[k] for k in ("PATH", "HOME", "LANG") if k in env},
        start_new_session=True,
    )
    try:
        if child.stdout is None:
            raise ReadError("stdout unavailable")
        with child.stdout, selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            data = bytearray()
            while True:
                left = until - time.monotonic()
                if left <= 0 or not selector.select(left):
                    raise ReadError("list timeout")
                part = os.read(child.stdout.fileno(), min(65536, LIMIT + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
                if len(data) > LIMIT:
                    raise ReadError("list output too large")
        status = child.wait(timeout=max(0, until - time.monotonic()))
        if status:
            raise ReadError(f"list exited with status {status}")
        return bytes(data)
    except subprocess.TimeoutExpired:
        raise ReadError("list timeout") from None
    finally:
        if child.returncode is None:
            # Darwin returns EPERM when signaling a zombie-only process group.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=REAP_SECONDS)


@dataclass(frozen=True)
class Item:
    uid: str
    to: str
    key: str | None
    tags: tuple[str, ...]


def project(row: object, config: Settings) -> Item:
    if not isinstance(row, dict):
        raise TypeError
    uid, key = row.get("uid"), row.get("key")
    if not isinstance(uid, str) or not uid.strip() or not isinstance(key, str) or not key.strip():
        raise ValueError
    fields, tags = row.get("fields", {}), row.get("tags", [])
    if not isinstance(fields, dict) or not isinstance(tags, list):
        raise TypeError
    area = fields.get(config.field)
    to = config.recipients.get(area, config.triage) if isinstance(area, str) else config.triage
    digest = hashlib.sha256(uid.encode()).hexdigest()
    if not KEY.fullmatch(key):
        return Item(digest, to, None, ())
    safe = tuple(sorted({tag for tag in tags if isinstance(tag, str) and tag in config.tags}))
    return Item(digest, to, key, safe)


def invalid_number(_: str) -> None:
    raise ValueError


def rows(command: tuple[str, ...], env: Mapping[str, str]) -> list[object]:
    try:
        raw = output(command, env)
    except OSError:
        raise ReadError("list command unavailable") from None
    try:
        doc = json.loads(raw.decode(), parse_constant=invalid_number)
        if (
            not isinstance(doc, dict)
            or type(doc.get("schema_version")) is not int
            or doc["schema_version"] != 1
            or not isinstance(tasks := doc.get("tasks"), list)
        ):
            raise ValueError
        return tasks
    except (TypeError, ValueError, RecursionError):
        raise ReadError("invalid list output") from None


def read(config: Settings, env: Mapping[str, str]) -> dict[str, Item]:
    tasks = rows(config.command, env)
    try:
        items: dict[str, Item] = {}
        for row in tasks:
            item = project(row, config)
            if items.setdefault(item.uid, item) != item:
                raise ValueError
        return items
    except (TypeError, ValueError, RecursionError):
        raise ReadError("invalid list output") from None
