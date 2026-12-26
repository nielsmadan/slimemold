import json
import signal
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.alerts import (
    CLEANUP_TIMEOUT,
    Alert,
    Retained,
    alerts,
    damaged_alerts,
    forced_alerts,
    load_position,
    load_room,
    outcome,
    save_position,
    send,
)
from slimemold.store import Entry, Page, Problem, Record


def run(
    name: str, first: int, exit: int, *, service: bool = True, error: str | None = None
) -> list[Record]:
    start = {"job": "clock-tick", "version": "1.2.3", "service": service, "pid": 1}
    event = {"event": "tick", "status": "error", "error": error, "at": 1_800_000_000}
    entries = [
        Entry(1_800_000_000, name, None, "run-start", start),
        *([Entry(1_800_000_000, name, None, "event", event)] if error else []),
        Entry(1_800_000_060, name, None, "run-finish", {"exit": exit}),
    ]
    return [Record(first + offset, entry) for offset, entry in enumerate(entries)]


def test_each_failed_service_run_after_the_position_is_one_alert_keyed_by_its_run() -> None:
    records = [
        *run("run_before", 1, 1),
        *run("run_ok", 3, 0),
        *run("run_manual", 5, 1, service=False),
        *run("run_failed", 7, 1, error="schedule unreadable"),
        *run("run_silent", 10, 2),
    ]
    assert alerts(Page(records, [], 11), 2) == [
        Alert(
            "slimemold-run-run_failed",
            "clock-tick failed with exit 1 at 2027-01-15 08:01 UTC: schedule unreadable",
            9,
        ),
        Alert(
            "slimemold-run-run_silent", "clock-tick failed with exit 2 at 2027-01-15 08:01 UTC", 11
        ),
    ]


def test_an_unreadable_row_after_the_position_is_an_alert_in_row_order() -> None:
    page = Page(
        [*run("run_failed", 5, 1)],
        [Problem(2, "invalid run-start body"), Problem(4, "invalid run-start body")],
        6,
    )
    assert alerts(page, 3) == [
        Alert(
            "slimemold-history-row-4",
            "clock history row 4 is unreadable (invalid run-start body); a failed run may be hidden",
            4,
        ),
        Alert(
            "slimemold-run-run_failed", "clock-tick failed with exit 1 at 2027-01-15 08:01 UTC", 6
        ),
    ]


def test_a_failed_finish_without_a_readable_start_is_an_alert() -> None:
    orphan = Record(9, Entry(1_800_000_060, "run_open", None, "run-finish", {"exit": 1}))
    manual = run("run_manual", 5, 1, service=False)
    assert alerts(Page([*manual, orphan], [Problem(2, "invalid run-start body")], 9), 3) == [
        Alert(
            "slimemold-run-run_open",
            "a clock run failed with exit 1 and its start row is unreadable or missing (run_open)",
            9,
        )
    ]


CYCLE = "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f"
SESSION = "0a0a0a0a-aaaa"
WORK = "/work/a  topic  1 changed, 0 commits on no remote"
UNSAVED = "Work in the fleet's worktrees that was on no remote when that run began to end sessions"
WHERE = "(shutdown 5f0c1d2e, 2027-01-15 08:00 UTC)"


def forced(seq: int, **changed: object) -> Record:
    body = {
        "event": "cycle-forced",
        "at": 1_800_000_000,
        "cycle": CYCLE,
        "agent": "alder",
        "session": SESSION,
        "harness": "claude",
        "rung": "confirmed",
        "shown_for": 75,
        "began": 1_800_000_000,
        "status": "ended",
        "closed": True,
        "unsaved": [WORK],
        "unread_places": 0,
        **changed,
    }
    return Record(seq, Entry(1_800_000_000, f"run_{seq}", None, "event", body))


def test_each_forced_end_is_one_alert_keyed_by_its_row() -> None:
    assert forced_alerts(Page([forced(4), forced(7)], [], 7)) == [
        Alert(
            f"slimemold-forced-{CYCLE}-{SESSION}-{seq}",
            "alder (0a0a0a0a) was ended by force: its pane was closed and its processes are gone "
            f"{WHERE}. Rung: confirmed; it had its notice for 75 seconds. {UNSAVED}: {WORK}. "
            "Find out why it did not leave.",
            seq,
        )
        for seq in (4, 7)
    ]


@pytest.mark.parametrize(
    ("status", "closed", "words"),
    [
        (
            "ended",
            False,
            (
                "is gone after an attempt to end it by force, though tmux did not confirm closing "
                "its pane"
            ),
        ),
        (
            "still running",
            True,
            "was not ended by force: its pane was closed, but processes of it still run",
        ),
        (
            "still running",
            False,
            "was not ended by force: tmux did not confirm closing its pane, and it still runs",
        ),
        (
            "not observed",
            True,
            "had its pane closed by force, and its processes could not be observed since",
        ),
        (
            "not observed",
            False,
            (
                "may have been ended by force: closing its pane was not confirmed, and what "
                "became of its processes was not seen"
            ),
        ),
    ],
)
def test_the_alert_says_what_was_seen_of_the_end_and_of_the_pane(
    status: str, closed: bool, words: str
) -> None:
    (alert,) = forced_alerts(Page([forced(3, status=status, closed=closed)], [], 3))
    assert alert.text.startswith(f"alder (0a0a0a0a) {words} {WHERE}. Rung: confirmed; it had")


def test_a_notice_never_found_and_the_work_beyond_three_lines_are_said_and_counted() -> None:
    lines = [f"/work/{name}  x  1 changed, 0 commits on no remote" for name in "abcde"]
    record = forced(3, rung="unseen", shown_for=None, unsaved=lines, unread_places=2)
    (alert,) = forced_alerts(Page([record], [], 3))
    assert alert.text.endswith(
        f"{WHERE}. Rung: unseen; its notice was never found in its transcript. {UNSAVED}: "
        f"{'; '.join(lines[:3])} and 2 more. 2 places could not be read. "
        "Find out why it did not leave."
    )


def test_the_time_said_is_when_the_end_began_not_when_its_row_was_written() -> None:
    late = replace(forced(3).entry, at=1_800_040_000)
    (alert,) = forced_alerts(Page([Record(3, late)], [], 3))
    assert f" {WHERE}. Rung" in alert.text


def test_a_count_of_one_is_said_in_the_singular() -> None:
    record = forced(3, rung="unseen", shown_for=1, unread_places=1)
    (alert,) = forced_alerts(Page([record], [], 3))
    assert "Rung: unseen; it had its notice for 1 second. " in alert.text
    assert f"{WORK}. 1 place could not be read. Find out" in alert.text


def test_three_unsaved_lines_are_all_shown_with_nothing_more_to_count() -> None:
    lines = ["/work/a  x", "/work/b  y", "/work/c  z"]
    (alert,) = forced_alerts(Page([forced(3, unsaved=lines)], [], 3))
    assert f"{UNSAVED}: /work/a  x; /work/b  y; /work/c  z. Find out" in alert.text


def test_a_forced_end_with_nothing_unsaved_says_that_none_was_found() -> None:
    (alert,) = forced_alerts(Page([forced(3, unsaved=[])], [], 3))
    assert f"{UNSAVED}: none found. Find out" in alert.text


def test_an_unsaved_line_is_made_printable_and_cut_to_the_limit() -> None:
    (alert,) = forced_alerts(Page([forced(3, unsaved=["a\x1bb" + "x" * 400])], [], 3))
    assert f"{UNSAVED}: a?b{'x' * 297}. Find out" in alert.text


@pytest.mark.parametrize(
    "changed",
    [
        {"session": 7},
        {"session": "a\x00b"},
        {"session": "a" * 129},
        {"cycle": "5f0c"},
        {"agent": ""},
        {"agent": "Not A Name"},
        {"rung": "top"},
        {"status": "left alone"},
        {"closed": 1},
        {"shown_for": "75"},
        {"shown_for": -1},
        {"began": 1_800_000_000_000},
        {"began": "then"},
        {"unsaved": "x"},
        {"unsaved": [1]},
        {"unread_places": "0"},
        {"unread_places": -1},
    ],
)
def test_a_forced_end_that_cannot_be_read_is_still_reported_by_its_row(
    changed: dict[str, object],
) -> None:
    page = Page([forced(5, **changed)], [Problem(6, "invalid event body")], 6)
    assert forced_alerts(page) == [
        Alert(
            f"slimemold-history-row-{seq}",
            f"clock history row {seq} records a forced end of a session and cannot be read",
            seq,
        )
        for seq in (5, 6)
    ]


def test_a_forced_end_missing_a_field_is_reported_by_its_row() -> None:
    whole = forced(5).entry
    body = {key: value for key, value in whole.body.items() if key != "status"}
    (alert,) = forced_alerts(Page([Record(5, replace(whole, body=body))], [], 5))
    assert alert.key == "slimemold-history-row-5"


def test_damaged_state_events_become_deduplicated_alerts() -> None:
    fp = "0123456789abcdef"
    stopped = Record(
        4,
        Entry(
            1_800_000_000,
            "run_4",
            None,
            "event",
            {
                "event": "state-file-damaged",
                "at": 1_800_000_000,
                "file": "parked.json",
                "rule": "stop",
                "reason": "invalid JSON",
                "fingerprint": fp,
            },
        ),
    )
    stopped_again = Record(
        5,
        Entry(
            1_800_000_300,
            "run_5",
            None,
            "event",
            {
                "event": "state-file-damaged",
                "at": 1_800_000_300,
                "file": "parked.json",
                "rule": "stop",
                "reason": "invalid JSON",
                "fingerprint": fp,
            },
        ),
    )
    moved = Record(
        6,
        Entry(
            1_800_000_000,
            "run_6",
            None,
            "event",
            {
                "event": "state-file-damaged",
                "at": 1_800_000_000,
                "file": "pulls.json",
                "rule": "start-empty",
                "reason": "unexpected shape",
                "fingerprint": fp,
                "moved_to": "pulls.json.damaged-20270115-080000",
            },
        ),
    )
    bad = Record(
        7,
        Entry(
            1_800_000_000,
            "run_7",
            None,
            "event",
            {"event": "state-file-damaged", "at": 1_800_000_000, "file": "bad"},
        ),
    )
    assert damaged_alerts(Page([stopped, stopped_again, moved, bad], [], 7)) == [
        Alert(
            f"slimemold-state-parked.json-{fp}-2027-01-15",
            "parked.json is damaged (invalid JSON); its round stopped and the file was left alone.",
            5,
        ),
        Alert(
            f"slimemold-state-pulls.json-{fp}-2027-01-15",
            "pulls.json is damaged (unexpected shape); moved aside to "
            "pulls.json.damaged-20270115-080000 and started empty.",
            6,
        ),
        Alert(
            "slimemold-history-row-7",
            "clock history row 7 records a damaged state file and cannot be read",
            7,
        ),
    ]


def test_no_alerts_file_means_alerting_is_off(tmp_path: Path) -> None:
    assert load_room(tmp_path / "alerts.toml") is None


def test_the_room_is_read_from_the_alerts_file(tmp_path: Path) -> None:
    path = tmp_path / "alerts.toml"
    path.write_text('room = "alerts"\n')
    assert load_room(path) == "alerts"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "room = 5\n",
        'room = "--help"\n',
        'room = "alerts now"\n',
        'room = "alerts"\ncommand = ["/bin/sh"]\n',
    ],
)
def test_a_malformed_alerts_file_is_refused(text: str, tmp_path: Path) -> None:
    path = tmp_path / "alerts.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match="expected only room"):
        load_room(path)


def test_a_saved_position_is_read_back_and_a_missing_one_is_none(tmp_path: Path) -> None:
    path = tmp_path / "alerts.json"
    assert load_position(path) is None
    save_position(path, 7)
    assert load_position(path) == 7


@pytest.mark.parametrize("text", ["", '{"after": 1', "[]", '{"after": "7"}', '{"after": true}'])
def test_a_damaged_position_is_an_error_and_is_left_alone(text: str, tmp_path: Path) -> None:
    path = tmp_path / "alerts.json"
    path.write_text(text)
    with pytest.raises(ValueError, match="unreadable alert position"):
        load_position(path)
    assert path.read_text() == text


def test_only_an_ok_reply_with_exit_zero_counts_as_sent() -> None:
    outcome(0, '{"ok": true, "id": 3}', "")
    for printed in ["", "sent", '{"ok": false}', "[]"]:
        with pytest.raises(RuntimeError, match="send exited 0"):
            outcome(0, printed, "")


def reply(code: str) -> str:
    return json.dumps({"ok": False, "error": {"code": code, "message": "m", "permanent": True}})


@pytest.mark.parametrize(
    ("code", "status"), [("send_failed", "undeliverable"), ("send_uncertain", "uncertain")]
)
def test_an_outcome_stagedoor_keeps_against_the_key_is_final(code: str, status: str) -> None:
    with pytest.raises(Retained, match=f"{code}: m") as caught:
        outcome(3, reply(code), "")
    assert caught.value.status == status


def test_any_other_failure_is_retried() -> None:
    with pytest.raises(RuntimeError, match="send exited 3: unknown_room"):
        outcome(3, reply("unknown_room"), "")
    for code in ("send_failed", "send_uncertain"):
        with pytest.raises(RuntimeError, match=f"send exited 3: {code}"):
            outcome(3, reply(code).replace('"permanent": true', '"permanent": false'), "")
    with pytest.raises(RuntimeError, match="send exited 1: no socket"):
        outcome(1, "", "no socket\n")


class Stuck:
    pid = 4242
    stdin = stdout = stderr = None

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.waits: list[float | None] = []

    def communicate(self, text: str, timeout: float) -> tuple[str, str]:
        raise subprocess.TimeoutExpired("stagedoor", timeout)

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        raise subprocess.TimeoutExpired("stagedoor", timeout or 0)


def test_a_sender_that_survives_being_killed_is_waited_for_once_with_a_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[Stuck] = []
    killed: list[tuple[int, int]] = []

    def start(*args: object, **kwargs: object) -> Stuck:
        started.append(Stuck())
        return started[-1]

    monkeypatch.setattr("slimemold.alerts.subprocess.Popen", start)
    monkeypatch.setattr("slimemold.alerts.os.killpg", lambda pid, sig: killed.append((pid, sig)))
    with pytest.raises(RuntimeError, match="timed out after 10 seconds"):
        send("room", Alert("key", "text", 1), {})
    assert (started[0].waits, killed) == ([CLEANUP_TIMEOUT], [(4242, signal.SIGKILL)])
