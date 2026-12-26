import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.diagnostics.health import INTERVAL
from slimemold.runtime.events import stamp
from slimemold.scheduler.journal import MAX_TICK
from slimemold.scheduler.nudge import restart_near
from slimemold.scheduler.schedule import WINDOW, Cron, Job, recovery_deadline, slot_end
from slimemold.scheduler.tick import EXIT_WAIT

CONFIG = (
    'agents_dir = "a"\nprompt_dir = "p"\nwrapper_dir = "w"\nbellhop_config = "b.toml"\n'
    'default_cwd = "c"\nschedule_file = "schedule.jsonl"\n[homes]\n'
)


def test_a_tick_waiting_for_exits_ends_before_the_next_tick_and_inside_its_deadline() -> None:
    assert EXIT_WAIT < INTERVAL < MAX_TICK


def test_a_restart_that_outlasts_the_wait_has_later_ticks_to_recover_in() -> None:
    assert recovery_deadline(0) - slot_end(0) >= 2 * INTERVAL


def test_no_minute_falls_between_the_windows_of_two_ticks() -> None:
    assert 2 * WINDOW * 60 >= INTERVAL


def test_the_nudge_keeps_clear_of_the_whole_restart_recovery() -> None:
    job = Job("steward", "restart", Cron.parse("0 4 * * *"))
    due_minute = int(datetime(2026, 1, 1, 4, tzinfo=UTC).timestamp() // 60)
    deadline = recovery_deadline(due_minute)

    def localtime(at: float) -> datetime:
        return datetime.fromtimestamp(at, UTC)

    assert restart_near([job], (job.agent,), deadline - 1, localtime)
    assert not restart_near([job], (job.agent,), deadline, localtime)


def test_an_event_is_stamped_with_a_whole_unix_second() -> None:
    stamped = stamp({"event": "sample"}, 1_800_000_000.9)
    assert stamped == {"event": "sample", "at": 1_800_000_000}
    assert type(stamped["at"]) is int


@pytest.mark.parametrize("command", ["tick", "nudge"])
@pytest.mark.parametrize("stream", ["out", "err"])
def test_at_is_an_integer_on_both_streams(
    command: str, stream: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.toml"
    if stream == "out":
        config.write_text(CONFIG)
        (tmp_path / "schedule.jsonl").write_text("")
    code = main([command, "--config", str(config), "--state-dir", str(tmp_path / "state")])
    assert code == (0 if stream == "out" else 1)
    printed = getattr(capsys.readouterr(), stream).splitlines()
    assert printed and all(type(json.loads(line)["at"]) is int for line in printed)
