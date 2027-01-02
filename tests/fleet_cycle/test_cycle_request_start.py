import json
from dataclasses import replace
from pathlib import Path

import pytest

from fixtures.cycle_wire import ID, STARTED, A, B, Fleet
from slimemold.fleet_cycle import cycle_record, cycle_request_start
from slimemold.fleet_cycle.cycle_record import Asked, Cycle
from slimemold.fleet_cycle.cycle_request_start import (
    BACK_WITHIN,
    NAME,
    SEEN_NAME,
    Note,
    Step,
    arm,
    drop,
    gave_up,
    load,
    load_seen,
    save,
    save_seen,
    step,
)
from slimemold.fleet_cycle.cycle_start import DONE, WAITING
from slimemold.runtime import start_record
from slimemold.runtime.start_record import StartRecord

GONE = Cycle(
    ID,
    1_797_494_400,
    (
        Asked("alder", A, "claude", 10, STARTED, "rung", "cb_00000000000a", 0, 950),
        Asked("birch", B, "pi", 20, STARTED, "rung", "cb_00000000000b", 0, 950),
    ),
)
OTHER = "cd" * 16
RUN = "5" * 32
ALL_BACK = "Start after shutdown abcdef01: all 2 agents are running."
STALE = "the shutdown it names is no longer the one on record"


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    found = Fleet(tmp_path, "alder", "birch", wait=30)
    found.wire.stopped("alder", A)
    found.wire.stopped("birch", B)
    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", found.wire)
    cycle_record.save(tmp_path / cycle_record.NAME, GONE)
    arm(tmp_path / NAME, ID)
    return found


def stepped(fleet: Fleet, held: str | None = None) -> Step | None:
    return step(fleet.services(), fleet.directory, fleet.console, RUN, lambda: held)


def test_a_note_is_read_back_as_it_was_saved(tmp_path: Path) -> None:
    save(tmp_path / NAME, Note(ID, 1234))
    assert load(tmp_path / NAME) == Note(ID, 1234)
    assert load(tmp_path / "absent.json") is None


@pytest.mark.parametrize(
    ("text", "mode", "reason"),
    [
        ("{", 0o600, "Expecting property name"),
        ("[]", 0o600, "unexpected note"),
        ('"no version"', 0o600, "unexpected note"),
        ('{"version": 2, "cycle": "x", "asked_at": null}', 0o600, "written by another version"),
        (json.dumps({"version": 1, "cycle": ID}), 0o600, "unexpected note"),
        (json.dumps({"version": 1, "cycle": ID, "asked_at": None, "more": 1}), 0o600, "unexpect"),
        (json.dumps({"version": 1, "cycle": "abc", "asked_at": None}), 0o600, "unexpected note"),
        (json.dumps({"version": 1, "cycle": 5, "asked_at": None}), 0o600, "unexpected note"),
        (json.dumps({"version": 1, "cycle": ID, "asked_at": -1}), 0o600, "unexpected note"),
        (json.dumps({"version": 1, "cycle": ID, "asked_at": "1"}), 0o600, "unexpected note"),
        (cycle_request_start.encode(Note(ID)), 0o644, f"not a usable {NAME}"),
        ("x" * 2000, 0o600, "exceeds its size limit"),
    ],
)
def test_a_note_that_cannot_be_read_or_trusted_is_refused_with_the_cause(
    text: str, mode: int, reason: str, tmp_path: Path
) -> None:
    (tmp_path / NAME).write_text(text)
    (tmp_path / NAME).chmod(mode)
    with pytest.raises(ValueError, match=f"unreadable {NAME} .*{reason}"):
        load(tmp_path / NAME)


def test_arming_writes_once_and_replaces_whatever_else_is_there(tmp_path: Path) -> None:
    path = tmp_path / NAME
    arm(path, ID)
    first = path.stat().st_ino
    arm(path, ID)
    assert path.stat().st_ino == first and load(path) == Note(ID)
    for other in (cycle_request_start.encode(Note(ID, 50)), "{"):
        path.write_text(other)
        path.chmod(0o600)
        arm(path, ID)
        assert load(path) == Note(ID)
    path.unlink()
    path.mkdir()
    (path / "kept").write_text("x")
    arm(path, ID)
    assert load(path) == Note(ID)
    assert [found.read_text() for found in tmp_path.glob(f"{NAME}.*/kept")] == ["x"]
    arm(path, OTHER)
    assert load(path) == Note(OTHER)


def test_without_a_note_nothing_is_asked_or_started(fleet: Fleet) -> None:
    (fleet.directory / NAME).unlink()
    assert stepped(fleet) is None and fleet.wire.calls == []


def test_the_first_step_marks_the_note_before_it_asks_and_does_not_wait(fleet: Fleet) -> None:
    seen: list[Note | None] = []

    def before(argv: list[str]) -> None:
        if argv[1] == "launch":
            seen.append(load(fleet.directory / NAME))

    fleet.wire.before = before
    assert stepped(fleet) == Step({"cycle": ID, "status": "requested"})
    assert seen == [Note(ID, 1000), Note(ID, 1000)]
    assert fleet.wire.launched() == ["alder", "birch"]
    assert fleet.at == 1000
    assert load(fleet.directory / NAME) == Note(ID, 1000)


def test_a_later_step_reports_the_agents_back_and_puts_note_and_record_away(fleet: Fleet) -> None:
    stepped(fleet)
    fleet.at += 60
    fleet.wire.settle()
    assert stepped(fleet) == Step(
        {"cycle": ID, "status": "back", "reason": ALL_BACK},
        f"The clock's start after the requested shutdown is complete. {ALL_BACK}",
    )
    assert not (fleet.directory / NAME).exists() and (fleet.directory / DONE).exists()
    assert len(fleet.wire.launches) == 2


def test_agents_found_running_at_the_first_step_are_back_at_once(fleet: Fleet) -> None:
    fleet.wire.running("alder", "new-alder")
    fleet.wire.running("birch", "new-birch")
    found = stepped(fleet)
    assert found is not None and found.event["status"] == "back"
    assert fleet.wire.launched() == [] and not (fleet.directory / NAME).exists()


def test_an_agent_is_asked_once_however_long_it_stays_away(fleet: Fleet) -> None:
    fleet.wire.starting = {"alder": "refused"}
    stepped(fleet)
    fleet.at += BACK_WITHIN - 1
    fleet.wire.settle()
    assert stepped(fleet) is None
    assert fleet.wire.launched() == ["alder", "birch"]
    assert load(fleet.directory / NAME) == Note(ID, 1000)


@pytest.mark.parametrize("later", [BACK_WITHIN, -1])
def test_agents_not_back_in_time_are_reported_once_with_what_to_run(
    later: int, fleet: Fleet
) -> None:
    fleet.wire.starting = {"alder": "refused"}
    stepped(fleet)
    fleet.at += later
    fleet.wire.settle()
    found = stepped(fleet)
    assert found is not None
    assert (found.event["cycle"], found.event["status"]) == (ID, "overdue")
    assert str(found.event["reason"]).startswith("Start after shutdown abcdef01: 1 of 2 agents")
    assert found.alert is not None and found.alert.startswith(
        "The clock's start after the requested shutdown is not complete after 300 seconds, "
        "and it does not go on with it. Start after shutdown abcdef01: 1 of 2 agents are running"
    )
    assert "Run `slimemold cycle start` once it is clear." in found.alert
    assert "Run this again" in str(found.event["reason"])
    assert not (fleet.directory / NAME).exists()
    assert cycle_record.load(fleet.directory / cycle_record.NAME) == GONE
    assert stepped(fleet) is None and fleet.wire.launched() == ["alder", "birch"]


def test_while_starts_are_held_nobody_is_asked_and_the_note_still_runs_out(fleet: Fleet) -> None:
    assert stepped(fleet, held="starts are no longer allowed") == Step(
        {"cycle": ID, "status": "requested"}
    )
    assert fleet.wire.launched() == []
    fleet.at += BACK_WITHIN
    found = stepped(fleet)
    assert found is not None and found.event["status"] == "overdue"
    assert fleet.wire.launched() == []


@pytest.mark.parametrize("record", ["put away", "another"])
def test_a_note_for_a_shutdown_no_longer_on_record_is_dropped(record: str, fleet: Fleet) -> None:
    if record == "put away":
        (fleet.directory / cycle_record.NAME).replace(fleet.directory / DONE)
    else:
        cycle_record.save(fleet.directory / cycle_record.NAME, replace(GONE, id=OTHER))
    assert stepped(fleet) == Step({"cycle": ID, "status": "ignored", "reason": STALE})
    assert fleet.wire.calls == [] and not (fleet.directory / NAME).exists()


def test_a_note_that_cannot_be_read_is_dropped_and_starts_nobody(fleet: Fleet) -> None:
    (fleet.directory / NAME).write_text("{")
    found = stepped(fleet)
    assert found is not None and found.alert is None
    assert found.event["status"] == "ignored"
    assert str(found.event["reason"]).startswith(f"unreadable {NAME} (Expecting ")
    assert fleet.wire.calls == [] and not (fleet.directory / NAME).exists()


def test_giving_up_drops_the_note_and_says_what_to_run(fleet: Fleet) -> None:
    found = gave_up(fleet.directory, "failed", ValueError("no room"))
    assert found == Step(
        {"status": "failed", "reason": "no room"},
        "The clock's start after the requested shutdown failed: no room. It does not go on "
        "with it. Run `slimemold cycle start` to see which agents are running.",
    )
    assert not (fleet.directory / NAME).exists()


def test_giving_up_on_a_note_that_cannot_be_removed_alerts_nobody(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stuck(path: Path) -> None:
        raise PermissionError("not allowed")

    monkeypatch.setattr(cycle_request_start, "drop", stuck)
    found = gave_up(fleet.directory, "failed", ValueError("no room"))
    assert found.alert is None and found.event["status"] == "failed"
    assert str(found.event["reason"]).startswith("its note stays (")
    assert str(found.event["reason"]).endswith("; no room")


def test_the_asking_is_dated_by_the_wall_clock_and_bounded_at_two_minutes(fleet: Fleet) -> None:
    fleet.wire.starting = {"alder": "stalls", "birch": "stalls"}
    fleet.console = replace(fleet.console, now=lambda: 5000.0)
    assert stepped(fleet) == Step({"cycle": ID, "status": "requested"})
    assert fleet.wire.launched() == ["alder", "birch"]
    assert fleet.at == 1120
    assert load(fleet.directory / NAME) == Note(ID, 5000)


def test_a_shutdown_that_recorded_nobody_is_complete_and_says_that_nothing_was_started(
    fleet: Fleet,
) -> None:
    cycle_record.save(fleet.directory / cycle_record.NAME, replace(GONE, sessions=()))
    found = stepped(fleet)
    assert found is not None and found.event["status"] == "back"
    assert found.alert == (
        "The clock's start after the requested shutdown is complete. Start after shutdown "
        "abcdef01: nothing was started. The shutdown recorded no session."
    )


def test_a_failure_that_ends_in_a_full_stop_reads_as_one_sentence(fleet: Fleet) -> None:
    found = gave_up(fleet.directory, "failed", ValueError("no record. The last start completed."))
    assert found.alert is not None and "completed. It does not go on" in found.alert


def _write_start_record(  # noqa: PLR0913
    directory: Path,
    agent: str,
    *,
    state: str = "live",
    session_id: str | None = "new-alder",
    source: str = "cycle",
    cause: str = f"cycle {ID[:8]}",
    created_at: int = 1000,
    attempt_id: str = "att-alder-1",
) -> None:
    start_record.save(
        directory,
        StartRecord(
            agent=agent,
            attempt_id=attempt_id,
            state=state,  # type: ignore[arg-type]
            source=source,  # type: ignore[arg-type]
            harness="claude",
            created_at=created_at,
            deadline=created_at + 120,
            updated_at=created_at,
            cause=cause,
            session_id=session_id,
            reason="spawn_failed" if state == "failed" else None,
        ),
    )


def _write_launch_record(  # noqa: PLR0913
    directory: Path,
    agent: str,
    session_id: str | None,
    *,
    started_at: int = 1002,
    ended_at: int | None = 1044,
    launch_id: str | None = None,
    member_id: str | None = None,
    harness: str = "claude",
) -> Path:
    launches = directory / "launches"
    launches.mkdir(mode=0o700, exist_ok=True)
    launches.chmod(0o700)
    lid = launch_id or ("1" * 32 if harness != "codex" else "1" * 8)
    mid = member_id or ("2" * 32)
    kind = "codex-server" if harness == "codex" else harness
    doc: dict[str, object] = {
        "schema_version": 1,
        "agent": agent,
        "launch_id": lid,
        "harness": harness,
        "member": kind,
        "member_id": mid,
        "owner": {"pid": 100, "started_at": started_at - 1},
        "child": None
        if harness in ("pi", "antigravity")
        else {"pid": 101, "started_at": started_at},
        "session_id": session_id,
        "home": None,
        "ended_at": ended_at,
    }
    path = launches / f"{agent}.{lid}.{kind}.{mid}.json"
    path.write_text(json.dumps(doc) + "\n")
    path.chmod(0o600)
    return path


def test_note_schema_stays_v1_and_drop_or_arm_removes_sidecar(fleet: Fleet) -> None:
    save(fleet.directory / NAME, Note(ID, 1000))
    raw = json.loads((fleet.directory / NAME).read_text())
    assert set(raw.keys()) == {"version", "cycle", "asked_at"}
    save_seen(fleet.directory, ID, 1000, {"alder": "new-alder"})
    assert (fleet.directory / SEEN_NAME).exists()
    arm(fleet.directory / NAME, OTHER)
    assert not (fleet.directory / SEEN_NAME).exists()
    save_seen(fleet.directory, OTHER, 1000, {"alder": "new-alder"})
    drop(fleet.directory / NAME)
    assert not (fleet.directory / NAME).exists() and not (fleet.directory / SEEN_NAME).exists()


def test_only_recheck_leaves_unasked_note_and_launches_nobody(fleet: Fleet) -> None:
    assert (
        step(fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True)
        is None
    )
    assert fleet.wire.calls == []
    assert load(fleet.directory / NAME) == Note(ID, None)


def test_quick_return_observed_then_exited_completes_without_retry_or_clean_claim(
    fleet: Fleet,
) -> None:
    fleet.wire.starting = {"birch": "stuck"}
    assert stepped(fleet) == Step({"cycle": ID, "status": "requested"})
    fleet.at += 5
    fleet.wire.settle()
    assert stepped(fleet) is None
    assert load_seen(fleet.directory, ID, 1000) == {"alder": "new-alder"}

    fleet.at += 37
    fleet.wire.stopped("alder", "new-alder")
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    found = step(
        fleet.services(), fleet.directory, fleet.console, "6" * 32, lambda: None, only_recheck=True
    )
    assert found is not None
    assert found.event["status"] == "back"
    assert found.event["exited"] == ["alder"]
    assert "returned and since exited (exit reason unknown): alder" in str(found.event["reason"])
    assert "all 2 agents are running" not in str(found.event["reason"])
    assert "Do not assume those exits were clean" in str(found.alert)
    assert "Run `slimemold cycle start`" not in str(found.alert)
    assert fleet.wire.launched() == ["alder", "birch"]
    assert not (fleet.directory / NAME).exists()
    assert not (fleet.directory / SEEN_NAME).exists()
    assert (fleet.directory / DONE).exists()


def test_bound_and_exited_before_first_recheck_uses_live_start_record_and_end_proof(
    fleet: Fleet,
) -> None:
    save(fleet.directory / NAME, Note(ID, 1000))
    fleet.wire.agents["alder"] = {
        "state": "failed",
        "session_id": "new-alder",
        "cause": "start att-alder-1",
        "detail": "process exited",
    }
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    _write_start_record(
        fleet.directory, "alder", state="live", session_id="new-alder", created_at=1000
    )
    fleet.at = 1045
    found = step(
        fleet.services(), fleet.directory, fleet.console, "6" * 32, lambda: None, only_recheck=True
    )
    assert found is not None and found.event["status"] == "back"
    assert found.event["exited"] == ["alder"]
    assert fleet.wire.launched() == []


def test_cleared_binding_with_live_start_record_requires_closed_launch_record(
    fleet: Fleet,
) -> None:
    save(fleet.directory / NAME, Note(ID, 1000))
    fleet.wire.agents["alder"] = None
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    _write_start_record(
        fleet.directory, "alder", state="live", session_id="new-alder", created_at=1000
    )
    fleet.at = 1045

    assert (
        step(fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True)
        is None
    )
    launch = _write_launch_record(
        fleet.directory, "alder", "new-alder", started_at=1002, ended_at=None
    )
    assert (
        step(fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True)
        is None
    )

    launch.unlink()
    _write_launch_record(fleet.directory, "alder", "new-alder", started_at=1002, ended_at=1044)
    found = step(
        fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True
    )
    assert (
        found is not None and found.event["status"] == "back" and found.event["exited"] == ["alder"]
    )


def test_seen_live_with_bare_absence_requires_closed_launch_record(fleet: Fleet) -> None:
    save(fleet.directory / NAME, Note(ID, 1000))
    save_seen(fleet.directory, ID, 1000, {"alder": "new-alder"})
    fleet.wire.agents["alder"] = None
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    fleet.at = 1045

    assert (
        step(fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True)
        is None
    )
    _write_launch_record(fleet.directory, "alder", "new-alder", started_at=1002, ended_at=1044)
    found = step(
        fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True
    )
    assert (
        found is not None and found.event["status"] == "back" and found.event["exited"] == ["alder"]
    )


def test_unmanaged_codex_exit_requires_closed_launch_beyond_short_cause(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    save(fleet.directory / NAME, Note(ID, 1000))
    fleet.wire.agents["alder"] = {
        "state": "failed",
        "session_id": "new-codex",
        "cause": f"cycle {ID[:8]}",
        "detail": "app server exited",
    }
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    monkeypatch.setattr("slimemold.scheduler.clock_io.server_gone", lambda env, agent, sid: True)
    fleet.at = 1045

    assert (
        step(fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True)
        is None
    )
    _write_launch_record(
        fleet.directory, "alder", "new-codex", started_at=1002, ended_at=1044, harness="codex"
    )
    found = step(
        fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True
    )
    assert (
        found is not None and found.event["status"] == "back" and found.event["exited"] == ["alder"]
    )


def _set_alder_session(fleet: Fleet, session_id: str) -> None:
    alder = fleet.wire.agents["alder"]
    assert alder is not None
    alder["session_id"] = session_id


def _seed_unverified_case(fleet: Fleet, case: str) -> None:  # noqa: PLR0912
    match case:
        case "launch_record_only":
            _write_launch_record(
                fleet.directory, "alder", "new-alder", started_at=1002, ended_at=1044
            )
        case "opening_start_record":
            _write_start_record(fleet.directory, "alder", state="opening", created_at=1000)
            _write_launch_record(
                fleet.directory, "alder", "new-alder", started_at=1002, ended_at=1044
            )
        case "announced_start_record":
            _write_start_record(fleet.directory, "alder", state="announced", created_at=1000)
        case "failed_start_record":
            _write_start_record(fleet.directory, "alder", state="failed", created_at=1000)
        case "stale_created_at":
            _write_start_record(fleet.directory, "alder", state="live", created_at=999)
        case "wrong_source":
            _write_start_record(
                fleet.directory, "alder", state="live", source="manual", created_at=1000
            )
        case "wrong_cause":
            _write_start_record(
                fleet.directory, "alder", state="live", cause="cycle deadbeef", created_at=1000
            )
        case "prior_session_id":
            _write_start_record(
                fleet.directory, "alder", state="live", session_id=A, created_at=1000
            )
            _set_alder_session(fleet, A)
        case "conflicting_ended_session":
            _write_start_record(
                fleet.directory, "alder", state="live", session_id="new-alder", created_at=1000
            )
            _set_alder_session(fleet, "other-alder")
        case "newer_non_live_vetoes_seen":
            save_seen(fleet.directory, ID, 1000, {"alder": "new-alder"})
            _write_start_record(
                fleet.directory, "alder", state="opening", session_id="new-alder", created_at=1005
            )
        case "corrupt_seen_sidecar":
            (fleet.directory / SEEN_NAME).write_text("{")
            (fleet.directory / SEEN_NAME).chmod(0o600)
        case "world_readable_seen_sidecar":
            save_seen(fleet.directory, ID, 1000, {"alder": "new-alder"})
            (fleet.directory / SEEN_NAME).chmod(0o644)
        case "mismatched_seen_asked_at":
            save_seen(fleet.directory, ID, 999, {"alder": "new-alder"})


@pytest.mark.parametrize(
    "case",
    [
        "bare_non_codex_process_exited",
        "launch_record_only",
        "opening_start_record",
        "announced_start_record",
        "failed_start_record",
        "stale_created_at",
        "wrong_source",
        "wrong_cause",
        "prior_session_id",
        "conflicting_ended_session",
        "newer_non_live_vetoes_seen",
        "corrupt_seen_sidecar",
        "world_readable_seen_sidecar",
        "mismatched_seen_asked_at",
    ],
)
def test_stale_and_unverified_evidence_is_never_counted_as_returned(
    case: str, fleet: Fleet
) -> None:
    save(fleet.directory / NAME, Note(ID, 1000))
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    fleet.wire.agents["alder"] = {
        "state": "failed",
        "session_id": "new-alder",
        "cause": f"cycle {ID[:8]}",
        "detail": "process exited",
    }
    _seed_unverified_case(fleet, case)
    fleet.at = 1000 + BACK_WITHIN
    found = step(
        fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True
    )
    assert found is not None and found.event["status"] == "overdue"
    assert "exited" not in found.event
    assert "not back: alder" in str(found.event["reason"])


def test_exited_agent_alongside_failed_start_reports_both_distinctly_at_deadline(
    fleet: Fleet,
) -> None:
    fleet.wire.starting = {"birch": "refused"}
    assert stepped(fleet) == Step({"cycle": ID, "status": "requested"})
    fleet.at += 5
    fleet.wire.settle()
    assert stepped(fleet) is None
    fleet.at += 40
    fleet.wire.stopped("alder", "new-alder")
    assert (
        step(
            fleet.services(),
            fleet.directory,
            fleet.console,
            "6" * 32,
            lambda: None,
            only_recheck=True,
        )
        is None
    )

    fleet.at = 1000 + BACK_WITHIN
    found = step(
        fleet.services(), fleet.directory, fleet.console, "7" * 32, lambda: None, only_recheck=True
    )
    assert found is not None
    assert found.event["status"] == "overdue"
    assert found.event["exited"] == ["alder"]
    reason = str(found.event["reason"])
    assert "not back: birch" in reason
    assert "returned and since exited (exit reason unknown): alder" in reason
    assert "Do not assume those exits were clean" in reason
    assert "Run `slimemold cycle start` once it is clear." in str(found.alert)
    assert fleet.wire.launched() == ["alder", "birch"]
    assert not (fleet.directory / NAME).exists()
    assert not (fleet.directory / SEEN_NAME).exists()
    assert cycle_record.load(fleet.directory / cycle_record.NAME) == GONE


def test_excluded_and_held_agents_alongside_exited_agent_finish_and_keep_waiting(
    fleet: Fleet,
) -> None:
    cycle = Cycle(
        ID,
        1_797_494_400,
        (
            *GONE.sessions,
            Asked(
                "cedar", "0c0c0c0c-cccc", "claude", 30, STARTED, "rung", "cb_00000000000c", 0, 950
            ),
            Asked("dusk", "0d0d0d0d-dddd", "pi", 40, STARTED, "rung", "cb_00000000000d", 0, 950),
        ),
    )
    cycle_record.save(fleet.directory / cycle_record.NAME, cycle)
    fleet.wire.stopped("cedar", "0c0c0c0c-cccc")
    fleet.wire.stopped("dusk", "0d0d0d0d-dddd")
    fleet.recipients = frozenset({"alder", "birch", "cedar"})

    class HeldServices(type(fleet.services())):  # type: ignore[misc]
        def provider_hold(self, agent: str) -> str | None:
            return "waiting for provider" if agent == "cedar" else None

    services = HeldServices({}, fleet.recipients)
    save(fleet.directory / NAME, Note(ID, 1000))
    _write_start_record(
        fleet.directory, "alder", state="live", session_id="new-alder", created_at=1000
    )
    fleet.wire.agents["alder"] = {
        "state": "failed",
        "session_id": "new-alder",
        "cause": f"cycle {ID[:8]}",
        "detail": "process exited",
    }
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    fleet.at = 1045

    found = step(services, fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True)
    assert found is not None and found.event["status"] == "back"
    assert found.event["exited"] == ["alder"]
    reason = str(found.event["reason"])
    assert "Left out, not in clock_recipients: dusk." in reason
    assert "cedar was not started: waiting for provider." in reason
    assert "Run `slimemold cycle start` then to start what waits." in str(found.alert)
    assert not (fleet.directory / NAME).exists()
    waiting = cycle_record.load(fleet.directory / WAITING)
    assert waiting is not None and [s.agent for s in waiting.sessions] == ["cedar"]
    assert fleet.wire.launched() == []


def test_open_launch_record_vetoes_bellhop_confirmed_exit_for_same_session(fleet: Fleet) -> None:
    save(fleet.directory / NAME, Note(ID, 1000))
    _write_start_record(
        fleet.directory, "alder", state="live", session_id="new-alder", created_at=1000
    )
    _write_launch_record(fleet.directory, "alder", "new-alder", started_at=1002, ended_at=None)
    fleet.wire.agents["alder"] = {
        "state": "failed",
        "session_id": "new-alder",
        "cause": f"cycle {ID[:8]}",
        "detail": "process exited",
    }
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    fleet.at = 1045
    assert (
        step(fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True)
        is None
    )


@pytest.mark.parametrize(
    ("asked_at", "expected_status"),
    [(1000, None), (4600, "overdue"), (10**400, "overdue")],
)
def test_only_recheck_with_asked_at_never_starts_and_bounds_future_timestamps(
    fleet: Fleet, asked_at: int, expected_status: str | None
) -> None:
    save(fleet.directory / NAME, Note(ID, asked_at))
    fleet.wire.running("birch", "new-birch", f"cycle {ID[:8]}")
    fleet.at = 1005
    found = step(
        fleet.services(), fleet.directory, fleet.console, RUN, lambda: None, only_recheck=True
    )
    assert fleet.wire.launched() == []
    if expected_status is None:
        assert found is None
        assert (fleet.directory / NAME).exists()
    else:
        assert found is not None and found.event["status"] == expected_status
        assert not (fleet.directory / NAME).exists()
