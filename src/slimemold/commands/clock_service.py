import argparse
import contextlib
import json
import math
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

from slimemold.commands import clock_exec
from slimemold.commands import common as _common
from slimemold.config import clock_install, service_policy
from slimemold.config import clock_service as clock_service_cfg
from slimemold.config.clock_service import ClockServiceConfig, ExtraTimedJob, JobSecrets
from slimemold.config.launcher_file import Injector, store_environment
from slimemold.fleet_cycle import cycle_request_start
from slimemold.providers import models
from slimemold.runtime import events, process_group
from slimemold.runtime.log_rotate import RotatingLog
from slimemold.scheduler import supervisor
from slimemold.scheduler.supervisor import (
    SUPERVISOR_LOG,
    AlwaysOnLaneSpec,
    ConfigCheckResult,
    StepSpec,
    SupervisorSpec,
    SupervisorTiming,
    TimedLaneSpec,
)
from slimemold.scheduler.supervisor_state import (
    SCHEMA_VERSION,
    load_state,
    probe_lock,
    record_startup_error,
    state_to_dict,
)


@dataclass(frozen=True)
class _RuntimeCommands:
    python: Path
    monitored_entrypoint: Path | None
    pinned_cmd: tuple[str, ...]
    waiting_serve_cmd: tuple[str, ...]


@dataclass
class _ActiveConfigDigest:
    value: str


@dataclass(frozen=True)
class _StepBuildContext:
    config: ClockServiceConfig
    config_path: Path
    home: Path
    as_clock: bool
    base_env: Mapping[str, str]
    caller_env: Mapping[str, str]
    python: Path
    active_digest: _ActiveConfigDigest


def add_clock(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser("clock", help="run, configure, or inspect the clock supervisor")
    actions = parser.add_subparsers(dest="clock_command", required=True)

    run = actions.add_parser("run", help="run the multi-lane clock supervisor")
    run.add_argument(
        "--as-clock",
        action="store_true",
        help="enforce protected clock-service.toml, fixed service locations, and conflict checks",
    )
    run.add_argument("--config", type=Path, help="path to clock-service.toml")
    run.add_argument("--state-dir", type=Path, help="clock state directory (interactive only)")
    run.add_argument("--label", help="LaunchAgent label for conflict detection")
    run.add_argument(
        "--entrypoint",
        type=Path,
        help="executable monitored for version changes (interactive only)",
    )
    run.add_argument("--pause-marker", type=Path, help="pause marker path (interactive only)")
    run.add_argument(
        "--no-conflict-check",
        action="store_true",
        help="skip launchd conflict check (interactive only)",
    )

    plist = actions.add_parser("plist", help="render or write a launchd LaunchAgent plist")
    plist.add_argument("--label", required=True, help="LaunchAgent label")
    plist.add_argument(
        "--config",
        type=Path,
        help=f"absolute clock-service.toml (default: {clock_service_cfg.SERVICE_CONFIG})",
    )
    plist.add_argument("--program", type=Path, help="absolute slimemold executable path")
    plist.add_argument(
        "--home",
        type=Path,
        help="target service account home directory for default or ~/ log_dir",
    )
    plist.add_argument("--out", type=Path, help="write plist atomically to this path (mode 0644)")

    status = actions.add_parser("status", help="report live supervisor status as JSON")
    status.add_argument("--state-dir", type=Path, help="clock state directory")
    status.add_argument("--json", action="store_true", help="print one JSON document (always on)")


def _find_slimemold_entrypoint(*, matching: Path | None = None) -> Path | None:
    argv0 = Path(sys.argv[0]).absolute()
    if (
        argv0.name == "slimemold"
        and process_group.executable_identity(argv0) is not None
        and (matching is None or argv0.resolve(strict=True) == matching)
    ):
        return argv0
    sibling = Path(sys.prefix).absolute() / "bin/slimemold"
    if process_group.executable_identity(sibling) is not None and (
        matching is None or sibling.resolve(strict=True) == matching
    ):
        return sibling
    return None


def _resolve_runtime_commands(
    explicit_entrypoint: Path | None, *, as_clock: bool
) -> _RuntimeCommands:
    python = clock_exec.runtime_python()
    if as_clock:
        if explicit_entrypoint is not None:
            raise ValueError("--entrypoint cannot be used with --as-clock")
        installed = clock_exec.installed_slimemold()
        found = _find_slimemold_entrypoint(matching=installed)
        if found is None:
            raise ValueError("cannot locate installed slimemold binary for --as-clock")
        return _RuntimeCommands(
            python=python,
            monitored_entrypoint=found,
            pinned_cmd=(str(installed),),
            waiting_serve_cmd=(str(found),),
        )
    if explicit_entrypoint is not None:
        monitored = explicit_entrypoint.absolute()
        if process_group.executable_identity(monitored) is None:
            raise ValueError(f"entrypoint is not an executable file: {monitored}")
        pinned = monitored.resolve(strict=True)
        return _RuntimeCommands(
            python=python,
            monitored_entrypoint=monitored,
            pinned_cmd=(str(pinned),),
            waiting_serve_cmd=(str(monitored),),
        )
    found = _find_slimemold_entrypoint()
    if found is not None:
        pinned = found.resolve(strict=True)
        return _RuntimeCommands(
            python=python,
            monitored_entrypoint=found,
            pinned_cmd=(str(pinned),),
            waiting_serve_cmd=(str(found),),
        )
    fallback = (str(python), "-I", "-B", "-m", "slimemold")
    return _RuntimeCommands(
        python=python,
        monitored_entrypoint=None,
        pinned_cmd=fallback,
        waiting_serve_cmd=fallback,
    )


@dataclass(frozen=True)
class _StepDraft:
    name: str
    target_argv: tuple[str, ...]
    timeout_secs: float
    log_name: str
    secrets: JobSecrets
    when_exists: Path | None = None
    nice: int = 0
    low_priority_io: bool = False
    preserve_on_drain: bool = True
    extra_env: Mapping[str, str] = MappingProxyType({})
    capture_output: bool = True


def _has_secrets(secrets: JobSecrets) -> bool:
    return bool(secrets.required or secrets.optional)


def _make_secret_builder(
    ctx: _StepBuildContext,
    injector: Injector,
    draft: _StepDraft,
) -> Callable[[StepSpec, int | None, int | None], tuple[tuple[str, ...], Mapping[str, str]]]:
    target_args_digest = clock_exec.args_digest(draft.target_argv)

    def build(
        _step: StepSpec, log_fd: int | None, status_fd: int | None
    ) -> tuple[tuple[str, ...], Mapping[str, str]]:
        finish_request = clock_exec.ExecRequest(
            target_argv=draft.target_argv,
            nice=draft.nice,
            low_priority_io=draft.low_priority_io,
            config_path=ctx.config_path,
            digest=ctx.active_digest.value,
            args_digest=target_args_digest,
            job_name=draft.name,
            as_clock=ctx.as_clock,
            base_env=None if ctx.as_clock else ctx.base_env,
            prepare=False,
            log_fd=log_fd,
            status_fd=status_fd,
        )
        trampoline = clock_exec.trampoline_argv(ctx.python, finish_request)
        store_env = store_environment(injector, ctx.home, ctx.caller_env)
        argv = (*injector.command, *trampoline)
        env = {**ctx.base_env, **injector.env, **store_env}
        return argv, env

    return build


def _build_step(ctx: _StepBuildContext, draft: _StepDraft) -> StepSpec:
    needs_secrets = _has_secrets(draft.secrets)
    needs_priority = draft.nice > 0 or draft.low_priority_io
    argv = draft.target_argv
    builder: (
        Callable[[StepSpec, int | None, int | None], tuple[tuple[str, ...], Mapping[str, str]]]
        | None
    ) = None
    if needs_secrets:
        if ctx.config.injector is None:
            raise ValueError("required_secrets and optional_secrets require an [injector] table")
        builder = _make_secret_builder(ctx, ctx.config.injector, draft)
    elif needs_priority:
        request = clock_exec.ExecRequest(
            target_argv=draft.target_argv,
            nice=draft.nice,
            low_priority_io=draft.low_priority_io,
        )
        argv = clock_exec.trampoline_argv(ctx.python, request)
    step_env = {**ctx.base_env, **draft.extra_env} if not needs_secrets else ctx.base_env
    return StepSpec(
        name=draft.name,
        argv=argv,
        env=step_env,
        timeout_secs=draft.timeout_secs,
        log_name=draft.log_name,
        capture_output=draft.capture_output,
        when_exists=draft.when_exists,
        preserve_on_drain=draft.preserve_on_drain,
        use_injector_fds=needs_secrets,
        secret_env_builder=builder,
    )


def _extra_lane(ctx: _StepBuildContext, extra: ExtraTimedJob) -> TimedLaneSpec:
    step = _build_step(
        ctx,
        _StepDraft(
            name=extra.name,
            target_argv=extra.argv,
            timeout_secs=float(extra.timeout_secs),
            log_name=extra.log_file or SUPERVISOR_LOG,
            secrets=extra.secrets,
            when_exists=extra.when_exists,
            nice=extra.nice,
            low_priority_io=extra.low_priority_io,
            extra_env=extra.env,
            capture_output=extra.log_file is not None,
        ),
    )
    return TimedLaneSpec(
        name=extra.name,
        interval_secs=float(extra.interval_secs),
        steps=(step,),
        primary_step=extra.name,
        skip_while_paused=ctx.as_clock,
    )


CYCLE_START_LANE = "cycle-start"
CYCLE_START_POLL_SECS = 5.0
CYCLE_START_TIMEOUT_SECS = 60.0
_BUILTIN_LANE_NAMES = frozenset(
    {"tick", "nudge", "poll", "resources", "waiting", clock_service_cfg.MODELS_JOB}
)


def _cycle_start_name(extra_jobs: tuple[ExtraTimedJob, ...]) -> str:
    taken = _BUILTIN_LANE_NAMES | {extra.name for extra in extra_jobs}
    if CYCLE_START_LANE not in taken:
        return CYCLE_START_LANE
    return next(
        candidate
        for index in range(2, len(taken) + 2)
        if (candidate := f"{CYCLE_START_LANE}-{index}") not in taken
    )


def _cycle_start_due_in(state_dir: Path, paused_check: Callable[[], bool]) -> float:
    if not cycle_request_start.pending(state_dir) or paused_check():
        return CYCLE_START_POLL_SECS
    try:
        note = cycle_request_start.load(state_dir / cycle_request_start.NAME)
    except (OSError, ValueError):
        return 0.0
    if note is None or note.asked_at is None:
        return CYCLE_START_POLL_SECS
    now = time.time()
    now_sec = math.floor(now)
    elapsed = now_sec - note.asked_at
    if elapsed < 0 or elapsed >= CYCLE_START_POLL_SECS:
        return 0.0
    return max(0.0, CYCLE_START_POLL_SECS - (elapsed + (now - now_sec)))


def _cycle_start_lane(
    ctx: _StepBuildContext,
    runtime: _RuntimeCommands,
    state_dir: Path,
) -> TimedLaneSpec:
    name = _cycle_start_name(ctx.config.extra_jobs)
    step = _build_step(
        ctx,
        _StepDraft(
            name=name,
            target_argv=(str(runtime.python), "-I", "-B", "-m", "slimemold.commands.cycle"),
            timeout_secs=CYCLE_START_TIMEOUT_SECS,
            log_name="tick.log",
            secrets=JobSecrets(),
            preserve_on_drain=True,
        ),
    )

    def _paused() -> bool:
        return service_policy.installed_start_decision().decision != "allowed"

    return TimedLaneSpec(
        name=name,
        interval_secs=CYCLE_START_POLL_SECS,
        steps=(step,),
        primary_step=name,
        skip_while_paused=True,
        due_in=lambda: _cycle_start_due_in(state_dir, _paused),
    )


def _models_lane(
    ctx: _StepBuildContext, runtime: _RuntimeCommands, state_dir: Path
) -> TimedLaneSpec | None:
    job = ctx.config.models
    if job is None or models.API_KEY_ENV not in (*job.secrets.required, *job.secrets.optional):
        return None
    name = clock_service_cfg.MODELS_JOB
    state_flags = () if ctx.as_clock else ("--state-dir", str(state_dir))
    step = _build_step(
        ctx,
        _StepDraft(
            name=name,
            target_argv=(*runtime.pinned_cmd, "models", "refresh", "--scheduled", *state_flags),
            timeout_secs=float(job.timeout_secs),
            log_name="models.log",
            secrets=job.secrets,
        ),
    )
    retry_secs = min(job.interval_secs, models.RETRY_SECS)

    def _due_in() -> float:
        return models.refresh_due_in(
            state_dir, now=time.time(), interval_secs=job.interval_secs, retry_secs=retry_secs
        )

    return TimedLaneSpec(
        name=name,
        interval_secs=float(retry_secs),
        steps=(step,),
        primary_step=name,
        skip_while_paused=ctx.as_clock,
        due_in=_due_in,
    )


def _waiting_lane(
    ctx: _StepBuildContext,
    runtime: _RuntimeCommands,
    state_dir: Path,
) -> AlwaysOnLaneSpec:
    flags = ("--as-clock",) if ctx.as_clock else ("--state-dir", str(state_dir))
    collect_target = (*runtime.pinned_cmd, "waiting", "collect", *flags)
    waiting_secrets = ctx.config.job_secrets["waiting"]
    if _has_secrets(waiting_secrets):
        prepare_request = clock_exec.ExecRequest(
            target_argv=collect_target,
            config_path=ctx.config_path,
            digest=None,
            args_digest=clock_exec.args_digest(collect_target),
            job_name="waiting",
            as_clock=ctx.as_clock,
            base_env=None if ctx.as_clock else ctx.base_env,
            prepare=True,
        )
        collector_cmd = clock_exec.trampoline_argv(ctx.python, prepare_request)
    else:
        collector_cmd = collect_target
    serve_argv = (
        *runtime.waiting_serve_cmd,
        "waiting",
        "serve",
        "--exit-with-parent",
        *flags,
        "--",
        *collector_cmd,
    )
    secret_env_builder: (
        Callable[[StepSpec, int | None, int | None], tuple[tuple[str, ...], Mapping[str, str]]]
        | None
    ) = None
    if _has_secrets(waiting_secrets) and ctx.config.injector is not None:
        injector = ctx.config.injector

        def _check_waiting_store(
            _step: StepSpec, _log_fd: int | None, _status_fd: int | None
        ) -> tuple[tuple[str, ...], Mapping[str, str]]:
            store_environment(injector, ctx.home, ctx.caller_env)
            return serve_argv, ctx.base_env

        secret_env_builder = _check_waiting_store
    step = StepSpec(
        name="waiting",
        argv=serve_argv,
        env=ctx.base_env,
        timeout_secs=0.0,
        log_name="waiting.log",
        preserve_on_drain=False,
        secret_env_builder=secret_env_builder,
    )
    return AlwaysOnLaneSpec(name="waiting", step=step)


def _build_lanes(
    ctx: _StepBuildContext,
    runtime: _RuntimeCommands,
    config_home: Path,
    state_dir: Path,
) -> tuple[tuple[TimedLaneSpec, ...], tuple[AlwaysOnLaneSpec, ...]]:
    clock_flags = ("--as-clock",) if ctx.as_clock else ("--state-dir", str(state_dir))
    state_flags = () if ctx.as_clock else ("--state-dir", str(state_dir))

    tick_step = _build_step(
        ctx,
        _StepDraft(
            name="tick",
            target_argv=(*runtime.pinned_cmd, "tick", *clock_flags, "--apply"),
            timeout_secs=float(ctx.config.tick_timeout_secs),
            log_name="tick.log",
            secrets=ctx.config.job_secrets["tick"],
            preserve_on_drain=True,
        ),
    )
    nudge_step = _build_step(
        ctx,
        _StepDraft(
            name="nudge",
            target_argv=(*runtime.pinned_cmd, "nudge", *clock_flags, "--apply"),
            timeout_secs=float(ctx.config.nudge_timeout_secs),
            log_name="tick.log",
            secrets=ctx.config.job_secrets["nudge"],
            preserve_on_drain=True,
        ),
    )
    tick_lane = TimedLaneSpec(
        name="tick",
        interval_secs=float(ctx.config.tick_interval_secs),
        steps=(tick_step, nudge_step),
        primary_step="tick",
        trigger_on_pause_change=True,
    )

    poll_step = _build_step(
        ctx,
        _StepDraft(
            name="poll",
            target_argv=(*runtime.pinned_cmd, "poll", *clock_flags, "--apply"),
            timeout_secs=float(ctx.config.poll_timeout_secs),
            log_name="tick.log",
            secrets=ctx.config.job_secrets["poll"],
            when_exists=config_home / "slimemold/poll.toml",
        ),
    )
    poll_lane = TimedLaneSpec(
        name="poll",
        interval_secs=float(ctx.config.poll_interval_secs),
        steps=(poll_step,),
        primary_step="poll",
        wait_for_lane="tick",
        wait_for_lane_limit_secs=float(ctx.config.poll_wait_for_tick_secs),
    )

    resources_step = _build_step(
        ctx,
        _StepDraft(
            name="resources",
            target_argv=(*runtime.pinned_cmd, "resources", "sample", *state_flags),
            timeout_secs=float(ctx.config.resources_timeout_secs),
            log_name="resources.log",
            secrets=ctx.config.job_secrets["resources"],
            nice=ctx.config.resources_nice,
            low_priority_io=ctx.config.resources_low_priority_io,
        ),
    )
    resources_lane = TimedLaneSpec(
        name="resources",
        interval_secs=float(ctx.config.resources_interval_secs),
        steps=(resources_step,),
        primary_step="resources",
    )

    models_lane = _models_lane(ctx, runtime, state_dir)
    cycle_start_lane = _cycle_start_lane(ctx, runtime, state_dir) if ctx.as_clock else None
    timed_lanes: tuple[TimedLaneSpec, ...] = (
        tick_lane,
        poll_lane,
        resources_lane,
        *((cycle_start_lane,) if cycle_start_lane is not None else ()),
        *((models_lane,) if models_lane is not None else ()),
        *(_extra_lane(ctx, extra) for extra in ctx.config.extra_jobs),
    )
    always_on_lanes: tuple[AlwaysOnLaneSpec, ...] = (
        (_waiting_lane(ctx, runtime, state_dir),) if ctx.config.waiting_enabled else ()
    )
    return timed_lanes, always_on_lanes


def _resolve_locations(args: argparse.Namespace, env: Mapping[str, str]) -> tuple[Path, Path, Path]:
    if args.as_clock:
        home = service_policy.service_home()
        config_home = home / ".config"
        state_dir = (home / ".local/state/slimemold/clock").absolute()
        return home, config_home, state_dir
    home = service_policy.account_home(env)
    xdg_config = env.get("XDG_CONFIG_HOME")
    xdg_state = env.get("XDG_STATE_HOME")
    config_home = (
        Path(xdg_config) if xdg_config and Path(xdg_config).is_absolute() else home / ".config"
    )
    state_home = (
        Path(xdg_state) if xdg_state and Path(xdg_state).is_absolute() else home / ".local/state"
    )
    state_dir = (args.state_dir or state_home / "slimemold/clock").absolute()
    return home, config_home, state_dir


def _same_config_path(expected: Path, actual: Path) -> bool:
    try:
        return os.path.samefile(expected, actual)
    except OSError:
        return expected.resolve() == actual.resolve()


def _build_conflict_checks(
    args: argparse.Namespace,
    home: Path,
    config_path: Path,
    replaces: tuple[str, ...],
) -> tuple[Callable[[], str | None] | None, Callable[[], str | None] | None]:
    if args.no_conflict_check:
        return None, None
    own_label: str | None = None
    uid = os.getuid()
    if args.label is not None:
        own_label = clock_service_cfg.validate_label(args.label)
        if args.as_clock:
            installed = clock_install.discover_label(own_label, home, uid)
            if installed is None or not installed.supervised:
                raise ValueError(
                    f"clock LaunchAgent {own_label} is not an installed supervised service"
                )
            if installed.service_config is not None and not _same_config_path(
                installed.service_config, config_path
            ):
                raise ValueError(
                    f"clock LaunchAgent {own_label} configures {installed.service_config}, "
                    f"not {config_path}"
                )
    elif args.as_clock:
        installed = clock_install.discover(home, uid)
        own_label = installed.label if installed is not None else None

    def _startup_check() -> str | None:
        try:
            conflicts = clock_service_cfg.conflicting_launchd_labels(
                os.getuid(),
                own_label=own_label,
                replaces=replaces,
            )
        except ValueError as exc:
            return str(exc)
        if conflicts:
            return f"conflicting LaunchAgents are loaded: {', '.join(conflicts)}"
        return None

    def _runtime_check() -> str | None:
        conflicts = clock_service_cfg.conflicting_launchd_labels(
            os.getuid(),
            own_label=own_label,
            replaces=replaces,
            timeout_secs=2.0,
        )
        if conflicts:
            return f"conflicting LaunchAgents are loaded: {', '.join(conflicts)}"
        return None

    return _startup_check, _runtime_check


def _resolve_pause_marker(args: argparse.Namespace) -> Path | None:
    if args.as_clock:
        return service_policy.installed_policy().pause_marker
    return args.pause_marker.absolute() if args.pause_marker is not None else None


_PLIST_RELOAD_FIELDS = ("log_dir", "drain_limit_secs", "session_type")


def _make_config_check(
    config_path: Path,
    home: Path,
    initial: ClockServiceConfig,
    active_digest: _ActiveConfigDigest,
    *,
    as_clock: bool,
) -> Callable[[], ConfigCheckResult]:
    initial_runtime = replace(
        initial, digest="", log_dir=Path("/"), drain_limit_secs=0, session_type=""
    )

    def _check() -> ConfigCheckResult:
        try:
            loaded = clock_service_cfg.read_clock_service_config(
                config_path,
                home,
                require_protected=as_clock,
            )
        except (OSError, ValueError) as exc:
            return ConfigCheckResult(status="error", detail=str(exc))
        if loaded.digest == initial.digest:
            active_digest.value = loaded.digest
            return ConfigCheckResult(status="unchanged")
        plist_fields = tuple(
            field
            for field in _PLIST_RELOAD_FIELDS
            if getattr(initial, field) != getattr(loaded, field)
        )
        loaded_runtime = replace(
            loaded, digest="", log_dir=Path("/"), drain_limit_secs=0, session_type=""
        )
        if loaded_runtime != initial_runtime:
            detail = (
                "plist settings also changed; regenerate plist with slimemold clock plist and reload LaunchAgent"
                if plist_fields
                else None
            )
            return ConfigCheckResult(status="reload", detail=detail, plist_fields=plist_fields)
        active_digest.value = loaded.digest
        if plist_fields:
            return ConfigCheckResult(
                status="plist_only",
                detail="only plist settings changed; regenerate plist with slimemold clock plist and reload LaunchAgent",
                plist_fields=plist_fields,
            )
        return ConfigCheckResult(status="unchanged")

    return _check


def _report_startup_error(state_dir: Path, log_dir: Path, message: str) -> int:
    now = int(time.time())
    print(f"slimemold clock run: {message}", file=sys.stderr)
    with contextlib.suppress(OSError, ValueError):
        RotatingLog(log_dir / SUPERVISOR_LOG).write_line(
            events.render({"event": "supervisor-start-error", "error": message}, now)
        )
    with contextlib.suppress(OSError, ValueError):
        record_startup_error(state_dir, message, now)
    return 1


def run_clock_run(args: argparse.Namespace) -> int:
    env = os.environ
    home, config_home, state_dir = _resolve_locations(args, env)
    log_dir = home / clock_service_cfg.DEFAULT_LOG_DIR
    try:
        if args.as_clock:
            if args.state_dir is not None:
                raise ValueError("--state-dir cannot be used with --as-clock")
            if args.pause_marker is not None:
                raise ValueError("--pause-marker cannot be used with --as-clock")
            if args.no_conflict_check:
                raise ValueError("--no-conflict-check cannot be used with --as-clock")
            if args.entrypoint is not None:
                raise ValueError("--entrypoint cannot be used with --as-clock")
            if args.config is not None and not args.config.is_absolute():
                raise ValueError("--config must be an absolute path with --as-clock")
        config_path = (
            args.config
            if args.config is not None
            else clock_service_cfg.default_config_path(home, as_clock=args.as_clock)
        ).absolute()
        config = clock_service_cfg.read_clock_service_config(
            config_path,
            home,
            require_protected=args.as_clock,
        )
        log_dir = config.log_dir
        runtime = _resolve_runtime_commands(args.entrypoint, as_clock=args.as_clock)
        conflict_check, runtime_conflict_check = _build_conflict_checks(
            args, home, config_path, config.replaces
        )
        pause_marker = _resolve_pause_marker(args)
        base_env = clock_exec.clean_base_env(
            config,
            home,
            as_clock=args.as_clock,
            caller_env=env,
        )
        active_digest = _ActiveConfigDigest(config.digest)
        ctx = _StepBuildContext(
            config=config,
            config_path=config_path,
            home=home,
            as_clock=args.as_clock,
            base_env=base_env,
            caller_env=env,
            python=runtime.python,
            active_digest=active_digest,
        )
        timed_lanes, always_on_lanes = _build_lanes(ctx, runtime, config_home, state_dir)
        spec = SupervisorSpec(
            state_dir=state_dir,
            log_dir=config.log_dir,
            entrypoint=runtime.monitored_entrypoint,
            timed_lanes=timed_lanes,
            always_on_lanes=always_on_lanes,
            pause_marker=pause_marker,
            config_path=config_path,
            config_check=_make_config_check(
                config_path, home, config, active_digest, as_clock=args.as_clock
            ),
            timing=SupervisorTiming(drain_limit_secs=float(config.drain_limit_secs)),
            conflict_check=conflict_check,
            runtime_conflict_check=runtime_conflict_check,
            paused_check=(
                (lambda: service_policy.installed_start_decision().decision != "allowed")
                if args.as_clock
                else None
            ),
        )
    except (OSError, ValueError) as exc:
        return _report_startup_error(state_dir, log_dir, str(exc))
    try:
        return supervisor.run_supervisor(spec)
    except (OSError, ValueError) as exc:
        return _report_startup_error(state_dir, log_dir, str(exc))


def _default_plist_program() -> Path:
    found = _find_slimemold_entrypoint()
    if found is None:
        raise ValueError("cannot locate installed slimemold executable; pass --program")
    return found


def run_clock_plist(args: argparse.Namespace) -> int:
    try:
        if args.home is not None and not args.home.is_absolute():
            raise ValueError("--home: expected an absolute path")
        home = args.home if args.home is not None else service_policy.account_home(os.environ)
        config_path: Path = (
            args.config if args.config is not None else clock_service_cfg.SERVICE_CONFIG
        )
        if not config_path.is_absolute():
            raise ValueError("--config: expected an absolute path")
        program = args.program if args.program is not None else _default_plist_program()
        config = clock_service_cfg.read_clock_service_config(
            config_path,
            home,
            require_protected=False,
        )
        if args.home is None and os.getuid() == 0 and config.log_dir.is_relative_to(home):
            raise ValueError(
                "--home is required when running as root and log_dir uses the default or ~/ path"
            )
        data = clock_service_cfg.render_plist(
            config,
            label=args.label,
            program=program,
            config_path=config_path,
        )
        for warning in clock_service_cfg.writable_command_warnings(
            config, home=home, program=program
        ):
            print(f"slimemold clock plist: warning: {warning}", file=sys.stderr)
        if args.out is None:
            sys.stdout.write(data.decode("utf-8"))
            return 0
        out_parent = args.out.parent.resolve(strict=False)
        scanned_dirs = (
            (home / "Library/LaunchAgents").resolve(strict=False),
            clock_install.SYSTEM_AGENTS.resolve(strict=False),
        )
        if out_parent in scanned_dirs:
            target_resolved = args.out.resolve(strict=False)
            others = [
                str(entry)
                for directory in scanned_dirs
                for entry in clock_install.candidates(directory)
                if entry.resolve(strict=False) != target_resolved
            ]
            if others:
                raise ValueError(
                    f"LaunchAgents already contains another clock LaunchAgent "
                    f"({', '.join(others)}); prepare the replacement plist outside LaunchAgents"
                )
        clock_service_cfg.write_plist(args.out, data)
        if os.getuid() != 0:
            info = args.out.stat()
            if info.st_uid == os.getuid() and os.access(args.out, os.W_OK):
                print(
                    f"slimemold clock plist: wrote {args.out}; --as-clock requires the plist "
                    f"and {config_path} to be owned by root or the installation owner",
                    file=sys.stderr,
                )
        return 0
    except (OSError, ValueError) as exc:
        print(f"slimemold clock plist: {exc}", file=sys.stderr)
        return 1


def run_clock_status(args: argparse.Namespace) -> int:
    state_dir = _common.clock_state_dir(args.state_dir)
    try:
        running, lock_pid = probe_lock(state_dir)
        state = load_state(state_dir)
    except (OSError, ValueError) as exc:
        print(f"slimemold clock status: {exc}", file=sys.stderr)
        return 1
    if state is None:
        doc: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "running": running,
            "pid": lock_pid if running else None,
            "started_at": None,
            "updated_at": None,
            "active": [],
            "held_lanes": [],
            "jobs": {},
            "startup_error": None,
            "config_error": None,
            "conflict_error": None,
        }
    else:
        serialized = state_to_dict(state)
        doc = {
            "schema_version": state.schema_version,
            "running": running,
            "pid": lock_pid if running and lock_pid is not None else state.pid,
            "started_at": state.started_at,
            "updated_at": state.updated_at,
            "active": serialized["active"],
            "held_lanes": serialized["held_lanes"],
            "jobs": serialized["jobs"],
            "startup_error": serialized.get("startup_error"),
            "config_error": serialized.get("config_error"),
            "conflict_error": serialized.get("conflict_error"),
        }
    print(json.dumps(doc))
    return 0


def run_clock_cli(args: argparse.Namespace) -> int:
    handlers: dict[str, Callable[[argparse.Namespace], int]] = {
        "run": run_clock_run,
        "plist": run_clock_plist,
        "status": run_clock_status,
    }
    return handlers[args.clock_command](args)


__all__ = [
    "add_clock",
    "run_clock_cli",
    "run_clock_plist",
    "run_clock_run",
    "run_clock_status",
]
