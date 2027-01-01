import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from slimemold import __version__
from slimemold.cli import main
from slimemold.runtime._build import ARCHIVED, Build, build_of, commit_of
from slimemold.runtime.store import NAME

ROOT = Path(__file__).resolve().parents[2]
SHA = "0123456789abcdef0123456789abcdef01234567"
PLACEHOLDER = "$Format:%H$"


def git(repo: Path, *args: str) -> bytes:
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "PATH": "/usr/bin:/bin"}
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(
        ["git", "-C", str(repo), *identity, *args], env=env, capture_output=True, check=True
    ).stdout


def test_an_unexpanded_placeholder_is_no_commit() -> None:
    assert commit_of(PLACEHOLDER) is None


@pytest.mark.parametrize("commit", [SHA, SHA + "0" * 24])
def test_a_full_commit_id_is_kept(commit: str) -> None:
    assert commit_of(commit) == commit


def test_a_build_with_a_commit_names_it_in_its_version() -> None:
    assert build_of("1.2.3", SHA) == Build("1.2.3+0123456789ab", SHA)


def test_a_build_without_a_commit_keeps_the_release_version() -> None:
    assert build_of("1.2.3", PLACEHOLDER) == Build("1.2.3", None)


def test_a_build_from_git_archive_reports_its_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(
        ROOT / "src/slimemold", repo / "src/slimemold", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copy(ROOT / ".gitattributes", repo / ".gitattributes")
    if commit_of(ARCHIVED):
        module = repo / "src/slimemold/runtime/_build.py"
        module.write_text(module.read_text().replace(ARCHIVED, PLACEHOLDER))
    git(repo, "init", "--quiet")
    git(repo, "add", ".")
    git(repo, "commit", "--quiet", "-m", "sample")
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    with tarfile.open(fileobj=io.BytesIO(git(repo, "archive", "HEAD"))) as archive:
        archive.extractall(tmp_path / "out", filter="data")

    def archived(*args: str) -> str:
        return subprocess.run(
            [sys.executable, "-m", "slimemold", *args],
            env={**os.environ, "PYTHONPATH": str(tmp_path / "out/src")},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        ).stdout

    version = f"{__version__}+{head[:12]}"
    state = ["--state-dir", str(tmp_path / "s"), "--launchd-label", "no.such.label"]
    health = json.loads(archived("health", "--json", *state))
    assert archived("--version") == f"slimemold {version}\n"
    assert (health["version"], health["commit"]) == (version, head)


def output(argv: list[str], capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    main(argv)
    result = json.loads(capsys.readouterr().out)
    assert isinstance(result, dict)
    return result


def test_health_and_selfcheck_report_the_build_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slimemold.commands.common.BUILD", Build("1.2.3", SHA))
    state = ["--state-dir", str(tmp_path), "--launchd-label", "no.such.label"]
    assert output(["health", "--json", *state], capsys)["commit"] == SHA
    assert (
        output(["selfcheck", "--json", "--config", str(tmp_path / "c"), *state], capsys)["commit"]
        == SHA
    )
    (tmp_path / NAME).write_text("not a database")
    unreadable = output(["health", "--json", *state], capsys)
    assert (unreadable["status"], unreadable["commit"]) == ("error", SHA)
