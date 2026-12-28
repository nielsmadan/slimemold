import json
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from slimemold.reviews import poll_memory, poll_updates, poll_workflows, updates
from slimemold.reviews.poll import (
    FAILED,
    PASSED,
    Repo,
    RepoMemory,
    Settings,
    Snapshot,
    branch_name,
    commit_id,
    main_recipients,
    owner_for,
    slug,
    with_claims,
)
from slimemold.reviews.poll_delivery import MORE, TRIES
from slimemold.reviews.poll_memory import Memory, Notice, pending_notice
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.journal import message_id

CONFIG = "red-reminders.toml"
NAME = "poll-red-reminders.json"
LOCK = "red-reminders.lock"
KIND = "red-reminder"
VERSION = 1
DAY = 86400
DEADLINE_RESERVE = 15.0
LEDGER_BYTES = 1024 * 1024
RED_MAIN = "red-main"
UPDATE_RED = poll_updates.RED
WORKFLOW_RED = poll_workflows.KIND
ITEM_KINDS = frozenset({RED_MAIN, UPDATE_RED, WORKFLOW_RED})

ItemKey = tuple[str, str, str]


def load_remind_days(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text)
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    days = data.get("remind_days")
    if data.keys() != {"remind_days"} or type(days) is not int or days < 1:
        raise ValueError(f"{path}: expected only remind_days, a whole number of at least 1")
    return days


@dataclass(frozen=True)
class Entry:
    kind: str
    repo: str
    item: str
    mark: str
    since: int
    last_notice_at: int
    round: int = 0

    @property
    def key(self) -> ItemKey:
        return (self.kind, self.repo, self.item)


@dataclass(frozen=True)
class Ledger:
    items: Mapping[ItemKey, Entry] = field(default_factory=dict)
    pending: tuple[Notice, ...] = ()


@dataclass(frozen=True)
class CurrentItem:
    key: ItemKey
    mark: str
    recipient: str
    what: str
    url: str
    since_hint: int | None = None
    first_notice_active: bool = False


@dataclass(frozen=True)
class View:
    remind_days: int
    watched: frozenset[str]
    red: Mapping[ItemKey, CurrentItem]
    unknown: frozenset[ItemKey] = frozenset()
    unknown_repos: Mapping[str, frozenset[str]] = field(default_factory=dict)

    def is_unknown(self, key: ItemKey) -> bool:
        kind, repo, _ = key
        return key in self.unknown or kind in self.unknown_repos.get(repo, frozenset())


@dataclass(frozen=True)
class ObservationContext:
    settings: Settings
    remind_days: int
    snapshots: Mapping[str, Snapshot]
    memory: Memory | None
    claims: poll_memory.Claims
    bots: updates.Settings | None
    updates_ledger: poll_updates.Ledger | None
    workflows_ledger: poll_workflows.Ledger | None
    update_snapshots: Mapping[str, Snapshot | None] = field(default_factory=dict)
    red_main_active: frozenset[tuple[str, str]] = frozenset()
    update_red_active: frozenset[tuple[str, int, str]] = frozenset()
    workflow_active: frozenset[tuple[str, str]] = frozenset()
    workflow_read: Mapping[str, frozenset[str]] = field(default_factory=dict)
    updates_unread: bool = False


def _days_text(days: int) -> str:
    return f"{days} day" if days == 1 else f"{days} days"


@dataclass
class _Seen:
    red: dict[ItemKey, CurrentItem] = field(default_factory=dict)
    unknown: set[ItemKey] = field(default_factory=set)
    unknown_repos: dict[str, set[str]] = field(default_factory=dict)


def _observe_red_main(
    repo: Repo, snap: Snapshot | None, ctx: ObservationContext, seen: _Seen
) -> None:
    key: ItemKey = (RED_MAIN, repo.slug, "")
    if snap is None:
        seen.unknown.add(key)
        return
    if snap.main_checks in FAILED and commit_id(snap.main):
        known_repo = ctx.memory.repos.get(repo.slug, RepoMemory()) if ctx.memory else RepoMemory()
        held_repo = replace(
            with_claims(known_repo, ctx.claims.get(repo.slug, {})),
            red_main_assigned=poll_memory.assigned(
                ctx.memory.pending if ctx.memory else (), repo, snap
            ),
        )
        recipient = main_recipients(repo, held_repo, snap)[0]
        branch = branch_name(snap.branch)
        what = f"default branch ({branch})" if branch else "default branch"
        seen.red[key] = CurrentItem(
            key=key,
            mark=snap.main,
            recipient=recipient,
            what=what,
            url=f"https://github.com/{repo.slug}/commit/{snap.main}",
            first_notice_active=(repo.slug, snap.main) in ctx.red_main_active,
        )
    elif snap.main_checks not in PASSED:
        seen.unknown.add(key)


def _observe_updates(
    repo: Repo,
    snap: Snapshot | None,
    ctx: ObservationContext,
    assigned: poll_updates.Assignments,
    seen: _Seen,
) -> None:
    if ctx.updates_unread:
        seen.unknown_repos.setdefault(repo.slug, set()).add(UPDATE_RED)
        return
    if not (ctx.bots and ctx.bots.notify):
        return
    if repo.slug in ctx.update_snapshots:
        snap = ctx.update_snapshots[repo.slug]
    if snap is None:
        seen.unknown_repos.setdefault(repo.slug, set()).add(UPDATE_RED)
        return
    if snap.truncated:
        seen.unknown_repos.setdefault(repo.slug, set()).add(UPDATE_RED)
    for pull in snap.pulls:
        if pull.author not in ctx.bots.bots or pull.draft:
            continue
        key: ItemKey = (UPDATE_RED, repo.slug, str(pull.number))
        if not pull.complete or not commit_id(pull.head):
            seen.unknown.add(key)
            continue
        if pull.checks in FAILED:
            owners = assigned.get((repo.slug, pull.number, pull.head), poll_updates.Assignment())
            recipient = repo.lead or owner_for(repo, pull.head, owners.owners)
            seen.red[key] = CurrentItem(
                key=key,
                mark=pull.head,
                recipient=recipient,
                what=f"dependency update #{pull.number}",
                url=f"https://github.com/{repo.slug}/pull/{pull.number}",
                first_notice_active=(repo.slug, pull.number, pull.head) in ctx.update_red_active,
            )
        elif pull.checks not in PASSED:
            seen.unknown.add(key)


def _observe_workflows(
    repo: Repo, snap: Snapshot | None, ctx: ObservationContext, seen: _Seen
) -> None:
    read_events = ctx.workflow_read.get(repo.slug, frozenset())
    snap_branch = branch_name(snap.branch) if snap is not None else None
    if not read_events or ctx.workflows_ledger is None or snap_branch is None:
        seen.unknown_repos.setdefault(repo.slug, set()).add(WORKFLOW_RED)
        return
    state = ctx.workflows_ledger.repos.get(repo.slug)
    if state is None or state.withheld or state.branch != snap_branch:
        seen.unknown_repos.setdefault(repo.slug, set()).add(WORKFLOW_RED)
        return
    for wf in state.failing.values():
        key: ItemKey = (WORKFLOW_RED, repo.slug, wf.key)
        if wf.event not in read_events:
            seen.unknown.add(key)
            continue
        recipient = poll_workflows.recipient_for(repo, wf.key, (wf.recipient,))
        since_hint = int(poll_workflows.parse_timestamp(wf.since))
        seen.red[key] = CurrentItem(
            key=key,
            mark=wf.mark,
            recipient=recipient,
            what=f"workflow {wf.name} ({wf.event})",
            url=wf.run_url,
            since_hint=since_hint,
            first_notice_active=not wf.told or (repo.slug, wf.mark) in ctx.workflow_active,
        )


def observe(ctx: ObservationContext) -> View:
    seen = _Seen()
    assigned = poll_updates.assignments(ctx.updates_ledger) if ctx.updates_ledger else {}
    for repo in ctx.settings.repos:
        snap = ctx.snapshots.get(repo.slug)
        _observe_red_main(repo, snap, ctx, seen)
        _observe_updates(repo, snap, ctx, assigned, seen)
        _observe_workflows(repo, snap, ctx, seen)
    return View(
        remind_days=ctx.remind_days,
        watched=frozenset(repo.slug for repo in ctx.settings.repos),
        red=seen.red,
        unknown=frozenset(seen.unknown),
        unknown_repos={r: frozenset(kinds) for r, kinds in seen.unknown_repos.items()},
    )


def notice_mark(entry: Entry, turn: int) -> str:
    return f"{entry.kind}:{entry.mark}:{turn}"


def parse_notice_mark(notice: Notice) -> tuple[ItemKey, str, int]:
    kind, sep, rest = notice.mark.partition(":")
    if not sep or kind not in ITEM_KINDS:
        raise ValueError("invalid reminder notice kind")
    mark, sep2, turn_str = rest.rpartition(":")
    if not sep2 or not mark or not turn_str.isascii() or not turn_str.isdecimal():
        raise ValueError("invalid reminder notice mark")
    turn = int(turn_str)
    if turn < 1:
        raise ValueError("invalid reminder notice round")
    if kind == RED_MAIN:
        if notice.number is not None or not commit_id(mark):
            raise ValueError("invalid red-main reminder notice")
        item = ""
    elif kind == UPDATE_RED:
        if type(notice.number) is not int or notice.number < 1 or not commit_id(mark):
            raise ValueError("invalid update-red reminder notice")
        item = str(notice.number)
    else:
        if notice.number is not None or "@" not in mark:
            raise ValueError("invalid workflow-red reminder notice")
        item = mark.rsplit("@", 1)[0]
        if not item:
            raise ValueError("invalid workflow-red reminder key")
    return (kind, notice.repo, item), mark, turn


def notice_key(notice: Notice) -> ItemKey:
    return parse_notice_mark(notice)[0]


def notice_for(entry: Entry, recipient: str) -> Notice:
    number = int(entry.item) if entry.kind == UPDATE_RED else None
    return Notice(recipient, KIND, entry.repo, number, notice_mark(entry, entry.round + 1))


def reusable(old: Notice | None, fresh: Notice) -> Notice:
    return old if old is not None and (old.to, old.mark) == (fresh.to, fresh.mark) else fresh


def _updated_entry(prev: Entry | None, current: CurrentItem, now: int) -> Entry:
    kind, repo, item = current.key
    if prev is None:
        since = current.since_hint if current.since_hint is not None else now
        return Entry(kind, repo, item, current.mark, since, now, 0)
    if prev.mark != current.mark:
        since = current.since_hint if kind == WORKFLOW_RED and current.since_hint else prev.since
        return Entry(kind, repo, item, current.mark, since, now, 0)
    if current.first_notice_active:
        return replace(prev, last_notice_at=now)
    return prev


def advance(ledger: Ledger, view: View, now: int) -> tuple[Ledger, tuple[Notice, ...]]:
    next_items: dict[ItemKey, Entry] = {}
    for key, prev in ledger.items.items():
        _, repo, _ = key
        if repo not in view.watched:
            continue
        if key in view.red:
            next_items[key] = _updated_entry(prev, view.red[key], now)
        elif view.is_unknown(key):
            next_items[key] = prev
    for key, current in view.red.items():
        if key not in next_items:
            next_items[key] = _updated_entry(None, current, now)

    unsent = {notice_key(n): n for n in ledger.pending if n.message is None}
    receipts = [n for n in ledger.pending if n.message is not None]
    receipt_keys = {notice_key(n) for n in receipts}

    period = view.remind_days * DAY
    ready_list: list[Notice] = []
    for key, current in sorted(
        view.red.items(), key=lambda pair: (next_items[pair[0]].since, pair[0])
    ):
        entry = next_items[key]
        if current.first_notice_active or key in receipt_keys:
            continue
        if now - entry.last_notice_at < period:
            continue
        ready_list.append(reusable(unsent.get(key), notice_for(entry, current.recipient)))

    ready = tuple(ready_list)
    waiting = [
        n
        for key, n in unsent.items()
        if key in next_items and key not in view.red and view.is_unknown(key)
    ]
    return Ledger(next_items, (*receipts, *waiting, *ready)), ready


def settled(
    ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice], now: int
) -> Ledger:
    if not finished:
        return replace(ledger, pending=pending)
    kept = dict(ledger.items)
    for notice in finished:
        key, mark, turn = parse_notice_mark(notice)
        entry = kept.get(key)
        if entry is not None and entry.mark == mark:
            kept[key] = replace(entry, last_notice_at=now, round=max(entry.round, turn))
    return Ledger(kept, pending)


def body(ledger: Ledger, view: View, mine: Sequence[Notice], now: int, waiting: int = 0) -> str:
    lines: list[str] = []
    for notice in mine:
        key = notice_key(notice)
        current = view.red.get(key)
        entry = ledger.items.get(key)
        if current is None or entry is None:
            lines.append(f"- {notice.repo}: {notice.mark}")
            continue
        since_date = datetime.fromtimestamp(entry.since, tz=UTC).strftime("%Y-%m-%d")
        days = max(0, (now - entry.since) // DAY)
        lines.append(
            f"- {entry.repo}: {current.what} — red since {since_date} "
            f"({_days_text(days)}) — {current.url}"
        )
    rest = [MORE.format(count=waiting)] if waiting > 0 else []
    head = f"From the clock (reminder): still red after {_days_text(view.remind_days)} or more:"
    return "\n".join([head, *lines, *rest])


def _slot_of(kind: str, item: str) -> str:
    return kind if kind == RED_MAIN else f"{kind}:{item}"


def _parse_slot(repo: str, slot: str) -> ItemKey:
    if slot == RED_MAIN:
        return (RED_MAIN, repo, "")
    kind, sep, item = slot.partition(":")
    if not sep or kind not in (UPDATE_RED, WORKFLOW_RED) or not item:
        raise ValueError("invalid reminder slot")
    if kind == UPDATE_RED and (not item.isascii() or not item.isdecimal() or int(item) < 1):
        raise ValueError("invalid update-red slot")
    return (kind, repo, item)


def _positive_int(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("expected positive integer")
    return value


def _non_negative_int(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("expected non-negative integer")
    return value


def _decode_entry(key: ItemKey, data: object) -> Entry:
    if not isinstance(data, dict) or data.keys() != {"mark", "since", "last_notice_at", "round"}:
        raise ValueError("invalid reminder entry")
    kind, repo, item = key
    mark = data["mark"]
    if not isinstance(mark, str) or not mark:
        raise ValueError("invalid reminder mark")
    if kind in (RED_MAIN, UPDATE_RED) and not commit_id(mark):
        raise ValueError("invalid commit mark")
    if kind == WORKFLOW_RED and "@" not in mark:
        raise ValueError("invalid workflow mark")
    return Entry(
        kind=kind,
        repo=repo,
        item=item,
        mark=mark,
        since=_positive_int(data["since"]),
        last_notice_at=_positive_int(data["last_notice_at"]),
        round=_non_negative_int(data["round"]),
    )


def _decode_notice(data: object) -> Notice:
    n = pending_notice(data)
    if n.message is not None:
        message_id(n.message)
    if (
        n.kind != KIND
        or n.key is not None
        or not n.to
        or not valid_name(n.to)
        or not slug(n.repo)
        or not 0 <= n.tries < TRIES
    ):
        raise ValueError("invalid reminder notice")
    parse_notice_mark(n)
    return n


def decode(data: object) -> Ledger:
    if not isinstance(data, dict) or data.keys() != {"version", "items", "pending"}:
        raise ValueError("invalid reminder ledger")
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise ValueError("invalid reminder ledger version")
    raw_items = data["items"]
    raw_pending = data["pending"]
    if not isinstance(raw_items, dict) or not isinstance(raw_pending, list):
        raise TypeError("invalid reminder ledger collections")
    items: dict[ItemKey, Entry] = {}
    for repo_slug, slots in raw_items.items():
        if not isinstance(repo_slug, str) or not slug(repo_slug) or not isinstance(slots, dict):
            raise ValueError("invalid repo in reminder ledger")
        for slot, row in slots.items():
            if not isinstance(slot, str):
                raise TypeError("invalid slot in reminder ledger")
            key = _parse_slot(repo_slug, slot)
            items[key] = _decode_entry(key, row)
    pending = tuple(_decode_notice(row) for row in raw_pending)
    return Ledger(items, pending)


def load(path: Path) -> Ledger:
    raw = read_file(path, LEDGER_BYTES)
    if raw is None:
        return Ledger()
    try:
        return decode(json.loads(raw))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError(f"{path}: unreadable record of red reminders; nothing is sent") from None


def awaits_receipt(path: Path) -> bool:
    return any(n.message is not None for n in load(path).pending)


def encode(ledger: Ledger) -> dict[str, object]:
    by_repo: dict[str, dict[str, dict[str, object]]] = {}
    for entry in sorted(ledger.items.values(), key=lambda e: (e.repo, e.kind, e.item)):
        by_repo.setdefault(entry.repo, {})[_slot_of(entry.kind, entry.item)] = {
            "mark": entry.mark,
            "since": entry.since,
            "last_notice_at": entry.last_notice_at,
            "round": entry.round,
        }
    return {
        "version": VERSION,
        "items": by_repo,
        "pending": [asdict(n) for n in ledger.pending],
    }


def save(path: Path, ledger: Ledger) -> None:
    if not ledger.pending and not ledger.items:
        path.unlink(missing_ok=True)
        return
    text = json.dumps(encode(ledger), sort_keys=True) + "\n"
    if len(text.encode()) > LEDGER_BYTES:
        raise ValueError(f"{path}: the record of red reminders exceeds its size limit")
    replace_file(path, text)
