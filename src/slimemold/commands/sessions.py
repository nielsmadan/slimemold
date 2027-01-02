import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from uuid import uuid4

from slimemold.commands import common as _common
from slimemold.commands import cycle as _cycle
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings, load_settings
from slimemold.fleet_cycle import (
    cycle_record,
    cycle_request_start,
    cycle_start,
    restart_record,
)
from slimemold.runtime.events import printable
from slimemold.runtime.layout import load_agents
from slimemold.runtime.store import (
    NAME,
    STORE_ERRORS,
)
from slimemold.scheduler.clock_io import (
    ServiceError,
)
from slimemold.scheduler.journal import Journal
from slimemold.scheduler.schedule import Job, parse_schedule
from slimemold.sessions import (
    attach_routing,
    attach_start,
    fork_attach,
    launch,
    side_session,
    terminal,
)


def attach_note(store: Path, now: Callable[[], float], event: Mapping[str, object]) -> None:
    try:
        _cycle.note_forced(store, now, event)
    except STORE_ERRORS as exc:
        print(
            f"slimemold attach: the run history was not written: {printable(exc)}", file=sys.stderr
        )


def attach_edges(store: Path) -> attach_start.Edges:
    return attach_start.Edges(
        say=print,
        note=partial(attach_note, store, time.time),
        now=time.time,
        elapsed=time.monotonic,
        sleep=time.sleep,
    )


def _pending_request_targets(directory: Path) -> tuple[bool, frozenset[str]]:
    if not cycle_request_start.pending(directory):
        return False, frozenset()
    try:
        note = cycle_request_start.load(directory / cycle_request_start.NAME)
    except (OSError, ValueError):
        return True, frozenset()
    if note is None:
        return False, frozenset()
    try:
        active = cycle_record.load(directory / cycle_record.NAME, cycle_start.NO_RECORD_REMEDY)
        recorded = cycle_start.recorded(directory)
    except (OSError, ValueError):
        return True, frozenset()
    if active is None or active.id != note.cycle or recorded.problem is not None:
        return True, frozenset()
    return False, frozenset(cycle_start.agents(recorded.cycle))


def attach_jobs(
    paths: _common.ClockPaths,
    policy: service_policy.ClockPolicy,
    agent: str,
    *,
    requested_agents: frozenset[str] = frozenset(),
) -> list[Job]:
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    allowed = recipient_list.permitted(config, settings, policy)
    if agent in requested_agents and agent in allowed:
        raise _common.Refused("the clock is starting the fleet after a shutdown on request")
    if settings.schedule_file is None or agent not in allowed:
        return []
    return parse_schedule(settings.schedule_file.read_text(encoding="utf-8"))[0]


def attach_started(agent: str, ready: terminal.Ready) -> terminal.Place:
    paths = _common.service_clock_paths()
    try:
        policy = service_policy.installed_policy()
    except service_policy.POLICY_ERRORS as exc:
        raise attach_start.Stop(
            attach_start.UNAVAILABLE, f"the clock policy could not be read ({printable(exc)})"
        ) from None
    gate = _common.hand_gate(paths, policy)
    if reason := gate.refusal(paused=False):
        raise attach_start.Stop(attach_start.gate_code(gate.typed, gate.caller, gate.pause), reason)
    if reason := _common.state_store_mismatch(os.environ, paths.env, command="attach"):
        raise _common.Refused(reason)
    clock = _common.attach_services(paths, policy, agent)
    with _common.cycle_lock(paths, wait=_common.CYCLE_LOCK_WAIT):
        blocked, requested_agents = _pending_request_targets(paths.state_dir)
        if blocked:
            raise _common.Refused("the clock is starting the fleet after a shutdown on request")
        try:
            jobs = attach_jobs(paths, policy, agent, requested_agents=requested_agents)
        except recipient_list.Damaged as exc:
            raise _common.Refused(printable(exc)) from None
        except (OSError, ValueError) as exc:
            raise _common.Refused(
                f"the clock's schedule could not be read ({printable(exc)})"
            ) from None
        if restart_record.under_way(paths.state_dir, agent, time.time()):
            raise _common.Refused(
                "an interrupted `slimemold restart` of it is not finished; the clock goes on "
                "with it, or run that command again"
            )
        records = attach_start.Records(clock.services, jobs, Journal(paths.state_dir))
        edges = attach_edges(paths.state_dir / NAME)
        return attach_start.start(agent, records, ready, edges, run_id=uuid4().hex)


def attach_stop(exc: BaseException) -> attach_start.Stop:
    if isinstance(exc, attach_start.Stop):
        return exc
    if isinstance(exc, _common.CycleBusy):
        reason = (
            "a cycle command, another attach start or a restart is running; try again in a moment"
        )
        return attach_start.Stop(attach_start.REFUSED, reason)
    if isinstance(exc, KeyboardInterrupt):
        reason = "interrupted before anything was started"
        return attach_start.Stop(attach_start.INTERRUPTED, reason)
    return attach_start.Stop(attach_start.REFUSED, str(exc))


def start_for_attach(agent: str, ready: terminal.Ready) -> terminal.Place | int:
    try:
        return attach_started(agent, ready)
    except (attach_start.Stop, _common.Refused, KeyboardInterrupt) as exc:
        stop = attach_stop(exc)
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"slimemold attach: {printable(exc)}", file=sys.stderr)
        return 1
    head = f"{agent}: " if stop.under_way else f"{agent} was not started: "
    print(f"slimemold attach: {head}{printable(stop)}", file=sys.stderr)
    return stop.code


def _attach_setup(
    agent: str, *, side: bool
) -> tuple[
    _common.ClockPaths,
    Settings,
    fork_attach.Edges,
    Callable[[], tuple[fork_attach.Original, tuple[str, ...]]],
    str,
]:
    paths = _common.service_clock_paths()
    try:
        policy = service_policy.installed_policy()
    except service_policy.POLICY_ERRORS as exc:
        raise attach_start.Stop(
            attach_start.UNAVAILABLE, f"the clock policy could not be read ({printable(exc)})"
        ) from None
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    agents = load_agents(settings.agents_dir)
    names = tuple(item.name for item in agents)
    try:
        agent = attach_routing.special_name(agent, side, names, config)
    except attach_routing.Failed as stop:
        raise _common.Refused(stop.message) from None

    def look() -> tuple[fork_attach.Original, tuple[str, ...]]:
        gate = _common.hand_gate(paths, policy)
        if reason := gate.refusal(paused=False):
            code = attach_start.gate_code(gate.typed, gate.caller, gate.pause)
            raise attach_start.Stop(code, reason)
        found = load_agents(settings.agents_dir)
        fresh = tuple(item.name for item in found)
        try:
            known = next(item for item in found if item.name == agent)
        except StopIteration:
            raise _common.Refused(attach_routing.unconfigured(side)) from None
        if side:
            return fork_attach.original(agent, settings.bellhop_config, side=True), fresh
        return fork_attach.original(agent, settings.bellhop_config, engines=known.engines), fresh

    search = os.pathsep.join(filter(None, (os.environ.get("PATH"), paths.env["PATH"])))
    forwarded = {
        key: os.environ[key] for key in ("XDG_DATA_HOME", "CODEX_SQLITE_HOME") if key in os.environ
    }
    env = {**paths.env, **forwarded, "PATH": search}
    edges = fork_attach.Edges(paths.home, env, partial(terminal.command, env=env), print)
    return paths, settings, edges, look, agent


def _opened_for_attach(
    agent: str, kind: str, open_fn: Callable[[], terminal.Opened]
) -> terminal.Opened | int:
    try:
        return open_fn()
    except (attach_start.Stop, _common.Refused, KeyboardInterrupt) as exc:
        stop = attach_stop(exc)
        print(f"slimemold attach: no {kind} of {agent}: {printable(stop)}", file=sys.stderr)
        return stop.code
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"slimemold attach: no {kind} of {agent}: {printable(exc)}", file=sys.stderr)
        return 1


def fork_attached(agent: str, *, new: bool) -> terminal.Opened:
    paths, settings, edges, look, agent = _attach_setup(agent, side=False)
    data_home = Path(os.environ.get("XDG_DATA_HOME") or paths.home / ".local/share")
    tools = fork_attach.tools(settings, paths.home, data_home)

    def resolve() -> fork_attach.Original:
        orig, fresh = look()
        return replace(orig, reserved=fresh)

    return fork_attach.open_fork(agent, tools, edges, resolve, new=new)


def fork_for_attach(agent: str, new: bool) -> terminal.Opened | int:
    return _opened_for_attach(agent, "fork", lambda: fork_attached(agent, new=new))


def side_attached(agent: str, *, topic: str | None) -> terminal.Opened:
    paths, settings, edges, look, agent = _attach_setup(agent, side=True)
    launcher = settings.launcher_file or paths.home / launch.CONFIG
    options = side_session.SideOptions(launcher, topic)
    return side_session.open_side(agent, options, edges, lambda: side_session.SideTarget(*look()))


def side_for_attach(agent: str, topic: str | None) -> terminal.Opened | int:
    return _opened_for_attach(agent, "side session", lambda: side_attached(agent, topic=topic))
