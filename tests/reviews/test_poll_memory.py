import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from slimemold.reviews.poll import (
    UNREAD,
    WITHHELD,
    Known,
    Merge,
    Pull,
    Repo,
    RepoMemory,
    Review,
    Seen,
    Settings,
    Snapshot,
    survey,
)
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.reviews.poll_memory import (
    CUT,
    OUTAGE,
    WITHHELD_FAULT,
    Memory,
    Notice,
    Reader,
    Round,
    advance,
    assigned,
    decode,
    encode,
    known,
    load,
    save,
)
from slimemold.reviews.poll_memory import told as mark_told

CONFIG = """
dev = "dev"
review = "rev"
maintainer = "maintainer"
alerts_room = "alerts"

[reviewers]
enki = ["brigid"]
brigid = ["enki"]
lead-a = ["enki"]

[repo."o/stewards"]
owners = ["enki", "brigid"]

[repo."o/project"]
lead = "lead-a"
merged = ["rollout"]

[repo."o/guarded"]
lead = "lead-b"
review = "maintainer"
"""
CLAIMS = {"o/stewards": {7: "enki"}}
Views = Mapping[str, Snapshot | Exception]


class Down(Exception):
    pass


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    loaded = load_poll(path)
    assert loaded is not None
    return loaded


def pull(**changes: object) -> Pull:
    base = Pull(7, "dev", False, "h1", "SUCCESS", "MERGEABLE", frozenset(), ())
    return replace(base, **changes)  # type: ignore[arg-type]


def snap(*pulls: Pull, merges: tuple[Merge, ...] = ()) -> Snapshot:
    return Snapshot("m1", "SUCCESS", None, pulls, merges)


def reader(views: Views, expired: Callable[[], bool] = lambda: False) -> Reader:
    def read(repo: Repo, since: str | None) -> Snapshot:
        view = views.get(repo.slug, snap())
        if isinstance(view, Exception):
            raise view
        return view

    return Reader(read, Down, expired)


def rounds(settings: Settings, *views: Views, now: int = 1000) -> Round:
    memory: Memory | None = None
    for view in views:
        latest = advance(settings, memory, CLAIMS, reader(view), now)
        memory = latest.memory
    return latest


def queue(found: Round) -> list[tuple[object, ...]]:
    return [(n.to, n.kind, n.repo, n.number, n.key) for n in found.memory.pending]


@pytest.mark.parametrize("checks", ["FAILURE", "SUCCESS"])
def test_unreadable_dispatch_preserves_only_still_current_findings(
    settings: Settings, checks: str
) -> None:
    slug = "o/stewards"
    pending = Notice("enki", "red", slug, 7, "h1", tries=2)
    repo = RepoMemory(pulls={7: Seen(red_head="h1")})
    memory = Memory(repos={slug: repo}, pending=(pending,))
    read = reader({slug: snap(pull(checks=checks))})
    offline = advance(settings, memory, {}, read, 1000, finding_targets=None)
    assert offline.memory.pending == ((pending,) if checks == "FAILURE" else ())
    assert offline.ready == ()
    if checks == "FAILURE":
        recovered = advance(settings, offline.memory, {}, read, 1001, finding_targets=CLAIMS)
        assert recovered.ready == (pending,)


def test_the_first_look_remembers_what_is_true_and_tells_nobody(settings: Settings) -> None:
    red = {"o/stewards": snap(pull(checks="FAILURE")), "o/guarded": snap(pull(number=3))}
    first = rounds(settings, red)
    assert first.memory.pending == ()
    assert [(line["status"], line["repo"]) for line in first.lines] == [
        ("baseline", "o/stewards"),
        ("baseline", "o/project"),
        ("baseline", "o/guarded"),
    ]
    assert first.memory.repos["o/stewards"].pulls[7] == Seen(agent="enki", red_head="h1")
    assert rounds(settings, red, red).memory.pending == ()


def test_a_change_after_the_first_look_is_queued_for_whoever_acts(settings: Settings) -> None:
    later = {
        "o/stewards": snap(pull(head="h2")),
        "o/project": snap(merges=(Merge(4, "dev", "2026-01-02T00:00:00Z"),)),
        "o/guarded": snap(pull(number=3)),
    }
    found = rounds(settings, {"o/stewards": snap(pull(checks="FAILURE"))}, later)
    assert queue(found) == [
        ("brigid", "review", "o/stewards", 7, None),
        ("lead-a", "merged", "o/project", 4, None),
        ("rollout", "merged", "o/project", 4, None),
        (None, "maintainer", "o/guarded", 3, "guarded-pr-3-review"),
    ]
    assert found.memory.pending[0].trigger_id == "poll:o/stewards#7:review:h2"
    assert not found.failed


def test_what_waits_to_be_delivered_is_kept_and_not_queued_twice(settings: Settings) -> None:
    quiet = {"o/stewards": snap(pull(checks="FAILURE"))}
    red = {"o/stewards": snap(pull(head="h2", checks="FAILURE"))}
    once = rounds(settings, quiet, red)
    assert queue(once) == [("enki", "red", "o/stewards", 7, None)]
    held = replace(once.memory, repos={**once.memory.repos, "o/stewards": RepoMemory()})
    again = advance(settings, held, CLAIMS, reader(red), 1000)
    assert queue(again) == [("enki", "red", "o/stewards", 7, None)]


def test_a_finding_nobody_can_be_told_is_printed(settings: Settings) -> None:
    stray = {"o/stewards": snap(pull(number=9))}
    found = rounds(settings, {}, stray)
    assert found.memory.pending == ()
    assert [(line["status"], line["kind"], line["number"]) for line in found.lines] == [
        ("noted", "unclaimed", 9)
    ]


def test_a_repo_that_did_not_fit_is_read_first_next_time(settings: Settings) -> None:
    first = rounds(settings, {})
    asked: list[str] = []

    def out_of_time() -> bool:
        return len(asked) >= 1

    def read(repo: Repo, since: str | None) -> Snapshot:
        asked.append(repo.slug)
        return snap()

    cut = advance(settings, first.memory, CLAIMS, Reader(read, Down, out_of_time), 1000)
    assert asked == ["o/stewards"]
    assert cut.memory.resume == "o/project"
    assert [line["status"] for line in cut.lines] == ["skipped", "skipped"]
    advance(settings, cut.memory, CLAIMS, Reader(read, Down, lambda: False), 1000)
    assert asked == ["o/stewards", "o/project", "o/guarded", "o/stewards"]


def test_the_reader_is_asked_for_merges_since_the_last_one_remembered(settings: Settings) -> None:
    merged = {"o/project": snap(merges=(Merge(4, "dev", "2026-01-02T00:00:00Z"),))}
    first = rounds(settings, merged)
    since: dict[str, str | None] = {}

    def read(repo: Repo, after: str | None) -> Snapshot:
        since[repo.slug] = after
        return snap()

    advance(settings, first.memory, CLAIMS, Reader(read, Down, lambda: False), 1000)
    assert since == {"o/stewards": "", "o/project": "2026-01-02T00:00:00Z", "o/guarded": ""}
    first_look: list[str | None] = []

    def look(repo: Repo, after: str | None) -> Snapshot:
        first_look.append(after)
        return snap()

    advance(settings, None, CLAIMS, Reader(look, Down, lambda: False), 1000)
    assert first_look == [None, None, None]


def test_a_repo_with_an_unexpected_answer_fails_the_round_and_keeps_its_memory(
    settings: Settings,
) -> None:
    first = rounds(settings, {"o/stewards": snap(pull())})
    odd: Views = {
        "o/stewards": ValueError("unexpected answer"),
        "o/project": snap(pull(number=5)),
    }
    found = advance(settings, first.memory, CLAIMS, reader(odd), 1000)
    assert found.failed
    assert found.memory.repos["o/stewards"] == first.memory.repos["o/stewards"]
    assert queue(found) == [("enki", "review", "o/project", 5, None)]


def test_a_list_that_was_cut_short_is_reported(settings: Settings) -> None:
    cut = {"o/project": replace(snap(), merges_cut=True)}
    lines = rounds(settings, {}, cut).lines
    assert lines == (
        {
            "event": "poll",
            "status": "incomplete",
            "repo": "o/project",
            "more_open": False,
            "more_merged": True,
            "unread": [],
        },
    )


def test_a_repo_taken_out_of_the_config_is_forgotten(settings: Settings) -> None:
    first = rounds(settings, {})
    fewer = replace(settings, repos=settings.repos[:1])
    assert set(advance(fewer, first.memory, CLAIMS, reader({}), 1000).memory.repos) == {
        "o/stewards"
    }


def test_an_hour_without_github_is_reported_once(settings: Settings) -> None:
    down: Views = {repo.slug: Down("no route") for repo in settings.repos}
    memory = rounds(settings, {}).memory
    told = []
    for now in (1000, 1000 + OUTAGE - 1, 1000 + OUTAGE, 1000 + 2 * OUTAGE):
        memory = advance(settings, memory, CLAIMS, reader(down), now).memory
        told.append([(n.to, n.kind, n.key) for n in memory.pending])
    alert = (None, "unreachable", "slimemold-poll-unreachable-1000")
    assert told == [[], [], [alert], [alert]]
    delivered = replace(memory, pending=())
    assert advance(settings, delivered, CLAIMS, reader(down), 9000).memory.pending == ()
    back = advance(settings, memory, CLAIMS, reader({}), 9000).memory
    assert (back.unreachable_since, back.outage_told) == (None, False)


def test_one_repo_answering_is_not_an_outage(settings: Settings) -> None:
    partly: Views = {"o/stewards": Down("no route")}
    memory = rounds(settings, {}).memory
    later = advance(settings, memory, CLAIMS, reader(partly), 1000 + 2 * OUTAGE)
    assert later.memory.unreachable_since is None
    assert [line["status"] for line in later.lines] == ["unreachable"]


def test_memory_survives_the_file(tmp_path: Path, settings: Settings) -> None:
    asked = pull(
        requested=frozenset({"maintainer"}),
        mergeable="CONFLICTING",
        reviews=(Review("rev", "CHANGES_REQUESTED", "h2"),),
        head="h2",
    )
    found = rounds(settings, {"o/stewards": snap(pull())}, {"o/stewards": snap(asked)})
    assert [n.kind for n in found.memory.pending] == ["changes", "conflict"]
    assert found.memory.repos["o/stewards"].pulls[7].answered == ("rev:h2",)
    path = tmp_path / "state" / "poll.json"
    assert load(path) is None
    save(path, found.memory)
    assert load(path) == found.memory


def changed(change: Callable[[dict[str, object]], None]) -> str:
    pending = (Notice("enki", "red", "o/stewards", 7, "h1"),)
    data = encode(Memory({"o/stewards": RepoMemory(pulls={7: Seen()})}, {"enki": 1}, pending))
    change(data)
    return json.dumps(data)


def at(data: dict[str, object], *keys: object) -> dict[str, object]:
    found: object = data
    for key in keys:
        found = found[key]  # type: ignore[index]
    assert isinstance(found, dict)
    return found


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.update(version=2),
        lambda data: data.update(later="x"),
        lambda data: data.update(turns={"enki": "1"}),
        lambda data: data.update(resume=3),
        lambda data: data.update(pending=[{"to": "enki"}]),
        lambda data: at(data, "pending", 0).pop("kind") and None,
        lambda data: at(data, "pending", 0).update(tries="1"),
        lambda data: at(data, "repos", "o/stewards").update(merged_at=None),
        lambda data: at(data, "repos", "o/stewards", "pulls", "7").update(conflicted=1),
        lambda data: at(data, "repos", "o/stewards", "pulls", "7").update(answered=[1]),
        lambda data: at(data, "repos", "o/stewards", "pulls").update(x={}),
    ],
)
def test_memory_that_cannot_be_read_is_refused_and_left_alone(
    tmp_path: Path, change: Callable[[dict[str, object]], None]
) -> None:
    path = tmp_path / "poll.json"
    path.write_text(changed(change))
    before = path.read_text()
    with pytest.raises(ValueError, match="unreadable poll memory; nothing sent"):
        load(path)
    assert path.read_text() == before


def test_memory_written_before_a_field_existed_still_loads() -> None:
    def older(data: dict[str, object]) -> None:
        del at(data, "repos", "o/stewards", "pulls", "7")["unclaimed"]
        del data["outage_told"]

    assert decode(json.loads(changed(older))) == decode(json.loads(changed(lambda data: None)))


def test_memory_that_is_not_json_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "poll.json"
    path.write_text("{")
    with pytest.raises(ValueError, match="unreadable poll memory"):
        load(path)


def step(settings: Settings, memory: Memory | None, views: Views, now: int = 1000) -> Round:
    return advance(settings, memory, CLAIMS, reader(views), now)


def after(settings: Settings, *views: Views) -> tuple[list[tuple[str | None, str]], list[object]]:
    found = rounds(settings, *views)
    ready = [(n.to, n.kind) for n in found.ready]
    return ready, [line["trigger"] for line in found.lines if line["status"] == "withdrawn"]


def project(*pulls: Pull, **more: object) -> Views:
    return {"o/project": replace(snap(*pulls), **more)}  # type: ignore[arg-type]


RED = pull(checks="FAILURE")
WAITING = ("enki", "review")


def test_a_queued_review_is_withdrawn_once_the_pull_request_is_the_owners_alone(
    settings: Settings,
) -> None:
    alone = replace(settings, repos=tuple(replace(r, requested="alone") for r in settings.repos))
    asked = pull(head="h2", requested=frozenset({"maintainer"}))
    found = rounds(alone, project(), project(pull(head="h2")), project(asked))
    assert [(n.to, n.kind) for n in found.memory.pending] == [(None, "maintainer")]
    assert found.ready == found.memory.pending
    assert [line["trigger"] for line in found.lines] == ["poll:o/project#7:review:h2"]


@pytest.mark.parametrize(
    "later",
    [
        pull(head="h3", draft=True),
        pull(head="h2", reviews=(Review("rev", "APPROVED", "h2"),)),
        pull(head="h2", draft=True),
        None,
    ],
)
def test_a_queued_review_that_no_longer_holds_is_withdrawn(
    settings: Settings, later: Pull | None
) -> None:
    views = project(*([later] if later else []))
    ready, withdrawn = after(settings, project(), project(pull(head="h2")), views)
    assert (ready, withdrawn) == ([], ["poll:o/project#7:review:h2"])


def test_a_queued_review_follows_the_head(settings: Settings) -> None:
    found = rounds(settings, project(), project(pull(head="h2")), project(pull(head="h3")))
    assert [n.trigger_id for n in found.ready] == ["poll:o/project#7:review:h3"]


def test_a_queued_review_is_withdrawn_when_its_reviewer_may_no_longer_review(
    settings: Settings,
) -> None:
    queued_once = rounds(settings, project(), project(pull(head="h2")))
    moved = replace(settings, reviewers={**settings.reviewers, "lead-a": ("brigid",)})
    found = step(moved, queued_once.memory, project(pull(head="h2")))
    assert [line["status"] for line in found.lines] == ["withdrawn"]
    assert [(n.to, n.kind) for n in found.ready] == [("brigid", "review")]


@pytest.mark.parametrize(
    ("first", "later", "kind"),
    [
        (RED, pull(), "red"),
        (pull(mergeable="CONFLICTING"), pull(), "conflict"),
        (
            pull(reviews=(Review("rev", "CHANGES_REQUESTED", "h1"),)),
            pull(reviews=(Review("rev", "DISMISSED", "h1"),)),
            "changes",
        ),
    ],
)
def test_a_queued_author_notice_is_withdrawn_when_it_is_no_longer_true(
    settings: Settings, first: Pull, later: Pull, kind: str
) -> None:
    ready, withdrawn = after(settings, project(), project(first), project(later))
    assert f"poll:o/project#7:{kind}:h1" in withdrawn
    assert ("lead-a", kind) not in ready


@pytest.mark.parametrize(
    "unsure",
    [
        project(pull(mergeable="UNKNOWN")),
        project(replace(pull(mergeable="CONFLICTING"), complete=False)),
        project(truncated=True),
        {"o/project": Down("no route")},
    ],
)
def test_a_notice_that_cannot_be_checked_this_run_waits(settings: Settings, unsure: Views) -> None:
    queued_once = rounds(settings, project(), project(pull(mergeable="CONFLICTING")))
    conflict = [n for n in queued_once.memory.pending if n.kind == "conflict"]
    found = step(settings, replace(queued_once.memory, pending=tuple(conflict)), unsure)
    assert found.memory.pending == tuple(conflict)
    assert found.ready == ()


def test_a_merge_is_sent_even_when_its_repo_was_not_read(settings: Settings) -> None:
    merged = project(merges=(Merge(4, "dev", "2026-01-02T00:00:00Z"),))
    found = rounds(settings, project(), merged, {"o/project": Down("no route")})
    assert [(n.to, n.kind) for n in found.ready] == [("lead-a", "merged"), ("rollout", "merged")]


def test_other_queued_notices_are_withdrawn_when_they_stop_being_true(settings: Settings) -> None:
    stray = pull(number=9)
    unclaimed = {"o/stewards": snap(stray)}
    told = rounds(settings, {}, unclaimed, unclaimed, unclaimed)
    assert [(n.to, n.kind) for n in told.ready] == [("enki", "unclaimed"), ("brigid", "unclaimed")]
    claimed_now = advance(
        settings, told.memory, {"o/stewards": {9: "brigid"}}, reader(unclaimed), 1000
    )
    assert [n.kind for n in claimed_now.ready] == ["review"]
    waiting = {"o/guarded": snap(pull(number=3))}
    reviewed = {
        "o/guarded": snap(pull(number=3, reviews=(Review("maintainer", "APPROVED", "h1"),)))
    }
    assert after(settings, {}, waiting, reviewed) == ([], ["poll:o/guarded#3:maintainer:1"])
    red_main = {"o/project": replace(snap(), main_checks="FAILURE")}
    assert after(settings, {}, red_main, {"o/project": replace(snap(), main="m2")}) == (
        [],
        ["poll:o/project:red-main:m1"],
    )


def test_an_alert_still_waiting_is_withdrawn_when_the_pull_request_is_merged_unreviewed(
    settings: Settings,
) -> None:
    waiting = {"o/guarded": snap(pull(number=3))}
    merged = {"o/guarded": snap(merges=(Merge(3, "dev", "2026-01-02T00:00:00Z"),))}
    found = rounds(settings, {}, waiting, merged)
    assert [line["trigger"] for line in found.lines if line["status"] == "withdrawn"] == [
        "poll:o/guarded#3:maintainer:1"
    ]
    assert [(n.to, n.kind, n.number) for n in found.memory.pending] == [("lead-b", "merged", 3)]
    assert found.memory.repos["o/guarded"].pulls == {}
    assert not found.failed


def test_a_standing_fault_fails_only_the_run_that_first_meets_it(settings: Settings) -> None:
    bad: Views = {"o/project": ValueError("no GitHub token")}
    worse: Views = {"o/project": ValueError("GitHub refused the query")}
    memory = rounds(settings, {}).memory
    failed = []
    for views in (bad, bad, worse, {}, bad):
        found = step(settings, memory, views)
        failed.append(found.failed)
        memory = found.memory
    assert failed == [True, False, True, False, True]


def test_a_repository_going_from_a_read_error_to_withheld_checks_fails_once_more(
    settings: Settings,
) -> None:
    error: Views = {"o/project": ValueError("GitHub refused the query")}
    withheld: Views = {"o/project": replace(snap(pull()), main_checks=WITHHELD)}
    memory = rounds(settings, {}).memory
    failed = []
    for views in (error, error, withheld, withheld, {}, withheld):
        found = step(settings, memory, views)
        failed.append(found.failed)
        memory = found.memory
    assert failed == [True, False, True, False, False, True]


def test_a_cut_list_of_merges_and_withheld_checks_are_one_fault_with_both_reasons(
    settings: Settings,
) -> None:
    both = project(pull(), main_checks=WITHHELD, merges_cut=True)
    found = step(settings, rounds(settings, {}).memory, both)
    assert (found.failed, found.memory.faults) == (
        True,
        {"o/project": f"{CUT}; {WITHHELD_FAULT}"},
    )


def test_withheld_checks_are_logged_on_every_run_that_meets_them(settings: Settings) -> None:
    withheld = replace(snap(pull(checks=WITHHELD)), main_checks=WITHHELD)
    first = step(settings, None, {"o/project": withheld})
    again = step(settings, first.memory, {"o/project": withheld})
    clear = step(settings, again.memory, {})
    row = {"event": "poll", "status": "checks-withheld", "repo": "o/project", "commits": 2}
    assert [line for line in first.lines if line["status"] == "checks-withheld"] == [row]
    assert [line for line in again.lines if line["status"] == "checks-withheld"] == [row]
    assert [line["status"] for line in clear.lines] == []
    assert (first.failed, again.failed, clear.failed) == (True, False, False)
    assert clear.memory.faults == {}


def test_a_cut_list_of_merges_fails_the_first_run_it_is_met(settings: Settings) -> None:
    cut = project(merges_cut=True)
    first = step(settings, rounds(settings, {}).memory, cut)
    again = step(settings, first.memory, cut)
    assert (first.failed, again.failed) == (True, False)
    assert [line["status"] for line in again.lines] == ["incomplete"]


def test_faults_survive_the_file(tmp_path: Path, settings: Settings) -> None:
    found = rounds(settings, {}, {"o/project": ValueError("no GitHub token")})
    save(tmp_path / "poll.json", found.memory)
    assert load(tmp_path / "poll.json") == found.memory
    assert found.memory.faults == {"o/project": "no GitHub token"}
    odd = {**encode(found.memory), "faults": {"o/project": 1}}
    (tmp_path / "poll.json").write_text(json.dumps(odd))
    with pytest.raises(ValueError, match="unreadable poll memory"):
        load(tmp_path / "poll.json")


def test_a_queued_review_is_withdrawn_when_checks_fail_on_the_same_head(settings: Settings) -> None:
    ready, withdrawn = after(
        settings, project(), project(pull(head="h2")), project(pull(head="h2", checks="FAILURE"))
    )
    assert (ready, withdrawn) == ([("lead-a", "red")], ["poll:o/project#7:review:h2"])


def test_an_earlier_round_for_the_owner_gives_way_to_the_next(settings: Settings) -> None:
    first, second = ({"o/guarded": snap(pull(number=3, head=head))} for head in ("h1", "h2"))
    found = rounds(settings, {}, first, second)
    assert [n.key for n in found.ready] == ["guarded-pr-3-review-2"]
    assert [line["trigger"] for line in found.lines] == ["poll:o/guarded#3:maintainer:1"]


def test_a_queued_author_notice_is_withdrawn_when_the_lead_changes(settings: Settings) -> None:
    queued_once = rounds(settings, project(), project(RED))
    handed = replace(
        settings,
        repos=tuple(replace(r, lead="lead-b") if r.lead == "lead-a" else r for r in settings.repos),
        reviewers={**settings.reviewers, "lead-b": ("enki",)},
    )
    found = step(handed, queued_once.memory, project(RED))
    assert found.memory.pending == ()
    assert [line["trigger"] for line in found.lines] == ["poll:o/project#7:red:h1"]


def test_a_queued_review_is_withdrawn_when_nobody_may_review_anymore(settings: Settings) -> None:
    queued_once = rounds(settings, project(), project(pull(head="h2")))
    nobody = replace(settings, reviewers={"enki": ("brigid",), "brigid": ("enki",)})
    found = step(nobody, queued_once.memory, project(pull(head="h2")))
    assert found.memory.pending == ()
    assert [(line["status"], line.get("kind")) for line in found.lines] == [
        ("noted", "no-reviewer"),
        ("withdrawn", None),
    ]


def test_a_fault_met_before_the_first_look_fails_only_one_run(settings: Settings) -> None:
    bad: Views = {"o/project": ValueError("GitHub refused the query")}
    memory: Memory | None = None
    failed = []
    for _ in range(3):
        found = step(settings, memory, bad)
        failed.append(found.failed)
        memory = found.memory
    assert failed == [True, False, False]


def test_an_outage_alert_that_was_not_sent_is_withdrawn_when_github_answers(
    settings: Settings,
) -> None:
    down: Views = {repo.slug: Down("no route") for repo in settings.repos}
    memory = rounds(settings, {}).memory
    for now in (1000, 1000 + OUTAGE):
        memory = step(settings, memory, down, now).memory
    assert [n.kind for n in memory.pending] == ["unreachable"]
    back = step(settings, memory, {}, 9000)
    assert (back.memory.pending, back.ready) == ((), ())
    assert [line["status"] for line in back.lines] == ["withdrawn"]


def test_an_owner_alert_is_withdrawn_when_they_comment_and_told_again_on_a_new_head(
    settings: Settings,
) -> None:
    waiting = {"o/guarded": snap(pull(number=3))}
    commented = pull(number=3, reviews=(Review("maintainer", "COMMENTED", "h1"),))
    quiet = rounds(settings, {}, waiting, {"o/guarded": snap(commented)})
    assert (quiet.memory.pending, quiet.ready) == ((), ())
    again = step(settings, quiet.memory, {"o/guarded": snap(replace(commented, head="h2"))})
    assert [n.key for n in again.ready] == ["guarded-pr-3-review-2"]


def handed_to(settings: Settings, lead: str) -> Settings:
    return replace(
        settings,
        repos=tuple(replace(r, lead=lead) if r.lead == "lead-a" else r for r in settings.repos),
        reviewers={**settings.reviewers, lead: ("enki",)},
    )


def test_a_queued_merge_stops_for_recipients_no_longer_in_the_config(settings: Settings) -> None:
    merged = project(merges=(Merge(4, "dev", "2026-01-02T00:00:00Z"),))
    queued_once = rounds(settings, project(), merged)
    found = step(handed_to(settings, "lead-b"), queued_once.memory, project())
    assert [(n.to, n.kind) for n in found.ready] == [("rollout", "merged")]
    delivered = replace(queued_once.memory, pending=queued_once.memory.pending[1:])
    unwatched = replace(settings, repos=tuple(replace(r, merged=()) for r in settings.repos))
    assert step(unwatched, delivered, project()).memory.pending == ()
    gone = replace(settings, repos=tuple(r for r in settings.repos if r.slug != "o/project"))
    assert step(gone, queued_once.memory, {}).memory.pending == ()


def test_an_open_conflict_reaches_the_new_lead(settings: Settings) -> None:
    conflicting = project(pull(mergeable="CONFLICTING", checks="PENDING"))
    queued_once = rounds(settings, project(), conflicting)
    moved = handed_to(settings, "lead-b")
    first = step(moved, queued_once.memory, conflicting)
    assert [n.to for n in first.memory.pending if n.kind == "conflict"] == []
    second = step(moved, first.memory, conflicting)
    assert [n.to for n in second.ready if n.kind == "conflict"] == ["lead-b"]


def test_a_red_main_one_owner_has_is_told_to_another_only_when_that_owner_leaves(
    settings: Settings,
) -> None:
    red_main = {"o/stewards": replace(snap(), main_checks="FAILURE")}
    told = rounds(settings, {}, red_main)
    assert [n.to for n in told.memory.pending] == ["enki"]
    delivered = replace(mark_told(told.memory, told.memory.pending[0]), pending=())

    def owned_by(*owners: str) -> Settings:
        repos = tuple(replace(r, owners=owners) if r.owners else r for r in settings.repos)
        return replace(settings, repos=repos)

    for others in (("lu-ban", "brigid", "enki"), ("enki",)):
        kept = step(owned_by(*others), delivered, red_main)
        assert kept.memory.pending == ()
    left = step(owned_by("brigid"), delivered, red_main)
    assert [(n.to, n.kind) for n in left.memory.pending] == [("brigid", "red-main")]


def test_a_red_main_notice_still_waiting_stays_with_its_owner_when_the_owners_change(
    settings: Settings,
) -> None:
    red_main = {"o/stewards": replace(snap(), main="m", main_checks="FAILURE")}
    waiting = rounds(settings, {}, red_main)
    assert [n.to for n in waiting.memory.pending] == ["enki"]
    more = replace(
        settings,
        repos=tuple(
            replace(r, owners=("lu-ban", "brigid", "enki")) if r.owners else r
            for r in settings.repos
        ),
    )
    for _ in range(2):
        waiting = step(more, waiting.memory, red_main)
        assert [(n.to, n.kind) for n in waiting.memory.pending] == [("enki", "red-main")]
    assert [line for line in waiting.lines if line["status"] == "withdrawn"] == []


def test_only_a_notice_for_this_red_commit_in_this_repo_holds_its_owner(
    settings: Settings,
) -> None:
    stewards = next(r for r in settings.repos if r.slug == "o/stewards")
    pending = (
        Notice("enki", "red-main", "o/stewards", None, "m1"),
        Notice("brigid", "red-main", "o/stewards", None, "m0"),
        Notice("lu-ban", "red-main", "o/project", None, "m1"),
        Notice("lead-a", "red", "o/stewards", 7, "m1"),
        Notice(None, "red-main", "o/stewards", None, "m1"),
    )
    assert assigned(pending, stewards, snap()) == ("enki",)
    written = Notice("brigid", "red-main", "o/stewards", None, "m1", message="cb_1")
    later = Notice("lu-ban", "red-main", "o/stewards", None, "m1", message="cb_2")
    assert assigned((*pending, written, later), stewards, snap()) == ("brigid", "lu-ban", "enki")


def test_a_red_main_follows_a_changed_lead(settings: Settings) -> None:
    red_main = {"o/project": replace(snap(), main_checks="FAILURE")}
    queued_once = rounds(settings, {}, red_main)
    moved = handed_to(settings, "lead-b")
    first = step(moved, queued_once.memory, red_main)
    second = step(moved, first.memory, red_main)
    assert [(n.to, n.kind) for n in second.ready] == [("lead-b", "red-main")]


def test_a_claimant_outside_the_owners_keeps_its_merge_and_red_main(settings: Settings) -> None:
    claims = {"o/stewards": {7: "lu-ban"}}
    opened = {"o/stewards": snap(pull())}
    merged = {
        "o/stewards": replace(
            snap(merges=(Merge(7, "dev", "2026-01-02T00:00:00Z"),)),
            main="m2",
            main_checks="FAILURE",
            main_pull=7,
        )
    }
    memory = advance(settings, None, claims, reader(opened), 1000).memory
    found = advance(settings, memory, claims, reader(merged), 1000)
    assert sorted((n.to, n.kind) for n in found.ready) == [
        ("lu-ban", "merged"),
        ("lu-ban", "red-main"),
    ]


def test_queued_notices_to_owners_who_left_are_withdrawn(settings: Settings) -> None:
    stray = {"o/stewards": snap(pull(number=9))}
    red_main = {"o/stewards": replace(snap(pull(number=9)), main_checks="FAILURE")}
    told = rounds(settings, {}, stray, stray, red_main)
    assert sorted({n.to for n in told.memory.pending if n.to}) == ["brigid", "enki"]
    fewer = replace(
        settings,
        repos=tuple(replace(r, owners=("enki",)) if r.owners else r for r in settings.repos),
    )
    found = step(fewer, told.memory, red_main)
    assert sorted({(n.to, n.kind) for n in found.memory.pending}) == [
        ("enki", "red-main"),
        ("enki", "unclaimed"),
    ]


def test_an_undelivered_notice_comes_back_when_its_cause_returns(settings: Settings) -> None:
    def kinds(*views: Views) -> list[list[str]]:
        memory: Memory | None = None
        seen = []
        for view in views:
            found = step(settings, memory, view)
            seen.append(sorted(n.kind for n in found.ready))
            memory = found.memory
        return seen

    green, red = project(pull()), project(RED)
    assert kinds(project(), red, green, red) == [[], ["red"], ["review"], ["red"]]
    waiting = {"o/guarded": snap(pull(number=3))}
    failing = {"o/guarded": snap(pull(number=3, checks="FAILURE"))}
    assert kinds({}, waiting, failing, waiting) == [[], ["maintainer"], ["red"], ["maintainer"]]
    main_red = {"o/guarded": replace(snap(), main_checks="FAILURE")}
    assert kinds({}, main_red, {}, main_red) == [[], ["red-main"], [], ["red-main"]]


@pytest.mark.parametrize("unfinished", [{"merges_cut": True}, {"main_checks": UNREAD}])
def test_a_repo_that_was_not_read_to_the_end_is_read_first_next_time(
    settings: Settings, unfinished: dict[str, Any]
) -> None:
    first = rounds(settings, {}).memory
    cut = step(settings, first, {"o/guarded": replace(snap(), **unfinished)})
    assert cut.memory.resume == "o/guarded"
    asked: list[str] = []

    def read(repo: Repo, since: str | None) -> Snapshot:
        asked.append(repo.slug)
        return snap()

    again = advance(settings, cut.memory, CLAIMS, Reader(read, Down, lambda: False), 1000)
    assert asked == ["o/guarded", "o/stewards", "o/project"]
    assert again.memory.resume is None


def test_a_red_main_reaches_the_owner_who_replaces_the_lead(settings: Settings) -> None:
    red_main = {"o/project": replace(snap(), main_checks="FAILURE")}
    queued_once = rounds(settings, {}, red_main)
    owned = replace(
        settings,
        repos=tuple(
            replace(r, lead=None, owners=("brigid",)) if r.lead == "lead-a" else r
            for r in settings.repos
        ),
    )
    found = step(owned, queued_once.memory, red_main)
    assert [(n.to, n.kind) for n in found.ready] == [("brigid", "red-main")]
    assert [line["status"] for line in found.lines] == ["withdrawn"]


def test_a_claim_on_another_pull_request_keeps_nobody_eligible(settings: Settings) -> None:
    claims = {"o/stewards": {8: "lu-ban"}}
    watched = replace(
        settings,
        repos=tuple(replace(r, merged=("lu-ban",)) if r.owners else r for r in settings.repos),
    )
    merged = {"o/stewards": snap(merges=(Merge(7, "dev", "2026-01-02T00:00:00Z"),))}
    memory = advance(watched, None, claims, reader({}), 1000).memory
    queued_once = advance(watched, memory, claims, reader(merged), 1000)
    assert [(n.to, n.number) for n in queued_once.memory.pending] == [("lu-ban", 7)]
    found = advance(settings, queued_once.memory, claims, reader(merged), 1000)
    assert found.memory.pending == ()
    red = {"o/stewards": replace(snap(), main_checks="FAILURE", main_pull=7)}
    told_owners = advance(settings, memory, claims, reader(red), 1000)
    fewer = replace(
        settings,
        repos=tuple(
            replace(r, owners=("enki", "lu-ban")) if r.owners else r for r in settings.repos
        ),
    )
    assert [n.to for n in told_owners.memory.pending] == ["enki"]
    assert sorted(
        n.to or "" for n in advance(fewer, told_owners.memory, claims, reader(red), 1000).ready
    ) == ["enki"]


def test_who_was_told_of_a_red_main_survives_the_file(tmp_path: Path, settings: Settings) -> None:
    red_main = {"o/stewards": replace(snap(), main_checks="FAILURE")}
    found = rounds(settings, {}, red_main)
    heard = mark_told(found.memory, found.memory.pending[0])
    save(tmp_path / "poll.json", heard)
    assert load(tmp_path / "poll.json") == heard
    assert heard.repos["o/stewards"].red_main_told == ("enki",)


def test_a_main_that_was_red_at_the_first_look_tells_nobody(settings: Settings) -> None:
    red_main = {"o/stewards": replace(snap(), main_checks="FAILURE")}
    assert rounds(settings, red_main, red_main).memory.pending == ()


def test_a_late_delivery_for_an_older_commit_does_not_count_for_the_new_one(
    settings: Settings,
) -> None:
    red_main = {"o/stewards": replace(snap(), main_checks="FAILURE")}
    old = rounds(settings, {}, red_main)
    newer = step(
        settings, old.memory, {"o/stewards": replace(snap(), main="m2", main_checks="FAILURE")}
    )
    late = mark_told(newer.memory, old.memory.pending[0])
    assert late.repos["o/stewards"].red_main_told == ()


def test_an_owner_who_stops_watching_merges_loses_the_queued_one(settings: Settings) -> None:
    watching = replace(
        settings,
        repos=tuple(replace(r, merged=("enki",)) if r.owners else r for r in settings.repos),
    )
    merged = {"o/stewards": snap(merges=(Merge(9, "dev", "2026-01-02T00:00:00Z"),))}
    queued_once = rounds(watching, {}, merged)
    assert [(n.to, n.number) for n in queued_once.ready] == [("enki", 9)]
    found = step(settings, queued_once.memory, merged)
    assert (found.memory.pending, found.ready) == ((), ())


def test_a_notice_whose_message_was_stored_is_kept_for_its_receipt(settings: Settings) -> None:
    def stored(memory: Memory) -> Memory:
        kept = tuple(replace(n, message="cb_0123456789ab") for n in memory.pending)
        return replace(memory, pending=kept)

    red_main = {"o/project": replace(snap(), main_checks="FAILURE")}
    written = stored(rounds(settings, {}, red_main).memory)
    green = step(settings, written, {})
    assert (green.memory.pending, green.ready, green.lines) == (written.pending, (), ())
    red_again = step(settings, green.memory, red_main)
    assert (red_again.memory.pending, red_again.ready) == (written.pending, written.pending)
    review = stored(rounds(settings, project(), project(pull(head="h2"))).memory)
    red = step(settings, review, project(pull(head="h2", checks="FAILURE")))
    again = step(settings, red.memory, project(pull(head="h2")))
    assert again.memory.pending == review.pending


SELECTING = """
dev = "dev"
review = "rev"
maintainer = "maintainer"
alerts_room = "alerts"

[reviewers]
lead = ["moss", "reed"]

[repo."o/first"]
lead = "lead"
requested = "alone"

[repo."o/second"]
lead = "lead"
"""
Selected = dict[tuple[object, object], object]


def selections(tmp_path: Path, memory: Memory, views: Mapping[str, Snapshot]) -> list[Selected]:
    path = tmp_path / "selecting.toml"
    path.write_text(SELECTING)
    settings = load_poll(path)
    assert settings is not None
    lines, _ = survey(
        settings, lambda repo: views.get(repo.slug, snap()), Down, lambda: False, known(memory, {})
    )
    preview: Selected = {
        (line["repo"], line["number"]): line["to"] for line in lines if line.get("kind") == "review"
    }
    after = advance(settings, memory, {}, reader(views), 2000)
    scheduled: Selected = {
        (n.repo, n.number): [n.to] for n in after.memory.pending if n.kind == "review"
    }
    return [preview, scheduled]


def test_the_preview_selects_as_the_next_run_after_a_withdrawn_maintainer_request(
    tmp_path: Path,
) -> None:
    held = RepoMemory(pulls={7: Seen(maintainer_involved=True)})
    memory = Memory({"o/first": held, "o/second": RepoMemory()})
    views = {"o/first": snap(pull(), pull(number=8))}
    expected: Selected = {("o/first", 8): ["moss"]}
    assert selections(tmp_path, memory, views) == [expected, expected]


def test_the_preview_selects_in_the_order_the_next_run_resumes_in(tmp_path: Path) -> None:
    memory = Memory({"o/first": RepoMemory(), "o/second": RepoMemory()}, resume="o/second")
    views = {"o/first": snap(pull()), "o/second": snap(pull(number=8))}
    expected: Selected = {("o/second", 8): ["moss"], ("o/first", 7): ["reed"]}
    assert selections(tmp_path, memory, views) == [expected, expected]


def test_known_carries_what_decides_who_reviews() -> None:
    stored = Seen("enki", "brigid", "h1", "h0", maintainer_involved=True, unclaimed=2)
    memory = Memory(
        {"o/stewards": RepoMemory(pulls={7: stored, 8: Seen()}), "o/project": RepoMemory()},
        {"enki": 2},
        resume="o/project",
    )
    claims = {"o/stewards": {8: "enki"}}
    kept = {7: Seen("enki", "brigid", maintainer_involved=True), 8: Seen()}
    assert known(memory, claims) == Known(
        claims, {"o/stewards": kept, "o/project": {}}, {"enki": 2}, "o/project"
    )
    assert known(None, claims) == Known(claims)


def test_maintainer_notices_off_drops_pending_notice_and_hides_preview(tmp_path: Path) -> None:
    head = 'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
    table = '[repo."o/first"]\nlead = "lead"\nreview = "author"\n'
    on_path = tmp_path / "on.toml"
    off_path = tmp_path / "off.toml"
    on_path.write_text(head + table)
    off_path.write_text(head + "maintainer_notices = false\n" + table)
    on_settings = load_poll(on_path)
    off_settings = load_poll(off_path)
    assert on_settings is not None and off_settings is not None

    asked = pull(requested=frozenset({"maintainer"}))
    views = {"o/first": snap(asked)}

    on_lines, _ = survey(on_settings, lambda repo: views[repo.slug], Down, lambda: False)
    off_lines, _ = survey(off_settings, lambda repo: views[repo.slug], Down, lambda: False)
    assert [line["kind"] for line in on_lines] == ["maintainer"]
    assert off_lines == []

    pending_maintainer = Notice(None, "maintainer", "o/first", 7, "1", "first-pr-7-review")
    pending_outage = Notice(None, "unreachable", "", None, "1000", "github-poll-unreachable")
    seed = Memory(
        {
            "o/first": RepoMemory(
                pulls={
                    7: Seen(maintainer_head=asked.head, maintainer_rounds=1, maintainer_asked=True)
                }
            )
        },
        pending=(pending_maintainer, pending_outage),
        unreachable_since=1000,
    )
    after_outage = advance(off_settings, seed, {}, reader({"o/first": Down("offline")}), 2000)
    assert [(n.kind, n.key) for n in after_outage.ready] == [
        ("unreachable", "github-poll-unreachable")
    ]
    assert after_outage.memory.pending == (pending_outage,)
    assert after_outage.memory.repos["o/first"].pulls[7].maintainer_head == asked.head

    after_back_on = advance(on_settings, after_outage.memory, {}, reader(views), 3000)
    assert after_back_on.ready == ()
