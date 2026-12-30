import math
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import astuple, dataclass, replace
from itertools import pairwise, takewhile
from pathlib import Path, PurePosixPath
from typing import Literal, NotRequired, TypedDict

from slimemold.runtime.files import read_file
from slimemold.runtime.layout import valid_name
from slimemold.runtime.resource_sample import DEFAULT_DISK_PATH, AvailableSource, DiskReading

CONFIG = "resources.toml"
MAX_CONFIG_BYTES = 4096
GIB = 1024**3
MAX_WINDOW_SECONDS = 24 * 60 * 60
MAX_GIB = 2**33
DEFAULT_WINDOW_SECONDS = 300
DISK_KEYS = {
    "path",
    "available_warning_gib",
    "free_floor_gib",
    "window_seconds",
    "build_tiers",
}
TIER_KEYS = ("start_free_gib", "stop_free_gib", "start_available_gib", "stop_available_gib")

type Severity = Literal["warning", "critical"]
type Reason = Literal["free_floor", "available_low"]


class TierRow(TypedDict):
    start_free_bytes: int
    stop_free_bytes: int
    start_available_bytes: int
    stop_available_bytes: int


class ThresholdRow(TypedDict):
    available_warning_bytes: int | None
    free_floor_bytes: int | None
    window_seconds: int
    build_tiers: list[TierRow] | None


class DiskRow(TypedDict):
    path: str
    total_bytes: int
    free_bytes: int
    available_bytes: int
    available_source: AvailableSource
    available_known: bool
    severity: NotRequired[Severity | None]
    reason: NotRequired[Reason | None]
    max_builds_to_start: NotRequired[int | None]
    max_builds_to_keep_running: NotRequired[int | None]
    thresholds: NotRequired[ThresholdRow]


@dataclass(frozen=True, kw_only=True)
class BuildTier:
    start_free_bytes: int
    stop_free_bytes: int
    start_available_bytes: int
    stop_available_bytes: int

    def may_start(self, disk: DiskReading) -> bool:
        return (
            disk.free_bytes >= self.start_free_bytes
            and disk.available_bytes >= self.start_available_bytes
        )

    def may_run(self, disk: DiskReading) -> bool:
        return (
            disk.free_bytes >= self.stop_free_bytes
            and disk.available_bytes >= self.stop_available_bytes
        )

    def row(self) -> TierRow:
        return {
            "start_free_bytes": self.start_free_bytes,
            "stop_free_bytes": self.stop_free_bytes,
            "start_available_bytes": self.start_available_bytes,
            "stop_available_bytes": self.stop_available_bytes,
        }


@dataclass(frozen=True)
class DiskPolicy:
    path: str = DEFAULT_DISK_PATH
    available_warning_bytes: int | None = None
    free_floor_bytes: int | None = None
    window_seconds: int = DEFAULT_WINDOW_SECONDS
    build_tiers: tuple[BuildTier, ...] = ()

    def breach(self, disk: DiskReading) -> tuple[Severity, Reason] | None:
        if self.free_floor_bytes is not None and disk.free_bytes < self.free_floor_bytes:
            return "critical", "free_floor"
        if (
            disk.available_known
            and self.available_warning_bytes is not None
            and disk.available_bytes < self.available_warning_bytes
        ):
            return "warning", "available_low"
        return None

    def builds(
        self, disk: DiskReading, allows: Callable[[BuildTier, DiskReading], bool]
    ) -> int | None:
        if not self.build_tiers:
            return None
        count = sum(1 for _ in takewhile(lambda tier: allows(tier, disk), self.build_tiers))
        if disk.available_known:
            return count
        by_free_alone = replace(disk, available_bytes=disk.total_bytes, available_known=True)
        return count if count == self.builds(by_free_alone, allows) else None

    def thresholds(self) -> ThresholdRow:
        return {
            "available_warning_bytes": self.available_warning_bytes,
            "free_floor_bytes": self.free_floor_bytes,
            "window_seconds": self.window_seconds,
            "build_tiers": [tier.row() for tier in self.build_tiers] or None,
        }


@dataclass(frozen=True)
class ResourceConfig:
    monitor: str
    disk: DiskPolicy | None = None


def warning_unknown(row: DiskRow) -> bool:
    limits = row.get("thresholds")
    warning = limits["available_warning_bytes"] if limits is not None else None
    return (
        not row["available_known"]
        and row.get("severity") is None
        and warning is not None
        and row["free_bytes"] < warning
    )


def disk_row(disk: DiskReading, policy: DiskPolicy | None) -> DiskRow:
    figures: DiskRow = {
        "path": disk.path,
        "total_bytes": disk.total_bytes,
        "free_bytes": disk.free_bytes,
        "available_bytes": disk.available_bytes,
        "available_source": disk.available_source,
        "available_known": disk.available_known,
    }
    if policy is None:
        return figures
    severity, reason = policy.breach(disk) or (None, None)
    return {
        **figures,
        "severity": severity,
        "reason": reason,
        "max_builds_to_start": policy.builds(disk, BuildTier.may_start),
        "max_builds_to_keep_running": policy.builds(disk, BuildTier.may_run),
        "thresholds": policy.thresholds(),
    }


def _gib(table: Mapping[str, object], key: str, where: str) -> int:
    value = table.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= MAX_GIB:
        raise ValueError(f"{where}{key} must be a positive number of GiB, at most {MAX_GIB}")
    return math.ceil(value * GIB)


def _tier(value: object, number: int) -> BuildTier:
    where = f"disk.build_tiers[{number}]."
    if not isinstance(value, dict) or value.keys() != set(TIER_KEYS):
        raise ValueError(f"{where[:-1]} must contain exactly {', '.join(TIER_KEYS)}")
    tier = BuildTier(
        start_free_bytes=_gib(value, "start_free_gib", where),
        stop_free_bytes=_gib(value, "stop_free_gib", where),
        start_available_bytes=_gib(value, "start_available_gib", where),
        stop_available_bytes=_gib(value, "stop_available_gib", where),
    )
    if (
        tier.start_free_bytes < tier.stop_free_bytes
        or tier.start_available_bytes < tier.stop_available_bytes
    ):
        raise ValueError(f"{where[:-1]}: each start threshold must be at least its stop threshold")
    return tier


def _tiers(value: object) -> tuple[BuildTier, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("disk.build_tiers must be a non-empty array of tables")
    tiers = tuple(_tier(item, number) for number, item in enumerate(value, 1))
    for lower, higher in pairwise(tiers):
        if any(
            after < before for before, after in zip(astuple(lower), astuple(higher), strict=True)
        ):
            raise ValueError("disk.build_tiers thresholds must not decrease from tier to tier")
    return tiers


def _disk(value: object) -> DiskPolicy:
    if not isinstance(value, dict):
        raise ValueError("disk must be a table")  # noqa: TRY004
    if unknown := sorted(value.keys() - DISK_KEYS):
        raise ValueError(f"unknown disk settings: {', '.join(unknown)}")
    path = value.get("path", DEFAULT_DISK_PATH)
    if (
        not isinstance(path, str)
        or "\0" in path
        or not path.startswith("/")
        or ".." in PurePosixPath(path).parts
    ):
        raise ValueError("disk.path must be an absolute path without '..'")
    warning, floor = (
        _gib(value, key, "disk.") if key in value else None
        for key in ("available_warning_gib", "free_floor_gib")
    )
    if warning is not None and floor is not None and floor > warning:
        raise ValueError("disk.free_floor_gib must be at or below disk.available_warning_gib")
    window = value.get("window_seconds", DEFAULT_WINDOW_SECONDS)
    if type(window) is not int or not 0 < window <= MAX_WINDOW_SECONDS:
        raise ValueError(
            f"disk.window_seconds must be a positive whole number, at most {MAX_WINDOW_SECONDS}"
        )
    tiers = _tiers(value["build_tiers"]) if "build_tiers" in value else ()
    if floor is not None and tiers and floor > tiers[0].stop_free_bytes:
        raise ValueError(
            "disk.free_floor_gib must be at or below stop_free_gib of the first build tier"
        )
    return DiskPolicy(path, warning, floor, window, tiers)


def _document(path: Path) -> dict[str, object] | None:
    raw = read_file(path, MAX_CONFIG_BYTES, follow=True)
    if raw is None:
        if path.is_symlink():
            raise ValueError("link leads to no file")
        return None
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("nested too deeply") from exc


def _monitor(data: Mapping[str, object]) -> str:
    monitor = data.get("monitor")
    if data.keys() - {"monitor", "disk"} or not isinstance(monitor, str) or not valid_name(monitor):
        raise ValueError(
            "must contain only monitor, a configured agent name, and an optional disk table"
        )
    return monitor


def load(path: Path) -> ResourceConfig | None:
    try:
        data = _document(path)
        if data is None:
            return None
        return ResourceConfig(_monitor(data), _disk(data["disk"]) if "disk" in data else None)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def load_monitor(path: Path) -> str | None:
    try:
        data = _document(path)
        return _monitor(data) if data is not None else None
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
