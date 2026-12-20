import hashlib
import os
import stat
import tomllib
from collections.abc import Mapping
from pathlib import Path

from slimemold.attempt_start import FleetLauncher, Profile
from slimemold.claude_spawn import ClaudeSpawner, export_relay
from slimemold.claude_spawn import terminal_socket_name as claude_socket_name
from slimemold.codex_spawn import CodexSpawner
from slimemold.dispatch import Request
from slimemold.layout import HOME_KEYS, read_source, required_string
from slimemold.pi_spawn import PiSpawner, terminal_socket_name
from slimemold.sync import load_settings, replace_file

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


def launcher_for(
    directory: Path, env: Mapping[str, str], request: Request, attempt: str
) -> FleetLauncher:
    config_home = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    settings = load_settings(config_home / "slimemold/config.toml")
    bellhop_config = config_home / "bellhop/config.toml"
    if bellhop_config.resolve() != settings.bellhop_config.resolve():
        raise ValueError("bellhop_config does not match the current bellhop instance")
    root = settings.agents_dir
    spores = root / "spores"
    entry = tomllib.loads(read_source(spores / "profiles.toml")).get(request.profile)
    if not isinstance(entry, dict) or entry.keys() != {"harness", "model", "effort"}:
        raise ValueError(f"unknown or invalid dispatch profile: {request.profile}")
    profile = Profile(*(required_string(entry, key) for key in ("harness", "model", "effort")))
    harness = profile.harness
    name = f"spore-{attempt}"
    spawner: type[CodexSpawner | PiSpawner | ClaudeSpawner]
    match harness:
        case "codex":
            spawner = CodexSpawner
            socket_name = f"codex-{name}-{attempt[:8]}.tmux"
        case "pi":
            spawner = PiSpawner
            socket_name = terminal_socket_name(name)
        case "claude":
            spawner = ClaudeSpawner
            socket_name = claude_socket_name(name)
        case _:
            raise ValueError(f"unsupported spore start harness: {harness}")
    home = settings.homes.get(harness)
    if home is None or not home.is_dir():
        raise ValueError(f"expected a configured {harness.capitalize()} home")
    wrapper = settings.wrapper_dir / f"fleet-{harness}"
    if not wrapper.is_file() or not os.access(wrapper, os.X_OK):
        raise ValueError(
            f"expected an executable {wrapper.name} in the configured wrapper directory"
        )
    runtime = runtime_directory(bellhop_config, env)
    endpoint = runtime / socket_name
    if len(os.fsencode(endpoint)) >= UNIX_PATH_BYTES:
        raise ValueError(
            f"the Bellhop runtime path is too long for the {harness.capitalize()} terminal socket"
        )
    if harness in ("pi", "claude") and os.path.lexists(endpoint):
        raise ValueError(f"dispatch {harness.capitalize()} terminal socket already exists")
    launch_env = {
        **env,
        "PATH": os.pathsep.join((str(settings.wrapper_dir), env.get("PATH", os.defpath))),
        HOME_KEYS[harness]: str(home),
        "BELLHOP_RUNTIME_DIR": str(runtime),
    }
    launcher = spawner(directory, settings.default_cwd, launch_env)
    layers = (Path("AGENTS.md"), Path("spores/AGENTS.md"))
    prompt = "\n\n".join(f"# {path}\n\n{read_source(root / path).rstrip()}" for path in layers)
    # Concurrent preparations may read different revisions of the role.
    revision = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    role = directory / "spores" / revision / f"{name}.md"
    replace_file(role, prompt + "\n", durable=True)
    relay = export_relay(role, launch_env) if harness == "claude" else None
    return FleetLauncher({request.profile: profile}, role, runtime, launcher, relay)
