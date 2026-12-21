import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from slimemold import reviewed_merges
from slimemold.poll import (
    CHANGES,
    FAILED,
    Closed,
    Listed,
    Merge,
    Pull,
    Repo,
    Seen,
    Settings,
    Snapshot,
    decided_on_head,
    involves_maintainer,
    review_by,
    steward_first,
    waits_for_maintainer,
)
from slimemold.sync import replace_file

NAME = "pulls.json"
VERSION = 1
SCHEMA = 1
WINDOW = 14 * 86400
CLOSED_LIMIT = 30
COMMENT_LIMIT = 300
LINE_LIMIT = 200
RUNNING = ("PENDING", "EXPECTED")
CHECKS = ("passing", "failing", "running", "none")
STATES = ("draft", "open", "closed", "merged")
KINDS = ("maintainer", "reviewer", "checks", "conflict", "author", "nobody", "nothing")
Claims = Mapping[str, Mapping[int, str | None]]


@dataclass(frozen=True)
class Answers:
    maintainer: bool | None
    look_closer: bool | None


@dataclass(frozen=True)
class Waiting:
    kind: str
    who: str | None


@dataclass(frozen=True)
class Item:
    number: int
    url: str
    title: str
    state: str
    agent: str | None
    head: str | None
    checks: str
    conflict: bool | None
    created_at: int
    updated_at: int
    closed_at: int | None
    closed_by: str | None
    closing_comment: str | None
    merged_at: int | None
    merged_by: str | None
    answers: Answers
    maintainer_text: str | None
    look_closer_text: str | None
    waiting_for: Waiting


@dataclass(frozen=True)
class Entry:
    read_at: int | None
    complete: bool
    pulls: tuple[Item, ...]


@dataclass(frozen=True)
class Reading:
    settings: Settings
    seen: Mapping[str, Mapping[int, Seen]]
    claims: Claims
    finding_targets: Claims
    snapshots: Mapping[str, Snapshot]
    read_at: Mapping[str, int]
    label: str | None
    now: int


def waiting_for(
    settings: Settings, repo: Repo, pull: Pull, seen: Seen, finding_to: str | None
) -> tuple[str, str | None]:
    agent = repo.lead or seen.agent
    finding = repo.lead or finding_to or seen.agent
    steward, maintainer = review_by(pull, settings.review), review_by(pull, settings.maintainer)
    changes = any(
        review is not None and review.state == CHANGES and review.commit == pull.head
        for review in (steward, maintainer)
    )
    review_due = (
        steward_first(repo, involves_maintainer(settings, repo, pull, seen))
        and not pull.draft
        and pull.checks not in FAILED
        and not decided_on_head(pull, steward)
    )
    reviewer = seen.reviewer if seen.reviewer in settings.reviewers.get(agent or "", ()) else None
    rules: tuple[tuple[bool, tuple[str, str | None]], ...] = (
        (waits_for_maintainer(settings, repo, pull, seen), ("maintainer", settings.maintainer)),
        (bool(finding) and pull.checks in FAILED, ("checks", finding)),
        (bool(finding) and pull.mergeable == "CONFLICTING", ("conflict", finding)),
        (bool(finding) and changes, ("author", finding)),
        (agent is None, ("nobody", None)),
        (review_due, ("reviewer", reviewer)),
        (pull.checks in RUNNING, ("checks", None)),
    )
    return next((found for holds, found in rules if holds), ("author", agent))


def printable(value: str, limit: int | None = None) -> str:
    shown = "".join(char if char.isprintable() else " " for char in value)
    return shown if limit is None or len(shown) <= limit else shown[: limit - 1] + "…"


def plain(value: str, limit: int | None = None) -> str:
    return printable(" ".join(printable(value).split()), limit)


def maybe(value: str | None, limit: int | None = None) -> str | None:
    return None if value is None else plain(value, limit)


def epoch(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp())


def url(slug: str, number: int) -> str:
    return f"https://github.com/{slug}/pull/{number}"


def checks(state: str | None) -> str:
    if state in FAILED:
        return "failing"
    return {"SUCCESS": "passing", None: "none"}.get(state, "running")


def reviewed(body: str | None, label: str | None) -> tuple[Answers, str | None, str | None]:
    answers = reviewed_merges.answers(body, label) if label else None
    lines = reviewed_merges.texts(body, label) if label else None
    return (
        Answers(answers.maintainer, answers.look_closer) if answers else Answers(None, None),
        printable(lines[0], LINE_LIMIT) if lines else None,
        printable(lines[1], LINE_LIMIT) if lines else None,
    )


def item(  # noqa: PLR0913
    slug: str, number: int, listed: Listed, *, state: str, agent: str | None, label: str | None
) -> Item:
    answers, maintainer_text, look_closer_text = reviewed(listed.body, label)
    return Item(
        number=number,
        url=url(slug, number),
        title=plain(listed.title),
        state=state,
        agent=agent,
        head=listed.head,
        checks="none",
        conflict=None,
        created_at=epoch(listed.created),
        updated_at=epoch(listed.updated),
        closed_at=None if listed.closed is None else epoch(listed.closed),
        closed_by=None,
        closing_comment=None,
        merged_at=None,
        merged_by=None,
        answers=answers,
        maintainer_text=maintainer_text,
        look_closer_text=look_closer_text,
        waiting_for=Waiting("nothing", None),
    )


def open_item(found: Reading, repo: Repo, pull: Pull, listed: Listed, seen: Seen) -> Item:
    finding_to = found.finding_targets.get(repo.slug, {}).get(pull.number)
    kind, who = waiting_for(found.settings, repo, pull, seen, finding_to)
    return replace(
        item(
            repo.slug,
            pull.number,
            listed,
            state="draft" if pull.draft else "open",
            agent=repo.lead or seen.agent,
            label=found.label,
        ),
        head=pull.head,
        checks=checks(pull.checks),
        conflict={"CONFLICTING": True, "MERGEABLE": False}.get(pull.mergeable),
        waiting_for=Waiting(kind, who),
    )


def closed_item(slug: str, gone: Closed, agent: str | None, label: str | None) -> Item:
    return replace(
        item(slug, gone.number, gone.listed, state="closed", agent=agent, label=label),
        closed_by=maybe(gone.listed.closed_by),
        closing_comment=maybe(gone.listed.comment, COMMENT_LIMIT),
    )


def merged_item(
    slug: str, merge: Merge, listed: Listed, agent: str | None, label: str | None
) -> Item:
    return replace(
        item(slug, merge.number, listed, state="merged", agent=agent, label=label),
        merged_at=epoch(merge.at),
        merged_by=maybe(listed.merged_by),
    )


def recent(pulls: Sequence[Item], now: int) -> tuple[Item, ...]:
    since = now - WINDOW
    closed = sorted(
        (p for p in pulls if p.state == "closed" and (p.closed_at or 0) >= since),
        key=lambda p: (p.closed_at or 0, p.number),
        reverse=True,
    )[:CLOSED_LIMIT]
    merged = [p for p in pulls if p.state == "merged" and (p.merged_at or 0) >= since]
    current = [p for p in pulls if p.state in ("draft", "open")]
    return tuple(sorted((*current, *closed, *merged), key=lambda p: p.number, reverse=True))


def within(moment: str | None, now: int) -> bool:
    return moment is not None and epoch(moment) >= now - WINDOW


def entry(found: Reading, repo: Repo, snapshot: Snapshot, before: Entry | None) -> Entry:
    dev, label = found.settings.dev, found.label
    earlier = {p.number: p for p in before.pulls} if before else {}
    claimed = found.claims.get(repo.slug, {})
    seen = found.seen.get(repo.slug, {})

    def agent(number: int) -> str | None:
        kept = earlier.get(number)
        return repo.lead or claimed.get(number) or (kept.agent if kept else None)

    mine = [p for p in snapshot.pulls if p.author == dev]
    opened = [
        open_item(found, repo, p, p.listed, seen.get(p.number, Seen()))
        for p in mine
        if p.listed is not None
    ]
    closed = [
        closed_item(repo.slug, gone, agent(gone.number), label)
        for gone in snapshot.closed
        if gone.author == dev
    ]
    merged = [
        merged_item(repo.slug, m, m.listed, agent(m.number), label)
        for m in snapshot.merges
        if m.author == dev and m.listed is not None
    ]
    fresh = {p.number for p in (*opened, *closed, *merged)}
    kept = [
        p
        for number, p in earlier.items()
        if number not in fresh and p.state in ("closed", "merged")
    ]
    first_cut = before is None and (
        within(snapshot.closed_more, found.now) or within(snapshot.merged_more, found.now)
    )
    cut = (
        snapshot.truncated or snapshot.merges_cut or first_cut or any(not p.complete for p in mine)
    )
    pulls = recent([*opened, *closed, *merged, *kept], found.now)
    return Entry(found.read_at[repo.slug], not cut, pulls)


def refreshed(previous: Mapping[str, Entry], found: Reading) -> dict[str, Entry]:
    result = {}
    for repo in found.settings.repos:
        before = previous.get(repo.slug)
        snapshot = found.snapshots.get(repo.slug)
        if snapshot is not None and snapshot.listed and repo.slug in found.read_at:
            result[repo.slug] = entry(found, repo, snapshot, before)
        elif before is not None:
            result[repo.slug] = Entry(before.read_at, False, recent(before.pulls, found.now))
    return result


def document(settings: Settings, stored: Mapping[str, Entry], now: int) -> dict[str, object]:
    absent = Entry(None, False, ())
    return {
        "schema_version": SCHEMA,
        "generated_at": now,
        "maintainer": settings.maintainer,
        "warnings": [],
        "repos": [
            {
                "repo": repo.slug,
                "read_at": found.read_at,
                "complete": found.complete,
                "pulls": [asdict(p) for p in found.pulls],
            }
            for repo in settings.repos
            for found in (stored.get(repo.slug, absent),)
        ],
    }


def encode(stored: Mapping[str, Entry]) -> str:
    repos = {
        slug: {"read_at": e.read_at, "complete": e.complete, "pulls": [asdict(p) for p in e.pulls]}
        for slug, e in stored.items()
    }
    return json.dumps({"version": VERSION, "repos": repos}, sort_keys=True) + "\n"


TEXT, NUMBER, FLAG, NONE = (str,), (int,), (bool,), (type(None),)
FIELDS: Mapping[str, tuple[type, ...]] = {
    "number": NUMBER,
    "url": TEXT,
    "title": TEXT,
    "state": TEXT,
    "agent": TEXT + NONE,
    "head": TEXT + NONE,
    "checks": TEXT,
    "conflict": FLAG + NONE,
    "created_at": NUMBER,
    "updated_at": NUMBER,
    "closed_at": NUMBER + NONE,
    "closed_by": TEXT + NONE,
    "closing_comment": TEXT + NONE,
    "merged_at": NUMBER + NONE,
    "merged_by": TEXT + NONE,
    "answers": (dict,),
    "maintainer_text": TEXT + NONE,
    "look_closer_text": TEXT + NONE,
    "waiting_for": (dict,),
}


def shaped(data: object, kinds: Mapping[str, tuple[type, ...]]) -> dict[str, object]:
    if not isinstance(data, dict) or data.keys() != kinds.keys():
        raise TypeError("unexpected shape")
    for key, value in data.items():
        if type(value) not in kinds[key] or (isinstance(value, str) and not value.isprintable()):
            raise TypeError(f"unexpected {key}")
    return data


def valid(data: object) -> Item:
    fields = shaped(data, FIELDS)
    answers = shaped(fields["answers"], {"maintainer": FLAG + NONE, "look_closer": FLAG + NONE})
    waiting = shaped(fields["waiting_for"], {"kind": TEXT, "who": TEXT + NONE})
    pull = Item(**{**fields, "answers": Answers(**answers), "waiting_for": Waiting(**waiting)})  # type: ignore[arg-type]
    if (
        pull.state not in STATES
        or pull.checks not in CHECKS
        or pull.waiting_for.kind not in KINDS
        or pull.number <= 0
    ):
        raise ValueError("unexpected value")
    return pull


def decode(data: object) -> dict[str, Entry]:
    found = shaped(data, {"version": NUMBER, "repos": (dict,)})
    if found["version"] != VERSION:
        raise ValueError("unknown version")
    result = {}
    for slug, value in found["repos"].items():  # type: ignore[attr-defined]
        repo = shaped(value, {"read_at": NUMBER + NONE, "complete": FLAG, "pulls": (list,)})
        result[slug] = Entry(
            repo["read_at"],  # type: ignore[arg-type]
            repo["complete"],  # type: ignore[arg-type]
            tuple(valid(p) for p in repo["pulls"]),  # type: ignore[attr-defined]
        )
    return result


def read(path: Path) -> dict[str, Entry]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(f"{path}: no pull request list yet; the poll writes it") from None
    try:
        return decode(json.loads(text))
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise ValueError(f"{path}: unreadable pull request list") from None


def previous(path: Path) -> dict[str, Entry]:
    try:
        return read(path)
    except (ValueError, OSError):
        return {}


def save(path: Path, stored: Mapping[str, Entry]) -> None:
    replace_file(path, encode(stored))
