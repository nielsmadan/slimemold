import json
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from reviews.test_ignored_status import Commit, Remote, heads, refusal, suite, unread_rows
from reviews.test_poll_send import CONFIG
from reviews.test_poll_withheld import LATER, NEW, OLD, Hub, Open, answer, told
from slimemold.commands import poll as _cmd_poll
from slimemold.reviews import github, poll_memory
from slimemold.reviews.poll import CANCELLED, UNKNOWN, CommitStatus, Snapshot, resolve_cancelled


class CancelledSite(Hub):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        reviewed = 'lead = "lead"\nreview = "maintainer"'
        self.config.write_text(CONFIG.replace('lead = "lead"', reviewed))
        self.remote = Remote(self.reply, {})
        monkeypatch.setattr(_cmd_poll, "fetch", partial(github.fetch, send=self.send_reply))

    def send_reply(self, body: bytes, token: str) -> bytes:
        self.remote.reply = self.reply
        return self.remote(body, token)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CancelledSite:
    return CancelledSite(tmp_path, monkeypatch)


def baseline(site: CancelledSite, capsys: pytest.CaptureFixture[str]) -> None:
    site.reply = answer(OLD, "SUCCESS", (Open(7, OLD, "PENDING"),))
    assert site.round(capsys)[0] == 0


def set_suites(reply: dict[str, Any], suites: list[object]) -> None:
    for head in heads(reply):
        head["checkSuites"] = {"nodes": suites}


def test_only_cancelled_with_a_run_still_going_stays_pending(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    set_suites(site.reply, [suite("IN_PROGRESS", "pull_request")])
    site.remote.commits = {
        NEW: Commit(statuses=(), runs={"CANCELLED": 1, "SUCCESS": 1}),
        OLD: Commit(statuses=(), runs={"CANCELLED": 1}),
    }
    for _ in range(2):
        code, rows = site.round(capsys)
        assert (code, told(rows), unread_rows(rows)) == (0, set(), [])
        assert site.pulls_json(capsys)[0]["checks"] == "running"
    assert not (site.state / poll_memory.CANCELLED_NAME).exists()


def test_only_cancelled_first_time_waits_then_second_poll_reports_red(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    site.remote.commits = {
        NEW: Commit(statuses=(), runs={"CANCELLED": 1, "SUCCESS": 1}),
        OLD: Commit(statuses=(), runs={"CANCELLED": 1}),
    }
    code, rows = site.round(capsys)
    assert (code, told(rows), unread_rows(rows)) == (0, set(), [])
    assert site.pulls_json(capsys)[0]["checks"] == "running"
    assert (site.state / poll_memory.CANCELLED_NAME).exists()
    raw_poll = json.loads((site.state / poll_memory.NAME).read_text(encoding="utf-8"))
    assert poll_memory.decode(raw_poll) is not None

    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, {("red", 7, "lead"), ("red-main", None, "lead")})
    assert site.pulls_json(capsys)[0]["checks"] == "failing"


@pytest.mark.parametrize("unknown", UNKNOWN)
@pytest.mark.parametrize(
    ("before", "expected"), [(frozenset({NEW}), "FAILURE"), (frozenset[str](), "PENDING")]
)
def test_an_unknown_read_neither_forgets_nor_counts_as_a_cancelled_one(
    unknown: str, before: frozenset[str], expected: str
) -> None:
    between, remembered = resolve_cancelled(Snapshot(NEW, unknown, None, (), ()), before)
    assert (between.main_checks, remembered) == (unknown, before)
    after, _ = resolve_cancelled(Snapshot(NEW, CANCELLED, None, (), ()), remembered)
    assert after.main_checks == expected


def test_cancelled_plus_real_failure_reports_at_once(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    site.remote.commits = {
        NEW: Commit(statuses=(), runs={"CANCELLED": 1, "FAILURE": 1}),
        OLD: Commit(
            statuses=((CommitStatus("ci", "failed"), "FAILURE"),),
            runs={"CANCELLED": 1},
        ),
    }
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, {("red", 7, "lead"), ("red-main", None, "lead")})


def test_a_new_head_in_between_gets_its_own_first_poll(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    site.reply = answer(OLD, "SUCCESS", (Open(7, NEW, "FAILURE"),))
    site.remote.commits = {NEW: Commit(statuses=(), runs={"CANCELLED": 1})}
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, set())

    site.reply = answer(OLD, "SUCCESS", (Open(7, LATER, "FAILURE"),))
    site.remote.commits = {LATER: Commit(statuses=(), runs={"CANCELLED": 1})}
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, set())

    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, {("red", 7, "lead")})


@pytest.mark.parametrize(
    ("commit", "suites"),
    [
        (Commit(statuses=(), runs={"CANCELLED": 1}, miscounted=1), []),
        (Commit(statuses=(), runs={"CANCELLED": 1}, unlisted_statuses=1), []),
        (Commit(statuses=(), runs={"CANCELLED": 1}), [suite("COMPLETED")] * 20),
    ],
)
def test_more_checks_than_one_page_reports_red_without_alarm(
    site: CancelledSite,
    capsys: pytest.CaptureFixture[str],
    commit: Commit,
    suites: list[object],
) -> None:
    baseline(site, capsys)
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    set_suites(site.reply, suites)
    site.remote.commits = {NEW: commit, OLD: commit}
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, {("red", 7, "lead"), ("red-main", None, "lead")})
    assert site.alerts == []
    assert len(unread_rows(rows)) == 1


def test_refused_second_query_without_ignored_status_does_not_fail_run(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    site.remote.fail = refusal
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, {("red", 7, "lead"), ("red-main", None, "lead")})
    assert site.alerts == []
    assert unread_rows(rows) == [("o/n", 2, "GitHub refused the query with HTTP 403")]


def test_older_or_lost_memory_file_does_not_break_a_run(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    assert not (site.state / poll_memory.CANCELLED_NAME).exists()
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    site.remote.commits = {
        NEW: Commit(statuses=(), runs={"CANCELLED": 1}),
        OLD: Commit(statuses=(), runs={"CANCELLED": 1}),
    }
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, set())

    (site.state / poll_memory.CANCELLED_NAME).unlink()
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, set())


def test_preview_does_not_write_cancelled_memory(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    site.remote.commits = {
        NEW: Commit(statuses=(), runs={"CANCELLED": 1}),
        OLD: Commit(statuses=(), runs={"CANCELLED": 1}),
    }
    code, rows = site.preview(capsys)
    assert code == 0
    assert not any(r.get("kind") in ("red", "red-main") for r in rows)
    assert not (site.state / poll_memory.CANCELLED_NAME).exists()


def test_fetch_returns_cancelled_state_for_only_cancelled_commit() -> None:
    reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    remote = Remote(
        reply,
        {
            NEW: Commit(statuses=(), runs={"CANCELLED": 1}),
            OLD: Commit(statuses=(), runs={"CANCELLED": 1, "IN_PROGRESS": 1}),
        },
    )
    found = github.fetch("o/n", "t", remote)
    assert (found.main_checks, found.pulls[0].checks) == (CANCELLED, "PENDING")


def test_preview_shows_failed_when_cancelled_memory_is_present(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    site.reply = answer(NEW, "FAILURE", (Open(7, OLD, "FAILURE"),))
    site.remote.commits = {
        NEW: Commit(statuses=(), runs={"CANCELLED": 1}),
        OLD: Commit(statuses=(), runs={"CANCELLED": 1}),
    }
    assert site.round(capsys)[0] == 0
    before = (site.state / poll_memory.CANCELLED_NAME).read_text(encoding="utf-8")

    code, rows = site.preview(capsys)
    assert code == 0
    assert {(r.get("kind"), r.get("number")) for r in rows if r["status"] == "preview"} == {
        ("red", 7),
        ("red-main", None),
    }
    assert (site.state / poll_memory.CANCELLED_NAME).read_text(encoding="utf-8") == before


def test_unreadable_cancelled_side_file_does_not_stop_poll(
    site: CancelledSite, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline(site, capsys)
    (site.state / poll_memory.CANCELLED_NAME).mkdir()
    site.reply = answer(OLD, "SUCCESS", (Open(7, OLD, "PENDING"),))
    code, rows = site.round(capsys)
    assert (code, told(rows)) == (0, set())


def bot_reply(head: str, checks: str) -> dict[str, Any]:
    reply = answer(OLD, "SUCCESS", (Open(9, head, checks),))
    (node,) = reply["data"]["repository"]["open"]["nodes"]
    node.update(
        author={"login": "dependabot"},
        title="bump dep",
        createdAt="2026-01-01T00:00:00Z",
        baseRefName="main",
        autoMergeRequest=None,
        files={"pageInfo": {"hasNextPage": False}, "nodes": []},
    )
    return reply


def test_update_cancelled_for_good_reports_on_second_sighting_and_waiting_red_survives(
    site: CancelledSite, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        _cmd_poll, "fetch_with_updates", partial(github.fetch_with_updates, send=site.send_reply)
    )
    site.config.with_name("updates.toml").write_text('bots = ["dependabot"]\nnotify = true\n')
    baseline(site, capsys)

    site.reply = bot_reply(NEW, "FAILURE")
    site.remote.commits = {NEW: Commit(statuses=(), runs={"CANCELLED": 1})}
    site.state.joinpath("updates.json").unlink(missing_ok=True)
    code, rows = site.round(capsys)
    assert code == 0
    assert not any(r.get("kind") == "update-red" for r in rows)

    site.state.joinpath("updates.json").unlink(missing_ok=True)
    code, rows = site.round(capsys)
    assert code == 0
    assert any(r.get("kind") == "update-red" and r.get("number") == 9 for r in rows)

    # A waiting red finding of an update survives when its commit still reads CANCELLED.
    site.state.joinpath("updates.json").unlink(missing_ok=True)
    code, rows = site.round(capsys)
    assert code == 0
    assert not any(r.get("status") == "withdrawn" for r in rows)
