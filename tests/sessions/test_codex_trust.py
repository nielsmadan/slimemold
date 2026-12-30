import concurrent.futures
import os
import stat
import tomllib
from pathlib import Path

import pytest

from slimemold.sessions.codex_trust import (
    CONFIG_NAME,
    LOCK_NAME,
    discover_clone_roots,
    ensure_codex_trusted_clone_roots,
)


def _make_clone(parent: Path, name: str, *, git_file: bool = False) -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    if git_file:
        (repo / ".git").write_text("gitdir: /example/worktrees/demo\n", encoding="utf-8")
    else:
        (repo / ".git").mkdir()
    return repo.resolve()


def test_discover_clone_roots_skips_symlinks_non_dirs_and_non_git(tmp_path: Path) -> None:
    root = tmp_path / "repos"
    root.mkdir()
    clone_a = _make_clone(root, "alpha")
    clone_b = _make_clone(root, "beta with space", git_file=True)
    (root / "plain-dir").mkdir()
    (root / "plain-file").write_text("x", encoding="utf-8")
    outside = _make_clone(tmp_path / "outside", "gamma")
    (root / "linked-repo").symlink_to(outside)

    missing_root = tmp_path / "does-not-exist"
    file_root = tmp_path / "not-a-dir"
    file_root.write_text("x", encoding="utf-8")

    found = discover_clone_roots((missing_root, file_root, root))
    assert found == tuple(sorted((str(clone_a), str(clone_b))))


def test_creates_missing_config_with_0600_mode(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    clone = _make_clone(root, "app")

    ensure_codex_trusted_clone_roots(codex_home, (root,))

    config_path = codex_home / CONFIG_NAME
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert parsed == {"projects": {str(clone): {"trust_level": "trusted"}}}


def test_preserves_existing_entries_including_untrusted_and_extra_keys(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    trusted_repo = _make_clone(root, "already-trusted")
    untrusted_repo = _make_clone(root, "kept-untrusted")
    new_repo = _make_clone(root, "newly-added")

    existing = (
        'model = "example"\n'
        "\n"
        f'[projects."{trusted_repo}"]\n'
        'trust_level = "trusted"\n'
        'custom_key = "keep-me"\n'
        "\n"
        f'[projects."{untrusted_repo}"]\n'
        'trust_level = "untrusted"\n'
    )
    config_path = codex_home / CONFIG_NAME
    config_path.write_text(existing, encoding="utf-8")
    config_path.chmod(0o640)

    ensure_codex_trusted_clone_roots(codex_home, (root,))

    assert stat.S_IMODE(config_path.stat().st_mode) == 0o640
    text = config_path.read_text(encoding="utf-8")
    assert text.startswith(existing)
    parsed = tomllib.loads(text)
    assert parsed == {
        "model": "example",
        "projects": {
            str(trusted_repo): {"trust_level": "trusted", "custom_key": "keep-me"},
            str(untrusted_repo): {"trust_level": "untrusted"},
            str(new_repo): {"trust_level": "trusted"},
        },
    }


def test_handles_existing_config_without_trailing_newline(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    clone = _make_clone(root, "repo-one")

    config_path = codex_home / CONFIG_NAME
    config_path.write_text('model = "example" # no trailing newline', encoding="utf-8")

    ensure_codex_trusted_clone_roots(codex_home, (root,))

    text = config_path.read_text(encoding="utf-8")
    assert text == (
        'model = "example" # no trailing newline\n'
        "\n"
        f'[projects."{clone}"]\n'
        'trust_level = "trusted"\n'
    )
    parsed = tomllib.loads(text)
    assert parsed["projects"][str(clone)] == {"trust_level": "trusted"}


def test_fast_path_skips_write_and_lock_when_already_trusted(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    clone = _make_clone(root, "repo-one")

    config_path = codex_home / CONFIG_NAME
    original = f'[projects."{clone}"]\ntrust_level = "trusted"\n'
    config_path.write_text(original, encoding="utf-8")
    before = config_path.stat()

    ensure_codex_trusted_clone_roots(codex_home, (root,))

    after = config_path.stat()
    assert after.st_ino == before.st_ino
    assert after.st_mtime_ns == before.st_mtime_ns
    assert not (codex_home / LOCK_NAME).exists()


def test_fast_path_skips_write_and_lock_when_no_clones_or_roots_missing(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    missing_root = tmp_path / "missing"

    ensure_codex_trusted_clone_roots(codex_home, (empty_root, missing_root))

    assert not (codex_home / CONFIG_NAME).exists()
    assert not (codex_home / LOCK_NAME).exists()


def test_refuses_symlinked_config_toml(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    _make_clone(root, "repo-one")
    target = tmp_path / "elsewhere.toml"
    target.write_text('model = "example"\n', encoding="utf-8")
    (codex_home / CONFIG_NAME).symlink_to(target)

    with pytest.raises(ValueError, match="refusing to use symlink"):
        ensure_codex_trusted_clone_roots(codex_home, (root,))

    assert target.read_text(encoding="utf-8") == 'model = "example"\n'


def test_refuses_dangling_symlink_config_toml(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    _make_clone(root, "repo-one")
    (codex_home / CONFIG_NAME).symlink_to(tmp_path / "nonexistent.toml")

    with pytest.raises(ValueError, match="refusing to use symlink"):
        ensure_codex_trusted_clone_roots(codex_home, (root,))


def test_refuses_unparseable_config_toml_without_clobbering(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    _make_clone(root, "repo-one")
    config_path = codex_home / CONFIG_NAME
    broken = "not = [valid toml\n"
    config_path.write_text(broken, encoding="utf-8")

    with pytest.raises(ValueError, match="invalid TOML"):
        ensure_codex_trusted_clone_roots(codex_home, (root,))

    assert config_path.read_text(encoding="utf-8") == broken


def test_refuses_non_table_projects_value(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    _make_clone(root, "repo-one")
    config_path = codex_home / CONFIG_NAME
    config_path.write_text('projects = "oops"\n', encoding="utf-8")

    with pytest.raises(ValueError, match="expected \\[projects\\] to be a table"):
        ensure_codex_trusted_clone_roots(codex_home, (root,))


@pytest.mark.parametrize(
    "inline_config",
    [
        "projects = {}\n",
        'projects = { "/other" = { trust_level = "trusted" } }\n',
    ],
)
def test_refuses_inline_projects_table_with_clear_diagnostic(
    tmp_path: Path, inline_config: str
) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    _make_clone(root, "repo-one")
    config_path = codex_home / CONFIG_NAME
    config_path.write_text(inline_config, encoding="utf-8")

    with pytest.raises(ValueError, match="inline table"):
        ensure_codex_trusted_clone_roots(codex_home, (root,))

    assert config_path.read_text(encoding="utf-8") == inline_config


def test_concurrent_unrelated_edit_to_existing_config_is_preserved_on_retry(
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    clone_a = _make_clone(root, "alpha")
    clone_b = _make_clone(root, "beta")
    config_path = codex_home / CONFIG_NAME
    config_path.write_text('model = "initial"\n', encoding="utf-8")

    calls = 0

    def concurrent_edit() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            config_path.write_text(
                f'model = "updated"\n\n[projects."{clone_a}"]\ntrust_level = "untrusted"\n',
                encoding="utf-8",
            )

    ensure_codex_trusted_clone_roots(codex_home, (root,), _before_publish=concurrent_edit)

    assert calls == 2
    parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert parsed == {
        "model": "updated",
        "projects": {
            str(clone_a): {"trust_level": "untrusted"},
            str(clone_b): {"trust_level": "trusted"},
        },
    }


def test_concurrent_first_creation_preserves_new_file_and_appends_missing(
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    clone_a = _make_clone(root, "alpha")
    clone_b = _make_clone(root, "beta")
    config_path = codex_home / CONFIG_NAME

    calls = 0

    def concurrent_create() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            config_path.write_text(
                f'model = "created"\n\n[projects."{clone_a}"]\ntrust_level = "untrusted"\n',
                encoding="utf-8",
            )

    ensure_codex_trusted_clone_roots(codex_home, (root,), _before_publish=concurrent_create)

    assert calls == 2
    parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert parsed == {
        "model": "created",
        "projects": {
            str(clone_a): {"trust_level": "untrusted"},
            str(clone_b): {"trust_level": "trusted"},
        },
    }


def test_concurrent_chmod_is_preserved_on_retry(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    clone = _make_clone(root, "alpha")
    config_path = codex_home / CONFIG_NAME
    config_path.write_text('model = "example"\n', encoding="utf-8")
    config_path.chmod(0o640)

    calls = 0

    def tighten_mode() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            config_path.chmod(0o600)

    ensure_codex_trusted_clone_roots(codex_home, (root,), _before_publish=tighten_mode)

    assert calls == 2
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert parsed == {
        "model": "example",
        "projects": {str(clone): {"trust_level": "trusted"}},
    }


def test_persistent_concurrent_mutation_fails_closed_without_clobbering(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    _make_clone(root, "alpha")
    config_path = codex_home / CONFIG_NAME
    config_path.write_text('model = "v0"\n', encoding="utf-8")

    calls = 0

    def keep_mutating() -> None:
        nonlocal calls
        calls += 1
        config_path.write_text(f'model = "v{calls}"\n', encoding="utf-8")

    with pytest.raises(ValueError, match="changed concurrently during update"):
        ensure_codex_trusted_clone_roots(codex_home, (root,), _before_publish=keep_mutating)

    assert calls == 3
    assert config_path.read_text(encoding="utf-8") == 'model = "v3"\n'


def test_handles_special_characters_in_clone_path(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    clone = _make_clone(root, 'repo "quoted" \\ name')

    ensure_codex_trusted_clone_roots(codex_home, (root,))

    parsed = tomllib.loads((codex_home / CONFIG_NAME).read_text(encoding="utf-8"))
    assert parsed == {"projects": {str(clone): {"trust_level": "trusted"}}}


def test_concurrent_calls_produce_valid_toml_with_no_duplicates(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    root = tmp_path / "repos"
    clones = [_make_clone(root, f"repo-{index}") for index in range(8)]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            pool.submit(ensure_codex_trusted_clone_roots, codex_home, (root,)) for _ in range(16)
        ]
        for future in futures:
            future.result()

    text = (codex_home / CONFIG_NAME).read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert parsed == {"projects": {str(clone): {"trust_level": "trusted"} for clone in clones}}
    assert not [name for name in os.listdir(codex_home) if name.endswith(".tmp")]
