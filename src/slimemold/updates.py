import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from slimemold.poll import Pull, Repo, Snapshot

NAME = "updates.toml"
PROTECTED = (".github/workflows/",)
MAINTAINER_PATH, MAJOR, NO_AUTO_MERGE, NO_CHECKS = (
    "maintainer path",
    "major",
    "no auto-merge",
    "no checks",
)


@dataclass(frozen=True)
class Settings:
    bots: tuple[str, ...]
    protected: tuple[str, ...] = PROTECTED


@dataclass(frozen=True)
class Leftover:
    repo: str
    number: int
    reason: str


def texts(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{key}: expected a list of texts")
    return tuple(value)


def parse_settings(data: dict[str, object]) -> Settings:
    if unknown := data.keys() - {"bots", "protected"}:
        raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
    bots = texts(data.get("bots"), "bots")
    if not bots:
        raise ValueError("bots: expected at least one login")
    return Settings(bots, texts(data.get("protected", list(PROTECTED)), "protected"))


def load_settings(path: Path) -> Settings | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        return parse_settings(tomllib.loads(text))
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def major(title: str) -> bool:
    found = re.search(r"\bfrom v?(\d+)\S* to v?(\d+)", title)
    return found is not None and found[1] != found[2]


def reason(settings: Settings, maintainer: str, pull: Pull) -> str | None:
    if pull.checks is None:
        return NO_CHECKS
    if pull.checks != "SUCCESS" or pull.auto_merge:
        return None
    theirs = pull.paths_cut or any(path.startswith(settings.protected) for path in pull.paths)
    if theirs or maintainer in pull.requested:
        return MAINTAINER_PATH
    return MAJOR if major(pull.title) else NO_AUTO_MERGE


def leftovers(
    settings: Settings, maintainer: str, repo: Repo, snapshot: Snapshot
) -> list[Leftover]:
    waiting = [
        (pull, reason(settings, maintainer, pull))
        for pull in snapshot.pulls
        if pull.author in settings.bots and not pull.draft
    ]
    return [Leftover(repo.slug, pull.number, why) for pull, why in waiting if why is not None]


def describe(item: Leftover) -> dict[str, object]:
    return {
        "event": "poll",
        "status": "preview",
        "kind": "update",
        "repo": item.repo,
        "number": item.number,
        "reason": item.reason,
        "to": [],
    }
