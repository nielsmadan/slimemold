import errno
import json
import os
import re
import shutil
import stat
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from slimemold.spores import spore_checkout as checkouts
from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.dispatch import table_exists, transaction
from slimemold.spores.spore_checkout import identity, opened_directory

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_antigravity_homes (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_checkouts(attempt_id),
    shared_home TEXT NOT NULL,
    home_device INTEGER NOT NULL, home_inode INTEGER NOT NULL,
    auth_dir TEXT,
    removed INTEGER NOT NULL DEFAULT 0 CHECK (removed IN (0,1))
) STRICT
"""
SEEDED_ROOT = ("AGENTS.md", "GEMINI.md")
SEEDED_CONFIG = (
    "hooks.json",
    "AGENTS.md",
    "GEMINI.md",
    "skills",
    "config.json",
    "mcp_config.json",
    ".migrated",
)
SEEDED_CLI_FILE = "settings.json"
SEEDED_ONBOARDING = "onboarding.json"
AUTH_FILE = "antigravity-oauth-token"
EXIT_HOOK_MODULE = "slimemold.antigravity_exit_hook"
CONVERSATION_DIRS = ("brain", "conversations", "annotations")
UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CONVERSATION_DB_PATTERN = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.db(?:-wal|-shm|-journal)?"
)
ANNOTATION_PATTERN = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.pbtxt"
)
COPY_CHUNK = 64 * 1024
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
PRIVATE_EXEC_MODE = 0o700


@dataclass(frozen=True)
class AntigravityHome:
    home: Path
    shared_home: Path
    readonly_files: tuple[Path, ...]
    auth_dir: Path | None


def _is_canonical_uuid(value: str) -> bool:
    if UUID_PATTERN.fullmatch(value) is None:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _check_owner(info: os.stat_result, label: str) -> None:
    if info.st_uid != os.getuid():
        raise ValueError(f"{label} is not owned by this user")


def _check_parent(fd: int, label: str = "Antigravity directory") -> None:
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f"unsafe {label} ownership or permissions")


def _open_or_create_dir(opened: ExitStack, parent: int, name: str, *, create: bool) -> int:
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, mode=PRIVATE_DIR_MODE, dir_fd=parent)
    fd = opened.enter_context(opened_directory(name, parent=parent))
    _check_parent(fd)
    return fd


def _create_private_dir(rollback: ExitStack, parent: int, name: str) -> tuple[int, int]:
    os.mkdir(name, mode=PRIVATE_DIR_MODE, dir_fd=parent)
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    expected = identity(info)
    rollback.callback(checkouts.remove_directory, parent, name, expected)
    require_private_directory(info)
    return expected


def _verify_private_dir(
    opened: ExitStack, parent: int, name: str, expected: tuple[int, int]
) -> int:
    fd = opened.enter_context(opened_directory(name, parent=parent))
    info = os.fstat(fd)
    require_private_directory(info)
    if identity(info) != expected:
        raise ValueError("Antigravity private home changed identity")
    return fd


def _read_regular_info(parent: int, name: str, label: str) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"expected a regular file with no links for {label}")
    _check_owner(info, label)
    return info


def _copy_regular_file(src_dir: int, src_name: str, dst_dir: int, dst_name: str) -> None:
    src_info = _read_regular_info(src_dir, src_name, src_name)
    mode = PRIVATE_EXEC_MODE if src_info.st_mode & 0o111 else PRIVATE_FILE_MODE
    src_fd = os.open(src_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_dir)
    with os.fdopen(src_fd, "rb") as src:
        actual = os.fstat(src.fileno())
        if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1:
            raise ValueError(f"expected a regular file with no links for {src_name}")
        dst_fd = os.open(
            dst_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            mode,
            dir_fd=dst_dir,
        )
        with os.fdopen(dst_fd, "wb") as dst:
            os.fchmod(dst.fileno(), mode)
            while chunk := src.read(COPY_CHUNK):
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())


def _copy_tree(src_parent: int, dst_parent: int, name: str) -> None:
    src_info = os.stat(name, dir_fd=src_parent, follow_symlinks=False)
    if stat.S_ISLNK(src_info.st_mode):
        raise ValueError(f"Antigravity configuration must not contain links: {name}")
    if stat.S_ISREG(src_info.st_mode):
        _copy_regular_file(src_parent, name, dst_parent, name)
        return
    if not stat.S_ISDIR(src_info.st_mode):
        raise ValueError(f"unsupported file type in Antigravity configuration: {name}")
    _check_owner(src_info, name)
    os.mkdir(name, mode=PRIVATE_DIR_MODE, dir_fd=dst_parent)
    with (
        opened_directory(name, parent=src_parent) as src_fd,
        opened_directory(name, parent=dst_parent) as dst_fd,
    ):
        for entry in sorted(os.listdir(src_fd)):
            _copy_tree(src_fd, dst_fd, entry)
        os.fsync(dst_fd)


def _is_exit_command(handler: object) -> bool:
    return (
        isinstance(handler, dict)
        and handler.get("type") == "command"
        and isinstance(command := handler.get("command"), str)
        and EXIT_HOOK_MODULE in command.split()
    )


def _strip_event_entries(entries: list[object]) -> tuple[list[object], bool]:
    changed = False
    kept: list[object] = []
    for entry in entries:
        if _is_exit_command(entry):
            changed = True
            continue
        if isinstance(entry, dict) and isinstance(nested := entry.get("hooks"), list):
            kept_nested = [item for item in nested if not _is_exit_command(item)]
            if len(kept_nested) != len(nested):
                changed = True
                if kept_nested:
                    kept.append({**entry, "hooks": kept_nested})
                continue
        kept.append(entry)
    return kept, changed


def _strip_hook_group(group: dict[str, object]) -> tuple[dict[str, object] | None, bool]:
    changed = False
    has_lists = False
    kept: dict[str, object] = {}
    for event_name, entries in group.items():
        if not isinstance(entries, list):
            kept[event_name] = entries
            continue
        has_lists = True
        kept_entries, entry_changed = _strip_event_entries(entries)
        changed = changed or entry_changed
        if kept_entries:
            kept[event_name] = kept_entries
    if has_lists and changed and not any(isinstance(value, list) for value in kept.values()):
        return None, True
    return kept, changed


def _strip_exit_hooks(raw: bytes) -> bytes:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return raw
    if not isinstance(data, dict):
        return raw
    changed = False
    kept_groups: dict[str, object] = {}
    for group_name, group in data.items():
        if not isinstance(group, dict):
            kept_groups[group_name] = group
            continue
        kept_group, group_changed = _strip_hook_group(group)
        changed = changed or group_changed
        if kept_group is not None:
            kept_groups[group_name] = kept_group
    if not changed:
        return raw
    return (json.dumps(kept_groups, indent=2) + "\n").encode("utf-8")


def _copy_hooks_file(src_dir: int, dst_dir: int) -> None:
    _read_regular_info(src_dir, "hooks.json", "hooks.json")
    src_fd = os.open("hooks.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_dir)
    with os.fdopen(src_fd, "rb") as src:
        actual = os.fstat(src.fileno())
        if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1:
            raise ValueError("expected a regular file with no links for hooks.json")
        content = _strip_exit_hooks(src.read())
    dst_fd = os.open(
        "hooks.json",
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        PRIVATE_FILE_MODE,
        dir_fd=dst_dir,
    )
    with os.fdopen(dst_fd, "wb") as dst:
        os.fchmod(dst.fileno(), PRIVATE_FILE_MODE)
        dst.write(content)
        dst.flush()
        os.fsync(dst.fileno())


def _seed_optional(
    src_dir: int, dst_dir: int, name: str, dst_path: Path, readonly: list[Path]
) -> None:
    try:
        os.stat(name, dir_fd=src_dir, follow_symlinks=False)
    except FileNotFoundError:
        return
    if name == "hooks.json":
        _copy_hooks_file(src_dir, dst_dir)
    else:
        _copy_tree(src_dir, dst_dir, name)
    readonly.append(dst_path)


def _seed_home(
    shared_fd: int, home_fd: int, home_path: Path, auth_dir: Path | None
) -> tuple[Path, ...]:
    readonly: list[Path] = []
    with ExitStack() as stack:
        shared_gemini = stack.enter_context(opened_directory(".gemini", parent=shared_fd))
        shared_config = stack.enter_context(opened_directory("config", parent=shared_gemini))
        shared_cli = stack.enter_context(opened_directory("antigravity-cli", parent=shared_gemini))

        os.mkdir(".gemini", mode=PRIVATE_DIR_MODE, dir_fd=home_fd)
        dst_gemini = stack.enter_context(opened_directory(".gemini", parent=home_fd))
        os.mkdir("config", mode=PRIVATE_DIR_MODE, dir_fd=dst_gemini)
        dst_config = stack.enter_context(opened_directory("config", parent=dst_gemini))
        os.mkdir("antigravity-cli", mode=PRIVATE_DIR_MODE, dir_fd=dst_gemini)
        dst_cli = stack.enter_context(opened_directory("antigravity-cli", parent=dst_gemini))

        for name in SEEDED_ROOT:
            _seed_optional(shared_gemini, dst_gemini, name, home_path / ".gemini" / name, readonly)
        for name in SEEDED_CONFIG:
            _seed_optional(
                shared_config, dst_config, name, home_path / ".gemini/config" / name, readonly
            )
        _copy_regular_file(shared_cli, SEEDED_CLI_FILE, dst_cli, SEEDED_CLI_FILE)
        readonly.append(home_path / ".gemini/antigravity-cli" / SEEDED_CLI_FILE)
        with suppress(FileNotFoundError), opened_directory("cache", parent=shared_cli) as src_cache:
            try:
                os.stat(SEEDED_ONBOARDING, dir_fd=src_cache, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                os.mkdir("cache", mode=PRIVATE_DIR_MODE, dir_fd=dst_cli)
                with opened_directory("cache", parent=dst_cli) as dst_cache:
                    _copy_regular_file(src_cache, SEEDED_ONBOARDING, dst_cache, SEEDED_ONBOARDING)
        if auth_dir is not None:
            os.symlink(auth_dir / AUTH_FILE, AUTH_FILE, dir_fd=dst_cli)
    return tuple(readonly)


def _collect_readonly(home_fd: int, home_path: Path, auth_dir: Path | None) -> tuple[Path, ...]:
    readonly: list[Path] = []
    with ExitStack() as stack:
        gemini = stack.enter_context(opened_directory(".gemini", parent=home_fd))
        config = stack.enter_context(opened_directory("config", parent=gemini))
        cli = stack.enter_context(opened_directory("antigravity-cli", parent=gemini))
        _check_parent(gemini, ".gemini")
        _check_parent(config, ".gemini/config")
        _check_parent(cli, ".gemini/antigravity-cli")
        for name in SEEDED_ROOT:
            with suppress(FileNotFoundError):
                os.stat(name, dir_fd=gemini, follow_symlinks=False)
                readonly.append(home_path / ".gemini" / name)
        for name in SEEDED_CONFIG:
            with suppress(FileNotFoundError):
                os.stat(name, dir_fd=config, follow_symlinks=False)
                readonly.append(home_path / ".gemini/config" / name)
        _read_regular_info(cli, SEEDED_CLI_FILE, SEEDED_CLI_FILE)
        readonly.append(home_path / ".gemini/antigravity-cli" / SEEDED_CLI_FILE)
        _verify_auth_entry(cli, auth_dir)
    return tuple(readonly)


def _verify_auth_entry(cli_fd: int, auth_dir: Path | None) -> None:
    if auth_dir is not None:
        if os.readlink(AUTH_FILE, dir_fd=cli_fd) != str(auth_dir / AUTH_FILE):
            raise ValueError(f"incorrect Antigravity home link for {AUTH_FILE}")
        return
    try:
        os.stat(AUTH_FILE, dir_fd=cli_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError(f"unexpected Antigravity home entry for {AUTH_FILE}")


def _home(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    checkout: Path,
    shared_home: Path,
    *,
    auth_dir: Path | None,
    create: bool,
) -> AntigravityHome:
    home_path = checkouts.antigravity_home_path(checkout)
    if shared_home.is_relative_to(checkout) or shared_home.is_relative_to(home_path):
        raise ValueError("Antigravity shared home cannot be inside a disposable directory")
    try:
        if not shared_home.is_absolute() or shared_home.resolve(strict=True) != shared_home:
            raise ValueError("Antigravity shared home must be a direct absolute path")
        with (
            checkouts.locked(directory, attempt, create=False),
            ExitStack() as opened,
            ExitStack() as rollback,
        ):
            with transaction(directory, initialize=False, read_only=not create) as db:
                item = checkouts.recorded(db, attempt)
                if item is None or item.path != checkout or item.state != "ready":
                    raise ValueError("no matching ready checkout for Antigravity home")
                record = checkouts.recorded_antigravity_directories(db, attempt)
                creating = create and record is None
                root, _ = opened.enter_context(checkouts.owned(item))
                shared_fd = opened.enter_context(opened_directory(shared_home))
                _check_parent(shared_fd, "shared Antigravity home")
                if creating:
                    db.execute(SCHEMA)
                    home_id = _create_private_dir(rollback, root, home_path.name)
                    home_fd = _verify_private_dir(opened, root, home_path.name, home_id)
                    readonly = _seed_home(shared_fd, home_fd, home_path, auth_dir)
                    db.execute(
                        "INSERT INTO attempt_antigravity_homes VALUES (?,?,?,?,?,0)",
                        (
                            attempt,
                            str(shared_home),
                            *home_id,
                            str(auth_dir) if auth_dir is not None else None,
                        ),
                    )
                else:
                    if (
                        record is None
                        or record.removed
                        or record.shared_home != shared_home
                        or record.auth_dir != auth_dir
                    ):
                        raise ValueError("no matching recorded Antigravity home")
                    home_fd = _verify_private_dir(
                        opened, root, home_path.name, record.home_identity
                    )
                    readonly = _collect_readonly(home_fd, home_path, auth_dir)
            rollback.pop_all()
    except OSError as exc:
        raise ValueError(f"cannot safely open the spore Antigravity home: {exc.strerror}") from None
    return AntigravityHome(home_path, shared_home, readonly, auth_dir)


def prepare_antigravity_home(
    directory: Path, attempt: str, checkout: Path, shared_home: Path, *, auth_dir: Path | None
) -> AntigravityHome:
    return _home(directory, attempt, checkout, shared_home, auth_dir=auth_dir, create=True)


def verified_antigravity_home(
    directory: Path, attempt: str, checkout: Path, shared_home: Path, *, auth_dir: Path | None
) -> AntigravityHome:
    return _home(directory, attempt, checkout, shared_home, auth_dir=auth_dir, create=False)


def _validate_entry_name(folder: str, name: str) -> str:
    if folder == "brain":
        if _is_canonical_uuid(name):
            return name
    elif folder == "conversations":
        if (match := CONVERSATION_DB_PATTERN.fullmatch(name)) and _is_canonical_uuid(match[1]):
            return name
    elif (match := ANNOTATION_PATTERN.fullmatch(name)) and _is_canonical_uuid(match[1]):
        return name
    raise ValueError(f"unexpected Antigravity {folder} entry name: {name}")


def _validate_tree(parent: int, name: str) -> None:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Antigravity conversation contains a symlink: {name}")
    _check_owner(info, name)
    if stat.S_ISREG(info.st_mode):
        if info.st_nlink != 1:
            raise ValueError(f"Antigravity conversation file has multiple links: {name}")
        return
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Antigravity conversation contains a special file: {name}")
    with opened_directory(name, parent=parent) as fd:
        for entry in sorted(os.listdir(fd)):
            _validate_tree(fd, entry)


def _same_file_contents(src_dir: int, src_name: str, dst_dir: int, dst_name: str) -> bool:
    src_info = os.stat(src_name, dir_fd=src_dir, follow_symlinks=False)
    dst_info = os.stat(dst_name, dir_fd=dst_dir, follow_symlinks=False)
    if (
        not stat.S_ISREG(src_info.st_mode)
        or not stat.S_ISREG(dst_info.st_mode)
        or src_info.st_uid != os.getuid()
        or dst_info.st_uid != os.getuid()
        or src_info.st_size != dst_info.st_size
    ):
        return False
    if identity(src_info) == identity(dst_info):
        return True
    src_fd = os.open(src_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_dir)
    with os.fdopen(src_fd, "rb") as src:
        dst_fd = os.open(dst_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dst_dir)
        with os.fdopen(dst_fd, "rb") as dst:
            while True:
                left = src.read(COPY_CHUNK)
                right = dst.read(COPY_CHUNK)
                if left != right:
                    return False
                if not left:
                    return True


def _trees_match(src_dir: int, dst_dir: int, name: str) -> bool:
    src_info = os.stat(name, dir_fd=src_dir, follow_symlinks=False)
    try:
        dst_info = os.stat(name, dir_fd=dst_dir, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if stat.S_ISREG(src_info.st_mode) and stat.S_ISREG(dst_info.st_mode):
        return _same_file_contents(src_dir, name, dst_dir, name)
    if not (
        stat.S_ISDIR(src_info.st_mode)
        and stat.S_ISDIR(dst_info.st_mode)
        and src_info.st_uid == os.getuid()
        and dst_info.st_uid == os.getuid()
    ):
        return False
    with (
        opened_directory(name, parent=src_dir) as src_fd,
        opened_directory(name, parent=dst_dir) as dst_fd,
    ):
        src_entries = set(os.listdir(src_fd))
        dst_entries = set(os.listdir(dst_fd))
        return src_entries == dst_entries and all(
            _trees_match(src_fd, dst_fd, entry) for entry in sorted(src_entries)
        )


def _discard_staging(dst_dir: int, prefix: str) -> None:
    for entry in sorted(os.listdir(dst_dir)):
        if not entry.startswith(prefix):
            continue
        info = os.stat(entry, dir_fd=dst_dir, follow_symlinks=False)
        _check_owner(info, entry)
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(entry, dir_fd=dst_dir)
        elif stat.S_ISREG(info.st_mode):
            os.unlink(entry, dir_fd=dst_dir)


def _promote_file(src_dir: int, dst_dir: int, name: str, attempt: str) -> None:
    try:
        os.link(name, name, src_dir_fd=src_dir, dst_dir_fd=dst_dir, follow_symlinks=False)
    except FileExistsError:
        if not _same_file_contents(src_dir, name, dst_dir, name):
            raise ValueError(
                f"destination Antigravity conversation file already exists: {name}"
            ) from None
        os.unlink(name, dir_fd=src_dir)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        temp = f".promoting-{attempt}-{uuid4().hex}.tmp"
        _copy_regular_file(src_dir, name, dst_dir, temp)
        try:
            os.link(temp, name, src_dir_fd=dst_dir, dst_dir_fd=dst_dir, follow_symlinks=False)
        except FileExistsError:
            if not _same_file_contents(src_dir, name, dst_dir, name):
                raise ValueError(
                    f"destination Antigravity conversation file already exists: {name}"
                ) from None
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=dst_dir)
        os.fsync(dst_dir)
        os.unlink(name, dir_fd=src_dir)
        return
    os.fsync(dst_dir)
    os.unlink(name, dir_fd=src_dir)


def _promote_dir(src_dir: int, dst_dir: int, name: str, attempt: str) -> None:
    try:
        os.stat(name, dir_fd=dst_dir, follow_symlinks=False)
    except FileNotFoundError:
        try:
            os.rename(name, name, src_dir_fd=src_dir, dst_dir_fd=dst_dir)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            staging = f".promoting-{attempt}-{name}"
            _discard_staging(dst_dir, f".promoting-{attempt}-")
            os.mkdir(staging, mode=PRIVATE_DIR_MODE, dir_fd=dst_dir)
            with (
                opened_directory(name, parent=src_dir) as sfd,
                opened_directory(staging, parent=dst_dir) as dfd,
            ):
                for entry in sorted(os.listdir(sfd)):
                    _copy_tree(sfd, dfd, entry)
                os.fsync(dfd)
            try:
                os.stat(name, dir_fd=dst_dir, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(staging, name, src_dir_fd=dst_dir, dst_dir_fd=dst_dir)
                os.fsync(dst_dir)
                shutil.rmtree(name, dir_fd=src_dir)
                return
            raise ValueError(
                f"destination Antigravity conversation directory already exists: {name}"
            ) from None
        os.fsync(dst_dir)
        return
    if not _trees_match(src_dir, dst_dir, name):
        raise ValueError(f"destination Antigravity conversation directory already exists: {name}")
    shutil.rmtree(name, dir_fd=src_dir)


def _promote_conversations(home_fd: int, shared_home: Path, attempt: str) -> None:
    with ExitStack() as stack:
        try:
            src_gemini = stack.enter_context(opened_directory(".gemini", parent=home_fd))
            src_cli = stack.enter_context(opened_directory("antigravity-cli", parent=src_gemini))
        except FileNotFoundError:
            return
        _check_parent(src_gemini, "private Antigravity .gemini")
        _check_parent(src_cli, "private Antigravity .gemini/antigravity-cli")
        pending: list[tuple[str, int, list[str]]] = []
        for folder in CONVERSATION_DIRS:
            try:
                src_folder = stack.enter_context(opened_directory(folder, parent=src_cli))
            except FileNotFoundError:
                continue
            _check_parent(src_folder, f"private Antigravity {folder}")
            entries = sorted(os.listdir(src_folder))
            for name in entries:
                _validate_entry_name(folder, name)
                if folder == "brain":
                    _validate_tree(src_folder, name)
                else:
                    _read_regular_info(src_folder, name, f"{folder}/{name}")
            if entries:
                pending.append((folder, src_folder, entries))
        if not pending:
            return
        shared_fd = stack.enter_context(opened_directory(shared_home))
        _check_parent(shared_fd, "shared Antigravity home")
        dst_gemini = _open_or_create_dir(stack, shared_fd, ".gemini", create=True)
        dst_cli = _open_or_create_dir(stack, dst_gemini, "antigravity-cli", create=True)
        for folder, src_folder, entries in pending:
            dst_folder = _open_or_create_dir(stack, dst_cli, folder, create=True)
            _discard_staging(dst_folder, f".promoting-{attempt}-")
            for name in entries:
                if folder == "brain":
                    _promote_dir(src_folder, dst_folder, name, attempt)
                else:
                    _promote_file(src_folder, dst_folder, name, attempt)


def _check_auth_before_remove(home_fd: int, auth_dir: Path | None) -> None:
    if auth_dir is None:
        return
    try:
        gemini = os.open(".gemini", checkouts.DIRECTORY, dir_fd=home_fd)
    except FileNotFoundError:
        raise ValueError(
            "Antigravity spore sign-in link is missing; retaining private home"
        ) from None
    try:
        cli = os.open("antigravity-cli", checkouts.DIRECTORY, dir_fd=gemini)
    except FileNotFoundError:
        raise ValueError(
            "Antigravity spore sign-in link is missing; retaining private home"
        ) from None
    finally:
        os.close(gemini)
    try:
        info = os.stat(AUTH_FILE, dir_fd=cli, follow_symlinks=False)
        target = os.readlink(AUTH_FILE, dir_fd=cli) if stat.S_ISLNK(info.st_mode) else None
    except FileNotFoundError:
        target = None
    finally:
        os.close(cli)
    if target != str(auth_dir / AUTH_FILE):
        raise ValueError(
            "Antigravity spore sign-in link changed or was replaced; "
            "retaining private home so a renewed sign-in is not lost"
        )


def _set_managed_home(directory: Path, attempt: str, shared_home: Path) -> None:
    with transaction(directory, initialize=False) as db:
        if table_exists(db, "attempt_managed_origins"):
            db.execute(
                "UPDATE attempt_managed_origins SET app_home=? WHERE attempt_id=?",
                (str(shared_home), attempt),
            )


def cleanup_antigravity_home(
    directory: Path,
    attempt: str,
    parent: int,
    name: str,
    record: checkouts.AntigravityDirectories,
) -> None:
    with ExitStack() as stack:
        try:
            home_fd = stack.enter_context(opened_directory(name, parent=parent))
        except FileNotFoundError:
            _set_managed_home(directory, attempt, record.shared_home)
            return
        info = os.fstat(home_fd)
        require_private_directory(info)
        if identity(info) != record.home_identity:
            raise ValueError("spore Antigravity home changed before removal")
        _check_auth_before_remove(home_fd, record.auth_dir)
        _promote_conversations(home_fd, record.shared_home, attempt)
    _set_managed_home(directory, attempt, record.shared_home)
    checkouts.remove_directory(parent, name, record.home_identity)
