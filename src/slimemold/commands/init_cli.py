from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from slimemold.commands import sync as sync_cmd
from slimemold.config import init_fleet, service_policy, sync

GARDENER_START_PROMPT = "Start as your instructions say."
MARCH_PLANTS_PROMPT = (
    "Give this to a spore: find out from plants.csv which plants are sown in March. "
    "Use the task key march-plants and the finding ID march."
)
_LIVE_BINDING_STATES = frozenset({"live", "starting"})
_INACTIVE_BINDING_STATES = frozenset({"failed", "stopped", "ended", "exited", "not running"})


class SessionCheckError(RuntimeError):
    pass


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
        "--prepared",
        action="store_true",
        help="confirm that the manual Claude settings, Hooklinesinker hooks, and first-start steps are done",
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
    try:
        return sync.slimemold_program(None).parent
    except ValueError:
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


def _retry_command(args: argparse.Namespace, *, prepared: bool = False) -> str:
    parts = ["slimemold", "init", "--preset", "minimal"]
    if args.fleet_dir is not None:
        parts.extend(["--dir", shlex.quote(str(args.fleet_dir.absolute()))])
    if prepared or args.prepared:
        parts.append("--prepared")
    if args.no_launch and not prepared:
        parts.append("--no-launch")
    return " ".join(parts)


def _undo_command(args: argparse.Namespace) -> str:
    parts = ["slimemold", "init", "--undo"]
    if args.fleet_dir is not None:
        parts.extend(["--dir", shlex.quote(str(args.fleet_dir.absolute()))])
    return " ".join(parts)


def _parse_agent_row(row: object) -> str | None:
    if not isinstance(row, dict):
        raise SessionCheckError("bellhop agents --read-only --json contained a non-object row")
    name = row.get("agent")
    if not isinstance(name, str) or not name.strip():
        raise SessionCheckError("bellhop agents --read-only --json contained an invalid agent name")
    bound = row.get("binding")
    if bound is None:
        return None
    if not isinstance(bound, dict):
        raise SessionCheckError("bellhop agents --read-only --json contained an invalid binding")
    state = bound.get("state")
    if not isinstance(state, str):
        raise SessionCheckError(f"bellhop binding for {name} has missing/invalid state")
    if state in _LIVE_BINDING_STATES:
        return name
    if state not in _INACTIVE_BINDING_STATES:
        raise SessionCheckError(f"bellhop binding for {name} has unknown state: {state!r}")
    return None


def _active_agents(env: Mapping[str, str] | None = None) -> list[str]:
    if init_fleet.check_prerequisites(("bellhop",), env=env):
        raise SessionCheckError("bellhop is not on PATH; cannot verify live sessions")
    try:
        res = _run_tool(["bellhop", "agents", "--read-only", "--json"], env=env, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SessionCheckError(f"failed to query bellhop agents: {exc}") from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise SessionCheckError(f"bellhop agents --read-only --json failed: {detail}")
    try:
        payload: object = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise SessionCheckError(
            f"bellhop agents --read-only --json returned invalid JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("agents"), list):
        raise SessionCheckError("bellhop agents --read-only --json returned unexpected structure")
    active: list[str] = []
    for row in payload["agents"]:
        if (name := _parse_agent_row(row)) is not None:
            active.append(name)
    return active


def _run_undo(
    paths: init_fleet.InitPaths,
    undo_cmd: str,
    env: Mapping[str, str] | None = None,
) -> int:
    try:
        active = _active_agents(env=env)
    except SessionCheckError as exc:
        print(f"slimemold init --undo: refused: {exc}", file=sys.stderr)
        return 1
    if active:
        names = ", ".join(active)
        hint = (
            "\n  bellhop send gardener 'Run `slimemold exit` as a command of its own, then end your turn.' --from me"
            if "gardener" in active
            else ""
        )
        print(
            f"slimemold init --undo: active session(s) still running ({names}).\n"
            f"Stop the active session(s) first, then re-run `{undo_cmd}`.{hint}",
            file=sys.stderr,
        )
        return 1
    try:
        result = init_fleet.undo_minimal(paths)
    except (FileNotFoundError, TypeError, ValueError, OSError) as exc:
        print(f"slimemold init --undo: {exc}", file=sys.stderr)
        return 1
    print(f"Removed {len(result.removed)} init-managed file(s).")
    if result.bellhop_cleaned:
        print(f"Removed init-owned slimemold block from {shlex.quote(str(paths.bellhop_config))}.")
    if result.preserved:
        print("Preserved modified file(s):")
        for item in result.preserved:
            print(f"  {shlex.quote(str(item))}")
    print(
        "\nLeft untouched by design: administrator policy (/etc/slimemold), shared Hooklinesinker "
        "registration, Claude login/settings, provider-out.* state, any residual empty Bellhop "
        "config file, and tool state directories."
    )
    return 0


def _print_policy_instructions(decision: service_policy.StartDecision, retry_cmd: str) -> None:
    if decision.decision == "paused":
        print(
            f"slimemold init: starts are currently paused ({decision.reason}).\n"
            f"Resume starts when ready, then re-run `{retry_cmd}`.",
            file=sys.stderr,
        )
        return
    if "missing" in decision.reason.lower() or "no such file" in decision.reason.lower():
        print(
            f"slimemold init: start policy is not configured ({decision.reason}).\n"
            f"Create the administrator start policy, then re-run `{retry_cmd}`:\n"
            "  sudo mkdir -p /etc/slimemold\n"
            "  echo 'pause_marker = \"/etc/slimemold/paused\"' | sudo tee /etc/slimemold/clock.toml\n"
            "  sudo chmod 755 /etc/slimemold\n"
            "  sudo chmod 644 /etc/slimemold/clock.toml\n"
            "  slimemold policy start-check",
            file=sys.stderr,
        )
        return
    print(
        f"slimemold init: start policy is unavailable ({decision.reason}).\n"
        f"Repair /etc/slimemold/clock.toml permissions/contents as administrator, then re-run `{retry_cmd}`.",
        file=sys.stderr,
    )


def _print_manual_claude_and_hooks_guidance(paths: init_fleet.InitPaths) -> None:
    init_fleet.reject_symlinks(paths.claude_dir)
    settings_path = paths.claude_dir / "settings.json"
    init_fleet.reject_symlinks(settings_path)
    claude_q = shlex.quote(str(paths.claude_dir))
    work_q = shlex.quote(str(paths.work_dir))
    example_settings = shlex.quote(str(init_fleet.template_root() / "claude" / "settings.json"))
    print("\nManual steps under your control (never performed automatically):")
    if not settings_path.exists():
        print(
            "  1. Review the example Claude settings (grants acceptEdits in work/ and allows "
            "bellhop, callboard, and slimemold Bash commands without prompting) and copy if you accept:\n"
            f"     mkdir -p {claude_q} && cp -n {example_settings} {claude_q}/settings.json"
        )
    else:
        print(f"  1. Existing Claude settings kept at {shlex.quote(str(settings_path))}.")
    print(
        "  2. Install Hooklinesinker hooks for this Claude home:\n"
        "     hooklinesinker install --consumer local\n"
        f"     CLAUDE_CONFIG_DIR={claude_q} hooklinesinker hooks install --agent claude\n"
        "  3. Complete Claude Code's interactive first start (login and folder trust, then /exit):\n"
        f"     cd {work_q} && CLAUDE_CONFIG_DIR={claude_q} claude"
    )


def _confirm_prepared(resume_cmd: str) -> bool:
    if sys.stdin.isatty():
        try:
            answer = input("\nHave you completed these manual steps? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer in {"y", "yes"}:
            return True
    print(
        f"\nComplete the manual steps above, then resume with:\n  {resume_cmd}",
        file=sys.stderr,
    )
    return False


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


def _launch_gardener(retry_cmd: str) -> bool:
    try:
        active = _active_agents()
    except SessionCheckError as exc:
        print(f"slimemold init: cannot verify whether gardener is running: {exc}", file=sys.stderr)
        return False
    if "gardener" in active:
        print("gardener is already running; skipping launch.")
        return True
    try:
        launched = _run_tool(
            ["bellhop", "launch", "gardener", "--start-prompt", GARDENER_START_PROMPT],
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"slimemold init: bellhop launch gardener failed: {exc}", file=sys.stderr)
        return False
    if launched.returncode != 0:
        detail = (launched.stderr or launched.stdout).strip()
        print(
            f"slimemold init: bellhop launch gardener failed: {detail}\n"
            "If Claude Code has not completed its interactive first start (login/trust) or "
            "Hooklinesinker hooks are not installed yet, complete the manual steps above and "
            f"re-run `{retry_cmd}`.",
            file=sys.stderr,
        )
        return False
    print("Launched gardener.")
    return True


def _prepare_and_sync(paths: init_fleet.InitPaths, retry_cmd: str) -> int:
    missing = init_fleet.check_prerequisites()
    if missing:
        joined = ", ".join(missing)
        print(
            f"slimemold init: missing required tool(s) on PATH: {joined}.\n"
            f"Install the prerequisites listed in docs/user/getting-started.md and re-run `{retry_cmd}`.",
            file=sys.stderr,
        )
        return 1

    try:
        prep = init_fleet.prepare_minimal(paths, bin_dir=_current_bin_dir())
    except (
        init_fleet.InitCollisionError,
        init_fleet.InitSymlinkError,
        FileNotFoundError,
        TypeError,
        ValueError,
        OSError,
    ) as exc:
        print(f"slimemold init: {exc}", file=sys.stderr)
        return 1

    if prep.written:
        print(
            f"Prepared {len(prep.written)} file(s) in {shlex.quote(str(paths.fleet_dir))} "
            f"and {shlex.quote(str(paths.config_dir))}."
        )
    if prep.preserved_edits:
        print(f"Preserved {len(prep.preserved_edits)} locally edited file(s).")

    decision = service_policy.installed_start_decision()
    if decision.decision != "allowed":
        _print_policy_instructions(decision, retry_cmd)
        return 1

    try:
        action = init_fleet.plan_sync_step(paths)
    except (
        init_fleet.InitCollisionError,
        init_fleet.InitSymlinkError,
        FileNotFoundError,
        TypeError,
        ValueError,
        OSError,
    ) as exc:
        print(f"slimemold init: {exc}", file=sys.stderr)
        return 1

    if action == "run":
        sync_rc = sync_cmd.run_sync(
            argparse.Namespace(config=paths.config_file, rules_commit=None, overwrite_rules=False)
        )
        if sync_rc != 0:
            return sync_rc
        init_fleet.record_sync_outputs(paths)
    return 0


def _finish_minimal(args: argparse.Namespace, paths: init_fleet.InitPaths) -> int:
    retry_cmd = _retry_command(args)
    if _prepare_and_sync(paths, retry_cmd) != 0:
        return 1

    try:
        _print_manual_claude_and_hooks_guidance(paths)
    except init_fleet.InitSymlinkError as exc:
        print(f"slimemold init: {exc}", file=sys.stderr)
        return 1

    resume_prepared = _retry_command(args, prepared=True)
    if args.no_launch:
        print(f"\nNext step once manual steps are complete:\n  {resume_prepared}")
        return 0

    if not args.prepared and not _confirm_prepared(resume_prepared):
        return 1

    if not _launch_gardener(resume_prepared):
        return 1

    print("\nNext steps:")
    print("  slimemold sessions")
    print(f'  bellhop send gardener "{MARCH_PLANTS_PROMPT}" --from me')
    print(f"  {_undo_command(args)}")
    return 0


def run_init(args: argparse.Namespace) -> int:
    paths = init_fleet.default_paths(fleet_dir=args.fleet_dir)
    if args.undo:
        return _run_undo(paths, _undo_command(args))
    preset = _resolve_preset(args.preset)
    if preset is None:
        return 1
    if preset != "minimal":
        print(
            f"slimemold init: preset '{preset}' is not yet available; no files were changed.",
            file=sys.stderr,
        )
        return 1
    return _finish_minimal(args, paths)
