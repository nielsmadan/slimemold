import json
import os
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll as _cmd_poll
from slimemold.commands import spores as _cmd_spores
from slimemold.reviews import claims, github, poll_memory
from slimemold.reviews.poll import Merge, RepoMemory, Snapshot, load_settings
from slimemold.reviews.poll_memory import Memory, Notice, Reader
from slimemold.reviews.poll_worker import LEAD, route
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import (
    attempt_drop,
    attempt_finish,
    attempt_origin_acceptance,
    attempt_origin_claim,
    attempt_origin_exchange,
    attempt_origin_finish,
    attempt_pulls,
    retirement_record,
    spore_start,
)
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.dispatch import (
    Request,
    begin_attempt,
    record_request,
    table_exists,
    transaction,
)
from spores.test_managed_origin_start import Site, runtime

__all__ = ["runtime"]

CONFIG = """
dev = "dev"
maintainer = "owner"
alerts_room = "alerts"

[repo."example/example"]
lead = "lead"
review = "author"

[repo."example/sibling"]
lead = "lead"
review = "author"
"""
SHARED = CONFIG.replace('example"]\nlead = "lead"', 'example"]\nowners = ["lead", "other"]', 1)
PULL = "https://github.com/example/example/pull/12"
SECOND = "https://github.com/example/example/pull/13"
THIRD = "https://github.com/example/example/pull/14"
ABSENT = "https://github.com/example/example/pull/999"
NO_SUCH_PULL: JSON = {
    "data": {"repository": {"pullRequest": None}},
    "errors": [
        {
            "type": "NOT_FOUND",
            "path": ["repository", "pullRequest"],
            "message": "Could not resolve to a PullRequest with the number of 999.",
        }
    ],
}
CREATED = "2026-01-02T00:00:00Z"
OPEN: JSON = {"author": "dev", "createdAt": CREATED, "state": "OPEN"}
GH = """#!{python}
import json, sys
from pathlib import Path

repo, number = sys.argv[5].removeprefix("github.com/"), sys.argv[3]
url = f"https://github.com/{{repo}}/pull/{{number}}"
merged = json.loads(Path(__file__).with_name("merged.json").read_text())
oid = merged.get(url)
state = "MERGED" if oid else "OPEN"
print(json.dumps({{"url": url, "state": state, "mergeCommit": oid and {{"oid": oid}}}}))
"""


class CodeTask:
    def __init__(
        self,
        base: Path,
        runtime: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self.base, self.patch, self.capsys = base, monkeypatch, capsys
        self.site = Site(base, runtime, monkeypatch)
        self.config = base / "config/slimemold/poll.toml"
        self.config.write_text(CONFIG)
        self.pulls: dict[str, JSON] = {url: dict(OPEN) for url in (PULL, SECOND, THIRD)}
        self.queries: list[str] = []
        self.unreachable = False
        monkeypatch.setenv("GH_TOKEN", "fixture")
        monkeypatch.setattr(github, "post", self.graphql)
        self.merged_file = base / "gh/merged.json"
        self.merged_file.parent.mkdir()
        fake = base / "gh/gh"
        fake.write_text(GH.format(python=sys.executable))
        fake.chmod(0o700)
        self.merged_file.write_text("{}")
        monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
        self.attempt = self.site.start_ready(capsys)
        self.site.activity = {"event": "Stop", "phase": "idle"}
        self.directory = self.site.directory

    def graphql(self, body: bytes, _token: str) -> bytes:
        if self.unreachable:
            raise github.Unreachable("GitHub is unreachable: fixture")
        asked = json.loads(body)
        variables = asked["variables"]
        url = (
            f"https://github.com/{variables['owner']}/{variables['name']}/pull/"
            f"{variables['number']}"
        )
        self.queries.append(url)
        if url not in self.pulls:
            return json.dumps(NO_SUCH_PULL).encode()
        found = self.pulls[url]
        pull = {"author": {"login": found["author"]}, "createdAt": found["createdAt"]}
        if "state" in asked["query"]:
            pull["state"] = found["state"]
        return json.dumps({"data": {"repository": {"pullRequest": pull}}}).encode()

    def merge(self, *urls: str) -> dict[str, str]:
        merged: dict[str, str] = json.loads(self.merged_file.read_text())
        for url in urls:
            merged[url] = f"{int(url.rsplit('/', 1)[1]):040x}"
            self.pulls[url]["state"] = "MERGED"
        self.merged_file.write_text(json.dumps(merged))
        return {url: merged[url] for url in urls}

    def run(self, *args: str, code: int = 0) -> tuple[JSON, str]:
        assert cli.main(list(args)) == code, self.capsys.readouterr()
        out, err = self.capsys.readouterr()
        return json.loads(out) if out else {}, err

    def claim(self, *extra: str, code: int = 0) -> JSON:
        return self.run("spore", "claim", "--attempt", self.attempt, *extra, code=code)[0]

    def ask(self, *extra: str) -> JSON:
        self.site.new_exchange()
        asked = self.claim(*extra)
        assert asked["state"] == "waiting", asked
        return asked

    def worker(self, reply: str, *, request: str | None = None, extra: JSON | None = None) -> None:
        sent = self.site.sends[-1]
        rows: list[JSON] = [
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": (
                    f"<USER_REQUEST>\n[bellhop {self.site.receipt_id} from slimemold] "
                    f"{request or sent[5]}\n</USER_REQUEST>"
                ),
            },
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": reply}
            | (extra or {}),
        ]
        with self.site.transcript.open("a") as stream:
            stream.writelines(json.dumps(row) + "\n" for row in rows)

    def line(self, *urls: str, kind: str = "CLAIM_REPORT") -> str:
        challenge = self.site.sends[-1][3].rsplit("-", 1)[-1]
        return f"{kind} {self.attempt} {challenge} " + json.dumps({"pulls": urls})

    def report_claim(self, *urls: str, extra: tuple[str, ...] = (), code: int = 0) -> JSON:
        self.ask(*extra)
        self.worker(self.line(*urls))
        return self.claim(code=code)

    def held(self) -> dict[str, str]:
        with transaction(self.directory, initialize=False, read_only=True) as db:
            if not table_exists(db, "attempt_pulls"):
                return {}
            return {
                f"https://github.com/{repo}/pull/{number}": attempt
                for repo, number, attempt in db.execute(
                    "SELECT repo,number,attempt_id FROM attempt_pulls"
                )
            }

    def ask_finish(self, *extra: str) -> None:
        self.site.new_exchange()
        asked = self.run("spore", "finish", "--attempt", self.attempt, *extra)[0]
        assert asked["state"] == "waiting", asked

    def report_finish(
        self, evidence: dict[str, str], outcome: str = "merged", code: int = 0
    ) -> JSON:
        challenge = self.site.sends[-1][3].rsplit("-", 1)[-1]
        report = {"outcome": outcome, "summary": "Finished (fixture).", "evidence": evidence}
        self.worker(f"FINISH_REPORT {self.attempt} {challenge} " + json.dumps(report))
        return self.run("spore", "finish", "--attempt", self.attempt, code=code)[0]

    def finish(self, evidence: dict[str, str], code: int = 0) -> JSON:
        self.ask_finish()
        return self.report_finish(evidence, code=code)

    def drop(self) -> str:
        dropped = self.run("spore", "drop", self.attempt, "--reason", "no longer needed")[0]
        return str(dropped["decision"])

    def accept(self, *urls: str, code: int = 0) -> tuple[JSON, str]:
        merged = [part for url in urls for part in ("--merged", url)]
        return self.run("spore", "accept", self.attempt, *merged, code=code)


@pytest.fixture
def task(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> CodeTask:
    return CodeTask(tmp_path.resolve(), runtime, monkeypatch, capsys)


@pytest.mark.parametrize("action", ["claim", "finish"])
@pytest.mark.parametrize(
    ("activity", "reported"),
    [
        ({"observedAt": "2026-01-02T00:00:00Z"}, "working at 2026-01-02T00:00:00Z"),
        ({}, "working"),
    ],
    ids=["with-observation-time", "without-observation-time"],
)
def test_busy_worker_gets_no_request_until_the_same_command_runs_while_idle(
    task: CodeTask, action: str, activity: JSON, reported: str
) -> None:
    args = ("spore", action, "--attempt", task.attempt)
    task.site.new_exchange()
    idle = task.site.activity
    task.site.activity = {"event": "Stop", "phase": "working"} | activity

    with task.patch.context() as patch:
        patch.setattr(
            attempt_origin_exchange, "uuid4", lambda: pytest.fail("allocated a challenge")
        )
        result, err = task.run(*args, code=3)
    assert (result["state"], result["detail"], result["challenge"], err) == (
        "busy",
        (
            f"Worker is busy (reported {reported}). "
            "If the worker is already idle, send it one message asking for a one-line reply "
            "to record a fresh Stop. Run the same command once the worker is idle."
        ),
        None,
        "",
    )
    assert not task.site.sends
    with transaction(task.directory, initialize=False, read_only=True) as db:
        assert not table_exists(db, f"attempt_origin_{action}_exchanges")

    task.site.activity = idle
    result, err = task.run(*args)
    assert result["state"] == "waiting" and result["challenge"] and not err
    (request,) = task.site.sends
    assert request[3] == f"{action}-{task.attempt}-{result['challenge']}"


@pytest.mark.parametrize("action", ["claim", "finish"])
def test_an_unavailable_activity_check_warns_and_the_exchange_continues(
    task: CodeTask, action: str
) -> None:
    task.site.new_exchange()
    real_call = task.site.call
    unavailable = True

    def call(env: Mapping[str, str], args: tuple[str, ...], budget: float) -> JSON:
        nonlocal unavailable
        if unavailable and args[:2] == ("hooklinesinker", "sessions"):
            unavailable = False
            raise TimeoutError("activity check timed out")
        return real_call(env, args, budget)

    task.patch.setattr(spore_start, "native_command", call)
    result, err = task.run("spore", action, "--attempt", task.attempt)
    assert err == "Continuing because HooklineSinker could not confirm the worker's activity.\n"
    assert result["state"] == "waiting" and result["challenge"]
    (request,) = task.site.sends
    assert request[3] == f"{action}-{task.attempt}-{result['challenge']}"


@pytest.mark.parametrize("action", ["claim", "finish"])
def test_an_open_exchange_can_be_polled_while_the_worker_is_busy(
    task: CodeTask, action: str
) -> None:
    task.site.new_exchange()
    args = ("spore", action, "--attempt", task.attempt)
    before, _ = task.run(*args)
    task.site.activity = {"event": "PreInvocation", "phase": "working"}

    result, err = task.run(*args)
    assert (result["state"], result["challenge"], err) == ("waiting", before["challenge"], "")
    assert len(task.site.sends) == 1


@pytest.mark.parametrize("action", ["claim", "finish"])
def test_a_busy_worker_keeps_the_expired_exchange_for_the_next_retry(
    task: CodeTask, action: str
) -> None:
    task.site.new_exchange()
    args = ("spore", action, "--attempt", task.attempt)
    with task.patch.context() as patch:
        patch.setattr(attempt_origin_exchange, "EXCHANGE_SECONDS", 0)
        expired, _ = task.run(*args, code=1)
    retry = (*args, "--retry", expired["challenge"])
    idle = task.site.activity
    task.site.activity = {"event": "Stop", "phase": "working"}

    result, _ = task.run(*retry, code=3)
    assert result["state"] == "busy"
    unchanged, _ = task.run(*args, code=1)
    assert unchanged == expired
    assert not task.site.sends

    task.site.activity = idle
    result, _ = task.run(*retry)
    assert result["state"] == "waiting" and result["challenge"] != expired["challenge"]
    (request,) = task.site.sends
    assert request[3] == f"{action}-{task.attempt}-{result['challenge']}"


def test_claim_before_merge_then_verified_acceptance_and_one_repeatable_receipt(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = task.ask()
    prompt = task.site.sends[-1][5]
    assert f"CLAIM_REPORT {task.attempt} {asked['challenge']} " in prompt
    assert "https://" not in prompt
    task.worker(task.line(PULL.replace("example/example", "Example/Example") + "/"))
    claimed = task.claim()
    assert (claimed["state"], claimed["pulls"], claimed["challenge"]) == (
        "claimed",
        [PULL],
        asked["challenge"],
    )
    assert task.held() == {PULL: task.attempt}
    assert task.claim() == claimed

    snapshot = read_snapshot(task.directory)
    notice = Notice("lead", "red", "example/example", 12, "mark")
    assert route(snapshot, notice).to == LEAD
    assert route(snapshot, notice).reason == "its holder's harness cannot be written to by session"

    assert "has not confirmed the pull request merged" in task.accept(PULL, code=1)[1]
    merged = task.merge(PULL)
    accepted = task.accept(PULL)[0]
    assert task.accept(PULL)[0] == accepted

    done = task.finish(merged)
    assert done["state"] == "finished" and done["receipt"]
    task.site.reported_root = str(uuid4())
    finish = ("spore", "finish", "--attempt", task.attempt)
    assert task.run(*finish)[0] == done
    assert task.claim() == claimed
    with transaction(task.directory, initialize=False, read_only=True) as db:
        assert attempt_finish.origin_finish_receipt(db, task.attempt) == done["receipt"]
        (report,) = db.execute("SELECT report FROM attempt_origin_finish_exchanges").fetchone()
        assert json.loads(report)["evidence"] == merged
        assert not table_exists(db, "attempt_readiness")
        assert not table_exists(db, "attempt_acceptances")
    task.site.reported_root = task.site.session
    task.site.check_exit(
        ["spore", "close", done["receipt"]], task.capsys, monkeypatch, task.attempt
    )


@pytest.mark.parametrize(
    ("forged", "state"),
    [
        ("bare-url", "failed"),
        ("line-in-tool-output", "failed"),
        ("old-challenge", "failed"),
        ("extra-field", "failed"),
        ("same-url-twice", "failed"),
        ("too-many", "failed"),
        ("tool-call", "waiting"),
        ("echoed-user-text", "waiting"),
    ],
)
def test_only_the_exact_reply_to_the_challenge_nominates_a_pull_request(
    task: CodeTask, forged: str, state: str
) -> None:
    task.ask()
    line = task.line(PULL)
    match forged:
        case "bare-url":
            task.worker(PULL)
        case "line-in-tool-output":
            with task.site.transcript.open("a") as stream:
                row = {"type": "GENERIC", "source": "MODEL", "status": "DONE", "content": line}
                stream.write(json.dumps(row) + "\n")
            task.worker("Done.")
        case "old-challenge":
            task.worker(line.replace(line.split()[2], uuid4().hex))
        case "extra-field":
            task.worker(line[:-1] + ', "lead": "approved"}')
        case "same-url-twice":
            task.worker(task.line(PULL, PULL + "/"))
        case "too-many":
            task.worker(task.line(*(PULL.replace("/12", f"/{n}") for n in range(20, 29))))
        case "tool-call":
            task.worker(line, extra={"tool_calls": []})
        case "echoed-user-text":
            task.worker(line, request=f"Please repeat: {line}")
    assert task.claim(code=int(state == "failed"))["state"] == state
    assert task.held() == {}
    assert task.queries == []


def test_a_claim_counts_after_queued_messages_and_an_answered_expired_prompt(
    task: CodeTask,
) -> None:
    expired = task.ask()
    old_prompt, old_line = task.site.sends[-1][5], task.line(PULL)
    with transaction(task.directory, initialize=False) as db:
        db.execute("UPDATE attempt_origin_claim_exchanges SET deadline=1")
    task.ask("--retry", expired["challenge"])
    task.worker("Ignoring a late message.", request="An earlier message from the lead.")
    task.worker(old_line, request=old_prompt)
    task.worker(task.line(PULL))
    assert task.claim()["state"] == "claimed"
    assert task.held() == {PULL: task.attempt}


def test_a_queued_message_after_the_claim_prompt_is_not_its_answer(task: CodeTask) -> None:
    task.ask()
    task.worker(task.line(PULL), request="An earlier message from the lead.")
    assert task.claim()["state"] == "waiting"
    assert task.held() == {}


def test_a_replaced_conversation_or_another_lead_cannot_claim(task: CodeTask) -> None:
    task.ask()
    task.worker(task.line(PULL))
    original = task.site.reported_root
    task.site.reported_root = str(uuid4())
    assert task.claim()["detail"] == "current original root is not verified"
    assert task.held() == {} and task.queries == []
    task.site.reported_root = original
    with pytest.raises(SystemExit):
        cli.main(["spore", "claim", PULL, "--attempt", task.attempt])
    with pytest.raises(SystemExit):
        cli.main(["spore", "claim", PULL, "--retry", uuid4().hex])
    task.capsys.readouterr()
    task.patch.setattr(_cmd_spores, "managed_lead", lambda _: lambda: "other")
    error = task.run("spore", "claim", "--attempt", task.attempt, code=1)[1]
    assert "only the dispatching lead" in error
    assert task.held() == {}


@pytest.mark.parametrize(
    ("change", "url", "detail"),
    [
        ({"author": "person"}, PULL, "not opened by the configured dev account"),
        ({"author": "person", "state": "MERGED"}, PULL, "not opened by the configured dev account"),
        ({"createdAt": "1970-01-01T00:00:01Z"}, PULL, "created before this attempt started"),
        (
            {"createdAt": "1970-01-01T00:00:01Z", "state": "MERGED"},
            PULL,
            "created before this attempt started",
        ),
        ({"state": "CLOSED"}, PULL, "closed without merging"),
        ({}, "https://github.com/example/sibling/pull/12", "not the repository of this attempt"),
        (
            {"state": "MERGED"},
            "https://github.com/example/sibling/pull/12",
            "not the repository of this attempt",
        ),
        ({}, "https://github.com/example/unwatched/pull/12", "not a repository the poll watches"),
        (
            {"state": "MERGED"},
            "https://github.com/example/unwatched/pull/12",
            "not a repository the poll watches",
        ),
    ],
)
def test_a_pull_request_that_fails_a_check_is_refused_and_can_be_retried(
    task: CodeTask, change: JSON, url: str, detail: str
) -> None:
    task.pulls.setdefault(url, dict(OPEN)).update(change)
    failed = task.report_claim(url, code=1)
    assert failed["state"] == "failed" and detail in failed["detail"]
    assert task.held() == {}
    assert task.claim(code=1) == failed
    claimed = task.report_claim(SECOND, extra=("--retry", failed["challenge"]))
    assert claimed["state"] == "claimed"
    assert task.held() == {SECOND: task.attempt}


def test_a_claim_held_by_another_attempt_or_agent_is_refused_and_adds_nothing(
    task: CodeTask,
) -> None:
    receipt = record_request(
        task.directory, Request("example", "other", "lead", "native", "Synthetic")
    )
    other = begin_attempt(task.directory, receipt).id
    with transaction(task.directory, initialize=False) as db:
        db.execute(
            "CREATE TABLE attempt_pulls (repo TEXT NOT NULL, number INTEGER NOT NULL, "
            "attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id), "
            "PRIMARY KEY (repo, number)) STRICT"
        )
        db.execute("INSERT INTO attempt_pulls VALUES ('example/example', 13, ?)", (other,))
    failed = task.report_claim(PULL, SECOND, code=1)
    assert "already claimed by the attempt for task other" in failed["detail"]
    assert task.held() == {SECOND: other}
    task.config.write_text(SHARED)
    claims.save(task.directory / claims.NAME, {"example/example": {12: "other"}})
    failed = task.report_claim(PULL, extra=("--retry", failed["challenge"]), code=1)
    assert "already claimed by an agent" in failed["detail"]
    assert task.held() == {SECOND: other}


def test_the_whole_new_set_is_checked_and_later_claims_keep_earlier_ones(task: CodeTask) -> None:
    task.pulls[SECOND]["author"] = "person"
    failed = task.report_claim(PULL, SECOND, code=1)
    assert task.held() == {}
    task.pulls[SECOND]["author"] = "dev"
    first = task.report_claim(PULL, SECOND, extra=("--retry", failed["challenge"]))
    assert task.held() == {PULL: task.attempt, SECOND: task.attempt}

    task.merge(PULL, SECOND)
    task.queries.clear()
    added = task.report_claim(PULL, THIRD, extra=("--retry", first["challenge"]))
    assert added["state"] == "claimed" and task.queries == [THIRD]
    assert set(task.held()) == {PULL, SECOND, THIRD}

    assert "must match all" in task.accept(PULL, SECOND, code=1)[1]
    merged = task.merge(THIRD)
    merged |= task.merge(PULL, SECOND)
    task.accept(PULL, SECOND, THIRD)
    partial = task.finish({PULL: merged[PULL]}, code=1)
    assert partial["detail"] == (
        "report does not match the task's completion evidence: "
        f"{SECOND}: accepted '{merged[SECOND]}', reported nothing; "
        f"{THIRD}: accepted '{merged[THIRD]}', reported nothing"
    )
    task.site.new_exchange()
    finish = ("spore", "finish", "--attempt", task.attempt)
    retried = task.run(*finish, "--retry", partial["challenge"])[0]
    challenge = task.site.sends[-1][3].rsplit("-", 1)[-1]
    report = {"outcome": "merged", "summary": "Merged (fixture).", "evidence": merged}
    task.worker(f"FINISH_REPORT {task.attempt} {challenge} " + json.dumps(report))
    assert retried["state"] == "waiting"
    assert task.run(*finish)[0]["state"] == "finished"


@pytest.mark.parametrize("merged_before_recovery", [False, True])
def test_an_interrupted_claims_file_write_recovers_without_the_worker(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch, merged_before_recovery: bool
) -> None:
    path = task.directory / claims.NAME
    task.config.write_text(SHARED)

    def interrupted(*_: object) -> None:
        raise OSError("disk full")

    task.ask()
    task.worker(task.line(PULL))
    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        assert "disk full" in task.run("spore", "claim", "--attempt", task.attempt, code=1)[1]
    assert task.held() == {PULL: task.attempt}
    assert not path.exists()

    if merged_before_recovery:
        task.merge(PULL)
    task.site.reported_root = str(uuid4())
    task.queries.clear()
    assert task.claim()["state"] == "claimed"
    expected = {} if merged_before_recovery else {"example/example": {12: "lead"}}
    assert claims.load(path) == expected
    assert task.queries == [PULL] and len(task.site.sends) == 1


def test_unavailable_github_or_a_changed_config_keeps_the_report_for_a_later_call(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    task.ask()
    task.worker(task.line(PULL))
    task.unreachable = True
    waiting = task.claim()
    assert (waiting["state"], waiting["detail"]) == (
        "waiting",
        "GitHub could not be reached; try again",
    )
    task.unreachable = False
    real = github.post

    def switching(body: bytes, token: str) -> bytes:
        replacement = task.config.with_suffix(".new")
        replacement.write_text(CONFIG)
        replacement.replace(task.config)
        return real(body, token)

    with monkeypatch.context() as patch:
        patch.setattr(github, "post", switching)
        assert "configuration changed" in task.claim()["detail"]
    assert task.held() == {}
    assert task.claim()["state"] == "claimed"
    assert len(task.site.sends) == 1


@pytest.mark.parametrize("first", ["diagnosis", "claim"])
def test_a_diagnosis_and_merged_work_exclude_each_other(task: CodeTask, first: str) -> None:
    diagnose = ("spore", "accept", task.attempt, "--diagnosed", "count", "2", "fixture source")
    if first == "claim":
        task.report_claim(PULL)
        assert "claimed pull requests" in task.run(*diagnose, code=1)[1]
        task.merge(PULL)
        task.accept(PULL)
        assert "different acceptance" in task.run(*diagnose, code=1)[1]
        failed = task.report_claim(SECOND, extra=("--retry", task.claim()["challenge"]), code=1)
        assert "already accepted by its lead" in failed["detail"]
    else:
        task.run(*diagnose)
        assert "different acceptance" in task.accept(PULL, code=1)[1]
        failed = task.report_claim(PULL, code=1)
        assert "already accepted by its lead" in failed["detail"]
        assert task.held() == {}


def test_a_drop_while_the_worker_answers_claims_and_accepts_nothing_new(task: CodeTask) -> None:
    first = task.report_claim(PULL)
    task.merge(PULL)
    task.ask("--retry", first["challenge"])
    task.drop()
    task.worker(task.line(SECOND))
    failed = task.claim(code=1)
    assert "was dropped by its lead" in failed["detail"]
    assert "was dropped by its lead" in task.accept(PULL, code=1)[1]
    assert task.held() == {PULL: task.attempt}


@pytest.mark.parametrize(
    ("closure", "reason"), [("drop", "was dropped by its lead"), ("finish", "has finished")]
)
def test_a_closed_attempt_refuses_a_new_claim_before_prompting_the_worker(
    task: CodeTask, closure: str, reason: str
) -> None:
    task.report_claim(PULL)
    claimed = task.claim()
    if closure == "drop":
        task.drop()
    else:
        merged = task.merge(PULL)
        task.accept(PULL)
        assert task.finish(merged)["state"] == "finished"
    task.site.new_exchange()
    args = ("spore", "claim", "--attempt", task.attempt, "--retry", claimed["challenge"])
    assert task.run(*args, code=1)[1] == (
        f"slimemold spore claim: this attempt {reason}; it cannot claim another pull request\n"
    )
    assert task.site.sends == []
    assert task.claim() == claimed


@pytest.mark.parametrize("exchange", ["none", "unsent"])
def test_a_dropped_attempt_is_never_sent_its_first_claim_prompt(
    task: CodeTask, exchange: str
) -> None:
    task.site.new_exchange()
    if exchange == "unsent":
        original = task.site.reported_root
        task.site.reported_root = str(uuid4())
        assert task.claim()["detail"] == "current original root is not verified"
        task.site.reported_root = original
    task.drop()
    error = task.run("spore", "claim", "--attempt", task.attempt, code=1)[1]
    assert "was dropped by its lead" in error
    assert task.site.sends == []


@pytest.mark.parametrize("drop_lands", ["before-the-prompt", "before-the-reply"])
def test_a_drop_after_merge_acceptance_takes_precedence_at_finish(
    task: CodeTask, drop_lands: str
) -> None:
    task.report_claim(PULL)
    merged = task.merge(PULL)
    task.accept(PULL)
    if drop_lands == "before-the-prompt":
        decision = task.drop()
        task.ask_finish()
    else:
        task.ask_finish()
        decision = task.drop()
    failed = task.report_finish(merged, code=1)
    assert (failed["state"], failed["detail"], failed["receipt"]) == (
        "failed",
        f"this attempt was dropped by its lead; end the worker with slimemold spore retire {task.attempt}",
        None,
    )
    task.ask_finish("--retry", failed["challenge"])
    done = task.report_finish({"decision": decision}, outcome="dropped")
    assert done["state"] == "finished" and done["receipt"]


def test_an_acceptance_during_a_second_claims_lookup_refuses_the_new_pull_request(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = task.report_claim(PULL)
    merged = task.merge(PULL)
    task.ask("--retry", first["challenge"])
    task.worker(task.line(SECOND))
    real = github.post
    accepted: list[JSON] = []

    def accepting(body: bytes, token: str) -> bytes:
        accepted.append(task.accept(PULL)[0])
        return real(body, token)

    with monkeypatch.context() as patch:
        patch.setattr(github, "post", accepting)
        failed = task.claim(code=1)
    assert (failed["state"], failed["detail"]) == (
        "failed",
        "this attempt was already accepted by its lead; it cannot claim another pull request",
    )
    assert len(accepted) == 1
    assert task.held() == {PULL: task.attempt}
    assert task.accept(PULL)[0] == accepted[0]
    assert task.finish(merged)["state"] == "finished"


def test_only_github_reporting_no_such_pull_request_fails_the_claim_at_once(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    task.ask()
    task.worker(task.line(PULL, ABSENT))
    with monkeypatch.context() as patch:
        patch.setattr(github, "post", lambda *_: b'{"data":{"repository":{"pullRequest":null}}}')
        waiting = task.claim()
    assert (waiting["state"], waiting["detail"]) == (
        "waiting",
        "GitHub returned an incomplete answer; try again",
    )
    failed = task.claim(code=1)
    assert (failed["state"], failed["detail"]) == (
        "failed",
        "GitHub found no pull request example/example#999",
    )
    assert task.held() == {}
    assert len(task.site.sends) == 1
    claimed = task.report_claim(PULL, extra=("--retry", failed["challenge"]))
    assert claimed["state"] == "claimed"
    assert task.held() == {PULL: task.attempt}


def test_a_claim_report_may_end_in_a_line_break_but_not_go_on_after_it(task: CodeTask) -> None:
    task.ask()
    task.worker(task.line(PULL) + "\nDone.\n")
    refused = task.claim(code=1)
    assert refused["detail"] == "native reply is not a claim report for this challenge"
    task.site.new_exchange()
    task.ask("--retry", refused["challenge"])
    task.worker(task.line(PULL) + "\n")
    assert task.claim()["state"] == "claimed"
    assert task.held() == {PULL: task.attempt}


def test_a_punctual_claim_read_after_the_deadline_is_recorded(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    task.ask()
    assert f"spore-{task.attempt}" not in task.site.sends[-1][5]
    replied = datetime.now(UTC).isoformat()
    task.worker(task.line(PULL), extra={"created_at": replied})
    late = time.time() + 10 * attempt_origin_exchange.EXCHANGE_SECONDS
    monkeypatch.setattr(
        attempt_origin_claim,
        "ClaimController",
        partial(attempt_origin_claim.ClaimController, clock=lambda: late),
    )
    assert task.claim()["state"] == "claimed"
    assert task.held() == {PULL: task.attempt}


def test_an_expired_claim_is_replaced_and_its_late_reply_is_not_credited(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(attempt_origin_exchange, "EXCHANGE_SECONDS", 0)
        task.site.new_exchange()
        expired = task.claim(code=1)
    assert expired["detail"] == "claim exchange deadline expired"
    assert task.site.sends == []
    retried = task.ask("--retry", expired["challenge"])
    assert retried["challenge"] != expired["challenge"]
    error = task.run(
        "spore", "claim", "--attempt", task.attempt, "--retry", retried["challenge"], code=1
    )[1]
    assert "failed or expired claim exchange" in error
    task.worker(task.line(PULL).replace(retried["challenge"], expired["challenge"]))
    stale = task.claim(code=1)
    assert stale["detail"] == "native reply is not a claim report for this challenge"
    assert task.held() == {}
    task.site.new_exchange()
    again = task.claim("--retry", retried["challenge"])
    task.worker(task.line(PULL))
    assert task.claim("--retry", retried["challenge"])["challenge"] == again["challenge"]
    assert task.held() == {PULL: task.attempt}


@pytest.mark.parametrize("shared", [False, True])
def test_already_merged_pull_request_claims_accepts_finishes_closes(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    if shared:
        task.config.write_text(SHARED)
    merged = task.merge(PULL)
    settings = load_settings(task.config)
    assert settings is not None
    snapshot = Snapshot(
        main=merged[PULL],
        main_checks="SUCCESS",
        main_pull=12,
        pulls=(),
        merges=(Merge(12, "dev", "2026-01-02T01:00:00Z"),),
    )
    reader = Reader(lambda *_: snapshot, RuntimeError, lambda: False)
    unseen = Memory(repos={"example/example": RepoMemory(merged_at="2026-01-01T00:00:00Z")})
    before_claims, before_targets, _ = _cmd_poll.poll_claim_inputs(settings, task.directory)
    before_round = poll_memory.advance(
        settings, unseen, before_claims, reader, 1_767_315_600, finding_targets=before_targets
    )

    asked = task.ask()
    prompt = task.site.sends[-1][5]
    assert "open or merged pull request" in prompt
    task.worker(task.line(PULL))
    claimed = task.claim()
    assert (claimed["state"], claimed["pulls"], claimed["challenge"]) == (
        "claimed",
        [PULL],
        asked["challenge"],
    )
    assert task.held() == {PULL: task.attempt}
    claims_path = task.directory / claims.NAME
    assert not claims_path.exists()

    after_claims, after_targets, diagnostics = _cmd_poll.poll_claim_inputs(settings, task.directory)
    assert diagnostics == []
    after_round = poll_memory.advance(
        settings, unseen, after_claims, reader, 1_767_315_600, finding_targets=after_targets
    )
    assert after_round.ready == before_round.ready
    assert after_round.memory.pending == before_round.memory.pending
    if shared:
        assert after_round.ready == ()
        assert after_round.memory.pending == ()
        with monkeypatch.context() as patch:
            patch.setattr(_cmd_common, "calling_agent", lambda: "other")
            _, err = task.run(
                "pr",
                "claim",
                PULL,
                "--config",
                str(task.config),
                "--state-dir",
                str(task.directory),
                code=1,
            )
        assert "already claimed by the attempt for task" in err
        assert not claims_path.exists()
    else:
        seen = Memory(repos={"example/example": RepoMemory(merged_at="2026-01-02T01:00:00Z")})
        seen_round = poll_memory.advance(
            settings, seen, after_claims, reader, 1_767_315_600, finding_targets=after_targets
        )
        assert seen_round.ready == ()
        assert seen_round.memory.pending == ()

    accepted = task.accept(PULL)[0]
    assert task.accept(PULL)[0] == accepted
    done = task.finish(merged)
    assert done["state"] == "finished" and done["receipt"]
    task.site.check_exit(
        ["spore", "close", done["receipt"]], task.capsys, monkeypatch, task.attempt
    )


def test_merged_claim_refuses_when_claimed_by_another_attempt_or_agent_or_replaced_root(
    task: CodeTask,
) -> None:
    task.merge(PULL, SECOND, THIRD)
    task.ask()
    task.worker(task.line(THIRD))
    original = task.site.reported_root
    task.site.reported_root = str(uuid4())
    assert task.claim()["detail"] == "current original root is not verified"
    assert task.held() == {}
    task.site.reported_root = original
    assert task.claim()["state"] == "claimed"

    receipt = record_request(
        task.directory, Request("example", "other", "lead", "native", "Synthetic")
    )
    other = begin_attempt(task.directory, receipt).id
    with transaction(task.directory, initialize=False) as db:
        db.execute("INSERT INTO attempt_pulls VALUES ('example/example', 13, ?)", (other,))
    failed = task.report_claim(SECOND, extra=("--retry", task.claim()["challenge"]), code=1)
    assert "already claimed by the attempt for task other" in failed["detail"]
    assert task.held() == {THIRD: task.attempt, SECOND: other}

    task.config.write_text(SHARED)
    claims.save(
        task.directory / claims.NAME,
        {"example/example": {12: "lead"}, "EXAMPLE/EXAMPLE": {12: "other"}},
    )
    failed = task.report_claim(PULL, extra=("--retry", failed["challenge"]), code=1)
    assert "already claimed by an agent" in failed["detail"]
    assert task.held() == {THIRD: task.attempt, SECOND: other}


@pytest.mark.parametrize("merged", [False, True])
def test_a_pull_request_the_dispatching_lead_claimed_first_goes_to_the_worker(
    task: CodeTask, merged: bool
) -> None:
    task.config.write_text(SHARED)
    path = task.directory / claims.NAME
    claims.save(path, {"example/example": {12: "lead"}})
    if merged:
        task.merge(PULL)
    assert task.report_claim(PULL)["state"] == "claimed"
    assert task.held() == {PULL: task.attempt}
    assert claims.load(path) == {"example/example": {12: "lead"}}


@pytest.mark.parametrize(
    "reply",
    [
        {
            "data": {
                "repository": {"pullRequest": {"author": {"login": "dev"}, "createdAt": CREATED}}
            }
        },
        {
            "data": {
                "repository": {
                    "pullRequest": {"author": {"login": "dev"}, "createdAt": CREATED, "state": None}
                }
            }
        },
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "author": {"login": "dev"},
                        "createdAt": CREATED,
                        "state": "UNKNOWN",
                    }
                }
            }
        },
        {
            "data": {
                "repository": {
                    "pullRequest": {"author": None, "createdAt": CREATED, "state": "MERGED"}
                }
            }
        },
        {"data": {"repository": {"pullRequest": {"author": {"login": "dev"}, "state": "MERGED"}}}},
    ],
)
def test_missing_github_fields_for_merged_claim_refuse_and_record_nothing(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch, reply: JSON
) -> None:
    task.ask()
    task.worker(task.line(PULL))
    with monkeypatch.context() as patch:
        patch.setattr(github, "post", lambda *_: json.dumps(reply).encode())
        waiting = task.claim()
    assert (waiting["state"], waiting["detail"]) == (
        "waiting",
        "GitHub returned an incomplete answer; try again",
    )
    assert task.held() == {}


def test_merged_claim_in_shared_repo_stays_out_of_claims_file_across_later_claims(
    task: CodeTask,
) -> None:
    task.config.write_text(SHARED)
    task.merge(PULL)
    first = task.report_claim(PULL)
    assert first["state"] == "claimed"
    claims_path = task.directory / claims.NAME
    assert not claims_path.exists()

    repeated = task.report_claim(PULL, extra=("--retry", first["challenge"]))
    assert repeated["state"] == "claimed"
    assert not claims_path.exists()

    added = task.report_claim(PULL, SECOND, extra=("--retry", repeated["challenge"]))
    assert added["state"] == "claimed"
    assert claims.load(claims_path) == {"example/example": {13: "lead"}}
    assert task.held() == {PULL: task.attempt, SECOND: task.attempt}


def test_finish_after_drop_names_spore_retire_command(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = task.merge(PULL)
    task.drop()
    task.ask_finish()
    failed = task.report_finish(merged, code=1)
    assert failed["state"] == "failed"
    assert failed["detail"] == (
        f"this attempt was dropped by its lead; end the worker with slimemold spore retire {task.attempt}"
    )
    task.site.check_exit(["spore", "retire", task.attempt], task.capsys, monkeypatch, task.attempt)


def test_open_to_merged_transition_between_read_and_write_leaves_one_repeatable_record(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    task.config.write_text(SHARED)
    task.ask()
    task.worker(task.line(PULL))
    real = github.post
    merged: dict[str, str] = {}

    def merge_after_open_read(body: bytes, token: str) -> bytes:
        answer = real(body, token)
        merged.update(task.merge(PULL))
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(github, "post", merge_after_open_read)
        claimed = task.claim()
    assert claimed["state"] == "claimed" and claimed["pulls"] == [PULL]
    assert task.held() == {PULL: task.attempt}
    claims_path = task.directory / claims.NAME
    assert claims.load(claims_path) == {"example/example": {12: "lead"}}
    assert task.claim() == claimed
    repeated = task.report_claim(PULL, extra=("--retry", claimed["challenge"]))
    assert repeated["state"] == "claimed"
    assert task.held() == {PULL: task.attempt}
    assert claims.load(claims_path) == {"example/example": {12: "lead"}}
    task.accept(PULL)
    done = task.finish(merged)
    assert done["state"] == "finished" and done["receipt"]
    task.site.check_exit(
        ["spore", "close", done["receipt"]], task.capsys, monkeypatch, task.attempt
    )


def test_unreachable_or_refused_github_for_merged_pull_records_nothing_and_retries(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    task.merge(PULL)
    task.ask()
    task.worker(task.line(PULL))
    task.unreachable = True
    waiting = task.claim()
    assert (waiting["state"], waiting["detail"]) == (
        "waiting",
        "GitHub could not be reached; try again",
    )
    assert task.held() == {}
    task.unreachable = False

    def refused(*_: object) -> bytes:
        raise ValueError("GitHub refused the query with HTTP 403")

    with monkeypatch.context() as patch:
        patch.setattr(github, "post", refused)
        waiting = task.claim()
    assert (waiting["state"], waiting["detail"]) == (
        "waiting",
        "GitHub refused the query; try again",
    )
    assert task.held() == {}
    assert task.claim()["state"] == "claimed"
    assert task.held() == {PULL: task.attempt}


def test_mixed_merged_and_open_shared_claim_and_interrupted_recovery_only_route_open_pull(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    task.config.write_text(SHARED)
    task.merge(PULL)
    path = task.directory / claims.NAME

    def interrupted(*_: object) -> None:
        raise OSError("disk full")

    task.ask()
    task.worker(task.line(PULL, SECOND))
    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        assert "disk full" in task.run("spore", "claim", "--attempt", task.attempt, code=1)[1]
    assert task.held() == {PULL: task.attempt, SECOND: task.attempt}
    assert not path.exists()

    task.site.reported_root = str(uuid4())
    assert task.claim()["state"] == "claimed"
    assert claims.load(path) == {"example/example": {13: "lead"}}


def test_paused_retry_repeating_already_merged_shared_pull_never_writes_claims_file(
    task: CodeTask,
) -> None:
    task.config.write_text(SHARED)
    task.merge(PULL)
    first = task.report_claim(PULL)
    assert first["state"] == "claimed"
    path = task.directory / claims.NAME
    assert not path.exists()

    task.ask("--retry", first["challenge"])
    task.worker(task.line(PULL))
    assert task.claim()["state"] == "claimed"
    with transaction(task.directory, initialize=False) as db:
        db.execute("UPDATE attempt_origin_claim_exchanges SET recorded=NULL")

    assert task.claim()["state"] == "claimed"
    assert not path.exists()


@pytest.mark.parametrize("concurrent_change", ["rejected", "settled"])
def test_concurrent_rejection_or_settlement_during_github_check_refuses_to_write(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch, concurrent_change: str
) -> None:
    task.merge(PULL)
    task.ask()
    task.worker(task.line(PULL))
    real = github.post

    def mutate_exchange(body: bytes, token: str) -> bytes:
        answer = real(body, token)
        with transaction(task.directory, initialize=False) as db:
            if concurrent_change == "rejected":
                db.execute(
                    "UPDATE attempt_origin_claim_exchanges SET rejection=? WHERE attempt_id=?",
                    ("rejected concurrently", task.attempt),
                )
            else:
                db.execute(
                    "UPDATE attempt_origin_claim_exchanges SET recorded=1 WHERE attempt_id=?",
                    (task.attempt,),
                )
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(github, "post", mutate_exchange)
        waiting = task.claim()
    assert (waiting["state"], waiting["detail"]) == ("waiting", "claim exchange changed; retry")
    assert task.held() == {}
    with transaction(task.directory, initialize=False, read_only=True) as db:
        row = db.execute(
            "SELECT rejection, recorded FROM attempt_origin_claim_exchanges WHERE attempt_id=?",
            (task.attempt,),
        ).fetchone()
    expected = ("rejected concurrently", None) if concurrent_change == "rejected" else (None, 1)
    assert row == expected


def test_claim_reports_unconfirmed_bellhop_delivery_and_deadline_states(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_call = task.site.call
    delivery_state = "sent"
    advance_on_status = False
    now = 1_700_000_000.0

    def fake_call(env: Mapping[str, str], args: tuple[str, ...], budget: float) -> JSON:
        nonlocal now
        result = real_call(env, args, budget)
        if args[:2] in {("bellhop", "send"), ("bellhop", "status")}:
            if "message" in result and isinstance(result["message"], dict):
                result["message"]["state"] = delivery_state
            if "messages" in result and isinstance(result["messages"], list):
                for message in result["messages"]:
                    if isinstance(message, dict):
                        message["state"] = delivery_state
        if advance_on_status and args[:2] == ("bellhop", "status"):
            now += attempt_origin_exchange.EXCHANGE_SECONDS
        return result

    monkeypatch.setattr(spore_start, "native_command", fake_call)
    monkeypatch.setattr(
        attempt_origin_claim,
        "ClaimController",
        partial(attempt_origin_claim.ClaimController, clock=lambda: now),
    )

    task.site.new_exchange()
    unconfirmed = task.claim()
    assert (unconfirmed["state"], unconfirmed["detail"]) == (
        "waiting",
        f"Bellhop has not confirmed the request yet (message {task.site.receipt_id})",
    )

    delivery_state = "confirmed"
    confirmed_waiting = task.claim()
    assert (confirmed_waiting["state"], confirmed_waiting["detail"]) == (
        "waiting",
        "waiting for the completed original worker report",
    )

    delivery_state = "sent"
    advance_on_status = True
    expired_in_commit = task.claim(code=1)
    assert (expired_in_commit["state"], expired_in_commit["detail"]) == (
        "failed",
        f"claim exchange deadline expired; Bellhop never confirmed the request (message {task.site.receipt_id})",
    )

    expired_after = task.claim(code=1)
    assert (expired_after["state"], expired_after["detail"]) == (
        "failed",
        f"claim exchange deadline expired (message {task.site.receipt_id})",
    )


def _prior_holder(
    task: CodeTask,
    task_name: str,
    pulls: tuple[str, ...],
    mode: str,
) -> str:
    receipt = record_request(
        task.directory, Request("example", task_name, "lead", "native", "Synthetic")
    )
    other = begin_attempt(task.directory, receipt).id
    with transaction(task.directory, initialize=False) as db:
        db.execute(attempt_pulls.SCHEMA)
        for url in pulls:
            slug, number = claims.parse(url)
            db.execute("INSERT INTO attempt_pulls VALUES (?, ?, ?)", (slug.lower(), number, other))
        if mode != "drop-only":
            db.execute(
                "INSERT INTO attempt_origin_starts(attempt_id, agent, harness, launch_id, deadline) "
                "VALUES (?, ?, 'antigravity', ?, 2000000000)",
                (other, f"spore-{other}", other),
            )
        if mode == "retire":
            db.execute(retirement_record.ORIGIN_SCHEMA.format(table=retirement_record.ORIGIN_TABLE))
            db.execute(
                "INSERT INTO attempt_antigravity_retirements"
                "(attempt_id, receipt, session, requested_at) VALUES (?, ?, ?, ?)",
                (other, uuid4().hex, str(uuid4()), 1_700_000_000),
            )
        if mode in (
            "drop-finished",
            "drop-unfinished-exchange",
            "drop-diagnoses",
            "drop-merges",
        ):
            db.execute(attempt_drop.SCHEMA)
            decision = uuid4().hex
            db.execute("INSERT INTO attempt_drops VALUES (?, ?, ?)", (other, decision, "Withdrawn"))
            if mode in ("drop-finished", "drop-unfinished-exchange"):
                db.execute(attempt_origin_finish.SCHEMA)
                if mode == "drop-finished":
                    report = json.dumps(
                        {
                            "outcome": "dropped",
                            "summary": "Dropped.",
                            "evidence": {"decision": decision},
                        },
                        sort_keys=True,
                    )
                    finish_receipt: str | None = uuid4().hex
                else:
                    report = json.dumps({"outcome": "merged", "summary": "x", "evidence": {}})
                    finish_receipt = None
                db.execute(
                    "INSERT INTO attempt_origin_finish_exchanges"
                    "(attempt_id, challenge, body, deadline, pin, path, device, inode, "
                    "length, digest, message_id, report, report_length, report_digest, receipt) "
                    "VALUES (?, ?, 'b', 2000000000, 'present', 'p', 1, 1, 1, 'd', ?, ?, 1, 'r', ?)",
                    (other, uuid4().hex, uuid4().hex, report, finish_receipt),
                )
            if mode in ("drop-diagnoses", "drop-merges"):
                outcome = "diagnosed" if mode == "drop-diagnoses" else "merged"
                attempt_origin_acceptance.save_acceptance(
                    db,
                    attempt_finish.Task(other, "example", task_name, "lead"),
                    outcome,
                    json.dumps({}),
                )
    return other


@pytest.mark.parametrize("dropped_finish", [False, True], ids=["before-finish", "after-finish"])
def test_origin_claim_transfers_from_retired_or_dropped_and_prompts_takeover(
    task: CodeTask, dropped_finish: bool
) -> None:
    earlier = "1970-01-01T00:00:01Z"
    task.pulls[PULL]["createdAt"] = earlier
    task.pulls[SECOND]["createdAt"] = earlier
    retired = _prior_holder(task, "old-retired", (PULL,), "retire")
    mode = "drop-finished" if dropped_finish else "drop-unfinished-exchange"
    dropped = _prior_holder(task, "old-dropped", (SECOND,), mode)

    asked = task.ask()
    prompt = task.site.sends[-1][5]
    assert "for this task (opened or taken over by this attempt)" in prompt
    task.worker(task.line(PULL, SECOND))
    claimed = task.claim()
    assert (claimed["state"], claimed["challenge"]) == ("claimed", asked["challenge"])
    assert task.held() == {PULL: task.attempt, SECOND: task.attempt}
    with transaction(task.directory, initialize=False, read_only=True) as db:
        rows = db.execute(
            "SELECT repo, number, from_attempt_id, to_attempt_id "
            "FROM attempt_pull_transfers ORDER BY number"
        ).fetchall()
    assert rows == [
        ("example/example", 12, retired, task.attempt),
        ("example/example", 13, dropped, task.attempt),
    ]

    merged = task.merge(PULL, SECOND)
    task.accept(PULL, SECOND)
    assert task.finish(merged)["state"] == "finished"


@pytest.mark.parametrize("mode", ["drop-diagnoses", "drop-merges"])
def test_origin_claim_refuses_dropped_holder_with_origin_acceptance(
    task: CodeTask, mode: str
) -> None:
    other = _prior_holder(task, "accepted-dropped", (PULL,), mode)
    failed = task.report_claim(PULL, code=1)
    assert "already accepted and cannot be transferred" in failed["detail"]
    assert task.held() == {PULL: other}


def test_mixed_origin_claim_checks_fresh_start_time_and_commits_atomically(
    task: CodeTask,
) -> None:
    earlier = "1970-01-01T00:00:01Z"
    task.pulls[PULL]["createdAt"] = earlier
    other = _prior_holder(task, "retired-holder", (PULL,), "retire")

    task.pulls[SECOND]["createdAt"] = earlier
    failed = task.report_claim(PULL, SECOND, code=1)
    assert "created before this attempt started" in failed["detail"]
    assert task.held() == {PULL: other}
    with transaction(task.directory, initialize=False, read_only=True) as db:
        assert not table_exists(db, "attempt_pull_transfers")

    task.pulls[SECOND]["createdAt"] = CREATED
    task.pulls[PULL]["state"] = "CLOSED"
    closed_fail = task.report_claim(PULL, SECOND, extra=("--retry", failed["challenge"]), code=1)
    assert "closed without merging" in closed_fail["detail"]
    assert task.held() == {PULL: other}

    task.pulls[PULL]["state"] = "OPEN"
    claimed = task.report_claim(PULL, SECOND, extra=("--retry", closed_fail["challenge"]))
    assert claimed["state"] == "claimed"
    assert task.held() == {PULL: task.attempt, SECOND: task.attempt}
    with transaction(task.directory, initialize=False, read_only=True) as db:
        rows = db.execute(
            "SELECT repo, number, from_attempt_id, to_attempt_id FROM attempt_pull_transfers"
        ).fetchall()
    assert rows == [("example/example", 12, other, task.attempt)]


def test_origin_shared_transfer_retries_after_interrupted_claims_save(
    task: CodeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    task.config.write_text(SHARED)
    path = task.directory / claims.NAME
    other = _prior_holder(task, "retired-holder", (PULL,), "retire")

    def interrupted(*_: object) -> None:
        raise OSError("disk full")

    task.ask()
    task.worker(task.line(PULL))
    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        assert "disk full" in task.run("spore", "claim", "--attempt", task.attempt, code=1)[1]
    assert task.held() == {PULL: task.attempt}
    assert not path.exists()

    assert task.claim()["state"] == "claimed"
    assert claims.load(path) == {"example/example": {12: "lead"}}
    path.unlink()
    with transaction(task.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_origin_claim_exchanges SET recorded=NULL WHERE attempt_id=?",
            (task.attempt,),
        )
    claims.save(path, {"example/example": {12: "other"}})
    saved = path.read_bytes()
    failed = task.claim(code=1)
    assert "another agent holds the pull request and gets its findings" in failed["detail"]
    assert path.read_bytes() == saved
    with transaction(task.directory, initialize=False, read_only=True) as db:
        rows = db.execute(
            "SELECT from_attempt_id, to_attempt_id FROM attempt_pull_transfers"
        ).fetchall()
    assert rows == [(other, task.attempt)]
