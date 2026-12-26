import errno
import hashlib
import io
import json
import os
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from sessions.test_terminal import BEGAN, STARTED, Bound, envelope, record, store
from slimemold.adapters.claude import claude_capture
from slimemold.adapters.claude.claude_capture import capture, capture_ended
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.sessions import session_capture, terminal
from slimemold.sessions.session_capture import (
    Capture,
    Ended,
    ExcludedSession,
    Located,
    LocatedFile,
    Reason,
    Refused,
    discard,
)

SID = "0f0e0d0c-0b0a-4908-8706-050403020100"
NEXT_SID = "11111111-2222-4333-8444-555555555555"
MARKER = "synthetic-marker-text"
RUNNING = {100: Process(1, BEGAN, "claude")}
PLACE = "-S /srv/tmux/main alder:%1"
ALDER: Bound = ("alder", "claude", SID, "live", PLACE, 100, None, STARTED)

Row = dict[str, object]


def assistant(
    turn: str, *blocks: Mapping[str, object], stop: str | None = "end_turn", side: bool = False
) -> Row:
    message = {"id": turn, "role": "assistant", "content": list(blocks), "stop_reason": stop}
    return {"type": "assistant", "message": message, "isSidechain": side}


def said(turn: str, *, stop: str | None = "end_turn", side: bool = False) -> Row:
    return assistant(turn, {"type": "text", "text": MARKER}, stop=stop, side=side)


def thought(turn: str, kind: str = "thinking") -> Row:
    return assistant(turn, {"type": kind, kind: MARKER})


def calls(turn: str, tool: str, *, side: bool = False) -> Row:
    block = {"type": "tool_use", "id": tool, "name": "Read", "input": {}}
    return assistant(turn, block, stop="tool_use", side=side)


def result(tool: str, *, side: bool = False) -> Row:
    block = {"type": "tool_result", "tool_use_id": tool, "content": MARKER}
    message = {"role": "user", "content": [block]}
    return {"type": "user", "message": message, "isSidechain": side}


PROMPT: Row = {"type": "user", "message": {"role": "user", "content": MARKER}}
BOOKKEEPING: list[Row] = [
    {"type": "attachment", "attachment": {"type": "hook_success"}},
    {"type": "system", "subtype": "turn_duration"},
    {"type": "queue-operation", "operation": "enqueue"},
]


def lines(*rows: Row) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


FINISHED = lines(
    BOOKKEEPING[0], PROMPT, calls("m1", "t1"), result("t1"), {"type": "summary"}, said("m2")
)


def session_record(**more: object) -> Row:
    fields: Row = {
        "running": True,
        "remoteHost": None,
        "process": {"pid": 100, "startedAt": STARTED},
        "tmux": {"socket": "/srv/tmux/main", "sessionName": "alder", "pane": "%1"},
    }
    return record("claude", SID, **fields | more)


def unrelated() -> Row:
    process = {"pid": 200, "startedAt": STARTED}
    return session_record(session={"id": NEXT_SID}, process=process, tmux=None)


@dataclass
class Fleet:
    root: Path
    homes: dict[str, Path]
    transcript: Path
    parent: Path
    env: dict[str, str]
    record: Row
    reports: list[list[Row]] = field(default_factory=list)
    problems: list[list[str]] = field(default_factory=list)

    def run(self, argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        assert list(argv) == ["hooklinesinker", "sessions", "--json"]
        sessions = self.reports.pop(0) if self.reports else [self.record]
        problems = self.problems.pop(0) if self.problems else []
        printed = envelope(*sessions, problems=problems)
        return subprocess.CompletedProcess(list(argv), 0, printed, "")

    def bind(self, *bindings: Bound) -> None:
        path = self.root / "state/bellhop/bellhop.sqlite"
        path.unlink(missing_ok=True)
        store(path, *bindings)

    def session(self, transcript: Path | str, sid: str = SID) -> Row:
        return session_record(session={"id": sid, "transcriptPath": str(transcript)})

    def write(self, content: bytes) -> None:
        self.transcript.write_bytes(content)

    def capture(self, parent: Path | None = None, run: terminal.Run | None = None) -> Capture:
        return capture(
            "alder",
            parent or self.parent,
            self.homes,
            env=self.env,
            run=run or self.run,
            allow=lambda _sid, _path: None,
        )

    def refused(
        self, reason: Reason, parent: Path | None = None, run: terminal.Run | None = None
    ) -> Refused:
        with pytest.raises(Refused) as raised:
            self.capture(parent, run)
        assert raised.value.reason == reason
        self.left_nothing()
        return raised.value

    def left_nothing(self) -> None:
        assert list(self.parent.iterdir()) == []


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    root = tmp_path.resolve()
    homes = {name: root / name for name in ("claude", "codex", "pi")}
    for home in homes.values():
        home.mkdir()
    project = homes["claude"] / "projects/-srv-work"
    project.mkdir(parents=True)
    parent = root / "captures"
    parent.mkdir(mode=0o700)
    transcript = project / f"{SID}.jsonl"
    transcript.write_bytes(FINISHED)
    built = Fleet(
        root,
        homes,
        transcript,
        parent,
        {"HOME": str(root), "XDG_STATE_HOME": str(root / "state")},
        {},
    )
    built.record = built.session(transcript)
    built.bind(ALDER)
    monkeypatch.setattr(session_capture, "processes", lambda: RUNNING)
    return built


@pytest.fixture
def deadline() -> Iterator[None]:
    def overdue(*_: object) -> None:
        pytest.fail("the capture blocked")

    previous = signal.signal(signal.SIGALRM, overdue)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def holds(captured: Capture, expected: bytes) -> None:
    written = captured.path.read_bytes()
    assert (captured.size, captured.sha256) == (len(expected), sha256(expected))
    assert (len(written), sha256(written)) == (len(expected), sha256(expected))


def during_copy(monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]) -> None:
    real = session_capture.parsed
    pending = [act]

    def parsed(line: bytes) -> dict[str, object] | None:
        while pending:
            pending.pop()()
        return real(line)

    monkeypatch.setattr(session_capture, "parsed", parsed)


def append(path: Path, content: bytes) -> None:
    with path.open("ab") as out:
        out.write(content)


def test_the_copy_ends_at_the_newline_of_the_last_completed_turn(fleet: Fleet) -> None:
    after = lines(*BOOKKEEPING, PROMPT, calls("m3", "t3")) + json.dumps(said("m4")).encode()
    fleet.write(FINISHED + after)

    captured = fleet.capture()

    holds(captured, FINISHED)
    assert captured.session_id == SID
    assert captured.path.suffix == ".jsonl"
    assert captured.path.parent.parent == fleet.parent
    assert fleet.transcript.read_bytes() == FINISHED + after


def test_the_capture_says_when_its_last_turn_was_completed(fleet: Fleet) -> None:
    at = "2026-12-20T09:30:00.000Z"
    last = {**said("m2"), "timestamp": at}
    later = {**calls("m3", "t3"), "timestamp": "2026-12-20T09:45:00.000Z"}
    fleet.write(lines(PROMPT, {**said("m1"), "timestamp": "2026-12-20T09:00:00.000Z"}, last, later))

    assert fleet.capture().through == at


def test_the_copy_is_private_and_read_only(fleet: Fleet) -> None:
    captured = fleet.capture()

    copy, folder = captured.path.stat(), captured.path.parent.stat()
    assert stat.S_IMODE(copy.st_mode) == 0o400
    assert (copy.st_nlink, copy.st_uid) == (1, os.geteuid())
    assert stat.S_IMODE(folder.st_mode) == 0o700
    assert list(captured.path.parent.iterdir()) == [captured.path]


@pytest.mark.parametrize("first", [True, False])
def test_other_sessions_on_the_machine_do_not_get_in_the_way(fleet: Fleet, first: bool) -> None:
    report = [unrelated(), fleet.record] if first else [fleet.record, unrelated()]
    fleet.reports = [report, report]
    fleet.bind(ALDER, ("birch", "claude", NEXT_SID, "live", None, 200, None, STARTED))

    holds(fleet.capture(), FINISHED)


def test_a_report_under_an_ssh_name_for_this_machine_is_accepted(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "studio.local")
    process = {"pid": 100, "startedAt": STARTED, "host": "studio.local"}
    fleet.record = {**fleet.record, "remoteHost": "someone@studio", "process": process}

    holds(fleet.capture(), FINISHED)


def test_rows_are_copied_byte_for_byte(fleet: Fleet) -> None:
    compact = json.dumps(PROMPT, separators=(",", ":")).encode()
    spaced = b"  " + json.dumps(PROMPT).encode() + b"\r\n"
    raw = json.dumps({"type": "system", "text": "h\u00e9\u2028"}, ensure_ascii=False).encode()
    content = compact + b"\n" + spaced + raw + b"\n" + lines(said("m1"))
    fleet.write(content)

    holds(fleet.capture(), content)


def test_the_cut_follows_where_each_message_ends(fleet: Fleet) -> None:
    content = lines(said("m3"), said("m4"), said("m3"))
    fleet.write(content)

    holds(fleet.capture(), content)


def test_each_capture_gets_its_own_directory(fleet: Fleet) -> None:
    first, second = fleet.capture(), fleet.capture()

    assert first.path.parent != second.path.parent
    holds(first, FINISHED)
    holds(second, FINISHED)


@pytest.mark.skipif(sys.platform != "darwin", reason="inherited ACLs are a macOS matter")
def test_an_access_list_on_the_parent_does_not_reach_the_copy(fleet: Fleet) -> None:
    grant = "everyone allow read,list,search,file_inherit,directory_inherit"
    subprocess.run(["/bin/chmod", "+a", grant, str(fleet.parent)], check=True)

    captured = fleet.capture()

    listing = subprocess.run(
        ["/bin/ls", "-lde", str(captured.path.parent), str(captured.path)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert len(listing.stdout.splitlines()) == 2


def test_discard_removes_the_copy_and_its_directory(fleet: Fleet) -> None:
    captured = fleet.capture()

    discard(captured)
    discard(captured)

    fleet.left_nothing()


def test_discard_removes_nothing_it_did_not_create(fleet: Fleet) -> None:
    captured = fleet.capture()
    other = captured.path.parent / "other"
    other.write_text("kept")

    with pytest.raises(OSError, match="not empty"):
        discard(captured)

    assert list(captured.path.parent.iterdir()) == [other]


@pytest.mark.parametrize(
    "unfinished",
    [
        said("s1", side=True),
        calls("s1", "s-t1", side=True),
        calls("m3", "t3"),
        said("m3", stop=None),
        {**said("m3"), "type": "user"},
        {**said("m3"), "type": "progress"},
    ],
)
def test_rows_that_finish_no_main_turn_are_left_out(fleet: Fleet, unfinished: Row) -> None:
    fleet.write(FINISHED + lines(unfinished))

    holds(fleet.capture(), FINISHED)


def test_a_sidechain_call_without_a_result_does_not_block_the_turn(fleet: Fleet) -> None:
    content = lines(calls("s1", "s-t1", side=True), PROMPT, said("m1"))
    fleet.write(content)

    holds(fleet.capture(), content)


def test_a_later_row_of_the_same_message_returns_to_the_turn_before(fleet: Fleet) -> None:
    fleet.write(FINISHED + lines(PROMPT, said("m3"), said("m3", stop=None)))

    holds(fleet.capture(), FINISHED)


def test_the_last_row_of_a_message_with_several_rows_is_the_cut(fleet: Fleet) -> None:
    content = FINISHED + lines(said("m3"), {"type": "system"}, said("m3"))
    fleet.write(content + lines(*BOOKKEEPING))

    holds(fleet.capture(), content)


def test_a_copy_ending_after_the_thinking_row_returns_to_the_turn_before(fleet: Fleet) -> None:
    answer = json.dumps(said("m3")).encode()
    fleet.write(FINISHED + lines(PROMPT, thought("m3")) + answer[:40])

    holds(fleet.capture(), FINISHED)


def test_a_thinking_row_and_its_answer_are_copied_whole(fleet: Fleet) -> None:
    content = FINISHED + lines(PROMPT, thought("m3"), said("m3"))
    fleet.write(content + lines(*BOOKKEEPING))

    holds(fleet.capture(), content)


@pytest.mark.parametrize("kind", ["thinking", "redacted_thinking"])
def test_a_message_with_nothing_but_thinking_finishes_no_turn(fleet: Fleet, kind: str) -> None:
    fleet.write(FINISHED + lines(PROMPT, thought("m3", kind), *BOOKKEEPING))

    holds(fleet.capture(), FINISHED)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        lines(PROMPT, calls("m1", "t1"), result("t1")),
        lines(said("m1"), said("m1", stop=None)),
        json.dumps(said("m1")).encode(),
        lines(said("s1", side=True)),
        lines(PROMPT, thought("m1"), thought("m1", "redacted_thinking")),
        lines(assistant("m1")),
        lines({"type": "assistant", "message": {"stop_reason": "end_turn"}}),
    ],
)
def test_a_session_without_a_completed_turn_is_refused(fleet: Fleet, content: bytes) -> None:
    fleet.write(content)

    fleet.refused(Reason.NO_COMPLETED_TURN)


@pytest.mark.parametrize(
    "content",
    [
        lines(calls("m1", "t1"), said("m2")),
        lines(calls("m1", "t1"), said("m2"), result("t1")),
        lines(calls("m1", "t1"), calls("m1", "t2"), result("t2"), said("m2")),
        lines(calls("m1", "t1"), result("t1", side=True), said("m2")),
        lines(assistant("m1", {"type": "tool_use", "id": "t1"})),
    ],
)
def test_a_call_without_a_result_before_the_cut_is_refused(fleet: Fleet, content: bytes) -> None:
    fleet.write(content)

    fleet.refused(Reason.UNANSWERED_TOOL_CALL)


@pytest.mark.parametrize(
    "broken",
    [b"{" + MARKER.encode() + b"\n", b"[1]\n", b"\n", b"\xff\n", b"[" * 100_000 + b"\n"],
    ids=["cut off", "array", "blank", "not utf-8", "too deep"],
)
@pytest.mark.parametrize("before", [True, False])
def test_a_complete_line_that_is_no_object_is_refused_anywhere(
    fleet: Fleet, broken: bytes, before: bool
) -> None:
    fleet.write(broken + FINISHED if before else FINISHED + broken)

    refusal = fleet.refused(Reason.UNREADABLE_ROW)

    assert MARKER not in str(refusal)
    assert refusal.__context__ is None


def test_a_cut_past_the_size_limit_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.write(lines(said("m1"), PROMPT, said("m2")))
    monkeypatch.setattr(claude_capture, "MAX_BYTES", fleet.transcript.stat().st_size - 1)

    fleet.refused(Reason.TOO_LARGE)


def test_a_transcript_of_127_mib_is_copied_and_one_of_129_is_not(fleet: Fleet) -> None:
    def padded(mebibytes: int) -> bytes:
        return b'{"type":"padding","text":"' + b"x" * (mebibytes << 20) + b'"}\n' + FINISHED

    fleet.write(padded(129))
    fleet.refused(Reason.TOO_LARGE)
    fleet.write(padded(127))
    assert fleet.capture().size == len(padded(127))


def test_a_line_longer_than_the_limit_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.write(FINISHED + b'{"type":"' + b"x" * 2000)
    monkeypatch.setattr(claude_capture, "MAX_BYTES", 1000)

    fleet.refused(Reason.TOO_LARGE)


def test_only_the_copy_counts_toward_the_size_limit(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.write(FINISHED + lines(*[PROMPT] * 100))
    monkeypatch.setattr(claude_capture, "MAX_BYTES", len(FINISHED))

    holds(fleet.capture(), FINISHED)


def test_rows_past_the_size_limit_are_not_written_out(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.write(FINISHED + lines(*[PROMPT] * 4000))
    monkeypatch.setattr(claude_capture, "MAX_BYTES", len(FINISHED))
    sizes: list[int] = []
    real = claude_capture.Turns.cut

    def measured(turns: claude_capture.Turns) -> session_capture.Cut:
        sizes.extend(path.stat().st_size for path in fleet.parent.rglob("*.jsonl"))
        return real(turns)

    monkeypatch.setattr(claude_capture.Turns, "cut", measured)

    holds(fleet.capture(), FINISHED)

    assert len(sizes) == 1
    assert sizes[0] <= len(FINISHED)


@pytest.mark.parametrize(
    ("appended", "expected"),
    [
        (lines(PROMPT) + b'{"type":"assist', FINISHED),
        (lines(PROMPT, said("m3")), FINISHED + lines(PROMPT, said("m3"))),
    ],
)
def test_an_append_during_the_copy_is_not_an_error(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, appended: bytes, expected: bytes
) -> None:
    during_copy(monkeypatch, lambda: append(fleet.transcript, appended))

    holds(fleet.capture(), expected)


def replace(path: Path) -> None:
    other = path.with_name("other")
    other.write_bytes(path.read_bytes())
    other.replace(path)


def rewrite(path: Path) -> None:
    content = path.read_bytes().replace(b"hook_success", b"hook_changed")
    with path.open("r+b") as out:
        out.write(content)


@pytest.mark.parametrize(
    "change",
    [
        replace,
        rewrite,
        Path.unlink,
        lambda path: os.truncate(path, 10),
    ],
)
def test_a_transcript_that_changes_under_the_copy_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], None]
) -> None:
    during_copy(monkeypatch, lambda: change(fleet.transcript))

    fleet.refused(Reason.TRANSCRIPT_CHANGED)


def test_a_transcript_swapped_for_a_link_to_itself_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    def swap() -> None:
        kept = fleet.transcript.rename(fleet.transcript.with_name("kept"))
        fleet.transcript.symlink_to(kept)

    during_copy(monkeypatch, swap)

    fleet.refused(Reason.TRANSCRIPT_CHANGED)


def test_the_copy_is_private_while_it_is_written(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    modes: list[int] = []
    during_copy(
        monkeypatch,
        lambda: modes.extend(
            stat.S_IMODE(path.stat().st_mode) for path in fleet.parent.rglob("*.jsonl")
        ),
    )
    previous = os.umask(0)
    try:
        fleet.capture()
    finally:
        os.umask(previous)

    assert modes == [0o600]


def test_a_file_already_at_the_copy_path_is_not_written_over(tmp_path: Path) -> None:
    taken = tmp_path / "transcript.jsonl"
    taken.write_text("kept")

    with pytest.raises(FileExistsError):
        session_capture.seal(
            (session_capture.Part(taken, os.lstat(taken), io.BytesIO(FINISHED)),),
            taken,
            session_capture.SingleTracker(claude_capture.Turns()),
            claude_capture.MAX_BYTES,
        )

    assert taken.read_text() == "kept"


def test_a_transcript_that_shrinks_behind_the_cut_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.write(FINISHED + lines(*[PROMPT] * 4000))
    during_copy(monkeypatch, lambda: os.truncate(fleet.transcript, 200_000))

    fleet.refused(Reason.TRANSCRIPT_CHANGED)


def test_a_transcript_that_shrinks_below_what_was_read_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = session_capture.still_holds

    def shrunk(item: session_capture.CopiedPart) -> bool:
        os.truncate(fleet.transcript, item.opened.st_size)
        return real(item)

    during_copy(monkeypatch, lambda: append(fleet.transcript, lines(*[PROMPT] * 4000)))
    monkeypatch.setattr(session_capture, "still_holds", shrunk)

    fleet.refused(Reason.TRANSCRIPT_CHANGED)


def test_an_interrupted_copy_leaves_nothing(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt() -> None:
        raise KeyboardInterrupt

    during_copy(monkeypatch, interrupt)

    with pytest.raises(KeyboardInterrupt):
        fleet.capture()

    fleet.left_nothing()


@pytest.mark.parametrize(
    "change", ["identity", "transcript", "gone", "binding", "process", "resumed", "unreadable"]
)
def test_a_session_that_changes_during_the_copy_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    moved = fleet.transcript.parent / "moved"
    moved.mkdir()
    (moved / fleet.transcript.name).write_bytes(FINISHED)

    def resumed() -> None:
        fleet.bind(("alder", "claude", SID, "live", PLACE, 101, None, STARTED))
        fleet.record = {**fleet.record, "process": {"pid": 101, "startedAt": STARTED}}
        monkeypatch.setattr(session_capture, "processes", lambda: {101: RUNNING[100]})

    def unreadable() -> None:
        (fleet.root / "state/bellhop/bellhop.sqlite").unlink()

    later: dict[str, Callable[[], object]] = {
        "identity": lambda: fleet.reports.append([fleet.session(fleet.transcript, NEXT_SID)]),
        "transcript": lambda: fleet.reports.append([fleet.session(moved / fleet.transcript.name)]),
        "gone": lambda: fleet.reports.append([]),
        "binding": fleet.bind,
        "process": lambda: monkeypatch.setattr(session_capture, "processes", dict),
        "resumed": resumed,
        "unreadable": unreadable,
    }
    during_copy(monkeypatch, later[change])

    fleet.refused(Reason.SESSION_CHANGED)


def test_a_process_that_exits_while_the_reporter_answers_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = dict(RUNNING)
    asked: list[Sequence[str]] = []

    def run(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        asked.append(argv)
        if len(asked) == 2:
            del table[100]
        return fleet.run(argv)

    monkeypatch.setattr(session_capture, "processes", lambda: dict(table))

    fleet.refused(Reason.SESSION_CHANGED, run=run)


def test_a_reporter_problem_after_the_copy_still_says_to_try_again(fleet: Fleet) -> None:
    fleet.problems = [[], ["an old record"]]

    fleet.refused(Reason.REPORTER_PROBLEMS)


def test_one_bad_record_beside_the_sessions_own_is_refused(fleet: Fleet) -> None:
    fleet.reports = [[fleet.record, {"protocol": 2}]]

    refusal = fleet.refused(Reason.REPORTER_PROBLEMS)

    assert str(refusal).endswith("First: the reporter returned an invalid session")


def test_a_reporter_problem_is_refused_with_its_first_words(fleet: Fleet) -> None:
    fleet.problems = [["stale\x1b record " + "y" * 500, "second"]]

    message = str(fleet.refused(Reason.REPORTER_PROBLEMS))

    assert "try again" in message
    assert message.endswith("First: stale? record " + "y" * 186)


@pytest.mark.parametrize(
    ("status", "printed"),
    [
        (None, ""),
        (1, envelope()),
        (0, "not json"),
        (0, json.dumps({"protocol": 2, "sessions": [], "problems": []})),
    ],
    ids=["missing", "failed", "not json", "other protocol"],
)
def test_a_reporter_that_cannot_answer_is_not_said_to_clear(
    fleet: Fleet, status: int | None, printed: str
) -> None:
    def broken(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        if status is None:
            raise FileNotFoundError(argv[0])
        return subprocess.CompletedProcess(list(argv), status, printed, "")

    refusal = fleet.refused(Reason.UNVERIFIED, run=broken)

    assert "try again" not in str(refusal)


@pytest.mark.parametrize(
    ("bindings", "reason"),
    [
        ((), Reason.NOT_RUNNING),
        ((("alder", "codex", SID, "live", PLACE, 7, 100, STARTED),), Reason.NOT_CLAUDE),
        ((("alder", "claude", None, "live", PLACE, 100, None, STARTED),), Reason.UNVERIFIED),
        ((("alder", "claude", SID, "live", PLACE, None, None, STARTED),), Reason.UNVERIFIED),
        (
            (("alder", "claude", SID, "live", PLACE, 100, None, "2027-01-15T06:00:00Z"),),
            Reason.UNVERIFIED,
        ),
        ((("alder", "claude", SID, "live", PLACE, 999, None, STARTED),), Reason.UNVERIFIED),
        (
            (ALDER, ("birch", "claude", SID, "live", None, 200, None, STARTED)),
            Reason.UNVERIFIED,
        ),
        (
            (ALDER, ("birch", "claude", NEXT_SID, "live", None, 100, None, STARTED)),
            Reason.UNVERIFIED,
        ),
    ],
)
def test_a_binding_that_is_not_one_live_claude_process_is_refused(
    fleet: Fleet, bindings: tuple[Bound, ...], reason: Reason
) -> None:
    fleet.bind(*bindings)

    fleet.refused(reason)


@pytest.mark.parametrize(
    "binding",
    [
        ("alder", "claude", SID, "live", PLACE, 999, None, STARTED),
        ("alder", "claude", SID, "live", PLACE, 100, None, "2027-01-15T06:00:00Z"),
    ],
    ids=["gone", "pid reused"],
)
def test_an_agent_whose_process_has_ended_is_not_running(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, binding: Bound
) -> None:
    fleet.bind(binding)
    table = {**RUNNING, os.getpid(): Process(1, BEGAN, "slimemold")}
    monkeypatch.setattr(session_capture, "processes", lambda: table)

    fleet.refused(Reason.NOT_RUNNING)


def test_an_ended_process_is_reported_whatever_the_reporter_says(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.problems = [["an old record"]]
    table = {os.getpid(): Process(1, BEGAN, "slimemold")}
    monkeypatch.setattr(session_capture, "processes", lambda: table)

    fleet.refused(Reason.NOT_RUNNING)


@pytest.mark.parametrize("broken", ["bindings", "schema", "processes"])
def test_evidence_that_cannot_be_read_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    path = fleet.root / "state/bellhop/bellhop.sqlite"
    if broken == "bindings":
        path.unlink()
    elif broken == "schema":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE meta SET value = '99'")
    else:

        def failing() -> dict[int, Process]:
            raise subprocess.CalledProcessError(1, "ps")

        monkeypatch.setattr(session_capture, "processes", failing)

    fleet.refused(Reason.UNVERIFIED)


@pytest.mark.parametrize(
    "changes",
    [
        [],
        [{}, {}],
        [{}, {"session": {"id": NEXT_SID}}],
        [{"session": {"id": NEXT_SID}}],
        [{"agent": "codex"}],
        [{"running": False}],
        [{"remoteHost": "someone@elsewhere"}],
        [{"process": {"pid": 100, "startedAt": "2027-01-15T06:00:00Z"}}],
        [{"tmux": {"socket": "/srv/tmux/main", "sessionName": "alder", "pane": "%9"}}],
    ],
)
def test_a_report_that_does_not_match_the_binding_is_refused(
    fleet: Fleet, changes: list[Row]
) -> None:
    fleet.reports = [[{**fleet.record, **change} for change in changes]]

    fleet.refused(Reason.UNVERIFIED)


def linked(path: Path, target: Path) -> Path:
    path.symlink_to(target)
    return path


def elsewhere(fleet: Fleet, case: str) -> str:
    name = fleet.transcript.name
    outside = fleet.root / "outside"
    outside.mkdir()
    (outside / name).write_bytes(FINISHED)
    other = fleet.transcript.with_name(f"{NEXT_SID}.jsonl")
    other.write_bytes(FINISHED)
    folder = fleet.transcript.parent / "folder"
    folder.mkdir()
    path: Path | str
    match case:
        case "outside":
            path = outside / name
        case "other name":
            path = other
        case "link to other name":
            fleet.transcript.unlink()
            path = linked(fleet.transcript, other)
        case "link under another name":
            path = linked(folder / "alias.jsonl", fleet.transcript)
        case "link out of the home":
            path = linked(folder / name, outside / name)
        case "linked directory out of the home":
            path = linked(folder / "linked", outside) / name
        case "relative":
            path = os.path.relpath(fleet.transcript)
        case "missing":
            path = folder / name
        case "nul":
            path = f"{folder}\x00/{name}"
        case "lone surrogate":
            path = f"{folder}\ud800/{name}"
        case "fifo":
            path = folder / name
            os.mkfifo(path)
        case _:
            raise AssertionError(case)
    return str(path)


@pytest.mark.parametrize(
    "case",
    [
        "outside",
        "other name",
        "link to other name",
        "link under another name",
        "link out of the home",
        "linked directory out of the home",
        "relative",
        "missing",
        "nul",
        "lone surrogate",
        "fifo",
    ],
)
@pytest.mark.usefixtures("deadline")
def test_a_transcript_path_that_is_not_the_sessions_own_file_is_refused(
    fleet: Fleet, case: str
) -> None:
    fleet.record = fleet.session(elsewhere(fleet, case))

    fleet.refused(Reason.TRANSCRIPT_PATH)


def test_a_report_without_a_transcript_path_is_refused(fleet: Fleet) -> None:
    fleet.record = session_record(session={"id": SID})

    fleet.refused(Reason.TRANSCRIPT_PATH)


def test_a_claude_home_reached_through_a_link_is_accepted(fleet: Fleet) -> None:
    fleet.homes["claude"] = linked(fleet.root / "claude-link", fleet.homes["claude"])

    holds(fleet.capture(), FINISHED)


@pytest.mark.parametrize(
    "case",
    [
        "claude",
        "codex",
        "pi",
        "below",
        "linked parent",
        "linked home",
        "missing",
        "file",
        "nul",
        "lone surrogate",
    ],
)
def test_an_unusable_destination_is_refused(fleet: Fleet, case: str) -> None:
    below = fleet.homes["codex"] / "kept"
    below.mkdir()
    taken = fleet.root / "file"
    taken.write_text("")
    match case:
        case "below":
            parent = below
        case "linked parent":
            parent = linked(fleet.root / "link", below)
        case "linked home":
            fleet.homes["pi"] = linked(fleet.root / "pi-link", fleet.parent)
            parent = fleet.parent
        case "missing":
            parent = fleet.root / "absent"
        case "file":
            parent = taken
        case "nul":
            parent = fleet.root / "a\x00b"
        case "lone surrogate":
            parent = fleet.root / "a\ud800b"
        case _:
            parent = fleet.homes[case]
    before = sorted(fleet.root.rglob("*"))

    fleet.refused(Reason.DESTINATION, parent=parent)

    assert sorted(fleet.root.rglob("*")) == before


@pytest.mark.parametrize("mode", [0o770, 0o702, 0o1777, 0o500])
def test_a_parent_that_others_can_write_or_the_caller_cannot_is_refused(
    fleet: Fleet, mode: int
) -> None:
    fleet.parent.chmod(mode)

    fleet.refused(Reason.DESTINATION)

    fleet.parent.chmod(0o700)


@pytest.mark.parametrize("mode", [0o770, 0o707])
def test_a_parent_below_a_directory_others_can_write_is_refused(fleet: Fleet, mode: int) -> None:
    shared = fleet.root / "shared"
    shared.mkdir()
    parent = shared / "captures"
    parent.mkdir(mode=0o700)
    shared.chmod(mode)

    fleet.refused(Reason.DESTINATION, parent=parent)


def test_a_sticky_directory_above_the_parent_is_accepted(fleet: Fleet) -> None:
    shared = fleet.root / "shared"
    shared.mkdir()
    parent = shared / "captures"
    parent.mkdir(mode=0o700)
    shared.chmod(0o1777)

    assert fleet.capture(parent=parent).path.parent.parent == parent


@pytest.mark.parametrize("failing", ["write", "access list"])
def test_a_copy_that_cannot_be_written_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    def full(*_: object) -> None:
        if failing == "write":
            raise OSError(errno.ENOSPC, "No space left on device")
        raise subprocess.CalledProcessError(1, "chmod")

    name = "copy_through_cut" if failing == "write" else "drop_inherited_access"
    monkeypatch.setattr(session_capture, name, full)

    fleet.refused(Reason.COPY_FAILED)


def test_a_configured_home_that_does_not_exist_holds_nothing(fleet: Fleet) -> None:
    fleet.homes["pi"] = fleet.root / "never-made"

    holds(fleet.capture(), FINISHED)


def test_a_linked_parent_outside_every_home_is_used(fleet: Fleet) -> None:
    link = linked(fleet.root / "link", fleet.parent)

    captured = fleet.capture(parent=link)

    assert captured.path.parent.parent == fleet.parent


def test_allow_runs_before_opening_the_transcript(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, object]] = []
    real_open = session_capture.open_regular

    def spy_open(path: Path) -> io.BufferedReader:
        events.append(("open", path))
        return real_open(path)  # type: ignore[return-value]

    def allow(session_id: str, path: Path) -> None:
        events.append(("allow", (session_id, path)))

    monkeypatch.setattr(session_capture, "open_regular", spy_open)

    captured = capture(
        "alder", fleet.parent, fleet.homes, env=fleet.env, run=fleet.run, allow=allow
    )
    holds(captured, FINISHED)
    discard(captured)

    assert events[:2] == [("allow", (SID, fleet.transcript)), ("open", fleet.transcript)]


def test_allow_refusal_never_opens_the_transcript_or_creates_a_copy(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path] = []

    def fail_open(path: Path) -> object:
        opened.append(path)
        raise AssertionError("transcript was opened before allow check")

    def deny(session_id: str, path: Path) -> None:
        assert (session_id, path) == (SID, fleet.transcript)
        raise RuntimeError("excluded session")

    monkeypatch.setattr(session_capture, "open_regular", fail_open)
    fleet.transcript.chmod(0o000)
    try:
        with pytest.raises(RuntimeError, match="excluded session"):
            capture("alder", fleet.parent, fleet.homes, env=fleet.env, run=fleet.run, allow=deny)
    finally:
        fleet.transcript.chmod(0o600)

    assert opened == []
    fleet.left_nothing()


def _no_locate(*_args: object, **_kwargs: object) -> Located | None:
    raise AssertionError("locate must not be called when transcript is in the home")


def test_ended_capture_finds_project_transcript_without_locate_and_checks_allow_first(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    fleet.write(FINISHED)
    events: list[tuple[str, object]] = []
    real_open = session_capture.open_regular

    def spy_open(path: Path) -> io.BufferedReader:
        events.append(("open", path))
        return real_open(path)  # type: ignore[return-value]

    monkeypatch.setattr(session_capture, "open_regular", spy_open)
    ended = Ended(SID, fleet.homes["claude"], frozenset({Generation(999, int(BEGAN.timestamp()))}))
    captured = capture_ended(
        ended,
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda sid, path: events.append(("allow", (sid, path))),
        locate=_no_locate,
    )
    holds(captured, FINISHED)
    discard(captured)
    assert events[:2] == [("allow", (SID, fleet.transcript)), ("open", fleet.transcript)]


def test_ended_capture_follows_projects_symlink_within_home(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    fleet.write(FINISHED)
    home = fleet.homes["claude"]
    projects = home / "projects"
    moved = projects.rename(home / "stored-projects")
    projects.symlink_to(moved, target_is_directory=True)
    checked: list[tuple[str, Path]] = []

    captured = capture_ended(
        Ended(SID, home),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda sid, path: checked.append((sid, path)),
        locate=_no_locate,
    )
    try:
        holds(captured, FINISHED)
        assert checked == [(SID, fleet.transcript.resolve())]
    finally:
        discard(captured)


def test_ended_capture_refuses_ambiguous_project_matches(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    second = fleet.homes["claude"] / "projects/other-project" / f"{SID}.jsonl"
    second.parent.mkdir(parents=True)
    second.write_bytes(FINISHED)

    ended = Ended(SID, fleet.homes["claude"])
    with pytest.raises(Refused) as caught:
        capture_ended(
            ended,
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert caught.value.reason == Reason.TRANSCRIPT_PATH
    fleet.left_nothing()


def test_ended_capture_refuses_file_growth_or_revived_process_or_live_binding(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    real_seal = session_capture.seal

    def append_during_seal(*args: object) -> object:
        result = real_seal(*args)  # type: ignore[arg-type]
        with fleet.transcript.open("ab") as out:
            out.write(lines(said("m3")))
        return result

    monkeypatch.setattr(session_capture, "seal", append_during_seal)
    with pytest.raises(Refused) as caught:
        capture_ended(
            Ended(SID, fleet.homes["claude"]),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert caught.value.reason == Reason.TRANSCRIPT_CHANGED
    fleet.left_nothing()

    monkeypatch.setattr(session_capture, "seal", real_seal)
    monkeypatch.setattr(
        session_capture,
        "processes",
        lambda: {
            os.getpid(): Process(1, BEGAN, "python"),
            100: Process(1, BEGAN, "claude"),
        },
    )
    with pytest.raises(Refused) as revived:
        capture_ended(
            Ended(SID, fleet.homes["claude"], frozenset({Generation(100, int(BEGAN.timestamp()))})),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert revived.value.reason == Reason.SESSION_CHANGED
    fleet.left_nothing()

    fleet.bind(ALDER)
    with pytest.raises(Refused) as rebound:
        capture_ended(
            Ended(SID, fleet.homes["claude"]),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert rebound.value.reason == Reason.SESSION_CHANGED
    fleet.left_nothing()


def test_ended_capture_uses_locate_only_when_missing_from_home(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    archive = fleet.root / "archive" / f"{SID}.jsonl"
    archive.parent.mkdir()
    archive.write_bytes(FINISHED)
    fleet.transcript.unlink()

    asked: list[tuple[str, str, Path]] = []
    allowed: list[tuple[str, Path]] = []

    def locate(source: str, sid: str, home: Path, *, exact_session: bool = True) -> Located:
        assert exact_session
        asked.append((source, sid, home))
        return Located("archived", (LocatedFile(archive, "archive"),))

    captured = capture_ended(
        Ended(SID, fleet.homes["claude"]),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda sid, path: allowed.append((sid, path)),
        locate=locate,
    )
    holds(captured, FINISHED)
    discard(captured)
    assert asked == [("claude-code", SID, fleet.homes["claude"])]
    assert allowed == [(SID, archive)]


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (None, Reason.NO_COMPLETED_TURN),
        (Located("archived", ()), Reason.NO_COMPLETED_TURN),
        (Located("deleted", ()), Reason.NO_COMPLETED_TURN),
        (Located("unknown", ()), Reason.NO_COMPLETED_TURN),
        (
            Located("archived", (LocatedFile(Path("/abs/a.jsonl.zst"), "archive"),)),
            Reason.COMPRESSED_PART,
        ),
    ],
    ids=["older-rl", "archived-empty", "deleted", "unknown", "compressed"],
)
def test_ended_capture_handles_locate_non_copyable_states(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, result: Located | None, expected: Reason
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    fleet.transcript.unlink()

    with pytest.raises(Refused) as caught:
        capture_ended(
            Ended(SID, fleet.homes["claude"]),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=lambda *_a, **_k: result,
        )
    assert caught.value.reason == expected


def test_ended_capture_raises_excluded_session_on_locate_excluded_without_opening(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    fleet.transcript.unlink()

    with pytest.raises(ExcludedSession):
        capture_ended(
            Ended(SID, fleet.homes["claude"]),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: pytest.fail("allow must not run when locate says excluded"),
            locate=lambda *_a, **_k: Located("excluded", ()),
        )
