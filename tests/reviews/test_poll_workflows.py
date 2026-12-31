import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from email.message import Message
from pathlib import Path

import pytest

from reviews.test_poll_send import World
from slimemold import cli
from slimemold.commands import poll as _cmd_poll
from slimemold.commands import poll_rounds as _cmd_poll_rounds
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.reviews import github, poll, poll_workflows
from slimemold.reviews.github import (
    ActionsWithheld,
    RateLimited,
    Unreachable,
    WorkflowRun,
    WorkflowRuns,
)
from slimemold.reviews.poll import Repo
from slimemold.scheduler.clock_io import ServiceError

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
HEAD = "a" * 40


def make_run(  # noqa: PLR0913
    run_id: int = 100,
    *,
    slug: str = "owner/app",
    workflow_id: int = 10,
    name: str = "Nightly",
    path: str = ".github/workflows/nightly.yml",
    event: str = "schedule",
    status: str = "completed",
    conclusion: str | None = "failure",
    head_branch: str | None = "main",
    head_sha: str = HEAD,
    created_at: str = "2027-01-14T08:00:00Z",
) -> WorkflowRun:
    return WorkflowRun(
        id=run_id,
        workflow_id=workflow_id,
        name=name,
        path=path,
        event=event,
        status=status,
        conclusion=conclusion,
        head_branch=head_branch,
        head_sha=head_sha,
        html_url=f"https://github.com/{slug}/actions/runs/{run_id}",
        created_at=created_at,
    )


def make_repo(
    slug: str = "owner/app",
    *,
    lead: str | None = "lead",
    owners: tuple[str, ...] = (),
    ignored_workflows: tuple[str, ...] = (),
) -> Repo:
    return Repo(
        slug=slug,
        lead=lead,
        owners=owners,
        review="author",
        merged=(),
        ignored_workflows=ignored_workflows,
    )


class WorkflowWorld(World):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.now = NOW
        self.runs_by_repo: dict[str, tuple[WorkflowRun, ...]] = {}
        self.errors_by_repo: dict[str, Exception] = {}
        self.read_calls: list[tuple[str, str]] = []
        self.branches: dict[str, str] = {"o/n": "main"}
        patch.setattr(time, "time", lambda: self.now)
        patch.setattr(
            _cmd_poll,
            "fetch",
            lambda slug, token, **kw: replace(
                self.fetch(slug, token, **kw), branch=self.branches.get(slug, "main")
            ),
        )
        patch.setattr(_cmd_poll, "fetch_workflow_runs", self.fetch_runs)

    def fetch_runs(self, slug: str, branch: str, token: str) -> WorkflowRuns:
        self.read_calls.append((slug, branch))
        if slug in self.errors_by_repo:
            raise self.errors_by_repo[slug]
        return WorkflowRuns(self.runs_by_repo.get(slug, ()))

    def preview(self) -> int:
        return cli.main(["poll", "--config", str(self.config), "--state-dir", str(self.state)])

    def ledger(self) -> poll_workflows.Ledger:
        return poll_workflows.load(self.state / poll_workflows.NAME)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkflowWorld:
    return WorkflowWorld(tmp_path, monkeypatch)


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "dynamic"])
@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
def test_watched_events_and_failure_conclusions(event: str, conclusion: str) -> None:
    repo = make_repo()
    run = make_run(101, event=event, conclusion=conclusion)
    state = poll_workflows.evaluate_repo(repo, "main", [run], None, NOW)
    assert len(state.failing) == 1
    wf = next(iter(state.failing.values()))
    assert (wf.event, wf.run_id, wf.recipient, wf.told) == (event, 101, "lead", False)


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_push_and_pr_events_are_ignored(event: str) -> None:
    repo = make_repo()
    run = make_run(101, event=event, conclusion="failure")
    state = poll_workflows.evaluate_repo(repo, "main", [run], None, NOW)
    assert state.failing == {}


def test_failure_stays_failing_after_newer_push_run() -> None:
    repo = make_repo()
    runs = [
        make_run(
            200,
            workflow_id=10,
            name="CI",
            event="push",
            conclusion="success",
            created_at="2027-01-15T06:00:00Z",
        ),
        make_run(
            100,
            workflow_id=10,
            name="CI",
            event="schedule",
            conclusion="failure",
            created_at="2027-01-14T11:00:00Z",
        ),
    ]
    state = poll_workflows.evaluate_repo(repo, "main", runs, None, NOW)
    assert list(state.failing) == ["10"]
    wf = state.failing["10"]
    assert wf.run_id == 100
    assert wf.since == "2027-01-14T11:00:00Z"


def test_success_ends_streak_and_later_failure_notifies_again() -> None:
    repo = make_repo()
    first = make_run(100, created_at="2027-01-10T08:00:00Z", conclusion="failure")
    s1 = poll_workflows.evaluate_repo(repo, "main", [first], None, NOW)
    s1 = replace(s1, failing={"10": replace(s1.failing["10"], told=True)})

    # Still failing: told remains True, since preserved
    second = make_run(101, created_at="2027-01-11T08:00:00Z", conclusion="failure")
    s2 = poll_workflows.evaluate_repo(repo, "main", [second, first], s1, NOW)
    assert s2.failing["10"].told is True
    assert s2.failing["10"].since == "2027-01-10T08:00:00Z"
    assert s2.failing["10"].run_id == 101

    # Success clears the streak
    ok = make_run(102, created_at="2027-01-12T08:00:00Z", conclusion="success")
    s3 = poll_workflows.evaluate_repo(repo, "main", [ok, second, first], s2, NOW)
    assert s3.failing == {}

    # Failure again starts a fresh streak with told=False
    third = make_run(103, created_at="2027-01-13T08:00:00Z", conclusion="failure")
    s4 = poll_workflows.evaluate_repo(repo, "main", [third, ok, second], s3, NOW)
    assert s4.failing["10"].told is False
    assert s4.failing["10"].since == "2027-01-13T08:00:00Z"
    assert s4.failing["10"].run_id == 103


def test_success_and_new_failure_between_polls_starts_new_streak() -> None:
    repo = make_repo()
    first = make_run(100, created_at="2027-01-10T08:00:00Z", conclusion="failure")
    s1 = poll_workflows.evaluate_repo(repo, "main", [first], None, NOW)
    s1 = replace(s1, failing={"10": replace(s1.failing["10"], told=True)})

    ok = make_run(101, created_at="2027-01-11T08:00:00Z", conclusion="success")
    again = make_run(102, created_at="2027-01-12T08:00:00Z", conclusion="failure")
    s2 = poll_workflows.evaluate_repo(repo, "main", [again, ok, first], s1, NOW)
    assert s2.failing["10"].told is False
    assert s2.failing["10"].since == "2027-01-12T08:00:00Z"


def test_dependabot_names_grouped_while_ecosystems_and_targeted_runs_stay_distinct() -> None:
    repo = make_repo()
    runs = [
        make_run(
            304,
            workflow_id=999,
            name="uv in /. for ruff - Update #1806399999",
            path="dynamic/dependabot/dependabot-updates",
            event="dynamic",
            conclusion="success",
            created_at="2027-01-14T08:00:00Z",
        ),
        make_run(
            303,
            workflow_id=999,
            name="uv in /. - Update #1806389988",
            path="dynamic/dependabot/dependabot-updates",
            event="dynamic",
            conclusion="failure",
            created_at="2027-01-14T07:22:00Z",
        ),
        make_run(
            302,
            workflow_id=999,
            name="github_actions in /. - Update #1806386996",
            path="dynamic/dependabot/dependabot-updates",
            event="dynamic",
            conclusion="success",
            created_at="2027-01-14T07:21:00Z",
        ),
        make_run(
            301,
            workflow_id=999,
            name="uv in /. - Update #1787702305",
            path="dynamic/dependabot/dependabot-updates",
            event="dynamic",
            conclusion="failure",
            created_at="2027-01-07T07:22:00Z",
        ),
    ]
    state = poll_workflows.evaluate_repo(repo, "main", runs, None, NOW)
    assert list(state.failing) == ["999:uv in /."]
    wf = state.failing["999:uv in /."]
    assert wf.name == "uv in /."
    assert wf.run_id == 303
    assert wf.since == "2027-01-07T07:22:00Z"


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped"])
def test_cancelled_and_skipped_neither_fail_nor_clear_streak(conclusion: str) -> None:
    repo = make_repo()
    # Alone: not a failure
    alone = make_run(100, conclusion=conclusion, created_at="2027-01-14T08:00:00Z")
    assert poll_workflows.evaluate_repo(repo, "main", [alone], None, NOW).failing == {}

    # After a failure: streak continues without re-notifying
    fail = make_run(100, conclusion="failure", created_at="2027-01-12T08:00:00Z")
    s1 = poll_workflows.evaluate_repo(repo, "main", [fail], None, NOW)
    s1 = replace(s1, failing={"10": replace(s1.failing["10"], told=True)})

    mid = make_run(101, conclusion=conclusion, created_at="2027-01-14T08:00:00Z")
    s2 = poll_workflows.evaluate_repo(repo, "main", [mid, fail], s1, NOW)
    assert s2.failing["10"].told is True
    assert s2.failing["10"].since == "2027-01-12T08:00:00Z"

    # Even if old failure scrolled off the page, only cancelled/skipped seen keeps streak
    s3 = poll_workflows.evaluate_repo(repo, "main", [mid], s2, NOW)
    assert s3.failing["10"].told is True
    assert s3.failing["10"].since == "2027-01-12T08:00:00Z"


def test_stale_failure_expires_after_40_days() -> None:
    repo = make_repo()
    monthly = make_run(99, created_at="2026-12-11T08:00:00Z", conclusion="failure")
    assert "10" in poll_workflows.evaluate_repo(repo, "main", [monthly], None, NOW).failing

    old = make_run(100, created_at="2026-12-01T08:00:00Z", conclusion="failure")
    state = poll_workflows.evaluate_repo(repo, "main", [old], None, NOW)
    assert state.failing == {}


def test_ignored_workflows_config_and_filtering() -> None:
    settings = poll.parse_settings(
        {
            "dev": "dev",
            "maintainer": "owner",
            "alerts_room": "room",
            "repo": {
                "owner/app": {
                    "lead": "lead",
                    "review": "author",
                    "ignored_workflows": ["Nightly", ".github/workflows/extra.yml"],
                }
            },
        }
    )
    repo = settings.repos[0]
    runs = [
        make_run(100, workflow_id=10, name="Nightly", path=".github/workflows/nightly.yml"),
        make_run(101, workflow_id=11, name="Extra", path=".github/workflows/extra.yml"),
        make_run(102, workflow_id=12, name="Keep", path=".github/workflows/keep.yml"),
    ]
    state = poll_workflows.evaluate_repo(repo, "main", runs, None, NOW)
    assert list(state.failing) == ["12"]

    with pytest.raises(ValueError, match="ignored_workflows"):
        poll.parse_settings(
            {
                "dev": "dev",
                "maintainer": "owner",
                "alerts_room": "room",
                "repo": {
                    "owner/app": {
                        "lead": "lead",
                        "review": "author",
                        "ignored_workflows": ["Nightly", "Nightly"],
                    }
                },
            }
        )


def test_first_look_notifies_once_per_lead_in_one_message(
    world: WorkflowWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        '[repo."o/one"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/two"]\nlead = "lead"\nreview = "author"\n'
    )
    world.branches = {"o/one": "main", "o/two": "main"}
    world.runs_by_repo = {
        "o/one": (
            make_run(
                501,
                slug="o/one",
                workflow_id=1,
                name="CI",
                event="schedule",
                created_at="2027-01-14T11:00:00Z",
            ),
        ),
        "o/two": (
            make_run(
                502,
                slug="o/two",
                workflow_id=2,
                name="uv in /. - Update #99",
                path="dynamic/dependabot/dependabot-updates",
                event="dynamic",
                created_at="2027-01-13T07:00:00Z",
            ),
        ),
    }

    # Preview prints both failures without sending
    assert world.preview() == 0
    out_lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    wf_lines = [line for line in out_lines if line.get("kind") == "workflow-red"]
    assert len(wf_lines) == 2
    assert {(line["repo"], line["workflow"]) for line in wf_lines} == {
        ("o/one", "CI"),
        ("o/two", "uv in /."),
    }
    assert world.dms == []

    # First apply notifies lead ONCE in ONE grouped message
    assert world.run() == 0
    assert len(world.dms) == 1
    recipient, body = world.dms[0]
    assert recipient == "lead"
    assert "o/one (main): CI (schedule)" in body
    assert "https://github.com/o/one/actions/runs/501" in body
    assert "o/two (main): uv in /. (dynamic)" in body
    assert "https://github.com/o/two/actions/runs/502" in body
    assert "may be skipped on pull requests" in body
    assert "running the workflow on the branch" in body

    # Second apply within REFRESH does not re-read or re-notify
    calls_after_first = len(world.read_calls)
    assert world.run() == 0
    assert len(world.read_calls) == calls_after_first
    assert len(world.dms) == 1

    # After REFRESH, re-reads but does not re-notify while still failing
    world.now += poll_workflows.REFRESH + 1
    assert world.run() == 0
    assert len(world.read_calls) == calls_after_first + 2
    assert len(world.dms) == 1

    # Preview after apply does not re-show already-told failures
    capsys.readouterr()
    assert world.preview() == 0
    after_preview = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert not [line for line in after_preview if line.get("kind") == "workflow-red"]


def test_refused_read_reports_once_without_breaking_poll(
    world: WorkflowWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.errors_by_repo["o/n"] = ActionsWithheld("GitHub refused workflow runs with HTTP 403")

    # First apply fails once with workflows-withheld
    assert world.run() == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(
        line.get("status") == "workflows-withheld" and line.get("repo") == "o/n" for line in lines
    )
    assert world.ledger().repos["o/n"].withheld is True

    # After REFRESH, still withheld: logs line, does NOT fail the poll again
    world.now += poll_workflows.REFRESH + 1
    assert world.run() == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(line.get("status") == "workflows-withheld" for line in lines)


def test_deadline_skips_remaining_repos_and_resumes_next_round(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        '[repo."o/one"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/two"]\nlead = "lead"\nreview = "author"\n'
    )
    world.branches = {"o/one": "main", "o/two": "main"}
    world.runs_by_repo = {
        "o/one": (make_run(601, slug="o/one", name="CI"),),
        "o/two": (make_run(602, slug="o/two", name="CI"),),
    }

    real_monotonic = time.monotonic

    # Expire right after reading the first repo's workflows
    expired_flag = False
    original_fetch_runs = world.fetch_runs

    def slow_fetch(slug: str, branch: str, token: str) -> WorkflowRuns:
        nonlocal expired_flag
        result = original_fetch_runs(slug, branch, token)
        expired_flag = True
        return result

    monkeypatch.setattr(_cmd_poll, "fetch_workflow_runs", slow_fetch)
    base = real_monotonic()
    used = poll_workflows.READ_SECONDS
    monkeypatch.setattr(time, "monotonic", lambda: base + (used if expired_flag else 0.0))

    assert world.run() == 0
    assert [slug for slug, _ in world.read_calls] == ["o/one"]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(
        line.get("status") == "workflows-skipped" and line.get("repo") == "o/two" for line in lines
    )

    # Next round picks up o/two
    expired_flag = False
    monkeypatch.setattr(_cmd_poll, "fetch_workflow_runs", original_fetch_runs)
    assert world.run() == 0
    assert [slug for slug, _ in world.read_calls] == ["o/one", "o/two"]


def test_github_fetch_workflow_runs_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = json.dumps(
        {
            "workflow_runs": [
                {
                    "id": 52099224382,
                    "workflow_id": 355768031,
                    "name": "CI",
                    "path": ".github/workflows/ci.yml",
                    "event": "schedule",
                    "status": "completed",
                    "conclusion": "failure",
                    "head_branch": "main",
                    "head_sha": HEAD,
                    "html_url": "https://github.com/owner/app/actions/runs/52099224382",
                    "created_at": "2026-12-27T11:06:45Z",
                }
            ]
        }
    ).encode()
    seen_urls: list[str] = []

    def fake_get(url: str, token: str) -> bytes:
        seen_urls.append(url)
        return payload if "event=schedule" in url else b'{"workflow_runs": []}'

    result = github.fetch_workflow_runs("owner/app", "main", "tok", get=fake_get)
    assert len(result.runs) == 1
    assert result.runs[0].id == 52099224382
    assert result.failed_events == ()
    assert len(seen_urls) == 3
    assert all("branch=main" in url and "per_page=100" in url for url in seen_urls)
    assert [url.split("event=")[1].split("&")[0] for url in seen_urls] == [
        "schedule",
        "workflow_dispatch",
        "dynamic",
    ]

    # Partial event failure keeps what the other two events say
    def partial_get(url: str, token: str) -> bytes:
        if "event=dynamic" in url:
            raise Unreachable("timeout")
        return payload if "event=schedule" in url else b'{"workflow_runs": []}'

    partial = github.fetch_workflow_runs("owner/app", "main", "tok", get=partial_get)
    assert len(partial.runs) == 1
    assert partial.failed_events == ("dynamic",)

    with pytest.raises(Unreachable):
        github.fetch_workflow_runs("owner/app", "main", "tok", get=lambda u, t: b"not-json")

    with pytest.raises(ValueError, match="unexpected answer"):
        github.fetch_workflow_runs("owner/app", "main", "tok", get=lambda u, t: b"{}")

    def raise_403(*args: object, **kwargs: object) -> object:
        raise urllib.error.HTTPError(
            "https://api.github.com/x", 403, "Forbidden", Message(), io.BytesIO(b"")
        )

    monkeypatch.setattr(urllib.request, "urlopen", raise_403)
    with pytest.raises(ActionsWithheld):
        github.get_rest("https://api.github.com/repos/owner/app/actions/runs", "tok")

    # HTTP 429 and HTTP 403 with X-RateLimit-Remaining: 0 or Retry-After are RateLimited
    for code, header_name, header_val in (
        (429, None, None),
        (403, "X-RateLimit-Remaining", "0"),
        (403, "Retry-After", "60"),
    ):
        headers = Message()
        if header_name is not None and header_val is not None:
            headers[header_name] = header_val

        def raise_limited(
            *args: object, _c: int = code, _h: Message = headers, **kwargs: object
        ) -> object:
            raise urllib.error.HTTPError(
                "https://api.github.com/x", _c, "Limited", _h, io.BytesIO(b"")
            )

        monkeypatch.setattr(urllib.request, "urlopen", raise_limited)
        with pytest.raises(RateLimited):
            github.get_rest("https://api.github.com/repos/owner/app/actions/runs", "tok")


def test_ledger_persistence_and_corruption(tmp_path: Path) -> None:
    path = tmp_path / poll_workflows.NAME
    repo = make_repo(slug="owner/app", lead=None, owners=("alder", "birch"))
    run = make_run(700, slug="owner/app", created_at="2027-01-14T08:00:00Z")
    state = poll_workflows.evaluate_repo(repo, "main", [run], None, NOW)
    ledger = poll_workflows.Ledger(repos={"owner/app": state})
    ledger, ready = poll_workflows.advance(ledger, [repo], NOW)
    assert len(ready) == 1
    poll_workflows.save(path, ledger)
    assert poll_workflows.load(path) == ledger

    path.write_text("{bad json", encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable workflow poll state"):
        poll_workflows.load(path)


def test_none_conclusion_and_branch_rename_and_sanitization() -> None:
    repo = make_repo()
    fail = make_run(
        100, head_branch="master", conclusion="failure", created_at="2027-01-12T08:00:00Z"
    )
    s1 = poll_workflows.evaluate_repo(repo, "master", [fail], None, NOW)
    assert "10" in s1.failing

    # Completed run with conclusion=None must not clear active streak
    empty_conclusion = make_run(
        101, head_branch="master", conclusion=None, created_at="2027-01-14T08:00:00Z"
    )
    s2 = poll_workflows.evaluate_repo(repo, "master", [empty_conclusion], s1, NOW)
    assert "10" in s2.failing

    # Default branch rename drops old-branch failures in evaluate_repo, mark_checked, mark_withheld
    s3 = poll_workflows.evaluate_repo(repo, "main", [], s2, NOW)
    assert s3.failing == {}
    assert poll_workflows.mark_checked(s2, "master", NOW).failing == s2.failing
    assert poll_workflows.mark_checked(s2, "main", NOW).failing == {}
    assert poll_workflows.mark_withheld(s2, "master", NOW)[0].failing == s2.failing
    assert poll_workflows.mark_withheld(s2, "main", NOW)[0].failing == {}

    # Unread event (including coupled workflow_dispatch/schedule) neither clears nor expires
    later = NOW + poll_workflows.STALE_SECONDS + 100
    kept = poll_workflows.evaluate_repo(
        repo, "master", [], s2, later, failed_events=("workflow_dispatch",)
    )
    assert "10" in kept.failing
    advanced, _ = poll_workflows.advance(
        poll_workflows.Ledger(repos={repo.slug: kept}),
        [repo],
        later,
        unread_events={repo.slug: frozenset({"workflow_dispatch"})},
    )
    assert "10" in advanced.repos[repo.slug].failing

    # Workflow name control chars sanitized; malformed html_url rejected
    payload = json.dumps(
        {
            "workflow_runs": [
                {
                    "id": 900,
                    "workflow_id": 10,
                    "name": "CI\nInjected\tLine",
                    "path": ".github/workflows/ci.yml",
                    "event": "schedule",
                    "status": "completed",
                    "conclusion": "failure",
                    "head_branch": "main",
                    "head_sha": HEAD,
                    "html_url": "https://github.com/owner/app/actions/runs/900",
                    "created_at": "2027-01-14T08:00:00Z",
                }
            ]
        }
    ).encode()
    (sanitized,) = github.fetch_workflow_runs(
        "owner/app",
        "main",
        "tok",
        get=lambda u, t: payload if "event=schedule" in u else b'{"workflow_runs": []}',
    ).runs
    assert sanitized.name == "CI Injected Line"

    bad_url = payload.replace(b"/runs/900", rb"/runs/900\nhttps://evil.example")
    with pytest.raises(ValueError, match="invalid workflow run url"):
        github.fetch_workflow_runs("owner/app", "main", "tok", get=lambda u, t: bad_url)


def test_many_push_runs_do_not_crowd_out_old_scheduled_failure() -> None:
    scheduled_fail = {
        "id": 9001,
        "workflow_id": 10,
        "name": "Weekly",
        "path": ".github/workflows/weekly.yml",
        "event": "schedule",
        "status": "completed",
        "conclusion": "failure",
        "head_branch": "main",
        "head_sha": HEAD,
        "html_url": "https://github.com/owner/app/actions/runs/9001",
        "created_at": "2027-01-08T08:00:00Z",
    }
    push_runs = [
        {
            "id": 10_000 + i,
            "workflow_id": 10,
            "name": "Weekly",
            "path": ".github/workflows/weekly.yml",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "head_branch": "main",
            "head_sha": HEAD,
            "html_url": f"https://github.com/owner/app/actions/runs/{10_000 + i}",
            "created_at": "2027-01-14T08:00:00Z",
        }
        for i in range(150)
    ]
    all_runs = [*push_runs, scheduled_fail]

    def fake_api(url: str, token: str) -> bytes:
        event = url.split("event=", maxsplit=1)[1].split("&", maxsplit=1)[0]
        matched = [r for r in all_runs if r["event"] == event][:100]
        return json.dumps({"workflow_runs": matched}).encode()

    result = github.fetch_workflow_runs("owner/app", "main", "tok", get=fake_api)
    state = poll_workflows.evaluate_repo(make_repo(), "main", result.runs, None, NOW)
    assert list(state.failing) == ["10"]
    assert state.failing["10"].run_id == 9001


def test_rate_limit_stops_reading_round_without_marking_withheld(
    world: WorkflowWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        '[repo."o/r1"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/r2"]\nlead = "lead"\nreview = "author"\n'
    )
    world.branches = {"o/r1": "main", "o/r2": "main"}
    world.errors_by_repo["o/r1"] = RateLimited("GitHub rate limited workflow runs with HTTP 403")
    assert world.run() == 0
    assert [slug for slug, _ in world.read_calls] == ["o/r1"]
    assert "o/r1" not in world.ledger().repos
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(
        line.get("status") == "workflows-unread" and line.get("repo") == "o/r1" for line in lines
    )


def test_partial_event_failure_preserves_other_events_and_skips_coupled_events(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dyn_fail = make_run(
        701,
        slug="o/n",
        workflow_id=99,
        name="uv in /. - Update #1",
        path="dynamic/dependabot/dependabot-updates",
        event="dynamic",
        conclusion="failure",
    )
    sched_fail = make_run(702, slug="o/n", workflow_id=10, name="CI", event="schedule")
    monkeypatch.setattr(
        _cmd_poll,
        "fetch_workflow_runs",
        lambda slug, branch, token: WorkflowRuns(
            (dyn_fail, sched_fail), failed_events=("workflow_dispatch",), errors=("timeout",)
        ),
    )
    assert world.run() == 0
    # dynamic failure is reported; schedule is skipped because workflow_dispatch failed
    assert len(world.dms) == 1
    assert "uv in /." in world.dms[0][1]
    assert "CI (schedule)" not in world.dms[0][1]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(
        line.get("status") == "workflows-unread" and line.get("events") == ["workflow_dispatch"]
        for line in lines
    )


def test_changed_lead_with_pending_receipt_does_not_double_send(world: WorkflowWorld) -> None:
    world.runs_by_repo["o/n"] = (make_run(slug="o/n"),)
    world.wake = "pending"
    world.handed = "bh_0123456789ab"
    assert world.run() == 0
    assert world.ledger().pending[0].message == "cb_0123456789ab"
    world.config.write_text(
        world.config.read_text().replace("lead = [", "birch = [").replace('"lead"', '"birch"')
    )
    world.receipts[0]["ping_state"] = "sent"
    world.wake = "sent"
    world.now += 360
    assert world.run() == 0
    assert world.asked == ["cb_0123456789ab"]
    assert [agent for agent, _ in world.dms] == ["lead"]


def test_undelivered_notice_dropped_after_default_branch_switch(world: WorkflowWorld) -> None:
    world.runs_by_repo["o/n"] = (make_run(slug="o/n"),)
    world.refuse = ServiceError("no connection")
    assert world.run() == 0
    assert len(world.ledger().pending) == 1
    # Also drops unsent notice without refreshing the repo (e.g. outside due slice)
    pruned, ready = poll_workflows.advance(
        world.ledger(), [make_repo("o/n")], world.now + 360, branches={"o/n": "next"}
    )
    assert pruned.pending == ()
    assert ready == ()
    assert pruned.repos["o/n"].branch == "next"
    assert pruned.repos["o/n"].failing == {}
    world.refuse = None
    world.now += 360
    world.branches["o/n"] = "next"
    world.runs_by_repo["o/n"] = ()
    assert world.run() == 0
    assert world.dms == []


def test_same_run_rerun_succeeds_then_newer_run_fails(world: WorkflowWorld) -> None:
    first = make_run(40, slug="o/n")
    world.runs_by_repo["o/n"] = (first,)
    assert world.run() == 0
    assert len(world.dms) == 1
    world.now += poll_workflows.REFRESH + 1
    world.runs_by_repo["o/n"] = (
        make_run(41, slug="o/n", created_at="2027-01-15T07:59:00Z"),
        replace(first, conclusion="success"),
    )
    assert world.run() == 0
    assert len(world.dms) == 2


def test_delivery_keeps_waiting_budget(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.runs_by_repo["o/n"] = (make_run(slug="o/n"),)
    world.refuse = ServiceError("no connection")
    assert world.run() == 0
    assert len(world.ledger().pending) == 1
    capsys.readouterr()
    world.refuse = None
    world.now += 360
    original = _cmd_poll.workflows_round
    clock = [time.monotonic()]

    def late(delivery: object, snapshots: object, sink: object, deadline: float) -> bool:
        clock[0] = deadline + _cmd_poll_rounds.POLL_SEND_SECONDS - 19
        return original(delivery, snapshots, sink, deadline)  # type: ignore[arg-type]

    monkeypatch.setattr(_cmd_poll, "workflows_round", late)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    world.on_dm = lambda: clock.__setitem__(0, clock[0] + 8)
    assert world.run() == 0
    assert "waiting-skipped" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("elapsed", "read"),
    [(36, True), (_cmd_poll_rounds.POLL_SECONDS + 5, True), (80, False)],
)
def test_reads_have_their_own_time_after_a_long_survey(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch, elapsed: int, read: bool
) -> None:
    world.runs_by_repo["o/n"] = (make_run(slug="o/n"),)
    original = _cmd_poll.workflows_round
    clock = [time.monotonic()]

    def late(delivery: object, snapshots: object, sink: object, deadline: float) -> bool:
        clock[0] = deadline - _cmd_poll_rounds.POLL_SECONDS + elapsed
        return original(delivery, snapshots, sink, deadline)  # type: ignore[arg-type]

    monkeypatch.setattr(_cmd_poll, "workflows_round", late)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    assert world.run() == 0
    assert [slug for slug, _ in world.read_calls] == (["o/n"] if read else [])
    assert [agent for agent, _ in world.dms] == (["lead"] if read else [])


def test_busy_update_lock_does_not_block_workflows(world: WorkflowWorld) -> None:
    world.runs_by_repo["o/n"] = (make_run(slug="o/n"),)
    world.state.mkdir(exist_ok=True)
    with alerts_lock(world.state / "updates.lock"):
        assert world.run() == 0
    assert len(world.dms) == 1
    assert "Nightly" in world.dms[0][1]


def test_spreads_reads_across_rounds_at_max_repos_per_round(world: WorkflowWorld) -> None:
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        '[repo."o/r1"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/r2"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/r3"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/r4"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/r5"]\nlead = "lead"\nreview = "author"\n'
    )
    world.branches = {f"o/r{i}": "main" for i in range(1, 6)}
    assert world.run() == 0
    assert [slug for slug, _ in world.read_calls] == ["o/r1", "o/r2", "o/r3"]

    assert world.run() == 0
    assert [slug for slug, _ in world.read_calls] == ["o/r1", "o/r2", "o/r3", "o/r4", "o/r5"]


FAILED_BY_HAND = make_run(
    100, event="workflow_dispatch", name="Release", created_at="2027-01-10T08:00:00Z"
)
PASSED_FOR_TAG = make_run(
    200,
    event="push",
    name="Release",
    conclusion="success",
    head_branch="v1.0.1",
    created_at="2027-01-12T08:00:00Z",
)


def test_later_tag_pass_clears_a_known_failed_manual_run() -> None:
    before = poll_workflows.evaluate_repo(make_repo(), "main", [FAILED_BY_HAND], None, NOW)
    assert list(before.failing) == ["10"]
    after = poll_workflows.evaluate_repo(
        make_repo(), "main", [FAILED_BY_HAND], before, NOW, tag_passes=[PASSED_FOR_TAG]
    )
    assert after.failing == {}


def test_tag_pass_leaves_a_scheduled_failure_of_the_same_workflow() -> None:
    scheduled = replace(FAILED_BY_HAND, id=90, event="schedule", created_at="2027-01-09T08:00:00Z")
    state = poll_workflows.evaluate_repo(
        make_repo(), "main", [FAILED_BY_HAND, scheduled], None, NOW, tag_passes=[PASSED_FOR_TAG]
    )
    assert state.failing["10"].run_id == scheduled.id


@pytest.mark.parametrize(
    ("runs", "ids"),
    [
        pytest.param([FAILED_BY_HAND], [100], id="failed"),
        pytest.param(
            [FAILED_BY_HAND, replace(FAILED_BY_HAND, id=101, conclusion="success")], [], id="passed"
        ),
        pytest.param(
            [FAILED_BY_HAND, replace(FAILED_BY_HAND, id=101, created_at="2027-01-13T08:00:00Z")],
            [100],
            id="oldest-of-a-streak",
        ),
        pytest.param([replace(FAILED_BY_HAND, event="schedule")], [], id="scheduled"),
        pytest.param(
            [replace(FAILED_BY_HAND, created_at="2026-11-01T08:00:00Z")], [], id="expired"
        ),
    ],
)
def test_manual_runs_worth_a_look_for_a_tag_pass(runs: list[WorkflowRun], ids: list[int]) -> None:
    found = poll_workflows.failed_manual_runs(make_repo(), "main", runs, NOW)
    assert [run.id for run in found] == ids


def test_manual_failure_after_a_tag_pass_between_polls_starts_a_new_streak() -> None:
    before = poll_workflows.evaluate_repo(make_repo(), "main", [FAILED_BY_HAND], None, NOW)
    told = replace(before, failing={"10": replace(before.failing["10"], told=True)})
    again = replace(FAILED_BY_HAND, id=300, created_at="2027-01-13T08:00:00Z")
    after = poll_workflows.evaluate_repo(
        make_repo(), "main", [again, FAILED_BY_HAND], told, NOW, tag_passes=[PASSED_FOR_TAG]
    )
    assert (after.failing["10"].since, after.failing["10"].told) == (again.created_at, False)


def tag_api(tags: list[str], runs: list[WorkflowRun]) -> github.GetRest:
    def get(url: str, token: str) -> bytes:
        parts = urllib.parse.urlsplit(url)
        if "/git/matching-refs/tags/" in parts.path:
            prefix = parts.path.rsplit("/tags/", maxsplit=1)[1]
            return json.dumps(
                [{"ref": f"refs/tags/{tag}"} for tag in tags if tag.startswith(prefix)]
            ).encode()
        query = {key: values[0] for key, values in urllib.parse.parse_qs(parts.query).items()}
        matched = [
            vars(run)
            for run in sorted(runs, key=lambda run: run.created_at, reverse=True)
            if run.event == query.get("event", run.event)
            and run.conclusion == query.get("status", run.conclusion)
            and run.created_at > query.get("created", ">").removeprefix(">")
        ]
        return json.dumps({"workflow_runs": matched[: int(query["per_page"])]}).encode()

    return get


@pytest.mark.parametrize(
    "run",
    [
        pytest.param(replace(PASSED_FOR_TAG, conclusion="failure"), id="failed"),
        pytest.param(replace(PASSED_FOR_TAG, event="workflow_dispatch"), id="not-pushed"),
        pytest.param(replace(PASSED_FOR_TAG, created_at="2027-01-09T08:00:00Z"), id="earlier"),
        pytest.param(replace(PASSED_FOR_TAG, head_branch="v1"), id="branch-named-like-a-tag"),
    ],
)
def test_fetch_tag_pass_finds_none(run: WorkflowRun) -> None:
    get = tag_api(["v1.0.1"], [run])
    assert github.fetch_tag_pass("owner/app", FAILED_BY_HAND, "tok", get) is None


def test_fetch_tag_pass_looks_past_many_later_branch_pushes() -> None:
    pushes = [
        make_run(300 + i, event="push", conclusion="success", created_at="2027-01-14T08:00:00Z")
        for i in range(30)
    ]
    get = tag_api(["v1.0.1"], [*pushes, PASSED_FOR_TAG])
    assert github.fetch_tag_pass("owner/app", FAILED_BY_HAND, "tok", get) == PASSED_FOR_TAG


def manual_failure(run_id: int = 100, created_at: str = FAILED_BY_HAND.created_at) -> WorkflowRun:
    return make_run(
        run_id, slug="o/n", event="workflow_dispatch", name="Release", created_at=created_at
    )


def test_poll_sends_nothing_for_a_superseded_manual_run(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.runs_by_repo["o/n"] = (manual_failure(),)
    monkeypatch.setattr(
        _cmd_poll, "fetch_tag_pass", lambda slug, failed, token, get: PASSED_FOR_TAG
    )
    assert world.run() == 0
    assert world.ledger().repos["o/n"].failing == {}
    assert world.dms == []


def refuse_tag_passes(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def refuse(slug: str, failed: WorkflowRun, token: str, get: github.GetRest) -> None:
        raise error

    monkeypatch.setattr(_cmd_poll, "fetch_tag_pass", refuse)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(Unreachable("GitHub is unreachable: TimeoutError"), id="unreachable"),
        pytest.param(RateLimited("GitHub rate limited workflow runs with HTTP 403"), id="limited"),
    ],
)
def test_poll_keeps_a_known_failure_when_tag_runs_cannot_be_read(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    world.runs_by_repo["o/n"] = (manual_failure(),)
    assert world.run() == 0
    known = world.ledger().repos["o/n"].failing
    world.runs_by_repo["o/n"] = (manual_failure(101, "2027-01-13T08:00:00Z"), manual_failure())
    world.now += poll_workflows.REFRESH
    refuse_tag_passes(monkeypatch, error)
    assert world.run() == 0
    assert list(known) == ["10"]
    assert world.ledger().repos["o/n"].failing == known


def test_poll_reports_the_failure_when_the_token_may_not_read_tag_runs(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.runs_by_repo["o/n"] = (manual_failure(),)
    refuse_tag_passes(monkeypatch, ActionsWithheld("GitHub refused workflow runs with HTTP 403"))
    assert world.run() == 0
    assert list(world.ledger().repos["o/n"].failing) == ["10"]
    assert len(world.dms) == 1


def test_rate_limited_tag_lookup_stops_reading_further_repositories(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        '[repo."o/r1"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/r2"]\nlead = "lead"\nreview = "author"\n'
    )
    world.runs_by_repo["o/r1"] = (make_run(slug="o/r1", event="workflow_dispatch"),)
    refuse_tag_passes(monkeypatch, RateLimited("GitHub rate limited workflow runs with HTTP 403"))
    assert world.run() == 0
    assert [slug for slug, _ in world.read_calls] == ["o/r1"]


def test_preview_reads_workflows_after_a_survey_that_used_up_its_time(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.runs_by_repo["o/n"] = (make_run(slug="o/n"),)
    clock = [time.monotonic()]
    survey = poll.survey

    def slow_survey(*args: object, **options: object) -> object:
        found = survey(*args, **options)  # type: ignore[arg-type]
        clock[0] += _cmd_poll_rounds.POLL_SECONDS
        return found

    monkeypatch.setattr(_cmd_poll, "survey", slow_survey)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    assert world.preview() == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["workflow"] for line in lines if line.get("kind") == "workflow-red"] == ["Nightly"]


def test_slow_workflow_reads_leave_the_later_preview_steps_their_time(
    world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [time.monotonic()]
    left: list[float] = []

    def slow_runs(slug: str, branch: str, token: str) -> WorkflowRuns:
        clock[0] += poll_workflows.PREVIEW_SECONDS
        return WorkflowRuns(())

    def owners(_config: object, _paths: object, _recipients: object, deadline: float) -> bool:
        left.append(deadline - clock[0])
        return False

    monkeypatch.setattr(_cmd_poll, "fetch_workflow_runs", slow_runs)
    monkeypatch.setattr(_cmd_poll_rounds, "preview_owners", owners)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    assert world.preview() == 0
    expected = _cmd_poll_rounds.POLL_SECONDS + _cmd_poll_rounds.POLL_SEND_SECONDS
    assert left == [pytest.approx(expected)]


def preview_settings(*slugs: str) -> tuple[poll.Settings, dict[str, poll.Snapshot]]:
    settings = poll.Settings(
        dev="dev",
        review=None,
        maintainer="maintainer",
        alerts_room="room",
        reviewers={},
        repos=tuple(make_repo(name) for name in slugs),
    )
    snapshot = poll.Snapshot(HEAD, None, None, (), (), branch="main")
    return settings, dict.fromkeys(slugs, snapshot)


def test_preview_names_repositories_its_time_did_not_reach(tmp_path: Path) -> None:
    settings, snapshots = preview_settings("o/r1", "o/r2")
    lines, _ = _cmd_poll.preview_workflows(settings, snapshots, tmp_path, time.monotonic() - 1, NOW)
    assert [(line["status"], line["repo"]) for line in lines] == [
        ("workflows-skipped", "o/r1"),
        ("workflows-skipped", "o/r2"),
    ]


def test_rate_limit_stops_the_preview_reading_further_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, snapshots = preview_settings("o/r1", "o/r2")
    calls: list[str] = []

    def refuse(slug: str, branch: str, token: str) -> WorkflowRuns:
        calls.append(slug)
        raise RateLimited("GitHub rate limited workflow runs with HTTP 429")

    monkeypatch.setenv("GH_TOKEN_O", "secret")
    monkeypatch.setattr(_cmd_poll, "fetch_workflow_runs", refuse)
    monkeypatch.setattr(poll_workflows, "PREVIEW_WORKERS", 1)
    lines, _ = _cmd_poll.preview_workflows(
        settings, snapshots, tmp_path, time.monotonic() + 60, NOW
    )
    assert calls == ["o/r1"]
    assert [(line["status"], line["repo"]) for line in lines] == [("workflows-unread", "o/r1")]
