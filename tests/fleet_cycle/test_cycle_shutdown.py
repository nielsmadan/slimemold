import os
import sqlite3
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from fixtures.cycle_wire import CLOCK, ID, SOCKET, STARTED, A, B, C, Fleet
from slimemold.fleet_cycle.cycle_force import LEAST_WAIT, Entry, Record, Run, force_all, surviving
from slimemold.fleet_cycle.cycle_force import save as save_forced
from slimemold.fleet_cycle.cycle_record import NAME, PREVIOUS, Asked, Cycle, load, save
from slimemold.fleet_cycle.cycle_shutdown import (
    CONTINUES_FOR,
    Left,
    Options,
    Outcome,
    notice,
    ring_key,
    shut_down,
    step,
)
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import EXIT_STEP
from slimemold.sessions.terminal import Binding

NEW = "f" * 32
MEMBERS = ((10, STARTED),)
NEXT = "Run it again to continue; `slimemold attach NAME` shows a session."


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    found = Fleet(tmp_path, "alder", "birch", "cedar")
    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", found.wire)
    return found


def unforced(new_id: str = ID) -> Options:
    return Options(new_id, lambda _: ({}, None))


def run(fleet: Fleet, new_id: str = ID) -> int:
    options = unforced(new_id)
    done = shut_down(fleet.services(), fleet.directory, fleet.look, fleet.console, options).done
    return 0 if done else 3


def record(fleet: Fleet) -> dict[str, tuple[object, ...]]:
    cycle = load(fleet.directory / NAME)
    assert cycle is not None
    return {s.session_id: (s.agent, s.state, s.message, s.attempt) for s in cycle.sessions}


def test_each_bound_session_is_asked_once_and_the_command_waits_for_its_process(
    fleet: Fleet,
) -> None:
    fleet.bind("birch", B, 20, "pi")
    fleet.bind("alder", A, 10)
    fleet.leaving = {1005: 10, 1012: 20}
    on_record: list[list[str]] = []

    def before(argv: list[str]) -> None:
        cycle = load(fleet.directory / NAME)
        on_record.append([] if cycle is None else [cycle.id, *(s.agent for s in cycle.sessions)])

    fleet.wire.before = before
    assert run(fleet) == 0
    cycle = Cycle(ID, 1000)
    assert fleet.wire.sent() == [
        ("callboard", "dm", "alder"),
        ("bellhop", A, f"cycle:{ID}:{A}:0"),
        ("callboard", "dm", "birch"),
        ("bellhop", B, f"cycle:{ID}:{B}:0"),
    ]
    posts = [call for call in fleet.wire.calls if call[3] == "dm"]
    assert [call[5] for call in posts] == [notice(cycle, A), notice(cycle, B)]
    rings = [call for call in fleet.wire.calls if call[0] == "bellhop"]
    assert rings[0][3] == f"Fleet shutdown notice; read: callboard read {record(fleet)[A][2]}"
    assert on_record[0] == [ID, "alder", "birch"]
    assert fleet.said == [
        "alder (0a0a0a0a): asked, still running",
        "birch (0b0b0b0b): asked, still running",
        "Waiting up to 60 seconds for 2 sessions to end.",
        "alder (0a0a0a0a): ended",
        "birch (0b0b0b0b): ended",
        "Shutdown abcdef01: all 2 sessions have ended.",
    ]
    assert fleet.at == 1015
    assert {key: value[1] for key, value in record(fleet).items()} == {A: "rung", B: "rung"}
    stored = load(fleet.directory / NAME)
    assert stored is not None and stored.sessions[0] == Asked(
        "alder", A, "claude", 10, STARTED, "rung", "cb_000000000002", 0, 1000
    )


def test_the_notice_says_what_to_check_what_to_do_and_until_when() -> None:
    body = notice(Cycle(ID, 1000), A)
    assert body == (
        f"Fleet shutdown {ID} for session {A}. The person who looks after this fleet is "
        "shutting all of it down in order and asks every session to save and exit. Verify that "
        "cycle.json under your configured scheduler state directory carries this ID and names "
        "this session. Do not act if it does not, or if Unix time has reached "
        f"{1000 + CONTINUES_FOR}. At a safe stopping point: commit and push your branches, save "
        f"memory.md and state/current.md, mark yourself away on Callboard, then {EXIT_STEP} "
        "Start no new work. Do not launch a replacement: the fleet is started again afterwards."
    )
    with pytest.raises(ValueError, match="invalid service identifier"):
        notice(Cycle(ID, 1000), "two words")


def test_a_session_that_stays_ends_the_wait_on_time_and_is_named_with_a_next_step(
    fleet: Fleet,
) -> None:
    fleet.bind("alder", A, 10)
    fleet.bind("birch", B, 20)
    fleet.leaving = {1005: 10}
    fleet.console = fleet.console.__class__(
        fleet.said.append, lambda: fleet.at, lambda: fleet.at, fleet.sleep, 12
    )
    assert run(fleet) == 3
    assert fleet.at == 1012
    assert fleet.said[-2:] == [
        "alder (0a0a0a0a): ended",
        f"Shutdown abcdef01: not ended: birch (0b0b0b0b). {NEXT}",
    ]


def test_an_agent_the_clock_may_not_message_is_not_asked_and_not_waited_for(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    fleet.recipients = frozenset({"birch"})
    assert run(fleet) == 3
    assert fleet.wire.sent() == [] and fleet.at == 1000
    assert fleet.said == [
        "alder (0a0a0a0a): not asked: alder is not in clock_recipients",
        f"Shutdown abcdef01: not ended: alder (0a0a0a0a). {NEXT}",
    ]
    assert record(fleet)[A][1:] == ("refused", None, 0)


def test_a_session_without_its_callboard_participant_is_not_asked(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    del fleet.wire.joined["alder"]
    assert run(fleet) == 3
    assert fleet.wire.sent() == []
    assert fleet.said[0] == (
        "alder (0a0a0a0a): not asked: no matching Callboard participant for the bound agent"
    )


def test_a_ring_bellhop_stored_as_failed_is_tried_again_under_a_new_key(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    fleet.wire.rejecting = {A}
    assert run(fleet) == 3
    assert fleet.said[0] == "alder (0a0a0a0a): notice stored, ring failed: notice delivery failed"
    assert record(fleet)[A][1:] == ("ring-failed", "cb_000000000002", 1)
    assert fleet.at == 1000
    fleet.leaving = {1005: 10}
    assert run(fleet, NEW) == 0
    assert fleet.wire.sent() == [
        ("callboard", "dm", "alder"),
        ("bellhop", A, f"cycle:{ID}:{A}:0"),
        ("bellhop", A, f"cycle:{ID}:{A}:1"),
    ]
    assert record(fleet)[A][1:] == ("rung", "cb_000000000002", 1)


def test_a_notice_whose_reply_was_lost_is_found_again_and_not_posted_twice(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    fleet.wire.losing_ack = {"alder"}
    assert run(fleet) == 3
    assert record(fleet)[A][1:3] == ("posting", None)
    assert fleet.said[0] == (
        "alder (0a0a0a0a): the notice may not have been stored: "
        "callboard --as timed out; outcome unknown"
    )
    fleet.leaving = {1005: 10}
    assert run(fleet, NEW) == 0
    assert [call[:3] for call in fleet.wire.sent()] == [
        ("callboard", "dm", "alder"),
        ("bellhop", A, f"cycle:{ID}:{A}:0"),
    ]
    assert record(fleet)[A][1:3] == ("rung", "cb_000000000002")


def test_a_stored_notice_is_not_rung_for_an_agent_no_longer_allowed(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    posted = Asked("alder", A, "claude", 10, STARTED, "posted", "cb_00000000000a", 0, 990)
    save(fleet.directory / NAME, Cycle(ID, 990, (posted,)))
    fleet.recipients = frozenset({"birch"})
    assert run(fleet, NEW) == 3
    assert fleet.wire.sent() == []
    assert fleet.said[1] == (
        "alder (0a0a0a0a): notice stored, ring not confirmed: alder is not in clock_recipients"
    )
    assert record(fleet)[A][1] == "posted"


def test_a_rerun_continues_the_shutdown_and_reuses_the_key_of_a_ring_already_made(
    fleet: Fleet,
) -> None:
    fleet.bind("alder", A, 10)
    fleet.bind("cedar", C, 30)
    rung = Asked("alder", A, "claude", 10, STARTED, "rung", "cb_00000000000a", 0, 990)
    gone = Asked("birch", B, "pi", 20, STARTED, "rung", "cb_00000000000b", 0, 990)
    save(fleet.directory / NAME, Cycle(ID, 990, (rung, gone)))
    fleet.leaving = {1005: 10, 1005.5: 30}
    assert run(fleet, NEW) == 0
    assert fleet.wire.sent() == [
        ("callboard", "dm", "cedar"),
        ("bellhop", C, f"cycle:{ID}:{C}:0"),
        ("bellhop", A, f"cycle:{ID}:{A}:0"),
    ]
    assert fleet.said == [
        "Continuing shutdown abcdef01.",
        "cedar (0c0c0c0c): asked, still running",
        "alder (0a0a0a0a): asked, still running",
        "birch (0b0b0b0b): ended",
        "Waiting up to 60 seconds for 2 sessions to end.",
        "alder (0a0a0a0a): ended",
        "cedar (0c0c0c0c): ended",
        "Shutdown abcdef01: all 3 sessions have ended.",
    ]


def test_a_session_bound_to_a_new_process_under_its_old_id_is_asked_anew(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    earlier = Asked("alder", A, "claude", 999, STARTED, "rung", "cb_00000000000a", 0, 990)
    save(fleet.directory / NAME, Cycle(ID, 990, (earlier,)))
    fleet.console = replace(fleet.console, wait=5)
    assert run(fleet, NEW) == 3
    assert fleet.wire.sent() == [("callboard", "dm", "alder"), ("bellhop", A, f"cycle:{ID}:{A}:1")]
    assert fleet.said[1] == "alder (0a0a0a0a): asked, still running"
    stored = load(fleet.directory / NAME)
    assert stored is not None and stored.sessions[0].pid == 10
    assert stored.sessions[0].message != "cb_00000000000a"


def test_a_session_whose_process_is_not_on_record_is_asked_and_never_called_ended(
    fleet: Fleet,
) -> None:
    fleet.bind("alder", A, None)
    fleet.console = fleet.console.__class__(
        fleet.said.append, lambda: fleet.at, lambda: fleet.at, fleet.sleep, 5
    )
    assert run(fleet) == 3
    assert fleet.wire.sent()[-1] == ("bellhop", A, f"cycle:{ID}:{A}:0")
    assert fleet.said[0] == (
        "alder (0a0a0a0a): asked, still running; its process is not on record, "
        "so its end cannot be confirmed"
    )
    assert fleet.at == 1005


def test_with_nothing_bound_nothing_is_asked_and_the_command_says_so(fleet: Fleet) -> None:
    assert run(fleet) == 0
    assert fleet.wire.calls == []
    assert fleet.said == ["Shutdown abcdef01: no bound session was found, so nothing was asked."]


def test_a_binding_without_a_session_id_is_named_and_keeps_the_result_open(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    fleet.bindings["birch"] = fleet.bindings["alder"].__class__("pi", None, None, 20, STARTED)
    fleet.leaving = {1005: 10}
    assert run(fleet) == 3
    assert fleet.said[0] == "birch: bound without a session ID, cannot be asked"
    assert fleet.said[-1] == "Shutdown abcdef01: all 1 sessions have ended."


def test_an_old_record_is_put_aside_and_a_new_shutdown_begins(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    fleet.at = 1000 + CONTINUES_FOR
    old = Cycle("1" * 32, 1000, (Asked("birch", B, "pi", 20, STARTED, "rung"),))
    save(fleet.directory / NAME, old)
    fleet.leaving = {fleet.at + 5: 10}
    assert run(fleet) == 0
    assert fleet.said[0] == "The record of shutdown 11111111 is old; it is now cycle.previous.json."
    assert load(fleet.directory / PREVIOUS) == old
    current = load(fleet.directory / NAME)
    assert current is not None and (current.id, [s.agent for s in current.sessions]) == (
        ID,
        ["alder"],
    )


def test_a_process_list_that_fails_is_said_and_the_wait_still_ends(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    fleet.table_fails = 99
    fleet.console = fleet.console.__class__(
        fleet.said.append, lambda: fleet.at, lambda: fleet.at, fleet.sleep, 10
    )
    assert run(fleet) == 3
    assert fleet.at == 1010
    assert fleet.said[2] == "processes could not be listed: ps did not answer"


def test_a_record_that_cannot_be_read_stops_the_command_before_it_sends(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    (fleet.directory / NAME).write_text("{")
    os.chmod(fleet.directory / NAME, 0o600)
    with pytest.raises(ValueError, match="unreadable cycle record"):
        run(fleet)
    assert fleet.wire.calls == [] and (fleet.directory / NAME).read_text() == "{"


def test_what_a_session_needs_next_follows_from_its_record() -> None:
    base = Asked("alder", A, "claude", 10, STARTED)
    assert step(base) == "post"
    assert step(Asked("alder", A, "claude", 10, STARTED, "posting")) == "post"
    assert step(Asked("alder", A, "claude", 10, STARTED, "posted", "cb_00000000000a")) == "ring"
    failed = Asked("alder", A, "claude", 10, STARTED, "ring-failed", "cb_00000000000a", 2)
    assert step(failed) == "ring" and ring_key(ID, failed) == f"cycle:{ID}:{A}:2"
    assert step(Asked("alder", A, "claude", 10, STARTED, "rung", "cb_00000000000a")) == "ring"
    assert CLOCK == "slimemold-clock"


def test_a_process_id_reused_by_another_process_counts_as_ended(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    fleet.table[10] = fleet.table[10].__class__(1, fleet.table[1].start.replace(year=2028), "sh")
    assert run(fleet) == 0
    assert fleet.wire.calls == []
    assert fleet.said[0] == "alder (0a0a0a0a): ended"


def test_that_a_notice_is_being_posted_is_on_record_before_it_is_sent(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)

    def interrupted(argv: list[str]) -> None:
        if argv[3] == "dm":
            raise KeyboardInterrupt

    fleet.wire.before = interrupted
    with pytest.raises(KeyboardInterrupt):
        run(fleet)
    assert record(fleet)[A][1:3] == ("posting", None)


def test_a_ring_bellhop_queued_and_later_failed_is_found_and_tried_again_on_a_rerun(
    fleet: Fleet,
) -> None:
    fleet.bind("alder", A, 10)
    fleet.wire.queueing = {A}
    fleet.console = replace(fleet.console, wait=5)
    assert run(fleet) == 3
    assert record(fleet)[A][1::2] == ("rung", 0)
    fleet.wire.rings[f"cycle:{ID}:{A}:0"]["state"] = "failed"
    fleet.wire.calls.clear()
    assert run(fleet) == 3
    assert fleet.wire.sent() == [
        ("bellhop", A, f"cycle:{ID}:{A}:0"),
        ("bellhop", A, f"cycle:{ID}:{A}:1"),
    ]
    assert record(fleet)[A][1::2] == ("rung", 1)


def test_a_session_bound_during_the_wait_keeps_the_result_open_and_is_asked_on_a_rerun(
    fleet: Fleet,
) -> None:
    fleet.bind("alder", A, 10)
    fleet.leaving = {1005: 10}

    def cedar_starts(seconds: float) -> None:
        fleet.sleep(seconds)
        fleet.bind("cedar", C, 30)

    fleet.console = replace(fleet.console, sleep=cedar_starts)
    assert run(fleet) == 3
    assert fleet.said[-2] == "cedar (0c0c0c0c): bound after the sessions were asked; not asked"
    assert fleet.said[-1] == (
        "Shutdown abcdef01: the recorded sessions have ended, but the bound sessions changed "
        "meanwhile. Run it again to continue."
    )
    assert [call for call in fleet.wire.sent() if "cedar" in call or C in call] == []
    fleet.console = replace(fleet.console, sleep=fleet.sleep, wait=0)
    assert run(fleet) == 3
    assert fleet.wire.sent()[-2:] == [
        ("callboard", "dm", "cedar"),
        ("bellhop", C, f"cycle:{ID}:{C}:0"),
    ]


def test_a_notice_stored_with_a_broken_reply_stays_uncertain_and_is_not_posted_twice(
    fleet: Fleet,
) -> None:
    fleet.bind("alder", A, 10)
    fleet.wire.garbling = {"alder"}
    fleet.console = replace(fleet.console, wait=0)
    assert run(fleet) == 3
    assert record(fleet)[A][1] == "posting"
    assert fleet.said[0].startswith("alder (0a0a0a0a): the notice may not have been stored: ")
    assert run(fleet) == 3
    assert [call[1] for call in fleet.wire.sent()] == ["dm", A]
    assert record(fleet)[A][1] == "rung"


def test_when_the_bindings_cannot_be_read_at_the_end_the_result_stays_open(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    del fleet.table[10]
    looks: list[int] = []

    def look() -> tuple[dict[str, Binding], dict[int, Process]]:
        looks.append(1)
        if len(looks) > 1:
            raise OSError("store is locked")
        return fleet.look()

    assert not shut_down(fleet.services(), fleet.directory, look, fleet.console, unforced()).done
    assert fleet.said[-2] == "the bound sessions could not be read again: store is locked"


@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (sqlite3.OperationalError("database is locked"), "database is locked"),
        (subprocess.TimeoutExpired("ps", 3), "Command 'ps' timed out after 3 seconds"),
    ],
)
def test_a_locked_store_or_a_slow_process_list_does_not_end_the_run_without_its_verdict(
    fleet: Fleet, failure: Exception, said: str
) -> None:
    fleet.bind("alder", A, 10)
    fleet.table_fails = 99
    fleet.failure = failure
    assert run(fleet) == 3
    assert fleet.said[2] == f"processes could not be listed: {said}"
    assert fleet.said[-2] == f"the bound sessions could not be read again: {said}"
    assert fleet.said[-1].startswith("Shutdown abcdef01: not ended: alder (0a0a0a0a).")


def test_the_outcome_names_who_has_not_ended_and_what_stood_in_the_way(fleet: Fleet) -> None:
    fleet.bind("alder", A, 10)
    fleet.bind("birch", B, 20)
    fleet.bindings["cedar"] = Binding("pi", None, None, 30, STARTED)
    fleet.leaving = {1005: 10}
    outcome = shut_down(fleet.services(), fleet.directory, fleet.look, fleet.console, unforced())
    assert (outcome.done, outcome.cycle, outcome.sessions) == (False, ID, 2)
    assert outcome.not_ended == (Left("birch", B, "rung", "running"),)
    assert outcome.problems == ("cedar: bound without a session ID, cannot be asked",)
    fleet.table.pop(20)
    del fleet.bindings["cedar"]
    again = shut_down(fleet.services(), fleet.directory, fleet.look, fleet.console, unforced())
    assert again == Outcome(ID, 2, (), ()) and again.done


def test_a_pass_with_a_time_budget_leaves_the_sessions_it_did_not_reach_for_the_next(
    fleet: Fleet,
) -> None:
    for agent, session, pid in [("alder", A, 10), ("birch", B, 20), ("cedar", C, 30)]:
        fleet.bind(agent, session, pid)
    fleet.wire.cost = 20
    brief = replace(fleet.console, wait=0, ask_within=120)
    outcome = shut_down(fleet.services(), fleet.directory, fleet.look, brief, unforced())
    assert [(left.agent, left.asked) for left in outcome.not_ended] == [
        ("alder", "rung"),
        ("birch", "rung"),
        ("cedar", "listed"),
    ]
    assert f"cedar ({C[:8]}): left for the next run, asking took too long" in fleet.said
    roomy = replace(brief, ask_within=121)
    del fleet.bindings["cedar"]
    fleet.bind("dogwood", "0d0d0d0d-dddd", 40)
    fleet.wire.joined["dogwood"] = "dogwood"
    fleet.recipients = frozenset({*fleet.recipients, "dogwood"})
    shut_down(fleet.services(), fleet.directory, fleet.look, roomy, unforced())
    assert record(fleet)["0d0d0d0d-dddd"][1] == "rung"


def test_a_session_never_asked_comes_before_one_that_is_rung_again(fleet: Fleet) -> None:
    for agent, session, pid in [("alder", A, 10), ("birch", B, 20), ("cedar", C, 30)]:
        fleet.bind(agent, session, pid)
    fleet.wire.cost = 50
    brief = replace(fleet.console, wait=0, ask_within=120)
    shut_down(fleet.services(), fleet.directory, fleet.look, brief, unforced())
    assert {s: state[1] for s, state in record(fleet).items()} == {
        A: "rung",
        B: "listed",
        C: "listed",
    }
    shut_down(fleet.services(), fleet.directory, fleet.look, brief, unforced())
    assert {s: state[1] for s, state in record(fleet).items()} == {
        A: "rung",
        B: "rung",
        C: "listed",
    }
    shut_down(fleet.services(), fleet.directory, fleet.look, brief, unforced())
    assert {state[1] for state in record(fleet).values()} == {"rung"}


def test_a_shutdown_that_counts_from_an_earlier_time_dates_its_record_and_notice_from_it(
    fleet: Fleet,
) -> None:
    fleet.bind("alder", A, 10)
    earlier = replace(fleet.console, wait=0, counts_from=400)
    shut_down(fleet.services(), fleet.directory, fleet.look, earlier, unforced())
    cycle = load(fleet.directory / NAME)
    assert cycle is not None and cycle.started_at == 400
    assert f"Unix time has reached {400 + CONTINUES_FOR}" in notice(cycle, A)
    save(fleet.directory / NAME, Cycle(NEW, 500))
    fleet.at = 500 + CONTINUES_FOR
    shut_down(fleet.services(), fleet.directory, fleet.look, earlier, unforced())
    after, before = load(fleet.directory / NAME), load(fleet.directory / PREVIOUS)
    assert after is not None and (after.id, after.started_at) == (ID, 400)
    assert before is not None and before.id == NEW


def shut(
    fleet: Fleet,
    *,
    force: bool = True,
    unseen: bool = False,
    may_force: frozenset[str] | None = None,
) -> int:
    forcing = fleet.forcing(unseen=unseen)
    options = Options(
        ID,
        partial(surviving, forcing=forcing),
        partial(force_all, forcing=forcing) if force else None,
        may_force=may_force,
    )
    done = shut_down(fleet.services(), fleet.directory, fleet.look, fleet.console, options).done
    return 0 if done else 3


def statuses(fleet: Fleet) -> list[list[str]]:
    return [call for call in fleet.wire.calls if call[:2] == ["bellhop", "status"]]


def summary(fleet: Fleet, ended: int, unended: int) -> str:
    return (
        f"Ended by force: {ended}. Not confirmed ended: {unended}. "
        f"The record of forced ends is {fleet.directory / 'cycle.forced.json'}."
    )


FORCED = "ended by force: its tmux pane was closed and every process noted in it is gone"
NOT_FOUND = (
    "not ended: Bellhop has not found its notice in its transcript, so it may never have seen "
    "it; run this again later, or with --force-unseen to end it anyway"
)
UNASKED = (
    "not ended by force: no ring for it was accepted in this run; run this again or close it "
    "yourself"
)
OPEN = (
    "What was found for each is said above. Run it again to continue; "
    "`slimemold cycle status` shows what still runs."
)


@pytest.fixture
def staying(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    fake = Fleet(tmp_path, "alder", "birch", wait=120)
    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", fake.wire)
    fake.bind("alder", A, 10, pane="%1")
    fake.bind("birch", B, 20, "codex", pane="%2")
    return fake


def only_alder(fleet: Fleet) -> None:
    del fleet.bindings["birch"], fleet.table[20], fleet.table[1020], fleet.panes["%2"]


def test_a_session_shown_its_notice_that_stays_through_the_wait_is_ended_by_force(
    staying: Fleet,
) -> None:
    staying.leaving = {1005: 20}
    staying.wire.seen = {A, B}
    assert shut(staying) == 0
    assert staying.closed == [(SOCKET, "%1")]
    assert staying.said[2:4] == [
        "Waiting up to 120 seconds for 2 sessions to end.",
        (
            "Sessions that still run after the wait are ended by closing their tmux panes. That "
            "cannot be undone; Ctrl-C during the wait stops before anyone is ended."
        ),
    ]
    assert staying.said[-3:] == [
        f"alder (0a0a0a0a): {FORCED}",
        summary(staying, 1, 0),
        "Shutdown abcdef01: all 2 sessions have ended.",
    ]
    assert staying.at == 1120
    assert 10 not in staying.table and 1010 not in staying.table


def test_a_session_is_not_ended_before_it_had_its_notice_for_a_minute(staying: Fleet) -> None:
    only_alder(staying)
    sleep = staying.sleep

    def shown_late(seconds: float) -> None:
        sleep(seconds)
        if staying.at >= 1090:
            staying.wire.seen = {A}

    staying.console = replace(staying.console, sleep=shown_late)
    assert shut(staying) == 3
    assert staying.closed == []
    assert staying.said[-3] == (
        "alder (0a0a0a0a): not ended: this run first saw Bellhop report its notice as found 30 "
        "seconds ago, and it gets 60; run this again"
    )
    assert staying.said[-1] == f"Shutdown abcdef01: not ended: alder (0a0a0a0a). {OPEN}"
    staying.console = replace(staying.console, wait=60)
    assert shut(staying) == 0
    assert staying.closed == [(SOCKET, "%1")]


@pytest.mark.parametrize(("found_at", "closed"), [(1030, [(SOCKET, "%1")]), (1035, [])])
def test_under_the_least_wait_a_notice_found_in_the_first_half_minute_gets_its_minute(
    staying: Fleet, found_at: int, closed: list[tuple[str, str]]
) -> None:
    only_alder(staying)
    sleep = staying.sleep

    def shown_late(seconds: float) -> None:
        sleep(seconds)
        if staying.at >= found_at:
            staying.wire.seen = {A}

    staying.console = replace(staying.console, sleep=shown_late, wait=LEAST_WAIT)
    shut(staying)
    assert staying.closed == closed


@pytest.mark.parametrize("delivery", ["queued", "sent"])
def test_a_session_whose_transcript_never_showed_the_notice_is_ended_only_when_that_is_asked_for(
    staying: Fleet, delivery: str
) -> None:
    only_alder(staying)
    staying.wire.queueing = {A} if delivery == "queued" else set()
    assert shut(staying) == 3
    assert staying.closed == []
    assert staying.said[-3] == f"alder (0a0a0a0a): {NOT_FOUND}"
    assert shut(staying, unseen=True) == 0
    assert staying.closed == [(SOCKET, "%1")]
    assert staying.said[-3] == (
        f"alder (0a0a0a0a): {FORCED}; its notice was never found in its transcript"
    )


def test_a_notice_bellhop_confirms_for_another_session_does_not_count(staying: Fleet) -> None:
    staying.wire.seen = {A, B}
    staying.wire.retargeted = {"bh_000000000000": {"kind": "session", "session_id": B}}
    assert shut(staying) == 3
    assert statuses(staying) != []
    assert staying.closed == [(SOCKET, "%2")]
    assert staying.said[-4] == f"alder (0a0a0a0a): {NOT_FOUND}"


@pytest.mark.parametrize("flaw", ["target", "key", "id"])
def test_a_ring_reply_about_another_notice_means_the_session_was_not_asked_in_this_run(
    staying: Fleet, flaw: str
) -> None:
    only_alder(staying)
    staying.wire.seen = {A}
    other = {"target": {"kind": "session", "session_id": B}, "key": f"cycle:{ID}:{A}:0"}
    if flaw == "key":
        other = {"target": {"kind": "session", "session_id": A}, "key": f"cycle:{'9' * 32}:{A}:0"}
    if flaw == "id":
        other = {"target": {"kind": "session", "session_id": A}, "key": f"cycle:{ID}:{A}:0"}
    ring = "--json" if flaw == "id" else "bh_0000000000ff"
    staying.wire.rings[f"cycle:{ID}:{A}:0"] = {"id": ring, "state": "sent", **other}
    assert shut(staying, unseen=True) == 3
    assert staying.closed == [] and statuses(staying) == []
    assert staying.said[-2] == f"alder (0a0a0a0a): {UNASKED}"
    assert not (staying.directory / "cycle.forced.json").exists()


@pytest.mark.parametrize("failure", ["not a recipient", "bellhop down"])
def test_a_session_that_could_not_be_asked_again_is_not_ended_whatever_an_earlier_run_did(
    staying: Fleet, failure: str
) -> None:
    assert shut(staying, force=False) == 3
    staying.said.clear()
    if failure == "bellhop down":

        def down(argv: list[str]) -> None:
            if argv[0] == "bellhop":
                raise subprocess.TimeoutExpired(argv, 12)

        staying.wire.before = down
        again = "bellhop send timed out; outcome unknown"
    else:
        staying.recipients = frozenset({"birch"})
        again = "alder is not in clock_recipients"
    assert shut(staying, unseen=True) == 3
    assert (SOCKET, "%1") not in staying.closed and 10 in staying.table
    assert staying.said[0] == "Continuing shutdown abcdef01."
    assert staying.said[1] == (
        f"alder (0a0a0a0a): asked in an earlier run, and asking again failed: {again}; "
        "still running"
    )
    assert f"alder (0a0a0a0a): {UNASKED}" in staying.said


def test_when_bellhop_cannot_say_what_was_seen_nobody_is_ended(staying: Fleet) -> None:
    staying.wire.seen = {A, B}
    staying.wire.unlisted = True
    assert shut(staying) == 3
    assert staying.closed == [] and len(statuses(staying)) > 1
    assert staying.said[-4] == (
        "alder (0a0a0a0a): not ended: Bellhop could not say whether its notice was seen "
        "(bellhop status timed out; outcome unknown); run this again, "
        "or with --force-unseen to end it anyway"
    )


def test_a_ring_bellhop_no_longer_knows_holds_back_only_its_own_session(staying: Fleet) -> None:
    staying.wire.seen = {A, B}
    staying.wire.forgotten = {"bh_000000000000"}
    assert shut(staying) == 3
    assert staying.closed == [(SOCKET, "%2")]
    assert staying.said[-4] == f"alder (0a0a0a0a): {NOT_FOUND}"


def test_when_bellhop_could_not_read_the_transcripts_nobody_is_ended(staying: Fleet) -> None:
    staying.wire.seen = {A, B}
    staying.wire.unchecked = "no transcript reader"
    assert shut(staying) == 3
    assert staying.closed == []
    assert staying.said[-3] == (
        "birch (0b0b0b0b): not ended: Bellhop could not say whether its notice was seen "
        "(bellhop status: cannot recheck transcripts: no transcript reader); run this again, "
        "or with --force-unseen to end it anyway"
    )


def test_a_session_that_was_never_asked_is_not_ended_by_force(staying: Fleet) -> None:
    staying.recipients = frozenset({"birch"})
    staying.leaving = {1005: 20}
    staying.wire.seen = {A, B}
    assert shut(staying, unseen=True) == 3
    assert staying.closed == []
    assert "alder (0a0a0a0a): not asked: alder is not in clock_recipients" in staying.said


def test_a_process_left_from_a_forced_end_keeps_every_later_run_open_until_it_is_gone(
    staying: Fleet,
) -> None:
    staying.wire.seen = {A, B}
    staying.surviving = {1020}
    left = "1 of the processes noted in its pane still run: 1020; end them yourself"
    assert shut(staying) == 3
    assert staying.closed == [(SOCKET, "%1"), (SOCKET, "%2")]
    assert 20 not in staying.table
    assert staying.said[-3:] == [
        f"birch (0b0b0b0b): its tmux pane was closed, but {left}",
        summary(staying, 1, 1),
        f"Shutdown abcdef01: not ended: birch (0b0b0b0b). {OPEN}",
    ]
    staying.said.clear()
    assert shut(staying, force=False) == 3
    assert staying.said == [
        "Continuing shutdown abcdef01.",
        "alder (0a0a0a0a): ended",
        "birch (0b0b0b0b): ended",
        f"birch (0b0b0b0b): its tmux pane was closed by force, but {left}",
        (
            "Shutdown abcdef01: not ended: birch (0b0b0b0b). Run it again to continue; "
            "`slimemold attach NAME` shows a session."
        ),
    ]
    del staying.table[1020]
    assert shut(staying) == 0
    assert staying.said[-1] == "Shutdown abcdef01: all 2 sessions have ended."


def test_a_record_of_forced_ends_that_cannot_be_read_keeps_the_result_open(
    staying: Fleet,
) -> None:
    staying.leaving = {1005: 10, 1010: 20}
    record = staying.directory / "cycle.forced.json"
    record.write_text("{")
    record.chmod(0o600)
    assert shut(staying, force=False) == 3
    assert staying.said[-2] == "Shutdown abcdef01: all 2 sessions have ended."
    assert staying.said[-1] == (
        "Earlier forced ends could not be checked: unreadable record of forced ends "
        f"(Expecting property name enclosed in double quotes: line 1 column 2 (char 1)): {record} "
        "is left as it is. Move it away and this command starts a new one; the processes noted in "
        "it are then no longer looked at."
    )


def test_an_end_an_interrupted_run_began_is_said_by_a_plain_run_while_the_session_still_runs(
    staying: Fleet,
) -> None:
    begun = Entry(
        "alder", A, "claude", 10, STARTED, 900, 120, "ending", None, SOCKET, "%1", MEMBERS
    )
    save_forced(
        staying.directory / "cycle.forced.json", Record(ID, (Run(900, False, (), (), (begun,)),))
    )
    assert shut(staying, force=False) == 3
    assert staying.said[-2] == (
        "alder (0a0a0a0a): an earlier run began to end it by force and its pane may not have "
        "been closed; 1 of the processes noted in its pane still run: 10; `slimemold cycle "
        "status` shows what runs"
    )


def test_bellhop_is_asked_about_notices_only_while_someone_stays_and_only_under_force(
    staying: Fleet,
) -> None:
    staying.leaving = {1005: 10, 1010: 20}
    assert shut(staying) == 0
    assert [call[2:-1] for call in statuses(staying)] == [
        ["bh_000000000000", "bh_000000000001"],
        ["bh_000000000001"],
    ]
    assert not (staying.directory / "cycle.forced.json").exists()


def test_without_the_option_a_staying_session_is_left_running(staying: Fleet) -> None:
    staying.wire.seen = {A, B}
    assert shut(staying, force=False) == 3
    assert staying.closed == [] and statuses(staying) == []
    assert staying.said[-1].endswith("`slimemold attach NAME` shows a session.")
    assert "Sessions that still run after the wait" not in " ".join(staying.said)


def test_a_session_outside_may_force_is_asked_and_waited_for_but_left_alone_under_force(
    staying: Fleet,
) -> None:
    staying.wire.seen = {A, B}
    allowed = frozenset({"birch"})
    assert shut(staying, may_force=allowed) == 3
    assert staying.closed == [(SOCKET, "%2")]
    assert 10 in staying.table and 20 not in staying.table
    assert (
        "alder (0a0a0a0a): not ended by force: alder is not in clock_recipients; close it yourself"
        in staying.said
    )
    assert all("bh_000000000000" not in call for call in statuses(staying))
    staying.said.clear()
    staying.wire.calls.clear()
    assert shut(staying, unseen=True, may_force=allowed) == 3
    assert staying.closed == [(SOCKET, "%2")]
    assert statuses(staying) == []
    assert "Sessions that still run after the wait" not in " ".join(staying.said)
    assert (
        "alder (0a0a0a0a): not ended by force: alder is not in clock_recipients; close it yourself"
        in staying.said
    )
    staying.leaving = {staying.at + 5: 10}
    assert shut(staying, may_force=allowed) == 0
    assert staying.said[-1] == "Shutdown abcdef01: all 2 sessions have ended."
