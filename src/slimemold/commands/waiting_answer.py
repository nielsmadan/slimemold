import argparse
import sys
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from slimemold.commands import common, poll_rounds
from slimemold.config import recipient_list
from slimemold.config.sync import load_settings
from slimemold.diagnostics.alerts import lock
from slimemold.reviews import waiting, waiting_answers, work
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.reviews.waiting_answers import Answer, Answers
from slimemold.runtime.events import STDOUT, Sink, stamp
from slimemold.scheduler.clock_io import (
    CLOCK,
    NoConversation,
    ServiceError,
    Services,
    identifier,
    rows,
)
from slimemold.scheduler.journal import Journal

EVENT = "waiting-answer"


def report(key: str, status: str, **fields: object) -> int:
    STDOUT.write(stamp({"event": EVENT, "status": status, "key": key, **fields}, time.time()))
    return 0 if status == "answered" else 1


def find(config: Path, state: Path, key: str, answers: Answers) -> waiting.Item | str:
    try:
        settings = load_poll(config)
        stored = waiting.load(state / waiting.NAME)
        waiting.load_snoozes(state / waiting.SNOOZES)
    except (OSError, ValueError, RecursionError):
        return "list-unavailable"
    if settings is None or stored is None or settings.maintainer != stored.maintainer:
        return "list-unavailable"
    item = waiting.find_item(waiting.visible(stored, answers), key)
    if item is None:
        return "unknown-key"
    if item.kind == waiting.PULL or stored.tasks.needs.get(item.key) != "confirm":
        return "not-confirm"
    if not waiting.tasks_complete(stored):
        return "list-unavailable"
    return item


def prepare(
    item: waiting.Item, settings: work.Settings, answers: Answers, outcome: str, text: str
) -> Answer:
    for previous in answers.values():
        if (
            previous.key == item.key
            and previous.written_at is None
            and previous.outcome == outcome
            and previous.text == text
        ):
            return previous
    recipient = (item.asked_by or settings.answer_fallback) if outcome == "error" else None
    return Answer(uuid4().hex, item.key, outcome, waiting.moment(int(time.time())), text, recipient)


def already_sent(services: Services, answer: Answer, agent: str, sender: str) -> bool:
    try:
        found = services.board(
            "search", answer.id, "--in", "@" + agent, "--from", sender, "--include-archived"
        )
    except NoConversation:
        return False
    return bool(rows(found, "matches"))


def record(state: Path, answer: Answer) -> Answer:
    with lock(state / waiting.LOCK, wait=waiting.LOCK_WAIT):
        answers = waiting_answers.load(state)
        if answer.id not in answers:
            raise ValueError("answer record is missing")
        if answer.written_at is None:
            # A poll that still saw a pending answer may have kept its item.
            answer = answer.written(time.time())
        answers[answer.id] = answer
        waiting_answers.save(state, answers)
        return answer


def post(services: Services, agent: str, answer: Answer, state: Path) -> str:
    body = f"{answer.key}: the maintainer reported an error. Read the task. Answer {answer.id}."
    try:
        reply = services.board("dm", agent, body)
    except ServiceError as exc:
        if poll_rounds.definite_pre_storage_refusal(exc.payload):
            record(state, replace(answer, sender=None))
        reply = exc.payload
    return "sent" if common.receipt(reply) else "pending"


def notify(config: Path, paths: common.ClockPaths, as_clock: bool, answer: Answer) -> str:
    agent = answer.asked_by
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
        if answer.sender:
            if answer.sender != sender:
                return "sender-changed"
            if already_sent(services, answer, agent, sender):
                return "sent"
        record(paths.state_dir, replace(answer, sender=sender))
        return post(services, agent, answer, paths.state_dir)
    except (OSError, ValueError, ServiceError, RecursionError):
        return "pending"


def deliver(config: Path, paths: common.ClockPaths, as_clock: bool, answer: Answer) -> str:
    result = notify(config, paths, as_clock, answer)
    if result == "sent":
        record(paths.state_dir, replace(answer, notify=False))
    return result


def reserve(
    args: argparse.Namespace, state: Path, config: Path, text: str
) -> tuple[Answer, tuple[str, ...]] | str:
    answers = waiting_answers.load(state)
    item = find(config, state, args.key, answers)
    if isinstance(item, str):
        return item
    settings = work.settings(config.with_name(work.CONFIG))
    if settings is None or settings.answer_command is None:
        return "no-answer-command"
    if settings.confirm_tag is None:
        return "not-confirm"
    answer = prepare(item, settings, answers, args.outcome, text)
    kept = {
        key: entry
        for key, entry in answers.items()
        if entry.key != item.key or entry.written_at is not None
    }
    waiting_answers.save(state, {**kept, answer.id: answer})
    return answer, settings.answer_command


def apply(args: argparse.Namespace, paths: common.ClockPaths, config: Path, text: str) -> int:
    state = paths.state_dir
    with lock(state / waiting.LOCK, wait=waiting.LOCK_WAIT):
        reserved = reserve(args, state, config, text)
    if isinstance(reserved, str):
        return report(args.key, "refused", reason=reserved)
    answer, command = reserved
    if problem := waiting_answers.write(command, paths.env, answer):
        return report(args.key, "error", error=problem, id=answer.id)
    written = record(state, answer)
    fields = {"id": answer.id, "outcome": answer.outcome}
    if answer.outcome == "error":
        fields["notification"] = deliver(config, paths, args.as_clock, written)
    return report(args.key, "answered", **fields)


def run(args: argparse.Namespace) -> int:
    try:
        raw = b"" if sys.stdin.isatty() else sys.stdin.buffer.read(waiting_answers.TEXT_LIMIT + 1)
        if len(raw) > waiting_answers.TEXT_LIMIT:
            return report(args.key, "refused", reason="text-too-long")
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return report(args.key, "refused", reason="invalid-utf8")
    except OSError:
        return report(args.key, "error", error="stdin-unreadable")
    try:
        paths = common.clock_paths(args)
        if args.as_clock:
            paths = common.service_paths(paths)
        config = args.config or paths.config_home / "slimemold/poll.toml"
        paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with lock(paths.state_dir / waiting_answers.LOCK, wait=waiting.LOCK_WAIT):
            return apply(args, paths, config, text)
    except (OSError, ValueError, RecursionError):
        return report(args.key, "error", error="answer-state-unavailable")


def retry(config: Path, delivery: common.PollDelivery, sink: Sink, deadline: float) -> None:
    paths = delivery.paths
    try:
        with lock(paths.state_dir / waiting_answers.LOCK):
            answers = waiting_answers.load(paths.state_dir)
            for answer in list(answers.values()):
                if time.monotonic() >= deadline:
                    break
                if answer.notify:
                    result = deliver(config, paths, delivery.as_clock, answer)
                    sink.write(
                        stamp(
                            {
                                "event": EVENT,
                                "key": answer.key,
                                "id": answer.id,
                                "notification": result,
                            },
                            time.time(),
                        )
                    )
    except BlockingIOError:
        return
    except (OSError, ValueError, RecursionError):
        sink.write(stamp({"event": EVENT, "status": "retry-unavailable"}, time.time()))
