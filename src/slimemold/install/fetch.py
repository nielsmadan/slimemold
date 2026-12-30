import hashlib
import os
import shutil
import ssl
import subprocess
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .model import (
    TOOL_NAME,
    InstallError,
    ensure_zero_runtime_dependencies,
    validate_commit_sha,
    validate_git_ref,
)

CHUNK_SIZE = 65536
HTTP_SERVER_ERROR = 500
SAFE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(  # noqa: PLR0913, PLR0917
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        parsed = urlparse(newurl)
        if parsed.scheme != "https" or not parsed.netloc:
            raise InstallError(f"refused non-https redirect to '{newurl}'")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def validate_fetch_url(url: str, *, allow_file: bool = True) -> None:
    parsed = urlparse(url)
    if parsed.scheme == "https":
        if not parsed.netloc:
            raise InstallError(f"invalid https URL '{url}'")
        return
    if allow_file and parsed.scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            raise InstallError(f"file URL must be local: '{url}'")
        if not parsed.path:
            raise InstallError(f"invalid file URL '{url}'")
        return
    raise InstallError(f"unsupported URL scheme in '{url}'; expected https or file")


def validate_git_url(url: str) -> None:
    if not url or url.startswith("-"):
        raise InstallError(f"invalid git repository URL '{url}'")
    parsed = urlparse(url)
    if parsed.scheme == "https":
        if not parsed.netloc:
            raise InstallError(f"invalid git repository URL '{url}'")
        return
    if parsed.scheme == "file":
        if parsed.netloc not in ("", "localhost") or not parsed.path:
            raise InstallError(f"invalid git file URL '{url}'")
        return
    if not parsed.scheme and Path(url).is_absolute():
        return
    raise InstallError(f"unsupported git repository URL '{url}'; expected https, file, or path")


def default_ssl_context() -> ssl.SSLContext:
    # Use OpenSSL's compiled-in trust roots only; ignore SSL_CERT_FILE and SSL_CERT_DIR.
    paths = ssl.get_default_verify_paths()
    cafile = (
        paths.openssl_cafile
        if paths.openssl_cafile and Path(paths.openssl_cafile).is_file()
        else None
    )
    capath = (
        paths.openssl_capath
        if paths.openssl_capath and Path(paths.openssl_capath).is_dir()
        else None
    )
    if cafile is None and capath is None:
        raise InstallError("no system TLS CA trust store found")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.load_verify_locations(cafile=cafile, capath=capath)
    return ctx


def fetch_url(
    url: str,
    dest: Path,
    *,
    timeout: float = 60.0,
    retries: int = 2,
    allow_file: bool = True,
) -> None:
    validate_fetch_url(url, allow_file=allow_file)
    parsed = urlparse(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if parsed.scheme == "file":
        source = Path(urllib.request.url2pathname(unquote(parsed.path)))
        if not source.is_file():
            raise InstallError(f"could not fetch {url}: file not found")
        fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".fetch.")
        tmp_path = Path(tmp_name)
        try:
            with open(source, "rb") as src, open(fd, "wb") as dst:
                shutil.copyfileobj(src, dst, length=CHUNK_SIZE)
            tmp_path.replace(dest)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _HttpsOnlyRedirectHandler(),
        urllib.request.HTTPSHandler(context=default_ssl_context()),
    )
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".fetch.")
        tmp_path = Path(tmp_name)
        try:
            # https-only scheme validated above; redirect handler also refuses non-https.
            req = urllib.request.Request(url, headers={"User-Agent": "slimemold-installer"})  # noqa: S310
            with opener.open(req, timeout=timeout) as response, open(fd, "wb") as dst:
                while chunk := response.read(CHUNK_SIZE):
                    dst.write(chunk)
            tmp_path.replace(dest)
            return
        except urllib.error.HTTPError as exc:
            tmp_path.unlink(missing_ok=True)
            last_error = exc
            if exc.code < HTTP_SERVER_ERROR or attempt == retries:
                raise InstallError(f"could not fetch {url}: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            tmp_path.unlink(missing_ok=True)
            last_error = exc
            if attempt == retries:
                raise InstallError(f"could not fetch {url}: {exc}") from exc
        time.sleep(0.5 * (attempt + 1))
    raise InstallError(f"could not fetch {url}: {last_error}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path: Path, expected: str) -> None:
    got = sha256_file(path)
    if got != expected.lower():
        raise InstallError(f"{path.name}: sha256 {got}, expected {expected.lower()}")


def resolve_git_binary(explicit: Path | None = None) -> str:
    if explicit is not None:
        if not explicit.is_file() or not os.access(explicit, os.X_OK):
            raise InstallError(f"git binary is not executable: {explicit}")
        return str(explicit)
    git_bin = shutil.which("git", path=SAFE_PATH)
    if git_bin is None:
        raise InstallError(f"git is required in {SAFE_PATH} (or pass --git)")
    return git_bin


@dataclass(frozen=True)
class GitRunner:
    env: Mapping[str, str]
    git_binary: Path | None = None
    timeout: float = 120.0


def _run_git(args: list[str], runner: GitRunner) -> subprocess.CompletedProcess[str]:
    git_bin = resolve_git_binary(runner.git_binary)
    try:
        return subprocess.run(
            [git_bin, *args],
            env=dict(runner.env),
            capture_output=True,
            text=True,
            timeout=runner.timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InstallError(f"git timed out: {' '.join(args[:4])}") from exc
    except OSError as exc:
        raise InstallError(f"could not run git: {exc}") from exc


def resolve_main_commit(
    cache_dir: Path,
    git_url: str,
    ref: str,
    runner: GitRunner,
) -> str:
    validated_ref = validate_git_ref(ref)
    validate_git_url(git_url)
    if not cache_dir.exists():
        cache_dir.parent.mkdir(parents=True, exist_ok=True)
        init = _run_git(["init", "--quiet", "--bare", str(cache_dir)], runner)
        if init.returncode != 0:
            raise InstallError(
                f"could not initialize source cache: {init.stderr.strip() or init.stdout.strip()}"
            )
    fetch = _run_git(
        [
            "-C",
            str(cache_dir),
            "fetch",
            "--quiet",
            "--no-tags",
            "--",
            git_url,
            "+refs/heads/main:refs/remotes/origin/main",
        ],
        runner,
    )
    if fetch.returncode != 0:
        detail = fetch.stderr.strip() or fetch.stdout.strip()
        raise InstallError(f"could not fetch {TOOL_NAME}'s main: {detail}")

    resolved = _run_git(
        ["-C", str(cache_dir), "rev-parse", "--verify", "--quiet", f"{validated_ref}^{{commit}}"],
        runner,
    )
    if resolved.returncode != 0:
        raise InstallError(f"no commit '{validated_ref}' in {TOOL_NAME}")
    commit = validate_commit_sha(resolved.stdout.strip())

    ancestor = _run_git(
        [
            "-C",
            str(cache_dir),
            "merge-base",
            "--is-ancestor",
            commit,
            "refs/remotes/origin/main",
        ],
        runner,
    )
    if ancestor.returncode != 0:
        raise InstallError(
            f"{validated_ref} ({commit}) is not on {TOOL_NAME}'s main; only commits on main are installed"
        )
    return commit


def unpack_git_archive(
    cache_dir: Path,
    commit: str,
    work_dir: Path,
    runner: GitRunner,
) -> Path:
    validated = validate_commit_sha(commit)
    archive_path = work_dir / "source.tar"
    archived = _run_git(
        [
            "-C",
            str(cache_dir),
            "archive",
            "--format=tar",
            "--prefix=src/",
            f"--output={archive_path}",
            validated,
        ],
        runner,
    )
    if archived.returncode != 0:
        detail = archived.stderr.strip() or archived.stdout.strip()
        raise InstallError(f"could not archive {TOOL_NAME} {validated}: {detail}")
    try:
        with tarfile.open(archive_path, "r:") as archive:
            archive.extractall(work_dir, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise InstallError(f"could not unpack git archive for {validated}: {exc}") from exc
    finally:
        archive_path.unlink(missing_ok=True)
    src_dir = work_dir / "src"
    if not (src_dir / "pyproject.toml").is_file():
        raise InstallError(f"archive of {validated} has no pyproject.toml")
    return src_dir


def safe_extract_sdist_metadata(sdist_path: Path, version: str, work_dir: Path) -> Path:
    prefix = f"{TOOL_NAME}-{version}"
    wanted = f"{prefix}/pyproject.toml"
    out_dir = work_dir / prefix
    out_dir.mkdir(parents=True, exist_ok=True)
    found = False
    try:
        with tarfile.open(sdist_path, "r:gz") as archive:
            for member in archive.getmembers():
                if member.name.removeprefix("./") != wanted:
                    continue
                if not member.isfile():
                    raise InstallError(f"{sdist_path.name}: {wanted} is not a regular file")
                stream = archive.extractfile(member)
                if stream is None:
                    raise InstallError(f"{sdist_path.name}: could not read {wanted}")
                with stream:
                    (out_dir / "pyproject.toml").write_bytes(stream.read())
                found = True
                break
    except (tarfile.TarError, OSError) as exc:
        raise InstallError(f"could not read {sdist_path.name}: {exc}") from exc

    if not found:
        raise InstallError(f"{sdist_path.name} has no {wanted}")

    try:
        pyproject = tomllib.loads((out_dir / "pyproject.toml").read_text(encoding="utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InstallError(f"{sdist_path.name}: invalid pyproject.toml: {exc}") from exc
    ensure_zero_runtime_dependencies(pyproject, sdist_path.name)
    project = pyproject["project"]
    if project.get("version") != version:
        raise InstallError(
            f"{sdist_path.name}: project version is {project.get('version')!r}, expected {version!r}"
        )
    return out_dir
