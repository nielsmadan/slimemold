import json
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold import claims
from slimemold.cli import main
from slimemold.launch_records import AGENT
from slimemold.poll import (
    Pull,
    Repo,
    RepoMemory,
    Seen,
    Snapshot,
    load_settings,
    survey,
    with_claims,
)

CONFIG = """
dev = "dev"
review = "rev"
niels = "niels"
alerts_room = "alerts"

[reviewers]
enki = ["brigid"]
brigid = ["enki"]
lead = ["enki"]

[repo."o/shared"]
owners = ["enki", "brigid"]

[repo."o/project"]
lead = "lead"
"""
URL = "https://github.com/o/shared/pull/7"


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    return path


def run(config: Path, state: Path, url: str = URL) -> int:
    return main(["pr", "claim", url, "--config", str(config), "--state-dir", str(state)])


def test_a_claim_records_the_calling_agent_once(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv(AGENT, "enki")
    assert run(config, state) == 0
    assert run(config, state, URL + "/") == 0
    assert run(config, state, "https://github.com/o/shared/pull/12") == 0
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["status"], line["repo"], line["number"], line["agent"]) for line in printed] == [
        ("claimed", "o/shared", 7, "enki"),
        ("already-claimed", "o/shared", 7, "enki"),
        ("claimed", "o/shared", 12, "enki"),
    ]
    assert claims.load(state / claims.NAME) == {"o/shared": {7: "enki", 12: "enki"}}
    assert (state / claims.NAME).stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    "case",
    [
        ("brigid", URL, "o/shared#7 is already claimed by enki"),
        ("enki", "https://github.com/o/project/pull/3", "belong to lead; nothing to claim"),
        ("enki", "https://github.com/o/other/pull/3", "o/other is not a repository the poll"),
        ("enki", "https://github.com/o/shared/pull/0", "expected https://github.com/"),
        ("enki", "https://example.com/o/shared/pull/7", "expected https://github.com/"),
        ("enki", URL + "/files", "expected https://github.com/"),
        ("", "https://github.com/o/shared/pull/8", "does not name a fleet agent"),
        ("Not A Name", "https://github.com/o/shared/pull/8", "does not name a fleet agent"),
    ],
)
def test_a_claim_is_refused_and_changes_nothing(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[str, str, str],
) -> None:
    agent, url, message = case
    state = tmp_path / "state"
    monkeypatch.setenv(AGENT, "enki")
    assert run(config, state) == 0
    before = (state / claims.NAME).read_text()
    capsys.readouterr()
    monkeypatch.setenv(AGENT, agent)
    assert run(config, state, url) == 1
    printed = capsys.readouterr()
    assert message in printed.err and printed.out == ""
    assert (state / claims.NAME).read_text() == before


def test_a_claim_needs_the_poll_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(AGENT, "enki")
    assert run(tmp_path / "poll.toml", tmp_path / "state") == 1
    assert "the poll is off" in capsys.readouterr().err
    assert not (tmp_path / "state" / claims.NAME).exists()


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        '{"o/shared": {"x": "enki"}}',
        '{"o/shared": {"7": 3}}',
        '{"o/shared": {"7": "Not A Name"}}',
        '{"o/shared": {"-7": "enki"}}',
        "{",
    ],
)
def test_unreadable_claims_stop_a_claim_and_are_left_alone(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    text: str,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / claims.NAME).write_text(text)
    monkeypatch.setenv(AGENT, "enki")
    assert run(config, state) == 1
    assert (state / claims.NAME).read_text() == text
    assert main(["poll", "--config", str(config), "--state-dir", str(state)]) == 1
    assert capsys.readouterr().out == ""


def test_a_claim_gives_memory_its_agent_and_keeps_the_rest() -> None:
    memory = RepoMemory(pulls={7: Seen(red_head="h1"), 8: Seen(agent="brigid")})
    assert with_claims(memory, {7: "enki", 9: "enki"}).pulls == {
        7: Seen(agent="enki", red_head="h1"),
        8: Seen(agent="brigid"),
        9: Seen(agent="enki"),
    }


def test_the_preview_routes_a_claimed_pull_request(config: Path) -> None:
    settings = load_settings(config)
    assert settings is not None
    red = Pull(7, "dev", False, "h1", "FAILURE", "MERGEABLE", frozenset(), ())

    def read(repo: Repo) -> Snapshot:
        pulls = (red, replace(red, number=8)) if repo.slug == "o/shared" else ()
        return Snapshot("m1", "SUCCESS", None, pulls, ())

    lines, _ = survey(settings, read, RuntimeError, lambda: False, {"o/shared": {7: "enki"}})
    assert [(line["kind"], line["number"], line["to"]) for line in lines] == [
        ("red", 7, ["enki"]),
        ("unclaimed", 8, []),
    ]
