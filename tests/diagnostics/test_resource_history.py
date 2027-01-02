import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from slimemold.diagnostics import resource_history
from slimemold.diagnostics.resource_findings import Snapshot
from slimemold.diagnostics.resource_history import history, record, report
from slimemold.diagnostics.resource_policy import BuildTier, DiskPolicy
from slimemold.runtime.resource_sample import (
    DiskReading,
    MemoryProcessReading,
    ProcessReading,
    Sample,
)

AT = 1_800_000_000
OWNER = ("project", "native-session", "launch")
SUCCESSOR = ("project", "new-session", "other-launch")
UID = 501
STARTED = (AT - 10) * 1_000_000


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "resource #1" / "readings.sqlite3"


def frame(seconds: int, *processes: ProcessReading, pressure: str = "normal") -> Sample:
    return Sample(
        "boot-1", AT + seconds, float(seconds), pressure, processes, {}, (), awake=seconds
    )


def worker(
    seconds: int, *, pid: int = 11, rate: int = 800_000_000, started: int = STARTED
) -> ProcessReading:
    return ProcessReading(pid, 23, started, seconds * rate, pid * 1024, "worker", UID)


def rows(document: dict[str, object], key: str) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], document[key])


def latest(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], report(path)["latest"])


def test_cpu_episode_keeps_generation_and_prior_owner_across_reparent_and_retry(path: Path) -> None:
    for seconds in range(0, 600, 60):
        process = worker(seconds)
        if seconds > 120:
            process = replace(process, parent=1)
        assert record(path, frame(seconds, process), {11: OWNER} if seconds <= 120 else {}, ())
    assert report(path)["findings"] == []
    historical = {
        "agent": "project",
        "session": "native-session",
        "launch": "launch",
        "verified_at": AT + 120,
    }

    sample = frame(600, replace(worker(600), parent=1))
    assert record(path, sample, {}, ())
    (active,) = rows(report(path), "findings")
    finding = resource_history.process_finding(path, active["id"])
    assert finding is not None
    assert finding["process"]["current_owner"] is None
    assert finding["process"]["historical_owner"] == historical
    assert (finding["kind"], finding["status"], finding["duration_seconds"]) == (
        "process_cpu",
        "active",
        600,
    )
    assert (finding["usage"], finding["min_usage"], finding["max_usage"]) == (0.8, 0.8, 0.8)
    assert (finding["owner_end_verified"], finding["process_exit_verified"]) == (False, False)
    assert not record(path, replace(sample, at=sample.at + 15), {11: SUCCESSOR}, ())
    assert resource_history.process_finding(path, finding["id"]) == finding

    assert record(path, frame(660, worker(660, started=STARTED + 1)), {}, ())
    assert report(path)["findings"] == []
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["id"], closed["status"], closed["reason"]) == (
        finding["id"],
        "resolved",
        "generation_changed",
    )
    reads = rows(history(path, pid=11, limit=2), "readings")
    assert [row["processes"][0]["started_us"] for row in reads] == [STARTED + 1, STARTED]
    assert reads[0]["processes"][0]["historical_owner"] is None


def test_cpu_aggregates_only_common_verified_workers_per_interval(path: Path) -> None:
    for seconds in range(0, 601, 60):
        pids = [11, *([13] if seconds <= 300 else []), *([17] if seconds >= 240 else [])]
        sample = replace(
            frame(seconds, *(worker(seconds, pid=pid, rate=450_000_000) for pid in pids)),
            issues=("process_inventory_partial",),
            complete_uid=UID,
        )
        assert record(path, sample, dict.fromkeys(pids, OWNER), ())
    (finding,) = rows(report(path), "findings")
    assert (finding["kind"], finding["worker_count"], finding["duration_seconds"]) == (
        "session_cpu",
        2,
        600,
    )
    assert (finding["min_usage"], finding["max_usage"]) == pytest.approx((0.9, 1.35))
    assert finding["owner"]["session"] == "native-session"
    assert {row["pid"] for row in finding["processes"]} == {11, 17}

    cooled = replace(
        frame(660, worker(600, rate=450_000_000), worker(600, pid=17, rate=450_000_000)),
        issues=("process_inventory_partial",),
        complete_uid=UID,
    )
    assert record(path, cooled, {11: OWNER, 17: OWNER}, ())
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["status"], closed["reason"], closed["closing_usage"]) == (
        "resolved",
        "below_threshold",
        0.0,
    )


def test_moved_session_does_not_inherit_the_old_sessions_cpu_window(path: Path) -> None:
    for seconds in range(0, 661, 60):
        sample = frame(
            seconds, worker(seconds, rate=450_000_000), worker(seconds, pid=12, rate=450_000_000)
        )
        owner = OWNER if seconds < 600 else SUCCESSOR
        assert record(path, sample, {11: owner, 12: owner}, ())
    assert report(path)["findings"] == []
    _, changed = rows(history(path, pid=11, since=AT + 600, limit=2), "readings")
    (process,) = changed["processes"]
    assert process["current_owner"]["launch"] == "other-launch"
    assert process["historical_owner"]["launch"] == "launch"


@pytest.mark.parametrize(
    ("next_elapsed", "next_awake", "expected"),
    [(720, 720, "continuous"), (780, 780, "gap"), (660, 635, "sleep")],
)
def test_elapsed_gap_and_sleep_break_cpu_evidence_but_one_missed_tick_does_not(
    path: Path, next_elapsed: int, next_awake: int, expected: str
) -> None:
    for seconds in range(0, 601, 60):
        assert record(path, frame(seconds, worker(seconds)), {}, ())
    (initial,) = rows(report(path), "findings")
    assert record(
        path, replace(frame(next_elapsed, worker(next_elapsed)), awake=next_awake), {}, ()
    )
    assert latest(path)["continuity"] == expected
    if expected == "continuous":
        (surviving,) = rows(report(path), "findings")
        assert (surviving["id"], surviving["duration_seconds"]) == (initial["id"], 720)
    else:
        (closed,) = rows(report(path), "recent_findings")
        assert (closed["id"], closed["status"], closed["reason"]) == (
            initial["id"],
            "unknown",
            expected,
        )
        assert report(path)["findings"] == []


def test_reboot_ignores_replayed_old_boot_and_does_not_compare_cpu(path: Path) -> None:
    assert record(path, frame(600, worker(600)), {11: OWNER}, ())
    restarted = replace(frame(60, worker(60)), boot="boot-2", at=AT + 560)
    assert record(path, restarted, {}, ())
    assert latest(path)["continuity"] == "boot_change"
    assert not record(path, frame(660, worker(660)), {11: OWNER}, ())
    assert latest(path)["processes"][0]["historical_owner"] is None
    assert report(path)["findings"] == []
    assert [reading["boot"] for reading in rows(history(path), "readings")] == ["boot-2", "boot-1"]


@pytest.mark.parametrize(
    ("partial", "complete_uid", "status", "reason"),
    [
        (False, None, "resolved", "process_absent"),
        (True, UID, "resolved", "process_absent_from_uid"),
        (True, None, "unknown", "reading_unavailable"),
    ],
)
def test_unobserved_process_needs_scoped_coverage_to_mark_absent(
    path: Path, partial: bool, complete_uid: int | None, status: str, reason: str
) -> None:
    for seconds in range(0, 601, 60):
        assert record(path, frame(seconds, worker(seconds)), {11: OWNER}, ())
    assert record(
        path,
        replace(
            frame(660),
            issues=("process_inventory_partial",) if partial else (),
            complete_uid=complete_uid,
        ),
        {},
        (),
    )
    (closed,) = [
        row for row in rows(report(path), "recent_findings") if row["kind"] == "process_cpu"
    ]
    assert (closed["status"], closed["reason"], closed["process_exit_verified"]) == (
        status,
        reason,
        False,
    )


def test_critical_pressure_requires_two_accepted_minute_readings(path: Path) -> None:
    assert record(path, frame(0, pressure="critical"), {}, ())
    assert not record(path, frame(1, pressure="critical"), {}, ())
    assert report(path)["findings"] == []
    assert record(path, frame(60, pressure="critical"), {}, ())
    (critical,) = rows(report(path), "findings")
    assert (critical["kind"], critical["pressure"], critical["duration_seconds"]) == (
        "memory_pressure",
        "critical",
        60,
    )
    assert record(
        path, replace(frame(120, pressure="unknown"), issues=("pressure_unavailable",)), {}, ()
    )
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["status"], closed["reason"]) == ("unknown", "reading_unavailable")
    assert record(path, frame(180, pressure="critical"), {}, ())
    assert report(path)["findings"] == []


def test_sustained_pressure_counter_rss_trends_and_recovery(path: Path) -> None:
    for seconds in range(0, 361, 60):
        sample = replace(
            frame(
                seconds,
                worker(seconds, rate=0),
                worker(seconds, pid=12, rate=0),
                pressure="warning" if seconds <= 300 else "critical",
            ),
            counters={"process_slots": (80, 100), "file_entries": (10, 0)},
            compressed_bytes=1000 + seconds,
            swap_used_bytes=seconds,
            issues=("sockets_unavailable",),
        )
        assert record(path, sample, {}, ())
        if seconds == 240:
            assert report(path)["findings"] == []
        if seconds == 300:
            opened = {row["kind"]: row["id"] for row in rows(report(path), "findings")}
    current = {row["kind"]: row for row in rows(report(path), "findings")}
    assert {kind: finding["id"] for kind, finding in current.items()} == opened
    memory, limit = current["memory_pressure"], current["counter"]
    assert (memory["pressure"], memory["compressed_bytes"], memory["swap_used_bytes"]) == (
        "critical",
        1360,
        360,
    )
    assert [process["pid"] for process in memory["processes"]] == [12, 11]
    assert (limit["counter"], limit["observed"], limit["ceiling"]) == ("process_slots", 80, 100)
    assert latest(path)["issues"] == ["sockets_unavailable"]
    assert [row["swap_used_bytes"] for row in rows(history(path, limit=2), "readings")] == [
        360,
        300,
    ]

    for seconds, pressure in [(420, "normal"), (480, "warning"), (540, "normal"), (600, "normal")]:
        assert record(
            path,
            replace(frame(seconds, pressure=pressure), counters={"process_slots": (70, 100)}),
            {},
            (),
        )
        if seconds == 420:
            assert all(row["recovering"] for row in rows(report(path), "findings"))
        if seconds == 480:
            (again,) = rows(report(path), "findings")
            assert (again["id"], again["duration_seconds"], again["recovering"]) == (
                memory["id"],
                0,
                False,
            )
    assert report(path)["findings"] == []
    assert {row["reason"] for row in rows(report(path), "recent_findings")} == {"healthy_readings"}


def test_uncommitted_sample_and_findings_are_invisible_and_failure_can_be_retried(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert record(path, frame(0, pressure="critical"), {}, ())
    first = report(path)
    save = resource_history._save_findings

    def interrupt(
        connection: sqlite3.Connection, previous: Snapshot | None, current: Snapshot
    ) -> None:
        save(connection, previous, current)
        assert report(path) == first
        raise RuntimeError("interrupted transaction")

    next_sample = frame(60, pressure="critical")
    with monkeypatch.context() as patch:
        patch.setattr(resource_history, "_save_findings", interrupt)
        with pytest.raises(RuntimeError, match="interrupted transaction"):
            record(path, next_sample, {}, ())
    assert report(path) == first
    assert record(path, next_sample, {}, ())
    committed = report(path)
    assert not record(path, next_sample, {}, ())
    assert len(rows(committed, "findings")) == 1
    assert report(path) == committed


def test_bounded_history_preserves_same_generation_ownership_beyond_raw_retention(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resource_history, "RETAIN_SAMPLES", 3)
    for seconds in range(0, 361, 60):
        assert record(
            path, frame(seconds, worker(seconds)), {11: OWNER} if seconds == 0 else {}, ()
        )
    reads = rows(history(path, limit=10), "readings")
    assert [row["at"] for row in reads] == [AT + 360, AT + 300, AT + 240]
    assert reads[-1]["processes"][0]["historical_owner"]["verified_at"] == AT
    assert [row["at"] for row in rows(history(path, since=AT + 300), "readings")] == [
        AT + 360,
        AT + 300,
    ]
    monkeypatch.setattr(resource_history, "RETAIN_BYTES", 1)
    assert record(path, frame(420, worker(420)), {}, ())
    reads = rows(history(path), "readings")
    assert [row["at"] for row in reads] == [AT + 420]


def test_history_pid_limit_decodes_only_matching_readings(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert record(path, frame(0, worker(0, pid=11)), {}, ())
    assert record(path, frame(60, worker(60, pid=11), worker(60, pid=1)), {}, ())
    assert record(path, frame(120, worker(120, pid=111)), {}, ())
    decoded: list[float] = []
    original = resource_history._snapshot

    def counted(summary: str, packed: bytes) -> Snapshot:
        snapshot = original(summary, packed)
        decoded.append(snapshot.reading["elapsed"])
        return snapshot

    monkeypatch.setattr(resource_history, "_snapshot", counted)
    (read,) = rows(history(path, pid=11, limit=1), "readings")
    assert [process["pid"] for process in read["processes"]] == [11]
    assert history(path, pid=10, limit=1)["readings"] == []
    assert decoded == [60]


def test_reports_do_not_create_state_and_database_refuses_nonprivate_paths(path: Path) -> None:
    assert report(path)["latest"] is None
    assert history(path)["readings"] == []
    assert resource_history.process_finding(path, "missing") is None
    assert not path.parent.exists()
    assert record(path, frame(0), {}, ())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    linked = path.with_suffix(".linked")
    os.link(path, linked)
    with pytest.raises(ValueError, match="private regular file"):
        record(linked, frame(60), {}, ())
    linked.unlink()
    assert latest(path)["at"] == AT
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private regular file"):
        report(path)


def test_future_resource_schema_is_refused_without_touching_history(path: Path) -> None:
    assert record(path, frame(0), {}, ())
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA user_version = 99")
    with pytest.raises(ValueError, match="resource history schema 99"):
        record(path, frame(60), {}, ())
    with pytest.raises(ValueError, match="resource history schema 99"):
        history(path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT at FROM samples").fetchall() == [(AT,)]


def test_memory_processes_recorded_under_pressure_absent_at_normal_and_schema_compatible(
    path: Path,
) -> None:
    top_rows = (
        MemoryProcessReading(0, "kernel_task", 77 * 1024**3, 0),
        MemoryProcessReading(446, "WindowServer", 512 * 1024**2, 128 * 1024**2),
    )
    assert record(path, frame(0, worker(0), pressure="normal"), {}, ())
    assert "memory_processes" not in latest(path)

    for seconds in (60, 120):
        sample = replace(
            frame(seconds, worker(seconds), pressure="critical"),
            memory_processes=top_rows,
        )
        assert record(path, sample, {}, ())

    current = latest(path)
    assert current["memory_processes"] == [
        {
            "pid": 0,
            "name": "kernel_task",
            "footprint_bytes": 77 * 1024**3,
            "compressed_bytes": 0,
        },
        {
            "pid": 446,
            "name": "WindowServer",
            "footprint_bytes": 512 * 1024**2,
            "compressed_bytes": 128 * 1024**2,
        },
    ]
    (active,) = rows(report(path), "findings")
    assert active["kind"] == "memory_pressure"
    assert active["memory_processes"] == current["memory_processes"]
    (delivered,) = rows(resource_history.delivery_report(path), "findings")
    assert "memory_processes" not in delivered

    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        window_body = connection.execute("SELECT body FROM windows").fetchone()[0]

    window_doc = json.loads(window_body)
    assert "memory_processes" not in window_doc
    assert window_doc["details"]["memory_processes"] == current["memory_processes"]

    failed = replace(
        frame(180, worker(180), pressure="critical"),
        issues=("memory_processes_unavailable",),
    )
    assert record(path, failed, {}, ())
    after_failure = latest(path)
    assert "memory_processes" not in after_failure
    assert "memory_processes_unavailable" in after_failure["issues"]
    (failed_finding,) = rows(report(path), "findings")
    assert failed_finding["memory_processes_unavailable"] is True
    (failed_delivery,) = rows(resource_history.delivery_report(path), "findings")
    assert failed_delivery["memory_processes_unavailable"] is True


def test_delivery_report_ignores_malformed_optional_details(path: Path) -> None:
    for seconds in range(0, 601, 60):
        pressure = "critical" if seconds >= 540 else "normal"
        assert record(path, frame(seconds, worker(seconds), pressure=pressure), {}, ())

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            """UPDATE windows
               SET body = json_set(
                   body,
                   '$.details.memory_processes', 'not-a-list',
                   '$.details.memory_processes_unavailable', 'not-a-bool'
               )
               WHERE kind = 'memory_pressure'"""
        )

    delivered = {
        row["kind"]: row for row in rows(resource_history.delivery_report(path), "findings")
    }
    assert set(delivered) == {"memory_pressure", "process_cpu"}
    assert "memory_processes" not in delivered["memory_pressure"]
    assert "memory_processes_unavailable" not in delivered["memory_pressure"]


DISK_POLICY = DiskPolicy(
    available_warning_bytes=100,
    free_floor_bytes=10,
    window_seconds=120,
    build_tiers=(
        BuildTier(
            start_free_bytes=20,
            stop_free_bytes=10,
            start_available_bytes=90,
            stop_available_bytes=80,
        ),
    ),
)


def disk_frame(seconds: int, free: int, available: int) -> Sample:
    disk = DiskReading("/", 1_000, free, available, "macos_important")
    return replace(frame(seconds), disk=disk)


def record_disk(path: Path, *readings: tuple[int, int, int]) -> None:
    for seconds, free, available in readings:
        assert record(path, disk_frame(seconds, free, available), {}, (), DISK_POLICY)


def test_disk_figures_and_policy_are_kept_in_history(path: Path) -> None:
    record_disk(path, (0, 15, 100))
    (entry,) = rows(history(path), "readings")
    assert entry["disk"] == latest(path)["disk"]
    assert entry["disk"] == {
        "path": "/",
        "total_bytes": 1_000,
        "free_bytes": 15,
        "available_bytes": 100,
        "available_source": "macos_important",
        "available_known": True,
        "severity": None,
        "reason": None,
        "max_builds_to_start": 0,
        "max_builds_to_keep_running": 1,
        "thresholds": {
            "available_warning_bytes": 100,
            "free_floor_bytes": 10,
            "window_seconds": 120,
            "build_tiers": [
                {
                    "start_free_bytes": 20,
                    "stop_free_bytes": 10,
                    "start_available_bytes": 90,
                    "stop_available_bytes": 80,
                }
            ],
        },
    }


def test_disk_figures_without_a_policy_open_no_finding(path: Path) -> None:
    assert record(path, disk_frame(0, 1, 1), {}, ())
    assert latest(path)["disk"]["free_bytes"] == 1
    assert report(path)["findings"] == []


def test_free_floor_opens_a_critical_finding_at_once(path: Path) -> None:
    record_disk(path, (0, 9, 900))
    (finding,) = rows(report(path), "findings")
    assert (finding["kind"], finding["status"]) == ("disk", "active")
    assert (finding["severity"], finding["reason"]) == ("critical", "free_floor")
    (delivered,) = rows(resource_history.delivery_report(path), "findings")
    assert (delivered["kind"], delivered["severity"]) == ("disk", "critical")


def test_low_available_space_opens_a_warning_after_its_window(path: Path) -> None:
    record_disk(path, *((seconds, 50, 99) for seconds in (0, 60)))
    assert report(path)["findings"] == []
    record_disk(path, (120, 50, 99))
    (finding,) = rows(report(path), "findings")
    assert (finding["severity"], finding["reason"]) == ("warning", "available_low")
    assert finding["duration_seconds"] == 120


def test_disk_finding_resolves_after_two_healthy_readings(path: Path) -> None:
    record_disk(path, (0, 9, 900), (60, 10, 100))
    (finding,) = rows(report(path), "findings")
    assert finding["recovering"] is True
    record_disk(path, (120, 10, 100))
    assert report(path)["findings"] == []
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["id"], closed["status"], closed["reason"]) == (
        finding["id"],
        "resolved",
        "healthy_readings",
    )
    assert closed["breach"] == {"severity": "critical", "reason": "free_floor"}


def record_unknown(path: Path, seconds: int, free: int) -> None:
    disk = DiskReading("/", 1_000, free, free, "statvfs", available_known=False)
    assert record(path, replace(frame(seconds), disk=disk), {}, (), DISK_POLICY)


def record_failed(path: Path, seconds: int) -> None:
    sample = replace(frame(seconds), issues=("disk_unavailable",))
    assert record(path, sample, {}, (), DISK_POLICY)


def test_disk_finding_survives_a_failed_reading(path: Path) -> None:
    record_disk(path, (0, 9, 900))
    (before,) = rows(report(path), "findings")
    record_failed(path, 60)
    record_disk(path, (120, 9, 900))
    (after,) = rows(report(path), "findings")
    assert after["id"] == before["id"]


def test_disk_finding_becomes_unknown_when_readings_keep_failing(path: Path) -> None:
    record_disk(path, (0, 9, 900))
    for seconds in range(60, 901, 60):
        record_failed(path, seconds)
    assert len(rows(report(path), "findings")) == 1
    record_failed(path, 960)
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["status"], closed["reason"]) == ("unknown", "reading_unavailable")


def test_stored_disk_data_keeps_the_shape_older_builds_load(path: Path) -> None:
    record_disk(path, (0, 9, 900))
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
        (body,) = connection.execute("SELECT body FROM windows").fetchone()
    assert set(json.loads(body)) == {
        "id",
        "boot",
        "started_at",
        "started_elapsed",
        "at",
        "elapsed",
        "awake",
        "duration_seconds",
        "status",
        "min_usage",
        "max_usage",
        "details",
        "recovering",
    }


def test_disk_warning_turns_critical_under_the_same_finding(path: Path) -> None:
    record_disk(path, (0, 50, 99), (60, 50, 99), (120, 50, 99))
    (warning,) = rows(report(path), "findings")
    record_disk(path, (180, 9, 99))
    (critical,) = rows(resource_history.delivery_report(path), "findings")
    assert (critical["id"], critical["severity"]) == (warning["id"], "critical")


def test_changed_disk_path_closes_the_old_finding(path: Path) -> None:
    record_disk(path, (0, 9, 900))
    moved = replace(frame(60), disk=DiskReading("/example", 1_000, 500, 900, "macos_important"))
    assert record(path, moved, {}, (), DISK_POLICY)
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["path"], closed["status"]) == ("/", "unknown")


def test_missing_available_figure_keeps_the_pending_window(path: Path) -> None:
    record_disk(path, (0, 50, 99))
    record_unknown(path, 60, 50)
    record_disk(path, (120, 50, 99))
    (finding,) = rows(report(path), "findings")
    assert (finding["reason"], finding["duration_seconds"]) == ("available_low", 120)


def test_missing_available_figure_closes_a_warning_only_after_the_hold(path: Path) -> None:
    record_disk(path, (0, 50, 99), (60, 50, 99), (120, 50, 99))
    for seconds in range(180, 1021, 60):
        record_unknown(path, seconds, 50)
    assert len(rows(report(path), "findings")) == 1
    record_unknown(path, 1080, 50)
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["status"], closed["reason"]) == ("unknown", "reading_unavailable")


def test_free_floor_recovery_needs_no_available_figure(path: Path) -> None:
    record_disk(path, (0, 9, 900))
    record_unknown(path, 60, 50)
    (finding,) = rows(report(path), "findings")
    assert finding["recovering"] is True
    record_unknown(path, 120, 50)
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["status"], closed["reason"]) == ("resolved", "healthy_readings")


def test_each_fall_below_the_floor_is_dated(path: Path) -> None:
    dates = []
    for seconds, free in ((0, 9), (60, 9), (120, 50), (180, 9)):
        record_disk(path, (seconds, free, 99))
        (finding,) = rows(resource_history.delivery_report(path), "findings")
        dates.append(finding["critical_since"] - AT)
    assert dates == [0, 0, 0, 180]


def test_available_low_escalated_to_free_floor_holds_and_closes_unknown(path: Path) -> None:
    record_disk(path, (0, 50, 99), (60, 50, 99), (120, 50, 99))
    (warning,) = rows(report(path), "findings")
    record_disk(path, (180, 9, 99))
    (critical,) = rows(report(path), "findings")
    assert critical["id"] == warning["id"]
    assert critical["breach"] == {"severity": "critical", "reason": "free_floor"}
    assert critical["breached_available"] is True
    for seconds in range(240, 1081, 60):
        record_unknown(path, seconds, 50)
    assert [row["id"] for row in rows(report(path), "findings")] == [warning["id"]]
    record_unknown(path, 1140, 50)
    assert report(path)["findings"] == []
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["id"], closed["status"], closed["reason"]) == (
        warning["id"],
        "unknown",
        "reading_unavailable",
    )


def test_pending_available_low_escalated_to_free_floor_preserves_hold(path: Path) -> None:
    record_disk(path, (0, 50, 99), (60, 9, 99))
    (critical,) = rows(report(path), "findings")
    assert critical["breached_available"] is True
    for seconds in range(120, 961, 60):
        record_unknown(path, seconds, 50)
    assert len(rows(report(path), "findings")) == 1
    record_unknown(path, 1020, 50)
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["status"], closed["reason"]) == ("unknown", "reading_unavailable")


def test_available_low_after_floor_recovery_holds_unknown_past_first_healthy_reading(
    path: Path,
) -> None:
    record_disk(path, (0, 50, 99), (60, 50, 99), (120, 50, 99), (180, 9, 99), (240, 50, 100))
    (recovering,) = rows(report(path), "findings")
    assert recovering["recovering"] is True
    assert recovering["breached_available"] is True
    for seconds in range(300, 1141, 60):
        record_unknown(path, seconds, 50)
    assert len(rows(report(path), "findings")) == 1
    record_unknown(path, 1200, 50)
    (closed,) = rows(report(path), "recent_findings")
    assert (closed["status"], closed["reason"]) == ("unknown", "reading_unavailable")


def test_legacy_available_low_window_without_flag_survives_escalation(path: Path) -> None:
    record_disk(path, (0, 50, 99), (60, 50, 99), (120, 50, 99))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE windows SET body = json_remove(body, '$.details.breached_available') "
            "WHERE kind = 'disk'"
        )
    record_disk(path, (180, 9, 99))
    record_unknown(path, 240, 50)
    (held,) = rows(report(path), "findings")
    assert held["breached_available"] is True
    assert held["recovering"] is False


def test_pure_free_floor_episode_does_not_set_breached_available(path: Path) -> None:
    record_disk(path, (0, 9, 900))
    (finding,) = rows(report(path), "findings")
    assert "breached_available" not in finding
