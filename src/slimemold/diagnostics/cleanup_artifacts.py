import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterable
from contextlib import closing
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
ENVIRONMENT_FILES = ("pyvenv.cfg", CACHE_TAG, ".gitignore", ".lock")
ENVIRONMENT_DIRECTORIES = ("bin", "etc", "include", "lib", "lib64", "share")
CACHE_FILES = (CACHE_TAG, ".gitignore", "README.md", "missing_stubs")
CACHE_DIRECTORIES = ("v", "[0-9]*.[0-9]*")
COVERAGE_TABLES = {"coverage_schema", "meta", "file", "context", "line_bits", "arc", "tracer"}
COVERAGE_INDEX = re.compile(r"sqlite_autoindex_.+_[0-9]+")
COMPILED_PYTHON = re.compile(r".+\.pyc(?:\.[0-9]+)?")
NODE_MARKERS = (
    ".package-lock.json",
    ".modules.yaml",
    ".yarn-integrity",
    ".yarn-state.yml",
    ".bun",
)
NODE_FILES = (*NODE_MARKERS, ".pnpm-workspace-state*.json")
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


def tool_cache(path: Path) -> bool:
    return cache_tagged(path) and _only(path, CACHE_FILES, CACHE_DIRECTORIES)


def virtual_environment(path: Path) -> bool:
    if read_file(path / "pyvenv.cfg", MAX_TAG) is None:
        return False
    return _only(path, ENVIRONMENT_FILES, ENVIRONMENT_DIRECTORIES, links=("lib64",))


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
    if not any(os.path.lexists(folder / marker) for folder in folders for marker in NODE_MARKERS):
        return False
    return _only(path, NODE_FILES, ("*",), links=("*",))


DISPOSABLE: dict[str, Callable[[Path], bool]] = {
    "target": cargo_target,
    ".build": swift_build,
    ".venv": virtual_environment,
    "__pycache__": compiled_python,
    ".pytest_cache": tool_cache,
    ".mypy_cache": tool_cache,
    ".ruff_cache": tool_cache,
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
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        # An immutable database is read without a lock or a file beside it.
        uri = f"{path.absolute().as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as database:
            found = set(database.execute("SELECT type, name FROM sqlite_master"))
    except (OSError, sqlite3.Error):
        return False
    tables = {name for kind, name in found if kind == "table"}
    return tables == COVERAGE_TABLES and all(
        kind == "table" or (kind == "index" and COVERAGE_INDEX.fullmatch(name))
        for kind, name in found
    )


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
