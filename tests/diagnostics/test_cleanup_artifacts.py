import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from fixtures.cleanup_fixture import cargo, coverage_file
from slimemold.diagnostics.cleanup_artifacts import (
    CACHE_SIGNATURE,
    cargo_target,
    coverage_data,
    quarantine,
    scratch_artifact,
    swift_build,
    unrecognized,
)


def test_cargo_target_with_another_folder_is_not_one(tmp_path: Path) -> None:
    path = cargo(tmp_path / "target")
    assert cargo_target(path)

    (path / "src").mkdir()

    assert not cargo_target(path)


def test_cargo_target_with_another_file_is_not_one(tmp_path: Path) -> None:
    path = cargo(tmp_path / "target")
    (path / "notes.md").write_text("mine")

    assert not cargo_target(path)


def test_cargo_target_needs_the_cache_signature(tmp_path: Path) -> None:
    path = cargo(tmp_path / "target")
    (path / "CACHEDIR.TAG").write_text("mine")

    assert not cargo_target(path)


def test_linked_debug_folder_is_no_cargo_target(tmp_path: Path) -> None:
    path = cargo(tmp_path / "target")
    (path / "release").symlink_to(tmp_path)

    assert not cargo_target(path)


def test_swift_build_accepts_its_own_links_only(tmp_path: Path) -> None:
    (tmp_path / "arm64-apple-macosx").mkdir()
    (tmp_path / "debug").symlink_to("arm64-apple-macosx")
    (tmp_path / "workspace-state.json").write_text("{}")
    assert swift_build(tmp_path)

    (tmp_path / "notes.md").write_text("mine")

    assert not swift_build(tmp_path)


def test_build_folder_without_a_trace_of_swift_is_not_one(tmp_path: Path) -> None:
    (tmp_path / "release").mkdir()

    assert not swift_build(tmp_path)


def test_node_modules_marker_outside_the_worktree_does_not_count(tmp_path: Path) -> None:
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/.package-lock.json").write_text("{}")
    (tmp_path / "tree/node_modules").mkdir(parents=True)

    assert unrecognized(tmp_path / "tree", ["node_modules/"]) == "node_modules/"


def tree(root: Path) -> None:
    cargo(root / "crate/target")
    for name, marker in ((".venv", "pyvenv.cfg"), ("web/node_modules", ".package-lock.json")):
        (root / name).mkdir(parents=True)
        (root / name / marker).write_text("x")
    (root / "web/packages/a/node_modules").mkdir(parents=True)
    (root / ".mypy_cache").mkdir()
    (root / ".mypy_cache/CACHEDIR.TAG").write_bytes(CACHE_SIGNATURE)
    (root / "src/__pycache__").mkdir(parents=True)
    (root / "src/__pycache__/a.pyc").write_text("x")
    (root / "src/__pycache__/notes.txt").write_text("mine")
    (root / "bare/.venv").mkdir(parents=True)
    (root / "bare/node_modules").mkdir()
    (root / "link").mkdir()
    (root / "link/.venv").symlink_to(root / ".venv")
    coverage_file(root / ".coverage")
    (root / ".coverage.notes").write_text("mine")
    for name in (".tox", ".nox", ".next", ".turbo", ".gradle"):
        (root / name).mkdir()
    (root / ".env").write_text("x")
    (root / ".coveragerc").write_text("x")


@pytest.mark.parametrize(
    "name",
    [
        "crate/target/",
        ".venv/.gitignore",
        "web/node_modules/",
        "web/packages/a/node_modules/",
        ".mypy_cache/",
        ".coverage",
    ],
)
def test_build_output_is_recognized(tmp_path: Path, name: str) -> None:
    tree(tmp_path)

    assert unrecognized(tmp_path, [name]) is None


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        "dist/",
        "src/__pycache__/",
        "bare/.venv/",
        "bare/node_modules/",
        "link/.venv",
        ".tox/",
        ".nox/",
        ".next/",
        ".turbo/",
        ".gradle/",
        ".next/.env",
        ".tox/notes.md",
        ".coverage.d/",
        ".coverage.notes",
        ".coveragerc",
        "absent/target/",
    ],
)
def test_other_ignored_files_are_named(tmp_path: Path, name: str) -> None:
    tree(tmp_path)

    assert unrecognized(tmp_path, [".coverage", name]) == name


@pytest.mark.parametrize(
    ("folder", "own", "name"),
    [
        pytest.param(".venv", "lib", ".env", id="environment"),
        pytest.param(".mypy_cache", "3.13", "notes.md", id="cache"),
        pytest.param("web/node_modules", "react", ".env", id="node-modules"),
    ],
)
def test_file_of_somebody_among_build_output_keeps_the_folder(
    tmp_path: Path, folder: str, own: str, name: str
) -> None:
    tree(tmp_path)
    (tmp_path / folder / own).mkdir()
    assert unrecognized(tmp_path, [f"{folder}/"]) is None

    (tmp_path / folder / name).write_text("mine")

    assert unrecognized(tmp_path, [f"{folder}/"]) == f"{folder}/"


def test_pytest_folders_are_recognized_by_both_names(tmp_path: Path) -> None:
    for name in ("pytest-of-me/garbage-1", "pytest-of-me/pytest-1", "other/garbage-1"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "pytest-of-me/pytest-current").symlink_to("pytest-1")

    assert scratch_artifact(tmp_path / "pytest-of-me/garbage-1") == "pytest_garbage"
    assert scratch_artifact(tmp_path / "pytest-of-me/pytest-1") == "pytest_run"
    assert scratch_artifact(tmp_path / "pytest-of-me/pytest-current") is None
    assert scratch_artifact(tmp_path / "other/garbage-1") is None


def inventory(*lines: object) -> str:
    return "".join(json.dumps(line) + "\n" for line in lines)


def link(path: Path) -> None:
    (path / "a").rmdir()
    (path / "a").symlink_to(path.parent)


def test_quarantine_matches_its_inventory(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / ".source.jsonl").write_text(inventory({"source": "/x"}, "a"))

    assert quarantine(tmp_path)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="empty"),
        pytest.param(inventory("a"), id="no-source"),
        pytest.param(inventory({"source": "/x"}), id="unlisted-entry"),
        pytest.param(inventory({"source": "/x"}, "a", "b"), id="missing-entry"),
        pytest.param(inventory({"source": "/x"}, "a", "a"), id="listed-twice"),
        pytest.param(inventory({"source": "/x"}, "a", "../a"), id="path"),
        pytest.param(inventory({"source": "/x"}, "a") + "{", id="broken-line"),
    ],
)
def test_quarantine_with_another_inventory_is_refused(tmp_path: Path, text: str) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / ".source.jsonl").write_text(text)

    assert not quarantine(tmp_path)


def replace_inventory(path: Path) -> None:
    (path / ".source.jsonl").rename(path.parent / "elsewhere")
    (path / ".source.jsonl").symlink_to(path.parent / "elsewhere")


@pytest.mark.parametrize("change", [link, replace_inventory])
def test_quarantine_with_a_link_is_refused(tmp_path: Path, change: Callable[[Path], None]) -> None:
    path = tmp_path / "held"
    (path / "a").mkdir(parents=True)
    (path / ".source.jsonl").write_text(inventory({"source": "/x"}, "a"))
    change(path)

    assert not quarantine(path)


def statement(sql: str) -> Callable[[Path], None]:
    def run(path: Path) -> None:
        with closing(sqlite3.connect(path)) as database:
            database.executescript(sql)

    return run


@pytest.mark.parametrize(
    "change",
    [
        statement("CREATE TABLE notes (text); INSERT INTO notes VALUES ('mine')"),
        statement("CREATE VIEW notes AS SELECT * FROM file"),
        statement("DROP TABLE tracer"),
    ],
    ids=["table", "view", "missing"],
)
def test_changed_coverage_data_is_not_recognized(
    tmp_path: Path, change: Callable[[Path], None]
) -> None:
    coverage_file(tmp_path / ".coverage.notes")
    change(tmp_path / ".coverage.notes")

    assert not coverage_data(tmp_path / ".coverage.notes")


def test_other_database_with_a_coverage_name_is_not_recognized(tmp_path: Path) -> None:
    statement("CREATE TABLE notes (text)")(tmp_path / ".coverage.notes")

    assert not coverage_data(tmp_path / ".coverage.notes")


def test_link_to_coverage_data_is_not_recognized(tmp_path: Path) -> None:
    coverage_file(tmp_path / "data")
    (tmp_path / ".coverage").symlink_to("data")

    assert not coverage_data(tmp_path / ".coverage")


def test_looking_at_coverage_data_changes_nothing(tmp_path: Path) -> None:
    coverage_file(tmp_path / "data")
    statement("PRAGMA journal_mode = WAL")(tmp_path / "data")
    path = (tmp_path / "data").rename(tmp_path / ".coverage.50%?#")
    before = path.stat()

    assert coverage_data(path)
    after = path.stat()
    assert (after.st_mtime_ns, after.st_ctime_ns) == (before.st_mtime_ns, before.st_ctime_ns)
    assert list(tmp_path.iterdir()) == [path]
