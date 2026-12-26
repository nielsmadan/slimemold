import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from rules_fixture import install_list
from slimemold import claims as pull_claims
from slimemold import cli, poll_stale, pull_list, service_policy
from slimemold.alerts import lock
from slimemold.clock_io import ServiceError
from slimemold.poll import WITHHELD
from slimemold.schedule import Cron, Job
from test_poll_idle import SYNC
from test_poll_send import lines
from test_pulls_cli import STARTED
from test_stale_pulls import DAY, QUIET, Board, Capture, aged, ended_by_close, snapshot

URL = "https://github.com/o/read/pull"
ONE = f"""From the clock: this pull request has had no update for 3 days or more.
- o/read#12: 3 days, waits for its merge: {URL}/12
Do one of these: continue it, park it with a reason (slimemold pr park {URL}/12 --reason "<why it waits>"), or close it."""
CLOCK = ["poll", "--as-clock", "--apply"]


class Nudged(Board):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.recipients("lead-r", "alder")
        self.ledger = self.state / "poll-stale.json"
        self.unclaimed = self.read["o/shared"]
        self.read = {**self.read, "o/read": snapshot(aged(12, QUIET)), "o/shared": snapshot()}

    def recipients(self, *names: str) -> None:
        self.sync.write_text(SYNC.replace('["lead"]', json.dumps(names)))

    def later(self, seconds: int) -> None:
        self.now += seconds

    def preview(self) -> int:
        return cli.main(["poll", "--config", str(self.config), "--state-dir", str(self.state)])

    def nudges(self) -> list[tuple[str, str]]:
        return [(to, text) for to, text in self.dms if text.startswith("From the clock: th")]

    def service(
        self,
        patch: pytest.MonkeyPatch,
        administrator_list: frozenset[str] | None = frozenset({"lead-r"}),
    ) -> None:
        home = self.config.parent.parent
        paths = cli.ClockPaths(home.parent, home, self.state, {})
        policy = service_policy.ClockPolicy(administrator_list)
        patch.setattr(cli, "clock_paths", lambda args: paths)
        patch.setattr(cli, "service_paths", lambda p: p)
        patch.setattr(service_policy, "installed_policy", lambda: policy)


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Nudged:
    return Nudged(tmp_path, monkeypatch)


def refuse_to_save(*args: object) -> None:
    raise OSError("fixture disk")


def told(board: Nudged) -> dict[str, object]:
    found: dict[str, object] = json.loads(board.ledger.read_text())
    return found


def nudge_lines(capsys: Capture) -> list[dict[str, object]]:
    return [
        line
        for line in lines(capsys)
        if line.get("kind") == "stale"
        or line["status"] in ("recipient-removed", "gave-up", "send-failed", "withdrawn")
        or line["status"] in ("paused", "restart-window", "stale-nudge-error")
    ]


def test_an_agent_gets_one_message_with_all_its_stale_pull_requests_oldest_first(
    board: Nudged, capsys: Capture
) -> None:
    board.read["o/read"] = snapshot(
        aged(12, QUIET),
        aged(10, 9 * DAY + 5, draft=True),
        aged(11, 5 * DAY, checks="FAILURE"),
        aged(9, 4 * DAY, checks="PENDING"),
        aged(8, QUIET - 1),
    )
    assert board.run() == 0
    assert board.nudges() == [
        (
            "lead-r",
            f"""From the clock: these pull requests have had no update for 3 days or more.
- o/read#10: 9 days, waits for you: {URL}/10
- o/read#11: 5 days, its checks failed: {URL}/11
- o/read#9: 4 days, its checks have not finished: {URL}/9
- o/read#12: 3 days, waits for its merge: {URL}/12
For each one, do one of these: continue it, park it with a reason (slimemold pr park <url> --reason "<why it waits>"), or close it.""",
        )
    ]
    sent = nudge_lines(capsys)
    assert [(s["status"], s["number"], s["target"], s["message"]) for s in sent] == [
        ("sent", n, "lead-r", "cb_0123456789ab") for n in (10, 11, 9, 12)
    ]


def test_a_told_pull_request_is_quiet_for_one_period_then_told_again(
    board: Nudged, capsys: Capture
) -> None:
    assert board.run() == 0
    assert board.nudges() == [("lead-r", ONE)]
    board.later(QUIET - 1)
    assert board.run() == 0
    assert len(board.nudges()) == 1
    board.later(1)
    assert board.run() == 0
    assert board.nudges()[1:] == [("lead-r", ONE.replace("12: 3 days", "12: 6 days"))]
    updated = STARTED - QUIET
    for turn in (1, 2):
        trigger = f"poll:o/read#12:stale:{updated}-{turn}"
        capsys.readouterr()
        assert cli.main(["trace", trigger, "--state-dir", str(board.state)]) == 0
        assert json.loads(capsys.readouterr().out)["trigger"]["target"] == "lead-r"


def test_an_update_starts_the_quiet_time_and_the_telling_over(board: Nudged) -> None:
    assert board.run() == 0
    board.later(DAY)
    fresh = aged(12, -DAY)
    board.read["o/read"] = snapshot(fresh)
    assert board.run() == 0
    board.later(QUIET - 1)
    assert board.run() == 0
    assert len(board.nudges()) == 1
    board.later(1)
    assert board.run() == 0
    assert board.nudges()[1:] == [("lead-r", ONE)]


def test_an_update_soon_after_a_message_is_told_as_soon_as_it_is_quiet_again(
    board: Nudged,
) -> None:
    board.rule.write_text("quiet_days = 1\n")
    board.read["o/read"] = snapshot(aged(12, DAY))
    assert board.run() == 0
    board.read["o/read"] = snapshot(aged(12, DAY - 60))
    board.later(60)
    assert board.run() == 0
    assert len(board.nudges()) == 2


def test_a_new_agent_is_told_once_inside_the_quiet_period(board: Nudged) -> None:
    assert board.run() == 0
    board.config.write_text(board.config.read_text().replace("lead-r", "alder"))
    assert [board.run(), board.run()] == [0, 0]
    assert board.nudges() == [("lead-r", ONE), ("alder", ONE)]


def test_an_undelivered_message_is_tried_again_and_does_not_count_as_told(
    board: Nudged, capsys: Capture
) -> None:
    board.refuse = ServiceError("fixture")
    assert board.run() == 0
    assert [(s["status"], s["reason"]) for s in nudge_lines(capsys)] == [("send-failed", "fixture")]
    assert told(board)["told"] == {}
    board.refuse = None
    assert [board.run(), board.run()] == [0, 0]
    assert board.nudges() == [("lead-r", ONE)]


def test_three_failures_fail_the_run_once_by_name_and_then_wait_one_period(
    board: Nudged, capsys: Capture
) -> None:
    board.read["o/read"] = snapshot(aged(12, QUIET), aged(10, QUIET))
    board.refuse = ServiceError("fixture")
    assert [board.run(), board.run()] == [0, 0]
    capsys.readouterr()
    assert board.run() == 1
    assert [s["error"] for s in nudge_lines(capsys)] == [
        "2 poll notices for lead-r were not delivered: fixture (o/read#10, o/read#12)"
    ]
    assert board.run() == 0
    assert nudge_lines(capsys) == []
    board.refuse = None
    board.later(QUIET - 1)
    assert board.run() == 0
    assert board.nudges() == []
    board.later(1)
    assert board.run() == 0
    assert len(board.nudges()) == 1


def test_a_stored_message_is_never_written_twice_and_its_receipt_settles(board: Nudged) -> None:
    board.wake, board.handed = "pending", "bh_0123456789ab"
    assert [board.run(), board.run()] == [0, 0]
    assert len(told(board)["pending"]) == 1  # type: ignore[arg-type]
    board.later(QUIET + DAY)
    assert board.run() == 0
    assert board.nudges() == [("lead-r", ONE)]
    board.receipts[0]["ping_state"] = "sent"
    assert board.run() == 0
    assert told(board)["pending"] == []
    board.later(QUIET - 1)
    assert board.run() == 0
    assert board.nudges() == [("lead-r", ONE)]
    board.wake = "sent"
    board.later(1)
    assert board.run() == 0
    assert len(board.nudges()) == 2


def test_a_ring_that_fails_three_times_fails_the_run_once_and_waits_one_period(
    board: Nudged, capsys: Capture
) -> None:
    board.wake = "failed"
    assert [board.run(), board.run()] == [0, 0]
    capsys.readouterr()
    board.later(DAY)
    assert board.run() == 1
    cause = "stored as cb_0123456789ab but lead-r was not woken"
    assert [s["error"] for s in nudge_lines(capsys)] == [
        f"1 poll notices for lead-r were not delivered: {cause} (o/read#12)"
    ]
    board.later(QUIET - 1)
    assert board.run() == 0
    assert board.nudges() == [("lead-r", ONE)]
    board.later(1)
    assert board.run() == 0
    assert len(board.nudges()) == 2


@pytest.mark.parametrize("rule", [None, "quiet_days = 0"])
def test_a_stored_message_is_followed_to_its_receipt_without_a_usable_rule(
    board: Nudged, rule: str | None
) -> None:
    board.wake = "failed"
    assert board.run() == 0
    if rule is None:
        board.rule.unlink()
    else:
        board.rule.write_text(rule)
    assert [board.run(), board.run(), board.run()] == [0, 1, 0]
    assert told(board)["pending"] == []
    assert board.nudges() == [("lead-r", ONE)]


def test_an_old_receipt_does_not_undo_what_a_new_agent_was_told(board: Nudged) -> None:
    board.wake, board.handed = "pending", "bh_0123456789ab"
    assert board.run() == 0
    old = board.receipts
    board.config.write_text(board.config.read_text().replace("lead-r", "alder"))
    board.wake = "sent"
    assert board.run() == 0
    assert [to for to, _ in board.nudges()] == ["lead-r", "alder"]
    assert [n["to"] for n in told(board)["pending"]] == ["lead-r"]  # type: ignore[attr-defined]
    old[0]["ping_state"] = "sent"
    board.receipts = old
    assert [board.run(), board.run()] == [0, 0]
    assert told(board)["pending"] == []
    assert len(board.nudges()) == 2


def test_an_agent_that_may_not_be_told_does_not_hold_up_the_next(
    board: Nudged, capsys: Capture
) -> None:
    text = board.config.read_text().replace("lead-f", "alder").replace('"maintainer"', '"author"')
    board.config.write_text(text)
    board.read["o/failed"] = snapshot(aged(4, 9 * DAY))
    board.recipients("lead-r")
    assert board.run() == 0
    assert [(s["status"], s["target"]) for s in nudge_lines(capsys)] == [
        ("recipient-removed", "alder"),
        ("sent", "lead-r"),
    ]
    assert board.nudges() == [("lead-r", ONE)]


def test_each_agent_gets_its_own_and_a_repository_may_have_capitals(board: Nudged) -> None:
    text = board.config.read_text().replace("o/read", "O/Read")
    board.config.write_text(text.replace("lead-f", "alder").replace('"maintainer"', '"author"'))
    board.read = {
        "O/Read": snapshot(aged(12, QUIET)),
        "o/failed": snapshot(aged(4, 9 * DAY, mergeable="CONFLICTING")),
        "o/shared": snapshot(),
    }
    assert board.run() == 0
    other = ONE.replace("o/read", "o/failed").replace("12", "4").replace("3 days, ", "9 days, ")
    assert board.nudges() == [
        ("alder", other.replace("waits for its merge", "has a conflict")),
        ("lead-r", ONE.replace("o/read", "O/Read")),
    ]
    assert board.run() == 0
    assert len(board.nudges()) == 2


def test_every_state_an_agent_can_be_asked_about_has_words() -> None:
    nobody_is_asked = {"maintainer", "nobody", "nothing"}
    assert {*poll_stale.WAITS, "checks"} == {*pull_list.KINDS} - nobody_is_asked


def test_no_message_starts_after_the_time_is_up(
    board: Nudged, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = [0.0]
    look = cli.stale_view

    def slow(*args: Any) -> poll_stale.View:
        late[0] += 30
        return look(*args)

    began = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: began + late[0])
    monkeypatch.setattr(cli, "stale_view", slow)
    monkeypatch.setattr(cli, "POLL_SECONDS", 60)
    monkeypatch.setattr(cli, "POLL_SEND_SECONDS", 40)
    assert board.run() == 0
    assert board.nudges() == []
    assert "out-of-time" in [line["status"] for line in lines(capsys)]
    assert [n["tries"] for n in told(board)["pending"]] == [0]  # type: ignore[attr-defined]


def test_a_record_over_its_size_limit_is_not_written_and_sends_nothing(
    board: Nudged, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(poll_stale, "STORE", replace(poll_stale.STORE, limit=100))
    assert board.run() == 1
    assert [s["status"] for s in nudge_lines(capsys)] == ["stale-nudge-error"]
    assert (board.dms, board.ledger.exists()) == ([], False)


def test_more_than_fifteen_follow_with_the_next_run(board: Nudged) -> None:
    board.read["o/read"] = snapshot(*(aged(n, QUIET + 100 - n) for n in range(1, 18)))
    assert [board.run(), board.run(), board.run()] == [0, 0, 0]
    first, second = (text for _, text in board.nudges())
    assert [f"#{n}:" in first for n in range(1, 18)] == [True] * 15 + [False] * 2
    assert "\n2 more follow with the next run.\n" in first
    assert [f"#{n}:" in second for n in range(1, 18)] == [False] * 15 + [True] * 2


def test_an_agent_outside_clock_recipients_gets_nothing_and_the_event_says_so(
    board: Nudged, capsys: Capture
) -> None:
    board.recipients("alder")
    assert board.run() == 0
    assert [(s["status"], s["target"]) for s in nudge_lines(capsys)] == [
        ("recipient-removed", "lead-r")
    ]
    assert board.dms == []
    board.recipients("lead-r")
    assert board.run() == 0
    assert board.nudges() == [("lead-r", ONE)]


@pytest.mark.parametrize("reason", ["paused", "restart-window"])
def test_a_pause_or_a_restart_window_holds_the_message(
    board: Nudged, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    board.service(monkeypatch)
    decision = service_policy.StartDecision("paused" if reason == "paused" else "allowed", "")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: decision)
    jobs = [Job("lead-r", "restart", Cron.parse("* * * * *"))] if reason != "paused" else []
    monkeypatch.setattr(cli, "scheduled", lambda schedule: jobs)
    assert cli.main(CLOCK) == 0
    assert board.nudges() == []
    assert [n["tries"] for n in told(board)["pending"]] == [0]  # type: ignore[attr-defined]
    decision = service_policy.StartDecision("allowed", "")
    jobs.clear()
    assert cli.main(CLOCK) == 0
    assert board.nudges() == [("lead-r", ONE)]


@pytest.mark.parametrize("change", ["paused", "policy", "recipients", "rule", "parked"])
def test_a_change_after_the_first_look_stops_the_message(
    board: Nudged, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    board.service(monkeypatch)
    marker = tmp_path / "paused"
    policy = service_policy.ClockPolicy(frozenset({"lead-r"}), marker)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    monkeypatch.setattr(service_policy, "require_protected_directory", lambda *args: None)
    real = poll_stale.advance
    looks = []

    def advance(*args: object) -> object:
        nonlocal policy
        found = real(*args)  # type: ignore[arg-type]
        looks.append(found)
        if len(looks) == 1:
            if change == "paused":
                marker.touch()
            elif change == "policy":
                policy = service_policy.ClockPolicy(frozenset({"alder"}), marker)
            elif change == "recipients":
                board.recipients("alder")
            elif change == "rule":
                board.rule.unlink()
            else:
                assert board.park("o/read#12") == 0
        return found

    monkeypatch.setattr(poll_stale, "advance", advance)
    assert cli.main(CLOCK) == 0
    assert looks and board.nudges() == []


def test_a_message_goes_out_when_nothing_changes_after_the_first_look(
    board: Nudged, monkeypatch: pytest.MonkeyPatch
) -> None:
    board.service(monkeypatch)
    assert cli.main(CLOCK) == 0
    assert board.nudges() == [("lead-r", ONE)]


def test_a_pull_request_without_an_agent_or_waiting_for_the_maintainer_is_not_nudged(
    board: Nudged,
) -> None:
    board.recipients("lead-r", "lead-f", "alder")
    board.read = {**board.read, "o/read": snapshot(), "o/shared": board.unclaimed}
    assert board.run() == 0
    assert board.nudges() == []
    assert not board.ledger.exists()


def test_a_claimed_pull_request_is_nudged_at_its_claimant(board: Nudged) -> None:
    board.read = {**board.read, "o/read": snapshot(), "o/shared": board.unclaimed}
    board.agent = "alder"
    assert board.pr("claim", "o/shared#7", "--config", str(board.config)) == board.run() == 0
    assert [to for to, _ in board.nudges()] == ["alder"]


@pytest.fixture
def claimed(board: Nudged) -> Nudged:
    board.read = {**board.read, "o/read": snapshot(), "o/shared": board.unclaimed}
    board.agent = "alder"
    assert board.pr("claim", "o/shared#7", "--config", str(board.config)) == 0
    return board


@pytest.mark.parametrize(
    "claims", [None, {}, {"O/Shared": {7: "lead-r"}, "o/shared": {7: "alder"}}]
)
def test_a_listed_agent_whose_claim_no_longer_stands_is_not_nudged(
    claimed: Nudged, capsys: Capture, claims: dict[str, dict[int, str]] | None
) -> None:
    claimed.recipients("lead-r")
    assert claimed.run() == 0
    assert claimed.nudges() == []
    path = claimed.state / pull_claims.NAME
    path.unlink()
    if claims is not None:
        pull_claims.save(path, claims)
    claimed.recipients("lead-r", "alder")
    claimed.later(60)
    capsys.readouterr()
    assert claimed.preview() == 0
    assert nudge_lines(capsys) == []
    assert claimed.run() == 0
    assert claimed.nudges() == []
    assert claimed.park("o/shared#7") == 1
    capsys.readouterr()
    assert claimed.show() == 0
    listed = json.loads(capsys.readouterr().out)["repos"]
    shared = next(r for r in listed if r["repo"] == "o/shared")["pulls"][0]
    assert (shared["agent"], shared["stale"]) == ("alder", True)


def test_a_waiting_message_follows_the_claim(claimed: Nudged, capsys: Capture) -> None:
    claimed.refuse = ServiceError("fixture")
    assert claimed.run() == 0
    claimed.refuse = None
    pull_claims.save(claimed.state / pull_claims.NAME, {"o/shared": {7: "lead-r"}})
    capsys.readouterr()
    assert claimed.run() == 0
    assert [to for to, _ in claimed.nudges()] == ["lead-r"]


def test_a_claim_removed_after_the_first_look_stops_the_message(
    claimed: Nudged, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = poll_stale.advance

    def advance(*args: Any) -> object:
        found = real(*args)
        (claimed.state / pull_claims.NAME).unlink(missing_ok=True)
        return found

    monkeypatch.setattr(poll_stale, "advance", advance)
    assert claimed.run() == 0
    assert claimed.nudges() == []
    assert not claimed.ledger.exists()


@pytest.mark.parametrize("moment", ["before the first look", "after the first look"])
@pytest.mark.parametrize("edit", ["lead", "off", "damaged"])
def test_poll_settings_changed_after_the_list_was_stored_hold_new_messages(
    board: Nudged, monkeypatch: pytest.MonkeyPatch, moment: str, edit: str
) -> None:
    whole = board.config.read_text()
    moved = whole.replace("lead-r", "alder")
    round_, look = cli.run_idle_round, poll_stale.advance

    def change() -> None:
        if edit == "off":
            board.config.unlink()
        else:
            board.config.write_text(moved if edit == "lead" else "{")

    def idle(*args: Any) -> bool:
        change()
        return round_(*args)

    def advance(*args: Any) -> object:
        found = look(*args)
        change()
        return found

    with monkeypatch.context() as patch:
        if moment == "before the first look":
            patch.setattr(cli, "run_idle_round", idle)
        else:
            patch.setattr(poll_stale, "advance", advance)
        assert board.run() == 0
    assert board.nudges() == []
    board.config.write_text(moved)
    assert board.run() == 0
    assert [to for to, _ in board.nudges()] == ["alder"]


def test_a_receipt_is_settled_when_the_poll_settings_changed(
    board: Nudged, monkeypatch: pytest.MonkeyPatch
) -> None:
    board.wake, board.handed = "pending", "bh_0123456789ab"
    assert board.run() == 0
    board.receipts[0]["ping_state"] = "sent"
    round_ = cli.run_idle_round

    def idle(*args: Any) -> bool:
        board.config.write_text(board.config.read_text().replace("lead-r", "alder"))
        return round_(*args)

    monkeypatch.setattr(cli, "run_idle_round", idle)
    assert board.run() == 0
    assert told(board)["pending"] == []
    assert [to for to, _ in board.nudges()] == ["lead-r"]


def test_a_pull_request_claimed_after_the_last_read_waits_for_the_next_one(
    board: Nudged, capsys: Capture
) -> None:
    board.read = {**board.read, "o/read": snapshot(), "o/shared": board.unclaimed}
    assert board.run() == 0
    board.agent = "alder"
    assert board.pr("claim", "o/shared#7", "--config", str(board.config)) == 0
    capsys.readouterr()
    assert board.preview() == 0
    assert nudge_lines(capsys) == []
    assert board.run() == 0
    assert [to for to, _ in board.nudges()] == ["alder"]


def test_a_list_this_poll_could_not_store_asks_nobody_even_within_one_second(
    board: Nudged, monkeypatch: pytest.MonkeyPatch
) -> None:
    board.rule.unlink()
    assert board.run() == 0
    board.rule.write_text("quiet_days = 3\n")
    board.read["o/read"] = snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(pull_list, "save", refuse_to_save)
        assert board.run() == 0
    assert board.nudges() == []


def test_a_list_that_could_not_be_stored_still_settles_a_receipt(
    board: Nudged, monkeypatch: pytest.MonkeyPatch
) -> None:
    board.wake, board.handed = "pending", "bh_0123456789ab"
    assert board.run() == 0
    board.receipts[0]["ping_state"] = "sent"
    monkeypatch.setattr(pull_list, "save", refuse_to_save)
    assert board.run() == 0
    assert told(board)["pending"] == []
    assert len(board.nudges()) == 1


@pytest.mark.parametrize("doubt", ["down", "cut", "cut off", "withheld", "not stored"])
def test_a_read_that_is_not_whole_nudges_nobody_and_keeps_what_waited(
    board: Nudged, monkeypatch: pytest.MonkeyPatch, doubt: str
) -> None:
    board.refuse = ServiceError("fixture")
    assert board.run() == 0
    board.refuse = None
    whole = board.read["o/read"]
    board.later(1)
    if doubt == "down":
        board.down.add("o/read")
    elif doubt == "cut":
        board.read["o/read"] = replace(whole, truncated=True)
    elif doubt == "cut off":
        board.read["o/read"] = snapshot(truncated=True)
    elif doubt == "withheld":
        board.read["o/read"] = snapshot(aged(12, QUIET, checks=WITHHELD))
    with monkeypatch.context() as patch:
        if doubt == "not stored":
            patch.setattr(pull_list, "save", refuse_to_save)
        assert board.run() == int(doubt == "withheld")
    assert board.nudges() == []
    assert [n["tries"] for n in told(board)["pending"]] == [1]  # type: ignore[attr-defined]
    board.down.clear()
    board.read["o/read"] = whole
    assert board.run() == 0
    assert board.nudges() == [("lead-r", ONE)]


def test_a_cut_read_that_still_lists_an_updated_one_withdraws_its_message(
    board: Nudged, capsys: Capture
) -> None:
    board.refuse = ServiceError("fixture")
    assert board.run() == 0
    board.refuse = None
    board.read["o/read"] = snapshot(aged(12, 0), truncated=True)
    capsys.readouterr()
    assert board.run() == 0
    assert [s["status"] for s in nudge_lines(capsys)] == ["withdrawn"]


def test_what_was_told_is_forgotten_when_the_pull_request_ends(board: Nudged) -> None:
    board.read["o/read"] = snapshot(aged(12, QUIET), aged(10, 4 * DAY))
    assert board.run() == 0
    assert set(told(board)["told"]["o/read"]) == {"10", "12"}  # type: ignore[index]
    board.read["o/read"] = snapshot(aged(10, 4 * DAY))
    assert board.run() == 0
    assert set(told(board)["told"]["o/read"]) == {"10"}  # type: ignore[index]
    board.read["o/read"] = ended_by_close(aged(10, 4 * DAY))
    assert board.run() == 0
    assert not board.ledger.exists()


def test_a_waiting_message_is_withdrawn_when_its_pull_request_is_parked(
    board: Nudged, capsys: Capture
) -> None:
    board.refuse = ServiceError("fixture")
    assert board.run() == 0
    board.refuse = None
    assert board.park("o/read#12") == 0
    capsys.readouterr()
    assert board.run() == 0
    assert [(s["status"], s["repo"], s["trigger"]) for s in nudge_lines(capsys)] == [
        ("withdrawn", "o/read", f"poll:o/read#12:stale:{STARTED - QUIET}-1")
    ]
    assert board.dms == []
    assert board.pr("unpark", "o/read#12") == 0
    assert board.run() == 0
    assert board.nudges() == [("lead-r", ONE)]


def test_without_the_rule_file_nothing_is_sent_or_written(board: Nudged) -> None:
    board.rule.unlink()
    assert board.run() == 0
    assert board.dms == []
    assert list(board.state.glob("*stale*")) == []


def test_removing_the_rule_file_leaves_the_record_alone(board: Nudged) -> None:
    assert board.run() == 0
    kept = board.ledger.read_bytes()
    board.rule.unlink()
    board.read["o/read"] = snapshot()
    assert board.run() == 0
    assert board.ledger.read_bytes() == kept


def test_nothing_stale_leaves_no_file(board: Nudged) -> None:
    board.read = {slug: snapshot() for slug in board.read}
    assert board.run() == 0
    assert list(board.state.glob("*stale*")) == []


TOLD = {"agent": "lead-r", "updated_at": STARTED - QUIET, "at": STARTED, "round": 1}
WAITING = {
    "to": "lead-r",
    "kind": "stale",
    "repo": "o/read",
    "number": 12,
    "mark": f"{STARTED - QUIET}-1",
    "key": None,
    "tries": 1,
    "message": None,
}


def record(told: object = None, pending: object = None, **more: object) -> str:
    rows = {} if told is None else {"o/read": {"12": told}}
    waiting = [] if pending is None else [pending]
    return json.dumps({"version": 1, "told": rows, "pending": waiting, **more})


BEFORE_CHANGE = (
    b'{"pending": [{"key": null, "kind": "stale", "mark": "1799700000-2", '
    b'"message": "cb_0123456789ab", "number": 12, "repo": "o/read", "to": "lead-r", "tries": 1}], '
    b'"told": {"o/read": {"12": {"agent": "lead-r", "at": 1800000000, "round": 2, '
    b'"updated_at": 1799700000}}}, "version": 1}\n'
)


def test_a_record_written_before_the_change_round_trips_byte_for_byte(tmp_path: Path) -> None:
    path = tmp_path / poll_stale.NAME
    path.write_bytes(BEFORE_CHANGE)
    loaded = poll_stale.load(path)
    poll_stale.save(path, loaded)
    assert path.read_bytes() == BEFORE_CHANGE


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"version": 1, "told": {"O/Read": {"12": TOLD}}, "pending": []}),
        json.dumps({"version": 1, "told": {"o/read": {"012": TOLD}}, "pending": []}),
        record({**TOLD, "agent": "Not A Name"}),
        record({**TOLD, "at": 0}),
        record(None, {**WAITING, "to": None}),
        record(None, {**WAITING, "kind": "review"}),
        record(None, {**WAITING, "repo": "o/read/x"}),
        record(None, {**WAITING, "mark": "later-1"}),
        record(None, {**WAITING, "key": "k"}),
        record(None, {**WAITING, "tries": 3}),
        record(None, {**WAITING, "message": "bh_1"}),
    ],
)
def test_a_damaged_record_moves_aside_starts_empty_and_reports_once(
    board: Nudged, capsys: Capture, text: str
) -> None:
    assert board.run() == 0
    board.dms.clear()
    board.later(QUIET)
    board.ledger.write_text(text)
    assert board.preview() == 1
    assert board.ledger.read_text() == text
    capsys.readouterr()
    assert board.run() == 0
    damaged = [line for line in lines(capsys) if line["event"] == "state-file-damaged"]
    assert [(d["file"], d["rule"]) for d in damaged] == [(poll_stale.NAME, "start-empty")]
    backups = list(board.state.glob(f"{poll_stale.NAME}.damaged-*"))
    assert [b.read_text() for b in backups] == [text]
    assert board.nudges() == [("lead-r", ONE.replace("12: 3 days", "12: 6 days"))]
    capsys.readouterr()
    assert board.run() == 0
    assert [line for line in lines(capsys) if line["event"] == "state-file-damaged"] == []


@pytest.mark.parametrize(
    ("text", "code", "status"),
    [
        (record(TOLD), 0, []),
        (record(None, {**WAITING, "tries": 2}), 1, ["gave-up"]),
        (record(), 0, ["send-failed"]),
    ],
)
def test_a_whole_record_is_read(
    board: Nudged, capsys: Capture, text: str, code: int, status: list[str]
) -> None:
    board.state.mkdir(parents=True)
    board.ledger.write_text(text)
    board.refuse = ServiceError("fixture")
    assert board.run() == code
    assert [s["status"] for s in nudge_lines(capsys)] == status


def test_the_record_holds_no_title(board: Nudged) -> None:
    board.refuse = ServiceError("fixture")
    assert board.run() == 0
    assert "Change 12" not in board.ledger.read_text()
    waiting: list[dict[str, object]] = told(board)["pending"]  # type: ignore[assignment]
    assert waiting == [WAITING]


def test_an_unreadable_rule_or_parking_sends_nothing(board: Nudged) -> None:
    board.rule.write_text("quiet_days = 0\n")
    assert board.run() == 0
    board.rule.write_text("quiet_days = 3\n")
    board.parked.write_text("{")
    assert board.run() == 0
    assert board.dms == []
    board.parked.unlink()
    assert board.run() == 0
    assert board.nudges() == [("lead-r", ONE)]


def test_a_missing_sync_config_fails_the_run_and_sends_nothing(
    board: Nudged, capsys: Capture
) -> None:
    board.sync.unlink()
    assert board.run() == 1
    assert [s["status"] for s in nudge_lines(capsys)] == ["stale-nudge-error"]
    assert board.dms == []


def test_a_second_poll_beside_a_running_nudge_sends_nothing(board: Nudged) -> None:
    assert board.run() == 0
    board.later(QUIET)
    with lock(board.state / poll_stale.LOCK):
        assert board.run() == 0
    assert len(board.nudges()) == 1
    assert board.run() == 0
    assert len(board.nudges()) == 2


def test_the_preview_shows_each_message_and_writes_nothing(board: Nudged, capsys: Capture) -> None:
    board.rule.unlink()
    assert board.run() == 0
    board.rule.write_text("quiet_days = 3\n")
    held = {p.name: p.read_bytes() for p in board.state.iterdir()}
    capsys.readouterr()
    assert board.preview() == 0
    assert [(s["status"], s["to"], s["triggers"], s["text"]) for s in nudge_lines(capsys)] == [
        ("preview", ["lead-r"], [f"poll:o/read#12:stale:{STARTED - QUIET}-1"], ONE)
    ]
    assert {p.name: p.read_bytes() for p in board.state.iterdir()} == held
    board.recipients("alder")
    assert board.preview() == 0
    assert [(s["status"], s["target"], s["triggers"]) for s in nudge_lines(capsys)] == [
        ("recipient-removed", "lead-r", [f"poll:o/read#12:stale:{STARTED - QUIET}-1"])
    ]
    board.recipients("lead-r")
    assert board.run() == 0
    capsys.readouterr()
    assert board.preview() == 0
    assert nudge_lines(capsys) == []


@pytest.mark.parametrize("trouble", ["no list", "rule", "parked"])
def test_the_preview_names_an_input_it_cannot_read_and_does_not_fail(
    board: Nudged, capsys: Capture, trouble: str
) -> None:
    if trouble != "no list":
        assert board.run() == 0
        {"rule": board.rule, "parked": board.parked}[trouble].write_text("{")
        capsys.readouterr()
    assert board.preview() == 0
    named = {"rule": board.rule, "parked": board.parked}.get(trouble, board.state / "pulls.json")
    found = [line for line in lines(capsys) if line["status"] == "stale-pulls-error"]
    assert [str(line["error"]).partition(":")[0] for line in found] == [str(named)]


def test_the_preview_needs_no_recipients_when_nothing_is_stale(board: Nudged) -> None:
    board.read = {slug: snapshot() for slug in board.read}
    assert board.run() == 0
    board.sync.unlink()
    assert board.preview() == 0


@pytest.mark.parametrize("rule", [None, "quiet_days = 0"])
def test_a_damaged_record_is_reported_without_a_usable_rule_too(
    board: Nudged, capsys: Capture, rule: str | None
) -> None:
    board.state.mkdir(parents=True)
    board.ledger.write_text("{")
    if rule is None:
        board.rule.unlink()
    else:
        board.rule.write_text(rule)
    assert board.run() == 0
    damaged = [line for line in lines(capsys) if line["event"] == "state-file-damaged"]
    assert [(d["file"], d["rule"]) for d in damaged] == [(poll_stale.NAME, "start-empty")]
    assert not board.ledger.exists()
    assert [b.read_text() for b in board.state.glob(f"{poll_stale.NAME}.damaged-*")] == ["{"]


@pytest.mark.parametrize("run", ["person", "limited", "no-admin-list"])
@pytest.mark.parametrize("listed", ["lead-r", "alder"])
def test_stale_messages_follow_the_installed_list_not_the_config_key(  # noqa: PLR0913, PLR0917
    board: Nudged,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Capture,
    run: str,
    listed: str,
) -> None:
    service = run != "person"
    board.rule.unlink()
    assert board.run() == 0
    board.rule.write_text("quiet_days = 3\n")
    capsys.readouterr()
    board.recipients("alder" if listed == "lead-r" else "lead-r")
    install_list(board.sync.parent, tmp_path, listed)
    if run == "limited":
        board.service(monkeypatch)
    if run == "no-admin-list":
        board.service(monkeypatch, None)
    told = ["lead-r"] if listed == "lead-r" else []
    assert (cli.main(["poll", "--as-clock"]) if service else board.preview()) == 0
    shown = [line["to"] for line in nudge_lines(capsys) if line["status"] == "preview"]
    assert shown == [[t] for t in told]
    assert (cli.main(CLOCK) if service else board.run()) == 0
    assert [to for to, _ in board.nudges()] == told
