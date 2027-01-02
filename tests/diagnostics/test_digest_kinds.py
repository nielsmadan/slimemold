import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.commands import clock_jobs
from slimemold.commands.common import ClockPaths
from slimemold.diagnostics import digest_tasks
from slimemold.diagnostics.digest import (
    JOB_TEXT_LIMIT,
    JobText,
    MergedRepos,
    ReleasedRepos,
    Sources,
    TaskCounts,
    compose,
    job_text_from_row,
    job_text_section,
    kinds_heading,
    load_settings,
    load_settings_for_install,
)
from slimemold.diagnostics.digest_kinds import count_kinds, split_result
from slimemold.jobs import store as job_store

KINDS = (("feature", "New features"), ("repair", "Repairs"), ("chore", "Upkeep"))
NOW = datetime(2026, 1, 2, 9).astimezone()
BLOCK = "```kinds\nP-3 chore\nP-4 feature\nP-5 chore\n```"


def test_kinds_keep_the_configured_order_and_skip_zero() -> None:
    sorting = {"P-1": "chore", "P-2": "feature", "P-3": "chore"}
    assert count_kinds(KINDS, ["P-1", "P-2", "P-3"], sorting) == (
        ("New features", 1),
        ("Upkeep", 2),
    )


@pytest.mark.parametrize(
    "sorting",
    [
        pytest.param({}, id="not-named"),
        pytest.param({"P-1": "mystery"}, id="unknown-kind"),
        pytest.param({"P-1": None}, id="two-kinds"),
        pytest.param({"P-9": "chore"}, id="other-task"),
    ],
)
def test_a_task_without_a_usable_kind_is_not_sorted(sorting: dict[str, str | None]) -> None:
    assert count_kinds(KINDS, ["P-0", "P-1"], {"P-0": "repair", **sorting}) == (
        ("Repairs", 1),
        ("not sorted", 1),
    )


@pytest.mark.parametrize(
    "sorting",
    [
        pytest.param({}, id="no-usable-line"),
        pytest.param({"P-1": "mystery", "P-2": None}, id="no-usable-kind"),
    ],
)
def test_no_breakdown_when_nothing_could_be_sorted(sorting: dict[str, str | None]) -> None:
    assert count_kinds(KINDS, ["P-1", "P-2"], sorting) == ()


def test_counts_always_add_up_to_the_tasks_given() -> None:
    keys = [f"P-{number}" for number in range(40)]
    names = ["feature", "repair", "mystery", None]
    sorting = {key: names[index % 4] for index, key in enumerate(keys[:30])}
    assert sum(count for _, count in count_kinds(KINDS, keys, sorting)) == len(keys)


def test_no_configured_kinds_count_nothing() -> None:
    assert count_kinds((), ["P-1"], {"P-1": "chore"}) == ()


def test_no_block_counts_nothing() -> None:
    assert count_kinds(KINDS, ["P-1"], None) == ()


@pytest.mark.parametrize(
    ("result", "text", "sorting"),
    [
        pytest.param("Summary.", "Summary.", None, id="no-block"),
        pytest.param("Summary.\n\n```kinds\nP-1 a\n```", "Summary.", {"P-1": "a"}, id="block"),
        pytest.param("Summary.\n```kinds\nP-1 a", "Summary.", {"P-1": "a"}, id="not-closed"),
        pytest.param("```kinds\nP-1 a\n```\nAfter.", "After.", {"P-1": "a"}, id="text-after"),
        pytest.param("~~~ kinds\nP-1 a\n~~~", "", {"P-1": "a"}, id="only-a-block"),
        pytest.param("S.\n```kinds\n```", "S.", {}, id="empty-block"),
        pytest.param(
            "S.\n```kinds\nP-1\n\nP-2 a b\nP-3 a\n```", "S.", {"P-3": "a"}, id="malformed-lines"
        ),
        pytest.param("S.\n```kinds\nP-1 a\nP-1 b\nP-1 a\n```", "S.", {"P-1": None}, id="two-kinds"),
        pytest.param("S.\n```kinds\nP-1 a\nP-1 a\n```", "S.", {"P-1": "a"}, id="same-kind-twice"),
        pytest.param(
            "S.\n\n    ```kinds\n    P-1 a\n    ```\nAfter.",
            "S.\n\nAfter.",
            {"P-1": "a"},
            id="spaces",
        ),
        pytest.param("S.\n\t```kinds\n\tP-1 a\n\t```", "S.", {"P-1": "a"}, id="tab"),
        pytest.param("S.\n```text\nP-1 a\n```", "S.\n```text\nP-1 a\n```", None, id="other-fence"),
    ],
)
def test_split_result(result: str, text: str, sorting: dict[str, str | None] | None) -> None:
    assert split_result(result) == (text, sorting)


def test_a_block_longer_than_the_text_limit_leaves_the_text_whole() -> None:
    summary = "x" * (JOB_TEXT_LIMIT - 200)
    rows = "\n".join(f"PROJECT-{number} feature" for number in range(500))
    assert len(rows) > JOB_TEXT_LIMIT
    job_text = job_text_from_row(
        ("succeeded", "succeeded", f"{summary}\n\n```kinds\n{rows}\n```\n")
    )
    assert job_text_section(job_text, markdown=True) == [summary]
    assert job_text.kinds is not None
    assert len(job_text.kinds) == 500


def test_a_failed_run_has_no_kinds() -> None:
    assert job_text_from_row(("failed", "failed", BLOCK)).kinds is None


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        pytest.param(
            False,
            "Tasks done: 5 (2 asked for by the operator)\nWhat the other 3 were for:\n- Fixes (seen): 2\n- not sorted: 1\n\nDone.",
            id="plain",
        ),
        pytest.param(
            True,
            "- **Tasks done:** 5 (2 asked for by the operator)\n"
            "- **What the other 3 were for:**\n"
            "  - Fixes \\(seen\\): 2\n  - not sorted: 1\n\nDone.",
            id="markdown",
        ),
    ],
)
def test_kinds_are_listed_under_tasks_done(markdown: bool, expected: str) -> None:
    sources = Sources(
        tasks=TaskCounts(5, asked=2),
        job_text=JobText("Done."),
        kinds=(("Fixes (seen)", 2), ("not sorted", 1)),
    )
    assert expected in compose(sources, NOW, markdown=markdown)


@pytest.mark.parametrize(
    ("tasks", "expected"),
    [
        pytest.param(TaskCounts(5, asked=2), "What the other 3 were for:", id="some-asked"),
        pytest.param(TaskCounts(3, asked=2), "What the other one was for:", id="one-left"),
        pytest.param(TaskCounts(3, asked=0), "What they were for:", id="none-asked"),
        pytest.param(TaskCounts(3), "What they were for:", id="asked-not-known"),
    ],
)
def test_heading_says_which_tasks_the_kinds_cover(tasks: TaskCounts, expected: str) -> None:
    assert kinds_heading(tasks) == expected


def test_load_settings_reads_kinds_in_order(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    path.write_text('room="daily"\nat="08:00"\n[kinds]\nrepair="Repairs"\nchore="Upkeep"\n')
    settings = load_settings_for_install(path)
    assert settings is not None
    assert settings.kinds == (("repair", "Repairs"), ("chore", "Upkeep"))


@pytest.mark.parametrize(
    "kinds",
    [
        pytest.param('kinds = "chore"', id="not-a-table"),
        pytest.param("[kinds]\nchore = 1", id="label-not-text"),
        pytest.param('[kinds]\nchore = " "', id="blank-label"),
        pytest.param(f'[kinds]\nchore = "{"x" * 65}"', id="long-label"),
        pytest.param('[kinds]\n"two words" = "Upkeep"', id="name-with-space"),
        pytest.param("[kinds]\n" + "\n".join(f'k{n} = "K"' for n in range(11)), id="too-many"),
    ],
)
def test_faulty_kinds_are_refused_on_install_and_ignored_by_the_clock(
    tmp_path: Path, kinds: str
) -> None:
    path = tmp_path / "digest.toml"
    path.write_text(f'room="daily"\nat="08:00"\n{kinds}\n')
    with pytest.raises(ValueError, match="kinds:"):
        load_settings_for_install(path)
    settings = load_settings(path)
    assert settings is not None
    assert settings.kinds == ()
    assert settings.kinds_problem is not None


class Fleet:
    def __init__(self, home: Path) -> None:
        self.config = home / "config/slimemold"
        self.config.mkdir(parents=True)
        self.state = home / "clock"
        self.state.mkdir()
        self.sent = home / "sent"
        sender = self.sender = home / "sender"
        sender.write_text(f"#!/bin/sh\ncat > '{self.sent}'\necho '{{\"ok\": true}}'\n")
        sender.chmod(0o700)
        rows = [
            {
                "uid": f"u{number}",
                "key": f"P-{number}",
                "title": "A task",
                "fields": {"by": "operator" if number == 2 else "agent"},
            }
            for number in range(2, 7)
        ]
        finished = self.finished = home / "finished"
        finished.write_text(json.dumps({"schema_version": 1, "tasks": rows}))
        self.tasks = f'[tasks]\nfinished_command=["/bin/cat", "{finished}"]\nasked_field="by"\nasked_value="operator"\n'
        self.paths = ClockPaths(
            home, self.config.parent, self.state, {"HOME": str(home)}, str(sender)
        )
        (self.state / digest_tasks.STATE).write_text('{"seen": [], "batch": null, "staged": []}')

    def send(self, kinds: str, result: str) -> str:
        (self.config / "digest.toml").write_text(
            f'room="daily"\nat="08:00"\ntext_job="summary"\n{self.tasks}{kinds}'
        )
        ended = int(NOW.timestamp()) - 60
        with job_store.job_transaction(self.state, initialize=True) as db:
            run = job_store.create_run(
                db,
                job="summary",
                source="schedule",
                limit_minutes=30,
                created_at=ended - 60,
                state="succeeded",
                ended_at=ended,
            )
            db.execute(
                "UPDATE job_runs SET finish_outcome='succeeded', result_text=? WHERE run_id=?",
                (result, run.run_id),
            )
        clock_jobs.send_digest(self.paths, NOW)
        return self.sent.read_text() if self.sent.exists() else ""


@pytest.fixture
def fleet(tmp_path: Path) -> Fleet:
    return Fleet(tmp_path)


def test_kinds_and_releases_share_one_digest() -> None:
    sources = Sources(
        tasks=TaskCounts(3, asked=1),
        merges=MergedRepos(1, (("one", 1),)),
        released=ReleasedRepos((("one", ("v2",)),)),
        job_text=JobText("Done."),
        kinds=(("Repairs", 2),),
    )
    assert compose(sources, NOW).split("\n\n", 1)[1] == (
        "Numbers\nTasks done: 3 (1 asked for by the operator)\n"
        "What the other 2 were for:\n- Repairs: 2\n"
        "Merged pull requests by the agents: 1\n- one: 1\n\n"
        "Released\n- one: v2\n\nDone."
    )


@pytest.mark.parametrize("markdown", [False, True], ids=["plain", "markdown"])
def test_a_breakdown_that_does_not_fit_leaves_the_rest_whole(markdown: bool) -> None:
    sources = Sources(
        tasks=TaskCounts(10),
        released=ReleasedRepos((("one", ("v2",)),)),
        job_text=JobText("x" * JOB_TEXT_LIMIT),
        kinds=tuple((str(number) + "&" * 200, 1) for number in range(10)),
    )
    text = compose(sources, NOW, markdown=markdown)
    assert text == compose(replace(sources, kinds=()), NOW, markdown=markdown)
    assert "v2" in text


@pytest.mark.parametrize("kinds", ["", '[kinds]\nchore="Upkeep"\n'], ids=["off", "on"])
def test_rows_of_an_indented_block_are_not_sent(fleet: Fleet, kinds: str) -> None:
    text = fleet.send(kinds, "Before.\n\n    ```kinds\n    P-3 chore\n    ```\n\nAfter.")
    assert "Before." in text
    assert "After." in text
    assert "P-3" not in text
    assert ("- Upkeep: 1" in text) == bool(kinds)


def test_sent_digest_sorts_the_tasks_not_asked_for(fleet: Fleet) -> None:
    text = fleet.send('[kinds]\nfeature="New features"\nchore="Upkeep"\n', f"Summary.\n\n{BLOCK}")
    assert (
        "Tasks done: 5 (1 asked for by the operator)\n"
        "What the other 4 were for:\n"
        "- New features: 1\n- Upkeep: 2\n- not sorted: 1\n\n"
        "Summary.\n\nUsage" in text
    )
    memory = json.loads((fleet.state / digest_tasks.STATE).read_bytes())
    assert memory.keys() == {"seen", "batch", "staged"}


def test_faulty_kinds_still_send_the_digest(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    text = fleet.send("[kinds]\nchore=1\n", f"Summary.\n\n{BLOCK}")
    assert "Tasks done: 5 (1 asked for by the operator)\n\nSummary.\n\nUsage" in text
    assert "kinds-ignored" in capsys.readouterr().err


def list_tasks(fleet: Fleet, config: str | None = None) -> int:
    (fleet.config / "digest.toml").write_text(
        f'room="daily"\nat="08:00"\n{fleet.tasks if config is None else config}'
    )
    return cli.main(
        [
            "digest",
            "--tasks",
            "--config",
            str(fleet.config / "digest.toml"),
            "--state-dir",
            str(fleet.state),
        ]
    )


def test_tasks_lists_what_the_next_digest_sorts_without_writing(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    before = {path.name: path.read_bytes() for path in fleet.state.iterdir()}
    assert list_tasks(fleet) == 0
    assert capsys.readouterr().out == "".join(f"P-{number}\tA task\n" for number in range(3, 7))
    assert {path.name: path.read_bytes() for path in fleet.state.iterdir()} == before


def test_tasks_prints_a_title_on_one_line(fleet: Fleet, capsys: pytest.CaptureFixture[str]) -> None:
    row = {"uid": "u9", "key": "P-9", "title": "Two\nlines\tand \x1b[31mred", "fields": {}}
    fleet.finished.write_text(json.dumps({"schema_version": 1, "tasks": [row]}))
    assert list_tasks(fleet) == 0
    assert capsys.readouterr().out == "P-9\tTwo lines and [31mred\n"


def test_tasks_of_a_saved_digest_stay_listed_until_it_is_delivered(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.sender.write_text("#!/bin/sh\nexit 1\n")
    fleet.send("", "Summary.")
    assert list_tasks(fleet) == 0
    assert len(capsys.readouterr().out.splitlines()) == 4


def test_tasks_prints_nothing_once_all_are_reported(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.send("", "Summary.")
    assert list_tasks(fleet) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        pytest.param("", "no task list is configured", id="not-configured"),
        pytest.param(
            '[tasks]\nfinished_command=["/nonexistent/list"]\n', "unavailable", id="no-command"
        ),
        pytest.param('[tasks]\nfinished_command=["/bin/echo"]\n', "invalid", id="bad-output"),
        pytest.param(
            '[tasks]\nfinished_command=["/bin/echo", \'{"schema_version": 1, "tasks": [1]}\']\n',
            "invalid task",
            id="bad-row",
        ),
    ],
)
def test_tasks_fails_with_the_reason(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], config: str, reason: str
) -> None:
    assert list_tasks(fleet, config) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert reason in captured.err


def test_tasks_fails_when_the_memory_is_missing_after_a_digest(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.send("", "Summary.")
    (fleet.state / digest_tasks.STATE).unlink()
    assert list_tasks(fleet) == 1
    assert "memory is missing" in capsys.readouterr().err
