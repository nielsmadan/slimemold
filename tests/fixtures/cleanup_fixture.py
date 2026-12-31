import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from coverage import CoverageData

from slimemold.diagnostics import cleanup_github, cleanup_run
from slimemold.diagnostics.cleanup_artifacts import CACHE_SIGNATURE, CACHE_TAG
from slimemold.diagnostics.cleanup_config import Mode, Settings
from slimemold.diagnostics.cleanup_use import InUse

NOW = 2_000_000_000.0
OLD = 1_700_000_000.0
SLUG = "acme/widget"
NOTHING = InUse({}, (), (), ())


def git(cwd: Path, *args: str, **more: str) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@example.com",
        **more,
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def age(path: Path, at: float = OLD) -> None:
    for folder, directories, names in os.walk(path):
        for name in (*directories, *names):
            os.utime(Path(folder) / name, (at, at), follow_symlinks=False)
    os.utime(path, (at, at))


def coverage_file(path: Path) -> None:
    data = CoverageData(basename=str(path))
    data.add_lines({"/somewhere/module.py": [1, 2]})
    data.write()
    data.close()


def cargo(path: Path) -> Path:
    (path / "debug").mkdir(parents=True)
    (path / "debug/app").write_bytes(b"x" * 20_000)
    (path / CACHE_TAG).write_bytes(CACHE_SIGNATURE + b"\n")
    (path / ".rustc_info.json").write_text("{}")
    return path


def pull(number: int, state: str, branch: str, head: str, **more: object) -> dict[str, object]:
    return {
        "number": number,
        "state": state,
        "headRefName": branch,
        "headRefOid": head,
        "headRepository": {"nameWithOwner": SLUG},
        "mergeCommit": {"oid": "e" * 40} if state == "MERGED" else None,
        **more,
    }


@dataclass
class GitHub:
    pulls: list[dict[str, object]] = field(default_factory=list)
    commits: set[str] = field(default_factory=set)
    open_pages: list[list[str]] = field(default_factory=lambda: [[]])
    more_pulls: bool = False
    compared: str = "behind"
    failure: Exception | None = None
    asked: int = 0

    def send(self, body: bytes, token: str) -> bytes:
        self.asked += 1
        if self.failure is not None:
            raise self.failure
        variables = json.loads(body)["variables"]
        oid = variables.get("oid")
        commit: dict[str, object] | None = {"oid": oid} if oid in self.commits else None
        found: dict[str, object] = {
            "nameWithOwner": SLUG,
            "defaultBranchRef": {"name": "main"},
            "object": commit,
        }
        if "branch" in variables:
            found["pullRequests"] = {
                "pageInfo": {"hasNextPage": self.more_pulls},
                "nodes": self.pulls,
            }
        elif oid is not None and commit is not None:
            commit["associatedPullRequests"] = {
                "pageInfo": {"hasNextPage": self.more_pulls},
                "nodes": self.pulls,
            }
        elif oid is None:
            page = int(variables.get("after", 0))
            found["pullRequests"] = {
                "pageInfo": {
                    "hasNextPage": page + 1 < len(self.open_pages),
                    "endCursor": str(page + 1),
                },
                "nodes": [{"headRefOid": head} for head in self.open_pages[page]],
            }
        return json.dumps({"data": {"repository": found}}).encode()

    def get(self, url: str, token: str) -> bytes:
        base, _, head = url.partition("?")[0].rpartition("/")[2].partition("...")
        assert (base, head in self.commits) == ("main", True)
        return json.dumps({"status": self.compared}).encode()

    def client(self) -> cleanup_github.Client:
        return cleanup_github.Client({"GH_TOKEN": "token"}, self.send, self.get)


@dataclass
class Site:
    root: Path
    github: GitHub = field(default_factory=GitHub)
    use: InUse = NOTHING
    open_names: Callable[[], Mapping[str, str]] = dict
    saved: list[dict[str, object]] = field(default_factory=list)

    @property
    def clone(self) -> Path:
        return self.root / "clones/widget"

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def scratch(self) -> Path:
        return self.root / "scratch"

    @property
    def settings(self) -> Settings:
        return Settings(
            work_roots=(self.work,),
            clone_roots=(self.root / "clones",),
            scratch_roots=(self.scratch,),
        )

    def worktree(self, name: str = "task", *, finished: str | None = "MERGED") -> Path:
        path = self.work / "widget" / name
        git(self.clone, "worktree", "add", "-q", "-b", name, str(path), "origin/main")
        (path / "change.txt").write_text(name)
        git(path, "add", ".")
        git(path, "commit", "-qm", name)
        head = self.head(path)
        if finished is not None:
            self.github.pulls.append(pull(len(self.github.pulls) + 1, finished, name, head))
            self.github.commits.add(head)
        self.settle(path)
        return path

    def head(self, path: Path) -> str:
        return git(path, "rev-parse", "HEAD")

    def admin(self, path: Path) -> Path:
        return Path((path / ".git").read_text().removeprefix("gitdir: ").strip())

    def settle(self, path: Path) -> None:
        age(path)
        age(self.admin(path))

    def tools(self, **more: Any) -> cleanup_run.Tools:
        base = cleanup_run.Tools(
            home=self.root / "home",
            env={"PATH": os.environ["PATH"]},
            github=self.github.client(),
            look=lambda: self.use,
            open_names=self.open_names,
            clock=lambda: datetime.fromtimestamp(NOW, UTC),
        )
        return replace(base, **more)

    def run(
        self, mode: Mode = "apply", settings: Settings | None = None, **more: Any
    ) -> dict[str, Any]:
        return cleanup_run.execute(
            settings or self.settings,
            mode,
            self.tools(**more),
            started=datetime.fromtimestamp(NOW, UTC),
            save=self.saved.append,
        )


def site(root: Path) -> Site:
    made = Site(root.resolve())
    origin = made.root / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "file.txt").write_text("text")
    (origin / ".gitignore").write_text(
        "target/\n.env\n__pycache__/\nnotes.md\nnode_modules/\n.coverage*\nnested/\n"
    )
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "first")
    made.clone.parent.mkdir()
    git(made.root, "clone", "-q", str(origin), str(made.clone))
    git(made.clone, "remote", "set-url", "origin", f"https://github.com/{SLUG}.git")
    for path in (made.work, made.scratch, made.root / "home"):
        path.mkdir()
    return made


def reasons(record: Mapping[str, Any]) -> dict[str, str]:
    return {Path(row["path"]).name: row["reason"] for row in record["kept"]}


def names(record: Mapping[str, Any]) -> list[str]:
    return [Path(row["path"]).name for row in record["deleted"]]
