from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from slimemold.diagnostics.resource_cases_store import Generation, Owner, Pin
from slimemold.diagnostics.resource_lifetime import Lifetime, check, observe
from slimemold.diagnostics.resource_owners import Inventory, attribute, read_inventory
from slimemold.runtime.launch_records import Kind, launch_roles
from slimemold.runtime.leftover_sessions import DispatchMember, Member
from slimemold.runtime.resource_sample import ProcessReading, Sample, collect, read_process

MICROSECOND = 1_000_000
INIT_PID = 1
HARNESS_NAMES = frozenset({"claude", "codex", "pi", "agy"})
PROTECTED = frozenset(
    {
        "claude",
        "codex",
        "pi",
        "agy",
        "bellhop",
        "slimemold",
        "tmux",
        "launchd",
        "loginwindow",
        "login",
        "sshd",
        "su",
        "screen",
        "terminal",
        "iterm2",
        "colima",
        "limactl",
        "docker",
        "containerd",
        "simulator",
        "coresimulatorservice",
        "qemu",
        "qemu-system-aarch64",
        "qemu-system-x86_64",
        "emulator",
        "adb",
        "usbmuxd",
        "xcodebuild",
        "swiftc",
        "swift-frontend",
        "rustc",
        "ccache",
        "sccache",
        "make",
        "gmake",
        "cmake",
        "ninja",
        "cc",
        "c++",
        "clang",
        "clang++",
        "gcc",
        "g++",
        "ld",
        "ld64",
        "ld.lld",
        "lld",
        "cargo",
        "curtains",
    }
)


@dataclass(frozen=True)
class Verification:
    reason: str
    at: int
    elapsed: float
    inventory: Inventory | None = None
    end_evidence: str | None = None
    owner: Owner | None = None
    awake: float | None = None
    workload: tuple[ProcessReading, ...] = ()


def member_name(item: Member) -> str:
    agent, _, launch = item.key
    return f"{agent}.{launch}.{item.kind.value}.{item.nonce}.json"


def cohort(members: Sequence[Member], owner: Owner) -> tuple[Member, ...]:
    agent, session, launch = owner
    found = tuple(item for item in members if item.key[0] == agent and item.key[2] == launch)
    if not found or len({item.key for item in found}) != 1:
        return ()
    expected = launch_roles(found[0].kind.harness)
    if len(found) != len(expected) or {item.kind for item in found} != expected:
        return ()
    if any(item.session not in (None, session) for item in found):
        return ()
    return found


def root_ids(members: Sequence[Member]) -> set[tuple[int, int]]:
    return {(part.pid, part.started_at) for item in members for part in item.generations}


def pinned_roots(
    members: Sequence[Member], sample: Sample, table: Mapping[int, ProcessReading]
) -> tuple[Lifetime, ...]:
    roots: list[Lifetime] = []
    for pid, started_at in sorted(root_ids(members)):
        item = table.get(pid)
        if item is None or item.executable is None or item.started_us // MICROSECOND != started_at:
            return ()
        pin = observe(pid, boot=sample.boot, started_us=item.started_us, uid=item.uid)
        if pin is None:
            return ()
        roots.append(pin)
    return tuple(roots)


def process_name(item: ProcessReading) -> str:
    return item.name.rsplit("/", 1)[-1].partition(": ")[0].strip().casefold()


def protected(item: ProcessReading) -> bool:
    names = (process_name(item), (item.executable or "").casefold())
    prefixes = ("qemu-system-", "com.apple.coresimulator.", "com.apple.virtualization.")
    return any(name in PROTECTED or name.startswith(prefixes) for name in names)


def current_reading(item: ProcessReading) -> ProcessReading | None:
    if item.executable is None:
        return None
    try:
        live = read_process(item.pid)
    except (OSError, ValueError):
        return None
    if (
        live.pid != item.pid
        or live.started_us != item.started_us
        or live.uid != item.uid
        or live.parent != item.parent
        or live.executable != item.executable
        or process_name(live) != process_name(item)
    ):
        return None
    return live


def final_workload(verification: Verification) -> ProcessReading | None:
    if not verification.workload:
        return None
    observed: list[ProcessReading] = []
    for expected in verification.workload:
        current = current_reading(expected)
        if current is None or protected(current):
            return None
        observed.append(current)
    return observed[0]


def observed_ancestry(
    item: ProcessReading, table: Mapping[int, ProcessReading], roots: tuple[Lifetime, ...]
) -> tuple[ProcessReading, ...]:
    root_pids = {root.pid for root in roots}
    visited: set[int] = set()
    chain: list[ProcessReading] = []
    while item.pid not in visited:
        visited.add(item.pid)
        if current_reading(item) is None:
            return ()
        if item.pid in root_pids:
            return tuple(chain)
        chain.append(item)
        parent = table.get(item.parent)
        if parent is None or parent.started_us > item.started_us or parent.uid != item.uid:
            return ()
        item = parent
    return ()


def captured(
    sample: Sample,
    owners: Mapping[int, Owner],
    existing: Mapping[Generation, Owner],
    launch_dir: Path,
    bindings: Path,
) -> list[Pin]:
    table = {item.pid: item for item in sample.processes}
    unknown = [
        (table[pid], owner)
        for pid, owner in owners.items()
        if pid in table
        and owners.get(table[pid].parent) == owner
        and process_name(table[pid]) not in HARNESS_NAMES
        and table[pid].executable is not None
        and (sample.boot, pid, table[pid].started_us) not in existing
    ]
    if not unknown:
        return []
    inventory, _ = read_inventory(launch_dir, bindings)
    if inventory is None:
        return []
    confirmed, _ = attribute(sample, inventory)
    groups: dict[Owner, tuple[tuple[str, ...], tuple[Lifetime, ...]]] = {}
    for owner in {owner for _, owner in unknown}:
        members = cohort(tuple(inventory.members), owner)
        if members and all(item.ended_at is None for item in members):
            roots = pinned_roots(members, sample, table)
            if roots:
                groups[owner] = tuple(sorted(map(member_name, members))), roots
    pins: list[Pin] = []
    for item, owner in unknown:
        group = groups.get(owner)
        if group is None or confirmed.get(item.pid) != owner:
            continue
        names, roots = group
        if any(root.pid == item.pid for root in roots):
            continue
        life = observe(item.pid, boot=sample.boot, started_us=item.started_us, uid=item.uid)
        if life is not None and (ancestry := observed_ancestry(item, table, roots)):
            exclusion = next((part for part in ancestry if protected(part)), None)
            reason = None
            if exclusion is not None:
                reason = "protected_process" if exclusion.pid == item.pid else "protected_ancestor"
            pins.append(
                Pin(
                    life,
                    owner,
                    sample.at,
                    names,
                    roots,
                    reason,
                    exclusion.executable if exclusion is not None else None,
                    protection_checked=True,
                )
            )
    return pins if inventory.unchanged(launch_dir, bindings) else []


def end_evidence(pin: Pin, sample: Sample, inventory: Inventory) -> str | None:
    members = cohort(tuple(inventory.members), pin.owner)
    if (
        not members
        or tuple(sorted(map(member_name, members))) != pin.members
        or root_ids(members) != {(item.pid, item.started_us // MICROSECOND) for item in pin.roots}
        or any(check(item) != "gone" for item in pin.roots)
    ):
        return None
    dispatch_members = {
        item.kind: DispatchMember(
            item.nonce, item.owner, None if item.kind is Kind.PI else item.harness_process
        )
        for item in members
    }
    ended_attempts = [
        attempt
        for attempt in inventory.attempts
        if attempt.key == members[0].key
        and attempt.session == pin.owner[1]
        and attempt.members == dispatch_members
        and attempt.state == "verified_exit"
    ]
    if len(ended_attempts) == 1:
        return "dispatch_verified_exit"
    if all(
        item.ended_at is not None and pin.observed_at <= item.ended_at <= sample.at
        for item in members
    ):
        return "recorded_launch_end"
    return None


def verified_subtree(
    item: ProcessReading,
    pin: Pin,
    snapshot: Mapping[int, ProcessReading],
    owners: Mapping[int, Owner],
    ancestor: Callable[[Generation], Pin | None],
) -> tuple[ProcessReading, ...]:
    chain = [item]
    visited = {item.pid}
    while item.parent != INIT_PID:
        parent = snapshot.get(item.parent)
        if (
            parent is None
            or parent.pid in visited
            or parent.started_us > item.started_us
            or parent.uid != item.uid
            or parent.pid in owners
            or parent.executable is None
            or protected(parent)
        ):
            return ()
        saved = ancestor((pin.lifetime.boot, parent.pid, parent.started_us))
        if (
            saved is None
            or saved.owner != pin.owner
            or saved.members != pin.members
            or saved.roots != pin.roots
            or saved.lifetime.uid != parent.uid
            or check(saved.lifetime) != "live"
        ):
            return ()
        visited.add(parent.pid)
        chain.append(parent)
        item = parent
    return tuple(chain)


def ownership_observation(
    sample: Sample,
    pin: Pin,
    inventory: Inventory,
    current: Mapping[int, Owner],
    ancestor: Callable[[Generation], Pin | None],
) -> Verification:
    verify_at = (sample.at, sample.elapsed)
    table = {row.pid: row for row in sample.processes}
    item = table[pin.lifetime.pid]
    if pin.exclusion is not None:
        return Verification(pin.exclusion, *verify_at)
    if not pin.protection_checked:
        return Verification("owned_workload_unverified", *verify_at)
    if protected(item) or any(
        root.pid == item.pid and root.started_at == item.started_us // MICROSECOND
        for member in inventory.members
        for root in member.generations
    ):
        return Verification("protected_process", *verify_at)
    chain = verified_subtree(item, pin, table, current, ancestor)
    if not process_name(item) or item.executable is None or not chain:
        return Verification("current_workload_unverified", *verify_at)
    end = end_evidence(pin, sample, inventory)
    if end is None:
        return Verification("owner_end_unverified", *verify_at)
    return Verification(
        "owner_absent", *verify_at, inventory, end, awake=sample.awake, workload=chain
    )


def current_owner(
    pin: Pin,
    inventory: Inventory,
    owners: Mapping[int, Owner],
) -> tuple[str, Owner] | None:
    owner = owners.get(pin.lifetime.pid)
    if owner is not None:
        return ("owner_live" if owner == pin.owner else "adopted"), owner
    if any(
        binding.state == "live" and binding.session == pin.owner[1]
        for binding in inventory.bindings.values()
    ) or any(
        attempt.state in {"live", "finish_requested"} and attempt.session == pin.owner[1]
        for attempt in inventory.attempts
    ):
        return "owner_live", pin.owner
    return None


def verify(
    pin: Pin,
    launch_dir: Path,
    bindings: Path,
    ancestor: Callable[[Generation], Pin | None],
) -> Verification:
    sample = collect()
    verify_at = (sample.at, sample.elapsed)
    if issue := target_issue(sample, pin.lifetime):
        return Verification(issue, *verify_at)
    inventory, gaps = read_inventory(launch_dir, bindings)
    if inventory is None or gaps:
        return Verification("fleet_inventory_incomplete", *verify_at)
    owners, issues = attribute(sample, inventory)
    if not inventory.unchanged(launch_dir, bindings):
        return Verification("fleet_inventory_changed", *verify_at)
    if match := current_owner(pin, inventory, owners):
        reason, owner = match
        return Verification(reason, *verify_at, owner=owner)
    if issues:
        return Verification("fleet_inventory_incomplete", *verify_at)
    return ownership_observation(sample, pin, inventory, owners, ancestor)


def target_issue(sample: Sample, life: Lifetime) -> str | None:
    if sample.boot != life.boot:
        return "boot_changed" if sample.boot else "boot_unavailable"
    if sample.complete_uid != life.uid:
        return "process_inventory_incomplete"
    item = next((reading for reading in sample.processes if reading.pid == life.pid), None)
    if item is None or item.started_us != life.started_us or item.uid != life.uid:
        return "lifetime_unverified"
    return None
