import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest

from config.test_sync import config, save
from fixtures.provider_fixture import UNTIL, strengths
from providers.test_provider_out import BARE, OWN, STRONG
from slimemold.cli import main
from slimemold.providers.provider_out import (
    Moved,
    Source,
    bring_back,
    note_started,
    sync_available,
    take_out,
)
from slimemold.providers.provider_record import NAME, Outage, Record, load
from slimemold.runtime import files

__all__ = ["config"]
NOW = 2000.0


@pytest.fixture
def staffed(config: Path) -> Path:
    save(config.parent / "agents/alder/agent.toml", OWN)
    save(config.parent / "agents/birch/agent.toml", BARE)
    strengths(config.parent / "agents", strong=STRONG)
    sync_available(config, lambda: NOW)
    return config


def entries(config: Path) -> dict[str, dict[str, str]]:
    found = tomllib.loads((config.parent / "bellhop.toml").read_text())["agents"]
    assert isinstance(found, dict)
    return found


def started_with(config: Path, agent: str) -> str | None:
    entry = entries(config)[agent]
    found = entry.get("command") or entry.get("server_command")
    return None if found is None else str(found)


def out(config: Path, provider: str = "openai", until: int = UNTIL) -> None:
    take_out(Source(config, lambda: NOW), provider, until, "alder")


def test_taking_a_provider_out_moves_and_holds_and_bringing_it_back_restores(staffed: Path) -> None:
    before = entries(staffed)
    out(staffed)
    assert "opus" in (started_with(staffed, "alder") or "")
    assert started_with(staffed, "birch") is None
    assert load(staffed.parent) == Record(
        {"openai": Outage(UNTIL, int(NOW), "alder")},
        {"alder": "anthropic"},
        {"birch": ["openai"]},
    )
    synced = bring_back(Source(staffed, lambda: NOW), "openai")
    assert list(synced.before.moved) == ["alder"]
    assert synced.after == Record(returned=("birch",))
    assert entries(staffed) == before
    note_started(staffed.parent, ["birch"])
    assert not (staffed.parent / NAME).exists()


def test_a_second_call_changes_the_time_and_keeps_the_other_provider_out(staffed: Path) -> None:
    out(staffed, "anthropic")
    out(staffed)
    out(staffed, until=UNTIL + 60)
    assert {name: found.until for name, found in load(staffed.parent).out.items()} == {
        "anthropic": UNTIL,
        "openai": UNTIL + 60,
    }
    assert started_with(staffed, "alder") is None
    bring_back(Source(staffed, lambda: NOW), "anthropic")
    assert load(staffed.parent).moved == {"alder": "anthropic"}


def test_another_time_keeps_when_the_provider_went_out(staffed: Path) -> None:
    out(staffed)
    take_out(Source(staffed, lambda: NOW + 500), "openai", UNTIL + 60, "birch")
    assert load(staffed.parent).out == {"openai": Outage(UNTIL + 60, int(NOW), "birch")}


def test_a_return_cut_short_and_finished_by_a_sync_still_names_who_is_to_be_started(
    staffed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out(staffed)

    def full(path: Path, *args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("slimemold.config.sync.replace_file", full)
        with pytest.raises(OSError, match="disk full"):
            bring_back(Source(staffed, lambda: NOW), "openai")
    sync_available(staffed, lambda: NOW)
    assert load(staffed.parent) == Record(returned=("birch",))


def test_a_time_that_passed_while_waiting_for_the_lock_is_refused(staffed: Path) -> None:
    with pytest.raises(ValueError, match="has passed"):
        out(staffed, until=int(NOW))
    assert load(staffed.parent) == Record()


def edit_manifest(config: Path) -> None:
    save(config.parent / "agents/birch/agent.toml", OWN)


def edit_prompt(config: Path) -> None:
    (config.parent / "agents/AGENTS.md").write_text("Other rules.\n")


def edit_config(config: Path) -> None:
    config.write_text(config.read_text() + "\n# changed\n")


def add_agent(config: Path) -> None:
    save(config.parent / "agents/cedar/agent.toml", OWN)


def edit_strengths(config: Path) -> None:
    strengths(config.parent / "agents", strong=STRONG.replace("max", "low"))


@pytest.mark.parametrize(
    "change", [edit_strengths, edit_manifest, edit_prompt, edit_config, add_agent]
)
def test_definitions_that_moved_on_are_refused_until_a_sync(
    staffed: Path, change: Callable[[Path], None]
) -> None:
    before = entries(staffed)
    change(staffed)
    with pytest.raises(Moved, match="changed since the last `slimemold sync`"):
        out(staffed)
    assert entries(staffed) == before
    assert load(staffed.parent) == Record()
    assert main(["sync", "--config", str(staffed)]) == 0
    out(staffed)
    assert list(load(staffed.parent).out) == ["openai"]


def test_an_unrelated_file_among_the_definitions_blocks_nobody(staffed: Path) -> None:
    (staffed.parent / "agents/notes.md").write_text("Notes.\n")
    out(staffed)
    assert list(load(staffed.parent).out) == ["openai"]


def test_the_first_use_after_an_upgrade_asks_for_a_sync(staffed: Path) -> None:
    (staffed.parent / "provider-out.synced").unlink()
    with pytest.raises(Moved, match="no sync of this build is on record"):
        out(staffed)


@pytest.mark.parametrize("writes", range(5))
def test_an_interrupted_switch_holds_whom_it_must_and_is_finished_by_running_it_again(
    staffed: Path, monkeypatch: pytest.MonkeyPatch, writes: int
) -> None:
    done: list[Path] = []

    def limited(path: Path, *args: object, **kwargs: object) -> None:
        if len(done) == writes:
            raise OSError("disk full")
        done.append(path)
        files.replace_file(path, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        for module in ("config.sync", "providers.provider_record"):
            patch.setattr(f"slimemold.{module}.replace_file", limited)
        with pytest.raises(OSError, match="disk full"):
            out(staffed)
    left = load(staffed.parent)
    stopped = {name for name in entries(staffed) if started_with(staffed, name) is None}
    assert stopped <= left.waiting.keys()
    assert not writes or left.out.keys() == {"openai"}
    out(staffed)
    assert load(staffed.parent).waiting == {"birch": ["openai"]}
    assert "opus" in (started_with(staffed, "alder") or "")
