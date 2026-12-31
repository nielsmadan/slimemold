from dataclasses import replace
from pathlib import Path

import pytest

from fixtures.cycle_wire import ID, STARTED, A, B, Fleet
from slimemold.fleet_cycle.cycle_record import NAME, Asked, Cycle, load, save
from slimemold.fleet_cycle.cycle_start import ALONE, DONE, prompt, start

GONE = Cycle(
    ID,
    1_797_494_400,
    (
        Asked("alder", A, "claude", 10, STARTED, "rung", "cb_00000000000a", 0, 950),
        Asked("birch", B, "pi", 20, STARTED, "rung", "cb_00000000000b", 0, 950),
    ),
)
HEAD = "Start after shutdown abcdef01 of 2026-12-17 08:00 UTC: alder, birch." + ALONE
ALL_BACK = "Start after shutdown abcdef01: all 2 agents are running."
NEXT = (
    " Run this again once it is clear. An agent whose state stays unclear has to be "
    "checked and started by hand; docs/user/pausing-and-stopping.md says how."
)
RUN = "5" * 32


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    found = Fleet(tmp_path, "alder", "birch", wait=30)
    found.wire.stopped("alder", A)
    found.wire.stopped("birch", B)
    monkeypatch.setattr("slimemold.scheduler.clock_io.subprocess.run", found.wire)
    save(tmp_path / NAME, GONE)
    return found


def run(fleet: Fleet, name: str = RUN) -> int:
    status, verdict = start(fleet.services(), fleet.directory, fleet.console, name)
    assert verdict == fleet.said[-1]
    return status


def test_each_agent_that_ended_is_started_without_waiting_and_the_record_is_put_away(
    fleet: Fleet,
) -> None:
    assert run(fleet) == 0
    assert fleet.wire.launches == [
        {
            "agent": agent,
            "cause": "cycle abcdef01",
            "key": f"cycle:{ID}:start:{agent}:{RUN}",
            "prompt": prompt(ID),
        }
        for agent in ("alder", "birch")
    ]
    assert fleet.said == [
        HEAD,
        "alder: starting",
        "alder: start requested",
        "birch: starting",
        "birch: start requested",
        "Waiting up to 30 seconds for 2 agents to be running.",
        "alder: running",
        "birch: running",
        ALL_BACK,
    ]
    assert fleet.at == 1005
    assert not (fleet.directory / NAME).exists() and load(fleet.directory / DONE) == GONE


def test_the_start_message_assigns_nothing_and_claims_nothing_about_the_agent() -> None:
    assert prompt(ID) == (
        f"Fleet start after shutdown {ID}. The fleet was shut down and is being started again. "
        "Consult your standing instructions, read your memory.md and state/current.md, end "
        "your away status on Callboard if you set one, and carry on with your work in flight. "
        "No new task is assigned by this notification."
    )


def test_an_agent_already_in_a_new_session_is_left_alone(fleet: Fleet) -> None:
    fleet.wire.running("birch", "new-birch")
    assert run(fleet) == 0
    assert fleet.wire.launched() == ["alder"]
    assert fleet.said[1:4] == [
        "alder: starting",
        "alder: start requested",
        "birch: already running",
    ]


def test_a_session_that_never_left_is_not_back_and_keeps_the_record(fleet: Fleet) -> None:
    fleet.wire.running("birch", B)
    assert run(fleet) == 3
    assert fleet.wire.launched() == ["alder"]
    assert fleet.said[3] == "birch: still runs its session from before the shutdown; not started"
    assert fleet.said[-1] == (
        "Start after shutdown abcdef01: 1 of 2 agents are running; "
        "still in the session from before the shutdown: birch." + NEXT
    )
    assert load(fleet.directory / NAME) == GONE and not (fleet.directory / DONE).exists()


def test_a_start_bellhop_refuses_is_said_at_once_not_waited_for_and_tried_on_a_rerun(
    fleet: Fleet,
) -> None:
    fleet.wire.starting = {"alder": "refused", "birch": "refused"}
    assert run(fleet) == 3
    assert fleet.said[2] == (
        "alder: start failed: bellhop launch: cannot launch 'alder': "
        "start failed: tmux new-session failed: no space"
    )
    assert fleet.at == 1000
    assert fleet.said[-1] == (
        "Start after shutdown abcdef01: 0 of 2 agents are running; not back: alder, birch." + NEXT
    )
    assert run(fleet, "6" * 32) == 0
    assert [asked["key"][-32:] for asked in fleet.wire.launches] == [RUN, RUN, "6" * 32, "6" * 32]


def test_a_start_that_fails_later_is_named_with_its_reason_and_never_started_twice(
    fleet: Fleet,
) -> None:
    fleet.wire.starting = {"birch": "not ready after 90s (login screen)"}
    assert run(fleet) == 3
    reason = "unresolved bellhop binding (failed: start failed: not ready after 90s (login screen))"
    assert fleet.said[-1] == (
        "Start after shutdown abcdef01: 1 of 2 agents are running; "
        f"could not be confirmed: birch ({reason})." + NEXT
    )
    assert fleet.at == 1030
    assert run(fleet, "6" * 32) == 3
    assert fleet.wire.launched() == ["alder", "birch"]
    assert fleet.said[-4:-1] == [HEAD, "alder: already running", f"birch: not started: {reason}"]


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        ("reply lost", "(bellhop launch timed out; outcome unknown)"),
        ("reply broken", "(Expecting value: line 1 column 1 (char 0))"),
    ],
)
def test_a_start_without_a_usable_reply_does_not_stop_the_others_and_is_waited_for(
    fleet: Fleet, outcome: str, said: str
) -> None:
    fleet.wire.starting = {"alder": outcome}
    assert run(fleet) == 0
    assert fleet.said[2] == f"alder: no clear reply to the start request {said}; waiting for it"
    assert fleet.said[3:] == [
        "birch: starting",
        "birch: start requested",
        "Waiting up to 30 seconds for 2 agents to be running.",
        "alder: running",
        "birch: running",
        ALL_BACK,
    ]


def test_the_wait_covers_the_requests_and_ends_on_time(fleet: Fleet) -> None:
    fleet.wire.starting = {"alder": "stuck", "birch": "stuck"}
    fleet.wire.cost = 1
    fleet.console = replace(fleet.console, wait=12)
    assert run(fleet) == 3
    assert fleet.said[5] == "Waiting up to 8 seconds for 2 agents to be running."
    assert 1012 <= fleet.at <= 1016
    assert "could not be confirmed: alder (unresolved bellhop binding (starting: " in fleet.said[-1]


def test_one_look_at_the_fleet_serves_every_agent(fleet: Fleet) -> None:
    fleet.wire.running("alder", "new-alder")
    fleet.wire.running("birch", "new-birch")
    assert run(fleet) == 0
    assert [call[1] for call in fleet.wire.calls] == ["agents", "sessions"] * 2


def test_a_session_that_came_back_and_left_again_is_not_back(fleet: Fleet) -> None:
    def leaves_after_arriving(seconds: float) -> None:
        fleet.sleep(seconds)
        if fleet.at >= 1010:
            fleet.wire.stopped("alder", "new-alder")

    fleet.wire.starting = {"birch": "stuck"}
    fleet.console = replace(fleet.console, sleep=leaves_after_arriving, wait=10)
    assert run(fleet) == 3
    assert fleet.said.count("alder: running") == 1
    assert fleet.said[-1].startswith(
        "Start after shutdown abcdef01: 0 of 2 agents are running; not back: alder; "
        "could not be confirmed: birch ("
    )
    assert load(fleet.directory / NAME) == GONE


def test_when_bellhop_cannot_be_asked_nothing_is_started(fleet: Fleet) -> None:
    fleet.wire.unlisted = True
    assert run(fleet) == 3
    assert fleet.wire.launched() == []
    assert fleet.said[1] == "alder: not started: bellhop agents timed out; outcome unknown"
    assert load(fleet.directory / NAME) == GONE


def test_an_agent_the_clock_may_not_start_is_left_out_and_does_not_hold_the_result(
    fleet: Fleet,
) -> None:
    fleet.recipients = frozenset({"birch"})
    assert run(fleet) == 0
    assert fleet.wire.launched() == ["birch"]
    assert fleet.said[0] == "Start after shutdown abcdef01 of 2026-12-17 08:00 UTC: birch." + ALONE
    assert fleet.said[-1] == (
        "Start after shutdown abcdef01: all 1 agents are running. "
        "Left out, not in clock_recipients: alder."
    )


def test_an_agent_bellhop_does_not_know_is_unclear_and_the_others_start(fleet: Fleet) -> None:
    del fleet.wire.agents["alder"]
    assert run(fleet) == 3
    assert fleet.wire.launched() == ["birch"]
    assert fleet.said[1] == "alder: not started: agent is not configured in bellhop: alder"


def test_two_sessions_of_one_agent_are_one_start(fleet: Fleet) -> None:
    twice = (*GONE.sessions, Asked("alder", "0e0e", "claude", 11, STARTED, "rung"))
    save(fleet.directory / NAME, replace(GONE, sessions=twice))
    assert run(fleet) == 0
    assert fleet.wire.launched() == ["alder", "birch"]
    assert fleet.said[0] == HEAD and fleet.said[-1] == ALL_BACK


def test_a_shutdown_that_found_nothing_starts_nothing_and_says_so(fleet: Fleet) -> None:
    save(fleet.directory / NAME, replace(GONE, sessions=()))
    assert run(fleet) == 0
    assert fleet.wire.calls == []
    assert fleet.said[-1] == (
        "Start after shutdown abcdef01: nothing was started. The shutdown recorded no session."
    )
    assert (fleet.directory / DONE).exists()


def test_without_a_readable_record_nothing_is_started(fleet: Fleet) -> None:
    (fleet.directory / NAME).write_text("{")
    (fleet.directory / NAME).chmod(0o600)
    with pytest.raises(ValueError, match=r"left as it is\. Without it this command starts nothing"):
        run(fleet)
    (fleet.directory / NAME).unlink()
    with pytest.raises(ValueError, match=r"no shutdown is on record in .*cycle\.json\.$"):
        run(fleet)
    (fleet.directory / DONE).write_text("{}")
    with pytest.raises(ValueError, match=r"cycle\.json\. The last start completed\.$"):
        run(fleet)
    assert fleet.wire.calls == [] and fleet.said == []


def test_a_wait_shorter_than_a_poll_ends_on_time(fleet: Fleet) -> None:
    fleet.wire.starting = {"alder": "stuck", "birch": "stuck"}
    fleet.console = replace(fleet.console, wait=7)
    assert run(fleet) == 3
    assert fleet.at == 1007


def test_the_fleet_look_gives_a_reason_for_an_agent_the_clock_may_not_message(
    fleet: Fleet,
) -> None:
    fleet.recipients = frozenset({"birch"})
    views = fleet.services().views(["alder", "birch"])
    assert views["alder"] == "alder is not in clock_recipients"
    assert not isinstance(views["birch"], str)


def test_stalled_requests_get_only_the_time_that_is_left_and_then_no_more_are_made(
    fleet: Fleet,
) -> None:
    fleet.wire.starting = {"alder": "stalls", "birch": "stalls"}
    fleet.console = replace(fleet.console, wait=12)
    assert run(fleet) == 3
    assert fleet.wire.launched() == ["alder"]
    assert fleet.at == 1012
    assert [call[1] for call in fleet.wire.calls] == [
        "agents",
        "sessions",
        "launch",
        "agents",
        "sessions",
    ]
    assert fleet.said[1:4] == [
        "alder: starting",
        (
            "alder: no clear reply to the start request (bellhop launch timed out; outcome unknown); "
            "waiting for it"
        ),
        "birch: not started: the wait of 12 seconds is over",
    ]
    assert load(fleet.directory / NAME) == GONE


def test_an_asking_budget_bounds_the_requests_and_nothing_is_waited_for(fleet: Fleet) -> None:
    fleet.wire.starting = {"alder": "stalls"}
    fleet.console = replace(fleet.console, wait=0, ask_within=12)
    assert run(fleet) == 3
    assert fleet.wire.launched() == ["alder"]
    assert "birch: not started: the wait of 12 seconds is over" in fleet.said
    assert fleet.at == 1012 and not any(line.startswith("Waiting") for line in fleet.said)


def test_an_agent_is_not_started_once_starts_are_held(fleet: Fleet) -> None:
    held: list[str | None] = [None, "starts are held"]
    status, _ = start(fleet.services(), fleet.directory, fleet.console, RUN, lambda: held.pop(0))
    assert status == 3 and fleet.wire.launched() == ["alder"]
    assert "birch: not started: starts are held" in fleet.said
