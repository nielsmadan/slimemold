import errno
import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from fixtures.cleanup_fixture import (
    NOTHING,
    NOW,
    OLD,
    Site,
    age,
    cargo,
    coverage_file,
    git,
    names,
    pull,
    reasons,
    site,
)
from fixtures.dispatch_fixture import Worker
from slimemold.diagnostics import cleanup_run, cleanup_tree, cleanup_use
from slimemold.diagnostics.cleanup_config import ExactTarget, Settings, TargetKind
from slimemold.diagnostics.cleanup_tree import HOLDING, REMOVING
from slimemold.diagnostics.cleanup_use import OpenAttempt, Unknown
from slimemold.reviews.github import Unreachable
from slimemold.runtime.bounded_run import Deadline
from slimemold.spores import attempt_start, dispatch, failed_start
from slimemold.spores.attempt_retire import request, retirement_target


@pytest.fixture
def place(tmp_path: Path) -> Site:
    return site(tmp_path)


def exact(place: Site, path: Path, kind: TargetKind, *, ino: int | None = None) -> Settings:
    info = path.lstat()
    target = ExactTarget(path, info.st_dev, info.st_ino if ino is None else ino, kind)
    return Settings(clone_roots=(place.root / "clones",), exact_targets=(target,))


def quarantine(path: Path, listed: tuple[str, ...] = ("one", "two")) -> Path:
    path.mkdir(parents=True)
    for name in ("one", "two"):
        (path / name).mkdir()
        (path / name / "data").write_text(name)
    lines = [json.dumps({"source": "/somewhere"}), *map(json.dumps, listed)]
    (path / ".source.jsonl").write_text("\n".join(lines) + "\n")
    return path


def test_merged_worktree_is_removed_and_only_its_registration(place: Site) -> None:
    path = place.worktree("done")
    stale = place.worktree("stale", finished=None)
    shutil.rmtree(stale)
    admin, head = place.admin(path), place.head(path)
    size = sum(item.lstat().st_blocks * 512 for item in (path, *path.rglob("*")))

    record = place.run()

    [row] = record["deleted"]
    assert row == {
        "path": str(path),
        "kind": "worktree",
        "allocated_bytes": size,
        "reason": "pull_request_merged",
        "repo": "acme/widget",
        "branch": "done",
        "pr_number": 1,
        "head_sha": head,
    }
    assert record["total_deleted_bytes"] == size
    assert record["errors"] == []
    assert not path.exists()
    assert not admin.exists()
    assert git(place.clone, "rev-parse", "done") == head
    assert str(stale) in git(place.clone, "worktree", "list", "--porcelain")
    assert not list(path.parent.glob(f"{HOLDING}*"))


def test_failed_start_holds_merged_worktree_until_verified_exit(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.worktree()
    clock = place.root / "clock"
    clock.mkdir(mode=0o700)
    worker = Worker(clock, "pi", monkeypatch, task="task")
    assert worker.check().state == "waiting"
    with dispatch.transaction(clock, initialize=False) as db:
        db.execute(attempt_start.STARTS)
        db.execute(attempt_start.ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,'worker','pi',?)",
            (worker.attempt, worker.attempt),
        )
        failed_start.mark(db, worker.attempt, "pi")
        db.execute("UPDATE attempt_readiness SET failure='timed out'")

    def look() -> cleanup_use.InUse:
        return replace(NOTHING, attempts=cleanup_use.open_attempts(clock))

    assert reasons(place.run("dry_run", look=look)) == {"task": "open_dispatch_attempt"}
    with dispatch.transaction(clock, initialize=False) as db:
        target = retirement_target(db, worker.attempt, "lead")
        request(db, worker.attempt, target, None)
    assert reasons(place.run("dry_run", look=look)) == {"task": "open_dispatch_attempt"}
    with dispatch.transaction(clock, initialize=False) as db:
        db.execute("UPDATE attempt_failed_start_retirements SET exited_at=?", (int(time.time()),))

    assert names(place.run("dry_run", look=look)) == ["task"]
    with dispatch.transaction(clock, initialize=False) as db:
        db.execute("UPDATE attempt_failed_start_retirements SET launch='other'")
    assert reasons(place.run("dry_run", look=look)) == {"task": "in_use_unknown"}


def test_closed_pull_request_with_its_commit_on_github_is_enough(place: Site) -> None:
    place.worktree("dropped", finished="CLOSED")

    assert [row["reason"] for row in place.run()["deleted"]] == ["pull_request_closed"]


def test_dry_run_lists_the_same_and_changes_nothing(place: Site) -> None:
    path = place.worktree("done")
    index = place.admin(path) / "index"
    before = (index.stat().st_mtime_ns, index.read_bytes(), sorted(place.root.rglob("*")))

    record = place.run("dry_run")

    assert names(record) == ["done"]
    assert record["mode"] == "dry_run"
    assert before == (index.stat().st_mtime_ns, index.read_bytes(), sorted(place.root.rglob("*")))


def test_new_branch_at_the_default_branch_is_kept(place: Site) -> None:
    path = place.work / "widget/task"
    git(place.clone, "worktree", "add", "-q", "-b", "task", str(path), "origin/main")
    place.settle(path)
    place.github.commits.add(place.head(path))

    assert reasons(place.run()) == {"task": "no_finished_pull_request"}


def write(name: str, text: str = "x") -> Callable[[Site, Path], None]:
    def change(place: Site, path: Path) -> None:
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)

    return change


def stage(place: Site, path: Path) -> None:
    (path / "staged.txt").write_text("x")
    git(path, "add", "staged.txt")
    (path / "staged.txt").unlink()


def hidden_edit(place: Site, path: Path) -> None:
    git(path, "update-index", "--assume-unchanged", "file.txt")
    (path / "file.txt").write_text("changed")


def lock(place: Site, path: Path) -> None:
    git(place.clone, "worktree", "lock", str(path))


def nested(place: Site, path: Path) -> None:
    (path / "nested/inner").mkdir(parents=True)
    git(path / "nested/inner", "init", "-q")


def merging(place: Site, path: Path) -> None:
    (place.admin(path) / "MERGE_HEAD").write_text(place.head(path))


def detached_commit(place: Site, path: Path) -> None:
    git(path, "checkout", "-q", "--detach")
    git(path, "commit", "-q", "--allow-empty", "-m", "only here")
    git(path, "checkout", "-q", "task")


def no_reflog(place: Site, path: Path) -> None:
    (place.admin(path) / "logs/HEAD").unlink()


def rebased(place: Site, path: Path) -> None:
    git(path, "checkout", "-q", "--detach")
    git(path, "rebase", "-q", "--force-rebase", "HEAD~1", "--exec", "true")
    git(path, "commit", "-q", "--amend", "-m", "during")
    log = place.admin(path) / "logs/HEAD"
    log.write_text(log.read_text().replace("commit (amend)", "rebase (reword)"))
    git(path, "checkout", "-q", "task")


def redirected(place: Site, path: Path) -> None:
    clean = place.root / "clean"
    git(place.clone, "worktree", "add", "-q", "--detach", str(clean), "task")
    git(place.clone, "config", "extensions.worktreeConfig", "true")
    git(path, "config", "--worktree", "core.worktree", str(clean))
    (path / "file.txt").write_text("changed")


def filtered(place: Site, path: Path) -> None:
    git(place.clone, "config", "filter.strip.clean", "false")
    (place.clone / ".git/info/attributes").write_text("*.txt filter=strip\n")


def gitlink(place: Site, path: Path) -> None:
    link = f"160000,{place.head(path)},inner"
    git(path, "update-index", "--add", "--cacheinfo", link)
    git(path, "commit", "-qm", "link")


def own_ref(place: Site, path: Path) -> None:
    git(path, "update-ref", "refs/worktree/mine", "HEAD")


def closed_missing(place: Site, path: Path) -> None:
    place.github.commits.clear()
    place.github.pulls = [pull(1, "CLOSED", "task", place.head(path))]


def reopened(place: Site, path: Path) -> None:
    place.github.pulls.append(pull(2, "OPEN", "task", "f" * 40))


def offline(place: Site, path: Path) -> None:
    place.github.failure = Unreachable("GitHub is unreachable: TimeoutError")


def elsewhere(place: Site, path: Path) -> None:
    git(place.clone, "remote", "set-url", "origin", "https://git.example.com/acme/widget")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param(write("file.txt"), "modified_files", id="modified"),
        pytest.param(write("new.txt"), "untracked_files", id="untracked"),
        pytest.param(stage, "staged_changes", id="staged"),
        pytest.param(hidden_edit, "modified_files", id="assume-unchanged"),
        pytest.param(write(".env"), "unrecognized_ignored_files", id="env-file"),
        pytest.param(write("notes.md"), "unrecognized_ignored_files", id="notes"),
        pytest.param(write("target/data"), "unrecognized_ignored_files", id="untagged-target"),
        pytest.param(write(".gitmodules", ""), "submodules", id="submodule"),
        pytest.param(nested, "nested_git_repository", id="nested-repository"),
        pytest.param(lock, "locked_worktree", id="locked"),
        pytest.param(merging, "git_operation_in_progress", id="merging"),
        pytest.param(detached_commit, "unsaved_worktree_commits", id="commit-on-no-branch"),
        pytest.param(no_reflog, "git_unreadable", id="no-reflog"),
        pytest.param(rebased, "unsaved_worktree_commits", id="rebase-on-no-branch"),
        pytest.param(redirected, "modified_files", id="redirected-worktree"),
        pytest.param(filtered, "custom_filter", id="custom-filter"),
        pytest.param(gitlink, "submodules", id="gitlink"),
        pytest.param(own_ref, "worktree_refs", id="worktree-ref"),
        pytest.param(closed_missing, "closed_pr_commit_unverified", id="closed-commit-missing"),
        pytest.param(offline, "github_unavailable", id="github-down"),
        pytest.param(elsewhere, "unsupported_remote", id="other-host"),
    ],
)
def test_doubtful_worktree_is_kept(
    place: Site, change: Callable[[Site, Path], None], reason: str
) -> None:
    path = place.worktree()
    change(place, path)
    place.settle(path)

    record = place.run()

    assert reasons(record) == {"task": reason}
    assert record["kept"][0]["allocated_bytes"] > 0
    assert path.is_dir()


def test_build_output_does_not_hold_a_worktree(place: Site) -> None:
    path = place.worktree()
    cargo(path / "crate/target")
    (path / "pkg/__pycache__").mkdir(parents=True)
    (path / "pkg/__pycache__/a.cpython-313.pyc").write_text("x")
    coverage_file(path / ".coverage.host.1")
    place.settle(path)

    assert names(place.run()) == ["task"]


def test_recent_worktree_is_kept(place: Site) -> None:
    path = place.worktree()
    os.utime(path / "file.txt", (NOW - 23 * 3600, NOW - 23 * 3600))

    assert reasons(place.run()) == {"task": "too_recent"}


def test_worktree_with_a_recent_folder_two_levels_down_is_kept(place: Site) -> None:
    path = place.worktree()
    (path / "pkg/__pycache__").mkdir(parents=True)
    place.settle(path)
    os.utime(path / "pkg/__pycache__", (NOW - 23 * 3600, NOW - 23 * 3600))

    assert reasons(place.run()) == {"task": "too_recent"}


def test_recent_git_activity_keeps_the_worktree(place: Site) -> None:
    path = place.worktree()
    os.utime(place.admin(path) / "logs/HEAD", (NOW - 23 * 3600, NOW - 23 * 3600))

    record = place.run()

    assert reasons(record) == {"task": "too_recent"}
    assert record["kept"][0]["idle_hours"] == 23


def test_index_refresh_does_not_make_a_worktree_recent(place: Site) -> None:
    path = place.worktree()
    os.utime(place.admin(path) / "index", (NOW, NOW))

    assert names(place.run()) == ["task"]


@pytest.mark.parametrize(
    ("use", "reason"),
    [
        pytest.param(
            lambda path: replace(NOTHING, open_paths={f"{path}/a": "vim"}), "open_files", id="open"
        ),
        pytest.param(
            lambda path: replace(NOTHING, attempts=(OpenAttempt("task", "", None),)),
            "open_dispatch_attempt",
            id="attempt",
        ),
    ],
)
def test_worktree_in_use_is_kept(
    place: Site, use: Callable[[Path], cleanup_use.InUse], reason: str
) -> None:
    path = place.worktree()
    place.use = use(path)

    assert reasons(place.run()) == {"task": reason}


def test_unknown_use_deletes_nothing_and_is_an_error(place: Site) -> None:
    place.worktree()

    def look() -> cleanup_use.InUse:
        raise Unknown("open files could not be listed: process timed out")

    record = place.run(look=look)

    assert reasons(record) == {"task": "in_use_unknown"}
    assert record["errors"] == ["open files could not be listed: process timed out"]


def test_file_opened_after_the_first_look_keeps_the_worktree(place: Site) -> None:
    path = place.worktree()
    looks = iter([NOTHING, replace(NOTHING, open_paths={str(path): "zsh"})])

    record = place.run(look=lambda: next(looks))

    assert reasons(record) == {"task": "open_files"}
    assert path.is_dir()


def test_file_opened_at_the_last_moment_puts_the_worktree_back(place: Site) -> None:
    path = place.worktree()

    def open_names() -> dict[str, str]:
        [moved] = path.parent.glob(f"{HOLDING}*/task")
        return {f"{moved}/file.txt": "vim"}

    place.open_names = open_names
    record = place.run()

    assert reasons(record) == {"task": "open_files"}
    assert git(path, "status", "--porcelain") == ""
    assert os.listdir(path.parent) == ["task"]


def test_file_written_at_the_last_moment_puts_the_worktree_back(place: Site) -> None:
    path = place.worktree()

    def open_names() -> dict[str, str]:
        [moved] = path.parent.glob(f"{HOLDING}*/task")
        (moved / "late.txt").write_text("late")
        return {}

    place.open_names = open_names
    record = place.run()

    assert reasons(record) == {"task": "changed_during_run"}
    assert (path / "late.txt").read_text() == "late"


def test_pull_request_reopened_during_the_run_keeps_the_worktree(place: Site) -> None:
    path = place.worktree()
    real = place.github.send

    def send(body: bytes, token: str) -> bytes:
        if place.github.asked == 1:
            reopened(place, path)
        return real(body, token)

    client = replace(place.github.client(), send=send)

    assert reasons(place.run(github=client)) == {"task": "open_pull_request"}


def test_pause_during_a_run_stops_the_next_deletion(place: Site) -> None:
    place.worktree("one")
    path = place.worktree("two")
    answers = iter([None, None])

    record = place.run(halted=lambda: next(answers, "service_paused"))

    assert names(record) == ["one"]
    assert reasons(record) == {"two": "service_paused"}
    assert path.is_dir()


def test_open_files_that_cannot_be_listed_at_the_last_moment_put_the_worktree_back(
    place: Site,
) -> None:
    path = place.worktree()

    def open_names() -> dict[str, str]:
        raise Unknown("open files could not be listed: process timed out")

    record = place.run(open_names=open_names)

    assert reasons(record) == {"task": "in_use_unknown"}
    assert record["errors"] == ["open files could not be listed: process timed out"]
    assert os.listdir(path.parent) == ["task"]


def commit_detached(place: Site, path: Path) -> None:
    git(path, "checkout", "-q", "--detach")
    git(path, "commit", "-q", "--allow-empty", "-m", "late")


@pytest.mark.parametrize("change", [lock, commit_detached])
def test_git_change_while_use_is_checked_puts_the_worktree_back(
    place: Site, change: Callable[[Site, Path], None]
) -> None:
    path = place.worktree()
    looks: list[int] = []

    def look() -> cleanup_use.InUse:
        looks.append(1)
        if len(looks) == 2:
            change(place, path)
        return NOTHING

    record = place.run(look=look)

    assert reasons(record) == {"task": "changed_during_run"}
    assert os.listdir(path.parent) == ["task"]


def test_worktree_that_leaves_its_registration_does_not_stop_the_run(place: Site) -> None:
    path = place.worktree("one")
    place.worktree("two")
    admin = place.admin(path)
    real = place.github.send

    def send(body: bytes, token: str) -> bytes:
        if admin.exists():
            shutil.rmtree(admin)
        return real(body, token)

    record = place.run(github=replace(place.github.client(), send=send))

    assert names(record) == ["two"]
    assert reasons(record) == {"one": "not_a_linked_worktree"}


def test_time_limit_keeps_the_rest(place: Site) -> None:
    place.worktree()

    record = place.run(deadline=Deadline(0.0, lambda: 1.0))

    assert reasons(record) == {"task": "time_limit"}
    assert record["errors"] == ["the run stopped at its time limit"]


def test_failed_removal_is_reported_and_keeps_the_registration(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = place.worktree()
    admin = place.admin(path)

    def refuse(*_: object, **__: object) -> None:
        raise PermissionError

    monkeypatch.setattr(cleanup_tree, "_open_up", refuse)
    record = place.run()

    assert reasons(record) == {"task": "removal_failed"}
    assert record["errors"] == [f"{path}: removal could not begin: PermissionError"]
    assert (os.listdir(path.parent), path.joinpath("file.txt").exists()) == (["task"], True)
    assert admin.is_dir()


def test_failure_after_deleting_began_is_left_to_the_next_run(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = place.worktree()
    admin = place.admin(path)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", stopping(path.parent, PermissionError))
        record = place.run()

    assert reasons(record) == {"task": "removal_failed"}
    assert "removal stopped under" in record["errors"][0]
    assert (path.exists(), admin.is_dir()) == (False, True)
    assert [row["reason"] for row in place.run()["deleted"]] == ["interrupted_removal"]


def stopping(parent: Path, error: type[BaseException], file: str = "*/*") -> Any:
    real = shutil.rmtree

    def stop(*args: Any, dir_fd: int | None = None, **more: Any) -> None:
        if dir_fd is None:
            real(*args, **more)
            return
        next(at for at in parent.glob(f"{HOLDING}*/{file}") if at.is_file()).unlink()
        raise error

    stop.avoids_symlink_attacks = True  # type: ignore[attr-defined]
    return stop


def lock_registration(admin: Path) -> None:
    (admin / "index.lock").touch()


def test_registration_locked_after_the_removal_is_kept(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = place.worktree()
    admin = place.admin(path)
    real = cleanup_run.deregister

    def late(*args: Any) -> None:
        lock_registration(admin)
        real(*args)

    monkeypatch.setattr(cleanup_run, "deregister", late)
    record = place.run()

    assert names(record) == ["task"]
    assert record["errors"] == [f"{path}: removed, but still registered: the registration changed"]
    assert (admin / "index.lock").exists()
    assert os.listdir(admin.parent) == [admin.name]


@pytest.mark.parametrize("change", ["lock", "reader"])
def test_registration_that_changes_while_it_is_held_is_put_back(place: Site, change: str) -> None:
    path = place.worktree()
    admin = place.admin(path)

    def open_names() -> dict[str, str]:
        held = next(admin.parent.glob(f"{HOLDING}*/{admin.name}"), None)
        if held is None:
            return {}
        if change == "reader":
            return {str(held / "logs/HEAD"): "tail"}
        lock_registration(held)
        return {}

    record = place.run(open_names=open_names)

    assert names(record) == ["task"]
    assert "removed, but still registered: the registration" in record["errors"][0]
    assert os.listdir(admin.parent) == [admin.name]


@pytest.mark.parametrize("when", ["look", "open_names"])
def test_reader_of_the_registration_keeps_the_worktree(place: Site, when: str) -> None:
    path = place.worktree()
    found = {str(place.admin(path) / "logs/HEAD"): "tail"}
    if when == "look":
        place.use = replace(NOTHING, open_paths=found)
        record = place.run()
    else:
        record = place.run(open_names=lambda: found)

    assert reasons(record) == {"task": "open_files"}
    assert os.listdir(path.parent) == ["task"]
    assert place.admin(path).is_dir()


def test_dry_run_sees_a_reader_of_the_registration(place: Site) -> None:
    path = place.worktree()
    place.use = replace(NOTHING, open_paths={str(place.admin(path) / "logs/HEAD"): "tail"})

    assert reasons(place.run("dry_run")) == {"task": "open_files"}


def test_reader_that_comes_after_the_first_look_keeps_the_worktree(place: Site) -> None:
    path = place.worktree()
    found = {str(place.admin(path) / "logs/HEAD"): "tail"}
    looks = iter([NOTHING, replace(NOTHING, open_paths=found)])

    assert reasons(place.run(look=lambda: next(looks))) == {"task": "open_files"}


def cut_off(place: Site, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = place.worktree()

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", stopping(path.parent, SystemExit))
        with pytest.raises(SystemExit):
            place.run()
    [holding] = path.parent.glob(f"{HOLDING}*")
    return holding


def test_removal_that_was_cut_off_is_finished_by_the_next_run(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    holding = cut_off(place, monkeypatch)

    assert [row["reason"] for row in place.run("dry_run")["deleted"]] == ["interrupted_removal"]
    assert holding.is_dir()
    assert [row["reason"] for row in place.run()["deleted"]] == ["interrupted_removal"]
    assert list(holding.parent.iterdir()) == []


def test_removal_that_was_cut_off_waits_for_open_files(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    holding = cut_off(place, monkeypatch)
    place.use = replace(NOTHING, open_paths={f"{holding}/task/change.txt": "vim"})

    assert reasons(place.run()) == {holding.name: "open_files"}


def test_removal_that_was_cut_off_twice_is_finished(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    holding = cut_off(place, monkeypatch)

    def die() -> dict[str, str]:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(cleanup_tree.Held, "put_back", lambda _: None)
        with pytest.raises(SystemExit):
            place.run(open_names=die)
    assert not holding.exists()

    assert [row["reason"] for row in place.run()["deleted"]] == ["interrupted_removal"]
    assert list(holding.parent.iterdir()) == []


@pytest.mark.parametrize(
    ("file", "expected"),
    [
        pytest.param("*/task/*", [], id="marker-left"),
        pytest.param(f"*/{REMOVING}", ["interrupted_cleanup"], id="marker-gone"),
    ],
)
def test_removal_that_was_cut_off_while_deleting_twice_needs_the_inner_marker(
    place: Site, monkeypatch: pytest.MonkeyPatch, file: str, expected: list[str]
) -> None:
    holding = cut_off(place, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", stopping(holding.parent, SystemExit, file))
        with pytest.raises(SystemExit):
            place.run()
    [outer] = holding.parent.iterdir()
    assert (outer / holding.name / "task").is_dir()

    assert [row["reason"] for row in place.run()["kept"]] == expected
    assert len(list(holding.parent.iterdir())) == len(expected)


def test_pinned_removal_cut_off_after_the_last_file_is_finished(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = cargo(place.root / "other/pinned")
    settings = exact(place, path, "cargo_target")
    real = shutil.rmtree

    def die(*args: Any, **more: Any) -> None:
        real(*args, **more)
        raise SystemExit

    die.avoids_symlink_attacks = True  # type: ignore[attr-defined]
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", die)
        with pytest.raises(SystemExit):
            place.run(settings=settings)
    assert len(os.listdir(path.parent)) == 1

    place.run(settings=settings)

    assert os.listdir(path.parent) == []


def test_empty_holding_folder_is_removed(place: Site) -> None:
    (place.work / f"{HOLDING}{'0' * 32}").mkdir()

    assert [row["reason"] for row in place.run()["deleted"]] == ["interrupted_removal"]
    assert list(place.work.iterdir()) == []


@pytest.mark.parametrize(
    ("ours", "expected"), [pytest.param(True, 1, id="ours"), pytest.param(False, 0, id="another")]
)
def test_only_the_pinned_target_is_finished_outside_the_roots(
    place: Site, monkeypatch: pytest.MonkeyPatch, ours: bool, expected: int
) -> None:
    path = cargo(place.root / "other/pinned")
    settings = exact(place, path, "cargo_target")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", stopping(path.parent, SystemExit))
        with pytest.raises(SystemExit):
            place.run(settings=settings)
    if not ours:
        settings = exact(place, cargo(place.root / "other/pinned"), "cargo_target", ino=1)

    found = place.run(settings=settings)["deleted"]

    assert [row["reason"] for row in found] == ["interrupted_removal"] * expected
    assert len(list(path.parent.glob(f"{HOLDING}*"))) == 1 - expected


def marker_folder(holding: Path) -> None:
    (holding / REMOVING).mkdir()
    (holding / REMOVING / "notes.md").write_text("mine")


def marker_link(holding: Path) -> None:
    (holding.parent / "elsewhere").write_text('["pinned", 1, 1]')
    os.utime(holding.parent / "elsewhere", (NOW, NOW))
    (holding / REMOVING).symlink_to("../elsewhere")


def marker_too_long(holding: Path) -> None:
    (holding / REMOVING).write_text('["pinned", 1, 1]' + " " * 5000)


def marker_text(holding: Path) -> None:
    (holding / REMOVING).write_text("mine")


def marker_of_another(holding: Path) -> None:
    (holding / REMOVING).write_text('["pinned", 1, 1]')


def nothing_inside(_: Path) -> None:
    pass


@pytest.mark.parametrize(
    "fill",
    [marker_folder, marker_link, marker_text, marker_of_another, marker_too_long, nothing_inside],
)
def test_unproven_holding_folder_beside_a_pinned_target_is_kept(
    place: Site, fill: Callable[[Path], None]
) -> None:
    path = cargo(place.root / "other/pinned")
    holding = path.with_name(f"{HOLDING}{'0' * 32}")
    holding.mkdir()
    fill(holding)
    before = sorted(holding.rglob("*"))

    record = place.run(settings=exact(place, path, "cargo_target"))

    assert names(record) == ["pinned"]
    assert reasons(record) == {holding.name: "interrupted_cleanup"}
    assert (holding.is_dir(), sorted(holding.rglob("*"))) == (True, before)


@pytest.mark.parametrize("fill", [marker_folder, marker_link, marker_text, marker_too_long])
def test_holding_folder_without_a_valid_marker_is_kept_under_a_root(
    place: Site, fill: Callable[[Path], None]
) -> None:
    holding = place.work / f"{HOLDING}{'0' * 32}"
    holding.mkdir()
    fill(holding)

    record = place.run()

    assert record["deleted"] == []
    assert reasons(record)[holding.name] == "interrupted_cleanup"


def pinned_inside(outer: Path, target: Path) -> None:
    inner = outer / f"{HOLDING}{'1' * 32}"
    inner.mkdir()
    info = target.stat()
    (inner / REMOVING).write_text(json.dumps([target.name, info.st_dev, info.st_ino]))
    os.utime(inner / REMOVING, (NOW, NOW))


def test_removal_beside_another_exact_target_is_not_finished(place: Site) -> None:
    path = cargo(place.root / "other/pinned")
    beside = cargo(place.root / "beside/second")
    settings = replace(
        exact(place, path, "cargo_target"),
        exact_targets=(
            *exact(place, path, "cargo_target").exact_targets,
            *exact(place, beside, "cargo_target").exact_targets,
        ),
    )
    holding = beside.with_name(f"{HOLDING}{'0' * 32}")
    holding.mkdir()
    info = path.stat()
    (holding / REMOVING).write_text(json.dumps([path.name, info.st_dev, info.st_ino]))

    record = place.run(settings=settings)

    assert sorted(names(record)) == ["pinned", "second"]
    assert reasons(record) == {holding.name: "interrupted_cleanup"}


@pytest.mark.parametrize("fill", [marker_folder, marker_link, marker_text, marker_of_another])
@pytest.mark.parametrize("pinned", [False, True])
def test_invalid_marker_around_another_holding_folder_keeps_both(
    place: Site, fill: Callable[[Path], None], pinned: bool
) -> None:
    path = cargo(place.root / "other/pinned")
    outer = (path.parent if pinned else place.work) / f"{HOLDING}{'0' * 32}"
    outer.mkdir()
    fill(outer)
    if pinned:
        pinned_inside(outer, path)
    else:
        (outer / f"{HOLDING}{'1' * 32}").mkdir()
    before = sorted(outer.rglob("*"))

    settings = replace(exact(place, path, "cargo_target"), work_roots=(place.work,))
    record = place.run(settings=settings)

    assert names(record) == ["pinned"]
    assert reasons(record)[outer.name] == "interrupted_cleanup"
    assert sorted(outer.rglob("*")) == before


@pytest.mark.parametrize("fill", [marker_folder, marker_text])
def test_invalid_marker_inside_a_valid_holding_folder_keeps_both(
    place: Site, fill: Callable[[Path], None]
) -> None:
    outer = place.work / f"{HOLDING}{'0' * 32}"
    inner = outer / f"{HOLDING}{'1' * 32}"
    inner.mkdir(parents=True)
    fill(inner)
    info = inner.stat()
    (outer / REMOVING).write_text(json.dumps([inner.name, info.st_dev, info.st_ino]))

    record = place.run()

    assert (record["deleted"], reasons(record)[outer.name]) == ([], "interrupted_cleanup")


def test_marker_of_another_user_shows_nothing(place: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    holding = cut_off(place, monkeypatch)
    assert cleanup_tree.leftover(holding).name == "task"

    other = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: other)

    assert cleanup_tree.leftover(holding) == cleanup_tree.Leftover(None, None, None)


@pytest.mark.parametrize("name", ["archive", "other", "0" * 31, "0" * 33])
def test_folder_with_a_similar_name_is_not_a_holding_folder(place: Site, name: str) -> None:
    path = cargo(place.root / "other/pinned")
    folder = path.with_name(f"{HOLDING}{name}")
    folder.mkdir()
    marker_of_another(folder)

    record = place.run(settings=exact(place, path, "cargo_target"))

    assert (names(record), record["kept"]) == (["pinned"], [])
    assert (folder / REMOVING).is_file()


def ignored_env(place: Site, path: Path) -> None:
    ignore(place, ".next/")
    (path / ".next").mkdir()
    (path / ".next/.env").write_text("mine")


def ignored_note(place: Site, path: Path) -> None:
    ignore(place, ".tox/*.md")
    (path / ".tox").mkdir()
    (path / ".tox/notes.md").write_text("mine")


def ignore(place: Site, pattern: str) -> None:
    (place.clone / ".git/info/exclude").write_text(f"{pattern}\n")


@pytest.mark.parametrize(
    ("add", "detail"),
    [(ignored_env, ".next/"), (ignored_note, ".tox/notes.md")],
    ids=[".next", ".tox"],
)
def test_file_under_a_build_folder_name_keeps_the_worktree(
    place: Site, add: Callable[[Site, Path], None], detail: str
) -> None:
    path = place.worktree()
    add(place, path)
    place.settle(path)

    [row] = place.run()["kept"]

    assert (row["reason"], row["detail"]) == ("unrecognized_ignored_files", detail)


def swapped(holding: Path) -> None:
    (holding / "task").rename(holding.parent / "aside")
    (holding / "task").mkdir()


def unmarked(holding: Path) -> None:
    (holding / REMOVING).unlink()


def added_inside(holding: Path) -> None:
    (holding / "task/mine").write_text("x")
    os.utime(holding / "task/mine", (NOW, NOW))


def added(holding: Path) -> None:
    (holding / "mine").write_text("x")


@pytest.mark.parametrize("change", [swapped, unmarked, added, added_inside])
def test_holding_folder_that_is_not_as_the_run_left_it_is_kept(
    place: Site, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], None]
) -> None:
    holding = cut_off(place, monkeypatch)
    change(holding)

    assert reasons(place.run())[holding.name] == "interrupted_cleanup"
    assert holding.is_dir()


def detached(place: Site) -> str:
    path = place.work / "widget/look"
    git(place.clone, "worktree", "add", "-q", "--detach", str(path), "origin/main")
    place.settle(path)
    head = place.head(path)
    place.github.commits.add(head)
    place.github.pulls = [pull(7, "MERGED", "other", "f" * 40, mergeCommit={"oid": head})]
    return head


def test_detached_worktree_at_a_merge_commit_is_removed(place: Site) -> None:
    detached(place)

    [row] = place.run()["deleted"]
    assert (row["branch"], row["pr_number"]) == (None, 7)


def not_merged(place: Site, head: str) -> None:
    place.github.pulls = []


def off_default(place: Site, head: str) -> None:
    place.github.compared = "diverged"


def open_head(place: Site, head: str) -> None:
    place.github.open_pages = [[head]]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param(not_merged, "detached_head_unverified", id="no-merged-pull-request"),
        pytest.param(off_default, "detached_head_unverified", id="not-on-default-branch"),
        pytest.param(open_head, "open_pull_request", id="open-pull-request"),
    ],
)
def test_doubtful_detached_worktree_is_kept(
    place: Site, change: Callable[[Site, str], None], reason: str
) -> None:
    change(place, detached(place))

    record = place.run()

    assert reasons(record) == {"look": reason}
    assert record["kept"][0]["idle_hours"] == (NOW - OLD) // 3600


def test_other_folders_under_a_work_root_are_listed_and_kept(place: Site) -> None:
    place.worktree("open", finished=None)
    (place.work / "widget/evidence").mkdir()
    (place.work / "widget/evidence/log").write_bytes(b"x" * 100_000)
    git(place.work, "init", "-q", "repository")
    (place.work / "link").symlink_to(place.clone)

    record = place.run()

    assert reasons(record) == {
        "evidence": "not_a_git_worktree",
        "open": "no_finished_pull_request",
        "repository": "not_a_linked_worktree",
        "link": "not_a_git_worktree",
    }
    sizes = [row["allocated_bytes"] for row in record["kept"]]
    assert sizes == sorted(sizes, reverse=True)
    assert place.clone.is_dir()


def test_old_build_output_in_a_scratch_root_is_removed_without_its_parent(place: Site) -> None:
    target = cargo(place.scratch / "build-1/target")
    garbage = place.scratch / "pytest-of-me/garbage-1"
    garbage.mkdir(parents=True)
    (garbage.parent / "pytest-7").mkdir()
    fresh = garbage.parent / "pytest-8/deep/er/still"
    fresh.mkdir(parents=True)
    (place.scratch / "build-1/src").mkdir()
    (place.scratch / "notes").mkdir()
    age(place.scratch)
    os.utime(fresh, (NOW - 3600, NOW - 3600))

    record = place.run()

    assert names(record) == ["target", "garbage-1", "pytest-7"]
    assert not target.exists()
    assert reasons(record) == {
        "pytest-8": "too_recent",
        "src": "not_a_recognized_artifact",
        "notes": "not_a_recognized_artifact",
    }


@pytest.mark.parametrize(
    ("source", "moved"),
    [
        pytest.param("target", "target", id="build-output"),
        pytest.param("task/target", "task", id="folder-around"),
        pytest.param("pytest-of-me/pytest-1/target", "pytest-of-me", id="pytest-folder"),
    ],
)
def test_old_build_output_that_was_just_moved_in_is_kept(
    place: Site, source: str, moved: str
) -> None:
    outside = place.root / "elsewhere"
    age(cargo(outside / source))
    time.sleep(0.05)
    (outside / moved).rename(place.scratch / moved)
    # By now everything inside is old enough, and only what was moved is not.
    now = (place.scratch / moved).lstat().st_ctime + 48 * 3600 - 0.02

    record = place.run(clock=lambda: datetime.fromtimestamp(now, UTC))

    [row] = record["kept"]
    assert (row["reason"], row["idle_hours"]) == ("too_recent", 47)


def test_removal_does_not_make_the_build_output_beside_it_recent(place: Site) -> None:
    for name in ("one", "two"):
        age(cargo(place.scratch / "task" / name / "target"))
        age(cargo(place.scratch / "task" / f"{name}-target"))
    now = datetime.now(UTC) + timedelta(hours=48)

    assert len(place.run(clock=lambda: now)["deleted"]) == 4


@pytest.mark.parametrize("stuck", [False, True], ids=["marker-removed", "marker-stays"])
def test_full_disk_puts_the_worktree_back(
    place: Site, monkeypatch: pytest.MonkeyPatch, stuck: bool
) -> None:
    path = place.worktree()

    def full(_: int) -> None:
        raise OSError(errno.ENOSPC, "no space left on device")

    real = os.unlink

    def unlink(name: Any, **more: Any) -> None:
        if name == REMOVING:
            full(0)
        real(name, **more)

    monkeypatch.setattr(os, "fsync", full)
    if stuck:
        monkeypatch.setattr(os, "unlink", unlink)

    assert reasons(place.run()) == {"task": "removal_failed"}
    assert len(os.listdir(path.parent)) == 1 + stuck
    assert (path / "file.txt").exists()

    monkeypatch.undo()
    place.run()
    assert os.listdir(path.parent) == []


def test_cargo_target_with_a_repository_inside_is_kept(place: Site) -> None:
    path = cargo(place.scratch / "target")
    git(path / "debug", "init", "-q")
    age(path)

    assert reasons(place.run()) == {"target": "nested_git_repository"}


@pytest.mark.parametrize(
    "use",
    [
        pytest.param(
            lambda path: replace(NOTHING, session_paths=(str(path.parent),)), id="session"
        ),
        pytest.param(
            lambda path: replace(NOTHING, session_paths=(f"{path.parent}/crate",)),
            id="session-beside-it",
        ),
        pytest.param(
            lambda _: replace(NOTHING, attempts=(OpenAttempt("task-1", "", None),)), id="attempt"
        ),
    ],
)
def test_build_output_of_a_folder_in_use_is_kept(
    place: Site, use: Callable[[Path], cleanup_use.InUse]
) -> None:
    path = cargo(place.scratch / "task-1/target")
    age(path)
    place.use = use(path)

    assert reasons(place.run())["target"] in ("live_session", "open_dispatch_attempt")


def test_recent_build_output_in_a_scratch_root_is_kept(place: Site) -> None:
    cargo(place.scratch / "target")
    age(place.scratch, NOW - 47 * 3600)

    assert reasons(place.run()) == {"target": "too_recent"}


@pytest.mark.parametrize("folder", ["elsewhere", "clones/widget"])
def test_build_output_outside_the_configured_roots_is_untouched(place: Site, folder: str) -> None:
    target = cargo(place.root / folder / "target")
    age(target)

    record = place.run()

    assert (record["deleted"], record["kept"]) == ([], [])
    assert target.is_dir()


@pytest.mark.parametrize(
    ("make", "kind"),
    [
        pytest.param(cargo, "cargo_target", id="cargo"),
        pytest.param(quarantine, "quarantine", id="quarantine"),
    ],
)
def test_pinned_target_is_removed(
    place: Site, make: Callable[[Path], Path], kind: TargetKind
) -> None:
    path = make(place.root / "other/pinned")
    age(path, NOW)

    record = place.run(settings=exact(place, path, kind))

    assert [row["reason"] for row in record["deleted"]] == ["exact_target"]
    assert not path.exists()


def test_read_only_folders_are_removed(place: Site) -> None:
    path = quarantine(place.root / "other/pinned")
    (path / "one").chmod(0o500)

    place.run(settings=exact(place, path, "quarantine"))

    assert not path.exists()


def test_pinned_path_that_became_a_link_is_kept(place: Site) -> None:
    path = cargo(place.root / "other/pinned")
    settings = exact(place, path, "cargo_target")
    path.rename(path.with_name("moved"))
    path.symlink_to("moved")

    assert reasons(place.run(settings=settings)) == {"pinned": "not_a_real_directory"}


def test_pinned_target_with_another_inode_is_kept(place: Site) -> None:
    path = cargo(place.root / "other/pinned")

    record = place.run(settings=exact(place, path, "cargo_target", ino=1))

    assert reasons(record) == {"pinned": "identity_mismatch"}


def test_pinned_target_in_use_is_kept(place: Site) -> None:
    path = cargo(place.root / "other/pinned")
    place.use = replace(NOTHING, open_paths={str(path / "debug/app"): "app"})

    record = place.run(settings=exact(place, path, "cargo_target"))

    assert record["kept"][0]["reason"] == "open_files"
    assert record["kept"][0]["detail"] == "app"


def test_pinned_quarantine_that_differs_from_its_inventory_is_kept(place: Site) -> None:
    path = quarantine(place.root / "other/pinned", listed=("one",))

    record = place.run(settings=exact(place, path, "quarantine"))

    assert reasons(record) == {"pinned": "content_mismatch"}


def test_pinned_target_that_is_gone_is_named(place: Site) -> None:
    path = cargo(place.root / "other/pinned")
    settings = exact(place, path, "cargo_target")
    shutil.rmtree(path)

    assert place.run(settings=settings)["absent_targets"] == [str(path)]


def test_removal_does_not_follow_links_out_of_the_tree(place: Site) -> None:
    keep = place.root / "keep"
    keep.mkdir(mode=0o500)
    path = quarantine(place.root / "other/pinned")
    (path / "one/link").symlink_to(keep)

    place.run(settings=exact(place, path, "quarantine"))

    assert not path.exists()
    assert keep.stat().st_mode & 0o777 == 0o500


def test_root_behind_a_link_refuses_the_run(place: Site) -> None:
    link = place.root / "link"
    link.symlink_to(place.work)

    with pytest.raises(cleanup_tree.Unsafe, match="not a real directory"):
        place.run(settings=replace(place.settings, work_roots=(link,)))


def test_new_worktree_at_the_old_place_keeps_its_registration(
    place: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = place.worktree()
    real = cleanup_run.remove

    def remove(*args: object) -> None:
        real(*args)  # type: ignore[arg-type]
        git(place.clone, "worktree", "add", "-q", "-f", str(path), "task")

    monkeypatch.setattr(cleanup_run, "remove", remove)
    record = place.run()

    assert "still registered" in record["errors"][0]
    assert git(path, "status", "--porcelain") == ""


def test_each_deletion_is_saved_before_the_next(place: Site) -> None:
    place.worktree("one")
    place.worktree("two")

    place.run()

    assert [len(record["deleted"]) for record in place.saved] == [0, 1, 2, 2]  # type: ignore[arg-type]
    assert [record["finished_at"] is None for record in place.saved] == [True, True, True, False]
