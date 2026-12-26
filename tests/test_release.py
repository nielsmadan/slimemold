import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release.py"
SPEC = importlib.util.spec_from_file_location("release_script", SCRIPT)
assert SPEC is not None
assert SPEC.loader is not None
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)

NAME = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["name"]
RECIPE = re.compile(r"^([a-z][a-z0-9-]*)(?:\s+[^:=]*)?:(?!=)", re.MULTILINE)


def run(*arguments: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (sys.executable, str(SCRIPT), *map(str, arguments)),
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("version", ["0.1.0", "2.10.3"])
def test_a_new_version_replaces_only_the_project_version(version: str) -> None:
    source = '[project]\nname = "example"\nversion = "0.0.1" # kept\n\n[tool.x]\nother = "0.0.1"\n'

    assert release.with_version(source, version) == source.replace(
        'version = "0.0.1"', f'version = "{version}"'
    )


@pytest.mark.parametrize("version", ["01.0.0", "v1.0.0", "1.0", "1.0.0rc1", "1.0.0\n"])
def test_a_version_that_is_not_canonical_is_refused(version: str) -> None:
    with pytest.raises(release.ReleaseError, match="canonical"):
        release.with_version('[project]\nversion = "0.1.0"\n', version)


def test_a_manifest_with_a_second_version_line_is_refused() -> None:
    source = '[project]\nversion = "0.1.0"\n\n[tool.x]\nversion = "9"\n'

    with pytest.raises(release.ReleaseError, match="exactly one manifest version"):
        release.with_version(source, "0.2.0")


def test_this_projects_manifest_accepts_a_new_version() -> None:
    updated = release.with_version((ROOT / "pyproject.toml").read_text(), "9.8.7")

    assert tomllib.loads(updated)["project"]["version"] == "9.8.7"


@pytest.mark.parametrize(
    ("manifest", "tag", "expected"),
    [
        ('[project]\nversion = "1.2.3"\n', "v1.2.3", "version=1.2.3\n"),
        ('[project]\nversion = "1.2.4"\n', "v1.2.3", "does not match project version '1.2.4'"),
        ('[project]\nversion = "1.2.3"\n', "1.2.3", "does not start with v"),
        ('[project]\nversion = "1.2"\n', "v1.2", "canonical"),
        ("[tool]\n", "v1.2.3", "no [project] table"),
        ("[", "v1.2.3", "release: "),
    ],
)
def test_project_metadata_prints_the_version_only_for_a_matching_tag(
    tmp_path: Path, manifest: str, tag: str, expected: str
) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text(manifest)

    result = run("project-metadata", tag, path)

    assert result.returncode == (0 if expected.startswith("version=") else 1)
    assert expected in result.stdout + result.stderr


def test_the_release_policy_runs_recipes_the_justfile_defines() -> None:
    policy = json.loads((ROOT / "scripts" / "release.json").read_text())
    stage_commands = [
        command for stage in policy["stages"] for command in stage["commands"] + stage["checks"]
    ]
    named = {command[1] for command in policy["preflight"] + stage_commands if command[0] == "just"}

    assert named
    assert named <= set(RECIPE.findall((ROOT / "Justfile").read_text()))


@pytest.mark.parametrize(
    ("recipe", "arguments"),
    [
        ("test", ["run", "--locked", "pytest", "-n", "6", "--dist", "loadgroup", "-q"]),
        (
            "coverage",
            [
                "run",
                "--locked",
                "pytest",
                "-n",
                "6",
                "--dist",
                "loadgroup",
                "--cov",
                "--cov-report=term-missing",
                "-q",
            ],
        ),
    ],
)
@pytest.mark.parametrize("tmpdir_name", ["temporary directory", None])
def test_python_recipes_scrub_inherited_environment(
    tmp_path: Path, recipe: str, arguments: list[str], tmpdir_name: str | None
) -> None:
    just = shutil.which("just")
    if just is None:
        pytest.skip("just is not installed")

    home = tmp_path / "home"
    workdir = tmp_path / "working directory"
    tempdir = tmp_path / tmpdir_name if tmpdir_name else None
    uv_bin = tmp_path / "bin"
    home.mkdir()
    workdir.mkdir()
    uv_bin.mkdir()
    if tempdir is not None:
        tempdir.mkdir()
    uv = uv_bin / "uv"
    uv_script = uv_bin / "uv.py"
    uv_script.write_text(
        "import json, os, subprocess, sys\n"
        "child = subprocess.run([sys.executable, '-c', \"import os; raise SystemExit(0 if not os.getenv('FLEET_TEST_UNKNOWN') and not os.getenv('FLEET_TEST_CREDENTIAL') and os.getenv('TMPDIR') else 1)\"])\n"
        "result = {'arguments': sys.argv[1:], 'cwd': os.getcwd(), 'tmpdir': os.getenv('TMPDIR'), 'unknown_absent': os.getenv('FLEET_TEST_UNKNOWN') is None, 'credential_absent': os.getenv('FLEET_TEST_CREDENTIAL') is None, 'child_succeeded': child.returncode == 0}\n"
        "with open(os.path.join(os.environ['HOME'], 'result.json'), 'w') as stream: json.dump(result, stream)\n"
        "raise SystemExit(7)\n"
    )
    uv.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(uv_script))} "$@"\n'
    )
    uv.chmod(0o755)
    env = {
        "PATH": os.pathsep.join(
            (str(uv_bin), str(Path(just).parent), str(Path(sys.executable).parent), os.defpath)
        ),
        "HOME": str(home),
        "FLEET_TEST_UNKNOWN": "synthetic-marker",
        "FLEET_TEST_CREDENTIAL": "fabricated-marker",
    }
    if tempdir is not None:
        env["TMPDIR"] = str(tempdir)
    expected_tmpdir = str(tempdir) if tempdir is not None else str(Path(os.sep) / "tmp")

    result = subprocess.run(
        [just, "--justfile", str(ROOT / "Justfile"), "--working-directory", str(workdir), recipe],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 7, result.stderr
    observation = json.loads((home / "result.json").read_text())
    assert observation == {
        "arguments": arguments,
        "cwd": str(workdir),
        "tmpdir": expected_tmpdir,
        "unknown_absent": True,
        "credential_absent": True,
        "child_succeeded": True,
    }


def test_the_release_policy_names_this_project() -> None:
    policy = json.loads((ROOT / "scripts" / "release.json").read_text())

    assert policy["repository"] == f"nielsmadan/{NAME}"
    assert (ROOT / ".github" / "workflows" / policy["workflow"]).is_file()
