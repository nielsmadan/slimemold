import tomllib
from pathlib import Path

from slimemold.config import rule_source, rule_store
from slimemold.config.service_policy import ClockPolicy, name_list
from slimemold.config.sync import Settings
from slimemold.scheduler.schedule import parse_schedule

CONFIG = "recipients.toml"
KEY = "clock_recipients"
REPAIR = (
    "restore it with sync --rules-commit ID --overwrite-rules, "
    "after deleting it if it is a directory or a foreign link"
)


class Damaged(ValueError):
    pass


def parse(raw: bytes) -> frozenset[str]:
    data = tomllib.loads(raw.decode())
    names = name_list(data.get(KEY))
    if data.keys() != {KEY} or names is None:
        raise ValueError(f"expected only {KEY}, a nonempty list of agent names")
    return names


def load(path: Path) -> frozenset[str]:
    return parse(path.read_bytes())


def installed(config: Path) -> frozenset[str] | None:
    # None only when nothing is at the path: a damaged file raises.
    directory = config.absolute().parent
    try:
        (directory / CONFIG).lstat()
        raw = rule_store.installed_bytes(directory, CONFIG)
        if raw is None:
            raise ValueError("its link leads to no file")
        return parse(raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        detail = str(exc).removeprefix(f"{CONFIG}: ")
        raise Damaged(f"{CONFIG}: {detail}; {REPAIR}") from exc


def decided(names: frozenset[str] | None, settings: Settings) -> frozenset[str]:
    return settings.config_recipients if names is None else names


def listed(config: Path, settings: Settings) -> frozenset[str]:
    return decided(installed(config), settings)


def bound(names: frozenset[str] | None, policy: ClockPolicy) -> frozenset[str]:
    # The most a service run may contact: the administrator's list, else the installed one.
    if policy.administrator_list is not None:
        return policy.administrator_list
    if names is None:
        raise Damaged(
            f"{CONFIG}: missing, and the administrator's policy has no list; "
            "add rules/recipients.toml to the definitions and run sync --rules-commit ID, "
            "with --overwrite-rules if the installed file was deleted by hand"
        )
    return names


def ceiling(config: Path, policy: ClockPolicy) -> frozenset[str]:
    return bound(installed(config) if policy.administrator_list is None else None, policy)


def permitted(config: Path, settings: Settings, policy: ClockPolicy) -> frozenset[str]:
    names = installed(config)
    return decided(names, settings) & bound(names, policy)


def differences(names: frozenset[str], configured: frozenset[str]) -> str:
    sides = ((CONFIG, names - configured), ("the sync config", configured - names))
    return "; ".join(f"only in {side}: {', '.join(sorted(only))}" for side, only in sides if only)


def key_note(names: frozenset[str], configured: frozenset[str]) -> str | None:
    if configured == names:
        return f"{KEY} in the sync config is unused: {CONFIG} decides"
    if not configured:
        return None
    return (
        f"{KEY} in the sync config differs from {CONFIG}, which decides "
        f"({differences(names, configured)})"
    )


def missing_members(names: frozenset[str], settings: Settings) -> list[str]:
    members = settings.nudge.members if settings.nudge else ()
    return [member for member in members if member not in names]


def schedule_notes(schedule: Path | None, names: frozenset[str]) -> list[str]:
    if schedule is None:
        return []
    try:
        jobs, errors = parse_schedule(schedule.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        return [f"scheduled agents were not checked against {CONFIG}: {exc}"]
    found = [
        f"{agent} has a schedule but is missing from {CONFIG}, so the clock will not start it"
        for agent in sorted({job.agent for job in jobs} - names)
    ]
    if errors:
        found.append(f"not every scheduled agent was checked against {CONFIG}: {'; '.join(errors)}")
    return found


def notes(config: Path, settings: Settings) -> list[str]:
    try:
        names = installed(config)
    except Damaged as exc:
        return [f"{exc}. Until then the clock messages nobody"]
    if names is None:
        return []
    unused = key_note(names, settings.config_recipients)
    return [
        *([unused] if unused else []),
        *(
            f"{member} is in [nudge] members of the sync config but missing from {CONFIG}, "
            "so the nudge run fails"
            for member in missing_members(names, settings)
        ),
        *schedule_notes(settings.schedule_file, names),
    ]


def entry_notes(config: Path, settings: Settings, commit: str) -> list[str]:
    path = settings.bellhop_config
    try:
        names = listed(config, settings)
    except Damaged:
        return []
    try:
        defined = rule_source.agent_names(settings.agents_dir, commit)
        data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        entries = data.get("agents", {})
        if not isinstance(entries, dict):
            raise TypeError("agents: expected a table")
    except (OSError, TypeError, ValueError, RecursionError) as exc:
        return [f"agents on the recipient list were not checked for an entry in {path}: {exc}"]
    return [
        f"{agent} is defined and on the recipient list but has no entry in {path}, so the clock "
        "cannot start it: bring agents_dir up to this commit and run plain slimemold sync"
        for agent in sorted((names & defined) - entries.keys())
    ]
