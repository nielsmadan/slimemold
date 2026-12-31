import concurrent.futures
import json
import os
import re
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from slimemold.reviews.pull_list import Entry, plain, shown
from slimemold.runtime.bounded_run import BudgetExpired, Deadline, run_bounded
from slimemold.spores import spore_checkout

SECONDS = 5.0
TEXT_SECONDS = 2.0
CLONE_SECONDS = 3.0
WORKERS = 4
TEXT_LIMIT = 1024 * 1024
STORED_LIMIT = 1024 * 1024
LINE = 1000
MAX_PUSHES = 20
MAX_SUBJECTS = 20
MAX_FILES = 100
SUBJECT = 140
PATH = 300
NO_COMMIT = "0" * 40
SEGMENT = r"(?!\.\.?/)[A-Za-z0-9._+][A-Za-z0-9._+-]*/"
COMMAND = re.compile(
    rf"git -C (?P<clone>(?:~/|/)(?:{SEGMENT})*(?!\.\.? )[A-Za-z0-9._+][A-Za-z0-9._+-]*) push "
    r"git@github\.com:(?P<repository>[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9._-]*)\.git "
    r"(?P<commit>[0-9a-f]{40}):refs/heads/"
    r"(?P<branch>[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)*)"
)
GIT, PUSH = (re.compile(rf"\b{word}\b", re.IGNORECASE) for word in ("git", "push"))
ORIGIN = re.compile(
    r"(?:git@github\.com:|ssh://git@github\.com/|https://(?:[^/@\s]+@)?github\.com/)"
    r"([^/\s]+/[^/\s]+?)(?:\.git)?/?"
)


@dataclass(frozen=True)
class File:
    path: str
    added: int | None
    removed: int | None


@dataclass(frozen=True)
class Changes:
    base: str
    subjects: tuple[str, ...]
    files: tuple[File, ...]
    cut: bool = False


@dataclass(frozen=True)
class Push:
    clone: str
    repository: str
    commit: str
    branch: str
    pulled: bool = False
    default: str | None = None
    changes: Changes | None = None

    @property
    def command(self) -> str:
        return (
            f"git -C {self.clone} push git@github.com:{self.repository}.git "
            f"{self.commit}:refs/heads/{self.branch}"
        )

    @property
    def listed(self) -> bool:
        return not self.pulled and self.default is not None and self.default != self.branch

    def entry(self) -> dict[str, object]:
        changes = self.changes
        return {
            "repository": self.repository,
            "branch": self.branch,
            "commit": self.commit,
            "command": self.command,
            "subjects": None if changes is None else list(changes.subjects),
            "files": None if changes is None else [asdict(file) for file in changes.files],
            **({"cut": True} if changes is not None and changes.cut else {}),
        }


@dataclass(frozen=True)
class Record:
    updated: int | None
    tried_at: float
    read: bool = False
    pushes: tuple[Push, ...] = ()
    whole: bool | None = None


type Records = Mapping[str, Record]


@dataclass(frozen=True)
class Context:
    command: tuple[str, ...]
    env: Mapping[str, str]
    defaults: Mapping[str, str]
    now: float


def parse_line(line: str) -> Push | None:
    found = COMMAND.fullmatch(line) if len(line) <= LINE else None
    if found is None:
        return None
    push = Push(found["clone"], found["repository"], found["commit"], found["branch"])
    name = push.repository.partition("/")[2]
    if (
        push.commit == NO_COMMIT
        or push.branch == "HEAD"
        or any(".." in part for part in (push.clone, push.repository, push.branch))
        or name.endswith((".git", "."))
        or any(part.endswith((".lock", ".")) for part in push.branch.split("/"))
    ):
        return None
    return push


def parse(text: str) -> tuple[Push, ...]:
    found = (parse_line(line) for line in text.split("\n"))
    return tuple(dict.fromkeys(push for push in found if push is not None))[:MAX_PUSHES]


def like_push(line: str) -> bool:
    git = GIT.search(line)
    return "refs/heads/" in line.lower() or (
        git is not None and PUSH.search(line, git.end()) is not None
    )


def continued(lines: Sequence[str]) -> list[list[str]]:
    groups: list[list[str]] = []
    more = False
    for line in lines:
        bare = line.rstrip(" \t\r")
        part = bare.removesuffix("\\")
        if more:
            groups[-1].append(part)
        elif part != bare:
            groups.append([part])
        more = part != bare
    return groups


def understood(text: str) -> bool:
    lines = text.split("\n")
    found = [(parse_line(line), line) for line in lines]
    # A shell joins continued lines, which the parser reads one by one and so never accepts.
    joined = (space.join(parts) for parts in continued(lines) for space in ("", " "))
    return (
        len({push for push, _ in found if push is not None}) <= MAX_PUSHES
        and not any(push is None and like_push(line) for push, line in found)
        and not any(map(like_push, joined))
    )


def read_text(key: str, context: Context, deadline: Deadline) -> str:
    result = run_bounded(
        [*context.command, key],
        env={k: context.env[k] for k in ("PATH", "HOME", "LANG") if k in context.env},
        timeout_seconds=deadline.left(TEXT_SECONDS),
        max_stdout_bytes=TEXT_LIMIT,
        max_stderr_bytes=0,
    )
    if result.returncode:
        raise ValueError(f"text command exited with status {result.returncode}")
    return result.stdout.decode()


def clone_path(clone: str, home: str | None) -> str:
    if not clone.startswith("~/"):
        return clone
    if not home or not os.path.isabs(home):
        raise ValueError("no home directory")
    return os.path.join(home, clone[2:])


def count(value: bytes) -> int | None:
    return None if value == b"-" else int(value)


def changed_files(raw: bytes) -> tuple[File, ...]:
    rows = (row.split(b"\t", 2) for row in raw.split(b"\0")[: MAX_FILES + 1] if row)
    return tuple(
        File(shown(path.decode(errors="replace"), PATH), count(added), count(removed))
        for added, removed, path in rows
    )


def read_changes(push: Push, env: Mapping[str, str], deadline: Deadline) -> Changes:
    clone = clone_path(push.clone, env.get("HOME"))

    def git(*args: str) -> bytes:
        # Git enters the clone itself, so a path that hangs cannot outlast the deadline.
        return spore_checkout.git(
            Path("/"), env, "-C", clone, "-c", "core.fsmonitor=false", *args, deadline=deadline
        )

    origin = git("config", "--local", "--no-includes", "--get-all", "remote.origin.url")
    source = ORIGIN.fullmatch(origin.decode().removesuffix("\n"))
    if source is None or source[1].lower() != push.repository.lower():
        raise ValueError("the clone belongs to another repository")
    named = git(
        "rev-parse", f"refs/remotes/origin/{push.default}^{{commit}}", f"{push.commit}^{{commit}}"
    )
    tip, commit = named.decode().split()
    if commit != push.commit:
        raise ValueError("the pushed object is not a commit")
    if push.changes is not None and push.changes.base == tip:
        return push.changes
    shared = git("merge-base", tip, push.commit).decode().strip()
    log = git("rev-list", f"--max-count={MAX_SUBJECTS + 1}", "--format=%s", f"{tip}..{push.commit}")
    subjects = log.decode(errors="replace").split("\n")[1::2]
    files = changed_files(
        git(
            "diff-tree",
            "-r",
            "-z",
            "--numstat",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
            shared,
            push.commit,
        )
    )
    return Changes(
        tip,
        tuple(plain(subject, SUBJECT) for subject in subjects[:MAX_SUBJECTS]),
        files[:MAX_FILES],
        len(subjects) > MAX_SUBJECTS or len(files) > MAX_FILES,
    )


def compared(push: Push, context: Context, deadline: Deadline) -> Push:
    push = replace(push, default=context.defaults.get(push.repository.lower()))
    if not push.listed:
        return push
    try:
        own = Deadline(min(deadline.at, deadline.monotonic() + CLONE_SECONDS))
        return replace(push, changes=read_changes(push, context.env, own))
    except (BudgetExpired, OSError, ValueError):
        return replace(push, changes=None)


def carried(found: Sequence[Push], before: Record | None) -> tuple[Push, ...]:
    known = {push.command: push for push in (before.pushes if before else ())}
    return tuple(known.get(push.command, push) for push in found)


def read_task(
    key: str, updated: int | None, before: Record | None, context: Context, deadline: Deadline
) -> Record:
    before = before or Record(None, 0.0)
    tried_at = before.tried_at if deadline.expired() else context.now
    pushes, whole = before.pushes, before.whole
    known = before.read and updated is not None and before.updated == updated
    if not known or whole is None:
        try:
            text = read_text(key, context, deadline)
            pushes, whole = carried(parse(text), before), understood(text)
        except (BudgetExpired, OSError, ValueError):
            if not known:
                return Record(None, tried_at, pushes=pushes)
    return Record(
        updated, tried_at, True, tuple(compared(push, context, deadline) for push in pushes), whole
    )


def refreshed(
    tasks: Mapping[str, int | None], before: Records, context: Context, until: float
) -> dict[str, Record]:
    deadline = Deadline(min(until, time.monotonic() + SECONDS))
    # The longest untried first, so slow tasks cannot keep the others from being read.
    order = sorted(tasks, key=lambda key: before[key].tried_at if key in before else 0.0)
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as executor:
        found = executor.map(
            lambda key: read_task(key, tasks[key], before.get(key), context, deadline), order
        )
        return dict(zip(order, found, strict=True))


def unread(records: Records) -> dict[str, Record]:
    return {key: replace(record, read=False) for key, record in records.items()}


def waiting_branches(records: Records) -> tuple[tuple[str, str], ...]:
    return tuple(
        dict.fromkeys(
            (push.repository.lower(), push.branch)
            for record in records.values()
            if record.read
            for push in record.pushes
            if push.listed
        )
    )


def pulled_heads(pulls: Mapping[str, Entry]) -> set[tuple[str, str]]:
    return {
        (slug.lower(), pull.head)
        for slug, entry in pulls.items()
        for pull in entry.pulls
        if pull.head is not None
    }


def settled(
    records: Records,
    defaults: Mapping[str, str],
    heads: Collection[tuple[str, str]],
    done: Collection[tuple[str, str, str, str]] = (),
) -> dict[str, Record]:
    def mark(key: str, push: Push) -> Push:
        slug = push.repository.lower()
        seen = (
            push.pulled
            or (slug, push.commit) in heads
            or (key, slug, push.branch, push.commit) in done
        )
        return replace(
            push,
            pulled=seen,
            default=defaults.get(slug),
            changes=None if seen else push.changes,
        )

    return {
        key: replace(record, pushes=tuple(mark(key, push) for push in record.pushes))
        for key, record in records.items()
    }


def entries(record: Record | None) -> list[dict[str, object]]:
    pushes = record.pushes if record and record.read else ()
    return [push.entry() for push in pushes if push.listed]


def encode(records: Records, room: int) -> dict[str, object]:
    rows = {key: asdict(record) for key, record in records.items()}
    sizes = {key: len(json.dumps({key: row})) for key, row in rows.items()}
    kept: dict[str, object] = {}
    total = 0
    # An oversized file would make the whole waiting list unreadable, so the largest go first.
    for key in sorted(rows, key=lambda key: (sizes[key], key)):
        total += sizes[key]
        if total > min(room, STORED_LIMIT):
            break
        kept[key] = rows[key]
    return dict(sorted(kept.items()))


def whole(value: object) -> int | None:
    if value is not None and type(value) is not int:
        raise TypeError("expected a whole number")
    return value


def word(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("expected text")
    return value


def decode_changes(data: Mapping[str, object]) -> Changes:
    subjects, files, cut = (data[name] for name in ("subjects", "files", "cut"))
    if not isinstance(subjects, list) or not isinstance(files, list) or type(cut) is not bool:
        raise TypeError("invalid changes")
    return Changes(
        word(data["base"]),
        tuple(map(word, subjects)),
        tuple(File(word(f["path"]), whole(f["added"]), whole(f["removed"])) for f in files),
        cut,
    )


def decode_push(data: Mapping[str, object]) -> Push:
    push = Push(
        word(data["clone"]), word(data["repository"]), word(data["commit"]), word(data["branch"])
    )
    if parse_line(push.command) != push:
        raise ValueError("invalid push")
    pulled, default, changes = (data[name] for name in ("pulled", "default", "changes"))
    if (
        type(pulled) is not bool
        or not isinstance(default, str | None)
        or not isinstance(changes, dict | None)
    ):
        raise TypeError("invalid push")
    return replace(
        push,
        pulled=pulled,
        default=default,
        changes=None if changes is None else decode_changes(changes),
    )


def decode(data: object) -> dict[str, Record]:
    if not isinstance(data, dict):
        return {}
    try:
        return {
            key: Record(
                whole(row["updated"]),
                float(row["tried_at"]),
                row["read"] is True,
                tuple(map(decode_push, row["pushes"])),
                row["whole"] if type(row.get("whole")) is bool else None,
            )
            for key, row in data.items()
        }
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}
