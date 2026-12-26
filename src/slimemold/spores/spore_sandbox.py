import os
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from slimemold.config.launcher_file import (
    CONFIG,
    WORKDIR,
    LauncherFile,
    SporeSandbox,
    read_launcher_file,
)
from slimemold.config.service_policy import account_home
from slimemold.config.sync import load_settings
from slimemold.runtime.launch_records import clock_directory
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import processes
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


def dispatch_config(config: Path, env: Mapping[str, str]) -> SporeSandbox | None:
    account = account_home(env)
    try:
        named = load_settings(config / "config.toml", account_home=account).launcher_file
    except FileNotFoundError:
        named = None
    _, file = config_file(named, account)
    return file.spore_sandbox if file is not None else None


def prepare(
    directory: Path,
    config: Path | None,
    request: Request,
    attempt: str,
    env: Mapping[str, str],
) -> Worker | None:
    path, file = config_file(config, account_home(env))
    sandbox = file.spore_sandbox if file is not None else None
    repository = repository_for(sandbox, request.project, request.profile)
    if file is None or sandbox is None or repository is None:
        if (directory / NAME).exists():
            with transaction(directory, initialize=False, read_only=True) as db:
                if spore_checkout.recorded(db, attempt) is not None:
                    raise ValueError("the launcher file no longer selects this worker's sandbox")
        return None
    executable(sandbox.profiles[request.profile])
    checkout = spore_checkout.prepare(
        directory, attempt, sandbox.root, repository, file.digest, env
    )
    return Worker(path, attempt, checkout)


def prefix(
    file: LauncherFile, state: Path, args: Sequence[str], attempt: str | None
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
    command = sandbox.profiles.get(row[0])
    if command is None or Path.cwd() != checkout.path:
        raise ValueError("the sandbox launch is outside its assigned checkout or profile")
    spore_checkout.verify(checkout)
    executable(command)
    return tuple(str(checkout.path) if word == WORKDIR else word for word in command)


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
