import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from fixtures.dispatch_fixture import Worker, ready_worker
from fixtures.provider_fixture import strengths
from fixtures.rules_fixture import install_list
from reviews.test_poll_idle import SYNC
from reviews.test_poll_send import World, lines
from reviews.test_work import begun, stamp, task
from sessions.test_terminal import BEGAN, RUNNING, STARTED, Bound, envelope, record, store
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll_rounds as _cmd_poll_rounds
from slimemold.config import service_policy
from slimemold.reviews import poll_stalled, stalled_probe
from slimemold.scheduler.clock_io import JSON, ServiceError, Services
from slimemold.scheduler.schedule import Cron, Job
from slimemold.sessions import terminal

HOUR = poll_stalled.HOUR
NOW = int(BEGAN.timestamp()) + 8 * HOUR
Capture = pytest.CaptureFixture[str]


class Clock(World):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.sync = path / "config/slimemold/config.toml"
        self.sync.parent.mkdir(parents=True)
        self.sync.write_text(SYNC)
        self.config = self.config.rename(self.sync.with_name("poll.toml"))
        self.switch = self.config.with_name(poll_stalled.CONFIG)
        self.switch.write_text("quiet_hours = 1\n")
        self.work = self.config.with_name("work.toml")
        self.listed = path / "listed.json"
        self.ledger_path = self.state / poll_stalled.NAME
        for name in ("lead", "birch"):
            folder = self.sync.parent / "agents" / name
            folder.mkdir(parents=True)
            (folder / "agent.toml").write_text('harness="claude"\nmodel="example"\neffort="low"\n')
        self.now = NOW
        self.patch = patch
        self.table = dict(RUNNING)
        self.native: dict[str, JSON] = {}
        self.respond: Callable[[], None] = lambda: None
        self.reports = 0
        self.broken = False
        self.binding_db = store(path / "xdg-state/bellhop/bellhop.sqlite", *self.bindings())
        self.session("lead", "idle")
        self.session("birch", "idle")
        self.tasks(self.item(1))
        patch.setattr(time, "time", lambda: float(self.now))
        patch.setattr(terminal, "command", self.reporter)
        patch.setattr(stalled_probe, "processes", lambda: self.table)
        self.recipients("lead", "birch")

    def recipients(self, *names: str) -> None:
        self.sync.write_text(
            SYNC.replace('agents_dir = "."', 'agents_dir = "agents"').replace(
                '["lead"]', json.dumps(names)
            )
        )

    def bindings(self) -> tuple[Bound, ...]:
        return tuple(
            (name, "claude", name, "live", None, pid, None, STARTED)
            for name, pid in (("lead", 100), ("birch", 200))
        )

    def gone(self, name: str) -> None:
        with closing(sqlite3.connect(self.binding_db)) as db, db:
            db.execute("DELETE FROM bindings WHERE agent = ?", (name,))

    def return_lead(self) -> None:
        with closing(sqlite3.connect(self.binding_db)) as db, db:
            db.execute("INSERT INTO bindings VALUES (?,?,?,?,?,?,?,?)", self.bindings()[0])

    def session(self, name: str, phase: str, age: int = HOUR, **extra: object) -> None:
        self.native[name] = (
            record(
                "claude",
                name,
                phase=phase,
                observedAt=stamp(self.now - age),
                running=True,
                remoteHost=None,
                process={"pid": 100 if name == "lead" else 200, "startedAt": STARTED},
            )
            | extra
        )

    def reporter(
        self, args: Sequence[str], timeout: float = 10, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        assert args == ["hooklinesinker", "sessions", "--json"]
        self.reports += 1
        reply = envelope(*self.native.values())
        self.respond()
        return subprocess.CompletedProcess(args, int(self.broken), reply, "")

    def worker(self, number: int, phase: str, *, age: int = HOUR) -> None:
        worker = Worker(
            self.state, "pi", self.patch, task=f"task-{number}", first_process=(300 + number, BEGAN)
        )
        ready_worker(worker, self.patch)
        self.table.update(worker.table)
        self.native[worker.sid] = {
            **worker.report,
            "phase": phase,
            "observedAt": stamp(self.now - age),
            "activity": {"subagents": 0},
        }

    def item(self, number: int, age: int = HOUR, owner: str = "lead", **extra: object) -> JSON:
        return (
            task(number, state="doing", updated=stamp(self.now - age), fields={"who": owner})
            | extra
        )

    def tasks(self, *rows: object) -> None:
        self.listed.write_text(json.dumps({"schema_version": 1, "tasks": rows}))
        command = [
            sys.executable,
            "-c",
            "import sys;print(open(sys.argv[1]).read())",
            str(self.listed),
        ]
        self.work.write_text(
            f'list_command = {json.dumps(command)}\nowner_field = "who"\n'
            'in_progress_states = ["doing"]\nblocked_states = ["blocked"]\n'
        )

    def preview(self) -> int:
        return cli.main(["poll", "--config", str(self.config), "--state-dir", str(self.state)])

    def ledger(self) -> poll_stalled.Ledger:
        return poll_stalled.load(self.ledger_path)

    def service(self, recipients: frozenset[str] | None, pause: Path | None = None) -> None:
        args = _cmd_common.ClockPaths(
            self.sync.parent,
            self.sync.parent.parent,
            self.state,
            {"XDG_STATE_HOME": str(self.binding_db.parent.parent)},
        )
        self.patch.setattr(_cmd_common, "clock_paths", lambda _: args)
        self.patch.setattr(_cmd_common, "service_paths", lambda p: p)
        self.patch.setattr(
            service_policy,
            "installed_policy",
            lambda: service_policy.ClockPolicy(recipients, pause_marker=pause),
        )


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(tmp_path, monkeypatch)


def test_task_age_reaches_the_full_quiet_time(clock: Clock) -> None:
    clock.tasks(clock.item(1, HOUR - 1))
    assert (clock.run(), clock.dms) == (0, [])
    clock.now += 1
    assert clock.run() == 0
    assert [(to, text.splitlines()[1]) for to, text in clock.dms] == [
        ("lead", "- P-1: last updated 1 hour ago")
    ]


def test_session_age_reaches_the_full_quiet_time(clock: Clock) -> None:
    clock.session("lead", "idle", HOUR - 1)
    assert (clock.run(), clock.dms) == (0, [])
    clock.now += 1
    assert clock.run() == 0
    assert len(clock.dms) == 1


@pytest.mark.parametrize(("other", "count"), [("anthropic", 1), ("router", 0)])
def test_a_session_counts_on_any_harness_of_its_agent(clock: Clock, other: str, count: int) -> None:
    (clock.sync.parent / "agents/lead/agent.toml").write_text(
        'harness="codex"\nmodel="example"\neffort="low"\n'
    )
    strengths(
        clock.sync.parent / "agents", light=f"openai example low, {other} {other}/example low"
    )
    assert clock.run() == 0
    assert len(clock.dms) == count


@pytest.mark.parametrize("phase", ["working", "compacting", "permission", "unknown"])
def test_only_idle_or_proven_absence_qualifies(clock: Clock, phase: str) -> None:
    clock.session("lead", phase, HOUR * 2)
    assert (clock.run(), clock.dms) == (0, [])


@pytest.mark.parametrize(
    "extra",
    [
        {"observedAt": None},
        {"running": False},
        {"process": {"pid": 200, "startedAt": STARTED}},
    ],
)
def test_bound_session_needs_verifiable_current_idle_state(
    clock: Clock, extra: dict[str, object]
) -> None:
    clock.native["lead"].update(extra)
    assert (clock.run(), clock.dms) == (0, [])


def test_only_in_progress_tasks_with_a_managed_owner_and_valid_update_qualify(clock: Clock) -> None:
    clock.tasks(
        clock.item(1, state="blocked"),
        clock.item(2, state="ready"),
        clock.item(3, owner="extra"),
        clock.item(4, fields={}),
        clock.item(5, updated="yesterday"),
        clock.item(6, age=-1),
        clock.item(7),
    )
    assert clock.run() == 0
    assert [text.splitlines()[1:-1] for _, text in clock.dms] == [
        ["- P-7: last updated 1 hour ago"]
    ]


def test_absence_ages_from_first_observation_and_survives_unknown(clock: Clock) -> None:
    clock.gone("lead")
    assert (clock.run(), clock.ledger().absent) == (0, {"lead": NOW})
    clock.now += HOUR - 1
    assert (clock.run(), clock.dms) == (0, [])
    clock.now += 1
    clock.broken = True
    assert (clock.run(), clock.dms, clock.ledger().absent) == (0, [], {"lead": NOW})
    clock.broken = False
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_an_unresolved_start_preserves_absence_but_holds_the_send(clock: Clock) -> None:
    clock.gone("lead")
    assert clock.run() == 0
    clock.now += HOUR
    clock.return_lead()
    with closing(sqlite3.connect(clock.binding_db)) as db, db:
        db.execute("UPDATE bindings SET state='starting' WHERE agent='lead'")
    assert (clock.run(), clock.dms, clock.ledger().absent) == (0, [], {"lead": NOW})
    clock.gone("lead")
    assert clock.run() == 0
    assert len(clock.dms) == 1


@pytest.mark.parametrize("phase", ["working", "unknown"])
def test_an_observed_session_clears_the_absence_clock(clock: Clock, phase: str) -> None:
    clock.gone("lead")
    assert clock.run() == 0
    clock.now += HOUR
    clock.return_lead()
    clock.session("lead", phase, age=0)
    assert (clock.run(), clock.dms, clock.ledger().absent) == (0, [], {})
    clock.gone("lead")
    clock.now += 1
    assert (clock.run(), clock.dms, clock.ledger().absent) == (0, [], {"lead": clock.now})


@pytest.mark.parametrize(("phase", "count"), [("idle", 1), ("working", 0), ("unknown", 0)])
def test_a_worker_keeps_its_owner_out_unless_it_is_proven_long_idle(
    clock: Clock, phase: str, count: int
) -> None:
    clock.worker(1, "idle")
    clock.worker(2, phase)
    assert clock.run() == 0
    assert len(clock.dms) == count


@pytest.mark.parametrize("worker", [False, True], ids=["owner", "worker"])
@pytest.mark.parametrize(
    ("activity", "count"),
    [
        ({"phase": "working"}, 0),
        ({"phase": "unknown"}, 0),
        ({"running": None}, 0),
        ({"remoteHost": "agent@old-host"}, 0),
        ({"observedAt": stamp(NOW - HOUR + 1)}, 0),
        ({"phase": "idle"}, 1),
        ({"running": False, "phase": "working"}, 1),
        ({"process": {"pid": 9999, "startedAt": STARTED}, "phase": "working"}, 1),
    ],
    ids=[
        "working",
        "unknown-phase",
        "unknown-running",
        "unverified-host",
        "recently-idle",
        "old-idle",
        "stopped",
        "other-process",
    ],
)
def test_second_conversation_of_same_process_must_also_be_quiet(
    clock: Clock, worker: bool, activity: JSON, count: int
) -> None:
    native = clock.native["lead"]
    if worker:
        clock.worker(1, "idle")
        native = next(row for row in clock.native.values() if row["agent"] == "pi")
    clock.native["other"] = {**native, "session": {"id": "other"}, **activity}
    assert clock.run() == 0
    assert [target for target, _ in clock.dms] == ["lead"] * count


def test_a_recently_idle_worker_holds_its_owner_until_quiet_time(clock: Clock) -> None:
    clock.worker(1, "idle", age=HOUR - 1)
    assert (clock.run(), clock.dms) == (0, [])
    clock.now += 1
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_owner_with_native_subagents_is_not_quiet(clock: Clock) -> None:
    clock.session("lead", "idle", activity={"subagents": 1})
    assert (clock.run(), clock.dms) == (0, [])


def test_unresolved_worker_start_stays_unknown_past_readiness_deadline(clock: Clock) -> None:
    begun(clock.state, "still-unverified", deadline=clock.now - 1)
    assert (clock.run(), clock.dms) == (0, [])


def test_missing_worker_activity_holds_the_send(clock: Clock) -> None:
    clock.worker(1, "idle")
    worker = next(row for row in clock.native.values() if row["agent"] == "pi")
    del worker["activity"]
    assert (clock.run(), clock.dms) == (0, [])


def test_conflicting_private_metadata_withholds_only_that_task(clock: Clock) -> None:
    clock.tasks(clock.item(1), clock.item(1, key=" P-1 "), clock.item(2))
    assert clock.run() == 0
    assert [text.splitlines()[1:-1] for _, text in clock.dms] == [
        ["- P-2: last updated 1 hour ago"]
    ]


def test_duplicate_task_keys_for_one_owner_are_not_asked_about(clock: Clock) -> None:
    clock.tasks(clock.item(1), clock.item(2, key="P-1"), clock.item(3))
    assert clock.run() == 0
    assert [text.splitlines()[1:-1] for _, text in clock.dms] == [
        ["- P-3: last updated 1 hour ago"]
    ]


def test_preview_matches_bounded_oldest_first_dm_and_history(clock: Clock, capsys: Capture) -> None:
    clock.tasks(
        *(clock.item(i, i * HOUR) for i in range(1, 17)), clock.item(99, 99 * HOUR, key=" P-99 ")
    )
    assert clock.preview() == 0
    [event] = lines(capsys)
    assert (event["kind"], event["to"], clock.ledger_path.exists(), clock.dms) == (
        poll_stalled.KIND,
        ["lead"],
        False,
        [],
    )
    assert clock.run() == 0
    [(to, text)] = clock.dms
    assert (to, text) == ("lead", event["text"])
    assert text.splitlines()[1:-1] == [
        *(f"- P-{i}: last updated {i} hours ago" for i in range(16, 1, -1)),
        "1 more follow with the next run.",
    ]
    assert "Task 16" not in clock.ledger_path.read_text()
    triggers = event["triggers"]
    assert isinstance(triggers, list) and len(set(triggers)) == 15
    for number, trigger in zip(range(16, 1, -1), triggers, strict=True):
        capsys.readouterr()
        assert cli.main(["trace", trigger, "--state-dir", str(clock.state)]) == 0
        trace = json.loads(capsys.readouterr().out)
        assert trace["trigger"]["target"] == "lead"
        assert [(a["outcome"], a["finding"], a["task"]) for a in trace["actions"]] == [
            ("sent", poll_stalled.KIND, f"P-{number}")
        ]
    assert clock.run() == 0
    assert [text.splitlines()[1] for _, text in clock.dms] == [
        "- P-16: last updated 16 hours ago",
        "- P-1: last updated 1 hour ago",
    ]


def test_two_owners_get_separate_batches(clock: Clock) -> None:
    clock.tasks(
        clock.item(4, age=2 * HOUR, owner="birch"), clock.item(3), clock.item(2, age=3 * HOUR)
    )
    assert clock.run() == 0
    assert [(to, text.splitlines()[1:-1]) for to, text in clock.dms] == [
        ("lead", ["- P-2: last updated 3 hours ago", "- P-3: last updated 1 hour ago"]),
        ("birch", ["- P-4: last updated 2 hours ago"]),
    ]


def test_session_activity_does_not_rearm_told_task(clock: Clock) -> None:
    assert clock.run() == 0
    clock.session("lead", "working", 0)
    assert clock.run() == 0
    clock.session("lead", "idle", 0)
    clock.now += 8 * HOUR
    assert [clock.run(), clock.run()] == [0, 0]
    assert len(clock.dms) == 1


def test_a_task_update_and_a_new_owner_each_rearm(clock: Clock) -> None:
    assert clock.run() == 0
    clock.now += HOUR
    clock.tasks(clock.item(1))
    assert clock.run() == 0
    clock.tasks(clock.item(1, owner="birch"))
    assert [clock.run(), clock.run()] == [0, 0]
    assert [target for target, _ in clock.dms] == ["lead", "lead", "birch"]


def test_fractional_task_update_is_a_new_revision(clock: Clock) -> None:
    clock.now += 2
    second = stamp(clock.now - HOUR - 1).removesuffix("Z")
    clock.tasks(clock.item(1, updated=second + ".100Z"))
    assert clock.run() == 0
    clock.tasks(clock.item(1, updated=second + ".900Z"))
    assert [clock.run(), clock.run()] == [0, 0]
    assert len(clock.dms) == 2


def test_failed_read_keeps_marks_but_closed_and_absent_tasks_are_forgotten(clock: Clock) -> None:
    assert clock.run() == 0
    [mark] = clock.ledger().marks.values()
    clock.listed.write_text("broken list")
    assert clock.run() == 1
    assert list(clock.ledger().marks.values()) == [mark]
    clock.tasks(clock.item(1, updated="unreadable"))
    assert clock.run() == 0
    assert list(clock.ledger().marks.values()) == [mark]
    clock.tasks(clock.item(1))
    assert clock.run() == 0
    assert len(clock.dms) == 1
    clock.tasks(clock.item(1, state="closed"))
    assert (clock.run(), clock.ledger().marks) == (0, {})
    clock.tasks(clock.item(2))
    assert clock.run() == 0
    clock.tasks()
    assert (clock.run(), clock.ledger().marks, len(clock.dms)) == (0, {}, 2)


@pytest.mark.parametrize("change", ["task", "session"])
def test_withdrawn_before_send_when_evidence_moves(
    clock: Clock, capsys: Capture, change: str
) -> None:
    def moved() -> None:
        if clock.reports == 1:
            if change == "task":
                clock.tasks(clock.item(1, state="blocked"))
            else:
                clock.session("lead", "working", 0)

    clock.respond = moved
    assert (clock.run(), clock.reports, clock.dms) == (0, 2, [])
    [withdrawn] = [row for row in lines(capsys) if row["status"] == "withdrawn"]
    assert (withdrawn["kind"], withdrawn["task"]) == (poll_stalled.KIND, "P-1")


@pytest.mark.parametrize("change", ["binding", "dispatch"])
def test_snapshot_that_changes_during_confirmation_cannot_authorize(
    clock: Clock, change: str
) -> None:
    def move() -> None:
        if clock.reports == 2:
            if change == "binding":
                clock.gone("lead")
            else:
                clock.worker(1, "working")

    clock.respond = move
    assert (clock.run(), clock.reports, clock.dms) == (0, 2, [])


def test_binding_changed_at_final_gate_holds_the_send(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _cmd_poll_rounds.poll_send_gate

    def moved(
        delivery: _cmd_common.PollDelivery, target: str | None, allowed: frozenset[str]
    ) -> str | None:
        if clock.reports == 2:
            clock.gone("lead")
        return gate(delivery, target, allowed)

    monkeypatch.setattr(_cmd_poll_rounds, "poll_send_gate", moved)
    assert (clock.run(), clock.reports, clock.dms) == (0, 2, [])


@pytest.mark.parametrize("changed_rule", [None, "quiet_hours = 2\n"])
def test_rule_changed_at_final_gate_holds_the_send(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, changed_rule: str | None
) -> None:
    gate = _cmd_poll_rounds.poll_send_gate

    def moved(
        delivery: _cmd_common.PollDelivery, target: str | None, allowed: frozenset[str]
    ) -> str | None:
        if clock.reports == 2:
            if changed_rule is None:
                clock.switch.unlink()
            else:
                clock.switch.write_text(changed_rule)
        return gate(delivery, target, allowed)

    monkeypatch.setattr(_cmd_poll_rounds, "poll_send_gate", moved)
    assert (clock.run(), clock.reports, clock.dms) == (0, 2, [])


def test_durable_mark_survives_one_settlement_write_failure(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    save = poll_stalled.save
    failed = False

    def interrupted(path: Path, ledger: poll_stalled.Ledger, format_: poll_stalled.Format) -> None:
        nonlocal failed
        if ledger.marks and not failed:
            failed = True
            raise OSError("fixture write interrupted")
        save(path, ledger, format_)

    monkeypatch.setattr(poll_stalled, "save", interrupted)
    assert [clock.run(), clock.run()] == [0, 0]
    [mark] = clock.ledger().marks.values()
    assert (failed, mark.reason, len(clock.dms)) == (True, poll_stalled.TOLD, 1)


def test_undelivered_is_retried_and_not_told_until_receipt(clock: Clock) -> None:
    clock.refuse = ServiceError("fixture delivery failed")
    assert clock.run() == 0
    assert [n.tries for n in clock.ledger().pending] == [1]
    assert clock.ledger().marks == {}
    clock.refuse = None
    clock.wake, clock.handed = "pending", "bh_0123456789ab"
    assert [clock.run(), clock.run()] == [0, 0]
    assert (len(clock.dms), clock.ledger().marks) == (1, {})
    clock.now += HOUR
    clock.receipts[0]["ping_state"] = "confirmed"
    assert [clock.run(), clock.run()] == [0, 0]
    [mark] = clock.ledger().marks.values()
    assert (mark.reason, mark.at, len(clock.dms)) == (poll_stalled.TOLD, clock.now, 1)


def test_receipts_for_two_revisions_can_settle_in_the_same_poll(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: dict[str, JSON] = {}

    def board(_services: Services, *args: str) -> JSON:
        if args[0] == "receipts":
            return {"receipts": [received[args[1]]]}
        written = f"cb_{len(received):012x}"
        clock.dms.append((args[1], args[2]))
        received[written] = {
            "recipient": args[1],
            "ping_state": "pending",
            "bellhop_id": "bh_0123456789ab",
        }
        return {"message": {"id": written, "receipts": [received[written]]}}

    monkeypatch.setattr(Services, "board", board)
    assert clock.run() == 0
    clock.now += HOUR
    clock.tasks(clock.item(1))
    assert clock.run() == 0
    assert (len(clock.dms), len(clock.ledger().pending)) == (2, 2)
    for receipt in received.values():
        receipt["ping_state"] = "confirmed"
    assert [clock.run(), clock.run()] == [0, 0]
    [mark] = clock.ledger().marks.values()
    assert (len(clock.dms), mark.reason, clock.ledger().pending) == (2, poll_stalled.TOLD, ())


def test_third_failure_marks_exhausted_until_task_changes(clock: Clock) -> None:
    clock.refuse = ServiceError("fixture delivery failed")
    assert [clock.run(), clock.run(), clock.run()] == [0, 0, 1]
    [mark] = clock.ledger().marks.values()
    assert (mark.reason, mark.at) == (poll_stalled.EXHAUSTED, clock.now)
    clock.refuse = None
    clock.now += 24 * HOUR
    assert (clock.run(), clock.dms) == (0, [])
    clock.tasks(clock.item(1))
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_outside_sync_recipients_marks_without_a_send(clock: Clock) -> None:
    clock.recipients("birch")
    assert (clock.run(), clock.dms, clock.reports) == (0, [], 1)
    [mark] = clock.ledger().marks.values()
    assert (mark.reason, mark.at) == (poll_stalled.OUTSIDE, clock.now)
    clock.now += HOUR
    assert clock.run() == 0
    assert list(clock.ledger().marks.values()) == [mark]


def test_service_policy_excludes_recipient(clock: Clock) -> None:
    clock.service(frozenset({"birch"}))
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert (clock.dms, clock.reports) == ([], 1)


def test_pause_arriving_during_confirmation_holds_the_send(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "paused"
    clock.service(frozenset({"lead"}), marker)
    monkeypatch.setattr(service_policy, "require_protected_directory", lambda *_: None)
    clock.respond = lambda: marker.touch() if clock.reports == 2 else None
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert (clock.dms, clock.reports) == ([], 2)


def test_restart_window_holds_the_send(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, capsys: Capture
) -> None:
    near = time.localtime(clock.now)
    job = Job("lead", "restart", Cron.parse(f"{near.tm_min} {near.tm_hour} * * *"))
    monkeypatch.setattr(_cmd_common, "scheduled", lambda _: [job])
    assert (clock.run(), clock.dms) == (0, [])
    assert "restart-window" in [row["status"] for row in lines(capsys)]


@pytest.mark.parametrize("missing", [True, False])
def test_unreadable_work_input_is_one_error_after_ordinary_poll(
    clock: Clock, capsys: Capture, missing: bool
) -> None:
    if missing:
        clock.work.unlink()
    else:
        original = clock.work.read_text()
        clock.work.write_text(
            original.replace(
                original.splitlines()[0],
                f'list_command = [{json.dumps(sys.executable)}, "-c", "raise SystemExit(4)"]',
            )
        )
    assert (clock.run(), clock.dms, clock.reports) == (1, [], 0)
    seen = lines(capsys)
    assert seen[-1]["error"] == "work.toml: the task list could not be read"
    assert [row["status"] for row in seen if row["status"] == _cmd_poll_rounds.STALLED_ERROR] == [
        _cmd_poll_rounds.STALLED_ERROR
    ]
    assert clock.memory().repos
    assert cli.main(["log", "--json", "--state-dir", str(clock.state)]) == 0
    [recorded] = [
        row
        for row in json.loads(capsys.readouterr().out)["entries"]
        if row["outcome"] == _cmd_poll_rounds.STALLED_ERROR
    ]
    assert recorded["outcome_class"] == "error"


def test_no_rule_does_not_read_work_probe_or_ledger(clock: Clock, capsys: Capture) -> None:
    clock.switch.unlink()
    clock.work.unlink()
    clock.state.mkdir(parents=True)
    clock.ledger_path.write_text("corrupt ledger")
    assert [clock.preview(), clock.run()] == [0, 0]
    assert (clock.reports, clock.dms, clock.ledger_path.read_text()) == (0, [], "corrupt ledger")
    assert all(row.get("kind") != poll_stalled.KIND for row in lines(capsys))


def test_unreadable_or_oversized_ledger_is_not_rewritten(
    clock: Clock, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.state.mkdir(parents=True)
    clock.ledger_path.write_text("invalid ledger")
    assert (clock.run(), clock.ledger_path.read_text(), clock.dms) == (1, "invalid ledger", [])
    clock.ledger_path.unlink()
    monkeypatch.setattr(poll_stalled, "LIMIT", 80)
    assert (clock.run(), clock.ledger_path.exists(), clock.dms) == (1, False, [])
    assert (
        len([line for line in lines(capsys) if line["status"] == _cmd_poll_rounds.STALLED_ERROR])
        == 2
    )


def test_ledger_reserves_room_for_a_receipt_before_posting(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    near = Job("lead", "restart", Cron.parse("* * * * *"))
    monkeypatch.setattr(_cmd_common, "scheduled", lambda _: [near])
    assert (clock.run(), clock.dms) == (0, [])
    size_without_receipt = clock.ledger_path.stat().st_size
    clock.ledger_path.unlink()
    monkeypatch.setattr(_cmd_common, "scheduled", lambda _: [])
    monkeypatch.setattr(poll_stalled, "LIMIT", size_without_receipt)
    assert (clock.run(), clock.dms, clock.ledger_path.exists()) == (1, [], False)


def test_alternate_poll_still_reads_work_beside_sync_config(clock: Clock, tmp_path: Path) -> None:
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    clock.config = clock.config.rename(elsewhere / clock.config.name)
    clock.switch.rename(elsewhere / clock.switch.name)
    (elsewhere / clock.work.name).write_text("not a work config")
    assert clock.run() == 0
    assert [to for to, _ in clock.dms] == ["lead"]


def test_a_late_round_keeps_budget_and_does_not_touch_the_task_source(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.work.unlink()
    monkeypatch.setattr(stalled_probe, "READ_SECONDS", 1_000)
    assert (clock.run(), clock.reports, clock.dms) == (0, 0, [])
    assert clock.memory().repos


@pytest.mark.parametrize("run", ["person", "limited", "no-admin-list"])
@pytest.mark.parametrize("listed", ["lead", "birch"])
def test_stalled_tasks_follow_the_installed_list_not_the_config_key(
    clock: Clock,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    run: str,
    listed: str,
) -> None:
    service = run != "person"
    clock.recipients("birch" if listed == "lead" else "lead")
    install_list(clock.sync.parent, tmp_path, listed)
    if service:
        clock.service(None if run == "no-admin-list" else frozenset({"lead", "birch"}))
    told = ["lead"] if listed == "lead" else []
    assert (cli.main(["poll", "--as-clock"]) if service else clock.preview()) == 0
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["to"][0] for e in shown if e.get("kind") == poll_stalled.KIND] == told
    assert (cli.main(["poll", "--as-clock", "--apply"]) if service else clock.run()) == 0
    assert [to for to, _ in clock.dms] == told


def test_a_list_changed_while_tasks_are_read_marks_nothing(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = install_list(clock.sync.parent, tmp_path, "lead")
    observe = stalled_probe.observe

    def change(*args: Any) -> object:
        path.write_text('clock_recipients = ["lead", "birch"]\n')
        return observe(*args)

    monkeypatch.setattr(stalled_probe, "observe", change)
    assert (clock.run(), clock.dms) == (0, [])


def test_without_an_admin_list_a_list_removed_while_tasks_are_read_marks_nothing(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.recipients("lead")
    path = install_list(clock.sync.parent, tmp_path, "lead")
    clock.service(None)
    observe = stalled_probe.observe

    def remove(*args: Any) -> object:
        path.unlink(missing_ok=True)
        return observe(*args)

    monkeypatch.setattr(stalled_probe, "observe", remove)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 1
    assert clock.dms == []
    assert not clock.ledger_path.exists()
