import json
import os
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold.cli import main
from slimemold.config import service_policy
from slimemold.fleet_cycle import cycle
from slimemold.fleet_cycle.cycle import (
    Session,
    Tree,
    lines,
    picture,
    repositories,
    split_tree,
    trees,
)
from slimemold.runtime.layout import Agent
from slimemold.runtime.self_exit import Process
from slimemold.sessions import terminal
from slimemold.sessions.terminal import Binding

CLEAR = {"status": "ok", "issues": [], "findings": []}
SID = "5ebaba65-7677-47bd-b87e-b3c959cf800d"
ALDER = Session("alder", "claude", SID)
BIRCH = Session("birch", "codex", None)
BOUND = {
    "birch": Binding("codex", None, None, None, None),
    "alder": Binding("claude", SID, None, None, None),
}


@pytest.fixture(autouse=True)
def own_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def git(*argv: str, cwd: Path) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


@pytest.fixture
def project(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    clone = work / "project"
    git("clone", "-q", str(remote), str(clone), cwd=tmp_path)
    (clone / "a.txt").write_text("a\n")
    git("add", "a.txt", cwd=clone)
    git("commit", "-q", "-m", "first", cwd=clone)
    git("push", "-q", "origin", "HEAD:main", cwd=clone)
    return clone


def by_name(found: list[Tree]) -> dict[str, tuple[str | None, int, int]]:
    return {Path(item.path).name: (item.branch, item.changed, item.unpushed) for item in found}


def test_each_worktree_says_what_is_changed_and_what_is_on_no_remote(project: Path) -> None:
    work = project.parent
    git("worktree", "add", "-q", str(work / "pushed"), "-b", "pushed", cwd=project)
    (work / "pushed" / "b.txt").write_text("b\n")
    git("add", "b.txt", cwd=work / "pushed")
    git("commit", "-q", "-m", "second", cwd=work / "pushed")
    git("push", "-q", "origin", "pushed", cwd=work / "pushed")
    git("worktree", "add", "-q", str(work / "local"), "-b", "local", cwd=project)
    for name in ("c.txt", "d.txt"):
        (work / "local" / name).write_text("c\n")
        git("add", name, cwd=work / "local")
        git("commit", "-q", "-m", name, cwd=work / "local")
    (work / "local" / "untracked.txt").write_text("new\n")
    (work / "local" / "c.txt").write_text("changed\n")
    git("worktree", "add", "-q", "--detach", str(work / "loose"), cwd=project)

    found, problems = trees(project, cycle.git)
    assert problems == []
    assert by_name(found) == {
        "project": ("main", 0, 0),
        "pushed": ("pushed", 0, 0),
        "local": ("local", 2, 2),
        "loose": (None, 0, 0),
    }
    assert [Path(item.path).name for item in cycle.unsaved(found)] == ["local"]


def test_repositories_are_the_given_places_and_the_checkouts_directly_inside_them(
    project: Path,
) -> None:
    work = project.parent
    (work / "notes").mkdir()
    (work / "file.txt").write_text("not a directory\n")
    assert repositories([work, work]) == ([project.resolve()], [])
    assert repositories([project]) == ([project.resolve()], [])
    inner = project / "inner"
    git("init", "-q", "-b", "main", str(inner), cwd=project)
    assert repositories([project, work]) == ([project.resolve(), inner.resolve()], [])
    found, problems = repositories([work / "missing", work / "file.txt", work])
    assert found == [project.resolve()]
    assert problems == [
        f"{work / 'missing'}: No such file or directory",
        f"{work / 'file.txt'}: Not a directory",
    ]


def test_untracked_files_count_even_when_git_is_told_to_hide_them(project: Path) -> None:
    git("config", "status.showUntrackedFiles", "no", cwd=project)
    (project / "new.txt").write_text("new\n")
    found, problems = trees(project, cycle.git)
    assert (by_name(found), problems) == ({"project": ("main", 1, 0)}, [])


def test_a_place_git_cannot_read_is_a_problem_and_not_a_clean_answer(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert trees(plain, cycle.git) == ([], [f"{plain}: git could not list its worktrees"])

    def stuck(argv: object) -> "subprocess.CompletedProcess[str]":
        raise subprocess.TimeoutExpired("git", 10)

    found, problems = trees(plain, stuck)
    assert found == [] and len(problems) == 1 and problems[0].startswith(f"{plain}: ")
    assert split_tree(plain, plain, cycle.git) == ([], [f"{plain}: git could not read it"])


def test_a_repository_kept_apart_from_its_files_is_checked_too(tmp_path: Path) -> None:
    files, kept = tmp_path / "files", tmp_path / "kept.git"
    files.mkdir()
    git("init", "-q", "-b", "main", f"--separate-git-dir={kept}", str(files), cwd=tmp_path)
    (files / ".git").unlink()
    (files / "a.txt").write_text("a\n")
    found, problems = split_tree(kept, files, cycle.git)
    assert problems == [f"{files}: git could not read it"] and found == []
    apart = ("--git-dir", str(kept), "--work-tree", str(files))
    git(*apart, "add", "a.txt", cwd=tmp_path)
    git(*apart, "commit", "-q", "-m", "first", cwd=tmp_path)
    (files / "b.txt").write_text("b\n")
    assert split_tree(kept, files, cycle.git) == ([Tree(str(files), "main", 1, 1)], [])


def test_nothing_is_open_only_when_paused_down_saved_and_fully_read() -> None:
    quiet = picture([], True, CLEAR, [Tree("/w/clean", "main", 0, 0)], [])
    assert quiet["open"] == [] and quiet["worktrees"] == []
    assert quiet["unchecked"] == list(cycle.UNCHECKED)
    assert lines(quiet)[3:] == [
        "Nothing is open among what was checked.",
        "Not checked, look yourself:",
        *(f"  {point}" for point in cycle.UNCHECKED),
    ]
    assert picture([], False, CLEAR, [], [])["open"] == ["starts are not paused"]
    assert picture([], None, CLEAR, [], [])["open"] == ["starts are not paused"]
    busy = picture(
        [BIRCH, ALDER],
        True,
        {"status": "partial", "issues": ["launch_settling"], "findings": [{}, {}]},
        [Tree("/w/a", "a", 1, 0), Tree("/w/b", None, 0, 3)],
        ["/w/c: git could not read it"],
    )
    assert busy["open"] == [
        "sessions still bound: alder, birch",
        "leftover observation is partial",
        "leftover sessions reported: 2",
        "worktrees holding work that is on no remote: 2",
        "could not be read: 1",
    ]
    running: list[dict[str, object]] = busy["sessions"]  # type: ignore[assignment]
    assert [item["agent"] for item in running] == ["alder", "birch"]
    assert busy["leftovers"] == {"status": "partial", "issues": ["launch_settling"], "findings": 2}
    unavailable = {"status": "unavailable", "issues": ["observation_failed"], "findings": []}
    assert picture([], True, unavailable, [], [])["open"] == ["leftover observation is unavailable"]
    silent = {"status": "partial", "issues": [], "findings": []}
    assert picture([], True, silent, [], [])["open"] == ["leftover observation is partial"]
    settled = {"status": "ok", "issues": ["odd"], "findings": []}
    assert picture([], True, settled, [], [])["open"] == ["leftover observation is ok"]


def test_the_text_keeps_one_line_per_session_and_whole_paths() -> None:
    long = "/w/" + "x" * 80
    printed = lines(picture([BIRCH, ALDER], False, CLEAR, [Tree(long, None, 2, 1)], []))
    assert printed == [
        "Starts: not paused",
        "Sessions bound: 2",
        f"  alder  claude  {SID}",
        "  birch  codex  ?",
        "Worktrees with unsaved work: 1",
        f"  {long}  detached  2 changed, 1 commits on no remote",
        "Open:",
        "  starts are not paused",
        "  sessions still bound: alder, birch",
        "  worktrees holding work that is on no remote: 1",
        "Not checked, look yourself:",
        *(f"  {point}" for point in cycle.UNCHECKED),
    ]


def test_a_binding_whose_process_has_ended_is_named_apart_and_is_not_still_bound() -> None:
    stale = {"status": "partial", "issues": ["unmatched_live_binding", "odd"], "findings": []}
    left = picture([BIRCH, Session("alder", "claude", SID, ended=True)], True, stale, [], [])
    assert left["sessions"] == [{"agent": "birch", "harness": "codex", "session_id": None}]
    assert left["ended_sessions"] == [{"agent": "alder", "harness": "claude", "session_id": SID}]
    assert left["open"] == ["sessions still bound: birch", "leftover observation is partial"]
    assert lines(left)[:7] == [
        "Starts: paused",
        "Sessions bound: 1",
        "  birch  codex  ?",
        "Bindings whose process has ended: 1",
        f"  alder  claude  {SID}",
        "Leftover observation: partial (unmatched_live_binding, odd)",
        "Worktrees with unsaved work: 0",
    ]
    unavailable = {"status": "unavailable", "issues": [], "findings": []}
    assert lines(picture([], True, unavailable, [], []))[2] == "Leftover observation: unavailable"
    settled = {"status": "ok", "issues": ["odd"], "findings": []}
    assert lines(picture([], True, settled, [], []))[2] == "Leftover observation: ok (odd)"


@pytest.fixture
def fleet(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "agents" / "alder"
    folder.mkdir(parents=True)
    (folder / "AGENTS.md").write_text("You are an agent.\n")
    (folder / "agent.toml").write_text('harness = "claude"\nmodel = "m"\neffort = "high"\n')
    config = tmp_path / "config.toml"
    config.write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "bin"\n'
        'bellhop_config = "bellhop.toml"\ndefault_cwd = "work"\n[homes]\n'
    )

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(terminal, "bound_sessions", lambda store, *, retry=False: BOUND)
    monkeypatch.setattr(terminal, "processes", dict)
    monkeypatch.setattr(
        terminal,
        "command",
        lambda argv: subprocess.CompletedProcess(argv, 0, '{"protocol":1,"sessions":[]}', ""),
    )
    monkeypatch.setattr(cycle, "leftover_sessions", lambda *_: CLEAR)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: SimpleNamespace(decision="paused", reason="marker present"),
    )
    return config


def test_status_prints_one_document_for_the_fleet(
    fleet: Path, project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "new.txt").write_text("new\n")
    files, kept = tmp_path / "files", tmp_path / "kept.git"
    files.mkdir()
    git("init", "-q", "-b", "main", f"--separate-git-dir={kept}", str(files), cwd=tmp_path)
    (files / ".git").unlink()
    apart = ["--split-repo", str(kept), str(files)]
    assert main(["cycle", "status", "--json", "--config", str(fleet), *apart]) == 0
    printed = capsys.readouterr()
    assert printed.err == ""
    assert json.loads(printed.out) == {
        "schema_version": 1,
        "paused": True,
        "sessions": [
            {"agent": "alder", "harness": "claude", "session_id": SID},
            {"agent": "birch", "harness": "codex", "session_id": None},
        ],
        "ended_sessions": [],
        "unmanaged_sessions": [],
        "leftovers": {"status": "ok", "issues": [], "findings": 0},
        "worktrees": [
            {"path": str(project.resolve()), "branch": "main", "changed": 1, "unpushed": 0}
        ],
        "problems": [f"{files.resolve()}: git could not read it"],
        "unchecked": list(cycle.UNCHECKED),
        "open": [
            "sessions still bound: alder, birch",
            "worktrees holding work that is on no remote: 1",
            "could not be read: 1",
        ],
    }


def test_status_counts_a_verified_unmanaged_session_as_open_without_probing_tmux(
    fleet: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    began = datetime(2027, 1, 15, 7, tzinfo=UTC)
    monkeypatch.setattr(terminal, "processes", lambda: {200: Process(1, began, "agent")})

    def reporter(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        assert argv == ["hooklinesinker", "sessions", "--json"]
        data = {
            "protocol": 1,
            "sessions": [
                {
                    "protocol": 1,
                    "agent": "pi",
                    "running": True,
                    "remoteHost": None,
                    "session": {"id": "outside"},
                    "process": {"pid": 200, "startedAt": began.isoformat()},
                    "tmux": {"socket": "/srv/desk/socket", "pane": "%7", "sessionName": "desk"},
                }
            ],
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

    monkeypatch.setattr(terminal, "command", reporter)
    assert main(["cycle", "status", "--json", "--config", str(fleet)]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [item["agent"] for item in document["sessions"]] == ["alder", "birch"]
    assert document["unmanaged_sessions"] == [
        {"agent": "desk", "harness": "pi", "session_id": "outside"},
    ]
    assert document["open"] == [
        "sessions still bound: alder, birch",
        "unmanaged sessions still running: desk",
    ]
    assert main(["cycle", "status", "--config", str(fleet)]) == 0
    printed = capsys.readouterr()
    assert "Unmanaged sessions: 1\n  desk  pi  outside\n" in printed.out
    assert printed.err == ""


def test_status_keeps_independent_evidence_when_the_reporter_prints_invalid_bytes(
    fleet: Path, project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "new.txt").write_text("new\n")

    def bad_encoding(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        assert argv == ["hooklinesinker", "sessions", "--json"]
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(terminal, "command", bad_encoding)
    assert main(["cycle", "status", "--json", "--config", str(fleet)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert [item["agent"] for item in output["sessions"]] == ["alder", "birch"]
    assert output["worktrees"][0]["changed"] == 1
    assert output["problems"] == ["the session reporter's output could not be decoded"]
    assert "could not be read: 1" in output["open"]


def test_status_reports_what_it_could_not_read_and_still_answers(
    fleet: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_: object, **__: object) -> object:
        raise ValueError("unsupported Bellhop binding schema")

    def broken(*_: object) -> object:
        raise RuntimeError("no store")

    monkeypatch.setattr(terminal, "bound_sessions", down)
    monkeypatch.setattr(cycle, "leftover_sessions", broken)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: SimpleNamespace(decision="unavailable", reason="no policy"),
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    fleet.write_text(fleet.read_text().replace('default_cwd = "work"', 'default_cwd = "gone"'))
    assert main(["cycle", "status", "--config", str(fleet), "--repo", str(plain)]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "Starts: unknown",
        "Sessions bound: 0",
        "Leftover observation: unavailable (observation_failed)",
        "Worktrees with unsaved work: 0",
        "Open:",
        "  starts are not paused",
        "  leftover observation is unavailable",
        "  could not be read: 3",
        "Not checked, look yourself:",
        *(f"  {point}" for point in cycle.UNCHECKED),
    ]
    assert printed.err.splitlines() == [
        "problem: bindings unavailable: unsupported Bellhop binding schema",
        f"problem: {tmp_path / 'gone'}: No such file or directory",
        f"problem: {plain.resolve()}: git could not list its worktrees",
    ]


def test_status_fails_plainly_without_a_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "status", "--config", str(tmp_path / "none.toml")]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.startswith("slimemold cycle status: ")


def test_status_tells_a_running_bound_process_from_one_that_has_ended(
    fleet: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    began = datetime(2027, 1, 15, 7, tzinfo=UTC)
    later = datetime(2027, 1, 15, 9, tzinfo=UTC)
    bound = {
        "alder": Binding("claude", SID, None, 200, began.isoformat()),
        "birch": Binding("codex", "gone", None, 300, began.isoformat()),
        "cedar": Binding("pi", "reused", None, 400, began.isoformat()),
        "dogwood": Binding("pi", "unrecorded", None, None, None),
    }
    table = {
        os.getpid(): Process(1, began, "status"),
        200: Process(1, began, "agent"),
        400: Process(1, later, "another"),
    }
    monkeypatch.setattr(terminal, "bound_sessions", lambda store, *, retry=False: bound)
    monkeypatch.setattr(terminal, "processes", lambda: table)
    assert main(["cycle", "status", "--json", "--config", str(fleet)]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [item["agent"] for item in document["sessions"]] == ["alder", "dogwood"]
    assert [item["agent"] for item in document["ended_sessions"]] == ["birch", "cedar"]
    assert document["open"] == ["sessions still bound: alder, dogwood"]

    monkeypatch.setattr(terminal, "processes", lambda: {200: Process(1, began, "agent")})
    assert main(["cycle", "status", "--json", "--config", str(fleet)]) == 0
    partial = json.loads(capsys.readouterr().out)
    assert [item["agent"] for item in partial["sessions"]] == [*bound]
    assert partial["ended_sessions"] == []


def test_held_work_lists_unsaved_worktrees_and_apart_from_them_what_could_not_be_read(
    project: Path, tmp_path: Path
) -> None:
    work = project.parent
    git("worktree", "add", "-q", str(work / "local"), "-b", "local", cwd=project)
    (work / "local" / "c.txt").write_text("c\n")
    missing = tmp_path / "miss\x1bing"
    places = [project, work / "local", missing, tmp_path / "miss\x1bing" / "."]
    held, unread = cycle.held_work(places, cycle.git)
    assert held == [f"{work / 'local'}  local  1 changed, 0 commits on no remote"]
    assert unread == [f"{tmp_path}/miss?ing: No such file or directory"]


def test_a_place_that_cannot_be_read_is_named_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cycle, "repositories", lambda found: ([], ["/gone\x1b: x", "/gone\x1b: x"]))
    assert cycle.held_work([], cycle.git) == ([], ["/gone?: x"])


def test_the_fleets_working_places_are_the_default_and_each_agents_own(tmp_path: Path) -> None:
    agents = [
        Agent("alder", "claude", "sonnet", "high", "~/elsewhere", "prompt"),
        Agent("birch", "pi", "x", "low", None, "prompt"),
    ]
    assert cycle.places(tmp_path, agents) == [tmp_path, Path.home() / "elsewhere"]


def test_places_expands_agent_cwd_tilde_against_account_home_when_home_is_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = tmp_path / "account"
    foreign = tmp_path / "harness-home"
    monkeypatch.setenv("HOME", str(foreign))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(foreign))
    monkeypatch.setattr("slimemold.config.service_policy.service_home", lambda: account)
    agents = [Agent("alder", "claude", "sonnet", "high", "~/elsewhere", "prompt")]
    assert cycle.places(tmp_path, agents) == [tmp_path, account / "elsewhere"]
