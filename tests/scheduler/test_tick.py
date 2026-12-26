import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from slimemold.adapters.codex.codex_exit import CodexGeneration, UncertainGeneration
from slimemold.runtime.events import Sink
from slimemold.scheduler.clock_io import DeliveryFailed, Snapshot, launch_cause, notice, snapshot
from slimemold.scheduler.journal import DAY, MAX_TICK, Intent, Journal, tick_lock
from slimemold.scheduler.schedule import Cron, Job, Slot
from slimemold.scheduler.tick import EXIT_WAIT, Dispatch, TickClock, Wait, tick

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

    def check_recipient(self, agent: str) -> None:
        if agent == "not-allowed":
            raise ValueError("not allowed")

    def provider_hold(self, agent: str) -> str | None:
        return None

    def inspect(self, agent: str, prior: Intent | None = None) -> Snapshot:
        return self.view

    def generation(self, agent: str, sid: str) -> CodexGeneration:
        return CodexGeneration(42, "-S /test/tmux test:%3", 40, 43)

    def gone(self, generation: CodexGeneration) -> bool:
        return self.exits

    def gone_in_round(self, generations: set[CodexGeneration]) -> set[CodexGeneration]:
        return {g for g in generations if self.gone(g)}

    def listed(self, timeout: float) -> frozenset[str]:
        if self.exits:
            self.view = EMPTY
        return self.view.seen

    def post(self, slot: Slot, old: str, recovering: bool, before_write: Callable[[], None]) -> str:
        if not recovering:
            before_write()
            self.posts.append(notice(slot, old))
        if self.unknown_reply:
            raise TimeoutError("outcome unknown")
        return "cb_0123456789ab"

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
        self.phases: list[dict[str, object]] = []
        self.lines: list[str] = []
        self.recorded: list[tuple[dict[str, object], str | None]] = []
        self.schedule("restart")

    def schedule(self, action: str) -> None:
        self.path.write_text(
            json.dumps({"agent": "test", "action": action, "cron": "30 10 * * *"}) + "\n"
        )

    def tick(self, offset: int = 0) -> int:
        start = self.clock.now
        return tick(
            self.path,
            self.dispatch,
            TickClock(lambda: self.now + offset * 60 + self.clock.now - start),
            apply=True,
            sink=Sink(self.emit, lambda e, t: self.recorded.append((dict(e), t))),
        )

    def emit(self, line: str) -> None:
        event = json.loads(line)
        self.lines.append(line)
        if event["event"] == "phase":
            self.phases.append(event)
        else:
            self.output.append(line)

    @property
    def slot(self) -> Slot:
        return Slot(Job("test", "restart", Cron.parse("30 10 * * *")), int(self.now // 60))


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


@pytest.mark.parametrize("restart_first", [False, True])
def test_keepalive_and_restart_share_an_agent(case: TickCase, restart_first: bool) -> None:
    restart = case.path.read_text().strip()
    keepalive = json.dumps({"agent": "test", "action": "launch", "cron": "*/30 * * * *"})
    rows = (restart, keepalive) if restart_first else (keepalive, restart)
    case.path.write_text("\n".join(rows))
    case.backend.view = LIVE
    assert case.tick(-30) == 0
    assert "previous run still active" in case.output[-2]
    case.backend.view = EMPTY
    assert case.tick(-28) == 0
    assert len(case.backend.launches) == 1
    assert case.tick() == 0
    assert case.backend.notices == [(NEW, case.slot.key + ":notice:0", "cb_0123456789ab")]
    assert len(case.backend.launches) == 1
    assert case.tick(30) == 0
    assert "awaiting_exit" in case.output[-2]
    case.backend.view = EMPTY
    assert case.tick(60) == 0
    assert len(case.backend.launches) == 2
    assert json.loads(case.output[-2])["action"] == "launch"


def test_restart_recovery_launches_once_when_the_next_keepalive_is_due(case: TickCase) -> None:
    keepalive = json.dumps({"agent": "test", "action": "launch", "cron": "*/30 * * * *"})
    case.path.write_text(keepalive + "\n" + case.path.read_text())
    case.backend.view = LIVE
    assert case.tick() == 0
    case.backend.view = EMPTY
    assert case.tick(30) == 0
    assert case.journal.fired(case.slot)
    assert case.backend.launches == [f"schedule {case.slot.key}:0"]
    assert case.tick(31) == 0
    assert case.backend.launches == [f"schedule {case.slot.key}:0"]


def test_removing_restart_row_does_not_bypass_pending_restart(case: TickCase) -> None:
    case.backend.view = codex_view(OLD)
    assert case.tick() == 0
    case.path.write_text(json.dumps({"agent": "test", "action": "launch", "cron": "*/30 * * * *"}))
    case.backend.view = EMPTY
    assert case.tick(30) == 0
    assert "previous restart teardown not confirmed" in case.output[-2]
    assert case.backend.launches == []
    case.backend.exits = True
    assert case.tick(31) == 0
    assert json.loads(case.output[-2])["session_id"] == NEW


@pytest.mark.parametrize(
    "view",
    [Snapshot(None, frozenset({OLD})), Snapshot(None, frozenset(), codex=True)],
    ids=["old-session-still-listed", "codex-generation-unavailable"],
)
def test_keepalive_waits_for_evidence_from_an_unfinished_restart(
    case: TickCase, view: Snapshot
) -> None:
    restart = Slot(case.slot.job, case.slot.minute - 60)
    case.journal.save(restart, Intent("restart", OLD))
    case.schedule("launch")
    case.backend.view = view
    assert case.tick() == 0
    event = json.loads(case.output[-2])
    assert (event["status"], event["reason"]) == (
        "deferred",
        "previous restart teardown not confirmed",
    )
    assert case.backend.launches == []


@pytest.mark.parametrize(
    "view",
    [Snapshot(None, frozenset({OLD})), Snapshot(None, frozenset(), codex=True)],
    ids=["old-session-still-listed", "codex-generation-unavailable"],
)
def test_a_later_restart_of_an_absent_agent_waits_for_an_earlier_unfinished_restart(
    case: TickCase, view: Snapshot
) -> None:
    earlier = Slot(case.slot.job, case.slot.minute - 60)
    case.journal.save(earlier, Intent("restart", OLD))
    case.backend.view = view
    assert case.tick() == 0
    event = json.loads(case.output[-2])
    assert (event["status"], event["reason"]) == (
        "deferred",
        "previous restart teardown not confirmed",
    )
    assert case.backend.launches == []
    case.backend.view = EMPTY
    assert case.tick(1) == 0
    assert case.backend.launches == [f"schedule {case.slot.key}:0"]


def test_a_hold_that_clears_after_the_slot_window_leaves_the_launch_to_the_next_slot(
    case: TickCase,
) -> None:
    earlier = Slot(case.slot.job, case.slot.minute - 60)
    case.journal.save(earlier, Intent("restart", OLD))
    case.backend.view = Snapshot(None, frozenset({OLD}))
    assert case.tick() == 0
    case.backend.view = EMPTY
    assert case.tick(10) == 0
    assert case.backend.launches == []
    assert case.journal.pending(case.slot) is None


def test_a_restart_that_asked_a_running_session_to_exit_still_launches_its_replacement(
    case: TickCase,
) -> None:
    earlier = Slot(case.slot.job, case.slot.minute - 60)
    case.journal.save(earlier, Intent("restart", OLD))
    case.backend.view = Snapshot(NEW, frozenset({OLD, NEW}))
    assert case.tick() == 0
    assert [notice[0] for notice in case.backend.notices] == [NEW]
    case.backend.view = Snapshot(None, frozenset({OLD}))
    assert case.tick(1) == 0
    assert case.backend.launches == [f"schedule {case.slot.key}:0"]


def test_a_restart_whose_notice_was_never_stored_is_held_when_its_session_ends_by_itself(
    case: TickCase,
) -> None:
    earlier = Slot(case.slot.job, case.slot.minute - 60)
    case.journal.save(earlier, Intent("restart", OLD))
    case.backend.view = Snapshot(NEW, frozenset({OLD, NEW}))
    case.backend.unknown_reply = True
    assert case.tick() == 1
    pending = case.journal.pending(case.slot)
    assert pending is not None and (pending.old, pending.message) == (NEW, None)
    case.backend.unknown_reply = False
    case.backend.view = Snapshot(None, frozenset({OLD}))
    assert case.tick(1) == 0
    event = json.loads(case.output[-2])
    assert (event["status"], event["reason"]) == (
        "deferred",
        "previous restart teardown not confirmed",
    )
    assert case.backend.launches == []


def test_pending_restarts_can_leave_out_the_slot_that_asks(case: TickCase) -> None:
    own = Intent("restart", "own-session")
    case.journal.save(case.slot, own)
    earlier = Slot(case.slot.job, case.slot.minute - 60)
    other = Intent("restart", "earlier-session")
    case.journal.save(earlier, other)
    assert list(case.journal.pending_restarts("test", apart_from=case.slot)) == [other]


def test_pending_restarts_selects_only_unfinished_restarts_for_the_agent(case: TickCase) -> None:
    wanted = Intent("restart", "unfinished-session")
    case.journal.save(case.slot, wanted)
    completed = Slot(case.slot.job, case.slot.minute - 60)
    case.journal.finish(completed, NEW)
    case.journal.save(completed, Intent("restart", "completed-session"))
    launch = Slot(Job("test", "launch", case.slot.job.cron), case.slot.minute - 30)
    case.journal.save(launch, Intent("launch", "launch-session"))
    other = Slot(Job("test__other", "restart", case.slot.job.cron), case.slot.minute)
    case.journal.save(other, Intent("restart", "other-session"))
    assert list(case.journal.pending_restarts("test")) == [wanted]


def test_failed_restart_of_an_absent_agent_allows_next_keepalive(case: TickCase) -> None:
    keepalive = json.dumps({"agent": "test", "action": "launch", "cron": "*/30 * * * *"})
    case.path.write_text(case.path.read_text() + keepalive)
    case.backend.failed_start = True
    assert case.tick() == 1
    case.backend.failed_start = False
    assert case.tick(30) == 0
    assert json.loads(case.output[-2])["session_id"] == NEW
    assert len(case.backend.launches) == 2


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
    assert case.tick(-4) == 0
    assert case.clock.now == EXIT_WAIT
    assert [json.loads(line).get("status") for line in case.output] == ["awaiting_exit", None]
    observed = int(case.now) - 4 * 60 + EXIT_WAIT
    assert [json.loads(line)["at"] for line in case.output] == [observed, observed]
    assert case.backend.notices == [(OLD, case.slot.key + ":notice:0", "cb_0123456789ab")]
    assert "memory.md and state/current.md" in case.backend.posts[0]
    assert case.backend.view == LIVE
    assert case.backend.launches == []
    case.backend.view = EMPTY
    assert case.tick() == 0
    assert case.journal.fired(case.slot)
    assert len(case.backend.posts) == 1


def codex_view(live: str | None) -> Snapshot:
    row = {
        "agent": "test",
        "configured": True,
        "harness": "codex",
        "binding": {"state": "live", "session_id": live} if live else None,
    }
    sessions = [{"session_id": live, "agent": "test", "reachable": True}] if live else []
    return snapshot("test", {"agents": [row]}, {"sessions": sessions})


def test_uncertain_capture_defers_without_an_error_or_notice(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.backend.view = codex_view(OLD)

    def uncertain(agent: str, sid: str) -> CodexGeneration:
        raise UncertainGeneration("ambiguous terminal")

    monkeypatch.setattr(case.backend, "generation", uncertain)
    assert case.tick() == 0
    assert json.loads(case.output[0])["status"] == "deferred" and case.backend.notices == []


def test_legacy_codex_record_without_teardown_evidence_defers(case: TickCase) -> None:
    case.journal.save(case.slot, Intent("restart", OLD, True, "cb_0123456789ab"))
    case.backend.view = codex_view(None)
    assert case.tick() == 0
    assert json.loads(case.output[0])["status"] == "deferred"
    assert case.backend.launches == []


@pytest.mark.parametrize("live", [NEW, None], ids=["running", "start-failed"])
def test_a_launch_for_another_slot_does_not_clear_a_codex_restart_without_teardown_evidence(
    case: TickCase, live: str | None
) -> None:
    case.journal.save(case.slot, Intent("restart", OLD, True, "cb_0123456789ab"))
    other = Slot(Job("test", "launch", case.slot.job.cron), case.slot.minute - 30)
    case.backend.view = Snapshot(
        live,
        frozenset({live} if live else ()),
        launch_cause(other, Intent("launch", None)),
        failed_before_ready=live is None,
        codex=True,
    )
    assert case.tick() == 0
    waiting = json.loads(case.output[0])
    assert (waiting["status"], waiting["reason"]) == (
        "deferred",
        "cannot establish previous Codex launch generation",
    )
    assert case.backend.launches == [] and not case.journal.fired(case.slot)


class Bound(Fake):
    def __init__(self, before: str, configured: str) -> None:
        super().__init__()
        self.before, self.configured = before, configured
        self.binding: dict[str, object] = {"state": "live", "session_id": OLD, "cause": "manual"}
        self.session: dict[str, object] | None = {"session_id": OLD, "harness": before}
        self.outcomes: list[str] = []

    def inspect(self, agent: str, prior: Intent | None = None) -> Snapshot:
        row = {
            "agent": agent,
            "configured": True,
            "harness": self.configured,
            "binding": self.binding,
        }
        own = [self.session | {"agent": agent, "reachable": True}] if self.session else []
        return snapshot(agent, {"agents": [row]}, {"sessions": own}, lambda _: self.exits)

    def listed(self, timeout: float) -> frozenset[str]:
        if self.exits and self.session and self.session["session_id"] == OLD:
            detail = "app server exited" if self.before == "codex" else "process exited"
            self.session = None
            self.binding = {"state": "failed", "session_id": OLD, "detail": detail}
        return frozenset({OLD} if self.session else ())

    def launch(self, slot: Slot, intent: Intent) -> None:
        cause = launch_cause(slot, intent)
        self.launches.append(cause)
        outcome = self.outcomes.pop(0) if self.outcomes else "ready"
        if outcome == "request lost":
            raise TimeoutError("launch request never arrived")
        if outcome == "pane closed":
            detail = "start failed: the agent's tmux pane closed before it was ready"
            self.binding = {
                "state": "failed",
                "session_id": None,
                "cause": cause,
                "detail": detail,
            }
            raise RuntimeError("pane closed before ready")
        self.binding = {"state": "live", "session_id": NEW, "cause": cause}
        self.session = {"session_id": NEW, "harness": self.configured}
        if outcome == "reply lost":
            raise TimeoutError("lost launch response")


@pytest.mark.parametrize(
    ("before", "configured"),
    [("codex", "claude"), ("claude", "codex"), ("codex", "pi"), ("pi", "codex")],
)
@pytest.mark.parametrize(
    ("outcomes", "launches"),
    [
        (["ready"], 1),
        (["pane closed"], 2),
        (["reply lost"], 1),
        (["request lost"], 2),
        (["pane closed", "request lost"], 3),
    ],
)
def test_a_restart_completes_across_a_harness_change(
    case: TickCase, before: str, configured: str, outcomes: list[str], launches: int
) -> None:
    backend = Bound(before, configured)
    backend.outcomes = list(outcomes)
    case.dispatch = replace(case.dispatch, backend=backend)
    assert case.tick() == 0
    assert backend.launches == [] and len(backend.notices) == 1
    backend.exits = True
    for minute in (1, 2, 3):
        case.tick(minute)
    assert len(backend.launches) == launches
    assert json.loads(case.journal.file("fired", case.slot).read_text())["session_id"] == NEW
    assert case.journal.pending(case.slot) is None


def test_teardown_can_follow_inventory_disappearance_in_same_tick(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.backend.view = codex_view(OLD)
    original = case.backend.notify

    def notify(old: str, key: str, message: str) -> None:
        pending = case.journal.pending(case.slot)
        assert pending and pending.generation == case.backend.generation("test", old)
        original(old, key, message)

    def listed(_: float) -> frozenset[str]:
        case.backend.view = EMPTY
        return frozenset()

    monkeypatch.setattr(case.backend, "notify", notify)
    monkeypatch.setattr(case.backend, "listed", listed)
    monkeypatch.setattr(case.backend, "gone", lambda _: case.clock.now >= 3)
    assert case.tick() == 0 and case.clock.now >= 3
    assert len(case.backend.launches) == 1 and case.journal.fired(case.slot)


def test_replacement_does_not_hide_unfinished_codex_teardown(case: TickCase) -> None:
    case.backend.view = codex_view(OLD)
    assert case.tick() == 0
    pending = case.journal.pending(case.slot)
    assert pending and pending.generation == case.backend.generation("test", OLD)
    case.backend.view = Snapshot(NEW, frozenset({NEW}), codex=True)
    assert case.tick() == 0
    assert "not confirmed gone" in case.output[-2]
    assert json.loads(case.output[-2])["status"] == "awaiting_exit"
    assert not case.journal.fired(case.slot)
    case.backend.exits = True
    assert case.tick() == 0
    assert json.loads(case.journal.file("fired", case.slot).read_text())["session_id"] == NEW


def test_unlisted_codex_session_awaits_unconfirmed_teardown(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.backend.view = codex_view(OLD)
    monkeypatch.setattr(case.backend, "listed", lambda timeout: frozenset())
    assert case.tick() == 0
    event = json.loads(case.output[0])
    assert event["status"] == "awaiting_exit"
    assert event["reason"].startswith("old session teardown not confirmed")
    assert case.clock.now == EXIT_WAIT and case.backend.launches == []


def test_old_session_listed_after_launch_awaits_exit(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.backend.view = LIVE
    assert case.tick() == 0
    case.backend.view = EMPTY

    def launch(slot: Slot, intent: Intent) -> None:
        case.backend.launches.append(launch_cause(slot, intent))
        case.backend.view = Snapshot(NEW, frozenset({OLD, NEW}), launch_cause(slot, intent))

    monkeypatch.setattr(case.backend, "launch", launch)
    assert case.tick(1) == 0
    assert json.loads(case.output[-2])["status"] == "awaiting_exit"
    assert len(case.backend.launches) == 1 and not case.journal.fired(case.slot)


def test_ready_launch_is_not_held_by_a_slow_restart(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.path.write_text(
        json.dumps({"agent": "starter", "action": "launch", "cron": "27 10 * * *"})
        + "\n"
        + json.dumps({"agent": "busy", "action": "restart", "cron": "30 10 * * *"})
    )

    def inspect(agent: str, prior: Intent | None = None) -> Snapshot:
        return LIVE if agent == "busy" else case.backend.view

    monkeypatch.setattr(case.backend, "inspect", inspect)
    monkeypatch.setattr(case.backend, "listed", lambda timeout: LIVE.seen)
    assert case.tick() == 0
    events = [json.loads(line) for line in case.output]
    assert [(e["key"].split("__")[0], e["status"]) for e in events[:-1]] == [
        ("starter", "fired"),
        ("busy", "awaiting_exit"),
    ]
    assert len(case.backend.launches) == 1 and case.clock.now == EXIT_WAIT
    assert case.tick(5) == 0
    assert len(case.backend.launches) == 1


def test_exited_restart_is_replaced_while_another_still_waits(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.path.write_text(
        "\n".join(
            json.dumps({"agent": a, "action": "restart", "cron": "30 10 * * *"})
            for a in ("quick", "slow")
        )
    )
    launched_at: list[float] = []

    def inspect(agent: str, prior: Intent | None = None) -> Snapshot:
        if agent == "slow":
            return Snapshot("slow-old", frozenset({"slow-old"}), "manual")
        if launched_at:
            return case.backend.view
        return EMPTY if case.clock.now >= 60 else Snapshot("quick-old", frozenset({"quick-old"}))

    def listed(timeout: float) -> frozenset[str]:
        return frozenset({"slow-old"} if case.clock.now >= 60 else {"slow-old", "quick-old"})

    launch = case.backend.launch

    def timed_launch(slot: Slot, intent: Intent) -> None:
        launched_at.append(case.clock.now)
        launch(slot, intent)

    monkeypatch.setattr(case.backend, "inspect", inspect)
    monkeypatch.setattr(case.backend, "listed", listed)
    monkeypatch.setattr(case.backend, "launch", timed_launch)
    assert case.tick() == 0
    assert len(launched_at) == 1 and 60 <= launched_at[0] < EXIT_WAIT
    assert [json.loads(line).get("status") for line in case.output[:-1]] == [
        "fired",
        "awaiting_exit",
    ]


def test_exit_during_wait_restarts_in_same_tick(case: TickCase) -> None:
    case.backend.view = LIVE
    case.backend.exits = True
    assert case.tick() == 0
    assert case.backend.notices == [(OLD, case.slot.key + ":notice:0", "cb_0123456789ab")]
    assert len(case.backend.launches) == 1


def test_exit_later_in_wait_restarts_in_same_tick(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.backend.view = LIVE

    def listed(timeout: float) -> frozenset[str]:
        if case.clock.now >= 200:
            case.backend.view = EMPTY
        return case.backend.view.seen

    monkeypatch.setattr(case.backend, "listed", listed)
    assert case.tick() == 0
    assert 200 <= case.clock.now < EXIT_WAIT
    assert len(case.backend.launches) == 1 and case.journal.fired(case.slot)


def test_inventory_failure_during_wait_is_an_error(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.backend.view = LIVE

    def listed(timeout: float) -> frozenset[str]:
        raise OSError("inventory unavailable")

    monkeypatch.setattr(case.backend, "listed", listed)
    assert case.tick() == 1
    assert json.loads(case.output[0])["status"] == "error"
    assert case.backend.launches == []


def test_confirmed_notice_failure_retries_without_reposting_dm(case: TickCase) -> None:
    case.backend.view = LIVE
    case.backend.failed_notice = True
    assert case.tick() == 1
    case.backend.failed_notice = False
    case.backend.exits = True
    assert case.tick(1) == 0
    assert case.backend.notices == [
        (OLD, case.slot.key + ":notice:0", "cb_0123456789ab"),
        (OLD, case.slot.key + ":notice:1", "cb_0123456789ab"),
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
    assert case.tick() == 0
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


def test_recovery_tick_records_the_same_slot_trigger(case: TickCase) -> None:
    case.backend.view = LIVE
    assert case.tick(-4) == 0
    case.backend.view = EMPTY
    assert case.tick(1) == 0
    assert case.backend.launches == [f"schedule {case.slot.key}:0"]
    assert [e for e, _ in case.recorded] == [json.loads(line) for line in case.lines]
    slots = [(e["status"], t) for e, t in case.recorded if e["event"] == "slot"]
    trigger = f"slot:{case.slot.key}"
    assert slots == [("awaiting_exit", trigger), ("fired", trigger)]
    assert [t for e, t in case.recorded if e["event"] == "tick"] == [None, None]


def seen(case: TickCase) -> list[tuple[object, ...]]:
    events = [json.loads(line) for line in case.lines]
    ordered = sorted(events, key=lambda e: e["event"] != "phase")
    return [
        (e["phase"], e.get("message", e.get("cause")), e.get("attempt"))
        if e["event"] == "phase"
        else (e["event"], e.get("status"))
        for e in ordered
    ]


MESSAGE = "cb_0123456789ab"


def test_restart_phases_are_observed_in_order_with_the_slot_trigger(case: TickCase) -> None:
    case.backend.view = LIVE
    case.backend.exits = True
    assert case.tick() == 0
    assert seen(case) == [
        ("notice-stored", MESSAGE, None),
        ("ring-accepted", MESSAGE, 0),
        ("old-gone", None, None),
        ("launch-requested", f"schedule {case.slot.key}:0", None),
        ("slot", "fired"),
        ("tick", None),
    ]
    assert {t for e, t in case.recorded if e["event"] == "phase"} == {f"slot:{case.slot.key}"}
    assert {e["key"] for e in case.phases} == {case.slot.key}
    assert {e["at"] for e in case.phases} == {int(case.now)}


def test_an_unconfirmed_exit_reports_no_teardown_until_a_later_tick_sees_it(
    case: TickCase,
) -> None:
    case.backend.view = LIVE
    assert case.tick(-4) == 0
    assert seen(case) == [
        ("notice-stored", MESSAGE, None),
        ("ring-accepted", MESSAGE, 0),
        ("slot", "awaiting_exit"),
        ("tick", None),
    ]
    case.lines.clear()
    case.backend.view = EMPTY
    assert case.tick(1) == 0
    assert seen(case) == [
        ("old-gone", None, None),
        ("launch-requested", f"schedule {case.slot.key}:0", None),
        ("slot", "fired"),
        ("tick", None),
    ]
    assert [e["at"] for e in case.phases] == [
        int(case.now) - 240,
        int(case.now) - 240,
        int(case.now) + 60,
        int(case.now) + 60,
    ]


def test_a_failed_ring_is_observed_and_retried_without_a_second_notice(case: TickCase) -> None:
    case.backend.view = LIVE
    case.backend.failed_notice = True
    assert case.tick(-1) == 1
    assert seen(case) == [
        ("notice-stored", MESSAGE, None),
        ("ring-failed", MESSAGE, 0),
        ("slot", "error"),
        ("tick", None),
    ]
    case.lines.clear()
    case.backend.failed_notice = False
    case.backend.exits = True
    assert case.tick() == 0
    assert seen(case)[:2] == [("ring-accepted", MESSAGE, 1), ("old-gone", None, None)]
    assert len(case.backend.posts) == 1


def test_teardown_is_reported_only_with_the_proof_that_allows_a_start(case: TickCase) -> None:
    case.backend.view = codex_view(OLD)
    assert case.tick(-4) == 0
    case.lines.clear()
    case.backend.view = Snapshot(None, frozenset({OLD}), codex=True)
    assert case.tick(-3) == 0
    case.backend.view = Snapshot(NEW, frozenset({NEW}), codex=True)
    assert case.tick(-2) == 0
    assert seen(case) == [("slot", "awaiting_exit"), ("tick", None)] * 2
    case.lines.clear()
    case.backend.exits = True
    assert case.tick(-1) == 0
    assert seen(case) == [("old-gone", None, None), ("slot", "fired"), ("tick", None)]
    assert case.backend.launches == []


def test_a_session_still_in_the_inventory_is_not_reported_gone(case: TickCase) -> None:
    case.backend.view = LIVE
    assert case.tick(-4) == 0
    case.lines.clear()
    case.backend.view = Snapshot(None, frozenset({OLD}))
    assert case.tick(1) == 0
    assert seen(case) == [("slot", "awaiting_exit"), ("tick", None)]


def test_a_sink_that_fails_on_phases_does_not_stop_the_restart(case: TickCase) -> None:
    def emit(line: str) -> None:
        if json.loads(line)["event"] == "phase":
            raise OSError("log is full")
        case.emit(line)

    case.backend.view = LIVE
    case.backend.exits = True
    assert (
        tick(case.path, case.dispatch, TickClock(lambda: case.now), apply=True, sink=Sink(emit))
        == 0
    )
    assert case.backend.launches == [f"schedule {case.slot.key}:0"]
    assert case.journal.fired(case.slot)
    assert [json.loads(line) for line in case.output] == [
        {
            "event": "slot",
            "key": case.slot.key,
            "action": "restart",
            "status": "fired",
            "session_id": NEW,
            "at": int(case.now),
        },
        {
            "event": "tick",
            "apply": True,
            "due": 1,
            "errors": 0,
            "unwritten_phases": 4,
            "at": int(case.now),
        },
    ]


def test_a_slow_sink_cannot_use_up_the_exit_wait(case: TickCase) -> None:
    def emit(line: str) -> None:
        case.emit(line)
        if json.loads(line)["event"] == "phase":
            case.clock.sleep(140)

    start = case.clock.now
    clock = TickClock(lambda: case.now + case.clock.now - start)
    case.backend.view = LIVE
    case.backend.exits = True
    assert tick(case.path, case.dispatch, clock, apply=True, sink=Sink(emit)) == 0
    assert json.loads(case.output[0])["status"] == "fired"
    assert [(e["phase"], e["at"]) for e in case.phases] == [
        ("notice-stored", int(case.now)),
        ("ring-accepted", int(case.now)),
        ("old-gone", int(case.now)),
        ("launch-requested", int(case.now)),
    ]
    assert [json.loads(line)["event"] for line in case.lines] == ["slot", *["phase"] * 4, "tick"]


def test_teardown_time_is_the_shared_poll_not_a_delayed_reconcile(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case.path.write_text(
        "\n".join(
            json.dumps({"agent": a, "action": "restart", "cron": "30 10 * * *"})
            for a in ("first", "second")
        )
    )
    launched: list[str] = []

    def inspect(agent: str, prior: Intent | None = None) -> Snapshot:
        if agent in launched:
            return Snapshot(f"{agent}-new", frozenset({f"{agent}-new"}), launch_cause_for[agent])
        if case.clock.now >= 30:
            return EMPTY
        return Snapshot(f"{agent}-old", frozenset({f"{agent}-old"}), "manual")

    launch_cause_for: dict[str, str] = {}

    def slow_launch(slot: Slot, intent: Intent) -> None:
        launch_cause_for[slot.job.agent] = launch_cause(slot, intent)
        launched.append(slot.job.agent)
        case.clock.sleep(50)

    def listed(timeout: float) -> frozenset[str]:
        case.clock.sleep(30)
        return frozenset()

    monkeypatch.setattr(case.backend, "inspect", inspect)
    monkeypatch.setattr(case.backend, "launch", slow_launch)
    monkeypatch.setattr(case.backend, "listed", listed)
    assert case.tick() == 0
    assert launched == ["first", "second"]
    gone = {str(e["key"]).split("__")[0]: e["at"] for e in case.phases if e["phase"] == "old-gone"}
    assert gone == {"first": int(case.now) + 30, "second": int(case.now) + 30}
    requested = [e["at"] for e in case.phases if e["phase"] == "launch-requested"]
    assert requested == [int(case.now) + 30, int(case.now) + 80]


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
    script = "from slimemold.scheduler.journal import tick_lock; import os,sys; from pathlib import Path\nwith tick_lock(Path(sys.argv[1])): os._exit(0)"
    subprocess.run([sys.executable, "-c", script, str(case.journal.root)], timeout=5, check=True)
    assert case.tick() == 0
    assert (case.journal.root / "tick.lock").read_text().strip() == str(os.getpid())
    assert case.journal.fired(case.slot)


def test_watchdog_only_terminates_the_tick_holding_its_own_lock(case: TickCase) -> None:
    script = """
import signal, sys
from pathlib import Path
from slimemold.scheduler.journal import MAX_TICK, tick_lock
from slimemold.scheduler.tick import watchdog, TickExpired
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


def test_apply_prunes_both_record_types_but_preserves_retention_boundary(case: TickCase) -> None:
    case.path.write_text("")
    for kind in ("fired", "pending"):
        d = case.journal.root / kind
        d.mkdir(parents=True)
        for name, age in [
            ("early__20260101-0000.json", DAY + 1),
            ("edge__20260101-0000.json", DAY),
            ("note", DAY + 10),
        ]:
            p = d / name
            p.write_text(name)
            os.utime(p, (case.now - age, case.now - age))
    assert case.tick() == 0
    for kind in ("fired", "pending"):
        assert sorted(p.name for p in (case.journal.root / kind).iterdir()) == [
            "edge__20260101-0000.json",
            "note",
        ]


def test_prune_error_is_reported_without_starving_due_job(case: TickCase) -> None:
    p = case.journal.root / "pending" / "stale__20260101-0000.json"
    p.mkdir(parents=True)
    os.utime(p, (case.now - DAY - 1, case.now - DAY - 1))
    assert case.tick() == 1
    assert case.journal.fired(case.slot)
    assert json.loads(case.output[0])["event"] == "prune-error"


def test_reconcile_previously_issued_restart_after_window(case: TickCase) -> None:
    case.backend.view = LIVE
    assert case.tick(1) == 0
    assert case.tick(6) == 0
    assert json.loads(case.output[-2])["status"] == "awaiting_exit"
    assert len(case.backend.notices) == 1
    case.backend.view = EMPTY
    assert case.tick(11) == 0
    assert len(case.backend.launches) == 1 and case.journal.fired(case.slot)
    assert len(case.backend.posts) == 1


def test_late_recovery_is_bounded_and_needs_issued_dm(case: TickCase) -> None:
    case.journal.save(case.slot, Intent("restart", OLD, sending=True))
    assert case.tick(7) == 0
    case.journal.save(case.slot, Intent("restart", OLD, True, "cb_0123456789ab"))
    assert case.tick(36) == 0
    assert case.backend.launches == []


def test_multiple_busy_sessions_share_poll_and_deadline(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents = ("first", "second", "third")
    case.path.write_text(
        "\n".join(
            json.dumps({"agent": a, "cron": "30 10 * * *", "action": "restart"}) for a in agents
        )
    )
    polls = []

    def inspect(a: str) -> Snapshot:
        return Snapshot(a, frozenset(agents))

    def listed(timeout: float) -> frozenset[str]:
        polls.append(case.clock.now)
        assert [n[0] for n in case.backend.notices] == list(agents)
        return frozenset(agents)

    monkeypatch.setattr(case.backend, "inspect", inspect)
    monkeypatch.setattr(case.backend, "listed", listed)
    assert case.tick() == 0
    assert case.clock.now == EXIT_WAIT and len(polls) < 30
    assert [json.loads(line).get("status") for line in case.output[:-1]] == ["awaiting_exit"] * 3


def test_slow_inspection_cannot_send_expired_notice(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    def inspect(agent: str) -> Snapshot:
        case.clock.sleep(70)
        return LIVE

    monkeypatch.setattr(case.backend, "inspect", inspect)
    assert case.tick(5) == 0
    assert case.backend.posts == [] and case.backend.launches == []
    assert json.loads(case.output[0])["status"] == "deferred"


def test_accepted_but_unconfirmed_start_recovers_without_second_launch(
    case: TickCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = case.backend.launch

    def starting(slot: Slot, intent: Intent) -> None:
        real(slot, intent)
        case.backend.view = Snapshot(None, frozenset(), blocked="starting")

    monkeypatch.setattr(case.backend, "launch", starting)
    assert case.tick() == 0
    assert not case.journal.fired(case.slot) and case.journal.pending(case.slot) is not None
    cause = case.backend.launches[0]
    case.backend.view = Snapshot(NEW, frozenset({NEW}), cause)
    assert case.tick(1) == 0
    assert case.backend.launches == [cause]
    assert json.loads(case.output[-2]) == {
        "event": "slot",
        "key": case.slot.key,
        "action": "restart",
        "status": "fired",
        "session_id": NEW,
        "at": int(case.now) + 60,
    }


def test_recovered_message_id_must_be_valid(case: TickCase) -> None:
    case.journal.save(case.slot, Intent("restart", OLD, True, "bad-id"))
    case.backend.view = LIVE
    assert case.tick() == 1
    assert case.backend.notices == []
    assert "Callboard message ID" in json.loads(case.output[0])["reason"]


def test_tick_uses_injected_timezone_through_slot_logging(case: TickCase) -> None:
    when = datetime(2026, 1, 1, 7, 30, tzinfo=UTC).timestamp()
    clock = TickClock(
        lambda: when, lambda t: datetime.fromtimestamp(t, timezone(timedelta(hours=3)))
    )
    assert tick(case.path, case.dispatch, clock, apply=False, sink=Sink(case.output.append)) == 0
    assert json.loads(case.output[0]) == {
        "event": "slot",
        "key": "test__20260101-1030",
        "action": "restart",
        "status": "preview",
        "at": int(when),
    }
