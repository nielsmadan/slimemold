import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest

from slimemold.clock_io import DeliveryFailed, Snapshot, launch_cause
from slimemold.journal import DAY, MAX_TICK, Intent, Journal, tick_lock
from slimemold.schedule import Cron, Job, Slot
from slimemold.tick import Dispatch, Wait, tick

OLD = "old-session"
NEW = "new-session"
EMPTY = Snapshot(None, frozenset())
LIVE = Snapshot(OLD, frozenset({OLD}), "manual")


class Fake:
    def __init__(self) -> None:
        self.view = EMPTY
        self.exits = False
        self.launches: list[str] = []
        self.notices: list[tuple[str, str, str]] = []
        self.posts: list[str] = []
        self.failed_start = False
        self.failed_notice = False
        self.unknown_reply = False

    def inspect(self, agent: str) -> Snapshot:
        return self.view

    def present(self, sid: str, timeout: float) -> bool:
        if self.exits:
            self.view = EMPTY
        return sid in self.view.seen

    def post(
        self, slot: Slot, old: str, body: str, recovering: bool, before_write: Callable[[], None]
    ) -> str:
        if not recovering:
            before_write()
            self.posts.append(body)
        if self.unknown_reply:
            raise TimeoutError("outcome unknown")
        return "cb_test"

    def notify(self, old: str, key: str, message: str) -> None:
        self.notices.append((old, key, message))
        if self.failed_notice:
            raise DeliveryFailed("not delivered")

    def launch(self, slot: Slot, intent: Intent) -> None:
        key = launch_cause(slot, intent)
        self.launches.append(key)
        if self.failed_start:
            self.view = Snapshot(None, frozenset(), key, failed_before_ready=True)
            raise RuntimeError("pane closed before ready")
        self.view = Snapshot(NEW, frozenset({NEW}), key)
        if self.unknown_reply:
            raise TimeoutError("lost launch response")


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def read(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class TickCase:
    def __init__(self, base: Path) -> None:
        self.date = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
        self.now = self.date.timestamp()
        self.journal = Journal(base / "state")
        self.path = base / "schedule.jsonl"
        self.backend = Fake()
        self.clock = Clock()
        self.dispatch = Dispatch(
            self.journal, self.backend, Wait(self.clock.read, self.clock.sleep)
        )
        self.output: list[str] = []
        self.schedule("restart")

    def schedule(self, action: str) -> None:
        self.path.write_text(
            json.dumps({"agent": "test", "action": action, "cron": "30 10 * * *"}) + "\n"
        )

    def tick(self, offset: int = 0) -> int:
        return tick(
            self.path, self.dispatch, self.now + offset * 60, apply=True, emit=self.output.append
        )

    @property
    def slot(self) -> Slot:
        return Slot(
            Job("test", "restart", Cron.parse("30 10 * * *")), int(self.now // 60), self.date
        )


@pytest.fixture
def case(tmp_path: Path) -> TickCase:
    return TickCase(tmp_path)


def test_overlapping_ticks_launch_one_fresh_session(case: TickCase) -> None:
    assert case.tick(-5) == 0
    assert case.tick() == 0
    assert case.tick(5) == 0
    assert len(case.backend.launches) == 1
    assert json.loads(case.journal.file("fired", case.slot).read_text())["session_id"] == NEW
    assert case.journal.pending(case.slot) is None


def test_previous_run_skipped_then_retried_in_window(case: TickCase) -> None:
    case.schedule("launch")
    case.backend.view = LIVE
    assert case.tick(-4) == 0
    assert not case.journal.fired(case.slot)
    assert case.backend.launches == []
    case.backend.view = EMPTY
    assert case.tick() == 0
    assert len(case.backend.launches) == 1


def test_ambiguous_launch_reconciles_without_second_start(case: TickCase) -> None:
    case.backend.unknown_reply = True
    assert case.tick(-2) == 1
    assert not case.journal.fired(case.slot)
    case.backend.unknown_reply = False
    assert case.tick() == 0
    assert case.journal.fired(case.slot)
    assert len(case.backend.launches) == 1


def test_failed_before_ready_retries_with_new_attempt(case: TickCase) -> None:
    case.backend.failed_start = True
    assert case.tick() == 1
    assert not case.journal.fired(case.slot)
    case.backend.failed_start = False
    assert case.tick(5) == 0
    assert case.backend.launches == [f"schedule {case.slot.key}:0", f"schedule {case.slot.key}:1"]
    assert case.journal.fired(case.slot)


def test_timeout_never_kills_or_starts_and_later_recovers(case: TickCase) -> None:
    case.backend.view = LIVE
    assert case.tick(-4) == 1
    assert case.clock.now == 120
    assert case.backend.notices == [(OLD, case.slot.key + ":notice:0", "cb_test")]
    assert "memory.md and state/current.md" in case.backend.posts[0]
    assert case.backend.view == LIVE
    assert case.backend.launches == []
    case.backend.view = EMPTY
    assert case.tick() == 0
    assert case.journal.fired(case.slot)
    assert len(case.backend.posts) == 1


def test_exit_during_wait_restarts_in_same_tick(case: TickCase) -> None:
    case.backend.view = LIVE
    case.backend.exits = True
    assert case.tick() == 0
    assert case.backend.notices == [(OLD, case.slot.key + ":notice:0", "cb_test")]
    assert len(case.backend.launches) == 1


def test_confirmed_notice_failure_retries_without_reposting_dm(case: TickCase) -> None:
    case.backend.view = LIVE
    case.backend.failed_notice = True
    assert case.tick() == 1
    case.backend.failed_notice = False
    case.backend.exits = True
    assert case.tick(1) == 0
    assert case.backend.notices == [
        (OLD, case.slot.key + ":notice:0", "cb_test"),
        (OLD, case.slot.key + ":notice:1", "cb_test"),
    ]
    assert len(case.backend.posts) == 1


def test_lost_dm_reply_recovers_existing_notice(case: TickCase) -> None:
    case.backend.view = LIVE
    case.backend.unknown_reply = True
    assert case.tick() == 1
    assert case.journal.pending(case.slot) == Intent("restart", OLD, sending=True)
    case.backend.unknown_reply = False
    case.backend.exits = True
    assert case.tick(2) == 0
    assert len(case.backend.posts) == 1


def test_manual_replacement_is_never_restarted_again(case: TickCase) -> None:
    case.backend.view = LIVE
    assert case.tick() == 1
    case.backend.view = Snapshot(NEW, frozenset({OLD, NEW}), "manual")
    assert case.tick(1) == 0
    assert not case.journal.fired(case.slot)
    case.backend.view = Snapshot(NEW, frozenset({NEW}), "manual")
    assert case.tick(2) == 0
    assert case.backend.launches == []
    assert case.journal.fired(case.slot)


def test_unresolved_session_and_expired_window_do_not_launch(case: TickCase) -> None:
    case.backend.view = Snapshot(None, frozenset(), blocked="starting")
    assert case.tick() == 0
    case.backend.view = EMPTY
    assert case.tick(6) == 0
    assert case.backend.launches == []


def test_bad_row_reported_while_good_row_fires(case: TickCase) -> None:
    case.path.write_text("invalid json\n" + case.path.read_text())
    assert case.tick() == 1
    assert case.journal.fired(case.slot)
    assert [json.loads(e)["event"] for e in case.output] == ["bad-row", "slot", "tick"]


def test_corrupt_pending_record_does_not_restart(case: TickCase) -> None:
    pending = case.journal.file("pending", case.slot)
    pending.parent.mkdir(parents=True)
    pending.write_text('{"bad":1}')
    assert case.tick() == 1
    assert case.backend.launches == []


def test_live_lock_excludes_tick_even_with_old_timestamp(case: TickCase) -> None:
    with tick_lock(case.journal.root):
        assert case.tick() == 0
        stamp = time.time() - MAX_TICK - 10
        os.utime(case.journal.root / "tick.lock", (stamp, stamp))
        assert case.tick() == 1
    assert case.backend.launches == []


def test_dead_lock_holder_recovered(case: TickCase) -> None:
    script = "from slimemold.journal import tick_lock; import os,sys; from pathlib import Path\nwith tick_lock(Path(sys.argv[1])): os._exit(0)"
    subprocess.run([sys.executable, "-c", script, str(case.journal.root)], timeout=5, check=True)
    assert case.tick() == 0
    assert (case.journal.root / "tick.lock").read_text().strip() == str(os.getpid())
    assert case.journal.fired(case.slot)


def test_watchdog_only_terminates_the_tick_holding_its_own_lock(case: TickCase) -> None:
    script = """
import signal, sys
from pathlib import Path
from slimemold.journal import MAX_TICK, tick_lock
from slimemold.tick import watchdog, TickExpired
try:
    with watchdog(), tick_lock(Path(sys.argv[1])):
        remaining=signal.alarm(0)
        if not 0 < remaining <= MAX_TICK: sys.exit(2)
        signal.raise_signal(signal.SIGALRM)
except TickExpired:
    sys.exit(42)
"""
    p = subprocess.run(
        [sys.executable, "-c", script, str(case.journal.root)], timeout=5, check=False
    )
    assert p.returncode == 42
    assert case.tick() == 0
    assert case.journal.fired(case.slot)


def test_prune_only_old_slot_files(case: TickCase) -> None:
    case.journal.finish(case.slot, NEW)
    path = case.journal.file("fired", case.slot)
    other = path.with_name("operator-note")
    other.write_text("keep")
    for p in (path, other):
        os.utime(p, (case.now - DAY - 1, case.now - DAY - 1))
    case.journal.prune(case.now)
    assert not path.exists()
    assert other.read_text() == "keep"
