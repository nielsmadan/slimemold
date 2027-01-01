import json
import sqlite3
from contextlib import closing
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from fixtures.dispatch_fixture import STAMP, Worker
from fixtures.rules_fixture import Checkout, install_policy, sync_config
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.reviews import claims, github
from slimemold.reviews.poll import Settings, load_settings
from slimemold.spores import (
    attempt_accept,
    attempt_drop,
    attempt_exit,
    attempt_finish,
    attempt_members,
    attempt_opencode,
    attempt_readiness,
    attempt_retire,
    attempt_snapshot,
    attempt_start,
    failed_start,
    spore_list,
)
from slimemold.spores.attempt_finish import Completion, Dropped, FinishReport, Task, finish_attempt
from slimemold.spores.attempt_pulls import (
    Unavailable,
    claim_pull,
    claimed_pulls,
    pull_holder,
    require_unclaimed,
)
from slimemold.spores.dispatch import table_exists, transaction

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
REAL_CLAIM_EVIDENCE = github.claim_evidence
REPO = "Example/Project"
PULL = "https://github.com/example/project/pull/12"
NEXT = "https://github.com/example/project/pull/13"
ONE_HARNESS = pytest.mark.parametrize("worker", ["pi"], indirect=True)
PULL_PATH = ["repository", "pullRequest"]
NO_SUCH_PULL: dict[str, object] = {
    "data": {"repository": {"pullRequest": None}},
    "errors": [{"type": "NOT_FOUND", "path": PULL_PATH}],
}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    loaded = load_settings(path)
    assert loaded is not None
    return loaded


def acting(patch: pytest.MonkeyPatch, worker: Worker) -> None:
    for module in (attempt_finish, attempt_members, attempt_readiness):
        patch.setattr(module, "processes", lambda **_: worker.table)


@pytest.fixture
def ready(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> Worker:
    acting(monkeypatch, worker)
    with transaction(worker.directory, initialize=False) as db:
        db.execute(attempt_start.STARTS.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS "))
        db.execute(attempt_start.ROOTS.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS "))
        db.execute(
            "INSERT INTO attempt_starts VALUES (?, ?, ?, ?)",
            (worker.attempt, "worker", "pi", worker.attempt),
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?, ?, ?, ?)",
            (worker.attempt, "pi", 10, int(STAMP.timestamp())),
        )
    monkeypatch.setenv("GH_TOKEN", "fixture")
    monkeypatch.setattr(github, "claim_evidence", lambda *_: ("dev", "2026-01-02T00:00:00Z"))
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"
    return worker


def neighbour(ready: Worker, patch: pytest.MonkeyPatch) -> Worker:
    other = Worker(ready.directory, "pi", patch, task="other", first_process=(30, STAMP))
    acting(patch, other)
    with transaction(other.directory, initialize=False) as db:
        db.execute(
            "INSERT INTO attempt_starts VALUES (?, ?, ?, ?)",
            (other.attempt, "other", "pi", other.attempt),
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?, ?, ?, ?)",
            (other.attempt, "pi", 30, int(STAMP.timestamp())),
        )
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
    assert claim_pull(ready.directory, (REPO, 12), settings, ready.call) == (task, True)
    assert claim_pull(ready.directory, ("example/project", 12), settings, ready.call) == (
        task,
        False,
    )
    assert claim_pull(ready.directory, (REPO, 13), settings, ready.call) == (task, True)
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
    task = claim_pull(ready.directory, (REPO, 12), settings, ready.call)[0]
    with pytest.raises(ValueError, match=message):
        claim_pull(ready.directory, (slug, 1), settings, ready.call)
    assert held(ready, task) == {PULL}


@ONE_HARNESS
def test_ambiguous_project_names_refuse_the_claim(
    installed: Worker, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _cmd_common.poll_config_path()
    config.write_text(CONFIG + '[repo."other/PROJECT"]\nlead = "lead"\nreview = "author"\n')
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "two repositories are named project" in capsys.readouterr().err
    assert held(installed, Task(installed.attempt, "project", "work", "lead")) == frozenset()


@ONE_HARNESS
def test_a_pull_request_another_attempt_holds_is_refused_and_each_keeps_its_own(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = neighbour(ready, monkeypatch)
    theirs = claim_pull(other.directory, (REPO, 12), settings, other.call)[0]
    assert theirs == Task(other.attempt, "project", "other", "lead")
    acting(monkeypatch, ready)
    with pytest.raises(
        ValueError,
        match=(
            f"#12 is already claimed by the attempt for task other; "
            f"retire or drop attempt {other.attempt} first"
        ),
    ):
        claim_pull(ready.directory, (REPO, 12), settings, ready.call)
    mine = claim_pull(ready.directory, (REPO, 13), settings, ready.call)[0]
    assert held(ready, theirs) == {PULL}
    assert held(ready, mine) == {NEXT}


@ONE_HARNESS
def test_a_caller_that_is_no_ready_attempt_claims_nothing(
    worker: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    acting(monkeypatch, worker)
    with pytest.raises(ValueError, match="caller does not own a ready dispatch attempt"):
        claim_pull(worker.directory, (REPO, 12), settings, worker.call)


@ONE_HARNESS
def test_a_worker_whose_session_moved_claims_nothing_until_it_is_back(
    ready: Worker, settings: Settings
) -> None:
    task = Task(ready.attempt, "project", "work", "lead")
    ready.people[0]["route"] = None
    with pytest.raises(ValueError, match="different native session"):
        claim_pull(ready.directory, (REPO, 12), settings, ready.call)
    assert held(ready, task) == frozenset()
    ready.people[0]["route"] = ready.sid
    assert claim_pull(ready.directory, (REPO, 12), settings, ready.call) == (task, True)


def finish(worker: Worker) -> None:
    report = FinishReport("dropped", "Stopped by the lead.", {"decision": "d1"})
    finish_attempt(
        worker.directory, report, worker.call, lambda t: Completion(t, Dropped("lead", "d1"))
    )


@ONE_HARNESS
def test_a_finished_attempt_claims_nothing_new_and_does_not_close_its_neighbour(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = claim_pull(ready.directory, (REPO, 12), settings, ready.call)[0]
    finish(ready)
    assert claim_pull(ready.directory, (REPO, 12), settings, ready.call) == (task, False)
    with pytest.raises(ValueError, match="this attempt has finished; it cannot claim another"):
        claim_pull(ready.directory, (REPO, 13), settings, ready.call)
    assert held(ready, task) == {PULL}
    other = neighbour(ready, monkeypatch)
    assert claim_pull(other.directory, (REPO, 13), settings, other.call)[1] is True


@ONE_HARNESS
def test_an_attempt_its_lead_dropped_claims_nothing_new_and_does_not_close_its_neighbour(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = claim_pull(ready.directory, (REPO, 12), settings, ready.call)[0]
    attempt_drop.record_drop(ready.directory, ready.attempt, "Withdrawn", lambda: "lead")
    with pytest.raises(ValueError, match="this attempt was dropped by its lead; it cannot claim"):
        claim_pull(ready.directory, (REPO, 13), settings, ready.call)
    assert claim_pull(ready.directory, (REPO, 12), settings, ready.call) == (task, False)
    other = neighbour(ready, monkeypatch)
    assert claim_pull(other.directory, (REPO, 13), settings, other.call)[1] is True


@ONE_HARNESS
def test_a_claim_made_while_a_finish_looks_up_its_evidence_is_there_for_the_recheck(
    ready: Worker, settings: Settings
) -> None:
    task = Task(ready.attempt, "project", "work", "lead")

    def observe(found: Task) -> Completion:
        claim_pull(ready.directory, (REPO, 13), settings, ready.call)
        return Completion(found, Dropped("lead", "d1"))

    report = FinishReport("dropped", "Stopped by the lead.", {"decision": "d1"})
    finish_attempt(ready.directory, report, ready.call, observe)
    assert held(ready, task) == {NEXT}


@pytest.fixture
def installed(ready: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Worker:
    config = tmp_path / "poll.toml"
    config.write_text(CONFIG)
    monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda _: ready.directory)
    monkeypatch.setattr(_cmd_common, "poll_config_path", lambda: config)
    monkeypatch.setattr(attempt_readiness, "session_command", ready.call)
    return ready


@ONE_HARNESS
def test_shared_repo_refuses_an_existing_agent_claim(
    installed: Worker, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _cmd_common.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["other", "lead"]'))
    claims.save(installed.directory / claims.NAME, {REPO.upper(): {13: "other"}})
    assert cli.main(["spore", "claim", NEXT]) == 1
    assert "already claimed by an agent" in capsys.readouterr().err
    assert held(installed, Task(installed.attempt, "project", "work", "lead")) == frozenset()


@ONE_HARNESS
@pytest.mark.parametrize(
    "routing",
    ['lead = "other-lead"', 'owners = ["other", "lead"]', 'owners = ["other", "another"]'],
)
def test_claim_and_acceptance_follow_the_dispatcher(
    installed: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    routing: str,
) -> None:
    config = _cmd_common.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', routing))
    task = Task(installed.attempt, "project", "work", "lead")
    assert cli.main(["spore", "claim", PULL]) == 0
    assert cli.main(["spore", "claim", PULL]) == 0
    assert [json.loads(row)["status"] for row in capsys.readouterr().out.splitlines()] == [
        "claimed",
        "already-claimed",
    ]
    assert held(installed, task) == {PULL}
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "other")
    if routing.startswith("owners"):
        assert claims.load(installed.directory / claims.NAME) == {REPO: {12: "lead"}}
        url = f"https://github.com/{REPO}/pull/12"
        assert cli.main(["pr", "claim", url, "--config", str(config)]) == 1
        assert "already claimed by lead" in capsys.readouterr().err
    assert cli.main(["spore", "accept", installed.attempt, "--merged", PULL]) == 1
    assert "only the dispatching lead" in capsys.readouterr().err
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "lead")
    oid = "a" * 40
    reply = json.dumps({"state": "MERGED", "url": PULL, "mergeCommit": {"oid": oid}})

    monkeypatch.setattr(
        "slimemold.spores.attempt_merges.subprocess.run",
        Mock(return_value=CompletedProcess([], 0, stdout=reply.encode())),
    )
    assert cli.main(["spore", "accept", installed.attempt, "--merged", PULL]) == 0
    assert cli.main(["spore", "finish", "--merged", PULL, oid, "--summary", "Verified."]) == 0


@ONE_HARNESS
def test_interrupted_owner_record_can_be_completed_by_the_same_attempt(
    installed: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _cmd_common.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["other", "lead"]'))
    path = installed.directory / claims.NAME

    def interrupted(path: Path, data: claims.Claims) -> None:
        raise OSError("interrupted before recording the owner")

    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        assert cli.main(["spore", "claim", PULL]) == 1
    assert claims.load(path) == {}
    task = Task(installed.attempt, "project", "work", "lead")
    assert held(installed, task) == {PULL}
    assert cli.main(["spore", "claim", PULL]) == 0
    assert held(installed, task) == {PULL}
    assert claims.load(path) == {REPO: {12: "lead"}}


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
    monkeypatch.setattr(
        _cmd_common, "poll_config_path", lambda: installed.directory / "absent.toml"
    )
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
    monkeypatch.setattr(_cmd_common, "clock_state_dir", lambda given: given or installed.directory)
    xdg = tmp_path / "xdg"
    cfg = xdg / "slimemold" / "poll.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(CONFIG.replace('sibling"]\nlead = "lead"', 'sibling"]\nlead = "other-lead"'))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert cli.main(["pr", "claim", PULL]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "attempt": installed.attempt,
        "repo": "example/project",
        "number": 12,
        "status": "claimed",
    }
    assert cli.main(["spore", "claim", PULL]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already-claimed"
    sibling = "https://github.com/example/sibling/pull/1"
    assert cli.main(["pr", "claim", sibling]) == 1
    assert capsys.readouterr().err == (
        "slimemold pr claim: pull requests in example/sibling belong to other-lead; only a "
        "dispatched worker can claim one: example/sibling is not the repository of this attempt's "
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
    strict.write_text(CONFIG.replace("Example/Project", "other/Project"))
    monkeypatch.setattr(_cmd_common, "poll_config_path", lambda: strict)
    assert cli.main(["pr", "claim", PULL, "--config", str(tmp_path / "poll.toml")]) == 2
    assert "--config" in capsys.readouterr().err
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "example/project is not a repository the poll watches" in capsys.readouterr().err
    with transaction(installed.directory, initialize=False) as db:
        assert pull_holder(db, "example/project", 12) is None


@ONE_HARNESS
@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "author": {"login": "dev"},
                            "createdAt": "2025-12-31T23:59:59Z",
                        }
                    }
                }
            },
            "created before",
        ),
        (
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "author": {"login": "someone"},
                            "createdAt": "2026-01-02T00:00:00Z",
                        }
                    }
                }
            },
            "not opened",
        ),
        (
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "author": {"login": "DEV"},
                            "createdAt": "2026-01-02T00:00:00Z",
                        }
                    }
                }
            },
            "not opened",
        ),
        (
            {"data": {"repository": {"pullRequest": {"author": {"login": "dev"}}}}},
            "incomplete answer",
        ),
        ({"errors": [{}], "data": {"repository": {}}}, "incomplete answer"),
        (NO_SUCH_PULL, "GitHub found no pull request example/project#12\n"),
        ({"data": {"repository": {"pullRequest": None}}}, "incomplete answer"),
        (
            {
                "data": {"repository": None},
                "errors": [{"type": "NOT_FOUND", "path": ["repository"]}],
            },
            "incomplete answer",
        ),
        (
            NO_SUCH_PULL | {"errors": [{"type": "FORBIDDEN", "path": PULL_PATH}]},
            "incomplete answer",
        ),
        (
            NO_SUCH_PULL | {"errors": [{"type": "NOT_FOUND", "path": PULL_PATH}, {}]},
            "incomplete answer",
        ),
    ],
)
def test_claim_refusals_leave_both_stores_untouched(
    installed: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reply: dict[str, object],
    message: str,
) -> None:
    _cmd_common.poll_config_path().write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead"]'))
    path = installed.directory / claims.NAME
    claims.save(path, {REPO: {99: "lead"}})
    saved_claims = path.read_bytes()
    monkeypatch.setattr(github, "claim_evidence", REAL_CLAIM_EVIDENCE)
    monkeypatch.setattr(github, "post", lambda *_: json.dumps(reply).encode())
    before = (installed.directory / "dispatch.sqlite3").read_bytes()
    assert cli.main(["spore", "claim", PULL]) == 1
    out = capsys.readouterr()
    assert message in out.err
    assert out.out == ""
    assert (installed.directory / "dispatch.sqlite3").read_bytes() == before
    assert path.read_bytes() == saved_claims


@ONE_HARNESS
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (github.Unreachable("private detail"), "GitHub could not be reached; try again"),
        (
            ValueError("GitHub refused the query with HTTP 403"),
            "GitHub refused the query; try again",
        ),
    ],
)
def test_failed_query_changes_nothing(
    installed: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    message: str,
) -> None:
    def fail(*_: object) -> tuple[str, str]:
        raise error

    _cmd_common.poll_config_path().write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead"]'))
    path = installed.directory / claims.NAME
    claims.save(path, {REPO: {99: "lead"}})
    saved_claims = path.read_bytes()
    monkeypatch.setattr(github, "claim_evidence", fail)
    before = (installed.directory / "dispatch.sqlite3").read_bytes()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert capsys.readouterr().err == f"slimemold spore claim: {message}\n"
    assert (installed.directory / "dispatch.sqlite3").read_bytes() == before
    assert path.read_bytes() == saved_claims


@ONE_HARNESS
def test_network_runs_outside_both_locks_and_repeat_skips_network(
    installed: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _cmd_common.poll_config_path().write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead"]'))

    def check_locks(*_: object) -> tuple[str, str]:
        with (
            claims.locked(installed.directory, wait=False),
            closing(sqlite3.connect(installed.directory / "dispatch.sqlite3", timeout=0)) as db,
        ):
            db.execute("BEGIN EXCLUSIVE")
        return "dev", "2026-01-02T00:00:00Z"

    monkeypatch.setattr(github, "claim_evidence", check_locks)
    assert cli.main(["spore", "claim", PULL]) == 0

    def forbidden(*_: object) -> tuple[str, str]:
        raise AssertionError("network used on repeated claim")

    monkeypatch.setattr(github, "claim_evidence", forbidden)
    assert cli.main(["spore", "claim", PULL]) == 0
    assert [json.loads(row)["status"] for row in capsys.readouterr().out.splitlines()] == [
        "claimed",
        "already-claimed",
    ]


@ONE_HARNESS
def test_existing_owner_claim_refused_even_for_dispatcher(
    installed: Worker,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _cmd_common.poll_config_path().write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead"]'))
    path = installed.directory / claims.NAME
    claims.save(path, {REPO: {12: "lead"}})
    before_db = (installed.directory / "dispatch.sqlite3").read_bytes()
    before_claims = path.read_bytes()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "pull request is already claimed by an agent" in capsys.readouterr().err
    assert (installed.directory / "dispatch.sqlite3").read_bytes() == before_db
    assert path.read_bytes() == before_claims


@ONE_HARNESS
def test_another_owner_claiming_during_interruption_gets_findings(
    installed: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _cmd_common.poll_config_path().write_text(
        CONFIG.replace('lead = "lead"', 'owners = ["lead", "other"]')
    )
    path = installed.directory / claims.NAME

    def interrupted(*_: object) -> None:
        raise OSError("fixture interruption")

    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        assert cli.main(["spore", "claim", PULL]) == 1
    claims.save(path, {REPO: {12: "other"}})
    db_before = (installed.directory / "dispatch.sqlite3").read_bytes()
    claims_before = path.read_bytes()
    capsys.readouterr()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "another agent holds the pull request and gets its findings" in capsys.readouterr().err
    assert (installed.directory / "dispatch.sqlite3").read_bytes() == db_before
    assert path.read_bytes() == claims_before


@ONE_HARNESS
def test_real_query_contains_the_requested_pull_and_token(
    installed: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(github, "claim_evidence", REAL_CLAIM_EVIDENCE)
    seen: list[tuple[dict[str, object], str]] = []

    def post(body: bytes, token: str) -> bytes:
        seen.append((json.loads(body), token))
        return json.dumps(
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "author": {"login": "dev"},
                            "createdAt": "2026-01-02T00:00:00Z",
                        }
                    }
                }
            }
        ).encode()

    monkeypatch.setattr(github, "post", post)
    assert cli.main(["spore", "claim", PULL]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "claimed"
    assert seen[0][0]["variables"] == {"owner": "example", "name": "project", "number": 12}
    assert seen[0][1] == "fixture"


@ONE_HARNESS
def test_missing_start_and_token_refuse_with_actionable_reason(
    installed: Worker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with transaction(installed.directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_roots WHERE attempt_id=?", (installed.attempt,))
    before = (installed.directory / "dispatch.sqlite3").read_bytes()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "attempt start time is unavailable" in capsys.readouterr().err
    assert (installed.directory / "dispatch.sqlite3").read_bytes() == before
    with transaction(installed.directory, initialize=False) as db:
        db.execute(
            "INSERT INTO attempt_roots VALUES (?, ?, ?, ?)",
            (installed.attempt, "pi", 10, int(STAMP.timestamp())),
        )
    monkeypatch.delenv("GH_TOKEN")
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "GH_TOKEN_EXAMPLE or GH_TOKEN" in capsys.readouterr().err


@ONE_HARNESS
def test_changed_poll_configuration_refuses_without_writing(
    installed: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def evidence(*_: object) -> tuple[str, str]:
        _cmd_common.poll_config_path().write_text(CONFIG.replace('dev = "dev"', 'dev = "other"'))
        return "dev", "2026-01-02T00:00:00Z"

    monkeypatch.setattr(github, "claim_evidence", evidence)
    before = (installed.directory / "dispatch.sqlite3").read_bytes()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "poll configuration changed" in capsys.readouterr().err
    assert (installed.directory / "dispatch.sqlite3").read_bytes() == before
    assert not (installed.directory / claims.NAME).exists()


@ONE_HARNESS
def test_changed_config_blocks_interrupted_claim_recovery(
    installed: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _cmd_common.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead"]'))
    original_save, original_claimed = claims.save, claims.claimed

    def interrupted(*_: object) -> None:
        raise OSError("fixture interruption")

    monkeypatch.setattr(claims, "save", interrupted)
    assert cli.main(["spore", "claim", PULL]) == 1
    monkeypatch.setattr(claims, "save", original_save)
    before = (installed.directory / "dispatch.sqlite3").read_bytes()

    def change_config(
        settings: Settings, current: claims.Claims, slug: str, number: int, agent: str
    ) -> claims.Claims:
        result = original_claimed(settings, current, slug, number, agent)
        config.write_text(CONFIG)
        return result

    monkeypatch.setattr(claims, "claimed", change_config)
    capsys.readouterr()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "poll configuration changed" in capsys.readouterr().err
    assert (installed.directory / "dispatch.sqlite3").read_bytes() == before
    assert not (installed.directory / claims.NAME).exists()


@ONE_HARNESS
@pytest.mark.parametrize("ending", ["finished", "dropped"])
def test_closed_attempt_refuses_before_contacting_github(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    if ending == "finished":
        finish(ready)
    else:
        attempt_drop.record_drop(ready.directory, ready.attempt, "Withdrawn", lambda: "lead")

    def forbidden(*_: object) -> tuple[str, str]:
        raise AssertionError("a closed attempt contacted GitHub")

    monkeypatch.setattr(github, "claim_evidence", forbidden)
    with pytest.raises(ValueError, match="cannot claim another pull request"):
        claim_pull(ready.directory, (REPO, 12), settings, ready.call)


@ONE_HARNESS
def test_a_rules_install_between_reads_refuses_the_claim_once_and_a_retry_claims(
    installed: Worker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _cmd_common.poll_config_path()
    repo = tmp_path / "definitions-repo"
    (repo / "definitions").mkdir(parents=True)
    sync = sync_config(
        config.with_name("config.toml"), "definitions-repo/definitions", ["lead", "other-lead"]
    )
    install_policy(monkeypatch, tmp_path / "etc", ["lead", "other-lead"])
    rules = Checkout(repo, sync)
    rules.git("init", "-q")
    rules.source("poll.toml", CONFIG.encode())
    assert rules.pin(rules.commit()) == 0
    assert config.is_symlink()
    rules.source(
        "poll.toml",
        (CONFIG + '[repo."example/later"]\nlead = "lead"\nreview = "author"\n').encode(),
    )
    later = rules.commit()

    def install_between_reads(*_: object) -> tuple[str, str]:
        assert rules.pin(later) == 0
        return "dev", "2026-01-02T00:00:00Z"

    monkeypatch.setattr(github, "claim_evidence", install_between_reads)
    capsys.readouterr()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "poll configuration changed" in capsys.readouterr().err
    monkeypatch.setattr(github, "claim_evidence", lambda *_: ("dev", "2026-01-02T00:00:00Z"))
    assert cli.main(["spore", "claim", PULL]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "claimed"


def _add_worker(
    base: Worker,
    patch: pytest.MonkeyPatch,
    task_name: str,
    *,
    lead: str = "lead",
    pid: int = 30,
) -> Worker:
    other = Worker(base.directory, "pi", patch, task=task_name, first_process=(pid, STAMP))
    acting(patch, other)
    with transaction(other.directory, initialize=False) as db:
        if lead != "lead":
            db.execute("UPDATE requests SET lead=? WHERE receipt=?", (lead, other.receipt))
        db.execute(
            "INSERT INTO attempt_starts VALUES (?, ?, ?, ?)",
            (other.attempt, "worker", "pi", other.attempt),
        )
        db.execute(
            "INSERT INTO attempt_roots VALUES (?, ?, ?, ?)",
            (other.attempt, "pi", pid, int(STAMP.timestamp())),
        )
    assert other.check().state == "waiting"
    assert other.answer().state == "ready"
    return other


def _transfers(directory: Path) -> list[tuple[str, int, str, str]]:
    with transaction(directory, initialize=False, read_only=True) as db:
        return [
            (repo, number, src, dst)
            for repo, number, src, dst in db.execute(
                "SELECT repo, number, from_attempt_id, to_attempt_id "
                "FROM attempt_pull_transfers ORDER BY id"
            )
        ]


def _retire_running(worker: Worker, patch: pytest.MonkeyPatch, lead: str = "lead") -> None:
    patch.setattr(attempt_exit, "processes", lambda *, timeout=3: worker.table)
    retired = attempt_retire.retire(worker.directory, worker.attempt, lambda: lead)
    assert retired.exited_at is None


def _mock_merged_gh(patch: pytest.MonkeyPatch, url: str = PULL, oid: str = "a" * 40) -> str:
    reply = json.dumps({"state": "MERGED", "url": url, "mergeCommit": {"oid": oid}})
    patch.setattr(
        "slimemold.spores.attempt_merges.subprocess.run",
        Mock(return_value=CompletedProcess([], 0, stdout=reply.encode())),
    )
    return oid


@ONE_HARNESS
def test_retired_still_running_holder_transfers_to_successor_who_accepts_and_finishes(
    installed: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["spore", "claim", PULL]) == 0
    capsys.readouterr()
    _retire_running(installed, monkeypatch)

    successor = _add_worker(installed, monkeypatch, "successor", pid=30)
    monkeypatch.setattr(attempt_readiness, "session_command", successor.call)
    monkeypatch.setattr(github, "claim_evidence", lambda *_: ("dev", "2025-12-31T00:00:00Z"))
    assert cli.main(["spore", "claim", PULL]) == 0
    assert cli.main(["spore", "claim", PULL]) == 0
    first, repeat = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert (first["attempt"], first["status"]) == (successor.attempt, "claimed")
    assert repeat["status"] == "already-claimed"
    assert _transfers(installed.directory) == [
        ("example/project", 12, installed.attempt, successor.attempt)
    ]

    old_task = Task(installed.attempt, "project", "work", "lead")
    new_task = Task(successor.attempt, "project", "successor", "lead")
    assert held(installed, old_task) == frozenset()
    assert held(installed, new_task) == {PULL}

    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "lead")
    oid = _mock_merged_gh(monkeypatch)
    assert cli.main(["spore", "accept", successor.attempt, "--merged", PULL]) == 0
    assert cli.main(["spore", "finish", "--merged", PULL, oid, "--summary", "Merged."]) == 0


@ONE_HARNESS
def test_transfer_still_verifies_author_on_github(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim_pull(ready.directory, (REPO, 12), settings, ready.call)
    _retire_running(ready, monkeypatch)
    successor = _add_worker(ready, monkeypatch, "successor", pid=30)
    monkeypatch.setattr(github, "claim_evidence", lambda *_: ("someone", "2026-01-02T00:00:00Z"))
    with pytest.raises(ValueError, match="not opened by the configured dev account"):
        claim_pull(successor.directory, (REPO, 12), settings, successor.call)
    with transaction(ready.directory, initialize=False, read_only=True) as db:
        assert pull_holder(db, REPO, 12) == Task(ready.attempt, "project", "work", "lead")


@ONE_HARNESS
@pytest.mark.parametrize("finish_first", [False, True])
def test_dropped_holder_transfers_before_or_after_verified_dropped_finish(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch, finish_first: bool
) -> None:
    old_task = claim_pull(ready.directory, (REPO, 12), settings, ready.call)[0]
    decision = attempt_drop.record_drop(ready.directory, ready.attempt, "Withdrawn", lambda: "lead")
    drop_report = FinishReport("dropped", "Stopped.", {"decision": decision})
    if finish_first:
        finish_attempt(
            ready.directory,
            drop_report,
            ready.call,
            lambda t: Completion(t, Dropped("lead", decision)),
        )

    successor = _add_worker(ready, monkeypatch, "successor", pid=30)
    new_task, created = claim_pull(successor.directory, (REPO, 12), settings, successor.call)
    assert (new_task.attempt_id, created) == (successor.attempt, True)
    assert held(ready, old_task) == frozenset()
    assert held(ready, new_task) == {PULL}
    assert _transfers(ready.directory) == [
        ("example/project", 12, ready.attempt, successor.attempt)
    ]

    if not finish_first:
        acting(monkeypatch, ready)
        receipt = finish_attempt(
            ready.directory,
            drop_report,
            ready.call,
            lambda t: Completion(t, Dropped("lead", decision)),
        )
        assert receipt


@ONE_HARNESS
def test_dropped_holder_with_acceptance_stays_refused(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_task = claim_pull(ready.directory, (REPO, 12), settings, ready.call)[0]
    with transaction(ready.directory, initialize=False) as db:
        attempt_accept.save_acceptance(db, old_task, "merged", json.dumps({PULL: "a" * 40}))
    attempt_drop.record_drop(ready.directory, ready.attempt, "Withdrawn", lambda: "lead")
    successor = _add_worker(ready, monkeypatch, "successor", pid=30)
    with pytest.raises(ValueError, match="already accepted and cannot be transferred"):
        claim_pull(successor.directory, (REPO, 12), settings, successor.call)


@ONE_HARNESS
@pytest.mark.parametrize(
    "bad_report",
    [
        "{invalid",
        '{"outcome":"dropped","outcome":"dropped","summary":"ok","evidence":{"decision":"d"}}',
        json.dumps({"outcome": "dropped", "summary": " ", "evidence": {"decision": "d"}}),
        json.dumps({"outcome": "dropped", "summary": "ok\0x", "evidence": {"decision": "d"}}),
        json.dumps({"outcome": "dropped", "summary": "bad", "evidence": {"decision": "f" * 32}}),
        json.dumps({"outcome": "merged", "summary": "m", "evidence": {PULL: "a" * 40}}),
    ],
)
def test_dropped_holder_with_unverified_or_non_dropped_finish_stays_refused(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch, bad_report: str
) -> None:
    claim_pull(ready.directory, (REPO, 12), settings, ready.call)
    decision = attempt_drop.record_drop(ready.directory, ready.attempt, "Withdrawn", lambda: "lead")
    report = bad_report.replace('"d"', f'"{decision}"')
    with transaction(ready.directory, initialize=False) as db:
        db.execute(attempt_finish.SCHEMA)
        db.execute(
            "INSERT INTO attempt_finishes VALUES (?, ?, ?)", (ready.attempt, "1" * 32, report)
        )
    successor = _add_worker(ready, monkeypatch, "successor", pid=30)
    with pytest.raises(ValueError, match="finished without a verified drop"):
        claim_pull(successor.directory, (REPO, 12), settings, successor.call)


@ONE_HARNESS
def test_dropped_holder_with_conflicting_finishes_or_failed_start_retirement_stays_refused(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim_pull(ready.directory, (REPO, 12), settings, ready.call)
    successor = _add_worker(ready, monkeypatch, "successor", pid=30)
    with transaction(ready.directory, initialize=False) as db:
        db.execute(failed_start.SCHEMA)
        db.execute(
            "INSERT INTO attempt_failed_start_retirements"
            "(attempt_id, receipt, session, requested_at, exited_at, harness, launch) "
            "VALUES (?, ?, NULL, 1700000000, 1700000001, 'pi', '[]')",
            (ready.attempt, "3" * 32),
        )
    with pytest.raises(ValueError, match=f"retire or drop attempt {ready.attempt} first"):
        claim_pull(successor.directory, (REPO, 12), settings, successor.call)

    with transaction(ready.directory, initialize=False) as db:
        db.execute(
            "DELETE FROM attempt_failed_start_retirements WHERE attempt_id=?", (ready.attempt,)
        )
        db.execute(attempt_finish.SCHEMA)
        db.execute(attempt_opencode.SCHEMA)
        db.execute(attempt_opencode.FINISHES_SCHEMA)
        merged = json.dumps({"outcome": "merged", "summary": "m", "evidence": {PULL: "a" * 40}})
        db.execute(
            "INSERT INTO attempt_finishes VALUES (?, ?, ?)", (ready.attempt, "1" * 32, merged)
        )
        db.execute(
            "INSERT INTO attempt_opencode VALUES "
            "(?,?,?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,0,NULL)",
            (ready.attempt, str(ready.directory), 1, "c" * 32),
        )
        db.execute(
            "INSERT INTO attempt_opencode_finishes VALUES (?, ?, ?)",
            (ready.attempt, "2" * 32, merged),
        )
    with pytest.raises(ValueError, match="conflicting finish records"):
        claim_pull(successor.directory, (REPO, 12), settings, successor.call)


@ONE_HARNESS
def test_concurrent_holder_change_during_transfer_raises_unavailable(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim_pull(ready.directory, (REPO, 12), settings, ready.call)
    _retire_running(ready, monkeypatch)
    successor = _add_worker(ready, monkeypatch, "successor", pid=30)
    interloper = _add_worker(ready, monkeypatch, "interloper", pid=40)

    def race_holder(*_: object) -> tuple[str, str]:
        with transaction(ready.directory, initialize=False) as db:
            db.execute(
                "UPDATE attempt_pulls SET attempt_id=? WHERE repo=? AND number=12",
                (interloper.attempt, REPO.lower()),
            )
        return "dev", "2026-01-02T00:00:00Z"

    acting(monkeypatch, successor)
    monkeypatch.setattr(github, "claim_evidence", race_holder)
    with pytest.raises(Unavailable, match="claim changed during verification"):
        claim_pull(successor.directory, (REPO, 12), settings, successor.call)


@ONE_HARNESS
def test_transfer_rolls_back_when_before_insert_trigger_rejects_successor(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_task = claim_pull(ready.directory, (REPO, 12), settings, ready.call)[0]
    _retire_running(ready, monkeypatch)
    successor = _add_worker(ready, monkeypatch, "successor", pid=30)
    new_task = Task(successor.attempt, "project", "successor", "lead")
    with transaction(ready.directory, initialize=False) as db:
        attempt_accept.save_acceptance(db, new_task, "diagnosed", json.dumps({"k": ["v", "src"]}))
    with pytest.raises(sqlite3.IntegrityError, match="already accepted"):
        claim_pull(successor.directory, (REPO, 12), settings, successor.call)
    assert held(ready, old_task) == {PULL}
    assert held(ready, new_task) == frozenset()
    with transaction(ready.directory, initialize=False, read_only=True) as db:
        assert not table_exists(db, "attempt_pull_transfers")


@ONE_HARNESS
def test_chained_transfer_keeps_only_current_holder_in_active_views(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim_pull(ready.directory, (REPO, 12), settings, ready.call)
    _retire_running(ready, monkeypatch)

    second = _add_worker(ready, monkeypatch, "second", pid=30)
    claim_pull(second.directory, (REPO, 12), settings, second.call)
    attempt_drop.record_drop(second.directory, second.attempt, "Replaced", lambda: "lead")

    third = _add_worker(ready, monkeypatch, "third", pid=40)
    claim_pull(third.directory, (REPO, 12), settings, third.call)

    assert _transfers(ready.directory) == [
        ("example/project", 12, ready.attempt, second.attempt),
        ("example/project", 12, second.attempt, third.attempt),
    ]
    snap = attempt_snapshot.read_snapshot(ready.directory)
    assert snap is not None
    assert {row["attempt"]: row["pulls"] for row in snap["attempts"]} == {
        ready.attempt: [],
        second.attempt: [],
        third.attempt: [{"repo": "example/project", "number": 12}],
    }
    dispatches = spore_list.list_dispatches(ready.directory)["dispatches"]
    assert isinstance(dispatches, list)
    assert {row["attempt"]: row["pulls"] for row in dispatches} == {
        ready.attempt: [],
        second.attempt: [],
        third.attempt: [{"repo": "example/project", "number": 12}],
    }


@ONE_HARNESS
def test_lead_owned_transfer_checks_current_repo_lead_after_lead_change(
    ready: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim_pull(ready.directory, (REPO, 12), _settings(tmp_path), ready.call)
    _retire_running(ready, monkeypatch)

    changed_path = tmp_path / "changed.toml"
    changed_path.write_text(CONFIG.replace('lead = "lead"', 'lead = "new-lead"', 1))
    changed = load_settings(changed_path)
    assert changed is not None

    non_lead = _add_worker(ready, monkeypatch, "non-lead", lead="lead", pid=30)
    with pytest.raises(ValueError, match="only an attempt dispatched by new-lead can take over"):
        claim_pull(non_lead.directory, (REPO, 12), changed, non_lead.call)

    new_lead = _add_worker(ready, monkeypatch, "new-lead-task", lead="new-lead", pid=40)
    assert claim_pull(new_lead.directory, (REPO, 12), changed, new_lead.call)[1] is True
    assert _transfers(ready.directory) == [("example/project", 12, ready.attempt, new_lead.attempt)]


def _settings(tmp_path: Path) -> Settings:
    path = tmp_path / "poll.toml"
    path.write_text(CONFIG)
    loaded = load_settings(path)
    assert loaded is not None
    return loaded


@ONE_HARNESS
def test_shared_repo_transfer_rules_and_interrupted_claims_save_retry(
    installed: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _cmd_common.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead", "other"]', 1))
    path = installed.directory / claims.NAME
    assert cli.main(["spore", "claim", PULL]) == 0
    _retire_running(installed, monkeypatch)

    other_worker = _add_worker(installed, monkeypatch, "other-task", lead="other", pid=30)
    monkeypatch.setattr(attempt_readiness, "session_command", other_worker.call)
    capsys.readouterr()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "already claimed by an agent" in capsys.readouterr().err

    same_lead = _add_worker(installed, monkeypatch, "same-lead-task", lead="lead", pid=40)
    monkeypatch.setattr(attempt_readiness, "session_command", same_lead.call)
    claims.save(path, {REPO.upper(): {12: "lead"}})
    assert cli.main(["spore", "claim", PULL]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "claimed"
    assert claims.load(path) == {REPO.upper(): {12: "lead"}}
    assert _transfers(installed.directory) == [
        ("example/project", 12, installed.attempt, same_lead.attempt)
    ]

    _retire_running(same_lead, monkeypatch)
    path.unlink()
    non_owner = _add_worker(installed, monkeypatch, "non-owner", lead="outsider", pid=45)
    monkeypatch.setattr(attempt_readiness, "session_command", non_owner.call)
    shared_settings = load_settings(config)
    assert shared_settings is not None
    with pytest.raises(ValueError, match="only an attempt dispatched by an owner of"):
        claim_pull(installed.directory, (REPO, 12), shared_settings, non_owner.call)


@ONE_HARNESS
def test_shared_repo_transfer_retries_after_interrupted_claims_save(
    installed: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _cmd_common.poll_config_path()
    config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead", "other"]', 1))
    path = installed.directory / claims.NAME
    assert cli.main(["spore", "claim", PULL]) == 0
    _retire_running(installed, monkeypatch)
    path.unlink()
    third = _add_worker(installed, monkeypatch, "third-task", lead="lead", pid=50)
    monkeypatch.setattr(attempt_readiness, "session_command", third.call)

    def interrupted(*_: object) -> None:
        raise OSError("interrupted before claims save")

    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        assert cli.main(["spore", "claim", PULL]) == 1
    assert not path.exists()
    assert _transfers(installed.directory) == [
        ("example/project", 12, installed.attempt, third.attempt)
    ]
    capsys.readouterr()
    assert cli.main(["spore", "claim", PULL]) == 0
    assert claims.load(path) == {REPO: {12: "lead"}}
    assert len(_transfers(installed.directory)) == 1

    _retire_running(third, monkeypatch)
    path.unlink()
    fourth = _add_worker(installed, monkeypatch, "fourth-task", lead="lead", pid=60)
    monkeypatch.setattr(attempt_readiness, "session_command", fourth.call)
    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        assert cli.main(["spore", "claim", PULL]) == 1
    claims.save(path, {REPO: {12: "other"}})
    before_claims = path.read_bytes()
    capsys.readouterr()
    assert cli.main(["spore", "claim", PULL]) == 1
    assert "another agent holds the pull request and gets its findings" in capsys.readouterr().err
    assert path.read_bytes() == before_claims


@ONE_HARNESS
def test_require_unclaimed_allows_transferable_holders_and_refuses_active_or_accepted(
    ready: Worker, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim_pull(ready.directory, (REPO, 12), settings, ready.call)
    with pytest.raises(ValueError, match=f"retire or drop attempt {ready.attempt} first"):
        require_unclaimed(ready.directory, REPO, 12, "other")

    _retire_running(ready, monkeypatch)
    require_unclaimed(ready.directory, REPO, 12, "other")

    shared_cfg = ready.directory / "shared-poll.toml"
    shared_cfg.write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead", "other"]', 1))
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "other")
    assert (
        cli.main(
            [
                "pr",
                "claim",
                f"https://github.com/{REPO}/pull/12",
                "--config",
                str(shared_cfg),
                "--state-dir",
                str(ready.directory),
            ]
        )
        == 0
    )
    assert claims.load(ready.directory / claims.NAME) == {REPO: {12: "other"}}

    accepted = _add_worker(ready, monkeypatch, "accepted", pid=30)
    accepted_task = claim_pull(accepted.directory, (REPO, 13), settings, accepted.call)[0]
    with transaction(ready.directory, initialize=False) as db:
        attempt_accept.save_acceptance(db, accepted_task, "merged", json.dumps({NEXT: "a" * 40}))
    attempt_drop.record_drop(ready.directory, accepted.attempt, "Withdrawn", lambda: "lead")
    with pytest.raises(ValueError, match="already accepted and cannot be transferred"):
        require_unclaimed(ready.directory, REPO, 13, "other")

    dropped = _add_worker(ready, monkeypatch, "dropped", pid=40)
    claim_pull(dropped.directory, ("example/project", 14), settings, dropped.call)
    decision = attempt_drop.record_drop(
        ready.directory, dropped.attempt, "Withdrawn", lambda: "lead"
    )
    require_unclaimed(ready.directory, REPO, 14, "other")
    finish_attempt(
        ready.directory,
        FinishReport("dropped", "Stopped.", {"decision": decision}),
        dropped.call,
        lambda t: Completion(t, Dropped("lead", decision)),
    )
    require_unclaimed(ready.directory, REPO, 14, "other")


@ONE_HARNESS
def test_rollback_contract_after_retired_and_dropped_finished_transfers(
    installed: Worker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["spore", "claim", PULL]) == 0
    _retire_running(installed, monkeypatch)

    second = _add_worker(installed, monkeypatch, "second", pid=30)
    monkeypatch.setattr(attempt_readiness, "session_command", second.call)
    assert cli.main(["spore", "claim", PULL]) == 0
    assert cli.main(["spore", "claim", NEXT]) == 0
    decision = attempt_drop.record_drop(second.directory, second.attempt, "Stopped", lambda: "lead")
    finish_attempt(
        second.directory,
        FinishReport("dropped", "Done.", {"decision": decision}),
        second.call,
        lambda t: Completion(t, Dropped("lead", decision)),
    )

    third = _add_worker(installed, monkeypatch, "third", pid=40)
    monkeypatch.setattr(attempt_readiness, "session_command", third.call)
    assert cli.main(["spore", "claim", PULL]) == 0
    assert cli.main(["spore", "claim", NEXT]) == 0

    with transaction(installed.directory, initialize=False, read_only=True) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute(
            "SELECT repo, number FROM attempt_pulls WHERE attempt_id=? ORDER BY repo, number",
            (third.attempt,),
        ).fetchall() == [("example/project", 12), ("example/project", 13)]
        assert db.execute(
            "SELECT a.attempt_id, q.project, q.task, q.lead FROM attempt_pulls p "
            "JOIN attempts a USING(attempt_id) JOIN requests q USING(receipt) "
            "WHERE p.repo=? AND p.number=?",
            ("example/project", 12),
        ).fetchone() == (third.attempt, "project", "third", "lead")
        assert db.execute(
            "SELECT decision, reason FROM attempt_drops WHERE attempt_id=?", (second.attempt,)
        ).fetchone() == (decision, "Stopped")
        assert (
            db.execute(
                "SELECT report FROM attempt_finishes WHERE attempt_id=?", (second.attempt,)
            ).fetchone()
            is not None
        )
        assert attempt_snapshot.pull_claims(db) == {
            third.attempt: [
                {"repo": "example/project", "number": 12},
                {"repo": "example/project", "number": 13},
            ]
        }

    capsys.readouterr()
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda: "lead")
    oid_12, oid_13 = "a" * 40, "b" * 40
    replies = {
        "12": json.dumps({"state": "MERGED", "url": PULL, "mergeCommit": {"oid": oid_12}}).encode(),
        "13": json.dumps({"state": "MERGED", "url": NEXT, "mergeCommit": {"oid": oid_13}}).encode(),
    }
    monkeypatch.setattr(
        "slimemold.spores.attempt_merges.subprocess.run",
        lambda args, **_: CompletedProcess([], 0, stdout=replies[args[3]]),
    )
    assert cli.main(["spore", "accept", third.attempt, "--merged", PULL, "--merged", NEXT]) == 0
    assert (
        cli.main(
            [
                "spore",
                "finish",
                "--merged",
                PULL,
                oid_12,
                "--merged",
                NEXT,
                oid_13,
                "--summary",
                "Merged both.",
            ]
        )
        == 0
    )
