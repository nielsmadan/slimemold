from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from slimemold.commands import sync as sync_cmd
from slimemold.config import init_fleet, service_policy

GARDENER_START_PROMPT = "Start as your instructions say."
MARCH_PLANTS_PROMPT = (
    "Give this to a spore: find out from plants.csv which plants are sown in March. "
    "Use the task key march-plants and the finding ID march."
)
_ACTIVE_AGENT_STATES = frozenset({"working", "idle", "starting", "running", "permission"})
_AGENT_ROW_MIN_COLUMNS = 2


def add_init(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
    config_home: Path,
) -> None:
    parser = commands.add_parser(
        "init",
        help="guide setup or safe undo of the first small fleet",
        description=(
            "Set up the first small fleet (or undo a previous init safely). "
            "Prompts for empty, minimal, or larger when run interactively."
        ),
    )
    parser.add_argument(
        "--preset",
        choices=init_fleet.PRESET_CHOICES,
        help="fleet size to initialize (only minimal is currently available)",
    )
    parser.add_argument(
        "--dir",
        dest="fleet_dir",
        type=Path,
        help="directory for the fleet files (default: ~/first-fleet)",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help=f"slimemold config directory (default: {config_home / 'slimemold'})",
    )
    parser.add_argument(
        "--bellhop-config",
        type=Path,
        default=None,
        help=f"bellhop config file (default: {config_home / 'bellhop' / 'config.toml'})",
    )
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="stop after syncing without launching gardener",
    )
    parser.add_argument(
        "--undo",
        action="store_true",
        help="safely undo files created by slimemold init, preserving edits and unrelated files",
    )


def _prompt_preset() -> str | None:
    print("Choose a fleet preset:")
    print("  1. empty   - bare layout with no agents (not yet available)")
    print("  2. minimal - one lead (gardener) with a spore (recommended)")
    print("  3. larger  - multiple project leads (not yet available)")
    try:
        answer = input("Preset [minimal]: ").strip().lower()
    except EOFError:
        return None
    mapping = {
        "": "minimal",
        "1": "empty",
        "empty": "empty",
        "2": "minimal",
        "minimal": "minimal",
        "3": "larger",
        "larger": "larger",
    }
    return mapping.get(answer)


def _current_bin_dir() -> Path | None:
    exe = Path(sys.executable).resolve()
    if (exe.parent / "slimemold").exists():
        return exe.parent
    return None


def _run_tool(
    argv: list[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        env=dict(os.environ) if env is None else dict(env),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _has_active_sessions(env: Mapping[str, str] | None = None) -> bool:
    missing = init_fleet.check_prerequisites(("bellhop",), env=env)
    if missing:
        return False
    res = _run_tool(["bellhop", "agents"], env=env, timeout=15)
    if res.returncode != 0:
        return False
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= _AGENT_ROW_MIN_COLUMNS and parts[0].lower() not in {
            "agent",
            "name",
            "---",
        }:
            state = parts[1].lower()
            if state in _ACTIVE_AGENT_STATES:
                return True
    return False


def _run_undo(paths: init_fleet.InitPaths, env: Mapping[str, str] | None = None) -> int:
    if _has_active_sessions(env=env):
        print(
            "slimemold init --undo: active agent sessions are still running.\n"
            "Stop gardener first, then re-run `slimemold init --undo`:\n"
            "  bellhop send gardener 'Run `slimemold exit` as a command of its own, then end your turn.' --from me",
            file=sys.stderr,
        )
        return 1
    try:
        result = init_fleet.undo_minimal(paths)
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"slimemold init --undo: {exc}", file=sys.stderr)
        return 1
    print(f"Removed {len(result.removed)} init-managed file(s).")
    if result.bellhop_cleaned:
        print(f"Removed slimemold managed block from {paths.bellhop_config}.")
    if result.preserved:
        print("Preserved modified file(s):")
        for item in result.preserved:
            print(f"  {item}")
    print("\nOptional manual cleanup (never performed automatically):")
    print("  hooklinesinker uninstall --consumer local")
    print(f"  CLAUDE_CONFIG_DIR={paths.claude_dir} claude auth logout")
    print("  sudo rm -r /etc/slimemold")
    return 0


def _print_policy_instructions(decision: service_policy.StartDecision) -> None:
    print(
        f"slimemold init: start policy is {decision.decision} ({decision.reason}).\n"
        "Create the administrator start policy, then re-run `slimemold init --preset minimal`:\n"
        "  sudo mkdir -p /etc/slimemold\n"
        "  echo 'pause_marker = \"/etc/slimemold/paused\"' | sudo tee /etc/slimemold/clock.toml\n"
        "  sudo chmod 755 /etc/slimemold\n"
        "  sudo chmod 644 /etc/slimemold/clock.toml\n"
        "  slimemold policy start-check",
        file=sys.stderr,
    )


def _print_claude_first_start_instructions(paths: init_fleet.InitPaths) -> None:
    print(
        "slimemold init: Claude Code needs one interactive first start for login and folder trust.\n"
        "Run these commands, complete login and trust the folder, leave with /exit, then re-run "
        "`slimemold init --preset minimal`:\n"
        f"  cd {paths.work_dir}\n"
        f"  CLAUDE_CONFIG_DIR={paths.claude_dir} claude",
        file=sys.stderr,
    )


def _resolve_preset(preset: str | None) -> str | None:
    if preset is not None:
        return preset
    if not sys.stdin.isatty():
        print(
            "slimemold init: no --preset given in non-interactive mode; pass --preset minimal",
            file=sys.stderr,
        )
        return None
    chosen = _prompt_preset()
    if chosen is None:
        print(
            "slimemold init: unknown preset; choose empty, minimal, or larger",
            file=sys.stderr,
        )
    return chosen


def _install_hooks(paths: init_fleet.InitPaths) -> bool:
    hook_install = _run_tool(["hooklinesinker", "install", "--consumer", "local"])
    if hook_install.returncode != 0:
        detail = (hook_install.stderr or hook_install.stdout).strip()
        print(f"slimemold init: hooklinesinker install failed: {detail}", file=sys.stderr)
        return False
    claude_env = {**os.environ, "CLAUDE_CONFIG_DIR": str(paths.claude_dir)}
    hooks_cmd = _run_tool(
        ["hooklinesinker", "hooks", "install", "--agent", "claude"],
        env=claude_env,
    )
    if hooks_cmd.returncode != 0:
        detail = (hooks_cmd.stderr or hooks_cmd.stdout).strip()
        print(f"slimemold init: hooklinesinker hooks install failed: {detail}", file=sys.stderr)
        return False
    return True


def _launch_gardener(paths: init_fleet.InitPaths, custom_bellhop: bool) -> bool:
    launch_env = {**os.environ}
    if custom_bellhop:
        launch_env["BELLHOP_CONFIG"] = str(paths.bellhop_config)
    launched = _run_tool(
        ["bellhop", "launch", "gardener", "--start-prompt", GARDENER_START_PROMPT],
        env=launch_env,
        timeout=60,
    )
    if launched.returncode != 0:
        detail = (launched.stderr or launched.stdout).strip()
        print(f"slimemold init: bellhop launch gardener failed: {detail}", file=sys.stderr)
        return False
    print("Launched gardener.")
    return True


def _prepare_and_check_gates(paths: init_fleet.InitPaths) -> bool:
    missing = init_fleet.check_prerequisites()
    if missing:
        joined = ", ".join(missing)
        print(
            f"slimemold init: missing required tool(s) on PATH: {joined}.\n"
            "Install the prerequisites listed in docs/user/getting-started.md and re-run "
            "`slimemold init --preset minimal`.",
            file=sys.stderr,
        )
        return False

    try:
        prep = init_fleet.prepare_minimal(paths, bin_dir=_current_bin_dir())
    except (
        init_fleet.InitCollisionError,
        FileNotFoundError,
        TypeError,
        ValueError,
        OSError,
    ) as exc:
        print(f"slimemold init: {exc}", file=sys.stderr)
        return False

    if prep.written:
        print(f"Prepared {len(prep.written)} file(s) in {paths.fleet_dir} and {paths.config_dir}.")
    if prep.preserved_edits:
        print(f"Preserved {len(prep.preserved_edits)} locally edited file(s).")

    if not _install_hooks(paths):
        return False

    decision = service_policy.installed_start_decision()
    if decision.decision != "allowed":
        _print_policy_instructions(decision)
        return False

    if not init_fleet.claude_first_start_done(paths.claude_dir):
        _print_claude_first_start_instructions(paths)
        return False

    return True


def _run_minimal(args: argparse.Namespace, paths: init_fleet.InitPaths) -> int:
    if not _prepare_and_check_gates(paths):
        return 1

    sync_rc = sync_cmd.run_sync(
        argparse.Namespace(config=paths.config_file, rules_commit=None, overwrite_rules=False)
    )
    if sync_rc != 0:
        return sync_rc

    if not args.no_launch and not _launch_gardener(paths, args.bellhop_config is not None):
        return 1

    print("\nNext steps:")
    print("  slimemold sessions")
    print(f'  bellhop send gardener "{MARCH_PLANTS_PROMPT}" --from me')
    print("  slimemold init --undo")
    return 0


def run_init(args: argparse.Namespace) -> int:
    paths = init_fleet.default_paths(
        fleet_dir=args.fleet_dir,
        config_dir=args.config_dir,
        bellhop_config=args.bellhop_config,
    )
    if args.undo:
        return _run_undo(paths)
    preset = _resolve_preset(args.preset)
    if preset is None:
        return 1
    if preset != "minimal":
        print(
            f"slimemold init: preset '{preset}' is not yet available; no files were changed.",
            file=sys.stderr,
        )
        return 1
    return _run_minimal(args, paths)
