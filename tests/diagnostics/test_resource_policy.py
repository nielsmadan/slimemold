import re
from pathlib import Path

import pytest

from slimemold.diagnostics import resource_policy
from slimemold.diagnostics.resource_policy import (
    GIB,
    BuildTier,
    DiskPolicy,
    ResourceConfig,
    disk_row,
)
from slimemold.runtime.resource_sample import DiskReading

FULL = """
monitor = "observer"
[disk]
path = "/example"
available_warning_gib = 100
free_floor_gib = 9.5
window_seconds = 120
[[disk.build_tiers]]
start_free_gib = 20
stop_free_gib = 10
start_available_gib = 80
stop_available_gib = 60
[[disk.build_tiers]]
start_free_gib = 40
stop_free_gib = 30
start_available_gib = 160
stop_available_gib = 120
"""
TIERS = (
    BuildTier(
        start_free_bytes=20 * GIB,
        stop_free_bytes=10 * GIB,
        start_available_bytes=80 * GIB,
        stop_available_bytes=60 * GIB,
    ),
    BuildTier(
        start_free_bytes=40 * GIB,
        stop_free_bytes=30 * GIB,
        start_available_bytes=160 * GIB,
        stop_available_bytes=120 * GIB,
    ),
)
TIER = "{start_free_gib = 2, stop_free_gib = 1, start_available_gib = 4, stop_available_gib = 3}"


def written(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "resources.toml"
    path.write_text(text)
    return path


def disk(free: int, available: int) -> DiskReading:
    return DiskReading("/", 1_000 * GIB, free, available, "macos_important")


def test_full_configuration(tmp_path: Path) -> None:
    assert resource_policy.load(written(tmp_path, FULL)) == ResourceConfig(
        "observer", DiskPolicy("/example", 100 * GIB, 19 * GIB // 2, 120, TIERS)
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param('monitor = "observer"', None, id="monitor-only"),
        pytest.param('monitor = "observer"\n[disk]', DiskPolicy(), id="empty-disk-table"),
    ],
)
def test_optional_disk_table(tmp_path: Path, text: str, expected: DiskPolicy | None) -> None:
    assert resource_policy.load(written(tmp_path, text)) == ResourceConfig("observer", expected)


def test_missing_configuration(tmp_path: Path) -> None:
    assert resource_policy.load(tmp_path / "resources.toml") is None


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        pytest.param("extra = 1", "unknown disk settings: extra", id="unknown-key"),
        pytest.param('path = "data"', "absolute path", id="relative-path"),
        pytest.param('path = "/data/../other"', "absolute path", id="parent-path"),
        pytest.param("free_floor_gib = 0", "disk.free_floor_gib must be", id="zero"),
        pytest.param("free_floor_gib = true", "disk.free_floor_gib must be", id="boolean"),
        pytest.param("available_warning_gib = inf", "available_warning_gib must be", id="infinite"),
        pytest.param(
            "available_warning_gib = 5\nfree_floor_gib = 6", "at or below", id="floor-above-warning"
        ),
        pytest.param("free_floor_gib = nan", "disk.free_floor_gib must be", id="not-a-number"),
        pytest.param("free_floor_gib = 1e300", "disk.free_floor_gib must be", id="huge-float"),
        pytest.param(
            f"free_floor_gib = 1{'0' * 400}", "disk.free_floor_gib must be", id="huge-integer"
        ),
        pytest.param("path = 3", "absolute path", id="path-number"),
        pytest.param(r'path = "/a\u0000b"', "absolute path", id="path-with-nul"),
        pytest.param(
            f"free_floor_gib = 1.5\nbuild_tiers = [{TIER}]",
            "first build tier",
            id="floor-above-stop",
        ),
        pytest.param("window_seconds = 0", "window_seconds must be", id="zero-window"),
        pytest.param("window_seconds = 86401", "window_seconds must be", id="long-window"),
        pytest.param("window_seconds = true", "window_seconds must be", id="boolean-window"),
        pytest.param("window_seconds = 1.5", "window_seconds must be", id="fractional-window"),
        pytest.param("build_tiers = []", "non-empty", id="no-tiers"),
        pytest.param(
            "build_tiers = [{start_free_gib = 2}]", "must contain exactly", id="incomplete-tier"
        ),
        pytest.param(
            f"build_tiers = [{TIER.replace('stop_free_gib = 1', 'stop_free_gib = 3')}]",
            r"build_tiers\[1\]: each start",
            id="stop-free-above-start",
        ),
        pytest.param(
            f"build_tiers = [{TIER.replace('stop_available_gib = 3', 'stop_available_gib = 5')}]",
            r"build_tiers\[1\]: each start",
            id="stop-available-above-start",
        ),
        pytest.param(
            f"build_tiers = [{TIER}, {TIER.replace('stop_free_gib = 1', 'stop_free_gib = 0.5')}]",
            "must not decrease",
            id="decreasing-tiers",
        ),
    ],
)
def test_invalid_disk_settings(tmp_path: Path, settings: str, message: str) -> None:
    path = written(tmp_path, f'monitor = "observer"\n[disk]\n{settings}\n')
    with pytest.raises(ValueError, match=message):
        resource_policy.load(path)


@pytest.mark.parametrize(
    ("free", "available", "expected"),
    [
        pytest.param(10 * GIB, 100 * GIB, (None, None), id="both-at-their-limits"),
        pytest.param(10 * GIB - 1, 900 * GIB, ("critical", "free_floor"), id="low-free"),
        pytest.param(90 * GIB, 100 * GIB - 1, ("warning", "available_low"), id="low-available"),
        pytest.param(10 * GIB - 1, 50 * GIB, ("critical", "free_floor"), id="both-low"),
    ],
)
def test_severity(free: int, available: int, expected: tuple[str | None, str | None]) -> None:
    policy = DiskPolicy(available_warning_bytes=100 * GIB, free_floor_bytes=10 * GIB)
    row = disk_row(disk(free, available), policy)
    assert (row["severity"], row["reason"]) == expected


@pytest.mark.parametrize(
    ("free", "available", "start", "keep"),
    [
        pytest.param(40 * GIB, 160 * GIB, 2, 2, id="at-second-start"),
        pytest.param(40 * GIB - 1, 160 * GIB, 1, 2, id="free-below-second-start"),
        pytest.param(40 * GIB, 160 * GIB - 1, 1, 2, id="available-below-second-start"),
        pytest.param(30 * GIB, 120 * GIB, 1, 2, id="at-second-stop"),
        pytest.param(30 * GIB - 1, 120 * GIB, 1, 1, id="free-below-second-stop"),
        pytest.param(20 * GIB, 80 * GIB, 1, 1, id="at-first-start"),
        pytest.param(20 * GIB - 1, 80 * GIB, 0, 1, id="free-below-first-start"),
        pytest.param(10 * GIB, 60 * GIB, 0, 1, id="at-first-stop"),
        pytest.param(10 * GIB, 60 * GIB - 1, 0, 0, id="available-below-first-stop"),
        pytest.param(5 * GIB, 900 * GIB, 0, 0, id="low-free-high-available"),
        pytest.param(50 * GIB, 50 * GIB, 0, 0, id="high-free-low-available"),
    ],
)
def test_build_capacity(free: int, available: int, start: int, keep: int) -> None:
    row = disk_row(disk(free, available), DiskPolicy(build_tiers=TIERS))
    assert (row["max_builds_to_start"], row["max_builds_to_keep_running"]) == (start, keep)


def test_capacity_is_unknown_without_tiers() -> None:
    row = disk_row(disk(GIB, GIB), DiskPolicy())
    assert (row["max_builds_to_start"], row["max_builds_to_keep_running"]) == (None, None)
    assert row["thresholds"]["build_tiers"] is None


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param("available_warning_gib = 5\nfree_floor_gib = 5", id="floor-equals-warning"),
        pytest.param(
            "build_tiers = [{start_free_gib = 2, stop_free_gib = 2, "
            "start_available_gib = 4, stop_available_gib = 4}]",
            id="start-equals-stop",
        ),
        pytest.param(f"build_tiers = [{TIER}, {TIER}]", id="equal-tiers"),
        pytest.param(f"free_floor_gib = 1\nbuild_tiers = [{TIER}]", id="floor-equals-stop"),
    ],
)
def test_equal_limits_are_valid(tmp_path: Path, settings: str) -> None:
    config = resource_policy.load(written(tmp_path, f'monitor = "observer"\n[disk]\n{settings}\n'))
    assert config is not None
    assert config.disk is not None


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("monitor = ", id="syntax-error"),
        pytest.param(f"monitor = {'[' * 1500}", id="deep-nesting"),
        pytest.param("#" * 5000, id="oversized"),
        pytest.param('monitor = "observer"\ndisk = 3', id="disk-not-a-table"),
    ],
)
def test_unusable_file_is_refused_by_name(tmp_path: Path, text: str) -> None:
    path = written(tmp_path, text)
    with pytest.raises(ValueError, match=f"^{re.escape(str(path))}: "):
        resource_policy.load(path)


def test_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises((OSError, ValueError)):
        resource_policy.load(tmp_path)


def test_link_to_no_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "resources.toml"
    path.symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="link leads to no file"):
        resource_policy.load(path)


def test_monitor_is_readable_beside_an_invalid_disk_table(tmp_path: Path) -> None:
    path = written(tmp_path, 'monitor = "observer"\n[disk]\nextra = 1\n')
    assert resource_policy.load_monitor(path) == "observer"


def test_unknown_available_space_proves_no_shortage() -> None:
    reading = DiskReading("/", 1_000 * GIB, 50 * GIB, 50 * GIB, "statvfs", available_known=False)
    row = disk_row(reading, DiskPolicy(available_warning_bytes=100 * GIB))
    assert row["severity"] is None


@pytest.mark.parametrize(
    ("free", "expected"),
    [
        pytest.param(5 * GIB, 0, id="free-decides"),
        pytest.param(50 * GIB, None, id="available-decides"),
        pytest.param(200 * GIB, 2, id="free-covers-every-limit"),
    ],
)
def test_capacity_without_an_available_figure(free: int, expected: int | None) -> None:
    reading = DiskReading("/", 1_000 * GIB, free, free, "statvfs", available_known=False)
    row = disk_row(reading, DiskPolicy(build_tiers=TIERS))
    assert row["max_builds_to_keep_running"] == expected
