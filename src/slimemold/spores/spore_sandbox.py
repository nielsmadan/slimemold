import os
import sqlite3
import stat
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from slimemold.config.launcher_file import (
    CONFIG,
    SESSION_DIR,
    WORKDIR,
    LauncherFile,
    SporeSandbox,
    read_launcher_file,
)
from slimemold.config.service_policy import account_home
from slimemold.runtime.launch_records import clock_directory
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import processes
from slimemold.runtime.session_dirs import claude_project_folder, pi_project_folder
from slimemold.spores import attempt_origin, spore_checkout, spore_diagnostics
from slimemold.spores.attempt_readiness import saved_exchange
from slimemold.spores.dispatch import NAME, Request, checked_id, table_exists, transaction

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
    "Check the sandbox command and its policy. The command must exec the harness in place"
)
SESSION_DIR_MODE = 0o700
CLAUDE_MAX_PROJECT_NAME = 200
SESSION_DIR_REFUSALS = {
    "codex": "Codex stores sessions by date rather than per checkout",
    "antigravity": "Antigravity stores sessions by conversation ID rather than per checkout",
    "opencode": "OpenCode stores sessions in one database rather than per checkout",
}


@dataclass(frozen=True)
class Worker:
    config: Path
    attempt: str
    checkout: spore_checkout.Checkout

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


def executable(command: tuple[str, ...]) -> None:
    program = Path(command[0])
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
    reason = SESSION_DIR_REFUSALS.get(harness, f"{harness} has no per-checkout session directory")
    raise ValueError(f"{SESSION_DIR} is not supported for {harness} ({reason})")


def require_session_dir_config(
    profile: str, command: Sequence[str], harness: str, root: Path
) -> None:
    if SESSION_DIR not in command:
        return
    try:
        resolved = root.resolve()
    except OSError:
        resolved = root
    try:
        session_dir_parts(harness, resolved / f"spore-{'0' * 32}")
    except ValueError as error:
        raise ValueError(f"spore_sandbox.profiles.{profile}: {error}") from None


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
            f"missing spore_sandbox.repositories.{project} for worker profile {profile}"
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
) -> Worker | None:
    sandbox = file.spore_sandbox if file is not None else None
    repository = repository_for(sandbox, request.project, request.profile)
    if file is None or sandbox is None or repository is None:
        if (directory / NAME).exists():
            with transaction(directory, initialize=False, read_only=True) as db:
                if spore_checkout.recorded(db, attempt) is not None:
                    raise ValueError("the launcher file no longer selects this worker's sandbox")
        return None
    command = sandbox.profiles[request.profile]
    executable(command)
    require_session_dir_config(request.profile, command, harness, sandbox.root)
    checkout = spore_checkout.prepare(
        directory,
        attempt,
        sandbox.root,
        repository,
        file.digest,
        env,
        checked_origin=checked_origin,
    )
    return Worker(path, attempt, checkout)


def prefix(  # noqa: PLR0913
    file: LauncherFile,
    state: Path,
    args: Sequence[str],
    attempt: str | None,
    *,
    harness: str,
    create: bool = True,
) -> tuple[str, ...]:
    if attempt is None:
        return ()
    checked_id(attempt, "sandbox attempt ID")
    directory = clock_directory(state)
    match args:
        case (_, _, prompt, *_):
            role = Path(prompt)
        case _:
            raise ValueError("sandbox attempt is missing the worker role")
    if role.stem != f"spore-{attempt}" or role.parent.parent != directory / "spores":
        raise ValueError("sandbox attempt does not match the worker role")
    with transaction(directory, initialize=False, read_only=True) as db:
        checkout = spore_checkout.recorded(db, attempt)
        row = db.execute(
            "SELECT profile FROM requests JOIN attempts USING(receipt) WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
    sandbox = file.spore_sandbox
    if (
        sandbox is None
        or checkout is None
        or row is None
        or checkout.launcher_digest != file.digest
    ):
        raise ValueError("the sandbox launch no longer matches the recorded checkout")
    profile_name = row[0]
    command = sandbox.profiles.get(profile_name)
    if command is None or Path.cwd() != checkout.path:
        raise ValueError("the sandbox launch is outside its assigned checkout or profile")
    spore_checkout.verify(checkout)
    executable(command)
    session: Path | None = None
    if SESSION_DIR in command:
        harness_profile = file.harnesses.get(harness)
        if harness_profile is None:
            raise ValueError(f"the launcher file has no [{harness}] table")
        session = prepare_session_dir(harness_profile.home, harness, checkout.path, create=create)
    return tuple(
        str(checkout.path)
        if word == WORKDIR
        else str(session)
        if word == SESSION_DIR and session is not None
        else word
        for word in command
    )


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
        ordinary, origin = saved_exchange(db, attempt), attempt_origin.stored(db, attempt)
        if (
            checkout is None
            or checkout.state != "ready"
            or (ordinary is not None and ordinary.failure is not None)
            or (origin is not None and origin.failure is not None)
        ):
            raise ValueError("the checkout can no longer start a sandbox wrapper")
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
