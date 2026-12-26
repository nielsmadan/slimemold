import errno
import json
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Never
from uuid import uuid4

import pytest

from fixtures.origin_seed import witness_for
from slimemold.config import service_policy
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import Engine
from slimemold.runtime.leftover_sessions import Generation
from slimemold.spores import attempt_origin, attempt_start
from slimemold.spores.attempt_drop import record_drop
from slimemold.spores.attempt_members import LAUNCHES, PROCESSES, recover_launch
from slimemold.spores.attempt_readiness import (
    Readiness,
    answer_startup,
    check_readiness,
    load_exchange,
    saved_exchange,
)
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.attempt_start import (
    FleetLauncher,
    ObserveOrigin,
    StartResult,
    advance_startup,
    recorded_start,
    start_for_readiness,
)
from slimemold.spores.dispatch import (
    Request,
    begin_attempt,
    record_request,
    table_exists,
    transaction,
)
from slimemold.spores.origin_terminal import TerminalWitness

REQUEST = Request("sample", "origin", "lead", "candidate", "Sample startup instructions.")


@dataclass(frozen=True)
class AttemptFixture:
    cwd: Path
    state: Path
    receipt: str
    attempt: str
    deadline: int
    launcher: FleetLauncher

    @property
    def record(self) -> Path:
        return self.state / "attempt-origins" / f"{self.attempt}.json"

    def start(
        self, observer: ObserveOrigin, prepare: Callable[[], object] = lambda: None
    ) -> StartResult:
        def source(_request: Request, _attempt: str) -> FleetLauncher:
            prepare()
            return replace(
                self.launcher, observe_origin=observer, origin_app_home=self.cwd / "antigravity"
            )

        return start_for_readiness(self.state, self.receipt, source, deadline=self.deadline)

    def retry(self) -> StartResult:
        return start_for_readiness(
            self.state, self.receipt, refuse_observation, deadline=self.deadline
        )

    def witness(self, process: Generation) -> TerminalWitness:
        return witness_for(self.state, self.attempt, process)


def refuse_observation(*_args: object) -> Never:
    pytest.fail("unexpected second observation")


@pytest.fixture
def attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AttemptFixture:
    cwd = tmp_path.resolve()
    state = cwd / "slimemold/clock"
    receipt = record_request(state, REQUEST)
    aid = begin_attempt(state, receipt).id
    role = cwd / f"spore-{aid}.md"
    role.write_text("Fixture role")
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "test"),
    )
    launcher = FleetLauncher(
        {"candidate": Engine("antigravity", "fixture", "medium")}, role, cwd, refuse_observation
    )
    return AttemptFixture(cwd, state, receipt, aid, int(time.time()) + 60, launcher)


def publish(path: Path, document: dict[str, object]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as temp:
        json.dump(document, temp)
        temp.flush()
        os.link(temp.name, path)


def original(f: AttemptFixture, process: Generation) -> dict[str, object]:
    return {
        "schema_version": 1,
        "attempt_id": f.attempt,
        "handle": f.launcher.role.stem,
        "harness": "antigravity",
        "launch_id": f.attempt,
        "process": asdict(process),
        "native_session_id": str(uuid4()),
    }


@pytest.mark.parametrize(
    "conflict",
    ["attempt_id", "launch_id", "handle", "harness", "pid", "started_at", "schema_version"],
)
def test_conflicting_record(attempt: AttemptFixture, conflict: str) -> None:
    f = attempt
    process = Generation(42, 100)
    assert f.start(lambda *_: f.witness(process)).origin == attempt_origin.OriginProgress(
        "waiting", "waiting for original-session file", process
    )
    record = original(f, process)
    if conflict in ("pid", "started_at"):
        record["process"] = {**asdict(process), conflict: 123}
    else:
        record[conflict] = True if conflict == "schema_version" else "unexpected"
    publish(f.record, record)
    assert f.retry().origin == attempt_origin.OriginProgress(
        "failed", "refused invalid or conflicting original-session record", process
    )


@pytest.mark.parametrize("observed", [True, False])
def test_deadline_and_lost_witness(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch, observed: bool
) -> None:
    f = attempt
    process = Generation(42, 100)
    pending = f.start(lambda *_: f.witness(process) if observed else None)
    expected = process if observed else None
    if not observed:
        publish(f.record, original(f, process))
        assert f.retry() == pending
    monkeypatch.setattr(attempt_origin, "time", SimpleNamespace(time=lambda: f.deadline))
    failed = replace(f, deadline=f.deadline + 60).retry()
    assert failed.origin == attempt_origin.OriginProgress(
        "failed", "no verified original native session by deadline", expected
    )
    if observed:
        publish(f.record, original(f, process))
    monkeypatch.setattr(attempt_origin, "time", SimpleNamespace(time=lambda: f.deadline - 1))
    assert f.retry() == failed


def test_committed_origin_is_historical(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = attempt
    process = Generation(42, 100)
    first = original(f, process)

    def publish_before_pin(*_args: object) -> TerminalWitness:
        publish(f.record, first)
        return f.witness(process)

    bound = f.start(publish_before_pin)
    assert bound.origin is not None and bound.origin.native_session_id == first["native_session_id"]
    f.record.unlink()
    publish(f.record, original(f, process))
    monkeypatch.setattr(attempt_origin, "time", SimpleNamespace(time=lambda: f.deadline + 60))
    assert f.retry() == bound
    historic = begin_attempt(f.state, record_request(f.state, replace(REQUEST, task="historic"))).id
    with transaction(f.state, initialize=False) as db:
        assert recorded_start(db, historic) is None
        db.execute("INSERT INTO attempt_starts VALUES (?,?,?,?)", (historic, "old", "pi", historic))
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
    snapshot = read_snapshot(f.state)
    assert snapshot is not None
    assert {row["attempt"]: row["start_marked"] for row in snapshot["attempts"]} == {
        f.attempt: False,
        historic: True,
    }


@pytest.mark.parametrize("kind", ["symlink", "mode", "fifo"])
def test_unsafe_publication(attempt: AttemptFixture, kind: str) -> None:
    f = attempt
    process = Generation(42, 100)
    f.start(lambda *_: f.witness(process))
    match kind:
        case "symlink":
            target = f.record.with_suffix(".target")
            publish(target, original(f, process))
            f.record.symlink_to(target)
        case "mode":
            publish(f.record, original(f, process))
            f.record.chmod(0o644)
        case "fifo":
            os.mkfifo(f.record, 0o600)
    assert f.retry().origin == attempt_origin.OriginProgress(
        "failed", "refused invalid or conflicting original-session record", process
    )


def test_origin_that_expires_during_preparation(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = attempt

    def expire() -> None:
        for module in (attempt_start, attempt_origin):
            monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: f.deadline))

    result = f.start(refuse_observation, expire)
    assert result.origin == attempt_origin.OriginProgress(
        "failed",
        "no verified original native session by deadline",
        None,
    )
    assert f.retry() == result
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert (
            db.execute("SELECT name FROM sqlite_schema WHERE name='attempt_readiness'").fetchall()
            == []
        )


def test_unsafe_directory_is_refused_before_launch(attempt: AttemptFixture) -> None:
    f = attempt
    f.record.parent.mkdir()
    f.record.parent.chmod(0o750)
    with pytest.raises(ValueError, match="original-session directory is not private"):
        f.start(refuse_observation)
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert attempt_origin.stored(db, f.attempt) is None


@pytest.mark.parametrize("kind", ["duplicate", "oversize", "noncanonical"])
def test_malformed_record(attempt: AttemptFixture, kind: str) -> None:
    f = attempt
    process = Generation(42, 100)
    f.start(lambda *_: f.witness(process))
    record = original(f, process)
    text = json.dumps(record)
    match kind:
        case "duplicate":
            text = '{"schema_version":1,' + text[1:]
        case "oversize":
            text += " " * 4097
        case "noncanonical":
            text = json.dumps({**record, "native_session_id": uuid4().hex})
    replace_file(f.record, text)
    assert f.retry().origin == attempt_origin.OriginProgress(
        "failed",
        "refused invalid or conflicting original-session record",
        process,
    )


def require_unreserved(f: AttemptFixture) -> None:
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert attempt_origin.stored(db, f.attempt) is None


def test_first_native_observation_survives_conflict(attempt: AttemptFixture) -> None:
    f = attempt
    process = Generation(42, 100)
    f.start(lambda *_: f.witness(process))
    with pytest.raises(ValueError, match="original native process already recorded"):
        attempt_origin.remember(f.state, f.attempt, f.witness(Generation(43, 101)))
    record = original(f, process)
    publish(f.record, record)
    assert f.retry().origin == attempt_origin.OriginProgress(
        "bound",
        "original native session recorded",
        process,
        str(record["native_session_id"]),
    )


def test_incomplete_terminal_write_does_not_save_a_native_observation(
    attempt: AttemptFixture,
) -> None:
    f = attempt
    terminal = f.witness(Generation(42, 100))
    with transaction(f.state, initialize=False) as db:
        db.execute(attempt_origin.SCHEMA)
        db.execute(attempt_origin.TERMINAL_SCHEMA)
        db.execute(
            "CREATE TRIGGER reject_terminal BEFORE INSERT ON attempt_origin_terminals "
            "BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="fixture write failure"):
        f.start(lambda *_: terminal)
    publish(f.record, original(f, terminal.native.generation()))
    assert f.retry().origin == attempt_origin.OriginProgress(
        "waiting", "no observed native generation", None
    )


def test_existing_receipt_prevents_origin_reservation(attempt: AttemptFixture) -> None:
    f = attempt
    f.record.parent.mkdir(mode=0o700)
    record = original(f, Generation(42, 100))
    publish(f.record, record)
    with pytest.raises(ValueError, match="original-session file already exists before launch"):
        f.start(refuse_observation)
    assert json.loads(f.record.read_text()) == record
    require_unreserved(f)


def pin_legacy(db: sqlite3.Connection, attempt: str) -> None:
    db.execute(LAUNCHES)
    db.execute(PROCESSES)
    db.execute("INSERT INTO attempt_launches VALUES (?,?,?,?)", (attempt, "old", "pi", attempt))
    db.execute(
        "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
        (attempt, "pi", "owner", uuid4().hex, 42, 100),
    )


@pytest.mark.parametrize("legacy", ["start", "pin"])
def test_legacy_evidence_during_preparation_prevents_origin_start(
    attempt: AttemptFixture, legacy: str
) -> None:
    f = attempt

    def record_legacy() -> None:
        with transaction(f.state, initialize=False) as db:
            if legacy == "start":
                recorded_start(db, f.attempt)
                db.execute(
                    "INSERT INTO attempt_starts VALUES (?,?,?,?)",
                    (f.attempt, "old", "pi", f.attempt),
                )
            else:
                pin_legacy(db, f.attempt)

    with pytest.raises(ValueError, match="attempt already has a legacy startup reservation"):
        f.start(refuse_observation, record_legacy)
    require_unreserved(f)
    if legacy == "pin":
        key = recover_launch(f.state, f.attempt)
        assert key is not None and key.key == ("old", "pi", f.attempt)
    else:
        with transaction(f.state, initialize=False) as db:
            assert recorded_start(db, f.attempt) == ("old", "pi")


def test_origin_start_respects_a_pause_during_preparation(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = attempt
    decision = service_policy.StartDecision("paused", "synthetic pause")

    def pause() -> None:
        monkeypatch.setattr(service_policy, "installed_start_decision", lambda: decision)

    assert f.start(refuse_observation, pause) == StartResult(f.attempt, None, decision)
    require_unreserved(f)


def test_drop_during_preparation_prevents_origin_start(attempt: AttemptFixture) -> None:
    f = attempt

    def drop() -> None:
        record_drop(f.state, f.attempt, "fixture dropped", lambda: REQUEST.lead)

    with pytest.raises(ValueError, match="the lead dropped this attempt before startup"):
        f.start(refuse_observation, drop)
    require_unreserved(f)


def test_origin_start_refuses_wrong_harness(attempt: AttemptFixture) -> None:
    f = attempt
    other = replace(
        f.launcher, profiles={REQUEST.profile: Engine("pi", "provider/model", "medium")}
    )
    with pytest.raises(ValueError, match="invalid managed original-session launcher"):
        replace(f, launcher=other).start(refuse_observation)
    require_unreserved(f)


def test_origin_start_requires_the_assigned_role_stem(attempt: AttemptFixture) -> None:
    f = attempt
    role = f.cwd / "other-worker.md"
    role.write_text("Synthetic role for another worker")
    with pytest.raises(ValueError, match="invalid managed original-session launcher"):
        replace(f, launcher=replace(f.launcher, role=role)).start(refuse_observation)
    require_unreserved(f)


def test_observation_arriving_at_deadline_is_not_recorded(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = attempt
    process = Generation(42, 100)

    def observe_late(*_args: object) -> TerminalWitness:
        publish(f.record, original(f, process))
        monkeypatch.setattr(attempt_origin, "time", SimpleNamespace(time=lambda: f.deadline))
        return f.witness(process)

    assert f.start(observe_late).origin == attempt_origin.OriginProgress(
        "failed",
        "no verified original native session by deadline",
        None,
    )
    with transaction(f.state, initialize=False, read_only=True) as db:
        start = attempt_origin.stored(db, f.attempt)
        assert start is not None and start.process is None


def test_directory_privacy_rechecked_on_read(attempt: AttemptFixture) -> None:
    f = attempt
    process = Generation(42, 100)
    f.start(lambda *_: f.witness(process))
    record = original(f, process)
    publish(f.record, record)
    f.record.parent.chmod(0o750)
    assert f.retry().origin == attempt_origin.OriginProgress(
        "failed",
        "refused invalid or conflicting original-session record",
        process,
    )
    assert json.loads(f.record.read_text()) == record


@pytest.mark.parametrize("terminal", [False, True])
def test_ordinary_exchange_prevents_origin_start(attempt: AttemptFixture, terminal: bool) -> None:
    f = attempt
    if terminal:
        result = advance_startup(
            f.state,
            f.receipt,
            refuse_observation,
            refuse_observation,
            deadline=int(time.time()) - 1,
            origin_call=refuse_observation,
        )
        assert result.status == Readiness("failed", "no verified join by deadline", None)
    else:
        assert check_readiness(f.state, f.attempt, f.deadline, refuse_observation) == Readiness(
            "waiting", "waiting for joined session", None
        )
    with transaction(f.state, initialize=False, read_only=True) as db:
        exchange = saved_exchange(db, f.attempt)
        assert exchange is not None
        assert recorded_start(db, f.attempt, initialize=False) is None
    assert recover_launch(f.state, f.attempt) is None
    if terminal:
        assert f.start(refuse_observation) == StartResult(f.attempt, None)
    else:
        with pytest.raises(ValueError, match="attempt already has a legacy startup reservation"):
            f.start(refuse_observation)
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert saved_exchange(db, f.attempt) == exchange
        assert attempt_origin.stored(db, f.attempt) is None


def test_pinned_legacy_attempt_recovers_without_an_origin(attempt: AttemptFixture) -> None:
    f = attempt
    with transaction(f.state, initialize=False) as db:
        pin_legacy(db, f.attempt)
        exchange = load_exchange(db, f.attempt, f.deadline)
    launch = recover_launch(f.state, f.attempt)
    assert launch is not None
    assert start_for_readiness(
        f.state, f.receipt, refuse_observation, deadline=f.deadline + 60
    ) == StartResult(f.attempt, launch)
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert saved_exchange(db, f.attempt) == exchange
        assert attempt_origin.stored(db, f.attempt) is None


def test_direct_readiness_refuses_a_bound_origin(attempt: AttemptFixture) -> None:
    f = attempt
    process = Generation(42, 100)
    f.start(lambda *_: f.witness(process))
    publish(f.record, original(f, process))
    bound = f.retry()
    assert bound.origin is not None and bound.origin.state == "bound"
    with pytest.raises(ValueError, match="does not support readiness"):
        check_readiness(f.state, f.attempt, f.deadline, refuse_observation)
    with pytest.raises(ValueError, match="does not support readiness"):
        answer_startup(f.state, f.attempt, uuid4().hex, refuse_observation)
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert not table_exists(db, "attempt_readiness")
        assert not table_exists(db, "attempt_starts")
        assert not table_exists(db, "attempt_roots")
    assert f.retry() == bound


@pytest.mark.parametrize("error", [errno.EINTR, errno.EMFILE, errno.ENFILE])
def test_transient_receipt_fault_can_recover(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    f = attempt
    process = Generation(42, 100)
    pending = f.start(lambda *_: f.witness(process))
    record = original(f, process)
    publish(f.record, record)
    read = attempt_origin.read_record
    calls = []

    def read_once_faulty(path: Path) -> object:
        calls.append(path)
        if len(calls) == 1:
            raise OSError(error, "synthetic transient read fault", path)
        return read(path)

    monkeypatch.setattr(attempt_origin, "read_record", read_once_faulty)
    assert f.retry() == pending
    assert calls == [f.record]
    assert f.retry().origin == attempt_origin.OriginProgress(
        "bound", "original native session recorded", process, str(record["native_session_id"])
    )
    assert calls == [f.record, f.record]


def test_transient_receipt_fault_does_not_extend_deadline(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = attempt
    process = Generation(42, 100)
    pending = f.start(lambda *_: f.witness(process))
    publish(f.record, original(f, process))
    calls = []

    def unreadable(path: Path) -> Never:
        calls.append(path)
        raise OSError(errno.ENFILE, "synthetic transient read fault", path)

    monkeypatch.setattr(attempt_origin, "read_record", unreadable)
    monkeypatch.setattr(attempt_origin, "time", SimpleNamespace(time=lambda: f.deadline - 1))
    assert f.retry() == pending
    assert calls == [f.record]
    monkeypatch.setattr(attempt_origin, "time", SimpleNamespace(time=lambda: f.deadline))
    assert replace(f, deadline=f.deadline + 60).retry().origin == attempt_origin.OriginProgress(
        "failed", "no verified original native session by deadline", process
    )
    assert calls == [f.record]


def test_terminal_io_fault_is_not_invalid_content(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = attempt
    process = Generation(42, 100)
    f.start(lambda *_: f.witness(process))
    publish(f.record, original(f, process))

    def unreadable(path: Path) -> Never:
        raise OSError(errno.EIO, "synthetic terminal read fault", path)

    with monkeypatch.context() as patch:
        patch.setattr(attempt_origin, "read_record", unreadable)
        refused = f.retry()
    assert refused.origin == attempt_origin.OriginProgress(
        "failed", "original-session record could not be read", process
    )
    assert f.retry() == refused
