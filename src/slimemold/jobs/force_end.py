import os
import signal
import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from slimemold.config import service_policy
from slimemold.config.sync import load_settings
from slimemold.fleet_cycle import cycle_force
from slimemold.fleet_cycle.cycle_force import Member, Table
from slimemold.runtime import bindings
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import ancestors, processes
from slimemold.sessions import terminal
from slimemold.sessions.terminal import Binding, Listed
from slimemold.spores import attempt_members, attempt_origin, dispatch, spore_start
from slimemold.spores.attempt_members import PinnedLaunch, ProcessPin
from slimemold.spores.dispatch import NAME, transaction

TERM_GRACE = 5.0
POLL_SECONDS = 0.5
NAMED = 8

type ForceStatus = Literal["ended", "still_running", "not_observed", "refused", "already_ended"]


@dataclass(frozen=True)
class ForceOutcome:
    status: ForceStatus
    detail: str
    remaining: tuple[int, ...] = ()
    pane_closed: bool = False


def _default_panes(socket: str) -> tuple[Listed, str | None]:
    return terminal.panes_on(socket, terminal.command)


def _default_close(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
    return terminal.close_pane(socket, pane, root, terminal.command)


@dataclass(frozen=True)
class ForceHooks:
    processes: Callable[[], Table] = processes
    panes: Callable[[str], tuple[Listed, str | None]] = _default_panes
    close: Callable[[str, str, int], tuple[bool | None, str]] = _default_close
    kill: Callable[[int, int], None] = os.kill
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    own_pid: Callable[[], int] = os.getpid
    term_grace: float = TERM_GRACE
    settle_seconds: float = cycle_force.SETTLE
    poll_seconds: float = POLL_SECONDS


@dataclass(frozen=True)
class _TargetScope:
    directory: Path
    attempt_id: str
    env: Mapping[str, str]
    own_pid: int
    hooks: ForceHooks


@dataclass(frozen=True)
class _PanePlan:
    socket_path: str
    socket_identity: tuple[int, int]
    pane_id: str
    root_pid: int
    root_started: str


@dataclass(frozen=True)
class _PaneCloseResult:
    pane_closed: bool
    may_have_acted: bool
    abort: str | None = None
    note: str | None = None


def _format_pids(pids: Sequence[int]) -> str:
    shown = " ".join(str(pid) for pid in pids[:NAMED])
    return f"{len(pids)} verified process(es) still running: {shown}"


def _bellhop_config(
    base_config: Path, env: Mapping[str, str], *, config_dir: Path | None = None
) -> Path:
    if config_dir is not None:
        settings_path = config_dir / "config.toml"
        if settings_path.is_file():
            return load_settings(
                settings_path, account_home=service_policy.account_home(env)
            ).bellhop_config
    return base_config / "bellhop/config.toml"


def _socket_name(  # noqa: PLR0913
    harness: str,
    attempt_id: str,
    name: str,
    base_config: Path,
    env: Mapping[str, str],
    *,
    config_dir: Path | None = None,
) -> str | None:
    if harness not in ("codex", "pi", "claude"):
        return None
    settings_path = (config_dir or base_config / "slimemold") / "config.toml"
    if settings_path.is_file():
        settings = load_settings(settings_path, account_home=service_policy.account_home(env))
        _, socket_name = spore_start.terminal_for(harness, attempt_id, name, settings)
        return socket_name
    return spore_start.socket_name_for(harness, attempt_id, name)


def _load_launch_and_others(
    directory: Path, attempt_id: str
) -> tuple[PinnedLaunch | None, list[tuple[int, int]]]:
    if not (directory / NAME).exists(follow_symlinks=False):
        return None, []
    with transaction(directory, initialize=False, read_only=True) as db:
        if not attempt_members.has_ownership_tables(db):
            return None, []
        launch = attempt_members.stored(db, attempt_id)
        others = attempt_members.other_process_generations(db, attempt_id)
        others.extend(attempt_origin.other_origin_generations(db, attempt_id))
        return launch, others


def _load_bindings(env: Mapping[str, str]) -> dict[str, Binding]:
    store = bindings.binding_store(env)
    try:
        exists = os.path.lexists(store)
    except OSError as exc:
        raise ValueError(f"cannot inspect Bellhop bindings: {exc}") from exc
    if not exists:
        return {}
    return terminal.bound_sessions(store)


@dataclass(frozen=True)
class _SafetyContext:
    own_ancestors: set[int]
    live_bindings: Mapping[str, Binding]
    other_attempt_pids: set[int]


def _safety_context(
    other_generations: Sequence[tuple[int, int]],
    live_bindings: Mapping[str, Binding],
    own_ancestors: set[int],
    table: Table,
) -> _SafetyContext:
    return _SafetyContext(
        own_ancestors=own_ancestors,
        live_bindings=live_bindings,
        other_attempt_pids={
            pid for pid, started in other_generations if Generation(pid, started).live(table)
        },
    )


def _overlap_reason(
    target_pids: set[int],
    safety: _SafetyContext,
    pane_place: tuple[str, str] | None = None,
) -> str | None:
    if safety.own_ancestors & target_pids:
        return "target overlaps this process or its ancestors"
    ownerless = sorted(agent for agent, item in safety.live_bindings.items() if item.owner is None)
    if ownerless:
        return f"live Bellhop binding(s) lack a recorded process: {', '.join(ownerless)}"
    bound_overlap = sorted(
        agent
        for agent, item in safety.live_bindings.items()
        if item.owner in target_pids
        or (
            pane_place is not None
            and item.target is not None
            and item.target.pane == pane_place[1]
            and os.path.realpath(item.target.socket) == os.path.realpath(pane_place[0])
        )
    )
    if bound_overlap:
        return f"target overlaps live Bellhop binding(s): {', '.join(bound_overlap)}"
    if shared := sorted(safety.other_attempt_pids & target_pids):
        return f"target overlaps another live dispatch attempt: {' '.join(str(p) for p in shared[:NAMED])}"
    return None


def _terminal_owner(launch: PinnedLaunch) -> ProcessPin | None:
    return next(
        (pin for pin in launch.processes if pin.part == "owner" and pin.role != Kind.CODEX_SERVER),
        None,
    )


def _socket_candidate(
    launch: PinnedLaunch,
    attempt_id: str,
    base_config: Path,
    env: Mapping[str, str],
    *,
    config_dir: Path | None = None,
) -> tuple[Path, tuple[int, int]] | None:
    name, harness, _ = launch.key
    bellhop_config = _bellhop_config(base_config, env, config_dir=config_dir)
    runtime_path = spore_start.configured_runtime_path(bellhop_config, env)
    if not os.path.lexists(runtime_path):
        return None
    runtime = spore_start.runtime_directory(bellhop_config, env)
    socket_name = _socket_name(harness, attempt_id, name, base_config, env, config_dir=config_dir)
    if socket_name is None:
        return None
    candidate = runtime / socket_name
    if not os.path.lexists(candidate):
        return None
    info = candidate.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError(f"refusing unexpected terminal socket: {candidate}")
    return candidate, (info.st_dev, info.st_ino)


def _pane_plan(
    candidate: tuple[Path, tuple[int, int]],
    launch: PinnedLaunch,
    table: Table,
    safety: _SafetyContext,
    hooks: ForceHooks,
) -> tuple[_PanePlan | None, tuple[Member, ...], str | None]:
    socket_path, socket_identity = candidate
    listed, problem = hooks.panes(str(socket_path))
    if listed is None:
        return None, (), f"cannot inspect tmux socket {socket_path}: {problem}"
    session_name = launch.key[0]
    matches = [
        (pane_id, pane)
        for pane_id, panes in listed.items()
        for pane in panes
        if pane.session == session_name
    ]
    if not matches:
        return None, (), None
    error: str | None = None
    owner_pin = _terminal_owner(launch)
    if len(matches) != 1:
        error = f"expected one pane for session {session_name}, found {len(matches)}"
    elif len(listed[matches[0][0]]) != 1:
        error = f"pane {matches[0][0]} is shared across {len(listed[matches[0][0]])} tmux sessions"
    elif owner_pin is None or not Generation(owner_pin.pid, owner_pin.started_at).live(table):
        error = f"terminal pane for {session_name} outlived its pinned owner"
    elif matches[0][1].root not in ancestors(owner_pin.pid, table):
        error = f"terminal pane root {matches[0][1].root} is not an ancestor of pinned owner"
    elif matches[0][1].root not in table:
        error = f"terminal pane root {matches[0][1].root} is missing from process table"
    if error is not None:
        return None, (), error
    pane_id, pane = matches[0]
    pane_members = cycle_force.members(pane.root, table)
    reason = _overlap_reason(
        {pid for pid, _ in pane_members},
        safety,
        pane_place=(str(socket_path), pane_id),
    )
    if reason is not None:
        return None, (), reason
    return (
        _PanePlan(
            str(socket_path),
            socket_identity,
            pane_id,
            pane.root,
            table[pane.root].start.isoformat(),
        ),
        pane_members,
        None,
    )


def _reverify_safety(
    target_pids: set[int],
    scope: _TargetScope,
    own_ancestors: set[int],
    table: Table,
    *,
    phase: str,
) -> str | None:
    try:
        _, other_generations = _load_launch_and_others(scope.directory, scope.attempt_id)
        live_bindings = _load_bindings(scope.env)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return f"cannot re-verify safety context before {phase}: {exc}"
    safety = _safety_context(other_generations, live_bindings, own_ancestors, table)
    return _overlap_reason(target_pids, safety)


def _signal_verified(
    watched: Sequence[Member],
    sig: int,
    scope: _TargetScope,
    *,
    reverify_safety: bool = False,
) -> tuple[Table | None, list[str], str | None]:
    try:
        table = scope.hooks.processes()
        if scope.own_pid not in table:
            return None, [], "process table does not contain caller"
        own_ancestors = set(ancestors(scope.own_pid, table))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, [], f"cannot verify process table before signaling: {exc}"
    target_pids = {pid for pid, _ in watched}
    if own_ancestors & target_pids:
        return table, [], "target overlaps caller or its ancestors"
    if reverify_safety:
        phase = "SIGKILL" if sig == signal.SIGKILL else "SIGTERM"
        abort = _reverify_safety(target_pids, scope, own_ancestors, table, phase=phase)
        if abort is not None:
            return table, [], abort
    errors: list[str] = []
    for pid, started_iso in watched:
        proc = table.get(pid)
        if proc is None or proc.start != datetime.fromisoformat(started_iso):
            continue
        try:
            scope.hooks.kill(pid, sig)
        except ProcessLookupError:
            continue
        except OSError as exc:
            errors.append(f"kill({pid}, {sig}) failed: {exc}")
    return table, errors, None


def _wait_exit(
    watched: Sequence[Member], duration: float, hooks: ForceHooks
) -> tuple[list[int] | None, Table | None]:
    deadline = hooks.clock() + duration
    while True:
        table: Table | None = None
        survive: list[int] | None = None
        try:
            table = hooks.processes()
            if hooks.own_pid() in table:
                survive = cycle_force.remaining(watched, table)
        except (OSError, ValueError, subprocess.SubprocessError):
            survive = None
        if survive == []:
            return [], table
        if hooks.clock() >= deadline:
            return survive, table
        hooks.sleep(hooks.poll_seconds)


def _reverify_pane_safety(
    plan: _PanePlan,
    watched: Sequence[Member],
    scope: _TargetScope,
    own_ancestors: set[int],
    table: Table,
) -> str | None:
    try:
        info = Path(plan.socket_path).lstat()
    except OSError as exc:
        return f"cannot re-verify terminal socket before close: {exc}"
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.getuid()
        or (info.st_dev, info.st_ino) != plan.socket_identity
    ):
        return f"terminal socket changed before close: {plan.socket_path}"
    try:
        _, other_generations = _load_launch_and_others(scope.directory, scope.attempt_id)
        live_bindings = _load_bindings(scope.env)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return f"cannot re-verify safety context before close: {exc}"
    safety = _safety_context(other_generations, live_bindings, own_ancestors, table)
    pane_pids = {pid for pid, _ in cycle_force.members(plan.root_pid, table)}
    return _overlap_reason(
        pane_pids | {pid for pid, _ in watched},
        safety,
        pane_place=(plan.socket_path, plan.pane_id),
    )


def _close_verified_pane(
    plan: _PanePlan,
    watched: Sequence[Member],
    scope: _TargetScope,
) -> _PaneCloseResult:
    try:
        table = scope.hooks.processes()
        if scope.own_pid not in table:
            return _PaneCloseResult(
                False, False, abort="process table does not contain caller before pane close"
            )
        own_ancestors = set(ancestors(scope.own_pid, table))
        proc = table.get(plan.root_pid)
        if proc is None or proc.start != datetime.fromisoformat(plan.root_started):
            return _PaneCloseResult(False, False)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _PaneCloseResult(
            False, False, abort=f"cannot re-verify pane root before close: {exc}"
        )

    abort = _reverify_pane_safety(plan, watched, scope, own_ancestors, table)
    if abort is not None:
        return _PaneCloseResult(False, False, abort=abort)

    closed, problem = scope.hooks.close(plan.socket_path, plan.pane_id, plan.root_pid)
    if closed is True:
        return _PaneCloseResult(True, True)
    note = (
        "tmux left pane alone because its root process changed"
        if closed is False
        else f"tmux did not confirm closing pane ({problem})"
    )
    return _PaneCloseResult(False, closed is None, note=note)


def _finish_wait(
    watched: Sequence[Member], notes: list[str], pane_closed: bool, hooks: ForceHooks
) -> ForceOutcome:
    survive, _ = _wait_exit(watched, hooks.settle_seconds, hooks)
    if survive == []:
        detail = "ended by force" + (f" ({'; '.join(notes)})" if notes else "")
        return ForceOutcome("ended", detail, pane_closed=pane_closed)
    if survive is None:
        notes.append("process list unavailable after signaling")
        return ForceOutcome("not_observed", "; ".join(notes), pane_closed=pane_closed)
    notes.append(_format_pids(survive))
    return ForceOutcome("still_running", "; ".join(notes), tuple(survive), pane_closed=pane_closed)


def _terminate_watched(
    watched: Sequence[Member],
    plan: _PanePlan | None,
    scope: _TargetScope,
) -> ForceOutcome:
    notes: list[str] = []
    pane_closed = False
    pane_acted = False
    if plan is not None:
        close_res = _close_verified_pane(plan, watched, scope)
        if close_res.abort is not None:
            return ForceOutcome("refused", close_res.abort, pane_closed=False)
        pane_closed = close_res.pane_closed
        pane_acted = close_res.may_have_acted
        if close_res.note is not None:
            notes.append(close_res.note)

    _, term_errors, abort = _signal_verified(
        watched, signal.SIGTERM, scope, reverify_safety=plan is None
    )
    if abort is not None:
        status: ForceStatus = "not_observed" if pane_acted else "refused"
        detail = "; ".join([*notes, abort]) if notes else abort
        return ForceOutcome(status, detail, pane_closed=pane_closed)
    notes.extend(term_errors)

    survive, _ = _wait_exit(watched, scope.hooks.term_grace, scope.hooks)
    if survive == []:
        detail = "ended by force" + (f" ({'; '.join(notes)})" if notes else "")
        return ForceOutcome("ended", detail, pane_closed=pane_closed)

    _, kill_errors, abort = _signal_verified(watched, signal.SIGKILL, scope, reverify_safety=True)
    if abort is not None:
        return ForceOutcome("not_observed", abort, pane_closed=pane_closed)
    notes.extend(kill_errors)
    return _finish_wait(watched, notes, pane_closed, scope.hooks)


def _read_target_context(
    directory: Path, attempt_id: str, hooks: ForceHooks
) -> tuple[PinnedLaunch, list[tuple[int, int]], Table, int, set[int]] | ForceOutcome:
    try:
        dispatch.checked_id(attempt_id, "attempt ID")
        launch, other_generations = _load_launch_and_others(directory, attempt_id)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return ForceOutcome("refused", f"cannot read dispatch attempt pins: {exc}")
    if launch is None or not launch.processes:
        return ForceOutcome("refused", "attempt has no pinned processes")
    own_pid = hooks.own_pid()
    try:
        table = hooks.processes()
        if own_pid not in table:
            return ForceOutcome("refused", "process table does not contain caller")
        own_ancestors = set(ancestors(own_pid, table))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return ForceOutcome("refused", f"cannot inspect processes: {exc}")
    return launch, other_generations, table, own_pid, own_ancestors


def _pane_for_target(  # noqa: PLR0913
    launch: PinnedLaunch,
    attempt_id: str,
    table: Table,
    safety: _SafetyContext,
    *,
    base_config: Path,
    config_dir: Path | None = None,
    env: Mapping[str, str],
    hooks: ForceHooks,
) -> tuple[_PanePlan | None, tuple[Member, ...]] | ForceOutcome:
    try:
        candidate = _socket_candidate(launch, attempt_id, base_config, env, config_dir=config_dir)
        if candidate is None:
            return None, ()
        plan, pane_members, pane_error = _pane_plan(candidate, launch, table, safety, hooks)
    except (OSError, ValueError) as exc:
        return ForceOutcome("refused", f"cannot verify terminal pane: {exc}")
    if pane_error is not None:
        return ForceOutcome("refused", pane_error)
    return plan, pane_members


def _prepare_target(  # noqa: PLR0913
    directory: Path,
    attempt_id: str,
    env: Mapping[str, str],
    base_config: Path,
    hooks: ForceHooks,
    *,
    config_dir: Path | None = None,
) -> tuple[tuple[Member, ...], _PanePlan | None] | ForceOutcome:
    loaded = _read_target_context(directory, attempt_id, hooks)
    if isinstance(loaded, ForceOutcome):
        return loaded
    launch, other_generations, table, _own_pid, own_ancestors = loaded

    live_pins = [pin for pin in launch.processes if Generation(pin.pid, pin.started_at).live(table)]
    if not live_pins:
        return ForceOutcome("already_ended", "all pinned processes had already exited")

    watched_set = {member for pin in live_pins for member in cycle_force.members(pin.pid, table)}
    try:
        live_bindings = _load_bindings(env)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return ForceOutcome("refused", f"cannot verify Bellhop bindings: {exc}")
    safety = _safety_context(other_generations, live_bindings, own_ancestors, table)
    if (reason := _overlap_reason({pid for pid, _ in watched_set}, safety)) is not None:
        return ForceOutcome("refused", reason)

    pane = _pane_for_target(
        launch,
        attempt_id,
        table,
        safety,
        base_config=base_config,
        config_dir=config_dir,
        env=env,
        hooks=hooks,
    )
    if isinstance(pane, ForceOutcome):
        return pane
    plan, pane_members = pane
    watched_set.update(pane_members)
    return tuple(sorted(watched_set)), plan


def force_end(  # noqa: PLR0913
    directory: Path,
    attempt_id: str,
    env: Mapping[str, str],
    *,
    config_home: Path | None = None,
    config_dir: Path | None = None,
    hooks: ForceHooks = ForceHooks(),
) -> ForceOutcome:
    base_config = config_home or Path(
        env.get("XDG_CONFIG_HOME") or service_policy.account_home(env) / ".config"
    )
    prepared = _prepare_target(
        directory, attempt_id, env, base_config, hooks, config_dir=config_dir
    )
    if isinstance(prepared, ForceOutcome):
        return prepared
    watched, plan = prepared
    return _terminate_watched(
        watched, plan, _TargetScope(directory, attempt_id, env, hooks.own_pid(), hooks)
    )
