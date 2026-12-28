from __future__ import annotations

import json
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.fleet_cycle import cycle_shutdown
from slimemold.fleet_cycle.cycle_record import Asked
from slimemold.providers import pace, pace_config, provider_plan, provider_started, provider_switch
from slimemold.providers.pace_notice_config import DEFAULT_TEXT, Settings
from slimemold.providers.provider_record import valid_provider
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import printable
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.runtime.self_exit import processes
from slimemold.scheduler.clock_io import ServiceError, Services, addressed, identifier, rows
from slimemold.sessions import terminal

if TYPE_CHECKING:
    from slimemold.providers.pace import Standing

NAME = "pace-notices.json"
LIMIT = 1024 * 1024
EVENT = "pace-notice"
ERRORS = (
    OSError,
    ValueError,
    RecursionError,
    ServiceError,
    sqlite3.Error,
    subprocess.SubprocessError,
)
type Report = Callable[[dict[str, object]], None]


def paused(*, service: bool) -> bool:
    try:
        policy = service_policy.installed_policy()
    except FileNotFoundError:
        return service
    except service_policy.POLICY_ERRORS:
        return True
    return service_policy.pause_decision(policy.pause_marker).decision != "allowed"


def for_tick(
    config: Path, state: Path, services: Services, sync: SyncSettings | None
) -> Pacing | Configuration | None:
    if sync is None:
        return None
    try:
        settings = pace_config.load_settings(config.with_name(pace_config.CONFIG))
        if settings is None or settings.notices is None:
            return Configuration(state, None) if (state / NAME).exists() else None
        permitted = services.clock_recipients
        allowed = recipient_list.listed(config, sync) if permitted is None else permitted
    except ERRORS as exc:
        return Configuration(state, printable(exc))
    return Pacing(
        settings.notices,
        config.parent,
        state,
        services,
        allowed,
        partial(pace.standings, state, settings),
        lambda standing, now: pace.room_after_next_day(standing, settings, now),
        partial(paused, service=permitted is not None),
        Day(settings.zone, settings.day_start),
    )


def current(standing: Standing, now: float) -> bool:
    return standing.known or active_pin(standing, now)


def active_pin(standing: Standing, now: float) -> bool:
    return standing.pinned_until is not None and standing.pinned_until > now


@dataclass(frozen=True)
class Day:
    zone: ZoneInfo
    start: time

    def local(self, at: float) -> str:
        return datetime.fromtimestamp(at, self.zone).strftime("%Y-%m-%d at %H:%M %Z")

    def next_change(self, standing: Standing, next_room: float | None, now: float) -> str:
        if standing.pinned_until is not None and active_pin(standing, now):
            return f"when the pin expires at {self.local(standing.pinned_until)}"
        local = datetime.fromtimestamp(now, self.zone)
        boundary = datetime.combine(local.date(), self.start, self.zone)
        if boundary <= local:
            boundary += timedelta(days=1)
        if (
            standing.resets_at is not None
            and standing.resets_at > now
            and (
                standing.resets_at <= boundary.timestamp()
                or (next_room is not None and next_room == standing.room)
            )
        ):
            return f"at the reset on {self.local(standing.resets_at)}"
        return f"at the next share increase on {self.local(boundary.timestamp())}"


def words(standing: Standing, change: str, text: str) -> str:
    room = standing.room
    period = "monthly" if standing.window == "monthly" else "weekly"
    if room is None:
        usage = f"its {period} usage is unknown"
    elif room == 0:
        usage = f"it is at its {period} share"
    else:
        direction = "under" if room > 0 else "over"
        usage = f"it is {abs(room):.1f} percentage points {direction} its {period} share"
    return (
        f"The {standing.subscription} subscription is at {standing.level} and {usage}. "
        f"The next chance for that to change is {change}. {text}"
    )


@dataclass(frozen=True)
class Pending:
    key: str
    text: str
    message: str | None = None


@dataclass(frozen=True)
class Mark:
    session_id: str
    pid: int
    started_at: str
    subscription: str
    level: str
    pending: Pending | None = None


def read_mark(value: object) -> Mark:
    match value:
        case {
            "session_id": str(session_id),
            "pid": int(pid),
            "started_at": str(started_at),
            "subscription": str(provider),
            "level": str(level),
            "pending": pending,
        } if type(pid) is int and pid > 0 and valid_provider(provider) and level in DEFAULT_TEXT:
            match pending:
                case None:
                    return Mark(identifier(session_id), pid, started_at, provider, level)
                case {"key": str(key), "text": str(text), "message": str() | None as message}:
                    delivery = Pending(
                        identifier(key), text, None if message is None else identifier(message)
                    )
                    return Mark(identifier(session_id), pid, started_at, provider, level, delivery)
    raise ValueError(f"unexpected contents in {NAME}")


@dataclass(frozen=True)
class Ignored:
    session_id: str
    pid: int | None
    started_at: str | None
    reason: str


@dataclass(frozen=True)
class Memory:
    marks: dict[str, Mark]
    ignored: dict[str, Ignored]
    config_issue: str | None = None


def read_ignored(value: object) -> Ignored:
    match value:
        case {
            "session_id": str(session_id),
            "pid": int() | None as pid,
            "started_at": str() | None as started_at,
            "reason": str(reason),
        } if pid is None or (type(pid) is int and pid > 0):
            return Ignored(identifier(session_id), pid, started_at, reason)
    raise ValueError(f"unexpected contents in {NAME}")


def load(path: Path) -> Memory:
    raw = read_file(path, LIMIT, private=True)
    if raw is None:
        return Memory({}, {})
    match json.loads(raw):
        case {
            "version": int(version),
            "marks": dict(marks),
            "ignored": dict(ignored),
            "config_issue": str() | None as error,
        } if (
            type(version) is int
            and version == 1
            and all(valid_name(name) for name in marks.keys() | ignored.keys())
        ):
            return Memory(
                {name: read_mark(value) for name, value in marks.items()},
                {name: read_ignored(value) for name, value in ignored.items()},
                error,
            )
    raise ValueError(f"unexpected contents in {NAME}")


def save(path: Path, memory: Memory) -> None:
    text = json.dumps({"version": 1, **asdict(memory)}, sort_keys=True) + "\n"
    if len(text.encode()) > LIMIT:
        raise ValueError(f"{NAME} exceeds its size limit")
    replace_file(path, text, durable=True)


def next_mark(mark: Mark, before: Mark | None, pending: Callable[[], Pending]) -> Mark | None:
    if before is not None and replace(before, level=mark.level, pending=None) == mark:
        return before if before.level == mark.level else replace(mark, pending=pending())
    return None if mark.level == "ok" else replace(mark, pending=pending())


def new_key() -> str:
    return f"pace-notice-{uuid4().hex}"


def delivery(services: Services, item: Asked, pending: Pending) -> tuple[str, str]:
    session = item.session_id
    if pending.message is not None:
        stored = rows(services.call("bellhop", "status", pending.message), "messages")
        message = next((row for row in stored if row.get("id") == pending.message), None)
    else:
        services.check_recipient(item.agent)
        try:
            reply = services.call(
                "bellhop",
                "send",
                "--session-only",
                session,
                pending.text,
                "--urgency",
                "idle",
                "--key",
                pending.key,
                *services.sender,
            )
        except ServiceError as exc:
            if "message" not in exc.payload:
                raise
            reply = exc.payload
        message = reply.get("message")
    if not isinstance(message, dict) or not addressed(message, session, pending.key):
        raise ValueError("Bellhop did not return a receipt for this notice")
    message_id = identifier(message.get("id"))
    match message.get("state"):
        case "confirmed":
            return "sent", message_id
        case "sent" if message.get("detail") != "outcome unknown":
            return "sent", message_id
        case "pending" | "sending" | "sent":
            return "pending", message_id
        case "failed":
            return "failed", message_id
    raise ValueError("Bellhop returned an unrecognized notice state")


@dataclass(frozen=True)
class Configuration:
    state: Path
    reason: str | None

    def hold(self, agent: str, now: float, report: Report) -> None:
        return None

    def notices(self, now: float, report: Report, *, apply: bool) -> None:
        if apply:
            path = self.state / NAME
            try:
                memory = load(path)
                if memory.config_issue == self.reason:
                    return
                save(path, replace(memory, config_issue=self.reason))
            except ERRORS as exc:
                if self.reason is not None:
                    report({"event": EVENT, "status": "error", "reason": printable(exc)})
                return
        if self.reason is not None:
            report({"event": EVENT, "status": "error", "reason": self.reason})


@dataclass
class Round:
    path: Path
    memory: Memory
    now: float
    report: Report
    apply: bool

    def save(self, memory: Memory) -> None:
        save(self.path, memory)
        self.memory = memory

    def keep(self, agent: str, mark: Mark) -> None:
        self.save(replace(self.memory, marks={**self.memory.marks, agent: mark}))

    def ignore(self, item: Asked, reason: str) -> None:
        current = Ignored(item.session_id, item.pid, item.process_started_at, reason)
        if self.apply:
            if self.memory.ignored.get(item.agent) == current:
                return
            self.save(replace(self.memory, ignored={**self.memory.ignored, item.agent: current}))
        self.report({**subject(item.agent, item.session_id), "status": "ignored", "reason": reason})

    def verified(self, agent: str) -> None:
        if self.apply and agent in self.memory.ignored:
            remaining = {
                name: issue for name, issue in self.memory.ignored.items() if name != agent
            }
            self.save(replace(self.memory, ignored=remaining))


def subject(agent: str, session: str) -> dict[str, object]:
    return {"event": EVENT, "target": agent, "session_id": session}


@dataclass(frozen=True)
class Pacing:
    settings: Settings
    config: Path
    state: Path
    services: Services
    allowed: frozenset[str]
    standings: Callable[[float], Mapping[str, Standing]]
    next_room: Callable[[Standing, float], float | None]
    paused: Callable[[], bool]
    day: Day

    def hold(self, agent: str, now: float, report: Report) -> str | None:
        if agent not in self.settings.skip_at_stop or agent in self.settings.exempt:
            return None
        try:
            history = provider_started.load(self.config).get(agent, ())
            provider = history[-1][1] if history and history[-1][0] <= now else None
            if (
                provider is not None
                and (standing := self.standings(now).get(provider)) is not None
                and standing.level == "stop"
                and current(standing, now)
            ):
                return f"{provider} subscription is at stop"
        except ERRORS as exc:
            report({"event": EVENT, "status": "error", "reason": printable(exc)})
        return None

    def notices(self, now: float, report: Report, *, apply: bool) -> None:
        if self.paused():
            return
        allowed = self.allowed - self.settings.exempt
        path = self.state / NAME
        try:
            batch = Round(path, load(path), now, report, apply)
            if apply and batch.memory.config_issue is not None:
                batch.save(replace(batch.memory, config_issue=None))
            if not allowed:
                return
            standings = self.standings(now)
            store = binding_store(self.services.env)
            if not standings or not store.exists():
                return
            bindings = terminal.bound_sessions(store)
            items, _ = cycle_shutdown.listed(
                {name: bindings[name] for name in allowed & bindings.keys()}
            )
            if not items:
                return
            history, table = provider_started.load(self.config), processes()
            sessions = Counter(binding.session_id for binding in bindings.values())
            for item in items:
                seen = cycle_shutdown.seen(item, table)
                if seen == "running" and sessions[item.session_id] == 1:
                    self.observe(item, history.get(item.agent, ()), standings, batch)
                elif seen != "ended":
                    batch.ignore(item, "running session could not be verified")
        except ERRORS as exc:
            report({"event": EVENT, "status": "error", "reason": printable(exc)})

    def observe(
        self,
        item: Asked,
        history: Sequence[provider_started.Change],
        standings: Mapping[str, Standing],
        batch: Round,
    ) -> None:
        if item.pid is None or item.process_started_at is None:
            return
        session = provider_plan.Session(
            item.harness, True, provider_plan.started(item.process_started_at)
        )
        subscription = provider_switch.runs_on(session, history)
        if subscription is None:
            batch.ignore(item, "session subscription could not be verified")
            return
        batch.verified(item.agent)
        standing = standings.get(subscription)
        if standing is not None and current(standing, batch.now):
            mark = Mark(
                item.session_id, item.pid, item.process_started_at, subscription, standing.level
            )
            self.one_notice(item, mark, standing, batch)

    def one_notice(self, item: Asked, mark: Mark, standing: Standing, batch: Round) -> None:
        event = {
            **subject(item.agent, mark.session_id),
            "subscription": mark.subscription,
            "level": mark.level,
            "reason": f"{mark.subscription} subscription is at {mark.level}",
        }

        def request() -> Pending:
            room = self.next_room(standing, batch.now)
            change = self.day.next_change(standing, room, batch.now)
            return Pending(new_key(), words(standing, change, self.settings.text[mark.level]))

        before = batch.memory.marks.get(item.agent)
        try:
            after = next_mark(mark, before, request)
            if after is None or (pending := after.pending) is None:
                return
            if not batch.apply:
                if pending.message is None:
                    batch.report({**event, "status": "preview", "text": pending.text})
                else:
                    batch.report({**event, "status": "pending", "message": pending.message})
                return
            if after != before:
                batch.keep(item.agent, after)
            if self.paused():
                return
            status, message = delivery(self.services, item, pending)
            if status == "failed":
                refreshed = replace(pending, key=new_key(), message=None)
            elif status == "pending":
                refreshed = replace(pending, message=message)
            else:
                refreshed = None
            if refreshed != pending:
                batch.keep(item.agent, replace(after, pending=refreshed))
                batch.report({**event, "status": status, "message": message})
        except ERRORS as exc:
            batch.report({**event, "status": "error", "reason": printable(exc)})
