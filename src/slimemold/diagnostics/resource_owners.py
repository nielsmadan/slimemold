import os
import sqlite3
from collections import Counter, defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from slimemold.runtime.leftover_sessions import (
    Binding,
    DispatchAttempt,
    FileVersion,
    Generation,
    Launch,
    LaunchKey,
    Member,
    StoreVersion,
    dispatch_attempt,
    matches_dispatch,
    member,
    member_files,
    observed_launches,
    reconcile,
    snapshot_bindings,
    store_version,
)
from slimemold.runtime.resource_sample import ProcessReading, Sample
from slimemold.runtime.self_exit import Process
from slimemold.spores.attempt_snapshot import Version, read_snapshot, read_version

MICROSECONDS = 1_000_000
WORKER_LIVE = frozenset({"live", "finish_requested"})
SESSION_EXECUTABLES = frozenset(
    {"claude", "codex", "pi", "login", "sshd", "su", "screen", "tmux", "terminal", "iterm2"}
)

type Attribution = tuple[str, str, str]
type Result = tuple[dict[int, Attribution], tuple[str, ...]]


@dataclass(frozen=True)
class Inventory:
    members: dict[Member, FileVersion]
    bindings: dict[str, Binding]
    attempts: tuple[DispatchAttempt, ...]
    files: dict[Path, FileVersion]
    binding_version: StoreVersion
    dispatch_version: Version

    def unchanged(self, directory: Path, store: Path) -> bool:
        try:
            return (
                self.files == member_files(directory)
                and self.binding_version == store_version(store)
                and self.dispatch_version == read_version(directory.parent)
            )
        except (OSError, ValueError):
            return False


def read_inventory(directory: Path, store: Path) -> tuple[Inventory | None, tuple[str, ...]]:
    try:
        files = member_files(directory)
    except (OSError, ValueError):
        return None, ("launch_records_unavailable",)
    try:
        records = {member(path): version for path, version in files.items()}
    except (OSError, TypeError, ValueError, RecursionError):
        return None, ("unreadable_launch_record",)
    try:
        source, bindings = snapshot_bindings(store, retry=True)
    except (OSError, TypeError, ValueError, OverflowError, sqlite3.Error):
        return None, ("binding_snapshot_unavailable",)
    dispatch = read_snapshot(directory.parent, include_jobs=True)
    if dispatch is None:
        return None, ("dispatch_snapshot_unavailable",)
    try:
        attempts = tuple(dispatch_attempt(row) for row in dispatch["attempts"])
        keys = [attempt.key for attempt in attempts if attempt.key is not None]
        pins = [pin for attempt in attempts for pin in attempt.generations]
        if len(set(keys)) != len(keys) or len(set(pins)) != len(pins):
            raise ValueError("overlapping dispatch claims")
    except (KeyError, TypeError, ValueError):
        return None, ("dispatch_snapshot_invalid",)
    return Inventory(records, bindings, attempts, files, source, dispatch["version"]), ()


def launch_gap(
    launch: Launch, members: Mapping[Member, FileVersion], table: Mapping[int, ProcessReading]
) -> str | None:
    if any(item.ended_at is not None for item in launch.members) or len(launch.live) != sum(
        len(item.generations) for item in launch.members
    ):
        return "launch_lifetime_unverified"
    for item in launch.members:
        host, child = table[item.owner.pid], table[item.harness_process.pid]
        if max(host.started_us, child.started_us) * 1000 > members[item].modified:
            return "launch_record_predates_process"
        if host.pid != child.pid and (
            child.parent != host.pid or child.started_us < host.started_us
        ):
            return "launch_ancestry_conflict"
    return None


def live_pins(
    attempts: Sequence[DispatchAttempt], table: Mapping[int, Process], issues: set[str]
) -> tuple[dict[Generation, LaunchKey], set[int]]:
    pins: dict[Generation, LaunchKey] = {}
    roots: set[int] = set()
    for attempt in attempts:
        live = {pin for pin in attempt.generations if pin.live(table)}
        if attempt.key is not None:
            pins.update(dict.fromkeys(live, attempt.key))
        starting = (
            {root.pid for root in attempt.start.roots.values() if root.live(table)}
            if attempt.state == "unknown" and attempt.start is not None
            else set()
        )
        roots.update(starting)
        if attempt.state == "unknown" and (live or starting):
            issues.add("dispatch_start_unverified")
        if attempt.state == "verified_exit" and live:
            issues.add("dispatch_exit_conflict")
    return pins, roots


def owner_session(
    launch: Launch,
    binding: Binding | None,
    attempt: DispatchAttempt | None,
    pins: Mapping[Generation, LaunchKey],
    issues: set[str],
) -> str | None:
    if any(pins.get(pin, launch.key) != launch.key for pin in launch.live):
        issues.add("dispatch_identity_conflict")
        return None
    if attempt is not None:
        if binding is not None:
            issues.add("dispatch_identity_conflict")
        elif attempt.state in WORKER_LIVE:
            if not matches_dispatch(launch, attempt, None):
                issues.add("dispatch_identity_conflict")
                return None
            return attempt.session
    elif binding is not None and binding.state == "live" and launch.matches(binding):
        if all(item.session in (None, binding.session) for item in launch.members):
            return binding.session
        issues.add("binding_conflict")
    else:
        issues.add("unbound_launch")
    return None


def forest(
    table: Mapping[int, ProcessReading], issues: set[str]
) -> tuple[list[int], dict[int, list[int]]]:
    roots: list[int] = []
    children: dict[int, list[int]] = defaultdict(list)
    for pid, row in table.items():
        parent = table.get(row.parent)
        if parent is None:
            roots.append(pid)
        elif parent.started_us > row.started_us:
            issues.add("process_ancestry_conflict")
            roots.append(pid)
        else:
            children[parent.pid].append(pid)
    return roots, children


def descend(
    table: Mapping[int, ProcessReading],
    anchors: Mapping[int, Attribution],
    hosts: set[int],
    boundaries: set[int],
    issues: set[str],
) -> dict[int, Attribution]:
    result: dict[int, Attribution] = {}
    roots, children = forest(table, issues)
    pending: deque[tuple[int, Attribution | None, bool]] = deque(
        (pid, None, False) for pid in roots
    )
    visited = 0
    while pending:
        pid, inherited, ambiguous = pending.popleft()
        visited += 1
        row = table[pid]
        owner = anchors.get(pid)
        if inherited is not None:
            if owner is not None and owner != inherited:
                issues.add("nested_launch_conflict")
                ambiguous = True
            elif owner is None:
                name = row.name.rsplit("/", 1)[-1].partition(": ")[0].casefold()
                if pid in boundaries or name in SESSION_EXECUTABLES or not name:
                    issues.add("unverified_session_boundary")
                else:
                    owner = inherited
        if owner is not None and not ambiguous:
            result[pid] = owner
        inherited = None if pid in hosts or ambiguous else owner
        pending.extend((child, inherited, ambiguous) for child in children.get(pid, ()))
    if visited != len(table):
        issues.add("process_ancestry_conflict")
    return result


def attribute(sample: Sample, inventory: Inventory) -> Result:
    uid = os.getuid()
    observed = {row.pid: row for row in sample.processes if row.pid > 0 and row.started_us > 0}
    if len(observed) != len(sample.processes):
        return {}, ("process_snapshot_invalid",)
    table = {pid: row for pid, row in observed.items() if row.uid == uid}
    if not sample.boot or not table:
        return {}, ("local_inventory_unavailable",)
    try:
        legacy = {
            pid: Process(
                row.parent, datetime.fromtimestamp(row.started_us // MICROSECONDS, UTC), ""
            )
            for pid, row in table.items()
        }
    except (OSError, OverflowError, ValueError):
        return {}, ("process_snapshot_invalid",)
    launches, incomplete, issues = observed_launches(tuple(inventory.members), legacy)
    launches, _, coverage = reconcile(launches, inventory.bindings)
    issues.update(coverage)
    if incomplete:
        issues.add("incomplete_codex_launch")

    attempts = {item.key: item for item in inventory.attempts if item.key is not None}
    pins, dispatch_roots = live_pins(inventory.attempts, legacy, issues)
    sessions = Counter(
        binding.session
        for binding in inventory.bindings.values()
        if binding.state == "live" and binding.session is not None
    )
    sessions.update(
        ready.session
        for key in set(pins.values())
        if (ready := attempts[key]).state in WORKER_LIVE and ready.session is not None
    )
    boundaries = dispatch_roots | {pin.pid for pin in pins}
    boundaries.update(
        item.pid for record in inventory.members for item in record.generations if item.live(legacy)
    )
    boundaries.update(
        g.pid
        for binding in inventory.bindings.values()
        if (g := binding.generation) and g.live(legacy)
    )

    anchors: dict[int, Attribution] = {}
    hosts: set[int] = set()
    for launch in launches:
        if launch.key in incomplete:
            continue
        if any(root.pid in dispatch_roots for root in launch.live):
            issues.add("dispatch_start_unverified")
            continue
        if gap := launch_gap(launch, inventory.members, table):
            issues.add(gap)
            continue
        agent, _, launch_id = launch.key
        binding = inventory.bindings.get(agent)
        attempt = attempts.get(launch.key)
        session = owner_session(launch, binding, attempt, pins, issues)
        if session is None:
            continue
        if sessions[session] != 1:
            issues.add("binding_conflict")
            continue
        anchors.update(
            dict.fromkeys((root.pid for root in launch.live), (agent, session, launch_id))
        )
        hosts.update(
            item.owner.pid for item in launch.members if item.owner != item.harness_process
        )

    result = descend(table, anchors, hosts, boundaries, issues)
    if any(
        item.state in WORKER_LIVE
        and any(pin.live(legacy) for pin in item.generations)
        and not all(
            pin.live(legacy) and result.get(pin.pid) == (key[0], item.session, key[2])
            for pin in item.generations
        )
        for key, item in attempts.items()
    ):
        issues.add("dispatch_live_unverified")
    return result, tuple(sorted(issues))


def owners(sample: Sample, directory: Path, store: Path) -> Result:
    """Attribute sampled processes for investigation using contemporaneous launch evidence."""
    inventory, issues = read_inventory(directory, store)
    if inventory is None:
        return {}, issues
    result, issues = attribute(sample, inventory)
    if not inventory.unchanged(directory, store):
        return {}, ("inventory_changed",)
    return result, issues
