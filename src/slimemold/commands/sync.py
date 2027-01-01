import argparse
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from slimemold.commands import start as _start
from slimemold.commands.rules import skipped_rules, synchronize_rules
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import GONE_DIR, load_settings
from slimemold.config.sync import Settings as SyncSettings
from slimemold.diagnostics import (
    alert_copies,
)
from slimemold.providers import (
    provider_out,
    provider_plan,
)
from slimemold.spores import spore_levels


def add_sync(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    sync = commands.add_parser(
        "sync",
        help="replace the agents' start entries, prompt files and schedule",
        description=(
            "Replace the agents' start entries, their prompt files and the schedule (if one is "
            "configured) at once: the command writes the installed configuration, not a report "
            "of it. Removing an agent's definition takes away its start entry, and the prompt "
            "file sync wrote for it moves aside. There is no preview; the files change as soon "
            "as it runs. With --rules-commit, install only rules from that commit and leave the "
            "start entries, prompt files and schedule alone."
        ),
    )
    sync.add_argument(
        "--config",
        type=Path,
        default=config_home / "slimemold" / "config.toml",
        help="sync config to read",
    )
    sync.add_argument(
        "--rules-commit", metavar="OID", help="install only rules from this full local commit ID"
    )
    sync.add_argument(
        "--overwrite-rules", action="store_true", help="take repository versions over local edits"
    )


def run_sync(args: argparse.Namespace) -> int:
    try:
        settings = load_settings(args.config)
        if args.rules_commit is not None:
            for line in synchronize_rules(
                settings, args.config, args.rules_commit, overwrite=args.overwrite_rules
            ):
                print(line)
            warn_recipients(args.config, settings)
            warn(recipient_list.entry_notes(args.config, settings, args.rules_commit))
            return 0
        if args.overwrite_rules:
            raise ValueError("--overwrite-rules requires --rules-commit")
        notice = skipped_rules(settings, args.config)
        spore_levels.validate(settings, service_policy.account_home())
        synced = provider_out.sync_available(
            args.config, time.time, settle_managed=_start.switch_off_blocker
        )
    except (ValueError, OSError) as exc:
        print(f"slimemold sync: {exc}", file=sys.stderr)
        return 1
    if notice:
        print(notice)
    if synced.warning:
        print(synced.warning)
    names = [agent.name for agent in synced.agents]
    print(f"Synced {len(names)} agents: {', '.join(names)}")
    if synced.moved_prompts:
        joined = ", ".join(str(path) for path in synced.moved_prompts)
        folder = settings.prompt_dir / GONE_DIR
        print(f"Moved prompt files of gone agents to {folder}: {joined}")
    for path in synced.stayed_prompts:
        print(f"Could not move the prompt file of a gone agent: {path}")
    for line in provider_plan.sync_lines(
        synced.agents, synced.before, synced.after, synced.nightly
    ):
        print(line)
    if rowless := provider_out.rowless(settings.agents_dir, synced.agents):
        print(
            f"No single row of strengths.toml fits: {', '.join(rowless)}. They wait when their "
            "provider is out; name a row with `strength` in agent.toml."
        )
    warn_recipients(args.config, settings)
    return 0


def copy_notes(config: Path, settings: SyncSettings) -> list[str]:
    try:
        allowed = recipient_list.listed(config, settings)
    except recipient_list.Damaged:
        return []
    return alert_copies.notes(config.absolute().parent / alert_copies.CONFIG, allowed)


def warn_recipients(config: Path, settings: SyncSettings) -> None:
    warn([*recipient_list.notes(config, settings), *copy_notes(config, settings)])


def warn(notes: Sequence[str]) -> None:
    for note in notes:
        print(f"slimemold sync: warning: {note}", file=sys.stderr)
