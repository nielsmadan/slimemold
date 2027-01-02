import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from uuid import uuid4

from slimemold.commands import clock_jobs as _clock_jobs
from slimemold.commands import common as _common
from slimemold.config import service_policy
from slimemold.diagnostics.alerts import (
    Alert,
    Retained,
    load_room,
)
from slimemold.fleet_cycle import (
    cycle,
    cycle_force,
    cycle_record,
    cycle_request,
    cycle_request_start,
    cycle_shutdown,
    cycle_start,
)
from slimemold.runtime.events import STDOUT, Sink, printable, render, stamp
from slimemold.runtime.layout import load_agents
from slimemold.runtime.store import (
    FINISH_WAIT,
    NAME,
    STORE_ERRORS,
)
from slimemold.scheduler.clock_io import (
    ServiceError,
    Services,
)
from slimemold.sessions import terminal

REQUEST_ASKS_WITHIN = 120


def note_forced(store: Path, now: Callable[[], float], event: Mapping[str, object]) -> None:
    at = int(now())
    _common.record_observation(store, at, stamp(event, at), FINISH_WAIT)


def shutdown_options(
    clock: _common.CycleClock,
    console: cycle_shutdown.Console,
    new_id: str,
    *,
    force: bool,
    unseen: bool,
) -> cycle_shutdown.Options:
    forcing = cycle_force.Forcing(
        force_edges(clock, console), clock.paths.state_dir, console, unseen
    )
    return cycle_shutdown.Options(
        new_id,
        partial(cycle_force.surviving, forcing=forcing),
        partial(cycle_force.force_all, forcing=forcing) if force or unseen else None,
    )


def force_edges(clock: _common.CycleClock, console: cycle_shutdown.Console) -> cycle_force.Edges:
    return cycle_force.Edges(
        look=_common.fleet_look(clock),
        processes=_common.processes,
        panes=partial(terminal.panes_on, run=terminal.command),
        close=partial(terminal.close_pane, run=terminal.command),
        pause=lambda: service_policy.pause_decision(clock.marker),
        unsaved=lambda: cycle.held_work(
            cycle.places(clock.default_cwd, load_agents(clock.agents_dir)), cycle.git
        ),
        note=partial(note_forced, clock.paths.state_dir / NAME, console.now),
        own=os.getpid(),
    )


def unarmed(directory: Path, cycle_id: str) -> str | None:
    try:
        cycle_request_start.arm(directory / cycle_request_start.NAME, cycle_id)
    except (OSError, ValueError) as exc:
        return cycle_record.plain(exc)
    return None


def shutdown_services(clock: _common.CycleClock) -> Services:
    recipients = clock.services.clock_recipients
    if recipients is None:
        raise _common.Refused("no configured clock_recipients are allowed by the installed policy")
    configured = frozenset(agent.name for agent in load_agents(clock.agents_dir))
    return replace(clock.services, clock_recipients=recipients | configured)


def run_cycle_shutdown(args: argparse.Namespace) -> int:
    ending = args.force or args.force_unseen
    if ending and args.wait < cycle_force.LEAST_WAIT:
        raise _common.Refused(
            f"--force and --force-unseen need --wait of at least {cycle_force.LEAST_WAIT} "
            f"seconds: a session gets {cycle_force.FORCE_AFTER} seconds with its notice, and "
            "the notice takes time to arrive"
        )
    clock = _common.cycle_clock(needs_pause=True)
    services = shutdown_services(clock)
    directory = clock.paths.state_dir
    console = _common.cycle_console(args.wait)
    options = shutdown_options(
        clock, console, uuid4().hex, force=args.force, unseen=args.force_unseen
    )
    with _common.cycle_lock(clock.paths):
        if ending:
            cycle_force.load(directory / cycle_force.NAME)
        outcome = cycle_shutdown.shut_down(
            services, directory, _common.fleet_look(clock), console, options
        )
    return 0 if outcome.done else cycle_shutdown.EXIT_UNFINISHED


def unspoken(text: str) -> None:
    return None


def marker_request(policy: service_policy.ClockPolicy) -> cycle_request.Request | None:
    if policy.pause_marker is None:
        return None
    found = service_policy.marker_file(policy.pause_marker, cycle_request.LIMIT)
    request = None if found is None else cycle_request.parsed(found.raw, found.whole)
    if request is not None and found is not None and found.writable:
        raise ValueError("the shared user or others could have written the pause marker")
    return request


def left_behind(outcome: cycle_shutdown.Outcome) -> dict[str, object]:
    return {
        "status": "unfinished",
        "reason": cycle_record.plain(
            "; ".join(
                [
                    *(
                        [f"not ended: {', '.join(i.agent for i in outcome.not_ended)}"]
                        if outcome.not_ended
                        else []
                    ),
                    *outcome.problems,
                ]
            )
        ),
    }


def asked_on_request(
    policy: service_policy.ClockPolicy, request: cycle_request.Request
) -> dict[str, object]:
    console = cycle_shutdown.Console(
        say=unspoken,
        now=time.time,
        elapsed=time.monotonic,
        sleep=time.sleep,
        wait=0,
        ask_within=REQUEST_ASKS_WITHIN,
        counts_from=request.at,
    )
    try:
        clock = _common.cycle_services(_common.service_clock_paths(), policy)
        directory = clock.paths.state_dir
        with _common.cycle_lock(clock.paths):
            options = shutdown_options(clock, console, request.id, force=False, unseen=False)
            outcome = cycle_shutdown.shut_down(
                clock.services, directory, _common.fleet_look(clock), console, options
            )
            problem = unarmed(directory, outcome.cycle)
    except _common.CycleBusy:
        return {"status": "busy-lock"}
    except _common.Refused as exc:
        return {"status": "refused", "reason": cycle_record.plain(exc)}
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": cycle_record.plain(exc)}
    return {
        **({"status": "ended"} if outcome.done else left_behind(outcome)),
        "cycle": outcome.cycle,
        "sessions": outcome.sessions,
        "not_ended": [
            {"agent": i.agent, "session": i.session_id, "asked": i.asked, "process": i.process}
            for i in outcome.not_ended
        ],
        "problems": list(outcome.problems),
        **({} if problem is None else {"start": f"not noted: {problem}"}),
    }


def requested_shutdown(policy: service_policy.ClockPolicy, now: int) -> dict[str, object] | None:
    try:
        request = marker_request(policy)
    except ValueError as exc:
        return {"status": "ignored", "reason": cycle_record.plain(exc)}
    except OSError as exc:
        return {"status": "error", "error": cycle_record.plain(exc)}
    if request is None:
        return None
    if reason := cycle_request.refusal(request, now):
        return {"request": request.id, "status": "ignored", "reason": reason}
    return {"request": request.id, **asked_on_request(policy, request)}


def serve_cycle_request(policy: service_policy.ClockPolicy, store: Path) -> None:
    found = requested_shutdown(policy, int(time.time()))
    if found is None:
        return
    now = int(time.time())
    event = stamp({"event": "cycle-request", **found}, now)
    if found["status"] == "error":
        _common.to_stderr(json.dumps(event))
    else:
        STDOUT.write(event)
    try:
        _common.record_observation(store, now, event)
    except STORE_ERRORS as exc:
        _common.to_stderr(json.dumps(_common.error_event("cycle-request-history", exc)))


def start_held() -> str | None:
    decision = service_policy.installed_start_decision()
    if decision.decision == "allowed":
        return None
    return f"starts are no longer allowed ({decision.reason})"


def _give_up_under_lock(
    directory: Path,
    status: str,
    exc: Exception,
    *,
    only_recheck: bool,
    now: int,
) -> cycle_request_start.Step | None:
    if only_recheck:
        try:
            note = cycle_request_start.load(directory / cycle_request_start.NAME)
        except (OSError, ValueError):
            pass
        else:
            if note is None or note.asked_at is None:
                return None
            if (
                status == "failed"
                and isinstance(exc, OSError)
                and 0 <= now - note.asked_at < cycle_request_start.BACK_WITHIN
            ):
                return None
    return cycle_request_start.gave_up(directory, status, exc)


def request_start_step(
    policy: service_policy.ClockPolicy,
    paths: _common.ClockPaths,
    *,
    only_recheck: bool = False,
) -> cycle_request_start.Step | None:
    directory = paths.state_dir
    if not cycle_request_start.pending(directory):
        return None
    console = replace(_common.cycle_console(0), say=unspoken)
    try:
        with _common.cycle_lock(paths):
            try:
                services = _common.cycle_services(paths, policy).services
                return cycle_request_start.step(
                    services, directory, console, uuid4().hex, start_held, only_recheck=only_recheck
                )
            except _common.Refused as exc:
                return _give_up_under_lock(
                    directory, "refused", exc, only_recheck=only_recheck, now=int(console.now())
                )
            except Exception as exc:  # noqa: BLE001
                return _give_up_under_lock(
                    directory, "failed", exc, only_recheck=only_recheck, now=int(console.now())
                )
    except _common.CycleBusy:
        return None if only_recheck else cycle_request_start.Step({"status": "busy-lock"})
    except Exception as exc:  # noqa: BLE001
        return cycle_request_start.Step({"status": "failed", "reason": cycle_record.plain(exc)})


def emit_start_step(
    paths: _common.ClockPaths,
    found: cycle_request_start.Step,
    sink: Sink,
    faults: list[Alert],
) -> None:
    now = int(time.time())
    sink.write(stamp({"event": "cycle-start", **found.event}, now))
    if found.alert is None:
        return
    report = Alert(f"slimemold-cycle-start-{uuid4().hex}", found.alert, 0)
    problem = start_report_problem(
        paths,
        report,
        faults,
        failed=found.event["status"] != cycle_request_start.BACK,
    )
    if problem is not None:
        failed = {"event": "cycle-start-report", "status": "error", "error": problem}
        _common.to_stderr(json.dumps(stamp(failed, now)))


def start_after_request(
    policy: service_policy.ClockPolicy,
    paths: _common.ClockPaths,
    sink: Sink,
    faults: list[Alert],
    *,
    only_recheck: bool = False,
) -> None:
    found = request_start_step(policy, paths, only_recheck=only_recheck)
    if found is None:
        return
    emit_start_step(paths, found, sink, faults)


def confirm_after_request() -> int:
    try:
        policy = service_policy.installed_policy()
        if service_policy.pause_decision(policy.pause_marker).decision != "allowed":
            return 0
        paths = _common.service_clock_paths()
        found = request_start_step(policy, paths, only_recheck=True)
        if found is None:
            return 0
        faults: list[Alert] = []
        with (
            _common.recorded(paths.state_dir / NAME, "clock-cycle-start", service=True) as run,
            _common.failing(run),
        ):
            emit_start_step(paths, found, Sink(record=run.record), faults)
        _clock_jobs.copy_faults(
            paths,
            faults,
            lambda row: _common.to_stderr(render(row, time.time())),
            as_clock=True,
        )
        return 1 if run.failure else run.exit
    except _common.CLOCK_ERRORS as exc:
        _common.to_stderr(json.dumps(_common.error_event("cycle-start", exc)))
        return 1


def run_cycle_start(args: argparse.Namespace) -> int:
    clock = _common.cycle_clock(needs_pause=False)
    run = uuid4().hex
    started = time.monotonic()
    lock_wait = min(_common.CYCLE_LOCK_WAIT, max(0.0, float(args.wait)))
    with _common.cycle_lock(clock.paths, wait=lock_wait):
        remaining = max(0.0, args.wait - (time.monotonic() - started))
        cycle_request_start.drop(clock.paths.state_dir / cycle_request_start.NAME)
        status, verdict = cycle_start.start(
            clock.services, clock.paths.state_dir, _common.cycle_console(remaining), run
        )
    faults: list[Alert] = []
    report = Alert(f"slimemold-cycle-start-{run}", verdict, 0)
    report_start(clock.paths, report, faults, failed=status != 0)
    try:
        _clock_jobs.copy_faults(clock.paths, faults, say_copy_problem, as_clock=True)
    except KeyboardInterrupt:
        print("slimemold cycle start: copying the report was interrupted", file=sys.stderr)
    return status


def say_copy_problem(row: Mapping[str, object]) -> None:
    whom = f"the copy for {row['agent']}" if "agent" in row else "the copies"
    detail = f": {cycle_record.plain(row['error'])}" if "error" in row else ""
    waiting = f" ({row['waiting']} not sent)" if row["status"] == "out-of-time" else ""
    print(f"slimemold cycle start: {whom}: {row['status']}{waiting}{detail}", file=sys.stderr)


def start_report_problem(
    paths: _common.ClockPaths, report: Alert, faults: list[Alert], *, failed: bool
) -> str | None:
    try:
        room = load_room(paths.config_home / "slimemold/alerts.toml")
        if room is not None:
            if failed:
                faults.append(report)
            _common.send(room, report, paths.env, command=paths.alert_command)
    except (*STORE_ERRORS, subprocess.SubprocessError, RuntimeError, Retained) as exc:
        return cycle_record.plain(exc)
    return None


def report_start(
    paths: _common.ClockPaths, report: Alert, faults: list[Alert], *, failed: bool
) -> None:
    try:
        problem = start_report_problem(paths, report, faults, failed=failed)
    except KeyboardInterrupt:
        problem = "interrupted"
    if problem is not None:
        print(f"slimemold cycle start: the report was not sent: {problem}", file=sys.stderr)


def run_cycle(args: argparse.Namespace) -> int:
    commands = {
        "status": cycle.run_status,
        "shutdown": run_cycle_shutdown,
        "start": run_cycle_start,
    }
    name = f"slimemold cycle {args.cycle_command}"
    try:
        return commands[args.cycle_command](args)
    except _common.Refused as exc:
        print(f"{name}: refused: {exc}", file=sys.stderr)
        return _common.REFUSED
    except KeyboardInterrupt:
        ending = getattr(args, "force", False) or getattr(args, "force_unseen", False)
        lost = (
            "The lines above say who was ended by force and whether one was being ended. "
            "Run it again to continue."
            if ending
            else "Nothing is lost: run it again to continue."
        )
        print(f"{name}: interrupted. {lost}", file=sys.stderr)
        return _common.INTERRUPTED
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError) as exc:
        print(f"{name}: {printable(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(confirm_after_request())
