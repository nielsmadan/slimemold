import os
import re
import sqlite3
import stat
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Literal, NamedTuple
from uuid import UUID

from slimemold.runtime.bindings import require_binding_schema
from slimemold.runtime.launch_records import (
    Kind,
    check_directory,
    dispatch_roles,
    harness_home,
    read_member,
    session_id,
)
from slimemold.runtime.layout import opencode_session, valid_name
from slimemold.runtime.self_exit import Process, ancestors, same_program

MEMBER_LIMIT = 4096
BINDING_LIMIT = 2048
FINDING_LIMIT = 100
STORE_LIMIT = 64 * 1024 * 1024
COPY_CHUNK = 1024 * 1024
STARTUP_GRACE = 120
FINISH_GRACE = 6 * 3600
EXIT_GRACE = 5
READ_TRIES = 3
READ_WAIT = 0.2
STORE_READ_PAUSES = (0.03, 0.07, 0.15, 0.3)
STORE_READ_DEADLINE = 1.0
READ_ERRORS = (OSError, TypeError, ValueError, RecursionError)
HARNESSES = frozenset(kind.harness for kind in Kind)


type LaunchKey = tuple[str, str, str]
type StoreVersion = tuple[FileVersion, FileVersion | None, FileVersion | None]
type Status = Literal["ok", "partial", "unavailable"]
type Reason = Literal["duplicate", "unbound", "ended", "finished"]


class StoreChangedError(ValueError):
    pass


class FileVersion(NamedTuple):
    device: int
    inode: int
    size: int
    modified: int
    changed: int


@dataclass(frozen=True, order=True)
class Generation:
    pid: int
    started_at: int

    def live(self, table: Mapping[int, Process]) -> bool:
        item = table.get(self.pid)
        return item is not None and item.start.timestamp() == self.started_at

    def wire(self) -> dict[str, int]:
        return {"pid": self.pid, "started_at": self.started_at}


@dataclass(frozen=True)
class Member:
    key: LaunchKey
    kind: Kind
    nonce: str
    owner: Generation
    harness_process: Generation
    session: str | None
    ended_at: int | None
    home: str | None = None

    @property
    def generations(self) -> frozenset[Generation]:
        return frozenset({self.owner, self.harness_process})


@dataclass(frozen=True)
class Binding:
    harness: str
    state: str
    session: str | None
    generation: Generation | None


@dataclass(frozen=True)
class Launch:
    key: LaunchKey
    primary: Member
    members: tuple[Member, ...]
    live: tuple[Generation, ...]
    latest_start: int
    latest_end: int | None

    def matches(self, binding: Binding) -> bool:
        return (
            self.primary.kind is not Kind.CODEX_TERMINAL
            and self.key[1] == binding.harness
            and binding.session is not None
            and self.primary.harness_process == binding.generation
        )

    def ended(self) -> bool:
        return (
            self.primary.kind is not Kind.CODEX_TERMINAL
            and self.primary.ended_at is not None
            and self.primary.harness_process not in self.live
        )

    def finding(
        self,
        reason: Reason,
        *,
        task: str | None = None,
        lead: str | None = None,
        finish_receipt: str | None = None,
    ) -> dict[str, object]:
        agent, harness, launch_id = self.key
        item: dict[str, object] = {
            "id": f"{agent}.{harness}.{self.primary.nonce}",
            "agent": agent,
            "harness": harness,
            "launch_id": launch_id,
            "session_id": self.primary.session,
            "reason": reason,
            "processes": [generation.wire() for generation in self.live],
        }
        if task is not None:
            item["task"] = task
        if lead is not None:
            item["lead"] = lead
        if finish_receipt is not None:
            item["finish_receipt"] = finish_receipt
        return item


def positive_int(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("expected a positive integer")
    return value


def generation(value: object) -> Generation:
    if not isinstance(value, dict):
        raise TypeError("invalid process generation")
    return Generation(positive_int(value.get("pid")), positive_int(value.get("started_at")))


def native_session(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or session_id(value) is None:
        raise ValueError("invalid native session ID")
    return value


def native_home(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or harness_home(value) is None:
        raise ValueError("invalid harness home")
    return value


def member(path: Path) -> Member:
    row = read_member(path)
    if type(row.get("schema_version")) is not int or row["schema_version"] != 1:
        raise ValueError("unknown launch record schema")
    role = row.get("member")
    if not isinstance(role, str):
        raise TypeError("invalid launch member role")
    kind = Kind(role)
    agent, launch_id, member_id = (row.get(key) for key in ("agent", "launch_id", "member_id"))
    width = 8 if kind.harness == "codex" else 32
    if (
        not isinstance(agent, str)
        or not valid_name(agent)
        or not isinstance(launch_id, str)
        or not re.fullmatch(rf"[0-9a-f]{{{width}}}", launch_id)
        or not isinstance(member_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", member_id)
        or row.get("harness") != kind.harness
        or path.name != f"{agent}.{launch_id}.{kind}.{member_id}.json"
    ):
        raise ValueError("invalid launch record identity")
    owner = generation(row.get("owner"))
    child = row.get("child")
    if kind in (Kind.PI, Kind.ANTIGRAVITY):
        if child is not None:
            raise ValueError(f"{kind.value} launch has a child")
        runtime = owner
    else:
        runtime = generation(child)
        if owner.pid == runtime.pid or owner.started_at > runtime.started_at:
            raise ValueError("inconsistent launch process generation")
    ended = None if row.get("ended_at") is None else positive_int(row["ended_at"])
    if ended is not None and ended < runtime.started_at:
        raise ValueError("launch end precedes its start")
    return Member(
        (agent, kind.harness, launch_id),
        kind,
        member_id,
        owner,
        runtime,
        native_session(row.get("session_id")),
        ended,
        native_home(row.get("home")),
    )


def version(info: os.stat_result) -> FileVersion:
    return FileVersion(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def member_files(directory: Path, *, limit: int | None = None) -> dict[Path, FileVersion]:
    check_directory(directory)
    bound = MEMBER_LIMIT if limit is None else limit
    with os.scandir(directory) as entries:
        selected = list(islice(entries, bound + 1))
    if len(selected) > bound:
        raise ValueError(f"launch record limit reached: {directory} (entry limit: {bound})")
    return {
        Path(entry.path): version(entry.stat(follow_symlinks=False))
        for entry in selected
        if entry.name.endswith(".json")
    }


def database_file(path: Path) -> FileVersion | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        raise ValueError(f"unexpected database file {path.name}")
    return version(info)


def companion(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def store_files(path: Path) -> StoreVersion:
    database = database_file(path)
    wal = database_file(companion(path, "-wal"))
    journal = database_file(companion(path, "-journal"))
    if database is None:
        raise ValueError(f"database {path.name} is missing")
    if journal is not None and journal.size:
        raise StoreChangedError(f"database {path.name} is being written or needs journal recovery")
    return database, wal, journal


def store_version(path: Path) -> StoreVersion:
    source = store_files(path)
    database, wal, _ = source
    if database.size + (wal.size if wal is not None else 0) > STORE_LIMIT:
        raise ValueError(f"database {path.name} exceeds the snapshot size limit")
    return source


def copy_snapshot_file(
    path: Path, target: Path, source: FileVersion, *, missing_is_change: bool = False
) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        if missing_is_change:
            raise StoreChangedError(f"database changed before copy: {path}") from exc
        raise
    with os.fdopen(fd, "rb") as reader:
        if version(os.fstat(reader.fileno())) != source:
            raise StoreChangedError(f"database {path.name} changed before copy")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(target, flags, 0o600), "wb") as writer:
            remaining = source.size
            while remaining:
                chunk = reader.read(min(remaining, COPY_CHUNK))
                if not chunk:
                    raise StoreChangedError(f"database {path.name} shrank during copy")
                writer.write(chunk)
                remaining -= len(chunk)
        if version(os.fstat(reader.fileno())) != source:
            raise StoreChangedError(f"database {path.name} changed during copy")


def binding_generation(pid: object, stamp: object) -> Generation | None:
    if pid is None or stamp is None:
        return None
    if not isinstance(stamp, str):
        raise TypeError("invalid Bellhop start time")
    started = datetime.fromisoformat(stamp)
    if started.tzinfo is None or started.microsecond:
        raise ValueError("Bellhop start time is not a UTC second")
    return Generation(positive_int(pid), positive_int(int(started.timestamp())))


def read_bindings(path: Path, *, immutable: bool) -> dict[str, Binding]:
    uri = path.absolute().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("PRAGMA temp_store = MEMORY")
        require_binding_schema(db)
        rows = db.execute(
            "SELECT agent, harness, state, session_id, "
            "CASE WHEN harness='codex' THEN app_server_pid ELSE pid END, process_started_at "
            "FROM bindings ORDER BY agent LIMIT ?",
            (BINDING_LIMIT + 1,),
        ).fetchall()
    if len(rows) > BINDING_LIMIT:
        raise ValueError("Bellhop binding limit reached")
    current = {}
    for agent, harness, state, session, pid, stamp in rows:
        if (
            not isinstance(agent, str)
            or not valid_name(agent)
            or agent in current
            or harness not in HARNESSES
            or state not in ("starting", "live", "failed")
        ):
            raise ValueError("unexpected Bellhop binding")
        current[agent] = Binding(
            harness, state, native_session(session), binding_generation(pid, stamp)
        )
    return current


def retried[T](read: Callable[[], T]) -> T:
    for _ in range(READ_TRIES - 1):
        with suppress(*READ_ERRORS, sqlite3.Error):
            return read()
        time.sleep(READ_WAIT)
    return read()


def retry_store_read[T](
    read: Callable[[], T],
    *,
    pauses: Sequence[float] = STORE_READ_PAUSES,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    start = clock()
    for pause in pauses:
        try:
            return read()
        except StoreChangedError:
            remaining = STORE_READ_DEADLINE - (clock() - start)
            if remaining <= 0:
                raise
            sleep(min(pause, remaining))
            if clock() - start >= STORE_READ_DEADLINE:
                raise
    return read()


def _reraise_if_store_changed(
    path: Path,
    source: StoreVersion,
    probe: Callable[[Path], StoreVersion],
    exc: sqlite3.DatabaseError,
) -> None:
    try:
        current = probe(path)
    except StoreChangedError as probe_exc:
        raise probe_exc from exc
    except (OSError, ValueError):
        return
    if current != source:
        raise StoreChangedError(f"database {path.name} changed while it was read") from exc


@contextmanager
def readable_store(
    path: Path,
    *,
    scratch_dir: Path | None = None,
    probe: Callable[[Path], StoreVersion] = store_version,
) -> Iterator[tuple[StoreVersion, Path, bool]]:
    source = probe(path)
    database, wal, _ = source
    # SQLite's ordinary read-only open can write WAL sidecars.
    if wal is None or not wal.size:
        try:
            yield source, path, True
        except sqlite3.DatabaseError as exc:
            _reraise_if_store_changed(path, source, probe, exc)
            raise
        return
    with tempfile.TemporaryDirectory(
        prefix="slimemold-health-",
        dir=scratch_dir or "/tmp",  # noqa: S108
    ) as directory:
        snapshot = Path(directory) / path.name
        copy_snapshot_file(path, snapshot, database)
        copy_snapshot_file(
            companion(path, "-wal"), companion(snapshot, "-wal"), wal, missing_is_change=True
        )
        if source != probe(path):
            raise StoreChangedError(f"database {path.name} changed while taking snapshot")
        try:
            yield source, snapshot, False
        except sqlite3.DatabaseError as exc:
            _reraise_if_store_changed(path, source, probe, exc)
            raise


def snapshot_bindings(
    path: Path, *, scratch_dir: Path | None = None, retry: bool = False
) -> tuple[StoreVersion, dict[str, Binding]]:
    def read() -> tuple[StoreVersion, dict[str, Binding]]:
        with readable_store(path, scratch_dir=scratch_dir) as (source, readable, immutable):
            bindings = read_bindings(readable, immutable=immutable)
        if store_version(path) != source:
            raise StoreChangedError(f"database {path.name} changed while it was read")
        return source, bindings

    return retry_store_read(read) if retry else read()


def consistent_pair(cohort: Sequence[Member]) -> bool:
    first = min(item.owner.started_at for item in cohort)
    last = max(item.owner.started_at for item in cohort)
    return last - first <= STARTUP_GRACE and all(
        item.ended_at is None or last <= item.ended_at for item in cohort
    )


def observed_launches(
    members: Sequence[Member], table: Mapping[int, Process]
) -> tuple[list[Launch], set[LaunchKey], set[str]]:
    cohorts: dict[LaunchKey, list[Member]] = defaultdict(list)
    for item in members:
        cohorts[item.key].append(item)
    issues: set[str] = set()
    incomplete: set[LaunchKey] = set()
    launches = []
    claims: Counter[Generation] = Counter()
    for key, cohort in sorted(cohorts.items()):
        generations = frozenset(g for item in cohort for g in item.generations)
        live = tuple(sorted(g for g in generations if g.live(table)))
        if not live:
            continue
        claims.update(live)
        roles = {item.kind: item for item in cohort}
        primary = roles.get(Kind.CODEX_SERVER, cohort[0])
        overlaps = len(generations) != sum(len(item.generations) for item in cohort)
        if overlaps or len(roles) != len(cohort) or not consistent_pair(cohort):
            issues.add("ambiguous_launch")
            continue
        if key[1] == "codex" and roles.keys() != {Kind.CODEX_SERVER, Kind.CODEX_TERMINAL}:
            incomplete.add(key)
        latest_end = max(
            (item.ended_at for item in cohort if item.ended_at is not None), default=None
        )
        launches.append(
            Launch(
                key,
                primary,
                tuple(cohort),
                live,
                max(g.started_at for g in generations),
                latest_end,
            )
        )
    distinct = [launch for launch in launches if all(claims[g] == 1 for g in launch.live)]
    if len(distinct) != len(launches):
        issues.add("ambiguous_process")
    return distinct, incomplete, issues


def reconcile(
    launches: Sequence[Launch], current: Mapping[str, Binding]
) -> tuple[list[Launch], dict[str, Launch], set[str]]:
    holders: dict[Generation, list[str]] = defaultdict(list)
    for agent, binding in current.items():
        if binding.state == "live" and binding.generation is not None:
            holders[binding.generation].append(agent)
    distinct, matched, issues = [], {}, set()
    for launch in launches:
        agent = launch.key[0]
        bound = [name for process in launch.live for name in holders[process]]
        if bound:
            if bound != [agent] or not launch.matches(current[agent]):
                issues.add("binding_conflict")
                continue
            matched[agent] = launch
        distinct.append(launch)
    if any(binding.state == "starting" for binding in current.values()):
        issues.add("launch_in_progress")
    if any(binding.state == "live" and agent not in matched for agent, binding in current.items()):
        issues.add("unmatched_live_binding")
    return distinct, matched, issues


@dataclass(frozen=True)
class DispatchMember:
    nonce: str
    owner: Generation
    child: Generation | None


@dataclass(frozen=True)
class DispatchStart:
    agent: str
    harness: str
    token: str
    roots: Mapping[Kind, Generation]


@dataclass(frozen=True)
class DispatchAttempt:
    key: LaunchKey | None
    state: str
    session: str | None
    members: Mapping[Kind, DispatchMember]
    start: DispatchStart | None
    readiness: str
    readiness_deadline: int | None
    task: str | None = None
    lead: str | None = None
    state_at: int | None = None
    finish_receipt: str | None = None
    opencode_pane: Generation | None = None
    retirement: str | None = None
    failed_start_retirement: str | None = None

    @property
    def generations(self) -> frozenset[Generation]:
        pins = {
            pin
            for member in self.members.values()
            for pin in (member.owner, member.child)
            if pin is not None
        }
        if (self.start is not None and self.start.harness == "opencode") or (
            self.key is not None and self.key[1] == "opencode"
        ):
            if self.start is not None and Kind.OPENCODE in self.start.roots:
                pins.add(self.start.roots[Kind.OPENCODE])
            if self.opencode_pane is not None:
                pins.add(self.opencode_pane)
        return frozenset(pins)


def dispatch_member(role: Kind, row: object) -> DispatchMember:
    if not isinstance(row, dict) or not isinstance(nonce := row.get("member_id"), str):
        raise TypeError("invalid dispatch member")
    child = row["child"]
    if role is Kind.PI and child is not None:
        raise ValueError("dispatch Pi member has a child")
    return DispatchMember(
        nonce, generation(row["owner"]), None if role is Kind.PI else generation(child)
    )


def dispatch_start(row: object) -> DispatchStart | None:
    if row is None:
        return None
    if not isinstance(row, dict):
        raise TypeError("invalid dispatch start marker")
    agent, harness, token, roots = (row[name] for name in ("agent", "harness", "token", "roots"))
    width = 8 if harness == "codex" else 32
    if (
        not isinstance(agent, str)
        or not valid_name(agent)
        or harness not in ("pi", "codex", "claude", "opencode")
        or not isinstance(token, str)
        or not re.fullmatch(rf"[0-9a-f]{{{width}}}", token)
        or not isinstance(roots, dict)
        or any(Kind(role).harness != harness for role in roots)
    ):
        raise ValueError("invalid dispatch start evidence")
    return DispatchStart(
        agent, harness, token, {Kind(role): generation(root) for role, root in roots.items()}
    )


def dispatch_attempt(row: Mapping[str, object]) -> DispatchAttempt:
    state, start_marked, key, members, readiness = (
        row[name] for name in ("state", "start_marked", "launch_key", "members", "readiness")
    )
    session = native_session(row["native_session_id"])
    start = dispatch_start(row["start"])
    deadline = row["readiness_deadline"]
    readiness_deadline = None if deadline is None else positive_int(deadline)
    (
        raw_task,
        raw_lead,
        raw_state_at,
        raw_receipt,
        raw_oc_pane,
        raw_retirement,
        raw_failed_retirement,
    ) = (
        row.get(field)
        for field in (
            "task",
            "lead",
            "state_at",
            "finish_receipt",
            "opencode_pane",
            "retirement",
            "failed_start_retirement",
        )
    )
    if raw_task is not None and (not isinstance(raw_task, str) or not raw_task.strip()):
        raise ValueError("invalid dispatch task")
    if raw_lead is not None and (not isinstance(raw_lead, str) or not valid_name(raw_lead)):
        raise ValueError("invalid dispatch lead")
    state_at = None if raw_state_at is None else positive_int(raw_state_at)
    if raw_receipt is not None and (
        not isinstance(raw_receipt, str) or not re.fullmatch(r"[0-9a-f]{32}", raw_receipt)
    ):
        raise ValueError("invalid dispatch finish receipt")
    oc_pane = None if raw_oc_pane is None else generation(raw_oc_pane)
    if raw_retirement is not None and raw_retirement not in {"requested", "accepted", "exited"}:
        raise ValueError("invalid dispatch retirement state")
    if raw_failed_retirement is not None and raw_failed_retirement not in {
        "requested",
        "accepted",
        "exited",
    }:
        raise ValueError("invalid dispatch failed-start retirement state")
    if (
        not isinstance(state, str)
        or state not in {"unknown", "live", "finish_requested", "verified_exit"}
        or not isinstance(start_marked, bool)
        or start_marked != (start is not None)
        or not isinstance(members, dict)
        or not isinstance(readiness, str)
        or readiness not in {"unobserved", "pending", "failed", "verified"}
        or (readiness == "unobserved") != (readiness_deadline is None)
        or (readiness == "verified") != (state != "unknown")
        or (readiness == "verified") != (session is not None)
    ):
        raise ValueError("invalid dispatch attempt")
    if key is None and state == "unknown" and not members:
        return DispatchAttempt(
            None,
            state,
            None,
            {},
            start,
            readiness,
            readiness_deadline,
            raw_task,
            raw_lead,
            opencode_pane=oc_pane,
            retirement=raw_retirement if isinstance(raw_retirement, str) else None,
            failed_start_retirement=(
                raw_failed_retirement if isinstance(raw_failed_retirement, str) else None
            ),
        )
    if not isinstance(key, list):
        raise TypeError("invalid dispatch launch key")
    agent, harness, launch = key
    if (
        not isinstance(agent, str)
        or not isinstance(launch, str)
        or harness not in ("pi", "codex", "claude", "opencode")
    ):
        raise ValueError("invalid dispatch launch key")
    roles = dispatch_roles(harness)
    if members.keys() != roles:
        raise ValueError("incomplete dispatch launch")
    if start is not None and (
        (start.agent, start.harness) != (agent, harness)
        or (harness == "codex" and start.token != launch)
    ):
        raise ValueError("dispatch start differs from the launch")
    if harness == "opencode" and (
        start is None
        or start.token != launch
        or agent != f"spore-{launch}"
        or session not in (None, opencode_session(launch))
    ):
        raise ValueError("invalid OpenCode dispatch identity")
    return DispatchAttempt(
        (agent, harness, launch),
        state,
        session,
        {role: dispatch_member(role, members[role]) for role in roles},
        start,
        readiness,
        readiness_deadline,
        raw_task,
        raw_lead,
        state_at,
        raw_receipt,
        oc_pane,
        raw_retirement if isinstance(raw_retirement, str) else None,
        raw_failed_retirement if isinstance(raw_failed_retirement, str) else None,
    )


def matches_pins(launch: Launch, attempt: DispatchAttempt) -> bool:
    return attempt.members == {
        member.kind: DispatchMember(
            member.nonce, member.owner, None if member.kind is Kind.PI else member.harness_process
        )
        for member in launch.members
    }


def matches_dispatch(launch: Launch, attempt: DispatchAttempt, binding: Binding | None) -> bool:
    return (
        (binding is None or binding.session == attempt.session)
        and all(
            member.session == attempt.session
            or (member.kind.harness == "codex" and member.session is None)
            for member in launch.members
        )
        and matches_pins(launch, attempt)
    )


def can_report_lone_server(
    launch: Launch, roots: Mapping[Kind, Generation], table: Mapping[int, Process]
) -> bool:
    if (
        launch.primary.kind is not Kind.CODEX_SERVER
        or len(launch.members) != 1
        or Kind.CODEX_TERMINAL in roots
    ):
        return False
    server = roots.get(Kind.CODEX_SERVER)
    if server is None:
        return True
    try:
        return all(pin == server or server.pid in ancestors(pin.pid, table) for pin in launch.live)
    except ValueError:
        return False


def session_start_times(launches: Iterable[Launch]) -> dict[tuple[str, str, str | None], int]:
    latest: dict[tuple[str, str, str | None], int] = {}
    for launch in launches:
        if launch.primary.kind in (Kind.PI, Kind.CLAUDE, Kind.ANTIGRAVITY):
            key = launch.key[0], launch.key[1], launch.primary.session
            latest[key] = max(latest.get(key, 0), launch.latest_start)
    return latest


def unpinned_start_coverage(
    starts: Sequence[DispatchStart],
    by_key: Mapping[LaunchKey, Launch],
    table: Mapping[int, Process],
    now: int,
) -> tuple[set[LaunchKey], set[str]]:
    if not starts:
        return set(), set()
    session_times = session_start_times(by_key.values())
    settled_servers: set[LaunchKey] = set()
    issues: set[str] = set()
    for start in starts:
        live_roots = {role: root for role, root in start.roots.items() if root.live(table)}
        latest_root = max((root.started_at for root in live_roots.values()), default=0)
        launch = (
            by_key.get((start.agent, "codex", start.token)) if start.harness == "codex" else None
        )
        if start.harness != "codex":
            latest_record = max(
                session_times.get((start.agent, start.harness, sid), 0)
                for sid in (str(UUID(start.token)), None)
            )
        else:
            latest_record = launch.latest_start if launch is not None else 0
        latest_start = max(latest_root, latest_record)
        if latest_start and now - latest_start < STARTUP_GRACE:
            issues.add("dispatch_start_unverified")
        elif launch is not None and can_report_lone_server(launch, live_roots, table):
            settled_servers.add(launch.key)
    return settled_servers, issues


def unready_dispatch_issue(attempt: DispatchAttempt, launch: Launch | None, now: int) -> str | None:
    deadline = attempt.readiness_deadline
    if attempt.readiness != "failed" and (deadline is None or now < deadline):
        return "dispatch_start_unverified"
    if launch is None or not matches_pins(launch, attempt):
        return "dispatch_identity_conflict"
    return None


def _finish_ready(attempt: DispatchAttempt, launch: Launch, now: int) -> bool:
    if attempt.state != "finish_requested":
        return False
    # attempt_finishes stores no timestamp; fall back to the latest recorded time on the attempt/launch.
    finished_at = (
        attempt.state_at
        if attempt.state_at is not None
        else max(launch.latest_start, attempt.readiness_deadline or 0)
    )
    return now - finished_at >= FINISH_GRACE


def opencode_server_of(pane: int, pid: int, table: Mapping[int, Process]) -> bool:
    server = table[pid]
    if Path(server.executable).name != "opencode":
        return False
    parent = table.get(server.parent)
    if parent is None or not same_program(server, parent):
        return False
    try:
        return pane in ancestors(server.parent, table)
    except ValueError:
        return False


def opencode_coverage(
    attempt: DispatchAttempt, table: Mapping[int, Process], now: int
) -> str | None:
    terminal = attempt.start.roots.get(Kind.OPENCODE) if attempt.start else None
    member = attempt.members[Kind.OPENCODE]
    if (
        terminal is None
        or member.child is None
        or not terminal.live(table)
        or not member.owner.live(table)
        or not member.child.live(table)
        or table[member.owner.pid].parent != terminal.pid
        or not opencode_server_of(member.owner.pid, member.child.pid, table)
    ):
        return "dispatch_identity_conflict"
    if (
        attempt.state == "unknown"
        and attempt.readiness != "failed"
        and (attempt.readiness_deadline is None or now < attempt.readiness_deadline)
    ):
        return "dispatch_start_unverified"
    return None


def dispatch_issue(
    attempt: DispatchAttempt,
    launch: Launch | None,
    binding: Binding | None,
    table: Mapping[int, Process],
    now: int,
) -> str | None:
    if attempt.key is not None and attempt.key[1] == "opencode" and launch is None:
        return opencode_coverage(attempt, table, now)
    if attempt.state == "unknown":
        return unready_dispatch_issue(attempt, launch, now)
    if launch is None or not matches_dispatch(launch, attempt, binding):
        return "dispatch_identity_conflict"
    return None


def _opencode_finding(
    attempt: DispatchAttempt,
    live: Sequence[Generation],
    reason: Reason,
) -> dict[str, object]:
    if attempt.start is None:
        raise ValueError("OpenCode finding lacks start evidence")
    agent, launch_id = attempt.start.agent, attempt.start.token
    item: dict[str, object] = {
        "id": f"{agent}.opencode.{launch_id}",
        "agent": agent,
        "harness": "opencode",
        "launch_id": launch_id,
        "session_id": attempt.session,
        "reason": reason,
        "processes": [pin.wire() for pin in sorted(live)],
    }
    if attempt.task is not None:
        item["task"] = attempt.task
    if attempt.lead is not None:
        item["lead"] = attempt.lead
    if reason == "finished" and attempt.finish_receipt is not None:
        item["finish_receipt"] = attempt.finish_receipt
    return item


def _check_opencode_attempt(
    attempt: DispatchAttempt,
    table: Mapping[int, Process],
    now: int,
    issues: set[str],
    findings: list[dict[str, object]],
) -> None:
    pins = attempt.generations
    live = {pin for pin in pins if pin.live(table)}
    if (
        attempt.state == "verified_exit"
        or attempt.retirement == "exited"
        or attempt.failed_start_retirement == "exited"
    ):
        if live:
            issues.add("dispatch_exit_conflict")
        return
    if not live:
        return
    if attempt.readiness == "failed":
        findings.append(_opencode_finding(attempt, tuple(live), "unbound"))
        return
    if attempt.key is None:
        terminal = attempt.start.roots.get(Kind.OPENCODE) if attempt.start else None
        if (
            terminal is None
            or attempt.opencode_pane is None
            or not terminal.live(table)
            or not attempt.opencode_pane.live(table)
            or table[attempt.opencode_pane.pid].parent != terminal.pid
        ):
            issues.add("dispatch_identity_conflict")
        elif attempt.readiness_deadline is None or now < attempt.readiness_deadline:
            issues.add("dispatch_start_unverified")
        else:
            findings.append(_opencode_finding(attempt, tuple(live), "unbound"))
        return
    if issue := opencode_coverage(attempt, table, now):
        issues.add(issue)
        return
    if attempt.state == "finish_requested":
        finished_at = (
            attempt.state_at
            if attempt.state_at is not None
            else max(*(pin.started_at for pin in pins), attempt.readiness_deadline or 0)
        )
        if now - finished_at >= FINISH_GRACE:
            findings.append(_opencode_finding(attempt, tuple(live), "finished"))


def dispatch_coverage(
    rows: Sequence[Mapping[str, object]],
    launches: Sequence[Launch],
    bound_launches: Mapping[LaunchKey, Binding],
    table: Mapping[int, Process],
    now: int,
) -> tuple[
    set[LaunchKey],
    set[LaunchKey],
    set[str],
    dict[LaunchKey, DispatchAttempt],
    list[dict[str, object]],
]:
    attempts = [dispatch_attempt(row) for row in rows]
    launch_keys = [attempt.key for attempt in attempts if attempt.key is not None]
    all_pins = [pin for attempt in attempts for pin in attempt.generations]
    if len(set(launch_keys)) != len(launch_keys) or len(set(all_pins)) != len(all_pins):
        raise ValueError("overlapping dispatch attempts")
    by_key = {launch.key: launch for launch in launches}
    starts = [
        attempt.start
        for attempt in attempts
        if attempt.key is None and attempt.start is not None and attempt.start.harness != "opencode"
    ]
    settled_servers, issues = unpinned_start_coverage(starts, by_key, table, now)
    accounted: set[LaunchKey] = set()
    finished: dict[LaunchKey, DispatchAttempt] = {}
    opencode_findings: list[dict[str, object]] = []
    for attempt in attempts:
        if (attempt.start is not None and attempt.start.harness == "opencode") or (
            attempt.key is not None and attempt.key[1] == "opencode"
        ):
            _check_opencode_attempt(attempt, table, now, issues, opencode_findings)
            continue
        key = attempt.key
        if key is None:
            continue
        pins = attempt.generations
        live = {pin for pin in pins if pin.live(table)}
        if attempt.state == "verified_exit":
            if live:
                issues.add("dispatch_exit_conflict")
            continue
        launch = by_key.get(key)
        if not live and launch is None:
            continue
        if issue := dispatch_issue(attempt, launch, bound_launches.get(key), table, now):
            issues.add(issue)
            continue
        if attempt.state == "unknown" or launch is None or launch.ended():
            continue
        accounted.add(key)
        if (
            live != pins
            or launch.latest_end is not None
            or attempt.state not in ("live", "finish_requested")
        ):
            issues.add("dispatch_exit_unverified")
            continue
        if _finish_ready(attempt, launch, now):
            finished[key] = attempt
    return accounted, settled_servers, issues, finished, opencode_findings


def report(
    status: Status, issues: set[str], findings: Sequence[dict[str, object]] = ()
) -> dict[str, object]:
    return {"status": status, "issues": sorted(issues), "findings": list(findings)}


def classify(
    members: Sequence[Member],
    current: Mapping[str, Binding],
    table: Mapping[int, Process],
    now: int,
    *,
    attempts: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    launches, incomplete, issues = observed_launches(members, table)
    launches, matched, coverage = reconcile(launches, current)
    issues.update(coverage)
    bound_launches = {launch.key: current[agent] for agent, launch in matched.items()}
    if incomplete:
        issues.add("incomplete_codex_launch")
    try:
        accounted, settled_servers, dispatch_issues, finished, opencode_findings = (
            dispatch_coverage(attempts, launches, bound_launches, table, now)
        )
    except (KeyError, TypeError, ValueError):
        return report("partial", issues | {"dispatch_snapshot_invalid"})
    if incomplete and incomplete <= settled_servers:
        issues.remove("incomplete_codex_launch")
    issues.update(dispatch_issues)
    findings = list(opencode_findings)
    for launch in launches:
        if settled := finished.get(launch.key):
            findings.append(
                launch.finding(
                    "finished",
                    task=settled.task,
                    lead=settled.lead,
                    finish_receipt=settled.finish_receipt,
                )
            )
            continue
        if launch.key in accounted:
            continue
        agent = launch.key[0]
        binding = current.get(agent)
        active = matched.get(agent)
        if active == launch or (binding is not None and binding.state == "starting"):
            continue
        if now - launch.latest_start < STARTUP_GRACE or (
            launch.latest_end is not None and now - launch.latest_end < EXIT_GRACE
        ):
            issues.add("launch_settling")
            continue
        if launch.ended():
            findings.append(launch.finding("ended"))
        elif active is not None:
            findings.append(launch.finding("duplicate"))
        elif binding is None or binding.state == "failed":
            findings.append(launch.finding("unbound"))
    if len(findings) > FINDING_LIMIT:
        issues.add("finding_limit")
    return report("partial" if issues else "ok", issues, findings[:FINDING_LIMIT])
