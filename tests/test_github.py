import copy
import http.client
import io
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import AbstractContextManager, closing
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from slimemold import github
from slimemold.cli import main
from slimemold.poll import Merge, Pull, Review

WHOLE = {"hasNextPage": False}
NODE = {
    "number": 7,
    "isDraft": False,
    "headRefOid": "h1",
    "mergeable": "CONFLICTING",
    "author": {"login": "dev"},
    "reviewRequests": {
        "pageInfo": WHOLE,
        "nodes": [{"requestedReviewer": {"login": "niels"}}, {"requestedReviewer": {}}],
    },
    "latestReviews": {
        "pageInfo": WHOLE,
        "nodes": [
            {"state": "APPROVED", "author": {"login": "rev"}, "commit": {"oid": "h0"}},
            {"state": "COMMENTED", "author": None, "commit": None},
        ],
    },
    "commits": {"nodes": [{"commit": {"oid": "h1", "statusCheckRollup": {"state": "FAILURE"}}}]},
}
REPLY = {
    "data": {
        "repository": {
            "defaultBranchRef": {
                "target": {
                    "oid": "m1",
                    "statusCheckRollup": None,
                    "associatedPullRequests": {"nodes": [{"number": 6}]},
                }
            },
            "open": {"pageInfo": WHOLE, "nodes": [NODE]},
            "merged": {
                "nodes": [{"number": 6, "mergedAt": "2026-01-02T00:00:00Z", "author": None}]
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
        ({"owner": "owner", "name": "name"}, "secret")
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
            frozenset({"niels"}),
            (Review("rev", "APPROVED", "h0"), Review("", "COMMENTED", None)),
            complete=True,
        ),
    )


def test_a_head_without_checks_reads_as_no_checks() -> None:
    def no_checks(reply: Any) -> None:
        node(reply)["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None

    assert github.fetch("o/n", "t", lambda *_: changed(no_checks)).pulls[0].checks is None


def more(connection: str) -> Callable[[Any], None]:
    def change(reply: Any) -> None:
        node(reply)[connection]["pageInfo"] = {"hasNextPage": True}

    return change


@pytest.mark.parametrize("connection", ["reviewRequests", "latestReviews"])
def test_a_pull_request_with_more_reviews_than_were_read_is_marked(connection: str) -> None:
    snapshot = github.fetch("o/n", "t", lambda *_: changed(more(connection)))
    assert not snapshot.pulls[0].complete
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
    def fail(request: object, timeout: float) -> None:
        raise failure

    monkeypatch.setattr(urllib.request, "urlopen", fail)


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (urllib.error.HTTPError("u", 401, "secret", Message(), None), ValueError),
        (urllib.error.HTTPError("u", 502, "secret", Message(), None), github.Unreachable),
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
        'dev = "dev"\nreview = "rev"\nniels = "niels"\nalerts_room = "alerts"\n'
        '[reviewers]\nlead = ["enki"]\n[repo."o/cut"]\nlead = "lead"\n[repo."o/n"]\nlead = "lead"\n'
    )

    def cut_then_whole(request: urllib.request.Request, timeout: float) -> object:
        asked = json.loads(request.data)["variables"]["name"]  # type: ignore[arg-type]
        if asked == "cut":
            raise http.client.IncompleteRead(b"{")
        reply: Any = copy.deepcopy(REPLY)
        reply["data"]["repository"]["defaultBranchRef"]["target"]["statusCheckRollup"] = {
            "state": "FAILURE"
        }
        return closing(io.BytesIO(json.dumps(reply).encode()))

    monkeypatch.setattr(urllib.request, "urlopen", cut_then_whole)
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    assert main(["poll", "--config", str(config)]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["status"], line["repo"], line.get("kind")) for line in lines] == [
        ("unreachable", "o/cut", None),
        ("preview", "o/n", "red"),
        ("preview", "o/n", "conflict"),
        ("preview", "o/n", "red-main"),
    ]


def test_poll_prints_nothing_from_an_answer_with_errors_or_a_bad_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "poll.toml"
    config.write_text(
        'dev = "dev"\nreview = "rev"\nniels = "niels"\nalerts_room = "alerts"\n'
        '[repo."o/n"]\nlead = "lead"\nreview = "niels"\n[repo."p/n"]\nlead = "lead"\nreview = "niels"\n'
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
        ("preview", "niels"),
        ("error", None),
    ]
    assert first[1]["error"] == "GH_TOKEN_P does not hold a GitHub token"
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: closing(io.BytesIO(partial)))
    assert main(["poll", "--config", str(config)]) == 1
    printed = capsys.readouterr()
    assert [json.loads(line)["status"] for line in printed.out.splitlines()] == ["error", "error"]
    assert "ret" not in printed.out + printed.err
