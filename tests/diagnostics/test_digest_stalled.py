import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Self

import pytest

from diagnostics.test_digest_standing import CROWD, HEADING, full, text
from reviews.test_poll_stalled import HOUR, Clock
from reviews.test_work import stamp
from slimemold import cli
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.diagnostics.digest_stalled import DAY, Overdue
from slimemold.reviews import poll_stalled, stalled_probe, work
from slimemold.scheduler.clock_io import BOARD_SECONDS, JSON, ServiceError, Services


@pytest.fixture(autouse=True)
def without_the_waiting_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_cmd_clock_jobs, "listed_waiting", lambda paths, now: None)


class DigestClock(Clock):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.digest_config = self.config.with_name("digest.toml")
        self.digest_config.write_text('room = "digest"\nat = "00:00"\n')
        self.progress = self.state / "digest.json"
        self.service(frozenset({"lead", "birch"}))
        self.reads = 0
        self.fraction = 0.0
        self.after_read: Callable[[], None] = lambda: None
        read_tasks = work.read_tasks

        class Date(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> Self:
                return cls.fromtimestamp(self.now + self.fraction, tz)

        def read(
            path: Path, env: Mapping[str, str], now: int
        ) -> tuple[work.Source[work.Tasks], work.Settings | None]:
            self.reads += 1
            result = read_tasks(path, env, now)
            self.after_read()
            return result

        def empty_recovery(_: Services, *args: str, timeout: float = BOARD_SECONDS) -> JSON:
            assert args[:5] == (
                "callboard",
                "--as",
                "slimemold-clock",
                "admin",
                "recovery-candidates",
            )
            return {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "candidates": [],
                "next_cursor": None,
                "incomplete": False,
                "skipped": [],
            }

        patch.setattr(Services, "call", empty_recovery)
        patch.setattr(_cmd_common, "datetime", Date)
        patch.setattr(work, "read_tasks", read)

    def nudge(self) -> str:
        assert cli.main(["nudge", "--as-clock", "--apply"]) == 0
        return self.alerts[-1][2] if self.alerts else ""

    def due(self) -> None:
        self.progress.unlink(missing_ok=True)


@pytest.fixture
def daily(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DigestClock:
    return DigestClock(tmp_path, monkeypatch)


def test_a_mark_gets_a_full_day_before_the_list_is_read(daily: DigestClock) -> None:
    assert daily.run() == 0
    before = daily.reads
    daily.now += DAY - 1
    assert HEADING not in daily.nudge()
    assert daily.reads == before
    daily.due()
    daily.now += 1
    assert daily.nudge().split("\n\n")[1:] == [f"{HEADING}\nP-1: lead, 1 day"]
    assert daily.reads == before + 1


@pytest.mark.parametrize("route", ["sync", "policy"])
def test_owner_outside_either_recipient_list_reaches_digest(daily: DigestClock, route: str) -> None:
    if route == "sync":
        daily.recipients("birch")
    else:
        daily.service(frozenset({"birch"}))
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    [mark] = daily.ledger().marks.values()
    assert (mark.at, mark.reason, daily.dms) == (daily.now, poll_stalled.OUTSIDE, [])
    daily.now += HOUR
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert list(daily.ledger().marks.values()) == [mark]
    daily.now = mark.at + DAY
    assert daily.nudge().split("\n\n")[1:] == [f"{HEADING}\nP-1: lead, 1 day"]


def test_third_failure_starts_its_own_day(daily: DigestClock) -> None:
    daily.refuse = ServiceError("fixture delivery failed")
    assert daily.run() == 0
    daily.now += HOUR
    assert daily.run() == 0
    daily.now += HOUR
    assert daily.run() == 1
    daily.refuse = None
    [mark] = daily.ledger().marks.values()
    assert (mark.reason, mark.at) == (poll_stalled.EXHAUSTED, daily.now)
    daily.now += DAY
    assert daily.nudge().split("\n\n")[1:] == [f"{HEADING}\nP-1: lead, 1 day"]


@pytest.mark.parametrize("change", ["owner", "phase", "update", "absent", "fresh"])
def test_only_the_same_in_progress_revision_is_shown(daily: DigestClock, change: str) -> None:
    daily.tasks(daily.item(1), daily.item(2))
    assert daily.run() == 0
    digest_at = daily.now + DAY
    first, second = daily.item(1), daily.item(2)
    match change:
        case "owner":
            first = daily.item(1, owner="birch")
        case "phase":
            first = daily.item(1, state="blocked")
        case "update":
            first = daily.item(1, updated=stamp(daily.now))
        case "fresh":
            first = daily.item(3)
    daily.tasks(*((second,) if change == "absent" else (first, second)))
    daily.now = digest_at
    assert daily.nudge().split("\n\n")[1:] == [f"{HEADING}\nP-2: lead, 1 day"]


def test_due_digest_ignores_activity_and_reads_the_ledger_without_its_writer_lock(
    daily: DigestClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert daily.run() == 0
    daily.now += DAY
    daily.broken = True
    monkeypatch.setattr(stalled_probe, "processes", lambda: pytest.fail("digest probed processes"))
    original = daily.ledger_path.read_bytes()
    before = daily.ledger_path.stat()
    reports = daily.reports
    with alerts_lock(daily.state / poll_stalled.LOCK):
        assert daily.nudge().split("\n\n")[1:] == [f"{HEADING}\nP-1: lead, 1 day"]
    after = daily.ledger_path.stat()
    assert (after.st_ino, after.st_mtime_ns, daily.ledger_path.read_bytes(), daily.reports) == (
        before.st_ino,
        before.st_mtime_ns,
        original,
        reports,
    )


@pytest.mark.parametrize("source", ["ledger", "list", "work"])
def test_unreadable_inputs_leave_one_short_sentence(daily: DigestClock, source: str) -> None:
    assert daily.run() == 0
    daily.now += DAY
    {"ledger": daily.ledger_path, "list": daily.listed, "work": daily.work}[source].write_text("{")
    assert daily.nudge().split("\n\n")[1:] == ["Stalled tasks could not be read."]


@pytest.mark.parametrize("gate", ["not-due", "no-rule", "no-marks", "pending-receipt"])
def test_no_task_command_without_a_due_digest_and_an_aged_mark(
    daily: DigestClock, gate: str
) -> None:
    if gate == "pending-receipt":
        daily.handed = "bh_0123456789ab"
        daily.wake = "pending"
        assert daily.run() == 0
        assert len(daily.ledger().pending) == 1
    elif gate != "no-marks":
        assert daily.run() == 0
    daily.now += DAY
    if gate == "not-due":
        next_day = datetime.fromtimestamp(daily.now + DAY)
        daily.now = int(next_day.replace(hour=10, minute=0).timestamp())
        daily.digest_config.write_text('room = "digest"\nat = "23:59"\n')
    elif gate == "no-rule":
        daily.switch.unlink()
    reads = daily.reads
    delivered = daily.nudge()
    assert HEADING not in delivered and "Stalled tasks could not be read." not in delivered
    assert daily.reads == reads
    assert len(daily.alerts) == (0 if gate == "not-due" else 1)


def test_digest_orders_and_ages_tasks_by_update_not_by_mark(daily: DigestClock) -> None:
    older = daily.item(1, age=2 * DAY)
    newer = daily.item(2)
    daily.tasks(newer)
    assert daily.run() == 0
    daily.now += DAY
    daily.tasks(newer, older)
    assert daily.run() == 0
    daily.now += DAY
    reads = daily.reads
    delivered = daily.nudge()
    assert delivered.split("\n\n")[1:] == [f"{HEADING}\nP-1: lead, 4 days\nP-2: lead, 2 days"]
    assert daily.nudge() == delivered
    assert (daily.reads, len(daily.alerts)) == (reads + 1, 1)


def test_displayed_age_counts_full_days_at_a_fractional_boundary(daily: DigestClock) -> None:
    update = stamp(daily.now - 2 * HOUR).removesuffix("Z") + ".500Z"
    daily.tasks(daily.item(1, updated=update))
    assert daily.run() == 0
    daily.now += 2 * DAY - 2 * HOUR
    daily.fraction = 0.75
    assert daily.nudge().split("\n\n")[1:] == [f"{HEADING}\nP-1: lead, 2 days"]


@pytest.mark.parametrize("conflicting_updates", [False, True])
def test_a_key_that_became_ambiguous_is_not_shown(
    daily: DigestClock, conflicting_updates: bool
) -> None:
    first, second = daily.item(1), daily.item(2)
    daily.tasks(first, second)
    assert daily.run() == 0
    prefix = stamp(daily.now - HOUR).removesuffix("Z")
    keys = [daily.item(3, key="P-1", updated=prefix + ".1Z")]
    if conflicting_updates:
        keys.append(daily.item(3, key="P-1", updated=prefix + ".2Z"))
    daily.tasks(first, second, *keys)
    daily.now += DAY
    assert daily.nudge().split("\n\n")[1:] == [f"{HEADING}\nP-2: lead, 1 day"]


def test_unencodable_task_uid_does_not_hide_unrelated_digest_sections(daily: DigestClock) -> None:
    assert daily.run() == 0
    daily.tasks(daily.item(1), daily.item(2, uid="\ud800"))
    notes = daily.config.with_name("notes.md")
    notes.write_text("## Next\n\nOther work\n")
    with daily.digest_config.open("a") as config:
        config.write(f"[next]\nsample = {json.dumps(str(notes))}\n")
    daily.now += DAY
    delivered = daily.nudge()
    assert "Stalled tasks could not be read." in delivered
    assert "Other work" in delivered


@pytest.mark.parametrize("changed", ["mark", "rule", "settings"])
def test_source_changes_during_list_read_do_not_publish_old_evidence(
    daily: DigestClock, changed: str
) -> None:
    assert daily.run() == 0
    daily.now += DAY

    def changed_source() -> None:
        if changed == "rule":
            daily.switch.unlink()
        elif changed == "settings":
            daily.work.write_text(daily.work.read_text().replace('"who"', '"other_owner"'))
        else:
            ledger = daily.ledger()
            poll_stalled.save(
                daily.ledger_path,
                replace(
                    ledger,
                    marks={
                        revision: replace(mark, at=daily.now)
                        for revision, mark in ledger.marks.items()
                    },
                ),
            )

    daily.after_read = changed_source
    delivered = daily.nudge()
    assert delivered.split("\n\n")[1:] == (
        ["Stalled tasks could not be read."] if changed == "settings" else []
    )


def test_saved_digest_retries_unchanged_without_querying_tasks(daily: DigestClock) -> None:
    assert daily.run() == 0
    daily.now += DAY
    daily.refuse = RuntimeError("fixture delivery failed")
    assert daily.nudge() == ""
    saved = json.loads(daily.progress.read_text())["pending"]["text"]
    assert f"{HEADING}\nP-1: lead, 1 day" in saved
    daily.ledger_path.write_text("{")
    daily.refuse = None
    reads = daily.reads
    assert daily.nudge() == saved
    assert daily.reads == reads


def test_an_unreadable_source_leaves_the_other_source_in_the_part() -> None:
    crowded = full(CROWD[:1])
    with_pull = text(replace(crowded, stalled=None))
    assert next(part for part in with_pull.split("\n\n") if part.startswith(HEADING)) == (
        f"{HEADING}\ngadgets#100: 4 days, alder\nStalled tasks could not be read."
    )
    with_task = text(replace(crowded, standing=None, stalled=(Overdue("P-1", "lead", 2),)))
    assert next(part for part in with_task.split("\n\n") if part.startswith(HEADING)) == (
        f"{HEADING}\nPull requests open without progress could not be read.\nP-1: lead, 2 days"
    )


def test_shared_progress_budget_keeps_whole_lines_and_counts_all_overflow() -> None:
    longest = "Z" * 16
    owner = "o" * 64
    tasks = tuple(Overdue(f"{longest}-{n:010}", owner, 1) for n in range(10))
    crowded = full(CROWD)
    both = text(replace(crowded, stalled=tasks))
    base = text(crowded)
    left, section, right = both.partition(HEADING)
    progress, _, rest = (section + right).partition("\n\n")
    assert progress.splitlines()[-2:] == [
        f"{longest}-0000000000: {owner}, 1 day",
        "and 9 more tasks",
    ]
    assert "and 97 more" in progress
    assert left == base.partition(HEADING)[0]
    assert rest.startswith("Merged without review")
    assert len(progress) <= 300 and len(both) <= 3500
    task_only = text(replace(crowded, standing=(), stalled=tasks))
    tasks_part = next(part for part in task_only.split("\n\n") if part.startswith(HEADING))
    assert tasks_part.splitlines()[-1] == "and 8 more tasks"
    assert len(tasks_part) <= 300
