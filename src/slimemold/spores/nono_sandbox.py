import fcntl
import json
import os
import shutil
import stat
import sys
import tomllib
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path

from slimemold.config.launcher_file import (
    CALLER_VARIABLES,
    LauncherFile,
    NonoSandbox,
    NonoWorker,
)
from slimemold.config.sandbox_tools import BROWSER, tool_env, tool_folders
from slimemold.runtime.bindings import configured_runtime_path
from slimemold.spores.antigravity_worker_home import (
    AUTH_FILE as ANTIGRAVITY_AUTH_FILE,
)
from slimemold.spores.antigravity_worker_home import (
    SEEDED_CLI_FILE as ANTIGRAVITY_SETTINGS,
)
from slimemold.spores.antigravity_worker_home import (
    AntigravityHome,
)
from slimemold.spores.codex_worker_home import CODEX_CONFIG, CodexHome
from slimemold.spores.nono_profile import (
    CONTAINER_FOLDERS,
    HARNESSES,
    TEMPORARY,
    Folders,
    profile,
    refusal,
    require_names,
    worker_paths,
)

PATH_BYTES = 1024
MAX_LINKS = 40
SESSION_FOLDERS = ("projects", "sessions")
WHERE = "spore_sandbox.nono"
CODEX_AUTH_DIR = f"{WHERE}.codex_auth_dir"
CODEX_LOCKS = ("auth.lock", "auth.json.lock")
ANTIGRAVITY_AUTH_DIR = f"{WHERE}.antigravity_auth_dir"
ANTIGRAVITY_GATEWAY_URL = "AGY_LLM_GATEWAY_URL"
ANTIGRAVITY_GATEWAY_KEY = "AGY_LLM_GATEWAY_API_KEY"
PRIVATE_DIRECTORY_MODE = 0o700


@dataclass(frozen=True, kw_only=True)
class Caller:
    launcher_file: Path
    account: Path
    env: Mapping[str, str]
    # What the account runs or reads outside, besides what the launcher file names.
    guarded: Mapping[str, Path] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class Start:
    program: Path
    checkout: Path
    profile: bytes
    env: Mapping[str, str]
    private_tmpdir: bool


# Seatbelt compares the kernel's name of a path: without links, in the case it has on disk.
def true_path(path: Path) -> Path:
    resolved = path.resolve()
    if sys.platform != "darwin":
        return resolved
    for place in (resolved, *resolved.parents):
        try:
            fd = os.open(place, os.O_EVTONLY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(PATH_BYTES))
        finally:
            os.close(fd)
        return Path(os.fsdecode(raw.split(b"\0", 1)[0])) / resolved.relative_to(place)
    return resolved


def settings(file: LauncherFile) -> NonoSandbox:
    sandbox = file.spore_sandbox
    if sandbox is None or sandbox.nono is None:
        raise ValueError(f"the launcher file has no [{WHERE}] table")
    return sandbox.nono


def require_program(program: Path) -> None:
    if not (true := true_path(program)).name.startswith("nono"):
        raise ValueError(
            f"{WHERE}.program: {program} leads to {true}: "
            "name the nono program itself, not a version manager's shim"
        )
    with true.open("rb") as content:
        if content.read(2) == b"#!":
            raise ValueError(
                f"{WHERE}.program: {program} is a script: name the nono program itself"
            )


def worker_env(file: LauncherFile, harness: str, env: Mapping[str, str]) -> dict[str, str]:
    own = file.harnesses.get(harness)
    return {
        **{name: env[name] for name in (*file.passed, *CALLER_VARIABLES) if name in env},
        **file.env,
        **(own.env if own else {}),
        **settings(file).env,
    }


def codex_ca_default(
    env: Mapping[str, str], *, platform: str, bundle: Path = Path("/etc/ssl/cert.pem")
) -> dict[str, str]:
    if platform != "darwin" or any(
        name in env for name in ("CODEX_CA_CERTIFICATE", "SSL_CERT_FILE", "SSL_CERT_DIR")
    ):
        return {}
    if not bundle.is_file():
        raise ValueError(
            f"macOS CA bundle for Codex in nono is missing at {bundle}. "
            "Set CODEX_CA_CERTIFICATE to an existing CA bundle."
        )
    return {"CODEX_CA_CERTIFICATE": str(bundle)}


def checked_folders(
    file: LauncherFile,
    caller: Caller,
    harness: str,
    *,
    saved_codex_login: bool = False,
    saved_antigravity_login: bool = False,
) -> Folders:
    nono, account = settings(file), true_path(caller.account)
    env = worker_env(file, harness, caller.env)
    config, state, data = (
        true_path(Path(env.get(name) or account / default))
        for name, default in (
            ("XDG_CONFIG_HOME", ".config"),
            ("XDG_STATE_HOME", ".local/state"),
            ("XDG_DATA_HOME", ".local/share"),
        )
    )
    bellhop = configured_runtime_path(config / "bellhop/config.toml", env)
    runtime = _direct("Bellhop's runtime folder", bellhop)
    tmpdir = _direct("TMPDIR", Path(env["TMPDIR"])) if env.get("TMPDIR") else None
    tool_hint = "set the tool's own variable to that folder, or list it under write instead"
    states = _state_folders(
        *(state / name for name in ("slimemold", "bellhop", "hooklinesinker")), data / "callboard"
    )
    write = tuple(_write_folder(folder) for folder in nono.write)
    tools = tuple(
        (f"{WHERE}.tools: {tool}", _direct(f"{WHERE}.tools: {tool}", folder, tool_hint))
        for tool, folder in tool_folders(nono.tools, account, env)
    )
    engines = _engines(home=account, config=config, data=data)
    browsers = _route(account / ".agent-browser")
    codex_config, codex_login = _codex_paths(file, harness)
    antigravity_denied = _antigravity_paths(file, harness)
    kept = _places((*_kept(file, caller, config, state), *codex_config), account)
    programs = _places(_programs(file), account)
    searched = _places(_searched(file, caller.env.get("PATH", ""), harness), account)
    closed = (
        ("a tmux socket folder", TEMPORARY[0] / f"tmux-{os.getuid()}"),
        ("Bellhop's runtime folder", runtime),
        ("the system's socket folder", Path("/private/var/run")),
        *(("agent-browser's folder", place) for place in browsers),
        *engines,
    )
    own = (
        *(("temporary folder", folder) for folder in TEMPORARY),
        *((("TMPDIR", tmpdir),) if tmpdir else ()),
        *(("state folder", folder) for folder in states),
        ("Bellhop's runtime folder", runtime),
    )
    chosen = (*((f"{WHERE}.write", folder) for folder in write), *tools)
    auth = _codex_auth_folder(nono, file, account, (*kept, *closed), (*programs, *searched))
    if saved_codex_login and auth is None:
        raise ValueError(f"set {CODEX_AUTH_DIR} to a directory with a saved login for Codex spores")
    auth_place = ((CODEX_AUTH_DIR, auth),) if auth is not None else ()
    ag_auth = _antigravity_auth_folder(
        nono, file, account, (*kept, *closed, *auth_place), (*programs, *searched)
    )
    if saved_antigravity_login and ag_auth is None:
        raise ValueError(
            f"set {ANTIGRAVITY_AUTH_DIR} to a mode 0700 directory with a dedicated Antigravity "
            f"sign-in ({ANTIGRAVITY_AUTH_FILE}) for Antigravity spores, or configure "
            f"{ANTIGRAVITY_GATEWAY_URL} and {ANTIGRAVITY_GATEWAY_KEY}"
        )
    ag_auth_place = ((ANTIGRAVITY_AUTH_DIR, ag_auth),) if ag_auth is not None else ()
    if reason := (
        refusal(own, (*kept, *auth_place, *ag_auth_place), programs)
        or refusal(chosen, (*kept, *closed, *auth_place, *ag_auth_place), (*programs, *searched))
    ):
        raise ValueError(reason)
    hidden_auth = (
        *(() if saved_codex_login else auth_place),
        *(() if saved_antigravity_login else ag_auth_place),
    )
    routes = tuple(
        (source, _route(path))
        for source, path in (*_denied(file), *codex_login, *antigravity_denied, *hidden_auth)
    )
    denied = tuple((source, route[-1]) for source, route in routes)
    needed = (
        *own,
        *chosen,
        *_needed(file, caller, harness, config),
        *codex_config,
        *(
            (CODEX_AUTH_DIR, auth / name)
            for name in ("auth.json", *CODEX_LOCKS)
            if auth is not None and saved_codex_login
        ),
        *(
            ((ANTIGRAVITY_AUTH_DIR, ag_auth / ANTIGRAVITY_AUTH_FILE),)
            if ag_auth is not None and saved_antigravity_login
            else ()
        ),
    )
    if reason := _hidden(denied, needed):
        raise ValueError(reason)
    for source, folder in tools:
        if folder.exists() and not folder.is_dir():
            raise ValueError(f"{source}: expected a folder: {folder}")
    codex_auth = auth if saved_codex_login else None
    antigravity_auth = ag_auth if saved_antigravity_login else None
    writable = tuple(
        folder
        for _, folder in (
            *own,
            *chosen,
            *(auth_place if codex_auth else ()),
            *(ag_auth_place if antigravity_auth else ()),
        )
    )
    folders = Folders(
        granted=(
            *states,
            *write,
            *((codex_auth,) if codex_auth else ()),
            *((antigravity_auth,) if antigravity_auth else ()),
        ),
        tools=tuple(folder for _, folder in tools),
        tmpdir=tmpdir,
        runtime=runtime,
        unreadable=tuple(dict.fromkeys(place for _, place in engines)),
        read_protected=tuple(
            named
            for path in nono.read_protected
            if (named := _readable_file(path, writable)) is not None
        ),
        denied=tuple(dict.fromkeys(place for _, place in denied)),
        denied_links=tuple(dict.fromkeys(link for _, route in routes for link in route[:-1])),
        browser=BROWSER in nono.tools,
        browsers=browsers,
        codex_auth=codex_auth,
        antigravity_auth=antigravity_auth,
    )
    require_names(
        (
            *folders.all_granted,
            *folders.temporary,
            *folders.unreadable,
            *folders.denied,
            *folders.denied_links,
            *folders.browsers,
            *folders.read_protected,
            runtime,
        )
    )
    return folders


def _codex_paths(
    file: LauncherFile, harness: str
) -> tuple[tuple[tuple[str, Path], ...], tuple[tuple[str, Path], ...]]:
    if harness != "codex" or (entry := file.harnesses.get("codex")) is None:
        return (), ()
    return (
        (
            *(("shared Codex configuration", entry.home / name) for name in CODEX_CONFIG),
            *(
                ("shared Codex history", entry.home / name)
                for name in ("sessions", "archived_sessions")
            ),
        ),
        tuple(("shared Codex sign-in", entry.home / name) for name in ("auth.json", *CODEX_LOCKS)),
    )


def _antigravity_paths(file: LauncherFile, harness: str) -> tuple[tuple[str, Path], ...]:
    if harness != "antigravity" or (entry := file.harnesses.get("antigravity")) is None:
        return ()
    return (("the shared Antigravity home", entry.home),)


def _antigravity_auth_folder(
    nono: NonoSandbox,
    file: LauncherFile,
    account: Path,
    kept: tuple[tuple[str, Path], ...],
    programs: tuple[tuple[str, Path], ...],
) -> Path | None:
    if nono.antigravity_auth_dir is None:
        return None
    folder = _direct(ANTIGRAVITY_AUTH_DIR, nono.antigravity_auth_dir)
    if account.is_relative_to(folder):
        raise ValueError(
            f"{ANTIGRAVITY_AUTH_DIR}: the sign-in directory would open the account home"
        )
    if (antigravity := file.harnesses.get("antigravity")) is not None:
        kept = (*kept, ("the shared Antigravity home", true_path(antigravity.home)))
    if reason := refusal(((ANTIGRAVITY_AUTH_DIR, folder),), kept, programs):
        raise ValueError(reason)
    return folder


def antigravity_uses_gateway(
    file: LauncherFile, caller_env: Mapping[str, str], allowed_secrets: frozenset[str]
) -> bool:
    env = worker_env(file, "antigravity", caller_env)
    url = env.get(ANTIGRAVITY_GATEWAY_URL, "").strip()
    if not url:
        return False
    if env.get(ANTIGRAVITY_GATEWAY_KEY, "").strip() or ANTIGRAVITY_GATEWAY_KEY in allowed_secrets:
        return True
    raise ValueError(
        f"{ANTIGRAVITY_GATEWAY_URL} is set without {ANTIGRAVITY_GATEWAY_KEY}; "
        f"list {ANTIGRAVITY_GATEWAY_KEY} under [antigravity].required_secrets or "
        "optional_secrets (and in the profile's secrets list if set)"
    )


def prepare_antigravity_login(folder: Path) -> None:
    try:
        info = folder.lstat()
    except FileNotFoundError:
        raise ValueError(
            f"{ANTIGRAVITY_AUTH_DIR}: the spore sign-in directory is missing"
        ) from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != PRIVATE_DIRECTORY_MODE
    ):
        raise ValueError(
            f"{ANTIGRAVITY_AUTH_DIR}: expected a mode 0700 directory owned by this user"
        )
    path = folder / ANTIGRAVITY_AUTH_FILE
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError(
            f"{ANTIGRAVITY_AUTH_DIR}: missing {ANTIGRAVITY_AUTH_FILE} in the spore sign-in directory"
        ) from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o022
    ):
        raise ValueError(
            f"{ANTIGRAVITY_AUTH_DIR}: expected an owned regular file with no links at {path}"
        )


def _codex_auth_folder(
    nono: NonoSandbox,
    file: LauncherFile,
    account: Path,
    kept: tuple[tuple[str, Path], ...],
    programs: tuple[tuple[str, Path], ...],
) -> Path | None:
    if nono.codex_auth_dir is None:
        return None
    folder = _direct(CODEX_AUTH_DIR, nono.codex_auth_dir)
    if account.is_relative_to(folder):
        raise ValueError(f"{CODEX_AUTH_DIR}: the sign-in directory would open the account home")
    if (codex := file.harnesses.get("codex")) is not None:
        kept = (*kept, ("the shared Codex home", true_path(codex.home)))
    if reason := refusal(((CODEX_AUTH_DIR, folder),), kept, programs):
        raise ValueError(reason)
    return folder


def codex_provider_key(home: Path, secrets: frozenset[str]) -> str | None:
    if not secrets:
        return None
    try:
        with (home / "config.toml").open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        return None
    providers = config.get("model_providers")
    if not isinstance(providers, dict):
        return None
    provider = config.get("model_provider")
    profile, profiles = config.get("profile"), config.get("profiles")
    if (
        isinstance(profile, str)
        and isinstance(profiles, dict)
        and isinstance(active := profiles.get(profile), dict)
    ):
        provider = active.get("model_provider", provider)
    if isinstance(provider, str) and isinstance(entry := providers.get(provider), dict):
        key = entry.get("env_key")
        if isinstance(key, str) and key in secrets:
            return key
    return None


def prepare_codex_login(folder: Path, *, create: bool) -> None:
    try:
        info = folder.lstat()
    except FileNotFoundError:
        raise ValueError(f"{CODEX_AUTH_DIR}: the spore sign-in directory is missing") from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != PRIVATE_DIRECTORY_MODE
    ):
        raise ValueError(f"{CODEX_AUTH_DIR}: expected a mode 0700 directory owned by this user")
    for name in ("auth.json", *CODEX_LOCKS):
        path = folder / name
        if name != "auth.json" and create:
            with suppress(FileExistsError):
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
        try:
            info = path.lstat()
        except FileNotFoundError:
            if name == "auth.json" or create:
                raise ValueError(
                    f"{CODEX_AUTH_DIR}: missing {name} in the spore sign-in directory"
                ) from None
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o022
        ):
            raise ValueError(
                f"{CODEX_AUTH_DIR}: expected an owned regular file with no links at {path}"
            )


def _engines(**bases: Path) -> tuple[tuple[str, Path], ...]:
    return tuple(
        (f"the container folder {name}", place)
        for base, names in CONTAINER_FOLDERS.items()
        for name in names
        for place in _engine(bases[base] / name)
    )


# macOS asks the person at the screen when a program opens another app's container.
def _engine(place: Path) -> tuple[Path, ...]:
    return _route(place) if place.is_symlink() else (true_path(place.parent) / place.name,)


def _kept(
    file: LauncherFile, caller: Caller, config: Path, state: Path
) -> Iterable[tuple[str, Path]]:
    yield from ((f"the {name} home", entry.home) for name, entry in file.harnesses.items())
    if file.spore_sandbox:
        yield "the checkout root", file.spore_sandbox.root
    yield "the launcher file", caller.launcher_file
    yield "Slime Mold's settings", config / "slimemold"
    yield "Slime Mold's runtime", Path(sys.prefix)
    yield "Slime Mold's Python", Path(sys.base_prefix)
    yield "Bellhop's settings", config / "bellhop"
    yield "Bellhop's settings", config / "bellhop/config.toml"
    yield "the nono program", settings(file).program
    yield "nono's settings", config / "nono"
    yield "nono's state", state / "nono"
    yield "nono's older state", caller.account / ".nono"
    if file.injector and file.injector.store:
        yield "the secrets store", file.injector.store
    yield from caller.guarded.items()


# The launcher has read the stores before it becomes nono.
def _denied(file: LauncherFile) -> Iterable[tuple[str, Path]]:
    yield from ((f"{WHERE}.deny_read", path) for path in settings(file).deny_read)
    if injector := file.injector:
        if injector.store:
            yield "injector.store", injector.store
        yield from (("injector.forbidden_stores", path) for path in injector.forbidden_stores)


def _needed(
    file: LauncherFile, caller: Caller, harness: str, config: Path
) -> Iterable[tuple[str, Path]]:
    yield "Slime Mold's settings", config / "slimemold"
    yield "the launcher file", caller.launcher_file
    yield "Bellhop's settings", config / "bellhop"
    if harness != "antigravity" and (home := file.harnesses.get(harness)):
        yield from (("the session folders", home.home / name) for name in SESSION_FOLDERS)
    if sandbox := file.spore_sandbox:
        yield "the checkout root", sandbox.root
        for project, origin in sandbox.repositories.items():
            if origin.startswith("/"):
                yield f"the origin of {project}", Path(origin)
    yield "Slime Mold's runtime", Path(sys.prefix)
    yield "Slime Mold's Python", Path(sys.base_prefix)
    yield from (("a program folder", folder) for folder in (*file.path_first, *file.path_last))
    yield from _searched(file, caller.env.get("PATH", ""), harness)
    yield from ((f"{WHERE}.read_protected", path) for path in settings(file).read_protected)


def _hidden(denied: Iterable[tuple[str, Path]], needed: Iterable[tuple[str, Path]]) -> str | None:
    places = tuple((label, place) for label, path in needed for place in _route(path))
    return next(
        (
            f"{source}: a spore needs {label} ({place}), so {path} cannot be closed"
            for source, path in denied
            for label, place in places
            if place.is_relative_to(path)
        ),
        None,
    )


def _programs(file: LauncherFile) -> Iterable[tuple[str, Path]]:
    yield from (("a program folder", folder) for folder in (*file.path_first, *file.path_last))
    for word in file.injector.command if file.injector else ():
        if word.startswith("/") and not Path(word).is_dir():
            yield "the injector", Path(word)


def _searched(file: LauncherFile, path: str, harness: str) -> Iterable[tuple[str, Path]]:
    folders = tuple(Path(entry) for entry in path.split(os.pathsep) if os.path.isabs(entry))
    yield from (("a folder on PATH", folder) for folder in folders)
    search = os.pathsep.join(map(str, (*file.path_first, *folders, *file.path_last)))
    if program := shutil.which(harness, path=search):
        yield f"the {harness} program", Path(program)


# A harness home can be the account's own home, which holds the granted folders.
def _places(named: Iterable[tuple[str, Path]], account: Path) -> tuple[tuple[str, Path], ...]:
    return tuple(
        (label, place) for label, path in named for place in _route(path) if place != account
    )


# A worker that can write at any of these places decides what the path leads to.
def _route(path: Path) -> tuple[Path, ...]:
    links: list[Path] = []
    current, todo = Path(path.anchor), list(path.parts[1:])
    while todo:
        step = current / todo.pop(0)
        if step.name == "..":
            current = current.parent
        elif len(links) < MAX_LINKS and step.is_symlink():
            links.append(true_path(current) / step.name)
            target = step.readlink()
            if target.is_absolute():
                current = Path(target.anchor)
            todo[:0] = target.parts[1:] if target.is_absolute() else target.parts
        else:
            current = step
    return (*links, true_path(path))


# Only the system's own links, such as /tmp, may stand in the way: a worker could have left another.
def _direct(source: str, path: Path, hint: str = "name that folder") -> Path:
    if not path.is_absolute():
        raise ValueError(f"{source}: expected an absolute path: {path}")
    top = Path(*path.parts[:2])
    true = true_path(path)
    if any(place.is_symlink() for place in (true, *true.parents)) or true != true_path(
        top
    ) / path.relative_to(top):
        raise ValueError(f"{source}: {path} leads to {true}: {hint}")
    return true


def _state_folders(*places: Path) -> tuple[Path, ...]:
    for place in places:
        if place.is_symlink() or (place.exists() and not place.is_dir()):
            raise ValueError(f"the nono sandbox needs a folder and no link at {place}")
    return tuple(true_path(place) for place in places if place.is_dir())


def _write_folder(folder: Path) -> Path:
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f"{WHERE}.write: expected an existing folder and no link: {folder}")
    return _direct(f"{WHERE}.write", folder)


def _readable_file(path: Path, writable: Iterable[Path]) -> Path | None:
    named = true_path(path.parent) / path.name
    if not named.exists():
        return None
    if not named.is_file():
        raise ValueError(f"{WHERE}.read_protected: expected a file: {path}")
    for folder in writable:
        if any(place.is_relative_to(folder) for place in _route(path)):
            raise ValueError(
                f"{WHERE}.read_protected: a spore could replace {path}: "
                f"it lies in or leads through {folder}"
            )
    return named


def require_plain_login(home: Path, harness: str) -> None:
    login = HARNESSES[harness].login
    if login and os.path.lexists(path := home / login) and not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"save_login: expected a regular file and no link: {path}")


def require_open_login(home: Path, harness: str, denied: Iterable[Path]) -> None:
    login = true_path(home) / (HARNESSES[harness].login or "")
    if any(login.is_relative_to(path) for path in denied):
        raise ValueError(f"save_login: {WHERE}.deny_read closes {login}")


def prepare_registry(home: Path, harness: str, *, create: bool) -> None:
    if (name := HARNESSES[harness].registry) is None:
        return
    folder = home / name
    if create and not os.path.lexists(folder):
        folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise ValueError(f"the nono sandbox needs a folder and no link at {folder}")


def make_tool_folders(folders: Folders) -> None:
    for folder in folders.tools:
        folder.mkdir(parents=True, exist_ok=True)
        _direct(f"{WHERE}.tools", folder)


def start(  # noqa: PLR0913
    file: LauncherFile,
    worker: NonoWorker,
    harness: str,
    folders: Folders,
    *,
    home: Path,
    checkout: Path,
    session: Path,
    caller: Caller,
    codex: CodexHome | None = None,
    antigravity: AntigravityHome | None = None,
) -> Start:
    nono, env = settings(file), worker_env(file, harness, caller.env)
    paths = worker_paths(
        harness,
        true_path(home),
        checkout=true_path(checkout),
        session=true_path(session),
        save_login=worker.save_login,
    )
    if codex is not None:
        auth = folders.codex_auth
        paths = replace(
            paths,
            private_home=codex.home,
            archived_sessions=true_path(codex.archived_sessions),
            fixed=(
                *(
                    codex.home / name
                    for name in (
                        "sessions",
                        "archived_sessions",
                        "auth.json",
                        "auth.lock",
                        *CODEX_CONFIG,
                    )
                ),
                *((auth / name for name in CODEX_LOCKS) if auth is not None else ()),
            ),
        )
    if antigravity is not None:
        ag_auth = folders.antigravity_auth
        paths = replace(
            paths,
            private_home=antigravity.home,
            readonly_files=antigravity.readonly_files,
            isolate_antigravity_siblings=True,
            fixed=(
                antigravity.home / ".gemini/config",
                antigravity.home / ".gemini/antigravity-cli",
                antigravity.home / ".gemini/antigravity-cli" / ANTIGRAVITY_SETTINGS,
                antigravity.home / ".gemini/config/hooks.json",
                *(
                    (antigravity.home / ".gemini/antigravity-cli" / ANTIGRAVITY_AUTH_FILE,)
                    if ag_auth is not None
                    else ()
                ),
            ),
        )
    document = profile(folders, paths)
    return Start(
        program=nono.program,
        checkout=checkout,
        profile=json.dumps(document, ensure_ascii=False).encode(),
        env={
            **({"TMPDIR": env["TMPDIR"]} if env.get("TMPDIR") else {}),
            **tool_env(nono.tools, checkout.name),
            **nono.env,
            **HARNESSES[harness].env,
            **({"CODEX_SQLITE_HOME": str(codex.home)} if codex is not None else {}),
        },
        private_tmpdir=folders.tmpdir is not None
        and any(folders.tmpdir.is_relative_to(place) for place in TEMPORARY),
    )


def open_command(start: Start) -> tuple[str, ...]:
    _keep_open_files_out()
    # The profile names the worker's own TMPDIR; nono itself starts with the system's.
    ahead = ("/usr/bin/env", f"TMPDIR={TEMPORARY[0]}") if start.private_tmpdir else ()
    env = (f"{name}={value}" for name, value in start.env.items())
    return (
        *ahead,
        str(start.program),
        "wrap",
        "--silent",
        "-p",
        f"/dev/fd/{_handed_over(start.profile)}",
        "--workdir",
        str(start.checkout),
        "--allow-cwd",
        "--",
        *(("/usr/bin/env", *env) if start.env else ()),
    )


# The injector can leave a file with secrets open.
def _keep_open_files_out() -> None:
    for name in os.listdir("/dev/fd"):
        if int(name) > sys.stderr.fileno():
            with suppress(OSError):
                os.set_inheritable(int(name), False)


# A pipe has no name, so no other process can change what nono reads from it.
def _handed_over(content: bytes) -> int:
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        try:
            written = os.write(writer, content)
        except BlockingIOError:
            written = 0
        if written != len(content):
            raise ValueError("the nono profile does not fit into a pipe: list fewer folders")
        os.set_inheritable(reader, True)
    except BaseException:
        os.close(reader)
        raise
    finally:
        os.close(writer)
    return reader
