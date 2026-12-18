import os
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from cycle_wire import CLOCK, ID, STARTED, A, B, C, Fleet
from slimemold.clock_io import EXIT_STEP
from slimemold.cycle_record import NAME, PREVIOUS, Asked, Cycle, load, save
from slimemold.cycle_shutdown import (
    CONTINUES_FOR,
    Left,
    Outcome,
    notice,
    ring_key,
    shut_down,
    step,
)
from slimemold.self_exit import Process
from slimemold.terminal import Binding

NEW = "f" * 32
NEXT = "Run it again to continue; `slimemold attach NAME` shows a session."


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    found = Fleet(tmp_path, "alder", "birch", "cedar")
    monkeypatch.setattr("slimemold.clock_io.subprocess.run", found.wire)
    return found


def run(fleet: Fleet, new_id: str = ID) -> int:
    done = shut_down(fleet.services(), fleet.directory, fleet.look, fleet.console, new_id).done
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

    assert not shut_down(fleet.services(), fleet.directory, look, fleet.console, ID).done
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
    outcome = shut_down(fleet.services(), fleet.directory, fleet.look, fleet.console, ID)
    assert (outcome.done, outcome.cycle, outcome.sessions) == (False, ID, 2)
    assert outcome.not_ended == (Left("birch", B, "rung", "running"),)
    assert outcome.problems == ("cedar: bound without a session ID, cannot be asked",)
    fleet.table.pop(20)
    del fleet.bindings["cedar"]
    again = shut_down(fleet.services(), fleet.directory, fleet.look, fleet.console, ID)
    assert again == Outcome(ID, 2, (), ()) and again.done


def test_a_pass_with_a_time_budget_leaves_the_sessions_it_did_not_reach_for_the_next(
    fleet: Fleet,
) -> None:
    for agent, session, pid in [("alder", A, 10), ("birch", B, 20), ("cedar", C, 30)]:
        fleet.bind(agent, session, pid)
    fleet.wire.cost = 20
    brief = replace(fleet.console, wait=0, ask_within=120)
    outcome = shut_down(fleet.services(), fleet.directory, fleet.look, brief, ID)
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
    shut_down(fleet.services(), fleet.directory, fleet.look, roomy, ID)
    assert record(fleet)["0d0d0d0d-dddd"][1] == "rung"


def test_a_session_never_asked_comes_before_one_that_is_rung_again(fleet: Fleet) -> None:
    for agent, session, pid in [("alder", A, 10), ("birch", B, 20), ("cedar", C, 30)]:
        fleet.bind(agent, session, pid)
    fleet.wire.cost = 50
    brief = replace(fleet.console, wait=0, ask_within=120)
    shut_down(fleet.services(), fleet.directory, fleet.look, brief, ID)
    assert {s: state[1] for s, state in record(fleet).items()} == {
        A: "rung",
        B: "listed",
        C: "listed",
    }
    shut_down(fleet.services(), fleet.directory, fleet.look, brief, ID)
    assert {s: state[1] for s, state in record(fleet).items()} == {
        A: "rung",
        B: "rung",
        C: "listed",
    }
    shut_down(fleet.services(), fleet.directory, fleet.look, brief, ID)
    assert {state[1] for state in record(fleet).values()} == {"rung"}


def test_a_shutdown_that_counts_from_an_earlier_time_dates_its_record_and_notice_from_it(
    fleet: Fleet,
) -> None:
    fleet.bind("alder", A, 10)
    earlier = replace(fleet.console, wait=0, counts_from=400)
    shut_down(fleet.services(), fleet.directory, fleet.look, earlier, ID)
    cycle = load(fleet.directory / NAME)
    assert cycle is not None and cycle.started_at == 400
    assert f"Unix time has reached {400 + CONTINUES_FOR}" in notice(cycle, A)
    save(fleet.directory / NAME, Cycle(NEW, 500))
    fleet.at = 500 + CONTINUES_FOR
    shut_down(fleet.services(), fleet.directory, fleet.look, earlier, ID)
    after, before = load(fleet.directory / NAME), load(fleet.directory / PREVIOUS)
    assert after is not None and (after.id, after.started_at) == (ID, 400)
    assert before is not None and before.id == NEW
