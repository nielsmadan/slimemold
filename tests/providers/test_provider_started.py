from pathlib import Path

import pytest

from slimemold.providers.provider_started import NAME, changing, load, provider_at, read


def test_the_history_grows_only_with_a_change_and_holds_an_unfinished_one(tmp_path: Path) -> None:
    now = [100.0]

    def write(chosen: dict[str, str | None], *, fails: bool = False) -> None:
        with changing(tmp_path, chosen, lambda: now[0]):
            now[0] += 5
            if fails:
                raise OSError("disk full")

    write({"alder": "openai", "birch": "router"})
    now[0] = 200
    write({"alder": "router", "birch": "router"})
    now[0] = 300
    write({"alder": None, "birch": "router"})
    now[0] = 400
    with pytest.raises(OSError, match="disk full"):
        write({"alder": "openai", "birch": "openai"}, fails=True)
    assert load(tmp_path)["birch"] == [(100, None), (105, "router"), (400, None)]
    now[0] = 500
    write({"alder": "openai", "birch": "router"})
    assert load(tmp_path) == {
        "alder": [
            (100, None),
            (105, "openai"),
            (200, None),
            (205, "router"),
            (300, None),
            (505, "openai"),
        ],
        "birch": [(100, None), (105, "router"), (400, None), (505, "router")],
    }


@pytest.mark.parametrize(
    ("started", "provider"),
    [(50, None), (102, None), (115, None), (116, "openai"), (199, "openai"), (203, None)],
)
def test_a_session_is_on_the_provider_its_entry_named_when_it_started(
    started: float, provider: str | None
) -> None:
    changes = [(100, None), (105, "openai"), (200, None), (205, "router")]
    assert provider_at(changes, started) == provider


@pytest.mark.parametrize("text", ["{", "[]", '{"alder": 3}', '{"alder": [["x", "openai"]]}'])
def test_an_unreadable_history_says_nothing(tmp_path: Path, text: str) -> None:
    (tmp_path / NAME).write_text(text)
    (tmp_path / NAME).chmod(0o600)
    assert load(tmp_path) == {}


def test_a_history_out_of_order_says_nothing() -> None:
    changes = [(500, None), (505, "openai"), (100, None), (105, "router")]
    assert provider_at(changes, 300) is None


def test_read_distinguishes_missing_from_unreadable_or_out_of_order(tmp_path: Path) -> None:
    assert read(tmp_path) is None
    with changing(tmp_path, {"alder": "openai"}, lambda: 100.0):
        pass
    assert read(tmp_path) == {"alder": [(100, None), (100, "openai")]}
    for bad in [
        "{",
        "[]",
        '{"alder": 3}',
        '{"alder": [[true, "openai"]]}',
        '{"alder": [[-1, "openai"]]}',
        '{"alder": [[200, "openai"], [100, "router"]]}',
    ]:
        (tmp_path / NAME).write_text(bad)
        (tmp_path / NAME).chmod(0o600)
        with pytest.raises(ValueError, match="unreadable rendered provider history"):
            read(tmp_path)
