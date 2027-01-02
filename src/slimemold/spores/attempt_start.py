import errno
import os
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import overload
from uuid import UUID

from slimemold.adapters.codex import codex_start_failure
from slimemold.adapters.codex.codex_transport import control_path, terminal_socket
from slimemold.config import service_policy
from slimemold.runtime.launch_records import Kind, dispatch_roles, read_process_list_note
from slimemold.runtime.layout import Engine, opencode_session, valid_name
from slimemold.runtime.leftover_sessions import Generation, LaunchKey, member, member_files
from slimemold.runtime.self_exit import PROCESS_TIMEOUT, ancestors, processes, startup_processes
from slimemold.spores import (
    attempt_observed,
    attempt_opencode,
    attempt_origin,
    attempt_retain,
    attempt_start_notice,
    dispatch_records,
    failed_start,
    job_links,
    retirement_record,
    spore_checkout,
    spore_diagnostics,
    spore_sandbox,
)
from slimemold.spores.attempt_drop import dropped
from slimemold.spores.attempt_members import (
    PinnedLaunch,
    StartedMember,
    has_ownership_tables,
    pin_launch,
    require_attempt,
    stored,
)
from slimemold.spores.attempt_readiness import (
    Call,
    Readiness,
    check_readiness,
    create_exchange,
    load_exchange,
    record_start_failure,
    saved_exchange,
)
from slimemold.spores.attempt_receipt import Failure
from slimemold.spores.dispatch import Request, begin_attempt, table_exists, transaction
from slimemold.spores.job_links import JobLink
from slimemold.spores.origin_terminal import TerminalWitness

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
class LaunchPlan:
    server: tuple[str, ...]
    terminal: tuple[str, ...]
    socket: Path | None
    terminal_role: Kind


type ObserveOrigin = Callable[[tuple[str, ...], Mapping[str, str], int], TerminalWitness | None]


@dataclass(frozen=True)
class FleetLauncher:
    profiles: Mapping[str, Engine]
    role: Path
    runtime: Path
    spawn: Callable[[tuple[str, ...]], subprocess.Popen[bytes]]
    claude_mcp_config: Path | None = None
    observe_origin: ObserveOrigin | None = None
    origin_app_home: Path | None = None
    sandboxed: bool = False
    opencode_cwd: Path | None = None


type LauncherSource = Callable[[Request, str], FleetLauncher]


@dataclass(frozen=True)
class StartResult:
    attempt_id: str
    launch: PinnedLaunch | None
    held: service_policy.StartDecision | None = None
    origin: attempt_origin.OriginProgress | None = None
    opencode: bool = False


@dataclass(frozen=True)
class PreparedOrigin:
    start: attempt_origin.OriginStart
    argv: tuple[str, ...]
    observe: ObserveOrigin


def opening(handle: str) -> str:
    return (
        f"Your assigned Callboard handle is {handle}.\n"
        "First, join Callboard under it if you have not joined yet, then end this turn and do "
        "nothing else. A startup check comes as the next message and can only reach you between "
        "turns. Answer it as instructed. If the answer command reports ready, begin the work "
        "below. Otherwise end your turn again and wait until you are told the check is done.\n"
    )


def wrapper_args(
    request: Request,
    profile: Engine,
    role: Path,
    *,
    job: JobLink | None = None,
) -> tuple[tuple[str, ...], str]:
    if (
        not role.is_absolute()
        or not valid_name(role.stem)
        or not role.is_file()
        or role.is_symlink()
    ):
        raise ValueError("expected an absolute task role file named for the spore")
    if not all(
        value.strip() and value.isprintable() and not value.startswith("-")
        for value in (profile.model, profile.effort)
    ):
        raise ValueError("invalid dispatch launcher profile")
    args = (f"fleet-{profile.harness}", profile.model, profile.effort, str(role))
    if profile.harness == "opencode":
        if job is not None:
            raise ValueError("job attempts cannot use the opencode harness")
        return args, (
            f"Your assigned Callboard handle is {role.stem}. "
            "The dispatcher joins Callboard for this session. End this turn and wait for "
            "the startup check from Bellhop. Run the exact slimemold spore answer command "
            "in that message. If it reports ready, read the brief in its output and begin. "
            "If it reports waiting, end this turn and repeat the same command when the "
            "dispatcher confirms startup."
        )
    if job is not None:
        lines = [
            opening(role.stem),
            f"Job {job.job} (run {job.run_id}):",
            request.brief.rstrip(),
        ]
        if job.last_result_path is not None:
            lines.append(f"Last result file: {job.last_result_path}")
        if job.input_path is not None:
            lines.append(f"Trigger input file: {job.input_path}")
        lines.append(
            "Write your result to a file outside the git checkout "
            "(for example under ${TMPDIR:-/tmp}) "
            "and run `slimemold job finish --result <file>` "
            "(or add `--failed` if the job failed)."
        )
        return args, "\n".join(lines)
    message = (
        f"{opening(role.stem)}\n"
        f"Task {request.project}/{request.task} from {request.lead}:\n{request.brief}"
    )
    return args, message


def plan(  # noqa: PLR0913
    request: Request,
    attempt_id: str,
    profile: Engine,
    role: Path,
    runtime: Path,
    *,
    claude_mcp_config: Path | None = None,
    job: JobLink | None = None,
    opencode_cwd: Path | None = None,
) -> LaunchPlan:
    if profile.harness not in ("codex", "pi", "claude", "opencode"):
        raise ValueError("invalid dispatch launcher profile")
    args, message = wrapper_args(request, profile, role, job=job)
    if profile.harness == "opencode":
        if role.stem != f"spore-{attempt_id}" or opencode_cwd is None:
            raise ValueError("expected an OpenCode spore role and working directory")
        terminal = (
            *args,
            "--session",
            opencode_session(attempt_id),
            "--cwd",
            str(opencode_cwd),
            "--",
            message,
        )
        return LaunchPlan((), terminal, None, Kind.OPENCODE)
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


def _stop_unrecorded(child: subprocess.Popen[bytes]) -> None:
    with suppress(OSError):
        child.terminate()
    with suppress(OSError, subprocess.TimeoutExpired):
        child.wait(timeout=2)


def record_root(directory: Path, attempt_id: str, role: Kind, root: Generation) -> None:
    with transaction(directory, initialize=False) as db:
        failed_start.require_not_unpinned_retired(db, attempt_id)
        db.execute(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            (attempt_id, role, root.pid, root.started_at),
        )


def _record_spawned_root(
    directory: Path, attempt_id: str, role: Kind, child: subprocess.Popen[bytes]
) -> Generation | None:
    root = generation(child)
    if root is None:
        return None
    try:
        record_root(directory, attempt_id, role, root)
    except ValueError:
        _stop_unrecorded(child)
        return None
    return root


def launch_roots(
    directory: Path, attempt_id: str, launcher: FleetLauncher, launch: LaunchPlan
) -> dict[Kind, Generation]:
    roots: dict[Kind, Generation] = {}
    if launch.terminal_role == Kind.OPENCODE:
        launcher.spawn(launch.terminal)
        return roots
    if launch.socket is not None:
        server = launcher.spawn(launch.server)
        host = _record_spawned_root(directory, attempt_id, Kind.CODEX_SERVER, server)
        if host is None:
            return roots
        roots[Kind.CODEX_SERVER] = host
        deadline = time.monotonic() + 15
        while not launch.socket.is_socket():
            if server.poll() is not None or time.monotonic() >= deadline:
                return roots
            time.sleep(0.05)
        if server.poll() is not None:
            return roots
    terminal = _record_spawned_root(
        directory, attempt_id, launch.terminal_role, launcher.spawn(launch.terminal)
    )
    if terminal is not None:
        roots[launch.terminal_role] = terminal
    return roots


def sandbox_wrappers(directory: Path, attempt: str) -> tuple[Generation, ...]:
    with transaction(directory, initialize=False, read_only=True) as db:
        return spore_sandbox.wrapper_generations(db, attempt)


def reconcile(  # noqa: PLR0913
    directory: Path,
    attempt_id: str,
    agent: str,
    harness: str,
    roots: Mapping[Kind, Generation],
    *,
    sandboxed: bool = False,
) -> PinnedLaunch | None:
    roles = dispatch_roles(harness)
    table = processes() if roots.keys() == roles else None
    if table is None or not all(root.live(table) for root in roots.values()):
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
            if sandboxed and record.owner not in sandbox_wrappers(directory, attempt_id):
                record_start_failure(
                    directory, attempt_id, "the sandbox command must exec the harness in place"
                )
                return None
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


@dataclass(frozen=True)
class StartupProgress:
    attempt_id: str
    status: service_policy.StartDecision | Readiness
    notice_failed: bool = False
    retain_failed: str | None = None


def saved_deadline(directory: Path, receipt: str) -> int | None:
    with (
        suppress(ValueError, sqlite3.Error),
        transaction(directory, initialize=False, read_only=True) as db,
    ):
        if not table_exists(db, "attempts"):
            return None
        row = db.execute("SELECT attempt_id FROM attempts WHERE receipt=?", (receipt,)).fetchone()
        if row is None:
            return None
        attempt_id = row[0]
        exchange = saved_exchange(db, attempt_id)
        if exchange is not None:
            return exchange.deadline
        if table_exists(db, "attempt_receipt_deadlines"):
            found = db.execute(
                "SELECT deadline FROM attempt_receipt_deadlines WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if found is not None:
                return int(found[0])
        origin = attempt_origin.stored(db, attempt_id)
        return origin.deadline if origin is not None else None
    return None


def advance_startup(  # noqa: PLR0913
    directory: Path,
    receipt: str,
    launcher: LauncherSource,
    call: Call,
    *,
    deadline: int,
    lead: str | None = None,
    origin_call: attempt_observed.Call,
) -> StartupProgress:
    if type(deadline) is not int or deadline <= 0:
        raise ValueError("expected a positive readiness deadline")
    start = start_for_readiness(directory, receipt, launcher, deadline=deadline, lead=lead)
    if start.held is not None:
        return StartupProgress(start.attempt_id, start.held)
    if start.origin is not None:
        status = observed_readiness(directory, start.attempt_id, start.origin, origin_call)
    else:
        status = check_readiness(directory, start.attempt_id, deadline, call)
    if status.state == "failed":
        if start.launch is None and (start.origin is None or start.origin.process is None):
            note = read_process_list_note(directory, start.attempt_id)
            if note is not None:
                status = replace(status, detail=f"{status.detail}. {note}")
        if not start.opencode:
            status = recover_failed_checkout(directory, start.attempt_id, status)
    notice_failed = False
    retain_failed: str | None = None
    if status.state == "ready" and status.session is not None:
        notice_failed = not attempt_start_notice.send_start_notice(
            directory,
            start.attempt_id,
            status.session,
            origin=start.origin is not None,
            call=call,
            origin_call=origin_call,
        )
        retain_failed = attempt_retain.retain_session(
            directory,
            start.attempt_id,
            status.session,
            origin=start.origin is not None,
            call=call,
            origin_call=origin_call,
        )
    return StartupProgress(
        start.attempt_id, status, notice_failed=notice_failed, retain_failed=retain_failed
    )


def failed_generations(directory: Path, attempt: str) -> set[Generation]:
    with transaction(directory, initialize=False, read_only=True) as db:
        known = set(spore_sandbox.wrapper_generations(db, attempt))
        if table_exists(db, "attempt_roots"):
            known.update(
                Generation(pid, birth)
                for pid, birth in db.execute(
                    "SELECT pid, started_at FROM attempt_roots WHERE attempt_id=?", (attempt,)
                )
            )
        if has_ownership_tables(db) and (pinned := stored(db, attempt)) is not None:
            known.update(Generation(pin.pid, pin.started_at) for pin in pinned.processes)
        if (terminal := attempt_origin.saved_terminal(db, attempt)) is not None:
            known.update(
                (
                    Generation(terminal.server, terminal.server_birth_us // 1_000_000),
                    terminal.pane.process.generation(),
                    terminal.native.generation(),
                )
            )
    return known


def startup_has_exited(directory: Path, attempt: str, checkout: Path) -> bool:
    probe = shutil.which("lsof", path="/usr/sbin:/usr/bin:/bin")
    if probe is None:
        raise ValueError("could not check working directories of failed startup processes")
    deadline = time.monotonic() + 2
    expected = os.fsencode(checkout)
    known = failed_generations(directory, attempt)
    while True:
        table = startup_processes(processes, time.time() + 2 * PROCESS_TIMEOUT)
        if not any(root.live(table) for root in known):
            report = subprocess.run(
                [probe, "-nP", "-d", "cwd", "-Fn"],
                cwd=directory,
                env={"PATH": os.defpath, "LC_ALL": "C"},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
                timeout=2,
            )
            paths = [line[1:] for line in report.stdout.splitlines() if line.startswith(b"n")]
            if paths and not any(
                path == expected or path.startswith(expected + b"/") for path in paths
            ):
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _cleanup_error_detail(exc: Exception) -> str:
    match exc:
        case subprocess.TimeoutExpired(timeout=limit, cmd=cmd):
            name = (
                Path(os.fsdecode(cmd[0])).name
                if isinstance(cmd, (list, tuple)) and cmd
                else "command"
            )
            return f"{name} timed out after {limit:.3g} seconds"
        case subprocess.CalledProcessError(returncode=status, cmd=cmd):
            name = (
                Path(os.fsdecode(cmd[0])).name
                if isinstance(cmd, (list, tuple)) and cmd
                else "command"
            )
            return f"{name} exited with status {status}"
        case OSError(errno=number):
            code = errno.errorcode.get(number) if number is not None else None
            return f"{type(exc).__name__} ({code})" if code else type(exc).__name__
        case ValueError():
            return str(exc)
        case _:
            return type(exc).__name__


def recover_failed_checkout(directory: Path, attempt: str, status: Readiness) -> Readiness:
    alive, live_detail, excerpt = failed_start.describe_live_state(directory, attempt, os.environ)
    base = status.detail
    if alive is True and base in (spore_sandbox.REFUSAL, spore_sandbox.STILL_RUNNING):
        base = f"launch did not finish starting before the harness joined; {live_detail}"
        details = [base]
    else:
        details = [base]
        if live_detail is not None:
            details.append(live_detail)
    if excerpt is not None:
        details.append(f"terminal shows: {excerpt}")
    try:
        checkout = spore_checkout.cleanup(
            directory,
            attempt,
            os.environ,
            exited=lambda path: startup_has_exited(directory, attempt, path),
        )
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
        details.append(f"could not check or remove checkout: {_cleanup_error_detail(exc)}")
        return replace(status, detail=". ".join(details))
    if checkout is None:
        return replace(status, detail=". ".join(details))
    if line := spore_diagnostics.diagnostic(directory, attempt):
        details.append(line)
    if checkout["state"] == "retained":
        details.append(checkout["detail"])
    return replace(status, detail=". ".join(details))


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
    if progress.exchange.failure == Failure.DEADLINE and progress.wrong_reply:
        detail = f"{detail}: incorrect startup reply"
    return Readiness(progress.state, detail, None)


def readiness_deadline(
    db: sqlite3.Connection,
    attempt: str,
    deadline: int,
    *,
    marked: bool,
    opencode_cwd: Path | None = None,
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
    if existing is not None and opencode_cwd is not None:
        raise ValueError("the attempt already has a different startup reservation")
    exchange = existing or create_exchange(db, attempt, deadline, opencode_cwd=opencode_cwd)
    if time.time() >= exchange.deadline:
        return StartResult(attempt, None)
    return exchange.deadline


def start_for_readiness(
    directory: Path,
    receipt: str,
    source: LauncherSource,
    *,
    deadline: int,
    lead: str | None = None,
) -> StartResult:
    attempt_id = begin_attempt(directory, receipt, lead=lead).id
    pending = _try_start(directory, receipt, attempt_id, None, deadline)
    if isinstance(pending, StartResult):
        return pending
    launcher = source(pending, attempt_id)
    prepared = _try_start(directory, receipt, attempt_id, launcher, deadline)
    if isinstance(prepared, StartResult):
        return prepared
    start = prepared.start
    observed = None
    if time.time() < start.deadline:
        observed = prepared.observe(prepared.argv, start.environment(directory), start.deadline)
    if launcher.sandboxed and observed is None:
        progress = attempt_origin.remember(
            directory, attempt_id, None, failure=spore_sandbox.REFUSAL
        )
    else:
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
) -> None:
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


def request_for(
    db: sqlite3.Connection,
    receipt: str,
    *,
    is_job: bool | None = None,
    job_fields: dispatch_records.JobFields | None = None,
) -> Request:
    row = db.execute(
        "SELECT project,task,lead,profile,brief FROM requests WHERE receipt=?", (receipt,)
    ).fetchone()
    if row is None:
        raise ValueError("unknown dispatch receipt")
    project, task, lead, profile, brief = row
    directory = dispatch_records.directory_for_connection(db)
    if directory is not None:
        dispatch_records.ensure_backfilled(directory)
        dispatch_records.verify_request(
            directory,
            receipt,
            project=project,
            task=task,
            lead=lead,
            profile=profile,
            brief=brief,
            is_job=is_job,
            job_fields=job_fields,
        )
    return Request(project, task, lead, profile, brief)


def _record_sandbox_failure(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    harness: str,
    roots: Mapping[Kind, Generation],
    *,
    spawned: bool,
    deadline: int,
) -> None:
    wrappers = sandbox_wrappers(directory, attempt)
    try:
        table = processes() if (roots or wrappers) else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        if (spawned and roots.keys() != dispatch_roles(harness)) or time.time() >= deadline:
            record_start_failure(
                directory,
                attempt,
                "could not verify whether the launch process is still running",
            )
        return
    live_roots = any(root.live(table) for root in roots.values())
    live_wrappers = any(wrapper.live(table) for wrapper in wrappers)
    exited_roots = [role for role, root in roots.items() if not root.live(table)]
    if (
        (spawned and roots.keys() != dispatch_roles(harness))
        or exited_roots
        or time.time() >= deadline
    ):
        if live_roots or live_wrappers:
            reason = spore_sandbox.STILL_RUNNING
            if exited_roots:
                gone = ", ".join(sorted(str(role) for role in exited_roots))
                reason = f"{gone} exited before the harness joined; {reason}"
        else:
            reason = spore_sandbox.REFUSAL
        record_start_failure(directory, attempt, reason)


def observe_launch(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    launch: tuple[FleetLauncher, LaunchPlan] | None,
    key: tuple[str, str],
    roots: dict[Kind, Generation],
    *,
    deadline: int,
    sandboxed: bool,
) -> PinnedLaunch | None:
    agent, harness = key
    if launch is not None:
        if time.time() >= deadline:
            return None
        try:
            roots = launch_roots(directory, attempt, *launch)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if harness == "opencode":
                record_start_failure(
                    directory, attempt, "could not start the private OpenCode terminal"
                )
                return None
            if not sandboxed or isinstance(exc, subprocess.SubprocessError):
                raise
            record_start_failure(directory, attempt, spore_sandbox.REFUSAL)
            return None
    if harness == "opencode":
        return None
    record_refusal(directory, attempt, agent, roots)
    pinned = reconcile(directory, attempt, agent, harness, roots, sandboxed=sandboxed)
    if sandboxed and pinned is None:
        _record_sandbox_failure(
            directory,
            attempt,
            harness,
            roots,
            spawned=launch is not None,
            deadline=deadline,
        )
    return pinned


def prepare_origin(  # noqa: PLR0913
    db: sqlite3.Connection,
    directory: Path,
    attempt: str,
    receipt: str,
    launcher: FleetLauncher | None,
    *,
    deadline: int,
    marked: bool,
) -> StartResult | PreparedOrigin:
    if marked or saved_exchange(db, attempt) is not None:
        raise ValueError("attempt already has a legacy startup reservation")
    origin = attempt_origin.stored(db, attempt)
    if origin is not None:
        retirement_record.require_not_retired(db, attempt)
        return StartResult(attempt, None, origin=attempt_origin.resolve(db, directory, origin))
    if dropped(db, attempt):
        raise ValueError("the lead dropped this attempt before startup")
    request = request_for(db, receipt)
    profile = launcher.profiles.get(request.profile) if launcher is not None else None
    if (
        launcher is None
        or profile is None
        or profile.harness != "antigravity"
        or launcher.observe_origin is None
        or launcher.role.stem != f"spore-{attempt}"
        or launcher.origin_app_home is None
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
    attempt_start_notice.record_engine(db, attempt, profile.model, profile.effort)
    return PreparedOrigin(start, (*args, "--", message), launcher.observe_origin)


def _verify_attempt_records(
    db: sqlite3.Connection,
    directory: Path,
    attempt_id: str,
    receipt: str,
    *,
    job_link: JobLink | None,
) -> Request:
    dispatch_records.verify_attempt(directory, attempt_id, receipt)
    job_fields = (
        dispatch_records.JobFields(
            job_link.job, job_link.run_id, job_link.last_result_path, job_link.input_path
        )
        if job_link is not None
        else None
    )
    request = request_for(db, receipt, is_job=job_link is not None, job_fields=job_fields)
    if (saved_checkout := spore_checkout.recorded(db, attempt_id)) is not None and (
        saved_checkout.state != "preparing"
    ):
        dispatch_records.verify_checkout(
            directory,
            attempt_id,
            receipt,
            root=str(saved_checkout.path.parent),
            repository=saved_checkout.repository,
            launcher_digest=saved_checkout.launcher_digest,
            root_identity=saved_checkout.root_identity,
            identity=saved_checkout.identity,
        )
    return request


@overload
def _try_start(
    directory: Path,
    receipt: str,
    attempt_id: str,
    launcher: FleetLauncher,
    deadline: int,
) -> StartResult | PreparedOrigin: ...


@overload
def _try_start(
    directory: Path,
    receipt: str,
    attempt_id: str,
    launcher: None,
    deadline: int,
) -> StartResult | Request: ...


def _try_start(
    directory: Path,
    receipt: str,
    attempt_id: str,
    launcher: FleetLauncher | None,
    deadline: int,
) -> StartResult | PreparedOrigin | Request:
    launch: tuple[FleetLauncher, LaunchPlan] | None = None
    roots: dict[Kind, Generation] = {}
    dispatch_records.ensure_backfilled(directory)
    with transaction(directory, initialize=False) as db:
        require_attempt(db, attempt_id)
        job_link = job_links.link_for_attempt(db, attempt_id)
        request_checked = _verify_attempt_records(
            db, directory, attempt_id, receipt, job_link=job_link
        )
        existing = stored(db, attempt_id) if has_ownership_tables(db) else None
        if attempt_origin.stored(db, attempt_id) is not None or (
            launcher is not None and launcher.observe_origin is not None
        ):
            if job_link is not None:
                raise ValueError("job attempts cannot use the antigravity harness")
            marked = recorded_start(db, attempt_id, initialize=False) is not None
            return prepare_origin(
                db,
                directory,
                attempt_id,
                receipt,
                launcher,
                deadline=deadline,
                marked=marked or existing is not None,
            )
        if existing:
            load_exchange(db, attempt_id, None)
            return StartResult(attempt_id, existing, opencode=existing.key[1] == "opencode")
        if attempt_opencode.stored(db, attempt_id) is not None:
            load_exchange(db, attempt_id, None)
            return StartResult(attempt_id, None, opencode=True)
        row = recorded_start(db, attempt_id)
        if row is None and dropped(db, attempt_id):
            raise ValueError("the lead dropped this attempt before startup")
        saved_deadline = readiness_deadline(
            db,
            attempt_id,
            deadline,
            marked=row is not None,
            opencode_cwd=launcher.opencode_cwd if launcher is not None else None,
        )
        if isinstance(saved_deadline, StartResult):
            return saved_deadline
        if row is None:
            request = request_checked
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
                job=job_link,
                opencode_cwd=launcher.opencode_cwd,
            )
            launch = (launcher, launch_plan)
            agent, harness = launcher.role.stem, profile.harness
            if harness != "opencode":
                if launcher.opencode_cwd is not None:
                    raise ValueError("unexpected OpenCode working directory for another harness")
                token = attempt_id[:8] if harness == "codex" else attempt_id
                db.execute(
                    "INSERT INTO attempt_starts VALUES (?,?,?,?)",
                    (attempt_id, agent, harness, token),
                )
                failed_start.mark(db, attempt_id, harness)
            attempt_start_notice.record_engine(db, attempt_id, profile.model, profile.effort)
        else:
            agent, harness = row
            roots = {
                Kind(kind): Generation(pid, at)
                for kind, pid, at in db.execute(
                    "SELECT role, pid, started_at FROM attempt_roots WHERE attempt_id=?",
                    (attempt_id,),
                )
            }
        sandboxed = spore_checkout.recorded(db, attempt_id) is not None
    pinned = observe_launch(
        directory,
        attempt_id,
        launch,
        (agent, harness),
        roots,
        deadline=saved_deadline,
        sandboxed=sandboxed,
    )
    return StartResult(attempt_id, pinned, opencode=harness == "opencode")
