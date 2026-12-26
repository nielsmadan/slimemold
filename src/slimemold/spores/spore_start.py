import contextlib
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from sys import platform as host_platform
from typing import Never

from slimemold.adapters.claude.claude_spawn import ClaudeSpawner, export_relay
from slimemold.adapters.claude.claude_spawn import terminal_socket_name as claude_socket_name
from slimemold.adapters.codex.codex_spawn import CodexSpawner
from slimemold.adapters.pi.pi_spawn import PiSpawner, terminal_socket_name
from slimemold.config import service_policy
from slimemold.config.sync import Settings, load_settings
from slimemold.providers import provider_out, provider_record
from slimemold.providers.provider_record import Outage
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
from slimemold.spores import spore_sandbox
from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.attempt_readiness import rejected_push, retain_refusal
from slimemold.spores.attempt_start import FleetLauncher
from slimemold.spores.dispatch import Request
from slimemold.spores.dispatch_observation import read_report
from slimemold.spores.origin_observer import OriginObserver, OriginProgram

PRIVATE_MODE = 0o700
UNIX_PATH_BYTES = 104


def runtime_directory(config: Path, env: Mapping[str, str]) -> Path:
    value = env.get("BELLHOP_RUNTIME_DIR")
    if not value:
        try:
            configured = tomllib.loads(config.read_text(encoding="utf-8"))
        except FileNotFoundError:
            configured = {}
        value = configured.get("runtime_dir", f"/tmp/bellhop-{os.getuid()}")  # noqa: S108
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("expected an absolute Bellhop runtime directory")
    path = Path(value)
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


def native_observer(
    directory: Path,
    settings: Settings,
    env: Mapping[str, str],
    endpoint: Path,
    worker: spore_sandbox.Worker | None,
) -> OriginObserver:
    config = settings.antigravity_spore
    if config is None:
        raise ValueError("expected configured Antigravity spore home and executable images")
    home = config.home.resolve(strict=True)
    if home != config.home or home.name != "antigravity":
        raise ValueError("expected a canonical dedicated antigravity home")
    require_private_directory(home.lstat())
    for program in (
        config.bootstrap_python,
        config.python_image,
        config.native_entry,
        config.native_image,
    ):
        if not program.is_file() or not os.access(program, os.X_OK):
            raise ValueError("expected executable Antigravity spore programs")
    wrapper_dir = settings.wrapper_dir.resolve(strict=True)
    if worker is not None:
        launcher = Path(__file__).parents[1] / "launch.py"
        command = worker.launcher(sys.executable, "antigravity")
        cwd = worker.checkout.path
    else:
        wrapper = wrapper_dir / configured_wrapper(settings, "antigravity").name
        launcher = (config.launcher_source or wrapper_dir.parent / "fleet/launch").resolve(
            strict=True
        )
        if wrapper.resolve(strict=True) != launcher:
            raise ValueError("fleet-antigravity must resolve to the configured launcher source")
        command = (str(config.bootstrap_python), "-I", str(wrapper))
        cwd = settings.default_cwd
    path = os.pathsep.join(part for part in env["PATH"].split(os.pathsep) if os.path.isabs(part))
    path = os.pathsep.join((str(wrapper_dir), path))
    agy = shutil.which("agy", path=path)
    if agy is None or Path(agy).resolve(strict=True) != config.native_entry.resolve(strict=True):
        raise ValueError("Antigravity launch PATH does not resolve the configured agy entry")
    return OriginObserver(
        directory,
        cwd,
        {**env, "PATH": path},
        endpoint,
        OriginProgram(
            launcher,
            command,
            config.python_image,
            config.native_image,
            home,
        ),
    )


def configured_wrapper(settings: Settings, harness: str) -> Path:
    wrapper = settings.wrapper_dir / f"fleet-{harness}"
    if not wrapper.is_file() or not os.access(wrapper, os.X_OK):
        raise ValueError(
            f"expected an executable {wrapper.name} in the configured wrapper directory"
        )
    return wrapper


def prepare_role(directory: Path, root: Path, name: str, checkout: Path | None = None) -> Path:
    layers = with_approval(root, (Path("AGENTS.md"), Path("spores/AGENTS.md")))
    prompt = "\n\n".join(f"# {path}\n\n{read_source(root / path).rstrip()}" for path in layers)
    if checkout is not None:
        prompt += (
            f"\n\n# Assigned checkout\n\nYour task already starts in its own clone at {checkout}. "
            "Use this clone for your task branch and all repository work. "
            "This checkout fulfills the worktree setup requirement for this task."
        )
    # Concurrent preparations may read different revisions of the role.
    revision = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    role = directory / "spores" / revision / f"{name}.md"
    replace_file(role, prompt + "\n", durable=True)
    return role


def profile_entries(root: Path) -> dict[str, object]:
    return tomllib.loads(read_source(root / "spores/profiles.toml"))


def parse_profile(entries: Mapping[str, object], name: str) -> Engine:
    entry = entries.get(name)
    if (
        not valid_name(name)
        or not isinstance(entry, dict)
        or entry.keys() != {"harness", "model", "effort"}
    ):
        raise ValueError(f"unknown or invalid dispatch profile: {name}")
    return parse_engine(entry, (*HOME_KEYS, "antigravity"))


def valid_profiles(entries: Mapping[str, object]) -> dict[str, Engine]:
    found = {}
    for name in entries:
        with contextlib.suppress(ValueError):
            found[name] = parse_profile(entries, name)
    return found


def usable_profile(root: Path, name: str, out: Mapping[str, Outage]) -> Engine:
    entries = profile_entries(root)
    profile = parse_profile(entries, name)
    if profile.provider in out and (root / LEVELS).exists(follow_symlinks=False):
        outage = provider_record.outages([profile.provider], out)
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


type Spawner = type[CodexSpawner | PiSpawner | ClaudeSpawner]


def terminal_for(
    harness: str, attempt: str, name: str, settings: Settings
) -> tuple[Spawner | None, str]:
    match harness:
        case "codex":
            return CodexSpawner, f"codex-{name}-{attempt[:8]}.tmux"
        case "pi":
            return PiSpawner, terminal_socket_name(name)
        case "claude":
            return ClaudeSpawner, claude_socket_name(name)
        case "antigravity":
            require_native_start(settings)
            return None, f"agy-{attempt}.tmux"
        case _:
            raise ValueError(f"unsupported spore start harness: {harness}")


def launcher_for(
    directory: Path, env: Mapping[str, str], request: Request, attempt: str
) -> FleetLauncher:
    config_home = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    account = service_policy.account_home(env)
    settings = load_settings(config_home / "slimemold/config.toml", account_home=account)
    bellhop_config = config_home / "bellhop/config.toml"
    if bellhop_config.resolve() != settings.bellhop_config.resolve():
        raise ValueError("bellhop_config does not match the current bellhop instance")
    root = settings.agents_dir
    out = provider_record.load(config_home / "slimemold").active(time.time())
    profile = usable_profile(root, request.profile, out)
    harness = profile.harness
    name = f"spore-{attempt}"
    spawner, socket_name = terminal_for(harness, attempt, name, settings)
    home = settings.homes.get(harness)
    if spawner is not None and (home is None or not home.is_dir()):
        raise ValueError(f"expected a configured {harness.capitalize()} home")
    worker = spore_sandbox.prepare(directory, settings.launcher_file, request, attempt, env)
    if worker is None and spawner is not None:
        configured_wrapper(settings, harness)
    runtime = runtime_directory(bellhop_config, env)
    endpoint = runtime / socket_name
    if len(os.fsencode(endpoint)) >= UNIX_PATH_BYTES:
        raise ValueError(
            f"the Bellhop runtime path is too long for the {harness.capitalize()} terminal socket"
        )
    if harness != "codex" and os.path.lexists(endpoint):
        raise ValueError(f"dispatch {harness.capitalize()} terminal socket already exists")
    launch_env = {
        **child_environment(env),
        "PATH": os.pathsep.join((str(settings.wrapper_dir), env.get("PATH", os.defpath))),
        "BELLHOP_RUNTIME_DIR": str(runtime),
    }
    observer = None
    spawn: Callable[[tuple[str, ...]], subprocess.Popen[bytes]]
    if spawner is None:
        observer = native_observer(directory, settings, launch_env, endpoint, worker)
        spawn = native_spawn
    else:
        launch_env[HOME_KEYS[harness]] = str(home)
        managed = worker.launcher(sys.executable, harness) if worker is not None else None
        cwd = worker.checkout.path if worker is not None else settings.default_cwd
        spawn = spawner(directory, cwd, launch_env, managed=managed)
    role = prepare_role(directory, root, name, worker.checkout.path if worker is not None else None)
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
    )
