import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, time
from pathlib import Path

import pytest

from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.diagnostics.alerts import Alert, Retained
from slimemold.diagnostics.digest import (
    LINE,
    DigestSettings,
    Pending,
    Progress,
    Sources,
    TaskBoard,
    TaskSettings,
    done_part,
    draft,
    due,
    load_progress,
    load_settings,
    next_steps,
    part,
    read,
    save_progress,
    section,
    waiting_line,
    waiting_part,
)
from slimemold.reviews import reviewed_merges
from slimemold.reviews.stale_pulls import Standing
from slimemold.reviews.updates import Entry, Leftover

NOW = datetime(2027, 1, 15, 8, 5)
SETTINGS = DigestSettings("digest", time(8, 0))


def test_a_digest_is_due_once_a_day_from_its_time_on() -> None:
    fresh = Progress(None, {})
    assert not due(SETTINGS, fresh, datetime(2027, 1, 15, 7, 59))
    assert due(SETTINGS, fresh, NOW)
    assert not due(SETTINGS, Progress("2027-01-15", {}), datetime(2027, 1, 15, 23, 0))
    assert due(SETTINGS, Progress("2027-01-14", {}), NOW)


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
    done = done_part(["First lead, start and pause"])
    drafted = draft(
        SETTINGS,
        Progress("2027-01-14", {}),
        Sources(
            {"sample": "## Next\n\nFinish the review.\n", "other": "", "gone": None},
            tasks=TaskBoard(done, ("1. Watchdog", "7. Alerts (S)")),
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
    ]
    assert drafted.pending.seen == {}
    assert (drafted.sent, drafted.seen) == ("2027-01-14", {})


def test_a_quiet_day_still_says_so_and_a_bare_digest_has_no_plan() -> None:
    quiet = draft(
        SETTINGS,
        Progress(None, {}),
        Sources(tasks=TaskBoard(["No task was closed since the last digest."], ())),
        NOW,
    ).pending
    assert quiet is not None and quiet.text.splitlines()[2:] == [
        "No task was closed since the last digest.",
        "",
        "Nothing is open in the plan.",
    ]
    bare = draft(SETTINGS, Progress(None, {}), Sources(), NOW).pending
    assert bare is not None and bare.text == "Slime Mold, Friday 2027-01-15"


def test_old_seen_entries_are_dropped_while_merges_and_recovery_survive() -> None:
    old = Progress(
        "2027-01-14",
        {
            "/s/backlog.md": ["Old item"],
            "/s/incidents": ["a.md"],
            "reviewed-merges": ["o/r#1"],
            "dm-recovery-events": ["cb_1"],
        },
    )
    drafted = draft(SETTINGS, old, Sources(), datetime(2027, 1, 15, 7, 0))
    assert drafted == Progress(
        "2027-01-14",
        {"reviewed-merges": ["o/r#1"], "dm-recovery-events": ["cb_1"]},
    )


def test_done_part_counts_items_that_do_not_fit() -> None:
    done = [f"Finished item {n:02} " + "with a long description " * 4 for n in range(1, 12)]
    done.insert(0, "y" * 500)
    lines = done_part(done)
    shown = [line[2:] for line in lines if line.startswith("- ")]
    assert shown == ["y" * 199 + "…", *done[1 : len(shown)]] and 1 < len(shown) < len(done)
    assert lines[1 + len(shown)] == f"and {len(done) - len(shown)} more"


def test_every_part_keeps_its_place_however_long_the_others_are() -> None:
    done = done_part([f"Done {n} " + "d" * 300 for n in range(40)])
    all_sources = Sources(
        {f"agent-{n:02}-{'a' * 55}": "## Next\n" + "w" * 900 for n in range(20)},
        {
            f"o/{'r' * 90}{n:02}": Entry(
                int(NOW.timestamp()),
                tuple(Leftover("o/r", m, "major", True) for m in range(1, 30)),
            )
            for n in range(20)
        },
        tasks=TaskBoard(done, tuple(f"{n}. " + "o" * 300 for n in range(40))),
    )
    drafted = draft(SETTINGS, Progress(None, {}), all_sources, NOW)
    assert drafted.pending is not None
    parts = [part.splitlines() for part in drafted.pending.text.split("\n\n")]
    assert [(part[0][:12], len(part), part[-1]) for part in parts[1:]] == [
        ("Tasks closed", 5, "and 37 more"),
        ("The plan, in", 6, "and 36 more open items"),
        ("Next:", 14, "and 8 more"),
        ("Dependency u", 4, "and 18 more repositories"),
    ]
    assert [len("\n".join(part)) for part in parts[1:]] == [656, 846, 1156, 194]
    assert parts[3][1] == f"agent-00-{'a' * 55}: {'w' * 27}…"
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
    pending = draft(SETTINGS, Progress(None, {}), sources_with_merges, NOW).pending
    assert pending is not None
    sections = pending.text.split("\n\n")
    assert len(sections) == 6 and len(pending.text) < 3500
    merges = sections[5].splitlines()
    ids = pending.seen[reviewed_merges.SEEN]
    total = sum(len(q.waiting) for q in queues.values())
    assert len(sections[5]) > 450 and all(len(line) <= 200 for line in merges)
    assert 0 < len(ids) < total
    assert merges[-1] == f"{total - len(ids)} more follow in the next digest."
    following = draft(
        SETTINGS, Progress("2027-01-15", pending.seen), sources_with_merges, NOW.replace(day=16)
    ).pending
    assert following is not None
    assert set(ids) < set(following.seen[reviewed_merges.SEEN])


def test_normal_day_shows_sixty_merges_across_five_repositories() -> None:
    queues = {
        f"o/repo-{n}": reviewed_merges.Repository(
            "Pat",
            "2027-01-15T00:00:00Z",
            tuple(reviewed_merges.Item(100 + i, "2027-01-14", False) for i in range(1, 13)),
        )
        for n in range(1, 6)
    }
    sources = Sources(
        notes={
            "agent-1": "## Next\nWatch CI and triage open tasks.\n",
            "agent-2": "## Next\nFinish the release notes.\n",
            "agent-3": "## Next\nReview pending PRs.\n",
        },
        updates={"o/repo-1": Entry(AT, (Leftover("o/repo-1", 9, "major"),))},
        maintainer_label="Pat",
        merges=queues,
        tasks=TaskBoard(
            done_part([f"P-{n} Close task {n} (ann)" for n in range(1, 15)]),
            tuple(f"P-{n} Open task {n} (lee)" for n in range(20, 30)),
        ),
    )
    pending = draft(SETTINGS, Progress(None, {}), sources, NOW).pending
    assert pending is not None
    assert len(pending.text) < 3500
    assert len(pending.seen[reviewed_merges.SEEN]) == 60
    assert "more follow in the next digest." not in pending.text


def test_backlog_of_171_merges_drains_without_losing_or_repeating_one() -> None:
    counts = (45, 38, 34, 30, 24)
    assert sum(counts) == 171
    queues = {
        f"o/project-{idx}": reviewed_merges.Repository(
            "Pat",
            "2027-01-15T00:00:00Z",
            tuple(
                reviewed_merges.Item(100 + i, f"2027-01-{10 + (i % 5):02}", False)
                for i in range(1, count + 1)
            ),
        )
        for idx, count in enumerate(counts, 1)
    }
    expected = {f"{repo}#{item.number}" for repo, rec in queues.items() for item in rec.waiting}
    sources = Sources(
        notes={f"agent-{n}": "## Next\n" + "status update " * 20 for n in range(3)},
        updates={
            f"o/project-{n}": Entry(AT, (Leftover(f"o/project-{n}", 1, "major"),))
            for n in range(1, 4)
        },
        maintainer_label="Pat",
        merges=queues,
        tasks=TaskBoard(
            done_part([f"P-{n} Closed task {n} " + "x" * 90 for n in range(1, 20)]),
            tuple(f"P-{n} Open task {n} " + "y" * 70 for n in range(1, 12)),
        ),
    )
    progress = Progress(None, {})
    collected: list[str] = []
    days = 0
    for day in range(15, 22):
        pending = draft(SETTINGS, progress, sources, NOW.replace(day=day)).pending
        assert pending is not None
        assert len(pending.text) < 3500
        previously_seen = set(progress.seen.get(reviewed_merges.SEEN, ()))
        now_seen = pending.seen.get(reviewed_merges.SEEN, ())
        newly_shown = [ref for ref in now_seen if ref not in previously_seen]
        if not newly_shown:
            break
        days += 1
        assert len(newly_shown) == len(set(newly_shown))
        collected.extend(newly_shown)
        progress = Progress(f"2027-01-{day:02}", pending.seen)
    assert days <= 3
    assert len(collected) == 171 and set(collected) == expected


def test_full_day_with_no_free_space_keeps_merges_at_its_450_share() -> None:
    queues = {
        f"o/project-{n:02}": reviewed_merges.Repository(
            "Pat",
            "2027-01-01T00:00:00Z",
            tuple(reviewed_merges.Item(n * 100 + i, "2027-01-01", False) for i in range(1, 41)),
        )
        for n in range(10)
    }
    sources = Sources(
        notes={f"agent-{n:02}": "## Next\n" + "w" * 500 for n in range(20)},
        updates={
            f"o/repo-{n:02}": Entry(AT, (Leftover(f"o/repo-{n:02}", 1, "major"),))
            for n in range(20)
        },
        maintainer_label="Pat",
        merges=queues,
        tasks=TaskBoard(
            done_part(tuple(f"{n:03}" for n in range(400))),
            tuple(f"{n:03}." for n in range(400)),
        ),
        rate_limited=tuple(f"{'agent-' * 9}{n:02}" for n in range(9)),
        standing=tuple(Standing("o/gadgets", n, 4, "alder", AT, None) for n in range(100, 140)),
        outage="Outage notice: " + "z" * 390,
        recovery_notices=(
            "Wake of agent-1 failed. " + "r" * 95,
            "Wake of agent-2 failed. " + "r" * 95,
        ),
    )
    pending = draft(SETTINGS, Progress(None, {}), sources, NOW).pending
    assert pending is not None
    assert len(pending.text) <= 3500
    merges_section = next(
        s for s in pending.text.split("\n\n") if s.startswith("Merged without review")
    )
    assert len(merges_section) <= 450
    assert merges_section.splitlines()[-1].endswith("more follow in the next digest.")


def test_merges_expand_into_free_space_in_one_and_two_message_waiting_modes() -> None:
    queues = {
        f"o/repo-{n}": reviewed_merges.Repository(
            "Pat",
            "2027-01-15T00:00:00Z",
            tuple(reviewed_merges.Item(100 + i, "2027-01-14", False) for i in range(1, 21)),
        )
        for n in range(1, 6)
    }

    def waiting_items(count: int) -> dict[str, object]:
        return {
            "complete": True,
            "problems": [],
            "items": [
                {
                    "kind": "pull",
                    "key": f"owner/project-{n}#1",
                    "title": f"Update dependency {n} to latest major version",
                    "url": f"https://github.com/owner/project-{n}/pull/1",
                    "owner": "lead-a",
                    "since": "2026-12-20T08:00:00Z",
                    "reason": None,
                }
                for n in range(1, count + 1)
            ],
        }

    base = Sources(
        notes={"agent-1": "## Next\nKeep builds green.\n"},
        maintainer_label="Pat",
        merges=queues,
        tasks=TaskBoard(
            done_part(["P-1 Ship it"]),
            ("P-2 Next task",),
        ),
    )

    one_msg = draft(
        SETTINGS, Progress(None, {}), replace(base, waiting=waiting_items(3)), NOW
    ).pending
    assert one_msg is not None and one_msg.follow_up is None
    assert len(one_msg.text) < 3500
    assert len(one_msg.seen[reviewed_merges.SEEN]) == 100
    assert "Waiting for you:" in one_msg.text
    assert "more follow in the next digest." not in one_msg.text

    two_msg = draft(
        SETTINGS, Progress(None, {}), replace(base, waiting=waiting_items(35)), NOW
    ).pending
    assert two_msg is not None and two_msg.follow_up is not None
    assert len(two_msg.text) <= 3500 and len(two_msg.follow_up) < 3500
    assert len(two_msg.seen[reviewed_merges.SEEN]) == 100
    assert "more follow in the next digest." not in two_msg.follow_up


def test_a_part_keeps_room_for_its_heading_and_its_count_of_what_is_left_out() -> None:
    lines = ["x" * 9] * 20
    assert part("H:", lines, 100, "and {count} more") == (["H:", *lines[:4], "and 16 more"], 4)
    assert part("", lines[:4], 91, "and {count} more") == (lines[:4], 4)
    assert part("", lines[:4], 90, "{count} more") == ([*lines[:3], "1 more"], 3)


def test_settings_are_read_with_home_relative_directories(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    assert load_settings(path, tmp_path) is None
    path.write_text(
        'room = "digest"\nat = "08:00"\n'
        '[next]\nsample = "~/state/sample/current.md"\nother = "/var/other.md"\n'
    )
    assert load_settings(path, tmp_path) == DigestSettings(
        "digest",
        time(8, 0),
        (("sample", tmp_path / "state/sample/current.md"), ("other", Path("/var/other.md"))),
    )


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ('backlog = "~/b.md"\n', ("backlog",)),
        ('watch = ["~/w"]\n', ("watch",)),
        ('backlog = 42\nwatch = "not-a-list"\n', ("backlog", "watch")),
    ],
)
def test_old_options_are_accepted_without_checking_values(
    tmp_path: Path, extra: str, expected: tuple[str, ...]
) -> None:
    path = tmp_path / "digest.toml"
    path.write_text('room = "digest"\nat = "08:00"\n' + extra)
    assert load_settings(path, tmp_path) == DigestSettings(
        "digest", time(8, 0), ignored_keys=expected
    )


@pytest.mark.parametrize(
    "text",
    [
        'at = "08:00"\n',
        'room = "--help"\nat = "08:00"\n',
        'room = "digest"\nat = "8 o\'clock"\n',
        'room = "digest"\nat = 8\n',
        'room = "digest"\nat = "08:00"\ncommand = ["/bin/sh"]\n',
        'room = "digest"\nat = "08:00"\nbacklog = 42\nunknown_key = 1\n',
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
    drafted = draft(SETTINGS, Progress("2027-01-14", {}), Sources({}, listing), NOW)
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
    done = done_part([f"finished {n} " + "x" * 180 for n in range(50)])
    busy = Sources(
        {f"agent{n}": "## Next\n" + "z" * 500 for n in range(20)},
        tasks=TaskBoard(done, tuple(f"{n} " + "y" * 180 for n in range(50))),
    )
    base = draft(SETTINGS, Progress(None, {}), busy, NOW).pending
    with_notice = draft(
        SETTINGS,
        Progress(None, {}),
        replace(busy, rate_limited=tuple(f"agent{n}" for n in range(100))),
        NOW,
    ).pending
    assert base is not None and with_notice is not None
    assert with_notice.text.startswith(base.text)
    assert len(with_notice.text) < 3500


def test_long_waiting_list_splits_into_two_messages_keeping_report_whole() -> None:
    items = [
        {
            "kind": "pull",
            "key": f"owner/project-{n}#1",
            "title": f"Update dependency {n} to latest major version",
            "url": f"https://github.com/owner/project-{n}/pull/1",
            "owner": "lead-a",
            "since": "2026-12-20T08:00:00Z",
            "reason": None,
        }
        for n in range(1, 35)
    ]
    sources = Sources(
        {f"agent-{n}": "## Next\n" + "ship feature " * 15 for n in range(1, 6)},
        updates={f"o/repo-{n}": Entry(AT, waiting(f"o/repo-{n}", 1, 2)) for n in range(1, 5)},
        tasks=TaskBoard(
            ["Tasks closed since the last digest:", "- P-1 Ship it"],
            ["P-2 Next task", "P-3 After that"],
        ),
        waiting={"complete": True, "problems": [], "items": items},
    )
    pending = draft(SETTINGS, Progress(None, {}), sources, NOW).pending
    assert pending is not None
    assert pending.follow_up is not None
    assert len(pending.text) <= 3500
    assert len(pending.follow_up) <= 3500
    assert "Waiting for you:" in pending.text
    assert "and " in pending.text and "more waiting" in pending.text
    assert "Tasks closed since the last digest:" in pending.follow_up
    assert "The plan, in order:" in pending.follow_up
    assert "P-2 Next task" in pending.follow_up
    assert "repo-1: #1 (major version), #2 (major version)" in pending.follow_up


def test_two_message_digest_retries_only_follow_up_after_first_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    config = tmp_path / "config"
    (config / "slimemold").mkdir(parents=True)
    state.mkdir()
    (config / "slimemold" / "digest.toml").write_text('room = "digest"\nat = "08:00"\n')
    save_progress(
        state / "digest.json",
        Progress(None, {}, Pending("2027-01-15", "digest", "first", {}, follow_up="second")),
    )
    sent: list[tuple[str, str]] = []

    def fake_send(room: str, alert: Alert, env: object, *, command: object = None) -> None:
        sent.append((alert.key, alert.text))
        if alert.key.endswith("-report") and len(sent) == 2:
            raise subprocess.SubprocessError("transient")

    monkeypatch.setattr(_cmd_common, "send", fake_send)
    paths = _cmd_common.ClockPaths(
        config_home=config,
        state_dir=state,
        home=tmp_path,
        env={},
        alert_command=("stagedoor", "send"),
    )
    with pytest.raises(subprocess.SubprocessError):
        _cmd_clock_jobs.deliver_digest(paths, NOW)
    saved = load_progress(state / "digest.json")
    assert saved is not None and saved.pending is not None
    assert saved.pending.text == "second"
    assert saved.pending.key_suffix == "-report"

    _cmd_clock_jobs.deliver_digest(paths, NOW)
    assert sent == [
        ("slimemold-digest-2027-01-15", "first"),
        ("slimemold-digest-2027-01-15-report", "second"),
        ("slimemold-digest-2027-01-15-report", "second"),
    ]
    done = load_progress(state / "digest.json")
    assert done is not None and done.pending is None and done.sent == "2027-01-15"


def test_digest_splits_when_report_would_shrink_below_sixty_percent() -> None:
    items = [
        {
            "kind": "pull",
            "key": f"owner/project-{n}#1",
            "title": f"Update dependency {n} " + "x" * 60,
            "url": f"https://github.com/owner/project-{n}/pull/1",
            "owner": "lead-a",
            "since": "2026-12-20T08:00:00Z",
            "reason": None,
        }
        for n in range(1, 16)
    ]
    sources = Sources(
        {f"agent-{n}": "## Next\n" + "ship feature " * 25 for n in range(1, 10)},
        updates={f"o/repo-{n}": Entry(AT, waiting(f"o/repo-{n}", 1, 2)) for n in range(1, 5)},
        tasks=TaskBoard(
            ["Tasks closed since the last digest:", "- P-1 Ship it"],
            [f"P-{n} Open task " + "x" * 100 for n in range(2, 20)],
        ),
        waiting={"complete": True, "problems": [], "items": items},
    )
    pending = draft(SETTINGS, Progress(None, {}), sources, NOW).pending
    assert pending is not None
    assert pending.follow_up is not None


def test_two_message_digest_settles_report_when_only_first_message_is_undeliverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    config = tmp_path / "config"
    (config / "slimemold").mkdir(parents=True)
    state.mkdir()
    (config / "slimemold" / "digest.toml").write_text('room = "digest"\nat = "08:00"\n')
    seen_data = {"reviewed_merges": ["o/r#1"]}
    save_progress(
        state / "digest.json",
        Progress(
            None,
            {},
            Pending("2027-01-15", "digest", "first", seen_data, follow_up="second"),
        ),
    )

    def fake_send(room: str, alert: Alert, env: object, *, command: object = None) -> None:
        if not alert.key.endswith("-report"):
            raise Retained("undeliverable", "too long")

    monkeypatch.setattr(_cmd_common, "send", fake_send)
    paths = _cmd_common.ClockPaths(
        config_home=config,
        state_dir=state,
        home=tmp_path,
        env={},
        alert_command=("stagedoor", "send"),
    )
    _cmd_clock_jobs.deliver_digest(paths, NOW)
    done = load_progress(state / "digest.json")
    assert done is not None and done.pending is None
    assert done.seen == seen_data


def test_waiting_line_shows_reason_for_pull_within_line_limit() -> None:
    item = {
        "kind": "pull",
        "key": "owner/unwatched#7",
        "title": "Update dependency " + "x" * 180,
        "url": "https://github.com/owner/unwatched/pull/7",
        "owner": None,
        "since": "2026-12-20T08:00:00Z",
        "reason": "checks fail; nobody is assigned",
    }
    line = waiting_line(item, NOW)
    assert len(line) <= LINE
    assert "(checks fail; nobody is assigned)" in line
    assert "https://github.com/owner/unwatched/pull/7" in line


def plain_item(key: str, since: str = "2027-01-10T08:00:00Z") -> dict[str, object]:
    slug, _, number = key.partition("#")
    return {
        "kind": "pull",
        "key": key,
        "title": f"Change {number}",
        "url": f"https://github.com/{slug}/pull/{number}",
        "owner": None,
        "since": since,
        "reason": None,
    }


def bot_item(key: str, login: str, since: str = "2027-01-10T08:00:00Z") -> dict[str, object]:
    return {**plain_item(key, since), "bot": login}


def waiting_doc(items: Sequence[Mapping[str, object]]) -> dict[str, object]:
    return {"complete": True, "problems": [], "items": list(items), "snoozed": []}


def test_bot_updates_are_summed_up_in_one_line_at_the_end() -> None:
    listing = waiting_doc(
        (
            plain_item("owner/project#12", "2027-01-09T08:00:00Z"),
            bot_item("owner/project#13", "dependabot", "2027-01-10T08:00:00Z"),
            bot_item("owner/project#14", "dependabot", "2027-01-11T08:00:00Z"),
            plain_item("owner/project#15", "2027-01-12T08:00:00Z"),
        )
    )

    lines = waiting_part(listing, NOW, 2000)

    assert lines[0] == "Waiting for you:"
    assert lines[-1] == (
        "2 updates by dependabot:"
        " https://github.com/owner/project/pull/13 https://github.com/owner/project/pull/14"
    )
    assert len([line for line in lines if line.startswith("- ")]) == 2


def test_one_bot_update_and_updates_by_several_bots_each_get_one_line() -> None:
    alone = waiting_part(waiting_doc((bot_item("owner/project#13", "renovate"),)), NOW, 1000)
    assert alone[-1] == "1 update by renovate: https://github.com/owner/project/pull/13"

    several = waiting_part(
        waiting_doc(
            (
                bot_item("owner/project#13", "renovate", "2027-01-11T08:00:00Z"),
                bot_item("owner/project#14", "dependabot", "2027-01-12T08:00:00Z"),
                bot_item("owner/project#15", "dependabot", "2027-01-13T08:00:00Z"),
            )
        ),
        NOW,
        1000,
    )
    assert several[-1] == (
        "3 updates: 2 by dependabot, 1 by renovate:"
        " https://github.com/owner/project/pull/13"
        " https://github.com/owner/project/pull/14"
        " https://github.com/owner/project/pull/15"
    )


def test_bot_links_that_do_not_fit_are_left_out_whole() -> None:
    listing = waiting_doc(
        tuple(bot_item(f"owner/project#{number}", "dependabot") for number in range(13, 18))
    )

    lines = waiting_part(listing, NOW, 1000)

    assert lines[-1] == (
        "5 updates by dependabot:"
        " https://github.com/owner/project/pull/13"
        " https://github.com/owner/project/pull/14"
        " https://github.com/owner/project/pull/15"
        " https://github.com/owner/project/pull/16"
    )


def test_the_bot_line_stays_when_the_waiting_list_is_cut() -> None:
    items: list[dict[str, object]] = [
        plain_item(f"owner/project#{number}", "2027-01-10T08:00:00Z") for number in range(20, 32)
    ]
    items.append(bot_item("owner/project#13", "dependabot", "2027-01-09T08:00:00Z"))

    lines = waiting_part(waiting_doc(items), NOW, 400)

    assert "and 9 more waiting" in lines
    assert lines[-1] == ("1 update by dependabot: https://github.com/owner/project/pull/13")
    assert not any(line.startswith("- ") and "owner/project#13" in line for line in lines)


def test_a_waiting_list_without_bots_gets_no_bot_line() -> None:
    listing = waiting_doc(
        (plain_item("owner/project#12"), plain_item("owner/project#15", "2027-01-12T08:00:00Z"))
    )

    lines = waiting_part(listing, NOW, 1000)

    assert lines[0] == "Waiting for you:"
    assert all(line.startswith("- ") for line in lines[1:])
    assert len(lines) == 3


def test_surplus_part_stays_within_budget_alongside_all_other_sections() -> None:
    done = done_part([f"Done {n} " + "d" * 300 for n in range(40)])
    surplus = tuple(f"P-{n} Surplus task {n} " + "s" * 100 for n in range(1, 20))
    queues = {
        f"o/project-{n:02}": reviewed_merges.Repository(
            "Pat",
            "2027-01-01T00:00:00Z",
            tuple(reviewed_merges.Item(n * 100 + i, "2027-01-01", False) for i in range(1, 15)),
        )
        for n in range(6)
    }
    sources = Sources(
        {f"agent-{n:02}": "## Next\n" + "w" * 400 for n in range(10)},
        {
            f"o/repo-{n:02}": Entry(
                int(NOW.timestamp()),
                tuple(Leftover("o/repo", m, "major", True) for m in range(1, 10)),
            )
            for n in range(6)
        },
        maintainer_label="Pat",
        merges=queues,
        tasks=TaskBoard(done, tuple(f"{n}. " + "o" * 300 for n in range(40)), surplus=surplus),
    )
    pending = draft(SETTINGS, Progress(None, {}), sources, NOW).pending
    assert pending is not None
    assert len(pending.text) < 3500
    sections = pending.text.split("\n\n")
    surplus_section = [
        sec for sec in sections if sec.startswith("Tasks started because of a surplus:")
    ]
    assert len(surplus_section) == 1
    lines = surplus_section[0].splitlines()
    assert lines[1].startswith("- P-1 Surplus task 1")
    assert lines[-1].startswith("and ") and lines[-1].endswith(" more")


def test_load_settings_accepts_optional_surplus_command(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    path.write_text(
        'room = "digest"\nat = "08:00"\n\n[tasks]\n'
        'finished_command = ["cmd", "done"]\n'
        'plan_command = ["cmd", "plan"]\n'
        'surplus_command = ["cmd", "surplus"]\n'
        'owner_field = "assignee"\n'
        'order_field = "rank"\n'
    )
    loaded = load_settings(path, tmp_path)
    assert loaded is not None and loaded.tasks == TaskSettings(
        ("cmd", "done"), ("cmd", "plan"), "assignee", "rank", ("cmd", "surplus")
    )
    path.write_text(
        'room = "digest"\nat = "08:00"\n\n[tasks]\n'
        'finished_command = ["cmd", "done"]\n'
        'plan_command = ["cmd", "plan"]\n'
        "surplus_command = []\n"
        'owner_field = "assignee"\n'
        'order_field = "rank"\n'
    )
    with pytest.raises(ValueError, match="surplus_command"):
        load_settings(path, tmp_path)
