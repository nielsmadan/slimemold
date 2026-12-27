import hashlib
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
from slimemold.scheduler.clock_io import JSON, ServiceError, Services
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


def ledger(clock: Clock) -> poll_ready.Ledger:
    return poll_ready.load(clock.ledger_path)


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


class Bellhop:
    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.state = "sent"
        self.refuse: Exception | None = None
        self.status_error: Exception | None = None
        self.messages: dict[str, dict[str, object]] = {}
        self.counter = 0

        def call(_services: Services, *args: str, timeout: float = 10) -> JSON:
            return self._call(*args, timeout=timeout)

        patch.setattr(Services, "call", call)

    def _call(self, *args: str, timeout: float = 10) -> JSON:
        if args[:3] == ("bellhop", "send", "--session-only"):
            if self.refuse is not None:
                raise self.refuse
            session, text = args[3], args[4]
            key = args[args.index("--key") + 1]
            self.counter += 1
            msg_id = f"bh_{self.counter:012x}"
            msg: dict[str, object] = {
                "id": msg_id,
                "target": {"kind": "session", "session_id": session},
                "key": key,
                "state": self.state,
                "detail": None,
            }
            self.messages[msg_id] = msg
            self.sent.append((session, text, key))
            return {"status": "ok", "message": msg}
        if args[:2] == ("bellhop", "status"):
            if self.status_error is not None:
                raise self.status_error
            msg_id = args[2]
            found = [self.messages[msg_id]] if msg_id in self.messages else []
            return {"status": "ok", "messages": found}
        raise AssertionError(f"unexpected service call: {args}")


@pytest.fixture
def bellhop(monkeypatch: pytest.MonkeyPatch) -> Bellhop:
    return Bellhop(monkeypatch)


def free_path(clock: Clock) -> Path:
    return clock.ledger_path.with_name(poll_ready.FREE_NAME)


def prereq(key: str, *, state: str = "done") -> dict[str, object]:
    return {
        "uid": f"uid-{key}",
        "key": key,
        "title": f"Prerequisite {key}",
        "state": state,
        "reason": None if state == "done" else "unfinished",
    }


def seed_baseline(clock: Clock, *rows: object) -> None:
    clock.tasks(*rows)
    assert clock.run() == 0
    assert clock.dms == []


def test_running_owner_hears_once_via_session_only_when_cross_project_prereq_clears(
    clock: Clock, bellhop: Bellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.session("lead", "working", age=0)
    done_local = prereq("P-9", state="done")
    waiting_cross = prereq("OTHER-4", state="doing")
    seed_baseline(
        clock,
        clock.item(1, depends_on=[done_local, waiting_cross], waits=[waiting_cross]),
        clock.item(2, depends_on=[], waits=[]),
    )
    assert clock.run() == 0
    assert (clock.dms, bellhop.sent) == ([], [])

    done_cross = prereq("OTHER-4", state="done")
    clock.tasks(
        clock.item(1, depends_on=[done_local, done_cross], waits=[]),
        clock.item(2, depends_on=[], waits=[]),
    )
    before = (clock.ledger_path.read_bytes(), free_path(clock).read_bytes())
    assert clock.preview() == 0
    [preview] = [row for row in lines(capsys) if row.get("kind") == poll_ready.KIND]
    assert preview["to"] == ["lead"]
    assert (
        preview["text"]
        == "From the clock: prerequisites cleared; these tasks are ready for you to start.\n- P-1"
    )
    assert (clock.dms, bellhop.sent) == ([], [])
    assert (clock.ledger_path.read_bytes(), free_path(clock).read_bytes()) == before

    assert clock.run() == 0
    assert clock.dms == []
    assert [(s, t) for s, t, _ in bellhop.sent] == [("lead", preview["text"])]

    assert clock.run() == 0
    reloaded = poll_ready.load(clock.ledger_path)
    assert len(reloaded.marks) == 1
    assert reloaded.free is not None and len(reloaded.free) == 1
    old_loader = poll_stalled.load(clock.ledger_path, poll_ready.FORMAT)
    assert old_loader == reloaded.base
    assert clock.run() == 0
    assert len(bellhop.sent) == 1

    clock.gone("lead")
    assert clock.run() == 0
    clock.now += 120
    assert clock.run() == 0
    assert len(bellhop.sent) == 1
    assert clock.dms == [
        ("lead", "From the clock: these tasks are ready for you to start.\n- P-2"),
    ]


def test_first_deploy_and_preexisting_v1_ledger_stay_rollback_compatible(
    clock: Clock, bellhop: Bellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    old_cleared = clock.item(1, depends_on=[prereq("OTHER-1")], waits=[])
    already_told = clock.item(2, owner="birch", depends_on=[prereq("OTHER-2")], waits=[])
    pending_receipt = clock.item(3, owner="birch", depends_on=[], waits=[])
    u2 = hashlib.sha256(str(already_told["uid"]).encode()).hexdigest()
    u3 = hashlib.sha256(str(pending_receipt["uid"]).encode()).hexdigest()

    clock.gone("birch")
    v1_ledger = {
        "version": 1,
        "absent": {"birch": clock.now - 120},
        "marks": {f"{u2}.birch": {"at": clock.now - 60, "reason": poll_stalled.TOLD}},
        "pending": [
            {
                "to": "birch",
                "kind": poll_ready.KIND,
                "repo": "P-3",
                "number": None,
                "mark": f"{u3}.birch",
                "key": None,
                "tries": 0,
                "message": "cb_0123456789ab",
            }
        ],
    }
    clock.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    clock.ledger_path.write_text(json.dumps(v1_ledger))
    clock.receipts.append(
        {
            "recipient": "birch",
            "ping": "idle",
            "ping_state": "pending",
            "bellhop_id": "bh_0123456789ab",
            "read_at": None,
        }
    )
    clock.tasks(old_cleared, already_told, pending_receipt)

    assert clock.preview() == 0
    assert [row for row in lines(capsys) if row.get("kind") == poll_ready.KIND] == []

    assert clock.run() == 0
    assert (clock.dms, bellhop.sent) == ([], [])
    rolled_back = poll_stalled.load(clock.ledger_path, poll_ready.FORMAT)
    assert rolled_back.absent == {"birch": clock.now - 120}
    assert set(rolled_back.marks) == {f"{u2}.birch"}
    assert [n.message for n in rolled_back.pending] == ["cb_0123456789ab"]

    clock.receipts[0]["ping_state"] = "confirmed"
    assert clock.run() == 0
    saved = ledger(clock)
    assert set(saved.marks) == {f"{u2}.birch", f"{u3}.birch"}
    assert saved.pending == ()
    assert saved.free is not None
    u1 = hashlib.sha256(str(old_cleared["uid"]).encode()).hexdigest()
    assert u1 in saved.free
    assert poll_stalled.load(clock.ledger_path, poll_ready.FORMAT) == saved.base

    clock.tasks(
        old_cleared,
        already_told,
        pending_receipt,
        clock.item(4, depends_on=[prereq("OTHER-4")], waits=[]),
    )
    assert clock.run() == 0
    assert clock.dms == []
    assert [(s, t) for s, t, _ in bellhop.sent] == [
        (
            "lead",
            "From the clock: prerequisites cleared; these tasks are ready for you to start.\n- P-4",
        )
    ]

    clock.gone("lead")
    assert clock.run() == 0
    clock.now += 120
    assert clock.run() == 0
    assert clock.dms == [
        ("lead", "From the clock: these tasks are ready for you to start.\n- P-1"),
    ]


def test_owner_disappearing_between_probe_and_delivery_never_wakes(
    clock: Clock, bellhop: Bellhop
) -> None:
    seed_baseline(clock)
    clock.tasks(clock.item(1, depends_on=[prereq("OTHER-1")], waits=[]))
    bellhop.refuse = ServiceError("no live session")
    assert clock.run() == 0
    assert (clock.dms, bellhop.sent) == ([], [])
    assert [n.tries for n in ledger(clock).pending] == [1]
    assert ledger(clock).free == frozenset()
    assert ledger(clock).marks == {}

    clock.gone("lead")
    assert clock.run() == 0
    clock.now += 120
    assert clock.run() == 0
    assert bellhop.sent == []
    assert clock.dms == [
        ("lead", "From the clock: these tasks are ready for you to start.\n- P-1"),
    ]


def test_session_only_pre_storage_exhaustion_matches_journal_outcome(
    clock: Clock, bellhop: Bellhop, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_baseline(clock)
    clock.tasks(clock.item(1, depends_on=[prereq("OTHER-1")], waits=[]))
    bellhop.refuse = ServiceError("no live session")
    assert [clock.run(), clock.run(), clock.run()] == [0, 0, 1]
    assert (clock.dms, bellhop.sent) == ([], [])
    assert [m.reason for m in ledger(clock).marks.values()] == [poll_stalled.EXHAUSTED]
    assert [row for row in lines(capsys) if row.get("status") == "gave-up"]
    bellhop.refuse = None
    assert clock.run() == 0
    assert bellhop.sent == []


def test_transient_failures_and_bellhop_waiting_receipt_stay_rollback_safe(
    clock: Clock, bellhop: Bellhop
) -> None:
    seed_baseline(clock)
    freed = clock.item(1, depends_on=[prereq("OTHER-1")], waits=[])
    clock.tasks(freed)

    clock.broken = True
    assert clock.run() == 0
    assert (clock.dms, bellhop.sent, ledger(clock).marks, ledger(clock).free) == (
        [],
        [],
        {},
        frozenset(),
    )
    clock.broken = False

    with closing(sqlite3.connect(clock.binding_db)) as db, db:
        db.execute("UPDATE bindings SET state='starting' WHERE agent='lead'")
    assert clock.run() == 0
    assert (clock.dms, bellhop.sent, ledger(clock).marks, ledger(clock).free) == (
        [],
        [],
        {},
        frozenset(),
    )
    with closing(sqlite3.connect(clock.binding_db)) as db, db:
        db.execute("UPDATE bindings SET state='live' WHERE agent='lead'")

    bellhop.state = "pending"
    assert clock.run() == 0
    assert len(bellhop.sent) == 1
    assert clock.dms == []
    assert len(ledger(clock).receipts) == 1
    assert poll_stalled.load(clock.ledger_path, poll_ready.FORMAT).pending == ()

    clock.gone("lead")
    assert clock.run() == 0
    clock.now += 120
    assert clock.run() == 0
    assert (clock.dms, len(bellhop.sent)) == ([], 1)

    bellhop.messages["bh_000000000001"]["state"] = "sent"
    assert clock.run() == 0
    assert [m.reason for m in ledger(clock).marks.values()] == [poll_stalled.TOLD]
    assert ledger(clock).receipts == ()
    assert (clock.dms, len(bellhop.sent)) == ([], 1)


def test_temporary_bellhop_status_error_keeps_receipt_without_resend_or_wake(
    clock: Clock, bellhop: Bellhop
) -> None:
    seed_baseline(clock)
    clock.tasks(clock.item(1, depends_on=[prereq("OTHER-1")], waits=[]))
    bellhop.state = "pending"
    assert clock.run() == 0
    assert (len(bellhop.sent), len(ledger(clock).receipts), clock.dms) == (1, 1, [])

    bellhop.status_error = ServiceError("bellhop status unavailable")
    assert clock.run() == 0
    assert (len(bellhop.sent), len(ledger(clock).receipts), clock.dms) == (1, 1, [])

    clock.gone("lead")
    assert clock.run() == 0
    clock.now += 120
    assert clock.run() == 0
    assert (len(bellhop.sent), len(ledger(clock).receipts), clock.dms) == (1, 1, [])

    bellhop.status_error = None
    bellhop.messages["bh_000000000001"]["state"] = "sent"
    assert clock.run() == 0
    assert [m.reason for m in ledger(clock).marks.values()] == [poll_stalled.TOLD]
    assert (len(bellhop.sent), ledger(clock).receipts, clock.dms) == (1, (), [])


def test_running_owner_disallowed_or_unknown_recipient_gets_no_message(
    clock: Clock, bellhop: Bellhop
) -> None:
    seed_baseline(clock)
    clock.recipients("birch")
    clock.tasks(
        clock.item(1, owner="lead", depends_on=[prereq("OTHER-1")], waits=[]),
        clock.item(2, owner="unknown", depends_on=[prereq("OTHER-2")], waits=[]),
    )
    assert clock.run() == 0
    assert (clock.dms, bellhop.sent, ledger(clock).marks) == ([], [], {})


def test_settled_running_notice_is_not_repeated_after_omission_and_return(
    clock: Clock, bellhop: Bellhop
) -> None:
    seed_baseline(clock)
    linked = clock.item(1, depends_on=[prereq("OTHER-1")], waits=[])
    clock.tasks(linked)
    assert clock.run() == 0
    assert len(bellhop.sent) == 1

    clock.tasks()
    assert clock.run() == 0
    saved = ledger(clock)
    assert saved.marks == {}
    assert saved.free is not None and len(saved.free) == 1

    clock.tasks(linked)
    assert clock.run() == 0
    assert (len(bellhop.sent), clock.dms) == (1, [])

    clock.gone("lead")
    assert clock.run() == 0
    clock.now += 120
    assert clock.run() == 0
    assert clock.dms == [
        ("lead", "From the clock: these tasks are ready for you to start.\n- P-1"),
    ]


@pytest.mark.parametrize(
    "bad_extra",
    [{"depends_on": "bad"}, {"depends_on": None}, {"waits": 1}, {"waits": None}],
)
def test_invalid_dependency_fields_fail_round_without_forgetting(
    clock: Clock, capsys: pytest.CaptureFixture[str], bad_extra: dict[str, object]
) -> None:
    seed_baseline(clock, clock.item(1, depends_on=[prereq("OTHER-1")], waits=[]))
    before = (clock.ledger_path.read_bytes(), free_path(clock).read_bytes())
    clock.tasks(clock.item(1) | bad_extra)
    assert clock.run() == 1
    [error] = [row for row in lines(capsys) if row["status"] == "ready-task-error"]
    assert error["error"] == "invalid list output"
    assert (clock.ledger_path.read_bytes(), free_path(clock).read_bytes()) == before


@pytest.mark.parametrize(
    "bad_free",
    ["not-a-list", ["short"], ["a" * 64, "a" * 64], [123]],
)
def test_corrupt_free_sidecar_fails_closed(
    clock: Clock, capsys: pytest.CaptureFixture[str], bad_free: object
) -> None:
    free_path(clock).parent.mkdir(parents=True, exist_ok=True)
    free_path(clock).write_text(json.dumps({"version": 1, "free": bad_free, "receipts": []}))
    assert clock.run() == 1
    [error] = [row for row in lines(capsys) if row["status"] == "ready-task-error"]
    assert (
        error["error"]
        == f"{poll_ready.FREE_NAME}: unreadable {poll_ready.KIND} baseline; nothing is sent"
    )
    assert clock.dms == []
