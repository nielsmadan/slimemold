import json
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.commands import common as _common
from slimemold.commands.poll_rounds import deliver_poll, recovered_notices
from slimemold.reviews import claims as pull_claims
from slimemold.reviews import github, poll_delivery, poll_memory, poll_worker, pull_list
from slimemold.reviews.poll import (
    UNREAD,
    WITHHELD,
    Event,
    Merge,
    Pull,
    Repo,
    RepoMemory,
    Review,
    Seen,
    Settings,
    Snapshot,
    forgotten,
    load_settings,
    observe,
    stands,
)
from slimemold.reviews.poll_memory import Memory, Notice, Reader, advance, verdict
from slimemold.runtime.events import Sink
from slimemold.scheduler.clock_io import ServiceError, Services

CONFIG = """
dev = "dev"
review = "rev"
maintainer = "maintainer"
alerts_room = "alerts"

[reviewers]
alder = ["birch"]
birch = ["alder"]
lead-a = ["alder"]
lead-b = ["alder"]

[repo."o/project"]
lead = "lead-a"

[repo."o/guarded"]
lead = "lead-b"
review = "maintainer"

[repo."o/author"]
lead = "lead-c"
review = "author"

[repo."o/shared"]
owners = ["alder", "birch"]
"""

HEAD_1 = "1" * 40
HEAD_2 = "2" * 40
HEAD_0 = "0" * 40

ORIGIN_MAIN_MEMORY_KEYS = {
    "version",
    "repos",
    "turns",
    "pending",
    "resume",
    "unreachable_since",
    "outage_told",
    "faults",
}
ORIGIN_MAIN_REPO_KEYS = {"red_main", "merged_at", "pulls", "red_main_told"}
ORIGIN_MAIN_SEEN_KEYS = {
    "agent",
    "reviewer",
    "review_head",
    "red_head",
    "conflicted",
    "answered",
    "maintainer_head",
    "maintainer_rounds",
    "maintainer_involved",
    "maintainer_asked",
    "maintainer_renewed",
    "unclaimed",
}


class Down(Exception):
    pass


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    loaded = load_settings(path)
    assert loaded is not None
    return loaded


def repo(settings: Settings, slug: str) -> Repo:
    return next(r for r in settings.repos if r.slug == slug)


def approved_pull(number: int = 7, head: str = HEAD_1, **changes: object) -> Pull:
    base = Pull(
        number=number,
        author="dev",
        draft=False,
        head=head,
        checks="SUCCESS",
        mergeable="MERGEABLE",
        requested=frozenset(),
        reviews=(Review("maintainer", "APPROVED", head), Review("rev", "APPROVED", head)),
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def snap(*pulls: Pull, merges: tuple[Merge, ...] = (), truncated: bool = False) -> Snapshot:
    return Snapshot("m1", "SUCCESS", None, pulls, merges, truncated=truncated)


def approved_events(outcome: object) -> list[Event]:
    return [e for e in outcome.events if e.kind == "approved"]  # type: ignore[attr-defined]


def test_approved_and_green_gives_one_event(settings: Settings) -> None:
    project = repo(settings, "o/project")
    outcome = observe(settings, project, RepoMemory(), {}, snap(approved_pull()))
    assert [(e.kind, e.number, e.mark, e.to) for e in approved_events(outcome)] == [
        ("approved", 7, HEAD_1, ("lead-a",))
    ]


def test_approved_gives_no_event_on_next_poll(settings: Settings) -> None:
    project = repo(settings, "o/project")
    first = observe(settings, project, RepoMemory(), {}, snap(approved_pull()))
    second = observe(settings, project, first.memory, first.turns, snap(approved_pull()))
    assert approved_events(second) == []
    assert second.memory.approved_heads == {7: HEAD_1}


def test_approval_before_green_fires_when_checks_pass(settings: Settings) -> None:
    project = repo(settings, "o/project")
    waiting = observe(settings, project, RepoMemory(), {}, snap(approved_pull(checks="PENDING")))
    assert approved_events(waiting) == []
    assert waiting.memory.approved_heads == {}
    ready = observe(settings, project, waiting.memory, waiting.turns, snap(approved_pull()))
    assert [(e.kind, e.mark, e.to) for e in approved_events(ready)] == [
        ("approved", HEAD_1, ("lead-a",))
    ]


def test_approval_on_older_head_gives_no_event(settings: Settings) -> None:
    project = repo(settings, "o/project")
    pr = approved_pull(
        head=HEAD_1,
        reviews=(Review("maintainer", "APPROVED", HEAD_0), Review("rev", "APPROVED", HEAD_1)),
    )
    outcome = observe(settings, project, RepoMemory(), {}, snap(pr))
    assert approved_events(outcome) == []


def test_draft_pr_gives_no_approved_event(settings: Settings) -> None:
    project = repo(settings, "o/project")
    outcome = observe(settings, project, RepoMemory(), {}, snap(approved_pull(draft=True)))
    assert approved_events(outcome) == []


def test_conflicting_pr_gives_no_approved_event(settings: Settings) -> None:
    project = repo(settings, "o/project")
    outcome = observe(
        settings, project, RepoMemory(), {}, snap(approved_pull(mergeable="CONFLICTING"))
    )
    assert approved_events(outcome) == []


def test_unknown_mergeable_gives_no_approved_event(settings: Settings) -> None:
    project = repo(settings, "o/project")
    outcome = observe(settings, project, RepoMemory(), {}, snap(approved_pull(mergeable="UNKNOWN")))
    assert approved_events(outcome) == []


def test_maintainer_review_repo_gives_no_approved_event(settings: Settings) -> None:
    guarded = repo(settings, "o/guarded")
    outcome = observe(settings, guarded, RepoMemory(), {}, snap(approved_pull()))
    assert approved_events(outcome) == []


def test_author_review_repo_emits_approved_event(settings: Settings) -> None:
    author_repo = repo(settings, "o/author")
    pr = approved_pull(reviews=(Review("maintainer", "APPROVED", HEAD_1),))
    outcome = observe(settings, author_repo, RepoMemory(), {}, snap(pr))
    assert [(e.kind, e.to) for e in approved_events(outcome)] == [("approved", ("lead-c",))]


def test_shared_repo_routes_approved_to_claimant_only(settings: Settings) -> None:
    shared = repo(settings, "o/shared")
    unclaimed = observe(settings, shared, RepoMemory(), {}, snap(approved_pull()))
    assert approved_events(unclaimed) == []
    claimed_memory = RepoMemory(pulls={7: Seen(agent="birch")})
    claimed = observe(settings, shared, claimed_memory, {}, snap(approved_pull()))
    assert [(e.kind, e.to) for e in approved_events(claimed)] == [("approved", ("birch",))]


def test_auto_merge_enabled_gives_no_approved_event(settings: Settings) -> None:
    project = repo(settings, "o/project")
    outcome = observe(settings, project, RepoMemory(), {}, snap(approved_pull(auto_merge=True)))
    assert approved_events(outcome) == []


def test_maintainer_changes_requested_gives_no_approved_event(settings: Settings) -> None:
    project = repo(settings, "o/project")
    pr = approved_pull(
        reviews=(
            Review("maintainer", "CHANGES_REQUESTED", HEAD_1),
            Review("rev", "APPROVED", HEAD_1),
        )
    )
    outcome = observe(settings, project, RepoMemory(), {}, snap(pr))
    assert approved_events(outcome) == []


def test_maintainer_re_requested_gives_no_approved_event(settings: Settings) -> None:
    project = repo(settings, "o/project")
    pr = approved_pull(requested=frozenset({"maintainer"}))
    outcome = observe(settings, project, RepoMemory(), {}, snap(pr))
    assert approved_events(outcome) == []


def test_new_head_needs_new_approval(settings: Settings) -> None:
    project = repo(settings, "o/project")
    first = observe(settings, project, RepoMemory(), {}, snap(approved_pull(head=HEAD_1)))
    assert [e.mark for e in approved_events(first)] == [HEAD_1]
    pushed = approved_pull(
        head=HEAD_2,
        reviews=(Review("maintainer", "APPROVED", HEAD_1), Review("rev", "APPROVED", HEAD_2)),
    )
    second = observe(settings, project, first.memory, first.turns, snap(pushed))
    assert approved_events(second) == []
    assert second.memory.approved_heads == {}
    reapproved = observe(
        settings, project, second.memory, second.turns, snap(approved_pull(head=HEAD_2))
    )
    assert [e.mark for e in approved_events(reapproved)] == [HEAD_2]


def test_github_fetch_reads_auto_merge_in_single_query() -> None:
    requests: list[str] = []
    reply = {
        "data": {
            "repository": {
                "defaultBranchRef": {
                    "target": {
                        "oid": "m1",
                        "statusCheckRollup": {"state": "SUCCESS"},
                        "checkSuites": {"nodes": []},
                        "associatedPullRequests": {"nodes": []},
                    }
                },
                "open": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [
                        {
                            "number": 7,
                            "isDraft": False,
                            "headRefOid": HEAD_1,
                            "mergeable": "MERGEABLE",
                            "author": {"login": "dev"},
                            "autoMergeRequest": {"enabledAt": "2027-01-01T00:00:00Z"},
                            "reviewRequests": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                            "latestReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                            "commits": {
                                "nodes": [
                                    {
                                        "commit": {
                                            "oid": HEAD_1,
                                            "statusCheckRollup": {"state": "SUCCESS"},
                                            "checkSuites": {"nodes": []},
                                        }
                                    }
                                ]
                            },
                        }
                    ],
                },
                "merged": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            }
        }
    }

    def send(body: bytes, token: str) -> bytes:
        requests.append(json.loads(body)["query"])
        return json.dumps(reply).encode()

    snapshot = github.fetch("o/project", "token", send)
    assert len(requests) == 1
    assert "autoMergeRequest" in requests[0]
    assert snapshot.pulls[0].auto_merge is True


def test_failed_delivery_is_retried_until_delivered(settings: Settings, tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    config_home = tmp_path / "config"
    config_home.mkdir()
    paths = _common.ClockPaths(tmp_path, config_home, state, {}, Path("/nonexistent-alert"))
    calls: list[tuple[str, ...]] = []

    def board(*args: str, **_: object) -> dict[str, object]:
        calls.append(args)
        if len(calls) == 1:
            raise ServiceError("callboard down", payload={})
        return {
            "message": {
                "id": "cb_000000000001",
                "receipts": [{"recipient": "lead-a", "ping_state": "sent"}],
            }
        }

    services = Services({}, frozenset({"lead-a"}), config_home)
    object.__setattr__(services, "board", board)
    delivery = _common.PollDelivery(settings, services, (), paths, False, [])
    sink = Sink(lambda _: None)

    baseline = Memory(repos={"o/project": RepoMemory(merged_at="2026-12-31T00:00:00Z")})
    first = advance(
        settings,
        baseline,
        {},
        Reader(
            lambda r, s: snap(approved_pull()) if r.slug == "o/project" else snap(),
            Down,
            lambda: False,
        ),
        1000,
    )
    assert [(n.kind, n.to, n.mark) for n in first.ready] == [("approved", "lead-a", HEAD_1)]
    after_fail, failed = deliver_poll(delivery, first.memory, first.ready, sink)
    assert failed is False
    assert [(n.kind, n.tries) for n in after_fail.pending] == [("approved", 1)]

    second = advance(
        settings,
        after_fail,
        {},
        Reader(
            lambda r, s: snap(approved_pull()) if r.slug == "o/project" else snap(),
            Down,
            lambda: False,
        ),
        1060,
    )
    assert [(n.kind, n.tries) for n in second.ready] == [("approved", 1)]
    after_ok, failed_second = deliver_poll(delivery, second.memory, second.ready, sink)
    assert failed_second is False
    assert after_ok.pending == ()
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("name", "changed_snap"),
    [
        ("checks-failed", snap(approved_pull(checks="FAILURE"))),
        ("checks-pending", snap(approved_pull(checks="PENDING"))),
        ("conflict", snap(approved_pull(mergeable="CONFLICTING"))),
        ("draft", snap(approved_pull(draft=True))),
        ("auto-merge", snap(approved_pull(auto_merge=True))),
        (
            "new-head",
            snap(
                approved_pull(
                    head=HEAD_2,
                    reviews=(
                        Review("maintainer", "APPROVED", HEAD_1),
                        Review("rev", "APPROVED", HEAD_2),
                    ),
                )
            ),
        ),
        ("merged-or-closed", snap()),
    ],
)
def test_no_longer_true_pending_notice_is_dropped_and_forgotten(
    settings: Settings, name: str, changed_snap: Snapshot
) -> None:
    notice = Notice("lead-a", "approved", "o/project", 7, HEAD_1, tries=1)
    memory = Memory(
        repos={"o/project": RepoMemory(approved_heads={7: HEAD_1})},
        pending=(notice,),
    )
    found = advance(
        settings,
        memory,
        {},
        Reader(lambda r, s: changed_snap if r.slug == "o/project" else snap(), Down, lambda: False),
        1000,
    )
    assert [n for n in found.ready if n.kind == "approved"] == []
    assert [n for n in found.memory.pending if n.kind == "approved"] == []
    assert found.memory.repos["o/project"].approved_heads.get(7) != HEAD_1
    assert any(line["status"] == "withdrawn" for line in found.lines)


@pytest.mark.parametrize(
    ("checks", "mergeable"),
    [
        (WITHHELD, "MERGEABLE"),
        (UNREAD, "MERGEABLE"),
        ("SUCCESS", "UNKNOWN"),
    ],
)
def test_stands_waits_on_unknown_checks_or_mergeable(
    settings: Settings, checks: str, mergeable: str
) -> None:
    project = repo(settings, "o/project")
    event = Event("approved", "o/project", 7, HEAD_1, ("lead-a",))
    pr = approved_pull(checks=checks, mergeable=mergeable)
    assert (
        stands(settings, project, snap(pr), RepoMemory(approved_heads={7: HEAD_1}), event) is None
    )


def test_forgotten_clears_matching_approved_head_only() -> None:
    memory = RepoMemory(approved_heads={7: HEAD_1})
    other = forgotten(memory, Event("approved", "o/project", 7, HEAD_2, ("lead-a",)))
    assert other.approved_heads == {7: HEAD_1}
    cleared = forgotten(memory, Event("approved", "o/project", 7, HEAD_1, ("lead-a",)))
    assert cleared.approved_heads == {}


def test_first_poll_after_upgrade_notifies_open_approved_once_and_skips_merged(
    settings: Settings, tmp_path: Path
) -> None:
    memory_path = tmp_path / poll_memory.NAME
    old_doc = {
        "version": 1,
        "repos": {
            "o/project": {
                "red_main": None,
                "merged_at": "2026-12-31T00:00:00Z",
                "pulls": {},
                "red_main_told": [],
            }
        },
        "turns": {},
        "pending": [],
        "resume": None,
        "unreachable_since": None,
        "outage_told": False,
        "faults": {},
    }
    memory_path.write_text(json.dumps(old_doc))
    loaded = poll_memory.load(memory_path)
    assert loaded is not None
    assert not memory_path.with_name(poll_memory.APPROVED_NAME).exists()

    merged = (Merge(5, "dev", "2026-12-30T12:00:00Z"),)
    view = snap(approved_pull(number=7, head=HEAD_1), merges=merged)
    first = advance(
        settings,
        loaded,
        {},
        Reader(lambda r, s: view if r.slug == "o/project" else snap(), Down, lambda: False),
        1000,
    )
    assert [(n.kind, n.number, n.mark) for n in first.ready] == [("approved", 7, HEAD_1)]
    poll_memory.save(memory_path, replace(first.memory, pending=()))
    assert memory_path.with_name(poll_memory.APPROVED_NAME).exists()

    second = advance(
        settings,
        poll_memory.load(memory_path),
        {},
        Reader(lambda r, s: view if r.slug == "o/project" else snap(), Down, lambda: False),
        1060,
    )
    assert second.ready == ()


def test_poll_approved_sidecar_compatibility_and_cleanup(tmp_path: Path) -> None:
    memory_path = tmp_path / poll_memory.NAME
    saved = Memory(
        repos={
            "o/project": RepoMemory(
                merged_at="2026-12-31T00:00:00Z",
                pulls={7: Seen(agent="lead-a")},
                approved_heads={7: HEAD_1},
            )
        }
    )
    poll_memory.save(memory_path, saved)
    raw = json.loads(memory_path.read_text(encoding="utf-8"))
    assert raw.keys() == ORIGIN_MAIN_MEMORY_KEYS
    assert raw["repos"]["o/project"].keys() == ORIGIN_MAIN_REPO_KEYS
    assert raw["repos"]["o/project"]["pulls"]["7"].keys() == ORIGIN_MAIN_SEEN_KEYS
    loaded = poll_memory.load(memory_path)
    assert loaded is not None
    assert loaded.repos["o/project"].approved_heads == {7: HEAD_1}

    approved_path = memory_path.with_name(poll_memory.APPROVED_NAME)
    approved_path.write_text("{corrupt")
    recovered = poll_memory.load(memory_path)
    assert recovered is not None
    assert recovered.repos["o/project"].approved_heads == {}

    poll_memory.save(memory_path, Memory(repos={"o/project": RepoMemory()}))
    assert not approved_path.exists()


def test_approved_message_wording_names_head_and_merge_action() -> None:
    notice = Notice("lead-a", "approved", "o/project", 7, HEAD_1)
    [letter] = poll_delivery.letters([notice])
    assert letter.to == "lead-a"
    assert (
        f"- o/project#7 was approved by the maintainer and no check is failing or pending; "
        f"merge head {HEAD_1}: https://github.com/o/project/pull/7"
    ) in letter.text


def test_unreadable_dispatch_keeps_pending_approved_for_owner(settings: Settings) -> None:
    shared = repo(settings, "o/shared")
    pr = approved_pull(number=7, head=HEAD_1)
    before = RepoMemory(finding_targets=None)
    after = RepoMemory(approved_heads={7: HEAD_1})
    notice = Notice("birch", "approved", "o/shared", 7, HEAD_1)
    assert (
        verdict(
            settings,
            {"o/shared": (shared, snap(pr), before, after)},
            {},
            None,
            notice,
        )
        == poll_memory.WAIT
    )


def test_steward_review_due_blocks_approved_until_reviewed(settings: Settings) -> None:
    project = repo(settings, "o/project")
    unreviewed = approved_pull(reviews=(Review("maintainer", "APPROVED", HEAD_1),))
    first = observe(settings, project, RepoMemory(), {}, snap(unreviewed))
    assert [e.kind for e in first.events] == ["review"]
    assert approved_events(first) == []
    assert (
        pull_list.waiting_for(settings, project, unreviewed, first.memory.pulls[7], None).kind
        == "reviewer"
    )
    second = observe(settings, project, first.memory, first.turns, snap(approved_pull()))
    assert [e.kind for e in approved_events(second)] == ["approved"]
    assert (
        pull_list.waiting_for(settings, project, approved_pull(), second.memory.pulls[7], None).kind
        == "merge"
    )


def test_steward_changes_requested_blocks_approved_until_resolved(settings: Settings) -> None:
    project = repo(settings, "o/project")
    changes_pr = approved_pull(
        reviews=(
            Review("maintainer", "APPROVED", HEAD_1),
            Review("rev", "CHANGES_REQUESTED", HEAD_1),
        )
    )
    first = observe(settings, project, RepoMemory(), {}, snap(changes_pr))
    assert [e.kind for e in first.events] == ["changes"]
    assert approved_events(first) == []
    assert (
        pull_list.waiting_for(settings, project, changes_pr, first.memory.pulls[7], None).kind
        == "author"
    )
    second = observe(settings, project, first.memory, first.turns, snap(approved_pull()))
    assert [e.kind for e in approved_events(second)] == ["approved"]
    assert (
        pull_list.waiting_for(settings, project, approved_pull(), second.memory.pulls[7], None).kind
        == "merge"
    )


def test_waiting_approved_is_omitted_from_sidecar_and_loaded_from_pending(
    tmp_path: Path,
) -> None:
    memory_path = tmp_path / poll_memory.NAME
    waiting = Notice("lead-a", "approved", "o/project", 7, HEAD_1, tries=1)
    saved = Memory(
        repos={
            "o/project": RepoMemory(
                merged_at="2026-12-31T00:00:00Z",
                approved_heads={7: HEAD_1, 8: HEAD_1},
            )
        },
        pending=(waiting,),
    )
    poll_memory.save(memory_path, saved)
    raw_sidecar = json.loads(memory_path.with_name(poll_memory.APPROVED_NAME).read_text())
    assert raw_sidecar == {"version": 1, "repos": {"o/project": {"8": HEAD_1}}}
    loaded = poll_memory.load(memory_path)
    assert loaded is not None
    assert loaded.repos["o/project"].approved_heads == {7: HEAD_1, 8: HEAD_1}


def test_waiting_approved_survives_rollback_without_resending_delivered(
    settings: Settings, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    config_home = tmp_path / "config"
    config_home.mkdir()
    memory_path = state / poll_memory.NAME
    paths = _common.ClockPaths(tmp_path, config_home, state, {}, Path("/nonexistent-alert"))
    calls = 0

    def board(*args: str, **_: object) -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ServiceError("callboard down", payload={})
        return {
            "message": {
                "id": "cb_000000000003",
                "receipts": [{"recipient": "lead-a", "ping_state": "sent"}],
            }
        }

    services = Services({}, frozenset({"lead-a"}), config_home)
    object.__setattr__(services, "board", board)
    delivery = _common.PollDelivery(settings, services, (), paths, False, [])
    sink = Sink(lambda _: None)

    baseline = Memory(repos={"o/project": RepoMemory(merged_at="2026-12-31T00:00:00Z")})
    view = snap(approved_pull(number=7, head=HEAD_1), approved_pull(number=8, head=HEAD_1))
    first = advance(
        settings,
        baseline,
        {},
        Reader(lambda r, s: view if r.slug == "o/project" else snap(), Down, lambda: False),
        1000,
    )
    # Deliver #8 and fail #7 so #7 stays pending while #8 is recorded as delivered.
    notice_7, notice_8 = sorted(first.ready, key=lambda n: n.number or 0)
    after_fail, _ = deliver_poll(delivery, first.memory, (notice_7,), sink)
    after_both, _ = deliver_poll(delivery, after_fail, (notice_8,), sink)
    poll_memory.save(memory_path, after_both)

    # Simulate previous version reading poll.json and dropping the unknown pending notice.
    old_doc = json.loads(memory_path.read_text(encoding="utf-8"))
    assert [n["number"] for n in old_doc["pending"]] == [7]
    old_doc["pending"] = [n for n in old_doc["pending"] if n["kind"] != "approved"]
    memory_path.write_text(json.dumps(old_doc))

    after_rollback = poll_memory.load(memory_path)
    assert after_rollback is not None
    found = advance(
        settings,
        after_rollback,
        {},
        Reader(lambda r, s: view if r.slug == "o/project" else snap(), Down, lambda: False),
        1060,
    )
    assert [(n.kind, n.number, n.mark) for n in found.ready] == [("approved", 7, HEAD_1)]


def test_recovered_approved_notice_reroutes_to_new_claimant(
    settings: Settings, tmp_path: Path
) -> None:
    assert "approved" not in poll_worker.KINDS
    notice = Notice("alder", "approved", "o/shared", 7, HEAD_1)
    recovered = recovered_notices((notice,), {}, {"o/shared": {7: "alder"}})
    assert recovered == frozenset({notice})

    state = tmp_path / "state"
    state.mkdir()
    pull_claims.save(state / pull_claims.NAME, {"o/shared": {7: "birch"}})
    config_home = tmp_path / "config"
    config_home.mkdir()
    paths = _common.ClockPaths(tmp_path, config_home, state, {}, Path("/nonexistent-alert"))
    sent_to: list[str] = []

    def board(*args: str, **_: object) -> dict[str, object]:
        sent_to.append(args[1])
        return {
            "message": {
                "id": "cb_000000000002",
                "receipts": [{"recipient": args[1], "ping_state": "sent"}],
            }
        }

    services = Services({}, frozenset({"alder", "birch"}), config_home)
    object.__setattr__(services, "board", board)
    delivery = _common.PollDelivery(settings, services, (), paths, False, [], recovered=recovered)
    memory = Memory(repos={"o/shared": RepoMemory(approved_heads={7: HEAD_1})}, pending=(notice,))
    after, failed = deliver_poll(delivery, memory, (notice,), Sink(lambda _: None))
    assert failed is False
    assert after.pending == ()
    assert sent_to == ["birch"]


def test_posted_pending_older_head_does_not_replace_newer_delivered_head(
    settings: Settings, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    config_home = tmp_path / "config"
    config_home.mkdir()
    memory_path = state / poll_memory.NAME
    paths = _common.ClockPaths(tmp_path, config_home, state, {}, Path("/nonexistent-alert"))
    sent_heads: list[str] = []

    def board(*args: str, **_: object) -> dict[str, object]:
        if args[0] == "receipts":
            return {
                "receipts": [{"recipient": "lead-a", "ping_state": "pending", "bellhop_id": "b1"}]
            }
        text = args[2]
        if HEAD_1 in text:
            sent_heads.append(HEAD_1)
            return {
                "message": {
                    "id": "cb_00000000000a",
                    "receipts": [
                        {"recipient": "lead-a", "ping_state": "pending", "bellhop_id": "b1"}
                    ],
                }
            }
        sent_heads.append(HEAD_2)
        return {
            "message": {
                "id": "cb_00000000000b",
                "receipts": [{"recipient": "lead-a", "ping_state": "sent"}],
            }
        }

    services = Services({}, frozenset({"lead-a"}), config_home)
    object.__setattr__(services, "board", board)
    delivery = _common.PollDelivery(settings, services, (), paths, False, [])
    sink = Sink(lambda _: None)

    baseline = Memory(repos={"o/project": RepoMemory(merged_at="2026-12-31T00:00:00Z")})
    view_a = snap(approved_pull(number=7, head=HEAD_1))
    round1 = advance(
        settings,
        baseline,
        {},
        Reader(lambda r, s: view_a if r.slug == "o/project" else snap(), Down, lambda: False),
        1000,
    )
    mem1, _ = deliver_poll(delivery, round1.memory, round1.ready, sink)
    poll_memory.save(memory_path, mem1)

    view_b = snap(approved_pull(number=7, head=HEAD_2))
    for at in (1060, 1120, 1180):
        loaded = poll_memory.load(memory_path)
        nxt = advance(
            settings,
            loaded,
            {},
            Reader(lambda r, s: view_b if r.slug == "o/project" else snap(), Down, lambda: False),
            at,
        )
        after, _ = deliver_poll(delivery, nxt.memory, nxt.ready, sink)
        poll_memory.save(memory_path, after)

    assert sent_heads == [HEAD_1, HEAD_2]


def test_posted_waiting_approved_dropped_by_rollback_is_not_resent(
    settings: Settings, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    config_home = tmp_path / "config"
    config_home.mkdir()
    memory_path = state / poll_memory.NAME
    paths = _common.ClockPaths(tmp_path, config_home, state, {}, Path("/nonexistent-alert"))

    def board(*args: str, **_: object) -> dict[str, object]:
        return {
            "message": {
                "id": "cb_00000000000a",
                "receipts": [{"recipient": "lead-a", "ping_state": "pending", "bellhop_id": "b1"}],
            }
        }

    services = Services({}, frozenset({"lead-a"}), config_home)
    object.__setattr__(services, "board", board)
    delivery = _common.PollDelivery(settings, services, (), paths, False, [])

    baseline = Memory(repos={"o/project": RepoMemory(merged_at="2026-12-31T00:00:00Z")})
    view = snap(approved_pull(number=7, head=HEAD_1))
    first = advance(
        settings,
        baseline,
        {},
        Reader(lambda r, s: view if r.slug == "o/project" else snap(), Down, lambda: False),
        1000,
    )
    after_post, _ = deliver_poll(delivery, first.memory, first.ready, Sink(lambda _: None))
    assert [(n.kind, n.number, n.message) for n in after_post.pending] == [
        ("approved", 7, "cb_00000000000a")
    ]
    poll_memory.save(memory_path, after_post)

    # Simulate previous version dropping the unknown posted pending notice.
    old_doc = json.loads(memory_path.read_text(encoding="utf-8"))
    old_doc["pending"] = [n for n in old_doc["pending"] if n["kind"] != "approved"]
    memory_path.write_text(json.dumps(old_doc))

    after_rollback = poll_memory.load(memory_path)
    assert after_rollback is not None
    assert after_rollback.repos["o/project"].approved_heads == {7: HEAD_1}
    second = advance(
        settings,
        after_rollback,
        {},
        Reader(lambda r, s: view if r.slug == "o/project" else snap(), Down, lambda: False),
        1060,
    )
    assert [n for n in second.ready if n.kind == "approved"] == []
