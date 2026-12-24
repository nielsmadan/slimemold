import tomllib
from pathlib import Path

from slimemold import rule_store
from slimemold.layout import valid_name
from slimemold.schedule import parse_schedule
from slimemold.service_policy import ClockPolicy
from slimemold.sync import Settings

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
    names = data.get(KEY)
    if (
        data.keys() != {KEY}
        or not isinstance(names, list)
        or not names
        or not all(isinstance(s, str) and valid_name(s) for s in names)
    ):
        raise ValueError(f"expected only {KEY}, a nonempty list of agent names")
    return frozenset(names)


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


def permitted(config: Path, settings: Settings, policy: ClockPolicy) -> frozenset[str]:
    return listed(config, settings) & policy.recipients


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
