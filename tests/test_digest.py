from datetime import datetime, time
from pathlib import Path

import pytest

from slimemold.digest import (
    DigestSettings,
    Pending,
    Progress,
    added,
    compose,
    due,
    finished,
    fresh,
    known,
    listing,
    load_progress,
    load_settings,
    next_steps,
    open_items,
    save_progress,
    text_of,
)

NOW = datetime(2027, 1, 15, 8, 5)
SETTINGS = DigestSettings("digest", time(8, 0), ())


def test_a_digest_is_due_once_a_day_from_its_time_on() -> None:
    fresh = Progress(None, {})
    assert not due(SETTINGS, fresh, datetime(2027, 1, 15, 7, 59))
    assert due(SETTINGS, fresh, NOW)
    assert not due(SETTINGS, Progress("2027-01-15", {}), datetime(2027, 1, 15, 23, 0))
    assert due(SETTINGS, Progress("2027-01-14", {}), NOW)


BACKLOG = """# Backlog

Take open items in order.

## Open

1. **Watchdog reader and health contract,** as planned. It waits for a review.
7. **Alert at once when the clock is broken** (Sample with `other1`). Sends to a room.

Items 1 and 7 can start now.

## Done

- First lead, start and pause (Sample with other): a cold message started it. 2027-01-14.
- Keepalive on `main`, built but off.
"""


def test_the_backlog_gives_what_was_finished_and_what_is_open_in_order() -> None:
    assert finished(BACKLOG) == [
        "First lead, start and pause (Sample with other)",
        "Keepalive on main, built but off",
    ]
    assert open_items(BACKLOG) == [
        "1. Watchdog reader and health contract",
        "7. Alert at once when the clock is broken (Sample with other1)",
    ]
    assert (finished("# Backlog\n"), open_items("")) == ([], [])


def test_next_steps_are_the_next_section_of_an_agent_s_notes_cut_when_long() -> None:
    notes = "# Work\n\n## Next\n\nFinish the review.\n\n- Then ask for a deploy.\n\n## Worktrees\n\n- one\n"
    assert next_steps(notes) == "Finish the review.\n- Then ask for a deploy."
    assert next_steps("# Work\n\n## Waiting\n\nnothing\n") == ""
    long = next_steps("## Next\n" + "word " * 200)
    assert (len(long), long[-1]) == (400, "…")


def test_the_digest_says_what_was_finished_the_plan_and_what_comes_next() -> None:
    text = compose(
        ["First lead, start and pause"],
        ["1. Watchdog reader", "7. Alerts (Sample)"],
        {"sample": "Finish the review.", "other": ""},
        ["New in incidents: a.md"],
        NOW,
    )
    assert text.splitlines() == [
        "Slime Mold, Friday 2027-01-15",
        "",
        "Finished since the last digest:",
        "- First lead, start and pause",
        "",
        "The plan, in order:",
        "1. Watchdog reader",
        "7. Alerts (Sample)",
        "",
        "Next:",
        "sample: Finish the review.",
        "other: nothing written yet",
        "",
        "New in incidents: a.md",
    ]


def test_a_quiet_day_still_says_so_and_a_long_digest_is_cut() -> None:
    assert compose([], [], {}, [], NOW).splitlines()[2:] == [
        "Nothing was finished since the last digest.",
        "",
        "Nothing is open in the plan.",
    ]
    assert compose(None, [], {}, [], NOW) == "Slime Mold, Friday 2027-01-15"
    assert len(compose(None, [], {}, ["x" * 5000], NOW)) == 3500


def test_a_missing_file_reads_as_empty(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("## Next\n\nOne thing.\n")
    assert next_steps(text_of(tmp_path / "notes.md")) == "One thing."
    assert text_of(tmp_path / "missing.md") == ""


def test_only_finished_items_not_reported_before_are_fresh() -> None:
    assert fresh({"/s/backlog.md": ["a"]}, "/s/backlog.md", ["a", "b"]) == ["b"]
    assert fresh({}, "/s/backlog.md", ["a", "b"]) == []


def test_only_names_not_reported_before_are_new_and_long_lists_are_counted() -> None:
    seen = {"/s/incidents": ["a.md"], "/s/proposals": []}
    found = {
        "/s/incidents": ["a.md", "b.md"],
        "/s/proposals": [f"p{n}.md" for n in range(7)],
        "/s/deploys": ["first.md"],
    }
    assert added(seen, found) == [
        "New in incidents: b.md",
        "New in proposals: p0.md, p1.md, p2.md, p3.md, p4.md and 2 more",
    ]


def test_a_name_reported_once_stays_known_after_it_disappears() -> None:
    seen = {"/s/incidents": ["a.md", "b.md"], "/s/dropped": ["x.md"]}
    assert known(seen, {"/s/incidents": ["c.md"]}) == {"/s/incidents": ["a.md", "b.md", "c.md"]}


def test_listing_names_the_files_of_each_directory_and_none_for_a_missing_one(
    tmp_path: Path,
) -> None:
    (tmp_path / "incidents/nested").mkdir(parents=True)
    (tmp_path / "incidents/b.md").write_text("")
    (tmp_path / "incidents/a.md").write_text("")
    assert listing([tmp_path / "incidents", tmp_path / "missing"]) == {
        str(tmp_path / "incidents"): ["a.md", "b.md"],
        str(tmp_path / "missing"): [],
    }


def test_settings_are_read_with_home_relative_directories(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    assert load_settings(path, tmp_path) is None
    path.write_text('room = "digest"\nat = "08:00"\nwatch = ["~/state/incidents", "/var/x"]\n')
    assert load_settings(path, tmp_path) == DigestSettings(
        "digest", time(8, 0), (tmp_path / "state/incidents", Path("/var/x"))
    )
    path.write_text(
        'room = "digest"\nat = "08:00"\nbacklog = "~/state/backlog.md"\n'
        '[next]\nsample = "~/state/sample/current.md"\nother = "/var/other.md"\n'
    )
    assert load_settings(path, tmp_path) == DigestSettings(
        "digest",
        time(8, 0),
        (),
        tmp_path / "state/backlog.md",
        (("sample", tmp_path / "state/sample/current.md"), ("other", Path("/var/other.md"))),
    )


@pytest.mark.parametrize(
    "text",
    [
        'at = "08:00"\n',
        'room = "--help"\nat = "08:00"\n',
        'room = "digest"\nat = "8 o\'clock"\n',
        'room = "digest"\nat = 8\n',
        'room = "digest"\nat = "08:00"\nwatch = ["relative/dir"]\n',
        'room = "digest"\nat = "08:00"\ncommand = ["/bin/sh"]\n',
        'room = "digest"\nat = "08:00"\nbacklog = "backlog.md"\n',
        'room = "digest"\nat = "08:00"\nnext = ["~/a.md"]\n',
        'room = "digest"\nat = "08:00"\n[next]\nsample = "a.md"\n',
        'room = "digest"\nat = "08:00"\n[next]\n"--help" = "~/a.md"\n',
    ],
)
def test_malformed_settings_are_refused(text: str, tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match="expected room"):
        load_settings(path, tmp_path)


def test_progress_is_read_back_and_damaged_progress_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "digest.json"
    assert load_progress(path) is None
    waiting = Progress("2027-01-14", {"/s": ["a.md"]}, Pending("2027-01-15", "room", "text", {}))
    for progress in (Progress("2027-01-15", {"/s": ["a.md"]}), waiting):
        save_progress(path, progress)
        assert load_progress(path) == progress
    damaged = [
        "",
        "[]",
        '{"sent": 5, "seen": {}}',
        '{"sent": null, "seen": {"/s": "a"}}',
        '{"sent": null, "seen": {}, "pending": {"date": "2027-01-15"}}',
    ]
    for text in damaged:
        path.write_text(text)
        with pytest.raises(ValueError, match="unreadable digest state"):
            load_progress(path)
        assert path.read_text() == text
