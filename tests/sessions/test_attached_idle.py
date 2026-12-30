import json
import os
import pty
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold.commands import clock_jobs as _clock_jobs
from slimemold.commands import common as _common
from slimemold.diagnostics import alerts as diag_alerts
from slimemold.diagnostics import digest as diag_digest
from slimemold.runtime import bindings as rt_bindings
from slimemold.runtime import self_exit, store
from slimemold.runtime.events import ATTACHED_IDLE, Sink
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process, processes
from slimemold.runtime.store import Entry, Page, Problem, Record
from slimemold.sessions import (
    attached_idle,
    attached_records,
    fork_start,
    recorded_sessions,
    side_records,
)
from slimemold.sessions.attached_idle import (
    Clock,
    EntryState,
    Settings,
    Snapshot,
    VerifiedCandidate,
    assess_candidate,
    digest_notices,
    empty_prompt_cursor,
    format_event_line,
    load_ledger,
    load_settings,
    reopen_command,
    save_ledger,
    send_normal_exit,
    tick_attached_idle,
    typed_command_cursor,
)
from slimemold.sessions.attached_records import AttachedRecord, PaneProof
from slimemold.sessions.fork_pane import ForkRecord, PaneStart
from slimemold.sessions.fork_start import ForkPane, Server
from slimemold.sessions.private_terminal import socket_id
from slimemold.sessions.terminal import Binding, Target

TMUX = shutil.which("tmux")
BASE_TIME = int(datetime(2026, 6, 10, 12, 0, tzinfo=UTC).timestamp())
SID_1 = "cccccccc-0000-4000-8000-000000000001"
SID_2 = "cccccccc-0000-4000-8000-000000000002"
SID_3 = "cccccccc-0000-4000-8000-000000000003"
SID_4 = "cccccccc-0000-4000-8000-000000000004"
SID_5 = "cccccccc-0000-4000-8000-000000000005"
SID_6 = "cccccccc-0000-4000-8000-000000000006"
SID_AGENT = "cccccccc-0000-4000-8000-000000000099"


class FakeClock:
    def __init__(self, start_now: float = float(BASE_TIME), start_mono: float = 1000.0) -> None:
        self.current_now = start_now
        self.current_mono = start_mono
        self.slept: list[float] = []

    def now(self) -> float:
        return self.current_now

    def monotonic(self) -> float:
        return self.current_mono

    def sleep(self, seconds: float) -> None:
        step = max(seconds, 0.001)
        self.slept.append(seconds)
        self.current_mono += step
        self.current_now += step

    def clock(self) -> Clock:
        return Clock(self.now, self.monotonic, self.sleep)


class ListSink(Sink):
    def __init__(self) -> None:
        self.items: list[dict[str, object]] = []

    def write(self, body: Mapping[str, object], trigger: str | None = None) -> None:
        self.items.append(dict(body))


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hls_row(  # noqa: PLR0913
    *,
    harness: str = "claude",
    sid: str = SID_1,
    pid: int = 5001,
    started_at: int = BASE_TIME - 30 * 3600,
    phase: str = "idle",
    running: bool = True,
    last_prompt_at: object = _iso(BASE_TIME - 25 * 3600),
    include_last_prompt: bool = True,
    awaiting_user: object = None,
    turns: int = 2,
    subagents: int = 0,
    tool: object = None,
    pane: str = "%1",
    socket_path: str = "/srv/tmux.sock",
    host: str | None = None,
) -> dict[str, object]:
    local_host = socket.gethostname() if host is None else host
    row: dict[str, object] = {
        "protocol": 1,
        "agent": harness,
        "remoteHost": None,
        "session": {"id": sid},
        "process": {"pid": pid, "startedAt": _iso(started_at), "host": local_host},
        "phase": phase,
        "running": running,
        "tmux": {"pane": pane, "socket": socket_path},
        "activity": {"turns": turns, "subagents": subagents, "tool": tool},
    }
    if include_last_prompt:
        row["lastPromptAt"] = last_prompt_at
    if awaiting_user is not None:
        row["awaitingUser"] = awaiting_user
    return row


def _record(  # noqa: PLR0913
    *,
    record_id: str | None = None,
    kind: attached_records.AttachedKind = "side",
    agent: str = "lead-a",
    name: str = "unrelated-label",
    harness: str = "claude",
    session_id: str | None = SID_1,
    home: str | None = "/homes/claude",
    started_at: int = BASE_TIME - 30 * 3600,
    socket_path: str = "/srv/tmux.sock",
    socket_file: tuple[int, int] = (1, 2),
    server_identity: str = "42 1700000000",
    mark: str | None = None,
    process: Generation | None = None,
) -> AttachedRecord:
    rid = record_id or uuid4().hex
    proof = PaneProof(socket_path, socket_file, server_identity, mark or rid)
    return AttachedRecord(
        record_id=rid,
        kind=kind,
        agent=agent,
        name=name,
        harness=harness,
        session_id=session_id,
        home=home,
        started_at=started_at,
        pane=proof,
        process=process,
        ended_at=None,
    )


def _proc_table(
    *,
    root_pid: int = 5000,
    harness_pid: int = 5001,
    harness_name: str = "claude",
    started_at: int = BASE_TIME - 30 * 3600,
) -> dict[int, Process]:
    start_dt = datetime.fromtimestamp(started_at, tz=UTC)
    me = os.getpid()
    return {
        1: Process(0, start_dt, "/sbin/launchd"),
        me: Process(1, start_dt, "/usr/bin/python3"),
        root_pid: Process(1, start_dt, "/bin/sh"),
        harness_pid: Process(root_pid, start_dt, f"/opt/bin/{harness_name}"),
    }


def _dummy_client(
    _sock: Path, _argv: tuple[str, ...], _dl: float
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess((), 0, b"", b"")


def _fake_server(
    monkeypatch: pytest.MonkeyPatch,
    proof: PaneProof,
    panes: list[ForkPane],
) -> None:
    stub = Server(Path(proof.socket), proof.socket_file, proof.server, _dummy_client)
    monkeypatch.setattr(attached_idle, "_running_server", lambda *_a, **_k: stub)
    monkeypatch.setattr(
        attached_idle,
        "_marked_panes",
        lambda _srv, mark, *_a, **_k: panes if mark == proof.mark else [],
    )


def test_load_settings_missing_valid_and_invalid(tmp_path: Path) -> None:
    path = tmp_path / attached_idle.CONFIG
    assert load_settings(path) is None
    path.write_text("idle_hours = 24\n")
    settings = load_settings(path)
    assert settings == Settings(24)
    assert settings.idle_seconds == 86400.0
    for bad in (
        "",
        "idle_hours = 0\n",
        "idle_hours = -5\n",
        "idle_hours = true\n",
        'idle_hours = "24"\n',
        "idle_hours = 24\nextra = 1\n",
        "idle_hours = [\n",
    ):
        path.write_text(bad)
        with pytest.raises(ValueError, match=r"attached-idle\.toml"):
            load_settings(path)


def test_reopen_command_per_harness_and_home() -> None:
    assert reopen_command("claude", SID_1, None) == f"claude --resume {SID_1}"
    assert reopen_command("codex", SID_1, None) == f"codex resume {SID_1}"
    assert reopen_command("pi", SID_1, None) == f"pi --session {SID_1}"
    assert (
        reopen_command("claude", SID_1, "/homes/my claude")
        == f"env 'CLAUDE_CONFIG_DIR=/homes/my claude' claude --resume {SID_1}"
    )
    assert (
        reopen_command("codex", SID_1, "/homes/codex")
        == f"env CODEX_HOME=/homes/codex codex resume {SID_1}"
    )
    assert (
        reopen_command("pi", SID_1, "/homes/pi/agent")
        == f"env PI_CODING_AGENT_DIR=/homes/pi/agent pi --session {SID_1}"
    )
    with pytest.raises(ValueError, match="unsupported harness"):
        reopen_command("antigravity", SID_1, None)


def test_ledger_round_trip_and_corruption(tmp_path: Path) -> None:
    path = tmp_path / attached_idle.LEDGER
    assert load_ledger(path) == {}
    save_ledger(
        path,
        {
            "a": EntryState(tries=2, reported_stuck=False, reported_unclear=None),
            "b": EntryState(tries=0, reported_stuck=False, reported_unclear="no lastPromptAt"),
            "empty": EntryState(),
        },
    )
    assert load_ledger(path) == {
        "a": EntryState(tries=2, reported_stuck=False, reported_unclear=None),
        "b": EntryState(tries=0, reported_stuck=False, reported_unclear="no lastPromptAt"),
    }
    for bad in (b"{}", b'{"schema_version": 2, "entries": {}}', b"[]", b"{bad"):
        path.write_bytes(bad)
        with pytest.raises(ValueError):
            load_ledger(path)


REAL_SCREEN_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "attached_idle_screens"
REAL_SCREEN_CASES = (
    ("claude", "claude-own"),
    ("claude", "claude-titled"),
    ("codex", "codex-more-rows"),
    ("codex", "codex-status-suffix"),
    ("pi", "pi-titled"),
)


@pytest.mark.parametrize(("harness", "fixture_name"), REAL_SCREEN_CASES)
def test_real_layout_fixtures_accepted_and_drafts_in_box_refused(
    harness: str, fixture_name: str
) -> None:
    screen = (REAL_SCREEN_DIR / f"{fixture_name}.screen").read_bytes()
    cursor = (REAL_SCREEN_DIR / f"{fixture_name}.cursor").read_bytes()
    col, row, _flag = (int(part) for part in cursor.decode().strip().split("|"))
    assert empty_prompt_cursor(harness, screen, cursor) == (col, row)

    # Draft on the input row of each real layout is refused.
    lines = screen.decode("utf-8").splitlines()
    single_draft = list(lines)
    if harness == "pi":
        single_draft[row] = "\x1b[7md\x1b[0mraft text"
    else:
        marker = "\u276f" if harness == "claude" else "\u203a"
        single_draft[row] = f"{marker} draft text"
    assert empty_prompt_cursor(harness, ("\n".join(single_draft) + "\n").encode(), cursor) is None

    # Multi-line draft with empty first line inside the box is refused.
    multi_draft = [*lines[: row + 1], "", "  draft continuation", *lines[row + 1 :]]
    assert empty_prompt_cursor(harness, ("\n".join(multi_draft) + "\n").encode(), cursor) is None

    # Hidden cursor on Claude Code and Codex is refused even on a real free box.
    if harness in ("claude", "codex"):
        hidden = f"{col}|{row}|0\n".encode()
        assert empty_prompt_cursor(harness, screen, hidden) is None


def test_reviewer_dialog_refused_before_and_after_typing() -> None:
    rule = "─" * 40
    # Reviewer finding: 4 rows below box with one known status phrase and a dialog choice,
    # both with hidden cursor (flag=0) and visible cursor (flag=1).
    dialog_empty = (
        f"{rule}\n\u276f \n{rule}\n  ? for shortcuts\nChoose option:\n\u276f Yes\nNo\n"
    ).encode()
    dialog_typed = (
        f"{rule}\n\u276f /exit\n{rule}\n  ? for shortcuts\nChoose option:\n\u276f Yes\nNo\n"
    ).encode()
    assert empty_prompt_cursor("claude", dialog_empty, b"2|1|0\n") is None
    assert empty_prompt_cursor("claude", dialog_empty, b"2|1|1\n") is None
    assert typed_command_cursor("claude", "/exit", dialog_typed, b"7|1|0\n") is None
    assert typed_command_cursor("claude", "/exit", dialog_typed, b"7|1|1\n") is None

    codex_dialog_empty = (
        f"{rule}\n\u203a \n{rule}\n  ? for shortcuts\nChoose option:\n\u203a Yes\nNo\n"
    ).encode()
    codex_dialog_typed = (
        f"{rule}\n\u203a /exit\n{rule}\n  ? for shortcuts\nChoose option:\n\u203a Yes\nNo\n"
    ).encode()
    assert empty_prompt_cursor("codex", codex_dialog_empty, b"2|1|0\n") is None
    assert empty_prompt_cursor("codex", codex_dialog_empty, b"2|1|1\n") is None
    assert typed_command_cursor("codex", "/exit", codex_dialog_typed, b"7|1|0\n") is None
    assert typed_command_cursor("codex", "/exit", codex_dialog_typed, b"7|1|1\n") is None


def test_empty_prompt_cursor_codex_full_input_area() -> None:
    rule = "─" * 80
    titled = f"{'─' * 69} side-one ─"
    for valid in (
        (
            f"{rule}\n"
            "\x1b[1m\x1b[39m\u203a\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n"
            f"{rule}\n"
            "  ? for shortcuts\n"
        ).encode(),
        (
            f"{titled}\n"
            "\u203a \x1b[2mAsk a follow-up question\x1b[0m\n"
            f"{rule}\n"
            "  custom status line\n"
        ).encode(),
        (f"{rule}\n\u203a \n{rule}\n  status\n\n  \u2502 Fork of id\n  footer\n").encode(),
    ):
        assert empty_prompt_cursor("codex", valid, b"2|1|1\n") == (2, 1), valid
    rejected = (
        # Single-line draft
        f"{rule}\n\u203a delete tables\n{rule}\n  ? for shortcuts\n".encode(),
        # Arbitrary dim/grey text that is NOT a known Codex placeholder hint
        f"{rule}\n\u203a \x1b[90mmemo\x1b[0m\n{rule}\n  Context 1% used\n".encode(),
        f"{rule}\n\u203a \x1b[2mdraft\x1b[0m\n{rule}\n  Context 1% used\n".encode(),
        f"{rule}\n\u203a \x1b[2mAsk Codex to do anything\x1b[0m extra\n{rule}\n  ? for shortcuts\n".encode(),
        f"{rule}\n\u203a Ask Codex to do anything\n{rule}\n  ? for shortcuts\n".encode(),
        # Empty first line + blank continuation + draft
        f"{rule}\n\u203a \n\n  draft\n{rule}\n  ? for shortcuts\n".encode(),
        # Fake closing rule inside multi-line draft
        f"{rule}\n\u203a \n{rule}\n  draft\n{rule}\n  ? for shortcuts\n".encode(),
        # Borderless screens (including legacy unboxed drafts/prose)
        b"header\n\xe2\x80\xba \n\n  draft\n\ngpt-6 high \xc2\xb7 95% context left\n",
        b"header\n\xe2\x80\xba \n  still some context left here\n",
        b"header\n\xe2\x80\xba \n  second line of draft\n",
        # Cut screen (no bottom border or no rows below box)
        f"{rule}\n\u203a \n".encode(),
        f"{rule}\n\u203a \n{rule}\n".encode(),
        # Too many rows below the box (> 6, blank ones included)
        f"{rule}\n\u203a \n{rule}\n  status\n\n\n\n\n\n\n".encode(),
        # Dialog/selection below the box
        f"{rule}\n\u203a \n{rule}\n  1. Review hooks\n  2. Trust all\n".encode(),
        f"{rule}\n\u203a \n{rule}\n  enter confirm \u00b7 esc close\n".encode(),
        # Titled top border with mismatched width
        f"{'─' * 50} side-one ─\n\u203a \n{rule}\n  ? for shortcuts\n".encode(),
    )
    for screen in rejected:
        assert empty_prompt_cursor("codex", screen, b"2|1|1\n") is None, screen


def test_empty_prompt_cursor_claude_full_input_area() -> None:
    rule = "─" * 32
    claude_ready = (
        " ▐▛███▛█   Claude Code v2.1.325\n"
        f"{rule}\n"
        '\u276f\u00a0\x1b[2mTry "fix lint errors"\x1b[22m\n'
        f"{rule}\n"
        "  \u23f8 manual mode on \u00b7 ? for shortcuts \u00b7 \u2190 for agents\n"
    ).encode()
    assert empty_prompt_cursor("claude", claude_ready, b"2|2|1\n") == (2, 2)
    assert empty_prompt_cursor("claude", claude_ready, b"2|2|0\n") is None
    # Claude Code next-prompt suggestion: any all-dim (SGR 2) text behind marker at col 2 is accepted.
    claude_suggestion = (
        f"{rule}\n"
        "\x1b[39m\u276f \x1b[2mRun the tests and summarize the diff\x1b[0m\n"
        f"{rule}\n"
        "  \u23f8 manual mode on \u00b7 ? for shortcuts\n"
    ).encode()
    assert empty_prompt_cursor("claude", claude_suggestion, b"2|1|1\n") == (2, 1)
    assert empty_prompt_cursor("claude", claude_suggestion, b"5|1|1\n") is None
    assert empty_prompt_cursor("claude", claude_suggestion, b"2|1|0\n") is None
    rejected = (
        # Single-line draft (undimmed suggestion text)
        f"{rule}\n\u276f delete tables\n{rule}\n  ? for shortcuts\n",
        f"{rule}\n\x1b[39m\u276f Run the tests and summarize the diff\n{rule}\n  ? for shortcuts\n",
        f'{rule}\n\u276f Try "fix lint errors"\n{rule}\n  ? for shortcuts\n',
        # Grey (SGR 90, 38;5, 38;2) does NOT count as dim for Claude Code
        f"{rule}\n\u276f \x1b[90mRun the tests and summarize the diff\x1b[0m\n{rule}\n  ? for shortcuts\n",
        f"{rule}\n\u276f \x1b[38;5;244mRun the tests and summarize the diff\x1b[0m\n{rule}\n  ? for shortcuts\n",
        f"{rule}\n\u276f \x1b[38;2;128;128;128mRun the tests and summarize the diff\x1b[0m\n{rule}\n  ? for shortcuts\n",
        # Partly dim text (prefix or suffix undimmed) is refused
        f"{rule}\n\u276f \x1b[2mRun the \x1b[22mtests\n{rule}\n  ? for shortcuts\n",
        f"{rule}\n\u276f Run \x1b[2mthe tests\x1b[0m\n{rule}\n  ? for shortcuts\n",
        # Empty first line + blank continuation + draft
        f"{rule}\n\u276f \n\n  draft line\n{rule}\n  ? for shortcuts\n",
        # Fake closing rule typed inside a multi-line draft
        f"{rule}\n\u276f \n{rule}\n  draft after fake rule\n{rule}\n  ? for shortcuts\n",
        # Cut screen (missing closing rule or zero rows below closing rule)
        f"{rule}\n\u276f \n",
        f"{rule}\n\u276f \n{rule}\n",
        # Too many rows below the box (> 6, blank included)
        f"{rule}\n\u276f \n{rule}\n  status\n\n\n\n\n\n\n",
        # Ruled picker/filter dialog and selection dialog
        f"{rule}\n\u276f \x1b[2mType to filter...\x1b[22m\n{rule}\n  1. Session A\n  2. Session B\n  Esc to cancel\n",
        f"──── Select a model {'─' * 12}\n\u276f \n{rule}\n  ? for shortcuts\n",
        "Choose option:\n1. Yes\n2. No\n",
    )
    for screen in rejected:
        assert empty_prompt_cursor("claude", screen.encode(), b"2|1|1\n") is None, screen
    assert empty_prompt_cursor("claude", claude_ready, b"5|2|1\n") is None
    assert empty_prompt_cursor("claude", claude_ready, b"2|0|1\n") is None


def test_empty_prompt_cursor_pi_full_input_area() -> None:
    rule = "─" * 80
    pi_ready = (
        f"\x1b[2m{rule}\n"
        "\x1b[0;7m \x1b[0m\n"
        f"\x1b[2m{rule}\n"
        "/work/probe-pi (main)\x1b[0m\n"
        "\x1b[2m0.0%/1.0M (auto)            (openrouter) model-x • thinking off\n"
    ).encode()
    assert empty_prompt_cursor("pi", pi_ready, b"0|1|0\n") == (0, 1)
    assert empty_prompt_cursor("pi", pi_ready, b"2|1|1\n") == (2, 1)
    rejected = (
        # Single-line draft
        f"{rule}\n\x1b[0;7md\x1b[0melete tables\n{rule}\n/work/probe-pi\n0.0%/1.0M (auto)\n",
        # Empty first line + blank continuation + draft
        f"{rule}\n\x1b[0;7m \x1b[0m\n\n  draft line\n{rule}\n/work/probe-pi\n0.0%/1.0M (auto)\n",
        # Fake closing rule inside a multi-line draft (unscrolled and scrolled)
        f"{rule}\n\x1b[0;7m \x1b[0m\n{rule}\n  draft\n{rule}\n/work/probe-pi\n",
        f"{rule}\n\x1b[0;7m \x1b[0m\n{rule}\n  draft\n─── ↓ 2 more ───\n/work/probe-pi\n",
        # Cut screen (missing closing border or zero rows below)
        f"{rule}\n\x1b[0;7m \x1b[0m\n",
        f"{rule}\n\x1b[0;7m \x1b[0m\n{rule}\n",
        # Too many rows below the box (> 6)
        f"{rule}\n\x1b[0;7m \x1b[0m\n{rule}\nstatus\n\n\n\n\n\n\n",
        # Ruled picker dialog and Pi /settings dialog search input
        f"{rule}\n\x1b[0;7m \x1b[0m\n{rule}\n  Select an item:\n  1. Yes\n  2. No\n",
        f"{rule}\n\x1b[39m> \x1b[7m \x1b[0m\n{rule}\n/work/probe-pi\n",
    )
    for screen in rejected:
        assert empty_prompt_cursor("pi", screen.encode(), b"0|1|0\n") is None, screen
    assert empty_prompt_cursor("pi", pi_ready, b"5|1|0\n") is None
    assert empty_prompt_cursor("pi", pi_ready, b"0|0|0\n") is None


def test_typed_command_cursor_requires_exact_command_without_hint_stripping() -> None:
    rule = "─" * 40
    # Claude exact /exit (custom status line and sole /exit completion)
    assert typed_command_cursor(
        "claude",
        "/exit",
        f"{rule}\n\u276f /exit\n{rule}\n  custom status\n".encode(),
        b"7|1|1\n",
    ) == (7, 1)
    assert typed_command_cursor(
        "claude",
        "/exit",
        f"{rule}\n\u276f /exit\n{rule}\n  /exit   Exit the REPL\n".encode(),
        b"7|1|1\n",
    ) == (7, 1)
    # Codex exact /exit (bordered v0.179.0 with completion above top border)
    assert typed_command_cursor(
        "codex",
        "/exit",
        (
            "\x1b[1;7m\u203a /exit  \x1b[0;7mexit Codex\x1b[1m\n"
            f"{rule}\n"
            "\x1b[1m\x1b[39m\u203a\x1b[0m /exit\n"
            f"{rule}\n"
            "  custom status line\n"
        ).encode(),
        b"7|2|1\n",
    ) == (7, 2)
    # Hidden cursor MUST be refused!
    assert (
        typed_command_cursor(
            "codex",
            "/exit",
            f"{rule}\n\u203a /exit\n{rule}\n  custom status\n".encode(),
            b"7|1|0\n",
        )
        is None
    )
    # Dim or grey suffix MUST NOT be stripped!
    assert (
        typed_command_cursor(
            "codex",
            "/exit",
            f"{rule}\n\u203a /exit\x1b[90m extra\x1b[0m\n{rule}\n  custom status\n".encode(),
            b"7|1|1\n",
        )
        is None
    )
    assert (
        typed_command_cursor(
            "claude",
            "/exit",
            f"{rule}\n\u276f /exit\x1b[2m suffix\x1b[22m\n{rule}\n  ? for shortcuts\n".encode(),
            b"7|1|1\n",
        )
        is None
    )
    # Wrong cursor_x, multi-line draft, dialog, or multi-item menu are all rejected!
    assert (
        typed_command_cursor(
            "codex",
            "/exit",
            f"{rule}\n\u203a /exit\n{rule}\n  custom status\n".encode(),
            b"6|1|1\n",
        )
        is None
    )
    assert (
        typed_command_cursor(
            "codex",
            "/exit",
            f"{rule}\n\u203a /exit\n\n  draft\n{rule}\n  custom status\n".encode(),
            b"7|1|1\n",
        )
        is None
    )
    assert (
        typed_command_cursor(
            "claude",
            "/exit",
            f"{rule}\n\u276f /exit\n{rule}\n  /exit   Exit the REPL\n  /export Export\n".encode(),
            b"7|1|1\n",
        )
        is None
    )


@pytest.mark.parametrize(
    ("mutator", "expected_verdict", "fragment"),
    [
        ({}, "due", "idle past 24h (lastPromptAt)"),
        ({"lastPromptAt": _iso(BASE_TIME - 23 * 3600)}, "protected", "within the idle limit"),
        ({"phase": "working"}, "protected", "phase is working"),
        ({"phase": "permission"}, "protected", "phase is permission"),
        ({"phase": "compacting"}, "protected", "phase is compacting"),
        ({"phase": "unknown"}, "unclear", "phase is unknown"),
        ({"awaitingUser": True}, "protected", "waiting for a user answer"),
        ({"awaitingUser": "yes"}, "unclear", "awaitingUser"),
        ({"activity": {"turns": 2, "subagents": 1, "tool": None}}, "protected", "background tasks"),
        (
            {"activity": {"turns": 2, "subagents": 0, "tool": "Bash"}},
            "protected",
            "active tool Bash",
        ),
        # HooklineSinker PR #59 backgroundTasks / scheduledWakeups: 0 or absent -> due; >0 or invalid -> unclear.
        (
            {
                "activity": {
                    "turns": 2,
                    "subagents": 0,
                    "tool": None,
                    "backgroundTasks": 0,
                    "scheduledWakeups": 0,
                }
            },
            "due",
            "idle past 24h (lastPromptAt)",
        ),
        (
            {"activity": {"turns": 2, "subagents": 0, "tool": None, "backgroundTasks": 2}},
            "unclear",
            "session has background tasks in progress",
        ),
        (
            {"activity": {"turns": 2, "subagents": 0, "tool": None, "scheduledWakeups": 1}},
            "unclear",
            "session has scheduled wakeups in progress",
        ),
        (
            {
                "activity": {
                    "turns": 2,
                    "subagents": 0,
                    "tool": None,
                    "backgroundTasks": 1,
                    "scheduledWakeups": 2,
                }
            },
            "unclear",
            "session has background tasks and scheduled wakeups in progress",
        ),
        (
            {"activity": {"turns": 2, "subagents": 0, "tool": None, "backgroundTasks": -1}},
            "unclear",
            "backgroundTasks count is invalid",
        ),
        (
            {"activity": {"turns": 2, "subagents": 0, "tool": None, "backgroundTasks": True}},
            "unclear",
            "backgroundTasks count is invalid",
        ),
        (
            {"activity": {"turns": 2, "subagents": 0, "tool": None, "scheduledWakeups": "1"}},
            "unclear",
            "scheduledWakeups count is invalid",
        ),
        (
            {"activity": {"turns": 2, "subagents": 0, "tool": None, "scheduledWakeups": None}},
            "unclear",
            "scheduledWakeups count is invalid",
        ),
        (
            {
                "lastPromptAt": _iso(BASE_TIME - 2 * 3600),
                "activity": {"turns": 2, "subagents": 0, "tool": None, "backgroundTasks": 2},
            },
            "protected",
            "within the idle limit",
        ),
        ({"__drop__": "lastPromptAt"}, "unclear", "did not report lastPromptAt"),
        # HooklineSinker PR #58 wire shape: omitted lastPromptAt even with turns == 0 is unclear!
        (
            {"__drop__": "lastPromptAt", "activity": {"turns": 0, "subagents": 0, "tool": None}},
            "unclear",
            "did not report lastPromptAt",
        ),
        (
            {"lastPromptAt": None, "activity": {"turns": 0, "subagents": 0, "tool": None}},
            "due",
            "no-prompt-start",
        ),
        (
            {"lastPromptAt": None, "activity": {"turns": 1, "subagents": 0, "tool": None}},
            "unclear",
            "without zero-turn proof",
        ),
        ({"lastPromptAt": "not-a-date"}, "unclear", "not valid RFC 3339"),
        ({"lastPromptAt": "2026-06-01T12:00:00"}, "unclear", "no timezone"),
        ({"lastPromptAt": _iso(BASE_TIME + 3600)}, "unclear", "out of range"),
    ],
)
def test_assess_candidate_verdicts(
    monkeypatch: pytest.MonkeyPatch,
    mutator: dict[str, object],
    expected_verdict: str,
    fragment: str,
) -> None:
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    pane = ForkPane("%1", 5000, rec.name)
    _fake_server(monkeypatch, rec.pane, [pane])
    row = _hls_row(started_at=started)
    for key, value in mutator.items():
        if key == "__drop__" and isinstance(value, str):
            row.pop(value, None)
        else:
            row[key] = value
    snapshot = Snapshot(_proc_table(started_at=started), {("claude", SID_1): [row]}, {})
    result = assess_candidate(rec, {}, snapshot, Settings(24), float(BASE_TIME))
    assert result.verdict == expected_verdict
    assert fragment in result.reason


def test_startup_grace_protects_newly_started_session_without_unclear_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = BASE_TIME - 30  # Within 120s STARTUP_GRACE; HLS has not reported yet.
    rec = _record(started_at=started, process=None)
    assert rec.pane is not None
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])
    snapshot = Snapshot(_proc_table(started_at=started), {}, {})
    result = assess_candidate(rec, {}, snapshot, Settings(24), float(BASE_TIME))
    assert result.verdict == "protected"
    assert "still starting" in result.reason


def test_assess_candidate_zero_prompt_within_limit_is_protected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = BASE_TIME - 10 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])
    row = _hls_row(started_at=started, last_prompt_at=None, turns=0)
    snapshot = Snapshot(_proc_table(started_at=started), {("claude", SID_1): [row]}, {})
    result = assess_candidate(rec, {}, snapshot, Settings(24), float(BASE_TIME))
    assert result.verdict == "protected"


@pytest.mark.parametrize("overlap", ["session", "owner", "ancestor", "pane"])
def test_assess_candidate_protects_bellhop_binding_overlap(
    monkeypatch: pytest.MonkeyPatch, overlap: str
) -> None:
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    pane = ForkPane("%1", 5000, rec.name)
    _fake_server(monkeypatch, rec.pane, [pane])
    row = _hls_row(started_at=started)
    if overlap == "session":
        binding = Binding("claude", SID_1, None, 9999, None)
    elif overlap == "owner":
        binding = Binding("claude", SID_AGENT, None, 5001, None)
    elif overlap == "ancestor":
        binding = Binding("claude", SID_AGENT, None, 5000, None)
    else:
        binding = Binding("claude", SID_AGENT, Target(rec.pane.socket, "lead-a", "%1"), 9999, None)
    snapshot = Snapshot(
        _proc_table(started_at=started),
        {("claude", SID_1): [row]},
        {"lead-a": binding},
    )
    result = assess_candidate(rec, {}, snapshot, Settings(24), float(BASE_TIME))
    assert result.verdict == "protected"
    assert "Bellhop" in result.reason


def test_load_bindings_safe_includes_starting_state_from_sqlite(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path)}
    db_path = rt_bindings.binding_store(env)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '4')")
        conn.execute(
            "CREATE TABLE bindings ("
            "agent TEXT, harness TEXT, session_id TEXT, tmux_target TEXT, "
            "pid INTEGER, app_server_pid INTEGER, state TEXT, process_started_at TEXT)"
        )
        conn.execute(
            "INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "lead-a",
                "claude",
                SID_AGENT,
                "/srv/tmux.sock:lead-a:%1",
                5001,
                None,
                "starting",
                _iso(BASE_TIME),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    db_path.chmod(0o600)
    loaded = attached_idle._load_bindings_safe(env)
    assert "lead-a" in loaded
    assert loaded["lead-a"].owner == 5001


def test_tick_off_when_config_missing(tmp_path: Path) -> None:
    sink = ListSink()
    called = False

    def boom() -> Mapping[int, Process]:
        nonlocal called
        called = True
        raise AssertionError("should not inspect processes when config is absent")

    tick_attached_idle(
        tmp_path / "cfg",
        tmp_path / "clock",
        {},
        apply=True,
        sink=sink,
        processes_loader=boom,
    )
    assert not called
    assert sink.items == []


def test_tick_retries_three_times_reports_stuck_once_and_resets_on_new_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    pane = ForkPane("%1", 5000, rec.name)
    _fake_server(monkeypatch, rec.pane, [pane])

    exits_sent: list[str] = []

    def fake_send(
        cand: VerifiedCandidate, *_extra: object
    ) -> tuple[attached_idle.ExitOutcome, str]:
        exits_sent.append(cand.session_id)
        return "requested", "requested"

    monkeypatch.setattr(attached_idle, "send_normal_exit", fake_send)

    prompt_ts = BASE_TIME - 25 * 3600
    fake_clock = FakeClock()

    def run_once() -> list[dict[str, object]]:
        sink = ListSink()
        row = _hls_row(started_at=started, last_prompt_at=_iso(prompt_ts))
        tick_attached_idle(
            cfg,
            clock_dir,
            {},
            apply=True,
            sink=sink,
            timer=fake_clock.clock(),
            reporter=lambda: ({("claude", SID_1): [row]}, [], True),
            bindings_loader=dict,
            processes_loader=lambda: _proc_table(started_at=started),
        )
        return sink.items

    first = run_once()
    assert [e["status"] for e in first] == ["still-open"] and first[0]["tries"] == 1
    second = run_once()
    assert [e["status"] for e in second] == ["still-open"] and second[0]["tries"] == 2
    third = run_once()
    assert [e["status"] for e in third] == ["stuck"] and third[0]["tries"] == 3
    assert run_once() == []
    assert len(exits_sent) == 3

    prompt_ts = int(fake_clock.now()) - 60
    assert run_once() == []
    assert load_ledger(clock_dir / attached_idle.LEDGER) == {}

    fake_clock.current_now += 25 * 3600
    fifth = run_once()
    assert [e["status"] for e in fifth] == ["still-open"] and fifth[0]["tries"] == 1
    assert len(exits_sent) == 4


def test_pane_already_gone_before_send_exit_does_not_record_failed_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    save_ledger(clock_dir / attached_idle.LEDGER, {rec.record_id: EntryState(tries=2)})
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])
    monkeypatch.setattr(
        attached_idle, "send_normal_exit", lambda *_a: ("gone", "pane already exited")
    )

    sink = ListSink()
    row = _hls_row(started_at=started)
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert sink.items == []
    assert load_ledger(clock_dir / attached_idle.LEDGER) == {}


def test_tmux_timeout_uses_stable_reason_and_deduplicates_across_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    started = BASE_TIME - 30 * 3600
    rec = _record(started_at=started, process=Generation(5001, started))
    attached_records.write_record(clock_dir, rec)

    # Simulate microsecond-varying TimeoutExpired float values on consecutive ticks.
    timeouts = iter([3.999812, 3.999741])

    def hung_server(*_args: object, **_kwargs: object) -> Server | None:
        raise subprocess.TimeoutExpired(["tmux"], next(timeouts))

    monkeypatch.setattr(attached_idle, "_running_server", hung_server)
    fake_clock = FakeClock()

    first_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=first_sink,
        timer=fake_clock.clock(),
        reporter=lambda: ({}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert len(first_sink.items) == 1
    assert first_sink.items[0]["status"] == "unclear"
    assert first_sink.items[0]["reason"] == "tmux server check timed out"

    second_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=second_sink,
        timer=fake_clock.clock(),
        reporter=lambda: ({}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert second_sink.items == []


def test_corrupt_ledger_busy_lock_and_transient_scan_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    rec = _record(started_at=BASE_TIME - 30 * 3600)
    attached_records.write_record(clock_dir, rec)

    # 1. Corrupt ledger emits ledger-unreadable and preserves file untouched.
    ledger_path = clock_dir / attached_idle.LEDGER
    ledger_path.write_bytes(b"{corrupt")
    ledger_path.chmod(0o600)
    sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({}, [], True),
        bindings_loader=dict,
        processes_loader=_proc_table,
    )
    assert [e["status"] for e in sink.items] == ["ledger-unreadable"]
    assert ledger_path.read_bytes() == b"{corrupt"
    line = format_event_line(sink.items[0])
    assert line is not None and "unreadable" in line

    # 2. Busy lock skips cleanly without raising.
    save_ledger(ledger_path, {"keep-me": EntryState(tries=2)})
    busy_sink = ListSink()
    with attached_idle._ledger_lock(clock_dir, wait=1.0):
        tick_attached_idle(
            cfg,
            clock_dir,
            {},
            apply=True,
            sink=busy_sink,
            timer=FakeClock().clock(),
            reporter=lambda: ({}, [], True),
            bindings_loader=dict,
            processes_loader=_proc_table,
        )
    assert [e["status"] for e in busy_sink.items] == ["busy-lock"]

    # 3. Transient directory scan error preserves existing ledger entries instead of pruning them.
    monkeypatch.setattr(attached_idle, "_open_candidates", lambda *_a, **_k: ([], True))
    err_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=err_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({}, [], True),
        bindings_loader=dict,
        processes_loader=_proc_table,
    )
    assert load_ledger(ledger_path) == {"keep-me": EntryState(tries=2)}


def test_persist_ended_handles_toctou_and_skips_cleanup_on_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock_dir = tmp_path / "clock"
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(kind="side", started_at=started, process=pin)
    assert rec.pane is not None
    # Pre-create open durable record (simulating reconcile_attached winning the race).
    attached_records.write_record(clock_dir, rec)
    side_dir = clock_dir / side_records.SIDE_DIRECTORY
    side_dir.mkdir(mode=0o700, parents=True)
    side_file = side_dir / f"{rec.name}.side"
    side_json = side_dir / f"{rec.name}.json"
    side_file.write_text(
        json.dumps({"schema_version": 1, "agent": "lead-a", "name": rec.name, "made": started})
    )
    side_file.chmod(0o600)
    side_json.write_text(
        json.dumps(
            ForkRecord(
                f"side:{rec.name}",
                rec.pane.socket,
                rec.pane.socket_file,
                rec.pane.server,
                rec.pane.mark,
                PaneStart("/homes/claude", "/work", ("claude",), (), "CLAUDE_CONFIG_DIR"),
            ).fields()
        )
    )
    side_json.chmod(0o600)

    stub = Server(Path(rec.pane.socket), rec.pane.socket_file, rec.pane.server, _dummy_client)
    verified = VerifiedCandidate(
        rec, rec.pane, ForkPane("%1", 5000, rec.name), stub, SID_1, pin, {}
    )
    deps = attached_idle._StepDeps(
        clock_dir,
        {},
        Settings(24),
        FakeClock().clock(),
        lambda _dl: lambda: ({}, [], True),
        dict,
        lambda: _proc_table(started_at=started),
        ListSink(),
        True,
    )

    # First: simulate write failure -> side files must NOT be deleted!
    monkeypatch.setattr(
        attached_records,
        "write_if_missing",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")),
    )
    attached_idle._persist_ended(verified, deps, float(BASE_TIME), 2000.0)
    assert side_file.exists() and side_json.exists()

    # Restore write_if_missing -> pre-existing open record gets updated and side files pruned!
    monkeypatch.undo()
    attached_idle._persist_ended(verified, deps, float(BASE_TIME), 2000.0)
    updated = attached_records.read_record(attached_records.record_path(clock_dir, rec.record_id))
    assert updated is not None and updated.ended_at == BASE_TIME and updated.ended_at_observed
    assert not side_file.exists() and not side_json.exists()


def test_background_work_count_changes_do_not_re_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])
    fake_clock = FakeClock()

    counts = iter([1, 4])

    def run_once() -> list[dict[str, object]]:
        sink = ListSink()
        row = _hls_row(started_at=started)
        row["activity"] = {
            "turns": 2,
            "subagents": 0,
            "tool": None,
            "backgroundTasks": next(counts),
        }
        tick_attached_idle(
            cfg,
            clock_dir,
            {},
            apply=True,
            sink=sink,
            timer=fake_clock.clock(),
            reporter=lambda: ({("claude", SID_1): [row]}, [], True),
            bindings_loader=dict,
            processes_loader=lambda: _proc_table(started_at=started),
        )
        return sink.items

    first = run_once()
    assert len(first) == 1
    assert first[0]["status"] == "unclear"
    assert first[0]["reason"] == "session has background tasks in progress"
    assert "1" not in str(first[0]["reason"])
    # Changing count from 1 to 4 produces the same count-free reason -> NOT reported again!
    assert run_once() == []


def test_tick_deduplicates_unclear_reports_and_supports_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])
    row = _hls_row(started_at=started, include_last_prompt=False)
    fake_clock = FakeClock()

    preview_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=False,
        sink=preview_sink,
        timer=fake_clock.clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert [e["status"] for e in preview_sink.items] == ["preview-unclear"]
    assert not (clock_dir / attached_idle.LEDGER).exists()

    first_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=first_sink,
        timer=fake_clock.clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert [e["status"] for e in first_sink.items] == ["unclear"]

    second_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=second_sink,
        timer=fake_clock.clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert second_sink.items == []


def test_reverify_aborts_if_session_becomes_busy_before_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])

    calls = 0

    def reporter() -> tuple[side_records.Reported, list[str], bool]:
        nonlocal calls
        calls += 1
        phase = "idle" if calls == 1 else "working"
        return ({("claude", SID_1): [_hls_row(started_at=started, phase=phase)]}, [], True)

    sent: list[str] = []

    def record_send(
        cand: VerifiedCandidate, _env: Mapping[str, str], _dl: float, _mono: object
    ) -> tuple[attached_idle.ExitOutcome, str]:
        sent.append(cand.session_id)
        return "requested", "requested"

    monkeypatch.setattr(attached_idle, "send_normal_exit", record_send)
    sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=sink,
        timer=FakeClock().clock(),
        reporter=reporter,
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert calls == 2
    assert sent == []
    assert sink.items == []


def test_isolation_and_step_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    started = BASE_TIME - 30 * 3600
    rec1 = _record(record_id="a" * 32, name="first-side", session_id=SID_1, started_at=started)
    rec2 = _record(record_id="b" * 32, name="second-side", session_id=SID_2, started_at=started)
    rec3 = _record(record_id="c" * 32, name="third-side", session_id=SID_3, started_at=started)
    for rec in (rec1, rec2, rec3):
        attached_records.write_record(clock_dir, rec)

    fake_clock = FakeClock()
    seen_ids: list[str] = []

    def fake_process(rec: AttachedRecord, *_args: object) -> None:
        seen_ids.append(rec.record_id)
        if rec.record_id == rec1.record_id:
            raise RuntimeError("hung probe")
        if rec.record_id == rec2.record_id:
            fake_clock.current_mono += 100.0

    monkeypatch.setattr(attached_idle, "_process_candidate", fake_process)
    sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=sink,
        timer=fake_clock.clock(),
        reporter=lambda: ({}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
        step_budget=45.0,
    )
    assert seen_ids == [rec1.record_id, rec2.record_id]
    assert [e["status"] for e in sink.items] == ["unclear", "budget-exhausted"]
    assert "hung probe" in str(sink.items[0]["reason"])


def test_alerts_and_digest_pickup_attached_idle_events_and_budget(tmp_path: Path) -> None:
    reopen = reopen_command("codex", SID_1, "/homes/example/very/long/path/harness/codex")
    ended_body: dict[str, object] = {
        "event": ATTACHED_IDLE,
        "at": BASE_TIME,
        "status": "ended",
        "record_id": "a" * 32,
        "kind": "fork",
        "agent": "lead-a",
        "name": "fork-lead-a-abc",
        "harness": "codex",
        "session_id": SID_1,
        "reopen": reopen,
        "idle_hours": 24,
    }
    stuck_body: dict[str, object] = {
        "event": ATTACHED_IDLE,
        "at": BASE_TIME + 1,
        "status": "stuck",
        "record_id": "b" * 32,
        "kind": "side",
        "agent": "lead-a",
        "name": "side-lead-a-def",
        "harness": "claude",
        "session_id": SID_2,
        "tries": 3,
        "reason": "session did not exit within the wait window",
    }
    unclear_body: dict[str, object] = {
        "event": ATTACHED_IDLE,
        "at": BASE_TIME + 2,
        "status": "unclear",
        "record_id": "c" * 32,
        "kind": "side",
        "agent": "lead-a",
        "name": "lead-a-go-1",
        "harness": "claude",
        "session_id": SID_3,
        "reason": "session has background tasks in progress",
    }
    ledger_body: dict[str, object] = {
        "event": ATTACHED_IDLE,
        "at": BASE_TIME + 3,
        "status": "ledger-unreadable",
        "reason": "invalid attached-idle state",
    }
    records = [
        Record(10, Entry(BASE_TIME, "run_1", None, "event", ended_body)),
        Record(11, Entry(BASE_TIME + 1, "run_2", None, "event", stuck_body)),
        Record(12, Entry(BASE_TIME + 2, "run_3", None, "event", unclear_body)),
        Record(13, Entry(BASE_TIME + 3, "run_4", None, "event", ledger_body)),
    ]
    # Only stuck, ledger-unreadable, and corrupt rows alert the room/agents; ended and unclear go only to digest.
    found_alerts = diag_alerts.attached_idle_alerts(Page(records, [Problem(14, "corrupt")], 14))
    assert [a.key for a in found_alerts] == [
        f"slimemold-attached-idle-stuck-{'b' * 32}-11",
        "slimemold-attached-idle-ledger-13",
        "slimemold-history-row-14",
    ]

    # Realistic long notices (ended, stuck, unclear, ledger-unreadable) all appear in the daily digest.
    store_path = tmp_path / "clock.sqlite3"
    conn = store.connect(store_path)
    try:
        for idx, body in enumerate((ended_body, stuck_body, unclear_body, ledger_body)):
            store.append(conn, Entry(BASE_TIME + idx, "run_x", None, "event", body))
    finally:
        conn.close()
    notices, seen = digest_notices(store_path, BASE_TIME - 3600, BASE_TIME + 3600, ())
    assert len(notices) == 4
    assert any("background tasks in progress" in line for line in notices)

    settings = diag_digest.DigestSettings("digest", datetime(2027, 1, 15, 8, 0).time())
    now_dt = datetime(2027, 1, 15, 8, 5)
    busy = diag_digest.Sources(
        notes={f"agent-{i:02}": "## Next\n" + "w" * 400 for i in range(15)},
        attached_notices=notices,
        attached_seen=seen,
    )
    drafted = diag_digest.draft(settings, diag_digest.Progress(None, {}), busy, now_dt)
    assert drafted.pending is not None
    assert reopen in drafted.pending.text
    assert tuple(drafted.pending.seen[attached_idle.DIGEST_SEEN]) == seen

    # Singular grammar when 1 notice overflows, and zero room returns "" without advancing cursor.
    overflow = diag_digest.attached_part(notices, 700)
    assert "1 more idle side-session notice (see clock log)." in overflow
    assert diag_digest.attached_part(notices, 10) == ""
    again_notices, again_seen = digest_notices(store_path, BASE_TIME - 3600, BASE_TIME + 3600, seen)
    assert again_notices == () and again_seen == seen


def test_deliver_alerts_deduplicates_corrupt_history_row_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    state = tmp_path / "state"
    (cfg / "slimemold").mkdir(parents=True)
    state.mkdir()
    (cfg / "slimemold/alerts.toml").write_text('room = "alerts"\n')
    db = state / store.NAME
    conn = store.connect(db)
    try:
        store.append(conn, Entry(BASE_TIME, "run_1", None, "run-finish", {"exit": 0}))
        conn.execute(
            "INSERT INTO events (at, run_id, trigger_id, kind, body) VALUES (?, ?, ?, ?, ?)",
            (
                BASE_TIME + 1,
                "run_2",
                None,
                "event",
                '{"event": "attached-idle", "status": "ended"}',
            ),
        )
        store.append(conn, Entry(BASE_TIME + 2, "run_2", None, "run-finish", {"exit": 0}))
        conn.commit()
    finally:
        conn.close()
    diag_alerts.save_position(state / "alerts.json", 1)

    sent: list[str] = []
    faults: list[diag_alerts.Alert] = []
    monkeypatch.setattr(
        _common, "send", lambda _r, alert, _e, command=None, timeout=10.0: sent.append(alert.key)
    )
    paths = _common.ClockPaths(tmp_path, cfg, state, dict(os.environ), None)
    _clock_jobs.deliver_alerts(paths, db, faults)
    assert sent.count("slimemold-history-row-2") == 1
    assert [f.key for f in faults].count("slimemold-history-row-2") == 1


def test_format_event_line_rejects_malformed() -> None:
    assert (
        format_event_line({"status": "ended", "kind": "agent", "agent": "a", "name": "n"}) is None
    )
    assert (
        format_event_line(
            {
                "status": "ended",
                "kind": "side",
                "agent": "lead-a",
                "name": "s1",
                "reopen": "claude --resume x",
                "idle_hours": 0,
            }
        )
        is None
    )


def test_slimemold_exit_stays_refused_inside_side_session() -> None:
    with pytest.raises(ValueError, match="side session"):
        self_exit.request_exit({self_exit.SIDE_SESSION: "1"})


FAKE_HARNESS_SCRIPT = """
import json, os, sys, termios, tty
from pathlib import Path
harness, expected_cmd, save_path_s, mode = sys.argv[1:5]
save_path = Path(save_path_s)
rule = "─" * 40
marker = "\\u276f" if harness == "claude" else ("\\u203a" if harness == "codex" else "")
tty.setcbreak(0)
sys.stdout.write("\\x1b[2J\\x1b[20;1H")
if mode == "draft":
    m = marker or ">"
    sys.stdout.write(f"{rule}\\n{m} unsent draft text\\n{rule}\\n  status")
    sys.stdout.write("\\x1b[21;3H")
elif harness == "pi":
    sys.stdout.write(
        f"{rule}\\n\\x1b[0;7m \\x1b[0m\\n{rule}\\n"
        "/work/probe-pi (main)\\n"
        "0.0%/1.0M (auto)  model • thinking off"
    )
    sys.stdout.write("\\x1b[?25l\\x1b[21;1H")
elif harness == "claude":
    hint = "Run the full test suite" if mode == "dim_stays" else 'Try "fix lint errors"'
    sys.stdout.write(
        f"{rule}\\n\\u276f \\x1b[2m{hint}\\x1b[22m\\n{rule}\\n"
        "  ? for shortcuts"
    )
    sys.stdout.write("\\x1b[21;3H")
else:
    sys.stdout.write(
        f"{rule}\\n\\u203a \\x1b[2mAsk Codex to do anything\\x1b[0m\\n{rule}\\n"
        "  ? for shortcuts"
    )
    sys.stdout.write("\\x1b[21;3H")
sys.stdout.flush()
buf = ""
while True:
    raw = os.read(0, 64)
    if not raw:
        break
    for byte in raw:
        if byte == 4:
            if harness == "pi" and not buf and mode not in ("ignore", "draft"):
                save_path.write_text(json.dumps({"saved": True, "command": "C-d", "pid": os.getpid()}))
                sys.exit(0)
            continue
        if byte in (10, 13):
            if mode in ("draft", "inject_draft", "inject_dialog", "dim_stays"):
                save_path.write_text(json.dumps({"submitted_draft": buf}))
                sys.exit(0)
            if buf == expected_cmd and mode != "ignore":
                save_path.write_text(json.dumps({"saved": True, "command": buf, "pid": os.getpid()}))
                sys.exit(0)
            buf = ""
            continue
        ch = chr(byte)
        if ch.isprintable():
            buf += ch
            if harness in ("claude", "codex"):
                if mode == "inject_draft" and buf == expected_cmd:
                    buf += " extra"
                if mode == "inject_dialog" and buf == expected_cmd:
                    sys.stdout.write("\\x1b[20;1H\\x1b[JChoose option:\\n1. Yes\\n2. No\\n\\x1b[21;8H")
                elif mode == "dim_stays":
                    sys.stdout.write(
                        f"\\x1b[21;1H\\x1b[2K{marker} {buf}\\x1b[2mRun the full test suite\\x1b[0m\\x1b[21;{3 + len(buf)}H"
                    )
                else:
                    sys.stdout.write(f"\\x1b[21;1H\\x1b[2K{marker} {buf}\\x1b[21;{3 + len(buf)}H")
                sys.stdout.flush()
"""


def _spawn_tmux_harness(  # noqa: PLR0913
    socket_path: Path,
    native_bin: Path,
    session_name: str,
    expected_cmd: str,
    save_path: Path,
    *,
    mark: str | None = None,
    mode: str = "exit",
) -> tuple[ForkPane, Generation]:
    assert TMUX is not None
    argv = [
        str(native_bin),
        "-I",
        "-S",
        "-c",
        FAKE_HARNESS_SCRIPT,
        native_bin.name,
        expected_cmd,
        str(save_path),
        mode,
    ]
    done = subprocess.run(
        (
            TMUX,
            "-S",
            str(socket_path),
            "-N",
            "new-session",
            "-d",
            "-x",
            "80",
            "-y",
            "24",
            "-P",
            "-F",
            "#{pane_id} #{pane_pid}",
            "-s",
            session_name,
            *argv,
        ),
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    pane_id, pid_text = done.stdout.strip().split()
    root_pid = int(pid_text)
    if mark is not None:
        subprocess.run(
            (
                TMUX,
                "-S",
                str(socket_path),
                "-N",
                "set-option",
                "-p",
                "-t",
                pane_id,
                fork_start.MARK,
                f"{mark}:{root_pid}",
            ),
            check=True,
            timeout=10,
        )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        table = processes()
        if root_pid in table and Path(table[root_pid].executable).name == native_bin.name:
            # Wait until prompt box is rendered onto pane before returning.
            cap = subprocess.run(
                (TMUX, "-S", str(socket_path), "-N", "capture-pane", "-p", "-t", pane_id),
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            ).stdout
            if any(ch in cap for ch in ("─" * 20, "\u276f", "\u203a")):
                gen = Generation(root_pid, int(table[root_pid].start.timestamp()))
                return ForkPane(pane_id, root_pid, session_name), gen
        time.sleep(0.05)
    raise AssertionError(f"harness {native_bin.name} did not settle")


@pytest.fixture
def private_tmux(tmp_path: Path) -> Iterator[tuple[Path, Server, Path]]:
    if TMUX is None:
        pytest.skip("tmux not available")
    sock_dir = Path(tempfile.mkdtemp(prefix="sm-idle-"))
    sock = sock_dir / "srv"
    try:
        subprocess.run(
            (
                TMUX,
                "-S",
                str(sock),
                "-f",
                os.devnull,
                "new-session",
                "-d",
                "-s",
                "keeper",
                "sleep",
                "600",
            ),
            check=True,
            timeout=10,
        )
        server = fork_start.running_server(sock, os.environ)
        assert server is not None
        native = tmp_path / "native"
        native.mkdir()
        py = Path(sys.executable).resolve()
        for name in ("claude", "codex", "pi"):
            (native / name).symlink_to(py)
        yield sock, server, native
    finally:
        subprocess.run((TMUX, "-S", str(sock), "-N", "kill-server"), check=False, timeout=5)
        shutil.rmtree(sock_dir, ignore_errors=True)


def _add_managed_session(  # noqa: PLR0913
    tmp_path: Path,
    clock_dir: Path,
    sock: Path,
    server: Server,
    native: Path,
    *,
    kind: attached_records.AttachedKind,
    harness: str,
    name: str,
    sid: str,
    started_at: int,
    home: str | None = None,
    mode: str = "exit",
) -> tuple[str, Path, ForkPane, Generation]:
    sfile = socket_id(sock)
    assert sfile is not None
    mark = uuid4().hex
    saved = tmp_path / f"{name}.saved.json"
    cmd = attached_idle.EXIT_COMMAND[harness]
    pane, gen = _spawn_tmux_harness(sock, native / harness, name, cmd, saved, mark=mark, mode=mode)
    rec = _record(
        record_id=mark,
        kind=kind,
        agent="lead-a",
        name=name,
        harness=harness,
        session_id=sid,
        home=home,
        started_at=started_at,
        socket_path=str(sock),
        socket_file=sfile,
        server_identity=server.identity,
        mark=mark,
        process=gen,
    )
    attached_records.write_record(clock_dir, rec)
    return mark, saved, pane, gen


def _attach_client(sock: Path, session_name: str) -> tuple[subprocess.Popen[bytes], int]:
    assert TMUX is not None
    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        (TMUX, "-S", str(sock), "attach-session", "-t", session_name),
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
    )
    os.close(slave_fd)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        out = subprocess.run(
            (
                TMUX,
                "-S",
                str(sock),
                "-N",
                "display-message",
                "-p",
                "-t",
                session_name,
                "#{session_attached}",
            ),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        ).stdout.strip()
        if out == "1":
            break
        time.sleep(0.05)
    return proc, master_fd


def _recorded_by_sid(
    clock_dir: Path, monkeypatch: pytest.MonkeyPatch, allowed_pids: set[int]
) -> dict[str, dict[str, object]]:
    live = {
        pid: proc
        for pid, proc in processes().items()
        if pid in allowed_pids or not Path(proc.executable).name.startswith("codex")
    }
    monkeypatch.setattr(recorded_sessions, "processes", lambda: live)
    doc = recorded_sessions.document(clock_dir, lambda: ({}, [], True), env=os.environ)
    sessions = doc["sessions"]
    assert isinstance(sessions, list)
    return {
        row["session_id"]: row
        for row in sessions
        if isinstance(row, dict) and isinstance(row.get("session_id"), str)
    }


def _e2e_report(
    sock: Path,
    items: list[tuple[str, str, ForkPane, Generation, str, str]],
) -> side_records.Reported:
    return {
        (harness, sid): [
            _hls_row(
                harness=harness,
                sid=sid,
                pid=gen.pid,
                started_at=gen.started_at,
                phase=phase,
                last_prompt_at=prompt_iso,
                pane=pane.pane,
                socket_path=str(sock),
            )
        ]
        for harness, sid, pane, gen, phase, prompt_iso in items
    }


def test_private_tmux_end_to_end_lifecycle_and_protections(
    tmp_path: Path,
    private_tmux: tuple[Path, Server, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock, server, native = private_tmux
    assert TMUX is not None
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")

    now = int(time.time())
    old_started = now - 30 * 3600
    old_prompt = _iso(now - 25 * 3600)
    fresh_prompt = _iso(now - 2 * 3600)

    pi_mark, pi_saved, pi_pane, pi_gen = _add_managed_session(
        tmp_path,
        clock_dir,
        sock,
        server,
        native,
        kind="side",
        harness="pi",
        name="side-pi-forgotten",
        sid=SID_1,
        started_at=old_started,
        home=str(tmp_path / "homes/pi"),
    )
    codex_mark, codex_saved, codex_pane, codex_gen = _add_managed_session(
        tmp_path,
        clock_dir,
        sock,
        server,
        native,
        kind="fork",
        harness="codex",
        name="fork-codex-forgotten",
        sid=SID_2,
        started_at=old_started,
        home=str(tmp_path / "homes/codex"),
    )
    _, work_saved, work_pane, work_gen = _add_managed_session(
        tmp_path,
        clock_dir,
        sock,
        server,
        native,
        kind="side",
        harness="claude",
        name="side-claude-working",
        sid=SID_3,
        started_at=old_started,
    )
    _, recent_saved, recent_pane, recent_gen = _add_managed_session(
        tmp_path,
        clock_dir,
        sock,
        server,
        native,
        kind="side",
        harness="claude",
        name="side-claude-recent",
        sid=SID_4,
        started_at=old_started,
    )
    _, agent_saved, agent_pane, agent_gen = _add_managed_session(
        tmp_path,
        clock_dir,
        sock,
        server,
        native,
        kind="side",
        harness="claude",
        name="configured-agent",
        sid=SID_AGENT,
        started_at=old_started,
    )
    _, copy_saved, copy_pane, copy_gen = _add_managed_session(
        tmp_path,
        clock_dir,
        sock,
        server,
        native,
        kind="side",
        harness="claude",
        name="side-copy-mode",
        sid=SID_5,
        started_at=old_started,
    )
    _, draft_saved, draft_pane, draft_gen = _add_managed_session(
        tmp_path,
        clock_dir,
        sock,
        server,
        native,
        kind="side",
        harness="claude",
        name="side-unsent-draft",
        sid=SID_6,
        started_at=old_started,
        mode="draft",
    )
    subprocess.run(
        (TMUX, "-S", str(sock), "-N", "copy-mode", "-t", copy_pane.pane), check=True, timeout=5
    )
    other_saved = tmp_path / "other.saved.json"
    _, other_gen = _spawn_tmux_harness(
        sock, native / "claude", "personal-shell", "/exit", other_saved, mark=None
    )

    attach_proc, master_fd = _attach_client(sock, "side-pi-forgotten")
    try:
        reported = _e2e_report(
            sock,
            [
                ("pi", SID_1, pi_pane, pi_gen, "idle", old_prompt),
                ("codex", SID_2, codex_pane, codex_gen, "idle", old_prompt),
                ("claude", SID_3, work_pane, work_gen, "working", old_prompt),
                ("claude", SID_4, recent_pane, recent_gen, "idle", fresh_prompt),
                ("claude", SID_AGENT, agent_pane, agent_gen, "idle", old_prompt),
                ("claude", SID_5, copy_pane, copy_gen, "idle", old_prompt),
                ("claude", SID_6, draft_pane, draft_gen, "idle", old_prompt),
            ],
        )
        bindings = {
            "lead-a": Binding(
                "claude",
                SID_AGENT,
                Target(str(sock), "configured-agent", agent_pane.pane),
                agent_gen.pid,
                None,
            )
        }
        sink = ListSink()
        tick_attached_idle(
            cfg,
            clock_dir,
            os.environ,
            apply=True,
            sink=sink,
            reporter=lambda: (reported, [], True),
            bindings_loader=lambda: bindings,
            processes_loader=processes,
        )

        assert json.loads(pi_saved.read_text())["command"] == "C-d"
        assert json.loads(codex_saved.read_text())["command"] == "/exit"
        for mark in (pi_mark, codex_mark):
            stored = attached_records.read_record(attached_records.record_path(clock_dir, mark))
            assert stored is not None and stored.ended_at is not None and stored.ended_at_observed

        by_sid = _recorded_by_sid(clock_dir, monkeypatch, {codex_gen.pid})
        assert (by_sid[SID_1]["kind"], by_sid[SID_1]["running"]) == ("side", False)
        assert (by_sid[SID_2]["kind"], by_sid[SID_2]["running"]) == ("fork", False)

        live = processes()
        for untouched_saved, untouched_gen in (
            (work_saved, work_gen),
            (recent_saved, recent_gen),
            (agent_saved, agent_gen),
            (other_saved, other_gen),
            (copy_saved, copy_gen),
            (draft_saved, draft_gen),
        ):
            assert not untouched_saved.exists()
            assert untouched_gen.live(live)

        ended = [e for e in sink.items if e["status"] == "ended"]
        unclear = {e["session_id"]: e["reason"] for e in sink.items if e["status"] == "unclear"}
        assert {e["session_id"] for e in ended} == {SID_1, SID_2}
        assert unclear == {
            SID_5: "pane is in copy mode",
            SID_6: "pane input line holds a draft or is not at an empty prompt",
        }
    finally:
        attach_proc.terminate()
        subprocess.run(
            (TMUX, "-S", str(sock), "-N", "detach-client", "-s", "side-pi-forgotten"),
            check=False,
            timeout=5,
        )
        try:
            attach_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            attach_proc.kill()
        os.close(master_fd)


def test_private_tmux_legacy_fork_persists_durable_record_on_end(
    tmp_path: Path, private_tmux: tuple[Path, Server, Path]
) -> None:
    sock, server, native = private_tmux
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    sfile = socket_id(sock)
    assert sfile is not None

    now = time.time()
    old_started = int(now) - 30 * 3600
    old_prompt = _iso(int(now) - 25 * 3600)
    op_id = uuid4().hex
    saved = tmp_path / "legacy-fork-saved.json"
    pane, gen = _spawn_tmux_harness(
        sock, native / "claude", "fork-legacy-1", "/exit", saved, mark=op_id
    )
    fork_dir = clock_dir / fork_start.DIRECTORY
    fork_dir.mkdir(mode=0o700, parents=True)
    fork_dir.chmod(0o700)
    record = ForkRecord(
        "digest",
        str(sock),
        sfile,
        server.identity,
        op_id,
        PaneStart(str(tmp_path / "homes/claude"), "/work", ("claude",), (), "CLAUDE_CONFIG_DIR"),
    )
    fork_json = fork_dir / f"{op_id}.{SID_1}.json"
    fork_json.write_text(json.dumps(record.fields()))
    fork_json.chmod(0o600)
    fork_src = fork_dir / f"{op_id}.{SID_1}.source"
    fork_src.write_text(json.dumps({"schema_version": 1, "agent": "lead-a", "made": old_started}))
    fork_src.chmod(0o600)
    reported = _e2e_report(sock, [("claude", SID_1, pane, gen, "idle", old_prompt)])
    sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        os.environ,
        apply=True,
        sink=sink,
        reporter=lambda: (reported, [], True),
        bindings_loader=dict,
        processes_loader=processes,
    )
    assert saved.exists()
    assert [e["status"] for e in sink.items] == ["ended"]
    assert sink.items[0]["name"] == "fork-legacy-1"
    stored = attached_records.read_record(attached_records.record_path(clock_dir, op_id))
    assert stored is not None
    assert stored.name == "fork-legacy-1"
    assert stored.session_id == SID_1
    assert stored.ended_at is not None and stored.ended_at_observed is True
    assert (fork_dir / f"{op_id}.{SID_1}.recorded").read_text() == "1\n"


def test_visible_name_and_proved_session_id_across_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)

    # 1. Legacy fork with fallback name emits live tmux session name on preview-unclear, unclear, and stuck.
    op_id = "d" * 32
    fork_rec = _record(
        record_id=op_id,
        kind="fork",
        name=f"fork-{op_id}",
        harness="claude",
        session_id=SID_1,
        started_at=started,
        process=pin,
    )
    assert fork_rec.pane is not None
    attached_records.write_record(clock_dir, fork_rec)
    live_pane = ForkPane("%1", 5000, "lead-a-fork-7")
    _fake_server(monkeypatch, fork_rec.pane, [live_pane])

    bg_row = _hls_row(started_at=started)
    bg_row["activity"] = {"turns": 2, "subagents": 0, "tool": None, "backgroundTasks": 2}
    preview_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=False,
        sink=preview_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [bg_row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert preview_sink.items[0]["status"] == "preview-unclear"
    assert preview_sink.items[0]["name"] == "lead-a-fork-7"

    unclear_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=unclear_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [bg_row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert unclear_sink.items[0]["status"] == "unclear"
    assert unclear_sink.items[0]["name"] == "lead-a-fork-7"

    # When stuck after 3 tries, still-open and stuck carry the live visible name too.
    save_ledger(clock_dir / attached_idle.LEDGER, {op_id: EntryState(tries=2)})
    monkeypatch.setattr(attached_idle, "send_normal_exit", lambda *_a: ("requested", "requested"))
    stuck_sink = ListSink()
    idle_row = _hls_row(started_at=started)
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=stuck_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [idle_row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert stuck_sink.items[0]["status"] == "stuck"
    assert stuck_sink.items[0]["name"] == "lead-a-fork-7"

    # 2. Codex side session with rec.session_id=None still emits proved session_id on unclear,
    #    and _visible_name never rewrites side sessions or accepts unprintable/oversized pane names.
    side_clock = tmp_path / "side-clock"
    side_id = "e" * 32
    side_rec = _record(
        record_id=side_id,
        kind="side",
        name=f"fork-{side_id}",
        harness="codex",
        session_id=None,
        started_at=started,
        process=pin,
    )
    assert side_rec.pane is not None
    attached_records.write_record(side_clock, side_rec)
    _fake_server(monkeypatch, side_rec.pane, [ForkPane("%2", 5000, "other-name")])
    codex_row = _hls_row(harness="codex", sid=SID_2, started_at=started, pane="%2")
    codex_row["activity"] = {"turns": 1, "subagents": 0, "tool": None, "scheduledWakeups": 1}
    codex_sink = ListSink()
    tick_attached_idle(
        cfg,
        side_clock,
        {},
        apply=True,
        sink=codex_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("codex", SID_2): [codex_row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(harness_name="codex", started_at=started),
    )
    assert codex_sink.items[0]["status"] == "unclear"
    assert codex_sink.items[0]["name"] == f"fork-{side_id}"
    assert codex_sink.items[0]["session_id"] == SID_2
    assert (
        attached_idle._visible_name(fork_rec, ForkPane("%1", 5000, "bad\x1bname"))
        == f"fork-{op_id}"
    )
    assert attached_idle._visible_name(fork_rec, ForkPane("%1", 5000, "x" * 200)) == f"fork-{op_id}"


def test_send_normal_exit_refuses_when_socket_or_deadline_invalid(
    tmp_path: Path, private_tmux: tuple[Path, Server, Path]
) -> None:
    sock, server, native = private_tmux
    sfile = socket_id(sock)
    assert sfile is not None
    mark = uuid4().hex
    saved = tmp_path / "hung.json"
    pane, gen = _spawn_tmux_harness(
        sock, native / "claude", "side-guard-test", "/exit", saved, mark=mark, mode="ignore"
    )
    rec = _record(
        record_id=mark,
        socket_path=str(sock),
        socket_file=(999999, 999999),
        server_identity=server.identity,
        mark=mark,
        process=gen,
    )
    assert rec.pane is not None
    cand = VerifiedCandidate(rec, rec.pane, pane, server, SID_1, gen, {})
    outcome, detail = send_normal_exit(cand, os.environ, time.monotonic() + 5.0, time.monotonic)
    assert outcome == "unclear" and "socket changed" in detail

    good_proof = replace(rec.pane, socket_file=sfile)
    good_cand = replace(cand, proof=good_proof)
    outcome2, detail2 = send_normal_exit(good_cand, os.environ, 0.0, lambda: 1.0)
    assert outcome2 == "retry" and "timed out" in detail2
    assert gen.live(processes())


def _write_exclusion_script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n")
    path.chmod(0o700)
    return path


def test_load_settings_exclusion_command_validation(tmp_path: Path) -> None:
    path = tmp_path / attached_idle.CONFIG
    path.write_text(
        'idle_hours = 24\nexclusion_command = ["/opt/example/check", "--session", "{session}", "--json"]\n'
    )
    assert load_settings(path) == Settings(
        24, ("/opt/example/check", "--session", "{session}", "--json")
    )
    for bad in (
        'idle_hours = 24\nexclusion_command = "/opt/example/check {session}"\n',
        "idle_hours = 24\nexclusion_command = []\n",
        'idle_hours = 24\nexclusion_command = ["/opt/example/check", 123]\n',
        'idle_hours = 24\nexclusion_command = ["relative/check", "{session}"]\n',
        'idle_hours = 24\nexclusion_command = ["/", "{session}"]\n',
        'idle_hours = 24\nexclusion_command = ["/opt/example/", "{session}"]\n',
        'idle_hours = 24\nexclusion_command = ["/opt/../bin/check", "{session}"]\n',
        'idle_hours = 24\nexclusion_command = [" /opt/check", "{session}"]\n',
        'idle_hours = 24\nexclusion_command = ["/opt/check/{session}", "{session}"]\n',
        'idle_hours = 24\nexclusion_command = ["/opt/check"]\n',
        'idle_hours = 24\nexclusion_command = ["/opt/check", "{session}", "{session}"]\n',
        'idle_hours = 24\nexclusion_command = ["/opt/check", "--arg={session}"]\n',
        'idle_hours = 24\nexclusion_command = ["/opt/check", "{session}\\u0000"]\n',
        'idle_hours = 24\nexclusion_command = ["/opt/check", "{session}\\n"]\n',
    ):
        path.write_text(bad)
        with pytest.raises(ValueError, match=r"attached-idle\.toml"):
            load_settings(path)


def test_exclusion_command_allows_excludes_and_blocks_pane_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    pane = ForkPane("%1", 5000, rec.name)
    _fake_server(monkeypatch, rec.pane, [pane])

    args_log = tmp_path / "args.log"
    tmux_calls: list[tuple[str, ...]] = []

    def recording_tmux(
        _sock: Path, argv: tuple[str, ...], *_a: object
    ) -> subprocess.CompletedProcess[bytes]:
        tmux_calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"requested\n", b"")

    monkeypatch.setattr(attached_idle, "_tmux_call", recording_tmux)

    # 1. Excluded: leaves alone, ZERO pane capture or send-keys, ONE excluded event (not repeated, not in digest/alerts).
    excl_prog = _write_exclusion_script(
        tmp_path / "check_excluded.py",
        f"import json, sys; open({str(args_log)!r}, 'a').write(sys.argv[1] + '\\n'); "
        'print(json.dumps({"excluded": True}))',
    )
    (cfg / attached_idle.CONFIG).write_text(
        f'idle_hours = 24\nexclusion_command = [{json.dumps(str(excl_prog))}, "{{session}}"]\n'
    )
    row = _hls_row(started_at=started)

    preview_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=False,
        sink=preview_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert [e["status"] for e in preview_sink.items] == ["preview-excluded"]
    assert tmux_calls == []

    first_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=first_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert [e["status"] for e in first_sink.items] == ["excluded"]
    assert first_sink.items[0]["session_id"] == SID_1
    assert args_log.read_text().splitlines()[-1] == f"claude:{SID_1}"
    assert tmux_calls == []
    # Excluded event is NOT shown in digest and NOT alerted to room/agents.
    assert format_event_line(first_sink.items[0]) is None
    assert (
        diag_alerts.attached_idle_alerts(
            Page([Record(1, Entry(BASE_TIME, "run_1", None, "event", first_sink.items[0]))], [], 1)
        )
        == []
    )

    # Tick 2 while still excluded: still checks command, zero tmux calls, NO duplicate history event!
    second_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=second_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert second_sink.items == []
    assert tmux_calls == []

    # 2. Not excluded: proceeds to send_normal_exit!
    allow_prog = _write_exclusion_script(
        tmp_path / "check_allowed.py",
        'import json; print(json.dumps({"excluded": False}))',
    )
    (cfg / attached_idle.CONFIG).write_text(
        f'idle_hours = 24\nexclusion_command = [{json.dumps(str(allow_prog))}, "{{session}}"]\n'
    )
    sent: list[str] = []

    def fake_send(cand: VerifiedCandidate, *_a: object) -> tuple[attached_idle.ExitOutcome, str]:
        sent.append(cand.session_id)
        return "requested", "requested"

    monkeypatch.setattr(attached_idle, "send_normal_exit", fake_send)
    monkeypatch.setattr(attached_idle, "_wait_for_exit", lambda *_a: True)
    third_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=third_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert sent == [SID_1]
    assert [e["status"] for e in third_sink.items] == ["ended"]


@pytest.mark.parametrize(
    ("kind", "script_body", "expected_fragment"),
    [
        ("nonzero", "import sys; sys.exit(2)", "exited 2"),
        ("empty", "", "invalid JSON"),
        ("bad-json", "print('{broken')", "invalid JSON"),
        ("duplicate-key", 'print(\'{"excluded": true, "excluded": false}\')', "invalid JSON"),
        ("nan-constant", 'print(\'{"excluded": false, "other": NaN}\')', "invalid JSON"),
        ("inf-constant", 'print(\'{"excluded": false, "other": Infinity}\')', "invalid JSON"),
        ("neg-inf-constant", 'print(\'{"excluded": false, "other": -Infinity}\')', "invalid JSON"),
        ("json-array", "print('[1, 2]')", "JSON object"),
        ("missing-field", 'import json; print(json.dumps({"ok": True}))', "boolean excluded"),
        (
            "string-field",
            'import json; print(json.dumps({"excluded": "false"}))',
            "boolean excluded",
        ),
        ("int-field", 'import json; print(json.dumps({"excluded": 0}))', "boolean excluded"),
        ("null-field", 'import json; print(json.dumps({"excluded": None}))', "boolean excluded"),
        ("oversized", "print(' ' * 70000)", "exceeded limit"),
        ("timeout", "import time; time.sleep(10)", "timed out"),
        ("missing-program", "__MISSING__", "could not be run"),
        ("not-executable", "__NONEXEC__", "could not be run"),
    ],
)
def test_exclusion_command_unknown_outcomes_hold_without_capture_and_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    script_body: str,
    expected_fragment: str,
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])
    if kind == "timeout":
        monkeypatch.setattr(attached_idle, "EXCLUSION_SECONDS", 0.3)

    tmux_calls: list[tuple[str, ...]] = []

    def record_tmux(
        _sock: Path, argv: tuple[str, ...], *_a: object
    ) -> subprocess.CompletedProcess[bytes]:
        tmux_calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(attached_idle, "_tmux_call", record_tmux)

    if script_body == "__MISSING__":
        prog = tmp_path / "does-not-exist"
    elif script_body == "__NONEXEC__":
        prog = tmp_path / "not_exec.py"
        prog.write_text("#!/bin/sh\necho '{\"excluded\": false}'\n")
        prog.chmod(0o600)
    else:
        prog = _write_exclusion_script(tmp_path / f"check_{kind}.py", script_body)
    (cfg / attached_idle.CONFIG).write_text(
        f'idle_hours = 24\nexclusion_command = [{json.dumps(str(prog))}, "{{session}}"]\n'
    )
    row = _hls_row(started_at=started)

    if kind == "nonzero":
        preview_sink = ListSink()
        tick_attached_idle(
            cfg,
            clock_dir,
            {},
            apply=False,
            sink=preview_sink,
            timer=FakeClock().clock(),
            reporter=lambda: ({("claude", SID_1): [row]}, [], True),
            bindings_loader=dict,
            processes_loader=lambda: _proc_table(started_at=started),
        )
        assert [e["status"] for e in preview_sink.items] == ["preview-unclear"]
        assert expected_fragment in str(preview_sink.items[0]["reason"])
        assert tmux_calls == []

    first_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=first_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert tmux_calls == []
    assert [e["status"] for e in first_sink.items] == ["unclear"]
    assert expected_fragment in str(first_sink.items[0]["reason"])
    # Reported in digest, NOT in room alerts.
    line = format_event_line(first_sink.items[0])
    assert line is not None and expected_fragment in line
    assert (
        diag_alerts.attached_idle_alerts(
            Page([Record(1, Entry(BASE_TIME, "run_1", None, "event", first_sink.items[0]))], [], 1)
        )
        == []
    )

    # Tick 2 with same failure: deduplicated (no spam), still zero tmux capture!
    second_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=second_sink,
        timer=FakeClock().clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert second_sink.items == []
    assert tmux_calls == []

    # Tick 3 once checker recovers to excluded=false: retries and ends cleanly!
    if script_body != "__MISSING__":
        _write_exclusion_script(prog, 'import json; print(json.dumps({"excluded": False}))')
        monkeypatch.setattr(
            attached_idle, "send_normal_exit", lambda *_a: ("requested", "requested")
        )
        monkeypatch.setattr(attached_idle, "_wait_for_exit", lambda *_a: True)
        third_sink = ListSink()
        tick_attached_idle(
            cfg,
            clock_dir,
            {},
            apply=True,
            sink=third_sink,
            timer=FakeClock().clock(),
            reporter=lambda: ({("claude", SID_1): [row]}, [], True),
            bindings_loader=dict,
            processes_loader=lambda: _proc_table(started_at=started),
        )
        assert [e["status"] for e in third_sink.items] == ["ended"]


def test_exclusion_command_blocks_second_try_after_first_still_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])

    state_file = tmp_path / "excluded.flag"
    prog = _write_exclusion_script(
        tmp_path / "dynamic_check.py",
        f"import json; from pathlib import Path; "
        f'print(json.dumps({{"excluded": Path({str(state_file)!r}).exists()}}))',
    )
    (cfg / attached_idle.CONFIG).write_text(
        f'idle_hours = 24\nexclusion_command = [{json.dumps(str(prog))}, "{{session}}"]\n'
    )

    send_calls = 0

    def fake_send(*_a: object) -> tuple[attached_idle.ExitOutcome, str]:
        nonlocal send_calls
        send_calls += 1
        return "requested", "requested"

    monkeypatch.setattr(attached_idle, "send_normal_exit", fake_send)
    row = _hls_row(started_at=started)
    fake_clock = FakeClock()

    # Try 1: not excluded -> attempts exit, stays open (tries = 1).
    first_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=first_sink,
        timer=fake_clock.clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert send_calls == 1
    assert [e["status"] for e in first_sink.items] == ["still-open"]
    assert load_ledger(clock_dir / attached_idle.LEDGER)[rec.record_id].tries == 1

    # Before try 2, session is added to the exclusion list -> try 2 does NOT capture or send exit!
    state_file.write_text("1")
    second_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=second_sink,
        timer=fake_clock.clock(),
        reporter=lambda: ({("claude", SID_1): [row]}, [], True),
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert send_calls == 1
    assert [e["status"] for e in second_sink.items] == ["excluded"]
    entry = load_ledger(clock_dir / attached_idle.LEDGER)[rec.record_id]
    assert entry.tries == 0 and entry.reported_excluded is True


def test_exclusion_command_rechecks_activity_after_command_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    started = BASE_TIME - 30 * 3600
    pin = Generation(5001, started)
    rec = _record(started_at=started, process=pin)
    assert rec.pane is not None
    attached_records.write_record(clock_dir, rec)
    _fake_server(monkeypatch, rec.pane, [ForkPane("%1", 5000, rec.name)])

    busy_flag = tmp_path / "became-working.flag"
    prog = _write_exclusion_script(
        tmp_path / "check_and_flip_busy.py",
        f"import json; from pathlib import Path; "
        f"Path({str(busy_flag)!r}).write_text('1'); "
        'print(json.dumps({"excluded": False}))',
    )
    (cfg / attached_idle.CONFIG).write_text(
        f'idle_hours = 24\nexclusion_command = [{json.dumps(str(prog))}, "{{session}}"]\n'
    )

    tmux_calls: list[tuple[str, ...]] = []

    def fail_tmux(
        _sock: Path, argv: tuple[str, ...], *_a: object
    ) -> subprocess.CompletedProcess[bytes]:
        tmux_calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(attached_idle, "_tmux_call", fail_tmux)

    def dynamic_reporter() -> tuple[side_records.Reported, list[str], bool]:
        phase = "working" if busy_flag.exists() else "idle"
        return {("claude", SID_1): [_hls_row(started_at=started, phase=phase)]}, [], True

    sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        {},
        apply=True,
        sink=sink,
        timer=FakeClock().clock(),
        reporter=dynamic_reporter,
        bindings_loader=dict,
        processes_loader=lambda: _proc_table(started_at=started),
    )
    assert busy_flag.exists()
    assert tmux_calls == []
    assert sink.items == []


@pytest.mark.parametrize(
    ("harness", "mode"),
    [("codex", "inject_draft"), ("claude", "inject_dialog"), ("claude", "dim_stays")],
)
def test_private_tmux_two_step_exit_holds_without_enter_when_screen_changes(
    tmp_path: Path,
    private_tmux: tuple[Path, Server, Path],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    mode: str,
) -> None:
    sock, server, native = private_tmux
    cfg = tmp_path / "cfg"
    clock_dir = tmp_path / "clock"
    cfg.mkdir()
    (cfg / attached_idle.CONFIG).write_text("idle_hours = 24\n")
    monkeypatch.setattr(attached_idle, "TYPE_VERIFY_SECONDS", 0.3)

    now = int(time.time())
    old_started = now - 30 * 3600
    old_prompt = _iso(now - 25 * 3600)
    _, saved, pane, gen = _add_managed_session(
        tmp_path,
        clock_dir,
        sock,
        server,
        native,
        kind="side",
        harness=harness,
        name=f"side-{harness}-{mode}",
        sid=SID_1,
        started_at=old_started,
        mode=mode,
    )
    reported = _e2e_report(sock, [(harness, SID_1, pane, gen, "idle", old_prompt)])
    sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        os.environ,
        apply=True,
        sink=sink,
        reporter=lambda: (reported, [], True),
        bindings_loader=dict,
        processes_loader=processes,
    )
    assert not saved.exists()
    assert gen.live(processes())
    assert [e["status"] for e in sink.items] == ["unclear"]
    assert "could not be verified" in str(sink.items[0]["reason"])
    # Second tick sees the non-empty/dialog pane and NEVER types /exit a second time!
    second_sink = ListSink()
    tick_attached_idle(
        cfg,
        clock_dir,
        os.environ,
        apply=True,
        sink=second_sink,
        reporter=lambda: (reported, [], True),
        bindings_loader=dict,
        processes_loader=processes,
    )
    assert not saved.exists()
    assert gen.live(processes())
