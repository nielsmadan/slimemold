import json
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold import cli, poll_memory, service_policy
from slimemold.alerts import Alert, lock, sender_executable
from slimemold.cli import ClockPaths, PollDelivery, deliver_poll, main
from slimemold.clock_io import ServiceError, Services
from slimemold.events import Sink
from slimemold.poll import Pull, Review, Snapshot
from slimemold.poll import load_settings as load_poll
from slimemold.poll_delivery import TRIES
from slimemold.poll_memory import Memory, Notice
from slimemold.schedule import Cron, Job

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


class World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.config = tmp_path / "poll.toml"
        self.config.write_text(CONFIG)
        self.state = tmp_path / "state"
        self.pulls: tuple[Pull, ...] = ()
        self.main_checks = "SUCCESS"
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
        monkeypatch.setattr(cli, "fetch", self.fetch)
        monkeypatch.setattr(cli, "send", self.send)
        monkeypatch.setattr(Services, "board", self.board)

    def fetch(
        self,
        slug: str,
        token: str,
        since: str | None = None,
        expired: Callable[[], bool] = lambda: False,
    ) -> Snapshot:
        return Snapshot("m", self.main_checks, None, self.pulls, ())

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
    kept = "".join(path.read_text(errors="replace") for path in world.state.iterdir())
    assert "secret" not in printed.out + printed.err + kept
    assert len(world.dms) == 1


def delivery(world: World, tmp_path: Path, **changes: object) -> PollDelivery:
    settings = load_poll(world.config)
    assert settings is not None
    world.state.mkdir(exist_ok=True)
    paths = ClockPaths(tmp_path, tmp_path / "config", world.state, {})
    base = PollDelivery(settings, Services({}, None), (), paths, as_clock=False)
    return replace(base, **changes)  # type: ignore[arg-type]


def written() -> tuple[Sink, list[Mapping[str, object]]]:
    seen: list[Mapping[str, object]] = []
    return Sink(lambda text: None, lambda event, trigger: seen.append(event)), seen


QUEUE = Memory(
    pending=(Notice("enki", "review", "o/n", 7, "h1"), Notice("lead", "red", "o/n", 7, "h1"))
)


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
    monkeypatch.setattr(cli, "POLL_SEND_SECONDS", 0)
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
    assert world.run() == 0
    capsys.readouterr()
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


def test_a_red_main_is_told_once(world: World) -> None:
    assert world.run() == 0
    world.main_checks = "FAILURE"
    assert [world.run(), world.run()] == [0, 0]
    text = (
        "From the clock, about pull requests:\n"
        "- o/n: the default branch has failed checks, and it is yours to look into: https://github.com/o/n/actions"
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
        Notice("enki", "red-main", "o/n", None, "m"),
        Notice("brigid", "red-main", "o/n", None, "m", message="cb_0123456789ab"),
    )
    red = replace(before.repos["o/n"], red_main="m")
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
    monkeypatch.setattr(cli, "POLL_SEND_SECONDS", 0)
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


def test_receipts_and_fresh_messages_each_get_a_turn(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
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
        world.dms.append((args[1], args[2]))
        return {"status": "ok", "message": {"id": "cb_0123456789ab", "receipts": [SENT]}}

    monkeypatch.setattr(Services, "board", board)
    queue = Memory(pending=(*waiting, fresh))
    sink, _ = written()
    memory, lost = deliver_poll(delivery(world, tmp_path), queue, queue.pending, sink)
    assert [to for to, _ in world.dms] == ["lead"]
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
