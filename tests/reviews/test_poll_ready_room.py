from pathlib import Path

import pytest

from reviews.test_poll_ready import absent, ledger
from reviews.test_poll_ready_pace import enable_pace, write_pace_config, write_pace_state
from reviews.test_poll_send import lines
from reviews.test_poll_stalled import Clock
from slimemold.commands import poll_rounds
from slimemold.providers import pace
from slimemold.reviews import poll_ready, poll_stalled
from slimemold.reviews.poll_ready import Ledger, RoomGate, RoomPolicy, Task, View
from slimemold.sessions import terminal
from slimemold.spores.spore_levels import Room

UID = "a" * 64
MARK = f"{UID}.lead"
START = 1_000_000
OPEN, FULL, HIGH_ONLY = Room(None, None), Room("no room", "full"), Room("no room", None)
PACE = """\
zone = "UTC"
day_start = "00:00"
max_age_minutes = 60

[subscriptions.openai]
provider = "codex"
account = "blue"
weekly = "week"

[subscriptions.anthropic]
provider = "claude"
account = "green"
weekly = "week"
"""


def view(
    room: Room | None, *, priority: str | None = "normal", listed: bool = True, error: str = ""
) -> View:
    return View(
        {UID: Task("P-1", "lead", priority=priority)} if listed else {},
        frozenset({"lead"}),
        poll_stalled.Activity({"lead": poll_stalled.Session(terminal.NOT_RUNNING)}, frozenset()),
        START + 600,
        2,
        RoomGate(RoomPolicy("priority", frozenset({"high"})), room, error or None),
    )


def start(*, told: str | None = None) -> Ledger:
    marks = {MARK: poll_stalled.Mark(START, told)} if told else {}
    return Ledger(poll_stalled.Ledger({"lead": START}, marks))


def polls(ledger: Ledger, *views: View) -> tuple[Ledger, list[int]]:
    counts = []
    for seen in views:
        ledger, ready = poll_ready.advance(ledger, seen)
        ledger = poll_ready.settled(ledger, (), ready, seen.now)
        counts.append(len(ready))
    return ledger, counts


def test_no_room_holds_the_wake_and_keeps_the_absence_time() -> None:
    current, counts = polls(start(), view(FULL))
    assert counts == [0]
    assert current.absent == {"lead": START}
    assert poll_ready.held_tasks(start(), view(FULL)) == (
        poll_ready.Held("lead", "P-1", "no room"),
    )


def test_one_wake_each_time_room_comes_back() -> None:
    room, none = view(OPEN), view(FULL)
    _, counts = polls(start(), none, room, room, none, none, room, room)
    assert counts == [0, 1, 0, 0, 0, 1, 0]


def test_task_that_left_the_list_is_not_announced_when_room_returns() -> None:
    gone = view(OPEN, listed=False)
    _, counts = polls(start(), view(OPEN), view(FULL), gone)
    assert counts == [1, 0, 0]


@pytest.mark.parametrize(
    ("priority", "count"), [("high", 1), ("normal", 0), (None, 0)], ids=["high", "normal", "none"]
)
def test_room_for_high_priority_only(priority: str | None, count: int) -> None:
    assert polls(start(), view(HIGH_ONLY, priority=priority))[1] == [count]


def test_unreadable_room_holds_without_forgetting_an_earlier_wake() -> None:
    told = start(told=poll_stalled.TOLD)
    broken = view(None, error="broken")
    assert polls(told, broken, view(OPEN))[1] == [0, 0]
    assert poll_ready.pace_errors(start(), broken) == {"lead": "broken"}


def test_exhausted_notice_stays_stopped_when_room_returns() -> None:
    told = start(told=poll_stalled.EXHAUSTED)
    assert polls(told, view(FULL), view(OPEN))[1] == [0, 0]


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Clock:
    world = Clock(tmp_path, monkeypatch)
    world.switch.unlink()
    world.switch = world.config.with_name(poll_ready.CONFIG)
    world.switch.write_text(
        world.work.read_text().split("in_progress_states")[0] + "absent_minutes = 2\n"
    )
    world.work.unlink()
    world.ledger_path = world.state / poll_ready.NAME
    write_pace_config(world, PACE)
    enable_pace(world, '[pace]\ndispatch_high = ["high"]\n')
    spores = world.sync.parent / "agents/spores"
    spores.mkdir()
    (spores / "profiles.toml").write_text(
        '[oak]\nharness="codex"\nmodel="b"\neffort="low"\n'
        '[spruce]\nharness="claude"\nmodel="c"\neffort="low"\n'
        '[fir]\nharness="pi"\nmodel="local/d"\neffort="low"\n'
    )
    (spores / "levels.toml").write_text(
        '[small]\nlocal="fir"\n[mid]\nopenai="oak"\nanthropic="spruce"\n'
    )
    return world


def pin(clock: Clock, openai: str, anthropic: str) -> None:
    until = clock.now + 7200
    write_pace_state(
        clock,
        pins={"openai": pace.Pin(openai, until), "anthropic": pace.Pin(anthropic, until)},
    )


def test_preview_shows_the_held_task_with_the_reason_of_dispatch(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.tasks(clock.item(1, priority="normal"), clock.item(2, priority="high"))
    pin(clock, "stop", "slow")
    absent(clock)
    capsys.readouterr()
    assert clock.preview() == 0
    held, shown = [row for row in lines(capsys) if row.get("kind") == poll_ready.KIND]
    assert (held["status"], held["target"], held["task"]) == ("held", "lead", "P-1")
    assert "all available subscriptions are at slow or stop" in str(held["reason"])
    assert "Try again at 20" in str(held["reason"])
    assert str(shown["text"]).splitlines()[1:] == ["- P-2"]


def test_applied_polls_wake_again_when_any_subscription_has_room(clock: Clock) -> None:
    clock.tasks(clock.item(1, priority="normal"))
    pin(clock, "stop", "stop")
    absent(clock)
    sent = []
    for other in ("stop", "ok", "ok", "stop", "ok"):
        pin(clock, "stop", other)
        assert clock.run() == 0
        sent.append(len(clock.dms))
    assert sent == [0, 1, 1, 1, 2]
    assert [mark.reason for mark in ledger(clock).marks.values()] == [poll_stalled.TOLD]


def test_missing_readings_allow_the_wake(clock: Clock) -> None:
    clock.tasks(clock.item(1, priority="normal"))
    absent(clock)
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_missing_levels_file_is_reported_and_holds(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.tasks(clock.item(1, priority="normal"))
    absent(clock)
    (clock.sync.parent / "agents/spores/levels.toml").unlink()
    capsys.readouterr()
    assert clock.run() == 1
    assert clock.dms == []
    assert any("levels.toml" in str(row.get("error")) for row in lines(capsys))


def test_room_lost_just_before_the_send_holds_the_wake(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.tasks(clock.item(1, priority="normal"))
    absent(clock)
    recheck = poll_rounds.pace_recheck_sample

    def room_goes(
        round_: poll_rounds.OwnerRound, sample: poll_rounds.OwnerSample, agent: str
    ) -> poll_rounds.OwnerSample | None:
        pin(clock, "stop", "stop")
        return recheck(round_, sample, agent)

    with monkeypatch.context() as patch:
        patch.setattr(poll_rounds, "pace_recheck_sample", room_goes)
        assert clock.run() == 0
    assert (clock.dms, ledger(clock).marks) == ([], {})
    pin(clock, "ok", "stop")
    assert clock.run() == 0
    assert len(clock.dms) == 1
