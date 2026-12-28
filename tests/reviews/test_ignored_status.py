import json
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from reviews.test_poll_send import CONFIG
from reviews.test_poll_withheld import LATER, NEW, OLD, PRIVATE, Hub, Open, answer, told
from slimemold.commands import poll as _cmd_poll
from slimemold.reviews import github
from slimemold.reviews.poll import (
    UNREAD,
    Checks,
    CommitStatus,
    Snapshot,
    judged_without,
    parse_settings,
)
from slimemold.scheduler.clock_io import ServiceError

HELD = CommitStatus("acme-host", "Deployment was held")
OTHER_TEXT = CommitStatus("acme-host", "Build failed")
SETTING = '\nignored_status = { context = "acme-host", description = "Deployment was held" }\n'


@dataclass(frozen=True)
class Commit:
    statuses: tuple[tuple[CommitStatus, str], ...] = ((HELD, "FAILURE"),)
    runs: dict[str, int] = field(default_factory=dict)
    miscounted: int = 0
    unlisted_statuses: int = 0
    other_oid: str | None = None

    def answer(self, oid: str) -> dict[str, Any]:
        contexts = [
            {"context": s.context, "description": s.description, "state": state}
            for s, state in self.statuses
        ]
        counts = {
            "statusContextCount": len(contexts) + self.unlisted_statuses,
            "checkRunCount": sum(self.runs.values()) + self.miscounted,
            "checkRunCountsByState": [{"state": s, "count": n} for s, n in self.runs.items()],
        }
        return {
            "oid": self.other_oid or oid,
            "status": {"contexts": contexts} if contexts else None,
            "statusCheckRollup": {"contexts": counts},
        }


def suite(status: str, event: str = "pull_request") -> dict[str, object]:
    return {"status": status, "conclusion": None, "workflowRun": {"event": event}}


class Remote:
    """GitHub as the poll sees it: the ordinary query, then the one for the commits' statuses."""

    def __init__(self, reply: dict[str, Any], commits: dict[str, Commit]) -> None:
        self.reply = reply
        self.commits = commits
        self.asked: list[list[str]] = []
        self.fail: Callable[[], bytes] | None = None

    def __call__(self, body: bytes, token: str) -> bytes:
        sent = json.loads(body)
        if "fragment Checks" not in sent["query"]:
            self.asked.append([])
            return json.dumps(self.reply).encode()
        wanted = {k: v for k, v in sent["variables"].items() if k not in ("owner", "name")}
        self.asked.append(list(wanted.values()))
        if self.fail:
            return self.fail()
        found = {k: self.commits[oid].answer(oid) for k, oid in wanted.items()}
        return json.dumps({"data": {"repository": found}}).encode()


def red_both() -> dict[str, Any]:
    return answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))


def heads(reply: dict[str, Any]) -> list[dict[str, Any]]:
    repository = reply["data"]["repository"]
    return [
        repository["defaultBranchRef"]["target"],
        *(n["commits"]["nodes"][0]["commit"] for n in repository["open"]["nodes"]),
    ]


def judged(
    commit: Commit, suites: list[object] | None = None
) -> tuple[object, object, tuple[str, ...]]:
    reply = red_both()
    for head in heads(reply):
        head["checkSuites"] = {"nodes": suites or []}
    remote = Remote(reply, {NEW: commit, OLD: commit})
    found = github.fetch("o/n", "t", remote, ignored=HELD)
    assert remote.asked == [[], [NEW, OLD]]
    return found.main_checks, found.pulls[0].checks, found.status_unread


@pytest.mark.parametrize(
    ("commit", "expected"),
    [
        (Commit(), None),
        (Commit(runs={"SUCCESS": 2, "SKIPPED": 1, "NEUTRAL": 1, "FAILURE": 0}), "SUCCESS"),
        (Commit(((HELD, "ERROR"), (CommitStatus("lint", "ok"), "SUCCESS"))), "SUCCESS"),
        (Commit(runs={"SUCCESS": 1, "FAILURE": 1}), "FAILURE"),
        (Commit(runs={"CANCELLED": 1}), "CANCELLED"),
        (Commit(runs={"SOMETHING_NEW": 1}), "FAILURE"),
        (Commit(((HELD, "FAILURE"), (CommitStatus("lint", "no"), "ERROR"))), "FAILURE"),
        (Commit(runs={"SUCCESS": 1, "IN_PROGRESS": 1}), "PENDING"),
        (Commit(((HELD, "FAILURE"), (CommitStatus("lint", "..."), "PENDING"))), "PENDING"),
        (Commit(((OTHER_TEXT, "FAILURE"),), {"SUCCESS": 1}), "FAILURE"),
        (
            Commit(((CommitStatus("other", HELD.description), "FAILURE"),), {"SUCCESS": 1}),
            "FAILURE",
        ),
        (Commit(((HELD, "SUCCESS"),), {"SUCCESS": 1}), "FAILURE"),
    ],
)
def test_only_the_named_failure_is_left_out(commit: Commit, expected: str | None) -> None:
    assert judged(commit) == (expected, expected, ())


@pytest.mark.parametrize(
    ("suites", "expected"),
    [
        ([suite("QUEUED")], "PENDING"),
        ([suite("IN_PROGRESS", "push")], "PENDING"),
        ([suite("COMPLETED")], "SUCCESS"),
        ([suite("QUEUED", "schedule")], "SUCCESS"),
        ([{"status": "QUEUED", "conclusion": None, "workflowRun": None}], "SUCCESS"),
    ],
)
def test_an_unfinished_workflow_suite_is_still_running(suites: list[object], expected: str) -> None:
    assert judged(Commit(runs={"SUCCESS": 1}), suites) == (expected, expected, ())


def test_suites_the_token_may_not_read_leave_the_check_run_counts_to_decide() -> None:
    reply = red_both()
    for head in heads(reply):
        head["checkSuites"] = {"nodes": [None, None]}
    base = ["repository", "defaultBranchRef", "target", "checkSuites", "nodes"]
    reply["errors"] = [
        {"type": "FORBIDDEN", "path": [*base, i], "message": PRIVATE} for i in (0, 1)
    ]
    remote = Remote(reply, {NEW: Commit(runs={"SUCCESS": 1}), OLD: Commit(runs={"FAILURE": 1})})
    found = github.fetch("o/n", "t", remote, ignored=HELD)
    assert (found.main_checks, found.pulls[0].checks, found.status_unread) == (
        "SUCCESS",
        "FAILURE",
        (),
    )


def refusal() -> bytes:
    raise ValueError("GitHub refused the query with HTTP 403")


def silence() -> bytes:
    raise github.Unreachable("GitHub is unreachable: TimeoutError")


def errors() -> bytes:
    return json.dumps({"data": None, "errors": [{"type": "RATE_LIMITED"}]}).encode()


def nothing() -> bytes:
    return json.dumps({"data": {"repository": {"c0": None, "c1": None}}}).encode()


@pytest.mark.parametrize("fail", [refusal, silence, errors, nothing, lambda: b"<html>"])
def test_a_read_that_fails_keeps_both_commits_red_and_says_so(fail: Callable[[], bytes]) -> None:
    remote = Remote(red_both(), {})
    remote.fail = fail
    found = github.fetch("o/n", "t", remote, ignored=HELD)
    assert (found.main_checks, found.pulls[0].checks) == ("FAILURE", "FAILURE")
    assert len(found.status_unread) == 2


@pytest.mark.parametrize(
    ("commit", "suites"),
    [
        (Commit(runs={"SUCCESS": 1}, miscounted=1), []),
        (Commit(runs={"SUCCESS": 1}, unlisted_statuses=1), []),
        (Commit(runs={"SUCCESS": 1}), [suite("COMPLETED")] * 20),
    ],
)
def test_a_list_of_checks_that_is_cut_off_stays_red(commit: Commit, suites: list[object]) -> None:
    main, head, unread = judged(commit, suites)
    assert (main, head) == ("FAILURE", "FAILURE")
    assert unread == ("unexpected answer from GitHub: the list of checks is cut off",) * 2


def test_an_answer_about_another_commit_stays_red() -> None:
    main, head, unread = judged(Commit(other_oid=LATER))
    assert (main, head) == ("FAILURE", "FAILURE")
    assert unread == ("unexpected answer from GitHub: statuses are for another commit",) * 2


def test_a_read_past_the_deadline_is_not_started_and_leaves_the_checks_unread() -> None:
    remote = Remote(red_both(), {})
    found = github.fetch("o/n", "t", remote, expired=lambda: True, ignored=HELD)
    assert (found.main_checks, found.pulls[0].checks) == (UNREAD, UNREAD)
    assert found.status_unread == ("out of time",) * 2
    assert remote.asked == [[]]


def test_running_out_of_time_leaves_a_commit_that_passed_alone() -> None:
    remote = Remote(answer(NEW, "SUCCESS", (Open(7, OLD, "FAILURE"),)), {})
    found = github.fetch("o/n", "t", remote, expired=lambda: True, ignored=HELD)
    assert (found.main_checks, found.pulls[0].checks) == ("SUCCESS", UNREAD)


@pytest.mark.parametrize(
    ("reply", "ignored", "expected"),
    [
        (answer(NEW, "SUCCESS", (Open(7, OLD),)), None, "SUCCESS"),
        (answer(NEW, "SUCCESS", (Open(7, OLD),)), HELD, "SUCCESS"),
        (answer(NEW, "PENDING", (Open(7, OLD, "PENDING"),)), HELD, "PENDING"),
    ],
)
def test_no_second_request_without_a_failure(
    reply: dict[str, Any], ignored: CommitStatus | None, expected: str
) -> None:
    remote = Remote(reply, {})
    found = github.fetch("o/n", "t", remote, ignored=ignored)
    assert (found.main_checks, found.status_unread, remote.asked) == (expected, (), [[]])


def test_a_workflow_that_failed_to_start_stays_red_without_asking() -> None:
    reply = red_both()
    failed = {"status": "COMPLETED", "conclusion": "STARTUP_FAILURE"}
    for head in heads(reply):
        head["checkSuites"] = {"nodes": [{**failed, "workflowRun": {"event": "push"}}]}
    remote = Remote(reply, {})
    found = github.fetch("o/n", "t", remote, ignored=HELD)
    assert (found.main_checks, found.pulls[0].checks, remote.asked) == (
        "FAILURE",
        "FAILURE",
        [[]],
    )


def test_the_hourly_read_of_updates_leaves_it_out_too() -> None:
    reply = red_both()
    (node,) = reply["data"]["repository"]["open"]["nodes"]
    node.update(autoMergeRequest=None, files={"pageInfo": {"hasNextPage": False}, "nodes": []})
    remote = Remote(reply, {NEW: Commit(), OLD: Commit(runs={"SUCCESS": 1})})
    found = github.fetch_with_updates("o/n", "t", remote, ignored=HELD)
    assert (found.main_checks, found.pulls[0].checks) == (None, "SUCCESS")


def test_a_failed_status_alone_is_needed_to_leave_anything_out() -> None:
    assert judged_without(HELD, "ERROR", Checks((), {"SUCCESS": 1})) == "ERROR"


def settings(repo_line: str) -> str:
    return (
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
        f'[repo."o/n"]\nlead = "lead"\nreview = "maintainer"\n{repo_line}'
    )


def test_the_setting_is_read_per_repository() -> None:
    assert parse_settings(tomllib.loads(settings(""))).repos[0].ignored_status is None
    assert parse_settings(tomllib.loads(settings(SETTING))).repos[0].ignored_status == HELD


@pytest.mark.parametrize(
    "value",
    [
        '"acme-host"',
        '{ context = "acme-host" }',
        '{ context = "acme-host", description = "" }',
        '{ context = "acme-host", description = 3 }',
        '{ context = "acme-host", description = "x", state = "FAILURE" }',
    ],
)
def test_a_setting_that_is_not_one_exact_status_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match=r"ignored_status: expected a context and a description"):
        parse_settings(tomllib.loads(settings(f"ignored_status = {value}\n")))


class Site(Hub):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        reviewed = 'lead = "lead"\nreview = "maintainer"'
        self.config.write_text(CONFIG.replace('lead = "lead"', reviewed) + SETTING)
        self.remote = Remote(self.reply, {})
        monkeypatch.setattr(_cmd_poll, "fetch", partial(github.fetch, send=self.send_reply))

    def send_reply(self, body: bytes, token: str) -> bytes:
        self.remote.reply = self.reply
        return self.remote(body, token)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Site:
    return Site(tmp_path, monkeypatch)


def unread_rows(rows: list[dict[str, object]]) -> list[tuple[object, object, object]]:
    return [(r["repo"], r["commits"], r["error"]) for r in rows if r["status"] == "status-unread"]


def pending_then(site: Site, capsys: pytest.CaptureFixture[str]) -> None:
    site.reply = answer(OLD, "SUCCESS", (Open(7, OLD, "PENDING"),))
    assert site.round(capsys)[0] == 0
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))


def test_the_maintainer_is_told_once_only_the_named_status_fails(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    pending_then(site, capsys)
    site.remote.commits = {NEW: Commit(), OLD: Commit(runs={"SUCCESS": 1})}
    code, rows = site.round(capsys)
    assert (code, unread_rows(rows)) == (0, [])
    assert [(room, key) for room, key, _ in site.alerts] == [("alerts", "n-pr-7-review")]
    assert site.dms == []
    assert site.pulls_json(capsys)[0]["checks"] == "passing"


def test_a_real_failure_beside_it_is_still_reported(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    pending_then(site, capsys)
    site.remote.commits = {NEW: Commit(runs={"FAILURE": 1}), OLD: Commit(runs={"FAILURE": 1})}
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, {("red", 7, "lead"), ("red-main", None, "lead")})
    assert site.alerts == []


def test_a_refused_read_reports_red_as_before_and_says_so(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    pending_then(site, capsys)
    site.remote.fail = refusal
    code, rows = site.round(capsys)
    assert code == 0
    assert unread_rows(rows) == [("o/n", 2, "GitHub refused the query with HTTP 403")]
    assert told(rows) == {("red", 7, "lead"), ("red-main", None, "lead")}
    assert site.alerts == []


def out_of_time(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    def late(slug: str, token: str, **options: Any) -> Snapshot:
        options["expired"] = lambda: True
        return github.fetch(slug, token, site.send_reply, **options)

    monkeypatch.setattr(_cmd_poll, "fetch", late)


def in_time(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_cmd_poll, "fetch", partial(github.fetch, send=site.send_reply))


def resumes_at(site: Site) -> object:
    return json.loads((site.state / "poll.json").read_text())["resume"]


def test_a_commit_there_was_no_time_to_judge_is_unknown_and_read_first_next_time(
    site: Site, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_then(site, capsys)
    out_of_time(site, monkeypatch)
    code, rows = site.round(capsys)
    assert (code, unread_rows(rows), told(rows)) == (0, [("o/n", 2, "out of time")], set())
    assert (site.dms, site.alerts, resumes_at(site)) == ([], [], "o/n")
    assert site.pulls_json(capsys)[0]["checks"] == "unknown"

    in_time(site, monkeypatch)
    site.remote.commits = {NEW: Commit(runs={"FAILURE": 1}), OLD: Commit(runs={"SUCCESS": 1})}
    code, rows = site.round(capsys)
    assert (code, resumes_at(site)) == (0, None)
    assert told(rows) == {("red-main", None, "lead"), ("maintainer", 7, "alerts")}
    assert [key for _, key, _ in site.alerts] == ["n-pr-7-review"]


def test_running_out_of_time_does_not_repeat_a_red_already_told(
    site: Site, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_then(site, capsys)
    site.remote.commits = {NEW: Commit(runs={"FAILURE": 1}), OLD: Commit(runs={"FAILURE": 1})}
    assert told(site.round(capsys)[1]) == {("red", 7, "lead"), ("red-main", None, "lead")}
    out_of_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == set()
    in_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == set()


def test_queued_red_notices_wait_while_there_is_no_time_to_judge_the_commits(
    site: Site, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_then(site, capsys)
    site.remote.commits = {NEW: Commit(runs={"FAILURE": 1}), OLD: Commit(runs={"FAILURE": 1})}
    site.refuse = ServiceError("down")
    site.round(capsys)
    site.refuse = None
    out_of_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == set()
    assert {n.kind for n in site.memory().pending} == {"red", "red-main"}
    in_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == {("red", 7, "lead"), ("red-main", None, "lead")}


def test_a_review_is_asked_for_once_there_was_time_to_judge_the_commit(
    site: Site, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    site.config.write_text(CONFIG + SETTING)
    site.reply = answer(OLD, "SUCCESS", ())
    site.round(capsys)
    site.reply = answer(OLD, "SUCCESS", (Open(7, NEW, "FAILURE"),))
    out_of_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == set()
    in_time(site, monkeypatch)
    site.remote.commits = {NEW: Commit(runs={"SUCCESS": 1})}
    assert told(site.round(capsys)[1]) == {("review", 7, "enki")}


@pytest.mark.parametrize("queued", [False, True])
def test_a_cancelled_commit_is_remembered_while_there_is_no_time_to_judge_it(
    site: Site,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    queued: bool,
) -> None:
    pending_then(site, capsys)
    site.remote.commits = {NEW: Commit(runs={"CANCELLED": 1}), OLD: Commit(runs={"CANCELLED": 1})}
    assert told(site.round(capsys)[1]) == set()
    if queued:
        site.refuse = ServiceError("down")
        site.round(capsys)
        site.refuse = None
        assert {n.kind for n in site.memory().pending} == {"red", "red-main"}
    out_of_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == set()
    in_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == {("red", 7, "lead"), ("red-main", None, "lead")}


def test_a_queued_review_request_waits_while_there_is_no_time_to_judge_the_commit(
    site: Site, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    site.config.write_text(CONFIG + SETTING)
    site.reply = answer(OLD, "SUCCESS", ())
    site.round(capsys)
    site.reply = answer(OLD, "SUCCESS", (Open(7, NEW, "FAILURE"),))
    site.remote.commits = {NEW: Commit(runs={"SUCCESS": 1})}
    site.refuse = ServiceError("down")
    site.round(capsys)
    site.refuse = None
    out_of_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == set()
    assert [n.kind for n in site.memory().pending] == ["review"]
    in_time(site, monkeypatch)
    assert told(site.round(capsys)[1]) == {("review", 7, "enki")}


def test_the_preview_says_what_could_not_be_read(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    site.reply = answer(LATER, "FAILURE", ())
    site.remote.fail = silence
    rows = site.preview(capsys)[1]
    assert unread_rows(rows) == [("o/n", 1, "GitHub is unreachable: TimeoutError")]


def test_the_hourly_update_read_logs_what_it_could_not_read(
    site: Site, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    hourly = partial(github.fetch_with_updates, send=site.send_reply)
    monkeypatch.setattr(_cmd_poll, "fetch_with_updates", hourly)
    site.config.with_name("updates.toml").write_text('bots = ["dependabot"]\n')
    site.reply = answer(LATER, "FAILURE", ())
    site.remote.fail = refusal
    code, rows = site.round(capsys)
    assert code == 0
    assert unread_rows(rows) == [("o/n", 1, "GitHub refused the query with HTTP 403")] * 2
