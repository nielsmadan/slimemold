import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from fixtures.origin_seed import PROCESS, SESSION, seed
from slimemold.adapters.antigravity import agy_transcript
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import attempt_origin, attempt_start
from slimemold.spores.attempt_observed import Controller, load_state
from slimemold.spores.attempt_readiness import LATE_RECOVERY_GRACE, UnreadableReport
from slimemold.spores.attempt_receipt import Failure, Progress
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction

DEADLINE = 1_900_000_000
MID = "bh_0123456789ab"
PROCESS_START = "2027-01-15T08:00:00Z"
PREFIX = b'{"content":"previous turn"}\n'


def encoded(*records: JSON) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in records)


class Case:
    def __init__(self, home: Path, deadline: int = DEADLINE):
        self.directory = home / "state/slimemold/clock"
        self.deadline = deadline
        self.app = home / "app"
        self.attempt = seed(self.directory, self.app, deadline)
        self.handle = f"spore-{self.attempt}"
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
        self.join_row: JSON = {"kind": "agent", "handle": self.handle, "route": SESSION}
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
        return Controller(self.directory, self.app, self.call, lambda: self.now).step(self.attempt)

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
                with transaction(self.directory, initialize=False, read_only=True) as db:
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
                "content": f"STARTUP_ANSWER {challenge}",
            },
        )

    def tail(self, *records: JSON) -> None:
        with self.path.open("ab") as stream:
            stream.write(encoded(*records))


@pytest.fixture
def case(tmp_path: Path) -> Case:
    return Case(tmp_path)


def test_an_answer_that_ends_in_a_line_break_counts(case: Case) -> None:
    sent = case.run()
    user, model = case.turn(sent.exchange.challenge)
    case.tail(user, model | {"content": model["content"] + "\n"})
    assert case.run().state == "ready"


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


def test_legacy_startup_reply_is_still_accepted(case: Case) -> None:
    case.report_row["running"] = False
    reserved = case.run()
    challenge = reserved.exchange.challenge
    reply = f"STARTUP_ANSWER {case.handle} {challenge}"
    body = (
        f"Startup check for {case.handle}. "
        f"Reply in plain text with exactly this line, without using any tools: {reply}"
    )
    with transaction(case.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_answer_cursors SET body=?, reply=? WHERE attempt_id=?",
            (body, reply, case.attempt),
        )
    case.report_row["running"] = True
    sent = case.run()
    assert case.sent is not None and case.sent[5] == body
    user, model = case.turn(challenge)
    case.tail(user, model | {"content": reply})
    ready = case.run()
    assert (ready.state, ready.deadline, ready.exchange.challenge, ready.exchange.message_id) == (
        "ready",
        DEADLINE,
        challenge,
        sent.exchange.message_id,
    )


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


@pytest.mark.parametrize(
    "variant",
    [
        "wrong-reply",
        "extra-handle",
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
        "extra-handle": (
            user,
            model | {"content": str(model["content"]).replace(" ", f" {case.handle} ", 1)},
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
    assert result.wrong_reply == (variant in ("wrong-reply", "extra-handle"))


@pytest.mark.parametrize("change", ["binding", "snapshot"])
def test_wrong_reply_requires_stable_evidence(case: Case, change: str) -> None:
    user, model = case.turn(case.run().exchange.challenge)
    case.tail(user, model | {"content": str(model["content"]) + "x"})
    original_call = case.call

    def changing_call(cmd: tuple[str, ...], budget: float) -> JSON | None:
        if cmd[:2] == ("callboard", "who") and case.checked_status:
            if change == "binding":
                return {"schema_version": 1, "status": "ok", "warnings": [], "participants": []}
            case.tail({"type": "GENERIC", "content": "later"})
        return original_call(cmd, budget)

    result = Controller(case.directory, case.app, changing_call, lambda: case.now).step(
        case.attempt
    )
    assert (result.state, result.exchange.answered, result.wrong_reply) == ("waiting", False, False)
    case.report_row["running"] = False
    case.now = case.deadline
    expired = case.run()
    assert (expired.exchange.failure, expired.wrong_reply) == (Failure.DEADLINE, False)


def test_wrong_reply_does_not_replace_non_deadline_failure(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, model = case.turn(case.run().exchange.challenge)
    case.tail(user, model | {"content": str(model["content"]) + "x"})
    observed = case.run()
    assert observed.wrong_reply
    failed = replace(
        observed, state="failed", exchange=replace(observed.exchange, failure=Failure.JOIN)
    )
    monkeypatch.setattr(Controller, "step", lambda self, attempt: failed)
    origin = attempt_origin.OriginProgress("bound", "bound", PROCESS, SESSION)
    result = attempt_start.observed_readiness(case.directory, case.attempt, origin, case.call)
    assert (result.state, result.detail) == ("failed", Failure.JOIN)


def test_old_reply_is_not_read_as_suffix(case: Case) -> None:
    case.report_row["running"] = False
    reserved = case.run()
    challenge = reserved.exchange.challenge
    case.prefix = PREFIX + encoded(
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": f"STARTUP_ANSWER {challenge}",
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
    if variant == "problems":
        with pytest.raises(UnreadableReport):
            case.run()
        return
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
    with pytest.raises(UnreadableReport):
        case.run()
    case.receipt_warning = False
    case.status = "sent"
    assert case.run().state == "waiting"
    case.status = "confirmed"
    case.status_id = "bh_aaaaaaaaaaaa"
    result = case.run()
    assert (result.state, result.exchange.failure) == ("failed", Failure.ID)


def test_observation_leaves_dispatch_writable_and_discards_stale_results(case: Case) -> None:
    first = case.run()
    directory = case.directory
    paused, release = Event(), Event()

    def slow_status(cmd: tuple[str, ...], budget: float) -> JSON | None:
        if cmd[:2] == ("bellhop", "status"):
            paused.set()
            assert release.wait(5)
            return {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "messages": [case.message(MID, "sent")],
            }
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
    case.status = "sent"
    case.expire_on_send = True
    waiting = case.run()
    grace_end = case.deadline + LATE_RECOVERY_GRACE
    assert (
        waiting.state,
        waiting.exchange.failure,
        waiting.exchange.message_id,
        waiting.deadline,
    ) == (
        "waiting",
        None,
        MID,
        grace_end,
    )
    assert (waiting.exchange.delivered, waiting.exchange.answered) == (False, False)
    case.now = grace_end
    result = case.run()
    assert (result.state, result.exchange.failure, result.exchange.message_id) == (
        "failed",
        Failure.DEADLINE,
        MID,
    )
    assert case.run() == result


@pytest.mark.parametrize("kind", ["error", "none", "warnings"])
def test_unreadable_send_across_deadline_retries_and_recovers_as_ready(
    case: Case, kind: str
) -> None:
    unreadable = True

    def call(cmd: tuple[str, ...], budget: float) -> JSON | None:
        if unreadable and cmd[:2] == ("bellhop", "send"):
            if kind == "error":
                raise TimeoutError("bellhop send timed out")
            if kind == "none":
                return None
            data = case.call(cmd, budget)
            assert data is not None
            return data | {"warnings": ["transient warning"]}
        return case.call(cmd, budget)

    controller = Controller(case.directory, case.app, call, lambda: case.now)
    case.now = case.deadline - 2
    if kind == "none":
        first = controller.step(case.attempt)
        assert first.state == "waiting" and first.exchange.message_id is None
    else:
        with pytest.raises(UnreadableReport):
            controller.step(case.attempt)
    case.now = case.deadline + 3
    with pytest.raises(UnreadableReport):
        controller.step(case.attempt)

    unreadable = False
    sent = controller.step(case.attempt)
    assert (sent.state, sent.exchange.message_id) == ("waiting", MID)
    case.tail(*case.turn(sent.exchange.challenge))
    assert controller.step(case.attempt).state == "ready"


def test_controller_cut_off_after_pinning_cursor_recovers_past_deadline(case: Case) -> None:
    controller = Controller(case.directory, case.app, case.call, lambda: case.now)
    with transaction(case.directory, initialize=False) as db:
        before = load_state(db, case.attempt)
    current, send = controller.reconcile(before, controller.observe(before))
    assert send is not None and current.prompt.cursor is not None

    case.now = case.deadline + 5
    sent = case.run()
    assert (sent.state, sent.exchange.message_id) == ("waiting", MID)
    case.tail(*case.turn(sent.exchange.challenge))
    assert case.run().state == "ready"


def test_failed_origin_cannot_start_an_exchange(case: Case) -> None:
    with transaction(case.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_origin_starts SET failure=?, native_session_id=NULL WHERE attempt_id=?",
            ("fixture failure", case.attempt),
        )
    result = case.run()
    assert (result.state, result.exchange.failure) == ("failed", Failure.ORIGIN)
    assert case.commands == []


def test_deadline_is_checked_again_after_evidence(case: Case) -> None:
    case.status = "sent"
    case.run()

    def expire_on_status(cmd: tuple[str, ...], budget: float) -> JSON | None:
        result = case.call(cmd, budget)
        if cmd[:2] == ("bellhop", "status"):
            case.now = case.deadline
        return result

    controller = Controller(case.directory, case.app, expire_on_status, lambda: case.now)
    result = controller.step(case.attempt)
    assert (result.state, result.exchange.failure, result.deadline) == (
        "failed",
        Failure.DEADLINE,
        DEADLINE,
    )
    assert controller.step(case.attempt) == result


def test_already_failed_attempt_stays_failed_with_unreadable_report(case: Case) -> None:
    case.join_row["route"] = None
    case.now = case.deadline + 5
    failed = case.run()
    assert (failed.state, failed.exchange.failure) == ("failed", Failure.DEADLINE)

    def unreadable(_cmd: tuple[str, ...], _budget: float) -> JSON | None:
        raise TimeoutError("timed out")

    controller = Controller(case.directory, case.app, unreadable, lambda: case.now)
    assert controller.step(case.attempt) == failed


def test_running_late_grace_window_is_not_extended(case: Case) -> None:
    case.report_row["running"] = False
    assert case.run().state == "waiting"

    case.now = case.deadline + 5
    case.report_row["running"] = True
    case.status = "sent"
    joined_late = case.run()
    grace_end = int(case.now) + LATE_RECOVERY_GRACE
    assert (joined_late.state, joined_late.deadline) == ("waiting", grace_end)

    case.now = grace_end - 10
    case.status = "confirmed"
    confirmed = case.run()
    assert (confirmed.state, confirmed.exchange.delivered, confirmed.deadline) == (
        "waiting",
        True,
        grace_end,
    )

    case.now = grace_end
    failed = case.run()
    assert (failed.state, failed.exchange.failure, failed.deadline) == (
        "failed",
        Failure.DEADLINE,
        grace_end,
    )


def _unreadable_call(
    case: Case, service: str, failure_kind: str, active: list[bool]
) -> Callable[[tuple[str, ...], float], JSON | None]:
    def call(cmd: tuple[str, ...], budget: float) -> JSON | None:
        if active[0] and cmd[0] == service:
            if failure_kind == "none":
                return None
            data = case.call(cmd, budget)
            assert data is not None
            if failure_kind == "warnings":
                return data | {"warnings": ["transient warning"]}
            return data | {"problems": ["unrelated session problem"]}
        return case.call(cmd, budget)

    return call


def _step_unreadable_past_deadline(controller: Controller, case: Case, active: list[bool]) -> None:
    case.now = case.deadline + 5
    active[0] = True
    with pytest.raises(UnreadableReport):
        controller.step(case.attempt)
    active[0] = False


def _run_unreadable_joined_after(
    controller: Controller, case: Case, service: str, active: list[bool]
) -> None:
    saved_join = case.join_row.copy()
    if service == "hooklinesinker":
        case.report_row["running"] = False
    else:
        case.join_row["route"] = None
    assert controller.step(case.attempt).state == "waiting"
    if service != "bellhop":
        _step_unreadable_past_deadline(controller, case, active)
    else:
        case.now = case.deadline + 5
    case.join_row.update(saved_join)
    case.report_row["running"] = True
    if service == "bellhop":
        _step_unreadable_past_deadline(controller, case, active)
    sent = controller.step(case.attempt)
    assert sent.state == "waiting" and sent.exchange.message_id == MID
    case.tail(*case.turn(sent.exchange.challenge))
    assert controller.step(case.attempt).state == "ready"


@pytest.mark.parametrize(
    ("service", "failure_kind"),
    [
        ("callboard", "warnings"),
        ("callboard", "none"),
        ("hooklinesinker", "problems"),
        ("hooklinesinker", "none"),
        ("bellhop", "warnings"),
        ("bellhop", "none"),
    ],
)
@pytest.mark.parametrize(
    "phase",
    ["joined-before", "joined-after", "confirmed-after", "answered-after"],
)
def test_unreadable_report_across_deadline_recovers_as_ready(
    case: Case, service: str, failure_kind: str, phase: str
) -> None:
    active = [False]
    controller = Controller(
        case.directory,
        case.app,
        _unreadable_call(case, service, failure_kind, active),
        lambda: case.now,
    )

    if phase == "joined-after":
        _run_unreadable_joined_after(controller, case, service, active)
        return

    if phase == "joined-before":
        case.status = "sent"
        sent = controller.step(case.attempt)
        assert sent.state == "waiting" and sent.exchange.message_id == MID
        _step_unreadable_past_deadline(controller, case, active)
        case.status = "confirmed"
    elif phase == "confirmed-after":
        case.status = "sent"
        sent = controller.step(case.attempt)
        assert sent.state == "waiting" and not sent.exchange.delivered
        _step_unreadable_past_deadline(controller, case, active)
        case.status = "confirmed"
        confirmed = controller.step(case.attempt)
        assert (confirmed.state, confirmed.exchange.delivered) == ("waiting", True)
    else:
        sent = controller.step(case.attempt)
        assert controller.step(case.attempt).exchange.delivered
        _step_unreadable_past_deadline(controller, case, active)

    case.tail(*case.turn(sent.exchange.challenge))
    assert controller.step(case.attempt).state == "ready"


@pytest.mark.parametrize(
    "variant",
    ["not-joined", "route-mismatch", "receipt-mismatch", "dead-process"],
)
def test_reliable_failure_after_deadline_fails_at_once(case: Case, variant: str) -> None:
    if variant in ("not-joined", "route-mismatch"):
        if variant == "not-joined":
            case.join_row["route"] = None
        else:
            case.join_row["route"] = "other"
        case.now = case.deadline + 5
        result = case.run()
        expected = Failure.DEADLINE if variant == "not-joined" else Failure.JOIN
        assert (result.state, result.exchange.failure) == ("failed", expected)
    elif variant == "receipt-mismatch":
        case.status = "sent"
        case.run()
        case.now = case.deadline + 5
        case.status = "confirmed"
        case.status_id = "bh_aaaaaaaaaaaa"
        result = case.run()
        assert (result.state, result.exchange.failure) == ("failed", Failure.ID)
    else:
        case.report_row["running"] = False
        case.now = case.deadline + 5
        result = case.run()
        assert (result.state, result.exchange.failure) == ("failed", Failure.DEADLINE)


def test_longest_chain_ends_in_failure(case: Case) -> None:
    unreadable = False

    def call(cmd: tuple[str, ...], budget: float) -> JSON | None:
        if unreadable and cmd == ("hooklinesinker", "sessions", "--json"):
            return None
        return case.call(cmd, budget)

    controller = Controller(case.directory, case.app, call, lambda: case.now)
    case.report_row["running"] = False
    assert controller.step(case.attempt).state == "waiting"

    case.now = case.deadline + 5
    unreadable = True
    with pytest.raises(UnreadableReport):
        controller.step(case.attempt)

    unreadable = False
    case.report_row["running"] = True
    case.status = "sent"
    joined_late = controller.step(case.attempt)
    assert joined_late.state == "waiting"
    first_grace_end = int(case.now) + LATE_RECOVERY_GRACE

    case.now = first_grace_end - 1
    assert controller.step(case.attempt).state == "waiting"

    case.now = first_grace_end + 5
    unreadable = True
    with pytest.raises(UnreadableReport):
        controller.step(case.attempt)

    unreadable = False
    case.status = "confirmed"
    confirmed_late = controller.step(case.attempt)
    assert (confirmed_late.state, confirmed_late.exchange.delivered) == ("waiting", True)
    second_grace_end = int(case.now) + LATE_RECOVERY_GRACE

    case.now = second_grace_end - 1
    assert controller.step(case.attempt).state == "waiting"

    case.now = second_grace_end
    failed = controller.step(case.attempt)
    assert (failed.state, failed.exchange.failure) == ("failed", Failure.DEADLINE)


def test_old_insert_without_column_names_still_succeeds_after_grace(case: Case) -> None:
    case.report_row["running"] = False
    assert case.run().state == "waiting"
    case.now = case.deadline + 5
    case.report_row["running"] = True
    case.status = "sent"
    assert case.run().deadline == int(case.now) + LATE_RECOVERY_GRACE

    receipt = record_request(case.directory, Request("fixture", "other", "lead", "native", "Other"))
    other = begin_attempt(case.directory, receipt).id
    with transaction(case.directory, initialize=False) as db:
        db.execute(
            "INSERT INTO attempt_origin_starts(attempt_id,agent,harness,launch_id,deadline) "
            "VALUES (?,?,?,?,?)",
            (other, f"spore-{other}", "antigravity", other, case.deadline + 100),
        )
        db.execute(
            "INSERT INTO attempt_receipt_exchanges VALUES (?,?,NULL,'unknown',0,0,NULL)",
            (other, "a" * 32),
        )
