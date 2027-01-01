import json
import os
import re
import stat
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sessions.test_terminal import STARTED, store
from slimemold.cli import main
from slimemold.commands.common import BUILD
from slimemold.fleet_cycle import restart_record
from slimemold.runtime.store import NAME, read
from slimemold.scheduler.journal import Intent, Journal
from slimemold.scheduler.nudge import (
    Member,
    NudgeSettings,
    State,
    decide,
    members_from,
    message,
    parse_nudge,
    restart_near,
    trigger_id,
)
from slimemold.scheduler.schedule import Cron, Job, Slot

SETTINGS = NudgeSettings(("enki", "brigid", "lu-ban"), idle_minutes=15, max_backoff_minutes=60)
NOW = 1_000_000.0
MINUTE = 60


def idle(name: str, minutes_ago: float) -> Member:
    return Member(name, working=False, active_at=NOW - minutes_ago * MINUTE)


def team(minutes_ago: float) -> list[Member]:
    return [idle(n, minutes_ago) for n in SETTINGS.members]


def test_nudges_the_first_member_once_everyone_has_been_idle_long_enough() -> None:
    decision = decide(SETTINGS, State(), team(20), NOW, restarting=False, held=frozenset())
    assert (decision.status, decision.target) == ("sent", "enki")
    assert decision.state == State(
        last_nudge=NOW, nudged="enki", backoff_minutes=30, turn=1, quiet_since=NOW
    )


def test_waits_while_the_team_has_been_idle_for_less_than_the_threshold() -> None:
    decision = decide(SETTINGS, State(), team(5), NOW, restarting=False, held=frozenset())
    assert (decision.status, decision.target) == ("waiting", None)


def test_holds_off_while_any_member_is_working() -> None:
    members = [*team(30)[:2], Member("lu-ban", working=True, active_at=NOW)]
    decision = decide(
        SETTINGS, State(backoff_minutes=60), members, NOW, restarting=False, held=frozenset()
    )
    assert decision.status == "busy"
    assert decision.state.backoff_minutes is None


def test_the_nudged_member_answering_keeps_the_backoff() -> None:
    state = State(last_nudge=NOW - 2 * MINUTE, nudged="enki", backoff_minutes=30, turn=1)
    members = [Member("enki", working=True, active_at=NOW), idle("brigid", 40), idle("lu-ban", 40)]
    decision = decide(SETTINGS, state, members, NOW, restarting=False, held=frozenset())
    assert decision.status == "busy"
    assert decision.state.backoff_minutes == 30


def test_rotates_and_doubles_the_wait_up_to_the_ceiling_when_nothing_happens() -> None:
    state = State(last_nudge=NOW - 31 * MINUTE, nudged="enki", backoff_minutes=30, turn=1)
    members = [idle("enki", 29), idle("brigid", 120), idle("lu-ban", 120)]
    decision = decide(SETTINGS, state, members, NOW, restarting=False, held=frozenset())
    assert (decision.status, decision.target) == ("sent", "brigid")
    assert decision.state.backoff_minutes == 60
    later = decide(
        SETTINGS,
        replace_nudge(decision.state, NOW - 61 * MINUTE),
        team(70),
        NOW,
        restarting=False,
        held=frozenset(),
    )
    assert (later.target, later.state.backoff_minutes) == ("lu-ban", 60)


def replace_nudge(state: State, when: float) -> State:
    return State(when, state.nudged, state.backoff_minutes, state.turn)


def test_waits_out_the_backoff_after_a_nudge_that_led_nowhere() -> None:
    state = State(last_nudge=NOW - 20 * MINUTE, nudged="enki", backoff_minutes=30, turn=1)
    members = [idle("enki", 18), idle("brigid", 120), idle("lu-ban", 120)]
    decision = decide(SETTINGS, state, members, NOW, restarting=False, held=frozenset())
    assert decision.status == "waiting"


def test_work_by_another_member_resets_the_backoff() -> None:
    state = State(last_nudge=NOW - 40 * MINUTE, nudged="enki", backoff_minutes=60, turn=1)
    members = [idle("enki", 39), idle("brigid", 20), idle("lu-ban", 120)]
    decision = decide(SETTINGS, state, members, NOW, restarting=False, held=frozenset())
    assert (decision.status, decision.target) == ("sent", "brigid")
    assert decision.state.backoff_minutes == 30


def test_passes_over_a_member_with_an_attached_client_and_moves_the_rotation_on() -> None:
    def attached() -> frozenset[str]:
        return frozenset({"enki"})

    decision = decide(
        SETTINGS,
        State(turn=3),
        team(20),
        NOW,
        restarting=False,
        held=frozenset(),
        attached=attached,
    )
    assert (decision.status, decision.target) == ("sent", "brigid")
    assert decision.state.turn == 5


def test_passing_over_the_last_member_wraps_round_to_the_first() -> None:
    def attached() -> frozenset[str]:
        return frozenset({"lu-ban"})

    decision = decide(
        SETTINGS,
        State(turn=2),
        team(20),
        NOW,
        restarting=False,
        held=frozenset(),
        attached=attached,
    )
    assert (decision.status, decision.target) == ("sent", "enki")
    assert decision.state.turn == 4


def test_sends_nothing_while_every_member_has_an_attached_client() -> None:
    state = State(last_nudge=NOW - 120 * MINUTE, nudged="enki", backoff_minutes=30, turn=1)
    decision = decide(
        SETTINGS,
        state,
        team(120),
        NOW,
        restarting=False,
        held=frozenset(),
        attached=lambda: frozenset(SETTINGS.members),
    )
    assert (decision.status, decision.target) == ("attached", None)
    assert decision.state == replace(state, quiet_since=NOW)


def test_never_nudges_near_a_restart() -> None:
    decision = decide(SETTINGS, State(), team(120), NOW, restarting=True, held=frozenset())
    assert decision.status == "restart-window"


def test_counts_idle_time_from_its_own_first_sighting_without_session_times() -> None:
    members = [Member(n, working=False, active_at=None) for n in SETTINGS.members]
    first = decide(SETTINGS, State(), members, NOW, restarting=False, held=frozenset())
    assert (first.status, first.state.quiet_since) == ("waiting", NOW)
    later = decide(
        SETTINGS, first.state, members, NOW + 16 * MINUTE, restarting=False, held=frozenset()
    )
    assert later.status == "sent"


def test_reads_phase_and_last_activity_per_member() -> None:
    sessions: list[dict[str, object]] = [
        {"agent": "enki", "phase": "idle", "observed_at": "1970-01-12T13:46:40Z"},
        {"agent": "brigid", "phase": "working", "observed_at": "1970-01-12T13:40:00Z"},
        {"agent": None, "phase": "working"},
    ]
    members = members_from(sessions, ("enki", "brigid", "lu-ban"))
    assert members == [
        Member("enki", False, NOW),
        Member("brigid", True, NOW - 400),
        Member("lu-ban", False, None),
    ]


def test_finds_a_restart_slot_in_its_window_or_recovery_time() -> None:
    utc = lambda t: datetime.fromtimestamp(t, UTC)  # noqa: E731
    job = Job("enki", "restart", Cron.parse("0 4 * * *"))
    four = datetime(2026, 12, 11, 4, 0, tzinfo=UTC).timestamp()
    assert restart_near([job], ("enki",), four + 20 * MINUTE, utc)
    assert not restart_near([job], ("enki",), four + 40 * MINUTE, utc)
    assert not restart_near([job], ("brigid",), four, utc)


def test_only_idle_restart_near_holds_poll_only_after_notice_and_nudge_during_window(
    tmp_path: Path,
) -> None:
    utc = lambda t: datetime.fromtimestamp(t, UTC)  # noqa: E731
    job = Job("lead", "restart", Cron.parse("0 4 * * *"), only_idle=True)
    four = datetime(2026, 12, 11, 4, 0, tzinfo=UTC).timestamp()
    journal = Journal(tmp_path / "clock")
    slot = Slot(job, int(four // 60), utc)

    # Before notice: poll is not held; nudge is held only during the slot window.
    assert not restart_near([job], ("lead",), four, utc, journal=journal)
    assert not restart_near([job], ("lead",), four + 20 * MINUTE, utc, journal=journal)
    assert restart_near([job], ("lead",), four, utc, journal=journal, include_unissued_idle=True)
    assert not restart_near(
        [job], ("lead",), four + 20 * MINUTE, utc, journal=journal, include_unissued_idle=True
    )

    # Settled as skipped: neither poll nor nudge is held.
    journal.skip(slot, "not running")
    assert not restart_near(
        [job], ("lead",), four, utc, journal=journal, include_unissued_idle=True
    )

    # Issued notice: both poll and nudge are held through window and recovery until fired.
    journal.withdraw_skip(slot)
    journal.save(slot, Intent("restart", "old-session", True, "cb_0123456789ab"))
    assert restart_near([job], ("lead",), four, utc, journal=journal)
    assert restart_near([job], ("lead",), four + 20 * MINUTE, utc, journal=journal)
    assert restart_near(
        [job], ("lead",), four + 20 * MINUTE, utc, journal=journal, include_unissued_idle=True
    )

    journal.finish(slot, "new-session")
    assert not restart_near([job], ("lead",), four + 20 * MINUTE, utc, journal=journal)
    assert not restart_near(
        [job], ("lead",), four, utc, journal=journal, include_unissued_idle=True
    )


@pytest.mark.parametrize(
    ("table", "error"),
    [
        ([], "expected a table"),
        ({"members": ["enki"], "extra": 1}, "expected a table"),
        ({"members": []}, "distinct agent names"),
        ({"members": ["enki", "enki"]}, "distinct agent names"),
        ({"members": ["enki"], "idle_minutes": 0}, "positive integer"),
        ({"members": ["enki"], "idle_minutes": 30, "max_backoff_minutes": 10}, "at least"),
    ],
)
def test_rejects_invalid_nudge_settings(table: object, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        parse_nudge(table)


def test_reads_nudge_settings_with_defaults() -> None:
    assert parse_nudge({"members": ["enki", "lu-ban"]}) == NudgeSettings(("enki", "lu-ban"))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Wait {minutes} minutes; {other} stays.", "Wait 15 minutes; {other} stays."),
        ("Look for work.", "Look for work."),
    ],
)
def test_custom_message(text: str, expected: str) -> None:
    assert message(parse_nudge({"members": ["gardener"], "message": text})) == expected


def test_default_message() -> None:
    assert message(parse_nudge({"members": ["gardener"]})) == (
        "Nudge from the clock: all members have been idle for 15 minutes. "
        "Please look for open work; if there is none, stop without replying."
    )


@pytest.mark.parametrize("text", ["", "   ", "x" * 2001, 42])
def test_invalid_message(text: object) -> None:
    with pytest.raises(ValueError, match=r"nudge\.message"):
        parse_nudge({"members": ["gardener"], "message": text})


def executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sessions = [
        {"agent": n, "phase": "idle", "observed_at": "2000-01-01T00:00:00Z"}
        for n in ("enki", "brigid")
    ]
    executable(
        bin_dir / "bellhop",
        "#!/bin/sh\necho '"
        + json.dumps({"schema_version": 1, "status": "ok", "warnings": [], "sessions": sessions})
        + "'\n",
    )
    executable(
        bin_dir / "callboard",
        f'#!/bin/sh\necho "$@" >> {tmp_path}/sent\n'
        'echo \'{"schema_version": 1, "status": "ok", "message": {"id": "cb_0123456789ab"}}\'\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    store(tmp_path / "xdg-state/bellhop/bellhop.sqlite")
    config = tmp_path / "config.toml"
    config.write_text(
        'agents_dir = "a"\nprompt_dir = "p"\nwrapper_dir = "w"\nbellhop_config = "b.toml"\n'
        'default_cwd = "c"\n[homes]\n[nudge]\nmembers = ["enki", "brigid"]\n'
    )
    return config


def test_nudge_sends_one_dm_and_remembers_it(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    args = ["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["target"] == "enki"
    assert (tmp_path / "sent").read_text().startswith("dm enki Nudge from the clock")
    assert json.loads((state / "nudge.json").read_text())["nudged"] == "enki"
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "waiting"
    assert len((tmp_path / "sent").read_text().splitlines()) == 1
    waiting = read(state / NAME).records[-2].entry
    assert (waiting.body["status"], waiting.trigger_id) == ("waiting", None)


def test_custom_message_is_sent(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with board.open("a") as config:
        config.write('message = "Idle {minutes}: {other}"\n')
    assert main(["nudge", "--config", str(board), "--state-dir", str(tmp_path), "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "sent"
    assert (tmp_path / "sent").read_text().strip() == "dm enki Idle 15: {other} --json"


def attached_board(tmp_path: Path, first: str, second: str = "0") -> None:
    script = f"#!/bin/sh\nprintf '%s\\n' '%1 {first}' '%2 {second}'\n"
    executable(tmp_path / "bin/tmux", script)
    socket = tmp_path / "tmux.sock"
    bindings = tmp_path / "xdg-state/bellhop/bellhop.sqlite"
    bindings.unlink()
    store(
        bindings,
        ("enki", "claude", "s1", "live", f"-S {socket} enki:%1", 100, None, STARTED),
        ("brigid", "claude", "s2", "live", f"-S {socket} brigid:%2", 200, None, STARTED),
    )


@pytest.mark.parametrize(("attached", "target"), [("1", "brigid"), ("0", "enki")])
def test_nudge_passes_over_a_member_whose_tmux_session_has_a_client_attached(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], attached: str, target: str
) -> None:
    attached_board(tmp_path, attached)
    state = tmp_path / "state"
    state.mkdir()
    assert main(["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["target"] == target
    assert (tmp_path / "sent").read_text().startswith(f"dm {target} Nudge from the clock")


def test_nudge_with_every_member_attached_sends_nothing_and_says_so(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    attached_board(tmp_path, "1", "2")
    state = tmp_path / "state"
    state.mkdir()
    assert main(["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]) == 0
    event = json.loads(capsys.readouterr().out)
    assert (event["status"], event["target"]) == ("attached", None)
    assert not (tmp_path / "sent").exists()
    (nudged,) = [
        r.entry.body for r in read(state / NAME).records if r.entry.body.get("event") == "nudge"
    ]
    assert nudged["status"] == "attached"


def test_a_nudge_that_cannot_read_the_bindings_sends_and_says_why(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "xdg-state/bellhop/bellhop.sqlite").unlink()
    args = ["nudge", "--config", str(board), "--state-dir", str(tmp_path / "state")]
    assert main(args) == 0
    event = json.loads(capsys.readouterr().out)
    assert (event["status"], event["target"]) == ("sent", "enki")
    assert event["attached_unknown"].startswith("bindings unavailable: ")


@pytest.mark.parametrize("apply", [False, True])
def test_nudge_preserves_rotation_until_the_schedule_is_valid(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    board.write_text('schedule_file = "schedule.jsonl"\n' + board.read_text())
    schedule = tmp_path / "schedule.jsonl"
    restart = json.dumps({"agent": "enki", "action": "restart", "cron": "* * * * *"})
    schedule.write_text(f"{restart}\n{restart}\n{{}}\n")
    state = tmp_path / "nudge.json"
    previous = State(last_nudge=NOW, nudged="enki", backoff_minutes=30, turn=1)
    previous.save(state)
    args = ["nudge", "--config", str(board), "--state-dir", str(tmp_path)]

    assert main(args + (["--apply"] if apply else [])) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "error"
    assert "line 2: duplicate job for enki" in error["error"]
    assert "line 3: expected agent, action and cron" in error["error"]
    assert State.load(state) == previous
    assert not (tmp_path / "sent").exists()

    schedule.write_text(restart)
    assert main([*args, "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "restart-window"
    schedule.write_text("")
    assert main([*args, "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["target"] == "brigid"
    assert [line.split()[:2] for line in (tmp_path / "sent").read_text().splitlines()] == [
        ["dm", "brigid"]
    ]


def test_nudge_preview_sends_nothing(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["nudge", "--config", str(board), "--state-dir", str(tmp_path)]) == 0
    event = json.loads(capsys.readouterr().out)
    assert event.pop("at") == pytest.approx(time.time(), abs=60)
    assert event == {
        "event": "nudge",
        "status": "sent",
        "target": "enki",
        "apply": False,
    }
    assert not (tmp_path / "sent").exists()


@pytest.mark.parametrize("apply", [False, True])
def test_missing_recipient_is_reported_without_sending(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    (tmp_path / "recipients.toml").write_text('clock_recipients = ["gardener"]\n')
    args = ["nudge", "--config", str(board), "--state-dir", str(tmp_path / "state")]
    assert main(args + (["--apply"] if apply else [])) == 0
    output = capsys.readouterr().out
    event = json.loads(output)
    assert event["status"] == "waiting"
    assert event["reason"] == "missing from the recipient list but in [nudge] members: enki, brigid"
    assert "brigid" in output
    assert not (tmp_path / "sent").exists()


def test_preview_checks_sync_recipients_without_installed_list(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    board.write_text('clock_recipients = ["enki"]\n' + board.read_text())
    assert main(["nudge", "--config", str(board), "--state-dir", str(tmp_path)]) == 0
    assert "brigid" in json.loads(capsys.readouterr().out)["reason"]


def test_nudge_is_off_without_a_nudge_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        'agents_dir = "a"\nprompt_dir = "p"\nwrapper_dir = "w"\nbellhop_config = "b.toml"\n'
        'default_cwd = "c"\n[homes]\n'
    )
    assert main(["nudge", "--config", str(config), "--state-dir", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"


def test_an_applied_nudge_is_recorded_as_one_run(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    assert main(["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]) == 0
    printed = json.loads(capsys.readouterr().out)
    page = read(state / NAME)
    records = page.records
    assert page.problems == []
    start, event, finish = (r.entry for r in records)
    assert {start.run_id, event.run_id, finish.run_id} == {start.run_id}
    assert start.kind == "run-start"
    assert {k: start.body[k] for k in ("job", "version", "service")} == {
        "job": "clock-nudge",
        "version": BUILD.version,
        "service": False,
    }
    assert (event.kind, event.body, event.at) == ("event", printed, printed["at"])
    assert (printed["status"], printed["message"]) == ("sent", "cb_0123456789ab")
    assert re.fullmatch(f"nudge:enki__{printed['at']}-[0-9a-f]{{8}}", str(event.trigger_id))
    assert (start.trigger_id, finish.trigger_id) == (None, None)
    assert (finish.kind, finish.body["exit"]) == ("run-finish", 0)


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"message": "cb_0123456789ab"},
        {"message": {"id": 7}},
        {"message": {"id": {"id": "cb_0123456789ab"}}},
        {"message": {"id": "cb_1"}},
    ],
)
def test_a_nudge_whose_reply_names_no_valid_message_is_still_sent_and_recorded(
    reply: dict[str, object], board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = json.dumps({"schema_version": 1, "status": "ok", **reply})
    executable(
        tmp_path / "bin/callboard",
        f"#!/bin/sh\necho \"$@\" >> {tmp_path}/sent\necho '{answer}'\n",
    )
    state = tmp_path / "state"
    assert main(["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert (printed["status"], printed["message"]) == ("sent", None)
    event = read(state / NAME).records[1].entry
    assert event.body == printed
    assert re.fullmatch(f"nudge:enki__{printed['at']}-[0-9a-f]{{8}}", str(event.trigger_id))
    assert json.loads((state / "nudge.json").read_text())["nudged"] == "enki"


def test_a_sent_nudge_is_recorded_even_when_its_state_cannot_be_saved(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    (state / "nudge.tmp").mkdir(parents=True)
    assert main(["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]) == 1
    captured = capsys.readouterr()
    printed, error = json.loads(captured.out), json.loads(captured.err)
    assert (printed["status"], printed["message"]) == ("sent", "cb_0123456789ab")
    assert (error["event"], error["status"]) == ("nudge", "error")
    assert len((tmp_path / "sent").read_text().splitlines()) == 1
    start, sent, failed, finish = (r.entry for r in read(state / NAME).records)
    assert sent.body == printed
    assert re.fullmatch(f"nudge:enki__{printed['at']}-[0-9a-f]{{8}}", str(sent.trigger_id))
    assert (failed.body, failed.trigger_id) == (error, None)
    assert (start.kind, finish.kind, finish.body["exit"]) == ("run-start", "run-finish", 1)


def test_two_sends_in_one_second_have_different_triggers(
    board: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    (state / "nudge.tmp").mkdir(parents=True)
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.5)
    args = ["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]
    assert (main(args), main(args)) == (1, 1)
    sent = [r.entry for r in read(state / NAME).records if r.entry.trigger_id]
    assert [(e.at, e.body["status"]) for e in sent] == [(1_800_000_000, "sent")] * 2
    assert len({e.trigger_id for e in sent}) == 2


def test_a_nudge_trigger_names_the_agent_the_second_and_a_nonce() -> None:
    sent = {"event": "nudge", "target": "sample", "at": 1_800_000_000, "message": None}
    assert trigger_id(sent, "1a2b3c4d") == "nudge:sample__1800000000-1a2b3c4d"


def test_a_nudge_that_sent_nothing_has_no_trigger() -> None:
    waiting = {"event": "nudge", "status": "waiting", "target": None, "at": 1_800_000_000}
    preview = {"event": "nudge", "status": "sent", "target": "sample", "at": 1_800_000_000}
    assert (trigger_id(waiting, "1a2b3c4d"), trigger_id(preview, "1a2b3c4d")) == (None, None)


def test_a_preview_writes_no_store(board: Path, tmp_path: Path) -> None:
    state = tmp_path / "state"
    assert main(["nudge", "--config", str(board), "--state-dir", str(state)]) == 0
    assert not (state / NAME).exists()


def test_an_unusable_store_fails_the_command_after_its_work(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / NAME).write_text("not a database")
    assert main(["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["target"] == "enki"
    assert (tmp_path / "sent").read_text().startswith("dm enki")
    error = json.loads(captured.err)
    assert (error["event"], error["status"]) == ("store", "error")
    assert "DatabaseError" in error["error"]
    assert (state / NAME).read_text() == "not a database"


def test_an_applied_nudge_that_cannot_load_its_config_is_a_failed_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    args = ["nudge", "--config", str(tmp_path / "missing.toml"), "--state-dir", str(state)]
    assert main([*args, "--apply"]) == 1
    error = json.loads(capsys.readouterr().err)
    start, event, finish = (r.entry for r in read(state / NAME).records)
    assert (start.body["job"], event.body, finish.body["exit"]) == ("clock-nudge", error, 1)
    assert (error["event"], error["status"]) == ("nudge", "error")


def test_an_applied_nudge_that_is_switched_off_is_still_a_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        'agents_dir = "a"\nprompt_dir = "p"\nwrapper_dir = "w"\nbellhop_config = "b.toml"\n'
        'default_cwd = "c"\n[homes]\n'
    )
    state = tmp_path / "state"
    assert main(["nudge", "--config", str(config), "--state-dir", str(state), "--apply"]) == 0
    printed = json.loads(capsys.readouterr().out)
    start, event, finish = (r.entry for r in read(state / NAME).records)
    assert printed["status"] == "disabled"
    assert (start.kind, event.body, finish.body["exit"]) == ("run-start", printed, 0)


def test_a_nudge_waits_while_a_member_is_restarted_on_demand(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    minute = int(time.time() // 60)
    asked = Intent("restart", "old", True, "cb_0123456789ab")
    Journal(tmp_path).save(restart_record.slot_at("brigid", minute), asked)
    restart_record.save(
        tmp_path, restart_record.Round("a" * 32, minute * 60, False, {"brigid": (minute,)})
    )
    args = ["nudge", "--config", str(board), "--state-dir", str(tmp_path), "--apply"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "restart-window"
    assert not (tmp_path / "sent").exists()
