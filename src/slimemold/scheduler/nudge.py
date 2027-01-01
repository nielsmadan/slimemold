import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from slimemold.runtime.layout import valid_name
from slimemold.scheduler.journal import Journal, issued
from slimemold.scheduler.schedule import RECOVERY_MINUTES, WINDOW, Job, candidates

MAX_MESSAGE_LENGTH = 2000

BODY = (
    "Nudge from the clock: all members have been idle for {minutes} minutes. "
    "Please look for open work; if there is none, stop without replying."
)


@dataclass(frozen=True)
class NudgeSettings:
    members: tuple[str, ...]
    idle_minutes: int = 15
    max_backoff_minutes: int = 240
    message: str = BODY


def positive_int(data: Mapping[str, object], key: str, default: int) -> int:
    value = data.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"nudge.{key}: expected a positive integer")
    return value


def parse_nudge(value: object) -> NudgeSettings:
    allowed = {"members", "idle_minutes", "max_backoff_minutes", "message"}
    if not isinstance(value, dict) or value.keys() - allowed:
        raise ValueError(
            "nudge: expected a table of members, idle_minutes, max_backoff_minutes, message"
        )
    members = value.get("members")
    if (
        not isinstance(members, list)
        or not members
        or not all(isinstance(m, str) and valid_name(m) for m in members)
        or len(set(members)) != len(members)
    ):
        raise ValueError("nudge.members: expected a list of distinct agent names")
    idle = positive_int(value, "idle_minutes", 15)
    ceiling = positive_int(value, "max_backoff_minutes", 240)
    if ceiling < idle:
        raise ValueError("nudge.max_backoff_minutes must be at least idle_minutes")
    text = value.get("message", BODY)
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE_LENGTH:
        raise ValueError("nudge.message: expected non-empty text of at most 2000 characters")
    return NudgeSettings(tuple(members), idle, ceiling, text)


@dataclass(frozen=True)
class Member:
    name: str
    working: bool
    active_at: float | None


@dataclass(frozen=True)
class State:
    last_nudge: float | None = None
    nudged: str | None = None
    backoff_minutes: int | None = None
    turn: int = 0
    quiet_since: float | None = None

    @classmethod
    def load(cls, path: Path) -> "State":
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return cls()
        if not isinstance(data, dict) or data.keys() - cls.__dataclass_fields__.keys():
            raise ValueError(f"invalid nudge state: {path}")
        return cls(**data)

    def save(self, path: Path) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(self)) + "\n")
        temporary.replace(path)


@dataclass(frozen=True)
class Decision:
    status: Literal["restart-window", "busy", "waiting", "attached", "provider-out", "sent"]
    state: State
    target: str | None = None


def members_from(sessions: Iterable[Mapping[str, object]], names: Sequence[str]) -> list[Member]:
    def seen(row: Mapping[str, object]) -> float | None:
        stamp = row.get("observed_at")
        return datetime.fromisoformat(stamp).timestamp() if isinstance(stamp, str) else None

    rows = list(sessions)
    return [
        Member(
            name,
            any(r.get("phase") == "working" for r in mine),
            max((t for r in mine if (t := seen(r)) is not None), default=None),
        )
        for name in names
        for mine in [[r for r in rows if r.get("agent") == name]]
    ]


def idle_restart_near(
    job: Job,
    now: float,
    localtime: Callable[[float], datetime],
    journal: Journal | None,
    *,
    include_unissued: bool,
) -> bool:
    if include_unissued:
        for slot in candidates(job, now, localtime):
            if journal is None or not journal.settled(slot):
                return True
    if journal is None:
        return False
    for slot in candidates(job, now, localtime, past=WINDOW + RECOVERY_MINUTES):
        if journal.fired(slot):
            continue
        try:
            if issued(journal.pending(slot)):
                return True
        except (OSError, ValueError):
            return True
    return False


def restart_near(  # noqa: PLR0913
    jobs: Iterable[Job],
    names: Sequence[str],
    now: float,
    localtime: Callable[[float], datetime] = datetime.fromtimestamp,
    *,
    journal: Journal | None = None,
    include_unissued_idle: bool = False,
) -> bool:
    return any(
        idle_restart_near(j, now, localtime, journal, include_unissued=include_unissued_idle)
        if j.only_idle
        else next(candidates(j, now, localtime, past=WINDOW + RECOVERY_MINUTES), None) is not None
        for j in jobs
        if j.action == "restart" and j.agent in names
    )


def decide(  # noqa: PLR0913
    settings: NudgeSettings,
    state: State,
    members: Sequence[Member],
    now: float,
    *,
    restarting: bool,
    held: frozenset[str],
    attached: Callable[[], frozenset[str]] = frozenset,
) -> Decision:
    if restarting:
        return Decision("restart-window", replace(state, quiet_since=None))
    others_active = state.last_nudge is not None and any(
        m.name != state.nudged and m.active_at is not None and m.active_at > state.last_nudge
        for m in members
    )
    backoff = None if others_active else state.backoff_minutes
    if any(m.working and m.name != state.nudged for m in members):
        return Decision("busy", replace(state, backoff_minutes=None, quiet_since=None))
    if any(m.working for m in members):
        return Decision("busy", replace(state, backoff_minutes=backoff, quiet_since=None))
    quiet_since = now if state.quiet_since is None else state.quiet_since
    idle_since = max((m.active_at for m in members if m.active_at is not None), default=quiet_since)
    since_nudge = math.inf if state.last_nudge is None else now - state.last_nudge
    pending = replace(state, backoff_minutes=backoff, quiet_since=quiet_since)
    if (
        now - idle_since < settings.idle_minutes * 60
        or since_nudge < (backoff or settings.idle_minutes) * 60
    ):
        return Decision("waiting", pending)
    count = len(settings.members)
    passed_over = attached() | held
    turn = next(
        (
            state.turn + step
            for step in range(count)
            if settings.members[(state.turn + step) % count] not in passed_over
        ),
        None,
    )
    if turn is None:
        return Decision("provider-out" if held else "attached", pending)
    target = settings.members[turn % count]
    return Decision(
        "sent",
        State(
            last_nudge=now,
            nudged=target,
            backoff_minutes=min(
                (backoff or settings.idle_minutes) * 2, settings.max_backoff_minutes
            ),
            turn=turn + 1,
            quiet_since=quiet_since,
        ),
        target,
    )


def message(settings: NudgeSettings) -> str:
    return settings.message.replace("{minutes}", str(settings.idle_minutes))


def trigger_id(sent: Mapping[str, object], nonce: str) -> str | None:
    target, at = sent.get("target"), sent.get("at")
    if "message" in sent and isinstance(target, str) and isinstance(at, int):
        return f"nudge:{target}__{at}-{nonce}"
    return None
