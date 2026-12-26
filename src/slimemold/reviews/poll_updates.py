import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from slimemold.reviews.poll import (
    FAILED,
    WITHHELD,
    Event,
    Pull,
    Repo,
    Snapshot,
    branch_name,
    commit_id,
    owner_for,
    slug,
)
from slimemold.reviews.poll_delivery import TRIES
from slimemold.reviews.poll_memory import GONE, WAIT, YES, Notice, pending_notice, queued, texts
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import valid_name

NAME = "poll-updates.json"
RED, STUCK = "update-red", "update-stuck"
DAY = 24 * 3600


@dataclass(frozen=True)
class Observation:
    repo: str
    number: int
    kind: str
    head: str
    base: str | None
    readable: bool = True

    def matches(self, notice: Notice) -> bool:
        return (notice.repo, notice.number, notice.mark) == (self.repo, self.number, self.head)


@dataclass(frozen=True)
class Ledger:
    bots: tuple[str, ...] = ()
    observations: tuple[Observation, ...] = ()
    pending: tuple[Notice, ...] = ()
    told: tuple[Notice, ...] = ()
    dropped: tuple[Notice, ...] = ()


def finding(repo: str, pull: Pull, now: float) -> Observation | None:
    if pull.draft or not pull.complete or not commit_id(pull.head):
        return None
    if pull.checks in FAILED:
        kind = RED
    elif (
        pull.checks == "SUCCESS"
        and pull.auto_merge
        and pull.created is not None
        and now - pull.created >= DAY
    ):
        kind = STUCK
    else:
        return None
    return Observation(repo, pull.number, kind, pull.head, branch_name(pull.base))


def refresh(ledger: Ledger, repo: str, snapshot: Snapshot | None, now: float) -> Ledger:
    pulls = {p.number: p for p in snapshot.pulls} if snapshot else {}

    def uncertain(item: Observation) -> bool:
        pull = pulls.get(item.number)
        if pull:
            return not pull.complete or pull.checks == WITHHELD
        return snapshot is None or snapshot.truncated

    others = [o for o in ledger.observations if o.repo != repo]
    held = [
        replace(o, readable=False) for o in ledger.observations if o.repo == repo and uncertain(o)
    ]
    found = [o for p in pulls.values() if p.author in ledger.bots and (o := finding(repo, p, now))]
    return replace(ledger, observations=(*others, *held, *found))


@dataclass
class Assignment:
    owners: list[str] = field(default_factory=list)
    red_reported: bool = False


type Assignments = Mapping[tuple[str, int | None, str], Assignment]


def assignments(ledger: Ledger) -> Assignments:
    per_head: dict[tuple[str, int | None, str], Assignment] = {}
    written = set(ledger.told)
    for n in (*ledger.told, *ledger.pending, *ledger.dropped):
        entry = per_head.setdefault((n.repo, n.number, n.mark), Assignment())
        if n.to:
            entry.owners.append(n.to)
        if n.kind == RED and (n in written or n.message):
            entry.red_reported = True
    return per_head


def event_for(item: Observation, repo: Repo, known: Assignments) -> Event | None:
    assigned = known.get((item.repo, item.number, item.head), Assignment())
    if item.kind == STUCK and assigned.red_reported:
        return None
    agent = repo.lead or owner_for(repo, item.head, assigned.owners)
    return Event(item.kind, repo.slug, item.number, item.head, (agent,))


def verdict(item: Observation, snapshot: Snapshot | None, bots: Sequence[str]) -> str:
    if snapshot is None:
        return WAIT
    pull = next((p for p in snapshot.pulls if p.number == item.number), None)
    if pull is None:
        return WAIT if snapshot.truncated else GONE
    if not pull.complete or pull.checks == WITHHELD:
        return WAIT
    checks = FAILED if item.kind == RED else ("SUCCESS",)
    if pull.head != item.head or pull.draft or pull.author not in bots or pull.checks not in checks:
        return GONE
    return YES if item.readable else WAIT


def current(ledger: Ledger, bots: tuple[str, ...], repos: Sequence[Repo]) -> Ledger:
    watched = {r.slug for r in repos}
    observations = tuple(
        o for o in ledger.observations if o.repo in watched and ledger.bots == bots
    )
    return replace(ledger, bots=bots, observations=observations)


def advance(
    ledger: Ledger, repos: Sequence[Repo], snapshots: Mapping[str, Snapshot], fresh_repo: str | None
) -> tuple[Ledger, tuple[Notice, ...]]:
    watched = {r.slug: r for r in repos}
    observations = []
    due: list[Notice] = []
    valid = set()
    finished = {*ledger.told, *ledger.dropped}
    known = assignments(ledger)
    for item in ledger.observations:
        stands = verdict(item, snapshots.get(item.repo), ledger.bots)
        if stands == GONE:
            # The hourly read followed this round; its observation can be confirmed next round.
            if item.repo == fresh_repo and item.readable:
                observations.append(item)
            continue
        observations.append(item)
        event = event_for(item, watched[item.repo], known)
        if event is None:
            continue
        notice = Notice(event.to[0], event.kind, event.repo, event.number, event.mark)
        if notice in finished:
            continue
        valid.add((notice.trigger_id, notice.to))
        if stands == YES:
            due.append(notice)
    pending = tuple(n for n in ledger.pending if n.message or (n.trigger_id, n.to) in valid)
    pending = queued(pending, due)
    ready = {(n.trigger_id, n.to) for n in due}
    return replace(ledger, observations=tuple(observations), pending=pending), tuple(
        n for n in pending if not n.message and (n.trigger_id, n.to) in ready
    )


def remember(ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> Ledger:
    abandoned = [n for n in finished if n.tries >= TRIES and not n.message]
    dropped = tuple(replace(n, tries=0) for n in abandoned)
    told = tuple(replace(n, tries=0, message=None) for n in finished if n not in abandoned)
    return replace(
        ledger, pending=pending, told=(*ledger.told, *told), dropped=(*ledger.dropped, *dropped)
    )


def valid_item(repo: str, number: int | None, kind: str, head: str) -> bool:
    return (
        bool(slug(repo))
        and type(number) is int
        and number > 0
        and kind in (RED, STUCK)
        and commit_id(head)
    )


def load(path: Path) -> Ledger:
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return Ledger()
    try:
        data = json.loads(raw)
        collections = ("observations", "pending", "told", "dropped")
        if not isinstance(data, dict) or not all(
            isinstance(data.get(k), list) for k in collections
        ):
            raise ValueError
        observations = tuple(Observation(**o) for o in data["observations"])
        pending, told, dropped = (
            tuple(pending_notice(n) for n in data[k]) for k in ("pending", "told", "dropped")
        )
        if (
            data["version"] != 1
            or any(
                not valid_item(o.repo, o.number, o.kind, o.head)
                or o.base != branch_name(o.base)
                or type(o.readable) is not bool
                for o in observations
            )
            or any(
                not valid_item(n.repo, n.number, n.kind, n.mark) or not n.to or not valid_name(n.to)
                for n in (*pending, *told, *dropped)
            )
        ):
            raise ValueError
        return Ledger(texts(data["bots"]), observations, pending, told, dropped)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(f"{path}: unreadable update notices") from None


def save(path: Path, ledger: Ledger) -> None:
    replace_file(path, json.dumps({"version": 1, **asdict(ledger)}, sort_keys=True) + "\n")
