import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from slimemold import reviewed_merges, state_file
from slimemold.poll import (
    FAILED,
    WITHHELD,
    Closed,
    Listed,
    Merge,
    Pull,
    Repo,
    Seen,
    Settings,
    Snapshot,
    changes_on_head,
    in_conflict,
    maintainer_due,
    review_due,
    waits_for_maintainer,
)
from slimemold.poll_memory import Claims, FindingTargets

NAME = "pulls.json"
VERSION = 1
SCHEMA = 1
WINDOW = 14 * 86400
CLOSED_LIMIT = 30
COMMENT_LIMIT = 300
LINE_LIMIT = 200
RUNNING = ("PENDING", "EXPECTED")
CHECKS = ("passing", "failing", "running", "none", "unknown")
OPEN = ("draft", "open")
STATES = (*OPEN, "closed", "merged")
KINDS = ("maintainer", "reviewer", "checks", "conflict", "merge", "author", "nobody", "nothing")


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
    covered_from: int | None = None


@dataclass(frozen=True, kw_only=True)
class Reading:
    settings: Settings
    seen: Mapping[str, Mapping[int, Seen]]
    claims: Claims
    finding_targets: FindingTargets
    snapshots: Mapping[str, Snapshot]
    read_at: Mapping[str, int]
    label: str | None
    now: int


def waiting_for(
    settings: Settings, repo: Repo, pull: Pull, seen: Seen, finding_to: str | None
) -> Waiting:
    agent = repo.lead or seen.agent
    finding = repo.lead or finding_to or seen.agent
    reviewer = seen.reviewer if seen.reviewer in settings.reviewers.get(agent or "", ()) else None
    rules: tuple[tuple[bool, Waiting], ...] = (
        (maintainer_due(settings, repo, pull, seen), Waiting("maintainer", settings.maintainer)),
        (bool(finding) and pull.checks in FAILED, Waiting("checks", finding)),
        (bool(finding) and in_conflict(pull, seen), Waiting("conflict", finding)),
        (bool(finding) and changes_on_head(settings, pull), Waiting("author", finding)),
        (agent is None, Waiting("nobody", None)),
        (review_due(settings, repo, pull, seen), Waiting("reviewer", reviewer)),
        (pull.checks in (*RUNNING, WITHHELD), Waiting("checks", None)),
    )
    ready = (
        not pull.draft
        and pull.mergeable == "MERGEABLE"
        and not waits_for_maintainer(settings, repo, pull, seen)
    )
    rest = Waiting("merge" if ready else "author", agent)
    return next((found for holds, found in rules if holds), rest)


def shown(value: str, limit: int | None = None) -> str:
    cleaned = "".join(char if char.isprintable() else " " for char in value)
    return cleaned if limit is None or len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def plain(value: str, limit: int | None = None) -> str:
    return shown(" ".join(shown(value).split()), limit)


def maybe(value: str | None, limit: int | None = None) -> str | None:
    return None if value is None else plain(value, limit)


def epoch(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp())


def url(slug: str, number: int) -> str:
    return f"https://github.com/{slug}/pull/{number}"


def checks(state: str | None) -> str:
    if state in FAILED:
        return "failing"
    return {"SUCCESS": "passing", None: "none", WITHHELD: "unknown"}.get(state, "running")


def reviewed(body: str | None, label: str | None) -> tuple[Answers, str | None, str | None]:
    found = reviewed_merges.summary(body, label) if label else None
    if found is None:
        return Answers(None, None), None, None
    answers, maintainer_line, look_closer_line = found
    return (
        Answers(answers.maintainer, answers.look_closer),
        shown(maintainer_line, LINE_LIMIT),
        None if look_closer_line is None else shown(look_closer_line, LINE_LIMIT),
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


def open_item(reading: Reading, repo: Repo, pull: Pull, listed: Listed, seen: Seen) -> Item:
    finding_to = reading.finding_targets.get(repo.slug, {}).get(pull.number)
    return replace(
        item(
            repo.slug,
            pull.number,
            listed,
            state="draft" if pull.draft else "open",
            agent=repo.lead or seen.agent,
            label=reading.label,
        ),
        head=pull.head,
        checks=checks(pull.checks),
        conflict={"CONFLICTING": True, "MERGEABLE": False}.get(pull.mergeable),
        waiting_for=waiting_for(reading.settings, repo, pull, seen, finding_to),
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
    current = [p for p in pulls if p.state in OPEN]
    return tuple(sorted((*current, *closed, *merged), key=lambda p: p.number, reverse=True))


def covered(snapshot: Snapshot, before: Entry | None) -> int:
    cuts = [epoch(cut) + 1 for cut in (snapshot.closed_cut_at, snapshot.merged_cut_at) if cut]
    reach = max(cuts, default=None)
    if reach is None:
        return 0
    if before is None or before.covered_from is None or before.read_at is None:
        return reach
    return before.covered_from if reach <= before.read_at else reach


def entry(reading: Reading, repo: Repo, snapshot: Snapshot, before: Entry | None) -> Entry:
    dev, label = reading.settings.dev, reading.label
    earlier = {p.number: p for p in before.pulls} if before else {}
    claimed = reading.claims.get(repo.slug, {})
    seen = reading.seen.get(repo.slug, {})

    def agent(number: int) -> str | None:
        kept = earlier.get(number)
        return repo.lead or claimed.get(number) or (kept.agent if kept else None)

    mine = [p for p in snapshot.pulls if p.author == dev]
    fresh = [
        *(
            open_item(reading, repo, p, p.listed, seen.get(p.number, Seen()))
            for p in mine
            if p.listed is not None
        ),
        *(
            closed_item(repo.slug, gone, agent(gone.number), label)
            for gone in snapshot.closed
            if gone.author == dev
        ),
        *(
            merged_item(repo.slug, m, m.listed, agent(m.number), label)
            for m in snapshot.merges
            if m.author == dev and m.listed is not None
        ),
    ]
    unique = list({p.number: p for p in reversed(fresh)}.values())
    numbers = {p.number for p in unique}
    kept = [
        p
        for number, p in earlier.items()
        if number not in numbers and p.state in ("closed", "merged")
    ]
    complete = not (snapshot.truncated or any(not p.complete for p in mine))
    pulls = recent([*unique, *kept], reading.now)
    return Entry(reading.read_at[repo.slug], complete, pulls, covered(snapshot, before))


def unlisted(reading: Reading, before: Entry) -> Entry:
    return Entry(before.read_at, False, recent(before.pulls, reading.now), before.covered_from)


def refreshed(previous: Mapping[str, Entry], reading: Reading) -> dict[str, Entry]:
    result = {}
    for repo in reading.settings.repos:
        before = previous.get(repo.slug)
        snapshot = reading.snapshots.get(repo.slug)
        if snapshot is not None and snapshot.has_listing and repo.slug in reading.read_at:
            result[repo.slug] = entry(reading, repo, snapshot, before)
        elif before is not None:
            result[repo.slug] = unlisted(reading, before)
    return result


def history_since(found: Entry, now: int) -> int | None:
    return None if found.covered_from is None else max(found.covered_from, now - WINDOW)


class Marks(TypedDict):
    stale: bool | None
    parked: Mapping[str, object] | None


Facts = Callable[[str, Entry, Item], Marks]


def unknown_facts(_slug: str, _found: Entry, _item: Item) -> Marks:
    return {"stale": None, "parked": None}


def document(
    settings: Settings,
    stored: Mapping[str, Entry],
    now: int,
    facts: Facts,
    warnings: Sequence[str],
) -> dict[str, object]:
    absent = Entry(None, False, ())
    return {
        "schema_version": SCHEMA,
        "generated_at": now,
        "maintainer": settings.maintainer,
        "warnings": list(warnings),
        "repos": [
            {
                "repo": repo.slug,
                "read_at": found.read_at,
                "complete": found.complete,
                "history_since": history_since(found, now),
                "pulls": [
                    {**asdict(p), **(facts(repo.slug, found, p) if p.state in OPEN else {})}
                    for p in recent(found.pulls, now)
                ],
            }
            for repo in settings.repos
            for found in (stored.get(repo.slug, absent),)
        ],
    }


def payload(stored: Mapping[str, Entry], dev: str, label: str | None) -> dict[str, object]:
    repos = {
        slug: {
            "read_at": e.read_at,
            "complete": e.complete,
            "covered_from": e.covered_from,
            "pulls": [asdict(p) for p in e.pulls],
        }
        for slug, e in stored.items()
    }
    return {"version": VERSION, "dev": dev, "label": label, "repos": repos}


def encode(stored: Mapping[str, Entry], dev: str, label: str | None) -> str:
    return json.dumps(payload(stored, dev, label), sort_keys=True) + "\n"


REPO = {
    "read_at": state_file.OPT_INT,
    "complete": state_file.BOOL,
    "covered_from": state_file.OPT_INT,
    "pulls": (list,),
}
LIMITS = {
    "closing_comment": COMMENT_LIMIT,
    "maintainer_text": LINE_LIMIT,
    "look_closer_text": LINE_LIMIT,
}


def valid(slug: str, data: object) -> Item:
    pull = state_file.decode_record(Item, data, printable_text=True)
    if (
        pull.number <= 0
        or pull.url != url(slug, pull.number)
        or pull.state not in STATES
        or pull.checks not in CHECKS
        or pull.waiting_for.kind not in KINDS
        or any(len(str(getattr(pull, key) or "")) > limit for key, limit in LIMITS.items())
    ):
        raise ValueError("unexpected value")
    return pull


class OtherAccount(state_file.NonDamageError):
    pass


def decode(data: object, dev: str) -> tuple[str | None, dict[str, Entry]]:
    found = state_file.exact(
        data,
        {
            "version": state_file.INT,
            "dev": state_file.STR,
            "label": state_file.OPT_STR,
            "repos": (dict,),
        },
        printable_text=True,
    )
    if found["version"] != VERSION:
        raise ValueError("unknown version")
    if found["dev"] != dev:
        raise OtherAccount("written for another account")
    result = {}
    for slug, value in found["repos"].items():
        repo = state_file.exact(value, REPO, printable_text=True)
        result[slug] = Entry(
            repo["read_at"],
            repo["complete"],
            tuple(valid(slug, p) for p in repo["pulls"]),
            repo["covered_from"],
        )
    return found["label"], result


def store(dev: str) -> state_file.StateFile[tuple[str | None, dict[str, Entry]] | None]:
    return state_file.StateFile(
        NAME,
        lambda data: decode(data, dev),
        lambda doc: None if doc is None else payload(doc[1], dev, doc[0]),
        lambda: None,
        "start-empty",
        sort_keys=True,
    )


def labelled(path: Path, dev: str) -> tuple[str | None, dict[str, Entry]] | None:
    try:
        return store(dev).read(path)
    except OtherAccount:
        raise OtherAccount(
            f"{path}: written for another account; the next poll rebuilds it"
        ) from None


def load(path: Path, dev: str) -> dict[str, Entry] | None:
    found = labelled(path, dev)
    return None if found is None else found[1]


def unanswered(found: Entry) -> Entry:
    blank = {"answers": Answers(None, None), "maintainer_text": None, "look_closer_text": None}
    return replace(found, pulls=tuple(replace(p, **blank) for p in found.pulls))  # type: ignore[arg-type]


def previous(
    path: Path, dev: str, label: str | None, report: state_file.Reporter | None = None
) -> dict[str, Entry]:
    try:
        found = store(dev).open(path, report or (lambda _exc: None))
    except OtherAccount:
        return {}
    if found is None:
        return {}
    kept_label, stored = found
    return stored if kept_label == label else {s: unanswered(e) for s, e in stored.items()}


def save(path: Path, stored: Mapping[str, Entry], dev: str, label: str | None) -> None:
    store(dev).save(path, (label, dict(stored)))
