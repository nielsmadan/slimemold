import json
import subprocess
from dataclasses import replace
from unittest.mock import Mock

import pytest

from slimemold import attempt_merges
from slimemold.attempt_finish import PullRequests, Task
from slimemold.attempt_merges import observe_merged
from slimemold.poll import Repo, Settings

PULL = "https://github.com/example/project/pull/12"
NEXT = "https://github.com/example/project/pull/13"
OID = "a" * 40
OTHER_OID = "b" * 40
TASK = Task("a" * 32, "project", "work", "lead")
SETTINGS = Settings(
    "dev",
    None,
    "maintainer",
    "alerts",
    {},
    (
        Repo("Example/Project", "lead", (), "author", ()),
        Repo("example/sibling", "lead", (), "author", ()),
    ),
)


def merged(url: str, oid: str = OID) -> dict[str, object]:
    return {"url": url, "state": "MERGED", "mergeCommit": {"oid": oid}}


def answer(payload: object) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(("gh",), 0, json.dumps(payload).encode())


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> Mock:
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    return run


def test_observes_each_exact_merge_commit_with_one_budget(
    gh: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh.side_effect = [
        answer(
            {**merged(PULL.replace("example/project", "Example/Project")), "headRefOid": OTHER_OID}
        ),
        answer(merged(NEXT, OTHER_OID)),
    ]
    monkeypatch.setattr(attempt_merges, "monotonic", Mock(side_effect=[50, 50.5, 53]))
    monkeypatch.setattr(attempt_merges, "OBSERVATION_TIMEOUT", 10)
    monkeypatch.setenv("GH_HOST", "elsewhere.example")

    assert observe_merged(TASK, (NEXT, PULL), SETTINGS) == PullRequests(
        frozenset((PULL, NEXT)), {PULL: OID, NEXT: OTHER_OID}
    )
    assert [entry.args[0] for entry in gh.call_args_list] == [
        (
            "gh",
            "pr",
            "view",
            "12",
            "--repo",
            "github.com/example/project",
            "--json",
            "url,state,mergeCommit",
        ),
        (
            "gh",
            "pr",
            "view",
            "13",
            "--repo",
            "github.com/example/project",
            "--json",
            "url,state,mergeCommit",
        ),
    ]
    assert [entry.kwargs["timeout"] for entry in gh.call_args_list] == [9.5, 7]
    assert all(
        entry.kwargs["env"]["GH_PROMPT_DISABLED"] == "1"
        and entry.kwargs["stdin"] == subprocess.DEVNULL
        for entry in gh.call_args_list
    )


@pytest.mark.parametrize(
    ("required", "lead", "message"),
    [
        ((), "lead", "nonempty set"),
        ((PULL, PULL), "lead", "distinct pull requests"),
        ((PULL + "/",), "lead", "canonical pull request URL"),
        ((PULL.replace("example", "Example"),), "lead", "canonical pull request URL"),
        ((PULL.replace("github.com", "elsewhere.example"),), "lead", "expected https://github.com"),
        ((PULL, NEXT.replace("project", "sibling")), "lead", "not the repository of this attempt"),
        ((PULL.replace("example", "unwatched"),), "lead", "not a repository the poll watches"),
        ((PULL,), "other-lead", "not the repository of this attempt"),
    ],
)
def test_refuses_bad_scope_before_any_github_read(
    required: tuple[str, ...], lead: str, message: str, gh: Mock
) -> None:
    with pytest.raises(ValueError, match=message):
        observe_merged(replace(TASK, lead=lead), required, SETTINGS)
    gh.assert_not_called()


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (None, "unreadable pull request observation"),
        ({"state": "MERGED", "mergeCommit": {"oid": OID}}, "unreadable pull request observation"),
        ({**merged(NEXT), "url": 13}, "unreadable pull request observation"),
        (merged(NEXT.replace("project", "renamed")), "different pull request"),
        (merged(NEXT.replace("example", "new-owner")), "different pull request"),
        (merged(NEXT.replace("13", "14")), "different pull request"),
        ({**merged(NEXT), "state": "OPEN"}, "not confirmed the pull request merged"),
        ({**merged(NEXT), "state": "CLOSED"}, "not confirmed the pull request merged"),
        ({"url": NEXT, "state": "MERGED", "headRefOid": OID}, "no verified merge commit"),
        ({**merged(NEXT), "mergeCommit": None}, "no verified merge commit"),
        ({**merged(NEXT), "mergeCommit": {"oid": [OID]}}, "no verified merge commit"),
        (merged(NEXT, "abc123"), "no verified merge commit"),
        (merged(NEXT, "0" * 40), "no verified merge commit"),
    ],
)
def test_one_missing_observation_refuses_the_whole_set(
    reply: object, message: str, gh: Mock
) -> None:
    gh.side_effect = [answer(merged(PULL)), answer(reply)]
    with pytest.raises(ValueError, match=message):
        observe_merged(TASK, (PULL, NEXT), SETTINGS)
    assert gh.call_count == 2


@pytest.mark.parametrize("data", [b"", b"{", b"\xff", b"[" * 1500 + b"]" * 1500])
def test_unreadable_output_is_not_merge_evidence(data: bytes, gh: Mock) -> None:
    gh.return_value = subprocess.CompletedProcess(("gh",), 0, data)
    with pytest.raises(ValueError, match="unreadable pull request observation"):
        observe_merged(TASK, (PULL,), SETTINGS)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (FileNotFoundError(), "could not run gh; check that it is available on PATH"),
        (subprocess.CalledProcessError(1, ("gh",), stderr=b"dependency details"), r"\(exit 1\)"),
        (subprocess.TimeoutExpired(("gh",), 1), "timed out"),
    ],
)
def test_failed_read_cannot_supply_a_merge_commit_and_can_be_retried(
    error: Exception, message: str, gh: Mock
) -> None:
    gh.side_effect = [error, answer(merged(PULL))]
    with pytest.raises(ValueError, match=rf"^{PULL}: .*{message}$"):
        observe_merged(TASK, (PULL,), SETTINGS)
    assert observe_merged(TASK, (PULL,), SETTINGS) == PullRequests(frozenset((PULL,)), {PULL: OID})


def test_stops_before_another_read_when_the_budget_is_spent(
    gh: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh.return_value = answer(merged(PULL))
    monkeypatch.setattr(attempt_merges, "monotonic", Mock(side_effect=[10, 11, 40]))
    with pytest.raises(ValueError, match="pull/13: GitHub merge observation timed out"):
        observe_merged(TASK, (PULL, NEXT), SETTINGS)
    assert [entry.args[0][3] for entry in gh.call_args_list] == ["12"]
