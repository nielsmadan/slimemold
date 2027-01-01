import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from fixtures.dispatch_fixture import Worker
from slimemold import cli
from slimemold.commands import common
from slimemold.config import service_policy
from slimemold.runtime.layout import Engine
from slimemold.runtime.leftover_sessions import classify
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import (
    attempt_drop,
    attempt_opencode,
    attempt_readiness,
    attempt_snapshot,
    attempt_start,
    attempt_start_notice,
    spore_checkout,
    spore_list,
    spore_start,
)
from slimemold.spores.attempt_members import recover_launch
from slimemold.spores.attempt_readiness import Readiness, answer_startup, saved_exchange
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction

STAMP = datetime(2027, 1, 1, tzinfo=UTC)
OK = {"schema_version": 1, "status": "ok", "warnings": []}
BRIEF = "Private work\n" + "é" * 8000
REQUEST = Request("widgets", "open", "lead", "worker", BRIEF)
MESSAGE = "bh_123456789abc"
SIBLING = "ses_other"


class OpenCode:
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        self.directory = path.resolve()
        self.deadline = int(time.time()) + 300
        self.receipt = record_request(self.directory, REQUEST)
        self.attempt = begin_attempt(self.directory, self.receipt).id
        self.handle = f"spore-{self.attempt}"
        self.sid = f"ses_{self.attempt}"
        self.role = self.directory / f"{self.handle}.md"
        self.role.write_text("Worker role.")
        self.table = {
            1: Process(0, STAMP, "/init"),
            10: Process(1, STAMP, "tmux"),
            11: Process(10, STAMP, "opencode"),
            12: Process(11, STAMP, "/bin/opencode"),
            os.getpid(): Process(12, STAMP, "slimemold"),
        }
        patch.setattr(attempt_opencode, "processes", lambda: self.table)
        patch.setattr(attempt_readiness, "processes", lambda **_: self.table)
        patch.setenv("OPENCODE_SESSION_ID", self.sid)
        self.root: JSON = {
            "protocol": 1,
            "agent": "opencode",
            "running": True,
            "remoteHost": None,
            "session": {"id": self.sid, "cwd": str(self.directory)},
            "process": {"pid": 12, "startedAt": STAMP.isoformat()},
        }
        self.sessions = [self.root]
        self.route: JSON = {
            "harness": "opencode",
            "agent": None,
            "session_id": self.sid,
            "reachable": True,
            "route": "opencode-plugin",
            "cwd": str(self.directory),
        }
        self.people: list[JSON] = []
        self.displaced: list[str] = []
        self.who: JSON = {"session_id": self.sid, "harness": "opencode", "agent": None}
        self.target: JSON = {
            "kind": "session",
            "harness": "opencode",
            "agent": None,
            "session_id": self.sid,
            "process_generation": {"pid": 12, "started_at": STAMP.isoformat()},
        }
        self.state = "confirmed"
        self.transport = "opencode-plugin"
        self.mid = MESSAGE
        self.launches: list[tuple[str, ...]] = []
        self.calls: list[tuple[str, ...]] = []
        self.sent: dict[str, str] = {}

    def spawn(self, args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        self.launches.append(args)
        attempt_opencode.record_terminal(self.directory, self.attempt, self.directory, 10, 11)
        return Mock(pid=10)

    def launcher(self, request: Request, attempt: str) -> attempt_start.FleetLauncher:
        assert request == REQUEST
        assert attempt == self.attempt
        return attempt_start.FleetLauncher(
            {"worker": Engine("opencode", "provider/model", "none")},
            self.role,
            self.directory,
            self.spawn,
            opencode_cwd=self.directory,
        )

    def call(self, args: tuple[str, ...]) -> JSON:
        self.calls.append(args)
        reply: JSON
        match args:
            case ("hooklinesinker", "sessions", "--json"):
                return {"protocol": 1, "sessions": self.sessions, "problems": []}
            case ("bellhop", "agents", "--json"):
                reply = {"agents": []}
            case ("bellhop", "sessions", "--session", sid, "--json") if sid == self.sid:
                reply = {"sessions": [self.route]}
            case ("callboard", "join", handle, "--native-session", sid, "--json"):
                assert (handle, sid) == (self.handle, self.sid)
                person = {"handle": handle, "kind": "agent", "route": sid}
                self.people = [person]
                reply = {"participant": person, "displaced": self.displaced}
            case ("callboard", "who", "--json"):
                reply = {
                    "participants": self.people,
                    "you": self.handle,
                    "you_from": "session",
                }
            case ("bellhop", "whoami", "--json"):
                reply = {"session": self.who}
            case ("bellhop", "send", "--key", key, sid, body, "--session-only", "--json"):
                assert sid == self.sid
                self.sent[key] = body
                reply = {"message": self.message(key)}
            case ("bellhop", "status", mid, "--json") if mid == MESSAGE:
                reply = {"messages": [self.message(self.key)]}
            case _:
                pytest.fail(f"unexpected call {args}")
        return {**OK, **reply}

    def message(self, key: str) -> JSON:
        return {
            "id": self.mid,
            "key": key,
            "state": self.state,
            "target": self.target,
            "route": self.transport,
        }

    def exchange(self) -> attempt_readiness.Exchange:
        with transaction(self.directory, initialize=False, read_only=True) as db:
            exchange = saved_exchange(db, self.attempt)
        assert exchange is not None
        return exchange

    @property
    def key(self) -> str:
        return f"startup-{self.attempt}-{self.exchange().challenge}"

    def start(self) -> Readiness:
        progress = attempt_start.advance_startup(
            self.directory,
            self.receipt,
            self.launcher,
            self.call,
            deadline=self.deadline,
            lead="lead",
            origin_call=lambda *_: pytest.fail("unexpected origin"),
        )
        assert isinstance(progress.status, Readiness)
        return progress.status

    def answer(self) -> Readiness:
        return answer_startup(self.directory, self.attempt, self.exchange().challenge, self.call)


@pytest.fixture
def oc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OpenCode:
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    return OpenCode(tmp_path, monkeypatch)


def test_native_prompt_precedes_root_verification_and_join(oc: OpenCode) -> None:
    oc.sessions = []
    assert oc.start().state == "waiting"
    assert oc.calls == [("hooklinesinker", "sessions", "--json")]
    (argv,) = oc.launches
    assert argv[:-1] == (
        "fleet-opencode",
        "provider/model",
        "none",
        str(oc.role),
        "--session",
        oc.sid,
        "--cwd",
        str(oc.directory),
        "--",
    )
    assert oc.handle in argv[-1]
    assert BRIEF not in argv[-1]
    assert oc.exchange().challenge not in argv[-1]

    oc.sessions = [oc.root]
    assert oc.start().session == oc.sid
    assert oc.calls[1:6] == [
        ("hooklinesinker", "sessions", "--json"),
        ("bellhop", "agents", "--json"),
        ("bellhop", "sessions", "--session", oc.sid, "--json"),
        ("callboard", "join", oc.handle, "--native-session", oc.sid, "--json"),
        ("callboard", "who", "--json"),
    ]
    assert oc.sent[oc.key].endswith(
        f"slimemold spore answer {oc.attempt} {oc.exchange().challenge}"
    )
    assert len(oc.launches) == 1


def test_sibling_and_child_on_the_same_server_do_not_own_the_attempt(oc: OpenCode) -> None:
    sibling = {**oc.root, "session": {**oc.root["session"], "id": SIBLING}}
    child = {**oc.root, "session": {**oc.root["session"], "id": "ses_child", "parentID": oc.sid}}
    oc.sessions = [sibling, child]
    assert oc.start().state == "waiting"
    assert not oc.people
    assert not oc.sent
    oc.sessions.append(oc.root)
    assert oc.start().session == oc.sid
    assert oc.answer().brief == f"Task widgets/open from lead:\n{BRIEF}"
    assert oc.start().state == "ready"
    assert [p["route"] for p in oc.people] == [oc.sid]
    assert set(oc.sent) == {oc.key, f"start-{oc.attempt}"}
    assert all(BRIEF not in body for body in oc.sent.values())


def test_challenge_uses_stdin_and_native_join_scopes_the_identity(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "{}", ""))
    monkeypatch.setattr(subprocess, "run", run)
    call = attempt_readiness.session_command
    sender = {"PATH": "/bin", "CALLBOARD_AS": "lead", "OPENCODE_SESSION_ID": SIBLING}
    join = ("callboard", "join", oc.handle, "--native-session", oc.sid, "--json")
    call(join, env=sender)
    assert run.call_args.args == (join,)
    assert run.call_args.kwargs["env"] == {"PATH": "/bin", "OPENCODE_SESSION_ID": oc.sid}
    body = "Startup check for the worker."
    call(("bellhop", "send", "--key", "startup", oc.sid, body, "--session-only", "--json"))
    assert run.call_args.args == (
        ("bellhop", "send", "--key", "startup", "--session-only", oc.sid, "--json"),
    )
    assert run.call_args.kwargs["input"] == body
    assert run.call_args.kwargs["stdin"] is None


def test_a_misbound_handle_cannot_receive_a_challenge(oc: OpenCode) -> None:
    def call(args: tuple[str, ...]) -> JSON:
        reply = oc.call(args)
        if args[:2] == ("callboard", "join"):
            reply["participant"]["route"] = SIBLING
        return reply

    status = attempt_readiness.check_readiness
    oc.sessions.clear()
    oc.start()
    oc.sessions.append(oc.root)
    assert status(oc.directory, oc.attempt, oc.deadline, call).state == "failed"
    assert not oc.sent


def test_join_that_displaced_a_participant_cannot_authorize_a_challenge(oc: OpenCode) -> None:
    oc.displaced = ["other-worker"]
    assert oc.start().state == "failed"
    assert not oc.sent


def test_bellhop_must_report_the_pinned_working_directory_before_join(oc: OpenCode) -> None:
    oc.route["cwd"] = str(oc.directory.parent)
    assert oc.start().state == "failed"
    assert not oc.people
    assert not oc.sent


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("process", "pid", 999),
        ("process", "startedAt", "2027-01-01T00:00:01Z"),
        ("process", "startedAt", None),
        ("session", "cwd", "/wrong"),
        ("session", "parentID", SIBLING),
        ("session", "isSubagent", True),
        ("session", "cwd", None),
    ],
)
def test_a_root_with_conflicting_evidence_is_never_joined(
    oc: OpenCode, section: str, key: str, value: object
) -> None:
    oc.root[section][key] = value
    assert oc.start().state == "failed"
    assert not oc.people
    assert not oc.sent


def test_duplicate_root_id_is_ambiguous(oc: OpenCode) -> None:
    oc.sessions.append({**oc.root, "process": {"pid": 100, "startedAt": STAMP.isoformat()}})
    assert oc.start().state == "failed"
    assert not oc.people


def test_opencode_uses_the_retained_server_generation_across_retries(oc: OpenCode) -> None:
    oc.sessions.clear()
    oc.start()
    launch = recover_launch(oc.directory, oc.attempt)
    assert launch is not None
    pin = attempt_readiness.harness_process(launch)
    assert (pin.pid, pin.started_at) == (12, int(STAMP.timestamp()))
    oc.table[12] = Process(11, STAMP.replace(second=1), "opencode")
    oc.root["process"]["startedAt"] = oc.table[12].start.isoformat()
    oc.sessions.append(oc.root)
    assert oc.start().state == "failed"
    assert not oc.people


def test_opencode_server_below_a_staying_injector(oc: OpenCode) -> None:
    oc.table[11] = Process(10, STAMP, "/bin/sh")
    oc.table[13] = Process(11, STAMP, "/bin/opencode")
    oc.table[12] = Process(13, STAMP, "opencode")
    assert oc.start().session == oc.sid
    assert oc.answer().brief == f"Task widgets/open from lead:\n{BRIEF}"
    assert oc.start().state == "ready"
    snapshot = attempt_snapshot.read_snapshot(oc.directory)
    assert snapshot is not None
    report = classify([], {}, oc.table, int(time.time()), attempts=snapshot["attempts"])
    assert report == {"status": "ok", "issues": [], "findings": []}


def test_server_under_another_pane_cannot_answer_after_pinning(oc: OpenCode) -> None:
    oc.start()
    oc.table[13] = Process(1, STAMP, "opencode")
    oc.table[12] = Process(13, STAMP, "opencode")
    with pytest.raises(ValueError, match="pinned pane"):
        oc.answer()
    assert not oc.exchange().answered


def test_python_policy_helper_is_never_pinned_as_the_server(oc: OpenCode) -> None:
    oc.table[11] = Process(10, STAMP, "/bin/python")
    oc.table[12] = Process(11, STAMP, "/bin/python")
    oc.sessions.clear()
    assert oc.start().state == "waiting"
    assert recover_launch(oc.directory, oc.attempt) is None
    assert not oc.calls

    del oc.table[12]
    oc.table[11] = Process(10, STAMP, "opencode")
    oc.table[13] = Process(11, STAMP, "opencode")
    oc.table[os.getpid()] = Process(13, STAMP, "slimemold")
    oc.root["process"]["pid"] = 13
    oc.target["process_generation"]["pid"] = 13
    oc.sessions.append(oc.root)
    assert oc.start().session == oc.sid
    assert oc.answer().state == "ready"
    assert len(oc.launches) == 1


def test_pane_must_belong_to_the_terminal_before_ownership_is_saved(oc: OpenCode) -> None:
    oc.table[11] = Process(1, STAMP, "opencode")
    assert oc.start().state == "failed"
    with transaction(oc.directory, initialize=False, read_only=True) as db:
        start = attempt_opencode.stored(db, oc.attempt)
    assert start is not None and start.terminal is None and start.pane is None
    assert not oc.sent


def test_a_server_older_than_the_pane_is_never_pinned(oc: OpenCode) -> None:
    oc.table[11] = Process(10, STAMP.replace(second=1), "opencode")
    assert oc.start().state == "failed"
    assert recover_launch(oc.directory, oc.attempt) is None
    assert not oc.people


def test_the_server_must_belong_to_the_launched_pane(oc: OpenCode) -> None:
    oc.table[99] = Process(1, STAMP, "opencode")
    oc.table[12] = Process(99, STAMP, "opencode")
    assert oc.start().state == "waiting"
    assert not oc.people


def test_ambiguous_server_children_fail_closed(oc: OpenCode) -> None:
    oc.table[13] = Process(11, STAMP, "opencode")
    assert oc.start().state == "failed"
    assert not oc.people


def test_unreadable_terminal_processes_fail_without_a_second_launch(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        attempt_opencode, "processes", Mock(side_effect=subprocess.TimeoutExpired("ps", 3))
    )
    first = oc.start()
    assert first.state == "failed"
    assert "could not read the process list: timed out after 3 seconds" in first.detail
    assert oc.start() == first
    assert len(oc.launches) == 1
    assert not oc.sent


def test_failed_opencode_start_keeps_the_checkout(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch
) -> None:
    cleanup = Mock(return_value=None)
    monkeypatch.setattr(spore_checkout, "cleanup", cleanup)
    oc.root["session"]["cwd"] = "/wrong"
    assert oc.start().state == "failed"
    cleanup.assert_not_called()


def test_reply_before_send_returns_waits_for_the_keyed_start_notice(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = oc.call

    def answering(args: tuple[str, ...]) -> JSON:
        response = call(args)
        if args[:2] == ("bellhop", "send") and args[3] == oc.key:
            assert oc.exchange().message_id is None
            assert oc.answer() == Readiness("waiting", "waiting for delivery confirmation", oc.sid)
        return response

    monkeypatch.setattr(oc, "call", answering)
    assert oc.start().state == "ready"
    assert "repeat the same slimemold spore answer" in oc.sent[f"start-{oc.attempt}"]
    assert oc.answer().brief == f"Task widgets/open from lead:\n{BRIEF}"


def test_unreadable_delivery_never_commits_an_early_reply(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = oc.call

    def unreadable(args: tuple[str, ...]) -> JSON:
        response = call(args)
        if args[:2] == ("bellhop", "send"):
            response["warnings"] = ["conflicting message key"]
        return response

    monkeypatch.setattr(oc, "call", unreadable)
    assert oc.start().state == "waiting"
    assert oc.answer().state == "waiting"
    assert oc.exchange().message_id is None
    monkeypatch.setattr(time, "time", lambda: oc.deadline)
    assert oc.start().state == "failed"
    assert oc.answer().brief is None
    assert list(oc.sent) == [oc.key]


def test_queued_delivery_and_an_early_answer_wait_for_confirmation(oc: OpenCode) -> None:
    oc.state = "sent"
    assert oc.start().state == "waiting"
    assert oc.answer() == Readiness("waiting", "waiting for delivery confirmation", oc.sid)
    assert oc.exchange().message_id == MESSAGE
    assert oc.start().state == "waiting"
    assert list(oc.sent) == [oc.key]
    oc.state = "confirmed"
    assert oc.start().state == "ready"
    assert oc.answer().brief == f"Task widgets/open from lead:\n{BRIEF}"
    assert len([a for a in oc.calls if a[:2] == ("bellhop", "send") and a[3] == oc.key]) == 1


def test_a_pending_challenge_with_no_generation_must_still_be_confirmed(oc: OpenCode) -> None:
    oc.state = "pending"
    generation = oc.target.pop("process_generation")
    assert oc.start().state == "waiting"
    assert oc.answer().brief is None
    oc.state = "confirmed"
    oc.target["process_generation"] = generation
    assert oc.answer().brief == f"Task widgets/open from lead:\n{BRIEF}"


def test_late_answer_after_confirmation_receives_the_brief(oc: OpenCode) -> None:
    assert oc.start().state == "waiting"
    assert oc.exchange().delivered
    assert oc.answer().brief == f"Task widgets/open from lead:\n{BRIEF}"


def test_drop_before_brief_retrieval_blocks_the_answer(oc: OpenCode) -> None:
    oc.start()
    attempt_drop.record_drop(oc.directory, oc.attempt, "withdrawn", lambda: REQUEST.lead)
    with pytest.raises(ValueError, match="dropped this attempt"):
        oc.answer()


def test_start_notice_with_a_stale_target_is_not_recorded(oc: OpenCode) -> None:
    oc.start()
    assert oc.answer().state == "ready"
    oc.target["process_generation"]["started_at"] = STAMP.replace(second=1).isoformat()
    assert oc.start().state == "ready"
    with transaction(oc.directory, initialize=False, read_only=True) as db:
        assert not attempt_start_notice.notice_sent(db, oc.attempt)


def test_a_different_transport_cannot_confirm_the_challenge(oc: OpenCode) -> None:
    oc.state = "sent"
    oc.start()
    assert oc.answer().state == "waiting"
    oc.state = "confirmed"
    oc.transport = "other"
    assert oc.start().state == "failed"
    assert oc.answer().brief is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("session_id", SIBLING),
        ("agent", "other"),
        ("harness", "codex"),
        ("kind", "agent"),
        ("process_generation", None),
        ("process_generation", {"pid": 13, "started_at": STAMP.isoformat()}),
        ("process_generation", {"pid": 12, "started_at": "2027-01-01T00:00:01Z"}),
        ("process_generation", {"pid": 12, "started_at": "2027-01-01T00:00:00.1Z"}),
    ],
)
def test_conflicting_confirmation_never_releases_the_brief(
    oc: OpenCode, field: str, value: object
) -> None:
    oc.state = "sent"
    oc.start()
    assert oc.answer().state == "waiting"
    oc.target[field] = value
    oc.state = "confirmed"
    assert oc.start().state == "failed"
    assert oc.answer().brief is None
    assert list(oc.sent) == [oc.key]


def test_another_message_cannot_confirm_the_original_challenge(oc: OpenCode) -> None:
    oc.state = "sent"
    oc.start()
    oc.mid = "bh_aaaaaaaaaaaa"
    oc.state = "confirmed"
    assert oc.start().state == "failed"
    assert oc.answer().brief is None


def test_wrong_answer_from_the_bound_root_is_terminal(oc: OpenCode) -> None:
    oc.start()
    assert answer_startup(oc.directory, oc.attempt, "wrong", oc.call).state == "failed"
    assert oc.answer().brief is None
    assert list(oc.sent) == [oc.key]


def test_wrong_challenge_cannot_retrieve_a_ready_brief(oc: OpenCode) -> None:
    oc.start()
    assert oc.answer().state == "ready"
    with pytest.raises(ValueError, match="matching startup challenge"):
        answer_startup(oc.directory, oc.attempt, "wrong", oc.call)


@pytest.mark.parametrize("sid", [SIBLING, "ses_child", None])
def test_same_server_cannot_answer_for_another_root(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch, sid: str | None
) -> None:
    oc.start()
    if sid is None:
        monkeypatch.delenv("OPENCODE_SESSION_ID")
    else:
        monkeypatch.setenv("OPENCODE_SESSION_ID", sid)
    with pytest.raises(ValueError, match="joined session"):
        oc.answer()
    assert not oc.exchange().answered
    assert list(oc.sent) == [oc.key]


def test_retrieval_rechecks_the_current_caller_even_after_readiness(oc: OpenCode) -> None:
    oc.start()
    assert oc.answer().state == "ready"
    oc.who["session_id"] = SIBLING
    with pytest.raises(ValueError, match="joined session"):
        oc.answer()


def test_a_caller_outside_the_server_cannot_receive_the_brief(oc: OpenCode) -> None:
    oc.start()
    oc.table[os.getpid()] = Process(0, STAMP, "slimemold")
    with pytest.raises(ValueError, match="outside"):
        oc.answer()


def test_replaced_private_terminal_blocks_a_reply_even_with_the_same_pane(oc: OpenCode) -> None:
    oc.start()
    oc.table[10] = Process(1, STAMP.replace(second=1), "tmux")
    with pytest.raises(ValueError, match="private terminal"):
        oc.answer()
    assert not oc.exchange().answered


@pytest.mark.parametrize("mode", ["no-root", "silent", "queued"])
def test_expiry_never_extends_on_retry(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode == "no-root":
        oc.sessions.clear()
    if mode == "queued":
        oc.state = "sent"
    assert oc.start().state == "waiting"
    if mode == "queued":
        assert oc.answer().state == "waiting"
    deadline = oc.deadline
    oc.deadline += 100
    monkeypatch.setattr(time, "time", lambda: deadline)
    oc.state = "confirmed"
    assert oc.start().state == "failed"
    assert oc.exchange().deadline == deadline
    assert f"start-{oc.attempt}" not in oc.sent
    assert len(oc.launches) == 1


def test_open_code_start_and_answer_use_the_same_cli_as_other_workers(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(common, "clock_state_dir", lambda _: oc.directory)
    monkeypatch.setattr(common, "calling_agent", lambda: REQUEST.lead)
    monkeypatch.setattr(spore_start, "launcher_for", lambda _, env, *args: oc.launcher(*args))
    monkeypatch.setattr(attempt_readiness, "session_command", oc.call)
    assert cli.main(["spore", "start", oc.receipt]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    assert cli.main(["spore", "answer", oc.attempt, oc.exchange().challenge]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["state"] == "ready"
    assert reply["brief"] == f"Task widgets/open from lead:\n{BRIEF}"
    assert cli.main(["spore", "start", "--wait", oc.receipt]) == 0
    ready = json.loads(capsys.readouterr().out)
    assert ready["session"] == oc.sid
    assert "brief" not in ready


def test_opencode_evidence_is_additive_and_legacy_workers_still_start(
    oc: OpenCode, monkeypatch: pytest.MonkeyPatch
) -> None:
    oc.start()
    oc.answer()
    worker = Worker(oc.directory, "pi", monkeypatch, first_process=(40, STAMP))
    worker.check()
    worker.answer()
    with transaction(oc.directory, initialize=False, read_only=True) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT harness FROM attempt_launches").fetchall() == [("pi",)]
        assert db.execute("SELECT session FROM attempt_readiness").fetchall() == [(worker.sid,)]
        assert db.execute("SELECT role FROM attempt_processes").fetchall() == [("pi",)]
        assert db.execute("SELECT harness FROM attempt_starts").fetchall() == []
        assert db.execute("SELECT role FROM attempt_roots").fetchall() == []
        rows = spore_list.read_dispatches(db)
        assert [(r["worker"]["harness"], r["outcome"]) for r in rows] == [
            ("opencode", "ready"),
            ("pi", "ready"),
        ]
        assert rows[0]["session"] == oc.sid
        assert rows[0]["started_at"] == int(STAMP.timestamp())
    snapshot = attempt_snapshot.read_snapshot(oc.directory)
    assert snapshot is not None
    assert {r["native_session_id"] for r in snapshot["attempts"]} == {worker.sid, oc.sid}


def test_health_matches_the_stored_terminal_and_server(oc: OpenCode) -> None:
    oc.start()
    oc.answer()
    snapshot = attempt_snapshot.read_snapshot(oc.directory)
    assert snapshot is not None
    report = classify([], {}, oc.table, int(time.time()), attempts=snapshot["attempts"])
    assert report == {"status": "ok", "issues": [], "findings": []}
    oc.table[12] = Process(11, STAMP.replace(second=3), "opencode")
    report = classify([], {}, oc.table, int(time.time()), attempts=snapshot["attempts"])
    assert report["issues"] == ["dispatch_identity_conflict"]
