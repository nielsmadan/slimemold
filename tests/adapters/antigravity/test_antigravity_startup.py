import json
import os
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import pytest

from slimemold.adapters.antigravity import antigravity_origin as origin
from slimemold.adapters.antigravity import antigravity_startup as startup
from slimemold.runtime import launch_records as records
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.spores.attempt_origin import read_record, session_for

ATTEMPT = "a" * 32
HANDLE = f"spore-{ATTEMPT}"
CONVERSATION = "37eb86ad-5d06-423f-9ffa-33fc26925d64"
LATER = "b91c1e39-2eb0-4b80-aeef-6bc2b209f4d0"
STARTED = datetime(2026, 12, 22, 23, tzinfo=UTC)
HLS = Path("/fixture/bin/hooklinesinker")
ROLE = "Synthetic startup role"


@dataclass(frozen=True)
class Case:
    home: Path
    fleet: Path
    role: Path
    state: Path
    target: origin.OriginTarget

    def begin(
        self, *, managed: bool = True, deadline: origin.OriginDeadline | None = None
    ) -> tuple[str, Path]:
        initial, slot = startup.prepare_startup(
            startup.StartupPaths(self.role, self.home, self.fleet, HLS),
            "Initial; $(literal)\nmessage",
            self.target if managed else None,
            deadline=deadline,
        )
        assert initial is not None
        return initial, slot

    def event(self, initial: str, *, conversation: str = CONVERSATION) -> dict[str, Any]:
        return {
            "hookEventName": "SessionStart",
            "conversationId": conversation,
            "rootConversationId": conversation,
            "transcriptPath": str(
                self.home
                / ".gemini/antigravity-cli/brain"
                / conversation
                / ".system_generated/logs/transcript.jsonl"
            ),
            "lastUserInput": initial,
        }

    def hook(self, event: dict[str, Any], slot: Path, report: startup.Report) -> str | None:
        return startup.startup_message(event, home=self.home, slot=slot, report=report)


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    root = tmp_path.resolve()
    home = root / "native"
    home.mkdir(mode=0o700)
    role = root / "spores" / "revision" / f"{HANDLE}.md"
    role.parent.mkdir(parents=True)
    role.write_text(ROLE)
    state = root / "state"
    clock = state / "slimemold/clock"
    directory = clock / "attempt-origins"
    directory.mkdir(mode=0o700, parents=True)
    destination = directory / f"{ATTEMPT}.json"
    metadata = dict(
        zip(origin.ORIGIN_KEYS, (ATTEMPT, ATTEMPT, HANDLE, str(destination)), strict=True)
    )
    target = origin.capture_origin(metadata, role, state)
    assert target is not None
    assert target.path == destination
    monkeypatch.setattr(startup, "process_start", lambda _pid: STARTED)
    return Case(home, root / "fixture-fleet", role, state, target)


def generation() -> Generation:
    return Generation(os.getpid(), int(STARTED.timestamp()))


def snapshot(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocol": 1,
        "problems": [],
        "sessions": [
            {
                "protocol": 1,
                "agent": "antigravity",
                "event": "SessionStart",
                "running": True,
                "remoteHost": None,
                "process": {"pid": os.getpid(), "startedAt": "2026-12-22T23:00:00Z"},
                "session": {
                    "id": event["conversationId"],
                    "transcriptPath": event["transcriptPath"],
                },
            }
        ],
    }


def joined() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": "ok",
        "displaced": [],
        "participant": {"handle": HANDLE, "kind": "agent", "route": CONVERSATION},
    }


@pytest.mark.parametrize("managed", [True, False])
def test_original_role_after_exact_claim(case: Case, managed: bool) -> None:
    initial, slot = case.begin(managed=managed)
    assert initial.endswith("Initial; $(literal)\nmessage")
    event = case.event(initial)
    seen: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def report(args: tuple[str, ...], overrides: Mapping[str, str]) -> dict[str, Any]:
        seen.append((args, overrides))
        if args[0] == str(HLS):
            return snapshot(event)
        if managed:
            reservation = case.target.start(1)
            observed = replace(reservation, process=generation())
            assert session_for(observed, read_record(case.target.path)) == CONVERSATION
        else:
            assert json.loads(slot.with_suffix(".root.json").read_bytes()) == {
                "schema_version": 1,
                "handle": HANDLE,
                "pid": os.getpid(),
                "native_session_id": CONVERSATION,
                "started_at": "2026-12-22T23:00:00Z",
            }
        return joined()

    assert (
        case.hook(
            {**case.event(initial, conversation=LATER), "rootConversationId": CONVERSATION},
            slot,
            report,
        )
        is None
    )
    assert case.hook(event, slot, report) == (
        f"{ROLE}\n\nIn the fleet role, resolve ~/{case.fleet.name} as {case.fleet}. "
        f"Callboard handle {HANDLE} joined. Wait for the dispatcher's startup check before planning."
    )
    assert (
        case.hook(event, slot, report)
        == f"{startup.HOLD} Reason: startup handoff could not be read."
    )
    assert case.hook(case.event(initial, conversation=LATER), slot, report) == (
        f"{startup.HOLD} Reason: startup handoff could not be read."
    )
    assert seen == [
        ((str(HLS), "sessions", "--json"), {}),
        (
            ("callboard", "join", HANDLE, "--native-session", CONVERSATION, "--json"),
            {"ANTIGRAVITY_CONVERSATION_ID": CONVERSATION},
        ),
    ]


@pytest.mark.parametrize(
    "fault", ["marker", "generation", "ambiguous", "transcript", "remote", "event", "role"]
)
def test_unverified_first_root_consumes_assignment(case: Case, fault: str) -> None:
    initial, slot = case.begin()
    event = case.event(initial)
    report_data = snapshot(event)
    row = report_data["sessions"][0]
    match fault:
        case "marker":
            event["lastUserInput"] = "an unrelated turn"
        case "generation":
            row["process"]["startedAt"] = "2026-12-22T23:00:01Z"
        case "ambiguous":
            report_data["sessions"] += snapshot(case.event(initial, conversation=LATER))["sessions"]
        case "transcript":
            row["session"]["transcriptPath"] = "/wrong/transcript.jsonl"
        case "remote":
            row["remoteHost"] = "different-host"
        case "event":
            row["event"] = "UserPromptSubmit"
        case "role":
            case.role.write_text("Different role")
    report = Mock(return_value=report_data)
    reasons = {
        "marker": "startup event did not match the handoff",
        "generation": "no matching Hooklinesinker row for this launch",
        "ambiguous": "multiple matching Hooklinesinker rows for this launch",
        "transcript": "Hooklinesinker row did not corroborate the startup event",
        "remote": "Hooklinesinker row did not corroborate the startup event",
        "event": "Hooklinesinker row has the wrong event",
        "role": "startup role could not be verified",
    }
    assert case.hook(event, slot, report) == f"{startup.HOLD} Reason: {reasons[fault]}."
    assert case.hook(case.event(initial, conversation=LATER), slot, report) == (
        f"{startup.HOLD} Reason: startup handoff could not be read."
    )
    assert [call.args[0][0] for call in report.call_args_list] == (
        [] if fault == "marker" else [str(HLS)]
    )
    assert list(case.target.path.parent.iterdir()) == []


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (
            {"protocol": 1, "problems": ["fixture secret"], "sessions": []},
            "Hooklinesinker snapshot reports a problem",
        ),
        (ValueError("fixture secret"), "Hooklinesinker report failed"),
        (TimeoutError("fixture secret"), "Hooklinesinker report failed: timeout"),
        (subprocess.TimeoutExpired("fixture secret", 1), "Hooklinesinker report failed: timeout"),
    ],
)
def test_report_refusal_has_safe_reason(case: Case, failure: object, reason: str) -> None:
    initial, slot = case.begin()
    report = (
        Mock(side_effect=failure) if isinstance(failure, Exception) else Mock(return_value=failure)
    )
    assert case.hook(case.event(initial), slot, report) == f"{startup.HOLD} Reason: {reason}."


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("fixture secret"), subprocess.TimeoutExpired("fixture secret", 1)],
    ids=["read-timeout", "wait-timeout"],
)
def test_claim_timeout_has_safe_reason(case: Case, failure: Exception) -> None:
    initial, slot = case.begin()
    event = case.event(initial)
    report = Mock(side_effect=(snapshot(event), failure))
    assert case.hook(event, slot, report) == (
        f"{startup.CLAIM_HOLD} Reason: Callboard claim timed out."
    )


def test_slot_outside_native_home_is_not_consumed(case: Case) -> None:
    initial, slot = case.begin()
    elsewhere = slot.rename(case.home.parent / slot.name)
    report = Mock()
    assert case.hook(case.event(initial), elsewhere, report) == (
        f"{startup.HOLD} Reason: startup handoff could not be read."
    )
    assert elsewhere.is_file()
    report.assert_not_called()


@pytest.mark.parametrize("fault", ["handle", "route", "displaced", "status", "schema_version"])
def test_claim_refusal_keeps_original_receipt(case: Case, fault: str) -> None:
    initial, slot = case.begin()
    event = case.event(initial)
    answer = joined()
    match fault:
        case "handle":
            answer["participant"]["handle"] = "different-handle"
        case "route":
            answer["participant"]["route"] = LATER
        case "displaced":
            answer["displaced"] = [HANDLE]
        case "status":
            answer["status"] = "unavailable"
        case "schema_version":
            answer["schema_version"] = True
    report = Mock(side_effect=(snapshot(event), answer))
    assert case.hook(event, slot, report) == (
        f"{startup.CLAIM_HOLD} Reason: Callboard claim was not confirmed."
    )
    assert read_record(case.target.path) == {
        "schema_version": 1,
        "attempt_id": ATTEMPT,
        "launch_id": ATTEMPT,
        "harness": "antigravity",
        "handle": HANDLE,
        "process": generation().wire(),
        "native_session_id": CONVERSATION,
    }


@pytest.mark.parametrize("replace", ["receipt", "directory", "clock_alias"])
def test_origin_publication_refuses_replacement(
    case: Case, monkeypatch: pytest.MonkeyPatch, replace: str
) -> None:
    path = case.target.path
    if replace == "clock_alias":
        clock = path.parent.parent
        old = clock.with_name("relocated")
        clock.rename(old)
        clock.symlink_to(old)
        alternate = clock.with_name("alternate")
        (alternate / path.parent.name).mkdir(mode=0o700, parents=True)
        original = origin.publish_record

        def swap(fd: int, name: str, record: Mapping[str, object]) -> os.stat_result:
            result = original(fd, name, record)
            clock.unlink()
            clock.symlink_to(alternate)
            return result

        monkeypatch.setattr(origin, "publish_record", swap)
    initial, slot = case.begin()
    if replace == "receipt":
        path.write_text("previous record")
    elif replace == "directory":
        path.parent.rename(path.parent.with_name("previous"))
        path.parent.mkdir(mode=0o700)
    event = case.event(initial)
    report = Mock(return_value=snapshot(event))
    assert case.hook(event, slot, report) == (
        f"{startup.HOLD} Reason: startup origin could not be recorded."
    )
    report.assert_called_once_with((str(HLS), "sessions", "--json"), {})
    if replace == "receipt":
        assert path.read_text() == "previous record"
    else:
        assert list(path.parent.iterdir()) == []


def write_ack(path: Path, data: bytes, mode: int = 0o600) -> None:
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(data)


@pytest.mark.parametrize(
    "fault", [None, "wrong", "duplicate", "oversized", "mode", "pre-existing", "wall", "monotonic"]
)
def test_ack_barrier(case: Case, monkeypatch: pytest.MonkeyPatch, fault: str | None) -> None:
    deadline = origin.OriginDeadline.until(str(int(time.time()) + 6))
    wall = (deadline.unix_seconds - 1) * origin.NS_PER_SECOND
    monotonic = deadline.monotonic_limit_ns - origin.NS_PER_SECOND
    ready = case.target.path.with_suffix(".ready.json")
    ack = case.target.path.with_suffix(".ack.json")
    if fault == "pre-existing":
        write_ack(ack, b"pre-existing acknowledgement")

    def respond(_seconds: float) -> None:
        nonlocal wall, monotonic
        actual = ready.read_bytes()
        record = json.loads(actual)
        assert record == {
            "schema_version": 1,
            "harness": "antigravity",
            "handle": HANDLE,
            "attempt_id": ATTEMPT,
            "launch_id": ATTEMPT,
            "deadline": deadline.unix_seconds,
            "process": generation().wire(),
            "phase_nonce": record["phase_nonce"],
        }
        assert UUID(hex=record["phase_nonce"]).hex == record["phase_nonce"]
        match fault:
            case "wrong":
                actual = b"{}"
            case "duplicate":
                actual = b'{"schema_version":1,' + actual[1:]
            case "oversized":
                actual += b" " * origin.ACK_MAX
            case "wall":
                wall = deadline.unix_seconds * origin.NS_PER_SECOND
            case "monotonic":
                monotonic = deadline.monotonic_limit_ns
        write_ack(ack, actual, 0o644 if fault == "mode" else 0o600)

    monkeypatch.setattr(time, "sleep", respond)
    monkeypatch.setattr(time, "time_ns", lambda: wall)
    monkeypatch.setattr(time, "monotonic_ns", lambda: monotonic)
    if fault is None:
        _, slot = case.begin(deadline=deadline)
        assert list(case.home.iterdir()) == [slot]
        assert json.loads(ready.read_bytes()) == json.loads(ack.read_bytes())
    else:
        with pytest.raises(ValueError, match="Antigravity origin"):
            case.begin(deadline=deadline)
        assert list(case.home.iterdir()) == []
        expected = [ack] if fault == "pre-existing" else [ack, ready]
        assert sorted(case.target.path.parent.iterdir()) == expected


def test_origin_assignment_uses_existing_clock_store(case: Case) -> None:
    original = case.target.path.parent.parent
    relocated = original.with_name("relocated")
    original.rename(relocated)
    original.symlink_to(relocated)
    assignment = dict(
        zip(
            origin.ORIGIN_KEYS,
            (ATTEMPT, ATTEMPT, HANDLE, str(relocated / "attempt-origins" / case.target.path.name)),
            strict=True,
        )
    )
    assert origin.capture_origin(assignment, case.role, case.state) == case.target
    with pytest.raises(ValueError, match="incomplete"):
        origin.capture_origin({origin.ORIGIN_KEYS[0]: ATTEMPT}, case.role, case.state)
    with pytest.raises(ValueError, match="configured clock state"):
        origin.capture_origin(
            {**assignment, origin.ORIGIN_KEYS[-1]: str(case.home / f"{ATTEMPT}.json")},
            case.role,
            case.state,
        )


def test_receipt_appearing_with_ack_refuses_exec(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = case.target.path

    def respond(_seconds: float) -> None:
        write_ack(path, b"pre-existing original")
        write_ack(path.with_suffix(".ack.json"), path.with_suffix(".ready.json").read_bytes())

    monkeypatch.setattr(time, "sleep", respond)
    deadline = origin.OriginDeadline.until(str(int(time.time()) + 6))
    with pytest.raises(ValueError, match="handoff file already exists"):
        case.begin(deadline=deadline)
    assert list(case.home.iterdir()) == []
    assert path.read_bytes() == b"pre-existing original"


@pytest.mark.parametrize("message", [None, "Wake up and check inbox"])
def test_permanent_agent_startup_joins_without_dispatcher_wait(
    case: Case, message: str | None
) -> None:
    role = case.home.parent / "prompts/lead-a.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("Permanent role", encoding="utf-8")
    initial, slot = startup.prepare_startup(
        startup.StartupPaths(role, case.home, case.fleet, HLS),
        message,
        None,
        dispatched=False,
    )
    assert initial == message
    event = case.event(initial if initial is not None else "First user message later")
    calls: list[tuple[tuple[str, ...], Mapping[str, str]]] = []

    def report(args: tuple[str, ...], overrides: Mapping[str, str]) -> dict[str, Any]:
        calls.append((args, overrides))
        if args[0] == str(HLS):
            return snapshot(event)
        if args == ("bellhop", "whoami", "--json"):
            return {"session": {"agent": "lead-a"}}
        assert args == ("callboard", "join", "lead-a", "--json")
        return {
            "schema_version": 1,
            "status": "ok",
            "displaced": [],
            "participant": {"handle": "lead-a", "kind": "agent", "route": "lead-a"},
        }

    note = case.hook(event, slot, report)
    assert note is not None
    assert "Callboard handle lead-a joined." in note
    assert "dispatcher" not in note.lower()
    assert calls[1][0] == ("bellhop", "whoami", "--json")
    assert calls[2][0] == ("callboard", "join", "lead-a", "--json")
    # A subsequent SessionStart (e.g. /clear) after the permanent slot is consumed says nothing.
    assert case.hook(case.event("after clear", conversation=LATER), slot, report) is None


def test_permanent_agent_records_session_before_claim_failure_and_uses_permanent_hold(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = case.home.parent / "prompts/lead-a.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("Permanent role", encoding="utf-8")
    table = {os.getpid(): Process(1, STARTED, "agy")}
    launch_rec = records.Launch(
        "lead-a", ATTEMPT, case.state / "slimemold/clock/launches", str(case.home)
    )
    member_rec = records.Member(records.Kind.ANTIGRAVITY, "b" * 32, os.getpid(), os.getpid())
    records.started(launch_rec, member_rec, table)
    _, slot = startup.prepare_startup(
        startup.StartupPaths(role, case.home, case.fleet, HLS),
        None,
        None,
        dispatched=False,
        launch_record={
            "agent": "lead-a",
            "launch_id": ATTEMPT,
            "member_id": member_rec.id,
            "state_home": str(case.state),
        },
    )
    event = case.event("hello")

    def failing_join(args: tuple[str, ...], overrides: Mapping[str, str]) -> dict[str, Any]:
        if args[0] == str(HLS):
            return snapshot(event)
        if args[0] == "bellhop":
            return {"session": {"agent": "lead-a"}}
        raise FileNotFoundError("callboard")

    note = case.hook(event, slot, failing_join)
    assert note == f"{startup.PERMANENT_CLAIM_HOLD} Reason: Callboard claim was not confirmed."
    assert "dispatcher" not in note.lower()
    assert records.read_member(launch_rec.file(member_rec))["session_id"] == CONVERSATION

    _, bad_slot = startup.prepare_startup(
        startup.StartupPaths(role, case.home, case.fleet, HLS), None, None, dispatched=False
    )
    bad_note = case.hook(
        event, bad_slot, lambda _a, _o: {"protocol": 1, "problems": [], "sessions": []}
    )
    assert bad_note == (
        f"{startup.PERMANENT_HOLD} Reason: no matching Hooklinesinker row for this launch."
    )
    assert "dispatcher" not in bad_note.lower()


def test_permanent_agent_waits_for_late_name_then_joins_once(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = case.home.parent / "prompts/lead-a.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("Permanent role", encoding="utf-8")
    _, slot = startup.prepare_startup(
        startup.StartupPaths(role, case.home, case.fleet, HLS), None, None, dispatched=False
    )
    event = case.event("hello")
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    whoamis = 0
    joins = 0

    def report(args: tuple[str, ...], _overrides: Mapping[str, str]) -> dict[str, Any]:
        nonlocal whoamis, joins
        if args[0] == str(HLS):
            return snapshot(event)
        if args == ("bellhop", "whoami", "--json"):
            whoamis += 1
            return {"session": {"agent": "lead-a" if whoamis >= 3 else None}}
        assert args == ("callboard", "join", "lead-a", "--json")
        joins += 1
        return {
            "schema_version": 1,
            "status": "ok",
            "displaced": [],
            "participant": {"handle": "lead-a", "kind": "agent", "route": "lead-a"},
        }

    note = case.hook(event, slot, report)
    assert note is not None
    assert "Callboard handle lead-a joined." in note
    assert whoamis == 3
    assert joins == 1


def test_permanent_agent_does_not_join_when_name_never_arrives(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = case.home.parent / "prompts/lead-a.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("Permanent role", encoding="utf-8")
    _, slot = startup.prepare_startup(
        startup.StartupPaths(role, case.home, case.fleet, HLS), None, None, dispatched=False
    )
    event = case.event("hello")
    now = 100.0

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    calls: list[tuple[str, ...]] = []

    def report(args: tuple[str, ...], _overrides: Mapping[str, str]) -> dict[str, Any]:
        calls.append(args)
        if args[0] == str(HLS):
            return snapshot(event)
        if args == ("bellhop", "whoami", "--json"):
            return {"session": {"agent": None}}
        raise AssertionError(f"unexpected callboard join: {args}")

    note = case.hook(event, slot, report)
    assert note == (
        f"{startup.PERMANENT_CLAIM_HOLD} Reason: agent name was not confirmed before timeout."
    )
    assert "bellhop whoami" in note
    assert "callboard join" in note
    assert not any(args[0] == "callboard" for args in calls)
