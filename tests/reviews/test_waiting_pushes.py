import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from reviews.test_waiting import HOUR, Waits, keys, task, utc
from reviews.test_waiting import waits as waits  # noqa: PLC0414
from reviews.test_work import NOW, pull
from reviews.test_work import fleet as fleet  # noqa: PLC0414
from slimemold.cli import main
from slimemold.reviews import poll_workflows, waiting, waiting_pushes
from slimemold.runtime.bounded_run import Deadline

COMMIT = "0123456789abcdef0123456789abcdef01234567"
LINE = f"git -C ~/clones/project push git@github.com:o/project.git {COMMIT}:refs/heads/fix/ci"
PRINTER = """
import pathlib, sys
root = pathlib.Path(sys.argv[1])
with open(root / "asked", "a") as log:
    log.write(sys.argv[2] + "\\n")
sys.stdout.write((root / sys.argv[2]).read_text())
"""
IDENTITY = {
    "GIT_AUTHOR_NAME": "A",
    "GIT_AUTHOR_EMAIL": "a@example.com",
    "GIT_COMMITTER_NAME": "A",
    "GIT_COMMITTER_EMAIL": "a@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


class Clone:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", "https://github.com/O/Project.git")
        self.main = self.commit("start", {"ci.yml": "one\ntwo\n"})
        self.git("update-ref", "refs/remotes/origin/main", self.main)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            env={"PATH": os.environ["PATH"], **IDENTITY},
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, subject: str, files: Mapping[str, str | bytes]) -> str:
        for name, content in files.items():
            raw = content if isinstance(content, bytes) else content.encode()
            (self.path / name).write_bytes(raw)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def line(self, commit: str, branch: str = "fix/ci") -> str:
        return f"git -C {self.path} push git@github.com:o/project.git {commit}:refs/heads/{branch}"


class Texts:
    def __init__(self, waits: Waits, root: Path) -> None:
        self.waits, self.root = waits, root
        root.mkdir()
        self.command = [sys.executable, "-c", PRINTER, str(root)]
        self.default("main")

    def default(self, branch: str | None) -> None:
        repos = {} if branch is None else {"o/project": poll_workflows.RepoState(NOW, branch)}
        poll_workflows.save(
            self.waits.fleet.state / poll_workflows.NAME, poll_workflows.Ledger(repos)
        )

    def write(self, text: str, number: int = 1) -> None:
        (self.root / f"P-{number}").write_text(text)

    def tasks(self, *rows: dict[str, object], command: list[str] | None = None) -> None:
        self.waits.fleet.tasks(*rows, text_command=command or self.command)

    def one(self, text: str, *, at: int = NOW) -> None:
        self.write(text)
        self.tasks({**task(1, tags=("for-keeper",)), "updated": utc(at)})

    @property
    def asked(self) -> list[str]:
        log = self.root / "asked"
        return log.read_text().split() if log.exists() else []


@pytest.fixture
def texts(waits: Waits, tmp_path: Path) -> Texts:
    return Texts(waits, tmp_path / "texts")


@pytest.fixture
def clone(tmp_path: Path) -> Clone:
    return Clone(tmp_path / "clones/project")


def pushes(found: dict[str, Any], key: str = "P-1") -> list[dict[str, Any]] | None:
    listed: list[dict[str, Any]] | None = next(
        i for i in (*found["items"], *found["snoozed"]) if i["key"] == key
    ).get("pushes")
    return listed


def test_a_push_in_a_task_is_shown_with_what_it_changes(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str]
) -> None:
    clone.commit("chore: first", {"ci.yml": "one\nthree\nfour\n"})
    head = clone.commit("chore: second", {"logo.png": b"\0\1\2"})
    clone.git("checkout", "-q", "main")
    texts.one(f"Please push:\n\n{clone.line(head)}\n\nThanks.\n")

    waits.poll()

    assert pushes(waits.shown(capsys)) == [
        {
            "repository": "o/project",
            "branch": "fix/ci",
            "commit": head,
            "command": clone.line(head),
            "subjects": ["chore: second", "chore: first"],
            "files": [
                {"path": "ci.yml", "added": 2, "removed": 1},
                {"path": "logo.png", "added": None, "removed": None},
            ],
        }
    ]


def test_a_branch_is_compared_from_where_it_left_the_default_branch(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str]
) -> None:
    head = clone.commit("chore: branch", {"ci.yml": "one\n"})
    clone.git("reset", "-q", "--hard", clone.main)
    moved = clone.commit("feat: elsewhere", {"other.txt": "x\n"})
    clone.git("update-ref", "refs/remotes/origin/main", moved)
    texts.one(clone.line(head))

    waits.poll()

    found = pushes(waits.shown(capsys))
    assert found is not None
    assert found[0]["subjects"] == ["chore: branch"]
    assert found[0]["files"] == [{"path": "ci.yml", "added": 0, "removed": 1}]


def test_a_task_shows_each_push_once_and_a_snoozed_one_keeps_them(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str]
) -> None:
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    texts.one("\n".join([clone.line(head), clone.line(head, "other"), clone.line(head)]))
    waits.poll()
    config = str(waits.fleet.root / "poll.toml")
    assert main(["waiting", "snooze", "P-1", "--until", utc(NOW + HOUR), "--config", config]) == 0

    found = waits.shown(capsys)

    assert found["items"] == []
    assert [p["branch"] for p in pushes(found) or ()] == ["fix/ci", "other"]


def test_a_task_without_a_push_looks_as_before(
    waits: Waits, texts: Texts, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(task(1, tags=("for-keeper",)))
    waits.poll()
    before = waits.shown(capsys)

    texts.one("Decide whether to go on.\n")
    waits.poll()

    assert waits.shown(capsys) == before


def test_only_tasks_with_the_maintainer_tag_are_read(waits: Waits, texts: Texts) -> None:
    texts.write(LINE, 1)
    texts.tasks(
        task(1, tags=("for-keeper",)), task(2, state="blocked", why="waits for Ada"), task(3)
    )

    waits.poll()

    assert texts.asked == ["P-1"]


def test_the_push_command_is_rebuilt_from_its_parts() -> None:
    (found,) = waiting_pushes.parse(f"text\n{LINE}\n")

    assert found.command == LINE
    assert (found.repository, found.branch, found.commit) == ("o/project", "fix/ci", COMMIT)


ZEROS = "0" * 40


@pytest.mark.parametrize(
    "line",
    [
        LINE.replace(COMMIT, COMMIT[:12]),
        LINE.replace(COMMIT, COMMIT + "0"),
        LINE.replace(COMMIT, COMMIT.upper()),
        LINE.replace(COMMIT, "main"),
        LINE.replace(COMMIT, ""),
        LINE.replace(COMMIT, ZEROS),
        LINE.replace(COMMIT, f"+{COMMIT}"),
        LINE.replace("push ", "push --force "),
        LINE.replace("push ", "push -f "),
        f"{LINE} --force",
        LINE.replace("git -C", "git -c core.sshCommand=x -C"),
        LINE.replace("refs/heads/", "refs/tags/"),
        LINE.replace("refs/heads/", ""),
        f"$ {LINE}",
        f"- {LINE}",
        f"`{LINE}`",
        f" {LINE}",
        f"{LINE} ",
        f"{LINE}\r",
        f"{LINE} other",
        f"{LINE}; ls",
        LINE.replace(" push", "  push"),
        LINE.replace(" push", "\tpush"),
        LINE.replace("git@github.com:", "https://github.com/"),
        LINE.replace("github.com", "example.com"),
        LINE.replace("o/project.git", "o/project"),
        LINE.replace("o/project.git", "o/project.git.git"),
        LINE.replace("o/project.git", "o/...git"),
        LINE.replace("o/project.git", "-o/project.git"),
        LINE.replace("o/project.git", "o/-project.git"),
        LINE.replace("o/project.git", "o/x/project.git"),
        LINE.replace("~/clones", "clones"),
        LINE.replace("~/clones", "~other/clones"),
        LINE.replace("~/clones", "~/../clones"),
        LINE.replace("~/clones", "~/./clones"),
        LINE.replace("~/clones", "~//clones"),
        LINE.replace("~/clones", "~/-clones"),
        LINE.replace("/project push", "/.. push"),
        LINE.replace("/project push", "/ push"),
        LINE.replace("fix/ci", "fix/../ci"),
        LINE.replace("fix/ci", "fix//ci"),
        LINE.replace("fix/ci", "-fix"),
        LINE.replace("fix/ci", "/fix"),
        LINE.replace("fix/ci", "fix/"),
        LINE.replace("fix/ci", "fix/.ci"),
        LINE.replace("fix/ci", "fix.lock/ci"),
        LINE.replace("fix/ci", "fix.lock"),
        LINE.replace("fix/ci", "fix."),
        LINE.replace("fix/ci", "HEAD"),
        LINE.replace("fix/ci", "é"),
        LINE.replace("fix/ci", "x" * 1000),
    ],
)
def test_a_line_that_is_not_exactly_the_push_command_is_refused(line: str) -> None:
    assert waiting_pushes.parse(line) == ()


@pytest.mark.parametrize("part", ["clones", "o/", "project.git", COMMIT[:8], "fix/ci"])
@pytest.mark.parametrize("sign", list("$`;&|<>(){}[]*?!#'\"\\~^%=:@, \t\0\u202e"))
def test_shell_characters_are_refused_in_every_part(part: str, sign: str) -> None:
    middle = len(part) // 2

    assert waiting_pushes.parse(LINE.replace(part, part[:middle] + sign + part[middle:])) == ()


@pytest.mark.parametrize("branch", ["a", "fix/ci", "a.b-c_d/e", "1/2", "a.lock.b", "_x"])
def test_an_accepted_branch_name_is_one_git_accepts(branch: str) -> None:
    assert len(waiting_pushes.parse(LINE.replace("fix/ci", branch))) == 1
    subprocess.run(["git", "check-ref-format", f"refs/heads/{branch}"], check=True)


@pytest.mark.parametrize("default", ["fix/ci", None])
def test_a_push_to_the_default_branch_or_an_unknown_one_is_left_out(
    waits: Waits,
    texts: Texts,
    clone: Clone,
    capsys: pytest.CaptureFixture[str],
    default: str | None,
) -> None:
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    clone.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    texts.default(default)
    texts.one(clone.line(head))
    waits.poll()
    assert pushes(waits.shown(capsys)) is None

    texts.default("main")
    waits.poll(NOW + 300)

    assert [p["branch"] for p in pushes(waits.shown(capsys)) or ()] == ["fix/ci"]
    assert texts.asked == ["P-1"]


@pytest.mark.parametrize("tasks_fail", [False, True])
def test_a_default_branch_no_longer_known_hides_the_push_until_it_is_known_again(
    waits: Waits,
    texts: Texts,
    clone: Clone,
    capsys: pytest.CaptureFixture[str],
    *,
    tasks_fail: bool,
) -> None:
    texts.one(clone.line(clone.commit("chore: ci", {"ci.yml": "one\n"})))
    waits.poll()
    before = pushes(waits.shown(capsys))
    assert before is not None

    texts.default(None)
    if tasks_fail:
        waits.fleet.tasks(command=["false"], text_command=texts.command)
    waits.poll(NOW + 300)
    assert pushes(waits.shown(capsys)) is None

    texts.default("main")
    waits.poll(NOW + 600)
    assert pushes(waits.shown(capsys)) == before


@pytest.mark.parametrize("problem", ["origin", "commit"])
def test_known_details_go_when_the_clone_no_longer_holds_them(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str], problem: str
) -> None:
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    texts.one(clone.line(head))
    waits.poll()
    assert (pushes(waits.shown(capsys)) or [])[0]["subjects"] == ["chore: ci"]

    if problem == "origin":
        clone.git("remote", "set-url", "origin", "https://github.com/o/other.git")
    else:
        (clone.path / ".git/objects" / head[:2] / head[2:]).unlink()
    waits.poll(NOW + 300)

    (push,) = pushes(waits.shown(capsys)) or []
    assert (push["command"], push["subjects"], push["files"]) == (clone.line(head), None, None)


def test_a_failed_step_shows_no_pushes_and_keeps_the_list(
    waits: Waits,
    texts: Texts,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    texts.one(LINE)
    waits.poll()

    def broken(*_: object) -> dict[str, waiting_pushes.Record]:
        raise RuntimeError("no thread")

    with monkeypatch.context() as patch:
        patch.setattr(waiting_pushes, "refreshed", broken)
        waits.poll(NOW + 300)
    found = waits.shown(capsys)
    assert (found["complete"], keys(found), pushes(found)) == (True, ["P-1"], None)

    waits.poll(NOW + 600)
    assert len(pushes(waits.shown(capsys)) or []) == 1


@pytest.mark.parametrize(("spare", "kept"), [(-1, False), (0, True), (1, True)])
def test_pushes_take_only_the_room_the_reader_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spare: int, *, kept: bool
) -> None:
    path = tmp_path / waiting.NAME
    (push,) = waiting_pushes.parse(LINE)
    items = tuple(waiting.Item("task", f"P-{n}", "é" * 100) for n in range(20))
    plain = waiting.Stored("keeper", tasks=waiting.Part(items, NOW))
    records = {
        f"P-{n}": waiting_pushes.Record(NOW, float(NOW), True, (push,) * (n + 1)) for n in range(2)
    }
    waiting.save(path, plain)
    alone = path.read_text()
    waiting.save(path, replace(plain, pushes=records))
    whole = path.stat().st_size
    monkeypatch.setattr(waiting, "LIMIT", whole + spare)

    waiting.save(path, replace(plain, pushes=records))

    stored = waiting.load(path)
    assert stored is not None
    assert stored.pushes == (records if kept else {"P-0": records["P-0"]})
    assert path.stat().st_size <= waiting.LIMIT
    monkeypatch.setattr(waiting, "LIMIT", len(alone))
    waiting.save(path, replace(plain, pushes=records))
    assert path.read_text() == alone


def test_long_lists_are_cut(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str]
) -> None:
    clone.commit("chore: many files", {f"f{n:03}": "x\n" for n in range(101)})
    for number in range(20):
        head = clone.commit(f"chore: {number}", {})
    texts.one(clone.line(head))

    waits.poll()

    (found,) = pushes(waits.shown(capsys)) or []
    assert (len(found["subjects"]), len(found["files"]), found["cut"]) == (20, 100, True)
    assert found["subjects"][0] == "chore: 19"
    assert found["files"][-1]["path"] == "f099"


@pytest.mark.parametrize("problem", ["clone", "commit", "origin", "two origins", "base"])
def test_a_push_stays_without_details_when_the_clone_cannot_tell(
    waits: Waits,
    texts: Texts,
    clone: Clone,
    capsys: pytest.CaptureFixture[str],
    problem: str,
) -> None:
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    line = clone.line(COMMIT if problem == "commit" else head)
    if problem == "clone":
        clone.path.rename(clone.path.with_name("elsewhere"))
    elif problem == "origin":
        clone.git("remote", "set-url", "origin", "https://github.com/o/other.git")
    elif problem == "two origins":
        clone.git("remote", "set-url", "--add", "origin", "https://github.com/o/other.git")
    elif problem == "base":
        clone.git("update-ref", "-d", "refs/remotes/origin/main")
    texts.one(line)

    waits.poll()

    found = waits.shown(capsys)
    assert found["complete"] is True
    (push,) = pushes(found) or []
    assert (push["command"], push["subjects"], push["files"]) == (line, None, None)


def test_a_clone_that_appears_later_fills_in_the_details(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str]
) -> None:
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    away = clone.path.with_name("elsewhere")
    clone.path.rename(away)
    texts.one(clone.line(head))
    waits.poll()

    away.rename(clone.path)
    waits.poll(NOW + 300)

    (push,) = pushes(waits.shown(capsys)) or []
    assert push["subjects"] == ["chore: ci"]
    assert texts.asked == ["P-1"]


def test_the_clone_starts_no_program_of_its_own(
    waits: Waits,
    texts: Texts,
    clone: Clone,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    ran = tmp_path / "ran"
    program = tmp_path / "program"
    program.write_text(f'#!/bin/sh\necho "$0 $*" >> {ran}\nexit 0\n')
    program.chmod(0o755)
    head = clone.commit("chore: ci", {"ci.yml": "one\n", ".gitattributes": "*.yml diff=evil\n"})
    clone.git("config", "extensions.partialClone", "origin")
    included = tmp_path / "included"
    included.write_text(f"[diff]\n\texternal = {program}\n")
    hooks = clone.path / "hooks"
    hooks.mkdir()
    for name in ("post-index-change", "reference-transaction", "post-checkout"):
        (hooks / name).symlink_to(program)
    for name, value in {
        "core.hooksPath": str(hooks),
        "core.fsmonitor": str(program),
        "core.pager": str(program),
        "core.sshCommand": str(program),
        "core.gitProxy": str(program),
        "core.alternateRefsCommand": str(program),
        "credential.helper": str(program),
        "pager.diff-tree": str(program),
        "pager.rev-list": str(program),
        "diff.external": str(program),
        "diff.evil.command": str(program),
        "diff.evil.textconv": str(program),
        "filter.evil.clean": str(program),
        "gpg.program": str(program),
        "log.showSignature": "true",
        "remote.origin.promisor": "true",
        "remote.origin.uploadpack": str(program),
        "include.path": str(included),
    }.items():
        clone.git("config", name, value)
    clone.git("diff", clone.main, head)
    assert ran.exists()
    ran.unlink()
    texts.one("\n".join([clone.line(head), clone.line(COMMIT, "gone")]))

    waits.poll()

    assert not ran.exists()
    first, second = pushes(waits.shown(capsys)) or []
    assert {"path": "ci.yml", "added": 0, "removed": 1} in first["files"]
    assert second["files"] is None


def test_programs_get_no_token(
    waits: Waits, texts: Texts, clone: Clone, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = tmp_path / "seen"
    real = subprocess.run(["which", "git"], check=True, capture_output=True, text=True).stdout
    folder = tmp_path / "path"
    folder.mkdir()
    (folder / "git").write_text(f'#!/bin/sh\nenv >> {seen}\nexec {real.strip()} "$@"\n')
    (folder / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    script = f"import os; open({str(seen)!r}, 'a').write(repr(dict(os.environ)))\n{PRINTER}"
    texts.write(clone.line(head))
    texts.tasks(
        task(1, tags=("for-keeper",)), command=[sys.executable, "-c", script, str(texts.root)]
    )

    waits.poll()

    assert "GIT_CONFIG_NOSYSTEM" in seen.read_text()
    assert "GH_TOKEN" not in seen.read_text()


def test_a_push_goes_once_its_pull_request_is_listed_and_does_not_return(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str]
) -> None:
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    texts.one("\n".join([clone.line(head), clone.line(clone.main, "other")]))
    waits.poll()
    assert [p["branch"] for p in pushes(waits.shown(capsys)) or ()] == ["fix/ci", "other"]

    waits.fleet.pulls(replace(pull(20, "CI"), head=head))
    waits.poll(NOW + 300)
    assert [p["branch"] for p in pushes(waits.shown(capsys)) or ()] == ["other"]

    waits.fleet.pulls()
    texts.one(f"Changed.\n{clone.line(head)}", at=NOW + 400)
    waits.poll(NOW + 600)
    assert pushes(waits.shown(capsys)) is None


def test_a_pull_request_of_another_repository_leaves_the_push(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str]
) -> None:
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    texts.one(clone.line(head))
    other = replace(pull(20, "CI"), head=head, url="https://github.com/o/other/pull/20")
    waits.fleet.pulls(others=(other,))

    waits.poll()

    assert len(pushes(waits.shown(capsys)) or ()) == 1


@pytest.mark.parametrize(
    "script", ["raise SystemExit(1)", "print('x' * 2_000_000)", "print(end='\\udcff')"]
)
def test_an_unreadable_text_gives_no_pushes_and_a_complete_list(
    waits: Waits, texts: Texts, capsys: pytest.CaptureFixture[str], script: str
) -> None:
    texts.tasks(task(1, tags=("for-keeper",)), command=[sys.executable, "-c", script])

    waits.poll()

    found = waits.shown(capsys)
    assert (found["complete"], keys(found), pushes(found)) == (True, ["P-1"], None)


def test_a_text_is_read_again_only_after_the_task_changed(
    waits: Waits, texts: Texts, capsys: pytest.CaptureFixture[str]
) -> None:
    texts.one(LINE)
    waits.poll()
    waits.poll(NOW + 300)
    assert texts.asked == ["P-1"]

    texts.one(LINE.replace("fix/ci", "second"), at=NOW + 400)
    waits.poll(NOW + 600)

    assert texts.asked == ["P-1", "P-1"]
    assert [p["branch"] for p in pushes(waits.shown(capsys)) or ()] == ["second"]


def test_a_failed_reading_is_tried_again(
    waits: Waits, texts: Texts, capsys: pytest.CaptureFixture[str]
) -> None:
    texts.tasks({**task(1, tags=("for-keeper",)), "updated": utc(NOW)})
    waits.poll()
    assert pushes(waits.shown(capsys)) is None

    texts.write(LINE)
    waits.poll(NOW + 300)

    assert len(pushes(waits.shown(capsys)) or ()) == 1


def test_without_the_command_stored_pushes_go(
    waits: Waits, texts: Texts, capsys: pytest.CaptureFixture[str]
) -> None:
    texts.one(LINE)
    waits.poll()

    waits.fleet.tasks(task(1, tags=("for-keeper",)))
    waits.poll(NOW + 300)

    assert pushes(waits.shown(capsys)) is None
    assert "pushes" not in json.loads((waits.fleet.state / waiting.NAME).read_text())


def test_an_unread_task_list_keeps_the_pushes(
    waits: Waits, texts: Texts, capsys: pytest.CaptureFixture[str]
) -> None:
    texts.one(LINE)
    waits.poll()

    waits.fleet.tasks(command=["false"], text_command=texts.command)
    waits.poll(NOW + 300)

    assert len(pushes(waits.shown(capsys)) or ()) == 1


def test_an_older_build_reads_the_stored_file_and_damaged_pushes_count_as_none(
    waits: Waits, texts: Texts, clone: Clone, capsys: pytest.CaptureFixture[str]
) -> None:
    head = clone.commit("chore: ci", {"ci.yml": "one\n"})
    texts.one(clone.line(head))
    waits.poll()
    path = waits.fleet.state / waiting.NAME
    raw = json.loads(path.read_text())
    assert all(isinstance(waiting.Item(**item), waiting.Item) for item in raw["tasks"]["items"])
    assert all("pushes" not in item for item in raw["tasks"]["items"])
    stored = waiting.load(path)
    assert stored is not None
    assert waiting_pushes.entries(stored.pushes["P-1"]) == pushes(waits.shown(capsys))

    hostile = raw["pushes"]["P-1"]["pushes"][0] | {"branch": "x; ls"}
    record = raw["pushes"]["P-1"]
    for bad in list[object](([], {"P-1": 1}, {"P-1": {}}, {"P-1": record | {"pushes": [hostile]}})):
        path.write_text(json.dumps({**raw, "pushes": bad}))
        found = waits.shown(capsys)
        assert (found["complete"], keys(found), pushes(found)) == (True, ["P-1"], None)


def context(tmp_path: Path, script: str) -> waiting_pushes.Context:
    command = (sys.executable, "-c", script, str(tmp_path))
    return waiting_pushes.Context(command, os.environ, {"o/project": "main"}, float(NOW))


def test_slow_texts_end_with_the_deadline_and_the_untried_come_first(tmp_path: Path) -> None:
    script = "import sys, time; open(sys.argv[1] + '/' + sys.argv[2], 'w'); time.sleep(30)"
    slow = context(tmp_path, script)
    names = {f"P-{number}": NOW for number in range(8)}
    before = {key: waiting_pushes.Record(None, NOW - 300) for key in list(names)[:4]}
    began = time.monotonic()

    found = waiting_pushes.refreshed(names, before, slow, began + 1)

    assert time.monotonic() - began < 5
    assert {path.name for path in tmp_path.iterdir()} <= {"P-4", "P-5", "P-6", "P-7"}
    assert not any(record.read for record in found.values())
    assert {found[key].tried_at for key in before} == {NOW - 300}


def test_a_round_out_of_time_keeps_the_push_without_unchecked_details(tmp_path: Path) -> None:
    changes = waiting_pushes.Changes("base", ("chore: ci",), ())
    (push,) = waiting_pushes.parse(LINE)
    known = replace(push, default="main", changes=changes)
    before = waiting_pushes.Record(NOW, NOW - 300, True, (known,))

    found = waiting_pushes.read_task(
        "P-1", NOW, before, context(tmp_path, ""), Deadline(time.monotonic() - 1)
    )

    assert found == replace(before, pushes=(replace(known, changes=None),))


def test_the_stored_pushes_stay_under_their_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    (push,) = waiting_pushes.parse(LINE)
    long = replace(push, changes=waiting_pushes.Changes("base", ("x" * 5000,), ()))
    records = {
        "A-1": waiting_pushes.Record(NOW, NOW, True, (long,)),
        "P-1": waiting_pushes.Record(NOW, NOW, True, (push,)),
    }
    monkeypatch.setattr(waiting_pushes, "STORED_LIMIT", 2000)

    kept = waiting_pushes.decode(json.loads(json.dumps(waiting_pushes.encode(records, 10_000))))

    assert kept == {"P-1": records["P-1"]}
