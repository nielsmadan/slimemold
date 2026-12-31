from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from threading import Thread

from slimemold.adapters.claude.claude_spawn import export_relay
from slimemold.adapters.codex.codex_exit import server_gone, teardown_complete
from slimemold.commands import common as _common
from slimemold.config import clock_install, clock_service, recipient_list, service_policy
from slimemold.config.launcher_file import read_launcher_file
from slimemold.config.sync import (
    Settings as SyncSettings,
)
from slimemold.config.sync import (
    check_managed_bellhop_config,
    launch_operands,
    launch_prefix,
    load_settings,
    managed_agents,
    prompt_path,
    rendered_wake_agents,
    slimemold_program,
)
from slimemold.fleet_cycle import restart_record
from slimemold.providers import (
    pace,
    pace_config,
    pace_notices,
    provider_record,
    provider_started,
)
from slimemold.runtime import start_record
from slimemold.runtime.bindings import configured_runtime_path
from slimemold.runtime.events import Sink, stamp
from slimemold.runtime.layout import Agent, load_agents
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import processes
from slimemold.runtime.start_record import (
    StartBusyError,
    StartRecord,
    StartSource,
    format_utc,
    is_active,
    needs_settlement,
    requests_dir,
    starts_dir,
)
from slimemold.runtime.store import NAME as STORE_NAME
from slimemold.runtime.store import STORE_ERRORS, record_observation
from slimemold.scheduler.clock_io import ManagedStarter, Snapshot, child_environment, snapshot
from slimemold.scheduler.journal import Journal
from slimemold.scheduler.tick import unfinished_restart
from slimemold.sessions import attach_start
from slimemold.sessions.permanent_start import (
    ACTIVE_POLL_RETRY_SECONDS,
    CLEANUP_AND_REPLY_RESERVE_SECONDS,
    DEFAULT_CALL_BUDGET_SECONDS,
    DROP_CALLER_VARS,
    MIN_OPEN_SECONDS,
    SANDBOX_ENV_MARKERS,
    WAKE_REPLY_RESERVE_SECONDS,
    BellhopReply,
    Budget,
    Deps,
    OwnedHandle,
    PolicyDecision,
    PolicyHold,
    PolicyInput,
    StartReply,
    StartTarget,
    StopResult,
    TransientOpenError,
    WakeRequest,
    build_spawn_env,
    capped_retry,
    default_sandbox_check,
    effective_deadline,
    finish_attempt,
    fulfill_requested,
    is_complete_table,
    parse_wake_request,
    safe_message,
    settle_existing,
    socket_name,
    start_permanent,
)
from slimemold.sessions.private_terminal import (
    CHILD_EXIT_SECONDS,
    PrivateTerminalSpawner,
    TerminalCleanupError,
    binary,
    socket_id,
    stop_bootstrap,
    tmux_client,
)
from slimemold.spores import origin_terminal

SOURCES: tuple[StartSource, ...] = (
    "wake",
    "clock",
    "attach",
    "restart",
    "cycle",
    "provider-return",
    "manual",
)
_CLOCK_SOURCES = frozenset({"clock", "provider-return", "restart", "cycle"})
_PACED_SOURCES = frozenset({"clock"})
MAX_SANDBOX_FULFILL_PER_TICK = 4
# Shared ceiling across settling and fulfilling so a slow start cannot stall the rest of the tick.
MAX_MANAGED_START_TICK_SECONDS = 30.0
_HEALTH_EVENT_REASONS = frozenset(
    {"terminal_stop_unverified", "binding_unclear", "record_unreadable"}
)
_HELD_REQUEST_REASONS = frozenset(
    {
        "paused",
        "policy_unavailable",
        "provider_out",
        "provider_back_pending_sync",
        "provider_record_unreadable",
        "usage_limit",
        "restart_pending",
        "restart_window",
        "clock_due",
        "config_out_of_sync",
        "start_in_progress",
        "lock_busy",
        "binding_unclear",
        "timeout",
    }
)


def refuse_managed_schedule(bellhop_config: Path) -> ManagedStarter:
    def refuse(  # noqa: PLR0913
        agent: str,
        *,
        source: str,
        cause: str,
        for_slot: str | None = None,
        cycle_id: str | None = None,
        within: float | None = None,
    ) -> tuple[str, str | None, str | None, int | None] | None:
        del source, cause, for_slot, cycle_id, within
        if agent in rendered_wake_agents(bellhop_config):
            return ("failed", "config_required", "managed start: run tick with --config", None)
        return None

    return refuse


def add_start(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "start",
        help="start one configured permanent agent",
        description=(
            "Check start policy, serialize concurrent starts, announce to Bellhop, and open "
            "one permanent agent in a private tmux terminal. With --wake, speaks Bellhop's "
            "public v1 wake_command JSON protocol on stdin/stdout."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("agent", help="configured agent name")
    parser.add_argument("--config", type=Path, help="sync config.toml path")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--wake", action="store_true", help="Bellhop wake_command protocol mode")
    mode.add_argument("--wait", action="store_true", help="wait until session binds or fails")
    parser.add_argument("--cause", metavar="TEXT", help="audit cause string (no private text)")
    parser.add_argument("--source", choices=SOURCES, default="manual", help="caller source")
    parser.add_argument("--for-slot", metavar="KEY", help="scheduled slot fulfilled by this start")
    parser.add_argument("--cycle-id", metavar="ID", help="fleet shutdown cycle ID")
    parser.add_argument("--json", action="store_true", help="print one JSON reply")
    parser.add_argument("--finish", metavar="ATTEMPT_ID", help=argparse.SUPPRESS)
    parser.add_argument("--pane-pid", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--server-pid", type=int, help=argparse.SUPPRESS)


def _emit(reply: StartReply, *, wake: bool, as_json: bool, request_id: str | None = None) -> int:
    now = int(time.time())
    if (
        reply.outcome == "started"
        and reply.session_id is None
        and (reply.deadline is None or reply.deadline <= now)
    ):
        reply = StartReply(
            "deferred",
            retry_at=capped_retry(None, now, ACTIVE_POLL_RETRY_SECONDS),
            reason="start_in_progress",
            message="start deadline passed before reply",
            attempt_id=reply.attempt_id,
        )
    if wake or as_json:
        print(
            json.dumps(
                reply.to_json(request_id=request_id, wake=wake, now=now),
                separators=(",", ":"),
            ),
            flush=True,
        )
    elif reply.outcome == "started":
        extra = f" {reply.session_id}" if reply.session_id is not None else ""
        print(f"started {reply.attempt_id}{extra}")
    elif reply.outcome == "already_running":
        print(f"already_running {reply.session_id}")
    elif reply.outcome == "deferred":
        print(f"deferred ({reply.reason}): {reply.message}")
    else:
        print(f"failed ({reply.reason}): {reply.message}", file=sys.stderr)
    return reply.exit_code(wake=wake)


def _parse_bellhop_output(command: str, returncode: int, stdout: str) -> BellhopReply:
    try:
        payload = json.loads(stdout)
    except ValueError:
        return BellhopReply(
            False,
            {},
            "bellhop_unavailable",
            f"bellhop {command} returned invalid JSON",
            unreachable=True,
        )
    if type(payload) is not dict:
        return BellhopReply(
            False,
            {},
            "bellhop_unavailable",
            "bellhop returned a non-object JSON payload",
            unreachable=True,
        )
    if returncode == 0 and payload.get("status") == "ok":
        return BellhopReply(True, payload)
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        msg = str(error.get("message") or code or "bellhop error")
        return BellhopReply(False, payload, code if isinstance(code, str) else "bellhop_error", msg)
    return BellhopReply(
        False,
        payload,
        "bellhop_unavailable",
        f"bellhop {command} exited {returncode}",
        unreachable=True,
    )


def _run_bellhop(env: Mapping[str, str], args: tuple[str, ...], timeout: float) -> BellhopReply:
    if timeout <= 0:
        return BellhopReply(False, {}, "timeout", "call deadline expired", unreachable=True)
    try:
        done = subprocess.run(
            ["bellhop", *args, "--json"],
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return BellhopReply(False, {}, "missing_tool", "bellhop is not on PATH", unreachable=True)
    except subprocess.TimeoutExpired:
        return BellhopReply(False, {}, "timeout", f"bellhop {args[0]} timed out", unreachable=True)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return BellhopReply(False, {}, "bellhop_unavailable", str(exc), unreachable=True)
    return _parse_bellhop_output(args[0], done.returncode, done.stdout)


class _CliBellhop:
    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env

    def _fetch(self, command: str, deadline: float) -> BellhopReply | str:
        left = deadline - time.monotonic()
        if left <= 0:
            return "call deadline expired"
        reply = _run_bellhop(self._env, (command,), left)
        return reply if reply.ok else (reply.error_message or f"could not list Bellhop {command}")

    def view(self, agent: str, timeout: float) -> Snapshot | str:
        deadline = time.monotonic() + timeout
        agents = self._fetch("agents", deadline)
        if isinstance(agents, str):
            return agents
        sessions = self._fetch("sessions", deadline)
        if isinstance(sessions, str):
            return sessions
        if deadline - time.monotonic() <= 0:
            return "call deadline expired"
        try:
            return snapshot(
                agent,
                dict(agents.payload),
                dict(sessions.payload),
                lambda sid: server_gone(self._env, agent, sid, deadline=deadline),
            )
        except (ValueError, KeyError, RuntimeError) as exc:
            return str(exc) or type(exc).__name__

    def announce(
        self,
        agent: str,
        attempt_id: str,
        deadline: int,
        session_id: str | None,
        timeout: float,
    ) -> BellhopReply:
        args: list[str] = [
            "start",
            "announce",
            agent,
            "--attempt",
            attempt_id,
            "--deadline",
            format_utc(deadline),
        ]
        if session_id is not None:
            args.extend(("--session", session_id))
        return _run_bellhop(self._env, tuple(args), timeout)

    def status(self, agent: str, attempt_id: str, timeout: float) -> BellhopReply:
        return _run_bellhop(self._env, ("start", "status", agent, "--attempt", attempt_id), timeout)

    def complete(
        self, agent: str, attempt_id: str, session_id: str, timeout: float
    ) -> BellhopReply:
        return _run_bellhop(
            self._env,
            ("start", "complete", agent, "--attempt", attempt_id, "--session", session_id),
            timeout,
        )

    def fail(self, agent: str, attempt_id: str, reason: str, timeout: float) -> BellhopReply:
        return _run_bellhop(
            self._env,
            ("start", "fail", agent, "--attempt", attempt_id, "--reason", reason),
            timeout,
        )


def _hls_sessions(env: Mapping[str, str], timeout: float) -> Mapping[str, object]:
    if timeout <= 0:
        raise TimeoutError("call deadline expired before hooklinesinker check")
    done = subprocess.run(
        ["hooklinesinker", "sessions", "--json"],
        env=dict(env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"hooklinesinker exited {done.returncode}")
    data = json.loads(done.stdout)
    if type(data) is not dict:
        raise ValueError("hooklinesinker returned invalid JSON")
    return data


def _tick_interval(home: Path) -> int:
    uid = os.getuid()
    try:
        installed = clock_install.discover(home, uid)
        if installed is not None and installed.supervised and installed.service_config is not None:
            cfg = clock_service.read_clock_service_config(
                installed.service_config, home, uid=uid, require_protected=True
            )
            return cfg.tick_interval_secs
    except (OSError, ValueError):
        pass
    return clock_service.DEFAULT_TICK_INTERVAL_SECS


def _resolve_paths(
    config_arg: Path | None,
) -> tuple[Path, _common.ClockPaths, bool]:
    service_home = service_policy.service_home()
    default_cfg = (service_home / ".config/slimemold/config.toml").resolve()
    if config_arg is None or config_arg.resolve() == default_cfg:
        paths = _common.service_clock_paths()
        cfg = paths.config_home / "slimemold/config.toml"
        return cfg, replace(paths, state_dir=service_policy.start_state_dir(cfg, paths.env)), True
    cfg = config_arg.absolute()
    cfg_dir = cfg.parent
    cfg_home = cfg_dir.parent
    base = {k: v for k, v in child_environment(os.environ).items() if k not in DROP_CALLER_VARS}
    base["XDG_CONFIG_HOME"] = str(cfg_home)
    home = service_policy.account_home(os.environ)
    paths = _common.ClockPaths(home, cfg_home, service_policy.start_state_dir(cfg, base), base)
    return cfg, paths, False


_HARNESSES = frozenset({"claude", "codex", "pi", "antigravity"})
_SYNC_COMMAND_LENGTH = 8
_SYNC_PREFIX_LENGTH = 5


@dataclass(frozen=True)
class _EntryLaunch:
    harness: str
    model: str
    effort: str
    prompt_path: Path
    cwd: Path
    launch_prefix: tuple[str, ...]


def _defer_sync(agent_name: str, message: str, *, reason: str = "config_out_of_sync") -> StartReply:
    return StartReply(
        "deferred",
        retry_at=capped_retry(None, int(time.time()), 60),
        reason=reason,
        message=f"{agent_name}: {message}; run slimemold sync",
    )


def _parse_entry_launch(
    entry: dict[str, object],
    settings: SyncSettings,
    agent_name: str,
    account_home: Path,
) -> _EntryLaunch | StartReply:
    harness = entry.get("harness")
    command = entry["command"]
    if not isinstance(harness, str) or harness not in _HARNESSES:
        return _defer_sync(agent_name, f"invalid harness in {settings.bellhop_config}")
    if not (
        isinstance(command, list)
        and len(command) == _SYNC_COMMAND_LENGTH
        and all(isinstance(x, str) for x in command)
        and command[1:3] == ["launch", "--config"]
        and command[4] == harness
    ):
        return _defer_sync(
            agent_name, f"command in {settings.bellhop_config} was not written by sync"
        )
    try:
        model, effort, prompt = launch_operands(command)
    except ValueError as exc:
        return _defer_sync(agent_name, f"unrecognized command in {settings.bellhop_config} ({exc})")
    raw_cwd = entry.get("cwd")
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return _defer_sync(agent_name, f"missing cwd in {settings.bellhop_config}")
    cwd = service_policy.expand_account_home(raw_cwd, account_home)
    if not cwd.is_absolute():
        return _defer_sync(agent_name, f"cwd in {settings.bellhop_config} is not absolute")
    return _EntryLaunch(
        harness, model, effort, Path(prompt), cwd, tuple(command[:_SYNC_PREFIX_LENGTH])
    )


def _read_bellhop_entry(
    settings: SyncSettings,
    config_path: Path,
    agent_name: str,
    account_home: Path,
    *,
    require_wake_entry: bool,
) -> _EntryLaunch | StartReply:
    try:
        if settings.bellhop_config.is_symlink():
            raise ValueError("bellhop_config is a symlink")
        raw = settings.bellhop_config.read_bytes().decode("utf-8")
        entries = managed_agents(raw)
    except (OSError, ValueError) as exc:
        return _defer_sync(agent_name, f"cannot read {settings.bellhop_config} ({exc})")
    entry = entries.get(agent_name)
    if not isinstance(entry, dict):
        return _defer_sync(agent_name, f"entry missing from {settings.bellhop_config}")
    if require_wake_entry:
        wake_cmd = entry.get("wake_command")
        if not (
            isinstance(wake_cmd, list) and wake_cmd and all(isinstance(x, str) for x in wake_cmd)
        ):
            return _defer_sync(agent_name, f"no wake_command in {settings.bellhop_config}")
    if "command" not in entry:
        now = int(time.time())
        hold = _provider_hold(config_path.parent, agent_name, now)
        if hold is not None:
            return StartReply(
                "deferred",
                retry_at=capped_retry(hold.retry_at, now),
                reason=hold.reason,
                message=hold.message,
            )
        return _defer_sync(
            agent_name,
            f"no command in {settings.bellhop_config} (waiting for provider)",
            reason="provider_out",
        )
    return _parse_entry_launch(entry, settings, agent_name, account_home)


def _load_target(  # noqa: PLR0913
    agent_name: str,
    config_path: Path,
    paths: _common.ClockPaths,
    *,
    is_service: bool,
    wake: bool = False,
    require_wake_entry: bool = False,
    for_new_start: bool = True,
    harness_override: str | None = None,
) -> tuple[StartTarget, SyncSettings, Agent, Path] | StartReply:
    settings = load_settings(config_path, account_home=paths.home)
    check_managed_bellhop_config(
        config_path,
        settings.bellhop_config,
        config_home=paths.config_home,
        is_service=is_service,
    )
    agents = load_agents(settings.agents_dir)
    agent = next((item for item in agents if item.name == agent_name), None)
    if agent is None:
        raise LookupError(f"unknown agent: {agent_name}")
    if not for_new_start or harness_override is not None:
        harness = harness_override or agent.harness
        model = agent.model
        effort = agent.effort
        prompt = prompt_path(settings, agent)
        cwd = (
            service_policy.expand_account_home(agent.cwd, paths.home)
            if agent.cwd
            else settings.default_cwd
        )
        prefix = tuple(launch_prefix(settings, harness))
    else:
        resolved = _read_bellhop_entry(
            settings,
            config_path,
            agent_name,
            paths.home,
            require_wake_entry=wake or require_wake_entry,
        )
        if isinstance(resolved, StartReply):
            return resolved
        harness = resolved.harness
        model = resolved.model
        effort = resolved.effort
        prompt = resolved.prompt_path
        cwd = resolved.cwd
        prefix = resolved.launch_prefix
    if harness not in _HARNESSES:
        raise ValueError(f"unsupported harness: {harness}")
    harness_home = settings.homes.get(harness)
    if harness_home is None:
        raise ValueError(f"missing homes.{harness}")
    passed_vars: tuple[str, ...] = ()
    extra_path: list[str] = []
    if settings.launcher_file is not None:
        launcher = read_launcher_file(settings.launcher_file, paths.home)
        passed_vars = launcher.passed
        extra_path.extend(str(p) for p in launcher.path_first)
    if settings.wrapper_dir is not None:
        extra_path.append(str(settings.wrapper_dir))
    base_path = paths.env.get("PATH", os.defpath)
    merged_path = os.pathsep.join(dict.fromkeys([*extra_path, *base_path.split(os.pathsep)]))
    runtime_dir = configured_runtime_path(settings.bellhop_config, paths.env)
    passed_map = {key: os.environ[key] for key in passed_vars if key in os.environ}
    spawn_env = build_spawn_env(
        paths.env,
        harness,  # type: ignore[arg-type]
        harness_home,
        runtime_dir,
        path=merged_path,
    )
    target = StartTarget(
        agent=agent.name,
        harness=harness,  # type: ignore[arg-type]
        model=model,
        effort=effort,
        cwd=cwd,
        prompt_path=prompt,
        launch_prefix=prefix,
        runtime_dir=runtime_dir,
        state_dir=paths.state_dir,
        env=spawn_env,
        tick_interval_secs=_tick_interval(paths.home),
        passed_env=passed_map or None,
        export_claude_relay=lambda role, env, timeout: export_relay(role, env, timeout=timeout),
    )
    return target, settings, agent, config_path


def _pacing_hold(config_dir: Path, state_dir: Path, agent: str, now: int) -> PolicyHold | None:
    try:
        pacing = pace_config.load_settings(config_dir / pace_config.CONFIG)
        if pacing is None or pacing.notices is None:
            return None
        if agent not in pacing.notices.skip_at_stop or agent in pacing.notices.exempt:
            return None
        history = provider_started.load(config_dir).get(agent, ())
        provider = history[-1][1] if history and history[-1][0] <= now else None
        if provider is None:
            return None
        standing = pace.standings(state_dir, pacing, now).get(provider)
        if standing is None or standing.level != "stop" or not pace_notices.current(standing, now):
            return None
        retry_at = (
            int(standing.resets_at) if standing.resets_at and standing.resets_at > now else None
        )
        return PolicyHold("usage_limit", f"{provider} subscription is at stop", retry_at=retry_at)
    except (OSError, ValueError, RecursionError):
        return None


def _provider_hold(
    config_dir: Path, agent: str, now: int, *, wake: bool = False
) -> PolicyHold | None:
    try:
        record = provider_record.load(config_dir)
    except ValueError as exc:
        return PolicyHold("provider_record_unreadable", str(exc), permanent=not wake)
    providers = record.waiting.get(agent)
    if providers is None:
        return None
    active = record.active(now)
    if any(name not in active for name in providers):
        return PolicyHold(
            "provider_back_pending_sync",
            "provider is back and waits for sync before starting",
        )
    until = min(active[name].until for name in providers)
    return PolicyHold("provider_out", provider_record.waits(providers, active), retry_at=until)


def _clock_recipient_hold(
    config_path: Path,
    settings: SyncSettings,
    agent: str,
    source: StartSource,
    *,
    require_recipient: bool = False,
) -> PolicyHold | None:
    if not require_recipient and source not in _CLOCK_SOURCES:
        return None
    try:
        policy = service_policy.installed_policy()
        allowed = recipient_list.permitted(config_path, settings, policy)
    except (OSError, ValueError) as exc:
        return PolicyHold("policy_unavailable", str(exc))
    if agent not in allowed:
        return PolicyHold(
            "not_allowed_recipient",
            f"{agent} is not in clock_recipients",
            permanent=True,
        )
    return None


@dataclass(frozen=True)
class _PolicyScope:
    config_path: Path
    paths: _common.ClockPaths
    settings: SyncSettings
    wake: bool = False


def _view_hold(scope: _PolicyScope, query: PolicyInput) -> PolicyHold | None:
    if query.view is None:
        return None
    journal = Journal(scope.paths.state_dir)
    if query.source not in ("clock", "restart") and scope.settings.schedule_file is not None:
        try:
            jobs = _common.scheduled(scope.settings.schedule_file)
            if due := attach_start.clock_due(
                query.target.agent, jobs, journal, query.now, datetime.fromtimestamp
            ):
                return PolicyHold("clock_due", due)
        except (OSError, ValueError):
            return PolicyHold("policy_unavailable", "schedule could not be read")
    if query.for_slot is None:
        if query.budget.remaining() <= 0:
            return PolicyHold("policy_unavailable", "call deadline expired")
        if unfinished_restart(
            journal,
            _Teardown(scope.paths.env, query.budget.monotonic_deadline),
            query.target.agent,
            query.view,
        ):
            return PolicyHold("restart_window", "previous restart teardown not confirmed")
    return None


def _check_policy(scope: _PolicyScope, query: PolicyInput) -> PolicyDecision:
    decision = service_policy.installed_start_decision()
    if decision.decision == "paused":
        return PolicyHold("paused", decision.reason)
    if decision.decision != "allowed":
        return PolicyHold("policy_unavailable", decision.reason)
    agent = query.target.agent
    checks = (
        _clock_recipient_hold(
            scope.config_path,
            scope.settings,
            agent,
            query.source,
            require_recipient=query.require_recipient,
        ),
        _provider_hold(scope.config_path.parent, agent, query.now, wake=scope.wake),
        _pacing_hold(scope.config_path.parent, scope.paths.state_dir, agent, query.now)
        if query.source in _PACED_SOURCES
        else None,
        PolicyHold("restart_pending", "an interrupted restart is not finished")
        if query.source != "restart"
        and restart_record.under_way(scope.paths.state_dir, agent, query.now)
        else None,
        _view_hold(scope, query),
    )
    return next((hold for hold in checks if hold is not None), None)


class _Teardown:
    def __init__(self, env: Mapping[str, str], deadline: float) -> None:
        self._env = env
        self._deadline = deadline

    def gone(self, generation: object) -> bool:
        return teardown_complete(self._env, generation, deadline=self._deadline)  # type: ignore[arg-type]


def _open_terminal(  # noqa: PLR0913, PLR0917
    target: StartTarget,
    record: StartRecord,
    argv: tuple[str, ...],
    sock: Path,
    timeout: float,
    on_server: Callable[[Generation], None],
) -> OwnedHandle:
    del record
    deadline = time.monotonic() + timeout
    if target.harness == "codex":
        spawner = PrivateTerminalSpawner(
            target.state_dir,
            target.cwd,
            target.env,
            "codex",
            executable="bellhop",
            passed=target.passed_env,
            probe_timeout=deadline - time.monotonic(),
        )
        full_argv = (binary("bellhop", target.env), *argv[1:])
    else:
        spawner = PrivateTerminalSpawner(
            target.state_dir,
            target.cwd,
            target.env,
            target.harness,
            managed=target.launch_prefix,
            passed=target.passed_env,
            probe_timeout=deadline - time.monotonic(),
        )
        full_argv = argv
    server_gens: list[Generation] = []

    def handle_server(server_pid: int, _source: tuple[int, int]) -> None:
        try:
            gen = origin_terminal.identity(server_pid).generation()
        except (OSError, ValueError) as exc:
            raise TransientOpenError(
                "process_table_unavailable", str(exc) or type(exc).__name__, stopped=True
            ) from exc
        server_gens.append(gen)
        on_server(gen)

    cleanup_deadline = deadline + CLEANUP_AND_REPLY_RESERVE_SECONDS - WAKE_REPLY_RESERVE_SECONDS
    try:
        owned = spawner.open_terminal(
            full_argv,
            sock,
            target.agent,
            deadline,
            on_server=handle_server,
            cleanup_deadline=cleanup_deadline,
        )
    except TerminalCleanupError as exc:
        raise TransientOpenError(
            "terminal_stop_unverified", str(exc) or type(exc).__name__, stopped=False
        ) from exc
    if not server_gens:
        raise OSError("private tmux server generation was not recorded")
    server_gen = server_gens[0]

    def stop_owned() -> None:
        stop_bootstrap(owned.root)
        if socket_id(sock) == owned.source:
            sock.unlink(missing_ok=True)

    Thread(target=owned.root.wait, daemon=True).start()
    return OwnedHandle(owned.root.pid, server_gen.started_at, owned.pane_pid, sock, stop=stop_owned)


def _finisher_command(
    settings: SyncSettings,
    config_path: Path,
    target: StartTarget,
    record: StartRecord,
    handle: OwnedHandle,
) -> list[str]:
    program: list[str]
    try:
        resolved = slimemold_program(settings.program)
        program = [str(resolved)]
    except ValueError:
        program = [sys.executable, "-I", "-m", "slimemold"]
    return [
        *program,
        "start",
        target.agent,
        "--config",
        str(config_path),
        "--finish",
        record.attempt_id,
        "--pane-pid",
        str(handle.pane_pid),
        "--server-pid",
        str(handle.server_pid),
    ]


def _spawn_finisher(
    scope: _PolicyScope,
    target: StartTarget,
    record: StartRecord,
    handle: OwnedHandle,
    timeout: float,
) -> Generation | None:
    if timeout <= 0:
        raise TimeoutError("call deadline expired before launching start finisher")
    cmd = _finisher_command(scope.settings, scope.config_path, target, record, handle)
    child = subprocess.Popen(
        cmd,
        env=dict(target.env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    try:
        return origin_terminal.identity(child.pid).generation()
    except (OSError, ValueError):
        return None


def _processes_within(timeout: float) -> Mapping[int, object]:
    if timeout <= 0:
        raise TimeoutError("call deadline expired")
    return processes(timeout=timeout)


def _no_tmux_server(stderr: bytes, sock: Path) -> bool:
    text = stderr.strip()
    sock_bytes = os.fsencode(sock)
    return text.startswith(b"no server running on ") or text == (
        b"error connecting to " + sock_bytes + b" (No such file or directory)"
    )


def _query_socket_pid(target: StartTarget, sock: Path, deadline: float) -> int | StopResult:
    try:
        query = tmux_client(binary("tmux", target.env), target.cwd, target.env)(
            sock, ("display-message", "-p", "#{pid}"), deadline
        )
    except (OSError, TimeoutError, subprocess.SubprocessError):
        return "unverified"
    if query.returncode != 0:
        return "gone" if _no_tmux_server(query.stderr, sock) else "unverified"
    text = query.stdout.strip()
    if not text.isdigit():
        return "unverified"
    pid = int(text)
    return pid if pid > 0 else "unverified"


def _confirm_pid_stopped(pid: int, expected_gen: Generation, deadline: float) -> StopResult:
    stop_deadline = min(deadline, time.monotonic() + CHILD_EXIT_SECONDS)
    while time.monotonic() < stop_deadline:
        try:
            if origin_terminal.identity(pid).generation() != expected_gen:
                return "stopped"
        except ProcessLookupError:
            return "stopped"
        except (OSError, ValueError):
            return "unverified"
        time.sleep(0.05)
    return "unverified"


def _resolve_stop_target(
    target: StartTarget, record: StartRecord, sock: Path, source: tuple[int, int], deadline: float
) -> tuple[int, int] | StopResult:
    if record.tmux_server is None:
        return "unverified"
    left = deadline - time.monotonic()
    try:
        table = processes(timeout=left) if left > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        table = None
    if table is None or not is_complete_table(table) or socket_id(sock) != source:
        return "unverified"
    if not record.tmux_server.live(table):
        return "gone"
    found = _query_socket_pid(target, sock, deadline)
    if socket_id(sock) != source or not isinstance(found, int) or found != record.tmux_server.pid:
        return "unverified"
    return record.tmux_server.pid, record.tmux_server.started_at


def _missing_socket_status(record: StartRecord, sock: Path, deadline: float) -> StopResult:
    del sock
    if record.tmux_server is None:
        return "unverified"
    left = deadline - time.monotonic()
    if left <= 0:
        return "unverified"
    try:
        table = processes(timeout=left)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unverified"
    if not is_complete_table(table):
        return "unverified"
    return "gone" if not record.tmux_server.live(table) else "unverified"


def _send_sigterm(
    sock: Path, source: tuple[int, int], expected_gen: Generation, deadline: float
) -> StopResult:
    try:
        if (
            socket_id(sock) != source
            or origin_terminal.identity(expected_gen.pid).generation() != expected_gen
        ):
            return "unverified"
        os.kill(expected_gen.pid, signal.SIGTERM)
    except ProcessLookupError:
        return "stopped"
    except (OSError, ValueError):
        return "unverified"
    return _confirm_pid_stopped(expected_gen.pid, expected_gen, deadline)


def _stop_terminal(target: StartTarget, record: StartRecord, timeout: float) -> StopResult:
    if record.socket is None:
        return "gone" if record.tmux_server is None else "unverified"
    if record.tmux_server is None:
        return "unverified"
    sock = Path(record.socket)
    expected = target.runtime_dir.resolve() / socket_name(
        record.harness, record.agent, record.attempt_id
    )
    if sock.resolve(strict=False) != expected:
        return "unverified"
    deadline = time.monotonic() + timeout
    source = socket_id(sock)
    if source is None:
        return _missing_socket_status(record, sock, deadline)
    resolved = _resolve_stop_target(target, record, sock, source, deadline)
    if not isinstance(resolved, tuple):
        return resolved
    return _send_sigterm(sock, source, Generation(resolved[0], resolved[1]), deadline)


def _make_deps(  # noqa: PLR0913
    settings: SyncSettings,
    config_path: Path,
    paths: _common.ClockPaths,
    target: StartTarget,
    *,
    recheck_target: Callable[[], StartTarget | StartReply] | None = None,
    wake: bool = False,
    policy_paths: _common.ClockPaths | None = None,
) -> Deps:
    scope = _PolicyScope(config_path, policy_paths or paths, settings, wake=wake)
    return Deps(
        bellhop=_CliBellhop(target.env),
        hls_sessions=lambda timeout: _hls_sessions(target.env, timeout),
        processes=_processes_within,  # type: ignore[arg-type]
        policy=lambda req: _check_policy(scope, req),
        sandbox_check=lambda tgt, _timeout: default_sandbox_check(tgt.runtime_dir, os.environ),
        open_terminal=_open_terminal,
        spawn_finisher=lambda tgt, rec, handle, timeout: _spawn_finisher(
            scope, tgt, rec, handle, timeout
        ),
        stop_terminal=_stop_terminal,
        recheck_target=recheck_target,
    )


def _make_recheck(  # noqa: PLR0913
    agent: str,
    config_path: Path,
    paths: _common.ClockPaths,
    *,
    is_service: bool,
    wake: bool,
    require_wake_entry: bool = False,
) -> Callable[[], StartTarget | StartReply]:
    def recheck() -> StartTarget | StartReply:
        try:
            loaded = _load_target(
                agent,
                config_path,
                paths,
                is_service=is_service,
                wake=wake,
                require_wake_entry=require_wake_entry,
            )
        except (LookupError, OSError, ValueError, RecursionError) as exc:
            return _defer_sync(agent, f"entry changed ({exc})")
        return loaded if isinstance(loaded, StartReply) else loaded[0]

    return recheck


def _read_wake_request(agent: str) -> tuple[WakeRequest | None, str | None, StartReply | None]:
    request_id: str | None = None
    try:
        raw_line = sys.stdin.readline()
    except UnicodeDecodeError as exc:
        reply = StartReply(
            "failed", reason="invalid_request", message=safe_message(str(exc) or type(exc).__name__)
        )
        return None, None, reply
    except OSError as exc:
        reply = StartReply(
            "deferred",
            retry_at=capped_retry(None, int(time.time()), 15),
            reason="storage_unavailable",
            message=safe_message(str(exc) or type(exc).__name__),
        )
        return None, None, reply
    try:
        wake_request = parse_wake_request(raw_line, agent)
        return wake_request, wake_request.request_id, None
    except ValueError as exc:
        try:
            parsed = json.loads(raw_line)
            if isinstance(parsed, dict) and isinstance(parsed.get("request_id"), str):
                request_id = parsed["request_id"]
        except ValueError:
            pass
        reply = StartReply(
            "failed", reason="invalid_request", message=safe_message(str(exc) or type(exc).__name__)
        )
        return None, request_id, reply


SWITCH_OFF_BUDGET_SECONDS = 30.0


def _active_switch_off_blocker(  # noqa: PLR0913
    agent_name: str,
    record_file: Path,
    existing: StartRecord,
    config_path: Path,
    paths: _common.ClockPaths,
    *,
    is_service: bool,
) -> str | None:
    try:
        loaded = _load_target(
            agent_name, config_path, paths, is_service=is_service, harness_override=existing.harness
        )
        if isinstance(loaded, StartReply):
            return f"cannot load configuration to settle {agent_name} ({loaded.message})"
        target, settings, _agent, resolved = loaded
    except LookupError:
        return (
            f"agent {agent_name} disappeared while checking active start record {record_file}; "
            "run sync again"
        )
    except (OSError, ValueError, RecursionError) as exc:
        return (
            f"cannot load configuration to settle {agent_name} ({exc}); "
            "fix the configuration before switching managed_start off"
        )
    try:
        deps = _make_deps(settings, resolved, paths, target)
        budget = Budget(
            deps.clock() + SWITCH_OFF_BUDGET_SECONDS,
            deps.wall() + SWITCH_OFF_BUDGET_SECONDS,
            deps.clock,
            deps.wall,
        )
        updated, reply = settle_existing(target, existing, deps, budget, wake=False)
    except (OSError, ValueError, RecursionError) as exc:
        return f"could not settle {agent_name} ({exc}); check {record_file} and run sync again"
    if updated is not None and not is_active(updated):
        return None
    if reply is not None and reply.reason in (
        "terminal_stop_unverified",
        "binding_unclear",
        "bellhop_unavailable",
        "process_table_unavailable",
    ):
        detail = reply.message or reply.reason
        message = (
            f"could not settle {agent_name} ({reply.reason}: {detail}); "
            f"check {record_file} before switching managed_start off"
        )
    else:
        message = f"a start of {agent_name} is still running; run sync again in a few minutes"
    return message


def _queued_request_blocker(agent_name: str, paths: _common.ClockPaths) -> str | None:
    req_file = start_record.request_path(paths.state_dir, agent_name)
    try:
        req = start_record.load_request(paths.state_dir, agent_name)
    except (OSError, ValueError, RecursionError) as exc:
        return (
            f"start request {req_file} is unreadable ({exc}); inspect it before switching "
            "managed_start off"
        )
    if req is None:
        return None
    now = int(time.time())
    if now >= effective_deadline(req, _tick_interval(paths.home), now):
        try:
            start_record.remove_request(paths.state_dir, agent_name)
        except (OSError, ValueError) as exc:
            return (
                f"expired start request {req_file} could not be removed ({exc}); "
                "check permissions before switching managed_start off"
            )
        return None
    return (
        f"a queued sandboxed start request for {agent_name} is waiting for the clock "
        f"({req_file}); wait for it to finish or expire, then run sync again"
    )


def switch_off_blocker(
    agent_name: str, config_path: Path, lock_stack: ExitStack | None = None
) -> str | None:
    try:
        resolved_config, paths, is_service = _resolve_paths(config_path)
    except (OSError, ValueError, RecursionError) as exc:
        return (
            f"cannot resolve start record for {agent_name} ({exc}); "
            "fix the configuration before switching managed_start off"
        )
    record_file = start_record.record_path(paths.state_dir, agent_name)
    holder = ExitStack() if lock_stack is None else lock_stack
    try:
        holder.enter_context(start_record.start_lock(paths.state_dir, agent_name, wait=0.0))
    except StartBusyError:
        return f"a start of {agent_name} is still running; run sync again in a few minutes"
    except (OSError, ValueError) as exc:
        return (
            f"cannot lock start directory for {agent_name} ({exc}); "
            "check permissions before switching managed_start off"
        )
    try:
        try:
            existing = start_record.load(paths.state_dir, agent_name)
        except (OSError, ValueError, RecursionError) as exc:
            return (
                f"start record {record_file} is unreadable ({exc}); inspect it and move it aside "
                "only after confirming no agent session is running"
            )
        if existing is not None and is_active(existing):
            blocker = _active_switch_off_blocker(
                agent_name, record_file, existing, resolved_config, paths, is_service=is_service
            )
            if blocker is not None:
                return blocker
        return _queued_request_blocker(agent_name, paths)
    finally:
        if lock_stack is None:
            holder.close()


def _load_for_run(
    args: argparse.Namespace,
    config_path: Path,
    paths: _common.ClockPaths,
    *,
    is_service: bool,
) -> tuple[StartTarget, SyncSettings, Agent, Path] | StartReply:
    if args.finish is not None:
        try:
            existing_rec = start_record.load(paths.state_dir, args.agent)
        except (OSError, ValueError, RecursionError):
            existing_rec = None
        return _load_target(
            args.agent,
            config_path,
            paths,
            is_service=is_service,
            for_new_start=False,
            harness_override=existing_rec.harness if existing_rec is not None else None,
        )
    return _load_target(args.agent, config_path, paths, is_service=is_service, wake=args.wake)


PER_SETTLE_BUDGET_SECONDS = 10.0


def _exception_reply(exc: BaseException, *, agent: str, wake: bool) -> StartReply:
    message = safe_message(str(exc) or type(exc).__name__)
    now = int(time.time())
    if isinstance(exc, (FileNotFoundError, IsADirectoryError, NotADirectoryError, ValueError)) or (
        wake and isinstance(exc, RecursionError)
    ):
        return (
            StartReply(
                "deferred",
                retry_at=capped_retry(None, now, 60),
                reason="invalid_config",
                message=message,
            )
            if wake
            else StartReply("failed", reason="invalid_config", message=message)
        )
    if isinstance(exc, LookupError):
        return (
            _defer_sync(agent, message)
            if wake
            else StartReply("failed", reason="unknown_agent", message=message)
        )
    if isinstance(exc, (OSError, TimeoutError, subprocess.SubprocessError)):
        return StartReply(
            "deferred",
            retry_at=capped_retry(None, now, 15),
            reason="storage_unavailable",
            message=message,
        )
    return (
        StartReply(
            "deferred",
            retry_at=capped_retry(None, now, 60),
            reason="internal_error",
            message=message,
        )
        if wake
        else StartReply("failed", reason="internal_error", message=message)
    )


def _record_start_event(
    state_dir: Path, agent: str, reply: StartReply, *, include_internal: bool = False
) -> None:
    if reply.reason == "sandboxed_queued" or any(os.environ.get(m) for m in SANDBOX_ENV_MARKERS):
        return
    if reply.reason in _HEALTH_EVENT_REASONS or (
        include_internal and reply.reason == "internal_error"
    ):
        fields: dict[str, object] = {
            "status": reply.outcome,
            "reason": reply.reason,
            "message": reply.message,
        }
    elif reply.outcome in ("started", "already_running"):
        fields = {"status": reply.outcome}
    else:
        return
    store_path = state_dir / STORE_NAME
    if not store_path.parent.exists():
        return
    now = time.time()
    with suppress(*STORE_ERRORS, OSError, ValueError):
        record_observation(
            store_path,
            int(now),
            stamp(
                {
                    "event": "managed-start",
                    "agent": agent,
                    "path": str(start_record.record_path(state_dir, agent)),
                    **fields,
                },
                now,
            ),
        )


def run_managed_start(  # noqa: PLR0913
    agent_name: str,
    config_path: Path,
    paths: _common.ClockPaths,
    *,
    is_service: bool,
    source: StartSource,
    cause: str | None = None,
    for_slot: str | None = None,
    cycle_id: str | None = None,
    wait: bool = False,
    budget_seconds: float | None = None,
    require_wake_entry: bool = True,
) -> StartReply:
    if reason := _common.config_state_mismatch(config_path, paths.env, command="this command"):
        return StartReply("failed", reason="state_home_mismatch", message=reason)
    start_paths = replace(paths, state_dir=service_policy.start_state_dir(config_path, paths.env))
    try:
        loaded = _load_target(
            agent_name,
            config_path,
            start_paths,
            is_service=is_service,
            wake=False,
            require_wake_entry=require_wake_entry,
        )
        if isinstance(loaded, StartReply):
            return loaded
        target, settings, _agent, resolved_config = loaded
        recheck = _make_recheck(
            agent_name,
            resolved_config,
            start_paths,
            is_service=is_service,
            wake=False,
            require_wake_entry=require_wake_entry,
        )
        deps = _make_deps(
            settings,
            resolved_config,
            start_paths,
            target,
            recheck_target=recheck,
            policy_paths=paths,
        )
        span = DEFAULT_CALL_BUDGET_SECONDS if budget_seconds is None else budget_seconds
        reply = start_permanent(
            target,
            deps,
            source=source,
            cause=cause,
            for_slot=for_slot,
            cycle_id=cycle_id,
            wait=wait,
            budget_seconds=span,
        )
    except Exception as exc:  # noqa: BLE001
        reply = _exception_reply(exc, agent=agent_name, wake=False)
    _record_start_event(start_paths.state_dir, agent_name, reply)
    return reply


def make_managed_starter(
    paths: _common.ClockPaths, config_path: Path, *, is_service: bool
) -> ManagedStarter:
    bellhop_config = paths.config_home / "bellhop/config.toml"

    def starter(  # noqa: PLR0913
        agent: str,
        *,
        source: str,
        cause: str,
        for_slot: str | None = None,
        cycle_id: str | None = None,
        within: float | None = None,
    ) -> tuple[str, str | None, str | None, int | None] | None:
        if agent not in rendered_wake_agents(bellhop_config):
            return None
        src: StartSource = source if source in SOURCES else "manual"
        reply = run_managed_start(
            agent,
            config_path,
            paths,
            is_service=is_service,
            source=src,
            cause=cause,
            for_slot=for_slot,
            cycle_id=cycle_id,
            budget_seconds=within,
            require_wake_entry=True,
        )
        return reply.outcome, reply.reason, reply.message, reply.retry_at

    return starter


def _emit_start_event(sink: Sink, agent: str, state_dir: Path, **fields: object) -> None:
    sink.write(
        stamp(
            {
                "event": "managed-start",
                "agent": agent,
                "path": str(start_record.record_path(state_dir, agent)),
                **fields,
            },
            time.time(),
        )
    )


def _load_managed_records(
    state_dir: Path,
    managed_names: set[str] | frozenset[str],
    sink: Sink,
) -> list[StartRecord]:
    directory = starts_dir(state_dir)
    if directory.is_symlink() or not directory.is_dir():
        return []
    table: Mapping[int, object] | None = None
    try:
        table = processes()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sink.write(
            stamp(
                {
                    "event": "managed-start",
                    "status": "deferred",
                    "reason": "process_table_unavailable",
                    "message": safe_message(str(exc)),
                },
                time.time(),
            )
        )
        return []
    now = time.time()
    to_settle: list[StartRecord] = []
    for entry in sorted(directory.glob("*.json")):
        name = entry.stem
        if name not in managed_names:
            continue
        try:
            record = start_record.load(state_dir, name)
        except (OSError, ValueError, RecursionError) as exc:
            _emit_start_event(
                sink,
                name,
                state_dir,
                status="error",
                reason="record_unreadable",
                message=safe_message(str(exc)),
            )
            continue
        if record is not None and is_active(record) and needs_settlement(record, table, now):
            to_settle.append(record)
    to_settle.sort(key=lambda r: (r.updated_at, r.deadline, r.agent))
    return to_settle


def _remove_request_or_emit(  # noqa: PLR0913
    state_dir: Path,
    name: str,
    entry: Path,
    sink: Sink,
    *,
    status: str,
    reason: str,
    message: str | None = None,
) -> None:
    try:
        start_record.remove_request(state_dir, name)
    except (OSError, ValueError) as exc:
        sink.write(
            stamp(
                {
                    "event": "managed-start",
                    "agent": name,
                    "path": str(entry),
                    "status": "error",
                    "reason": reason,
                    "message": safe_message(f"could not remove request: {exc}"),
                },
                time.time(),
            )
        )
        return
    body: dict[str, object] = {
        "event": "managed-start",
        "agent": name,
        "path": str(entry),
        "status": status,
        "reason": reason,
    }
    if message is not None:
        body["message"] = message
    sink.write(stamp(body, time.time()))


def _collect_and_expire_requests(
    state_dir: Path,
    managed_names: set[str] | frozenset[str],
    tick_interval: int,
    sink: Sink,
) -> list[StartRecord]:
    root = starts_dir(state_dir)
    folder = requests_dir(state_dir)
    if root.is_symlink() or folder.is_symlink() or not folder.is_dir():
        return []
    now = int(time.time())
    ready: list[StartRecord] = []
    for entry in sorted(folder.glob("*.json")):
        name = entry.stem
        if name not in managed_names:
            continue
        try:
            with start_record.start_lock(state_dir, name, wait=0.0):
                try:
                    record = start_record.load_request(state_dir, name)
                except (OSError, ValueError, RecursionError) as exc:
                    removable = isinstance(exc, (ValueError, RecursionError)) or (
                        isinstance(exc, OSError) and exc.errno == errno.ELOOP
                    )
                    if removable and not root.is_symlink() and not folder.is_symlink():
                        _remove_request_or_emit(
                            state_dir,
                            name,
                            entry,
                            sink,
                            status="removed",
                            reason="request_unreadable",
                            message=safe_message(str(exc)),
                        )
                    else:
                        _emit_start_event(
                            sink,
                            name,
                            state_dir,
                            status="error",
                            reason="request_unreadable",
                            message=safe_message(str(exc)),
                        )
                    continue
                if record is None:
                    continue
                if now >= effective_deadline(record, tick_interval, now):
                    _remove_request_or_emit(
                        state_dir,
                        name,
                        entry,
                        sink,
                        status="expired",
                        reason="request_expired",
                    )
                    continue
                ready.append(record)
        except StartBusyError:
            _emit_start_event(sink, name, state_dir, status="busy", reason="start_in_progress")
        except (OSError, ValueError) as exc:
            _emit_start_event(sink, name, state_dir, status="error", message=safe_message(str(exc)))
    ready.sort(key=lambda r: (r.updated_at, r.created_at, r.agent))
    return ready


def _bump_active_updated_at(state_dir: Path, existing: StartRecord, now: int) -> None:
    if now > existing.updated_at:
        with suppress(OSError, ValueError):
            start_record.save(state_dir, replace(existing, updated_at=now))


def _settle_one_for_tick(  # noqa: PLR0913
    config_path: Path,
    paths: _common.ClockPaths,
    name: str,
    *,
    is_service: bool,
    sink: Sink,
    budget_seconds: float,
) -> None:
    try:
        with start_record.start_lock(paths.state_dir, name, wait=0.0):
            try:
                existing = start_record.load(paths.state_dir, name)
            except (OSError, ValueError, RecursionError) as exc:
                _emit_start_event(
                    sink,
                    name,
                    paths.state_dir,
                    status="unreadable",
                    reason="record_unreadable",
                    message=safe_message(str(exc)),
                )
                return
            if existing is None or not is_active(existing):
                return
            loaded = _load_target(
                name,
                config_path,
                paths,
                is_service=is_service,
                for_new_start=False,
                harness_override=existing.harness,
            )
            if isinstance(loaded, StartReply):
                _emit_start_event(
                    sink,
                    name,
                    paths.state_dir,
                    status=loaded.outcome,
                    reason=loaded.reason,
                    message=loaded.message,
                )
                return
            target, loaded_settings, _agent, resolved = loaded
            deps = _make_deps(loaded_settings, resolved, paths, target)
            span = max(0.0, min(DEFAULT_CALL_BUDGET_SECONDS, budget_seconds))
            budget = Budget(
                deps.clock() + span,
                deps.wall() + span,
                deps.clock,
                deps.wall,
            )
            updated, reply = settle_existing(target, existing, deps, budget, wake=False)
            if updated is not None and not is_active(updated):
                _emit_start_event(sink, name, paths.state_dir, status="settled")
            else:
                _bump_active_updated_at(paths.state_dir, existing, int(deps.wall()))
                _emit_start_event(
                    sink,
                    name,
                    paths.state_dir,
                    status=reply.outcome if reply is not None else "active",
                    reason=(
                        reply.reason if reply is not None and reply.reason else "start_in_progress"
                    ),
                    message=reply.message if reply is not None else None,
                )
    except StartBusyError:
        _emit_start_event(sink, name, paths.state_dir, status="busy", reason="start_in_progress")
    except Exception as exc:  # noqa: BLE001
        _emit_start_event(
            sink, name, paths.state_dir, status="error", message=safe_message(str(exc))
        )


def _fulfill_one_for_tick(  # noqa: PLR0913
    config_path: Path,
    start_paths: _common.ClockPaths,
    policy_paths: _common.ClockPaths,
    record: StartRecord,
    *,
    is_service: bool,
    sink: Sink,
    remaining: float,
) -> bool:
    try:
        loaded = _load_target(
            record.agent, config_path, start_paths, is_service=is_service, wake=True
        )
        if isinstance(loaded, StartReply):
            reply: StartReply | None = loaded
            with (
                suppress(OSError, ValueError, RecursionError),
                start_record.start_lock(start_paths.state_dir, record.agent, wait=0.0),
            ):
                fresh = start_record.load_request(start_paths.state_dir, record.agent)
                if (
                    fresh is not None
                    and fresh.attempt_id == record.attempt_id
                    and int(time.time()) > fresh.updated_at
                ):
                    start_record.save_request(
                        start_paths.state_dir, replace(fresh, updated_at=int(time.time()))
                    )
        else:
            target, loaded_settings, _agent, resolved = loaded
            recheck = _make_recheck(
                record.agent, resolved, start_paths, is_service=is_service, wake=True
            )
            reply = fulfill_requested(
                target,
                _make_deps(
                    loaded_settings,
                    resolved,
                    start_paths,
                    target,
                    recheck_target=recheck,
                    wake=True,
                    policy_paths=policy_paths,
                ),
                budget_seconds=remaining,
            )
        if reply is not None:
            _emit_start_event(
                sink,
                record.agent,
                start_paths.state_dir,
                status=reply.outcome,
                reason=reply.reason,
                message=reply.message,
                attempt_id=reply.attempt_id,
                retry_at=reply.retry_at,
            )
            return not (reply.outcome == "deferred" and reply.reason in _HELD_REQUEST_REASONS)
        return False
    except Exception as exc:  # noqa: BLE001
        _emit_start_event(
            sink,
            record.agent,
            start_paths.state_dir,
            status="error",
            message=safe_message(str(exc)),
        )
        return True


def tick_managed_starts(  # noqa: PLR0913
    config_path: Path,
    paths: _common.ClockPaths,
    settings: SyncSettings,
    *,
    is_service: bool,
    sink: Sink,
    max_fulfill: int = MAX_SANDBOX_FULFILL_PER_TICK,
    max_seconds: float = MAX_MANAGED_START_TICK_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    managed = rendered_wake_agents(settings.bellhop_config)
    if not managed:
        return 0
    if reason := _common.config_state_mismatch(config_path, paths.env, command="tick"):
        _common.to_stderr(reason)
        return 1
    start_paths = replace(paths, state_dir=service_policy.start_state_dir(config_path, paths.env))
    total = max(0.0, max_seconds)
    deadline = clock() + total
    sandbox_open = _collect_and_expire_requests(
        start_paths.state_dir, managed, _tick_interval(start_paths.home), sink
    )
    to_settle = _load_managed_records(start_paths.state_dir, managed, sink)
    # Reserve half the remaining tick budget for queued sandbox requests when both need work.
    settle_deadline = (
        min(deadline, clock() + max(0.0, deadline - clock()) / 2) if sandbox_open else deadline
    )
    for record in to_settle:
        remaining = settle_deadline - clock()
        if remaining <= 0:
            break
        _settle_one_for_tick(
            config_path,
            start_paths,
            record.agent,
            is_service=is_service,
            sink=sink,
            budget_seconds=min(PER_SETTLE_BUDGET_SECONDS, remaining),
        )
    attempted = 0
    limit = max(0, max_fulfill)
    min_needed = MIN_OPEN_SECONDS + CLEANUP_AND_REPLY_RESERVE_SECONDS
    for record in sandbox_open:
        remaining = deadline - clock()
        if attempted >= limit or remaining < min_needed:
            break
        if _fulfill_one_for_tick(
            config_path,
            start_paths,
            paths,
            record,
            is_service=is_service,
            sink=sink,
            remaining=remaining,
        ):
            attempted += 1
    return 0


def run_start(args: argparse.Namespace) -> int:
    request_id: str | None = None
    wake_request = None
    state_dir: Path | None = None
    if args.wake:
        wake_request, request_id, bad = _read_wake_request(args.agent)
        if bad is not None:
            return _emit(bad, wake=True, as_json=True, request_id=request_id)
    try:
        config_path, paths, is_service = _resolve_paths(args.config)
        state_dir = paths.state_dir
        loaded = _load_for_run(args, config_path, paths, is_service=is_service)
        if isinstance(loaded, StartReply):
            _record_start_event(state_dir, args.agent, loaded)
            return _emit(loaded, wake=args.wake, as_json=args.json, request_id=request_id)
        target, settings, _agent, config_path = loaded
        recheck = (
            None
            if args.finish is not None
            else _make_recheck(
                args.agent, config_path, paths, is_service=is_service, wake=args.wake
            )
        )
        deps = _make_deps(
            settings, config_path, paths, target, recheck_target=recheck, wake=args.wake
        )
        if args.finish is not None:
            if args.pane_pid is None or args.server_pid is None:
                return _emit(
                    StartReply(
                        "failed",
                        reason="invalid_request",
                        message="--finish needs --pane-pid and --server-pid",
                    ),
                    wake=False,
                    as_json=args.json,
                )
            reply = finish_attempt(target, args.finish, args.pane_pid, args.server_pid, deps)
            _record_start_event(state_dir, args.agent, reply)
            return _emit(reply, wake=False, as_json=args.json)
        reply = start_permanent(
            target,
            deps,
            source=args.source,
            wake_request=wake_request,
            cause=args.cause,
            for_slot=args.for_slot,
            cycle_id=args.cycle_id,
            wait=args.wait,
        )
    except Exception as exc:  # noqa: BLE001
        reply = _exception_reply(exc, agent=args.agent, wake=args.wake)
    if state_dir is not None:
        _record_start_event(state_dir, args.agent, reply, include_internal=args.wake)
    return _emit(reply, wake=args.wake, as_json=args.json, request_id=request_id)
