import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold import cycle, service_policy
from slimemold.cli import main
from slimemold.clock_io import ServiceError
from slimemold.cycle import Session, Tree, lines, picture, repositories, session, split_tree, trees
from slimemold.terminal import Binding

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


def test_repositories_are_the_given_places_and_the_checkouts_directly_inside_them(
    project: Path,
) -> None:
    work = project.parent
    (work / "notes").mkdir()
    (work / "file.txt").write_text("not a directory\n")
    assert repositories([work, work]) == ([project.resolve()], [])
    assert repositories([project]) == ([project.resolve()], [])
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
    assert lines(quiet)[-5:] == [
        "Nothing is open among what was checked.",
        "Not checked, look yourself:",
        *(f"  {point}" for point in cycle.UNCHECKED),
    ]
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
        "sessions with no named binding: 1",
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
        "  no named binding  pi  ?  0a0a0a0a",
        "Worktrees with unsaved work: 1",
        f"  {long}  detached  2 changed, 1 commits on no remote",
        "Open:",
        "  starts are not paused",
        "  sessions still running: cedar",
        "  sessions with no named binding: 1",
        "  worktrees holding work that is on no remote: 1",
        "Not checked, look yourself:",
        *(f"  {point}" for point in cycle.UNCHECKED),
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

    def listing(asked: tuple[str, ...], env: object, timeout: float) -> dict[str, object]:
        assert asked == ("bellhop", "sessions", "--read-only")
        return {"status": "ok", "sessions": [ROW], "warnings": []}

    monkeypatch.setattr(cycle, "request", listing)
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
        "unchecked": list(cycle.UNCHECKED),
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
    fleet.write_text(fleet.read_text().replace('default_cwd = "work"', 'default_cwd = "gone"'))
    assert main(["cycle", "status", "--config", str(fleet), "--repo", str(plain)]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "Starts: unknown",
        "Sessions running: 0",
        "Worktrees with unsaved work: 0",
        "Open:",
        "  starts are not paused",
        "  leftover observation is unavailable",
        "  could not be read: 3",
        "Not checked, look yourself:",
        *(f"  {point}" for point in cycle.UNCHECKED),
    ]
    assert printed.err.splitlines() == [
        "problem: sessions unavailable: bellhop sessions: no route",
        f"problem: {tmp_path / 'gone'}: No such file or directory",
        f"problem: {plain.resolve()}: git could not list its worktrees",
    ]


def test_status_fails_plainly_without_a_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "status", "--config", str(tmp_path / "none.toml")]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.startswith("slimemold cycle status: ")


def test_a_bellhop_without_a_read_only_listing_is_read_from_its_bindings_and_said(
    fleet: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_: object) -> object:
        usage = {"code": "usage", "message": "unrecognized arguments: --read-only"}
        raise ServiceError("bellhop sessions: unrecognized arguments", {"error": usage})

    bindings = {
        "birch": Binding("pi", None, None, None, None),
        "alder": Binding("claude", str(ROW["session_id"]), None, None, None),
    }
    monkeypatch.setattr(cycle, "request", refused)
    monkeypatch.setattr(cycle, "bound_sessions", lambda store: bindings)
    assert main(["cycle", "status", "--json", "--config", str(fleet)]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [(s["agent"], s["harness"], s["session_id"]) for s in document["sessions"]] == [
        ("alder", "claude", ROW["session_id"]),
        ("birch", "pi", "unknown"),
    ]
    assert document["problems"] == [cycle.BINDINGS_ONLY]
    assert document["open"] == ["sessions still running: alder, birch", "could not be read: 1"]

    def unreadable(store: object) -> object:
        raise ValueError("unsupported Bellhop binding schema")

    monkeypatch.setattr(cycle, "bound_sessions", unreadable)
    assert main(["cycle", "status", "--json", "--config", str(fleet)]) == 0
    assert json.loads(capsys.readouterr().out)["problems"] == [
        "sessions unavailable: unsupported Bellhop binding schema"
    ]
