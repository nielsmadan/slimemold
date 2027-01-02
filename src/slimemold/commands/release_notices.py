import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from slimemold.commands import common, poll_rounds
from slimemold.diagnostics.alerts import lock
from slimemold.reviews import claims as pull_claims
from slimemold.reviews import github, poll_memory, poll_releases, releases
from slimemold.reviews.github import Unreachable, commits_since, fetch_releases, token_for
from slimemold.reviews.poll import (
    READ_WORKERS,
    Repo,
    RepoMemory,
    Snapshot,
    main_recipients,
    read_together,
    resolve_cancelled,
    with_claims,
)
from slimemold.reviews.poll import Settings as PollSettings
from slimemold.reviews.poll_delivery import Letter, batch
from slimemold.reviews.poll_releases import Count, Ledger, Seen, Settings
from slimemold.runtime.events import Sink, stamp
from slimemold.scheduler.clock_io import BOARD_SECONDS

type Line = dict[str, object]
type BoundedSend = Callable[[float], github.Post]


@dataclass(frozen=True)
class Context:
    settings: PollSettings
    rule: Settings
    snapshots: Mapping[str, Snapshot]
    memory: poll_memory.Memory | None
    claims: poll_memory.Claims
    now: int
    until: float
    bounded_send: BoundedSend


def line(status: str, repo: str, **more: object) -> Line:
    return {"event": "poll", "status": status, "kind": poll_releases.KIND, "repo": repo, **more}


def watched(settings: PollSettings, rule: Settings) -> tuple[Settings, dict[str, Repo], list[Line]]:
    """The rule with only the repositories the poll reads, in the spelling of `poll.toml`."""
    known = {repo.slug.lower(): repo for repo in settings.repos}
    found = {repo.slug: repo for name in rule.repos if (repo := known.get(name.lower()))}
    missing = [line("releases-unwatched", n) for n in rule.repos if n.lower() not in known]
    return replace(rule, repos=tuple(found)), found, missing


def count_commits(context: Context, repo: Repo, commit: str) -> Count:
    if time.monotonic() >= context.until:
        raise Unreachable("out of time")
    extra: dict[str, Any] = (
        {"send": context.bounded_send(context.until)}
        if commits_since is github.commits_since
        else {}
    )
    head, commits = commits_since(repo.slug, commit, token_for(repo.slug, os.environ), **extra)
    return Count(commit, head, commits)


def chosen(context: Context, repo: Repo, snapshot: Snapshot) -> str:
    known = context.memory.repos.get(repo.slug) if context.memory else None
    claimed = with_claims(known or RepoMemory(), context.claims.get(repo.slug, {}))
    return main_recipients(repo, claimed, snapshot)[0]


def look(context: Context, repo: Repo, ledger: Ledger) -> Seen | None:
    snapshot = context.snapshots.get(repo.slug)
    if snapshot is None or snapshot.releases is None:
        return None
    release = releases.entry(None, snapshot.releases, context.now).newest
    if release is None:
        return Seen(None)
    state = ledger.repos.get(repo.slug)
    passed = poll_releases.checks_passed(snapshot)
    count = poll_releases.remembered(state, release, snapshot.main)
    if (
        count is None
        and passed
        and not poll_releases.quiet(context.rule, state, release, context.now)
    ):
        if release.commit is None:
            raise ValueError(f"the release {release.tag} has no commit to count from")
        count = count_commits(context, repo, release.commit)
        if count.head != snapshot.main:
            # The branch moved on since its checks were read; the next round sees both.
            count = None
    same = state if state is not None and state.tag == release.tag else None
    to = poll_releases.recipient(repo, same, chosen(context, repo, snapshot))
    return Seen(release, to, count, passed)


def observe(
    context: Context, repos: Mapping[str, Repo], ledger: Ledger
) -> tuple[dict[str, Seen], list[Line]]:
    found: dict[str, Seen] = {}
    unread: list[Line] = []
    reads = read_together(
        list(repos.values()), lambda repo: look(context, repo, ledger), READ_WORKERS
    )
    for repo, answer in reads:
        try:
            seen = answer.result()
        except (Unreachable, ValueError) as exc:
            unread.append(line("releases-uncounted", repo.slug, error=str(exc)))
            continue
        if seen is not None:
            found[repo.slug] = seen
    return found, unread


def letters(
    ready: Sequence[poll_memory.Notice], seen: Mapping[str, Seen], now: int
) -> dict[str, Letter]:
    """One message for each recipient, with a sentence for each of its repositories."""
    found = {}
    for agent in dict.fromkeys(n.to for n in ready if n.to is not None):
        mine, waiting = batch(ready, agent)
        found[agent] = Letter(agent, mine, poll_releases.body(mine, seen, now, waiting))
    return found


def deliver(
    queue: poll_rounds.ReleaseQueue,
    due: Mapping[str, Letter],
    delivery: common.PollDelivery,
    deadline: float,
) -> bool:
    def send(posting: poll_rounds.Posting) -> None:
        for agent in posting.available(due, lambda name: name):
            if all(notice in posting.pending for notice in due[agent].notices):
                posting.post(due[agent])

    return poll_rounds.deliver_queue(queue, send, delivery, deadline, "releases-send-error")


def notice_round(  # noqa: PLR0913
    config: Path,
    delivery: common.PollDelivery,
    snapshots: Mapping[str, Snapshot],
    sink: Sink,
    deadline: float,
    *,
    bounded_send: BoundedSend,
) -> bool:
    state = delivery.paths.state_dir
    path = state / poll_releases.NAME
    send_until = deadline + poll_rounds.POLL_SEND_SECONDS - poll_releases.DEADLINE_RESERVE
    try:
        rule = poll_releases.load_settings(config.with_name(poll_releases.CONFIG))
        if rule is None and not path.exists():
            return False
        with lock(state / poll_releases.LOCK):
            queue = poll_rounds.ReleaseQueue(path, poll_releases.load(path), sink)
            if rule is None or not delivery.round_is_current():
                written = any(n.message is not None for n in queue.ledger.pending)
                return written and deliver(queue, {}, delivery, send_until)
            rule, repos, missing = watched(delivery.settings, rule)
            now = int(time.time())
            context = Context(
                delivery.settings,
                rule,
                snapshots,
                poll_memory.load(state / poll_memory.NAME),
                pull_claims.load(state / pull_claims.NAME),
                now,
                min(
                    time.monotonic() + poll_releases.READ_SECONDS,
                    send_until - BOARD_SECONDS,
                ),
                bounded_send,
            )
            seen, unread = observe(context, repos, queue.ledger)
            for said in (*missing, *unread):
                sink.write(stamp(said, now))
            current, ready = poll_releases.advance(queue.ledger, rule, seen, now)
            queue.keep(current)
            due = letters(ready, seen, now)
            return bool(queue.ledger.pending) and deliver(queue, due, delivery, send_until)
    except BlockingIOError:
        return False
    except (OSError, ValueError) as exc:
        poll_rounds.update_error(sink, "releases-due-error", exc)
        return True


def read_releases(
    context: Context, repos: Mapping[str, Repo]
) -> tuple[dict[str, Snapshot], list[Line]]:
    """The preview's own read: its query for findings does not ask about releases."""
    extra: dict[str, Any] = (
        {"send": context.bounded_send(context.until)}
        if fetch_releases is github.fetch_releases
        else {}
    )
    known = [repo for repo in repos.values() if repo.slug in context.snapshots]
    found: dict[str, Snapshot] = {}
    unread: list[Line] = []

    def read(repo: Repo) -> Snapshot:
        remembered = context.memory.repos.get(repo.slug) if context.memory else None
        cancelled = remembered.cancelled if remembered else frozenset[str]()
        snapshot = resolve_cancelled(context.snapshots[repo.slug], cancelled)[0]
        token = token_for(repo.slug, os.environ)
        return replace(snapshot, releases=fetch_releases(repo.slug, token, **extra))

    for repo, answer in read_together(known, read, READ_WORKERS):
        try:
            found[repo.slug] = answer.result()
        except (Unreachable, ValueError) as exc:
            unread.append(line("releases-uncounted", repo.slug, error=str(exc)))
    return found, unread


def preview(  # noqa: PLR0913
    config: Path,
    settings: PollSettings,
    snapshots: Mapping[str, Snapshot],
    state: Path,
    now: int,
    *,
    memory: poll_memory.Memory | None,
    claims: poll_memory.Claims,
    recipients: frozenset[str] | None,
    bounded_send: BoundedSend,
) -> list[Line]:
    rule = poll_releases.load_settings(config.with_name(poll_releases.CONFIG))
    if rule is None:
        return []
    ledger = poll_releases.load(state / poll_releases.NAME)
    rule, repos, missing = watched(settings, rule)
    until = time.monotonic() + poll_releases.PREVIEW_SECONDS
    context = Context(settings, rule, snapshots, memory, claims, now, until, bounded_send)
    read, unread = read_releases(context, repos)
    seen, uncounted = observe(replace(context, snapshots=read), repos, ledger)
    _, ready = poll_releases.advance(ledger, rule, seen, now)
    due: list[Line] = [
        {
            "event": "poll",
            "kind": poll_releases.KIND,
            "triggers": [n.trigger_id for n in letter.notices],
            **(
                {"status": "recipient-removed", "target": agent}
                if recipients is not None and agent not in recipients
                else {"status": "preview", "to": [agent], "text": letter.text}
            ),
        }
        for agent, letter in letters(ready, seen, now).items()
    ]
    return [*missing, *unread, *uncounted, *due]
