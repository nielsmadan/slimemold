import contextlib
import dataclasses
import functools
import hashlib
import json
import math
import os
import stat
import time
import types
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from slimemold.events import STATE_DAMAGED, printable
from slimemold.files import (
    ReplacedError,
    SizeLimitError,
    UnusableFileError,
    read_file,
    read_stat,
    replace_file,
)

DamageRule = Literal["stop", "start-empty"]
DEFAULT_LIMIT = 16 * 1024 * 1024
MOVE_ATTEMPTS = 1000
REASON_LIMIT = 300
STR, INT, BOOL, NONE = (str,), (int,), (bool,), (type(None),)
OPT_STR, OPT_INT, OPT_BOOL = (str, type(None)), (int, type(None)), (bool, type(None))


class NonDamageError(ValueError):
    pass


class DamagedStateError(ValueError):
    def __init__(  # noqa: PLR0913
        self,
        path: Path,
        detail: str,
        fingerprint: str,
        rule: DamageRule,
        *,
        stat_info: os.stat_result | None = None,
        moved_to: Path | None = None,
    ) -> None:
        super().__init__(f"{path}: {detail}")
        self.path, self.detail, self.fingerprint, self.rule = path, detail, fingerprint, rule
        self.stat, self.moved_to = stat_info, moved_to


Reporter = Callable[[DamagedStateError], None]


def damage_event(exc: DamagedStateError) -> dict[str, object]:
    return {
        "event": STATE_DAMAGED,
        "file": exc.path.name,
        "rule": exc.rule,
        "reason": printable(exc.detail)[:REASON_LIMIT],
        "fingerprint": exc.fingerprint,
        **({"moved_to": exc.moved_to.name} if exc.moved_to is not None else {}),
    }


def whole(value: object, *, minimum: int = 0, below: int | None = None) -> int:
    if type(value) is not int or value < minimum or (below is not None and value >= below):
        raise ValueError("unexpected integer")
    return value


def exact(
    data: object, kinds: Mapping[str, tuple[type, ...]], *, printable_text: bool = False
) -> dict[str, Any]:
    if not isinstance(data, dict) or data.keys() != kinds.keys():
        raise TypeError("unexpected shape")
    for key, value in data.items():
        if type(value) not in kinds[key] or (
            printable_text and isinstance(value, str) and not value.isprintable()
        ):
            raise TypeError(f"unexpected {key}")
    return data


@functools.lru_cache(maxsize=64)
def _fields(cls: Any) -> tuple[tuple[str, Any, bool], ...]:
    hints = typing.get_type_hints(cls)
    return tuple(
        (
            f.name,
            hints[f.name],
            f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING,
        )
        for f in dataclasses.fields(cls)
    )


def _value(hint: Any, value: object, *, printable_text: bool, partial: bool) -> Any:
    if hint is type(None):
        if value is not None:
            raise TypeError("expected null")
        return None
    if hint in (str, int, bool):
        if type(value) is not hint or (
            printable_text and isinstance(value, str) and not value.isprintable()
        ):
            raise TypeError(f"expected {hint.__name__}")
        return value
    if hint is float:
        if (
            not isinstance(value, int | float)
            or isinstance(value, bool)
            or not math.isfinite(value)
        ):
            raise TypeError("expected number")
        return value
    origin = typing.get_origin(hint)
    if origin in (types.UnionType, typing.Union):
        for arm in typing.get_args(hint):
            with contextlib.suppress(TypeError, ValueError):
                return _value(arm, value, printable_text=printable_text, partial=partial)
        raise TypeError("unexpected value type")
    if origin in (tuple, frozenset):
        args = typing.get_args(hint)
        if not isinstance(value, list) or not args:
            raise TypeError("expected list")
        items = [_value(args[0], x, printable_text=printable_text, partial=partial) for x in value]
        return tuple(items) if origin is tuple else frozenset(items)
    if dataclasses.is_dataclass(hint) and isinstance(hint, type):
        return decode_record(hint, value, printable_text=printable_text, partial=partial)
    raise TypeError(f"unsupported field type {hint!r}")


def decode_record[T](
    cls: type[T], data: object, *, printable_text: bool = False, partial: bool = False
) -> T:
    if not isinstance(data, dict):
        raise TypeError("unexpected shape")
    fields = _fields(typing.cast(Any, cls))
    names = {name for name, _, _ in fields}
    if (data.keys() - names) if partial else (data.keys() != names):
        raise TypeError("unexpected shape")
    values: dict[str, Any] = {}
    for name, hint, required in fields:
        if name not in data:
            if required:
                raise TypeError(f"missing {name}")
            continue
        values[name] = _value(hint, data[name], printable_text=printable_text, partial=partial)
    return cls(**values)


def fingerprint_of(path: Path, raw: bytes | None, info: os.stat_result | None, detail: str) -> str:
    payload = (
        raw
        if raw is not None
        else (
            f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}".encode()
            if info
            else b""
        )
    )
    return hashlib.sha256(f"{path.name}\0{detail}\0".encode() + payload).hexdigest()[:16]


def describe_error(exc: Exception) -> str:
    if isinstance(exc, UnicodeDecodeError):
        return "not valid UTF-8"
    if isinstance(exc, json.JSONDecodeError):
        return f"invalid JSON: {exc.msg}"
    if isinstance(exc, RecursionError):
        return "JSON nesting too deep"
    return str(exc) or "unexpected content"


def _marker(path: Path) -> Path:
    return path.parent / f".{path.name}.reported"


def already_reported(path: Path, fingerprint: str) -> bool:
    try:
        raw = read_file(_marker(path), 64)
    except (OSError, ValueError):
        return False
    return raw is not None and raw.decode("ascii", errors="ignore").strip() == fingerprint


def record_report(path: Path, fingerprint: str) -> None:
    with contextlib.suppress(OSError, ValueError):
        replace_file(_marker(path), fingerprint + "\n")


def clear_report(path: Path) -> None:
    with contextlib.suppress(OSError):
        _marker(path).unlink(missing_ok=True)


def _same_inode(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def move_aside(path: Path, expected: os.stat_result | None, now: float) -> Path | None:
    try:
        current = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(current.st_mode):
        raise UnusableFileError(f"not a usable {path.name}")
    if expected is not None and not _same_inode(current, expected):
        raise ReplacedError(f"{path.name} was replaced while it was read")
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d-%H%M%S")
    for n in range(MOVE_ATTEMPTS):
        candidate = path.with_name(f"{path.name}.damaged-{stamp}" + (f"-{n}" if n else ""))
        try:
            os.link(path, candidate)
        except FileNotFoundError:
            return None
        except FileExistsError:
            continue
        try:
            if not _same_inode(candidate.lstat(), current) or not _same_inode(
                path.lstat(), current
            ):
                candidate.unlink(missing_ok=True)
                raise ReplacedError(f"{path.name} was replaced while it was read")
            os.unlink(path)
        except FileNotFoundError:
            candidate.unlink(missing_ok=True)
            return None
        return candidate
    raise OSError(f"could not pick a backup name for {path.name}")


@dataclass(frozen=True)
class StateFile[T]:
    name: str
    decode: Callable[[object], T]
    encode: Callable[[T], object]
    empty: Callable[[], T]
    rule: DamageRule
    limit: int = DEFAULT_LIMIT
    private: bool = False
    durable: bool = False
    sort_keys: bool = False

    def read(self, path: Path) -> T:
        try:
            found = read_stat(path, self.limit, private=self.private)
        except SizeLimitError as exc:
            detail = str(exc)
            fp = fingerprint_of(path, None, exc.stat, detail)
            raise DamagedStateError(path, detail, fp, self.rule, stat_info=exc.stat) from None
        if found is None:
            return self.empty()
        raw, info = found
        try:
            return self.decode(json.loads(raw.decode("utf-8")))
        except (DamagedStateError, NonDamageError):
            raise
        except (
            UnicodeDecodeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
        ) as exc:
            detail = describe_error(exc)
            fp = fingerprint_of(path, raw, info, detail)
            raise DamagedStateError(path, detail, fp, self.rule, stat_info=info) from None

    def open(
        self, path: Path, report: Reporter, *, now: Callable[[], float] = time.time
    ) -> T | None:
        try:
            value = self.read(path)
        except DamagedStateError as exc:
            if self.rule == "start-empty":
                moved = move_aside(path, exc.stat, now())
                if moved is None:
                    return self.empty()
                report(
                    DamagedStateError(
                        exc.path,
                        exc.detail,
                        exc.fingerprint,
                        exc.rule,
                        stat_info=exc.stat,
                        moved_to=moved,
                    )
                )
                clear_report(path)
                return self.empty()
            if not already_reported(path, exc.fingerprint):
                report(exc)
                record_report(path, exc.fingerprint)
            return None
        clear_report(path)
        return value

    def save(self, path: Path, value: T) -> None:
        payload = self.encode(value)
        if payload is None:
            path.unlink(missing_ok=True)
            clear_report(path)
            return
        text = json.dumps(payload, sort_keys=self.sort_keys) + "\n"
        if len(text.encode("utf-8")) > self.limit:
            raise SizeLimitError(f"{path.name} exceeds its size limit")
        replace_file(path, text, durable=self.durable)
        clear_report(path)
