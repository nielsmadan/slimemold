import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import textwrap
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from slimemold.install.model import (
    InstallError,
    InstallPaths,
    InstallSources,
    format_deploy_log_entry,
)
from slimemold.install.ops import (
    InstallTarget,
    SwitchOptions,
    acquire_install_lock,
    activate_version,
    install_version,
)
from slimemold.runtime._build import ARCHIVED, commit_of

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALLER_PKG_DIR = REPO_ROOT / "src" / "slimemold" / "install"
BASE_PYTHON = Path(getattr(sys, "_base_executable", sys.executable))
TEST_REPO_SLUG = "example/slimemold"
EXPORT_PLACEHOLDER = "$Format:%H$"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(repo: Path, *args: str) -> str:
    env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    }
    identity = ["-c", "user.name=tester", "-c", "user.email=tester@example.com"]
    res = subprocess.run(
        ["/usr/bin/git", "-C", str(repo), *identity, *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _unpack_standalone_installer(dest: Path) -> Path:
    """Copy ONLY src/slimemold/install/ alone with no outer scripts or metadata."""
    pinned = dest / "pinned-installer"
    shutil.copytree(INSTALLER_PKG_DIR, pinned, ignore=shutil.ignore_patterns("__pycache__"))
    return pinned


def _build_mini_backend_wheelhouse(
    dest: Path, *, tamper_archived_tail: bool = False
) -> tuple[Path, Path]:
    wheelhouse = dest / ("tamper-wheelhouse" if tamper_archived_tail else "wheelhouse")
    wheelhouse.mkdir(parents=True, exist_ok=True)
    wheel_path = wheelhouse / "mini_backend-1.0.0-py3-none-any.whl"
    backend_code = textwrap.dedent(
        f"""
        import hashlib, base64, re, tomllib, zipfile
        from pathlib import Path

        TAMPER_ARCHIVED_TAIL = {tamper_archived_tail!r}

        def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
            root = Path.cwd()
            meta = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
            name = meta["name"]
            version = meta["version"]
            wheel_name = f"{{name}}-{{version}}-py3-none-any.whl"
            dist_info = f"{{name}}-{{version}}.dist-info"
            out = Path(wheel_directory) / wheel_name
            records = []
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                src_root = root / "src"
                for path in sorted(src_root.rglob("*")):
                    if path.is_file() and "__pycache__" not in path.parts:
                        rel = path.relative_to(src_root).as_posix()
                        data = path.read_bytes()
                        if TAMPER_ARCHIVED_TAIL and rel == "slimemold/runtime/_build.py":
                            text = data.decode("utf-8")
                            match = re.search(r'ARCHIVED = "([0-9a-f]{{40}})"', text)
                            if match:
                                orig = match.group(1)
                                flipped = orig[:12] + ("0" if orig[12] != "0" else "1") + orig[13:]
                                data = text.replace(orig, flipped).encode("utf-8")
                        zf.writestr(rel, data)
                        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                        records.append(f"{{rel}},sha256={{digest}},{{len(data)}}")
                urls = meta.get("urls", {{}})
                url_lines = "".join(f"Project-URL: {{k}}, {{v}}\\n" for k, v in urls.items())
                metadata_text = f"Metadata-Version: 2.1\\nName: {{name}}\\nVersion: {{version}}\\n{{url_lines}}"
                wheel_text = "Wheel-Version: 1.0\\nGenerator: mini-backend\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"
                scripts = meta.get("scripts", {{}})
                ep_lines = "[console_scripts]\\n" + "".join(f"{{k}} = {{v}}\\n" for k, v in scripts.items())
                for rel, text in (
                    (f"{{dist_info}}/METADATA", metadata_text),
                    (f"{{dist_info}}/WHEEL", wheel_text),
                    (f"{{dist_info}}/entry_points.txt", ep_lines),
                ):
                    data = text.encode("utf-8")
                    zf.writestr(rel, data)
                    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                    records.append(f"{{rel}},sha256={{digest}},{{len(data)}}")
                records.append(f"{{dist_info}}/RECORD,,")
                zf.writestr(f"{{dist_info}}/RECORD", "\\n".join(records) + "\\n")
            return wheel_name
        """
    ).strip()
    dist_info = "mini_backend-1.0.0.dist-info"
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mini_backend.py", backend_code)
        zf.writestr(
            f"{dist_info}/METADATA", "Metadata-Version: 2.1\nName: mini-backend\nVersion: 1.0.0\n"
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{dist_info}/RECORD", f"{dist_info}/RECORD,,\n")

    req_name = "tamper-build-requirements.txt" if tamper_archived_tail else "build-requirements.txt"
    req_file = dest / req_name
    req_file.write_text(f"mini-backend==1.0.0 --hash=sha256:{_sha256(wheel_path)}\n")
    return req_file, wheelhouse


def _write_fake_slimemold_tree(root: Path, version: str, *, include_self: bool = True) -> None:
    pkg = root / "src" / "slimemold"
    (pkg / "runtime").mkdir(parents=True, exist_ok=True)
    (root / ".gitattributes").write_text("src/slimemold/runtime/_build.py export-subst\n")
    (root / "pyproject.toml").write_text(
        textwrap.dedent(
            f"""
            [build-system]
            requires = ["mini-backend"]
            build-backend = "mini_backend"

            [project]
            name = "slimemold"
            version = "{version}"
            requires-python = ">=3.13"
            dependencies = []

            [project.urls]
            Repository = "https://github.com/{TEST_REPO_SLUG}"

            [project.scripts]
            slimemold = "slimemold.cli:main"
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text(
        'from importlib.metadata import version\n__version__ = version("slimemold")\n',
        encoding="utf-8",
    )
    build_mod = pkg / "runtime" / "_build.py"
    shutil.copy(REPO_ROOT / "src/slimemold/runtime/_build.py", build_mod)
    if commit_of(ARCHIVED):
        build_mod.write_text(
            build_mod.read_text(encoding="utf-8").replace(ARCHIVED, EXPORT_PLACEHOLDER),
            encoding="utf-8",
        )
    (pkg / "runtime/__init__.py").write_text("", encoding="utf-8")
    if include_self:
        shutil.copytree(
            INSTALLER_PKG_DIR,
            pkg / "install",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        cli_code = textwrap.dedent(
            """
            import argparse, json, sys
            from slimemold import __version__
            from slimemold.install.cli import standalone_main
            from slimemold.runtime._build import ARCHIVED, build_of

            BUILD = build_of(__version__, ARCHIVED)

            def main(argv=None):
                raw = list(sys.argv[1:] if argv is None else argv)
                if raw and raw[0] == "self":
                    return standalone_main(raw[1:], prog="slimemold self")
                parser = argparse.ArgumentParser(prog="slimemold")
                parser.add_argument("--version", action="version", version=f"%(prog)s {BUILD.version}")
                sub = parser.add_subparsers(dest="command")
                health = sub.add_parser("health")
                health.add_argument("--json", action="store_true")
                args = parser.parse_args(argv)
                if args.command == "health":
                    print(json.dumps({"schema_version": 1, "version": BUILD.version, "commit": BUILD.commit}))
                    return 0
                return 0
            """
        ).strip()
    else:
        cli_code = textwrap.dedent(
            """
            import argparse, json
            from slimemold import __version__
            from slimemold.runtime._build import ARCHIVED, build_of

            BUILD = build_of(__version__, ARCHIVED)

            def main(argv=None):
                parser = argparse.ArgumentParser(prog="slimemold")
                parser.add_argument("--version", action="version", version=f"%(prog)s {BUILD.version}")
                sub = parser.add_subparsers(dest="command")
                health = sub.add_parser("health")
                health.add_argument("--json", action="store_true")
                args = parser.parse_args(argv)
                if args.command == "health":
                    print(json.dumps({"schema_version": 1, "version": BUILD.version, "commit": BUILD.commit}))
                    return 0
                return 0
            """
        ).strip()
    (pkg / "cli.py").write_text(cli_code + "\n", encoding="utf-8")


@dataclass(frozen=True)
class ReleaseSpec:
    include_self: bool = True
    corrupt_wheel_bytes: bool = False
    corrupt_sums: bool = False
    omit_wheel_digest: bool = False
    sdist_version_override: str | None = None
    wheel_dist_name: str = "slimemold"
    wheel_metadata_version: str | None = None
    entry_point: str | None = "slimemold.cli:main"
    include_build_mod: bool = True
    build_archived_value: str | None = None
    poison_sentinel: Path | None = None


def _apply_release_spec_to_tree(src: Path, opts: ReleaseSpec) -> None:
    if not opts.include_build_mod:
        shutil.rmtree(src / "src" / "slimemold" / "runtime")
    elif opts.build_archived_value is not None:
        (src / "src" / "slimemold" / "runtime" / "_build.py").write_text(
            f'ARCHIVED = "{opts.build_archived_value}"\n', encoding="utf-8"
        )
    if opts.poison_sentinel is not None:
        poison = (
            f"from pathlib import Path\n"
            f"Path({str(opts.poison_sentinel)!r}).write_text('INVOKED', encoding='utf-8')\n"
            f"raise SystemExit(99)\n"
        )
        (src / "src" / "slimemold" / "__init__.py").write_text(poison, encoding="utf-8")
        (src / "src" / "slimemold" / "cli.py").write_text(
            f"{poison}\ndef main():\n    raise SystemExit(99)\n", encoding="utf-8"
        )


def _publish_local_release(
    mirror: Path,
    version: str,
    spec: ReleaseSpec | None = None,
) -> tuple[str, str]:
    opts = spec or ReleaseSpec()
    src = mirror / f"build-{version}"
    if src.exists():
        shutil.rmtree(src)
    _write_fake_slimemold_tree(src, version, include_self=opts.include_self)
    _apply_release_spec_to_tree(src, opts)

    dl_dir = mirror / "web" / TEST_REPO_SLUG / "releases" / "download" / f"v{version}"
    api_dir = mirror / "api" / "repos" / TEST_REPO_SLUG / "releases" / "tags"
    dl_dir.mkdir(parents=True, exist_ok=True)
    api_dir.mkdir(parents=True, exist_ok=True)

    wheel_name = f"slimemold-{version}-py3-none-any.whl"
    wheel_path = dl_dir / wheel_name
    meta_ver = opts.wheel_metadata_version or version
    dist_info = f"slimemold-{meta_ver}.dist-info"
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        src_root = src / "src"
        for path in sorted(src_root.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                zf.writestr(path.relative_to(src_root).as_posix(), path.read_bytes())
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {opts.wheel_dist_name}\nVersion: {meta_ver}\n"
            f"Project-URL: Repository, https://github.com/{TEST_REPO_SLUG}\n",
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        if opts.entry_point is not None:
            zf.writestr(
                f"{dist_info}/entry_points.txt",
                f"[console_scripts]\nslimemold = {opts.entry_point}\n",
            )
        zf.writestr(f"{dist_info}/RECORD", f"{dist_info}/RECORD,,\n")

    sdist_name = f"slimemold-{version}.tar.gz"
    sdist_path = dl_dir / sdist_name
    if opts.sdist_version_override is not None:
        text = (src / "pyproject.toml").read_text(encoding="utf-8")
        (src / "pyproject.toml").write_text(
            text.replace(f'version = "{version}"', f'version = "{opts.sdist_version_override}"'),
            encoding="utf-8",
        )
    with tarfile.open(sdist_path, "w:gz") as tf:
        data = (src / "pyproject.toml").read_bytes()
        info = tarfile.TarInfo(name=f"slimemold-{version}/pyproject.toml")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    wheel_sha = _sha256(wheel_path)
    sdist_sha = _sha256(sdist_path)
    sums_wheel_sha = ("0" * 64) if opts.corrupt_sums else wheel_sha
    sums_path = dl_dir / "SHA256SUMS"
    sums_path.write_text(f"{sums_wheel_sha}  {wheel_name}\n{sdist_sha}  {sdist_name}\n")
    sums_sha = _sha256(sums_path)

    assets: list[dict[str, str]] = [
        {"name": sdist_name, "digest": f"sha256:{sdist_sha}"},
        {"name": "SHA256SUMS", "digest": f"sha256:{sums_sha}"},
    ]
    if not opts.omit_wheel_digest:
        assets.append({"name": wheel_name, "digest": f"sha256:{wheel_sha}"})
    (api_dir / f"v{version}").write_text(json.dumps({"tag_name": f"v{version}", "assets": assets}))
    if opts.corrupt_wheel_bytes:
        wheel_path.write_bytes(wheel_path.read_bytes() + b"tampered")

    return (mirror / "web").as_uri(), (mirror / "api").as_uri()


def _run_cmd(
    argv: list[str], *, cwd: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    clean_env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(cwd),
        "LANG": "en_US.UTF-8",
    }
    if "TMPDIR" in os.environ:
        clean_env["TMPDIR"] = os.environ["TMPDIR"]
    if extra_env:
        clean_env.update(extra_env)
    return subprocess.run(
        argv,
        cwd=cwd,
        env=clean_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _create_git_fixture(dest: Path) -> tuple[Path, str, str, str]:
    repo = dest / "upstream-git"
    repo.mkdir(parents=True)
    _git(repo, "init", "--quiet", "-b", "main")
    _write_fake_slimemold_tree(repo, "0.5.0")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "main commit 1")
    commit1 = _git(repo, "rev-parse", "HEAD")

    (repo / "marker.txt").write_text("second\n")
    _git(repo, "add", "marker.txt")
    _git(repo, "commit", "--quiet", "-m", "main commit 2")
    commit2 = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "--quiet", "-b", "feature", commit1)
    (repo / "feature.txt").write_text("side branch\n")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "--quiet", "-m", "non-main commit")
    non_main = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "--quiet", "main")
    return repo, commit1, commit2, non_main


def test_standalone_unpacked_folder_bootstrap_and_idempotent_install(tmp_path: Path) -> None:
    """Unpack ONLY src/slimemold/install/ alone (no outer scripts/metadata) and run with python -I."""
    pinned = _unpack_standalone_installer(tmp_path)
    empty_cwd = tmp_path / "unrelated-cwd"
    empty_cwd.mkdir()
    versions_dir = tmp_path / "site" / "tools" / "slimemold"
    bin_dir = tmp_path / "site" / "bin"
    mirror = tmp_path / "mirror"
    github_url, api_url = _publish_local_release(mirror, "0.4.0")

    fixed = [
        "--versions-dir",
        str(versions_dir),
        "--bin-dir",
        str(bin_dir),
        "--python",
        str(BASE_PYTHON),
        "--complete-marker",
        ".studio-tool-complete",
        "--repo",
        TEST_REPO_SLUG,
        "--github-url",
        github_url,
        "--github-api-url",
        api_url,
    ]

    empty = _run_cmd([str(BASE_PYTHON), "-I", str(pinned), *fixed, "status"], cwd=empty_cwd)
    assert empty.returncode == 0
    assert empty.stdout.strip() == "slimemold: not deployed"

    # Arbitrary unpacked directory name works with python -I -B from / with --help.
    help_res = _run_cmd([str(BASE_PYTHON), "-I", "-B", str(pinned), "--help"], cwd=Path("/"))
    assert help_res.returncode == 0
    assert "slimemold-install" in help_res.stdout

    # Bootstrap with SUDO_USER recorded in deploy.log and caller operands after --.
    boot = _run_cmd(
        [str(BASE_PYTHON), "-I", str(pinned), *fixed, "install", "--", "0.4.0"],
        cwd=empty_cwd,
        extra_env={"SUDO_USER": "deploy-caller"},
    )
    assert boot.returncode == 0, boot.stderr
    assert boot.stdout.strip() == "slimemold now at 0.4.0 (was nothing)"

    paths = InstallPaths(versions_dir, bin_dir, complete_marker_name=".studio-tool-complete")
    assert os.readlink(paths.current_link) == "0.4.0"
    assert not paths.previous_link.exists()
    assert os.readlink(paths.bin_link) == str(versions_dir / "current" / "bin" / "slimemold")
    assert paths.complete_marker("0.4.0").is_file()
    assert "deploy-caller slimemold none -> 0.4.0" in paths.deploy_log.read_text(encoding="utf-8")

    # Verify release identity (--version and health --json).
    ver = _run_cmd([str(paths.bin_link), "--version"], cwd=empty_cwd)
    assert ver.returncode == 0 and ver.stdout.strip() == "slimemold 0.4.0"
    health = json.loads(_run_cmd([str(paths.bin_link), "health", "--json"], cwd=empty_cwd).stdout)
    assert (health["version"], health["commit"]) == ("0.4.0", None)

    # Idempotent install works after mirror is removed and repairs missing bin link.
    shutil.rmtree(mirror)
    paths.bin_link.unlink()
    log_before = paths.deploy_log.read_text(encoding="utf-8")
    idem = _run_cmd(
        [str(BASE_PYTHON), "-I", str(pinned), *fixed, "install", "--", "0.4.0"],
        cwd=empty_cwd,
    )
    assert idem.returncode == 0, idem.stderr
    assert idem.stdout.strip() == "slimemold already at 0.4.0"
    assert paths.bin_link.is_symlink()
    assert paths.deploy_log.read_text(encoding="utf-8") == log_before


def test_main_commit_self_update_non_main_refusal_and_offline_rollback(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    mirror = tmp_path / "mirror"
    github_url, api_url = _publish_local_release(mirror, "0.4.0")
    req_file, wheelhouse = _build_mini_backend_wheelhouse(tmp_path)
    git_repo, _commit1, commit2, non_main = _create_git_fixture(tmp_path)
    paths = InstallPaths.from_prefix(prefix)
    install_version(
        paths,
        InstallTarget(release_version="0.4.0"),
        InstallSources(
            repo=TEST_REPO_SLUG,
            github_url=github_url,
            github_api_url=api_url,
            python=BASE_PYTHON,
        ),
    )

    fixed_main = [
        "--prefix",
        str(prefix),
        "--repo",
        TEST_REPO_SLUG,
        "--git-url",
        str(git_repo),
        "--build-requirements",
        str(req_file),
        "--build-find-links",
        str(wheelhouse),
    ]

    bad_branch = _run_cmd(
        [str(paths.bin_link), "self", *fixed_main, "install", "--", non_main],
        cwd=tmp_path,
    )
    assert bad_branch.returncode == 1
    assert "no commit" in bad_branch.stderr
    assert os.readlink(paths.current_link) == "0.4.0"

    _git(
        paths.source_cache,
        "fetch",
        "--quiet",
        str(git_repo),
        "refs/heads/feature:refs/heads/feature",
    )
    dropped = _run_cmd(
        [str(paths.bin_link), "self", *fixed_main, "install", "--", non_main],
        cwd=tmp_path,
    )
    assert dropped.returncode == 1
    assert "not on slimemold's main" in dropped.stderr
    assert os.readlink(paths.current_link) == "0.4.0"

    main_dir = f"main-{commit2[:12]}"
    up = _run_cmd([str(paths.bin_link), "self", *fixed_main, "install", "--"], cwd=tmp_path)
    assert up.returncode == 0, up.stderr
    assert up.stdout.strip() == f"slimemold now at {main_dir} (was 0.4.0)"
    assert os.readlink(paths.current_link) == main_dir
    assert os.readlink(paths.previous_link) == "0.4.0"
    assert paths.source_cache.is_dir()

    pyvenv_cfg = (paths.version_dir(main_dir) / "pyvenv.cfg").read_text(encoding="utf-8")
    assert "0.4.0" not in pyvenv_cfg
    assert (
        not (paths.version_dir(main_dir) / "bin" / "python")
        .resolve()
        .is_relative_to(paths.versions_dir.resolve())
    )

    ver_main = _run_cmd([str(paths.bin_link), "--version"], cwd=tmp_path)
    assert ver_main.returncode == 0 and ver_main.stdout.strip() == f"slimemold 0.5.0+{commit2[:12]}"
    health_main = json.loads(
        _run_cmd([str(paths.bin_link), "health", "--json"], cwd=tmp_path).stdout
    )
    assert (health_main["version"], health_main["commit"]) == (f"0.5.0+{commit2[:12]}", commit2)

    st = _run_cmd([str(paths.bin_link), "self", "--prefix", str(prefix), "status"], cwd=tmp_path)
    assert st.returncode == 0
    assert st.stdout.strip() == f"slimemold: {main_dir} (rollback to 0.4.0)"

    # Break current completely and roll back offline using previous/bin/slimemold.
    paths.command_path(main_dir).unlink()
    assert not paths.bin_link.exists()
    rb = _run_cmd(
        [
            str(paths.versions_dir / "previous" / "bin" / "slimemold"),
            "self",
            "--prefix",
            str(prefix),
            "rollback",
            "--",
        ],
        cwd=tmp_path,
    )
    assert rb.returncode == 0, rb.stderr
    assert rb.stdout.strip() == f"slimemold now at 0.4.0 (was {main_dir})"
    assert (
        _run_cmd([str(paths.bin_link), "--version"], cwd=tmp_path).stdout.strip()
        == "slimemold 0.4.0"
    )


def test_verification_failures_refuse_and_preserve_earlier_version(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    mirror = tmp_path / "mirror"
    github_url, api_url = _publish_local_release(mirror, "0.4.0")
    paths = InstallPaths.from_prefix(prefix)
    good_sources = InstallSources(
        repo=TEST_REPO_SLUG,
        github_url=github_url,
        github_api_url=api_url,
        python=BASE_PYTHON,
    )
    install_version(paths, InstallTarget(release_version="0.4.0"), good_sources)

    for label, spec, match in (
        ("corrupt-bytes", ReleaseSpec(corrupt_wheel_bytes=True), "sha256"),
        ("corrupt-sums", ReleaseSpec(corrupt_sums=True), "SHA256SUMS lists"),
        ("omit-digest", ReleaseSpec(omit_wheel_digest=True), "lists no sha256"),
        (
            "wrong-sdist-ver",
            ReleaseSpec(sdist_version_override="9.9.9"),
            "project version is '9.9.9'",
        ),
    ):
        bad_mirror = tmp_path / f"bad-{label}"
        bad_web, bad_api = _publish_local_release(bad_mirror, "0.5.0", spec)
        bad_sources = InstallSources(
            repo=TEST_REPO_SLUG,
            github_url=bad_web,
            github_api_url=bad_api,
            python=BASE_PYTHON,
        )
        with pytest.raises(InstallError, match=match):
            install_version(paths, InstallTarget(release_version="0.5.0"), bad_sources)
        assert not paths.version_dir("0.5.0").exists()
        assert os.readlink(paths.current_link) == "0.4.0"
        assert (
            _run_cmd([str(paths.bin_link), "--version"], cwd=tmp_path).stdout.strip()
            == "slimemold 0.4.0"
        )

    _req_file, wheelhouse = _build_mini_backend_wheelhouse(tmp_path)
    bad_reqs = tmp_path / "bad-build-requirements.txt"
    bad_reqs.write_text(f"mini-backend==1.0.0 --hash=sha256:{'0' * 64}\n")
    git_repo, _c1, c2, _nm = _create_git_fixture(tmp_path)
    bad_main_sources = InstallSources(
        repo=TEST_REPO_SLUG,
        git_url=str(git_repo),
        build_requirements=bad_reqs,
        build_find_links=wheelhouse,
        python=BASE_PYTHON,
    )
    with pytest.raises(InstallError, match="hash-pinned build requirements"):
        install_version(paths, InstallTarget(main_ref="origin/main"), bad_main_sources)
    assert not paths.version_dir(f"main-{c2[:12]}").exists()
    assert os.readlink(paths.current_link) == "0.4.0"


def test_restore_without_switching_activate_and_offline_standalone_recovery(tmp_path: Path) -> None:
    pinned = _unpack_standalone_installer(tmp_path)
    prefix = tmp_path / "prefix"
    mirror = tmp_path / "mirror"
    github_url, api_url = _publish_local_release(mirror, "0.4.0", ReleaseSpec(include_self=False))
    _publish_local_release(mirror, "0.5.0", ReleaseSpec(include_self=False))
    paths = InstallPaths.from_prefix(prefix)
    fixed = [
        "--prefix",
        str(prefix),
        "--repo",
        TEST_REPO_SLUG,
        "--github-url",
        github_url,
        "--github-api-url",
        api_url,
        "--python",
        str(BASE_PYTHON),
    ]

    r1 = _run_cmd(
        [str(BASE_PYTHON), "-I", str(pinned), *fixed, "install", "--", "0.4.0"], cwd=tmp_path
    )
    assert r1.returncode == 0, r1.stderr

    restored = _run_cmd(
        [str(BASE_PYTHON), "-I", str(pinned), *fixed, "restore", "--", "0.5.0"], cwd=tmp_path
    )
    assert restored.returncode == 0, restored.stderr
    assert restored.stdout.strip() == "slimemold 0.5.0 restored (current stays 0.4.0)"
    assert os.readlink(paths.current_link) == "0.4.0"
    assert not paths.previous_link.exists()
    assert paths.complete_marker("0.5.0").is_file()

    shutil.rmtree(mirror)
    act = _run_cmd(
        [str(BASE_PYTHON), "-I", str(pinned), "--prefix", str(prefix), "activate", "--", "0.5.0"],
        cwd=tmp_path,
    )
    assert act.returncode == 0, act.stderr
    assert os.readlink(paths.current_link) == "0.5.0"
    assert os.readlink(paths.previous_link) == "0.4.0"
    assert (
        _run_cmd([str(paths.bin_link), "--version"], cwd=tmp_path).stdout.strip()
        == "slimemold 0.5.0"
    )

    paths.command_path("0.5.0").unlink()
    rb = _run_cmd(
        [str(BASE_PYTHON), "-I", str(pinned), "--prefix", str(prefix), "rollback", "--"],
        cwd=tmp_path,
    )
    assert rb.returncode == 0, rb.stderr
    assert os.readlink(paths.current_link) == "0.4.0"
    assert (
        _run_cmd([str(paths.bin_link), "--version"], cwd=tmp_path).stdout.strip()
        == "slimemold 0.4.0"
    )


def _make_dummy_install(paths: InstallPaths, version: str, *, complete: bool, mtime: float) -> None:
    vdir = paths.version_dir(version)
    cmd = paths.command_path(version)
    cmd.parent.mkdir(parents=True, exist_ok=True)
    cmd.write_text(f"#!/bin/sh\necho 'slimemold {version}'\n", encoding="utf-8")
    cmd.chmod(0o755)
    if complete:
        paths.complete_marker(version).touch()
    os.utime(vdir, (mtime, mtime))


def test_pins_48h_retention_pruning_and_unrelated_files_untouched(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    paths = InstallPaths.from_prefix(prefix)
    paths.versions_dir.mkdir(parents=True)
    paths.bin_dir.mkdir(parents=True)

    sibling_bin = prefix / "tools" / "othertool" / "1.0.0" / "bin" / "othertool"
    sibling_bin.parent.mkdir(parents=True)
    sibling_bin.write_text("keep me\n")
    (prefix / "bin" / "othertool").symlink_to(sibling_bin)
    unrelated_file = paths.versions_dir / "README.local"
    unrelated_file.write_text("do not touch\n")
    unrelated_dir = paths.versions_dir / "custom-notes"
    unrelated_dir.mkdir()
    (unrelated_dir / "note.txt").write_text("keep\n")
    paths.source_cache.mkdir()
    (paths.source_cache / "HEAD").write_text("ref: refs/heads/main\n")

    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    base_ts = now.timestamp()
    _make_dummy_install(paths, "0.1.0", complete=True, mtime=base_ts - 600)
    _make_dummy_install(paths, "0.2.0", complete=True, mtime=base_ts - 500)
    _make_dummy_install(paths, "0.3.0", complete=True, mtime=base_ts - 400)
    _make_dummy_install(paths, "0.4.0", complete=True, mtime=base_ts - 300)
    _make_dummy_install(paths, "0.5.0", complete=True, mtime=base_ts - 200)
    _make_dummy_install(paths, "main-111111111111", complete=True, mtime=base_ts - 100)
    _make_dummy_install(paths, "9.9.9", complete=False, mtime=base_ts - 50)

    paths.deploy_log.write_text(
        format_deploy_log_entry(now - timedelta(hours=72), "user", "0.2.0", "0.3.0")
        + format_deploy_log_entry(now - timedelta(hours=10), "user", "0.3.0", "0.4.0"),
        encoding="utf-8",
    )
    os.symlink("0.4.0", paths.current_link)

    with pytest.raises(InstallError, match="is not installed"):
        activate_version(paths, "9.9.9", SwitchOptions(now=now))
    assert os.readlink(paths.current_link) == "0.4.0"

    result = activate_version(paths, "main-111111111111", SwitchOptions(pins=("0.1.0",), now=now))
    assert result.changed
    assert set(result.pruned) == {"0.2.0", "9.9.9"}

    assert paths.version_dir("main-111111111111").is_dir()
    assert paths.version_dir("0.4.0").is_dir()
    assert paths.version_dir("0.5.0").is_dir()
    assert paths.version_dir("0.3.0").is_dir()
    assert paths.version_dir("0.1.0").is_dir()
    assert not paths.version_dir("0.2.0").exists()
    assert not paths.version_dir("9.9.9").exists()
    assert paths.source_cache.is_dir()
    assert sibling_bin.is_file()
    assert unrelated_file.is_file()
    assert (unrelated_dir / "note.txt").is_file()


def test_lock_held_and_interrupted_install_recovery(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    mirror = tmp_path / "mirror"
    github_url, api_url = _publish_local_release(mirror, "0.4.0")
    _publish_local_release(mirror, "0.5.0")
    paths = InstallPaths.from_prefix(prefix)
    sources = InstallSources(
        repo=TEST_REPO_SLUG,
        github_url=github_url,
        github_api_url=api_url,
        python=BASE_PYTHON,
    )
    install_version(paths, InstallTarget(release_version="0.4.0"), sources)

    # 1. Live lock blocks concurrent install without touching .lock.
    with (
        acquire_install_lock(paths.lock_dir),
        pytest.raises(InstallError, match="another install of slimemold is running"),
    ):
        install_version(paths, InstallTarget(release_version="0.5.0"), sources)

    # 2. Unknown/stale mkdir lock is NEVER stolen; diagnosed with its exact path.
    paths.lock_dir.mkdir()
    with pytest.raises(InstallError, match=r"remove .*\.lock"):
        install_version(paths, InstallTarget(release_version="0.5.0"), sources)
    assert paths.lock_dir.is_dir()
    assert os.readlink(paths.current_link) == "0.4.0"

    # 3. After clearing the diagnosed .lock, an interrupted install's partial version dir
    # and stale .work.* dir are cleaned up and rebuilt cleanly while 0.4.0 stayed usable.
    paths.lock_dir.rmdir()
    incomplete_dir = paths.version_dir("0.5.0")
    incomplete_dir.mkdir()
    (incomplete_dir / "partial").write_text("half-written")
    stale_work = paths.versions_dir / ".work.abandoned"
    stale_work.mkdir()
    (stale_work / "junk").write_text("x")

    assert (
        _run_cmd([str(paths.bin_link), "--version"], cwd=tmp_path).stdout.strip()
        == "slimemold 0.4.0"
    )

    res = install_version(paths, InstallTarget(release_version="0.5.0"), sources)
    assert res.changed and res.version == "0.5.0"
    assert not paths.lock_dir.exists()
    assert not stale_work.exists()
    assert paths.complete_marker("0.5.0").is_file()
    assert (
        _run_cmd([str(paths.bin_link), "--version"], cwd=tmp_path).stdout.strip()
        == "slimemold 0.5.0"
    )


def test_install_and_restore_never_execute_or_import_installed_code_and_keep_legacy_releases(
    tmp_path: Path,
) -> None:
    pinned = _unpack_standalone_installer(tmp_path)
    prefix = tmp_path / "prefix"
    paths = InstallPaths.from_prefix(prefix)

    # 1. Legacy plain release (like 0.1.0, no runtime/_build.py) with poisoned __init__/cli
    # succeeds on restore AND install without ever importing or running installed code.
    rel_sentinel = tmp_path / "rel-invoked"
    rel_web, rel_api = _publish_local_release(
        tmp_path / "legacy-mirror",
        "0.1.0",
        ReleaseSpec(include_self=False, include_build_mod=False, poison_sentinel=rel_sentinel),
    )
    rel_fixed = [
        "--prefix",
        str(prefix),
        "--repo",
        TEST_REPO_SLUG,
        "--github-url",
        rel_web,
        "--github-api-url",
        rel_api,
        "--python",
        str(BASE_PYTHON),
    ]
    res_restore = _run_cmd(
        [str(BASE_PYTHON), "-I", "-B", str(pinned), *rel_fixed, "restore", "--", "0.1.0"],
        cwd=tmp_path,
    )
    assert res_restore.returncode == 0, res_restore.stderr
    assert not rel_sentinel.exists()
    assert paths.complete_marker("0.1.0").is_file()
    assert not paths.current_link.exists()

    # Fresh install of a poisoned 0.2.0 legacy release also never executes or imports it.
    rel2_sentinel = tmp_path / "rel2-invoked"
    rel2_web, rel2_api = _publish_local_release(
        tmp_path / "legacy-mirror-2",
        "0.2.0",
        ReleaseSpec(include_self=False, include_build_mod=False, poison_sentinel=rel2_sentinel),
    )
    rel2_fixed = [
        "--prefix",
        str(prefix),
        "--repo",
        TEST_REPO_SLUG,
        "--github-url",
        rel2_web,
        "--github-api-url",
        rel2_api,
        "--python",
        str(BASE_PYTHON),
    ]
    res_install = _run_cmd(
        [str(BASE_PYTHON), "-I", "-B", str(pinned), *rel2_fixed, "install", "--", "0.2.0"],
        cwd=tmp_path,
    )
    assert res_install.returncode == 0, res_install.stderr
    assert not rel2_sentinel.exists()
    assert os.readlink(paths.current_link) == "0.2.0"

    # 2. Main commit with poisoned __init__/cli never runs or imports installed code during
    # restore OR install, while git archive still expands ARCHIVED to the full commit SHA.
    req_file, wheelhouse = _build_mini_backend_wheelhouse(tmp_path)
    main_sentinel = tmp_path / "main-invoked"
    repo = tmp_path / "poison-main-repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "-b", "main")
    _write_fake_slimemold_tree(repo, "0.6.1", include_self=False)
    poison_code = (
        f"from pathlib import Path\n"
        f"Path({str(main_sentinel)!r}).write_text('INVOKED', encoding='utf-8')\n"
        f"raise SystemExit(99)\n"
    )
    (repo / "src/slimemold/__init__.py").write_text(poison_code, encoding="utf-8")
    (repo / "src/slimemold/cli.py").write_text(
        f"{poison_code}\ndef main():\n    raise SystemExit(99)\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "poisoned commit 1")
    commit1 = _git(repo, "rev-parse", "HEAD")

    (repo / "note.txt").write_text("second\n", encoding="utf-8")
    _git(repo, "add", "note.txt")
    _git(repo, "commit", "--quiet", "-m", "poisoned commit 2")
    commit2 = _git(repo, "rev-parse", "HEAD")

    main_fixed = [
        "--prefix",
        str(prefix),
        "--repo",
        TEST_REPO_SLUG,
        "--git-url",
        str(repo),
        "--build-requirements",
        str(req_file),
        "--build-find-links",
        str(wheelhouse),
        "--python",
        str(BASE_PYTHON),
    ]
    res_main_restore = _run_cmd(
        [
            str(BASE_PYTHON),
            "-I",
            "-B",
            str(pinned),
            *main_fixed,
            "restore",
            "--main",
            "--",
            commit1,
        ],
        cwd=tmp_path,
    )
    assert res_main_restore.returncode == 0, res_main_restore.stderr
    assert not main_sentinel.exists()
    assert paths.complete_marker(f"main-{commit1[:12]}").is_file()
    assert os.readlink(paths.current_link) == "0.2.0"

    res_main_install = _run_cmd(
        [
            str(BASE_PYTHON),
            "-I",
            "-B",
            str(pinned),
            *main_fixed,
            "install",
            "--main",
            "--",
            commit2,
        ],
        cwd=tmp_path,
    )
    assert res_main_install.returncode == 0, res_main_install.stderr
    assert not main_sentinel.exists()
    assert os.readlink(paths.current_link) == f"main-{commit2[:12]}"
    assert os.readlink(paths.previous_link) == "0.2.0"


def test_static_identity_and_malformed_main_toml_rejections_preserve_links_and_cleanup(
    tmp_path: Path,
) -> None:
    pinned = _unpack_standalone_installer(tmp_path)
    prefix = tmp_path / "prefix"
    paths = InstallPaths.from_prefix(prefix)
    good_web, good_api = _publish_local_release(tmp_path / "good-mirror", "0.4.0")
    install_version(
        paths,
        InstallTarget(release_version="0.4.0"),
        InstallSources(
            repo=TEST_REPO_SLUG,
            github_url=good_web,
            github_api_url=good_api,
            python=BASE_PYTHON,
        ),
    )
    log_before = paths.deploy_log.read_text(encoding="utf-8")
    bin_target_before = os.readlink(paths.bin_link)

    def _assert_untouched(bad_dir_name: str) -> None:
        assert not paths.version_dir(bad_dir_name).exists()
        assert not paths.lock_dir.exists()
        assert not list(paths.versions_dir.glob(".work.*"))
        assert os.readlink(paths.current_link) == "0.4.0"
        assert not paths.previous_link.exists()
        assert os.readlink(paths.bin_link) == bin_target_before
        assert paths.deploy_log.read_text(encoding="utf-8") == log_before

    # 1. Wrong wheel identities (missing command, wrong version, wrong entry point,
    #    non-canonical distribution name, wrong distribution, commit on release).
    for label, spec, err_match in (
        (
            "missing-command",
            ReleaseSpec(include_self=False, entry_point=None),
            "installed no slimemold command",
        ),
        (
            "wrong-meta-version",
            ReleaseSpec(include_self=False, wheel_metadata_version="0.4.9"),
            "installed slimemold version is '0.4.9'",
        ),
        (
            "wrong-entry-point",
            ReleaseSpec(include_self=False, entry_point="other.cli:main"),
            "installed slimemold entry point is 'other.cli:main'",
        ),
        (
            "wrong-name-case",
            ReleaseSpec(include_self=False, wheel_dist_name="SlimeMold"),
            "installed distribution name is 'SlimeMold', expected 'slimemold'",
        ),
        (
            "wrong-dist-name",
            ReleaseSpec(include_self=False, wheel_dist_name="otherpkg"),
            "installing wheel slimemold-0.5.0-py3-none-any.whl failed",
        ),
        (
            "unexpected-release-commit",
            ReleaseSpec(include_self=False, build_archived_value="a" * 40),
            "unexpectedly carries archive revision",
        ),
    ):
        bad_web, bad_api = _publish_local_release(tmp_path / f"bad-{label}", "0.5.0", spec)
        fixed = [
            "--prefix",
            str(prefix),
            "--repo",
            TEST_REPO_SLUG,
            "--github-url",
            bad_web,
            "--github-api-url",
            bad_api,
            "--python",
            str(BASE_PYTHON),
        ]
        for action in ("install", "restore"):
            res = _run_cmd(
                [str(BASE_PYTHON), "-I", "-B", str(pinned), *fixed, action, "--", "0.5.0"],
                cwd=tmp_path,
            )
            assert res.returncode == 1, f"{label}/{action}: {res.stdout} {res.stderr}"
            assert err_match in res.stderr
            assert "Traceback" not in res.stderr
            _assert_untouched("0.5.0")

    # 2. Main commit with unexpanded placeholder, wrong full revision (same 12-char prefix), and malformed TOML.
    req_file, wheelhouse = _build_mini_backend_wheelhouse(tmp_path)
    tamper_req, tamper_wheelhouse = _build_mini_backend_wheelhouse(
        tmp_path, tamper_archived_tail=True
    )
    for label, patch_mode, err_match in (
        ("unexpanded-archive", "no-gitattributes", "archive revision is"),
        ("wrong-full-revision", "same-prefix-sha", "archive revision is"),
        ("malformed-main-toml", "bad-toml", "invalid pyproject.toml"),
    ):
        repo = tmp_path / f"main-{label}"
        repo.mkdir()
        _git(repo, "init", "--quiet", "-b", "main")
        _write_fake_slimemold_tree(repo, "0.6.1", include_self=False)
        if patch_mode == "no-gitattributes":
            (repo / ".gitattributes").unlink()
        elif patch_mode == "bad-toml":
            (repo / "pyproject.toml").write_text("[project\nname = 'broken'\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "--quiet", "-m", f"case {label}")
        commit = _git(repo, "rev-parse", "HEAD")

        use_req = tamper_req if patch_mode == "same-prefix-sha" else req_file
        use_wh = tamper_wheelhouse if patch_mode == "same-prefix-sha" else wheelhouse
        main_fixed = [
            "--prefix",
            str(prefix),
            "--repo",
            TEST_REPO_SLUG,
            "--git-url",
            str(repo),
            "--build-requirements",
            str(use_req),
            "--build-find-links",
            str(use_wh),
            "--python",
            str(BASE_PYTHON),
        ]
        shutil.rmtree(paths.source_cache, ignore_errors=True)
        for action in ("install", "restore"):
            res = _run_cmd(
                [str(BASE_PYTHON), "-I", "-B", str(pinned), *main_fixed, action, "--main", "--"],
                cwd=tmp_path,
            )
            assert res.returncode == 1, f"{label}/{action}: {res.stdout} {res.stderr}"
            assert err_match in res.stderr
            assert "Traceback" not in res.stderr
            _assert_untouched(f"main-{commit[:12]}")
