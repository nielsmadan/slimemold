import json
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import pytest

from origin_observer_fixture import clock
from receipt_replay_fixture import PROCESS, SESSION, seed
from slimemold.attempt_origin import stored
from slimemold.attempt_readiness import answer_startup, check_readiness, saved_exchange
from slimemold.attempt_receipt import Answer, Evidence, Failure, Pin, Progress, replay
from slimemold.attempt_snapshot import read_snapshot
from slimemold.clock_io import JSON
from slimemold.dispatch import transaction
from slimemold.leftover_sessions import Generation

MID = "bh_0123456789ab"
OTHER = "5e0691be-5180-4235-ad21-9dc4841c680f"
STAMP = "2027-01-15T08:00:00"
OK: JSON = {"schema_version": 1, "status": "ok", "warnings": []}


@dataclass(frozen=True)
class Case:
    directory: Path
    attempt: str
    deadline: int

    @property
    def handle(self) -> str:
        return f"spore-{self.attempt}"

    def board(self, session: str | None = SESSION) -> JSON:
        return OK | {"participants": [{"handle": self.handle, "route": session, "kind": "agent"}]}

    def tick(self, receipt: JSON | None = None, answer: Answer | None = None) -> Progress:
        return replay(
            self.directory,
            self.attempt,
            Evidence(self.board(), receipt, answer),
            clock=lambda: self.deadline - 1,
        )

    def target(self) -> JSON:
        return {
            "kind": "session",
            "session_id": SESSION,
            "harness": "antigravity",
            "agent": None,
            "process_generation": {"pid": PROCESS.pid, "started_at": STAMP + "Z"},
        }

    def msg(self, command: tuple[str, ...] | None, state: str) -> JSON:
        assert command is not None
        return {"id": MID, "key": command[3], "state": state, "target": self.target()}

    def answer(self, progress: Progress) -> Answer:
        return Answer(progress.exchange.challenge, self.handle, "antigravity", SESSION, PROCESS)


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    deadline = int(time.time()) + 600
    return Case(clock(tmp_path)[1], seed(tmp_path, deadline), deadline)


def test_send_answer_and_status(case: Case) -> None:
    first = case.tick()
    assert first.command == (
        "bellhop",
        "send",
        "--key",
        f"startup-{case.attempt}-{first.exchange.challenge}",
        SESSION,
        (
            f"Startup check for {case.handle}. Answer attempt {case.attempt} with challenge "
            f"{first.exchange.challenge}."
        ),
        "--session-only",
        "--json",
    )
    pending = case.msg(first.command, "pending")
    after_send = case.tick(OK | {"message": pending})
    assert after_send.command == ("bellhop", "status", MID, "--json")
    assert after_send.exchange.message_id == MID
    sent = pending | {"state": "sent"}
    answered = case.tick(OK | {"messages": [sent]}, case.answer(first))
    assert (answered.state, answered.exchange.answered, answered.exchange.delivered) == (
        "waiting",
        True,
        False,
    )
    status = OK | {"messages": [sent | {"state": "confirmed"}]}
    ready = case.tick(status)
    assert (ready.state, ready.deadline, ready.session, ready.process, ready.command) == (
        "ready",
        case.deadline,
        SESSION,
        PROCESS,
        None,
    )
    assert ready.exchange.message_id == MID
    assert ready.exchange.challenge == first.exchange.challenge


@pytest.mark.parametrize("caller", ["key", "handle", "harness", "session", "pid", "seconds"])
def test_only_correct_caller_completes(case: Case, caller: str) -> None:
    first = case.tick()
    confirmed = case.tick(OK | {"message": case.msg(first.command, "confirmed")})
    assert (confirmed.state, confirmed.exchange.delivered, confirmed.command) == (
        "waiting",
        True,
        None,
    )
    valid = case.answer(first)
    wrong = {
        "key": replace(valid, challenge="wrong-key"),
        "handle": replace(valid, handle="other"),
        "harness": replace(valid, harness="pi"),
        "session": replace(valid, session=OTHER),
        "pid": replace(valid, process=Generation(PROCESS.pid + 1, PROCESS.started_at)),
        "seconds": replace(valid, process=Generation(PROCESS.pid, PROCESS.started_at + 1)),
    }[caller]
    assert case.tick(answer=wrong) == confirmed
    assert case.tick(answer=valid).state == "ready"


@pytest.mark.parametrize("mode", ["null", "omitted", "malformed"])
def test_legacy_post_push_row_cannot_gain_credit(case: Case, mode: str) -> None:
    first = case.tick()
    target = case.target()
    if mode == "omitted":
        del target["process_generation"]
    else:
        target["process_generation"] = (
            None if mode == "null" else {"pid": True, "started_at": STAMP}
        )
    sent = case.msg(first.command, "sent")
    legacy = case.tick(OK | {"message": sent | {"target": target}}, case.answer(first))
    assert (legacy.state, legacy.exchange.message_id, legacy.exchange.pin) == (
        "waiting",
        MID,
        Pin.MISSING,
    )
    still_waiting = case.tick(OK | {"messages": [sent | {"state": "confirmed"}]})
    assert still_waiting == legacy
    expired = replay(
        case.directory, case.attempt, Evidence(case.board()), clock=lambda: case.deadline
    )
    assert (expired.state, expired.exchange.failure, expired.exchange.message_id) == (
        "failed",
        Failure.DEADLINE,
        MID,
    )
    assert case.tick(OK | {"messages": [sent]}) == expired


def test_pending_null_can_observe_pre_push_pin(case: Case) -> None:
    first = case.tick()
    pending = case.msg(first.command, "pending")
    case.tick(OK | {"message": pending | {"target": case.target() | {"process_generation": None}}})
    pinned = case.tick(OK | {"messages": [pending | {"state": "sent"}]})
    assert (pinned.state, pinned.exchange.message_id, pinned.exchange.pin) == (
        "waiting",
        MID,
        Pin.PRESENT,
    )
    assert (
        case.tick(OK | {"messages": [pending | {"state": "confirmed"}]}, case.answer(first)).state
        == "ready"
    )


@pytest.mark.parametrize(
    "mode", ["legacy-pending", "sending-null", "retry-lost-pin", "retry-kept-pin"]
)
def test_only_known_pre_push_pin_can_confirm(case: Case, mode: str) -> None:
    first = case.tick()
    pending = case.msg(first.command, "pending")
    target = case.target()
    if mode == "legacy-pending":
        del target["process_generation"]
    if mode == "sending-null":
        target["process_generation"] = None
    state = "sending" if mode == "sending-null" or mode.startswith("retry-") else "pending"
    case.tick(OK | {"message": pending | {"state": state, "target": target}})
    if mode.startswith("retry-"):
        retry_target = target if mode == "retry-kept-pin" else target | {"process_generation": None}
        retried = case.tick(OK | {"messages": [pending | {"target": retry_target}]})
        assert retried.command == ("bellhop", "status", MID, "--json")
    confirmed = case.tick(OK | {"messages": [pending | {"state": "confirmed"}]}, case.answer(first))
    expected = ("ready", Pin.PRESENT) if mode == "retry-kept-pin" else ("waiting", Pin.MISSING)
    assert (confirmed.state, confirmed.exchange.pin) == expected


@pytest.mark.parametrize("phase", ["send", "status"])
@pytest.mark.parametrize(
    ("suffix", "pid", "expected"),
    [
        ("Z", PROCESS.pid, None),
        (".000000000000000Z", PROCESS.pid, None),
        (".000+00:00", PROCESS.pid, None),
        (".000000000000001Z", PROCESS.pid, Failure.GENERATION),
        ("Z", PROCESS.pid + 1, Failure.GENERATION),
        ("+01:00", PROCESS.pid, "waiting"),
    ],
)
def test_exact_generation(
    case: Case, phase: str, suffix: str, pid: int, expected: str | None
) -> None:
    first = case.tick()
    msg = case.msg(first.command, "pending")
    target = case.target() | {"process_generation": {"pid": pid, "started_at": STAMP + suffix}}
    confirmed = msg | {"target": target, "state": "confirmed"}
    if phase == "status":
        case.tick(OK | {"message": msg})
        wire = OK | {"messages": [confirmed]}
    else:
        wire = OK | {"message": confirmed}
    result = case.tick(wire, case.answer(first))
    assert result.exchange.failure == (None if expected == "waiting" else expected)
    assert result.state == (
        "ready" if expected is None else "waiting" if expected == "waiting" else "failed"
    )


@pytest.mark.parametrize(
    ("change", "failure"),
    [
        ({"id": "bh_ffffffffffff"}, Failure.ID),
        ({"key": "wrong"}, Failure.TARGET),
        ({"state": "failed"}, Failure.DELIVERY),
        ({"target": {"session_id": OTHER}}, Failure.TARGET),
        ({"target": {"harness": "pi"}}, Failure.TARGET),
        ({"target": {"kind": "agent"}}, Failure.TARGET),
        ({"target": {"agent": "named-agent"}}, Failure.TARGET),
        (
            {
                "target": {
                    "process_generation": {"pid": PROCESS.pid, "started_at": "2027-01-15T08:00:01Z"}
                }
            },
            Failure.GENERATION,
        ),
    ],
)
def test_explicit_mismatch_keeps_first_id(case: Case, change: JSON, failure: Failure) -> None:
    first = case.tick()
    msg = case.msg(first.command, "sent")
    case.tick(OK | {"message": msg})
    if "target" in change:
        change = {"target": case.target() | change["target"]}
    failed = case.tick(OK | {"messages": [msg | change]}, case.answer(first))
    assert (failed.state, failed.exchange.failure, failed.exchange.message_id, failed.command) == (
        "failed",
        failure,
        MID,
        None,
    )


def test_warning_and_wrong_envelopes_do_not_prove_delivery(case: Case) -> None:
    first = case.tick()
    msg = case.msg(first.command, "confirmed")
    warned = OK | {"warnings": ["incomplete evidence"]}
    for wire in (
        OK | {"messages": [msg]},
        warned | {"message": msg},
        OK | {"message": msg | {"id": "x"}},
    ):
        assert case.tick(wire) == first
    sent = case.tick(OK | {"message": msg | {"state": "sent"}})
    old = case.target()
    del old["process_generation"]
    for wire in (
        OK | {"message": msg},
        warned | {"messages": [msg]},
        OK | {"messages": []},
        OK | {"messages": [msg, msg]},
        OK | {"messages": {}},
    ):
        assert case.tick(wire) == sent
    missing = case.tick(OK | {"messages": [msg | {"target": old}]})
    assert (missing.state, missing.exchange.message_id, missing.exchange.pin) == (
        "waiting",
        MID,
        Pin.MISSING,
    )


@pytest.mark.parametrize("field", ["key", "harness"])
@pytest.mark.parametrize("phase", ["send", "status"])
def test_receipt_requires_complete_target(case: Case, field: str, phase: str) -> None:
    first = case.tick()
    sent = case.msg(first.command, "sent")
    confirmed = case.msg(first.command, "confirmed")
    del (confirmed if field == "key" else confirmed["target"])[field]
    if phase == "status":
        expected = case.tick(OK | {"message": sent}, case.answer(first))
        wire = OK | {"messages": [confirmed]}
    else:
        expected = case.tick(answer=case.answer(first))
        wire = OK | {"message": confirmed}
    assert case.tick(wire) == expected


def test_typed_push_rejection(case: Case) -> None:
    first = case.tick()
    failed = case.tick(
        {
            "schema_version": 1,
            "status": "error",
            "exit_code": 1,
            "error": {"code": "push_rejected"},
            "message": case.msg(first.command, "failed"),
        }
    )
    assert (failed.state, failed.exchange.failure, failed.exchange.message_id) == (
        "failed",
        Failure.DELIVERY,
        MID,
    )


@pytest.mark.parametrize("mode", ["other-root", "duplicate-handle", "duplicate-route", "human"])
def test_join_is_independent_of_receipt(case: Case, mode: str) -> None:
    first = case.tick()
    board = case.board(OTHER if mode == "other-root" else SESSION)
    person = board["participants"][0]
    if mode == "duplicate-handle":
        board["participants"].append(person | {"route": OTHER})
    if mode == "duplicate-route":
        board["participants"].append(person | {"handle": "other"})
    if mode == "human":
        person["kind"] = "human"
    failed = replay(
        case.directory,
        case.attempt,
        Evidence(board, OK | {"message": case.msg(first.command, "confirmed")}, case.answer(first)),
        clock=lambda: case.deadline - 1,
    )
    assert (failed.state, failed.exchange.failure, failed.session, failed.process) == (
        "failed",
        Failure.JOIN,
        SESSION,
        PROCESS,
    )


def test_deadline_is_sampled_under_the_dispatch_lock(case: Case) -> None:
    def now() -> float:
        with (
            pytest.raises(sqlite3.OperationalError, match="locked"),
            transaction(case.directory, initialize=False, timeout=0),
        ):
            pass
        return case.deadline - 1

    assert (
        replay(case.directory, case.attempt, Evidence(case.board()), clock=now).state == "waiting"
    )


def test_valid_receipt_and_answer_cannot_settle_at_deadline(case: Case) -> None:
    first = case.tick()
    valid = Evidence(
        case.board(), OK | {"message": case.msg(first.command, "confirmed")}, case.answer(first)
    )
    final = replay(case.directory, case.attempt, valid, clock=lambda: case.deadline)
    assert (final.state, final.exchange.failure, final.exchange.message_id, final.command) == (
        "failed",
        Failure.DEADLINE,
        None,
        None,
    )
    assert case.tick(valid.receipt, valid.answer) == final


def test_origin_alone_is_not_join(case: Case) -> None:
    for board in (None, {}, case.board(None), OK | {"participants": []}):
        progress = replay(
            case.directory, case.attempt, Evidence(board), clock=lambda: case.deadline - 1
        )
        assert (progress.state, progress.session, progress.command) == ("waiting", SESSION, None)


def test_replay_preserves_ordinary_readers_and_guards(case: Case) -> None:
    def forbidden(_argv: tuple[str, ...]) -> JSON:
        pytest.fail("ordinary readiness must refuse before messaging")

    before = read_snapshot(case.directory)
    assert before is not None
    first = case.tick()
    case.tick(OK | {"message": case.msg(first.command, "sent")})
    after = read_snapshot(case.directory)
    assert after is not None
    assert after["attempts"] == before["attempts"]
    with transaction(case.directory, initialize=False, read_only=True) as db:
        origin = stored(db, case.attempt)
        assert origin is not None and (origin.deadline, origin.session, origin.process) == (
            case.deadline,
            SESSION,
            PROCESS,
        )
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("SELECT attempt_id FROM attempts").fetchall() == [(case.attempt,)]
        assert saved_exchange(db, case.attempt) is None
    with pytest.raises(ValueError, match="does not support readiness"):
        check_readiness(case.directory, case.attempt, case.deadline + 900, forbidden)
    with pytest.raises(ValueError, match="does not support readiness"):
        answer_startup(case.directory, case.attempt, first.exchange.challenge, forbidden)


def run(home: Path, *args: str) -> JSON:
    cli = Path(__file__).with_name("receipt_replay_fixture.py")
    result = subprocess.run(
        (sys.executable, str(cli), "--home", str(home), *args),
        env={"HOME": str(home)},
        check=True,
        text=True,
        capture_output=True,
        timeout=5,
    )
    data: JSON = json.loads(result.stdout)
    return data


def test_file_backed_replay_restarts_after_send(tmp_path: Path) -> None:
    home = tmp_path / "private"
    home.mkdir(mode=0o700)
    started = run(home, "seed")
    assert started["origin"] == "synthetic"
    attempt = started["attempt"]
    case = Case(home / "state/slimemold/clock", attempt, 0)

    def evidence(name: str, raw: JSON) -> str:
        path = home / f"{name}.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        path.chmod(0o600)
        return str(path)

    base = ("step", "--attempt", attempt, "--board", evidence("board", case.board()))
    first = run(home, *base)
    assert first["command"][4] == SESSION
    msg = case.msg(tuple(first["command"]), "sent")
    sent = run(home, *base, "--receipt", evidence("send", OK | {"message": msg}))
    resumed = run(home, *base)
    assert resumed == sent | {"evidence": {"board": "supplied", "receipt": None, "answer": None}}
    assert resumed["deadline"] == first["deadline"]
    assert resumed["command"] == ["bellhop", "status", MID, "--json"]
    assert resumed["exchange"]["challenge"] == first["exchange"]["challenge"]
    status = evidence("status", OK | {"messages": [msg | {"state": "confirmed"}]})
    confirmed = run(home, *base, "--receipt", status)
    assert (confirmed["state"], confirmed["exchange"]["delivered"]) == ("waiting", True)
    valid = Answer(first["exchange"]["challenge"], case.handle, "antigravity", SESSION, PROCESS)
    final = run(home, *base, "--answer", evidence("caller", asdict(valid)))
    assert (final["state"], final["session"], final["process"]) == (
        "ready",
        SESSION,
        asdict(PROCESS),
    )
    with transaction(case.directory, initialize=False, read_only=True) as db:
        assert db.execute("SELECT attempt_id FROM attempts").fetchall() == [(attempt,)]
