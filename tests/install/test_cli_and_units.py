import hashlib
import io
import json
import os
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import threading
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest

from slimemold.cli import main as slimemold_main
from slimemold.install.cli import standalone_main
from slimemold.install.fetch import (
    _HttpsOnlyRedirectHandler,
    default_ssl_context,
    fetch_url,
    resolve_git_binary,
    safe_extract_sdist_metadata,
)
from slimemold.install.model import (
    InstallError,
    InstallPaths,
    InstallSources,
    UsageError,
    parse_release_digests,
    parse_sha256sums,
)
from slimemold.install.ops import (
    InstallTarget,
    SwitchOptions,
    _verify_installed_identity,
    atomic_relink,
    default_repo_slug,
    get_status,
    install_version,
    isolated_env,
    resolve_python,
    restore_version,
    rollback_version,
)

BASE_PYTHON = Path(getattr(sys, "_base_executable", sys.executable))
TEST_REPO_SLUG = "example/slimemold"


def _make_complete_dummy(paths: InstallPaths, version: str) -> None:
    cmd = paths.command_path(version)
    cmd.parent.mkdir(parents=True, exist_ok=True)
    cmd.write_text(f"#!/bin/sh\necho 'slimemold {version}'\n", encoding="utf-8")
    cmd.chmod(0o755)
    paths.complete_marker(version).touch()


@pytest.mark.parametrize("action", ["install", "restore"])
def test_main_complete_exact_commit_works_offline(
    tmp_path: Path, action: str, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = "a" * 40
    paths = InstallPaths.from_prefix(tmp_path / "prefix")
    version = f"main-{commit[:12]}"
    _make_complete_dummy(paths, version)
    build = paths.version_dir(version) / "lib/python3.13/site-packages/slimemold/runtime/_build.py"
    build.parent.mkdir(parents=True)
    build.write_text(f'ARCHIVED = "{commit}"\n')
    git = tmp_path / "git"
    git.write_text("#!/bin/sh\necho fetch-failed >&2\nexit 1\n")
    git.chmod(0o755)

    rc = standalone_main(
        [
            "--prefix",
            str(tmp_path / "prefix"),
            "--repo",
            TEST_REPO_SLUG,
            "--git",
            str(git),
            action,
            "--main",
            "--",
            commit,
        ]
    )

    assert rc == 0
    assert version in capsys.readouterr().out
    if action == "install":
        assert os.readlink(paths.current_link) == version
    else:
        assert not paths.current_link.exists()


@pytest.mark.parametrize("case", ["incomplete", "different-commit", "missing-record", "short-ref"])
def test_main_without_matching_complete_record_fetches(
    tmp_path: Path, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = "a" * 40
    paths = InstallPaths.from_prefix(tmp_path / "prefix")
    version = f"main-{commit[:12]}"
    _make_complete_dummy(paths, version)
    build = paths.version_dir(version) / "lib/python3.13/site-packages/slimemold/runtime/_build.py"
    build.parent.mkdir(parents=True)
    if case != "missing-record":
        recorded = "a" * 12 + "b" * 28 if case == "different-commit" else commit
        build.write_text(f'ARCHIVED = "{recorded}"\n')
    if case == "incomplete":
        paths.complete_marker(version).unlink()
    git = tmp_path / "git"
    git.write_text(
        '#!/bin/sh\ncase "$*" in *fetch*) echo fetch-failed >&2; exit 1;; esac\nexit 0\n'
    )
    git.chmod(0o755)
    target = commit[:12] if case == "short-ref" else commit

    rc = standalone_main(
        [
            "--prefix",
            str(tmp_path / "prefix"),
            "--repo",
            TEST_REPO_SLUG,
            "--git",
            str(git),
            "restore",
            "--main",
            "--",
            target,
        ]
    )

    assert rc == 1
    assert "could not fetch slimemold's main: fetch-failed" in capsys.readouterr().err


def test_slimemold_self_cli_fixed_options_separator_and_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    versions_dir = tmp_path / "tools" / "slimemold"
    bin_dir = tmp_path / "bin"
    paths = InstallPaths(versions_dir, bin_dir)
    fixed = ["--versions-dir", str(versions_dir), "--bin-dir", str(bin_dir)]

    # Empty status (text + JSON).
    assert slimemold_main(["self", *fixed, "status"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold: not deployed"

    assert slimemold_main(["self", *fixed, "status", "--json"]) == 0
    empty_doc = json.loads(capsys.readouterr().out)
    assert empty_doc["current"] is None
    assert empty_doc["installed"] == []

    # Rollback and activate fail cleanly (exit 1) when not installed.
    assert slimemold_main(["self", *fixed, "rollback", "--"]) == 1
    assert "is not installed" in capsys.readouterr().err
    assert slimemold_main(["self", *fixed, "activate", "--", "0.4.0"]) == 1
    assert "is not installed" in capsys.readouterr().err

    # Caller options after -- cannot override fixed options (exit 2).
    for bad_argv in (
        ["self", *fixed, "install", "--", "--python=/evil/python", "0.4.0"],
        ["self", *fixed, "install", "--", "--versions-dir=/tmp/evil", "0.4.0"],
        ["self", *fixed, "install", "--", "--complete-marker=.other", "0.4.0"],
        ["self", *fixed, "install", "--", "--k=0.4.0", "0.4.0"],
        ["self", "--ver", str(versions_dir), "--bin-dir", str(bin_dir), "status"],
        ["self", "--prefix", str(tmp_path), *fixed, "status"],
        ["self", "status"],
        ["self", *fixed, "restore", "--"],
    ):
        assert slimemold_main(bad_argv) == 2
        assert capsys.readouterr().err

    # Populate two complete builds and one incomplete build.
    _make_complete_dummy(paths, "0.4.0")
    _make_complete_dummy(paths, "0.5.0")
    paths.version_dir("9.9.9").mkdir(parents=True)

    assert slimemold_main(["self", *fixed, "activate", "--", "0.4.0"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold now at 0.4.0 (was nothing)"

    assert slimemold_main(["self", *fixed, "rollback", "--"]) == 1
    assert "no earlier install" in capsys.readouterr().err

    assert slimemold_main(["self", *fixed, "activate", "--", "0.4.0"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold already at 0.4.0"

    assert slimemold_main(["self", *fixed, "activate", "--", "0.5.0", "--keep=0.4.0"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold now at 0.5.0 (was 0.4.0)"

    assert slimemold_main(["self", *fixed, "status"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold: 0.5.0 (rollback to 0.4.0)"

    assert slimemold_main(["self", *fixed, "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert (doc["current"], doc["previous"]) == ("0.5.0", "0.4.0")
    assert [row["version"] for row in doc["installed"]] == ["0.4.0", "0.5.0"]

    assert standalone_main([*fixed, "rollback", "--"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold now at 0.4.0 (was 0.5.0)"


def test_configurable_complete_marker_and_rollback_missing_previous(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    paths = InstallPaths.from_prefix(prefix, complete_marker_name=".custom-done")
    _make_complete_dummy(paths, "0.4.0")
    _make_complete_dummy(paths, "0.5.0")

    rc = slimemold_main(
        ["self", "--prefix", str(prefix), "--complete-marker", ".custom-done", "activate", "0.4.0"]
    )
    assert rc == 0
    rc2 = slimemold_main(
        ["self", "--prefix", str(prefix), "--complete-marker", ".custom-done", "activate", "0.5.0"]
    )
    assert rc2 == 0
    assert paths.complete_marker("0.4.0").name == ".custom-done"

    paths.complete_marker("0.4.0").unlink()
    with pytest.raises(InstallError, match="no longer installed"):
        rollback_version(paths)


def test_isolated_env_ignores_caller_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://evil.invalid:8080")
    monkeypatch.setenv("PIP_INDEX_URL", "https://evil.invalid/simple")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "evil.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path / "evil-home"))
    paths = InstallPaths.from_prefix(tmp_path / "prefix")
    env = isolated_env(paths)
    assert env["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert env["HOME"] == str(paths.home_dir)
    assert env["PIP_CONFIG_FILE"] == "/dev/null"
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert "HTTP_PROXY" not in env
    assert "PIP_INDEX_URL" not in env


def test_default_repo_slug_resolve_python_and_git_guards(tmp_path: Path) -> None:
    source_root = tmp_path / "src-root"
    source_root.mkdir()
    (source_root / "pyproject.toml").write_text(
        '[project]\nname = "slimemold"\n[project.urls]\nRepository = "https://github.com/org/repo"\n',
        encoding="utf-8",
    )
    assert default_repo_slug(source_root) == "org/repo"
    assert "/" in default_repo_slug()

    versions_dir = tmp_path / "tools" / "slimemold"
    versions_dir.mkdir(parents=True)
    inside_py = versions_dir / "0.4.0" / "bin" / "python"
    inside_py.parent.mkdir(parents=True)
    inside_py.write_text("#!/bin/sh\nexit 0\n")
    inside_py.chmod(0o755)
    with pytest.raises(InstallError, match="refusing to create a new venv from Python inside"):
        resolve_python(inside_py, versions_dir)

    with pytest.raises(InstallError, match="not executable"):
        resolve_python(tmp_path / "no-such-python", versions_dir)

    old_py = tmp_path / "python312"
    old_py.write_text("#!/bin/sh\necho 3.12\n")
    old_py.chmod(0o755)
    with pytest.raises(InstallError, match=r"Python 3\.13\+ is required"):
        resolve_python(old_py, versions_dir)

    assert resolve_python(BASE_PYTHON, versions_dir) == BASE_PYTHON
    assert Path(resolve_git_binary()).is_file()
    with pytest.raises(InstallError, match="git binary is not executable"):
        resolve_git_binary(tmp_path / "no-git")


def test_atomic_relink_refuses_non_symlinks_and_noop_on_match(tmp_path: Path) -> None:
    real_dir = tmp_path / "not-a-link"
    real_dir.mkdir()
    with pytest.raises(InstallError, match="refusing to replace non-symlink"):
        atomic_relink(real_dir, "0.4.0")

    regular_file = tmp_path / "regular-file"
    regular_file.write_text("keep\n")
    with pytest.raises(InstallError, match="refusing to replace non-symlink"):
        atomic_relink(regular_file, "0.4.0")
    assert regular_file.read_text() == "keep\n"

    link = tmp_path / "current"
    atomic_relink(link, "0.4.0")
    inode_before = os.lstat(link).st_ino
    atomic_relink(link, "0.4.0")
    assert os.lstat(link).st_ino == inode_before


def test_fetch_https_redirect_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _HttpsOnlyRedirectHandler()
    req = urllib.request.Request("https://example.test/start")
    with pytest.raises(InstallError, match="non-https redirect"):
        handler.redirect_request(
            req, io.BytesIO(), 302, "Found", Message(), "http://example.test/x"
        )
    with pytest.raises(InstallError, match="non-https redirect"):
        handler.redirect_request(req, io.BytesIO(), 302, "Found", Message(), "file:///etc/passwd")

    with pytest.raises(InstallError, match="file not found"):
        fetch_url((tmp_path / "missing").as_uri(), tmp_path / "out")

    attempts = {"count": 0}

    class _FakeResponse(io.BytesIO):
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _FakeOpener:
        def open(self, _req: Any, timeout: float = 60.0) -> _FakeResponse:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise urllib.error.HTTPError(
                    "https://example.test/a", 503, "Unavailable", Message(), None
                )
            return _FakeResponse(b"hello-https")

    captured_handlers: list[object] = []

    def _capture_opener(*handlers: object) -> _FakeOpener:
        captured_handlers.clear()
        captured_handlers.extend(handlers)
        return _FakeOpener()

    monkeypatch.setenv("HTTPS_PROXY", "http://attacker.invalid:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://attacker.invalid:8080")
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/attacker.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/nonexistent/attacker-certs")
    monkeypatch.setattr(urllib.request, "build_opener", _capture_opener)
    monkeypatch.setattr("slimemold.install.fetch.time.sleep", lambda _s: None)
    dest = tmp_path / "downloaded"
    fetch_url("https://example.test/a", dest, retries=1)
    assert dest.read_bytes() == b"hello-https"
    assert attempts["count"] == 2

    proxy_handlers = [h for h in captured_handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert len(proxy_handlers) == 1 and getattr(proxy_handlers[0], "proxies", None) == {}
    https_handlers = [h for h in captured_handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(https_handlers) == 1
    ctx = default_ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2

    class _NotFoundOpener:
        def open(self, _req: Any, timeout: float = 60.0) -> _FakeResponse:
            raise urllib.error.HTTPError(
                "https://example.test/404", 404, "Not Found", Message(), None
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: _NotFoundOpener())
    with pytest.raises(InstallError, match="HTTP 404"):
        fetch_url("https://example.test/404", tmp_path / "missing404", retries=2)


class _UnixTcpCompatSocket(socket.socket):
    def setsockopt(self, *args: Any) -> None:
        if len(args) >= 2 and args[0] == socket.IPPROTO_TCP and args[1] == socket.TCP_NODELAY:
            return
        super().setsockopt(*args)


@dataclass(frozen=True)
class _SelfSignedEndpoint:
    cert: Path
    capath: Path
    server_ctx: ssl.SSLContext


def _run_openssl(args: list[str]) -> str:
    openssl_bin = shutil.which("openssl")
    assert openssl_bin is not None, "openssl CLI is required on PATH for TLS tests"
    proc = subprocess.run(
        [openssl_bin, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=True,
    )
    return proc.stdout.strip()


def _make_self_signed_endpoint(root: Path, name: str, hostname: str) -> _SelfSignedEndpoint:
    root.mkdir(parents=True, exist_ok=True)
    cnf = root / f"{name}.cnf"
    cnf.write_text(
        "[req]\ndistinguished_name = dn\nx509_extensions = v3\nprompt = no\n"
        f"[dn]\nCN = Test {name}\n"
        f"[v3]\nsubjectAltName = DNS:{hostname}\n"
        "basicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,digitalSignature,keyEncipherment,keyCertSign\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid:always\n",
        encoding="utf-8",
    )
    key, cert = root / f"{name}.key", root / f"{name}.pem"
    _run_openssl(
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-config",
            str(cnf),
        ]
    )
    capath = root / f"{name}-capath"
    capath.mkdir()
    subj_hash = _run_openssl(["x509", "-subject_hash", "-noout", "-in", str(cert)])
    (capath / f"{subj_hash}.0").symlink_to(cert)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert), str(key))
    return _SelfSignedEndpoint(cert=cert, capath=capath, server_ctx=server_ctx)


def _serve_single_tls_http(server_sock: socket.socket, server_ctx: ssl.SSLContext) -> None:
    body = b"verified-tls-payload"
    response = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(body)}\r\n".encode("ascii")
        + b"Connection: close\r\n\r\n"
        + body
    )
    try:
        with server_ctx.wrap_socket(server_sock, server_side=True) as tls_sock:
            tls_sock.recv(4096)
            tls_sock.sendall(response)
    except OSError:
        pass
    finally:
        server_sock.close()


def _fetch_over_inprocess_tls(
    monkeypatch: pytest.MonkeyPatch,
    server_ctx: ssl.SSLContext,
    url: str,
    dest: Path,
    *,
    expect_error: str | None = None,
) -> list[tuple[str, int]]:
    seen_addrs: list[tuple[str, int]] = []
    threads: list[threading.Thread] = []

    def _fake_create_connection(
        address: tuple[str, int],
        timeout: object = None,
        source_address: tuple[str, int] | None = None,
    ) -> socket.socket:
        del source_address
        seen_addrs.append(address)
        sock_timeout = float(timeout) if isinstance(timeout, (int, float)) else 5.0
        raw_client, server_sock = socket.socketpair()
        client_sock = _UnixTcpCompatSocket(fileno=raw_client.detach())
        client_sock.settimeout(sock_timeout)
        server_sock.settimeout(sock_timeout)
        thread = threading.Thread(
            target=_serve_single_tls_http,
            args=(server_sock, server_ctx),
            daemon=True,
        )
        thread.start()
        threads.append(thread)
        return client_sock

    monkeypatch.setattr(socket, "create_connection", _fake_create_connection)
    try:
        if expect_error is None:
            fetch_url(url, dest, retries=0, timeout=5.0)
        else:
            with pytest.raises(InstallError, match=expect_error):
                fetch_url(url, dest, retries=0, timeout=5.0)
    finally:
        for thread in threads:
            thread.join(timeout=5.0)
            assert not thread.is_alive()
    return seen_addrs


def test_default_ssl_context_and_fetch_tls_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tls_dir = tmp_path / "tls"
    trusted = _make_self_signed_endpoint(tls_dir, "trusted", "example.test")
    untrusted = _make_self_signed_endpoint(tls_dir, "untrusted", "example.test")

    monkeypatch.setenv("HTTPS_PROXY", "http://attacker.invalid:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://attacker.invalid:8080")
    monkeypatch.setenv("ALL_PROXY", "http://attacker.invalid:8080")
    monkeypatch.setenv("SSL_CERT_FILE", str(untrusted.cert))
    monkeypatch.setenv("SSL_CERT_DIR", str(untrusted.capath))

    def _set_openssl_paths(cafile: Path, capath: Path) -> None:
        monkeypatch.setattr(
            ssl,
            "get_default_verify_paths",
            lambda: SimpleNamespace(
                cafile=str(untrusted.cert),
                capath=str(untrusted.capath),
                openssl_cafile_env="SSL_CERT_FILE",
                openssl_cafile=str(cafile),
                openssl_capath_env="SSL_CERT_DIR",
                openssl_capath=str(capath),
            ),
        )

    assert _fetch_over_inprocess_tls(
        monkeypatch,
        untrusted.server_ctx,
        "https://example.test/host-bad",
        tmp_path / "host-bad",
        expect_error="CERTIFICATE_VERIFY_FAILED",
    ) == [("example.test", 443)]

    missing_ca = tmp_path / "missing-ca.pem"
    missing_capath = tmp_path / "missing-capath"
    for mode, cafile, capath in (
        ("capath", missing_ca, trusted.capath),
        ("cafile", trusted.cert, missing_capath),
    ):
        _set_openssl_paths(cafile, capath)
        out = tmp_path / f"{mode}-ok"
        assert _fetch_over_inprocess_tls(
            monkeypatch, trusted.server_ctx, "https://example.test/ok", out
        ) == [("example.test", 443)]
        assert out.read_bytes() == b"verified-tls-payload"
        assert _fetch_over_inprocess_tls(
            monkeypatch,
            trusted.server_ctx,
            "https://wrong-host.test/ok",
            tmp_path / f"{mode}-wrong-host",
            expect_error="CERTIFICATE_VERIFY_FAILED",
        ) == [("wrong-host.test", 443)]
        assert _fetch_over_inprocess_tls(
            monkeypatch,
            untrusted.server_ctx,
            "https://example.test/bad",
            tmp_path / f"{mode}-bad",
            expect_error="CERTIFICATE_VERIFY_FAILED",
        ) == [("example.test", 443)]

    _set_openssl_paths(missing_ca, missing_capath)
    with pytest.raises(InstallError, match="no system TLS CA trust store found"):
        default_ssl_context()


def test_parse_errors_for_digests_and_sha256sums(tmp_path: Path) -> None:
    with pytest.raises(InstallError, match="not valid JSON"):
        parse_release_digests(b"{bad")
    with pytest.raises(InstallError, match="lists no assets"):
        parse_release_digests(b"{}")
    with pytest.raises(InstallError, match="unreadable SHA256SUMS"):
        parse_sha256sums("not-a-valid-line\n")
    with pytest.raises(InstallError, match="conflicting hashes"):
        parse_sha256sums(f"{'a' * 64}  a.whl\n{'b' * 64}  a.whl\n")

    bad_sdist = tmp_path / "bad.tar.gz"
    bad_sdist.write_bytes(b"not-a-tar")
    with pytest.raises(InstallError, match="could not read"):
        safe_extract_sdist_metadata(bad_sdist, "0.6.1", tmp_path / "out")


def _build_minimal_release_mirror(
    tmp_path: Path, version: str, *, dependencies: str = "[]"
) -> tuple[str, str]:
    mirror = tmp_path / f"mirror-{version}"
    dl_dir = mirror / "web" / TEST_REPO_SLUG / "releases" / "download" / f"v{version}"
    api_dir = mirror / "api" / "repos" / TEST_REPO_SLUG / "releases" / "tags"
    dl_dir.mkdir(parents=True)
    api_dir.mkdir(parents=True)

    wheel_name = f"slimemold-{version}-py3-none-any.whl"
    wheel_path = dl_dir / wheel_name
    dist_info = f"slimemold-{version}.dist-info"
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("slimemold/__init__.py", "")
        zf.writestr(
            "slimemold/cli.py",
            f"import sys\ndef main():\n    if '--version' in sys.argv:\n        print('slimemold {version}')\n",
        )
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: slimemold\nVersion: {version}\n",
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(
            f"{dist_info}/entry_points.txt", "[console_scripts]\nslimemold = slimemold.cli:main\n"
        )
        zf.writestr(f"{dist_info}/RECORD", f"{dist_info}/RECORD,,\n")

    sdist_name = f"slimemold-{version}.tar.gz"
    sdist_path = dl_dir / sdist_name
    pyproject_bytes = (
        f'[project]\nname = "slimemold"\nversion = "{version}"\ndependencies = {dependencies}\n'
    ).encode()
    with tarfile.open(sdist_path, "w:gz") as tf:
        info = tarfile.TarInfo(name=f"slimemold-{version}/pyproject.toml")
        info.size = len(pyproject_bytes)
        tf.addfile(info, io.BytesIO(pyproject_bytes))

    wheel_sha = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    sdist_sha = hashlib.sha256(sdist_path.read_bytes()).hexdigest()
    (api_dir / f"v{version}").write_text(
        json.dumps(
            {
                "assets": [
                    {"name": wheel_name, "digest": f"sha256:{wheel_sha}"},
                    {"name": sdist_name, "digest": f"sha256:{sdist_sha}"},
                ]
            }
        )
    )
    return (mirror / "web").as_uri(), (mirror / "api").as_uri()


def test_in_process_cli_restore_install_and_refuse_runtime_deps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    web_uri, api_uri = _build_minimal_release_mirror(tmp_path, "0.7.0")
    bad_web, bad_api = _build_minimal_release_mirror(tmp_path, "0.7.1", dependencies='["requests"]')
    prefix = tmp_path / "prefix"
    fixed = [
        "--prefix",
        str(prefix),
        "--repo",
        TEST_REPO_SLUG,
        "--github-url",
        web_uri,
        "--github-api-url",
        api_uri,
        "--python",
        str(BASE_PYTHON),
    ]

    assert slimemold_main(["self", *fixed, "restore", "--", "0.7.0"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold 0.7.0 restored (current stays nothing)"
    status = get_status(InstallPaths.from_prefix(prefix))
    assert status.current is None
    assert len(status.installed) == 1 and status.installed[0].complete

    assert slimemold_main(["self", *fixed, "install", "--", "0.7.0"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold now at 0.7.0 (was nothing)"
    assert stat.S_ISLNK(os.lstat(InstallPaths.from_prefix(prefix).bin_link).st_mode)

    # Zero-dependency installer refuses a release declaring runtime dependencies.
    rc_bad = slimemold_main(
        [
            "self",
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
            "install",
            "--",
            "0.7.1",
        ]
    )
    assert rc_bad == 1
    assert "runtime dependencies" in capsys.readouterr().err
    assert os.readlink(InstallPaths.from_prefix(prefix).current_link) == "0.7.0"

    res = restore_version(
        InstallPaths.from_prefix(prefix),
        InstallTarget(release_version="0.7.0"),
        InstallSources(repo=TEST_REPO_SLUG, github_url=web_uri, github_api_url=api_uri),
    )
    assert res.already_installed and res.current == "0.7.0"
    with pytest.raises(UsageError, match="specify either"):
        install_version(
            InstallPaths.from_prefix(prefix),
            InstallTarget(),
            InstallSources(repo=TEST_REPO_SLUG),
            SwitchOptions(),
        )


def test_interrupt_before_and_after_current_replace_reports_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix = tmp_path / "prefix"
    paths = InstallPaths.from_prefix(prefix)
    _make_complete_dummy(paths, "0.2.0")
    _make_complete_dummy(paths, "0.1.0")
    assert standalone_main(["--prefix", str(prefix), "activate", "--", "0.2.0"]) == 0
    capsys.readouterr()

    real_replace = os.replace

    def _interrupt_before(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == paths.current_link:
            raise KeyboardInterrupt
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _interrupt_before)
    rc_before = standalone_main(["--prefix", str(prefix), "activate", "--", "0.1.0"])
    err_before = capsys.readouterr().err
    assert rc_before == 130
    assert "current unchanged" in err_before
    assert os.readlink(paths.current_link) == "0.2.0"
    assert not paths.lock_dir.exists()

    def _interrupt_after(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        real_replace(src, dst)
        if Path(dst) == paths.current_link:
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", _interrupt_after)
    rc_after = standalone_main(["--prefix", str(prefix), "activate", "--", "0.1.0"])
    err_after = capsys.readouterr().err
    assert rc_after == 130
    assert "interrupted after current was switched to 0.1.0" in err_after
    assert os.readlink(paths.current_link) == "0.1.0"
    assert not paths.lock_dir.exists()


def test_non_link_occupants_refused_before_switch_and_post_switch_errors_report_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Directory OR regular file at previous/bin_link is refused BEFORE touching current.
    for occupant in ("dir", "file"):
        prefix = tmp_path / f"occ-{occupant}"
        paths = InstallPaths.from_prefix(prefix)
        _make_complete_dummy(paths, "0.2.0")
        _make_complete_dummy(paths, "0.1.0")
        assert standalone_main(["--prefix", str(prefix), "activate", "--", "0.2.0"]) == 0
        capsys.readouterr()

        if occupant == "dir":
            paths.previous_link.mkdir()
        else:
            paths.previous_link.write_text("do-not-overwrite\n")

        rc = standalone_main(["--prefix", str(prefix), "activate", "--", "0.1.0"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "refusing to replace non-symlink" in err
        assert "current was switched" not in err
        assert os.readlink(paths.current_link) == "0.2.0"
        if occupant == "file":
            assert paths.previous_link.read_text() == "do-not-overwrite\n"

    # Unreadable deploy.log during post-switch prune reports that current already switched.
    prefix2 = tmp_path / "post-switch-err"
    paths2 = InstallPaths.from_prefix(prefix2)
    _make_complete_dummy(paths2, "0.2.0")
    _make_complete_dummy(paths2, "0.1.0")
    assert standalone_main(["--prefix", str(prefix2), "activate", "--", "0.2.0"]) == 0
    capsys.readouterr()
    paths2.deploy_log.write_bytes(b"\xff\xfeinvalid-utf8\n")

    rc2 = standalone_main(["--prefix", str(prefix2), "activate", "--", "0.1.0"])
    err2 = capsys.readouterr().err
    assert rc2 == 1
    assert "current was switched to 0.1.0" in err2
    assert os.readlink(paths2.current_link) == "0.1.0"

    # Even an InstallError raised after current switched is reported with the active target.
    prefix3 = tmp_path / "post-switch-install-err"
    paths3 = InstallPaths.from_prefix(prefix3)
    _make_complete_dummy(paths3, "0.2.0")
    _make_complete_dummy(paths3, "0.1.0")
    assert standalone_main(["--prefix", str(prefix3), "activate", "--", "0.2.0"]) == 0
    capsys.readouterr()

    def _boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise InstallError("simulated post-switch failure")

    monkeypatch.setattr("slimemold.install.ops._prune_locked", _boom)
    rc3 = standalone_main(["--prefix", str(prefix3), "activate", "--", "0.1.0"])
    err3 = capsys.readouterr().err
    assert rc3 == 1
    assert "current was switched to 0.1.0" in err3
    assert os.readlink(paths3.current_link) == "0.1.0"


def test_protected_incomplete_target_is_never_deleted_on_install_or_restore(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prefix = tmp_path / "prefix"
    paths = InstallPaths.from_prefix(prefix)
    _make_complete_dummy(paths, "0.1.0")
    _make_complete_dummy(paths, "0.2.0")
    assert standalone_main(["--prefix", str(prefix), "activate", "--", "0.1.0"]) == 0
    capsys.readouterr()

    missing_uri = (tmp_path / "no-mirror").as_uri()
    base_fixed = [
        "--prefix",
        str(prefix),
        "--repo",
        TEST_REPO_SLUG,
        "--github-url",
        missing_uri,
        "--github-api-url",
        missing_uri,
        "--python",
        str(BASE_PYTHON),
    ]

    # Case 1: current -> 0.1.0 with completion marker removed; install & restore MUST refuse
    # without deleting 0.1.0 or dangling current.
    paths.complete_marker("0.1.0").unlink()
    for action in ("install", "restore"):
        rc = standalone_main([*base_fixed, action, "--", "0.1.0", "--keep=0.1.0"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "refusing to replace existing 0.1.0" in err
        assert "current" in err
        assert paths.command_path("0.1.0").is_file()
        assert os.readlink(paths.current_link) == "0.1.0"

    # Case 2: current -> 0.2.0, pinned 0.1.0 lacks marker (or different --complete-marker);
    # install & restore MUST refuse without deleting 0.1.0.
    assert (
        standalone_main(["--prefix", str(prefix), "activate", "--", "0.2.0", "--keep=0.1.0"]) == 0
    )
    capsys.readouterr()
    assert paths.command_path("0.1.0").is_file()
    for action in ("install", "restore"):
        rc = standalone_main([*base_fixed, action, "--", "0.1.0", "--keep=0.1.0"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "refusing to replace existing 0.1.0" in err
        assert "pinned with --keep" in err
        assert paths.command_path("0.1.0").is_file()

    # Case 3: different --complete-marker makes valid current 0.2.0 look incomplete;
    # MUST refuse without deleting 0.2.0.
    rc_marker = standalone_main(
        [*base_fixed, "--complete-marker", ".other-marker", "install", "--", "0.2.0"]
    )
    err_marker = capsys.readouterr().err
    assert rc_marker == 1
    assert "refusing to replace existing 0.2.0" in err_marker
    assert paths.command_path("0.2.0").is_file()
    assert os.readlink(paths.current_link) == "0.2.0"


def test_noncanonical_links_refused_before_mutation_while_dangling_canonical_remains_usable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    web_uri, api_uri = _build_minimal_release_mirror(tmp_path, "0.9.9")

    for label, use_abs in (("dot-slash", False), ("absolute", True)):
        prefix = tmp_path / f"noncanon-{label}"
        paths = InstallPaths.from_prefix(prefix)
        _make_complete_dummy(paths, "0.1.0")
        os.utime(paths.version_dir("0.1.0"), (1_000_000, 1_000_000))
        for minor in range(2, 8):
            ver = f"0.{minor}.0"
            _make_complete_dummy(paths, ver)
            os.utime(paths.version_dir(ver), (2_000_000 + minor * 100, 2_000_000 + minor * 100))
        link_target = str(paths.version_dir("0.1.0")) if use_abs else "./0.1.0"
        os.symlink(link_target, paths.current_link)

        # activate refuses non-canonical current before switching or pruning 0.1.0.
        rc_act = standalone_main(["--prefix", str(prefix), "activate", "--", "0.2.0"])
        err_act = capsys.readouterr().err
        assert rc_act == 1
        assert "non-canonical target" in err_act
        assert os.readlink(paths.current_link) == link_target
        assert paths.command_path("0.1.0").is_file()
        assert not paths.previous_link.exists()

        # reinstall / restore of incomplete 0.1.0 also refuses before touching 0.1.0.
        paths.complete_marker("0.1.0").unlink()
        for action in ("install", "restore"):
            rc = standalone_main(
                [
                    "--prefix",
                    str(prefix),
                    "--repo",
                    TEST_REPO_SLUG,
                    "--github-url",
                    web_uri,
                    "--github-api-url",
                    api_uri,
                    "--python",
                    str(BASE_PYTHON),
                    action,
                    "--",
                    "0.1.0",
                ]
            )
            err = capsys.readouterr().err
            assert rc == 1
            assert "non-canonical target" in err
            assert paths.command_path("0.1.0").is_file()

        # status remains read-only usable so the operator can inspect the bad link.
        assert standalone_main(["--prefix", str(prefix), "status"]) == 0
        assert f"slimemold: {link_target}" in capsys.readouterr().out

    # Dangling canonical link (current -> 0.9.9 where 0.9.9 is absent) keeps status,
    # restore, and activate usable.
    dangling_prefix = tmp_path / "dangling-canon"
    dpaths = InstallPaths.from_prefix(dangling_prefix)
    _make_complete_dummy(dpaths, "0.2.0")
    os.symlink("0.9.9", dpaths.current_link)

    assert standalone_main(["--prefix", str(dangling_prefix), "status"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold: 0.9.9"

    rc_rest = standalone_main(
        [
            "--prefix",
            str(dangling_prefix),
            "--repo",
            TEST_REPO_SLUG,
            "--github-url",
            web_uri,
            "--github-api-url",
            api_uri,
            "--python",
            str(BASE_PYTHON),
            "restore",
            "--",
            "0.9.9",
        ]
    )
    assert rc_rest == 0
    assert capsys.readouterr().out.strip() == "slimemold 0.9.9 restored (current stays 0.9.9)"
    assert dpaths.complete_marker("0.9.9").is_file()

    assert standalone_main(["--prefix", str(dangling_prefix), "activate", "--", "0.2.0"]) == 0
    assert capsys.readouterr().out.strip() == "slimemold now at 0.2.0 (was 0.9.9)"


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_switch_defers_signal_across_previous_and_log_and_sighup_cleans_up(
    sig: signal.Signals,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix = tmp_path / f"sig-{sig.name}"
    paths = InstallPaths.from_prefix(prefix)
    for idx, ver in enumerate(("0.1.0", "0.2.0", "0.3.0", "0.4.0", "0.5.0")):
        _make_complete_dummy(paths, ver)
        os.utime(paths.version_dir(ver), (1_000_000 + idx * 100, 1_000_000 + idx * 100))

    assert standalone_main(["--prefix", str(prefix), "activate", "--", "0.4.0"]) == 0
    capsys.readouterr()

    # Add an old prunable build after initial setup so step 2 proves prune was skipped.
    _make_complete_dummy(paths, "0.1.0")
    os.utime(paths.version_dir("0.1.0"), (500_000, 500_000))

    real_replace = os.replace

    # 1. Pre-switch signal on bin_link aborts before touching current and releases lock.
    def _signal_before_switch(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == paths.bin_link:
            os.kill(os.getpid(), sig)
        real_replace(src, dst)

    paths.bin_link.unlink()
    monkeypatch.setattr(os, "replace", _signal_before_switch)
    rc_pre = standalone_main(["--prefix", str(prefix), "activate", "--", "0.5.0"])
    err_pre = capsys.readouterr().err
    assert rc_pre == 130
    assert "current unchanged" in err_pre
    assert os.readlink(paths.current_link) == "0.4.0"
    assert not paths.lock_dir.exists()

    # 2. Signal during current replace is deferred until previous and deploy.log finish,
    # skipping prune and reporting active target 0.5.0.
    sent = {"once": False}

    def _signal_during_current(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        real_replace(src, dst)
        if Path(dst) == paths.current_link and not sent["once"]:
            sent["once"] = True
            os.kill(os.getpid(), sig)

    monkeypatch.setattr(os, "replace", _signal_during_current)
    rc_mid = standalone_main(["--prefix", str(prefix), "activate", "--", "0.5.0"])
    err_mid = capsys.readouterr().err
    assert rc_mid == 130
    assert "interrupted after current was switched to 0.5.0" in err_mid
    assert os.readlink(paths.current_link) == "0.5.0"
    assert os.readlink(paths.previous_link) == "0.4.0"
    assert "0.4.0 -> 0.5.0" in paths.deploy_log.read_text(encoding="utf-8")
    assert paths.version_dir("0.1.0").is_dir()  # prune was skipped on deferred interrupt
    assert not paths.lock_dir.exists()

    # Rollback to preserved predecessor 0.4.0 still works offline.
    monkeypatch.setattr(os, "replace", real_replace)
    assert standalone_main(["--prefix", str(prefix), "rollback", "--"]) == 0
    assert os.readlink(paths.current_link) == "0.4.0"


def test_prune_invalidates_completion_marker_before_rmtree_and_remains_interruptible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix = tmp_path / "prune-interrupt"
    paths = InstallPaths.from_prefix(prefix)
    for idx, ver in enumerate(("0.1.0", "0.2.0", "0.3.0", "0.4.0", "0.5.0")):
        _make_complete_dummy(paths, ver)
        os.utime(paths.version_dir(ver), (1_000_000 + idx * 100, 1_000_000 + idx * 100))

    assert standalone_main(["--prefix", str(prefix), "activate", "--", "0.4.0"]) == 0
    capsys.readouterr()

    # Re-create 0.1.0 as an old prunable build before switching to 0.5.0.
    _make_complete_dummy(paths, "0.1.0")
    os.utime(paths.version_dir("0.1.0"), (500_000, 500_000))

    seen_marker_gone: list[bool] = []
    real_rmtree = shutil.rmtree

    def _interrupt_in_rmtree(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        target = Path(path)
        if target == paths.version_dir("0.1.0"):
            seen_marker_gone.append(not paths.complete_marker("0.1.0").exists())
            os.kill(os.getpid(), signal.SIGHUP)
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _interrupt_in_rmtree)
    rc = standalone_main(["--prefix", str(prefix), "activate", "--", "0.5.0"])
    err = capsys.readouterr().err
    assert rc == 130
    assert "interrupted after current was switched to 0.5.0" in err
    assert seen_marker_gone == [True]
    assert not paths.complete_marker("0.1.0").exists()
    assert os.readlink(paths.current_link) == "0.5.0"
    assert os.readlink(paths.previous_link) == "0.4.0"
    assert "0.4.0 -> 0.5.0" in paths.deploy_log.read_text(encoding="utf-8")

    # Interrupted pruned version 0.1.0 is no longer eligible for activation.
    monkeypatch.setattr(shutil, "rmtree", real_rmtree)
    rc_act = standalone_main(["--prefix", str(prefix), "activate", "--", "0.1.0"])
    assert rc_act == 1
    assert "is not installed" in capsys.readouterr().err

    # Rollback to 0.4.0 works and finishes pruning incomplete 0.1.0.
    assert standalone_main(["--prefix", str(prefix), "rollback", "--"]) == 0
    assert os.readlink(paths.current_link) == "0.4.0"
    assert not paths.version_dir("0.1.0").exists()


def test_command_symlink_takeover(tmp_path: Path) -> None:
    prefix = tmp_path / "takeover"
    paths = InstallPaths.from_prefix(prefix)
    _make_complete_dummy(paths, "0.4.0")
    paths.bin_dir.mkdir(parents=True, exist_ok=True)
    os.symlink("/old/prefix/bin/slimemold", paths.bin_link)

    assert standalone_main(["--prefix", str(prefix), "activate", "--", "0.4.0"]) == 0
    assert os.readlink(paths.bin_link) == str(paths.versions_dir / "current" / "bin" / "slimemold")


@dataclass(frozen=True)
class _StaticVenvSpec:
    version: str = "0.6.1"
    dist_name: str = "slimemold"
    metadata_version: str | None = None
    entry_point: str | None = "slimemold.cli:main"
    build_relpath: str | None = "runtime/_build.py"
    archived_line: str = 'ARCHIVED = "$Format:%H$"\n'
    executable: bool = True
    create_cmd: bool = True
    create_cli: bool = True


def _make_static_venv(root: Path, spec: _StaticVenvSpec | None = None) -> Path:
    opts = spec or _StaticVenvSpec()
    if root.exists():
        shutil.rmtree(root)
    if opts.create_cmd:
        cmd = root / "bin" / "slimemold"
        cmd.parent.mkdir(parents=True, exist_ok=True)
        cmd.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        cmd.chmod(0o755 if opts.executable else 0o644)
    sp = root / "lib" / "python3.13" / "site-packages"
    dist_info = sp / f"slimemold-{opts.version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    meta_ver = opts.metadata_version or opts.version
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {opts.dist_name}\nVersion: {meta_ver}\n",
        encoding="utf-8",
    )
    if opts.entry_point is not None:
        (dist_info / "entry_points.txt").write_text(
            f"[console_scripts]\nslimemold = {opts.entry_point}\n",
            encoding="utf-8",
        )
    pkg = sp / "slimemold"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("raise RuntimeError('must not import')\n", encoding="utf-8")
    if opts.create_cli:
        (pkg / "cli.py").write_text("raise RuntimeError('must not import')\n", encoding="utf-8")
    if opts.build_relpath is not None:
        build_path = pkg / opts.build_relpath
        build_path.parent.mkdir(parents=True, exist_ok=True)
        build_path.write_text(opts.archived_line, encoding="utf-8")
    return root


def test_verify_installed_identity_accepts_releases_legacy_and_main(tmp_path: Path) -> None:
    commit = "a1b2c3d4e5f60123456789abcdef0123456789ab"
    _verify_installed_identity(_make_static_venv(tmp_path / "rel-modern"), "0.6.1")
    _verify_installed_identity(
        _make_static_venv(
            tmp_path / "rel-legacy-010", _StaticVenvSpec(version="0.1.0", build_relpath=None)
        ),
        "0.1.0",
    )
    _verify_installed_identity(
        _make_static_venv(
            tmp_path / "rel-legacy-030", _StaticVenvSpec(version="0.3.0", build_relpath="_build.py")
        ),
        "0.3.0",
    )
    _verify_installed_identity(
        _make_static_venv(
            tmp_path / "main-modern", _StaticVenvSpec(archived_line=f'ARCHIVED = "{commit}"\n')
        ),
        "0.6.1",
        expected_commit=commit,
    )
    _verify_installed_identity(
        _make_static_venv(
            tmp_path / "main-legacy",
            _StaticVenvSpec(
                version="0.5.0",
                build_relpath="_build.py",
                archived_line=f'ARCHIVED = "{commit}"\n',
            ),
        ),
        "0.5.0",
        expected_commit=commit,
    )


def test_verify_installed_identity_rejects_bad_metadata_entries_and_revisions(
    tmp_path: Path,
) -> None:
    commit = "a1b2c3d4e5f60123456789abcdef0123456789ab"
    same_prefix_wrong = "a1b2c3d4e5f69999999999999999999999999999"

    cases: list[tuple[str, _StaticVenvSpec, str | None, str]] = [
        ("no-cmd", _StaticVenvSpec(create_cmd=False), None, "installed no slimemold command"),
        ("not-exec", _StaticVenvSpec(executable=False), None, "installed no slimemold command"),
        ("other-dist", _StaticVenvSpec(dist_name="other"), None, "has no slimemold distribution"),
        (
            "bad-name-case",
            _StaticVenvSpec(dist_name="SlimeMold"),
            None,
            "distribution name is 'SlimeMold'",
        ),
        (
            "bad-ver",
            _StaticVenvSpec(metadata_version="0.6.0"),
            None,
            r"installed slimemold version is '0\.6\.0'",
        ),
        ("no-ep", _StaticVenvSpec(entry_point=None), None, "installed slimemold entry point"),
        (
            "bad-ep",
            _StaticVenvSpec(entry_point="evil.cli:main"),
            None,
            r"installed slimemold entry point is 'evil\.cli:main'",
        ),
        ("no-cli", _StaticVenvSpec(create_cli=False), None, "has no cli module"),
        (
            "main-no-build",
            _StaticVenvSpec(build_relpath=None),
            commit,
            r"has no runtime/_build\.py archive revision",
        ),
        (
            "main-wrong-full-sha",
            _StaticVenvSpec(archived_line=f'ARCHIVED = "{same_prefix_wrong}"\n'),
            commit,
            "archive revision is",
        ),
        ("main-unexpanded", _StaticVenvSpec(), commit, "archive revision is"),
        (
            "rel-with-commit",
            _StaticVenvSpec(archived_line=f'ARCHIVED = "{commit}"\n'),
            None,
            "unexpectedly carries archive revision",
        ),
    ]
    for label, spec, expected_commit, match in cases:
        with pytest.raises(InstallError, match=match):
            _verify_installed_identity(
                _make_static_venv(tmp_path / label, spec),
                "0.6.1",
                expected_commit=expected_commit,
            )

    dup = _make_static_venv(tmp_path / "dup-dist")
    shutil.copytree(
        dup / "lib/python3.13/site-packages/slimemold-0.6.1.dist-info",
        dup / "lib/python3.13/site-packages/slimemold-0.6.2.dist-info",
    )
    with pytest.raises(InstallError, match="multiple slimemold distributions"):
        _verify_installed_identity(dup, "0.6.1")

    ambig_build = _make_static_venv(tmp_path / "ambig-build")
    (ambig_build / "lib/python3.13/site-packages/slimemold/_build.py").write_text(
        'ARCHIVED = "$Format:%H$"\n', encoding="utf-8"
    )
    with pytest.raises(InstallError, match=r"multiple _build\.py files"):
        _verify_installed_identity(ambig_build, "0.6.1")

    symlink_meta = _make_static_venv(tmp_path / "symlink-meta")
    outside = tmp_path / "outside-metadata"
    outside.write_text("Metadata-Version: 2.1\nName: slimemold\nVersion: 0.6.1\n", encoding="utf-8")
    meta_file = symlink_meta / "lib/python3.13/site-packages/slimemold-0.6.1.dist-info/METADATA"
    meta_file.unlink()
    meta_file.symlink_to(outside)
    with pytest.raises(InstallError, match="expected regular file"):
        _verify_installed_identity(symlink_meta, "0.6.1")

    bad_root = tmp_path / "bad-pyproject-root"
    bad_root.mkdir()
    (bad_root / "pyproject.toml").write_text("[project\nname = 'broken'", encoding="utf-8")
    with pytest.raises(InstallError, match=r"invalid pyproject\.toml"):
        default_repo_slug(bad_root)

    non_table_root = tmp_path / "non-table-pyproject-root"
    non_table_root.mkdir()
    (non_table_root / "pyproject.toml").write_text('project = "broken"\n', encoding="utf-8")
    with pytest.raises(InstallError, match=r"\[project\] must be a table"):
        default_repo_slug(non_table_root)
    rc = standalone_main(
        ["--prefix", str(tmp_path / "bad-slug-prefix"), "restore", "--", "0.1.0"],
        source_root=non_table_root,
    )
    assert rc == 1
