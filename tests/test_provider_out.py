import json
import os
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from cycle_wire import Fleet
from provider_fixture import NOT_BACK, SHOWN, UNTIL, WAITS, outages, record, waits
from slimemold import (
    attach_start,
    cli,
    cycle_record,
    cycle_request_start,
    provider_plan,
    provider_record,
)
from slimemold.cli import main
from slimemold.clock_io import ServiceError, Services, Snapshot
from slimemold.cycle_start import DONE, WAITING, start
from slimemold.files import acquire_lock
from slimemold.layout import Engine, parse_agent
from slimemold.nudge import NudgeSettings, State, decide
from slimemold.provider_out import Waiting, choice, refusal, sync_available
from slimemold.provider_record import NAME, Record, hold, load
from slimemold.provider_switch import RUNS_ON, on_own_side
from slimemold.queries import outcome_class
from slimemold.spore_start import valid_profiles
from slimemold.store import NAME as HISTORY
from slimemold.store import read
from test_attach_start import BIRCH, Desk, attach, desk
from test_cycle_request_start import stepped
from test_cycle_start import ALL_BACK, GONE, fleet, run
from test_dispatch import REQUEST, dispatch_args
from test_nudge import board
from test_sync import config, save
from test_tick import EMPTY, LIVE, TickCase, case

__all__ = ["board", "case", "config", "desk", "fleet"]

OWN = 'harness = "codex"\nmodel = "gpt"\neffort = "high"\n'
CLAUDE = '[alternative]\nharness = "claude"\nmodel = "opus"\neffort = "max"\n'
PI = '[alternative]\nharness = "pi"\nmodel = "router/vendor/opus"\neffort = "low"\n'
PROFILES = {
    "small": Engine("codex", "mini", "low"),
    "large": Engine("claude", "opus", "high"),
    "native": Engine("antigravity", "pro", "high"),
}


@pytest.mark.parametrize(
    ("alternative", "out", "expected"),
    [
        (CLAUDE, (), Engine("codex", "gpt", "high")),
        (CLAUDE, ("anthropic",), Engine("codex", "gpt", "high")),
        (CLAUDE, ("openai",), Engine("claude", "opus", "max")),
        (PI, ("openai", "vendor"), Engine("pi", "router/vendor/opus", "low")),
        ("", ("openai",), Waiting(("openai",))),
        (PI, ("openai", "router"), Waiting(("openai", "router"))),
    ],
)
def test_an_agent_runs_on_the_first_side_whose_provider_is_not_out(
    alternative: str, out: tuple[str, ...], expected: Engine | Waiting
) -> None:
    assert choice(parse_agent("alder", OWN + alternative, []), out) == expected


@pytest.mark.parametrize(
    ("alternative", "error"),
    [
        ('alternative = "claude"\n', "expected a table of harness, model and effort"),
        (CLAUDE.replace('effort = "max"\n', ""), "expected a table of harness, model and effort"),
        (CLAUDE + 'cwd = "/srv"\n', "expected a table of harness, model and effort"),
        (CLAUDE.replace('"claude"', '"other"'), "alternative: unknown harness: 'other'"),
        (PI.replace("router/vendor/opus", "opus"), "alternative: Pi model must include"),
        (CLAUDE.replace('"claude"', '"codex"'), "is on the agent's own provider, openai"),
        (PI.replace("router/", "openai/"), "is on the agent's own provider, openai"),
    ],
)
def test_an_alternative_is_one_complete_side_on_another_provider(
    alternative: str, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        parse_agent("alder", OWN + alternative, [])


def synced(config: Path) -> dict[str, dict[str, object]]:
    assert main(["sync", "--config", str(config)]) == 0
    agents = tomllib.loads((config.parent / "bellhop.toml").read_text())["agents"]
    assert isinstance(agents, dict)
    return agents


def test_sync_renders_the_side_in_use_and_puts_everybody_back_afterwards(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    save(base / "agents/alder/agent.toml", OWN + CLAUDE)
    save(base / "agents/birch/agent.toml", OWN)
    save(base / "agents/cedar/agent.toml", OWN.replace("codex", "claude"))
    homes = {
        "CODEX_HOME": str(base / "harness/codex"),
        "CLAUDE_CONFIG_DIR": str(base / "harness/claude"),
    }
    before = synced(config)
    assert before["alder"]["harness"] == "codex"
    assert before["alder"]["env"] == homes
    assert not (base / NAME).exists()
    capsys.readouterr()

    record(base, "openai")
    during = synced(config)
    assert during["alder"] == {
        "harness": "claude",
        "cwd": str(base / "work"),
        "command": [
            str(base / "wrap/fleet-claude"),
            "opus",
            "max",
            str(base / "prompt files/alder.md"),
        ],
        "env": homes,
    }
    assert during["birch"] == {
        "harness": "codex",
        "cwd": str(base / "work"),
        "env": {"CODEX_HOME": homes["CODEX_HOME"]},
    }
    assert during["cedar"] == before["cedar"]
    assert load(base) == Record(outages("openai"), {"alder": "anthropic"}, {"birch": ["openai"]})
    assert capsys.readouterr().out.splitlines() == [
        "Synced 3 agents: alder, birch, cedar",
        "On their alternative while a provider is out: alder",
        "Cannot start while a provider is out: birch",
    ]

    record(base, "openai", until=2000, moved={"alder": "anthropic"}, waiting={"birch": ["openai"]})
    capsys.readouterr()
    assert synced(config) == before
    assert not (base / NAME).exists()
    assert capsys.readouterr().out.splitlines()[1:] == ["Back on their own provider: alder, birch"]


def test_a_sync_refused_before_it_writes_leaves_the_record_as_it_was(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    save(base / "agents/alder/agent.toml", OWN + CLAUDE)
    synced(config)
    record(base, "openai")
    config.write_text(
        "\n".join(line for line in config.read_text().splitlines() if "claude" not in line)
    )
    assert main(["sync", "--config", str(config)]) == 1
    assert "claude" in capsys.readouterr().err
    assert load(base) == Record(outages("openai"))


def test_a_field_of_a_newer_build_does_not_make_the_record_unreadable(tmp_path: Path) -> None:
    waits(tmp_path, "birch")
    path = tmp_path / NAME
    path.write_text(json.dumps({**json.loads(path.read_text()), "later": {"alder": 1}}))
    assert load(tmp_path) == Record(outages("openai"), {}, {"birch": ["openai"]})


def test_a_record_replaced_while_it_is_opened_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits(tmp_path, "birch")
    real = os.open
    opened: list[Path] = []

    def replaced(path: Path, *args: int) -> int:
        found = real(path, *args)
        if not opened:
            opened.append(path)
            waits(tmp_path, "cedar")
        return found

    monkeypatch.setattr("slimemold.files.os.open", replaced)
    assert list(load(tmp_path).waiting) == ["cedar"]


def test_a_record_that_is_replaced_every_time_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits(tmp_path, "birch")
    real = os.open

    def replaced(path: Path, *args: int) -> int:
        found = real(path, *args)
        path.unlink()
        path.write_text("")
        return found

    monkeypatch.setattr("slimemold.files.os.open", replaced)
    with pytest.raises(ValueError, match="was replaced while it was read"):
        load(tmp_path)


def test_a_sync_removes_a_record_with_nothing_in_it(config: Path) -> None:
    save(config.parent / "agents/alder/agent.toml", OWN)
    provider_record.save(config.parent, Record(outages("openai")))
    path = config.parent / NAME
    path.write_text(json.dumps({**json.loads(path.read_text()), "out": {}}))
    synced(config)
    assert not path.exists()


def test_a_deleted_agent_is_not_reported_as_back(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    save(config.parent / "agents/alder/agent.toml", OWN)
    record(config.parent, "openai", until=2000, waiting={"gone": ["openai"], "alder": ["openai"]})
    synced(config)
    assert capsys.readouterr().out.splitlines()[1:] == ["Back on their own provider: alder"]


def test_an_alternative_on_codex_gets_its_server_command_and_home(config: Path) -> None:
    base = config.parent
    save(
        base / "agents/alder/agent.toml",
        OWN.replace("codex", "claude") + CLAUDE.replace("claude", "codex"),
    )
    record(base, "anthropic")
    entry = synced(config)["alder"]
    assert entry["harness"] == "codex"
    assert entry["server_command"] == [
        str(base / "wrap/fleet-codex"),
        "opus",
        "max",
        str(base / "prompt files/alder.md"),
        "app-server",
    ]


def test_an_alternative_needs_the_home_of_its_harness(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    save(config.parent / "agents/alder/agent.toml", OWN + CLAUDE)
    config.write_text(
        "\n".join(line for line in config.read_text().splitlines() if "claude" not in line)
    )
    assert main(["sync", "--config", str(config)]) == 1
    assert "claude" in capsys.readouterr().err
    assert not (config.parent / "bellhop.toml").exists()


@pytest.mark.parametrize(("until", "why"), [(UNTIL, WAITS), (2000, NOT_BACK)])
def test_an_agent_waits_until_a_sync_has_put_it_back(tmp_path: Path, until: int, why: str) -> None:
    waits(tmp_path, "birch", until=until)
    assert hold(tmp_path, "birch", 3000) == why
    assert hold(tmp_path, "alder", 3000) is None


def test_an_agent_waits_while_only_one_of_its_two_providers_is_back(tmp_path: Path) -> None:
    out = {**outages("openai", until=2000), **outages("anthropic")}
    provider_record.save(tmp_path, Record(out, {}, {"birch": ["openai", "anthropic"]}))
    assert hold(tmp_path, "birch", 1000) == (
        "it waits for its provider: openai is out until "
        f"{provider_record.spoken(2000)} and anthropic is out until {SHOWN}"
    )
    assert hold(tmp_path, "birch", 3000) == NOT_BACK


def test_a_provider_is_back_at_its_very_time() -> None:
    found = Record(outages("openai", until=2000))
    assert [list(found.active(now)) for now in (1999, 2000)] == [["openai"], []]


def test_a_sync_that_fails_halfway_leaves_nobody_startable_who_may_have_no_command(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = config.parent
    save(base / "agents/alder/agent.toml", OWN)
    save(base / "agents/birch/agent.toml", OWN.replace("codex", "claude"))
    outs = {**outages("openai", until=2000), **outages("anthropic")}
    provider_record.save(base, Record(outs, {}, {"alder": ["openai"]}))

    def stopped(*args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("slimemold.sync.replace_file", stopped)
        assert main(["sync", "--config", str(config)]) == 1
    assert [hold(base, agent, time.time()) for agent in ("alder", "birch")] == [
        NOT_BACK,
        WAITS.replace("openai", "anthropic"),
    ]
    assert synced(config)["alder"]["server_command"]
    assert load(base) == Record(outages("anthropic"), {}, {"birch": ["anthropic"]})


def unreadable(directory: Path, contents: str = "{") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / NAME).touch(mode=0o600)
    (directory / NAME).write_text(contents)


@pytest.mark.parametrize(
    "contents",
    [
        "{",
        "[]",
        '{"version": 2, "out": {}, "moved": {}, "waiting": {}}',
        '{"version": 1, "out": {}}',
        '{"version": 1, "out": {}, "moved": {"birch": ""}, "waiting": {}}',
        '{"version": 1, "out": {}, "moved": {}, "waiting": {"birch": []}}',
        '{"version": 1, "out": {}, "moved": {}, "waiting": {"birch": "openai"}}',
        '{"version": 1, "out": {}, "moved": {}, "waiting": {}, "returned": "birch"}',
        '{"version": 1, "out": {}, "moved": {}, "waiting": {}, "returned": ["../birch"]}',
        '{"version": 1, "out": {}, "moved": {}, "waiting": {"../birch": ["openai"]}}',
        *(
            f'{{"version": 1, "out": {{{entry}}}, "moved": {{}}, "waiting": {{}}}}'
            for entry in (
                '"open ai": {"until": 9, "since": 1, "by": "alder"}',
                '"": {"until": 9, "since": 1, "by": "alder"}',
                '"openai": {"until": 9, "since": 9, "by": "alder"}',
                '"openai": {"until": true, "since": 0, "by": "alder"}',
                '"openai": {"until": 9, "since": 1, "by": ""}',
                '"openai": {"until": 9, "since": 1, "by": "al\\u001bder"}',
            )
        ),
    ],
)
def test_sync_changes_nothing_while_the_record_is_unreadable(
    config: Path, capsys: pytest.CaptureFixture[str], contents: str
) -> None:
    save(config.parent / "agents/alder/agent.toml", OWN)
    unreadable(config.parent, contents)
    assert main(["sync", "--config", str(config)]) == 1
    assert "the record of providers that are out is unreadable" in capsys.readouterr().err
    assert not (config.parent / "bellhop.toml").exists()


def test_a_record_others_can_read_is_refused(config: Path) -> None:
    record(config.parent, "openai")
    (config.parent / NAME).chmod(0o644)
    with pytest.raises(ValueError, match="unreadable"):
        load(config.parent)


def test_sync_gives_up_when_another_command_keeps_the_lock(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    save(config.parent / "agents/alder/agent.toml", OWN)
    monkeypatch.setattr(provider_record, "LOCK_SECONDS", 0.1)
    with provider_record.lock(config.parent):
        assert main(["sync", "--config", str(config)]) == 1
    assert "another command is rendering" in capsys.readouterr().err
    assert main(["sync", "--config", str(config)]) == 0


def test_a_sync_that_waited_renders_what_the_other_command_wrote(config: Path) -> None:
    base = config.parent
    save(base / "agents/alder/agent.toml", OWN)
    asked = threading.Event()
    at = [1500.0]

    def acquire(descriptor: int, wait: float) -> None:
        asked.set()
        acquire_lock(descriptor, wait)

    with pytest.MonkeyPatch.context() as patch:
        waiting = threading.Thread(
            target=sync_available,
            args=(config, lambda: at[0]),
        )
        with provider_record.lock(base):
            patch.setattr(provider_record, "acquire_lock", acquire)
            waiting.start()
            assert asked.wait(10)
            save(base / "agents/birch/agent.toml", OWN.replace("codex", "claude"))
            outs = {**outages("openai", until=2000), **outages("anthropic", until=3000)}
            provider_record.save(base, Record(outs))
            at[0] = 2000.0
        waiting.join(10)
    assert load(base) == Record(outages("anthropic", until=3000), {}, {"birch": ["anthropic"]})


def holding(case: TickCase, why: str | None) -> list[str]:
    asked: list[str] = []

    def provider_hold(agent: str) -> str | None:
        asked.append(agent)
        return why

    case.backend.provider_hold = provider_hold  # type: ignore[method-assign]
    return asked


@pytest.mark.parametrize("view", [EMPTY, LIVE])
@pytest.mark.parametrize("action", ["launch", "restart"])
def test_the_clock_neither_starts_nor_asks_an_agent_that_waits(
    case: TickCase, view: object, action: str
) -> None:
    case.backend.view = view  # type: ignore[assignment]
    case.schedule(action)
    holding(case, WAITS)
    assert case.tick() == 0
    assert (case.backend.launches, case.backend.posts) == ([], [])
    (slot,) = [json.loads(line) for line in case.output if '"slot"' in line]
    assert (slot["status"], slot["reason"]) == ("deferred", WAITS)
    assert case.journal.pending(case.slot) is None


def test_an_agent_that_exits_for_a_restart_is_started_only_if_its_provider_is_still_there(
    case: TickCase,
) -> None:
    case.backend.view = LIVE
    holding(case, None)
    asked: Callable[[float], frozenset[str]] = case.backend.listed

    def listed(timeout: float) -> frozenset[str]:
        case.backend.exits = True
        holding(case, WAITS)
        return asked(timeout)

    case.backend.listed = listed  # type: ignore[method-assign]
    assert case.tick() == 0
    assert len(case.backend.notices) == 1
    assert case.backend.launches == []
    holding(case, None)
    assert case.tick(5) == 0
    assert len(case.backend.launches) == 1
    assert case.journal.pending(case.slot) is None


def test_a_failed_ring_is_not_repeated_once_the_agent_waits(case: TickCase) -> None:
    case.backend.view = LIVE
    case.backend.failed_notice = True
    holding(case, None)
    case.tick()
    assert len(case.backend.notices) == 1
    case.backend.failed_notice = False
    holding(case, WAITS)
    assert case.tick(5) == 0
    assert len(case.backend.notices) == 1
    slots = [json.loads(line) for line in case.output if '"slot"' in line]
    assert (slots[-1]["status"], slots[-1]["reason"]) == ("deferred", WAITS)


def test_a_restart_that_someone_else_completed_is_settled_while_its_agent_waits(
    case: TickCase,
) -> None:
    case.backend.view = LIVE
    case.backend.failed_start = True
    case.backend.exits = True
    holding(case, None)
    case.tick()
    (cause,) = case.backend.launches
    case.backend.view = replace(LIVE, live="new-session", seen=frozenset({"new"}), cause=cause)
    holding(case, WAITS)
    case.tick(1)
    assert case.journal.pending(case.slot) is None


def test_the_clocks_command_reads_the_record_beside_its_config(
    config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now()
    save(config.parent / "agents/birch/agent.toml", OWN + f'wake = "{now:%H:%M}"\n')
    waits(config.parent, "birch")
    with config.open("r+") as opened:
        text = opened.read()
        opened.seek(0)
        opened.write('schedule_file = "schedule.jsonl"\n' + text)
    assert main(["sync", "--config", str(config)]) == 0
    capsys.readouterr()
    args = ["tick", "--config", str(config), "--state-dir", str(tmp_path / "state")]
    assert main(args) == 0
    slots = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"slot"' in line]
    assert [(slot["status"], slot["reason"]) for slot in slots] == [("deferred", WAITS)]


def test_every_start_goes_through_one_check(fleet: Fleet) -> None:
    waits(home(), "birch")
    services = fleet.services()
    with pytest.raises(ServiceError, match="it waits for its provider") as refused:
        services.request_start("birch", cause="test", key="test", prompt="test")
    assert refused.value.payload["error"]
    services.request_start("alder", cause="test", key="test", prompt="test")
    assert fleet.wire.launched() == ["alder"]


def test_no_agent_is_started_while_the_record_is_unreadable(fleet: Fleet) -> None:
    unreadable(home())
    with pytest.raises(ValueError, match="unreadable"):
        fleet.services().request_start("alder", cause="test", key="test", prompt="test")
    assert fleet.wire.calls == []


def home() -> Path:
    return Path.home() / ".config/slimemold"


def codex_agent(desk: Desk, more: str = "") -> Path:
    directory = desk.installed.home / ".config/slimemold"
    (directory / "agents/alder/agent.toml").write_text(OWN + more)
    return directory


def test_attach_does_not_start_a_waiting_agent_and_gives_the_provider_and_the_time(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    waits(codex_agent(desk), "alder")
    assert attach(desk, "alder") == attach_start.REFUSED
    assert capsys.readouterr().err == f"slimemold attach: alder was not started: {WAITS}\n"
    assert desk.installed.wire.launches == []


def test_attach_starts_nobody_while_the_record_is_unreadable(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    unreadable(codex_agent(desk))
    assert attach(desk, "alder") == attach_start.REFUSED
    assert capsys.readouterr().err.startswith(
        "slimemold attach: alder was not started: the record of providers that are out is unreadable"
    )
    assert desk.installed.wire.launches == []


def test_attach_still_opens_the_live_session_of_a_waiting_agent(desk: Desk) -> None:
    waits(codex_agent(desk), "birch")
    attach(desk, "birch")
    assert len(desk.execs) == 1
    assert desk.installed.wire.launches == []


def test_a_start_after_a_shutdown_leaves_a_waiting_agent_and_a_later_one_starts_it(
    fleet: Fleet,
) -> None:
    waits(home(), "birch")
    status, verdict = start(fleet.services(), fleet.directory, fleet.console, "5" * 32)
    assert status == 0
    assert fleet.wire.launched() == ["alder"]
    assert f"birch: not started: {WAITS}" in fleet.said
    assert verdict == (
        ALL_BACK.replace("all 2 agents", "all 1 agents")
        + f" birch was not started: {WAITS}. Run this again then to start what waits."
    )
    assert not (fleet.directory / cycle_record.NAME).exists()
    assert (fleet.directory / DONE).exists()
    record(home())
    assert run(fleet, "6" * 32) == 0
    assert fleet.wire.launched() == ["alder", "birch"]
    assert fleet.said[-1] == ALL_BACK.replace("all 2 agents", "all 1 agents")
    assert not (fleet.directory / WAITING).exists()


def test_an_agent_that_waited_is_started_after_the_next_shutdown_too(fleet: Fleet) -> None:
    waits(home(), "birch")
    assert run(fleet) == 0
    again = cycle_record.Cycle("cd" * 16, 1_797_494_500, (GONE.sessions[0],))
    cycle_record.save(fleet.directory / cycle_record.NAME, again)
    record(home())
    fleet.wire.stopped("alder", GONE.sessions[0].session_id)
    assert run(fleet, "6" * 32) == 0
    assert fleet.wire.launched() == ["alder", "alder", "birch"]
    assert not (fleet.directory / WAITING).exists()


def test_an_agent_that_waited_is_remembered_when_the_start_did_not_finish(fleet: Fleet) -> None:
    waits(home(), "birch")
    fleet.wire.running("alder", GONE.sessions[0].session_id)
    assert run(fleet) == 3
    assert (fleet.directory / cycle_record.NAME).exists()
    (fleet.directory / cycle_record.NAME).replace(fleet.directory / cycle_record.PREVIOUS)
    record(home())
    assert run(fleet, "6" * 32) == 0
    assert fleet.wire.launched() == ["birch"]


def test_an_agent_that_waited_is_remembered_when_the_last_look_fails(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits(home(), "birch")
    real = Services.views
    looks = []

    def views(services: Services, agents: Sequence[str]) -> Mapping[str, Snapshot | str]:
        looks.append(agents)
        if len(looks) > 1:
            raise OSError("no answer")
        return real(services, agents)

    with monkeypatch.context() as patch:
        patch.setattr(Services, "views", views)
        assert run(fleet) == 3
    assert f"birch was not started: {WAITS}." in fleet.said[-1]
    (fleet.directory / cycle_record.NAME).unlink()
    record(home())
    assert run(fleet, "6" * 32) == 0
    assert fleet.wire.launched() == ["alder", "birch"]


def test_a_damaged_list_of_waiting_agents_does_not_keep_the_others_down(fleet: Fleet) -> None:
    damaged = fleet.directory / WAITING
    damaged.touch(mode=0o600)
    damaged.write_text("{")
    waits(home(), "birch")
    assert run(fleet) == 3
    assert fleet.wire.launched() == ["alder"]
    assert str(damaged) in fleet.said[-1]
    assert damaged.read_text() == "{"
    assert (fleet.directory / cycle_record.NAME).exists()
    damaged.unlink()
    record(home())
    assert run(fleet, "6" * 32) == 0
    assert fleet.wire.launched() == ["alder", "birch"]


def test_an_unreadable_record_is_removed_and_a_sync_puts_everybody_back(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = config.parent
    save(base / "agents/alder/agent.toml", OWN + CLAUDE)
    save(base / "agents/birch/agent.toml", OWN)
    before = synced(config)
    record(base, "openai")
    synced(config)
    (base / NAME).chmod(0o644)
    assert main(["sync", "--config", str(config)]) == 1
    assert "or remove it and run `slimemold sync`" in capsys.readouterr().err
    (base / NAME).unlink()
    assert synced(config) == before


def test_a_start_interrupted_after_noting_who_waits_starts_each_agent_once(fleet: Fleet) -> None:
    birch = GONE.sessions[1]
    older = replace(birch, session_id="0c0c0c0c-cccc-4ccc-8ccc-cccccccccccc")
    cycle_record.save(fleet.directory / WAITING, replace(GONE, sessions=(older,)))
    assert run(fleet) == 0
    assert fleet.wire.launched() == ["alder", "birch"]
    assert not (fleet.directory / WAITING).exists()


def test_a_waiting_agent_the_clock_may_not_message_for_a_while_is_kept(fleet: Fleet) -> None:
    waits(home(), "birch")
    assert run(fleet) == 0
    record(home())
    alone = replace(fleet.services(), clock_recipients=frozenset({"alder"}))
    assert start(alone, fleet.directory, fleet.console, "6" * 32)[0] == 0
    assert fleet.wire.launched() == ["alder"]
    assert run(fleet, "7" * 32) == 0
    assert fleet.wire.launched() == ["alder", "birch"]


def test_a_waiting_agent_still_in_its_session_from_before_the_shutdown_is_reported(
    fleet: Fleet,
) -> None:
    waits(home(), "birch")
    fleet.wire.running("birch", "0b0b0b0b-bbbb")
    assert run(fleet) == 3
    assert "still in the session from before the shutdown: birch" in fleet.said[-1]


def test_a_start_after_a_shutdown_starts_nobody_when_all_wait(fleet: Fleet) -> None:
    waits(home(), "alder", "birch")
    assert run(fleet) == 0
    assert fleet.wire.launched() == []
    assert fleet.said[-1].startswith("Start after shutdown abcdef01: nothing was started.")


def test_a_start_after_a_shutdown_is_unfinished_while_the_record_is_unreadable(
    fleet: Fleet,
) -> None:
    unreadable(home())
    assert run(fleet) == 3
    assert fleet.wire.launched() == []
    assert "alder: not started: the record of providers that are out is unreadable" in (
        "\n".join(fleet.said)
    )
    assert "not back: alder, birch" in fleet.said[-1]


def test_a_requested_start_ends_with_the_waiting_agent_named(fleet: Fleet) -> None:
    waits(home(), "birch")
    cycle_request_start.arm(fleet.directory / cycle_request_start.NAME, "abcdef0123456789" * 2)
    first = stepped(fleet)
    assert first is not None and first.event["status"] == "requested"
    fleet.wire.settle()
    last = stepped(fleet)
    assert last is not None and last.event["status"] == "back"
    assert last.alert is not None and last.alert.endswith(
        f"birch was not started: {WAITS}. Run `slimemold cycle start` then to start what waits."
    )
    assert fleet.wire.launched() == ["alder"]


@pytest.mark.parametrize(
    ("names", "expected"),
    [(("enki",), ("sent", "brigid")), (("enki", "brigid"), ("provider-out", None))],
)
def test_a_nudge_passes_over_members_that_wait(
    board: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    names: tuple[str, ...],
    expected: tuple[str, str | None],
) -> None:
    waits(tmp_path, *names)
    state = tmp_path / "state"
    assert main(["nudge", "--config", str(board), "--state-dir", str(state), "--apply"]) == 0
    event = json.loads(capsys.readouterr().out)
    assert (event["status"], event["target"]) == expected
    assert event["waiting_for_provider"] == sorted(names)
    assert (tmp_path / "sent").exists() == (expected[1] is not None)
    (told,) = [
        r.entry.body for r in read(state / HISTORY).records if r.entry.body.get("event") == "nudge"
    ]
    assert told["status"] == expected[0]


def test_a_nudge_with_one_waiting_and_the_rest_attached_names_the_provider() -> None:
    settings = NudgeSettings(("alder", "birch"), 15, 240)
    decision = decide(
        settings,
        State(quiet_since=0),
        [],
        1e6,
        restarting=False,
        attached=lambda: frozenset({"alder"}),
        held=frozenset({"birch"}),
    )
    assert (decision.status, decision.target) == ("provider-out", None)
    assert outcome_class(decision.status) == "skipped"
    assert outcome_class(provider_record.UNREADABLE) == "error"


def test_a_nudge_goes_to_nobody_while_the_record_is_unreadable(
    board: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    unreadable(tmp_path)
    args = ["nudge", "--config", str(board), "--state-dir", str(tmp_path / "state"), "--apply"]
    assert main(args) == 1
    assert "the record of providers that are out is unreadable" in capsys.readouterr().err
    assert not (tmp_path / "sent").exists()


@pytest.mark.parametrize(
    ("prepare", "expected"),
    [
        (lambda directory: None, None),
        (lambda directory: waits(directory, "birch"), None),
        (lambda directory: waits(directory, "alder"), "provider-out"),
        (unreadable, "provider-record-unreadable"),
    ],
)
def test_a_message_of_the_poll_is_held_for_an_agent_that_waits(
    tmp_path: Path, prepare: Callable[[Path], object], expected: str | None
) -> None:
    prepare(tmp_path)
    gate = cli.clock_send_gate(
        tmp_path / "config.toml", "alder", frozenset({"alder"}), [], as_clock=False
    )
    assert gate == expected


@pytest.mark.parametrize(
    ("out", "expected"),
    [
        ((), None),
        (("anthropic",), None),
        (
            ("openai",),
            (
                f"small cannot be used: openai is out until {SHOWN}; "
                "profiles that can be used: large, native"
            ),
        ),
        (
            ("openai", "anthropic", "google"),
            f"small cannot be used: openai is out until {SHOWN}; no profile can be used",
        ),
    ],
)
def test_a_refused_profile_names_those_that_can_be_used(
    out: tuple[str, ...], expected: str | None
) -> None:
    assert refusal("small", PROFILES, outages(*out)) == expected


NO_SYNC = "no sync of this build is on record; run `slimemold sync` first"


def profile_table(profiles: dict[str, Engine]) -> str:
    return "".join(
        f'[{name}]\nharness = "{engine.harness}"\nmodel = "{engine.model}"\neffort = "{engine.effort}"\n'
        for name, engine in profiles.items()
    )


def test_an_invalid_profile_does_not_hide_the_others() -> None:
    entries: dict[str, object] = {
        "small": {"harness": "codex", "model": "mini", "effort": "low"},
        "broken": {"harness": "codex"},
        "loose": {"harness": "pi", "model": "no-provider", "effort": "low"},
    }
    assert valid_profiles(entries) == {"small": Engine("codex", "mini", "low")}


def test_dispatch_refuses_a_profile_that_is_out_and_records_nothing(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home/slimemold"
    home.mkdir(parents=True)
    config.rename(home / "config.toml")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home.parent))
    monkeypatch.setattr(cli, "calling_agent", lambda: REQUEST.lead)
    save(
        home / "agents/spores/profiles.toml",
        profile_table({"routine": PROFILES["small"], "large": PROFILES["large"]}),
    )
    record(home, "openai")
    brief = tmp_path / "brief"
    brief.write_text(REQUEST.brief)
    args = dispatch_args(tmp_path / "state", brief)
    assert cli.main(args) == 1
    err = capsys.readouterr().err
    assert f"routine cannot be used: openai is out until {SHOWN}" in err
    assert "profiles that can be used: large" in err
    assert not (tmp_path / "state/dispatch.sqlite3").exists()
    record(home, "openai", until=2000)
    assert cli.main(args) == 0


def provider(desk: Desk, *args: str) -> int:
    config = desk.installed.home / ".config/slimemold/config.toml"
    status = ["--config", str(config)] if args[0] == "status" else []
    return main(["provider", *args, *status])


@pytest.fixture
def staffed(desk: Desk) -> Desk:
    directory = codex_agent(desk, CLAUDE)
    save(directory / "agents/birch/agent.toml", OWN)
    save(directory / "agents/cedar/agent.toml", OWN.replace("codex", "claude"))
    save(directory / "agents/spores/profiles.toml", profile_table(PROFILES))
    return desk


def test_status_without_a_record_says_that_nothing_is_out(
    staffed: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    assert provider(staffed, "status") == 0
    assert capsys.readouterr().out == "No provider is out.\n"
    assert provider(staffed, "status", "--json") == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "out": [],
        "not_started_yet": [],
        "affected_agents": [],
        "profiles": {"refused": [], "usable": ["small", "large", "native"]},
    }


RAN = {"harness": "claude", "verified": True}
MOVED = {
    "state": "alternative",
    "provider": "anthropic",
    "harness": "claude",
    "model": "opus",
    "effort": "max",
}
SINCE = datetime.fromtimestamp(1000).strftime("%Y-%m-%d %H:%M")


def test_status_names_what_each_affected_agent_starts_on_and_which_profiles_are_left(
    staffed: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    record(
        staffed.installed.home / ".config/slimemold",
        "openai",
        moved={"alder": "anthropic"},
        waiting={"birch": ["openai"]},
    )
    assert provider(staffed, "status") == 0
    assert capsys.readouterr().out.splitlines() == [
        f"openai is out until {SHOWN} (since {SINCE}, recorded by alder).",
        "alder (not running): starts on its alternative, claude opus max",
        "birch (running on claude): cannot start, waits for openai",
        "New workers are refused on: small. Profiles that can be used: large, native.",
    ]
    assert provider(staffed, "status", "--json") == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "out": [
            {"provider": "openai", "until": UNTIL, "since": 1000, "by": "alder", "passed": False}
        ],
        "not_started_yet": [],
        "affected_agents": [
            {"agent": "alder", "session": None, "next_start": MOVED},
            {
                "agent": "birch",
                "session": RAN,
                "next_start": {"state": "waiting", "providers": ["openai"]},
            },
        ],
        "profiles": {"refused": ["small"], "usable": ["large", "native"]},
    }


def test_the_preview_starts_from_what_was_rendered_last(
    staffed: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    record(
        staffed.installed.home / ".config/slimemold",
        "openai",
        until=2000,
        moved={"alder": "anthropic"},
        waiting={"birch": ["openai"]},
    )
    assert provider(staffed, "out", "openai", "--until", SHOWN) == 0
    assert capsys.readouterr().out.splitlines()[1] == "No agent would change."
    assert provider(staffed, "out", "anthropic", "--until", SHOWN) == 0
    assert capsys.readouterr().out.splitlines()[1:6] == [
        "Would change at their next start:",
        "  alder (not running): claude opus max -> codex gpt high",
        "  birch (running on claude): waiting -> codex gpt high",
        "Could not start until a provider is back:",
        "  cedar (not running): has no alternative",
    ]


def test_the_preview_says_when_the_alternative_is_out_too(
    staffed: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    record(staffed.installed.home / ".config/slimemold", "openai", moved={"alder": "anthropic"})
    assert provider(staffed, "out", "anthropic", "--until", SHOWN) == 0
    assert (
        "  alder (not running): the provider of its alternative is out too"
        in capsys.readouterr().out.splitlines()
    )


def test_status_does_not_call_a_session_running_that_it_cannot_verify(
    staffed: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    waits(staffed.installed.home / ".config/slimemold", "birch")
    staffed.bound = [(*BIRCH[:-1], None)]
    staffed.write()
    assert provider(staffed, "status") == 0
    assert "birch (may be running on claude): cannot start" in capsys.readouterr().out
    staffed.bound = [BIRCH]
    staffed.write()
    del staffed.installed.table[200]
    assert provider(staffed, "status") == 0
    assert "birch (not running): cannot start" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("started", "own"), [(None, True), (999.0, True), (1000.0, True), (1001.0, False)]
)
def test_with_one_harness_for_both_sides_the_start_tells_which_one_a_session_is_on(
    started: float | None, own: bool
) -> None:
    text = 'harness = "pi"\nmodel = "vendor/m"\neffort = "low"\n' + PI
    agent = parse_agent("alder", text, [])
    found = provider_plan.Fleet([agent], {}, {"alder": provider_plan.Session("pi", True, started)})
    assert on_own_side(agent, found, Record(outages("vendor"), {"alder": "router"})) is own


def test_status_says_that_a_provider_is_back_but_its_agents_are_not_yet(
    staffed: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    waits(staffed.installed.home / ".config/slimemold", "birch", until=2000)
    assert provider(staffed, "status") == 0
    ended = datetime.fromtimestamp(2000).strftime("%Y-%m-%d %H:%M")
    assert capsys.readouterr().out.splitlines() == [
        f"openai was out until {ended}; the next `slimemold sync` puts its agents back.",
        "birch (running on claude): cannot start, waits for openai",
    ]


def test_the_preview_shows_who_would_move_or_wait_and_changes_nothing(
    staffed: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    assert provider(staffed, "out", "openai", "--until", SHOWN) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"With openai out until {SHOWN}:",
        "Would change at their next start:",
        "  alder (not running): codex gpt high -> claude opus max",
        "Could not start until a provider is back:",
        "  birch (running on claude): has no alternative; its session is left alone",
        "New workers would be refused on: small. Profiles that can be used: large, native.",
        f"--yes would be refused now: {NO_SYNC}.",
        "This is a preview; nothing was done. Add --yes to do it.",
    ]
    assert not (staffed.installed.home / ".config/slimemold" / NAME).exists()
    assert staffed.installed.wire.calls == []


def test_the_preview_counts_a_provider_that_is_already_out(
    staffed: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    record(
        staffed.installed.home / ".config/slimemold",
        "openai",
        moved={"alder": "anthropic"},
        waiting={"birch": ["openai"]},
    )
    assert provider(staffed, "out", "anthropic", "--until", SHOWN, "--json") == 0
    claude = {"provider": "anthropic", "harness": "claude", "model": "gpt", "effort": "high"}
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "apply": False,
        "refused": NO_SYNC,
        "starts": [],
        "left_alone": [{"agent": "birch", "reason": RUNS_ON}],
        "provider": "anthropic",
        "until": UNTIL,
        "already_out_until": None,
        "changes": [
            {
                "agent": "alder",
                "session": None,
                "before": MOVED,
                "after": {"state": "waiting", "providers": ["openai", "anthropic"]},
            },
            {
                "agent": "cedar",
                "session": None,
                "before": {"state": "own", **claude},
                "after": {"state": "waiting", "providers": ["anthropic"]},
            },
        ],
        "profiles": {"refused": ["small", "large"], "usable": ["native"]},
    }
    assert provider(staffed, "out", "openai", "--until", "2099-12-29 08:00") == 0
    assert capsys.readouterr().out.splitlines()[:3] == [
        f"openai is already out until {SHOWN}.",
        "With openai out until 2099-12-29 08:00:",
        "No agent would change.",
    ]


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (
            ("opnai", "--until", SHOWN),
            "no agent or worker profile uses 'opnai'; those in use: anthropic, google, openai",
        ),
        (("openai", "--until", "tomorrow"), "expected local time as YYYY-MM-DD HH:MM"),
        (("openai", "--until", "2020-01-01 10:00"), "2020-01-01 10:00 has passed"),
    ],
)
def test_a_preview_refuses_an_unknown_provider_or_a_time_that_cannot_be_meant(
    staffed: Desk, capsys: pytest.CaptureFixture[str], args: tuple[str, ...], error: str
) -> None:
    assert provider(staffed, "out", *args) == 1
    captured = capsys.readouterr()
    assert error in captured.err
    assert captured.out == ""
