import json
import os
import re
import stat
from collections.abc import Callable, Iterable
from fnmatch import fnmatchcase
from pathlib import Path

from slimemold.runtime.files import read_file

INVENTORY = ".source.jsonl"
MAX_INVENTORY = 64 * 1024 * 1024
CACHE_TAG = "CACHEDIR.TAG"
CACHE_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
MAX_TAG = 64 * 1024
CARGO_FILES = (".rustc_info.json", ".rustc_info.json.*", CACHE_TAG, ".cargo-lock")
CARGO_DIRECTORIES = ("debug", "release", "tmp", "doc", "package", "flycheck*", "llvm-cov-target")
SWIFT_FILES = (
    "*.yaml",
    "*.db",
    "manifest.pif",
    "workspace-state.json",
    ".buildSystem_*",
    ".lock",
    CACHE_TAG,
)
SWIFT_DIRECTORIES = (
    "artifacts",
    "checkouts",
    "index-build",
    "out",
    "plugins",
    "registry",
    "repositories",
    "debug",
    "release",
    "*-apple-macosx*",
    "*-unknown-linux-*",
)
COMPILED_PYTHON = re.compile(r".+\.pyc(?:\.[0-9]+)?")
NODE_MARKERS = (
    ".package-lock.json",
    ".modules.yaml",
    ".yarn-integrity",
    ".yarn-state.yml",
    ".bun",
)
NODE = "node_modules"
SWIFT_STATE = "workspace-state.json"
PYTEST_ROOT = "pytest-of-*"
PYTEST_GARBAGE = "garbage-*"
PYTEST_RUN = re.compile(r"pytest-[0-9]+")


def cache_tagged(path: Path) -> bool:
    raw = read_file(path / CACHE_TAG, MAX_TAG)
    return raw is not None and raw.startswith(CACHE_SIGNATURE)


def _only(
    path: Path, files: Iterable[str], directories: Iterable[str], links: Iterable[str] = ()
) -> bool:
    allowed = {stat.S_IFREG: files, stat.S_IFDIR: directories, stat.S_IFLNK: links}
    with os.scandir(path) as entries:
        return all(
            any(
                fnmatchcase(entry.name, pattern)
                for pattern in allowed.get(
                    stat.S_IFMT(entry.stat(follow_symlinks=False).st_mode), ()
                )
            )
            for entry in entries
        )


def cargo_target(path: Path) -> bool:
    return cache_tagged(path) and _only(path, CARGO_FILES, CARGO_DIRECTORIES)


def swift_build(path: Path) -> bool:
    if not (os.path.lexists(path / SWIFT_STATE) or cache_tagged(path)):
        return False
    return _only(path, SWIFT_FILES, SWIFT_DIRECTORIES, links=("debug", "release"))


def virtual_environment(path: Path) -> bool:
    return read_file(path / "pyvenv.cfg", MAX_TAG) is not None


def compiled_python(path: Path) -> bool:
    with os.scandir(path) as entries:
        return all(
            entry.is_file(follow_symlinks=False) and COMPILED_PYTHON.fullmatch(entry.name)
            for entry in entries
        )


def node_modules(path: Path, root: Path) -> bool:
    # A workspace's packages have folders of their own; only the topmost one carries the marker.
    parents = [parent for parent in path.parents if parent.is_relative_to(root)]
    folders = [parent / path.name for parent in parents]
    return any(os.path.lexists(folder / marker) for folder in folders for marker in NODE_MARKERS)


def named_only(_: Path) -> bool:
    return True


DISPOSABLE: dict[str, Callable[[Path], bool]] = {
    "target": cargo_target,
    ".build": swift_build,
    ".venv": virtual_environment,
    "__pycache__": compiled_python,
    ".pytest_cache": cache_tagged,
    ".mypy_cache": cache_tagged,
    ".ruff_cache": cache_tagged,
    ".tox": named_only,
    ".nox": named_only,
    ".next": named_only,
    ".turbo": named_only,
    ".gradle": named_only,
}


def disposable_directory(path: Path, root: Path) -> bool:
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            return False
        return node_modules(path, root) if path.name == NODE else DISPOSABLE[path.name](path)
    except (OSError, ValueError):
        return False


def coverage_data(path: Path) -> bool:
    if path.name != ".coverage" and not path.name.startswith(".coverage."):
        return False
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def unrecognized(root: Path, ignored: Iterable[str]) -> str | None:
    judged: dict[Path, bool] = {}
    for name in ignored:
        parts = Path(name).parts
        level = next(
            (i for i, part in enumerate(parts) if part == NODE or part in DISPOSABLE), None
        )
        if level is None:
            if name.endswith("/") or not coverage_data(root / name):
                return name
            continue
        folder = root.joinpath(*parts[: level + 1])
        if folder not in judged:
            judged[folder] = disposable_directory(folder, root)
        if not judged[folder]:
            return name
    return None


def pytest_root(path: Path) -> bool:
    return fnmatchcase(path.name, PYTEST_ROOT)


def scratch_artifact(path: Path) -> str | None:
    if pytest_root(path.parent) and not path.is_symlink() and path.is_dir():
        if fnmatchcase(path.name, PYTEST_GARBAGE):
            return "pytest_garbage"
        if PYTEST_RUN.fullmatch(path.name) is not None:
            return "pytest_run"
    try:
        return "cargo_target" if cargo_target(path) else None
    except (OSError, ValueError):
        return None


def _inventory(raw: bytes) -> set[str]:
    header, *lines = raw.decode("utf-8").removesuffix("\n").split("\n")
    source = json.loads(header)
    if (
        not isinstance(source, dict)
        or source.keys() != {"source"}
        or not isinstance(source["source"], str)
    ):
        raise ValueError("the inventory has no source line")
    names = [json.loads(line) for line in lines]
    if not all(
        isinstance(name, str) and name not in ("", ".", "..", INVENTORY) and "/" not in name
        for name in names
    ):
        raise ValueError("the inventory lists something other than a name")
    if len(set(names)) != len(names):
        raise ValueError("the inventory lists a name twice")
    return set(names)


def quarantine(path: Path) -> bool:
    try:
        raw = read_file(path / INVENTORY, MAX_INVENTORY)
        if raw is None:
            return False
        listed = _inventory(raw)
        present: set[str] = set()
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name == INVENTORY:
                    continue
                if entry.is_symlink():
                    return False
                present.add(entry.name)
    except (OSError, ValueError, RecursionError):
        return False
    return present == listed
