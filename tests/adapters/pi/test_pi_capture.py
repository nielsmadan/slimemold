import errno
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from sessions.test_terminal import BEGAN, STARTED, Bound, envelope, record, store
from slimemold.adapters.pi import pi_capture
from slimemold.adapters.pi.pi_capture import capture, capture_ended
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
RUNNING = {100: Process(1, BEGAN, "pi")}
PLACE = "-S /srv/tmux/main alder:%1"
ALDER: Bound = ("alder", "pi", SID, "live", PLACE, 100, None, STARTED)
AT = "2026-12-20T09:00:00.000Z"

Row = dict[str, object]


def header(sid: str = SID, version: object = 3, kind: str = "session") -> Row:
    return {
        "type": kind,
        "version": version,
        "id": sid,
        "timestamp": AT,
        "cwd": "/srv/work",
    }


def entry(entry_type: str, eid: str, parent: str | None, *, at: str = AT, **more: object) -> Row:
    return {"type": entry_type, "id": eid, "parentId": parent, "timestamp": at, **more}


def user(eid: str, parent: str | None, *, text: str = MARKER, at: str = AT) -> Row:
    message = {"role": "user", "content": text, "timestamp": 1734685200000}
    return entry("message", eid, parent, at=at, message=message)


def assistant(
    eid: str,
    parent: str | None,
    *blocks: Mapping[str, object],
    stop: str | None = "stop",
    at: str = AT,
) -> Row:
    message: dict[str, object] = {
        "role": "assistant",
        "content": list(blocks),
        "api": "anthropic-messages",
        "provider": "anthropic",
        "model": "claude-sonnet-4-5",
        "timestamp": 1734685201000,
    }
    if stop is not None:
        message["stopReason"] = stop
    return entry("message", eid, parent, at=at, message=message)


def said(eid: str, parent: str | None, *, stop: str | None = "stop", at: str = AT) -> Row:
    return assistant(eid, parent, {"type": "text", "text": MARKER}, stop=stop, at=at)


def calls(eid: str, parent: str | None, tool: str = "call_1", *, at: str = AT) -> Row:
    block = {"type": "toolCall", "id": tool, "name": "read", "arguments": {}}
    return assistant(eid, parent, block, stop="toolUse", at=at)


def tool_result(eid: str, parent: str | None, tool: str = "call_1", *, at: str = AT) -> Row:
    message = {
        "role": "toolResult",
        "toolCallId": tool,
        "toolName": "read",
        "content": [{"type": "text", "text": MARKER}],
        "isError": False,
        "timestamp": 1734685202000,
    }
    return entry("message", eid, parent, at=at, message=message)


def lines(*rows: Row) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


FINISHED = lines(
    header(),
    entry("model_change", "m0", None, provider="anthropic", modelId="claude-sonnet-4-5"),
    user("u1", "m0"),
    calls("c1", "u1", "t1"),
    tool_result("r1", "c1", "t1"),
    said("a1", "r1", at="2026-12-20T09:10:00.000Z"),
)


def session_record(**more: object) -> Row:
    fields: Row = {
        "running": True,
        "remoteHost": None,
        "process": {"pid": 100, "startedAt": STARTED},
        "tmux": {"socket": "/srv/tmux/main", "sessionName": "alder", "pane": "%1"},
    }
    return record("pi", SID, **fields | more)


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

    def session(self, transcript: Path | str | None = None, sid: str = SID) -> Row:
        path = None if transcript is None else str(transcript)
        return session_record(session={"id": sid, "transcriptPath": path})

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
    project = homes["pi"] / "sessions/--srv-work--"
    project.mkdir(parents=True)
    parent = root / "captures"
    parent.mkdir(mode=0o700)
    transcript = project / f"2026-12-20T09-00-00.000Z_{SID}.jsonl"
    transcript.write_bytes(FINISHED)
    built = Fleet(
        root,
        homes,
        transcript,
        parent,
        {"HOME": str(root), "XDG_STATE_HOME": str(root / "state")},
        {},
    )
    built.record = built.session(None)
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


def linked(path: Path, target: Path) -> Path:
    path.symlink_to(target)
    return path


def test_the_plain_case_discovers_the_file_and_copies_through_the_last_answer(
    fleet: Fleet,
) -> None:
    captured = fleet.capture()

    holds(captured, FINISHED)
    assert captured.session_id == SID
    assert captured.through == "2026-12-20T09:10:00.000Z"
    assert captured.path.suffix == ".jsonl"
    assert captured.path.parent.parent == fleet.parent
    assert fleet.transcript.read_bytes() == FINISHED


def test_a_reported_transcript_path_is_used_even_with_a_custom_name(fleet: Fleet) -> None:
    custom = fleet.homes["pi"] / "custom.jsonl"
    custom.write_bytes(FINISHED)
    fleet.transcript.unlink()
    fleet.record = fleet.session(custom)

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)


def test_rows_after_the_cut_are_left_out(fleet: Fleet) -> None:
    trailing = lines(
        entry("custom", "x1", "a1", customType="ext", data={}),
        entry("session_info", "x2", "x1", name="renamed"),
        entry("model_change", "x3", "x2", provider="openai", modelId="gpt-5"),
        entry("thinking_level_change", "x4", "x3", thinkingLevel="high"),
        entry("label", "x5", "x4", targetId="a1", label="mark"),
        entry("usage", "x6", "x5", kind="cache_warm"),
        user("u2", "x6"),
        calls("c2", "u2", "t2"),
    )
    fleet.write(FINISHED + trailing)

    captured = fleet.capture()

    holds(captured, FINISHED)
    assert captured.through == "2026-12-20T09:10:00.000Z"
    assert fleet.transcript.read_bytes() == FINISHED + trailing


def test_rows_are_copied_byte_for_byte(fleet: Fleet) -> None:
    compact = json.dumps(header(), separators=(",", ":")).encode() + b"\n"
    spaced = b"  " + json.dumps(user("u1", None)).encode() + b"\r\n"
    raw = (
        json.dumps(
            assistant("a1", "u1", {"type": "text", "text": "h\u00e9\u2028"}),
            ensure_ascii=False,
        ).encode()
        + b"\n"
    )
    content = compact + spaced + raw
    fleet.write(content)

    holds(fleet.capture(), content)


def test_the_copy_is_private_read_only_and_discarded_cleanly(fleet: Fleet) -> None:
    captured = fleet.capture()

    copy, folder = captured.path.stat(), captured.path.parent.stat()
    assert stat.S_IMODE(copy.st_mode) == 0o400
    assert (copy.st_nlink, copy.st_uid) == (1, os.geteuid())
    assert stat.S_IMODE(folder.st_mode) == 0o700
    discard(captured)
    fleet.left_nothing()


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


@pytest.mark.parametrize("stop", ["toolUse", "length", "aborted", "error", "pending", None])
def test_an_answer_not_ending_with_stop_is_not_a_cut(fleet: Fleet, stop: str | None) -> None:
    later = lines(
        user("u2", "a1"),
        said("a2", "u2", stop=stop, at="2026-12-20T09:20:00.000Z"),
    )
    fleet.write(FINISHED + later)

    captured = fleet.capture()

    holds(captured, FINISHED)
    assert captured.through == "2026-12-20T09:10:00.000Z"


@pytest.mark.parametrize(
    "blocks",
    [
        [],
        [{"type": "thinking", "thinking": MARKER}],
        [{"type": "text", "text": ""}],
        [{"type": "text", "text": "   \n\t "}],
        [{"type": "toolCall", "id": "t2", "name": "read", "arguments": {}}],
    ],
    ids=["empty", "thinking-only", "empty-text", "blank-text", "tool-call-only"],
)
def test_an_assistant_row_without_non_empty_text_is_not_a_cut(
    fleet: Fleet, blocks: list[Mapping[str, object]]
) -> None:
    later = lines(user("u2", "a1"), assistant("a2", "u2", *blocks, stop="stop"))
    fleet.write(FINISHED + later)

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)


@pytest.mark.parametrize(
    "fake",
    [
        entry(
            "custom",
            "x1",
            "a1",
            message={
                "role": "assistant",
                "stopReason": "stop",
                "content": [{"type": "text", "text": MARKER}],
            },
        ),
        entry(
            "message",
            "x1",
            "a1",
            message={
                "role": "user",
                "stopReason": "stop",
                "content": [{"type": "text", "text": MARKER}],
            },
        ),
        entry(
            "message",
            "x1",
            "a1",
            message={"role": "assistant", "stopReason": "stop", "content": MARKER},
        ),
    ],
    ids=["non-message-row", "user-role", "string-content"],
)
def test_rows_that_only_resemble_an_assistant_answer_are_not_cuts(fleet: Fleet, fake: Row) -> None:
    fleet.write(FINISHED + lines(fake))

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)


def test_thinking_plus_non_empty_text_with_stop_is_a_cut(fleet: Fleet) -> None:
    answer = assistant(
        "a2",
        "u2",
        {"type": "thinking", "thinking": "internal"},
        {"type": "text", "text": MARKER},
        stop="stop",
        at="2026-12-20T09:30:00.000Z",
    )
    content = FINISHED + lines(user("u2", "a1"), answer)
    fleet.write(content)

    captured = fleet.capture()

    holds(captured, content)
    assert captured.through == "2026-12-20T09:30:00.000Z"


def test_open_tool_calls_before_the_cut_are_not_refused_here(fleet: Fleet) -> None:
    content = lines(header(), user("u1", None), calls("c1", "u1", "t1"), said("a1", "c1"))
    fleet.write(content)

    holds(fleet.capture(), content)


def test_step_back_with_a_completed_answer_on_the_new_branch(fleet: Fleet) -> None:
    abandoned = lines(
        user("u2", "a1"),
        said("a2", "u2", at="2026-12-20T09:20:00.000Z"),
    )
    new_branch = lines(
        user("u3", "a1"),
        said("a3", "u3", at="2026-12-20T09:30:00.000Z"),
    )
    trailing = lines(entry("session_info", "s1", "a3", name="after"))
    fleet.write(FINISHED + abandoned + new_branch + trailing)

    captured = fleet.capture()

    holds(captured, FINISHED + abandoned + new_branch)
    assert captured.through == "2026-12-20T09:30:00.000Z"


def test_step_back_without_a_completed_answer_ends_at_the_branch_point_not_the_abandoned_answer(
    fleet: Fleet,
) -> None:
    abandoned = lines(
        user("u2", "a1"),
        said("a2", "u2", at="2026-12-20T09:20:00.000Z"),
    )
    new_branch = lines(
        entry("branch_summary", "b1", "a1", fromId="a2", summary="left branch"),
        user("u3", "b1"),
        calls("c3", "u3", "t3"),
    )
    fleet.write(FINISHED + abandoned + new_branch)

    captured = fleet.capture()

    holds(captured, FINISHED)
    assert captured.through == "2026-12-20T09:10:00.000Z"


@pytest.mark.parametrize("parent", ["u1", None], ids=["before-first-answer", "new-root"])
def test_step_back_to_a_branch_with_no_completed_answer_is_refused(
    fleet: Fleet, parent: str | None
) -> None:
    content = lines(
        header(),
        user("u1", None),
        said("a1", "u1"),
        user("u2", parent),
    )
    fleet.write(content)

    fleet.refused(Reason.NO_COMPLETED_TURN)


def test_a_last_line_still_being_written_is_ignored(fleet: Fleet) -> None:
    abandoned = lines(user("u2", "a1"), said("a2", "u2"))
    partial = json.dumps(user("u3", "a1")).encode()[:-10]
    fleet.write(FINISHED + abandoned + partial)

    holds(fleet.capture(), FINISHED + abandoned)


def test_a_partial_line_after_a_step_back_keeps_the_step_back_branch(fleet: Fleet) -> None:
    abandoned = lines(user("u2", "a1"), said("a2", "u2"))
    stepped = lines(user("u3", "a1"))
    partial = json.dumps(said("a3", "u3")).encode()[:-5]
    fleet.write(FINISHED + abandoned + stepped + partial)

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)


@pytest.mark.parametrize(
    "rows",
    [
        [header(), user("u1", "missing"), said("a1", "u1")],
        [header(), user("u1", None), said("a1", "u1"), user("u2", "missing")],
        [header(), user("u1", None), said("a1", "u1"), said("a1", "u1")],
        [
            header(),
            user("u1", None),
            said("a1", "u1"),
            user("x1", "a1"),
            user("x1", "a1"),
            user("u2", "a1"),
        ],
        [header(), user("u1", "u1"), said("a1", "u1")],
        [header(), user("u1", "a1"), said("a1", "u1")],
        [header(), user("u1", "u2"), user("u2", None), said("a1", "u1")],
        [header(), user("u1", None), said("a1", "u1"), {"type": "message", "parentId": "a1"}],
        [header(), user("u1", None), said("a1", "u1"), {"type": "message", "id": "u2"}],
        [
            header(),
            user("u1", None),
            said("a1", "u1"),
            {"type": "message", "id": "u2", "parentId": 123},
        ],
        [
            header(),
            user("u1", None),
            said("a1", "u1"),
            {"type": "message", "id": "u2", "parentId": ""},
        ],
        [header(), user("u1", None), said("a1", "u1"), {**header(), "parentId": "a1"}],
        [header(), user("u1", None), {"type": "message", "id": "bad"}, said("a1", "bad")],
    ],
    ids=[
        "missing-parent-before-cut",
        "missing-parent-at-leaf",
        "repeated-id-active",
        "repeated-id-abandoned",
        "self-cycle",
        "two-node-cycle",
        "forward-parent",
        "missing-id-at-leaf",
        "missing-parentId-at-leaf",
        "non-string-parentId",
        "empty-parentId",
        "second-session-header-active",
        "missing-parentId-mid-chain",
    ],
)
def test_a_broken_chain_is_refused(fleet: Fleet, rows: list[Row]) -> None:
    fleet.write(lines(*rows))

    refusal = fleet.refused(Reason.BROKEN_CHAIN)

    assert MARKER not in str(refusal)
    assert refusal.__context__ is None


@pytest.mark.parametrize(
    "damaged",
    [
        [user("x1", "missing")],
        [user("x1", "x2"), user("x2", "x1")],
        [{"type": "message", "parentId": "a1"}],
        [{"type": "message", "id": "x1"}],
    ],
    ids=["missing-parent", "cycle", "missing-id", "missing-parentId"],
)
def test_a_damaged_row_off_the_active_branch_does_not_block_capture(
    fleet: Fleet, damaged: list[Row]
) -> None:
    fleet.write(FINISHED + lines(*damaged, user("u2", "a1")))

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)


@pytest.mark.parametrize(
    "content",
    [
        lines(header()),
        lines(header(), user("u1", None)),
        lines(header(), user("u1", None), calls("c1", "u1", "t1"), tool_result("r1", "c1", "t1")),
        lines(header(), user("u1", None), said("a1", "u1", stop="aborted")),
        lines(header(), user("u1", None), said("a1", "u1", stop="error")),
        lines(header(), user("u1", None), said("a1", "u1", stop="length")),
        lines(
            header(), user("u1", None), assistant("a1", "u1", {"type": "thinking", "thinking": "x"})
        ),
        lines(header(), user("u1", None), assistant("a1", "u1", {"type": "text", "text": ""})),
        lines(header(), user("u1", None)) + json.dumps(said("a1", "u1")).encode(),
    ],
)
def test_a_session_without_a_completed_answer_is_refused(fleet: Fleet, content: bytes) -> None:
    fleet.write(content)

    fleet.refused(Reason.NO_COMPLETED_TURN)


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


@pytest.mark.parametrize(
    "content",
    [
        b"",
        json.dumps(header()).encode(),
        lines(header(sid=NEXT_SID), user("u1", None), said("a1", "u1")),
        lines(header(version=2), user("u1", None), said("a1", "u1")),
        lines(header(version="3"), user("u1", None), said("a1", "u1")),
        lines(header(version=True), user("u1", None), said("a1", "u1")),
        lines(header(version=3.0), user("u1", None), said("a1", "u1")),
        lines(header(kind="message"), user("u1", None), said("a1", "u1")),
        lines(user("u1", None), said("a1", "u1")),
    ],
    ids=[
        "empty",
        "partial-header",
        "wrong-sid",
        "version-2",
        "version-str",
        "version-bool",
        "version-float",
        "wrong-type",
        "missing-header",
    ],
)
def test_an_invalid_session_header_is_refused(fleet: Fleet, content: bytes) -> None:
    fleet.write(content)

    refusal = fleet.refused(Reason.TRANSCRIPT_PATH)

    assert "Pi" in str(refusal)
    assert "Claude" not in str(refusal)
    assert MARKER not in str(refusal)
    assert refusal.__context__ is None


def test_discovery_reports_no_completed_turn_when_file_or_sessions_dir_does_not_exist_yet(
    fleet: Fleet,
) -> None:
    fleet.transcript.unlink()

    fleet.refused(Reason.NO_COMPLETED_TURN)

    (fleet.homes["pi"] / "sessions/--srv-work--").rmdir()
    (fleet.homes["pi"] / "sessions").rmdir()

    fleet.refused(Reason.NO_COMPLETED_TURN)


def test_discovery_ignores_other_session_ids_and_refuses_duplicates(fleet: Fleet) -> None:
    other_dir = fleet.homes["pi"] / "sessions/--srv-other--"
    other_dir.mkdir()
    (other_dir / f"2026-12-20T09-00-00.000Z_{NEXT_SID}.jsonl").write_bytes(FINISHED)

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)

    (other_dir / f"2026-12-20T10-00-00.000Z_{SID}.jsonl").write_bytes(FINISHED)

    fleet.refused(Reason.TRANSCRIPT_PATH)


@pytest.mark.parametrize(
    "case",
    [
        "discovered-link-inside",
        "discovered-link-outside",
        "sessions-link-outside",
    ],
)
@pytest.mark.usefixtures("deadline")
def test_unusable_discovered_paths_and_symlinks_are_refused(fleet: Fleet, case: str) -> None:
    outside = fleet.root / "outside"
    outside.mkdir()
    outside_file = outside / fleet.transcript.name
    outside_file.write_bytes(FINISHED)
    folder = fleet.transcript.parent
    match case:
        case "discovered-link-inside":
            real = fleet.homes["pi"] / "kept.jsonl"
            real.write_bytes(FINISHED)
            fleet.transcript.unlink()
            linked(fleet.transcript, real)
        case "discovered-link-outside":
            fleet.transcript.unlink()
            linked(fleet.transcript, outside_file)
        case "sessions-link-outside":
            fleet.transcript.unlink()
            folder.rmdir()
            sessions = fleet.homes["pi"] / "sessions"
            sessions.rmdir()
            linked(sessions, outside)
        case _:
            raise AssertionError(case)

    refusal = fleet.refused(Reason.TRANSCRIPT_PATH)

    assert "Pi" in str(refusal)
    assert "Claude" not in str(refusal)


@pytest.mark.usefixtures("deadline")
def test_discovered_dir_link_outside_is_not_followed(fleet: Fleet) -> None:
    outside = fleet.root / "outside"
    outside.mkdir()
    (outside / fleet.transcript.name).write_bytes(FINISHED)
    fleet.transcript.unlink()
    linked(fleet.homes["pi"] / "sessions/linked-outside", outside)

    fleet.refused(Reason.NO_COMPLETED_TURN)


@pytest.mark.parametrize(
    "case",
    [
        "outside",
        "outside-missing",
        "link-inside",
        "link-outside",
        "dangling-link",
        "dir-link-outside",
        "dir-link-outside-missing",
        "under-file",
        "relative",
        "dotdot",
        "directory",
        "nul",
        "lone-surrogate",
        "fifo",
        "empty",
        "non-string",
    ],
)
@pytest.mark.usefixtures("deadline")
def test_unusable_reported_paths_and_symlinks_are_refused(fleet: Fleet, case: str) -> None:
    outside = fleet.root / "outside"
    outside.mkdir()
    outside_file = outside / fleet.transcript.name
    outside_file.write_bytes(FINISHED)
    folder = fleet.transcript.parent
    fifo = folder / "pipe.jsonl"
    if case == "fifo":
        os.mkfifo(fifo)
    regular_parent = folder / "not-a-dir"
    regular_parent.write_text("")
    paths: dict[str, object] = {
        "outside": str(outside_file),
        "outside-missing": str(outside / "absent.jsonl"),
        "link-inside": str(linked(folder / "alias.jsonl", fleet.transcript)),
        "link-outside": str(linked(folder / "escape.jsonl", outside_file)),
        "dangling-link": str(linked(folder / "dangling.jsonl", folder / "absent.jsonl")),
        "dir-link-outside": str(linked(folder / "linked", outside) / fleet.transcript.name),
        "dir-link-outside-missing": str(
            linked(folder / "linked-missing", outside) / "absent.jsonl"
        ),
        "under-file": str(regular_parent / "absent.jsonl"),
        "relative": os.path.relpath(fleet.transcript),
        "dotdot": f"{folder}/..",
        "directory": str(folder),
        "nul": f"{folder}\x00/{fleet.transcript.name}",
        "lone-surrogate": f"{folder}\ud800/{fleet.transcript.name}",
        "fifo": str(fifo),
        "empty": "",
        "non-string": 123,
    }
    fleet.record = session_record(session={"id": SID, "transcriptPath": paths[case]})

    refusal = fleet.refused(Reason.TRANSCRIPT_PATH)

    assert "Pi" in str(refusal)
    assert "Claude" not in str(refusal)


@pytest.mark.parametrize(
    "subpath", ["sessions/--srv-work--/absent.jsonl", "sessions/new-cwd/a.jsonl"]
)
def test_reported_missing_file_inside_pi_home_means_no_completed_turn(
    fleet: Fleet, subpath: str
) -> None:
    fleet.record = fleet.session(fleet.homes["pi"] / subpath)

    fleet.refused(Reason.NO_COMPLETED_TURN)


def test_a_pi_home_reached_through_a_link_is_accepted(fleet: Fleet) -> None:
    fleet.homes["pi"] = linked(fleet.root / "pi-link", fleet.homes["pi"])

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)


@pytest.mark.usefixtures("deadline")
def test_a_fifo_with_pending_data_is_refused_as_unusable_path(fleet: Fleet) -> None:
    fifo = fleet.transcript.parent / "live.jsonl"
    os.mkfifo(fifo)
    fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(fd, FINISHED)
        fleet.record = fleet.session(fifo)
        fleet.refused(Reason.TRANSCRIPT_PATH)
    finally:
        os.close(fd)


@pytest.mark.usefixtures("deadline")
def test_a_symlink_cycle_inside_sessions_is_not_followed(fleet: Fleet) -> None:
    linked(fleet.homes["pi"] / "sessions/loop", fleet.homes["pi"] / "sessions")

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)


def test_a_transcript_of_127_mib_is_copied_and_one_of_129_is_not(fleet: Fleet) -> None:
    def padded(mebibytes: int) -> bytes:
        pad = entry("custom", "p1", None, customType="pad", data="x" * (mebibytes << 20))
        return lines(header(), pad, user("u1", "p1"), said("a1", "u1"))

    fleet.write(padded(129))
    fleet.refused(Reason.TOO_LARGE)
    fleet.write(padded(127))
    assert fleet.capture().size == len(padded(127))


def test_a_cut_past_the_limit_is_refused_and_trailing_rows_past_the_limit_are_not_written(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = lines(user("u2", "a1"), said("a2", "u2"))
    fleet.write(FINISHED + extra)
    monkeypatch.setattr(pi_capture, "MAX_BYTES", len(FINISHED))

    fleet.refused(Reason.TOO_LARGE)

    trailing = lines(
        *[entry("custom", f"pad{i}", "a1" if i == 0 else f"pad{i - 1}") for i in range(400)]
    )
    fleet.write(FINISHED + trailing)
    sizes: list[int] = []
    real = pi_capture.Turns.cut

    def measured(turns: pi_capture.Turns) -> session_capture.Cut:
        sizes.extend(path.stat().st_size for path in fleet.parent.rglob("*.jsonl"))
        return real(turns)

    monkeypatch.setattr(pi_capture.Turns, "cut", measured)

    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)

    assert len(sizes) == 1
    assert sizes[0] <= len(FINISHED)


def test_a_single_line_over_the_limit_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.write(FINISHED + b'{"type":"custom","data":"' + b"x" * 2000)
    monkeypatch.setattr(pi_capture, "MAX_BYTES", 1000)

    fleet.refused(Reason.TOO_LARGE)


def replace_file(path: Path) -> None:
    other = path.with_name("other")
    other.write_bytes(path.read_bytes())
    other.replace(path)


def rewrite_file(path: Path) -> None:
    content = path.read_bytes().replace(b"claude-sonnet-4-5", b"claude-sonnet-4-6")
    with path.open("r+b") as out:
        out.write(content)


@pytest.mark.parametrize(
    "change",
    [
        replace_file,
        rewrite_file,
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


def test_an_append_during_the_copy_is_not_an_error(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    added = lines(user("u2", "a1"), said("a2", "u2"))
    during_copy(monkeypatch, lambda: append(fleet.transcript, added))

    holds(fleet.capture(), FINISHED + added)


@pytest.mark.parametrize(
    "change", ["identity", "transcript", "gone", "binding", "process", "resumed"]
)
def test_a_session_that_changes_during_the_copy_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    def resumed() -> None:
        fleet.bind(("alder", "pi", SID, "live", PLACE, 101, None, STARTED))
        fleet.record = {**fleet.record, "process": {"pid": 101, "startedAt": STARTED}}
        monkeypatch.setattr(session_capture, "processes", lambda: {101: RUNNING[100]})

    later: dict[str, Callable[[], object]] = {
        "identity": lambda: fleet.reports.append([fleet.session(None, NEXT_SID)]),
        "transcript": lambda: fleet.reports.append([fleet.session(fleet.transcript)]),
        "gone": lambda: fleet.reports.append([]),
        "binding": fleet.bind,
        "process": lambda: monkeypatch.setattr(session_capture, "processes", dict),
        "resumed": resumed,
    }
    during_copy(monkeypatch, later[change])

    fleet.refused(Reason.SESSION_CHANGED)


@pytest.mark.parametrize("other", ["claude", "codex"])
def test_wrong_harness_refuses_with_pi_message(fleet: Fleet, other: str) -> None:
    fleet.bind(("alder", other, SID, "live", PLACE, 100, None, STARTED))

    refusal = fleet.refused(Reason.NOT_PI)

    assert "Pi" in str(refusal)
    assert "Claude" not in str(refusal)


def test_copy_failure_leaves_nothing(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(session_capture, "copy_through_cut", full)

    fleet.refused(Reason.COPY_FAILED)


def test_destination_inside_pi_home_is_refused(fleet: Fleet) -> None:
    fleet.refused(Reason.DESTINATION, parent=fleet.homes["pi"])


def test_discovery_refuses_home_not_a_dir_or_bad_session_id(fleet: Fleet) -> None:
    not_a_dir = fleet.root / "not-a-dir"
    not_a_dir.write_text("")
    fleet.homes["pi"] = not_a_dir
    fleet.refused(Reason.TRANSCRIPT_PATH)

    fleet.homes["pi"] = fleet.root / "pi"
    bad_sid = "../escape"
    fleet.bind(("alder", "pi", bad_sid, "live", PLACE, 100, None, STARTED))
    fleet.record = fleet.session(None, bad_sid)
    fleet.refused(Reason.TRANSCRIPT_PATH)


@pytest.mark.parametrize("reported", [False, True], ids=["discovered", "reported"])
def test_allow_runs_after_locating_and_before_opening_the_transcript(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, reported: bool
) -> None:
    if reported:
        fleet.record = fleet.session(fleet.transcript)
    events: list[tuple[str, object]] = []
    real_open = session_capture.open_regular

    def spy_open(path: Path) -> object:
        events.append(("open", path))
        return real_open(path)

    def allow(session_id: str, path: Path) -> None:
        events.append(("allow", (session_id, path)))

    monkeypatch.setattr(session_capture, "open_regular", spy_open)

    captured = capture(
        "alder", fleet.parent, fleet.homes, env=fleet.env, run=fleet.run, allow=allow
    )
    holds(captured, FINISHED)
    discard(captured)

    assert events[:2] == [("allow", (SID, fleet.transcript)), ("open", fleet.transcript)]


@pytest.mark.parametrize("reported", [False, True], ids=["discovered", "reported"])
def test_allow_refusal_never_opens_the_transcript_or_creates_a_copy(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, reported: bool
) -> None:
    if reported:
        fleet.record = fleet.session(fleet.transcript)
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


def test_ended_pi_capture_finds_session_in_home_without_locate(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    allowed: list[tuple[str, Path]] = []

    captured = capture_ended(
        Ended(SID, fleet.homes["pi"]),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda sid, path: allowed.append((sid, path)),
        locate=_no_locate,
    )
    holds(captured, FINISHED)
    discard(captured)
    assert allowed == [(SID, fleet.transcript)]


def test_ended_pi_capture_uses_locate_for_archived_and_handles_excluded_or_compressed(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    archive = fleet.root / "archive" / fleet.transcript.name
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
        Ended(SID, fleet.homes["pi"]),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda sid, path: allowed.append((sid, path)),
        locate=locate,
    )
    holds(captured, FINISHED)
    discard(captured)
    assert asked == [("pi", SID, fleet.homes["pi"])]
    assert allowed == [(SID, archive)]

    with pytest.raises(ExcludedSession):
        capture_ended(
            Ended(SID, fleet.homes["pi"]),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=lambda *_a, **_k: Located("excluded", ()),
        )

    with pytest.raises(Refused) as compressed:
        capture_ended(
            Ended(SID, fleet.homes["pi"]),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=lambda *_a, **_k: Located(
                "archived", (LocatedFile(archive.with_suffix(".jsonl.zst"), "archive"),)
            ),
        )
    assert compressed.value.reason == Reason.COMPRESSED_PART


def test_ended_pi_capture_refuses_when_file_grows_or_session_revives(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    real_seal = session_capture.seal

    def grow(*args: object) -> object:
        result = real_seal(*args)  # type: ignore[arg-type]
        with fleet.transcript.open("ab") as out:
            out.write(lines(user("u9", "a1")))
        return result

    monkeypatch.setattr(session_capture, "seal", grow)
    with pytest.raises(Refused) as changed:
        capture_ended(
            Ended(SID, fleet.homes["pi"]),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert changed.value.reason == Reason.TRANSCRIPT_CHANGED

    monkeypatch.setattr(session_capture, "seal", real_seal)
    monkeypatch.setattr(
        session_capture,
        "processes",
        lambda: {
            os.getpid(): Process(1, BEGAN, "python"),
            100: Process(1, BEGAN, "pi"),
        },
    )
    with pytest.raises(Refused) as revived:
        capture_ended(
            Ended(SID, fleet.homes["pi"], frozenset({Generation(100, int(BEGAN.timestamp()))})),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert revived.value.reason == Reason.SESSION_CHANGED
