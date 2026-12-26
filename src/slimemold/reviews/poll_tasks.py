import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from slimemold.reviews import task_list
from slimemold.reviews.poll_delivery import DONE, FAILED, LINES, TRIES
from slimemold.reviews.task_list import Item
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.journal import message_id

NAME = "poll-tasks.json"
ATTEMPT = "poll-tasks-read"
INTERVAL = 600
BODY_BYTES = 60 * 1024
HEADER_BYTES = 128
LIMIT = 16 * 1024 * 1024


@dataclass(frozen=True)
class Entry(Item):
    status: str = "pending"
    tries: int = 0
    message: str | None = None


@dataclass(frozen=True)
class Ledger:
    read_at: int = 0
    config: str = ""
    entries: tuple[Entry, ...] = ()
    receipt_first: bool = False


def reconcile(old: Ledger, items: Mapping[str, Item], config: str, now: int) -> Ledger:
    entries = []
    retained = set()
    for entry in old.entries:
        item = items.get(entry.uid)
        if entry.status == "receipt":
            entries.append(entry)
        elif item and (
            item.to == entry.to or entry.message or entry.status in {"told", "exhausted"}
        ):
            retained.add((entry.uid, entry.to))
            entries.append(
                replace(entry, key=item.key, tags=item.tags)
                if entry.status == "pending" and not entry.message
                else entry
            )
        elif entry.message:
            entries.append(replace(entry, status="receipt", key=None, tags=()))
    entries.extend(
        Entry(item.uid, item.to, item.key, item.tags)
        for item in items.values()
        if (item.uid, item.to) not in retained
    )
    return Ledger(now, config, tuple(entries), old.receipt_first)


def batches(ledger: Ledger) -> dict[str, list[Entry]]:
    groups: dict[str, list[Entry]] = defaultdict(list)
    sizes: dict[str, int] = defaultdict(int)
    for entry in ledger.entries:
        if entry.status != "pending" or entry.message:
            continue
        batch = groups[entry.to]
        if len(batch) == LINES:
            continue
        size = len(entry.key or "") + 3 + sum(len(t) + 3 for t in entry.tags)
        if size > BODY_BYTES - HEADER_BYTES:
            raise task_list.ReadError(f"{NAME} contains oversized entry")
        sizes[entry.to] += size
        if sizes[entry.to] <= BODY_BYTES - HEADER_BYTES:
            batch.append(entry)
    return groups


def receipts(ledger: Ledger) -> dict[tuple[str, str], list[Entry]]:
    groups: dict[tuple[str, str], list[Entry]] = defaultdict(list)
    for entry in ledger.entries:
        if entry.message:
            groups[entry.to, entry.message].append(entry)
    return groups


def body(batch: Sequence[Entry]) -> str:
    lines = ["Tasks waiting to be taken:"]
    lines.extend(" ".join((f"- {e.key}", *(f"[{tag}]" for tag in e.tags))) for e in batch if e.key)
    if unnamed := sum(e.key is None for e in batch):
        lines.append(f"Tasks that could not be named: {unnamed}")
    return "\n".join(lines)


def settle(ledger: Ledger, batch: Sequence[Entry], state: str, message: str | None) -> Ledger:
    selected = set(batch)
    entries = []
    for e in ledger.entries:
        if e not in selected:
            entries.append(e)
            continue
        tries = e.tries + (state == FAILED)
        if state == DONE or tries >= TRIES:
            if e.status != "receipt":
                entries.append(
                    Entry(e.uid, e.to, None, (), "told" if state == DONE else "exhausted")
                )
        else:
            entries.append(replace(e, tries=tries, message=message))
    return replace(ledger, entries=tuple(entries))


def decode_entry(data: dict[str, object]) -> Entry:
    tags = data["tags"]
    if not isinstance(tags, list) or not all(
        isinstance(t, str) and task_list.TAG.fullmatch(t) for t in tags
    ):
        raise ValueError
    entry = Entry(**{**data, "tags": tuple(tags)})  # type: ignore[arg-type]
    if (
        not task_list.DIGEST.fullmatch(entry.uid)
        or not valid_name(entry.to)
        or (entry.key is not None and not task_list.KEY.fullmatch(entry.key))
        or entry.status not in {"pending", "receipt", "told", "exhausted"}
        or type(entry.tries) is not int
        or not 0 <= entry.tries < TRIES
        or (entry.status == "receipt" and entry.message is None)
        or (entry.status in {"told", "exhausted"} and entry.message is not None)
    ):
        raise ValueError
    if entry.message is not None:
        message_id(entry.message)
    return entry


def load(path: Path) -> Ledger:
    try:
        raw = read_file(path, LIMIT)
        if raw is None:
            return Ledger()
        data = json.loads(raw)
        if (
            data.keys() != {"version", "read_at", "config", "entries", "closed", "receipt_first"}
            or type(data["version"]) is not int
            or data["version"] != 1
            or type(data["receipt_first"]) is not bool
            or type(data["read_at"]) is not int
            or not task_list.DIGEST.fullmatch(data["config"])
            or not isinstance(data["entries"], list)
            or not isinstance(data["closed"], dict)
        ):
            raise ValueError
        entries = [decode_entry(e) for e in data["entries"]]
        for uid, groups in data["closed"].items():
            if (
                not task_list.DIGEST.fullmatch(uid)
                or not isinstance(groups, dict)
                or groups.keys() - {"exhausted", "told"}
            ):
                raise ValueError
            for status, names in groups.items():
                if not isinstance(names, list) or not all(
                    isinstance(n, str) and valid_name(n) for n in names
                ):
                    raise ValueError
                entries.extend(Entry(uid, to, None, (), status) for to in names)
        pairs = [(e.uid, e.to) for e in entries if e.status != "receipt"]
        if len(set(pairs)) != len(pairs):
            raise ValueError
        return Ledger(data["read_at"], data["config"], tuple(entries), data["receipt_first"])
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OSError):
        raise task_list.ReadError(f"{NAME} unreadable") from None


def save(path: Path, ledger: Ledger) -> None:
    closed: dict[str, dict[str, list[str]]] = {}
    pending = []
    for entry in ledger.entries:
        if entry.status in {"told", "exhausted"}:
            closed.setdefault(entry.uid, {}).setdefault(entry.status, []).append(entry.to)
        else:
            pending.append(vars(entry))
    data = (
        json.dumps(
            {
                "version": 1,
                "read_at": ledger.read_at,
                "config": ledger.config,
                "entries": pending,
                "closed": closed,
                "receipt_first": ledger.receipt_first,
            },
            separators=(",", ":"),
        )
        + "\n"
    )
    if len(data) > LIMIT:
        raise task_list.ReadError(f"{NAME} exceeds size limit")
    replace_file(path, data, durable=True)


def last_attempt(directory: Path) -> int | None:
    try:
        raw = read_file(directory / ATTEMPT, 32)
        return int(raw) if raw is not None else None
    except (ValueError, OSError):
        raise task_list.ReadError(f"{ATTEMPT} unreadable") from None


def reserve(directory: Path, now: int) -> None:
    replace_file(directory / ATTEMPT, str(now), durable=True)
