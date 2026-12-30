import errno
import hashlib
import json
import os
import re
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.child_runs import RUN_LOG
from slimemold.runtime.layout import valid_name

CONFIG = ".config/slimemold/launcher.toml"
WORKDIR = "{workdir}"
SESSION_DIR = "{session_dir}"
SANDBOX_PLACEHOLDERS = frozenset({WORKDIR, SESSION_DIR})
_PLACEHOLDER = re.compile(r"\{[A-Za-z_][A-Za-z0-9_-]*\}")
HOME_VARIABLES = {
    "claude": "CLAUDE_CONFIG_DIR",
    "codex": "CODEX_HOME",
    "pi": "PI_CODING_AGENT_DIR",
    "antigravity": "ANTIGRAVITY_HOME",
    "opencode": "OPENCODE_CONFIG_DIR",
}
TERMINAL_VARIABLES = ("TMUX", "TMUX_PANE")
CALLER_VARIABLES = (
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "TERM",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "BELLHOP_RUNTIME_DIR",
    "BELLHOP_HOOKLINESINKER",
)
RESERVED = {
    "HOME",
    "PATH",
    "SSH_AUTH_SOCK",
    "OPENCODE_CONFIG_CONTENT",
    RUN_LOG,
    *HOME_VARIABLES.values(),
    *TERMINAL_VARIABLES,
    *CALLER_VARIABLES,
}
_PROTECTED = "of this user, root or the owner of this Slime Mold, writable only by its owner"
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

type Table = Mapping[str, object]


@dataclass(frozen=True)
class Injector:
    command: tuple[str, ...]
    env: Mapping[str, str]
    store: Path | None
    store_variable: str | None
    forbidden_stores: tuple[Path, ...]
    forbid_caller_store: bool


@dataclass(frozen=True)
class HarnessProfile:
    home: Path
    required_secrets: tuple[str, ...]
    optional_secrets: tuple[str, ...]
    env: Mapping[str, str]
    trusted_clone_roots: tuple[Path, ...] = ()


@dataclass(frozen=True)
class AntigravityProfile:
    fleet_root: Path
    hooklinesinker: Path
    startup_hook: str
    required_settings: Table
    permanent_settings: Table | None = None


@dataclass(frozen=True)
class SporeSandbox:
    root: Path
    profiles: Mapping[str, tuple[str, ...]]
    repositories: Mapping[str, str]
    has_repository_table: bool = True


@dataclass(frozen=True)
class LauncherFile:
    digest: str
    hold_log: Path | None
    path_first: tuple[Path, ...]
    path_last: tuple[Path, ...]
    passed: tuple[str, ...]
    env: Mapping[str, str]
    injector: Injector | None
    harnesses: Mapping[str, HarnessProfile]
    antigravity: AntigravityProfile | None
    spore_sandbox: SporeSandbox | None = None


def read_launcher_file(path: Path, home: Path) -> LauncherFile:
    raw = _private_bytes(path)
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError(f"{path}: invalid TOML") from None
    try:
        return parse_launcher_file(data, home, hashlib.sha256(raw).hexdigest())
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from None


def _private_bytes(path: Path) -> bytes:
    owners = {os.getuid(), 0, Path(__file__).stat().st_uid}
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if not _protected(os.fstat(folder), owners):
            raise ValueError(f"{path.parent}: expected a folder {_PROTECTED}")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        stream = os.fdopen(fd, "rb")
    except OSError as error:
        raise OSError(error.errno, error.strerror, str(path)) from None
    finally:
        os.close(folder)
    with stream:
        info = os.fstat(fd)
        if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _protected(info, owners)):
            raise ValueError(f"{path}: expected a regular file with one hard link, {_PROTECTED}")
        return stream.read()


def _protected(info: os.stat_result, owners: set[int]) -> bool:
    return info.st_uid in owners and not info.st_mode & 0o022


def parse_launcher_file(data: Table, home: Path, digest: str) -> LauncherFile:
    _known(
        data,
        {
            "hold_log",
            "path_first",
            "path_last",
            "pass",
            "env",
            "injector",
            "spore_sandbox",
            *HOME_VARIABLES,
        },
        "launcher file",
    )
    injector = parse_injector(_table(data, "injector"), home) if "injector" in data else None
    tables = {name: _table(data, name) for name in HOME_VARIABLES if name in data}
    file = LauncherFile(
        digest=digest,
        hold_log=_path(data["hold_log"], "hold_log", home) if "hold_log" in data else None,
        path_first=_search(data, "path_first", (), home),
        path_last=_search(data, "path_last", SYSTEM_PATH, home),
        passed=_names(data, "pass"),
        env=_fixed(data, "env", home),
        injector=injector,
        harnesses={name: _harness(name, table, home) for name, table in tables.items()},
        antigravity=(
            _antigravity(tables["antigravity"], home) if "antigravity" in tables else None
        ),
        spore_sandbox=(
            _spore_sandbox(_table(data, "spore_sandbox"), home) if "spore_sandbox" in data else None
        ),
    )
    _separate(file)
    return file


def _separate(file: LauncherFile) -> None:
    injector = file.injector
    store_variable = injector.store_variable if injector else None
    fixed = {
        *file.env,
        *(name for profile in file.harnesses.values() for name in profile.env),
    }
    secrets = {
        name
        for profile in file.harnesses.values()
        for name in (*profile.required_secrets, *profile.optional_secrets)
    }
    groups = (set(file.passed), fixed, secrets, {store_variable} if store_variable else set())
    injected = set(injector.env) if injector else set()
    repeated = {
        name
        for index, group in enumerate(groups)
        for other in groups[index + 1 :]
        for name in group & other
    } | (injected & (groups[0] | secrets | groups[3]))
    if repeated:
        raise ValueError(f"variables with more than one source: {', '.join(sorted(repeated))}")


def _known(table: Table, allowed: set[str], where: str) -> None:
    if unknown := table.keys() - allowed:
        raise ValueError(f"unknown keys in {where}: {', '.join(sorted(map(repr, unknown)))}")


def _table(data: Table, key: str) -> dict[str, object]:
    value = data.get(key, {})
    if isinstance(value, dict):
        return value
    raise ValueError(f"{key}: expected a table")


def _text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"{key}: expected a non-empty printable string")
    return value


def expand_home(text: str, home: Path) -> Path:
    return home / text[2:] if text.startswith("~/") else Path(text)


def _path(value: object, key: str, home: Path) -> Path:
    path = expand_home(_text(value, key), home)
    if not path.is_absolute():
        raise ValueError(f"{key}: expected an absolute path or one that starts with ~/")
    return path


def _strings(table: Table, key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    values = table.get(key, list(default))
    if isinstance(values, list):
        return tuple(_text(value, key) for value in values)
    raise ValueError(f"{key}: expected a list of strings")


def _spore_sandbox(table: Table, home: Path) -> SporeSandbox:
    _known(table, {"root", "profiles", "repositories"}, "spore_sandbox")
    root = _path(table.get("root"), "spore_sandbox.root", home)
    profiles = _table(table, "profiles")
    repositories = _table(table, "repositories")
    if not all(valid_name(name) for name in (*profiles, *repositories)):
        raise ValueError("spore_sandbox: expected lowercase fleet profile and project names")
    commands = {name: _strings(profiles, name) for name in profiles}
    for name, command in commands.items():
        if not command or not Path(command[0]).is_absolute() or WORKDIR not in command[1:]:
            raise ValueError(
                f"spore_sandbox.profiles.{name}: expected an absolute program and a {WORKDIR} word"
            )
        unknown = [
            word
            for word in command[1:]
            if _PLACEHOLDER.fullmatch(word) and word not in SANDBOX_PLACEHOLDERS
        ]
        if unknown:
            names = ", ".join(dict.fromkeys(unknown))
            raise ValueError(f"spore_sandbox.profiles.{name}: unknown placeholder: {names}")
    sources = {}
    for project, value in repositories.items():
        source = _text(value, f"spore_sandbox.repositories.{project}")
        sources[project] = str(expand_home(source, home)) if source.startswith("~/") else source
    return SporeSandbox(root, commands, sources, has_repository_table="repositories" in table)


def _search(data: Table, key: str, default: tuple[str, ...], home: Path) -> tuple[Path, ...]:
    paths = tuple(_path(value, key, home) for value in _strings(data, key, default))
    if any(os.pathsep in str(path) for path in paths):
        raise ValueError(f"{key}: expected one directory per entry")
    return paths


def _variable(name: str, key: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
        raise ValueError(f"{key}: invalid variable name")
    if name in RESERVED or name.startswith("SLIMEMOLD_"):
        raise ValueError(f"{key}: {name} is not configurable")
    return name


def _names(table: Table, key: str) -> tuple[str, ...]:
    return tuple(_variable(name, key) for name in _strings(table, key))


def _fixed(table: Table, key: str, home: Path) -> dict[str, str]:
    fixed = {}
    for name, value in _table(table, key).items():
        if not isinstance(value, str) or "\0" in value:
            raise ValueError(f"{key}.{name}: expected a string")
        fixed[_variable(name, key)] = str(home / value[2:]) if value.startswith("~/") else value
    return fixed


def _flag(table: Table, key: str) -> bool:
    value = table.get(key, False)
    if isinstance(value, bool):
        return value
    raise ValueError(f"{key}: expected true or false")


def parse_injector(table: Table, home: Path) -> Injector:
    _known(
        table,
        {"command", "env", "store", "store_variable", "forbidden_stores", "forbid_caller_store"},
        "injector",
    )
    command = _strings(table, "command")
    if not command or not Path(command[0]).is_absolute():
        raise ValueError("injector.command: expected a command with an absolute program")
    forbid_caller = _flag(table, "forbid_caller_store")
    if ("store" in table) != ("store_variable" in table):
        raise ValueError("injector: store and store_variable belong together")
    if "store" not in table and (forbid_caller or "forbidden_stores" in table):
        raise ValueError("injector: forbidden stores need a store")
    return Injector(
        command=command,
        env=_fixed(table, "env", home),
        store=_path(table["store"], "injector.store", home) if "store" in table else None,
        store_variable=(
            _variable(_text(table["store_variable"], "store_variable"), "store_variable")
            if "store_variable" in table
            else None
        ),
        forbidden_stores=tuple(
            _path(value, "forbidden_stores", home) for value in _strings(table, "forbidden_stores")
        ),
        forbid_caller_store=forbid_caller,
    )


def parse_secret_names(table: Table, section: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    required, optional = (_names(table, key) for key in ("required_secrets", "optional_secrets"))
    if any(secret.startswith("LC_") for secret in (*required, *optional)):
        raise ValueError(f"{section}: a variable that starts with LC_ always passes")
    if both := set(required) & set(optional):
        raise ValueError(f"{section}: both required and optional: {', '.join(sorted(both))}")
    return required, optional


def same_file(info: os.stat_result, path: Path) -> bool:
    try:
        return os.path.samestat(info, path.stat())
    except FileNotFoundError:
        return False


def store_environment(
    injector: Injector,
    home: Path,
    caller: Mapping[str, str],
) -> dict[str, str]:
    if injector.store is None or injector.store_variable is None:
        return {}
    try:
        fd = os.open(injector.store, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ELOOP or injector.store.is_symlink():
            raise ValueError("injector.store must not be a symlink") from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
            raise ValueError("injector.store must be a regular file only its owner can write")
        store = injector.store.resolve(strict=True)
        if not os.path.samestat(info, store.stat()):
            raise ValueError("injector.store changed during verification")
    finally:
        os.close(fd)
    inherited = caller.get(injector.store_variable) if injector.forbid_caller_store else None
    callers = [expand_home(inherited, home)] if inherited else []
    if not all(path.is_absolute() for path in callers):
        raise ValueError(f"{injector.store_variable} of the caller must be an absolute path")
    forbidden = (*injector.forbidden_stores, *callers)
    if any(same_file(info, path) for path in forbidden):
        raise ValueError("injector.store is a store this launcher must not use")
    return {injector.store_variable: str(store)}


def _trusted_clone_roots(table: Table, home: Path) -> tuple[Path, ...]:
    roots: list[Path] = []
    for raw in _strings(table, "trusted_clone_roots"):
        path = _path(raw, "codex.trusted_clone_roots", home)
        if ".." in path.parts:
            raise ValueError("codex.trusted_clone_roots: path must not contain '..'")
        roots.append(path)
    return tuple(dict.fromkeys(roots))


def _harness(name: str, table: Table, home: Path) -> HarnessProfile:
    allowed = {"home", "required_secrets", "optional_secrets", "env"}
    if name == "antigravity":
        allowed |= {
            "fleet_root",
            "hooklinesinker",
            "startup_hook",
            "required_settings",
            "permanent_settings",
        }
    elif name == "codex":
        allowed |= {"trusted_clone_roots"}
    _known(table, allowed, name)
    required, optional = parse_secret_names(table, name)
    return HarnessProfile(
        _path(table.get("home"), f"{name}.home", home),
        required,
        optional,
        _fixed(table, "env", home),
        _trusted_clone_roots(table, home) if name == "codex" else (),
    )


def _antigravity(table: Table, home: Path) -> AntigravityProfile:
    if "required_settings" not in table:
        raise ValueError("antigravity.required_settings: expected a table, empty to require none")
    permanent = _table(table, "permanent_settings") if "permanent_settings" in table else None
    if permanent is not None:
        try:
            json.dumps(permanent)
        except (TypeError, ValueError) as error:
            raise ValueError(f"antigravity.permanent_settings: {error}") from None
    return AntigravityProfile(
        _path(table.get("fleet_root"), "antigravity.fleet_root", home),
        _path(table.get("hooklinesinker"), "antigravity.hooklinesinker", home),
        _text(table.get("startup_hook"), "antigravity.startup_hook"),
        _table(table, "required_settings"),
        permanent,
    )
