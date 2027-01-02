import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from fixtures.dispatch_fixture import Worker, finish_worker, ready_worker
from sessions.test_terminal import BEGAN, MAIN, RUNNING, STARTED, Answers, envelope, record, store
from slimemold import cli
from slimemold.cli import main
from slimemold.commands import common as cli_common
from slimemold.config import clock_install, service_policy
from slimemold.providers import pace, pace_config
from slimemold.reviews import pull_list, stale_pulls, task_list, work
from slimemold.reviews.poll import Listed
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.self_exit import Process
from slimemold.sessions import terminal
from slimemold.spores.attempt_exit import verify_exit
from slimemold.spores.attempt_readiness import SCHEMA
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.attempt_start import ROOTS, STARTS
from slimemold.spores.dispatch import NAME as DISPATCH
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction

NOW = int(time.time())
DAY = 86400
REPORTED = int(datetime(2027, 1, 15, 8, tzinfo=UTC).timestamp())
SPAWNED = int(BEGAN.timestamp())
POLL = """
dev = "dev"
maintainer = "keeper"
alerts_room = "alerts"

[repo."o/project"]
lead = "lead"
review = "maintainer"

[repo."o/other"]
lead = "birch"
review = "maintainer"
"""
WORK = {
    "owner_field": "who",
    "hold_field": "why",
    "link_field": "where",
    "in_progress_states": ["doing"],
    "blocked_states": ["waiting", "blocked"],
    "maintainer_tag": "for-keeper",
    "stale_after_days": 5,
    "extra_owners": ["liaison", "absent"],
}
BOUND = (
    ("lead", "claude", "s1", "live", f"-S {MAIN} lead:%1", 100, None, STARTED),
    ("birch", "codex", "s2", "live", f"-S {MAIN} birch:%2", 7, 200, STARTED),
)
RECORDS = (
    record("claude", "s1"),
    record("codex", "s2", phase="compacting", session={"id": "s2", "title": "Sort\nthe  list"}),
    record(
        "claude",
        "s9",
        phase="permission",
        running=True,
        remoteHost=None,
        process={"pid": 300, "startedAt": STARTED},
        tmux={"socket": MAIN, "sessionName": "liaison", "pane": "%9"},
        session={"id": "s9"},
    ),
)


def stamp(epoch: float) -> str:
    return f"{datetime.fromtimestamp(epoch, UTC):%Y-%m-%dT%H:%M:%SZ}"


def task(number: int, **fields: object) -> dict[str, object]:
    base = {
        "uid": f"u{number}",
        "key": f"P-{number}",
        "title": f"Task {number}",
        "fields": {},
        "tags": [],
    }
    return {**base, **fields}


TASKS = (
    task(1, fields={"who": "lead"}, state="doing", updated=stamp(NOW - 5 * DAY)),
    task(2, fields={"who": "lead", "why": "waits for P-9"}, state="waiting", updated=stamp(0)),
    task(3, fields={"who": "lead"}, state="blocked", updated=stamp(NOW - 5 * DAY + 1)),
    task(4, fields={"who": "birch"}, tags=["for-keeper"]),
    task(5, fields={"who": "somebody"}, state="ready", updated=stamp(NOW)),
    task(6, tags=["other", "for-keeper"], state="blocked"),
    task(7, fields={"who": "liaison"}, state="doing", updated=None),
)


class Reporter(Answers):
    def __init__(self) -> None:
        super().__init__(envelope(*RECORDS))
        self.returncode = 0
        self.raising: Exception | None = None
        self.environments: list[Mapping[str, str] | None] = []

    def __call__(
        self,
        argv: Sequence[str],
        timeout: float = 10,
        env: Mapping[str, str] | None = None,
    ) -> "subprocess.CompletedProcess[str]":
        assert argv[0] == "hooklinesinker", f"unexpected command: {argv}"
        self.calls.append(list(argv))
        self.environments.append(env)
        if self.raising is not None:
            raise self.raising
        return subprocess.CompletedProcess(list(argv), self.returncode, self.states, "")


class Fleet:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.patch = root, monkeypatch
        for folder, harness in (("leads/lead", "claude"), ("stewards/birch", "codex")):
            self.agent(folder, harness)
        self.agent("cedar", "pi")
        self.config = root / "config.toml"
        self.config.write_text(
            'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "bin"\n'
            'bellhop_config = "bellhop.toml"\ndefault_cwd = "."\n[homes]\n'
        )
        (root / "poll.toml").write_text(POLL)
        self.state = root / "state/slimemold/clock"
        self.state.mkdir(parents=True)
        self.bindings = store(root / "state/bellhop/bellhop.sqlite", *BOUND)
        self.listed = root / "listed.json"
        self.table = dict(RUNNING) | {300: RUNNING[200]}
        self.reporter = Reporter()
        monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
        monkeypatch.setenv("XDG_DATA_HOME", str(root / "data"))
        monkeypatch.setattr(terminal, "command", self.reporter)
        monkeypatch.setattr(terminal, "processes", lambda: self.table)
        monkeypatch.setattr(work, "processes", lambda: self.table)
        monkeypatch.setattr(socket, "gethostname", lambda: "fixture-host")

    def agent(self, folder: str, harness: str) -> None:
        directory = self.root / "agents" / folder
        directory.mkdir(parents=True)
        model = "provider/model" if harness == "pi" else "model"
        (directory / "agent.toml").write_text(
            f'harness = "{harness}"\nmodel = "{model}"\neffort = "high"\n'
        )

    def tasks(self, *rows: object, command: Sequence[str] | None = None, **changes: object) -> None:
        self.listed.write_text(json.dumps({"schema_version": 1, "tasks": list(rows)}))
        printing = "import sys; sys.stdout.write(open(sys.argv[1]).read())"
        chosen = {**WORK, **changes}
        chosen["list_command"] = list(command or (sys.executable, "-c", printing, str(self.listed)))
        lines = [
            f"{k} = {json.dumps(v)}"
            for k, v in chosen.items()
            if v is not None and not isinstance(v, dict)
        ]
        for k, v in chosen.items():
            if isinstance(v, dict):
                lines.append(f"[{k}]")
                lines.extend(f"{json.dumps(name)} = {json.dumps(val)}" for name, val in v.items())
        (self.root / "work.toml").write_text("\n".join(lines) + "\n")

    def pulls(
        self,
        *rows: pull_list.Item,
        other: int | None = NOW - 100,
        complete: bool = True,
        others: tuple[pull_list.Item, ...] = (),
    ) -> None:
        stored = {
            "o/project": pull_list.Entry(NOW - 300, True, rows),
            "o/other": pull_list.Entry(other, complete, others),
        }
        pull_list.save(self.state / pull_list.NAME, stored, "dev", None)

    def run(self, capsys: pytest.CaptureFixture[str], *more: str) -> dict[str, Any]:
        self.patch.setattr(time, "time", lambda: float(NOW))
        assert main(["work", "--json", "--config", str(self.config), *more]) == 0
        printed = capsys.readouterr()
        assert printed.err == ""
        document: dict[str, Any] = json.loads(printed.out)
        return document


def pull(number: int, title: str, **changes: object) -> pull_list.Item:
    listed = Listed(title, None, stamp(NOW - 3000), stamp(NOW - 2000))
    base = pull_list.item("o/project", number, listed, state="open", agent="lead", label=None)
    return replace(base, **changes)  # type: ignore[arg-type]


PULLS = (
    pull(14, "Waits for the keeper", waiting_for=pull_list.Waiting("maintainer", "keeper")),
    pull(13, "Draft", state="draft", agent="birch"),
    pull(12, "Nobody's", agent=None),
    pull(11, "Closed", state="closed", closed_at=NOW - 10),
    pull(10, "Merged", state="merged", merged_at=NOW - 10),
)


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    return Fleet(tmp_path, monkeypatch)


def spore(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, task_name: str, pid: int, harness: str = "claude"
) -> Worker:
    worker = Worker(fleet.state, harness, monkeypatch, task=task_name, first_process=(pid, BEGAN))
    fleet.table |= worker.table
    return worker


def full(fleet: Fleet) -> None:
    fleet.tasks(*TASKS)
    fleet.pulls(*PULLS)


def owners(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {owner["name"]: owner for owner in document["owners"]}


def shown(number: int, **fields: object) -> dict[str, object]:
    base: dict[str, object] = {
        "key": f"P-{number}",
        "title": f"Task {number}",
        "state": None,
        "phase": "unknown",
        "hold_reason": None,
        "link": None,
        "updated_at": None,
        "for_maintainer": False,
        "stale": None,
        "step": None,
        "waits_for": None,
        "project": None,
        "pull_state": None,
    }
    return {**base, **fields}


def test_the_whole_document_with_all_four_sources(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    ready_worker(spore(fleet, monkeypatch, "add-list", 500), monkeypatch)
    assert main(["pulls", "--json", "--config", str(fleet.root / "poll.toml")]) == 0
    listing = json.loads(capsys.readouterr().out)["repos"][0]["pulls"]
    rows = {row["number"]: {"repo": "o/project", **row} for row in listing}

    document = fleet.run(capsys)

    nothing: dict[str, object] = {"tasks": [], "pulls": [], "workers": []}
    empty = {
        "in_progress": 0,
        "blocked": 0,
        "for_maintainer": 0,
        "pulls": 0,
        "workers": 0,
        "stale": 0,
    }
    idle = {"state": "not running", "since": None, "title": None}
    read = {"status": "ok", "read_at": NOW}
    assert document == {
        "schema_version": 1,
        "generated_at": NOW,
        "stale_after_days": 5,
        "warnings": [],
        "sources": {
            "tasks": read,
            "pulls": {"status": "ok", "read_at": NOW - 300},
            "workers": read,
            "sessions": read,
        },
        "owners": [
            {
                "name": "birch",
                "group": "stewards",
                "kind": "managed",
                "session": {"state": "compacting", "since": REPORTED, "title": "Sort the list"},
                "counts": {**empty, "for_maintainer": 1, "pulls": 1},
                "tasks": [shown(4, for_maintainer=True)],
                "pulls": [rows[13]],
                "workers": [],
            },
            {
                "name": "cedar",
                "group": None,
                "kind": "managed",
                "session": idle,
                "counts": empty,
                **nothing,
            },
            {
                "name": "lead",
                "group": "leads",
                "kind": "managed",
                "session": {"state": "idle", "since": REPORTED, "title": "Fix the title"},
                "counts": {
                    "in_progress": 1,
                    "blocked": 2,
                    "for_maintainer": 1,
                    "pulls": 1,
                    "workers": 1,
                    "stale": 1,
                },
                "tasks": [
                    shown(
                        1,
                        state="doing",
                        phase="in_progress",
                        updated_at=NOW - 5 * DAY,
                        stale=True,
                    ),
                    shown(
                        2,
                        state="waiting",
                        phase="blocked",
                        hold_reason="waits for P-9",
                        updated_at=0,
                        stale=False,
                    ),
                    shown(
                        3,
                        state="blocked",
                        phase="blocked",
                        updated_at=NOW - 5 * DAY + 1,
                        stale=False,
                    ),
                ],
                "pulls": [rows[14]],
                "workers": [
                    {
                        "project": "project",
                        "task": "add-list",
                        "profile": "profile",
                        "state": "running",
                        "since": SPAWNED,
                    }
                ],
            },
            {
                "name": "liaison",
                "group": None,
                "kind": "extra",
                "session": {"state": "permission", "since": REPORTED, "title": None},
                "counts": {**empty, "in_progress": 1},
                "tasks": [shown(7, state="doing", phase="in_progress")],
                "pulls": [],
                "workers": [],
            },
            {
                "name": "absent",
                "group": None,
                "kind": "extra",
                "session": idle,
                "counts": empty,
                **nothing,
            },
        ],
        "unowned": {
            "count": 2,
            "counts": {
                "in_progress": 0,
                "blocked": 1,
                "for_maintainer": 1,
                "pulls": None,
                "workers": None,
                "stale": 0,
            },
            "tasks": [
                shown(6, state="blocked", phase="blocked", for_maintainer=True),
                shown(5, state="ready", phase="other", updated_at=NOW, stale=False),
            ],
        },
        "projects": [],
        "waiting_for_maintainer": {
            "complete": False,
            "problems": ["Nothing has been collected yet."],
            "items": [],
            "snoozed": [],
            "counts": {
                "pull": 0,
                "decision": 0,
                "action": 0,
                "confirm": 0,
                "on_hold": 0,
            },
            "waiting_count": 0,
        },
        "providers": {"status": "ok", "out": [], "moved": {}, "waiting": []},
        "subscriptions": None,
    }
    assert rows[14]["waiting_for"] == {"kind": "maintainer", "who": "keeper"}
    assert list(document["owners"][2]["pulls"][0]) == ["repo", *listing[0]]


def files(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(path.relative_to(root)): (path.stat().st_mtime_ns, path.stat().st_size)
        for path in root.rglob("*")
        if path.is_file()
    }


def test_work_shows_the_same_saved_subscriptions_as_pace(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet.root / pace_config.CONFIG
    config.write_text(
        '[subscriptions.blue]\nprovider = "example"\naccount = "team"\nweekly = "week"\n'
    )
    pace.set_pin(fleet.state, "blue", pace.Pin("slow", NOW + 60))
    result = fleet.run(capsys)
    assert main(["pace", "--config", str(config), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["subscriptions"]
    assert result["subscriptions"] == listed
    assert listed[0]["pinned_until"] == NOW + 60
    assert listed[0]["known"] is False


def test_the_command_writes_nothing(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    ready_worker(spore(fleet, monkeypatch, "add-list", 500), monkeypatch)
    before = files(fleet.root)

    fleet.run(capsys)

    assert files(fleet.root) == before


def test_without_a_task_config_the_other_sources_still_answer(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls(*PULLS)

    document = fleet.run(capsys)

    assert document["sources"]["tasks"] == {"status": "unconfigured", "read_at": None}
    assert document["sources"]["pulls"]["status"] == "ok"
    assert document["warnings"] == ["No task source is configured."]
    assert document["stale_after_days"] is None
    assert [o["name"] for o in document["owners"]] == ["birch", "cedar", "lead"]
    assert owners(document)["lead"]["counts"] == {
        "in_progress": None,
        "blocked": None,
        "for_maintainer": 1,
        "pulls": 1,
        "workers": 0,
        "stale": None,
    }
    assert owners(document)["lead"]["tasks"] == []
    assert document["unowned"] == {
        "count": None,
        "counts": {
            "in_progress": None,
            "blocked": None,
            "for_maintainer": None,
            "pulls": None,
            "workers": None,
            "stale": None,
        },
        "tasks": [],
    }


def unreadable_tasks(
    document: dict[str, Any], warning: str = "The task list could not be read."
) -> None:
    assert document["sources"]["tasks"] == {"status": "unreadable", "read_at": None}
    assert document["warnings"] == [warning]
    lead = owners(document)["lead"]
    assert lead["tasks"] == []
    assert lead["counts"] == {
        "in_progress": None,
        "blocked": None,
        "for_maintainer": None,
        "pulls": 1,
        "workers": 0,
        "stale": None,
    }
    assert document["unowned"]["count"] is None
    assert document["unowned"]["counts"]["for_maintainer"] is None
    assert document["unowned"]["tasks"] == []


def python(code: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code)


def printing(document: object) -> tuple[str, ...]:
    return python(f"print({json.dumps(document)!r})")


@pytest.mark.parametrize(
    "command",
    [
        python('print(\'{"schema_version": 1, "tasks": []}\'); raise SystemExit(3)'),
        python("import time; time.sleep(30)"),
        python("print('{\"schema_version\": 1, \"tasks\": [' + ' ' * 1100000 + ']}')"),
        python("print('secret failure text')"),
        printing({"schema_version": 2, "tasks": []}),
        printing({"schema_version": 1, "tasks": {}}),
        printing({"schema_version": 1, "tasks": ["row"]}),
        printing({"schema_version": 1, "tasks": [task(1, uid="")]}),
        printing({"schema_version": 1, "tasks": [task(1, uid=7)]}),
        printing({"schema_version": 1, "tasks": [task(1, key=7)]}),
        printing({"schema_version": 1, "tasks": [task(1, title=None)]}),
        printing({"schema_version": 1, "tasks": [task(1, fields=[])]}),
        printing({"schema_version": 1, "tasks": [task(1, tags="for-keeper")]}),
        printing({"schema_version": 1, "tasks": [task(1, state=7)]}),
        printing({"schema_version": 1, "tasks": [task(1), task(1, title="Another")]}),
        ("/nonexistent/tracker",),
    ],
)
def test_a_task_command_that_fails_is_unreadable(
    fleet: Fleet,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
) -> None:
    monkeypatch.setattr(task_list, "SECONDS", 1)
    fleet.pulls(*PULLS)
    fleet.tasks(command=command)

    document = fleet.run(capsys)

    unreadable_tasks(document)
    assert document["stale_after_days"] == 5
    assert [o["name"] for o in document["owners"] if o["kind"] == "extra"] == ["liaison", "absent"]


BAD_CONFIG = "The task source's config could not be read."
PARTIAL = "Some repositories of the pull request list have not been read in full."
PRINTS_NONE = json.dumps([sys.executable, "-c", 'print(\'{"schema_version": 1, "tasks": []}\')'])
GOOD = f"list_command = {PRINTS_NONE}\n"


@pytest.mark.parametrize(
    "content",
    [
        "list_command = [",
        GOOD + 'state_field = "status"\n',
        'owner_field = "who"\n',
        'list_command = "x"\n',
        GOOD + "stale_after_days = 0\n",
        GOOD + "stale_after_days = true\n",
        GOOD + 'in_progress_states = "doing"\n',
        GOOD + 'blocked_states = [""]\n',
        GOOD + 'in_progress_states = ["a"]\nblocked_states = ["a"]\n',
        GOOD + 'extra_owners = ["Not A Name"]\n',
        GOOD + 'owner_field = ""\n',
    ],
)
def test_a_task_config_that_cannot_be_read_is_unreadable(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    fleet.pulls(*PULLS)
    (fleet.root / "work.toml").write_text(GOOD)
    assert fleet.run(capsys)["sources"]["tasks"]["status"] == "ok"
    (fleet.root / "work.toml").write_text(content)

    document = fleet.run(capsys)

    unreadable_tasks(document, BAD_CONFIG)
    assert document["stale_after_days"] is None
    assert [o["name"] for o in document["owners"]] == ["birch", "cedar", "lead"]


def test_a_linked_task_config_is_read(fleet: Fleet, capsys: pytest.CaptureFixture[str]) -> None:
    fleet.pulls(*PULLS)
    fleet.tasks(*TASKS)
    (fleet.root / "work.toml").rename(fleet.root / "elsewhere.toml")
    (fleet.root / "work.toml").symlink_to(fleet.root / "elsewhere.toml")

    document = fleet.run(capsys)

    assert document["sources"]["tasks"] == {"status": "ok", "read_at": NOW}
    assert document["warnings"] == []
    assert [o["name"] for o in document["owners"]] == [
        "birch",
        "cedar",
        "lead",
        "liaison",
        "absent",
    ]
    assert document["unowned"]["count"] == 2


def test_a_dangling_task_config_link_is_unreadable(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls(*PULLS)
    (fleet.root / "work.toml").symlink_to(fleet.root / "missing.toml")

    document = fleet.run(capsys)

    unreadable_tasks(document, BAD_CONFIG)
    assert document["stale_after_days"] is None
    assert [o["name"] for o in document["owners"]] == ["birch", "cedar", "lead"]


def test_more_than_five_thousand_tasks_are_unreadable(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls(*PULLS)
    rows = [{"uid": str(n), "key": "", "title": ""} for n in range(work.MAX_ROWS + 1)]
    fleet.tasks(*rows)

    unreadable_tasks(fleet.run(capsys))

    fleet.tasks(*rows[:-1])
    assert fleet.run(capsys)["unowned"]["count"] == 5000


def test_the_task_command_gets_only_path_home_and_lang(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("FIXTURE_TOKEN", "not-for-the-tracker")
    code = (
        "import json, os, sys; names = sorted(set(os.environ) - {'__CF_USER_TEXT_ENCODING',"
        " 'LC_CTYPE'}); print(json.dumps({'schema_version': 1, 'tasks': [{'uid': '1',"
        " 'key': ','.join(names), 'title': sys.stdin.read()}]}))"
    )
    fleet.pulls()
    fleet.tasks(command=python(code))

    [found] = fleet.run(capsys)["unowned"]["tasks"]

    assert (found["key"], found["title"]) == ("HOME,LANG,PATH", "")


def test_a_tracker_that_prints_only_uid_key_and_title(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls()
    bare = {"uid": "1", "key": "#4", "title": "Bare"}
    nulls = {"uid": "2", "key": "#5", "title": "Nulls", "fields": None, "tags": None, "state": None}
    fleet.tasks(bare, nulls)

    document = fleet.run(capsys)

    assert document["sources"]["tasks"]["status"] == "ok"
    assert document["warnings"] == []
    assert document["unowned"]["tasks"] == [
        shown(0, key="#4", title="Bare"),
        shown(0, key="#5", title="Nulls"),
    ]
    assert document["unowned"]["count"] == 2


def test_unnamed_fields_leave_owner_hold_reason_and_link_unread(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls()
    row = task(
        1,
        fields={"who": "lead", "why": "a reason", "where": "a.md"},
        tags=["for-keeper"],
        state="doing",
    )
    fleet.tasks(
        row,
        owner_field=None,
        hold_field=None,
        link_field=None,
        maintainer_tag=None,
        in_progress_states=None,
        blocked_states=None,
    )

    [found] = fleet.run(capsys)["unowned"]["tasks"]

    assert found == shown(1, state="doing", phase="other")


def test_an_update_time_is_read_counted_or_left_unknown(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    good = (
        "2026-01-02T03:04:05Z",
        "2026-01-02t03:04:05.123456789z",
        "2026-01-02 05:04:05+02:00",
    )
    bad = (
        "yesterday",
        "2026-01-02T03:04:05",
        "2026-13-02T03:04:05Z",
        "20260102T030405Z",
        1767323045,
        "",
    )
    values = (*good, None, *bad)
    rows = [task(n, updated=value) for n, value in enumerate(values)]
    fleet.pulls()
    fleet.tasks(*rows, task(len(values)))

    document = fleet.run(capsys)

    expected = int(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp())
    stamps = [t["updated_at"] for t in document["unowned"]["tasks"]]
    assert stamps == [expected] * 3 + [None] * (len(bad) + 2)
    assert document["warnings"] == ["6 tasks have an unreadable update time."]

    fleet.tasks(task(1, updated="soon"))
    assert fleet.run(capsys)["warnings"] == ["1 task has an unreadable update time."]


@pytest.mark.parametrize(
    ("age", "expected"), [(5 * DAY - 1, False), (5 * DAY, True), (5 * DAY + 1, True), (-60, False)]
)
def test_a_task_is_stale_from_the_boundary_day_on(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], age: int, expected: bool
) -> None:
    fleet.pulls()
    fleet.tasks(task(1, updated=stamp(NOW - age)))

    [found] = fleet.run(capsys)["unowned"]["tasks"]

    assert found["stale"] is expected


@pytest.mark.parametrize("updated", [stamp(0), None])
def test_a_blocked_task_with_a_hold_reason_is_never_stale(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], updated: str | None
) -> None:
    fleet.pulls()
    fleet.tasks(task(1, state="waiting", fields={"why": "a reason"}, updated=updated))

    document = fleet.run(capsys)

    assert document["unowned"]["tasks"][0]["stale"] is False
    assert document["unowned"]["counts"]["stale"] == 0


def test_only_a_blocked_task_with_a_hold_reason_is_spared(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    old = stamp(0)
    fleet.pulls()
    fleet.tasks(
        task(1, state="waiting", updated=old),
        task(2, state="doing", fields={"why": "a leftover reason"}, updated=old),
    )

    found = fleet.run(capsys)["unowned"]["tasks"]

    assert [(t["phase"], t["stale"]) for t in found] == [("blocked", True), ("in_progress", True)]


def test_the_same_row_twice_is_one_task(fleet: Fleet, capsys: pytest.CaptureFixture[str]) -> None:
    fleet.pulls()
    fleet.tasks(task(1), task(1))

    document = fleet.run(capsys)

    assert document["sources"]["tasks"]["status"] == "ok"
    assert document["unowned"]["count"] == 1


def test_tagged_tasks_and_waiting_pulls_of_every_repository_add_up(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.tasks(task(1, fields={"who": "birch"}, tags=["for-keeper"]))
    listed = Listed("Elsewhere", None, stamp(NOW - 3000), stamp(NOW - 2000))
    elsewhere = pull_list.item("o/other", 5, listed, state="open", agent="birch", label=None)
    waiting = replace(elsewhere, waiting_for=pull_list.Waiting("maintainer", "keeper"))
    fleet.pulls(*PULLS, others=(waiting,))

    birch = owners(fleet.run(capsys))["birch"]

    assert [(p["repo"], p["number"]) for p in birch["pulls"]] == [("o/project", 13), ("o/other", 5)]
    assert birch["counts"]["for_maintainer"] == 2


def test_a_member_added_to_the_pull_list_arrives_here(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original = pull_list.document

    def grown(*args: Any) -> dict[str, object]:
        document: dict[str, Any] = original(*args)
        for repo in document["repos"]:
            repo["pulls"] = [{**row, "added_later": True} for row in repo["pulls"]]
        return document

    full(fleet)
    monkeypatch.setattr(pull_list, "document", grown)

    [row] = owners(fleet.run(capsys))["lead"]["pulls"]

    assert row["added_later"] is True


def test_pull_rows_say_which_are_stale_and_which_are_parked(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    old = NOW - 3 * DAY
    fleet.pulls(pull(14, "Quiet", updated_at=old), pull(15, "Parked", updated_at=old))
    (fleet.root / "stale-pulls.toml").write_text("quiet_days = 1\n")
    held = stale_pulls.Parked("waits for a release", NOW - DAY, "lead")
    stale_pulls.save(fleet.state / stale_pulls.NAME, {"o/project": {15: held}})

    rows = owners(fleet.run(capsys))["lead"]["pulls"]

    assert [(p["number"], p["stale"], p["parked"]) for p in rows] == [
        (15, False, {"reason": "waits for a release", "at": NOW - DAY, "by": "lead"}),
        (14, True, None),
    ]


def test_a_linked_task_shows_the_state_of_the_pull_request_it_names(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls(
        pull(13, "Draft", state="draft"),
        pull(12, "Unowned", agent=None),
        pull(11, "Closed", state="closed", closed_at=NOW - 10),
        pull(10, "Merged", state="merged", merged_at=NOW - 10),
        pull(9, "Long gone", state="closed", closed_at=NOW - 20 * DAY),
    )
    fleet.tasks(
        task(1, fields={"who": "lead", "where": "https://github.com/o/project/pull/13"}),
        task(2, fields={"who": "lead", "where": "https://github.com/O/Project/pull/12/files"}),
        task(3, fields={"who": "lead", "where": "https://github.com/o/project/pull/11"}),
        task(4, fields={"who": "lead", "where": "https://github.com/o/project/pull/10#issue-1"}),
        task(5, fields={"who": "lead", "where": "https://github.com/o/project/pull/9"}),
        task(6, fields={"who": "lead", "where": "https://github.com/o/project/pull/7"}),
        task(7, fields={"who": "lead", "where": "https://github.com/none/watched/pull/13"}),
        task(8, fields={"who": "lead", "where": "https://github.com/o/other/pull/13"}),
        task(9, fields={"who": "lead", "where": "https://example.com/o/project/pull/13"}),
        task(10, fields={"where": "https://github.com/o/project/pull/13"}),
        task(11),
        task(12, fields={"where": "https://github.com/o/project/pull/0013"}),
    )

    document = fleet.run(capsys)

    assert {t["key"]: t["pull_state"] for t in owners(document)["lead"]["tasks"]} == {
        "P-1": "draft",
        "P-2": "open",
        "P-3": "closed",
        "P-4": "merged",
        "P-5": None,
        "P-6": None,
        "P-7": None,
        "P-8": None,
        "P-9": None,
    }
    assert {t["key"]: t["pull_state"] for t in document["unowned"]["tasks"]} == {
        "P-10": "draft",
        "P-11": None,
        "P-12": "draft",
    }


def test_an_agent_is_grouped_by_the_directory_it_sits_in(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.agent("stewards/night/rowan", "claude")

    assert owners(fleet.run(capsys))["rowan"]["group"] == "night"


def test_the_state_directory_can_be_named(fleet: Fleet, capsys: pytest.CaptureFixture[str]) -> None:
    fleet.state = fleet.root / "elsewhere"
    fleet.state.mkdir()
    fleet.pulls(*PULLS)
    begun(fleet.state, "early")

    lead = owners(fleet.run(capsys, "--state-dir", str(fleet.state)))["lead"]

    assert (lead["counts"]["pulls"], [w["task"] for w in lead["workers"]]) == (1, ["early"])


def test_without_a_threshold_nothing_is_called_stale_or_fresh(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls()
    old = task(1, fields={"who": "lead", "why": "r"}, state="waiting", updated=stamp(0))
    fleet.tasks(old, task(2, updated=stamp(0)), stale_after_days=None)

    document = fleet.run(capsys)

    assert document["stale_after_days"] is None
    lead = owners(document)["lead"]
    assert (lead["tasks"][0]["stale"], lead["counts"]["stale"]) == (None, None)
    assert document["unowned"]["tasks"][0]["stale"] is None
    assert document["unowned"]["counts"]["stale"] is None


def test_unowned_tasks_are_counted_truly_and_cut_at_fifty_in_order(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = [task(n) for n in range(60)]
    blocked = [task(n, state="blocked") for n in range(60, 80)]
    tagged = [task(n, tags=["for-keeper"]) for n in range(80, 100)]
    both = task(100, tags=["for-keeper"], state="blocked")
    fleet.pulls()
    fleet.tasks(*plain, *blocked, *tagged, both, task(101, fields={"who": 7}))

    unowned = fleet.run(capsys)["unowned"]

    assert unowned["count"] == 102
    assert unowned["counts"]["for_maintainer"] == 21
    assert unowned["counts"]["blocked"] == 21
    keys = [t["key"] for t in unowned["tasks"]]
    assert keys == [f"P-{n}" for n in (*range(80, 101), *range(60, 80), *range(9))]


def test_an_extra_owner_named_like_an_agent_is_skipped_and_named(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls()
    fleet.tasks(extra_owners=["lead", "liaison", "cedar", "liaison"])

    document = fleet.run(capsys)

    assert [(o["name"], o["kind"]) for o in document["owners"]] == [
        ("birch", "managed"),
        ("cedar", "managed"),
        ("lead", "managed"),
        ("liaison", "extra"),
    ]
    assert document["warnings"] == [
        "Extra owners skipped because a configured agent has the name: lead, cedar."
    ]


def damaged(path: Path) -> None:
    path.write_text("secret damage")


def nested(path: Path) -> None:
    path.write_text("a = " + "[" * 100_000)


@pytest.mark.parametrize(
    "broken",
    [
        lambda root: (root / "state/slimemold/clock/pulls.json").unlink(),
        lambda root: damaged(root / "state/slimemold/clock/pulls.json"),
        lambda root: (root / "poll.toml").unlink(),
        lambda root: damaged(root / "poll.toml"),
        lambda root: nested(root / "poll.toml"),
    ],
    ids=["no list", "damaged list", "poll off", "damaged poll config", "nested poll config"],
)
def test_a_pull_request_list_that_cannot_be_read(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], broken: Any
) -> None:
    full(fleet)
    broken(fleet.root)

    document = fleet.run(capsys)

    assert document["sources"]["pulls"] == {"status": "unreadable", "read_at": None}
    assert document["warnings"] == ["The pull request list could not be read."]
    lead = owners(document)["lead"]
    assert lead["pulls"] == []
    assert lead["counts"]["pulls"] is None
    assert lead["counts"]["for_maintainer"] is None
    assert lead["counts"]["in_progress"] == 1
    assert document["unowned"]["counts"]["for_maintainer"] == 1


def test_a_linked_task_state_is_unknown_when_the_list_cannot_be_read(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.tasks(task(1, fields={"who": "lead", "where": "https://github.com/o/project/pull/13"}))
    fleet.pulls(pull(13, "Draft", state="draft"))
    damaged(fleet.state / pull_list.NAME)

    document = fleet.run(capsys)

    assert document["sources"]["pulls"]["status"] == "unreadable"
    assert owners(document)["lead"]["tasks"][0]["pull_state"] is None


def test_an_unconfigured_tracker_and_an_unread_list_leave_nothing_to_count(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    document = fleet.run(capsys)

    assert owners(document)["lead"]["counts"]["for_maintainer"] is None
    assert document["warnings"] == [
        "No task source is configured.",
        "The pull request list could not be read.",
    ]


@pytest.mark.parametrize(
    ("other", "complete", "expected", "warnings"),
    [
        (NOW - 900, True, NOW - 900, []),
        (NOW - 900, False, NOW - 900, [PARTIAL]),
        (None, False, NOW - 300, [PARTIAL]),
    ],
    ids=["all read", "one cut short", "one never read"],
)
def test_the_pull_list_says_how_old_it_is_and_whether_it_is_whole(  # noqa: PLR0913, PLR0917
    fleet: Fleet,
    capsys: pytest.CaptureFixture[str],
    other: int | None,
    complete: bool,
    expected: int,
    warnings: list[str],
) -> None:
    fleet.tasks()
    fleet.pulls(*PULLS, other=other, complete=complete)

    document = fleet.run(capsys)

    assert document["sources"]["pulls"] == {"status": "ok", "read_at": expected}
    assert document["warnings"] == warnings
    assert owners(document)["lead"]["counts"]["pulls"] == 1


def test_a_pull_request_list_with_no_repository_ever_read_is_unreadable(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.tasks()
    never = pull_list.Entry(None, False, ())
    stored = {"o/project": never, "o/other": never}
    pull_list.save(fleet.state / pull_list.NAME, stored, "dev", None)

    document = fleet.run(capsys)

    assert document["sources"]["pulls"] == {"status": "unreadable", "read_at": None}
    assert document["warnings"] == ["The pull request list could not be read."]
    assert owners(document)["lead"]["counts"]["pulls"] is None


def unreadable_workers(document: dict[str, Any]) -> None:
    assert document["sources"]["workers"] == {"status": "unreadable", "read_at": None}
    assert "The dispatched spores could not be read." in document["warnings"]
    lead = owners(document)["lead"]
    assert (lead["workers"], lead["counts"]["workers"]) == ([], None)


def test_a_damaged_dispatch_store_is_unreadable(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    damaged(fleet.state / DISPATCH)

    unreadable_workers(fleet.run(capsys))


def test_workers_are_unreadable_without_a_process_table(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing() -> None:
        raise OSError("secret process failure")

    full(fleet)
    monkeypatch.setattr(work, "processes", failing)

    document = fleet.run(capsys)

    unreadable_workers(document)
    assert document["warnings"] == ["The dispatched spores could not be read."]


def test_a_request_that_was_never_started_is_no_worker(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    record_request(fleet.state, Request("project", "waiting", "lead", "profile", "Fixture"))

    assert fleet.run(capsys)["sources"]["workers"]["status"] == "ok"

    begin_attempt(
        fleet.state,
        record_request(fleet.state, Request("project", "begun", "lead", "profile", "Fixture")),
    )
    assert owners(fleet.run(capsys))["lead"]["workers"] == []


def states(document: dict[str, Any]) -> list[tuple[str, str]]:
    return [(w["task"], w["state"]) for w in owners(document)["lead"]["workers"]]


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_a_worker_is_starting_running_closing_and_then_gone(
    fleet: Fleet,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
) -> None:
    full(fleet)
    spore(fleet, monkeypatch, "fresh", 500, harness)
    ready_worker(spore(fleet, monkeypatch, "busy", 600, harness), monkeypatch)
    finishing = spore(fleet, monkeypatch, "done", 700, harness)
    receipt = finish_worker(finishing, monkeypatch)

    assert states(fleet.run(capsys)) == [
        ("busy", "running"),
        ("done", "closing"),
        ("fresh", "starting"),
    ]

    for pid in (700, 701, 710, 711):
        fleet.table.pop(pid, None)
    finishing.table = dict(fleet.table)
    assert verify_exit(fleet.state, receipt).exited
    assert states(fleet.run(capsys)) == [("busy", "running"), ("fresh", "starting")]


def test_a_worker_whose_processes_are_gone_is_not_listed(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    ready_worker(spore(fleet, monkeypatch, "server", 500, "codex"), monkeypatch)

    fleet.table.pop(501)
    fleet.table.pop(500)
    assert states(fleet.run(capsys)) == [("server", "running")]

    fleet.table.pop(510)
    fleet.table.pop(511)
    assert states(fleet.run(capsys)) == []


def inventory_row(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ready_worker(spore(fleet, monkeypatch, "one", 500), monkeypatch)
    snapshot = read_snapshot(fleet.state)
    assert snapshot is not None
    [row] = snapshot["attempts"]
    return row


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "running"),
        ({"dropped": True}, "running"),
        ({"state": "verified_exit"}, None),
        ({"retirement": "requested"}, "closing"),
        ({"retirement": "accepted"}, "closing"),
        ({"retirement": "exited"}, None),
        ({"failed_start_retirement": "requested"}, "closing"),
        ({"failed_start_retirement": "exited"}, None),
        ({"state": "unknown", "readiness": "failed", "native_session_id": None}, "closing"),
        ({"state": "unknown", "readiness": "pending", "native_session_id": None}, "starting"),
    ],
)
def test_what_the_record_says_about_a_live_worker(
    fleet: Fleet,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, object],
    expected: str | None,
) -> None:
    row = {**inventory_row(fleet, monkeypatch), **changes}

    found = work.worker(row, "profile", fleet.table, NOW)

    assert (found.state if found else None) == expected


def begun(  # noqa: PLR0913
    directory: Path,
    name: str,
    *,
    profile: str = "profile",
    harness: str = "claude",
    roots: Sequence[tuple[str, int, int]] = (),
    readiness: str = "pending",
    deadline: int = NOW + 60,
) -> None:
    receipt = record_request(directory, Request("project", name, "lead", profile, "Fix"))
    attempt = begin_attempt(directory, receipt).id
    failure = "no answer" if readiness == "failed" else None
    with transaction(directory, initialize=False) as db:
        for table in (STARTS, ROOTS):
            db.execute(table.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))
        db.execute(SCHEMA)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,'worker',?,?)",
            (attempt, harness, attempt[:8] if harness == "codex" else attempt),
        )
        db.executemany(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)", [(attempt, *root) for root in roots]
        )
        db.execute(
            "INSERT INTO attempt_readiness VALUES (?,?,?,NULL,0,0,?)",
            (attempt, deadline, attempt, failure),
        )


@pytest.mark.parametrize(
    ("root", "alive", "readiness", "deadline_offset", "listed"),
    [
        (True, True, "pending", -1, True),
        (True, False, "pending", 60, False),
        (False, True, "pending", 60, True),
        (False, True, "pending", -1, False),
        (False, True, "failed", 60, False),
    ],
)
def test_a_start_that_has_not_pinned_its_processes_yet(  # noqa: PLR0913, PLR0917
    fleet: Fleet,
    capsys: pytest.CaptureFixture[str],
    root: bool,
    alive: bool,
    readiness: str,
    deadline_offset: int,
    listed: bool,
) -> None:
    full(fleet)
    roots = [("claude", 100, SPAWNED)] if root else []
    begun(fleet.state, "early", roots=roots, readiness=readiness, deadline=NOW + deadline_offset)
    if not alive:
        fleet.table.pop(100)

    document = fleet.run(capsys)

    since = SPAWNED if root else None
    expected = {
        "project": "project",
        "task": "early",
        "profile": "profile",
        "state": "starting",
        "since": since,
    }
    assert document["sources"]["workers"]["status"] == "ok"
    assert owners(document)["lead"]["workers"] == ([expected] if listed else [])


def test_each_worker_has_its_own_profile_and_the_start_of_its_first_process(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    later = SPAWNED + 60
    fleet.table[600] = Process(1, datetime.fromtimestamp(later, UTC), "fixture")
    fleet.table[601] = Process(1, BEGAN, "fixture")
    begun(fleet.state, "one", profile="small")
    roots = [(Kind.CODEX_SERVER, 600, later), (Kind.CODEX_TERMINAL, 601, SPAWNED)]
    begun(fleet.state, "two", profile="large", harness="codex", roots=roots)

    workers = owners(fleet.run(capsys))["lead"]["workers"]

    assert [(w["task"], w["profile"], w["since"]) for w in workers] == [
        ("one", "small", None),
        ("two", "large", SPAWNED),
    ]


def unreadable_sessions(document: dict[str, Any]) -> None:
    assert document["sources"]["sessions"] == {"status": "unreadable", "read_at": None}
    assert document["warnings"] == ["Session state could not be read."]
    assert [o["session"] for o in document["owners"]] == [None] * 5


@pytest.mark.parametrize(
    ("states_printed", "returncode", "raising"),
    [
        ("", 0, FileNotFoundError("secret path")),
        ("", 0, subprocess.TimeoutExpired("hooklinesinker", 10)),
        (envelope(*RECORDS), 1, None),
        ("not json", 0, None),
        ('{"protocol": 2, "sessions": []}', 0, None),
        ('{"protocol": 1, "sessions": {}}', 0, None),
        ('{"protocol": 1, "sessions": [], "problems": "secret"}', 0, None),
        ("[" * 100_000, 0, None),
    ],
)
def test_a_session_reporter_that_does_not_answer_is_unreadable(
    fleet: Fleet,
    capsys: pytest.CaptureFixture[str],
    states_printed: str,
    returncode: int,
    raising: Exception | None,
) -> None:
    full(fleet)
    fleet.reporter.states = states_printed
    fleet.reporter.returncode = returncode
    fleet.reporter.raising = raising

    unreadable_sessions(fleet.run(capsys))


def test_a_session_view_that_cannot_be_built_is_unreadable(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing() -> str:
        raise OSError("secret host failure")

    full(fleet)
    monkeypatch.setattr(socket, "gethostname", failing)

    unreadable_sessions(fleet.run(capsys))


def test_unreadable_bindings_make_sessions_unreadable(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    damaged(fleet.bindings)

    unreadable_sessions(fleet.run(capsys))


def test_one_bad_record_does_not_hide_the_other_sessions(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    fleet.reporter.states = envelope(*RECORDS, "bad", problems=["a record is damaged"])

    document = fleet.run(capsys)

    assert document["sources"]["sessions"]["status"] == "ok"
    assert owners(document)["lead"]["session"]["state"] == "idle"


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        ("working", "working"),
        ("idle", "idle"),
        ("compacting", "compacting"),
        ("permission", "permission"),
        ("dreaming", "unknown"),
    ],
)
def test_the_session_state_is_the_word_sessions_prints(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], phase: str, expected: str
) -> None:
    full(fleet)
    fleet.reporter.states = envelope(record("claude", "s1", phase=phase, observedAt="never"))

    found = owners(fleet.run(capsys))

    assert found["lead"]["session"] == {
        "state": expected,
        "since": None,
        "title": "Fix the title",
    }
    assert found["birch"]["session"] == {"state": "unknown", "since": None, "title": None}


def test_two_sessions_under_an_extra_owners_name_are_unknown(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    second = {**RECORDS[2], "session": {"id": "s10"}, "tmux": {**RECORDS[2]["tmux"]}}  # type: ignore[dict-item]
    second["tmux"]["pane"] = "%10"  # type: ignore[index]
    second["process"] = {"pid": 200, "startedAt": STARTED}
    fleet.table[200] = RUNNING[200]
    fleet.bindings.unlink()
    store(fleet.bindings, BOUND[0])
    fleet.reporter.states = envelope(RECORDS[2], second)

    session = owners(fleet.run(capsys))["liaison"]["session"]

    assert session == {"state": "unknown", "since": None, "title": None}


def test_an_extra_owner_missing_from_an_incomplete_view_is_unknown(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    full(fleet)
    fleet.reporter.states = envelope(*RECORDS, problems=["a record is damaged"])

    found = owners(fleet.run(capsys))

    assert found["absent"]["session"] == {"state": "unknown", "since": None, "title": None}
    assert found["liaison"]["session"]["state"] == "permission"
    assert found["cedar"]["session"]["state"] == "not running"


def test_shown_text_is_cleaned_and_cut(fleet: Fleet, capsys: pytest.CaptureFixture[str]) -> None:
    long = "a" * 1100
    row = task(
        1,
        key="P\x1b-1",
        title=f"  Two\nlines\x1b[31m {long}",
        state="wait\ting",
        fields={"who": "lead", "why": f"because\r\n{long}"},
    )
    fleet.tasks(row, task(2, title="t" * 140, state="\x00", fields={"who": "lead"}))
    fleet.pulls(pull(14, "p" * 141))
    fleet.reporter.states = envelope(
        record("claude", "s1", session={"id": "s1", "title": f"\x07{long}"})
    )

    lead = owners(fleet.run(capsys))["lead"]

    first, second = lead["tasks"]
    assert first["key"] == "P -1"
    assert first["title"] == ("Two lines [31m " + long)[:139] + "…"
    assert first["state"] == "wait ing"
    assert first["hold_reason"] == ("because " + long)[:999] + "…"
    assert (second["title"], second["state"], second["phase"]) == ("t" * 140, None, "unknown")
    assert lead["pulls"][0]["title"] == "p" * 139 + "…"
    assert lead["session"]["title"] == "a" * 139 + "…"


@pytest.mark.parametrize(
    ("written", "link"),
    [
        (
            "https://example.test/o/project/pull/4?a=1#b",
            "https://example.test/o/project/pull/4?a=1#b",
        ),
        ("proposals/2026-01-02-names.md", "proposals/2026-01-02-names.md"),
        ("a" * 500, "a" * 500),
        ("a" * 501, None),
        ("two words", None),
        (" padded.md", None),
        ("a\x1b[31m.md", None),
        ("a\u202egnp.md", None),
        ("", None),
        (7, None),
        (None, None),
    ],
)
def test_a_link_is_shown_exactly_as_written_or_not_at_all(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], written: object, link: str | None
) -> None:
    fleet.pulls()
    fleet.tasks(task(1, fields={"where": written}))

    document = fleet.run(capsys)

    assert document["sources"]["tasks"]["status"] == "ok"
    assert document["unowned"]["tasks"] == [shown(1, link=link)]


def test_a_state_word_matches_the_table_as_the_tracker_wrote_it(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.pulls()
    fleet.tasks(task(1, state="Doing"), task(2, state=""), task(3, state=" doing "))

    found = fleet.run(capsys)["unowned"]["tasks"]

    assert [(t["state"], t["phase"]) for t in found] == [
        ("Doing", "other"),
        (None, "unknown"),
        ("doing", "other"),
    ]


@pytest.mark.parametrize(
    "broken",
    [
        lambda root: (root / "config.toml").unlink(),
        lambda root: damaged(root / "config.toml"),
        lambda root: damaged(root / "agents/cedar/agent.toml"),
        lambda root: nested(root / "config.toml"),
    ],
    ids=["missing", "damaged", "damaged agent", "nested"],
)
def test_an_unreadable_clock_config_exits_1_with_one_line(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], broken: Any
) -> None:
    broken(fleet.root)

    assert main(["work", "--json", "--config", str(fleet.config)]) == 1

    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith("slimemold work: ")
    assert printed.err.count("\n") == 1


def test_as_clock_takes_no_other_location(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["work", "--as-clock", "--config", "x"]) == 1
    assert "--as-clock uses installed policy" in capsys.readouterr().err


def unreadable_launch_agent(home: Path, uid: int) -> None:
    raise ValueError("secret launch agent failure")


INSTALLED = "/opt/fixture/bin:/usr/bin"
NO_CLOCK = "The clock's LaunchAgent could not be found or read."


def installed(home: Path, uid: int) -> clock_install.ClockInstallation:
    return clock_install.ClockInstallation("label", INSTALLED)


@pytest.mark.parametrize(
    ("discover", "path", "warnings"),
    [
        (lambda home, uid: None, os.defpath, [NO_CLOCK]),
        (unreadable_launch_agent, os.defpath, [NO_CLOCK]),
        (installed, INSTALLED, []),
    ],
    ids=["no launch agent", "unreadable launch agent", "installed"],
)
def test_as_clock_reads_the_service_accounts_config_and_state(  # noqa: PLR0913, PLR0917
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    discover: Any,
    path: str,
    warnings: list[str],
) -> None:
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    fleet = Fleet(home / ".config/slimemold", monkeypatch)
    clock = home / ".local/state/slimemold/clock"
    clock.parent.mkdir(parents=True)
    fleet.state = clock
    clock.mkdir()
    store(home / ".local/state/bellhop/bellhop.sqlite", *BOUND)
    fleet.pulls(*PULLS)
    seen = "import json, os; print(json.dumps({'schema_version': 1, 'tasks': [{'uid': '1', "
    seen += "'key': os.environ['PATH'], 'title': ''}]}))"
    fleet.tasks(command=python(seen))
    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(clock_install, "discover", discover)
    monkeypatch.setattr(time, "time", lambda: float(NOW))

    assert main(["work", "--as-clock"]) == 0

    document = json.loads(capsys.readouterr().out)
    assert document["warnings"] == warnings
    assert [s["status"] for s in document["sources"].values()] == [
        "ok",
        "ok",
        "ok",
        "ok",
    ]
    assert [t["key"] for t in document["unowned"]["tasks"]] == [path]
    assert owners(document)["lead"]["counts"]["pulls"] == 1
    assert fleet.reporter.environments == [{"HOME": str(home), "PATH": path, "LANG": "en_US.UTF-8"}]


def test_without_as_clock_no_launch_agent_is_looked_for(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    looked: list[Path] = []
    monkeypatch.setattr(clock_install, "discover", lambda home, uid: looked.append(home))

    assert NO_CLOCK not in fleet.run(capsys)["warnings"]
    assert looked == []


def test_a_command_given_an_environment_runs_in_it() -> None:
    printed = terminal.command(
        python("import os; print(os.environ['ONLY_HERE'])"), env={"ONLY_HERE": "yes"}
    )

    assert printed.stdout == "yes\n"


def test_work_resolves_tilde_against_account_home_when_home_matches_antigravity_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    account = tmp_path / "account"
    foreign = tmp_path / "harness-home"
    monkeypatch.setenv("HOME", str(foreign))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(foreign))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(account / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(account / ".local/state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(account / ".local/share"))
    monkeypatch.setattr(service_policy, "service_home", lambda: account)
    monkeypatch.setattr(
        terminal,
        "command",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, json.dumps({"protocol": 1, "problems": [], "sessions": []}), ""
        ),
    )
    config = account / ".config/slimemold"
    config.mkdir(parents=True)
    agent = account / "agents/lead"
    agent.mkdir(parents=True)
    (agent / "agent.toml").write_text('harness = "codex"\nmodel = "gpt"\neffort = "low"\n')
    (config / "config.toml").write_text(
        'agents_dir = "~/agents"\n'
        'prompt_dir = "~/prompts"\n'
        'wrapper_dir = "~/bin"\n'
        'bellhop_config = "~/.config/bellhop/config.toml"\n'
        'default_cwd = "~/work"\n'
        "[homes]\n"
    )
    assert main(["work", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert "lead" in owners(document)


def test_clock_paths_stays_in_temporary_home_when_xdg_is_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = tmp_path / "account"
    trial = tmp_path / "trial-home"
    other = tmp_path / "other-antigravity"
    monkeypatch.setattr(service_policy, "service_home", lambda: account)
    monkeypatch.setenv("HOME", str(trial))
    args = cli.build_parser().parse_args(["work"])

    monkeypatch.delenv("ANTIGRAVITY_HOME", raising=False)
    paths = cli_common.clock_paths(args)
    assert paths.home == trial
    assert paths.config_home == trial / ".config"
    assert paths.state_dir == trial / ".local/state/slimemold/clock"

    monkeypatch.setenv("ANTIGRAVITY_HOME", str(other))
    paths = cli_common.clock_paths(args)
    assert paths.home == trial
    assert paths.config_home == trial / ".config"
    assert paths.state_dir == trial / ".local/state/slimemold/clock"


def test_task_step_values_and_invalid_inputs(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.tasks(
        task(1, fields={"who": "lead", "step": 2}),
        task(2, fields={"who": "lead"}),
        task(3, fields={"who": "lead", "step": 0}),
        task(4, fields={"who": "lead", "step": -3}),
        task(5, fields={"who": "lead", "step": "2"}),
        task(6, fields={"who": "lead", "step": 1.5}),
        task(7, fields={"who": "lead", "step": 2.0}),
        task(8, fields={"who": "lead", "step": True}),
        task(9, fields={"who": "lead", "step": False}),
        step_field="step",
    )

    document = fleet.run(capsys)
    assert document["sources"]["tasks"]["status"] == "ok"
    steps = [item["step"] for item in owners(document)["lead"]["tasks"]]
    assert steps == [2, None, 0, -3, None, None, None, None, None]


def test_step_is_null_without_step_field_in_config(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.tasks(task(1, fields={"who": "lead", "step": 1}))

    document = fleet.run(capsys)
    assert document["sources"]["tasks"]["status"] == "ok"
    assert owners(document)["lead"]["tasks"][0]["step"] is None


def test_waits_for_missing_empty_malformed_cleaned_and_capped(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    long_title = "x" * 200
    many: list[object] = [
        {"key": "", "title": "Skipped", "state": "doing"},
        *({"key": f"W-{n}", "title": f"Wait {n}", "state": "doing"} for n in range(25)),
    ]
    fleet.tasks(
        task(1, fields={"who": "lead"}),
        task(2, fields={"who": "lead"}, waits=None),
        task(3, fields={"who": "lead"}, waits="bad"),
        task(4, fields={"who": "lead"}, waits=[]),
        task(
            5,
            fields={"who": "lead"},
            waits=[
                "not-a-dict",
                {"key": "", "title": "Blank key", "state": "doing"},
                {"key": 7, "title": "Int key", "state": "doing"},
                {"key": "P-9", "title": 42, "state": "doing"},
                {"key": "P-9", "title": "Bad state", "state": 9},
                {
                    "uid": "ignored",
                    "key": "P-9\n",
                    "title": f"Fix\t{long_title}",
                    "state": "in\nprogress",
                    "reason": "unfinished",
                },
                {"key": "P-10", "title": "No state"},
            ],
        ),
        task(6, fields={"who": "lead"}, waits=many),
    )

    document = fleet.run(capsys)
    assert document["sources"]["tasks"]["status"] == "ok"
    lead_tasks = owners(document)["lead"]["tasks"]
    assert lead_tasks[0]["waits_for"] is None
    assert lead_tasks[1]["waits_for"] is None
    assert lead_tasks[2]["waits_for"] is None
    assert lead_tasks[3]["waits_for"] == []
    assert lead_tasks[4]["waits_for"] == [
        {
            "key": "P-9",
            "title": ("Fix " + long_title)[: work.TITLE - 1] + "…",
            "state": "in progress",
        },
        {"key": "P-10", "title": "No state", "state": None},
    ]
    assert len(lead_tasks[5]["waits_for"]) == 20
    assert [w["key"] for w in lead_tasks[5]["waits_for"]] == [f"W-{n}" for n in range(20)]


def test_task_project_cleaned_missing_and_invalid(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    long_project = "p" * 200
    fleet.tasks(
        task(1, fields={"who": "lead"}, project="widgets"),
        task(2, fields={"who": "lead"}),
        task(3, fields={"who": "lead"}, project=123),
        task(4, fields={"who": "lead"}, project="   \n "),
        task(5, fields={"who": "lead"}, project=f"my\t{long_project}"),
    )

    document = fleet.run(capsys)
    assert document["sources"]["tasks"]["status"] == "ok"
    projects = [item["project"] for item in owners(document)["lead"]["tasks"]]
    assert projects == [
        "widgets",
        None,
        None,
        None,
        ("my " + long_project)[: work.TITLE - 1] + "…",
    ]


def test_top_level_projects_repos_order_and_unknown_owner(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    (fleet.root / "poll.toml").write_text(
        'dev = "dev"\n'
        'maintainer = "keeper"\n'
        'alerts_room = "alerts"\n'
        '\n[repo."acme/widgets"]\n'
        'lead = "lead"\n'
        'review = "maintainer"\n'
        '\n[repo."acme/shared"]\n'
        'owners = ["birch", "lead"]\n'
        'review = "maintainer"\n'
        '\n[repo."acme/widgets-site"]\n'
        'lead = "lead"\n'
        'review = "maintainer"\n'
    )
    fleet.tasks(
        projects={
            "widgets": "lead",
            "empty": "cedar",
            "mystery": "nobody-known",
        }
    )

    document = fleet.run(capsys)
    assert document["sources"]["tasks"]["status"] == "ok"
    assert document["projects"] == [
        {
            "name": "widgets",
            "owner": "lead",
            "repos": ["acme/widgets", "acme/shared", "acme/widgets-site"],
            "waiting_count": 0,
            "waiting_complete": False,
            "counts": {
                "in_progress": 0,
                "blocked": 0,
                "not_started": 0,
                "by_state": [],
            },
        },
        {
            "name": "empty",
            "owner": "cedar",
            "repos": [],
            "waiting_count": 0,
            "waiting_complete": False,
            "counts": {
                "in_progress": 0,
                "blocked": 0,
                "not_started": 0,
                "by_state": [],
            },
        },
        {
            "name": "mystery",
            "owner": "nobody-known",
            "repos": [],
            "waiting_count": 0,
            "waiting_complete": False,
            "counts": {
                "in_progress": 0,
                "blocked": 0,
                "not_started": 0,
                "by_state": [],
            },
        },
    ]


def test_top_level_projects_without_table_or_poll_file(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.tasks()
    assert fleet.run(capsys)["projects"] == []

    (fleet.root / "poll.toml").unlink()
    fleet.tasks(projects={"widgets": "lead"})
    assert fleet.run(capsys)["projects"] == [
        {
            "name": "widgets",
            "owner": "lead",
            "repos": [],
            "waiting_count": 0,
            "waiting_complete": False,
            "counts": {
                "in_progress": 0,
                "blocked": 0,
                "not_started": 0,
                "by_state": [],
            },
        }
    ]


@pytest.mark.parametrize("damage", ["corrupt", "dangling"])
def test_top_level_projects_repos_null_when_poll_unreadable(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    poll_path = fleet.root / "poll.toml"
    if damage == "corrupt":
        poll_path.write_text("not = [valid\n")
    else:
        poll_path.unlink()
        poll_path.symlink_to(fleet.root / "missing-poll.toml")
    fleet.tasks(projects={"widgets": "lead"})

    document = fleet.run(capsys)
    assert document["sources"]["tasks"]["status"] == "ok"
    assert document["projects"] == [
        {
            "name": "widgets",
            "owner": "lead",
            "repos": None,
            "waiting_count": 0,
            "waiting_complete": False,
            "counts": {
                "in_progress": 0,
                "blocked": 0,
                "not_started": 0,
                "by_state": [],
            },
        }
    ]


@pytest.mark.parametrize(
    "bad_projects",
    [
        'projects = ["widgets"]\n',
        '[projects]\n"" = "lead"\n',
        '[projects]\n"  widgets  " = "lead"\n',
        '[projects]\nwidgets = "Not Valid"\n',
        "[projects]\nwidgets = 123\n",
    ],
)
def test_invalid_projects_table_makes_work_config_unreadable(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], bad_projects: str
) -> None:
    fleet.tasks()
    with (fleet.root / "work.toml").open("a") as handle:
        handle.write(bad_projects)

    document = fleet.run(capsys)
    assert document["sources"]["tasks"]["status"] == "unreadable"
    assert document["projects"] == []


def _make_task(
    key: str,
    *,
    state: str | None = "ready",
    phase: str = work.OTHER,
    project: str | None = "widgets",
) -> work.Task:
    return work.Task(
        key=key,
        title=f"Title {key}",
        state=state,
        phase=phase,
        hold_reason=None,
        link=None,
        updated_at=NOW,
        for_maintainer=False,
        stale=False,
        project=project,
    )


@pytest.mark.parametrize(
    ("item", "blocked", "expected"),
    [
        ({"kind": "pull", "key": "o/repo#1", "needs": None}, frozenset(), "pull"),
        ({"kind": "pull", "key": "o/repo#2", "needs": "parked"}, frozenset(), "pull"),
        ({"kind": "task", "key": "P-1", "needs": "parked"}, frozenset(), "on_hold"),
        ({"kind": "wait", "key": "P-2", "needs": "parked"}, frozenset(), "on_hold"),
        ({"kind": "task", "key": "P-3", "needs": "confirm"}, frozenset({"P-3"}), "confirm"),
        ({"kind": "task", "key": "P-4", "needs": "decision"}, frozenset({"P-4"}), "decision"),
        ({"kind": "task", "key": "P-5", "needs": "action"}, frozenset({"P-5"}), "action"),
        ({"kind": "task", "key": "P-6", "needs": None}, frozenset({"P-6"}), "on_hold"),
        ({"kind": "task", "key": "P-7", "needs": None}, frozenset(), "action"),
        ({"kind": "wait", "key": "P-8", "needs": None}, frozenset({"P-8"}), "action"),
    ],
)
def test_classify_waiting_item_groups_and_blocked_fallback(
    item: dict[str, object], blocked: frozenset[str], expected: str
) -> None:
    assert work.classify_waiting_item(item, blocked.__contains__) == expected


def test_blocked_task_keys_requires_every_matching_task_to_be_blocked() -> None:
    listed = work.Tasks(
        owned=(
            ("lead", _make_task("P-1", state="blocked", phase=work.BLOCKED)),
            ("lead", _make_task("P-2", state="blocked", phase=work.BLOCKED)),
            ("birch", _make_task("P-2", state="doing", phase=work.IN_PROGRESS)),
        ),
        bad_updates=0,
        identified={},
    )
    assert work.blocked_task_keys(listed) == frozenset({"P-1"})
    assert work.blocked_task_keys(None) == frozenset()


def test_enrich_waiting_counts_and_unreadable_tasks_fallback() -> None:
    listed = work.Tasks(
        owned=(("lead", _make_task("P-3", state="blocked", phase=work.BLOCKED)),),
        bad_updates=0,
        identified={},
    )
    items: list[dict[str, object]] = [
        {"kind": "pull", "key": "o/repo#1", "title": "PR", "needs": None},
        {"kind": "task", "key": "P-1", "title": "Decide", "needs": "decision"},
        {"kind": "task", "key": "P-2", "title": "Check", "needs": "confirm"},
        {"kind": "task", "key": "P-3", "title": "Legacy blocked", "needs": None},
        {"kind": "task", "key": "P-4", "title": "Parked", "needs": "parked"},
        {"kind": "task", "key": "P-5", "title": "Act", "needs": "action"},
    ]
    raw: dict[str, object] = {
        "complete": True,
        "problems": [],
        "items": items,
        "snoozed": [],
    }
    enriched = work.enrich_waiting(raw, work.Source(work.OK, listed, NOW), {})
    assert enriched["complete"] is True
    assert enriched["problems"] == []
    assert isinstance(enriched["items"], list)
    assert [item["group"] for item in enriched["items"]] == [
        "pull",
        "decision",
        "confirm",
        "on_hold",
        "on_hold",
        "action",
    ]
    assert enriched["counts"] == {
        "pull": 1,
        "decision": 1,
        "action": 1,
        "confirm": 1,
        "on_hold": 2,
    }
    assert enriched["waiting_count"] == 4

    unreadable = work.enrich_waiting(raw, work.Source(work.UNREADABLE), {})
    assert unreadable["complete"] is False
    assert unreadable["problems"] == [work.TASKS_UNVERIFIED]
    assert unreadable["counts"] == {
        "pull": 1,
        "decision": 1,
        "action": 2,
        "confirm": 1,
        "on_hold": 1,
    }
    assert unreadable["waiting_count"] == 5

    already_noted = work.enrich_waiting(
        {**raw, "problems": ["The task list could not be read."]},
        work.Source(work.UNREADABLE),
        {},
    )
    assert already_noted["complete"] is False
    assert already_noted["problems"] == ["The task list could not be read."]

    no_fallback_needed = work.enrich_waiting(
        {**raw, "items": [row for row in items if row["key"] != "P-3"]},
        work.Source(work.UNREADABLE),
        {},
    )
    assert no_fallback_needed["complete"] is True
    assert no_fallback_needed["problems"] == []


def test_project_task_counts_and_by_state_sorting() -> None:
    tasks_list = (
        _make_task("P-1", state="doing", phase=work.IN_PROGRESS),
        _make_task("P-2", state="blocked", phase=work.BLOCKED),
        _make_task("P-3", state="inbox", phase=work.OTHER),
        _make_task("P-4", state="ready", phase=work.OTHER),
        _make_task("P-5", state="ready", phase=work.OTHER),
        _make_task("P-6", state="backlog", phase=work.OTHER),
        _make_task("P-7", state=None, phase="unknown"),
    )
    assert work.project_task_counts(tasks_list) == {
        "in_progress": 1,
        "blocked": 1,
        "not_started": 5,
        "by_state": [
            {"state": "ready", "count": 2},
            {"state": "backlog", "count": 1},
            {"state": "inbox", "count": 1},
            {"state": None, "count": 1},
        ],
    }


def test_summarize_projects_waiting_counts_on_hold_and_incomplete_sources() -> None:
    extra_unowned = tuple(
        (None, _make_task(f"W-{i}", state="ready", phase=work.OTHER, project="widgets"))
        for i in range(work.UNOWNED_SHOWN + 5)
    )
    listed = work.Tasks(
        owned=(
            ("lead", _make_task("W-DOING", state="doing", phase=work.IN_PROGRESS)),
            ("lead", _make_task("W-HOLD", state="blocked", phase=work.BLOCKED)),
            *extra_unowned,
        ),
        bad_updates=0,
        identified={},
    )
    waiting_doc = work.enrich_waiting(
        {
            "complete": True,
            "problems": [],
            "items": [
                {"kind": "pull", "key": "acme/Widgets#9", "title": "PR", "needs": None},
                {"kind": "pull", "key": "#12", "title": "Malformed", "needs": None},
                {"kind": "task", "key": "W-DOING", "title": "Action", "needs": "action"},
                {"kind": "task", "key": "W-HOLD", "title": "On hold", "needs": None},
                {
                    "kind": "task",
                    "key": f"W-{work.UNOWNED_SHOWN + 4}",
                    "title": "Past unowned cap",
                    "needs": "decision",
                },
            ],
            "snoozed": [],
        },
        work.Source(work.OK, listed, NOW),
        {},
    )
    projects = (
        {"name": "widgets", "owner": "lead", "repos": ["acme/widgets"]},
        {"name": "nopoll", "owner": "lead", "repos": None},
    )
    [widgets, nopoll] = work.summarize_projects(
        projects, work.Source(work.OK, listed, NOW), waiting_doc
    )
    assert widgets["waiting_count"] == 3
    assert widgets["waiting_complete"] is True
    assert widgets["counts"] == {
        "in_progress": 1,
        "blocked": 1,
        "not_started": work.UNOWNED_SHOWN + 5,
        "by_state": [{"state": "ready", "count": work.UNOWNED_SHOWN + 5}],
    }
    assert nopoll["waiting_count"] == 0
    assert nopoll["waiting_complete"] is False

    [unreadable_widgets, _] = work.summarize_projects(
        projects, work.Source(work.UNREADABLE), waiting_doc
    )
    assert unreadable_widgets["waiting_count"] == 1
    assert unreadable_widgets["waiting_complete"] is False
    assert unreadable_widgets["counts"] == {
        "in_progress": None,
        "blocked": None,
        "not_started": None,
        "by_state": None,
    }
