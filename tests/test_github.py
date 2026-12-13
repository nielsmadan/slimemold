import io
import json
import urllib.error
import urllib.request
from contextlib import AbstractContextManager, closing
from email.message import Message

import pytest

from slimemold import github
from slimemold.poll import Merge, Pull, Review

NODE = {
    "number": 7,
    "isDraft": False,
    "headRefOid": "h1",
    "mergeable": "CONFLICTING",
    "author": {"login": "dev"},
    "reviewRequests": {
        "nodes": [{"requestedReviewer": {"login": "niels"}}, {"requestedReviewer": {}}]
    },
    "latestReviews": {
        "nodes": [
            {"state": "APPROVED", "author": {"login": "rev"}, "commit": {"oid": "h0"}},
            {"state": "COMMENTED", "author": None, "commit": None},
        ]
    },
    "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]},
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
            "open": {"nodes": [NODE]},
            "merged": {
                "nodes": [{"number": 6, "mergedAt": "2026-01-02T00:00:00Z", "author": None}]
            },
        }
    }
}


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
        ),
    )


@pytest.mark.parametrize(
    "reply",
    [
        {"data": None, "errors": [{"message": "no"}]},
        {"data": {"repository": None}},
        [],
        {"data": {"repository": {**REPLY["data"]["repository"], "open": {"nodes": [{}]}}}},
    ],
)
def test_an_unexpected_answer_is_an_error(reply: object) -> None:
    with pytest.raises(ValueError, match="unexpected answer from GitHub"):
        github.fetch("owner/name", "secret", lambda *_: json.dumps(reply).encode())


def test_an_answer_that_is_not_json_counts_as_unreachable() -> None:
    with pytest.raises(github.Unreachable):
        github.fetch("owner/name", "secret", lambda *_: b"<html>")


def test_the_token_follows_the_owner_then_the_default() -> None:
    env = {"GH_TOKEN": "plain", "GH_TOKEN_SOME_ORG": "org"}
    assert github.token_for("some-org/name", env) == "org"
    assert github.token_for("other/name", env) == "plain"
    with pytest.raises(ValueError, match="set GH_TOKEN_OTHER or GH_TOKEN") as refused:
        github.token_for("other/name", {"GH_TOKEN": ""})
    assert "plain" not in str(refused.value)


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (urllib.error.HTTPError("u", 401, "no", Message(), None), ValueError),
        (urllib.error.HTTPError("u", 502, "bad", Message(), None), github.Unreachable),
        (urllib.error.URLError("down"), github.Unreachable),
        (TimeoutError(), github.Unreachable),
    ],
)
def test_post_sorts_failures_into_refused_and_unreachable(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, expected: type[Exception]
) -> None:
    def fail(request: object, timeout: float) -> None:
        raise failure

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(expected) as raised:
        github.post(b"{}", "secret")
    assert "secret" not in str(raised.value)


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
