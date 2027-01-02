import argparse
import contextlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path

from slimemold.commands import cleanup_cli, usage_cli
from slimemold.commands import clock_jobs as _clock_jobs
from slimemold.commands import common as _common
from slimemold.commands import cycle as _cycle
from slimemold.commands import poll as _poll
from slimemold.commands import providers as _providers
from slimemold.commands import start as _start
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.config.sync import load_settings, rendered_wake_agents
from slimemold.diagnostics import (
    usage_config,
)
from slimemold.diagnostics.alerts import (
    Alert,
)
from slimemold.fleet_cycle import (
    restart_record,
)
from slimemold.jobs import scheduler as jobs_scheduler
from slimemold.providers import pace, pace_config, pace_move, pace_notices
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import STDOUT, Sink, printable, render, stamp
from slimemold.runtime.store import (
    NAME,
)
from slimemold.scheduler.clock_io import (
    Services,
    inventory,
)
from slimemold.scheduler.journal import BusyError, Journal, tick_lock
from slimemold.scheduler.nudge import (
    NudgeSettings,
    State,
    decide,
    members_from,
    message,
    trigger_id,
)
from slimemold.scheduler.tick import Dispatch, tick
from slimemold.sessions import attached_idle, terminal
from slimemold.spores import attempt_checkout_cleanup
from slimemold.watches import scheduler as watches_scheduler
from slimemold.watches import store as watches_store


def _run_managed_starts(
    config: Path,
    paths: _common.ClockPaths,
    settings: SyncSettings,
    *,
    is_service: bool,
    sink: Sink,
) -> None:
    try:
        _start.tick_managed_starts(
            config,
            paths,
            settings,
            is_service=is_service,
            sink=sink,
        )
    except Exception as exc:  # noqa: BLE001
        _common.to_stderr(json.dumps(_common.error_event("managed-starts", exc)))


def _run_attached_idle(config: Path, paths: _common.ClockPaths, *, apply: bool, sink: Sink) -> None:
    try:
        attached_idle.tick_attached_idle(
            config.parent,
            paths.state_dir,
            paths.env,
            apply=apply,
            sink=sink,
        )
    except Exception as exc:  # noqa: BLE001
        _common.to_stderr(json.dumps(_common.error_event("attached-idle", exc)))


def _check_tick_apply_stores(
    config: Path, paths: _common.ClockPaths, settings: SyncSettings
) -> None:
    if (paths.config_home / "bellhop/config.toml").resolve() != settings.bellhop_config.resolve():
        raise ValueError("bellhop_config does not match the current bellhop instance")
    if rendered_wake_agents(settings.bellhop_config) and (
        reason := _common.config_state_mismatch(config, paths.env, command="tick")
    ):
        raise ValueError(reason)


def run_tick(
    args: argparse.Namespace,
    paths: _common.ClockPaths,
    policy: service_policy.ClockPolicy | None,
    sink: Sink,
) -> int:
    config = (args.config or paths.config_home / "slimemold/config.toml").absolute()
    schedule: Path | None = args.schedule
    returned = 0
    settings: SyncSettings | None = None
    automatic: Mapping[str, int] = {}
    recipients: frozenset[str] | None = None if policy is None else frozenset()
    if schedule is None:
        settings = load_settings(config, account_home=paths.home)
        schedule = settings.schedule_file
        if schedule is None:
            raise ValueError("schedule_file is not configured")
        if policy is not None:
            recipients = recipient_list.permitted(config, settings, policy)
            if not recipients:
                raise ValueError("no configured clock_recipients allowed by installed policy")
    if args.apply and settings is not None:
        _check_tick_apply_stores(config, paths, settings)
    services = Services(
        paths.env,
        recipients,
        config.parent,
        start_managed=(
            _start.make_managed_starter(paths, config, is_service=policy is not None)
            if settings is not None
            else _start.refuse_managed_schedule(paths.config_home / "bellhop/config.toml")
        ),
        state_dir=service_policy.start_state_dir(config, paths.env),
    )
    if args.apply and settings is not None:
        _run_managed_starts(config, paths, settings, is_service=policy is not None, sink=sink)
        returned, automatic = _providers.return_from_outage(
            paths, settings, services, config.parent, sink
        )
    dispatch = Dispatch(
        Journal(paths.state_dir),
        services,
        asked=partial(restart_record.open_slots, paths.state_dir),
        pacing=pace_notices.for_tick(config, paths.state_dir, services, settings),
        automatic=automatic,
        attached=_common.attached_lookup(paths),
    )
    code = tick(schedule, dispatch, apply=args.apply, sink=sink) or returned
    if settings is not None:
        try:
            jobs_scheduler.tick_jobs(
                config,
                paths.state_dir,
                env=paths.env,
                account_home=paths.home,
                as_clock=policy is not None,
                apply=args.apply,
                alert_command=paths.alert_command,
                sink=sink,
            )
        except Exception as exc:  # noqa: BLE001
            _common.to_stderr(json.dumps(_common.error_event("jobs", exc)))
        try:
            watch_jobs = _common.scheduled(settings.schedule_file)
            base_gate = watches_scheduler.default_send_gate(
                config,
                paths.state_dir,
                settings,
                services,
                watch_jobs,
                as_clock=policy is not None,
                now_fn=time.time,
            )

            def _watch_gate(owner: str) -> str | None:
                if reason := base_gate(owner):
                    return reason
                if restart_record.under_way(paths.state_dir, owner, time.time()):
                    return _common.RESTART_WINDOW
                return None

            watches_scheduler.tick_watches(
                config,
                paths.state_dir,
                services=services,
                settings=settings,
                service_env=paths.env,
                token_env=None,
                as_clock=policy is not None,
                apply=args.apply,
                jobs=watch_jobs,
                kinds=watches_store.LOCAL_KINDS,
                sink=sink,
                send_gate=_watch_gate,
            )
        except Exception as exc:  # noqa: BLE001
            _common.to_stderr(json.dumps(_common.error_event("watches", exc)))
    if args.apply:
        try:
            attempt_checkout_cleanup.cleanup_closed_checkouts(
                paths.state_dir,
                paths.env,
                sink=sink,
                error_log=lambda exc: _common.to_stderr(
                    json.dumps(_common.error_event(attempt_checkout_cleanup.EVENT, exc))
                ),
            )
        except Exception as exc:  # noqa: BLE001
            _common.to_stderr(json.dumps(_common.error_event(attempt_checkout_cleanup.EVENT, exc)))
    if settings is not None:
        _run_attached_idle(config, paths, apply=args.apply, sink=sink)
    return code


def run_nudge(
    args: argparse.Namespace,
    paths: _common.ClockPaths,
    policy: service_policy.ClockPolicy | None,
    sink: Sink,
) -> int:
    config = args.config or paths.config_home / "slimemold/config.toml"
    settings = load_settings(config, account_home=paths.home)
    if settings.nudge is None:
        sink.write(stamp({"event": "nudge", "status": "disabled"}, time.time()))
        return 0
    recipients = None if policy is None else recipient_list.permitted(config, settings, policy)
    if policy is None:
        installed = recipient_list.installed(config)
        recipients = installed if installed is not None else settings.config_recipients or None
    if policy is None and recipients is not None:
        missing = recipient_list.missing_members(recipients, settings)
        if missing:
            reason = f"missing from the recipient list but in [nudge] members: {', '.join(missing)}"
            sink.write(
                stamp({"event": "nudge", "status": "waiting", "reason": reason}, time.time())
            )
            return 0
    services = Services(paths.env, recipients, config.absolute().parent)
    for member in settings.nudge.members:
        services.check_recipient(member)
    jobs = _common.scheduled(settings.schedule_file)
    path = paths.state_dir / "nudge.json"
    try:
        with tick_lock(paths.state_dir) if args.apply else contextlib.nullcontext():
            event, state = nudge_once(
                settings.nudge,
                services,
                State.load(path),
                restarting=_common.any_restarting(
                    paths, jobs, settings.nudge.members, time.time(), include_unissued_idle=True
                ),
                apply=args.apply,
                attached_lookup=partial(attached_clients, binding_store(paths.env)),
            )
            sink.write(event, trigger_id(event, os.urandom(4).hex()))
            if args.apply:
                state.save(path)
    except BusyError as exc:
        busy = {"event": "nudge", "status": "busy-lock", "reason": str(exc)}
        sink.write(stamp(busy, time.time()))
    return 0


def attached_clients(store: Path) -> tuple[frozenset[str], str | None]:
    try:
        bound = terminal.bound_sessions(store)
    except (OSError, ValueError, sqlite3.Error) as exc:
        return frozenset(), f"bindings unavailable: {printable(exc)}"
    return terminal.attached_agents(bound, terminal.command), None


def nudge_once(  # noqa: PLR0913
    nudge: NudgeSettings,
    services: Services,
    state: State,
    *,
    restarting: bool,
    apply: bool,
    attached_lookup: Callable[[], tuple[frozenset[str], str | None]],
) -> tuple[dict[str, object], State]:
    now = time.time()
    sessions = inventory(services.call("bellhop", "sessions"), "sessions")
    problems: list[str] = []

    def attached() -> frozenset[str]:
        found, problem = attached_lookup()
        problems.extend([problem] if problem else [])
        return found

    held = frozenset(member for member in nudge.members if services.provider_hold(member))
    decision = decide(
        nudge,
        state,
        members_from(sessions, nudge.members),
        now,
        restarting=restarting,
        attached=attached,
        held=held,
    )
    event = {
        "event": "nudge",
        "status": decision.status,
        "target": decision.target,
        "apply": apply,
        **({"attached_unknown": problems[0]} if problems else {}),
        **({"waiting_for_provider": sorted(held)} if held else {}),
    }
    if not apply or decision.target is None:
        return stamp(event, time.time()), decision.state
    reply = services.board("dm", decision.target, message(nudge))
    return stamp({**event, "message": _common.receipt(reply)}, time.time()), decision.state


type ClockCommand = Callable[
    [argparse.Namespace, _common.ClockPaths, service_policy.ClockPolicy | None, Sink], int
]


def service_usage(paths: _common.ClockPaths) -> None:
    config = paths.config_home / "slimemold"
    usage_cli.schedule_refresh(
        config / usage_config.CONFIG, paths.state_dir, home=paths.home, env=paths.env
    )
    try:
        pacing = pace_config.load_settings(config / pace_config.CONFIG)
        if pacing is not None:
            pace.refresh(
                paths.state_dir,
                pacing,
                paths.env,
                time.time,
                report=lambda exc: _common.to_stderr(json.dumps(_common.error_event("pace", exc))),
            )
            if pacing.move is not None:
                now = time.time()
                items = pace.standings(paths.state_dir, pacing, now)
                full = pace_move.full(items, now, out_at=pacing.move.out_at)
                pace_move.clear_changed(
                    config,
                    {name for name, item in items.items() if item.known and item.complete},
                    full,
                )
                _providers.automatic_outages(paths, full, STDOUT, items=items)
    except (OSError, ValueError, RecursionError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("pace", exc)))


def service_cleanup(paths: _common.ClockPaths) -> None:
    try:
        cleanup_cli.start_due(paths, os.environ, _common.datetime.now().astimezone())
    except (OSError, ValueError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("cleanup", exc)))


def _recover_job_watchers(
    paths: _common.ClockPaths, config: Path | None, *, as_clock: bool
) -> None:
    try:
        target = _common.service_paths(paths) if as_clock else paths
        jobs_scheduler.recover_orphaned_watchers(
            target.state_dir,
            config,
            env=target.env,
            as_clock=as_clock,
            apply=True,
            config_dir=target.config_home / "slimemold",
            alert_command=target.alert_command,
        )
    except Exception as exc:  # noqa: BLE001
        _common.to_stderr(json.dumps(_common.error_event("job-recover", exc)))


def _handle_clock_pause(
    args: argparse.Namespace,
    paths: _common.ClockPaths,
    policy: service_policy.ClockPolicy,
    store: Path,
    decision: service_policy.StartDecision,
) -> None:
    _common.report_pause(args.command, store, decision, apply=args.apply)
    if args.command == "tick" and args.apply:
        _recover_job_watchers(paths, args.config, as_clock=args.as_clock)
    if decision.decision == "paused" and args.command == "tick" and args.apply:
        _cycle.serve_cycle_request(policy, store)


def run_clock(args: argparse.Namespace) -> int:
    paths = _common.clock_paths(args)
    store = paths.state_dir / NAME
    policy: service_policy.ClockPolicy | None = None
    policy_error = None
    install_error = None
    if args.as_clock:
        try:
            policy = service_policy.installed_policy()
        except service_policy.POLICY_ERRORS as exc:
            policy_error = exc
        else:
            decision = service_policy.pause_decision(policy.pause_marker)
            if decision.decision != "allowed":
                _handle_clock_pause(args, paths, policy, store, decision)
                return 0
        try:
            paths = _common.service_paths(paths)
        except (OSError, ValueError) as exc:
            install_error = exc

    faults: list[Alert] = []
    commands: dict[str, ClockCommand] = {
        "tick": run_tick,
        "nudge": run_nudge,
        "poll": partial(_poll.run_poll_job, faults=faults),
    }
    command = commands[args.command]

    def execute(sink: Sink) -> int:
        if policy_error is not None:
            raise policy_error
        if install_error is not None:
            raise install_error
        if args.apply and policy is not None:
            if args.command == "tick":
                _cycle.start_after_request(policy, paths, sink, faults)
            elif args.command == "nudge":
                _clock_jobs.recover_direct_messages(paths, policy, sink)
        return command(args, paths, policy, sink)

    if not args.apply:
        return execute(STDOUT)
    with (
        _common.recorded(store, f"clock-{args.command}", service=args.as_clock) as run,
        _common.failing(run),
    ):
        run.exit = execute(Sink(record=run.record))
    if (
        args.as_clock
        and args.command == "tick"
        and not run.failure
        and install_error is None
        and policy_error is None
    ):
        service_usage(paths)
    # The poll is the one clock job that is given the GitHub token.
    if (
        args.as_clock
        and args.command == "poll"
        and not run.failure
        and install_error is None
        and policy_error is None
    ):
        service_cleanup(paths)
    if args.as_clock and args.command == "nudge" and not run.failure and install_error is None:
        now = int(time.time())
        before = now - _common.RETENTION
        _clock_jobs.reconcile_antigravity_ends(paths, args.config, now)
        _clock_jobs.reconcile_attached_sessions(paths, now)
        _clock_jobs.prune_records(paths.state_dir, store, before, now)
        _clock_jobs.send_alerts(paths, store, faults)
        if policy_error is None:
            _clock_jobs.send_digest(paths, _common.datetime.now())
            _clock_jobs.deliver_resource_findings(paths)
        _clock_jobs.deliver_close_nudges(paths)
    _clock_jobs.copy_faults(
        paths,
        faults,
        lambda row: _common.to_stderr(render(row, time.time())),
        as_clock=args.as_clock,
    )
    return 1 if run.failure else run.exit


def clock_command(args: argparse.Namespace) -> int:
    try:
        return run_clock(args)
    except _common.CLOCK_ERRORS as exc:
        _common.to_stderr(json.dumps(_common.error_event(args.command, exc)))
        return 1
