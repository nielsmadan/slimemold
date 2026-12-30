import os
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import time
from itertools import combinations
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from slimemold.runtime.files import read_file

CONFIG = "cleanup.toml"
MAX_CONFIG_BYTES = 64 * 1024
DEFAULT_ZONE = "UTC"
DEFAULT_WORKTREE_HOURS = 24
DEFAULT_SCRATCH_HOURS = 48
MAX_HOURS = 24 * 365
MAX_TARGETS = 1000
DRY_RUN = "dry_run"
APPLY = "apply"
CARGO_TARGET = "cargo_target"
QUARANTINE = "quarantine"
KEYS = frozenset(
    {
        "mode",
        "at",
        "zone",
        "work_roots",
        "clone_roots",
        "scratch_roots",
        "worktree_min_age_hours",
        "scratch_min_age_hours",
        "exact_targets",
    }
)
TARGET_KEYS = frozenset({"path", "dev", "ino", "kind"})
SHARED_TEMPORARY = tuple(
    Path(name)
    for name in ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp")  # noqa: S108
)
HHMM = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")

type Mode = Literal["dry_run", "apply"]
type TargetKind = Literal["cargo_target", "quarantine"]


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ExactTarget:
    path: Path
    dev: int
    ino: int
    kind: TargetKind


@dataclass(frozen=True)
class Settings:
    mode: Mode = "dry_run"
    at: time | None = None
    zone: str = DEFAULT_ZONE
    work_roots: tuple[Path, ...] = ()
    clone_roots: tuple[Path, ...] = ()
    scratch_roots: tuple[Path, ...] = ()
    worktree_min_age_hours: int = DEFAULT_WORKTREE_HOURS
    scratch_min_age_hours: int = DEFAULT_SCRATCH_HOURS
    exact_targets: tuple[ExactTarget, ...] = ()


def overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _check_apart(paths: Sequence[Path], key: str) -> None:
    if any(overlap(first, second) for first, second in combinations(paths, 2)):
        raise ConfigError(f"{key} must not overlap each other")


def _mode(raw: object) -> Mode:
    if raw is None or raw == DRY_RUN:
        return "dry_run"
    if raw == APPLY:
        return "apply"
    raise ConfigError(f'mode must be "{DRY_RUN}" or "{APPLY}"')


def _at(raw: object) -> time | None:
    if raw is None:
        return None
    match = HHMM.fullmatch(raw) if isinstance(raw, str) else None
    if match is None:
        raise ConfigError("at must be HH:MM")
    return time(int(match[1]), int(match[2]))


def _zone(raw: object) -> str:
    if raw is None:
        return DEFAULT_ZONE
    if not isinstance(raw, str) or not raw or raw != raw.strip() or "\0" in raw:
        raise ConfigError("zone must be an IANA time zone name")
    try:
        ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ConfigError("unknown IANA time zone") from exc
    return raw


def _hours(raw: object, key: str, default: int) -> int:
    if raw is None:
        return default
    if type(raw) is not int or not 1 <= raw <= MAX_HOURS:
        raise ConfigError(f"{key} must be an integer between 1 and {MAX_HOURS}")
    return raw


def _path(raw: object, key: str) -> Path:
    if not isinstance(raw, str) or not raw.isprintable() or not raw.startswith("/"):
        raise ConfigError(f"{key} must hold absolute paths")
    if ".." in raw.split("/"):
        raise ConfigError(f"{key} must not contain '..'")
    path = Path(os.path.normpath("/" + raw.lstrip("/")))
    if path == Path("/"):
        raise ConfigError(f"{key} must not name the root directory")
    return path


def _roots(raw: object, key: str) -> tuple[Path, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{key} must be a list of absolute paths")
    roots = tuple(_path(item, key) for item in raw)
    _check_apart(roots, key)
    return roots


def _number(raw: object, key: str) -> int:
    if type(raw) is not int or raw < 0:
        raise ConfigError(f"exact_targets {key} must be a non-negative integer")
    return raw


def _target_kind(raw: object) -> TargetKind:
    if raw == CARGO_TARGET:
        return "cargo_target"
    if raw == QUARANTINE:
        return "quarantine"
    raise ConfigError(f'exact_targets kind must be "{CARGO_TARGET}" or "{QUARANTINE}"')


def _targets(raw: object) -> tuple[ExactTarget, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_TARGETS:
        raise ConfigError(f"exact_targets must be at most {MAX_TARGETS} tables")
    found: list[ExactTarget] = []
    for item in raw:
        if not isinstance(item, dict) or item.keys() != TARGET_KEYS:
            raise ConfigError("each exact_targets entry needs exactly path, dev, ino and kind")
        found.append(
            ExactTarget(
                _path(item["path"], "exact_targets path"),
                _number(item["dev"], "dev"),
                _number(item["ino"], "ino"),
                _target_kind(item["kind"]),
            )
        )
    _check_apart([target.path for target in found], "exact_targets")
    return tuple(found)


def check_placement(settings: Settings, *, home: Path, temporary: Sequence[Path] = ()) -> None:
    removable = {
        "work_roots": settings.work_roots,
        "scratch_roots": settings.scratch_roots,
        "exact_targets": tuple(target.path for target in settings.exact_targets),
    }
    for key, paths in removable.items():
        for path in paths:
            if home.is_relative_to(path):
                raise ConfigError(f"{key} must not contain the home directory")
            if any(overlap(path, clone) for clone in settings.clone_roots):
                raise ConfigError(f"{key} must not overlap clone_roots")
    for work in settings.work_roots:
        if any(overlap(work, scratch) for scratch in settings.scratch_roots):
            raise ConfigError("work_roots must not overlap scratch_roots")
    for scratch in settings.scratch_roots:
        if any(shared.is_relative_to(scratch) for shared in (*SHARED_TEMPORARY, *temporary)):
            raise ConfigError("scratch_roots must not be a shared temporary directory")
    for target in settings.exact_targets:
        if any(
            root.is_relative_to(target.path)
            for root in (*settings.work_roots, *settings.scratch_roots)
        ):
            raise ConfigError("exact_targets must not contain a configured root")


def parse_settings(text: str, *, home: Path) -> Settings:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML: {exc}") from exc
    if unknown := data.keys() - KEYS:
        raise ConfigError(f"unknown keys in cleanup config: {', '.join(sorted(unknown))}")
    settings = Settings(
        mode=_mode(data.get("mode")),
        at=_at(data.get("at")),
        zone=_zone(data.get("zone")),
        work_roots=_roots(data.get("work_roots"), "work_roots"),
        clone_roots=_roots(data.get("clone_roots"), "clone_roots"),
        scratch_roots=_roots(data.get("scratch_roots"), "scratch_roots"),
        worktree_min_age_hours=_hours(
            data.get("worktree_min_age_hours"), "worktree_min_age_hours", DEFAULT_WORKTREE_HOURS
        ),
        scratch_min_age_hours=_hours(
            data.get("scratch_min_age_hours"), "scratch_min_age_hours", DEFAULT_SCRATCH_HOURS
        ),
        exact_targets=_targets(data.get("exact_targets")),
    )
    if not (settings.work_roots or settings.scratch_roots or settings.exact_targets):
        raise ConfigError("cleanup config names no work_roots, scratch_roots or exact_targets")
    if settings.work_roots and not settings.clone_roots:
        raise ConfigError("work_roots need clone_roots")
    check_placement(settings, home=home)
    return settings


def load_settings(path: Path, *, home: Path) -> Settings | None:
    try:
        raw = read_file(path, MAX_CONFIG_BYTES, follow=True)
    except (OSError, ValueError) as exc:
        raise ConfigError(str(exc)) from exc
    if raw is None:
        if path.is_symlink():
            raise ConfigError("cleanup config link leads to no file")
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError("cleanup config must be valid UTF-8") from exc
    return parse_settings(text, home=home)
