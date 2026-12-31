import os
import stat
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from slimemold.diagnostics import (
    cleanup_artifacts,
    cleanup_git,
    cleanup_github,
    cleanup_store,
    cleanup_use,
)
from slimemold.diagnostics.cleanup_config import (
    CARGO_TARGET,
    ExactTarget,
    Mode,
    Settings,
    check_placement,
)
from slimemold.diagnostics.cleanup_git import Keep, Link, Records, Worktree
from slimemold.diagnostics.cleanup_tree import (
    HOLDING,
    Held,
    Identity,
    Measured,
    Unsafe,
    held,
    is_holding,
    leftover,
    measure,
    real_directory,
)
from slimemold.runtime.bounded_run import BudgetExpired, Deadline
from slimemold.runtime.events import printable
from slimemold.spores.spore_checkout import identity

WORK_DEPTH = 4
SCRATCH_DEPTH = 6
HOUR = 3600
WORKTREE = "worktree"
REPOSITORY = "git_repository"
DIRECTORY = "directory"
OTHER = "file"
INTERRUPTED = "interrupted_cleanup"
EXACT = "exact_target"
UNCHECKED = (DIRECTORY, OTHER)

type Look = Callable[[], cleanup_use.InUse]
type OpenNames = Callable[[], Mapping[str, str]]


@dataclass(frozen=True)
class Tools:
    home: Path
    env: Mapping[str, str]
    github: cleanup_github.Client
    look: Look
    open_names: OpenNames
    clock: Callable[[], datetime]
    halted: Callable[[], str | None] = lambda: None
    deadline: Deadline | None = None
    temporary: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Candidate:
    path: Path
    kind: str
    root: Path | None = None
    reason: str | None = None
    target: ExactTarget | None = None
    arrived: float = 0.0


@dataclass(frozen=True)
class Verdict:
    identity: Identity
    reason: str
    tree: Worktree | None = None
    pull: int | None = None
    records: Records = field(default_factory=dict)


@dataclass
class Outcome:
    deleted: list[dict[str, object]] = field(default_factory=list)
    kept: list[dict[str, object]] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _partition(
    folder: Path, leaf: Callable[[Path], str | None], depth: int, level: int = 1
) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    with os.scandir(folder) as entries:
        listed = sorted(entries, key=lambda entry: entry.name)
    for entry in listed:
        path = Path(entry.path)
        kind = leaf(path)
        if kind is not None:
            found.append((path, kind))
        elif not entry.is_dir(follow_symlinks=False):
            found.append((path, OTHER))
        else:
            inner: list[tuple[Path, str]] = []
            if level < depth:
                with suppress(OSError):
                    inner = _partition(path, leaf, depth, level + 1)
            known = any(kind not in UNCHECKED for _, kind in inner)
            found += inner if known else [(path, DIRECTORY)]
    return found


def _work_leaf(path: Path) -> str | None:
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            return None
        mode = (path / ".git").lstat().st_mode
    except OSError:
        return None
    return REPOSITORY if stat.S_ISDIR(mode) else WORKTREE


def _scan(
    root: Path, leaf: Callable[[Path], str | None], depth: int, reasons: Mapping[str, str]
) -> list[Candidate]:
    def judge_leaf(path: Path) -> str | None:
        return INTERRUPTED if is_holding(path.name) else leaf(path)

    return [
        Candidate(path, kind, root, reasons.get(kind))
        for path, kind in _partition(root, judge_leaf, depth)
    ]


def _arrived(path: Path, root: Path) -> float:
    # A folder moved here keeps its old times, but not the time its entry changed.
    # Read before the first removal, because a removal changes the folder around it.
    around = [at for at in path.parents if at != root and at.is_relative_to(root)]
    newest = path.lstat().st_ctime
    for at in around:
        info = at.lstat()
        # Every test run adds to pytest's folder, which sets both times; a move sets only one.
        if not cleanup_artifacts.pytest_root(at) or info.st_ctime > info.st_mtime:
            newest = max(newest, info.st_ctime)
    return newest


def _dated(candidate: Candidate) -> Candidate:
    if candidate.reason is not None or candidate.root is None or candidate.kind == INTERRUPTED:
        return candidate
    try:
        return replace(candidate, arrived=_arrived(candidate.path, candidate.root))
    except OSError:
        return replace(candidate, reason="unreadable")


def _leftovers(targets: Sequence[ExactTarget]) -> list[Candidate]:
    parents = sorted({target.path.parent for target in targets})
    return [
        Candidate(path, INTERRUPTED)
        for parent in parents
        for path in sorted(parent.glob(f"{HOLDING}*"))
        if is_holding(path.name)
    ]


def _check_leftover(candidate: Candidate, size: Measured, targets: Sequence[ExactTarget]) -> None:
    left = leftover(candidate.path)
    if left.began is None:
        raise Keep("interrupted_cleanup", "nothing shows that the last check had passed")
    pinned = {(target.path, (target.dev, target.ino)) for target in targets}
    held = None if left.name is None else candidate.path.parent / left.name
    if candidate.root is None and (held, left.identity) not in pinned:
        raise Keep("interrupted_cleanup", "nothing shows that it held an exact target")
    if size.newest_file > left.began:
        raise Keep("interrupted_cleanup", "something was added after the removal began")


def discover(settings: Settings) -> list[Candidate]:
    targets = settings.exact_targets
    found = [Candidate(target.path, target.kind, target=target) for target in targets]
    found += _leftovers(targets)
    other = dict.fromkeys(UNCHECKED, "not_a_git_worktree")
    for root in settings.work_roots:
        reasons = {**other, REPOSITORY: "not_a_linked_worktree"}
        found += _scan(root, _work_leaf, WORK_DEPTH, reasons)
    other = dict.fromkeys(UNCHECKED, "not_a_recognized_artifact")
    for root in settings.scratch_roots:
        scanned = _scan(root, cleanup_artifacts.scratch_artifact, SCRATCH_DEPTH, other)
        found += map(_dated, scanned)
    first: dict[Path, Candidate] = {}
    for candidate in found:
        first.setdefault(candidate.path, candidate)
    return list(first.values())


def check_roots(settings: Settings, home: Path, temporary: Sequence[Path]) -> None:
    check_placement(settings, home=home, temporary=temporary)
    for root in (*settings.work_roots, *settings.clone_roots, *settings.scratch_roots):
        try:
            info = real_directory(root)
        except (OSError, Unsafe) as exc:
            raise Unsafe(f"{root}: {exc}") from None
        if info.st_uid != os.getuid():
            raise Unsafe(f"{root}: owned by another account")


def probes(settings: Settings) -> tuple[Path, ...]:
    parents = {
        target.path.parent for target in settings.exact_targets if os.path.lexists(target.path)
    }
    roots = (*settings.work_roots, *settings.clone_roots, *settings.scratch_roots)
    return tuple(dict.fromkeys((*roots, *sorted(parents))))


def _identified(candidate: Candidate) -> Identity:
    try:
        info = real_directory(candidate.path)
    except (OSError, Unsafe) as exc:
        raise Keep("not_a_real_directory", printable(exc)) from None
    if info.st_uid != os.getuid():
        raise Keep("foreign_owner")
    target = candidate.target
    if target is not None and (
        identity(info) != (target.dev, target.ino)
        or target.path.name not in os.listdir(target.path.parent)
    ):
        raise Keep("identity_mismatch")
    return identity(info)


def _check_tree(candidate: Candidate, size: Measured) -> None:
    # Tests make repositories of their own, and an exact target was looked at by a person.
    if candidate.kind in (WORKTREE, CARGO_TARGET) and candidate.target is None and size.nested_git:
        raise Keep("nested_git_repository")
    if size.foreign_mount:
        raise Keep("crosses_filesystem")
    if size.foreign_owner:
        raise Keep("foreign_owner")


def _check_use(use: cleanup_use.InUse, candidate: Candidate, home: Path) -> None:
    part = candidate.kind not in (WORKTREE, INTERRUPTED)
    place = cleanup_use.Place(candidate.path, home, candidate.root, part)
    if (used := cleanup_use.reason(use, place)) is not None:
        raise Keep(*used)


def _check_registration(use: cleanup_use.InUse, tree: Worktree | None, home: Path) -> None:
    if tree is None:
        return
    place = cleanup_use.Place(tree.link.admin, home)
    if (used := cleanup_use.reason(use, place)) is not None:
        raise Keep(*used)


def _check_age(newest: float, hours: int, tools: Tools) -> None:
    if tools.clock().timestamp() - newest < hours * HOUR:
        raise Keep("too_recent")


def _judge_worktree(
    candidate: Candidate, size: Measured, settings: Settings, tools: Tools, found: Identity
) -> Verdict:
    path = candidate.path
    tree, ignored = cleanup_git.inspect(path, settings.clone_roots, tools.env, tools.deadline)
    if (name := cleanup_artifacts.unrecognized(path, ignored)) is not None:
        raise Keep("unrecognized_ignored_files", name)
    records = cleanup_git.records(tree.link.admin)
    newest = max(size.shallow_newest, cleanup_git.newest(records))
    _check_age(newest, settings.worktree_min_age_hours, tools)
    pull = cleanup_github.finished(tree, tools.github)
    return Verdict(found, f"pull_request_{pull.state.lower()}", tree, pull.number, records)


def settled(candidate: Candidate, size: Measured) -> float:
    if candidate.arrived:
        return max(size.newest, size.changed, candidate.arrived)
    return size.newest


def judge(
    candidate: Candidate,
    size: Measured,
    settings: Settings,
    tools: Tools,
    use: cleanup_use.InUse,
) -> Verdict:
    found = _identified(candidate)
    _check_tree(candidate, size)
    _check_use(use, candidate, tools.home)
    if candidate.kind == INTERRUPTED:
        _check_leftover(candidate, size, settings.exact_targets)
        return Verdict(found, "interrupted_removal")
    if candidate.kind == WORKTREE:
        verdict = _judge_worktree(candidate, size, settings, tools, found)
        _check_registration(use, verdict.tree, tools.home)
        return verdict
    if candidate.target is not None:
        cargo = candidate.target.kind == CARGO_TARGET
        check = cleanup_artifacts.cargo_target if cargo else cleanup_artifacts.quarantine
        if not check(candidate.path):
            raise Keep("content_mismatch")
        return Verdict(found, EXACT)
    if cleanup_artifacts.scratch_artifact(candidate.path) != candidate.kind:
        raise Keep("not_a_recognized_artifact")
    newest = max(settled(candidate, size), candidate.path.lstat().st_ctime)
    _check_age(newest, settings.scratch_min_age_hours, tools)
    return Verdict(found, "stale_build_output")


def row(
    candidate: Candidate, size: int | None, reason: str, detail: str | None = None
) -> dict[str, object]:
    return {
        "path": printable(candidate.path),
        "kind": candidate.kind,
        "allocated_bytes": size,
        "reason": reason,
        **({"detail": printable(detail)} if detail else {}),
    }


def deleted_row(candidate: Candidate, size: int, verdict: Verdict) -> dict[str, object]:
    tree = verdict.tree
    facts = (
        {}
        if tree is None
        else {
            "repo": tree.slug,
            "branch": tree.branch,
            "pr_number": verdict.pull,
            "head_sha": tree.head,
        }
    )
    return {**row(candidate, size, verdict.reason), **facts}


def _holder(tools: Tools, *places: Path) -> str | None:
    names = tools.open_names()
    found = (cleanup_use.holder(names, str(place)) for place in places)
    return next((command for command in found if command is not None), None)


def deregister(link: Link, worktree: Path, before: Records, tools: Tools) -> None:
    if os.path.lexists(worktree):
        raise Unsafe("a new entry took the place of the removed worktree")
    if (
        os.path.normpath(link.admin / cleanup_git.link_line(link.admin / "gitdir"))
        != str(worktree / ".git")
        or cleanup_git.records(link.admin) != before
    ):
        raise Unsafe("the registration changed")
    with held(link.admin, link.admin_identity) as item:
        moved = link.admin.parent / item.holding / item.name
        try:
            if (command := _holder(tools, moved, link.admin)) is not None:
                raise Unsafe(f"the registration is in use by {command}")
            if cleanup_git.records(moved) != before:
                raise Unsafe("the registration changed")
        except BaseException:
            item.put_back()
            raise
        item.remove()


def _check_held(item: Held, path: Path, size: Measured, verdict: Verdict, tools: Tools) -> None:
    moved = path.parent / item.holding / item.name
    tree = verdict.tree
    places = (moved, path) if tree is None else (moved, path, tree.link.admin)
    try:
        if (command := _holder(tools, *places)) is not None:
            raise Keep("open_files", command)
        # Nothing reaches the tree by its old name any more, so this comparison is final.
        if measure(moved, deadline=tools.deadline) != size:
            raise Keep("changed_during_run")
        if (halt := tools.halted()) is not None:
            raise Keep(halt)
        # Git keeps a lock, a commit or a new branch outside the tree.
        if tree is not None and cleanup_git.records(tree.link.admin) != verdict.records:
            raise Keep("changed_during_run", "Git's records of the worktree")
    except BaseException:
        item.put_back()
        raise


def remove(candidate: Candidate, size: Measured, verdict: Verdict, tools: Tools) -> None:
    with held(candidate.path, verdict.identity) as item:
        _check_held(item, candidate.path, size, verdict, tools)
        item.remove()


class Run:
    def __init__(self, settings: Settings, tools: Tools, save: Callable[[Outcome], None]) -> None:
        self.settings = settings
        self.tools = tools
        self.save = save
        self.outcome = Outcome()

    def error(self, text: str) -> None:
        if (shown := printable(text)) not in self.outcome.errors:
            self.outcome.errors.append(shown)

    def size(self, path: Path) -> Measured:
        return measure(path, deadline=self.tools.deadline)

    def first(
        self, candidate: Candidate, use: cleanup_use.InUse | None
    ) -> tuple[Measured, Verdict] | None:
        size: Measured | None = None
        try:
            size = self.size(candidate.path)
            if candidate.reason is not None:
                raise Keep(candidate.reason)
            if use is None:
                raise Keep("in_use_unknown")
            return size, judge(candidate, size, self.settings, self.tools, use)
        except Keep as keep:
            self.keep(candidate, size, keep)
        except OSError as exc:
            self.keep(candidate, size, Keep("unreadable", type(exc).__name__))
        except BudgetExpired:
            self.error("the run stopped at its time limit")
            self.keep(candidate, size, Keep("time_limit"))
        return None

    def keep(self, candidate: Candidate, size: Measured | None, keep: Keep) -> None:
        if size is None:
            self.outcome.kept.append(row(candidate, None, keep.reason, keep.detail))
            return
        idle = max(0, int((self.tools.clock().timestamp() - self.touched(candidate, size)) // HOUR))
        found = row(candidate, size.allocated_bytes, keep.reason, keep.detail)
        self.outcome.kept.append({**found, "idle_hours": idle})

    def touched(self, candidate: Candidate, size: Measured) -> float:
        if candidate.kind != WORKTREE:
            return settled(candidate, size)
        try:
            link = cleanup_git.read_link(candidate.path, self.settings.clone_roots)
            return max(size.shallow_newest, cleanup_git.newest(cleanup_git.records(link.admin)))
        except (Keep, OSError):
            return size.shallow_newest

    def delete(
        self, candidate: Candidate, size: Measured, verdict: Verdict, use: cleanup_use.InUse
    ) -> None:
        try:
            if (halt := self.tools.halted()) is not None:
                raise Keep(halt)
            again = self.size(candidate.path)
            if judge(candidate, again, self.settings, self.tools, use) != verdict:
                raise Keep("changed_during_run")
            # What is in use is looked at last, because only that can change without a trace.
            now = self.tools.look()
            _check_use(now, candidate, self.tools.home)
            _check_registration(now, verdict.tree, self.tools.home)
            remove(candidate, again, verdict, self.tools)
        except Keep as keep:
            self.keep(candidate, size, keep)
            return
        except cleanup_use.Unknown as exc:
            self.error(str(exc))
            self.keep(candidate, size, Keep("in_use_unknown"))
            return
        except BudgetExpired:
            self.error("the run stopped at its time limit")
            self.keep(candidate, size, Keep("time_limit"))
            return
        except (OSError, Unsafe) as exc:
            self.error(f"{candidate.path}: {exc}")
            self.keep(candidate, size, Keep("removal_failed", str(exc)))
            return
        self.outcome.deleted.append(deleted_row(candidate, again.allocated_bytes, verdict))
        if verdict.tree is not None:
            try:
                deregister(verdict.tree.link, candidate.path, verdict.records, self.tools)
            except (Keep, OSError, ValueError) as exc:
                self.error(f"{candidate.path}: removed, but still registered: {exc}")
        self.save(self.outcome)

    def execute(self, *, apply: bool) -> Outcome:
        use: cleanup_use.InUse | None = None
        try:
            use = self.tools.look()
        except cleanup_use.Unknown as exc:
            self.error(str(exc))
        for candidate in discover(self.settings):
            if candidate.target is not None and not os.path.lexists(candidate.path):
                self.outcome.absent.append(printable(candidate.path))
                continue
            judged = self.first(candidate, use)
            if judged is None or use is None:
                continue
            size, verdict = judged
            if apply:
                self.delete(candidate, size, verdict, use)
            else:
                self.outcome.deleted.append(deleted_row(candidate, size.allocated_bytes, verdict))
        return self.outcome


def disk(settings: Settings) -> list[dict[str, object]]:
    places: dict[int, Path] = {}
    parents = (target.path.parent for target in settings.exact_targets)
    for path in (*settings.work_roots, *settings.scratch_roots, *parents):
        if path.is_dir():
            places.setdefault(path.stat().st_dev, path)
    found: list[dict[str, object]] = []
    for path in places.values():
        volume = os.statvfs(path)
        found.append(
            {
                "path": printable(path),
                "total_bytes": volume.f_blocks * volume.f_frsize,
                "free_bytes": volume.f_bfree * volume.f_frsize,
                "available_bytes": volume.f_bavail * volume.f_frsize,
            }
        )
    return found


def execute(
    settings: Settings,
    mode: Mode,
    tools: Tools,
    *,
    started: datetime,
    save: Callable[[cleanup_store.Record], None],
) -> cleanup_store.Record:
    check_roots(settings, tools.home, tools.temporary)
    before = disk(settings)

    def record(outcome: Outcome, finished: datetime | None) -> cleanup_store.Record:
        def size(item: Mapping[str, object]) -> int:
            allocated = item["allocated_bytes"]
            return allocated if isinstance(allocated, int) else -1

        return {
            "schema_version": cleanup_store.SCHEMA_VERSION,
            "mode": mode,
            "started_at": int(started.timestamp()),
            "finished_at": int(finished.timestamp()) if finished is not None else None,
            "disk_before": before,
            "disk_after": disk(settings) if finished is not None else None,
            "deleted": list(outcome.deleted),
            "total_deleted_bytes": sum(size(item) for item in outcome.deleted),
            "kept": sorted(outcome.kept, key=lambda item: (-size(item), str(item["path"]))),
            "absent_targets": list(outcome.absent),
            "errors": list(outcome.errors),
        }

    save(record(Outcome(), None))
    run = Run(settings, tools, lambda outcome: save(record(outcome, None)))
    done = record(run.execute(apply=mode == "apply"), tools.clock())
    save(done)
    return done
