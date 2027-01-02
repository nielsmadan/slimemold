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
from typing import Literal

from slimemold.config import service_policy, sync
from slimemold.runtime import layout

MANIFEST_NAME = ".slimemold-init.json"
MANIFEST_SCHEMA_VERSION = 1
PRESET_CHOICES = ("empty", "minimal", "larger")
REQUIRED_TOOLS = ("claude", "tmux", "bellhop", "callboard", "hooklinesinker")


class InitCollisionError(ValueError):
    def __init__(self, paths: Sequence[Path], detail: str | None = None) -> None:
        self.paths = tuple(paths)
        if detail is not None:
            super().__init__(detail)
        else:
            joined = ", ".join(str(p) for p in self.paths)
            super().__init__(f"refusing to overwrite existing file(s): {joined}")


class InitSymlinkError(ValueError):
    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(f"refusing to follow symlink: {path}")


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

    @property
    def prompt_file(self) -> Path:
        return self.fleet_dir / "prompts" / "gardener.md"

    @property
    def schedule_file(self) -> Path:
        return self.fleet_dir / "jobs.schedule"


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
    env: Mapping[str, str] | None = None,
) -> InitPaths:
    source = os.environ if env is None else env
    home = service_policy.account_home(source)
    xdg_config = (
        Path(source["XDG_CONFIG_HOME"]) if source.get("XDG_CONFIG_HOME") else home / ".config"
    )
    resolved_fleet = (
        service_policy.expand_account_home(str(fleet_dir), home=home).absolute()
        if fleet_dir is not None
        else (home / "first-fleet").absolute()
    )
    resolved_config = (xdg_config / "slimemold").absolute()
    resolved_bellhop = (xdg_config / "bellhop" / "config.toml").absolute()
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


def reject_symlinks(path: Path, stop_at: Path | None = None) -> None:
    cur = path
    while True:
        if cur.is_symlink():
            raise InitSymlinkError(cur)
        if stop_at is not None and cur == stop_at:
            break
        if cur.parent == cur:
            break
        cur = cur.parent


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
    for sub in ("definitions", "work"):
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


def _is_allowed_owned_file(candidate: Path, paths: InitPaths) -> bool:
    if not candidate.is_absolute() or ".." in candidate.parts:
        return False
    if candidate in {paths.config_file, paths.launcher_file}:
        return True
    work_root = paths.fleet_dir / "work"
    defs_root = paths.fleet_dir / "definitions"
    return (candidate.is_relative_to(work_root) and candidate != work_root) or (
        candidate.is_relative_to(defs_root) and candidate != defs_root
    )


def _allowed_sync_targets(paths: InitPaths) -> frozenset[Path]:
    return frozenset({paths.prompt_file, paths.schedule_file})


def _extract_bellhop_managed_block_from_text(text: str) -> str | None:
    if sync.BEGIN not in text or sync.END not in text:
        return None
    lines = text.splitlines(keepends=True)
    block: list[str] = []
    inside = False
    for line in lines:
        stripped = line.strip()
        if stripped == sync.BEGIN:
            inside = True
            block.append(line)
            continue
        if inside:
            block.append(line)
            if stripped == sync.END:
                return "".join(block)
    return None


def _extract_bellhop_managed_block(path: Path) -> str | None:
    if not path.is_file():
        return None
    return _extract_bellhop_managed_block_from_text(path.read_text(encoding="utf-8"))


def _is_under_allowed_root(path: Path, roots: Sequence[Path]) -> bool:
    if ".." in path.parts:
        return False
    return any(path.is_relative_to(root) for root in roots)


def _validate_manifest_targets(raw: dict[str, object], paths: InitPaths) -> None:
    files_map = raw.get("files", {})
    if not isinstance(files_map, dict):
        raise TypeError("invalid files in init manifest")
    for key in files_map:
        candidate = Path(str(key))
        if not _is_allowed_owned_file(candidate, paths):
            raise ValueError(f"disallowed path in init manifest files: {candidate}")
    allowed_sync = _allowed_sync_targets(paths)
    sync_map = raw.get("sync_outputs", {})
    if not isinstance(sync_map, dict):
        raise TypeError("invalid sync_outputs in init manifest")
    for key in sync_map:
        candidate = Path(str(key))
        if not candidate.is_absolute() or candidate not in allowed_sync:
            raise ValueError(f"disallowed path in init manifest sync_outputs: {candidate}")
    allowed_roots = (paths.fleet_dir, paths.config_dir)
    created = raw.get("created_dirs", [])
    if not isinstance(created, list):
        raise TypeError("invalid created_dirs in init manifest")
    for item in created:
        candidate = Path(str(item))
        if not candidate.is_absolute() or not _is_under_allowed_root(candidate, allowed_roots):
            raise ValueError(f"disallowed directory in init manifest: {candidate}")


def _validate_manifest(raw: object, paths: InitPaths) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise TypeError(f"invalid init manifest: {paths.manifest_path}")
    if raw.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(f"unsupported init manifest schema: {raw.get('schema_version')!r}")
    if raw.get("preset") != "minimal":
        raise ValueError(f"unsupported init manifest preset: {raw.get('preset')!r}")
    if (
        raw.get("fleet_dir") != str(paths.fleet_dir)
        or raw.get("config_dir") != str(paths.config_dir)
        or raw.get("bellhop_config") != str(paths.bellhop_config)
    ):
        raise ValueError(
            f"init manifest roots do not match {paths.fleet_dir}, {paths.config_dir}, "
            f"and {paths.bellhop_config}"
        )
    _validate_manifest_targets(raw, paths)
    return raw


def _load_manifest(paths: InitPaths) -> dict[str, object] | None:
    if not paths.manifest_path.exists():
        return None
    reject_symlinks(paths.manifest_path)
    raw: object = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
    return _validate_manifest(raw, paths)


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


def _record_missing_parents(
    target: Path, created_dirs: list[str], stop_at: Path, allowed_roots: Sequence[Path]
) -> None:
    missing: list[Path] = []
    cur = target.parent
    while not cur.exists():
        missing.append(cur)
        if cur in {stop_at, cur.parent}:
            break
        cur = cur.parent
    for directory in reversed(missing):
        directory.mkdir(exist_ok=True)
        if _is_under_allowed_root(directory, allowed_roots):
            key = str(directory)
            if key not in created_dirs:
                created_dirs.append(key)


def _write_exclusive(target: Path, content: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(target, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
    except OSError:
        target.unlink(missing_ok=True)
        raise


def _verify_config_and_agents(paths: InitPaths) -> tuple[sync.Settings, list[layout.Agent]]:
    settings = sync.load_settings(paths.config_file)
    reject_symlinks(settings.prompt_dir)
    reject_symlinks(settings.bellhop_config)
    if settings.schedule_file is not None:
        reject_symlinks(settings.schedule_file)
    expected_agents_dir = (paths.fleet_dir / "definitions").resolve()
    expected_prompt_dir = (paths.fleet_dir / "prompts").resolve()
    expected_schedule = paths.schedule_file.resolve()
    expected_bellhop = paths.bellhop_config.resolve()
    if (
        settings.agents_dir.resolve() != expected_agents_dir
        or settings.prompt_dir.resolve() != expected_prompt_dir
        or settings.bellhop_config.resolve() != expected_bellhop
        or (
            settings.schedule_file is not None
            and settings.schedule_file.resolve() != expected_schedule
        )
    ):
        raise ValueError(
            "config.toml was redirected away from the init-managed fleet paths; "
            "run `slimemold sync` directly instead"
        )
    agents = layout.load_agents(settings.agents_dir)
    names = [agent.name for agent in agents]
    if names != ["gardener"]:
        raise ValueError(
            f"unexpected agent definitions in {settings.agents_dir}: {', '.join(names)}; "
            "run `slimemold sync` directly instead"
        )
    return settings, agents


def _expected_sync_hashes(
    settings: sync.Settings, agents: list[layout.Agent], paths: InitPaths
) -> tuple[str, str, str | None]:
    rendering = sync.render(
        settings,
        agents,
        lambda agent: agent.engines[0],
        {},
        0.0,
        config_path=paths.config_file,
    )
    prompt_sha = _sha256_bytes(agents[0].prompt.encode("utf-8"))
    schedule_sha = _sha256_bytes(sync.render_schedule(agents).encode("utf-8"))
    block = (
        _extract_bellhop_managed_block_from_text(rendering.bellhop)
        if rendering.bellhop is not None
        else None
    )
    block_sha = _sha256_bytes(block.encode("utf-8")) if block is not None else None
    return prompt_sha, schedule_sha, block_sha


def plan_sync_step(paths: InitPaths) -> Literal["run", "skip"]:
    manifest = _load_manifest(paths)
    if manifest is None:
        raise FileNotFoundError(f"no init manifest found at {paths.manifest_path}")
    settings, agents = _verify_config_and_agents(paths)
    sync_outputs_raw = manifest.get("sync_outputs", {})
    owned_sync: dict[str, str] = (
        {str(k): str(v) for k, v in sync_outputs_raw.items()}
        if isinstance(sync_outputs_raw, dict)
        else {}
    )
    owned_bellhop_sha = manifest.get("bellhop_block_sha256")

    if owned_sync and isinstance(owned_bellhop_sha, str):
        for raw_path, expected_sha in owned_sync.items():
            target = Path(raw_path)
            if not target.is_file() or _sha256_file(target) != expected_sha:
                raise InitCollisionError(
                    (target,),
                    f"sync output was modified or removed ({target}); "
                    "review your changes or run `slimemold sync` directly",
                )
        current_block = _extract_bellhop_managed_block(settings.bellhop_config)
        if (
            current_block is None
            or _sha256_bytes(current_block.encode("utf-8")) != owned_bellhop_sha
        ):
            raise InitCollisionError(
                (settings.bellhop_config,),
                f"managed block in {settings.bellhop_config} was modified; "
                "review your changes or run `slimemold sync` directly",
            )
        return "skip"

    prompt_sha, schedule_sha, block_sha = _expected_sync_hashes(settings, agents, paths)
    for candidate, expected_sha in (
        (paths.prompt_file, prompt_sha),
        (paths.schedule_file, schedule_sha),
    ):
        if candidate.exists() and (
            not candidate.is_file() or _sha256_file(candidate) != expected_sha
        ):
            raise InitCollisionError((candidate,))
    existing_block = _extract_bellhop_managed_block(settings.bellhop_config)
    if (
        existing_block is not None
        and block_sha is not None
        and (_sha256_bytes(existing_block.encode("utf-8")) != block_sha)
    ):
        raise InitCollisionError(
            (settings.bellhop_config,),
            f"refusing to overwrite existing slimemold managed block in {settings.bellhop_config}",
        )
    manifest["pending_sync_hashes"] = {
        str(paths.prompt_file): prompt_sha,
        str(paths.schedule_file): schedule_sha,
        "bellhop_block": block_sha,
    }
    _write_manifest(paths.manifest_path, manifest)
    return "run"


def record_sync_outputs(paths: InitPaths) -> None:
    manifest = _load_manifest(paths)
    if manifest is None:
        return
    settings = sync.load_settings(paths.config_file)
    sync_outputs: dict[str, str] = {}
    for candidate in (paths.prompt_file, paths.schedule_file):
        if candidate.is_file():
            sync_outputs[str(candidate)] = _sha256_file(candidate)
    block = _extract_bellhop_managed_block(settings.bellhop_config)
    manifest["sync_outputs"] = sync_outputs
    manifest["bellhop_block_sha256"] = _sha256_bytes(block.encode("utf-8")) if block else None
    manifest.pop("pending_sync_hashes", None)
    _write_manifest(paths.manifest_path, manifest)


def _check_initial_collisions(
    paths: InitPaths,
    planned: Mapping[Path, bytes],
    tracked: Mapping[str, str],
    manifest: dict[str, object] | None,
    home: Path,
) -> None:
    for target in planned:
        reject_symlinks(target, stop_at=home)
    collisions = [target for target in planned if target.exists() and str(target) not in tracked]
    if collisions:
        raise InitCollisionError(collisions)
    if manifest is None:
        if _extract_bellhop_managed_block(paths.bellhop_config) is not None:
            raise InitCollisionError(
                (paths.bellhop_config,),
                f"refusing to overwrite existing slimemold managed block in {paths.bellhop_config}",
            )
        for sync_target in (paths.prompt_file, paths.schedule_file):
            if sync_target.exists():
                raise InitCollisionError((sync_target,))


def prepare_minimal(
    paths: InitPaths,
    *,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> PrepareResult:
    home = service_policy.account_home(env)
    reject_symlinks(paths.fleet_dir)
    reject_symlinks(paths.config_dir)
    reject_symlinks(paths.bellhop_config)

    template = template_root()
    planned = _planned_files(template, paths, home, bin_dir)
    manifest = _load_manifest(paths)
    tracked_raw = manifest.get("files", {}) if manifest else {}
    tracked: dict[str, str] = (
        {str(k): str(v) for k, v in tracked_raw.items()} if isinstance(tracked_raw, dict) else {}
    )
    created_raw = manifest.get("created_dirs", []) if manifest else []
    created_dirs: list[str] = (
        [str(item) for item in created_raw] if isinstance(created_raw, list) else []
    )
    sync_outputs_raw = manifest.get("sync_outputs", {}) if manifest else {}
    sync_outputs: dict[str, str] = (
        {str(k): str(v) for k, v in sync_outputs_raw.items()}
        if isinstance(sync_outputs_raw, dict)
        else {}
    )
    bellhop_block_sha = manifest.get("bellhop_block_sha256") if manifest else None
    sync_in_progress = bool(manifest.get("sync_in_progress", False)) if manifest else False

    _check_initial_collisions(paths, planned, tracked, manifest, home)

    new_tracked = dict(tracked)
    for target, content in planned.items():
        key = str(target)
        if key not in new_tracked:
            new_tracked[key] = _sha256_bytes(content)

    allowed_roots = (paths.fleet_dir, paths.config_dir)
    _record_missing_parents(paths.manifest_path, created_dirs, home, allowed_roots)
    manifest_body: dict[str, object] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "preset": "minimal",
        "fleet_dir": str(paths.fleet_dir),
        "config_dir": str(paths.config_dir),
        "bellhop_config": str(paths.bellhop_config),
        "files": new_tracked,
        "sync_outputs": sync_outputs,
        "bellhop_block_sha256": bellhop_block_sha,
        "sync_in_progress": sync_in_progress,
        "created_dirs": created_dirs,
    }
    _write_manifest(paths.manifest_path, manifest_body)

    written: list[Path] = []
    unchanged: list[Path] = []
    preserved_edits: list[Path] = []

    for target, content in planned.items():
        key = str(target)
        if not target.exists():
            _record_missing_parents(target, created_dirs, home, allowed_roots)
            _write_exclusive(target, content)
            new_tracked[key] = _sha256_bytes(content)
            written.append(target)
        else:
            current_digest = _sha256_file(target)
            if current_digest == new_tracked.get(key):
                unchanged.append(target)
            else:
                preserved_edits.append(target)

    manifest_body["files"] = new_tracked
    manifest_body["created_dirs"] = created_dirs
    _write_manifest(paths.manifest_path, manifest_body)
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


def strip_owned_bellhop_block(path: Path, expected_sha256: str | None) -> bool:
    if expected_sha256 is None or not path.is_file():
        return False
    reject_symlinks(path)
    block = _extract_bellhop_managed_block(path)
    if block is None or _sha256_bytes(block.encode("utf-8")) != expected_sha256:
        return False
    text = path.read_text(encoding="utf-8")
    new_text = text.replace(block, "", 1)
    if new_text == text:
        return False
    mode = path.stat().st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".bellhop-undo-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
        os.chmod(tmp_path, mode)
        tmp_path.replace(path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _check_undo_bellhop_block(bellhop_path: Path, expected_block_sha: str | None) -> None:
    if expected_block_sha is None or not bellhop_path.is_file():
        return
    text = bellhop_path.read_text(encoding="utf-8")
    if sync.BEGIN in text or sync.END in text:
        existing_block = _extract_bellhop_managed_block_from_text(text)
        if (
            existing_block is None
            or _sha256_bytes(existing_block.encode("utf-8")) != expected_block_sha
        ):
            raise ValueError(
                f"refusing undo: managed block in {bellhop_path} is damaged or was modified after init"
            )


def _check_undo_preflight(
    paths: InitPaths,
    manifest: dict[str, object],
    tracked: Mapping[str, str],
    created_dirs: Sequence[Path],
    bellhop_path: Path,
) -> tuple[dict[str, str], str | None]:
    reject_symlinks(bellhop_path)
    reject_symlinks(paths.fleet_dir / "prompts")
    for directory in created_dirs:
        reject_symlinks(directory)
    for raw_path in tracked:
        reject_symlinks(Path(raw_path))

    defs_dir = paths.fleet_dir / "definitions"
    if defs_dir.is_dir() and not defs_dir.is_symlink():
        agents = layout.load_agents(defs_dir)
        extras = [agent.name for agent in agents if agent.name != "gardener"]
        if extras:
            raise ValueError(
                f"refusing undo: extra agent definition(s) found ({', '.join(extras)}); "
                "remove them or clean up manually"
            )

    sync_raw = manifest.get("sync_outputs", {})
    sync_outputs: dict[str, str] = (
        {str(k): str(v) for k, v in sync_raw.items()} if isinstance(sync_raw, dict) else {}
    )
    bellhop_block_sha = manifest.get("bellhop_block_sha256")
    expected_block_sha = bellhop_block_sha if isinstance(bellhop_block_sha, str) else None

    pending_raw = manifest.get("pending_sync_hashes")
    if isinstance(pending_raw, dict) and not sync_outputs and expected_block_sha is None:
        for candidate in (paths.prompt_file, paths.schedule_file):
            reject_symlinks(candidate)
            expected = pending_raw.get(str(candidate))
            if isinstance(expected, str) and candidate.exists():
                if not candidate.is_file() or _sha256_file(candidate) != expected:
                    raise ValueError(
                        f"refusing undo: interrupted sync output {candidate} does not match expected hash"
                    )
                sync_outputs[str(candidate)] = expected
        pending_block = pending_raw.get("bellhop_block")
        if isinstance(pending_block, str):
            expected_block_sha = pending_block

    for raw_path in sync_outputs:
        reject_symlinks(Path(raw_path))
    _check_undo_bellhop_block(bellhop_path, expected_block_sha)
    return sync_outputs, expected_block_sha


def undo_minimal(paths: InitPaths) -> UndoResult:
    reject_symlinks(paths.fleet_dir)
    reject_symlinks(paths.config_dir)
    manifest = _load_manifest(paths)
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
    bellhop_path = Path(str(manifest.get("bellhop_config", paths.bellhop_config)))
    sync_outputs, expected_block_sha = _check_undo_preflight(
        paths, manifest, tracked, created_dirs, bellhop_path
    )

    removed: list[Path] = []
    preserved: list[Path] = []

    for raw_path, recorded_digest in sorted({**tracked, **sync_outputs}.items()):
        target = Path(raw_path)
        if not target.exists():
            continue
        reject_symlinks(target)
        if target.is_file() and _sha256_file(target) == recorded_digest:
            target.unlink()
            removed.append(target)
        else:
            preserved.append(target)

    bellhop_cleaned = strip_owned_bellhop_block(bellhop_path, expected_block_sha)

    if paths.manifest_path.exists():
        paths.manifest_path.unlink()
        removed.append(paths.manifest_path)

    prompt_dir = paths.fleet_dir / "prompts"
    if prompt_dir.is_dir() and not prompt_dir.is_symlink():
        with contextlib.suppress(OSError):
            prompt_dir.rmdir()

    for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
        if directory.is_dir() and not directory.is_symlink():
            with contextlib.suppress(OSError):
                directory.rmdir()

    return UndoResult(
        removed=tuple(removed),
        preserved=tuple(preserved),
        bellhop_cleaned=bellhop_cleaned,
    )
