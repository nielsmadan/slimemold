import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from slimemold import stale_pulls
from slimemold.alerts import counted
from slimemold.journal import message_id
from slimemold.layout import valid_name
from slimemold.leftover_alerts import read_file
from slimemold.poll import Repo, Settings
from slimemold.poll_delivery import LINES, MORE, TRIES
from slimemold.poll_memory import Notice, pending_notice
from slimemold.pull_list import Entry, Item, url
from slimemold.stale_pulls import SLUG, days_quiet, decode_rows, encode_rows
from slimemold.sync import replace_file

NAME = "poll-stale.json"
LOCK = "stale.lock"
KIND = "stale"
VERSION = 1
LEDGER_BYTES = 1024 * 1024
WAITS = {
    "reviewer": "waits for a review",
    "conflict": "has a conflict",
    "merge": "waits for its merge",
    "author": "waits for you",
}

Key = tuple[str, int]


@dataclass(frozen=True)
class Told:
    agent: str
    updated_at: int
    at: int
    round: int


@dataclass(frozen=True)
class Ledger:
    told: Mapping[str, Mapping[int, Told]] = field(default_factory=dict)
    pending: tuple[Notice, ...] = ()


@dataclass(frozen=True)
class Stale:
    repo: str
    agent: str
    item: Item
    days: int


@dataclass(frozen=True)
class View:
    quiet_days: int
    sure: Mapping[Key, Stale]
    unsure: frozenset[Key]
    cut: Mapping[str, frozenset[int]]

    def undecided(self, key: Key) -> bool:
        listed = self.cut.get(key[0])
        return key in self.unsure or (listed is not None and key[1] not in listed)


def subject(notice: Notice) -> Key:
    return notice.repo.lower(), notice.number or 0


def view(
    settings: Settings,
    stored: Mapping[str, Entry],
    parked: stale_pulls.Store,
    *,
    quiet_days: int,
    agent_now: Callable[[Repo, int], str | None],
) -> View:
    sure: dict[Key, Stale] = {}
    unsure: set[Key] = set()
    cut: dict[str, frozenset[int]] = {}
    for repo in settings.repos:
        found = stored.get(repo.slug, Entry(None, False, ()))
        if not found.complete:
            cut[repo.slug.lower()] = frozenset(item.number for item in found.pulls)
        for item in found.pulls:
            held = stale_pulls.find(parked, repo.slug, item.number)
            agent = agent_now(repo, item.number) if item.agent is not None else None
            if agent is None or not stale_pulls.stale(quiet_days, found, item, held):
                continue
            key = repo.slug.lower(), item.number
            if found.complete and item.checks != "unknown":
                sure[key] = Stale(repo.slug, agent, item, days_quiet(found, item))
            else:
                unsure.add(key)
    return View(quiet_days, sure, frozenset(unsure), cut)


def told(ledger: Ledger, key: Key) -> Told | None:
    return ledger.told.get(key[0], {}).get(key[1])


def is_due(last: Told | None, pull: Stale, quiet_days: int, now: int) -> bool:
    return (
        last is None
        or (last.agent, last.updated_at) != (pull.agent, pull.item.updated_at)
        or now - last.at >= quiet_days * stale_pulls.DAY
    )


def notice_for(last: Told | None, pull: Stale) -> Notice:
    updated = pull.item.updated_at
    turn = last.round + 1 if last is not None and last.updated_at == updated else 1
    return Notice(pull.agent, KIND, pull.repo, pull.item.number, f"{updated}-{turn}")


def mark_of(notice: Notice) -> tuple[int, int]:
    updated, _, turn = notice.mark.partition("-")
    if not all(part.isascii() and part.isdecimal() for part in (updated, turn)):
        raise ValueError
    return int(updated), int(turn)


def reusable(old: Notice | None, fresh: Notice) -> Notice:
    return old if old is not None and (old.to, old.mark) == (fresh.to, fresh.mark) else fresh


def advance(ledger: Ledger, seen: View, now: int) -> tuple[Ledger, tuple[Notice, ...]]:
    unsent = {subject(n): n for n in ledger.pending if n.message is None}
    receipts = [n for n in ledger.pending if n.message is not None]
    written = {(subject(n), n.to) for n in receipts}
    ready = tuple(
        reusable(unsent.get(key), notice_for(told(ledger, key), pull))
        for key, pull in sorted(
            seen.sure.items(), key=lambda pair: (pair[1].item.updated_at, pair[0])
        )
        if (key, pull.agent) not in written
        and is_due(told(ledger, key), pull, seen.quiet_days, now)
    )
    waiting = [n for key, n in unsent.items() if seen.undecided(key)]
    return Ledger(ledger.told, (*receipts, *waiting, *ready)), ready


def settled(
    ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice], now: int
) -> Ledger:
    unwritten = {n.trigger_id for n in ledger.pending if n.message is None}
    kept = {slug: dict(pulls) for slug, pulls in ledger.told.items()}
    for n in (*finished, *(n for n in pending if n.message is not None)):
        slug, number = subject(n)
        updated, turn = mark_of(n)
        row = Told(n.to or "", updated, now, turn)
        last = kept.get(slug, {}).get(number)
        settles = last is not None and replace(last, at=now) == row
        if n.trigger_id in unwritten or settles:
            kept.setdefault(slug, {})[number] = row
    return Ledger(kept, pending)


def batch(ready: Sequence[Notice], agent: str) -> tuple[tuple[Notice, ...], int]:
    mine = tuple(n for n in ready if n.to == agent)
    return mine[:LINES], len(mine[LINES:])


def waits(item: Item) -> str:
    if item.waiting_for.kind == "checks":
        return "its checks failed" if item.waiting_for.who else "its checks have not finished"
    return WAITS.get(item.waiting_for.kind, "waits for its agent")


def body(seen: View, mine: Sequence[Notice], waiting: int) -> str:
    entries = [seen.sure[subject(n)] for n in mine]
    lines = [
        f"- {found.repo}#{found.item.number}: {counted(found.days, 'day')}, "
        f"{waits(found.item)}: {url(found.repo, found.item.number)}"
        for found in entries
    ]
    rest = [MORE.format(count=waiting)] if waiting else []
    quiet = f"had no update for {counted(seen.quiet_days, 'day')} or more."
    if len(entries) == 1:
        target = url(entries[0].repo, entries[0].item.number)
        head, ask = f"this pull request has {quiet}", "Do one of these"
    else:
        target = "<url>"
        head, ask = f"these pull requests have {quiet}", "For each one, do one of these"
    park = f'slimemold pr park {target} --reason "<why it waits>"'
    return "\n".join(
        [
            f"From the clock: {head}",
            *lines,
            *rest,
            f"{ask}: continue it, park it with a reason ({park}), or close it.",
        ]
    )


def refs(notices: Sequence[Notice]) -> str:
    return ", ".join(f"{n.repo}#{n.number}" for n in notices)


def number_of(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError
    return value


def told_of(data: object) -> Told:
    if not isinstance(data, dict) or data.keys() != {"agent", "updated_at", "at", "round"}:
        raise ValueError
    if not isinstance(data["agent"], str) or not valid_name(data["agent"]):
        raise ValueError
    return Told(
        agent=data["agent"],
        updated_at=number_of(data["updated_at"]),
        at=number_of(data["at"]),
        round=number_of(data["round"]),
    )


def notice_of(data: object) -> Notice:
    n = pending_notice(data)
    mark_of(n)
    if n.message is not None:
        message_id(n.message)
    if (
        n.kind != KIND
        or n.key is not None
        or not n.to
        or not valid_name(n.to)
        or not SLUG.fullmatch(n.repo.lower())
        or not 0 <= n.tries < TRIES
    ):
        raise ValueError
    number_of(n.number)
    return n


def decode(data: object) -> Ledger:
    if not isinstance(data, dict) or data.keys() != {"version", "told", "pending"}:
        raise ValueError
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise ValueError
    if not isinstance(data["pending"], list):
        raise TypeError
    return Ledger(
        decode_rows(data["told"], told_of), tuple(notice_of(row) for row in data["pending"])
    )


def load(path: Path) -> Ledger:
    raw = read_file(path, LEDGER_BYTES)
    if raw is None:
        return Ledger()
    try:
        return decode(json.loads(raw))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError(
            f"{path}: unreadable record of stale pull requests; nothing is sent"
        ) from None


def awaits_receipt(path: Path) -> bool:
    return any(n.message is not None for n in load(path).pending)


def encode(ledger: Ledger) -> dict[str, object]:
    return {
        "version": VERSION,
        "told": encode_rows(ledger.told),
        "pending": [asdict(n) for n in ledger.pending],
    }


def save(path: Path, ledger: Ledger) -> None:
    if not ledger.pending and not any(ledger.told.values()):
        path.unlink(missing_ok=True)
        return
    text = json.dumps(encode(ledger), sort_keys=True) + "\n"
    if len(text.encode()) > LEDGER_BYTES:
        raise ValueError(f"{path}: the record of stale pull requests exceeds its size limit")
    replace_file(path, text)
