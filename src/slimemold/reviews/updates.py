import json
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from slimemold.reviews.poll import Pull, Repo, Snapshot
from slimemold.runtime.files import replace_file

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
    notify: bool = False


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
    if unknown := data.keys() - {"bots", "protected", "notify"}:
        raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
    bots = texts(data.get("bots"), "bots")
    if not bots:
        raise ValueError("bots: expected at least one login")
    notify = data.get("notify", False)
    if type(notify) is not bool:
        raise ValueError("notify: expected a boolean")
    return Settings(bots, texts(data.get("protected", list(PROTECTED)), "protected"), notify)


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
VERSION = 2
REFRESH = 3600
REASONS = (MAINTAINER_PATH, MAJOR, NO_AUTO_MERGE, NO_CHECKS)
Line = dict[str, object]


@dataclass(frozen=True)
class Entry:
    at: int
    waiting: tuple[Leftover, ...] | None
    cut: bool = False


Listing = Mapping[str, Entry]


def due(listing: Listing, repos: Sequence[Repo], now: float) -> Repo | None:
    oldest = min(repos, key=lambda repo: listing[repo.slug].at if repo.slug in listing else 0)
    read = listing.get(oldest.slug)
    return oldest if read is None or now - read.at >= REFRESH else None


def entry(
    settings: Settings, maintainer: str, repo: Repo, read: Callable[[Repo], Snapshot], now: int
) -> tuple[Entry, Line | None, Snapshot | None]:
    try:
        snapshot = read(repo)
    except (ValueError, OSError, RuntimeError) as exc:
        line: Line = {
            "event": "poll",
            "status": "updates-unread",
            "repo": repo.slug,
            "error": str(exc),
        }
        return Entry(now, None), line, None
    found = tuple(leftovers(settings, maintainer, repo, snapshot))
    return Entry(now, found, snapshot.truncated), None, snapshot


def encode(listing: Listing, settings: Settings) -> Line:
    return {
        "version": VERSION,
        "bots": list(settings.bots),
        "protected": list(settings.protected),
        "repos": {
            slug: {
                "at": read.at,
                "cut": read.cut,
                "waiting": None
                if read.waiting is None
                else [
                    {"number": item.number, "reason": item.reason, "incomplete": item.incomplete}
                    for item in read.waiting
                ],
            }
            for slug, read in listing.items()
        },
    }


def leftover_of(slug: str, item: object) -> Leftover:
    if not isinstance(item, dict) or item.keys() != {"number", "reason", "incomplete"}:
        raise TypeError("unexpected update")
    number, reason, incomplete = item["number"], item["reason"], item["incomplete"]
    known = type(number) is int and 0 < number < 2**31 and reason in REASONS
    if not known or type(incomplete) is not bool:
        raise TypeError("unexpected update")
    return Leftover(slug, number, reason, incomplete)


def entry_of(slug: str, value: object) -> Entry:
    if not isinstance(value, dict) or value.keys() != {"at", "cut", "waiting"}:
        raise TypeError("unexpected repository")
    at, cut, waiting = value["at"], value["cut"], value["waiting"]
    listed = waiting is None or isinstance(waiting, list)
    if type(at) is not int or not 0 <= at < 2**40 or type(cut) is not bool or not listed:
        raise TypeError("unexpected repository")
    found = None if waiting is None else tuple(leftover_of(slug, item) for item in waiting)
    return Entry(at, found, cut)


def decode(data: object, settings: Settings) -> dict[str, Entry]:
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise TypeError("unexpected version")
    if (data.get("bots"), data.get("protected")) != (list(settings.bots), list(settings.protected)):
        raise ValueError("listed under other settings")
    repos = data.get("repos")
    if not isinstance(repos, dict) or not all(isinstance(slug, str) for slug in repos):
        raise TypeError("unexpected shape")
    return {slug: entry_of(slug, value) for slug, value in repos.items()}


def kept(path: Path, settings: Settings) -> dict[str, Entry]:
    try:
        stored = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        return decode(json.loads(stored.decode("utf-8")), settings)
    except (ValueError, TypeError):
        return {}


def load(path: Path, settings: Settings) -> dict[str, Entry]:
    try:
        return kept(path, settings)
    except OSError:
        return {}


def save(path: Path, listing: Listing, settings: Settings) -> None:
    replace_file(path, json.dumps(encode(listing, settings)))
