from collections import Counter
from datetime import datetime, time

import pytest

from slimemold.providers.pace_placement import Move, move, parse_move
from slimemold.providers.placement import Seat

PROVIDERS = ("north", "east", "west")


def seats(own: str, *names: str, row: str = "light") -> list[Seat]:
    return [Seat(name, own, row, PROVIDERS) for name in names]


def test_the_window_includes_its_start_and_excludes_its_cutoff() -> None:
    rule = parse_move({})
    assert rule.night(datetime(2026, 8, 12, 3, 49, 59)) is None
    assert rule.night(datetime(2026, 8, 12, 3, 50)) == "2026-08-12"
    assert rule.night(datetime(2026, 8, 12, 4, 59, 59)) == "2026-08-12"
    assert rule.night(datetime(2026, 8, 12, 5)) is None


def test_a_window_across_midnight_is_one_night() -> None:
    rule = parse_move({"at": "23:50", "latest": "01:00"})
    assert rule.night(datetime(2026, 8, 12, 23, 50)) == "2026-08-12"
    assert rule.night(datetime(2026, 8, 13, 0, 30)) == "2026-08-12"
    assert rule.night(datetime(2026, 8, 13, 1)) is None


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"when": "04:00"},
        {"at": "3:50"},
        {"latest": "03:50"},
        {"leave": float("nan")},
        {"leave": True},
        {"back": 0},
        {"back": 2, "leave": 2},
        {"out_at": 0},
        {"out_at": -1},
        {"out_at": 100.1},
        {"out_at": float("nan")},
        {"out_at": True},
        {"out_at": "99"},
        {"stay": "alder"},
        {"stay": ["bad name"]},
    ],
)
def test_a_bad_rule_is_refused(data: object) -> None:
    with pytest.raises(ValueError):
        parse_move(data)


def test_leaving_and_returning_have_different_thresholds() -> None:
    agents = seats("north", "birch")
    places: dict[str, str] = {}
    for home, expected in (
        (0.01, {}),
        (0, {"birch": "east"}),
        (0.01, {"birch": "east"}),
        (-0.01, {"birch": "east"}),
        (4.99, {"birch": "east"}),
        (5, {}),
        (0.01, {}),
    ):
        places = move(agents, {"north": home, "east": 10, "west": 0}, places)
        assert places == expected


def test_custom_thresholds_and_stay_and_a_missing_row() -> None:
    agents = [*seats("north", "ash", "birch"), Seat("cedar", "north", None, ("north",))]
    limits = parse_move({"leave": -2, "back": 8, "stay": ["ash"], "out_at": 98.5})
    assert limits == Move(time(3, 50), time(5), -2, 8, frozenset({"ash"}), 98.5)
    places = move(agents, {"north": -2, "east": 1}, {}, limits)
    assert places == {"birch": "east"}
    assert move(agents, {"north": 7, "east": 1}, places, limits) == places
    assert move(agents, {"north": 8, "east": 1}, places, limits) == {}


def test_shares_follow_room_across_rows_including_those_already_away() -> None:
    agents = [*seats("north", "a", "b", "c"), *seats("north", "d", "e", "f", row="strong")]
    previous = {"a": "west", "b": "west"}
    room = {"north": -1, "east": 20, "west": 10}
    places = move(agents, room, previous)
    assert Counter(places.values()) == {"east": 4, "west": 2}
    assert {name: places[name] for name in previous} == previous
    assert move(agents[::-1], room, previous) == places
    assert move(agents, room, places) == places


def test_shifting_proportions_do_not_send_agents_back_and_forth() -> None:
    agents = seats("north", "a", "b", "c")
    first = move(agents, {"north": 0, "east": 20, "west": 10}, {})
    assert Counter(first.values()) == {"east": 2, "west": 1}
    second = move(agents, {"north": 1, "east": 1, "west": 40}, first)
    assert second == first
    third = move(agents, {"north": -1, "east": 0, "west": 40}, second)
    assert third == dict.fromkeys("abc", "west")
    assert move(agents, {"north": 1, "east": 40, "west": 1}, third) == third


@pytest.mark.parametrize("unknown", [{}, {"west": None}])
def test_an_unknown_home_or_current_place_freezes_the_agent(unknown: dict[str, None]) -> None:
    agents = [*seats("west", "ash", "birch"), *seats("north", "cedar", "dusk")]
    room = {"north": 0, "east": 10, **unknown}
    previous = {"ash": "east", "cedar": "west"}
    assert move(agents, room, previous) == {**previous, "dusk": "east"}


def test_nobody_moves_when_every_provider_is_out_of_room() -> None:
    previous = {"ash": "west"}
    room = {"north": 0, "east": -1, "west": 0}
    assert move(seats("north", "ash", "birch"), room, previous) == previous


def test_an_agent_reassigned_while_away_uses_a_provider_with_room() -> None:
    agents = seats("north", "ash")
    assert move(agents, {"north": 3, "east": 0, "west": 1}, {"ash": "east"}) == {"ash": "west"}
    assert move(agents, {"north": 3, "east": 0, "west": 0}, {"ash": "east"}) == {"ash": "east"}


@pytest.mark.parametrize("candidate", [0, 1, 2])
def test_a_new_place_must_be_above_leave(candidate: float) -> None:
    room = {"north": 0, "east": candidate, "west": 3}
    assert move(seats("north", "ash"), room, {}, Move(leave=2)) == {"ash": "west"}


@pytest.mark.parametrize("current", [0, 1, 2])
def test_an_away_agent_leaves_a_place_at_or_below_leave(current: float) -> None:
    room = {"north": 0, "east": current, "west": 3}
    assert move(seats("north", "ash"), room, {"ash": "east"}, Move(leave=2)) == {"ash": "west"}


def test_an_away_agent_stays_when_no_place_is_above_leave() -> None:
    room = {"north": 0, "east": 1, "west": 2}
    assert move(seats("north", "ash"), room, {"ash": "east"}, Move(leave=2)) == {"ash": "east"}


@pytest.mark.parametrize("leave", [0, -2])
@pytest.mark.parametrize("unavailable", [0, -1])
def test_nonpositive_leave_still_requires_positive_room(leave: float, unavailable: float) -> None:
    room = {"north": -2, "east": unavailable, "west": 0.1}
    assert move(seats("north", "ash"), room, {}, Move(leave=leave)) == {"ash": "west"}
    assert move(seats("north", "ash"), room, {"ash": "east"}, Move(leave=leave)) == {"ash": "west"}


def test_an_away_agent_stays_above_leave() -> None:
    room = {"north": 0, "east": 2.1, "west": 10}
    assert move(seats("north", "ash"), room, {"ash": "east"}, Move(leave=2)) == {"ash": "east"}


def test_an_agent_away_below_back_cannot_take_a_place_on_its_own_provider() -> None:
    agents = [*seats("north", "ash"), *seats("east", "birch")]
    room = {"north": 0, "east": 4, "west": 1}
    assert move(agents, room, {"ash": "west", "birch": "north"}) == {
        "ash": "west",
        "birch": "west",
    }


def test_stay_returns_even_when_room_is_unknown_but_never_onto_a_provider_that_is_out() -> None:
    agents = seats("north", "ash")
    previous = {"ash": "east"}
    rule = parse_move({"stay": ["ash"]})
    assert move(agents, {}, previous, rule) == {}
    assert move(agents, {"north": 40, "east": 10}, previous, rule, out={"north"}) == previous


def test_agents_stay_at_home_while_it_is_being_used_up() -> None:
    agents = seats("north", "ash")
    assert move(agents, {"north": -1, "east": 20}, {}, use_up={"north"}) == {}


def test_agents_stay_away_from_home_while_their_place_is_being_used_up() -> None:
    agents = seats("north", "ash")
    places = {"ash": "east"}
    assert move(agents, {"north": 20, "east": 1}, places, use_up={"east"}) == places
