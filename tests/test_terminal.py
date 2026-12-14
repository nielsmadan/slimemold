import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest

from slimemold import terminal
from slimemold.cli import main
from slimemold.layout import Agent
from slimemold.terminal import (
    Binding,
    Row,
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
NOW = 1_800_000_000
MAIN, OTHER = "/tmp/tmux-main", "/tmp/tmux-other"  # noqa: S108
PLACE = Target(MAIN, "alder", "%1")
BOUND = {"alder": Binding("claude", "s1", PLACE)}
OPEN = {MAIN: frozenset({("%1", "alder")})}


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
        self.panes = {MAIN: panes.get("main", ""), OTHER: panes.get("other", "")}
        self.failing: dict[str, tuple[int, str]] = {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        self.calls.append(list(argv))
        if argv[0] == "hooklinesinker":
            return subprocess.CompletedProcess(list(argv), 0, self.states, "")
        code, error = self.failing.get(argv[2], (0, ""))
        return subprocess.CompletedProcess(list(argv), code, self.panes[argv[2]], error)


def test_a_bound_target_names_its_socket_session_and_pane() -> None:
    assert target(f"-S {MAIN} alder-2:%14") == Target(MAIN, "alder-2", "%14")
    for odd in (None, "alder:%1", "-S relative alder:%1", f"-S {MAIN} alder", f"-S {MAIN} 'a"):
        assert target(odd) is None


def test_a_session_shows_what_is_reported_for_its_bound_conversation() -> None:
    reported, _ = decoded(envelope(record("claude", "s1", phase="working")))
    (found,) = rows([ALDER], BOUND, reported, OPEN)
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
        "birch": Binding("codex", "s2", None),
        "cedar": Binding("pi", None, Target(MAIN, "cedar", "%3")),
    }
    found = rows([CEDAR, BIRCH, ALDER], bound, reported, {MAIN: frozenset({("%3", "cedar")})})
    assert [(item.name, item.state, item.session_id, item.attachable) for item in found] == [
        ("alder", "not running", None, False),
        ("birch", "idle", "s2", False),
        ("cedar", "unknown", None, True),
    ]


def test_bindings_that_could_not_be_read_leave_every_row_unknown() -> None:
    found = rows([ALDER, BIRCH], None, {}, {})
    assert [(item.state, item.attachable) for item in found] == [("unknown", None)] * 2


def test_a_bound_session_nothing_reports_is_unknown() -> None:
    (found,) = rows([ALDER], BOUND, {}, OPEN)
    assert (found.state, found.session_id, found.attachable) == ("unknown", "s1", True)


def test_the_same_session_id_under_another_harness_is_another_session() -> None:
    reported, _ = decoded(envelope(record("codex", "s1", phase="working")))
    (found,) = rows([ALDER], BOUND, reported, OPEN)
    assert found.state == "unknown"


def test_two_terminals_on_one_session_are_told_apart_by_the_bound_pane() -> None:
    elsewhere = record("claude", "s1", phase="working", tmux={"pane": "%9"})
    here = record("claude", "s1", phase="blocked", tmux={"pane": "%1"})
    reported, _ = decoded(envelope(elsewhere, here))
    assert rows([ALDER], BOUND, reported, OPEN)[0].state == "blocked"
    neither, _ = decoded(envelope(elsewhere, record("claude", "s1", tmux={"pane": "%8"})))
    assert rows([ALDER], BOUND, neither, OPEN)[0].state == "unknown"


@pytest.mark.parametrize(
    ("panes", "reach"),
    [
        (OPEN, True),
        ({MAIN: frozenset({("%1", "other"), ("%2", "alder")})}, False),
        ({MAIN: frozenset()}, False),
        ({MAIN: None}, None),
        ({OTHER: frozenset({("%1", "alder")})}, None),
    ],
)
def test_a_session_can_be_attached_to_when_its_bound_pane_is_in_its_bound_session(
    panes: terminal.Panes, reach: bool | None
) -> None:
    assert rows([ALDER], BOUND, {}, panes)[0].attachable is reach


@pytest.mark.parametrize("percent", ["41", True, 41.5, None])
def test_a_context_figure_that_is_not_a_whole_number_is_left_out(percent: object) -> None:
    activity = {"subagents": 0, "turns": 3, "contextPercent": percent}
    reported, _ = decoded(envelope(record("claude", "s1", activity=activity)))
    (found,) = rows([ALDER], BOUND, reported, OPEN)
    assert (found.state, found.context_percent) == ("idle", None)


@pytest.mark.parametrize(
    ("printed", "problem"),
    [
        ("not json", "the session reporter did not print JSON"),
        (
            json.dumps({"protocol": 2, "sessions": []}),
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
        {"protocol": 1, "agent": "claude", "session": {}},
        "text",
        problems=["a hook is missing", {"code": "stale", "message": "a record is stale"}, {"n": 1}],
    )
    reported, problems = decoded(printed)
    assert list(reported) == [("claude", "s1")]
    assert problems == ["a hook is missing", "a record is stale", '{"n": 1}']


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


def test_each_bound_socket_is_asked_once_and_a_stopped_server_has_no_panes() -> None:
    bound = {
        "alder": Binding("claude", "s1", PLACE),
        "birch": Binding("codex", "s2", Target(MAIN, "birch", "%2")),
        "cedar": Binding("pi", "s3", Target(OTHER, "cedar", "%1")),
    }
    run = Answers(main="%1 alder\n%2 birch one\n")
    run.failing[OTHER] = (1, f"no server running on {OTHER}")
    panes, problems = tmux_panes(bound, run)
    assert panes == {MAIN: frozenset({("%1", "alder"), ("%2", "birch one")}), OTHER: frozenset()}
    assert problems == []
    assert [call[2] for call in run.calls] == [MAIN, OTHER]
    run.failing[OTHER] = (1, "lost server")
    assert tmux_panes(bound, run) == (
        {MAIN: panes[MAIN], OTHER: None},
        [f"tmux on {OTHER} exited 1"],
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
        "SESSION  HARNESS  STATE                    SINCE  CONTEXT  TMUX  TITLE",
        "alder    claude   working                  1m     41%      yes   Fix the title",
        "birch    codex    idle (rate_limit_error)  3h              ?",
        "cedar    pi       not running",
    ]


def store(path: Path, *bindings: tuple[str, str, str | None, str, str | None]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute(
            "CREATE TABLE bindings (agent TEXT, harness TEXT, session_id TEXT, state TEXT, tmux_target TEXT)"
        )
        db.executemany("INSERT INTO bindings VALUES (?, ?, ?, ?, ?)", bindings)
    path.chmod(0o600)
    return path


def sidecars(path: Path) -> list[str]:
    return sorted(item.name for item in path.parent.iterdir())


def test_reading_a_quiet_store_leaves_no_files_beside_it(tmp_path: Path) -> None:
    path = store(
        tmp_path / "bellhop.sqlite", ("alder", "claude", "s1", "live", f"-S {MAIN} alder:%1")
    )
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode = WAL")
    before = sidecars(path)
    assert bound_sessions(path) == BOUND
    assert sidecars(path) == before == ["bellhop.sqlite"]


def test_a_change_that_is_only_in_the_write_ahead_log_is_read(tmp_path: Path) -> None:
    path = store(tmp_path / "bellhop.sqlite")
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute(
            "INSERT INTO bindings VALUES ('alder', 'claude', 's1', 'live', ?)",
            (f"-S {MAIN} alder:%1",),
        )
        writer.commit()
        before = {name: (path.parent / name).stat().st_size for name in sidecars(path)}
        assert before["bellhop.sqlite-wal"] > 0
        assert bound_sessions(path) == BOUND
        assert {name: (path.parent / name).stat().st_size for name in sidecars(path)} == before


def test_only_live_bindings_count_and_one_without_a_session_is_kept(tmp_path: Path) -> None:
    path = store(
        tmp_path / "bellhop.sqlite",
        ("alder", "claude", None, "live", f"-S {MAIN} alder:%1"),
        ("birch", "codex", "old", "failed", None),
    )
    assert bound_sessions(path) == {"alder": Binding("claude", None, PLACE)}


def fleet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *bindings: tuple[str, str, str | None, str, str | None],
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
    return config


ALDER_LIVE = ("alder", "claude", "s1", "live", f"-S {MAIN} alder:%1")
BIRCH_LIVE = ("birch", "codex", "s2", "live", f"-S {MAIN} birch:%2")


def test_sessions_prints_one_document_for_the_configured_fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, ("birch", "codex", "old", "failed", None))
    states = envelope(record("claude", "s1", phase="working"), problems=["a hook is\nmissing"])
    monkeypatch.setattr(terminal, "command", Answers(states, main="%1 alder\n"))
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


def test_sessions_says_unknown_when_bindings_or_tmux_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    run = Answers(envelope(record("claude", "s1")))
    run.failing[MAIN] = (1, "lost server")
    monkeypatch.setattr(terminal, "command", run)
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [(s["state"], s["attachable"]) for s in document["sessions"]] == [
        ("idle", None),
        ("not running", False),
    ]
    assert document["problems"] == [f"tmux on {MAIN} exited 1"]
    (tmp_path / "state/bellhop/bellhop.sqlite").unlink()
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [(s["state"], s["attachable"]) for s in document["sessions"]] == [("unknown", None)] * 2
    assert document["problems"][0].startswith("bindings unavailable: ")


def test_sessions_fails_plainly_without_a_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["sessions", "--config", str(tmp_path / "missing.toml")]) == 1
    assert capsys.readouterr().err.startswith("slimemold sessions: ")


@pytest.fixture
def attached(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    called: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda file, argv: called.append([file, *argv]))
    return called


def test_attach_opens_the_session_the_binding_names_not_one_that_shares_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: list[list[str]]
) -> None:
    renamed = ("alder", "claude", "s1", "live", f"-S {MAIN} alder-2:%7")
    config = fleet(tmp_path, monkeypatch, renamed)
    run = Answers(main="%1 alder\n%7 alder-2\n")
    monkeypatch.setattr(terminal, "command", run)
    main(["attach", "alder", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "=alder-2"]]
    assert all(call[0] == "tmux" for call in run.calls)


def test_attach_uses_the_bound_socket_when_another_server_has_the_same_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: list[list[str]]
) -> None:
    elsewhere = ("alder", "claude", "s1", "live", f"-S {OTHER} alder:%1")
    config = fleet(tmp_path, monkeypatch, elsewhere)
    monkeypatch.setattr(terminal, "command", Answers(main="%1 alder\n", other="%1 alder\n"))
    main(["attach", "alder", "--config", str(config)])
    assert attached == [["tmux", "tmux", "-S", OTHER, "attach-session", "-t", "=alder"]]


@pytest.mark.parametrize(
    "case",
    [
        ("birch", "%1 alder\n", 0, "birch has no tmux session"),
        ("alder", "%1 someone-else\n", 0, "alder has no tmux session"),
        ("1", "%1 alder\n", 0, "no session is named '1'"),
        ("alder", "", 1, "cannot tell whether alder has a tmux session"),
    ],
)
def test_attach_refuses_a_name_it_cannot_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
    case: tuple[str, str, int, str],
) -> None:
    name, panes, code, message = case
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    run = Answers(main=panes)
    run.failing[MAIN] = (code, "lost server")
    monkeypatch.setattr(terminal, "command", run)
    assert main(["attach", name, "--config", str(config)]) == 1
    assert capsys.readouterr().err.splitlines()[0] == f"slimemold attach: {message}"
    assert attached == []


def menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str | type[BaseException]
) -> Path:
    two = Agent("2", "codex", "model-b", "high", None, "prompt")
    numbered = ("2", "codex", "s2", "live", f"-S {MAIN} 2:%2")
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE, numbered, agents=(two, ALDER))
    monkeypatch.setattr(terminal, "command", Answers(envelope(), main="%1 alder\n%2 2\n"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def typed(prompt: str) -> str:
        if isinstance(answer, str):
            return answer
        raise answer

    monkeypatch.setattr("builtins.input", typed)
    return config


def test_the_menu_takes_the_number_shown_even_when_a_session_is_named_like_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attached: list[list[str]],
) -> None:
    config = menu(tmp_path, monkeypatch, "2")
    main(["attach", "--config", str(config)])
    shown = capsys.readouterr().out.splitlines()
    assert [line.split()[:2] for line in shown[1:]] == [["1", "2"], ["2", "alder"]]
    assert attached == [["tmux", "tmux", "-S", MAIN, "attach-session", "-t", "=alder"]]


@pytest.mark.parametrize("answer", ["0", "3", "alder", "²", "", EOFError, KeyboardInterrupt])
def test_the_menu_refuses_anything_but_a_number_on_the_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attached: list[list[str]],
    answer: str | type[BaseException],
) -> None:
    config = menu(tmp_path, monkeypatch, answer)
    assert main(["attach", "--config", str(config)]) == 1
    assert attached == []


def test_attach_without_a_name_needs_a_terminal_and_something_to_attach_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    monkeypatch.setattr(terminal, "command", Answers(envelope(), main="%1 alder\n"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: name a session, or run it in a terminal\n"
    monkeypatch.setattr(terminal, "command", Answers(envelope()))
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: no session has a tmux session\n"


def test_attach_says_so_when_tmux_cannot_be_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch, ALDER_LIVE)
    monkeypatch.setattr(terminal, "command", Answers(main="%1 alder\n"))

    def missing(file: str, argv: Sequence[str]) -> None:
        raise FileNotFoundError("tmux")

    monkeypatch.setattr(os, "execvp", missing)
    assert main(["attach", "alder", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: tmux did not start: tmux\n"
