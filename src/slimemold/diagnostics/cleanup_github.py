import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import quote

from slimemold.diagnostics.cleanup_git import Keep, Worktree
from slimemold.reviews.github import (
    REST_URL,
    GetRest,
    Post,
    Unreachable,
    asking,
    get_rest,
    post,
    repository,
    token_for,
    whole,
)

PAGES = 20
BRANCH_QUERY = """
query($owner: String!, $name: String!, $branch: String!, $oid: GitObjectID!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    defaultBranchRef { name }
    object(oid: $oid) { ... on Commit { oid } }
    pullRequests(headRefName: $branch, states: [OPEN, MERGED, CLOSED], first: 100) {
      pageInfo { hasNextPage }
      nodes {
        number state headRefName headRefOid
        headRepository { nameWithOwner }
        mergeCommit { oid }
      }
    }
  }
}
"""
COMMIT_QUERY = """
query($owner: String!, $name: String!, $oid: GitObjectID!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    object(oid: $oid) { ... on Commit {
      oid
      associatedPullRequests(first: 100) {
        pageInfo { hasNextPage }
        nodes { number state mergeCommit { oid } }
      }
    } }
  }
}
"""
OPEN_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100) {
      pageInfo { hasNextPage endCursor }
      nodes { headRefOid }
    }
  }
}
"""
NEXT_OPEN_QUERY = OPEN_QUERY.replace("$name: String!)", "$name: String!, $after: String!)").replace(
    "first: 100)", "first: 100, after: $after)"
)
ON_DEFAULT = ("identical", "behind")

type Found = Mapping[str, object]
type Ask = Callable[[str, Mapping[str, str | int]], object]


@dataclass(frozen=True)
class Client:
    env: Mapping[str, str]
    send: Post = post
    get: GetRest = get_rest


@dataclass(frozen=True)
class Finished:
    number: int
    state: str


@dataclass(frozen=True)
class Pull:
    number: int
    state: str
    head: str
    source: str | None
    merge: str | None


@dataclass(frozen=True)
class Branch:
    name: str
    default: str
    commit: str | None
    pulls: tuple[Pull, ...]


def _mapping(value: object) -> Found:
    if not isinstance(value, dict):
        raise TypeError("expected an object")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise TypeError("expected text")
    return value


def _inner(value: object, key: str) -> str | None:
    return None if value is None else _text(_mapping(value)[key])


def _nodes(connection: object, *, all_pages: bool = True) -> list[Found]:
    found = _mapping(connection)
    if all_pages and not whole(found):
        raise ValueError("GitHub listed too many pull requests")
    nodes = found["nodes"]
    if not isinstance(nodes, list):
        raise TypeError("expected a list")
    return [_mapping(node) for node in nodes]


def _number(value: object) -> int:
    if type(value) is not int:
        raise TypeError("expected a number")
    return value


def _commit(value: object) -> str | None:
    oid = None if value is None else _mapping(value).get("oid")
    return oid if isinstance(oid, str) else None


def read_branch(found: Found, branch: str) -> Branch:
    pulls = tuple(
        Pull(
            _number(node["number"]),
            _text(node["state"]),
            _text(node["headRefOid"]),
            _inner(node["headRepository"], "nameWithOwner"),
            _inner(node["mergeCommit"], "oid"),
        )
        for node in _nodes(found["pullRequests"])
        if node["headRefName"] == branch
    )
    return Branch(
        _text(found["nameWithOwner"]),
        _text(_inner(found["defaultBranchRef"], "name")),
        _commit(found["object"]),
        pulls,
    )


def judge_branch(found: Branch, tree: Worktree) -> Finished:
    if tree.branch == found.default:
        raise Keep("default_branch")
    sources = {tree.source.lower()}
    if tree.source.lower() == tree.slug.lower():
        sources.add(found.name.lower())
    if opened := [pull for pull in found.pulls if pull.state == "OPEN"]:
        raise Keep("open_pull_request", f"#{opened[0].number}")
    ours = [
        pull
        for pull in found.pulls
        if pull.state in ("MERGED", "CLOSED") and (pull.source or "").lower() in sources
    ]
    if not ours:
        raise Keep("no_finished_pull_request")
    exact = [pull for pull in ours if pull.head == tree.head]
    if not exact:
        raise Keep("head_differs_from_pull_request", f"#{ours[-1].number}")
    merged = next((pull for pull in exact if pull.state == "MERGED"), None)
    if merged is not None:
        if found.commit != tree.head or merged.merge is None:
            raise Keep("merged_pr_commit_unverified", f"#{merged.number}")
        return Finished(merged.number, "MERGED")
    if found.commit != tree.head:
        raise Keep("closed_pr_commit_unverified", f"#{exact[0].number}")
    return Finished(exact[0].number, "CLOSED")


def read_commit(found: Found, head: str) -> tuple[str, int]:
    default = _text(_inner(found["defaultBranchRef"], "name"))
    if _commit(found["object"]) != head:
        raise Keep("detached_head_unverified", "GitHub does not know the commit")
    listed = _nodes(_mapping(found["object"])["associatedPullRequests"])
    if opened := [node for node in listed if node["state"] == "OPEN"]:
        raise Keep("open_pull_request", f"#{_number(opened[0]['number'])}")
    for node in listed:
        if node["state"] == "MERGED" and _inner(node["mergeCommit"], "oid") == head:
            return default, _number(node["number"])
    raise Keep("detached_head_unverified", "no merged pull request produced the commit")


def _open_page(found: Found) -> tuple[set[str], str | None]:
    connection = _mapping(found["pullRequests"])
    heads = {_text(node["headRefOid"]) for node in _nodes(connection, all_pages=False)}
    if whole(connection):
        return heads, None
    return heads, _text(_mapping(connection["pageInfo"])["endCursor"])


def _open_heads(ask: Ask) -> set[str]:
    heads: set[str] = set()
    cursor: str | None = None
    for _ in range(PAGES):
        reply = ask(OPEN_QUERY, {}) if cursor is None else ask(NEXT_OPEN_QUERY, {"after": cursor})
        page, cursor = repository(reply, _open_page)
        heads |= page
        if cursor is None:
            return heads
    raise ValueError("GitHub listed too many open pull requests")


def _finished(tree: Worktree, client: Client) -> Finished:
    token = token_for(tree.slug, client.env)
    ask = asking(tree.slug, token, client.send)
    if tree.branch is not None:
        branch = tree.branch
        reply = ask(BRANCH_QUERY, {"branch": branch, "oid": tree.head})
        return judge_branch(repository(reply, lambda found: read_branch(found, branch)), tree)
    default, number = repository(
        ask(COMMIT_QUERY, {"oid": tree.head}), lambda found: read_commit(found, tree.head)
    )
    if tree.head in _open_heads(ask):
        raise Keep("open_pull_request")
    base = quote(default, safe="")
    url = f"{REST_URL}/repos/{tree.slug}/compare/{base}...{tree.head}?per_page=1"
    if _mapping(json.loads(client.get(url, token))).get("status") not in ON_DEFAULT:
        raise Keep("detached_head_unverified", "the commit is not on the default branch")
    return Finished(number, "MERGED")


def finished(tree: Worktree, client: Client) -> Finished:
    try:
        return _finished(tree, client)
    except (Unreachable, ValueError, TypeError, KeyError) as exc:
        raise Keep("github_unavailable", str(exc)) from None
