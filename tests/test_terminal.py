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
from slimemold.terminal import Row, decoded, reported_sessions, rows, table, tmux_sessions

ALDER = Agent("alder", "claude", "model-a", "high", None, "prompt")
BIRCH = Agent("birch", "codex", "model-b", "high", None, "prompt")
CEDAR = Agent("cedar", "pi", "model-c", "high", None, "prompt")
NOW = 1_800_000_000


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


def envelope(*records: object, problems: Sequence[str] = ()) -> str:
    return json.dumps({"protocol": 1, "sessions": list(records), "problems": list(problems)})


def answering(states: str, tmux: str = "", code: int = 0) -> terminal.Run:
    def run(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        printed = states if argv[0] == "hooklinesinker" else tmux
        return subprocess.CompletedProcess(list(argv), code, printed, "")

    return run


def test_a_session_shows_what_is_reported_for_its_bound_conversation() -> None:
    reported, _ = decoded(envelope(record("claude", "s1", phase="working")))
    (found,) = rows([ALDER], {"alder": [("claude", "s1")]}, reported, frozenset({"alder"}))
    assert found == Row(
        "alder",
        "claude",
        "working",
        True,
        "s1",
        "2027-01-15T08:00:00Z",
        "Fix the title",
        "model-a",
        None,
        None,
        41,
    )


def test_each_agent_gets_a_row_whatever_is_known_about_it() -> None:
    reported, _ = decoded(envelope(record("codex", "s2"), record("claude", "other")))
    bound = {"birch": [("codex", "s2")], "cedar": [("pi", "s3"), ("pi", "s4")], "alder": []}
    found = rows(
        [CEDAR, BIRCH, ALDER, Agent("elm", "claude", "m", "high", None, "p")],
        bound,
        reported,
        frozenset(),
    )
    assert [(item.name, item.state, item.session_id) for item in found] == [
        ("alder", "not running", None),
        ("birch", "idle", "s2"),
        ("cedar", "ambiguous", None),
        ("elm", "not running", None),
    ]


def test_a_bound_session_nothing_reports_is_unknown() -> None:
    (found,) = rows([ALDER], {"alder": [("claude", "s1")]}, {}, frozenset())
    assert (found.state, found.session_id, found.attachable) == ("unknown", "s1", False)


@pytest.mark.parametrize("percent", ["41", True, 41.5, None])
def test_a_context_figure_that_is_not_a_whole_number_is_left_out(percent: object) -> None:
    activity = {"subagents": 0, "turns": 3, "contextPercent": percent}
    reported, _ = decoded(envelope(record("claude", "s1", activity=activity)))
    (found,) = rows([ALDER], {"alder": [("claude", "s1")]}, reported, frozenset())
    assert (found.state, found.context_percent) == ("idle", None)


def test_the_same_session_id_under_another_harness_is_another_session() -> None:
    reported, _ = decoded(envelope(record("codex", "s1", phase="working")))
    (found,) = rows([ALDER], {"alder": [("claude", "s1")]}, reported, frozenset())
    assert found.state == "unknown"


@pytest.mark.parametrize(
    ("printed", "problem"),
    [
        ("not json", "the session reporter did not print JSON"),
        (
            json.dumps({"protocol": 2, "sessions": []}),
            "the session reporter does not speak protocol 1",
        ),
        (json.dumps([]), "the session reporter does not speak protocol 1"),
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
        problems=["a hook is missing"],
    )
    reported, problems = decoded(printed)
    assert list(reported) == [("claude", "s1")]
    assert problems == ["a hook is missing"]


def test_a_reporter_that_fails_or_is_missing_is_reported_not_raised() -> None:
    found, problems = reported_sessions(answering(envelope(record("claude", "s1")), code=1))
    assert list(found) == [("claude", "s1")]
    assert problems == ["the session reporter exited 1"]

    def missing(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        raise FileNotFoundError("hooklinesinker")

    assert reported_sessions(missing) == ({}, ["session states unavailable: hooklinesinker"])
    assert tmux_sessions(missing) == frozenset()


def test_tmux_sessions_are_read_by_name_and_a_stopped_server_has_none() -> None:
    assert tmux_sessions(answering("", "alder\nbirch\n")) == frozenset({"alder", "birch"})
    assert tmux_sessions(answering("", "no server running", code=1)) == frozenset()


def test_the_table_lines_up_and_says_how_long_ago_each_state_was_seen() -> None:
    listed = [
        Row(
            "alder",
            "claude",
            "working",
            True,
            "s1",
            "2027-01-15T07:58:20Z",
            "Fix the title",
            context_percent=41,
        ),
        Row(
            "birch",
            "codex",
            "idle",
            False,
            "s2",
            "2027-01-15T05:00:00Z",
            problem="rate_limit_error",
        ),
        Row("cedar", "pi", "not running", False),
    ]
    assert table(listed, NOW) == [
        "SESSION  HARNESS  STATE                    SINCE  CONTEXT  TMUX  TITLE",
        "alder    claude   working                  1m     41%      yes   Fix the title",
        "birch    codex    idle (rate_limit_error)  3h",
        "cedar    pi       not running",
    ]


def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    agents = tmp_path / "agents"
    for agent in (ALDER, BIRCH):
        folder = agents / agent.name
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
    store = tmp_path / "state/bellhop/bellhop.sqlite"
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        db.execute("CREATE TABLE bindings (agent TEXT, harness TEXT, session_id TEXT, state TEXT)")
        db.executemany(
            "INSERT INTO bindings VALUES (?, ?, ?, ?)",
            [("alder", "claude", "s1", "live"), ("birch", "codex", "old", "ended")],
        )
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return config


def test_sessions_prints_one_document_for_the_configured_fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch)
    states = envelope(record("claude", "s1", phase="working"), problems=["a hook is missing"])
    monkeypatch.setattr(terminal, "command", answering(states, "alder\n"))
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["schema_version"] == 1
    assert document["problems"] == ["a hook is missing"]
    assert [(s["name"], s["state"], s["attachable"]) for s in document["sessions"]] == [
        ("alder", "working", True),
        ("birch", "not running", False),
    ]
    assert main(["sessions", "--config", str(config)]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines()[1].split()[:3] == ["alder", "claude", "working"]
    assert printed.err == "problem: a hook is missing\n"


def test_sessions_still_lists_the_fleet_when_bindings_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch)
    (tmp_path / "state/bellhop/bellhop.sqlite").unlink()
    monkeypatch.setattr(terminal, "command", answering(envelope()))
    assert main(["sessions", "--config", str(config), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [s["state"] for s in document["sessions"]] == ["not running", "not running"]
    assert document["problems"][0].startswith("bindings unavailable: ")


def test_sessions_fails_plainly_without_a_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["sessions", "--config", str(tmp_path / "missing.toml")]) == 1
    assert capsys.readouterr().err.startswith("slimemold sessions: ")


def test_attach_replaces_itself_with_tmux_on_the_exact_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch)
    monkeypatch.setattr(terminal, "command", answering(envelope(), "alder\nalder-2\n"))
    called: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(os, "execvp", lambda file, argv: called.append((file, argv)))
    main(["attach", "alder", "--config", str(config)])
    assert called == [("tmux", ["tmux", "attach-session", "-t", "=alder"])]
    assert main(["attach", "birch", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: no tmux session for 'birch'\n"
    assert len(called) == 1


def test_attach_without_a_name_picks_from_a_numbered_menu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch)
    monkeypatch.setattr(terminal, "command", answering(envelope(), "alder\nbirch\n"))
    called: list[list[str]] = []
    monkeypatch.setattr(os, "execvp", lambda file, argv: called.append(argv))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "2")
    main(["attach", "--config", str(config)])
    assert called == [["tmux", "attach-session", "-t", "=birch"]]
    menu = capsys.readouterr().out.splitlines()
    assert [line.split()[:2] for line in menu[1:]] == [["1", "alder"], ["2", "birch"]]


def test_attach_without_a_name_needs_a_terminal_and_something_to_attach_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = fleet(tmp_path, monkeypatch)
    monkeypatch.setattr(terminal, "command", answering(envelope(), "alder\n"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: name a session, or run it in a terminal\n"
    monkeypatch.setattr(terminal, "command", answering(envelope(), ""))
    assert main(["attach", "--config", str(config)]) == 1
    assert capsys.readouterr().err == "slimemold attach: no session has a tmux session\n"
