import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from functools import cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MAP_PATH = ROOT / "scripts" / "layout_map.json"
_INITIAL_HOME = os.environ.get("HOME", "")


@cache
def _uv_cache_dir() -> str:
    if "UV_CACHE_DIR" in os.environ:
        return os.environ["UV_CACHE_DIR"]
    return subprocess.run(
        ["uv", "cache", "dir"],
        env={"PATH": os.environ["PATH"], "HOME": _INITIAL_HOME},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _run_checked(argv: list[str], *, env: dict[str, str]) -> None:
    res = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0, (
        f"{argv} failed (rc={res.returncode})\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )


def _install_wheel(repo: Path, work: Path) -> tuple[Path, Path, dict[str, str]]:
    home = work / "home"
    home.mkdir(parents=True, exist_ok=True)
    run_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "LANG": "en_US.UTF-8",
    }
    if "TMPDIR" in os.environ:
        run_env["TMPDIR"] = os.environ["TMPDIR"]
    uv_env = {**run_env, "UV_CACHE_DIR": _uv_cache_dir()}
    for key in ("SSL_CERT_FILE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
        if key in os.environ:
            uv_env[key] = os.environ[key]
    dist = work / "dist"
    _run_checked(["uv", "build", "--wheel", "--out-dir", str(dist), str(repo)], env=uv_env)
    wheel = next(dist.glob("slimemold-*.whl"))
    venv = work / "venv"
    _run_checked(["uv", "venv", "--quiet", "--python", sys.executable, str(venv)], env=uv_env)
    _run_checked(
        [
            "uv",
            "pip",
            "install",
            "--quiet",
            "--no-deps",
            "--python",
            str(venv / "bin" / "python"),
            str(wheel),
        ],
        env=uv_env,
    )
    return venv, home, run_env


def _run_installed(
    argv: list[str], *, cwd: Path, env: dict[str, str], stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    clean_env = {k: v for k, v in env.items() if k != "PYTHONPATH"}
    clean_env["PATH"] = os.environ["PATH"]
    return subprocess.run(
        argv,
        input=stdin,
        cwd=cwd,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


@pytest.fixture(scope="module")
def installed_build(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, dict[str, str]]:
    work = tmp_path_factory.mktemp("installed-slimemold")
    return _install_wheel(ROOT, work)


def test_every_kept_name_and_stage_works_on_installed_build(
    installed_build: tuple[Path, Path, dict[str, str]], tmp_path: Path
) -> None:
    venv, _home, env = installed_build
    python = str(venv / "bin" / "python")
    slimemold_bin = str(venv / "bin" / "slimemold")
    layout = json.loads(MAP_PATH.read_text(encoding="utf-8"))

    # Confirm the installed package is loaded from the venv, never the source tree.
    where = _run_installed(
        [python, "-I", "-c", "import slimemold; print(slimemold.__file__)"],
        cwd=tmp_path,
        env=env,
    )
    assert where.returncode == 0, where.stderr
    pkg_dir = Path(where.stdout.strip()).resolve().parent
    assert pkg_dir.is_relative_to(venv.resolve())
    assert not pkg_dir.is_relative_to(ROOT.resolve())

    # 1. Console script (slimemold.cli:main) and python -I -m slimemold (__main__).
    cli_ver = _run_installed([slimemold_bin, "--version"], cwd=tmp_path, env=env)
    assert cli_ver.returncode == 0 and cli_ver.stdout.startswith("slimemold ")
    mod_ver = _run_installed([python, "-I", "-m", "slimemold", "--version"], cwd=tmp_path, env=env)
    assert mod_ver.returncode == 0 and mod_ver.stdout == cli_ver.stdout

    # 2. Kept non-Python assets (adapters/pi.ts).
    for asset in layout["kept_assets"]:
        asset_path = pkg_dir / asset
        assert asset_path.is_file() and asset_path.stat().st_size > 0, f"missing asset {asset}"

    # 3. Every kept shim is importable from the installed build.
    checked_shims: set[str] = set()
    for name in sorted(layout["kept_shims"]):
        imp = _run_installed(
            [python, "-I", "-c", f"import slimemold.{name} as m; print(m.__file__)"],
            cwd=tmp_path,
            env=env,
        )
        assert imp.returncode == 0, f"import slimemold.{name} failed: {imp.stderr}"
        shim_file = Path(imp.stdout.strip()).resolve()
        assert shim_file == pkg_dir / f"{name}.py"
        checked_shims.add(name)

    # 4. Documented external wrapper APIs export their expected symbols.
    api_snippet = (
        "from slimemold.launcher import LaunchPlan, StartHeld, prepare_launch; "
        "from slimemold.antigravity_launch import prepare_antigravity, exec_antigravity; "
        "print('ok')"
    )
    api_check = _run_installed([python, "-I", "-c", api_snippet], cwd=tmp_path, env=env)
    assert api_check.returncode == 0 and api_check.stdout.strip() == "ok", api_check.stderr

    # 5. Runnable -m entry points execute cleanly without invoking real external tools.
    runnable_checks: dict[str, tuple[list[str], str, int, str]] = {
        "launch": (
            [python, "-I", "-m", "slimemold.launch"],
            "",
            1,
            "usage: python -I -m slimemold.launch",
        ),
        "antigravity_hook": ([python, "-I", "-m", "slimemold.antigravity_hook"], "", 0, ""),
        "antigravity_exit_hook": (
            [python, "-I", "-m", "slimemold.antigravity_exit_hook"],
            "",
            0,
            "",
        ),
        "claude_host": (
            [python, "-I", "-m", "slimemold.claude_host", "--settings", "{}"],
            "",
            1,
            "a second --settings argument",
        ),
        "codex_host": (
            [python, "-I", "-m", "slimemold.codex_host"],
            "",
            1,
            "slimemold Codex adapter:",
        ),
        "codex_tool": ([python, "-I", "-m", "slimemold.codex_tool"], "", 0, ""),
        "fork_pane": ([python, "-I", "-m", "slimemold.fork_pane"], "", 1, "slimemold fork:"),
        "launch_records": (
            [python, "-I", "-m", "slimemold.launch_records", "--help"],
            "",
            0,
            "usage:",
        ),
        "leftover_alerts": (
            [
                python,
                "-I",
                "-m",
                "slimemold.leftover_alerts",
                str(tmp_path / "clock"),
                str(tmp_path / "bellhop"),
                str(tmp_path / "scratch"),
            ],
            "",
            0,
            "{",
        ),
        "pi_shutdown": (
            [python, "-I", "-m", "slimemold.pi_shutdown"],
            "",
            1,
            "expected a Pi dispatch launch",
        ),
        "pi_confirm": (
            [python, "-I", "-m", "slimemold.pi_confirm"],
            "",
            1,
            "unable to open database file",
        ),
    }
    for name, (argv, stdin, expected_code, expected_text) in runnable_checks.items():
        res = _run_installed(argv, cwd=tmp_path, env=env, stdin=stdin)
        combined = res.stdout + res.stderr
        assert "ModuleNotFoundError" not in combined, f"{name}: {combined}"
        assert "ImportError" not in combined, f"{name}: {combined}"
        assert res.returncode == expected_code, f"{name}: rc={res.returncode} out={combined!r}"
        if expected_text:
            assert expected_text in combined, f"{name}: expected {expected_text!r} in {combined!r}"

    # Ensure no kept shim was forgotten from either the API or runnable checks.
    assert checked_shims == set(runnable_checks) | {"launcher", "antigravity_launch"}

    # 6. Installed launch.py stage invocations (-I -B <install>/slimemold/launch.py ...) and
    #    origin_observer.packaged_launcher matching.
    installed_launch = pkg_dir / "launch.py"
    prepare_stage = _run_installed(
        [
            python,
            "-I",
            "-B",
            str(installed_launch),
            "--fleet-core-prepare",
            "claude",
            str(tmp_path / "account"),
            str(tmp_path / "missing-launcher.toml"),
            "model",
            "high",
        ],
        cwd=tmp_path,
        env=env,
    )
    assert prepare_stage.returncode == 69, prepare_stage.stderr
    assert "cannot use the launcher file" in prepare_stage.stderr

    injected_stage = _run_installed(
        [python, "-I", "-B", str(installed_launch), "--fleet-core-injected", "claude"],
        cwd=tmp_path,
        env=env,
    )
    assert injected_stage.returncode == 1
    assert "slimemold launch:" in injected_stage.stderr
    assert "ModuleNotFoundError" not in injected_stage.stderr

    observer_snippet = (
        "import os, sys; from pathlib import Path; "
        "from slimemold.spores.origin_observer import packaged_launcher; "
        f"assert packaged_launcher(os.fsencode({str(installed_launch)!r}), "
        "os.fsencode(str(Path(sys.prefix).resolve()))); "
        "print('matched')"
    )
    observer_match = _run_installed([python, "-I", "-c", observer_snippet], cwd=tmp_path, env=env)
    assert observer_match.returncode == 0 and observer_match.stdout.strip() == "matched", (
        observer_match.stderr
    )


def test_installed_wheel_includes_first_fleet_template(
    installed_build: tuple[Path, Path, dict[str, str]], tmp_path: Path
) -> None:
    venv, _home, env = installed_build
    python = str(venv / "bin" / "python")
    init_snippet = (
        "from slimemold.config.init_fleet import template_root; "
        "root = template_root(); "
        "assert (root / 'definitions' / 'gardener' / 'agent.toml').is_file(); "
        "assert (root / 'work' / 'plants.csv').is_file(); "
        "print(root)"
    )
    init_res = _run_installed([python, "-I", "-c", init_snippet], cwd=tmp_path, env=env)
    assert init_res.returncode == 0, init_res.stderr
    assert Path(init_res.stdout.strip()).resolve().is_relative_to(venv.resolve())

    # End-to-end installed run through actual sync with synthetic tools and policy.
    syn_home = tmp_path / "syn-home"
    syn_home.mkdir()
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for tool in ("claude", "tmux", "callboard", "hooklinesinker", "bellhop"):
        stub = stubs / tool
        stub.write_text("#!/bin/sh\nprintf '{\"agents\": []}'\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
    e2e_snippet = (
        "import sys; from slimemold import cli; from slimemold.config import service_policy; "
        "service_policy.installed_start_decision = lambda: service_policy.StartDecision('allowed', 'ok'); "
        "sys.exit(cli.main(['init', '--preset', 'minimal', '--no-launch']))"
    )
    e2e_env = {**env, "HOME": str(syn_home), "PATH": f"{venv / 'bin'}:{stubs}:/usr/bin:/bin"}
    e2e_res = subprocess.run(
        [python, "-I", "-c", e2e_snippet],
        cwd=tmp_path,
        env=e2e_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert e2e_res.returncode == 0, f"stdout:\n{e2e_res.stdout}\nstderr:\n{e2e_res.stderr}"
    assert (syn_home / "first-fleet" / "prompts" / "gardener.md").is_file()
    assert (syn_home / ".config" / "bellhop" / "config.toml").is_file()
    assert "--prepared" in e2e_res.stdout


def test_git_archive_installed_build_reports_commit_in_version(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(
        ROOT / "src" / "slimemold",
        repo / "src" / "slimemold",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(ROOT / "examples" / "first-fleet", repo / "examples" / "first-fleet")
    for filename in ("pyproject.toml", "README.md", ".gitattributes"):
        shutil.copy(ROOT / filename, repo / filename)

    build_mod = repo / "src" / "slimemold" / "runtime" / "_build.py"
    assert build_mod.is_file(), "expected src/slimemold/runtime/_build.py"
    placeholder = "$Format:%H$"
    build_text = build_mod.read_text(encoding="utf-8")
    if placeholder not in build_text:
        build_mod.write_text(
            re.sub(r'ARCHIVED = "[0-9a-f]{40,64}"', f'ARCHIVED = "{placeholder}"', build_text),
            encoding="utf-8",
        )

    git_env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": "/usr/bin:/bin",
    }
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]

    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", "-C", str(repo), *identity, *args],
            env=git_env,
            capture_output=True,
            check=True,
        ).stdout

    git("init", "--quiet")
    git("add", ".")
    git("commit", "--quiet", "-m", "archive sample")
    head = git("rev-parse", "HEAD").decode().strip()

    extracted = tmp_path / "extracted"
    with tarfile.open(fileobj=io.BytesIO(git("archive", "HEAD"))) as archive:
        archive.extractall(extracted, filter="data")

    venv, _home, env = _install_wheel(extracted, tmp_path / "build")
    reported = _run_installed([str(venv / "bin" / "slimemold"), "--version"], cwd=tmp_path, env=env)
    assert reported.returncode == 0, reported.stderr
    assert reported.stdout.strip().endswith(f"+{head[:12]}"), reported.stdout
