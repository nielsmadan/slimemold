import fcntl
import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from slimemold.reviews.poll import Settings
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import valid_name

NAME = "claims.json"
LOCK = "claims.lock"
PULL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]{0,8})/?")
Claims = Mapping[str, Mapping[int, str]]


def parse(url: str) -> tuple[str, int]:
    found = PULL.fullmatch(url)
    if found is None:
        raise ValueError("expected https://github.com/<owner>/<repo>/pull/<number>")
    return found[1], int(found[2])


def load(path: Path) -> dict[str, dict[int, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    try:
        claims = {slug: {int(n): agent for n, agent in held.items()} for slug, held in data.items()}
    except (AttributeError, TypeError, ValueError):
        claims = None
    if claims is None or not all(
        isinstance(agent, str) and valid_name(agent) and number > 0
        for held in claims.values()
        for number, agent in held.items()
    ):
        raise ValueError(f"{path}: unreadable claims; nothing changed and the file left alone")
    return claims


def claimed(settings: Settings, claims: Claims, slug: str, number: int, agent: str) -> Claims:
    repo = next((repo for repo in settings.repos if repo.slug == slug), None)
    if repo is None:
        raise ValueError(f"{slug} is not a repository the poll watches")
    if repo.lead is not None:
        raise ValueError(f"pull requests in {slug} belong to {repo.lead}; nothing to claim")
    for known_slug, pulls in claims.items():
        holder = pulls.get(number)
        if known_slug.lower() == slug.lower() and holder not in (None, agent):
            raise ValueError(f"{slug}#{number} is already claimed by {holder}")
    return {**claims, slug: {**claims.get(slug, {}), number: agent}}


def save(path: Path, claims: Claims) -> None:
    text = {slug: {str(n): held[n] for n in sorted(held)} for slug, held in claims.items()}
    replace_file(path, json.dumps(text, sort_keys=True) + "\n", prefix=".claims-")


@contextmanager
def locked(directory: Path, *, wait: bool = True, name: str = LOCK) -> Iterator[None]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
