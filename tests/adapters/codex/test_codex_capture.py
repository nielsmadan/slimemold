import errno
import hashlib
import json
import os
import signal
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
from slimemold.adapters.codex import codex_capture
from slimemold.adapters.codex.codex_capture import capture, capture_ended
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

SID = "01a2b1fb-c2a9-73d3-ac54-6cd9713db1bb"
PARENT_SID = "01a2b1fb-0000-7000-8000-000000000001"
NEXT_SID = "01a2b1fb-ffff-7fff-bfff-ffffffffffff"
ROLLOUT_2 = "01a2b1fb-c2e0-73e1-917b-12eeb073052f"
ROLLOUT_3 = "01a2b1fb-c3cc-7f51-a27a-813476d95248"
MARKER = "synthetic-codex-marker-text"
RUNNING = {100: Process(1, BEGAN, "codex")}
PLACE = "-S /srv/tmux/main alder:%1"
ALDER: Bound = ("alder", "codex", SID, "live", PLACE, 7, 100, STARTED)
AT = "2026-12-26T10:00:00.000Z"
AT_2 = "2026-12-26T10:05:00.000Z"
AT_3 = "2026-12-26T10:10:00.000Z"
STAMP = "2026-12-26T10-00-00"

Row = dict[str, object]


def meta(
    sid: str = SID,
    *,
    ordinal: int = 0,
    history_base: Mapping[str, object] | None = None,
    forked_from_id: str | None = None,
    at: str = AT,
) -> Row:
    payload: dict[str, object] = {
        "id": sid,
        "session_id": sid,
        "timestamp": at,
        "cwd": "/synthetic/cwd",
        "originator": "codex-test",
        "cli_version": "0.179.0",
        "source": "vscode",
        "model_provider": "smoke",
        "history_mode": "paginated",
    }
    if history_base is not None:
        payload["history_base"] = dict(history_base)
    if forked_from_id is not None:
        payload["forked_from_id"] = forked_from_id
    return {"timestamp": at, "ordinal": ordinal, "type": "session_meta", "payload": payload}


def started(turn_id: str, *, ordinal: int, at: str = AT, event: str = "task_started") -> Row:
    return {
        "timestamp": at,
        "ordinal": ordinal,
        "type": "event_msg",
        "payload": {"type": event, "turn_id": turn_id, "started_at": 1798282396},
    }


def user_msg(turn_id: str, *, ordinal: int, text: str = MARKER, at: str = AT) -> Row:
    return {
        "timestamp": at,
        "ordinal": ordinal,
        "type": "response_item",
        "payload": {
            "type": "message",
            "id": f"msg_u_{ordinal}",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
            "internal_chat_message_metadata_passthrough": {
                "turn_id": turn_id,
                "content_item_kinds": ["user.text"],
            },
        },
    }


def assistant_msg(turn_id: str, *, ordinal: int, text: str = MARKER, at: str = AT) -> Row:
    return {
        "timestamp": at,
        "ordinal": ordinal,
        "type": "response_item",
        "payload": {
            "type": "message",
            "id": f"msg_a_{ordinal}",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
            "internal_chat_message_metadata_passthrough": {
                "turn_id": turn_id,
                "content_item_kinds": ["unknown"],
            },
        },
    }


def complete(
    turn_id: str,
    *,
    ordinal: int,
    at: str = AT,
    error: object = None,
    event: str = "task_complete",
) -> Row:
    payload: dict[str, object] = {
        "type": event,
        "turn_id": turn_id,
        "last_agent_message": MARKER,
    }
    if error is not None:
        payload["error"] = error
    return {"timestamp": at, "ordinal": ordinal, "type": "event_msg", "payload": payload}


def aborted(turn_id: str | None, *, ordinal: int, at: str = AT) -> Row:
    payload: dict[str, object] = {"type": "turn_aborted", "reason": "interrupted"}
    if turn_id is not None:
        payload["turn_id"] = turn_id
    return {"timestamp": at, "ordinal": ordinal, "type": "event_msg", "payload": payload}


def rolled_back(*, ordinal: int, at: str = AT) -> Row:
    return {
        "timestamp": at,
        "ordinal": ordinal,
        "type": "event_msg",
        "payload": {"type": "thread_rolled_back", "num_turns": 1},
    }


def settings_applied(sid: str = SID, *, ordinal: int, at: str = AT) -> Row:
    return {
        "timestamp": at,
        "ordinal": ordinal,
        "type": "event_msg",
        "payload": {
            "type": "thread_settings_applied",
            "thread_id": sid,
            "thread_settings": {"model": "test-model", "model_provider_id": "smoke"},
        },
    }


def token_count(*, ordinal: int, at: str = AT) -> Row:
    return {
        "timestamp": at,
        "ordinal": ordinal,
        "type": "event_msg",
        "payload": {"type": "token_count", "info": None},
    }


def lines(*rows: Row) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def rollout_filename(
    thread_id: str = SID,
    rollout_id: str | None = None,
    *,
    stamp: str = STAMP,
    zst: bool = False,
) -> str:
    suffix = ".jsonl.zst" if zst else ".jsonl"
    ident = thread_id if rollout_id is None else f"{thread_id}_{rollout_id}"
    return f"rollout-{stamp}-{ident}{suffix}"


FINISHED = lines(
    meta(),
    started("t1", ordinal=1),
    user_msg("t1", ordinal=2),
    assistant_msg("t1", ordinal=3),
    complete("t1", ordinal=4, at=AT_2),
)


def session_record(**more: object) -> Row:
    fields: Row = {
        "running": True,
        "remoteHost": None,
        "process": {"pid": 100, "startedAt": STARTED},
        "tmux": {"socket": "/srv/tmux/main", "sessionName": "alder", "pane": "%1"},
    }
    return record("codex", SID, **fields | more)


DEFAULT_PROVIDER = "smoke"


def init_state_db(
    path: Path,
    rows: Sequence[tuple[str, str | None] | tuple[str, str | None, str | None]] = (),
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS threads "
            "(id TEXT PRIMARY KEY, rollout_path TEXT, model_provider TEXT)"
        )
        db.execute("DELETE FROM threads")
        for row in rows:
            if len(row) == 2:
                tid, rollout = row
                provider: str | None = DEFAULT_PROVIDER
            else:
                tid, rollout, provider = row
            db.execute(
                "INSERT INTO threads (id, rollout_path, model_provider) VALUES (?, ?, ?)",
                (tid, rollout, provider),
            )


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

    @property
    def codex_home(self) -> Path:
        return self.homes["codex"]

    @property
    def db_path(self) -> Path:
        return self.codex_home / "state_5.sqlite"

    def run(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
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

    def set_threads(
        self, *rows: tuple[str, str | None] | tuple[str, str | None, str | None]
    ) -> None:
        init_state_db(self.db_path, rows)

    def set_rollout(
        self, path: Path, sid: str = SID, provider: str | None = DEFAULT_PROVIDER
    ) -> None:
        self.transcript = path
        self.set_threads((sid, str(path), provider))

    def write(self, content: bytes, path: Path | None = None) -> Path:
        target = self.transcript if path is None else path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def capture(
        self,
        parent: Path | None = None,
        run: terminal.Run | None = None,
        env: Mapping[str, str] | None = None,
        allow: Callable[[str, Path], None] | None = None,
    ) -> Capture:
        return capture(
            "alder",
            parent or self.parent,
            self.homes,
            env=self.env if env is None else env,
            run=run or self.run,
            allow=(lambda _sid, _path: None) if allow is None else allow,
        )

    def refused(
        self,
        reason: Reason,
        parent: Path | None = None,
        run: terminal.Run | None = None,
        env: Mapping[str, str] | None = None,
        allow: Callable[[str, Path], None] | None = None,
    ) -> Refused:
        with pytest.raises(Refused) as raised:
            self.capture(parent, run, env, allow)
        assert raised.value.reason == reason
        assert MARKER not in str(raised.value)
        self.left_nothing()
        return raised.value

    def left_nothing(self) -> None:
        assert list(self.parent.iterdir()) == []


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    root = tmp_path.resolve()
    homes = {name: root / name for name in ("claude", "codex", "pi", "antigravity")}
    for folder in homes.values():
        folder.mkdir()
    sessions = homes["codex"] / "sessions/2026/12/26"
    sessions.mkdir(parents=True)
    transcript = sessions / rollout_filename()
    transcript.write_bytes(FINISHED)
    init_state_db(homes["codex"] / "state_5.sqlite", [(SID, str(transcript))])
    parent = root / "captures"
    parent.mkdir(mode=0o700)
    monkeypatch.setattr(session_capture, "processes", lambda: RUNNING)
    monkeypatch.setattr(session_capture, "replaceable", lambda _folder: False)
    built = Fleet(
        root=root,
        homes=homes,
        transcript=transcript,
        parent=parent,
        env={"XDG_STATE_HOME": str(root / "state")},
        record=session_record(session={"id": SID, "transcriptPath": None}),
    )
    built.bind(ALDER)
    return built


@pytest.fixture
def deadline() -> Iterator[None]:
    def fail(_signum: int, _frame: object) -> None:
        raise TimeoutError("test waited on a cycle or non-regular file")

    previous = signal.signal(signal.SIGALRM, fail)
    signal.alarm(5)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def holds(captured: Capture, expected: bytes, *, through: str | None = AT_2) -> None:
    info = os.lstat(captured.path)
    assert captured.session_id == SID
    assert captured.path.read_bytes() == expected
    assert captured.size == len(expected)
    assert captured.sha256 == hashlib.sha256(expected).hexdigest()
    assert captured.through == through
    assert stat.S_IMODE(info.st_mode) == 0o400
    assert info.st_nlink == 1
    assert stat.S_IMODE(os.lstat(captured.path.parent).st_mode) == 0o700


def during_copy(monkeypatch: pytest.MonkeyPatch, action: Callable[[], object]) -> None:
    real = codex_capture.Turns.cut
    done = False

    def cut(turns: codex_capture.Turns) -> session_capture.Cut:
        nonlocal done
        if not done:
            done = True
            action()
        return real(turns)

    monkeypatch.setattr(codex_capture.Turns, "cut", cut)


def append(path: Path, data: bytes) -> None:
    with path.open("ab") as out:
        out.write(data)


def linked(path: Path, target: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    return path


def test_captures_single_file_and_discards(fleet: Fleet) -> None:
    captured = fleet.capture()
    holds(captured, FINISHED, through=AT_2)
    folder = captured.path.parent

    discard(captured)

    assert not captured.path.exists()
    assert not folder.exists()


def test_uses_rollout_path_from_state_db_not_newest_file_by_name(fleet: Fleet) -> None:
    newer = fleet.transcript.parent / rollout_filename(SID, ROLLOUT_2, stamp="2026-12-26T12-59-59")
    newer.write_bytes(
        lines(
            meta(),
            started("t_newer", ordinal=1),
            assistant_msg("t_newer", ordinal=2, text="newer-turn"),
            complete("t_newer", ordinal=3, at=AT_3),
        )
    )
    fleet.record = fleet.session(newer)

    captured = fleet.capture()
    holds(captured, FINISHED, through=AT_2)
    discard(captured)


def test_reads_readonly_and_wal_state_db(fleet: Fleet) -> None:
    with closing(sqlite3.connect(fleet.db_path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE threads SET rollout_path = ? WHERE id = ?", (str(fleet.transcript), SID))
        db.commit()
        assert (fleet.codex_home / "state_5.sqlite-wal").exists()
        captured = fleet.capture()
        holds(captured, FINISHED)
        discard(captured)

    with closing(sqlite3.connect(fleet.db_path)) as db:
        db.execute("PRAGMA journal_mode=DELETE")
    fleet.db_path.chmod(0o400)
    try:
        captured = fleet.capture()
        holds(captured, FINISHED)
        discard(captured)
    finally:
        fleet.db_path.chmod(0o600)


def test_refuses_missing_corrupt_symlink_or_newer_state_db_and_ignores_older(
    fleet: Fleet,
) -> None:
    (fleet.codex_home / "state_4.sqlite").write_bytes(b"")
    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)
    (fleet.codex_home / "state_4.sqlite").unlink()

    (fleet.codex_home / "state_6.sqlite").write_bytes(b"")
    newer = fleet.refused(Reason.TRANSCRIPT_PATH)
    assert "newer state database" in str(newer)
    (fleet.codex_home / "state_6.sqlite").unlink()

    saved = fleet.db_path.read_bytes()
    fleet.db_path.unlink()
    fleet.refused(Reason.TRANSCRIPT_PATH)

    other_db = fleet.root / "elsewhere.sqlite"
    other_db.write_bytes(saved)
    fleet.db_path.symlink_to(other_db)
    fleet.refused(Reason.TRANSCRIPT_PATH)
    fleet.db_path.unlink()

    fleet.db_path.write_bytes(b"not sqlite at all")
    fleet.refused(Reason.TRANSCRIPT_PATH)


def test_refuses_when_session_has_no_row_or_empty_path_in_state_db(fleet: Fleet) -> None:
    fleet.set_threads()
    fleet.refused(Reason.NO_COMPLETED_TURN)

    fleet.set_threads((SID, ""))
    fleet.refused(Reason.TRANSCRIPT_PATH)

    fleet.set_threads((SID, None))
    fleet.refused(Reason.TRANSCRIPT_PATH)


@pytest.mark.parametrize(
    ("config_text", "mentions_override"),
    [
        ('sqlite_home = "/tmp/other"\n', True),
        ('[profiles.work]\nsqlite_home = "/tmp/other"\n', True),
        ("not valid toml = [\n", False),
    ],
)
def test_refuses_sqlite_home_or_unreadable_config_toml(
    fleet: Fleet, config_text: str, mentions_override: bool
) -> None:
    (fleet.codex_home / "config.toml").write_text(config_text)
    refusal = fleet.refused(Reason.TRANSCRIPT_PATH)
    if mentions_override:
        assert "sqlite_home" in str(refusal)
        assert "CODEX_SQLITE_HOME" in str(refusal)


def test_accepts_config_toml_without_sqlite_home_and_refuses_symlinked_config(fleet: Fleet) -> None:
    (fleet.codex_home / "config.toml").write_text('model_provider = "smoke"\n')
    captured = fleet.capture()
    holds(captured, FINISHED)
    discard(captured)

    target = fleet.root / "real-config.toml"
    target.write_text('model_provider = "smoke"\n')
    (fleet.codex_home / "config.toml").unlink()
    (fleet.codex_home / "config.toml").symlink_to(target)
    fleet.refused(Reason.TRANSCRIPT_PATH)


def test_refuses_codex_sqlite_home_env_var(fleet: Fleet) -> None:
    refusal = fleet.refused(
        Reason.TRANSCRIPT_PATH,
        env={**fleet.env, "CODEX_SQLITE_HOME": str(fleet.root / "other")},
    )
    assert "CODEX_SQLITE_HOME" in str(refusal)
    captured = fleet.capture(env={**fleet.env, "CODEX_SQLITE_HOME": "   "})
    holds(captured, FINISHED)
    discard(captured)


def test_joins_two_files_and_does_not_rewrite_bytes(fleet: Fleet) -> None:
    older_prefix = lines(
        meta(SID, ordinal=0),
        started("t1", ordinal=1),
        user_msg("t1", ordinal=2, text="first"),
        assistant_msg("t1", ordinal=3, text="first-answer"),
        complete("t1", ordinal=4, at=AT),
    )
    withdrawn = lines(
        started("t_withdrawn", ordinal=5),
        user_msg("t_withdrawn", ordinal=6, text="withdrawn"),
        complete("t_withdrawn", ordinal=7, at=AT),
    )
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    older_path.write_bytes(older_prefix + withdrawn)

    current_head = lines(
        meta(
            SID,
            ordinal=5,
            history_base={
                "thread_id": SID,
                "end_ordinal_exclusive": 5,
                "end_byte_offset": len(older_prefix),
            },
        ),
        settings_applied(SID, ordinal=6),
        started("t2", ordinal=7),
        user_msg("t2", ordinal=8, text="second"),
        assistant_msg("t2", ordinal=9, text="second-answer"),
        complete("t2", ordinal=10, at=AT_3),
    )
    trailing = lines(started("t3", ordinal=11), user_msg("t3", ordinal=12, text="running"))
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    current_path.write_bytes(current_head + trailing)
    fleet.set_rollout(current_path)

    captured = fleet.capture()
    holds(captured, older_prefix + current_head, through=AT_3)
    assert b"withdrawn" not in captured.path.read_bytes()
    assert b"running" not in captured.path.read_bytes()
    discard(captured)


def test_joins_three_files_including_archived_and_other_thread(fleet: Fleet) -> None:
    part1_prefix = lines(
        meta(PARENT_SID, ordinal=0),
        started("t1", ordinal=1),
        user_msg("t1", ordinal=2, text="parent-q"),
        assistant_msg("t1", ordinal=3, text="parent-a"),
        complete("t1", ordinal=4, at=AT),
    )
    part1_path = fleet.codex_home / "archived_sessions" / rollout_filename(PARENT_SID)
    fleet.write(part1_prefix + lines(started("t_gone", ordinal=5)), part1_path)

    part2_prefix = lines(
        meta(
            PARENT_SID,
            ordinal=5,
            history_base={
                "thread_id": PARENT_SID,
                "end_ordinal_exclusive": 5,
                "end_byte_offset": len(part1_prefix),
            },
        ),
        started("t2", ordinal=6),
        assistant_msg("t2", ordinal=7, text="middle-a"),
        complete("t2", ordinal=8, at=AT_2),
    )
    part2_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(PARENT_SID, ROLLOUT_2)
    fleet.write(part2_prefix + lines(started("t_gone2", ordinal=9)), part2_path)

    part3 = lines(
        meta(
            SID,
            ordinal=9,
            forked_from_id=PARENT_SID,
            history_base={
                "thread_id": ROLLOUT_2,
                "end_ordinal_exclusive": 9,
                "end_byte_offset": len(part2_prefix),
            },
        ),
        started("t3", ordinal=10),
        assistant_msg("t3", ordinal=11, text="child-a"),
        complete("t3", ordinal=12, at=AT_3),
    )
    part3_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_3)
    fleet.write(part3, part3_path)
    fleet.set_rollout(part3_path)
    (fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)).unlink()

    captured = fleet.capture()
    holds(captured, part1_prefix + part2_prefix + part3, through=AT_3)
    discard(captured)


@pytest.mark.parametrize(
    "current_tail",
    [
        b"",
        lines(settings_applied(SID, ordinal=6)),
        lines(
            settings_applied(SID, ordinal=6), started("t2", ordinal=7), user_msg("t2", ordinal=8)
        ),
        lines(started("t2", ordinal=6), aborted("t2", ordinal=7)),
        lines(started("t2", ordinal=6), complete("t2", ordinal=7, error="boom")),
    ],
    ids=["meta-only", "bookkeeping", "in-progress", "aborted", "failed"],
)
def test_current_file_without_completed_turn_cuts_after_its_session_meta(
    fleet: Fleet, current_tail: bytes
) -> None:
    older_prefix = lines(
        meta(PARENT_SID, ordinal=0),
        started("t1", ordinal=1),
        user_msg("t1", ordinal=2),
        assistant_msg("t1", ordinal=3),
        complete("t1", ordinal=4, at=AT_2),
    )
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(PARENT_SID)
    fleet.write(older_prefix + lines(started("t_withdrawn", ordinal=5)), older_path)

    current_meta = lines(
        meta(
            SID,
            ordinal=5,
            forked_from_id=PARENT_SID,
            history_base={
                "thread_id": PARENT_SID,
                "end_ordinal_exclusive": 5,
                "end_byte_offset": len(older_prefix),
            },
        )
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current_meta + current_tail, current_path)
    fleet.set_rollout(current_path)

    captured = fleet.capture()
    holds(captured, older_prefix + current_meta, through=AT_2)
    discard(captured)


def test_three_files_cut_after_current_meta_when_middle_has_only_bookkeeping(fleet: Fleet) -> None:
    part1 = lines(
        meta(SID, ordinal=0),
        started("t1", ordinal=1),
        assistant_msg("t1", ordinal=2),
        complete("t1", ordinal=3, at=AT),
    )
    part1_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(part1, part1_path)

    part2 = lines(
        meta(
            SID,
            ordinal=4,
            history_base={
                "thread_id": SID,
                "end_ordinal_exclusive": 4,
                "end_byte_offset": len(part1),
            },
        ),
        settings_applied(SID, ordinal=5),
    )
    part2_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(part2, part2_path)

    part3_meta = lines(
        meta(
            SID,
            ordinal=6,
            history_base={
                "thread_id": ROLLOUT_2,
                "end_ordinal_exclusive": 6,
                "end_byte_offset": len(part2),
            },
        )
    )
    part3_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_3)
    fleet.write(part3_meta + lines(started("t2", ordinal=7)), part3_path)
    fleet.set_rollout(part3_path)

    captured = fleet.capture()
    holds(captured, part1 + part2 + part3_meta, through=AT)
    discard(captured)


@pytest.mark.parametrize(
    "older_rows",
    [
        [meta(SID, ordinal=0)],
        [meta(SID, ordinal=0), started("t1", ordinal=1)],
        [meta(SID, ordinal=0), started("t1", ordinal=1), aborted("t1", ordinal=2)],
        [meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2, error="err")],
        [
            meta(SID, ordinal=0),
            started("t1", ordinal=1),
            complete("t1", ordinal=2),
            assistant_msg("t1", ordinal=3),
        ],
    ],
    ids=["no-turns", "running", "aborted", "failed", "trailing-response"],
)
def test_current_without_completed_turn_refuses_when_older_does_not_end_cleanly(
    fleet: Fleet, older_rows: list[Row]
) -> None:
    older = lines(*older_rows)
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)

    current = lines(
        meta(
            SID,
            ordinal=len(older_rows),
            history_base={
                "thread_id": SID,
                "end_ordinal_exclusive": len(older_rows),
                "end_byte_offset": len(older),
            },
        ),
        started("t2", ordinal=len(older_rows) + 1),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    fleet.refused(Reason.NO_COMPLETED_TURN)


def test_refuses_compressed_older_part_without_opening_it(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    older_zst = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, zst=True)
    older_zst.write_bytes(b"not-even-read")
    older_zst.chmod(0o000)
    (fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)).unlink()

    current = lines(
        meta(
            SID,
            ordinal=5,
            history_base={"thread_id": SID, "end_ordinal_exclusive": 5, "end_byte_offset": 100},
        ),
        started("t2", ordinal=6),
        complete("t2", ordinal=7, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    opened: list[Path] = []
    real_open = session_capture.open_regular

    def spy_open(path: Path) -> object:
        opened.append(path)
        return real_open(path)

    monkeypatch.setattr(session_capture, "open_regular", spy_open)
    try:
        fleet.refused(Reason.COMPRESSED_PART)
    finally:
        older_zst.chmod(0o600)

    assert older_zst not in opened


def test_refuses_compressed_current_part_without_opening_it(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    zst_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, zst=True)
    zst_path.write_bytes(b"compressed")
    zst_path.chmod(0o000)
    fleet.set_rollout(zst_path)

    opened: list[Path] = []

    def fail_open(path: Path) -> object:
        opened.append(path)
        raise AssertionError("compressed file was opened")

    monkeypatch.setattr(session_capture, "open_regular", fail_open)
    try:
        fleet.refused(Reason.COMPRESSED_PART)
    finally:
        zst_path.chmod(0o600)

    assert opened == []


@pytest.mark.parametrize("duplicate_kind", ["two-plain", "archived-and-sessions", "plain-and-zst"])
def test_refuses_more_than_one_match_for_older_rollout(fleet: Fleet, duplicate_kind: str) -> None:
    older = lines(meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2))
    first = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, first)
    if duplicate_kind == "two-plain":
        second = fleet.codex_home / "sessions/2026/12/25" / rollout_filename(SID)
    elif duplicate_kind == "archived-and-sessions":
        second = fleet.codex_home / "archived_sessions" / rollout_filename(SID)
    else:
        second = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, zst=True)
    fleet.write(older, second)

    current = lines(
        meta(
            SID,
            ordinal=3,
            history_base={
                "thread_id": SID,
                "end_ordinal_exclusive": 3,
                "end_byte_offset": len(older),
            },
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    fleet.refused(Reason.TRANSCRIPT_PATH)


def test_exact_rollout_id_match_ignores_later_file_sharing_thread_id(fleet: Fleet) -> None:
    older = lines(meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2, at=AT))
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)

    # A sibling later file with SID in the thread slot and another rollout ID must not collide.
    sibling = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_3)
    fleet.write(lines(meta(SID, ordinal=0)), sibling)

    current = lines(
        meta(
            SID,
            ordinal=3,
            history_base={
                "thread_id": SID,
                "end_ordinal_exclusive": 3,
                "end_byte_offset": len(older),
            },
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    captured = fleet.capture()
    holds(captured, older + current, through=AT_2)
    discard(captured)


@pytest.mark.usefixtures("deadline")
@pytest.mark.parametrize(
    "case",
    [
        "current-symlink",
        "current-symlink-dir",
        "sessions-symlink",
        "archived-symlink",
        "older-symlink",
        "older-inside-symlink-dir",
    ],
)
def test_refuses_symlinks_without_following(fleet: Fleet, case: str) -> None:
    outside = fleet.root / "outside.jsonl"
    outside.write_bytes(FINISHED)

    if case == "current-symlink":
        link = fleet.transcript.parent / rollout_filename(SID, ROLLOUT_2)
        linked(link, outside)
        fleet.set_rollout(link)
    elif case == "current-symlink-dir":
        link_dir = linked(fleet.codex_home / "sessions/linkdir", fleet.transcript.parent)
        fleet.set_rollout(link_dir / fleet.transcript.name)
    elif case == "sessions-symlink":
        real_sessions = fleet.codex_home / "real_sessions"
        (fleet.codex_home / "sessions").rename(real_sessions)
        linked(fleet.codex_home / "sessions", real_sessions)
    elif case == "archived-symlink":
        older = lines(meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2))
        older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
        fleet.write(older, older_path)
        current = lines(
            meta(
                SID,
                ordinal=3,
                history_base={
                    "thread_id": SID,
                    "end_ordinal_exclusive": 3,
                    "end_byte_offset": len(older),
                },
            ),
            started("t2", ordinal=4),
            complete("t2", ordinal=5),
        )
        current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
        fleet.write(current, current_path)
        fleet.set_rollout(current_path)
        linked(fleet.codex_home / "archived_sessions", fleet.root / "outside-arch")
        (fleet.root / "outside-arch").mkdir()
    elif case == "older-symlink":
        older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
        older_path.unlink()
        linked(older_path, outside)
        current = lines(
            meta(
                SID,
                ordinal=5,
                history_base={
                    "thread_id": SID,
                    "end_ordinal_exclusive": 5,
                    "end_byte_offset": len(FINISHED),
                },
            ),
            started("t2", ordinal=6),
            complete("t2", ordinal=7),
        )
        current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
        fleet.write(current, current_path)
        fleet.set_rollout(current_path)
    else:
        hidden = fleet.root / "hidden"
        hidden.mkdir()
        (hidden / rollout_filename(SID)).write_bytes(FINISHED)
        (fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)).unlink()
        linked(fleet.codex_home / "sessions/2026/12/link", hidden)
        current = lines(
            meta(
                SID,
                ordinal=5,
                history_base={
                    "thread_id": SID,
                    "end_ordinal_exclusive": 5,
                    "end_byte_offset": len(FINISHED),
                },
            ),
            started("t2", ordinal=6),
            complete("t2", ordinal=7),
        )
        current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
        fleet.write(current, current_path)
        fleet.set_rollout(current_path)

    fleet.refused(Reason.TRANSCRIPT_PATH)


@pytest.mark.usefixtures("deadline")
def test_symlink_cycle_inside_sessions_is_ignored(fleet: Fleet) -> None:
    older = lines(meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2, at=AT))
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)
    linked(fleet.codex_home / "sessions/loop", fleet.codex_home / "sessions")

    current = lines(
        meta(
            SID,
            ordinal=3,
            history_base={
                "thread_id": SID,
                "end_ordinal_exclusive": 3,
                "end_byte_offset": len(older),
            },
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    captured = fleet.capture()
    holds(captured, older + current, through=AT_2)
    discard(captured)


def test_allow_runs_before_opening_each_file_including_other_thread(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = lines(
        meta(PARENT_SID, ordinal=0),
        started("t1", ordinal=1),
        complete("t1", ordinal=2, at=AT),
    )
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(PARENT_SID)
    fleet.write(older, older_path)

    current = lines(
        meta(
            SID,
            ordinal=3,
            forked_from_id=PARENT_SID,
            history_base={
                "thread_id": PARENT_SID,
                "end_ordinal_exclusive": 3,
                "end_byte_offset": len(older),
            },
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    events: list[tuple[str, object]] = []
    real_open = session_capture.open_regular

    def spy_open(path: Path) -> object:
        events.append(("open", path))
        return real_open(path)

    def allow(session_id: str, path: Path) -> None:
        events.append(("allow", (session_id, path)))

    monkeypatch.setattr(session_capture, "open_regular", spy_open)

    captured = fleet.capture(allow=allow)
    holds(captured, older + current, through=AT_2)
    discard(captured)

    # Current file checked before opened; forked_from_id checked after line 1; older file checked before opened.
    assert events[:6] == [
        ("allow", (SID, current_path)),
        ("open", current_path),
        ("allow", (PARENT_SID, current_path)),
        ("allow", (PARENT_SID, older_path)),
        ("allow", (SID, older_path)),
        ("open", older_path),
    ]


def test_excluded_current_file_is_never_opened(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path] = []

    def fail_open(path: Path) -> object:
        opened.append(path)
        raise AssertionError("transcript was opened before allow check")

    def deny(session_id: str, path: Path) -> None:
        assert (session_id, path) == (SID, fleet.transcript)
        raise RuntimeError("excluded current")

    monkeypatch.setattr(session_capture, "open_regular", fail_open)
    fleet.transcript.chmod(0o000)
    try:
        with pytest.raises(RuntimeError, match="excluded current"):
            fleet.capture(allow=deny)
    finally:
        fleet.transcript.chmod(0o600)

    assert opened == []
    fleet.left_nothing()


def test_excluded_older_file_of_another_thread_is_never_opened(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = lines(meta(PARENT_SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2))
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(PARENT_SID)
    fleet.write(older, older_path)

    current = lines(
        meta(
            SID,
            ordinal=3,
            forked_from_id=PARENT_SID,
            history_base={
                "thread_id": PARENT_SID,
                "end_ordinal_exclusive": 3,
                "end_byte_offset": len(older),
            },
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    opened: list[Path] = []
    real_open = session_capture.open_regular

    def spy_open(path: Path) -> object:
        opened.append(path)
        return real_open(path)

    def deny_parent(session_id: str, path: Path) -> None:
        if session_id == PARENT_SID:
            assert path in (current_path, older_path)
            raise RuntimeError("excluded parent thread")

    monkeypatch.setattr(session_capture, "open_regular", spy_open)
    older_path.chmod(0o000)
    try:
        with pytest.raises(RuntimeError, match="excluded parent thread"):
            fleet.capture(allow=deny_parent)
        assert opened == [current_path]
        fleet.left_nothing()

        # Also when current omits forked_from_id and only links via history_base, older_path is checked before opening.
        opened.clear()
        current_no_fork = lines(
            meta(
                SID,
                ordinal=3,
                history_base={
                    "thread_id": PARENT_SID,
                    "end_ordinal_exclusive": 3,
                    "end_byte_offset": len(older),
                },
            ),
            started("t2", ordinal=4),
            complete("t2", ordinal=5),
        )
        fleet.write(current_no_fork, current_path)
        with pytest.raises(RuntimeError, match="excluded parent thread"):
            fleet.capture(allow=deny_parent)
        assert opened == [current_path]
        fleet.left_nothing()
    finally:
        older_path.chmod(0o600)


@pytest.mark.parametrize("where", ["current", "older", "filename-mismatch", "wrong-type"])
def test_refuses_mismatched_payload_id_or_header(fleet: Fleet, where: str) -> None:
    if where == "current":
        fleet.write(
            lines(
                meta(NEXT_SID, ordinal=0),
                started("t1", ordinal=1),
                complete("t1", ordinal=2),
            )
        )
    elif where == "wrong-type":
        fleet.write(lines(started("t1", ordinal=0), complete("t1", ordinal=1)))
    elif where == "filename-mismatch":
        wrong = fleet.transcript.parent / rollout_filename(NEXT_SID)
        fleet.write(
            lines(meta(NEXT_SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2)),
            wrong,
        )
        fleet.set_rollout(wrong)
    else:
        older = lines(
            meta(NEXT_SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2)
        )
        older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(PARENT_SID)
        fleet.write(older, older_path)
        current = lines(
            meta(
                SID,
                ordinal=3,
                history_base={
                    "thread_id": PARENT_SID,
                    "end_ordinal_exclusive": 3,
                    "end_byte_offset": len(older),
                },
            ),
            started("t2", ordinal=4),
            complete("t2", ordinal=5),
        )
        current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
        fleet.write(current, current_path)
        fleet.set_rollout(current_path)

    fleet.refused(Reason.TRANSCRIPT_PATH)


def test_turn_boundaries_in_progress_aborted_error_and_aliases(fleet: Fleet) -> None:
    # Turn in progress + partial trailing line (no newline)
    running = FINISHED + lines(started("t2", ordinal=5), user_msg("t2", ordinal=6)) + b'{"partial'
    fleet.write(running)
    captured = fleet.capture()
    holds(captured, FINISHED, through=AT_2)
    discard(captured)

    # Turn 2 aborted -> cuts at turn 1
    fleet.write(FINISHED + lines(started("t2", ordinal=5), aborted("t2", ordinal=6)))
    captured = fleet.capture()
    holds(captured, FINISHED, through=AT_2)
    discard(captured)

    # Turn 2 ended with error -> cuts at turn 1
    fleet.write(FINISHED + lines(started("t2", ordinal=5), complete("t2", ordinal=6, error="oops")))
    captured = fleet.capture()
    holds(captured, FINISHED, through=AT_2)
    discard(captured)

    # Trailing bookkeeping after completed turn is excluded by the cut
    fleet.write(FINISHED + lines(token_count(ordinal=5)))
    captured = fleet.capture()
    holds(captured, FINISHED, through=AT_2)
    discard(captured)

    # Older event aliases turn_started / turn_complete
    aliased = lines(
        meta(),
        started("t1", ordinal=1, event="turn_started"),
        assistant_msg("t1", ordinal=2),
        complete("t1", ordinal=3, at=AT_3, event="turn_complete"),
    )
    fleet.write(aliased)
    captured = fleet.capture()
    holds(captured, aliased, through=AT_3)
    discard(captured)


@pytest.mark.parametrize(
    "rows",
    [
        [meta()],
        [meta(), started("t1", ordinal=1), user_msg("t1", ordinal=2)],
        [meta(), started("t1", ordinal=1), aborted("t1", ordinal=2)],
        [meta(), started("t1", ordinal=1), complete("t1", ordinal=2, error="failed")],
        [meta(), complete("t1", ordinal=1)],
        [meta(), started("t1", ordinal=1), complete("t_other", ordinal=2)],
    ],
    ids=["meta-only", "in-progress", "aborted", "errored", "orphan-complete", "mismatched-turn"],
)
def test_refuses_when_no_completed_turn_exists(fleet: Fleet, rows: list[Row]) -> None:
    fleet.write(lines(*rows))
    fleet.refused(Reason.NO_COMPLETED_TURN)


def test_refuses_thread_rolled_back_after_cut(fleet: Fleet) -> None:
    fleet.write(FINISHED + lines(rolled_back(ordinal=5)))
    fleet.refused(Reason.BROKEN_CHAIN)

    fleet.write(FINISHED + lines(started("t2", ordinal=5), rolled_back(ordinal=6)))
    fleet.refused(Reason.BROKEN_CHAIN)

    older = lines(meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2))
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)
    current = lines(
        meta(
            SID,
            ordinal=3,
            history_base={
                "thread_id": SID,
                "end_ordinal_exclusive": 3,
                "end_byte_offset": len(older),
            },
        ),
        rolled_back(ordinal=4),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)
    fleet.refused(Reason.BROKEN_CHAIN)


@pytest.mark.parametrize(
    "bad_base",
    [
        "not-a-dict",
        {"thread_id": "", "end_byte_offset": 10},
        {"thread_id": SID, "end_byte_offset": 0},
        {"thread_id": SID, "end_byte_offset": -5},
        {"thread_id": SID, "end_byte_offset": True},
        {"thread_id": ROLLOUT_2, "end_byte_offset": 10},  # self-cycle
    ],
)
def test_refuses_malformed_or_cyclic_history_base(fleet: Fleet, bad_base: object) -> None:
    row = meta(SID, ordinal=0)
    assert isinstance(row["payload"], dict)
    row["payload"]["history_base"] = bad_base
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(lines(row, started("t1", ordinal=1), complete("t1", ordinal=2)), current_path)
    fleet.set_rollout(current_path)

    fleet.refused(Reason.BROKEN_CHAIN)


def test_refuses_bad_end_byte_offset_against_older_file(fleet: Fleet) -> None:
    older = lines(meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2))
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.set_rollout(current_path)

    for offset in (10, len(older) - 2, len(older) + 100):
        current = lines(
            meta(
                SID,
                ordinal=3,
                history_base={
                    "thread_id": SID,
                    "end_ordinal_exclusive": 3,
                    "end_byte_offset": offset,
                },
            ),
            started("t2", ordinal=4),
            complete("t2", ordinal=5),
        )
        fleet.write(current, current_path)
        fleet.refused(Reason.BROKEN_CHAIN)


def test_refuses_two_node_cycle_and_hardlink_cycle(fleet: Fleet) -> None:
    a_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    b_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    a_data = lines(
        meta(SID, ordinal=0, history_base={"thread_id": ROLLOUT_2, "end_byte_offset": 100}),
        started("t1", ordinal=1),
        complete("t1", ordinal=2),
    )
    b_data = lines(
        meta(SID, ordinal=0, history_base={"thread_id": SID, "end_byte_offset": len(a_data)}),
        started("t2", ordinal=1),
        complete("t2", ordinal=2),
    )
    fleet.write(a_data, a_path)
    fleet.write(b_data, b_path)
    fleet.set_rollout(b_path)
    fleet.refused(Reason.BROKEN_CHAIN)

    # Hardlink cycle: two different rollout names pointing to the same inode
    a_path.unlink()
    b_path.unlink()
    fleet.write(b_data, b_path)
    os.link(b_path, a_path)
    fleet.set_rollout(b_path)
    fleet.refused(Reason.BROKEN_CHAIN)


def test_refuses_unreadable_json_line_in_current_or_older_file(fleet: Fleet) -> None:
    fleet.write(FINISHED + b"not json\n")
    fleet.refused(Reason.UNREADABLE_ROW)

    fleet.write(b"[]\n")
    fleet.refused(Reason.UNREADABLE_ROW)

    older = lines(meta(SID, ordinal=0)) + b"not json\n"
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)
    current = lines(
        meta(SID, ordinal=2, history_base={"thread_id": SID, "end_byte_offset": len(older)}),
        started("t2", ordinal=3),
        complete("t2", ordinal=4),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)
    fleet.refused(Reason.UNREADABLE_ROW)


def test_turn_taken_back_during_copy_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    replacement = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    replacement.write_bytes(FINISHED)

    during_copy(monkeypatch, lambda: fleet.set_threads((SID, str(replacement))))

    fleet.refused(Reason.SESSION_CHANGED)


def test_rewritten_or_replaced_part_during_copy_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = lines(
        meta(SID, ordinal=0),
        started("t1", ordinal=1),
        assistant_msg("t1", ordinal=2, text="original-part"),
        complete("t1", ordinal=3, at=AT),
    )
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)
    current = lines(
        meta(
            SID,
            ordinal=4,
            history_base={
                "thread_id": SID,
                "end_ordinal_exclusive": 4,
                "end_byte_offset": len(older),
            },
        ),
        started("t2", ordinal=5),
        assistant_msg("t2", ordinal=6, text="current-part"),
        complete("t2", ordinal=7, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    def rewrite_older() -> None:
        with older_path.open("r+b") as out:
            out.write(older.replace(b"original-part", b"mutated!-part"))

    during_copy(monkeypatch, rewrite_older)
    fleet.refused(Reason.TRANSCRIPT_CHANGED)

    fleet.write(older, older_path)

    def truncate_current() -> None:
        with current_path.open("r+b") as out:
            out.truncate(10)

    during_copy(monkeypatch, truncate_current)
    fleet.refused(Reason.TRANSCRIPT_CHANGED)


def test_append_to_current_file_during_copy_is_allowed(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    added = lines(
        started("t2", ordinal=5), assistant_msg("t2", ordinal=6), complete("t2", ordinal=7, at=AT_3)
    )
    real = session_capture.parsed
    done = False

    def parsed(line: bytes) -> dict[str, object] | None:
        nonlocal done
        if not done:
            done = True
            append(fleet.transcript, added)
        return real(line)

    monkeypatch.setattr(session_capture, "parsed", parsed)

    captured = fleet.capture()
    holds(captured, FINISHED + added, through=AT_3)
    discard(captured)


def test_size_limit_single_and_joined_and_trailing_rows(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = lines(
        started("t2", ordinal=5), assistant_msg("t2", ordinal=6), complete("t2", ordinal=7)
    )
    fleet.write(FINISHED + extra)
    monkeypatch.setattr(codex_capture, "MAX_BYTES", len(FINISHED))
    fleet.refused(Reason.TOO_LARGE)

    # Trailing in-progress rows past MAX_BYTES are not written to disk
    trailing = lines(*[user_msg("t2", ordinal=5 + i, text="x" * 200) for i in range(400)])
    fleet.write(FINISHED + lines(started("t2", ordinal=5)) + trailing)
    sizes: list[int] = []
    real_cut = codex_capture.Turns.cut

    def measured(turns: codex_capture.Turns) -> session_capture.Cut:
        sizes.extend(path.stat().st_size for path in fleet.parent.rglob("*.jsonl"))
        return real_cut(turns)

    monkeypatch.setattr(codex_capture.Turns, "cut", measured)
    captured = fleet.capture()
    holds(captured, FINISHED, through=AT_2)
    discard(captured)
    assert len(sizes) == 1
    assert sizes[0] <= len(FINISHED)

    # Joined copy exceeding MAX_BYTES across two files is refused
    older = lines(meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2))
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)
    current = lines(
        meta(SID, ordinal=3, history_base={"thread_id": SID, "end_byte_offset": len(older)}),
        started("t2", ordinal=4),
        complete("t2", ordinal=5),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)
    monkeypatch.setattr(codex_capture, "MAX_BYTES", len(older) + len(current) - 1)
    fleet.refused(Reason.TOO_LARGE)


@pytest.mark.parametrize("other", ["claude", "pi"])
def test_wrong_harness_refuses_with_codex_message(fleet: Fleet, other: str) -> None:
    fleet.bind(("alder", other, SID, "live", PLACE, 100, None, STARTED))
    refusal = fleet.refused(Reason.NOT_CODEX)
    assert "Codex" in str(refusal)


def test_destination_and_copy_failure_leave_nothing(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.refused(Reason.DESTINATION, parent=fleet.codex_home)
    fleet.refused(Reason.DESTINATION, parent=fleet.homes["antigravity"])

    def full(*_: object, **__: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(session_capture, "copy_through_cut", full)
    fleet.refused(Reason.COPY_FAILED)


def test_session_change_during_copy_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    during_copy(monkeypatch, lambda: fleet.reports.append([fleet.session(None, NEXT_SID)]))
    fleet.refused(Reason.SESSION_CHANGED)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ACL drop check")
def test_acl_drop_failure_leaves_nothing(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_folder: Path) -> None:
        raise subprocess.CalledProcessError(1, "chmod")

    monkeypatch.setattr(session_capture, "drop_inherited_access", fail)
    fleet.refused(Reason.COPY_FAILED)


def test_refuses_single_line_over_max_bytes_and_missing_older_file(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.write(FINISHED + b'{"type":"custom","data":"' + b"x" * 2000)
    monkeypatch.setattr(codex_capture, "MAX_BYTES", 1000)
    fleet.refused(Reason.TOO_LARGE)

    fleet.write(b'{"type":"session_meta","payload":{"id":"' + b"x" * 2000 + b'"}}\n')
    fleet.refused(Reason.TOO_LARGE)

    monkeypatch.setattr(codex_capture, "MAX_BYTES", 128 * 1024 * 1024)
    current = lines(
        meta(
            SID,
            ordinal=3,
            history_base={"thread_id": PARENT_SID, "end_byte_offset": 100},
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)
    fleet.refused(Reason.TRANSCRIPT_PATH)


@pytest.mark.parametrize(
    "bad_path",
    [
        "relative/rollout.jsonl",
        "/etc/passwd",
        "nul",
        "dotdot",
        "wrong-dir",
        "bad-name",
    ],
)
def test_refuses_invalid_rollout_paths_and_non_dir_home(fleet: Fleet, bad_path: str) -> None:
    if bad_path == "nul":
        raw = str(fleet.transcript) + "\x00"
    elif bad_path == "dotdot":
        raw = str(fleet.codex_home / "sessions/2026/../2026/12/26" / fleet.transcript.name)
    elif bad_path == "wrong-dir":
        other = fleet.codex_home / "other" / fleet.transcript.name
        fleet.write(FINISHED, other)
        raw = str(other)
    elif bad_path == "bad-name":
        bad = fleet.transcript.parent / "not-a-rollout.jsonl"
        fleet.write(FINISHED, bad)
        raw = str(bad)
    else:
        raw = bad_path
    fleet.set_threads((SID, raw))
    fleet.refused(Reason.TRANSCRIPT_PATH)

    not_a_dir = fleet.root / "not-a-dir"
    not_a_dir.write_text("")
    fleet.homes["codex"] = not_a_dir
    fleet.refused(Reason.TRANSCRIPT_PATH)


@pytest.mark.usefixtures("deadline")
def test_refuses_fifo_rollout_and_accepts_archived_current_rollout(fleet: Fleet) -> None:
    fifo = fleet.transcript.parent / rollout_filename(SID, ROLLOUT_2)
    os.mkfifo(fifo)
    fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(fd, FINISHED)
        fleet.set_rollout(fifo)
        fleet.refused(Reason.TRANSCRIPT_PATH)
    finally:
        os.close(fd)

    archived = fleet.codex_home / "archived_sessions" / rollout_filename(SID)
    fleet.write(FINISHED, archived)
    fleet.set_rollout(archived)
    captured = fleet.capture()
    holds(captured, FINISHED, through=AT_2)
    discard(captured)


def test_state_db_removed_or_older_file_unlinked_during_copy_is_refused(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    during_copy(monkeypatch, fleet.db_path.unlink)
    fleet.refused(Reason.SESSION_CHANGED)

    init_state_db(fleet.db_path, [(SID, str(fleet.transcript))])
    older = lines(meta(SID, ordinal=0), started("t1", ordinal=1), complete("t1", ordinal=2, at=AT))
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID)
    fleet.write(older, older_path)
    current = lines(
        meta(SID, ordinal=3, history_base={"thread_id": SID, "end_byte_offset": len(older)}),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_2)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    during_copy(monkeypatch, older_path.unlink)
    fleet.refused(Reason.TRANSCRIPT_CHANGED)


def test_captures_model_provider_from_threads_row_even_when_config_names_another(
    fleet: Fleet,
) -> None:
    (fleet.codex_home / "config.toml").write_text('model_provider = "other-provider"\n')
    fleet.set_rollout(fleet.transcript, provider="active-provider")

    captured = fleet.capture()
    try:
        assert captured.provider == "active-provider"
    finally:
        discard(captured)


@pytest.mark.parametrize("bad_provider", [None, "", "   ", "bad provider\x00", " leading"])
def test_refuses_missing_or_invalid_model_provider_in_state_db(
    fleet: Fleet, bad_provider: str | None
) -> None:
    fleet.set_rollout(fleet.transcript, provider=bad_provider)

    refusal = fleet.refused(Reason.TRANSCRIPT_PATH)
    assert str(refusal) == codex_capture.MISSING_PROVIDER_MESSAGE


def test_refuses_when_model_provider_changes_during_copy(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.set_rollout(fleet.transcript, provider="first-provider")
    during_copy(
        monkeypatch,
        lambda: fleet.set_rollout(fleet.transcript, provider="second-provider"),
    )
    fleet.refused(Reason.SESSION_CHANGED)


def test_missing_state_db_gives_uninitialized_home_message(fleet: Fleet) -> None:
    fleet.db_path.unlink()
    refusal = fleet.refused(Reason.TRANSCRIPT_PATH)
    assert str(refusal) == codex_capture.UNINITIALIZED_HOME_MESSAGE


def test_named_parent_without_history_base_is_checked_after_line_1_and_before_line_2(
    fleet: Fleet,
) -> None:
    body = lines(
        meta(SID, forked_from_id=PARENT_SID),
        started("t1", ordinal=1),
        assistant_msg("t1", ordinal=2, text="secret-parent-body"),
        complete("t1", ordinal=3, at=AT_2),
    )
    fleet.write(body)
    seen: list[tuple[str, Path]] = []

    def refuse_parent(sid: str, path: Path) -> None:
        seen.append((sid, path))
        if sid == PARENT_SID:
            raise RuntimeError("excluded parent")

    # Line 2 is invalid JSON to prove line 2 is never read when allow refuses on line 1.
    first_line = body.splitlines(keepends=True)[0]
    fleet.write(first_line + b"not-json-on-line-2\n")

    with pytest.raises(RuntimeError, match="excluded parent"):
        fleet.capture(allow=refuse_parent)
    assert seen == [(SID, fleet.transcript), (PARENT_SID, fleet.transcript)]
    fleet.left_nothing()


@pytest.mark.parametrize(
    ("extra_meta", "expected_parent"),
    [
        ({"forked_from_id": PARENT_SID}, PARENT_SID),
        ({"parent_thread_id": PARENT_SID}, PARENT_SID),
        ({"session_id": PARENT_SID}, PARENT_SID),
        (
            {"source": {"subagent": {"thread_spawn": {"parent_thread_id": PARENT_SID}}}},
            PARENT_SID,
        ),
    ],
    ids=["forked_from_id", "parent_thread_id", "different_session_id", "subagent_thread_spawn"],
)
def test_header_named_sessions_are_checked_with_allow(
    fleet: Fleet, extra_meta: dict[str, object], expected_parent: str
) -> None:
    header = meta(SID)
    raw_payload = header["payload"]
    assert isinstance(raw_payload, dict)
    header["payload"] = {**raw_payload, **extra_meta}
    fleet.write(lines(header, started("t1", ordinal=1), complete("t1", ordinal=2, at=AT_2)))
    seen: list[tuple[str, Path]] = []

    captured = fleet.capture(allow=lambda sid, path: seen.append((sid, path)))
    try:
        assert seen == [(SID, fleet.transcript), (expected_parent, fleet.transcript)]
    finally:
        discard(captured)


def test_history_base_rollout_id_is_not_passed_to_allow_but_older_header_parent_is(
    fleet: Fleet,
) -> None:
    grandparent = "01a2b1fb-0000-7000-8000-000000000099"
    older = lines(
        meta(PARENT_SID, ordinal=0, forked_from_id=grandparent),
        started("t1", ordinal=1),
        complete("t1", ordinal=2, at=AT),
    )
    older_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(PARENT_SID, ROLLOUT_2)
    fleet.write(older, older_path)
    current = lines(
        meta(
            SID,
            ordinal=3,
            forked_from_id=PARENT_SID,
            history_base={"thread_id": ROLLOUT_2, "end_byte_offset": len(older)},
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_3)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)
    seen: list[tuple[str, Path]] = []

    captured = fleet.capture(allow=lambda sid, path: seen.append((sid, path)))
    try:
        assert all(sid != ROLLOUT_2 for sid, _ in seen)
        assert (PARENT_SID, current_path) in seen
        assert (PARENT_SID, older_path) in seen
        assert (SID, older_path) in seen
        assert (grandparent, older_path) in seen
    finally:
        discard(captured)


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"forked_from_id": 123},
        {"forked_from_id": ""},
        {"forked_from_id": " padded"},
        {"parent_thread_id": ["x"]},
        {"session_id": "has\x00nul"},
        {"source": 42},
        {"source": {"subagent": 42}},
        {"source": {"subagent": {"thread_spawn": "bad"}}},
        {"source": {"subagent": {"thread_spawn": {"parent_thread_id": 99}}}},
    ],
)
def test_refuses_malformed_parent_fields_in_session_meta(
    fleet: Fleet, bad_fields: dict[str, object]
) -> None:
    header = meta(SID)
    raw_payload = header["payload"]
    assert isinstance(raw_payload, dict)
    header["payload"] = {**raw_payload, **bad_fields}
    fleet.write(lines(header, started("t1", ordinal=1), complete("t1", ordinal=2, at=AT_2)))

    fleet.refused(Reason.TRANSCRIPT_PATH)


def _no_locate(*_args: object, **_kwargs: object) -> Located | None:
    raise AssertionError("locate must not be called when rollout is in the home")


def test_ended_codex_capture_reads_home_db_without_locate(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    seen: list[tuple[str, Path]] = []

    captured = capture_ended(
        Ended(SID, fleet.codex_home),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda sid, path: seen.append((sid, path)),
        locate=_no_locate,
    )
    try:
        holds(captured, FINISHED)
        assert captured.provider == DEFAULT_PROVIDER
        assert seen == [(SID, fleet.transcript)]
    finally:
        discard(captured)


def test_ended_codex_capture_leaves_clean_wal_database_without_sidecars(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    with closing(sqlite3.connect(fleet.db_path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
    home_entries = sorted(fleet.codex_home.iterdir())
    assert home_entries == sorted([fleet.db_path, fleet.codex_home / "sessions"])

    captured = capture_ended(
        Ended(SID, fleet.codex_home),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda _sid, _path: None,
        locate=_no_locate,
    )
    try:
        holds(captured, FINISHED)
        assert sorted(fleet.codex_home.iterdir()) == home_entries
    finally:
        discard(captured)


def test_ended_codex_capture_retries_if_wal_appears_during_immutable_read(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    connect = sqlite3.connect
    with closing(connect(fleet.db_path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
    wal_provider = "provider-from-wal"
    immutable_uri = f"{fleet.db_path.as_uri()}?mode=ro&immutable=1"

    with closing(connect(fleet.db_path)) as writer:

        def start_writer(database: str, *, uri: bool, timeout: float) -> sqlite3.Connection:
            reader = connect(database, uri=uri, timeout=timeout)
            if database == immutable_uri:
                writer.execute(
                    "UPDATE threads SET model_provider = ? WHERE id = ?", (wal_provider, SID)
                )
                writer.commit()
            return reader

        monkeypatch.setattr(sqlite3, "connect", start_writer)
        captured = capture_ended(
            Ended(SID, fleet.codex_home),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
        try:
            holds(captured, FINISHED)
            assert captured.provider == wal_provider
        finally:
            discard(captured)


def test_ended_codex_capture_uses_locate_for_archived_single_rollout_and_meta_provider(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    archive = fleet.root / "archive" / rollout_filename(SID)
    archive.parent.mkdir()
    archive.write_bytes(FINISHED)
    fleet.transcript.unlink()
    init_state_db(fleet.codex_home / "state_5.sqlite", [])

    asked: list[tuple[str, str, Path, bool]] = []
    seen: list[tuple[str, Path]] = []

    def locate(source: str, sid: str, home: Path, *, exact_session: bool = True) -> Located:
        asked.append((source, sid, home, exact_session))
        return Located("archived", (LocatedFile(archive, "archive", SID, SID),))

    captured = capture_ended(
        Ended(SID, fleet.codex_home),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda sid, path: seen.append((sid, path)),
        locate=locate,
    )
    try:
        holds(captured, FINISHED)
        assert captured.provider == "smoke"
        assert asked == [("codex", SID, fleet.codex_home, True)]
        assert seen == [(SID, archive)]
    finally:
        discard(captured)


def test_ended_codex_capture_joins_home_tip_with_archived_history_base_parent(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    older = lines(
        meta(PARENT_SID, ordinal=0),
        started("t1", ordinal=1),
        complete("t1", ordinal=2, at=AT),
    )
    older_archive = fleet.root / "archive" / rollout_filename(PARENT_SID, ROLLOUT_2)
    older_archive.parent.mkdir()
    older_archive.write_bytes(older)
    current = lines(
        meta(
            SID,
            ordinal=3,
            forked_from_id=PARENT_SID,
            history_base={"thread_id": ROLLOUT_2, "end_byte_offset": len(older)},
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_3)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    asked: list[tuple[str, str, bool]] = []
    seen: list[tuple[str, Path]] = []

    def locate(source: str, sid: str, _home: Path, *, exact_session: bool = True) -> Located:
        asked.append((source, sid, exact_session))
        other_rollout = fleet.root / "archive" / rollout_filename(PARENT_SID)
        other_rollout.write_bytes(older)
        return Located(
            "archived",
            (
                LocatedFile(other_rollout, "archive", PARENT_SID, PARENT_SID),
                LocatedFile(older_archive, "archive", PARENT_SID, ROLLOUT_2),
            ),
        )

    captured = capture_ended(
        Ended(SID, fleet.codex_home),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda sid, path: seen.append((sid, path)),
        locate=locate,
    )
    try:
        holds(captured, older + current)
        assert captured.provider == DEFAULT_PROVIDER
        assert asked == [("codex", ROLLOUT_2, False)]
        assert (PARENT_SID, older_archive) in seen
        assert (SID, older_archive) in seen
    finally:
        discard(captured)


def test_ended_codex_capture_accepts_growth_after_copied_parent_prefix(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    prefix = lines(
        meta(PARENT_SID),
        started("t1", ordinal=1),
        complete("t1", ordinal=2, at=AT),
    )
    parent = fleet.write(prefix, fleet.transcript.with_name(rollout_filename(PARENT_SID)))
    tip = lines(
        meta(
            SID, ordinal=3, history_base={"thread_id": PARENT_SID, "end_byte_offset": len(prefix)}
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    fleet.write(tip)
    seal = session_capture.seal

    def append_to_parent(*args: object) -> object:
        result = seal(*args)  # type: ignore[arg-type]
        with parent.open("ab") as out:
            out.write(lines(started("t3", ordinal=6)))
        return result

    monkeypatch.setattr(session_capture, "seal", append_to_parent)
    captured = capture_ended(
        Ended(SID, fleet.codex_home),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda _sid, _path: None,
        locate=_no_locate,
    )
    try:
        holds(captured, prefix + tip, through=AT_2)
    finally:
        discard(captured)


def test_ended_codex_capture_resolves_multi_part_archived_thread_without_db_row(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    part1 = lines(
        meta(SID, ordinal=0),
        started("t1", ordinal=1),
        complete("t1", ordinal=2, at=AT),
    )
    part2 = lines(
        meta(
            SID,
            ordinal=3,
            history_base={"thread_id": SID, "end_byte_offset": len(part1)},
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    arch = fleet.root / "archive"
    arch.mkdir()
    p1 = arch / rollout_filename(SID)
    p2 = arch / rollout_filename(SID, ROLLOUT_2)
    p1.write_bytes(part1)
    p2.write_bytes(part2)
    fleet.transcript.unlink()
    init_state_db(fleet.codex_home / "state_5.sqlite", [])

    captured = capture_ended(
        Ended(SID, fleet.codex_home),
        fleet.parent,
        fleet.homes.values(),
        env=fleet.env,
        allow=lambda _sid, _path: None,
        locate=lambda *_a, **_k: Located(
            "archived",
            (
                LocatedFile(p1, "archive", SID, SID),
                LocatedFile(p2, "archive", SID, ROLLOUT_2),
            ),
        ),
    )
    try:
        holds(captured, part1 + part2)
        assert captured.provider == "smoke"
    finally:
        discard(captured)


def test_ended_codex_capture_refuses_excluded_or_compressed_archived_parent(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )
    current = lines(
        meta(
            SID,
            ordinal=3,
            history_base={"thread_id": ROLLOUT_2, "end_byte_offset": 100},
        ),
        started("t2", ordinal=4),
        complete("t2", ordinal=5, at=AT_2),
    )
    current_path = fleet.codex_home / "sessions/2026/12/26" / rollout_filename(SID, ROLLOUT_3)
    fleet.write(current, current_path)
    fleet.set_rollout(current_path)

    with pytest.raises(ExcludedSession):
        capture_ended(
            Ended(SID, fleet.codex_home),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=lambda *_a, **_k: Located("excluded", ()),
        )

    zst = fleet.root / "archive" / rollout_filename(PARENT_SID, ROLLOUT_2, zst=True)
    with pytest.raises(Refused) as compressed:
        capture_ended(
            Ended(SID, fleet.codex_home),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=lambda *_a, **_k: Located(
                "archived", (LocatedFile(zst, "archive", PARENT_SID, ROLLOUT_2),)
            ),
        )
    assert compressed.value.reason == Reason.COMPRESSED_PART


def test_ended_codex_capture_refuses_sqlite_home_and_newer_db(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.bind()
    monkeypatch.setattr(
        session_capture, "processes", lambda: {os.getpid(): Process(1, BEGAN, "python")}
    )

    with pytest.raises(Refused) as env_sqlite:
        capture_ended(
            Ended(SID, fleet.codex_home),
            fleet.parent,
            fleet.homes.values(),
            env={**fleet.env, "CODEX_SQLITE_HOME": "/elsewhere"},
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert str(env_sqlite.value) == codex_capture.SQLITE_HOME_MESSAGE

    (fleet.codex_home / "state_6.sqlite").touch()
    with pytest.raises(Refused) as newer:
        capture_ended(
            Ended(SID, fleet.codex_home),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert str(newer.value) == codex_capture.NEWER_DB_MESSAGE


def test_ended_codex_capture_refuses_when_file_grows_or_session_revives(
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
            out.write(lines(started("t9", ordinal=9)))
        return result

    monkeypatch.setattr(session_capture, "seal", grow)
    with pytest.raises(Refused) as changed:
        capture_ended(
            Ended(SID, fleet.codex_home),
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
            100: Process(1, BEGAN, "codex"),
        },
    )
    with pytest.raises(Refused) as revived:
        capture_ended(
            Ended(SID, fleet.codex_home, frozenset({Generation(100, int(BEGAN.timestamp()))})),
            fleet.parent,
            fleet.homes.values(),
            env=fleet.env,
            allow=lambda _sid, _path: None,
            locate=_no_locate,
        )
    assert revived.value.reason == Reason.SESSION_CHANGED
