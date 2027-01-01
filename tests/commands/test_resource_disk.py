import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.commands import resource_cli, resource_disk

TIER_CONFIG = """
monitor = "observer"
[disk]
path = "/"
[[disk.build_tiers]]
start_free_gib = 1
stop_free_gib = 1
start_available_gib = 1
stop_available_gib = 1
[[disk.build_tiers]]
start_free_gib = 1
stop_free_gib = 1
start_available_gib = 1
stop_available_gib = 1
"""


def _fresh_disk_modules(argv: list[str], xdg_config_home: Path) -> tuple[int, str, str, set[str]]:
    script = (
        "import json, sys\n"
        "from slimemold.cli import main\n"
        "try:\n"
        f"    code = main({argv!r})\n"
        "except SystemExit as exc:\n"
        "    code = exc.code if isinstance(exc.code, int) else 1\n"
        "print(json.dumps(sorted(sys.modules)), file=sys.stderr)\n"
        "raise SystemExit(code)\n"
    )
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(xdg_config_home),
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    lines = result.stderr.splitlines()
    modules = set(json.loads(lines[-1]))
    stderr = "\n".join(lines[:-1])
    return result.returncode, result.stdout, stderr, modules


def test_resources_disk_does_not_load_unrelated_modules(tmp_path: Path) -> None:
    config_dir = tmp_path / "slimemold"
    config_dir.mkdir(parents=True)
    (config_dir / "resources.toml").write_text(TIER_CONFIG, encoding="utf-8")

    code, _stdout, stderr, modules = _fresh_disk_modules(
        ["resources", "disk", "--check-running", "--slot", "2", "--json"],
        tmp_path,
    )

    assert code in (0, 75), stderr
    assert "slimemold.commands.resource_disk" in modules
    assert "slimemold.diagnostics.resource_policy" in modules
    assert "slimemold.runtime.resource_sample" in modules
    for forbidden in (
        "importlib.metadata",
        "slimemold.commands.resource_cli",
        "slimemold.commands.common",
        "slimemold.commands.sync",
        "slimemold.commands.clock",
        "slimemold.commands.clock_service",
        "slimemold.commands.poll",
        "slimemold.commands.spores",
        "slimemold.commands.jobs",
        "slimemold.commands.watches",
        "slimemold.commands.usage_cli",
        "slimemold.commands.cleanup_cli",
        "slimemold.commands.models_cli",
        "slimemold.commands.pace_cli",
        "slimemold.commands.standards_cli",
        "slimemold.commands.start",
        "slimemold.commands.work",
        "slimemold.commands.diagnostics",
        "slimemold.commands.self_install",
        "slimemold.commands.launch",
        "slimemold.diagnostics.resource_history",
        "slimemold.diagnostics.resource_cases",
        "slimemold.diagnostics.resource_owners",
        "slimemold.config.sync",
        "slimemold.config.service_policy",
    ):
        assert forbidden not in modules


def test_resources_disk_error_stays_light_and_never_allows_start(tmp_path: Path) -> None:
    broken = tmp_path / "broken.toml"
    broken.write_text("monitor = 123\n[disk]\nextra = 1\n", encoding="utf-8")

    code, stdout, stderr, modules = _fresh_disk_modules(
        ["resources", "disk", "--check-running", "--slot", "2", "--config", str(broken), "--json"],
        tmp_path,
    )

    assert code == 1
    document = json.loads(stdout)
    assert document["valid"] is False
    assert document["reason"] == "disk_policy_unavailable"
    assert "slimemold resources:" in stderr
    assert "slimemold.commands.resource_cli" not in modules
    assert "importlib.metadata" not in modules


@pytest.mark.parametrize(
    "argv",
    [
        ["resources", "disk", "--unknown"],
        ["resources", "disk", "--version"],
        ["resources", "disk", "extra"],
        ["resources", "disk", "--"],
        ["resources", "disk", "--", "-h"],
        ["resources", "disk", "--check"],
        ["resources", "disk", "--check-running", "--slot", "0"],
        ["resources", "disk", "--check-start", "--check-running"],
        ["resources", "dis"],
        ["res", "disk"],
        ["--help", "resources", "disk"],
        ["--version", "resources", "disk"],
        ["resources", "--help", "disk"],
    ],
)
def test_unrecognized_or_prefixed_disk_args_fall_through(argv: list[str]) -> None:
    assert cli.run_passed_through(argv) is None


def test_fast_disk_help_matches_full_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "80")
    full = cli.build_parser()
    resources_action = next(
        action for action in full._actions if isinstance(action, argparse._SubParsersAction)
    )
    resources_parser = resources_action.choices["resources"]
    disk_action = next(
        action
        for action in resources_parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    expected = disk_action.choices["disk"].format_help()
    actual = resource_disk.build_disk_parser(tmp_path).format_help()
    assert actual == expected


def test_resource_cli_reexports_disk_symbols() -> None:
    for name in (
        "BUILDS_MUST_WAIT",
        "DISK_HELP",
        "DISK_SCHEMA_VERSION",
        "GATE_HELP",
        "add_disk_parser",
        "build_gate",
        "disk_document",
        "disk_policy",
        "disk_summary",
        "show_disk",
        "whole_number",
    ):
        assert getattr(resource_cli, name) is getattr(resource_disk, name)


def test_version_attribute_loads_lazily() -> None:
    script = (
        "import sys\n"
        "import slimemold\n"
        "assert 'importlib.metadata' not in sys.modules\n"
        "assert '__version__' not in slimemold.__dict__\n"
        "try:\n"
        "    _ = slimemold.no_such_attribute\n"
        "except AttributeError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('expected AttributeError')\n"
        "version = slimemold.__version__\n"
        "assert isinstance(version, str) and version\n"
        "assert slimemold.__dict__['__version__'] == version\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_full_help_loads_all_command_modules(tmp_path: Path) -> None:
    code, _stdout, stderr, modules = _fresh_disk_modules(["--help"], tmp_path)
    assert code == 0, stderr
    for expected in (
        "importlib.metadata",
        "slimemold.commands.clock",
        "slimemold.commands.cycle",
        "slimemold.commands.providers",
        "slimemold.commands.resource_cli",
        "slimemold.commands.restart",
        "slimemold.commands.sessions",
        "slimemold.runtime.self_exit",
    ):
        assert expected in modules
