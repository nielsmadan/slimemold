import os
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, overload
from uuid import UUID

from slimemold import (
    attempt_observed,
    attempt_origin,
    codex_start_failure,
    failed_start,
    retirement_record,
    service_policy,
)
from slimemold.attempt_drop import dropped
from slimemold.attempt_members import (
    PinnedLaunch,
    StartedMember,
    has_ownership_tables,
    pin_launch,
    require_attempt,
    stored,
)
from slimemold.attempt_readiness import (
    Call,
    Readiness,
    check_readiness,
    create_exchange,
    load_exchange,
    record_start_failure,
    saved_exchange,
)
from slimemold.codex_transport import control_path, terminal_socket
from slimemold.dispatch import Request, begin_attempt, transaction
from slimemold.launch_records import Kind, dispatch_roles
from slimemold.layout import valid_name
from slimemold.leftover_sessions import Generation, LaunchKey, member, member_files
from slimemold.origin_terminal import TerminalWitness
from slimemold.self_exit import ancestors, processes

STARTS = """
CREATE TABLE attempt_starts (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    agent TEXT NOT NULL, harness TEXT NOT NULL, token TEXT NOT NULL,
    UNIQUE (agent, harness, token)
) STRICT
"""
ROOTS = """
CREATE TABLE attempt_roots (
    attempt_id TEXT NOT NULL REFERENCES attempt_starts(attempt_id),
    role TEXT NOT NULL, pid INTEGER NOT NULL, started_at INTEGER NOT NULL,
    PRIMARY KEY (attempt_id, role), CHECK (pid > 0 AND started_at > 0)
) STRICT
"""


@dataclass(frozen=True)
class Profile:
    harness: str
    model: str
    effort: str


@dataclass(frozen=True)
class LaunchPlan:
    server: tuple[str, ...]
    terminal: tuple[str, ...]
    socket: Path | None
    terminal_role: Kind


type ObserveOrigin = Callable[
    [tuple[str, ...], Mapping[str, str], int], Generation | TerminalWitness | None
]


@dataclass(frozen=True)
class FleetLauncher:
    profiles: Mapping[str, Profile]
    role: Path
    runtime: Path
    spawn: Callable[[tuple[str, ...]], subprocess.Popen[bytes]]
    claude_mcp_config: Path | None = None
    observe_origin: ObserveOrigin | None = None
    origin_app_home: Path | None = None


type LauncherSource = FleetLauncher | Callable[[Request, str], FleetLauncher]
type StartMode = Literal["ordinary", "fixture-origin", "configured"]


@dataclass(frozen=True)
class StartResult:
    attempt_id: str
    launch: PinnedLaunch | None
    held: service_policy.StartDecision | None = None
    origin: attempt_origin.OriginProgress | None = None


@dataclass(frozen=True)
class PreparedOrigin:
    start: attempt_origin.OriginStart
    argv: tuple[str, ...]
    observe: ObserveOrigin


def wrapper_args(request: Request, profile: Profile, role: Path) -> tuple[tuple[str, ...], str]:
    if (
        not role.is_absolute()
        or not valid_name(role.stem)
        or not role.is_file()
        or role.is_symlink()
    ):
        raise ValueError("expected an absolute task role file named for the worker")
    if not all(
        value.strip() and value.isprintable() and not value.startswith("-")
        for value in (profile.model, profile.effort)
    ):
        raise ValueError("invalid dispatch launcher profile")
    args = (f"fleet-{profile.harness}", profile.model, profile.effort, str(role))
    message = (
        f"Your assigned Callboard handle is {role.stem}.\n"
        f"Task {request.project}/{request.task} from {request.lead}:\n{request.brief}"
    )
    return args, message


def plan(  # noqa: PLR0913
    request: Request,
    attempt_id: str,
    profile: Profile,
    role: Path,
    runtime: Path,
    *,
    claude_mcp_config: Path | None = None,
) -> LaunchPlan:
    if profile.harness not in ("codex", "pi", "claude"):
        raise ValueError("invalid dispatch launcher profile")
    args, message = wrapper_args(request, profile, role)
    if profile.harness == "claude":
        if (
            claude_mcp_config is None
            or not claude_mcp_config.is_absolute()
            or not claude_mcp_config.is_file()
            or claude_mcp_config.is_symlink()
        ):
            raise ValueError("expected an absolute Bellhop Claude MCP config file")
        terminal = (
            *args,
            "--session-id",
            str(UUID(attempt_id)),
            "--mcp-config",
            str(claude_mcp_config),
            "--",
            message,
        )
        return LaunchPlan((), terminal, None, Kind.CLAUDE)
    if profile.harness == "pi":
        provider, _, model = profile.model.partition("/")
        if not provider.strip() or not model.strip():
            raise ValueError("expected a Pi provider/model")
        return LaunchPlan(
            (), (*args, "--session-id", str(UUID(attempt_id)), message), None, Kind.PI
        )
    if (
        not runtime.is_absolute()
        or not runtime.is_dir()
        or ".." in runtime.parts
        or str(runtime).startswith("//")
        or not str(runtime).isprintable()
    ):
        raise ValueError("expected an existing absolute Codex runtime directory")
    socket = runtime / f"codex-{role.stem}-{attempt_id[:8]}.sock"
    channel = control_path(socket)
    if any(os.path.lexists(path) for path in (socket, channel, terminal_socket(socket))):
        raise ValueError("dispatch endpoint already exists")
    uri = f"unix://{socket}"
    return LaunchPlan(
        (*args, "app-server", "--listen", uri),
        # The fleet launcher scans every argument for a socket-name suffix.
        (*args, "--remote", uri, message + "\n\n"),
        socket,
        Kind.CODEX_TERMINAL,
    )


def generation(child: subprocess.Popen[bytes]) -> Generation | None:
    observed = processes().get(child.pid)
    if observed is None or child.poll() is not None:
        return None
    return Generation(child.pid, int(observed.start.timestamp()))


def record_root(directory: Path, attempt_id: str, role: Kind, root: Generation) -> None:
    with transaction(directory, initialize=False) as db:
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            (attempt_id, role, root.pid, root.started_at),
        )


def launch_roots(
    directory: Path, attempt_id: str, launcher: FleetLauncher, launch: LaunchPlan
) -> dict[Kind, Generation]:
    roots = {}
    if launch.socket is not None:
        server = launcher.spawn(launch.server)
        host = generation(server)
        if host is None:
            return {}
        record_root(directory, attempt_id, Kind.CODEX_SERVER, host)
        roots[Kind.CODEX_SERVER] = host
        deadline = time.monotonic() + 15
        while not launch.socket.is_socket():
            if server.poll() is not None or time.monotonic() >= deadline:
                return roots
            time.sleep(0.05)
        if server.poll() is not None:
            return roots
    terminal = generation(launcher.spawn(launch.terminal))
    if terminal is not None:
        record_root(directory, attempt_id, launch.terminal_role, terminal)
        roots[launch.terminal_role] = terminal
    return roots


def reconcile(
    directory: Path, attempt_id: str, agent: str, harness: str, roots: Mapping[Kind, Generation]
) -> PinnedLaunch | None:
    roles = dispatch_roles(harness)
    if roots.keys() != roles:
        return None
    table = processes()
    if not all(root.live(table) for root in roots.values()):
        return None
    records = directory / "launches"
    started = {}
    keys: set[LaunchKey] = set()
    try:
        prefix = f"{agent}.{attempt_id[:8]}." if harness == "codex" else f"{agent}."
        for path in member_files(records):
            if not path.name.startswith(prefix):
                continue
            record = member(path)
            if record.kind not in roles or record.ended_at is not None:
                continue
            if harness != "codex" and record.session != str(UUID(attempt_id)):
                continue
            if not record.owner.live(table) or roots[record.kind].pid not in ancestors(
                record.owner.pid, table
            ):
                continue
            if record.kind in started:
                return None
            child = None if record.kind == Kind.PI else record.harness_process
            started[record.kind] = StartedMember(record.owner, child)
            keys.add(record.key)
        if started.keys() != roles or len(keys) != 1:
            return None
        return pin_launch(directory, attempt_id, keys.pop(), started)
    except (OSError, ValueError, TypeError):
        return None


def start_waiting(directory: Path, receipt: str, launcher: FleetLauncher) -> StartResult:
    return _start_waiting(directory, receipt, launcher, deadline=None)


def start_for_readiness(  # noqa: PLR0913
    directory: Path,
    receipt: str,
    launcher: LauncherSource,
    *,
    deadline: int,
    lead: str | None = None,
    origin_only: bool = False,
) -> StartResult:
    if type(deadline) is not int or deadline <= 0:
        raise ValueError("expected a positive readiness deadline")
    return _start_waiting(
        directory,
        receipt,
        launcher,
        deadline=deadline,
        lead=lead,
        mode="fixture-origin" if origin_only else "ordinary",
    )


@dataclass(frozen=True)
class StartupProgress:
    attempt_id: str
    status: service_policy.StartDecision | Readiness


def advance_startup(  # noqa: PLR0913
    directory: Path,
    receipt: str,
    launcher: LauncherSource,
    call: Call,
    *,
    deadline: int,
    lead: str | None = None,
    origin_call: attempt_observed.Call | None = None,
) -> StartupProgress:
    if type(deadline) is not int or deadline <= 0:
        raise ValueError("expected a positive readiness deadline")
    start = _start_waiting(
        directory,
        receipt,
        launcher,
        deadline=deadline,
        lead=lead,
        mode="ordinary" if origin_call is None else "configured",
    )
    if start.held is not None:
        return StartupProgress(start.attempt_id, start.held)
    if start.origin is not None and origin_call is not None:
        status = observed_readiness(directory, start.attempt_id, start.origin, origin_call)
    else:
        status = check_readiness(directory, start.attempt_id, deadline, call)
    return StartupProgress(start.attempt_id, status)


def observed_readiness(
    directory: Path,
    attempt: str,
    origin: attempt_origin.OriginProgress,
    call: attempt_observed.Call,
) -> Readiness:
    if origin.state != "bound":
        return Readiness(origin.state, origin.detail, None)
    with transaction(directory, initialize=False, read_only=True) as db:
        app_home = attempt_origin.managed_home(db, attempt)
    if app_home is None or not app_home.is_absolute():
        raise ValueError("missing configured original-session home")
    progress = attempt_observed.Controller(directory, app_home, call).step(attempt)
    if progress.state == "ready":
        return Readiness("ready", "original session answered the startup check", progress.session)
    detail = progress.exchange.failure or "waiting for verified startup delivery and reply"
    return Readiness(progress.state, detail, None)


def readiness_deadline(
    db: sqlite3.Connection, attempt: str, deadline: int, *, marked: bool
) -> int | StartResult:
    if marked:
        return load_exchange(db, attempt, None).deadline
    existing = saved_exchange(db, attempt)
    if existing is not None and (
        existing.result().state != "waiting" or time.time() >= existing.deadline
    ):
        return StartResult(attempt, None)
    decision = service_policy.installed_start_decision()
    if decision.decision != "allowed":
        return StartResult(attempt, None, decision)
    exchange = existing or create_exchange(db, attempt, deadline)
    if time.time() >= exchange.deadline:
        return StartResult(attempt, None)
    return exchange.deadline


def _start_waiting(  # noqa: PLR0913
    directory: Path,
    receipt: str,
    source: LauncherSource,
    *,
    deadline: int | None,
    lead: str | None = None,
    mode: StartMode = "ordinary",
) -> StartResult:
    attempt_id = begin_attempt(directory, receipt, lead=lead).id
    if isinstance(source, FleetLauncher):
        launcher = source
    else:
        pending = _try_start(directory, receipt, attempt_id, None, deadline, mode=mode)
        if isinstance(pending, StartResult):
            return pending
        launcher = source(pending, attempt_id)
    prepared = _try_start(directory, receipt, attempt_id, launcher, deadline, mode=mode)
    if isinstance(prepared, StartResult):
        return prepared
    start = prepared.start
    observed = None
    if time.time() < start.deadline:
        observed = prepared.observe(prepared.argv, start.environment(directory), start.deadline)
    if mode == "configured" and not isinstance(observed, TerminalWitness):
        observed = None
    progress = attempt_origin.remember(directory, attempt_id, observed)
    return StartResult(attempt_id, None, origin=progress)


def recorded_start(
    db: sqlite3.Connection, attempt_id: str, *, initialize: bool = True
) -> tuple[str, str] | None:
    table_count = db.execute(
        "SELECT count(*) FROM sqlite_schema WHERE type='table' AND "
        "name IN ('attempt_starts','attempt_roots')"
    ).fetchone()[0]
    if table_count == 1:
        raise ValueError("incomplete dispatch start schema")
    if table_count == 0:
        if not initialize:
            return None
        db.execute(STARTS)
        db.execute(ROOTS)
    row = db.execute(
        "SELECT agent, harness FROM attempt_starts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    return (row[0], row[1]) if row is not None else None


def record_refusal(
    directory: Path,
    attempt: str,
    agent: str,
    roots: Mapping[Kind, Generation],
    *,
    deadline: int | None,
) -> None:
    if deadline is None:
        return
    reason = codex_start_failure.read_failure(
        directory, attempt, agent, roots.get(Kind.CODEX_SERVER)
    )
    if reason is not None:
        recorded = record_start_failure(directory, attempt, reason)
        if recorded.failure == reason:
            with suppress(OSError):
                (directory / codex_start_failure.DIRECTORY / f"{attempt}.json").unlink(
                    missing_ok=True
                )


def request_for(db: sqlite3.Connection, receipt: str) -> Request:
    row = db.execute(
        "SELECT project,task,lead,profile,brief FROM requests WHERE receipt=?", (receipt,)
    ).fetchone()
    return Request(*row)


def prepare_origin(  # noqa: PLR0913
    db: sqlite3.Connection,
    directory: Path,
    attempt: str,
    receipt: str,
    launcher: FleetLauncher | None,
    *,
    deadline: int | None,
    marked: bool,
    managed: bool,
) -> StartResult | PreparedOrigin | Request:
    if marked or saved_exchange(db, attempt) is not None:
        raise ValueError("attempt already has a legacy startup reservation")
    origin = attempt_origin.stored(db, attempt)
    if origin is not None:
        if managed != (attempt_origin.managed_home(db, attempt) is not None):
            raise ValueError("attempt has a different original-session reservation mode")
        if managed:
            retirement_record.require_not_retired(db, attempt)
        return StartResult(attempt, None, origin=attempt_origin.resolve(db, directory, origin))
    if dropped(db, attempt):
        raise ValueError("the lead dropped this attempt before startup")
    request = request_for(db, receipt)
    if launcher is None:
        db.rollback()
        return request
    profile = launcher.profiles.get(request.profile)
    if (
        profile is None
        or profile.harness != "antigravity"
        or launcher.observe_origin is None
        or launcher.role.stem != f"spore-{attempt}"
        or managed != (launcher.origin_app_home is not None)
        or deadline is None
    ):
        raise ValueError("invalid managed original-session launcher")
    args, message = wrapper_args(request, profile, launcher.role)
    decision = service_policy.installed_start_decision()
    if decision.decision != "allowed":
        return StartResult(attempt, None, decision)
    start = attempt_origin.OriginStart(
        attempt, (launcher.role.stem, profile.harness, attempt), deadline
    )
    attempt_origin.reserve(db, directory, start, app_home=launcher.origin_app_home)
    return PreparedOrigin(start, (*args, "--", message), launcher.observe_origin)


def require_readiness_launcher(
    db: sqlite3.Connection, attempt: str, launcher: FleetLauncher | None
) -> None:
    if launcher is not None and launcher.observe_origin is not None:
        raise ValueError("original-session handoff does not support readiness")
    attempt_origin.require_ordinary(db, attempt)


@overload
def _try_start(
    directory: Path,
    receipt: str,
    attempt_id: str,
    launcher: FleetLauncher,
    deadline: int | None,
    *,
    mode: StartMode,
) -> StartResult | PreparedOrigin: ...


@overload
def _try_start(
    directory: Path,
    receipt: str,
    attempt_id: str,
    launcher: None,
    deadline: int | None,
    *,
    mode: StartMode,
) -> StartResult | Request: ...


def _try_start(  # noqa: PLR0913
    directory: Path,
    receipt: str,
    attempt_id: str,
    launcher: FleetLauncher | None,
    deadline: int | None,
    *,
    mode: StartMode,
) -> StartResult | PreparedOrigin | Request:
    launch: tuple[FleetLauncher, LaunchPlan] | None = None
    saved_deadline = None
    with transaction(directory, initialize=False) as db:
        require_attempt(db, attempt_id)
        existing = stored(db, attempt_id) if has_ownership_tables(db) else None
        origin = mode == "fixture-origin" or (
            mode == "configured"
            and (
                attempt_origin.stored(db, attempt_id) is not None
                or (launcher is not None and launcher.observe_origin is not None)
            )
        )
        if origin:
            marked = recorded_start(db, attempt_id, initialize=False) is not None
            return prepare_origin(
                db,
                directory,
                attempt_id,
                receipt,
                launcher,
                deadline=deadline,
                marked=marked or existing is not None,
                managed=mode == "configured",
            )
        require_readiness_launcher(db, attempt_id, launcher)
        if existing:
            if deadline is not None:
                load_exchange(db, attempt_id, None)
            return StartResult(attempt_id, existing)
        row = recorded_start(db, attempt_id)
        if row is None and dropped(db, attempt_id):
            raise ValueError("the lead dropped this attempt before startup")
        if deadline is not None:
            readiness = readiness_deadline(db, attempt_id, deadline, marked=row is not None)
            if isinstance(readiness, StartResult):
                return readiness
            saved_deadline = readiness
        if row is None:
            request = request_for(db, receipt)
            if launcher is None:
                # Bind the deadline and start marker together after preparation.
                db.rollback()
                return request
            if request.profile not in launcher.profiles:
                raise ValueError("unknown dispatch launcher profile")
            profile = launcher.profiles[request.profile]
            launch_plan = plan(
                request,
                attempt_id,
                profile,
                launcher.role,
                launcher.runtime,
                claude_mcp_config=launcher.claude_mcp_config,
            )
            launch = (launcher, launch_plan)
            agent, harness = launcher.role.stem, profile.harness
            token = attempt_id[:8] if harness == "codex" else attempt_id
            db.execute(
                "INSERT INTO attempt_starts VALUES (?,?,?,?)",
                (attempt_id, agent, harness, token),
            )
            failed_start.mark(db, attempt_id, harness)
        else:
            agent, harness = row
            roots = {
                Kind(kind): Generation(pid, at)
                for kind, pid, at in db.execute(
                    "SELECT role, pid, started_at FROM attempt_roots WHERE attempt_id=?",
                    (attempt_id,),
                )
            }
    if launch is not None:
        if saved_deadline is not None and time.time() >= saved_deadline:
            return StartResult(attempt_id, None)
        roots = launch_roots(directory, attempt_id, *launch)
    record_refusal(directory, attempt_id, agent, roots, deadline=deadline)
    return StartResult(attempt_id, reconcile(directory, attempt_id, agent, harness, roots))
