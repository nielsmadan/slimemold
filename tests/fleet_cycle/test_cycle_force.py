import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest

from fixtures.cycle_wire import BEGAN, HELD, ID, SOCKET, STARTED, A, B, Fleet
from slimemold.config.service_policy import StartDecision
from slimemold.fleet_cycle import cycle_force, cycle_record
from slimemold.fleet_cycle.cycle_force import (
    LIMIT,
    NAME,
    PREVIOUS,
    SETTLE,
    STOPPED,
    Entry,
    Outcome,
    Record,
    Run,
    force_all,
    load,
    members,
    remaining,
    save,
    surviving,
)
from slimemold.fleet_cycle.cycle_record import Asked
from slimemold.fleet_cycle.cycle_shutdown import Staying
from slimemold.runtime.self_exit import Process
from slimemold.sessions.terminal import Binding, Listed, Pane, Target

ALDER = Asked("alder", A, "claude", 10, STARTED, "rung", "cb_00000000000a", 0, 900)
BIRCH = Asked("birch", B, "codex", 20, STARTED, "rung", "cb_00000000000b", 0, 900)
GONE = "ended by force: its tmux pane was closed and every process noted in it is gone"
FORCED = f"alder (0a0a0a0a): {GONE}"
LATER = "2027-01-15T08:00:00+00:00"
ALDER_PANE = ((10, STARTED), (11, STARTED), (1010, STARTED))


def shown(item: Asked, seconds: float | None) -> Staying:
    return Staying(item, None if seconds is None else -seconds)


@pytest.fixture
def fleet(tmp_path: Path) -> Fleet:
    found = Fleet(tmp_path, "alder", "birch")
    found.bind("alder", A, 10, pane="%1")
    found.bind("birch", B, 20, "codex", pane="%2")
    found.table[11] = Process(10, BEGAN, "git")
    return found


def force(
    fleet: Fleet,
    *staying: Staying,
    unseen: bool = False,
    unanswered: str | None = None,
) -> tuple[list[str], frozenset[str]]:
    before = len(fleet.said)
    chosen = staying or (shown(ALDER, 120),)
    ended = force_all(ID, chosen, unanswered, fleet.forcing(unseen=unseen))
    return fleet.said[before:], ended


def record(fleet: Fleet) -> Record:
    found = load(fleet.directory / NAME)
    assert found is not None
    return found


def entries(fleet: Fleet) -> list[tuple[str, str, str | None]]:
    return [(e.agent, e.outcome, e.detail) for e in record(fleet).runs[-1].entries]


def summary(fleet: Fleet, ended: int, unended: int) -> str:
    return (
        f"Ended by force: {ended}. Not confirmed ended: {unended}. "
        f"The record of forced ends is {fleet.directory / NAME}."
    )


def after_ending_is_written(monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]) -> None:
    write = cycle_record.write

    def changing(path: Path, text: str, what: str, limit: int) -> None:
        write(path, text, what, limit)
        if '"ending"' in text:
            change()

    monkeypatch.setattr(cycle_force, "write", changing)


def failing_write(monkeypatch: pytest.MonkeyPatch, nth: int) -> None:
    write = cycle_record.write
    writes: list[str] = []

    def full(path: Path, text: str, what: str, limit: int) -> None:
        writes.append(text)
        if len(writes) == nth:
            raise OSError("No space left on device")
        write(path, text, what, limit)

    monkeypatch.setattr(cycle_force, "write", full)


def test_only_the_sessions_own_pane_is_closed_and_the_person_is_told_what_was_unsaved(
    fleet: Fleet,
) -> None:
    fleet.unsaved = ([HELD], ["/work/gone: No such file or directory"])
    said, ended = force(fleet)
    assert said == [
        (
            "Asked sessions that still run: 1. Before any is ended: work in the fleet's "
            f"worktrees that is on no remote right now (also in {fleet.directory / NAME}):"
        ),
        f"  {HELD}",
        "Could not be read, so work there is unknown:",
        "  /work/gone: No such file or directory",
        FORCED,
        summary(fleet, 1, 0),
    ]
    assert ended == {A}
    assert fleet.closed == [(SOCKET, "%1")] and fleet.listings == [SOCKET, SOCKET]
    assert sorted(fleet.table) == [1, 20, 1020, 9999]
    assert record(fleet) == Record(
        ID,
        (
            Run(
                1000,
                False,
                (HELD,),
                ("/work/gone: No such file or directory",),
                (
                    Entry(
                        "alder",
                        A,
                        "claude",
                        10,
                        STARTED,
                        1000,
                        120,
                        "ended",
                        None,
                        SOCKET,
                        "%1",
                        ALDER_PANE,
                        True,
                    ),
                ),
            ),
        ),
    )


def test_with_nothing_unsaved_the_person_is_told_that_it_was_looked_for(fleet: Fleet) -> None:
    fleet.unsaved = ([], [])
    assert force(fleet)[0][1] == "  none found"


def test_what_is_about_to_be_ended_is_on_disk_before_the_pane_is_closed(fleet: Fleet) -> None:
    close = fleet.close
    found: list[list[tuple[str, str, str | None]]] = []

    def closing(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        found.append(entries(fleet))
        assert record(fleet).runs[-1].entries[-1].members == ALDER_PANE
        assert root == 1010
        return close(socket, pane, root)

    fleet.close = closing  # type: ignore[method-assign]
    force(fleet)
    assert found == [[("alder", "ending", None)]]


def test_when_the_entry_cannot_be_written_first_the_session_is_left_alone(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_write(monkeypatch, 2)
    said, ended = force(fleet)
    assert said[2] == (
        "alder (0a0a0a0a): not ended: the record could not be written first "
        "(No space left on device); run this again"
    )
    assert fleet.closed == [] and ended == frozenset() and 10 in fleet.table


def test_an_outcome_that_cannot_be_recorded_is_still_said_and_counted(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_write(monkeypatch, 3)
    said, ended = force(fleet)
    assert said[2:] == [
        FORCED,
        "alder (0a0a0a0a): this outcome could not be recorded (No space left on device)",
        summary(fleet, 1, 0),
    ]
    assert ended == {A} and entries(fleet) == [("alder", "ending", None)]


def test_a_session_that_ended_by_itself_is_ended_but_not_forced(fleet: Fleet) -> None:
    del fleet.table[10]
    said, ended = force(fleet)
    assert said[2:] == ["alder (0a0a0a0a): ended", summary(fleet, 0, 0)]
    assert ended == {A} and fleet.closed == []
    assert entries(fleet) == [("alder", "ended by itself", None)]


def test_a_new_process_under_the_old_process_id_is_not_the_session_that_was_asked(
    fleet: Fleet,
) -> None:
    fleet.bindings["alder"] = replace(fleet.bindings["alder"], started_at=LATER)
    fleet.table[10] = replace(fleet.table[10], start=datetime(2027, 1, 15, 8, tzinfo=UTC))
    said, _ = force(fleet)
    assert said[2] == "alder (0a0a0a0a): ended"
    assert fleet.closed == [] and 10 in fleet.table


NEVER = (
    "Bellhop has not found its notice in its transcript, so it may never have seen it; "
    "run this again later, or with --force-unseen to end it anyway"
)
UNANSWERED = (
    "Bellhop could not say whether its notice was seen (bellhop status timed out); run this again, "
    "or with --force-unseen to end it anyway"
)
BRIEF = (
    "this run first saw Bellhop report its notice as found 59 seconds ago, and it gets 60; "
    "run this again"
)


@pytest.mark.parametrize(
    ("seconds", "unanswered", "reason"),
    [
        (None, None, NEVER),
        (None, "bellhop status timed out", UNANSWERED),
        (59.9, None, BRIEF),
        (59.9, "bellhop status timed out", BRIEF),
    ],
)
def test_a_session_not_shown_its_notice_for_a_minute_is_left_alone_and_that_is_recorded(
    fleet: Fleet, seconds: float | None, unanswered: str | None, reason: str
) -> None:
    said, ended = force(fleet, shown(ALDER, seconds), unanswered=unanswered)
    assert said[2:] == [f"alder (0a0a0a0a): not ended: {reason}", summary(fleet, 0, 1)]
    assert ended == frozenset() and fleet.closed == [] and fleet.listings == []
    assert entries(fleet) == [("alder", "left alone", reason)]


def test_a_notice_shown_for_exactly_a_minute_is_enough(fleet: Fleet) -> None:
    assert force(fleet, shown(ALDER, 60))[1] == {A}


def test_a_notice_seen_long_enough_counts_even_when_bellhop_stopped_answering_later(
    fleet: Fleet,
) -> None:
    assert force(fleet, shown(ALDER, 120), unanswered="bellhop status timed out")[1] == {A}


def test_the_minute_is_measured_when_the_session_is_about_to_be_ended(fleet: Fleet) -> None:
    fleet.surviving = {11}
    said, ended = force(fleet, shown(ALDER, 120), shown(BIRCH, 50))
    assert fleet.at == 1000 + SETTLE
    assert said[3] == f"birch (0b0b0b0b): {GONE}"
    assert ended == {B} and record(fleet).runs[0].entries[1].shown_for == 65


def test_when_asked_to_a_session_never_shown_its_notice_is_ended_and_named_so(
    fleet: Fleet,
) -> None:
    said, ended = force(fleet, shown(ALDER, None), unseen=True, unanswered="no answer")
    assert said[2] == f"{FORCED}; its notice was never found in its transcript"
    assert ended == {A}
    assert record(fleet).runs[0].unseen is True
    assert record(fleet).runs[0].entries[0].shown_for is None


def test_when_asked_to_a_session_that_had_its_notice_briefly_is_ended_and_named_so(
    fleet: Fleet,
) -> None:
    said, ended = force(fleet, shown(ALDER, 10), unseen=True)
    assert said[2] == f"{FORCED}; it had its notice for 10 seconds"
    assert ended == {A}


def test_each_forced_end_is_noted_with_its_rung_and_the_unsaved_work(fleet: Fleet) -> None:
    fleet.unsaved = ([HELD], ["/gone: unreadable"])
    force(fleet, shown(ALDER, 120), shown(BIRCH, None), unseen=True)
    assert fleet.noted == [
        {
            "event": "cycle-forced",
            "cycle": ID,
            "agent": "alder",
            "session": A,
            "harness": "claude",
            "rung": "confirmed",
            "shown_for": 120,
            "began": 1000,
            "status": "ended",
            "closed": True,
            "unsaved": [HELD],
            "unread_places": 1,
        },
        {
            "event": "cycle-forced",
            "cycle": ID,
            "agent": "birch",
            "session": B,
            "harness": "codex",
            "rung": "unseen",
            "shown_for": None,
            "began": 1000,
            "status": "ended",
            "closed": True,
            "unsaved": [HELD],
            "unread_places": 1,
        },
    ]


def test_a_notice_had_for_less_than_a_minute_is_the_unseen_rung(fleet: Fleet) -> None:
    force(fleet, shown(ALDER, 59), shown(BIRCH, 60), unseen=True)
    assert [(e["rung"], e["shown_for"]) for e in fleet.noted] == [
        ("unseen", 59),
        ("confirmed", 60),
    ]


def test_a_forced_end_whose_processes_stay_is_noted_as_still_running(fleet: Fleet) -> None:
    fleet.surviving = {11}
    force(fleet)
    assert [(e["agent"], e["status"]) for e in fleet.noted] == [("alder", "still running")]


def test_a_session_nobody_tried_to_end_is_not_noted_as_forced(fleet: Fleet) -> None:
    del fleet.table[10]
    force(fleet, shown(ALDER, 120), shown(BIRCH, 10))
    assert [entry[1] for entry in entries(fleet)] == ["ended by itself", "left alone"]
    assert fleet.noted == []


def test_a_forced_end_the_history_cannot_take_is_said_and_stays_ended(fleet: Fleet) -> None:
    fleet.history_fails = sqlite3.OperationalError("database is locked")
    said, ended = force(fleet)
    unwritten = (
        "alder (0a0a0a0a): this forced end could not be written to the run history "
        f"(database is locked), so no alert will report it; it is in {fleet.directory / NAME}"
    )
    assert said[2:] == [FORCED, unwritten, summary(fleet, 1, 0)]
    assert ended == {A}
    assert entries(fleet) == [("alder", "ended", None)]


def unbound(fleet: Fleet) -> None:
    del fleet.bindings["alder"]


def without_a_session(fleet: Fleet) -> None:
    fleet.bindings["alder"] = replace(fleet.bindings["alder"], session_id=None)


def rebound(fleet: Fleet) -> None:
    fleet.bindings["alder"] = replace(fleet.bindings["alder"], session_id="0d0d0d0d-dddd")


def restarted(fleet: Fleet) -> None:
    fleet.bindings["alder"] = replace(fleet.bindings["alder"], owner=11)


def another_harness(fleet: Fleet) -> None:
    fleet.bindings["alder"] = replace(fleet.bindings["alder"], harness="pi")


def unplaced(fleet: Fleet) -> None:
    fleet.bindings["alder"] = replace(fleet.bindings["alder"], target=None)


def tmux_silent(fleet: Fleet) -> None:
    fleet.tmux_problem = f"tmux on {SOCKET} exited 1"


def pane_gone(fleet: Fleet) -> None:
    del fleet.panes["%1"]


def elsewhere(fleet: Fleet) -> None:
    fleet.table[10] = Process(1, BEGAN, "claude")


def renamed_and_elsewhere(fleet: Fleet) -> None:
    fleet.panes["%1"] = (Pane(1020, "$2", "other"),)


def commanded_from_inside(fleet: Fleet) -> None:
    fleet.table[fleet.own] = Process(11, BEGAN, "python")


def nested(fleet: Fleet) -> None:
    fleet.table[20] = Process(11, BEGAN, "codex")


def same_pane_recorded(fleet: Fleet) -> None:
    fleet.bindings["birch"] = replace(fleet.bindings["birch"], target=Target(SOCKET, "x", "%1"))


def ownerless(fleet: Fleet) -> None:
    fleet.bindings["cedar"] = Binding("pi", "0c0c0c0c-cccc", None, None, None)


def unpaused(fleet: Fleet) -> None:
    fleet.pause = StartDecision("allowed", "pause marker absent")


def pause_unknown(fleet: Fleet) -> None:
    fleet.pause = StartDecision("unavailable", "marker directory is not protected")


UNBOUND = "Bellhop no longer binds a session to this agent; close what is left of it yourself"
ANOTHER = "it now runs as another process than the one that was asked; run this again"
NOT_UNDER = "its process was not found under its tmux pane; close it yourself"
CHANGES: list[tuple[Callable[[Fleet], None], str]] = [
    (unbound, UNBOUND),
    (without_a_session, UNBOUND),
    (rebound, "Bellhop now binds another session to this agent; run this again"),
    (restarted, ANOTHER),
    (another_harness, ANOTHER),
    (unplaced, "Bellhop recorded no tmux pane for it; close it yourself"),
    (
        tmux_silent,
        (
            f"its tmux pane could not be checked (tmux on {SOCKET} exited 1); run this again or "
            "close it yourself"
        ),
    ),
    (pane_gone, "its process runs, but its tmux pane is not listed; close it yourself"),
    (elsewhere, NOT_UNDER),
    (renamed_and_elsewhere, NOT_UNDER),
    (commanded_from_inside, "this command runs in its tmux pane; run it from another terminal"),
    (nested, "its tmux pane also holds the session of birch; close it yourself"),
    (same_pane_recorded, "its tmux pane also holds the session of birch; close it yourself"),
    (
        ownerless,
        (
            "the bound session of cedar has no recorded process, so it could be in this pane; "
            "close this one yourself"
        ),
    ),
    (unpaused, "starts are no longer paused; set the pause again, then run this again"),
    (
        pause_unknown,
        "the pause could not be checked (marker directory is not protected); run this again",
    ),
]


@pytest.mark.parametrize(("change", "reason"), CHANGES, ids=[c.__name__ for c, _ in CHANGES])
def test_a_session_is_left_alone_unless_everything_about_it_is_established(
    fleet: Fleet, change: Callable[[Fleet], None], reason: str
) -> None:
    change(fleet)
    said, ended = force(fleet)
    assert said[2:] == [f"alder (0a0a0a0a): not ended: {reason}", summary(fleet, 0, 1)]
    assert ended == frozenset() and fleet.closed == [] and 10 in fleet.table
    assert entries(fleet) == [("alder", "left alone", reason)]


@pytest.mark.parametrize(("change", "reason"), CHANGES, ids=[c.__name__ for c, _ in CHANGES])
def test_a_session_is_left_alone_when_any_of_it_changes_while_the_record_is_written(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, change: Callable[[Fleet], None], reason: str
) -> None:
    after_ending_is_written(monkeypatch, lambda: change(fleet))
    said, ended = force(fleet)
    assert said[2] == f"alder (0a0a0a0a): not ended: {reason}"
    assert ended == frozenset() and fleet.closed == [] and 10 in fleet.table
    assert entries(fleet) == [("alder", "left alone", reason)]


DURING_THE_LOOKUP = [
    pair for pair in CHANGES if pair[0] in (unbound, rebound, restarted, unpaused, pause_unknown)
]


@pytest.mark.parametrize(
    ("change", "reason"), DURING_THE_LOOKUP, ids=[c.__name__ for c, _ in DURING_THE_LOOKUP]
)
def test_a_session_is_left_alone_when_it_changes_during_the_last_look_at_its_pane(
    fleet: Fleet, change: Callable[[Fleet], None], reason: str
) -> None:
    listing = fleet.list_panes

    def changing(socket: str) -> tuple[Listed, str | None]:
        found = listing(socket)
        if len(fleet.listings) == 2:
            change(fleet)
        return found

    fleet.list_panes = changing  # type: ignore[method-assign]
    said, ended = force(fleet)
    assert len(fleet.listings) == 2
    assert said[2] == f"alder (0a0a0a0a): not ended: {reason}"
    assert ended == frozenset() and fleet.closed == [] and 10 in fleet.table
    assert entries(fleet) == [("alder", "left alone", reason)]


def test_a_socket_named_by_another_path_is_still_the_same_pane(
    fleet: Fleet, tmp_path: Path
) -> None:
    real = tmp_path / "tmux-real"
    real.touch()
    (tmp_path / "tmux-link").symlink_to(real)
    fleet.bindings["alder"] = replace(
        fleet.bindings["alder"], target=Target(str(real), "alder", "%1")
    )
    fleet.bindings["birch"] = replace(
        fleet.bindings["birch"], target=Target(str(tmp_path / "tmux-link"), "x", "%1")
    )
    fleet.list_panes = lambda socket: (dict(fleet.panes), None)  # type: ignore[method-assign]
    assert force(fleet)[0][2] == (
        "alder (0a0a0a0a): not ended: its tmux pane also holds the session of birch; "
        "close it yourself"
    )


def test_the_same_pane_number_on_another_tmux_server_is_another_pane(fleet: Fleet) -> None:
    fleet.bindings["birch"] = replace(
        fleet.bindings["birch"], target=Target("/run/tmux/other", "birch", "%1")
    )
    assert force(fleet)[1] == {A}


def test_a_pane_that_became_another_process_tree_while_the_record_was_written_is_left_alone(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    def moved() -> None:
        fleet.table[77] = Process(1, BEGAN, "zsh")
        fleet.table[10] = Process(77, BEGAN, "claude")
        fleet.panes["%1"] = (Pane(77, "$1", "alder"),)

    after_ending_is_written(monkeypatch, moved)
    said, _ = force(fleet)
    reason = "its tmux pane changed while the record was written; run this again"
    assert said[2] == f"alder (0a0a0a0a): not ended: {reason}"
    assert fleet.closed == [] and entries(fleet) == [("alder", "left alone", reason)]


def test_a_session_that_ends_while_the_record_is_written_is_ended_and_not_forced(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    after_ending_is_written(monkeypatch, lambda: fleet.table.pop(10, None))
    said, ended = force(fleet)
    assert said[2:] == ["alder (0a0a0a0a): ended", summary(fleet, 0, 0)]
    assert ended == {A} and fleet.closed == []
    assert entries(fleet) == [("alder", "ended by itself", None)]


@pytest.mark.parametrize("failing_look", [1, 2])
def test_a_look_that_fails_leaves_that_session_alone_on_record_and_the_next_is_still_handled(
    fleet: Fleet, failing_look: int
) -> None:
    look = fleet.look
    looks: list[int] = []

    def locked() -> tuple[dict[str, Binding], dict[int, Process]]:
        looks.append(1)
        if len(looks) == failing_look:
            raise sqlite3.OperationalError("database is locked")
        return look()

    fleet.look = locked  # type: ignore[method-assign]
    said, ended = force(fleet, shown(ALDER, 120), shown(BIRCH, 120))
    again = " again" if failing_look == 2 else ""
    reason = f"it could not be checked{again} (database is locked); run this again"
    assert said[2:4] == [f"alder (0a0a0a0a): not ended: {reason}", f"birch (0b0b0b0b): {GONE}"]
    assert ended == {B} and fleet.closed == [(SOCKET, "%2")]
    assert entries(fleet) == [("alder", "left alone", reason), ("birch", "ended", None)]


def test_a_process_that_outlives_its_pane_keeps_the_session_from_counting_as_ended(
    fleet: Fleet,
) -> None:
    fleet.surviving = {11}
    said, ended = force(fleet)
    detail = "1 of the processes noted in its pane still run: 11"
    assert said[2:] == [
        f"alder (0a0a0a0a): its tmux pane was closed, but {detail}; end them yourself",
        summary(fleet, 0, 1),
    ]
    assert ended == frozenset() and fleet.at == 1000 + SETTLE
    assert entries(fleet) == [("alder", "still running", detail)]


def test_a_process_that_takes_a_few_seconds_to_go_is_waited_for(fleet: Fleet) -> None:
    fleet.lingering = {10: 3}
    assert force(fleet)[0][2] == FORCED
    assert fleet.at == 1003
    assert record(fleet).runs[0].entries[0].at == 1000


def test_a_process_started_in_the_pane_while_the_record_was_written_is_watched_and_recorded(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    def spawned() -> None:
        fleet.table[12] = Process(10, BEGAN, "pytest")
        fleet.surviving = {12}

    after_ending_is_written(monkeypatch, spawned)
    close = fleet.close
    noted: list[bool] = []

    def closing(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        noted.append((12, STARTED) in record(fleet).runs[0].entries[0].members)
        return close(socket, pane, root)

    fleet.close = closing  # type: ignore[method-assign]
    assert force(fleet)[0][2].endswith("still run: 12; end them yourself")
    assert noted == [True]


def changing_after_each_entry(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, changes: list[Callable[[], object]]
) -> None:
    write = cycle_record.write
    left = list(changes)

    def changing(path: Path, text: str, what: str, limit: int) -> None:
        write(path, text, what, limit)
        if '"ending"' in text and left:
            left.pop(0)()

    monkeypatch.setattr(cycle_force, "write", changing)


def test_a_session_that_moved_into_the_pane_while_the_processes_were_noted_stops_the_close(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    def joined() -> None:
        fleet.bindings["birch"] = replace(
            fleet.bindings["birch"], target=fleet.bindings["alder"].target
        )

    spawned = partial(fleet.table.update, {12: Process(10, BEGAN, "pytest")})
    changing_after_each_entry(fleet, monkeypatch, [spawned, joined])
    said, ended = force(fleet)
    assert said[2] == (
        "alder (0a0a0a0a): not ended: its tmux pane also holds the session of birch; close it "
        "yourself"
    )
    assert ended == frozenset() and fleet.closed == []


def test_a_pane_that_keeps_gaining_processes_is_not_closed_with_one_unrecorded(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = partial(fleet.table.update, {12: Process(10, BEGAN, "pytest")})
    second = partial(fleet.table.update, {13: Process(10, BEGAN, "pytest")})
    changing_after_each_entry(fleet, monkeypatch, [first, second])
    said, ended = force(fleet)
    assert said[2] == (
        "alder (0a0a0a0a): not ended: its tmux pane kept gaining processes while the record was "
        "written; run this again"
    )
    assert ended == frozenset() and fleet.closed == []


def test_a_survivor_of_a_session_ended_unseen_is_said_with_what_it_never_saw(fleet: Fleet) -> None:
    fleet.surviving = {11}
    said, _ = force(fleet, shown(ALDER, None), unseen=True)
    assert said[2].endswith(
        "still run: 11; end them yourself; its notice was never found in its transcript"
    )


def test_a_process_that_cannot_be_noted_before_the_close_leaves_the_session_alone(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = cycle_record.write
    texts: list[str] = []

    def full_after_the_first_entry(path: Path, text: str, what: str, limit: int) -> None:
        texts.append(text)
        if len(texts) == 3:
            raise OSError("No space left on device")
        write(path, text, what, limit)
        if '"ending"' in text:
            fleet.table[12] = Process(10, BEGAN, "pytest")

    monkeypatch.setattr(cycle_force, "write", full_after_the_first_entry)
    said, ended = force(fleet)
    assert "[12," not in texts[1] and "[12," in texts[2]
    assert said[2] == (
        "alder (0a0a0a0a): not ended: the record could not be written first (No space left on "
        "device); run this again"
    )
    assert ended == frozenset() and fleet.closed == []


def test_a_pane_that_holds_another_process_by_the_time_tmux_looks_is_left_alone(
    fleet: Fleet,
) -> None:
    close = fleet.close

    def replaced(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        fleet.panes[pane] = (Pane(4242, "$1", "alder"),)
        return close(socket, pane, root)

    fleet.close = replaced  # type: ignore[method-assign]
    said, ended = force(fleet)
    reason = (
        "tmux left its pane alone: it no longer holds the process that was checked; run this again"
    )
    assert said[2:] == [f"alder (0a0a0a0a): not ended: {reason}", summary(fleet, 0, 1)]
    assert ended == frozenset() and entries(fleet) == [("alder", "left alone", reason)]
    assert fleet.at == 1000 and 10 in fleet.table


def test_an_end_tmux_did_not_confirm_is_not_counted_as_forced(fleet: Fleet) -> None:
    fleet.tmux_silent = f"tmux on {SOCKET} did not answer"
    said, ended = force(fleet)
    detail = f"tmux did not confirm closing its pane (tmux on {SOCKET} did not answer)"
    assert said[2:] == [
        f"alder (0a0a0a0a): ended: every process noted in its pane is gone, though {detail}",
        summary(fleet, 0, 0),
    ]
    assert ended == {A} and entries(fleet) == [("alder", "ended", detail)]
    assert record(fleet).runs[0].entries[0].closed is False


def test_a_process_that_left_the_panes_tree_while_the_record_was_written_is_still_watched(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    def orphaned() -> None:
        fleet.table[11] = Process(1, BEGAN, "git")
        fleet.surviving = {11}

    after_ending_is_written(monkeypatch, orphaned)
    assert force(fleet)[0][2].endswith("still run: 11; end them yourself")


def test_a_reused_process_id_is_not_taken_for_a_survivor(fleet: Fleet) -> None:
    close = fleet.close

    def reusing(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        closed = close(socket, pane, root)
        fleet.table[11] = Process(1, datetime(2027, 1, 15, 9, tzinfo=UTC), "cron")
        return closed

    fleet.close = reusing  # type: ignore[method-assign]
    assert force(fleet)[0][2] == FORCED


def test_when_tmux_cannot_be_asked_the_session_is_said_to_still_run(fleet: Fleet) -> None:
    fleet.tmux_refuses = f"tmux on {SOCKET} exited 1"
    said, ended = force(fleet)
    detail = (
        f"tmux did not confirm closing its pane (tmux on {SOCKET} exited 1); 3 of the processes "
        "noted in its pane still run: 10 11 1010"
    )
    assert said[2:] == [
        f"alder (0a0a0a0a): {detail}; run this again or close it yourself",
        summary(fleet, 0, 1),
    ]
    assert ended == frozenset() and entries(fleet) == [("alder", "still running", detail)]


def test_a_session_that_left_while_tmux_could_not_be_asked_was_not_forced(fleet: Fleet) -> None:
    def refusing(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        for pid in (10, 11, 1010):
            del fleet.table[pid]
        return None, "tmux unavailable"

    fleet.close = refusing  # type: ignore[method-assign]
    said, ended = force(fleet)
    detail = "tmux did not confirm closing its pane (tmux unavailable)"
    assert said[2:] == [
        f"alder (0a0a0a0a): ended: every process noted in its pane is gone, though {detail}",
        summary(fleet, 0, 0),
    ]
    assert ended == {A} and entries(fleet) == [("alder", "ended", detail)]


def test_when_the_processes_cannot_be_listed_afterwards_nothing_is_claimed(fleet: Fleet) -> None:
    close = fleet.close

    def blinding(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        fleet.blind = True
        return close(socket, pane, root)

    fleet.close = blinding  # type: ignore[method-assign]
    said, ended = force(fleet)
    assert said[2:] == [
        (
            "alder (0a0a0a0a): its tmux pane was closed, but its processes could not be "
            "listed since; `slimemold cycle status` shows what runs"
        ),
        summary(fleet, 0, 1),
    ]
    assert ended == frozenset() and entries(fleet) == [("alder", "not observed", None)]
    assert [(e["agent"], e["status"], e["closed"]) for e in fleet.noted] == [
        ("alder", "not observed", True)
    ]


def test_an_unobserved_end_of_a_session_that_had_its_notice_briefly_says_how_long(
    fleet: Fleet,
) -> None:
    close = fleet.close

    def blinding(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        fleet.blind = True
        return close(socket, pane, root)

    fleet.close = blinding  # type: ignore[method-assign]
    said, _ = force(fleet, shown(ALDER, 10), unseen=True)
    assert said[2].endswith("shows what runs; it had its notice for 10 seconds")


def test_a_look_that_worked_once_does_not_stand_for_the_last_one(fleet: Fleet) -> None:
    fleet.surviving = {11}
    sleep = fleet.sleep

    def blinding(seconds: float) -> None:
        sleep(seconds)
        fleet.blind = True

    fleet.console = replace(fleet.console, sleep=blinding)
    force(fleet)
    assert entries(fleet) == [("alder", "not observed", None)]


def test_one_failed_listing_does_not_hide_a_later_good_one(fleet: Fleet) -> None:
    close = fleet.close
    sleep = fleet.sleep

    def blinding(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        fleet.blind = True
        return close(socket, pane, root)

    def seeing_again(seconds: float) -> None:
        sleep(seconds)
        fleet.blind = False

    fleet.close = blinding  # type: ignore[method-assign]
    fleet.console = replace(fleet.console, sleep=seeing_again)
    assert force(fleet)[0][2] == FORCED
    assert fleet.at == 1001


def blocked(fleet: Fleet, **forcing: object) -> list[str]:
    before = len(fleet.said)
    ended = force_all(ID, [shown(ALDER, 120)], None, fleet.forcing(**forcing))  # type: ignore[arg-type]
    said = fleet.said[before:]
    assert ended == frozenset() and fleet.closed == [] and 10 in fleet.table
    assert len(said) == 1 and said[0].startswith("Nobody is ended by force: ")
    assert said[0].endswith(". Run this again once that is repaired.")
    return said


def test_nobody_is_ended_when_the_record_cannot_be_read(fleet: Fleet) -> None:
    path = fleet.directory / NAME
    path.write_text("{")
    path.chmod(0o600)
    assert blocked(fleet) == [
        (
            "Nobody is ended by force: unreadable record of forced ends (Expecting property "
            f"name enclosed in double quotes: line 1 column 2 (char 1)): {path} is left as it "
            "is. Move it away and this command starts a new one; the processes noted in it are "
            "then no longer looked at. Run this again once that is repaired."
        )
    ]
    assert path.read_text() == "{"


def test_nobody_is_ended_when_the_record_cannot_be_written(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_write(monkeypatch, 1)
    assert "No space left on device" in blocked(fleet)[0]


def test_nobody_is_ended_when_the_record_would_be_too_large_and_the_way_out_is_named(
    fleet: Fleet,
) -> None:
    fleet.unsaved = (["x" * 1024] * (LIMIT // 1024), [])
    assert blocked(fleet)[0].endswith(
        f"the record of forced ends would exceed its size limit: {fleet.directory / NAME}. Move "
        "it away and this command "
        "starts a new one; the processes noted in it are then no longer looked at. Run this again "
        "once that is repaired."
    )


def test_nobody_is_ended_when_the_unsaved_work_cannot_be_read_and_an_older_record_stays(
    fleet: Fleet,
) -> None:
    earlier = Record("d" * 32, (Run(900, False, (), ()),))
    save(fleet.directory / NAME, earlier)

    def unreadable() -> tuple[list[str], list[str]]:
        raise OSError("agents directory is missing")

    said = blocked(fleet, edges=replace(fleet.edges(), unsaved=unreadable))
    assert "agents directory is missing" in said[0]
    assert load(fleet.directory / NAME) == earlier
    assert not (fleet.directory / PREVIOUS).exists()


def test_a_later_run_of_the_same_shutdown_adds_to_the_record(fleet: Fleet) -> None:
    force(fleet, shown(ALDER, 30))
    fleet.unsaved = ([], [])
    fleet.at = 1100
    force(fleet, shown(ALDER, 30))
    runs = record(fleet).runs
    assert [(r.at, r.unsaved, [(e.outcome, e.shown_for) for e in r.entries]) for r in runs] == [
        (1000, (HELD,), [("left alone", 30)]),
        (1100, (), [("ended", 130)]),
    ]


def test_the_record_of_an_earlier_shutdown_is_kept_aside_and_that_is_said(fleet: Fleet) -> None:
    earlier = Record("d" * 32, (Run(900, False, (), ()),))
    save(fleet.directory / NAME, earlier)
    said, _ = force(fleet)
    assert said[0] == f"The record of forced ends of shutdown dddddddd is now {PREVIOUS}."
    assert load(fleet.directory / PREVIOUS) == earlier
    assert record(fleet).id == ID and len(record(fleet).runs) == 1


def test_an_interrupt_while_a_session_is_ended_says_where_the_record_is(fleet: Fleet) -> None:
    close = fleet.close

    def interrupted(socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        close(socket, pane, root)
        raise KeyboardInterrupt

    fleet.close = interrupted  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        force(fleet)
    assert fleet.said[-1] == (
        "Interrupted while alder (0a0a0a0a) was being checked or ended; an entry `ending` for it "
        f"in {fleet.directory / NAME} means its pane may have been closed. Run this again: it "
        "looks at its processes."
    )
    assert entries(fleet) == [("alder", "ending", None)]


def open_end(
    outcome: Outcome, pids: tuple[tuple[int, str], ...], closed: bool = False, at: int = 900
) -> Record:
    entry = Entry(
        "alder",
        A,
        "claude",
        10,
        STARTED,
        at,
        120,
        outcome,
        None,
        SOCKET,
        "%1",
        pids,
        closed,
    )
    return Record(ID, (Run(at, False, (), (), (entry,)),))


CLOSED_BUT = (
    "alder (0a0a0a0a): its tmux pane was closed by force, but 1 of the processes noted in its "
    "pane still run: 11; end them yourself"
)
MAYBE_CLOSED = (
    "alder (0a0a0a0a): an earlier run began to end it by force and its pane may not have been "
    "closed; 1 of the processes noted in its pane still run: 11; `slimemold cycle status` shows "
    "what runs"
)


@pytest.mark.parametrize(
    ("outcome", "closed", "said"),
    [
        ("still running", True, CLOSED_BUT),
        ("not observed", True, CLOSED_BUT),
        ("still running", False, MAYBE_CLOSED),
        ("not observed", False, MAYBE_CLOSED),
    ],
)
def test_processes_left_from_an_earlier_forced_end_are_found_by_any_later_run(
    fleet: Fleet, outcome: Outcome, closed: bool, said: str
) -> None:
    earlier = open_end(outcome, ((11, STARTED), (10, LATER), (4242, STARTED)), closed)
    save(fleet.directory / NAME, earlier)
    assert surviving(ID, fleet.forcing()) == ({A: said}, None)
    assert record(fleet) == earlier


def test_an_end_a_stopped_run_left_open_still_shows_its_processes(fleet: Fleet) -> None:
    save(fleet.directory / NAME, open_end("ending", ((11, STARTED),)))
    assert surviving(ID, fleet.forcing()) == ({A: MAYBE_CLOSED}, None)
    assert surviving(ID, fleet.forcing()) == ({A: MAYBE_CLOSED}, None)


def test_the_processes_of_two_open_ends_of_one_session_are_named_together(fleet: Fleet) -> None:
    first = open_end("still running", ((11, STARTED),), closed=True)
    second = open_end("not observed", ((10, STARTED),), at=950)
    save(fleet.directory / NAME, replace(first, runs=(*first.runs, *second.runs)))
    assert surviving(ID, fleet.forcing()) == (
        {
            A: (
                "alder (0a0a0a0a): its tmux pane was closed by force, but 2 of the processes "
                "noted in its pane still run: 10 11; end them yourself"
            )
        },
        None,
    )


def test_a_record_that_cannot_be_brought_up_to_date_still_names_the_survivors(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    save(fleet.directory / NAME, open_end("ending", ((11, STARTED),)))
    failing_write(monkeypatch, 1)
    assert surviving(ID, fleet.forcing()) == (
        {A: MAYBE_CLOSED},
        (
            "were checked, but the record of forced ends could not be brought up to date: No space "
            "left on device"
        ),
    )


@pytest.mark.parametrize("outcome", ["ended", "left alone", "ended by itself"])
def test_an_end_that_was_seen_through_or_never_begun_leaves_nothing_to_find(
    fleet: Fleet, outcome: Outcome
) -> None:
    save(fleet.directory / NAME, open_end(outcome, ALDER_PANE))
    assert surviving(ID, fleet.forcing()) == ({}, None)


def test_an_end_a_stopped_run_left_open_is_recorded_as_not_observed(fleet: Fleet) -> None:
    save(fleet.directory / NAME, open_end("ending", ((4242, STARTED),)))
    assert surviving(ID, fleet.forcing()) == ({}, None)
    first = record(fleet).runs[0].entries[0]
    assert (first.outcome, first.detail) == ("not observed", STOPPED)
    assert [
        (e["cycle"], e["session"], e["status"], e["shown_for"], e["began"]) for e in fleet.noted
    ] == [(ID, A, "not observed", 120, 900)]
    assert surviving(ID, fleet.forcing()) == ({}, None)
    assert len(fleet.noted) == 1


def test_only_the_end_left_open_is_noted_not_the_ones_settled_before_it(fleet: Fleet) -> None:
    done = open_end("ended", ((10, STARTED),), closed=True)
    (settled,) = done.runs[0].entries
    (left,) = open_end("ending", ((4242, STARTED),)).runs[0].entries
    both = replace(done.runs[0], entries=(settled, replace(left, agent="birch", session_id=B)))
    save(fleet.directory / NAME, replace(done, runs=(both,)))
    assert surviving(ID, fleet.forcing()) == ({}, None)
    assert [(e["agent"], e["status"]) for e in fleet.noted] == [("birch", "not observed")]


def test_an_end_left_open_that_the_history_cannot_take_is_settled_and_said_once(
    fleet: Fleet,
) -> None:
    save(fleet.directory / NAME, open_end("ending", ((4242, STARTED),)))
    fleet.history_fails = sqlite3.OperationalError("database is locked")
    unwritten = (
        "were checked, but one an earlier run began could not be written to the run history, "
        "so no alert will report it: database is locked"
    )
    assert surviving(ID, fleet.forcing()) == ({}, unwritten)
    assert record(fleet).runs[0].entries[0].outcome == "not observed"
    fleet.history_fails = None
    assert surviving(ID, fleet.forcing()) == ({}, None)
    assert fleet.noted == []


def test_an_end_left_open_whose_record_cannot_be_saved_is_not_noted_until_it_can(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    save(fleet.directory / NAME, open_end("ending", ((4242, STARTED),)))
    with monkeypatch.context() as full:
        failing_write(full, 1)
        _, problem = surviving(ID, fleet.forcing())
    assert problem is not None and problem.startswith("were checked, but the record of forced")
    assert fleet.noted == []
    assert surviving(ID, fleet.forcing()) == ({}, None)
    assert [e["status"] for e in fleet.noted] == ["not observed"]


def test_the_record_of_another_shutdown_says_nothing_about_this_one(fleet: Fleet) -> None:
    other = replace(open_end("still running", ALDER_PANE), id="d" * 32)
    save(fleet.directory / NAME, other)
    assert surviving(ID, fleet.forcing()) == ({}, None)
    none = replace(fleet.forcing(), directory=fleet.directory / "none")
    assert surviving(ID, none) == ({}, None)
    assert load(fleet.directory / NAME) == other


GOOD = open_end("ended", ((10, STARTED),))


def document(change: Callable[[dict[str, object]], object]) -> str:
    runs = json.loads(json.dumps([asdict(r) for r in GOOD.runs]))
    data: dict[str, object] = {"version": 1, "id": GOOD.id, "runs": runs}
    change(data)
    return json.dumps(data)


def first_run(data: dict[str, object]) -> dict[str, object]:
    runs = data["runs"]
    assert isinstance(runs, list)
    found: dict[str, object] = runs[0]
    return found


def first_entry(data: dict[str, object]) -> dict[str, object]:
    listed = first_run(data)["entries"]
    assert isinstance(listed, list)
    found: dict[str, object] = listed[0]
    return found


BAD: dict[str, Callable[[dict[str, object]], object]] = {
    "another version": lambda d: d.update(version=2),
    "a true version": lambda d: d.update(version=True),
    "an extra key": lambda d: d.update(note="x"),
    "a short id": lambda d: d.update(id="abc"),
    "runs that are no list": lambda d: d.update(runs={}),
    "a run that is no object": lambda d: d.update(runs=["x"]),
    "a run without its time": lambda d: first_run(d).pop("at"),
    "a run at a negative time": lambda d: first_run(d).update(at=-1),
    "a run whose option is no yes or no": lambda d: first_run(d).update(unseen=1),
    "work that is no text": lambda d: first_run(d).update(unsaved=[1]),
    "work with a control character": lambda d: first_run(d).update(unread=["a\x1bb"]),
    "entries that are no list": lambda d: first_run(d).update(entries="x"),
    "an entry that is no object": lambda d: first_run(d).update(entries=["x"]),
    "an unknown outcome": lambda d: first_entry(d).update(outcome="killed"),
    "an agent that is no name": lambda d: first_entry(d).update(agent="../x"),
    "a harness that is no name": lambda d: first_entry(d).update(harness="../x"),
    "a session that is no identifier": lambda d: first_entry(d).update(session_id="a b"),
    "a process ID of zero": lambda d: first_entry(d).update(pid=0),
    "a start that is no text": lambda d: first_entry(d).update(process_started_at=5),
    "a negative time": lambda d: first_entry(d).update(at=-1),
    "a negative time with the notice": lambda d: first_entry(d).update(shown_for=-1),
    "a true time with the notice": lambda d: first_entry(d).update(shown_for=True),
    "a socket that is no text": lambda d: first_entry(d).update(socket=5),
    "a pane that is no pane": lambda d: first_entry(d).update(pane="work:%1"),
    "processes that are no list": lambda d: first_entry(d).update(members="x"),
    "a process without a start": lambda d: first_entry(d).update(members=[[10]]),
    "a process of pid zero": lambda d: first_entry(d).update(members=[[0, STARTED]]),
    "a start that is no time": lambda d: first_entry(d).update(members=[[10, "soon"]]),
    "an entry missing a key": lambda d: first_entry(d).pop("socket"),
    "a closed pane without its processes": lambda d: first_entry(d).update(members=[]),
    "a closed pane that is not named": lambda d: first_entry(d).update(pane=None),
    "a begun end without its socket": lambda d: first_entry(d).update(
        outcome="ending", socket=None
    ),
    "a survivor without its processes": lambda d: first_entry(d).update(
        outcome="still running", members=[]
    ),
    "an unobserved end without its socket": lambda d: first_entry(d).update(
        outcome="not observed", socket=None
    ),
    "a closing that is no yes or no": lambda d: first_entry(d).update(closed=1),
    "a closed pane where nothing was closed": lambda d: first_entry(d).update(
        outcome="left alone", closed=True
    ),
    "a closed pane before the close": lambda d: first_entry(d).update(
        outcome="ending", closed=True
    ),
}


def test_a_record_reads_back_as_it_was_written(tmp_path: Path) -> None:
    save(tmp_path / NAME, GOOD)
    assert load(tmp_path / NAME) == GOOD
    assert load(tmp_path / "absent.json") is None


@pytest.mark.parametrize("flaw", BAD)
def test_a_record_that_is_not_what_this_command_writes_is_refused(
    tmp_path: Path, flaw: str
) -> None:
    path = tmp_path / NAME
    path.write_text(document(BAD[flaw]))
    path.chmod(0o600)
    with pytest.raises(ValueError, match="unreadable record of forced ends"):
        load(path)


def test_a_record_others_can_write_is_refused(tmp_path: Path) -> None:
    save(tmp_path / NAME, GOOD)
    (tmp_path / NAME).chmod(0o666)
    with pytest.raises(ValueError, match="unreadable record of forced ends"):
        load(tmp_path / NAME)


def test_the_processes_of_a_pane_are_its_root_and_everything_below_it() -> None:
    table = {
        1: Process(0, BEGAN, "init"),
        5: Process(1, BEGAN, "zsh"),
        6: Process(5, BEGAN, "claude"),
        7: Process(6, BEGAN, "git"),
        8: Process(1, BEGAN, "zsh"),
        9: Process(8, BEGAN, "vim"),
        30: Process(31, BEGAN, "a"),
        31: Process(30, BEGAN, "b"),
    }
    assert members(5, table) == ((5, STARTED), (6, STARTED), (7, STARTED))
    assert members(30, table) == ((30, STARTED), (31, STARTED))
    assert members(4, table) == ()
    assert remaining([(5, STARTED), (6, LATER), (99, STARTED)], table) == [5]
