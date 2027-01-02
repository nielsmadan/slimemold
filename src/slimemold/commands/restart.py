import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from uuid import uuid4

from slimemold.commands import common as _common
from slimemold.commands import cycle as _cycle
from slimemold.commands import start as _start
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.config.sync import load_settings
from slimemold.fleet_cycle import (
    cycle_force,
    cycle_record,
    cycle_request_start,
    cycle_shutdown,
    restart,
    restart_record,
)
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import Sink, printable, stamp
from slimemold.runtime.layout import load_agents
from slimemold.runtime.self_exit import Process, ancestors
from slimemold.runtime.store import (
    NAME,
    STORE_ERRORS,
)
from slimemold.scheduler.clock_io import (
    ServiceError,
    Services,
)
from slimemold.scheduler.journal import Journal
from slimemold.scheduler.schedule import Job, Slot
from slimemold.scheduler.tick import JOB_ERRORS, Dispatch, TickExpired, Wait, tick


@dataclass(frozen=True)
class RestartView:
    paths: _common.ClockPaths
    policy: service_policy.ClockPolicy
    settings: SyncSettings
    known: restart.Known
    earlier: restart_record.Round | None
    scope: restart.Scope
    manner: cycle_force.Manner = restart.FORCED


def restart_view(args: argparse.Namespace) -> RestartView:
    paths = _common.service_clock_paths()
    policy = service_policy.installed_policy()
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    agents = load_agents(settings.agents_dir)
    if args.agent is not None and all(agent.name != args.agent for agent in agents):
        raise _common.Refused(
            f"{printable(args.agent)} is not an agent of the clock's own sync config, {config}"
        )
    allowed = recipient_list.permitted(config, settings, policy)
    if args.agent is not None and args.agent not in allowed:
        raise _common.Refused(f"{args.agent} {restart.NOT_ALLOWED}")
    services = Services(paths.env, allowed, config.parent, state_dir=paths.state_dir)
    holds = {
        agent.name: reason
        for agent in agents
        if agent.name in allowed and (reason := services.provider_hold(agent.name))
    }
    known = replace(
        restart.known_now(agents, allowed, _common.look_at(binding_store(paths.env))), holds=holds
    )
    earlier = restart_record.load(paths.state_dir)
    everyone = args.agent is None
    joins = restart_record.continues(earlier, time.time(), everyone=everyone)
    scope = (
        restart.scope_of_all(known, earlier, Journal(paths.state_dir), continuing=joins)
        if everyone
        else restart.scope_of_one(args.agent, earlier if joins else None, holds.get(args.agent))
    )
    return RestartView(paths, policy, settings, known, earlier, scope)


def asked_by(table: Mapping[int, Process]) -> dict[str, object]:
    chain = [pid for pid in ancestors(os.getpid(), table)[1:] if pid != 1]
    try:
        terminal_name = os.ttyname(sys.stdin.fileno())
    except (OSError, ValueError, AttributeError):
        terminal_name = None
    return {
        "user": service_policy.service_user(),
        "terminal": terminal_name,
        "through": [printable(Path(table[pid].executable).name) for pid in chain],
    }


def restart_desk(
    view: RestartView,
    clock: _common.CycleClock,
    console: cycle_shutdown.Console,
    sink: Sink,
    ending: str | None,
) -> restart.Desk:
    directory = clock.paths.state_dir
    services = restart.Asking(
        clock.paths.env,
        clock.services.clock_recipients,
        clock.paths.config_home / "slimemold",
        start_managed=_start.make_managed_starter(
            clock.paths, clock.paths.config_home / "slimemold/config.toml", is_service=True
        ),
        state_dir=service_policy.start_state_dir(
            clock.paths.config_home / "slimemold/config.toml", clock.paths.env
        ),
        elapsed=console.elapsed,
    )
    dispatch = Dispatch(
        Journal(directory),
        services,
        Wait(console.elapsed, console.sleep),
        asked=partial(restart_record.open_slots, directory),
        attached=_common.attached_lookup(clock.paths),
    )

    def clock_work(jobs: Sequence[Job], exited: Sequence[Slot]) -> None:
        schedule = view.settings.schedule_file
        try:
            if schedule is None:
                return
            if not exited and not _common.clock_work_due(
                jobs, view.known.allowed, dispatch.journal
            ):
                return
            console.say("The clock has work due; doing that first.")
            tick(schedule, replace(dispatch, asked=lambda now: exited), apply=True, sink=sink)
        except (*JOB_ERRORS, TickExpired) as exc:
            console.say(f"the clock's scheduled work was not all done: {cycle_record.plain(exc)}")

    edges = replace(_cycle.force_edges(clock, console), barred=restart.barred)
    return restart.Desk(
        dispatch,
        services,
        partial(_common.clock_jobs, view.settings),
        console,
        _common.fleet_look(clock),
        cycle_force.Forcing(edges, directory, console, ending == "force-unseen", view.manner),
        ending is not None,
        lambda: restart.barred(service_policy.pause_decision(clock.marker)),
        clock_work,
        sink,
    )


def show_restart_preview(args: argparse.Namespace) -> int:
    view = restart_view(args)
    held = restart.barred(service_policy.pause_decision(view.policy.pause_marker))
    if args.json:
        found = restart.document(view.scope, view.scope.settled, restart_id=None, held=held)
        print(json.dumps(found))
    else:
        for text in restart.preview(view.scope, view.known, held):
            print(text)
    return 0


def apply_restart(args: argparse.Namespace) -> int:
    paths = _common.service_clock_paths()
    gate = _common.hand_gate(paths, service_policy.installed_policy())
    if reason := gate.restart_refusal(target=args.agent):
        raise _common.Refused(reason)
    console = replace(_common.cycle_console(0), say=_common.to_stderr if args.json else say_now)
    ending = "force" if args.force else "force-unseen" if args.force_unseen else None
    with restart_turn(paths, wait=_common.CYCLE_LOCK_WAIT):
        view = restart_view(args)
        if gate.caller is not None and (reason := gate.restart_refusal(target=args.agent)):
            raise _common.Refused(reason)
        if view.scope.earlier is not None and view.scope.everyone:
            console.say("Continuing the restart that was begun and not finished.")
        who = asked_by(_common.processes())
        if gate.caller is not None:
            who = {**who, "agent": gate.caller}
        request = {
            "event": "restart-request",
            "all": view.scope.everyone,
            "agents": list(view.scope.names),
            **({} if args.agent is None else {"target": args.agent}),
            "ending": ending,
            "asked_by": who,
        }
        done = restart_round(view, console, ending, [request])
    console.say(restart.verdict(done.results))
    if args.json:
        print(json.dumps(restart.document(view.scope, done.results, restart_id=done.id, held=None)))
    return done.status


@contextmanager
def restart_turn(paths: _common.ClockPaths, *, wait: float = 0.0) -> Iterator[None]:
    with _common.cycle_lock(paths, wait=wait):
        if cycle_request_start.pending(paths.state_dir):
            raise _common.Refused("the clock is starting the fleet after a shutdown on request")
        yield


@dataclass(frozen=True)
class RoundDone:
    id: str
    results: tuple[restart.Done, ...]
    status: int


def restart_round(
    view: RestartView,
    console: cycle_shutdown.Console,
    ending: str | None,
    requests: Sequence[Mapping[str, object]],
    *,
    mark: Callable[[Slot], None] | None = None,
) -> RoundDone:
    paths = view.paths
    clock = _common.clock_for(paths, view.policy, view.settings, view.known.allowed)
    current = restart_record.joined(
        view.earlier,
        Journal(paths.state_dir),
        console.now(),
        uuid4().hex,
        everyone=view.scope.everyone,
    )
    with _common.recorded(paths.state_dir / NAME, "restart", service=mark is not None) as run:
        sink = Sink(_cycle.unspoken, run.record)
        for request in requests:
            sink.write(stamp({**request, "restart": current.id}, console.now()))
        desk = restart_desk(view, clock, console, sink, ending)
        results = (
            restart.carry_out(desk, view.scope, current)
            if mark is None
            else restart.ask_once(desk, view.scope, current, mark)
        )
        run.exit = restart.exit_code(results)
    return RoundDone(current.id, results, run.exit or int(run.failure is not None))


def say_now(text: str) -> None:
    print(text, flush=True)


def run_restart(args: argparse.Namespace) -> int:
    name = "slimemold restart"
    try:
        return apply_restart(args) if args.apply else show_restart_preview(args)
    except _common.CycleBusy:
        reason = "a cycle command, an attach start or another restart is running"
        print(f"{name}: refused: {reason}; try again in a moment", file=sys.stderr)
        return _common.REFUSED
    except _common.Refused as exc:
        print(f"{name}: refused: {exc}", file=sys.stderr)
        return _common.REFUSED
    except KeyboardInterrupt:
        print(
            f"{name}: interrupted. The lines above say how far each agent got. The clock still "
            "starts an agent that was asked and exits within the next half hour; run this again "
            "to continue.",
            file=sys.stderr,
        )
        return _common.INTERRUPTED
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"{name}: {printable(exc)}", file=sys.stderr)
        return 1
