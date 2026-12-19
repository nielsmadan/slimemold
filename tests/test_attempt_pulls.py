import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from dispatch_fixture import STAMP, Worker
from slimemold import attempt_drop, attempt_finish, attempt_members, attempt_readiness, claims, cli
from slimemold.attempt_finish import Completion, Dropped, FinishReport, Task, finish_attempt
from slimemold.attempt_pulls import claim_pull, claimed_pulls, pull_holder
from slimemold.dispatch import transaction
from slimemold.poll import Settings, load_settings

CONFIG = """
dev = "dev"
maintainer = "maintainer"
alerts_room = "alerts"

[repo."Example/Project"]
lead = "lead"
review = "author"

[repo."example/sibling"]
lead = "lead"
review = "author"

[repo."example/elsewhere"]
lead = "other-lead"
review = "author"

[repo."example/shared"]
owners = ["lead"]
review = "author"
"""
REPO = "Example/Project"
PULL = "https://github.com/example/project/pull/12"
NEXT = "https://github.com/example/project/pull/13"
ONE_HARNESS = pytest.mark.parametrize("worker", ["pi"], indirect=True)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    loaded = load_settings(path)
    assert loaded is not None
    return loaded


def acting(patch: pytest.MonkeyPatch, worker: Worker) -> None:
    for module in (attempt_finish, attempt_members, attempt_readiness):
        patch.setattr(module, "processes", lambda: worker.table)


@pytest.fixture
def ready(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> Worker:
    acting(monkeypatch, worker)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    return worker


def neighbour(ready: Worker, patch: pytest.MonkeyPatch) -> Worker:
    other = Worker(ready.directory, "pi", patch, task="other", first_process=(30, STAMP))
    acting(patch, other)
    assert other.check().state == "waiting"
    assert other.answer().state == "ready"
    return other


def held(worker: Worker, task: Task) -> frozenset[str]:
    with transaction(worker.directory, initialize=False) as db:
        return claimed_pulls(db, task)


def test_a_ready_attempt_claims_pull_requests_of_its_project_and_a_repeat_changes_nothing(
    ready: Worker, settings: Settings
) -> None:
    task = Task(ready.attempt, "project", "work", "lead")
    assert claim_pull(ready.directory, REPO, 12, settings, ready.call) == (task, True)
    assert claim_pull(ready.directory, "example/project", 12, settings, ready.call) == (task, False)
    assert claim_pull(ready.directory, REPO, 13, settings, ready.call) == (task, True)
    assert held(ready, task) == {PULL, NEXT}
    with transaction(ready.directory, initialize=False) as db:
        assert pull_holder(db, "EXAMPLE/project", 12) == task
        assert pull_holder(db, REPO, 99) is None
        assert db.execute("SELECT count(*) FROM attempt_pulls").fetchone() == (2,)


@ONE_HARNESS
def test_before_any_claim_an_attempt_holds_nothing(ready: Worker) -> None:
    assert held(ready, Task(ready.attempt, "project", "work", "lead")) == frozenset()
    with transaction(ready.directory, initialize=False) as db:
        assert pull_holder(db, REPO, 12) is None


@ONE_HARNESS
@pytest.mark.parametrize(
    ("slug", "message"),
    [
        ("example/sibling", "example/sibling is not the repository of this attempt's task"),
        ("example/elsewhere", "example/elsewhere is not the repository of this attempt's task"),
        ("example/shared", "example/shared is not the repository of this attempt's task"),
        ("example/unwatched", "example/unwatched is not a repository the poll watches"),
        ("someone-else/project", "someone-else/project is not a repository the poll watches"),
    ],
)
def test_only_a_pull_request_in_the_tasks_own_repository_can_be_claimed(
    ready: Worker, settings: Settings, slug: str, message: str
) -> None:
    task = claim_pull(ready.directory, REPO, 12, settings, ready.call)[0]
    with pytest.raises(ValueError, match=message):
        claim_pull(ready.directory, slug, 1, settings, ready.call)
    assert held(ready, task) == {PULL}


@ONE_HARNESS
def test_the_repository_named_like_the_project_must_also_belong_to_the_dispatching_lead(
    ready: Worker, tmp_path: Path
) -> None:
    path = tmp_path / "other.toml"
    path.write_text(CONFIG.replace('Project"]\nlead = "lead"', 'Project"]\nlead = "other-lead"'))
    theirs = load_settings(path)
    assert theirs is not None
    with pytest.raises(ValueError, match="Example/Project is not the repository of this attempt"):
        claim_pull(ready.directory, REPO, 12, theirs, ready.call)


@ONE_HARNESS
def test_a_pull_request_another_attempt_holds_is_refused_and_each_keeps_its_own(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = neighbour(ready, monkeypatch)
    theirs = claim_pull(other.directory, REPO, 12, settings, other.call)[0]
    assert theirs == Task(other.attempt, "project", "other", "lead")
    acting(monkeypatch, ready)
    with pytest.raises(ValueError, match="#12 is already claimed by the attempt for task other"):
        claim_pull(ready.directory, REPO, 12, settings, ready.call)
    mine = claim_pull(ready.directory, REPO, 13, settings, ready.call)[0]
    assert held(ready, theirs) == {PULL}
    assert held(ready, mine) == {NEXT}


@ONE_HARNESS
def test_a_caller_that_is_no_ready_attempt_claims_nothing(
    worker: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    acting(monkeypatch, worker)
    with pytest.raises(ValueError, match="caller does not own a ready dispatch attempt"):
        claim_pull(worker.directory, REPO, 12, settings, worker.call)


@ONE_HARNESS
def test_a_worker_whose_session_moved_claims_nothing_until_it_is_back(
    ready: Worker, settings: Settings
) -> None:
    task = Task(ready.attempt, "project", "work", "lead")
    ready.people[0]["route"] = None
    with pytest.raises(ValueError, match="different native session"):
        claim_pull(ready.directory, REPO, 12, settings, ready.call)
    assert held(ready, task) == frozenset()
    ready.people[0]["route"] = ready.sid
    assert claim_pull(ready.directory, REPO, 12, settings, ready.call) == (task, True)


def finish(worker: Worker) -> None:
    report = FinishReport("dropped", "Stopped by the lead.", {"decision": "d1"})
    finish_attempt(
        worker.directory, report, worker.call, lambda t: Completion(t, Dropped("lead", "d1"))
    )


@ONE_HARNESS
def test_a_finished_attempt_claims_nothing_new_and_does_not_close_its_neighbour(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = claim_pull(ready.directory, REPO, 12, settings, ready.call)[0]
    finish(ready)
    assert claim_pull(ready.directory, REPO, 12, settings, ready.call) == (task, False)
    with pytest.raises(ValueError, match="this attempt has finished; it cannot claim another"):
        claim_pull(ready.directory, REPO, 13, settings, ready.call)
    assert held(ready, task) == {PULL}
    other = neighbour(ready, monkeypatch)
    assert claim_pull(other.directory, REPO, 13, settings, other.call)[1] is True


@ONE_HARNESS
def test_an_attempt_its_lead_dropped_claims_nothing_new_and_does_not_close_its_neighbour(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = claim_pull(ready.directory, REPO, 12, settings, ready.call)[0]
    attempt_drop.record_drop(ready.directory, ready.attempt, "Withdrawn", lambda: "lead")
    with pytest.raises(ValueError, match="this attempt was dropped by its lead; it cannot claim"):
        claim_pull(ready.directory, REPO, 13, settings, ready.call)
    assert claim_pull(ready.directory, REPO, 12, settings, ready.call) == (task, False)
    other = neighbour(ready, monkeypatch)
    assert claim_pull(other.directory, REPO, 13, settings, other.call)[1] is True


@ONE_HARNESS
def test_a_claim_made_while_a_finish_looks_up_its_evidence_is_there_for_the_recheck(
    ready: Worker, settings: Settings
) -> None:
    task = Task(ready.attempt, "project", "work", "lead")

    def observe(found: Task) -> Completion:
        claim_pull(ready.directory, REPO, 13, settings, ready.call)
        return Completion(found, Dropped("lead", "d1"))

    report = FinishReport("dropped", "Stopped by the lead.", {"decision": "d1"})
    finish_attempt(ready.directory, report, ready.call, observe)
    assert held(ready, task) == {NEXT}


@pytest.fixture
def installed(ready: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Worker:
    config = tmp_path / "poll.toml"
    config.write_text(CONFIG)
    monkeypatch.setattr(cli, "clock_state_dir", lambda _: ready.directory)
    monkeypatch.setattr(cli, "poll_config_path", lambda: config)
    monkeypatch.setattr(attempt_readiness, "session_command", ready.call)
    return ready


@ONE_HARNESS
def test_shared_repo_claim_records_dispatcher_for_the_poll_and_accepts_the_merge(
    installed: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = cli.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["other", "lead"]'))
    path = installed.directory / claims.NAME
    claims.save(path, {REPO: {12: "lead"}, REPO.upper(): {13: "other"}})
    assert cli.main(["spore", "claim", NEXT]) == 1
    assert "already claimed by other" in capsys.readouterr().err
    task = Task(installed.attempt, "project", "work", "lead")
    assert held(installed, task) == frozenset()

    assert cli.main(["spore", "claim", PULL]) == 0
    assert cli.main(["spore", "claim", PULL]) == 0
    assert [json.loads(row)["status"] for row in capsys.readouterr().out.splitlines()] == [
        "claimed",
        "already-claimed",
    ]
    assert claims.load(path) == {REPO: {12: "lead"}, REPO.upper(): {13: "other"}}
    assert held(installed, task) == {PULL}

    monkeypatch.setattr(cli, "calling_agent", lambda: "lead")
    oid = "a" * 40
    reply = json.dumps({"state": "MERGED", "url": PULL, "mergeCommit": {"oid": oid}})

    monkeypatch.setattr(
        "slimemold.attempt_merges.subprocess.run",
        Mock(return_value=CompletedProcess([], 0, stdout=reply.encode())),
    )
    assert cli.main(["spore", "accept", installed.attempt, "--merged", PULL]) == 0
    assert cli.main(["spore", "finish", "--merged", PULL, oid, "--summary", "Verified."]) == 0


@ONE_HARNESS
def test_interrupted_owner_record_can_be_completed_by_the_same_attempt(
    installed: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = cli.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["other", "lead"]'))
    path = installed.directory / claims.NAME
    save = claims.save

    def interrupted(path: Path, data: claims.Claims) -> None:
        save(path, data)
        raise OSError("interrupted after recording the owner")

    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        assert cli.main(["spore", "claim", PULL]) == 1
    assert claims.load(path) == {REPO: {12: "lead"}}
    task = Task(installed.attempt, "project", "work", "lead")
    assert held(installed, task) == frozenset()
    assert cli.main(["spore", "claim", PULL]) == 0
    assert held(installed, task) == {PULL}


@ONE_HARNESS
def test_unlisted_dispatcher_cannot_claim_a_shared_repo(installed: Worker) -> None:
    config = cli.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["other", "another"]'))
    assert cli.main(["spore", "claim", PULL]) == 1
    assert held(installed, Task(installed.attempt, "project", "work", "lead")) == frozenset()


@ONE_HARNESS
def test_the_spore_claim_command_answers_with_the_attempt_and_the_canonical_repository(
    installed: Worker, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["spore", "claim", "https://github.com/Example/Project/pull/12/"]) == 0
    assert cli.main(["spore", "claim", PULL]) == 0
    first, again = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert first == {
        "attempt": installed.attempt,
        "repo": "example/project",
        "number": 12,
        "status": "claimed",
    }
    assert again == {**first, "status": "already-claimed"}


@ONE_HARNESS
@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("https://github.com/example/sibling/pull/1", "is not the repository of this attempt"),
        ("https://github.com/example/project/issues/1", "expected https://github.com/"),
    ],
)
def test_the_spore_claim_command_refuses_with_one_line_and_no_answer(
    installed: Worker, capsys: pytest.CaptureFixture[str], url: str, message: str
) -> None:
    assert cli.main(["spore", "claim", url]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith("slimemold spore claim: ") and message in printed.err
    assert len(printed.err.splitlines()) == 1


@ONE_HARNESS
def test_the_spore_claim_command_needs_the_poll_config(
    installed: Worker, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "poll_config_path", lambda: installed.directory / "absent.toml")
    assert cli.main(["spore", "claim", PULL]) == 1
    assert capsys.readouterr().err == (
        "slimemold spore claim: the poll is off, so no repository is known\n"
    )


@ONE_HARNESS
def test_the_documented_pr_claim_reaches_the_same_claim_for_a_repository_with_a_lead(
    installed: Worker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "clock_state_dir", lambda given: given or installed.directory)
    given = tmp_path / "given.toml"
    given.write_text(CONFIG.replace('sibling"]\nlead = "lead"', 'sibling"]\nlead = "other-lead"'))
    argv = ["pr", "claim", PULL, "--config", str(given), "--state-dir", str(tmp_path / "other")]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {
        "attempt": installed.attempt,
        "repo": "example/project",
        "number": 12,
        "status": "claimed",
    }
    assert cli.main(["spore", "claim", PULL]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already-claimed"
    sibling = "https://github.com/example/sibling/pull/1"
    assert cli.main(["pr", "claim", sibling, "--config", str(given)]) == 1
    assert capsys.readouterr().err == (
        "slimemold pr claim: pull requests in example/sibling belong to other-lead; only its "
        "dispatched worker claims one: example/sibling is not the repository of this attempt's "
        "task (project, dispatched by lead)\n"
    )


@ONE_HARNESS
def test_a_config_named_on_the_command_line_cannot_widen_what_a_worker_may_claim(
    installed: Worker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    strict = tmp_path / "installed.toml"
    strict.write_text(CONFIG.replace('Project"]\nlead = "lead"', 'Project"]\nlead = "other-lead"'))
    monkeypatch.setattr(cli, "poll_config_path", lambda: strict)
    assert cli.main(["pr", "claim", PULL, "--config", str(tmp_path / "poll.toml")]) == 1
    assert capsys.readouterr().err == (
        "slimemold pr claim: pull requests in example/project belong to lead; only its "
        "dispatched worker claims one: example/project is not the repository of this attempt's "
        "task (project, dispatched by lead)\n"
    )
