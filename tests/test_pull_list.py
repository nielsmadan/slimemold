import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold import pull_list
from slimemold.poll import (
    WITHHELD,
    Closed,
    Listed,
    Merge,
    Pull,
    PullState,
    Repo,
    Review,
    Seen,
    Settings,
    Snapshot,
    load_settings,
    observe_pull,
)
from slimemold.pull_list import WINDOW, Entry, Reading, Waiting, refreshed, waiting_for

CONFIG = """
dev = "dev"
review = "rev"
maintainer = "keeper"
alerts_room = "alerts"

[reviewers]
alder = ["birch", "cedar"]
birch = ["alder"]
lead-a = ["alder", "birch"]

[repo."o/shared"]
owners = ["alder", "birch"]

[repo."o/project"]
lead = "lead-a"

[repo."o/guarded"]
lead = "lead-g"
review = "maintainer"

[repo."o/alone"]
lead = "lead-a"
requested = "alone"
"""
NOW = 1_800_000_000
DAY = 86400
HEAD = "a" * 40


def iso(at: int) -> str:
    return f"{datetime.fromtimestamp(at, UTC):%Y-%m-%dT%H:%M:%SZ}"


def listed(**changes: object) -> Listed:
    base = Listed("A title", None, iso(NOW - 3 * DAY), iso(NOW - DAY))
    return replace(base, **changes)  # type: ignore[arg-type]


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
    base = Pull(7, "dev", False, HEAD, "SUCCESS", "MERGEABLE", frozenset(), (), listed=listed())
    return replace(base, **changes)  # type: ignore[arg-type]


def approved(state: str = "APPROVED", by: str = "rev", commit: str = HEAD) -> tuple[Review, ...]:
    return (Review(by, state, commit),)


WAITING = [
    pytest.param("o/guarded", pull(), Seen(), None, ("maintainer", "keeper"), id="maintainer"),
    pytest.param(
        "o/project",
        pull(reviews=approved(), requested=frozenset({"keeper"})),
        Seen(),
        None,
        ("maintainer", "keeper"),
        id="maintainer-after-review",
    ),
    pytest.param(
        "o/project", pull(), Seen(reviewer="birch"), None, ("reviewer", "birch"), id="reviewer"
    ),
    pytest.param(
        "o/project",
        pull(checks="PENDING"),
        Seen(reviewer="cedar"),
        None,
        ("reviewer", None),
        id="reviewer-not-allowed",
    ),
    pytest.param("o/project", pull(checks="FAILURE"), Seen(), None, ("checks", "lead-a"), id="red"),
    pytest.param(
        "o/shared",
        pull(checks="ERROR"),
        Seen(),
        "birch",
        ("checks", "birch"),
        id="red-to-retired-claim",
    ),
    pytest.param(
        "o/project",
        pull(draft=True, checks="PENDING"),
        Seen(),
        None,
        ("checks", None),
        id="draft-checks-running",
    ),
    pytest.param(
        "o/project",
        pull(reviews=approved(), checks="EXPECTED"),
        Seen(),
        None,
        ("checks", None),
        id="approved-checks-running",
    ),
    pytest.param(
        "o/project",
        pull(mergeable="CONFLICTING"),
        Seen(),
        None,
        ("conflict", "lead-a"),
        id="conflict",
    ),
    pytest.param(
        "o/guarded",
        pull(mergeable="CONFLICTING"),
        Seen(),
        None,
        ("conflict", "lead-g"),
        id="conflict-before-maintainer",
    ),
    pytest.param(
        "o/guarded",
        pull(mergeable="UNKNOWN"),
        Seen(),
        None,
        ("maintainer", "keeper"),
        id="undecided-with-no-conflict-remembered",
    ),
    pytest.param(
        "o/guarded",
        pull(mergeable="UNKNOWN"),
        Seen(conflicted=True),
        None,
        ("conflict", "lead-g"),
        id="undecided-after-a-conflict",
    ),
    pytest.param(
        "o/project",
        pull(reviews=approved("CHANGES_REQUESTED")),
        Seen(),
        None,
        ("author", "lead-a"),
        id="changes",
    ),
    pytest.param(
        "o/project", pull(draft=True), Seen(), None, ("author", "lead-a"), id="draft-green"
    ),
    pytest.param(
        "o/project", pull(reviews=approved()), Seen(), None, ("merge", "lead-a"), id="to-merge"
    ),
    pytest.param(
        "o/project",
        pull(reviews=approved(), mergeable="UNKNOWN"),
        Seen(),
        None,
        ("author", "lead-a"),
        id="mergeable-unknown",
    ),
    pytest.param("o/shared", pull(), Seen(), None, ("nobody", None), id="unclaimed"),
    pytest.param("o/shared", pull(), Seen(agent="alder"), None, ("reviewer", None), id="claimed"),
    pytest.param(
        "o/project",
        pull(reviews=approved(), checks=WITHHELD),
        Seen(),
        None,
        ("checks", None),
        id="unknown-checks-blame-no-one",
    ),
    pytest.param(
        "o/guarded",
        pull(checks=WITHHELD),
        Seen(),
        None,
        ("checks", None),
        id="unknown-checks-ask-no-maintainer",
    ),
    pytest.param(
        "o/project",
        pull(mergeable="CONFLICTING", checks=WITHHELD),
        Seen(),
        None,
        ("conflict", "lead-a"),
        id="unknown-checks-leave-a-conflict-to-its-agent",
    ),
    pytest.param(
        "o/project",
        pull(checks=WITHHELD),
        Seen(reviewer="birch"),
        None,
        ("reviewer", "birch"),
        id="unknown-checks-leave-a-review-due",
    ),
    pytest.param(
        "o/project",
        pull(checks="FAILURE", mergeable="CONFLICTING"),
        Seen(),
        None,
        ("checks", "lead-a"),
        id="red-before-conflict",
    ),
    pytest.param(
        "o/project",
        pull(mergeable="CONFLICTING", reviews=approved("CHANGES_REQUESTED")),
        Seen(),
        None,
        ("conflict", "lead-a"),
        id="conflict-before-changes",
    ),
    pytest.param(
        "o/guarded", pull(checks="FAILURE"), Seen(), None, ("checks", "lead-g"), id="guarded-red"
    ),
    pytest.param(
        "o/guarded",
        pull(reviews=approved("COMMENTED", by="keeper")),
        Seen(),
        None,
        ("author", "lead-g"),
        id="maintainer-commented-on-head",
    ),
]


@pytest.mark.parametrize(("slug", "found", "seen", "finding_to", "expected"), WAITING)
def test_each_open_pull_request_waits_for_one_party(  # noqa: PLR0913, PLR0917
    settings: Settings,
    slug: str,
    found: Pull,
    seen: Seen,
    finding_to: str | None,
    expected: tuple[str, str | None],
) -> None:
    assert waiting_for(settings, repo(settings, slug), found, seen, finding_to) == Waiting(
        *expected
    )


AGREE = [
    pytest.param("o/guarded", pull(), None, "maintainer", ("maintainer", "keeper"), id="room"),
    pytest.param(
        "o/alone",
        pull(requested=frozenset({"keeper"})),
        None,
        "maintainer",
        ("maintainer", "keeper"),
        id="room-alone",
    ),
    pytest.param(
        "o/project", pull(head="b" * 40), None, "review", ("reviewer", "alder"), id="review"
    ),
    pytest.param("o/project", pull(checks="FAILURE"), None, "red", ("checks", "lead-a"), id="red"),
    pytest.param(
        "o/shared", pull(checks="FAILURE"), "birch", "red", ("checks", "birch"), id="red-claim"
    ),
    pytest.param(
        "o/project",
        pull(mergeable="CONFLICTING", reviews=approved()),
        None,
        "conflict",
        ("conflict", "lead-a"),
        id="conflict",
    ),
    pytest.param(
        "o/project",
        pull(reviews=approved("CHANGES_REQUESTED")),
        None,
        "changes",
        ("author", "lead-a"),
        id="changes",
    ),
    pytest.param("o/shared", pull(), None, "unclaimed", ("nobody", None), id="unclaimed"),
]


@pytest.mark.parametrize(("slug", "found", "finding_to", "notice", "expected"), AGREE)
def test_the_list_and_the_poll_s_notice_name_the_same_party(  # noqa: PLR0913, PLR0917
    settings: Settings,
    slug: str,
    found: Pull,
    finding_to: str | None,
    notice: str,
    expected: tuple[str, str | None],
) -> None:
    where = repo(settings, slug)
    events, seen, _ = observe_pull(settings, where, found, PullState(Seen(), finding_to), {})
    event = {event.kind: event for event in events}[notice]
    listed = waiting_for(settings, where, found, seen, finding_to)
    assert listed == Waiting(*expected)
    if notice == "maintainer":
        assert (event.to, event.alert) == ((), f"{slug.partition('/')[2]}-pr-7-review")
    elif notice == "unclaimed":
        assert event.to == ()
    else:
        assert event.to == (listed.who,)


def reading(settings: Settings, **changes: object) -> Reading:
    base = Reading(
        settings=settings,
        seen={},
        claims={},
        finding_targets={},
        snapshots={},
        read_at={},
        label="Pat",
        now=NOW,
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def snapshot(**changes: object) -> Snapshot:
    base = Snapshot("m", "SUCCESS", None, (), (), has_listing=True)
    return replace(base, **changes)  # type: ignore[arg-type]


def closed(number: int, days: float, author: str = "dev", **more: object) -> Closed:
    at = iso(int(NOW - days * DAY))
    return Closed(number, author, listed(closed=at, updated=at, head=HEAD, **more))


def merged(number: int, days: float, author: str = "dev") -> Merge:
    at = iso(int(NOW - days * DAY))
    return Merge(number, author, at, listed=listed(closed=at, updated=at, merged_by="dev"))


def only(stored: dict[str, Entry], slug: str = "o/project") -> list[dict[str, object]]:
    return [asdict(p) for p in stored[slug].pulls]


def test_a_read_lists_its_pull_requests_with_their_states(settings: Settings) -> None:
    body = (
        "## Reviewed\n\n⚠️ **For Pat:** Yes — protected path\\\n✅ **What:** a\\\n"
        "✅ **Why:** b\\\n✅ **Review:** c\\\n✅ **Findings:** d\\\n✅ **QA:** e\\\n"
        "⚠️ **Look closer:** No\n"
    )
    found = snapshot(
        pulls=(pull(listed=listed(body=body)), pull(number=8, author="dependabot[bot]")),
        closed=(closed(5, 2, closed_by="dev", comment="Superseded\nby #7"),),
        merges=(merged(4, 1), merged(3, 1, author="dependabot[bot]")),
    )
    stored = refreshed(
        {},
        reading(
            settings,
            snapshots={"o/project": found},
            read_at={"o/project": NOW - 5},
            seen={"o/project": {7: Seen(reviewer="alder")}},
        ),
    )
    assert (stored["o/project"].read_at, stored["o/project"].complete) == (NOW - 5, True)
    rows = only(stored)
    assert [(p["number"], p["state"], p["waiting_for"]) for p in rows] == [
        (7, "open", {"kind": "reviewer", "who": "alder"}),
        (5, "closed", {"kind": "nothing", "who": None}),
        (4, "merged", {"kind": "nothing", "who": None}),
    ]
    assert rows[0] == {
        "number": 7,
        "url": "https://github.com/o/project/pull/7",
        "title": "A title",
        "state": "open",
        "agent": "lead-a",
        "head": HEAD,
        "checks": "passing",
        "conflict": False,
        "created_at": NOW - 3 * DAY,
        "updated_at": NOW - DAY,
        "closed_at": None,
        "closed_by": None,
        "closing_comment": None,
        "merged_at": None,
        "merged_by": None,
        "answers": {"maintainer": True, "look_closer": False},
        "maintainer_text": "Yes — protected path",
        "look_closer_text": "No",
        "waiting_for": {"kind": "reviewer", "who": "alder"},
    }
    assert (rows[1]["closed_by"], rows[1]["closing_comment"], rows[1]["checks"]) == (
        "dev",
        "Superseded by #7",
        "none",
    )
    assert (rows[2]["merged_at"], rows[2]["merged_by"], rows[2]["closed_by"]) == (
        NOW - DAY,
        "dev",
        None,
    )


def test_other_people_s_text_is_cleaned_and_cut(settings: Settings) -> None:
    line = "Yes " + "x\x1b" * 150
    body = (
        f"## Reviewed\n\n⚠️ **For Pat:** {line}\n✅ **What:** a\n✅ **Why:** b\n"
        "✅ **Review:** c\n✅ **Findings:** d\n✅ **QA:** e\n⚠️ **Look closer:** No\n"
    )
    found = snapshot(
        pulls=(pull(listed=listed(title="Fix\u202e\tthe\x00 thing\n", body=body)),),
        closed=(closed(5, 1, comment="é" * 400),),
    )
    rows = only(
        refreshed({}, reading(settings, snapshots={"o/project": found}, read_at={"o/project": NOW}))
    )
    assert rows[0]["title"] == "Fix the thing"
    assert rows[0]["maintainer_text"] == ("Yes " + "x " * 150)[:199] + "…"
    assert rows[1]["closing_comment"] == "é" * 299 + "…"
    assert all(str(value).isprintable() for row in rows for value in row.values())


def test_closed_and_merged_pull_requests_are_kept_for_fourteen_days(settings: Settings) -> None:
    first = snapshot(
        closed=(*(closed(100 + n, n * 0.1) for n in range(32)), closed(9, 13)),
        merges=(merged(8, 13.5), merged(7, 1)),
    )
    stored = refreshed(
        {}, reading(settings, snapshots={"o/project": first}, read_at={"o/project": NOW})
    )
    kept = only(stored)
    assert len([p for p in kept if p["state"] == "closed"]) == 30
    assert {p["number"] for p in kept if p["state"] == "merged"} == {7, 8}
    later = reading(
        settings,
        snapshots={"o/project": snapshot(pulls=(pull(number=101),))},
        read_at={"o/project": NOW + DAY},
        now=NOW + DAY,
    )
    again = only(refreshed(stored, later))
    states = {p["number"]: p["state"] for p in again}
    assert states[101] == "open"
    assert 8 not in states
    assert states[7] == "merged"
    assert len([n for n, state in states.items() if state == "closed"]) == 29


def test_a_failed_read_keeps_the_last_good_one_and_says_so(settings: Settings) -> None:
    first = refreshed(
        {},
        reading(
            settings,
            snapshots={"o/project": snapshot(pulls=(pull(),)), "o/shared": snapshot()},
            read_at={"o/project": NOW, "o/shared": NOW},
        ),
    )
    later = reading(
        settings,
        snapshots={"o/shared": snapshot(has_listing=False)},
        read_at={"o/shared": NOW + 300},
        now=NOW + 300,
    )
    second = refreshed(first, later)
    assert (second["o/project"].read_at, second["o/project"].complete) == (NOW, False)
    assert second["o/project"].pulls == first["o/project"].pulls
    assert (second["o/shared"].read_at, second["o/shared"].complete) == (NOW, False)
    assert "o/guarded" not in second
    document = pull_list.document(settings, second, NOW + 301, pull_list.unknown_facts, ())
    assert [(r["repo"], r["read_at"], r["complete"]) for r in document["repos"]] == [  # type: ignore[attr-defined]
        ("o/shared", NOW, False),
        ("o/project", NOW, False),
        ("o/guarded", None, False),
        ("o/alone", None, False),
    ]


@pytest.mark.parametrize(
    "found",
    [
        pytest.param(snapshot(truncated=True), id="more-open"),
        pytest.param(snapshot(pulls=(pull(complete=False),)), id="reviews-unread"),
    ],
)
def test_a_cut_read_lists_what_it_read_as_incomplete(settings: Settings, found: Snapshot) -> None:
    stored = refreshed(
        {}, reading(settings, snapshots={"o/project": found}, read_at={"o/project": NOW})
    )
    assert (stored["o/project"].read_at, stored["o/project"].complete) == (NOW, False)


def since(found: Entry, now: int = NOW) -> int | None:
    return pull_list.history_since(found, now)


@pytest.mark.parametrize(
    ("found", "reached"),
    [
        pytest.param(snapshot(), NOW - WINDOW, id="whole"),
        pytest.param(snapshot(closed_cut_at=iso(NOW - DAY)), NOW - DAY + 1, id="closed-cut"),
        pytest.param(
            snapshot(merges_cut=True, merged_cut_at=iso(NOW - 2 * DAY)),
            NOW - 2 * DAY + 1,
            id="merges",
        ),
        pytest.param(
            snapshot(closed_cut_at=iso(NOW - WINDOW - 2), merged_cut_at=iso(NOW - WINDOW - 1)),
            NOW - WINDOW,
            id="older-than-the-window",
        ),
    ],
)
def test_a_first_read_states_how_far_back_its_history_reaches(
    settings: Settings, found: Snapshot, reached: int
) -> None:
    entry = read_once(settings, found, NOW, {})
    assert (entry.complete, since(entry)) == (True, reached)


def test_a_later_cut_of_closed_pull_requests_is_covered_by_what_was_kept(
    settings: Settings,
) -> None:
    first = read_once(settings, snapshot(), NOW, {})
    later = read_once(
        settings, snapshot(closed_cut_at=iso(NOW - DAY)), NOW + 300, {"o/project": first}
    )
    assert since(later, NOW + 300) == NOW + 300 - WINDOW


def test_the_agent_of_a_closed_pull_request_comes_from_its_claim_or_the_last_list(
    settings: Settings,
) -> None:
    first = refreshed(
        {},
        reading(
            settings,
            snapshots={"o/shared": snapshot(pulls=(pull(number=3),))},
            seen={"o/shared": {3: Seen(agent="birch")}},
            read_at={"o/shared": NOW},
        ),
    )
    later = reading(
        settings,
        snapshots={"o/shared": snapshot(closed=(closed(3, 0), closed(4, 0)))},
        claims={"o/shared": {4: "alder"}},
        read_at={"o/shared": NOW + 60},
        now=NOW + 60,
    )
    rows = only(refreshed(first, later), "o/shared")
    assert [(p["number"], p["agent"]) for p in rows] == [(4, "alder"), (3, "birch")]


def test_the_file_reads_back_what_was_written(settings: Settings, tmp_path: Path) -> None:
    found = snapshot(pulls=(pull(),), closed=(closed(5, 1, comment="ok"),), merges=(merged(4, 1),))
    stored = refreshed(
        {}, reading(settings, snapshots={"o/project": found}, read_at={"o/project": NOW})
    )
    path = tmp_path / pull_list.NAME
    pull_list.save(path, stored, "dev", "Pat")
    assert pull_list.load(path, "dev") == stored
    assert pull_list.previous(path, "dev", "Pat") == stored


BEFORE_CHANGE = (
    b'{"dev": "dev", "label": "Pat", "repos": {"o/read": {"complete": true, '
    b'"covered_from": 1799000000, "pulls": [{"agent": "lead-r", '
    b'"answers": {"look_closer": false, "maintainer": true}, "checks": "passing", '
    b'"closed_at": null, "closed_by": null, "closing_comment": null, "conflict": false, '
    b'"created_at": 1799700000, "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", '
    b'"look_closer_text": "No", "maintainer_text": "Yes \\u2014 check", "merged_at": null, '
    b'"merged_by": null, "number": 12, "state": "open", "title": "Add widget", '
    b'"updated_at": 1799900000, "url": "https://github.com/o/read/pull/12", '
    b'"waiting_for": {"kind": "maintainer", "who": "keeper"}}, {"agent": null, '
    b'"answers": {"look_closer": null, "maintainer": null}, "checks": "none", '
    b'"closed_at": 1799650000, "closed_by": "keeper", "closing_comment": "superseded", '
    b'"conflict": null, "created_at": 1799600000, "head": null, "look_closer_text": null, '
    b'"maintainer_text": null, "merged_at": null, "merged_by": null, "number": 9, '
    b'"state": "closed", "title": "Old PR", "updated_at": 1799650000, '
    b'"url": "https://github.com/o/read/pull/9", '
    b'"waiting_for": {"kind": "nothing", "who": null}}], "read_at": 1800000000}}, "version": 1}\n'
)


def test_a_list_written_before_the_change_round_trips_byte_for_byte(tmp_path: Path) -> None:
    path = tmp_path / pull_list.NAME
    path.write_bytes(BEFORE_CHANGE)
    loaded = pull_list.labelled(path, "dev")
    assert loaded is not None
    label, stored = loaded
    pull_list.save(path, stored, "dev", label)
    assert path.read_bytes() == BEFORE_CHANGE


def test_a_damaged_file_is_moved_aside_and_starts_empty(tmp_path: Path) -> None:
    path = tmp_path / pull_list.NAME
    path.write_text("{")
    with pytest.raises(ValueError, match=r"pulls\.json:"):
        pull_list.load(path, "dev")
    assert path.read_text() == "{"
    reported: list[object] = []
    assert pull_list.previous(path, "dev", "Pat", reported.append) == {}
    assert not path.exists()
    assert len(reported) == 1
    backup = getattr(reported[0], "moved_to", None)
    assert isinstance(backup, Path)
    assert backup.read_text() == "{"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("title", "bell\x07"),
        ("state", "reopened"),
        ("waiting_for", {"kind": "somebody", "who": None}),
    ],
)
def test_a_stored_pull_request_with_a_bad_value_makes_the_file_unreadable(
    settings: Settings, tmp_path: Path, key: str, value: object
) -> None:
    stored = refreshed(
        {},
        reading(
            settings, snapshots={"o/project": snapshot(pulls=(pull(),))}, read_at={"o/project": NOW}
        ),
    )
    data = json.loads(pull_list.encode(stored, "dev", "Pat"))
    data["repos"]["o/project"]["pulls"][0][key] = value
    path = tmp_path / pull_list.NAME
    path.write_text(json.dumps(data))
    assert pull_list.previous(path, "dev", "Pat") == {}


def test_a_stored_list_holding_unknown_checks_is_read_and_keeps_its_history(
    settings: Settings, tmp_path: Path
) -> None:
    first = refreshed(
        {},
        reading(
            settings,
            snapshots={"o/project": snapshot(pulls=(pull(number=3),), merges=(merged(4, 2),))},
            read_at={"o/project": NOW},
        ),
    )
    path = tmp_path / pull_list.NAME
    pull_list.save(path, first, "dev", "Pat")
    data = json.loads(path.read_text())
    (open_row,) = [p for p in data["repos"]["o/project"]["pulls"] if p["number"] == 3]
    open_row["checks"] = "unknown"
    path.write_text(json.dumps(data))
    kept = pull_list.previous(path, "dev", "Pat")
    assert sorted((p.number, p.checks) for p in kept["o/project"].pulls) == [
        (3, "unknown"),
        (4, "none"),
    ]
    behind = snapshot(
        pulls=(pull(number=3),),
        merges=(merged(9, 0),),
        merges_cut=True,
        merged_cut_at=iso(NOW - DAY),
    )
    later = refreshed(
        kept,
        reading(settings, snapshots={"o/project": behind}, read_at={"o/project": NOW + 300}),
    )
    assert sorted(p.number for p in later["o/project"].pulls) == [3, 4, 9]


def test_a_pull_request_with_unknown_checks_is_listed_as_unknown_and_read_back(
    settings: Settings, tmp_path: Path
) -> None:
    found = snapshot(pulls=(pull(checks=WITHHELD, reviews=approved()),))
    stored = refreshed(
        {}, reading(settings, snapshots={"o/project": found}, read_at={"o/project": NOW})
    )
    (row,) = stored["o/project"].pulls
    assert (row.checks, row.waiting_for) == ("unknown", Waiting("checks", None))
    path = tmp_path / pull_list.NAME
    pull_list.save(path, stored, "dev", "Pat")
    assert pull_list.load(path, "dev") == stored


def test_a_missing_file_loads_as_nothing(tmp_path: Path) -> None:
    assert pull_list.load(tmp_path / pull_list.NAME, "dev") is None
    assert pull_list.previous(tmp_path / pull_list.NAME, "dev", "Pat") == {}


def read_once(settings: Settings, found: Snapshot, at: int, before: dict[str, Entry]) -> Entry:
    later = reading(settings, snapshots={"o/project": found}, read_at={"o/project": at}, now=at)
    return refreshed(before, later)["o/project"]


def test_a_read_that_does_not_reach_the_last_one_leaves_a_gap(settings: Settings) -> None:
    first = read_once(settings, snapshot(pulls=(pull(number=3),)), NOW - 3 * DAY, {})
    gap = read_once(settings, snapshot(closed_cut_at=iso(NOW - DAY)), NOW, {"o/project": first})
    assert (gap.complete, since(gap), [p.number for p in gap.pulls]) == (True, NOW - DAY + 1, [])
    later = read_once(settings, snapshot(closed_cut_at=iso(NOW - 1)), NOW + DAY, {"o/project": gap})
    assert since(later, NOW + DAY) == NOW - DAY + 1
    healed = NOW - DAY + 1 + WINDOW
    still = read_once(
        settings, snapshot(closed_cut_at=iso(NOW + DAY - 1)), healed, {"o/project": later}
    )
    assert since(still, healed) == NOW - DAY + 1


def test_merges_read_without_a_listing_are_found_by_the_next_list(settings: Settings) -> None:
    first = read_once(settings, snapshot(), NOW, {})
    quiet = reading(
        settings,
        snapshots={"o/project": snapshot(has_listing=False)},
        read_at={"o/project": NOW + 300},
        now=NOW + 300,
    )
    kept = refreshed({"o/project": first}, quiet)["o/project"]
    assert (kept.complete, kept.read_at) == (False, NOW)
    after = read_once(settings, snapshot(), NOW + 600, {"o/project": kept})
    assert since(after, NOW + 600) == NOW + 600 - WINDOW
    busy = replace(
        quiet,
        snapshots={
            "o/project": snapshot(has_listing=False, merges=(Merge(9, "dev", iso(NOW + 200)),))
        },
    )
    missed = refreshed({"o/project": first}, busy)["o/project"]
    whole = read_once(
        settings,
        snapshot(merges=(merged(9, 0),), merged_cut_at=iso(NOW - DAY)),
        NOW + 600,
        {"o/project": missed},
    )
    assert (since(whole, NOW + 600), [p.number for p in whole.pulls]) == (NOW + 600 - WINDOW, [9])
    short = read_once(
        settings, snapshot(merged_cut_at=iso(NOW + 400)), NOW + 600, {"o/project": missed}
    )
    assert since(short, NOW + 600) == NOW + 401


def test_history_is_unknown_without_a_read(settings: Settings) -> None:
    shown = pull_list.document(settings, {}, NOW, pull_list.unknown_facts, ())
    assert [r["history_since"] for r in shown["repos"]] == [None] * 4  # type: ignore[attr-defined]


def test_the_window_keeps_its_last_second(settings: Settings) -> None:
    edge = 14.0
    found = snapshot(
        closed=(closed(5, edge), closed(4, edge + 1 / DAY)),
        merges=(merged(3, edge), merged(2, edge + 1 / DAY)),
    )
    assert [p.number for p in read_once(settings, found, NOW, {}).pulls] == [5, 3]


def test_without_a_label_the_reviewed_answers_are_unknown(settings: Settings) -> None:
    body = (
        "## Reviewed\n\n⚠️ **For Pat:** Yes\n✅ **What:** a\n✅ **Why:** b\n"
        "✅ **Review:** c\n✅ **Findings:** d\n✅ **QA:** e\n⚠️ **Look closer:** No\n"
    )
    found = snapshot(pulls=(pull(listed=listed(body=body)),))
    labelled = reading(settings, snapshots={"o/project": found}, read_at={"o/project": NOW})
    assert only(refreshed({}, labelled))[0]["answers"] == {"maintainer": True, "look_closer": False}
    row = only(refreshed({}, replace(labelled, label=None)))[0]
    assert (row["answers"], row["maintainer_text"], row["look_closer_text"]) == (
        {"maintainer": None, "look_closer": None},
        None,
        None,
    )


def test_a_pull_request_read_twice_is_listed_once(settings: Settings) -> None:
    found = snapshot(merges=(merged(4, 1), merged(4, 1)), pulls=(pull(number=4),))
    assert [(p.number, p.state) for p in read_once(settings, found, NOW, {}).pulls] == [(4, "open")]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("url", "https://example.invalid/pull/7"),
        ("closing_comment", "x" * 301),
        ("maintainer_text", "x" * 201),
    ],
)
def test_a_stored_pull_request_beyond_its_bounds_makes_the_file_unreadable(
    settings: Settings, tmp_path: Path, key: str, value: object
) -> None:
    stored = {"o/project": read_once(settings, snapshot(pulls=(pull(),)), NOW, {})}
    data = json.loads(pull_list.encode(stored, "dev", "Pat"))
    data["repos"]["o/project"]["pulls"][0][key] = value
    path = tmp_path / pull_list.NAME
    path.write_text(json.dumps(data))
    assert pull_list.previous(path, "dev", "Pat") == {}


def test_a_cut_second_is_not_counted_as_whole(settings: Settings) -> None:
    cut_at = NOW - DAY
    first = read_once(settings, snapshot(merged_cut_at=iso(cut_at)), NOW, {})
    assert since(first) == cut_at + 1
    same = read_once(settings, snapshot(closed_cut_at=iso(NOW)), NOW + 60, {"o/project": first})
    assert since(same, NOW + 60) == NOW + 1


def test_a_read_that_sees_both_histories_uncut_restores_the_window(settings: Settings) -> None:
    gap = read_once(settings, snapshot(closed_cut_at=iso(NOW - DAY)), NOW, {})
    whole = read_once(settings, snapshot(), NOW + 60, {"o/project": gap})
    assert since(whole, NOW + 60) == NOW + 60 - WINDOW


def test_a_list_kept_for_another_account_reads_as_absent(
    settings: Settings, tmp_path: Path
) -> None:
    stored = {"o/project": read_once(settings, snapshot(merges=(merged(9, 1),)), NOW, {})}
    path = tmp_path / pull_list.NAME
    pull_list.save(path, stored, "dev", "Pat")
    assert pull_list.load(path, "dev") == stored
    assert pull_list.previous(path, "other-dev", "Pat") == {}
    with pytest.raises(ValueError, match="another account"):
        pull_list.load(path, "other-dev")


def test_the_document_applies_the_window_when_it_is_read(settings: Settings) -> None:
    stored = {"o/project": read_once(settings, snapshot(merges=(merged(9, 14),)), NOW, {})}

    def project(now: int) -> dict[str, object]:
        shown = pull_list.document(settings, stored, now, pull_list.unknown_facts, ())["repos"]
        return next(r for r in shown if r["repo"] == "o/project")  # type: ignore[attr-defined]

    assert [p["number"] for p in project(NOW)["pulls"]] == [9]  # type: ignore[attr-defined]
    assert (project(NOW + 1)["pulls"], project(NOW + 1)["history_since"]) == ([], NOW + 1 - WINDOW)


REVIEWED = (
    "## Reviewed\n\n⚠️ **For Pat:** Yes — review\n✅ **What:** a\n✅ **Why:** b\n"
    "✅ **Review:** c\n✅ **Findings:** d\n✅ **QA:** e\n⚠️ **Look closer:** No\n"
)


def test_answers_read_under_another_label_are_forgotten(settings: Settings, tmp_path: Path) -> None:
    body = replace(merged(9, 1), listed=replace(merged(9, 1).listed, body=REVIEWED))  # type: ignore[type-var]
    stored = {"o/project": read_once(settings, snapshot(merges=(body,)), NOW, {})}
    assert stored["o/project"].pulls[0].maintainer_text == "Yes — review"
    path = tmp_path / pull_list.NAME
    pull_list.save(path, stored, "dev", "Pat")
    assert pull_list.previous(path, "dev", "Pat") == stored
    kept = pull_list.previous(path, "dev", None)
    unlabelled = reading(
        settings,
        snapshots={"o/project": snapshot()},
        read_at={"o/project": NOW + 60},
        now=NOW + 60,
        label=None,
    )
    row = refreshed(kept, unlabelled)["o/project"].pulls[0]
    assert (row.number, row.state, row.answers, row.maintainer_text, row.look_closer_text) == (
        9,
        "merged",
        pull_list.Answers(None, None),
        None,
        None,
    )
