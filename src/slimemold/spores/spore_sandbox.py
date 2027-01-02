import os
import sqlite3
import stat
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Never

from slimemold.config.launcher_file import (
    CONFIG,
    SESSION_DIR,
    WORKDIR,
    HarnessProfile,
    LauncherFile,
    NonoWorker,
    SporeSandbox,
    WorkerSandbox,
    read_launcher_file,
)
from slimemold.config.sandbox_tools import tool_notes
from slimemold.config.service_policy import account_home
from slimemold.runtime.launch_records import clock_directory
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import processes
from slimemold.runtime.session_dirs import claude_project_folder, pi_project_folder
from slimemold.spores import (
    attempt_origin,
    dispatch_records,
    nono_sandbox,
    spore_checkout,
    spore_diagnostics,
)
from slimemold.spores.attempt_readiness import saved_exchange
from slimemold.spores.codex_worker_home import prepare_codex_home, verified_codex_home
from slimemold.spores.dispatch import NAME, Request, checked_id, table_exists, transaction
from slimemold.spores.nono_profile import HARNESSES, Folders
from slimemold.spores.nono_sandbox import Caller

ATTEMPT = "SLIMEMOLD_SPORE_SANDBOX_ATTEMPT"
WRAPPERS = "attempt_sandbox_wrappers"
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_sandbox_wrappers (
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    role TEXT NOT NULL, pid INTEGER NOT NULL, started_at INTEGER NOT NULL,
    PRIMARY KEY (attempt_id, role)
) STRICT
"""
REFUSAL = (
    "sandboxed launch exited or could not be verified before the harness started. "
    "Check [spore_sandbox] in the launcher file: for nono its program and version, for another "
    "sandbox its command and policy. That command must exec the harness in place"
)
STILL_RUNNING = (
    "launch did not finish starting before the harness joined; recorded startup process is still "
    "running"
)
SESSION_DIR_MODE = 0o700
CLAUDE_MAX_PROJECT_NAME = 200
SESSION_DIR_REFUSALS = {
    "codex": "Codex stores sessions by date rather than per checkout",
    "antigravity": "Antigravity stores sessions by conversation ID rather than per checkout",
    "opencode": "OpenCode stores sessions in one database rather than per checkout",
}


@dataclass(frozen=True)
class CodexConfinement:
    home: Path
    checkout: Path
    key: str | None


@dataclass(frozen=True)
class Confinement:
    prefix: tuple[str, ...] = ()
    withheld: frozenset[str] = frozenset()
    codex: CodexConfinement | None = None

    def visible(self, env: Mapping[str, str]) -> dict[str, str]:
        return {name: value for name, value in env.items() if name not in self.withheld}


@dataclass(frozen=True)
class NonoSelection:
    folders: Folders
    withheld: frozenset[str]
    codex_key: str | None


@dataclass(frozen=True)
class Worker:
    config: Path
    attempt: str
    checkout: spore_checkout.Checkout
    notes: tuple[str, ...] = ()

    def launcher(self, python: str, harness: str) -> tuple[str, ...]:
        return (
            "/usr/bin/env",
            f"{ATTEMPT}={self.attempt}",
            python,
            "-I",
            "-m",
            "slimemold.launch",
            "--config",
            str(self.config),
            harness,
        )


def executable(program: Path) -> None:
    if not program.is_file() or not os.access(program, os.X_OK):
        raise ValueError(f"sandbox program is missing or not executable: {program}")


def session_dir_parts(harness: str, checkout: Path) -> tuple[str, str]:
    if harness == "claude":
        encoded = claude_project_folder(checkout)
        if len(encoded) > CLAUDE_MAX_PROJECT_NAME:
            raise ValueError(
                f"spore_sandbox.root produces a Claude Code session directory name longer than "
                f"{CLAUDE_MAX_PROJECT_NAME} characters ({len(encoded)}); shorten spore_sandbox.root"
            )
        return "projects", encoded
    if harness == "pi":
        return "sessions", pi_project_folder(checkout)
    raise ValueError(f"{SESSION_DIR} is not supported for {harness} ({_no_session_dir(harness)})")


def _no_session_dir(harness: str) -> str:
    return SESSION_DIR_REFUSALS.get(harness, f"{harness} has no per-checkout session directory")


def require_supported_worker(
    profile: str, selected: WorkerSandbox, harness: str, root: Path
) -> None:
    where = f"spore_sandbox.profiles.{profile}"
    if isinstance(selected, NonoWorker):
        if (needs := HARNESSES.get(harness)) is None:
            raise ValueError(
                f"{where}: the nono sandbox is not supported for {harness} "
                f"({_no_session_dir(harness)})"
            )
        if selected.save_login and needs.login is None:
            raise ValueError(f"{where}: save_login is not supported for {harness}")
        if harness == "codex":
            return
    elif SESSION_DIR not in selected:
        return
    try:
        resolved = root.resolve()
    except OSError as error:
        raise ValueError(f"cannot resolve spore_sandbox.root {root}: {error}") from None
    try:
        session_dir_parts(harness, resolved / f"spore-{'0' * 32}")
    except ValueError as error:
        raise ValueError(f"{where}: {error}") from None


def withheld_secrets(
    file: LauncherFile, profile: str, selected: WorkerSandbox, harness: str
) -> frozenset[str]:
    if not isinstance(selected, NonoWorker) or selected.secrets is None:
        return frozenset()
    where = f"spore_sandbox.profiles.{profile}.secrets"
    entry = _harness_entry(file, harness)
    if unknown := [name for name in selected.secrets if name not in entry.secrets]:
        raise ValueError(f"{where}: not listed under [{harness}]: {', '.join(unknown)}")
    if missing := [name for name in entry.required_secrets if name not in selected.secrets]:
        raise ValueError(f"{where}: [{harness}] requires {', '.join(missing)}")
    return frozenset(entry.secrets) - set(selected.secrets)


def prepare_session_dir(home: Path, harness: str, checkout: Path, *, create: bool = True) -> Path:
    parent_name, leaf_name = session_dir_parts(harness, checkout)
    parent, session = home / parent_name, home / parent_name / leaf_name
    if not home.is_absolute() or home.is_symlink() or not home.is_dir() or home.resolve() != home:
        raise ValueError(f"session directory home must be a direct existing directory: {home}")
    if home.lstat().st_uid != os.getuid():
        raise ValueError(f"session directory is not owned by the current user: {home}")
    for folder in (parent, session):
        if not os.path.lexists(folder):
            if not create:
                return session
            folder.mkdir(mode=SESSION_DIR_MODE, exist_ok=True)
        info = folder.lstat()
        if stat.S_ISLNK(info.st_mode) or folder.resolve() != folder:
            raise ValueError(f"session directory path must not contain a symlink: {folder}")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"session directory path exists and is not a directory: {folder}")
        if info.st_uid != os.getuid():
            raise ValueError(f"session directory is not owned by the current user: {folder}")
    return session


def config_file(config: Path | None, account: Path) -> tuple[Path, LauncherFile | None]:
    path = config or account / CONFIG
    try:
        return path, read_launcher_file(path, account)
    except FileNotFoundError:
        if config is not None:
            raise
        return path, None


def repository_for(sandbox: SporeSandbox | None, project: str, profile: str) -> str | None:
    if sandbox is None or profile not in sandbox.profiles:
        return None
    if (repository := sandbox.repositories.get(project)) is None:
        raise ValueError(
            f"missing spore_sandbox.repositories.{project} for spore profile {profile}"
        )
    return repository


def prepare(  # noqa: PLR0913
    directory: Path,
    config: Path | None,
    request: Request,
    attempt: str,
    env: Mapping[str, str],
    *,
    harness: str,
) -> Worker | None:
    path, file = config_file(config, account_home(env))
    return prepare_worker(directory, path, file, request, attempt, env, None, harness=harness)


def prepare_worker(  # noqa: PLR0913, PLR0917
    directory: Path,
    path: Path,
    file: LauncherFile | None,
    request: Request,
    attempt: str,
    env: Mapping[str, str],
    checked_origin: str | None,
    *,
    harness: str,
    launch_env: Mapping[str, str] | None = None,
    guarded: Mapping[str, Path] = MappingProxyType({}),
) -> Worker | None:
    sandbox = file.spore_sandbox if file is not None else None
    repository = repository_for(sandbox, request.project, request.profile)
    if (directory / NAME).exists():
        dispatch_records.ensure_backfilled(directory)
        with transaction(directory, initialize=False, read_only=True) as db:
            attempt_row = db.execute(
                "SELECT a.receipt, r.project, r.task, r.lead, r.profile, r.brief "
                "FROM attempts a JOIN requests r USING(receipt) WHERE a.attempt_id=?",
                (attempt,),
            ).fetchone()
            if attempt_row is not None:
                receipt, proj, task, lead, prof, brief = attempt_row
                is_job = (
                    table_exists(db, "job_run_attempts")
                    and db.execute(
                        "SELECT 1 FROM job_run_attempts WHERE attempt_id=?", (attempt,)
                    ).fetchone()
                    is not None
                )
                dispatch_records.verify_attempt(directory, attempt, receipt)
                dispatch_records.verify_request(
                    directory,
                    receipt,
                    project=proj,
                    task=task,
                    lead=lead,
                    profile=prof,
                    brief=brief,
                    is_job=is_job,
                )
    if file is None or sandbox is None or repository is None:
        if (directory / NAME).exists():
            with transaction(directory, initialize=False, read_only=True) as db:
                if spore_checkout.recorded(db, attempt) is not None:
                    raise ValueError("the launcher file no longer selects this spore's sandbox")
        return None
    selected = sandbox.profiles[request.profile]
    notes: tuple[str, ...] = ()
    nono: NonoSelection | None = None
    if isinstance(selected, NonoWorker):
        caller = Caller(
            launcher_file=path,
            account=account_home(env),
            env=env if launch_env is None else launch_env,
            guarded=guarded,
        )
        nono = _nono_folders(file, caller, request.profile, selected, harness)
        notes = tool_notes(nono_sandbox.settings(file).tools)
    else:
        executable(Path(selected[0]))
        require_supported_worker(request.profile, selected, harness, sandbox.root)
    checkout = spore_checkout.prepare(
        directory,
        attempt,
        sandbox.root,
        repository,
        file.digest,
        env,
        checked_origin=checked_origin,
    )
    if nono is not None and harness == "codex":
        auth = nono.folders.codex_auth
        if auth is not None:
            nono_sandbox.prepare_codex_login(auth, create=True)
        prepare_codex_home(
            directory, attempt, checkout.path, _harness_home(file, harness), auth_dir=auth
        )
    return Worker(path, attempt, checkout, notes)


def _nono_folders(
    file: LauncherFile, caller: Caller, profile: str, selected: NonoWorker, harness: str
) -> NonoSelection:
    if (sandbox := file.spore_sandbox) is None:
        raise ValueError("the launcher file has no [spore_sandbox] table")
    program = nono_sandbox.settings(file).program
    executable(program)
    nono_sandbox.require_program(program)
    require_supported_worker(profile, selected, harness, sandbox.root)
    entry = _harness_entry(file, harness)
    home = entry.home
    withheld = withheld_secrets(file, profile, selected, harness)
    key = (
        nono_sandbox.codex_provider_key(home, frozenset(entry.secrets) - withheld)
        if harness == "codex"
        else None
    )
    if selected.save_login:
        nono_sandbox.require_plain_login(home, harness)
    nono_sandbox.prepare_registry(home, harness, create=False)
    folders = nono_sandbox.checked_folders(
        file, caller, harness, saved_codex_login=harness == "codex" and key is None
    )
    if folders.codex_auth is not None:
        nono_sandbox.prepare_codex_login(folders.codex_auth, create=False)
    if selected.save_login:
        nono_sandbox.require_open_login(home, harness, folders.denied)
    return NonoSelection(folders, withheld, key)


def check_launch(  # noqa: PLR0913
    file: LauncherFile,
    state: Path,
    args: Sequence[str],
    attempt: str | None,
    *,
    harness: str,
    caller: Caller,
) -> None:
    if attempt is not None:
        _launch(file, state, args, attempt, harness=harness, caller=caller, create=False)


def prefix(  # noqa: PLR0913
    file: LauncherFile,
    state: Path,
    args: Sequence[str],
    attempt: str | None,
    *,
    harness: str,
    caller: Caller,
) -> Confinement:
    if attempt is None:
        return Confinement()
    launch, withheld, codex = _launch(
        file, state, args, attempt, harness=harness, caller=caller, create=True
    )
    command = launch if isinstance(launch, tuple) else nono_sandbox.open_command(launch)
    return Confinement(command, withheld, codex)


def _launch(  # noqa: PLR0913
    file: LauncherFile,
    state: Path,
    args: Sequence[str],
    attempt: str,
    *,
    harness: str,
    caller: Caller,
    create: bool,
) -> tuple[tuple[str, ...] | nono_sandbox.Start, frozenset[str], CodexConfinement | None]:
    profile, checkout = _assigned(file, state, args, attempt)
    if (sandbox := file.spore_sandbox) is None or (
        selected := sandbox.profiles.get(profile)
    ) is None:
        raise ValueError("the sandbox launch is outside its assigned checkout or profile")
    if isinstance(selected, NonoWorker):
        if checkout.parent != sandbox.root.resolve():
            raise ValueError("the sandbox launch is outside the configured checkout root")
        nono = _nono_folders(file, caller, profile, selected, harness)
        home = _harness_home(file, harness)
        codex = (
            verified_codex_home(
                clock_directory(state), attempt, checkout, home, auth_dir=nono.folders.codex_auth
            )
            if harness == "codex"
            else None
        )
        session = (
            codex.sessions if codex else prepare_session_dir(home, harness, checkout, create=create)
        )
        clock = clock_directory(state)
        if create:
            nono_sandbox.prepare_registry(home, harness, create=True)
            nono_sandbox.prepare_state(clock, harness)
            nono_sandbox.make_tool_folders(nono.folders)
        start = nono_sandbox.start(
            file,
            selected,
            harness,
            nono.folders,
            home=home,
            checkout=checkout,
            session=session,
            caller=caller,
            codex=codex,
            clock=clock,
            attempt=attempt,
        )
        return (
            start,
            nono.withheld,
            CodexConfinement(codex.home, checkout, nono.codex_key) if codex else None,
        )
    executable(Path(selected[0]))
    replaced = {WORKDIR: str(checkout)}
    if SESSION_DIR in selected:
        home = _harness_home(file, harness)
        replaced[SESSION_DIR] = str(prepare_session_dir(home, harness, checkout, create=create))
    return tuple(replaced.get(word, word) for word in selected), frozenset(), None


def _assigned(
    file: LauncherFile, state: Path, args: Sequence[str], attempt: str
) -> tuple[str, Path]:
    checked_id(attempt, "sandbox attempt ID")
    directory = clock_directory(state)
    dispatch_records.ensure_backfilled(directory)
    match args:
        case (_, _, prompt, *_):
            role = Path(prompt)
        case _:
            raise ValueError("sandbox attempt is missing the spore role")
    if role.stem != f"spore-{attempt}" or role.parent.parent != directory / "spores":
        raise ValueError("sandbox attempt does not match the spore role")
    with transaction(directory, initialize=False, read_only=True) as db:
        checkout = spore_checkout.recorded(db, attempt)
        row = db.execute(
            "SELECT a.receipt, r.project, r.task, r.lead, r.profile, r.brief "
            "FROM requests r JOIN attempts a USING(receipt) WHERE a.attempt_id=?",
            (attempt,),
        ).fetchone()
        is_job = (
            table_exists(db, "job_run_attempts")
            and db.execute(
                "SELECT 1 FROM job_run_attempts WHERE attempt_id=?", (attempt,)
            ).fetchone()
            is not None
        )
    if file.spore_sandbox is None or checkout is None or row is None:
        raise ValueError("the sandbox launch no longer matches the recorded checkout")
    receipt, project, task, lead, profile, brief = row
    dispatch_records.verify_attempt(directory, attempt, receipt)
    req_record = dispatch_records.verify_request(
        directory,
        receipt,
        project=project,
        task=task,
        lead=lead,
        profile=profile,
        brief=brief,
        is_job=is_job,
    )
    checkout_record = dispatch_records.verify_checkout(
        directory,
        attempt,
        receipt,
        root=str(checkout.path.parent),
        repository=checkout.repository,
        launcher_digest=checkout.launcher_digest,
        root_identity=checkout.root_identity,
        identity=checkout.identity,
    )
    if checkout_record.launcher_digest != file.digest:
        raise ValueError("the sandbox launch no longer matches the recorded checkout")
    if req_record.profile not in file.spore_sandbox.profiles or Path.cwd() != checkout.path:
        raise ValueError("the sandbox launch is outside its assigned checkout or profile")
    spore_checkout.verify(checkout)
    return req_record.profile, checkout.path


def _harness_home(file: LauncherFile, harness: str) -> Path:
    return _harness_entry(file, harness).home


def _harness_entry(file: LauncherFile, harness: str) -> HarnessProfile:
    try:
        return file.harnesses[harness]
    except KeyError:
        raise ValueError(f"the launcher file has no [{harness}] table") from None


def wrapper_generations(db: sqlite3.Connection, attempt: str) -> tuple[Generation, ...]:
    if not table_exists(db, WRAPPERS):
        return ()
    return tuple(
        Generation(pid, birth)
        for pid, birth in db.execute(
            "SELECT pid, started_at FROM attempt_sandbox_wrappers WHERE attempt_id=?", (attempt,)
        )
    )


def register_wrapper(directory: Path, attempt: str, role: str) -> None:
    pid = os.getpid()
    process = processes().get(pid)
    if process is None:
        raise ValueError("could not observe the sandbox launcher's process")
    with transaction(directory, initialize=False) as db:
        checkout = spore_checkout.recorded(db, attempt)
        attempt_row = db.execute(
            "SELECT receipt FROM attempts WHERE attempt_id=?", (attempt,)
        ).fetchone()
        ordinary, origin = saved_exchange(db, attempt), attempt_origin.stored(db, attempt)
        if (
            checkout is None
            or attempt_row is None
            or checkout.state != "ready"
            or (ordinary is not None and ordinary.failure is not None)
            or (origin is not None and origin.failure is not None)
        ):
            raise ValueError("the checkout can no longer start a sandbox wrapper")
        receipt = checked_id(attempt_row[0], "receipt")
        dispatch_records.verify_attempt(directory, attempt, receipt)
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
        db.execute(SCHEMA)
        db.execute(
            "INSERT INTO attempt_sandbox_wrappers VALUES (?,?,?,?)",
            (attempt, role, pid, int(process.start.timestamp())),
        )


def exec_program(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    role: str,
    command: Sequence[str],
    env: Mapping[str, str],
    *,
    secret_names: Sequence[str] = (),
) -> Never:
    register_wrapper(directory, attempt, role)
    tmux_dir = Path(tempfile.mkdtemp(prefix="slimemold-tmux-", dir="/tmp")).resolve()
    child = {key: value for key, value in env.items() if key not in {"TMUX", "TMUX_PANE"}}
    child["TMUX_TMPDIR"] = str(tmux_dir)
    try:
        relay = spore_diagnostics.capture(
            directory, attempt, role, child, tmux_dir, secret_names=secret_names
        )
    except BaseException:
        with suppress(OSError):
            tmux_dir.rmdir()
        raise
    if relay.stdin is None:
        raise OSError("the sandbox diagnostics pipe is unavailable")
    with relay.stdin:
        os.dup2(relay.stdin.fileno(), 2)
    os.execvpe(command[0], tuple(command), child)  # noqa: S606
