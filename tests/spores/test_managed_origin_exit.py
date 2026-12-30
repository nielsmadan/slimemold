import os
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import MethodType
from uuid import uuid4

import pytest

from slimemold.adapters.antigravity.agy_transcript import transcript_path
from slimemold.scheduler.clock_io import JSON
from slimemold.sessions.private_terminal import TerminalClient
from slimemold.spores import attempt_origin, attempt_origin_idle, origin_control
from slimemold.spores import attempt_origin_shutdown as close
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.spores.origin_terminal import Ownership, TerminalWitness, probe
from spores.test_attempt_origin_shutdown import save_finish
from spores.test_origin_control import Fixture, private_terminal, process_observation, wait_for

__all__ = ["process_observation"]

pytestmark = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="requires Darwin or Linux process observation"
)


def utc(seconds: float) -> str:
    return datetime.fromtimestamp(int(seconds), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Worker:
    terminal: Fixture
    directory: Path
    attempt: str
    app: Path
    transcript: Path
    report: JSON | None
    reads: list[float] = field(default_factory=list)
    on_read: Callable[[int], None] = lambda _: None

    @property
    def row(self) -> JSON:
        assert self.report is not None
        row: JSON = self.report["sessions"][0]
        return row

    def call(self, args: tuple[str, ...], timeout: float) -> JSON | None:
        assert args == ("hooklinesinker", "sessions", "--json") and timeout > 0
        self.reads.append(timeout)
        self.on_read(len(self.reads))
        return self.report

    def end(
        self, action: close.Action | None = None, caller: Callable[[], str] = lambda: "lead"
    ) -> close.Result:
        busy = partial(attempt_origin_idle.busy_reason, app_home=self.app, call=self.call)
        return close.shutdown(
            self.directory,
            action or close.Action(self.attempt, "retire"),
            caller,
            close.Input(self.terminal.env, busy),
        )

    def received(self) -> str:
        return (self.terminal.home / "received").read_text()

    def submission(self, value: str) -> None:
        with transaction(self.directory, initialize=False) as db:
            db.execute("UPDATE attempt_origin_shutdowns SET submission=?", (value,))

    def assert_exited(self, result: close.Result, *, expected: str = "C-d C-d\n") -> None:
        assert (result.exited, result.processes) == (True, close.Processes("gone", "gone", "gone"))
        assert self.terminal.root.wait(timeout=2) == 0
        assert self.received() == expected


@pytest.fixture
def worker(tmp_path: Path) -> Iterator[Worker]:
    base = tmp_path.resolve()
    directory, app = base / "clock", base / "antigravity"
    directory.mkdir(mode=0o700)
    receipt = record_request(directory, Request("example", "exit", "lead", "native", "brief"))
    attempt = begin_attempt(directory, receipt).id
    name, session = f"spore-{attempt}", str(uuid4())
    transcript = transcript_path(app, session)
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    with private_terminal(name=name) as terminal:
        (terminal.home / "exit-stub").touch()
        start = attempt_origin.OriginStart(
            attempt, (name, "antigravity", attempt), int(time.time()) + 60
        )
        with transaction(directory, initialize=False) as db:
            attempt_origin.reserve(db, directory, start, app_home=app)
        attempt_origin.remember(directory, attempt, terminal.witness)
        with transaction(directory, initialize=False) as db:
            db.execute("UPDATE attempt_origin_starts SET native_session_id=?", (session,))
        native = terminal.witness.native.generation()
        row: JSON = {
            "agent": "antigravity",
            "running": True,
            "remoteHost": None,
            "event": "Stop",
            "phase": "idle",
            "observedAt": utc(time.time()),
            "session": {"id": session, "transcriptPath": str(transcript)},
            "process": {"pid": native.pid, "startedAt": utc(native.started_at)},
        }
        report: JSON = {"protocol": 1, "problems": [], "sessions": [row]}
        yield Worker(terminal, directory, attempt, app, transcript, report)


@pytest.mark.parametrize("kind", ["close", "retire"])
def test_idle_worker_exits_with_nobody_typing(worker: Worker, kind: close.Kind) -> None:
    finish = save_finish(worker.directory, worker.attempt) if kind == "close" else None
    action = close.Action(worker.attempt, kind, finish)
    result = worker.end(action)
    worker.assert_exited(result)
    assert (result.submission, result.detail) == ("submitted", "original terminal processes exited")
    assert len(worker.reads) == 3
    assert worker.end(action) == result
    assert len(worker.reads) == 3


@contextmanager
def changed(target: JSON, **values: object) -> Iterator[None]:
    before = dict(target)
    target.update(values)
    yield
    target.clear()
    target.update(before)


def reported(worker: Worker, **values: object) -> AbstractContextManager[None]:
    assert worker.report is not None
    return changed(worker.report, **values)


def working(worker: Worker) -> AbstractContextManager[None]:
    return changed(worker.row, event="PreInvocation", phase="working")


def background(worker: Worker) -> AbstractContextManager[None]:
    return changed(worker.row, phase="working")


def starting(worker: Worker) -> AbstractContextManager[None]:
    return changed(worker.row, event="SessionStart")


def second_root(worker: Worker) -> AbstractContextManager[None]:
    other = worker.row | {"session": {"id": str(uuid4()), "transcriptPath": "/other"}}
    return reported(worker, sessions=[worker.row, other])


def unnamed_root(worker: Worker) -> AbstractContextManager[None]:
    return reported(worker, sessions=[worker.row, worker.row | {"session": None}])


def ledger_problem(worker: Worker) -> AbstractContextManager[None]:
    return reported(worker, problems=[{"observedAt": utc(time.time()), "message": "other agent"}])


def other_protocol(worker: Worker) -> AbstractContextManager[None]:
    return reported(worker, protocol=2)


@contextmanager
def no_report(worker: Worker) -> Iterator[None]:
    before, worker.report = worker.report, None
    yield
    worker.report = before


@contextmanager
def unreadable_report(worker: Worker) -> Iterator[None]:
    def fail(_: int) -> None:
        raise TimeoutError("report timed out")

    worker.on_read = fail
    yield
    worker.on_read = lambda _: None


@contextmanager
def second_pane(worker: Worker) -> Iterator[None]:
    terminal = worker.terminal
    pane = terminal.command(
        "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", terminal.pane, "sleep 60"
    )
    yield
    terminal.command("kill-pane", "-t", pane.decode().strip())


def future_stop(worker: Worker) -> AbstractContextManager[None]:
    return changed(worker.row, observedAt=utc(time.time() + 600))


def other_generation(worker: Worker) -> AbstractContextManager[None]:
    pid = worker.terminal.witness.native.pid
    return changed(worker.row, process={"pid": pid, "startedAt": utc(time.time() + 60)})


@contextmanager
def later_write(worker: Worker) -> Iterator[None]:
    before = worker.transcript.stat().st_mtime
    after = int(before) + 1
    os.utime(worker.transcript, (after, after))
    with changed(worker.row, observedAt=utc(before)):
        yield
    os.utime(worker.transcript, (before, before))


@contextmanager
def draft(worker: Worker) -> Iterator[None]:
    terminal = worker.terminal
    terminal.command("send-keys", "-t", terminal.pane, "-l", "wait")
    wait_for(lambda: terminal.fmt("#{cursor_x}") == b"6")
    yield
    terminal.command("send-keys", "-t", terminal.pane, "BSpace", "BSpace", "BSpace", "BSpace")
    wait_for(lambda: terminal.fmt("#{cursor_x}") == b"2")


@contextmanager
def copy_mode(worker: Worker) -> Iterator[None]:
    terminal = worker.terminal
    terminal.command("copy-mode", "-t", terminal.pane)
    yield
    terminal.command("send-keys", "-t", terminal.pane, "-X", "cancel")


def attached(worker: Worker) -> AbstractContextManager[None]:
    return worker.terminal.attached(b"1")


@contextmanager
def replaced_socket(worker: Worker) -> Iterator[None]:
    original = worker.terminal.witness.socket
    aside = original.with_name("aside")
    original.rename(aside)
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(original))
        yield
    original.unlink()
    aside.rename(original)


@contextmanager
def shared_directory(worker: Worker) -> Iterator[None]:
    parent = worker.terminal.witness.socket.parent
    parent.chmod(0o755)
    yield
    parent.chmod(0o700)


@pytest.mark.parametrize(
    ("obstacle", "reason"),
    [
        (working, "working after PreInvocation"),
        (background, "working after Stop"),
        (starting, "idle after SessionStart"),
        (second_root, "the only one in the worker's process"),
        (unnamed_root, "the only one in the worker's process"),
        (other_generation, "the only one in the worker's process"),
        (ledger_problem, "1 recent problem(s) on this machine"),
        (other_protocol, "unsupported protocol"),
        (no_report, "no report"),
        (unreadable_report, "could not be read (report timed out)"),
        (second_pane, "another pane, window or session"),
        (future_stop, "a Stop time in the future"),
        (later_write, "the transcript check found a write"),
        (draft, "holds a draft"),
        (copy_mode, "copy mode"),
        (attached, "a client is attached"),
        (replaced_socket, "was replaced"),
        (shared_directory, "not private"),
    ],
)
def test_refusal_is_explained_and_the_same_command_sends_later(
    worker: Worker,
    obstacle: Callable[[Worker], AbstractContextManager[None]],
    reason: str,
) -> None:
    with obstacle(worker):
        refused = worker.end()
        assert reason in refused.detail
        assert (refused.submission, refused.exited) == ("pending", False)
        worker.terminal.assert_no_quit()
    result = worker.end()
    worker.assert_exited(result)
    assert (result.receipt, result.submission) == (refused.receipt, "submitted")


def test_turn_that_starts_after_the_prompt_check_gets_no_input(worker: Worker) -> None:
    def begin_turn(reads: int) -> None:
        if reads == 2:
            worker.row.update(event="PreInvocation", phase="working")

    worker.on_read = begin_turn
    result = worker.end()
    assert (result.submission, len(worker.reads)) == ("pending", 2)
    assert "working after PreInvocation" in result.detail
    worker.terminal.assert_no_quit()


def test_refusal_after_the_claim_releases_it_for_a_retry(worker: Worker) -> None:
    terminal = worker.terminal

    def open_copy_mode(reads: int) -> None:
        if reads == 2:
            terminal.command("copy-mode", "-t", terminal.pane)

    worker.on_read = open_copy_mode
    refused = worker.end()
    assert "copy mode" in refused.detail and refused.submission == "pending"
    terminal.assert_no_quit()
    terminal.command("send-keys", "-t", terminal.pane, "-X", "cancel")
    worker.assert_exited(worker.end())


def test_only_one_controller_sends(worker: Worker) -> None:
    def other_controller(reads: int) -> None:
        if reads == 2:
            worker.submission("submitting")

    worker.on_read = other_controller
    result = worker.end()
    assert result.submission == "submitting"
    assert "another controller" in result.detail
    worker.terminal.assert_no_quit()


@pytest.mark.parametrize("submission", ["submitting", "submitted"])
def test_attempted_send_is_never_repeated_but_a_typed_quit_is_verified(
    worker: Worker, submission: str
) -> None:
    with working(worker):
        first = worker.end()
    worker.submission(submission)
    held = worker.end()
    assert (held.submission, held.exited) == (submission, False)
    assert "will not be sent again" in held.detail and "press Ctrl-D twice" in held.detail
    worker.terminal.assert_no_quit()
    worker.terminal.command("send-keys", "-t", worker.terminal.pane, "C-d", "C-d")
    worker.terminal.root.wait(timeout=2)
    result = worker.end()
    worker.assert_exited(result)
    assert (result.receipt, result.submission) == (first.receipt, submission)


def test_interrupted_controller_leaves_the_send_uncertain(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_: object, claim: Callable[[], str | None], **_checks: object) -> str:
        assert claim() is None
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(close, "request_quit", interrupted)
        with pytest.raises(KeyboardInterrupt):
            worker.end()
    result = worker.end()
    assert (result.submission, result.exited) == ("submitting", False)
    assert "may already have been sent" in result.detail
    worker.terminal.assert_no_quit()


@pytest.mark.parametrize("error", [TimeoutError("reply lost"), OSError("disconnected")])
def test_send_that_fails_after_the_claim_is_uncertain_and_not_repeated(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    sends: list[str] = []

    def lose_reply(*_: object, claim: Callable[[], str | None], **_checks: object) -> str:
        assert claim() is None
        sends.append("quit")
        raise error

    monkeypatch.setattr(close, "request_quit", lose_reply)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    first = worker.end()
    assert (first.submission, first.exited) == ("submitting", False)
    assert "may already have been sent" in first.detail
    assert worker.end() == first
    assert sends == ["quit"]


def test_lead_that_changes_before_the_send_gets_no_input(worker: Worker) -> None:
    leads = iter(["lead", "other"])
    result = worker.end(caller=lambda: next(leads))
    assert "the calling lead changed" in result.detail and result.submission == "pending"
    worker.terminal.assert_no_quit()


def test_turn_that_starts_during_the_lead_check_gets_no_input(worker: Worker) -> None:
    calls: list[str] = []

    def caller() -> str:
        calls.append("lead")
        if len(calls) == 2:
            worker.row.update(event="PreInvocation", phase="working")
        return "lead"

    result = worker.end(caller=caller)
    assert result.submission == "pending" and "working after PreInvocation" in result.detail
    worker.terminal.assert_no_quit()


@pytest.mark.parametrize("held_seconds", [0.0, 0.3])
def test_refusal_that_could_not_be_released_keeps_its_reason(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, held_seconds: float
) -> None:
    path = worker.directory / "dispatch.sqlite3"
    with closing(sqlite3.connect(path, check_same_thread=False)) as other:

        def refuse(
            *_: object, claim: Callable[[], str | None], **_checks: object
        ) -> origin_control.QuitOutcome:
            assert claim() is None
            other.execute("BEGIN IMMEDIATE")
            if held_seconds:
                threading.Timer(held_seconds, other.rollback).start()
            return origin_control.QuitOutcome("the worker's terminal is in copy mode")

        with monkeypatch.context() as patch:
            patch.setattr(close, "request_quit", refuse)
            if not held_seconds:
                patch.setattr(close, "RELEASE_SECONDS", 0)
            refused = worker.end()
        assert refused.detail.startswith("the worker's terminal is in copy mode")
        if held_seconds:
            assert refused.submission == "pending"
            worker.assert_exited(worker.end())
        else:
            assert refused.submission == "submitting" and "No input was sent" in refused.detail
            other.rollback()


@pytest.mark.parametrize(
    ("expires", "reason"),
    [(False, "could not be verified; retry"), (True, "did not answer in time")],
)
def test_failed_check_after_the_claim_sends_nothing(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, expires: bool, reason: str
) -> None:
    probes: list[str] = []

    def failing(witness: TerminalWitness, client: TerminalClient, deadline: float) -> Ownership:
        probes.append("probe")
        if len(probes) == 2 and not expires:
            raise TimeoutError("no reply")
        state = probe(witness, client, deadline)
        if len(probes) == 2:
            assert isinstance(client, MethodType)
            control = client.__self__
            assert isinstance(control, origin_control.Control)
            control.deadline = 0.0
        return state

    monkeypatch.setattr(origin_control, "probe", failing)
    refused = worker.end()
    assert (refused.submission, len(probes)) == ("pending", 2)
    assert reason in refused.detail
    worker.terminal.assert_no_quit()
    worker.assert_exited(worker.end())


def test_worker_that_exits_during_the_checks_is_reported_as_exited(worker: Worker) -> None:
    def manual_exit(reads: int) -> None:
        terminal = worker.terminal
        if reads == 1:
            terminal.command("send-keys", "-t", terminal.pane, "C-d", "C-d")
            terminal.root.wait(timeout=2)

    worker.on_read = manual_exit
    result = worker.end()
    worker.assert_exited(result)
    assert result.submission == "pending"


@pytest.mark.parametrize("submission", ["pending", "submitted"])
def test_terminal_left_by_an_exited_worker_is_named(
    worker: Worker, monkeypatch: pytest.MonkeyPatch, submission: str
) -> None:
    with working(worker):
        worker.end()
    worker.submission(submission)
    reads = len(worker.reads)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("live", "live", "gone"))
    result = worker.end()
    assert "process exited but its terminal has not" in result.detail
    assert (result.submission, len(worker.reads)) == (submission, reads)
    worker.terminal.assert_no_quit()


@pytest.mark.parametrize("observed", [None, "yesterday", "2026-12-24T00:00:00"])
def test_unusable_stop_time_names_the_transcript_check(worker: Worker, observed: object) -> None:
    worker.row["observedAt"] = observed
    assert "transcript check" in worker.end().detail
    worker.terminal.assert_no_quit()


@pytest.mark.parametrize("linked", [False, True])
def test_missing_or_linked_transcript_names_the_transcript_check(
    worker: Worker, linked: bool
) -> None:
    aside = worker.transcript.rename(worker.transcript.with_name("aside"))
    if linked:
        worker.transcript.symlink_to(aside)
    refused = worker.end()
    assert "transcript check" in refused.detail and refused.submission == "pending"
    worker.terminal.assert_no_quit()


def test_socket_replaced_after_the_claim_gets_no_input(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    socket_path = worker.terminal.witness.socket
    aside = socket_path.with_name("aside")
    advance = close.Request.advance

    def replace_after_claim(
        request: close.Request, before: close.Submission, after: close.Submission, timeout: float
    ) -> bool:
        done = advance(request, before, after, timeout)
        if after == "submitting":
            socket_path.rename(aside)
        return done

    with monkeypatch.context() as patch:
        patch.setattr(close.Request, "advance", replace_after_claim)
        refused = worker.end()
    aside.rename(socket_path)
    assert "was replaced" in refused.detail and refused.submission == "pending"
    worker.terminal.assert_no_quit()
    worker.assert_exited(worker.end())


def test_send_whose_result_cannot_be_saved_stays_uncertain(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    with closing(sqlite3.connect(worker.directory / "dispatch.sqlite3")) as other:

        def send(
            *_: object, claim: Callable[[], str | None], **_checks: object
        ) -> origin_control.QuitOutcome:
            assert claim() is None
            sent.append("quit")
            other.execute("BEGIN IMMEDIATE")
            return origin_control.QuitOutcome()

        monkeypatch.setattr(close, "request_quit", send)
        monkeypatch.setattr(close, "RELEASE_SECONDS", 0)
        monkeypatch.setattr(close, "EXIT_SECONDS", 0)
        with pytest.raises(close.PostSendError) as exc_info:
            worker.end()
        other.rollback()
    first = exc_info.value.result
    assert (first.submission, first.exited) == ("submitting", False)
    assert "may already have been sent" in first.detail
    retry = worker.end()
    assert (retry.submission, retry.exited) == ("submitting", False)
    assert sent == ["quit"]


B7E117A_TABLE = """
CREATE TABLE attempt_origin_shutdowns (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),
    receipt TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('close','retire')),
    submission TEXT NOT NULL DEFAULT 'pending' CHECK (submission IN ('pending','submitting','submitted')),
    exited_at INTEGER
) STRICT
"""


def shutdown_table(worker: Worker) -> str:
    with transaction(worker.directory, initialize=False, read_only=True) as db:
        row = db.execute(
            "SELECT sql FROM sqlite_schema WHERE name='attempt_origin_shutdowns'"
        ).fetchone()
    return str(row[0])


def test_request_recorded_by_the_preceding_build_is_sent(worker: Worker) -> None:
    finish = save_finish(worker.directory, worker.attempt)
    with transaction(worker.directory, initialize=False) as db:
        db.execute(B7E117A_TABLE)
        db.execute(
            "INSERT INTO attempt_origin_shutdowns(attempt_id,receipt,kind) VALUES (?,?,'close')",
            (worker.attempt, finish),
        )
    result = worker.end(close.Action(worker.attempt, "close", finish))
    worker.assert_exited(result)
    assert (result.receipt, result.submission) == (finish, "submitted")


def test_new_store_keeps_the_table_the_preceding_build_reads(worker: Worker) -> None:
    with working(worker):
        worker.end()
    assert shutdown_table(worker).strip() == B7E117A_TABLE.strip()


def test_unidentified_conversation_waits_for_a_typed_quit(worker: Worker) -> None:
    with transaction(worker.directory, initialize=False) as db:
        db.execute("UPDATE attempt_origin_starts SET native_session_id=NULL")
    result = worker.end()
    assert "never identified" in result.detail and "press Ctrl-D twice" in result.detail
    assert worker.reads == []
    worker.terminal.assert_no_quit()


def test_dialog_opening_during_claim_releases_claim_and_sends_nothing(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    advance = close.Request.advance
    terminal = worker.terminal

    def open_dialog_after_claim(
        request: close.Request, before: close.Submission, after: close.Submission, timeout: float
    ) -> bool:
        done = advance(request, before, after, timeout)
        if after == "submitting":
            (terminal.home / "open-dialog").touch()
            wait_for(
                lambda: (
                    b"Select an option"
                    in terminal.command("capture-pane", "-p", "-t", terminal.pane)
                    and terminal.fmt("#{cursor_x}|#{cursor_y}|#{cursor_flag}") == b"2|1|1"
                )
            )
        return done

    monkeypatch.setattr(close.Request, "advance", open_dialog_after_claim)
    refused = worker.end()
    assert "dialog is open" in refused.detail and refused.submission == "pending"
    terminal.assert_no_quit()


def test_post_claim_prompt_query_timeout_releases_claim_and_sends_nothing(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = origin_control.Control.query
    captures = 0

    def fail_second_capture(
        self: origin_control.Control,
        sock: Path,
        command: tuple[str, ...],
        deadline: float,
    ) -> object:
        nonlocal captures
        if command[0] == "capture-pane":
            captures += 1
            if captures == 2:
                raise TimeoutError("capture timed out")
        return query(self, sock, command, deadline)

    monkeypatch.setattr(origin_control.Control, "query", fail_second_capture)
    refused = worker.end()
    assert "could not be verified" in refused.detail and refused.submission == "pending"
    worker.terminal.assert_no_quit()


@pytest.mark.parametrize(
    "obstacle",
    [unreadable_report, other_protocol, shared_directory, draft],
)
def test_persistent_refusals_tell_caller_to_press_ctrl_d(
    worker: Worker, obstacle: Callable[[Worker], AbstractContextManager[None]]
) -> None:
    with obstacle(worker):
        refused = worker.end()
        assert "press Ctrl-D twice" in refused.detail
        if obstacle is other_protocol:
            assert "ten minutes" not in refused.detail
        worker.terminal.assert_no_quit()
