import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path

from slimemold.reviews.github import WorkflowRun
from slimemold.reviews.poll import Repo, branch_name, owner_for, slug
from slimemold.reviews.poll_delivery import MORE, TRIES
from slimemold.reviews.poll_memory import Notice, pending_notice, queued
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import valid_name

NAME = "poll-workflows.json"
LOCK = "poll-workflows.lock"
KIND = "workflow-red"
VERSION = 1
REFRESH = 3600
MAX_REPOS_PER_ROUND = 3
READ_SECONDS = 15.0
PREVIEW_SECONDS = 60.0
PREVIEW_WORKERS = 4
DEADLINE_RESERVE = 15.0
STALE_DAYS = 40
STALE_SECONDS = STALE_DAYS * 24 * 3600
WATCHED_EVENTS = frozenset({"schedule", "workflow_dispatch", "dynamic"})
FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
MANUAL = "workflow_dispatch"
NON_DECISIVE_CONCLUSIONS = frozenset({"cancelled", "skipped"})
DEPENDABOT_SUFFIX = re.compile(r"\s+-\s+Update\s+#\d+$")
ISO_MINUTE_LEN = 16
HEAD = "From the clock, about failing workflows on the default branch:"
FOOT = (
    "Note: scheduled, manual, and dynamic workflows may be skipped on pull requests; "
    "verify a repair by running the workflow on the branch, unless that would publish something."
)


@dataclass(frozen=True)
class FailingWorkflow:
    key: str
    name: str
    path: str
    event: str
    branch: str
    run_id: int
    run_url: str
    head_sha: str
    since: str
    last_failed_at: str
    recipient: str
    told: bool = False

    @property
    def mark(self) -> str:
        return f"{self.key}@{self.since}"


@dataclass(frozen=True)
class RepoState:
    checked_at: int = 0
    branch: str | None = None
    withheld: bool = False
    failing: Mapping[str, FailingWorkflow] = field(default_factory=dict)


@dataclass(frozen=True)
class Ledger:
    repos: Mapping[str, RepoState] = field(default_factory=dict)
    pending: tuple[Notice, ...] = ()


def parse_timestamp(value: str) -> float:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return parsed.timestamp()


def display_name(run: WorkflowRun) -> str:
    if run.event != "dynamic":
        return run.name
    stripped = DEPENDABOT_SUFFIX.sub("", run.name).strip()
    return stripped or run.name


def workflow_key(run: WorkflowRun) -> str:
    if run.event == "dynamic":
        return f"{run.workflow_id}:{display_name(run)}"
    return str(run.workflow_id)


def is_ignored(repo: Repo, name: str, path: str) -> bool:
    return name in repo.ignored_workflows or (bool(path) and path in repo.ignored_workflows)


def recipient_for(repo: Repo, key: str, existing: Sequence[str] = ()) -> str:
    if repo.lead is not None:
        return repo.lead
    return owner_for(repo, key, existing)


def _expired(timestamp: str, now: int) -> bool:
    return now - parse_timestamp(timestamp) > STALE_SECONDS


def _streak_start(wf_runs: Sequence[WorkflowRun], decisive: WorkflowRun) -> str:
    earliest = decisive
    decisive_index = wf_runs.index(decisive)
    for older in wf_runs[decisive_index + 1 :]:
        if older.conclusion in FAILURE_CONCLUSIONS:
            earliest = older
        elif older.conclusion not in NON_DECISIVE_CONCLUSIONS:
            break
    return earliest.created_at


def _evaluate_workflow(  # noqa: PLR0913
    repo: Repo,
    branch: str,
    key: str,
    wf_runs: Sequence[WorkflowRun],
    *,
    prev: FailingWorkflow | None,
    now: int,
    assigned: Sequence[str],
) -> FailingWorkflow | None:
    name = display_name(wf_runs[0])
    path = wf_runs[0].path
    if is_ignored(repo, name, path):
        return None
    decisive = next(
        (r for r in wf_runs if r.conclusion not in NON_DECISIVE_CONCLUSIONS),
        None,
    )
    if decisive is None:
        if prev is not None and not _expired(prev.last_failed_at, now):
            return replace(prev, recipient=recipient_for(repo, key, (prev.recipient, *assigned)))
        return None
    if decisive.conclusion not in FAILURE_CONCLUSIONS or _expired(decisive.created_at, now):
        return None
    visible_since = _streak_start(wf_runs, decisive)
    recovered_between = prev is not None and any(
        r.conclusion not in (FAILURE_CONCLUSIONS | NON_DECISIVE_CONCLUSIONS)
        and (
            r.id == prev.run_id
            or (parse_timestamp(r.created_at), r.id)
            > (parse_timestamp(prev.last_failed_at), prev.run_id)
        )
        for r in wf_runs
    )
    if prev is not None and not recovered_between:
        since = min(prev.since, visible_since, key=parse_timestamp)
        told = prev.told
        prior_recipients: tuple[str, ...] = (prev.recipient, *assigned)
    else:
        since = visible_since
        told = False
        prior_recipients = tuple(assigned)
    return FailingWorkflow(
        key=key,
        name=name,
        path=path,
        event=decisive.event,
        branch=branch,
        run_id=decisive.id,
        run_url=decisive.html_url,
        head_sha=decisive.head_sha,
        since=since,
        last_failed_at=decisive.created_at,
        recipient=recipient_for(repo, key, prior_recipients),
        told=told,
    )


def failed_manual_runs(
    repo: Repo, branch: str, runs: Sequence[WorkflowRun], now: int
) -> list[WorkflowRun]:
    """The run that began each workflow's present streak of failed manual runs."""
    streaks: dict[int, list[WorkflowRun]] = {}
    for run in sorted(runs, key=lambda r: (parse_timestamp(r.created_at), r.id)):
        if (
            run.event == MANUAL
            and run.head_branch == branch
            and run.status == "completed"
            and run.conclusion is not None
            and run.conclusion not in NON_DECISIVE_CONCLUSIONS
        ):
            streak = streaks.setdefault(run.workflow_id, [])
            if run.conclusion in FAILURE_CONCLUSIONS:
                streak.append(run)
            else:
                streak.clear()
    return [
        streak[0]
        for streak in streaks.values()
        if streak
        and not _expired(streak[-1].created_at, now)
        and not is_ignored(repo, display_name(streak[-1]), streak[-1].path)
    ]


def _superseded(event: str, failed_at: str, passed_at: str | None) -> bool:
    return (
        event == MANUAL
        and passed_at is not None
        and parse_timestamp(failed_at) < parse_timestamp(passed_at)
    )


def skipped_events(events: Sequence[str] | frozenset[str]) -> frozenset[str]:
    skipped = set(events)
    if skipped & {"schedule", "workflow_dispatch"}:
        skipped.update(("schedule", "workflow_dispatch"))
    return frozenset(skipped)


def evaluate_repo(  # noqa: PLR0913
    repo: Repo,
    branch: str,
    runs: Sequence[WorkflowRun],
    previous: RepoState | None,
    now: int,
    *,
    assigned: Mapping[tuple[str, str], Sequence[str]] = {},
    failed_events: Sequence[str] = (),
    tag_passes: Sequence[WorkflowRun] = (),
) -> RepoState:
    skipped = skipped_events(failed_events)
    relevant = [
        run
        for run in runs
        if run.head_branch == branch
        and run.event in WATCHED_EVENTS
        and run.event not in skipped
        and run.status == "completed"
        and run.conclusion is not None
    ]
    grouped: dict[str, list[WorkflowRun]] = {}
    for run in relevant:
        grouped.setdefault(workflow_key(run), []).append(run)
    passed_at = {str(run.workflow_id): run.created_at for run in tag_passes}
    for key, wf_runs in grouped.items():
        grouped[key] = sorted(
            (
                run
                for run in wf_runs
                if run.conclusion not in FAILURE_CONCLUSIONS
                or not _superseded(run.event, run.created_at, passed_at.get(key))
            ),
            key=lambda r: (parse_timestamp(r.created_at), r.id),
            reverse=True,
        )

    prev_failing = {
        key: wf
        for key, wf in (previous.failing if previous and previous.branch == branch else {}).items()
        if not _superseded(wf.event, wf.last_failed_at, passed_at.get(key))
    }
    next_failing: dict[str, FailingWorkflow] = {}

    for key, wf_runs in grouped.items():
        if not wf_runs:
            continue
        found = _evaluate_workflow(
            repo,
            branch,
            key,
            wf_runs,
            prev=prev_failing.get(key),
            now=now,
            assigned=assigned.get((repo.slug, key), ()),
        )
        if found is not None:
            next_failing[key] = found

    for key, prev in prev_failing.items():
        if key in grouped or is_ignored(repo, prev.name, prev.path):
            continue
        if prev.event not in skipped and _expired(prev.last_failed_at, now):
            continue
        recipient = recipient_for(repo, key, (prev.recipient, *assigned.get((repo.slug, key), ())))
        next_failing[key] = replace(prev, recipient=recipient)

    return RepoState(checked_at=now, branch=branch, withheld=False, failing=next_failing)


def mark_withheld(previous: RepoState | None, branch: str, now: int) -> tuple[RepoState, bool]:
    newly_withheld = previous is None or not previous.withheld
    kept = previous.failing if previous and previous.branch == branch else {}
    return RepoState(checked_at=now, branch=branch, withheld=True, failing=kept), newly_withheld


def mark_checked(previous: RepoState | None, branch: str, now: int) -> RepoState:
    kept = previous.failing if previous and previous.branch == branch else {}
    withheld = previous.withheld if previous else False
    return RepoState(checked_at=now, branch=branch, withheld=withheld, failing=kept)


def due_repos(
    ledger: Ledger,
    repos: Sequence[Repo],
    branches: Mapping[str, str | None],
    now: int,
) -> list[tuple[Repo, str]]:
    candidates: list[tuple[int, int, Repo, str]] = []
    for index, repo in enumerate(repos):
        state = ledger.repos.get(repo.slug)
        raw_branch = branches.get(repo.slug) or (state.branch if state else None)
        branch = branch_name(raw_branch)
        if not branch:
            continue
        checked_at = state.checked_at if state else 0
        branch_changed = state is not None and state.branch is not None and state.branch != branch
        if state is None or branch_changed or now - checked_at >= REFRESH:
            candidates.append((0 if branch_changed else checked_at, index, repo, branch))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [(repo, branch) for _, _, repo, branch in candidates]


def pending_assignments(pending: Sequence[Notice]) -> dict[tuple[str, str], list[str]]:
    result: dict[tuple[str, str], list[str]] = {}
    for notice in pending:
        if notice.kind != KIND or not notice.to:
            continue
        key = notice.mark.rsplit("@", 1)[0] if "@" in notice.mark else notice.mark
        result.setdefault((notice.repo, key), []).append(notice.to)
    return result


def prune_ledger(
    ledger: Ledger,
    repos: Sequence[Repo],
    now: int,
    *,
    branches: Mapping[str, str | None] = {},
    unread_events: Mapping[str, frozenset[str]] = {},
) -> Ledger:
    watched = {repo.slug: repo for repo in repos}
    kept_repos: dict[str, RepoState] = {}
    for repo_slug, state in ledger.repos.items():
        repo = watched.get(repo_slug)
        if repo is None:
            continue
        live_branch = branch_name(branches.get(repo_slug))
        if live_branch is not None and state.branch is not None and state.branch != live_branch:
            kept_repos[repo_slug] = RepoState(
                checked_at=0, branch=live_branch, withheld=state.withheld, failing={}
            )
            continue
        skipped = skipped_events(unread_events.get(repo_slug, frozenset()))
        failing = {
            key: replace(
                wf,
                recipient=recipient_for(repo, key, (wf.recipient,)),
            )
            for key, wf in state.failing.items()
            if not is_ignored(repo, wf.name, wf.path)
            and (wf.event in skipped or not _expired(wf.last_failed_at, now))
        }
        kept_repos[repo_slug] = replace(state, failing=failing)
    return replace(ledger, repos=kept_repos)


def advance(
    ledger: Ledger,
    repos: Sequence[Repo],
    now: int,
    *,
    branches: Mapping[str, str | None] = {},
    unread_events: Mapping[str, frozenset[str]] = {},
) -> tuple[Ledger, tuple[Notice, ...]]:
    pruned = prune_ledger(ledger, repos, now, branches=branches, unread_events=unread_events)
    held_triggers = {n.trigger_id for n in pruned.pending if n.message}
    valid: dict[tuple[str, str], Notice] = {}
    due: list[Notice] = []
    for repo in repos:
        state = pruned.repos.get(repo.slug)
        if state is None:
            continue
        for wf in state.failing.values():
            if wf.told:
                continue
            notice = Notice(wf.recipient, KIND, repo.slug, None, wf.mark)
            if notice.trigger_id in held_triggers:
                continue
            valid[(notice.trigger_id, wf.recipient)] = notice
            due.append(notice)
    kept_pending = tuple(
        n for n in pruned.pending if n.message or (n.trigger_id, n.to or "") in valid
    )
    pending = queued(kept_pending, due)
    ready = tuple(n for n in pending if not n.message and (n.trigger_id, n.to or "") in valid)
    return replace(pruned, pending=pending), ready


def settled(ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> Ledger:
    if not finished:
        return replace(ledger, pending=pending)
    done_marks = {(n.repo, n.mark) for n in finished if n.kind == KIND}
    repos: dict[str, RepoState] = {}
    for repo_slug, state in ledger.repos.items():
        failing = {
            key: replace(wf, told=True) if (repo_slug, wf.mark) in done_marks else wf
            for key, wf in state.failing.items()
        }
        repos[repo_slug] = replace(state, failing=failing)
    return Ledger(repos=repos, pending=pending)


def find_workflow(ledger: Ledger, notice: Notice) -> FailingWorkflow | None:
    state = ledger.repos.get(notice.repo)
    if state is None:
        return None
    return next((wf for wf in state.failing.values() if wf.mark == notice.mark), None)


def _format_since(value: str) -> str:
    if value.endswith("Z") and "T" in value and len(value) >= ISO_MINUTE_LEN:
        return f"{value[:10]} {value[11:16]} UTC"
    return value


def body(ledger: Ledger, notices: Sequence[Notice], waiting: int = 0) -> str:
    items: list[str] = []
    for notice in notices:
        wf = find_workflow(ledger, notice)
        if wf is None:
            items.append(f"- {notice.repo}: {notice.mark}")
            continue
        since = _format_since(wf.since)
        items.append(
            f"- {notice.repo} ({wf.branch}): {wf.name} ({wf.event}) "
            f"— failing since {since} — {wf.run_url}"
        )
    rest = [MORE.format(count=waiting)] if waiting > 0 else []
    return "\n".join([HEAD, *items, *rest, FOOT])


def describe(repo: str, wf: FailingWorkflow) -> dict[str, object]:
    notice = Notice(wf.recipient, KIND, repo, None, wf.mark)
    return {
        "event": "poll",
        "status": "preview",
        "kind": KIND,
        "repo": repo,
        "workflow": wf.name,
        "workflow_event": wf.event,
        "since": wf.since,
        "url": wf.run_url,
        "to": [wf.recipient],
        "trigger": notice.trigger_id,
    }


def withheld_line(repo: str) -> dict[str, object]:
    return {"event": "poll", "status": "workflows-withheld", "repo": repo}


def _has_control(text: str) -> bool:
    return bool(re.search(r"[\x00-\x1f\x7f]", text))


def _decode_workflow(repo_slug: str, value: object) -> FailingWorkflow:
    if not isinstance(value, dict):
        raise TypeError("invalid failing workflow")
    wf = FailingWorkflow(**value)
    if (
        not isinstance(wf.key, str)
        or not wf.key
        or _has_control(wf.key)
        or not isinstance(wf.name, str)
        or not wf.name
        or _has_control(wf.name)
        or not isinstance(wf.path, str)
        or _has_control(wf.path)
        or wf.event not in WATCHED_EVENTS
        or branch_name(wf.branch) is None
        or type(wf.run_id) is not int
        or wf.run_id <= 0
        or not isinstance(wf.run_url, str)
        or not re.fullmatch(
            rf"https://github\.com/{re.escape(repo_slug)}/actions/runs/{wf.run_id}(?:/attempts/\d+)?",
            wf.run_url,
            re.IGNORECASE,
        )
        or not isinstance(wf.head_sha, str)
        or not isinstance(wf.recipient, str)
        or not valid_name(wf.recipient)
        or type(wf.told) is not bool
    ):
        raise ValueError("invalid failing workflow")
    parse_timestamp(wf.since)
    parse_timestamp(wf.last_failed_at)
    return wf


def _decode_repo_state(repo_slug: str, value: object) -> RepoState:
    slug(repo_slug)
    if not isinstance(value, dict):
        raise TypeError("invalid repo state")
    checked_at = value.get("checked_at")
    branch = value.get("branch")
    withheld = value.get("withheld")
    raw_failing = value.get("failing")
    if (
        type(checked_at) is not int
        or checked_at < 0
        or (branch is not None and branch_name(branch) is None)
        or type(withheld) is not bool
        or not isinstance(raw_failing, dict)
    ):
        raise ValueError("invalid repo state")
    failing: dict[str, FailingWorkflow] = {}
    for key, item in raw_failing.items():
        if not isinstance(key, str) or not key:
            raise ValueError("invalid workflow key")
        wf = _decode_workflow(repo_slug, item)
        if wf.key != key:
            raise ValueError("mismatched workflow key")
        failing[key] = wf
    return RepoState(checked_at=checked_at, branch=branch, withheld=withheld, failing=failing)


def load(path: Path) -> Ledger:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Ledger()
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != VERSION:
            raise ValueError
        raw_repos = data.get("repos")
        raw_pending = data.get("pending")
        if not isinstance(raw_repos, dict) or not isinstance(raw_pending, list):
            raise TypeError
        repos = {
            repo_slug: _decode_repo_state(repo_slug, state)
            for repo_slug, state in raw_repos.items()
        }
        pending = tuple(pending_notice(n) for n in raw_pending)
        if any(
            not slug(n.repo)
            or n.kind != KIND
            or not n.to
            or not valid_name(n.to)
            or n.number is not None
            or not (0 <= n.tries < TRIES)
            or (n.message is not None and not n.message)
            for n in pending
        ):
            raise ValueError
        return Ledger(repos=repos, pending=pending)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(f"{path}: unreadable workflow poll state") from None


def save(path: Path, ledger: Ledger) -> None:
    encoded = {
        "version": VERSION,
        "repos": {
            repo_slug: {
                "checked_at": state.checked_at,
                "branch": state.branch,
                "withheld": state.withheld,
                "failing": {key: asdict(wf) for key, wf in sorted(state.failing.items())},
            }
            for repo_slug, state in sorted(ledger.repos.items())
        },
        "pending": [asdict(notice) for notice in ledger.pending],
    }
    replace_file(path, json.dumps(encoded, sort_keys=True) + "\n")
