import errno
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest

from origin_observer_fixture import input_idle, stopped
from slimemold import attempt_origin, retirement_record
from slimemold import attempt_origin_shutdown as close
from slimemold.attempt_origin_finish import SCHEMA
from slimemold.attempt_snapshot import inventory
from slimemold.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.origin_control import prompt_row
from slimemold.origin_terminal import Identity, Pane, TerminalWitness
from slimemold.resource_sample import ProcessReading


@pytest.fixture
def terminal(tmp_path: Path) -> tuple[str, TerminalWitness]:
    tmp_path.chmod(0o700)
    receipt = record_request(tmp_path, Request("fixture", "close", "lead", "native", "brief"))
    attempt = begin_attempt(tmp_path, receipt).id
    witness = TerminalWitness(
        tmp_path / "origin.sock",
        (1, 2),
        1_000_001,
        Pane(b"$0", b"%0", Identity(20, 10, 2_000_001), f"spore-{attempt}"),
        Identity(30, 20, 3_000_001),
        "/bin/fixture",
    )
    with transaction(tmp_path, initialize=False) as db:
        attempt_origin.reserve(
            db,
            tmp_path,
            attempt_origin.OriginStart(
                attempt, (f"spore-{attempt}", "antigravity", attempt), int(time.time()) + 10
            ),
        )
    attempt_origin.remember(tmp_path, attempt, witness)
    return attempt, witness


def native_input(witness: TerminalWitness) -> close.Input:
    return close.Input({}, lambda _: None, witness.socket)


def test_ambiguous_submission_is_not_replayed_but_exit_is_checked(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, witness = terminal
    action = close.Action(attempt, "retire")
    sent: list[str] = []

    def lose_reply(*_: object, claim: Callable[[], str | None], **_checks: object) -> str:
        assert claim() is None
        sent.append("attempted")
        raise TimeoutError

    monkeypatch.setattr(close, "request_quit", lose_reply)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("live", "live", "live"))
    first = close.shutdown(tmp_path, action, lambda: "lead", native_input(witness))
    assert (first.submission, first.exited) == ("submitting", False)
    second = close.shutdown(tmp_path, action, lambda: "lead", native_input(witness))
    assert (second.receipt, second.submission, second.exited) == (
        first.receipt,
        "submitting",
        False,
    )
    assert sent == ["attempted"]
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("gone", "unverified", "gone"))
    partial = close.shutdown(tmp_path, action, lambda: "lead", native_input(witness))
    assert (partial.exited, partial.processes) == (
        False,
        close.Processes("gone", "unverified", "gone"),
    )
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("gone", "gone", "gone"))
    last = close.shutdown(tmp_path, action, lambda: "lead", native_input(witness))
    assert (last.receipt, last.submission, last.exited) == (first.receipt, "submitting", True)
    assert sent == ["attempted"]
    with transaction(tmp_path, initialize=False, read_only=True) as db:
        row = db.execute("SELECT exited_at FROM attempt_antigravity_retirements").fetchone()
        assert isinstance(row[0], int)
        assert retirement_record.requested(db, attempt)
        (row,) = inventory(db)
        assert (row["attempt"], row["state"]) == (attempt, "unknown")


def save_finish(directory: Path, attempt: str) -> str:
    finish = uuid4().hex
    with transaction(directory, initialize=False) as db:
        db.execute(SCHEMA)
        db.execute(
            "INSERT INTO attempt_origin_finish_exchanges "
            "(attempt_id,challenge,body,deadline,message_id,pin,report,report_length,report_digest,receipt) "
            "VALUES (?,?,'body',1,'bh_0123456789ab','present','{}',1,'fixture',?)",
            (attempt, uuid4().hex, finish),
        )
    return finish


def test_only_lead_can_close_accepted_finish_without_legacy_readiness(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, witness = terminal
    finish = save_finish(tmp_path, attempt)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("gone", "gone", "gone"))
    for actor, action, message in (
        ("other", close.Action(attempt, "close", finish), "only the dispatching lead"),
        ("lead", close.Action(attempt, "close", uuid4().hex), "accepted finish receipt"),
        ("lead", close.Action(attempt, "retire"), "already finished"),
    ):
        with pytest.raises(ValueError, match=message):
            close.shutdown(tmp_path, action, lambda: actor, native_input(witness))  # noqa: B023
    result = close.shutdown(
        tmp_path,
        close.Action(attempt, "close", finish),
        lambda: "lead",
        native_input(witness),
    )
    assert (result.receipt, result.submission, result.exited) == (finish, "pending", True)
    with transaction(tmp_path, initialize=False, read_only=True) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('attempt_readiness','attempt_finishes')"
            ).fetchall()
            == []
        )


def test_exit_checks_birth_and_distinguishes_unavailable_process_reads(
    terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, witness = terminal

    def read(pid: int) -> ProcessReading:
        if pid == witness.server:
            return ProcessReading(pid, 1, witness.server_birth_us + 1, 0, 0, "replacement")
        if pid == witness.native.pid:
            raise ProcessLookupError(errno.ESRCH, "native exited")
        raise PermissionError(errno.EACCES, "cannot verify supervisor")

    monkeypatch.setattr(close, "read_process", read)
    assert close.observe(witness) == close.Processes("gone", "unverified", "gone")


def test_durable_request_not_a_send_when_witness_is_lost(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, witness = terminal
    with transaction(tmp_path, initialize=False) as db:
        db.execute("DROP TABLE attempt_origin_terminals")

    def unexpected(*args: object) -> str:
        pytest.fail("must not send without the original terminal witness")

    monkeypatch.setattr(close, "request_quit", unexpected)
    result = close.shutdown(
        tmp_path,
        close.Action(attempt, "retire"),
        lambda: "lead",
        native_input(witness),
    )
    assert (result.submission, result.processes, result.exited) == (
        "pending",
        close.Processes(),
        False,
    )
    assert "no original terminal is saved" in result.detail


def test_only_same_binding_self_root_idle_stop_after_invocation_settles() -> None:
    pre: dict[str, object] = {
        "event": "PreInvocation",
        "root": "original",
        "session": "original",
        "binding": "A",
        "invocation": 0,
    }
    stop = {**pre, "event": "Stop", "idle": True, "invocation": None}
    assert stopped([pre, stop], "original")
    for events in (
        [stop],
        [pre, {**stop, "binding": "A-new"}],
        [pre, {**stop, "session": "child"}],
        [pre, {**stop, "idle": False}],
        [pre, stop, pre],
        [pre, stop, {**stop, "session": "second", "root": "second"}],
    ):
        assert not stopped(events, "original")


def test_event_offset_does_not_hide_another_conversations_unfinished_turn() -> None:
    original: dict[str, object] = {
        "event": "PreInvocation",
        "root": "original",
        "session": "original",
        "binding": "A",
        "invocation": 0,
    }
    other = {**original, "root": "other", "session": "other", "binding": "B"}
    other_stop = {**other, "event": "Stop", "idle": True}
    original_stop = {**original, "event": "Stop", "idle": True}
    assert not input_idle([original, other, other_stop], 1)
    assert not input_idle([original, {**original_stop, "binding": "X"}, other, other_stop], 2)
    assert input_idle([original, original_stop, other, other_stop], 2)


FOOTERS = ("? for shortcuts   Gemini 3.6 Flash · medium", "AG | example-model medium | 3%", "")


@pytest.mark.parametrize("footer", FOOTERS)
@pytest.mark.parametrize(
    ("cursor", "input_row", "expected"),
    [(b"2|1\n", ">", 1), (b"3|1\n", ">", None), (b"2|1\n", "> draft", None), (b"2|0\n", ">", None)],
)
def test_empty_prompt_is_recognized_with_any_footer(
    cursor: bytes, input_row: str, expected: int | None, footer: str
) -> None:
    rule = "─" * 30
    screen = f"{rule}\n{input_row}\n{rule}\n{footer}\n\n"
    assert prompt_row(screen.encode(), cursor) == expected


@pytest.mark.parametrize("below", ["continued draft", ""])
def test_prompt_needs_its_closing_rule(below: str) -> None:
    screen = f"{'─' * 30}\n>\n{below}\n"
    assert prompt_row(screen.encode(), b"2|1\n") is None


HINT = "\x1b[90mAuto mode: safe commands approved (shift+tab to cycle)\x1b[39m"


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        (HINT, 1),
        ("", 1),
        ("\x1b[38;5;90mdraft\x1b[39m", None),
        ("\x1b[58;5;90mdraft\x1b[59m", None),
        ("\x1b[90m\x1b[39mdraft", None),
        ("dra\x1b[90mft from history\x1b[39m", None),
        ("Auto mode: safe commands approved (shift+tab to cycle)", None),
    ],
)
def test_grey_hint_is_no_draft(typed: str, expected: int | None) -> None:
    rule = f"\x1b[90m{'─' * 30}"
    screen = f"{rule}\n\x1b[94m>\x1b[39m {typed}\n{rule}\n\x1b[39mAG | example-model\n"
    assert prompt_row(screen.encode(), b"2|1\n") == expected


@pytest.mark.parametrize("edge", ["above", "below"])
def test_a_grey_title_beside_the_input_is_a_dialog(edge: str) -> None:
    rule, titled = "─" * 30, f"──── Select a model {'─' * 30}"
    above, below = (titled, rule) if edge == "above" else (rule, titled)
    screen = f"\x1b[90m{above}\n\x1b[94m>\x1b[39m \x1b[90mSearch models\n{below}\x1b[39m\n"
    assert prompt_row(screen.encode(), b"2|1\n") is None


def test_a_line_that_starts_grey_from_the_line_above_is_no_input() -> None:
    rule = "─" * 30
    assert prompt_row(f"\x1b[90m{rule}\n>\n{rule}\n".encode(), b"2|1\n") is None
