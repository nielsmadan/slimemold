import os
import re
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched, takewhile
from pathlib import Path

from slimemold.diagnostics.cleanup_tree import Identity, real_directory
from slimemold.runtime.bounded_run import (
    BoundedRunError,
    BudgetExpired,
    Deadline,
    remaining,
    run_bounded,
)
from slimemold.runtime.files import read_file
from slimemold.spores.spore_checkout import (
    OPERATION_IN_PROGRESS,
    REFLOG_FIELDS,
    git_environment,
    identity,
)

GIT_SECONDS = 120
MAX_GIT = 256 * 1024 * 1024
MAX_LINK = 4096
MAX_REFLOG = 64 * 1024 * 1024
MISSING = 1
OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
SLUG = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?"
REMOTE = re.compile(
    rf"(?:https://github\.com/|ssh://git@github\.com/|(?:git@)?github\.com:)({SLUG})(?:\.git)?/?"
)
BRANCH = "refs/heads/"
IN_PROGRESS = (
    *sorted(OPERATION_IN_PROGRESS),
    "REBASE_HEAD",
    "BISECT_LOG",
    "index.lock",
    "HEAD.lock",
)
MOVED = re.compile(rb"(?:checkout|reset|clone|branch)\b")
REBASE_STEP = re.compile(
    rb"(?:rebase|pull)\b[^:]* "
    rb"\((start|pick|edit|reword|squash|fixup|merge|reset|continue|finish|abort)\):"
)
REBASE_ENDS = (b"start", b"finish", b"abort")
UNRELATED = (None, b"start", b"abort", b"reset")
TIPS_AT_ONCE = 1000
NOTHING = b"0"


# No ValueError: the readers it passes through turn those into complaints of their own.
class Keep(Exception):
    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Link:
    clone: Path
    admin: Path
    admin_identity: Identity


@dataclass(frozen=True)
class Worktree:
    link: Link
    head: str
    branch: str | None
    slug: str
    source: str


def run(
    cwd: Path,
    env: Mapping[str, str],
    *args: str,
    extra: Mapping[str, str] | None = None,
    deadline: Deadline | None = None,
    missing: bool = False,
) -> bytes | None:
    effective = {
        **git_environment(env, remote=False),
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CEILING_DIRECTORIES": str(cwd.parent),
        **(extra or {}),
    }
    options = ("core.fsmonitor=false", "core.untrackedCache=false", f"core.hooksPath={os.devnull}")
    argv = ["git", "--no-pager", "--no-optional-locks"]
    for option in options:
        argv += ["-c", option]
    try:
        result = run_bounded(
            [*argv, *args],
            cwd=cwd,
            env=effective,
            timeout_seconds=remaining(deadline, GIT_SECONDS),
            max_stdout_bytes=MAX_GIT,
            max_stderr_bytes=4096,
        )
    except BudgetExpired:
        raise
    except BoundedRunError as exc:
        raise Keep("git_unreadable", f"git {args[0]}: {exc}") from None
    if missing and result.returncode == MISSING and not result.stdout:
        return None
    if result.returncode:
        raise Keep("git_unreadable", f"git {args[0]} exited {result.returncode}")
    return result.stdout


def output(
    cwd: Path,
    env: Mapping[str, str],
    *args: str,
    extra: Mapping[str, str] | None = None,
    deadline: Deadline | None = None,
) -> bytes:
    return run(cwd, env, *args, extra=extra, deadline=deadline) or b""


def in_worktree(admin: Path, worktree: Path) -> dict[str, str]:
    # Named outright, because a setting could send Git to another folder.
    return {"GIT_DIR": str(admin), "GIT_WORK_TREE": str(worktree)}


def link_line(path: Path) -> str:
    raw = read_file(path, MAX_LINK)
    if raw is None:
        raise Keep("not_a_linked_worktree")
    return os.fsdecode(raw).removesuffix("\n")


def read_link(worktree: Path, clone_roots: Sequence[Path]) -> Link:
    try:
        text = link_line(worktree / ".git")
        if not text.startswith("gitdir: "):
            raise Keep("not_a_linked_worktree")
        named = Path(os.path.normpath(worktree / text.removeprefix("gitdir: ")))
        admin = named.resolve(strict=True)
        clone = admin.parent.parent.parent
        if admin.parent != clone / ".git/worktrees":
            raise Keep("not_a_linked_worktree")
        if not any(clone.is_relative_to(root) for root in clone_roots):
            raise Keep("clone_outside_clone_roots")
        info = real_directory(admin)
        if info.st_uid != os.getuid():
            raise Keep("foreign_owner")
        if (
            Path(os.path.normpath(admin / link_line(admin / "commondir"))) != clone / ".git"
            or Path(os.path.normpath(admin / link_line(admin / "gitdir"))) != worktree / ".git"
        ):
            raise Keep("registration_mismatch")
    except (OSError, ValueError) as exc:
        raise Keep("not_a_linked_worktree", type(exc).__name__) from None
    return Link(clone, admin, identity(info))


def registered(
    link: Link, worktree: Path, env: Mapping[str, str], deadline: Deadline | None
) -> tuple[str, str | None]:
    listing = output(link.clone, env, "worktree", "list", "--porcelain", "-z", deadline=deadline)
    for block in listing.split(b"\0\0"):
        fields = {
            key: value
            for key, _, value in (line.partition(b" ") for line in block.split(b"\0") if line)
        }
        if fields.get(b"worktree") != os.fsencode(worktree):
            continue
        if b"locked" in fields or os.path.lexists(link.admin / "locked"):
            raise Keep("locked_worktree")
        if b"prunable" in fields or b"bare" in fields:
            raise Keep("registration_mismatch")
        head = fields.get(b"HEAD", b"").decode("ascii", "replace")
        if OID.fullmatch(head) is None:
            raise Keep("git_unreadable", "worktree list names no HEAD")
        branch = fields.get(b"branch")
        if branch is None:
            if b"detached" not in fields:
                raise Keep("git_unreadable", "worktree list names no branch")
            return head, None
        name = os.fsdecode(branch)
        if not name.startswith(BRANCH):
            raise Keep("git_unreadable", "HEAD is on something other than a branch")
        return head, name.removeprefix(BRANCH)
    raise Keep("not_registered")


def check_operations(admin: Path) -> None:
    for name in IN_PROGRESS:
        if os.path.lexists(admin / name):
            raise Keep("git_operation_in_progress", name)
    if os.path.lexists(admin / "modules"):
        raise Keep("submodules")
    refs = admin / "refs"
    if os.path.lexists(refs) and any(_files(refs)):
        raise Keep("worktree_refs")


def github_slug(url: str) -> str | None:
    found = REMOTE.fullmatch(url)
    return found[1] if found is not None and ".." not in found[1] else None


def _config(clone: Path, env: Mapping[str, str], key: str, deadline: Deadline | None) -> str | None:
    raw = run(
        clone,
        env,
        "config",
        "--local",
        "--no-includes",
        "--get-all",
        key,
        deadline=deadline,
        missing=True,
    )
    if raw is None:
        return None
    lines = os.fsdecode(raw).splitlines()
    if len(lines) != 1:
        raise Keep("unsupported_remote", f"{key} is set more than once")
    return lines[0]


def repositories(
    clone: Path, branch: str | None, env: Mapping[str, str], deadline: Deadline | None
) -> tuple[str, str]:
    def slug_of(remote: str) -> str:
        url = _config(clone, env, f"remote.{remote}.pushurl", deadline) or _config(
            clone, env, f"remote.{remote}.url", deadline
        )
        found = github_slug(url if url is not None else remote)
        if found is None:
            raise Keep("unsupported_remote")
        return found

    fetched = _config(clone, env, "remote.origin.url", deadline)
    base = github_slug(fetched) if fetched is not None else None
    if base is None:
        raise Keep("unsupported_remote")
    if branch is None:
        return base, base
    keys = (f"branch.{branch}.pushRemote", "remote.pushDefault", f"branch.{branch}.remote")
    for key in keys:
        remote = _config(clone, env, key, deadline)
        if remote and remote != ".":
            return base, slug_of(remote)
    return base, slug_of("origin")


def _entries(raw: bytes) -> list[str]:
    return [os.fsdecode(item) for item in raw.split(b"\0") if item]


def check_filters(
    worktree: Path, place: Mapping[str, str], env: Mapping[str, str], deadline: Deadline | None
) -> None:
    # A filter can hide a change, and Git would run it as a program.
    found = run(
        worktree,
        env,
        "config",
        "--includes",
        "--name-only",
        "--get-regexp",
        r"^filter\.",
        extra=place,
        deadline=deadline,
        missing=True,
    )
    if found is not None:
        raise Keep("custom_filter", os.fsdecode(found.split(b"\n", 1)[0]))


def ignored_files(
    admin: Path, worktree: Path, env: Mapping[str, str], deadline: Deadline | None = None
) -> list[str]:
    place = in_worktree(admin, worktree)
    check_filters(worktree, place, env, deadline)
    if output(
        worktree,
        env,
        "diff-index",
        "--cached",
        "--name-only",
        "--no-ext-diff",
        "--ignore-submodules=none",
        "HEAD",
        "--",
        extra=place,
        deadline=deadline,
    ):
        raise Keep("staged_changes")
    with tempfile.TemporaryDirectory(prefix="slimemold-cleanup-") as temporary:
        # A fresh index makes Git read every file: the real one may hold flags that hide changes.
        extra = {**place, "GIT_INDEX_FILE": str(Path(temporary) / "index")}
        output(worktree, env, "read-tree", "HEAD", extra=extra, deadline=deadline)
        staged = output(worktree, env, "ls-files", "--stage", "-z", extra=extra, deadline=deadline)
        if any(entry.startswith("160000 ") for entry in _entries(staged)):
            raise Keep("submodules")
        status = output(
            worktree,
            env,
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--ignored=matching",
            "--untracked-files=all",
            "--ignore-submodules=none",
            extra=extra,
            deadline=deadline,
        )
    ignored: list[str] = []
    for entry in _entries(status):
        code, name = entry[:2], entry[3:]
        if code == "!!":
            ignored.append(name)
        elif code == "??":
            raise Keep("untracked_files", name)
        else:
            raise Keep("modified_files", name)
    return ignored


def authored(log: bytes) -> set[str]:
    entries: list[tuple[str | None, bytes]] = []
    for line in log.split(b"\n"):
        if not line:
            continue
        entry, _, message = line.partition(b"\t")
        fields = entry.split(b" ", 2)
        new = fields[1].decode("ascii", "replace") if len(fields) == REFLOG_FIELDS else ""
        if OID.fullmatch(new) is None:
            raise Keep("git_unreadable", "the worktree has an invalid reflog")
        # A new worktree starts with an entry from nothing that has no message.
        created = not message and not fields[0].strip(NOTHING)
        entries.append((None if created or MOVED.match(message) else new, message))
    steps = [(_step(message), message) for _, message in entries]
    return {
        new for at, (new, _) in enumerate(entries) if new is not None and not _replaced(steps[at:])
    }


def _step(message: bytes) -> bytes | None:
    found = REBASE_STEP.match(message)
    return found[1] if found is not None else None


def _replaced(steps: Sequence[tuple[bytes | None, bytes]]) -> bool:
    # A rebase writes many commits on its way, and only its result matters once it has one.
    (own, _), *after = steps
    if own is None:
        return False
    rest = takewhile(lambda item: item[0] is not None or item[1].startswith(b"commit"), after)
    end = next((step for step, _ in rest if step in REBASE_ENDS), None)
    # Without a result, a step matters unless the next one was built on it.
    return end == b"finish" or (bool(after) and after[0][0] not in UNRELATED)


def _files(root: Path) -> Iterator[Path]:
    # os.walk passes over a folder it cannot read unless it is told not to.
    def refuse(exc: OSError) -> None:
        raise Keep("git_unreadable", type(exc).__name__)

    for folder, _, names in os.walk(root, onerror=refuse):
        for name in names:
            yield Path(folder, name)


def _log(path: Path) -> bytes | None:
    try:
        return read_file(path, MAX_REFLOG)
    except (OSError, ValueError) as exc:
        raise Keep("git_unreadable", f"reflog: {type(exc).__name__}") from None


def check_saved(link: Link, env: Mapping[str, str], deadline: Deadline | None = None) -> None:
    log = _log(link.admin / "logs/HEAD")
    if log is None:
        raise Keep("git_unreadable", "the worktree has no reflog")
    lost = _unreachable(link, authored(log), (), env, deadline)
    if not lost:
        return
    # A squash or an amend leaves the old commits to the reflog of the branch.
    for tips in batched(sorted(_branch_history(link.clone)), TIPS_AT_ONCE, strict=False):
        lost = _unreachable(link, lost, tips, env, deadline)
        if not lost:
            return
    raise Keep("unsaved_worktree_commits", min(lost))


def _branch_history(clone: Path) -> set[str]:
    found: set[str] = set()
    logs = clone / ".git/logs" / BRANCH.rstrip("/")
    for path in _files(logs) if os.path.lexists(logs) else ():
        for line in (_log(path) or b"").split(b"\n"):
            found |= {field.decode("ascii", "replace") for field in line.split(b" ", 2)[:2]}
    return {oid for oid in found if OID.fullmatch(oid) and oid.strip("0")}


def _unreachable(
    link: Link,
    commits: set[str],
    tips: Sequence[str],
    env: Mapping[str, str],
    deadline: Deadline | None,
) -> set[str]:
    if not commits:
        return set()
    listed = output(
        link.clone,
        env,
        "rev-list",
        "--ignore-missing",
        *sorted(commits),
        "--not",
        "--branches",
        "--tags",
        "--remotes",
        *tips,
        deadline=deadline,
    )
    return commits & set(listed.decode("ascii", "replace").split("\n"))


def inspect(
    worktree: Path,
    clone_roots: Sequence[Path],
    env: Mapping[str, str],
    deadline: Deadline | None = None,
) -> tuple[Worktree, list[str]]:
    link = read_link(worktree, clone_roots)
    head, branch = registered(link, worktree, env, deadline)
    if os.path.lexists(worktree / ".gitmodules"):
        raise Keep("submodules")
    check_operations(link.admin)
    ignored = ignored_files(link.admin, worktree, env, deadline)
    check_saved(link, env, deadline)
    slug, source = repositories(link.clone, branch, env, deadline)
    return Worktree(link, head, branch, slug, source), ignored


type Records = dict[str, tuple[int, int, int]]


def records(admin: Path) -> Records:
    found: Records = {}
    for path in _files(admin):
        info = path.lstat()
        found[str(path.relative_to(admin))] = (info.st_ino, info.st_size, info.st_mtime_ns)
    if not found:
        raise Keep("registration_mismatch")
    return found


def newest(found: Records) -> float:
    # A mere `git status` rewrites the index.
    return max(at for name, (_, _, at) in found.items() if name != "index") / 1_000_000_000
