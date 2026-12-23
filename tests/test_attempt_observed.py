import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from origin_observer_fixture import clock
from receipt_replay_fixture import PROCESS, SESSION, seed
from slimemold import agy_transcript
from slimemold.attempt_observed import Controller
from slimemold.attempt_receipt import Evidence, Failure, Progress, replay
from slimemold.clock_io import JSON
from slimemold.dispatch import Request, begin_attempt, record_request, transaction

DEADLINE = 1_900_000_000
MID = "bh_0123456789ab"
PROCESS_START = "2027-01-15T08:00:00Z"
PREFIX = b'{"content":"previous turn"}\n'


def encoded(*records: JSON) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in records)


class Case:
    def __init__(self, home: Path, deadline: int = DEADLINE):
        self.home = home
        self.deadline = deadline
        self.attempt = seed(home, deadline)
        self.handle = f"spore-{self.attempt}"
        self.app = home / "app"
        self.path = agy_transcript.transcript_path(self.app, SESSION)
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(PREFIX)
        self.prefix = PREFIX
        self.commands: list[tuple[str, ...]] = []
        self.sent: tuple[str, ...] | None = None
        self.now = deadline - 30.0
        self.lose_first_send = False
        self.status = "confirmed"
        self.status_id = MID
        self.receipt_warning = False
        self.expire_on_recheck = False
        self.expire_on_send = False
        self.problems: list[str] = []
        self.checked_status = False
        self.path_on_status: str | None = None
        self.join_row = {"kind": "agent", "handle": self.handle, "route": SESSION}
        self.session = {"id": SESSION, "transcriptPath": str(self.path)}
        self.process: JSON = {"pid": PROCESS.pid, "startedAt": PROCESS_START}
        self.report_row = {
            "remoteHost": None,
            "running": True,
            "agent": "antigravity",
            "session": self.session,
            "process": self.process,
        }
        self.others: list[JSON] = []

    def run(self) -> Progress:
        return Controller(clock(self.home)[1], self.app, self.call, lambda: self.now).step(
            self.attempt
        )

    def call(self, cmd: tuple[str, ...], budget: float) -> JSON | None:
        assert 0 < budget <= 4
        self.commands.append(cmd)
        envelope: JSON = {"schema_version": 1, "status": "ok", "warnings": []}
        match cmd[:2]:
            case ("callboard", "who"):
                return envelope | {"participants": [self.join_row]}
            case ("hooklinesinker", "sessions"):
                if self.expire_on_recheck and self.checked_status:
                    self.now = self.deadline
                return {
                    "protocol": 1,
                    "problems": self.problems,
                    "sessions": [self.report_row, *self.others],
                }
            case ("bellhop", "send"):
                with transaction(clock(self.home)[1], initialize=False, read_only=True) as db:
                    stored = db.execute(
                        "SELECT path,length FROM attempt_answer_cursors WHERE attempt_id=?",
                        (self.attempt,),
                    ).fetchone()
                assert stored == (str(self.path), len(self.prefix))
                assert cmd[4] == SESSION and cmd[6:] == (
                    "--from",
                    "slimemold",
                    "--session-only",
                    "--json",
                )
                if self.sent is not None:
                    assert self.sent == cmd
                self.sent = cmd
                if self.expire_on_send:
                    self.now = self.deadline
                if self.lose_first_send:
                    self.lose_first_send = False
                    return None
                return envelope | {"message": self.message(MID, "sent")}
            case ("bellhop", "status"):
                assert cmd == ("bellhop", "status", MID, "--json")
                self.checked_status = True
                if self.path_on_status is not None:
                    self.session["transcriptPath"] = self.path_on_status
                if self.receipt_warning:
                    envelope["warnings"] = ["not fresh"]
                return envelope | {"messages": [self.message(self.status_id, self.status)]}
            case _:
                raise AssertionError(cmd)

    def message(self, mid: str, state: str) -> JSON:
        assert self.sent is not None
        return {
            "id": mid,
            "state": state,
            "key": self.sent[3],
            "sender": "slimemold",
            "target": {
                "kind": "session",
                "agent": None,
                "session_id": SESSION,
                "harness": "antigravity",
                "process_generation": {"pid": PROCESS.pid, "started_at": PROCESS_START},
            },
        }

    def turn(self, challenge: str) -> tuple[JSON, JSON]:
        assert self.sent is not None
        return (
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n[bellhop {MID} from slimemold] {self.sent[5]}\n</USER_REQUEST>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "content": f"STARTUP_ANSWER {self.handle} {challenge}",
            },
        )

    def tail(self, *records: JSON) -> None:
        with self.path.open("ab") as stream:
            stream.write(encoded(*records))


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    return Case(tmp_path)


def test_exact_completed_model_reply_on_fresh_controller(case: Case) -> None:
    sent = case.run()
    assert sent.exchange.message_id == MID
    user, model = case.turn(sent.exchange.challenge)
    case.tail(
        user
        | {"content": user["content"] + "\n<ADDITIONAL_METADATA>\nnotes\n</ADDITIONAL_METADATA>"}
    )
    waiting = case.run()
    assert (waiting.state, waiting.exchange.delivered, waiting.exchange.answered) == (
        "waiting",
        True,
        False,
    )
    case.tail(model)
    result = case.run()
    assert (result.state, result.exchange.delivered, result.exchange.answered) == (
        "ready",
        True,
        True,
    )
    assert (result.deadline, result.session, result.process) == (DEADLINE, SESSION, PROCESS)
    assert result.exchange.message_id == MID
    assert [cmd[1] for cmd in case.commands if cmd[0] == "bellhop"] == ["send", "status", "status"]
    assert case.run() == result


def test_uncertain_send_recovers_same_id_and_original_boundary(case: Case) -> None:
    case.lose_first_send = True
    first = case.run()
    assert first.state == "waiting" and first.exchange.message_id is None
    case.tail(*case.turn(first.exchange.challenge))
    second = case.run()
    assert (
        second.exchange.message_id == MID and second.exchange.challenge == first.exchange.challenge
    )
    result = case.run()
    assert (result.state, result.deadline, result.exchange.message_id) == ("ready", DEADLINE, MID)
    assert [cmd[1] for cmd in case.commands if cmd[0] == "bellhop"] == ["send", "send", "status"]


def test_original_turn_can_finish_after_cursor(case: Case) -> None:
    user, model = case.turn(case.run().exchange.challenge)
    case.tail(model | {"content": "The first turn finished after the cursor."}, user, model)
    result = case.run()
    assert (result.state, result.exchange.answered, result.exchange.message_id) == (
        "ready",
        True,
        MID,
    )


def test_failed_initial_tool_before_exact_exchange(case: Case) -> None:
    sent = case.run()
    user, model = case.turn(sent.exchange.challenge)
    case.tail(
        model | {"content": "calling tool", "tool_calls": [{"name": "read_file"}]},
        {"type": "GENERIC", "source": "MODEL", "status": "ERROR"},
        model | {"content": "initial turn finished"},
        user,
        model,
    )
    result = case.run()
    assert (result.state, result.exchange.delivered, result.exchange.answered) == (
        "ready",
        True,
        True,
    )
    assert (result.deadline, result.session, result.process, result.exchange.message_id) == (
        DEADLINE,
        SESSION,
        PROCESS,
        MID,
    )
    assert [cmd[1] for cmd in case.commands if cmd[0] == "bellhop"] == ["send", "status"]


def test_uncertain_send_does_not_retry_from_a_rewritten_prefix(case: Case) -> None:
    case.lose_first_send = True
    first = case.run()
    case.path.write_bytes(PREFIX.replace(b"previous", b"replaced"))
    retried = case.run()
    assert retried == first
    assert [cmd[1] for cmd in case.commands if cmd[0] == "bellhop"] == ["send"]


def test_old_exchange_keeps_exact_legacy_text(case: Case) -> None:
    board = {"schema_version": 1, "status": "ok", "participants": [case.join_row]}
    evidence = Evidence(board=board)
    directory = clock(case.home)[1]
    first = replay(directory, case.attempt, evidence, clock=lambda: case.now)
    assert first.command is not None
    assert first.command[5] == (
        f"Startup check for {case.handle}. "
        f"Answer attempt {case.attempt} with challenge {first.exchange.challenge}."
    )
    with pytest.raises(ValueError, match="no observed pre-send boundary"):
        case.run()
    assert replay(directory, case.attempt, evidence, clock=lambda: case.now) == first


def test_observed_exchange_does_not_accept_replay_input(case: Case) -> None:
    case.run()
    with pytest.raises(ValueError, match="does not accept supplied evidence"):
        replay(clock(case.home)[1], case.attempt, Evidence())


@pytest.mark.parametrize(
    "variant",
    [
        "wrong-reply",
        "wrong-handle",
        "wrong-id",
        "user-echo",
        "tool-echo",
        "incomplete",
        "duplicate-input",
        "duplicate-model",
        "competing-before",
        "competing-between",
        "model-before-input",
        "altered-prompt",
        "wrong-sender",
        "wrong-user-kind",
        "incomplete-user",
        "mixed-tool-call",
        "unfinished-prelude",
        "canceled-prelude",
        "other-error-prelude",
        "error-between",
        "error-answer",
        "malformed",
        "duplicate-field",
    ],
)
def test_rejects_nonmatching_native_rows(case: Case, variant: str) -> None:
    user, model = case.turn(case.run().exchange.challenge)
    request = str(user["content"])
    changed = {
        "wrong-reply": (user, model | {"content": str(model["content"]) + "x"}),
        "wrong-handle": (
            user,
            model | {"content": str(model["content"]).replace(case.handle, "another")},
        ),
        "wrong-id": (user | {"content": request.replace(MID, "bh_aaaaaaaaaaaa")}, model),
        "user-echo": (user, model | {"type": "USER_INPUT", "source": "USER_EXPLICIT"}),
        "tool-echo": (user, model | {"type": "VIEW_FILE", "source": "TOOL"}),
        "incomplete": (user, model | {"status": "RUNNING"}),
        "duplicate-input": (user, user, model),
        "duplicate-model": (user, model, model),
        "competing-before": (user | {"content": "different input"}, user, model),
        "competing-between": (user, user | {"content": "different input"}, model),
        "model-before-input": (model, user),
        "wrong-user-kind": (user | {"type": "SYSTEM_MESSAGE"}, model),
        "incomplete-user": (user | {"status": "RUNNING"}, model),
        "mixed-tool-call": (user, model | {"tool_calls": [{"name": "read_file"}]}),
        "unfinished-prelude": (model | {"status": "RUNNING"}, user, model),
        "canceled-prelude": (
            {"type": "GENERIC", "source": "MODEL", "status": "CANCELED"},
            user,
            model,
        ),
        "other-error-prelude": (
            {"type": "OTHER", "source": "MODEL", "status": "ERROR"},
            user,
            model,
        ),
        "error-between": (user, {"type": "GENERIC", "source": "MODEL", "status": "ERROR"}, model),
        "error-answer": (user, model | {"status": "ERROR"}),
        "altered-prompt": (user | {"content": request.replace("without", "while")}, model),
        "wrong-sender": (
            user | {"content": request.replace("from slimemold", "from another")},
            model,
        ),
    }
    if variant in changed:
        case.tail(*changed[variant])
    elif variant == "malformed":
        case.path.write_bytes(PREFIX + encoded(user) + b"{\xff}\n")
    else:
        case.path.write_bytes(PREFIX + encoded(user) + b'{"type":"ignored",' + encoded(model)[1:])
    result = case.run()
    assert (result.state, result.exchange.delivered, result.exchange.answered) == (
        "waiting",
        True,
        False,
    )


def test_old_reply_is_not_read_as_suffix(case: Case) -> None:
    case.report_row["running"] = False
    reserved = case.run()
    challenge = reserved.exchange.challenge
    case.prefix = PREFIX + encoded(
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": f"STARTUP_ANSWER {case.handle} {challenge}",
        }
    )
    case.path.write_bytes(case.prefix)
    case.report_row["running"] = True
    case.run()
    user, model = case.turn(challenge)
    case.tail(user)
    result = case.run()
    assert (result.state, result.exchange.delivered, result.exchange.answered) == (
        "waiting",
        True,
        False,
    )
    case.tail(model)
    assert case.run().state == "ready"


@pytest.mark.parametrize(
    "variant", ["rewrite", "replace", "missing", "symlink", "oversize", "partial"]
)
def test_source_and_prefix_are_pinned(case: Case, variant: str) -> None:
    tail = encoded(*case.turn(case.run().exchange.challenge))
    if variant == "rewrite":
        case.path.write_bytes(PREFIX.replace(b"previous", b"replaced") + tail)
    elif variant == "missing":
        case.path.unlink()
    elif variant == "replace":
        old = case.path.rename(case.path.with_suffix(".old"))
        case.path.write_bytes(old.read_bytes() + tail)
    elif variant == "symlink":
        old = case.path.rename(case.path.with_suffix(".old"))
        old.write_bytes(PREFIX + tail)
        case.path.symlink_to(old)
    elif variant == "oversize":
        with case.path.open("ab") as stream:
            stream.truncate(agy_transcript.MAX_BYTES + 1)
    else:
        case.path.write_bytes(PREFIX + tail[:-1])
    result = case.run()
    assert (result.state, result.exchange.delivered, result.exchange.answered) == (
        "waiting",
        True,
        False,
    )


@pytest.mark.parametrize(
    "variant",
    [
        "root",
        "process",
        "generation",
        "path",
        "duplicate",
        "second-root",
        "problems",
        "remote",
        "late-path",
    ],
)
def test_original_report_is_required_at_credit(case: Case, variant: str) -> None:
    case.tail(*case.turn(case.run().exchange.challenge))
    match variant:
        case "root":
            case.session["id"] = "foreign-root"
        case "process":
            case.process["pid"] = PROCESS.pid + 1
        case "generation":
            case.process["startedAt"] = "2027-01-15T08:00:00.00000000001Z"
        case "path":
            case.session["transcriptPath"] = str(case.path.with_suffix(".old"))
        case "duplicate":
            case.others.append(case.report_row.copy())
        case "second-root":
            case.others.append(case.report_row | {"session": case.session | {"id": "another-root"}})
        case "problems":
            case.problems.append("incomplete inventory")
        case "remote":
            case.report_row["remoteHost"] = "remote"
        case "late-path":
            case.path_on_status = str(case.path.with_suffix(".old"))
    result = case.run()
    assert (result.state, result.exchange.answered) == ("waiting", False)


def test_handle_binding_is_required_at_credit(case: Case) -> None:
    case.tail(*case.turn(case.run().exchange.challenge))
    case.join_row["route"] = "other"
    result = case.run()
    assert (result.state, result.exchange.failure) == ("failed", Failure.JOIN)


def test_fresh_confirmed_receipt_for_exact_id(case: Case) -> None:
    sent = case.run()
    assert case.run().exchange.delivered
    case.tail(*case.turn(sent.exchange.challenge))
    case.receipt_warning = True
    assert case.run().state == "waiting"
    case.receipt_warning = False
    case.status = "sent"
    assert case.run().state == "waiting"
    case.status = "confirmed"
    case.status_id = "bh_aaaaaaaaaaaa"
    result = case.run()
    assert (result.state, result.exchange.failure) == ("failed", Failure.ID)


def test_controller_entry_in_separate_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    case = Case(tmp_path, int(time.time()) + 60)
    home = case.home
    (home / "pair-state").mkdir()
    bins = home / "bin"
    bins.mkdir()
    driver = f"""#!{sys.executable}
import json, sys
from pathlib import Path
cmd = Path(sys.argv[0]).name
args = sys.argv[1:]
root = Path.cwd()
with (root/'calls').open('a') as log:
    print(json.dumps([cmd,*args]), file=log)
envelope = {{'schema_version':1,'status':'ok','warnings':[]}}
if cmd == 'callboard':
    report = envelope | {{'participants': [{case.join_row!r}]}}
elif cmd == 'hooklinesinker':
    report = {{'protocol':1,'problems':[],'sessions':[{case.report_row!r}]}}
else:
    key_record = root/'key'
    target = {{'kind':'session','agent':None,'session_id':{SESSION!r},'harness':'antigravity',
               'process_generation':{{'pid':{PROCESS.pid},'started_at':{PROCESS_START!r}}}}}
    msg = {{'id':{MID!r},'target':target,'sender':'slimemold'}}
    if args[0] == 'send':
        key_record.write_text(args[2])
        report = envelope | {{'message': msg | {{'key':args[2],'state':'sent'}}}}
    else:
        report = envelope | {{'messages': [msg | {{'key':key_record.read_text(),'state':'confirmed'}}]}}
print(json.dumps(report))
"""
    for name in ("callboard", "hooklinesinker", "bellhop"):
        path = bins / name
        path.write_text(driver)
        path.chmod(0o700)
    script = Path(__file__).with_name("receipt_replay_fixture.py")
    launch = (
        "import runpy,sys; p,*a=sys.argv[1:];sys.path.insert(0,p.rsplit('/',1)[0]);"
        "sys.argv=[p,*a];runpy.run_path(p,run_name='__main__')"
    )
    cmd = (
        sys.executable,
        "-I",
        "-c",
        launch,
        str(script),
        "--home",
        str(home),
        "observe",
        "--attempt",
        case.attempt,
        "--app-home",
        str(case.app),
        "--bellhop-state",
        str(home / "pair-state"),
    )

    def step() -> JSON:
        output = subprocess.check_output(
            cmd, env={"HOME": str(home), "PATH": str(bins)}, timeout=10
        )
        result: JSON = json.loads(output)
        assert (result["mode"], result["deadline"], result["session"]) == (
            "observed-answer",
            case.deadline,
            SESSION,
        )
        return result

    sent = step()
    waiting = step()
    assert (waiting["state"], waiting["exchange"]["delivered"]) == ("waiting", True)
    transport = [
        row
        for line in (home / "calls").read_text().splitlines()
        if (row := json.loads(line))[0] == "bellhop"
    ]
    case.sent = tuple(transport[0])
    case.tail(*case.turn(sent["exchange"]["challenge"]))
    ready = step()
    assert (ready["state"], ready["exchange"]["message_id"], ready["exchange"]["answered"]) == (
        "ready",
        MID,
        True,
    )
    calls = [json.loads(line) for line in (home / "calls").read_text().splitlines()]
    assert [row[1] for row in calls if row[0] == "bellhop"] == ["send", "status", "status"]


def test_observation_leaves_dispatch_writable_and_discards_stale_results(case: Case) -> None:
    first = case.run()
    directory = clock(case.home)[1]
    paused, release = Event(), Event()

    def slow_status(cmd: tuple[str, ...], budget: float) -> JSON | None:
        if cmd[:2] == ("bellhop", "status"):
            paused.set()
            assert release.wait(5)
            return None
        return case.call(cmd, budget)

    def other_attempt() -> bool:
        receipt = record_request(
            directory, Request("fixture", "other", "lead", "native", "Other task")
        )
        return begin_attempt(directory, receipt).created

    controller = Controller(directory, case.app, slow_status, lambda: case.now)
    with ThreadPoolExecutor(max_workers=2) as pool:
        observing = pool.submit(controller.step, case.attempt)
        try:
            assert paused.wait(2)
            assert pool.submit(other_attempt).result(timeout=2)
            confirmed = case.run()
            assert (confirmed.state, confirmed.exchange.delivered) == ("waiting", True)
        finally:
            release.set()
        assert observing.result(timeout=2) == confirmed
    case.tail(*case.turn(first.exchange.challenge))
    assert case.run().state == "ready"


def test_send_returning_after_deadline_retains_id_without_answering(case: Case) -> None:
    case.expire_on_send = True
    result = case.run()
    assert (result.state, result.exchange.failure, result.exchange.message_id) == (
        "failed",
        Failure.DEADLINE,
        MID,
    )
    assert (result.exchange.delivered, result.exchange.answered) == (False, False)
    assert case.run() == result


def test_failed_origin_cannot_start_an_exchange(case: Case) -> None:
    with transaction(clock(case.home)[1], initialize=False) as db:
        db.execute(
            "UPDATE attempt_origin_starts SET failure=?, native_session_id=NULL WHERE attempt_id=?",
            ("fixture failure", case.attempt),
        )
    result = case.run()
    assert (result.state, result.exchange.failure) == ("failed", Failure.ORIGIN)
    assert case.commands == []


def test_deadline_is_checked_again_after_evidence(case: Case) -> None:
    case.tail(*case.turn(case.run().exchange.challenge))
    case.expire_on_recheck = True
    result = case.run()
    assert (result.state, result.exchange.failure, result.deadline) == (
        "failed",
        Failure.DEADLINE,
        DEADLINE,
    )
    assert case.run() == result
