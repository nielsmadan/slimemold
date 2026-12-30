import json
import math
import os
import re
import socket
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from slimemold.runtime.events import printable
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.launch_records import (
    check_directory,
    clock_directory,
    session_id,
    state_home,
)
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import (
    READ_ERRORS,
    STARTUP_GRACE,
    FileVersion,
    Generation,
    native_home,
    positive_int,
)
from slimemold.runtime.self_exit import Process, ancestors, processes
from slimemold.sessions import attached_records, fork_start
from slimemold.sessions.attached_records import AttachedRecord, LoadedRecord, PaneProof
from slimemold.sessions.fork_pane import ForkRecord, read_record
from slimemold.sessions.fork_start import ForkPane
from slimemold.sessions.launch_retention import SCAN_LIMIT
from slimemold.sessions.launcher import fork_ready_path
from slimemold.spores.attempt_origin import unique_fields

SIDE_DIRECTORY = "side-sessions"
SIDE_META = ".side"
SIDE_META_KEYS = frozenset({"schema_version", "agent", "name", "harness", "topic", "started_at"})
FORK_FILE = re.compile(
    r"([0-9a-f]{32})\.([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.json"
)
SOURCE_BYTES = 1024 * 1024

type Reported = Mapping[tuple[str, str], Sequence[Mapping[str, object]]]
type Reporter = Callable[[], tuple[Reported, list[str], bool]]


@dataclass(frozen=True)
class SideMeta:
    agent: str
    name: str
    harness: str
    topic: str | None
    started_at: float


@dataclass(frozen=True)
class LiveSide:
    meta: SideMeta
    record: ForkRecord
    pane: ForkPane


def side_directory(env: Mapping[str, str]) -> Path | None:
    root = state_home(env)
    return None if root is None else clock_directory(root) / SIDE_DIRECTORY


def side_file_paths(directory: Path, name: str) -> tuple[Path, Path, Path, Path]:
    if not valid_name(name):
        raise ValueError(f"invalid side session name: {name!r}")
    notice = directory / f"{name}.notice.md"
    return (
        directory / f"{name}.json",
        directory / f"{name}{SIDE_META}",
        notice,
        fork_ready_path(notice),
    )


def read_side_meta(path: Path) -> SideMeta | None:
    raw = read_file(path, 8192, private=True)
    if raw is None:
        return None
    data = json.loads(raw, object_pairs_hook=unique_fields)
    match data:
        case {
            "schema_version": 1,
            "agent": str(agent),
            "name": str(name),
            "harness": str(harness),
            "topic": str() | None as topic,
            "started_at": int() | float() as started_at,
        } if (
            set(data) == SIDE_META_KEYS
            and type(data["schema_version"]) is int
            and valid_name(agent)
            and valid_name(name)
            and name == path.stem
            and harness in fork_start.LAUNCHER_HARNESSES
            and type(started_at) in (int, float)
            and math.isfinite(started_at)
        ):
            return SideMeta(agent, name, harness, topic, float(started_at))
        case _:
            raise ValueError("not a usable side session metadata file")


def remove_side_files(directory: Path, name: str) -> None:
    for path in side_file_paths(directory, name):
        with suppress(OSError):
            path.unlink(missing_ok=True)


def _probe_side(
    path: Path, env: Mapping[str, str], expected_name: str | None = None
) -> tuple[LiveSide | None, str | None]:
    meta = read_side_meta(path)
    if meta is None or (expected_name is not None and meta.name != expected_name):
        return None, None
    record = read_record(path.with_suffix(".json"))
    pane = None if record is None else fork_start.pane_of(record, env, release=False)
    if record is None or pane is None:
        return None, meta.name
    return (None if pane.dead else LiveSide(meta, record, pane)), None


def prune_stale_sides(directory: Path, env: Mapping[str, str]) -> None:
    for path in sorted(directory.glob(f"*{SIDE_META}")):
        try:
            _, gone_name = _probe_side(path, env)
        except (*fork_start.RECORD_ERRORS, subprocess.SubprocessError):
            continue
        if gone_name is not None:
            remove_side_files(directory, gone_name)


def live_side_sessions(
    env: Mapping[str, str], *, agents: Collection[str] | None = None
) -> tuple[list[LiveSide], list[str]]:
    directory = side_directory(env)
    if directory is None or not directory.exists():
        return [], []
    try:
        check_directory(directory)
        files = sorted(directory.glob(f"*{SIDE_META}"))
    except (OSError, ValueError) as exc:
        return [], [f"side sessions unavailable: {exc}"]
    live, problems = [], []
    for path in files:
        try:
            found, _ = _probe_side(path, env)
        except (*fork_start.RECORD_ERRORS, subprocess.SubprocessError) as exc:
            problems.append(f"side session {path.stem} unavailable: {exc}")
            continue
        if found is not None and (agents is None or found.meta.agent in agents):
            live.append(found)
    return live, problems


def find_live_side(name: str, env: Mapping[str, str]) -> LiveSide | None:
    directory = side_directory(env) if valid_name(name) else None
    path = directory / f"{name}{SIDE_META}" if directory is not None else None
    if directory is None or path is None or not path.exists():
        return None
    check_directory(directory)
    return _probe_side(path, env, expected_name=name)[0]


def pane_of_proof(proof: PaneProof, env: Mapping[str, str]) -> ForkPane | None:
    server = fork_start.running_server(Path(proof.socket), env)
    if server is None or (proof.socket_file, proof.server) != (server.file, server.identity):
        return None
    panes = server.marked_panes(proof.mark)
    if len(panes) > 1:
        raise ValueError("more than one pane carries the session's mark")
    return panes[0] if panes else None


def _local_report(record: Mapping[str, object], process: Mapping[str, object], host: str) -> bool:
    label = record.get("remoteHost")
    if label is None:
        return "remoteHost" in record
    if not isinstance(label, str):
        return False
    user, _, remote = label.rpartition("@")
    short = host.partition(".")[0]
    proc_host = process.get("host")
    return bool(
        user
        and label.isprintable()
        and short.lower() not in ("", "localhost")
        and remote == short
        and isinstance(proc_host, str)
        and proc_host == host
    )


def reported_generation(record: Mapping[str, object]) -> Generation | None:
    process = record.get("process")
    if not isinstance(process, dict):
        return None
    started_raw = process.get("startedAt")
    if not isinstance(started_raw, str):
        return None
    try:
        started = datetime.fromisoformat(started_raw)
        if started.tzinfo is None:
            return None
        return Generation(positive_int(process.get("pid")), positive_int(int(started.timestamp())))
    except (OverflowError, TypeError, ValueError):
        return None


def codex_processes(table: Mapping[int, Process]) -> set[Generation]:
    named = {
        pid: Path(item.executable).name
        for pid, item in table.items()
        if Path(item.executable).name.startswith("codex")
    }
    return {
        Generation(pid, int(table[pid].start.timestamp()))
        for pid, name in named.items()
        if name == "codex" or table[pid].parent not in named
    }


# hooklinesinker drops the record of an idle Codex app-server session after a day, without a problem.
def stray_codex(
    table: Mapping[int, Process],
    reported: Reported,
    recorded: Collection[Generation],
) -> int:
    listed = {
        reported_generation(record)
        for (harness, _), records in reported.items()
        if harness == "codex"
        for record in records
    }
    return len(codex_processes(table) - listed - set(recorded))


def _tmux_matches(record: Mapping[str, object], proof: PaneProof, pane: ForkPane) -> bool:
    reported = record.get("tmux")
    if not isinstance(reported, dict):
        return False
    sock, pane_id, name = reported.get("socket"), reported.get("pane"), reported.get("sessionName")
    if not (
        isinstance(sock, str)
        and sock
        and sock.isprintable()
        and "\0" not in sock
        and Path(sock).is_absolute()
        and isinstance(pane_id, str)
    ):
        return False
    return (
        os.path.realpath(sock) == os.path.realpath(proof.socket)
        and pane_id == pane.pane
        and name in (None, pane.session)
    )


@dataclass(frozen=True)
class _ProofTarget:
    harness: str
    proof: PaneProof
    pane: ForkPane
    table: Mapping[int, Process]
    host: str
    pinned: Generation | None


def _proved_generation(
    rec: Mapping[str, object], rep_session: str, target: _ProofTarget
) -> Generation | None:
    rec_session = rec.get("session")
    process = rec.get("process")
    if (
        type(rec.get("protocol")) is not int
        or rec.get("protocol") != 1
        or rec.get("agent") != target.harness
        or rec.get("running") is not True
        or not isinstance(rec_session, dict)
        or rec_session.get("id") != rep_session
        or not isinstance(process, dict)
        or not _local_report(rec, process, target.host)
        or not _tmux_matches(rec, target.proof, target.pane)
    ):
        return None
    gen = reported_generation(rec)
    if gen is None or not gen.live(target.table):
        return None
    try:
        chain = ancestors(gen.pid, target.table)
    except ValueError:
        return None
    if target.pane.root not in chain:
        return None
    if target.pinned is not None and gen != target.pinned and target.pinned.pid not in chain:
        return None
    return gen


def prove_session_id(  # noqa: PLR0913
    harness: str,
    proof: PaneProof,
    pane: ForkPane,
    reported: Reported,
    table: Mapping[int, Process],
    *,
    hostname: str | None = None,
    pinned: Generation | None = None,
) -> tuple[str | None, Generation | None]:
    if pinned is not None and not pinned.live(table):
        return None, None
    target = _ProofTarget(
        harness, proof, pane, table, socket.gethostname() if hostname is None else hostname, pinned
    )
    matches: list[tuple[str, Generation]] = []
    for (rep_harness, rep_session), records in reported.items():
        if rep_harness != harness:
            continue
        sid = session_id(rep_session)
        if sid is None:
            continue
        for rec in records:
            gen = _proved_generation(rec, rep_session, target)
            if gen is not None:
                matches.append((sid, gen))
    sids = {sid for sid, _ in matches}
    if len(sids) != 1:
        return None, None
    [sid] = sids
    gens = {gen for _, gen in matches}
    chosen = next(iter(gens)) if len(gens) == 1 else pinned
    return sid, chosen


def _read_fork_source(path: Path) -> tuple[str, int] | None:
    raw = read_file(path, SOURCE_BYTES, private=True)
    if raw is None:
        return None
    data = json.loads(raw, object_pairs_hook=unique_fields)
    match data:
        case {
            "schema_version": 1,
            "agent": str(agent),
            "made": int() | float() as made,
        } if (
            type(data["schema_version"]) is int
            and agent.strip()
            and agent.isprintable()
            and len(agent) <= attached_records.AGENT_CHARS
            and type(made) in (int, float)
            and math.isfinite(made)
            and made >= 1
        ):
            return agent, int(made)
        case _:
            raise ValueError("not a usable fork source")


def list_fork_files(clock: Path) -> tuple[list[Path], list[str]]:
    directory = clock / fork_start.DIRECTORY
    if not os.path.lexists(directory):
        return [], []
    try:
        check_directory(directory)
        files = sorted(
            path for path in directory.glob("*.json") if path.name != fork_start.COUNTERS_FILE
        )
    except (OSError, ValueError) as exc:
        return [], [f"fork records unavailable: {printable(exc)}"]
    if len(files) > SCAN_LIMIT:
        return [], [f"fork records unavailable: more than {SCAN_LIMIT} files"]
    return files, []


def list_side_files(clock: Path) -> tuple[list[Path], list[str]]:
    directory = clock / SIDE_DIRECTORY
    if not os.path.lexists(directory):
        return [], []
    try:
        check_directory(directory)
        files = sorted(directory.glob(f"*{SIDE_META}"))
    except (OSError, ValueError) as exc:
        return [], [f"side session records unavailable: {printable(exc)}"]
    if len(files) > SCAN_LIMIT:
        return [], [f"side session records unavailable: more than {SCAN_LIMIT} files"]
    return files, []


def _legacy_fork_name(
    record: ForkRecord, operation: str, proof: PaneProof, env: Mapping[str, str] | None
) -> str:
    visible = fork_start.fork_name_from_record(record)
    if (
        visible is not None
        and visible.strip()
        and visible.isprintable()
        and len(visible) <= attached_records.NAME_CHARS
    ):
        return visible
    if env is not None:
        with suppress(*READ_ERRORS, subprocess.SubprocessError):
            pane = pane_of_proof(proof, env)
            if (
                pane is not None
                and pane.session.strip()
                and pane.session.isprintable()
                and len(pane.session) <= attached_records.NAME_CHARS
            ):
                return pane.session
    return f"fork-{operation}"


def legacy_forks(
    clock: Path,
    covered_ids: Collection[str],
    *,
    files: Sequence[Path] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[list[tuple[AttachedRecord, Path]], list[str]]:
    if files is None:
        listed, errors = list_fork_files(clock)
        if errors:
            return [], errors
    else:
        listed = list(files)
    found: list[tuple[AttachedRecord, Path]] = []
    problems: list[str] = []
    for path in listed:
        matched = FORK_FILE.fullmatch(path.name)
        if matched is None:
            continue
        operation, raw_session = matched[1], matched[2]
        if operation in covered_ids or os.path.lexists(path.with_suffix(".recorded")):
            continue
        try:
            if str(UUID(raw_session)) != raw_session:
                raise ValueError("invalid fork session id")
            record = read_record(path)
            if record is None:
                continue
            harness = attached_records.HOME_VAR_HARNESS.get(record.pane.home_variable)
            if harness is None:
                raise ValueError("unsupported fork harness")
            source = _read_fork_source(path.with_suffix(".source"))
            if source is None:
                problems.append(f"fork {operation} ({raw_session}): missing source agent metadata")
                continue
            agent, made = source
            home = native_home(record.pane.home)
            proof = attached_records.make_pane_proof(
                record.socket, record.socket_file, record.server, record.mark
            )
            found.append(
                (
                    AttachedRecord(
                        record_id=operation,
                        kind="fork",
                        agent=agent,
                        name=_legacy_fork_name(record, operation, proof, env),
                        harness=harness,
                        session_id=raw_session,
                        home=home,
                        started_at=made,
                        pane=proof,
                        process=None,
                        ended_at=None,
                    ),
                    path,
                )
            )
        except READ_ERRORS as exc:
            problems.append(f"fork record {printable(path.name)}: {printable(exc)}")
    return found, problems


def legacy_sides(  # noqa: PLR0913
    clock: Path,
    covered_marks: Collection[str],
    env: Mapping[str, str],
    table: Mapping[int, Process] | None,
    reported: Reported,
    *,
    complete: bool = True,
    files: Sequence[Path] | None = None,
    pane_lookup: Callable[[ForkRecord, Mapping[str, str]], ForkPane | None] | None = None,
) -> tuple[list[AttachedRecord], list[str]]:
    if files is None:
        listed, errors = list_side_files(clock)
        if errors:
            return [], errors
    else:
        listed = list(files)
    found: list[AttachedRecord] = []
    problems: list[str] = []
    for path in listed:
        try:
            meta = read_side_meta(path)
            if meta is None:
                continue
            record = read_record(path.with_suffix(".json"))
            if record is None:
                problems.append(
                    f"side session {printable(meta.name)}: ended without a recorded session ID"
                )
                continue
            if record.mark in covered_marks:
                continue
            pane = (
                pane_lookup(record, env)
                if pane_lookup is not None
                else fork_start.pane_of(record, env, release=False)
            )
            if pane is None or pane.dead:
                problems.append(
                    f"side session {printable(meta.name)}: ended without a recorded session ID"
                )
                continue
            proof = attached_records.make_pane_proof(
                record.socket, record.socket_file, record.server, record.mark
            )
            if table is None or not complete:
                problems.append(
                    f"side session {printable(meta.name)}: its session ID could not be proved"
                )
                continue
            sid, gen = prove_session_id(meta.harness, proof, pane, reported, table)
            if sid is None:
                problems.append(
                    f"side session {printable(meta.name)}: its session ID could not be proved while running"
                )
                continue
            found.append(
                AttachedRecord(
                    record_id=record.mark,
                    kind="side",
                    agent=meta.agent,
                    name=meta.name,
                    harness=meta.harness,
                    session_id=sid,
                    home=native_home(record.pane.home),
                    started_at=max(1, int(meta.started_at)),
                    pane=proof,
                    process=gen,
                    ended_at=None,
                )
            )
        except (*READ_ERRORS, subprocess.SubprocessError) as exc:
            problems.append(f"side session {printable(path.stem)}: {printable(exc)}")
    return found, problems


@dataclass(frozen=True)
class _ReconcileContext:
    clock: Path
    env: Mapping[str, str]
    now: int
    table: Mapping[int, Process] | None
    reported: Reported
    complete: bool
    strays: int


def _adopt_legacy(
    ctx: _ReconcileContext,
    loaded: list[LoadedRecord],
    errors: list[str],
    *,
    side_files: Sequence[Path],
    fork_files: Sequence[Path],
) -> None:
    covered_ids = {item.record.record_id for item in loaded}
    covered_marks = {item.record.pane.mark for item in loaded if item.record.pane is not None}
    if ctx.complete:
        adopted_sides, _ = legacy_sides(
            ctx.clock,
            covered_marks,
            ctx.env,
            ctx.table,
            ctx.reported,
            complete=ctx.complete,
            files=side_files,
        )
        for rec in adopted_sides:
            try:
                actual, ver, created = attached_records.write_if_missing(ctx.clock, rec)
                if created:
                    loaded.append(
                        LoadedRecord(
                            attached_records.record_path(ctx.clock, actual.record_id), ver, actual
                        )
                    )
                    covered_ids.add(actual.record_id)
            except READ_ERRORS as exc:
                errors.append(
                    f"could not adopt side session {printable(rec.name)}: {printable(exc)}"
                )
    adopted_forks, _ = legacy_forks(ctx.clock, covered_ids, files=fork_files, env=ctx.env)
    for rec, fork_path in adopted_forks:
        try:
            actual, ver, created = attached_records.write_if_missing(ctx.clock, rec)
            with suppress(OSError, ValueError):
                replace_file(fork_path.with_suffix(".recorded"), "1\n", durable=True)
            if created:
                loaded.append(
                    LoadedRecord(
                        attached_records.record_path(ctx.clock, actual.record_id), ver, actual
                    )
                )
        except READ_ERRORS as exc:
            errors.append(f"could not adopt fork {printable(rec.record_id)}: {printable(exc)}")


def _is_still_running(rec: AttachedRecord, pane: ForkPane | None, ctx: _ReconcileContext) -> bool:
    if pane is not None and not pane.dead:
        return True
    if rec.process is None and ctx.now - rec.started_at < STARTUP_GRACE:
        return True
    if ctx.table is None or not ctx.complete:
        return True
    if rec.process is not None and rec.process.live(ctx.table):
        return True
    if rec.session_id is not None and any(
        row.get("running") is not False
        for row in ctx.reported.get((rec.harness, rec.session_id), ())
    ):
        return True
    return rec.harness == "codex" and bool(ctx.strays)


def prune_ended_side_files(
    clock: Path, rec: AttachedRecord, *, lock_wait: float = fork_start.LOCK_SECONDS
) -> None:
    if rec.kind != "side" or rec.pane is None:
        return
    directory = clock / SIDE_DIRECTORY
    if not os.path.lexists(directory):
        return
    with suppress(*READ_ERRORS):
        check_directory(directory)
        with fork_start.file_lock(directory / "lock", lock_wait):
            current = read_record(directory / f"{rec.name}.json")
            if current is not None and current.mark == rec.pane.mark:
                remove_side_files(directory, rec.name)


def _reconcile_one(item: LoadedRecord, ctx: _ReconcileContext, errors: list[str]) -> None:
    rec = item.record
    if rec.ended_at is not None:
        return
    pane: ForkPane | None = None
    if rec.pane is not None:
        try:
            pane = pane_of_proof(rec.pane, ctx.env)
        except (*READ_ERRORS, subprocess.SubprocessError) as exc:
            errors.append(f"attached session {printable(rec.name)}: {printable(exc)}")
            return
    current = rec
    expected_ver: FileVersion | None = item.file_version
    if (
        ctx.complete
        and current.session_id is None
        and current.pane is not None
        and pane is not None
        and not pane.dead
        and ctx.table is not None
    ):
        sid, gen = prove_session_id(
            current.harness, current.pane, pane, ctx.reported, ctx.table, pinned=current.process
        )
        if sid is not None:
            try:
                updated = attached_records.update_record(item.path, session_id=sid, process=gen)
                if updated is not None:
                    current = updated
                    expected_ver = None
            except READ_ERRORS as exc:
                errors.append(f"attached session {printable(current.name)}: {printable(exc)}")
    if _is_still_running(current, pane, ctx):
        return
    try:
        marked = attached_records.update_record(
            item.path,
            ended_at=ctx.now,
            ended_at_observed=True,
            expected_version=expected_ver,
        )
        if marked is not None and marked.ended_at is not None and pane is None:
            prune_ended_side_files(ctx.clock, marked)
    except READ_ERRORS as exc:
        errors.append(f"attached session {printable(current.name)}: {printable(exc)}")


def _has_uncovered_legacy(
    side_files: Sequence[Path],
    fork_files: Sequence[Path],
    covered_ids: Collection[str],
    covered_marks: Collection[str],
) -> bool:
    for path in side_files:
        try:
            rec = read_record(path.with_suffix(".json"))
        except READ_ERRORS:
            return True
        if rec is None or rec.mark not in covered_marks:
            return True
    for path in fork_files:
        matched = FORK_FILE.fullmatch(path.name)
        if (
            matched is not None
            and matched[1] not in covered_ids
            and not os.path.lexists(path.with_suffix(".recorded"))
        ):
            return True
    return False


def reconcile_attached(
    clock: Path,
    env: Mapping[str, str],
    now: int,
    reporter: Reporter,
    *,
    recorded_codex: Collection[Generation] | Callable[[], Collection[Generation]] = (),
) -> list[str]:
    errors: list[str] = []
    # Snapshot legacy dirs before attached-sessions so concurrent writes (attached -> side/fork) stay covered.
    side_files, side_dir_errors = list_side_files(clock)
    fork_files, fork_dir_errors = list_fork_files(clock)
    errors.extend((*side_dir_errors, *fork_dir_errors))
    loaded, list_problems = attached_records.list_loaded(attached_records.attached_directory(clock))
    errors.extend(list_problems)
    covered_ids = {item.record.record_id for item in loaded}
    covered_marks = {item.record.pane.mark for item in loaded if item.record.pane is not None}
    has_open = any(item.record.ended_at is None for item in loaded)
    if not has_open and not _has_uncovered_legacy(
        side_files, fork_files, covered_ids, covered_marks
    ):
        return errors

    table: Mapping[int, Process] | None = None
    try:
        table = processes()
        if os.getpid() not in table:
            raise ValueError("incomplete process snapshot")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        table = None
        errors.append(f"processes unavailable: {printable(exc)}")
    reported, rep_problems, usable = reporter()
    complete = usable and not rep_problems

    base_ctx = _ReconcileContext(clock, env, now, table, reported, complete, 0)
    _adopt_legacy(base_ctx, loaded, errors, side_files=side_files, fork_files=fork_files)

    extra_codex = recorded_codex() if callable(recorded_codex) else recorded_codex
    codex_pins = set(extra_codex) | {
        item.record.process
        for item in loaded
        if item.record.harness == "codex" and item.record.process is not None
    }
    strays = stray_codex(table, reported, codex_pins) if table is not None else 0
    ctx = _ReconcileContext(clock, env, now, table, reported, complete, strays)
    for item in loaded:
        _reconcile_one(item, ctx, errors)
    return errors
