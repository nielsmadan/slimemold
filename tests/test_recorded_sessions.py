import json
import os
import sqlite3
import subprocess
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from slimemold import (
    attempt_origin,
    attempt_origin_acceptance,
    attempt_origin_shutdown,
    launch_records,
    recorded_sessions,
    retirement_record,
    terminal,
)
from slimemold.attempt_accept import accept_diagnosis
from slimemold.attempt_drop import record_drop
from slimemold.attempt_members import StartedMember, pin_launch
from slimemold.attempt_readiness import SCHEMA as READINESS
from slimemold.attempt_start import ROOTS, STARTS
from slimemold.cli import main
from slimemold.dispatch import NAME, Request, begin_attempt, record_request, transaction
from slimemold.launch_records import Kind
from slimemold.leftover_sessions import Generation, member_files
from slimemold.self_exit import Process

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
AT = int(STAMP.timestamp())
AGENT_SESSION = "aaaaaaaa-0000-4000-8000-000000000001"
ENDED_SESSION = "aaaaaaaa-0000-4000-8000-000000000002"
THREAD = "aaaaaaaa-0000-7000-8000-000000000003"
OTHER = "aaaaaaaa-0000-4000-8000-000000000004"


@dataclass
class Studio:
    clock: Path
    table: dict[int, Process]
    reported: list[dict[str, object]]
    problems: list[str]
    reporter_exit: int = 0
    next_pid: int = 100
    open: list[tuple[launch_records.Launch, launch_records.Member]] = field(default_factory=list)

    def command(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        assert list(argv) == ["hooklinesinker", "sessions", "--json"]
        answer = {"protocol": 1, "sessions": self.reported, "problems": self.problems}
        return subprocess.CompletedProcess(list(argv), self.reporter_exit, json.dumps(answer), "")

    def member(
        self,
        launch: launch_records.Launch,
        kind: Kind,
        session: str | None,
    ) -> StartedMember:
        owner = self.next_pid
        child = owner if kind is Kind.PI else owner + 1
        self.next_pid += 10
        self.table[owner] = Process(1, STAMP, "host")
        if child != owner:
            self.table[child] = Process(owner, STAMP, "harness")
        item = launch_records.Member(kind, uuid4().hex, owner, child, session)
        launch_records.started(launch, item, self.table)
        self.open.append((launch, item))
        return StartedMember(
            Generation(owner, AT), None if child == owner else Generation(child, AT)
        )

    def end(self, *kinds: Kind, at: int = AT + 60, session: str | None = None) -> None:
        ending = [entry for entry in self.open if not kinds or entry[1].kind in kinds]
        self.open = [entry for entry in self.open if entry not in ending]
        for launch, item in ending:
            launch_records.ended(launch, replace(item, session=item.session or session), at)
            for pid in {item.owner, item.child}:
                del self.table[pid]

    def vanish(self) -> None:
        for pid in [pid for pid in self.table if pid != os.getpid()]:
            del self.table[pid]

    def report(self, harness: str, session: str, **running: object) -> None:
        self.reported.append(
            {"protocol": 1, "agent": harness, "session": {"id": session}, **running}
        )

    def launch(self, agent: str, harness: str, home: str | None = None) -> launch_records.Launch:
        token = uuid4().hex[:8] if harness == "codex" else uuid4().hex
        return launch_records.Launch(agent, token, self.clock / "launches", home)

    def attempt(self, task: str) -> str:
        receipt = record_request(self.clock, Request("project", task, "lead", "profile", "Brief"))
        return begin_attempt(self.clock, receipt).id

    def spore(self, task: str, harness: str, *, ready: bool = True) -> tuple[str, str]:
        attempt = self.attempt(task)
        session = THREAD if harness == "codex" else str(UUID(attempt))
        launch = self.launch(f"spore-{attempt}", harness)
        kinds = launch_records.dispatch_roles(harness)
        started = {
            kind: self.member(launch, kind, None if harness == "codex" else session)
            for kind in kinds
        }
        pin_launch(self.clock, attempt, (launch.agent, harness, launch.id), started)
        with transaction(self.clock, initialize=False) as db:
            db.execute(READINESS)
            db.execute(
                "INSERT INTO attempt_readiness VALUES (?,?,?,?,?,?,?)",
                (attempt, 1, uuid4().hex, session, ready, ready, None if ready else "timed out"),
            )
        return attempt, session

    def damage(self, sql: str, *values: object) -> None:
        with closing(sqlite3.connect(self.clock / NAME)) as db, db:
            db.execute(sql, values)


@pytest.fixture
def studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Studio:
    result = Studio(tmp_path / "slimemold/clock", {os.getpid(): Process(1, STAMP, "test")}, [], [])
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(terminal, "command", result.command)
    monkeypatch.setattr(recorded_sessions, "processes", lambda: result.table)
    monkeypatch.setattr("slimemold.attempt_members.processes", lambda: result.table)
    return result


type Listing = tuple[dict[str, dict[str, object]], list[str]]


def listing(capsys: pytest.CaptureFixture[str]) -> Listing:
    assert main(["sessions", "--recorded", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document.keys() == {"schema_version", "sessions", "problems"}
    assert document["schema_version"] == 1
    rows = {row["session_id"]: row for row in document["sessions"]}
    assert len(rows) == len(document["sessions"])
    return rows, document["problems"]


def test_nothing_recorded_is_an_empty_list_and_creates_nothing(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    assert listing(capsys) == ({}, [])
    assert not studio.clock.exists()


def test_a_live_and_an_ended_agent_session_are_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.member(studio.launch("alder", "claude", "/homes/claude"), Kind.CLAUDE, AGENT_SESSION)
    studio.member(studio.launch("birch", "pi"), Kind.PI, ENDED_SESSION)
    studio.end(Kind.PI)
    studio.report("claude", OTHER, running=True)
    rows, problems = listing(capsys)
    assert rows == {
        AGENT_SESSION: {
            "harness": "claude",
            "session_id": AGENT_SESSION,
            "home": "/homes/claude",
            "agent": "alder",
            "spore": None,
            "running": True,
            "ended_at": None,
            "resume": False,
        },
        ENDED_SESSION: {
            "harness": "pi",
            "session_id": ENDED_SESSION,
            "home": None,
            "agent": "birch",
            "spore": None,
            "running": False,
            "ended_at": "2026-01-01T00:01:00Z",
            "resume": False,
        },
    }
    assert problems == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
@pytest.mark.parametrize("outcome", ["open", "accepted", "dropped"])
def test_a_spore_session_carries_its_task_and_outcome(
    studio: Studio, capsys: pytest.CaptureFixture[str], harness: str, outcome: str
) -> None:
    attempt, session = studio.spore("task", harness)
    if outcome == "accepted":
        accept_diagnosis(studio.clock, attempt, [("cause", "found", "log")], lambda: "lead")
    if outcome == "dropped":
        record_drop(studio.clock, attempt, "not needed", lambda: "lead")
    rows, problems = listing(capsys)
    assert problems == []
    assert [*rows] == [session]
    assert rows[session]["agent"] is None
    assert (rows[session]["harness"], rows[session]["running"]) == (harness, True)
    assert rows[session]["spore"] == {
        "attempt": attempt,
        "project": "project",
        "task": "task",
        "outcome": outcome,
    }
    assert rows[session]["ended_at"] is None
    studio.end()
    row = listing(capsys)[0][session]
    assert (row["running"], row["ended_at"]) == (False, "2026-01-01T00:01:00Z")
    assert row["spore"] == rows[session]["spore"]


def test_a_spore_outlives_its_launch_records(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    _, session = studio.spore("task", "claude")
    for path in (studio.clock / "launches").iterdir():
        path.unlink()
    studio.vanish()
    rows, problems = listing(capsys)
    assert ([*rows], rows[session]["running"], problems) == ([session], False, [])
    assert rows[session]["ended_at"] is None


def test_a_spore_ends_when_slime_mold_recorded_that_its_processes_were_gone(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    attempt, session = studio.spore("task", "codex")
    retired = "attempt_retirements"
    with transaction(studio.clock, initialize=False) as db:
        db.execute(retirement_record.SCHEMA.format(table=retired))
        db.execute(
            f"INSERT INTO {retired} VALUES (?,?,?,?,?,NULL)",  # noqa: S608
            (attempt, uuid4().hex, session, AT, AT),
        )
    studio.vanish()

    def seen() -> tuple[object, object]:
        row = listing(capsys)[0][session]
        return row["running"], row["ended_at"]

    assert seen() == (False, None)
    studio.damage(f"UPDATE {retired} SET exited_at=?", AT + 90)  # noqa: S608
    assert seen() == (False, "2026-01-01T00:01:30Z")
    studio.report("codex", session, running=True)
    assert seen() == (True, None)


def test_an_accepted_spore_without_a_recorded_exit_has_not_ended(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    attempt, session = studio.spore("task", "pi")
    accept_diagnosis(studio.clock, attempt, [("cause", "found", "log")], lambda: "lead")
    studio.vanish()
    row = listing(capsys)[0][session]
    assert (row["running"], row["ended_at"]) == (False, None)


def test_a_closed_codex_terminal_is_not_the_end_of_its_session(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    _, session = studio.spore("task", "codex")
    studio.end(Kind.CODEX_TERMINAL)
    assert listing(capsys)[0][session]["running"] is True
    studio.vanish()
    row = listing(capsys)[0][session]
    assert (row["running"], row["ended_at"]) == (False, None)


@pytest.mark.parametrize("column", ["session='other'", f"exited_at={AT - 1}"])
def test_an_exit_that_belongs_to_another_session_is_a_problem(
    studio: Studio, capsys: pytest.CaptureFixture[str], column: str
) -> None:
    attempt, session = studio.spore("task", "claude")
    studio.damage(retirement_record.SCHEMA.format(table="attempt_claude_retirements"))
    studio.damage(
        "INSERT INTO attempt_claude_retirements VALUES (?,?,?,?,?,?)",
        *(attempt, uuid4().hex, session, AT, AT, AT + 90),
    )
    studio.vanish()
    assert listing(capsys)[0][session]["ended_at"] == "2026-01-01T00:01:30Z"
    studio.damage(f"UPDATE attempt_claude_retirements SET {column}")  # noqa: S608
    rows, problems = listing(capsys)
    assert rows == {}
    assert problems[0] == (
        f"dispatch attempt {attempt}: a recorded exit does not belong to this session"
    )


def test_a_launch_ends_with_its_last_member_or_an_earlier_verified_exit(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = studio.launch("alder", "claude")
    for at in (AT + 120, AT + 60):
        studio.member(launch, Kind.CLAUDE, AGENT_SESSION)
        studio.end(at=at)
    attempt, session = studio.spore("task", "claude")
    studio.end(at=AT + 60)
    studio.damage(retirement_record.SCHEMA.format(table="attempt_claude_retirements"))
    studio.damage(
        "INSERT INTO attempt_claude_retirements VALUES (?,?,?,?,?,?)",
        *(attempt, uuid4().hex, session, AT, AT, AT + 90),
    )
    rows, _ = listing(capsys)
    assert rows[AGENT_SESSION]["ended_at"] == "2026-01-01T00:02:00Z"
    assert rows[session]["ended_at"] == "2026-01-01T00:01:00Z"


def test_a_launch_has_ended_only_when_each_of_its_members_has(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = studio.launch("alder", "claude")
    studio.member(launch, Kind.CLAUDE, AGENT_SESSION)
    studio.end()
    studio.member(launch, Kind.CLAUDE, AGENT_SESSION)
    studio.vanish()
    row = listing(capsys)[0][AGENT_SESSION]
    assert (row["running"], row["ended_at"]) == (False, None)


def test_a_session_has_ended_only_when_each_of_its_launches_has(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    for at, shown in ((AT + 120, "00:02:00"), (AT + 60, "00:02:00"), (AT + 180, "00:03:00")):
        studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
        studio.end(at=at)
        assert listing(capsys)[0][AGENT_SESSION]["ended_at"] == f"2026-01-01T{shown}Z"
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
    studio.vanish()
    row = listing(capsys)[0][AGENT_SESSION]
    assert (row["running"], row["ended_at"]) == (False, None)


def test_an_end_that_is_no_time_is_a_problem(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = studio.launch("alder", "pi")
    studio.member(launch, Kind.PI, ENDED_SESSION)
    studio.end()
    [path] = (studio.clock / "launches").iterdir()
    path.write_text(json.dumps({**json.loads(path.read_text()), "ended_at": 10**18}))
    assert listing(capsys) == (
        {},
        [f"pi session {ENDED_SESSION}: its recorded end is not a time"],
    )


def test_an_original_antigravity_session_names_its_recorded_home(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    attempt = studio.attempt("task")
    start = attempt_origin.OriginStart(attempt, (f"spore-{attempt}", "antigravity", attempt), 1)
    with transaction(studio.clock, initialize=False) as db:
        attempt_origin.reserve(db, studio.clock, start, app_home=Path("/homes/antigravity"))
    assert listing(capsys) == (
        {},
        ["no session ID was recorded for 1 antigravity launch of spores"],
    )
    studio.damage(
        "UPDATE attempt_origin_starts SET pid=7,started_at=?,native_session_id=?", AT, OTHER
    )
    rows, problems = listing(capsys)
    assert problems == []
    assert (rows[OTHER]["harness"], rows[OTHER]["home"]) == ("antigravity", "/homes/antigravity")
    with transaction(studio.clock, initialize=False) as db:
        db.execute(attempt_origin_acceptance.SCHEMA.format(table="attempt_origin_merges"))
        db.execute("INSERT INTO attempt_origin_merges VALUES (?,'lead','[]',?)", (attempt, AT))
        db.execute(attempt_origin_shutdown.SCHEMA)
        db.execute(
            "INSERT INTO attempt_origin_shutdowns VALUES (?,?,'close','submitted',?)",
            (attempt, uuid4().hex, AT + 60),
        )
    row = listing(capsys)[0][OTHER]
    assert row["ended_at"] == "2026-01-01T00:01:00Z"
    assert row["spore"] == {
        "attempt": attempt,
        "project": "project",
        "task": "task",
        "outcome": "accepted",
    }


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE attempt_managed_origins SET app_home='../../etc'",
        "UPDATE attempt_origin_starts SET harness='elsewhere'",
    ],
)
def test_a_damaged_antigravity_row_is_a_problem(
    studio: Studio, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    attempt = studio.attempt("task")
    start = attempt_origin.OriginStart(attempt, (f"spore-{attempt}", "antigravity", attempt), 1)
    with transaction(studio.clock, initialize=False) as db:
        attempt_origin.reserve(db, studio.clock, start, app_home=Path("/homes/antigravity"))
    studio.damage(damage)
    rows, problems = listing(capsys)
    assert (rows, len(problems)) == ({}, 1)
    assert problems[0].startswith(f"dispatch attempt {attempt}: invalid ")


def test_a_codex_agent_is_listed_once_its_launch_record_names_the_thread(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = studio.launch("cedar", "codex")
    studio.member(launch, Kind.CODEX_SERVER, None)
    studio.member(launch, Kind.CODEX_TERMINAL, None)
    assert listing(capsys) == (
        {},
        ["no session ID was recorded for 1 codex launch of permanent agents"],
    )
    studio.end(Kind.CODEX_SERVER, session=THREAD)
    row = listing(capsys)[0][THREAD]
    assert (row["running"], row["ended_at"]) == (True, None)
    studio.end(Kind.CODEX_TERMINAL)
    rows, problems = listing(capsys)
    assert ([*rows], problems) == ([THREAD], [])
    assert (rows[THREAD]["agent"], rows[THREAD]["running"]) == ("cedar", False)


def test_an_unverified_codex_spore_is_a_problem_and_not_a_session(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.spore("task", "codex", ready=False)
    assert listing(capsys) == ({}, ["no session ID was recorded for 1 codex launch of spores"])


def test_an_attempt_that_started_without_a_record_is_a_problem(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    attempt = studio.attempt("task")
    assert listing(capsys) == ({}, [])
    with transaction(studio.clock, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)",
            (attempt, f"spore-{attempt}", "pi", attempt),
        )
    assert listing(capsys) == ({}, ["no session ID was recorded for 1 pi launch of spores"])
    launch = studio.launch(f"spore-{attempt}", "pi")
    studio.member(launch, Kind.PI, str(UUID(attempt)))
    rows, problems = listing(capsys)
    assert ([*rows], problems) == ([str(UUID(attempt))], [])


@pytest.mark.parametrize("text", ["", "{", "[]", '{"schema_version": 1}'])
def test_a_damaged_launch_record_is_a_problem_and_the_others_stay(
    studio: Studio, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
    [damaged] = (studio.clock / "launches").iterdir()
    studio.member(studio.launch("birch", "pi"), Kind.PI, ENDED_SESSION)
    damaged.write_text(text)
    rows, problems = listing(capsys)
    assert [*rows] == [ENDED_SESSION]
    assert len(problems) == 1
    assert problems[0].startswith(f"launch record {damaged.name}: ")


def test_a_damaged_attempt_hides_only_its_own_session(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    damaged, _ = studio.spore("first", "claude")
    _, session = studio.spore("second", "pi")
    studio.damage("DELETE FROM attempt_processes WHERE attempt_id=?", damaged)
    rows, problems = listing(capsys)
    assert [*rows] == [session]
    assert problems[0] == f"dispatch attempt {damaged}: incomplete or duplicate launch members"
    assert problems[1].endswith("its dispatch attempt could not be read")


def test_an_unreadable_dispatch_store_never_turns_a_spore_into_an_agent(
    studio: Studio, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recorded_sessions, "READ_WAIT", 0)
    studio.spore("task", "claude")
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
    (studio.clock / NAME).write_bytes(b"damaged")
    rows, problems = listing(capsys)
    assert [*rows] == [AGENT_SESSION]
    assert problems[0].startswith("dispatch store unavailable: ")


def test_a_launch_that_names_another_session_than_its_attempt_is_not_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    attempt = studio.attempt("task")
    studio.member(studio.launch(f"spore-{attempt}", "pi"), Kind.PI, OTHER)
    rows, problems = listing(capsys)
    assert rows == {}
    assert len(problems) == 1
    assert problems[0].endswith("its session is not the one recorded for the attempt")


def test_a_worker_whose_launch_record_names_another_session_is_not_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    _, session = studio.spore("task", "pi")
    [path] = (studio.clock / "launches").iterdir()
    path.write_text(json.dumps({**json.loads(path.read_text()), "session_id": OTHER}))
    for agent, named in (("alder", session), ("birch", OTHER)):
        studio.member(studio.launch(agent, "pi"), Kind.PI, named)
    studio.open = studio.open[1:]
    studio.end()
    rows, problems = listing(capsys)
    assert (rows, len(problems)) == ({}, 1)
    assert problems[0].endswith("its session is not the one recorded for the attempt")


def test_a_codex_worker_whose_server_ended_with_another_thread_is_not_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.spore("task", "codex")
    studio.end(session=OTHER)
    rows, problems = listing(capsys)
    assert (rows, len(problems)) == ({}, 1)
    assert problems[0].endswith("its session is not the one recorded for the attempt")


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_worker_with_a_record_of_another_launch_is_not_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str], harness: str
) -> None:
    attempt, session = studio.spore("task", harness)
    stale = studio.launch(f"spore-{attempt}", harness)
    kind = Kind.CODEX_SERVER if harness == "codex" else Kind.CLAUDE
    studio.member(stale, kind, None if harness == "codex" else session)
    rows, problems = listing(capsys)
    assert (rows, len(problems)) == ({}, 1)
    assert problems[0].endswith("its launch is not the one recorded for the attempt")


def test_a_worker_whose_launch_record_names_other_processes_is_not_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.spore("task", "pi")
    [path] = (studio.clock / "launches").iterdir()
    record = json.loads(path.read_text())
    path.write_text(json.dumps({**record, "owner": {**record["owner"], "pid": 7}}))
    rows, problems = listing(capsys)
    assert (rows, len(problems)) == ({}, 1)
    assert problems[0].endswith("its process is not the one recorded for the attempt")


def test_a_worker_with_a_record_of_another_harness_is_not_listed_under_either(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    attempt, session = studio.spore("task", "claude")
    studio.member(studio.launch(f"spore-{attempt}", "pi"), Kind.PI, session)
    rows, problems = listing(capsys)
    assert (rows, len(problems)) == ({}, 1)
    assert problems[0].endswith("its launch is not the one recorded for the attempt")


def test_a_worker_whose_startup_joined_another_session_is_a_problem(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    attempt, _ = studio.spore("task", "claude")
    studio.damage("UPDATE attempt_readiness SET session=?", OTHER)
    rows, problems = listing(capsys)
    assert rows == {}
    assert problems[0] == (
        f"dispatch attempt {attempt}: startup joined a different session than the one assigned"
    )


def test_a_dispatch_store_of_another_schema_is_a_problem(
    studio: Studio, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recorded_sessions, "READ_WAIT", 0)
    studio.attempt("task")
    studio.damage("PRAGMA user_version=2")
    assert listing(capsys) == (
        {},
        ["dispatch store unavailable: unsupported dispatch schema"],
    )


def test_a_session_recorded_with_two_homes_is_not_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    for home in ("/homes/one", "/homes/two"):
        studio.member(studio.launch("alder", "claude", home), Kind.CLAUDE, AGENT_SESSION)
    assert listing(capsys) == (
        {},
        [f"claude session {AGENT_SESSION}: recorded with more than one harness home"],
    )


def test_a_launch_directory_that_others_can_read_is_a_problem(
    studio: Studio, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recorded_sessions, "READ_WAIT", 0)
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
    (studio.clock / "launches").chmod(0o755)
    assert listing(capsys) == (
        {},
        ["launch records unavailable: launch record directory is not private"],
    )


@pytest.mark.parametrize("failures", [1, 3])
def test_a_record_pruned_during_the_scan_never_hides_the_others_silently(
    studio: Studio,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
) -> None:
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
    pruned = [FileNotFoundError(2, "No such file", "pruned.json")] * failures

    def racing(directory: Path, *, limit: int | None = None) -> object:
        if pruned:
            raise pruned.pop()
        return member_files(directory, limit=limit)

    monkeypatch.setattr(recorded_sessions, "READ_WAIT", 0)
    monkeypatch.setattr(recorded_sessions, "member_files", racing)
    rows, problems = listing(capsys)
    if failures == 1:
        assert ([*rows], problems) == ([AGENT_SESSION], [])
    else:
        assert rows == {}
        assert problems[0].startswith("launch records unavailable: ")


def test_a_session_recorded_for_two_owners_is_not_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    for agent in ("alder", "birch"):
        studio.member(studio.launch(agent, "claude"), Kind.CLAUDE, AGENT_SESSION)
    assert listing(capsys) == (
        {},
        [f"claude session {AGENT_SESSION}: recorded for more than one owner: alder, birch"],
    )


def test_running_is_false_only_when_processes_and_the_reporter_both_say_so(
    studio: Studio, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, ENDED_SESSION)
    studio.end()
    at = "2026-01-01T00:01:00Z"
    ended, unknown = (False, at), (None, None)

    def seen() -> tuple[object, object]:
        row = listing(capsys)[0][ENDED_SESSION]
        return row["running"], row["ended_at"]

    assert seen() == ended
    assert listing(capsys)[1] == []
    studio.problems.append("a hook is missing")
    assert listing(capsys)[1] == [
        recorded_sessions.UNSURE,
        "a hook is missing",
    ]
    assert seen() == unknown
    studio.problems.clear()
    studio.reporter_exit = 1
    assert seen() == unknown
    studio.reporter_exit = 0
    for reported, expected in (
        ({"running": True}, (True, None)),
        ({"running": None}, (True, None)),
        ({}, (True, None)),
        ({"running": False}, ended),
    ):
        studio.report("claude", ENDED_SESSION, **reported)
        assert seen() == expected
        studio.reported.clear()
    studio.reported.append({"protocol": 1, "running": True, "agent": "claude"})
    assert seen() == unknown
    studio.reported.clear()
    own = studio.table.pop(os.getpid())
    assert seen() == unknown
    studio.table[os.getpid()] = own
    assert seen() == ended

    def no_processes() -> dict[int, Process]:
        raise subprocess.TimeoutExpired("ps", 5)

    monkeypatch.setattr(recorded_sessions, "processes", no_processes)
    assert seen() == unknown


@pytest.mark.parametrize("gone", [0, 1])
def test_a_session_runs_while_its_host_or_its_harness_is_alive(
    studio: Studio, capsys: pytest.CaptureFixture[str], gone: int
) -> None:
    pid = studio.next_pid + gone
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
    del studio.table[pid]
    assert listing(capsys)[0][AGENT_SESSION]["running"] is True


def test_a_worker_without_its_launch_record_runs_while_its_stored_process_is_alive(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    _, session = studio.spore("task", "claude")
    for path in (studio.clock / "launches").iterdir():
        path.unlink()
    assert listing(capsys)[0][session]["running"] is True


def test_a_worker_that_starts_while_the_command_reads_is_no_problem(
    studio: Studio, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    read = recorded_sessions.launched

    def starting(directory: Path) -> object:
        studio.spore("late", "claude")
        return read(directory)

    monkeypatch.setattr(recorded_sessions, "launched", starting)
    rows, problems = listing(capsys)
    assert (len(rows), problems) == (1, [])


def test_a_session_resumed_while_processes_are_read_is_running(
    studio: Studio, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, ENDED_SESSION)
    studio.end()

    def resumed() -> dict[int, Process]:
        studio.report("claude", ENDED_SESSION, running=True)
        return studio.table

    monkeypatch.setattr(recorded_sessions, "processes", resumed)
    assert listing(capsys)[0][ENDED_SESSION]["running"] is True


def test_an_unaccounted_codex_process_leaves_ended_codex_sessions_unknown(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
    studio.member(studio.launch("cedar", "codex"), Kind.CODEX_SERVER, None)
    studio.end(session=THREAD)

    def seen() -> tuple[object, object, object, int]:
        rows, problems = listing(capsys)
        row = rows[THREAD]
        return row["running"], row["ended_at"], rows[AGENT_SESSION]["running"], len(problems)

    ended = (False, "2026-01-01T00:01:00Z", False, 0)
    assert seen() == ended
    studio.table[900] = Process(1, STAMP, "/usr/local/bin/codex")
    studio.table[901] = Process(900, STAMP, "/usr/local/bin/codex-code-mode-host")
    assert seen() == (None, None, False, 1)
    [problem] = listing(capsys)[1]
    assert problem.endswith("nor hooklinesinker account for 1 live Codex process")
    process = {"pid": 900, "startedAt": "2026-01-01T00:00:00Z"}
    studio.report("codex", OTHER, running=True, process=process)
    assert seen() == ended
    studio.reported.clear()
    studio.report("codex", OTHER, running=True, process={**process, "startedAt": "2025-01-01"})
    assert seen() == (None, None, False, 1)
    studio.reported.clear()
    del studio.table[900], studio.table[901]
    studio.member(studio.launch("cedar", "codex"), Kind.CODEX_SERVER, None)
    _, item = studio.open[-1]
    studio.table[item.child] = Process(item.owner, STAMP, "/usr/local/bin/codex")
    row = listing(capsys)[0][THREAD]
    assert (row["running"], row["ended_at"]) == (False, "2026-01-01T00:01:00Z")


def test_a_codex_process_is_no_problem_when_no_codex_session_is_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.member(studio.launch("alder", "claude"), Kind.CLAUDE, AGENT_SESSION)
    studio.table[900] = Process(1, STAMP, "/usr/local/bin/codex")
    rows, problems = listing(capsys)
    assert ([*rows], problems) == ([AGENT_SESSION], [])


def test_a_reused_process_id_does_not_keep_a_session_running(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = studio.next_pid
    studio.member(studio.launch("alder", "pi"), Kind.PI, AGENT_SESSION)
    studio.table[pid] = Process(1, STAMP + timedelta(seconds=1), "later")
    assert listing(capsys)[0][AGENT_SESSION]["running"] is False


def test_reading_changes_no_file(studio: Studio, capsys: pytest.CaptureFixture[str]) -> None:
    studio.spore("task", "claude")

    def state() -> dict[Path, tuple[int, bytes]]:
        return {
            path: (path.stat().st_mtime_ns, path.read_bytes())
            for path in studio.clock.rglob("*")
            if path.is_file()
        }

    before = state()
    with closing(sqlite3.connect(studio.clock / NAME)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        rows, problems = listing(capsys)
    assert (len(rows), problems) == (1, [])
    assert state() == before


@pytest.mark.parametrize("extra", [[], ["--json", "--config", "/fixture/config.toml"]])
def test_recorded_refuses_what_it_does_not_print(
    studio: Studio, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    assert main(["sessions", "--recorded", *extra]) == 2
    assert capsys.readouterr().err == (
        "slimemold sessions: --recorded needs --json and takes no --config\n"
    )


def test_a_relative_state_home_is_refused(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", "state")
    assert main(["sessions", "--recorded", "--json"]) == 1
    assert capsys.readouterr().err == (
        "slimemold sessions: the state home must be an absolute path\n"
    )


def test_permanent_codex_agent_is_listed_while_running_and_after_endings(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = studio.launch("cedar", "codex")
    studio.member(launch, Kind.CODEX_SERVER, None)
    studio.member(launch, Kind.CODEX_TERMINAL, None)
    server_member = studio.open[0][1]
    launch_records.record_session(
        launch,
        launch_records.Member(
            Kind.CODEX_SERVER,
            server_member.id,
            server_member.owner,
            server_member.child,
            THREAD,
        ),
    )

    rows, problems = listing(capsys)
    assert ([*rows], problems) == ([THREAD], [])
    assert (rows[THREAD]["agent"], rows[THREAD]["running"], rows[THREAD]["ended_at"]) == (
        "cedar",
        True,
        None,
    )

    studio.end(Kind.CODEX_SERVER)
    studio.end(Kind.CODEX_TERMINAL)
    rows, problems = listing(capsys)
    assert ([*rows], problems) == ([THREAD], [])
    assert rows[THREAD]["running"] is False
    assert rows[THREAD]["ended_at"] is not None


def test_permanent_codex_agent_keeps_id_on_reboot_when_processes_vanish(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = studio.launch("cedar", "codex")
    studio.member(launch, Kind.CODEX_SERVER, None)
    server_member = studio.open[0][1]
    launch_records.record_session(
        launch,
        launch_records.Member(
            Kind.CODEX_SERVER,
            server_member.id,
            server_member.owner,
            server_member.child,
            THREAD,
        ),
    )
    studio.vanish()
    rows, problems = listing(capsys)
    assert ([*rows], problems) == ([THREAD], [])
    assert (rows[THREAD]["running"], rows[THREAD]["ended_at"]) == (False, None)


def test_new_thread_in_same_codex_server_keeps_both_running_while_in_use(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = studio.launch("cedar", "codex")
    studio.member(launch, Kind.CODEX_SERVER, None)
    studio.member(launch, Kind.CODEX_TERMINAL, None)
    server_member = studio.open[0][1]
    for sid in (THREAD, OTHER):
        launch_records.record_session(
            launch,
            launch_records.Member(
                Kind.CODEX_SERVER,
                server_member.id,
                server_member.owner,
                server_member.child,
                sid,
            ),
        )
    rows, problems = listing(capsys)
    assert (set(rows), problems) == ({THREAD, OTHER}, [])
    for sid in (THREAD, OTHER):
        assert (rows[sid]["running"], rows[sid]["ended_at"]) == (True, None)

    studio.end(Kind.CODEX_SERVER)
    studio.end(Kind.CODEX_TERMINAL)
    rows, problems = listing(capsys)
    assert (set(rows), problems) == ({THREAD, OTHER}, [])
    for sid in (THREAD, OTHER):
        assert rows[sid]["running"] is False
        assert rows[sid]["ended_at"] is not None


def test_legacy_launch_record_without_sessions_field_is_still_listed(
    studio: Studio, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = studio.launch("cedar", "codex")
    studio.member(launch, Kind.CODEX_SERVER, THREAD)
    path = next((studio.clock / "launches").glob("cedar.*.codex-server.*.json"))
    legacy = json.loads(path.read_text())
    legacy.pop("sessions", None)
    path.write_text(json.dumps(legacy) + "\n")

    rows, problems = listing(capsys)
    assert ([*rows], problems) == ([THREAD], [])
    assert rows[THREAD]["running"] is True
