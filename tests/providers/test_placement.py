import shutil
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

import pytest

from config.test_sync import config, save
from fixtures.provider_fixture import UNTIL, strengths
from slimemold.cli import main
from slimemold.providers.placement import Seat, place
from slimemold.providers.provider_out import Source, bring_back, sync_available, take_out
from slimemold.providers.provider_record import load
from slimemold.runtime.layout import Agent, load_agents

__all__ = ["config"]
ALL = ("anthropic", "google", "openai")
NOW = 2000.0


def seats(own: str, row: str, *names: str) -> list[Seat]:
    return [Seat(name, own, row, ALL) for name in names]


class Fleet:
    def __init__(self, *groups: Sequence[Seat]) -> None:
        self.seats = [seat for group in groups for seat in group]
        self.out: Collection[str] = ()
        self.places: dict[str, str | None] = {}

    @property
    def moved(self) -> dict[str, str]:
        return {name: provider for name, provider in self.places.items() if provider}

    def now_out(self, *out: str) -> dict[str, str | None]:
        changed = set(out) != set(self.out)
        self.places = place(self.seats, out, self.moved, changed=changed)
        self.out = out
        return self.places


OPENAI = ("o1", "o2", "o3", "o4")


def test_a_returning_provider_gets_its_own_agents_and_half_of_the_others() -> None:
    fleet = Fleet(
        seats("openai", "strong", *OPENAI),
        seats("google", "strong", "g1", "g2"),
        seats("anthropic", "strong", "a1", "a2"),
    )
    assert fleet.now_out("openai", "google") == dict.fromkeys((*OPENAI, "g1", "g2"), "anthropic")
    back = fleet.now_out("openai")
    assert back.keys() == set(OPENAI)
    assert Counter(back.values()) == {"anthropic": 2, "google": 2}
    assert fleet.now_out() == {}


def test_a_second_provider_that_goes_out_moves_only_its_own_agents_and_those_on_it() -> None:
    fleet = Fleet(seats("openai", "strong", *OPENAI), seats("google", "strong", "g1", "g2"))
    first = dict(fleet.now_out("openai"))
    assert Counter(first.values()) == {"anthropic": 2, "google": 2}
    second = fleet.now_out("openai", "google")
    assert set(second.values()) == {"anthropic"}
    assert {name for name in OPENAI if first[name] != second[name]} == {
        name for name in OPENAI if first[name] == "google"
    }


def test_no_open_provider_or_no_row_means_waiting() -> None:
    fleet = Fleet(seats("openai", "strong", "o1"), [Seat("bare", "openai", None, ("openai",))])
    assert fleet.now_out("openai") == {"o1": "anthropic", "bare": None}
    assert fleet.now_out(*ALL) == {"o1": None, "bare": None}
    assert fleet.now_out("anthropic", "google") == {}


@pytest.mark.parametrize("sizes", [(3,), (5,), (1, 1, 1, 1), (3, 1, 2), (1, 3, 5)])
def test_every_row_and_the_whole_are_even_to_within_one(sizes: tuple[int, ...]) -> None:
    groups = [
        seats("openai", f"row{row}", *(f"a{row}{i}" for i in range(size)))
        for row, size in enumerate(sizes)
    ]
    found = Fleet(*groups).now_out("openai")
    whole = [seat for group in groups for seat in group]
    for part in [*groups, whole]:
        counts = Counter(found[seat.agent] for seat in part)
        assert abs(counts["anthropic"] - counts["google"]) <= 1
        assert counts.total() == len(part)


def test_a_new_agent_moves_nobody_and_goes_where_fewest_of_its_row_are() -> None:
    fleet = Fleet(seats("openai", "strong", "b", "c", "d"), seats("openai", "light", "x"))
    before = dict(fleet.now_out("openai"))
    fewer = min(("anthropic", "google"), key=[before[n] for n in "bcd"].count)
    fleet.seats += seats("openai", "strong", "a")
    assert fleet.now_out("openai") == {**before, "a": fewer}
    fleet.seats += seats("openai", "strong", "aa")
    assert Counter(fleet.now_out("openai").values()) == {"anthropic": 3, "google": 3}


def test_places_stay_uneven_until_the_providers_change() -> None:
    fleet = Fleet(seats("openai", "strong", *OPENAI))
    first = dict(fleet.now_out("openai"))
    gone = [name for name in OPENAI if first[name] == "anthropic"]
    fleet.seats = [seat for seat in fleet.seats if seat.agent not in gone]
    assert set(fleet.now_out("openai").values()) == {"google"}
    fleet.now_out()
    assert Counter(fleet.now_out("openai").values()) == {"anthropic": 1, "google": 1}


def test_as_many_as_possible_keep_their_place_when_a_provider_returns() -> None:
    fleet = Fleet(seats("openai", "strong", *(f"o{i}" for i in range(7))))
    before = dict(fleet.now_out("openai", "google"))
    after = fleet.now_out("openai")
    assert sum(before[name] == after[name] for name in after) == 4


@pytest.mark.parametrize(
    "previous",
    [
        {"o1": "google", "o2": "google", "o3": "anthropic", "o4": "anthropic"},
        {"o1": "google", "o2": "google", "o3": "anthropic"},
        {"o1": "google", "o2": "anthropic", "o3": "anthropic"},
    ],
)
def test_places_that_are_even_already_are_kept(previous: dict[str, str]) -> None:
    assert place(seats("openai", "strong", *previous), ("openai",), previous, changed=True) == (
        previous
    )


def test_the_order_of_the_agents_does_not_matter() -> None:
    group = [*seats("openai", "strong", "a", "b", "c"), *seats("openai", "light", "d", "e")]
    assert Fleet(group).now_out("openai") == Fleet(group[::-1]).now_out("openai")


OWN = 'harness = "codex"\nmodel = "{}"\neffort = "{}"\n'
ROWS: Mapping[str, str] = {
    "light": "openai mini low, anthropic small low, router router/small low",
    "strong": "openai gpt high, anthropic opus max, router router/big high",
}


def loaded(config: Path, manifest: str) -> Agent:
    save(config.parent / "agents/alder/agent.toml", manifest)
    [agent] = load_agents(config.parent / "agents")
    return agent


@pytest.mark.parametrize(
    ("manifest", "row"),
    [
        (OWN.format("gpt", "low"), "strong"),
        (OWN.format("mini", "low"), "light"),
        (OWN.format("other", "low"), None),
        (OWN.format("other", "low") + 'strength = "light"\n', "light"),
        (OWN.format("gpt", "low") + 'strength = "light"\n', "light"),
        ('harness = "claude"\nmodel = "gpt"\neffort = "high"\n', None),
    ],
)
def test_the_row_is_the_one_with_the_agents_model_or_the_one_it_names(
    config: Path, manifest: str, row: str | None
) -> None:
    strengths(config.parent / "agents", **ROWS)
    agent = loaded(config, manifest)
    assert agent.strength == row
    assert [engine.model for engine in agent.others] == (
        []
        if row is None
        else {"light": ["small", "router/small"], "strong": ["opus", "router/big"]}[row]
    )


PI = 'harness = "pi"\nmodel = "{}"\neffort = "high"\n'
ON_CODEX = 'openai = { harness = "codex", model = "gpt", effort = "high" }\n'
ON_PI = 'openai = { harness = "pi", model = "openai/gpt", effort = "high" }\n'
CLAUDE = 'anthropic = { harness = "claude", model = "opus", effort = "max" }\n'


@pytest.mark.parametrize(
    ("manifest", "side", "row"),
    [
        (PI.format("openai/gpt"), ON_CODEX, "strong"),
        (OWN.format("gpt", "high"), ON_PI, "strong"),
        (PI.format("openai/gpt"), ON_PI, "strong"),
        (PI.format("openai/mini"), ON_CODEX, None),
        (PI.format("router/gpt"), ON_CODEX, None),
        (PI.format("router/openai/gpt"), ON_CODEX, None),
    ],
)
def test_the_same_model_on_another_harness_is_in_the_same_row(
    config: Path, manifest: str, side: str, row: str | None
) -> None:
    (config.parent / "agents").mkdir(exist_ok=True)
    (config.parent / "agents/strengths.toml").write_text(f"[strong]\n{side}{CLAUDE}")
    agent = loaded(config, manifest)
    assert agent.strength == row
    assert [engine.harness for engine in agent.others] == (["claude"] if row else [])


@pytest.mark.parametrize(("effort", "row"), [("low", "low"), ("high", "high"), ("max", None)])
def test_a_model_in_two_rows_is_told_apart_by_its_effort(
    config: Path, effort: str, row: str | None
) -> None:
    strengths(
        config.parent / "agents",
        low="openai gpt low, anthropic small low",
        high="openai gpt high, anthropic opus high",
    )
    assert loaded(config, OWN.format("gpt", effort)).strength == row


TWO_KINDS = """
[light]
openai = { harness = "codex", model = "gpt", effort = "low" }
[strong]
anthropic = { harness = "claude", model = "opus", effort = "low" }
"""


@pytest.mark.parametrize(
    ("table", "error"),
    [
        ('strong = "opus"\n', "strong: expected one engine for each provider"),
        ("[strong]\n", "strong: expected one engine for each provider"),
        ('[strong]\nopenai = "gpt"\n', "strong.openai: expected a table of harness, model"),
        (
            '[strong]\nopenai = { harness = "codex", model = "gpt" }\n',
            "strong.openai: expected a table of harness, model",
        ),
        (
            '[strong]\nopenai = { harness = "other", model = "gpt", effort = "low" }\n',
            "strong.openai: unknown harness",
        ),
        (
            '[strong]\nopenai = { harness = "claude", model = "gpt", effort = "low" }\n',
            "strong.openai: its engine is on anthropic",
        ),
        (
            TWO_KINDS,
            "strong: names other providers than light",
        ),
    ],
)
def test_sync_refuses_a_table_it_cannot_place_by(
    config: Path, capsys: pytest.CaptureFixture[str], table: str, error: str
) -> None:
    save(config.parent / "agents/alder/agent.toml", OWN.format("gpt", "low"))
    (config.parent / "agents/strengths.toml").write_text(table)
    assert main(["sync", "--config", str(config)]) == 1
    printed = capsys.readouterr().err
    assert "strengths.toml: " in printed and error in printed
    assert not (config.parent / "bellhop.toml").exists()


def test_sync_refuses_a_row_that_does_not_exist(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    save(config.parent / "agents/alder/agent.toml", OWN.format("gpt", "low") + 'strength = "no"\n')
    assert main(["sync", "--config", str(config)]) == 1
    assert "strength: strengths.toml has no row 'no'" in capsys.readouterr().err


def test_every_sync_names_the_agents_without_a_row(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    save(config.parent / "agents/alder/agent.toml", OWN.format("gpt", "low"))
    save(config.parent / "agents/birch/agent.toml", OWN.format("other", "low"))
    assert main(["sync", "--config", str(config)]) == 0
    assert "No single row" not in capsys.readouterr().out
    strengths(config.parent / "agents", **ROWS)
    for _ in range(2):
        assert main(["sync", "--config", str(config)]) == 0
        assert "No single row of strengths.toml fits: birch." in capsys.readouterr().out


def out(config: Path, provider: str) -> None:
    take_out(Source(config, lambda: NOW), provider, UNTIL, "alder")


@pytest.fixture
def staffed(config: Path) -> Path:
    strengths(config.parent / "agents", **ROWS)
    for name in ("alder", "birch", "cedar"):
        save(config.parent / f"agents/{name}/agent.toml", OWN.format("gpt", "high"))
    save(config.parent / "agents/dusk/agent.toml", OWN.format("mini", "low"))
    sync_available(config, lambda: NOW)
    return config


def test_out_back_and_sync_all_place_again(staffed: Path) -> None:
    def moved() -> Counter[str]:
        return Counter(load(staffed.parent).moved.values())

    out(staffed, "openai")
    assert moved() == {"anthropic": 2, "router": 2}
    out(staffed, "router")
    assert moved() == {"anthropic": 4}
    bring_back(Source(staffed, lambda: NOW), "router")
    assert moved() == {"anthropic": 2, "router": 2}
    before = dict(load(staffed.parent).moved)
    save(staffed.parent / "agents/aaron/agent.toml", OWN.format("gpt", "high"))
    sync_available(staffed, lambda: NOW)
    after = load(staffed.parent).moved
    assert {name: after[name] for name in before} == before and "aaron" in after
    for name in [name for name, provider in after.items() if provider == "anthropic"]:
        shutil.rmtree(staffed.parent / "agents" / name)
    sync_available(staffed, lambda: NOW)
    assert moved().keys() == {"router"}
    sync_available(staffed, lambda: float(UNTIL))
    assert moved() == {}


@pytest.mark.parametrize("then", ["again", "sync"])
def test_a_run_cut_short_between_record_and_entries_ends_with_the_same_places(
    staffed: Path, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    out(staffed, "openai")
    out(staffed, "router")
    alone = (staffed.parent / "bellhop.toml").read_text()
    bring_back(Source(staffed, lambda: NOW), "router")
    expected = (staffed.parent / "bellhop.toml").read_text(), load(staffed.parent)
    out(staffed, "router")

    def full(*args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("slimemold.config.sync.replace_file", full)
        with pytest.raises(OSError, match="disk full"):
            bring_back(Source(staffed, lambda: NOW), "router")
    assert (staffed.parent / "bellhop.toml").read_text() == alone
    if then == "sync":
        sync_available(staffed, lambda: NOW)
    else:
        bring_back(Source(staffed, lambda: NOW), "router")
    assert ((staffed.parent / "bellhop.toml").read_text(), load(staffed.parent)) == expected
