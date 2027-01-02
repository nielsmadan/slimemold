import json
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from slimemold.adapters.codex.codex_exit import (
    CODEX_EXITS,
    CodexGeneration,
    capture,
    gone_in_round,
    server_gone,
    teardown_complete,
)
from slimemold.providers import provider_record
from slimemold.runtime import start_record
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.journal import Intent, message_id
from slimemold.scheduler.schedule import Slot

JSON = dict[str, Any]
START_PROMPT = (
    "Scheduled start. Consult your standing instructions. No task is assigned by this notification."
)
HISTORY_LIMIT = 100
CLOCK = "slimemold-clock"
BOARD_SECONDS = 12
LAUNCH_TIMEOUT = 105
EXIT_STEP = (
    "in Codex call the no-argument slimemold.exit tool; otherwise run `slimemold exit` "
    "as a standalone Bash tool call. If unavailable or refused, defer."
)


def child_environment(parent: Mapping[str, str]) -> dict[str, str]:
    keys = {
        "HOME",
        "ANTIGRAVITY_HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "TERM",
        "PATH",
        "TMPDIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "BELLHOP_HOOKLINESINKER",
        "BELLHOP_RUNTIME_DIR",
    }
    return {k: v for k, v in parent.items() if k in keys or k.startswith("LC_")}


class ServiceError(RuntimeError):
    def __init__(self, detail: str, payload: JSON | None = None):
        super().__init__(detail)
        self.payload = payload or {}


class NoConversation(ServiceError):
    pass


class DeliveryFailed(ServiceError):
    pass


def request(args: Sequence[str], env: Mapping[str, str], timeout: float) -> JSON:
    try:
        p = subprocess.run(
            [*args, "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ServiceError(f"{args[0]} {args[1]} timed out; outcome unknown") from exc
    payload = json.loads(p.stdout)
    if not isinstance(payload, dict):
        raise ServiceError(f"{args[0]}: expected JSON object")
    if p.returncode or payload.get("status") != "ok":
        error = payload.get("error")
        detail = error.get("message") if isinstance(error, dict) else None
        if (
            args[0] == "callboard"
            and isinstance(error, dict)
            and error.get("code") == "conversation_not_found"
        ):
            raise NoConversation("no existing Callboard conversation")
        raise ServiceError(f"{args[0]} {args[1]}: {detail or 'failed'}", payload)
    return payload


def rows(obj: JSON, key: str) -> list[JSON]:
    items = obj.get(key)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError(f"invalid {key} response")
    return items


def inventory(obj: JSON, key: str) -> list[JSON]:
    warnings = obj.get("warnings", [])
    if not isinstance(warnings, list):
        raise ServiceError("invalid bellhop inventory warnings")
    for warning in warnings:
        if not isinstance(warning, str) or not warning.startswith(
            ("hooklinesinker reports: sink ", "stopped checking routes after ")
        ):
            raise ServiceError(f"cannot establish a complete bellhop inventory: {warning}")
    return rows(obj, key)


def message_object(obj: JSON) -> JSON:
    message = obj.get("message")
    if isinstance(message, dict):
        return message
    raise ServiceError("service returned no message object")


def identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
        raise ValueError("invalid service identifier")
    return value


@dataclass(frozen=True)
class Snapshot:
    live: str | None
    seen: frozenset[str]
    cause: str | None = None
    blocked: str | None = None
    failed_before_ready: bool = False
    codex: bool = False
    harness: str | None = None
    phase: str | None = None
    ended: str | None = None


def confirmed_exit(
    reason: object, sid: str | None, codex_gone: Callable[[str], bool] | None
) -> bool:
    if reason in CODEX_EXITS:
        return sid is not None and codex_gone is not None and codex_gone(sid)
    return reason == "process exited"


def snapshot(
    agent: str, agents: JSON, sessions: JSON, codex_gone: Callable[[str], bool] | None = None
) -> Snapshot:
    listed = inventory(sessions, "sessions")
    seen = frozenset(identifier(s.get("session_id")) for s in listed)
    row = next((a for a in inventory(agents, "agents") if a.get("agent") == agent), None)
    if row is None or row.get("configured") is not True:
        raise ValueError(f"agent is not configured in bellhop: {agent}")
    configured = row.get("harness")
    codex = configured == "codex"
    bound = row["binding"]
    if bound is None:
        blocked = (
            "inconsistent session binding" if any(s.get("agent") == agent for s in listed) else None
        )
        return Snapshot(None, seen, blocked=blocked, codex=codex)
    if not isinstance(bound, dict):
        raise ServiceError("invalid bellhop binding")
    sid, state, cause = bound.get("session_id"), bound.get("state"), bound.get("cause")
    if sid is not None:
        sid = identifier(sid)
    if state == "live":
        own = next(
            (
                s
                for s in listed
                if s["session_id"] == sid and s.get("agent") == agent and s.get("reachable") is True
            ),
            None,
        )
        if sid and own is not None:
            harness = own.get("harness")
            codex = (harness or configured) == "codex"
            raw_phase = own.get("phase")
            phase = raw_phase if isinstance(raw_phase, str) else None
            return Snapshot(sid, seen, cause, codex=codex, harness=harness, phase=phase)
        return Snapshot(None, seen, cause, "live binding not confirmed reachable", codex=codex)
    if state == "failed" and sid not in seen and not any(s.get("agent") == agent for s in listed):
        reason = bound.get("detail")
        if confirmed_exit(reason, sid, codex_gone):
            return Snapshot(None, seen, cause, codex=reason in CODEX_EXITS, ended=sid)
        if isinstance(reason, str) and (
            reason == "start failed: the agent's tmux pane closed before it was ready"
            or reason.startswith(
                ("start failed: tmux did not run:", "start failed: tmux new-session failed:")
            )
        ):
            return Snapshot(None, seen, cause, failed_before_ready=True, codex=codex)
    return Snapshot(
        None,
        seen,
        cause,
        f"unresolved bellhop binding ({state}: {bound.get('detail')})",
        codex=codex,
    )


def notice(slot: Slot, old: str) -> str:
    if not valid_name(slot.job.agent) or slot.job.action != "restart":
        raise ValueError("restart notice requires a valid restart job")
    return (
        f"Scheduled restart {slot.key} for session {identifier(old)}. Verify pending/{slot.key}.json under your configured scheduler state directory. "
        f"Do not act if the record is missing, names a different session, or Unix time has reached {slot.expires}. "
        f"At a safe stopping point save memory.md and state/current.md, then {EXIT_STEP} "
        "If busy, defer. Do not launch a replacement."
    )


def to_session(msg: Mapping[str, object], sid: str) -> bool:
    target = msg.get("target")
    return (
        isinstance(target, dict)
        and target.get("kind") == "session"
        and target.get("session_id") == sid
    )


def addressed(msg: object, sid: str, key: str) -> bool:
    return isinstance(msg, dict) and msg.get("key") == key and to_session(msg, sid)


def failed_notice(msg: object, sid: str, key: str) -> bool:
    return isinstance(msg, dict) and msg.get("state") == "failed" and addressed(msg, sid, key)


class DeferredStart(ServiceError):
    def __init__(self, message: str, *, reason: str, retry_at: int | None = None) -> None:
        detail: dict[str, object] = {"code": reason}
        if retry_at is not None:
            detail["retry_at"] = retry_at
        # Intentionally omits "error" so cycle_start.request_reply treats this as transient.
        super().__init__(message, {"deferred": detail})
        self.reason = reason
        self.retry_at = retry_at


class ManagedStarter(Protocol):
    def __call__(  # noqa: PLR0913
        self,
        agent: str,
        *,
        source: str,
        cause: str,
        for_slot: str | None = None,
        cycle_id: str | None = None,
        within: float | None = None,
    ) -> tuple[str, str | None, str | None, int | None] | None: ...


@dataclass(frozen=True)
class Services:
    env: Mapping[str, str]
    clock_recipients: frozenset[str] | None = None
    config_dir: Path | None = None
    start_managed: ManagedStarter | None = None
    state_dir: Path | None = None

    def provider_hold(self, agent: str) -> str | None:
        home = Path(self.env.get("HOME") or Path.home())
        config_home = Path(self.env.get("XDG_CONFIG_HOME") or home / ".config")
        return provider_record.hold(
            self.config_dir or config_home / "slimemold", agent, time.time()
        )

    def check_provider_hold(self, agent: str) -> None:
        if reason := self.provider_hold(agent):
            raise ServiceError(reason, {"error": {"code": provider_record.HELD}})

    def call(self, *args: str, timeout: float = BOARD_SECONDS) -> JSON:
        return request(args, self.env, timeout)

    def check_recipient(self, agent: str) -> None:
        if self.clock_recipients is not None and agent not in self.clock_recipients:
            raise ValueError(f"{agent} is not in clock_recipients")

    def inspect(
        self,
        agent: str,
        prior: Intent | None = None,
        *,
        observe: Callable[[str], JSON] | None = None,
    ) -> Snapshot:
        self.check_recipient(agent)
        lookup = observe or (lambda kind: self.call("bellhop", kind))
        snap = snapshot(
            agent,
            lookup("agents"),
            lookup("sessions"),
            lambda sid: (
                self.gone(prior.generation)
                if prior and prior.old == sid and prior.generation
                else server_gone(self.env, agent, sid)
            ),
        )
        resolved = start_record.resolve_cause(
            self.state_dir,
            agent,
            snap.cause,
            session_id=snap.live,
            failed=snap.failed_before_ready,
        )
        return replace(snap, cause=resolved) if resolved != snap.cause else snap

    def generation(self, agent: str, sid: str) -> CodexGeneration:
        self.check_recipient(agent)
        return capture(self.env, agent, sid)

    def gone(self, generation: CodexGeneration) -> bool:
        return teardown_complete(self.env, generation)

    def gone_in_round(self, generations: set[CodexGeneration]) -> set[CodexGeneration]:
        return gone_in_round(self.env, generations)

    def listed(self, timeout: float) -> frozenset[str]:
        return frozenset(
            identifier(s.get("session_id"))
            for s in inventory(self.call("bellhop", "sessions", timeout=timeout), "sessions")
        )

    def board(self, *args: str) -> JSON:
        sender = ("--as", CLOCK) if self.clock_recipients is not None else ()
        return self.call("callboard", *sender, *args)

    def participants(self, agent: str, old: str) -> str:
        who = self.board("who")
        if not who.get("you"):
            raise ServiceError("no joined Callboard sender for the notice")
        sender = identifier(who["you"])
        people = rows(who, "participants")
        if self.clock_recipients is not None and (
            sender != CLOCK
            or not any(
                p.get("handle") == CLOCK and p.get("kind") == "human" and p.get("route") is None
                for p in people
            )
        ):
            raise ValueError("slimemold-clock must be a provisioned route-less participant")
        if not any(p.get("handle") == agent and p.get("route") in (agent, old) for p in people):
            raise ValueError("no matching Callboard participant for the bound agent")
        return sender

    def previous(self, agent: str, sender: str, body: str) -> str | None:
        try:
            messages = rows(
                self.board("history", "@" + agent, "--limit", str(HISTORY_LIMIT)), "messages"
            )
        except NoConversation:
            return None
        for m in messages:
            if m.get("sender") == sender and not isinstance(m.get("body"), str):
                raise ServiceError("invalid Callboard message body")
            if m.get("sender") == sender and m.get("body") == body:
                return message_id(m.get("id"))
        if len(messages) >= HISTORY_LIMIT:
            raise ServiceError("prior save request not confirmed; refusing to duplicate it")
        return None

    def post(self, slot: Slot, old: str, recovering: bool, before_write: Callable[[], None]) -> str:
        return self.store_notice(slot.job.agent, old, notice(slot, old), recovering, before_write)

    def store_notice(
        self, agent: str, old: str, body: str, recovering: bool, before_write: Callable[[], None]
    ) -> str:
        self.check_recipient(agent)
        sender = self.participants(agent, old)
        if recovering and (previous := self.previous(agent, sender, body)):
            return previous
        before_write()
        return message_id(message_object(self.board("dm", agent, body, "--no-ping")).get("id"))

    @property
    def sender(self) -> tuple[str, ...]:
        return ("--from", CLOCK) if self.clock_recipients is not None else ()

    def notify(self, old: str, key: str, message: str) -> str | None:
        return self.ring(
            old, key, f"Scheduled restart notice; read: callboard read {message_id(message)}"
        )

    def ring(self, old: str, key: str, text: str) -> str | None:
        try:
            response = self.call(
                "bellhop",
                "send",
                identifier(old),
                text,
                "--key",
                key,
                "--urgency",
                "now",
                *self.sender,
            )
        except ServiceError as exc:
            error = exc.payload.get("error")
            if (
                isinstance(error, dict)
                and error.get("code") == "push_rejected"
                and failed_notice(exc.payload.get("message"), old, key)
            ):
                raise DeliveryFailed("notice delivery failed") from exc
            raise
        stored = message_object(response)
        if failed_notice(stored, old, key):
            raise DeliveryFailed("notice delivery failed")
        if stored.get("state") not in ("pending", "sent", "confirmed", "sending"):
            raise ServiceError("unrecognized notice state")
        ring = stored.get("id")
        if not isinstance(ring, str) or not addressed(stored, old, key):
            return None
        try:
            return identifier(ring)
        except ValueError:
            return None

    def confirmed_rings(self, session_of: Mapping[str, str]) -> frozenset[str]:
        if not session_of:
            return frozenset()
        listed = self.call("bellhop", "status", *(identifier(ring) for ring in session_of))
        warnings = listed.get("warnings", [])
        if not isinstance(warnings, list):
            raise ServiceError("bellhop status: invalid warnings")
        unchecked = [w for w in warnings if not str(w).startswith("unknown message id ")]
        if unchecked:
            raise ServiceError(f"bellhop status: {unchecked[0]}")
        return frozenset(
            ring
            for message in rows(listed, "messages")
            if isinstance(ring := message.get("id"), str)
            and message.get("state") == "confirmed"
            and ring in session_of
            and to_session(message, session_of[ring])
        )

    def launch(self, slot: Slot, intent: Intent) -> None:
        cause = launch_cause(slot, intent)
        source = "restart" if slot.job.action == "restart" else "clock"
        self.request_start(
            slot.job.agent,
            cause=cause,
            key=cause,
            prompt=START_PROMPT,
            source=source,
            for_slot=slot.key,
        )

    def request_start(  # noqa: PLR0913
        self,
        agent: str,
        *,
        cause: str,
        key: str,
        prompt: str,
        within: float | None = None,
        source: str = "manual",
        for_slot: str | None = None,
        cycle_id: str | None = None,
    ) -> None:
        self.check_recipient(agent)
        if self.start_managed is not None:
            started = self.start_managed(
                agent,
                source=source,
                cause=cause,
                for_slot=for_slot,
                cycle_id=cycle_id,
                within=within,
            )
            if started is not None:
                outcome, reason, message, retry_at = started
                if outcome in ("started", "already_running"):
                    return
                if outcome == "deferred":
                    raise DeferredStart(
                        f"slimemold start {agent}: {message or reason or outcome}",
                        reason=reason or "deferred",
                        retry_at=retry_at,
                    )
                error: dict[str, object] = {"code": reason or "failed"}
                if retry_at is not None:
                    error["retry_at"] = retry_at
                raise ServiceError(
                    f"slimemold start {agent}: {message or reason or outcome}",
                    {"error": error},
                )
        self.check_provider_hold(agent)
        self.call(
            "bellhop",
            "launch",
            agent,
            "--cause",
            cause,
            *self.sender,
            "--key",
            key,
            "--prompt",
            prompt,
            *(() if within is None else ("--no-wait",)),
            timeout=LAUNCH_TIMEOUT if within is None else min(within, LAUNCH_TIMEOUT),
        )

    def messages_waiting(self, names: Sequence[str]) -> dict[str, int]:
        rows = self.call("bellhop", "agents").get("agents")
        counts = {
            row.get("agent"): row.get("waiting")
            for row in (rows if isinstance(rows, list) else ())
            if isinstance(row, dict)
        }
        return {name: count for name in names if type(count := counts.get(name)) is int}

    def views(self, names: Sequence[str]) -> dict[str, Snapshot | str]:
        agents, sessions = self.call("bellhop", "agents"), self.call("bellhop", "sessions")

        def view(agent: str) -> Snapshot | str:
            try:
                self.check_recipient(agent)
                snap = snapshot(
                    agent, agents, sessions, lambda sid: server_gone(self.env, agent, sid)
                )
                resolved = start_record.resolve_cause(
                    self.state_dir,
                    agent,
                    snap.cause,
                    session_id=snap.live,
                    failed=snap.failed_before_ready,
                )
                return replace(snap, cause=resolved) if resolved != snap.cause else snap
            except (ServiceError, ValueError, KeyError) as exc:
                return str(exc) or type(exc).__name__

        return {agent: view(agent) for agent in names}


def launch_cause(slot: Slot, intent: Intent) -> str:
    return f"schedule {slot.key}:{intent.attempt}"


def launched_for(slot: Slot, cause: str | None) -> bool:
    return cause is not None and cause.startswith(f"schedule {slot.key}:")
