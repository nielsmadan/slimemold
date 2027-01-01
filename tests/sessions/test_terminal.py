import json
import os
import socket
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fixtures.pty_driver import Driver, terminal_on
from slimemold.cli import main
from slimemold.commands import sessions as _cmd_sessions
from slimemold.runtime import callboard_routes, leftover_sessions
from slimemold.runtime.layout import Agent
from slimemold.runtime.self_exit import Process
from slimemold.sessions import attach_start, earlier_sessions, session_capture, terminal
from slimemold.sessions.terminal import (
    Binding,
    Pane,
    Row,
    Seen,
    Target,
    bound_sessions,
    decoded,
    reported_sessions,
    rows,
    table,
    target,
    tmux_panes,
)

ALDER = Agent("alder", "claude", "model-a", "high", None, "prompt")
BIRCH = Agent("birch", "codex", "model-b", "high", None, "prompt")
CEDAR = Agent("cedar", "pi", "model-c", "high", None, "prompt")
ROUTING_UNREADABLE = "; the project routing in tasks.toml could not be read"
NOW = 1_800_000_000
STARTED = "2027-01-15T07:00:00Z"
BEGAN = datetime(2027, 1, 15, 7, tzinfo=UTC)
MAIN, OTHER = "/srv/tmux/main", "/srv/tmux/other"
PLACE = Target(MAIN, "alder", "%1")
ALDER_BOUND = Binding("claude", "s1", PLACE, 100, STARTED)
BOUND = {"alder": ALDER_BOUND}
OPEN = {MAIN: {"%1": (Pane(90, "$4", "alder"),)}}
RUNNING = {
    1: Process(0, BEGAN, "init"),
    90: Process(1, BEGAN, "sh"),
    100: Process(90, BEGAN, "agent"),
    190: Process(1, BEGAN, "sh"),
    200: Process(190, BEGAN, "agent"),
}
SEEN = Seen(BOUND, OPEN, RUNNING)


def record(agent: str, session_id: str, **more: object) -> dict[str, object]:
    return {
        "protocol": 1,
        "agent": agent,
        "phase": "idle",
        "observedAt": "2027-01-15T08:00:00Z",
        "session": {"id": session_id, "title": "Fix the title", "model": "model-a"},
        "activity": {"subagents": 0, "turns": 3, "contextPercent": 41},
        **more,
    }


def envelope(*records: object, problems: Sequence[object] = ()) -> str:
    return json.dumps({"protocol": 1, "sessions": list(records), "problems": list(problems)})


class Answers:
    def __init__(self, states: str = "", **panes: str) -> None:
        self.states = states
        self.panes = {MAIN: [panes.get("main", "")], OTHER: [panes.get("other", "")]}
        self.failing: dict[str, tuple[int, str]] = {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        self.calls.append(list(argv))
        if argv[0] == "hooklinesinker":
            return subprocess.CompletedProcess(list(argv), 0, self.states, "")
        answers = self.panes[argv[2]]
        printed = answers.pop(0) if len(answers) > 1 else answers[0]
        code, error = self.failing.get(argv[2], (0, ""))
        return subprocess.CompletedProcess(list(argv), code, printed, error)


def test_a_bound_target_names_its_socket_session_and_pane() -> None:
    assert target(f"-S {MAIN} alder-2:%14") == Target(MAIN, "alder-2", "%14")
    for odd in (
        None,
        "%1",
        "alder:%1",
        "-S relative alder:%1",
        f"-S {MAIN} alder",
        f"-S {MAIN} 'a",
    ):
        assert target(odd) is None


def test_a_session_shows_what_is_reported_for_its_bound_conversation() -> None:
    reported, _ = decoded(envelope(record("claude", "s1", phase="working")))
    (found,) = rows([ALDER], SEEN, reported)
    assert found == Row(
        "alder",
        "claude",
        "working",
        True,
        "s1",
        PLACE,
        "2027-01-15T08:00:00Z",
        "Fix the title",
        "model-a",
        None,
        None,
        41,
    )


def test_each_agent_gets_a_row_whatever_is_known_about_it() -> None:
    reported, _ = decoded(envelope(record("codex", "s2"), record("claude", "other")))
    bound = {
        "birch": Binding("codex", "s2", None, 200, STARTED),
        "cedar": Binding("pi", None, Target(MAIN, "cedar", "%3"), 100, STARTED),
    }
    seen = Seen(bound, {MAIN: {"%3": (Pane(90, "$6", "cedar"),)}}, RUNNING)
    found = rows([CEDAR, BIRCH, ALDER], seen, reported)
    assert [(item.name, item.state, item.session_id, item.attachable) for item in found] == [
        ("alder", "not running", None, False),
        ("birch", "idle", "s2", None),
        ("cedar", "unknown", None, True),
    ]


def test_bindings_that_could_not_be_read_leave_every_row_unknown() -> None:
    found = rows([ALDER, BIRCH], Seen(None, {}, RUNNING), {})
    assert [(item.state, item.attachable) for item in found] == [("unknown", None)] * 2


def test_a_bound_session_nothing_reports_is_unknown() -> None:
    (found,) = rows([ALDER], SEEN, {})
    assert (found.state, found.session_id, found.attachable) == ("unknown", "s1", True)


def test_the_same_session_id_under_another_harness_is_another_session() -> None:
    reported, _ = decoded(envelope(record("codex", "s1", phase="working")))
    (found,) = rows([ALDER], SEEN, reported)
    assert found.state == "unknown"


def placed(phase: str, socket: str, pane: str, name: str | None = None) -> dict[str, object]:
    tmux = {"socket": socket, "pane": pane, **({"sessionName": name} if name else {})}
    return record("claude", "s1", phase=phase, tmux=tmux)


@pytest.mark.parametrize(
    ("records", "state"),
    [
        ([placed("working", OTHER, "%1"), placed("blocked", MAIN, "%1")], "blocked"),
        ([placed("blocked", MAIN, "%1"), placed("working", OTHER, "%1")], "blocked"),
        ([placed("working", MAIN, "%9"), placed("blocked", MAIN, "%1", "alder")], "blocked"),
        ([placed("working", OTHER, "%1")], "unknown"),
        ([placed("working", MAIN, "%1", "someone-else")], "unknown"),
        ([placed("working", MAIN, "%9"), placed("idle", MAIN, "%8")], "unknown"),
        ([placed("working", MAIN, "%1"), placed("idle", MAIN, "%1")], "unknown"),
        ([record("claude", "s1", phase="working"), placed("blocked", MAIN, "%1")], "blocked"),
        ([record("claude", "s1", phase="working"), record("claude", "s1")], "unknown"),
    ],
)
def test_a_report_counts_only_from_the_bound_pane_on_the_bound_server(
    records: list[dict[str, object]], state: str
) -> None:
    reported, _ = decoded(envelope(*records))
    assert rows([ALDER], SEEN, reported)[0].state == state


@pytest.mark.parametrize(
    ("panes", "running", "reach"),
    [
        (OPEN, RUNNING, True),
        (
            {MAIN: {"%1": (Pane(90, "$4", "other"),), "%2": (Pane(90, "$5", "alder"),)}},
            RUNNING,
            False,
        ),
        ({MAIN: {}}, RUNNING, False),
        ({MAIN: None}, RUNNING, None),
        ({OTHER: {"%1": (Pane(90, "$4", "alder"),)}}, RUNNING, None),
        ({MAIN: {"%1": (Pane(190, "$0", "alder"),)}}, RUNNING, None),
        (OPEN, {1: RUNNING[1], 90: RUNNING[90]}, None),
        (OPEN, {**RUNNING, 100: Process(90, datetime(2027, 1, 15, 9, tzinfo=UTC), "agent")}, None),
        (OPEN, {1: RUNNING[1], 100: RUNNING[100]}, None),
    ],
)
def test_a_session_can_be_attached_to_when_its_bound_process_runs_in_its_bound_pane(
    panes: terminal.Panes, running: terminal.Table, reach: bool | None
) -> None:
    assert rows([ALDER], Seen(BOUND, panes, running), {})[0].attachable is reach


def test_a_window_linked_into_another_session_is_found_under_the_bound_name() -> None:
    printed = "%1 90 $4 alder\n%1 90 $6 watch\n%2 190 $6 watch\n"
    panes, problems = tmux_panes(BOUND, Answers(main=printed))
    assert problems == []
    assert panes[MAIN] == {
        "%1": (Pane(90, "$4", "alder"), Pane(90, "$6", "watch")),
        "%2": (Pane(190, "$6", "watch"),),
    }
    (found,) = rows([ALDER], Seen(BOUND, panes, RUNNING), {})
    assert found.attachable is True
    assert terminal.tmux_session(ALDER_BOUND, panes, RUNNING) == ("$4", True)
    elsewhere = {MAIN: {"%1": (Pane(90, "$6", "watch"), Pane(90, "$7", "other"))}}
    assert terminal.tmux_session(ALDER_BOUND, elsewhere, RUNNING) == (None, False)
    twice = {MAIN: {"%1": (Pane(90, "$4", "alder"), Pane(90, "$8", "alder"))}}
    assert terminal.tmux_session(ALDER_BOUND, twice, RUNNING) == (None, None)


def test_a_window_linked_twice_into_one_session_leaves_every_route_usable() -> None:
    bound = {**BOUND, "birch": Binding("codex", "s2", Target(MAIN, "birch", "%2"), 200, STARTED)}
    printed = "%1 90 $4 alder\n%1 90 $6 watch\n%1 90 $6 watch\n%2 190 $5 birch\n%1 90 $4 alder\n"
    panes, problems = tmux_panes(bound, Answers(main=printed))
    assert problems == []
    assert panes[MAIN] == {
        "%1": (Pane(90, "$4", "alder"), Pane(90, "$6", "watch")),
        "%2": (Pane(190, "$5", "birch"),),
    }
    found = rows([ALDER, BIRCH], Seen(bound, panes, RUNNING), {})
    assert [item.attachable for item in found] == [True, True]


def test_a_binding_without_a_whole_route_or_process_cannot_be_verified() -> None:
    for binding in (
        Binding("claude", "s1", None, 100, STARTED),
        Binding("claude", "s1", PLACE, None, STARTED),
        Binding("claude", "s1", PLACE, 100, None),
        Binding("claude", "s1", PLACE, 100, "yesterday"),
    ):
        assert rows([ALDER], Seen({"alder": binding}, OPEN, RUNNING), {})[0].attachable is None


@pytest.mark.parametrize("percent", ["41", True, 41.5, None])
def test_a_context_figure_that_is_not_a_whole_number_is_left_out(percent: object) -> None:
    activity = {"subagents": 0, "turns": 3, "contextPercent": percent}
    reported, _ = decoded(envelope(record("claude", "s1", activity=activity)))
    (found,) = rows([ALDER], SEEN, reported)
    assert (found.state, found.context_percent) == ("idle", None)


@pytest.mark.parametrize(
    ("printed", "problem"),
    [
        ("not json", "the session reporter did not print JSON"),
        (
            json.dumps({"protocol": 2, "sessions": []}),
            "the session reporter does not speak protocol 1",
        ),
        (
            json.dumps({"protocol": True, "sessions": []}),
            "the session reporter does not speak protocol 1",
        ),
        (
            json.dumps({"protocol": 1.0, "sessions": []}),
            "the session reporter does not speak protocol 1",
        ),
        (json.dumps([]), "the session reporter does not speak protocol 1"),
        (
            json.dumps({"protocol": 1, "sessions": None}),
            "the session reporter's answer has an unexpected shape",
        ),
        (
            json.dumps({"protocol": 1, "sessions": [], "problems": "none"}),
            "the session reporter's answer has an unexpected shape",
        ),
    ],
)
def test_an_answer_that_cannot_be_trusted_is_a_problem_and_reports_nothing(
    printed: str, problem: str
) -> None:
    assert decoded(printed) == ({}, [problem])


def test_records_in_another_protocol_or_shape_are_skipped_and_problems_are_kept() -> None:
    printed = envelope(
        record("claude", "s1"),
        {**record("claude", "s2"), "protocol": 2},
        {**record("claude", "s3"), "protocol": True},
        {"protocol": 1, "agent": "claude", "session": {}},
        "text",
        problems=["a hook is missing", {"code": "stale", "message": "a record is stale"}, {"n": 1}],
    )
    reported, problems = decoded(printed)
    assert list(reported) == [("claude", "s1")]
    assert problems == [
        "a hook is missing",
        "a record is stale",
        '{"n": 1}',
        "the reporter returned an invalid session",
    ]


def test_a_reporter_that_fails_or_is_missing_is_reported_not_raised() -> None:
    def failing(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        return subprocess.CompletedProcess(list(argv), 1, envelope(record("claude", "s1")), "")

    found, problems = reported_sessions(failing)
    assert list(found) == [("claude", "s1")]
    assert problems == ["the session reporter exited 1"]

    def missing(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        raise FileNotFoundError("hooklinesinker")

    assert reported_sessions(missing) == ({}, ["session states unavailable: hooklinesinker"])
    assert tmux_panes(BOUND, missing) == (
        {MAIN: None},
        [f"tmux on {MAIN} unavailable: hooklinesinker"],
    )


def test_each_bound_socket_is_asked_once_and_only_a_stopped_server_has_no_panes() -> None:
    bound = {
        "alder": ALDER_BOUND,
        "birch": Binding("codex", "s2", Target(MAIN, "birch", "%2"), 200, STARTED),
        "cedar": Binding("pi", "s3", Target(OTHER, "cedar", "%1"), 100, STARTED),
    }
    run = Answers(main="%1 90 $4 alder\n%2 190 $5 birch one\n")
    listed = {"%1": (Pane(90, "$4", "alder"),), "%2": (Pane(190, "$5", "birch one"),)}
    for stopped in (
        f"no server running on {OTHER}",
        f"error connecting to {OTHER} (No such file or directory)",
    ):
        run.failing[OTHER] = (1, stopped)
        assert tmux_panes(bound, run) == ({MAIN: listed, OTHER: {}}, [])
    assert [call[2] for call in run.calls[:2]] == [MAIN, OTHER]
    for lost in (f"error connecting to {OTHER} (Permission denied)", "lost server"):
        run.failing[OTHER] = (1, lost)
        assert tmux_panes(bound, run) == (
            {MAIN: listed, OTHER: None},
            [f"tmux on {OTHER} exited 1"],
        )


@pytest.mark.parametrize(
    "printed",
    ["%1 alder\n", "%1 0 $4 alder\n", "%1 90 $4 a\n%1 91 $5 b\n", "%1 90 $4 a\n%1 90 $4 b\n"],
)
def test_a_pane_list_in_an_unexpected_form_is_not_trusted(printed: str) -> None:
    assert tmux_panes(BOUND, Answers(main=printed)) == (
        {MAIN: None},
        [f"tmux on {MAIN} listed its panes in an unexpected form"],
    )


def test_the_table_lines_up_and_keeps_each_session_on_one_line() -> None:
    listed = [
        Row(
            "alder",
            "claude",
            "working",
            True,
            "s1",
            PLACE,
            "2027-01-15T07:58:20Z",
            "Fix\nthe\ttitle",
            context_percent=41,
        ),
        Row(
            "birch",
            "codex",
            "idle",
            None,
            "s2",
            None,
            "2027-01-15T05:00:00Z",
            problem="rate_limit_error",
        ),
        Row("cedar", "pi", "not running", False),
    ]
    assert table(listed, NOW) == [
        "SESSION  HARNESS  STATE                    SINCE  CONTEXT  TMUX  KIND     TITLE",
        "alder    claude   working                  1m     41%      yes   managed  Fix the title",
        "birch    codex    idle (rate_limit_error)  3h              ?     managed",
        "cedar    pi       not running                                    managed",
    ]


Bound = tuple[str, str, str | None, str, str | None, int | None, int | None, str | None]


def store(path: Path, *bindings: Bound) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute(
            "CREATE TABLE bindings (agent TEXT, harness TEXT, session_id TEXT, state TEXT, "
            "tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, process_started_at TEXT)"
        )
        db.executemany("INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)", bindings)
    path.chmod(0o600)
    return path


ALDER_LIVE: Bound = ("alder", "claude", "s1", "live", f"-S {MAIN} alder:%1", 100, None, STARTED)
BIRCH_LIVE: Bound = ("birch", "codex", "s2", "live", f"-S {MAIN} birch:%2", 7, 200, STARTED)
BIRCH_OLD: Bound = ("birch", "codex", "old", "failed", None, None, None, None)


def beside(path: Path) -> dict[str, int]:
    return {item.name: item.stat().st_size for item in path.parent.iterdir()}


def test_reading_a_quiet_store_leaves_no_files_beside_it(tmp_path: Path) -> None:
    path = store(tmp_path / "bellhop.sqlite", ALDER_LIVE, BIRCH_LIVE)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode = WAL")
    before = beside(path)
    assert bound_sessions(path) == {
        "alder": ALDER_BOUND,
        "birch": Binding("codex", "s2", Target(MAIN, "birch", "%2"), 200, STARTED),
    }
    assert beside(path) == before
    assert list(before) == ["bellhop.sqlite"]


def test_a_change_that_is_only_in_the_write_ahead_log_is_read(tmp_path: Path) -> None:
    path = store(tmp_path / "bellhop.sqlite")
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ALDER_LIVE)
        writer.commit()
        before = beside(path)
        assert before["bellhop.sqlite-wal"] > 0
        assert bound_sessions(path) == BOUND
        assert beside(path) == before


def test_only_live_bindings_count_and_one_without_a_session_is_kept(tmp_path: Path) -> None:
    sessionless: Bound = ("alder", "claude", None, "live", "%1", None, None, None)
    path = store(tmp_path / "bellhop.sqlite", sessionless, BIRCH_OLD)
    assert bound_sessions(path) == {"alder": Binding("claude", None, None, None, None)}


def test_a_store_replaced_while_it_was_read_is_not_believed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = store(tmp_path / "bellhop.sqlite", ALDER_LIVE)
    real = leftover_sessions.store_version

    def swapped(found: Path) -> object:
        other = store(tmp_path / "other.sqlite", BIRCH_LIVE)
        os.replace(other, found)
        return real(found)

    monkeypatch.setattr("slimemold.sessions.terminal.store_version", swapped)
    with pytest.raises(ValueError, match="changed while it was read"):
        bound_sessions(path)


def fleet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *bindings: Bound,
    agents: Sequence[Agent] = (ALDER, BIRCH),
) -> Path:
    for agent in agents:
        folder = tmp_path / "agents" / agent.name
        folder.mkdir(parents=True)
        (folder / "AGENTS.md").write_text("You are an agent.\n")
        (folder / "agent.toml").write_text(
            f'harness = "{agent.harness}"\nmodel = "{agent.model}"\neffort = "high"\n'
        )
    config = tmp_path / "config.toml"
    config.write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "bin"\n'
        'bellhop_config = "bellhop.toml"\ndefault_cwd = "."\n[homes]\n'
    )
    store(tmp_path / "state/bellhop/bellhop.sqlite", *bindings)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(terminal, "processes", lambda: RUNNING)
    return config


def test_sessions_recognizes_an_ended_binding_before_bellhop_refreshes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, agents=(ALDER,))
    monkeypatch.setattr(terminal, "command", Answers(envelope()))
    monkeypatch.setattr(terminal, "processes", lambda: {os.getpid(): RUNNING[1]})
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)["sessions"]
    assert (row["state"], row["attachable"]) == ("not running", False)


def test_sessions_prints_one_document_for_the_configured_fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, BIRCH_OLD)
    states = envelope(record("claude", "s1", phase="working"), problems=["a hook is\nmissing"])
    monkeypatch.setattr(terminal, "command", Answers(states, main="%1 90 $4 alder\n"))
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["schema_version"] == 1
    assert document["problems"] == ["a hook is\nmissing"]
    assert [(s["name"], s["state"], s["attachable"], s["tmux"]) for s in document["sessions"]] == [
        ("alder", "working", True, {"socket": MAIN, "session": "alder", "pane": "%1"}),
        ("birch", "not running", False, None),
    ]
    assert main(["sessions", "--config", str(config)]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines()[1].split()[:3] == ["alder", "claude", "working"]
    assert printed.err == "problem: a hook is missing\n"


def test_sessions_says_unknown_when_bindings_tmux_or_processes_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    run = Answers(envelope(record("claude", "s1")), main="%1 90 $4 alder\n")
    monkeypatch.setattr(terminal, "command", run)

    def read() -> tuple[list[tuple[str, object]], list[str]]:
        assert main(["sessions", "--config", str(config), "--json"]) == 0
        document = json.loads(capsys.readouterr().out)
        return [(s["state"], s["attachable"]) for s in document["sessions"]], document["problems"]

    def no_processes() -> dict[int, Process]:
        raise subprocess.TimeoutExpired("ps", 5)

    monkeypatch.setattr(terminal, "processes", no_processes)
    found, problems = read()
    assert found == [("idle", None), ("not running", False)]
    assert problems[0].startswith("processes unavailable: ")
    monkeypatch.setattr(terminal, "processes", lambda: RUNNING)
    run.failing[MAIN] = (1, "lost server")
    assert read() == ([("idle", None), ("not running", False)], [f"tmux on {MAIN} exited 1"])
    (tmp_path / "state/bellhop/bellhop.sqlite").unlink()
    found, problems = read()
    assert found == [("unknown", None)] * 2
    assert problems[0].startswith("bindings unavailable: ")


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ("3", ("idle", [])),
        ("4", ("idle", [])),
        ("5", ("unknown", ["bindings unavailable: unsupported Bellhop binding schema"])),
    ],
)
def test_sessions_reads_only_supported_binding_schemas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    schema: str,
    expected: tuple[str, list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, agents=(ALDER,))
    with closing(sqlite3.connect(tmp_path / "state/bellhop/bellhop.sqlite")) as db, db:
        db.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (schema,))
    run = Answers(envelope(record("claude", "s1")), main="%1 90 $4 alder\n")
    monkeypatch.setattr(terminal, "command", run)
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    (row,) = document["sessions"]
    assert (row["state"], document["problems"]) == expected


def test_sessions_fails_plainly_without_a_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["sessions", "--config", str(tmp_path / "missing.toml")]) == 1
    assert capsys.readouterr().err.startswith("slimemold sessions: ")


@pytest.fixture(autouse=True)
def no_real_start(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(agent: str, ready: object) -> int:
        pytest.fail(f"a test reached a real start of {agent}")

    monkeypatch.setattr(_cmd_sessions, "start_for_attach", refused)


@pytest.fixture
def attached(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    called: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda file, argv: called.append([file, *argv]))
    return called


def test_attach_opens_the_session_the_binding_names_not_one_that_shares_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: list[list[str]]
) -> None:
    renamed: Bound = ("alder", "claude", "s1", "live", f"-S {MAIN} alder-2:%7", 100, None, STARTED)
    config = fleet(tmp_path, monkeypatch, renamed)
    run = Answers(main="%1 190 $0 alder\n%7 90 $3 alder-2\n")
    monkeypatch.setattr(terminal, "command", run)
    main(["attach", "alder", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "$3"]]
    assert all(call[0] == "tmux" for call in run.calls)


def test_attach_uses_the_bound_socket_when_another_server_has_the_same_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: list[list[str]]
) -> None:
    elsewhere: Bound = ("alder", "claude", "s1", "live", f"-S {OTHER} alder:%1", 100, None, STARTED)
    config = fleet(tmp_path, monkeypatch, elsewhere)
    run = Answers(main="%1 190 $4 alder\n", other="%1 90 $9 alder\n")
    monkeypatch.setattr(terminal, "command", run)
    main(["attach", "alder", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "$9"]]


Participant = tuple[str, str, str | None, str | None, str | None]
DESK: Participant = ("desk", "agent", "s3", None, None)
SSH_HOST = "workstation.example.test"
SSH_LABEL = "dev@workstation"


def callboard_store(root: Path, *participants: Participant) -> Path:
    path = root / "data/callboard/callboard.sqlite"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE participants (handle TEXT PRIMARY KEY, kind TEXT, route TEXT, "
            "pruned_at TEXT, peer TEXT)"
        )
        db.executemany("INSERT INTO participants VALUES (?, ?, ?, ?, ?)", participants)
    path.chmod(0o600)
    return path


def native(session_id: str = "s3", **fields: object) -> dict[str, object]:
    return record(
        "pi",
        session_id,
        **{
            "running": True,
            "remoteHost": None,
            "process": {"pid": 200, "startedAt": STARTED},
            "tmux": {"socket": OTHER, "pane": "%7", "sessionName": "local-project"},
            **fields,
        },
    )


def test_sessions_lists_verified_unmanaged_sessions_with_and_without_tmux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, agents=(ALDER,))
    callboard = callboard_store(tmp_path, DESK)
    before = callboard.read_bytes()
    monkeypatch.setattr(socket, "gethostname", lambda: SSH_HOST)
    alive = RUNNING | {
        300: Process(1, BEGAN, "agent"),
        301: Process(90, BEGAN, "agent"),
        302: Process(1, BEGAN, "agent"),
    }
    monkeypatch.setattr(terminal, "processes", lambda: alive)
    answers = Answers(
        envelope(
            native(
                remoteHost=SSH_LABEL, process={"pid": 200, "startedAt": STARTED, "host": SSH_HOST}
            ),
            native("standalone", tmux=None, process={"pid": 300, "startedAt": STARTED}),
            native("stale", process={"pid": 200, "startedAt": "2027-01-15T07:01:00Z"}),
            native("foreign", remoteHost="dev@elsewhere"),
            native("bound-owner", process={"pid": 100, "startedAt": STARTED}),
            native(
                "bound-pane",
                tmux={"socket": MAIN, "pane": "%1"},
                process={"pid": 301, "startedAt": STARTED},
            ),
            native("s1", tmux=None, process={"pid": 302, "startedAt": STARTED}),
            native("ended", running=False),
        ),
        main="%1 90 $4 alder\n",
        other="%7 190 $8 local-project\n",
    )
    monkeypatch.setattr(terminal, "command", answers)
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [
        (item["name"], item["managed"], item["session_id"], item["attachable"])
        for item in document["sessions"]
    ] == [
        ("alder", True, "s1", True),
        ("desk", False, "s3", True),
        ("standalone", False, "standalone", False),
    ]
    assert document["problems"] == []
    assert main(["sessions", "--config", str(config)]) == 0
    printed = capsys.readouterr()
    assert [
        (line.split()[0], "unmanaged" in line.split()) for line in printed.out.splitlines()[1:]
    ] == [
        ("alder", False),
        ("desk", True),
        ("standalone", True),
    ]
    assert {item.name: item.read_bytes() for item in callboard.parent.iterdir()} == {
        callboard.name: before
    }


def test_sessions_shows_known_processes_but_marks_unmanaged_attach_uncertain_on_partial_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, agents=(ALDER,))
    answers = Answers(
        envelope(native(), problems=["one source could not be read"]),
        main="%1 90 $4 alder\n",
        other="%7 190 $8 local-project\n",
    )
    monkeypatch.setattr(terminal, "command", answers)
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [(s["name"], s["managed"], s["attachable"]) for s in document["sessions"]] == [
        ("alder", True, True),
        ("local-project", False, None),
    ]
    assert document["problems"] == ["one source could not be read"]


def test_unmanaged_reports_with_the_same_conversation_id_cannot_be_picked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, agents=())
    (tmp_path / "agents").mkdir()
    answers = Answers(
        envelope(
            native(),
            native(
                process={"pid": 100, "startedAt": STARTED},
                tmux={
                    "socket": MAIN,
                    "pane": "%1",
                    "sessionName": "other-project",
                },
            ),
        ),
        main="%1 90 $4 other-project\n",
        other="%7 190 $8 local-project\n",
    )
    monkeypatch.setattr(terminal, "command", answers)
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [(s["name"], s["attachable"]) for s in document["sessions"]] == [
        ("local-project", None),
        ("other-project", None),
    ]
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: no verified attachable session\n"


def test_attach_opens_the_unmanaged_session_joined_to_the_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: list[list[str]]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    store = callboard_store(tmp_path, DESK)
    read = Answers(envelope(native()), main="%1 90 $4 alder\n", other="%7 190 $8 local-project\n")
    monkeypatch.setattr(terminal, "command", read)
    before = store.read_bytes()
    main(["attach", "desk", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "$8"]]
    assert read.calls == [
        ["hooklinesinker", "sessions", "--json"],
        ["tmux", "-S", OTHER, "list-panes", "-a", "-F", terminal.PANE_FORMAT],
        ["hooklinesinker", "sessions", "--json"],
        ["tmux", "-S", OTHER, "list-panes", "-a", "-F", terminal.PANE_FORMAT],
    ]
    assert {item.name: item.read_bytes() for item in store.parent.iterdir()} == {store.name: before}


@pytest.mark.parametrize(
    "case",
    [
        (SSH_LABEL, SSH_HOST, STARTED, 190, True),
        ("dev@elsewhere", SSH_HOST, STARTED, 190, False),
        (SSH_LABEL, "workstation.other.test", STARTED, 190, False),
        (SSH_LABEL, None, STARTED, 190, False),
        ("workstation", SSH_HOST, STARTED, 190, False),
        (SSH_LABEL, SSH_HOST, "2027-01-15T07:00:01Z", 190, False),
        (SSH_LABEL, SSH_HOST, STARTED, 90, False),
    ],
    ids=[
        "local",
        "foreign-label",
        "short-host-collision",
        "no-process-host",
        "malformed",
        "reused-pid",
        "wrong-pane-root",
    ],
)
def test_attach_requires_local_host_and_live_pane_for_an_ssh_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attached: list[list[str]],
    capsys: pytest.CaptureFixture[str],
    case: tuple[str, str | None, str, int, bool],
) -> None:
    label, host, start, root, accepted = case
    config = fleet(tmp_path, monkeypatch)
    store = callboard_store(tmp_path, DESK)
    before = store.read_bytes()
    monkeypatch.setattr("socket.gethostname", lambda: SSH_HOST)
    ssh = native(remoteHost=label, process={"pid": 200, "startedAt": start, "host": host})
    read = Answers(envelope({**ssh, "agent": "claude"}), other=f"%7 {root} $8 local-project\n")
    monkeypatch.setattr(terminal, "command", read)
    status = main(["attach", "desk", "--config", str(config)])
    if accepted:
        assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "$8"]]
    else:
        assert status == 1
        assert (
            capsys.readouterr().err == "slimemold attach: cannot verify a tmux session for 'desk'\n"
        )
        assert attached == []
    assert {item.name: item.read_bytes() for item in store.parent.iterdir()} == {store.name: before}


def test_attach_reads_the_current_handle_from_wal_without_changing_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: list[list[str]]
) -> None:
    config = fleet(tmp_path, monkeypatch)
    path = callboard_store(tmp_path, ("desk", "agent", "old-session", None, None))
    bellhop_size = (tmp_path / "state/bellhop/bellhop.sqlite").stat().st_size
    monkeypatch.setattr(leftover_sessions, "STORE_LIMIT", max(bellhop_size, path.stat().st_size))
    monkeypatch.setattr(
        terminal, "command", Answers(envelope(native()), other="%7 190 $8 local-project\n")
    )
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("UPDATE participants SET route = 's3' WHERE handle = 'desk'")
        writer.commit()
        before = {item.name: item.read_bytes() for item in path.parent.iterdir()}
        assert (
            len(before[path.name]) + len(before["callboard.sqlite-wal"])
            > leftover_sessions.STORE_LIMIT
        )
        main(["attach", "desk", "--config", str(config)])
        assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "$8"]]
        assert {item.name: item.read_bytes() for item in path.parent.iterdir()} == before


def test_the_quiet_callboard_roster_does_not_need_a_copy_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = callboard_store(tmp_path, DESK)
    before = path.read_bytes()
    smaller = len(before) - 1
    monkeypatch.setattr(leftover_sessions, "STORE_LIMIT", smaller)
    monkeypatch.setattr(callboard_routes, "WAL_COPY_LIMIT", smaller)
    roster = callboard_routes.snapshot({"XDG_DATA_HOME": str(tmp_path / "data")})
    assert roster is not None
    assert roster.routes == {"desk": "s3"}
    assert roster.still_routes("desk")
    assert {item.name: item.read_bytes() for item in path.parent.iterdir()} == {path.name: before}


def test_attach_reports_when_the_callboard_wal_copy_would_exceed_its_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    path = callboard_store(tmp_path, DESK)
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")
    monkeypatch.setattr(terminal, "command", answers)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("UPDATE participants SET route = 'new' WHERE handle = 'desk'")
        writer.commit()
        before = {item.name: item.read_bytes() for item in path.parent.iterdir()}
        limit = len(before[path.name]) + len(before["callboard.sqlite-wal"]) - 1
        monkeypatch.setattr(callboard_routes, "WAL_COPY_LIMIT", limit)
        assert main(["attach", "desk", "--config", str(config)]) == 1
        assert capsys.readouterr().err == (
            f"slimemold attach: Callboard handles unavailable: database and WAL exceed {limit} bytes\n"
        )
        assert {item.name: item.read_bytes() for item in path.parent.iterdir()} == before
    assert answers.calls == []
    assert attached == []


@pytest.mark.parametrize(
    "participants",
    [
        (("desk", "agent", "s3", STARTED, None),),
        (("desk", "human", None, None, None),),
        (("desk", "agent", "s3", None, "elsewhere"),),
    ],
    ids=["pruned", "human", "federated"],
)
def test_attach_needs_an_active_local_agent_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    participants: tuple[Participant, ...],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, *participants)
    report = Answers(envelope(native()), other="%7 190 $8 local-project\n")
    monkeypatch.setattr(terminal, "command", report)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: no session is named 'desk'\n"
    assert report.calls == []
    assert attached == []


def test_attach_does_not_choose_between_handles_with_the_same_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK, ("also-desk", "agent", "s3", None, None))
    monkeypatch.setattr(
        terminal, "command", Answers(envelope(native()), other="%7 190 $8 local-project\n")
    )
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert (
        capsys.readouterr().err
        == "slimemold attach: 'desk' does not have a unique Callboard route\n"
    )
    assert attached == []


@pytest.mark.parametrize(
    "report",
    [
        envelope(native(remoteHost="elsewhere")),
        envelope(native(tmux={"pane": "%7", "sessionName": "local-project"})),
        envelope(native(process={"pid": 200, "startedAt": "2027-01-15T07:00:01Z"})),
        envelope(native(), {**native(), "agent": "claude"}),
        envelope(native(), {**native(), "protocol": 2}),
        envelope(native(), problems=["one ledger entry was unreadable"]),
        envelope(problems=["one ledger entry was unreadable"]),
    ],
    ids=[
        "remote",
        "no-socket",
        "reused-pid",
        "duplicate",
        "partial-row",
        "partial-report",
        "partial-report-without-it",
    ],
)
def test_attach_refuses_unverified_native_evidence_for_a_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    report: str,
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    monkeypatch.setattr(terminal, "command", Answers(report, other="%7 190 $8 local-project\n"))
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert "cannot verify" in capsys.readouterr().err
    assert attached == []


@pytest.mark.parametrize(
    "report",
    [envelope(native("another-session")), envelope(native(running=False))],
    ids=["never-reported", "ended"],
)
def test_attach_says_no_session_has_the_name_of_a_leftover_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    report: str,
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    monkeypatch.setattr(terminal, "command", Answers(report, other="%7 190 $8 local-project\n"))
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: no session is named 'desk': "
        "nothing running is reported for its Callboard handle\n"
    )
    assert attached == []


def test_attach_will_not_switch_to_a_different_route_during_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    path = callboard_store(tmp_path, DESK)
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "tmux":
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE participants SET route = 'new-session' WHERE handle = 'desk'")
        return answers(argv)

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert (
        capsys.readouterr().err
        == "slimemold attach: Callboard handles changed while checking 'desk'; run it again\n"
    )
    assert attached == []


def test_attach_refuses_a_route_that_another_handle_takes_during_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    path = callboard_store(tmp_path, DESK)
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "tmux":
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "INSERT OR IGNORE INTO participants VALUES ('twin', 'agent', 's3', NULL, NULL)"
                )
        return answers(argv)

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert (
        capsys.readouterr().err
        == "slimemold attach: Callboard handles changed while checking 'desk'; run it again\n"
    )
    assert attached == []


def test_attach_goes_on_when_the_stores_change_in_ways_that_do_not_concern_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: list[list[str]]
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard = callboard_store(tmp_path, DESK)
    bellhop = tmp_path / "state/bellhop/bellhop.sqlite"
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")
    versions = [
        (callboard_routes.roster_version(callboard), leftover_sessions.store_version(bellhop))
    ]

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        result = answers(argv)
        if argv[0] == "tmux":
            name = f"other-{len(versions)}"
            with closing(sqlite3.connect(callboard)) as db, db:
                db.execute(
                    "INSERT INTO participants VALUES (?, 'agent', ?, NULL, NULL)", (name, name)
                )
            with closing(sqlite3.connect(bellhop)) as db, db:
                db.execute(
                    "INSERT INTO bindings VALUES (?, 'pi', ?, 'live', NULL, 100, NULL, ?)",
                    (name, name, STARTED),
                )
            versions.append(
                (
                    callboard_routes.roster_version(callboard),
                    leftover_sessions.store_version(bellhop),
                )
            )
        return result

    monkeypatch.setattr(terminal, "command", read)
    main(["attach", "desk", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "$8"]]
    assert len({version for version, _ in versions}) == len({v for _, v in versions}) == 3


def test_a_roster_read_that_meets_a_write_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = callboard_store(tmp_path, DESK)
    probed: list[Path] = []
    real = callboard_routes.roster_version

    def meets_a_write(store: Path) -> leftover_sessions.StoreVersion:
        probed.append(store)
        if len(probed) == 2:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO participants VALUES ('new', 'agent', 's9', NULL, NULL)")
        return real(store)

    monkeypatch.setattr(callboard_routes, "roster_version", meets_a_write)
    roster = callboard_routes.snapshot({"XDG_DATA_HOME": str(tmp_path / "data")})
    assert roster is not None
    assert roster.routes == {"desk": "s3", "new": "s9"}


def test_attach_refuses_a_foreground_conversation_replaced_during_the_pane_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "tmux":
            answers.states = envelope(native(session={"id": "forked"}))
        return answers(argv)

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert attached == []
    assert capsys.readouterr().err == (
        "slimemold attach: the session for 'desk' changed while checking; run it again\n"
    )


def test_attach_a_session_that_changed_while_checking_is_no_project_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    callboard_store(tmp_path, DESK)
    routing(tmp_path, desk="alder")
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "hooklinesinker" and answers.calls:
            answers.states = envelope(native(session={"id": "forked"}))
        return answers(argv)

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert attached == []
    assert capsys.readouterr().err == (
        "slimemold attach: the session for 'desk' changed while checking; run it again\n"
    )


def test_attach_a_route_another_handle_took_is_no_project_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    path = callboard_store(tmp_path, DESK)
    routing(tmp_path, desk="alder")
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "tmux":
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "INSERT OR IGNORE INTO participants VALUES ('twin', 'agent', 's3', NULL, NULL)"
                )
        return answers(argv)

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert attached == []
    assert capsys.readouterr().err == (
        "slimemold attach: Callboard handles changed while checking 'desk'; run it again\n"
    )


@pytest.mark.parametrize(
    "panes",
    ["%8 90 $8 local-project\n%7 190 $9 moved\n", "%7 190 $9 local-project\n"],
    ids=["pane-moved", "session-replaced"],
)
def test_attach_refuses_a_tmux_target_changed_during_the_second_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    panes: str,
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "hooklinesinker" and answers.calls:
            answers.panes[OTHER] = [panes]
        return answers(argv)

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert attached == []
    assert capsys.readouterr().err == (
        "slimemold attach: the tmux session for 'desk' changed while checking; run it again\n"
    )


def test_attach_refuses_a_process_generation_changed_during_the_second_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "hooklinesinker" and answers.calls:
            replaced = {**RUNNING, 200: Process(190, BEGAN.replace(second=1), "agent")}
            monkeypatch.setattr(terminal, "processes", lambda: replaced)
        return answers(argv)

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert attached == []
    assert capsys.readouterr().err == (
        "slimemold attach: the tmux session for 'desk' changed while checking; run it again\n"
    )


def test_attach_refuses_a_child_that_exits_during_the_final_pane_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        result = answers(argv)
        if argv[0] == "tmux" and sum(call[0] == "tmux" for call in answers.calls) == 2:
            survivors = {pid: process for pid, process in RUNNING.items() if pid != 200}
            monkeypatch.setattr(terminal, "processes", lambda: survivors)
        return result

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert attached == []
    assert capsys.readouterr().err == (
        "slimemold attach: the tmux session for 'desk' changed while checking; run it again\n"
    )


@pytest.mark.parametrize(
    "case",
    [
        (1, "'desk' does not identify an unmanaged session"),
        (2, "Bellhop bindings changed while checking 'desk'; run it again"),
    ],
    ids=["first-pane-probe", "final-pane-probe"],
)
def test_attach_refuses_a_bellhop_binding_added_during_a_pane_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    case: tuple[int, str],
) -> None:
    probe, reason = case
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    path = tmp_path / "state/bellhop/bellhop.sqlite"
    answers = Answers(envelope(native()), other="%7 190 $8 local-project\n")

    def read(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        result = answers(argv)
        if argv[0] == "tmux" and sum(call[0] == "tmux" for call in answers.calls) == probe:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("new-binding", "pi", "s3", "live", None, 200, None, STARTED),
                )
        return result

    monkeypatch.setattr(terminal, "command", read)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert attached == []
    assert capsys.readouterr().err == f"slimemold attach: {reason}\n"


def test_attach_explains_a_missing_session_reporter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)

    def missing(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "hooklinesinker"
        raise FileNotFoundError("hooklinesinker not found")

    monkeypatch.setattr(terminal, "command", missing)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: cannot verify a session for 'desk': incomplete session report: "
        "session states unavailable: hooklinesinker not found\n"
    )
    assert attached == []


def test_attach_bounds_and_sanitizes_a_reporter_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    report = envelope(native(), problems=["ledger\n\x1b" + "x" * 500, "another problem"])
    monkeypatch.setattr(terminal, "command", Answers(report))
    monkeypatch.setattr(terminal, "DIAGNOSTIC_CHARS", 10)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: cannot verify a session for 'desk': incomplete session report: ledger  xx\n"
    )


def test_attach_explains_a_failed_tmux_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    answers = Answers(envelope(native()))
    answers.failing[OTHER] = (1, "unrecognised failure")
    monkeypatch.setattr(terminal, "command", answers)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        f"slimemold attach: cannot verify a tmux session for 'desk': tmux on {OTHER} exited 1\n"
    )
    assert attached == []


def test_attach_names_a_tmux_timeout_before_the_socket_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch)
    callboard_store(tmp_path, DESK)
    socket = f"/srv/tmux/{'long-' * 16}sock"
    answers = Answers(
        envelope(native(tmux={"socket": socket, "pane": "%7", "sessionName": "work"}))
    )

    def timed_out(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "tmux":
            raise subprocess.TimeoutExpired(list(argv), 10)
        return answers(argv)

    monkeypatch.setattr(terminal, "command", timed_out)
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        f"slimemold attach: cannot verify a tmux session for 'desk': tmux probe timed out on {socket}\n"
    )
    assert attached == []


@pytest.mark.parametrize(
    "bound",
    [
        ("desk", "pi", "different", "live", None, 100, None, STARTED),
        ("retired-agent-name", "pi", "s3", "live", None, 100, None, STARTED),
        ("retired-agent-name", "pi", "different", "live", None, 200, None, STARTED),
    ],
    ids=["name", "session", "process"],
)
def test_attach_does_not_treat_a_bellhop_binding_as_unmanaged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    bound: Bound,
) -> None:
    config = fleet(tmp_path, monkeypatch, bound)
    callboard_store(tmp_path, DESK)
    monkeypatch.setattr(
        terminal, "command", Answers(envelope(native()), other="%7 190 $8 local-project\n")
    )
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert (
        capsys.readouterr().err
        == "slimemold attach: 'desk' does not identify an unmanaged session\n"
    )
    assert attached == []


def test_attach_does_not_fall_back_for_a_configured_agent_without_a_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    callboard_store(tmp_path, ("birch", "agent", "s3", None, None))
    answers = Answers(
        envelope(native()), main="%1 90 $4 alder\n", other="%7 190 $8 local-project\n"
    )
    monkeypatch.setattr(terminal, "command", answers)
    asked: list[str] = []

    def start(agent: str, ready: object) -> int:
        asked.append(agent)
        return 2

    monkeypatch.setattr(_cmd_sessions, "start_for_attach", start)
    assert main(["attach", "birch", "--config", str(config)]) == 2
    assert asked == ["birch"]
    assert answers.calls == [["tmux", "-S", MAIN, "list-panes", "-a", "-F", terminal.PANE_FORMAT]]
    assert attached == []


PANE_ONLY: Bound = ("alder", "claude", "s1", "live", "%1", 100, None, STARTED)


@pytest.mark.parametrize(
    "case",
    [
        ("alder", ALDER_LIVE, "%1 90 $4 someone-else\n", "", "alder has no tmux session"),
        ("1", ALDER_LIVE, "%1 90 $4 alder\n", "", "no session is named '1'"),
        ("alder", ALDER_LIVE, "", "lost server", "cannot verify a tmux session for alder"),
        ("alder", ALDER_LIVE, "%1 190 $0 alder\n", "", "cannot verify a tmux session for alder"),
        ("alder", PANE_ONLY, "%1 90 $4 alder\n", "", "cannot verify a tmux session for alder"),
    ],
)
def test_attach_refuses_a_name_it_cannot_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    case: tuple[str, Bound, str, str, str],
) -> None:
    name, binding, panes, error, message = case
    config = fleet(tmp_path, monkeypatch, binding)
    run = Answers(main=panes)
    run.failing[MAIN] = (1 if error else 0, error)
    monkeypatch.setattr(terminal, "command", run)
    assert main(["attach", name, "--config", str(config)]) == 1
    assert capsys.readouterr().err.splitlines()[0] == f"slimemold attach: {message}"
    assert attached == []


def menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str | type[BaseException]
) -> tuple[Path, Answers]:
    two = Agent("2", "codex", "model-b", "high", None, "prompt")
    numbered: Bound = ("2", "codex", "s2", "live", f"-S {MAIN} 2:%2", 7, 200, STARTED)
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, numbered, agents=(two, ALDER))
    run = Answers(envelope(), main="%1 90 $4 alder\n%2 190 $5 2\n")
    monkeypatch.setattr(terminal, "command", run)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)

    def typed(prompt: str) -> str:
        if isinstance(answer, str):
            return answer
        raise answer

    monkeypatch.setattr("builtins.input", typed)
    return config, run


def test_the_menu_takes_the_number_shown_even_when_a_session_is_named_like_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config, _ = menu(tmp_path, monkeypatch, "2")
    main(["attach", "--config", str(config)])
    shown = capsys.readouterr().out.splitlines()
    assert [line.split()[:2] for line in shown[1:]] == [["1", "2"], ["2", "alder"]]
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "$4"]]


def unmanaged_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, joined: bool
) -> tuple[Path, Answers]:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, agents=(ALDER,))
    if joined:
        callboard_store(tmp_path, DESK)
    answers = Answers(
        envelope(native()), main="%1 90 $4 alder\n", other="%7 190 $8 local-project\n"
    )
    monkeypatch.setattr(terminal, "command", answers)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _: "2")
    return config, answers


@pytest.mark.parametrize("joined", [True, False])
def test_the_menu_attaches_to_the_verified_unmanaged_session_by_number(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    joined: bool,
) -> None:
    label = "desk" if joined else "local-project"
    config, _ = unmanaged_menu(tmp_path, monkeypatch, joined=joined)
    main(["attach", "--config", str(config)])
    printed = capsys.readouterr()
    assert [line.split()[:2] for line in printed.out.splitlines()[1:]] == [
        ["1", "alder"],
        ["2", label],
    ]
    assert "unmanaged" in printed.out.splitlines()[2].split()
    assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "$8"]]


def test_the_menu_warns_about_a_partial_report_before_offering_managed_choices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config, answers = unmanaged_menu(tmp_path, monkeypatch, joined=True)
    answers.states = envelope(native(), problems=["one source could not be read"])

    def typed(_: str) -> str:
        printed = capsys.readouterr()
        assert printed.err == "problem: one source could not be read\n"
        assert [line.split()[:2] for line in printed.out.splitlines()[1:]] == [["1", "alder"]]
        return "1"

    monkeypatch.setattr("builtins.input", typed)
    main(["attach", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "$4"]]


def test_two_running_conversations_on_one_process_do_not_offer_an_unmanaged_attach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config, answers = unmanaged_menu(tmp_path, monkeypatch, joined=True)
    answers.states = envelope(
        native(),
        native(
            "second-conversation", tmux=None, process={"pid": 200, "startedAt": BEGAN.isoformat()}
        ),
    )
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [(s["session_id"], s["attachable"]) for s in document["sessions"]] == [
        ("s1", True),
        ("s3", None),
        ("second-conversation", None),
    ]
    assert main(["attach", "desk", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: cannot verify a tmux session for 'desk'\n"
    assert attached == []


def test_the_menu_refuses_if_the_picked_process_reports_another_conversation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config, answers = unmanaged_menu(tmp_path, monkeypatch, joined=False)

    def typed(_: str) -> str:
        answers.states = envelope(native(), native("competing"))
        return "2"

    monkeypatch.setattr("builtins.input", typed)
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: cannot verify a tmux session for 'local-project'\n"
    )
    assert attached == []


def test_the_menu_does_not_mention_a_handle_for_a_picked_session_that_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config, answers = unmanaged_menu(tmp_path, monkeypatch, joined=False)

    def typed(_: str) -> str:
        answers.states = envelope()
        return "2"

    monkeypatch.setattr("builtins.input", typed)
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: cannot verify a tmux session for 'local-project'\n"
    )
    assert attached == []


def test_the_menu_distinguishes_same_named_native_sessions_on_distinct_sockets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, agents=())
    (tmp_path / "agents").mkdir()
    literal_name = "local-project [s2]"
    monkeypatch.setattr(terminal, "processes", lambda: RUNNING | {300: Process(1, BEGAN, "agent")})
    answers = Answers(
        envelope(
            native(),
            native(
                "s2",
                process={"pid": 100, "startedAt": STARTED},
                tmux={"socket": MAIN, "pane": "%1", "sessionName": "local-project"},
            ),
            native(
                "s4",
                process={"pid": 300, "startedAt": STARTED},
                tmux={"socket": MAIN, "pane": "%2", "sessionName": literal_name},
            ),
        ),
        main=f"%1 90 $4 local-project\n%2 300 $5 {literal_name}\n",
        other="%7 190 $8 local-project\n",
    )
    monkeypatch.setattr(terminal, "command", answers)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _: "2")
    main(["attach", "--config", str(config)])
    head, *entries = capsys.readouterr().out.splitlines()
    name, harness = head.index("SESSION"), head.index("HARNESS")
    conversation, title = head.index("CONVERSATION"), head.index("TITLE")
    assert [
        (line[:name].strip(), line[name:harness].strip(), line[conversation:title].strip())
        for line in entries
    ] == [("1", "local-project", "s2"), ("2", "local-project", "s3"), ("3", literal_name, "s4")]
    assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "$8"]]


def test_the_menu_refuses_if_the_shown_handle_now_points_elsewhere(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config, answers = unmanaged_menu(tmp_path, monkeypatch, joined=True)

    def typed(_: str) -> str:
        path = tmp_path / "data/callboard/callboard.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE participants SET route='next' WHERE handle='desk'")
        answers.states = envelope(native("next"))
        return "2"

    monkeypatch.setattr("builtins.input", typed)
    assert main(["attach", "--config", str(config)]) == 1
    assert (
        capsys.readouterr().err
        == "slimemold attach: 'desk' changed while you chose; run it again\n"
    )
    assert attached == []


@pytest.mark.parametrize("changed", ["process", "tmux"])
def test_the_menu_will_not_attach_to_a_replacement_with_the_same_name_and_session_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    changed: str,
) -> None:
    config, answers = unmanaged_menu(tmp_path, monkeypatch, joined=False)

    def typed(_: str) -> str:
        if changed == "tmux":
            answers.panes[OTHER] = ["%7 190 $9 local-project\n"]
        else:
            alive = {**RUNNING, 201: Process(190, BEGAN, "agent")}
            monkeypatch.setattr(terminal, "processes", lambda: alive)
            answers.states = envelope(native(process={"pid": 201, "startedAt": STARTED}))
        return "2"

    monkeypatch.setattr("builtins.input", typed)
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: 'local-project' changed while you chose; run it again\n"
    )
    assert attached == []


@pytest.mark.parametrize(
    "answer", ["0", "3", "alder", "²", "", "9" * 5000, EOFError, KeyboardInterrupt]
)
def test_the_menu_refuses_anything_but_a_number_on_the_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attached: list[list[str]],
    answer: str | type[BaseException],
) -> None:
    config, _ = menu(tmp_path, monkeypatch, answer)
    assert main(["attach", "--config", str(config)]) == 1
    assert attached == []


@pytest.mark.parametrize(
    "case",
    [
        ("%3 190 $3 alder\n%2 190 $5 2\n", "changed while you chose"),
        ("%1 90 $7 alder\n%2 190 $5 2\n", "changed while you chose"),
        ("%2 190 $5 2\n", "changed while you chose"),
        ("%1 190 $0 alder\n%2 190 $5 2\n", "could not be checked again"),
        ("%1 alder\n", "could not be checked again"),
    ],
)
def test_a_session_that_no_longer_verifies_after_the_menu_is_not_attached_to(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    case: tuple[str, str],
) -> None:
    later, said = case
    config, run = menu(tmp_path, monkeypatch, "2")
    run.panes[MAIN].append(later)
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == f"slimemold attach: alder {said}; run it again\n"
    assert attached == []


def test_a_binding_replaced_while_the_menu_waited_is_not_attached_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: list[list[str]]
) -> None:
    config, _ = menu(tmp_path, monkeypatch, "2")
    path = tmp_path / "state/bellhop/bellhop.sqlite"

    def typed(prompt: str) -> str:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE bindings SET session_id = 'next' WHERE agent = 'alder'")
        return "2"

    monkeypatch.setattr("builtins.input", typed)
    assert main(["attach", "--config", str(config)]) == 1
    assert attached == []


def test_bindings_that_cannot_be_read_again_after_the_menu_stop_the_attach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config, _ = menu(tmp_path, monkeypatch, "2")

    def typed(prompt: str) -> str:
        (tmp_path / "state/bellhop/bellhop.sqlite").unlink()
        return "2"

    monkeypatch.setattr("builtins.input", typed)
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: alder could not be checked again; run it again\n"
    )
    assert attached == []


def typing_at_the_picker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driven: list[Driver]
) -> tuple[Driver, list[str]]:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    monkeypatch.setattr(terminal, "command", Answers(envelope(), main="%1 90 $4 alder\n"))
    monkeypatch.setenv("TERM", "xterm-256color")
    asked: list[str] = []

    def start(agent: str, ready: object) -> int:
        asked.append(agent)
        return 2

    monkeypatch.setattr(_cmd_sessions, "start_for_attach", start)

    def work(fd: int) -> object:
        with terminal_on(monkeypatch, fd, (90, 12)):
            return main(["attach", "--config", str(config)])

    driver = Driver(work, 90, 12)
    driven.append(driver)
    driver.seen("2 of 2")
    return driver, asked


def test_bare_attach_on_a_terminal_picks_a_running_session_and_attaches_as_before(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attached: list[list[str]],
    driven: list[Driver],
) -> None:
    driver, asked = typing_at_the_picker(tmp_path, monkeypatch, driven)
    driver.send(b"ALD\r")
    assert driver.finish() == 1
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "$4"]]
    assert asked == []


def test_bare_attach_on_a_terminal_asks_before_starting_an_agent_that_is_not_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attached: list[list[str]],
    driven: list[Driver],
) -> None:
    driver, asked = typing_at_the_picker(tmp_path, monkeypatch, driven)
    driver.send(b"bir\r")
    driver.seen("birch is not running. Start it and attach? [y/N]")
    assert asked == []
    driver.send(b"y\n")
    assert driver.finish() == 2
    assert asked == ["birch"]
    assert attached == []


def test_declining_the_question_after_the_picker_starts_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    driven: list[Driver],
) -> None:
    driver, asked = typing_at_the_picker(tmp_path, monkeypatch, driven)
    driver.send(b"bir\r")
    driver.seen("Start it and attach? [y/N]")
    driver.send(b"\n")
    assert driver.finish() == 1
    assert asked == []
    assert capsys.readouterr().err == "slimemold attach: birch was not started\n"


def test_leaving_the_picker_attaches_to_nothing_and_exits_with_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attached: list[list[str]],
    driven: list[Driver],
) -> None:
    driver, asked = typing_at_the_picker(tmp_path, monkeypatch, driven)
    driver.send(b"\x1b")
    assert driver.finish() == 1
    assert (attached, asked) == ([], [])
    assert driver.restored()


def test_attach_without_a_name_needs_a_terminal_and_something_to_attach_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, agents=(ALDER,))
    monkeypatch.setattr(terminal, "command", Answers(envelope(), main="%1 90 $4 alder\n"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: name a session, or run it in a terminal\n"
    monkeypatch.setattr(terminal, "command", Answers(envelope()))
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: no verified attachable session\n"


def test_attach_says_so_when_tmux_cannot_be_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    monkeypatch.setattr(terminal, "command", Answers(main="%1 90 $4 alder\n"))

    def missing(file: str, argv: Sequence[str]) -> None:
        raise FileNotFoundError("tmux")

    monkeypatch.setattr(os, "execvp", missing)
    assert main(["attach", "alder", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: tmux did not start: tmux\n"


def test_a_pane_is_closed_only_by_tmux_itself_and_only_while_it_holds_the_expected_process() -> (
    None
):
    ran: list[list[str]] = []

    replies = [
        (0, "closed\n", ""),
        (0, "kept\n", ""),
        (1, "", "no server\n"),
        (0, "", ""),
        (1, "closed\n", "lost server\n"),
    ]

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        ran.append(list(argv))
        return subprocess.CompletedProcess(argv, *replies[len(ran) - 1])

    assert [terminal.close_pane("/run/tmux/fleet", "%7", 4242, run) for _ in replies] == [
        (True, ""),
        (False, ""),
        (None, "tmux on /run/tmux/fleet exited 1: no server"),
        (None, "tmux on /run/tmux/fleet exited 0: "),
        (None, "tmux on /run/tmux/fleet exited 1: lost server"),
    ]
    assert ran[0] == [
        "tmux",
        "-S",
        "/run/tmux/fleet",
        "if-shell",
        "-t",
        "%7",
        "-F",
        "#{==:#{pane_pid},4242}",
        "display-message -p closed ; kill-pane -t %7",
        "display-message -p kept",
    ]

    def slow(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 10)

    assert terminal.close_pane("/run/tmux/fleet", "%7", 4242, slow) == (
        None,
        "tmux on /run/tmux/fleet did not answer",
    )


def test_an_agent_counts_as_attached_only_when_tmux_shows_a_client_on_its_bound_pane() -> None:
    bound = {
        "alder": ALDER_BOUND,
        "birch": Binding("codex", "s2", Target(MAIN, "birch", "%2"), 200, STARTED),
        "cedar": Binding("pi", "s3", None, 3, None),
    }
    listing = Answers(main="%1 2\n%2 0\n%3 1\nnot a pane line\n")
    assert terminal.attached_agents(bound, listing) == frozenset({"alder"})
    assert listing.calls == [
        ["tmux", "-S", MAIN, "list-panes", "-a", "-F", "#{pane_id} #{session_attached}"]
    ]
    listing.failing[MAIN] = (1, "no server")
    assert terminal.attached_agents(bound, listing) == frozenset()

    def silent(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        raise subprocess.TimeoutExpired(list(argv), 10)

    assert terminal.attached_agents(bound, silent) == frozenset()


def test_attached_reason_checks_recent_client_activity_and_fails_closed(tmp_path: Path) -> None:
    db = tmp_path / "bellhop.sqlite"
    now = 1_800_000_000
    clock = lambda: float(now)  # noqa: E731
    assert "bindings unavailable" in (terminal.attached_reason(db, "alder", "s1", now=clock) or "")

    store(
        db,
        ("alder", "claude", "s1", "live", f"-S {MAIN} alder:%1", 100, None, STARTED),
        ("birch", "codex", "s2", "live", f"-S {MAIN} birch:%2", 200, None, STARTED),
        ("cedar", "pi", "s3", "live", None, 300, None, STARTED),
        ("dusk", "pi", "s4", "live", "bad target", 400, None, STARTED),
    )

    def tmux(
        panes_out: str, clients_out: str, *, panes_rc: int = 0, clients_rc: int = 0
    ) -> terminal.Run:
        def run(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
            assert list(argv[:3]) == ["tmux", "-S", MAIN]
            if argv[3] == "list-panes":
                return subprocess.CompletedProcess(list(argv), panes_rc, panes_out, "")
            assert argv[3] == "list-clients"
            return subprocess.CompletedProcess(list(argv), clients_rc, clients_out, "")

        return run

    # No client attached -> allowed to restart.
    no_clients = tmux("%1 $1\n%2 $2\n", "")
    assert terminal.attached_reason(db, "alder", "s1", no_clients, now=clock) is None
    assert terminal.attached_reason(db, "cedar", "s3", no_clients, now=clock) is None

    # Attached with old input (> 60 minutes) -> allowed to restart; fresh input -> terminal in use.
    old = now - terminal.TERMINAL_ACTIVE_SECONDS - 1
    fresh = now - 300
    boundary = now - terminal.TERMINAL_ACTIVE_SECONDS
    old_and_fresh = tmux("%1 $1\n%2 $2\n", f"$1 {old}\n$2 {fresh}\n")
    assert terminal.attached_reason(db, "alder", "s1", old_and_fresh, now=clock) is None
    assert (
        terminal.attached_reason(db, "birch", "s2", old_and_fresh, now=clock) == "terminal in use"
    )

    # Exact 60-minute boundary still counts as in use; client on unrelated session does not.
    at_boundary = tmux("%1 $1\n%2 $2\n", f"$1 {boundary}\n$9 {now}\n")
    assert terminal.attached_reason(db, "alder", "s1", at_boundary, now=clock) == "terminal in use"
    assert terminal.attached_reason(db, "birch", "s2", at_boundary, now=clock) is None

    # Two clients on the same session or linked/grouped sessions: one old, one fresh -> in use.
    two_clients = tmux("%1 $1\n%2 $2\n%2 $3\n", f"$1 {old}\n$1 {fresh}\n$2 {old}\n$3 {fresh}\n")
    assert terminal.attached_reason(db, "alder", "s1", two_clients, now=clock) == "terminal in use"
    assert terminal.attached_reason(db, "birch", "s2", two_clients, now=clock) == "terminal in use"

    # Binding / target errors fail closed.
    assert "unrecognized tmux target" in (
        terminal.attached_reason(db, "dusk", "s4", no_clients, now=clock) or ""
    )
    assert "live binding not found" in (
        terminal.attached_reason(db, "missing", "s1", no_clients, now=clock) or ""
    )
    assert "binding session changed" in (
        terminal.attached_reason(db, "birch", "other", no_clients, now=clock) or ""
    )

    # Missing pane, malformed output, non-zero exit, and timeouts all fail closed.
    assert "tmux pane not listed" in (
        terminal.attached_reason(db, "birch", "s2", tmux("%1 $1\n", ""), now=clock) or ""
    )
    assert "listed panes in an unexpected form" in (
        terminal.attached_reason(db, "birch", "s2", tmux("bad line\n", ""), now=clock) or ""
    )
    assert "listed clients in an unexpected form" in (
        terminal.attached_reason(db, "birch", "s2", tmux("%2 $2\n", "$2 not-a-number\n"), now=clock)
        or ""
    )
    assert "exited 1" in (
        terminal.attached_reason(db, "birch", "s2", tmux("%2 $2\n", "", clients_rc=1), now=clock)
        or ""
    )
    assert "exited 1" in (
        terminal.attached_reason(db, "birch", "s2", tmux("", "", panes_rc=1), now=clock) or ""
    )

    def timed_out(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        raise subprocess.TimeoutExpired(list(argv), 10)

    assert "timed out" in (terminal.attached_reason(db, "birch", "s2", timed_out, now=clock) or "")


def routing(root: Path, **projects: str) -> Path:
    path = root / "tasks.toml"
    path.write_text(
        'list_command = ["/bin/true"]\narea_field = "area"\n'
        'triage_recipient = "birch"\nallowed_tags = []\n[recipients]\n'
        + "".join(f"{project} = {agent!r}\n" for project, agent in projects.items())
    )
    return path


def test_attach_a_project_name_attaches_as_its_agent_and_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    routing(tmp_path, widgets="alder")
    monkeypatch.setattr(terminal, "command", Answers(main="%1 90 $4 alder\n"))
    main(["attach", "widgets", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "$4"]]
    assert capsys.readouterr().err == (
        "slimemold attach: project 'widgets' goes to agent 'alder'\n"
    )


def test_attach_takes_the_agent_name_over_a_project_of_the_same_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    routing(tmp_path, alder="birch")
    monkeypatch.setattr(terminal, "command", Answers(main="%1 90 $4 alder\n"))
    main(["attach", "alder", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "$4"]]
    assert capsys.readouterr().err == ""


def test_attach_takes_a_running_session_named_like_a_project_over_the_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    callboard_store(tmp_path, ("widgets", "agent", "s3", None, None))
    routing(tmp_path, widgets="alder")
    monkeypatch.setattr(
        terminal,
        "command",
        Answers(envelope(native()), main="%1 90 $4 alder\n", other="%7 190 $8 local-project\n"),
    )
    main(["attach", "widgets", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "$8"]]
    assert capsys.readouterr().err == ""


def test_attach_a_project_name_finds_the_agent_though_the_roster_knows_the_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    callboard_store(tmp_path, ("widgets", "agent", "s9", None, None))
    routing(tmp_path, widgets="alder")
    answers = Answers(
        envelope(native()), main="%1 90 $4 alder\n", other="%7 190 $8 local-project\n"
    )
    monkeypatch.setattr(terminal, "command", answers)
    main(["attach", "widgets", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "$4"]]
    assert capsys.readouterr().err == (
        "slimemold attach: project 'widgets' goes to agent 'alder'\n"
    )
    assert [call[0] for call in answers.calls] == ["hooklinesinker", "tmux"]


def test_attach_an_unknown_name_names_its_three_closest_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    routing(tmp_path, widgets="alder", widgy="birch", widgit="alder", widgery="birch")
    monkeypatch.setattr(terminal, "command", Answers(main="%1 90 $4 alder\n"))
    assert main(["attach", "widgat", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: no session is named 'widgat'; close names: widgit, widgets, widgy\n"
    )
    assert attached == []


def test_attach_a_project_whose_agent_is_not_configured_names_the_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    routing(tmp_path, ghostly="nobody")
    monkeypatch.setattr(terminal, "command", Answers(main="%1 90 $4 alder\n"))
    assert main(["attach", "ghostly", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: project 'ghostly' goes to agent 'nobody', "
        "which is not a configured agent\n"
    )
    assert attached == []


def test_attach_an_unknown_name_says_the_routing_is_unreadable_when_it_is(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    (tmp_path / "tasks.toml").write_text("not [toml\n")
    monkeypatch.setattr(terminal, "command", Answers(main="%1 90 $4 alder\n"))
    assert main(["attach", "aldr", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        f"slimemold attach: no session is named 'aldr'; close names: alder{ROUTING_UNREADABLE}\n"
    )
    assert attached == []


def test_attach_an_unknown_name_without_a_routing_file_says_only_close_agent_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    monkeypatch.setattr(terminal, "command", Answers(main="%1 90 $4 alder\n"))
    assert main(["attach", "alde", "--config", str(config)]) == 1
    assert capsys.readouterr().err == (
        "slimemold attach: no session is named 'alde'; close names: alder\n"
    )
    assert attached == []


def test_attach_a_known_agent_works_without_a_routing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    monkeypatch.setattr(terminal, "command", Answers(main="%1 90 $4 alder\n"))
    main(["attach", "alder", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "$4"]]
    assert capsys.readouterr().err == ""


def test_earlier_sessions_live_session_keys_stops_on_store_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "state/bellhop/bellhop.sqlite"
    db_path.parent.mkdir(parents=True)
    store(db_path, ALDER_LIVE)
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    real_version = leftover_sessions.store_version
    calls = 0

    def changed(path: Path) -> leftover_sessions.StoreVersion:
        nonlocal calls
        calls += 1
        db, wal, journal = real_version(path)
        return (db._replace(size=db.size + 1), wal, journal)

    monkeypatch.setattr(terminal, "store_version", changed)
    with pytest.raises(
        attach_start.Stop,
        match="Bellhop's bindings could not be read to check earlier sessions",
    ):
        earlier_sessions.live_session_keys({}, env)
    assert calls == 1


def test_session_capture_require_still_ended_refuses_on_store_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "state/bellhop/bellhop.sqlite"
    db_path.parent.mkdir(parents=True)
    store(db_path, ALDER_LIVE)
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    real_version = leftover_sessions.store_version
    calls = 0

    def changed(path: Path) -> leftover_sessions.StoreVersion:
        nonlocal calls
        calls += 1
        db, wal, journal = real_version(path)
        return (db._replace(size=db.size + 1), wal, journal)

    monkeypatch.setattr(session_capture, "processes", dict)
    monkeypatch.setattr(terminal, "store_version", changed)
    ended = session_capture.Ended("sid-1", tmp_path, frozenset())
    with pytest.raises(session_capture.Refused) as exc_info:
        session_capture.require_still_ended(ended, env, "pi")
    assert exc_info.value.reason is session_capture.Reason.SESSION_CHANGED
    assert calls == 1
