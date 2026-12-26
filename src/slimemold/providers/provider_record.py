import errno
import json
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from slimemold.runtime.events import printable
from slimemold.runtime.files import acquire_lock, read_file, replace_file
from slimemold.runtime.layout import valid_name

NAME = "provider-out.json"
LOCK = "provider-out.lock"
VERSION = 1
LIMIT = 256 * 1024
LOCK_SECONDS = 30
UNTIL = "%Y-%m-%d %H:%M"
HELD = "provider-out"
UNREADABLE = "provider-record-unreadable"
REMEDY = (
    "Correct it, or remove it and run `slimemold sync`, which puts every agent back on its own "
    "provider."
)


@dataclass(frozen=True)
class Outage:
    until: int
    since: int
    by: str


@dataclass(frozen=True)
class Record:
    out: Mapping[str, Outage] = field(default_factory=dict)
    moved: Mapping[str, str] = field(default_factory=dict)
    waiting: Mapping[str, Sequence[str]] = field(default_factory=dict)
    returned: Sequence[str] = ()
    unfinished: bool = False

    @property
    def empty(self) -> bool:
        return not (self.out or self.moved or self.waiting or self.returned)

    def active(self, now: float) -> dict[str, Outage]:
        return {name: outage for name, outage in sorted(self.out.items()) if now < outage.until}


def valid_provider(name: object) -> bool:
    return isinstance(name, str) and name != "" and name.isprintable() and not set(name) & set(" /")


def decode_outage(value: object) -> Outage:
    if not isinstance(value, dict) or value.keys() != {"until", "since", "by"}:
        raise ValueError("unexpected entry")
    until, since, by = value["until"], value["since"], value["by"]
    if (
        type(until) is not int
        or type(since) is not int
        or not 0 <= since < until
        or not isinstance(by, str)
        or not by
        or by != printable(by)
    ):
        raise ValueError("unexpected entry")
    datetime.fromtimestamp(until)
    return Outage(until, since, by)


def table(data: Mapping[str, object], key: str) -> dict[str, object]:
    value = data.get(key)
    if isinstance(value, dict):
        return value
    raise ValueError("unexpected contents")


def decode(text: str) -> Record:
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise ValueError("written by another version of this command")
    out, moved, waiting = (table(data, key) for key in ("out", "moved", "waiting"))
    returned, unfinished = data.get("returned", []), data.get("unfinished", False)
    waits = {name: value for name, value in waiting.items() if isinstance(value, list) and value}
    named = [*out, *moved.values(), *(provider for value in waits.values() for provider in value)]
    if (
        waits.keys() != waiting.keys()
        or not all(map(valid_provider, named))
        or not isinstance(returned, list)
        or type(unfinished) is not bool
        or not all(map(valid_name, (*moved, *waiting, *returned)))
    ):
        raise ValueError("unexpected contents")
    return Record(
        {name: decode_outage(value) for name, value in out.items()},
        {name: str(provider) for name, provider in moved.items()},
        waits,
        tuple(returned),
        unfinished,
    )


def encode(record: Record) -> str:
    return json.dumps({"version": VERSION, **asdict(record)}, sort_keys=True) + "\n"


def load(directory: Path) -> Record:
    path = directory / NAME
    try:
        raw = read_file(path, LIMIT, private=True)
        return Record() if raw is None else decode(raw.decode("utf-8"))
    except (ValueError, OSError, OverflowError, RecursionError) as exc:
        raise ValueError(
            f"the record of providers that are out is unreadable ({printable(exc)}): {path}. "
            f"{REMEDY}"
        ) from None


def save(directory: Path, record: Record) -> None:
    if record.empty:
        (directory / NAME).unlink(missing_ok=True)
    else:
        replace_file(directory / NAME, encode(record), durable=True)


class Busy(ValueError):
    pass


@contextmanager
def lock(directory: Path, wait: float | None = None) -> Iterator[None]:
    fd = os.open(directory / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            acquire_lock(fd, LOCK_SECONDS if wait is None else wait)
        except BlockingIOError:
            raise Busy(f"another command is rendering from {directory}") from None
        except OSError as exc:
            if exc.errno != errno.ENOTSUP:
                raise
        yield
    finally:
        os.close(fd)


def spoken(until: int, localtime: Callable[[float], datetime] = datetime.fromtimestamp) -> str:
    return localtime(until).strftime(UNTIL)


def outages(providers: Sequence[str], out: Mapping[str, Outage]) -> str:
    return " and ".join(f"{name} is out until {spoken(out[name].until)}" for name in providers)


def waits(providers: Sequence[str], out: Mapping[str, Outage]) -> str:
    return f"it waits for its provider: {outages(providers, out)}"


def hold(directory: Path, agent: str, now: float) -> str | None:
    record = load(directory)
    providers = record.waiting.get(agent)
    if providers is None:
        return None
    active = record.active(now)
    if any(name not in active for name in providers):
        return (
            "its provider is back, and it can start once the clock has put it back; "
            "`slimemold sync` does that at once"
        )
    return waits(providers, active)
