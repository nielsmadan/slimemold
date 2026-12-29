import hashlib
import json
import os
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import pytest

from fixtures.rules_fixture import Checkout, sync_config
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.diagnostics import digest_tasks
from slimemold.reviews import task_list


def task(number: int, title: str = "A task", **fields: object) -> dict[str, object]:
    return {
        "uid": f"private-{number}",
        "key": f"P-{number}",
        "title": title,
        "state": "any",
        "fields": fields,
        "ignored": "private text",
    }


def document(rows: Sequence[object]) -> str:
    return json.dumps({"schema_version": 1, "tasks": rows})


def uid(number: int) -> str:
    return hashlib.sha256(f"private-{number}".encode()).hexdigest()


class Daily:
    def __init__(self, home: Path):
        self.home = home
        self.config = home / "config/slimemold"
        self.config.mkdir(parents=True)
        self.state = home / "clock"
        self.state.mkdir()
        self.memory = self.state / digest_tasks.STATE
        self.finished = home / "finished"
        self.plan = home / "plan"
        self.finished.write_text(document([]))
        self.plan.write_text(document([]))
        self.sender = home / "sender"
        self.sender.write_text(
            '#!/bin/sh\ncat > "$HOME/attempt"\nprintf "%s\\n" "$@" > "$HOME/args"\n'
            'if [ -f "$HOME/fail" ]; then cat "$HOME/fail"; exit 1; fi\n'
            """echo '{"ok": true}'\n"""
        )
        self.sender.chmod(0o700)
        self.paths = _cmd_common.ClockPaths(
            home,
            self.config.parent,
            self.state,
            {"HOME": str(home), "PATH": os.defpath},
            str(self.sender),
        )
        (self.config / "digest.toml").write_text('room="sample"\nat="08:00"\n')
        self.switch()

    def switch(self, finished: Sequence[str] | None = None) -> None:
        (self.config / digest_tasks.CONFIG).write_text(
            f"finished_command={json.dumps(finished or ['cat', str(self.finished)])}\n"
            f"plan_command={json.dumps(['cat', str(self.plan)])}\n"
            'owner_field="assignee"\norder_field="rank"\n'
        )

    def run(self, day: int, hour: int = 9) -> str:
        attempt = self.home / "attempt"
        attempt.unlink(missing_ok=True)
        _cmd_clock_jobs.send_digest(self.paths, datetime(2026, 1, day, hour))
        return attempt.read_text() if attempt.exists() else ""


@pytest.fixture
def daily(tmp_path: Path) -> Daily:
    return Daily(tmp_path)


def test_only_a_fresh_due_digest_runs_commands_and_uses_their_lists(daily: Daily) -> None:
    daily.finished.write_text(document([task(9)]))
    daily.plan.write_text(
        document([task(5), task(11, rank=1), task(6, rank=-0.5), task(2, assignee="ann", rank=1)])
    )
    probe = daily.home / "reads"
    daily.switch(
        ["sh", "-c", 'echo read >> "$1"; cat "$2"', "fixture", str(probe), str(daily.finished)]
    )
    assert daily.run(1, 7) == ""
    assert not probe.exists()
    assert daily.run(1) == (
        "Slime Mold, Thursday 2026-01-01\n\nNo task was closed since the last digest.\n\n"
        "The plan, in order:\nP-6 A task\nP-2 A task (ann)\nP-11 A task\nP-5 A task"
    )
    assert json.loads(daily.memory.read_bytes())["seen"] == [uid(9)]
    daily.finished.write_text(document([task(9, "Renamed"), task(1, "Fold maps", assignee="ann")]))
    assert daily.run(1) == ""
    assert probe.read_text().splitlines() == ["read"]
    assert (
        daily.run(2).split("\n\n")[1]
        == "Tasks closed since the last digest:\n- P-1 Fold maps (ann)"
    )
    assert daily.run(3).split("\n\n")[1] == "No task was closed since the last digest."
    assert json.loads(daily.memory.read_bytes())["seen"] == [uid(9), uid(1)]


def test_a_failed_send_retries_the_saved_message_with_its_own_uids(daily: Daily) -> None:
    daily.run(1)
    daily.finished.write_text(document([task(1)]))
    fail = daily.home / "fail"
    fail.touch()
    attempted = daily.run(2)
    key = (daily.home / "args").read_bytes()
    assert json.loads(daily.memory.read_bytes()) == {
        "seen": [],
        "batch": json.loads((daily.state / "digest.json").read_bytes())["pending"]["task_batch"],
        "staged": [uid(1)],
    }
    daily.switch(["sh", "-c", 'touch "$HOME/unexpected-read"'])
    fail.unlink()
    assert daily.run(3) == attempted
    assert (daily.home / "args").read_bytes() == key
    assert not (daily.home / "unexpected-read").exists()
    daily.switch()
    daily.finished.write_text(document([task(1), task(2)]))
    assert daily.run(4).split("\n\n")[1] == "Tasks closed since the last digest:\n- P-2 A task"


def test_an_undeliverable_message_does_not_consume_its_tasks(daily: Daily) -> None:
    daily.run(1)
    daily.finished.write_text(document([task(1)]))
    fail = daily.home / "fail"
    fail.write_text(json.dumps({"error": {"code": "send_failed", "permanent": True}}))
    daily.run(2)
    assert json.loads(daily.memory.read_bytes())["seen"] == []
    fail.unlink()
    assert daily.run(3).split("\n\n")[1] == "Tasks closed since the last digest:\n- P-1 A task"


def test_crash_after_delivery_leaves_identical_message_for_keyed_retry(
    daily: Daily,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daily.run(1)
    daily.finished.write_text(document([task(1)]))

    def interrupted(*args: object, **kwargs: object) -> None:
        raise OSError("fixture: stopped after send")

    with monkeypatch.context() as patch:
        patch.setattr(digest_tasks, "settle", interrupted)
        attempted = daily.run(2)
    assert json.loads((daily.state / "digest.json").read_bytes())["pending"]["text"] == attempted
    first_key = (daily.home / "args").read_bytes()
    assert daily.run(2) == attempted
    assert (daily.home / "args").read_bytes() == first_key
    assert daily.run(3).split("\n\n")[1] == "No task was closed since the last digest."


@pytest.mark.parametrize(
    "failure",
    ["unavailable", "exit", "timeout", "bytes", "rows", "json", "schema", "task", "second"],
)
def test_failed_read_withholds_both_sections_and_preserves_memory(
    daily: Daily, failure: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    daily.finished.write_text(document([task(1)]))
    daily.run(1)
    before = daily.memory.read_bytes()
    with (daily.config / "digest.toml").open("a") as out:
        out.write('[next]\nsample="~/notes"\n')
    (daily.home / "notes").write_text("## Next\nKeep going.\n")
    match failure:
        case "unavailable":
            daily.switch([str(daily.home / "absent")])
        case "exit":
            daily.switch(["sh", "-c", "echo private-text >&2; exit 1"])
        case "timeout":
            monkeypatch.setattr(task_list, "SECONDS", 0.3)
            daily.switch(["sh", "-c", 'sleep 2; cat "$1"', "fixture", str(daily.finished)])
        case "bytes":
            daily.finished.write_text(document([task(2, "x" * (2 * 1024**2))]))
            daily.switch(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())",
                    str(daily.finished),
                ]
            )
        case "rows":
            daily.finished.write_text(document([task(2)] * 5_001))
        case "json":
            daily.finished.write_text("private-text")
        case "schema":
            daily.finished.write_text('{"schema_version":true,"tasks":[]}')
        case "task":
            daily.finished.write_text(document([None]))
        case "second":
            daily.finished.write_text(document([task(2)]))
            daily.plan.write_bytes(b"\xff")
    assert daily.run(2) == (
        "Slime Mold, Friday 2026-01-02\n\n"
        "The task lists could not be read, so what was finished and the plan are missing.\n\n"
        "Next:\nsample: Keep going."
    )
    assert daily.memory.read_bytes() == before
    assert capsys.readouterr().err == ""


def test_only_safe_fields_reach_the_message(daily: Daily) -> None:
    daily.run(1)
    rows = [
        task(1, "`a\n\tb\x00\x1b\u202ec\udc00`", assignee="unsafe\nowner"),
        task(2, "`\t", assignee="sample"),
        task(3, "use\r\n" + "x" * 800_000, assignee="ok-2"),
        task(4, "Safe") | {"key": "unsafe\nkey"},
    ]
    daily.finished.write_text(document(rows))
    expected = ["- Safe", "- P-3 use " + "x" * 135 + "… (ok-2)", "- P-2", "- P-1 a bc"]
    assert daily.run(2).split("\n\n")[1].splitlines()[1:] == expected
    assert json.loads(daily.memory.read_bytes()) == {
        "seen": [uid(i) for i in (4, 3, 2, 1)],
        "batch": None,
        "staged": [],
    }


def test_overflow_shows_newest_first_counts_the_rest_and_does_not_carry_over(daily: Daily) -> None:
    daily.run(1)
    rows = [task(i, "x" * 140) for i in range(16)]
    daily.finished.write_text(document(rows))
    daily.plan.write_text(document(rows))
    _, finished, plan = daily.run(2).split("\n\n")
    assert len(finished) <= 700 and len(plan) <= 1000
    assert plan.splitlines()[-1] == "and 10 more open items"
    printed = [line.split()[1] for line in finished.splitlines() if line.startswith("- ")]
    assert printed == [f"P-{i}" for i in range(15, 15 - len(printed), -1)]
    assert 0 < len(printed) < 16
    assert finished.splitlines()[-1] == f"and {16 - len(printed)} more"
    assert set(json.loads(daily.memory.read_bytes())["seen"]) == {uid(i) for i in range(16)}
    assert daily.run(3).split("\n\n")[1] == "No task was closed since the last digest."


def test_stored_pending_backlog_from_earlier_version_is_shown_newest_first_and_cleared(
    daily: Daily,
) -> None:
    # Seed digest-tasks.json as written by the previous version: 4 already reported, 164 pending.
    daily.memory.write_text(
        json.dumps({"seen": [uid(i) for i in range(1, 5)], "batch": None, "staged": []}) + "\n"
    )
    (daily.state / digest_tasks.DAY).write_text("2026-01-01\n")
    rows = [
        task(i, f"Closed task {i:03} " + "d" * 110)
        | {"updated": f"2026-01-01T{i // 60:02}:{i % 60:02}:00Z"}
        for i in range(1, 169)
    ]
    # Put an older-numbered task with the latest updated timestamp to prove timestamp wins.
    rows[9] = task(10, "Recently closed older task " + "d" * 100) | {
        "updated": "2026-01-02T07:55:00Z"
    }
    daily.finished.write_text(document(rows))
    finished = daily.run(2).split("\n\n")[1]
    lines = finished.splitlines()
    printed = [line.split()[1] for line in lines if line.startswith("- ")]
    assert printed[0] == "P-10"
    assert printed[1:] == [f"P-{i}" for i in range(168, 168 - (len(printed) - 1), -1)]
    assert lines[-1] == f"and {164 - len(printed)} more"
    stored = json.loads(daily.memory.read_bytes())
    assert set(stored.keys()) == {"seen", "batch", "staged"}
    assert stored["batch"] is None and stored["staged"] == []
    assert set(stored["seen"]) == {uid(i) for i in range(1, 169)}
    assert daily.run(3).split("\n\n")[1] == "No task was closed since the last digest."


def test_closed_tasks_order_valid_timestamps_first_and_tiebreak_by_reverse_command_order(
    daily: Daily,
) -> None:
    daily.run(1)
    rows = [
        task(1, "No timestamp first"),
        task(2, "Tied timestamp first") | {"updated": "2026-01-02T05:00:00Z"},
        task(3, "Malformed timestamp") | {"updated": "not-a-timestamp"},
        task(4, "Tied timestamp second") | {"updated": "2026-01-02T05:00:00Z"},
        task(5, "Newest timestamp") | {"updated": "2026-01-02T06:00:00Z"},
        task(6, "No timestamp second"),
    ]
    daily.finished.write_text(document(rows))
    assert closed(daily.run(2)) == ["P-5", "P-4", "P-2", "P-6", "P-3", "P-1"]


@pytest.mark.parametrize("enabled", [True, False])
def test_retry_without_staged_tasks_ignores_damaged_optional_memory(
    daily: Daily, enabled: bool
) -> None:
    if not enabled:
        (daily.config / digest_tasks.CONFIG).unlink()
    os.mkfifo(daily.memory)
    fail = daily.home / "fail"
    fail.touch()
    attempted = daily.run(1)
    assert attempted == (
        "Slime Mold, Thursday 2026-01-01\n\n" + digest_tasks.UNREADABLE
        if enabled
        else "Slime Mold, Thursday 2026-01-01"
    )
    fail.unlink()
    assert daily.run(1) == attempted
    assert json.loads((daily.state / "digest.json").read_bytes())["pending"] is None
    assert daily.run(2).startswith("Slime Mold, Friday")


def test_failed_staging_preserves_other_sections_and_carries_tasks_forward(
    daily: Daily,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daily.run(1)
    daily.finished.write_text(document([task(2)]))
    before = daily.memory.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(digest_tasks, "MEMORY_BYTES", len(before))
        assert digest_tasks.UNREADABLE in daily.run(2)
    assert daily.memory.read_bytes() == before
    assert daily.run(3).split("\n\n")[1] == "Tasks closed since the last digest:\n- P-2 A task"


def test_corrupt_memory_after_staging_does_not_hold_future_digests(
    daily: Daily, capsys: pytest.CaptureFixture[str]
) -> None:
    daily.run(1)
    daily.finished.write_text(document([task(2)]))
    fail = daily.home / "fail"
    fail.touch()
    saved = daily.run(2)
    fail.unlink()
    daily.memory.write_bytes(b"damaged")
    capsys.readouterr()
    assert daily.run(2) == saved
    assert json.loads(capsys.readouterr().err)["status"] == "task-memory-unreadable"
    assert daily.run(3).endswith(digest_tasks.UNREADABLE)
    assert daily.memory.read_bytes() == b"damaged"


def use_keyed_sender(daily: Daily) -> None:
    daily.sender.write_text(
        '#!/bin/sh\nset -eu\ncat > "$HOME/attempt"\n'
        'post="$HOME/$6"\nif [ -f "$post" ]; then echo \'{"ok":true,"repeated":true}\'; '
        'else cp "$HOME/attempt" "$post"; echo \'{"ok":true}\'; fi\n'
    )


def test_reenabling_digest_keeps_the_days_sender_key_reserved(daily: Daily) -> None:
    use_keyed_sender(daily)
    daily.run(1)
    daily.finished.write_text(document([task(1)]))
    daily.run(2)
    first = daily.home / "slimemold-digest-2026-01-02"
    assert first.read_text().split("\n\n")[1] == "Tasks closed since the last digest:\n- P-1 A task"
    config = daily.config / "digest.toml"
    original = config.read_bytes()
    config.unlink()
    assert daily.run(2) == ""
    assert not (daily.state / "digest.json").exists()
    config.write_bytes(original)
    daily.finished.write_text(document([task(1), task(2)]))
    assert daily.run(2) == ""
    assert json.loads(daily.memory.read_bytes())["seen"] == [uid(1)]
    daily.run(3)
    second = daily.home / "slimemold-digest-2026-01-03"
    assert (
        second.read_text().split("\n\n")[1] == "Tasks closed since the last digest:\n- P-2 A task"
    )


@pytest.mark.parametrize(("key_day", "retry_day"), [(2, 3), (3, 2)], ids=["late", "clock-back"])
def test_a_saved_retry_reserves_both_the_key_day_and_delivery_day(
    daily: Daily, monkeypatch: pytest.MonkeyPatch, key_day: int, retry_day: int
) -> None:
    use_keyed_sender(daily)
    daily.run(1)
    daily.finished.write_text(document([task(1)]))

    def stop_before_reservation(*args: object, **kwargs: object) -> None:
        raise SystemExit(75)

    with monkeypatch.context() as patch:
        patch.setattr(_cmd_clock_jobs, "replace_file", stop_before_reservation)
        with pytest.raises(SystemExit):
            daily.run(key_day)
    saved = json.loads((daily.state / "digest.json").read_bytes())["pending"]
    assert daily.run(retry_day) == saved["text"]
    assert (daily.home / f"slimemold-digest-{saved['date']}").read_text() == saved["text"]
    daily.finished.write_text(document([task(1), task(2)]))
    assert daily.run(3) == ""
    daily.run(4)
    posted = (daily.home / "slimemold-digest-2026-01-04").read_text()
    assert posted.split("\n\n")[1] == "Tasks closed since the last digest:\n- P-2 A task"


def test_lost_initialized_memory_holds_unreported_work_until_restored(
    daily: Daily, capsys: pytest.CaptureFixture[str]
) -> None:
    daily.run(1)
    backup = daily.memory.read_bytes()
    rows = [task(i, "x" * 140) for i in range(9)]
    daily.finished.write_text(document(rows))
    fail = daily.home / "fail"
    fail.touch()
    pending = daily.run(2)
    assert "and 5 more" in pending
    daily.memory.unlink()
    fail.unlink()
    capsys.readouterr()
    assert daily.run(2) == pending
    assert json.loads(capsys.readouterr().err)["status"] == "task-memory-unreadable"
    daily.finished.write_text(document([*rows, task(9)]))
    assert daily.run(3).endswith(digest_tasks.UNREADABLE)
    assert not daily.memory.exists()
    daily.memory.write_bytes(backup)
    day4 = daily.run(4)
    assert closed(day4) == ["P-9", "P-8", "P-7", "P-6", "P-5"]
    assert "and 5 more" in day4
    assert set(json.loads(daily.memory.read_bytes())["seen"]) == {uid(i) for i in range(10)}
    assert daily.run(5).split("\n\n")[1] == "No task was closed since the last digest."


def test_saved_message_can_retry_with_a_damaged_day_record(daily: Daily) -> None:
    daily.run(1)
    daily.finished.write_text(document([task(1)]))
    fail = daily.home / "fail"
    fail.touch()
    pending = daily.run(2)
    fence = daily.state / digest_tasks.DAY
    fence.write_bytes(b"damaged")
    fail.unlink()
    assert daily.run(2) == pending
    assert json.loads(daily.memory.read_bytes())["seen"] == [uid(1)]
    assert fence.read_bytes() == b"damaged"


class Definitions:
    def __init__(self, daily: Daily):
        self.daily = daily
        self.checkout = Checkout(daily.home / "definitions", daily.config / "config.toml")
        (self.checkout.repo / "agents").mkdir(parents=True)
        self.checkout.git("init", "-q")
        sync_config(self.checkout.config, "../../definitions/agents", [])

    def both_as_one(self) -> bytes:
        return (
            (self.daily.config / "digest.toml").read_bytes()
            + b"[tasks]\n"
            + (self.daily.config / digest_tasks.CONFIG).read_bytes()
        )

    def install(self, data: bytes, *args: str) -> None:
        self.checkout.source("digest.toml", data)
        assert self.checkout.pin(self.checkout.commit(), *args) == 0
        assert (self.daily.config / "digest.toml").is_symlink()


def closed(text: str) -> list[str]:
    return [line.split()[1] for line in text.splitlines() if line.startswith("- P-")]


def test_switching_to_the_installed_file_repeats_and_loses_no_task(
    daily: Daily, capsys: pytest.CaptureFixture[str]
) -> None:
    definitions = Definitions(daily)
    daily.run(1)
    rows = [task(i, "x" * 140) for i in range(16)]
    daily.finished.write_text(document(rows))
    printed = closed(daily.run(2))
    assert 0 < len(printed) < 16
    memory = daily.memory.read_bytes()
    reserved = (daily.state / digest_tasks.DAY).read_bytes()
    definitions.install(definitions.both_as_one(), "--overwrite-rules")
    assert daily.memory.read_bytes() == memory
    assert daily.run(2) == ""
    assert (daily.state / digest_tasks.DAY).read_bytes() == reserved
    daily.finished.write_text(document([*rows, task(16)]))
    assert closed(daily.run(3)) == ["P-16"]
    (daily.config / digest_tasks.CONFIG).unlink()
    capsys.readouterr()
    assert daily.run(4).split("\n\n")[1] == "No task was closed since the last digest."
    assert capsys.readouterr().err == ""
    assert set(json.loads(daily.memory.read_bytes())["seen"]) == {uid(i) for i in range(17)}


def test_a_digest_saved_before_the_switch_goes_out_unchanged(daily: Daily) -> None:
    definitions = Definitions(daily)
    daily.run(1)
    daily.finished.write_text(document([task(1)]))
    fail = daily.home / "fail"
    fail.touch()
    saved = daily.run(2)
    key = (daily.home / "args").read_bytes()
    definitions.install(definitions.both_as_one(), "--overwrite-rules")
    fail.unlink()
    assert daily.run(2) == saved
    assert (daily.home / "args").read_bytes() == key
    assert daily.run(3).split("\n\n")[1] == "No task was closed since the last digest."


@pytest.mark.parametrize("left", ["different", "damaged", "a dangling link"])
def test_the_installed_task_lists_win_over_a_left_over_file(
    daily: Daily, left: str, capsys: pytest.CaptureFixture[str]
) -> None:
    definitions = Definitions(daily)
    daily.run(1)
    definitions.install(definitions.both_as_one(), "--overwrite-rules")
    old = daily.config / digest_tasks.CONFIG
    match left:
        case "different":
            daily.switch(["sh", "-c", 'touch "$HOME/unexpected-read"'])
        case "damaged":
            old.write_text("not toml [")
        case "a dangling link":
            old.unlink()
            old.symlink_to("absent")
        case _:
            raise AssertionError(left)
    daily.finished.write_text(document([task(1)]))
    capsys.readouterr()
    assert daily.run(2, hour=7) == ""
    assert capsys.readouterr().err == ""
    assert closed(daily.run(2)) == ["P-1"]
    assert not (daily.home / "unexpected-read").exists()
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [(line["event"], line["status"], line["file"]) for line in logged] == [
        ("digest", "old-task-file-ignored", "digest-tasks.toml")
    ]


def test_the_installed_file_sets_the_plan_its_owners_and_its_order(daily: Daily) -> None:
    definitions = Definitions(daily)
    daily.run(1)
    data = definitions.both_as_one()
    (daily.config / digest_tasks.CONFIG).unlink()
    definitions.install(data, "--overwrite-rules")
    daily.plan.write_text(document([task(5), task(11, rank=2), task(2, assignee="ann", rank=1)]))
    assert daily.run(2).split("\n\n")[2] == (
        "The plan, in order:\nP-2 A task (ann)\nP-11 A task\nP-5 A task"
    )


def test_an_installed_file_without_task_lists_keeps_reading_the_old_file(
    daily: Daily, capsys: pytest.CaptureFixture[str]
) -> None:
    definitions = Definitions(daily)
    daily.run(1)
    definitions.install((daily.config / "digest.toml").read_bytes())
    daily.finished.write_text(document([task(1)]))
    capsys.readouterr()
    assert closed(daily.run(2)) == ["P-1"]
    assert capsys.readouterr().err == ""


def test_surplus_command_names_newly_started_tasks_once_and_omits_when_empty(daily: Daily) -> None:
    surplus = daily.home / "surplus"
    surplus.write_text(document([task(9, "Already running")]))
    (daily.config / digest_tasks.CONFIG).write_text(
        f"finished_command={json.dumps(['cat', str(daily.finished)])}\n"
        f"plan_command={json.dumps(['cat', str(daily.plan)])}\n"
        f"surplus_command={json.dumps(['cat', str(surplus)])}\n"
        'owner_field="assignee"\norder_field="rank"\n'
    )
    first = daily.run(1)
    assert "Tasks started because of a surplus:" not in first
    assert json.loads(daily.memory.read_bytes())["surplus_seen"] == [uid(9)]

    surplus.write_text(
        document(
            [
                task(9, "Already running"),
                task(12, "Backfill cache", assignee="ann"),
                task(14, "Tidy logs", assignee="lee"),
            ]
        )
    )
    second = daily.run(2)
    sections = second.split("\n\n")
    assert sections[2] == (
        "Tasks started because of a surplus:\n- P-14 Tidy logs (lee)\n- P-12 Backfill cache (ann)"
    )
    assert set(json.loads(daily.memory.read_bytes())["surplus_seen"]) == {uid(9), uid(12), uid(14)}

    third = daily.run(3)
    assert "Tasks started because of a surplus:" not in third


def test_surplus_command_on_existing_memory_reports_current_tasks_and_retries_on_failure(
    daily: Daily,
) -> None:
    daily.run(1)
    assert "surplus_seen" not in json.loads(daily.memory.read_bytes())

    surplus = daily.home / "surplus"
    surplus.write_text(document([task(20, "Started today", assignee="ann")]))
    (daily.config / digest_tasks.CONFIG).write_text(
        f"finished_command={json.dumps(['cat', str(daily.finished)])}\n"
        f"plan_command={json.dumps(['cat', str(daily.plan)])}\n"
        f"surplus_command={json.dumps(['cat', str(surplus)])}\n"
        'owner_field="assignee"\norder_field="rank"\n'
    )
    fail = daily.home / "fail"
    fail.touch()
    attempted = daily.run(2)
    assert "Tasks started because of a surplus:\n- P-20 Started today (ann)" in attempted
    assert json.loads(daily.memory.read_bytes())["surplus_staged"] == [uid(20)]
    assert "surplus_seen" not in json.loads(daily.memory.read_bytes())

    fail.unlink()
    assert daily.run(3) == attempted
    assert json.loads(daily.memory.read_bytes())["surplus_seen"] == [uid(20)]
    assert "surplus_staged" not in json.loads(daily.memory.read_bytes())


def test_surplus_seen_keeps_returning_tasks_and_bounds_old_gone_uids(
    daily: Daily, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(digest_tasks, "MAX_ROWS", 3)
    surplus = daily.home / "surplus"
    (daily.config / digest_tasks.CONFIG).write_text(
        f"finished_command={json.dumps(['cat', str(daily.finished)])}\n"
        f"plan_command={json.dumps(['cat', str(daily.plan)])}\n"
        f"surplus_command={json.dumps(['cat', str(surplus)])}\n"
        'owner_field="assignee"\norder_field="rank"\n'
    )
    surplus.write_text(document([task(1), task(2)]))
    daily.run(1)

    # Task 1 temporarily disappears (e.g. moved out of doing/done), task 3 appears.
    surplus.write_text(document([task(2), task(3)]))
    assert "- P-3 A task" in daily.run(2)
    assert json.loads(daily.memory.read_bytes())["surplus_seen"] == [uid(1), uid(2), uid(3)]

    # Task 1 returns: still remembered so it is not named twice.
    surplus.write_text(document([task(1), task(2), task(3)]))
    assert "Tasks started because of a surplus:" not in daily.run(3)

    # Tasks 1 and 2 disappear while 4 and 5 appear: oldest gone UID (1) is dropped once over cap.
    surplus.write_text(document([task(3), task(4)]))
    assert "- P-4 A task" in daily.run(4)
    surplus.write_text(document([task(3), task(4), task(5)]))
    assert "- P-5 A task" in daily.run(5)
    seen = json.loads(daily.memory.read_bytes())["surplus_seen"]
    assert uid(1) not in seen
    assert {uid(3), uid(4), uid(5)} <= set(seen)
    assert len(seen) <= 3


def test_failed_surplus_command_withholds_task_sections_and_preserves_memory(daily: Daily) -> None:
    daily.run(1)
    before = daily.memory.read_bytes()
    (daily.config / digest_tasks.CONFIG).write_text(
        f"finished_command={json.dumps(['cat', str(daily.finished)])}\n"
        f"plan_command={json.dumps(['cat', str(daily.plan)])}\n"
        f"surplus_command={json.dumps([str(daily.home / 'absent')])}\n"
        'owner_field="assignee"\norder_field="rank"\n'
    )
    assert daily.run(2) == (
        "Slime Mold, Friday 2026-01-02\n\n"
        "The task lists could not be read, so what was finished and the plan are missing."
    )
    assert daily.memory.read_bytes() == before
