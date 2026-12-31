from dataclasses import replace
from pathlib import Path

import pytest

from fixtures.cleanup_fixture import SLUG, GitHub, pull
from slimemold.diagnostics.cleanup_git import Keep, Link, Worktree
from slimemold.diagnostics.cleanup_github import (
    PAGES,
    Branch,
    Finished,
    Pull,
    finished,
    judge_branch,
)

HEAD, OTHER, MERGE = "a" * 40, "b" * 40, "c" * 40
TREE = Worktree(Link(Path("/c"), Path("/c/.git/worktrees/t"), (1, 1)), HEAD, "task", SLUG, SLUG)
MERGED = Pull(1, "MERGED", HEAD, SLUG, MERGE)
CLOSED = Pull(2, "CLOSED", HEAD, SLUG, None)


@pytest.mark.parametrize(
    ("pulls", "expected"),
    [
        pytest.param((MERGED,), Finished(1, "MERGED"), id="merged"),
        pytest.param((CLOSED,), Finished(2, "CLOSED"), id="closed"),
        pytest.param((CLOSED, MERGED), Finished(1, "MERGED"), id="both"),
    ],
)
def test_finished_branch(pulls: tuple[Pull, ...], expected: Finished) -> None:
    assert judge_branch(Branch(SLUG, "main", HEAD, pulls), TREE) == expected


@pytest.mark.parametrize(
    ("found", "reason"),
    [
        pytest.param(Branch(SLUG, "main", HEAD, ()), "no_finished_pull_request", id="none"),
        pytest.param(Branch(SLUG, "task", HEAD, (MERGED,)), "default_branch", id="default"),
        pytest.param(
            Branch(SLUG, "main", HEAD, (MERGED, replace(MERGED, state="OPEN"))),
            "open_pull_request",
            id="open",
        ),
        pytest.param(
            Branch(SLUG, "main", HEAD, (replace(MERGED, head=OTHER),)),
            "head_differs_from_pull_request",
            id="other-head",
        ),
        pytest.param(
            Branch(SLUG, "main", HEAD, (replace(MERGED, source="someone/widget"),)),
            "no_finished_pull_request",
            id="other-repository",
        ),
        pytest.param(
            Branch(SLUG, "main", HEAD, (replace(MERGED, state="QUEUED"),)),
            "no_finished_pull_request",
            id="unknown-state",
        ),
        pytest.param(
            Branch(SLUG, "main", None, (MERGED,)), "merged_pr_commit_unverified", id="merged-gone"
        ),
        pytest.param(
            Branch(SLUG, "main", None, (CLOSED,)), "closed_pr_commit_unverified", id="closed-gone"
        ),
    ],
)
def test_branch_that_is_not_finished(found: Branch, reason: str) -> None:
    with pytest.raises(Keep, match=f"^{reason}$"):
        judge_branch(found, TREE)


DETACHED = replace(TREE, branch=None)


def github(**more: object) -> GitHub:
    merged = pull(7, "MERGED", "other", OTHER, mergeCommit={"oid": HEAD})
    return replace(GitHub(pulls=[merged], commits={HEAD}), **more)  # type: ignore[arg-type]


def test_detached_merge_commit_is_finished() -> None:
    assert finished(DETACHED, github().client()) == Finished(7, "MERGED")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param({"commits": set()}, "detached_head_unverified", id="unknown-commit"),
        pytest.param({"pulls": []}, "detached_head_unverified", id="no-pull-request"),
        pytest.param({"compared": "ahead"}, "detached_head_unverified", id="ahead-of-default"),
        pytest.param({"compared": "diverged"}, "detached_head_unverified", id="diverged"),
        pytest.param({"open_pages": [[OTHER], [HEAD]]}, "open_pull_request", id="open-on-page-2"),
        pytest.param({"open_pages": [[]] * (PAGES + 1)}, "github_unavailable", id="too-many-pages"),
        pytest.param({"more_pulls": True}, "github_unavailable", id="more-pull-requests"),
    ],
)
def test_detached_commit_that_is_not_finished(change: dict[str, object], reason: str) -> None:
    with pytest.raises(Keep, match=f"^{reason}$"):
        finished(DETACHED, github(**change).client())


def test_branch_with_more_pull_requests_than_listed_is_kept() -> None:
    client = GitHub([pull(1, "MERGED", "task", HEAD)], {HEAD}, more_pulls=True).client()

    with pytest.raises(Keep, match=r"^github_unavailable$"):
        finished(TREE, client)


def test_missing_token_keeps_the_worktree() -> None:
    client = replace(github().client(), env={})

    with pytest.raises(Keep, match=r"^github_unavailable$"):
        finished(TREE, client)
