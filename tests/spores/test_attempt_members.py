import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from slimemold.runtime import launch_records
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation, LaunchKey
from slimemold.runtime.self_exit import Process
from slimemold.spores import attempt_members, attempt_start
from slimemold.spores.attempt_members import StartedMember, pin_launch, recover_launch
from slimemold.spores.dispatch import NAME, Request, begin_attempt, record_request

STAMP = 1_800_000_000
REQUEST = Request("widgets", "title", "widgets-lead", "routine", "Fix the title.")
CODEX = ("fixture", "codex", "1234abcd")
PI = ("fixture", "pi", "a" * 32)


@dataclass
class Fixture:
    directory: Path
    attempt: str
    table: dict[int, Process] = field(default_factory=dict)

    def launch(
        self, key: LaunchKey, role: Kind, pid: int, nonce: str | None = None
    ) -> tuple[StartedMember, Path]:
        now = datetime.fromtimestamp(STAMP, UTC)
        self.table[pid] = Process(1, now, "host")
        child = pid
        generation = Generation(pid, STAMP)
        if role != Kind.PI:
            child = pid + 1
            self.table[child] = Process(pid, now, "harness")
        seen = StartedMember(generation, Generation(child, STAMP) if role != Kind.PI else None)
        launch = launch_records.Launch(key[0], key[2], self.directory / "launches")
        record = launch_records.Member(role, nonce or f"{pid:032x}", pid, child)
        launch_records.started(launch, record, self.table)
        return seen, launch.file(record)

    def pair(self) -> dict[Kind, StartedMember]:
        return {
            Kind.CODEX_SERVER: self.launch(CODEX, Kind.CODEX_SERVER, 10)[0],
            Kind.CODEX_TERMINAL: self.launch(CODEX, Kind.CODEX_TERMINAL, 20)[0],
        }


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fixture:
    receipt = record_request(tmp_path, REQUEST)
    result = Fixture(tmp_path, begin_attempt(tmp_path, receipt).id)
    monkeypatch.setattr(attempt_members, "processes", lambda: result.table)
    return result


def test_codex_pin_survives_exit_and_concurrent_retries(fixture: Fixture) -> None:
    f = fixture
    started = f.pair()
    assert recover_launch(f.directory, f.attempt) is None
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: pin_launch(f.directory, f.attempt, CODEX, started), range(8))
        )
    (pinned,) = set(results)
    assert pinned.key == CODEX
    assert {tuple(row) for row in pinned.processes} == {
        (Kind.CODEX_SERVER, "owner", f"{10:032x}", 10, STAMP),
        (Kind.CODEX_SERVER, "child", f"{10:032x}", 11, STAMP),
        (Kind.CODEX_TERMINAL, "owner", f"{20:032x}", 20, STAMP),
        (Kind.CODEX_TERMINAL, "child", f"{20:032x}", 21, STAMP),
    }
    f.table.clear()
    (f.directory / "launches").rename(f.directory / "retired")
    assert recover_launch(f.directory, f.attempt) == pinned


def test_pi_pin_is_one_process_and_refuses_a_competing_attempt(fixture: Fixture) -> None:
    f = fixture
    pi, _ = f.launch(PI, Kind.PI, 30)
    pinned = pin_launch(f.directory, f.attempt, PI, {Kind.PI: pi})
    assert pinned.processes == ((Kind.PI, "owner", f"{30:032x}", 30, STAMP),)
    receipt = record_request(f.directory, replace(REQUEST, task="other"))
    other = begin_attempt(f.directory, receipt).id
    with pytest.raises(sqlite3.IntegrityError):
        pin_launch(f.directory, other, PI, {Kind.PI: pi})
    other_key = ("other", "pi", "b" * 32)
    other_pi, _ = f.launch(other_key, Kind.PI, 30)
    with pytest.raises(sqlite3.IntegrityError):
        pin_launch(f.directory, other, other_key, {Kind.PI: other_pi})
    assert recover_launch(f.directory, other) is None
    assert recover_launch(f.directory, f.attempt) == pinned


def test_reused_pid_and_reparented_child_are_refused(fixture: Fixture) -> None:
    f = fixture
    started = f.pair()
    wrong = StartedMember(Generation(10, STAMP - 1), Generation(11, STAMP))
    with pytest.raises(ValueError, match="started by the launcher"):
        pin_launch(f.directory, f.attempt, CODEX, {**started, Kind.CODEX_SERVER: wrong})
    original = f.table[11]
    f.table[11] = replace(original, parent=20)
    with pytest.raises(ValueError, match="different parent"):
        pin_launch(f.directory, f.attempt, CODEX, started)
    f.table[11] = replace(original, start=datetime.fromtimestamp(STAMP + 1, UTC))
    with pytest.raises(ValueError, match="no longer live"):
        pin_launch(f.directory, f.attempt, CODEX, started)
    assert recover_launch(f.directory, f.attempt) is None


def test_a_partial_or_duplicate_pair_cannot_replace_the_original(fixture: Fixture) -> None:
    f = fixture
    server, _ = f.launch(CODEX, Kind.CODEX_SERVER, 10)
    terminal, path = f.launch(CODEX, Kind.CODEX_TERMINAL, 20)
    started = {Kind.CODEX_SERVER: server, Kind.CODEX_TERMINAL: terminal}
    original = pin_launch(f.directory, f.attempt, CODEX, started)
    with pytest.raises(ValueError, match="incomplete launcher observation"):
        pin_launch(f.directory, f.attempt, CODEX, {Kind.CODEX_SERVER: server})
    path.unlink()
    with pytest.raises(ValueError, match="incomplete or duplicate"):
        pin_launch(f.directory, f.attempt, CODEX, started)
    f.launch(CODEX, Kind.CODEX_TERMINAL, 20, "d" * 32)
    with pytest.raises(ValueError, match="already owns different"):
        pin_launch(f.directory, f.attempt, CODEX, started)
    f.launch(CODEX, Kind.CODEX_TERMINAL, 22)
    with pytest.raises(ValueError, match="incomplete or duplicate"):
        pin_launch(f.directory, f.attempt, CODEX, started)
    assert recover_launch(f.directory, f.attempt) == original


def test_member_changed_during_observation(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    pi, path = f.launch(PI, Kind.PI, 30)

    def replace_record() -> dict[int, Process]:
        replacement = path.with_suffix(".tmp")
        replacement.write_bytes(path.read_bytes())
        replacement.chmod(0o600)
        os.replace(replacement, path)
        return f.table

    monkeypatch.setattr(attempt_members, "processes", replace_record)
    with pytest.raises(ValueError, match="changed during observation"):
        pin_launch(f.directory, f.attempt, PI, {Kind.PI: pi})
    assert recover_launch(f.directory, f.attempt) is None


def test_partial_stored_identity_cannot_be_repaired_by_retry(fixture: Fixture) -> None:
    f = fixture
    started = f.pair()
    pin_launch(f.directory, f.attempt, CODEX, started)
    with closing(sqlite3.connect(f.directory / NAME)) as db, db:
        db.execute("DELETE FROM attempt_processes WHERE pid=21")
    with pytest.raises(ValueError, match="incomplete"):
        recover_launch(f.directory, f.attempt)
    with pytest.raises(ValueError, match="incomplete"):
        pin_launch(f.directory, f.attempt, CODEX, started)


def test_unknown_attempt_is_refused_before_observing_a_launch(fixture: Fixture) -> None:
    with pytest.raises(ValueError, match="unknown dispatch attempt"):
        pin_launch(fixture.directory, "a" * 32, PI, {})
    with pytest.raises(ValueError, match="unknown dispatch attempt"):
        recover_launch(fixture.directory, "a" * 32)


@pytest.mark.parametrize("damage", ["DROP TABLE attempt_processes", "DELETE FROM attempt_launches"])
def test_damaged_storage_cannot_be_reinitialized(fixture: Fixture, damage: str) -> None:
    f = fixture
    started = f.pair()
    pin_launch(f.directory, f.attempt, CODEX, started)
    with closing(sqlite3.connect(f.directory / NAME)) as db, db:
        db.execute(damage)
    with pytest.raises(ValueError):
        recover_launch(f.directory, f.attempt)
    with pytest.raises(ValueError):
        pin_launch(f.directory, f.attempt, CODEX, started)


def test_same_nonce_on_two_roles_is_ambiguous(fixture: Fixture) -> None:
    f = fixture
    server, _ = f.launch(CODEX, Kind.CODEX_SERVER, 10, "a" * 32)
    terminal, _ = f.launch(CODEX, Kind.CODEX_TERMINAL, 20, "a" * 32)
    with pytest.raises(ValueError, match="inconsistent launch member nonces"):
        pin_launch(
            f.directory,
            f.attempt,
            CODEX,
            {Kind.CODEX_SERVER: server, Kind.CODEX_TERMINAL: terminal},
        )
    assert recover_launch(f.directory, f.attempt) is None


def test_ended_record_cannot_be_pinned_even_while_process_exists(fixture: Fixture) -> None:
    f = fixture
    pi, _ = f.launch(PI, Kind.PI, 30)
    launch = launch_records.Launch(PI[0], PI[2], f.directory / "launches")
    launch_records.ended(launch, launch_records.Member(Kind.PI, f"{30:032x}", 30, 30), STAMP + 1)
    with pytest.raises(ValueError, match="differs from"):
        pin_launch(f.directory, f.attempt, PI, {Kind.PI: pi})
    assert recover_launch(f.directory, f.attempt) is None


def test_claude_pin_requires_its_requested_native_session(fixture: Fixture) -> None:
    f = fixture
    key = ("worker", "claude", "a" * 32)
    seen, path = f.launch(key, Kind.CLAUDE, 10)
    record = launch_records.read_member(path)
    record["session_id"] = "00000000-0000-0000-0000-000000000000"
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="different native session"):
        pin_launch(f.directory, f.attempt, key, {Kind.CLAUDE: seen})
    assert recover_launch(f.directory, f.attempt) is None


def test_reconcile_selects_the_requested_claude_session_under_the_start_root(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = fixture
    f.table[1] = Process(0, datetime.fromtimestamp(STAMP, UTC), "root")
    expected = ("worker", "claude", "a" * 32)
    neighbor = ("worker", "claude", "b" * 32)
    for key, pid, session in ((expected, 10, str(UUID(f.attempt))), (neighbor, 20, str(uuid4()))):
        _, path = f.launch(key, Kind.CLAUDE, pid)
        record = launch_records.read_member(path)
        record["session_id"] = session
        path.write_text(json.dumps(record))
    monkeypatch.setattr(attempt_start, "processes", lambda: f.table)
    launch = attempt_start.reconcile(
        f.directory, f.attempt, "worker", "claude", {Kind.CLAUDE: Generation(1, STAMP)}
    )
    assert launch is not None and launch.key == expected
    assert {pin.pid for pin in launch.processes} == {10, 11}
