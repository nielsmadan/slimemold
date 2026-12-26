import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from fixtures.rules_fixture import LIST, list_bytes
from slimemold.config import recipient_list, rule_store
from slimemold.config.service_policy import ClockPolicy
from slimemold.config.sync import Settings


def settings(path: Path, *names: str) -> Settings:
    return Settings(path, path, path, path, path, {}, config_recipients=frozenset(names))


def linked(path: Path, data: bytes | None) -> None:
    if data is not None:
        target = path.parent / rule_store.link_target(path.name)
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
    path.symlink_to(rule_store.link_target(path.name))


def foreign_link(path: Path) -> None:
    other = path.with_name("elsewhere.toml")
    other.write_bytes(list_bytes("example"))
    path.symlink_to(other)


def unreadable(path: Path) -> None:
    path.write_bytes(list_bytes("example"))
    path.chmod(0)


DAMAGE: dict[str, Callable[[Path], object]] = {
    "bad toml": lambda path: path.write_text("clock_recipients = [\n"),
    "not text": lambda path: path.write_bytes(b"\xff\n"),
    "extra key": lambda path: path.write_bytes(list_bytes("example") + b"other = 1\n"),
    "no key": lambda path: path.write_text(""),
    "not a list": lambda path: path.write_text('clock_recipients = "example"\n'),
    "empty": lambda path: path.write_text("clock_recipients = []\n"),
    "bad name": lambda path: path.write_bytes(list_bytes("not a name")),
    "unreadable": unreadable,
    "dangling link": lambda path: linked(path, None),
    "foreign link": foreign_link,
    "directory": Path.mkdir,
    "fifo": os.mkfifo,
}


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_damaged_list_is_an_error_and_never_the_config_key(tmp_path: Path, damage: str) -> None:
    DAMAGE[damage](tmp_path / LIST)
    config = tmp_path / "config.toml"
    with pytest.raises(recipient_list.Damaged, match=rf"^{LIST}: .*--overwrite-rules"):
        recipient_list.listed(config, settings(tmp_path, "fallback"))


@pytest.mark.parametrize("link", [False, True])
def test_an_installed_list_decides_within_the_policy(tmp_path: Path, link: bool) -> None:
    path = tmp_path / LIST
    data = list_bytes("example", "other")
    if link:
        linked(path, data)
    else:
        path.write_bytes(data)
    config = tmp_path / "config.toml"
    found = settings(tmp_path, "fallback")
    assert recipient_list.listed(config, found) == {"example", "other"}
    policy = ClockPolicy(frozenset({"other", "fallback"}))
    assert recipient_list.permitted(config, found, policy) == {"other"}


def test_without_a_list_file_the_config_key_decides(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    found = settings(tmp_path, "example", "other")
    assert recipient_list.installed(config) is None
    policy = ClockPolicy(frozenset({"other"}))
    assert recipient_list.permitted(config, found, policy) == {"other"}
    assert recipient_list.notes(config, found) == []


def test_a_directory_in_the_lists_place_is_named_as_not_a_file(tmp_path: Path) -> None:
    (tmp_path / LIST).mkdir()
    with pytest.raises(recipient_list.Damaged, match="expected a regular file"):
        recipient_list.installed(tmp_path / "config.toml")


@pytest.mark.parametrize(
    ("schedule", "expected"),
    [
        (None, []),
        (b"", []),
        (b"\xff", ["scheduled agents were not checked against recipients.toml: "]),
        (b"nonsense", ["not every scheduled agent was checked against recipients.toml: "]),
    ],
)
def test_a_schedule_that_cannot_be_checked_is_said(
    tmp_path: Path, schedule: bytes | None, expected: list[str]
) -> None:
    (tmp_path / LIST).write_bytes(list_bytes("example"))
    path = None
    if schedule is not None:
        path = tmp_path / "schedule"
        path.write_bytes(schedule)
    found = replace(settings(tmp_path), schedule_file=path)
    notes = recipient_list.notes(tmp_path / "config.toml", found)
    assert [note[: len(start)] for note, start in zip(notes, expected, strict=True)] == expected


def test_without_an_admin_list_the_installed_list_alone_is_permitted(tmp_path: Path) -> None:
    (tmp_path / LIST).write_bytes(list_bytes("example"))
    config = tmp_path / "config.toml"
    found = settings(tmp_path, "fallback")
    assert recipient_list.permitted(config, found, ClockPolicy(None)) == {"example"}


def test_without_an_admin_list_a_missing_list_is_an_error_and_never_the_config_key(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.toml"
    with pytest.raises(recipient_list.Damaged, match=rf"^{LIST}: missing, .*no list"):
        recipient_list.permitted(config, settings(tmp_path, "fallback"), ClockPolicy(None))


def test_without_an_admin_list_an_empty_list_is_damaged(tmp_path: Path) -> None:
    (tmp_path / LIST).write_text("clock_recipients = []\n")
    with pytest.raises(recipient_list.Damaged, match="nonempty list"):
        recipient_list.permitted(
            tmp_path / "config.toml", settings(tmp_path, "fallback"), ClockPolicy(None)
        )
