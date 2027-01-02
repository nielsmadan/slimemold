import http
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial

from slimemold.reviews.poll import (
    FAILED,
    PASSED,
    UNFINISHED,
    UNREAD,
    WITHHELD,
    Actor,
    Checks,
    Closed,
    Commit,
    CommitStatus,
    Listed,
    Merge,
    Pull,
    ReadDeadline,
    Release,
    Review,
    Snapshot,
    branch_name,
    commit_id,
    judged_without,
)

URL = "https://api.github.com/graphql"
TIMEOUT = 10
MAX_REPLY_BYTES = 16 * 1024 * 1024
QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name target { ... on Commit {
      oid
      statusCheckRollup { state }
      checkSuites(first: 20) { nodes { ...Suite } }
      associatedPullRequests(first: 1) { nodes { number } }
    } } }
    open: pullRequests(states: OPEN, first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage }
      nodes {
        number isDraft headRefOid mergeable
        author { login }
        autoMergeRequest { enabledAt }
        reviewRequests(first: 20) {
          pageInfo { hasNextPage }
          nodes { requestedReviewer { ... on User { login } } }
        }
        latestReviews(first: 20) {
          pageInfo { hasNextPage }
          nodes { state author { login } commit { oid } }
        }
        commits(last: 1) { nodes { commit {
          oid statusCheckRollup { state } checkSuites(first: 20) { nodes { ...Suite } }
        } } }
      }
    }
    merged: pullRequests(states: MERGED, first: 20, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { number mergedAt updatedAt author { login } }
    }
  }
}
fragment Suite on CheckSuite { status conclusion branch { prefix } workflowRun { event } }
"""
UPDATE_FIELDS = """
        title
        files(first: 100) {
          pageInfo { hasNextPage }
          nodes { path }
        }"""
UPDATES_QUERY = QUERY.replace(
    "        author { login }\n", f"        author {{ login }}{UPDATE_FIELDS}\n", 1
)
NOTIFY_QUERY = UPDATES_QUERY.replace("        title", "        createdAt baseRefName title")
RECENT_COMMITS_LIMIT = 100
RECENT_COMMITS = f"""        recentCommits: commits(last: {RECENT_COMMITS_LIMIT}) {{
          pageInfo {{ hasPreviousPage }}
          nodes {{ commit {{
            oid committedViaWeb
            author {{ name email user {{ login }} }}
            committer {{ name email user {{ login }} }}
          }} }}
        }}
"""
HEAD_COMMIT_END = (
    "        commits(last: 1) { nodes { commit {\n"
    "          oid statusCheckRollup { state } checkSuites(first: 20) { nodes { ...Suite } }\n"
    "        } } }\n"
)


def with_commits(query: str) -> str:
    return query.replace(HEAD_COMMIT_END, HEAD_COMMIT_END + RECENT_COMMITS, 1)


EARLIER = """
query($owner: String!, $name: String!, $after: String!) {
  repository(owner: $owner, name: $name) {
    merged: pullRequests(
      states: MERGED, first: 50, after: $after, orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes { number mergedAt updatedAt author { login } }
    }
  }
}
"""
PAGES = 20
OPEN_NODE = "        number isDraft headRefOid mergeable\n"
MERGED_NODE = "nodes { number mergedAt updatedAt author { login } }"
LISTED_MERGED = (
    "nodes { number body mergedAt updatedAt author { login } "
    "title createdAt closedAt headRefOid mergedBy { login } }"
)
CLOSED_FIRST = 30
CLOSED = f"""    closed: pullRequests(states: CLOSED, first: {CLOSED_FIRST}, \
orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      pageInfo {{ hasNextPage }}
      nodes {{
        number title body createdAt updatedAt closedAt headRefOid author {{ login }}
        timelineItems(last: 5, itemTypes: [CLOSED_EVENT, ISSUE_COMMENT]) {{
          nodes {{
            __typename
            ... on ClosedEvent {{ actor {{ login }} }}
            ... on IssueComment {{ bodyText }}
          }}
        }}
      }}
    }}
"""
RELEASES_FIRST = 20
RELEASES = f"""    releases(first: {RELEASES_FIRST}, orderBy: {{field: CREATED_AT, direction: DESC}}) {{
      nodes {{ tagName publishedAt isDraft isPrerelease tagCommit {{ oid }} }}
    }}
"""

CHECKS_PAGE = """
fragment Checks on Commit {
  oid
  status { contexts { context description state } }
  statusCheckRollup { contexts {
    checkRunCount statusContextCount checkRunCountsByState { state count }
  } }
  checkSuites(first: 20) { nodes {
    branch { prefix }
    workflowRun { event }
    checkRuns(first: 50, filterBy: {checkType: LATEST}) { totalCount nodes { status conclusion } }
  } }
}
"""
SUITES_PAGE = 20
CHECKS = ("SUCCESS", "FAILURE", "ERROR", "PENDING", "EXPECTED")
OWN_EVENTS = ("push", "pull_request")
TAGS = "refs/tags/"
KNOWN = (*PASSED, *UNFINISHED)
MERGEABLE = ("MERGEABLE", "CONFLICTING", "UNKNOWN")
Post = Callable[[bytes, str], bytes]


class Unreachable(RuntimeError):
    pass


class Answered(Unreachable):
    pass


class Unexpected(ValueError):
    pass


class ReleasesUnread(ValueError):
    pass


class NoSuchPull(LookupError):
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


def post(body: bytes, token: str, *, timeout: float = TIMEOUT) -> bytes:
    headers = {"Authorization": f"bearer {token}", "User-Agent": "slimemold"}
    try:
        request = urllib.request.Request(URL, data=body, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            reply = bytes(response.read(MAX_REPLY_BYTES + 1))
            if len(reply) > MAX_REPLY_BYTES:
                raise Unreachable("GitHub reply exceeds 16 MiB")
            if getattr(response, "length", None):
                raise http.client.IncompleteRead(reply)
            return reply
    except urllib.error.HTTPError as exc:
        with suppress(Exception):
            exc.close()
        if exc.code in (401, 403, 404):
            raise ValueError(f"GitHub refused the query with HTTP {exc.code}") from None
        raise Answered(f"GitHub answered HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise Unreachable(f"GitHub is unreachable: {type(exc).__name__}") from None
    except ValueError:
        # The standard library quotes a refused header, token included, in its message.
        raise ValueError("the request to GitHub could not be built") from None


def login(node: Mapping[str, object], key: str = "author") -> str:
    actor = node.get(key)
    return str(actor["login"]) if isinstance(actor, dict) and actor.get("login") else ""


def author_bot(node: Mapping[str, object], key: str = "author") -> str | None:
    actor = node.get(key)
    if (
        isinstance(actor, dict)
        and actor.get("__typename") == "Bot"
        and isinstance(actor.get("login"), str)
        and actor["login"]
    ):
        return str(actor["login"])
    return None


def unstartable(commit: Mapping[str, object]) -> bool:
    connection = commit["checkSuites"]
    suites = (None if connection is None else connection["nodes"]) or ()  # type: ignore[index]
    return any(
        suite is not None
        and (suite["status"], suite["conclusion"]) == ("COMPLETED", "STARTUP_FAILURE")
        and own_workflow(suite)
        for suite in suites
    )


def from_a_tag_push(suite: Mapping[str, object]) -> bool:
    # GitHub leaves some events, such as workflow_dispatch, out of a commit's checks.
    branch, run = suite.get("branch"), suite["workflowRun"]
    return (
        isinstance(branch, dict)
        and branch["prefix"] == TAGS
        and isinstance(run, dict)
        and run["event"] == "push"
    )


def own_workflow(suite: Mapping[str, object]) -> bool:
    run = suite["workflowRun"]
    return isinstance(run, dict) and run["event"] in OWN_EVENTS and not from_a_tag_push(suite)


class Unreadable:
    pass


UNREADABLE = Unreadable()


def rollup(commit: Mapping[str, object]) -> str | None:
    state = commit["statusCheckRollup"]
    if state is not None and state is not UNREADABLE and state["state"] not in CHECKS:  # type: ignore[index]
        raise Unexpected("unknown check state")
    if unstartable(commit):
        return "FAILURE"
    if state is UNREADABLE:
        return WITHHELD
    return None if state is None else str(state["state"])  # type: ignore[index]


@dataclass(frozen=True)
class Red:
    state: str
    suite_running: bool
    suites_cut: bool


def red_commits(found: Mapping[str, object]) -> dict[str, Red]:
    """The commits whose overall state is a failure that a closer look could explain."""
    target = found["defaultBranchRef"]["target"]  # type: ignore[index]
    heads = (node["commits"]["nodes"][0]["commit"] for node in found["open"]["nodes"])  # type: ignore[index]
    red = {}
    for commit in (target, *heads):
        rolled = commit["statusCheckRollup"]
        if rolled is None or rolled is UNREADABLE or rolled["state"] not in FAILED:
            continue
        if unstartable(commit):
            continue
        connection = commit["checkSuites"]
        nodes = (None if connection is None else connection["nodes"]) or ()
        red[str(commit["oid"])] = Red(
            rolled["state"],
            any(
                suite is not None and suite["status"] != "COMPLETED" and own_workflow(suite)
                for suite in nodes
            ),
            len(nodes) >= SUITES_PAGE,
        )
    return red


def checks_query(count: int) -> str:
    variables = "".join(f", $c{i}: GitObjectID!" for i in range(count))
    commits = "\n".join(f"    c{i}: object(oid: $c{i}) {{ ...Checks }}" for i in range(count))
    return f"""
query($owner: String!, $name: String!{variables}) {{
  repository(owner: $owner, name: $name) {{
{commits}
  }}
}}{CHECKS_PAGE}"""


def tag_runs(commit: Mapping[str, object]) -> Counter[str]:
    connection = commit.get("checkSuites")
    suites = (None if connection is None else connection["nodes"]) or ()  # type: ignore[index]
    found: Counter[str] = Counter()
    for suite in suites:
        if suite is None or not from_a_tag_push(suite):
            continue
        runs = suite["checkRuns"]
        if len(runs["nodes"]) != runs["totalCount"]:
            raise Unexpected("the list of checks is cut off")
        found.update(str(run["conclusion"] or run["status"]) for run in runs["nodes"])
    return found


def commit_checks(commit: Mapping[str, object], oid: str, red: Red) -> Checks:
    if commit["oid"] != oid:
        raise Unexpected("statuses are for another commit")
    status = commit["status"]
    statuses = tuple(
        (CommitStatus(str(c["context"]), c["description"] or ""), str(c["state"]))
        for c in (() if status is None else status["contexts"])  # type: ignore[index]
    )
    counted = commit["statusCheckRollup"]["contexts"]  # type: ignore[index]
    runs = {str(n["state"]): n["count"] for n in counted["checkRunCountsByState"]}
    if (
        red.suites_cut
        or len(statuses) != counted["statusContextCount"]
        or sum(runs.values()) != counted["checkRunCount"]
    ):
        raise Unexpected("the list of checks is cut off")
    tagged = tag_runs(commit)
    if any(count > runs.get(state, 0) for state, count in tagged.items()):
        raise Unexpected("a tag has checks that the commit does not count")
    own = {state: count - tagged[state] for state, count in runs.items()}
    return Checks(statuses, own, red.suite_running, any(state not in KNOWN for state in tagged))


def leave_out(
    found: Snapshot,
    ignored: CommitStatus | None,
    red: Mapping[str, Red],
    ask: "Ask",
    expired: Callable[[], bool] = lambda: False,
) -> Snapshot:
    """Judge the red commits again without the `ignored` status and the runs of tags. Those not
    asked about for lack of time are unread; a question that fails leaves them red."""
    if not red:
        return found

    def kept(reason: str) -> Snapshot:
        return replace(found, status_unread=(reason,) * len(red))

    if expired():
        return replace(
            kept("out of time"),
            main_checks=UNREAD if found.main in red else found.main_checks,
            pulls=tuple(replace(p, checks=UNREAD) if p.head in red else p for p in found.pulls),
        )
    try:
        answer = repository(
            ask(checks_query(len(red)), {f"c{i}": oid for i, oid in enumerate(red)}),
            lambda data: data,
        )
    except (ValueError, Unreachable) as exc:
        return kept(str(exc))
    judged: dict[str, str | None] = {}
    unread = []
    for i, (oid, commit) in enumerate(red.items()):
        try:
            checks = commit_checks(answer[f"c{i}"], oid, commit)  # type: ignore[arg-type]
            judged[oid] = judged_without(ignored, commit.state, checks)
        except Unexpected as exc:
            unread.append(f"unexpected answer from GitHub: {exc}")
        except (KeyError, TypeError, IndexError, AttributeError) as exc:
            unread.append(f"unexpected answer from GitHub: {type(exc).__name__}")
    return replace(
        found,
        main_checks=judged.get(found.main, found.main_checks),
        pulls=tuple(replace(p, checks=judged.get(p.head, p.checks)) for p in found.pulls),
        status_unread=tuple(unread),
    )


def chosen(value: object, known: tuple[str, ...]) -> str:
    if value not in known:
        raise Unexpected("unknown state")
    return str(value)


def whole(connection: Mapping[str, object]) -> bool:
    more = connection["pageInfo"]["hasNextPage"]  # type: ignore[index]
    if type(more) is not bool:
        raise TypeError("unknown page state")
    return not more


@dataclass(frozen=True)
class Level:
    label: str | None
    listing: bool
    releases: bool = False


PLAIN = Level(None, False)


def widened(query: str, level: Level) -> str:
    if level.listing:
        open_fields = OPEN_NODE.replace("\n", " title body createdAt updatedAt\n")
        listed = query.replace(OPEN_NODE, open_fields).replace(MERGED_NODE, LISTED_MERGED)
        first = "    merged: pullRequests(states: MERGED"
        more = CLOSED + RELEASES if level.releases else CLOSED
        query = listed.replace(first, more + first)
        return query if level.label else query.replace(" body ", " ")
    return query


def moment(value: object) -> str:
    if not isinstance(value, str) or datetime.fromisoformat(value).tzinfo is None:
        raise Unexpected("invalid time")
    return value


def text(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise Unexpected("invalid text")
    return value


def listed(node: Mapping[str, object]) -> Listed:
    title = node["title"]
    if not isinstance(title, str):
        raise Unexpected("invalid title")
    return Listed(
        title=title,
        body=text(node.get("body")),
        created=moment(node["createdAt"]),
        updated=moment(node["updatedAt"]),
    )


def finished(node: Mapping[str, object]) -> Listed:
    head = node.get("headRefOid")
    return replace(
        listed(node),
        head=head if isinstance(head, str) and commit_id(head) else None,
        closed=moment(node["closedAt"]),
    )


def closing(node: Mapping[str, object]) -> Closed:
    items = node["timelineItems"]["nodes"]  # type: ignore[index]
    events = [item for item in items if isinstance(item, dict)]
    closers = [login(e, "actor") for e in events if e.get("__typename") == "ClosedEvent"]
    comments = [e.get("bodyText") for e in events if e.get("__typename") == "IssueComment"]
    return Closed(
        int(node["number"]),  # type: ignore[call-overload]
        login(node),
        replace(
            finished(node),
            closed_by=(closers[-1] or None) if closers else None,
            comment=text(comments[-1]) if comments else None,
        ),
    )


def actor(node: object) -> Actor:
    if node is None:
        return Actor("", "")
    if not isinstance(node, dict):
        raise Unexpected("invalid commit actor")
    name, email = node.get("name"), node.get("email")
    if (name is not None and not isinstance(name, str)) or (
        email is not None and not isinstance(email, str)
    ):
        raise Unexpected("invalid commit actor")
    user_node = node.get("user")
    if user_node is None:
        user = None
    elif isinstance(user_node, dict) and isinstance(user_node.get("login"), str):
        user = user_node["login"] or None
    else:
        raise Unexpected("invalid commit actor user")
    return Actor(name or "", email or "", user)


def recent_commits(node: Mapping[str, object]) -> tuple[tuple[Commit, ...], bool]:
    connection: Mapping[str, object] = node["recentCommits"]  # type: ignore[assignment]
    more = connection["pageInfo"]["hasPreviousPage"]  # type: ignore[index]
    if type(more) is not bool:
        raise TypeError("unknown page state")
    nodes: list[Mapping[str, object]] = connection["nodes"]  # type: ignore[assignment]
    found: list[Commit] = []
    for item in nodes:
        commit: Mapping[str, object] = item["commit"]  # type: ignore[assignment]
        via_web = commit["committedViaWeb"]
        if type(via_web) is not bool:
            raise Unexpected("invalid web commit flag")
        found.append(
            Commit(
                oid=str(commit["oid"]),
                author=actor(commit.get("author")),
                committer=actor(commit.get("committer")),
                via_web=via_web,
            )
        )
    return tuple(found), more


def pull(
    node: Mapping[str, object],
    updates: bool = False,
    notify: bool = False,
    *,
    listing: bool = False,
    commits: bool = False,
) -> Pull:
    head = node["commits"]["nodes"][0]["commit"]  # type: ignore[index]
    requests, reviews = node["reviewRequests"], node["latestReviews"]
    if head["oid"] != node["headRefOid"]:
        raise Unexpected("checks are for another commit")
    commit_list, commits_cut = recent_commits(node) if commits else ((), False)
    extra = (
        update_fields(node, notify)
        if updates
        else {"auto_merge": node.get("autoMergeRequest") is not None}
    )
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
        requested_cut=not whole(requests),  # type: ignore[arg-type]
        listed=listed(node) if listing else None,
        commits=commit_list,
        commits_cut=commits_cut,
        **extra,
    )


def update_fields(node: Mapping[str, object], notify: bool) -> dict[str, object]:
    files: Mapping[str, object] | None = node["files"]  # type: ignore[assignment]
    at = None
    if notify:
        created = node["createdAt"]
        if not isinstance(created, str) or (at := datetime.fromisoformat(created)).tzinfo is None:
            raise Unexpected("invalid creation time")
    return {
        "created": at.timestamp() if at else None,
        "base": branch_name(node.get("baseRefName")),
        "title": str(node["title"]),
        "auto_merge": node["autoMergeRequest"] is not None,
        "paths": tuple(str(f["path"]) for f in files["nodes"]) if files else (),  # type: ignore[attr-defined]
        "paths_cut": files is None or not whole(files),
    }


def merged(
    connection: Mapping[str, object], level: Level = PLAIN
) -> tuple[tuple[Merge, ...], str, str | None]:
    nodes: list[Mapping[str, object]] = connection["nodes"]  # type: ignore[assignment]
    cursor = None if whole(connection) else str(connection["pageInfo"]["endCursor"])  # type: ignore[index]
    return (
        tuple(
            Merge(
                int(n["number"]),  # type: ignore[call-overload]
                login(n),
                moment(n["mergedAt"]) if level.listing else str(n["mergedAt"]),
                replace(finished(n), merged_by=login(n, "mergedBy") or None)
                if level.listing
                else None,
            )
            for n in nodes
        ),
        min((str(n["updatedAt"]) for n in nodes), default=""),
        cursor,
    )


def suites_withheld(error: object) -> bool:
    return (
        isinstance(error, dict)
        and error.get("type") == "FORBIDDEN"
        and isinstance(error.get("path"), list)
        and "checkSuites" in error["path"]
    )


def rollup_withheld(error: object) -> tuple[object, ...] | None:
    if not isinstance(error, dict) or error.get("type") != "FORBIDDEN":
        return None
    match error.get("path"):
        case ["repository", "defaultBranchRef", "target", "statusCheckRollup"] as path:
            return tuple(path)
        case [
            "repository",
            "open",
            "nodes",
            int(index),
            "commits",
            "nodes",
            int(first),
            "commit",
            "statusCheckRollup",
        ] as path if type(index) is int and index >= 0 and type(first) is int and first == 0:
            return tuple(path)
    return None


def with_withheld(data: object, withheld: set[tuple[object, ...]]) -> object:
    marked = deepcopy(data)
    for path in withheld:
        holder = marked
        for key in path[1:-1]:
            holder = holder[key]  # type: ignore[index]
        if holder[path[-1]] is not None:  # type: ignore[index]
            raise Unexpected("a withheld check state came with a value")
        holder[path[-1]] = UNREADABLE  # type: ignore[index]
    return marked


def repository[T](reply: object, read: Callable[[Mapping[str, object]], T]) -> T:
    try:
        errors = [e for e in reply.get("errors") or () if not suites_withheld(e)]  # type: ignore[attr-defined]
        withheld = {rollup_withheld(error) for error in errors}
        if None in withheld:
            raise Unexpected("it carries errors, so nothing was read from it")
        data = reply["data"]["repository"]  # type: ignore[index]
        return read(with_withheld(data, withheld) if withheld else data)  # type: ignore[arg-type]
    except (KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, Unexpected) else type(exc).__name__
        raise ValueError(f"unexpected answer from GitHub: {reason}") from None


def closed_page(found: Mapping[str, object]) -> tuple[tuple[Closed, ...], str | None]:
    connection: Mapping[str, object] = found["closed"]  # type: ignore[assignment]
    nodes: list[Mapping[str, object]] = connection["nodes"]  # type: ignore[assignment]
    gone = tuple(closing(node) for node in nodes)
    oldest = min((item.listed.updated for item in gone), default=None)
    return gone, None if whole(connection) else oldest


def releases(found: Mapping[str, object]) -> tuple[Release, ...] | None:
    """The published releases and pre-releases, or `None` if the answer does not say."""
    try:
        nodes: list[Mapping[str, object]] = found["releases"]["nodes"]  # type: ignore[index]
        return tuple(
            Release(
                release_tag(n["tagName"]),
                tagged_commit(n),
                moment(n["publishedAt"]),
                n["isPrerelease"] is True,
            )
            for n in nodes
            if n["isDraft"] is False
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def release_tag(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Unexpected("invalid release tag")
    return value


def tagged_commit(node: Mapping[str, object]) -> str | None:
    commit = node["tagCommit"]
    oid = commit.get("oid") if isinstance(commit, dict) else None
    return oid if isinstance(oid, str) and commit_id(oid) else None


def first_page(
    found: Mapping[str, object],
    updates: bool = False,
    notify: bool = False,
    level: Level = PLAIN,
    *,
    commits: bool = False,
) -> tuple[Snapshot, str, str | None]:
    head = found["defaultBranchRef"]["target"]  # type: ignore[index]
    produced = head["associatedPullRequests"]["nodes"]
    merges, oldest, cursor = merged(found["merged"], level)  # type: ignore[arg-type]
    gone, closed_cut_at = closed_page(found) if level.listing else ((), None)
    snapshot = Snapshot(
        main=str(head["oid"]),
        branch=branch_name(found["defaultBranchRef"].get("name")),  # type: ignore[attr-defined]
        main_checks=rollup(head),
        main_pull=int(produced[0]["number"]) if produced else None,
        pulls=tuple(
            pull(node, updates, notify, listing=level.listing, commits=commits)
            for node in found["open"]["nodes"]  # type: ignore[index]
        ),
        merges=merges,
        truncated=not whole(found["open"]),  # type: ignore[arg-type]
        has_listing=level.listing,
        closed=gone,
        closed_cut_at=closed_cut_at,
        releases=releases(found) if level.releases else None,
    )
    return snapshot, oldest, cursor


Ask = Callable[[str, Mapping[str, str | int]], object]


def asking(slug: str, token: str, send: Post) -> Ask:
    owner, _, name = slug.partition("/")

    def ask(query: str, more: Mapping[str, str | int]) -> object:
        variables = {"owner": owner, "name": name, **more}
        answer = send(json.dumps({"query": query, "variables": variables}).encode(), token)
        try:
            return json.loads(answer)
        except ValueError:
            raise Unreachable("GitHub's answer is not JSON") from None

    return ask


def optional_bodies(reply: object) -> object:
    if not isinstance(reply, dict) or not (errors := reply.get("errors")):
        return reply
    if not isinstance(errors, list):
        return reply
    remaining = []
    for error in errors:
        path = error.get("path") if isinstance(error, dict) else None
        match path:
            case [
                "repository",
                "open" | "merged" | "closed" as kind,
                "nodes",
                int(index),
                "body",
            ] if type(index) is int and index >= 0:
                pass
            case _:
                remaining.append(error)
                continue
        try:
            if reply["data"]["repository"][kind]["nodes"][index].get("body") is not None:
                return reply
        except (KeyError, IndexError, TypeError, AttributeError):
            return reply
    return {**reply, "errors": remaining}


def without_release_faults(reply: object) -> object:
    errors = reply.get("errors") if isinstance(reply, dict) else None
    for error in errors if isinstance(errors, list) else ():
        match error.get("path") if isinstance(error, dict) else None:
            case ["repository", "releases", *_]:
                raise ReleasesUnread("GitHub did not answer about the releases")
    return reply


def fetch(  # noqa: PLR0913
    slug: str,
    token: str,
    send: Post = post,
    since: str | None = None,
    expired: Callable[[], bool] = lambda: False,
    *,
    label: str | None = None,
    listing: bool = False,
    ignored: CommitStatus | None = None,
    commits: bool = False,
) -> Snapshot:
    ask = asking(slug, token, send)
    levels = (
        *([Level(label, True, True), Level(label, True)] if listing else []),
        Level(None, False),
    )
    at = 0

    def page[T](
        query: str,
        variables: dict[str, str | int],
        parse: Callable[[Level, Mapping[str, object]], T],
    ) -> T:
        nonlocal at
        while at < len(levels) - 1:
            try:
                return repository(
                    optional_bodies(
                        without_release_faults(ask(widened(query, levels[at]), variables))
                    ),
                    partial(parse, levels[at]),
                )
            except (ValueError, Unreachable) as exc:
                outage = (
                    isinstance(exc, Unreachable)
                    and not isinstance(exc, Answered)
                    and levels[at].listing
                )
                if outage:
                    raise
                if expired():
                    raise ReadDeadline from None
                at += 1 if isinstance(exc, ReleasesUnread) else len(levels) - 1 - at
        return repository(ask(query, variables), partial(parse, levels[at]))

    (found, oldest, cursor), red = page(
        with_commits(QUERY) if commits else QUERY,
        {},
        lambda level, data: (first_page(data, level=level, commits=commits), red_commits(data)),
    )
    found = leave_out(found, ignored, red, ask, expired)
    merges = found.merges
    for _ in range(PAGES):
        if since is None or cursor is None or oldest <= since or expired():
            break
        try:
            earlier_merges, oldest, cursor = page(
                EARLIER,
                {"after": cursor},
                lambda level, earlier: merged(earlier["merged"], level),  # type: ignore[arg-type]
            )
        except ReadDeadline:
            break
        merges = (*merges, *earlier_merges)
    cut = since is not None and cursor is not None and oldest > since
    return replace(
        found,
        merges=merges,
        merges_cut=cut,
        has_listing=levels[at].listing,
        merged_cut_at=None if cursor is None else oldest,
    )


def fetch_with_updates(  # noqa: PLR0913
    slug: str,
    token: str,
    send: Post = post,
    *,
    notify: bool = False,
    ignored: CommitStatus | None = None,
    commits: bool = False,
) -> Snapshot:
    ask = asking(slug, token, send)
    query = NOTIFY_QUERY if notify else UPDATES_QUERY
    found, red = repository(
        ask(with_commits(query) if commits else query, {}),
        lambda data: (
            first_page(data, updates=True, notify=notify, commits=commits)[0],
            red_commits(data),
        ),
    )
    return leave_out(found, ignored, red, ask)


CLAIM_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) { author { login } createdAt }
  }
}
"""


def _claimed(found: Mapping[str, object]) -> tuple[str, str]:
    pull = found["pullRequest"]
    if not isinstance(pull, dict) or not isinstance(pull.get("author"), dict):
        raise TypeError("missing pull request")
    author, created = pull["author"].get("login"), pull.get("createdAt")
    if not isinstance(author, str) or not author or not isinstance(created, str):
        raise TypeError("missing pull request evidence")
    return author, created


def _ask_pull[T](
    slug: str,
    number: int,
    token: str,
    query: str,
    read: Callable[[Mapping[str, object]], T],
) -> T:
    reply = asking(slug, token, post)(query, {"number": number})
    match reply:
        case {
            "data": {"repository": {"pullRequest": None}},
            "errors": [{"type": "NOT_FOUND", "path": ["repository", "pullRequest"]}],
        }:
            raise NoSuchPull
    return repository(reply, read)


def claim_evidence(slug: str, number: int, token: str) -> tuple[str, str]:
    return _ask_pull(slug, number, token, CLAIM_QUERY, _claimed)


def claim_state_evidence(slug: str, number: int, token: str) -> tuple[str, str, str]:
    def read(found: Mapping[str, object]) -> tuple[str, str, str]:
        author, created = _claimed(found)
        pull = found["pullRequest"]
        state = pull.get("state") if isinstance(pull, dict) else None
        if state not in ("OPEN", "CLOSED", "MERGED"):
            raise TypeError("missing pull request state")
        return author, created, state

    query = CLAIM_QUERY.replace("createdAt", "createdAt state")
    return _ask_pull(slug, number, token, query, read)


RELEASES_QUERY = f"""
query($owner: String!, $name: String!) {{
  repository(owner: $owner, name: $name) {{
{RELEASES}  }}
}}
"""
SINCE_QUERY = """
query($owner: String!, $name: String!, $release: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { target { oid } compare(headRef: $release) { behindBy } }
  }
}
"""


def fetch_releases(slug: str, token: str, send: Post = post) -> tuple[Release, ...]:
    found = repository(asking(slug, token, send)(RELEASES_QUERY, {}), releases)
    if found is None:
        raise ValueError("unexpected answer from GitHub about the releases")
    return found


def commits_since(slug: str, commit: str, token: str, send: Post = post) -> tuple[str, int]:
    """The default branch's head, and how many of its commits `commit` does not contain."""

    def read(found: Mapping[str, object]) -> tuple[str, int]:
        branch: Mapping[str, Mapping[str, object]] = found["defaultBranchRef"]  # type: ignore[assignment]
        head, behind = branch["target"]["oid"], branch["compare"]["behindBy"]
        if not commit_id(head) or type(behind) is not int or behind < 0:
            raise Unexpected("invalid comparison")
        return str(head), behind

    return repository(asking(slug, token, send)(SINCE_QUERY, {"release": commit}), read)


SEARCH_FIRST = 100
SEARCH_QUERY = f"""
query($q: String!) {{
  search(query: $q, type: ISSUE, first: {SEARCH_FIRST}) {{
    pageInfo {{ hasNextPage }}
    nodes {{ ... on PullRequest {{
      number title url isDraft repository {{ nameWithOwner }}
      author {{ login __typename }}
      commits(last: 1) {{ nodes {{ commit {{ statusCheckRollup {{ state }} }} }} }}
      timelineItems(last: 50, itemTypes: [REVIEW_REQUESTED_EVENT]) {{
        nodes {{ ... on ReviewRequestedEvent {{
          createdAt requestedReviewer {{ ... on User {{ login }} }}
        }} }}
      }}
    }} }}
  }}
}}
"""


@dataclass(frozen=True)
class Requested:
    repo: str
    number: int
    title: str
    url: str
    requested_at: str | None
    draft: bool = False
    checks: str | None = None
    bot: str | None = None


@dataclass(frozen=True)
class Requests:
    found: tuple[Requested, ...]
    cut: bool = False
    partial: bool = False


def search_rollup_withheld(error: object) -> int | None:
    if not isinstance(error, dict) or error.get("type") != "FORBIDDEN":
        return None
    match error.get("path"):
        case [
            "search",
            "nodes",
            int(index),
            "commits",
            "nodes",
            int(first),
            "commit",
            "statusCheckRollup",
        ] if type(index) is int and index >= 0 and type(first) is int and first == 0:
            return index
    return None


def requested_checks(node: Mapping[str, object], *, withheld: bool) -> str | None:
    if withheld:
        return WITHHELD
    commits = node.get("commits")
    if commits is None:
        return None
    if (
        not isinstance(commits, Mapping)
        or not isinstance(nodes := commits.get("nodes"), Sequence)
        or isinstance(nodes, str)
    ):
        return WITHHELD
    first = nodes[0] if nodes else None
    commit = first.get("commit") if isinstance(first, Mapping) else None
    if not nodes:
        return None
    if not isinstance(commit, Mapping):
        return WITHHELD
    rolled = commit.get("statusCheckRollup")
    state = rolled.get("state") if isinstance(rolled, Mapping) else None
    return None if rolled is None else (str(state) if state in CHECKS else WITHHELD)


def requested(
    node: Mapping[str, object], reviewer: str, *, checks_withheld: bool = False
) -> Requested:
    repo = node["repository"]["nameWithOwner"]  # type: ignore[index]
    title, url = node["title"], node["url"]
    if not (isinstance(repo, str) and isinstance(title, str) and isinstance(url, str)):
        raise Unexpected("invalid pull request")
    events = node["timelineItems"]["nodes"]  # type: ignore[index]
    asked = [
        moment(event["createdAt"])
        for event in events
        if event and login(event, "requestedReviewer").lower() == reviewer.lower()
    ]
    number = int(node["number"])  # type: ignore[call-overload]
    draft = node["isDraft"] is True
    checks = requested_checks(node, withheld=checks_withheld)
    return Requested(
        repo, number, title, url, asked[-1] if asked else None, draft, checks, author_bot(node)
    )


def review_requests(reviewer: str, token: str, send: Post = post) -> Requests:
    wanted = f"is:pr is:open archived:false review-requested:{reviewer} sort:created-asc"
    body = json.dumps({"query": SEARCH_QUERY, "variables": {"q": wanted}}).encode()
    try:
        reply = json.loads(send(body, token))
    except json.JSONDecodeError:
        raise Unreachable("GitHub's answer is not JSON") from None
    try:
        search = reply["data"]["search"]
        nodes = search["nodes"]
        errors = reply.get("errors") or ()
        withheld = {
            index for error in errors if (index := search_rollup_withheld(error)) is not None
        }
        other_errors = any(search_rollup_withheld(error) is None for error in errors)
        found = tuple(
            requested(node, reviewer, checks_withheld=index in withheld)
            for index, node in enumerate(nodes)
            if node
        )
        partial = other_errors or not all(nodes)
        return Requests(found, not whole(search), partial)
    except (KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, Unexpected) else type(exc).__name__
        raise ValueError(f"unexpected answer from GitHub: {reason}") from None


def branch_heads(
    wanted: Sequence[tuple[str, str]], token: str, send: Post = post
) -> dict[tuple[str, str], str]:
    names = [(f"p{index}", *pair) for index, pair in enumerate(wanted)]
    declared = ", ".join(f"${n}o: String!, ${n}n: String!, ${n}r: String!" for n, _, _ in names)
    fields = " ".join(
        f"{n}: repository(owner: ${n}o, name: ${n}n) "
        f"{{ ref(qualifiedName: ${n}r) {{ target {{ oid }} }} }}"
        for n, _, _ in names
    )
    variables = {
        f"{n}{part}": value
        for n, slug, branch in names
        for part, value in zip("onr", (*slug.split("/", 1), f"refs/heads/{branch}"), strict=True)
    }
    body = json.dumps({"query": f"query({declared}) {{ {fields} }}", "variables": variables})
    try:
        reply = json.loads(send(body.encode(), token))
    except json.JSONDecodeError:
        raise Unreachable("GitHub's answer is not JSON") from None
    try:
        data = reply["data"]
        refused = {error["path"][0] for error in reply.get("errors") or ()}
        refs = {
            (slug, branch): data[n]["ref"]
            for n, slug, branch in names
            if n not in refused and data[n] is not None
        }
        heads = {pair: ref["target"]["oid"] for pair, ref in refs.items() if ref}
        if not all(map(commit_id, heads.values())):
            raise Unexpected("a branch head is not a commit")
        return heads
    except (KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
        raise ValueError(f"unexpected answer from GitHub: {type(exc).__name__}") from None


REST_URL = "https://api.github.com"
WORKFLOW_RUNS_PAGE = 100
WORKFLOW_EVENTS = ("schedule", "workflow_dispatch", "dynamic")
TAG_NAMES_MAX = 10
GetRest = Callable[[str, str], bytes]


class ActionsWithheld(ValueError):
    pass


class RateLimited(Unreachable):
    pass


@dataclass(frozen=True)
class WorkflowRuns:
    runs: tuple["WorkflowRun", ...]
    failed_events: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    tag_passes: tuple["WorkflowRun", ...] = ()


@dataclass(frozen=True)
class WorkflowRun:
    id: int
    workflow_id: int
    name: str
    path: str
    event: str
    status: str
    conclusion: str | None
    head_branch: str | None
    head_sha: str
    html_url: str
    created_at: str


def get_rest(url: str, token: str, *, timeout: float = TIMEOUT) -> bytes:
    if not url.startswith(f"{REST_URL}/"):
        raise ValueError("unexpected GitHub URL")
    headers = {
        "Authorization": f"bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "slimemold",
    }
    try:
        request = urllib.request.Request(url, headers=headers)  # noqa: S310
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            reply = bytes(response.read(MAX_REPLY_BYTES + 1))
            if len(reply) > MAX_REPLY_BYTES:
                raise Unreachable("GitHub reply exceeds 16 MiB")
            if getattr(response, "length", None):
                raise http.client.IncompleteRead(reply)
            return reply
    except urllib.error.HTTPError as exc:
        reply_headers = exc.headers
        with suppress(Exception):
            exc.close()
        remaining = (
            reply_headers.get("X-RateLimit-Remaining") if reply_headers is not None else None
        )
        retry_after = reply_headers.get("Retry-After") if reply_headers is not None else None
        if exc.code == http.HTTPStatus.TOO_MANY_REQUESTS or (
            exc.code == http.HTTPStatus.FORBIDDEN and (remaining == "0" or retry_after is not None)
        ):
            raise RateLimited(f"GitHub rate limited workflow runs with HTTP {exc.code}") from None
        if exc.code in (401, 403, 404):
            raise ActionsWithheld(f"GitHub refused workflow runs with HTTP {exc.code}") from None
        raise Answered(f"GitHub answered HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise Unreachable(f"GitHub is unreachable: {type(exc).__name__}") from None
    except ValueError:
        raise ValueError("the request to GitHub could not be built") from None


WORKFLOW_NAME_MAX = 200
_CONTROL_WS = re.compile(r"[\x00-\x1f\x7f\s]+")


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise Unexpected(f"invalid {label}")
    return value


def _clean_workflow_name(value: object) -> str:
    if not isinstance(value, str):
        raise Unexpected("invalid workflow name")
    cleaned = _CONTROL_WS.sub(" ", value).strip()[:WORKFLOW_NAME_MAX]
    if not cleaned:
        raise Unexpected("invalid workflow name")
    return cleaned


def _valid_run_url(url: object, slug: str, run_id: int) -> str:
    if not isinstance(url, str) or not re.fullmatch(
        rf"https://github\.com/{re.escape(slug)}/actions/runs/{run_id}(?:/attempts/\d+)?",
        url,
        re.IGNORECASE,
    ):
        raise Unexpected("invalid workflow run url")
    return url


def _workflow_run(node: object, slug: str) -> WorkflowRun:
    if not isinstance(node, Mapping):
        raise Unexpected("invalid workflow run")
    run_id = _positive_int(node.get("id"), "run id")
    workflow_id = _positive_int(node.get("workflow_id"), "workflow id")
    name = _clean_workflow_name(node.get("name"))
    path = node.get("path", "")
    event = node.get("event")
    status = node.get("status")
    conclusion = node.get("conclusion")
    head_branch = node.get("head_branch")
    head_sha = node.get("head_sha")
    html_url = _valid_run_url(node.get("html_url"), slug, run_id)
    if (
        (path is not None and not isinstance(path, str))
        or not isinstance(event, str)
        or not event
        or not isinstance(status, str)
        or not status
        or (conclusion is not None and not isinstance(conclusion, str))
        or (head_branch is not None and not isinstance(head_branch, str))
        or not isinstance(head_sha, str)
    ):
        raise Unexpected("invalid workflow run")
    return WorkflowRun(
        id=run_id,
        workflow_id=workflow_id,
        name=name,
        path=path or "",
        event=event,
        status=status,
        conclusion=conclusion,
        head_branch=head_branch,
        head_sha=head_sha,
        html_url=html_url,
        created_at=moment(node.get("created_at")),
    )


def fetch_workflow_runs(  # noqa: PLR0913
    slug: str,
    branch: str,
    token: str,
    get: GetRest = get_rest,
    *,
    per_page: int = WORKFLOW_RUNS_PAGE,
    events: Sequence[str] = WORKFLOW_EVENTS,
) -> WorkflowRuns:
    valid_branch = branch_name(branch)
    if valid_branch is None:
        raise ValueError("invalid branch name")
    owner, _, name = slug.partition("/")
    found: list[WorkflowRun] = []
    failed_events: list[str] = []
    errors: list[str] = []
    all_unreachable = True
    for event in events:
        query = urllib.parse.urlencode(
            {"branch": valid_branch, "event": event, "per_page": per_page}
        )
        url = f"{REST_URL}/repos/{owner}/{name}/actions/runs?{query}"
        try:
            raw = get(url, token)
            try:
                reply = json.loads(raw)
            except json.JSONDecodeError:
                raise Unreachable("GitHub's answer is not JSON") from None
            try:
                runs = reply["workflow_runs"]
                if not isinstance(runs, list):
                    raise Unexpected("workflow_runs is not a list")
                parsed = [_workflow_run(node, slug) for node in runs]
                found.extend(parsed)
            except (KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
                reason = str(exc) if isinstance(exc, Unexpected) else type(exc).__name__
                raise ValueError(f"unexpected answer from GitHub: {reason}") from None
        except (RateLimited, ActionsWithheld):
            raise
        except Unreachable as exc:
            failed_events.append(event)
            errors.append(str(exc))
        except ValueError as exc:
            all_unreachable = False
            failed_events.append(event)
            errors.append(str(exc))
    if events and len(failed_events) == len(events):
        summary = "; ".join(dict.fromkeys(errors))
        if all_unreachable:
            raise Unreachable(summary)
        raise ValueError(summary)
    return WorkflowRuns(tuple(found), tuple(failed_events), tuple(errors))


def _rest_json(url: str, token: str, get: GetRest) -> object:
    raw = get(url, token)
    try:
        return json.loads(raw)
    except ValueError:
        raise Unreachable("GitHub's answer is not JSON") from None


def _is_tag(slug: str, name: str, token: str, get: GetRest) -> bool:
    url = f"{REST_URL}/repos/{slug}/git/matching-refs/tags/{urllib.parse.quote(name)}"
    refs = _rest_json(url, token, get)
    if not isinstance(refs, list) or not all(isinstance(ref, Mapping) for ref in refs):
        raise ValueError("unexpected answer from GitHub: invalid tag list")
    return any(ref.get("ref") == f"{TAGS}{name}" for ref in refs)


def fetch_tag_pass(
    slug: str, failed: WorkflowRun, token: str, get: GetRest = get_rest
) -> WorkflowRun | None:
    """The newest successful run of the workflow that pushing a tag started after `failed`."""
    query = urllib.parse.urlencode(
        {
            "event": "push",
            "status": "success",
            "created": f">{failed.created_at}",
            "per_page": WORKFLOW_RUNS_PAGE,
        }
    )
    url = f"{REST_URL}/repos/{slug}/actions/workflows/{failed.workflow_id}/runs?{query}"
    reply = _rest_json(url, token, get)
    nodes = reply.get("workflow_runs") if isinstance(reply, Mapping) else None
    try:
        if not isinstance(nodes, list):
            raise Unexpected("workflow_runs is not a list")
        runs = [_workflow_run(node, slug) for node in nodes]
    except Unexpected as exc:
        raise ValueError(f"unexpected answer from GitHub: {exc}") from None
    newest: dict[str, WorkflowRun] = {}
    for run in runs:
        if run.head_branch:
            newest.setdefault(run.head_branch, run)
    names = list(newest)[:TAG_NAMES_MAX]
    return next((newest[name] for name in names if _is_tag(slug, name, token, get)), None)
