import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from reviews.test_poll_send import lines
from reviews.test_poll_stalled import Clock
from slimemold import cli
from slimemold.commands import common
from slimemold.config import service_policy
from slimemold.reviews import poll_ready, poll_stalled
from slimemold.scheduler.clock_io import ServiceError
from slimemold.scheduler.schedule import Cron, Job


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
    return world


def ledger(clock: Clock) -> poll_stalled.Ledger:
    return poll_stalled.load(clock.ledger_path, poll_ready.FORMAT)


def absent(clock: Clock) -> None:
    clock.gone("lead")
    assert clock.run() == 0
    assert clock.dms == []
    clock.now += 120


def test_preview_and_one_dm_per_task_and_owner(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.tasks(clock.item(2), clock.item(1), clock.item(3, owner="birch"))
    absent(clock)
    before = clock.ledger_path.read_bytes()
    assert clock.preview() == 0
    [preview] = [row for row in lines(capsys) if row.get("kind") == poll_ready.KIND]
    assert preview["to"] == ["lead"]
    assert (
        preview["text"] == "From the clock: these tasks are ready for you to start.\n- P-1\n- P-2"
    )
    assert (clock.dms, clock.ledger_path.read_bytes()) == ([], before)
    assert clock.run() == 0
    clock.tasks(clock.item(1, age=0, title="Edited", notes=["held"]), clock.item(2, owner="birch"))
    clock.gone("birch")
    assert clock.run() == 0
    clock.now += 120
    assert clock.run() == 0
    assert clock.dms == [
        ("lead", preview["text"]),
        ("birch", "From the clock: these tasks are ready for you to start.\n- P-2"),
    ]
    clock.tasks(clock.item(1), clock.item(2))
    assert clock.run() == 0
    assert len(clock.dms) == 2
    clock.tasks()
    assert clock.run() == 0
    assert ledger(clock).marks == {}
    clock.tasks(clock.item(1))
    assert clock.run() == 0
    assert clock.dms[-1] == (
        "lead",
        "From the clock: these tasks are ready for you to start.\n- P-1",
    )
    assert len(clock.dms) == 3


@pytest.mark.parametrize("state", ["live", "starting", "unknown"])
def test_presence_restarts_absence_timer(clock: Clock, state: str) -> None:
    absent(clock)
    if state == "unknown":
        clock.broken = True
    else:
        clock.return_lead()
        if state == "starting":
            with closing(sqlite3.connect(clock.binding_db)) as db, db:
                db.execute("UPDATE bindings SET state='starting' WHERE agent='lead'")
    assert clock.run() == 0
    assert (clock.dms, ledger(clock).marks) == ([], {})
    if state == "unknown":
        clock.broken = False
    else:
        clock.gone("lead")
    assert clock.run() == 0
    clock.now += 119
    assert clock.run() == 0
    assert clock.dms == []
    clock.now += 1
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_no_owned_task_or_allowed_recipient(clock: Clock) -> None:
    clock.tasks(clock.item(1, fields={}), clock.item(2, owner="other"))
    absent(clock)
    assert clock.run() == 0
    clock.tasks(clock.item(1))
    clock.recipients("birch")
    assert clock.run() == 0
    assert (clock.dms, ledger(clock).marks) == ([], {})
    clock.recipients("lead", "birch")
    assert clock.run() == 0
    assert len(clock.dms) == 1


@pytest.mark.parametrize(
    "bad", [None, "bad", {"uid": "bad", "key": "bad"}, {"uid": "u1", "key": "P-1"}]
)
def test_bad_list_fails_round_without_forgetting(
    clock: Clock, capsys: pytest.CaptureFixture[str], bad: object
) -> None:
    absent(clock)
    assert clock.run() == 0
    before = clock.ledger_path.read_bytes()
    if bad is None:
        clock.switch.write_text(
            f'list_command = [{json.dumps(sys.executable)}, "-c", "raise SystemExit(4)"]\n'
            'owner_field = "who"\nabsent_minutes = 2\n'
        )
    else:
        clock.tasks(clock.item(2), clock.item(1), bad)
    assert clock.run() == 1
    [error] = [row for row in lines(capsys) if row["status"] == "ready-task-error"]
    assert error["error"] == ("list exited with status 4" if bad is None else "invalid list output")
    assert (len(clock.dms), clock.ledger_path.read_bytes()) == (1, before)
    assert cli.main(["log", "--json", "--state-dir", str(clock.state)]) == 0
    [record] = [
        row
        for row in json.loads(capsys.readouterr().out)["entries"]
        if row["outcome"] == "ready-task-error"
    ]
    assert record["outcome_class"] == "error"


def test_recheck_before_send(clock: Clock) -> None:
    absent(clock)
    reports = clock.reports
    clock.respond = lambda: clock.return_lead() if clock.reports == reports + 2 else None
    assert clock.run() == 0
    assert (clock.dms, ledger(clock).marks) == ([], {})


def test_retry_and_pending_receipt_survive_edits(clock: Clock) -> None:
    absent(clock)
    clock.refuse = ServiceError("fixture delivery failed")
    assert clock.run() == 0
    assert [n.tries for n in ledger(clock).pending] == [1]
    clock.refuse = None
    clock.wake, clock.handed = "pending", "bh_0123456789ab"
    assert clock.run() == 0
    clock.tasks(clock.item(1, age=0))
    assert clock.run() == 0
    assert (len(clock.dms), ledger(clock).marks) == (1, {})
    clock.receipts[0]["ping_state"] = "confirmed"
    assert clock.run() == 0
    assert [m.reason for m in ledger(clock).marks.values()] == [poll_stalled.TOLD]
    assert len(clock.dms) == 1


def test_restart_window_holds_delivery(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    absent(clock)
    near = time.localtime(clock.now)
    job = Job("lead", "restart", Cron.parse(f"{near.tm_min} {near.tm_hour} * * *"))
    monkeypatch.setattr(common, "scheduled", lambda _: [job])
    assert clock.run() == 0
    assert (clock.dms, ledger(clock).marks) == ([], {})


def test_both_rules_have_independent_ledgers(clock: Clock) -> None:
    clock.tasks(clock.item(1))
    clock.config.with_name(poll_stalled.CONFIG).write_text("quiet_hours = 1\n")
    assert clock.run() == 0
    assert len(clock.dms) == 1
    assert "in progress" in clock.dms[0][1]
    clock.gone("lead")
    assert clock.run() == 0
    clock.now += 120
    assert clock.run() == 0
    assert len(clock.dms) == 2
    assert "ready" in clock.dms[-1][1]


def test_separate_dm_per_absent_owner(clock: Clock) -> None:
    clock.gone("birch")
    clock.tasks(clock.item(1), clock.item(2, owner="birch"))
    absent(clock)
    assert clock.run() == 0
    assert [(to, text.splitlines()[1:]) for to, text in clock.dms] == [
        ("lead", ["- P-1"]),
        ("birch", ["- P-2"]),
    ]


def test_repeated_failure_stops_until_task_leaves(clock: Clock) -> None:
    absent(clock)
    clock.refuse = ServiceError("fixture delivery failed")
    assert [clock.run(), clock.run(), clock.run()] == [0, 0, 1]
    assert [m.reason for m in ledger(clock).marks.values()] == [poll_stalled.EXHAUSTED]
    clock.refuse = None
    clock.tasks(clock.item(1, age=0))
    assert clock.run() == 0
    assert clock.dms == []


def test_rule_removed_during_confirmation_holds_send(clock: Clock) -> None:
    absent(clock)
    reports = clock.reports
    clock.respond = lambda: clock.switch.unlink() if clock.reports == reports + 2 else None
    assert clock.run() == 0
    assert (clock.dms, ledger(clock).marks) == ([], {})


def test_service_policy_and_pause_hold_without_marking(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    absent(clock)
    marker = tmp_path / "paused"
    monkeypatch.setattr(service_policy, "require_protected_directory", lambda *_: None)
    clock.service(frozenset({"birch"}), marker)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert (clock.dms, ledger(clock).marks) == ([], {})
    clock.service(frozenset({"lead"}), marker)
    reports = clock.reports
    clock.respond = lambda: marker.touch() if clock.reports == reports + 2 else None
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert (clock.dms, ledger(clock).marks) == ([], {})
    marker.unlink()
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert len(clock.dms) == 1
