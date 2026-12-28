import errno
import fcntl
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from signal import SIGKILL, SIGTERM
from types import SimpleNamespace
from typing import cast

import pytest

from slimemold.diagnostics import (
    resource_case_evidence,
    resource_cases,
    resource_cases_store,
    resource_history,
    resource_owners,
)
from slimemold.diagnostics.resource_lifetime import CheckResult, Lifetime, SignalResult
from slimemold.diagnostics.resource_recorded_run import RecordedRun
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import DispatchAttempt, DispatchMember, Generation
from slimemold.runtime.resource_sample import ProcessReading, Sample

BOOT = "fixture-boot"
PID = 91234
PARENT = PID + 1
ROOT = PID + 2
UID = os.getuid()
ROOT_START = 999_990
TARGET_START = 999_991_000_123
AGENT = "worker"
SESSION = "fixture-session"
LAUNCH = "4" * 32
NONCE = "7" * 32
REF = f"run:{NONCE}"
ORIGINAL = (AGENT, SESSION, LAUNCH)
ADOPTER = ("lead", "other-session", "a" * 32)


@dataclass
class Studio:
    path: Path
    launches: Path
    bindings: Path
    epoch: int = 1_000_000
    elapsed: int = 10_000
    sleep_seconds: int = 0
    cpu: int = 0
    boot: str = BOOT
    complete: bool = True
    owner: bool = True
    target: bool = True
    subtree: bool = False
    subtree_executable: str = "unit-wrapper"
    target_started: int = TARGET_START
    name: str = "unit-tests"
    executable: str | None = "unit-tests"
    rate_ns: int = 900_000_000
    send_result: SignalResult = "sent"
    interrupt: bool = False
    calls: list[tuple[Lifetime, int]] = field(default_factory=list)

    @property
    def member(self) -> Path:
        return self.launches / f"{AGENT}.{LAUNCH}.pi.{NONCE}.json"

    def launch_record(self, ended_at: int | None = None) -> None:
        self.member.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "agent": AGENT,
                    "launch_id": LAUNCH,
                    "harness": "pi",
                    "member": "pi",
                    "member_id": NONCE,
                    "owner": {"pid": ROOT, "started_at": ROOT_START},
                    "child": None,
                    "session_id": SESSION,
                    "ended_at": ended_at,
                }
            )
        )
        self.member.chmod(0o600)

    def sample(self) -> Sample:
        parent = ROOT if self.owner else 1
        items = []
        if self.owner:
            items.append(ProcessReading(ROOT, 1, ROOT_START * 1_000_000, 0, 0, "pi", UID, "pi"))
        if self.subtree:
            items.append(
                ProcessReading(
                    PARENT,
                    parent,
                    TARGET_START - 1,
                    0,
                    0,
                    "unit-wrapper",
                    UID,
                    self.subtree_executable,
                )
            )
        if self.target:
            items.append(
                ProcessReading(
                    PID,
                    PARENT if self.subtree else parent,
                    self.target_started,
                    self.cpu,
                    0,
                    self.name,
                    UID,
                    self.executable,
                )
            )
        return Sample(
            self.boot,
            self.epoch,
            float(self.elapsed),
            "normal",
            tuple(items),
            {},
            (),
            awake=float(self.elapsed - self.sleep_seconds),
            complete_uid=UID if self.complete else None,
        )

    def reading(self, pid: int) -> ProcessReading:
        for item in self.sample().processes:
            if item.pid == pid:
                return item
        raise ProcessLookupError(errno.ESRCH, "fixture process absent")

    def observe(self, pid: int, *, boot: str, started_us: int, uid: int) -> Lifetime | None:
        try:
            item = self.reading(pid)
        except ProcessLookupError:
            return None
        if (boot, started_us, uid) != (self.boot, item.started_us, item.uid):
            return None
        return Lifetime(boot, pid, started_us, uid, 20 + pid)

    def check(self, lifetime: Lifetime) -> CheckResult:
        observed = self.observe(
            lifetime.pid,
            boot=lifetime.boot,
            started_us=lifetime.started_us,
            uid=lifetime.uid,
        )
        return "live" if observed == lifetime else "gone"

    def send(self, lifetime: Lifetime, signum: int) -> SignalResult:
        assert lifetime == Lifetime(BOOT, PID, TARGET_START, UID, 20 + PID)
        ident = self.finding()
        db_path = resource_cases_store.store_path(self.path)
        with closing(sqlite3.connect(db_path, timeout=1)) as db:
            persisted = resource_cases_store.load(db, ident)
            assert persisted is not None
            expected = "term_intent" if signum == SIGTERM else "kill_intent"
            assert (persisted.phase, persisted.lifetime) == (expected, lifetime)
            assert resource_cases_store.events(db, ident)[-1]["event"] == expected
        self.calls.append((lifetime, signum))
        if self.interrupt:
            raise OSError("fixture stopped after signal")
        return self.send_result

    def passes(self, minutes: int, *, enroll: bool = True) -> None:
        for _ in range(minutes):
            self.step(60)
            self.record(enroll=enroll)

    def step(self, seconds: int) -> None:
        self.epoch += seconds
        self.elapsed += seconds
        self.cpu += self.rate_ns * seconds

    def record(self, *, enroll: bool = True) -> None:
        sample = self.sample()
        owners, issues = resource_owners.owners(sample, self.launches, self.bindings)
        assert resource_history.record(self.path, sample, owners, issues)
        if enroll:
            resource_cases.pin_owned(self.path, sample, owners, self.launches, self.bindings)

    def orphan(self, *, ended: bool = True) -> None:
        self.owner = False
        if ended:
            self.launch_record(ended_at=self.epoch)
        with closing(sqlite3.connect(self.bindings)) as db, db:
            db.execute("UPDATE bindings SET state='failed'")

    def finding(self) -> str:
        rows = cast(list[dict[str, object]], resource_history.report(self.path)["findings"])
        return str(next(row["id"] for row in rows if row["kind"] == "process_cpu"))

    def due(self, delay: int = 0) -> tuple[resource_cases.CaseCheck, ...]:
        return resource_cases.due_cases(self.path, self.epoch + delay, include=lambda _: True)

    def follow(
        self, ident: str, disposition: str | None = None, *, allowed: bool = True
    ) -> dict[str, object]:
        return resource_cases.follow_case(
            self.path,
            ident,
            launch_dir=self.launches,
            bindings=self.bindings,
            disposition=disposition,
            evidence=REF if disposition is not None else None,
            authorize=lambda: allowed,
        )


@pytest.fixture
def studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Studio:
    launches = tmp_path / "launches"
    launches.mkdir(mode=0o700)
    bindings = tmp_path / "bellhop.sqlite"
    store = Studio(tmp_path / "readings.sqlite3", launches, bindings)
    store.launch_record()
    with closing(sqlite3.connect(bindings)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute(
            "CREATE TABLE bindings (agent, harness, state, session_id, app_server_pid, pid, process_started_at)"
        )
        db.execute(
            "INSERT INTO bindings VALUES (?, 'pi', 'live', ?, NULL, ?, ?)",
            (AGENT, SESSION, ROOT, datetime.fromtimestamp(ROOT_START, UTC).isoformat()),
        )
    bindings.chmod(0o600)
    monkeypatch.setattr(resource_cases, "time", SimpleNamespace(time=lambda: store.epoch))
    monkeypatch.setattr(resource_cases, "boot_identity", lambda: store.boot)
    monkeypatch.setattr(
        resource_cases, "boot_clocks", lambda: (store.elapsed, store.elapsed - store.sleep_seconds)
    )
    monkeypatch.setattr(resource_cases_store, "read_process", store.reading)
    monkeypatch.setattr(resource_cases, "check", store.check)
    monkeypatch.setattr(resource_cases, "signal_lifetime", store.send)
    monkeypatch.setattr(resource_case_evidence, "collect", store.sample)
    monkeypatch.setattr(resource_case_evidence, "observe", store.observe)
    monkeypatch.setattr(resource_case_evidence, "check", store.check)
    monkeypatch.setattr(resource_case_evidence, "read_process", store.reading)
    return store


def orphan_after_load(studio: Studio) -> str:
    studio.passes(13)
    ident = studio.finding()
    studio.orphan()
    studio.passes(1)
    first = studio.follow(ident)
    assert (first["status"], first["reason"]) == ("waiting", "owner_adoption_grace")
    return ident


def antigravity_owner(studio: Studio) -> None:
    record = json.loads(studio.member.read_text())
    studio.member.unlink()
    record.update(harness="antigravity", member="antigravity")
    path = studio.launches / f"{AGENT}.{LAUNCH}.antigravity.{NONCE}.json"
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    with closing(sqlite3.connect(studio.bindings)) as db, db:
        db.execute("UPDATE bindings SET harness='antigravity'")


def pinned_target(studio: Studio) -> resource_cases_store.Pin | None:
    with closing(sqlite3.connect(resource_cases_store.store_path(studio.path))) as db:
        return resource_cases_store.pinned(db, (BOOT, PID, TARGET_START))


def test_workload_of_an_antigravity_session_is_pinned_to_it(studio: Studio) -> None:
    antigravity_owner(studio)
    studio.passes(1)
    pin = pinned_target(studio)
    assert pin is not None
    assert (pin.owner, pin.exclusion) == (ORIGINAL, None)


def test_workload_below_a_nested_antigravity_harness_is_protected(studio: Studio) -> None:
    studio.subtree, studio.subtree_executable = True, "agy"
    studio.passes(1)
    pin = pinned_target(studio)
    assert pin is not None
    assert (pin.exclusion, pin.exclusion_executable) == ("protected_ancestor", "agy")


def test_silent_live_owner_is_contacted_and_preserved(studio: Studio) -> None:
    studio.passes(23)
    ident = studio.finding()
    result = studio.follow(ident, "exclusive")
    assert result["status"] == "owner_live"
    assert result["owner"] == {"agent": AGENT, "session": SESSION, "launch": LAUNCH}
    assert studio.due(900) == (
        resource_cases.CaseCheck(ident, studio.epoch + 900, owner_wait=True),
    )
    assert studio.calls == []


def test_verified_orphan_keeps_grace_across_calls_and_records_exit(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    assert resource_cases.tracked_cases(studio.path, (ident,)) == {ident}
    studio.passes(9)
    early = studio.follow(ident, "exclusive")
    assert (early["reason"], early["next_check_at"]) == ("owner_adoption_grace", studio.epoch + 60)
    studio.passes(1)
    withheld = studio.follow(ident, "exclusive", allowed=False)
    assert withheld["reason"] == "action_authorization_unavailable"
    result = studio.follow(ident, "exclusive")
    assert result["phase"] == "term_sent"
    assert studio.due(30) == (resource_cases.CaseCheck(ident, studio.epoch + 30),)
    studio.passes(1)
    studio.target = False
    result = studio.follow(ident)
    assert (result["status"], result["reason"]) == ("exited", "exit_after_signal_request")
    assert result["post_cpu"] == pytest.approx(0.9)
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_owned_orphan_subtree_can_be_verified(studio: Studio) -> None:
    studio.subtree = True
    ident = orphan_after_load(studio)
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_adoption_claim_vetoes_term_and_persists_across_case_episodes(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(3)
    claim = resource_cases.adopt_case(studio.path, ident, ADOPTER)
    assert claim["status"] == "adopted"
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["status"] == "adopted"
    studio.rate_ns = 0
    studio.passes(1)
    studio.rate_ns = 900_000_000
    studio.passes(12)
    next_id = studio.finding()
    assert next_id != ident
    assert studio.follow(next_id, "exclusive")["reason"] == "adoption_recorded"
    assert studio.calls == []


def test_reused_pid_is_observed_as_original_exit(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.target_started += 500
    result = studio.follow(ident, "exclusive")
    assert (result["status"], result["reason"]) == ("exited", "exit_without_accepted_signal")
    assert studio.calls == []


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("unrecorded_end", "owner_end_unverified"),
        ("uid_scope_partial", "process_inventory_incomplete"),
        ("protected_service", "protected_process"),
        ("no_strong_pin", "owned_lifetime_unverified"),
    ],
)
def test_incomplete_or_excluded_cases_never_signal(
    studio: Studio,
    case: str,
    reason: str,
) -> None:
    studio.passes(22, enroll=case != "no_strong_pin")
    ident = studio.finding()
    studio.orphan(ended=case != "unrecorded_end")
    if case == "uid_scope_partial":
        studio.complete = False
    elif case == "protected_service":
        studio.name = "qemu-system-aarch64"
    studio.passes(1)
    result = studio.follow(ident, "exclusive")
    assert result["reason"] == reason
    assert studio.calls == []


def test_force_action_waits_and_requires_fresh_review(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.step(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.step(21)
    assert studio.follow(ident)["reason"] == "exclusive_workload_review_required"
    assert studio.follow(ident, "exclusive")["phase"] == "kill_sent"
    studio.target = False
    assert studio.follow(ident)["reason"] == "exit_after_signal_request"
    assert [signum for _, signum in studio.calls] == [SIGTERM, SIGKILL]


def test_crash_leaves_intent_and_reobserves_original_before_retry(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.interrupt = True
    with pytest.raises(OSError, match="fixture stopped after signal"):
        studio.follow(ident, "exclusive")
    assert studio.due(60) == (resource_cases.CaseCheck(ident, studio.epoch + 60),)
    studio.interrupt = False
    studio.target = False
    assert studio.follow(ident)["reason"] == "exit_after_uncertain_delivery"
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_failed_term_is_retried_but_never_escalated_to_kill(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.send_result = "failed"
    assert studio.follow(ident, "exclusive")["phase"] == "term_failed"
    studio.passes(1)
    assert studio.follow(ident, "exclusive")["phase"] == "term_failed"
    studio.passes(1)
    assert studio.follow(ident, "exclusive")["status"] == "survived"
    assert [signum for _, signum in studio.calls] == [SIGTERM, SIGTERM]


def test_adoption_after_term_prevents_force_action(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    assert resource_cases.adopt_case(studio.path, ident, ADOPTER)["reason"] == "live_session_claim"
    studio.passes(1)
    result = studio.follow(ident, "exclusive")
    assert result["status"] == "adopted"
    assert result["phase"] == "term_sent"
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_reboot_resolves_pending_action_without_touching_same_pid(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.boot = "replacement-boot"
    studio.passes(1)
    result = studio.follow(ident, "exclusive")
    assert result["status"] == "boot_changed"
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_new_owner_from_history_vetoes_even_without_a_recorded_adopt_command(
    studio: Studio,
) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.step(60)
    resource_history.record(studio.path, studio.sample(), {PID: ADOPTER}, ())
    result = studio.follow(ident, "exclusive")
    assert result["reason"] == "current_fleet_owner"
    assert result["adoption"] == {"at": studio.epoch, "owner": list(ADOPTER), "reason": "adopted"}
    assert studio.calls == []


def test_recheck_at_dispatch_can_veto_committed_intent(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    decisions = iter((True, False))
    result = resource_cases.follow_case(
        studio.path,
        ident,
        launch_dir=studio.launches,
        bindings=studio.bindings,
        disposition="exclusive",
        evidence=REF,
        authorize=lambda: next(decisions),
    )
    assert result["reason"] == "action_preflight_changed"
    audit = cast(list[dict[str, object]], result["audit"])
    assert ("term_result", "action_preflight_changed") in {
        (event["event"], event["value"]) for event in audit
    }
    assert studio.calls == []


def test_transient_coverage_failure_rechecks_are_bounded(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.complete = False
    for delay in (60, 120, 240):
        result = studio.follow(ident, "exclusive")
        assert (result["reason"], result["next_check_at"]) == (
            "process_inventory_incomplete",
            studio.epoch + delay,
        )
        assert studio.follow(ident, "exclusive")["next_check_at"] == result["next_check_at"]
        studio.step(delay)
    result = studio.follow(ident, "exclusive")
    assert result["next_check_at"] is None
    assert result["rechecks"] == 3
    assert studio.calls == []


def test_transient_after_term_keeps_exact_exit_check(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.step(10)
    monkeypatch.setattr(resource_cases, "check", lambda _: "unavailable")
    result = studio.follow(ident, "exclusive")
    assert (result["reason"], result["next_check_at"]) == ("lifetime_unverified", studio.epoch + 20)
    monkeypatch.setattr(resource_cases, "check", studio.check)
    studio.target = False
    studio.step(20)
    assert studio.follow(ident)["reason"] == "exit_after_signal_request"
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_sleep_after_latest_sample_breaks_eligibility(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.step(20)
    studio.sleep_seconds += 15
    result = studio.follow(ident, "exclusive")
    assert result["reason"] == "sleep_since_cpu_reading"
    assert result["absent_elapsed"] is None
    assert studio.calls == []


def test_sleep_during_final_preflight_withholds_signal(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    clock_results = iter(
        (
            (float(studio.elapsed), float(studio.elapsed)),
            (studio.elapsed + 3.0, float(studio.elapsed)),
        )
    )
    monkeypatch.setattr(resource_cases, "boot_clocks", lambda: next(clock_results))
    result = studio.follow(ident, "exclusive")
    assert result["reason"] == "sleep_since_cpu_reading"
    assert result["phase"] == "observing"
    assert studio.calls == []


def test_untrusted_or_unrelated_workload_reference_withholds_both_signals(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    for forged in ("cb_123456789abc", "run:" + "0" * 32):
        result = resource_cases.follow_case(
            studio.path,
            ident,
            launch_dir=studio.launches,
            bindings=studio.bindings,
            disposition="exclusive",
            evidence=forged,
            authorize=lambda: True,
        )
        assert result["reason"] == "exclusive_workload_evidence_unverified"
        assert result["phase"] == "observing"
    assert studio.calls == []


def test_full_protected_executable_stops_force_even_under_different_short_name(
    studio: Studio,
) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.step(35)
    studio.executable = "com.apple.CoreSimulator.CoreSimulatorService"
    result = studio.follow(ident, "exclusive")
    assert (result["status"], result["reason"]) == ("excluded", "protected_process")
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_exit_during_force_preflight_is_audited_as_after_term(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.step(35)
    authorizations = 0

    def authorize() -> bool:
        nonlocal authorizations
        authorizations += 1
        if authorizations == 2:
            studio.target = False
        return True

    result = resource_cases.follow_case(
        studio.path,
        ident,
        launch_dir=studio.launches,
        bindings=studio.bindings,
        disposition="exclusive",
        evidence=REF,
        authorize=authorize,
    )
    assert result["reason"] == "exit_after_term_before_force_request"
    audit = cast(list[dict[str, object]], result["audit"])
    assert ("kill_result", "gone_before_dispatch") in {
        (event["event"], event["value"]) for event in audit
    }
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_cpu_finding_closes_during_term_grace_but_exit_is_still_checked(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.step(45)
    at = studio.epoch
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.rate_ns = 0
    studio.step(15)
    studio.record()
    assert resource_history.process_finding(studio.path, ident) is None
    early = studio.follow(ident, "exclusive")
    assert (early["status"], early["next_check_at"]) == ("waiting", at + 30)
    assert early["post_cpu"] == 0.0
    studio.target = False
    studio.step(15)
    assert studio.follow(ident)["reason"] == "exit_after_signal_request"
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_case_report_retains_first_claim_and_terminal_veto(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    first = resource_cases.adopt_case(studio.path, ident, ADOPTER)
    assert first["adoption"] == {"at": studio.epoch, "owner": list(ADOPTER), "reason": "adopted"}
    assert resource_cases.adopt_case(studio.path, ident, ADOPTER) == first
    with pytest.raises(ValueError, match="already claimed by another session"):
        resource_cases.adopt_case(studio.path, ident, ORIGINAL)
    assert resource_cases.case_report(studio.path, ident) == first


@pytest.mark.parametrize("matching", [True, False])
def test_dispatch_exit_only_verifies_the_captured_cohort(
    studio: Studio,
    monkeypatch: pytest.MonkeyPatch,
    matching: bool,
) -> None:
    studio.passes(13)
    ident = studio.finding()
    studio.orphan(ended=False)
    studio.passes(1)
    source = resource_owners.read_inventory
    pins = {
        Kind.PI: DispatchMember(NONCE if matching else "d" * 32, Generation(ROOT, ROOT_START), None)
    }
    attempt = DispatchAttempt(
        (AGENT, "pi", LAUNCH),
        "verified_exit",
        SESSION,
        pins,
        None,
        "verified",
        studio.epoch,
    )

    def read_inventory(
        directory: Path,
        bindings: Path,
    ) -> tuple[resource_owners.Inventory | None, tuple[str, ...]]:
        original, issues = source(directory, bindings)
        return (replace(original, attempts=(attempt,)) if original is not None else None), issues

    monkeypatch.setattr(resource_case_evidence, "read_inventory", read_inventory)
    result = studio.follow(ident)
    if matching:
        assert (result["reason"], result["end_evidence"]) == (
            "owner_adoption_grace",
            "dispatch_verified_exit",
        )
        studio.passes(10)
        assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
        assert [signum for _, signum in studio.calls] == [SIGTERM]
    else:
        assert (result["reason"], result["end_evidence"]) == ("owner_end_unverified", None)
        assert studio.calls == []


def test_audit_headroom_is_required_before_action(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    monkeypatch.setattr(resource_cases_store, "action_room", lambda _: False)
    result = studio.follow(ident, "exclusive")
    assert result["reason"] == "case_store_capacity"
    assert result["phase"] == "observing"
    assert studio.calls == []


def test_recent_native_cpu_cooldown_withholds_initial_term(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.rate_ns = 0
    studio.step(25)
    result = studio.follow(ident, "exclusive")
    assert result["reason"] == "recent_cpu_below_threshold"
    assert result["phase"] == "observing"
    assert studio.calls == []


def test_long_build_remains_with_live_owner(studio: Studio) -> None:
    studio.name = "ninja"
    studio.executable = "ninja"
    studio.passes(25)
    result = studio.follow(studio.finding(), "exclusive")
    assert result["status"] == "owner_live"
    assert result["cpu_seconds"] == 24 * 60
    assert studio.calls == []


def test_reparented_descendant_keeps_protected_build_ancestry(studio: Studio) -> None:
    studio.subtree = True
    studio.subtree_executable = "cargo"
    studio.passes(13)
    ident = studio.finding()
    studio.orphan()
    studio.subtree = False
    studio.passes(1)
    result = studio.follow(ident, "exclusive")
    assert (result["status"], result["reason"]) == ("excluded", "protected_ancestor")
    pin = cast(dict[str, object], result["owned_lifetime"])
    assert pin["exclusion_executable"] == "cargo"
    assert studio.calls == []


def test_independent_recorded_run_can_stop_without_inventing_a_native_owner(
    studio: Studio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio.orphan()
    studio.passes(13)
    ident = studio.finding()
    life = Lifetime(BOOT, PID, TARGET_START, UID, 20 + PID)
    supervisor = Lifetime(BOOT, ROOT, ROOT_START * 1_000_000, UID, 20 + ROOT)
    record = RecordedRun(
        "run:" + "2" * 32,
        "1" * 32,
        "project/task",
        (AGENT, "codex", "a" * 8),
        life,
        supervisor,
        (supervisor,),
        "fixture",
        studio.epoch - 1200,
        "unit-tests",
    )
    monkeypatch.setattr(
        resource_cases,
        "lookup_run",
        lambda _, generation: record if generation == (BOOT, PID, TARGET_START) else None,
    )

    def verify_run(
        registered: RecordedRun,
        launches: Path,
        bindings: Path,
    ) -> resource_case_evidence.Verification:
        assert registered == record
        inventory, gaps = resource_owners.read_inventory(launches, bindings)
        assert not gaps
        return resource_case_evidence.Verification(
            "owner_absent",
            studio.epoch,
            float(studio.elapsed),
            inventory,
            f"recorded_run_end:{record.id}",
            awake=float(studio.elapsed),
            workload=(studio.reading(PID),),
        )

    monkeypatch.setattr(resource_cases, "verify_run", verify_run)
    assert studio.follow(ident)["reason"] == "owner_adoption_grace"
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["reason"] == "exclusive_workload_evidence_unverified"
    result = resource_cases.follow_case(
        studio.path,
        ident,
        launch_dir=studio.launches,
        bindings=studio.bindings,
        disposition="exclusive",
        evidence=record.id,
        authorize=lambda: True,
    )
    assert result["phase"] == "term_sent"
    assert result["owner"] is None
    assert result["recorded_run"] == record.id
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_idle_worker_after_term_does_not_receive_kill(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.step(25)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.rate_ns = 0
    studio.step(31)
    result = studio.follow(ident, "exclusive")
    assert result["reason"] == "recent_cpu_below_threshold"
    assert result["phase"] == "term_sent"
    assert [signum for _, signum in studio.calls] == [SIGTERM]


@pytest.mark.parametrize("clock_step", ["wall", "sleep"])
def test_elapsed_and_awake_grace_survive_a_closed_finding(studio: Studio, clock_step: str) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    studio.step(45)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.rate_ns = 0
    studio.step(15)
    studio.record()
    assert resource_history.process_finding(studio.path, ident) is None
    if clock_step == "wall":
        studio.epoch += 3600
    else:
        studio.step(90)
        studio.sleep_seconds += 90
    pending = studio.follow(ident, "exclusive")
    assert (pending["status"], pending["next_check_at"]) == ("waiting", studio.epoch + 15)
    studio.step(15)
    assert studio.follow(ident, "exclusive")["status"] == "survived"
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_busy_history_rearms_an_already_due_case(studio: Studio) -> None:
    ident = orphan_after_load(studio)
    studio.step(600)
    assert studio.due() == (resource_cases.CaseCheck(ident, studio.epoch),)
    with closing(sqlite3.connect(studio.path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        result = studio.follow(ident)
    assert (result["reason"], result["rechecks"], result["next_check_at"]) == (
        "case_observation_unavailable",
        1,
        studio.epoch + 60,
    )
    assert studio.due() == ()
    assert studio.due(60) == (resource_cases.CaseCheck(ident, studio.epoch + 60),)
    assert studio.calls == []


def test_native_probe_exception_rearms_due_term_with_bounded_retries(
    studio: Studio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    assert studio.follow(ident, "exclusive")["phase"] == "term_sent"
    studio.step(30)

    def unavailable() -> Sample:
        raise OSError(errno.EIO, "fixture native probe unavailable")

    monkeypatch.setattr(resource_case_evidence, "collect", unavailable)
    for count, delay in enumerate((60, 120, 240), start=1):
        result = studio.follow(ident, "exclusive")
        assert (result["phase"], result["reason"], result["rechecks"]) == (
            "term_sent",
            "case_observation_unavailable",
            count,
        )
        assert studio.due(delay) == (resource_cases.CaseCheck(ident, studio.epoch + delay),)
        studio.step(delay)
    terminal = studio.follow(ident, "exclusive")
    assert (terminal["phase"], terminal["next_check_at"]) == ("term_sent", None)
    assert [signum for _, signum in studio.calls] == [SIGTERM]


@pytest.mark.parametrize("orphaned", [True, False])
def test_successful_owner_or_grace_check_resets_failure_streak(
    studio: Studio, orphaned: bool
) -> None:
    if orphaned:
        ident = orphan_after_load(studio)
    else:
        studio.passes(13)
        ident = studio.finding()
    studio.complete = False
    assert studio.follow(ident)["rechecks"] == 1
    studio.complete = True
    recovered = studio.follow(ident)
    assert recovered["reason"] == ("owner_adoption_grace" if orphaned else "owner_live")
    assert recovered["rechecks"] == 0
    studio.complete = False
    failed = studio.follow(ident)
    assert (failed["rechecks"], failed["next_check_at"]) == (1, studio.epoch + 60)


def test_dispatch_rechecks_authorization_inventory_and_workload_after_last_write(
    studio: Studio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ident = orphan_after_load(studio)
    studio.passes(10)
    observed = []
    save = resource_cases_store.save
    unchanged = resource_owners.Inventory.unchanged
    final_workload = resource_case_evidence.final_workload

    def trace_save(db: sqlite3.Connection, case: resource_cases_store.Case) -> None:
        save(db, case)
        observed.append("write")

    def trace_inventory(
        inventory: resource_owners.Inventory, directory: Path, bindings: Path
    ) -> bool:
        observed.append("inventory")
        return unchanged(inventory, directory, bindings)

    def trace_workload(verification: resource_case_evidence.Verification) -> ProcessReading | None:
        observed.append("workload")
        return final_workload(verification)

    def authorize() -> bool:
        observed.append("authorization")
        return True

    def send(lifetime: Lifetime, signum: int) -> SignalResult:
        last_write = max(i for i, stage in enumerate(observed) if stage == "write")
        assert observed[last_write + 1 :] == ["authorization", "inventory", "workload"]
        return studio.send(lifetime, signum)

    monkeypatch.setattr(resource_cases_store, "save", trace_save)
    monkeypatch.setattr(resource_owners.Inventory, "unchanged", trace_inventory)
    monkeypatch.setattr(resource_cases, "final_workload", trace_workload)
    monkeypatch.setattr(resource_cases, "signal_lifetime", send)
    assert (
        resource_cases.follow_case(
            studio.path,
            ident,
            launch_dir=studio.launches,
            bindings=studio.bindings,
            disposition="exclusive",
            evidence=REF,
            authorize=authorize,
        )["phase"]
        == "term_sent"
    )
    assert [signum for _, signum in studio.calls] == [SIGTERM]


def test_follow_retries_a_brief_case_lock_conflict(
    studio: Studio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ident = orphan_after_load(studio)
    flock = fcntl.flock
    attempts = 0

    def busy_once(fd: int, flags: int) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise BlockingIOError(errno.EWOULDBLOCK, "fixture case state is busy")
        flock(fd, flags)

    monkeypatch.setattr(fcntl, "flock", busy_once)
    result = studio.follow(ident)
    assert (attempts, result["status"], result["reason"]) == (2, "waiting", "owner_adoption_grace")
