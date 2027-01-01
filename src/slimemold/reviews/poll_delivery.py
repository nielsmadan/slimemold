from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from slimemold.reviews.poll import branch_name, commit_id
from slimemold.reviews.poll_memory import Notice
from slimemold.runtime.layout import valid_name

LINES = 15
TRIES = 3
TO_AGENT = {
    "review": "{ref} wants your review: {url}",
    "changes": "{ref} has a review asking for changes: {url}",
    "approved": (
        "{ref} was approved by the maintainer and no check is failing or pending; "
        "merge head {mark}: {url}"
    ),
    "red": "{ref} has failed checks: {url}",
    "conflict": "{ref} conflicts with its base branch: {url}",
    "commit-identity": (
        "{ref} has a commit with an unexpected Git identity ({detail}); "
        "rewrite the commit with the right identity and check the clone's Git configuration: {url}"
    ),
    "merged": "{ref} was merged: {url}",
    "unclaimed": "{ref} has no agent. If you opened it, run: slimemold pr claim {url}",
}
SUMMARY = {
    "red-main": "The default branch has failed checks. Single failing checks are not listed; the checks page has them.",
    "update-red": "A dependency update with failed checks. Single failing checks are not listed; the checks page has them.",
    "update-stuck": "A dependency update with passed checks and auto-merge on that has been open for 24 hours or more.",
}
TO_ROOM = {
    "maintainer": "{ref} waits for your review: {url}",
    "unreachable": "The GitHub poll has not reached GitHub for an hour.",
}
ROOM_FAULTS = frozenset({"unreachable"})
HEAD = "From the clock, about pull requests:"
DONE, WAITING, FAILED = "done", "waiting", "failed"
HANDED = ("sending", "sent", "confirmed", "read")
HELD = ("none", "hold")
MORE = "{count} more follow with the next run."


@dataclass(frozen=True)
class Letter:
    to: str | None
    notices: tuple[Notice, ...]
    text: str
    key: str | None = None


def batch(ready: Sequence[Notice], agent: str) -> tuple[tuple[Notice, ...], int]:
    mine = tuple(n for n in ready if n.to == agent)
    return mine[:LINES], len(mine[LINES:])


def line(notice: Notice, texts: dict[str, str], detail: str | None = None) -> str:
    ref = f"{notice.repo}#{notice.number}"
    url = f"https://github.com/{notice.repo}/pull/{notice.number}"
    return texts[notice.kind].format(
        ref=ref, url=url, repo=notice.repo, detail=detail or notice.mark[:12], mark=notice.mark
    )


def known(notice: Notice) -> bool:
    if notice.to and notice.kind in SUMMARY:
        return commit_id(notice.mark)
    texts = TO_ROOM if notice.to is None else TO_AGENT
    return notice.kind in texts and (notice.to is not None or notice.key is not None)


def letter(agent: str, mine: Sequence[Notice], details: Mapping[str, str] | None = None) -> Letter:
    taken = tuple(mine[:LINES])
    rest = [MORE.format(count=len(mine) - LINES)] if len(mine) > LINES else []
    by_id = details or {}
    text = "\n".join(
        [
            HEAD,
            *(f"- {line(notice, TO_AGENT, by_id.get(notice.trigger_id))}" for notice in taken),
            *rest,
        ]
    )
    return Letter(agent, taken, text)


def summary(n: Notice, branch: str | None) -> Letter:
    url = f"https://github.com/{n.repo}"
    commit = f"{url}/commit/{n.mark}"
    main = n.kind == "red-main"
    name = n.repo.partition("/")[2].lower()
    prefix = f"main-{name}" if main else f"dep-{name}-{n.number}"
    task = f"{prefix}-{n.mark[:12]}"
    lines = [
        "From the clock. You can pass this message on unchanged.",
        f"Repository: {n.repo}",
        f"Kind: {n.kind}",
        f"Link: {commit if main else f'{url}/pull/{n.number}'}",
        *([f"Target branch: {branch}"] if branch_name(branch) else []),
        f"Head commit: {n.mark}",
        f"Checks: {commit}/checks",
        *([f"Task key: {task}"] if valid_name(task) else []),
        SUMMARY[n.kind],
    ]
    return Letter(n.to, (n,), "\n".join(lines))


def letters(
    pending: Sequence[Notice],
    branches: Mapping[str, str | None] | None = None,
    details: Mapping[str, str] | None = None,
) -> list[Letter]:
    due = [notice for notice in pending if known(notice) and notice.message is None]
    grouped = [n for n in due if n.kind not in SUMMARY]
    agents = dict.fromkeys(n.to for n in grouped if n.to is not None)
    return [
        *(Letter(None, (n,), line(n, TO_ROOM), n.key) for n in due if n.to is None),
        *(letter(agent, [n for n in grouped if n.to == agent], details) for agent in agents),
        *(summary(n, (branches or {}).get(n.trigger_id)) for n in due if n.kind in SUMMARY),
    ]


def wake(receipts: object, agent: str) -> str:
    mine = [
        entry
        for entry in (receipts if isinstance(receipts, list) else [])
        if isinstance(entry, dict) and entry.get("recipient") == agent
    ]
    if not mine:
        return FAILED
    entry = mine[0]
    if (
        entry.get("read_at") is not None
        or entry.get("ping") in HELD
        or entry.get("ping_state") in HANDED
    ):
        return DONE
    submitted = entry.get("ping_state") == "pending" and entry.get("bellhop_id") is not None
    return WAITING if submitted else FAILED


def stored(pending: Sequence[Notice]) -> dict[tuple[str, str], tuple[Notice, ...]]:
    groups: dict[tuple[str, str], list[Notice]] = {}
    for notice in pending:
        if notice.to and notice.message:
            groups.setdefault((notice.to, notice.message), []).append(notice)
    return {key: tuple(notices) for key, notices in groups.items()}


def settled(
    pending: Sequence[Notice], sent: Sequence[Notice], state: str, message: str | None = None
) -> tuple[tuple[Notice, ...], tuple[Notice, ...]]:
    if state == DONE:
        return tuple(n for n in pending if n not in sent), ()
    tried = [
        replace(n, tries=n.tries + (state == FAILED), message=message or n.message)
        if n in sent
        else n
        for n in pending
    ]
    return (
        tuple(n for n in tried if n.tries < TRIES),
        tuple(n for n in tried if n.tries >= TRIES),
    )


def unknown(pending: Sequence[Notice]) -> tuple[Notice, ...]:
    return tuple(notice for notice in pending if not known(notice))
