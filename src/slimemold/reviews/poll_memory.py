import json
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import MappingProxyType

from slimemold.reviews.poll import (
    Event,
    Known,
    Outcome,
    ReadDeadline,
    Repo,
    RepoMemory,
    Seen,
    Settings,
    Snapshot,
    commits_cut_lines,
    forgotten,
    main_recipients,
    observe,
    read_in_turn,
    resolve_cancelled,
    routed,
    stands,
    status_unread_line,
    told_of,
    with_claims,
    withheld_line,
)
from slimemold.runtime.files import replace_file

NAME = "poll.json"
CANCELLED_NAME = "poll-cancelled.json"
IDENTITY_NAME = "poll-identity.json"
APPROVED_NAME = "poll-approved.json"
TOLD_NAME = "poll-told.json"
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
    "maintainer_head": MAYBE_TEXT,
    "maintainer_rounds": COUNT,
    "maintainer_involved": FLAG,
    "maintainer_asked": FLAG,
    "maintainer_renewed": FLAG,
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
    "message": MAYBE_TEXT,
}
REPO = {"red_main": MAYBE_TEXT, "merged_at": TEXT, "pulls": (dict,), "red_main_told": (list,)}
MEMORY = {
    "version": COUNT,
    "repos": (dict,),
    "turns": (dict,),
    "pending": (list,),
    "resume": MAYBE_TEXT,
    "unreachable_since": MAYBE_COUNT,
    "outage_told": FLAG,
    "faults": (dict,),
}
Claims = Mapping[str, Mapping[int, str | None]]
FindingTargets = Mapping[str, Mapping[int, str]]
NO_CLAIMS: FindingTargets = MappingProxyType({})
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
    message: str | None = None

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
    faults: Mapping[str, str] = field(default_factory=dict)
    identity_pending: tuple[Notice, ...] = ()


@dataclass(frozen=True)
class Reader:
    read: Callable[[Repo, str | None], Snapshot]
    unreachable: type[Exception]
    expired: Callable[[], bool]
    workers: int = 1


@dataclass(frozen=True)
class Round:
    memory: Memory
    lines: tuple[Line, ...]
    failed: bool
    ready: tuple[Notice, ...] = ()
    snapshots: Mapping[str, Snapshot] = field(default_factory=dict)


View = tuple[Repo, Snapshot, RepoMemory, RepoMemory]


def as_event(notice: Notice) -> Event:
    to = () if notice.to is None else (notice.to,)
    return Event(notice.kind, notice.repo, notice.number, notice.mark, to, notice.key)


YES, WAIT, GONE, MOVED = "yes", "wait", "gone", "moved"


def verdict(
    settings: Settings,
    views: Mapping[str, View],
    claims: Claims,
    outage_since: int | None,
    notice: Notice,
) -> str:
    if notice.kind == "unreachable":
        return YES if outage_since is not None and str(outage_since) == notice.mark else GONE
    repo = next((repo for repo in settings.repos if repo.slug == notice.repo), None)
    if repo is None or (notice.kind == "maintainer" and not settings.maintainer_notices):
        return GONE
    claimant = claims.get(repo.slug, {}).get(notice.number or 0)
    if not routed(repo, as_event(notice), claimant):
        return MOVED
    if notice.kind == "merged":
        return YES
    if notice.repo not in views:
        return WAIT
    _, snapshot, before, memory = views[notice.repo]
    stands_now = stands(
        settings,
        repo,
        snapshot,
        replace(memory, finding_targets=before.finding_targets),
        as_event(notice),
    )
    if (
        stands_now is False
        and repo.lead is None
        and claimant is None
        and before.finding_targets is None
        and notice.kind in {"red", "conflict", "changes", "commit-identity", "approved"}
        and notice.number is not None
        and notice.to is not None
        and repo.owned_by(notice.to)
        and stands(
            settings,
            repo,
            snapshot,
            replace(memory, finding_targets={notice.number: notice.to}),
            as_event(notice),
        )
    ):
        stands_now = None
    if notice.kind == "red-main" and notice.to not in main_recipients(repo, before, snapshot):
        stands_now = False
    return WAIT if stands_now is None else YES if stands_now else GONE


def notices(event: Event) -> list[Notice]:
    to: list[str | None] = [*event.to, *([None] if event.alert else [])]
    return [
        Notice(name, event.kind, event.repo, event.number, event.mark, event.alert) for name in to
    ]


def queued(pending: tuple[Notice, ...], found: list[Notice]) -> tuple[Notice, ...]:
    held = {(notice.to, notice.trigger_id) for notice in pending}
    fresh = {(n.to, n.trigger_id): n for n in found if (n.to, n.trigger_id) not in held}
    return (*pending, *fresh.values())


def _pending_red_marks(pending: tuple[Notice, ...], slug: str) -> dict[int, frozenset[str]]:
    marks: dict[int, set[str]] = {}
    for notice in pending:
        if notice.repo == slug and notice.kind == "red" and notice.number is not None:
            marks.setdefault(notice.number, set()).add(notice.mark)
    return {number: frozenset(found) for number, found in marks.items()}


def assigned(pending: tuple[Notice, ...], repo: Repo, snapshot: Snapshot) -> tuple[str, ...]:
    waiting = [
        notice
        for notice in pending
        if notice.kind == "red-main" and notice.repo == repo.slug and notice.mark == snapshot.main
    ]
    written_first = sorted(waiting, key=lambda notice: notice.message is None)
    return tuple(notice.to for notice in written_first if notice.to is not None)


def outage(memory: Memory, read: int, unreachable: int, now: int) -> tuple[Memory, list[Notice]]:
    if read or not unreachable:
        return replace(memory, unreachable_since=None if read else memory.unreachable_since), []
    since = memory.unreachable_since or now
    if now - since < OUTAGE or memory.outage_told:
        return replace(memory, unreachable_since=since), []
    key = f"slimemold-poll-unreachable-{since}"
    told = Notice(None, "unreachable", "github", None, str(since), key)
    return replace(memory, unreachable_since=since, outage_told=True), [told]


def reported(repo: Repo, outcome: Outcome, snapshot: Snapshot) -> tuple[list[Line], list[Notice]]:
    lines: list[Line] = []
    if outcome.unread or snapshot.truncated or snapshot.merges_cut:
        lines.append(
            {
                "event": "poll",
                "status": "incomplete",
                "repo": repo.slug,
                "more_open": snapshot.truncated,
                "more_merged": snapshot.merges_cut,
                "unread": list(outcome.unread),
            }
        )
    lines.extend(
        {
            "event": "poll",
            "status": "noted",
            "repo": repo.slug,
            "kind": event.kind,
            "number": event.number,
            "trigger": event.trigger_id,
        }
        for event in outcome.events
        if not notices(event)
    )
    return lines, [notice for event in outcome.events for notice in notices(event)]


@dataclass
class Survey:
    repos: dict[str, RepoMemory]
    turns: Mapping[str, int]
    faults: dict[str, str]
    lines: list[Line] = field(default_factory=list)
    found: list[Notice] = field(default_factory=list)
    views: dict[str, View] = field(default_factory=dict)
    resume: str | None = None
    failed: bool = False
    answered: int = 0
    silent: int = 0

    def line(self, status: str, repo: Repo, **more: object) -> None:
        self.lines.append({"event": "poll", "status": status, "repo": repo.slug, **more})

    def fault(self, repo: Repo, reason: str | None) -> None:
        self.failed = self.failed or (reason is not None and self.faults.get(repo.slug) != reason)
        self.faults.pop(repo.slug, None)
        if reason is not None:
            self.faults[repo.slug] = reason


CUT = "the list of merged pull requests is longer than was read"
WITHHELD_FAULT = "GitHub withheld the check state of some commits"


def surveyed(
    settings: Settings,
    known: Memory,
    claims: Claims,
    reader: Reader,
    *,
    finding_targets: FindingTargets | None = NO_CLAIMS,
) -> Survey:
    watched = {repo.slug for repo in settings.repos}
    done = Survey(
        {slug: memory for slug, memory in known.repos.items() if slug in watched},
        known.turns,
        {slug: fault for slug, fault in known.faults.items() if slug in watched},
    )

    def read(repo: Repo) -> Snapshot:
        remembered = known.repos.get(repo.slug)
        return reader.read(repo, remembered.merged_at if remembered else None)

    for repo, answer in read_in_turn(settings, known.resume, read, reader.expired, reader.workers):
        before = done.repos.get(repo.slug)
        try:
            snapshot = answer.result()
        except ReadDeadline:
            done.resume = done.resume or repo.slug
            done.line("skipped", repo)
            continue
        except reader.unreachable as exc:
            done.silent += 1
            done.line("unreachable", repo, error=str(exc))
            continue
        except ValueError as exc:
            done.fault(repo, str(exc))
            done.line("error", repo, error=str(exc))
            continue
        done.answered += 1
        held = replace(
            with_claims(before or RepoMemory(), claims.get(repo.slug, {})),
            red_main_assigned=assigned(known.pending, repo, snapshot),
            finding_targets=None if finding_targets is None else finding_targets.get(repo.slug, {}),
            red_pending=_pending_red_marks(known.pending, repo.slug),
            conflict_pending=frozenset(
                n.number
                for n in known.pending
                if n.repo == repo.slug and n.kind == "conflict" and n.number is not None
            ),
        )
        resolved_snapshot, _ = resolve_cancelled(snapshot, held.cancelled)
        outcome = observe(settings, repo, held, done.turns, snapshot)
        done.repos[repo.slug], done.turns = outcome.memory, outcome.turns
        done.views[repo.slug] = (repo, resolved_snapshot, held, outcome.memory)
        reasons = ((CUT, snapshot.merges_cut), (WITHHELD_FAULT, snapshot.withheld_commits))
        faults = [text for text, found in reasons if found]
        done.fault(repo, "; ".join(faults) or None)
        if (withheld := withheld_line(repo, snapshot)) is not None:
            done.lines.append(withheld)
        if (unread := status_unread_line(repo, snapshot)) is not None:
            done.lines.append(unread)
        done.lines.extend(commits_cut_lines(repo, settings, snapshot))
        if snapshot.merges_cut or snapshot.out_of_time:
            done.resume = done.resume or repo.slug
        if before is None:
            done.line("baseline", repo)
            for event in outcome.events:
                done.repos[repo.slug] = told_of(done.repos[repo.slug], event)
            continue
        noted, sent = reported(repo, outcome, snapshot)
        done.lines.extend(noted)
        done.found.extend(sent)
    return done


def advance(  # noqa: PLR0913
    settings: Settings,
    memory: Memory | None,
    claims: Claims,
    reader: Reader,
    now: int,
    *,
    finding_targets: FindingTargets | None = NO_CLAIMS,
) -> Round:
    known = memory or Memory()
    done = surveyed(settings, known, claims, reader, finding_targets=finding_targets)
    told = replace(known, outage_told=known.outage_told and not done.answered)
    after, late = outage(told, done.answered, done.silent, now)
    stored_identity = {
        (n.repo, n.number, n.mark)
        for n in known.identity_pending
        if n.kind == "commit-identity" and n.message is not None
    }
    fresh_found = [
        n
        for n in done.found
        if not (n.kind == "commit-identity" and (n.repo, n.number, n.mark) in stored_identity)
    ]
    waiting = queued(known.pending, [*fresh_found, *late])
    found = judged(settings, done.views, claims, after.unreachable_since, waiting)
    written = tuple(notice for notice in found[GONE] if notice.message)
    dropped = [n for n in (*found[GONE], *found[MOVED]) if n not in written]
    done.lines.extend(withdrawn(notice) for notice in dropped)
    for notice in dropped:
        if (
            notice in found[GONE]
            and notice.repo in done.repos
            and not (notice.kind == "maintainer" and not settings.maintainer_notices)
        ):
            done.repos[notice.repo] = forgotten(done.repos[notice.repo], as_event(notice))
    pending, ready = (*found[YES], *found[WAIT], *written), found[YES]
    pending = tuple(n for n in waiting if n in pending and n.kind != "commit-identity")
    remembered = replace(
        after,
        repos=done.repos,
        turns=done.turns,
        pending=pending,
        resume=done.resume,
        faults=done.faults,
        identity_pending=known.identity_pending if settings.commit_emails else (),
    )
    return Round(
        remembered, tuple(done.lines), done.failed, ready, {s: v[1] for s, v in done.views.items()}
    )


def judged(
    settings: Settings,
    views: Mapping[str, View],
    claims: Claims,
    outage_since: int | None,
    waiting: tuple[Notice, ...],
) -> dict[str, tuple[Notice, ...]]:
    verdicts = [(n, verdict(settings, views, claims, outage_since, n)) for n in waiting]
    return {
        found: tuple(notice for notice, said in verdicts if said == found)
        for found in (YES, WAIT, GONE, MOVED)
    }


def told(memory: Memory, notice: Notice) -> Memory:
    known = memory.repos.get(notice.repo)
    if known is None:
        return memory
    return replace(memory, repos={**memory.repos, notice.repo: told_of(known, as_event(notice))})


def remember_identity(memory: Memory, notice: Notice) -> Memory:
    if notice.kind != "commit-identity" or notice.number is None:
        return memory
    known = memory.repos.get(notice.repo)
    if known is None:
        return memory
    current = known.identity_told.get(notice.number, frozenset())
    updated = {**known.identity_told, notice.number: current | {notice.mark}}
    return replace(
        memory, repos={**memory.repos, notice.repo: replace(known, identity_told=updated)}
    )


def withdrawn(notice: Notice) -> Line:
    return {
        "event": "poll",
        "status": "withdrawn",
        "repo": notice.repo,
        "trigger": notice.trigger_id,
    }


def encode(memory: Memory) -> Line:
    return {
        "version": VERSION,
        "repos": {
            slug: {
                "red_main": repo.red_main,
                "merged_at": repo.merged_at,
                "pulls": {str(n): asdict(repo.pulls[n]) for n in sorted(repo.pulls)},
                "red_main_told": list(repo.red_main_told),
            }
            for slug, repo in memory.repos.items()
        },
        "turns": dict(memory.turns),
        "pending": [
            asdict(notice) for notice in memory.pending if notice.kind != "commit-identity"
        ],
        "resume": memory.resume,
        "unreachable_since": memory.unreachable_since,
        "outage_told": memory.outage_told,
        "faults": dict(memory.faults),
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


def pending_notice(data: object) -> Notice:
    return Notice(**shaped(data, NOTICE))  # type: ignore[arg-type]


def repo_memory(data: object) -> RepoMemory:
    fields = shaped(data, REPO)
    pulls: dict[str, object] = fields.get("pulls", {})  # type: ignore[assignment]
    return RepoMemory(
        fields.get("red_main"),  # type: ignore[arg-type]
        fields.get("merged_at", ""),  # type: ignore[arg-type]
        {int(number): seen(value) for number, value in pulls.items()},
        texts(fields.get("red_main_told", [])),
    )


def decode(data: object) -> Memory:
    fields = shaped(data, MEMORY)
    turns: dict[str, object] = fields.get("turns", {})  # type: ignore[assignment]
    repos: dict[str, object] = fields.get("repos", {})  # type: ignore[assignment]
    pending: list[object] = fields.get("pending", [])  # type: ignore[assignment]
    faults: dict[str, object] = fields.get("faults", {})  # type: ignore[assignment]
    if (
        fields.get("version") != VERSION
        or any(type(turn) is not int for turn in turns.values())
        or any(type(reason) is not str for reason in faults.values())
    ):
        raise TypeError("unexpected version, turns or faults")
    return Memory(
        {slug: repo_memory(value) for slug, value in repos.items()},
        turns,  # type: ignore[arg-type]
        tuple(pending_notice(value) for value in pending),
        fields.get("resume"),  # type: ignore[arg-type]
        fields.get("unreachable_since"),  # type: ignore[arg-type]
        fields.get("outage_told", False),  # type: ignore[arg-type]
        faults,  # type: ignore[arg-type]
    )


def known(
    memory: Memory | None, claims: Claims, *, finding_targets: FindingTargets | None = None
) -> Known:
    if memory is None:
        return Known(claims, finding_targets=finding_targets or {})
    pulls = {
        slug: {
            number: Seen(seen.agent, seen.reviewer, maintainer_involved=seen.maintainer_involved)
            for number, seen in repo.pulls.items()
        }
        for slug, repo in memory.repos.items()
    }
    cancelled = {slug: repo.cancelled for slug, repo in memory.repos.items() if repo.cancelled}
    return Known(claims, pulls, memory.turns, memory.resume, finding_targets or {}, cancelled)


def load_cancelled(path: Path) -> dict[str, frozenset[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return {}
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return {}
    result: dict[str, frozenset[str]] = {}
    for slug, commits in repos.items():
        if (
            isinstance(slug, str)
            and isinstance(commits, list)
            and all(isinstance(c, str) for c in commits)
        ):
            result[slug] = frozenset(commits)
    return result


def load_identity(path: Path) -> tuple[dict[str, dict[int, frozenset[str]]], tuple[Notice, ...]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}, ()
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return {}, ()
    repos = data.get("repos")
    result: dict[str, dict[int, frozenset[str]]] = {}
    if isinstance(repos, dict):
        for slug, pulls in repos.items():
            if not isinstance(slug, str) or not isinstance(pulls, dict):
                continue
            parsed: dict[int, frozenset[str]] = {}
            for number, commits in pulls.items():
                if (
                    isinstance(number, str)
                    and number.isascii()
                    and number.isdecimal()
                    and isinstance(commits, list)
                    and all(isinstance(c, str) for c in commits)
                    and commits
                ):
                    parsed[int(number)] = frozenset(commits)
            if parsed:
                result[slug] = parsed
    pending_raw = data.get("pending", [])
    pending: list[Notice] = []
    if isinstance(pending_raw, list):
        for item in pending_raw:
            with suppress(TypeError, ValueError):
                notice = pending_notice(item)
                if notice.kind == "commit-identity" and notice.message is not None:
                    pending.append(notice)
    return result, tuple(pending)


def save_identity(
    path: Path,
    repos: Mapping[str, Mapping[int, frozenset[str]]],
    pending: tuple[Notice, ...] = (),
) -> None:
    payload = {
        slug: {str(number): sorted(commits) for number, commits in sorted(pulls.items()) if commits}
        for slug, pulls in sorted(repos.items())
    }
    payload = {slug: pulls for slug, pulls in payload.items() if pulls}
    kept_pending = [
        asdict(n) for n in pending if n.kind == "commit-identity" and n.message is not None
    ]
    with suppress(OSError):
        if payload or kept_pending:
            doc: dict[str, object] = {"version": VERSION, "repos": payload}
            if kept_pending:
                doc["pending"] = kept_pending
            replace_file(path, json.dumps(doc, sort_keys=True) + "\n")
        elif path.exists():
            path.unlink()


def load_approved(path: Path) -> dict[str, dict[int, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return {}
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return {}
    result: dict[str, dict[int, str]] = {}
    for slug, pulls in repos.items():
        if not isinstance(slug, str) or not isinstance(pulls, dict):
            continue
        parsed = {
            int(number): head
            for number, head in pulls.items()
            if isinstance(number, str)
            and number.isascii()
            and number.isdecimal()
            and isinstance(head, str)
            and head
        }
        if parsed:
            result[slug] = parsed
    return result


def save_approved(path: Path, repos: Mapping[str, Mapping[int, str]]) -> None:
    payload = {
        slug: {str(number): head for number, head in sorted(pulls.items()) if head}
        for slug, pulls in sorted(repos.items())
    }
    payload = {slug: pulls for slug, pulls in payload.items() if pulls}
    with suppress(OSError):
        if payload:
            replace_file(
                path,
                json.dumps({"version": VERSION, "repos": payload}, sort_keys=True) + "\n",
            )
        elif path.exists():
            path.unlink()


def _decimal_key(value: object) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _nonempty_texts(value: object) -> frozenset[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        return frozenset()
    return frozenset(value)


def _parse_red_told(raw: object) -> dict[int, tuple[str, frozenset[str]]]:
    if not isinstance(raw, dict):
        return {}
    parsed: dict[int, tuple[str, frozenset[str]]] = {}
    for raw_num, item in raw.items():
        num = _decimal_key(raw_num)
        if num is None or not isinstance(item, dict):
            continue
        head = item.get("head")
        names = _nonempty_texts(item.get("told"))
        if isinstance(head, str) and head and names:
            parsed[num] = (head, names)
    return parsed


def _parse_conflict_told(raw: object) -> dict[int, frozenset[str]]:
    if not isinstance(raw, dict):
        return {}
    parsed: dict[int, frozenset[str]] = {}
    for raw_num, raw_names in raw.items():
        num = _decimal_key(raw_num)
        names = _nonempty_texts(raw_names)
        if num is not None and names:
            parsed[num] = names
    return parsed


def load_told(
    path: Path,
) -> tuple[
    dict[str, dict[int, tuple[str, frozenset[str]]]],
    dict[str, dict[int, frozenset[str]]],
]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}, {}
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return {}, {}
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return {}, {}
    red_result: dict[str, dict[int, tuple[str, frozenset[str]]]] = {}
    conflict_result: dict[str, dict[int, frozenset[str]]] = {}
    for slug, entry in repos.items():
        if not isinstance(slug, str) or not isinstance(entry, dict):
            continue
        if parsed_red := _parse_red_told(entry.get("red")):
            red_result[slug] = parsed_red
        if parsed_conflict := _parse_conflict_told(entry.get("conflict")):
            conflict_result[slug] = parsed_conflict
    return red_result, conflict_result


def save_told(path: Path, repos: Mapping[str, RepoMemory]) -> None:
    payload: dict[str, dict[str, object]] = {}
    for slug, repo in sorted(repos.items()):
        entry: dict[str, object] = {}
        red = {
            str(number): {"head": head, "told": sorted(names)}
            for number, (head, names) in sorted(repo.red_told.items())
            if head and names
        }
        if red:
            entry["red"] = red
        conflict = {
            str(number): sorted(names)
            for number, names in sorted(repo.conflict_told.items())
            if names
        }
        if conflict:
            entry["conflict"] = conflict
        if entry:
            payload[slug] = entry
    with suppress(OSError):
        if payload:
            replace_file(
                path,
                json.dumps({"version": VERSION, "repos": payload}, sort_keys=True) + "\n",
            )
        elif path.exists():
            path.unlink()


def load(path: Path) -> Memory | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        memory = decode(json.loads(text))
    except (ValueError, TypeError):
        raise ValueError(
            f"{path}: unreadable poll memory; nothing sent and the file left alone"
        ) from None
    cancelled = load_cancelled(path.with_name(CANCELLED_NAME))
    identity, identity_pending = load_identity(path.with_name(IDENTITY_NAME))
    approved = load_approved(path.with_name(APPROVED_NAME))
    red_told, conflict_told = load_told(path.with_name(TOLD_NAME))
    pending_approved: dict[str, dict[int, str]] = {}
    for notice in memory.pending:
        if notice.kind == "approved" and notice.number is not None and notice.message is None:
            pending_approved.setdefault(notice.repo, {})[notice.number] = notice.mark
    if (
        not cancelled
        and not identity
        and not identity_pending
        and not approved
        and not pending_approved
        and not red_told
        and not conflict_told
    ):
        return memory
    repos = {
        slug: replace(
            repo,
            cancelled=cancelled.get(slug, frozenset()),
            identity_told=identity.get(slug, {}),
            approved_heads={**pending_approved.get(slug, {}), **approved.get(slug, {})},
            red_told=red_told.get(slug, {}),
            conflict_told=conflict_told.get(slug, {}),
        )
        for slug, repo in memory.repos.items()
    }
    return replace(memory, repos=repos, identity_pending=identity_pending)


def save(path: Path, memory: Memory) -> None:
    replace_file(path, json.dumps(encode(memory), sort_keys=True) + "\n")
    cancelled = {
        slug: sorted(repo.cancelled) for slug, repo in memory.repos.items() if repo.cancelled
    }
    cancelled_path = path.with_name(CANCELLED_NAME)
    with suppress(OSError):
        if cancelled:
            replace_file(
                cancelled_path,
                json.dumps({"version": VERSION, "repos": cancelled}, sort_keys=True) + "\n",
            )
        elif cancelled_path.exists():
            cancelled_path.unlink()
    save_identity(
        path.with_name(IDENTITY_NAME),
        {slug: repo.identity_told for slug, repo in memory.repos.items() if repo.identity_told},
        memory.identity_pending,
    )
    waiting_approved = {
        (n.repo, n.number, n.mark)
        for n in memory.pending
        if n.kind == "approved" and n.number is not None and n.message is None
    }
    save_approved(
        path.with_name(APPROVED_NAME),
        {
            slug: {
                number: head
                for number, head in repo.approved_heads.items()
                if (slug, number, head) not in waiting_approved
            }
            for slug, repo in memory.repos.items()
            if repo.approved_heads
        },
    )
    save_told(path.with_name(TOLD_NAME), memory.repos)
