import json
import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from slimemold.runtime import files, launch_records


@pytest.mark.parametrize(
    "read",
    [
        lambda path: json.loads(files.read_file(path, 100, private=True) or b""),
        launch_records.read_member,
    ],
    ids=["file", "launch record"],
)
def test_a_replacement_that_takes_a_while_is_waited_for(
    read: Callable[[Path], object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, old = tmp_path / "state.json", tmp_path / "old.json"
    files.replace_file(path, '{"state": "new"}')
    files.replace_file(old, "{}")
    unlinked, real_open = os.open(old, os.O_RDONLY), os.open
    old.unlink()
    until = time.monotonic() + 0.015

    def open_during_the_rename(
        target: object, flags: int, *rest: int, dir_fd: int | None = None
    ) -> int:
        if target == path and time.monotonic() < until:
            return os.dup(unlinked)
        return real_open(target, flags, *rest, dir_fd=dir_fd)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", open_during_the_rename)
    try:
        assert read(path) == {"state": "new"}
    finally:
        os.close(unlinked)
