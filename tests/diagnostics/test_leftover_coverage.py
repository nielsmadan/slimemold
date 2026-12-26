import json
from pathlib import Path

import pytest

from slimemold.diagnostics import leftover_coverage as coverage

EPISODE_ID = "a" * 32


def test_episode_requires_a_private_state_file(tmp_path: Path) -> None:
    path = tmp_path / coverage.STATE
    episode = coverage.Episode(10, 90, EPISODE_ID)
    coverage.save(path, episode)
    assert coverage.load(path) == episode
    path.chmod(0o644)
    with pytest.raises(ValueError, match=r"not a usable leftover-coverage-alerts\.json"):
        coverage.load(path)


@pytest.mark.parametrize(
    "invalid",
    [
        {"id": "not-a-key"},
        {"since": -1},
        {"last": 9},
        {"handled": "false"},
        {"since": True},
        {"last": False},
    ],
)
def test_invalid_episode_state_is_not_loaded(tmp_path: Path, invalid: dict[str, object]) -> None:
    path = tmp_path / coverage.STATE
    path.touch(mode=0o600)
    raw = json.dumps({"since": 10, "last": 90, "id": EPISODE_ID, "handled": False} | invalid)
    path.write_text(raw)
    with pytest.raises(ValueError, match="unreadable leftover coverage alert state"):
        coverage.load(path)
    assert path.read_text() == raw


def test_a_clock_rewind_restarts_the_count_without_changing_the_key() -> None:
    episode = coverage.Episode(10, 90, EPISODE_ID)
    assert coverage.advance(episode, 80) == coverage.Episode(80, 80, EPISODE_ID)


def test_incomplete_report_keeps_only_distinct_ordered_issue_codes() -> None:
    observation = coverage.incomplete(
        {
            "status": "partial",
            "issues": ["inventory_changed", "ambiguous_launch", "inventory_changed"],
        }
    )
    assert observation == coverage.Incomplete("partial", ("ambiguous_launch", "inventory_changed"))


@pytest.mark.parametrize(
    "issues",
    [[], ["inventory_changed"] * 33, ["invalid text\nfrom worker output"], [123]],
    ids=["empty", "over-limit", "arbitrary-text", "not-a-string"],
)
def test_incomplete_report_rejects_unusable_issue_codes(issues: list[object]) -> None:
    with pytest.raises(ValueError, match="invalid leftover coverage issue codes"):
        coverage.incomplete({"status": "unavailable", "issues": issues})
