import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping

from slimemold.poll import Merge, Pull, Review, Snapshot

URL = "https://api.github.com/graphql"
TIMEOUT = 10
QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { target { ... on Commit {
      oid
      statusCheckRollup { state }
      associatedPullRequests(first: 1) { nodes { number } }
    } } }
    open: pullRequests(states: OPEN, first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number isDraft headRefOid mergeable
        author { login }
        reviewRequests(first: 20) { nodes { requestedReviewer { ... on User { login } } } }
        latestReviews(first: 20) { nodes { state author { login } commit { oid } } }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
    merged: pullRequests(states: MERGED, first: 20, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { number mergedAt author { login } }
    }
  }
}
"""

Post = Callable[[bytes, str], bytes]


class Unreachable(RuntimeError):
    pass


def token_for(slug: str, env: Mapping[str, str]) -> str:
    owner = "".join(c if c.isalnum() else "_" for c in slug.partition("/")[0]).upper()
    keys = (f"GH_TOKEN_{owner}", "GH_TOKEN")
    token = next((env[key] for key in keys if env.get(key)), None)
    if token is None:
        raise ValueError(f"no GitHub token for {slug}: set {keys[0]} or {keys[1]}")
    return token


def post(body: bytes, token: str) -> bytes:
    request = urllib.request.Request(
        URL,
        data=body,
        headers={"Authorization": f"bearer {token}", "User-Agent": "slimemold"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310
            return bytes(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            raise ValueError(f"GitHub refused the query with HTTP {exc.code}") from None
        raise Unreachable(f"GitHub answered HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError) as exc:
        raise Unreachable(f"GitHub is unreachable: {type(exc).__name__}") from None


def login(node: Mapping[str, object], key: str = "author") -> str:
    actor = node.get(key)
    return str(actor["login"]) if isinstance(actor, dict) and actor.get("login") else ""


def rollup(commit: Mapping[str, object]) -> str | None:
    state = commit["statusCheckRollup"]
    return None if state is None else str(state["state"])  # type: ignore[index]


def pull(node: Mapping[str, object]) -> Pull:
    commits = node["commits"]["nodes"]  # type: ignore[index]
    return Pull(
        number=int(node["number"]),  # type: ignore[call-overload]
        author=login(node),
        draft=node["isDraft"] is True,
        head=str(node["headRefOid"]),
        checks=rollup(commits[0]["commit"]) if commits else None,
        mergeable=str(node["mergeable"]),
        requested=frozenset(
            name
            for request in node["reviewRequests"]["nodes"]  # type: ignore[index]
            if (name := login(request, "requestedReviewer"))
        ),
        reviews=tuple(
            Review(login(r), str(r["state"]), (r["commit"] or {}).get("oid"))
            for r in node["latestReviews"]["nodes"]  # type: ignore[index]
        ),
    )


def snapshot(reply: Mapping[str, object]) -> Snapshot:
    try:
        repository = reply["data"]["repository"]  # type: ignore[index]
        head = repository["defaultBranchRef"]["target"]
        produced = head["associatedPullRequests"]["nodes"]
        return Snapshot(
            main=str(head["oid"]),
            main_checks=rollup(head),
            main_pull=int(produced[0]["number"]) if produced else None,
            pulls=tuple(pull(node) for node in repository["open"]["nodes"]),
            merges=tuple(
                Merge(int(node["number"]), login(node), str(node["mergedAt"]))
                for node in repository["merged"]["nodes"]
            ),
        )
    except (KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
        raise ValueError(f"unexpected answer from GitHub: {type(exc).__name__}") from None


def fetch(slug: str, token: str, send: Post = post) -> Snapshot:
    owner, _, name = slug.partition("/")
    body = json.dumps({"query": QUERY, "variables": {"owner": owner, "name": name}}).encode()
    answer = send(body, token)
    try:
        reply = json.loads(answer)
    except ValueError:
        raise Unreachable("GitHub's answer is not JSON") from None
    return snapshot(reply)
