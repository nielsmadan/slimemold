import json
import threading
import time
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from reviews.test_waiting import DAY, HOUR, Waits, digest_of, keys, requested, task, utc
from reviews.test_waiting import waits as waits  # noqa: PLC0414
from reviews.test_work import NOW, pull
from reviews.test_work import fleet as fleet  # noqa: PLC0414
from slimemold.cli import main
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.diagnostics import digest
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.diagnostics.digest import Sources, draft, load_settings
from slimemold.reviews import pull_list, waiting
from slimemold.reviews.github import Requests
from slimemold.reviews.updates import Entry, Leftover
from slimemold.runtime import store


def snooze_cmd(
    waits: Waits,
    capsys: pytest.CaptureFixture[str],
    key: str,
    until: str,
    *,
    at: int | None = None,
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    now = waits.clock if at is None else at
    waits.patch.setattr(time, "time", lambda: float(now))
    code = main(
        [
            "waiting",
            "snooze",
            key,
            "--until",
            until,
            "--config",
            str(waits.fleet.root / "poll.toml"),
            "--state-dir",
            str(waits.fleet.state),
        ]
    )
    waits.patch.setattr(time, "time", lambda: float(waits.clock))
    out = capsys.readouterr().out.strip()
    return code, json.loads(out)


def unsnooze_cmd(
    waits: Waits,
    capsys: pytest.CaptureFixture[str],
    key: str,
    *,
    at: int | None = None,
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    now = waits.clock if at is None else at
    waits.patch.setattr(time, "time", lambda: float(now))
    code = main(
        [
            "waiting",
            "unsnooze",
            key,
            "--config",
            str(waits.fleet.root / "poll.toml"),
            "--state-dir",
            str(waits.fleet.state),
        ]
    )
    waits.patch.setattr(time, "time", lambda: float(waits.clock))
    out = capsys.readouterr().out.strip()
    return code, json.loads(out)


def history_events(state: Path) -> list[dict[str, Any]]:
    path = state / store.NAME
    if not path.exists():
        return []
    page = store.read(path)
    return [dict(r.entry.body) for r in page.records if r.entry.kind == "event"]


def test_snooze_replace_and_unsnooze_contract(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(30, ago=2 * DAY),))
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()

    # Snooze PR with timezone offset and different case; list spelling is preserved.
    until_ts = NOW + DAY
    until_offset = datetime.fromtimestamp(until_ts, tz=timezone(timedelta(hours=2))).isoformat()
    expected_until = utc(until_ts)
    code, said = snooze_cmd(waits, capsys, "O/Project#30", until_offset)
    assert code == 0
    assert said == {
        "event": "waiting-snooze",
        "status": "snoozed",
        "key": "o/project#30",
        "until": expected_until,
        "snoozed_at": utc(NOW),
        "at": NOW,
    }

    shown = waits.shown(capsys)
    assert shown["complete"] is True
    assert shown["problems"] == []
    assert keys(shown) == ["P-1"]
    assert shown["snoozed"] == [
        {
            "kind": "pull",
            "key": "o/project#30",
            "title": "Change 30",
            "url": "https://github.com/o/project/pull/30",
            "owner": "lead",
            "since": utc(NOW - 2 * DAY),
            "reason": None,
            "needs": None,
            "until": expected_until,
            "snoozed_at": utc(NOW),
        }
    ]

    # Replace earlier snooze time.
    later = utc(NOW + 2 * DAY)
    code, said = snooze_cmd(waits, capsys, "o/project#30", later, at=NOW + 60)
    assert code == 0
    assert said == {
        "event": "waiting-snooze",
        "status": "snoozed",
        "key": "o/project#30",
        "until": later,
        "snoozed_at": utc(NOW + 60),
        "at": NOW + 60,
    }
    assert waits.shown(capsys, at=NOW + 60)["snoozed"][0]["until"] == later

    # Unsnooze with different case returns list spelling and removes the file when empty.
    code, said = unsnooze_cmd(waits, capsys, "O/PROJECT#30", at=NOW + 120)
    assert code == 0
    assert said == {
        "event": "waiting-unsnooze",
        "status": "unsnoozed",
        "key": "o/project#30",
        "at": NOW + 120,
    }
    assert not (waits.fleet.state / waiting.SNOOZES).exists()
    assert keys(waits.shown(capsys, at=NOW + 120)) == ["o/project#30", "P-1"]

    # Unsnooze again reports not-snoozed with exit 0.
    code, said = unsnooze_cmd(waits, capsys, "o/project#30", at=NOW + 180)
    assert code == 0
    assert said == {
        "event": "waiting-unsnooze",
        "status": "not-snoozed",
        "key": "o/project#30",
        "at": NOW + 180,
    }

    # History recorded snoozes and unsnooze (not not-snoozed).
    events = [
        (e["event"], e["status"], e["key"])
        for e in history_events(waits.fleet.state)
        if e["event"] in ("waiting-snooze", "waiting-unsnooze")
    ]
    assert events == [
        ("waiting-snooze", "snoozed", "o/project#30"),
        ("waiting-snooze", "snoozed", "o/project#30"),
        ("waiting-unsnooze", "unsnoozed", "o/project#30"),
    ]


def test_snooze_refusals_and_argument_errors(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    # list-unavailable before any poll.
    code, said = snooze_cmd(waits, capsys, "P-1", utc(NOW + HOUR))
    assert code == 1
    assert said == {
        "event": "waiting-snooze",
        "status": "refused",
        "reason": "list-unavailable",
        "key": "P-1",
        "at": NOW,
    }

    # unsnooze works without waiting.json.
    code, said = unsnooze_cmd(waits, capsys, "P-1")
    assert code == 0
    assert said["status"] == "not-snoozed"

    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()

    # unknown-key (including wrong case for a task key).
    for bad_key in ("P-99", "p-1"):
        code, said = snooze_cmd(waits, capsys, bad_key, utc(NOW + HOUR))
        assert code == 1
        assert said["status"] == "refused"
        assert said["reason"] == "unknown-key"
        assert said["key"] == bad_key

    # until-past (past and exact now).
    for bad_time in (utc(NOW - 1), utc(NOW)):
        code, said = snooze_cmd(waits, capsys, "P-1", bad_time)
        assert code == 1
        assert said["status"] == "refused"
        assert said["reason"] == "until-past"

    # until-too-far (> 7 days); exact 7 days succeeds.
    code, said = snooze_cmd(waits, capsys, "P-1", utc(NOW + 7 * DAY + 1))
    assert code == 1
    assert said["status"] == "refused"
    assert said["reason"] == "until-too-far"

    code, said = snooze_cmd(waits, capsys, "P-1", utc(NOW + 7 * DAY))
    assert code == 0
    assert said["status"] == "snoozed"

    # Wrong arguments exit 2 (naive timestamp without offset, missing --until, empty key).
    for argv in (
        ["waiting", "snooze", "P-1", "--until", "2026-12-26T08:00:00"],
        ["waiting", "snooze", "P-1", "--until", "not-a-time"],
        ["waiting", "snooze", "P-1"],
        ["waiting", "snooze", "   ", "--until", utc(NOW + HOUR)],
        ["waiting", "unsnooze", ""],
    ):
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2

    assert (
        main(["waiting", "unsnooze", "P-1", "--as-clock", "--state-dir", str(waits.fleet.state)])
        == 1
    )


def test_snooze_returns_at_exact_until_time_and_poll_clears_it(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    until = NOW + HOUR
    code, _ = snooze_cmd(waits, capsys, "P-1", utc(until))
    assert code == 0
    snooze_file = waits.fleet.state / waiting.SNOOZES
    before_bytes = snooze_file.read_bytes()

    # One second before until: still snoozed.
    shown = waits.shown(capsys, at=until - 1)
    assert keys(shown) == []
    assert [item["key"] for item in shown["snoozed"]] == ["P-1"]

    # At exact until: back in items, reading does not modify the snooze file.
    shown = waits.shown(capsys, at=until)
    assert keys(shown) == ["P-1"]
    assert shown["snoozed"] == []
    assert snooze_file.read_bytes() == before_bytes

    # Poll clears the expired snooze and records an ended event.
    waits.poll(at=until)
    assert not snooze_file.exists()
    ended = [
        e
        for e in history_events(waits.fleet.state)
        if e.get("event") == "waiting-snooze" and e.get("status") == "ended"
    ]
    assert ended == [
        {
            "event": "waiting-snooze",
            "status": "ended",
            "key": "P-1",
            "reason": "expired",
            "at": until,
        }
    ]


def test_snooze_ends_on_changed_since_changed_reason_and_left_list(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(30, ago=2 * DAY),))
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper",)),
        task(2, state="blocked", why="waits for Ada to pick"),
    )
    waits.poll()
    for key in ("o/project#30", "P-1", "P-2"):
        assert snooze_cmd(waits, capsys, key, utc(NOW + DAY))[0] == 0

    # PR has a newer review request (since changed), P-2 has a new hold reason, P-1 left the list.
    waits.answer = Requests((requested(30, ago=HOUR),))
    waits.fleet.tasks(task(2, state="blocked", why="waits for Ada to approve"))
    waits.poll(at=NOW + 300)

    shown = waits.shown(capsys, at=NOW + 300)
    assert keys(shown) == ["o/project#30", "P-2"]
    assert shown["snoozed"] == []
    assert not (waits.fleet.state / waiting.SNOOZES).exists()
    ended = {
        (e["key"], e["reason"])
        for e in history_events(waits.fleet.state)
        if e.get("event") == "waiting-snooze" and e.get("status") == "ended"
    }
    assert ended == {
        ("o/project#30", "changed"),
        ("P-2", "changed"),
        ("P-1", "left"),
    }


LONG = "waits for Ada to pick " + "one of the many colours " * 20


@pytest.mark.parametrize(
    ("snoozed", "reason", "same"),
    [
        pytest.param(LONG[:199] + "…", LONG, True, id="cut-by-an-earlier-build"),
        pytest.param(LONG[:199] + "…", "Now " + LONG, False, id="cut-text-changed"),
        pytest.param(LONG[:199] + "…", LONG[:199], False, id="cut-text-shortened"),
        pytest.param(LONG, LONG + "or none", False, id="whole-text-changed-at-its-end"),
        pytest.param(LONG[:200], LONG, False, id="whole-text-continued"),
        pytest.param(LONG[:199] + "…", None, False, id="reason-removed"),
        pytest.param(None, LONG, False, id="reason-added"),
    ],
)
def test_a_snoozed_reason_matches_whole_or_as_an_earlier_build_cut_it(
    snoozed: str | None, reason: str | None, same: bool
) -> None:
    assert waiting.same_reason(snoozed, reason) is same


def test_a_snooze_set_before_the_whole_reason_was_stored_goes_on(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(task(2, state="blocked", why=LONG))
    waits.poll()
    assert snooze_cmd(waits, capsys, "P-2", utc(NOW + DAY))[0] == 0
    path = waits.fleet.state / waiting.SNOOZES
    data = json.loads(path.read_text())
    data["snoozes"][0]["reason"] = LONG[:199] + "…"
    path.write_text(json.dumps(data))

    waits.poll(at=NOW + 300)

    assert {s.key for s in waiting.load_snoozes(path)} == {"P-2"}
    snoozed = waits.shown(capsys, at=NOW + 300)["snoozed"]
    assert [item["reason"] for item in snoozed] == [LONG.strip()]


def test_bad_reading_never_ends_snooze_on_since_reason_or_left(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    # PR #30 comes from both search (with since) and listed (since=None); PR #31 from unwatched repo.
    waits.fleet.pulls(pull(30, "Both", waiting_for=pull_list.Waiting("maintainer", "keeper")))
    waits.answer = Requests(
        (
            requested(30, ago=2 * DAY),
            requested(31, ago=DAY, repo="other/repo", checks="FAILURE"),
        )
    )
    waits.fleet.tasks(task(2, state="blocked", why="waits for Ada to pick"))
    waits.poll()

    for key in ("o/project#30", "other/repo#31", "P-2"):
        assert snooze_cmd(waits, capsys, key, utc(NOW + DAY))[0] == 0

    # Search is cut: #30 is missing from search (so merged falls back to listed with since=None),
    # #31 has checks=SUCCESS (reason changes from FAILING_CHECKS to None) and is cut/partial,
    # tasks fail to read (TASKS_UNREAD). None of the snoozes may end!
    waits.answer = Requests(
        (requested(31, ago=DAY, repo="other/repo", checks="SUCCESS"),), cut=True
    )
    waits.fleet.tasks(command=["false"])
    waits.poll(at=NOW + 300)

    snooze_file = waits.fleet.state / waiting.SNOOZES
    assert {s.key for s in waiting.load_snoozes(snooze_file)} == {
        "o/project#30",
        "other/repo#31",
        "P-2",
    }
    shown = waits.shown(capsys, at=NOW + 300)
    assert keys(shown) == []
    assert {item["key"] for item in shown["snoozed"]} == {"o/project#30", "other/repo#31", "P-2"}

    # Search completely fails while #31 is absent from listed -> #31 stays snoozed even though
    # absent from the failed reading, and returns to snoozed once search recovers.
    waits.answer = Requests((), cut=True)
    waits.poll(at=NOW + 600)
    assert {s.key for s in waiting.load_snoozes(snooze_file)} == {
        "o/project#30",
        "other/repo#31",
        "P-2",
    }

    # Pulls unreadable/partial while search is clean: PR snoozes still do not end on left/changed.
    (waits.fleet.state / "pulls.json").unlink()
    waits.answer = Requests((requested(30, ago=HOUR),))
    waits.poll(at=NOW + 900)
    assert {s.key for s in waiting.load_snoozes(snooze_file)} == {
        "o/project#30",
        "other/repo#31",
        "P-2",
    }

    # Tasks unreadable names (NAMES_UNREAD): task snooze does not end.
    waits.names("not valid toml =\n")
    waits.fleet.tasks()
    waits.poll(at=NOW + 1200)
    assert "P-2" in {s.key for s in waiting.load_snoozes(snooze_file)}


def test_snoozing_a_pull_request_keeps_its_linked_task_hidden(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(30, ago=DAY),))
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper",), where="https://github.com/o/project/pull/30")
    )
    waits.poll()
    assert keys(waits.shown(capsys)) == ["o/project#30"]

    assert snooze_cmd(waits, capsys, "o/project#30", utc(NOW + DAY))[0] == 0
    shown = waits.shown(capsys)
    assert keys(shown) == []
    assert [item["key"] for item in shown["snoozed"]] == ["o/project#30"]


def test_damaged_json_is_reported_on_read_and_replaced_on_write_and_poll(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    snooze_file = waits.fleet.state / waiting.SNOOZES
    snooze_file.write_text("{damaged json")

    # work --json keeps all items in items, snoozed empty, problem listed, complete false.
    shown = waits.shown(capsys)
    assert shown["complete"] is False
    assert waiting.SNOOZES_UNREAD in shown["problems"]
    assert keys(shown) == ["P-1"]
    assert shown["snoozed"] == []

    # snooze treats damaged JSON as empty and replaces it.
    code, said = snooze_cmd(waits, capsys, "P-1", utc(NOW + HOUR))
    assert code == 0
    assert said["status"] == "snoozed"
    assert waits.shown(capsys)["complete"] is True

    # unsnooze treats damaged JSON as empty and unlinks it.
    snooze_file.write_text("{damaged json")
    code, said = unsnooze_cmd(waits, capsys, "P-1")
    assert code == 0
    assert said["status"] == "not-snoozed"
    assert not snooze_file.exists()

    # poll treats damaged JSON as empty and unlinks it.
    snooze_file.write_text("{damaged json")
    waits.poll(at=NOW + 60)
    assert not snooze_file.exists()


def snoozes_of_size(size: int) -> tuple[waiting.Snooze, ...]:
    entry = waiting.Snooze("task", "P-1", utc(NOW + DAY), utc(NOW), utc(NOW), "字")
    data = {"version": waiting.SNOOZE_VERSION, "snoozes": [asdict(entry)]}
    bare = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()) + 1
    return (replace(entry, reason="字" + "x" * (size - bare)),)


def test_a_snoozed_list_that_fills_the_file_is_read_back(tmp_path: Path) -> None:
    path = tmp_path / waiting.SNOOZES
    full = snoozes_of_size(waiting.SNOOZE_LIMIT)

    waiting.save_snoozes(path, full)

    assert path.stat().st_size == waiting.SNOOZE_LIMIT
    assert waiting.load_snoozes(path) == full


def test_a_snoozed_list_too_large_to_read_leaves_the_stored_one(tmp_path: Path) -> None:
    path = tmp_path / waiting.SNOOZES
    before = snoozes_of_size(400)
    waiting.save_snoozes(path, before)

    with pytest.raises(waiting.SnoozeError, match="no room for another snoozed item"):
        waiting.save_snoozes(path, snoozes_of_size(waiting.SNOOZE_LIMIT + 1))

    assert waiting.load_snoozes(path) == before


def test_foreign_version_and_unopenable_file_stay_untouched_and_error(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    snooze_file = waits.fleet.state / waiting.SNOOZES
    foreign = json.dumps({"version": 99, "snoozes": []}) + "\n"
    snooze_file.write_text(foreign)

    shown = waits.shown(capsys)
    assert shown["complete"] is False
    assert waiting.SNOOZES_UNREAD in shown["problems"]
    assert keys(shown) == ["P-1"]
    assert shown["snoozed"] == []

    code, said = snooze_cmd(waits, capsys, "P-1", utc(NOW + HOUR))
    assert code == 1
    assert said["status"] == "error"
    assert "error" in said
    assert snooze_file.read_text() == foreign

    code, said = unsnooze_cmd(waits, capsys, "P-1")
    assert code == 1
    assert said["status"] == "error"
    assert "error" in said
    assert snooze_file.read_text() == foreign

    waits.poll(at=NOW + 60)
    assert snooze_file.read_text() == foreign

    # Unopenable file (directory) also stays untouched and errors.
    snooze_file.unlink()
    snooze_file.mkdir()
    assert waits.shown(capsys)["complete"] is False
    assert snooze_cmd(waits, capsys, "P-1", utc(NOW + HOUR))[0] == 1
    assert unsnooze_cmd(waits, capsys, "P-1")[0] == 1
    assert snooze_file.is_dir()


def test_concurrent_commands_serialize_under_waiting_lock_and_respect_limit(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper",)),
        task(2, who="lead", tags=("for-keeper",)),
    )
    waits.poll()
    lock_path = waits.fleet.state / waiting.LOCK
    entered = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with alerts_lock(lock_path):
            entered.set()
            release.wait(2.0)

    # Second command waits for the lock and succeeds once released.
    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert entered.wait(2.0)
    timer = threading.Timer(0.15, release.set)
    timer.start()
    try:
        code, said = snooze_cmd(waits, capsys, "P-1", utc(NOW + HOUR))
    finally:
        timer.cancel()
        release.set()
        holder.join(2.0)
    assert code == 0
    assert said["status"] == "snoozed"

    # Two concurrent snooze threads persist both keys without losing either.
    results: list[int] = []

    def run_one(key: str) -> None:
        results.append(
            main(
                [
                    "waiting",
                    "snooze",
                    key,
                    "--until",
                    utc(NOW + HOUR),
                    "--config",
                    str(waits.fleet.root / "poll.toml"),
                    "--state-dir",
                    str(waits.fleet.state),
                ]
            )
        )

    t1 = threading.Thread(target=run_one, args=("P-1",))
    t2 = threading.Thread(target=run_one, args=("P-2",))
    t1.start()
    t2.start()
    t1.join(5.0)
    t2.join(5.0)
    assert results == [0, 0]
    assert {s.key for s in waiting.load_snoozes(waits.fleet.state / waiting.SNOOZES)} == {
        "P-1",
        "P-2",
    }

    # Lock held past LOCK_WAIT returns status: "error" with exit 1.
    waits.patch.setattr(waiting, "LOCK_WAIT", 0.05)
    entered.clear()
    release.clear()
    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert entered.wait(2.0)
    try:
        code, said = snooze_cmd(waits, capsys, "P-1", utc(NOW + HOUR))
    finally:
        release.set()
        holder.join(2.0)
    assert code == 1
    assert said["status"] == "error"


def test_a_snooze_does_not_end_because_the_bot_field_appears(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.pulls(
        pull(14, "Waits for the keeper", waiting_for=pull_list.Waiting("maintainer", "keeper"))
    )
    waits.answer = Requests((requested(30),))
    waits.poll()
    assert snooze_cmd(waits, capsys, "o/project#30", utc(NOW + DAY))[0] == 0

    # A later round learns who opened the pull request; the snooze stands and says it.
    waits.answer = Requests((requested(30, bot="dependabot"),))
    waits.poll(at=NOW + 60)

    shown = waits.shown(capsys, at=NOW + 60)
    assert [entry["key"] for entry in shown["snoozed"]] == ["o/project#30"]
    assert shown["snoozed"][0]["bot"] == "dependabot"
    assert [item["key"] for item in shown["items"]] == ["o/project#14"]


def test_digest_with_some_only_and_without_snoozed_items_and_saved_digest(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(30, ago=DAY),))
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()

    # Without snoozed items.
    text = digest_of(waits)
    assert "o/project#30" in text
    assert "P-1" in text
    assert "snoozed:" not in text

    # With some snoozed items; snoozed PR is also omitted from dependency updates.
    assert snooze_cmd(waits, capsys, "o/project#30", utc(NOW + DAY))[0] == 0
    updates = {"o/project": Entry(NOW, (Leftover("o/project", 30, "major"),), False)}
    listed = waiting.current(waits.fleet.root / "poll.toml", waits.fleet.state, waits.clock)
    text = digest_of(waits, Sources({}, updates=updates, waiting=listed))
    assert "P-1" in text
    assert "\n1 snoozed: o/project#30" in text
    assert "Dependency updates waiting for you:" not in text

    # With only snoozed items.
    assert snooze_cmd(waits, capsys, "P-1", utc(NOW + DAY))[0] == 0
    text = digest_of(waits)
    assert "Nothing is waiting for you.\n2 snoozed: P-1, o/project#30" in text

    # A saved digest is sent as it is even after unsnoozing.
    config_home = waits.fleet.root / "xdg-config"
    config = config_home / "slimemold" / "digest.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('room = "digest"\nat = "00:00"\n')
    settings = load_settings(config, waits.fleet.root)
    assert settings is not None
    listed = waiting.current(waits.fleet.root / "poll.toml", waits.fleet.state, waits.clock)
    saved = draft(settings, None, Sources({}, waiting=listed), datetime.fromtimestamp(NOW))
    digest.save_progress(waits.fleet.state / "digest.json", saved)
    assert unsnooze_cmd(waits, capsys, "P-1")[0] == 0

    sent: list[tuple[str, str, str]] = []

    def record_send(_p: object, room: str, key: str, body: str) -> bool:
        sent.append((room, key, body))
        return True

    waits.patch.setattr(_cmd_clock_jobs, "send_digest_part", record_send)
    paths = _cmd_common.ClockPaths(waits.fleet.root, config_home, waits.fleet.state, {}, None)
    _cmd_clock_jobs.deliver_digest(paths, datetime.fromtimestamp(NOW))
    assert len(sent) == 1
    assert "Nothing is waiting for you.\n2 snoozed: P-1, o/project#30" in sent[0][2]


def test_older_build_beside_new_snooze_file_reads_waiting_json_unchanged(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(30, ago=DAY),))
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    raw_before = (waits.fleet.state / waiting.NAME).read_text()

    assert snooze_cmd(waits, capsys, "o/project#30", utc(NOW + DAY))[0] == 0
    assert (waits.fleet.state / waiting.NAME).read_text() == raw_before

    # An older build ignores waiting-snoozes.json and reads waiting.json with all items visible.
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    data = json.loads(raw_before)
    assert data["version"] == waiting.VERSION
    assert set(data) == {
        "version",
        "maintainer",
        "search",
        "listed",
        "tasks",
        "search_started_at",
        "tasks_started_at",
    }
    old_view: dict[str, Any] = waiting.document(stored, NOW)
    assert [item["key"] for item in old_view["items"]] == ["o/project#30", "P-1"]


def test_a_snoozed_task_keeps_the_state_of_its_linked_pull_request(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.pulls(pull(20, "Draft", state="draft", agent="lead"))
    waits.fleet.tasks(task(1, tags=("for-keeper",), where="https://github.com/o/project/pull/20"))
    waits.answer = Requests(())
    waits.poll()

    code, _ = snooze_cmd(waits, capsys, "P-1", utc(NOW + HOUR))

    assert code == 0
    assert [(i["kind"], i["pull_state"]) for i in waits.shown(capsys)["snoozed"]] == [
        ("task", "draft")
    ]
