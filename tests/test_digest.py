from dataclasses import replace
from datetime import datetime, time
from pathlib import Path

import pytest

from slimemold import reviewed_merges
from slimemold.digest import (
    Backlog,
    DigestSettings,
    Pending,
    Progress,
    Sources,
    TaskSettings,
    added,
    backlog_of,
    draft,
    due,
    listing,
    load_progress,
    load_settings,
    next_steps,
    part,
    read,
    save_progress,
    section,
)
from slimemold.updates import Entry, Leftover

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

- Gateway: daily summary (Sample): live since the morning. Checked: twice.
- Gateway: immediate alerts (Sample): live.
- Keepalive on `main`, built but off.
"""
BOARD = "/s/backlog.md"
PLAIN = DigestSettings("digest", time(8, 0), (), Path(BOARD))


def sources(done: list[str], open: tuple[str, ...] = ()) -> Sources:
    return Sources({}, Backlog(tuple(done), open), {})


def test_the_backlog_gives_what_was_finished_and_what_is_open_in_order() -> None:
    assert backlog_of(BACKLOG) == Backlog(
        (
            "Gateway: daily summary (Sample)",
            "Gateway: immediate alerts (Sample)",
            "Keepalive on main, built but off",
        ),
        (
            "1. Watchdog reader and health contract",
            "7. Alert at once when the clock is broken (Sample with other1)",
        ),
    )
    assert backlog_of("## Open\n\n## Done\n") == Backlog((), ())


@pytest.mark.parametrize("text", [None, "", "# Backlog\n\n## Open\n\n1. **One**\n", "## Done\n"])
def test_a_backlog_that_is_missing_or_lacks_a_section_is_not_an_empty_one(
    text: str | None,
) -> None:
    assert backlog_of(text) is None


def test_a_section_ends_at_the_next_heading_and_ignores_fenced_examples() -> None:
    notes = (
        "# Work\n\n```markdown\n## Next\n\nExample text.\n```\n\n## Next\n\nWrite the guide.\n\n"
        "### Detail\n\n~~~\n## Later\n~~~\n- Then ask.\n\n  ## Later\n\nDiscuss dates.\n"
    )
    assert section(notes, "Next") == ["Write the guide.", "### Detail", "## Later", "- Then ask."]
    assert section("## Next\n\nOne.\n\n# Other\n\nTwo.\n", "Next") == ["One."]
    nested = "```markdown\n~~~\n## Next\n\nExample.\n~~~\n```\n````\n```\n## Next\n````\n\n## Next\n\nReal.\n"
    assert section(nested, "Next") == ["Real."]
    assert section("```\n``` python\n## Next\n```\n## Next\nReal.\n", "Next") == ["Real."]
    assert section("# Next\n\nOne.\n", "Next") is None


def test_next_steps_say_when_nothing_is_written_or_readable_and_are_cut_when_long() -> None:
    assert next_steps("## Next\n\nFinish the review.\n\n- Then ask.\n", 400) == (
        "Finish the review.\n- Then ask."
    )
    assert next_steps("# Work\n\n## Waiting\n\nnothing\n", 400) == "nothing written yet"
    assert next_steps("## Next\n\n## Other\n", 400) == "nothing written yet"
    assert next_steps(None, 400) == "the notes could not be read"
    long = next_steps("## Next\n" + "word " * 200, 400)
    assert (len(long), long[-1]) == (400, "…")


def test_a_file_that_cannot_be_read_is_told_apart_from_an_empty_one(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("")
    (tmp_path / "broken.md").write_bytes(b"\xff\n")
    assert read(tmp_path / "notes.md") == ""
    assert read(tmp_path / "missing.md") is None
    assert read(tmp_path / "broken.md") is None


def test_the_digest_says_what_was_finished_the_plan_and_what_comes_next() -> None:
    drafted = draft(
        DigestSettings("digest", time(8, 0), (), Path(BOARD)),
        Progress("2027-01-14", {BOARD: ["Old item"], "/s/incidents": []}),
        Sources(
            {"/s/incidents": ["a.md"]},
            Backlog(("First lead, start and pause", "Old item"), ("1. Watchdog", "7. Alerts (S)")),
            {"sample": "## Next\n\nFinish the review.\n", "other": "", "gone": None},
        ),
        NOW,
    )
    assert drafted.pending is not None
    assert drafted.pending.text.splitlines() == [
        "Slime Mold, Friday 2027-01-15",
        "",
        "Tasks closed since the last digest:",
        "- First lead, start and pause",
        "",
        "The plan, in order:",
        "1. Watchdog",
        "7. Alerts (S)",
        "",
        "Next:",
        "sample: Finish the review.",
        "other: nothing written yet",
        "gone: the notes could not be read",
        "",
        "New in incidents: a.md",
    ]
    assert drafted.pending.seen == {
        BOARD: ["First lead, start and pause", "Old item"],
        "/s/incidents": ["a.md"],
    }
    assert (drafted.sent, drafted.seen) == ("2027-01-14", {BOARD: ["Old item"], "/s/incidents": []})


def test_a_quiet_day_still_says_so_and_a_digest_without_a_backlog_has_no_plan() -> None:
    quiet = draft(PLAIN, Progress(None, {BOARD: []}), sources([]), NOW).pending
    assert quiet is not None and quiet.text.splitlines()[2:] == [
        "No task was closed since the last digest.",
        "",
        "Nothing is open in the plan.",
    ]
    bare = draft(SETTINGS, Progress(None, {}), Sources({}, None, {}), NOW).pending
    assert bare is not None and bare.text == "Slime Mold, Friday 2027-01-15"


def test_two_finished_items_that_start_alike_are_both_reported() -> None:
    first, second = "Gateway: immediate alerts (Sample)", "Gateway: daily summary (Sample)"
    drafted = draft(PLAIN, Progress(None, {BOARD: [first]}), sources([second, first]), NOW)
    assert drafted.pending is not None
    assert f"- {second}" in drafted.pending.text.splitlines()
    assert drafted.pending.seen == {BOARD: [second, first]}


def test_a_new_source_is_taken_as_known_from_its_first_reading_on() -> None:
    early = datetime(2027, 1, 15, 7, 0)
    upgraded = Progress("2027-01-14", {"/s/incidents": ["a.md"], "/s/dropped": ["x.md"]})
    based = draft(
        PLAIN, upgraded, Sources({"/s/incidents": ["a.md"]}, Backlog(("First",), ()), {}), early
    )
    assert based == Progress("2027-01-14", {"/s/incidents": ["a.md"], BOARD: ["First"]})
    later = draft(PLAIN, based, sources(["Second", "First"]), NOW).pending
    assert later is not None and "- Second" in later.text.splitlines()
    assert draft(PLAIN, None, sources(["First"]), early) == Progress(None, {BOARD: ["First"]})


def test_a_backlog_that_cannot_be_read_is_said_so_and_keeps_what_was_known() -> None:
    known = Progress(None, {BOARD: ["First"]})
    drafted = draft(PLAIN, known, Sources({}, None, {}), NOW)
    assert drafted.pending is not None
    assert drafted.pending.text.splitlines()[2:] == [
        "The backlog could not be read, so what was finished and the plan are missing."
    ]
    assert (drafted.seen, drafted.pending.seen) == ({BOARD: ["First"]}, {BOARD: ["First"]})
    assert draft(PLAIN, None, Sources({}, None, {}), NOW).seen == {}


def test_finished_items_that_do_not_fit_wait_for_the_next_digest() -> None:
    done = [f"Finished item {n:02} " + "with a long description " * 4 for n in range(1, 12)]
    done.insert(0, "y" * 500)
    drafted = draft(PLAIN, Progress(None, {BOARD: []}), sources(done), NOW)
    assert drafted.pending is not None
    lines = drafted.pending.text.splitlines()
    shown = [line[2:] for line in lines if line.startswith("- ")]
    assert shown == ["y" * 199 + "…", *done[1 : len(shown)]] and 1 < len(shown) < len(done)
    assert lines[3 + len(shown)] == f"{len(done) - len(shown)} more follow in the next digest."
    assert drafted.pending.seen == {BOARD: sorted(done[: len(shown)])}
    day_after = datetime(2027, 1, 16, 8, 5)
    tomorrow = draft(PLAIN, Progress("2027-01-15", drafted.pending.seen), sources(done), day_after)
    assert tomorrow.pending is not None
    following = tomorrow.pending.text.splitlines()
    assert following[3] == f"- {done[len(shown)]}"


def test_every_part_keeps_its_place_however_long_the_others_are() -> None:
    directories = {
        f"/s/{'d' * 250}{n}": ["n" * 250 + f"{m}.md" for m in range(9)] for n in range(9)
    }
    settings = DigestSettings("digest", time(8, 0), (), Path(BOARD))
    progress = Progress(None, {BOARD: [], **{key: [] for key in directories}})
    all_sources = Sources(
        directories,
        Backlog(
            tuple(f"Done {n} " + "d" * 300 for n in range(40)),
            tuple(f"{n}. " + "o" * 300 for n in range(40)),
        ),
        {f"agent-{n:02}-{'a' * 55}": "## Next\n" + "w" * 900 for n in range(20)},
        {
            f"o/{'r' * 90}{n:02}": Entry(
                int(NOW.timestamp()),
                tuple(Leftover("o/r", m, "major", True) for m in range(1, 30)),
            )
            for n in range(20)
        },
    )
    drafted = draft(settings, progress, all_sources, NOW)
    assert drafted.pending is not None
    parts = [part.splitlines() for part in drafted.pending.text.split("\n\n")]
    assert [(part[0][:12], len(part), part[-1]) for part in parts[1:]] == [
        ("Tasks closed", 5, "37 more follow in the next digest."),
        ("The plan, in", 6, "and 36 more open items"),
        ("Next:", 14, "and 8 more"),
        ("Dependency u", 4, "and 18 more repositories"),
        (f"New in {'d' * 5}", 5, "and new files in 5 more directories"),
    ]
    assert [len("\n".join(part)) for part in parts[1:]] == [679, 846, 1156, 194, 279]
    assert parts[5][0] == f"New in {'d' * 39}…: 9 new files"
    assert parts[3][1] == f"agent-00-{'a' * 55}: {'w' * 27}…"
    assert drafted.pending.seen[BOARD] == sorted(f"Done {n} " + "d" * 300 for n in range(3))
    assert len(drafted.pending.text) < 3500

    queues = {
        f"o/project-{n:02}": reviewed_merges.Repository(
            "Pat",
            "2027-01-01T00:00:00Z",
            tuple(reviewed_merges.Item(n * 100 + i, "2027-01-01", False) for i in range(1, 21)),
        )
        for n in range(12)
    }
    sources_with_merges = replace(all_sources, maintainer_label="Pat", merges=queues)
    pending = draft(settings, progress, sources_with_merges, NOW).pending
    assert pending is not None
    sections = pending.text.split("\n\n")
    assert len(sections) == 7 and len(pending.text) < 3500
    merges = sections[5].splitlines()
    ids = pending.seen[reviewed_merges.SEEN]
    total = sum(len(q.waiting) for q in queues.values())
    assert len(sections[5]) <= 450 and all(len(line) <= 200 for line in merges)
    assert 0 < len(ids) < total
    assert merges[-1] == f"{total - len(ids)} more follow in the next digest."
    following = draft(
        settings, Progress("2027-01-15", pending.seen), sources_with_merges, NOW.replace(day=16)
    ).pending
    assert following is not None
    assert set(ids) < set(following.seen[reviewed_merges.SEEN])


def test_a_part_keeps_room_for_its_heading_and_its_count_of_what_is_left_out() -> None:
    lines = ["x" * 9] * 20
    assert part("H:", lines, 100, "and {count} more") == (["H:", *lines[:4], "and 16 more"], 4)
    assert part("", lines[:4], 91, "and {count} more") == (lines[:4], 4)
    assert part("", lines[:4], 90, "{count} more") == ([*lines[:3], "1 more"], 3)


def test_names_that_do_not_fit_on_the_line_are_counted() -> None:
    names = [f"{letter}-{'a' * 106}.md" for letter in "abc"]
    assert added({"/s/incidents": []}, {"/s/incidents": names}) == [
        f"New in incidents: {names[0]} and 2 more"
    ]
    assert added({"/s/incidents": []}, {"/s/incidents": ["a" * 250]}) == [
        "New in incidents: 1 new files"
    ]
    short = [f"{n}.md" for n in range(7)]
    assert added({"/s/i": []}, {"/s/i": short}) == [
        "New in i: 0.md, 1.md, 2.md, 3.md, 4.md and 2 more"
    ]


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


LISTS = (
    '[tasks]\nfinished_command = ["list", "done"]\nplan_command = ["list", "planned"]\n'
    'owner_field = "assignee"\norder_field = "rank"\n'
)


def test_settings_carry_the_task_lists(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    path.write_text('room = "digest"\nat = "08:00"\n' + LISTS)
    settings = load_settings(path, tmp_path)
    assert settings is not None
    assert settings.tasks == TaskSettings(("list", "done"), ("list", "planned"), "assignee", "rank")


@pytest.mark.parametrize(
    "text",
    [
        "tasks = 1\n",
        "[tasks]\n",
        LISTS.replace('order_field = "rank"\n', ""),
        LISTS + 'extra = "x"\n',
        LISTS.replace('["list", "done"]', "[]"),
        LISTS.replace('["list", "planned"]', '"list planned"'),
        LISTS.replace('"assignee"', '""'),
        LISTS.replace('"rank"', '""'),
    ],
)
def test_incomplete_or_malformed_task_lists_are_refused(text: str, tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    path.write_text('room = "digest"\nat = "08:00"\n' + text)
    with pytest.raises(ValueError, match=r"digest\.toml: tasks: "):
        load_settings(path, tmp_path)


def test_a_key_written_after_the_task_table_is_named(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    path.write_text('room = "digest"\nat = "08:00"\n' + LISTS + 'backlog = "/b"\n')
    with pytest.raises(ValueError, match=r"unexpected \['backlog'\], missing \[\]"):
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


AT = int(NOW.timestamp()) - 600


def updates_text(listing: dict[str, Entry]) -> list[str]:
    drafted = draft(SETTINGS, Progress("2027-01-14", {}), Sources({}, None, {}, listing), NOW)
    assert drafted.pending is not None
    return drafted.pending.text.splitlines()[2:]


def waiting(slug: str, *numbers: int, reason: str = "major") -> tuple[Leftover, ...]:
    return tuple(Leftover(slug, number, reason) for number in numbers)


def test_the_digest_lists_the_updates_that_wait_by_repository() -> None:
    web = (Leftover("o/web", 9, "maintainer path"), Leftover("o/web", 11, "major", True))
    cli = (Leftover("o/cli", 3, "no auto-merge"), Leftover("o/cli", 4, "no checks"))
    listing = {
        "o/web": Entry(AT, web),
        "o/quiet": Entry(AT, ()),
        "o/cli": Entry(AT, cli),
        "o/broken": Entry(AT, None),
    }
    assert updates_text(listing) == [
        "Dependency updates waiting for you:",
        "broken: could not be read",
        "cli: #3 (not auto-merged), #4 (no checks ran)",
        "web: #9 (your path), #11 (major version, partly read)",
    ]


def test_a_digest_with_nothing_waiting_has_no_updates_part() -> None:
    assert updates_text({}) == []
    assert updates_text({"o/quiet": Entry(AT, ())}) == []


def test_a_repository_with_many_updates_names_the_first_and_counts_the_rest() -> None:
    listing = {
        "o/a": Entry(AT, waiting("o/a", *range(1, 21))),
        "o/b": Entry(AT, waiting("o/b", 7)),
    }
    assert updates_text(listing) == [
        "Dependency updates waiting for you:",
        "a: #1 (major version), #2 (major version), and 18 more",
        "b: #7 (major version)",
    ]


def test_a_repository_with_more_open_pull_requests_than_were_read_says_so() -> None:
    listing = {
        "o/full": Entry(AT, (), cut=True),
        "o/some": Entry(AT, waiting("o/some", 5), cut=True),
    }
    assert updates_text(listing) == [
        "Dependency updates waiting for you:",
        "full: more are open than were read",
        "some: #5 (major version), more are open than were read",
    ]


def test_a_repository_read_long_ago_says_how_long() -> None:
    recent = Entry(int(NOW.timestamp()) - 26 * 3600 + 1, waiting("o/web", 9))
    assert updates_text({"o/web": recent})[1] == "web: #9 (major version)"
    old = Entry(int(NOW.timestamp()) - 30 * 3600, waiting("o/web", 9))
    assert updates_text({"o/web": old})[1] == "web: #9 (major version), read 30h ago"


def test_a_crowded_row_keeps_its_count_and_its_notes_and_drops_names_first() -> None:
    stale = int(NOW.timestamp()) - 30 * 3600
    partly = tuple(Leftover("o/web", n, "no auto-merge", True) for n in range(1, 21))
    one = updates_text({"o/web": Entry(stale, partly, cut=True)})[1]
    assert one == "web: 20 waiting, more are open than were read, read 30h ago"
    plain = tuple(Leftover("o/web", n, "major") for n in range(1, 21))
    two = updates_text({"o/web": Entry(stale, plain)})[1]
    assert two == "web: #1 (major version), #2 (major version), and 18 more, read 30h ago"
    long_name = "o/" + "r" * 60
    named = updates_text({long_name: Entry(stale, partly, cut=True)})[1]
    assert named == f"{'r' * 19}…: 20 waiting, more are open than were read, read 30h ago"
    assert max(len(one), len(two), len(named)) <= 80


def test_the_updates_part_keeps_to_its_share_and_counts_the_repositories_left_out() -> None:
    listing = {f"o/repo-{n:02}": Entry(AT, waiting(f"o/repo-{n:02}", 1, 2, 3)) for n in range(12)}
    lines = updates_text(listing)
    assert lines[0] == "Dependency updates waiting for you:"
    assert lines[1] == "repo-00: #1 (major version), #2 (major version), and 1 more"
    assert lines[-1] == f"and {12 - (len(lines) - 2)} more repositories"
    assert 2 < len(lines) < 14
    assert len("\n".join(lines)) <= 250


def test_rate_limit_sessions_are_optional_and_validated(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    path.write_text('room = "digest"\nat = "08:00"\nrate_limit_sessions = ["alder"]\n')
    assert load_settings(path, tmp_path).rate_limit_sessions == ("alder",)  # type: ignore[union-attr]
    path.write_text('room = "digest"\nat = "08:00"\nrate_limit_sessions = ["alder", "alder"]\n')
    with pytest.raises(ValueError):
        load_settings(path, tmp_path)


def test_rate_limit_notices_fit_without_changing_busy_digest() -> None:
    busy = Sources(
        {},
        Backlog(
            tuple(f"finished {n} " + "x" * 180 for n in range(50)),
            tuple(f"{n} " + "y" * 180 for n in range(50)),
        ),
        {f"agent{n}": "## Next\n" + "z" * 500 for n in range(20)},
    )
    settings = DigestSettings("digest", time(8), (), Path(BOARD))
    progress = Progress(None, {BOARD: []})
    base = draft(settings, progress, busy, NOW).pending
    with_notice = draft(
        settings,
        progress,
        Sources(
            busy.files,
            busy.backlog,
            busy.notes,
            rate_limited=tuple(f"agent{n}" for n in range(100)),
        ),
        NOW,
    ).pending
    assert base is not None and with_notice is not None
    assert with_notice.text.startswith(base.text)
    assert len(with_notice.text) < 3500
