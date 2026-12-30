import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from slimemold.reviews.claims import Claims
from slimemold.reviews.poll import Repo, Settings
from slimemold.reviews.poll_delivery import DONE, FAILED, HEAD, TO_AGENT, WAITING, line
from slimemold.reviews.poll_memory import Claims as ObservedClaims
from slimemold.reviews.poll_memory import Notice, Round
from slimemold.runtime.files import replace_file
from slimemold.runtime.launch_records import session_id
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import dispatch_attempt
from slimemold.scheduler.clock_io import JSON
from slimemold.spores.attempt_members import PinnedLaunch, ProcessPin, checked_launch
from slimemold.spores.attempt_snapshot import Snapshot

NAME = "poll-workers.json"
VERSION = 1
KINDS = ("changes", "red", "conflict", "commit-identity")
RUNS = 3
LEAD, WORKER, DEFER, WAIT, SKIP = "lead", "worker", "defer", "wait", "skip"
ENDED = ("finish_requested", "verified_exit")
RETIRED = ("requested", "accepted", "exited")
PUSHED = ("sent", "confirmed")
QUEUED = ("pending", "sending")
UNHELD = "no dispatched attempt holds it"
UNSURE = "outcome unknown"
UNADDRESSED = ("claude",)
REUSED = "is already stored for"
WRITTEN = re.compile(r"bh_[0-9a-f]{12}")
NONCE = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Holder:
    attempt: str
    launch: PinnedLaunch
    session: str

    @property
    def handle(self) -> str:
        return self.launch.key[0]


@dataclass(frozen=True)
class Route:
    to: str
    reason: str
    holder: Holder | None = None


@dataclass(frozen=True)
class Told:
    message: str
    worker: str
    session: str


@dataclass(frozen=True)
class Entry:
    runs: int = 0
    attempt: str | None = None
    nonce: str | None = None
    told: Told | None = None


Ledger = Mapping[str, Entry]


def applies(repo: Repo | None, notice: Notice) -> bool:
    return (
        repo is not None
        and repo.owned_by(notice.to)
        and notice.kind in KINDS
        and notice.number is not None
        and notice.message is None
    )


def holder(row: JSON) -> Holder:
    attempt, found = row["attempt"], dispatch_attempt(row)
    if not isinstance(attempt, str) or found.key is None or found.session is None:
        raise ValueError("invalid attempt identity")
    pins = tuple(
        ProcessPin(role, part, member.nonce, pin.pid, pin.started_at)
        for role, member in found.members.items()
        for part, pin in (("owner", member.owner), ("child", member.child))
        if pin is not None
    )
    return Holder(attempt, checked_launch(found.key, pins), found.session)


def finding_claimants(current: Claims, slug: str, number: int) -> set[str]:
    return {
        owner
        for repo, held in current.items()
        if repo.lower() == slug.lower() and (owner := held.get(number)) is not None
    }


def observed_claims(
    settings: Settings, current: Claims
) -> tuple[ObservedClaims, tuple[tuple[str, int], ...]]:
    shared = {repo.slug.lower(): repo.slug for repo in settings.repos if repo.lead is None}
    aliases: dict[str, dict[int, str]] = {}
    ambiguous: set[tuple[str, int]] = set()
    for slug, held in current.items():
        repo = shared.get(slug.lower())
        if repo is None or repo == slug:
            continue
        selected = aliases.setdefault(repo, {})
        for number, owner in held.items():
            exact = current.get(repo, {}).get(number)
            if selected.setdefault(number, owner) != owner or exact not in (None, owner):
                ambiguous.add((repo, number))
    resolved: ObservedClaims = {
        **current,
        **{
            repo: {
                **{n: None if (repo, n) in ambiguous else owner for n, owner in held.items()},
                **current.get(repo, {}),
            }
            for repo, held in aliases.items()
        },
    }
    return resolved, tuple(sorted(ambiguous))


def agent_now(settings: Settings, current: Claims) -> Callable[[Repo, int], str | None]:
    observed, ambiguous = observed_claims(settings, current)

    def agent(repo: Repo, number: int) -> str | None:
        if repo.lead or (repo.slug, number) in ambiguous:
            return repo.lead
        return observed.get(repo.slug, {}).get(number)

    return agent


def retired_finding_targets(settings: Settings, current: Claims, snapshot: Snapshot) -> Claims:
    shared = {repo.slug.lower(): repo for repo in settings.repos if repo.lead is None}
    recovered: dict[str, dict[int, str]] = {}
    for row in snapshot["attempts"]:
        if row.get("retirement") not in RETIRED:
            continue
        lead = row["lead"]
        for pull in row["pulls"]:
            slug, number = pull["repo"], pull["number"]
            repo = shared.get(slug)
            if repo is None:
                continue
            if repo.owned_by(lead) and not finding_claimants(current, slug, number):
                recovered.setdefault(repo.slug, {})[number] = lead
    return recovered


def reroute_recovered(found: Round, recovered: set[Notice], claims: Claims) -> Round:
    stored = {n.trigger_id for n in found.memory.pending if n.message is not None}
    replacements: dict[Notice, Notice | None] = {}
    waiting: set[Notice] = set()
    conflicts: set[tuple[str, int]] = set()
    for notice in recovered:
        if notice.number is None:
            continue
        if notice.trigger_id in stored:
            replacements[notice] = None
            continue
        owners = finding_claimants(claims, notice.repo, notice.number)
        exact = claims.get(notice.repo, {}).get(notice.number)
        if len(owners) > 1:
            conflicts.add((notice.repo, notice.number))
            if exact is None:
                waiting.add(notice)
        if exact is not None or len(owners) == 1:
            replacements[notice] = replace(notice, to=exact or next(iter(owners)))

    def moved(notices: Iterable[Notice]) -> tuple[Notice, ...]:
        return tuple(
            dict.fromkeys(n for old in notices if (n := replacements.get(old, old)) is not None)
        )

    return replace(
        found,
        memory=replace(found.memory, pending=moved(found.memory.pending)),
        ready=moved(n for n in found.ready if n not in waiting),
        lines=(*found.lines, *claim_conflicts(conflicts)),
    )


def claim_conflicts(pulls: Iterable[tuple[str, int]]) -> list[dict[str, object]]:
    return [
        {"event": "poll", "status": "claims-ambiguous", "repo": slug, "number": number}
        for slug, number in sorted(pulls)
    ]


def ended(row: JSON) -> str | None:
    if row.get("retirement") in RETIRED:
        return "its holder has a retirement request"
    if row.get("dropped") is True:
        return "its holder was dropped"
    return "its holder has finished" if row.get("state") in ENDED else None


def held_by(row: JSON, notice: Notice) -> Route:
    if row.get("lead") != notice.to:
        return Route(LEAD, "its holder was dispatched by another lead")
    key = row.get("launch_key")
    # Only an original-session attempt holds a claim without ordinary readiness.
    if row.get("readiness") == "unobserved" or (
        isinstance(key, list) and key[1:2] and key[1] in UNADDRESSED
    ):
        return Route(LEAD, "its holder's harness cannot be written to by session")
    if row.get("state") != "live":
        return Route(DEFER, "its holder is not verified ready")
    try:
        return Route(WORKER, "", holder(row))
    except (KeyError, TypeError, ValueError, AttributeError):
        return Route(DEFER, "its holder's launch could not be read")


def route(snapshot: Snapshot | None, notice: Notice) -> Route:
    if snapshot is None:
        return Route(DEFER, "the dispatch store could not be read")
    claim = {"repo": notice.repo.lower(), "number": notice.number}
    rows = [row for row in snapshot["attempts"] if claim in row.get("pulls", [])]
    if not rows:
        return Route(LEAD, UNHELD)
    current = [row for row in rows if ended(row) is None]
    if not current:
        return Route(LEAD, ended(rows[-1]) or UNHELD)
    if len(current) > 1:
        return Route(DEFER, "more than one dispatched attempt holds it")
    return held_by(current[0], notice)


def slot(notice: Notice) -> str:
    return f"{notice.to}:{notice.trigger_id}"


def key(nonce: str) -> str:
    return f"slimemold-poll-{nonce}"


def text(notice: Notice, detail: str | None = None) -> str:
    return f"{HEAD}\n- {line(notice, TO_AGENT, detail)}"


def reused(warnings: object) -> bool:
    return isinstance(warnings, list) and any(
        isinstance(warning, str) and REUSED in warning for warning in warnings
    )


def outcome(message: object, session: str, asked: str) -> tuple[str, str, str]:
    if not isinstance(message, dict):
        raise TypeError("invalid Bellhop message")
    target, state, written = message.get("target"), message.get("state"), message.get("id")
    if not isinstance(written, str) or WRITTEN.fullmatch(written) is None:
        raise ValueError("Bellhop message without an id")
    exact = (
        isinstance(target, dict)
        and target.get("kind") == "session"
        and target.get("session_id") == session
    )
    if not exact or message.get("key") != asked:
        return FAILED, written, f"{written} is stored for another target or key"
    detail = message.get("detail")
    if state in PUSHED and detail != UNSURE:
        return DONE, written, ""
    if state in QUEUED:
        return WAITING, written, f"stored as {written}, not pushed yet"
    return FAILED, written, f"{written} is {state}: {detail or 'no detail'}"


def kept(ledger: Ledger, pending: Iterable[Notice]) -> Ledger:
    waiting = {slot(notice) for notice in pending}
    return {name: entry for name, entry in ledger.items() if name in waiting}


def told(data: object) -> Told | None:
    if data is None:
        return None
    if not isinstance(data, dict):
        raise TypeError("invalid receipt")
    message, worker, session = data["message"], data["worker"], data["session"]
    if (
        not isinstance(message, str)
        or WRITTEN.fullmatch(message) is None
        or not valid_name(worker)
        or session_id(session) is None
    ):
        raise TypeError("invalid receipt")
    return Told(message, worker, session)


def entry(data: object) -> Entry:
    if not isinstance(data, dict):
        raise TypeError("invalid entry")
    runs, attempt, nonce = data["runs"], data["attempt"], data["nonce"]
    if (
        type(runs) is not int
        or runs < 0
        or not isinstance(attempt, str | None)
        or not (nonce is None or (isinstance(nonce, str) and NONCE.fullmatch(nonce)))
    ):
        raise TypeError("invalid entry")
    receipt = told(data["told"])
    if receipt is not None and (attempt is None or nonce is None):
        raise TypeError("receipt without its key")
    return Entry(runs, attempt, nonce, receipt)


def decode(data: object) -> Ledger:
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise ValueError("unexpected version")
    waiting = data.get("waiting")
    if not isinstance(waiting, dict):
        raise TypeError("waiting is not a table")
    return {name: entry(found) for name, found in waiting.items()}


def load(path: Path) -> tuple[Ledger, str | None]:
    try:
        return decode(json.loads(path.read_text(encoding="utf-8"))), None
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {}, f"{path.name} could not be read and starts empty: {exc}"


def encode(ledger: Ledger) -> JSON:
    waiting = {
        name: {
            "runs": found.runs,
            "attempt": found.attempt,
            "nonce": found.nonce,
            "told": None
            if found.told is None
            else {
                "message": found.told.message,
                "worker": found.told.worker,
                "session": found.told.session,
            },
        }
        for name, found in ledger.items()
    }
    return {"version": VERSION, "waiting": waiting}


def save(path: Path, ledger: Ledger) -> None:
    if not ledger:
        path.unlink(missing_ok=True)
        return
    replace_file(path, json.dumps(encode(ledger), sort_keys=True) + "\n")
