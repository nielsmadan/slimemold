import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path

from slimemold import __version__
from slimemold.config import clock_install, clock_service, recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.config.sync import load_settings
from slimemold.diagnostics.alerts import Alert, send
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.diagnostics.health import (
    DAY,
)
from slimemold.fleet_cycle import (
    cycle_gate,
    cycle_record,
    cycle_shutdown,
    restart_record,
)
from slimemold.providers import (
    provider_record,
)
from slimemold.reviews import (
    pull_list,
)
from slimemold.reviews.poll import Settings as PollSettings
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.reviews.poll_memory import Notice
from slimemold.runtime._build import ARCHIVED, build_of
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import STDOUT, Sink, render, stamp
from slimemold.runtime.layout import load_agents, valid_name
from slimemold.runtime.self_exit import caller, processes
from slimemold.runtime.store import (
    STORE_ERRORS,
    Clock,
    Run,
    new_run_id,
    record_observation,
    recording,
)
from slimemold.scheduler.clock_io import (
    ServiceError,
    Services,
    child_environment,
)
from slimemold.scheduler.journal import Journal, message_id
from slimemold.scheduler.nudge import (
    restart_near,
)
from slimemold.scheduler.schedule import Job, parse_schedule
from slimemold.scheduler.tick import TickExpired, choose
from slimemold.sessions import terminal
from slimemold.spores.attempt_snapshot import read_snapshot

PROBLEM_LIMIT = 20


RETENTION = 30 * DAY


PRUNE_RUNS = 200


BUILD = build_of(__version__, ARCHIVED)


CLOCK_ERRORS = (ValueError, OSError, TickExpired, ServiceError)


LOOK_SECONDS = 4


RESTART_WINDOW = "restart-window"


@dataclass(frozen=True)
class ClockPaths:
    home: Path
    config_home: Path
    state_dir: Path
    env: dict[str, str]
    alert_command: object = None


def clock_paths(args: argparse.Namespace) -> ClockPaths:
    if args.as_clock:
        if any((args.config, getattr(args, "schedule", None), args.state_dir)):
            raise ValueError("--as-clock uses installed policy and fixed config/state locations")
        home = service_policy.service_home()
        env = {"HOME": str(home), "PATH": os.defpath, "LANG": "en_US.UTF-8"}
        alert_command = None
    else:
        home, env = service_policy.account_home(os.environ), child_environment(os.environ)
        alert_command = os.environ.get(clock_install.ALERT_COMMAND)
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    return ClockPaths(
        home,
        config_home,
        (args.state_dir or state_home / "slimemold/clock").absolute(),
        env,
        alert_command,
    )


def service_paths(paths: ClockPaths) -> ClockPaths:
    return installed_paths(paths) or paths


def installed_paths(paths: ClockPaths) -> ClockPaths | None:
    uid = os.getuid()
    installation = clock_install.discover(paths.home, uid)
    if installation is None:
        return None
    if installation.supervised:
        config_path = installation.service_config
        if config_path is None and history_exists(clock_service.SERVICE_CONFIG):
            config_path = clock_service.SERVICE_CONFIG
        if config_path is not None:
            loaded = clock_service.read_clock_service_config(
                config_path, paths.home, uid=uid, require_protected=True
            )
            env = {
                **paths.env,
                "PATH": clock_install.service_path(
                    os.pathsep.join(str(part) for part in loaded.path)
                ),
            }
            return replace(paths, env=env, alert_command=loaded.alert_command)
    env = {**paths.env, "PATH": clock_install.service_path(installation.path)}
    return replace(paths, env=env, alert_command=installation.alert_command)


def history_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def report_store(run: Run) -> None:
    event = {"event": "store", "status": "error", "run_id": run.run_id, "error": run.failure}
    print(render(event, time.time()), file=sys.stderr)


def error_event(job: str, exc: Exception) -> dict[str, object]:
    command = job.removeprefix("clock-")
    return stamp({"event": command, "status": "error", "error": str(exc)}, time.time())


def to_stderr(line: str) -> None:
    print(line, file=sys.stderr)


@contextmanager
def failing(run: Run) -> Iterator[None]:
    try:
        yield
    except CLOCK_ERRORS as exc:
        run.exit = 1
        Sink(to_stderr, run.record).write(error_event(run.job, exc))


def recorded(path: Path, job: str, *, service: bool) -> AbstractContextManager[Run]:
    start = {"job": job, "version": BUILD.version, "service": service, "pid": os.getpid()}
    return recording(path, start, new_run_id(), Clock(), report_store)


def scheduled(
    schedule: Path | None, read_text: Callable[[Path], str] = Path.read_text
) -> list[Job]:
    jobs, errors = parse_schedule(read_text(schedule) if schedule else "")
    if errors:
        raise ValueError(f"{schedule}: " + "; ".join(errors))
    return jobs


def any_restarting(
    paths: ClockPaths,
    jobs: Sequence[Job],
    agents: Sequence[str],
    now: float,
    *,
    include_unissued_idle: bool = False,
) -> bool:
    return restart_near(
        jobs,
        agents,
        now,
        journal=Journal(paths.state_dir),
        include_unissued_idle=include_unissued_idle,
    ) or any(restart_record.under_way(paths.state_dir, agent, now) for agent in agents)


def attached_lookup(paths: ClockPaths) -> Callable[[str, str], str | None]:
    return partial(
        terminal.attached_reason,
        binding_store(paths.env),
        run=partial(terminal.command, env=paths.env),
    )


def receipt(reply: Mapping[str, object]) -> str | None:
    sent = reply.get("message")
    try:
        return message_id(sent.get("id") if isinstance(sent, dict) else None)
    except ValueError:
        return None


def spawn_detached(argv: Sequence[str], env: Mapping[str, str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=dict(env),
        start_new_session=True,
        close_fds=True,
    )


def report_pause(
    command: str,
    store: Path,
    decision: service_policy.StartDecision,
    *,
    apply: bool,
    plain: str | None = None,
) -> None:
    now = int(time.time())
    event = stamp(
        {
            "event": command,
            "status": "paused",
            "decision": decision.decision,
            "reason": decision.reason,
            "apply": apply,
        },
        now,
    )
    if plain is not None:
        print(plain)
    else:
        STDOUT.write(event)
    if apply:
        try:
            record_observation(store, now, event)
        except STORE_ERRORS as exc:
            to_stderr(json.dumps(error_event("pause-history", exc)))


def state_store_mismatch(
    caller_env: Mapping[str, str], target_env: Mapping[str, str], *, command: str
) -> str | None:
    yours, target = binding_store(caller_env), binding_store(target_env)
    if yours.resolve() == target.resolve():
        return None
    return (
        f"this shell reads Bellhop's sessions from {yours}, but the clock starts agents "
        f"through {target}; run {command} without a different HOME or XDG_STATE_HOME"
    )


def config_state_mismatch(config_path: Path, env: Mapping[str, str], *, command: str) -> str | None:
    expected = service_policy.start_state_dir(config_path, env)
    target_env = {**env, "XDG_STATE_HOME": str(expected.parent.parent)}
    return state_store_mismatch(env, target_env, command=command)


def clock_state_dir(state_dir: Path | None) -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return (state_dir or state_home / "slimemold/clock").absolute()


def calling_agent(bindings: Path | None = None) -> str:
    try:
        agent = caller(bindings or binding_store(os.environ), os.getpid(), processes()).agent
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise ValueError(f"no fleet agent's session is calling ({exc})") from None
    if not isinstance(agent, str) or not valid_name(agent):
        raise ValueError("the calling session's agent has no usable name")
    return agent


REFUSED = 2


UNREADABLE = 3


INTERRUPTED = 130


UNREADABLE_GRACE = 15


class Refused(Exception):
    pass


class CycleBusy(Refused):
    pass


def service_clock_paths() -> ClockPaths:
    service = argparse.Namespace(as_clock=True, config=None, schedule=None, state_dir=None)
    return service_paths(clock_paths(service))


def cycle_caller(store: Path) -> str | None:
    try:
        return cycle_gate.calling_agent(store, os.getpid(), processes())
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise Refused(f"it could not be established who is calling ({exc})") from None


@dataclass(frozen=True)
class CycleClock:
    paths: ClockPaths
    store: Path
    services: Services
    marker: Path | None
    default_cwd: Path
    agents_dir: Path


@dataclass(frozen=True)
class HandGate:
    typed: bool
    caller: str | None
    pause: service_policy.StartDecision

    def refusal(self, *, paused: bool) -> str | None:
        return cycle_gate.refusal(self.typed, self.caller, self.pause, paused=paused)

    def restart_refusal(
        self,
        *,
        target: str | None,
        callers: Callable[[], frozenset[str]] | None = None,
    ) -> str | None:
        if self.caller is None:
            return self.refusal(paused=False)
        load = service_policy.installed_restart_callers if callers is None else callers
        try:
            allowed = load()
        except service_policy.POLICY_ERRORS as exc:
            return cycle_gate.restart_grant_refusal(str(exc))
        return cycle_gate.restart_refusal(
            self.typed, self.caller, self.pause, callers=allowed, target=target
        )


def hand_gate(paths: ClockPaths, policy: service_policy.ClockPolicy) -> HandGate:
    pause = service_policy.pause_decision(policy.pause_marker)
    return HandGate(sys.stdin.isatty(), cycle_caller(binding_store(paths.env)), pause)


def cycle_clock(*, needs_pause: bool) -> CycleClock:
    paths = service_clock_paths()
    policy = service_policy.installed_policy()
    if reason := hand_gate(paths, policy).refusal(paused=needs_pause):
        raise Refused(reason)
    return cycle_services(paths, policy)


def cycle_services(paths: ClockPaths, policy: service_policy.ClockPolicy) -> CycleClock:
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    recipients = recipient_list.permitted(config, settings, policy)
    if not recipients:
        raise Refused("no configured clock_recipients are allowed by the installed policy")
    return clock_for(paths, policy, settings, recipients)


def attach_services(
    paths: ClockPaths, policy: service_policy.ClockPolicy, agent: str
) -> CycleClock:
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    if all(known.name != agent for known in load_agents(settings.agents_dir)):
        raise Refused(f"it is not an agent of the clock's own sync config, {config}")
    return clock_for(paths, policy, settings, frozenset({agent}))


def clock_for(
    paths: ClockPaths,
    policy: service_policy.ClockPolicy,
    settings: SyncSettings,
    agents: frozenset[str],
) -> CycleClock:
    if (paths.config_home / "bellhop/config.toml").resolve() != settings.bellhop_config.resolve():
        raise Refused("bellhop_config does not match the current bellhop instance")
    from slimemold.commands.start import make_managed_starter  # noqa: PLC0415

    return CycleClock(
        paths,
        binding_store(paths.env),
        Services(
            paths.env,
            agents,
            paths.config_home / "slimemold",
            start_managed=make_managed_starter(
                paths, paths.config_home / "slimemold/config.toml", is_service=True
            ),
            state_dir=service_policy.start_state_dir(
                paths.config_home / "slimemold/config.toml", paths.env
            ),
        ),
        policy.pause_marker,
        settings.default_cwd,
        settings.agents_dir,
    )


CYCLE_LOCK_WAIT = 2.5


@contextmanager
def cycle_lock(paths: ClockPaths, *, wait: float = 0.0) -> Iterator[None]:
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        held = alerts_lock(paths.state_dir / cycle_record.LOCK, wait=max(0.0, wait))
    except BlockingIOError:
        raise CycleBusy("another cycle command, an attach start or a restart is running") from None
    with held:
        yield


def cycle_console(wait: float) -> cycle_shutdown.Console:
    return cycle_shutdown.Console(print, time.time, time.monotonic, time.sleep, wait)


def fleet_look(clock: CycleClock) -> cycle_shutdown.Look:
    return look_at(clock.store)


def look_at(store: Path) -> cycle_shutdown.Look:
    return lambda: (terminal.bound_sessions(store), processes())


def clock_jobs(settings: SyncSettings) -> list[Job]:
    if settings.schedule_file is None:
        return []
    return parse_schedule(settings.schedule_file.read_text(encoding="utf-8"))[0]


def clock_work_due(jobs: Sequence[Job], allowed: frozenset[str], journal: Journal) -> bool:
    restarts = {job.agent: job for job in jobs if job.action == "restart"}
    return any(
        choose(job, journal, time.time(), datetime.fromtimestamp, restarts.get(job.agent))
        is not None
        for job in jobs
        if job.agent in allowed
    )


def poll_settings(config: Path) -> PollSettings:
    settings = load_poll(config)
    if settings is None:
        raise ValueError(f"the poll is off: {config} does not exist")
    return settings


def stored_pulls(settings: PollSettings, state: Path) -> dict[str, pull_list.Entry]:
    path = state / pull_list.NAME
    stored = pull_list.load(path, settings.dev)
    if stored is None:
        raise ValueError(f"{path}: no pull request list yet; the poll writes it")
    return stored


def poll_config_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "slimemold" / "poll.toml"


@dataclass(frozen=True)
class PollDelivery:
    settings: PollSettings
    services: Services
    jobs: Sequence[Job]
    paths: ClockPaths
    as_clock: bool
    faults: list[Alert]
    round_is_current: Callable[[], bool] = lambda: True
    recovered: frozenset[Notice] = frozenset()


def held(delivery: PollDelivery, agent: str | None) -> str | None:
    if delivery.as_clock and service_policy.installed_start_decision().decision != "allowed":
        return "paused"
    if agent is not None and any_restarting(delivery.paths, delivery.jobs, [agent], time.time()):
        return RESTART_WINDOW
    return provider_held(delivery.paths.config_home / "slimemold", agent)


def provider_held(directory: Path, agent: str | None) -> str | None:
    if agent is None:
        return None
    try:
        waits = provider_record.hold(directory, agent, time.time())
    except ValueError:
        return provider_record.UNREADABLE
    return None if waits is None else provider_record.HELD


__all__ = [
    "BUILD",
    "CLOCK_ERRORS",
    "INTERRUPTED",
    "LOOK_SECONDS",
    "PROBLEM_LIMIT",
    "PRUNE_RUNS",
    "REFUSED",
    "RESTART_WINDOW",
    "RETENTION",
    "UNREADABLE",
    "UNREADABLE_GRACE",
    "ClockPaths",
    "CycleBusy",
    "CycleClock",
    "HandGate",
    "PollDelivery",
    "Refused",
    "any_restarting",
    "attach_services",
    "attached_lookup",
    "calling_agent",
    "clock_for",
    "clock_jobs",
    "clock_paths",
    "clock_state_dir",
    "clock_work_due",
    "config_state_mismatch",
    "cycle_caller",
    "cycle_clock",
    "cycle_console",
    "cycle_lock",
    "cycle_services",
    "datetime",
    "error_event",
    "failing",
    "fleet_look",
    "hand_gate",
    "held",
    "history_exists",
    "installed_paths",
    "look_at",
    "poll_config_path",
    "poll_settings",
    "processes",
    "provider_held",
    "read_snapshot",
    "receipt",
    "record_observation",
    "recorded",
    "report_pause",
    "report_store",
    "scheduled",
    "send",
    "service_clock_paths",
    "service_paths",
    "state_store_mismatch",
    "stored_pulls",
    "to_stderr",
]
