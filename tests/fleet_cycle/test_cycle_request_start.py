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
    Note,
    Step,
    arm,
    gave_up,
    load,
    save,
    step,
)
from slimemold.fleet_cycle.cycle_start import DONE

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
