import copy
import http.client
import io
import json
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, closing
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from slimemold.cli import main
from slimemold.reviews import github, poll_memory
from slimemold.reviews.poll import (
    Closed,
    Listed,
    Merge,
    Pull,
    ReadDeadline,
    Release,
    RepoMemory,
    Review,
    Seen,
)
from slimemold.reviews.poll_memory import Memory

WHOLE = {"hasNextPage": False}
NODE = {
    "number": 7,
    "isDraft": False,
    "headRefOid": "h1",
    "mergeable": "CONFLICTING",
    "author": {"login": "dev"},
    "reviewRequests": {
        "pageInfo": WHOLE,
        "nodes": [{"requestedReviewer": {"login": "maintainer"}}, {"requestedReviewer": {}}],
    },
    "latestReviews": {
        "pageInfo": WHOLE,
        "nodes": [
            {"state": "APPROVED", "author": {"login": "rev"}, "commit": {"oid": "h0"}},
            {"state": "COMMENTED", "author": None, "commit": None},
        ],
    },
    "commits": {
        "nodes": [
            {
                "commit": {
                    "oid": "h1",
                    "statusCheckRollup": {"state": "FAILURE"},
                    "checkSuites": {"nodes": []},
                }
            }
        ]
    },
}
REPLY = {
    "data": {
        "repository": {
            "defaultBranchRef": {
                "target": {
                    "oid": "m1",
                    "statusCheckRollup": None,
                    "checkSuites": {"nodes": []},
                    "associatedPullRequests": {"nodes": [{"number": 6}]},
                }
            },
            "releases": {"nodes": []},
            "open": {"pageInfo": WHOLE, "nodes": [NODE]},
            "merged": {
                "pageInfo": WHOLE,
                "nodes": [
                    {
                        "number": 6,
                        "mergedAt": "2026-01-02T00:00:00Z",
                        "updatedAt": "2026-01-03T00:00:00Z",
                        "author": None,
                    }
                ],
            },
        }
    }
}


def changed(change: Callable[[Any], None]) -> bytes:
    reply = copy.deepcopy(REPLY)
    change(reply)
    return json.dumps(reply).encode()


def node(reply: Any) -> Any:
    return reply["data"]["repository"]["open"]["nodes"][0]


def test_fetch_asks_for_one_repo_and_reads_its_state() -> None:
    sent: list[tuple[dict[str, object], str]] = []

    def send(body: bytes, token: str) -> bytes:
        sent.append((json.loads(body), token))
        return json.dumps(REPLY).encode()

    snapshot = github.fetch("owner/name", "secret", send)
    assert [(body["variables"], token) for body, token in sent] == [
        ({"owner": "owner", "name": "name"}, "secret"),
        ({"owner": "owner", "name": "name", "c0": "h1"}, "secret"),
    ]
    assert (snapshot.main, snapshot.main_checks, snapshot.main_pull) == ("m1", None, 6)
    assert snapshot.merges == (Merge(6, "", "2026-01-02T00:00:00Z"),)
    assert not snapshot.truncated
    assert snapshot.pulls == (
        Pull(
            7,
            "dev",
            False,
            "h1",
            "FAILURE",
            "CONFLICTING",
            frozenset({"maintainer"}),
            (Review("rev", "APPROVED", "h0"), Review("", "COMMENTED", None)),
            complete=True,
        ),
    )
    assert "files(" not in str(sent[0][0]["query"])


def test_fetch_reads_auto_merge_and_no_other_update_fields() -> None:
    def send(body: bytes, token: str) -> bytes:
        return changed(lambda reply: node(reply).update(UPDATE))

    (found,) = github.fetch("owner/name", "secret", send).pulls
    assert (found.title, found.auto_merge, found.paths) == ("", True, ())


UPDATE = {
    "title": "bump widget from 1.2.3 to 2.0.0",
    "autoMergeRequest": {"enabledAt": "2026-01-01T00:00:00Z"},
    "files": {"pageInfo": WHOLE, "nodes": [{"path": "uv.lock"}, {"path": "pyproject.toml"}]},
}


@pytest.mark.parametrize("notify", [False, True])
def test_notification_query_and_branch_decoding(notify: bool) -> None:
    queries = []

    def send(body: bytes, token: str) -> bytes:
        query = json.loads(body)["query"]
        if "fragment Checks" not in query:
            queries.append(query)

        def with_fields(reply: Any) -> None:
            reply["data"]["repository"]["defaultBranchRef"]["name"] = "trunk"
            node(reply).update(UPDATE, createdAt="2026-01-01T00:00:00Z", baseRefName="release/1")

        return changed(with_fields)

    ordinary = github.fetch("owner/name", "fixture", send)
    found = github.fetch_with_updates("owner/name", "fixture", send, notify=notify)
    assert ordinary.branch == "trunk"
    assert "defaultBranchRef { name" in queries[0]
    assert [("createdAt" in q, "baseRefName" in q) for q in queries] == [
        (False, False),
        (notify, notify),
    ]
    assert found.pulls[0].created == (1767225600 if notify else None)
    if notify:
        assert found.pulls[0].base == "release/1"


@pytest.mark.parametrize("created", [None, "2024-01-01", "oops"])
def test_unread_creation_time_refuses_notification_snapshot(created: str | None) -> None:
    def send(body: bytes, token: str) -> bytes:
        return changed(lambda reply: node(reply).update(UPDATE, createdAt=created))

    with pytest.raises(ValueError, match="unexpected answer from GitHub"):
        github.fetch_with_updates("owner/name", "fixture", send, notify=True)


def test_fetch_with_updates_asks_for_and_reads_what_an_update_is_judged_by() -> None:
    sent: list[dict[str, object]] = []

    def send(body: bytes, token: str) -> bytes:
        payload = json.loads(body)
        if "fragment Checks" not in payload["query"]:
            sent.append(payload)
        return changed(lambda reply: node(reply).update(UPDATE))

    (found,) = github.fetch_with_updates("owner/name", "secret", send).pulls
    assert (found.title, found.auto_merge, found.paths, found.paths_cut) == (
        "bump widget from 1.2.3 to 2.0.0",
        True,
        ("uv.lock", "pyproject.toml"),
        False,
    )
    (asked,) = sent
    query = str(asked["query"])
    assert all(field in query for field in ("title", "autoMergeRequest", "files(first: 100)"))
    assert query.replace(github.UPDATE_FIELDS, "") == github.QUERY


@pytest.mark.parametrize("missing", ["title", "autoMergeRequest", "files"])
def test_an_update_answer_without_its_fields_is_refused(missing: str) -> None:
    present = {key: value for key, value in UPDATE.items() if key != missing}

    def send(body: bytes, token: str) -> bytes:
        return changed(lambda reply: node(reply).update(present))

    with pytest.raises(ValueError, match="unexpected answer from GitHub: KeyError"):
        github.fetch_with_updates("owner/name", "secret", send)


@pytest.mark.parametrize(
    "files",
    [None, {"pageInfo": {"hasNextPage": True}, "nodes": [{"path": "uv.lock"}]}],
)
def test_a_pull_request_whose_changed_files_were_not_all_read_says_so(files: object) -> None:
    def send(body: bytes, token: str) -> bytes:
        return changed(
            lambda reply: node(reply).update({**UPDATE, "files": files, "autoMergeRequest": None})
        )

    (found,) = github.fetch_with_updates("owner/name", "secret", send).pulls
    assert (found.paths_cut, found.auto_merge) == (True, False)
    assert found.paths == (() if files is None else ("uv.lock",))


def merged_page(numbers: range, day: int, cursor: str | None) -> dict[str, object]:
    stamp = f"2026-01-{day:02}T00:00:00Z"
    return {
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        "nodes": [
            {"number": n, "mergedAt": stamp, "updatedAt": stamp, "author": {"login": "dev"}}
            for n in numbers
        ],
    }


def paged(pages: list[dict[str, object]]) -> tuple[Callable[[bytes, str], bytes], list[object]]:
    asked: list[object] = []

    def send(body: bytes, token: str) -> bytes:
        payload = json.loads(body)
        if "fragment Checks" in payload["query"]:
            return json.dumps({"data": {"repository": {}}}).encode()
        asked.append(payload["variables"].get("after"))
        reply = copy.deepcopy(REPLY) if len(asked) == 1 else {"data": {"repository": {}}}
        reply["data"]["repository"]["merged"] = pages[len(asked) - 1]
        return json.dumps(reply).encode()

    return send, asked


def test_fetch_pages_merges_back_to_the_remembered_time() -> None:
    pages = [
        merged_page(range(30, 32), 9, "c1"),
        merged_page(range(20, 22), 7, "c2"),
        merged_page(range(10, 12), 5, "c3"),
    ]
    send, asked = paged(pages)
    snapshot = github.fetch("o/n", "t", send, since="2026-01-06T00:00:00Z")
    assert asked == [None, "c1", "c2"]
    assert [merge.number for merge in snapshot.merges] == [30, 31, 20, 21, 10, 11]
    assert not snapshot.merges_cut


def test_fetch_reads_one_page_of_merges_on_a_first_look() -> None:
    send, asked = paged([merged_page(range(30, 32), 9, "c1")])
    assert not github.fetch("o/n", "t", send).merges_cut
    assert asked == [None]


def test_an_empty_checkpoint_still_pages_to_the_end() -> None:
    pages = [merged_page(range(30, 32), 9, "c1"), merged_page(range(20, 22), 7, None)]
    send, asked = paged(pages)
    snapshot = github.fetch("o/n", "t", send, since="")
    assert asked == [None, "c1"]
    assert [merge.number for merge in snapshot.merges] == [30, 31, 20, 21]
    assert not snapshot.merges_cut
    send, asked = paged([merged_page(range(30, 32), 9, "c1")] * 2)
    assert github.fetch("o/n", "t", send, since="", expired=lambda: True).merges_cut


def test_merges_older_than_the_pages_read_are_marked_as_cut() -> None:
    pages = [merged_page(range(n, n + 1), 9, f"c{n}") for n in range(github.PAGES + 1)]
    send, asked = paged(pages)
    snapshot = github.fetch("o/n", "t", send, since="2026-01-06T00:00:00Z")
    assert len(asked) == github.PAGES + 1
    assert snapshot.merges_cut


def test_paging_stops_when_time_is_up_and_marks_the_list_as_cut() -> None:
    pages = [merged_page(range(n, n + 1), 9, f"c{n}") for n in range(4)]
    send, asked = paged(pages)
    snapshot = github.fetch(
        "o/n", "t", send, since="2026-01-06T00:00:00Z", expired=lambda: len(asked) >= 2
    )
    assert asked == [None, "c0"]
    assert snapshot.merges_cut


def test_an_earlier_page_with_errors_is_refused() -> None:
    def send(body: bytes, token: str) -> bytes:
        if "after" in json.loads(body)["variables"]:
            return json.dumps({"errors": [{"message": "x"}], "data": None}).encode()
        reply = copy.deepcopy(REPLY)
        reply["data"]["repository"]["merged"] = merged_page(range(30, 32), 9, "c1")
        return json.dumps(reply).encode()

    with pytest.raises(ValueError, match="it carries errors"):
        github.fetch("o/n", "t", send, since="2026-01-06T00:00:00Z")


def test_a_head_without_checks_reads_as_no_checks() -> None:
    def no_checks(reply: Any) -> None:
        node(reply)["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None

    assert github.fetch("o/n", "t", lambda *_: changed(no_checks)).pulls[0].checks is None


UNSTARTABLE = {
    "status": "COMPLETED",
    "conclusion": "STARTUP_FAILURE",
    "workflowRun": {"event": "pull_request"},
}


@pytest.mark.parametrize("state", [None, {"state": "SUCCESS"}, {"state": "PENDING"}])
def test_a_workflow_that_could_not_start_reads_as_failed_checks_on_a_pull_request(
    state: dict[str, str] | None,
) -> None:
    def unstartable(reply: Any) -> None:
        head = node(reply)["commits"]["nodes"][0]["commit"]
        head["statusCheckRollup"] = state
        queued = {"status": "QUEUED", "conclusion": None, "workflowRun": None}
        head["checkSuites"] = {"nodes": [queued, UNSTARTABLE]}

    assert github.fetch("o/n", "t", lambda *_: changed(unstartable)).pulls[0].checks == "FAILURE"


def test_a_workflow_that_could_not_start_reads_as_failed_checks_on_the_default_branch() -> None:
    def unstartable(reply: Any) -> None:
        pushed = {**UNSTARTABLE, "workflowRun": {"event": "push"}}
        reply["data"]["repository"]["defaultBranchRef"]["target"]["checkSuites"] = {
            "nodes": [pushed]
        }

    assert github.fetch("o/n", "t", lambda *_: changed(unstartable)).main_checks == "FAILURE"


@pytest.mark.parametrize(
    "run",
    [{"event": "pull_request_target"}, {"event": "workflow_run"}, {"event": "schedule"}, None],
)
def test_a_workflow_the_commit_does_not_define_leaves_the_checks_as_the_rollup_says(
    run: dict[str, str] | None,
) -> None:
    def elsewhere(reply: Any) -> None:
        suite = {**UNSTARTABLE, "workflowRun": run}
        head = node(reply)["commits"]["nodes"][0]["commit"]
        head["statusCheckRollup"] = {"state": "SUCCESS"}
        head["checkSuites"] = {"nodes": [suite]}
        reply["data"]["repository"]["defaultBranchRef"]["target"]["checkSuites"] = {
            "nodes": [suite]
        }

    found = github.fetch("o/n", "t", lambda *_: changed(elsewhere))
    assert (found.main_checks, found.pulls[0].checks) == (None, "SUCCESS")


@pytest.mark.parametrize(
    "suite",
    [
        {"status": "QUEUED", "conclusion": None, "workflowRun": {"event": "push"}},
        {"status": "IN_PROGRESS", "conclusion": None, "workflowRun": {"event": "push"}},
        {"status": "COMPLETED", "conclusion": "SUCCESS", "workflowRun": {"event": "push"}},
        {"status": "COMPLETED", "conclusion": "SKIPPED", "workflowRun": {"event": "push"}},
    ],
)
def test_other_check_suites_leave_the_checks_as_the_rollup_says(suite: dict[str, object]) -> None:
    def suites(reply: Any) -> None:
        reply["data"]["repository"]["defaultBranchRef"]["target"]["checkSuites"] = {
            "nodes": [suite]
        }
        node(reply)["commits"]["nodes"][0]["commit"]["checkSuites"] = {"nodes": [suite]}

    found = github.fetch("o/n", "t", lambda *_: changed(suites))
    assert (found.main_checks, found.pulls[0].checks) == (None, "FAILURE")


def withheld(reply: Any) -> None:
    target = reply["data"]["repository"]["defaultBranchRef"]["target"]
    target["checkSuites"] = {"nodes": [None, None]}
    path = ["repository", "defaultBranchRef", "target", "checkSuites", "nodes"]
    reply["errors"] = [
        {"type": "FORBIDDEN", "path": [*path, index], "message": "private text"} for index in (0, 1)
    ]


def test_check_suites_the_token_may_not_read_leave_the_rest_of_the_answer_readable() -> None:
    found = github.fetch("o/n", "t", lambda *_: changed(withheld))
    assert (found.main, found.main_checks, found.pulls[0].checks) == ("m1", None, "FAILURE")


@pytest.mark.parametrize("container", [None, {"nodes": None}])
@pytest.mark.parametrize("where", ["main", "head"])
def test_a_check_suite_list_withheld_as_a_whole_leaves_the_rest_readable(
    container: object, where: str
) -> None:
    def denied(reply: Any) -> None:
        target = reply["data"]["repository"]["defaultBranchRef"]["target"]
        commit = target if where == "main" else node(reply)["commits"]["nodes"][0]["commit"]
        commit["checkSuites"] = container
        reply["errors"] = [{"type": "FORBIDDEN", "path": ["repository", where, "checkSuites"]}]

    found = github.fetch("o/n", "t", lambda *_: changed(denied))
    assert (found.main, found.main_checks, found.pulls[0].checks) == ("m1", None, "FAILURE")


@pytest.mark.parametrize(
    "error",
    [
        {"type": "FORBIDDEN", "path": ["repository", "open", "nodes", 0], "message": "x"},
        {"type": "NOT_FOUND", "path": ["repository", "defaultBranchRef", "checkSuites"]},
        {"type": "FORBIDDEN", "message": "x"},
        "FORBIDDEN checkSuites",
    ],
)
def test_any_other_error_beside_withheld_check_suites_still_refuses_the_answer(
    error: object,
) -> None:
    def mixed(reply: Any) -> None:
        withheld(reply)
        reply["errors"].append(error)

    with pytest.raises(ValueError, match="it carries errors"):
        github.fetch("o/n", "t", lambda *_: changed(mixed))


def test_an_answer_without_check_suites_is_not_whole() -> None:
    def cut(reply: Any) -> None:
        del node(reply)["commits"]["nodes"][0]["commit"]["checkSuites"]

    with pytest.raises(ValueError, match="unexpected answer from GitHub: KeyError"):
        github.fetch("o/n", "t", lambda *_: changed(cut))


def more(connection: str) -> Callable[[Any], None]:
    def change(reply: Any) -> None:
        node(reply)[connection]["pageInfo"] = {"hasNextPage": True}

    return change


@pytest.mark.parametrize("connection", ["reviewRequests", "latestReviews"])
def test_a_pull_request_with_more_reviews_than_were_read_is_marked(connection: str) -> None:
    snapshot = github.fetch("o/n", "t", lambda *_: changed(more(connection)))
    assert not snapshot.pulls[0].complete
    assert snapshot.pulls[0].requested_cut is (connection == "reviewRequests")
    assert not snapshot.truncated


def test_more_open_pull_requests_than_were_read_is_marked() -> None:
    def change(reply: Any) -> None:
        reply["data"]["repository"]["open"]["pageInfo"] = {"hasNextPage": True}

    snapshot = github.fetch("o/n", "t", lambda *_: changed(change))
    assert snapshot.truncated
    assert snapshot.pulls[0].complete


def errors_beside_data(reply: Any) -> None:
    node(reply)["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
    reply["errors"] = [{"message": "private text", "path": ["statusCheckRollup"]}]


def no_head_commit(reply: Any) -> None:
    node(reply)["commits"]["nodes"] = []


def other_commit(reply: Any) -> None:
    node(reply)["commits"]["nodes"][0]["commit"]["oid"] = "h0"


def unknown_checks(reply: Any) -> None:
    node(reply)["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = {"state": "private text"}


def unknown_main_checks(reply: Any) -> None:
    reply["data"]["repository"]["defaultBranchRef"]["target"]["statusCheckRollup"] = {"state": 1}


def unknown_mergeable(reply: Any) -> None:
    node(reply)["mergeable"] = None


def no_page_state(reply: Any) -> None:
    del node(reply)["latestReviews"]["pageInfo"]


def odd_page_state(reply: Any) -> None:
    reply["data"]["repository"]["open"]["pageInfo"] = {"hasNextPage": None}


def odd_number(reply: Any) -> None:
    node(reply)["number"] = "private text"


def no_repository(reply: Any) -> None:
    reply["data"]["repository"] = None


def no_data(reply: Any) -> None:
    reply["data"] = None
    reply["errors"] = [{"message": "private text"}]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (errors_beside_data, "it carries errors, so nothing was read from it"),
        (no_data, "it carries errors"),
        (no_head_commit, "IndexError"),
        (other_commit, "checks are for another commit"),
        (unknown_checks, "unknown check state"),
        (unknown_main_checks, "unknown check state"),
        (unknown_mergeable, "unknown state"),
        (no_page_state, "KeyError"),
        (odd_page_state, "TypeError"),
        (odd_number, "ValueError"),
        (no_repository, "TypeError"),
    ],
)
def test_an_answer_that_is_not_whole_is_an_error(
    change: Callable[[Any], None], reason: str
) -> None:
    with pytest.raises(ValueError, match="unexpected answer from GitHub: " + reason) as refused:
        github.fetch("owner/name", "secret", lambda *_: changed(change))
    assert "private text" not in str(refused.value)


def test_an_answer_that_is_not_an_object_is_an_error() -> None:
    with pytest.raises(ValueError, match="unexpected answer from GitHub"):
        github.fetch("owner/name", "secret", lambda *_: b"[]")


def test_an_answer_that_is_not_json_counts_as_unreachable() -> None:
    with pytest.raises(github.Unreachable):
        github.fetch("owner/name", "secret", lambda *_: b"<html>")


def test_the_token_follows_the_owner_then_the_default() -> None:
    env = {"GH_TOKEN": "plain", "GH_TOKEN_SOME_ORG": "org_1.2-3"}
    assert github.token_for("some-org/name", env) == "org_1.2-3"
    assert github.token_for("other/name", env) == "plain"
    with pytest.raises(ValueError, match="set GH_TOKEN_OTHER or GH_TOKEN"):
        github.token_for("other/name", {"GH_TOKEN": ""})


@pytest.mark.parametrize("token", ["secret\nX-Injected: 1", "sec ret", "secr\u00e9t", "secret\r"])
def test_a_value_that_cannot_be_a_token_is_refused_by_name_only(token: str) -> None:
    with pytest.raises(ValueError, match="GH_TOKEN_OTHER does not hold a GitHub token") as refused:
        github.token_for("other/name", {"GH_TOKEN_OTHER": token, "GH_TOKEN": "plain"})
    assert "secret" not in str(refused.value) and "secr" not in str(refused.value)


def failing(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    def fail(*_: object, **__: object) -> None:
        raise failure

    monkeypatch.setattr(urllib.request, "urlopen", fail)


@pytest.mark.parametrize(
    ("code", "expected", "message"),
    [
        (401, ValueError, "GitHub refused the query with HTTP 401"),
        (403, ValueError, "GitHub refused the query with HTTP 403"),
        (404, ValueError, "GitHub refused the query with HTTP 404"),
        (502, github.Answered, "GitHub answered HTTP 502"),
    ],
)
def test_post_closes_http_error_without_reading_body(
    monkeypatch: pytest.MonkeyPatch, code: int, expected: type[Exception], message: str
) -> None:
    class Body(io.BytesIO):
        reads = 0
        closes = 0

        def read(self, *_: object) -> bytes:
            self.reads += 1
            return super().read()

        def close(self) -> None:
            self.closes += 1
            super().close()

    body = Body(b"private body")
    failure = urllib.error.HTTPError("u", code, "private reason", Message(), body)
    failing(monkeypatch, failure)
    with pytest.raises(expected) as raised:
        github.post(b"{}", "secret")
    assert type(raised.value) is expected
    assert str(raised.value) == message
    assert body.closed
    assert body.reads == 0
    assert body.closes == 1


def test_post_suppresses_http_error_cleanup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class Body:
        reads = 0
        closes = 0

        def read(self, *_: object) -> bytes:
            self.reads += 1
            return b"private body"

        def close(self) -> None:
            self.closes += 1
            raise RuntimeError("private cleanup canary")

    body = Body()
    failure = urllib.error.HTTPError("u", 401, "private reason", Message(), body)  # type: ignore[arg-type]
    failing(monkeypatch, failure)
    with pytest.raises(ValueError) as raised:
        github.post(b"{}", "secret")
    assert type(raised.value) is ValueError
    assert str(raised.value) == "GitHub refused the query with HTTP 401"
    rendered = "".join(traceback.format_exception(raised.value))
    assert "private cleanup canary" not in rendered
    assert "private reason" not in rendered
    assert "private body" not in rendered
    assert body.reads == 0
    assert body.closes == 1


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (urllib.error.HTTPError("u", 401, "secret", Message(), io.BytesIO()), ValueError),
        (urllib.error.HTTPError("u", 502, "secret", Message(), io.BytesIO()), github.Answered),
        (urllib.error.URLError("secret"), github.Unreachable),
        (TimeoutError("secret"), github.Unreachable),
        (ConnectionResetError("secret"), github.Unreachable),
        (http.client.IncompleteRead(b"secret"), github.Unreachable),
        (http.client.RemoteDisconnected("secret"), github.Unreachable),
        (ValueError("Invalid header value b'bearer secret'"), ValueError),
    ],
)
def test_post_sorts_failures_and_never_repeats_their_text(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, expected: type[Exception]
) -> None:
    failing(monkeypatch, failure)
    with pytest.raises(expected) as raised:
        github.post(b"{}", "secret")
    assert type(raised.value) is expected
    assert "secret" not in str(raised.value)


def test_post_reports_a_body_cut_short_as_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    class Cut(io.BytesIO):
        def read(self, *_: object) -> bytes:
            raise http.client.IncompleteRead(b"{")

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: closing(Cut()))
    with pytest.raises(github.Unreachable, match="IncompleteRead"):
        github.post(b"{}", "secret")


def test_post_limits_reply_size(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = b"x" * github.MAX_REPLY_BYTES
    sizes: list[int | None] = []

    class Response(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            sizes.append(size)
            return super().read(size)

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: closing(Response(reply)))
    assert github.post(b"{}", "secret") == reply
    assert sizes == [github.MAX_REPLY_BYTES + 1]
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_, **__: closing(io.BytesIO(reply + b"x"))
    )
    with pytest.raises(github.Unreachable, match="GitHub reply exceeds 16 MiB"):
        github.post(b"{}", "secret")


def test_post_detects_short_http_response(monkeypatch: pytest.MonkeyPatch) -> None:
    class Socket:
        def makefile(self, *_: object, **__: object) -> io.BytesIO:
            return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 42\r\n\r\n{}")

    response = http.client.HTTPResponse(Socket())  # type: ignore[arg-type]
    response.begin()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: closing(response))
    with pytest.raises(github.Unreachable, match="IncompleteRead"):
        github.post(b"{}", "secret")


def test_post_sends_the_token_as_a_bearer_header(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def open_(
        request: urllib.request.Request, timeout: float
    ) -> AbstractContextManager[io.BytesIO]:
        seen.update(url=request.full_url, auth=request.get_header("Authorization"), limit=timeout)
        return closing(io.BytesIO(b"{}"))

    monkeypatch.setattr(urllib.request, "urlopen", open_)
    assert github.post(b"{}", "secret") == b"{}"
    assert seen == {"url": github.URL, "auth": "bearer secret", "limit": github.TIMEOUT}


def test_poll_reports_one_repo_as_unreachable_and_reads_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "poll.toml"
    config.write_text(
        'dev = "dev"\nreview = "rev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
        '[reviewers]\nlead = ["enki"]\n[repo."o/cut"]\nlead = "lead"\n[repo."o/n"]\nlead = "lead"\n'
    )

    def cut_then_whole(request: urllib.request.Request, timeout: float) -> object:
        payload = json.loads(request.data)  # type: ignore[arg-type]
        asked = payload["variables"]["name"]
        if asked == "cut":
            return closing(io.BytesIO(b"x" * (github.MAX_REPLY_BYTES + 1)))
        if "fragment Checks" in payload["query"]:
            found = {
                k: {
                    "oid": v,
                    "status": None,
                    "statusCheckRollup": {
                        "contexts": {
                            "statusContextCount": 0,
                            "checkRunCount": 1,
                            "checkRunCountsByState": [{"state": "FAILURE", "count": 1}],
                        }
                    },
                }
                for k, v in payload["variables"].items()
                if k not in ("owner", "name")
            }
            return closing(io.BytesIO(json.dumps({"data": {"repository": found}}).encode()))
        reply: Any = copy.deepcopy(REPLY)
        reply["data"]["repository"]["defaultBranchRef"]["target"]["statusCheckRollup"] = {
            "state": "FAILURE"
        }
        return closing(io.BytesIO(json.dumps(reply).encode()))

    monkeypatch.setattr(urllib.request, "urlopen", cut_then_whole)
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    assert main(["poll", "--config", str(config)]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert "GitHub reply exceeds 16 MiB" in str(lines[0])
    assert [(line["status"], line["repo"], line.get("kind")) for line in lines] == [
        ("unreachable", "o/cut", None),
        ("preview", "o/n", "red"),
        ("preview", "o/n", "conflict"),
        ("preview", "o/n", "red-main"),
    ]


def test_the_preview_names_the_reviewer_the_poll_remembers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "poll.toml"
    config.write_text(
        'dev = "dev"\nreview = "rev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
        '[reviewers]\nlead = ["enki", "brigid"]\n[repo."o/n"]\nlead = "lead"\n'
    )
    reply: Any = copy.deepcopy(REPLY)
    node = reply["data"]["repository"]["open"]["nodes"][0]
    node["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
    node["mergeable"] = "MERGEABLE"
    whole = json.dumps(reply).encode()
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: closing(io.BytesIO(whole)))
    state = tmp_path / "state"
    state.mkdir()
    command = ["poll", "--config", str(config), "--state-dir", str(state)]

    def asked() -> list[object]:
        assert main(command) == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        return [line["to"] for line in lines if line["kind"] == "review"]

    assert asked() == [["enki"]]
    remembered = Memory({"o/n": RepoMemory(pulls={node["number"]: Seen(reviewer="brigid")})})
    poll_memory.save(state / poll_memory.NAME, remembered)
    stored = (state / poll_memory.NAME).read_bytes()
    assert asked() == [["brigid"]]
    assert (state / poll_memory.NAME).read_bytes() == stored
    (state / poll_memory.NAME).write_text("{")
    assert main(command) == 1
    assert capsys.readouterr().out == ""


def test_poll_prints_nothing_from_an_answer_with_errors_or_a_bad_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "poll.toml"
    config.write_text(
        'dev = "dev"\nreview = "rev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
        '[repo."o/n"]\nlead = "lead"\nreview = "maintainer"\n[repo."p/m"]\nlead = "lead"\nreview = "maintainer"\n'
    )
    reply: Any = copy.deepcopy(REPLY)
    node = reply["data"]["repository"]["open"]["nodes"][0]
    node["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
    node["mergeable"] = "MERGEABLE"
    whole = json.dumps(reply).encode()
    partial = json.dumps({**reply, "errors": [{"message": "no"}]}).encode()
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    monkeypatch.setenv("GH_TOKEN_P", "sec\nret")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: closing(io.BytesIO(whole)))
    assert main(["poll", "--config", str(config)]) == 1
    first = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["status"], line.get("kind")) for line in first] == [
        ("preview", "maintainer"),
        ("error", None),
    ]
    assert first[1]["error"] == "GH_TOKEN_P does not hold a GitHub token"
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: closing(io.BytesIO(partial)))
    assert main(["poll", "--config", str(config)]) == 1
    printed = capsys.readouterr()
    assert [json.loads(line)["status"] for line in printed.out.splitlines()] == ["error", "error"]
    assert "ret" not in printed.out + printed.err


LISTED_OPEN = {
    "title": "Add a list",
    "body": "text",
    "createdAt": "2026-01-01T00:00:00Z",
    "updatedAt": "2026-01-02T00:00:00Z",
}
LISTED_MERGED = {
    "title": "Ship",
    "body": None,
    "createdAt": "2026-01-01T00:00:00Z",
    "closedAt": "2026-01-02T00:00:00Z",
    "headRefOid": "6" * 40,
    "mergedBy": {"login": "dev"},
}
CLOSED_NODE = {
    "number": 5,
    "title": "Another way",
    "body": None,
    "createdAt": "2026-01-01T00:00:00Z",
    "updatedAt": "2026-01-04T00:00:00Z",
    "closedAt": "2026-01-03T00:00:00Z",
    "headRefOid": "5" * 40,
    "author": {"login": "dev"},
    "timelineItems": {
        "nodes": [
            {"__typename": "IssueComment", "bodyText": "first"},
            {"__typename": "ClosedEvent", "actor": {"login": "closer"}},
            {"__typename": "IssueComment", "bodyText": "Replaced by #7."},
        ]
    },
}


def listing_reply(reply: Any, more_closed: bool = False) -> None:
    node(reply).update(LISTED_OPEN)
    reply["data"]["repository"]["merged"]["nodes"][0].update(LISTED_MERGED)
    reply["data"]["repository"]["closed"] = {
        "pageInfo": {"hasNextPage": more_closed},
        "nodes": [CLOSED_NODE],
    }


def test_the_listing_reads_titles_closed_and_merged_pull_requests() -> None:
    queries: list[str] = []

    def send(body: bytes, token: str) -> bytes:
        query = json.loads(body)["query"]
        if "fragment Checks" not in query:
            queries.append(query)
        return changed(lambda reply: listing_reply(reply, more_closed=True))

    found = github.fetch("o/n", "secret", send, listing=True)
    assert len(queries) == 1
    assert "closed: pullRequests(states: CLOSED, first: 30" in queries[0]
    assert " body " not in queries[0]
    assert found.has_listing
    assert found.pulls[0].listed == Listed(
        "Add a list", "text", "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"
    )
    assert found.merges[0].listed == Listed(
        "Ship",
        None,
        "2026-01-01T00:00:00Z",
        "2026-01-03T00:00:00Z",
        head="6" * 40,
        closed="2026-01-02T00:00:00Z",
        merged_by="dev",
    )
    assert found.closed == (
        Closed(
            5,
            "dev",
            Listed(
                "Another way",
                None,
                "2026-01-01T00:00:00Z",
                "2026-01-04T00:00:00Z",
                head="5" * 40,
                closed="2026-01-03T00:00:00Z",
                closed_by="closer",
                comment="Replaced by #7.",
            ),
        ),
    )
    assert (found.closed_cut_at, found.merged_cut_at) == ("2026-01-04T00:00:00Z", None)


def test_a_listing_with_a_label_asks_for_descriptions() -> None:
    queries: list[str] = []

    def send(body: bytes, token: str) -> bytes:
        queries.append(json.loads(body)["query"])
        return changed(listing_reply)

    found = github.fetch("o/n", "secret", send, label="Pat", listing=True)
    assert found.has_listing
    assert "isDraft headRefOid mergeable title body createdAt" in queries[0]
    assert "nodes { number body mergedAt" in queries[0]


def test_a_failed_listing_falls_back_to_the_ordinary_read_inside_the_deadline() -> None:
    queries: list[str] = []

    def send(body: bytes, token: str) -> bytes:
        query = json.loads(body)["query"]
        if "fragment Checks" not in query:
            queries.append(query)
        if "closed:" in query:
            return b'{"errors": [{"message": "refused fixture field"}]}'
        return json.dumps(REPLY).encode()

    found = github.fetch("o/n", "secret", send, label="Pat", listing=True)
    assert ["closed:" in q for q in queries] == [True, False]
    assert "number body mergedAt" not in queries[1]
    assert not found.has_listing
    assert found.pulls[0].listed is None
    queries.clear()
    with pytest.raises(ReadDeadline):
        github.fetch("o/n", "secret", send, expired=lambda: True, listing=True)
    assert len(queries) == 1


def test_a_listing_with_an_unexpected_value_is_not_used() -> None:
    def odd(reply: Any) -> None:
        listing_reply(reply)
        node(reply)["createdAt"] = 7

    def send(body: bytes, token: str) -> bytes:
        if "closed:" in json.loads(body)["query"]:
            return changed(odd)
        return json.dumps(REPLY).encode()

    found = github.fetch("o/n", "secret", send, listing=True)
    assert not found.has_listing
    assert found.pulls[0].number == 7


@pytest.mark.parametrize("kind", ["open", "closed", "merged"])
def test_a_missing_description_does_not_cost_the_listing(kind: str) -> None:
    def send(body: bytes, token: str) -> bytes:
        def change(reply: Any) -> None:
            listing_reply(reply)
            reply["data"]["repository"][kind]["nodes"][0]["body"] = None
            reply["errors"] = [{"path": ["repository", kind, "nodes", 0, "body"]}]

        return changed(change)

    found = github.fetch("o/n", "secret", send, label="Pat", listing=True)
    assert found.has_listing


def release_node(tag: str, **changes: object) -> dict[str, object]:
    return {
        "tagName": tag,
        "publishedAt": "2026-01-02T00:00:00Z",
        "isDraft": False,
        "isPrerelease": False,
        "tagCommit": {"oid": "a" * 40},
        **changes,
    }


def with_releases(*nodes: object) -> Callable[[Any], None]:
    def change(reply: Any) -> None:
        listing_reply(reply)
        reply["data"]["repository"]["releases"] = {"nodes": list(nodes)}

    return change


def test_the_listing_reads_published_releases_and_leaves_out_drafts() -> None:
    nodes = (
        release_node("v2-rc", isPrerelease=True),
        release_node("v2", isDraft=True, publishedAt=None),
        release_node("go/v1.1"),
        release_node("v1", tagCommit=None),
    )
    found = github.fetch(
        "o/n", "secret", lambda *_: changed(with_releases(*nodes)), label="Pat", listing=True
    )
    assert found.releases == (
        Release("v2-rc", "a" * 40, "2026-01-02T00:00:00Z", prerelease=True),
        Release("go/v1.1", "a" * 40, "2026-01-02T00:00:00Z"),
        Release("v1", None, "2026-01-02T00:00:00Z"),
    )


@pytest.mark.parametrize(
    "node",
    [
        pytest.param(None, id="missing release"),
        pytest.param(release_node(""), id="empty tag"),
        pytest.param(release_node("v1", publishedAt="yesterday"), id="odd time"),
    ],
)
def test_an_odd_release_leaves_the_releases_unknown_and_the_listing_whole(node: object) -> None:
    found = github.fetch(
        "o/n",
        "secret",
        lambda *_: changed(with_releases(release_node("v2"), node)),
        listing=True,
    )
    assert found.releases is None
    assert found.has_listing


def test_a_fault_in_the_releases_costs_one_more_query_and_not_the_listing() -> None:
    asked: list[bool] = []

    def send(body: bytes, token: str) -> bytes:
        query = json.loads(body)["query"]
        if "fragment Checks" in query:
            return changed(listing_reply)
        asked.append("releases(" in query)
        if "releases(" in query:
            return json.dumps(
                {
                    "data": {"repository": None},
                    "errors": [{"path": ["repository", "releases"], "message": "no answer"}],
                }
            ).encode()
        return changed(listing_reply)

    found = github.fetch("o/n", "secret", send, label="Pat", listing=True)
    assert asked == [True, False]
    assert found.releases is None
    assert found.has_listing
    assert found.pulls[0].number == 7


def test_an_unreachable_listing_costs_no_more_attempts_than_before() -> None:
    queries: list[str] = []

    def send(body: bytes, token: str) -> bytes:
        queries.append(json.loads(body)["query"])
        raise github.Unreachable("GitHub is unreachable: TimeoutError")

    with pytest.raises(github.Unreachable):
        github.fetch("o/n", "secret", send, label="Pat", listing=True)
    assert [("closed:" in q, " body " in q) for q in queries] == [(True, True)]


@pytest.mark.parametrize(("label", "attempts"), [(None, 1), ("Pat", 1)])
def test_an_outage_costs_the_attempts_it_cost_before(label: str | None, attempts: int) -> None:
    def send(body: bytes, token: str) -> bytes:
        raise github.Unreachable("GitHub is unreachable: TimeoutError")

    asked: list[bytes] = []

    def counted(body: bytes, token: str) -> bytes:
        asked.append(body)
        return send(body, token)

    with pytest.raises(github.Unreachable):
        github.fetch("o/n", "secret", counted, label=label)
    before = len(asked)
    asked.clear()
    with pytest.raises(github.Unreachable):
        github.fetch("o/n", "secret", counted, label=label, listing=True)
    assert (before, len(asked)) == (attempts, attempts)


def test_each_listing_anchor_occurs_once_in_its_query() -> None:
    assert github.QUERY.count(github.OPEN_NODE) == 1
    assert github.QUERY.count(github.MERGED_NODE) == 1
    assert github.EARLIER.count(github.MERGED_NODE) == 1
    listing = github.widened(github.QUERY, github.Level("Pat", True))
    assert listing.count("closed: pullRequests") == 1
    assert "closed:" not in github.widened(github.EARLIER, github.Level("Pat", True))


@pytest.mark.parametrize(
    ("field", "value"), [("mergedAt", "yesterday"), ("headRefOid", "not-a-commit")]
)
def test_an_odd_merged_value_is_kept_out_of_the_listing(field: str, value: str) -> None:
    def send(body: bytes, token: str) -> bytes:
        def change(reply: Any) -> None:
            listing_reply(reply)
            reply["data"]["repository"]["merged"]["nodes"][0][field] = value

        return changed(change)

    found = github.fetch("o/n", "secret", send, listing=True)
    if field == "mergedAt":
        assert not found.has_listing
    else:
        assert found.merges[0].listed is not None
        assert found.merges[0].listed.head is None


MAIN_ROLLUP = ["repository", "defaultBranchRef", "target", "statusCheckRollup"]
HEAD_ROLLUP = [
    "repository",
    "open",
    "nodes",
    0,
    "commits",
    "nodes",
    0,
    "commit",
    "statusCheckRollup",
]


def refused(*paths: Sequence[object], message: str = "private text") -> Callable[[Any], None]:
    def refuse(reply: Any) -> None:
        reply["data"]["repository"]["defaultBranchRef"]["target"]["statusCheckRollup"] = None
        head = node(reply)["commits"]["nodes"][0]["commit"]
        head["statusCheckRollup"] = None
        reply["errors"] = [{"type": "FORBIDDEN", "path": p, "message": message} for p in paths]

    return refuse


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ([MAIN_ROLLUP], ("WITHHELD", None)),
        ([HEAD_ROLLUP], (None, "WITHHELD")),
        ([MAIN_ROLLUP, HEAD_ROLLUP], ("WITHHELD", "WITHHELD")),
        ([MAIN_ROLLUP, MAIN_ROLLUP], ("WITHHELD", None)),
    ],
)
def test_a_check_state_the_token_may_not_read_is_unknown_for_that_commit_only(
    paths: list[list[Any]], expected: tuple[str | None, str | None]
) -> None:
    found = github.fetch("o/n", "t", lambda *_: changed(refused(*paths)))
    assert (found.main, found.main_checks, found.pulls[0].checks) == ("m1", *expected)
    assert (found.pulls[0].mergeable, found.merges[0].number) == ("CONFLICTING", 6)


def test_a_commit_whose_check_state_was_not_refused_keeps_what_null_means() -> None:
    found = github.fetch("o/n", "t", lambda *_: changed(refused(HEAD_ROLLUP)))
    assert found.main_checks is None


def test_the_unknown_state_is_counted_per_commit() -> None:
    both = github.fetch("o/n", "t", lambda *_: changed(refused(MAIN_ROLLUP, HEAD_ROLLUP)))
    one = github.fetch("o/n", "t", lambda *_: changed(refused(HEAD_ROLLUP)))
    plain = github.fetch("o/n", "t", lambda *_: changed(lambda reply: None))
    assert (both.withheld_commits, one.withheld_commits, plain.withheld_commits) == (2, 1, 0)


def test_a_refused_check_state_is_still_a_failure_when_a_check_suite_could_not_start() -> None:
    def broken(reply: Any) -> None:
        refused(MAIN_ROLLUP, HEAD_ROLLUP)(reply)
        suite = {**UNSTARTABLE, "workflowRun": {"event": "push"}}
        reply["data"]["repository"]["defaultBranchRef"]["target"]["checkSuites"] = {
            "nodes": [suite]
        }
        node(reply)["commits"]["nodes"][0]["commit"]["checkSuites"] = {"nodes": [suite]}

    found = github.fetch("o/n", "t", lambda *_: changed(broken))
    assert (found.main_checks, found.pulls[0].checks) == ("FAILURE", "FAILURE")


def test_a_refused_check_state_beside_withheld_check_suites_is_unknown() -> None:
    def both(reply: Any) -> None:
        refused(MAIN_ROLLUP)(reply)
        reply["data"]["repository"]["defaultBranchRef"]["target"]["checkSuites"] = None
        reply["errors"].append({"type": "FORBIDDEN", "path": ["repository", "main", "checkSuites"]})

    found = github.fetch("o/n", "t", lambda *_: changed(both))
    assert (found.main_checks, found.pulls[0].checks) == ("WITHHELD", None)


def test_the_updates_read_takes_a_refused_check_state_the_same_way() -> None:
    def refusing(reply: Any) -> None:
        refused(HEAD_ROLLUP)(reply)
        node(reply).update(UPDATE)

    found = github.fetch_with_updates("o/n", "t", lambda *_: changed(refusing))
    assert found.pulls[0].checks == "WITHHELD"


@pytest.mark.parametrize(
    "error",
    [
        {"type": "FORBIDDEN", "path": [*MAIN_ROLLUP[:-1], "oid"]},
        {"type": "FORBIDDEN", "path": [*HEAD_ROLLUP[:-1], "oid"]},
        {"type": "FORBIDDEN", "path": ["repository", "open", "nodes", 0, "reviewRequests"]},
        {"type": "NOT_FOUND", "path": MAIN_ROLLUP},
        {"type": "NOT_FOUND", "path": HEAD_ROLLUP},
        {"type": "FORBIDDEN", "path": [*HEAD_ROLLUP[:3], 1, *HEAD_ROLLUP[4:]]},
        {"type": "FORBIDDEN", "path": [*HEAD_ROLLUP[:3], -1, *HEAD_ROLLUP[4:]]},
        {"type": "FORBIDDEN", "path": [*HEAD_ROLLUP[:3], False, *HEAD_ROLLUP[4:]]},
        {"type": "FORBIDDEN", "path": [*HEAD_ROLLUP[:3], "0", *HEAD_ROLLUP[4:]]},
        {"type": "FORBIDDEN", "path": [*HEAD_ROLLUP[:6], 1, *HEAD_ROLLUP[7:]]},
        {"type": "FORBIDDEN", "path": [*HEAD_ROLLUP[:6], False, *HEAD_ROLLUP[7:]]},
        {"type": "FORBIDDEN", "path": [*MAIN_ROLLUP, "state"]},
        {"type": "FORBIDDEN", "path": ["repository", "statusCheckRollup"]},
        {"type": "FORBIDDEN", "path": ["repository", "merged", "nodes", 0, "statusCheckRollup"]},
        {"type": "FORBIDDEN", "path": [*MAIN_ROLLUP[1:]]},
        {"type": "FORBIDDEN", "path": "statusCheckRollup"},
        {"type": "FORBIDDEN", "path": None},
        {"type": "FORBIDDEN"},
        {"path": MAIN_ROLLUP},
        {"type": "forbidden", "path": MAIN_ROLLUP},
        "FORBIDDEN statusCheckRollup",
        None,
    ],
)
def test_any_other_error_beside_a_refused_check_state_still_refuses_the_answer(
    error: object,
) -> None:
    def mixed(reply: Any) -> None:
        refused(MAIN_ROLLUP)(reply)
        reply["errors"].append(error)

    with pytest.raises(ValueError, match="unexpected answer from GitHub"):
        github.fetch("o/n", "t", lambda *_: changed(mixed))


@pytest.mark.parametrize("path", [MAIN_ROLLUP, HEAD_ROLLUP])
def test_a_refusal_for_a_check_state_that_came_with_a_value_refuses_the_answer(
    path: list[object],
) -> None:
    def valued(reply: Any) -> None:
        reply["errors"] = [{"type": "FORBIDDEN", "path": path}]
        target = reply["data"]["repository"]["defaultBranchRef"]["target"]
        target["statusCheckRollup"] = {"state": "SUCCESS"}

    with pytest.raises(ValueError, match="a withheld check state came with a value"):
        github.fetch("o/n", "t", lambda *_: changed(valued))


@pytest.mark.parametrize("where", ["no-open", "empty-open", "null-node"])
def test_a_refusal_naming_a_commit_that_is_not_in_the_answer_refuses_it(where: str) -> None:
    def elsewhere(reply: Any) -> None:
        refused(HEAD_ROLLUP)(reply)
        opened = reply["data"]["repository"]["open"]
        if where == "empty-open":
            opened["nodes"] = []
        elif where == "null-node":
            opened["nodes"] = [None]
        else:
            del reply["data"]["repository"]["open"]

    with pytest.raises(ValueError, match="unexpected answer from GitHub"):
        github.fetch("o/n", "t", lambda *_: changed(elsewhere))


def test_a_refused_check_state_names_nothing_of_what_github_said() -> None:
    def leaky(reply: Any) -> None:
        refused(MAIN_ROLLUP, message="secret-token-text")(reply)
        reply["errors"].append({"type": "FORBIDDEN", "path": "secret-token-text"})

    with pytest.raises(ValueError, match="unexpected answer") as exc:
        github.fetch("o/n", "t", lambda *_: changed(leaky))
    assert "secret-token-text" not in str(exc.value)


def test_a_repository_is_not_changed_by_marking_its_refused_commits() -> None:
    reply = copy.deepcopy(REPLY)
    refused(MAIN_ROLLUP, HEAD_ROLLUP)(reply)
    before = copy.deepcopy(reply)
    github.repository(reply, github.first_page)
    assert reply == before


def test_commits_since_a_release_are_those_the_branch_has_beyond_it() -> None:
    asked: list[dict[str, Any]] = []

    def send(body: bytes, token: str) -> bytes:
        asked.append(json.loads(body)["variables"])
        branch = {"target": {"oid": "b" * 40}, "compare": {"behindBy": 12}}
        return json.dumps({"data": {"repository": {"defaultBranchRef": branch}}}).encode()

    assert github.commits_since("o/n", "a" * 40, "t", send) == ("b" * 40, 12)
    assert asked == [{"owner": "o", "name": "n", "release": "a" * 40}]


@pytest.mark.parametrize(
    "branch",
    [
        pytest.param(None, id="no default branch"),
        pytest.param({"target": {"oid": "b" * 40}, "compare": None}, id="unknown release"),
        pytest.param({"target": {"oid": "b" * 40}, "compare": {"behindBy": True}}, id="no count"),
        pytest.param({"target": {"oid": "main"}, "compare": {"behindBy": 1}}, id="no commit"),
    ],
)
def test_a_count_github_does_not_give_is_an_error(branch: object) -> None:
    answer = json.dumps({"data": {"repository": {"defaultBranchRef": branch}}}).encode()
    with pytest.raises(ValueError, match="unexpected answer"):
        github.commits_since("o/n", "a" * 40, "t", lambda body, token: answer)


def test_releases_can_be_read_by_themselves() -> None:
    nodes = [
        {
            "tagName": "v1",
            "publishedAt": "2026-01-01T00:00:00Z",
            "isDraft": False,
            "isPrerelease": False,
            "tagCommit": {"oid": "a" * 40},
        }
    ]
    answer = json.dumps({"data": {"repository": {"releases": {"nodes": nodes}}}}).encode()
    assert github.fetch_releases("o/n", "t", lambda body, token: answer) == (
        Release("v1", "a" * 40, "2026-01-01T00:00:00Z"),
    )
