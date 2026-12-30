import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from slimemold.diagnostics import cleanup_store
from slimemold.diagnostics.cleanup_store import (
    Record,
    Stored,
    claim_slot,
    load,
    prune,
    report,
    run_path,
    save,
)

NOW = datetime(2026, 3, 31, 5, 0, tzinfo=UTC)


def kept(path: str, size: int | None) -> dict[str, object]:
    return {
        "path": path,
        "kind": "worktree",
        "allocated_bytes": size,
        "reason": "no_finished_pull_request",
    }


def deleted(size: int, kind: str = "worktree") -> dict[str, object]:
    return {"path": "/w/gone", "kind": kind, "allocated_bytes": size, "reason": "exact_target"}


def record(mode: str = "apply", **more: object) -> Record:
    return {
        "schema_version": 1,
        "mode": mode,
        "started_at": int(NOW.timestamp()),
        "finished_at": int(NOW.timestamp()),
        "deleted": [],
        "kept": [],
        "errors": [],
        **more,
    }


def put(clock: Path, days_ago: int, run: str, value: Record) -> Path:
    path = run_path(clock, NOW - timedelta(days=days_ago), f"run_{run * 16}")
    save(path, value)
    return path


def test_record_is_private(tmp_path: Path) -> None:
    path = put(tmp_path / "clock", 0, "a", record())

    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent == tmp_path / "clock/cleanup/runs"


def test_prune_removes_only_records_past_90_days(tmp_path: Path) -> None:
    old, young = put(tmp_path, 91, "a", record()), put(tmp_path, 89, "b", record())
    note = old.with_name("notes.json")
    note.write_text("mine")

    assert prune(tmp_path, NOW) == 1
    assert not old.exists()
    assert young.exists()
    assert note.exists()


def test_prune_is_bounded_and_starts_with_the_oldest(tmp_path: Path) -> None:
    paths = [put(tmp_path, days, "a", record()) for days in (95, 94, 93)]

    assert prune(tmp_path, NOW, limit=2) == 2
    assert [path.exists() for path in paths] == [False, False, True]


def test_load_reads_the_window_and_names_damaged_records(tmp_path: Path) -> None:
    put(tmp_path, 20, "a", record())
    put(tmp_path, 2, "b", record("dry_run"))
    damaged = put(tmp_path, 1, "c", record())
    damaged.write_text('{"schema_version": 1, "deleted": [], "kept": [], "days": NaN}')

    found = load(tmp_path, NOW - timedelta(days=14))

    assert [item["mode"] for item in found.records] == ["dry_run"]
    assert [problem.partition(":")[0] for problem in found.problems] == [damaged.name]


def test_day_is_claimed_once(tmp_path: Path) -> None:
    today = date(2026, 3, 31)

    assert claim_slot(tmp_path, today, today=today)
    assert not claim_slot(tmp_path, today, today=today)
    assert not claim_slot(tmp_path, today - timedelta(days=1), today=today)
    assert claim_slot(tmp_path, today + timedelta(days=1), today=today + timedelta(days=1))


def test_first_look_before_its_time_does_not_catch_up(tmp_path: Path) -> None:
    today = date(2026, 3, 31)

    assert not claim_slot(tmp_path, today - timedelta(days=1), today=today)
    assert claim_slot(tmp_path, today, today=today)


def test_yesterday_is_not_caught_up_by_an_old_schedule(tmp_path: Path) -> None:
    today = date(2026, 3, 31)
    claim_slot(tmp_path, date(2026, 3, 1), today=date(2026, 3, 1))

    assert not claim_slot(tmp_path, today - timedelta(days=1), today=today)


def test_yesterday_is_caught_up_after_the_day_before(tmp_path: Path) -> None:
    today = date(2026, 3, 31)
    claim_slot(tmp_path, date(2026, 3, 29), today=date(2026, 3, 29))

    assert claim_slot(tmp_path, today - timedelta(days=1), today=today)


def test_only_one_of_two_polls_at_once_gets_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = date(2026, 3, 31)
    both = threading.Barrier(2)
    real = cleanup_store._claimed

    def slowly(path: Path) -> date | None:
        found = real(path)
        with suppress(threading.BrokenBarrierError):
            both.wait(0.3)
        return found

    monkeypatch.setattr(cleanup_store, "_claimed", slowly)
    with ThreadPoolExecutor(2) as pool:
        claims = [pool.submit(claim_slot, tmp_path, today, today=today) for _ in range(2)]

    assert sorted(claim.result() for claim in claims) == [False, True]


def test_damaged_schedule_state_starts_over(tmp_path: Path) -> None:
    today = date(2026, 3, 31)
    claim_slot(tmp_path, today, today=today)
    (tmp_path / cleanup_store.DIRECTORY / cleanup_store.SCHEDULE).write_text("[]")

    assert claim_slot(tmp_path, today, today=today)


def test_report_sums_applied_runs_and_finds_growing_folders() -> None:
    records = (
        record(deleted=[deleted(5), deleted(7, "quarantine")], kept=[kept("/w/a", 10)]),
        record("dry_run", deleted=[deleted(100)], kept=[kept("/w/b", 3)]),
        record(
            errors=["stopped"],
            kept=[kept("/w/a", 25), kept("/w/b", 3), kept("/w/c", None)],
        ),
        record(finished_at=None),
    )

    found = report(Stored(records, ("x.json: broken",)), now=NOW, days=14)

    assert found == {
        "schema_version": 1,
        "generated_at": int(NOW.timestamp()),
        "days": 14,
        "runs": {"count": 4, "applied": 3, "unfinished": 1, "with_errors": 1},
        "deleted": {
            "count": 2,
            "allocated_bytes": 12,
            "by_kind": {
                "quarantine": {"count": 1, "allocated_bytes": 7},
                "worktree": {"count": 1, "allocated_bytes": 5},
            },
        },
        "growing": [
            {
                "path": "/w/a",
                "reason": "no_finished_pull_request",
                "first_bytes": 10,
                "latest_bytes": 25,
                "growth_bytes": 15,
            }
        ],
        "latest": records[-1],
        "problems": ["x.json: broken"],
    }


def test_report_without_runs_has_no_latest() -> None:
    assert report(Stored((), ()), now=NOW, days=14)["latest"] is None
