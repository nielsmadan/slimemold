from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.reviews.poll import (
    Known,
    Merge,
    Pull,
    Repo,
    RepoMemory,
    Review,
    Seen,
    Settings,
    Snapshot,
    load_settings,
    observe,
    survey,
)

CONFIG = """
dev = "dev"
review = "rev"
maintainer = "maintainer"
alerts_room = "alerts"

[reviewers]
enki = ["brigid", "lu-ban"]
brigid = ["enki"]
lead-a = ["enki", "brigid"]
lead-b = ["enki"]

[repo."o/stewards"]
owners = ["enki", "brigid"]

[repo."o/project"]
lead = "lead-a"
merged = ["rollout"]

[repo."o/guarded"]
lead = "lead-b"
review = "maintainer"
"""


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    loaded = load_settings(path)
    assert loaded is not None
    return loaded


def repo(settings: Settings, slug: str) -> Repo:
    return next(r for r in settings.repos if r.slug == slug)


def pull(**changes: object) -> Pull:
    base = Pull(7, "dev", False, "h1", "SUCCESS", "MERGEABLE", frozenset(), ())
    return replace(base, **changes)  # type: ignore[arg-type]


def snap(*pulls: Pull, merges: tuple[Merge, ...] = (), checks: str | None = "SUCCESS") -> Snapshot:
    return Snapshot("m1", checks, None, pulls, merges)


def sent(
    settings: Settings, slug: str, memory: RepoMemory, snapshot: Snapshot
) -> list[tuple[object, ...]]:
    outcome = observe(settings, repo(settings, slug), memory, {}, snapshot)
    return [(e.kind, e.number, e.to, e.alert) for e in outcome.events]


def claimed(agent: str = "enki", **seen: object) -> RepoMemory:
    return RepoMemory(pulls={7: Seen(agent=agent, **seen)})  # type: ignore[arg-type]


def test_a_missing_config_turns_the_poller_off(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "poll.toml") is None


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('dev = "dev"', 'dev = "a b"', "dev: expected a GitHub login"),
        ('alerts_room = "alerts"', "alerts_room = 3", "alerts_room"),
        ('lead = "lead-a"', 'lead = "lead-a"\nowners = ["enki"]', "exactly one of lead and owners"),
        (
            'review = "maintainer"',
            'review = "nobody"',
            "review: expected 'steward', 'maintainer' or 'author'",
        ),
        ('brigid = ["enki"]', 'brigid = ["brigid"]', "reviewers.brigid: expected other agents"),
        ('lead-a = ["enki", "brigid"]', "", "reviewers.lead-a: expected the stewards"),
        ('dev = "dev"', 'dev = "dev"\nextra = 1', "unknown keys: extra"),
        ('[repo."o/project"]', '[repo."project"]', "expected owner/name"),
        ('merged = ["rollout"]', "merged = [1]", "merged: expected a list of distinct agent"),
    ],
)
def test_a_wrong_config_is_refused_with_its_key(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    assert old in CONFIG
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG.replace(old, new))
    with pytest.raises(ValueError, match=message):
        load_settings(path)


def test_a_new_pull_request_asks_the_next_allowed_reviewer_once(settings: Settings) -> None:
    project = repo(settings, "o/project")
    first = observe(settings, project, RepoMemory(), {}, snap(pull()))
    assert [(e.kind, e.to) for e in first.events] == [("review", ("enki",))]
    again = observe(settings, project, first.memory, first.turns, snap(pull()))
    assert again.events == ()
    other = observe(settings, project, first.memory, first.turns, snap(pull(), pull(number=8)))
    assert [(e.number, e.to) for e in other.events] == [(8, ("brigid",))]


def test_a_new_commit_goes_back_to_the_same_reviewer(settings: Settings) -> None:
    project = repo(settings, "o/project")
    first = observe(settings, project, RepoMemory(), {"lead-a": 1}, snap(pull()))
    later = observe(settings, project, first.memory, {"lead-a": 4}, snap(pull(head="h2")))
    assert [e.to for e in first.events] == [e.to for e in later.events] == [("brigid",)]
    assert [e.trigger_id for e in later.events] == ["poll:o/project#7:review:h2"]


@pytest.mark.parametrize(
    "changes",
    [
        {"draft": True},
        {"checks": "FAILURE", "mergeable": "UNKNOWN"},
        {"author": "someone"},
        {"reviews": (Review("rev", "APPROVED", "h1"),)},
    ],
)
def test_no_review_is_asked_for(settings: Settings, changes: Mapping[str, object]) -> None:
    memory = RepoMemory(pulls={7: Seen(red_head="h1")})
    assert sent(settings, "o/project", memory, snap(pull(**changes))) == []


def test_a_review_on_an_older_commit_does_not_count(settings: Settings) -> None:
    stale = pull(head="h2", reviews=(Review("rev", "APPROVED", "h1"),))
    assert sent(settings, "o/project", RepoMemory(), snap(stale)) == [
        ("review", 7, ("enki",), None)
    ]


@pytest.mark.parametrize("state", ["COMMENTED", "DISMISSED", "PENDING"])
def test_a_review_that_decides_nothing_does_not_count(settings: Settings, state: str) -> None:
    undecided = pull(reviews=(Review("rev", state, "h1"),))
    assert sent(settings, "o/project", RepoMemory(), snap(undecided)) == [
        ("review", 7, ("enki",), None)
    ]


def test_changes_requested_on_an_older_commit_are_not_repeated(settings: Settings) -> None:
    stale = pull(head="h2", reviews=(Review("rev", "CHANGES_REQUESTED", "h1"),))
    assert sent(settings, "o/project", RepoMemory(), snap(stale)) == [
        ("review", 7, ("enki",), None)
    ]


def test_requested_changes_wake_the_author_once_per_review(settings: Settings) -> None:
    project = repo(settings, "o/project")
    asked = pull(reviews=(Review("rev", "CHANGES_REQUESTED", "h1"),))
    first = observe(settings, project, RepoMemory(), {}, snap(asked))
    assert [(e.kind, e.to) for e in first.events] == [("changes", ("lead-a",))]
    assert observe(settings, project, first.memory, {}, snap(asked)).events == ()
    both = replace(asked, reviews=(*asked.reviews, Review("maintainer", "CHANGES_REQUESTED", "h1")))
    second = observe(settings, project, first.memory, {}, snap(both))
    assert [e.kind for e in second.events] == ["changes"]
    assert observe(settings, project, second.memory, {}, snap(both)).events == ()


def test_red_checks_wake_the_author_once_per_commit(settings: Settings) -> None:
    project = repo(settings, "o/project")
    red = pull(checks="FAILURE")
    first = observe(settings, project, RepoMemory(), {}, snap(red))
    assert [(e.kind, e.to) for e in first.events] == [("red", ("lead-a",))]
    assert observe(settings, project, first.memory, {}, snap(red)).events == ()
    retry = observe(settings, project, first.memory, {}, snap(replace(red, head="h2")))
    assert [e.trigger_id for e in retry.events] == ["poll:o/project#7:red:h2"]


def test_a_conflict_is_reported_each_time_it_begins(settings: Settings) -> None:
    project = repo(settings, "o/project")
    memory = RepoMemory(pulls={7: Seen(reviewer="enki", review_head="h1")})
    kinds = []
    for state in ("CONFLICTING", "UNKNOWN", "CONFLICTING", "MERGEABLE", "UNKNOWN", "CONFLICTING"):
        outcome = observe(settings, project, memory, {}, snap(pull(mergeable=state)))
        memory = outcome.memory
        kinds.append([e.kind for e in outcome.events])
    assert kinds == [["conflict"], [], [], [], [], ["conflict"]]


def test_an_unclaimed_pull_request_holds_its_author_events(settings: Settings) -> None:
    red = pull(checks="ERROR", mergeable="CONFLICTING")
    assert sent(settings, "o/stewards", RepoMemory(), snap(red)) == [("unclaimed", 7, (), None)]
    held = observe(settings, repo(settings, "o/stewards"), RepoMemory(), {}, snap(red)).memory
    assert sent(settings, "o/stewards", claimed(), snap(red)) == [
        ("red", 7, ("enki",), None),
        ("conflict", 7, ("enki",), None),
    ]
    assert held.pulls[7] == Seen(unclaimed=1)


def test_the_owners_are_told_once_when_a_pull_request_stays_unclaimed(settings: Settings) -> None:
    stewards = repo(settings, "o/stewards")
    memory = RepoMemory()
    told = []
    for _ in range(5):
        outcome = observe(settings, stewards, memory, {}, snap(pull()))
        told.append([(e.kind, e.to) for e in outcome.events])
        memory = outcome.memory
    assert told == [
        [("unclaimed", ())],
        [("unclaimed", ())],
        [("unclaimed", ("enki", "brigid"))],
        [],
        [],
    ]


def test_a_claimed_pull_request_is_reviewed_by_another_steward(settings: Settings) -> None:
    assert sent(settings, "o/stewards", claimed("brigid"), snap(pull())) == [
        ("review", 7, ("enki",), None)
    ]


def test_the_maintainer_is_alerted_when_a_requested_review_is_ready_for_them(
    settings: Settings,
) -> None:
    stewards = repo(settings, "o/stewards")
    waiting = pull(requested=frozenset({"maintainer"}))
    memory = claimed(reviewer="brigid", review_head="h1")
    assert observe(settings, stewards, memory, {}, snap(waiting)).events == ()
    approved = replace(waiting, reviews=(Review("rev", "APPROVED", "h1"),))
    pending = replace(approved, checks="PENDING")
    assert observe(settings, stewards, memory, {}, snap(pending)).events == ()
    first = observe(settings, stewards, memory, {}, snap(approved))
    assert [(e.kind, e.alert, e.to) for e in first.events] == [
        ("maintainer", "stewards-pr-7-review", ())
    ]
    assert observe(settings, stewards, first.memory, {}, snap(approved)).events == ()


def test_the_maintainer_is_not_alerted_while_the_steward_wants_changes(settings: Settings) -> None:
    asked = pull(
        requested=frozenset({"maintainer"}), reviews=(Review("rev", "CHANGES_REQUESTED", "h1"),)
    )
    assert sent(settings, "o/project", RepoMemory(), snap(asked)) == [
        ("changes", 7, ("lead-a",), None)
    ]


@pytest.mark.parametrize("state", ["APPROVED", "DISMISSED", "COMMENTED"])
def test_the_maintainer_stays_involved_after_their_first_review(
    settings: Settings, state: str
) -> None:
    again = pull(
        head="h2", reviews=(Review("rev", "APPROVED", "h2"), Review("maintainer", state, "h1"))
    )
    assert sent(settings, "o/project", RepoMemory(), snap(again)) == [
        ("maintainer", 7, (), "project-pr-7-review")
    ]


def test_the_maintainer_stays_involved_once_their_request_was_seen(settings: Settings) -> None:
    stewards = repo(settings, "o/stewards")
    asked = pull(requested=frozenset({"maintainer"}))
    first = observe(settings, stewards, claimed(), {}, snap(asked))
    assert [e.kind for e in first.events] == ["review"]
    approved = pull(reviews=(Review("rev", "APPROVED", "h1"),))
    later = observe(settings, stewards, first.memory, {}, snap(approved))
    assert [(e.kind, e.alert) for e in later.events] == [("maintainer", "stewards-pr-7-review")]
    assert sent(settings, "o/stewards", claimed(review_head="h1"), snap(approved)) == []


def test_a_pull_request_for_the_maintainer_alone_never_asks_a_steward(settings: Settings) -> None:
    alone = replace(repo(settings, "o/stewards"), requested="alone")
    asked = pull(requested=frozenset({"maintainer"}), checks="PENDING")
    first = observe(settings, alone, claimed(), {}, snap(asked))
    assert first.events == ()
    green = observe(settings, alone, first.memory, {}, snap(replace(asked, checks="SUCCESS")))
    assert [(e.kind, e.alert) for e in green.events] == [("maintainer", "stewards-pr-7-review")]
    commented = pull(reviews=(Review("maintainer", "COMMENTED", "h1"),))
    quiet = observe(settings, alone, green.memory, {}, snap(commented))
    assert quiet.events == ()
    cleared = replace(commented, head="h2")
    again = observe(settings, alone, quiet.memory, {}, snap(cleared))
    assert [(e.kind, e.alert) for e in again.events] == [("maintainer", "stewards-pr-7-review-2")]
    asked_again = replace(commented, requested=frozenset({"maintainer"}))
    renewed = observe(settings, alone, quiet.memory, {}, snap(asked_again))
    assert [e.alert for e in renewed.events] == ["stewards-pr-7-review-2"]
    unseen = observe(settings, alone, claimed(), {}, snap(pull(head="h2")))
    assert [(e.kind, e.to) for e in unseen.events] == [("review", ("brigid",))]


def alerts(settings: Settings, where: Repo, *views: Pull) -> list[list[str | None]]:
    memory = claimed()
    told = []
    for view in views:
        outcome = observe(settings, where, memory, {}, snap(view))
        told.append([e.alert for e in outcome.events if e.kind == "maintainer"])
        memory = outcome.memory
    return told


def test_the_maintainer_is_told_of_each_ready_head_and_each_renewed_request(
    settings: Settings,
) -> None:
    alone = replace(repo(settings, "o/stewards"), requested="alone")
    asked = pull(requested=frozenset({"maintainer"}))
    commented = pull(reviews=(Review("maintainer", "COMMENTED", "h1"),))
    first, second, third = (f"stewards-pr-7-review{mark}" for mark in ("", "-2", "-3"))
    assert alerts(settings, alone, asked, asked, replace(asked, head="h2")) == [
        [first],
        [],
        [second],
    ]
    assert alerts(
        settings,
        alone,
        asked,
        commented,
        replace(commented, head="h2"),
        replace(commented, head="h3"),
    ) == [[first], [], [second], [third]]
    assert alerts(settings, alone, asked, commented, asked, commented, asked, asked) == [
        [first],
        [],
        [second],
        [],
        [third],
        [],
    ]


def test_a_request_renewed_before_the_head_is_ready_is_told_once_it_is(settings: Settings) -> None:
    alone = replace(repo(settings, "o/stewards"), requested="alone")
    asked = pull(requested=frozenset({"maintainer"}))
    waiting = replace(asked, checks="PENDING")
    assert alerts(settings, alone, asked, pull(), waiting, pull(checks="PENDING"), pull()) == [
        ["stewards-pr-7-review"],
        [],
        [],
        [],
        ["stewards-pr-7-review-2"],
    ]


def test_a_comment_of_theirs_on_the_head_keeps_the_maintainer_from_being_told(
    settings: Settings,
) -> None:
    alone = replace(repo(settings, "o/stewards"), requested="alone")
    waiting = pull(requested=frozenset({"maintainer"}), checks="PENDING")
    commented = pull(reviews=(Review("maintainer", "COMMENTED", "h1"),))
    assert alerts(settings, alone, waiting, commented) == [[], []]


def test_merges_are_held_back_while_their_list_is_cut(settings: Settings) -> None:
    project = repo(settings, "o/project")
    memory = RepoMemory(merged_at="2026-01-01T00:00:00Z")
    merges = (Merge(4, "dev", "2026-01-03T00:00:00Z"), Merge(3, "dev", "2026-01-02T00:00:00Z"))
    cut = observe(settings, project, memory, {}, replace(snap(merges=merges), merges_cut=True))
    assert cut.events == ()
    assert cut.memory.merged_at == "2026-01-01T00:00:00Z"
    whole = observe(settings, project, cut.memory, {}, snap(merges=merges))
    assert [(e.kind, e.number) for e in whole.events if e.to[0] == "lead-a"] == [
        ("merged", 3),
        ("merged", 4),
    ]
    assert whole.memory.merged_at == "2026-01-03T00:00:00Z"


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ('owners = ["enki"]\nrequested = "first"', "requested: expected 'after' or 'alone'"),
        ('lead = "lead-b"\nreview = "maintainer"\nrequested = "alone"', "only where a steward"),
        (
            'lead = "lead-c"\nreview = "author"\nrequested = "alone"',
            "only where a steward reviews; remove it",
        ),
    ],
)
def test_requested_names_a_known_path(tmp_path: Path, table: str, message: str) -> None:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG + f'\n[repo."o/more"]\n{table}\n')
    with pytest.raises(ValueError, match=message):
        load_settings(path)


def test_a_draft_does_not_reach_the_maintainer(settings: Settings) -> None:
    assert sent(settings, "o/guarded", RepoMemory(), snap(pull(draft=True, checks=None))) == []


def test_a_later_round_for_the_maintainer_has_its_own_key(settings: Settings) -> None:
    guarded = repo(settings, "o/guarded")
    first = observe(settings, guarded, RepoMemory(), {}, snap(pull(checks=None)))
    assert [(e.kind, e.alert) for e in first.events] == [("maintainer", "guarded-pr-7-review")]
    asked = pull(checks=None, reviews=(Review("maintainer", "CHANGES_REQUESTED", "h1"),))
    answered = observe(settings, guarded, first.memory, {}, snap(asked))
    assert [(e.kind, e.to) for e in answered.events] == [("changes", ("lead-b",))]
    fixed = observe(settings, guarded, answered.memory, {}, snap(replace(asked, head="h2")))
    assert [(e.alert, e.trigger_id) for e in fixed.events] == [
        ("guarded-pr-7-review-2", "poll:o/guarded#7:maintainer:2")
    ]
    done = replace(asked, head="h2", reviews=(Review("maintainer", "APPROVED", "h2"),))
    assert observe(settings, guarded, fixed.memory, {}, snap(done)).events == ()


def test_a_merge_tells_the_author_and_whoever_deploys_once(settings: Settings) -> None:
    project = repo(settings, "o/project")
    merges = (Merge(7, "dev", "2026-01-02T00:00:00Z"), Merge(6, "someone", "2026-01-03T00:00:00Z"))
    memory = RepoMemory(merged_at="2026-01-01T00:00:00Z")
    first = observe(settings, project, memory, {}, snap(merges=merges))
    assert [(e.kind, e.number, e.to) for e in first.events] == [
        ("merged", 7, ("lead-a", "rollout"))
    ]
    assert observe(settings, project, first.memory, {}, snap(merges=merges)).events == ()


def test_a_merge_in_a_shared_repo_tells_its_claimer(settings: Settings) -> None:
    merges = (Merge(7, "dev", "2026-01-02T00:00:00Z"), Merge(8, "dev", "2026-01-02T00:00:01Z"))
    assert sent(settings, "o/stewards", claimed(), snap(merges=merges)) == [
        ("merged", 7, ("enki",), None)
    ]


def test_a_red_main_wakes_the_lead_or_one_owner_chosen_by_the_commit(settings: Settings) -> None:
    assert sent(settings, "o/project", RepoMemory(), snap(checks="FAILURE")) == [
        ("red-main", None, ("lead-a",), None)
    ]
    stewards = repo(settings, "o/stewards")
    first = observe(settings, stewards, RepoMemory(), {}, snap(checks="ERROR"))
    assert [(e.to, e.trigger_id) for e in first.events] == [
        (("enki",), "poll:o/stewards:red-main:m1")
    ]
    again = observe(settings, stewards, first.memory, {}, snap(checks="ERROR"))
    assert again.events == first.events
    reordered = replace(stewards, owners=tuple(reversed(stewards.owners)))
    assert (
        observe(settings, reordered, first.memory, {}, snap(checks="ERROR")).events == first.events
    )
    for has_it in ("brigid", "enki"):
        heard = replace(first.memory, red_main_told=(has_it,))
        assert observe(settings, stewards, heard, {}, snap(checks="ERROR")).events == ()
    gone = replace(first.memory, red_main_told=("someone-who-left",))
    assert [e.to for e in observe(settings, stewards, gone, {}, snap(checks="ERROR")).events] == [
        ("enki",)
    ]
    told = replace(first.memory, red_main_told=("enki",))
    moved = replace(snap(checks="ERROR"), main="m2")
    assert [e.to for e in observe(settings, stewards, told, {}, moved).events] == [("brigid",)]
    produced = replace(snap(checks="FAILURE"), main_pull=7)
    assert sent(settings, "o/stewards", claimed("brigid"), produced)[0][2] == ("brigid",)


def test_an_owner_whose_red_main_notice_is_waiting_keeps_it(settings: Settings) -> None:
    stewards = replace(repo(settings, "o/stewards"), owners=("enki", "brigid", "lu-ban"))
    red = replace(snap(checks="ERROR"), main="m")
    chosen = observe(settings, stewards, RepoMemory(), {}, red)
    assert [e.to for e in chosen.events] == [("lu-ban",)]
    waiting = replace(RepoMemory(), red_main_assigned=("enki",))
    assert [e.to for e in observe(settings, stewards, waiting, {}, red).events] == [("enki",)]
    left = replace(RepoMemory(), red_main_assigned=("someone-who-left",))
    assert [e.to for e in observe(settings, stewards, left, {}, red).events] == [("lu-ban",)]


def test_the_first_look_at_a_repo_remembers_without_telling(settings: Settings) -> None:
    project = repo(settings, "o/project")
    now = snap(
        pull(checks="FAILURE", mergeable="CONFLICTING"),
        merges=(Merge(6, "dev", "2026-01-02T00:00:00Z"),),
        checks="FAILURE",
    )
    first = observe(settings, project, None, {}, now)
    assert first.events == ()
    assert observe(settings, project, first.memory, first.turns, now).events == ()


def test_a_pull_request_read_in_part_yields_nothing_and_keeps_its_memory(
    settings: Settings,
) -> None:
    project = repo(settings, "o/project")
    memory = RepoMemory(pulls={7: Seen(reviewer="brigid", review_head="h0")})
    partial = pull(checks="FAILURE", mergeable="CONFLICTING", complete=False)
    outcome = observe(settings, project, memory, {}, snap(partial, pull(number=8)))
    assert [(e.kind, e.number) for e in outcome.events] == [("review", 8)]
    assert outcome.unread == (7,)
    assert outcome.memory.pulls[7] == memory.pulls[7]


def test_a_cut_list_of_open_pull_requests_forgets_nothing(settings: Settings) -> None:
    project = repo(settings, "o/project")
    memory = RepoMemory(pulls={7: Seen(reviewer="brigid", review_head="h1"), 9: Seen()})
    cut = replace(snap(pull()), truncated=True)
    assert observe(settings, project, memory, {}, cut).memory.pulls.keys() == {7, 9}
    assert observe(settings, project, memory, {}, snap(pull())).memory.pulls.keys() == {7}


def test_survey_says_what_it_could_not_read(settings: Settings) -> None:
    def read(target: Repo) -> Snapshot:
        if target.slug == "o/project":
            return snap(pull(checks="FAILURE", complete=False))
        if target.slug == "o/guarded":
            return replace(snap(), truncated=True)
        return snap()

    lines, failed = survey(settings, read, RuntimeError, lambda: False)
    assert not failed
    assert [
        (line["repo"], line["status"], line["more_open"], line["unread"]) for line in lines
    ] == [
        ("o/project", "incomplete", False, [7]),
        ("o/guarded", "incomplete", True, []),
    ]


def test_survey_reports_each_repo_and_keeps_going(settings: Settings) -> None:
    class Down(Exception):
        pass

    def read(target: Repo) -> Snapshot:
        if target.slug == "o/stewards":
            raise Down("no route")
        if target.slug == "o/project":
            raise ValueError("no GitHub token for o/project")
        return snap(pull(checks=None), merges=(Merge(6, "dev", "2026-01-02T00:00:00Z"),))

    lines, failed = survey(settings, read, Down, lambda: False)
    assert failed
    assert [(line["status"], line["repo"]) for line in lines] == [
        ("unreachable", "o/stewards"),
        ("error", "o/project"),
        ("preview", "o/guarded"),
    ]
    assert lines[2]["kind"] == "maintainer" and lines[2]["alert"] == "guarded-pr-7-review"


def test_survey_names_the_reviewer_already_asked_and_the_next_turn(settings: Settings) -> None:
    def read(target: Repo) -> Snapshot:
        return snap(pull(), pull(number=8)) if target.slug == "o/stewards" else snap()

    claims = {"o/stewards": {7: "enki", 8: "enki"}}

    def reviewers(known: Known) -> list[tuple[object, object]]:
        lines, _ = survey(settings, read, RuntimeError, lambda: False, known)
        return [(line["number"], line["to"]) for line in lines if line["kind"] == "review"]

    assert reviewers(Known(claims)) == [(7, ["brigid"]), (8, ["lu-ban"])]
    chosen = {"o/stewards": {7: Seen(reviewer="lu-ban")}}
    assert reviewers(Known(claims, chosen, {"enki": 3})) == [
        (7, ["lu-ban"]),
        (8, ["lu-ban"]),
    ]
    elsewhere = {
        "o/stewards": {7: Seen(reviewer="rollout")},
        "o/project": {8: Seen(reviewer="brigid")},
    }
    assert reviewers(Known(claims, elsewhere)) == [
        (7, ["brigid"]),
        (8, ["lu-ban"]),
    ]


def test_survey_skips_what_does_not_fit_the_time_limit(settings: Settings) -> None:
    calls = iter([False, True, True])
    lines, failed = survey(settings, lambda _: snap(), RuntimeError, lambda: next(calls))
    assert not failed
    assert [(line["status"], line["repo"]) for line in lines] == [
        ("skipped", "o/project"),
        ("skipped", "o/guarded"),
    ]


def test_two_repositories_with_the_same_name_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG + '\n[repo."other/Project"]\nlead = "lead-a"\n')
    with pytest.raises(ValueError, match="two repositories are named project"):
        load_settings(path)


@pytest.fixture
def own(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG + '\n[repo."o/own"]\nlead = "lead-c"\nreview = "author"\n')
    loaded = load_settings(path)
    assert loaded is not None
    return loaded


def test_where_the_author_reviews_no_agent_is_asked_and_the_rest_is_still_told(
    own: Settings,
) -> None:
    assert sent(own, "o/own", RepoMemory(), snap(pull())) == []
    red = pull(checks="FAILURE", mergeable="CONFLICTING")
    assert sent(own, "o/own", RepoMemory(), snap(red)) == [
        ("red", 7, ("lead-c",), None),
        ("conflict", 7, ("lead-c",), None),
    ]
    objected = pull(reviews=(Review("rev", "CHANGES_REQUESTED", "h1"),))
    assert sent(own, "o/own", RepoMemory(), snap(objected)) == [("changes", 7, ("lead-c",), None)]


def test_where_the_author_reviews_the_maintainer_is_told_when_asked_without_a_steward_first(
    own: Settings,
) -> None:
    asked = pull(requested=frozenset({"maintainer"}))
    first = observe(own, repo(own, "o/own"), RepoMemory(), {}, snap(asked))
    assert [(e.kind, e.to, e.alert) for e in first.events] == [
        ("maintainer", (), "own-pr-7-review")
    ]
    failing = replace(asked, checks="FAILURE")
    assert [
        e.kind for e in observe(own, repo(own, "o/own"), RepoMemory(), {}, snap(failing)).events
    ] == ["red"]


def test_where_the_author_reviews_a_request_withdrawn_before_the_head_is_ready_is_still_told(
    own: Settings,
) -> None:
    asked = pull(requested=frozenset({"maintainer"}), checks="PENDING")
    assert alerts(own, repo(own, "o/own"), asked, pull(checks="PENDING"), pull()) == [
        [],
        [],
        ["own-pr-7-review"],
    ]


def test_shared_owners_who_review_their_own_work_are_asked_for_nothing_but_a_claim(
    tmp_path: Path,
) -> None:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG + '\n[repo."o/own"]\nowners = ["enki", "brigid"]\nreview = "author"\n')
    shared = load_settings(path)
    assert shared is not None
    assert sent(shared, "o/own", RepoMemory(), snap(pull())) == [("unclaimed", 7, (), None)]
    earlier = claimed(reviewer="brigid", review_head="h0")
    assert sent(shared, "o/own", earlier, snap(pull())) == []


def test_without_a_steward_repository_the_reviewing_account_and_the_reviewers_can_go(
    tmp_path: Path,
) -> None:
    path = tmp_path / "poll.toml"
    head = 'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
    path.write_text(head + '[repo."o/own"]\nlead = "lead-c"\nreview = "author"\n')
    bare = load_settings(path)
    assert bare is not None and bare.review is None and bare.reviewers == {}
    objected = pull(reviews=(Review("maintainer", "CHANGES_REQUESTED", "h1"),))
    assert sent(bare, "o/own", RepoMemory(), snap(objected)) == [("changes", 7, ("lead-c",), None)]
    path.write_text(head + '[repo."o/own"]\nlead = "lead-c"\n')
    with pytest.raises(
        ValueError,
        match=r"reviewers\.lead-c: expected the stewards who may review it, since o/own has "
        r"review = 'steward' \(the default\); or set review = 'author' there",
    ):
        load_settings(path)
    path.write_text(head + '[reviewers]\nlead-c = ["enki"]\n[repo."o/own"]\nlead = "lead-c"\n')
    with pytest.raises(ValueError, match="review: expected a GitHub login"):
        load_settings(path)


def test_a_reviewing_account_left_in_the_config_is_still_read_and_still_checked(
    tmp_path: Path,
) -> None:
    path = tmp_path / "poll.toml"
    head = 'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
    table = '[repo."o/own"]\nlead = "lead-c"\nreview = "author"\n'
    path.write_text(head + 'review = "rev"\n' + table)
    kept = load_settings(path)
    assert kept is not None and kept.review == "rev"
    objected = pull(reviews=(Review("rev", "CHANGES_REQUESTED", "h1"),))
    assert sent(kept, "o/own", RepoMemory(), snap(objected)) == [("changes", 7, ("lead-c",), None)]
    path.write_text(head + 'review = ""\n' + table)
    with pytest.raises(ValueError, match="review: expected a GitHub login"):
        load_settings(path)


def test_maintainer_notices_switch_and_validation(tmp_path: Path) -> None:
    head = 'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
    table = '[repo."o/own"]\nlead = "lead-c"\nreview = "author"\n'
    path = tmp_path / "poll.toml"
    asked = pull(requested=frozenset({"maintainer"}))

    path.write_text(head + table)
    default_settings = load_settings(path)
    assert default_settings is not None and default_settings.maintainer_notices is True
    on_outcome = observe(
        default_settings, repo(default_settings, "o/own"), RepoMemory(), {}, snap(asked)
    )
    assert [(e.kind, e.alert) for e in on_outcome.events] == [("maintainer", "own-pr-7-review")]

    path.write_text(head + "maintainer_notices = false\n" + table)
    off_settings = load_settings(path)
    assert off_settings is not None and off_settings.maintainer_notices is False
    off_outcome = observe(off_settings, repo(off_settings, "o/own"), RepoMemory(), {}, snap(asked))
    assert off_outcome.events == ()
    assert off_outcome.memory.pulls[7].maintainer_head == asked.head

    resumed = observe(
        default_settings, repo(default_settings, "o/own"), off_outcome.memory, {}, snap(asked)
    )
    assert resumed.events == ()

    for bad in ('"false"', "0", "1"):
        path.write_text(head + f"maintainer_notices = {bad}\n" + table)
        with pytest.raises(ValueError, match="maintainer_notices: expected true or false"):
            load_settings(path)
