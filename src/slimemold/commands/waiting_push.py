import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from slimemold.commands import common, waiting_message
from slimemold.diagnostics.alerts import lock
from slimemold.reviews import github, pull_list, waiting, waiting_pushed, waiting_pushes
from slimemold.reviews.github import Unreachable, branch_heads
from slimemold.runtime.events import Sink, stamp

EVENT = "waiting-push"
SECONDS = 4.0
BATCH = 100

type Heads = frozenset[tuple[str, str, str]]


def note(sink: Sink, status: str, **fields: object) -> None:
    sink.write(stamp({"event": EVENT, "status": status, **fields}, time.time()))


def by_token(
    wanted: Sequence[tuple[str, str]], env: Mapping[str, str], sink: Sink
) -> dict[str, list[tuple[str, str]]]:
    groups: dict[str, list[tuple[str, str]]] = {}
    for slug, branch in wanted:
        try:
            groups.setdefault(github.token_for(slug, env), []).append((slug, branch))
        except ValueError as exc:
            note(sink, "unread", error=str(exc))
    return groups


def on_github(
    records: waiting_pushes.Records | None,
    env: Mapping[str, str],
    sink: Sink,
    deadline: float,
    bounded_send: Callable[[float], github.Post],
) -> Heads:
    until = min(deadline, time.monotonic() + SECONDS)
    extra: dict[str, Any] = (
        {"send": bounded_send(until)} if branch_heads is github.branch_heads else {}
    )
    found: set[tuple[str, str, str]] = set()
    groups = by_token(waiting_pushes.waiting_branches(records or {}), env, sink)
    for token, pairs in groups.items():
        for start in range(0, len(pairs), BATCH):
            try:
                heads = branch_heads(pairs[start : start + BATCH], token, **extra)
            except (Unreachable, ValueError) as exc:
                note(sink, "unread", error=str(exc))
                break
            found |= {(slug, branch, commit) for (slug, branch), commit in heads.items()}
    return frozenset(found)


def remember(
    state: Path,
    sink: Sink,
    records: waiting_pushes.Records,
    seen: waiting_pushed.Seen,
    tasks: tuple[waiting.Part, waiting.TaskRead],
) -> set[waiting_pushed.Ident]:
    part, read = tasks
    told = {
        item.key: waiting_pushed.Told(
            item.title, waiting_pushed.recipient(item.owner, read.fallback)
        )
        for item in part.items
        if item.kind == waiting.TASK
    }
    now = time.time()
    try:
        before = waiting_pushed.load(state)
        after = waiting_pushed.advanced(before, records, seen, told, now)
        if read.found is not None:
            after = waiting_pushed.pruned(after, read.for_maintainer(), now)
        if after != before:
            waiting_pushed.save(state, after)
    except (OSError, ValueError) as exc:
        note(sink, "unrecorded", error=str(exc))
        return set()
    for entry in (after[name] for name in after.keys() - before.keys()):
        note(
            sink,
            "seen",
            key=entry.key,
            repository=entry.repository,
            branch=entry.branch,
            commit=entry.commit,
            to=entry.to,
        )
    return set(after)


def settle(  # noqa: PLR0913
    state: Path,
    sink: Sink,
    records: waiting_pushes.Records,
    tasks: tuple[waiting.Part, waiting.TaskRead],
    *,
    defaults: Mapping[str, str],
    pulls: Mapping[str, pull_list.Entry],
    on_github: Heads,
) -> waiting_pushes.Records:
    pulled = waiting_pushes.pulled_heads(pulls)
    done = remember(state, sink, records, waiting_pushed.Seen(on_github, pulled), tasks)
    return waiting_pushes.settled(records, defaults, pulled, done)


def update(state: Path, name: waiting_pushed.Ident, **changes: Any) -> None:
    with lock(state / waiting.LOCK, wait=waiting.LOCK_WAIT):
        ledger = waiting_pushed.load(state)
        if name not in ledger:
            raise ValueError("the record of the push is missing")
        waiting_pushed.save(state, {**ledger, name: replace(ledger[name], **changes)})


def deliver(config: Path, paths: common.ClockPaths, entry: waiting_pushed.Pushed) -> str:
    result = waiting_message.notify(
        config,
        paths,
        True,
        waiting_message.Message(entry.id, entry.to, entry.body, entry.sender),
        lambda sender: update(paths.state_dir, entry.ident, sender=sender),
    )
    if result == "sent":
        update(paths.state_dir, entry.ident, notify=False)
    return result


def send(config: Path, delivery: common.PollDelivery, sink: Sink, deadline: float) -> None:
    if not delivery.as_clock:
        return
    state = delivery.paths.state_dir
    try:
        with lock(state / waiting_pushed.LOCK):
            for entry in waiting_pushed.pending(waiting_pushed.load(state)):
                if time.monotonic() >= deadline:
                    break
                result = deliver(config, delivery.paths, entry)
                note(sink, result, key=entry.key, id=entry.id, to=entry.to)
    except BlockingIOError:
        return
    except (OSError, ValueError, RecursionError) as exc:
        note(sink, "send-unavailable", error=str(exc))
