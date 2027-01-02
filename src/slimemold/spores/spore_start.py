import contextlib
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from sys import platform as host_platform
from typing import Never

from slimemold.adapters.claude.claude_spawn import ClaudeSpawner, export_relay
from slimemold.adapters.codex.codex_spawn import CodexSpawner
from slimemold.adapters.opencode.opencode_spawn import OpenCodeSpawner, opencode_socket_name
from slimemold.adapters.pi.pi_spawn import PiSpawner
from slimemold.config import service_policy
from slimemold.config.launcher_file import LauncherFile
from slimemold.config.sync import AntigravitySpore, Settings, load_settings
from slimemold.providers import provider_out, provider_record
from slimemold.providers.provider_record import Outage
from slimemold.runtime.bindings import configured_runtime_path
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import (
    HOME_KEYS,
    LEVELS,
    Engine,
    parse_engine,
    read_source,
    valid_name,
    with_approval,
)
from slimemold.scheduler.clock_io import JSON, child_environment
from slimemold.spores import (
    dispatch_records,
    failed_start,
    job_links,
    spore_policy,
    spore_sandbox,
)
from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.attempt_readiness import rejected_push, retain_refusal
from slimemold.spores.attempt_start import FleetLauncher
from slimemold.spores.dispatch import NAME, Request, transaction
from slimemold.spores.dispatch_observation import read_report
from slimemold.spores.origin_observer import OriginObserver, OriginProgram, runtime_python_image

PRIVATE_MODE = 0o700
UNIX_PATH_BYTES = 104
PROFILES = Path("spores/profiles.toml")


def runtime_directory(config: Path, env: Mapping[str, str]) -> Path:
    path = configured_runtime_path(config, env)
    path.mkdir(mode=PRIVATE_MODE, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != PRIVATE_MODE
    ):
        raise ValueError("expected a private Bellhop runtime directory with mode 0700")
    return path


def native_command(env: Mapping[str, str], args: tuple[str, ...], timeout: float) -> JSON:
    deadline = time.monotonic() + timeout
    allow = (
        rejected_push
        if args[:2] == ("bellhop", "send")
        else retain_refusal
        if args[:3] == ("hooklinesinker", "sessions", "retain")
        else None
    )
    return read_report(
        args,
        child_environment(env),
        lambda: max(0, deadline - time.monotonic()),
        allow_error=allow,
    )


def native_spawn(_argv: tuple[str, ...]) -> Never:
    raise ValueError("Antigravity requires an original-session observer")


def executable_program(path: Path, field: str) -> Path:
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"antigravity_spore: expected an absolute executable {field}: {path}")
    return path


def python_image(config: AntigravitySpore) -> Path:
    if config.python_image is not None:
        return executable_program(config.python_image, "python_image").resolve(strict=True)
    if config.bootstrap_python is not None:
        return config.bootstrap_python.resolve(strict=True)
    return executable_program(runtime_python_image(), "python_image").resolve(strict=True)


def native_image(config: AntigravitySpore, path: str) -> Path:
    agy = shutil.which("agy", path=path)
    if agy is None:
        raise ValueError("Antigravity launch PATH requires an executable agy")
    entry = executable_program(Path(agy), "native_entry").resolve(strict=True)
    if config.native_entry is not None and (
        executable_program(config.native_entry, "native_entry").resolve(strict=True) != entry
    ):
        raise ValueError("Antigravity launch PATH does not resolve the configured agy entry")
    if config.native_image is not None:
        return executable_program(config.native_image, "native_image").resolve(strict=True)
    with entry.open("rb") as program:
        if program.read(2) == b"#!":
            raise ValueError("antigravity_spore: set native_image for an agy script")
    return entry


def native_observer(  # noqa: PLR0913, PLR0917
    directory: Path,
    settings: Settings,
    env: Mapping[str, str],
    endpoint: Path,
    worker: spore_sandbox.Worker | None,
    file: LauncherFile | None,
) -> OriginObserver:
    config = settings.antigravity_spore
    if config is None:
        raise ValueError("expected configured Antigravity spore home and executable images")
    home = config.home.resolve(strict=True)
    if home != config.home or home.name != "antigravity":
        raise ValueError("expected a canonical dedicated antigravity home")
    require_private_directory(home.lstat())
    bootstrap = executable_program(
        config.bootstrap_python or Path(sys.executable), "bootstrap_python"
    )
    python = python_image(config)
    wrapper_dir = settings.wrapper_dir and settings.wrapper_dir.resolve(strict=True)
    if worker is not None:
        launcher = Path(__file__).parents[1] / "launch.py"
        command = worker.launcher(sys.executable, "antigravity")
        cwd = worker.checkout.path
    elif wrapper_dir is None:
        launcher = (Path(__file__).parents[1] / "launch.py").resolve(strict=True)
        command = launch_module(bootstrap, settings, "antigravity")
        cwd = settings.default_cwd
    else:
        wrapper = configured_wrapper(wrapper_dir, "antigravity")
        launcher = (config.launcher_source or wrapper_dir.parent / "fleet/launch").resolve(
            strict=True
        )
        if wrapper.resolve(strict=True) != launcher:
            raise ValueError("fleet-antigravity must resolve to the configured launcher source")
        command = (str(bootstrap), "-I", str(wrapper))
        cwd = settings.default_cwd
    path = os.pathsep.join(part for part in env["PATH"].split(os.pathsep) if os.path.isabs(part))
    if wrapper_dir is not None:
        path = os.pathsep.join((str(wrapper_dir), path))
    search = path
    if file is not None and (worker is not None or wrapper_dir is None):
        search = file.search_path(path)
    native = native_image(config, search)
    return OriginObserver(
        directory,
        cwd,
        {**env, "PATH": path},
        endpoint,
        OriginProgram(
            launcher,
            command,
            python,
            native,
            home,
        ),
    )


def launch_module(python: str | Path, settings: Settings, harness: str) -> tuple[str, ...]:
    config = str(settings.built_in_launcher)
    return (str(python), "-I", "-m", "slimemold.launch", "--config", config, harness)


def managed_launcher(
    settings: Settings, worker: spore_sandbox.Worker | None, harness: str
) -> tuple[str, ...] | None:
    if worker is not None:
        return worker.launcher(sys.executable, harness)
    if settings.wrapper_dir is None or harness == "opencode":
        return launch_module(sys.executable, settings, harness)
    configured_wrapper(settings.wrapper_dir, harness)
    return None


def with_wrappers(settings: Settings, path: str) -> str:
    return path if settings.wrapper_dir is None else f"{settings.wrapper_dir}{os.pathsep}{path}"


def configured_wrapper(wrapper_dir: Path, harness: str) -> Path:
    wrapper = wrapper_dir / f"fleet-{harness}"
    if not wrapper.is_file() or not os.access(wrapper, os.X_OK):
        raise ValueError(
            f"expected an executable {wrapper.name} in the configured wrapper directory"
        )
    return wrapper


def opencode_cwd_note(cwd: Path) -> str:
    return (
        "# OpenCode working directory\n\n"
        f"Keep your OpenCode session in its startup working directory ({cwd}). "
        "Do not call `session_move` to move the session into a git worktree or subdirectory; "
        "work in other directories by path or with `git -C` instead. "
        "`slimemold spore claim`, `slimemold spore finish`, and shutdown checks verify that "
        "the session stays in this startup working directory."
    )


def prepare_role(  # noqa: PLR0913
    directory: Path,
    root: Path,
    name: str,
    checkout: Path | None = None,
    *,
    notes: Iterable[str] = (),
    role_file: Path = Path("spores/AGENTS.md"),
) -> Path:
    layers = with_approval(root, (Path("AGENTS.md"), role_file))
    prompt = "\n\n".join(f"# {path}\n\n{read_source(root / path).rstrip()}" for path in layers)
    if checkout is not None:
        prompt += (
            f"\n\n# Assigned checkout\n\nYour task already starts in its own clone at {checkout}. "
            "Use this clone for your task branch and all repository work. "
            "This checkout fulfills the worktree setup requirement for this task."
        )
    prompt += "".join(f"\n\n{note}" for note in notes)
    # Concurrent preparations may read different revisions of the role.
    revision = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    role = directory / "spores" / revision / f"{name}.md"
    replace_file(role, prompt + "\n", durable=True)
    return role


def profile_entries(root: Path) -> dict[str, object]:
    return tomllib.loads(read_source(root / PROFILES))


@dataclass(frozen=True)
class Profile:
    engine: Engine
    trains_on_requests: bool


def parse_profile(entries: Mapping[str, object], name: str) -> Profile:
    entry = entries.get(name)
    required = {"harness", "model", "effort"}
    if (
        not valid_name(name)
        or not isinstance(entry, dict)
        or not required <= entry.keys() <= required | {"trains_on_requests"}
    ):
        raise ValueError(f"unknown or invalid dispatch profile: {name}")
    trains = entry.get("trains_on_requests", True)
    if not isinstance(trains, bool):
        raise ValueError(f"{name}: trains_on_requests must be true or false")  # noqa: TRY004
    return Profile(parse_engine(entry, (*HOME_KEYS, "opencode")), trains)


def valid_profiles(entries: Mapping[str, object]) -> dict[str, Engine]:
    found = {}
    for name in entries:
        with contextlib.suppress(ValueError):
            found[name] = parse_profile(entries, name).engine
    return found


def usable_profile(
    root: Path, name: str, out: Mapping[str, Outage], project: spore_policy.Project | None
) -> Profile:
    entries = profile_entries(root)
    profile = parse_profile(entries, name)
    if project is not None and (reason := project.reason(name, profile.trains_on_requests)):
        raise ValueError(reason)
    if profile.engine.provider in out and (root / LEVELS).exists(follow_symlinks=False):
        outage = provider_record.outages([profile.engine.provider], out)
        raise ValueError(
            f"{name} cannot be used: {outage}. Dispatch the task again under a new task key."
        )
    if reason := provider_out.refusal(name, valid_profiles(entries), out):
        raise ValueError(reason)
    return profile


def require_native_start(settings: Settings) -> None:
    if settings.antigravity_spore is None:
        raise ValueError("Antigravity spore start requires [antigravity_spore] configuration")
    if host_platform != "darwin":
        raise ValueError("unsupported spore start harness: antigravity (requires Darwin)")


type Spawner = type[CodexSpawner | PiSpawner | ClaudeSpawner | OpenCodeSpawner]


def socket_name_for(harness: str, attempt: str, name: str) -> str:
    if (shared := failed_start.terminal_socket_name(harness, attempt, name)) is not None:
        return shared
    match harness:
        case "opencode":
            return opencode_socket_name(attempt)
        case "antigravity":
            return f"agy-{attempt}.tmux"
        case _:
            raise ValueError(f"unsupported spore start harness: {harness}")


def terminal_for(
    harness: str, attempt: str, name: str, settings: Settings
) -> tuple[Spawner | None, str]:
    match harness:
        case "codex":
            return CodexSpawner, socket_name_for(harness, attempt, name)
        case "opencode":
            return OpenCodeSpawner, socket_name_for(harness, attempt, name)
        case "pi":
            return PiSpawner, socket_name_for(harness, attempt, name)
        case "claude":
            return ClaudeSpawner, socket_name_for(harness, attempt, name)
        case "antigravity":
            require_native_start(settings)
            return None, socket_name_for(harness, attempt, name)
        case _:
            raise ValueError(f"unsupported spore start harness: {harness}")


def require_worker_home(settings: Settings, file: LauncherFile | None, harness: str) -> None:
    if harness == "opencode":
        if settings.launcher_file is None or file is None or harness not in file.harnesses:
            raise ValueError("OpenCode dispatch requires launcher_file with [opencode].home")
        if not file.harnesses[harness].home.is_dir():
            raise ValueError("opencode.home must name an existing directory")
    elif (home := settings.homes.get(harness)) is None or not home.is_dir():
        raise ValueError(f"expected a configured {harness.capitalize()} home")


def _verify_launcher_attempt(directory: Path, attempt: str) -> bool:
    if not (directory / NAME).exists(follow_symlinks=False):
        return False
    dispatch_records.ensure_backfilled(directory)
    with transaction(directory, initialize=False, read_only=True) as db:
        job_link = job_links.link_for_attempt(db, attempt)
        is_job = job_link is not None
        job_fields = (
            dispatch_records.JobFields(
                job_link.job, job_link.run_id, job_link.last_result_path, job_link.input_path
            )
            if job_link is not None
            else None
        )
        row = db.execute(
            "SELECT a.receipt, r.project, r.task, r.lead, r.profile, r.brief "
            "FROM attempts a JOIN requests r USING(receipt) WHERE a.attempt_id=?",
            (attempt,),
        ).fetchone()
    if row is not None:
        receipt, project, task, lead, req_profile, brief = row
        dispatch_records.verify_attempt(directory, attempt, receipt)
        dispatch_records.verify_request(
            directory,
            receipt,
            project=project,
            task=task,
            lead=lead,
            profile=req_profile,
            brief=brief,
            is_job=is_job,
            job_fields=job_fields,
        )
    return is_job


def launcher_for(  # noqa: PLR0913
    directory: Path,
    env: Mapping[str, str],
    request: Request,
    attempt: str,
    *,
    config_home: Path | None = None,
    config_dir: Path | None = None,
) -> FleetLauncher:
    resolved_config_home = (
        config_home
        if config_home is not None
        else Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    )
    resolved_config_dir = (
        config_dir if config_dir is not None else resolved_config_home / "slimemold"
    )
    account = service_policy.account_home(env)
    settings = load_settings(resolved_config_dir / "config.toml", account_home=account)
    bellhop_config = (
        settings.bellhop_config
        if config_dir is not None and config_dir != resolved_config_home / "slimemold"
        else resolved_config_home / "bellhop/config.toml"
    )
    if bellhop_config.resolve() != settings.bellhop_config.resolve():
        raise ValueError("bellhop_config does not match the current bellhop instance")
    root = settings.agents_dir
    is_job = _verify_launcher_attempt(directory, attempt)
    out = provider_record.load(resolved_config_dir).active(time.time())
    path, file = spore_sandbox.config_file(settings.launcher_file, account)
    project = spore_policy.project_for(
        root, request.project, file.spore_sandbox if file else None, env
    )
    selected = usable_profile(root, request.profile, out, project)
    profile = selected.engine
    if is_job and profile.harness in ("antigravity", "opencode"):
        raise ValueError(f"job attempts cannot use the {profile.harness} harness")
    harness = profile.harness
    name = f"spore-{attempt}"
    spawner, socket_name = terminal_for(harness, attempt, name, settings)
    if spawner is not None:
        require_worker_home(settings, file, harness)
    origin = (
        project.public_check[0]
        if project is not None and selected.trains_on_requests and project.kind == "open_source"
        else None
    )
    runtime = runtime_directory(bellhop_config, env)
    launch_env = {
        **child_environment(env),
        "PATH": with_wrappers(settings, env.get("PATH", os.defpath)),
        "BELLHOP_RUNTIME_DIR": str(runtime),
    }
    worker = spore_sandbox.prepare_worker(
        directory,
        path,
        file,
        request,
        attempt,
        env,
        origin,
        harness=harness,
        launch_env=launch_env,
        guarded={
            "the agent definitions": settings.agents_dir,
            **({"the wrapper folder": settings.wrapper_dir} if settings.wrapper_dir else {}),
        },
    )
    endpoint = runtime / socket_name
    if len(os.fsencode(endpoint)) >= UNIX_PATH_BYTES:
        raise ValueError(
            f"the Bellhop runtime path is too long for the {harness.capitalize()} terminal socket"
        )
    if harness != "codex" and os.path.lexists(endpoint):
        raise ValueError(f"dispatch {harness.capitalize()} terminal socket already exists")
    observer = None
    opencode_cwd = None
    spawn: Callable[[tuple[str, ...]], subprocess.Popen[bytes]]
    if spawner is None:
        observer = native_observer(directory, settings, launch_env, endpoint, worker, file)
        spawn = native_spawn
    else:
        managed = managed_launcher(settings, worker, harness)
        cwd = worker.checkout.path if worker is not None else settings.default_cwd
        if harness == "opencode":
            opencode_cwd = cwd.resolve(strict=True)
        else:
            launch_env[HOME_KEYS[harness]] = str(settings.homes[harness])
        spawn = spawner(directory, cwd, launch_env, managed=managed)
    notes = (
        *(worker.notes if worker is not None else ()),
        *((opencode_cwd_note(opencode_cwd),) if opencode_cwd is not None else ()),
    )
    role = prepare_role(
        directory,
        root,
        name,
        worker.checkout.path if worker is not None else None,
        notes=notes,
        role_file=Path("jobs/AGENTS.md") if is_job else Path("spores/AGENTS.md"),
    )
    relay = export_relay(role, launch_env) if harness == "claude" else None
    return FleetLauncher(
        {request.profile: profile},
        role,
        runtime,
        spawn,
        relay,
        observe_origin=observer,
        origin_app_home=observer.app_home if observer is not None else None,
        sandboxed=worker is not None,
        opencode_cwd=opencode_cwd,
    )
