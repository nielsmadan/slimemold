import json
import os
from pathlib import Path

import pytest

from fixtures.cycle_wire import ID, STARTED, A
from slimemold.fleet_cycle.cycle_record import (
    LIMIT,
    Asked,
    Cycle,
    load,
    plain,
    save,
    updated,
    with_new,
)

WHOLE: dict[str, object] = {
    "agent": "alder",
    "session_id": A,
    "harness": "claude",
    "pid": 10,
    "process_started_at": STARTED,
    "state": "rung",
    "message": "cb_00000000000a",
    "attempt": 1,
    "asked_at": 990,
    "detail": None,
}
ALDER = Asked("alder", A, "claude", 10, STARTED, "rung", "cb_00000000000a", 1, 990)


def written(path: Path, document: object) -> Path:
    path.write_text(json.dumps(document))
    path.chmod(0o600)
    return path


def document(*sessions: object, **more: object) -> dict[str, object]:
    return {"version": 1, "id": ID, "started_at": 900, "sessions": list(sessions), **more}


def test_a_record_survives_being_saved_and_read(tmp_path: Path) -> None:
    path = tmp_path / "cycle.json"
    cycle = Cycle(ID, 900, (ALDER, Asked("birch", "0b0b", "pi", None, None)))
    save(path, cycle)
    assert load(path) == cycle
    assert path.stat().st_mode & 0o777 == 0o600
    assert load(written(path, document(WHOLE))) == Cycle(ID, 900, (ALDER,))
    assert load(tmp_path / "missing.json") is None


@pytest.mark.parametrize(
    "change",
    [
        {"agent": "Not A Name"},
        {"session_id": "two words"},
        {"harness": 7},
        {"pid": 0},
        {"pid": True},
        {"process_started_at": "a\x1bb"},
        {"state": "gone"},
        {"message": "not-an-id"},
        {"attempt": -1},
        {"asked_at": 1.5},
        {"detail": "a\x1bb"},
        {"detail": "x" * 201},
        {"extra": 1},
    ],
)
def test_a_session_record_with_an_unusable_value_is_refused(
    tmp_path: Path, change: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match="unreadable cycle record"):
        load(written(tmp_path / "cycle.json", document({**WHOLE, **change})))


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        json.dumps({"id": ID, "started_at": 1, "sessions": []}),
        json.dumps(document(id="short")),
        json.dumps(document(started_at=-1)),
        json.dumps(document(started_at=True)),
        json.dumps(document(sessions={})),
        json.dumps(document(more=1)),
        json.dumps(document(WHOLE, WHOLE)),
        json.dumps(document({"agent": "alder"})),
    ],
)
def test_a_record_that_is_not_whole_is_refused_and_left_alone(tmp_path: Path, text: str) -> None:
    path = tmp_path / "cycle.json"
    path.write_text(text)
    path.chmod(0o600)
    with pytest.raises(ValueError, match=r"unreadable cycle record .* Move it away"):
        load(path)
    assert path.read_text() == text


def test_a_record_from_another_version_says_so(tmp_path: Path) -> None:
    path = written(tmp_path / "cycle.json", document(version=2))
    with pytest.raises(ValueError, match=r"written by another version of this command \(2\)"):
        load(path)


def test_only_a_private_regular_file_of_bounded_size_is_read(tmp_path: Path) -> None:
    real = written(tmp_path / "real.json", document())
    link = tmp_path / "cycle.json"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="unreadable cycle record"):
        load(link)
    link.unlink()
    os.mkfifo(link)
    with pytest.raises(ValueError, match="unreadable cycle record"):
        load(link)
    real.chmod(0o644)
    with pytest.raises(ValueError, match="unreadable cycle record"):
        load(real)
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (LIMIT + 1))
    big.chmod(0o600)
    with pytest.raises(ValueError, match="exceeds its size limit"):
        load(big)
    non_text = tmp_path / "bytes.json"
    non_text.write_bytes(b"\xff\xfe")
    non_text.chmod(0o600)
    with pytest.raises(ValueError, match="unreadable cycle record"):
        load(non_text)


def test_a_record_too_large_to_read_back_is_not_written(tmp_path: Path) -> None:
    path = tmp_path / "cycle.json"
    many = tuple(Asked(f"agent{n}", f"s{n:05d}", "pi", None, None) for n in range(2500))
    with pytest.raises(ValueError, match="would exceed its size limit"):
        save(path, Cycle(ID, 900, many))
    assert not path.exists()


def test_text_kept_for_a_person_is_printable_and_short() -> None:
    assert plain("a\x1b[31mb\n") == "a?[31mb?"
    assert plain("x" * 300) == "x" * 199 + "…"
    assert plain(ValueError("plain words")) == "plain words"


def test_sessions_are_changed_and_added_by_session_id() -> None:
    other = Asked("alder", "0e0e", "claude", 11, STARTED)
    cycle = Cycle(ID, 900, (ALDER, other))
    changed = updated(cycle, Asked("alder", "0e0e", "claude", 11, STARTED, "refused"))
    assert [s.state for s in changed.sessions] == ["rung", "refused"]
    added = with_new(cycle, [other, Asked("birch", "0b0b", "pi", None, None)])
    assert [s.session_id for s in added.sessions] == [A, "0e0e", "0b0b"]
