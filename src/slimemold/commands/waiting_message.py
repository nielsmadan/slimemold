from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from slimemold.commands import common, poll_rounds
from slimemold.config import recipient_list
from slimemold.config.sync import load_settings
from slimemold.scheduler.clock_io import (
    CLOCK,
    NoConversation,
    ServiceError,
    Services,
    identifier,
    rows,
)
from slimemold.scheduler.journal import Journal


@dataclass(frozen=True)
class Message:
    id: str
    to: str | None
    body: str
    sender: str | None


type KeepSender = Callable[[str | None], None]


def already_sent(services: Services, message: Message, agent: str, sender: str) -> bool:
    try:
        found = services.board(
            "search", message.id, "--in", "@" + agent, "--from", sender, "--include-archived"
        )
    except NoConversation:
        return False
    return bool(rows(found, "matches"))


def post(services: Services, agent: str, message: Message, keep_sender: KeepSender) -> str:
    try:
        reply = services.board("dm", agent, message.body)
    except ServiceError as exc:
        if poll_rounds.definite_pre_storage_refusal(exc.payload):
            keep_sender(None)
        reply = exc.payload
    return "sent" if common.receipt(reply) else "pending"


def notify(
    config: Path,
    paths: common.ClockPaths,
    as_clock: bool,
    message: Message,
    keep_sender: KeepSender,
) -> str:
    agent = message.to
    if agent is None:
        return "no-recipient"
    sync = config.with_name("config.toml")
    try:
        loaded = load_settings(sync, account_home=paths.home)
        allowed = recipient_list.listed(sync, loaded)
        jobs = common.scheduled(loaded.schedule_file)
        gate = poll_rounds.clock_send_gate(
            sync, agent, allowed, jobs, as_clock=as_clock, journal=Journal(paths.state_dir)
        )
        if gate:
            return gate
        services = Services(paths.env, allowed if as_clock else None, sync.parent)
        sender = CLOCK if as_clock else identifier(services.board("who").get("you"))
        if message.sender:
            if message.sender != sender:
                return "sender-changed"
            if already_sent(services, message, agent, sender):
                return "sent"
        keep_sender(sender)
        return post(services, agent, message, keep_sender)
    except (OSError, ValueError, ServiceError, RecursionError):
        return "pending"
