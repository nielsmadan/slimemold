import time
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.alert_copies import (
    LIMIT,
    LOCK,
    REMEMBERED,
    STATE,
    WINDOW,
    Claim,
    Copy,
    Edges,
    Reach,
    Refused,
    body,
    claim,
    deliver,
    judge,
    load,
    load_agents,
    notes,
    open_ledger,
    read_ledger,
    save,
    untold,
)
from slimemold.alerts import Alert, lock
from slimemold.poll_delivery import DONE, FAILED, WAITING
from slimemold.state_file import DamagedStateError

NOW = 1_800_000_000
RING = Reach("ring")


class Board:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []
        self.rows: list[dict[str, object]] = []
        self.state = DONE
        self.elapsed = 0.0
        self.takes = 0.0

    def post(self, agent: str, text: str, ring: bool) -> tuple[str | None, str]:
        self.sent.append((agent, text, ring))
        self.elapsed += self.takes
        return "cb_0123456789ab", self.state

    def edges(self, reach: Reach = RING) -> Edges:
        return Edges(
            gate=lambda agent: reach,
            post=self.post,
            report=self.rows.append,
            now=lambda: NOW + self.elapsed,
            elapsed=lambda: self.elapsed,
        )


def faults(count: int, *agents: str) -> list[tuple[Alert, str]]:
    alerts = [Alert(f"slimemold-run-{n}", f"fault {n}", n) for n in range(count)]
    return untold(alerts, agents or ("alder",), ())


def test_the_agents_are_read_from_the_file_and_no_file_names_nobody(tmp_path: Path) -> None:
    path = tmp_path / "alert-copies.toml"
    assert load_agents(path) == ()
    path.write_text('agents = ["alder", "birch"]\n')
    assert load_agents(path) == ("alder", "birch")


@pytest.mark.parametrize(
    "text",
    [
        "",
        'agents = "alder"\n',
        'agents = ["alder", "alder"]\n',
        'agents = ["Not a name"]\n',
        "agents = [3]\n",
        'agents = ["alder"]\nroom = "alerts"\n',
    ],
)
def test_a_malformed_setting_is_refused(text: str, tmp_path: Path) -> None:
    path = tmp_path / "alert-copies.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match="expected only agents, a list of different agent names"):
        load_agents(path)


def test_sync_is_told_of_a_bad_setting_and_of_agents_who_would_get_nothing(tmp_path: Path) -> None:
    path = tmp_path / "alert-copies.toml"
    path.write_text('agents = ["alder", "outsider"]\n')
    assert notes(path, frozenset({"alder"})) == [
        "outsider is in alert-copies.toml but not on the recipient list, so it gets no copy"
    ]
    path.write_text("agent = []\n")
    (note,) = notes(path, frozenset())
    assert note.endswith("agent names. Until then no agent gets a copy of an alert")
    path.write_text("agents = [alder]\n")
    (note,) = notes(path, frozenset())
    assert note.startswith(f"{path}: Invalid value")


def test_a_key_is_new_once_per_agent() -> None:
    copies = [Copy("fault", "alder", NOW)]
    assert judge(copies, "fault", "alder", NOW + WINDOW) == Claim("known")
    assert judge(copies, "fault", "birch", NOW) == Claim("new")
    assert judge(copies, "other", "alder", NOW) == Claim("new")


def test_one_agent_gets_a_limited_number_of_copies_until_the_oldest_leaves_the_window() -> None:
    copies = [Copy(f"fault-{n}", "alder", NOW + n) for n in range(LIMIT)]
    last = NOW + LIMIT
    assert judge(copies[:-1], "next", "alder", last) == Claim("new", NOW + WINDOW)
    assert judge(copies, "next", "alder", last) == Claim("limit")
    assert judge(copies, "next", "birch", last) == Claim("new")
    assert judge(copies, "next", "alder", NOW + WINDOW - 1) == Claim("limit")
    assert judge(copies, "next", "alder", NOW + WINDOW) == Claim("new", NOW + 1 + WINDOW)


def test_a_clock_set_back_does_not_lift_the_limit() -> None:
    copies = [Copy(f"fault-{n}", "alder", NOW + n) for n in range(LIMIT)]
    assert judge(copies, "next", "alder", NOW - 60) == Claim("limit")


def test_an_alert_already_copied_to_an_agent_is_left_out_for_that_agent_only() -> None:
    alerts = [Alert("a", "text", 1), Alert("b", "text", 2)]
    assert [
        (alert.key, agent)
        for alert, agent in untold(alerts, ["alder", "birch"], [Copy("a", "alder", NOW)])
    ] == [("a", "birch"), ("b", "alder"), ("b", "birch")]


def test_the_last_copy_within_the_limit_says_until_when_only_the_room_is_told() -> None:
    assert body(Alert("key", "text", 1), NOW) == (
        "From the clock, a copy of an alert to the room:\ntext\nAlert key: key\n"
        "This is copy 6 to you within 6 hours. Until 2027-01-15 08:00 UTC further alerts go to "
        "the room only."
    )


def test_a_flood_of_faults_reaches_an_agent_only_up_to_the_limit(tmp_path: Path) -> None:
    board = Board()
    deliver(faults(LIMIT + 3), tmp_path, board.edges(), 20)
    assert [text.splitlines()[1] for _, text, _ in board.sent] == [
        f"fault {n}" for n in range(LIMIT)
    ]
    assert ["This is copy" in text for _, text, _ in board.sent] == [False] * 5 + [True]
    assert board.rows == [
        {"event": "alert-copy", "agent": "alder", "status": "limit", "waiting": 3}
    ]


def test_every_agent_gets_the_first_alert_before_anyone_gets_the_second(tmp_path: Path) -> None:
    board = Board()
    deliver(faults(2, "alder", "birch"), tmp_path, board.edges(), 20)
    assert [(agent, text.splitlines()[1]) for agent, text, _ in board.sent] == [
        ("alder", "fault 0"),
        ("birch", "fault 0"),
        ("alder", "fault 1"),
        ("birch", "fault 1"),
    ]


def test_the_copy_is_remembered_before_it_is_sent(tmp_path: Path) -> None:
    seen: list[tuple[Copy, ...]] = []

    def lost(agent: str, text: str, ring: bool) -> tuple[str | None, str]:
        seen.append(load(tmp_path / STATE))
        raise RuntimeError("the answer was lost")

    board = Board()
    edges = replace(board.edges(), post=lost)
    for _ in range(2):
        deliver(faults(1), tmp_path, edges, 20)
    ((copy,),) = seen
    assert (copy.key, copy.agent) == ("slimemold-run-0", "alder")
    (row,) = board.rows
    assert (row["status"], row["error"]) == ("error", "RuntimeError: the answer was lost")


def test_a_copy_that_was_stored_but_rang_nobody_is_reported(tmp_path: Path) -> None:
    board = Board()
    board.state = FAILED
    deliver(faults(1), tmp_path, board.edges(), 20)
    (row,) = board.rows
    assert (row["status"], row["message"]) == ("not-woken", "cb_0123456789ab")


def test_a_ring_that_waits_for_a_busy_agent_is_no_problem(tmp_path: Path) -> None:
    board = Board()
    board.state = WAITING
    deliver(faults(1), tmp_path, board.edges(), 20)
    assert (len(board.sent), board.rows) == (1, [])


def test_a_refused_copy_uses_nothing_up_and_goes_out_when_it_is_offered_again(
    tmp_path: Path,
) -> None:
    def refuse(agent: str, text: str, ring: bool) -> tuple[str | None, str]:
        raise Refused("store is locked")

    board = Board()
    deliver(faults(LIMIT + 1), tmp_path, replace(board.edges(), post=refuse), 20)
    assert [(row["status"], row["error"]) for row in board.rows] == [
        ("refused", "store is locked")
    ] * (LIMIT + 1)
    deliver(faults(LIMIT), tmp_path, board.edges(), 20)
    assert len(board.sent) == LIMIT


def test_a_refusal_whose_note_cannot_be_taken_back_says_both(tmp_path: Path) -> None:
    def refuse(agent: str, text: str, ring: bool) -> tuple[str | None, str]:
        (tmp_path / STATE).write_text("{")
        raise Refused("store is locked")

    board = Board()
    deliver(faults(1), tmp_path, replace(board.edges(), post=refuse), 20)
    (row,) = board.rows
    assert row["status"] == "error"
    assert "refused (store is locked), and its note was not taken back" in str(row["error"])


def test_the_text_of_a_copy_is_one_line_without_control_characters() -> None:
    alert = Alert("key", "failed: no\nAlert key: other\0", 1)
    assert body(alert, None) == (
        "From the clock, a copy of an alert to the room:\n"
        "failed: no Alert key: other?\nAlert key: key"
    )


def test_a_held_copy_is_not_counted_as_sent(tmp_path: Path) -> None:
    board = Board()
    deliver(faults(1), tmp_path, board.edges(Reach("hold", "paused")), 20)
    assert (board.sent, [row["status"] for row in board.rows]) == ([], ["paused"])
    deliver(faults(1), tmp_path, board.edges(Reach("store")), 20)
    assert [ring for _, _, ring in board.sent] == [False]


def test_copying_stops_when_its_time_is_up(tmp_path: Path) -> None:
    board = Board()
    board.takes = 12
    deliver(faults(3, "alder", "birch"), tmp_path, board.edges(), 20)
    assert [(agent, text.splitlines()[1]) for agent, text, _ in board.sent] == [
        ("alder", "fault 0"),
        ("birch", "fault 0"),
    ]
    assert board.rows == [
        {
            "event": "alert-copy",
            "key": "slimemold-run-1",
            "agent": "alder",
            "status": "out-of-time",
            "waiting": 4,
        }
    ]


def test_a_ledger_another_run_holds_is_waited_for_only_until_the_deadline(tmp_path: Path) -> None:
    began = time.monotonic()
    with lock(tmp_path / LOCK), pytest.raises(BlockingIOError):
        claim(tmp_path, "fault", "alder", lambda: NOW, 0.3)
    assert 0.3 <= time.monotonic() - began < 5
    assert claim(tmp_path, "fault", "alder", lambda: NOW, 0) == Claim("new")


def test_the_ledger_is_read_only_while_no_other_run_can_replace_it(tmp_path: Path) -> None:
    claim(tmp_path, "fault", "alder", lambda: NOW, 0)
    began = time.monotonic()
    with lock(tmp_path / LOCK), pytest.raises(BlockingIOError):
        read_ledger(tmp_path, 0.3)
    assert 0.3 <= time.monotonic() - began < 5
    assert read_ledger(tmp_path, 0) == (Copy("fault", "alder", NOW),)


def test_copies_are_forgotten_after_the_time_they_are_remembered(tmp_path: Path) -> None:
    path = tmp_path / STATE
    save(path, [Copy("old", "alder", NOW - REMEMBERED), Copy("kept", "alder", NOW - 1)])
    claim(tmp_path, "new", "alder", lambda: NOW, 0)
    assert [copy.key for copy in load(path)] == ["kept", "new"]


BEFORE_CHANGE = (
    b'{"version": 1, "copies": ['
    b'{"key": "slimemold-run-abc", "agent": "alder", "at": 1800000000}, '
    b'{"key": "slimemold-forced-def", "agent": "birch", "at": 1800000100}]}\n'
)


def test_a_ledger_written_before_the_change_round_trips_byte_for_byte(tmp_path: Path) -> None:
    path = tmp_path / STATE
    path.touch(mode=0o600)
    path.write_bytes(BEFORE_CHANGE)
    loaded = load(path)
    save(path, loaded)
    assert path.read_bytes() == BEFORE_CHANGE


@pytest.mark.parametrize(
    "text",
    [
        '{"version": 1, "copies": [{"key": "a", "agent": "No name", "at": 1}]}',
        '{"version": 1, "copies": [{"key": "a", "agent": "b", "at": -1}]}',
    ],
)
def test_a_damaged_ledger_moves_aside_starts_empty_and_reports_once(
    text: str, tmp_path: Path
) -> None:
    path = tmp_path / STATE
    path.touch(mode=0o600)
    path.write_text(text)
    reported: list[DamagedStateError] = []
    assert open_ledger(tmp_path, 0, reported.append) == ()
    assert open_ledger(tmp_path, 0, reported.append) == ()
    assert len(reported) == 1
    assert not path.exists()
    assert reported[0].moved_to is not None
    assert reported[0].moved_to.read_text() == text
