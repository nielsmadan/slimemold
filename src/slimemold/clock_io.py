import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from slimemold.journal import Intent
from slimemold.schedule import Slot

JSON = dict[str, Any]
START_PROMPT = (
    "Scheduled start. Consult your standing instructions. No task is assigned by this notification."
)


def child_environment(parent: Mapping[str, str]) -> dict[str, str]:
    keys = {
        "HOME",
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
        "PI_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
    }
    return {k: v for k, v in parent.items() if k in keys or k.startswith("LC_")}


class ServiceError(RuntimeError):
    pass


HISTORY_LIMIT = 100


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
        raise RuntimeError(f"{args[0]} {args[1]} timed out; outcome unknown") from exc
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
        raise RuntimeError(f"{args[0]} {args[1]}: {detail or 'failed'}")
    return payload


def rows(obj: JSON, key: str) -> list[JSON]:
    items = obj.get(key)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError(f"invalid {key} response")
    return items


def message_object(obj: JSON) -> JSON:
    message = obj.get("message")
    if isinstance(message, dict):
        return message
    raise ServiceError("service returned no message object")


def identifier(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("-") or not value.isprintable():
        raise ValueError("invalid service identifier")
    return value


@dataclass(frozen=True)
class Snapshot:
    live: str | None
    seen: frozenset[str]
    cause: str | None = None
    blocked: str | None = None
    failed_before_ready: bool = False


def snapshot(agent: str, agents: JSON, sessions: JSON) -> Snapshot:
    listed = rows(sessions, "sessions")
    seen = frozenset(identifier(s.get("session_id")) for s in listed)
    row = next((a for a in rows(agents, "agents") if a.get("agent") == agent), None)
    if row is None or row.get("configured") is not True:
        raise ValueError(f"agent is not configured in bellhop: {agent}")
    bound = row["binding"]
    if bound is None:
        blocked = (
            "inconsistent session binding" if any(s.get("agent") == agent for s in listed) else None
        )
        return Snapshot(None, seen, blocked=blocked)
    if not isinstance(bound, dict):
        raise ServiceError("invalid bellhop binding")
    sid, state, cause = bound.get("session_id"), bound.get("state"), bound.get("cause")
    if sid is not None:
        sid = identifier(sid)
    if state == "live":
        sid = identifier(sid)
        if any(
            s["session_id"] == sid and s.get("agent") == agent and s.get("reachable") is True
            for s in listed
        ):
            return Snapshot(sid, seen, cause)
        return Snapshot(None, seen, cause, "live binding not confirmed reachable")
    if state == "failed" and sid not in seen and not any(s.get("agent") == agent for s in listed):
        reason = bound.get("detail")
        if reason == "process exited":
            return Snapshot(None, seen, cause)
        if isinstance(reason, str) and (
            reason == "start failed: the agent's tmux pane closed before it was ready"
            or reason.startswith(
                ("start failed: tmux did not run:", "start failed: tmux new-session failed:")
            )
        ):
            return Snapshot(None, seen, cause, failed_before_ready=True)
    return Snapshot(
        None, seen, cause, f"unresolved bellhop binding ({state}: {bound.get('detail')})"
    )


@dataclass(frozen=True)
class Services:
    env: Mapping[str, str]
    clock_recipients: frozenset[str] | None = None

    def call(self, *args: str, timeout: float = 12) -> JSON:
        return request(args, self.env, timeout)

    def check_recipient(self, agent: str) -> None:
        if self.clock_recipients is not None and agent not in self.clock_recipients:
            raise ValueError(f"{agent} is not in clock_recipients")

    def inspect(self, agent: str) -> Snapshot:
        self.check_recipient(agent)
        return snapshot(agent, self.call("bellhop", "agents"), self.call("bellhop", "sessions"))

    def present(self, sid: str, timeout: float) -> bool:
        return any(
            identifier(s.get("session_id")) == sid
            for s in rows(self.call("bellhop", "sessions", timeout=timeout), "sessions")
        )

    def post(
        self, slot: Slot, old: str, body: str, recovering: bool, before_write: Callable[[], None]
    ) -> str:
        self.check_recipient(slot.job.agent)
        as_clock = ("--as", "slimemold-clock") if self.clock_recipients is not None else ()
        who = self.call("callboard", *as_clock, "who")
        if not who.get("you"):
            raise ServiceError("no joined Callboard sender for the restart notice")
        sender = identifier(who["you"])
        if as_clock and (
            sender != "slimemold-clock"
            or not any(
                p.get("handle") == sender and p.get("kind") == "human" and p.get("route") is None
                for p in rows(who, "participants")
            )
        ):
            raise ValueError("slimemold-clock must be a provisioned route-less participant")
        if not any(
            p.get("handle") == slot.job.agent and p.get("route") in (slot.job.agent, old)
            for p in rows(who, "participants")
        ):
            raise ValueError("no matching Callboard participant for the bound agent")
        if recovering:
            try:
                messages = rows(
                    self.call(
                        "callboard",
                        *as_clock,
                        "history",
                        "@" + slot.job.agent,
                        "--limit",
                        str(HISTORY_LIMIT),
                    ),
                    "messages",
                )
            except NoConversation:
                messages = []
            previous = next(
                (m for m in messages if m.get("sender") == sender and m.get("body") == body), None
            )
            if previous:
                return identifier(previous.get("id"))
            if len(messages) >= HISTORY_LIMIT:
                raise ServiceError("prior save request not confirmed; refusing to duplicate it")
        before_write()
        response = self.call("callboard", *as_clock, "dm", slot.job.agent, body, "--no-ping")
        return identifier(message_object(response).get("id"))

    def notify(self, old: str, key: str, message: str) -> None:
        response = self.call(
            "bellhop",
            "send",
            old,
            f"Scheduled restart notice; read: callboard read {message}",
            "--key",
            key,
            "--from",
            "slimemold-clock",
        )
        state = message_object(response).get("state")
        if state == "failed":
            raise DeliveryFailed("restart notice delivery failed")
        if state not in ("pending", "sent", "confirmed"):
            raise ServiceError("unrecognized restart notice state")

    def launch(self, slot: Slot, intent: Intent) -> None:
        self.check_recipient(slot.job.agent)
        cause = launch_cause(slot, intent)
        self.call(
            "bellhop",
            "launch",
            slot.job.agent,
            "--cause",
            cause,
            "--from",
            "slimemold-clock",
            "--key",
            cause,
            "--prompt",
            START_PROMPT,
            timeout=105,
        )


def launch_cause(slot: Slot, intent: Intent) -> str:
    return f"schedule {slot.key}:{intent.attempt}"
