import http.client
import json
import re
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
      pageInfo { hasNextPage }
      nodes {
        number isDraft headRefOid mergeable
        author { login }
        reviewRequests(first: 20) {
          pageInfo { hasNextPage }
          nodes { requestedReviewer { ... on User { login } } }
        }
        latestReviews(first: 20) {
          pageInfo { hasNextPage }
          nodes { state author { login } commit { oid } }
        }
        commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } }
      }
    }
    merged: pullRequests(states: MERGED, first: 20, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { number mergedAt author { login } }
    }
  }
}
"""

CHECKS = ("SUCCESS", "FAILURE", "ERROR", "PENDING", "EXPECTED")
MERGEABLE = ("MERGEABLE", "CONFLICTING", "UNKNOWN")
Post = Callable[[bytes, str], bytes]


class Unreachable(RuntimeError):
    pass


class Unexpected(ValueError):
    pass


def token_for(slug: str, env: Mapping[str, str]) -> str:
    owner = "".join(c if c.isalnum() else "_" for c in slug.partition("/")[0]).upper()
    keys = (f"GH_TOKEN_{owner}", "GH_TOKEN")
    key = next((key for key in keys if env.get(key)), None)
    if key is None:
        raise ValueError(f"no GitHub token for {slug}: set {keys[0]} or {keys[1]}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", env[key]):
        raise ValueError(f"{key} does not hold a GitHub token")
    return env[key]


def post(body: bytes, token: str) -> bytes:
    headers = {"Authorization": f"bearer {token}", "User-Agent": "slimemold"}
    try:
        request = urllib.request.Request(URL, data=body, headers=headers)
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310
            return bytes(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            raise ValueError(f"GitHub refused the query with HTTP {exc.code}") from None
        raise Unreachable(f"GitHub answered HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise Unreachable(f"GitHub is unreachable: {type(exc).__name__}") from None
    except ValueError:
        # The standard library quotes a refused header, token included, in its message.
        raise ValueError("the request to GitHub could not be built") from None


def login(node: Mapping[str, object], key: str = "author") -> str:
    actor = node.get(key)
    return str(actor["login"]) if isinstance(actor, dict) and actor.get("login") else ""


def rollup(commit: Mapping[str, object]) -> str | None:
    state = commit["statusCheckRollup"]
    if state is None:
        return None
    value = state["state"]  # type: ignore[index]
    if value not in CHECKS:
        raise Unexpected("unknown check state")
    return str(value)


def chosen(value: object, known: tuple[str, ...]) -> str:
    if value not in known:
        raise Unexpected("unknown state")
    return str(value)


def whole(connection: Mapping[str, object]) -> bool:
    more = connection["pageInfo"]["hasNextPage"]  # type: ignore[index]
    if type(more) is not bool:
        raise TypeError("unknown page state")
    return not more


def pull(node: Mapping[str, object]) -> Pull:
    head = node["commits"]["nodes"][0]["commit"]  # type: ignore[index]
    requests, reviews = node["reviewRequests"], node["latestReviews"]
    if head["oid"] != node["headRefOid"]:
        raise Unexpected("checks are for another commit")
    return Pull(
        number=int(node["number"]),  # type: ignore[call-overload]
        author=login(node),
        draft=node["isDraft"] is True,
        head=str(node["headRefOid"]),
        checks=rollup(head),
        mergeable=chosen(node["mergeable"], MERGEABLE),
        requested=frozenset(
            name
            for request in requests["nodes"]  # type: ignore[index]
            if (name := login(request, "requestedReviewer"))
        ),
        reviews=tuple(
            Review(login(r), str(r["state"]), (r["commit"] or {}).get("oid"))
            for r in reviews["nodes"]  # type: ignore[index]
        ),
        complete=whole(requests) and whole(reviews),  # type: ignore[arg-type]
    )


def snapshot(reply: Mapping[str, object]) -> Snapshot:
    try:
        if reply.get("errors"):
            raise Unexpected("it carries errors, so nothing was read from it")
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
            truncated=not whole(repository["open"]),
        )
    except (KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, Unexpected) else type(exc).__name__
        raise ValueError(f"unexpected answer from GitHub: {reason}") from None


def fetch(slug: str, token: str, send: Post = post) -> Snapshot:
    owner, _, name = slug.partition("/")
    body = json.dumps({"query": QUERY, "variables": {"owner": owner, "name": name}}).encode()
    answer = send(body, token)
    try:
        reply = json.loads(answer)
    except ValueError:
        raise Unreachable("GitHub's answer is not JSON") from None
    return snapshot(reply)
