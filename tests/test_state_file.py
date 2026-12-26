import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

import pytest

from slimemold import alerts, cli, state_file
from slimemold.events import STATE_DAMAGED, Sink
from slimemold.files import ReplacedError, SizeLimitError, UnusableFileError
from slimemold.state_file import (
    INT,
    STR,
    DamagedStateError,
    StateFile,
    damage_event,
    decode_record,
    exact,
    move_aside,
    whole,
)
from slimemold.store import NAME as HISTORY
from slimemold.store import Entry, append, connect


@dataclass(frozen=True)
class Inner:
    flag: bool
    note: str | None = None


@dataclass(frozen=True)
class Sample:
    name: str
    count: int
    ratio: float
    tags: tuple[str, ...]
    inner: Inner


def decode_sample(data: object) -> Sample:
    found = exact(data, {"version": INT, "item": (dict,)})
    if found["version"] != 1:
        raise ValueError("unexpected version")
    return decode_record(Sample, found["item"])


def make_store(
    rule: state_file.DamageRule,
    *,
    limit: int = state_file.DEFAULT_LIMIT,
    private: bool = False,
    durable: bool = False,
) -> StateFile[Sample | None]:
    return StateFile(
        "sample.json",
        decode_sample,
        lambda item: None if item is None else {"version": 1, "item": asdict(item)},
        lambda: None,
        rule,
        limit=limit,
        private=private,
        durable=durable,
    )


def test_missing_save_read_and_unlink_on_none(tmp_path: Path) -> None:
    store = make_store("stop", durable=True)
    path = tmp_path / "sample.json"
    assert store.read(path) is None
    item = Sample("a", 3, 1.5, ("x", "y"), Inner(True, "ok"))
    store.save(path, item)
    assert store.read(path) == item
    store.save(path, None)
    assert not path.exists()


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff\xfe",
        b"{",
        b"[]",
        b"[" * 10_000,
        b'{"version": 2, "item": {}}',
        b'{"version": true, "item": {}}',
        b'{"version": 1, "item": {}, "extra": 1}',
        json.dumps(
            {
                "version": 1,
                "item": {
                    "name": "a",
                    "count": True,
                    "ratio": 1.0,
                    "tags": [],
                    "inner": {"flag": True, "note": None},
                },
            }
        ).encode(),
        json.dumps(
            {
                "version": 1,
                "item": {
                    "name": "a",
                    "count": 1,
                    "ratio": 1.0,
                    "tags": "not-list",
                    "inner": {"flag": True, "note": None},
                },
            }
        ).encode(),
    ],
)
def test_damaged_content_raises_damaged_state_error_and_leaves_file_alone_on_read(
    tmp_path: Path, raw: bytes
) -> None:
    store = make_store("start-empty")
    path = tmp_path / "sample.json"
    path.write_bytes(raw)
    with pytest.raises(DamagedStateError) as caught:
        store.read(path)
    assert caught.value.path == path
    assert path.read_bytes() == raw
    assert list(tmp_path.iterdir()) == [path]


def test_exact_printable_partial_and_whole() -> None:
    assert exact({"k": "ok"}, {"k": STR}, printable_text=True) == {"k": "ok"}
    with pytest.raises(TypeError):
        exact({"k": "bad\x07"}, {"k": STR}, printable_text=True)
    assert decode_record(Inner, {"flag": False}, partial=True) == Inner(False, None)
    with pytest.raises(TypeError):
        decode_record(Inner, {"flag": False})
    with pytest.raises(TypeError):
        decode_record(Inner, {"note": "x"}, partial=True)
    assert whole(5, minimum=1, below=6) == 5
    for bad in (True, 0, 6, "5"):
        with pytest.raises(ValueError):
            whole(bad, minimum=1, below=6)


def test_size_limit_on_read_and_write(tmp_path: Path) -> None:
    store = make_store("stop", limit=64)
    path = tmp_path / "sample.json"
    with pytest.raises(SizeLimitError, match="exceeds its size limit"):
        store.save(path, Sample("a" * 80, 1, 1.0, (), Inner(True)))
    assert not path.exists()
    path.write_text(" " * 80)
    reported: list[DamagedStateError] = []
    assert store.open(path, reported.append) is None
    assert len(reported) == 1
    assert "exceeds its size limit" in reported[0].detail
    assert path.read_text() == " " * 80


def test_io_error_and_unusable_file_never_move_anything_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store("start-empty", private=True)
    path = tmp_path / "sample.json"
    path.write_text("{")
    os.chmod(path, 0o644)
    reported: list[DamagedStateError] = []
    with pytest.raises(UnusableFileError):
        store.open(path, reported.append)
    assert path.read_text() == "{"
    assert reported == []
    assert list(tmp_path.glob("sample.json.damaged-*")) == []

    os.chmod(path, 0o600)
    monkeypatch.setattr(
        state_file, "read_stat", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("denied"))
    )
    with pytest.raises(PermissionError):
        store.open(path, reported.append)
    assert path.read_text() == "{"
    assert reported == []
    assert list(tmp_path.glob("sample.json.damaged-*")) == []

    link = tmp_path / "link.json"
    link.symlink_to(path)
    monkeypatch.undo()
    with pytest.raises(OSError):
        store.open(link, reported.append)
    assert link.is_symlink()
    assert reported == []


def test_start_empty_moves_damaged_file_aside_without_overwriting_and_reports_once(
    tmp_path: Path,
) -> None:
    store = make_store("start-empty")
    path = tmp_path / "sample.json"
    reported: list[DamagedStateError] = []
    path.write_text("{first")
    assert store.open(path, reported.append, now=lambda: 1_800_000_000.0) is None
    assert not path.exists()
    assert len(reported) == 1
    first_backup = reported[0].moved_to
    assert first_backup is not None
    assert first_backup.name == "sample.json.damaged-20270115-080000"
    assert first_backup.read_text() == "{first"

    path.write_text("{second")
    assert store.open(path, reported.append, now=lambda: 1_800_000_000.0) is None
    assert len(reported) == 2
    second_backup = reported[1].moved_to
    assert second_backup is not None
    assert second_backup.name == "sample.json.damaged-20270115-080000-1"
    assert first_backup.read_text() == "{first"
    assert second_backup.read_text() == "{second"

    # Subsequent runs find no damaged file and emit nothing more.
    assert store.open(path, reported.append, now=lambda: 1_800_000_300.0) is None
    assert len(reported) == 2


def test_move_aside_refuses_to_move_a_concurrently_replaced_file(tmp_path: Path) -> None:
    path = tmp_path / "sample.json"
    path.write_text("{bad")
    old_stat = path.lstat()
    fresh = tmp_path / "fresh"
    fresh.write_text('{"good": true}\n')
    fresh.replace(path)
    with pytest.raises(ReplacedError):
        move_aside(path, old_stat, 1_800_000_000.0)
    assert path.read_text() == '{"good": true}\n'
    assert list(tmp_path.glob("sample.json.damaged-*")) == []


def test_stop_rule_leaves_file_alone_and_deduplicates_alerts_per_day_over_several_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store("stop")
    state = tmp_path / "state"
    config = tmp_path / "config"
    (config / "slimemold").mkdir(parents=True)
    state.mkdir()
    (config / "slimemold/alerts.toml").write_text('room = "alerts"\n')
    alerts.save_position(state / "alerts.json", 0)

    path = state / "sample.json"
    path.write_text("{broken")
    history = state / HISTORY
    delivered: dict[str, alerts.Alert] = {}

    def fake_send(room: str, alert: alerts.Alert, env: object, **kw: object) -> None:
        delivered.setdefault(alert.key, alert)

    monkeypatch.setattr(cli, "send", fake_send)
    paths = cli.ClockPaths(tmp_path, config, state, {})

    def run_at(at: int) -> list[alerts.Alert]:
        conn = connect(history)
        try:

            def record(body: object, tid: str | None) -> None:
                assert isinstance(body, dict)
                append(conn, Entry(at, f"run-{at}", tid, "event", {**body, "at": at}))

            sink = Sink(emit=lambda _line: None, record=record)
            assert store.open(path, cli.sink_reporter(sink)) is None
        finally:
            conn.close()
        faults: list[alerts.Alert] = []
        cli.deliver_alerts(paths, history, faults)
        return faults

    # Four runs on the same UTC day share one alert key; stagedoor delivers once.
    keys = [run_at(1_800_000_000 + step * 300)[0].key for step in range(4)]
    assert len(set(keys)) == 1
    assert keys[0].endswith("-2027-01-15")
    assert len(delivered) == 1
    only = next(iter(delivered.values()))
    assert "sample.json is damaged" in only.text and "left alone" in only.text
    assert path.read_text() == "{broken"
    assert not list(state.glob(".*.reported"))

    # Next UTC day gets a fresh key so a still-stopped round is reminded once per day.
    next_day = run_at(1_800_086_400)[0].key
    assert next_day.endswith("-2027-01-16")
    assert len(delivered) == 2
    assert (
        damage_event(DamagedStateError(path, "invalid JSON", "0123456789abcdef", "stop"))["event"]
        == STATE_DAMAGED
    )
