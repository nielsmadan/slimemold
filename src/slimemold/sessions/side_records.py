import json
import math
import subprocess
from collections.abc import Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from slimemold.runtime.files import read_file
from slimemold.runtime.launch_records import check_directory, clock_directory, state_home
from slimemold.runtime.layout import valid_name
from slimemold.sessions import fork_start
from slimemold.sessions.fork_pane import ForkRecord, read_record
from slimemold.sessions.fork_start import ForkPane
from slimemold.sessions.launcher import fork_ready_path
from slimemold.spores.attempt_origin import unique_fields

SIDE_DIRECTORY = "side-sessions"
SIDE_META = ".side"
SIDE_META_KEYS = frozenset({"schema_version", "agent", "name", "harness", "topic", "started_at"})


@dataclass(frozen=True)
class SideMeta:
    agent: str
    name: str
    harness: str
    topic: str | None
    started_at: float


@dataclass(frozen=True)
class LiveSide:
    meta: SideMeta
    record: ForkRecord
    pane: ForkPane


def side_directory(env: Mapping[str, str]) -> Path | None:
    root = state_home(env)
    return None if root is None else clock_directory(root) / SIDE_DIRECTORY


def side_file_paths(directory: Path, name: str) -> tuple[Path, Path, Path, Path]:
    if not valid_name(name):
        raise ValueError(f"invalid side session name: {name!r}")
    notice = directory / f"{name}.notice.md"
    return (
        directory / f"{name}.json",
        directory / f"{name}{SIDE_META}",
        notice,
        fork_ready_path(notice),
    )


def read_side_meta(path: Path) -> SideMeta | None:
    raw = read_file(path, 8192, private=True)
    if raw is None:
        return None
    data = json.loads(raw, object_pairs_hook=unique_fields)
    match data:
        case {
            "schema_version": 1,
            "agent": str(agent),
            "name": str(name),
            "harness": str(harness),
            "topic": str() | None as topic,
            "started_at": int() | float() as started_at,
        } if (
            set(data) == SIDE_META_KEYS
            and type(data["schema_version"]) is int
            and valid_name(agent)
            and valid_name(name)
            and name == path.stem
            and harness in fork_start.LAUNCHER_HARNESSES
            and type(started_at) in (int, float)
            and math.isfinite(started_at)
        ):
            return SideMeta(agent, name, harness, topic, float(started_at))
        case _:
            raise ValueError("not a usable side session metadata file")


def remove_side_files(directory: Path, name: str) -> None:
    for path in side_file_paths(directory, name):
        with suppress(OSError):
            path.unlink(missing_ok=True)


def _probe_side(
    path: Path, env: Mapping[str, str], expected_name: str | None = None
) -> tuple[LiveSide | None, str | None]:
    meta = read_side_meta(path)
    if meta is None or (expected_name is not None and meta.name != expected_name):
        return None, None
    record = read_record(path.with_suffix(".json"))
    pane = None if record is None else fork_start.pane_of(record, env, release=False)
    if record is None or pane is None:
        return None, meta.name
    return (None if pane.dead else LiveSide(meta, record, pane)), None


def prune_stale_sides(directory: Path, env: Mapping[str, str]) -> None:
    for path in sorted(directory.glob(f"*{SIDE_META}")):
        try:
            _, gone_name = _probe_side(path, env)
        except (*fork_start.RECORD_ERRORS, subprocess.SubprocessError):
            continue
        if gone_name is not None:
            remove_side_files(directory, gone_name)


def live_side_sessions(
    env: Mapping[str, str], *, agents: Collection[str] | None = None
) -> tuple[list[LiveSide], list[str]]:
    directory = side_directory(env)
    if directory is None or not directory.exists():
        return [], []
    try:
        check_directory(directory)
        files = sorted(directory.glob(f"*{SIDE_META}"))
    except (OSError, ValueError) as exc:
        return [], [f"side sessions unavailable: {exc}"]
    live, problems = [], []
    for path in files:
        try:
            found, _ = _probe_side(path, env)
        except (*fork_start.RECORD_ERRORS, subprocess.SubprocessError) as exc:
            problems.append(f"side session {path.stem} unavailable: {exc}")
            continue
        if found is not None and (agents is None or found.meta.agent in agents):
            live.append(found)
    return live, problems


def find_live_side(name: str, env: Mapping[str, str]) -> LiveSide | None:
    directory = side_directory(env) if valid_name(name) else None
    path = directory / f"{name}{SIDE_META}" if directory is not None else None
    if directory is None or path is None or not path.exists():
        return None
    check_directory(directory)
    return _probe_side(path, env, expected_name=name)[0]
