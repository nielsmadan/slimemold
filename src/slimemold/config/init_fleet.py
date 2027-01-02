from __future__ import annotations

import contextlib
import hashlib
import importlib.resources
import json
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from slimemold.config import service_policy, sync

MANIFEST_NAME = ".slimemold-init.json"
MANIFEST_SCHEMA_VERSION = 1
PRESET_CHOICES = ("empty", "minimal", "larger")
REQUIRED_TOOLS = ("claude", "tmux", "bellhop", "callboard", "hooklinesinker")


class InitCollisionError(ValueError):
    def __init__(self, paths: Sequence[Path]) -> None:
        self.paths = tuple(paths)
        joined = ", ".join(str(p) for p in self.paths)
        super().__init__(f"refusing to overwrite existing file(s): {joined}")


@dataclass(frozen=True)
class InitPaths:
    fleet_dir: Path
    config_dir: Path
    bellhop_config: Path

    @property
    def manifest_path(self) -> Path:
        return self.fleet_dir / MANIFEST_NAME

    @property
    def claude_dir(self) -> Path:
        return self.fleet_dir / "claude"

    @property
    def work_dir(self) -> Path:
        return self.fleet_dir / "work"

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.toml"

    @property
    def launcher_file(self) -> Path:
        return self.config_dir / "launcher.toml"


@dataclass(frozen=True)
class PrepareResult:
    written: tuple[Path, ...]
    unchanged: tuple[Path, ...]
    preserved_edits: tuple[Path, ...]


@dataclass(frozen=True)
class UndoResult:
    removed: tuple[Path, ...]
    preserved: tuple[Path, ...]
    bellhop_cleaned: bool


def default_paths(
    fleet_dir: Path | None = None,
    config_dir: Path | None = None,
    bellhop_config: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> InitPaths:
    source = os.environ if env is None else env
    home = service_policy.account_home(source)
    xdg_config = (
        Path(source["XDG_CONFIG_HOME"]) if source.get("XDG_CONFIG_HOME") else home / ".config"
    )
    resolved_fleet = (
        service_policy.expand_account_home(str(fleet_dir), home=home)
        if fleet_dir is not None
        else home / "first-fleet"
    )
    resolved_config = (
        service_policy.expand_account_home(str(config_dir), home=home)
        if config_dir is not None
        else xdg_config / "slimemold"
    )
    resolved_bellhop = (
        service_policy.expand_account_home(str(bellhop_config), home=home)
        if bellhop_config is not None
        else xdg_config / "bellhop" / "config.toml"
    )
    return InitPaths(
        fleet_dir=resolved_fleet,
        config_dir=resolved_config,
        bellhop_config=resolved_bellhop,
    )


def template_root() -> Path:
    packaged = importlib.resources.files("slimemold.config").joinpath("first_fleet")
    if packaged.is_dir():
        return Path(str(packaged))
    repo_example = Path(__file__).resolve().parents[3] / "examples" / "first-fleet"
    if repo_example.is_dir():
        return repo_example
    raise FileNotFoundError("first-fleet template resources are not available in this installation")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _format_path_for_toml(path: Path, home: Path) -> str:
    try:
        rel = path.relative_to(home)
    except ValueError:
        return str(path)
    return f"~/{rel.as_posix()}" if rel.parts else "~"


def _render_config_toml(template: str, paths: InitPaths, home: Path) -> str:
    fleet_str = _format_path_for_toml(paths.fleet_dir, home)
    launcher_str = _format_path_for_toml(paths.launcher_file, home)
    bellhop_str = _format_path_for_toml(paths.bellhop_config, home)
    rendered = template.replace("~/first-fleet", fleet_str)
    rendered = rendered.replace("~/.config/slimemold/launcher.toml", launcher_str)
    return rendered.replace("~/.config/bellhop/config.toml", bellhop_str)


def _render_launcher_toml(
    template: str,
    paths: InitPaths,
    home: Path,
    bin_dir: Path | None,
) -> str:
    fleet_str = _format_path_for_toml(paths.fleet_dir, home)
    rendered = template.replace("~/first-fleet", fleet_str)
    if bin_dir is not None:
        bin_str = _format_path_for_toml(bin_dir, home)
        if f'"{bin_str}"' not in rendered:
            rendered = rendered.replace("path_first = [", f'path_first = ["{bin_str}", ', 1)
    return rendered


def _planned_files(
    template: Path,
    paths: InitPaths,
    home: Path,
    bin_dir: Path | None,
) -> dict[Path, bytes]:
    planned: dict[Path, bytes] = {}
    for sub in ("claude", "definitions", "work"):
        src_root = template / sub
        for src in sorted(src_root.rglob("*")):
            if src.is_file():
                rel = src.relative_to(template)
                planned[paths.fleet_dir / rel] = src.read_bytes()
    cfg_template = (template / "config" / "config.toml").read_text(encoding="utf-8")
    launcher_template = (template / "config" / "launcher.toml").read_text(encoding="utf-8")
    planned[paths.config_file] = _render_config_toml(cfg_template, paths, home).encode("utf-8")
    planned[paths.launcher_file] = _render_launcher_toml(
        launcher_template, paths, home, bin_dir
    ).encode("utf-8")
    return planned


def _load_manifest(path: Path) -> dict[str, object] | None:
    if not path.exists():
        return None
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"invalid init manifest: {path}")
    return raw


def _write_manifest(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".slimemold-init-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        tmp_path.replace(path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def _record_missing_parents(target: Path, created_dirs: list[str]) -> None:
    missing: list[Path] = []
    cur = target.parent
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for directory in reversed(missing):
        directory.mkdir(exist_ok=True)
        key = str(directory)
        if key not in created_dirs:
            created_dirs.append(key)


def prepare_minimal(
    paths: InitPaths,
    *,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> PrepareResult:
    home = service_policy.account_home(env)
    template = template_root()
    planned = _planned_files(template, paths, home, bin_dir)
    manifest = _load_manifest(paths.manifest_path)
    tracked_raw = manifest.get("files", {}) if manifest else {}
    tracked: dict[str, str] = (
        {str(k): str(v) for k, v in tracked_raw.items()} if isinstance(tracked_raw, dict) else {}
    )
    created_raw = manifest.get("created_dirs", []) if manifest else []
    created_dirs: list[str] = (
        [str(item) for item in created_raw] if isinstance(created_raw, list) else []
    )

    collisions = [target for target in planned if target.exists() and str(target) not in tracked]
    if collisions:
        raise InitCollisionError(collisions)

    written: list[Path] = []
    unchanged: list[Path] = []
    preserved_edits: list[Path] = []
    new_tracked = dict(tracked)

    for target, content in planned.items():
        key = str(target)
        expected_digest = _sha256_bytes(content)
        if not target.exists():
            _record_missing_parents(target, created_dirs)
            target.write_bytes(content)
            new_tracked[key] = expected_digest
            written.append(target)
        else:
            current_digest = _sha256_file(target)
            if current_digest == tracked.get(key):
                unchanged.append(target)
            else:
                preserved_edits.append(target)

    _write_manifest(
        paths.manifest_path,
        {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "preset": "minimal",
            "fleet_dir": str(paths.fleet_dir),
            "config_dir": str(paths.config_dir),
            "bellhop_config": str(paths.bellhop_config),
            "files": new_tracked,
            "created_dirs": created_dirs,
        },
    )
    return PrepareResult(
        written=tuple(written),
        unchanged=tuple(unchanged),
        preserved_edits=tuple(preserved_edits),
    )


def check_prerequisites(
    required: Sequence[str] = REQUIRED_TOOLS,
    *,
    extra_path: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
) -> list[str]:
    source = os.environ if env is None else env
    base_path = source.get("PATH", "")
    parts = [str(p) for p in extra_path if p]
    if base_path:
        parts.append(base_path)
    search_path = os.pathsep.join(parts)
    return [tool for tool in required if shutil.which(tool, path=search_path) is None]


def claude_first_start_done(claude_dir: Path) -> bool:
    return (claude_dir / ".claude.json").exists()


def strip_bellhop_managed_block(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    if sync.BEGIN not in text or sync.END not in text:
        return False
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    inside = False
    for line in lines:
        stripped = line.strip()
        if stripped == sync.BEGIN:
            inside = True
            continue
        if stripped == sync.END and inside:
            inside = False
            continue
        if not inside:
            kept.append(line)
    new_text = "".join(kept).lstrip("\n")
    if new_text == text:
        return False
    path.write_text(new_text, encoding="utf-8")
    return True


def _remove_generated_sync_outputs(fleet_dir: Path, removed: list[Path]) -> None:
    schedule_file = fleet_dir / "jobs.schedule"
    if schedule_file.is_file():
        schedule_file.unlink()
        removed.append(schedule_file)
    prompt_dir = fleet_dir / "prompts"
    if prompt_dir.is_dir():
        for item in sorted(prompt_dir.rglob("*"), reverse=True):
            if item.is_file():
                item.unlink()
                removed.append(item)
            elif item.is_dir():
                with contextlib.suppress(OSError):
                    item.rmdir()
        with contextlib.suppress(OSError):
            prompt_dir.rmdir()


def undo_minimal(paths: InitPaths) -> UndoResult:
    manifest = _load_manifest(paths.manifest_path)
    if manifest is None:
        raise FileNotFoundError(
            f"no init manifest found at {paths.manifest_path}; refusing to remove untracked files"
        )
    tracked_raw = manifest.get("files", {})
    tracked: dict[str, str] = (
        {str(k): str(v) for k, v in tracked_raw.items()} if isinstance(tracked_raw, dict) else {}
    )
    created_raw = manifest.get("created_dirs", [])
    created_dirs: list[Path] = (
        [Path(str(item)) for item in created_raw if isinstance(item, str)]
        if isinstance(created_raw, list)
        else []
    )

    removed: list[Path] = []
    preserved: list[Path] = []

    for raw_path, recorded_digest in sorted(tracked.items()):
        target = Path(raw_path)
        if not target.exists():
            continue
        if target.is_file() and _sha256_file(target) == recorded_digest:
            target.unlink()
            removed.append(target)
        else:
            preserved.append(target)

    _remove_generated_sync_outputs(paths.fleet_dir, removed)
    bellhop_cleaned = strip_bellhop_managed_block(paths.bellhop_config)

    if paths.manifest_path.exists():
        paths.manifest_path.unlink()
        removed.append(paths.manifest_path)

    for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
        if directory.is_dir():
            with contextlib.suppress(OSError):
                directory.rmdir()

    return UndoResult(
        removed=tuple(removed),
        preserved=tuple(preserved),
        bellhop_cleaned=bellhop_cleaned,
    )
