import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold import cli, cycle_shutdown, service_policy
from slimemold.cli import main
from slimemold.clock_io import EXIT_STEP, ServiceError
from slimemold.cycle_shutdown import (
    Asked,
    Console,
    Cycle,
    Running,
    load,
    notice,
    refusal,
    running,
    save,
    shut_down,
)

A, B, C, G = "0a0a0a0a", "0b0b0b0b", "0c0c0c0c", "0d0d0d0d"
ALDER = Running(A, "alder", "A task")
BIRCH = Running(B, "birch")
CEDAR = Running(C, "cedar")
GUEST = Running(G, None, "liaison")
ID = "abcdef012345"
CLOCK = ("--from", "slimemold-clock")


class Fleet:
    def __init__(self, *live: str, recipients: tuple[str, ...] = ("alder", "birch", "cedar")):
        self.live = set(live)
        self.recipients = recipients
        self.sent: list[tuple[str, ...]] = []
        self.rings_fail = False
        self.lists_fail = 0
        self.sender = CLOCK

    def check_recipient(self, agent: str) -> None:
        if agent not in self.recipients:
            raise ValueError(f"{agent} is not in clock_recipients")

    def participants(self, agent: str, old: str) -> str:
        return "slimemold-clock"

    def board(self, *args: str) -> dict[str, object]:
        self.sent.append(("callboard", *args))
        return {"message": {"id": f"cb_{len(self.sent):012x}"}}

    def call(self, *args: str, timeout: float = 12) -> dict[str, object]:
        self.sent.append(args)
        if self.rings_fail:
            raise ServiceError("bellhop send: no route")
        return {"message": {"state": "sent"}}

    def listed(self, timeout: float) -> frozenset[str]:
        if self.lists_fail:
            self.lists_fail -= 1
            raise ServiceError("bellhop sessions timed out; outcome unknown")
        return frozenset(self.live)


class Clock:
    def __init__(self, fleet: Fleet, leaving: dict[int, str] | None = None, wait: float = 300):
        self.at = 1000.0
        self.said: list[str] = []
        self.fleet = fleet
        self.leaving = leaving or {}
        self.console = Console(self.said.append, lambda: self.at, self.sleep, wait)

    def sleep(self, seconds: float) -> None:
        self.at += seconds
        for when, session_id in self.leaving.items():
            if self.at >= when:
                self.fleet.live.discard(session_id)


def stored(path: Path) -> dict[str, tuple[object, ...]]:
    cycle = load(path)
    assert cycle is not None
    return {s.agent: (s.message, s.rung, s.gone_at, s.problem) for s in cycle.sessions}


def test_every_agent_session_is_asked_once_and_the_command_waits_for_each(tmp_path: Path) -> None:
    fleet = Fleet(A, B, G)
    clock = Clock(fleet, {1005: A, 1015: B})
    state = tmp_path / "cycle.json"
    assert shut_down(fleet, state, [BIRCH, GUEST, ALDER], clock.console, ID) == 0
    assert fleet.sent == [
        ("callboard", "dm", "alder", notice(ID, A), "--no-ping"),
        (
            "bellhop",
            "send",
            A,
            "Fleet shutdown notice; read: callboard read cb_000000000001",
            "--key",
            f"cycle-{ID}-{A}",
            *CLOCK,
        ),
        ("callboard", "dm", "birch", notice(ID, B), "--no-ping"),
        (
            "bellhop",
            "send",
            B,
            "Fleet shutdown notice; read: callboard read cb_000000000003",
            "--key",
            f"cycle-{ID}-{B}",
            *CLOCK,
        ),
    ]
    assert clock.said == [
        "no named binding, not asked: liaison",
        "alder: asked, still running",
        "birch: asked, still running",
        "Waiting up to 300 seconds for these sessions to go.",
        "alder: gone",
        "birch: gone",
        f"Fleet shutdown {ID}: every asked session is gone (last at Unix time 1015).",
    ]
    assert stored(state) == {
        "alder": ("cb_000000000001", True, 1005, None),
        "birch": ("cb_000000000003", True, 1015, None),
    }
    assert load(state) == Cycle(
        ID,
        1000,
        (
            Asked("alder", A, "cb_000000000001", True, 1005),
            Asked("birch", B, "cb_000000000003", True, 1015),
        ),
    )


def test_a_listed_session_is_read_and_an_agent_name_must_be_a_name() -> None:
    row = {"session_id": A, "agent": "alder", "harness": "claude", "title": "A task"}
    assert running(row) == ALDER
    assert running({"session_id": G, "title": "a\x1bb"}) == Running(G, None)
    with pytest.raises(ValueError, match="invalid agent name"):
        running({**row, "agent": "Not A Name"})
    with pytest.raises(ValueError, match="invalid agent name"):
        running({**row, "agent": 7})
    with pytest.raises(ValueError, match="invalid service identifier"):
        running({**row, "session_id": "two words"})


def test_the_notice_names_the_cycle_the_session_and_the_way_out() -> None:
    body = notice(ID, A)
    assert body.startswith(f"Fleet shutdown {ID} for session {A}. ")
    assert "cycle.json" in body and EXIT_STEP in body and "Do not launch a replacement" in body
    with pytest.raises(ValueError, match="invalid service identifier"):
        notice(ID, "two words")


def test_a_session_that_stays_ends_the_wait_and_is_named(tmp_path: Path) -> None:
    fleet = Fleet(A, B)
    clock = Clock(fleet, {1005: A}, wait=20)
    assert shut_down(fleet, tmp_path / "cycle.json", [ALDER, BIRCH], clock.console, ID) == 3
    assert clock.at == 1020
    assert clock.said[-2:] == ["alder: gone", f"Fleet shutdown {ID}: still running: birch."]


def test_an_agent_the_clock_may_not_message_is_not_asked_and_the_rest_are(tmp_path: Path) -> None:
    fleet = Fleet(A, B, recipients=("birch",))
    clock = Clock(fleet, {1005: B}, wait=10)
    state = tmp_path / "cycle.json"
    assert shut_down(fleet, state, [ALDER, BIRCH], clock.console, ID) == 3
    assert [call[:3] for call in fleet.sent] == [
        ("callboard", "dm", "birch"),
        ("bellhop", "send", B),
    ]
    assert clock.said[:2] == [
        "alder: not asked (alder is not in clock_recipients)",
        "birch: asked, still running",
    ]
    assert stored(state)["alder"] == (None, False, None, "alder is not in clock_recipients")


def test_a_ring_that_fails_keeps_the_stored_notice_and_a_rerun_rings_again(tmp_path: Path) -> None:
    fleet = Fleet(A)
    fleet.rings_fail = True
    state = tmp_path / "cycle.json"
    assert shut_down(fleet, state, [ALDER], Clock(fleet, wait=5).console, ID) == 3
    assert stored(state) == {"alder": ("cb_000000000001", False, None, "bellhop send: no route")}
    fleet.rings_fail = False
    again = Clock(fleet, {1005: A})
    assert shut_down(fleet, state, [ALDER], again.console, "ffffffffffff") == 0
    assert [call[:2] for call in fleet.sent] == [
        ("callboard", "dm"),
        ("bellhop", "send"),
        ("bellhop", "send"),
    ]
    assert fleet.sent[1] == fleet.sent[2]
    assert stored(state) == {"alder": ("cb_000000000001", True, 1005, None)}


def test_a_session_already_rung_is_not_asked_again(tmp_path: Path) -> None:
    state = tmp_path / "cycle.json"
    save(state, Cycle(ID, 900, (Asked("alder", A, "cb_00000000000a", True),)))
    fleet = Fleet(A)
    clock = Clock(fleet, {1005: A})
    assert shut_down(fleet, state, [ALDER], clock.console, "ffffffffffff") == 0
    assert fleet.sent == []
    assert clock.said[:3] == [
        "alder: asked, still running",
        "Waiting up to 300 seconds for these sessions to go.",
        "alder: gone",
    ]


def test_a_session_without_its_callboard_participant_is_not_asked(tmp_path: Path) -> None:
    fleet = Fleet(A)

    def absent(agent: str, old: str) -> str:
        raise ValueError("no matching Callboard participant for the bound agent")

    fleet.participants = absent  # type: ignore[method-assign]
    state = tmp_path / "cycle.json"
    assert shut_down(fleet, state, [ALDER], Clock(fleet, wait=5).console, ID) == 3
    assert fleet.sent == []
    assert stored(state)["alder"][3] == "no matching Callboard participant for the bound agent"


def test_a_ring_bellhop_reports_as_failed_is_not_counted_as_rung(tmp_path: Path) -> None:
    fleet = Fleet(A)
    fleet.call = lambda *args, timeout=12: {"message": {"state": "failed"}}  # type: ignore[method-assign]
    state = tmp_path / "cycle.json"
    assert shut_down(fleet, state, [ALDER], Clock(fleet, wait=5).console, ID) == 3
    assert stored(state) == {
        "alder": (
            "cb_000000000001",
            False,
            None,
            "the notice was stored but its ring was not accepted",
        )
    }


def test_the_stored_notice_is_on_record_before_the_ring_is_tried(tmp_path: Path) -> None:
    fleet = Fleet(A)

    def interrupted(*args: str, timeout: float = 12) -> dict[str, object]:
        raise KeyboardInterrupt

    fleet.call = interrupted  # type: ignore[method-assign]
    state = tmp_path / "cycle.json"
    with pytest.raises(KeyboardInterrupt):
        shut_down(fleet, state, [ALDER], Clock(fleet).console, ID)
    assert stored(state) == {"alder": ("cb_000000000001", False, None, None)}


def test_a_rerun_keeps_the_cycle_marks_who_left_and_asks_only_new_sessions(tmp_path: Path) -> None:
    state = tmp_path / "cycle.json"
    save(state, Cycle(ID, 900, (Asked("alder", A, "cb_00000000000a", True), Asked("birch", B))))
    fleet = Fleet(B, C)
    clock = Clock(fleet, {1005: B, 1010: C})
    assert shut_down(fleet, state, [BIRCH, CEDAR], clock.console, "ffffffffffff") == 0
    assert [call[:3] for call in fleet.sent] == [
        ("callboard", "dm", "birch"),
        ("bellhop", "send", B),
        ("callboard", "dm", "cedar"),
        ("bellhop", "send", C),
    ]
    assert clock.said[:3] == [
        "alder: gone",
        "birch: asked, still running",
        "cedar: asked, still running",
    ]
    cycle = load(state)
    assert cycle is not None and (cycle.id, cycle.began) == (ID, 900)
    assert stored(state)["alder"] == ("cb_00000000000a", True, 1000, None)


def test_a_session_list_that_fails_is_said_and_asked_for_again(tmp_path: Path) -> None:
    fleet = Fleet(A)
    fleet.lists_fail = 1
    clock = Clock(fleet, {1005: A})
    assert shut_down(fleet, tmp_path / "cycle.json", [ALDER], clock.console, ID) == 0
    assert clock.said[2:4] == [
        "sessions could not be listed: bellhop sessions timed out; outcome unknown",
        "alder: gone",
    ]
    assert clock.at == 1010


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"version": 2, "id": "abcdef012345", "began": 1, "sessions": []}',
        '{"version": 1, "id": "short", "began": 1, "sessions": []}',
        '{"version": 1, "id": "abcdef012345", "began": -1, "sessions": []}',
        '{"version": 1, "id": "abcdef012345", "began": 1, "sessions": [{"agent": "alder"}]}',
    ],
)
def test_a_record_that_cannot_be_read_stops_the_command_and_is_left_alone(
    tmp_path: Path, text: str
) -> None:
    state = tmp_path / "cycle.json"
    state.write_text(text)
    fleet = Fleet(A)
    with pytest.raises(ValueError, match="unreadable cycle record"):
        shut_down(fleet, state, [ALDER], Clock(fleet).console, ID)
    assert state.read_text() == text and fleet.sent == []


def test_a_record_must_name_each_session_once_with_usable_values(tmp_path: Path) -> None:
    state = tmp_path / "cycle.json"
    good: dict[str, object] = {"agent": "alder", "session_id": A, "message": None, "rung": False}
    whole: dict[str, object] = {**good, "gone_at": None, "problem": None}

    def written(*sessions: dict[str, object]) -> Path:
        document = {"version": 1, "id": ID, "began": 1, "sessions": list(sessions)}
        state.write_text(json.dumps(document))
        return state

    assert load(written(whole)) == Cycle(ID, 1, (Asked("alder", A),))
    for odd in (
        {**whole, "agent": "Not A Name"},
        {**whole, "session_id": "two words"},
        {**whole, "message": "not-an-id"},
        {**whole, "rung": 1},
        {**whole, "gone_at": -5},
        {**whole, "gone_at": True},
        {**whole, "problem": 7},
        good,
    ):
        with pytest.raises(ValueError, match="unreadable cycle record"):
            load(written(odd))
    with pytest.raises(ValueError, match="recorded twice"):
        load(written(whole, whole))
    assert load(tmp_path / "missing.json") is None


def test_it_runs_only_from_a_terminal_outside_any_agent_and_under_the_pause() -> None:
    assert refusal(True, None, "paused") is None
    assert refusal(False, None, "paused") == "run it yourself from a terminal"
    inside = refusal(True, "alder", "paused")
    assert inside is not None and inside.startswith("refusing inside an agent's session (alder)")
    for decision in ("allowed", "unavailable"):
        held = refusal(True, None, decision)
        assert held is not None and held.startswith("starts are not paused")


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    config = tmp_path / "config/slimemold"
    config.mkdir(parents=True)
    (config / "config.toml").write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "bin"\n'
        'bellhop_config = "bellhop.toml"\ndefault_cwd = "."\n'
        'clock_recipients = ["alder", "birch"]\n[homes]\n'
    )
    fleet = Fleet(A, B)
    rows = [
        {"session_id": A, "agent": "alder", "harness": "claude"},
        {"session_id": B, "agent": "birch", "harness": "pi"},
    ]
    seen: dict[str, object] = {}

    def services(env: object, recipients: frozenset[str]) -> Fleet:
        seen["recipients"] = recipients
        fleet.recipients = tuple(recipients)
        return fleet

    def call(*args: str, timeout: float = 12) -> dict[str, object]:
        if args == ("bellhop", "sessions"):
            fleet.live.discard(A)
            return {"status": "ok", "sessions": rows, "warnings": []}
        fleet.sent.append(args)
        return {"message": {"state": "sent"}}

    fleet.call = call  # type: ignore[method-assign]
    fleet.seen = seen  # type: ignore[attr-defined]
    paths = SimpleNamespace(
        home=tmp_path, config_home=tmp_path / "config", state_dir=tmp_path / "clock", env={}
    )
    policy = service_policy.ClockPolicy(frozenset({"alder", "cedar"}), tmp_path / "paused")
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    monkeypatch.setattr(
        service_policy,
        "pause_decision",
        lambda marker: service_policy.StartDecision("paused", "pause marker present"),
    )
    monkeypatch.setattr(cli, "calling_agent", lambda: (_ for _ in ()).throw(ValueError("none")))
    monkeypatch.setattr(cli, "at_terminal", lambda: True)
    monkeypatch.setattr(cli, "clock_paths", lambda args: paths)
    monkeypatch.setattr(cli, "service_paths", lambda found: found)
    monkeypatch.setattr(cli, "Services", services)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return fleet


def test_the_command_asks_only_whom_the_policy_and_the_config_both_allow(
    installed: Fleet, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cycle", "shutdown", "--wait", "0"]) == 3
    assert installed.seen["recipients"] == frozenset({"alder"})  # type: ignore[attr-defined]
    printed = capsys.readouterr().out.splitlines()
    assert printed[:2] == [
        "alder: asked, still running",
        "birch: not asked (birch is not in clock_recipients)",
    ]
    cycle = load(tmp_path / "clock" / cycle_shutdown.STATE)
    assert cycle is not None and [s.agent for s in cycle.sessions] == ["alder", "birch"]


@pytest.mark.parametrize(
    "case",
    [
        ("terminal", "run it yourself from a terminal"),
        ("agent", "refusing inside an agent's session (alder)"),
        ("pause", "starts are not paused"),
    ],
)
def test_the_command_refuses_and_sends_nothing(
    installed: Fleet,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str],
) -> None:
    change, said = case
    if change == "terminal":
        monkeypatch.setattr(cli, "at_terminal", lambda: False)
    if change == "agent":
        monkeypatch.setattr(cli, "calling_agent", lambda: "alder")
    if change == "pause":
        monkeypatch.setattr(
            service_policy,
            "pause_decision",
            lambda marker: service_policy.StartDecision("allowed", "pause marker absent"),
        )
    assert main(["cycle", "shutdown"]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.startswith(f"slimemold cycle shutdown: {said}")
    assert installed.sent == [] and not (tmp_path / "clock").exists()
