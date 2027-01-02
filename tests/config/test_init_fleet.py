import json
from pathlib import Path

import pytest

from slimemold.config import init_fleet, sync


def _make_paths(tmp_path: Path) -> init_fleet.InitPaths:
    return init_fleet.InitPaths(
        fleet_dir=tmp_path / "first-fleet",
        config_dir=tmp_path / ".config" / "slimemold",
        bellhop_config=tmp_path / ".config" / "bellhop" / "config.toml",
    )


def test_prepare_minimal_writes_files_and_manifest_without_claude_permissions(
    tmp_path: Path,
) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    bin_dir = tmp_path / "custom-prefix" / "bin"

    result = init_fleet.prepare_minimal(paths, bin_dir=bin_dir, env=env)

    assert result.written
    assert not result.preserved_edits
    assert paths.manifest_path.is_file()
    assert (paths.fleet_dir / "work" / "plants.csv").is_file()
    assert (paths.fleet_dir / "definitions" / "gardener" / "agent.toml").is_file()
    assert not (paths.fleet_dir / "claude" / "settings.json").exists()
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


def test_prepare_minimal_refuses_existing_bellhop_managed_block(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    paths.bellhop_config.parent.mkdir(parents=True, exist_ok=True)
    paths.bellhop_config.write_text(
        f'{sync.BEGIN}\n[agents.other]\ncmd = "x"\n{sync.END}\n',
        encoding="utf-8",
    )

    with pytest.raises(init_fleet.InitCollisionError, match="managed block"):
        init_fleet.prepare_minimal(paths, env=env)

    assert not paths.manifest_path.exists()


def test_prepare_minimal_refuses_symlink_redirection(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = tmp_path / "first-fleet"
    link.symlink_to(real_dir)
    paths = init_fleet.InitPaths(
        fleet_dir=link,
        config_dir=tmp_path / ".config" / "slimemold",
        bellhop_config=tmp_path / ".config" / "bellhop" / "config.toml",
    )

    with pytest.raises(init_fleet.InitSymlinkError):
        init_fleet.prepare_minimal(paths, env=env)


def test_prepare_minimal_resumes_after_partial_write_and_preserves_edits(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)

    # Simulate partial write interruption: delete one file and edit another.
    plants = paths.work_dir / "plants.csv"
    plants.write_text("plant,sow_in\nradish,March\n", encoding="utf-8")
    agent_toml = paths.fleet_dir / "definitions" / "gardener" / "agent.toml"
    agent_toml.unlink()

    resumed = init_fleet.prepare_minimal(paths, env=env)

    assert agent_toml in resumed.written
    assert plants in resumed.preserved_edits
    assert plants.read_text(encoding="utf-8") == "plant,sow_in\nradish,March\n"


def test_undo_before_sync_preserves_unrelated_prompts_and_bellhop(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    other_prompt = paths.fleet_dir / "prompts" / "other.md"
    other_prompt.parent.mkdir(parents=True, exist_ok=True)
    other_prompt.write_text("keep me\n", encoding="utf-8")

    init_fleet.prepare_minimal(paths, env=env)

    # Unowned Bellhop block added externally after prepare (no sync recorded in manifest).
    paths.bellhop_config.parent.mkdir(parents=True, exist_ok=True)
    original_bellhop = f'keep = true\n{sync.BEGIN}\n[agents.other]\ncmd = "x"\n{sync.END}\n'
    paths.bellhop_config.write_text(original_bellhop, encoding="utf-8")

    result = init_fleet.undo_minimal(paths)

    assert result.bellhop_cleaned is False
    assert paths.bellhop_config.read_text(encoding="utf-8") == original_bellhop
    assert other_prompt.is_file()
    assert other_prompt.read_text(encoding="utf-8") == "keep me\n"
    assert not paths.config_file.exists()


def test_undo_after_sync_removes_only_owned_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)

    # Simulate sync outputs plus an unrelated prompt file and Claude credentials.
    prompt_dir = paths.fleet_dir / "prompts"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    gardener_prompt = prompt_dir / "gardener.md"
    gardener_prompt.write_text("gardener instructions\n", encoding="utf-8")
    other_prompt = prompt_dir / "other.md"
    other_prompt.write_text("unrelated\n", encoding="utf-8")
    paths.claude_dir.mkdir(parents=True, exist_ok=True)
    creds = paths.claude_dir / ".claude.json"
    creds.write_text('{"account": "kept"}\n', encoding="utf-8")
    schedule = paths.fleet_dir / "jobs.schedule"
    schedule.write_text("gardener 09:00\n", encoding="utf-8")
    paths.bellhop_config.parent.mkdir(parents=True, exist_ok=True)
    paths.bellhop_config.write_text(
        f'\nkeep = true\n{sync.BEGIN}\n[agents.gardener]\ncmd = "x"\n{sync.END}\n',
        encoding="utf-8",
    )
    init_fleet.record_sync_outputs(paths)

    result = init_fleet.undo_minimal(paths)

    assert result.bellhop_cleaned is True
    assert paths.bellhop_config.read_text(encoding="utf-8") == "\nkeep = true\n"
    assert not gardener_prompt.exists()
    assert not schedule.exists()
    assert other_prompt.is_file()
    assert creds.is_file()


def test_plan_sync_step_refuses_edits_to_prompt_and_managed_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sync, "installed_program", lambda _path, **_kw: True)
    bin_dir = tmp_path / "stubs"
    bin_dir.mkdir()
    stub = bin_dir / "slimemold"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)
    assert init_fleet.plan_sync_step(paths) == "run"

    # Simulate interrupted sync before record_sync_outputs with exact expected outputs -> resumable.
    settings, agents = init_fleet._verify_config_and_agents(paths)
    rendering = sync.render(
        settings, agents, lambda a: a.engines[0], {}, 0.0, config_path=paths.config_file
    )
    rendering.write()
    assert init_fleet.plan_sync_step(paths) == "run"

    # Interrupted sync + user edit to prompt -> refused, edit preserved.
    paths.prompt_file.write_text("edited by user\n", encoding="utf-8")
    with pytest.raises(init_fleet.InitCollisionError):
        init_fleet.plan_sync_step(paths)
    assert paths.prompt_file.read_text(encoding="utf-8") == "edited by user\n"

    # Restore exact prompt, add comment in managed Bellhop block -> refused, comment preserved.
    rendering.write()
    bellhop_text = paths.bellhop_config.read_text(encoding="utf-8").replace(
        sync.BEGIN, f"{sync.BEGIN}\n# user note", 1
    )
    paths.bellhop_config.write_text(bellhop_text, encoding="utf-8")
    with pytest.raises(init_fleet.InitCollisionError, match="managed block"):
        init_fleet.plan_sync_step(paths)
    assert "# user note" in paths.bellhop_config.read_text(encoding="utf-8")

    # Restore exact outputs, record, then intact -> skip.
    rendering.write()
    init_fleet.record_sync_outputs(paths)
    assert init_fleet.plan_sync_step(paths) == "skip"


def test_plan_sync_step_rejects_nested_extra_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)
    nested = paths.fleet_dir / "definitions" / "nested" / "extra"
    nested.mkdir(parents=True)
    (nested / "agent.toml").write_text(
        'harness = "claude"\nmodel = "haiku"\neffort = "low"\n', encoding="utf-8"
    )

    with pytest.raises(ValueError, match="unexpected agent definitions"):
        init_fleet.plan_sync_step(paths)

    # Undo must also refuse before deleting anything when extra definitions exist.
    with pytest.raises(ValueError, match="extra agent definition"):
        init_fleet.undo_minimal(paths)
    assert paths.launcher_file.is_file()


def test_undo_after_interrupted_sync_cleans_exact_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sync, "installed_program", lambda _path, **_kw: True)
    bin_dir = tmp_path / "stubs"
    bin_dir.mkdir()
    stub = bin_dir / "slimemold"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)
    assert init_fleet.plan_sync_step(paths) == "run"

    # Simulate interruption right after sync wrote files, before record_sync_outputs.
    settings, agents = init_fleet._verify_config_and_agents(paths)
    rendering = sync.render(
        settings, agents, lambda a: a.engines[0], {}, 0.0, config_path=paths.config_file
    )
    rendering.write()

    result = init_fleet.undo_minimal(paths)
    assert result.bellhop_cleaned is True
    assert not paths.prompt_file.exists()
    assert not paths.schedule_file.exists()
    assert not paths.manifest_path.exists()


def test_undo_allows_removed_shipped_example_file(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)

    # Simulate a legacy file from an older shipped example under work/.
    legacy = paths.work_dir / "legacy-example.csv"
    legacy_bytes = b"legacy,data\n"
    legacy.write_bytes(legacy_bytes)
    manifest = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
    manifest["files"][str(legacy)] = init_fleet._sha256_bytes(legacy_bytes)
    paths.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = init_fleet.undo_minimal(paths)
    assert legacy in result.removed
    assert not legacy.exists()


def test_undo_preflight_refuses_damaged_end_marker_and_symlink_before_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    env = {"HOME": str(tmp_path)}
    paths = _make_paths(tmp_path)
    init_fleet.prepare_minimal(paths, env=env)

    paths.bellhop_config.parent.mkdir(parents=True, exist_ok=True)
    paths.bellhop_config.write_text(
        f'{sync.BEGIN}\n[agents.gardener]\ncmd = "x"\n{sync.END}\n',
        encoding="utf-8",
    )
    init_fleet.record_sync_outputs(paths)

    # Corrupt the END marker -> must refuse before removing launcher.toml or manifest.
    paths.bellhop_config.write_text(
        f'{sync.BEGIN}\n[agents.gardener]\ncmd = "x"\n# END edited\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="damaged or was modified"):
        init_fleet.undo_minimal(paths)
    assert paths.launcher_file.is_file()
    assert paths.manifest_path.is_file()

    # Restore valid block, replace work/plants.csv with symlink -> must refuse before deleting launcher.toml.
    paths.bellhop_config.write_text(
        f'{sync.BEGIN}\n[agents.gardener]\ncmd = "x"\n{sync.END}\n',
        encoding="utf-8",
    )
    outside = tmp_path / "outside.csv"
    outside.write_text("x\n", encoding="utf-8")
    plants = paths.work_dir / "plants.csv"
    plants.unlink()
    plants.symlink_to(outside)
    with pytest.raises(init_fleet.InitSymlinkError):
        init_fleet.undo_minimal(paths)
    assert paths.launcher_file.is_file()
    assert paths.manifest_path.is_file()


def test_undo_minimal_rejects_tampered_manifest_paths(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    paths.fleet_dir.mkdir(parents=True)
    paths.manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "preset": "minimal",
                "fleet_dir": str(paths.fleet_dir),
                "config_dir": str(paths.config_dir),
                "bellhop_config": str(paths.bellhop_config),
                "files": {str(tmp_path / "outside.txt"): "deadbeef"},
                "sync_outputs": {},
                "created_dirs": [],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="disallowed path"):
        init_fleet.undo_minimal(paths)


def test_undo_minimal_refuses_without_manifest(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    paths.fleet_dir.mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="no init manifest"):
        init_fleet.undo_minimal(paths)
