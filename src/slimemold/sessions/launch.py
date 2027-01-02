import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from functools import partial
from pathlib import Path
from typing import Never
from uuid import uuid4

from slimemold.adapters.antigravity.antigravity_launch import (
    args_digest,
    exec_antigravity,
    invocation,
    origin_handoff,
)
from slimemold.adapters.antigravity.antigravity_profile import require_antigravity_profile
from slimemold.adapters.antigravity.antigravity_startup import HOOK_PYTHON
from slimemold.config.launcher_file import (
    CALLER_VARIABLES,
    HOME_VARIABLES,
    HarnessProfile,
    Injector,
    LauncherFile,
    read_launcher_file,
)
from slimemold.config.launcher_file import CONFIG as DEFAULT_CONFIG
from slimemold.config.launcher_file import (
    store_environment as _store_environment,
)
from slimemold.config.service_policy import service_home
from slimemold.runtime.child_runs import RUN_LOG, log_key, log_path
from slimemold.runtime.launch_records import AGENT, CODEX_PERMANENT, LAUNCH, clock_directory
from slimemold.runtime.launch_stages import (
    INJECTED_MARKER,
    PREPARE_MARKER,
    InjectedStage,
    StagePaths,
    injected_command,
    parse_injected,
)
from slimemold.sessions.codex_trust import ensure_codex_trusted_clone_roots
from slimemold.sessions.launcher import (
    LaunchPlan,
    StartHeld,
    check_start,
    plan_launch,
    runtime_python,
)
from slimemold.spores import nono_sandbox, spore_sandbox
from slimemold.spores.attempt_origin import unique_fields
from slimemold.spores.nono_sandbox import Caller

OPERANDS = (
    "[--config FILE] {claude,codex,pi,antigravity,opencode} "
    "MODEL EFFORT PROMPT_FILE [harness arguments]"
)
USAGE = f"usage: python -I -m slimemold.launch {OPERANDS}"
CONFIG = DEFAULT_CONFIG
HOLD_LOG = "slimemold/launch-holds.log"
XDG_DEFAULTS = {
    "XDG_CONFIG_HOME": ".config",
    "XDG_DATA_HOME": ".local/share",
    "XDG_STATE_HOME": ".local/state",
}
PROGRAMS = {
    "claude": ("claude",),
    "codex": ("codex",),
    "pi": ("pi",),
    # Only the Callboard startup hook gives an Antigravity worker its role.
    "antigravity": ("agy", "callboard"),
    "opencode": ("opencode",),
}
SPORE_HANDLE = "SLIMEMOLD_SPORE_HANDLE"
SPORE_SESSION = "SLIMEMOLD_SPORE_SESSION"
CODEX_SPORE_STARTUP = "SLIMEMOLD_CODEX_SPORE_STARTUP"


@dataclass(frozen=True)
class Handoff:
    config: Path
    digest: str
    args: str
    process: Mapping[str, str]
    origin: str | None
    sandbox_attempt: str | None = None

    def encode(self) -> str:
        return json.dumps({**asdict(self), "config": str(self.config)})

    @classmethod
    def decode(cls, text: str) -> "Handoff":
        try:
            data = json.loads(text, object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            data = None
        match data:
            case {
                "config": str(config),
                "digest": str(digest),
                "args": str(args),
                "process": dict(process),
                "origin": str() | None as origin,
                "sandbox_attempt": str() | None as sandbox_attempt,
            } if len(data) == len(fields(cls)) and all(
                isinstance(value, str) for value in process.values()
            ):
                return cls(Path(config), digest, args, process, origin, sandbox_attempt)
            case _:
                raise ValueError("invalid launch handoff")


@dataclass(frozen=True)
class Launch:
    python: Path
    account: Path
    config: Path
    file: LauncherFile
    harness: str

    @property
    def profile(self) -> HarnessProfile:
        try:
            return self.file.harnesses[self.harness]
        except KeyError:
            raise ValueError(f"the launcher file has no [{self.harness}] table") from None


def main(argv: Sequence[str], env: Mapping[str, str], account: Path) -> Never:
    match argv:
        case (marker, harness, home, config, *args) if marker == PREPARE_MARKER:
            prepare(admit(harness, Path(home), Path(config), env, check=True), args, env)
        case (marker, harness, *_) if marker == INJECTED_MARKER and harness in HOME_VARIABLES:
            finish(harness, argv[1:], env)
        case ("--config", config, harness, *args) if harness in HOME_VARIABLES:
            start(harness, account, Path(config), args, env)
        case (harness, *args) if harness in HOME_VARIABLES:
            start(harness, account, account / CONFIG, args, env)
        case _:
            raise ValueError(USAGE)


def start(
    harness: str, account: Path, config: Path, args: Sequence[str], env: Mapping[str, str]
) -> Never:
    if not config.is_absolute():
        raise ValueError("--config: expected an absolute path")
    try:
        prefix = Path(sys.prefix)
        # One resolution of the runtime: a deploy may move its link before the next stage.
        runtime = prefix.resolve(strict=True)
        source = runtime / (Path(__file__).parents[1] / "launch.py").relative_to(prefix)
        command = (
            str(runtime / "bin/python"),
            "-I",
            "-B",
            str(source),
            PREPARE_MARKER,
            harness,
            str(account),
            str(config),
            *args,
        )
        os.execve(command[0], command, env)  # noqa: S606
    except (OSError, ValueError) as error:
        held = StartHeld("unavailable", f"cannot start the installed Slime Mold runtime: {error}")
        stop_held(default_hold_log(env, account), harness, held)


def admit(
    harness: str, account: Path, config: Path, env: Mapping[str, str], *, check: bool
) -> Launch:
    if not account.is_absolute():
        raise ValueError("expected an absolute account home")
    log = default_hold_log(env, account)
    try:
        python = runtime_python(Path(sys.prefix), Path(__file__), isolated=bool(sys.flags.isolated))
        try:
            file = read_launcher_file(config, account)
        except (OSError, ValueError) as error:
            raise StartHeld("unavailable", f"cannot use the launcher file: {error}") from None
        log = file.hold_log or log
        if check:
            check_start(python, account)
    except StartHeld as held:
        stop_held(log, harness, held)
    return Launch(python, account, config, file, harness)


def prepare(launch: Launch, args: Sequence[str], env: Mapping[str, str]) -> Never:
    process = process_environment(launch, env)
    require_programs(launch.harness, process["PATH"])
    paths = StagePaths(
        launch.account,
        harness_home(launch, env),
        *(Path(process.get(key) or launch.account / path) for key, path in XDG_DEFAULTS.items()),
    )
    if not all(path.is_absolute() for path in paths):
        raise ValueError("expected absolute XDG directories")
    sandbox_attempt = env.get(spore_sandbox.ATTEMPT)
    spore_sandbox.check_launch(
        launch.file,
        paths.state_home,
        args,
        sandbox_attempt,
        harness=launch.harness,
        caller=sandbox_caller(launch, process, env),
    )
    if launch.harness == "antigravity":
        role, origin = "antigravity", antigravity_origin(launch, paths, args, env)
        # The harness runs with another HOME, which moves the XDG defaults.
        process |= dict(zip(XDG_DEFAULTS, map(str, paths[2:]), strict=True))
    else:
        role, origin = harness_plan(launch, args, env).role, None
    handoff = Handoff(
        launch.config, launch.file.digest, args_digest(args), process, origin, sandbox_attempt
    )
    prefix, stage_env = injection(launch, {**process, **passed(launch, env)}, env, role)
    command = (
        *prefix,
        *injected_command(
            launch.python,
            Path(__file__).parents[1] / "launch.py",
            launch.harness,
            paths=paths,
            env=env,
            handoff=handoff.encode(),
            args=args,
        ),
    )
    os.execve(command[0], command, stage_env)  # noqa: S606


def finish(harness: str, params: Sequence[str], env: Mapping[str, str]) -> Never:
    python = Path(sys.prefix) / "bin/python"
    stage = parse_injected(python, harness, params)
    args, handoff = stage.args, Handoff.decode(stage.handoff)
    launch = admit(harness, stage.account_home, handoff.config, handoff.process, check=False)
    if handoff.digest != launch.file.digest:
        raise ValueError("the launcher file changed during injection")
    if handoff.args != args_digest(args):
        raise ValueError("the injector changed the launch arguments")
    state = Path(
        handoff.process.get("XDG_STATE_HOME") or launch.account / XDG_DEFAULTS["XDG_STATE_HOME"]
    )
    confined = spore_sandbox.prefix(
        launch.file,
        state,
        args,
        handoff.sandbox_attempt,
        harness=launch.harness,
        caller=sandbox_caller(launch, handoff.process, env),
    )
    names = launch.profile.secrets
    if handoff.origin is not None:
        child = confined.visible(child_environment(launch, stage, handoff, env, "antigravity"))
        antigravity = confined.antigravity
        if (
            antigravity is not None
            and antigravity.use_gateway
            and not child.get(nono_sandbox.ANTIGRAVITY_GATEWAY_KEY, "").strip()
        ):
            raise ValueError(
                f"the Antigravity spore needs {nono_sandbox.ANTIGRAVITY_GATEWAY_KEY} "
                f"when {nono_sandbox.ANTIGRAVITY_GATEWAY_URL} is set"
            )
        sandbox_exec = (
            partial(
                spore_sandbox.exec_program,
                clock_directory(state),
                handoff.sandbox_attempt,
                "antigravity",
                secret_names=names,
            )
            if handoff.sandbox_attempt is not None
            else None
        )
        exec_antigravity(
            handoff.origin,
            args,
            env={**child, HOOK_PYTHON: str(launch.python)},
            sandbox=confined.prefix,
            sandbox_exec=sandbox_exec,
            sandbox_app_home=antigravity.home if antigravity is not None else None,
            sandbox_checkout=antigravity.checkout if antigravity is not None else None,
        )
    codex = confined.codex
    plan = harness_plan(
        launch,
        args,
        handoff.process,
        codex=codex,
        sandboxed=handoff.sandbox_attempt is not None,
    )
    if (
        codex is None
        and plan.role in ("codex", "codex-server", "codex-ui")
        and launch.profile.trusted_clone_roots
    ):
        ensure_codex_trusted_clone_roots(launch.profile.home, launch.profile.trusted_clone_roots)
    child = confined.visible(
        {
            **child_environment(launch, stage, handoff, env, plan.role),
            **plan.identity_env,
            **join_hints(plan),
            **run_log(plan, clock_directory(state)),
        }
    )
    if codex is not None:
        if codex.key and plan.role == "codex-server" and not child.get(codex.key, "").strip():
            raise ValueError(f"the Codex spore needs the configured provider secret {codex.key}")
        sandbox_env = nono_sandbox.settings(launch.file).env
        child.update(nono_sandbox.codex_ca_default({**child, **sandbox_env}, platform=sys.platform))
        child.update(CODEX_HOME=str(codex.home), CODEX_SQLITE_HOME=str(codex.home))
    child.pop(CODEX_PERMANENT, None)
    if (
        plan.role == "codex-server"
        and plan.identity_env
        and plan.dispatch_handle is None
        and handoff.sandbox_attempt is None
        and plan.prompt_file.parent.parent.name != "spores"
        and not plan.prompt_file.stem.startswith("spore-")
    ):
        child[CODEX_PERMANENT] = "1"
    command = (*confined.prefix, *plan.argv)
    if handoff.sandbox_attempt is not None:
        spore_sandbox.exec_program(
            clock_directory(state),
            handoff.sandbox_attempt,
            plan.role,
            command,
            child,
            secret_names=names,
        )
    os.execvpe(command[0], command, child)  # noqa: S606


def sandbox_caller(launch: Launch, process: Mapping[str, str], env: Mapping[str, str]) -> Caller:
    return Caller(
        launcher_file=launch.config,
        account=launch.account,
        env={**process, **passed(launch, env)},
    )


def child_environment(
    launch: Launch, stage: InjectedStage, handoff: Handoff, env: Mapping[str, str], role: str
) -> dict[str, str]:
    homes = {
        HOME_VARIABLES[name]: str(profile.home)
        for name, profile in launch.file.harnesses.items()
        if name != "antigravity" and (name != "opencode" or launch.harness == "opencode")
    }
    defaults = (
        {"AGENT_HARNESS": "antigravity", "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
        if launch.harness == "antigravity"
        else {}
    )
    return {
        **defaults,
        **handoff.process,
        **passed(launch, env),
        **homes,
        **verified_store(launch, env),
        **launch.file.env,
        **launch.profile.env,
        **stage.terminal_env,
        **secrets(launch, role, env),
    }


def process_environment(launch: Launch, env: Mapping[str, str]) -> dict[str, str]:
    return {
        **{key: env[key] for key in CALLER_VARIABLES if key in env},
        "HOME": str(launch.account),
        "PATH": launch.file.search_path(env.get("PATH", os.defpath)),
    }


def require_programs(harness: str, search: str) -> None:
    missing = [name for name in PROGRAMS[harness] if shutil.which(name, path=search) is None]
    if missing:
        raise ValueError(f"not on the PATH of the launch: {', '.join(missing)}")


def passed(launch: Launch, env: Mapping[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in env.items()
        if key in launch.file.passed or key.startswith("LC_")
    }


def harness_home(launch: Launch, env: Mapping[str, str]) -> Path:
    home = launch.profile.home
    if not home.is_dir():
        raise ValueError(f"{launch.harness}.home must name an existing directory")
    variable = HOME_VARIABLES[launch.harness]
    if (named := env.get(variable)) and Path(named).resolve() != home.resolve():
        raise ValueError(f"{variable} names another home than the launcher file")
    return home


def harness_plan(
    launch: Launch,
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    codex: spore_sandbox.CodexConfinement | None = None,
    sandboxed: bool = False,
) -> LaunchPlan:
    runtime_dir = env.get("BELLHOP_RUNTIME_DIR")
    return plan_launch(
        launch.python,
        launch.harness,
        args,
        runtime_dir=Path(runtime_dir) if runtime_dir else None,
        codex_sandbox=(codex.home, codex.checkout) if codex is not None else None,
        sandboxed=sandboxed,
    )


def antigravity_origin(
    launch: Launch, paths: StagePaths, args: Sequence[str], env: Mapping[str, str]
) -> str:
    profile = launch.file.antigravity
    if profile is None:
        raise ValueError("the launcher file has no [antigravity] table")
    permanent = not invocation(args).dispatched
    handoff = origin_handoff(
        launch.python,
        args,
        account_home=paths.account_home,
        app_home=paths.app_home,
        state_home=paths.state_home,
        fleet_root=profile.fleet_root,
        hooklinesinker=profile.hooklinesinker,
        origin_env=env,
        permanent_settings=profile.permanent_settings if permanent else None,
    )
    require_antigravity_profile(paths.app_home, profile, permanent=permanent)
    return handoff


def secrets(launch: Launch, role: str, env: Mapping[str, str]) -> dict[str, str]:
    if role == "codex-ui":
        return {}
    required, optional = launch.profile.required_secrets, launch.profile.optional_secrets
    if missing := [name for name in required if not env.get(name)]:
        raise ValueError(f"missing required secrets: {', '.join(missing)}")
    return {name: env[name] for name in (*required, *optional) if env.get(name)}


def injection(
    launch: Launch, base: Mapping[str, str], env: Mapping[str, str], role: str
) -> tuple[tuple[str, ...], dict[str, str]]:
    injector = launch.file.injector
    if injector is None:
        return (), {**base, **secrets(launch, role, env)}
    store = store_environment(launch, injector, env)
    if role == "codex-ui":
        return (), {**base, **store}
    return injector.command, {**base, **injector.env, **store}


def verified_store(launch: Launch, env: Mapping[str, str]) -> dict[str, str]:
    if (injector := launch.file.injector) is None:
        return {}
    store = store_environment(launch, injector, {})
    if any(env.get(name) != value for name, value in store.items()):
        raise ValueError(f"{injector.store_variable} does not name the configured store")
    return store


def store_environment(
    launch: Launch, injector: Injector, caller: Mapping[str, str]
) -> dict[str, str]:
    return _store_environment(injector, launch.account, caller)


def join_hints(plan: LaunchPlan) -> dict[str, str]:
    if plan.dispatch_handle is None:
        return {}
    if plan.role == "codex-server":
        return {CODEX_SPORE_STARTUP: "1"}
    return {SPORE_HANDLE: plan.dispatch_handle, SPORE_SESSION: str(plan.native_session_id)}


def run_log(plan: LaunchPlan, clock: Path) -> dict[str, str]:
    if plan.role == "opencode":
        agent, launch_id = plan.prompt_file.stem, uuid4().hex
    else:
        agent, launch_id = (plan.identity_env.get(name, "") for name in (AGENT, LAUNCH))
    path = log_path(clock, agent, launch_id)
    return {RUN_LOG: str(path)} if log_key(path.name) is not None else {}


def default_hold_log(env: Mapping[str, str], account: Path) -> Path:
    state = Path(env.get("XDG_STATE_HOME") or "")
    return (state if state.is_absolute() else account / XDG_DEFAULTS["XDG_STATE_HOME"]) / HOLD_LOG


def stop_held(log: Path, harness: str, held: StartHeld) -> Never:
    line = {
        "at": int(time.time()),
        "harness": harness,
        "decision": held.decision,
        "reason": held.reason,
    }
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(line) + "\n")
    except OSError as error:
        print(f"slimemold launch: could not record the hold: {error}", file=sys.stderr)
    print(f"slimemold launch {harness}: {held}", file=sys.stderr)
    sys.exit(held.exit_code)


if __name__ == "__main__":
    try:
        main(sys.argv[1:], os.environ, service_home())
    except (ValueError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"slimemold launch: {error}")
