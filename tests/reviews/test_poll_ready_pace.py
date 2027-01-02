import hashlib
import time
from pathlib import Path

import pytest

from reviews.test_poll_ready import absent, ledger
from reviews.test_poll_send import lines
from reviews.test_poll_stalled import Clock
from slimemold import cli
from slimemold.commands import common, poll_rounds
from slimemold.config import service_policy
from slimemold.providers import pace, pace_config, provider_record, provider_started
from slimemold.reviews import poll_ready, poll_stalled
from slimemold.scheduler.clock_io import ServiceError
from slimemold.scheduler.schedule import Cron, Job

PACE_TOML = """\
zone = "UTC"
day_start = "00:00"
max_age_minutes = 60

[subscriptions.alpha]
provider = "vendor-a"
account = "acct-a"
weekly = "week"
slow = 0
stop = -14

[subscriptions.beta]
provider = "vendor-b"
account = "acct-b"
weekly = "week"
slow = 0
stop = -14
"""

DEFAULT_PACE_SECTION = """\
[pace]
slow = ["high", "max"]
stop = ["max"]
"""


def write_pace_config(clock: Clock, text: str = PACE_TOML) -> Path:
    path = clock.sync.with_name(pace_config.CONFIG)
    path.write_text(text)
    return path


def write_pace_state(
    clock: Clock,
    *,
    entries: dict[str, pace.Entry] | None = None,
    pins: dict[str, pace.Pin] | None = None,
) -> None:
    pace.save(clock.state, pace.State(entries or {}, pins or {}))


def write_assignments(
    clock: Clock,
    history: dict[str, list[tuple[int, str | None]]],
) -> None:
    provider_started.save(clock.sync.parent, history)


def enable_pace(clock: Clock, section: str = DEFAULT_PACE_SECTION) -> None:
    base = clock.switch.read_text().split("[pace]")[0]
    clock.switch.write_text(base.rstrip() + "\n\n" + section)


def sub_entry(
    settings: pace_config.Settings,
    name: str,
    *,
    used: float,
    fetched_at: int,
    resets_at: int,
) -> pace.Entry:
    sub = settings.subscriptions[name]
    return pace.Entry(
        pace.source(sub),
        figures=(pace.Figure(used, resets_at, fetched_at, None),),
        level="stop",
    )


@pytest.fixture
def paced_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Clock:
    world = Clock(tmp_path, monkeypatch)
    world.switch.unlink()
    world.switch = world.config.with_name(poll_ready.CONFIG)
    world.switch.write_text(
        world.work.read_text().split("in_progress_states")[0] + "absent_minutes = 2\n"
    )
    world.work.unlink()
    world.ledger_path = world.state / poll_ready.NAME
    write_pace_config(world)
    write_assignments(
        world,
        {
            "lead": [(world.now - 300, None), (world.now - 295, "alpha")],
            "birch": [(world.now - 300, None), (world.now - 295, "beta")],
        },
    )
    return world


def test_reproduce_old_default_off_stop_marks_and_leaves_no_wake_on_ok(
    paced_clock: Clock,
) -> None:
    clock = paced_clock
    clock.tasks(clock.item(1, priority="normal"))
    write_pace_state(clock, pins={"alpha": pace.Pin("stop", clock.now + 3600)})
    absent(clock)
    assert clock.run() == 0
    assert len(clock.dms) == 1
    assert [m.reason for m in ledger(clock).marks.values()] == [poll_stalled.TOLD]
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_opt_in_stop_holds_without_mark_or_attempt_then_wakes_once_on_ok(
    paced_clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(clock.item(1, priority="normal"))
    write_pace_state(clock, pins={"alpha": pace.Pin("stop", clock.now + 3600)})
    absent(clock)
    assert clock.preview() == 0
    assert [row for row in lines(capsys) if row.get("kind") == poll_ready.KIND] == []
    assert clock.run() == 0
    saved = ledger(clock)
    assert clock.dms == []
    assert saved.marks == {}
    assert saved.pending == ()
    assert "lead" in saved.absent
    absent_since = saved.absent["lead"]

    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    assert clock.preview() == 0
    [preview] = [row for row in lines(capsys) if row.get("kind") == poll_ready.KIND]
    assert preview["to"] == ["lead"]
    assert preview["text"] == "From the clock: these tasks are ready for you to start.\n- P-1"
    assert clock.run() == 0
    assert clock.dms == [("lead", "From the clock: these tasks are ready for you to start.\n- P-1")]
    assert ledger(clock).absent["lead"] == absent_since
    assert [m.reason for m in ledger(clock).marks.values()] == [poll_stalled.TOLD]
    assert clock.run() == 0
    assert len(clock.dms) == 1


@pytest.mark.parametrize(
    "intervention",
    ["owner-changed", "unlisted", "started", "config-removed", "paused", "restart", "recipient"],
)
def test_no_stale_wake_when_conditions_change_before_pace_clears(
    paced_clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    intervention: str,
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(clock.item(1, priority="normal"))
    write_pace_state(clock, pins={"alpha": pace.Pin("stop", clock.now + 3600)})
    absent(clock)
    assert clock.run() == 0
    assert clock.dms == []

    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    if intervention == "owner-changed":
        clock.tasks(clock.item(1, owner="birch", priority="normal"))
    elif intervention == "unlisted":
        clock.tasks()
    elif intervention == "started":
        clock.return_lead()
    elif intervention == "config-removed":
        clock.switch.unlink()
    elif intervention == "paused":
        marker = tmp_path / "paused"
        marker.touch()
        monkeypatch.setattr(service_policy, "require_protected_directory", lambda *_: None)
        clock.service(frozenset({"lead"}), marker)
        assert cli.main(["poll", "--as-clock", "--apply"]) == 0
        assert clock.dms == []
        return
    elif intervention == "restart":
        near = time.localtime(clock.now)
        job = Job("lead", "restart", Cron.parse(f"{near.tm_min} {near.tm_hour} * * *"))
        monkeypatch.setattr(common, "scheduled", lambda _: [job])
    elif intervention == "recipient":
        clock.recipients("birch")

    assert clock.run() == 0
    assert clock.dms == []
    assert ledger(clock).marks == {}


def test_mixed_priority_batch_never_hitchhikes(
    paced_clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(
        clock.item(1, priority="normal"),
        clock.item(2, priority="high"),
        clock.item(3, priority="max"),
    )
    write_pace_state(clock, pins={"alpha": pace.Pin("stop", clock.now + 3600)})
    absent(clock)

    assert clock.preview() == 0
    [p_stop] = [row for row in lines(capsys) if row.get("kind") == poll_ready.KIND]
    assert p_stop["text"] == "From the clock: these tasks are ready for you to start.\n- P-3"
    assert clock.run() == 0
    assert [text.splitlines()[1:] for _, text in clock.dms] == [["- P-3"]]
    capsys.readouterr()

    write_pace_state(clock, pins={"alpha": pace.Pin("slow", clock.now + 3600)})
    assert clock.preview() == 0
    [p_slow] = [
        row
        for row in lines(capsys)
        if row.get("status") == "preview" and row.get("kind") == poll_ready.KIND
    ]
    assert p_slow["text"] == "From the clock: these tasks are ready for you to start.\n- P-2"
    assert clock.run() == 0
    assert [text.splitlines()[1:] for _, text in clock.dms] == [["- P-3"], ["- P-2"]]

    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    assert clock.run() == 0
    assert [text.splitlines()[1:] for _, text in clock.dms] == [["- P-3"], ["- P-2"], ["- P-1"]]
    assert clock.run() == 0
    assert len(clock.dms) == 3


def test_custom_priority_field_and_ok_list_and_missing_priority(paced_clock: Clock) -> None:
    clock = paced_clock
    enable_pace(
        clock,
        '[pace]\npriority_field = "tier"\nok = ["p2", "p1"]\nslow = ["p1"]\nstop = []\n',
    )
    clock.tasks(
        clock.item(1, tier="p3"),
        clock.item(2, tier="p2"),
        clock.item(3),
    )
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    absent(clock)
    assert clock.run() == 0
    assert [text.splitlines()[1:] for _, text in clock.dms] == [["- P-2"]]


def test_switch_to_eligible_provider_and_switch_to_paced_provider_before_send(
    paced_clock: Clock,
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(clock.item(1, priority="normal"))
    write_pace_state(
        clock,
        pins={
            "alpha": pace.Pin("stop", clock.now + 3600),
            "beta": pace.Pin("ok", clock.now + 3600),
        },
    )
    absent(clock)
    assert clock.run() == 0
    assert clock.dms == []

    # Switch rendered assignment from paced alpha to eligible beta (agent.toml still claude).
    write_assignments(
        clock,
        {
            "lead": [
                (clock.now - 300, None),
                (clock.now - 295, "alpha"),
                (clock.now - 10, None),
                (clock.now - 5, "beta"),
            ]
        },
    )
    # Switch back to paced alpha right before the pre-send refresh.
    reports = clock.reports

    def flip_to_paced() -> None:
        if clock.reports == reports + 2:
            write_assignments(
                clock,
                {
                    "lead": [
                        (clock.now - 300, None),
                        (clock.now - 295, "alpha"),
                        (clock.now - 10, None),
                        (clock.now - 5, "beta"),
                        (clock.now, None),
                        (clock.now, "alpha"),
                    ]
                },
            )

    clock.respond = flip_to_paced
    assert clock.run() == 0
    assert clock.dms == []
    assert ledger(clock).marks == {}
    assert ledger(clock).pending == ()

    # Now switch back to eligible beta stably and wake once.
    clock.respond = lambda: None
    write_assignments(
        clock,
        {
            "lead": [
                (clock.now - 300, None),
                (clock.now - 295, "alpha"),
                (clock.now - 5, "beta"),
            ]
        },
    )
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_known_stale_missing_and_pinned_standings(paced_clock: Clock) -> None:
    clock = paced_clock
    enable_pace(clock)
    pace_settings = pace_config.load_settings(clock.sync.with_name(pace_config.CONFIG))
    assert pace_settings is not None
    absent(clock)

    # 1. Missing pace.json -> unknown standing -> allowed.
    clock.tasks(clock.item(1, priority="normal"))
    assert clock.run() == 0
    assert len(clock.dms) == 1

    # 2. Fresh known stop sample -> restricted.
    clock.tasks(clock.item(2, priority="normal"))
    resets = clock.now + 3 * 86400
    write_pace_state(
        clock,
        entries={
            "alpha": sub_entry(
                pace_settings,
                "alpha",
                used=95.0,
                fetched_at=clock.now - 60,
                resets_at=resets,
            )
        },
    )
    assert clock.run() == 0
    assert len(clock.dms) == 1

    # 3. Stale sample (> max_age_minutes=60) with no pin -> unknown -> allowed.
    write_pace_state(
        clock,
        entries={
            "alpha": sub_entry(
                pace_settings,
                "alpha",
                used=95.0,
                fetched_at=clock.now - 7200,
                resets_at=resets,
            )
        },
    )
    assert clock.run() == 0
    assert len(clock.dms) == 2

    # 4. Stale sample WITH active stop pin -> restricted until pin expires.
    clock.tasks(clock.item(3, priority="normal"))
    write_pace_state(
        clock,
        entries={
            "alpha": sub_entry(
                pace_settings,
                "alpha",
                used=95.0,
                fetched_at=clock.now - 7200,
                resets_at=resets,
            )
        },
        pins={"alpha": pace.Pin("stop", clock.now + 60)},
    )
    assert clock.run() == 0
    assert len(clock.dms) == 2

    clock.now += 61
    assert clock.run() == 0
    assert len(clock.dms) == 3


def test_unmanaged_route_allowed_while_changing_or_missing_assignment_reports_error(
    paced_clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(
        clock.item(1, owner="lead", priority="normal"),
        clock.item(2, owner="birch", priority="normal"),
    )
    write_pace_state(
        clock,
        pins={
            "alpha": pace.Pin("stop", clock.now + 3600),
            "beta": pace.Pin("stop", clock.now + 3600),
        },
    )
    clock.gone("birch")
    absent(clock)

    # birch is on an intentional unmanaged provider ("local", not in pace.toml).
    # lead's route is currently changing (latest entry is None, not in provider-out waiting).
    write_assignments(
        clock,
        {
            "lead": [(clock.now - 300, "alpha"), (clock.now - 1, None)],
            "birch": [(clock.now - 300, "local")],
        },
    )
    assert clock.preview() == 1
    out = lines(capsys)
    assert [
        row["to"]
        for row in out
        if row.get("status") == "preview" and row.get("kind") == poll_ready.KIND
    ] == [["birch"]]
    assert any(
        row.get("status") == "ready-task-error" and row.get("target") == "lead" for row in out
    )

    assert clock.run() == 1
    assert [(to, text.splitlines()[1:]) for to, text in clock.dms] == [("birch", ["- P-2"])]
    assert all(not key.endswith(".lead") for key in ledger(clock).marks)

    # When lead IS in provider-out waiting, (since, None) holds silently without error.
    provider_record.save(
        clock.sync.parent,
        provider_record.Record(
            out={"alpha": provider_record.Outage(clock.now + 3600, clock.now - 10, "test")},
            waiting={"lead": ["alpha"]},
        ),
    )
    assert clock.preview() == 0
    assert clock.run() == 0
    assert len(clock.dms) == 1

    # Missing assignment file reports ready-task-error without spending mark.
    (clock.sync.parent / provider_started.NAME).unlink()
    provider_record.save(clock.sync.parent, provider_record.Record())
    assert clock.run() == 1
    assert any(
        row.get("status") == "ready-task-error" and row.get("target") == "lead"
        for row in lines(capsys)
    )
    assert len(clock.dms) == 1


@pytest.mark.parametrize("broken", ["missing-pace-toml", "corrupt-pace-json", "corrupt-engines"])
def test_config_or_state_errors_report_without_forgetting_marks(
    paced_clock: Clock, capsys: pytest.CaptureFixture[str], broken: str
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(clock.item(1, priority="max"))
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    absent(clock)
    assert clock.run() == 0
    assert len(clock.dms) == 1
    before = clock.ledger_path.read_bytes()

    clock.tasks(clock.item(1, priority="max"), clock.item(2, priority="normal"))
    if broken == "missing-pace-toml":
        clock.sync.with_name(pace_config.CONFIG).unlink()
    elif broken == "corrupt-pace-json":
        (clock.state / pace.NAME).write_text("{corrupt")
        (clock.state / pace.NAME).chmod(0o600)
    elif broken == "corrupt-engines":
        (clock.sync.parent / provider_started.NAME).write_text("{corrupt")
        (clock.sync.parent / provider_started.NAME).chmod(0o600)

    assert clock.preview() == 1
    assert any(row.get("status") == "ready-task-error" for row in lines(capsys))
    assert clock.run() == 1
    assert any(row.get("status") == "ready-task-error" for row in lines(capsys))
    assert clock.ledger_path.read_bytes() == before
    assert len(clock.dms) == 1


def test_v1_ledger_compatibility_and_receipt_reconciliation_while_paced(
    paced_clock: Clock,
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(clock.item(1, priority="normal"), clock.item(2, priority="normal"))
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    absent(clock)

    # First delivery leaves a stored Callboard receipt pending.
    clock.wake, clock.handed = "pending", "bh_0123456789ab"
    assert clock.run() == 0
    assert len(clock.dms) == 1
    assert len(ledger(clock).pending) == 2

    # Switch to stop: stored receipt IDs stay intact, and reconciling them settles without new wake.
    write_pace_state(clock, pins={"alpha": pace.Pin("stop", clock.now + 3600)})
    assert clock.run() == 0
    assert len(ledger(clock).pending) == 2
    assert len(clock.dms) == 1

    clock.receipts[0]["ping_state"] = "confirmed"
    assert clock.run() == 0
    saved = ledger(clock)
    assert saved.pending == ()
    assert len(saved.marks) == 2
    assert poll_stalled.load(clock.ledger_path, poll_ready.FORMAT) == saved.base

    # Switching back to ok must NOT re-wake for already-settled notices.
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_retry_attempt_preserved_across_pace_hold(paced_clock: Clock) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(clock.item(1, priority="normal"))
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    absent(clock)
    clock.refuse = ServiceError("transient failure")
    assert clock.run() == 0
    assert [n.tries for n in ledger(clock).pending] == [1]

    # Stop holds the retry without incrementing tries or dropping it.
    clock.refuse = None
    write_pace_state(clock, pins={"alpha": pace.Pin("stop", clock.now + 3600)})
    assert clock.run() == 0
    assert clock.dms == []
    assert [n.tries for n in ledger(clock).pending] == [1]

    # Ok resumes and delivers once.
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    assert clock.run() == 0
    assert len(clock.dms) == 1
    assert ledger(clock).pending == ()


def test_running_owner_linked_path_unaffected_by_pace(paced_clock: Clock) -> None:
    clock = paced_clock
    enable_pace(clock)
    uid = hashlib.sha256(b"u1").hexdigest()
    poll_ready.save_free(clock.state / poll_ready.FREE_NAME, frozenset(), ())
    clock.tasks(clock.item(1, uid="u1", priority="normal", depends_on=["u0"], waits=[]))
    write_pace_state(clock, pins={"alpha": pace.Pin("stop", clock.now + 3600)})
    bellhop_sends: list[tuple[str, str]] = []

    def fake_call(self: object, *args: str, timeout: float = 5) -> dict[str, object]:
        if args[:2] == ("bellhop", "send"):
            bellhop_sends.append((args[3], args[4]))
            return {
                "status": "ok",
                "message": {
                    "id": "bh_abcdef012345",
                    "target": {"kind": "session", "session_id": args[3]},
                    "key": args[args.index("--key") + 1],
                    "state": "confirmed",
                },
            }
        raise AssertionError(f"unexpected call {args}")

    clock.patch.setattr("slimemold.scheduler.clock_io.Services.call", fake_call)
    assert clock.run() == 0
    assert len(bellhop_sends) == 1
    assert f"{uid}.lead" in ledger(clock).marks


@pytest.mark.parametrize("broken", ["missing-pace-toml", "corrupt-pace-json", "corrupt-engines"])
def test_mixed_running_and_absent_round_survives_broken_pacing_and_non_string_priority(
    paced_clock: Clock, capsys: pytest.CaptureFixture[str], broken: str
) -> None:
    clock = paced_clock
    enable_pace(clock)
    uid_running = hashlib.sha256(b"u-run").hexdigest()
    poll_ready.save_free(clock.state / poll_ready.FREE_NAME, frozenset(), ())
    clock.tasks(
        clock.item(1, uid="u-abs", owner="lead", priority="normal"),
        clock.item(2, uid="u-run", owner="birch", priority=123, depends_on=["u0"], waits=[]),
    )
    # Break pacing data BEFORE lead's absence is first recorded; birch stays running.
    if broken == "missing-pace-toml":
        clock.sync.with_name(pace_config.CONFIG).unlink()
    elif broken == "corrupt-pace-json":
        (clock.state / pace.NAME).write_text("{corrupt")
        (clock.state / pace.NAME).chmod(0o600)
    elif broken == "corrupt-engines":
        (clock.sync.parent / provider_started.NAME).write_text("{corrupt")
        (clock.sync.parent / provider_started.NAME).chmod(0o600)

    bellhop_sends: list[tuple[str, str]] = []

    def fake_call(self: object, *args: str, timeout: float = 5) -> dict[str, object]:
        if args[:2] == ("bellhop", "send"):
            bellhop_sends.append((args[3], args[4]))
            return {
                "status": "ok",
                "message": {
                    "id": "bh_abcdef012345",
                    "target": {"kind": "session", "session_id": args[3]},
                    "key": args[args.index("--key") + 1],
                    "state": "confirmed",
                },
            }
        raise AssertionError(f"unexpected call {args}")

    clock.patch.setattr("slimemold.scheduler.clock_io.Services.call", fake_call)

    # First poll with lead newly absent records lead's absence AND notifies running birch.
    clock.gone("lead")
    first_absent_at = clock.now
    assert clock.run() == 0
    assert len(bellhop_sends) == 1
    assert "P-2" in bellhop_sends[0][1]
    assert clock.dms == []
    assert ledger(clock).absent["lead"] == first_absent_at
    assert f"{uid_running}.birch" in ledger(clock).marks
    capsys.readouterr()

    # Absence ages across the broken interval; once eligible, lead's absent wake is held & diagnosed.
    clock.now += 120
    assert clock.preview() == 1
    assert any(
        row.get("status") == "ready-task-error" and row.get("target") == "lead"
        for row in lines(capsys)
    )
    assert clock.run() == 1
    assert clock.dms == []
    assert ledger(clock).absent["lead"] == first_absent_at
    assert all(not key.endswith(".lead") for key in ledger(clock).marks)

    # Recover pacing data: lead wakes immediately with no extra absence wait.
    write_pace_config(clock)
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    write_assignments(
        clock,
        {
            "lead": [(first_absent_at - 300, None), (first_absent_at - 295, "alpha")],
            "birch": [(first_absent_at - 300, None), (first_absent_at - 295, "beta")],
        },
    )
    assert clock.run() == 0
    assert clock.dms == [("lead", "From the clock: these tasks are ready for you to start.\n- P-1")]


def test_reassignment_during_final_send_gate_holds_without_mark(
    paced_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(clock.item(1, priority="normal"))
    write_pace_state(
        clock,
        pins={
            "alpha": pace.Pin("ok", clock.now + 3600),
            "beta": pace.Pin("stop", clock.now + 3600),
        },
    )
    absent(clock)

    real_gate = poll_rounds.poll_send_gate
    calls = 0

    def flip_during_final_gate(*args: object, **kwargs: object) -> str | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            with provider_started.changing(
                clock.sync.parent, {"lead": "beta"}, lambda: float(clock.now)
            ):
                pass
        return real_gate(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(poll_rounds, "poll_send_gate", flip_during_final_gate)
    assert clock.run() == 0
    assert calls == 2
    assert clock.dms == []
    assert ledger(clock).marks == {}
    assert ledger(clock).pending == ()

    # Once beta returns to ok, lead wakes once without extra absence wait.
    monkeypatch.setattr(poll_rounds, "poll_send_gate", real_gate)
    write_pace_state(
        clock,
        pins={
            "alpha": pace.Pin("ok", clock.now + 3600),
            "beta": pace.Pin("ok", clock.now + 3600),
        },
    )
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_non_string_priority_keeps_list_valid_and_diagnoses_only_absent_candidate(
    paced_clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = paced_clock
    enable_pace(clock)
    write_pace_state(
        clock,
        pins={
            "alpha": pace.Pin("ok", clock.now + 3600),
            "beta": pace.Pin("ok", clock.now + 3600),
        },
    )
    clock.gone("birch")
    clock.tasks(
        clock.item(1, owner="lead", priority=42),
        clock.item(2, owner="birch", priority="normal"),
    )
    absent(clock)
    assert clock.preview() == 1
    out = lines(capsys)
    assert [
        row["to"]
        for row in out
        if row.get("status") == "preview" and row.get("kind") == poll_ready.KIND
    ] == [["birch"]]
    assert any(
        row.get("status") == "ready-task-error" and row.get("target") == "lead" for row in out
    )

    assert clock.run() == 1
    assert [(to, text.splitlines()[1:]) for to, text in clock.dms] == [("birch", ["- P-2"])]
    assert all(not key.endswith(".lead") for key in ledger(clock).marks)


@pytest.mark.parametrize(
    "bad_pace",
    [
        'pace = "yes"\n',
        '[pace]\nslow = ["high"]\n',
        '[pace]\nslow = ["high"]\nstop = ["max"]\nextra = []\n',
        '[pace]\nslow = ["high", "high"]\nstop = ["max"]\n',
        '[pace]\nslow = [""]\nstop = ["max"]\n',
        '[pace]\npriority_field = ""\nslow = ["high"]\nstop = ["max"]\n',
        '[pace]\ndispatch_high = "high"\n',
        '[pace]\ndispatch_high = ["high"]\nslow = ["high"]\nstop = ["max"]\n',
    ],
)
def test_invalid_pace_config_rejected(tmp_path: Path, bad_pace: str) -> None:
    path = tmp_path / poll_ready.CONFIG
    path.write_text(
        'list_command = ["echo", "{}"]\nowner_field = "who"\nabsent_minutes = 2\n\n' + bad_pace
    )
    with pytest.raises(ValueError):
        poll_ready.settings(path)


def test_final_recheck_overlays_only_current_owner_without_leaking_held_peer(
    paced_clock: Clock,
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(
        clock.item(1, owner="lead", priority="normal"),
        clock.item(2, owner="birch", priority="normal"),
    )
    write_pace_state(
        clock,
        pins={
            "alpha": pace.Pin("ok", clock.now + 3600),
            "beta": pace.Pin("stop", clock.now + 3600),
        },
    )
    clock.gone("birch")
    absent(clock)
    assert clock.run() == 0
    assert clock.dms == [("lead", "From the clock: these tasks are ready for you to start.\n- P-1")]
    saved = ledger(clock)
    assert saved.pending == ()
    assert len(saved.marks) == 1
    assert all(key.endswith(".lead") for key in saved.marks)


def test_pause_appearing_during_final_pace_recheck_holds_send(
    paced_clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = paced_clock
    enable_pace(clock)
    clock.tasks(clock.item(1, priority="normal"))
    write_pace_state(clock, pins={"alpha": pace.Pin("ok", clock.now + 3600)})
    absent(clock)

    marker = tmp_path / "paused"
    monkeypatch.setattr(service_policy, "require_protected_directory", lambda *_: None)
    clock.service(frozenset({"lead"}), marker)

    real_gate = poll_ready.pace_gate

    def pause_on_final_recheck(
        policy: poll_ready.PacePolicy,
        config_dir: Path,
        state_dir: Path,
        agents: object,
        now: float,
    ) -> poll_ready.PaceGate:
        if agents == ("lead",):
            marker.touch()
        return real_gate(policy, config_dir, state_dir, agents, now)  # type: ignore[arg-type]

    monkeypatch.setattr(poll_ready, "pace_gate", pause_on_final_recheck)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert clock.dms == []
    assert ledger(clock).marks == {}
    assert any(row.get("status") == "paused" for row in lines(capsys))

    monkeypatch.setattr(poll_ready, "pace_gate", real_gate)
    marker.unlink()
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert len(clock.dms) == 1
