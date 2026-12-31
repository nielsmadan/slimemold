import json
import os
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from reviews.test_work import NOW, Fleet, pull
from reviews.test_work import fleet as fleet  # noqa: PLC0414
from reviews.test_work import task as row
from slimemold.cli import main
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll as _cmd_poll
from slimemold.commands import waiting_push as _cmd_waiting_push
from slimemold.diagnostics.digest import (
    MESSAGE_LIMIT,
    Sources,
    TaskBoard,
    done_part,
    draft,
    load_settings,
    waiting_part,
)
from slimemold.reviews import github, poll, pull_list, waiting, work
from slimemold.reviews.github import Requested, Requests, Unreachable
from slimemold.reviews.poll import Snapshot
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.reviews.updates import Entry, Leftover
from slimemold.runtime.events import STDOUT
from slimemold.scheduler.clock_io import Services

HOUR = 3600
DAY = 24 * HOUR


def utc(epoch: float) -> str:
    return f"{datetime.fromtimestamp(epoch, UTC):%Y-%m-%dT%H:%M:%SZ}"


def requested(  # noqa: PLR0913
    number: int,
    ago: int | None = DAY,
    repo: str = "o/project",
    *,
    draft: bool = False,
    checks: str | None = None,
    bot: str | None = None,
) -> Requested:
    url = f"https://github.com/{repo}/pull/{number}"
    at = None if ago is None else utc(NOW - ago)
    return Requested(repo, number, f"Change {number}", url, at, draft=draft, checks=checks, bot=bot)


def task(
    number: int, *, state: str | None = None, tags: tuple[str, ...] = (), **fields: str
) -> dict[str, object]:
    return row(number, state=state, tags=list(tags), fields=fields)


class Waits:
    def __init__(self, fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fleet, self.patch = fleet, monkeypatch
        self.answer: Requests | Exception = Requests(())
        self.asked: list[tuple[str, str]] = []
        self.clock = NOW
        self.branches: dict[tuple[str, str], str] | Exception = {}
        self.branches_asked: list[list[tuple[str, str]]] = []
        monkeypatch.setenv("GH_TOKEN_O", "secret")
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.setattr(_cmd_poll, "review_requests", self.search)
        monkeypatch.setattr(_cmd_poll, "fetch", self.fetch)
        monkeypatch.setattr(_cmd_waiting_push, "branch_heads", self.heads)
        monkeypatch.setattr(_cmd_poll, "store_pull_list", lambda *_: True)
        monkeypatch.setattr(time, "time", lambda: float(self.clock))
        self.names('maintainer_names = ["Ada", "the keeper"]\n')
        fleet.tasks()
        fleet.pulls()

    def names(self, text: str) -> None:
        (self.fleet.root / waiting.CONFIG).write_text(text)

    def search(self, reviewer: str, token: str) -> Requests:
        self.asked.append((reviewer, token))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def heads(self, wanted: list[tuple[str, str]], token: str) -> dict[tuple[str, str], str]:
        assert token == os.environ["GH_TOKEN_O"]
        self.branches_asked.append(wanted)
        if isinstance(self.branches, Exception):
            raise self.branches
        return {pair: self.branches[pair] for pair in wanted if pair in self.branches}

    def fetch(self, *_: object, **__: object) -> Snapshot:
        return Snapshot("m", "SUCCESS", None, (), ())

    def poll(self, at: int = NOW, *, code: int = 0) -> None:
        self.clock = at
        config = str(self.fleet.root / "poll.toml")
        assert main(["poll", "--apply", "--config", config]) == code

    def shown(self, capsys: pytest.CaptureFixture[str], at: int | None = None) -> dict[str, Any]:
        capsys.readouterr()
        now = self.clock if at is None else at
        self.patch.setattr(time, "time", lambda: float(now))
        assert main(["work", "--json", "--config", str(self.fleet.config)]) == 0
        self.patch.setattr(time, "time", lambda: float(self.clock))
        found: dict[str, Any] = json.loads(capsys.readouterr().out)["waiting_for_maintainer"]
        return found


@pytest.fixture
def waits(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> Waits:
    return Waits(fleet, monkeypatch)


def keys(found: dict[str, Any]) -> list[str]:
    return [item["key"] for item in found["items"]]


def digest_pending(waits: Waits, sources: Sources | None = None) -> Any:
    config = waits.fleet.root / "digest.toml"
    config.write_text('room = "digest"\nat = "00:00"\n')
    settings = load_settings(config, waits.fleet.root)
    assert settings is not None
    now = datetime.fromtimestamp(waits.clock)
    listed = waiting.current(waits.fleet.root / "poll.toml", waits.fleet.state, waits.clock)
    progress = draft(settings, None, sources or Sources({}, waiting=listed), now)
    assert progress.pending is not None
    return progress.pending


def digest_of(waits: Waits, sources: Sources | None = None) -> str:
    return str(digest_pending(waits, sources).text)


def test_each_kind_of_item_is_listed_oldest_first(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper",), where="https://example.com/one"),
        task(2, state="blocked", why="waits for ada's answer", where="notes/two.md"),
        task(3, state="blocked", why="waits for Adam"),
        task(4, state="doing", why="Ada will see it"),
    )
    waits.answer = Requests((requested(30, ago=2 * DAY), requested(31, ago=None)))

    waits.poll()

    assert waits.shown(capsys) == {
        "complete": True,
        "problems": [],
        "items": [
            {
                "kind": "pull",
                "key": "o/project#30",
                "title": "Change 30",
                "url": "https://github.com/o/project/pull/30",
                "owner": "lead",
                "since": utc(NOW - 2 * DAY),
                "reason": None,
                "needs": None,
            },
            {
                "kind": "task",
                "key": "P-1",
                "title": "Task 1",
                "url": "https://example.com/one",
                "owner": "lead",
                "since": utc(NOW),
                "reason": None,
                "needs": None,
                "pull_state": None,
            },
            {
                "kind": "wait",
                "key": "P-2",
                "title": "Task 2",
                "url": None,
                "owner": None,
                "since": utc(NOW),
                "reason": "waits for ada's answer",
                "needs": None,
            },
            {
                "kind": "pull",
                "key": "o/project#31",
                "title": "Change 31",
                "url": "https://github.com/o/project/pull/31",
                "owner": "lead",
                "since": None,
                "reason": None,
                "needs": None,
            },
        ],
        "snoozed": [],
    }
    assert waits.asked == [("keeper", "secret")]


def test_a_waiting_task_shows_the_state_of_the_pull_request_it_links(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(
        pull(20, "Draft", state="draft", agent="lead"),
        pull(21, "Merged", state="merged", merged_at=NOW - 10),
        pull(22, "Waits", waiting_for=keeper),
    )
    waits.fleet.tasks(
        task(1, tags=("for-keeper",), where="https://github.com/o/project/pull/20"),
        task(2, tags=("for-keeper",), where="https://github.com/O/Project/pull/21#discussion_r7"),
        task(3, tags=("for-keeper",), where="https://example.com/three"),
        task(4, state="blocked", why="waits for Ada", where="https://github.com/o/project/pull/20"),
    )
    waits.answer = Requests((requested(22),))

    waits.poll()

    items = waits.shown(capsys)["items"]
    assert {i["key"]: i["pull_state"] for i in items if i["kind"] == "task"} == {
        "P-1": "draft",
        "P-2": "merged",
        "P-3": None,
    }
    assert all("pull_state" not in i for i in items if i["kind"] != "task")


def test_a_search_hit_and_a_waiting_pull_request_are_one_entry(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(
        pull(30, "Both", waiting_for=for_keeper, agent="birch"),
        pull(32, "Only listed", waiting_for=for_keeper),
        pull(33, "Waits for a reviewer"),
    )
    waits.answer = Requests((requested(30), requested(8, repo="elsewhere/tool")))

    waits.poll()

    assert [(i["key"], i["owner"], i["since"]) for i in waits.shown(capsys)["items"]] == [
        ("elsewhere/tool#8", None, utc(NOW - DAY)),
        ("o/project#30", "birch", utc(NOW - DAY)),
        ("o/project#32", "lead", None),
    ]


def test_a_task_that_points_at_a_listed_pull_request_is_left_out(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    link = "https://github.com/O/Project/pull/30/files"
    waits.fleet.tasks(task(1, tags=("for-keeper",), where=link))
    waits.answer = Requests((requested(30),))
    waits.poll()
    assert keys(waits.shown(capsys)) == ["o/project#30"]

    waits.answer = Requests(())
    waits.poll(NOW + HOUR)

    found = waits.shown(capsys)["items"]
    assert [(i["key"], i["since"]) for i in found] == [("P-1", utc(NOW))]


def test_first_seen_outlasts_a_restart_and_ends_with_the_item(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waiting_task = task(1, tags=("for-keeper",))
    waits.fleet.tasks(waiting_task)
    waits.poll()
    waits.poll(NOW + HOUR)
    assert [i["since"] for i in waits.shown(capsys)["items"]] == [utc(NOW)]

    waits.fleet.tasks()
    waits.poll(NOW + 2 * HOUR)
    assert waits.shown(capsys)["items"] == []

    waits.fleet.tasks(waiting_task)
    waits.poll(NOW + 3 * HOUR)
    assert [i["since"] for i in waits.shown(capsys)["items"]] == [utc(NOW + 3 * HOUR)]


def test_an_unread_task_list_keeps_what_was_there(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(task(1, tags=("for-keeper",)))
    waits.poll()

    waits.fleet.tasks(command=["false"])
    waits.poll(NOW + 300)

    found = waits.shown(capsys)
    assert (found["complete"], found["problems"]) == (False, [waiting.TASKS_UNREAD])
    assert [(i["key"], i["since"]) for i in found["items"]] == [("P-1", utc(NOW))]


def test_unreadable_names_keep_the_earlier_waits(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(task(2, state="blocked", why="waits for Ada"))
    waits.poll()

    waits.names("names = 1\n")
    waits.poll(NOW + 300)

    found = waits.shown(capsys)
    assert found["problems"] == [waiting.NAMES_UNREAD]
    assert [(i["kind"], i["since"]) for i in found["items"]] == [("wait", utc(NOW))]


def test_without_names_nothing_waits_on_a_hold_reason(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    (waits.fleet.root / waiting.CONFIG).unlink()
    waits.fleet.tasks(task(2, state="blocked", why="waits for Ada"))

    waits.poll()

    assert waits.shown(capsys) == {"complete": True, "problems": [], "items": [], "snoozed": []}


def test_a_name_past_the_shown_part_of_a_hold_reason_counts(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(task(2, state="blocked", why=f"{'after the rest ' * 80}ask Ada"))

    waits.poll()

    assert keys(waits.shown(capsys)) == ["P-2"]


@pytest.mark.parametrize(
    ("failure", "code"), [(Unreachable("down"), 0), (ValueError("refused"), 1)]
)
def test_a_failed_search_is_not_an_empty_list(
    waits: Waits, capsys: pytest.CaptureFixture[str], failure: Exception, code: int
) -> None:
    waits.answer = failure

    waits.poll(code=code)

    assert waits.shown(capsys) == {
        "complete": False,
        "problems": [waiting.SEARCH_FAILED],
        "items": [],
        "snoozed": [],
    }
    text = digest_of(waits)
    assert f"Waiting for you:\nThis may not be the whole list: {waiting.SEARCH_FAILED}" in text


def test_a_failed_search_keeps_what_the_last_one_found(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(30),))
    waits.poll()

    waits.answer = Unreachable("down")
    waits.poll(NOW + 300)

    found = waits.shown(capsys)
    assert (found["complete"], keys(found)) == (False, ["o/project#30"])


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        (Requests((requested(30),), cut=True), waiting.SEARCH_CUT),
        (Requests((requested(30),), partial=True), waiting.SEARCH_PARTIAL),
    ],
)
def test_a_cut_or_partial_search_says_so(
    waits: Waits, capsys: pytest.CaptureFixture[str], answer: Requests, problem: str
) -> None:
    waits.answer = answer

    waits.poll()

    found = waits.shown(capsys)
    assert (found["complete"], found["problems"]) == (False, [problem])
    assert keys(found) == ["o/project#30"]


def test_a_list_older_than_a_few_rounds_is_incomplete(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.poll()
    assert waits.shown(capsys, at=NOW + waiting.STALE_AFTER - 300)["complete"] is True

    found = waits.shown(capsys, at=NOW + 2 * HOUR)

    assert found["problems"] == [
        "Review requests were last read 2 hours ago.",
        "Tasks were last read 2 hours ago.",
    ]
    assert found["complete"] is False


def test_the_age_of_the_pull_request_list_is_judged_when_it_is_shown(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.poll()

    found = waits.shown(capsys, at=NOW + waiting.STALE_AFTER)

    assert found["problems"] == ["Pull requests were last read 25 minutes ago."]


@pytest.mark.parametrize(("seconds", "collected"), [(12, False), (60, True)])
def test_a_collection_starts_only_with_time_for_the_search_and_the_tasks(
    waits: Waits, seconds: int, collected: bool
) -> None:
    root, state = waits.fleet.root, waits.fleet.state
    settings = load_poll(root / "poll.toml")
    assert settings is not None
    env = {"HOME": str(root), "PATH": os.defpath}
    paths = _cmd_common.ClockPaths(root, root, state, env, None)
    delivery = _cmd_common.PollDelivery(
        settings, Services(env), (), paths, as_clock=False, faults=[]
    )

    _cmd_poll.waiting_round(root / "poll.toml", delivery, STDOUT, time.monotonic() + seconds)

    assert (state / waiting.NAME).exists() is collected


def test_each_distinct_token_is_searched_once(
    waits: Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "general")

    waits.poll()

    assert waits.asked == [("keeper", "general"), ("keeper", "secret")]


def test_an_empty_list_is_one_line_in_the_digest(waits: Waits) -> None:
    waits.poll()

    assert digest_of(waits).split("\n\n")[1:] == ["Nothing is waiting for you."]


def test_the_digest_opens_with_the_list_work_shows(waits: Waits) -> None:
    waits.fleet.tasks(task(1, tags=("for-keeper",)))
    waits.answer = Requests((requested(30, ago=3 * DAY + HOUR),))
    waits.poll(NOW - 5 * HOUR)
    waits.clock = NOW
    waits.poll()

    assert digest_of(waits).split("\n\n")[1] == (
        "Waiting for you:\n"
        "- 3 days: o/project#30 Change 30 https://github.com/o/project/pull/30\n"
        "- 5 hours: P-1 Task 1"
    )


@pytest.mark.parametrize(
    ("offset", "age"),
    [
        (None, "age unknown"),
        (-59 * 60, "under 1 hour"),
        (-HOUR, "1 hour"),
        (-DAY, "1 day"),
        (DAY, "under 1 hour"),
    ],
)
def test_the_age_of_a_line(offset: int | None, age: str) -> None:
    since = None if offset is None else utc(NOW + offset)
    item = waiting.Item("task", "P-1", "Task 1", since=since)
    listed = waiting.listing(True, [], [item])

    lines = waiting_part(listed, datetime.fromtimestamp(NOW), 500)

    assert lines == ["Waiting for you:", f"- {age}: P-1 Task 1"]


def test_a_list_too_long_for_the_message_is_cut_and_counted(waits: Waits) -> None:
    waits.answer = Requests(tuple(requested(n, ago=DAY + 100 - n) for n in range(1, 61)))
    waits.poll()
    backlog = waiting.current(waits.fleet.root / "poll.toml", waits.fleet.state, waits.clock)
    updates = {"o/project": Entry(NOW, (Leftover("o/project", 99, "major"),))}
    crowded = Sources(
        {f"agent-{n}": "## Next\n" + "work " * 80 for n in range(9)},
        updates=updates,
        waiting=backlog,
    )

    pending = digest_pending(waits, crowded)

    assert len(pending.text) <= MESSAGE_LIMIT
    assert pending.follow_up is not None
    assert len(pending.follow_up) <= MESSAGE_LIMIT
    part = pending.text.split("\n\n")[1].splitlines()
    shown = len(part) - 2
    assert part[1].startswith("- 1 day: o/project#1 Change 1 ")
    assert part[-1] == f"and {60 - shown} more waiting"
    assert shown >= 15
    assert "\nNext:\n" in pending.follow_up
    assert "Dependency updates waiting for you:\nproject: #99 (major version)" in pending.follow_up


def test_a_short_list_leaves_the_other_parts_whole(waits: Waits) -> None:
    waits.answer = Requests((requested(30),))
    waits.poll()
    notes = {"sample": "## Next\n" + "work " * 80}
    listed = waiting.current(waits.fleet.root / "poll.toml", waits.fleet.state, waits.clock)

    with_list = digest_of(waits, Sources(notes, waiting=listed))
    without = digest_of(waits, Sources(notes))

    assert with_list.split("\n\n")[2] == without.split("\n\n")[1]


def test_a_list_collected_for_another_maintainer_is_not_shown(waits: Waits) -> None:
    waits.answer = Requests((requested(30),))
    waits.poll()
    poll_config = waits.fleet.root / "poll.toml"
    text = poll_config.read_text()
    poll_config.write_text(text.replace('maintainer = "keeper"', 'maintainer = "successor"'))

    listed = waiting.current(poll_config, waits.fleet.state, waits.clock)

    assert listed == waiting.incomplete(waiting.NOT_COLLECTED)


def test_an_update_in_the_list_is_not_repeated_under_updates(waits: Waits) -> None:
    waits.answer = Requests((requested(99),))
    waits.poll()
    listed = waiting.current(waits.fleet.root / "poll.toml", waits.fleet.state, waits.clock)
    updates = {
        "o/project": Entry(
            NOW, (Leftover("o/project", 99, "major"), Leftover("o/project", 98, "major"))
        )
    }

    text = digest_of(waits, Sources({}, updates=updates, waiting=listed))

    assert "Dependency updates waiting for you:\nproject: #98 (major version)" in text


def test_without_a_poll_the_digest_has_no_such_part(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    (waits.fleet.root / "poll.toml").unlink()

    assert waits.shown(capsys) == waiting.incomplete(waiting.NOT_CONFIGURED)
    assert "waiting" not in digest_of(waits).lower()


BAD_SINCE = json.dumps(
    {
        "version": 1,
        "maintainer": "keeper",
        **{name: {"items": [], "read_at": None, "problems": []} for name in ("search", "listed")},
        "tasks": {
            "items": [
                {
                    "kind": "task",
                    "key": "P-1",
                    "title": "",
                    "url": None,
                    "owner": None,
                    "since": "yesterday",
                    "reason": None,
                }
            ],
            "read_at": 1,
            "problems": [],
        },
    }
)


SMALL_SINCE = json.dumps(
    {
        "version": 1,
        "maintainer": "keeper",
        **{name: {"items": [], "read_at": None, "problems": []} for name in ("search", "listed")},
        "tasks": {
            "items": [
                {
                    "kind": "task",
                    "key": "P-1",
                    "title": "",
                    "url": None,
                    "owner": None,
                    "since": "2026-12-22t22:43:47z",
                    "reason": None,
                }
            ],
            "read_at": 1,
            "problems": [],
        },
    }
)


BAD_LISTED_READ_AT = json.dumps(
    {
        "version": 1,
        "maintainer": "keeper",
        **{
            name: {"items": [], "read_at": None, "problems": []}
            for name in ("search", "listed", "tasks")
        },
        "listed_read_at": {"o/project": True},
    }
)


@pytest.mark.parametrize(
    "text", ["{", '{"version": 2}', "[" * 100_000, BAD_SINCE, SMALL_SINCE, BAD_LISTED_READ_AT]
)
def test_a_damaged_store_is_said_and_then_replaced(
    waits: Waits, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    waits.poll()
    (waits.fleet.state / waiting.NAME).write_text(text)
    assert waits.shown(capsys) == waiting.incomplete(waiting.UNREADABLE)

    waits.poll(NOW + 300)

    assert waits.shown(capsys)["complete"] is True


def test_the_digest_the_clock_sends_carries_the_list(waits: Waits, tmp_path: Path) -> None:
    config = tmp_path / "sent/slimemold"
    config.mkdir(parents=True)
    (config / "poll.toml").write_text((waits.fleet.root / "poll.toml").read_text())
    (config / "digest.toml").write_text('room = "digest"\nat = "00:00"\n')
    sender = tmp_path / "sender"
    sender.write_text('#!/bin/sh\ncat > "$HOME/attempt"\necho \'{"ok": true}\'\n')
    sender.chmod(0o700)
    waits.answer = Requests((requested(30),))
    waits.poll()
    env = {"HOME": str(tmp_path), "PATH": os.defpath}
    paths = _cmd_common.ClockPaths(tmp_path, config.parent, waits.fleet.state, env, str(sender))

    _cmd_clock_jobs.send_digest(paths, datetime.fromtimestamp(NOW))

    assert "- 1 day: o/project#30 Change 30" in (tmp_path / "attempt").read_text()


def test_a_broken_collection_does_not_stop_the_poll(
    waits: Waits, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise KeyError("shape")

    monkeypatch.setattr(waiting, "read_tasks", broken)

    waits.poll(code=1)

    assert '"status": "waiting-error"' in capsys.readouterr().out


@pytest.mark.parametrize("count", [0, 8, 10, 16, 26, 39, 60])
def test_wake_problems_stay_whole_beside_any_list(waits: Waits, count: int) -> None:
    items = [
        waiting.Item("pull", f"o/project#{n}", "Change " * 9, since=utc(NOW)) for n in range(count)
    ]
    notices = tuple(f"Wake of agent-{n} failed. {'x' * 85}" for n in range(2))
    tasks = TaskBoard(
        done_part(tuple(f"Done {n}" for n in range(30))), tuple(["1. Open task"] * 40)
    )
    sources = Sources(
        {f"agent-{n}": "## Next\n" + "work " * 80 for n in range(6)},
        tasks=tasks,
        recovery_notices=notices,
        waiting=waiting.listing(True, [], items),
    )

    pending = digest_pending(waits, sources)

    assert len(pending.text) <= MESSAGE_LIMIT
    last = pending.follow_up or pending.text
    assert len(last) <= MESSAGE_LIMIT
    assert last.endswith("\n\n" + "\n".join(notices))


@pytest.mark.parametrize(
    "entry",
    [
        None,
        pull_list.Entry(None, False, ()),
        pull_list.Entry(NOW - 300, False, ()),
        pull_list.Entry(NOW - 5 * DAY, True, ()),
    ],
)
def test_a_repository_not_read_in_full_makes_the_list_incomplete(
    waits: Waits, capsys: pytest.CaptureFixture[str], entry: pull_list.Entry | None
) -> None:
    stored = {"o/project": pull_list.Entry(NOW - 300, True, ())}
    if entry is not None:
        stored["o/other"] = entry
    pull_list.save(waits.fleet.state / pull_list.NAME, stored, "dev", None)

    waits.poll()

    found = waits.shown(capsys)
    assert (found["complete"], found["problems"]) == (False, [waiting.PULLS_PARTIAL])


def test_one_token_that_fails_does_not_keep_reviewed_pull_requests(
    waits: Waits, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GH_TOKEN", "general")

    def one_fails(reviewer: str, token: str) -> Requests:
        if token == "general":  # noqa: S105
            raise Unreachable("down")
        return waits.search(reviewer, token)

    monkeypatch.setattr(_cmd_poll, "review_requests", one_fails)
    waits.answer = Requests((requested(30),))
    waits.poll()
    assert keys(waits.shown(capsys)) == ["o/project#30"]

    waits.answer = Requests(())
    waits.poll(NOW + 300)

    found = waits.shown(capsys)
    assert (found["items"], found["problems"]) == ([], [waiting.SEARCH_FAILED])


def test_backticks_stay_out_of_the_message_only() -> None:
    item = waiting.Item("task", "P-1", "Fix `run`")

    lines = waiting_part(waiting.listing(True, [], [item]), datetime.fromtimestamp(NOW), 500)

    assert lines[1] == "- age unknown: P-1 Fix run"


def node(
    number: int,
    *events: tuple[str | None, str],
    is_draft: bool = False,
    checks: str | None = "SUCCESS",
    author: Mapping[str, object] | None = None,
) -> dict[str, object]:
    rollup = None if checks is None else {"state": checks}
    return {
        "number": number,
        "title": f"Change {number}",
        "url": f"https://github.com/o/n/pull/{number}",
        "isDraft": is_draft,
        "author": author,
        "repository": {"nameWithOwner": "o/n"},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]},
        "timelineItems": {
            "nodes": [
                {"createdAt": at, "requestedReviewer": {"login": who} if who else {}}
                for who, at in events
            ]
        },
    }


def replying(reply: object) -> tuple[list[dict[str, Any]], github.Post]:
    sent: list[dict[str, Any]] = []

    def send(body: bytes, token: str) -> bytes:
        sent.append(json.loads(body))
        return json.dumps(reply).encode()

    return sent, send


def found(nodes: list[object], *, more: bool = False) -> dict[str, object]:
    return {"data": {"search": {"pageInfo": {"hasNextPage": more}, "nodes": nodes}}}


def test_the_search_takes_the_latest_request_for_the_reviewer() -> None:
    events = (
        ("Keeper", "2026-12-01T00:00:00Z"),
        ("keeper", "2026-12-03T00:00:00Z"),
        ("other", "2026-12-04T00:00:00Z"),
    )
    sent, send = replying(found([node(1, *events), node(2, (None, "2026-12-02T00:00:00Z"))]))

    answer = github.review_requests("keeper", "secret", send)

    assert [(r.number, r.requested_at) for r in answer.found] == [
        (1, "2026-12-03T00:00:00Z"),
        (2, None),
    ]
    assert (answer.cut, answer.partial) == (False, False)
    assert sent[0]["variables"]["q"] == (
        "is:pr is:open archived:false review-requested:keeper sort:created-asc"
    )


def test_the_search_names_the_bot_that_opened_the_pull_request() -> None:
    nodes = (
        node(
            1,
            ("keeper", "2026-12-03T00:00:00Z"),
            author={"login": "dependabot", "__typename": "Bot"},
        ),
        node(2, ("keeper", "2026-12-03T00:00:00Z"), author={"login": "dev", "__typename": "User"}),
        node(
            3,
            ("keeper", "2026-12-03T00:00:00Z"),
            author={"login": "app", "__typename": "Organization"},
        ),
        node(4, ("keeper", "2026-12-03T00:00:00Z"), author=None),
    )
    _, send = replying(found(list(nodes)))

    answer = github.review_requests("keeper", "secret", send)

    assert [pull.bot for pull in answer.found] == ["dependabot", None, None, None]


def test_a_bot_named_by_either_token_is_kept_when_the_answers_combine() -> None:
    first = Requests((requested(10, bot="dependabot"),))
    second = Requests((requested(10, repo="O/Project"),))

    for answers in ((first, second), (second, first)):
        (merged,) = waiting.combined_requests(answers)
        assert merged.bot == "dependabot"


def test_the_search_says_when_it_was_cut_or_answered_in_part() -> None:
    _, more = replying(found([node(1)], more=True))
    reply = {**found([node(1), None]), "errors": [{"type": "FORBIDDEN"}]}
    _, partly = replying(reply)

    assert github.review_requests("keeper", "secret", more).cut is True
    answer = github.review_requests("keeper", "secret", partly)
    assert (answer.partial, len(answer.found)) == (True, 1)


@pytest.mark.parametrize(
    "reply",
    [{"data": None, "errors": [{}]}, found([{"number": 1}]), [], {"data": {"search": None}}],
)
def test_an_unexpected_search_answer_is_refused(reply: object) -> None:
    _, send = replying(reply)

    with pytest.raises(ValueError, match="unexpected answer from GitHub"):
        github.review_requests("keeper", "secret", send)


def test_a_search_answer_that_is_not_json_is_unreachable() -> None:
    with pytest.raises(Unreachable, match="not JSON"):
        github.review_requests("keeper", "secret", lambda body, token: b"<html>")


def test_watched_repo_hides_failing_and_running_checks_until_green(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests(
        (
            requested(1, repo="o/project", checks="FAILURE"),
            requested(2, repo="o/project", checks="ERROR"),
            requested(3, repo="o/project", checks="PENDING"),
            requested(4, repo="o/project", checks="EXPECTED"),
            requested(5, repo="o/project", checks="SUCCESS"),
            requested(6, repo="o/project", checks=None),
            requested(7, repo="o/project", checks=poll.WITHHELD),
        )
    )
    waits.poll()
    assert keys(waits.shown(capsys)) == ["o/project#5", "o/project#6", "o/project#7"]

    waits.answer = Requests((requested(1, repo="o/project", checks="SUCCESS"),))
    waits.poll(at=NOW + 60)
    assert keys(waits.shown(capsys)) == ["o/project#1"]


def test_unwatched_repo_keeps_failing_checks_with_reason(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests(
        (
            requested(1, repo="o/unwatched", checks="FAILURE"),
            requested(2, repo="o/unwatched", checks="SUCCESS"),
            requested(3, repo="o/unwatched", checks=poll.WITHHELD),
        )
    )
    waits.poll()
    items = {item["key"]: item for item in waits.shown(capsys)["items"]}
    assert list(items) == ["o/unwatched#1", "o/unwatched#2", "o/unwatched#3"]
    assert items["o/unwatched#1"]["reason"] == waiting.FAILING_CHECKS
    assert items["o/unwatched#2"]["reason"] is None
    assert items["o/unwatched#3"]["reason"] is None


def test_draft_pull_request_is_excluded_even_when_requested(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests(
        (
            requested(1, repo="o/project", draft=True, checks="SUCCESS"),
            requested(2, repo="o/unwatched", draft=True, checks="SUCCESS"),
            requested(3, repo="o/project", draft=False, checks="SUCCESS"),
        )
    )
    waits.poll()
    assert keys(waits.shown(capsys)) == ["o/project#3"]


def test_search_reads_draft_and_withheld_check_state() -> None:
    error = {
        "type": "FORBIDDEN",
        "path": ["search", "nodes", 1, "commits", "nodes", 0, "commit", "statusCheckRollup"],
    }
    reply = {
        **found([node(1, is_draft=True, checks="FAILURE"), node(2, checks=None)]),
        "errors": [error],
    }
    _, send = replying(reply)
    answer = github.review_requests("keeper", "secret", send)
    assert answer.partial is False
    assert [(r.number, r.draft, r.checks) for r in answer.found] == [
        (1, True, "FAILURE"),
        (2, False, poll.WITHHELD),
    ]


def test_maintainer_tag_task_and_linked_pull_dedup(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(
        task(1, tags=("for-keeper",), where="https://github.com/o/project/pull/10"),
        task(2, tags=("for-keeper",), where="https://github.com/o/project/pull/11"),
    )
    waits.answer = Requests(
        (
            requested(10, repo="o/project", checks="SUCCESS"),
            requested(11, repo="o/project", checks="FAILURE"),
        )
    )
    waits.poll()
    assert keys(waits.shown(capsys)) == ["o/project#10", "P-2"]


@pytest.mark.parametrize("reverse", [False, True])
def test_search_part_combines_multiple_tokens_order_independently(reverse: bool) -> None:
    first = Requests(
        (
            requested(1, repo="o/project", checks=poll.WITHHELD),
            requested(2, repo="o/project", checks="SUCCESS"),
            requested(3, repo="o/project", draft=False, checks="SUCCESS"),
            requested(4, repo="o/unwatched", checks=poll.WITHHELD),
        )
    )
    second = Requests(
        (
            requested(1, repo="O/Project", checks="FAILURE"),
            requested(2, repo="o/project", checks="PENDING"),
            requested(3, repo="o/project", draft=True, checks="SUCCESS"),
            requested(4, repo="o/unwatched", checks="FAILURE"),
        )
    )
    answers = (second, first) if reverse else (first, second)
    settings = poll.Settings(
        "bot",
        "rev",
        "keeper",
        "alerts",
        {},
        (poll.Repo("o/project", "lead-a", (), "steward", ()),),
    )
    part = waiting.search_part(
        answers,
        failed=False,
        before=waiting.Part(),
        now=NOW,
        context=(settings, {}),
    )
    assert [(item.key, item.reason) for item in part.items] == [
        ("o/unwatched#4", waiting.FAILING_CHECKS)
    ]


def test_listed_items_excludes_drafts_and_failing_or_running_checks(waits: Waits) -> None:
    settings = load_poll(waits.fleet.root / "poll.toml")
    assert settings is not None
    maint = pull_list.Waiting("maintainer", settings.maintainer)
    stored = {
        "o/project": pull_list.Entry(
            NOW,
            True,
            (
                replace(pull(1, "One", state="draft", checks="passing"), waiting_for=maint),
                replace(pull(2, "Two", state="open", checks="failing"), waiting_for=maint),
                replace(pull(3, "Three", state="open", checks="running"), waiting_for=maint),
                replace(pull(4, "Four", state="open", checks="passing"), waiting_for=maint),
            ),
        )
    }
    assert [item.key for item in waiting.listed_items(settings, stored)] == ["o/project#4"]


def test_watched_repo_uses_stored_poll_checks_and_ignored_status() -> None:
    settings = poll.Settings(
        "bot",
        "rev",
        "keeper",
        "alerts",
        {},
        (
            poll.Repo("o/plain", "lead-a", (), "steward", ()),
            poll.Repo(
                "o/ignored",
                "lead-b",
                (),
                "steward",
                (),
                ignored_status=poll.CommitStatus("ci/lint", "lint failed"),
            ),
        ),
    )
    stored = {
        "o/plain": pull_list.Entry(
            NOW,
            True,
            (pull(1, "Could not start", state="open", checks="failing"),),
        ),
        "o/ignored": pull_list.Entry(
            NOW,
            True,
            (pull(2, "Only ignored red", state="open", checks="passing"),),
        ),
    }
    answers = (
        Requests(
            (
                requested(1, repo="o/plain", checks=None),
                requested(2, repo="o/ignored", checks="FAILURE"),
                requested(3, repo="o/plain", checks="FAILURE"),
                requested(4, repo="o/ignored", checks="FAILURE"),
            )
        ),
    )
    part = waiting.search_part(
        answers, failed=False, before=waiting.Part(), now=NOW, context=(settings, stored)
    )
    assert [item.key for item in part.items] == ["o/ignored#2", "o/ignored#4"]


def test_search_treats_odd_commit_or_unknown_rollup_as_withheld_for_that_pr_only() -> None:
    odd_commit = {**node(1), "commits": {"nodes": [{"commit": None}]}}
    null_commit_node = {**node(2), "commits": {"nodes": [None]}}
    unknown_state = {
        **node(3),
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "WEIRD"}}}]},
    }
    normal = node(4, checks="SUCCESS")
    _, send = replying(found([odd_commit, null_commit_node, unknown_state, normal]))
    answer = github.review_requests("keeper", "secret", send)
    assert answer.partial is False
    assert [(r.number, r.checks) for r in answer.found] == [
        (1, poll.WITHHELD),
        (2, poll.WITHHELD),
        (3, poll.WITHHELD),
        (4, "SUCCESS"),
    ]


def test_needs_marks_tasks_and_waits_with_both_tags_and_keeps_pulls_null(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.pulls(pull(20, "Draft", state="draft", agent="lead"))
    waits.fleet.tasks(
        task(
            1,
            who="lead",
            tags=("for-keeper", "needs-choice"),
            where="https://github.com/o/project/pull/20",
        ),
        task(2, who="lead", tags=("for-keeper", "needs-choice", "on-hold")),
        task(3, who="lead", tags=("for-keeper",)),
        task(4, state="blocked", why="waits for Ada", tags=("needs-choice",)),
        task(5, state="blocked", why="waits for Ada", tags=("needs-choice", "on-hold")),
        task(6, state="blocked", why="waits for Ada"),
        decision_tag="needs-choice",
        parked_tag="on-hold",
    )
    waits.answer = Requests((requested(30, ago=HOUR),))

    waits.poll()
    capsys.readouterr()
    assert main(["work", "--json", "--config", str(waits.fleet.config)]) == 0
    report = json.loads(capsys.readouterr().out)
    shown = report["waiting_for_maintainer"]

    assert {item["key"]: (item["kind"], item["needs"]) for item in shown["items"]} == {
        "o/project#30": ("pull", None),
        "P-1": ("task", "decision"),
        "P-2": ("task", "parked"),
        "P-3": ("task", "action"),
        "P-4": ("wait", "decision"),
        "P-5": ("wait", "parked"),
        "P-6": ("wait", "action"),
    }
    by_key = {item["key"]: item for item in shown["items"]}
    assert (by_key["P-1"]["needs"], by_key["P-1"]["pull_state"]) == ("decision", "draft")
    assert all("pull_state" in item for item in shown["items"] if item["kind"] == "task")
    assert all("pull_state" not in item for item in shown["items"] if item["kind"] != "task")
    for owner in report["owners"]:
        for entry in owner["tasks"]:
            assert "needs" not in entry

    with_tags = waiting_part(shown, datetime.fromtimestamp(waits.clock, UTC), MESSAGE_LIMIT)
    waits.fleet.tasks(
        task(
            1,
            who="lead",
            tags=("for-keeper", "needs-choice"),
            where="https://github.com/o/project/pull/20",
        ),
        task(2, who="lead", tags=("for-keeper", "needs-choice", "on-hold")),
        task(3, who="lead", tags=("for-keeper",)),
        task(4, state="blocked", why="waits for Ada", tags=("needs-choice",)),
        task(5, state="blocked", why="waits for Ada", tags=("needs-choice", "on-hold")),
        task(6, state="blocked", why="waits for Ada"),
    )
    waits.poll(at=NOW + 10)
    without_tags = waiting_part(
        waits.shown(capsys), datetime.fromtimestamp(waits.clock, UTC), MESSAGE_LIMIT
    )
    assert with_tags == without_tags
    text = "\n".join(with_tags)
    assert "P-1" in text and "P-2" in text and "P-3" in text
    for label in ("decision", "action", "parked"):
        assert label not in text


def test_needs_with_one_or_neither_tag_configured(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = (
        task(1, who="lead", tags=("for-keeper", "needs-choice")),
        task(2, who="lead", tags=("for-keeper", "on-hold")),
        task(3, state="blocked", why="waits for Ada"),
    )
    waits.answer = Requests((requested(30, ago=HOUR),))

    waits.fleet.tasks(*rows, decision_tag="needs-choice")
    waits.poll(at=NOW)
    assert {item["key"]: item["needs"] for item in waits.shown(capsys)["items"]} == {
        "o/project#30": None,
        "P-1": "decision",
        "P-2": "action",
        "P-3": "action",
    }

    waits.fleet.tasks(*rows, parked_tag="on-hold")
    waits.poll(at=NOW + 10)
    assert {item["key"]: item["needs"] for item in waits.shown(capsys)["items"]} == {
        "o/project#30": None,
        "P-1": "action",
        "P-2": "parked",
        "P-3": "action",
    }

    waits.fleet.tasks(*rows)
    waits.poll(at=NOW + 20)
    assert {item["key"]: item["needs"] for item in waits.shown(capsys)["items"]} == {
        "o/project#30": None,
        "P-1": None,
        "P-2": None,
        "P-3": None,
    }


@pytest.mark.parametrize(
    "line",
    [
        'decision_tag = ""',
        'decision_tag = "   "',
        "decision_tag = 123",
        'parked_tag = ""',
        'parked_tag = "   "',
        'parked_tag = ["on-hold"]',
    ],
)
def test_invalid_decision_or_parked_tag_rejected(tmp_path: Path, line: str) -> None:
    path = tmp_path / work.CONFIG
    path.write_text(f'list_command = ["/bin/true"]\n{line}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        work.settings(path)


def test_needs_on_snoozed_items_and_tag_change_waits_for_next_poll(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper", "needs-choice")),
        task(2, state="blocked", why="waits for Ada", tags=("on-hold",)),
        decision_tag="needs-choice",
        parked_tag="on-hold",
    )
    waits.answer = Requests((requested(30, ago=HOUR),))
    waits.poll(at=NOW)

    poll_cfg = str(waits.fleet.root / "poll.toml")
    state_dir = str(waits.fleet.state)
    for key in ("o/project#30", "P-1", "P-2"):
        assert (
            main(
                [
                    "waiting",
                    "snooze",
                    key,
                    "--until",
                    utc(NOW + DAY),
                    "--config",
                    poll_cfg,
                    "--state-dir",
                    state_dir,
                ]
            )
            == 0
        )

    shown = waits.shown(capsys)
    assert shown["items"] == []
    assert {item["key"]: item["needs"] for item in shown["snoozed"]} == {
        "o/project#30": None,
        "P-1": "decision",
        "P-2": "parked",
    }

    # Changing the tag in the task source does not show until the next poll.
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper", "on-hold")),
        task(2, state="blocked", why="waits for Ada"),
        decision_tag="needs-choice",
        parked_tag="on-hold",
    )
    assert {item["key"]: item["needs"] for item in waits.shown(capsys)["snoozed"]} == {
        "o/project#30": None,
        "P-1": "decision",
        "P-2": "parked",
    }

    # Next poll updates the mark and keeps the snooze intact.
    waits.poll(at=NOW + 60)
    after = waits.shown(capsys)
    assert after["items"] == []
    assert {item["key"]: item["needs"] for item in after["snoozed"]} == {
        "o/project#30": None,
        "P-1": "parked",
        "P-2": "action",
    }

    # Unreadable snooze file still preserves needs on the returned items.
    (waits.fleet.state / waiting.SNOOZES).write_text("{bad json\n")
    broken = waits.shown(capsys)
    assert broken["complete"] is False
    assert waiting.SNOOZES_UNREAD in broken["problems"]
    assert {item["key"]: item["needs"] for item in broken["items"]} == {
        "o/project#30": None,
        "P-1": "parked",
        "P-2": "action",
    }


def test_waiting_json_rollback_both_directions_and_corrupt_task_needs(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper", "needs-choice")),
        task(2, state="blocked", why="waits for Ada", tags=("on-hold",)),
        decision_tag="needs-choice",
        parked_tag="on-hold",
    )
    waits.poll(at=NOW)

    path = waits.fleet.state / waiting.NAME
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["task_needs"] == {"P-1": "decision", "P-2": "parked"}
    for part_name in ("search", "listed", "tasks"):
        assert set(raw[part_name].keys()) == {"items", "read_at", "problems"}
        for entry in raw[part_name]["items"]:
            assert "needs" not in entry
            assert isinstance(waiting.Item(**entry), waiting.Item)
        assert isinstance(waiting.part_from(raw[part_name]), waiting.Part)

    # Reading an older waiting.json without task_needs succeeds with needs=None.
    old_payload = {k: v for k, v in raw.items() if k != "task_needs"}
    path.write_text(json.dumps(old_payload) + "\n", encoding="utf-8")
    loaded = waiting.load(path)
    assert loaded is not None
    assert loaded.tasks.needs == {}
    assert {item["key"]: item["needs"] for item in waits.shown(capsys)["items"]} == {
        "P-1": None,
        "P-2": None,
    }

    # Corrupt task_needs is rejected as unreadable.
    for bad_needs in (
        ["decision"],
        {"P-1": "urgent"},
        {"P-1": "decision", "P-2": "urgent"},
        {"P-1": 1},
        {"P-1": None},
    ):
        path.write_text(json.dumps({**old_payload, "task_needs": bad_needs}) + "\n")
        with pytest.raises(ValueError):
            waiting.load(path)

    # When neither tag is configured, task_needs is omitted from waiting.json.
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll(at=NOW + 60)
    assert "task_needs" not in json.loads(path.read_text(encoding="utf-8"))


def waiting_item(key: str, since: str | None = None) -> waiting.Item:
    slug, _, number = key.partition("#")
    return waiting.Item(
        "pull", key, f"Change {number}", f"https://github.com/{slug}/pull/{number}", since=since
    )


def test_the_served_list_names_the_bot_whichever_place_the_item_comes_from() -> None:
    bot_pull = waiting_item("o/project#30", utc(NOW - DAY))
    person_pull = waiting_item("o/project#31", utc(NOW - HOUR))
    listed_only = waiting_item("o/other#32", utc(NOW - 2 * DAY))
    stored = waiting.Stored(
        "keeper",
        waiting.Part((bot_pull,), NOW, ()),
        waiting.Part((person_pull, bot_pull, listed_only), NOW, ()),
        waiting.Part((), NOW, ()),
        bots={"o/project#30": "dependabot", "o/other#32": "renovate"},
    )

    doc: dict[str, Any] = waiting.document(stored, NOW, ())

    by_key = {item["key"]: item for item in doc["items"]}
    assert set(by_key) == {"o/project#30", "o/project#31", "o/other#32"}
    assert by_key["o/project#30"]["bot"] == "dependabot"
    assert by_key["o/other#32"]["bot"] == "renovate"
    assert "bot" not in by_key["o/project#31"]
    snoozes = (
        waiting.Snooze("pull", "o/project#30", utc(NOW + DAY), utc(NOW), bot_pull.since, None),
    )
    snoozed_doc: dict[str, Any] = waiting.document(stored, NOW, snoozes)
    assert [item["key"] for item in snoozed_doc["items"]] == ["o/other#32", "o/project#31"]
    (snoozed,) = snoozed_doc["snoozed"]
    assert snoozed["key"] == "o/project#30"
    assert snoozed["bot"] == "dependabot"


def test_learned_bots_come_from_the_search_and_prune_only_on_a_whole_round() -> None:
    answers = (
        Requests(
            (
                requested(30, bot="dependabot"),
                requested(31),
                requested(32, repo="o/other", bot="renovate"),
            )
        ),
    )
    before = {"o/gone#9": "dependabot"}
    items = (
        waiting_item("o/project#30"),
        waiting_item("o/project#31"),
        waiting_item("o/other#32"),
    )

    learned = waiting.learned_bots(before, answers, items, whole=True)

    assert learned == {"o/project#30": "dependabot", "o/other#32": "renovate"}
    unsure = waiting.learned_bots(before, answers, items, whole=False)
    assert unsure == {
        "o/gone#9": "dependabot",
        "o/project#30": "dependabot",
        "o/other#32": "renovate",
    }


def test_the_search_place_names_a_bot_and_a_person_on_the_waiting_list(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.pulls(
        pull(14, "Waits for the keeper", waiting_for=pull_list.Waiting("maintainer", "keeper"))
    )
    waits.answer = Requests((requested(30, bot="dependabot"), requested(31, ago=HOUR)))
    waits.poll()

    shown = waits.shown(capsys)

    assert {item["key"]: item.get("bot") for item in shown["items"]} == {
        "o/project#30": "dependabot",
        "o/project#31": None,
        "o/project#14": None,
    }
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert stored.bots == {"o/project#30": "dependabot"}


def test_waiting_json_bots_rollback_both_directions_and_corrupt_bots(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.pulls(
        pull(14, "Waits for the keeper", waiting_for=pull_list.Waiting("maintainer", "keeper"))
    )
    waits.answer = Requests((requested(30, bot="dependabot"), requested(31, ago=HOUR)))
    waits.poll(at=NOW)

    path = waits.fleet.state / waiting.NAME
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["bots"] == {"o/project#30": "dependabot"}
    # An older build reads the items strictly and ignores unknown top-level keys.
    for part_name in ("search", "listed", "tasks"):
        for entry in raw[part_name]["items"]:
            assert "bot" not in entry
            assert isinstance(waiting.Item(**entry), waiting.Item)
    assert set(raw) == {
        "version",
        "maintainer",
        "search",
        "listed",
        "tasks",
        "search_started_at",
        "tasks_started_at",
        "bots",
    }
    stored = waiting.load(path)
    assert stored is not None
    assert stored.bots == {"o/project#30": "dependabot"}
    assert {item["key"]: item.get("bot") for item in waits.shown(capsys)["items"]} == {
        "o/project#30": "dependabot",
        "o/project#31": None,
        "o/project#14": None,
    }

    # Reading an older waiting.json without bots succeeds with no bot named.
    old_payload = {key: value for key, value in raw.items() if key != "bots"}
    path.write_text(json.dumps(old_payload) + "\n", encoding="utf-8")
    loaded = waiting.load(path)
    assert loaded is not None
    assert loaded.bots == {}
    assert {item["key"]: item.get("bot") for item in waits.shown(capsys)["items"]} == {
        "o/project#30": None,
        "o/project#31": None,
        "o/project#14": None,
    }

    # Corrupt bots is rejected as unreadable.
    for bad_bots in (
        ["dependabot"],
        {"o/project#30": 1},
        {"o/project#30": ""},
        {"o/project#30": None},
    ):
        path.write_text(json.dumps({**old_payload, "bots": bad_bots}) + "\n")
        with pytest.raises(ValueError):
            waiting.load(path)

    # When no bot waits, bots is omitted from waiting.json.
    waits.answer = Requests((requested(31, ago=HOUR),))
    waits.poll(at=NOW + 60)
    assert "bots" not in json.loads(path.read_text(encoding="utf-8"))


def test_failed_task_read_keeps_items_and_needs_together(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper", "needs-choice")),
        task(2, who="lead", tags=("for-keeper", "on-hold")),
        decision_tag="needs-choice",
        parked_tag="on-hold",
    )
    waits.poll(at=NOW)
    assert {item["key"]: item["needs"] for item in waits.shown(capsys)["items"]} == {
        "P-1": "decision",
        "P-2": "parked",
    }

    monkeypatch.setattr(
        waiting, "read_tasks", lambda _cfg, _env, at: waiting.TaskRead(at, failed=True)
    )
    waits.poll(at=NOW + 60)
    after = waits.shown(capsys)
    assert after["complete"] is False
    assert waiting.TASKS_UNREAD in after["problems"]
    assert {item["key"]: item["needs"] for item in after["items"]} == {
        "P-1": "decision",
        "P-2": "parked",
    }


def test_overlapping_older_poll_does_not_bring_old_needs_mark_back(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper", "needs-choice")),
        decision_tag="needs-choice",
        parked_tag="on-hold",
    )
    waits.poll(at=NOW)
    real_tasks = waiting.read_tasks

    def overlap(config_dir: Path, env: dict[str, str], at: int) -> waiting.TaskRead:
        old_read = real_tasks(config_dir, env, at)
        monkeypatch.setattr(waiting, "read_tasks", real_tasks)
        # Newer poll starts later (NOW + 20) with updated tag and saves first.
        waits.fleet.tasks(
            task(1, who="lead", tags=("for-keeper", "on-hold")),
            decision_tag="needs-choice",
            parked_tag="on-hold",
        )
        waits.poll(at=NOW + 20)
        waits.clock = NOW + 25
        return old_read

    monkeypatch.setattr(waiting, "read_tasks", overlap)
    waits.poll(at=NOW + 10)

    shown = waits.shown(capsys, at=NOW + 25)
    assert shown["complete"] is True
    assert [(item["key"], item["needs"]) for item in shown["items"]] == [("P-1", "parked")]


def test_waiting_names_follows_config_link_while_state_refuses_symlink(tmp_path: Path) -> None:
    store = tmp_path / ".slimemold-rules" / "current"
    store.mkdir(parents=True)
    (store / waiting.CONFIG).write_text('maintainer_names = ["Ada", "the maintainer"]\n')
    link = tmp_path / waiting.CONFIG
    link.symlink_to(Path(".slimemold-rules", "current", waiting.CONFIG))
    assert waiting.names(link) == ("Ada", "the maintainer")
    state_target = tmp_path / "waiting-target.json"
    state_target.write_text("{}\n")
    state_link = tmp_path / waiting.NAME
    state_link.symlink_to("waiting-target.json")
    with pytest.raises(OSError):
        waiting.load(state_link)
