import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from reviews.test_ignored_status import HELD, Commit, Remote, heads, red_both, unread_rows
from reviews.test_poll_cancelled import CancelledSite, baseline
from reviews.test_poll_withheld import NEW, OLD, Open, answer, told
from slimemold.reviews import github
from slimemold.reviews.poll import CommitStatus

TAG, BRANCH = "refs/tags/", "refs/heads/"
UNFINISHED = ("IN_PROGRESS", "QUEUED")


@dataclass(frozen=True)
class Tagged(Commit):
    statuses: tuple[tuple[CommitStatus, str], ...] = ()
    tag: tuple[str, ...] = ("SUCCESS", "FAILURE", "SKIPPED")
    prefix: str | None = TAG
    unlisted_runs: int = 0
    dispatched: tuple[str, ...] = ()

    def answer(self, oid: str) -> dict[str, Any]:
        nodes = [
            {"status": state, "conclusion": None}
            if state in UNFINISHED
            else {"status": "COMPLETED", "conclusion": state}
            for state in self.tag
        ]
        suite = {
            "branch": None if self.prefix is None else {"prefix": self.prefix},
            "workflowRun": {"event": "push"},
            "checkRuns": {"totalCount": len(nodes) + self.unlisted_runs, "nodes": nodes},
        }
        again = [{"status": "COMPLETED", "conclusion": state} for state in self.dispatched]
        manual = {
            "branch": {"prefix": TAG},
            "workflowRun": {"event": "workflow_dispatch"},
            "checkRuns": {"totalCount": len(again), "nodes": again},
        }
        app = {**manual, "workflowRun": None}
        return {**super().answer(oid), "checkSuites": {"nodes": [None, suite, manual, app]}}


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CancelledSite:
    return CancelledSite(tmp_path, monkeypatch)


def read(commit: Commit, ignored: CommitStatus | None = None) -> tuple[object, object, int]:
    remote = Remote(red_both(), {NEW: commit, OLD: commit})
    found = github.fetch("o/n", "t", remote, ignored=ignored)
    return found.main_checks, found.pulls[0].checks, len(found.status_unread)


@pytest.mark.parametrize(
    ("commit", "expected"),
    [
        (Tagged(runs={"SUCCESS": 3, "FAILURE": 1, "SKIPPED": 1}), "SUCCESS"),
        (Tagged(runs={"SUCCESS": 1, "FAILURE": 1, "SKIPPED": 1}), None),
        (Tagged(runs={"SUCCESS": 2, "FAILURE": 2, "SKIPPED": 1}), "FAILURE"),
        (Tagged(runs={"SUCCESS": 2, "FAILURE": 1, "SKIPPED": 1, "IN_PROGRESS": 1}), "PENDING"),
        (Tagged(runs={"SUCCESS": 1, "CANCELLED": 1}, tag=("CANCELLED",)), "SUCCESS"),
        (Tagged(runs={"SUCCESS": 1, "TIMED_OUT": 1}, tag=("TIMED_OUT",)), "SUCCESS"),
        (
            Tagged(runs={"SUCCESS": 1, "FAILURE": 1, "QUEUED": 1}, tag=("FAILURE", "QUEUED")),
            "SUCCESS",
        ),
        (
            Tagged(((CommitStatus("lint", "no"), "ERROR"),), {"FAILURE": 1}, tag=("FAILURE",)),
            "FAILURE",
        ),
        (Tagged(runs={"SUCCESS": 1, "FAILURE": 1}, tag=("FAILURE",), prefix=BRANCH), "FAILURE"),
        (Tagged(runs={"SUCCESS": 1, "FAILURE": 1}, tag=("FAILURE",), prefix=None), "FAILURE"),
        (Tagged(runs={"FAILURE": 1}, tag=(), dispatched=("FAILURE",)), "FAILURE"),
        (
            Tagged(runs={"SUCCESS": 1, "FAILURE": 1}, tag=("FAILURE",), dispatched=("FAILURE",)),
            "SUCCESS",
        ),
        (Tagged(runs={"SUCCESS": 2}, tag=("SUCCESS",)), "FAILURE"),
    ],
)
def test_a_commit_is_judged_without_the_runs_of_a_tag(commit: Commit, expected: str | None) -> None:
    assert read(commit) == (expected, expected, 0)


def test_both_queries_ask_what_tells_a_tag_push_apart() -> None:
    for query in (github.QUERY, github.UPDATES_QUERY, github.NOTIFY_QUERY, github.checks_query(1)):
        assert "branch { prefix }" in query
        assert "workflowRun { event }" in query
    assert "filterBy: {checkType: LATEST}" in github.checks_query(1)


def test_the_named_status_and_a_tag_run_are_left_out_together() -> None:
    commit = Tagged(((HELD, "FAILURE"),), {"SUCCESS": 1, "FAILURE": 1}, tag=("FAILURE",))
    assert read(commit, HELD) == ("SUCCESS", "SUCCESS", 0)
    assert read(commit) == ("FAILURE", "FAILURE", 0)


@pytest.mark.parametrize(
    "commit",
    [
        Tagged(runs={"SUCCESS": 1, "FAILURE": 1}, tag=("FAILURE",), unlisted_runs=1),
        Tagged(runs={"SUCCESS": 1, "FAILURE": 1}, tag=("FAILURE", "FAILURE")),
    ],
)
def test_tag_runs_that_do_not_add_up_leave_the_commit_red(commit: Commit) -> None:
    assert read(commit) == ("FAILURE", "FAILURE", 2)


@pytest.mark.parametrize(("prefix", "expected"), [(TAG, "SUCCESS"), (BRANCH, "FAILURE")])
def test_a_tag_workflow_that_could_not_start_leaves_the_checks_as_the_rollup_says(
    prefix: str, expected: str
) -> None:
    reply = answer(NEW, "SUCCESS", (Open(7, OLD),))
    for head in heads(reply):
        head["checkSuites"] = {
            "nodes": [
                {
                    "status": "COMPLETED",
                    "conclusion": "STARTUP_FAILURE",
                    "branch": {"prefix": prefix},
                    "workflowRun": {"event": "push"},
                }
            ]
        }
    found = github.fetch("o/n", "t", lambda *_: json.dumps(reply).encode())
    assert (found.main_checks, found.pulls[0].checks) == (expected, expected)


def test_a_failed_release_of_a_tag_tells_nobody_that_the_default_branch_is_red(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    site.reply = answer(NEW, "FAILURE", ())
    site.remote.commits = {NEW: Tagged(runs={"SUCCESS": 2, "FAILURE": 1, "SKIPPED": 1})}
    code, rows = site.round(capsys)
    assert (code, told(rows), unread_rows(rows)) == (0, set(), [])

    site.remote.commits = {NEW: Tagged(runs={"SUCCESS": 1, "FAILURE": 2, "SKIPPED": 1})}
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, {("red-main", None, "lead")})
