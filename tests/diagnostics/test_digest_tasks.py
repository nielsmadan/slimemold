import hashlib
import json
import os
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import pytest

from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.diagnostics import digest_tasks
from slimemold.diagnostics.digest import task_settings


def task(number: int, title: str = "A task", **fields: object) -> dict[str, object]:
    return {
        "uid": f"private-{number}",
        "key": f"P-{number}",
        "title": title,
        "state": "done",
        "fields": fields,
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
        self.finished.write_text(document([]))
        self.sender = home / "sender"
        self.sender.write_text(
            '#!/bin/sh\ncat > "$HOME/attempt"\n'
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

    def switch(self, *, extra: str = "") -> None:
        (self.config / digest_tasks.CONFIG).write_text(
            f"finished_command={json.dumps(['cat', str(self.finished)])}\n{extra}"
        )

    def run(self, day: int, hour: int = 9) -> str:
        attempt = self.home / "attempt"
        attempt.unlink(missing_ok=True)
        _cmd_clock_jobs.send_digest(self.paths, datetime(2026, 1, day, hour))
        return attempt.read_text() if attempt.exists() else ""


@pytest.fixture
def daily(tmp_path: Path) -> Daily:
    return Daily(tmp_path)


def test_counts_finished_and_asked_tasks_and_tracks_memory(daily: Daily) -> None:
    daily.finished.write_text(document([task(1, requested_by="operator")]))
    daily.switch(extra='asked_field="requested_by"\nasked_value="operator"\n')
    assert daily.run(1, 7) == ""
    assert not daily.memory.exists()

    first = daily.run(1)
    assert "Tasks done: 0" in first
    assert "asked for" not in first
    assert json.loads(daily.memory.read_bytes()) == {"seen": [uid(1)], "batch": None, "staged": []}

    daily.finished.write_text(
        document(
            [
                task(1, requested_by="operator"),
                task(2, requested_by="operator"),
                task(3, requested_by="agent"),
                task(4),
            ]
        )
    )
    second = daily.run(2)
    assert "Tasks done: 3 (1 asked for by the operator)" in second
    assert set(json.loads(daily.memory.read_bytes())["seen"]) == {uid(1), uid(2), uid(3), uid(4)}

    daily.finished.write_text(
        document(
            [
                task(1, requested_by="operator"),
                task(2, requested_by="operator"),
                task(3, requested_by="agent"),
                task(4),
                task(5),
                task(6, requested_by="  "),
            ]
        )
    )
    third = daily.run(3)
    assert "Tasks done: 2" in third
    assert "asked for" not in third

    daily.finished.write_text(
        document(
            [
                task(1, requested_by="operator"),
                task(2, requested_by="operator"),
                task(3, requested_by="agent"),
                task(4),
                task(5),
                task(6, requested_by="  "),
                task(7, requested_by="agent"),
            ]
        )
    )
    fourth = daily.run(4)
    assert "Tasks done: 1 (0 asked for by the operator)" in fourth


def test_without_asked_keys_omits_asked_count(daily: Daily) -> None:
    daily.finished.write_text(document([task(1)]))
    daily.run(1)
    daily.finished.write_text(document([task(1), task(2)]))
    text = daily.run(2)
    assert "Tasks done: 1\n" in text or text.endswith("Tasks done: 1")
    assert "asked for" not in text


def test_old_keys_in_digest_tasks_file_emit_event(
    daily: Daily, capsys: pytest.CaptureFixture[str]
) -> None:
    daily.switch(
        extra='plan_command=["cat"]\nsurplus_command=["cat"]\nowner_field="who"\norder_field="n"\n'
    )
    daily.run(1)
    event = json.loads(capsys.readouterr().err)
    assert (event["event"], event["status"], event["file"], event["keys"]) == (
        "digest",
        "old-key-ignored",
        "digest-tasks.toml",
        ["plan_command", "surplus_command", "owner_field", "order_field"],
    )


def test_legacy_surplus_fields_are_tolerated_on_load_and_omitted_on_save(daily: Daily) -> None:
    daily.memory.write_text(
        json.dumps(
            {
                "seen": [uid(1)],
                "batch": None,
                "staged": [],
                "surplus_seen": [uid(9)],
                "surplus_staged": [],
            }
        )
    )
    loaded = digest_tasks.load(daily.memory)
    assert loaded == digest_tasks.Memory(seen=(uid(1),), batch=None, staged=())
    digest_tasks.save(daily.memory, loaded)
    saved = json.loads(daily.memory.read_text())
    assert set(saved) == {"seen", "batch", "staged"}


def test_preview_write_false_does_not_create_or_update_memory(daily: Daily) -> None:
    daily.finished.write_text(document([task(1), task(2)]))
    result = digest_tasks.prepare(
        daily.config / digest_tasks.CONFIG,
        daily.memory,
        daily.paths.env,
        "2026-01-01",
        initialized=False,
        write=False,
    )
    assert result is not None and result.done == 0
    assert not daily.memory.exists()

    digest_tasks.save(daily.memory, digest_tasks.Memory(seen=(uid(1),)))
    before = daily.memory.read_text()
    next_result = digest_tasks.prepare(
        daily.config / digest_tasks.CONFIG,
        daily.memory,
        daily.paths.env,
        "2026-01-02",
        initialized=True,
        write=False,
    )
    assert next_result is not None and next_result.done == 1
    assert daily.memory.read_text() == before


def test_failed_command_reports_unavailable_and_old_task_file_ignored(
    daily: Daily, capsys: pytest.CaptureFixture[str]
) -> None:
    daily.switch()
    (daily.config / "digest.toml").write_text(
        'room="sample"\nat="08:00"\n[tasks]\nfinished_command=["/nonexistent"]\n'
    )
    text = daily.run(1)
    assert "Tasks done: unavailable" in text
    err = json.loads(capsys.readouterr().err)
    assert (err["event"], err["status"], err["file"]) == (
        "digest",
        "old-task-file-ignored",
        "digest-tasks.toml",
    )


def test_undeliverable_keeps_seen_and_same_day_toggle_stays_reserved(daily: Daily) -> None:
    daily.run(1)
    daily.finished.write_text(document([task(1)]))
    (daily.home / "fail").write_text(
        json.dumps(
            {"ok": False, "error": {"code": "send_failed", "permanent": True, "message": "x"}}
        )
    )
    daily.run(2)
    assert json.loads(daily.memory.read_bytes())["seen"] == []
    assert (daily.state / digest_tasks.DAY).read_text().strip() == "2026-01-02"
    (daily.home / "fail").unlink()
    (daily.state / "digest.json").unlink()
    assert daily.run(2) == ""
    assert "Tasks done: 1" in daily.run(3)
    assert json.loads(daily.memory.read_bytes())["seen"] == [uid(1)]


def test_transient_retry_settles_batch_without_rerunning_command(daily: Daily) -> None:
    daily.run(1)
    daily.finished.write_text(document([task(1)]))
    (daily.home / "fail").write_text("temporary failure\n")
    daily.run(2)
    staged = json.loads(daily.memory.read_bytes())
    assert staged["seen"] == [] and staged["batch"] is not None
    daily.finished.write_text("not json")
    (daily.home / "fail").unlink()
    assert "Tasks done: 1" in daily.run(2)
    assert json.loads(daily.memory.read_bytes()) == {"seen": [uid(1)], "batch": None, "staged": []}


def test_damaged_day_fence_refuses_new_draft_but_allows_saved_retry(daily: Daily) -> None:
    (daily.state / digest_tasks.DAY).write_text("not-a-date\n")
    with pytest.raises(ValueError, match="unreadable digest task day"):
        _cmd_clock_jobs.deliver_digest(daily.paths, datetime(2026, 1, 2, 9))
    assert daily.run(2) == ""

    daily.finished.write_text(document([task(1)]))
    (daily.state / digest_tasks.DAY).write_text("2026-01-01\n")
    digest_tasks.save(daily.memory, digest_tasks.Memory(seen=()))
    (daily.home / "fail").write_text("temp\n")
    daily.run(2)
    (daily.state / digest_tasks.DAY).write_text("not-a-date\n")
    (daily.home / "fail").unlink()
    assert "Tasks done: 1" in daily.run(2)


def test_missing_initialized_memory_and_corrupt_settle_log_error(
    daily: Daily, capsys: pytest.CaptureFixture[str]
) -> None:
    (daily.state / digest_tasks.DAY).write_text("2026-01-01\n")
    assert "Tasks done: unavailable" in daily.run(2)

    daily.finished.write_text(document([task(1)]))
    digest_tasks.save(daily.memory, digest_tasks.Memory(seen=()))
    (daily.home / "fail").write_text("temp\n")
    daily.run(3)
    daily.memory.write_text("{corrupt")
    (daily.home / "fail").unlink()
    capsys.readouterr()
    assert "Tasks done: 1" in daily.run(3)
    assert "task-memory-unreadable" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("rows", "match"),
    [
        (["bad"], "invalid task"),
        ([{"uid": " ", "key": "k", "title": "t", "fields": {}}], "invalid task"),
        ([task(1, requested_by="a"), task(1, requested_by="b")], "conflicting tasks"),
        ([task(i) for i in range(digest_tasks.MAX_ROWS + 1)], "too many tasks"),
    ],
)
def test_tasks_validates_rows_conflicts_and_limits(rows: list[object], match: str) -> None:
    config = task_settings(
        {
            "finished_command": ["/bin/true"],
            "asked_field": "requested_by",
            "asked_value": "a",
        }
    )
    with pytest.raises((TypeError, ValueError), match=match):
        digest_tasks.tasks(rows, config)


def test_one_task_listed_twice_under_two_keys_still_counts_once() -> None:
    config = task_settings({"finished_command": ["cat"]})
    first = task(1)
    assert len(digest_tasks.tasks([first, {**first, "key": "P-other"}], config)) == 1
