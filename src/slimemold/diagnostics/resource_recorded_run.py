import hashlib
import json
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from slimemold.diagnostics import resource_cases_store as store
from slimemold.diagnostics.resource_case_evidence import (
    INIT_PID,
    MICROSECOND,
    Verification,
    current_reading,
    protected,
    target_issue,
)
from slimemold.diagnostics.resource_lifetime import Lifetime, check, observe
from slimemold.diagnostics.resource_owners import Inventory, attribute, read_inventory
from slimemold.runtime.launch_records import Kind, dispatch_roles
from slimemold.runtime.leftover_sessions import (
    DispatchAttempt,
    DispatchMember,
    Generation,
    LaunchKey,
    Member,
)
from slimemold.runtime.resource_sample import ProcessReading, Sample, collect
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.dispatch import checked_id

MAX_RECORDS = 128
MAX_RECORD_BYTES = 4096
SCHEMA = """
CREATE TABLE IF NOT EXISTS recorded_runs (
    boot TEXT NOT NULL, pid INTEGER NOT NULL, started_us INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (boot, pid, started_us)
) WITHOUT ROWID, STRICT
"""


@dataclass(frozen=True)
class RecordedRun:
    id: str
    attempt: str
    task: str
    launch: LaunchKey
    lifetime: Lifetime
    supervisor: Lifetime
    roots: tuple[Lifetime, ...]
    fingerprint: str
    registered_at: int
    executable: str


@dataclass(frozen=True)
class Cohort:
    key: LaunchKey
    server: Member
    members: tuple[Member, ...]
    attempt: DispatchAttempt

    def owner(self) -> store.Owner | None:
        if self.attempt.session is None:
            return None
        return self.key[0], self.attempt.session, self.key[2]

    def fingerprint(self) -> str:
        return hashlib.sha256(
            json.dumps(
                [
                    [asdict(replace(member, ended_at=None)) for member in self.members],
                    asdict(self.attempt.start) if self.attempt.start is not None else None,
                ],
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()


def generation_of(life: Lifetime) -> store.Generation:
    return life.boot, life.pid, life.started_us


def lookup(db: sqlite3.Connection, generation: store.Generation) -> RecordedRun | None:
    if not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'recorded_runs'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT body FROM recorded_runs WHERE (boot, pid, started_us) = (?, ?, ?)", generation
    ).fetchone()
    if row is None:
        return None
    try:
        raw = json.loads(row[0])
        raw["launch"] = tuple(raw["launch"])
        raw["lifetime"] = Lifetime(**raw["lifetime"])
        raw["supervisor"] = Lifetime(**raw["supervisor"])
        raw["roots"] = tuple(Lifetime(**root) for root in raw["roots"])
        record = RecordedRun(**raw)
    except (KeyError, TypeError, RecursionError) as exc:
        raise ValueError("invalid recorded run") from exc
    if (
        not isinstance(record.id, str)
        or not record.id.startswith("run:")
        or generation_of(record.lifetime) != generation
    ):
        raise ValueError("invalid recorded run")
    checked_id(record.id.removeprefix("run:"), "recorded run ID")
    return record


def cohort(inventory: Inventory, attempt: DispatchAttempt) -> Cohort | None:
    key, start = attempt.key, attempt.start
    if (
        key is None
        or key[1] != "codex"
        or start is None
        or (start.agent, start.harness, start.token) != key
    ):
        return None
    roles = dispatch_roles(key[1])
    members = tuple(
        sorted((member for member in inventory.members if member.key == key), key=lambda m: m.kind)
    )
    if len(members) != len(roles) or {member.kind for member in members} != roles:
        return None
    if (
        start.roots.keys() != roles
        or any(member.session is not None for member in members)
        or attempt.members
        != {
            member.kind: DispatchMember(member.nonce, member.owner, member.harness_process)
            for member in members
        }
    ):
        return None
    server = next(member for member in members if member.kind == Kind.CODEX_SERVER)
    return Cohort(key, server, members, attempt)


def lineage(
    table: Mapping[int, ProcessReading], child: ProcessReading, root: int
) -> tuple[ProcessReading, ...]:
    path: dict[int, ProcessReading] = {}
    while child.pid not in path:
        path[child.pid] = child
        if child.pid == root:
            return tuple(path.values())
        parent = table.get(child.parent)
        if parent is None or parent.uid != child.uid or parent.started_us > child.started_us:
            break
        child = parent
    return ()


def launch_pins(
    group: Cohort, sample: Sample, inventory: Inventory, table: Mapping[int, ProcessReading]
) -> tuple[Lifetime, ...]:
    if group.attempt.start is None:
        return ()
    pins: dict[int, Lifetime] = {}
    for member in group.members:
        launcher = group.attempt.start.roots[member.kind]
        parent, child = table.get(member.owner.pid), table.get(member.harness_process.pid)
        if (
            member.ended_at is not None
            or parent is None
            or child is None
            or child.parent != parent.pid
            or child.started_us < parent.started_us
            or child.started_us * 1000 > inventory.members[member].modified
        ):
            return ()
        path = lineage(table, parent, launcher.pid)
        if not path or any(current_reading(row) is None for row in path):
            return ()
        for expected in (*member.generations, launcher):
            reading = table.get(expected.pid)
            if reading is None or reading.started_us // MICROSECOND != expected.started_at:
                return ()
            known = pins.get(expected.pid)
            if known is None:
                known = observe(
                    reading.pid, boot=sample.boot, started_us=reading.started_us, uid=reading.uid
                )
                if known is None or current_reading(reading) is None:
                    return ()
                pins[expected.pid] = known
    return tuple(pins[pid] for pid in sorted(pins))


def dispatch_reference(
    launch_dir: Path, inventory: Inventory, launch: LaunchKey
) -> tuple[str, str] | None:
    snapshot = read_snapshot(launch_dir.parent, include_jobs=True)
    if snapshot is None or snapshot["version"] != inventory.dispatch_version:
        return None
    found = [row for row in snapshot["attempts"] if row.get("launch_key") == list(launch)]
    if len(found) != 1:
        return None
    attempt, task = found[0].get("attempt"), found[0].get("task")
    if not isinstance(attempt, str) or not isinstance(task, str):
        return None
    return checked_id(attempt, "recorded dispatch attempt"), task


def claimed(inventory: Inventory, group: Cohort) -> bool:
    return any(
        binding.state in {"starting", "live"}
        and (agent == group.key[0] or binding.generation in group.attempt.generations)
        for agent, binding in inventory.bindings.items()
    )


def capture(
    generation: store.Generation,
    supervisor_pid: int,
    sample: Sample,
    inventory: Inventory,
    launch_dir: Path,
) -> RecordedRun:
    boot, pid, started = generation
    table = {row.pid: row for row in sample.processes}
    target, supervisor = table.get(pid), table.get(supervisor_pid)
    if (
        not boot
        or boot != sample.boot
        or target is None
        or supervisor is None
        or target.parent != supervisor_pid
        or supervisor.started_us > target.started_us
        or target.started_us != started
        or target.uid != supervisor.uid
        or sample.complete_uid != target.uid
        or target.executable is None
        or protected(target)
    ):
        raise ValueError("could not verify the supervisor's selected direct workload")
    groups = [
        group
        for attempt in inventory.attempts
        if attempt.state == "unknown"
        and attempt.session is None
        and (group := cohort(inventory, attempt)) is not None
        and (chain := lineage(table, supervisor, group.server.harness_process.pid))
        and len(chain) > 1
        and all(current_reading(row) is not None and not protected(row) for row in chain[:-1])
    ]
    if len(groups) != 1:
        raise ValueError("could not verify one unnamed dispatched launch")
    group = groups[0]
    if claimed(inventory, group):
        raise ValueError("a fleet binding claims the recorded launch")
    owners, _ = attribute(sample, inventory)
    if target.pid in owners or supervisor.pid in owners:
        raise ValueError("a live session already owns the workload")
    roots = launch_pins(group, sample, inventory, table)
    reference = dispatch_reference(launch_dir, inventory, group.key)
    life = observe(pid, boot=boot, started_us=started, uid=target.uid)
    parent = observe(
        supervisor.pid, boot=boot, started_us=supervisor.started_us, uid=supervisor.uid
    )
    if (
        not roots
        or reference is None
        or life is None
        or parent is None
        or life in roots
        or parent in roots
        or current_reading(target) is None
        or current_reading(supervisor) is None
    ):
        raise ValueError("the launch or selected workload changed during registration")
    return RecordedRun(
        f"run:{uuid4().hex}",
        *reference,
        group.key,
        life,
        parent,
        roots,
        group.fingerprint(),
        sample.at,
        target.executable,
    )


def save(db: sqlite3.Connection, record: RecordedRun) -> RecordedRun:
    generation = generation_of(record.lifetime)
    with store.transaction(db):
        db.execute(SCHEMA)
        existing = lookup(db, generation)
        if existing is not None:
            if replace(record, id=existing.id, registered_at=existing.registered_at) != existing:
                raise ValueError("a different run already registered this process")
            return existing
        db.execute("DELETE FROM recorded_runs WHERE boot != ?", (record.lifetime.boot,))
        rows = db.execute("SELECT boot, pid, started_us FROM recorded_runs").fetchall()
        if len(rows) >= MAX_RECORDS:
            dead = [row for row in rows if store.gone(row, record.lifetime.boot)]
            db.executemany(
                "DELETE FROM recorded_runs WHERE (boot, pid, started_us) = (?, ?, ?)", dead
            )
            if len(rows) - len(dead) >= MAX_RECORDS:
                raise store.CapacityError("recorded workload store has no room for a new run")
        body = store.encode(asdict(record))
        if len(body.encode()) > MAX_RECORD_BYTES or store.used_pages(db) >= store.MAX_PAGES // 2:
            raise store.CapacityError("recorded workload store has no room for a new run")
        db.execute("INSERT INTO recorded_runs VALUES (?, ?, ?, ?)", (*generation, body))
    return record


def register(
    history: Path, generation: store.Generation, *, launch_dir: Path, bindings: Path
) -> RecordedRun:
    try:
        with store.locked(history) as db:
            supervisor = os.getppid()
            sample = collect()
            inventory, gaps = read_inventory(launch_dir, bindings)
            if inventory is None or gaps:
                raise ValueError("could not read the fleet inventory")
            record = capture(generation, supervisor, sample, inventory, launch_dir)
            if (
                supervisor != os.getppid()
                or any(
                    check(life) != "live"
                    for life in (*record.roots, record.supervisor, record.lifetime)
                )
                or not inventory.unchanged(launch_dir, bindings)
            ):
                raise ValueError("the launch or selected workload changed during registration")
            return save(db, record)
    except store.BusyError as exc:
        raise ValueError(
            "resource case state is busy, retry while the child is still attached"
        ) from exc
    except store.CapacityError as exc:
        raise ValueError(str(exc)) from exc


def matching_cohort(record: RecordedRun, inventory: Inventory, launch_dir: Path) -> Cohort | None:
    matching = [
        group
        for attempt in inventory.attempts
        if attempt.key == record.launch and (group := cohort(inventory, attempt)) is not None
    ]
    if len(matching) != 1:
        return None
    group = matching[0]
    start = group.attempt.start
    if start is None:
        return None
    expected_roots = group.attempt.generations.union(start.roots.values())
    if (
        group.fingerprint() == record.fingerprint
        and expected_roots
        == {Generation(root.pid, root.started_us // MICROSECOND) for root in record.roots}
        and dispatch_reference(launch_dir, inventory, record.launch)
        == (record.attempt, record.task)
    ):
        return group
    return None


def confirmed_end(record: RecordedRun, sample: Sample, inventory: Inventory, group: Cohort) -> bool:
    if group.attempt.session is not None:
        ended = group.attempt.state == "verified_exit"
    else:
        ended = group.attempt.state == "unknown" and all(
            member.ended_at is not None and record.registered_at <= member.ended_at <= sample.at
            for member in group.members
        )
    return (
        ended
        and not claimed(inventory, group)
        and all(check(life) == "gone" for life in (*record.roots, record.supervisor))
    )


def current_owner(
    record: RecordedRun, group: Cohort | None, owners: Mapping[int, store.Owner]
) -> tuple[str, store.Owner] | None:
    original = group.owner() if group is not None else None
    current = owners.get(record.lifetime.pid)
    if current is not None and current != original:
        return "adopted", current
    if (
        group is not None
        and original is not None
        and group.attempt.state in {"live", "finish_requested"}
        and owners.get(group.server.harness_process.pid) == original
        and all(check(root) == "live" for root in record.roots)
    ):
        return "owner_live", original
    return None


def verify(record: RecordedRun, launch_dir: Path, bindings: Path) -> Verification:
    sample = collect()
    observed_at = (sample.at, sample.elapsed)
    life = record.lifetime
    if issue := target_issue(sample, life):
        return Verification(issue, *observed_at)
    inventory, gaps = read_inventory(launch_dir, bindings)
    if inventory is None or gaps:
        return Verification("fleet_inventory_incomplete", *observed_at)
    owners, issues = attribute(sample, inventory)
    if not inventory.unchanged(launch_dir, bindings):
        return Verification("fleet_inventory_changed", *observed_at)
    group = matching_cohort(record, inventory, launch_dir)
    if live_owner := current_owner(record, group, owners):
        reason, owner = live_owner
        return Verification(reason, *observed_at, owner=owner, awake=sample.awake)
    if issues:
        return Verification("fleet_inventory_incomplete", *observed_at)
    return verify_end(record, sample, inventory, group)


def verify_end(
    record: RecordedRun, sample: Sample, inventory: Inventory, group: Cohort | None
) -> Verification:
    observed_at = (sample.at, sample.elapsed)
    life = record.lifetime
    item = next(row for row in sample.processes if row.pid == life.pid)
    if protected(item):
        return Verification("protected_process", *observed_at)
    if (
        item.parent != INIT_PID
        or item.executable != record.executable
        or current_reading(item) is None
        or check(life) != "live"
    ):
        return Verification("current_workload_unverified", *observed_at)
    if group is None or not confirmed_end(record, sample, inventory, group):
        return Verification("owner_end_unverified", *observed_at)
    return Verification(
        "owner_absent",
        *observed_at,
        inventory,
        f"recorded_run_end:{record.id}",
        owner=group.owner(),
        awake=sample.awake,
        workload=(item,),
    )
