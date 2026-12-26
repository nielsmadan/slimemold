import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold.cli import main
from slimemold.commands import common as _cmd_common
from slimemold.reviews import claims
from slimemold.reviews.poll import (
    Known,
    Pull,
    Repo,
    RepoMemory,
    Seen,
    Snapshot,
    load_settings,
    observe,
    survey,
    with_claims,
)
from slimemold.spores import attempt_pulls
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction

CONFIG = """
dev = "dev"
review = "rev"
maintainer = "maintainer"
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


def calling(monkeypatch: pytest.MonkeyPatch, agent: str | None) -> None:
    def named() -> str:
        if agent is None:
            raise ValueError("no fleet agent's session is calling (fixture)")
        return agent

    monkeypatch.setattr(_cmd_common, "calling_agent", named)


def run(config: Path, state: Path, url: str = URL) -> int:
    return main(["pr", "claim", url, "--config", str(config), "--state-dir", str(state)])


def test_a_claim_records_the_calling_agent_once(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "state"
    calling(monkeypatch, "enki")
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
        (
            "enki",
            "https://github.com/o/project/pull/3",
            "belong to lead; only a dispatched worker can claim one: no dispatch attempt is on record",
        ),
        ("enki", "https://github.com/o/other/pull/3", "o/other is not a repository the poll"),
        ("enki", "https://github.com/o/shared/pull/0", "expected https://github.com/"),
        ("enki", "https://example.com/o/shared/pull/7", "expected https://github.com/"),
        ("enki", URL + "/files", "expected https://github.com/"),
        (None, "https://github.com/o/shared/pull/8", "no fleet agent's session is calling"),
    ],
)
def test_a_claim_is_refused_and_changes_nothing(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[str | None, str, str],
) -> None:
    agent, url, message = case
    state = tmp_path / "state"
    monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda given: given or state)
    monkeypatch.setattr(_cmd_common, "poll_config_path", lambda: config)
    calling(monkeypatch, "enki")
    assert run(config, state) == 0
    before = (state / claims.NAME).read_text()
    capsys.readouterr()
    calling(monkeypatch, agent)
    assert run(config, state, url) == 1
    printed = capsys.readouterr()
    assert message in printed.err and printed.out == ""
    assert (state / claims.NAME).read_text() == before


def test_a_claim_needs_the_poll_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calling(monkeypatch, "enki")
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
    calling(monkeypatch, "enki")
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

    lines, _ = survey(settings, read, RuntimeError, lambda: False, Known({"o/shared": {7: "enki"}}))
    assert [(line["kind"], line["number"], line["to"]) for line in lines] == [
        ("red", 7, ["enki"]),
        ("unclaimed", 8, []),
    ]


class Bound:
    agent = "enki"


def test_the_calling_agent_comes_from_the_bound_session(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []

    def caller(db: Path, pid: int, table: object) -> Bound:
        asked.append((db, pid, table))
        return Bound()

    monkeypatch.setenv("XDG_STATE_HOME", "/state")
    monkeypatch.setattr(_cmd_common, "processes", lambda: {1: "table"})
    monkeypatch.setattr(_cmd_common, "caller", caller)
    assert _cmd_common.calling_agent() == "enki"
    assert asked == [(Path("/state/bellhop/bellhop.sqlite"), os.getpid(), {1: "table"})]


@pytest.mark.parametrize("agent", ["Not A Name", "", None])
def test_a_bound_session_without_a_usable_name_is_refused(
    monkeypatch: pytest.MonkeyPatch, agent: object
) -> None:
    bound = Bound()
    bound.agent = agent  # type: ignore[assignment]
    monkeypatch.setattr(_cmd_common, "processes", dict)
    monkeypatch.setattr(_cmd_common, "caller", lambda *_: bound)
    with pytest.raises(ValueError, match="no usable name"):
        _cmd_common.calling_agent()


def test_outside_a_fleet_session_there_is_no_calling_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    with pytest.raises(ValueError, match="no fleet agent's session is calling"):
        _cmd_common.calling_agent()


def test_a_claimed_pull_request_without_a_reviewer_stays_visible(config: Path) -> None:
    settings = load_settings(config)
    assert settings is not None
    waiting = Pull(7, "dev", False, "h1", "SUCCESS", "MERGEABLE", frozenset(), ())
    snapshot = Snapshot("m1", "SUCCESS", None, (waiting,), ())
    shared = next(repo for repo in settings.repos if repo.slug == "o/shared")
    memory = with_claims(RepoMemory(), {7: "implementer-1"})
    first = observe(settings, shared, memory, {}, snapshot)
    assert [(e.kind, e.number, e.to) for e in first.events] == [("no-reviewer", 7, ())]
    again = observe(settings, shared, first.memory, {}, snapshot)
    assert [e.kind for e in again.events] == ["no-reviewer"]
    mapped = replace(settings, reviewers={**settings.reviewers, "implementer-1": ("enki",)})
    routed = observe(mapped, shared, again.memory, {}, snapshot)
    assert [(e.kind, e.to) for e in routed.events] == [("review", ("enki",))]
    unmapped = observe(
        settings, shared, routed.memory, {}, replace(snapshot, pulls=(replace(waiting, head="h2"),))
    )
    assert [e.kind for e in unmapped.events] == ["no-reviewer"]


def test_a_poll_that_is_off_does_not_read_claims(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / claims.NAME).write_text("{")
    assert main(["poll", "--config", str(tmp_path / "poll.toml"), "--state-dir", str(state)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"


def test_pr_claim_refuses_pull_held_by_dispatch_attempt_or_unreadable_dispatch_store(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    receipt = record_request(state, Request("shared", "work", "enki", "native", "Synthetic"))
    attempt = begin_attempt(state, receipt).id
    with transaction(state, initialize=False) as db:
        db.execute(attempt_pulls.SCHEMA)
        db.execute("INSERT INTO attempt_pulls VALUES ('o/shared', 7, ?)", (attempt,))

    calling(monkeypatch, "brigid")
    assert run(config, state, URL) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "o/shared#7 is already claimed by the attempt for task work" in out.err
    assert not (state / claims.NAME).exists()

    calling(monkeypatch, "enki")
    assert run(config, state, URL) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "claimed"
    assert claims.load(state / claims.NAME) == {"o/shared": {7: "enki"}}
    assert run(config, state, URL) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already-claimed"

    (state / "dispatch.sqlite3").write_text("not a sqlite database")
    before = (state / claims.NAME).read_text()
    for caller_name in ("brigid", "enki"):
        calling(monkeypatch, caller_name)
        assert run(config, state, "https://github.com/o/shared/pull/8") == 1
        out = capsys.readouterr()
        assert out.out == ""
        assert "cannot check dispatched pull request claims" in out.err
        assert (state / claims.NAME).read_text() == before
