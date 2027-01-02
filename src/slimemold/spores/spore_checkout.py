import os
import re
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from slimemold.runtime.bounded_run import (
    BoundedOutputLimitError,
    BoundedRunError,
    BoundedTimeoutError,
    BoundedUnavailableError,
    BudgetExpired,
    Deadline,
    remaining,
    run_bounded,
)
from slimemold.runtime.events import printable
from slimemold.runtime.files import acquire_lock
from slimemold.spores import dispatch_records, spore_diagnostics
from slimemold.spores.attempt_members import require_attempt
from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.dispatch import checked_id, table_exists, transaction

TABLE = "attempt_checkouts"
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_checkouts (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    root TEXT NOT NULL, repository TEXT NOT NULL, launcher_digest TEXT NOT NULL,
    root_device INTEGER NOT NULL, root_inode INTEGER NOT NULL,
    device INTEGER NOT NULL, inode INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('preparing', 'ready', 'removed'))
) STRICT
"""
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_METADATA = 64 * 1024 * 1024
MAX_GIT_STDOUT = 256 * 1024 * 1024
MAX_GIT_STDERR = 1024 * 1024
REFLOG_FIELDS = 3
OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
REMOTE_REFS = b"refs/remotes/"
STASH = b"refs/stash"
OPERATION_IN_PROGRESS = {
    "CHERRY_PICK_HEAD",
    "MERGE_HEAD",
    "REVERT_HEAD",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
}
METADATA = {
    "HEAD",
    "config",
    "description",
    "hooks",
    "index",
    "info",
    "logs",
    "objects",
    "refs",
    "packed-refs",
    "FETCH_HEAD",
    "ORIG_HEAD",
    "COMMIT_EDITMSG",
    "AUTO_MERGE",
    "REBASE_HEAD",
    "MERGE_MSG",
    "MERGE_RR",
    "SQUASH_MSG",
    "rr-cache",
    "gc.log",
}
TOOL_CACHES = {"curtains": {"passes.jsonl"}}


@dataclass(frozen=True)
class Checkout:
    path: Path
    launcher_digest: str
    repository: str
    root_identity: tuple[int, int]
    identity: tuple[int, int]
    state: str


def recorded(db: sqlite3.Connection, attempt: str) -> Checkout | None:
    checked_id(attempt, "attempt ID")
    if not table_exists(db, TABLE):
        return None
    row = db.execute(
        "SELECT root, repository, launcher_digest, root_device, root_inode, device, inode, state "
        "FROM attempt_checkouts WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    root, repository, digest, root_device, root_inode, device, inode, state = row
    return Checkout(
        Path(root) / f"spore-{attempt}",
        digest,
        repository,
        (root_device, root_inode),
        (device, inode),
        state,
    )


@dataclass(frozen=True)
class CodexDirectories:
    shared_home: Path
    home_identity: tuple[int, int]
    sessions_identity: tuple[int, int]
    archived_identity: tuple[int, int]
    removed: bool


def codex_home_path(checkout: Path) -> Path:
    return checkout.with_name(f".{checkout.name}.codex")


def recorded_codex_directories(db: sqlite3.Connection, attempt: str) -> CodexDirectories | None:
    if not table_exists(db, "attempt_codex_homes"):
        return None
    row = db.execute(
        "SELECT shared_home, home_device, home_inode, sessions_device, sessions_inode, "
        "archived_device, archived_inode, removed "
        "FROM attempt_codex_homes WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    return CodexDirectories(
        Path(row[0]), (row[1], row[2]), (row[3], row[4]), (row[5], row[6]), bool(row[7])
    )


def identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


@contextmanager
def opened_directory(path: Path | str, *, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def owned(checkout: Checkout) -> Iterator[tuple[int, int]]:
    root = checkout.path.parent
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("spore checkout root changed identity")
    with opened_directory(root) as parent:
        info = os.fstat(parent)
        require_private_directory(info)
        if identity(info) != checkout.root_identity:
            raise ValueError("spore checkout root changed identity")
        with opened_directory(checkout.path.name, parent=parent) as fd:
            info = os.fstat(fd)
            require_private_directory(info)
            if identity(info) != checkout.identity:
                raise ValueError("spore checkout changed identity")
            yield parent, fd


def verify(checkout: Checkout) -> None:
    if checkout.state != "ready":
        raise ValueError("spore checkout is not ready")
    try:
        with owned(checkout):
            pass
    except OSError:
        raise ValueError("spore checkout identity could not be verified") from None


@contextmanager
def locked(
    directory: Path,
    attempt: str,
    *,
    wait: float = 5.0,
    create: bool = True,
    deadline: Deadline | None = None,
) -> Iterator[None]:
    lock_wait = remaining(deadline, wait)
    locks = directory / "attempt-checkout-locks"
    if create:
        locks.mkdir(mode=0o700, exist_ok=True)
    with opened_directory(locks) as parent:
        require_private_directory(os.fstat(parent))
        lock = os.open(
            attempt,
            (os.O_CREAT if create else 0) | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=parent,
        )
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise ValueError("spore checkout lock is not private")
            try:
                acquire_lock(lock, lock_wait)
            except BlockingIOError:
                if deadline is not None and (deadline.expired() or lock_wait < wait):
                    raise BudgetExpired("checkout cleanup time budget expired") from None
                raise
            remaining(deadline, 1.0)
            yield
        finally:
            os.close(lock)


def git_environment(env: Mapping[str, str], *, remote: bool) -> dict[str, str]:
    result = {
        k: v
        for k, v in env.items()
        if remote
        and (not k.startswith("GIT_") or k in {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"})
        and k not in {"SSH_AUTH_SOCK", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE"}
    }
    result.update(
        PATH=os.pathsep.join(
            p for p in env.get("PATH", os.defpath).split(os.pathsep) if os.path.isabs(p)
        ),
        LC_ALL="C",
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="https:http:ssh:git:file" if remote else "",
    )
    if not remote:
        result.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    return result


def git(
    cwd: Path,
    env: Mapping[str, str],
    *args: str,
    remote: bool = False,
    deadline: Deadline | None = None,
) -> bytes:
    effective = git_environment(env, remote=remote)
    effective["GIT_CEILING_DIRECTORIES"] = str(cwd.parent)
    default_timeout = 60.0 if remote else 15.0
    limit = remaining(deadline, default_timeout)
    try:
        result = run_bounded(
            ["git", "--no-pager", "-c", f"core.hooksPath={os.devnull}", *args],
            cwd=cwd,
            env=effective,
            timeout_seconds=limit,
            max_stdout_bytes=MAX_GIT_STDOUT,
            max_stderr_bytes=MAX_GIT_STDERR,
            stderr_tail=True,
        )
        if result.returncode == 0:
            return result.stdout
        detail = spore_diagnostics.last_line(result.stderr, effective)
        reason = "Git could not verify the spore checkout or its configured origin"
    except BoundedTimeoutError as exc:
        if deadline is not None and (deadline.expired() or limit < default_timeout):
            raise BudgetExpired("checkout cleanup time budget expired") from None
        detail = spore_diagnostics.last_line(exc.stderr, effective)
        reason = "Git timed out while checking the spore checkout or its configured origin"
    except BoundedOutputLimitError:
        detail = None
        reason = "Git output exceeded its size limit while checking the spore checkout"
    except BoundedUnavailableError:
        detail = None
        reason = "Git could not start"
    except BoundedRunError:
        detail = None
        reason = "Git could not verify the spore checkout or its configured origin"
    raise ValueError(f"{reason} ({detail})" if detail else reason) from None


def clone(  # noqa: PLR0913
    cwd: Path,
    env: Mapping[str, str],
    repository: str,
    destination: Path,
    *,
    mirror: bool = False,
    reference: Path | None = None,
    deadline: Deadline | None = None,
) -> None:
    try:
        git(
            cwd,
            env,
            "clone",
            "--no-local",
            "--reject-shallow",
            "--template=",
            *(("--mirror",) if mirror else ()),
            *(("--reference", str(reference), "--dissociate") if reference is not None else ()),
            "--",
            repository,
            str(destination),
            remote=True,
            deadline=deadline,
        )
    except ValueError as exc:
        raise ValueError(f"Git could not clone the configured spore repository. {exc}") from None


def configured_origin(repository: str) -> str:
    if Path(repository).is_absolute():
        return str(Path(repository).resolve())
    try:
        source = urlsplit(repository)
    except ValueError:
        raise ValueError("invalid configured spore repository URL") from None
    if source.scheme not in {"http", "https", "ssh", "git", "file"} or not repository.startswith(
        f"{source.scheme}://"
    ):
        raise ValueError("spore repository must be an absolute path or Git URL")
    if (
        source.password is not None
        or (source.scheme != "ssh" and source.username is not None)
        or source.query
        or source.fragment
    ):
        raise ValueError("spore repository URL must use credentials from Git configuration")
    return repository


def repository_source(
    source: str, env: Mapping[str, str], *, single_origin: bool = False
) -> tuple[str, Path | None]:
    path = Path(source)
    if not path.is_absolute():
        return configured_origin(source), None
    try:
        seed = path.resolve(strict=True)
        query = "--get-all" if single_origin else "--get"
        origin = git(seed, env, "config", "--local", "--no-includes", query, "remote.origin.url")
        url = origin.decode("utf-8").rstrip("\n")
    except (OSError, ValueError):
        raise ValueError(
            "could not read origin from the configured local spore repository"
        ) from None
    if not url or not url.isprintable() or (single_origin and origin.count(b"\n") != 1):
        raise ValueError("expected a single origin for the configured local spore repository")
    if ":" not in url and not Path(url).is_absolute():
        url = str(seed / url)
    return configured_origin(url), seed


def populate(
    directory: Path,
    attempt: str,
    checkout: Checkout,
    env: Mapping[str, str],
    reference: Path | None,
) -> Checkout:
    try:
        with (
            owned(checkout),
            tempfile.TemporaryDirectory(prefix="slimemold-git-") as temporary,
        ):
            clone(Path(temporary), env, checkout.repository, checkout.path, reference=reference)
        try:
            with owned(checkout) as (_, fd), opened_directory(".git", parent=fd) as metadata:
                refs(metadata)
        except (OSError, ValueError):
            raise ValueError(
                "Git clone did not produce a usable checkout with a nonempty HEAD"
            ) from None
    except (OSError, ValueError):
        with suppress(OSError, ValueError):
            with owned(checkout) as (parent, _):
                remove(checkout, parent)
            with transaction(directory, initialize=False) as db:
                db.execute("DELETE FROM attempt_checkouts WHERE attempt_id=?", (attempt,))
        raise
    with transaction(directory, initialize=False) as db:
        attempt_row = db.execute(
            "SELECT receipt FROM attempts WHERE attempt_id=?", (attempt,)
        ).fetchone()
        if attempt_row is None:
            raise ValueError("unknown dispatch attempt")
        receipt = checked_id(attempt_row[0], "receipt")
        dispatch_records.verify_attempt(directory, attempt, receipt)
        dispatch_records.write_checkout(
            directory,
            dispatch_records.CheckoutRecord(
                attempt,
                receipt,
                str(checkout.path.parent),
                checkout.repository,
                checkout.launcher_digest,
                checkout.root_identity,
                checkout.identity,
            ),
        )
        db.execute("UPDATE attempt_checkouts SET state='ready' WHERE attempt_id=?", (attempt,))
    return replace(checkout, state="ready")


def _check_previous_checkout(  # noqa: PLR0913, PLR0917
    directory: Path,
    attempt: str,
    receipt: str,
    previous: Checkout,
    root: Path,
    repository: str,
    launcher_digest: str,
) -> bool:
    has_record = dispatch_records.read_checkout(directory, attempt) is not None
    if previous.state != "preparing" or has_record:
        dispatch_records.verify_checkout(
            directory,
            attempt,
            receipt,
            root=str(previous.path.parent),
            repository=previous.repository,
            launcher_digest=previous.launcher_digest,
            root_identity=previous.root_identity,
            identity=previous.identity,
        )
    if (previous.path.parent, previous.repository, previous.launcher_digest) != (
        root,
        repository,
        launcher_digest,
    ):
        raise ValueError("spore checkout settings changed for this attempt")
    return has_record


def _promote_checkout(db: sqlite3.Connection, attempt: str, previous: Checkout) -> Checkout:
    promoted = replace(previous, state="ready")
    verify(promoted)
    with owned(promoted) as (_, fd), opened_directory(".git", parent=fd) as metadata:
        refs(metadata)
    db.execute("UPDATE attempt_checkouts SET state='ready' WHERE attempt_id=?", (attempt,))
    return promoted


def prepare(  # noqa: PLR0913, PLR0917
    directory: Path,
    attempt: str,
    root: Path,
    repository: str,
    launcher_digest: str,
    env: Mapping[str, str],
    *,
    checked_origin: str | None = None,
) -> Checkout:
    checked_id(attempt, "attempt ID")
    if not root.is_absolute():
        raise ValueError("spore checkout root must be absolute")
    root = root.resolve(strict=True)
    temp = Path(env.get("TMPDIR") or tempfile.gettempdir()).resolve()
    if root.is_relative_to(Path("/tmp").resolve()) or root.is_relative_to(temp):  # noqa: S108
        raise ValueError("spore checkout root must be outside temporary directories")
    repository, reference = repository_source(
        repository, env, single_origin=checked_origin is not None
    )
    if checked_origin is not None:
        if repository != checked_origin:
            raise ValueError("the spore repository changed after the public access check")
        # A Git insteadOf rule could redirect a verified public URL to another repository.
        env = {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    dispatch_records.ensure_backfilled(directory)
    with locked(directory, attempt):
        with transaction(directory, initialize=False) as db:
            require_attempt(db, attempt)
            receipt_row = db.execute(
                "SELECT receipt FROM attempts WHERE attempt_id=?", (attempt,)
            ).fetchone()
            if receipt_row is None:
                raise ValueError("unknown dispatch attempt")
            receipt = checked_id(receipt_row[0], "receipt")
            dispatch_records.verify_attempt(directory, attempt, receipt)
            db.execute(SCHEMA)
            previous = recorded(db, attempt)
            if previous is not None:
                has_record = _check_previous_checkout(
                    directory, attempt, receipt, previous, root, repository, launcher_digest
                )
                if previous.state == "preparing":
                    if has_record:
                        return _promote_checkout(db, attempt, previous)
                    try:
                        with owned(previous) as (parent, _):
                            remove(previous, parent)
                    except FileNotFoundError:
                        if os.path.lexists(previous.path):
                            raise
                    db.execute("DELETE FROM attempt_checkouts WHERE attempt_id=?", (attempt,))
                else:
                    verify(previous)
                    return previous
            path = root / f"spore-{attempt}"
            with opened_directory(root) as parent:
                root_info = os.fstat(parent)
                require_private_directory(root_info)
                os.mkdir(path.name, mode=0o700, dir_fd=parent)
                with opened_directory(path.name, parent=parent) as fd:
                    checkout_info = os.fstat(fd)
                    require_private_directory(checkout_info)
            checkout = Checkout(
                path,
                launcher_digest,
                repository,
                identity(root_info),
                identity(checkout_info),
                "preparing",
            )
            db.execute(
                "INSERT INTO attempt_checkouts VALUES (?,?,?,?,?,?,?,?,'preparing')",
                (
                    attempt,
                    str(checkout.path.parent),
                    checkout.repository,
                    checkout.launcher_digest,
                    *checkout.root_identity,
                    *checkout.identity,
                ),
            )
        return populate(directory, attempt, checkout, env, reference)


def read_metadata(parent: int, name: str) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("spore Git metadata is not a regular file")
        raw = stream.read(MAX_METADATA + 1)
    if len(raw) > MAX_METADATA:
        raise ValueError("spore Git metadata exceeds its size limit")
    return raw


def metadata_tree(
    parent: int, prefix: bytes, *, omit_directory: bytes | None = None
) -> dict[bytes, bytes]:
    def abort(error: OSError) -> None:
        raise error

    files: dict[bytes, bytes] = {}
    with opened_directory(os.fsdecode(prefix), parent=parent) as fd:
        for folder, directories, names, current in os.fwalk(b".", onerror=abort, dir_fd=fd):
            if folder == b"." and omit_directory in directories:
                directories.remove(omit_directory)
            if any(
                not stat.S_ISDIR(os.stat(name, dir_fd=current, follow_symlinks=False).st_mode)
                for name in directories
            ):
                raise ValueError("spore Git metadata includes a symlink directory")
            relative = prefix + folder[1:] + b"/"
            files.update(
                {relative + name: read_metadata(current, os.fsdecode(name)) for name in names}
            )
    return files


def oid(raw: bytes) -> bytes:
    if OID.fullmatch(raw) is None:
        raise ValueError("spore Git metadata has an invalid object ID")
    return raw


def pointed_ref(raw: bytes, local: Mapping[bytes, bytes]) -> bytes:
    seen = set()
    while raw.startswith(b"ref: "):
        target = raw.removeprefix(b"ref: ")
        if target in seen or target not in local:
            raise ValueError("spore Git metadata has an unresolved ref")
        seen.add(target)
        raw = local[target]
    return oid(raw)


def packed(raw: bytes) -> dict[bytes, bytes]:
    local = {}
    for line in raw.splitlines():
        if line.startswith((b"#", b"^")):
            continue
        value, sep, name = line.partition(b" ")
        if not sep or not name.startswith(b"refs/") or name in local:
            raise ValueError("spore Git metadata has an invalid packed ref")
        local[name] = oid(value)
    return local


def log_objects(log: bytes, *, include_old: bool) -> set[bytes]:
    objects: set[bytes] = set()
    for line in log.split(b"\n"):
        if not line:
            continue
        fields = line.split(b" ", 2)
        if len(fields) != REFLOG_FIELDS:
            raise ValueError("spore Git metadata has an invalid reflog")
        objects.update(
            oid(value) for value in fields[0 if include_old else 1 : 2] if value.strip(b"0")
        )
    return objects


def reflogs(metadata: int, *, strict: bool, has_stash: bool) -> dict[bytes, set[bytes]]:
    logs = {}
    with suppress(FileNotFoundError), opened_directory("logs", parent=metadata) as saved:
        if strict:
            with suppress(FileNotFoundError):
                logs[b"reflog HEAD"] = log_objects(read_metadata(saved, "HEAD"), include_old=True)
        with suppress(FileNotFoundError), opened_directory("refs", parent=saved) as refs_dir:
            if strict:
                logs.update(
                    {
                        b"reflog " + name: log_objects(raw, include_old=True)
                        for name, raw in metadata_tree(
                            refs_dir, b".", omit_directory=b"remotes"
                        ).items()
                    }
                )
            elif has_stash:
                logs[b"stash entries"] = log_objects(
                    read_metadata(refs_dir, "stash"), include_old=False
                )
    return logs


def unsupported(metadata: int, names: set[str]) -> set[str]:
    found = names - METADATA - TOOL_CACHES.keys()
    for name in names & TOOL_CACHES.keys():
        if not stat.S_ISDIR(os.stat(name, dir_fd=metadata, follow_symlinks=False).st_mode):
            found.add(name)
            continue
        with opened_directory(name, parent=metadata) as fd, os.scandir(fd) as entries:
            held = {entry.name: entry.stat(follow_symlinks=False) for entry in entries}
        foreign = {
            f"{name}/{item}"
            for item, info in held.items()
            if item not in TOOL_CACHES[name] or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        }
        found |= foreign or ({name} if held.keys() != TOOL_CACHES[name] else set())
    return found


def refs(metadata: int, *, strict: bool = False) -> tuple[bytes, dict[bytes, set[bytes]]]:
    names = set(os.listdir(metadata))
    if active := names & OPERATION_IN_PROGRESS:
        raise ValueError(f"checkout has a Git operation in progress ({', '.join(sorted(active))})")
    if unknown := unsupported(metadata, names):
        raise ValueError(
            "spore Git metadata includes unsupported repository state "
            f"({printable(', '.join(sorted(unknown)[:3]))})"
        )
    local = packed(read_metadata(metadata, "packed-refs")) if "packed-refs" in names else {}
    if "refs" in names:
        local.update({name: raw.strip() for name, raw in metadata_tree(metadata, b"refs").items()})
    head = pointed_ref(read_metadata(metadata, "HEAD").strip(), local)
    required = {
        name: {pointed_ref(value, local)}
        for name, value in local.items()
        if not name.startswith(REMOTE_REFS)
    }
    required[b"HEAD"] = {head}
    if strict or STASH in required:
        required.update(reflogs(metadata, strict=strict, has_stash=STASH in required))
    return head, required


def check_work(
    checkout: Checkout,
    fd: int,
    env: Mapping[str, str],
    *,
    accepted: bool,
    deadline: Deadline | None = None,
) -> None:
    remaining(deadline, 1.0)
    with opened_directory(".git", parent=fd) as metadata:
        head, required = refs(metadata, strict=not accepted)
        index = read_metadata(metadata, "index")
    with tempfile.TemporaryDirectory(prefix="slimemold-git-") as temporary:
        base = Path(temporary)
        mirror = base / "origin.git"
        clone(
            base,
            env,
            checkout.repository,
            mirror,
            mirror=True,
            deadline=deadline,
        )
        args = ("--git-dir", str(mirror), "--work-tree", str(checkout.path))
        reachable = set(
            git(
                base,
                env,
                *args,
                "rev-list",
                "--all",
                "--objects",
                "--no-object-names",
                deadline=deadline,
            ).splitlines()
        )
        if missing := sorted(name for name, values in required.items() if values - reachable):
            names = ", ".join(repr(os.fsdecode(name)) for name in missing)
            raise ValueError(
                f"checkout has Git history whose reachability on its origin is unproved for {names}"
            )
        git(
            base,
            env,
            *args,
            "update-ref",
            "--no-deref",
            "HEAD",
            head.decode("ascii"),
            deadline=deadline,
        )
        (mirror / "index").write_bytes(index)
        if git(
            base,
            env,
            *args,
            "diff-index",
            "--cached",
            "--name-only",
            "--ignore-submodules=none",
            "HEAD",
            "--",
            deadline=deadline,
        ):
            raise ValueError("checkout has staged changes")
        (mirror / "index").unlink()
        # A fresh index forces Git to inspect files instead of trusting the worker's stat cache.
        git(base, env, *args, "read-tree", "HEAD", deadline=deadline)
        entries = git(base, env, *args, "ls-files", "--stage", "-z", deadline=deadline)
        if any(entry.startswith(b"160000 ") for entry in entries.split(b"\0")):
            raise ValueError("checkout contains Git submodules")
        status = git(
            base,
            env,
            *args,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            deadline=deadline,
        )
        if status:
            raise ValueError("checkout has uncommitted changes")
    remaining(deadline, 1.0)
    with opened_directory(".git", parent=fd) as metadata:
        if (
            refs(metadata, strict=not accepted) != (head, required)
            or read_metadata(metadata, "index") != index
        ):
            raise ValueError("spore Git metadata changed during verification")


def remove(checkout: Checkout, parent: int) -> None:
    remove_directory(parent, checkout.path.name, checkout.identity)


def remove_directory(parent: int, name: str, expected: tuple[int, int]) -> None:
    if not shutil.rmtree.avoids_symlink_attacks:
        raise ValueError("safe spore checkout deletion is unavailable")
    holding = f".remove-spore-{uuid4().hex}"
    os.mkdir(holding, mode=0o700, dir_fd=parent)
    try:
        with opened_directory(holding, parent=parent) as target:
            if identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != expected:
                raise ValueError("spore checkout changed before removal")
            os.rename(name, name, src_dir_fd=parent, dst_dir_fd=target)
            if identity(os.stat(name, dir_fd=target, follow_symlinks=False)) != expected:
                raise ValueError(
                    f"checkout changed during removal and is preserved under {holding}"
                )
            try:
                shutil.rmtree(name, dir_fd=target)
            except OSError:
                raise ValueError(f"checkout removal stopped under {holding}") from None
    finally:
        with suppress(OSError):
            os.rmdir(holding, dir_fd=parent)


def _remove_codex_home(parent: int, name: str, expected: tuple[int, int]) -> None:
    with ExitStack() as stack:
        try:
            home = stack.enter_context(opened_directory(name, parent=parent))
        except FileNotFoundError:
            return
        info = os.fstat(home)
        require_private_directory(info)
        if identity(info) != expected:
            raise ValueError("spore Codex home changed before removal")
        for history in ("sessions", "archived_sessions"):
            entry = os.stat(history, dir_fd=home, follow_symlinks=False)
            if not stat.S_ISLNK(entry.st_mode):
                raise ValueError(f"spore Codex home contains local {history}")
        remove_directory(parent, name, expected)


def _verified_cleanup_record(
    directory: Path, attempt: str, deadline: Deadline | None
) -> tuple[Checkout, CodexDirectories | None] | None:
    try:
        tx_timeout = remaining(deadline, 5.0)
        with transaction(directory, initialize=False, read_only=True, timeout=tx_timeout) as db:
            checkout = recorded(db, attempt)
            attempt_row = db.execute(
                "SELECT receipt FROM attempts WHERE attempt_id=?", (attempt,)
            ).fetchone()
            request_row = (
                db.execute(
                    "SELECT project, task, lead, profile, brief FROM requests WHERE receipt=?",
                    (attempt_row[0],),
                ).fetchone()
                if attempt_row is not None
                else None
            )
            is_job = (
                table_exists(db, "job_run_attempts")
                and db.execute(
                    "SELECT 1 FROM job_run_attempts WHERE attempt_id=?", (attempt,)
                ).fetchone()
                is not None
            )
            codex = recorded_codex_directories(db, attempt)
    except sqlite3.Error:
        if deadline is not None and deadline.expired():
            raise BudgetExpired("checkout cleanup time budget expired") from None
        raise
    if checkout is None:
        return None
    if attempt_row is None:
        raise ValueError("unknown dispatch attempt")
    if request_row is None:
        raise ValueError("unknown dispatch request")
    receipt = checked_id(attempt_row[0], "receipt")
    project, task, lead, profile, brief = request_row
    dispatch_records.verify_attempt(directory, attempt, receipt)
    dispatch_records.verify_request(
        directory,
        receipt,
        project=project,
        task=task,
        lead=lead,
        profile=profile,
        brief=brief,
        is_job=is_job,
    )
    if (
        checkout.state != "preparing"
        or dispatch_records.read_checkout(directory, attempt) is not None
    ):
        dispatch_records.verify_checkout(
            directory,
            attempt,
            receipt,
            root=str(checkout.path.parent),
            repository=checkout.repository,
            launcher_digest=checkout.launcher_digest,
            root_identity=checkout.root_identity,
            identity=checkout.identity,
        )
    return checkout, codex


def cleanup(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    env: Mapping[str, str],
    *,
    accepted: bool = False,
    exited: Callable[[Path], bool] | None = None,
    deadline: Deadline | None = None,
) -> dict[str, str] | None:
    checked_id(attempt, "attempt ID")
    dispatch_records.ensure_backfilled(directory)
    try:
        tx_timeout = remaining(deadline, 5.0)
        with transaction(directory, initialize=False, read_only=True, timeout=tx_timeout) as db:
            if recorded(db, attempt) is None:
                return None
    except sqlite3.Error:
        if deadline is not None and deadline.expired():
            raise BudgetExpired("checkout cleanup time budget expired") from None
        raise
    with locked(directory, attempt, deadline=deadline):
        loaded = _verified_cleanup_record(directory, attempt, deadline)
        if loaded is None:
            return None
        checkout, codex = loaded
        result = {"path": str(checkout.path), "state": "removed"}
        if checkout.state == "removed":
            return result
        try:
            remaining(deadline, 1.0)
            if exited is not None and not exited(checkout.path):
                raise ValueError("checkout is retained until all startup processes exit")
            with owned(checkout) as (parent, fd):
                check_work(checkout, fd, env, accepted=accepted, deadline=deadline)
                verify(checkout)
                remaining(deadline, 1.0)
                if codex is not None and not codex.removed:
                    _remove_codex_home(
                        parent, codex_home_path(checkout.path).name, codex.home_identity
                    )
                    with transaction(directory, initialize=False) as db:
                        db.execute(
                            "UPDATE attempt_codex_homes SET removed=1 WHERE attempt_id=?",
                            (attempt,),
                        )
                remove(checkout, parent)
        except ValueError as exc:
            return {**result, "state": "retained", "detail": str(exc)}
        except OSError:
            return {
                **result,
                "state": "retained",
                "detail": "spore checkout could not be inspected or removed safely",
            }
        with transaction(directory, initialize=False) as db:
            db.execute(
                "UPDATE attempt_checkouts SET state='removed' WHERE attempt_id=?", (attempt,)
            )
        return result
