from pathlib import Path

import pytest

from slimemold.config import init_fleet, sync


def _make_paths(tmp_path: Path) -> init_fleet.InitPaths:
    return init_fleet.InitPaths(
        fleet_dir=tmp_path / "first-fleet",
        config_dir=tmp_path / ".config" / "slimemold",
        bellhop_config=tmp_path / ".config" / "bellhop" / "config.toml",
    )


def test_prepare_minimal_writes_files_and_manifest(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    bin_dir = tmp_path / "custom-prefix" / "bin"

    result = init_fleet.prepare_minimal(paths, bin_dir=bin_dir, env=env)

    assert result.written
    assert not result.preserved_edits
    assert paths.manifest_path.is_file()
    assert (paths.fleet_dir / "work" / "plants.csv").is_file()
    assert (paths.fleet_dir / "definitions" / "gardener" / "agent.toml").is_file()
    assert (paths.fleet_dir / "claude" / "settings.json").is_file()
    assert paths.config_file.is_file()
    launcher_text = paths.launcher_file.read_text(encoding="utf-8")
    assert "~/custom-prefix/bin" in launcher_text


def test_prepare_minimal_refuses_preexisting_untracked_file(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    paths.config_dir.mkdir(parents=True)
    paths.config_file.write_text("user = true\n", encoding="utf-8")

    with pytest.raises(init_fleet.InitCollisionError) as exc_info:
        init_fleet.prepare_minimal(paths, env=env)

    assert paths.config_file in exc_info.value.paths
    assert paths.config_file.read_text(encoding="utf-8") == "user = true\n"
    assert not paths.manifest_path.exists()


def test_prepare_minimal_resumes_and_preserves_local_edits(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)

    plants = paths.work_dir / "plants.csv"
    plants.write_text("plant,sow_in\nradish,March\n", encoding="utf-8")

    resumed = init_fleet.prepare_minimal(paths, env=env)

    assert not resumed.written
    assert plants in resumed.preserved_edits
    assert plants.read_text(encoding="utf-8") == "plant,sow_in\nradish,March\n"


def test_undo_minimal_removes_unmodified_and_preserves_edits_and_unrelated(
    tmp_path: Path,
) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)

    edited = paths.work_dir / "plants.csv"
    edited.write_text("plant,sow_in\nturnip,March\n", encoding="utf-8")
    unrelated = paths.claude_dir / ".claude.json"
    unrelated.write_text('{"account": "kept"}\n', encoding="utf-8")
    paths.bellhop_config.parent.mkdir(parents=True, exist_ok=True)
    paths.bellhop_config.write_text(
        f'keep = true\n{sync.BEGIN}\n[agents.gardener]\ncmd = "x"\n{sync.END}\n',
        encoding="utf-8",
    )

    result = init_fleet.undo_minimal(paths)

    assert result.bellhop_cleaned is True
    assert paths.bellhop_config.read_text(encoding="utf-8") == "keep = true\n"
    assert edited in result.preserved
    assert edited.is_file()
    assert unrelated.is_file()
    assert not paths.config_file.exists()
    assert not paths.manifest_path.exists()


def test_undo_minimal_refuses_without_manifest(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    paths.fleet_dir.mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="no init manifest"):
        init_fleet.undo_minimal(paths)
