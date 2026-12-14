import json
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from slimemold.poll import Pull, Repo, Snapshot
from slimemold.sync import replace_file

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
    incomplete: bool = False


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


def reason(settings: Settings, maintainer: str, pull: Pull) -> tuple[str, bool] | None:
    if pull.checks is None:
        return NO_CHECKS, False
    if pull.checks != "SUCCESS" or pull.auto_merge:
        return None
    if maintainer in pull.requested or any(
        path.startswith(settings.protected) for path in pull.paths
    ):
        return MAINTAINER_PATH, False
    unseen = (pull.paths_cut and bool(settings.protected)) or pull.requested_cut
    return (MAJOR if major(pull.title) else NO_AUTO_MERGE), unseen


def leftovers(
    settings: Settings, maintainer: str, repo: Repo, snapshot: Snapshot
) -> list[Leftover]:
    waiting = [
        (pull, reason(settings, maintainer, pull))
        for pull in snapshot.pulls
        if pull.author in settings.bots and not pull.draft
    ]
    return [Leftover(repo.slug, pull.number, *why) for pull, why in waiting if why is not None]


def describe(item: Leftover) -> dict[str, object]:
    return {
        "event": "poll",
        "status": "preview",
        "kind": "update",
        "repo": item.repo,
        "number": item.number,
        "reason": item.reason,
        "incomplete": item.incomplete,
        "to": [],
    }


LIST = "updates.json"
VERSION = 1
REFRESH = 3600
Line = dict[str, object]


@dataclass(frozen=True)
class Listing:
    at: int
    repos: Mapping[str, tuple[Leftover, ...] | None]


def stale(listing: Listing | None, now: float) -> bool:
    return listing is None or now - listing.at >= REFRESH


def gather(
    settings: Settings,
    maintainer: str,
    repos: Sequence[Repo],
    read: Callable[[Repo], Snapshot],
    now: int,
) -> tuple[Listing, list[Line]]:
    found: dict[str, tuple[Leftover, ...] | None] = {}
    lines: list[Line] = []
    for repo in repos:
        try:
            found[repo.slug] = tuple(leftovers(settings, maintainer, repo, read(repo)))
        except (ValueError, OSError, RuntimeError) as exc:
            found[repo.slug] = None
            lines.append(
                {"event": "poll", "status": "updates-unread", "repo": repo.slug, "error": str(exc)}
            )
    return Listing(now, found), lines


def encode(listing: Listing) -> Line:
    return {
        "version": VERSION,
        "at": listing.at,
        "repos": {
            slug: None
            if waiting is None
            else [
                {"number": item.number, "reason": item.reason, "incomplete": item.incomplete}
                for item in waiting
            ]
            for slug, waiting in listing.repos.items()
        },
    }


def waiting_of(slug: str, value: object) -> tuple[Leftover, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise TypeError("unexpected list of updates")
    return tuple(
        Leftover(slug, int(item["number"]), str(item["reason"]), item["incomplete"] is True)
        for item in value
    )


def decode(data: object) -> Listing:
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise TypeError("unexpected version")
    at, repos = data["at"], data["repos"]
    if type(at) is not int or not isinstance(repos, dict):
        raise TypeError("unexpected shape")
    return Listing(at, {str(slug): waiting_of(str(slug), value) for slug, value in repos.items()})


def load(path: Path) -> Listing | None:
    try:
        return decode(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError):
        return None


def save(path: Path, listing: Listing) -> None:
    replace_file(path, json.dumps(encode(listing)))
