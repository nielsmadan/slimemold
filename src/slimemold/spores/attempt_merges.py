import json
import os
import re
import subprocess
from collections.abc import Collection
from time import monotonic

from slimemold.reviews.claims import parse
from slimemold.reviews.poll import Settings
from slimemold.spores.attempt_finish import PullRequests, Task
from slimemold.spores.attempt_pulls import check_scope

OBSERVATION_TIMEOUT = 30


def _scoped_pull(task: Task, settings: Settings, url: str) -> tuple[str, int]:
    slug, number = parse(url)
    if url != f"https://github.com/{slug.lower()}/pull/{number}":
        raise ValueError(f"{url}: use a canonical pull request URL")
    check_scope(settings, slug, task)
    return slug, number


def _merge_oid(raw: bytes, url: str, pull: tuple[str, int]) -> str:
    try:
        reply = json.loads(raw)
        if not isinstance(reply, dict) or not isinstance(observed := reply.get("url"), str):
            raise TypeError
        slug, number = parse(observed)
    except (TypeError, ValueError, RecursionError):
        raise ValueError(f"{url}: unreadable pull request observation from gh") from None
    if (slug.lower(), number) != pull:
        raise ValueError(f"{url}: GitHub returned a different pull request")
    if reply.get("state") != "MERGED":
        raise ValueError(f"{url}: GitHub has not confirmed the pull request merged")
    commit = reply.get("mergeCommit")
    oid = commit.get("oid") if isinstance(commit, dict) else None
    if not isinstance(oid, str) or not re.fullmatch(r"[a-f0-9]{40}", oid) or oid == "0" * 40:
        raise ValueError(f"{url}: no verified merge commit")
    return oid


def _read_merge(url: str, pull: tuple[str, int], timeout: float) -> str:
    slug, number = pull
    if timeout <= 0:
        raise ValueError(f"{url}: GitHub merge observation timed out")
    args = (
        "gh",
        "pr",
        "view",
        str(number),
        "--repo",
        f"github.com/{slug}",
        "--json",
        "url,state,mergeCommit",
    )
    try:
        result = subprocess.run(
            args,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"{url}: GitHub merge observation timed out") from None
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            f"{url}: gh could not read the pull request (exit {exc.returncode})"
        ) from None
    except OSError:
        raise ValueError(f"{url}: could not run gh; check that it is available on PATH") from None
    return _merge_oid(result.stdout, url, pull)


def observe_merged(task: Task, required: Collection[str], settings: Settings) -> PullRequests:
    urls = tuple(sorted(required))
    if not urls or len(set(urls)) != len(urls):
        raise ValueError("merge evidence requires a nonempty set of distinct pull requests")
    pulls = {url: _scoped_pull(task, settings, url) for url in urls}
    deadline = monotonic() + OBSERVATION_TIMEOUT
    commits = {url: _read_merge(url, pull, deadline - monotonic()) for url, pull in pulls.items()}
    return PullRequests(frozenset(pulls), commits)
