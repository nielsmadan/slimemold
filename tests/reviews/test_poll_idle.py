import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from fixtures.poll_worker_fixture import ATTEMPT, Field, row, snap
from fixtures.provider_fixture import record, waits
from fixtures.rules_fixture import install_list
from reviews.test_poll_send import World, pull
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll_rounds as _cmd_poll_rounds
from slimemold.config import service_policy
from slimemold.config.sync import Settings, load_settings
from slimemold.reviews import poll_idle
from slimemold.reviews.poll_memory import Notice
from slimemold.scheduler.clock_io import ServiceError, Services
from slimemold.scheduler.schedule import Cron, Job

NOW = 1_800_000_000
TEXT = f"project/task (attempt {ATTEMPT}) has been idle for 15 minutes."
SYNC = """
agents_dir = "."
prompt_dir = "."
wrapper_dir = "."
bellhop_config = "."
default_cwd = "."
clock_recipients = ["lead"]
[homes]
"""


class Clock(World):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.now = NOW
        self.switch = path / poll_idle.CONFIG
        self.switch.touch()
        self.sync = path / "config/slimemold/config.toml"
        self.sync.parent.mkdir(parents=True)
        self.sync.write_text(SYNC)
        self.field = Field(snapshot=snap(row(task="project/task", pulls=[])))
        self.native("idle")
        patch.setattr(time, "time", lambda: self.now)
        patch.setattr(poll_idle, "probe", lambda env: self.field.call)
        patch.setattr(poll_idle, "processes", self.field.processes)
        patch.setattr(poll_idle, "read_snapshot", lambda directory: self.field.snapshot)
        patch.setattr(poll_idle, "read_version", lambda directory: self.field.version)

    def native(self, phase: str, *, ago: int = 900, subagents: int = 0) -> None:
        self.field.native[0].update(
            phase=phase,
            observedAt=datetime.fromtimestamp(self.now - ago, UTC).isoformat(),
            activity={"subagents": subagents},
        )

    def preview(self) -> int:
        return cli.main(["poll", "--config", str(self.config), "--state-dir", str(self.state)])

    def service(self, patch: pytest.MonkeyPatch) -> None:
        paths = _cmd_common.ClockPaths(
            self.sync.parent.parent.parent, self.sync.parent.parent, self.state, {}
        )
        self.config.rename(self.sync.with_name("poll.toml"))
        self.switch.rename(self.sync.with_name(poll_idle.CONFIG))
        patch.setattr(_cmd_common, "clock_paths", lambda args: paths)
        patch.setattr(_cmd_common, "service_paths", lambda p: p)
        patch.setattr(
            service_policy,
            "installed_policy",
            lambda: service_policy.ClockPolicy(frozenset({"lead"})),
        )

    def ledger(self) -> poll_idle.Ledger:
        return poll_idle.load(self.state / poll_idle.NAME)


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(tmp_path, monkeypatch)


def test_periods_and_history(clock: Clock, capsys: pytest.CaptureFixture[str]) -> None:
    clock.switch.write_text("idle_minutes = 2")
    clock.native("idle", ago=119)
    assert clock.preview() == 0
    assert capsys.readouterr().out == ""
    assert clock.run() == 0
    assert clock.dms == []
    capsys.readouterr()
    clock.now += 1
    assert clock.preview() == 0
    event = json.loads(capsys.readouterr().out)
    assert (event["kind"], event["to"], event["task"], event["attempt"], event["idle_minutes"]) == (
        "worker-idle",
        ["lead"],
        "project/task",
        ATTEMPT,
        2,
    )
    assert [clock.run(), clock.run()] == [0, 0]
    assert clock.dms == [("lead", TEXT.replace("15 minutes", "2 minutes"))]
    assert cli.main(["trace", event["trigger"], "--state-dir", str(clock.state)]) == 0
    trace = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert trace["trigger"]["target"] == "lead"
    clock.native("idle", ago=0)
    clock.now += 900
    assert clock.run() == 0
    assert len(clock.dms) == 1
    clock.native("working", ago=0)
    assert clock.run() == 0
    clock.native("idle", ago=0)
    assert clock.run() == 0
    assert len(clock.dms) == 1
    clock.now += 900
    assert [clock.run(), clock.run()] == [0, 0]
    assert clock.dms[1:] == [("lead", TEXT)]


def test_preview_is_silent_for_a_period_already_notified(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    assert clock.run() == 0
    assert len(clock.dms) == 1
    capsys.readouterr()
    assert clock.preview() == 0
    assert capsys.readouterr().out == ""
    clock.native("working", ago=0)
    assert clock.run() == 0
    clock.now += 900
    clock.native("idle")
    capsys.readouterr()
    assert clock.preview() == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "worker-idle"


@pytest.mark.parametrize(
    "cause",
    [
        "working",
        "children",
        "claimed",
        "finish",
        "dropped",
        "retired",
        "not-ready",
        "missing",
        "pin",
        "recipient",
    ],
)
def test_pending_withdrawn(clock: Clock, cause: str, capsys: pytest.CaptureFixture[str]) -> None:
    clock.refuse = ServiceError("fixture")
    assert clock.run() == 0
    assert [n.tries for n in clock.ledger().pending] == [1]
    clock.refuse = None
    if cause == "working":
        clock.native("working")
    elif cause == "children":
        clock.native("idle", subagents=1)
    elif cause == "missing":
        clock.field.native.clear()
    elif cause == "pin":
        clock.field.table.clear()
    elif cause == "recipient":
        clock.sync.write_text(SYNC.replace('"lead"', '"other"'))
    else:
        changes: dict[str, dict[str, object]] = {
            "claimed": {"pulls": [{"repo": "o/n", "number": 2}]},
            "finish": {"state": "finish_requested"},
            "dropped": {"dropped": True},
            "retired": {"retirement": "requested"},
            "not-ready": {"readiness": "pending"},
        }
        clock.field.snapshot = snap({**row(task="project/task", pulls=[]), **changes[cause]})
    capsys.readouterr()
    assert clock.preview() == 0
    assert capsys.readouterr().out == ""
    assert clock.run() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "withdrawn"
    assert (clock.ledger().pending, clock.dms) == ((), [])


@pytest.mark.parametrize(
    "cause",
    [
        "unreadable store",
        "changed store",
        "HLS down",
        "ambiguous",
        "invalid date",
        "negative date",
        "no processes",
        "unknown children",
        "bad task",
    ],
)
def test_uncertain_evidence_holds_retry(clock: Clock, cause: str) -> None:
    clock.refuse = ServiceError("fixture")
    assert clock.run() == 0
    clock.refuse = None
    if cause == "unreadable store":
        clock.field.snapshot = None
    elif cause == "changed store":
        clock.field.version = None
    elif cause == "HLS down":
        clock.field.broken = TimeoutError()
    elif cause == "ambiguous":
        clock.field.native *= 2
    elif cause == "invalid date":
        clock.field.native[0]["observedAt"] = "bad date"
    elif cause == "negative date":
        clock.field.native[0]["observedAt"] = "1969-12-01T00:00:00Z"
    elif cause == "no processes":
        clock.field.lost_table = OSError()
    elif cause == "unknown children":
        clock.field.native[0]["activity"] = {}
    elif cause == "bad task":
        clock.field.snapshot = snap(row(task="project/bad task", pulls=[]))
    assert clock.run() == 0
    assert clock.dms == []
    assert [n.tries for n in clock.ledger().pending] == [1]


def test_fresh_check_before_send(clock: Clock) -> None:
    clock.field.on_probe = lambda: clock.native("working") if len(clock.field.probes) == 2 else None
    assert clock.run() == 0
    assert (clock.ledger().pending, clock.dms) == ((), [])


def test_no_config(clock: Clock, capsys: pytest.CaptureFixture[str]) -> None:
    clock.switch.unlink()
    assert [clock.preview(), clock.run()] == [0, 0]
    assert (clock.field.probes, clock.dms) == ([], [])
    assert json.loads(capsys.readouterr().out)["status"] == "baseline"
    assert not (clock.state / poll_idle.NAME).exists()


def test_exhaustion_preserves_ordinary_round(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = []

    def board(*args: str) -> dict[str, object]:
        if args[0] == "dm" and args[2] == TEXT:
            attempts.append(args[2])
            raise ServiceError("fixture")
        return clock.board(*args)

    monkeypatch.setattr(Services, "board", staticmethod(board))
    assert [clock.run(), clock.run()] == [0, 0]
    assert [n.tries for n in clock.ledger().pending] == [2]
    clock.pulls = (pull(),)
    assert [clock.run(), clock.run()] == [1, 0]
    assert attempts == [TEXT] * 3
    assert [to for to, _ in clock.dms] == ["enki"]
    assert clock.memory().pending == ()


def test_stored_receipt(clock: Clock) -> None:
    clock.wake, clock.handed = "pending", "bh_0123456789ab"
    assert clock.run() == 0
    assert [n.message for n in clock.ledger().pending] == ["cb_0123456789ab"]
    clock.receipts[0]["ping_state"] = "sent"
    assert [clock.run(), clock.run()] == [0, 0]
    assert clock.dms == [("lead", TEXT)]
    assert clock.asked == ["cb_0123456789ab"]


@pytest.mark.parametrize("reason", ["paused", "restart-window", "provider-out"])
def test_clock_holds_then_sends(clock: Clock, reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    clock.service(monkeypatch)
    waits(clock.sync.parent, *(["lead"] if reason == "provider-out" else []))
    decision = service_policy.StartDecision("paused" if reason == "paused" else "allowed", "")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: decision)
    jobs = [Job("lead", "restart", Cron.parse("* * * * *"))] if reason == "restart-window" else []
    monkeypatch.setattr(_cmd_common, "scheduled", lambda schedule: jobs)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert clock.dms == []
    assert [n.tries for n in clock.ledger().pending] == [0]
    decision = service_policy.StartDecision("allowed", "")
    jobs.clear()
    record(clock.sync.parent)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert clock.dms == [("lead", TEXT)]


def test_pause_during_final_sync_read_holds_until_unpaused(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.service(monkeypatch)
    marker = tmp_path / "paused"
    policy = service_policy.ClockPolicy(frozenset({"lead"}), marker)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    monkeypatch.setattr(service_policy, "require_protected_directory", lambda *args: None)

    def pause_on_final_read(path: Path, *, account_home: Path | None = None) -> Settings:
        settings = load_settings(path, account_home=account_home)
        if path == clock.sync and len(clock.field.probes) == 2:
            marker.touch()
        return settings

    with monkeypatch.context() as patch:
        patch.setattr(_cmd_poll_rounds, "load_settings", pause_on_final_read)
        assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert marker.is_file()
    assert clock.dms == []
    assert [n.tries for n in clock.ledger().pending] == [0]
    marker.unlink()
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert clock.dms == [("lead", TEXT)]
    assert clock.ledger().pending == ()


def test_permission_gap_does_not_repeat(clock: Clock) -> None:
    assert clock.run() == 0
    clock.sync.write_text(SYNC.replace('"lead"', '"other"'))
    assert clock.run() == 0
    clock.sync.write_text(SYNC)
    assert clock.run() == 0
    clock.switch.unlink()
    assert clock.run() == 0
    clock.switch.touch()
    assert clock.run() == 0
    assert clock.dms == [("lead", TEXT)]


@pytest.mark.parametrize("cause", ["switch", "lead"])
def test_removed_during_last_probe(clock: Clock, cause: str) -> None:
    def change() -> None:
        if len(clock.field.probes) == 2:
            if cause == "switch":
                clock.switch.unlink()
            else:
                clock.sync.write_text(SYNC.replace('"lead"', '"other"'))

    clock.field.on_probe = change
    assert clock.run() == 0
    assert clock.dms == []


@pytest.mark.parametrize("cause", ["switch", "HLS", "dispatch"])
def test_accepted_receipt_settles_without_eligibility(clock: Clock, cause: str) -> None:
    clock.wake, clock.handed = "pending", "bh_0123456789ab"
    assert clock.run() == 0
    if cause == "switch":
        clock.switch.unlink()
    elif cause == "HLS":
        clock.field.broken = TimeoutError()
    else:
        clock.field.snapshot = None
    clock.receipts[0]["ping_state"] = "sent"
    assert clock.run() == 0
    assert clock.ledger().pending == ()
    assert clock.dms == [("lead", TEXT)]
    assert clock.asked == ["cb_0123456789ab"]


def test_new_period_preview_while_old_receipt_waits(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.wake, clock.handed = "pending", "bh_0123456789ab"
    assert clock.run() == 0
    (old,) = clock.ledger().pending
    clock.native("working", ago=0)
    assert clock.run() == 0
    clock.native("idle", ago=0)
    clock.now += 900
    capsys.readouterr()
    assert clock.preview() == 0
    trigger = json.loads(capsys.readouterr().out)["trigger"]
    assert trigger != old.trigger_id
    clock.wake = "sent"
    assert clock.run() == 0
    assert cli.main(["trace", trigger, "--state-dir", str(clock.state)]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["trigger"]["target"] == "lead"


def test_invalid_config_and_ledger_are_visible(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.switch.write_text("idle_minutes = false")
    assert clock.preview() == 1
    assert "worker-idle.toml" in capsys.readouterr().err
    assert clock.run() == 1
    clock.switch.write_text("")
    (clock.state / poll_idle.NAME).write_text("broken")
    assert clock.run() == 1
    assert clock.dms == []


def test_receipts_not_reached_go_first_next_time(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.field.snapshot = snap()
    assert clock.run() == 0
    receipts = tuple(
        Notice(
            "lead", poll_idle.KIND, "project/task", None, f"{i:032x}-123", message=f"cb_{i:012x}"
        )
        for i in range(1, 21)
    )
    poll_idle.save(clock.state / poll_idle.NAME, poll_idle.Ledger(receipts))
    monotonic = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: monotonic[0])

    def board(*args: str) -> dict[str, object]:
        assert args[0] == "receipts"
        clock.asked.append(args[1])
        monotonic[0] += 10
        return {
            "receipts": [
                {"recipient": "lead", "ping_state": "pending", "bellhop_id": "bh_0123456789ab"}
            ]
        }

    monkeypatch.setattr(Services, "board", staticmethod(board))
    assert clock.run() == 0
    checked = len(clock.asked)
    assert 0 < checked < len(receipts)
    assert clock.ledger().pending == (*receipts[checked:], *receipts[:checked])
    assert clock.run() == 0
    assert clock.asked[checked] == receipts[checked].message


def test_configured_check_writes_fail_independently(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    save = poll_idle.save

    def fail_settlement(path: Path, ledger: poll_idle.Ledger) -> None:
        if ledger.closed:
            raise OSError("fixture disk full")
        save(path, ledger)

    monkeypatch.setattr(poll_idle, "save", fail_settlement)
    assert clock.run() == 1
    assert clock.dms == [("lead", TEXT)]
    assert clock.memory().pending == ()


def test_administrator_revokes_recipient_during_probe(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.service(monkeypatch)
    allowed = frozenset({"lead"})
    monkeypatch.setattr(
        service_policy, "installed_policy", lambda: service_policy.ClockPolicy(allowed)
    )
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", ""),
    )

    def revoke() -> None:
        nonlocal allowed
        if len(clock.field.probes) == 2:
            allowed = frozenset({"other"})

    clock.field.on_probe = revoke
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert (clock.dms, clock.ledger().pending) == ([], ())


def test_corrupt_ledger_reported_even_when_dispatch_unreadable(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    assert clock.run() == 0
    (clock.state / poll_idle.NAME).write_text("invalid")
    clock.field.snapshot = None
    assert clock.preview() == 1
    assert poll_idle.NAME in capsys.readouterr().err


def test_invalid_config_still_settles_receipt(clock: Clock) -> None:
    clock.wake, clock.handed = "pending", "bh_0123456789ab"
    assert clock.run() == 0
    clock.switch.write_text("idle_minutes = false")
    clock.receipts[0]["ping_state"] = "sent"
    assert clock.run() == 1
    assert clock.ledger().pending == ()
    assert clock.dms == [("lead", TEXT)]


def test_missing_dispatch_preserves_reported_period(clock: Clock) -> None:
    assert clock.run() == 0
    original = clock.field.snapshot
    clock.field.snapshot = {"version": {"incarnation": "absent", "revision": 0}, "attempts": []}
    clock.field.version = clock.field.snapshot["version"]
    assert clock.run() == 0
    clock.field.snapshot = original
    clock.field.version = snap()["version"]
    assert clock.run() == 0
    assert clock.dms == [("lead", TEXT)]


def test_other_probe_outage_does_not_keep_removed_recipient(clock: Clock) -> None:
    clock.refuse = ServiceError("fixture")
    assert clock.run() == 0
    assert len(clock.ledger().pending) == 1
    clock.sync.write_text(SYNC.replace('"lead"', '"other"'))
    clock.field.snapshot = snap(
        row(task="project/task", pulls=[]),
        row(task="project/another", attempt="ef" * 16, lead="other", pulls=[]),
    )
    clock.field.broken = TimeoutError()
    clock.refuse = None
    assert clock.run() == 0
    assert (clock.ledger().pending, clock.dms) == ((), [])


def test_dispatch_change_during_final_authorization_holds_send(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured = _cmd_poll_rounds.idle_recipients

    def recipients(paths: _cmd_common.ClockPaths, allowed: frozenset[str] | None) -> frozenset[str]:
        if len(clock.field.probes) == 2:
            clock.field.version = snap(revision=4)["version"]
        return configured(paths, allowed)

    monkeypatch.setattr(_cmd_poll_rounds, "idle_recipients", recipients)
    assert clock.run() == 0
    assert clock.dms == []
    assert [n.tries for n in clock.ledger().pending] == [0]


@pytest.mark.parametrize("service", [False, True])
@pytest.mark.parametrize("listed", ["lead", "other"])
def test_idle_workers_are_reported_by_the_installed_list_not_the_config_key(  # noqa: PLR0913, PLR0917
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    service: bool,
    listed: str,
) -> None:
    if service:
        clock.service(monkeypatch)
        policy = service_policy.ClockPolicy(frozenset({"lead", "other"}))
        monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    wrong = "other" if listed == "lead" else "lead"
    clock.sync.write_text(SYNC.replace('["lead"]', f'["{wrong}"]'))
    install_list(clock.sync.parent, tmp_path, listed)
    expected = ["lead"] if listed == "lead" else []
    args = ["poll", "--as-clock"] if service else None
    assert (cli.main(args) if args else clock.preview()) == 0
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["to"][0] for e in shown if e.get("kind") == "worker-idle"] == expected
    assert (cli.main([*args, "--apply"]) if args else clock.run()) == 0
    assert [to for to, _ in clock.dms] == expected


@pytest.mark.parametrize("limit", [frozenset({"boss", "other"}), None])
@pytest.mark.parametrize("listed", ["boss", "other"])
def test_a_service_poll_messages_a_lead_only_if_the_installed_list_names_it(
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    listed: str,
    limit: frozenset[str] | None,
) -> None:
    clock.service(monkeypatch)
    clock.sync.with_name(poll_idle.CONFIG).unlink()
    policy = service_policy.ClockPolicy(limit)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    wrong = "other" if listed == "boss" else "boss"
    clock.sync.write_text(SYNC.replace('["lead"]', f'["{wrong}"]'))
    install_list(clock.sync.parent, tmp_path, listed)
    rules = clock.sync.with_name("poll.toml")
    rules.write_text(re.sub(r"(?m)^lead = \[.*\]$", 'lead = ["boss"]', rules.read_text()))
    for head in ("h1", "h2"):
        clock.pulls = (pull(head=head),)
        cli.main(["poll", "--as-clock", "--apply"])
    assert [to for to, _ in clock.dms] == (["boss"] if listed == "boss" else [])


@pytest.mark.parametrize("service", [False, True])
def test_a_damaged_list_fails_a_poll_by_name_and_messages_nobody(
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    service: bool,
) -> None:
    if service:
        clock.service(monkeypatch)
        policy = service_policy.ClockPolicy(frozenset({"lead", "other"}))
        monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    install_list(clock.sync.parent, tmp_path, "lead").write_text("clock_recipients = []\n")
    args = ["poll", "--as-clock"] if service else None
    assert (cli.main(args) if args else clock.preview()) == 1
    assert "recipients.toml: expected only clock_recipients" in capsys.readouterr().err
    assert (cli.main([*args, "--apply"]) if args else clock.run()) == 1
    assert clock.dms == []


def without_admin_list(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    clock.service(monkeypatch)
    policy = service_policy.ClockPolicy(None)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)


@pytest.mark.parametrize("listed", ["lead", "other", None])
def test_without_an_admin_list_a_service_poll_follows_the_installed_list_alone(
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    listed: str | None,
) -> None:
    without_admin_list(clock, monkeypatch)
    if listed is not None:
        install_list(clock.sync.parent, tmp_path, listed)
    code = 1 if listed is None else 0
    expected = ["lead"] if listed == "lead" else []
    senders: list[frozenset[str] | None] = []
    board = clock.board

    def recorded(services: Services, *args: str) -> object:
        senders.append(services.clock_recipients)
        return board(*args)

    monkeypatch.setattr(Services, "board", recorded)
    assert cli.main(["poll", "--as-clock"]) == code
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["to"][0] for e in shown if e.get("kind") == "worker-idle"] == expected
    assert cli.main(["poll", "--as-clock", "--apply"]) == code
    assert [to for to, _ in clock.dms] == expected
    assert set(senders) == ({frozenset({"lead"})} if expected else set())


def test_without_an_admin_list_a_list_removed_during_a_round_messages_nobody(
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    without_admin_list(clock, monkeypatch)
    path = install_list(clock.sync.parent, tmp_path, "lead")
    observe = poll_idle.Watch.observe

    def remove(*args: Any, **kwargs: Any) -> object:
        path.unlink(missing_ok=True)
        return observe(*args, **kwargs)

    monkeypatch.setattr(poll_idle.Watch, "observe", remove)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 1
    assert "recipients.toml: missing" in capsys.readouterr().out
    assert clock.dms == []


def test_worker_idle_settings_follows_config_link_while_ledger_refuses_symlink(
    tmp_path: Path,
) -> None:
    store = tmp_path / ".slimemold-rules" / "current"
    store.mkdir(parents=True)
    target = store / poll_idle.CONFIG
    target.write_text("idle_minutes = 25\n")
    link = tmp_path / poll_idle.CONFIG
    link.symlink_to(Path(".slimemold-rules", "current", poll_idle.CONFIG))
    assert poll_idle.settings(link) == 25
    target.write_text("")
    assert poll_idle.settings(link) == 15
    ledger_target = tmp_path / "ledger-target.json"
    ledger_target.write_text('{"version": 1, "pending": [], "closed": []}\n')
    ledger_link = tmp_path / poll_idle.NAME
    ledger_link.symlink_to("ledger-target.json")
    with pytest.raises(OSError):
        poll_idle.load(ledger_link)
