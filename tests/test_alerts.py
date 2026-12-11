import json
import signal
import subprocess
from pathlib import Path

import pytest

from slimemold.alerts import (
    CLEANUP_TIMEOUT,
    Alert,
    Retained,
    alerts,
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
