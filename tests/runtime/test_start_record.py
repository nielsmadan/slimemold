import errno
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.runtime import start_record
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process


def _proc(pid: int, started_at: int) -> Process:
    return Process(parent=1, start=datetime.fromtimestamp(started_at, UTC), executable="/bin/sh")


def _record(**overrides: object) -> start_record.StartRecord:
    base: dict[str, object] = {
        "agent": "demo",
        "attempt_id": "att-1",
        "state": "requested",
        "source": "wake",
        "harness": "claude",
        "created_at": 1000,
        "deadline": 1300,
        "updated_at": 1000,
        "starter": Generation(10, 999),
    }
    base.update(overrides)
    return start_record.StartRecord(**base)  # type: ignore[arg-type]


def test_save_and_load_roundtrip_is_private(tmp_path: Path) -> None:
    record = _record(
        state="opening",
        session_id="sess-1",
        socket=str(tmp_path / "claude-demo.tmux"),
        tmux_server=Generation(20, 1001),
        for_wake=True,
    )
    start_record.save(tmp_path, record)
    loaded = start_record.load(tmp_path, "demo")
    assert loaded == record
    path = start_record.record_path(tmp_path, "demo")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(start_record.starts_dir(tmp_path).stat().st_mode) == 0o700


def test_load_missing_returns_none(tmp_path: Path) -> None:
    assert start_record.load(tmp_path, "demo") is None


def test_lock_blocks_second_holder_and_releases(tmp_path: Path) -> None:
    with (
        start_record.start_lock(tmp_path, "demo"),
        pytest.raises(start_record.StartBusyError),
        start_record.start_lock(tmp_path, "demo"),
    ):
        pass
    with start_record.start_lock(tmp_path, "demo"):
        assert start_record.load(tmp_path, "demo") is None


def test_lock_rejects_symlink_and_world_readable_mode(tmp_path: Path) -> None:
    directory = start_record.starts_dir(tmp_path)
    directory.mkdir(mode=0o700)
    target = tmp_path / "real.lock"
    target.write_text("")
    lock = directory / "demo.lock"
    lock.symlink_to(target)
    with pytest.raises(OSError) as exc_info, start_record.start_lock(tmp_path, "demo"):
        pass
    assert exc_info.value.errno == errno.ELOOP
    lock.unlink()
    lock.write_text("")
    os.chmod(lock, 0o644)
    with pytest.raises(ValueError, match="not private"), start_record.start_lock(tmp_path, "demo"):
        pass


def test_lock_fails_closed_on_enotsup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(_fd: int, _wait: float) -> None:
        raise OSError(errno.ENOTSUP, "operation not supported")

    monkeypatch.setattr(start_record, "acquire_lock", unsupported)
    with pytest.raises(OSError) as exc_info, start_record.start_lock(tmp_path, "demo"):
        pass
    assert exc_info.value.errno == errno.ENOTSUP


def test_begin_record_refuses_active_and_allows_after_settled() -> None:
    active = _record(state="opening")
    with pytest.raises(start_record.StartActiveError) as exc:
        start_record.begin_record(active, _record(attempt_id="att-2", state="announced"))
    assert exc.value.record == active
    settled = _record(attempt_id="att-1", state="failed", reason="crashed")
    fresh = start_record.begin_record(settled, _record(attempt_id="att-2", state="announced"))
    assert fresh.attempt_id == "att-2"
    with pytest.raises(start_record.InvalidTransitionError):
        start_record.begin_record(None, _record(state="live", session_id="s1"))


def test_transitions_enforce_attempt_fencing_and_idempotency() -> None:
    req = _record(state="requested", sandboxed_request=True)
    with pytest.raises(start_record.SupersededError):
        start_record.transition_record(
            req, attempt_id="older", state="failed", now=1010, reason="crashed"
        )
    assert (
        start_record.transition_record(
            req,
            attempt_id="att-1",
            state="live",
            now=1005,
            session_id="sess-1",
            clear_starter=True,
            sandboxed_request=False,
        ).state
        == "live"
    )
    ann = start_record.transition_record(
        req,
        attempt_id="att-1",
        state="announced",
        now=1005,
        marker="mk-1",
        sandboxed_request=False,
        starter=Generation(11, 1004),
    )
    opening = start_record.transition_record(
        ann,
        attempt_id="att-1",
        state="opening",
        now=1006,
        socket="/var/run/demo.tmux",
    )
    opening_with_server = start_record.transition_record(
        opening,
        attempt_id="att-1",
        state="opening",
        now=1007,
        tmux_server=Generation(12, 1005),
    )
    opening_with_finisher = start_record.transition_record(
        opening_with_server,
        attempt_id="att-1",
        state="opening",
        now=1008,
        starter=Generation(13, 1008),
    )
    live = start_record.transition_record(
        opening_with_finisher,
        attempt_id="att-1",
        state="live",
        now=1010,
        session_id="sess-1",
        clear_starter=True,
    )
    assert live.starter is None
    assert (
        start_record.transition_record(
            live, attempt_id="att-1", state="live", now=1020, session_id="sess-1"
        )
        == live
    )
    with pytest.raises(start_record.InvalidTransitionError):
        start_record.transition_record(
            live, attempt_id="att-1", state="live", now=1020, session_id="other"
        )
    with pytest.raises(start_record.InvalidTransitionError):
        start_record.transition_record(
            live, attempt_id="att-1", state="failed", now=1020, reason="late_error"
        )


def test_failed_is_idempotent_and_preserves_first_reason() -> None:
    ann = _record(state="announced")
    failed = start_record.transition_record(
        ann, attempt_id="att-1", state="failed", now=1005, reason="spawn_failed", message="boom"
    )
    again = start_record.transition_record(
        failed, attempt_id="att-1", state="failed", now=1006, reason="crashed", message="later"
    )
    assert again == failed


def test_needs_settlement_covers_sandbox_dead_starter_and_deadline() -> None:
    alive_table = {10: _proc(10, 999)}
    reused_table = {10: _proc(10, 1000)}
    sandbox_req = _record(state="requested", sandboxed_request=True, starter=None)
    assert not start_record.needs_settlement(sandbox_req, {}, 1299)
    assert start_record.needs_settlement(sandbox_req, {}, 1300)

    opening = _record(state="opening", starter=Generation(10, 999))
    assert not start_record.needs_settlement(opening, alive_table, 1299)
    assert start_record.needs_settlement(opening, reused_table, 1299)
    assert start_record.needs_settlement(opening, alive_table, 1300)

    # With a recorded tmux_server, its liveness governs before the deadline regardless of starter.
    with_server = _record(
        state="opening", starter=Generation(10, 999), tmux_server=Generation(20, 998)
    )
    assert not start_record.needs_settlement(with_server, {20: _proc(20, 998)}, 1299)
    assert start_record.needs_settlement(with_server, alive_table, 1299)
    assert start_record.needs_settlement(with_server, {20: _proc(20, 998)}, 1300)
    assert not start_record.needs_settlement(
        _record(state="opening", starter=None, tmux_server=Generation(20, 998)),
        {20: _proc(20, 998)},
        1299,
    )

    pre_announce = _record(state="requested", sandboxed_request=False, starter=Generation(10, 999))
    assert not start_record.needs_settlement(pre_announce, alive_table, 1010)
    assert start_record.needs_settlement(pre_announce, {}, 1010)
    assert not start_record.needs_settlement(
        _record(state="failed", reason="crashed", starter=None), {}, 1400
    )


def test_decode_rejects_bad_schema_keys_agent_and_duplicates(tmp_path: Path) -> None:
    valid = json.loads(start_record.encode(_record()))
    assert start_record.decode(json.dumps(valid)).agent == "demo"

    for mutated in (
        {**valid, "schema_version": 2},
        {**valid, "schema_version": True},
        {**valid, "extra": 1},
        {k: v for k, v in valid.items() if k != "for_wake"},
        {**valid, "deadline": 999},
        {**valid, "state": "live", "session_id": None},
        {**valid, "state": "failed", "reason": None},
        {**valid, "socket": "relative.tmux"},
        {**valid, "starter": {"pid": True, "started_at": 100}},
        {**valid, "sandboxed_request": True, "state": "opening"},
        {**valid, "cause": "bad\u2028line"},
        {**valid, "message": "bad\x85ctrl"},
    ):
        with pytest.raises(ValueError):
            start_record.decode(json.dumps(mutated))

    with pytest.raises(ValueError, match="size limit"):
        start_record.encode(_record(cause="x" * start_record.RECORD_LIMIT))

    dup = start_record.encode(_record()).replace('"agent": "demo"', '"agent": "demo", "agent": "x"')
    with pytest.raises(ValueError, match="duplicate"):
        start_record.decode(dup)

    wrong = _record(agent="other")
    start_record.save(tmp_path, wrong)
    start_record.record_path(tmp_path, "other").rename(start_record.record_path(tmp_path, "demo"))
    with pytest.raises(ValueError, match="names other"):
        start_record.load(tmp_path, "demo")


def test_utc_timestamp_formatting_and_parsing() -> None:
    assert start_record.format_utc(1767204030) == "2025-12-31T18:00:30Z"
    assert start_record.parse_utc("2025-12-31T18:00:30Z") == 1767204030
    assert start_record.parse_utc("2025-12-31T18:00:30.5Z") == 1767204030
    for bad in ("2025-12-31T18:00:30+01:00", "2025-12-31T18:00:30", "nope"):
        with pytest.raises(ValueError):
            start_record.parse_utc(bad)


def test_validate_record_rejects_unhashable_field_types() -> None:
    base = json.loads(start_record.encode(_record()))
    for field in ("agent", "state", "source", "harness"):
        with pytest.raises(ValueError):
            start_record.decode(json.dumps({**base, field: []}))


def test_request_storage_and_resolve_cause(tmp_path: Path) -> None:
    live = _record(
        state="live", session_id="sess-1", attempt_id="att-live", cause="schedule demo:1"
    )
    start_record.save(tmp_path, live)
    req = _record(
        state="requested",
        attempt_id="req-1",
        sandboxed_request=True,
        starter=None,
        cause="wake",
    )
    start_record.save_request(tmp_path, req)
    assert start_record.load(tmp_path, "demo") == live
    assert start_record.load_request(tmp_path, "demo") == req
    assert list(start_record.starts_dir(tmp_path).glob("*.json")) == [
        start_record.record_path(tmp_path, "demo")
    ]
    assert (
        start_record.resolve_cause(tmp_path, "demo", "start att-live", session_id="sess-1")
        == "schedule demo:1"
    )
    assert (
        start_record.resolve_cause(tmp_path, "demo", "start other", session_id="sess-1")
        == "start other"
    )
    assert (
        start_record.resolve_cause(tmp_path, "demo", "start att-live", session_id="other")
        == "start att-live"
    )
    assert (
        start_record.resolve_cause(tmp_path, "demo", "attach abc", session_id="sess-1")
        == "attach abc"
    )
    assert (
        start_record.resolve_cause(tmp_path, "demo", None, session_id="sess-1") == "schedule demo:1"
    )

    start_record.save(
        tmp_path,
        _record(state="failed", attempt_id="att-fail", reason="crashed", cause="schedule demo:2"),
    )
    assert (
        start_record.resolve_cause(tmp_path, "demo", "start att-fail", failed=True)
        == "schedule demo:2"
    )
    assert start_record.resolve_cause(tmp_path, "demo", "start other", failed=True) == "start other"

    start_record.remove_request(tmp_path, "demo")
    assert start_record.load_request(tmp_path, "demo") is None

    other = tmp_path / "other"
    other.mkdir()
    start_record.requests_dir(tmp_path).rmdir()
    start_record.requests_dir(tmp_path).symlink_to(other, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        start_record.load_request(tmp_path, "demo")
    with pytest.raises(ValueError, match="symlink"):
        start_record.save_request(tmp_path, req)
