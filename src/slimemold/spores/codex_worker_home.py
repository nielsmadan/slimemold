import os
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path

from slimemold.spores import spore_checkout as checkouts
from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.dispatch import checked_id, transaction
from slimemold.spores.spore_checkout import identity, opened_directory

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_codex_homes (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_checkouts(attempt_id),
    shared_home TEXT NOT NULL,
    home_device INTEGER NOT NULL, home_inode INTEGER NOT NULL,
    sessions_device INTEGER NOT NULL, sessions_inode INTEGER NOT NULL,
    archived_device INTEGER NOT NULL, archived_inode INTEGER NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0 CHECK (removed IN (0,1))
) STRICT
"""
CODEX_CONFIG = ("config.toml", "AGENTS.md", "hooks.json", "skills")
AUTH = ("auth.json", "auth.lock")


@dataclass(frozen=True)
class CodexHome:
    home: Path
    sessions: Path
    archived_sessions: Path


def worker_session_name(attempt: str) -> str:
    return f"worker-{checked_id(attempt, 'attempt ID')}"


def _discard_empty_parent(base: int, name: str, expected: tuple[int, int]) -> None:
    with suppress(OSError):
        if identity(os.stat(name, dir_fd=base, follow_symlinks=False)) == expected:
            os.rmdir(name, dir_fd=base)


def _sessions_parent(opened: ExitStack, base: int, name: str, rollback: ExitStack | None) -> int:
    if rollback is not None:
        with suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=base)
            info = os.stat(name, dir_fd=base, follow_symlinks=False)
            rollback.callback(_discard_empty_parent, base, name, identity(info))
    fd = opened.enter_context(opened_directory(name, parent=base))
    _check_parent(fd)
    return fd


def _check_parent(fd: int) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("unsafe Codex session parent ownership or permissions")


def _links(paths: CodexHome, shared: Path, auth_dir: Path | None) -> dict[str, Path]:
    links = {"sessions": paths.sessions, "archived_sessions": paths.archived_sessions}
    links.update({name: shared / name for name in CODEX_CONFIG if os.path.lexists(shared / name)})
    if auth_dir is not None:
        links.update({name: auth_dir / name for name in AUTH})
    return links


def _verify_links(fd: int, links: dict[str, Path]) -> None:
    entries = set(os.listdir(fd))
    for name in ("sessions", "archived_sessions", *CODEX_CONFIG, *AUTH):
        if name in links:
            if os.readlink(name, dir_fd=fd) != str(links[name]):
                raise ValueError(f"incorrect Codex home link for {name}")
        elif name == "skills" and name in entries:
            with opened_directory(name, parent=fd) as skills:
                _check_parent(skills)
        elif name in entries:
            raise ValueError(f"unexpected Codex home entry for {name}")


def _create(rollback: ExitStack, parent: int, name: str) -> tuple[int, int]:
    os.mkdir(name, mode=0o700, dir_fd=parent)
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    expected = identity(info)
    rollback.callback(checkouts.remove_directory, parent, name, expected)
    require_private_directory(info)
    return expected


def _verify_directory(opened: ExitStack, parent: int, name: str, expected: tuple[int, int]) -> int:
    fd = opened.enter_context(opened_directory(name, parent=parent))
    info = os.fstat(fd)
    require_private_directory(info)
    if identity(info) != expected:
        raise ValueError("Codex home or session directory changed identity")
    return fd


def _home(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    checkout: Path,
    shared_home: Path,
    *,
    auth_dir: Path | None,
    create: bool,
) -> CodexHome:
    leaf = worker_session_name(attempt)
    paths = CodexHome(
        checkouts.codex_home_path(checkout),
        shared_home / "sessions" / leaf,
        shared_home / "archived_sessions" / leaf,
    )
    if shared_home.is_relative_to(checkout) or shared_home.is_relative_to(paths.home):
        raise ValueError("Codex shared home cannot be inside a disposable directory")
    try:
        if not shared_home.is_absolute() or shared_home.resolve(strict=True) != shared_home:
            raise ValueError("Codex shared home must be a direct absolute path")
        with (
            checkouts.locked(directory, attempt, create=False),
            ExitStack() as opened,
            ExitStack() as rollback,
        ):
            with transaction(directory, initialize=False, read_only=not create) as db:
                item = checkouts.recorded(db, attempt)
                if item is None or item.path != checkout or item.state != "ready":
                    raise ValueError("no matching ready checkout for Codex home")
                record = checkouts.recorded_codex_directories(db, attempt)
                creating = create and record is None
                root, _ = opened.enter_context(checkouts.owned(item))
                base = opened.enter_context(opened_directory(shared_home))
                _check_parent(base)
                active = _sessions_parent(opened, base, "sessions", rollback if creating else None)
                archive = _sessions_parent(
                    opened, base, "archived_sessions", rollback if creating else None
                )
                if creating:
                    db.execute(SCHEMA)
                    record = checkouts.CodexDirectories(
                        shared_home,
                        _create(rollback, root, paths.home.name),
                        _create(rollback, active, leaf),
                        _create(rollback, archive, leaf),
                        False,
                    )
                    db.execute(
                        "INSERT INTO attempt_codex_homes VALUES (?,?,?,?,?,?,?,?,0)",
                        (
                            attempt,
                            str(shared_home),
                            *record.home_identity,
                            *record.sessions_identity,
                            *record.archived_identity,
                        ),
                    )
                if record is None or record.removed or record.shared_home != shared_home:
                    raise ValueError("no matching recorded Codex home")
                home = _verify_directory(opened, root, paths.home.name, record.home_identity)
                _verify_directory(opened, active, leaf, record.sessions_identity)
                _verify_directory(opened, archive, leaf, record.archived_identity)
                links = _links(paths, shared_home, auth_dir)
                if creating:
                    for link, destination in links.items():
                        os.symlink(destination, link, dir_fd=home)
                _verify_links(home, links)
            rollback.pop_all()
    except OSError as exc:
        raise ValueError(f"cannot safely open the worker Codex home: {exc.strerror}") from None
    return paths


def prepare_codex_home(
    directory: Path, attempt: str, checkout: Path, shared_home: Path, *, auth_dir: Path | None
) -> CodexHome:
    return _home(directory, attempt, checkout, shared_home, auth_dir=auth_dir, create=True)


def verified_codex_home(
    directory: Path, attempt: str, checkout: Path, shared_home: Path, *, auth_dir: Path | None
) -> CodexHome:
    return _home(directory, attempt, checkout, shared_home, auth_dir=auth_dir, create=False)
