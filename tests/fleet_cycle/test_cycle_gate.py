from pathlib import Path

import pytest

from sessions.test_terminal import ALDER_LIVE, BEGAN, BIRCH_LIVE, STARTED, Bound, store
from slimemold.config.service_policy import StartDecision
from slimemold.fleet_cycle.cycle_gate import (
    calling_agent,
    refusal,
    restart_grant_refusal,
    restart_refusal,
)
from slimemold.runtime.self_exit import Process

TABLE = {
    1: Process(0, BEGAN, "init"),
    90: Process(1, BEGAN, "sh"),
    100: Process(90, BEGAN, "agent"),
    150: Process(100, BEGAN, "script"),
    160: Process(150, BEGAN, "python"),
    300: Process(1, BEGAN, "zsh"),
    310: Process(300, BEGAN, "python"),
}
PAUSED = StartDecision("paused", "pause marker present")
ALLOWED = StartDecision("allowed", "pause marker absent")
UNKNOWN = StartDecision("unavailable", "cannot trust pause marker directory: it is writable")


def test_a_command_below_any_bound_session_is_an_agents_whatever_wraps_it(tmp_path: Path) -> None:
    db = store(tmp_path / "bellhop.sqlite", ALDER_LIVE, BIRCH_LIVE)
    assert calling_agent(db, 160, TABLE) == "alder"
    assert calling_agent(db, 100, TABLE) == "alder"
    assert calling_agent(db, 310, TABLE) is None


def test_calling_agent_picks_the_nearest_bound_ancestor_not_alphabetical(tmp_path: Path) -> None:
    db = store(tmp_path / "bellhop.sqlite", ALDER_LIVE, BIRCH_LIVE)
    # 100 is alder (further away, alphabetically first); 200 is birch (nearer)
    table = {
        **TABLE,
        200: Process(100, BEGAN, "agent"),
        210: Process(200, BEGAN, "python"),
    }
    assert calling_agent(db, 210, table) == "birch"
    twin_a: Bound = ("alder", "claude", "s1", "live", None, 100, None, STARTED)
    twin_b: Bound = ("cedar", "claude", "s2", "live", None, 100, None, STARTED)
    shared = store(tmp_path / "shared.sqlite", twin_a, twin_b)
    with pytest.raises(ValueError, match="two live bindings share a recorded process"):
        calling_agent(shared, 160, TABLE)
    assert calling_agent(shared, 310, TABLE) is None
    with_near = store(tmp_path / "near.sqlite", twin_a, twin_b, BIRCH_LIVE)
    assert calling_agent(with_near, 210, table) == "birch"


def test_a_caller_that_cannot_be_placed_is_not_taken_for_a_person(tmp_path: Path) -> None:
    db = store(tmp_path / "bellhop.sqlite", ALDER_LIVE)
    with pytest.raises(ValueError, match="incomplete caller ancestry"):
        calling_agent(db, 999, TABLE)
    with pytest.raises(ValueError, match="incomplete caller ancestry"):
        calling_agent(db, 160, {160: Process(150, BEGAN, "python")})
    unplaced: Bound = ("cedar", "pi", "s3", "live", None, None, None, STARTED)
    other = store(tmp_path / "other.sqlite", ALDER_LIVE, unplaced)
    with pytest.raises(ValueError, match="a live binding has no recorded process"):
        calling_agent(other, 310, TABLE)
    with pytest.raises(ValueError, match=r"database missing\.sqlite is missing"):
        calling_agent(tmp_path / "missing.sqlite", 310, TABLE)


def test_the_shutdown_needs_a_person_at_the_keyboard_and_the_pause_set() -> None:
    assert refusal(True, None, PAUSED, paused=True) is None
    assert refusal(False, None, PAUSED, paused=True) == (
        "standard input is not a terminal; run it yourself from one"
    )
    assert refusal(True, "alder", PAUSED, paused=True) == (
        "it was started from inside an agent's session (alder); run it yourself"
    )
    assert refusal(True, None, ALLOWED, paused=True) == (
        "starts are not paused (pause marker absent); set the pause first"
    )
    assert refusal(True, None, UNKNOWN, paused=True) == (
        "the pause could not be checked (cannot trust pause marker directory: it is writable); "
        "repair that first"
    )


def test_a_command_that_needs_the_pause_lifted_says_so() -> None:
    assert refusal(True, None, ALLOWED, paused=False) is None
    assert refusal(True, None, PAUSED, paused=False) == (
        "starts are still paused (pause marker present); lift the pause first"
    )
    assert refusal(True, None, UNKNOWN, paused=False) is not None


def test_restart_refusal_keeps_the_terminal_rule_without_a_grant() -> None:
    assert restart_refusal(True, None, ALLOWED, callers=frozenset(), target="alder") is None
    assert restart_refusal(False, None, ALLOWED, callers=frozenset(), target="alder") == (
        "standard input is not a terminal; run it yourself from one"
    )
    expected = (
        "agent cedar is not listed under callers in /etc/slimemold/restart.toml; "
        "run it yourself from a terminal"
    )
    assert restart_refusal(False, "cedar", ALLOWED, callers=frozenset(), target="alder") == expected
    assert restart_refusal(True, "cedar", ALLOWED, callers=frozenset(), target="alder") == expected


def test_restart_refusal_allows_only_a_listed_agent_for_one_other_agent() -> None:
    grant = frozenset({"cedar"})
    assert restart_refusal(False, "cedar", ALLOWED, callers=grant, target="alder") is None
    assert restart_refusal(True, None, ALLOWED, callers=grant, target="alder") is None
    assert restart_refusal(False, "alder", ALLOWED, callers=grant, target="birch") == (
        "agent alder is not listed under callers in /etc/slimemold/restart.toml; "
        "run it yourself from a terminal"
    )
    assert restart_refusal(False, "cedar-go-1", ALLOWED, callers=grant, target="alder") == (
        "agent cedar-go-1 is not listed under callers in /etc/slimemold/restart.toml; "
        "run it yourself from a terminal"
    )
    spore = "spore-0123456789abcdef0123456789abcdef"
    assert restart_refusal(False, spore, ALLOWED, callers=grant, target="alder") == (
        f"agent {spore} is not listed under callers in /etc/slimemold/restart.toml; "
        "run it yourself from a terminal"
    )
    assert restart_refusal(False, "cedar", ALLOWED, callers=grant, target=None) == (
        "agent cedar may restart one other agent, not --all"
    )
    assert restart_refusal(False, "cedar", ALLOWED, callers=grant, target="cedar") == (
        "agent cedar may not restart itself; name another agent"
    )
    assert restart_refusal(False, "cedar", PAUSED, callers=grant, target="alder") == (
        "starts are still paused (pause marker present); lift the pause first"
    )
    assert restart_refusal(False, "cedar", UNKNOWN, callers=grant, target="alder") == (
        "the pause could not be checked (cannot trust pause marker directory: it is writable); "
        "repair that first"
    )


def test_restart_grant_refusal_explains_the_broken_file() -> None:
    assert restart_grant_refusal("unknown restart policy keys: extra") == (
        "the restart grant could not be read (unknown restart policy keys: extra); "
        "repair /etc/slimemold/restart.toml first"
    )
