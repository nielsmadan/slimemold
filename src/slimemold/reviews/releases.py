import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from slimemold.reviews.poll import Release, Snapshot, commit_id, slug
from slimemold.runtime.files import read_file, replace_file

NAME = "releases.json"
VERSION = 1
STORE_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class Known:
    tag: str
    commit: str | None
    published_at: int
    seen_at: int
    prerelease: bool = False


@dataclass(frozen=True)
class Entry:
    """`read_at` is the last save that had an answer, so it compares with `Store.saved_at`."""

    read_at: int
    releases: tuple[Known, ...] = ()

    @property
    def counted(self) -> tuple[Known, ...]:
        """The full releases, or the pre-releases of a repository that has nothing else."""
        return tuple(r for r in self.releases if not r.prerelease) or self.releases

    @property
    def newest(self) -> Known | None:
        return max(self.counted, key=lambda r: (r.published_at, r.tag), default=None)


@dataclass(frozen=True)
class Store:
    saved_at: int = 0
    repos: Mapping[str, Entry] = field(default_factory=dict)


def epoch(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp())


def entry(before: Entry | None, found: Sequence[Release], saved_at: int) -> Entry:
    earlier = {known.tag: known for known in before.releases} if before else {}
    counted = {known.tag for known in before.counted} if before else set()
    oldest = min((known.published_at for known in earlier.values()), default=None)

    def seen_at(release: Release, published: int) -> int:
        kept = earlier.get(release.tag)
        if kept is None:
            # Not new: the first look at a repository, or an old one the page now reaches again.
            old = before is None or (oldest is not None and published <= oldest)
            return published if old else saved_at
        promoted = kept.prerelease and not release.prerelease and kept.tag not in counted
        return saved_at if promoted else kept.seen_at

    def known(release: Release) -> Known:
        published = epoch(release.published)
        seen = seen_at(release, published)
        return Known(release.tag, release.commit, published, seen, release.prerelease)

    return Entry(saved_at, tuple(known(release) for release in found))


def refreshed(
    before: Store, slugs: Sequence[str], snapshots: Mapping[str, Snapshot], now: int
) -> Store:
    # Always later than the last save, so that a digest can tell which saves it has reported.
    saved_at = max(now, before.saved_at + 1)
    repos = {}
    for name in slugs:
        earlier = before.repos.get(name)
        snapshot = snapshots.get(name)
        if snapshot is not None and snapshot.releases is not None:
            repos[name] = entry(earlier, snapshot.releases, saved_at)
        elif earlier is not None:
            repos[name] = earlier
    return Store(saved_at, repos)


def _epoch(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("invalid time")
    return value


def _known(data: object) -> Known:
    if not isinstance(data, dict):
        raise TypeError("invalid release")
    tag, commit, prerelease = data["tag"], data["commit"], data["prerelease"]
    if (
        not isinstance(tag, str)
        or not tag
        or not (commit is None or commit_id(commit))
        or type(prerelease) is not bool
    ):
        raise ValueError("invalid release")
    return Known(tag, commit, _epoch(data["published_at"]), _epoch(data["seen_at"]), prerelease)


def decode(data: object) -> Store:
    if not isinstance(data, dict) or type(data["version"]) is not int or data["version"] != VERSION:
        raise ValueError("invalid release store")
    repos = {
        slug(name): Entry(_epoch(row["read_at"]), tuple(_known(r) for r in row["releases"]))
        for name, row in data["repos"].items()
    }
    return Store(_epoch(data["saved_at"]), repos)


def load(path: Path) -> Store | None:
    raw = read_file(path, STORE_BYTES)
    if raw is None:
        return None
    try:
        return decode(json.loads(raw))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError(f"{path}: unreadable record of releases") from None


def save(path: Path, store: Store) -> None:
    data = {
        "version": VERSION,
        "saved_at": store.saved_at,
        "repos": {
            name: {"read_at": e.read_at, "releases": [asdict(r) for r in e.releases]}
            for name, e in store.repos.items()
        },
    }
    replace_file(path, json.dumps(data, sort_keys=True) + "\n")
