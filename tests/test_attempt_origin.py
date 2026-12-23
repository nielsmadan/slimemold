import errno
import json
import os
import select
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Never
from uuid import uuid4

import pytest

from slimemold import attempt_origin, service_policy
from slimemold.attempt_drop import record_drop
from slimemold.attempt_members import LAUNCHES, PROCESSES, recover_launch
from slimemold.attempt_readiness import Readiness, check_readiness, load_exchange, saved_exchange
from slimemold.attempt_snapshot import read_snapshot
from slimemold.attempt_start import (
    FleetLauncher,
    ObserveOrigin,
    Profile,
    StartResult,
    advance_startup,
    recorded_start,
    start_for_readiness,
)
from slimemold.dispatch import Request, begin_attempt, record_request, table_exists, transaction
from slimemold.leftover_sessions import Generation
from slimemold.origin_terminal import Identity, Pane, TerminalWitness
from slimemold.private_terminal import PrivateTerminalSpawner, socket_id, stop_bootstrap
from slimemold.self_exit import Process, processes
from slimemold.sync import replace_file

WRAPPER = Path(__file__).with_name("origin_wrapper.py").resolve()
REQUEST = Request("sample", "origin", "lead", "candidate", "Sample startup instructions.")


def until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not check():
        if time.monotonic() >= deadline:
            pytest.fail("disposable launch did not reach its expected stage")
        time.sleep(0.02)


def executable(pid: int, row: Process, path: Path) -> bool:
    try:
        observed = (
            Path(os.readlink(f"/proc/{pid}/exe"))
            if sys.platform == "linux"
            else Path(row.executable)
        )
        return observed.is_absolute() and observed.resolve() == path.resolve()
    except FileNotFoundError:
        return False


@contextmanager
def watch_exec(pid: int) -> Iterator[Callable[[], bool]]:
    if sys.platform == "darwin":
        with closing(select.kqueue()) as queue:
            event = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD,
                fflags=select.KQ_NOTE_EXEC | select.KQ_NOTE_EXIT,
            )
            queue.control([event], 0)

            def execed() -> bool:
                observed = queue.control(None, 1, 0)
                return any(
                    item.fflags & select.KQ_NOTE_EXEC and not item.fflags & select.KQ_NOTE_EXIT
                    for item in observed
                )

            yield execed
    elif sys.platform == "linux":
        fd = os.pidfd_open(pid)
        try:
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            yield lambda: not poll.poll(0)
        finally:
            os.close(fd)
    else:
        pytest.skip("fixture requires a process lifetime witness")


def refuse_spawn(*_args: object) -> subprocess.Popen[bytes]:
    pytest.fail("unexpected launch or relaunch")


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

    def start(self, observer: ObserveOrigin) -> StartResult:
        return start_for_readiness(
            self.state,
            self.receipt,
            replace(self.launcher, observe_origin=observer),
            deadline=self.deadline,
            origin_only=True,
        )

    def retry(self) -> StartResult:
        return self.start(refuse_observation)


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
        {"candidate": Profile("antigravity", "fixture", "medium")}, role, cwd, refuse_spawn
    )
    return AttemptFixture(cwd, state, receipt, aid, int(time.time()) + 60, launcher)


def pre_exec_candidate(
    table: Mapping[int, Process], pane: int, owner: int, *, supervised: bool
) -> tuple[int, Process] | None:
    process = table.get(pane)
    python = Path(sys.executable)
    if process is None or process.parent != owner or not executable(pane, process, python):
        return None
    candidates = [pid for pid, row in table.items() if row.parent == pane] if supervised else [pane]
    if len(candidates) != 1:
        return None
    (pid,) = candidates
    row = table[pid]
    return (pid, row) if executable(pid, row, python) else None


@dataclass
class Terminal:
    runtime: Path
    fixture: AttemptFixture
    supervised: bool
    tmux: str
    root: subprocess.Popen[bytes] | None = None
    abort_before_exec: bool = False
    timing: str = "paused"

    def observe(
        self, argv: tuple[str, ...], environment: Mapping[str, str], deadline: int
    ) -> Generation | None:
        f = self.fixture
        assert argv == (
            "fleet-antigravity",
            "fixture",
            "medium",
            str(f.launcher.role),
            "--",
            (
                f"Your assigned Callboard handle is {f.launcher.role.stem}.\n"
                "Task sample/origin from lead:\nSample startup instructions."
            ),
        )
        assert environment == {
            "SLIMEMOLD_ATTEMPT_ID": f.attempt,
            "SLIMEMOLD_LAUNCH_ID": f.attempt,
            "SLIMEMOLD_LAUNCH_AGENT": f.launcher.role.stem,
            "SLIMEMOLD_ORIGIN_FILE": str(f.record),
        }
        assert deadline == f.deadline
        assert not f.record.exists()
        (f.cwd / "fleet-pi").symlink_to(sys.executable)
        (f.cwd / "native.sh").write_text(
            "touch native-ready\n"
            "while [ ! -f event.json ] && [ ! -f stop ]; do sleep 0.02; done\n"
            f"[ -f event.json ] && {shlex.join((sys.executable, str(WRAPPER), 'event'))}\n"
            "while [ ! -f second-event ] && [ ! -f stop ]; do sleep 0.02; done\n"
            f"[ -f second-event ] && {shlex.join((sys.executable, str(WRAPPER), 'event'))}\n"
            "while [ ! -f stop ]; do sleep 0.02; done\n"
        )
        env = {
            "HOME": str(f.cwd),
            "XDG_STATE_HOME": str(f.cwd),
            "PATH": os.pathsep.join((str(f.cwd), str(Path(self.tmux).parent), os.defpath)),
        }
        term = PrivateTerminalSpawner(f.state, f.cwd, env, "pi")
        socket = self.runtime / "origin.sock"
        name = f.launcher.role.stem
        args = tuple(f"{key}={value}" for key, value in environment.items())
        fast = ("FIXTURE_UNPAUSED=1",) if self.timing != "paused" else ()
        root = term._terminal(
            (
                "/usr/bin/env",
                *args,
                *fast,
                sys.executable,
                str(WRAPPER),
                "supervisor" if self.supervised else "inner",
            ),
            socket,
            name,
        )
        self.root = root
        source = socket_id(socket)
        assert source is not None

        def pane() -> tuple[str, str, int]:
            assert root.poll() is None and socket_id(socket) == source
            report = subprocess.check_output(
                (
                    self.tmux,
                    "-S",
                    str(socket),
                    "-N",
                    "list-panes",
                    "-t",
                    name,
                    "-F",
                    "#{pid}|#{session_id}|#{pane_id}|#{pane_pid}|#{pane_dead}|#{pane_dead_status}|#{pane_dead_signal}",
                ),
                env=env,
                text=True,
                timeout=3,
            )
            server, session, pane_id, pid, dead, status, signal = report.rstrip("\n").split("|")
            assert (server, dead, status, signal) == (str(root.pid), "0", "", "")
            assert root.poll() is None and socket_id(socket) == source
            return session, pane_id, int(pid)

        return self.native_generation(pane, root.pid)

    def native_generation(
        self, pane: Callable[[], tuple[str, str, int]], server: int
    ) -> Generation | None:
        f = self.fixture
        native_ready = (f.cwd / "native-ready").exists
        if self.timing == "paused":
            until((f.cwd / "inner-ready").exists)
        elif self.timing == "missed":
            until(native_ready)
        anchor = pane()
        pane_pid = anchor[2]
        if self.timing == "missed":
            table = processes()
            (pid,) = [p for p, row in table.items() if row.parent == pane_pid]
            assert table[pane_pid].parent == server and executable(pid, table[pid], Path("/bin/sh"))
        stop_at = time.monotonic() + 2
        candidate = None
        while time.monotonic() < stop_at and not native_ready():
            candidate = pre_exec_candidate(
                processes(), pane_pid, server, supervised=self.supervised
            )
            if candidate is not None:
                break
            time.sleep(0.01)
        if candidate is None:
            return None
        native_pid, initial = candidate
        with watch_exec(native_pid) as observed_exec:
            if (
                pane() != anchor
                or pre_exec_candidate(processes(), pane_pid, server, supervised=self.supervised)
                != candidate
            ):
                return None
            if self.abort_before_exec:
                (f.cwd / "discard-native").touch()
                until(lambda: native_pid not in processes())
                assert not observed_exec()
                return None
            if self.timing == "paused":
                (f.cwd / "exec-native").touch()
            until(native_ready)
            after = processes().get(native_pid)
            if (
                after is None
                or (after.start, after.parent) != (initial.start, initial.parent)
                or not executable(native_pid, after, Path("/bin/sh"))
                or pane() != anchor
                or not observed_exec()
            ):
                return None
        assert not f.record.exists()
        return Generation(native_pid, int(after.start.timestamp()))

    def stop(self) -> None:
        (self.fixture.cwd / "discard-native").touch()
        (self.fixture.cwd / "stop").touch()
        if self.root is not None:
            try:
                self.root.wait(timeout=3)
            except subprocess.TimeoutExpired:
                stop_bootstrap(self.root)


RECOVER = """
import json, sys
from dataclasses import asdict
from pathlib import Path
from slimemold.attempt_start import start_for_readiness

def no_launch(*_):
    raise AssertionError('restart must not prepare a launcher')

result = start_for_readiness(
    Path(sys.argv[1]), sys.argv[2], no_launch, deadline=int(sys.argv[3]), origin_only=True,
)
print(json.dumps(asdict(result)))
"""


def restart(f: AttemptFixture) -> dict[str, object]:
    result = subprocess.check_output(
        (sys.executable, "-I", "-c", RECOVER, str(f.state), f.receipt, str(f.deadline + 60)),
        text=True,
        timeout=5,
    )
    return json.loads(result)  # type: ignore[no-any-return]


def event(f: AttemptFixture, sid: str, marker: str, *, corroborated: bool = True) -> None:
    replace_file(
        f.cwd / "event.json",
        json.dumps(
            {
                "id": sid,
                "root": sid,
                "initial_marker": marker,
                "corroborated": corroborated,
            }
        ),
    )


@pytest.mark.parametrize(
    "mode", ["supervisor", "direct", "uncorroborated", "wrong-marker", "lost-child"]
)
def test_private_terminal_origin(attempt: AttemptFixture, mode: str) -> None:
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("private terminal fixture requires tmux")
    f = attempt
    with tempfile.TemporaryDirectory(prefix="origin-", dir="/tmp") as runtime:
        terminal = Terminal(
            Path(runtime), f, mode != "direct", tmux, abort_before_exec=mode == "lost-child"
        )
        try:
            waiting = f.start(terminal.observe)
            if mode == "lost-child":
                assert waiting.origin == attempt_origin.OriginProgress(
                    "waiting", "no observed native generation", None
                )
                process = Generation(**json.loads((f.cwd / "initial.json").read_text())["process"])
                publish(f.record, original(f, process))
                assert restart(f) == asdict(waiting)
                return
            assert waiting.origin is not None and waiting.origin.process is not None
            assert (
                waiting.origin.state == "waiting"
                and waiting.origin.detail == "waiting for original-session file"
            )
            assert restart(f) == asdict(waiting)
            sid = str(uuid4())
            marker = json.loads((f.cwd / "initial.json").read_text())["initial_marker"]
            refused_root = mode in ("uncorroborated", "wrong-marker")
            event(
                f,
                sid,
                "another marker" if mode == "wrong-marker" else marker,
                corroborated=mode != "uncorroborated",
            )
            if refused_root:
                until((f.cwd / "event-refused").exists)
            else:
                until((f.cwd / "claim-refused").exists)
                assert f.record.is_file()
            replacement = str(uuid4())
            event(f, replacement, marker)
            (f.cwd / "second-event").touch()
            until((f.cwd / "already-consumed").exists)
            if refused_root:
                assert not (f.cwd / "claim-refused").exists()
                assert restart(f) == asdict(waiting)
                return
            first_recovery = restart(f)
            bound = f.retry()
            assert first_recovery == asdict(bound)
            assert bound.origin == attempt_origin.OriginProgress(
                "bound", "original native session recorded", waiting.origin.process, sid
            )
            assert restart(f) == asdict(bound)
            assert recover_launch(f.state, f.attempt) is None
            published = json.loads(f.record.read_text())
            assert published["process"] == asdict(waiting.origin.process)
            with pytest.raises(FileExistsError):
                publish(f.record, {**published, "native_session_id": replacement})
            assert json.loads(f.record.read_text()) == published
            assert f.retry() == bound
        finally:
            terminal.stop()


@pytest.mark.parametrize("timing", ["unpaused", "missed"])
def test_supervisor_without_barrier(
    attempt: AttemptFixture,
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
) -> None:
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("private terminal fixture requires tmux")
    f = attempt
    with tempfile.TemporaryDirectory(prefix="origin-", dir="/tmp") as runtime:
        terminal = Terminal(Path(runtime), f, True, tmux, timing=timing)
        try:
            first = f.start(terminal.observe)
            assert first.origin is not None
            sid = str(uuid4())
            until((f.cwd / "native-ready").exists)
            marker = json.loads((f.cwd / "initial.json").read_text())["initial_marker"]
            event(f, sid, marker)
            until((f.cwd / "claim-refused").exists)
            result = f.retry()
            assert restart(f) == asdict(result)
            assert result.origin is not None
            print(f"supervisor {timing}: {result.origin.state} ({result.origin.detail})")
            if timing == "unpaused" and first.origin.process is not None:
                assert result.origin == attempt_origin.OriginProgress(
                    "bound",
                    "original native session recorded",
                    first.origin.process,
                    sid,
                )
            else:
                assert result.origin == attempt_origin.OriginProgress(
                    "waiting",
                    "no observed native generation",
                    None,
                )
            monkeypatch.setattr(attempt_origin, "time", SimpleNamespace(time=lambda: f.deadline))
            expected = (
                result.origin
                if result.origin.state == "bound"
                else attempt_origin.OriginProgress(
                    "failed",
                    "no verified original native session by deadline",
                    None,
                )
            )
            assert f.retry().origin == expected
        finally:
            terminal.stop()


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
    assert f.start(lambda *_: process).origin == attempt_origin.OriginProgress(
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
    pending = f.start(lambda *_: process if observed else None)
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

    def publish_before_pin(*_args: object) -> Generation:
        publish(f.record, first)
        return process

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
    f.start(lambda *_: process)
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


@pytest.mark.parametrize("reserved", [False, True])
def test_original_is_not_readiness(attempt: AttemptFixture, reserved: bool) -> None:
    f = attempt
    if reserved:
        process = Generation(42, 100)
        f.start(lambda *_: process)
        publish(f.record, original(f, process))
    bad_launcher = (
        f.launcher if reserved else replace(f.launcher, observe_origin=refuse_observation)
    )
    with pytest.raises(ValueError, match="does not support readiness"):
        advance_startup(f.state, f.receipt, bad_launcher, refuse_observation, deadline=f.deadline)
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('attempt_readiness','attempt_launches')"
            ).fetchall()
            == []
        )
        start = attempt_origin.stored(db, f.attempt)
        if reserved:
            assert start is not None and start.session is None
        else:
            assert start is None


@pytest.mark.parametrize("factory", [False, True])
def test_already_expired_origin(attempt: AttemptFixture, factory: bool) -> None:
    f = attempt
    launcher = replace(f.launcher, observe_origin=refuse_observation)
    result = start_for_readiness(
        f.state,
        f.receipt,
        (lambda *_: launcher) if factory else launcher,
        deadline=int(time.time()) - 1,
        origin_only=True,
    )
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


@pytest.mark.parametrize("bad", ["partial", "wrong-attempt", "wrong-path"])
def test_managed_wrapper_refuses_bad_inputs(attempt: AttemptFixture, bad: str) -> None:
    f = attempt
    start = attempt_origin.OriginStart(
        f.attempt, (f.launcher.role.stem, "antigravity", f.attempt), f.deadline
    )
    env = {**start.environment(f.state), "XDG_STATE_HOME": str(f.cwd)}
    if bad == "partial":
        env.pop("SLIMEMOLD_ORIGIN_FILE")
    elif bad == "wrong-attempt":
        env["SLIMEMOLD_ATTEMPT_ID"] = uuid4().hex
    else:
        env["SLIMEMOLD_ORIGIN_FILE"] += ".other"
    result = subprocess.run(
        (sys.executable, "-I", str(WRAPPER), "inner"),
        env=env,
        cwd=f.cwd,
        capture_output=True,
        timeout=3,
        check=False,
    )
    assert (
        result.returncode == 1 and b"missing or inconsistent managed origin inputs" in result.stderr
    )
    assert not (f.cwd / "initial.json").exists()


def test_non_root_event_does_not_consume_initial_input(attempt: AttemptFixture) -> None:
    f = attempt
    initial = f.cwd / "initial.json"
    initial.write_text('{"initial_marker":"example"}')
    replace_file(f.cwd / "event.json", json.dumps({"id": str(uuid4()), "root": str(uuid4())}))
    subprocess.run(
        (sys.executable, "-I", str(WRAPPER), "event"),
        cwd=f.cwd,
        env={},
        timeout=3,
        check=True,
    )
    assert (f.cwd / "non-root-ignored").is_file()
    assert json.loads(initial.read_text()) == {"initial_marker": "example"}


@pytest.mark.parametrize("kind", ["duplicate", "oversize", "noncanonical"])
def test_malformed_record(attempt: AttemptFixture, kind: str) -> None:
    f = attempt
    process = Generation(42, 100)
    f.start(lambda *_: process)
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
    f.start(lambda *_: process)
    with pytest.raises(ValueError, match="original native process already recorded"):
        attempt_origin.remember(f.state, f.attempt, Generation(43, 101))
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
    terminal = TerminalWitness(
        f.cwd / "origin.sock",
        (1, 2),
        100_000_001,
        Pane(b"$1", b"%1", Identity(41, 40, 100_000_002), f"spore-{f.attempt}"),
        Identity(42, 41, 100_000_003),
        "/fixture/native",
    )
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


@pytest.mark.parametrize("legacy", ["start", "pin"])
def test_legacy_evidence_prevents_origin_start(attempt: AttemptFixture, legacy: str) -> None:
    f = attempt
    with transaction(f.state, initialize=False) as db:
        if legacy == "start":
            recorded_start(db, f.attempt)
            db.execute(
                "INSERT INTO attempt_starts VALUES (?,?,?,?)", (f.attempt, "old", "pi", f.attempt)
            )
        else:
            db.execute(LAUNCHES)
            db.execute(PROCESSES)
            db.execute(
                "INSERT INTO attempt_launches VALUES (?,?,?,?)", (f.attempt, "old", "pi", f.attempt)
            )
            db.execute(
                "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
                (f.attempt, "pi", "owner", uuid4().hex, 42, 100),
            )
    with pytest.raises(ValueError, match="attempt already has a legacy startup reservation"):
        f.start(refuse_observation)
    require_unreserved(f)
    if legacy == "pin":
        key = recover_launch(f.state, f.attempt)
        assert key is not None and key.key == ("old", "pi", f.attempt)
    else:
        with transaction(f.state, initialize=False) as db:
            assert recorded_start(db, f.attempt) == ("old", "pi")


def test_origin_start_respects_pause(
    attempt: AttemptFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = attempt
    decision = service_policy.StartDecision("paused", "synthetic pause")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: decision)
    assert f.start(refuse_observation) == StartResult(f.attempt, None, decision)
    require_unreserved(f)


def test_drop_prevents_origin_start(attempt: AttemptFixture) -> None:
    f = attempt
    record_drop(f.state, f.attempt, "fixture dropped", lambda: REQUEST.lead)
    with pytest.raises(ValueError, match="the lead dropped this attempt before startup"):
        f.start(refuse_observation)
    require_unreserved(f)


def test_origin_start_refuses_wrong_harness(attempt: AttemptFixture) -> None:
    f = attempt
    other = replace(
        f.launcher, profiles={REQUEST.profile: Profile("pi", "provider/model", "medium")}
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

    def observe_late(*_args: object) -> Generation:
        publish(f.record, original(f, process))
        monkeypatch.setattr(attempt_origin, "time", SimpleNamespace(time=lambda: f.deadline))
        return process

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
    f.start(lambda *_: process)
    record = original(f, process)
    publish(f.record, record)
    f.record.parent.chmod(0o750)
    assert f.retry().origin == attempt_origin.OriginProgress(
        "failed",
        "refused invalid or conflicting original-session record",
        process,
    )
    assert json.loads(f.record.read_text()) == record


def test_fixture_producer_refuses_to_replace_receipt(attempt: AttemptFixture) -> None:
    f = attempt
    process = Generation(42, 100)
    f.start(lambda *_: process)
    original_record = original(f, process)
    publish(f.record, original_record)
    marker = "fixture initial marker"
    replace_file(
        f.cwd / "initial.json",
        json.dumps(
            {
                "attempt_id": f.attempt,
                "handle": f.launcher.role.stem,
                "launch_id": f.attempt,
                "origin": str(f.record),
                "process": asdict(process),
                "initial_marker": marker,
            }
        ),
    )
    event(f, str(uuid4()), marker)
    result = subprocess.run(
        (sys.executable, "-I", str(WRAPPER), "event"),
        cwd=f.cwd,
        env={},
        capture_output=True,
        timeout=3,
        check=False,
    )
    assert result.returncode == 1 and b"FileExistsError" in result.stderr
    assert json.loads(f.record.read_text()) == original_record
    assert not (f.cwd / "claim-refused").exists()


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
    with pytest.raises(ValueError, match="attempt already has a legacy startup reservation"):
        f.start(refuse_observation)
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert saved_exchange(db, f.attempt) == exchange
        assert attempt_origin.stored(db, f.attempt) is None


def test_pinned_legacy_attempt_refuses_origin_launcher_but_recovers_normally(
    attempt: AttemptFixture,
) -> None:
    f = attempt
    with transaction(f.state, initialize=False) as db:
        db.execute(LAUNCHES)
        db.execute(PROCESSES)
        db.execute(
            "INSERT INTO attempt_launches VALUES (?,?,?,?)", (f.attempt, "old", "pi", f.attempt)
        )
        db.execute(
            "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
            (f.attempt, "pi", "owner", uuid4().hex, 42, 100),
        )
        exchange = load_exchange(db, f.attempt, f.deadline)
    observer = replace(f.launcher, observe_origin=refuse_observation)
    with pytest.raises(ValueError, match="does not support readiness"):
        advance_startup(f.state, f.receipt, observer, refuse_observation, deadline=f.deadline)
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
    f.start(lambda *_: process)
    publish(f.record, original(f, process))
    bound = f.retry()
    assert bound.origin is not None and bound.origin.state == "bound"
    with pytest.raises(ValueError, match="does not support readiness"):
        check_readiness(f.state, f.attempt, f.deadline, refuse_observation)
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
    pending = f.start(lambda *_: process)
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
    pending = f.start(lambda *_: process)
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
    f.start(lambda *_: process)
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
