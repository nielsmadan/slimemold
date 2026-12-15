import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold import cycle, service_policy
from slimemold.cli import main
from slimemold.clock_io import ServiceError
from slimemold.cycle import Session, Tree, lines, picture, repositories, session, split_tree, trees

CLEAR = {"status": "ok", "issues": [], "findings": []}
ROW = {
    "session_id": "5ebaba65-7677-47bd-b87e-b3c959cf800d",
    "agent": "alder",
    "harness": "claude",
    "phase": "idle",
    "reachable": True,
    "title": "A task",
}
ALDER = Session(ROW["session_id"], "alder", "claude", "idle", True, "A task")  # type: ignore[arg-type]
GUEST = Session("0a0a0a0a", None, "pi", None, None, None)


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


def test_a_session_row_is_read_and_an_agent_name_must_be_a_name() -> None:
    assert session(ROW) == ALDER
    odd = {"session_id": "0a0a0a0a", "harness": "pi", "reachable": "yes", "title": "a\x1bb"}
    assert session(odd) == Session("0a0a0a0a", None, "pi", None, None, None)
    with pytest.raises(ValueError, match="invalid agent name"):
        session({**ROW, "agent": "Not A Name"})
    with pytest.raises(ValueError, match="invalid service identifier"):
        session({**ROW, "session_id": "two words"})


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


def test_repositories_are_the_checkouts_directly_inside_the_given_places(project: Path) -> None:
    work = project.parent
    (work / "notes").mkdir()
    assert repositories([work, work, work / "missing"]) == [project.resolve()]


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
    assert lines(quiet)[-1] == "Nothing is open: the fleet is down and saved."
    assert picture([], False, CLEAR, [], [])["open"] == ["starts are not paused"]
    assert picture([], None, CLEAR, [], [])["open"] == ["starts are not paused"]
    busy = picture(
        [GUEST, ALDER, Session("b", "birch", "codex", "working", True, None)],
        True,
        {"status": "partial", "issues": ["launch_settling"], "findings": [{}, {}]},
        [Tree("/w/a", "a", 1, 0), Tree("/w/b", None, 0, 3)],
        ["/w/c: git could not read it"],
    )
    assert busy["open"] == [
        "sessions still running: alder, birch",
        "sessions that are not fleet agents: 1",
        "leftover observation is partial",
        "leftover sessions reported: 2",
        "worktrees holding work that is on no remote: 2",
        "could not be read: 1",
    ]
    running: list[dict[str, object]] = busy["sessions"]  # type: ignore[assignment]
    assert [item["agent"] for item in running] == ["alder", "birch", None]
    assert busy["leftovers"] == {"status": "partial", "issues": ["launch_settling"], "findings": 2}
    unavailable = {"status": "unavailable", "issues": ["observation_failed"], "findings": []}
    assert picture([], True, unavailable, [], [])["open"] == ["leftover observation is unavailable"]
    silent = {"status": "partial", "issues": [], "findings": []}
    assert picture([], True, silent, [], [])["open"] == ["leftover observation is partial"]
    settled = {"status": "ok", "issues": ["odd"], "findings": []}
    assert picture([], True, settled, [], [])["open"] == ["leftover observation is ok"]


def test_the_text_keeps_one_line_per_session_and_whole_paths() -> None:
    long = "/w/" + "x" * 80
    loud = Session("c", "cedar", "pi", "idle", True, "t" * 70)
    printed = lines(picture([loud, GUEST], False, CLEAR, [Tree(long, None, 2, 1)], []))
    assert printed == [
        "Starts: not paused",
        "Sessions running: 2",
        f"  cedar  pi  idle  c  {'t' * 59}…",
        "  not a fleet agent  pi  ?  0a0a0a0a",
        "Worktrees with unsaved work: 1",
        f"  {long}  detached  2 changed, 1 commits on no remote",
        "Open:",
        "  starts are not paused",
        "  sessions still running: cedar",
        "  sessions that are not fleet agents: 1",
        "  worktrees holding work that is on no remote: 1",
    ]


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
    monkeypatch.setattr(
        cycle, "request", lambda *_: {"status": "ok", "sessions": [ROW], "warnings": []}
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
        "sessions": [ROW],
        "leftovers": {"status": "ok", "issues": [], "findings": 0},
        "worktrees": [
            {"path": str(project.resolve()), "branch": "main", "changed": 1, "unpushed": 0}
        ],
        "problems": [f"{files.resolve()}: git could not read it"],
        "open": [
            "sessions still running: alder",
            "worktrees holding work that is on no remote: 1",
            "could not be read: 1",
        ],
    }


def test_status_reports_what_it_could_not_read_and_still_answers(
    fleet: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_: object) -> object:
        raise ServiceError("bellhop sessions: no route")

    def broken(*_: object) -> object:
        raise RuntimeError("no store")

    monkeypatch.setattr(cycle, "request", down)
    monkeypatch.setattr(cycle, "leftover_sessions", broken)
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: SimpleNamespace(decision="unavailable", reason="no policy"),
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    assert main(["cycle", "status", "--config", str(fleet), "--repo", str(plain)]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "Starts: unknown",
        "Sessions running: 0",
        "Worktrees with unsaved work: 0",
        "Open:",
        "  starts are not paused",
        "  leftover observation is unavailable",
        "  could not be read: 2",
    ]
    assert printed.err.splitlines() == [
        "problem: sessions unavailable: bellhop sessions: no route",
        f"problem: {plain.resolve()}: git could not list its worktrees",
    ]


def test_status_fails_plainly_without_a_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "status", "--config", str(tmp_path / "none.toml")]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.startswith("slimemold cycle status: ")
