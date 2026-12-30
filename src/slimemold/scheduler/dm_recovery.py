import json
import os
import re
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from slimemold.adapters.codex.codex_exit import CODEX_EXITS
from slimemold.diagnostics.alerts import lock
from slimemold.runtime.events import Sink, stamp
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import HOME_KEYS, valid_name
from slimemold.runtime.store import STORE_ERRORS, named_since
from slimemold.scheduler.clock_io import (
    CLOCK,
    JSON,
    ServiceError,
    Services,
    identifier,
    inventory,
    message_object,
    rows,
)
from slimemold.scheduler.journal import DAY, BusyError, message_id, tick_lock

EVENT = "dm-recovery"
LEDGER = "dm-recovery.json"
PAGES = 4
PAGE_SIZE = 50
CAPACITY = 4096
LEDGER_BYTES = CAPACITY * 48
LEDGER_COLUMNS = 2
MAX_EPOCH = 253402300800
ROUND_SECONDS = 45
READ_SECONDS = 5
WAKE_SECONDS = 15
MAX_INPUT_BYTES = 1024 * 1024
CODEX_SECONDS = 6
SAVE_SECONDS = 1
UNKNOWN = "outcome unknown"
SPORE = re.compile(r"spore-[0-9a-f]{32}")
SOURCE_ERRORS = (OSError, ValueError, ServiceError, RecursionError)


class Unavailable(ValueError):
    pass


class TimeBudget(Unavailable):
    pass


@dataclass(frozen=True)
class Candidate:
    id: str
    recipient: str
    created: float
    away: bool


def name(value: object) -> str:
    if not isinstance(value, str) or not valid_name(value):
        raise ValueError("invalid agent name")
    return value


def callboard_roster(services: Services, timeout: float) -> dict[str, JSON]:
    try:
        reply = services.call("callboard", "--as", CLOCK, "who", timeout=timeout)
        if (
            type(reply.get("schema_version")) is not int
            or reply["schema_version"] != 1
            or warnings(reply)
        ):
            raise ValueError("unverifiable Callboard roster")
        participants: dict[str, JSON] = {}
        for row in rows(reply, "participants"):
            handle = name(row.get("handle"))
            if handle in participants or "route" not in row or "away" not in row:
                raise ValueError("invalid Callboard participant")
            participants[handle] = row
        return participants
    except SOURCE_ERRORS as exc:
        raise Unavailable("Callboard roster unavailable") from exc


def candidate(row: JSON) -> Candidate:
    away = row.get("away")
    created = row.get("created_at")
    if not isinstance(away, bool) or not isinstance(created, str):
        raise Unavailable("invalid recovery candidate")
    instant = datetime.fromisoformat(created)
    if instant.utcoffset() is None:
        raise ValueError("recovery timestamp needs a timezone")
    return Candidate(
        message_id(row.get("id")), name(row.get("recipient")), instant.timestamp(), away
    )


def warnings(payload: JSON) -> list[str]:
    values = payload.get("warnings")
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("invalid service warnings")
    return list(values)


@dataclass(frozen=True)
class Page:
    messages: tuple[Candidate, ...]
    cursor: str | None
    skipped: int
    incomplete: bool


def page(payload: JSON) -> Page:
    warnings(payload)
    cursor = payload.get("next_cursor")
    incomplete = payload.get("incomplete")
    if (
        type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 1
        or "next_cursor" not in payload
        or (cursor is not None and (not isinstance(cursor, str) or not cursor))
        or not isinstance(incomplete, bool)
    ):
        raise ValueError("invalid recovery page")
    messages = rows(payload, "candidates")
    if len(messages) > PAGE_SIZE:
        raise ValueError("recovery page exceeds its requested size")
    return Page(tuple(map(candidate, messages)), cursor, len(rows(payload, "skipped")), incomplete)


def read_regular(path: Path, limit: int = MAX_INPUT_BYTES, *, follow: bool = True) -> str:
    flags = os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("recovery input is not a regular file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("oversized recovery input")
    return raw.decode("utf-8")


def load(path: Path) -> dict[str, int]:
    try:
        raw = read_regular(path, LEDGER_BYTES, follow=False)
    except FileNotFoundError:
        return {}
    data = json.loads(raw)
    if not isinstance(data, list) or len(data) > CAPACITY:
        raise ValueError("invalid recovery ledger")
    attempts: dict[str, int] = {}
    for entry in data:
        if not isinstance(entry, list) or len(entry) != LEDGER_COLUMNS or type(entry[1]) is not int:
            raise ValueError("invalid recovery ledger row")
        key = message_id(entry[0])
        if key in attempts or not 0 < entry[1] < MAX_EPOCH:
            raise ValueError("invalid recovery ledger attempt")
        attempts[key] = entry[1]
    return attempts


def save(path: Path, attempts: Mapping[str, int]) -> None:
    replace_file(path, json.dumps(list(attempts.items())) + "\n", durable=True)


def waiting(
    messages: Sequence[Candidate], attempts: Mapping[str, int], allowed: frozenset[str], now: float
) -> list[Candidate]:
    return [
        item
        for item in messages
        if item.recipient in allowed
        and not SPORE.fullmatch(item.recipient)
        and not item.away
        and now - DAY <= item.created <= now
        and item.id not in attempts
    ]


def wake_reply(payload: JSON, agent: str, key: str) -> str:
    notes = warnings(payload)
    if any(warning.startswith(f"cannot launch '{agent}':") for warning in notes):
        return "failed"
    sent = message_object(payload)
    target, detail = sent.get("target"), sent.get("detail")
    if (
        sent.get("key") != key
        or not isinstance(target, dict)
        or target.get("kind") != "agent"
        or target.get("agent") != agent
        or any(warning.startswith(f"key '{key}' is already stored ") for warning in notes)
    ):
        return UNKNOWN
    if sent.get("state") == "failed":
        return "failed"
    if sent.get("state") in ("pending", "sending", "sent", "confirmed") and not (
        isinstance(detail, str) and detail.startswith(UNKNOWN)
    ):
        if sent.get("route") == "launch":
            return "wake accepted"
        if isinstance(target.get("session_id"), str):
            return "pointer accepted"
    return UNKNOWN


@dataclass(frozen=True)
class Recovery:
    services: Services
    sink: Sink
    deadline: float

    def note(self, status: str, **fields: object) -> None:
        self.sink.write(stamp({"event": EVENT, "status": status, **fields}, time.time()))

    def remaining(self, reserve: float = 0) -> float:
        left = self.deadline - time.monotonic() - reserve
        if left <= 0:
            raise TimeBudget("recovery time budget exhausted")
        return left

    def candidates(self, through: frozenset[str] | None = None) -> list[Candidate]:
        messages: list[Candidate] = []
        cursors: set[str] = set()
        seen: set[str] = set()
        cursor: str | None = None
        skipped = 0
        incomplete = capped = False
        for _ in range(PAGES):
            timeout = min(READ_SECONDS, self.remaining())
            try:
                current = page(
                    self.services.call(
                        "callboard",
                        "--as",
                        CLOCK,
                        "admin",
                        "recovery-candidates",
                        "--limit",
                        str(PAGE_SIZE),
                        *(("--cursor", cursor) if cursor else ()),
                        timeout=timeout,
                    )
                )
                for item in current.messages:
                    if item.id in seen:
                        raise ValueError("duplicate recovery candidate")
                    seen.add(item.id)
                    messages.append(item)
                cursor = current.cursor
                if cursor is not None and cursor in cursors:
                    raise ValueError("repeated recovery cursor")
            except SOURCE_ERRORS as exc:
                raise Unavailable("Callboard recovery candidates unavailable") from exc
            incomplete |= current.incomplete
            skipped += current.skipped
            if cursor is None or (through is not None and through <= seen):
                break
            cursors.add(cursor)
        else:
            capped = True
        if skipped or (through is None and incomplete) or capped:
            self.note(
                "candidate scan",
                skipped=skipped,
                incomplete=incomplete,
                page_limit=capped,
            )
        return sorted(messages, key=lambda item: item.created)

    def roster(self) -> dict[str, JSON]:
        return callboard_roster(self.services, min(READ_SECONDS, self.remaining()))

    def routed(self, agent: str, roster: Mapping[str, JSON]) -> bool:
        participant = roster.get(agent, {})
        if participant.get("kind") != "agent" or participant.get("route") != agent:
            self.note("held", target=agent, reason="Callboard handle does not route to that agent")
            return False
        if participant["away"] is not None:
            self.note("held", target=agent, reason="Callboard recipient away")
            return False
        return True

    def inventory(self, kind: str) -> JSON:
        timeout = min(READ_SECONDS, self.remaining())
        try:
            reply = self.services.call(
                "bellhop",
                kind,
                *(("--read-only", "--no-probe") if kind == "sessions" else ()),
                timeout=timeout,
            )
            if type(reply.get("schema_version")) is not int or reply["schema_version"] != 1:
                raise ValueError("unrecognized Bellhop inventory schema")
            warnings(reply)
            inventory(reply, kind)
            return reply
        except SOURCE_ERRORS as exc:
            raise Unavailable("Bellhop inventory unavailable") from exc

    def stopped(self, agent: str) -> bool:
        agents = self.inventory("agents")
        sessions = self.inventory("sessions")
        try:
            matches = [row for row in rows(agents, "agents") if row.get("agent") == agent]
            if not matches or (len(matches) == 1 and matches[0].get("configured") is False):
                self.note("not stopped", target=agent, reason="not configured")
                return False
            if (
                len(matches) != 1
                or matches[0].get("configured") is not True
                or matches[0].get("harness") not in HOME_KEYS
                or "binding" not in matches[0]
            ):
                self.note("held", target=agent, reason="unrecognized Bellhop agent record")
                return False
            for row in rows(sessions, "sessions"):
                identifier(row.get("session_id"))
                if "agent" not in row:
                    raise ValueError("session binding missing")
                if row["agent"] is not None:
                    identifier(row["agent"])
            binding = matches[0]["binding"]
            if isinstance(binding, dict) and binding.get("state") == "failed":
                if binding.get("session_id") is None:
                    self.note("not stopped", target=agent, reason="no confirmed exit")
                    return False
                if binding.get("detail") in CODEX_EXITS:
                    self.remaining(CODEX_SECONDS)
            payloads = {"agents": agents, "sessions": sessions}
            view = self.services.inspect(agent, observe=payloads.__getitem__)
        except TimeBudget:
            raise
        except SOURCE_ERRORS as exc:
            raise Unavailable("Bellhop inventory unavailable") from exc
        if view.live is None and view.blocked is None and not view.failed_before_ready:
            return True
        self.note("not stopped", target=agent, reason="live or unresolved binding")
        return False

    def wake(self, agent: str, ids: list[str]) -> None:
        first = ids[0]
        key = f"slimemold-dm-recovery-{first}"
        note = f"Unreached direct message {first}; read it with: callboard read {first}"
        if len(ids) > 1:
            note += f". Check callboard inbox for {len(ids) - 1} more unreached direct messages."
        status = UNKNOWN
        try:
            reply = self.services.call(
                "bellhop",
                "send",
                agent,
                note,
                "--wake",
                "--key",
                key,
                *self.services.sender,
                timeout=WAKE_SECONDS,
            )
            status = wake_reply(reply, agent, key)
        except ServiceError as exc:
            error = exc.payload.get("error")
            stored = exc.payload.get("message")
            detail = stored.get("detail") if isinstance(stored, dict) else None
            if (
                isinstance(error, dict)
                and error.get("code") == "launch_failed"
                and not (isinstance(detail, str) and detail.startswith(UNKNOWN))
            ):
                status = "failed"
        except (OSError, ValueError, RecursionError):
            pass
        self.note(status, target=agent, message=first, messages=ids)

    def check_gate(self, agent: str, gate: Callable[[str], str | None]) -> bool:
        try:
            reason = gate(agent)
        except SOURCE_ERRORS as exc:
            raise Unavailable("recovery send gate unavailable") from exc
        if reason is None:
            return True
        self.note("held", target=agent, reason=reason)
        return False

    def run(self, path: Path, allowed: frozenset[str], gate: Callable[[str], str | None]) -> None:
        try:
            stored = load(path)
            now = time.time()
            attempts = {key: at for key, at in stored.items() if at + DAY >= now}
            if attempts != stored:
                save(path, attempts)
        except SOURCE_ERRORS as exc:
            raise Unavailable("recovery ledger unreadable or unwritable") from exc
        ready = waiting(self.candidates(), attempts, allowed, time.time())
        if not ready:
            return
        roster = self.roster()
        with tick_lock(path.parent):
            self.send_batch(path, ready, roster, attempts, gate)

    def send_batch(
        self,
        path: Path,
        ready: list[Candidate],
        roster: Mapping[str, JSON],
        attempts: dict[str, int],
        gate: Callable[[str], str | None],
    ) -> None:
        for agent in dict.fromkeys(item.recipient for item in ready):
            self.remaining(WAKE_SECONDS + SAVE_SECONDS)
            if not self.routed(agent, roster) or not self.stopped(agent):
                continue
            fresh = self.candidates(frozenset(item.id for item in ready if item.recipient == agent))
            if not self.routed(agent, self.roster()) or not self.check_gate(agent, gate):
                continue
            now = time.time()
            ids = [item.id for item in waiting(fresh, attempts, frozenset({agent}), now)]
            if not ids:
                continue
            self.remaining(WAKE_SECONDS + SAVE_SECONDS)
            if len(attempts) + len(ids) > CAPACITY:
                raise Unavailable("recovery ledger full")
            # Round up so an attempt cannot expire before its message becomes ineligible.
            reserved = {**attempts, **dict.fromkeys(ids, int(now) + 1)}
            try:
                persist(path, reserved)
                permitted = self.check_gate(agent, gate)
                self.remaining(WAKE_SECONDS)
            except Unavailable:
                persist(path, attempts)
                raise
            if not permitted:
                persist(path, attempts)
                continue
            attempts = reserved
            self.wake(agent, ids)


def persist(path: Path, attempts: Mapping[str, int]) -> None:
    try:
        save(path, attempts)
    except SOURCE_ERRORS as exc:
        raise Unavailable("recovery ledger unwritable") from exc


def recover(
    state: Path,
    services: Services,
    allowed: frozenset[str],
    gate: Callable[[str], str | None],
    sink: Sink,
) -> None:
    recovery = Recovery(services, sink, time.monotonic() + ROUND_SECONDS)
    try:
        with lock(state / "dm-recovery.lock"):
            recovery.run(state / LEDGER, allowed, gate)
    except (BlockingIOError, BusyError):
        return
    except Unavailable as exc:
        recovery.note("skipped", reason=str(exc))
    except OSError:
        recovery.note("skipped", reason="recovery lock unavailable")


DIGEST_SEEN = "dm-recovery-events"


def digest_notices(
    store: Path, since: int, until: int, seen: Sequence[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    after = int(seen[0]) if len(seen) == 1 and re.fullmatch(r"[0-9]{1,18}", seen[0]) else 0
    try:
        try:
            store.stat()
        except FileNotFoundError:
            return (), tuple(seen)
        page = named_since(store, EVENT, since, after=after, until=until)
    except STORE_ERRORS:
        return ("Direct-message recovery history unavailable.",), tuple(seen)
    notices: list[str] = ["Direct-message recovery history is incomplete."] if page.problems else []
    for row in page.records:
        body = row.entry.body
        status, agent, ids = body.get("status"), body.get("target"), body.get("messages")
        if status not in ("failed", UNKNOWN) or not isinstance(ids, list) or not ids:
            continue
        try:
            message = message_id(ids[0])
            recipient = name(agent)
        except ValueError:
            continue
        suffix = f" (+{len(ids) - 1} more)" if len(ids) > 1 else ""
        notices.append(f"Direct-message wake {status}: {recipient}, {message}{suffix}")
    return tuple(notices), (str(page.last),) if page.last else ()
