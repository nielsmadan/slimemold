import contextlib
import getpass
import importlib.metadata
import os
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import TextIO

from .fetch import (
    SAFE_PATH,
    GitRunner,
    fetch_url,
    resolve_main_commit,
    safe_extract_sdist_metadata,
    unpack_git_archive,
    verify_sha256,
)
from .model import (
    COMMAND_NAME,
    DEFAULT_KEEP,
    DEFAULT_LIVE_HOURS,
    MIN_PYTHON,
    TOOL_NAME,
    InstallError,
    InstallPaths,
    InstallSources,
    InterruptedAfterSwitch,
    PrunePolicy,
    UsageError,
    VersionEntry,
    ensure_zero_runtime_dependencies,
    format_deploy_log_entry,
    is_version_dir_name,
    main_dir_name,
    parse_recently_live,
    parse_release_digests,
    parse_repository_slug,
    parse_sha256sums,
    resolve_release_digests,
    select_prune_targets,
    validate_git_ref,
    validate_installed_version,
    validate_pin,
    validate_release_version,
)

PYTHON_VERSION_PARTS = 2


@dataclass(frozen=True)
class InstallTarget:
    release_version: str | None = None
    main_ref: str | None = None

    def validated(self) -> "InstallTarget":
        if (self.release_version is None) == (self.main_ref is None):
            raise UsageError("specify either an exact release version or --main")
        if self.release_version is not None:
            return InstallTarget(release_version=validate_release_version(self.release_version))
        if self.main_ref is None:
            raise UsageError("specify either an exact release version or --main")
        return InstallTarget(main_ref=validate_git_ref(self.main_ref))


@dataclass(frozen=True)
class SwitchOptions:
    pins: Sequence[str] = ()
    now: datetime | None = None
    actor: str | None = None
    keep: int = DEFAULT_KEEP
    live_hours: int = DEFAULT_LIVE_HOURS
    stderr: TextIO | None = None


@dataclass(frozen=True)
class _BuildRuntime:
    paths: InstallPaths
    sources: InstallSources
    python: Path
    env: Mapping[str, str]
    work_dir: Path


@dataclass(frozen=True)
class InstalledVersionInfo:
    version: str
    complete: bool
    executable: bool
    current: bool
    previous: bool


@dataclass(frozen=True)
class InstallStatus:
    versions_dir: Path
    bin_dir: Path
    current: str | None
    previous: str | None
    bin_link: str | None
    installed: tuple[InstalledVersionInfo, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "versions_dir": str(self.versions_dir),
            "bin_dir": str(self.bin_dir),
            "current": self.current,
            "previous": self.previous,
            "bin_link": self.bin_link,
            "installed": [
                {
                    "version": item.version,
                    "complete": item.complete,
                    "executable": item.executable,
                    "current": item.current,
                    "previous": item.previous,
                }
                for item in self.installed
            ],
        }


@dataclass(frozen=True)
class SwitchResult:
    version: str
    previous: str | None
    changed: bool
    pruned: tuple[str, ...]


@dataclass(frozen=True)
class RestoreResult:
    version: str
    current: str | None
    already_installed: bool


def default_build_requirements() -> Path:
    return Path(__file__).resolve().with_name("build-requirements.txt")


def default_repo_slug(source_root: Path | None = None) -> str:
    if source_root is not None:
        pyproject_path = source_root / "pyproject.toml"
        if pyproject_path.is_file():
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            urls = data.get("project", {}).get("urls", {})
            if isinstance(urls, Mapping):
                repo_url = urls.get("Repository") or urls.get("Homepage")
                if isinstance(repo_url, str):
                    return parse_repository_slug(repo_url)
    try:
        meta = importlib.metadata.metadata(TOOL_NAME)
    except importlib.metadata.PackageNotFoundError as exc:
        raise UsageError("could not determine repository; pass --repo owner/repo") from exc
    for raw in meta.get_all("Project-URL") or ():
        label, sep, value = raw.partition(",")
        if sep and label.strip().lower() in {"repository", "homepage"}:
            return parse_repository_slug(value.strip())
    raise UsageError("could not determine repository; pass --repo owner/repo")


def isolated_env(paths: InstallPaths) -> dict[str, str]:
    # Never inherit caller environment settings (PATH, HOME, proxy, pip/git config).
    return {
        "HOME": str(paths.home_dir),
        "XDG_CONFIG_HOME": str(paths.home_dir / ".config"),
        "XDG_CACHE_HOME": str(paths.cache_dir),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PIP_CONFIG_FILE": "/dev/null",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_CACHE_DIR": "1",
        "PATH": SAFE_PATH,
        "LANG": "en_US.UTF-8",
    }


def _read_link_target(link: Path) -> str | None:
    try:
        return os.readlink(link)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InstallError(f"{link} is not a symlink: {exc}") from exc


def _read_version_link(link: Path) -> str | None:
    target = _read_link_target(link)
    if target is None:
        return None
    if not is_version_dir_name(target):
        raise InstallError(
            f"{link} has non-canonical target {target!r}; "
            f"expected a relative version name like 0.6.1 or main-<12-char sha>"
        )
    return target


def atomic_relink(link: Path, target: str) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if (link.exists() or link.is_symlink()) and not link.is_symlink():
        raise InstallError(f"refusing to replace non-symlink {link}")
    if link.is_symlink() and os.readlink(link) == target:
        return
    tmp = link.parent / f".{link.name}.new.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        os.symlink(target, tmp)
        os.replace(tmp, link)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _require_link_slot(link: Path) -> None:
    try:
        link.lstat()
    except FileNotFoundError:
        return
    if not link.is_symlink():
        raise InstallError(f"refusing to replace non-symlink {link}")


def _require_regular_or_missing(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise InstallError(f"refusing to write non-regular file {path}")


@contextlib.contextmanager
def acquire_install_lock(lock_dir: Path) -> Iterator[None]:
    # Pure atomic mkdir lock compatible with external mkdir-only writers; never steal unknown locks.
    lock_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(lock_dir)
    except FileExistsError:
        raise InstallError(
            f"another install of {TOOL_NAME} is running (or one died: remove {lock_dir})"
        ) from None
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(lock_dir)


def _cleanup_stale_work_dirs(versions_dir: Path) -> None:
    if not versions_dir.is_dir():
        return
    for entry in versions_dir.iterdir():
        if entry.name.startswith(".work.") and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def _remove_path(path: Path, *, ignore_errors: bool = False) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path, ignore_errors=ignore_errors)


def resolve_python(explicit: Path | None, versions_dir: Path) -> Path:
    if explicit is not None:
        candidate = explicit
    else:
        base_exe = getattr(sys, "_base_executable", None)
        candidate = (
            Path(base_exe) if isinstance(base_exe, str) and base_exe else Path(sys.executable)
        )
        if not candidate.exists():
            candidate = Path(sys.executable)
    if not candidate.exists() or not os.access(candidate, os.X_OK):
        raise InstallError(f"Python interpreter is not executable: {candidate}")

    resolved_versions_dir = versions_dir.resolve(strict=False)
    resolved_candidate = candidate.resolve(strict=False)
    if resolved_candidate.is_relative_to(resolved_versions_dir):
        raise InstallError(
            f"refusing to create a new venv from Python inside {versions_dir}: {candidate}; pass --python"
        )

    probe = subprocess.run(
        [
            str(candidate),
            "-I",
            "-c",
            "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')",
        ],
        env={"PATH": SAFE_PATH, "LANG": "en_US.UTF-8"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if probe.returncode != 0:
        raise InstallError(
            f"could not inspect Python interpreter {candidate}: {probe.stderr.strip()}"
        )
    parts = probe.stdout.strip().split(".")
    if len(parts) != PYTHON_VERSION_PARTS or not all(p.isdigit() for p in parts):
        raise InstallError(f"unexpected Python version output from {candidate}: {probe.stdout!r}")
    version_tuple = (int(parts[0]), int(parts[1]))
    if version_tuple < MIN_PYTHON:
        raise InstallError(
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required, got {version_tuple[0]}.{version_tuple[1]} ({candidate})"
        )
    return candidate


def _run_checked(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None = None,
    timeout: float = 300.0,
    label: str,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(argv),
            cwd=cwd,
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InstallError(f"{label} timed out") from exc
    except OSError as exc:
        raise InstallError(f"{label} failed to start: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise InstallError(f"{label} failed (exit {result.returncode}): {detail}")
    return result


def _install_wheel_zero_deps(
    source_root: Path,
    wheel_path: Path,
    target_dir: Path,
    runtime: _BuildRuntime,
) -> None:
    pyproject_path = source_root / "pyproject.toml"
    if not pyproject_path.is_file():
        raise InstallError(f"{source_root} has no pyproject.toml")
    try:
        pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InstallError(f"invalid pyproject.toml: {exc}") from exc
    ensure_zero_runtime_dependencies(pyproject_data, wheel_path.name)

    _run_checked(
        [str(runtime.python), "-I", "-m", "venv", str(target_dir)],
        env=runtime.env,
        label=f"creating venv at {target_dir}",
    )
    venv_python = target_dir / "bin" / "python"
    _run_checked(
        [
            str(venv_python),
            "-I",
            "-m",
            "pip",
            "--isolated",
            "install",
            "--quiet",
            "--no-cache-dir",
            "--disable-pip-version-check",
            "--no-deps",
            "--no-index",
            str(wheel_path),
        ],
        env=runtime.env,
        label=f"installing wheel {wheel_path.name}",
    )


def _verify_installed_identity(
    version_dir: Path, expected_version: str, *, env: Mapping[str, str]
) -> None:
    cmd = version_dir / "bin" / COMMAND_NAME
    if not cmd.is_file() or not os.access(cmd, os.X_OK):
        raise InstallError(f"{TOOL_NAME} {expected_version} installed no {COMMAND_NAME} command")
    result = _run_checked(
        [str(cmd), "--version"],
        env=env,
        cwd=version_dir,
        timeout=30.0,
        label=f"verifying installed {COMMAND_NAME} --version",
    )
    reported = result.stdout.strip()
    expected = f"{COMMAND_NAME} {expected_version}"
    if reported != expected:
        raise InstallError(f"installed {COMMAND_NAME} reported '{reported}', expected '{expected}'")


def _is_complete_install(paths: InstallPaths, version: str) -> bool:
    version_dir = paths.version_dir(version)
    cmd = paths.command_path(version)
    return (
        not version_dir.is_symlink()
        and version_dir.is_dir()
        and paths.complete_marker(version).is_file()
        and cmd.is_file()
        and os.access(cmd, os.X_OK)
    )


def _prepare_release_artifacts(version: str, runtime: _BuildRuntime) -> tuple[Path, Path]:
    sources = runtime.sources
    work_dir = runtime.work_dir
    tag = f"v{version}"
    wheel_name = f"{TOOL_NAME}-{version}-py3-none-any.whl"
    sdist_name = f"{TOOL_NAME}-{version}.tar.gz"
    api_url = f"{sources.github_api_url.rstrip('/')}/repos/{sources.repo}/releases/tags/{tag}"
    release_json_path = work_dir / f"release-{tag}.json"
    fetch_url(api_url, release_json_path)
    api_digests = parse_release_digests(release_json_path.read_bytes())

    sums_digests: dict[str, str] | None = None
    if "SHA256SUMS" in api_digests:
        sums_path = work_dir / "SHA256SUMS"
        sums_url = (
            f"{sources.github_url.rstrip('/')}/{sources.repo}/releases/download/{tag}/SHA256SUMS"
        )
        fetch_url(sums_url, sums_path)
        verify_sha256(sums_path, api_digests["SHA256SUMS"])
        sums_digests = parse_sha256sums(sums_path.read_text(encoding="utf-8"))

    verified = resolve_release_digests(api_digests, sums_digests, (wheel_name, sdist_name))
    dl_base = f"{sources.github_url.rstrip('/')}/{sources.repo}/releases/download/{tag}"
    wheel_path = work_dir / wheel_name
    sdist_path = work_dir / sdist_name
    for asset, dest in ((wheel_name, wheel_path), (sdist_name, sdist_path)):
        fetch_url(f"{dl_base}/{asset}", dest)
        verify_sha256(dest, verified[asset])

    meta_root = safe_extract_sdist_metadata(sdist_path, version, work_dir)
    return meta_root, wheel_path


def _prepare_main_artifacts(commit: str, runtime: _BuildRuntime) -> tuple[Path, Path, str]:
    sources = runtime.sources
    work_dir = runtime.work_dir
    build_reqs = sources.build_requirements or default_build_requirements()
    if not build_reqs.is_file():
        raise InstallError(f"build requirements file not found: {build_reqs}")

    src_dir = unpack_git_archive(
        runtime.paths.source_cache,
        commit,
        work_dir,
        GitRunner(env=runtime.env, git_binary=sources.git_binary),
    )
    pyproject = tomllib.loads((src_dir / "pyproject.toml").read_text(encoding="utf-8"))
    ensure_zero_runtime_dependencies(pyproject, f"commit {commit}")
    pkg_version = pyproject["project"].get("version")
    if not isinstance(pkg_version, str) or not pkg_version:
        raise InstallError(f"commit {commit} has no [project].version")

    build_venv = work_dir / "build"
    _run_checked(
        [str(runtime.python), "-I", "-m", "venv", str(build_venv)],
        env=runtime.env,
        label="creating isolated build venv",
    )
    build_python = build_venv / "bin" / "python"
    pip_build_deps = [
        str(build_python),
        "-I",
        "-m",
        "pip",
        "--isolated",
        "install",
        "--quiet",
        "--no-cache-dir",
        "--disable-pip-version-check",
        "--require-hashes",
        "--only-binary=:all:",
        "--no-deps",
    ]
    if sources.build_find_links is not None:
        pip_build_deps.extend(["--no-index", "--find-links", str(sources.build_find_links)])
    pip_build_deps.extend(["-r", str(build_reqs)])
    _run_checked(pip_build_deps, env=runtime.env, label="installing hash-pinned build requirements")

    dist_dir = work_dir / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    _run_checked(
        [
            str(build_python),
            "-I",
            "-m",
            "pip",
            "--isolated",
            "wheel",
            "--quiet",
            "--no-cache-dir",
            "--disable-pip-version-check",
            "--no-deps",
            "--no-build-isolation",
            "--no-index",
            "-w",
            str(dist_dir),
            str(src_dir),
        ],
        env=runtime.env,
        label=f"building wheel for {TOOL_NAME} {commit}",
    )
    wheels = sorted(dist_dir.glob(f"{TOOL_NAME}-*.whl"))
    if len(wheels) != 1:
        raise InstallError(
            f"building {TOOL_NAME} {commit} produced {len(wheels)} wheels, expected 1"
        )
    return src_dir, wheels[0], f"{pkg_version}+{commit[:12]}"


def _protection_reasons(
    paths: InstallPaths, version: str, options: SwitchOptions
) -> tuple[str, ...]:
    reasons: list[str] = []
    if _read_version_link(paths.current_link) == version:
        reasons.append("current")
    if _read_version_link(paths.previous_link) == version:
        reasons.append("previous")
    if version in options.pins:
        reasons.append("pinned with --keep")
    if paths.deploy_log.is_file():
        now = options.now or datetime.now(UTC)
        try:
            log_text = paths.deploy_log.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise InstallError(f"cannot read {paths.deploy_log}: {exc}") from exc
        if version in parse_recently_live(log_text, now, live_hours=options.live_hours):
            reasons.append(f"active within {options.live_hours}h in deploy.log")
    return tuple(reasons)


def _materialize_locked(
    paths: InstallPaths,
    target: InstallTarget,
    sources: InstallSources,
    options: SwitchOptions,
) -> tuple[str, bool]:
    paths.versions_dir.mkdir(parents=True, exist_ok=True)
    paths.bin_dir.mkdir(parents=True, exist_ok=True)
    paths.home_dir.mkdir(parents=True, exist_ok=True)
    paths.cache_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_work_dirs(paths.versions_dir)

    env = isolated_env(paths)
    commit: str | None = None
    if target.main_ref is not None:
        commit = resolve_main_commit(
            paths.source_cache,
            sources.effective_git_url,
            target.main_ref,
            GitRunner(env=env, git_binary=sources.git_binary),
        )
        version_name = main_dir_name(commit)
    elif target.release_version is not None:
        version_name = target.release_version
    else:
        raise UsageError("specify either an exact release version or --main")

    if _is_complete_install(paths, version_name):
        return version_name, True

    target_dir = paths.version_dir(version_name)
    if target_dir.exists() or target_dir.is_symlink():
        reasons = _protection_reasons(paths, version_name, options)
        if reasons:
            detail = ", ".join(reasons)
            raise InstallError(
                f"refusing to replace existing {version_name} at {target_dir} without "
                f"{paths.complete_marker_name} because it is still protected ({detail}); "
                f"switch away, unpin, or remove {target_dir} once unused"
            )

    python = resolve_python(sources.python, paths.versions_dir)
    work_dir = Path(tempfile.mkdtemp(prefix=".work.", dir=paths.versions_dir))
    runtime = _BuildRuntime(paths=paths, sources=sources, python=python, env=env, work_dir=work_dir)
    replacing_target = False
    try:
        # Prepare and verify all source/wheel artifacts before removing an abandoned partial dir.
        if commit is not None:
            meta_root, wheel_path, expected_identity = _prepare_main_artifacts(commit, runtime)
        else:
            meta_root, wheel_path = _prepare_release_artifacts(version_name, runtime)
            expected_identity = version_name
        replacing_target = True
        _remove_path(target_dir)
        _install_wheel_zero_deps(meta_root, wheel_path, target_dir, runtime)
        _verify_installed_identity(target_dir, expected_identity, env=runtime.env)
        paths.complete_marker(version_name).touch()
        return version_name, False
    except BaseException:
        if replacing_target:
            _remove_path(target_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _interrupt_signals() -> tuple[int, ...]:
    sigs = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        sigs.append(signal.SIGHUP)
    return tuple(sigs)


@contextlib.contextmanager
def _defer_switch_interrupts() -> Iterator[list[int]]:
    deferred: list[int] = []
    previous: dict[int, object] = {}

    def _record(signum: int, _frame: FrameType | None) -> None:
        deferred.append(signum)

    try:
        for signum in _interrupt_signals():
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, _record)
    except ValueError:
        previous.clear()

    try:
        yield deferred
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)  # type: ignore[arg-type]


def _prune_locked(paths: InstallPaths, options: SwitchOptions, now: datetime) -> tuple[str, ...]:
    current = _read_version_link(paths.current_link)
    previous = _read_version_link(paths.previous_link)
    log_text = paths.deploy_log.read_text(encoding="utf-8") if paths.deploy_log.is_file() else ""
    recently_live = parse_recently_live(log_text, now, live_hours=options.live_hours)
    pinned = frozenset(validate_pin(pin) for pin in options.pins)

    entries = [
        VersionEntry(
            name=child.name,
            mtime_ns=child.stat().st_mtime_ns,
            complete=(child / paths.complete_marker_name).is_file(),
        )
        for child in paths.versions_dir.iterdir()
        if not child.name.startswith(".")
        and not child.is_symlink()
        and child.is_dir()
        and is_version_dir_name(child.name)
    ]
    policy = PrunePolicy(
        current=current,
        previous=previous,
        recently_live=recently_live,
        pinned=pinned,
        keep=options.keep,
    )
    to_prune = select_prune_targets(entries, policy)
    for name in to_prune:
        # Invalidate completion marker first so an interrupted delete never leaves a broken version activatable.
        paths.complete_marker(name).unlink(missing_ok=True)
        shutil.rmtree(paths.version_dir(name))
    return to_prune


def _switch_locked(paths: InstallPaths, version: str, options: SwitchOptions) -> SwitchResult:
    _require_link_slot(paths.bin_link)
    _require_link_slot(paths.current_link)
    _require_link_slot(paths.previous_link)
    was = _read_version_link(paths.current_link)
    _read_version_link(paths.previous_link)
    if was == version:
        atomic_relink(paths.bin_link, str(paths.versions_dir / "current" / "bin" / COMMAND_NAME))
        return SwitchResult(version=version, previous=was, changed=False, pruned=())
    _require_regular_or_missing(paths.deploy_log)
    atomic_relink(paths.bin_link, str(paths.versions_dir / "current" / "bin" / COMMAND_NAME))
    now = options.now or datetime.now(UTC)
    actor = options.actor or os.environ.get("SUDO_USER") or getpass.getuser()
    try:
        with _defer_switch_interrupts() as deferred:
            atomic_relink(paths.current_link, version)
            if was:
                atomic_relink(paths.previous_link, was)
            with paths.deploy_log.open("a", encoding="utf-8") as log:
                log.write(format_deploy_log_entry(now, actor, was, version))
                log.flush()
        if deferred:
            raise InterruptedAfterSwitch(version)
        pruned = _prune_locked(paths, options, now)
    except InterruptedAfterSwitch:
        raise
    except KeyboardInterrupt as exc:
        if _read_link_target(paths.current_link) == version:
            raise InterruptedAfterSwitch(version) from exc
        raise
    except (InstallError, OSError, UnicodeError) as exc:
        if _read_link_target(paths.current_link) == version:
            raise InstallError(
                f"current was switched to {version}, then post-switch bookkeeping failed: {exc}"
            ) from exc
        if isinstance(exc, InstallError):
            raise
        raise InstallError(f"failed switching current to {version}: {exc}") from exc
    return SwitchResult(version=version, previous=was, changed=True, pruned=pruned)


def install_version(
    paths: InstallPaths,
    target: InstallTarget,
    sources: InstallSources,
    options: SwitchOptions | None = None,
) -> SwitchResult:
    validated_target = target.validated()
    opts = options or SwitchOptions()
    for pin in opts.pins:
        validate_pin(pin)
    paths.versions_dir.mkdir(parents=True, exist_ok=True)
    with acquire_install_lock(paths.lock_dir):
        _read_version_link(paths.current_link)
        _read_version_link(paths.previous_link)
        version_name, _ = _materialize_locked(paths, validated_target, sources, opts)
        return _switch_locked(paths, version_name, opts)


def restore_version(
    paths: InstallPaths,
    target: InstallTarget,
    sources: InstallSources,
    options: SwitchOptions | None = None,
) -> RestoreResult:
    validated_target = target.validated()
    opts = options or SwitchOptions()
    for pin in opts.pins:
        validate_pin(pin)
    paths.versions_dir.mkdir(parents=True, exist_ok=True)
    with acquire_install_lock(paths.lock_dir):
        version_name, already_installed = _materialize_locked(
            paths, validated_target, sources, opts
        )
        current = _read_link_target(paths.current_link)
        return RestoreResult(
            version=version_name,
            current=current,
            already_installed=already_installed,
        )


def activate_version(
    paths: InstallPaths,
    version: str,
    options: SwitchOptions | None = None,
) -> SwitchResult:
    validated = validate_installed_version(version)
    opts = options or SwitchOptions()
    for pin in opts.pins:
        validate_pin(pin)
    if not paths.versions_dir.is_dir():
        raise InstallError(f"{TOOL_NAME} is not installed under {paths.versions_dir}")
    with acquire_install_lock(paths.lock_dir):
        _cleanup_stale_work_dirs(paths.versions_dir)
        if not _is_complete_install(paths, validated):
            raise InstallError(f"{TOOL_NAME} {validated} is not installed")
        return _switch_locked(paths, validated, opts)


def rollback_version(
    paths: InstallPaths,
    options: SwitchOptions | None = None,
) -> SwitchResult:
    opts = options or SwitchOptions()
    for pin in opts.pins:
        validate_pin(pin)
    if not paths.versions_dir.is_dir():
        raise InstallError(f"{TOOL_NAME} is not installed under {paths.versions_dir}")
    with acquire_install_lock(paths.lock_dir):
        _cleanup_stale_work_dirs(paths.versions_dir)
        _read_version_link(paths.current_link)
        previous = _read_version_link(paths.previous_link)
        if not previous:
            raise InstallError(f"no earlier install of {TOOL_NAME} recorded")
        if not _is_complete_install(paths, previous):
            raise InstallError(f"{TOOL_NAME} {previous} is no longer installed")
        return _switch_locked(paths, previous, opts)


def get_status(paths: InstallPaths) -> InstallStatus:
    if not paths.versions_dir.is_dir():
        return InstallStatus(
            versions_dir=paths.versions_dir,
            bin_dir=paths.bin_dir,
            current=None,
            previous=None,
            bin_link=_read_link_target(paths.bin_link) if paths.bin_link.is_symlink() else None,
            installed=(),
        )
    current = _read_link_target(paths.current_link)
    previous = _read_link_target(paths.previous_link)
    bin_link = _read_link_target(paths.bin_link) if paths.bin_link.is_symlink() else None
    items: list[InstalledVersionInfo] = []
    for child in sorted(paths.versions_dir.iterdir(), key=lambda entry: entry.name):
        if (
            child.name.startswith(".")
            or child.is_symlink()
            or not child.is_dir()
            or not is_version_dir_name(child.name)
        ):
            continue
        cmd = child / "bin" / COMMAND_NAME
        items.append(
            InstalledVersionInfo(
                version=child.name,
                complete=(child / paths.complete_marker_name).is_file(),
                executable=cmd.is_file() and os.access(cmd, os.X_OK),
                current=child.name == current,
                previous=child.name == previous,
            )
        )
    return InstallStatus(
        versions_dir=paths.versions_dir,
        bin_dir=paths.bin_dir,
        current=current,
        previous=previous,
        bin_link=bin_link,
        installed=tuple(items),
    )
