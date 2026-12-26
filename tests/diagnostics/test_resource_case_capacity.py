import errno
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from slimemold.diagnostics import resource_cases_store as store
from slimemold.diagnostics.resource_lifetime import Lifetime
from slimemold.runtime.resource_sample import ProcessReading, Sample

AT = 1_800_000_000
OWNER = ("project", "native-session", "launch")
ADOPTER = ("project", "successor-session", "successor-launch")
BOOT = "sample-boot"


def pin(pid: int, *, minute: int = 0, boot: str = BOOT, wide: bool = False) -> store.Pin:
    observed_at = AT + minute * 60
    birth = observed_at * 1_000_000
    return store.Pin(
        Lifetime(boot, pid, birth, 501, pid),
        OWNER,
        observed_at,
        ("harness." + "a" * 700,) if wide else ("harness.json",),
        (Lifetime(boot, 9, (AT - 10) * 1_000_000, 501, 9),),
    )


def generation(entry: store.Pin) -> store.Generation:
    lifetime = entry.lifetime
    return lifetime.boot, lifetime.pid, lifetime.started_us


def case(entry: store.Pin, ident: str) -> store.Case:
    return store.Case(
        ident,
        *generation(entry),
        OWNER,
        entry.observed_at,
        1200,
        0.8,
        1.0,
        0.8,
        uid=entry.lifetime.uid,
        version=entry.lifetime.version,
    )


def process(entry: store.Pin) -> ProcessReading:
    life = entry.lifetime
    return ProcessReading(life.pid, 1, life.started_us, 0, 4096, "worker", life.uid)


def sample(minute: int, *present: store.Pin, boot: str = BOOT) -> Sample:
    return Sample(
        boot,
        AT + minute * 60,
        float(minute * 60),
        "normal",
        tuple(map(process, present)),
        {},
        ("process_inventory_partial",),
    )


def test_thirty_short_lived_generations_per_minute_reuse_room_for_future_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = pin(101)
    tracking = replace(case(active, "case-active"), phase="term_sent")

    def check(pid: int) -> ProcessReading:
        if pid == active.lifetime.pid:
            return process(active)
        raise ProcessLookupError(errno.ESRCH, "observed gone")

    monkeypatch.setattr(store, "read_process", check)
    with store.locked(tmp_path / "readings.sqlite3") as db:
        with store.transaction(db):
            assert store.store_pins(db, [active]) == 1
            store.save(db, tracking)
            store.event(db, tracking, AT, "term_intent", "original lifetime")
        for minute in range(1, 121):
            workers = [
                pin(pid, minute=minute, wide=True)
                for pid in range(1000 + minute * 30, 1030 + minute * 30)
            ]
            with store.transaction(db):
                store.retire(db, sample(minute, active, *workers))
            with store.transaction(db):
                assert store.store_pins(db, workers) == 30
        assert store.count_pins(db) == 31

        updated = replace(tracking, post_cpu=0.1, post_sampled_at=AT + 121 * 60)
        with store.transaction(db):
            store.claim(db, updated.generation, ADOPTER, AT + 121 * 60)
            store.save(db, updated)
            store.event(db, updated, AT + 121 * 60, "next_cpu", "0.100000")
        assert store.load(db, updated.id) == updated
        assert store.claimant(db, updated.generation) == {
            "at": AT + 121 * 60,
            "owner": list(ADOPTER),
            "reason": "adopted",
        }
        assert [row["event"] for row in store.events(db, updated.id)] == ["term_intent", "next_cpu"]


def test_pin_pages_are_reserved_for_case_claim_and_post_action_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "MAX_PAGES", 64)
    anchor = pin(101)
    tracking = replace(case(anchor, "case-active"), phase="term_sent")
    with store.locked(tmp_path / "readings.sqlite3") as db:
        with store.transaction(db):
            assert store.store_pins(db, [anchor]) == 1
            store.save(db, tracking)
        candidates = [pin(pid, wide=True) for pid in range(201, 650)]
        with store.transaction(db):
            admitted = store.store_pins(db, candidates)
        assert 0 < admitted < len(candidates)
        assert store.count_pins(db) == admitted + 1
        assert store.pin_room(db) is False
        with store.transaction(db):
            store.claim(db, tracking.generation, ADOPTER, AT + 60)
            store.save(db, replace(tracking, post_sampled_at=AT + 60))
            store.event(db, tracking, AT + 60, "next_cpu", "unavailable")
        assert store.claimant(db, tracking.generation) == {
            "at": AT + 60,
            "owner": list(ADOPTER),
            "reason": "adopted",
        }
        assert store.events(db, tracking.id) == [
            {"at": AT + 60, "event": "next_cpu", "value": "unavailable"}
        ]


def test_legacy_optional_pins_yield_to_live_case_and_claim_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = [pin(pid) for pid in range(101, 109)]
    tracked, adopted, *_ = entries
    with store.locked(tmp_path / "readings.sqlite3") as db, store.transaction(db):
        assert store.store_pins(db, entries) == len(entries)
        store.save(db, case(tracked, "tracked"))
        store.claim(db, generation(adopted), ADOPTER, AT)
        monkeypatch.setattr(store, "MAX_PINS", 2)
        store.retire(db, sample(1, *entries))
        assert store.existing_owners(db, BOOT) == {
            generation(tracked): OWNER,
            generation(adopted): OWNER,
        }
        assert store.store_pins(db, [pin(301)]) == 0


def test_last_pin_slot_goes_to_an_existing_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "MAX_PINS", 1)
    tracked = pin(102)
    with store.locked(tmp_path / "readings.sqlite3") as db, store.transaction(db):
        store.save(db, case(tracked, "tracked"))
        assert store.store_pins(db, [pin(101), tracked]) == 1
        assert store.pinned(db, generation(tracked)) == tracked


def test_only_definitively_dead_generations_lose_claims_or_action_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "RETAIN_DEAD_CASES", 0)
    unknown, ended, reused = pin(101), pin(102), pin(103)
    cases = [
        replace(case(entry, str(entry.lifetime.pid)), phase="term_intent", post_sampled_at=AT + 60)
        for entry in (unknown, ended, reused)
    ]

    def check(pid: int) -> ProcessReading:
        if pid == unknown.lifetime.pid:
            raise PermissionError(errno.EACCES, "process unreadable")
        if pid == reused.lifetime.pid:
            return process(pin(pid, minute=1))
        raise ProcessLookupError(errno.ESRCH, "observed gone")

    monkeypatch.setattr(store, "read_process", check)
    with store.locked(tmp_path / "readings.sqlite3") as db, store.transaction(db):
        assert store.store_pins(db, [unknown, ended, reused]) == 3
        for tracked in cases:
            store.save(db, tracked)
            store.claim(db, tracked.generation, ADOPTER, AT)
            store.event(db, tracked, AT, "term_intent", "prepared lifetime")
        store.retire(db, sample(1))
        assert store.existing_owners(db, BOOT) == {generation(unknown): OWNER}
        assert store.claimant(db, generation(unknown)) == {
            "at": AT,
            "owner": list(ADOPTER),
            "reason": "adopted",
        }
        assert store.load(db, "101") == cases[0]
        assert store.events(db, "101")[0]["event"] == "term_intent"
        assert store.claimant(db, generation(ended)) is None
        assert store.claimant(db, generation(reused)) is None
        assert store.load(db, "102") is None
        assert store.events(db, "103") == []
        store.retire(db, sample(2, boot="new-boot"))
        assert store.load(db, "101") is None
        assert store.claimant(db, generation(unknown)) is None


def test_full_legacy_store_reclaims_optional_pins_before_pending_action_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "MAX_PAGES", 64)
    monkeypatch.setattr(store, "RETAIN_DEAD_CASES", 0)
    tracked = replace(case(pin(101), "pending-reading"), phase="term_sent")
    old_pins = [pin(pid, wide=True) for pid in range(201, 650)]
    with store.locked(tmp_path / "readings.sqlite3") as db:
        with store.transaction(db):
            store.save(db, tracked)
            store.event(db, tracked, AT, "term_intent", "prepared lifetime")
        for entry in old_pins:
            try:
                db.execute(
                    "INSERT INTO pins VALUES (?, ?, ?, ?)",
                    (*generation(entry), store.encode(asdict(entry))),
                )
            except sqlite3.DatabaseError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_FULL
                break
        else:
            pytest.fail("fixture did not fill the case store")
        assert store.action_room(db) is False
        with store.transaction(db):
            store.retire(db, sample(1, boot="rebooted"))
        assert store.action_room(db) is True
        assert store.load(db, tracked.id) == tracked
        with store.transaction(db):
            store.save(db, replace(tracked, post_sampled_at=AT + 60))
            store.event(db, tracked, AT + 60, "next_cpu", "unavailable")
        assert store.events(db, tracked.id)[-1]["event"] == "next_cpu"


def test_case_admission_limit_keeps_claims_and_existing_cases_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "MAX_CASES", 1)
    current = case(pin(101), "current")
    next_case = case(pin(102), "next")
    with store.locked(tmp_path / "readings.sqlite3") as db:
        with store.transaction(db):
            store.save(db, current)
            store.claim(db, next_case.generation, ADOPTER, AT)
        with (
            pytest.raises(store.CapacityError, match="no room for a new case"),
            store.transaction(db),
        ):
            store.save(db, next_case)
        updated = replace(current, sampled_at=AT + 60)
        with store.transaction(db):
            store.save(db, updated)
            assert store.store_pins(db, [pin(102)]) == 0
        assert store.claimant(db, next_case.generation) == {
            "at": AT,
            "owner": list(ADOPTER),
            "reason": "adopted",
        }
        assert store.load(db, current.id) == updated


def test_audit_rotation_keeps_durable_action_evidence(tmp_path: Path) -> None:
    tracked = case(pin(101), "current")
    with store.locked(tmp_path / "readings.sqlite3") as db, store.transaction(db):
        store.save(db, tracked)
        store.event(db, tracked, AT, "term_intent", "prepared lifetime")
        for i in range(store.AUDIT_LIMIT + 10):
            store.event(db, tracked, AT + i + 1, "unresolved", str(i))
        store.event(db, tracked, AT + 70, "term_result", "sent")
        audit = store.events(db, tracked.id)
        assert len(audit) == store.AUDIT_LIMIT + 2
        assert [audit[0]["event"], audit[1]["value"], audit[-1]["event"]] == [
            "term_intent",
            "10",
            "term_result",
        ]
