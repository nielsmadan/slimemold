import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from slimemold.install.fetch import validate_fetch_url, validate_git_url
from slimemold.install.model import (
    COMPLETE_MARKER,
    CallerOperands,
    InstallError,
    PrunePolicy,
    UsageError,
    VersionEntry,
    ensure_zero_runtime_dependencies,
    format_deploy_log_entry,
    is_version_dir_name,
    main_dir_name,
    normalize_dist_name,
    parse_archived_revision,
    parse_caller_operands,
    parse_pyproject_toml,
    parse_recently_live,
    parse_release_digests,
    parse_repository_slug,
    parse_sha256sums,
    resolve_release_digests,
    select_prune_targets,
    validate_git_ref,
    validate_installed_version,
    validate_marker_name,
    validate_pin,
    validate_release_version,
)
from slimemold.install.ops import default_build_requirements

SHA_A = "a" * 64
SHA_B = "b" * 64
COMMIT_40 = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize("version", ["0.1.0", "0.6.1", "1.10.3", "10.0.0"])
def test_validate_release_version_accepts_canonical_semver(version: str) -> None:
    assert validate_release_version(version) == version


@pytest.mark.parametrize(
    "version",
    ["v0.6.1", "01.2.0", "0.6", "0.6.1-rc1", "main-0123456789ab", "", "../0.6.1"],
)
def test_validate_release_version_rejects_non_canonical(version: str) -> None:
    with pytest.raises(UsageError):
        validate_release_version(version)


@pytest.mark.parametrize("version", ["0.6.1", "0.6.1-rc1", "main-0123456789ab"])
def test_validate_installed_version_accepts_release_and_main(version: str) -> None:
    assert validate_installed_version(version) == version
    assert is_version_dir_name(version)


@pytest.mark.parametrize(
    "version", ["main-0123456789a", "main-0123456789AB", "v0.6.1", "notes", "../0.6.1"]
)
def test_validate_installed_version_rejects_invalid_names(version: str) -> None:
    with pytest.raises(UsageError):
        validate_installed_version(version)
    assert not is_version_dir_name(version)


@pytest.mark.parametrize("ref", ["origin/main", "main", COMMIT_40, "0123456789ab"])
def test_validate_git_ref_accepts_valid_refs(ref: str) -> None:
    assert validate_git_ref(ref) == ref


@pytest.mark.parametrize("ref", ["", "-flag", "a..b", "/main", "main/", "a//b", "bad ref"])
def test_validate_git_ref_rejects_unsafe_refs(ref: str) -> None:
    with pytest.raises(UsageError):
        validate_git_ref(ref)


def test_main_dir_name_uses_12_hex_chars() -> None:
    assert main_dir_name(COMMIT_40) == "main-0123456789ab"
    with pytest.raises(InstallError):
        main_dir_name("not-a-sha")


@pytest.mark.parametrize("pin", ["0.1.0", "main-0123456789ab", "0.6.1-rc.1"])
def test_validate_pin_accepts_valid_names(pin: str) -> None:
    assert validate_pin(pin) == pin


@pytest.mark.parametrize("pin", ["", ".", "..", "-0.1.0", "a/b", "0.1.0;rm"])
def test_validate_pin_rejects_invalid_names(pin: str) -> None:
    with pytest.raises(UsageError):
        validate_pin(pin)


def test_validate_marker_name() -> None:
    assert COMPLETE_MARKER == ".slimemold-install-complete"
    assert validate_marker_name(COMPLETE_MARKER) == ".slimemold-install-complete"
    assert validate_marker_name(".custom-marker") == ".custom-marker"
    for bad in ("", ".", "..", "a/b", "bad marker"):
        with pytest.raises(UsageError):
            validate_marker_name(bad)


def test_shipped_build_requirements_pins_have_valid_64_hex_sha256() -> None:
    pin_re = re.compile(r"^([A-Za-z0-9._-]+)==([A-Za-z0-9._+-]+) --hash=sha256:([0-9a-f]{64})$")
    text = default_build_requirements().read_text(encoding="utf-8")
    packages: dict[str, tuple[str, str]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = pin_re.fullmatch(line)
        assert match is not None, f"malformed build-requirements pin: {line!r}"
        name, version, digest = match.groups()
        assert name not in packages, f"duplicate pin for {name}"
        packages[name] = (version, digest)
    assert {"hatchling", "packaging", "pathspec", "pluggy", "tomlkit", "trove-classifiers"} <= set(
        packages
    )


def test_parse_caller_operands_enforces_strict_boundary() -> None:
    assert parse_caller_operands("install", ["0.6.1", "--keep=0.5.0"]) == CallerOperands(
        target="0.6.1", pins=("0.5.0",)
    )
    assert parse_caller_operands("install", ["--keep=0.5.0"]) == CallerOperands(
        target=None, pins=("0.5.0",)
    )
    assert parse_caller_operands("activate", ["main-0123456789ab"]) == CallerOperands(
        target="main-0123456789ab", pins=()
    )
    assert parse_caller_operands("rollback", ["--keep=0.4.0"]) == CallerOperands(
        target=None, pins=("0.4.0",)
    )
    assert parse_caller_operands("status", []) == CallerOperands(target=None, pins=())

    for action, bad_args in (
        ("install", ["--python=/evil/python", "0.6.1"]),
        ("install", ["--versions-dir=/tmp/evil", "0.6.1"]),
        ("install", ["--k=0.5.0", "0.6.1"]),
        ("install", ["--keep", "0.5.0"]),
        ("install", ["--keep=-0.5.0"]),
        ("install", ["-0.6.1"]),
        ("install", ["0.6.1", "0.6.2"]),
        ("install", [""]),
        ("install", ["feat..main"]),
        ("restore", []),
        ("activate", []),
        ("activate", ["not-a-version"]),
        ("rollback", ["0.6.1"]),
        ("status", ["extra"]),
    ):
        with pytest.raises(UsageError):
            parse_caller_operands(action, bad_args)


def test_parse_repository_slug() -> None:
    assert parse_repository_slug("https://github.com/example/slimemold") == "example/slimemold"
    assert parse_repository_slug("https://github.com/example/slimemold.git") == "example/slimemold"
    with pytest.raises(InstallError):
        parse_repository_slug("http://github.com/example/slimemold")


def test_validate_urls_enforce_safe_schemes() -> None:
    validate_fetch_url("https://example.test/file")
    validate_fetch_url("file:///var/empty/release.json")
    validate_git_url("https://example.test/repo.git")
    validate_git_url("file:///var/empty/repo.git")
    validate_git_url("/var/empty/repo")
    for bad in ("http://example.test/file", "ftp://example.test/file", "file://remote/a"):
        with pytest.raises(InstallError):
            validate_fetch_url(bad)
    for bad_git in ("-u", "http://example.test/repo.git", "ext::sh -c id", "relative/path"):
        with pytest.raises(InstallError):
            validate_git_url(bad_git)


def test_deploy_log_format_and_48h_window() -> None:
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    recent = now - timedelta(hours=47, minutes=59)
    expired = now - timedelta(hours=48, minutes=1)
    log = "".join(
        [
            format_deploy_log_entry(expired, "alice smith", None, "0.1.0"),
            format_deploy_log_entry(expired, "alice", "0.1.0", "0.2.0"),
            format_deploy_log_entry(recent, "bob", "0.2.0", "0.3.0"),
            "malformed line\n",
            format_deploy_log_entry(now, "bob", "0.3.0", "main-0123456789ab"),
        ]
    )
    assert "alice_smith slimemold none -> 0.1.0" in log
    live = parse_recently_live(log, now, live_hours=48)
    assert live == frozenset({"0.2.0", "0.3.0", "main-0123456789ab"})


def test_select_prune_targets_keeps_current_previous_pins_recent_and_keep_budget() -> None:
    entries = [
        VersionEntry("0.1.0", mtime_ns=10, complete=True),
        VersionEntry("0.2.0", mtime_ns=20, complete=True),
        VersionEntry("0.3.0", mtime_ns=30, complete=True),
        VersionEntry("0.4.0", mtime_ns=40, complete=True),
        VersionEntry("0.5.0", mtime_ns=50, complete=True),
        VersionEntry("0.6.0", mtime_ns=60, complete=True),
        VersionEntry("9.9.9", mtime_ns=70, complete=False),
        VersionEntry("notes-dir", mtime_ns=5, complete=False),
    ]
    policy = PrunePolicy(
        current="0.6.0",
        previous="0.5.0",
        recently_live=frozenset({"0.3.0"}),
        pinned=frozenset({"0.1.0"}),
        keep=3,
    )
    pruned = select_prune_targets(entries, policy)
    assert set(pruned) == {"9.9.9", "0.2.0"}


def test_release_digest_and_sha256sums_verification() -> None:
    raw = (
        f'{{"assets": ['
        f'{{"name": "slimemold-0.6.1-py3-none-any.whl", "digest": "sha256:{SHA_A}"}},'
        f'{{"name": "slimemold-0.6.1.tar.gz", "digest": "sha256:{SHA_B}"}}'
        f"]}}"
    ).encode()
    api = parse_release_digests(raw)
    sums = parse_sha256sums(
        f"{SHA_A}  ./slimemold-0.6.1-py3-none-any.whl\n{SHA_B} *slimemold-0.6.1.tar.gz\n"
    )
    resolved = resolve_release_digests(
        api, sums, ("slimemold-0.6.1-py3-none-any.whl", "slimemold-0.6.1.tar.gz")
    )
    assert resolved == {
        "slimemold-0.6.1-py3-none-any.whl": SHA_A,
        "slimemold-0.6.1.tar.gz": SHA_B,
    }

    with pytest.raises(InstallError, match="SHA256SUMS lists"):
        resolve_release_digests(
            api,
            {"slimemold-0.6.1-py3-none-any.whl": SHA_B, "slimemold-0.6.1.tar.gz": SHA_B},
            ("slimemold-0.6.1-py3-none-any.whl",),
        )
    with pytest.raises(InstallError, match="lists no sha256"):
        resolve_release_digests({}, None, ("slimemold-0.6.1-py3-none-any.whl",))


def test_ensure_zero_runtime_dependencies() -> None:
    ensure_zero_runtime_dependencies({"project": {"name": "slimemold", "dependencies": []}}, "ok")
    ensure_zero_runtime_dependencies({"project": {"name": "slimemold"}}, "ok")
    for bad, match in (
        ({}, r"has no \[project\]"),
        ({"project": {"name": "other"}}, "project name"),
        ({"project": {"name": "slimemold", "dependencies": ["requests"]}}, "runtime dependencies"),
    ):
        bad_doc: dict[str, Any] = bad
        with pytest.raises(InstallError, match=match):
            ensure_zero_runtime_dependencies(bad_doc, "test")


def test_parse_pyproject_toml_normalizes_errors() -> None:
    parsed = parse_pyproject_toml(b'[project]\nname = "slimemold"\n', "ok")
    assert parsed["project"]["name"] == "slimemold"
    assert normalize_dist_name("Slime_Mold.Pkg") == "slime-mold-pkg"
    with pytest.raises(InstallError, match=r"commit abc: invalid pyproject\.toml"):
        parse_pyproject_toml(b"[project\nname = 'broken'", "commit abc")
    with pytest.raises(InstallError, match=r"bad-utf8: invalid pyproject\.toml"):
        parse_pyproject_toml(b"\xff\xfe", "bad-utf8")


def test_parse_archived_revision() -> None:
    assert parse_archived_revision(f'ARCHIVED = "{COMMIT_40}"\n', "_build.py") == COMMIT_40
    assert parse_archived_revision(f'ARCHIVED: str = "{COMMIT_40}"\n', "_build.py") == COMMIT_40
    assert parse_archived_revision('ARCHIVED = "$Format:%H$"\n', "_build.py") == "$Format:%H$"

    for bad, match in (
        ("def broken(:\n", "invalid Python syntax"),
        ("OTHER = 'abc'\n", "single top-level ARCHIVED"),
        ('ARCHIVED = "a" + "b"\n', "string literal"),
        ("ARCHIVED: str\n", "string literal"),
        (f'ARCHIVED = "{COMMIT_40}"\nARCHIVED = "{COMMIT_40}"\n', "single top-level ARCHIVED"),
        (
            f'ARCHIVED = "{COMMIT_40}"\nif True:\n    ARCHIVED = "evil"\n',
            "single top-level ARCHIVED",
        ),
    ):
        with pytest.raises(InstallError, match=match):
            parse_archived_revision(bad, "_build.py")
