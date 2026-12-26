import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from fixtures.dispatch_fixture import Worker
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.spores import accept_merges, attempt_drop, attempt_pulls
from slimemold.spores.attempt_finish import PullRequests
from slimemold.spores.dispatch import transaction

PULL = "https://github.com/example/project/pull/12"
SECOND = "https://github.com/example/project/pull/13"
PROOF = {PULL: "a" * 40, SECOND: "b" * 40}


@pytest.fixture
def ready(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> Worker:
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    with transaction(worker.directory, initialize=False) as db:
        db.execute(attempt_pulls.SCHEMA)
        db.executemany(
            "INSERT INTO attempt_pulls VALUES(?,?,?)",
            [("example/project", n, worker.attempt) for n in (12, 13)],
        )
    monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda _: worker.directory)
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "lead")
    return worker


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "poll.toml"
    path.write_text(
        'dev="dev"\nmaintainer="owner"\nalerts_room="alerts"\n'
        '[repo."example/project"]\nlead="lead"\nreview="author"\n'
    )
    monkeypatch.setattr(_cmd_common, "poll_config_path", lambda: path)
    return path


def test_accepts_all_claims_and_recovers_without_github(
    ready: Worker, config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    observe = Mock(return_value=PullRequests(frozenset(PROOF), PROOF))
    monkeypatch.setattr(accept_merges, "observe_merged", observe)
    args = ["spore", "accept", ready.attempt]
    assert cli.main([*args, "--merged", PULL]) == 1
    assert "must match all" in capsys.readouterr().err
    assert cli.main([*args, "--merged", PULL, "--merged", PULL + "/"]) == 1
    assert "distinct" in capsys.readouterr().err
    urls = [
        "--merged",
        SECOND,
        "--merged",
        PULL.replace("example/project", "Example/Project") + "/",
    ]
    with monkeypatch.context() as patch:
        patch.setattr(_cmd_common, "calling_agent", lambda: "other")
        assert cli.main([*args, *urls]) == 1
        assert "only the dispatching lead" in capsys.readouterr().err
    observe.assert_not_called()
    assert cli.main([*args, *urls]) == 0
    accepted = json.loads(capsys.readouterr().out)
    config.unlink()
    assert cli.main([*args, "--merged", PULL, "--merged", SECOND]) == 0
    assert json.loads(capsys.readouterr().out) == accepted
    assert observe.call_count == 1
    with transaction(ready.directory, initialize=False) as db:
        [(who, when, outcome, saved)] = db.execute(
            "SELECT lead,accepted_at,outcome,evidence FROM attempt_acceptances"
        )
    assert (who, when, outcome, json.loads(saved)) == (
        "lead",
        accepted["accepted_at"],
        "merged",
        PROOF,
    )


@pytest.mark.parametrize("change", ["claim", "drop", "binding", "config"])
def test_observation_releases_writer_and_rechecks_before_saving(
    ready: Worker, config: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    lead = "lead"

    def intervene(*_args: object) -> PullRequests:
        nonlocal lead
        if change == "drop":
            attempt_drop.record_drop(ready.directory, ready.attempt, "withdrawn", lambda: lead)
        elif change == "claim":
            with transaction(ready.directory, initialize=False, timeout=0) as db:
                db.execute(
                    "INSERT INTO attempt_pulls VALUES(?,?,?)",
                    ("example/project", 14, ready.attempt),
                )
        elif change == "config":
            config.write_text(config.read_text().replace('lead="lead"', 'lead="new"'))
        else:
            lead = "other"
        return PullRequests(frozenset(PROOF), PROOF)

    monkeypatch.setattr(accept_merges, "observe_merged", intervene)
    with pytest.raises(
        ValueError, match=r"dropped|must match all|calling lead changed|configuration changed"
    ):
        accept_merges.accept_merges(
            ready.directory, ready.attempt, list(PROOF), lambda: lead, config
        )
    with transaction(ready.directory, initialize=False) as db:
        assert not attempt_pulls.exists(db, "attempt_acceptances")


def test_a_rebound_caller_cannot_recover_the_historical_acceptance(
    ready: Worker, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observe = Mock(return_value=PullRequests(frozenset(PROOF), PROOF))
    monkeypatch.setattr(accept_merges, "observe_merged", observe)
    accept_merges.accept_merges(ready.directory, ready.attempt, list(PROOF), lambda: "lead", config)
    config.unlink()
    caller = Mock(side_effect=["lead", "other"])
    with pytest.raises(ValueError, match="calling lead changed"):
        accept_merges.accept_merges(ready.directory, ready.attempt, list(PROOF), caller, config)
    assert observe.call_count == 1


def test_configuration_revision_belongs_to_the_file_actually_opened(
    ready: Worker, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = config.with_name("active.toml")
    reassigned = config.with_name("reassigned.toml")
    reassigned.write_text(config.read_text().replace('lead="lead"', 'lead="other"'))
    link.symlink_to(reassigned)
    original_open = Path.open

    def swap_for_read(path: Path, mode: str = "r", **kwargs: str | None) -> object:
        assert path == link
        link.unlink()
        link.symlink_to(config)
        try:
            return original_open(link, mode, encoding=kwargs.get("encoding"))
        finally:
            link.unlink()
            link.symlink_to(reassigned)

    monkeypatch.setattr(Path, "open", swap_for_read)
    monkeypatch.setattr(
        accept_merges, "observe_merged", Mock(return_value=PullRequests(frozenset(PROOF), PROOF))
    )
    with pytest.raises(ValueError, match="configuration changed"):
        accept_merges.accept_merges(
            ready.directory, ready.attempt, list(PROOF), lambda: "lead", link
        )
