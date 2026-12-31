import os
from pathlib import Path

import pytest

from slimemold.diagnostics.cleanup_tree import (
    HOLDING,
    Unsafe,
    held,
    leftover,
    measure,
    real_directory,
)
from slimemold.spores.spore_checkout import identity


def test_size_counts_a_file_with_two_names_once(tmp_path: Path) -> None:
    path = tmp_path / "tree"
    path.mkdir()
    (path / "a").write_bytes(b"x" * 50_000)
    os.link(path / "a", path / "b")

    expected = sum(item.lstat().st_blocks * 512 for item in (path, path / "a"))
    assert measure(path).allocated_bytes == expected


def test_size_does_not_follow_links(tmp_path: Path) -> None:
    (tmp_path / "big").write_bytes(b"x" * 500_000)
    path = tmp_path / "tree"
    path.mkdir()
    (path / "link").symlink_to(tmp_path / "big")

    assert measure(path).allocated_bytes < 100_000


def test_other_owner_is_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getuid", lambda: tmp_path.stat().st_uid + 1)

    assert measure(tmp_path).foreign_owner


def test_path_through_a_link_is_not_real(tmp_path: Path) -> None:
    (tmp_path / "real/inner").mkdir(parents=True)
    (tmp_path / "link").symlink_to("real")

    with pytest.raises(Unsafe, match="leads through a symlink"):
        real_directory(tmp_path.resolve() / "link/inner")


def test_new_entry_at_the_old_place_keeps_both(tmp_path: Path) -> None:
    path = tmp_path.resolve() / "tree"
    path.mkdir()
    (path / "old").touch()

    with (
        pytest.raises(Unsafe, match="a new entry took the old place"),
        held(path, identity(path.stat())) as item,
    ):
        path.mkdir()
        item.put_back()

    [holding] = path.parent.glob(f"{HOLDING}*")
    assert (holding / "tree/old").exists()
    assert path.is_dir()


def test_swapped_folder_is_put_back(tmp_path: Path) -> None:
    path = tmp_path.resolve() / "tree"
    path.mkdir()

    with pytest.raises(Unsafe, match="changed before removal"), held(path, (1, 1)):
        pytest.fail("held another folder")
    assert os.listdir(path.parent) == ["tree"]


def test_leftover_before_the_last_check_has_not_begun(tmp_path: Path) -> None:
    (tmp_path / "tree").mkdir()

    found = leftover(tmp_path)

    assert (found.name, found.began) == ("tree", None)
