import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from slimemold.diagnostics.resource_case_evidence import MICROSECOND, cohort, member_name, root_ids
from slimemold.diagnostics.resource_cases_store import Pin
from slimemold.diagnostics.resource_owners import Inventory
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import DispatchMember, LaunchKey, Member, readable_store
from slimemold.spores.attempt_snapshot import Version, read_version, token
from slimemold.spores.dispatch import NAME

REFERENCE = re.compile(r"(run|dispatch):([a-f0-9]{32})")


def matching_members(pin: Pin, inventory: Inventory) -> tuple[Member, ...]:
    members = cohort(tuple(inventory.members), pin.owner)
    recorded_roots = root_ids(members)
    if (
        not members
        or tuple(sorted(map(member_name, members))) != pin.members
        or any(root.boot != pin.lifetime.boot or root.uid != pin.lifetime.uid for root in pin.roots)
        or any(root.pid == pin.lifetime.pid for root in pin.roots)
        or len(pin.roots) != len(recorded_roots)
        or recorded_roots != {(root.pid, root.started_us // MICROSECOND) for root in pin.roots}
    ):
        return ()
    return members


def verified_attempt(members: Sequence[Member], session: str, inventory: Inventory) -> bool:
    expected = {
        item.kind: DispatchMember(
            item.nonce, item.owner, None if item.kind is Kind.PI else item.harness_process
        )
        for item in members
    }
    matches = [
        attempt
        for attempt in inventory.attempts
        if attempt.state == "verified_exit"
        and attempt.key == members[0].key
        and attempt.session == session
        and attempt.members == expected
    ]
    return len(matches) == 1


def dispatch_references(
    directory: Path, key: LaunchKey, session: str, expected: Version
) -> frozenset[str]:
    try:
        with readable_store(directory / NAME) as (version, readable, immutable):
            if token(version) != expected:
                return frozenset()
            flags = "?mode=ro&immutable=1" if immutable else "?mode=ro"
            with closing(
                sqlite3.connect(readable.absolute().as_uri() + flags, uri=True, timeout=1)
            ) as db:
                db.execute("PRAGMA trusted_schema = OFF")
                db.execute("PRAGMA query_only = ON")
                rows = db.execute(
                    "SELECT a.attempt_id, a.receipt, f.receipt FROM attempt_launches l "
                    "JOIN attempts a USING (attempt_id) "
                    "JOIN attempt_readiness r USING (attempt_id) "
                    "JOIN attempt_finishes f USING (attempt_id) "
                    "JOIN attempt_exits e ON e.finish_receipt=f.receipt "
                    "WHERE l.agent=? AND l.harness=? AND l.launch_id=? AND r.session=? LIMIT 2",
                    (*key, session),
                ).fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return frozenset()
    if len(rows) != 1 or read_version(directory) != expected:
        return frozenset()
    return frozenset(rows[0])


def validate(reference: str, pin: Pin, inventory: Inventory, launch_dir: Path) -> bool:
    """Verify a reference to the recorded run of an already pinned workload."""
    match = REFERENCE.fullmatch(reference)
    if match is None or not (members := matching_members(pin, inventory)):
        return False
    kind, identifier = match.groups()
    if kind == "run":
        return identifier == pin.owner[2] or any(item.nonce == identifier for item in members)
    return verified_attempt(members, pin.owner[1], inventory) and identifier in dispatch_references(
        launch_dir.parent, members[0].key, pin.owner[1], inventory.dispatch_version
    )
