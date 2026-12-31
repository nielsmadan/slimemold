import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from slimemold.commands import common as _common
from slimemold.commands import cycle as _cycle
from slimemold.commands import restart as _restart
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.config.sync import load_settings
from slimemold.fleet_cycle import (
    cycle_shutdown,
    restart,
    restart_record,
)
from slimemold.providers import (
    pace,
    pace_config,
    pace_move,
    provider_out,
    provider_plan,
    provider_record,
    provider_return,
    provider_started,
    provider_switch,
)
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import Sink, printable, stamp
from slimemold.runtime.layout import load_agents
from slimemold.runtime.store import (
    STORE_ERRORS,
)
from slimemold.scheduler.clock_io import (
    CLOCK,
    DeferredStart,
    ServiceError,
    Services,
)
from slimemold.scheduler.journal import BusyError, Journal
from slimemold.sessions import terminal
from slimemold.spores import (
    spore_start,
)

BACK_PROMPT = (
    "Your provider is back after an outage. You were not running because it was out. Consult your "
    "standing instructions, read your memory.md and state/current.md, and read the messages that "
    "waited for you. No new task is assigned by this notification."
)


def return_from_outage(
    paths: _common.ClockPaths,
    settings: SyncSettings,
    services: Services,
    directory: Path,
    sink: Sink,
) -> tuple[int, Mapping[str, int]]:
    def note(status: str, **more: object) -> None:
        sink.write(stamp({"event": "provider-return", "status": status, **more}, time.time()))

    def messages(names: Sequence[str]) -> dict[str, int]:
        try:
            return services.messages_waiting(names)
        except (ServiceError, ValueError, OSError):
            return {}

    tonight = None
    with contextlib.suppress(ValueError, OSError, RecursionError, OverflowError):
        pacing = pace_config.load_settings(directory / pace_config.CONFIG)
        tonight = pace_move.tonight(pacing, paths.state_dir, time.time(), sink)
    try:
        found = provider_return.put_back(
            directory, settings.bellhop_config, time.time, messages, tonight=tonight
        )
        if found is not None:
            left = found.after.moved.keys() | found.after.waiting.keys()
            before = found.before.moved.keys() | found.before.waiting.keys()
            providers = sorted(found.before.out.keys() - found.after.out.keys())
            status = "back" if providers else "finished"
            note(status, providers=providers, agents=sorted(before - left))
        due = provider_record.load(directory).returned
        failed = bool(due) and start_returned(paths, services, directory, due, note)
        return (counted_failure(directory) if failed else 0), pace_move.load(directory).asked
    except (provider_record.Busy, _common.CycleBusy) as exc:
        note("busy", reason=str(exc))
        return 0, {}
    except (ServiceError, ValueError, OSError) as exc:
        note("error", error=printable(exc))
        return counted_failure(directory), {}


def counted_failure(directory: Path) -> int:
    try:
        return int(provider_return.first_failure(directory, time.time()))
    except (ValueError, OSError):
        return 1


def start_returned(
    paths: _common.ClockPaths,
    services: Services,
    directory: Path,
    due: Sequence[str],
    note: Callable[..., None],
) -> bool:
    allowed = services.clock_recipients
    settled = {name for name in due if allowed is not None and name not in allowed}
    failed = False
    with _common.cycle_lock(paths):
        for name, view in services.views([name for name in due if name not in settled]).items():
            if isinstance(view, str):
                note("error", target=name, error=view)
                failed = True
            elif view.live is not None:
                settled.add(name)
            else:
                key = f"provider-back:{name}:{int(time.time()) // provider_return.TRY_EVERY}"
                try:
                    services.request_start(
                        name,
                        cause="provider back",
                        key=key,
                        prompt=BACK_PROMPT,
                        within=30,
                        source="provider-return",
                    )
                    note("starting", target=name)
                except DeferredStart as exc:
                    note("deferred", target=name, reason=exc.reason)
                except (ServiceError, ValueError, OSError) as exc:
                    note("error", target=name, error=printable(exc))
                    failed = True
    if settled:
        provider_out.note_started(directory, settled)
    return failed


def provider_fleet(settings: SyncSettings, bindings: Path, directory: Path) -> provider_plan.Fleet:
    table = _common.processes()
    found = terminal.binding_snapshot(bindings, include_starting=True)[1]
    live = terminal.bound_sessions(bindings)
    bound = cycle_shutdown.listed(live)[0]
    profiles = settings.agents_dir / "spores/profiles.toml"
    agents = load_agents(settings.agents_dir)
    return provider_plan.Fleet(
        agents,
        spore_start.valid_profiles(spore_start.profile_entries(settings.agents_dir))
        if profiles.exists()
        else {},
        {
            item.agent: provider_plan.Session(
                item.harness,
                seen == "running",
                provider_plan.started(item.process_started_at),
                item,
            )
            for item in bound
            if (seen := cycle_shutdown.seen(item, table)) != "ended"
        },
        {
            name: provider_plan.Session(binding.harness, verified=False)
            for name, binding in found.items()
            if name not in live
        },
        provider_started.load(directory),
        pace_move.load(directory).for_seats(provider_out.seats(agents)),
    )


def show_provider_status(args: argparse.Namespace) -> int:
    now = time.time()
    record = provider_record.load(args.config.absolute().parent)
    directory = args.config.absolute().parent
    fleet = provider_fleet(load_settings(args.config), binding_store(os.environ), directory)
    if args.json:
        print(json.dumps(provider_plan.document(fleet, record, now)))
    else:
        print("\n".join(provider_plan.status_lines(fleet, record, now)))
    return 0


@dataclass(frozen=True)
class ProviderView:
    paths: _common.ClockPaths
    policy: service_policy.ClockPolicy
    config: Path
    settings: SyncSettings
    fleet: provider_plan.Fleet
    caller: provider_switch.Caller
    automatic: bool = False


def provider_view(provider: str | None, *, clock: _common.ClockPaths | None = None) -> ProviderView:
    paths = clock or _common.service_clock_paths()
    policy = service_policy.installed_policy()
    config = paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    allowed = recipient_list.permitted(config, settings, policy)
    bindings = binding_store(paths.env)
    fleet = provider_fleet(settings, bindings, config.parent)
    if provider is not None:
        provider_plan.check_provider(provider, fleet, provider_record.load(config.parent))
    caller = provider_switch.Caller(
        CLOCK if clock is not None else _common.cycle_caller(bindings),
        allowed,
        restart_record.load(paths.state_dir),
        Journal(paths.state_dir),
    )
    return ProviderView(paths, policy, config, settings, fleet, caller, clock is not None)


def force_refused(args: argparse.Namespace, caller: provider_switch.Caller) -> str | None:
    if not args.force or args.no_session or caller.agent is not None:
        return None
    return (
        "no agent's session was found that this command was called from, so --force could end the "
        "very one that called it; run it inside that session, without detaching it"
    )


def show_provider_plan(args: argparse.Namespace) -> int:
    now = time.time()
    until = provider_plan.until_time(args.until, now) if args.provider_action == "out" else None
    view = provider_view(args.provider)
    directory = view.config.parent
    record = provider_record.load(directory)
    plan = provider_switch.planned(view.fleet, record, view.caller, (args.provider, until), now)
    plan = replace(plan, force=args.force)
    refused = force_refused(args, view.caller) or provider_out.moved_on(
        view.config, view.settings, view.fleet.agents
    )
    if args.json:
        print(json.dumps(provider_switch.plan_document(view.fleet, plan, refused)))
    else:
        print("\n".join(provider_switch.plan_lines(view.fleet, plan, refused)))
    return 0


def restart_after_switch(
    view: ProviderView,
    synced: provider_out.Synced,
    requests: Mapping[str, int | None],
    console: cycle_shutdown.Console,
    ending: str | None = None,
) -> tuple[provider_plan.Fleet, _restart.RoundDone]:
    # Whoever started before the entries were written may be on the old provider.
    paths, caller = view.paths, view.caller
    fleet = provider_fleet(view.settings, binding_store(paths.env), view.config.parent)
    record = synced.after
    pending: dict[str, provider_record.Outage] = {}
    state = pace_move.State()
    if view.automatic:
        state = pace_move.load(view.config.parent)
        pending = pace_move.unserved(record, state, console.now())
        record = replace(record, out=pending)
    scope = provider_switch.scope_of(fleet, record, caller, console.now)
    requested = list(scope.names)
    more = False
    if pending:
        first = min(outage.since for outage in pending.values())
        scope, more = provider_switch.next_group(scope, caller.journal, state.asked, first)
        if not requests:
            scope = replace(scope, settled=())
    for provider in requests:
        for line in provider_switch.outcome_lines(fleet, synced, provider):
            console.say(line)
    known = restart.Known(fleet.agents, caller.allowed, frozenset(fleet.sessions))
    joins = restart_record.continues(caller.earlier, console.now(), everyone=False)
    scope = replace(scope, earlier=caller.earlier if joins else None)
    who = {**_restart.asked_by(_common.processes()), "agent": caller.agent}
    events = [
        {
            "event": "provider-request",
            "action": "out" if until is not None else "back",
            "provider": provider,
            "until": until,
            "agents": requested,
            "ending": ending,
            "asked_by": who,
        }
        for provider, until in requests.items()
    ]
    round_view = _restart.RestartView(
        paths,
        view.policy,
        view.settings,
        known,
        caller.earlier,
        scope,
        provider_switch.FORCED,
    )
    mark = partial(pace_move.note_asked, view.config.parent) if view.automatic else None
    done = _restart.restart_round(round_view, console, ending, events, mark=mark)
    if pending and not more and done.status == 0:
        pace_move.note_served(
            view.config.parent, {name: out.since for name, out in pending.items()}
        )
    provider_out.note_started(
        view.config.parent,
        provider_switch.dealt_with(fleet, synced.after, caller, done.results),
    )
    if scope.names:
        console.say(restart.verdict(done.results))
    return fleet, done


def automatic_outages(
    paths: _common.ClockPaths,
    full: Mapping[str, int],
    sink: Sink,
    *,
    items: Mapping[str, pace.Standing] | None = None,
) -> int:
    directory = paths.config_home / "slimemold"

    def due() -> tuple[dict[str, int], bool]:
        now = time.time()
        record = provider_record.load(directory)
        active = record.active(now)
        state = pace_move.load(directory)
        candidate = pace_move.uncovered(full, items or {}, state.held)
        return {
            name: reset
            for name, reset in candidate.items()
            if now < reset and name not in active and state.held.get(name) != reset
        }, bool(pace_move.unserved(record, state, now))

    try:
        if not any(due()):
            return 0
        with _restart.restart_turn(paths):
            view = provider_view(None, clock=paths)
            new, pending = due()
            outages = {p: reset for p, reset in new.items() if p in view.fleet.providers}
            if not outages and not pending:
                return 0
            _common.clock_for(paths, view.policy, view.settings, view.caller.allowed)
            if outages:
                source = provider_out.Source(view.config, time.time, paths.home)
                synced = provider_out.take_out_all(source, outages, CLOCK)
            else:
                record = provider_record.load(directory)
                synced = provider_out.Synced(view.fleet.agents, record, record, view.fleet.nightly)
            console = replace(_common.cycle_console(0), say=_cycle.unspoken)
            _, done = restart_after_switch(view, synced, outages, console)
            return int(done.status != 0)
    except (_common.CycleBusy, provider_record.Busy, BusyError) as exc:
        sink.write(
            stamp({"event": "provider-out", "status": "busy", "reason": str(exc)}, time.time())
        )
        return 0
    except (*STORE_ERRORS, ServiceError, _common.Refused, subprocess.SubprocessError) as exc:
        sink.write(
            stamp(
                {"event": "provider-out", "status": "error", "error": printable(exc)}, time.time()
            )
        )
        return counted_failure(directory)


def apply_provider(args: argparse.Namespace) -> int:
    console = replace(
        _common.cycle_console(0), say=_common.to_stderr if args.json else _restart.say_now
    )
    out = args.provider_action == "out"
    until = provider_plan.until_time(args.until, console.now()) if out else None
    ending = "force" if args.force else None
    with _restart.restart_turn(_common.service_clock_paths()):
        view = provider_view(args.provider)
        paths, caller = view.paths, view.caller
        if reason := force_refused(args, caller):
            raise _common.Refused(reason)
        _common.clock_for(paths, view.policy, view.settings, caller.allowed)
        source = provider_out.Source(view.config, console.now, paths.home)
        if until is None:
            try:
                hold = pace_move.hold_until(
                    view.config.parent, paths.state_dir, args.provider, console.now()
                )
            except (OSError, ValueError, RecursionError, OverflowError) as exc:
                hold = None
                console.say(f"Could not note the hold for {args.provider} ({printable(exc)}).")
            synced = provider_out.bring_back(source, args.provider, hold_until=hold)
        else:
            by = caller.agent or service_policy.service_user()
            synced = provider_out.take_out(source, args.provider, until, by)
        fleet, done = restart_after_switch(view, synced, {args.provider: until}, console, ending)
    if args.json:
        print(
            json.dumps(
                provider_switch.outcome_document(fleet, synced, args.provider, until, done.results)
            )
        )
    return done.status


def run_provider(args: argparse.Namespace) -> int:
    name = f"slimemold provider {args.provider_action}"
    try:
        if args.provider_action == "status":
            return show_provider_status(args)
        return apply_provider(args) if args.yes else show_provider_plan(args)
    except _common.CycleBusy:
        reason = "a cycle command, an attach start or a restart is running"
        print(f"{name}: refused: {reason}; try again in a moment", file=sys.stderr)
        return _common.REFUSED
    except (_common.Refused, provider_out.Moved) as exc:
        print(f"{name}: refused: {exc}", file=sys.stderr)
        return _common.REFUSED
    except KeyboardInterrupt:
        print(
            f"{name}: interrupted. The lines above say how far it got. Run the same command again "
            "to finish it.",
            file=sys.stderr,
        )
        return _common.INTERRUPTED
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"{name}: {printable(exc)}", file=sys.stderr)
        return 1
