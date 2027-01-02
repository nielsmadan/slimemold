import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from fixtures.dispatch_fixture import Worker, ready_worker
from fixtures.poll_worker_fixture import (
    ATTEMPT,
    HANDLE,
    KEY,
    NONCE,
    SID,
    WRITTEN,
    Field,
    message,
    ok,
    row,
    snap,
)
from fixtures.provider_fixture import record, waits
from slimemold.cli import main
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll as _cmd_poll
from slimemold.commands import poll_rounds as _cmd_poll_rounds
from slimemold.commands.common import ClockPaths, PollDelivery
from slimemold.commands.poll_rounds import deliver_poll
from slimemold.config import service_policy
from slimemold.diagnostics.alerts import Alert, lock, sender_executable
from slimemold.fleet_cycle import restart_record
from slimemold.reviews import claims, github, poll_memory, poll_worker
from slimemold.reviews.github import Unreachable
from slimemold.reviews.poll import Merge, Pull, Release, Review, Snapshot
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.reviews.poll_delivery import TRIES
from slimemold.reviews.poll_memory import Memory, Notice
from slimemold.reviews.poll_worker_send import Reach
from slimemold.runtime.events import Sink
from slimemold.scheduler.clock_io import ServiceError, Services
from slimemold.scheduler.journal import Intent, Journal
from slimemold.scheduler.schedule import Cron, Job
from slimemold.spores import attempt_exit, attempt_members, attempt_pulls, attempt_retire
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.attempt_start import ROOTS, STARTS
from slimemold.spores.dispatch import Request, record_request, transaction

CONFIG = """
dev = "dev"
review = "rev"
maintainer = "maintainer"
alerts_room = "alerts"

[reviewers]
lead = ["enki"]

[repo."o/n"]
lead = "lead"
"""
REVIEW = (
    "From the clock, about pull requests:\n- o/n#7 wants your review: https://github.com/o/n/pull/7"
)


MAIN_HEAD = "0000000000000000000000000000000000000004"


class World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.config = tmp_path / "poll.toml"
        self.config.write_text(CONFIG)
        self.state = tmp_path / "state"
        self.pulls: tuple[Pull, ...] = ()
        self.merges: tuple[Merge, ...] = ()
        self.releases: tuple[Release, ...] | None = ()
        self.main_checks = "SUCCESS"
        self.main_pull: int | None = None
        self.branch: str | None = "main"
        self.dms: list[tuple[str, str]] = []
        self.alerts: list[tuple[str, str, str]] = []
        self.senders: list[object] = []
        self.refuse: Exception | None = None
        self.ping, self.wake = "idle", "sent"
        self.handed: str | None = None
        self.lookup: Exception | None = None
        self.receipts: list[dict[str, object]] = []
        self.asked: list[str] = []
        self.on_dm: Callable[[], None] = lambda: None
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
        monkeypatch.setenv("GH_TOKEN_O", "secret")
        monkeypatch.delenv("SLIMEMOLD_ALERT_COMMAND", raising=False)
        monkeypatch.setattr(_cmd_poll, "fetch", self.fetch)
        monkeypatch.setattr(_cmd_common, "send", self.send)
        monkeypatch.setattr(Services, "board", self.board)

    def fetch(  # noqa: PLR0913
        self,
        slug: str,
        token: str,
        since: str | None = None,
        expired: Callable[[], bool] = lambda: False,
        *,
        label: str | None = None,
        listing: bool = False,
    ) -> Snapshot:
        return Snapshot(
            MAIN_HEAD,
            self.main_checks,
            self.main_pull,
            self.pulls,
            self.merges,
            branch=self.branch,
            has_listing=listing,
            releases=self.releases if listing else None,
        )

    def send(self, room: str, alert: Alert, env: Mapping[str, str], *, command: object) -> None:
        sender_executable(command)
        if self.refuse:
            raise self.refuse
        self.alerts.append((room, alert.key, alert.text))
        self.senders.append(command)

    def board(self, *args: str) -> dict[str, object]:
        if self.refuse:
            raise self.refuse
        if args[0] == "receipts":
            self.asked.append(args[1])
            if self.lookup:
                raise self.lookup
            return {"status": "ok", "receipts": self.receipts}
        self.dms.append((args[1], args[2]))
        self.on_dm()
        self.receipts = [
            {
                "recipient": args[1],
                "ping": self.ping,
                "ping_state": self.wake,
                "bellhop_id": self.handed,
                "read_at": None,
            }
        ]
        return {"status": "ok", "message": {"id": "cb_0123456789ab", "receipts": self.receipts}}

    def run(self) -> int:
        return main(
            ["poll", "--apply", "--config", str(self.config), "--state-dir", str(self.state)]
        )

    def memory(self) -> Memory:
        found = poll_memory.load(self.state / poll_memory.NAME)
        assert found is not None
        return found


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def pull(**changes: object) -> Pull:
    base = Pull(7, "dev", False, "h1", "SUCCESS", "MERGEABLE", frozenset(), ())
    return replace(base, **changes)  # type: ignore[arg-type]


def lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_the_first_run_remembers_and_the_next_change_is_sent_once(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.pulls = (pull(),)
    assert world.run() == 0
    assert world.dms == []
    assert [line["status"] for line in lines(capsys)] == ["baseline"]
    world.pulls = (pull(head="h2"),)
    assert world.run() == 0
    assert world.dms == [
        (
            "enki",
            REVIEW,
        )
    ]
    sent = lines(capsys)
    assert [(s["status"], s["kind"], s["target"], s["message"]) for s in sent] == [
        ("sent", "review", "enki", "cb_0123456789ab")
    ]
    assert world.memory().pending == ()
    assert world.run() == 0
    assert len(world.dms) == 1
    assert main(["trace", "poll:o/n#7:review:h2", "--state-dir", str(world.state)]) == 0
    trace = json.loads(capsys.readouterr().out)
    assert trace["trigger"]["target"] == "enki"
    assert [(a["repo"], a["number"], a["finding"]) for a in trace["actions"]] == [
        ("o/n", 7, "review")
    ]


@pytest.mark.parametrize(
    "retirement",
    [
        pytest.param(("codex", "exited"), id="codex-exited"),
        pytest.param(("pi", "requested"), id="pi-requested"),
        pytest.param(("pi", "exited"), id="pi-exited"),
    ],
)
@pytest.mark.parametrize("intervening", [None, "before-fetch", "during-fetch"])
def test_poll_recovers_interrupted_shared_claim_after_retirement(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    intervening: str | None,
    retirement: tuple[str, str],
) -> None:
    harness, state = retirement
    slug = "example/project"
    world.config.write_text(f"""
dev = "dev"
maintainer = "maintainer"
alerts_room = "alerts"
review = "steward"

[reviewers]
lead = ["lead-reviewer"]
other = ["other-reviewer"]

[repo."{slug}"]
owners = ["lead", "other"]
""")
    monkeypatch.setenv("GH_TOKEN_EXAMPLE", "fixture")
    monkeypatch.setattr(github, "claim_evidence", lambda *_: ("dev", "2026-01-02T00:00:00Z"))
    settings = load_poll(world.config)
    assert settings is not None
    assert world.run() == 0
    worker = pinned_poll_worker(world.state, harness, monkeypatch)

    def interrupted(*_: object) -> None:
        raise OSError("fixture interruption after the dispatch claim committed")

    with monkeypatch.context() as patch:
        patch.setattr(claims, "save", interrupted)
        with pytest.raises(OSError, match="fixture interruption"):
            attempt_pulls.claim_pull(world.state, (slug, 7), settings, worker.call)

    path = world.state / claims.NAME
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: worker.table)
    if state == "exited":
        for pid in (10, 11, 20, 21):
            worker.table.pop(pid, None)
    assert attempt_retire.retire(world.state, worker.attempt, lambda: "lead").state == state

    world.main_checks, world.main_pull = "FAILURE", 7
    memory = world.memory()
    saved = replace(memory.repos[slug], red_main=MAIN_HEAD, red_main_told=("other",))
    poll_memory.save(world.state / poll_memory.NAME, replace(memory, repos={slug: saved}))
    assert_dispatch_claim(world.state, slug, worker.attempt)
    snapshot = read_snapshot(world.state)
    assert snapshot is not None
    assert [(row["attempt"], row.get("retirement")) for row in snapshot["attempts"]] == [
        (worker.attempt, state)
    ]
    if intervening != "before-fetch":
        assert_unclaimed_reminder(world, slug)
    if intervening is None:
        assert_recovered_preview_and_conflict(world, slug, capsys)
    with monkeypatch.context() as patch:
        if intervening == "before-fetch":
            patch.setattr(_cmd_common, "read_snapshot", lambda _: None)
            assert_dispatch_unread_preview(world, capsys)
        assert_failed_check_handoff(world, slug, path, intervening, patch)
    if intervening == "before-fetch":
        assert any(row["status"] == "dispatch-unread" and row["apply"] for row in lines(capsys))


def pinned_poll_worker(state: Path, harness: str, patch: pytest.MonkeyPatch) -> Worker:
    worker = Worker(state, harness, patch)
    with transaction(state, initialize=False) as db:
        launch = attempt_members.stored(db, worker.attempt)
        assert launch is not None
        db.execute(STARTS)
        db.execute(ROOTS)
        agent, harness, launch_token = launch.key
        marker = launch_token if harness == "codex" else worker.attempt
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)", (worker.attempt, agent, harness, marker)
        )
        db.executemany(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            [
                (worker.attempt, pin.role, pin.pid, pin.started_at)
                for pin in launch.processes
                if pin.part == "owner"
            ],
        )
    ready_worker(worker, patch)
    return worker


def assert_dispatch_unread_preview(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    lines(capsys)
    assert main(["poll", "--config", str(world.config), "--state-dir", str(world.state)]) == 0
    assert {row["status"] for row in lines(capsys)} >= {"dispatch-unread"}


def assert_failed_check_handoff(
    world: World, slug: str, path: Path, intervening: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = {slug.upper(): {7: "other"}} if intervening else {}
    if intervening == "before-fetch":
        claims.save(path, history)
    if intervening == "during-fetch":

        def claim_during_fetch(*args: object, **kwargs: object) -> Snapshot:
            claims.save(path, history)
            return world.fetch(slug, "fixture")

        monkeypatch.setattr(_cmd_poll, "fetch", claim_during_fetch)
    world.pulls = (pull(checks="FAILURE"),)
    for _ in range(3):
        assert world.run() == 0
    finding = (
        f"From the clock, about pull requests:\n- {slug}#7 has failed checks: "
        f"https://github.com/{slug}/pull/7"
    )
    owner = "other" if intervening else "lead"
    assert world.dms == [(owner, finding)]
    assert world.memory().repos[slug].pulls[7].agent == ("other" if intervening else None)
    assert claims.load(path) == history
    if intervening is None:
        assert_reassigned_finding(world, slug, path, finding)


def assert_recovered_preview_and_conflict(
    world: World, slug: str, capsys: pytest.CaptureFixture[str]
) -> None:
    world.pulls = (pull(mergeable="CONFLICTING"),)
    before = (world.state / poll_memory.NAME).read_bytes()
    lines(capsys)
    assert main(["poll", "--config", str(world.config), "--state-dir", str(world.state)]) == 0
    findings = [(row.get("kind"), row.get("to")) for row in lines(capsys)]
    assert ("conflict", ["lead"]) in findings
    assert (world.state / poll_memory.NAME).read_bytes() == before
    assert world.run() == 0
    conflict = (
        f"From the clock, about pull requests:\n- {slug}#7 conflicts with its base branch: "
        f"https://github.com/{slug}/pull/7"
    )
    assert world.dms == [("lead", conflict)]
    world.dms.clear()


def assert_unclaimed_reminder(world: World, slug: str) -> None:
    world.pulls = (pull(),)
    for _ in range(3):
        assert world.run() == 0
    reminder = (
        f"From the clock, about pull requests:\n- {slug}#7 has no agent. "
        f"If you opened it, run: slimemold pr claim https://github.com/{slug}/pull/7"
    )
    assert world.dms == [("lead", reminder), ("other", reminder)]
    world.dms.clear()


def assert_dispatch_claim(state: Path, slug: str, attempt: str) -> None:
    with transaction(state, initialize=False, read_only=True) as db:
        holder = attempt_pulls.pull_holder(db, slug, 7)
        assert holder is not None and holder.attempt_id == attempt


def assert_reassigned_finding(world: World, slug: str, path: Path, finding: str) -> None:
    world.config.write_text(world.config.read_text().replace('"lead", "other"', '"other"'))
    claims.save(path, {slug.upper(): {7: "other"}})
    world.pulls = (pull(head="h2", checks="FAILURE"),)
    assert world.run() == 0
    assert world.run() == 0
    assert world.dms == [("lead", finding), ("other", finding)]
    assert claims.load(path) == {slug.upper(): {7: "other"}}


@pytest.mark.parametrize("already_stored", [False, True])
def test_rechecking_a_recovered_notice_keeps_retry_and_receipt_state(already_stored: bool) -> None:
    notice = Notice("lead", "red", "o/n", 7, "h1", tries=1)
    stored = replace(notice, message="cb_0123456789ab")
    pending = (stored, notice) if already_stored else (notice,)
    found = poll_memory.Round(Memory(pending=pending), (), False, (notice,))
    routed = poll_worker.reroute_recovered(found, {notice}, {"O/N": {7: "other"}})
    if already_stored:
        assert routed.memory.pending == (stored,)
        assert routed.ready == ()
    else:
        moved = replace(notice, to="other")
        assert routed.memory.pending == routed.ready == (moved,)


@pytest.mark.parametrize("exact", [None, "lu-ban"])
def test_poll_reports_conflicting_aliases_and_keeps_exact_claims(
    world: World, capsys: pytest.CaptureFixture[str], exact: str | None
) -> None:
    world.config.write_text(OWNED.format(owners='"enki", "brigid", "lu-ban"'))
    slug = "o/n"
    path = world.state / claims.NAME
    world.state.mkdir()
    claims.save(path, {slug: {7: "enki"}})
    world.pulls = (pull(draft=True),)
    assert world.run() == 0
    assert world.memory().repos[slug].pulls[7].agent == "enki"
    history = {"O/n": {7: "enki"}, "O/N": {7: "brigid"}}
    if exact is not None:
        history[slug] = {7: exact}
    claims.save(path, history)
    lines(capsys)
    world.pulls = (pull(checks="FAILURE"),)
    assert world.run() == 0
    observed = lines(capsys)
    assert [
        (row["repo"], row["number"]) for row in observed if row["status"] == "claims-ambiguous"
    ] == [(slug, 7)]
    seen = world.memory().repos[slug].pulls[7]
    assert (seen.agent, seen.red_head) == ((exact, "h1") if exact else (None, None))
    assert claims.load(path) == history


@pytest.mark.parametrize("exact", [None, "lead"])
def test_recovered_notice_rechecks_conflicting_aliases(exact: str | None) -> None:
    notice = Notice("retired", "red", "o/n", 7, "h1", tries=1)
    pending = poll_memory.Round(Memory(pending=(notice,)), (), False, (notice,))
    history = {"O/n": {7: "enki"}, "O/N": {7: "brigid"}}
    if exact is not None:
        history[notice.repo] = {7: exact}
    routed = poll_worker.reroute_recovered(pending, {notice}, history)
    assert routed.lines == (
        {"event": "poll", "status": "claims-ambiguous", "repo": "o/n", "number": 7},
    )
    assert routed.ready == ((replace(notice, to=exact),) if exact else ())
    assert routed.memory.pending == (replace(notice, to=exact or "retired"),)


def test_a_pull_request_waiting_for_the_owner_goes_to_the_room(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = "/usr/local/libexec/example-alert"
    monkeypatch.setenv("SLIMEMOLD_ALERT_COMMAND", command)
    assert world.run() == 0
    approved = pull(requested=frozenset({"maintainer"}), reviews=(Review("rev", "APPROVED", "h1"),))
    world.pulls = (approved,)
    assert world.run() == 0
    assert world.alerts == [
        ("alerts", "n-pr-7-review", "o/n#7 waits for your review: https://github.com/o/n/pull/7")
    ]
    assert world.senders == [command]
    assert world.dms == []


ROOM = "o/n#7 waits for your review: https://github.com/o/n/pull/7"


def asked(head: str = "h1", mergeable: str = "MERGEABLE") -> Pull:
    return pull(
        head=head,
        mergeable=mergeable,
        requested=frozenset({"maintainer"}),
        reviews=(Review("rev", "APPROVED", head),),
    )


def look(world: World, found: Pull) -> list[str]:
    before = len(world.alerts)
    world.pulls = (found,)
    assert world.run() == 0
    return [key for _, key, _ in world.alerts[before:]]


def test_a_ready_pull_request_in_conflict_goes_to_its_agent_and_not_to_the_room(
    world: World,
) -> None:
    assert world.run() == 0
    assert look(world, asked(mergeable="CONFLICTING")) == []
    conflict = (
        "From the clock, about pull requests:\n- o/n#7 conflicts with its base branch: "
        "https://github.com/o/n/pull/7"
    )
    assert world.dms == [("lead", conflict)]
    assert world.memory().pending == ()


@pytest.mark.parametrize("mergeable", ["MERGEABLE", "UNKNOWN"])
def test_a_ready_pull_request_with_no_remembered_conflict_goes_to_the_room(
    world: World, mergeable: str
) -> None:
    assert world.run() == 0
    world.pulls = (asked(mergeable=mergeable),)
    assert world.run() == 0
    assert world.alerts == [("alerts", "n-pr-7-review", ROOM)]
    assert world.dms == []


def test_a_queued_room_notice_is_not_sent_while_the_conflict_stands(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.run() == 0
    world.refuse = ServiceError("alert command: no route")
    assert look(world, asked()) == []
    assert [(n.kind, n.key) for n in world.memory().pending] == [("maintainer", "n-pr-7-review")]
    world.refuse = None
    capsys.readouterr()
    assert look(world, asked(mergeable="CONFLICTING")) == []
    withdrawn = [row["trigger"] for row in lines(capsys) if row["status"] == "withdrawn"]
    assert withdrawn == ["poll:o/n#7:maintainer:1"]
    assert world.memory().pending == ()
    assert look(world, asked(mergeable="UNKNOWN")) == []
    assert look(world, asked()) == ["n-pr-7-review-2"]
    assert look(world, asked()) == []


def test_a_sent_room_notice_is_repeated_only_for_a_new_head_after_a_conflict(
    world: World,
) -> None:
    assert world.run() == 0
    assert look(world, asked()) == ["n-pr-7-review"]
    assert look(world, asked(mergeable="CONFLICTING")) == []
    assert look(world, asked(mergeable="UNKNOWN")) == []
    assert look(world, asked()) == []
    assert look(world, asked("h2", "CONFLICTING")) == []
    assert look(world, asked("h2", "UNKNOWN")) == []
    assert look(world, asked("h2")) == ["n-pr-7-review-2"]


def test_a_remembered_conflict_holds_through_unknown_until_github_reports_it_gone(
    world: World,
) -> None:
    assert world.run() == 0
    assert look(world, asked(mergeable="CONFLICTING")) == []
    for _ in range(3):
        assert look(world, asked(mergeable="UNKNOWN")) == []
        assert world.memory().repos["o/n"].pulls[7].conflicted
    assert look(world, asked()) == ["n-pr-7-review"]
    assert not world.memory().repos["o/n"].pulls[7].conflicted
    assert [to for to, _ in world.dms] == ["lead"]


@pytest.mark.parametrize("command", ["relative", "/srv/helpers/../alert"])
def test_an_invalid_room_sender_preserves_its_notice_without_blocking_a_dm(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert world.run() == 0
    world.pulls = (
        pull(requested=frozenset({"maintainer"}), reviews=(Review("rev", "APPROVED", "h1"),)),
    )
    world.refuse = ServiceError("fixture sender unavailable")
    assert world.run() == 0
    (pending,) = world.memory().pending
    assert pending.tries == 1
    capsys.readouterr()

    world.pulls = (*world.pulls, pull(number=8, checks="FAILURE"))
    world.refuse = None
    monkeypatch.setenv("SLIMEMOLD_ALERT_COMMAND", command)
    assert world.run() == 1
    blocked, sent = lines(capsys)
    assert (blocked["status"], blocked["target"], blocked["error"]) == (
        "send-blocked",
        "alerts",
        "SLIMEMOLD_ALERT_COMMAND must be an absolute executable path without '..'",
    )
    assert (sent["status"], sent["target"], sent["number"]) == ("sent", "lead", 8)
    dm = (
        "lead",
        "From the clock, about pull requests:\n- o/n#8 has failed checks: https://github.com/o/n/pull/8",
    )
    assert world.dms == [dm]
    assert world.memory().pending == (pending,)
    assert world.alerts == []

    monkeypatch.delenv("SLIMEMOLD_ALERT_COMMAND")
    assert world.run() == 0
    assert world.alerts == [
        ("alerts", "n-pr-7-review", "o/n#7 waits for your review: https://github.com/o/n/pull/7")
    ]
    assert world.dms == [dm]
    assert world.memory().pending == ()


def test_a_message_that_cannot_be_sent_is_tried_again_then_fails_the_run(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.run() == 0
    world.pulls = (pull(checks="FAILURE"),)
    world.refuse = ServiceError("callboard dm: no route")
    for tries in range(1, TRIES):
        assert world.run() == 0
        assert [n.tries for n in world.memory().pending] == [tries]
    capsys.readouterr()
    assert world.run() == 1
    (gave_up,) = lines(capsys)
    assert (gave_up["status"], gave_up["target"]) == ("gave-up", "lead")
    assert gave_up["error"] == "1 poll notices for lead were not delivered: callboard dm: no route"
    assert world.memory().pending == ()
    world.refuse = None
    assert world.run() == 0
    assert world.dms == []


def test_a_message_goes_out_once_sending_works_again(world: World) -> None:
    assert world.run() == 0
    world.pulls = (pull(checks="FAILURE"),)
    world.refuse = ServiceError("callboard dm: no route")
    assert world.run() == 0
    world.refuse = None
    assert world.run() == 0
    assert [to for to, _ in world.dms] == ["lead"]
    assert world.memory().pending == ()


def test_memory_that_cannot_be_read_stops_the_run_before_anything_is_sent(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.state.mkdir()
    (world.state / poll_memory.NAME).write_text("{}x")
    world.pulls = (pull(checks="FAILURE"),)
    assert world.run() == 1
    assert "unreadable poll memory" in capsys.readouterr().err
    assert world.dms == []
    assert (world.state / poll_memory.NAME).read_text() == "{}x"


def test_a_second_run_at_the_same_time_stands_back(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.state.mkdir()
    with lock(world.state / "poll.lock"):
        assert world.run() == 0
    assert [line["status"] for line in lines(capsys)] == ["busy-lock"]
    assert not (world.state / poll_memory.NAME).exists()


def test_the_token_is_never_printed_or_remembered(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.run()
    world.pulls = (pull(checks="FAILURE"),)
    world.run()
    printed = capsys.readouterr()
    kept = "".join(
        path.read_text(errors="replace") for path in world.state.rglob("*") if path.is_file()
    )
    assert "secret" not in printed.out + printed.err + kept
    assert len(world.dms) == 1


def delivery(world: World, tmp_path: Path, **changes: object) -> PollDelivery:
    settings = load_poll(world.config)
    assert settings is not None
    world.state.mkdir(exist_ok=True)
    paths = ClockPaths(tmp_path, tmp_path / "config", world.state, {})
    base = PollDelivery(settings, Services({}, None), (), paths, as_clock=False, faults=[])
    return replace(base, **changes)  # type: ignore[arg-type]


def written() -> tuple[Sink, list[Mapping[str, object]]]:
    seen: list[Mapping[str, object]] = []
    return Sink(lambda text: None, lambda event, trigger: seen.append(event)), seen


QUEUE = Memory(
    pending=(Notice("enki", "review", "o/n", 7, "h1"), Notice("lead", "red", "o/n", 7, "h1"))
)


def recovery_delivery(world: World, tmp_path: Path, notice: Notice) -> PollDelivery:
    world.config.write_text(OWNED.format(owners='"enki", "brigid"'))
    return delivery(world, tmp_path, recovered=frozenset({notice}))


def test_recovery_honors_a_claim_written_during_receipt_reconciliation(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = Notice("enki", "red", "o/n", 8, "h1", message="cb_0123456789ab")
    repeat = replace(old, message=None)
    inferred = Notice("enki", "red", "o/n", 7, "h1")
    poll = replace(
        recovery_delivery(world, tmp_path, inferred), recovered=frozenset({inferred, repeat})
    )
    sink, _ = written()

    def board(_: Services, *args: str) -> dict[str, object]:
        if args == ("receipts", old.message):
            with claims.locked(world.state, wait=False):
                claims.save(world.state / claims.NAME, {"O/N": {7: "brigid"}})
            world.receipts = [{"recipient": "enki", "ping_state": "sent"}]
        return world.board(*args)

    monkeypatch.setattr(Services, "board", board)
    ready = (inferred, repeat)
    memory, lost = deliver_poll(poll, Memory(pending=(old, *ready)), ready, sink)
    assert world.asked == [old.message]
    assert [agent for agent, _ in world.dms] == ["brigid"]
    assert (memory.pending, lost) == ((), False)


def test_recovered_send_and_claim_writer_serialize_at_the_delivery_boundary(
    world: World, tmp_path: Path
) -> None:
    inferred = Notice("enki", "red", "o/n", 7, "h1", tries=1)
    poll = recovery_delivery(world, tmp_path, inferred)
    sink, seen = written()
    with claims.locked(world.state, wait=False):
        memory, lost = deliver_poll(poll, Memory(pending=(inferred,)), (inferred,), sink)
        assert [row["status"] for row in seen] == ["claims-busy"]
        assert (memory.pending, lost, world.dms) == ((inferred,), False, [])
        claims.save(world.state / claims.NAME, {"o/n": {7: "brigid"}})

    def verify_lock() -> None:
        with pytest.raises(BlockingIOError), claims.locked(world.state, wait=False):
            pytest.fail("claim writer acquired the lock during the first recovered send")

    world.on_dm = verify_lock
    memory, lost = deliver_poll(poll, memory, (inferred,), sink)
    assert [agent for agent, _ in world.dms] == ["brigid"]
    assert (memory.pending, lost) == ((), False)


def test_a_settled_receipt_prevents_a_recovered_repeat_even_when_claims_are_busy(
    world: World, tmp_path: Path
) -> None:
    inferred = Notice("enki", "red", "o/n", 7, "h1")
    stored = replace(inferred, message="cb_0123456789ab")
    world.receipts = [{"recipient": "enki", "ping_state": "sent"}]
    poll = recovery_delivery(world, tmp_path, inferred)
    sink, _ = written()
    with claims.locked(world.state, wait=False):
        memory, lost = deliver_poll(poll, Memory(pending=(stored, inferred)), (inferred,), sink)
    assert world.asked == [stored.message]
    assert (memory.pending, lost, world.dms) == ((), False, [])


def test_the_pause_is_checked_again_before_anything_is_sent(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paused = service_policy.StartDecision("paused", "marker")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: paused)
    sink, seen = written()
    memory, lost = deliver_poll(
        delivery(world, tmp_path, as_clock=True), QUEUE, QUEUE.pending, sink
    )
    assert (memory, lost) == (QUEUE, False)
    assert world.dms == []
    assert [(event["status"], event["waiting"]) for event in seen] == [("paused", 2)]


def test_an_agent_near_its_restart_waits_without_losing_a_try(world: World, tmp_path: Path) -> None:
    always = [Job("enki", "restart", Cron.parse("* * * * *"))]
    sink, seen = written()
    memory, lost = deliver_poll(delivery(world, tmp_path, jobs=always), QUEUE, QUEUE.pending, sink)
    assert [to for to, _ in world.dms] == ["lead"]
    assert (memory.pending, lost) == (QUEUE.pending[:1], False)
    assert seen[0]["status"] == "restart-window"
    assert seen[0]["target"] == "enki"


def test_an_agent_that_waits_for_its_provider_keeps_its_message_and_its_tries(
    world: World, tmp_path: Path
) -> None:
    directory = waits(tmp_path / "config/slimemold", "enki")
    sink, seen = written()
    memory, lost = deliver_poll(delivery(world, tmp_path), QUEUE, QUEUE.pending, sink)
    assert [to for to, _ in world.dms] == ["lead"]
    assert (memory.pending, lost) == (QUEUE.pending[:1], False)
    assert (seen[0]["status"], seen[0]["target"]) == ("provider-out", "enki")
    record(directory)
    deliver_poll(delivery(world, tmp_path), memory, memory.pending, sink)
    assert [to for to, _ in world.dms] == ["lead", "enki"]


def test_an_agent_the_clock_may_not_message_is_not_messaged(world: World, tmp_path: Path) -> None:
    services = Services({}, frozenset({"enki"}))
    sink, seen = written()
    memory, _ = deliver_poll(
        delivery(world, tmp_path, services=services), QUEUE, QUEUE.pending, sink
    )
    assert [to for to, _ in world.dms] == ["enki"]
    assert [(n.to, n.tries) for n in memory.pending] == [("lead", 1)]
    assert seen[-1]["status"] == "send-failed"
    assert seen[-1]["reason"] == "lead is not in clock_recipients"


def test_a_queued_notice_this_build_has_no_words_for_is_dropped_and_fails_the_run(
    world: World, tmp_path: Path
) -> None:
    odd = Memory(pending=(Notice("enki", "later", "o/n", 7, "h1"),))
    sink, seen = written()
    memory, lost = deliver_poll(delivery(world, tmp_path), odd, odd.pending, sink)
    assert (memory.pending, lost) == ((), True)
    assert seen[0]["error"] == "no message is known for poll:o/n#7:later:h1; dropped"


def test_sending_stops_when_its_time_is_up_and_keeps_what_is_left(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SEND_SECONDS", 0)
    sink, seen = written()
    memory, lost = deliver_poll(delivery(world, tmp_path), QUEUE, QUEUE.pending, sink)
    assert (memory, lost) == (QUEUE, False)
    assert world.dms == []
    assert [(event["status"], event["waiting"]) for event in seen] == [("out-of-time", 2)]


def test_a_notice_that_stopped_being_true_before_it_could_be_sent_is_not_sent(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.run() == 0
    world.pulls = (pull(checks="FAILURE"),)
    world.refuse = ServiceError("callboard dm: no route")
    assert world.run() == 0
    world.refuse = None
    world.pulls = (pull(),)
    capsys.readouterr()
    assert world.run() == 0
    assert world.dms == [("enki", REVIEW)]
    assert [(line["status"], line.get("kind")) for line in lines(capsys)] == [
        ("withdrawn", None),
        ("sent", "review"),
    ]
    assert world.memory().pending == ()


def test_only_what_was_checked_this_run_is_sent(world: World, tmp_path: Path) -> None:
    sink, _ = written()
    memory, lost = deliver_poll(delivery(world, tmp_path), QUEUE, QUEUE.pending[1:], sink)
    assert [to for to, _ in world.dms] == ["lead"]
    assert (memory.pending, lost) == (QUEUE.pending[:1], False)


def test_a_pause_set_while_sending_stops_the_rest_of_the_batch(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decisions = [service_policy.StartDecision("allowed", "")]
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: decisions[-1])
    world.on_dm = lambda: decisions.append(service_policy.StartDecision("paused", "marker"))
    sink, seen = written()
    memory, lost = deliver_poll(
        delivery(world, tmp_path, as_clock=True), QUEUE, QUEUE.pending, sink
    )
    assert [to for to, _ in world.dms] == ["enki"]
    assert (memory.pending, lost) == (QUEUE.pending[1:], False)
    assert [event["status"] for event in seen] == ["sent", "paused"]


def test_a_review_request_that_was_never_delivered_comes_back_after_red_and_green(
    world: World,
) -> None:
    assert world.run() == 0
    world.pulls = (pull(),)
    world.refuse = ServiceError("callboard dm: no route")
    assert world.run() == 0
    world.refuse = None
    world.pulls = (pull(checks="FAILURE"),)
    assert world.run() == 0
    assert [to for to, _ in world.dms] == ["lead"]
    world.pulls = (pull(),)
    assert world.run() == 0
    assert world.dms[-1] == ("enki", REVIEW)


def test_an_undelivered_conflict_survives_a_new_head(world: World) -> None:
    assert world.run() == 0
    world.pulls = (pull(mergeable="CONFLICTING", checks="PENDING"),)
    world.refuse = ServiceError("callboard dm: no route")
    assert world.run() == 0
    world.refuse = None
    world.pulls = (pull(mergeable="CONFLICTING", checks="PENDING", head="h2"),)
    assert world.run() == 0
    told = dict(world.dms)
    assert "o/n#7 conflicts with its base branch" in told["lead"]


def test_a_stored_message_whose_wake_failed_is_not_written_again_and_fails_the_run(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.run() == 0
    world.pulls = (pull(checks="FAILURE"),)
    world.wake = "failed"
    capsys.readouterr()
    assert world.run() == 0
    (failed,) = lines(capsys)
    assert (failed["status"], failed["message"]) == ("send-failed", "cb_0123456789ab")
    assert failed["reason"] == "stored as cb_0123456789ab but lead was not woken"
    assert [(n.message, n.tries) for n in world.memory().pending] == [("cb_0123456789ab", 1)]
    assert [world.run(), world.run()] == [0, 1]
    assert (len(world.dms), world.asked) == (1, ["cb_0123456789ab"] * 2)
    gave_up = lines(capsys)[-1]
    assert gave_up["error"] == (
        "1 poll notices for lead were not delivered: "
        "stored as cb_0123456789ab but lead was not woken"
    )
    assert world.memory().pending == ()


@pytest.mark.parametrize(
    "later", [{"ping_state": "confirmed"}, {"read_at": "2026-01-01T00:00:00Z"}, {"ping": "hold"}]
)
def test_a_wake_that_went_out_meanwhile_settles_the_stored_message(
    world: World, capsys: pytest.CaptureFixture[str], later: dict[str, object]
) -> None:
    assert world.run() == 0
    world.pulls = (pull(checks="FAILURE"),)
    world.wake = "failed"
    assert world.run() == 0
    world.receipts[0].update(later)
    capsys.readouterr()
    assert world.run() == 0
    assert [(s["status"], s["target"], s["message"]) for s in lines(capsys)] == [
        ("sent", "lead", "cb_0123456789ab")
    ]
    assert (len(world.dms), world.memory().pending) == (1, ())


def test_a_wake_still_with_bellhop_waits_without_counting(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.run() == 0
    world.pulls = (pull(checks="FAILURE"),)
    world.wake = "pending"
    world.handed = "bh_0123456789ab"
    capsys.readouterr()
    assert world.run() == 0
    assert [(r["status"], r["target"], r["message"]) for r in lines(capsys)] == [
        ("waiting", "lead", "cb_0123456789ab")
    ]
    for _ in range(TRIES):
        assert world.run() == 0
    assert lines(capsys) == []
    assert [(n.message, n.tries) for n in world.memory().pending] == [("cb_0123456789ab", 0)]
    assert len(world.dms) == 1


def test_a_full_message_is_not_repeated_once_its_wake_is_confirmed(world: World) -> None:
    assert world.run() == 0
    world.pulls = tuple(pull(number=n, checks="FAILURE") for n in range(1, 17))
    world.wake = "pending"
    assert world.run() == 0
    assert len(world.memory().pending) == 16
    world.receipts[0]["ping_state"] = "confirmed"
    world.wake = "sent"
    assert world.run() == 0
    assert [len(text.splitlines()) for _, text in world.dms] == [17, 2]
    assert world.memory().pending == ()


def test_a_stored_message_is_not_resent_when_part_of_it_went_stale(world: World) -> None:
    world.config.write_text(world.config.read_text() + 'requested = "alone"\n')
    assert world.run() == 0
    world.wake = "failed"
    world.pulls = (pull(number=1), pull(number=2))
    assert world.run() == 0
    world.wake = "sent"
    owners = pull(number=1, requested=frozenset({"maintainer"}))
    world.pulls = (owners, pull(number=2), pull(number=3))
    assert world.run() == 0
    assert [text.splitlines()[1:] for to, text in world.dms[1:]] == [
        ["- o/n#3 wants your review: https://github.com/o/n/pull/3"]
    ]
    assert [(n.number, n.message) for n in world.memory().pending if n.to] == [
        (1, "cb_0123456789ab"),
        (2, "cb_0123456789ab"),
    ]


@pytest.mark.parametrize(
    ("branch", "target"), [("main", "Target branch: main\n"), (None, ""), ("bad\nref", "")]
)
def test_a_red_main_is_told_once(world: World, branch: str | None, target: str) -> None:
    world.branch = branch
    assert world.run() == 0
    world.main_checks = "FAILURE"
    assert [world.run(), world.run()] == [0, 0]
    text = (
        "From the clock. You can pass this message on unchanged.\n"
        "Repository: o/n\nKind: red-main\n"
        f"Link: https://github.com/o/n/commit/{MAIN_HEAD}\n"
        f"{target}Head commit: {MAIN_HEAD}\nChecks: https://github.com/o/n/commit/{MAIN_HEAD}/checks\n"
        f"Task key: main-n-{MAIN_HEAD[:12]}\n"
        "The default branch has failed checks. Single failing checks are not listed; the checks page has them."
    )
    assert world.dms == [("lead", text)]


OWNED = """
dev = "dev"
review = "rev"
maintainer = "maintainer"
alerts_room = "alerts"

[reviewers]
enki = ["brigid"]
brigid = ["enki"]
lu-ban = ["enki"]

[repo."o/n"]
owners = [{owners}]
"""


def test_a_red_main_stored_for_one_owner_is_not_given_to_another_when_the_owners_change(
    world: World,
) -> None:
    world.config.write_text(OWNED.format(owners='"enki", "brigid"'))
    assert world.run() == 0
    world.main_checks = "FAILURE"
    world.wake = "failed"
    assert world.run() == 0
    assert [(n.to, n.message) for n in world.memory().pending] == [("enki", "cb_0123456789ab")]
    world.config.write_text(OWNED.format(owners='"lu-ban", "brigid", "enki"'))
    world.receipts = [{**world.receipts[0], "ping_state": "confirmed"}]
    assert [world.run(), world.run()] == [0, 0]
    assert [to for to, _ in world.dms] == ["enki"]
    assert world.memory().pending == ()
    assert world.memory().repos["o/n"].red_main_told == ("enki",)
    world.config.write_text(OWNED.format(owners='"lu-ban", "brigid"'))
    assert [world.run(), world.run()] == [0, 0]
    assert [to for to, _ in world.dms] == ["enki", "lu-ban"]


def test_a_queue_that_told_every_owner_settles_on_the_one_already_written_to(
    world: World,
) -> None:
    world.config.write_text(OWNED.format(owners='"enki", "brigid"'))
    assert world.run() == 0
    world.main_checks = "FAILURE"
    before = world.memory()
    queue = (
        Notice("enki", "red-main", "o/n", None, MAIN_HEAD),
        Notice("brigid", "red-main", "o/n", None, MAIN_HEAD, message="cb_0123456789ab"),
    )
    red = replace(before.repos["o/n"], red_main=MAIN_HEAD)
    poll_memory.save(
        world.state / poll_memory.NAME, replace(before, repos={"o/n": red}, pending=queue)
    )
    world.receipts = [
        {"recipient": "brigid", "ping": "idle", "ping_state": "confirmed", "read_at": None}
    ]
    assert [world.run(), world.run()] == [0, 0]
    assert world.dms == []
    assert world.memory().pending == ()
    assert world.memory().repos["o/n"].red_main_told == ("brigid",)


def test_a_receipt_that_can_never_be_read_fails_the_run_with_its_cause(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.run() == 0
    world.pulls = (pull(checks="FAILURE"),)
    world.wake = "pending"
    assert world.run() == 0
    world.lookup = ServiceError("callboard receipts: message not found")
    assert [world.run(), world.run()] == [0, 1]
    assert lines(capsys)[-1]["error"] == (
        "1 poll notices for lead were not delivered: stored as cb_0123456789ab; "
        "its receipt could not be read: callboard receipts: message not found"
    )
    assert len(world.dms) == 1


STORED = Notice("enki", "review", "o/n", 7, "h1", tries=TRIES - 1, message="cb_0123456789ab")
FAILED_RING: list[dict[str, object]] = [
    {"recipient": "enki", "ping": "idle", "ping_state": "failed"}
]


def test_time_spent_on_receipts_counts_and_the_unread_ones_go_first_next_run(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SEND_SECONDS", 0)
    fresh = Notice("lead", "red", "o/n", 7, "h1")
    queue = Memory(pending=(fresh, STORED))
    sink, seen = written()
    memory, lost = deliver_poll(delivery(world, tmp_path), queue, queue.pending, sink)
    assert (world.asked, world.dms) == ([], [])
    assert (memory.pending, lost) == ((STORED, fresh), False)
    assert [event["status"] for event in seen] == ["out-of-time"]


def test_a_failed_wake_is_not_counted_while_its_agent_is_held_back(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = Memory(pending=(STORED,))
    world.receipts = FAILED_RING
    always = [Job("enki", "restart", Cron.parse("* * * * *"))]
    sink, _ = written()
    assert deliver_poll(delivery(world, tmp_path, jobs=always), queue, (), sink) == (queue, False)
    paused = service_policy.StartDecision("paused", "marker")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: paused)
    assert deliver_poll(delivery(world, tmp_path, as_clock=True), queue, (), sink) == (queue, False)
    world.receipts = [{"recipient": "enki", "ping": "idle", "ping_state": "confirmed"}]
    memory, lost = deliver_poll(delivery(world, tmp_path, as_clock=True), queue, (), sink)
    assert (memory.pending, lost) == ((), False)


@pytest.mark.parametrize("recovered", [False, True], ids=["ordinary", "recovered"])
def test_receipts_and_fresh_messages_each_get_a_turn(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovered: bool
) -> None:
    clock = [0.0]
    sent_at: list[float] = []
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    waiting = tuple(
        Notice("enki", "review", "o/n", n, "h1", message=f"cb_{n:012d}") for n in range(1, 9)
    )
    fresh = Notice("lead", "red", "o/n", 9, "h1")

    def board(services: Services, *args: str) -> dict[str, object]:
        if args[0] == "receipts":
            world.asked.append(args[1])
            clock[0] += 10
            entry = {"recipient": "enki", "ping_state": "pending", "bellhop_id": "bh_1"}
            return {"status": "ok", "receipts": [entry]}
        sent_at.append(clock[0])
        world.dms.append((args[1], args[2]))
        return {"status": "ok", "message": {"id": "cb_0123456789ab", "receipts": [SENT]}}

    monkeypatch.setattr(Services, "board", board)
    queue = Memory(pending=(*waiting, fresh))
    sink, _ = written()
    poll = delivery(world, tmp_path, recovered=frozenset({fresh}) if recovered else frozenset())
    memory, lost = deliver_poll(poll, queue, queue.pending, sink)
    assert [to for to, _ in world.dms] == ["lead"]
    assert sent_at == [30.0]
    assert world.asked == [n.message for n in waiting[:6]]
    assert memory.pending == (*waiting[6:], *waiting[:6])
    clock[0] = 0.0
    deliver_poll(delivery(world, tmp_path), memory, memory.pending, sink)
    assert world.asked[6:8] == [n.message for n in waiting[6:]]
    assert not lost


SENT: dict[str, object] = {"recipient": "lead", "ping": "idle", "ping_state": "sent"}


def test_a_stored_unread_message_is_still_reported_after_its_finding_came_and_went(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.run() == 0
    world.main_checks, world.wake = "FAILURE", "failed"
    assert world.run() == 0
    world.main_checks = "SUCCESS"
    assert world.run() == 0
    world.main_checks = "FAILURE"
    assert world.run() == 1
    assert (len(world.dms), len(world.asked)) == (1, 2)
    assert "stored as cb_0123456789ab but lead was not woken" in capsys.readouterr().out


def test_a_stored_message_that_was_read_settles_after_its_finding_came_and_went(
    world: World,
) -> None:
    assert world.run() == 0
    world.main_checks, world.wake = "FAILURE", "failed"
    assert world.run() == 0
    world.main_checks = "SUCCESS"
    world.receipts[0]["read_at"] = "2026-01-01T00:00:00Z"
    assert world.run() == 0
    world.main_checks = "FAILURE"
    assert [world.run(), world.run()] == [0, 0]
    assert (len(world.dms), world.memory().pending) == (1, ())


RED = Notice("lead", "red", "o/n", 7, "h1")
ASKED = Notice("lead", "changes", "o/n", 7, "enki:h1")
LEFT = "its handle does not route to its session on Callboard"
SLOT = "lead:poll:o/n#7:red:h1"
WAITS = "stored as bh_0123456789ab, not pushed yet"
Seen = list[tuple[Mapping[str, object], str | None]]


@pytest.fixture
def field(monkeypatch: pytest.MonkeyPatch) -> Field:
    spores = Field()
    real = _cmd_poll_rounds.worker_reach

    def reach(delivery: PollDelivery, until: float) -> Reach:
        true = real(delivery, until)
        return replace(spores.reach(), stopped=true.stopped, keep=true.keep)

    def read(state: Path) -> object:
        spores.reads += 1
        return spores.snapshot

    monkeypatch.setattr(_cmd_poll_rounds, "worker_reach", reach)
    monkeypatch.setattr(_cmd_common, "read_snapshot", read)
    return spores


def traced() -> tuple[Sink, Seen]:
    seen: Seen = []
    return Sink(lambda text: None, lambda event, trigger: seen.append((event, trigger))), seen


def counts(world: World) -> object:
    path = world.state / poll_worker.NAME
    return json.loads(path.read_text())["waiting"] if path.exists() else None


def shown(seen: Seen, *names: str) -> list[tuple[object, ...]]:
    return [tuple(event.get(name) for name in ("status", *names)) for event, _ in seen]


def test_shared_repo_poll_routes_only_the_workers_claim(world: World, field: Field) -> None:
    world.config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead"]\nmerged = ["ops"]'))
    assert world.run() == 0
    claims.save(world.state / claims.NAME, {"o/n": {7: "lead", 8: "lead"}})
    world.pulls = (pull(checks="FAILURE"), pull(number=8, checks="FAILURE"))
    assert world.run() == 0
    assert field.sends == [(SID, poll_worker.text(RED), KEY)]
    assert [text.splitlines()[1:] for _, text in world.dms] == [
        ["- o/n#8 has failed checks: https://github.com/o/n/pull/8"]
    ]

    world.dms.clear()
    world.pulls = ()
    world.merges = (Merge(7, "dev", "2099-01-02T00:00:00Z"),)
    assert world.run() == 0
    assert sorted(world.dms) == [
        (
            to,
            "From the clock, about pull requests:\n- o/n#7 was merged: https://github.com/o/n/pull/7",
        )
        for to in ("lead", "ops")
    ]
    assert field.sends == [(SID, poll_worker.text(RED), KEY)]


@pytest.mark.parametrize("shared", [False, True])
def test_claimed_pull_dispatched_outside_the_repository_routes_to_its_agent(
    world: World, field: Field, shared: bool
) -> None:
    field.snapshot = snap(row(lead="dispatcher"))
    if shared:
        world.config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead"]'))
        claims.save(world.state / claims.NAME, {"o/n": {7: "dispatcher"}})
    recipient = "dispatcher" if shared else "lead"
    assert world.run() == 0
    world.pulls = (pull(checks="FAILURE", mergeable="CONFLICTING"),)
    assert world.run() == 0
    world.pulls = ()
    world.merges = (Merge(7, "dev", "2099-01-02T00:00:00Z"),)
    assert world.run() == 0
    assert [to for to, _ in world.dms] == [recipient, recipient]
    assert "has failed checks" in world.dms[0][1]
    assert "conflict" in world.dms[0][1]
    assert "was merged" in world.dms[1][1]
    assert field.sends == []


def test_direct_shared_owner_claim_does_not_depend_on_dispatch(
    world: World, field: Field, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.config.write_text(CONFIG.replace('lead = "lead"', 'owners = ["lead"]'))
    assert world.run() == 0
    claims.save(world.state / claims.NAME, {"o/n": {7: "lead"}})
    field.snapshot = None
    monkeypatch.setattr(_cmd_poll_rounds, "WORKER_SHARE", 0)
    world.pulls = (pull(checks="FAILURE"),)
    assert world.run() == 0
    assert [to for to, _ in world.dms] == ["lead"]
    assert field.sends == []


def test_a_spores_red_pull_request_is_told_to_the_spore_and_the_review_to_its_reviewer(
    world: World, tmp_path: Path, field: Field
) -> None:
    sink, seen = traced()
    memory, lost = deliver_poll(delivery(world, tmp_path), QUEUE, QUEUE.pending, sink)
    assert (memory.pending, lost) == ((), False)
    assert [to for to, _ in world.dms] == ["enki"]
    assert field.sends == [(SID, poll_worker.text(RED), KEY)]
    told, trigger = seen[0]
    assert trigger == "poll:o/n#7:red:h1"
    assert {k: v for k, v in told.items() if k != "at"} == {
        "event": "poll",
        "status": "sent",
        "kind": "red",
        "repo": "o/n",
        "number": 7,
        "apply": True,
        "worker": HANDLE,
        "key": KEY,
    }
    assert shown(seen[1:], "kind", "target", "message") == [
        ("sent", "review", "enki", "cb_0123456789ab")
    ]
    assert counts(world) is None
    assert poll_memory.load(world.state / poll_memory.NAME) == memory


def test_the_dispatch_store_is_not_read_for_notices_no_spore_could_get(
    world: World, tmp_path: Path, field: Field
) -> None:
    sink, _ = traced()
    memory, _ = deliver_poll(delivery(world, tmp_path), QUEUE, QUEUE.pending[:1], sink)
    assert [to for to, _ in world.dms] == ["enki"]
    assert (field.reads, field.sends) == (0, [])
    memory, _ = deliver_poll(delivery(world, tmp_path), memory, memory.pending, sink)
    assert (field.reads, memory.pending) == (1, ())


def test_a_pull_request_no_spore_holds_goes_to_the_lead_as_before(
    world: World, tmp_path: Path, field: Field
) -> None:
    field.snapshot = snap()
    sink, seen = traced()
    memory, _ = deliver_poll(delivery(world, tmp_path), Memory(pending=(RED,)), (RED,), sink)
    assert (memory.pending, field.sends, field.probes) == ((), [], [])
    assert [to for to, _ in world.dms] == ["lead"]
    assert shown(seen) == [("sent",)]
    assert counts(world) is None


def test_a_holder_that_stays_unsure_for_three_runs_hands_the_notice_to_the_lead(
    world: World, tmp_path: Path, field: Field
) -> None:
    field.routes = {}
    memory = Memory(pending=(RED,))
    sink, seen = traced()
    for _ in (1, 2):
        memory, lost = deliver_poll(delivery(world, tmp_path), memory, memory.pending, sink)
        assert (memory.pending, lost, world.dms) == ((RED,), False, [])
    names = ("kind", "repo", "number", "worker", "runs", "reason", "target")
    assert shown(seen, *names) == [
        ("worker-deferred", "red", "o/n", 7, HANDLE, 1, LEFT, None),
        ("worker-deferred", "red", "o/n", 7, HANDLE, 2, LEFT, None),
    ]
    assert [trigger for _, trigger in seen] == ["poll:o/n#7:red:h1"] * 2
    memory, lost = deliver_poll(delivery(world, tmp_path), memory, memory.pending, sink)
    assert (memory.pending, lost, field.sends) == ((), False, [])
    assert [to for to, _ in world.dms] == ["lead"]
    assert shown(seen[2:], *names) == [
        ("worker-to-lead", "red", "o/n", 7, HANDLE, None, LEFT, "lead"),
        ("sent", "red", "o/n", 7, None, None, None, "lead"),
    ]
    assert seen[2][1] == "poll:o/n#7:red:h1"
    deliver_poll(delivery(world, tmp_path), memory, (), sink)
    assert counts(world) is None


def test_a_notice_given_to_the_lead_is_not_offered_to_the_spore_again(
    world: World, tmp_path: Path, field: Field
) -> None:
    world.state.mkdir()
    poll_worker.save(world.state / poll_worker.NAME, {poll_worker.slot(RED): poll_worker.Entry(2)})
    field.routes = {}
    world.refuse = ServiceError("callboard down")
    sink, seen = traced()
    memory, _ = deliver_poll(delivery(world, tmp_path), Memory(pending=(RED,)), (RED,), sink)
    assert [(n.to, n.tries) for n in memory.pending] == [("lead", 1)]
    field.routes, world.refuse = {HANDLE: SID}, None
    memory, _ = deliver_poll(delivery(world, tmp_path), memory, memory.pending, sink)
    assert (memory.pending, field.sends) == ((), [])
    assert [to for to, _ in world.dms] == ["lead"]
    assert shown(seen) == [("worker-to-lead",), ("send-failed",), ("sent",)]


def test_a_message_bellhop_holds_for_a_busy_spore_waits_uncounted_and_is_settled_by_its_receipt(
    world: World, tmp_path: Path, field: Field
) -> None:
    field.reply = ok(message=message("pending"))
    field.receipt = ok(messages=[message("pending")])
    memory = Memory(pending=(RED,))
    sink, seen = traced()
    for _ in range(4):
        memory, lost = deliver_poll(delivery(world, tmp_path), memory, memory.pending, sink)
        assert (memory.pending, lost, world.dms) == ((RED,), False, [])
    told = {"message": WRITTEN, "worker": HANDLE, "session": SID}
    assert counts(world) == {SLOT: {"runs": 0, "attempt": ATTEMPT, "nonce": NONCE, "told": told}}
    assert shown(seen, "worker", "reason") == [("worker-waiting", HANDLE, WAITS)]
    field.receipt = ok(messages=[message("confirmed")])
    memory, _ = deliver_poll(delivery(world, tmp_path), memory, memory.pending, sink)
    assert (memory.pending, world.dms, field.asked) == ((), [], [WRITTEN] * 4)
    assert len(field.sends) == 1
    assert shown(seen[1:], "worker", "key") == [("sent", HANDLE, KEY)]
    assert counts(world) is None


def test_a_spores_notice_is_neither_sent_nor_counted_while_the_fleet_is_paused(
    world: World, tmp_path: Path, field: Field, monkeypatch: pytest.MonkeyPatch
) -> None:
    field.routes = {}
    paused = service_policy.StartDecision("paused", "marker")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: paused)
    sink, _ = traced()
    paths = delivery(world, tmp_path, as_clock=True)
    memory, _ = deliver_poll(paths, Memory(pending=(RED,)), (RED,), sink)
    assert (memory.pending, field.probes, field.sends, world.dms) == ((RED,), [], [], [])
    assert (field.reads, counts(world)) == (0, None)


def test_a_finding_that_left_the_queue_during_a_pause_takes_its_count_with_it(
    world: World, tmp_path: Path, field: Field, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.state.mkdir()
    path = world.state / poll_worker.NAME
    gone = {poll_worker.slot(ASKED): poll_worker.Entry(3)}
    poll_worker.save(path, {poll_worker.slot(RED): poll_worker.Entry(1), **gone})
    paused = service_policy.StartDecision("paused", "marker")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: paused)
    sink, _ = traced()
    paths = delivery(world, tmp_path, as_clock=True)
    deliver_poll(paths, Memory(pending=(RED,)), (RED,), sink)
    assert poll_worker.load(path) == ({poll_worker.slot(RED): poll_worker.Entry(1)}, None)
    before = path.stat().st_mtime_ns
    deliver_poll(paths, Memory(pending=(RED,)), (RED,), sink)
    assert path.stat().st_mtime_ns == before
    deliver_poll(paths, Memory(), (), sink)
    assert not path.exists()


def test_a_pause_set_while_spores_are_told_stops_the_rest_uncounted(
    world: World, tmp_path: Path, field: Field, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = [service_policy.StartDecision("allowed", "")]
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: state[0])
    field.on_send = lambda: state.__setitem__(0, service_policy.StartDecision("paused", "marker"))
    both = Memory(pending=(RED, ASKED))
    sink, seen = traced()
    paths = delivery(world, tmp_path, as_clock=True)
    memory, _ = deliver_poll(paths, both, both.pending, sink)
    assert (memory.pending, world.dms) == ((ASKED,), [])
    assert [text for _, text, _ in field.sends] == [poll_worker.text(RED)]
    assert shown(seen) == [("sent",)]
    assert counts(world) is None


def test_a_pause_set_while_a_spore_is_checked_stops_its_send(
    world: World, tmp_path: Path, field: Field, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = [service_policy.StartDecision("allowed", "")]
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: state[0])
    field.on_probe = lambda: state.__setitem__(0, service_policy.StartDecision("paused", "m"))
    sink, seen = traced()
    paths = delivery(world, tmp_path, as_clock=True)
    memory, _ = deliver_poll(paths, Memory(pending=(RED,)), (RED,), sink)
    assert (memory.pending, field.sends, world.dms, seen) == ((RED,), [], [], [])
    assert counts(world) is None


def test_spores_get_a_share_of_the_time_and_the_rest_still_reaches_everyone_else(
    world: World, tmp_path: Path, field: Field, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cmd_poll_rounds, "WORKER_SHARE", 0)
    sink, seen = traced()
    memory, _ = deliver_poll(delivery(world, tmp_path), QUEUE, QUEUE.pending, sink)
    assert (memory.pending, field.sends, field.probes) == ((RED,), [], [])
    assert [to for to, _ in world.dms] == ["enki"]
    assert shown(seen, "target") == [("sent", "enki")]
    assert counts(world) is None


def test_a_lead_the_clock_may_not_message_gets_no_spore_lookup(
    world: World, tmp_path: Path, field: Field
) -> None:
    services = Services({}, frozenset({"enki"}))
    sink, seen = traced()
    memory, _ = deliver_poll(
        delivery(world, tmp_path, services=services), Memory(pending=(RED,)), (RED,), sink
    )
    assert (field.sends, field.probes, field.reads) == ([], [], 0)
    assert [(n.to, n.tries) for n in memory.pending] == [("lead", 1)]
    assert shown(seen) == [("send-failed",)]


def test_the_spore_of_a_lead_the_clock_may_message_is_told_though_it_is_not_listed(
    world: World, tmp_path: Path, field: Field
) -> None:
    services = Services({}, frozenset({"lead", "enki"}))
    sink, _ = traced()
    memory, _ = deliver_poll(
        delivery(world, tmp_path, services=services), Memory(pending=(RED,)), (RED,), sink
    )
    assert (memory.pending, world.dms) == ((), [])
    assert [session for session, _, _ in field.sends] == [SID]
    assert poll_memory.load(world.state / poll_memory.NAME) == memory


def test_a_count_file_that_cannot_be_read_is_reported_and_replaced(
    world: World, tmp_path: Path, field: Field
) -> None:
    world.state.mkdir()
    (world.state / poll_worker.NAME).write_text("{")
    field.routes = {}
    sink, seen = traced()
    _, lost = deliver_poll(delivery(world, tmp_path), Memory(pending=(RED,)), (RED,), sink)
    assert shown(seen) == [("worker-ledger-unread",), ("worker-deferred",)]
    assert counts(world) == {SLOT: {"runs": 1, "attempt": None, "nonce": None, "told": None}}
    assert lost is False


def test_a_count_file_that_cannot_be_written_tells_the_lead_and_fails_the_run(
    world: World, tmp_path: Path, field: Field
) -> None:
    world.state.mkdir()
    (world.state / poll_worker.NAME).mkdir()
    (world.state / poll_worker.NAME / "in-the-way").write_text("")
    sink, seen = traced()
    memory, lost = deliver_poll(delivery(world, tmp_path), QUEUE, QUEUE.pending, sink)
    assert (memory.pending, lost, field.sends) == ((), True, [])
    assert sorted(to for to, _ in world.dms) == ["enki", "lead"]
    assert shown(seen)[:3] == [
        ("worker-ledger-unread",),
        ("worker-to-lead",),
        ("worker-ledger-unwritten",),
    ]
    assert str(seen[1][0]["reason"]).startswith("the count file could not be written: ")
    assert str(seen[2][0]["error"]).startswith("poll-workers.json could not be written: ")


def test_the_clock_reaches_a_spore_through_its_own_stores_and_signs_what_it_sends(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[tuple[str, ...], float]] = []

    def call(self: Services, *args: str, timeout: float = 12) -> dict[str, object]:
        calls.append((args, timeout))
        return ok(message=message("sent"), messages=[])

    monkeypatch.setattr(Services, "call", call)
    for recipients, sender in ((frozenset({"lead"}), ("--from", "slimemold-clock")), (None, ())):
        base = delivery(world, tmp_path, services=Services({}, recipients))
        reach = _cmd_poll_rounds.worker_reach(base, time.monotonic() + 60)
        reach.send(SID, "text", "key")
        sent = ("bellhop", "send", "--session-only", SID, "text", *sender, "--key", "key")
        assert calls.pop() == (sent, 5)
    reach.status(WRITTEN)
    assert calls == [(("bellhop", "status", WRITTEN), 5)]
    record_request(world.state, Request("project", "work", "lead", "profile", "Fixture"))
    found = read_snapshot(world.state)
    assert found is not None
    assert reach.version() == found["version"]
    assert os.getpid() in reach.table()
    first, second = reach.nonce(), reach.nonce()
    assert first != second
    assert poll_worker.NONCE.fullmatch(first)
    entry = poll_worker.Entry(1, ATTEMPT, first)
    reach.keep({"a": entry})
    assert poll_worker.load(world.state / poll_worker.NAME) == ({"a": entry}, None)
    store = tmp_path / "data/callboard/callboard.sqlite"
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute(
            "CREATE TABLE participants (handle TEXT PRIMARY KEY, kind TEXT, route TEXT, "
            "pruned_at TEXT, peer TEXT)"
        )
        db.execute("INSERT INTO participants VALUES (?, 'agent', ?, NULL, NULL)", (HANDLE, SID))
    store.chmod(0o600)
    homed = replace(base, paths=replace(base.paths, env={"XDG_DATA_HOME": str(tmp_path / "data")}))
    roster = _cmd_poll_rounds.worker_reach(homed, time.monotonic() + 60).roster()
    assert roster is not None
    assert roster.routes == {HANDLE: SID}


def test_a_spores_turn_stops_for_a_pause_and_at_its_time(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = delivery(world, tmp_path, as_clock=True)
    state = [service_policy.StartDecision("allowed", "")]
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: state[0])
    assert _cmd_poll_rounds.worker_reach(base, time.monotonic() + 60).stopped() is None
    assert _cmd_poll_rounds.worker_reach(base, time.monotonic()).stopped() == "out of time"
    state[0] = service_policy.StartDecision("paused", "marker")
    assert _cmd_poll_rounds.worker_reach(base, time.monotonic() + 60).stopped() == "paused"


def test_an_unreachable_github_is_copied_to_the_named_agents_and_a_review_request_is_not(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "config/slimemold"
    config.mkdir(parents=True)
    (config / "config.toml").write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "wrap"\n'
        'bellhop_config = "bellhop.toml"\ndefault_cwd = "work"\n'
        'clock_recipients = ["watcher"]\n[homes]\n'
    )
    (config / "alert-copies.toml").write_text('agents = ["watcher"]\n')
    assert world.run() == 0
    world.pulls = (asked(),)
    assert world.run() == 0
    ((_, request, _),) = world.alerts
    assert "review" in request
    assert [agent for agent, _ in world.dms if agent == "watcher"] == []

    def unreachable(*args: object, **kwargs: object) -> Snapshot:
        raise Unreachable("no route")

    monkeypatch.setattr(_cmd_poll, "fetch", unreachable)
    since = int(time.time()) - 2 * poll_memory.OUTAGE
    poll_memory.save(
        world.state / poll_memory.NAME, replace(world.memory(), unreachable_since=since)
    )
    identities: list[object] = []
    board = world.board

    def noted(services: Services, *args: str) -> dict[str, object]:
        identities.append(services.clock_recipients)
        return board(*args)

    monkeypatch.setattr(Services, "board", noted)
    world.run()
    world.run()
    assert identities == [None]
    room, key, text = world.alerts[-1]
    assert (room, key) == ("alerts", f"slimemold-poll-unreachable-{since}")
    assert [text for agent, text in world.dms if agent == "watcher"] == [
        f"From the clock, a copy of an alert to the room:\n{text}\nAlert key: {key}"
    ]


def under_restart(world: World) -> None:
    minute = int(time.time() // 60)
    asked = Intent("restart", "old", True, "cb_0123456789ab")
    Journal(world.state).save(restart_record.slot_at("enki", minute), asked)
    restart_record.save(
        world.state, restart_record.Round("a" * 32, minute * 60, False, {"enki": (minute,)})
    )


def test_an_agent_restarted_on_demand_waits_without_losing_a_try(
    world: World, tmp_path: Path
) -> None:
    waiting = delivery(world, tmp_path)
    under_restart(world)
    sink, seen = written()
    memory, lost = deliver_poll(waiting, QUEUE, QUEUE.pending, sink)
    assert [to for to, _ in world.dms] == ["lead"]
    assert (memory.pending, lost) == (QUEUE.pending[:1], False)
    assert (seen[0]["status"], seen[0]["target"]) == ("restart-window", "enki")


def test_every_poll_sender_waits_for_an_on_demand_restart(world: World, tmp_path: Path) -> None:
    waiting = delivery(world, tmp_path)
    allowed = frozenset({"enki", "lead"})
    under_restart(world)
    assert _cmd_poll_rounds.poll_send_gate(waiting, "enki", allowed) == "restart-window"
    assert _cmd_poll_rounds.poll_send_gate(waiting, "lead", allowed) is None


def test_posted_recovered_notice_checks_receipt_only_and_is_never_resent_after_transfer(
    world: World, tmp_path: Path
) -> None:
    posted = Notice("lead", "red", "o/n", 7, "h1", tries=1, message="cb_0123456789ab")
    duplicate = Notice("lead", "red", "o/n", 7, "h1")
    world.receipts = [
        {
            "recipient": "lead",
            "ping": "idle",
            "ping_state": "pending",
            "bellhop_id": "bh_0123456789ab",
            "read_at": None,
        }
    ]
    shared = world.config.read_text().replace(
        'lead = "lead"', 'owners = ["lead", "other"]\nreview = "author"'
    )
    world.config.write_text(shared)
    claims.save(world.state / claims.NAME, {"o/n": {7: "other"}})
    waiting = delivery(world, tmp_path, recovered=frozenset({duplicate}))
    sink, _ = written()
    memory, failed = deliver_poll(waiting, Memory(pending=(posted, duplicate)), (duplicate,), sink)
    assert (world.asked, world.dms, failed) == (["cb_0123456789ab"], [], False)
    assert memory.pending == (posted,)


def test_poll_apply_with_maintainer_notices_off_skips_maintainer_but_sends_outage_alert(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
        'maintainer_notices = false\n[repo."o/n"]\nlead = "lead"\nreview = "author"\n'
    )
    argv = ["poll", "--apply", "--config", str(world.config), "--state-dir", str(world.state)]
    assert main(argv) == 0

    world.pulls = (
        Pull(7, "dev", False, "h1", "SUCCESS", "MERGEABLE", frozenset({"maintainer"}), ()),
    )
    assert main(argv) == 0
    assert world.alerts == []

    since = int(time.time()) - 4000
    saved = poll_memory.load(world.state / poll_memory.NAME)
    assert saved is not None
    poll_memory.save(world.state / poll_memory.NAME, replace(saved, unreachable_since=since))
    monkeypatch.setattr(
        _cmd_poll, "fetch", lambda *_a, **_kw: (_ for _ in ()).throw(Unreachable("down"))
    )
    assert main(argv) == 0
    assert [(room, key) for room, key, _ in world.alerts] == [
        ("alerts", f"slimemold-poll-unreachable-{since}")
    ]
