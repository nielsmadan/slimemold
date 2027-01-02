import ast
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

TOOL_NAME = "slimemold"
COMMAND_NAME = "slimemold"
ENTRY_POINT_GROUP = "console_scripts"
ENTRY_POINT_VALUE = "slimemold.cli:main"
COMPLETE_MARKER = ".slimemold-install-complete"
DEPLOY_LOG = "deploy.log"
LOCK_NAME = ".lock"
SOURCE_CACHE_NAME = ".src.git"
DEFAULT_KEEP = 3
DEFAULT_LIVE_HOURS = 48
DEFAULT_GITHUB_URL = "https://github.com"
DEFAULT_GITHUB_API_URL = "https://api.github.com"
MIN_PYTHON = (3, 13)
DEPLOY_LOG_FIELDS = 6
SHA256SUMS_FIELDS = 2

RELEASE_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
INSTALLED_RELEASE_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z]+(\.[0-9A-Za-z]+)*)?$")
MAIN_DIR_RE = re.compile(r"^main-[0-9a-f]{12}$")
GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
PIN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
MARKER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DIST_NORMALIZE_RE = re.compile(r"[-_.]+")


class InstallError(Exception):
    pass


class UsageError(InstallError):
    pass


class InterruptedAfterSwitch(KeyboardInterrupt):
    def __init__(self, active_version: str) -> None:
        super().__init__(active_version)
        self.active_version = active_version


def validate_release_version(version: str) -> str:
    if RELEASE_VERSION_RE.fullmatch(version) is None:
        raise UsageError(
            f"'{version}' is not an exact release version like X.Y.Z; pass --main for a commit on main"
        )
    return version


def is_release_version(version: str) -> bool:
    return RELEASE_VERSION_RE.fullmatch(version) is not None


def is_version_dir_name(name: str) -> bool:
    return (
        INSTALLED_RELEASE_RE.fullmatch(name) is not None or MAIN_DIR_RE.fullmatch(name) is not None
    )


def hook_runtime(runtime: Path) -> Path:
    if not is_version_dir_name(runtime.name):
        return runtime
    versions = runtime.parent
    # A site can choose its own completion marker. Every switch also writes deploy.log.
    if not ((runtime / COMPLETE_MARKER).is_file() or (versions / DEPLOY_LOG).is_file()):
        return runtime
    current = versions / "current"
    try:
        target = str(current.readlink())
    except OSError:
        return runtime
    if not is_version_dir_name(target) or (versions / target).is_symlink():
        return runtime
    return current if (current / "bin" / COMMAND_NAME).is_file() else runtime


def validate_installed_version(version: str) -> str:
    if not is_version_dir_name(version):
        raise UsageError(
            f"'{version}' is not an installed version name like X.Y.Z or main-<12-char sha>"
        )
    return version


def validate_git_ref(ref: str) -> str:
    if (
        not ref
        or ref.startswith(("-", "/"))
        or ref.endswith("/")
        or ".." in ref
        or "//" in ref
        or GIT_REF_RE.fullmatch(ref) is None
    ):
        raise UsageError(f"invalid ref '{ref}'")
    return ref


def validate_commit_sha(commit: str) -> str:
    if COMMIT_SHA_RE.fullmatch(commit) is None:
        raise InstallError(f"invalid commit id '{commit}'")
    return commit


def validate_pin(pin: str) -> str:
    if not pin or pin.startswith("-") or pin in {".", ".."} or PIN_RE.fullmatch(pin) is None:
        raise UsageError(f"invalid --keep version '{pin}'")
    return pin


def validate_marker_name(name: str) -> str:
    if not name or name in {".", ".."} or MARKER_RE.fullmatch(name) is None:
        raise UsageError(f"invalid --complete-marker '{name}'")
    return name


def validate_repo_slug(slug: str) -> str:
    if ".." in slug or REPO_SLUG_RE.fullmatch(slug) is None:
        raise UsageError(f"invalid repository '{slug}'; expected owner/repo")
    return slug


def main_dir_name(commit: str) -> str:
    validated = validate_commit_sha(commit)
    return f"main-{validated[:12]}"


def parse_repository_slug(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise InstallError(f"repository URL must be https: '{url}'")
    path = parsed.path.strip("/").removesuffix(".git")
    return validate_repo_slug(path)


@dataclass(frozen=True)
class CallerOperands:
    target: str | None
    pins: tuple[str, ...]


def _split_caller_tokens(raw_args: Sequence[str]) -> tuple[list[str], tuple[str, ...]]:
    pins: list[str] = []
    positionals: list[str] = []
    for arg in raw_args:
        if arg.startswith("--keep="):
            pins.append(validate_pin(arg.removeprefix("--keep=")))
        elif arg.startswith("-"):
            raise UsageError(f"unexpected option '{arg}' in caller arguments")
        elif not arg:
            raise UsageError("empty argument is not allowed")
        else:
            positionals.append(arg)
    return positionals, tuple(pins)


def parse_caller_operands(
    action: str, raw_args: Sequence[str], *, force_main: bool = False
) -> CallerOperands:
    positionals, pins = _split_caller_tokens(raw_args)
    if action in {"rollback", "status"}:
        if positionals:
            raise UsageError(f"{action} takes no positional arguments (got '{positionals[0]}')")
        if action == "status" and pins:
            raise UsageError(
                "status does not accept --keep; use install, restore, activate, or rollback"
            )
        return CallerOperands(target=None, pins=pins)

    if len(positionals) > 1:
        raise UsageError(f"{action} takes at most one version or commit (got {len(positionals)})")

    target = positionals[0] if positionals else None
    if action == "activate":
        if target is None:
            raise UsageError("activate requires an installed version name")
        return CallerOperands(target=validate_installed_version(target), pins=pins)

    if action == "restore" and target is None and not force_main:
        raise UsageError("restore requires a release version or commit (or pass --main)")

    if target is not None and (force_main or not is_release_version(target)):
        validate_git_ref(target)
    return CallerOperands(target=target, pins=pins)


@dataclass(frozen=True)
class InstallPaths:
    versions_dir: Path
    bin_dir: Path
    complete_marker_name: str = COMPLETE_MARKER

    def __post_init__(self) -> None:
        validate_marker_name(self.complete_marker_name)

    @classmethod
    def from_prefix(
        cls, prefix: Path, *, complete_marker_name: str = COMPLETE_MARKER
    ) -> "InstallPaths":
        return cls(
            versions_dir=prefix / "tools" / TOOL_NAME,
            bin_dir=prefix / "bin",
            complete_marker_name=complete_marker_name,
        )

    @property
    def tool_dir(self) -> Path:
        return self.versions_dir

    @property
    def current_link(self) -> Path:
        return self.versions_dir / "current"

    @property
    def previous_link(self) -> Path:
        return self.versions_dir / "previous"

    @property
    def bin_link(self) -> Path:
        return self.bin_dir / COMMAND_NAME

    @property
    def deploy_log(self) -> Path:
        return self.versions_dir / DEPLOY_LOG

    @property
    def lock_dir(self) -> Path:
        return self.versions_dir / LOCK_NAME

    @property
    def source_cache(self) -> Path:
        return self.versions_dir / SOURCE_CACHE_NAME

    @property
    def home_dir(self) -> Path:
        return self.versions_dir / ".home"

    @property
    def cache_dir(self) -> Path:
        return self.versions_dir / ".cache"

    def version_dir(self, version: str) -> Path:
        return self.versions_dir / version

    def complete_marker(self, version: str) -> Path:
        return self.version_dir(version) / self.complete_marker_name

    def command_path(self, version: str) -> Path:
        return self.version_dir(version) / "bin" / COMMAND_NAME


@dataclass(frozen=True)
class InstallSources:
    repo: str
    github_url: str = DEFAULT_GITHUB_URL
    github_api_url: str = DEFAULT_GITHUB_API_URL
    git_url: str | None = None
    build_requirements: Path | None = None
    build_find_links: Path | None = None
    python: Path | None = None
    git_binary: Path | None = None

    @property
    def effective_git_url(self) -> str:
        if self.git_url is not None:
            return self.git_url
        return f"{self.github_url.rstrip('/')}/{self.repo}.git"


@dataclass(frozen=True)
class VersionEntry:
    name: str
    mtime_ns: int
    complete: bool


@dataclass(frozen=True)
class PrunePolicy:
    current: str | None
    previous: str | None
    recently_live: AbstractSet[str]
    pinned: AbstractSet[str]
    keep: int = DEFAULT_KEEP


def format_deploy_log_entry(
    now: datetime, actor: str, old_version: str | None, new_version: str
) -> str:
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    safe_actor = re.sub(r"\s+", "_", actor.strip()) or "unknown"
    return f"{stamp} {safe_actor} {TOOL_NAME} {old_version or 'none'} -> {new_version}\n"


def parse_recently_live(
    log_text: str, now: datetime, live_hours: int = DEFAULT_LIVE_HOURS
) -> frozenset[str]:
    cutoff = now.astimezone(UTC) - timedelta(hours=live_hours)
    live: set[str] = set()
    for line in log_text.splitlines():
        parts = line.split()
        if len(parts) < DEPLOY_LOG_FIELDS or parts[4] != "->":
            continue
        try:
            ts = datetime.strptime(parts[0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            continue
        if ts < cutoff:
            continue
        for candidate in (parts[3], parts[5]):
            if candidate != "none" and is_version_dir_name(candidate):
                live.add(candidate)
    return frozenset(live)


def select_prune_targets(
    entries: Sequence[VersionEntry],
    policy: PrunePolicy,
) -> tuple[str, ...]:
    protected = {name for name in (policy.current, policy.previous) if name}
    kept = len(protected)
    ordered = sorted(entries, key=lambda entry: (-entry.mtime_ns, entry.name))
    prune: list[str] = []
    for entry in ordered:
        if entry.name in protected or not is_version_dir_name(entry.name):
            continue
        if entry.name in policy.recently_live or entry.name in policy.pinned:
            continue
        if kept < policy.keep and entry.complete:
            kept += 1
        else:
            prune.append(entry.name)
    return tuple(prune)


def parse_release_digests(raw_json: bytes) -> dict[str, str]:
    try:
        payload = json.loads(raw_json.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"release metadata is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("assets"), list):
        raise InstallError("release metadata lists no assets")
    digests: dict[str, str] = {}
    for asset in payload["assets"]:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        digest = asset.get("digest")
        if not isinstance(name, str) or not isinstance(digest, str):
            continue
        if digest.startswith("sha256:"):
            value = digest.removeprefix("sha256:").lower()
            if SHA256_RE.fullmatch(value):
                digests[name] = value
    return digests


def parse_sha256sums(text: str) -> dict[str, str]:
    digests: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != SHA256SUMS_FIELDS:
            raise InstallError(f"unreadable SHA256SUMS line: {line!r}")
        digest = parts[0].lower()
        name = parts[1].strip().removeprefix("*").removeprefix("./")
        if SHA256_RE.fullmatch(digest) is None or not name:
            raise InstallError(f"unreadable SHA256SUMS line: {line!r}")
        if name in digests and digests[name] != digest:
            raise InstallError(f"SHA256SUMS lists conflicting hashes for {name}")
        digests[name] = digest
    return digests


def resolve_release_digests(
    api_digests: Mapping[str, str],
    sums_digests: Mapping[str, str] | None,
    required_assets: Sequence[str],
) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for asset in required_assets:
        digest = api_digests.get(asset)
        if digest is None:
            raise InstallError(f"the release lists no sha256 for {asset}")
        if sums_digests is not None:
            listed = sums_digests.get(asset)
            if listed != digest:
                raise InstallError(
                    f"SHA256SUMS lists '{listed or ''}' for {asset}, the release lists '{digest}'"
                )
        resolved[asset] = digest
    return resolved


def ensure_zero_runtime_dependencies(pyproject_data: Mapping[str, Any], label: str) -> None:
    project = pyproject_data.get("project")
    if not isinstance(project, Mapping):
        raise InstallError(f"{label}: pyproject.toml has no [project] table")
    if project.get("name") != TOOL_NAME:
        raise InstallError(
            f"{label}: project name is {project.get('name')!r}, expected {TOOL_NAME!r}"
        )
    dependencies = project.get("dependencies")
    if dependencies:
        raise InstallError(
            f"{label}: declares runtime dependencies, which this zero-dependency installer refuses"
        )


def parse_pyproject_toml(raw: bytes, label: str) -> dict[str, Any]:
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InstallError(f"{label}: invalid pyproject.toml: {exc}") from exc


def normalize_dist_name(name: str) -> str:
    return DIST_NORMALIZE_RE.sub("-", name).lower()


def parse_archived_revision(source: str, label: str) -> str:
    try:
        tree = ast.parse(source, filename=label)
    except SyntaxError as exc:
        raise InstallError(f"{label}: invalid Python syntax: {exc}") from exc

    store_count = sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "ARCHIVED" and isinstance(node.ctx, ast.Store)
    )
    values: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name) and t.id == "ARCHIVED"]
            if not targets:
                continue
            if not isinstance(node.value, ast.Constant) or not isinstance(node.value.value, str):
                raise InstallError(f"{label}: ARCHIVED must be a string literal")
            values.extend(node.value.value for _ in targets)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "ARCHIVED"
        ):
            if (
                node.value is None
                or not isinstance(node.value, ast.Constant)
                or not isinstance(node.value.value, str)
            ):
                raise InstallError(f"{label}: ARCHIVED must be a string literal")
            values.append(node.value.value)
    if store_count != 1 or len(values) != 1:
        raise InstallError(
            f"{label}: expected a single top-level ARCHIVED string assignment, found {store_count}"
        )
    return values[0]
