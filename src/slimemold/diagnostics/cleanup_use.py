import os
import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from slimemold.runtime.bounded_run import BoundedRunError, run_bounded
from slimemold.runtime.events import printable
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, processes
from slimemold.sessions import attached_records, recorded_sessions, terminal
from slimemold.spores import (
    attempt_members,
    attempt_opencode,
    attempt_origin,
    attempt_retire,
    failed_start,
    retirement_record,
)
from slimemold.spores.attempt_snapshot import retirement_state, snapshot_query, start_evidence
from slimemold.spores.dispatch import NAME, checked_id, table_exists
from slimemold.spores.spore_checkout import opened_directory, recorded

LSOF = "/usr/sbin/lsof"
LSOF_SECONDS = 60
MAX_LSOF = 256 * 1024 * 1024

type Table = Callable[[], Mapping[int, Process]]
type Reporter = Callable[[], tuple[recorded_sessions.Reported, list[str], bool]]


class Unknown(ValueError):
    pass


@dataclass(frozen=True)
class OpenAttempt:
    task: str
    brief: str
    checkout: str | None


@dataclass(frozen=True)
class InUse:
    open_paths: Mapping[str, str]
    session_paths: tuple[str, ...]
    attempts: tuple[OpenAttempt, ...]
    path_links: tuple[str, ...]


@dataclass(frozen=True)
class Place:
    path: Path
    home: Path
    root: Path | None = None
    part_of_folder: bool = False

    @property
    def around(self) -> tuple[Path, ...]:
        root = self.root
        if root is None:
            return ()
        return tuple(at for at in self.path.parents if at != root and at.is_relative_to(root))


def supported(path: Path) -> bool:
    # lsof escapes any other character, so an open file below such a path would not be recognised.
    text = str(path)
    return text.isascii() and text.isprintable() and "\\" not in text


def within(name: str, root: str) -> bool:
    # A Mac's filesystem ignores case, so two spellings may name the same folder.
    name, root = name.casefold(), root.casefold()
    return name == root or name.startswith(f"{root}/")


@dataclass(frozen=True)
class Listed:
    pids: frozenset[int]
    names: dict[str, str]
    own: frozenset[str]


def parse_lsof(raw: bytes, me: int) -> Listed:
    pids: set[int] = set()
    names: dict[str, str] = {}
    own: set[str] = set()
    command, pid = "", 0
    for line in raw.split(b"\n"):
        if line.startswith(b"p") and line[1:].isdigit():
            pid = int(line[1:])
            pids.add(pid)
        elif line.startswith(b"c"):
            command = line[1:].decode("utf-8", "replace")
        elif line.startswith(b"n/") and pid == me:
            own.add(os.fsdecode(line[1:]))
        elif line.startswith(b"n/"):
            names.setdefault(os.fsdecode(line[1:]), command)
    return Listed(frozenset(pids), names, frozenset(own))


def lsof_command() -> str:
    return LSOF if os.access(LSOF, os.X_OK) else "lsof"


def open_files(env: Mapping[str, str], probes: Iterable[Path]) -> Listed:
    wanted = tuple(probes)
    try:
        with ExitStack() as opened:
            for probe in wanted:
                opened.enter_context(opened_directory(probe))
            result = run_bounded(
                [lsof_command(), "-nP", "-Fcn"],
                env=env,
                timeout_seconds=LSOF_SECONDS,
                max_stdout_bytes=MAX_LSOF,
                max_stderr_bytes=4096,
                cwd=Path("/"),
            )
    except BoundedRunError as exc:
        raise Unknown(f"open files could not be listed: {printable(exc)}") from None
    except OSError as exc:
        raise Unknown(f"a configured directory cannot be opened: {type(exc).__name__}") from None
    listed = parse_lsof(result.stdout, os.getpid())
    if result.returncode != 0:
        raise Unknown(f"open files could not be listed: lsof exited {result.returncode}")
    if os.getpid() not in listed.pids:
        raise Unknown("open files could not be listed: lsof does not show this process")
    # This process holds the probes open, so a missing one means that lsof spells paths differently.
    if hidden := [str(probe) for probe in wanted if str(probe) not in listed.own]:
        raise Unknown(f"lsof does not report {printable(hidden[0])} under that name")
    return listed


def launch_generations(clock: Path) -> frozenset[Generation]:
    members, damaged = recorded_sessions.launched(clock / "launches")
    if damaged:
        raise Unknown(damaged[0])
    attached, unreadable = attached_records.list_records(attached_records.attached_directory(clock))
    if unreadable:
        raise Unknown(unreadable[0])
    running = {item.process for item in attached if item.process is not None}
    return frozenset(running.union(*(item.generations for item in members)))


def _live(table: Mapping[int, Process], pin: Generation) -> bool:
    return pin.live(table)


def check_coverage(
    generations: Iterable[Generation],
    before: Mapping[int, Process],
    pids: frozenset[int],
    after: Table,
) -> None:
    missing = [pin for pin in generations if pin.live(before) and pin.pid not in pids]
    # One of them may simply have ended while lsof ran.
    if missing and any(map(partial(_live, after()), missing)):
        raise Unknown("lsof does not show every process of a live launch")


def session_paths(reporter: Reporter) -> tuple[str, ...]:
    reported, problems, usable = reporter()
    if problems or not usable:
        detail = printable(problems[0]) if problems else "no usable answer"
        raise Unknown(f"live sessions could not be listed: {detail}")
    found: set[str] = set()
    for records in reported.values():
        for record in records:
            if record.get("running") is False:
                continue
            session = record.get("session")
            cwd = session.get("cwd") if isinstance(session, dict) else None
            if not isinstance(cwd, str) or not cwd.startswith("/"):
                raise Unknown("a live session does not say which folder it works in")
            found |= {cwd, os.path.realpath(cwd)}
    return tuple(sorted(found))


def _retirements(db: sqlite3.Connection) -> dict[str, tuple[str, int | None]]:
    found: dict[str, tuple[str, int | None]] = {}
    for table in (
        failed_start.TABLE,
        *retirement_record.TABLES.values(),
        retirement_record.ORIGIN_TABLE,
        retirement_record.OPENCODE_TABLE,
    ):
        if not table_exists(db, table):
            continue
        for attempt, receipt, requested, queued, exited in db.execute(
            f"SELECT attempt_id,receipt,requested_at,queued_at,exited_at FROM {table}"  # noqa: S608
        ):
            if attempt in found:
                raise ValueError("duplicate retirement for a dispatch attempt")
            if exited is not None:
                retirement_state(receipt, requested, queued, exited)
            found[attempt] = (table, exited)
    if table_exists(db, failed_start.UNPINNED_TABLE):
        for attempt, receipt, requested, exited in db.execute(
            "SELECT attempt_id,receipt,requested_at,exited_at FROM attempt_unpinned_retirements"
        ):
            if attempt in found:
                raise ValueError("duplicate retirement for a dispatch attempt")
            retirement_state(receipt, requested, None, exited)
            found[attempt] = (failed_start.UNPINNED_TABLE, exited)
    return found


def _verify_origin_retirement(db: sqlite3.Connection, info: recorded_sessions.Attempt) -> None:
    attempt = info.spore.attempt
    receipt, session = db.execute(
        "SELECT receipt,session FROM attempt_antigravity_retirements WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if info.harness != "antigravity" or session != info.session:
        raise ValueError("retirement does not match the original session")
    if attempt_origin.saved_terminal(db, attempt) is None:
        raise ValueError("retirement lacks its original terminal")
    shutdown = db.execute(
        "SELECT receipt,kind,exited_at FROM attempt_origin_shutdowns WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if shutdown != (receipt, "retire", info.ended):
        raise ValueError("original shutdown disagrees with retirement")


def _verify_opencode_witness(
    attempt: str,
    start: attempt_opencode.Start,
    witness: attempt_opencode.TerminalWitness | None,
) -> None:
    if witness is None:
        raise ValueError("retirement lacks its OpenCode terminal witness")
    if witness.name != f"spore-{attempt}":
        raise ValueError("retirement terminal witness does not match the attempt")
    if (
        start.terminal is None
        or start.pane is None
        or witness.tmux_birth_us // 1_000_000 != start.terminal.started_at
        or witness.pane_birth_us // 1_000_000 != start.pane.started_at
    ):
        raise ValueError("retirement terminal witness does not match its launch")
    if start.server is None:
        if witness.server_birth_us is not None:
            raise ValueError("retirement terminal witness has an unexpected server start time")
    elif (
        witness.server_birth_us is None
        or witness.server_birth_us // 1_000_000 != start.server.started_at
    ):
        raise ValueError("retirement terminal witness does not match the OpenCode server")


def _verify_opencode_retirement(
    db: sqlite3.Connection, info: recorded_sessions.Attempt, lead: str, exited: int
) -> bool:
    attempt = info.spore.attempt
    if info.harness != "opencode":
        raise ValueError("retirement does not match an OpenCode attempt")
    if info.ended != exited:
        raise ValueError("retirement lacks a verified exit for its launch")
    if attempt_opencode.has_finish(db, attempt):
        raise ValueError("retirement conflicts with a finished OpenCode attempt")
    target = attempt_retire.opencode_target(db, attempt, lead)
    if target.is_failed:
        failed = attempt_opencode.failed_row(db, attempt)
        if failed is None or not failed[2].strip():
            raise ValueError("failed-start retirement lacks a valid OpenCode failure")
    elif target.session != info.session:
        raise ValueError("retirement does not match the OpenCode session")
    if attempt_retire.load_opencode(db, target) is None:
        raise ValueError("retirement does not match the recorded OpenCode attempt")
    member_launch = attempt_members.stored(db, attempt)
    start = (
        db.execute(
            "SELECT agent,harness,token FROM attempt_starts WHERE attempt_id=?", (attempt,)
        ).fetchone()
        if table_exists(db, "attempt_starts")
        else None
    )
    start_evidence(db, attempt, start, member_launch)
    if not info.pins:
        if (
            target.is_failed
            and target.start.terminal is None
            and target.start.pane is None
            and target.start.server is None
            and target.session is None
            and target.witness is None
        ):
            return False
        raise ValueError("retirement lacks a verified exit for its launch")
    _verify_opencode_witness(attempt, target.start, target.witness)
    return True


def _verify_retirement(
    db: sqlite3.Connection, spore: recorded_sessions.Spore, lead: str, table: str, exited: int
) -> bool:
    attempt = checked_id(spore.attempt, "attempt ID")
    info = recorded_sessions.read_attempt(
        db, spore, pinned=attempt_members.has_ownership_tables(db)
    )
    if table == retirement_record.OPENCODE_TABLE:
        return _verify_opencode_retirement(db, info, lead, exited)
    if not info.pins or info.ended != exited:
        raise ValueError("retirement lacks a verified exit for its launch")
    if table == retirement_record.ORIGIN_TABLE:
        _verify_origin_retirement(db, info)
        return True
    target = attempt_retire.retirement_target(db, attempt, lead)
    if target.table != table or attempt_retire.load(db, attempt, target) is None:
        raise ValueError("retirement does not match the recorded attempt")
    if table_exists(db, "attempt_starts"):
        start = db.execute(
            "SELECT agent,harness,token FROM attempt_starts WHERE attempt_id=?", (attempt,)
        ).fetchone()
        start_evidence(db, attempt, start, target.launch)
    return True


def _read_open(db: sqlite3.Connection | None) -> tuple[OpenAttempt, ...]:
    if db is None:
        return ()
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported dispatch schema")
    if not table_exists(db, "attempts"):
        return ()
    retirements = _retirements(db)
    found: list[OpenAttempt] = []
    rows = db.execute(
        "SELECT a.attempt_id,r.project,r.task,r.brief,r.lead FROM attempts a "
        "LEFT JOIN requests r USING(receipt)"
    )
    for attempt, project, task, brief, lead in rows:
        if recorded_sessions.outcome(db, attempt) != "open":
            continue
        if attempt in retirements:
            table, exited = retirements[attempt]
            if exited is not None:
                spore = recorded_sessions.Spore(attempt, project, task, "open")
                if _verify_retirement(db, spore, lead, table, exited):
                    continue
        kept = recorded(db, attempt)
        found.append(OpenAttempt(task or "", brief or "", str(kept.path) if kept else None))
    return tuple(found)


def open_attempts(clock: Path) -> tuple[OpenAttempt, ...]:
    try:
        return snapshot_query(clock / NAME, _read_open)[1]
    except (OSError, TypeError, ValueError, RecursionError, sqlite3.Error) as exc:
        raise Unknown(f"open dispatch attempts could not be read: {printable(exc)}") from None


def path_links(search: str) -> tuple[str, ...]:
    found: set[str] = set()
    for folder in search.split(os.pathsep):
        if not os.path.isabs(folder):
            continue
        found.add(os.path.realpath(folder))
        try:
            with os.scandir(folder) as entries:
                links = [entry.path for entry in entries if entry.is_symlink()]
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise Unknown(f"a PATH directory could not be read: {type(exc).__name__}") from None
        for link in links:
            # Each hop counts: a link may pass through the folder and end outside it.
            seen: set[str] = set()
            current = link
            while current not in seen and os.path.islink(current):
                seen.add(current)
                current = os.path.normpath(
                    os.path.join(os.path.dirname(current), os.readlink(current))
                )
                found.add(current)
            found.add(os.path.realpath(link))
    return tuple(sorted(found))


def _table() -> dict[int, Process]:
    try:
        return processes()
    except ValueError as exc:
        raise Unknown(f"processes could not be listed: {printable(exc)}") from None


def look(
    clocks: Sequence[Path],
    env: Mapping[str, str],
    reporter: Reporter,
    search: str,
    probes: Iterable[Path],
) -> InUse:
    generations = [pin for clock in clocks for pin in launch_generations(clock)]
    attempts = tuple(attempt for clock in clocks for attempt in open_attempts(clock))
    sessions = session_paths(reporter)
    try:
        before = _table()
        listed = open_files(env, probes)
        check_coverage(generations, before, listed.pids, _table)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unknown(f"processes could not be listed: {printable(exc)}") from None
    return InUse(listed.names, sessions, attempts, path_links(search))


def session_reporter(env: Mapping[str, str]) -> Reporter:
    return partial(terminal.reporter_answer, partial(terminal.command, env=env))


def _related(first: str, second: str) -> bool:
    return first == second or first.startswith(f"{second}-") or second.startswith(f"{first}-")


def _named_in(brief: str, path: str) -> bool:
    start = brief.find(path)
    while start >= 0:
        following = brief[start + len(path) : start + len(path) + 1]
        if not (following.isalnum() or following in ("-", "_")):
            return True
        start = brief.find(path, start + 1)
    return False


def _attempt_names(attempt: OpenAttempt, place: Place) -> bool:
    text = str(place.path)
    if attempt.checkout is not None and (
        within(attempt.checkout, text) or within(text, attempt.checkout)
    ):
        return True
    task = attempt.task.casefold()
    if task and (
        _related(task, place.path.name.casefold())
        or task in (parent.name.casefold() for parent in place.around)
    ):
        return True
    spellings = [text]
    if place.path.is_relative_to(place.home):
        relative = place.path.relative_to(place.home)
        spellings += [f"~/{relative}", f"$HOME/{relative}"]
    brief = attempt.brief.casefold()
    return any(_named_in(brief, spelling.casefold()) for spelling in spellings)


def holder(names: Mapping[str, str], path: str) -> str | None:
    return next((command for name, command in names.items() if within(name, path)), None)


def reason(use: InUse, place: Place) -> tuple[str, str | None] | None:
    text = str(place.path)
    if not supported(place.path):
        return "unsupported_path", None
    if (command := holder(use.open_paths, text)) is not None:
        return "open_files", command
    # Build output belongs to the folder around it, so a session there may be using it.
    around = [str(parent) for parent in place.around] if place.part_of_folder else []
    folders = {parent.casefold() for parent in around}
    if any(
        within(name, around[0] if around else text) or name.casefold() in folders
        for name in use.session_paths
    ):
        return "live_session", None
    if named := next((item for item in use.attempts if _attempt_names(item, place)), None):
        return "open_dispatch_attempt", named.task or None
    if any(within(name, text) for name in use.path_links):
        return "on_path", None
    return None
