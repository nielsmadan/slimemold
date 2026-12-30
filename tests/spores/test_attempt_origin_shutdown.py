import errno
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold.runtime import resource_sample
from slimemold.runtime.resource_sample import ProcessReading
from slimemold.spores import attempt_origin, retirement_record
from slimemold.spores import attempt_origin_shutdown as close
from slimemold.spores.attempt_origin_finish import SCHEMA
from slimemold.spores.attempt_snapshot import inventory
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.spores.origin_control import (
    OWNERSHIP_REASONS,
    Control,
    QuitOutcome,
    Refused,
    SendState,
    UncertainSend,
    guard,
    has_quota_dialog,
    post_escape_reason,
    post_send_refusal,
    prompt_line,
    prompt_row,
    quota_dialog,
)
from slimemold.spores.origin_terminal import Identity, Pane, TerminalWitness

NATIVE_INPUT = close.Input({}, lambda _: None)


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
            app_home=tmp_path / "antigravity",
        )
    attempt_origin.remember(tmp_path, attempt, witness)
    return attempt, witness


def test_ambiguous_submission_is_not_replayed_but_exit_is_checked(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, _ = terminal
    action = close.Action(attempt, "retire")
    sent: list[str] = []

    def lose_reply(*_: object, claim: Callable[[], str | None], **_checks: object) -> str:
        assert claim() is None
        sent.append("attempted")
        raise TimeoutError

    monkeypatch.setattr(close, "request_quit", lose_reply)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("live", "live", "live"))
    first = close.shutdown(tmp_path, action, lambda: "lead", NATIVE_INPUT)
    assert (first.submission, first.exited) == ("submitting", False)
    second = close.shutdown(tmp_path, action, lambda: "lead", NATIVE_INPUT)
    assert (second.receipt, second.submission, second.exited) == (
        first.receipt,
        "submitting",
        False,
    )
    assert sent == ["attempted"]
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("gone", "unverified", "gone"))
    partial = close.shutdown(tmp_path, action, lambda: "lead", NATIVE_INPUT)
    assert (partial.exited, partial.processes) == (
        False,
        close.Processes("gone", "unverified", "gone"),
    )
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("gone", "gone", "gone"))
    last = close.shutdown(tmp_path, action, lambda: "lead", NATIVE_INPUT)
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
    attempt, _ = terminal
    finish = save_finish(tmp_path, attempt)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("gone", "gone", "gone"))
    for actor, action, message in (
        ("other", close.Action(attempt, "close", finish), "only the dispatching lead"),
        ("other", close.Action(attempt, "retire"), "only the dispatching lead"),
        ("lead", close.Action(attempt, "close", uuid4().hex), "accepted finish receipt"),
        (
            "lead",
            close.Action(attempt, "retire"),
            f"attempt already finished; close with its finish receipt {finish}",
        ),
    ):
        with pytest.raises(ValueError, match=message) as exc_info:
            close.shutdown(tmp_path, action, lambda: actor, NATIVE_INPUT)  # noqa: B023
        if actor == "other":
            assert finish not in str(exc_info.value)
    result = close.shutdown(
        tmp_path,
        close.Action(attempt, "close", finish),
        lambda: "lead",
        NATIVE_INPUT,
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
    attempt, _ = terminal
    with transaction(tmp_path, initialize=False) as db:
        db.execute("DROP TABLE attempt_origin_terminals")

    def unexpected(*args: object) -> str:
        pytest.fail("must not send without the original terminal witness")

    monkeypatch.setattr(close, "request_quit", unexpected)
    result = close.shutdown(
        tmp_path,
        close.Action(attempt, "retire"),
        lambda: "lead",
        NATIVE_INPUT,
    )
    assert (result.submission, result.processes, result.exited) == (
        "pending",
        close.Processes(),
        False,
    )
    assert "no original terminal is saved" in result.detail


FOOTERS = (
    "? for shortcuts   Gemini 3.6 Flash · medium",
    "AG | example-model medium | 3%",
    "",
    "status line 1\nesc note\nAG | example-model medium | 3%",
)


@pytest.mark.parametrize("footer", FOOTERS)
@pytest.mark.parametrize(
    ("cursor", "input_row", "expected"),
    [
        (b"2|1|1\n", ">", 1),
        (b"2|1|0\n", ">", None),
        (b"2|1\n", ">", None),
        (b"3|1|1\n", ">", None),
        (b"2|1|1\n", "> draft", None),
        (b"2|0|1\n", ">", None),
    ],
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
    assert prompt_row(screen.encode(), b"2|1|1\n") is None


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
    assert prompt_row(screen.encode(), b"2|1|1\n") == expected


@pytest.mark.parametrize("edge", ["above", "below"])
def test_a_grey_title_beside_the_input_is_a_dialog(edge: str) -> None:
    rule, titled = "─" * 30, f"──── Select a model {'─' * 30}"
    above, below = (titled, rule) if edge == "above" else (rule, titled)
    screen = f"\x1b[90m{above}\n\x1b[94m>\x1b[39m \x1b[90mSearch models\n{below}\x1b[39m\n"
    assert prompt_row(screen.encode(), b"2|1|1\n") is None


def test_a_line_that_starts_grey_from_the_line_above_is_no_input() -> None:
    rule = "─" * 30
    assert prompt_row(f"\x1b[90m{rule}\n>\n{rule}\n".encode(), b"2|1|1\n") is None


def test_pid_reused_by_another_account_is_verified_gone(
    terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, witness = terminal
    if sys.platform == "darwin":
        assert resource_sample.read_process_identity(1).uid == 0
        own = resource_sample.read_process(os.getpid())
        basic = resource_sample._darwin().process_basic(os.getpid())
        assert (basic.pid, basic.parent, basic.started_us, basic.uid) == (
            own.pid,
            own.parent,
            own.started_us,
            own.uid,
        )
        assert close.process_state(1, 1) == "gone"

    other_uid = os.getuid() + 1
    monkeypatch.setattr(
        close,
        "read_process",
        lambda pid: ProcessReading(
            pid, 1, witness.server_birth_us + 1, 0, 0, "other", uid=other_uid
        ),
    )
    assert close.process_state(witness.server, witness.server_birth_us) == "gone"

    own_pid = os.getpid()
    own_birth = (
        resource_sample.read_process(own_pid).started_us
        if sys.platform == "darwin"
        else witness.server_birth_us
    )
    monkeypatch.setattr(
        close,
        "read_process",
        lambda pid: ProcessReading(pid, 1, own_birth, 0, 0, "other", uid=other_uid),
    )
    assert close.process_state(own_pid, own_birth) == "unverified"


@pytest.mark.skipif(sys.platform != "darwin", reason="requires Darwin sysctl fallback")
def test_unreadable_sysctl_fallback_stays_unverified(
    terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, witness = terminal
    fallback_calls: list[int] = []

    def deny_proc(_pid: int) -> ProcessReading:
        raise PermissionError(errno.EPERM, "denied")

    def deny_sysctl(pid: int) -> ProcessReading:
        fallback_calls.append(pid)
        raise PermissionError(errno.EPERM, "sysctl denied")

    monkeypatch.setattr(resource_sample, "read_process", deny_proc)
    monkeypatch.setattr(resource_sample._darwin(), "process_basic", deny_sysctl)
    monkeypatch.setattr(close, "read_process", resource_sample.read_process_identity)
    assert close.process_state(witness.server, witness.server_birth_us) == "unverified"
    assert fallback_calls == [witness.server]


@pytest.mark.parametrize(
    ("screen", "cursor"),
    [
        (f"{'─' * 30}\n>\n{'─' * 20}\nAG | example-model\n", b"2|1|1\n"),
        (
            (
                f"{'─' * 40}\n\x1b[94m>\x1b[39m\n{'─' * 40}\n"
                "\x1b[1mSwitch Model\x1b[0m\n  Search: \x1b[7m \x1b[0m\n"
                "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back\n"
            ),
            b"0|5|0\n",
        ),
        (
            (
                f"{'─' * 40}\n\x1b[94m>\x1b[39m\n{'─' * 40}\n"
                "\x1b[1mSettings\x1b[0m\n  Search: \x1b[7m \x1b[0m\n"
                "Keyboard: ↑/↓ Navigate  ←/→ Change  enter Select  esc Clear Search/Exit\n"
            ),
            b"40|5|0\n",
        ),
        (
            (
                f"{'─' * 40}\n\x1b[94m>\x1b[39m\n{'─' * 40}\n"
                "\x1b[1mMCP Servers\x1b[0m\n  No MCP servers configured.\n"
                "Keyboard: ↑/↓ Navigate  enter Actions  esc Exit\n"
            ),
            b"0|5|0\n",
        ),
        (
            (
                f"{'─' * 40}\n\x1b[94m>\x1b[39m /\n{'─' * 40}\n"
                "> /add-dir  Add a directory\nesc to cancel\n"
            ),
            b"3|1|1\n",
        ),
    ],
)
def test_dialog_drawn_like_input_box_is_rejected(screen: str, cursor: bytes) -> None:
    assert prompt_row(screen.encode(), cursor) is None


def test_post_send_error_carries_submission_result(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, _ = terminal
    leads = iter(["lead", "other"])
    observed = [close.Processes("live", "live", "live")]

    def send_and_exit(
        *_: object, claim: Callable[[], str | None], **_checks: object
    ) -> QuitOutcome:
        assert claim() is None
        observed[0] = close.Processes("gone", "gone", "gone")
        return QuitOutcome()

    monkeypatch.setattr(close, "request_quit", send_and_exit)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: observed[0])
    with pytest.raises(close.PostSendError) as exc_info:
        close.shutdown(tmp_path, close.Action(attempt, "retire"), lambda: next(leads), NATIVE_INPUT)
    result = exc_info.value.result
    assert (result.attempt_id, result.submission, result.exited) == (attempt, "submitted", False)
    assert result.processes == close.Processes("gone", "gone", "gone")
    assert "quit was sent" in result.detail


QUOTA_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "quota_dialog"


@pytest.mark.parametrize(
    ("name", "expected", "prompt_y"),
    [
        ("without-wait", (49, 29), 16),
        ("with-wait", (39, 29), 15),
        ("with-wait-cursor-left", (0, 13), 15),
    ],
)
def test_quota_dialog_matches_all_real_fixtures(
    name: str, expected: tuple[int, int], prompt_y: int
) -> None:
    screen = (QUOTA_FIXTURES / f"{name}.screen").read_bytes()
    cx, cy, cflag = (QUOTA_FIXTURES / f"{name}.cursor").read_text().strip().split("|")[:3]
    cursor = f"{cx}|{cy}|{cflag}\n".encode("ascii")
    visible_prompt_cursor = f"2|{prompt_y}|1\n".encode("ascii")
    assert has_quota_dialog(screen) is True
    assert prompt_row(screen, cursor) is None
    assert prompt_row(screen, visible_prompt_cursor) is None
    assert quota_dialog(screen, cursor) == expected
    assert quota_dialog(screen, visible_prompt_cursor) is None


def test_prompt_row_rejects_partial_or_reselected_quota_dialog_with_visible_cursor() -> None:
    screen = (QUOTA_FIXTURES / "with-wait.screen").read_text(encoding="utf-8")
    reselected = screen.replace("> Add AI credits", "  Add AI credits", 1).replace(
        "  Not now", "> Not now", 1
    )
    assert reselected != screen
    assert prompt_row(reselected.encode(), b"2|15|1\n") is None
    partial = "\n".join(screen.splitlines()[:19]) + "\n"
    assert "Antigravity CLI" in partial
    assert prompt_row(partial.encode(), b"2|15|1\n") is None


def test_quota_dialog_rejects_visible_cursor_and_mismatches() -> None:
    screen = (QUOTA_FIXTURES / "with-wait.screen").read_text(encoding="utf-8")

    def mutate(old: str, new: str) -> bytes:
        assert old in screen
        return screen.replace(old, new, 1).encode()

    assert quota_dialog(screen.encode(), b"39|29|1\n") is None
    assert quota_dialog(screen.encode(), b"2|15|1\n") is None
    assert quota_dialog(mutate("> Add AI credits", "  Add AI credits"), b"39|29|0\n") is None
    switched = screen.replace("> Add AI credits", "  Add AI credits", 1).replace(
        "  Switch model", "> Switch model", 1
    )
    assert switched != screen
    assert quota_dialog(switched.encode(), b"39|29|0\n") is None
    assert quota_dialog(mutate("  Not now", "> Not now"), b"39|29|0\n") is None
    assert quota_dialog(mutate("  Not now\n", ""), b"39|29|0\n") is None
    assert (
        quota_dialog(mutate("\x1b[90mClose\x1b[39m", "\x1b[90mGo Back\x1b[39m"), b"39|29|0\n")
        is None
    )
    assert (
        quota_dialog(
            mutate(
                "\x1b[38;5;69mAntigravity CLI\x1b[39m",
                "\n\x1b[38;5;69mAntigravity CLI\x1b[39m",
            ),
            b"39|29|0\n",
        )
        is None
    )
    assert (
        quota_dialog(
            mutate(
                "\x1b[90mAuto mode: edits & safe commands auto-approved (shift+tab to cycle)\x1b[39m",
                "draft text",
            ),
            b"39|29|0\n",
        )
        is None
    )
    spoofed = f"{screen}\n{'─' * 100}\n>\n{'─' * 100}\n"
    assert quota_dialog(spoofed.encode(), b"39|29|0\n") is None


def test_dialog_closed_detail_on_submitted(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, _ = terminal

    def close_and_send(
        *_: object, claim: Callable[[], str | None], **_checks: object
    ) -> QuitOutcome:
        assert claim() is None
        return QuitOutcome(None, dialog_closed=True, escape_sent=True)

    monkeypatch.setattr(close, "request_quit", close_and_send)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("live", "live", "live"))
    result = close.shutdown(tmp_path, close.Action(attempt, "retire"), lambda: "lead", NATIVE_INPUT)
    assert (result.submission, result.exited) == ("submitted", False)
    assert result.detail.startswith("closed the quota dialog; the quit was sent")


def test_dialog_closed_detail_on_post_send_error(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, _ = terminal
    observed = [close.Processes("live", "live", "live")]
    leads = iter(["lead", "other"])

    def close_send_and_exit(
        *_: object, claim: Callable[[], str | None], **_checks: object
    ) -> QuitOutcome:
        assert claim() is None
        observed[0] = close.Processes("gone", "gone", "gone")
        return QuitOutcome(None, dialog_closed=True, escape_sent=True)

    monkeypatch.setattr(close, "request_quit", close_send_and_exit)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: observed[0])
    with pytest.raises(close.PostSendError) as exc_info:
        close.shutdown(tmp_path, close.Action(attempt, "retire"), lambda: next(leads), NATIVE_INPUT)
    assert exc_info.value.result.detail.startswith(
        "closed the quota dialog; the quit was sent and original terminal processes exited"
    )


def test_post_escape_uncertain_send_keeps_dialog_closed_detail(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, _ = terminal

    def lose_quit_after_dialog(
        *_: object, claim: Callable[[], str | None], **_checks: object
    ) -> QuitOutcome:
        assert claim() is None
        raise UncertainSend("reply lost", dialog_closed=True)

    monkeypatch.setattr(close, "request_quit", lose_quit_after_dialog)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("live", "live", "live"))
    result = close.shutdown(tmp_path, close.Action(attempt, "retire"), lambda: "lead", NATIVE_INPUT)
    assert (result.submission, result.exited) == ("submitting", False)
    assert result.detail.startswith("closed the quota dialog; a quit may already have been sent")


def test_post_escape_lead_verification_error_releases_claim(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, _ = terminal
    calls = 0

    def flaky_lead() -> str:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ValueError("bindings unreadable")
        return "lead"

    def post_escape_ready_check(
        *_: object,
        busy: Callable[[], str | None],
        claim: Callable[[], str | None],
    ) -> QuitOutcome:
        assert busy() is None
        assert claim() is None
        reason = busy()
        assert reason is not None
        return QuitOutcome(
            post_escape_reason(reason, dialog_closed=True),
            dialog_closed=True,
            escape_sent=True,
        )

    monkeypatch.setattr(close, "request_quit", post_escape_ready_check)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("live", "live", "live"))
    result = close.shutdown(tmp_path, close.Action(attempt, "retire"), flaky_lead, NATIVE_INPUT)
    assert (result.submission, result.exited) == ("pending", False)
    assert result.detail.startswith(
        "closed the quota dialog; the calling lead could not be verified"
    )


def test_claim_release_failure_after_escape_says_no_quit_sent(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, _ = terminal
    advance = close.Request.advance

    def refuse_after_escape(
        *_: object, claim: Callable[[], str | None], **_checks: object
    ) -> QuitOutcome:
        assert claim() is None
        return QuitOutcome(
            "closed the quota dialog; holds a draft", dialog_closed=True, escape_sent=True
        )

    def fail_release(
        request: close.Request, before: close.Submission, after: close.Submission, timeout: float
    ) -> bool:
        if after == "pending":
            raise OSError("store locked")
        return advance(request, before, after, timeout)

    monkeypatch.setattr(close, "request_quit", refuse_after_escape)
    monkeypatch.setattr(close.Request, "advance", fail_release)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("live", "live", "live"))
    result = close.shutdown(tmp_path, close.Action(attempt, "retire"), lambda: "lead", NATIVE_INPUT)
    assert result.submission == "submitting"
    assert "No Ctrl-D was sent" in result.detail
    assert "No input was sent" not in result.detail


def test_post_escape_reason_replaces_no_input_sent() -> None:
    replaced = post_escape_reason(OWNERSHIP_REASONS["mismatch"], dialog_closed=True)
    assert replaced.startswith("closed the quota dialog; ")
    assert "; no Ctrl-D sent;" in replaced
    assert "; no input sent;" not in replaced
    without_close = post_escape_reason(OWNERSHIP_REASONS["mismatch"], dialog_closed=False)
    assert "; no Ctrl-D sent;" in without_close
    assert not without_close.startswith("closed the quota dialog")
    after_first = post_send_refusal(
        OWNERSHIP_REASONS["mismatch"], SendState(dialog_closed=True, exit_started=True)
    )
    assert after_first.startswith("closed the quota dialog; first Ctrl-D was sent")
    assert "; no second Ctrl-D sent;" in after_first
    assert "; no Ctrl-D sent;" not in after_first
    assert "; no input sent;" not in after_first


def test_refusal_after_first_ctrl_d_keeps_submitting(
    tmp_path: Path, terminal: tuple[str, TerminalWitness], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, _ = terminal

    def fail_second_ctrl_d(
        *_: object, claim: Callable[[], str | None], **_checks: object
    ) -> QuitOutcome:
        assert claim() is None
        return QuitOutcome(
            "first Ctrl-D was sent, then refused before the second Ctrl-D: a client is attached",
            dialog_closed=False,
            escape_sent=False,
            exit_started=True,
        )

    monkeypatch.setattr(close, "request_quit", fail_second_ctrl_d)
    monkeypatch.setattr(close, "EXIT_SECONDS", 0)
    monkeypatch.setattr(close, "observe", lambda _: close.Processes("live", "live", "live"))
    result = close.shutdown(tmp_path, close.Action(attempt, "retire"), lambda: "lead", NATIVE_INPUT)
    assert (result.submission, result.exited) == ("submitting", False)
    assert "first Ctrl-D was sent" in result.detail


def test_control_send_rejects_eagain_as_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    r_fd, w_fd = os.pipe()
    try:
        os.set_blocking(w_fd, False)
        control = Control.__new__(Control)
        control.input = w_fd
        control.output = r_fd
        control.deadline = time.monotonic() + 5
        control.buffer = b""

        def raise_eagain(_fd: int, _data: bytes) -> int:
            raise BlockingIOError(errno.EAGAIN, "temporarily unavailable")

        monkeypatch.setattr(os, "write", raise_eagain)
        with pytest.raises(Refused, match="could not be verified"):
            control.send("display-message -p ok")
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_control_send_partial_write_stays_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    r_fd, w_fd = os.pipe()
    try:
        os.set_blocking(w_fd, False)
        control = Control.__new__(Control)
        control.input = w_fd
        control.output = r_fd
        control.deadline = time.monotonic() + 5
        control.buffer = b""
        monkeypatch.setattr(os, "write", lambda _fd, _data: 3)
        with pytest.raises(OSError, match="partial private terminal control write"):
            control.send("display-message -p ok")
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_prompt_row_rejects_keyboard_selection_below_box_and_prompt_line_compares_bytes() -> None:
    rule = "─" * 100
    prefix = "\n" * 15
    hint = f"{prefix}{rule}\n\x1b[94m>\x1b[39m \x1b[90mAuto mode\x1b[39m\n{rule}\nSTATUS\n".encode()
    grey_draft = (
        f"{prefix}{rule}\n\x1b[94m>\x1b[39m \x1b[90mpending draft text\x1b[39m\n{rule}\nSTATUS\n"
    ).encode()
    switch_model = (
        f"{prefix}{rule}\n\x1b[94m>\x1b[39m \x1b[90mAuto mode\x1b[39m\n{rule}\n"
        "Switch Model\nKeyboard: ↑/↓ Navigate  enter Select  esc Go Back\n"
    ).encode()
    assert prompt_row(hint, b"2|16|1\n") == 16
    assert prompt_row(switch_model, b"2|16|1\n") is None
    assert quota_dialog(switch_model, b"2|16|1\n") is None
    assert prompt_line(hint, 16) != prompt_line(grey_draft, 16)


def test_guard_hidden_cursor_and_mutual_exclusion(terminal: tuple[str, TerminalWitness]) -> None:
    _, witness = terminal
    expr = guard(witness, attached=1, cursor=(39, 29, 0))
    assert "#{==:#{cursor_flag},0}" in expr
    assert "#{==:#{cursor_x},39}" in expr
    assert "#{==:#{cursor_y},29}" in expr
    with pytest.raises(ValueError, match="either row or cursor"):
        guard(witness, attached=1, row=1, cursor=(39, 29, 0))
