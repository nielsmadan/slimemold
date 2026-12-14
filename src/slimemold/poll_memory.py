import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from slimemold.poll import Event, Repo, RepoMemory, Seen, Settings, Snapshot, observe, with_claims
from slimemold.sync import replace_file

NAME = "poll.json"
VERSION = 1
OUTAGE = 3600
TEXT, FLAG, COUNT = (str,), (bool,), (int,)
MAYBE_TEXT, MAYBE_COUNT = (str, type(None)), (int, type(None))
SEEN = {
    "agent": MAYBE_TEXT,
    "reviewer": MAYBE_TEXT,
    "review_head": MAYBE_TEXT,
    "red_head": MAYBE_TEXT,
    "conflicted": FLAG,
    "answered": (list,),
    "niels_head": MAYBE_TEXT,
    "niels_rounds": COUNT,
    "niels": FLAG,
    "niels_asked": FLAG,
    "niels_renewed": FLAG,
    "unclaimed": COUNT,
}
NOTICE = {
    "to": MAYBE_TEXT,
    "kind": TEXT,
    "repo": TEXT,
    "number": MAYBE_COUNT,
    "mark": TEXT,
    "key": MAYBE_TEXT,
    "tries": COUNT,
}
REPO = {"red_main": MAYBE_TEXT, "merged_at": TEXT, "pulls": (dict,)}
MEMORY = {
    "version": COUNT,
    "repos": (dict,),
    "turns": (dict,),
    "pending": (list,),
    "resume": MAYBE_TEXT,
    "unreachable_since": MAYBE_COUNT,
    "outage_told": FLAG,
}
Claims = Mapping[str, Mapping[int, str]]
Line = dict[str, object]


@dataclass(frozen=True)
class Notice:
    to: str | None
    kind: str
    repo: str
    number: int | None
    mark: str
    key: str | None = None
    tries: int = 0

    @property
    def trigger_id(self) -> str:
        return Event(self.kind, self.repo, self.number, self.mark).trigger_id


@dataclass(frozen=True)
class Memory:
    repos: Mapping[str, RepoMemory] = field(default_factory=dict)
    turns: Mapping[str, int] = field(default_factory=dict)
    pending: tuple[Notice, ...] = ()
    resume: str | None = None
    unreachable_since: int | None = None
    outage_told: bool = False


@dataclass(frozen=True)
class Reader:
    read: Callable[[Repo, str | None], Snapshot]
    unreachable: type[Exception]
    expired: Callable[[], bool]


@dataclass(frozen=True)
class Round:
    memory: Memory
    lines: tuple[Line, ...]
    failed: bool


def notices(event: Event) -> list[Notice]:
    to: list[str | None] = [*event.to, *([None] if event.alert else [])]
    return [
        Notice(name, event.kind, event.repo, event.number, event.mark, event.alert) for name in to
    ]


def queued(pending: tuple[Notice, ...], found: list[Notice]) -> tuple[Notice, ...]:
    held = {(notice.to, notice.trigger_id) for notice in pending}
    fresh = {(n.to, n.trigger_id): n for n in found if (n.to, n.trigger_id) not in held}
    return (*pending, *fresh.values())


def in_turn(settings: Settings, resume: str | None) -> list[Repo]:
    slugs = [repo.slug for repo in settings.repos]
    start = slugs.index(resume) if resume in slugs else 0
    return [*settings.repos[start:], *settings.repos[:start]]


def outage(memory: Memory, read: int, unreachable: int, now: int) -> tuple[Memory, list[Notice]]:
    if read or not unreachable:
        return replace(memory, unreachable_since=None if read else memory.unreachable_since), []
    since = memory.unreachable_since or now
    if now - since < OUTAGE or memory.outage_told:
        return replace(memory, unreachable_since=since), []
    key = f"slimemold-poll-unreachable-{since}"
    told = Notice(None, "unreachable", "github", None, str(since), key)
    return replace(memory, unreachable_since=since, outage_told=True), [told]


def advance(
    settings: Settings,
    memory: Memory | None,
    claims: Claims,
    reader: Reader,
    now: int,
) -> Round:
    known = memory or Memory()
    repos = {
        repo.slug: known.repos[repo.slug] for repo in settings.repos if repo.slug in known.repos
    }
    turns = known.turns
    lines: list[Line] = []
    found: list[Notice] = []
    resume, failed, answered, silent = None, False, 0, 0

    def line(status: str, repo: Repo, **more: object) -> None:
        lines.append({"event": "poll", "status": status, "repo": repo.slug, **more})

    for repo in in_turn(settings, known.resume):
        if reader.expired():
            resume = resume or repo.slug
            line("skipped", repo)
            continue
        before = repos.get(repo.slug)
        try:
            snapshot = reader.read(repo, before.merged_at if before else None)
        except reader.unreachable as exc:
            silent += 1
            line("unreachable", repo, error=str(exc))
            continue
        except ValueError as exc:
            failed = True
            line("error", repo, error=str(exc))
            continue
        answered += 1
        held = with_claims(before or RepoMemory(), claims.get(repo.slug, {}))
        outcome = observe(settings, repo, held, turns, snapshot)
        repos[repo.slug], turns = outcome.memory, outcome.turns
        if before is None:
            line("baseline", repo)
            continue
        if outcome.unread or snapshot.truncated or snapshot.merges_cut:
            line(
                "incomplete",
                repo,
                more_open=snapshot.truncated,
                more_merged=snapshot.merges_cut,
                unread=list(outcome.unread),
            )
        for event in outcome.events:
            sent = notices(event)
            found.extend(sent)
            if not sent:
                line("noted", repo, kind=event.kind, number=event.number, trigger=event.trigger_id)
    told = replace(known, outage_told=known.outage_told and not answered)
    after, late = outage(told, answered, silent, now)
    return Round(
        replace(
            after,
            repos=repos,
            turns=turns,
            pending=queued(known.pending, [*found, *late]),
            resume=resume,
        ),
        tuple(lines),
        failed,
    )


def encode(memory: Memory) -> Line:
    return {
        "version": VERSION,
        "repos": {
            slug: {
                "red_main": repo.red_main,
                "merged_at": repo.merged_at,
                "pulls": {str(n): asdict(repo.pulls[n]) for n in sorted(repo.pulls)},
            }
            for slug, repo in memory.repos.items()
        },
        "turns": dict(memory.turns),
        "pending": [asdict(notice) for notice in memory.pending],
        "resume": memory.resume,
        "unreachable_since": memory.unreachable_since,
        "outage_told": memory.outage_told,
    }


def shaped(data: object, kinds: Mapping[str, tuple[type, ...]]) -> dict[str, object]:
    if (
        not isinstance(data, dict)
        or data.keys() - kinds.keys()
        or any(type(value) not in kinds[key] for key, value in data.items())
    ):
        raise TypeError("unexpected shape")
    return data


def texts(values: object) -> tuple[str, ...]:
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise TypeError("expected texts")
    return tuple(values)


def seen(data: object) -> Seen:
    fields = shaped(data, SEEN)
    return Seen(**{**fields, "answered": texts(fields.get("answered", []))})  # type: ignore[arg-type]


def repo_memory(data: object) -> RepoMemory:
    fields = shaped(data, REPO)
    pulls: dict[str, object] = fields.get("pulls", {})  # type: ignore[assignment]
    return RepoMemory(
        fields.get("red_main"),  # type: ignore[arg-type]
        fields.get("merged_at", ""),  # type: ignore[arg-type]
        {int(number): seen(value) for number, value in pulls.items()},
    )


def decode(data: object) -> Memory:
    fields = shaped(data, MEMORY)
    turns: dict[str, object] = fields.get("turns", {})  # type: ignore[assignment]
    repos: dict[str, object] = fields.get("repos", {})  # type: ignore[assignment]
    pending: list[object] = fields.get("pending", [])  # type: ignore[assignment]
    if fields.get("version") != VERSION or any(type(turn) is not int for turn in turns.values()):
        raise TypeError("unexpected version or turns")
    return Memory(
        {slug: repo_memory(value) for slug, value in repos.items()},
        turns,  # type: ignore[arg-type]
        tuple(Notice(**shaped(value, NOTICE)) for value in pending),  # type: ignore[arg-type]
        fields.get("resume"),  # type: ignore[arg-type]
        fields.get("unreachable_since"),  # type: ignore[arg-type]
        fields.get("outage_told", False),  # type: ignore[arg-type]
    )


def load(path: Path) -> Memory | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        return decode(json.loads(text))
    except (ValueError, TypeError):
        raise ValueError(
            f"{path}: unreadable poll memory; nothing sent and the file left alone"
        ) from None


def save(path: Path, memory: Memory) -> None:
    replace_file(path, json.dumps(encode(memory), sort_keys=True) + "\n")
