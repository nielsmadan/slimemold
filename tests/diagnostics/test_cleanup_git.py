import os
import subprocess
from pathlib import Path

import pytest

from fixtures.cleanup_fixture import SLUG, Site, git, site
from slimemold.diagnostics import cleanup_git
from slimemold.diagnostics.cleanup_git import (
    Keep,
    authored,
    check_saved,
    github_slug,
    read_link,
    registered,
    repositories,
)

ENV = {"PATH": os.environ["PATH"]}


@pytest.fixture
def place(tmp_path: Path) -> Site:
    return site(tmp_path)


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("https://github.com/acme/widget.git", "acme/widget"),
        ("https://github.com/acme/widget", "acme/widget"),
        ("git@github.com:acme/widget.git", "acme/widget"),
        ("ssh://git@github.com/acme/wid.get.git", "acme/wid.get"),
        ("https://github.com.example.com/acme/widget", None),
        ("https://me:secret@github.com/acme/widget", None),
        ("https://github.com/acme/../widget", None),
        ("/srv/widget", None),
    ],
)
def test_github_address_gives_its_repository(url: str, slug: str | None) -> None:
    assert github_slug(url) == slug


def test_branch_pushed_to_a_fork_has_the_fork_as_source(place: Site) -> None:
    git(place.clone, "remote", "add", "fork", "git@github.com:me/widget.git")
    git(place.clone, "branch", "task")
    git(place.clone, "config", "branch.task.pushRemote", "fork")

    assert repositories(place.clone, "task", ENV, None) == (SLUG, "me/widget")
    assert repositories(place.clone, "main", ENV, None) == (SLUG, SLUG)


def test_worktree_of_another_clone_is_refused(place: Site) -> None:
    path = place.worktree()

    with pytest.raises(Keep, match=r"^clone_outside_clone_roots$"):
        read_link(path, (place.root / "other",))


def test_copied_worktree_does_not_match_its_registration(place: Site) -> None:
    path = place.worktree()
    copy = path.with_name("copy")
    copy.mkdir()
    (copy / ".git").write_bytes((path / ".git").read_bytes())

    with pytest.raises(Keep, match=r"^registration_mismatch$"):
        read_link(copy, (place.root / "clones",))


def test_worktree_git_does_not_list_is_refused(place: Site) -> None:
    path = place.worktree()
    link = read_link(path, (place.root / "clones",))

    with pytest.raises(Keep, match=r"^not_registered$"):
        registered(link, path.with_name("other"), ENV, None)


A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)


def reflog(*entries: tuple[str, str, str]) -> bytes:
    return "".join(
        f"{old} {new} A <a@example.com> 1 +0000\t{message}\n" for old, new, message in entries
    ).encode()


@pytest.mark.parametrize(
    ("log", "expected"),
    [
        pytest.param(reflog((A, B, "commit: x")), {B}, id="commit"),
        pytest.param(reflog((A, B, "cherry-pick: x")), {B}, id="cherry-pick"),
        pytest.param(reflog((A, B, "my-tool: x")), {B}, id="unknown-action"),
        pytest.param(reflog(("0" * 40, B, "")), set(), id="creation"),
        pytest.param(reflog((A, B, "checkout: moving from a to b")), set(), id="checkout"),
        pytest.param(reflog((A, B, "reset: moving to b")), set(), id="reset"),
        pytest.param(
            reflog((A, B, "rebase (pick): x"), (B, C, "rebase (squash): y"), (C, D, "commit: z")),
            {C, D},
            id="rebase-counts-its-result",
        ),
        pytest.param(
            reflog((A, B, "pull --rebase origin main (pick): x"), (B, C, "pull (finish): y")),
            {C},
            id="pull-with-rebase",
        ),
        pytest.param(
            reflog((A, B, "rebase (pick): x"), (B, C, "rebase: checkout task")),
            {B, C},
            id="new-rebase-with-checkout",
        ),
        pytest.param(
            reflog((A, B, "rebase (pick): x"), (B, C, "rebase (start): checkout main")),
            {B, C},
            id="new-rebase",
        ),
        pytest.param(
            reflog((A, B, "rebase (pick): x"), (B, C, "pull origin feat(ui) (start): checkout y")),
            {B, C},
            id="pull-of-a-branch-with-parentheses",
        ),
        pytest.param(
            reflog((A, B, "rebase (pick): x"), (B, C, "pull origin fix(merge): Fast-forward")),
            {B, C},
            id="plain-pull-of-a-branch-with-parentheses",
        ),
        pytest.param(
            reflog(
                (A, B, "rebase (edit): x"),
                (B, C, "commit (amend): y"),
                (C, C, "rebase (finish): returning to refs/heads/task"),
            ),
            {C},
            id="stop-to-edit",
        ),
        pytest.param(
            reflog(
                (A, B, "rebase (pick): x"),
                (B, C, "rebase (pick): y"),
                (C, D, "rebase (abort): returning to refs/heads/task"),
            ),
            {C, D},
            id="aborted",
        ),
        pytest.param(
            reflog((A, B, "rebase (continue): x"), (B, C, "rebase (reset): 'onto'")),
            {B, C},
            id="left-for-another-branch",
        ),
        pytest.param(
            reflog(("0" * 40, B, "commit (initial): x")), {B}, id="first-commit-of-an-orphan"
        ),
    ],
)
def test_commits_made_in_the_worktree_are_read_from_its_reflog(
    log: bytes, expected: set[str]
) -> None:
    assert authored(log) == expected


def test_damaged_reflog_is_unreadable() -> None:
    with pytest.raises(Keep, match="git_unreadable"):
        authored(b"nonsense\n")


def test_amended_commit_is_saved_by_its_branch(place: Site) -> None:
    path = place.worktree()
    git(path, "commit", "-q", "--amend", "-m", "better")

    check_saved(read_link(path, (place.root / "clones",)), ENV)


@pytest.mark.parametrize("at_once", [1, 1000])
def test_squashed_commits_are_saved_by_an_earlier_tip_of_the_branch(
    place: Site, monkeypatch: pytest.MonkeyPatch, at_once: int
) -> None:
    monkeypatch.setattr(cleanup_git, "TIPS_AT_ONCE", at_once)
    path = place.worktree()
    git(path, "checkout", "-q", "--detach")
    git(path, "commit", "-q", "--allow-empty", "-m", "one")
    git(path, "commit", "-q", "--allow-empty", "-m", "two")
    git(path, "checkout", "-q", "-B", "task")
    git(path, "reset", "-q", "--soft", "HEAD~2")
    git(path, "commit", "-q", "--allow-empty", "-m", "squashed")

    check_saved(read_link(path, (place.root / "clones",)), ENV)


def test_branch_that_was_edited_during_a_rebase_and_squashed_is_saved(place: Site) -> None:
    path = place.worktree()
    for name in ("one", "two"):
        (path / name).write_text(name)
        git(path, "add", name)
        git(path, "commit", "-qm", name)
    editing = {
        "GIT_SEQUENCE_EDITOR": "sed -i.bak 's/^pick/edit/'",
        "GIT_EDITOR": "true",
        "GIT_COMMITTER_NAME": "B",
    }
    git(path, "rebase", "-q", "-i", "--force-rebase", "HEAD~2", **editing)
    for name in ("one", "two"):
        git(path, "commit", "-q", "--amend", "-m", f"better {name}")
        git(path, "rebase", "--continue", **editing)
    git(path, "reset", "-q", "--soft", "HEAD~2")
    git(path, "commit", "-qm", "squashed")
    log = (place.admin(path) / "logs/HEAD").read_text()
    assert ("rebase (edit)" in log, "commit (amend)" in log) == (True, True)

    check_saved(read_link(path, (place.root / "clones",)), ENV)


def test_unreadable_folder_in_the_records_is_refused(place: Site) -> None:
    admin = place.admin(place.worktree())
    (admin / "logs").chmod(0)
    try:
        with pytest.raises(Keep, match=r"^git_unreadable$"):
            cleanup_git.records(admin)
    finally:
        (admin / "logs").chmod(0o700)


def test_solved_conflict_of_an_aborted_rebase_is_unsaved(place: Site) -> None:
    path = place.worktree()
    git(path, "checkout", "-q", "-b", "other", "HEAD~1")
    for name in ("one", "two"):
        (path / name).write_text("theirs")
    git(path, "add", ".")
    git(path, "commit", "-qm", "theirs")
    git(path, "checkout", "-q", "task")
    for name in ("one", "two"):
        (path / name).write_text("ours")
        git(path, "add", name)
        git(path, "commit", "-qm", name)
    with pytest.raises(subprocess.CalledProcessError):
        git(path, "rebase", "--apply", "other")
    (path / "one").write_text("solved by hand")
    git(path, "add", "one")
    with pytest.raises(subprocess.CalledProcessError):
        git(path, "rebase", "--continue")
    git(path, "rebase", "--abort")

    with pytest.raises(Keep, match=r"^unsaved_worktree_commits$"):
        check_saved(read_link(path, (place.root / "clones",)), ENV)


def test_commit_of_a_deleted_orphan_branch_is_unsaved(place: Site) -> None:
    path = place.worktree()
    git(path, "checkout", "-q", "--orphan", "other")
    git(path, "commit", "-q", "-m", "only here")
    git(path, "checkout", "-q", "task")
    git(path, "branch", "-q", "-D", "other")

    with pytest.raises(Keep, match=r"^unsaved_worktree_commits$"):
        check_saved(read_link(path, (place.root / "clones",)), ENV)


def test_detached_commit_on_a_branch_is_saved(place: Site) -> None:
    path = place.worktree()
    git(path, "checkout", "-q", "--detach")
    git(path, "commit", "-q", "--allow-empty", "-m", "loose")
    link = read_link(path, (place.root / "clones",))
    with pytest.raises(Keep, match=r"^unsaved_worktree_commits$"):
        check_saved(link, ENV)

    git(path, "branch", "rescued")

    check_saved(link, ENV)
