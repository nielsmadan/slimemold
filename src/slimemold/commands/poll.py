import argparse
import concurrent.futures
import contextlib
import json
import os
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from typing import Any

from slimemold.commands import common as _common
from slimemold.commands import poll_rounds as _poll_rounds
from slimemold.commands import release_notices, waiting_answer, waiting_push
from slimemold.commands import spores as _spores
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.config.sync import load_settings
from slimemold.diagnostics.alerts import (
    Alert,
)
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.reviews import claims as pull_claims
from slimemold.reviews import (
    github,
    poll_memory,
    poll_red_reminders,
    poll_updates,
    poll_worker,
    poll_workflows,
    pull_list,
    releases,
    reviewed_merges,
    stale_pulls,
    task_list,
    updates,
    waiting,
    waiting_answers,
    waiting_pushes,
)
from slimemold.reviews import poll as _poll_model
from slimemold.reviews.github import TIMEOUT as GITHUB_TIMEOUT
from slimemold.reviews.github import (
    ActionsWithheld,
    RateLimited,
    Requests,
    Unreachable,
    WorkflowRuns,
    fetch,
    fetch_tag_pass,
    fetch_with_updates,
    fetch_workflow_runs,
    review_requests,
    token_for,
)
from slimemold.reviews.poll import (
    ReadDeadline,
    Snapshot,
    describe,
    resolve_cancelled,
    status_unread_line,
    survey,
    watched,
)
from slimemold.reviews.poll import Repo as PollRepo
from slimemold.reviews.poll import Settings as PollSettings
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.reviews.poll_delivery import batch as notice_batch
from slimemold.reviews.poll_memory import Reader, advance
from slimemold.runtime.events import STDOUT, Sink, printable, stamp
from slimemold.scheduler.clock_io import (
    BOARD_SECONDS,
    Services,
)
from slimemold.scheduler.schedule import Job
from slimemold.spores import (
    attempt_pulls,
)
from slimemold.watches import scheduler as watches_scheduler


def add_poll(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    poll = commands.add_parser(
        "poll", help="tell agents what the fleet's pull requests and main branches call for"
    )
    poll.add_argument(
        "--as-clock",
        action="store_true",
        help="use the provisioned scheduler sender and configured recipient allowlist",
    )
    poll.add_argument(
        "--apply", action="store_true", help="remember and send; default previews what stands now"
    )
    poll.add_argument("--config", type=Path, help="poll config (interactive only)")
    pulls = commands.add_parser(
        "pulls", help="list the pull requests the poll last read, and what each waits for"
    )
    pulls.add_argument("--json", action="store_true", help="print one JSON document (always on)")
    pulls.add_argument(
        "--as-clock", action="store_true", help="read the clock's own config and state"
    )
    pulls.add_argument("--config", type=Path, help="poll config (interactive only)")
    pr = commands.add_parser("pr", help="say whose a pull request is, or that it rightly waits")
    actions = pr.add_subparsers(dest="pr_command", required=True)
    claim = actions.add_parser(
        "claim",
        help="record a pull request as the calling agent's, or as the calling "
        "spore's in a repository that has a lead",
    )
    park = actions.add_parser(
        "park", help="say why a pull request of the calling agent waits, so it is not called stale"
    )
    unpark = actions.add_parser(
        "unpark", help="end the parking of a pull request of the calling agent"
    )
    for command in (claim, park, unpark):
        command.add_argument("url", help="https://github.com/<owner>/<repo>/pull/<number>")
    claim.add_argument(
        "--config",
        type=Path,
        default=None,
        help="poll config (for repositories without a lead)",
    )
    claim.set_defaults(default_config=config_home / "slimemold" / "poll.toml")
    park.add_argument(
        "--reason", required=True, help="what it waits for, in one line; cut at 200 characters"
    )
    for command in (poll, pulls, claim):
        command.add_argument("--state-dir", type=Path, help="clock state directory")


def run_claim(args: argparse.Namespace) -> int:
    directory = _common.clock_state_dir(args.state_dir)
    try:
        slug, number = pull_claims.parse(args.url)
        config = args.config if args.config is not None else args.default_config
        settings = _common.poll_settings(config)
        lead = next((r.lead for r in settings.repos if r.slug.lower() == slug.lower()), None)
        if lead is not None:
            if args.config is not None or args.state_dir is not None:
                flags = " and ".join(
                    flag
                    for flag, present in (
                        ("--config", args.config is not None),
                        ("--state-dir", args.state_dir is not None),
                    )
                    if present
                )
                print(
                    f"slimemold pr claim: {flags} cannot be used for {slug} because it has a lead "
                    "and spore claims use the installed clock config and state",
                    file=sys.stderr,
                )
                return 2
            owned = f"slimemold pr claim: pull requests in {slug} belong to {lead}"
            return _spores.claim_for_attempt(args.url, f"{owned}; only a spore can claim one")
        agent = _common.calling_agent()
        with pull_claims.locked(directory):
            held = pull_claims.load(directory / pull_claims.NAME)
            after = pull_claims.claimed(settings, held, slug, number, agent)
            if after != held:
                attempt_pulls.require_unclaimed(directory, slug, number, agent)
                pull_claims.save(directory / pull_claims.NAME, after)
    except (ValueError, OSError) as exc:
        print(f"slimemold pr claim: {exc}", file=sys.stderr)
        return 1
    status = "claimed" if after != held else "already-claimed"
    claim = {"event": "claim", "status": status, "repo": slug, "number": number, "agent": agent}
    STDOUT.write(stamp(claim, time.time()))
    return 0


def claimant(settings: PollSettings, repo: PollRepo, number: int, state: Path) -> str:
    path = state / pull_claims.NAME
    observed, ambiguous = poll_worker.observed_claims(settings, pull_claims.load(path))
    if (repo.slug, number) in ambiguous:
        raise ValueError(f"{path}: the claims of {repo.slug}#{number} name different agents")
    holder = observed.get(repo.slug, {}).get(number)
    if holder is None:
        raise ValueError(f"no agent has claimed {repo.slug}#{number}; its agent claims it first")
    return holder


def parking_agent(settings: PollSettings, repo: PollRepo, number: int, state: Path) -> str:
    holder = repo.lead or claimant(settings, repo, number, state)
    rule = (
        f"only {holder}, the agent of {repo.slug}#{number}, may park or unpark it, "
        f"and a spore asks {holder}"
    )
    try:
        agent = _common.calling_agent()
    except ValueError as exc:
        raise ValueError(f"{exc}; {rule}") from None
    if agent != holder:
        raise ValueError(f"{agent} is calling; {rule}")
    return agent


def check_listed(settings: PollSettings, repo: PollRepo, number: int, state: Path) -> None:
    if not stale_pulls.listed_open(_common.stored_pulls(settings, state), repo, number):
        raise ValueError(
            f"the list does not show {repo.slug}#{number} as open or draft; a new pull request "
            "is listed after the next poll, and of more than 50 open ones only the 50 last updated"
        )


def run_park(args: argparse.Namespace) -> int:
    return change_parking(args, args.reason)


def run_unpark(args: argparse.Namespace) -> int:
    return change_parking(args, None)


def change_parking(args: argparse.Namespace, given: str | None) -> int:
    state, config = _common.clock_state_dir(None), _common.poll_config_path()
    path, switch = state / stale_pulls.NAME, config.with_name(stale_pulls.CONFIG)
    try:
        slug, number = pull_claims.parse(args.url)
        settings = _common.poll_settings(config)
        if stale_pulls.load_quiet_days(switch) is None:
            raise ValueError(f"parking is off: {switch} does not exist")
        repo = watched(settings, slug)
        reason = None if given is None else stale_pulls.reason_text(given)
        agent = parking_agent(settings, repo, number, state)
        with stale_pulls.locked(state):
            held = stale_pulls.load(path)
            if reason is None:
                after = stale_pulls.without_parked(held, repo.slug, number)
            else:
                check_listed(settings, repo, number, state)
                parked = stale_pulls.Parked(reason, int(time.time()), agent)
                after = stale_pulls.with_parked(held, repo.slug, number, parked)
            if after != held:
                stale_pulls.save(path, after)
    except (ValueError, OSError) as exc:
        print(f"slimemold pr {args.pr_command}: {printable(exc)}", file=sys.stderr)
        return 1
    done, same = ("unparked", "not-parked") if reason is None else ("parked", "already-parked")
    kept = stale_pulls.find(after, repo.slug, number)
    said = {
        "event": args.pr_command,
        "status": same if after == held else done,
        "repo": repo.slug,
        "number": number,
        "agent": agent,
        "parked": None if kept is None else asdict(kept),
    }
    STDOUT.write(stamp(said, time.time()))
    return 0


def run_pr(args: argparse.Namespace) -> int:
    commands = {"claim": run_claim, "park": run_park, "unpark": run_unpark}
    return commands[args.pr_command](args)


def judging(
    repo: PollRepo, read: Callable[..., Snapshot], *, commits: bool = False
) -> Callable[..., Snapshot]:
    extra: dict[str, object] = {}
    if repo.ignored_status:
        extra["ignored"] = repo.ignored_status
    if commits:
        extra["commits"] = True
    return partial(read, **extra) if extra else read


def read_updates(  # noqa: PLR0913
    repo: PollRepo,
    token: str,
    bots: updates.Settings,
    remembered: frozenset[str] = frozenset(),
    *,
    commits: bool = False,
    send: github.Post | None = None,
) -> Snapshot:
    read = judging(repo, fetch_with_updates, commits=commits)
    if send is not None and fetch_with_updates is github.fetch_with_updates:
        read = partial(read, send=send)
    snapshot = read(repo.slug, token, notify=True) if bots.notify else read(repo.slug, token)
    return resolve_cancelled(snapshot, remembered)[0]


def poll_claim_inputs(
    settings: PollSettings, state: Path
) -> tuple[poll_memory.Claims, pull_claims.Claims | None, list[dict[str, object]]]:
    path = state / pull_claims.NAME
    if not any(repo.owners for repo in settings.repos):
        return pull_claims.load(path), {}, []
    dispatch = _common.read_snapshot(state)
    claims = pull_claims.load(path)
    targets = (
        None
        if dispatch is None
        else poll_worker.retired_finding_targets(settings, claims, dispatch)
    )
    observed, conflicts = poll_worker.observed_claims(settings, claims)
    return observed, targets, poll_worker.claim_conflicts(conflicts)


def run_poll(config: Path, paths: _common.ClockPaths, recipients: frozenset[str] | None) -> int:
    now = time.time()
    try:
        settings = load_poll(config)
        state = paths.state_dir
        claims, finding_targets, diagnostics = (
            poll_claim_inputs(settings, state) if settings else ({}, {}, [])
        )
        memory = poll_memory.load(state / poll_memory.NAME) if settings else None
        bots = updates.load_settings(config.with_name(updates.NAME)) if settings else None
    except (ValueError, OSError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("poll", exc)))
        return 1
    if settings is None:
        STDOUT.write(stamp({"event": "poll", "status": "disabled"}, now))
        return 0
    deadline = time.monotonic() + _poll_rounds.POLL_SECONDS

    read: dict[str, Snapshot] = {}

    def reading(repo: PollRepo) -> Snapshot:
        token = token_for(repo.slug, os.environ)
        remembered = (
            memory.repos[repo.slug].cancelled
            if memory and repo.slug in memory.repos
            else frozenset()
        )
        send, commits = send_in_time(deadline), bool(settings.commit_emails)
        extra: dict[str, object] = {"send": send} if fetch is github.fetch else {}
        read[repo.slug] = (
            read_updates(repo, token, bots, remembered, commits=commits, send=send)
            if bots
            else judging(repo, fetch, commits=commits)(repo.slug, token, **extra)
        )
        return read[repo.slug]

    lines, failed = survey(
        settings,
        reading,
        Unreachable,
        lambda: time.monotonic() >= deadline,
        poll_memory.known(memory, claims, finding_targets=finding_targets),
        workers=_poll_model.READ_WORKERS,
    )
    waiting = [
        updates.describe(item)
        for repo in settings.repos
        if bots and repo.slug in read
        for item in updates.leftovers(bots, settings.maintainer, repo, read[repo.slug])
    ]
    if bots and bots.notify:
        try:
            assigned = poll_updates.assignments(poll_updates.load(state / poll_updates.NAME))
        except (OSError, ValueError) as exc:
            _common.to_stderr(json.dumps(_common.error_event("poll", exc)))
            return 1
        waiting.extend(
            describe(event)
            for repo in settings.repos
            if repo.slug in read
            for pull in read[repo.slug].pulls
            if pull.author in bots.bots
            if (item := poll_updates.finding(repo.slug, pull, now))
            if (event := poll_updates.event_for(item, repo, assigned))
        )
    workflows_began = time.monotonic()
    try:
        wf_evaluated: dict[str, poll_workflows.RepoState] = {}
        wf_read: dict[str, frozenset[str]] = {}
        workflow_lines, workflows_failed = preview_workflows(
            settings,
            read,
            state,
            workflows_began + poll_workflows.PREVIEW_SECONDS,
            int(now),
            observed=(wf_evaluated, wf_read),
        )
    except (OSError, ValueError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("poll", exc)))
        return 1
    deadline += time.monotonic() - workflows_began
    try:
        reminder_lines, reminders_failed = preview_red_reminders(
            config,
            settings,
            read,
            state,
            int(now),
            memory=memory,
            claims=claims,
            bots=bots,
            recipients=recipients,
            wf_evaluated=wf_evaluated,
            wf_read=wf_read,
        )
        releases_began = time.monotonic()
        release_lines = release_notices.preview(
            config,
            settings,
            read,
            state,
            int(now),
            memory=memory,
            claims=claims,
            recipients=recipients,
            bounded_send=bounded_send,
        )
    except (OSError, ValueError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("poll", exc)))
        return 1
    deadline += time.monotonic() - releases_began
    if finding_targets is None:
        STDOUT.write(stamp({"event": "poll", "status": "dispatch-unread"}, now))
    for line in (*diagnostics, *lines, *waiting, *workflow_lines, *reminder_lines, *release_lines):
        STDOUT.write(stamp(line, now))
    idle_failed = _poll_rounds.preview_idle(config, paths, recipients, deadline)
    _poll_rounds.task_preview(
        config, settings, paths, recipients, deadline + _poll_rounds.POLL_SEND_SECONDS
    )
    stale_failed = _poll_rounds.preview_stale(config, settings, paths, recipients)
    owners_failed = _poll_rounds.preview_owners(
        config, paths, recipients, deadline + _poll_rounds.POLL_SEND_SECONDS
    )
    return int(
        failed
        or workflows_failed
        or reminders_failed
        or idle_failed
        or stale_failed
        or owners_failed
    )


def run_poll_job(
    args: argparse.Namespace,
    paths: _common.ClockPaths,
    policy: service_policy.ClockPolicy | None,
    sink: Sink,
    *,
    faults: list[Alert],
) -> int:
    config = args.config or paths.config_home / "slimemold/poll.toml"
    sync = paths.config_home / "slimemold/config.toml"
    if not args.apply:
        recipients = None if policy is None else recipient_list.ceiling(sync, policy)
        return run_poll(config, paths, recipients)
    settings = load_poll(config)
    if settings is None:
        sink.write(stamp({"event": "poll", "status": "disabled"}, time.time()))
        return 0
    requests_failed = False
    try:
        waiting.ensure_requests_dir(paths.state_dir)
    except (OSError, ValueError) as exc:
        _poll_rounds.update_error(sink, "waiting-error", exc)
        requests_failed = True
    jobs: Sequence[Job] = ()
    recipients = None
    loaded: SyncSettings | None = None
    if policy is not None or sync.exists():
        loaded = load_settings(sync, account_home=paths.home)
        jobs = _common.scheduled(loaded.schedule_file)
        if policy is not None:
            recipients = recipient_list.permitted(sync, loaded, policy)
    delivery = _common.PollDelivery(
        settings,
        Services(paths.env, recipients, paths.config_home / "slimemold"),
        jobs,
        paths,
        args.as_clock,
        faults,
    )
    deadline = time.monotonic() + _poll_rounds.POLL_SECONDS
    polled = ordinary_round(config, delivery, sink, deadline)
    if polled is None:
        return 0
    result, listed = polled
    poll_deadline = deadline + _poll_rounds.POLL_SEND_SECONDS
    waiting_failed = waiting_round(config, delivery, sink, poll_deadline)
    waiting_answer.retry(config, delivery, sink, poll_deadline)
    waiting_push.send(config, delivery, sink, poll_deadline)
    idle_failed = _poll_rounds.run_idle_round(config, delivery, sink, poll_deadline)
    _poll_rounds.task_round(config, delivery, sink, poll_deadline)
    stale_failed = _poll_rounds.run_stale_round(
        config, delivery, sink, poll_deadline, listed=listed
    )
    owners_failed = _poll_rounds.run_owner_rounds(config, delivery, sink, poll_deadline)
    _poll_watches_tail(
        sync, loaded, delivery, policy=policy, sink=sink, poll_deadline=poll_deadline
    )
    return int(
        bool(result)
        or requests_failed
        or waiting_failed
        or idle_failed
        or stale_failed
        or owners_failed
    )


def _poll_watches_tail(  # noqa: PLR0913
    sync: Path,
    loaded: SyncSettings | None,
    delivery: _common.PollDelivery,
    *,
    policy: service_policy.ClockPolicy | None,
    sink: Sink,
    poll_deadline: float,
) -> None:
    if loaded is None:
        return
    if policy is not None and not delivery.services.clock_recipients:
        return
    remaining = poll_deadline - time.monotonic()
    if remaining <= 0:
        return
    try:
        watches_scheduler.poll_watches(
            sync,
            delivery.paths.state_dir,
            services=delivery.services,
            settings=loaded,
            service_env=delivery.paths.env,
            token_env=os.environ,
            as_clock=policy is not None,
            jobs=delivery.jobs,
            sink=sink,
            budget_seconds=remaining,
        )
    except Exception as exc:  # noqa: BLE001
        _common.to_stderr(json.dumps(_common.error_event("watches", exc)))


def waiting_round(
    config: Path, delivery: _common.PollDelivery, sink: Sink, deadline: float
) -> bool:
    if time.monotonic() + GITHUB_TIMEOUT + task_list.SECONDS > deadline:
        sink.write(stamp({"event": "poll", "status": "waiting-skipped"}, time.time()))
        return False
    try:
        return collect_waiting(config, delivery, sink, deadline)
    except BlockingIOError:
        return False
    except Exception as exc:  # noqa: BLE001
        _poll_rounds.update_error(
            sink, "waiting-error", ValueError(printable(f"{type(exc).__name__}: {exc}"))
        )
        return True


FreshReads = tuple[
    Mapping[str, Snapshot],
    Mapping[str, float],
    frozenset[str],
    Mapping[str, pull_list.Entry],
]


def bounded_send(deadline: float) -> Callable[[bytes, str], bytes]:
    def send(body: bytes, token: str) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unreachable("out of time")
        return github.post(body, token, timeout=min(GITHUB_TIMEOUT, max(0.5, remaining)))

    return send


def send_in_time(deadline: float) -> github.Post:
    """Like `bounded_send`, but a query the deadline cut off says nothing about GitHub."""
    bounded = bounded_send(deadline)

    def send(body: bytes, token: str) -> bytes:
        try:
            return bounded(body, token)
        except github.Answered:
            raise
        except Unreachable:
            if time.monotonic() >= deadline:
                raise ReadDeadline from None
            raise

    return send


def bounded_get(deadline: float) -> github.GetRest:
    def get(url: str, token: str) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unreachable("out of time")
        return github.get_rest(url, token, timeout=min(GITHUB_TIMEOUT, max(0.5, remaining)))

    return get


def _read_workflow_runs(repo: PollRepo, branch: str, deadline: float, now: int) -> WorkflowRuns:
    token = token_for(repo.slug, os.environ)
    get = bounded_get(deadline)
    if fetch_workflow_runs is github.fetch_workflow_runs:
        result = fetch_workflow_runs(repo.slug, branch, token, get=get)
    else:
        result = fetch_workflow_runs(repo.slug, branch, token)
    passes = []
    try:
        for failed in poll_workflows.failed_manual_runs(repo, branch, result.runs, now):
            passed = fetch_tag_pass(repo.slug, failed, token, get)
            if passed is not None:
                passes.append(passed)
    except RateLimited:
        raise
    except ActionsWithheld:
        pass
    except (Unreachable, ValueError) as exc:
        return replace(
            result,
            failed_events=tuple(dict.fromkeys((*result.failed_events, poll_workflows.MANUAL))),
            errors=(*result.errors, str(exc)),
            tag_passes=tuple(passes),
        )
    return replace(result, tag_passes=tuple(passes))


def _read_workflows_together(
    due: Sequence[tuple[PollRepo, str]], deadline: float, now: int
) -> dict[str, concurrent.futures.Future[WorkflowRuns | None]]:
    """One finished read per repository; `None` where the time was up before it began."""
    limited: list[RateLimited] = []

    def read(wanted: tuple[PollRepo, str]) -> WorkflowRuns | None:
        repo, branch = wanted
        if limited:
            raise limited[0]
        if time.monotonic() >= deadline:
            return None
        try:
            return _read_workflow_runs(repo, branch, deadline, now)
        except RateLimited as exc:
            limited.append(exc)
            raise

    reads = _poll_model.read_together(due, read, poll_workflows.PREVIEW_WORKERS)
    return {repo.slug: answer for (repo, _), answer in reads}


def preview_workflows(  # noqa: PLR0913
    settings: PollSettings,
    snapshots: Mapping[str, Snapshot],
    state: Path,
    deadline: float,
    now: int,
    *,
    observed: tuple[dict[str, poll_workflows.RepoState], dict[str, frozenset[str]]] | None = None,
) -> tuple[list[dict[str, object]], bool]:
    previous = poll_workflows.load(state / poll_workflows.NAME)
    assigned = poll_workflows.pending_assignments(previous.pending)
    lines: list[dict[str, object]] = []
    failed = False
    if observed is not None:
        observed[0].update(previous.repos)
    due = [
        (repo, branch)
        for repo in settings.repos
        if (snap := snapshots.get(repo.slug)) and (branch := _poll_model.branch_name(snap.branch))
    ]
    reads = _read_workflows_together(due, deadline, now)
    for repo, branch in due:
        try:
            result = reads[repo.slug].result()
        except ActionsWithheld:
            failed = True
            lines.append(poll_workflows.withheld_line(repo.slug))
            continue
        except RateLimited as exc:
            lines.append(
                {
                    "event": "poll",
                    "status": "workflows-unread",
                    "repo": repo.slug,
                    "error": str(exc),
                }
            )
            break
        except Unreachable as exc:
            lines.append(
                {
                    "event": "poll",
                    "status": "workflows-unread",
                    "repo": repo.slug,
                    "error": str(exc),
                }
            )
            continue
        except ValueError as exc:
            failed = True
            lines.append(
                {
                    "event": "poll",
                    "status": "workflows-error",
                    "repo": repo.slug,
                    "error": str(exc),
                }
            )
            continue
        if result is None:
            lines.append({"event": "poll", "status": "workflows-skipped", "repo": repo.slug})
            continue
        if result.failed_events:
            lines.append(
                {
                    "event": "poll",
                    "status": "workflows-unread",
                    "repo": repo.slug,
                    "events": list(result.failed_events),
                    "error": "; ".join(dict.fromkeys(result.errors)),
                }
            )
        evaluated = poll_workflows.evaluate_repo(
            repo,
            branch,
            result.runs,
            previous.repos.get(repo.slug),
            now,
            assigned=assigned,
            failed_events=result.failed_events,
            tag_passes=result.tag_passes,
        )
        if observed is not None:
            observed[0][repo.slug] = evaluated
            observed[1][repo.slug] = poll_workflows.WATCHED_EVENTS - poll_workflows.skipped_events(
                result.failed_events
            )
        written = {(n.repo, n.mark) for n in previous.pending if n.message is not None}
        lines.extend(
            poll_workflows.describe(repo.slug, wf)
            for wf in evaluated.failing.values()
            if not wf.told and (repo.slug, wf.mark) not in written
        )
    return lines, failed


def _preview_first_notices(  # noqa: PLR0913
    settings: PollSettings,
    resolved: Mapping[str, Snapshot],
    memory: poll_memory.Memory | None,
    claims: poll_memory.Claims,
    *,
    bots: updates.Settings | None,
    updates_ledger: poll_updates.Ledger | None,
) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, int, str]]]:
    red_main: set[tuple[str, str]] = {
        (n.repo, n.mark) for n in (memory.pending if memory else ()) if n.kind == "red-main"
    }
    update_red: set[tuple[str, int, str]] = {
        (n.repo, n.number, n.mark)
        for n in (updates_ledger.pending if updates_ledger else ())
        if n.kind == poll_updates.RED and n.number is not None
    }
    assigned = poll_updates.assignments(updates_ledger) if updates_ledger else {}
    finished = {
        *(updates_ledger.told if updates_ledger else ()),
        *(updates_ledger.dropped if updates_ledger else ()),
    }
    for repo in settings.repos:
        snap = resolved.get(repo.slug)
        if snap is None:
            continue
        if (
            snap.main_checks in _poll_model.FAILED
            and _poll_model.commit_id(snap.main)
            and memory is not None
            and repo.slug in memory.repos
        ):
            known_repo = memory.repos[repo.slug]
            told = known_repo.red_main_told if known_repo.red_main == snap.main else ()
            held_repo = replace(
                _poll_model.with_claims(known_repo, claims.get(repo.slug, {})),
                red_main_assigned=poll_memory.assigned(memory.pending, repo, snap),
            )
            if any(name not in told for name in _poll_model.main_recipients(repo, held_repo, snap)):
                red_main.add((repo.slug, snap.main))
        if bots and bots.notify:
            for pull in snap.pulls:
                if (
                    pull.author in bots.bots
                    and not pull.draft
                    and pull.complete
                    and pull.checks in _poll_model.FAILED
                    and _poll_model.commit_id(pull.head)
                ):
                    owners = assigned.get(
                        (repo.slug, pull.number, pull.head), poll_updates.Assignment()
                    )
                    recipient = repo.lead or _poll_model.owner_for(repo, pull.head, owners.owners)
                    notice = poll_memory.Notice(
                        recipient, poll_updates.RED, repo.slug, pull.number, pull.head
                    )
                    if notice not in finished:
                        update_red.add((repo.slug, pull.number, pull.head))
    return frozenset(red_main), frozenset(update_red)


def preview_red_reminders(  # noqa: PLR0913
    config: Path,
    settings: PollSettings,
    snapshots: Mapping[str, Snapshot],
    state: Path,
    now: int,
    *,
    memory: poll_memory.Memory | None,
    claims: poll_memory.Claims,
    bots: updates.Settings | None,
    recipients: frozenset[str] | None,
    wf_evaluated: Mapping[str, poll_workflows.RepoState],
    wf_read: Mapping[str, frozenset[str]],
) -> tuple[list[dict[str, object]], bool]:
    remind_days = poll_red_reminders.load_remind_days(config.with_name(poll_red_reminders.CONFIG))
    if remind_days is None:
        return [], False
    ledger = poll_red_reminders.load(state / poll_red_reminders.NAME)
    updates_ledger = poll_updates.load(state / poll_updates.NAME) if bots and bots.notify else None
    wf_previous = poll_workflows.load(state / poll_workflows.NAME)
    wf_ledger = replace(wf_previous, repos=dict(wf_evaluated))
    resolved: dict[str, Snapshot] = {}
    for repo in settings.repos:
        snap = snapshots.get(repo.slug)
        if snap is None:
            continue
        remembered = (
            memory.repos[repo.slug].cancelled
            if memory and repo.slug in memory.repos
            else frozenset()
        )
        resolved[repo.slug] = resolve_cancelled(snap, remembered)[0]
    red_main_active, update_red_active = _preview_first_notices(
        settings, resolved, memory, claims, bots=bots, updates_ledger=updates_ledger
    )
    workflow_active = frozenset(
        (n.repo, n.mark) for n in wf_ledger.pending if n.kind == poll_workflows.KIND
    )
    ctx = poll_red_reminders.ObservationContext(
        settings=settings,
        remind_days=remind_days,
        snapshots=resolved,
        memory=memory,
        claims=claims,
        bots=bots,
        updates_ledger=updates_ledger,
        workflows_ledger=wf_ledger,
        red_main_active=red_main_active,
        update_red_active=update_red_active,
        workflow_active=workflow_active,
        workflow_read=wf_read,
    )
    view = poll_red_reminders.observe(ctx)
    current, ready = poll_red_reminders.advance(ledger, view, now)
    lines: list[dict[str, object]] = []
    for agent in dict.fromkeys(n.to or "" for n in ready):
        mine, waiting = notice_batch(ready, agent)
        triggers = [n.trigger_id for n in mine]
        if recipients is not None and agent not in recipients:
            lines.append(
                {
                    "event": "poll",
                    "kind": poll_red_reminders.KIND,
                    "status": "recipient-removed",
                    "target": agent,
                    "triggers": triggers,
                }
            )
            continue
        lines.append(
            {
                "event": "poll",
                "kind": poll_red_reminders.KIND,
                "status": "preview",
                "to": [agent],
                "text": poll_red_reminders.body(current, view, mine, now, waiting),
                "triggers": triggers,
            }
        )
    return lines, False


def _refresh_workflow_repos(  # noqa: PLR0913
    ledger: poll_workflows.Ledger,
    due: Sequence[tuple[PollRepo, str]],
    sink: Sink,
    read_deadline: float,
    now: int,
    *,
    read_events: dict[str, frozenset[str]] | None = None,
) -> tuple[dict[str, poll_workflows.RepoState], dict[str, frozenset[str]], bool]:
    repos = dict(ledger.repos)
    unread_events: dict[str, frozenset[str]] = {}
    assigned = poll_workflows.pending_assignments(ledger.pending)
    failed = False
    for index, (repo, branch) in enumerate(due):
        if time.monotonic() >= read_deadline:
            unread_events[repo.slug] = poll_workflows.WATCHED_EVENTS
            sink.write(
                stamp({"event": "poll", "status": "workflows-skipped", "repo": repo.slug}, now)
            )
            continue
        try:
            result = _read_workflow_runs(repo, branch, read_deadline, now)
        except ActionsWithheld:
            unread_events[repo.slug] = poll_workflows.WATCHED_EVENTS
            updated, newly_withheld = poll_workflows.mark_withheld(
                repos.get(repo.slug), branch, now
            )
            repos[repo.slug] = updated
            sink.write(stamp(poll_workflows.withheld_line(repo.slug), now))
            failed = failed or newly_withheld
            continue
        except RateLimited as exc:
            for skipped_repo, _ in due[index:]:
                unread_events[skipped_repo.slug] = poll_workflows.WATCHED_EVENTS
            sink.write(
                stamp(
                    {
                        "event": "poll",
                        "status": "workflows-unread",
                        "repo": repo.slug,
                        "error": str(exc),
                    },
                    now,
                )
            )
            break
        except Unreachable as exc:
            unread_events[repo.slug] = poll_workflows.WATCHED_EVENTS
            repos[repo.slug] = poll_workflows.mark_checked(repos.get(repo.slug), branch, now)
            sink.write(
                stamp(
                    {
                        "event": "poll",
                        "status": "workflows-unread",
                        "repo": repo.slug,
                        "error": str(exc),
                    },
                    now,
                )
            )
            continue
        except ValueError as exc:
            unread_events[repo.slug] = poll_workflows.WATCHED_EVENTS
            repos[repo.slug] = poll_workflows.mark_checked(repos.get(repo.slug), branch, now)
            sink.write(
                stamp(
                    {
                        "event": "poll",
                        "status": "workflows-error",
                        "repo": repo.slug,
                        "error": str(exc),
                    },
                    now,
                )
            )
            failed = True
            continue
        if result.failed_events:
            unread_events[repo.slug] = frozenset(result.failed_events)
            sink.write(
                stamp(
                    {
                        "event": "poll",
                        "status": "workflows-unread",
                        "repo": repo.slug,
                        "events": list(result.failed_events),
                        "error": "; ".join(dict.fromkeys(result.errors)),
                    },
                    now,
                )
            )
        repos[repo.slug] = poll_workflows.evaluate_repo(
            repo,
            branch,
            result.runs,
            repos.get(repo.slug),
            now,
            assigned=assigned,
            failed_events=result.failed_events,
            tag_passes=result.tag_passes,
        )
        if read_events is not None:
            read_events[repo.slug] = poll_workflows.WATCHED_EVENTS - poll_workflows.skipped_events(
                result.failed_events
            )
    return repos, unread_events, failed


def workflows_round(
    delivery: _common.PollDelivery,
    snapshots: Mapping[str, Snapshot],
    sink: Sink,
    deadline: float,
    *,
    read_events: dict[str, frozenset[str]] | None = None,
) -> bool:
    state = delivery.paths.state_dir
    path = state / poll_workflows.NAME
    send_until = deadline + _poll_rounds.POLL_SEND_SECONDS - poll_workflows.DEADLINE_RESERVE
    try:
        with alerts_lock(state / poll_workflows.LOCK):
            try:
                ledger = poll_workflows.load(path)
            except (OSError, ValueError) as exc:
                _poll_rounds.update_error(sink, "workflows-unread", exc)
                return True
            now = int(time.time())
            branches = {slug: snap.branch for slug, snap in snapshots.items() if snap.branch}
            due = poll_workflows.due_repos(ledger, delivery.settings.repos, branches, now)[
                : poll_workflows.MAX_REPOS_PER_ROUND
            ]
            read_until = min(
                time.monotonic() + poll_workflows.READ_SECONDS, send_until - BOARD_SECONDS
            )
            repos, unread_events, failed = _refresh_workflow_repos(
                ledger, due, sink, read_until, now, read_events=read_events
            )
            refreshed = replace(ledger, repos=repos)
            current, ready = poll_workflows.advance(
                refreshed,
                delivery.settings.repos,
                now,
                branches=branches,
                unread_events=unread_events,
            )
            queue = _poll_rounds.WorkflowQueue(path, ledger, sink)
            queue.keep(current)
            if not ready and not queue.ledger.pending:
                return failed
            delivery_failed = _poll_rounds.deliver_workflows(queue, ready, delivery, send_until)
            return failed or delivery_failed
    except BlockingIOError:
        if read_events is not None:
            read_events.clear()
        return False
    except (OSError, ValueError) as exc:
        if read_events is not None:
            read_events.clear()
        _poll_rounds.update_error(sink, "workflows-error", exc)
        return True


def fetch_search(
    settings: PollSettings, sink: Sink, deadline: float, *, guard: float
) -> tuple[list[Requests], bool, bool]:
    tokens, missing = waiting.search_tokens(settings, os.environ)
    answers: list[Requests] = []
    bad, unanswered = False, bool(missing)
    extra: dict[str, Any] = (
        {"send": bounded_send(deadline)} if review_requests is github.review_requests else {}
    )
    for token in tokens:
        if time.monotonic() + guard > deadline:
            unanswered = True
            break
        try:
            answers.append(review_requests(settings.maintainer, token, **extra))
        except (Unreachable, ValueError) as exc:
            _poll_rounds.update_error(sink, "waiting-search-failed", exc)
            unanswered, bad = True, bad or isinstance(exc, ValueError)
    return answers, bad, unanswered


def fetch_waiting_repos(
    settings: PollSettings, state: Path, deadline: float, *, extra_keys: Iterable[str] = ()
) -> FreshReads:
    before, pulls, memory = None, {}, None
    with contextlib.suppress(ValueError):
        before = waiting.load(state / waiting.NAME)
    with contextlib.suppress(OSError, ValueError):
        pulls = pull_list.load(state / pull_list.NAME, settings.dev) or {}
    with contextlib.suppress(OSError, ValueError):
        memory = poll_memory.load(state / poll_memory.NAME)
    if before is None or before.maintainer != settings.maintainer:
        before = waiting.Stored(settings.maintainer)
    repos = waiting.target_repos(settings, before, pulls, extra_keys=extra_keys)
    if not repos:
        return {}, {}, frozenset(), pulls

    def read_one(repo: PollRepo, token: str) -> tuple[float, Snapshot]:
        if time.monotonic() >= deadline:
            raise Unreachable("out of time")
        started = time.time()
        extra: dict[str, object] = {"send": bounded_send(deadline)} if fetch is github.fetch else {}
        snap = judging(repo, fetch)(
            repo.slug, token, expired=lambda: time.monotonic() >= deadline, listing=True, **extra
        )
        cancelled = (
            memory.repos[repo.slug].cancelled
            if memory and repo.slug in memory.repos
            else frozenset()
        )
        return started, resolve_cancelled(snap, cancelled)[0]

    snapshots, started_at, failed = {}, {}, set()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=waiting.COLLECT_WORKERS)
    try:
        futures: dict[concurrent.futures.Future[tuple[float, Snapshot]], PollRepo] = {}
        for repo in repos:
            try:
                futures[executor.submit(read_one, repo, token_for(repo.slug, os.environ))] = repo
            except ValueError:
                failed.add(repo.slug)
        done, _ = concurrent.futures.wait(futures, timeout=max(0.0, deadline - time.monotonic()))
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    for fut, repo in futures.items():
        try:
            if fut not in done:
                raise ReadDeadline
            started_at[repo.slug], snapshots[repo.slug] = fut.result()
        except (Unreachable, ValueError, ReadDeadline):
            failed.add(repo.slug)
    return snapshots, started_at, frozenset(failed), pulls


def overlaid_pulls(
    settings: PollSettings, state: Path, now: int, fresh: FreshReads
) -> tuple[
    waiting.Part,
    dict[str, pull_list.Entry],
    Mapping[str, pull_list.Entry],
    set[str],
    set[str],
    dict[str, Snapshot],
]:
    snapshots, direct_at, failed, before_pulls = fresh
    read_at = {slug: int(at) for slug, at in direct_at.items()}
    stored, memory = None, None
    with contextlib.suppress(OSError, ValueError):
        stored = pull_list.load(state / pull_list.NAME, settings.dev)
    if stored is None and not snapshots:
        return waiting.Part(problems=(waiting.PULLS_UNREAD,)), {}, {}, set(), set(), {}
    disk_pulls: Mapping[str, pull_list.Entry] = stored or {}
    base = dict(disk_pulls)
    try:
        claims, targets, _ = poll_claim_inputs(settings, state)
        memory = poll_memory.load(state / poll_memory.NAME)
    except (OSError, ValueError):
        claims, targets = {}, {}
    seen = {
        repo.slug: _poll_model.with_claims(
            memory.repos.get(repo.slug, _poll_model.RepoMemory())
            if memory
            else _poll_model.RepoMemory(),
            claims.get(repo.slug, {}),
        ).pulls
        for repo in settings.repos
    }
    reading = pull_list.Reading(
        settings=settings,
        seen=seen,
        claims=claims,
        finding_targets=targets or {},
        snapshots=snapshots,
        read_at=read_at,
        label=None,
        now=now,
    )
    newer_on_disk = {
        slug
        for slug, snap_at in read_at.items()
        if (entry := disk_pulls.get(slug)) is not None
        and entry.read_at is not None
        and (
            entry.read_at > snap_at
            or (entry.read_at == snap_at and entry != before_pulls.get(slug))
        )
    }
    usable = {
        slug for slug, snap in snapshots.items() if snap.has_listing and slug not in newer_on_disk
    }
    before_listed = {
        i.key.lower()
        for i in waiting.listed_items(settings, base)
        if i.key.partition("#")[0] in usable
    }
    for repo in settings.repos:
        if repo.slug in usable:
            base[repo.slug] = pull_list.entry(
                reading, repo, snapshots[repo.slug], base.get(repo.slug)
            )
        elif (
            (
                repo.slug in failed
                or (repo.slug in snapshots and not snapshots[repo.slug].has_listing)
            )
            and repo.slug not in newer_on_disk
            and repo.slug in base
        ):
            base[repo.slug] = replace(base[repo.slug], complete=False)
    part = (
        waiting.Part(waiting.listed_items(settings, base), None, (waiting.PULLS_UNREAD,))
        if stored is None and len(base) < len(settings.repos)
        else waiting.listed_part(settings, base, now)
    )
    lag_snaps = {slug: snap for slug, snap in snapshots.items() if slug not in newer_on_disk}
    return part, base, disk_pulls, before_listed, usable, lag_snaps


def started_between(ours: float, theirs: float | None, now: float) -> float | None:
    # A start in the future comes from a clock that was set back, and must not block later reads.
    return theirs if theirs is not None and ours < theirs <= now else None


def updated_gone(
    before: waiting.Stored,
    settings: PollSettings,
    disk_pulls: Mapping[str, pull_list.Entry],
    fresh: tuple[Mapping[str, Snapshot], Mapping[str, float], set[str], set[str]],
    current: tuple[waiting.Part, waiting.Part],
) -> dict[str, int]:
    snapshots, read_at, usable, before_listed = fresh
    search, listed = current
    gone = waiting.prune_gone(before.gone, settings, disk_pulls)
    read_low = {s.lower(): s for s in usable if not snapshots[s].truncated}
    had = {
        i.key.lower()
        for i in (*before.search.items, *before.listed.items)
        if i.kind == waiting.PULL
    } | before_listed
    after = {i.key.lower() for i in (*search.items, *listed.items)}
    for key in after:
        if key.partition("#")[0] in read_low:
            gone.pop(key, None)
    for key in had - after:
        if (slug := read_low.get(key.partition("#")[0])) is not None:
            gone[key] = int(read_at[slug])
    return gone


def resolve_listed(
    before: waiting.Stored,
    settings: PollSettings,
    state: Path,
    now: int,
    fresh: FreshReads | None,
) -> tuple[
    waiting.Part,
    Mapping[str, pull_list.Entry],
    Mapping[str, pull_list.Entry],
    set[str],
    set[str],
    dict[str, Snapshot],
    dict[str, int],
]:
    if fresh is None:
        listed, pulls = waiting.read_listed(settings, state / pull_list.NAME, now)
        disk_pulls: Mapping[str, pull_list.Entry] = pulls
        before_listed, usable, lag_snaps = set[str](), set[str](), dict[str, Snapshot]()
        usable_at: dict[str, int] = {}
    else:
        listed, pulls, disk_pulls, before_listed, usable, lag_snaps = overlaid_pulls(
            settings, state, now, fresh
        )
        usable_at = {slug.lower(): int(fresh[1][slug]) for slug in usable}
    listed_read_at = waiting.prune_listed_read_at(before.listed_read_at, settings, disk_pulls)
    keep_listed = {
        slug_low
        for slug_low, at in listed_read_at.items()
        if (fresh_at := usable_at.get(slug_low)) is None or fresh_at < at
    }
    for slug_low, snap_at in usable_at.items():
        if snap_at >= listed_read_at.get(slug_low, -1):
            listed_read_at[slug_low] = snap_at
    return (
        waiting.keep_newer_listed(listed, before.listed, keep_listed),
        pulls,
        disk_pulls,
        before_listed,
        usable,
        lag_snaps,
        listed_read_at,
    )


def default_branches(
    settings: PollSettings, state: Path, snapshots: Mapping[str, Snapshot]
) -> dict[str, str]:
    # Only GitHub's answer counts: a clone named in a task text could claim any default branch.
    known: Mapping[str, poll_workflows.RepoState] = {}
    with contextlib.suppress(OSError, ValueError):
        known = poll_workflows.load(state / poll_workflows.NAME).repos
    found = {
        repo.slug.lower(): (snapshots[repo.slug].branch if repo.slug in snapshots else None)
        or (known[repo.slug].branch if repo.slug in known else None)
        for repo in settings.repos
    }
    return {slug: branch for slug, branch in found.items() if branch}


def read_pushes(
    read: waiting.TaskRead,
    paths: _common.ClockPaths,
    defaults: Mapping[str, str],
    sink: Sink,
    deadline: float,
) -> waiting_pushes.Records | None:
    if read.text_command is None:
        return None if read.failed else {}
    stored: waiting.Stored | None = None
    with contextlib.suppress(OSError, ValueError):
        stored = waiting.load(paths.state_dir / waiting.NAME)
    before = stored.pushes if stored else {}
    context = waiting_pushes.Context(read.text_command, paths.env, defaults, time.time())
    try:
        return waiting_pushes.refreshed(read.for_maintainer(), before, context, deadline)
    except Exception as exc:  # noqa: BLE001
        _poll_rounds.update_error(
            sink, "waiting-pushes-error", ValueError(printable(f"{type(exc).__name__}: {exc}"))
        )
        return waiting_pushes.unread(before)


def collect_waiting(
    config: Path,
    delivery: _common.PollDelivery,
    sink: Sink,
    deadline: float,
    *,
    started_at: float | None = None,
) -> bool:
    settings, paths = delivery.settings, delivery.paths
    path = paths.state_dir / waiting.NAME
    guard = GITHUB_TIMEOUT + task_list.SECONDS if started_at is None else 0.5
    search_started_at = time.time()
    answers, bad, unanswered = fetch_search(settings, sink, deadline, guard=guard)
    tasks_started_at = time.time()
    task_read = waiting.read_tasks(config.parent, paths.env, int(tasks_started_at))
    fresh: FreshReads | None = None
    if started_at is not None:
        search_keys = (waiting.ref(f.repo, f.number) for a in answers for f in a.found)
        fresh = fetch_waiting_repos(settings, paths.state_dir, deadline, extra_keys=search_keys)
    defaults = default_branches(settings, paths.state_dir, fresh[0] if fresh else {})
    pushes = read_pushes(task_read, paths, defaults, sink, deadline)
    on_github = waiting_push.on_github(pushes, os.environ, sink, deadline, bounded_send)
    waiting_lock = (
        alerts_lock(paths.state_dir / waiting.LOCK)
        if started_at is None
        else alerts_lock(paths.state_dir / waiting.LOCK, wait=waiting.LOCK_WAIT)
    )
    with waiting_lock:
        try:
            before = waiting.load(path)
        except ValueError as exc:
            _poll_rounds.update_error(sink, "waiting-unread", exc)
            before = None
        if before is None or before.maintainer != settings.maintainer:
            before = waiting.Stored(settings.maintainer)
        saved_at = time.time()
        now = int(saved_at)
        snapshots, read_at, _, _ = fresh or ({}, {}, frozenset(), {})
        listed, pulls, disk_pulls, before_listed, usable, lag_snaps, listed_read_at = (
            resolve_listed(before, settings, paths.state_dir, now, fresh)
        )
        newer_search = started_between(search_started_at, before.search_started_at, saved_at)
        keep_search, search_failed = newer_search is not None, unanswered and not answers
        if newer_search is not None:
            later = {slug: s for slug, s in lag_snaps.items() if read_at[slug] > newer_search}
            search = waiting.drop_lagging(before.search, later, settings.maintainer)
        else:
            search = waiting.search_part(
                answers, failed=unanswered, before=before.search, now=now, context=(settings, pulls)
            )
            search = waiting.drop_lagging(
                replace(search, items=waiting.owned(search.items, settings, pulls)),
                lag_snaps,
                settings.maintainer,
            )
        gone = updated_gone(
            before,
            settings,
            disk_pulls,
            (snapshots, read_at, usable, before_listed),
            (search, listed),
        )
        listed = waiting.without_gone(listed, gone)
        if not keep_search:
            search = waiting.without_gone(search, gone, check_since=True)
        keep_tasks = (
            started_between(tasks_started_at, before.tasks_started_at, saved_at) is not None
        )
        next_collected_at = (
            before.collected_at
            if started_at is None
            else started_between(started_at, before.collected_at, saved_at) or started_at
        )
        recorded_answers = waiting_answers.load(paths.state_dir)
        before = waiting.visible(before, recorded_answers)
        tasks = (
            before.tasks
            if keep_tasks
            else waiting.tasks_part(task_read, before.tasks, recorded_answers)
        )
        records = waiting_push.settle(
            paths.state_dir,
            sink,
            before.pushes if keep_tasks or pushes is None else pushes,
            waiting_push.task_view(tasks, task_read, kept=keep_tasks),
            defaults=defaults,
            pulls=pulls,
            on_github=on_github,
        )
        stored = waiting.Stored(
            settings.maintainer,
            search,
            listed,
            tasks if keep_tasks else waiting.without_finished(tasks, task_read, records),
            next_collected_at,
            gone,
            before.search_started_at if keep_search or search_failed else search_started_at,
            before.tasks_started_at if keep_tasks or task_read.failed else tasks_started_at,
            waiting.learned_bots(
                before.bots,
                answers,
                (*search.items, *listed.items),
                whole=not keep_search and not search.problems and not listed.problems,
            ),
            listed_read_at,
            records,
        )
        waiting.save(path, stored)
        if not keep_tasks and not task_read.failed:
            waiting_answers.prune(paths.state_dir, recorded_answers, stored.tasks_started_at)
        clean_waiting_snoozes(
            paths.state_dir / waiting.SNOOZES, waiting.visible(stored, recorded_answers), now, sink
        )
    return bad


def clean_waiting_snoozes(path: Path, stored: waiting.Stored, now: int, sink: Sink) -> None:
    damaged = False
    try:
        before = waiting.load_snoozes(path)
    except waiting.SnoozeDamaged as exc:
        _poll_rounds.update_error(sink, "waiting-snooze-unread", exc)
        before, damaged = (), True
    except (OSError, waiting.SnoozeError) as exc:
        _poll_rounds.update_error(sink, "waiting-snooze-unread", exc)
        return
    kept, ended = waiting.prune_snoozes(stored, before, now)
    if damaged or kept != before:
        try:
            waiting.save_snoozes(path, kept)
        except (OSError, ValueError) as exc:
            _poll_rounds.update_error(sink, "waiting-snooze-error", exc)
            return
    for snooze, why in ended:
        sink.write(
            stamp(
                {
                    "event": "waiting-snooze",
                    "status": "ended",
                    "key": snooze.key,
                    "reason": why,
                },
                now,
            )
        )


def _newly_told_workflows(
    wf_before: poll_workflows.Ledger | None, wf_after: poll_workflows.Ledger | None
) -> frozenset[tuple[str, str]]:
    if wf_after is None:
        return frozenset()
    active: set[tuple[str, str]] = {
        (n.repo, n.mark) for n in wf_after.pending if n.kind == poll_workflows.KIND
    }
    for repo_slug, repo_state in wf_after.repos.items():
        prev_state = wf_before.repos.get(repo_slug) if wf_before else None
        for key, wf in repo_state.failing.items():
            prev_wf = prev_state.failing.get(key) if prev_state else None
            if wf.told and not (prev_wf is not None and prev_wf.told and prev_wf.mark == wf.mark):
                active.add((repo_slug, wf.mark))
    return frozenset(active)


def _reminder_context(  # noqa: PLR0913
    config: Path,
    delivery: _common.PollDelivery,
    snapshots: Mapping[str, Snapshot],
    remind_days: int,
    *,
    update_snapshots: Mapping[str, Snapshot | None],
    red_main_active: frozenset[tuple[str, str]],
    update_red_active: frozenset[tuple[str, int, str]],
    updates_unread: bool,
    wf_before: poll_workflows.Ledger | None,
    workflow_read: Mapping[str, frozenset[str]],
) -> poll_red_reminders.ObservationContext:
    state = delivery.paths.state_dir
    memory = poll_memory.load(state / poll_memory.NAME)
    claims = pull_claims.load(state / pull_claims.NAME)
    bots: updates.Settings | None = None
    updates_ledger: poll_updates.Ledger | None = None
    try:
        bots = updates.load_settings(config.with_name(updates.NAME))
        if bots and bots.notify and not updates_unread:
            updates_ledger = poll_updates.load(state / poll_updates.NAME)
    except (OSError, ValueError):
        updates_unread = True
    workflows_ledger: poll_workflows.Ledger | None = None
    if workflow_read:
        with contextlib.suppress(OSError, ValueError):
            workflows_ledger = poll_workflows.load(state / poll_workflows.NAME)
    all_red_main = red_main_active | frozenset(
        (n.repo, n.mark) for n in (memory.pending if memory else ()) if n.kind == "red-main"
    )
    all_updates = update_red_active | frozenset(
        (n.repo, n.number, n.mark)
        for n in (updates_ledger.pending if updates_ledger else ())
        if n.kind == poll_updates.RED and n.number is not None
    )
    return poll_red_reminders.ObservationContext(
        settings=delivery.settings,
        remind_days=remind_days,
        snapshots=snapshots,
        memory=memory,
        claims=claims,
        bots=bots,
        updates_ledger=updates_ledger,
        workflows_ledger=workflows_ledger,
        update_snapshots=update_snapshots,
        red_main_active=all_red_main,
        update_red_active=all_updates,
        workflow_active=_newly_told_workflows(wf_before, workflows_ledger),
        workflow_read=workflow_read,
        updates_unread=updates_unread,
    )


def _round_still_current(saved: os.stat_result | None, memory_path: Path) -> bool:
    if saved is None:
        return False
    try:
        return os.path.samestat(saved, memory_path.stat())
    except OSError:
        return False


def _reconcile_only(
    path: Path, delivery: _common.PollDelivery, sink: Sink, send_until: float
) -> bool:
    if not poll_red_reminders.awaits_receipt(path):
        return False
    with alerts_lock(delivery.paths.state_dir / poll_red_reminders.LOCK):
        queue = _poll_rounds.RedReminderQueue(path, poll_red_reminders.load(path), sink)
        return _poll_rounds.deliver_red_reminders(
            queue, None, (), delivery, deadline=send_until, now=int(time.time())
        )


def red_reminders_round(  # noqa: PLR0913
    config: Path,
    delivery: _common.PollDelivery,
    snapshots: Mapping[str, Snapshot],
    sink: Sink,
    deadline: float,
    *,
    update_snapshots: Mapping[str, Snapshot | None],
    red_main_active: frozenset[tuple[str, str]],
    update_red_active: frozenset[tuple[str, int, str]],
    updates_unread: bool,
    wf_before: poll_workflows.Ledger | None,
    workflow_read: Mapping[str, frozenset[str]],
) -> bool:
    state = delivery.paths.state_dir
    path = state / poll_red_reminders.NAME
    switch = config.with_name(poll_red_reminders.CONFIG)
    send_until = deadline + _poll_rounds.POLL_SEND_SECONDS - poll_red_reminders.DEADLINE_RESERVE
    try:
        remind_days = poll_red_reminders.load_remind_days(switch)
        if remind_days is None or not delivery.round_is_current():
            return _reconcile_only(path, delivery, sink, send_until)
        ctx = _reminder_context(
            config,
            delivery,
            snapshots,
            remind_days,
            update_snapshots=update_snapshots,
            red_main_active=red_main_active,
            update_red_active=update_red_active,
            updates_unread=updates_unread,
            wf_before=wf_before,
            workflow_read=workflow_read,
        )
        with alerts_lock(state / poll_red_reminders.LOCK):
            ledger = poll_red_reminders.load(path)
            now = int(time.time())
            queue = _poll_rounds.RedReminderQueue(path, ledger, sink)
            if not delivery.round_is_current():
                return (
                    _poll_rounds.deliver_red_reminders(
                        queue, None, (), delivery, deadline=send_until, now=now
                    )
                    if any(n.message is not None for n in ledger.pending)
                    else False
                )
            view = poll_red_reminders.observe(ctx)
            current, ready = poll_red_reminders.advance(ledger, view, now)
            queue.keep(current)
            return (
                _poll_rounds.deliver_red_reminders(
                    queue, view, ready, delivery, deadline=send_until, now=now
                )
                if ready or queue.ledger.pending
                else False
            )
    except BlockingIOError:
        return False
    except (OSError, ValueError) as exc:
        _poll_rounds.update_error(sink, "red-reminders-error", exc)
        return True


def _reserve_updates_lock(locks: contextlib.ExitStack, state_dir: Path, sink: Sink) -> bool:
    try:
        locks.enter_context(alerts_lock(state_dir / "updates.lock"))
    except BlockingIOError:
        return False
    except OSError as exc:
        _poll_rounds.update_error(sink, "updates-unread", exc)
        return False
    return True


def ordinary_round(
    config: Path, delivery: _common.PollDelivery, sink: Sink, deadline: float
) -> tuple[int, bool] | None:
    paths = delivery.paths
    failed = False
    red_main_active: set[tuple[str, str]] = set()
    update_red_active: set[tuple[str, int, str]] = set()
    update_snapshots: dict[str, Snapshot | None] = {}
    updates_unread = False
    memory_path = paths.state_dir / poll_memory.NAME
    saved: os.stat_result | None = None
    with contextlib.ExitStack() as pin:
        with contextlib.ExitStack() as locks:
            try:
                with alerts_lock(paths.state_dir / "poll.lock"):
                    before_cancelled = poll_memory.load_cancelled(
                        paths.state_dir / poll_memory.CANCELLED_NAME
                    )
                    code, snapshots, listed = poll_once(
                        delivery,
                        sink,
                        config.with_name(reviewed_merges.CONFIG),
                        red_main_active=red_main_active,
                    )
                    try:
                        # Pin this inode while a later round can replace poll.json.
                        memory_file = pin.enter_context(memory_path.open("rb"))
                        saved = os.fstat(memory_file.fileno())
                    except OSError as exc:
                        _poll_rounds.update_error(sink, "updates-unread", exc)
                        saved = None
                        updates_unread = True
                    # Reserve the update turn in survey order, then release poll.lock before work.
                    have_updates_lock = saved is not None and _reserve_updates_lock(
                        locks, paths.state_dir, sink
                    )
                    if not have_updates_lock:
                        updates_unread = True
            except BlockingIOError:
                sink.write(stamp({"event": "poll", "status": "busy-lock"}, time.time()))
                return None
            if saved is not None and have_updates_lock:
                try:
                    updates_delivery = replace(
                        delivery, round_is_current=partial(_round_still_current, saved, memory_path)
                    )
                    failed = update_round(
                        config,
                        updates_delivery,
                        snapshots,
                        sink,
                        deadline,
                        cancelled=before_cancelled,
                        update_red_active=update_red_active,
                        refreshed_updates=update_snapshots,
                    )
                except (OSError, ValueError) as exc:
                    _poll_rounds.update_error(sink, "update-notices-error", exc)
                    failed = True
                    updates_unread = True
        reminders_on = config.with_name(poll_red_reminders.CONFIG).exists()
        wf_before: poll_workflows.Ledger | None = None
        if reminders_on:
            with contextlib.suppress(OSError, ValueError):
                wf_before = poll_workflows.load(paths.state_dir / poll_workflows.NAME)
        wf_read: dict[str, frozenset[str]] | None = {} if reminders_on else None
        workflows_failed = (
            workflows_round(delivery, snapshots, sink, deadline, read_events=wf_read)
            if wf_read is not None
            else workflows_round(delivery, snapshots, sink, deadline)
        )
        reminders_delivery = replace(
            delivery, round_is_current=partial(_round_still_current, saved, memory_path)
        )
        reminders_failed = red_reminders_round(
            config,
            reminders_delivery,
            snapshots,
            sink,
            deadline,
            update_snapshots=update_snapshots,
            red_main_active=frozenset(red_main_active),
            update_red_active=frozenset(update_red_active),
            updates_unread=updates_unread,
            wf_before=wf_before,
            workflow_read=wf_read or {},
        )
        releases_failed = release_notices.notice_round(
            config, reminders_delivery, snapshots, sink, deadline, bounded_send=bounded_send
        )
    unsound = failed or workflows_failed or reminders_failed or releases_failed
    return int(bool(code) or unsound), listed


def refresh_updates(  # noqa: PLR0913
    config: Path,
    delivery: _common.PollDelivery,
    bots: updates.Settings | None,
    sink: Sink,
    deadline: float,
    *,
    cancelled: Mapping[str, frozenset[str]] | None = None,
) -> tuple[str, Snapshot | None] | None:
    settings = delivery.settings
    path = delivery.paths.state_dir / updates.LIST
    if bots is None:
        path.unlink(missing_ok=True)
        return None
    now = int(time.time())
    listing = updates.kept(path, bots)
    repo = updates.due(listing, settings.repos, now)
    if repo is None or deadline - time.monotonic() < GITHUB_TIMEOUT:
        return None
    remembered = (cancelled or {}).get(repo.slug, frozenset())
    read = partial(read_updates, bots=bots, remembered=remembered)
    found, line, snapshot = updates.entry(
        bots, settings.maintainer, repo, lambda r: read(r, token_for(r.slug, os.environ)), now
    )
    current = updates.load_settings(config)
    if current != bots:
        if current is None:
            path.unlink(missing_ok=True)
        return None
    slugs = {known.slug for known in settings.repos}
    still = {slug: seen for slug, seen in listing.items() if slug in slugs}
    try:
        updates.save(path, {**still, repo.slug: found}, bots)
    except OSError as exc:
        _poll_rounds.update_error(sink, "updates-unread", exc)
    unread = None if snapshot is None else status_unread_line(repo, snapshot)
    for said in (line, unread):
        if said is not None:
            sink.write(stamp(said, now))
    return repo.slug, snapshot


def update_round(  # noqa: PLR0913
    poll_config: Path,
    delivery: _common.PollDelivery,
    snapshots: Mapping[str, Snapshot],
    sink: Sink,
    deadline: float,
    *,
    cancelled: Mapping[str, frozenset[str]] | None = None,
    update_red_active: set[tuple[str, int, str]] | None = None,
    refreshed_updates: dict[str, Snapshot | None] | None = None,
) -> bool:
    config = poll_config.with_name(updates.NAME)
    path = delivery.paths.state_dir / poll_updates.NAME
    send_until = deadline + _poll_rounds.POLL_SEND_SECONDS
    refreshed = None
    try:
        bots = updates.load_settings(config)
    except (ValueError, OSError) as exc:
        _poll_rounds.update_error(sink, "updates-unread", exc)
        return (
            _poll_rounds.deliver_updates(poll_updates.load(path), (), delivery, sink, send_until)
            if path.exists()
            else False
        )
    try:
        refreshed = refresh_updates(config, delivery, bots, sink, deadline, cancelled=cancelled)
    except (ValueError, OSError) as exc:
        _poll_rounds.update_error(sink, "updates-unread", exc)
    if not (bots and bots.notify) and not path.exists():
        return False

    saved = poll_updates.load(path)
    try:
        current = updates.load_settings(config)
        settings = load_poll(poll_config)
    except (ValueError, OSError) as exc:
        _poll_rounds.update_error(sink, "updates-unread", exc)
        return _poll_rounds.deliver_updates(saved, (), delivery, sink, send_until)
    repos = settings.repos if settings else ()
    enabled = current.bots if current and current.notify else ()
    ledger = poll_updates.current(saved, enabled, repos)
    fresh_repo = None
    if refreshed and enabled and current == bots and any(r.slug == refreshed[0] for r in repos):
        fresh_repo, snapshot = refreshed
        ledger = poll_updates.refresh(ledger, fresh_repo, snapshot, time.time())
        if refreshed_updates is not None:
            refreshed_updates[fresh_repo] = snapshot
    ledger, ready = poll_updates.advance(ledger, repos, snapshots, fresh_repo)
    for notice in saved.pending:
        if notice not in ledger.pending:
            sink.write(stamp(poll_memory.withdrawn(notice), time.time()))
    if ledger != saved:
        poll_updates.save(path, ledger)
    if update_red_active is not None:
        update_red_active.update(
            (n.repo, n.number, n.mark)
            for n in (*ready, *ledger.pending)
            if n.kind == poll_updates.RED and n.number is not None
        )
    return _poll_rounds.deliver_updates(ledger, ready, delivery, sink, send_until)


def _identity_details(settings: PollSettings, found: poll_memory.Round) -> dict[str, str]:
    return {
        n.trigger_id: detail
        for n in found.ready
        if n.kind == "commit-identity"
        and n.number is not None
        and n.repo in found.snapshots
        and (
            detail := _poll_model.identity_detail(
                settings, found.snapshots[n.repo], n.number, n.mark
            )
        )
        is not None
    }


def _strip_identity(memory: poll_memory.Memory, enabled: bool) -> poll_memory.Memory:
    if enabled:
        return memory
    return replace(
        memory,
        repos={slug: replace(repo, identity_told={}) for slug, repo in memory.repos.items()},
        identity_pending=(),
    )


def poll_once(
    delivery: _common.PollDelivery,
    sink: Sink,
    review_config: Path,
    *,
    red_main_active: set[tuple[str, str]] | None = None,
) -> tuple[int, Mapping[str, Snapshot], bool]:
    now = time.time()
    state = delivery.paths.state_dir
    claims, finding_targets, diagnostics = poll_claim_inputs(delivery.settings, state)
    loaded = poll_memory.load(state / poll_memory.NAME)
    known = (
        None if loaded is None else _strip_identity(loaded, bool(delivery.settings.commit_emails))
    )
    label = None
    review_failed = False
    try:
        label = reviewed_merges.load_label(review_config)
    except (OSError, ValueError) as exc:
        _poll_rounds.update_error(sink, "reviewed-merges-error", exc)
        review_failed = True
    deadline = time.monotonic() + _poll_rounds.POLL_SECONDS

    def expired() -> bool:
        return time.monotonic() >= deadline

    read_at: dict[str, int] = {}

    def read(repo: PollRepo, since: str | None) -> Snapshot:
        token = token_for(repo.slug, os.environ)
        started = int(time.time())
        extra: dict[str, object] = {"send": send_in_time(deadline)} if fetch is github.fetch else {}
        found = judging(repo, fetch, commits=bool(delivery.settings.commit_emails))(
            repo.slug, token, since=since, expired=expired, label=label, listing=True, **extra
        )
        read_at[repo.slug] = started
        return found

    reader = Reader(read, Unreachable, expired, workers=_poll_model.READ_WORKERS)
    found = advance(
        delivery.settings, known, claims, reader, int(now), finding_targets=finding_targets
    )
    if finding_targets is None:
        sink.write(stamp({"event": "poll", "status": "dispatch-unread", "apply": True}, now))
    recovered = _poll_rounds.recovered_notices(found.ready, claims, finding_targets or {})
    for line in (*diagnostics, *found.lines):
        sink.write(stamp(line, now))
    branches = {
        n.trigger_id: found.snapshots[n.repo].branch for n in found.ready if n.kind == "red-main"
    }
    details = _identity_details(delivery.settings, found)
    memory, delivery_failed = _poll_rounds.deliver_poll(
        replace(delivery, recovered=recovered),
        found.memory,
        found.ready,
        sink,
        branches,
        details=details,
    )
    if red_main_active is not None:
        red_main_active.update(
            (n.repo, n.mark) for n in (*found.ready, *memory.pending) if n.kind == "red-main"
        )
    poll_memory.save(
        state / poll_memory.NAME, _strip_identity(memory, bool(delivery.settings.commit_emails))
    )
    reading = pull_list.Reading(
        settings=delivery.settings,
        seen={slug: repo.pulls for slug, repo in memory.repos.items()},
        claims=claims,
        finding_targets=finding_targets or {},
        snapshots=found.snapshots,
        read_at=read_at,
        label=label,
        now=int(time.time()),
    )
    listed = store_pull_list(state, reading, sink, review_config.with_name(stale_pulls.CONFIG))
    store_releases(state / releases.NAME, reading, sink)
    return int(found.failed or delivery_failed or review_failed), found.snapshots, listed


def store_pull_list(state: Path, reading: pull_list.Reading, sink: Sink, switch: Path) -> bool:
    listed = False
    try:
        stored = keep_pull_list(state / pull_list.NAME, reading, sink)
        listed = True
        forget_parked(reading.settings, stored, sink, switch=switch, state=state)
    except Exception as exc:  # noqa: BLE001
        _poll_rounds.update_error(
            sink, "pulls-error", ValueError(printable(f"{type(exc).__name__}: {exc}"))
        )
    return listed


def store_releases(path: Path, reading: pull_list.Reading, sink: Sink) -> None:
    unread = sorted(
        s for s, found in reading.snapshots.items() if found.has_listing and found.releases is None
    )
    if unread:
        line = {"event": "poll", "status": "releases-unread", "repos": unread}
        sink.write(stamp(line, reading.now))
    try:
        try:
            before = releases.load(path)
        except ValueError as exc:
            _poll_rounds.update_error(sink, "releases-error", exc)
            before = None
        slugs = [repo.slug for repo in reading.settings.repos]
        stored = releases.refreshed(
            before or releases.Store(), slugs, reading.snapshots, reading.now
        )
        releases.save(path, stored)
    except (OSError, ValueError) as exc:
        _poll_rounds.update_error(sink, "releases-error", exc)


def keep_pull_list(
    path: Path, reading: pull_list.Reading, sink: Sink
) -> dict[str, pull_list.Entry]:
    unlisted = sorted(slug for slug, found in reading.snapshots.items() if not found.has_listing)
    if unlisted:
        line = {"event": "poll", "status": "listing-unread", "repos": unlisted}
        sink.write(stamp(line, reading.now))
    dev, label = reading.settings.dev, reading.label
    kept = pull_list.previous(path, dev, label)
    stored = pull_list.refreshed(kept, reading)
    pull_list.save(path, stored, dev, label)
    return stored


def forget_parked(
    settings: PollSettings,
    stored: Mapping[str, pull_list.Entry],
    sink: Sink,
    *,
    switch: Path,
    state: Path,
) -> None:
    path = state / stale_pulls.NAME
    try:
        if stale_pulls.load_quiet_days(switch) is None or not path.exists():
            return
        with stale_pulls.locked(state, wait=False):
            held = stale_pulls.load(path)
            left = stale_pulls.remaining(held, settings, stored)
            if left != held:
                stale_pulls.save(path, left)
    except BlockingIOError:
        return
    except (OSError, ValueError) as exc:
        _poll_rounds.update_error(sink, "stale-pulls-error", exc)


def listed_pulls(config: Path, state_dir: Path) -> dict[str, object]:
    settings = _common.poll_settings(config)
    facts, warnings = stale_pulls.facts(
        rule=config.with_name(stale_pulls.CONFIG), store=state_dir / stale_pulls.NAME
    )
    stored = _common.stored_pulls(settings, state_dir)
    return pull_list.document(settings, stored, int(time.time()), facts, warnings)


def run_pulls(args: argparse.Namespace) -> int:
    try:
        paths = _common.clock_paths(args)
        config = args.config or paths.config_home / "slimemold/poll.toml"
        document = listed_pulls(config, paths.state_dir)
    except (ValueError, OSError) as exc:
        print(f"slimemold pulls: {printable(exc)}", file=sys.stderr)
        return 1
    print(json.dumps(document))
    return 0
