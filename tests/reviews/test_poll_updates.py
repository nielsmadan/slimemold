import json
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from reviews.test_poll_send import World, pull
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll as _cmd_poll
from slimemold.reviews import poll_updates
from slimemold.reviews.poll import UNKNOWN, Merge, Pull, Repo, Snapshot, branch_name
from slimemold.reviews.poll_memory import Notice
from slimemold.scheduler.clock_io import ServiceError, Services, request

HEAD = "abc123def456" * 3 + "abcd"
NEXT = "def456abc123" * 3 + "dcba"
NOW = 1_800_000_000
BOT = pull(number=42, author="update-bot", head=HEAD, checks="FAILURE", base="stable/v1.0_rc-2")
ON = 'bots = ["update-bot"]\nnotify = true\n'
STUCK = replace(BOT, checks="SUCCESS", auto_merge=True, created=NOW - 86_400)
OWNERS = 'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n[repo."o/n"]\nreview = "author"\n'


class Clock(World):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.now = NOW
        self.switch = path / "updates.toml"
        self.switch.write_text(ON)
        self.queries: list[bool] = []
        self.cut = False
        self.pulls = (BOT,)
        patch.setattr(time, "time", lambda: self.now)
        patch.setattr(_cmd_poll, "fetch_with_updates", self.hourly)
        patch.setattr(
            _cmd_poll, "fetch", lambda *a, **kw: replace(self.fetch(*a, **kw), truncated=self.cut)
        )

    def hourly(self, slug: str, token: str, *, notify: bool = False) -> Snapshot:
        self.queries.append(notify)
        return replace(self.fetch(slug, token), truncated=self.cut)

    def preview(self) -> int:
        return cli.main(["poll", "--config", str(self.config), "--state-dir", str(self.state)])

    def ledger(self) -> poll_updates.Ledger:
        return poll_updates.load(self.state / poll_updates.NAME)


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("item", "kind", "end"),
    [
        (
            BOT,
            "update-red",
            "A dependency update with failed checks. Single failing checks are not listed; the checks page has them.",
        ),
        (
            STUCK,
            "update-stuck",
            "A dependency update with passed checks and auto-merge on that has been open for 24 hours or more.",
        ),
    ],
)
def test_preview_and_send_once_per_head(
    clock: Clock, capsys: pytest.CaptureFixture[str], item: Pull, kind: str, end: str
) -> None:
    clock.pulls = (item,)
    assert clock.preview() == 0
    line = json.loads(capsys.readouterr().out)
    assert (line["kind"], line["to"], line["trigger"], clock.dms) == (
        kind,
        ["lead"],
        f"poll:o/n#42:{kind}:{HEAD}",
        [],
    )
    for head in (HEAD, NEXT):
        clock.pulls = (replace(item, head=head),)
        clock.now += 3600
        assert [clock.run(), clock.run()] == [0, 0]
        expected = (
            "From the clock. You can pass this message on unchanged.\n"
            f"Repository: o/n\nKind: {kind}\nLink: https://github.com/o/n/pull/42\n"
            f"Target branch: stable/v1.0_rc-2\nHead commit: {head}\nChecks: https://github.com/o/n/commit/{head}/checks\n"
            f"Task key: dep-n-42-{head[:12]}\n{end}"
        )
        assert clock.dms.pop() == ("lead", expected)
        assert clock.dms == []
        assert (
            cli.main(["trace", f"poll:o/n#42:{kind}:{head}", "--state-dir", str(clock.state)]) == 0
        )
        trace = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert trace["trigger"]["target"] == "lead"
    assert clock.queries == [True, True, True]


@pytest.mark.parametrize(
    "item",
    [
        replace(STUCK, created=NOW - 86_399),
        replace(STUCK, auto_merge=False),
        replace(BOT, checks=None),
        replace(BOT, checks="PENDING"),
        replace(BOT, draft=True),
        replace(BOT, author="human"),
    ],
)
def test_only_qualifying_updates_notify(
    clock: Clock, item: Pull, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.pulls = (item,)
    assert clock.preview() == 0
    assert all(json.loads(row)["kind"] == "update" for row in capsys.readouterr().out.splitlines())
    assert clock.run() == 0
    assert clock.dms == []


def test_switch_controls_both_preview_and_apply(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.switch.write_text('bots = ["update-bot"]\n')
    assert clock.preview() == 0
    assert capsys.readouterr().out == ""
    assert clock.run() == 0
    assert (clock.queries, clock.dms) == ([False, False], [])
    assert not (clock.state / poll_updates.NAME).exists()


@pytest.mark.parametrize(
    "cause", ["new head", "passing", "draft", "closed", "merged", "disabled", "repo", "recipient"]
)
def test_a_failed_send_is_withdrawn_before_retry(clock: Clock, cause: str) -> None:
    clock.refuse = ServiceError("fixture")
    assert clock.run() == 0
    assert [n.tries for n in clock.ledger().pending] == [1]
    clock.refuse = None
    if cause == "new head":
        clock.pulls = (replace(BOT, head=NEXT),)
    elif cause == "passing":
        clock.pulls = (STUCK,)
    elif cause == "draft":
        clock.pulls = (replace(BOT, draft=True),)
    elif cause in ("closed", "merged"):
        clock.pulls = ()
        if cause == "merged":
            clock.merges = (Merge(42, "update-bot", "2026-01-01T00:00:00Z"),)
    elif cause == "disabled":
        clock.switch.write_text('bots = ["update-bot"]\n')
    elif cause == "repo":
        clock.config.write_text(clock.config.read_text().replace("o/n", "o/replacement"))
        clock.pulls = ()
    else:
        clock.config.write_text(OWNERS + 'lead = "new-lead"\n')
    assert clock.run() == 0
    assert clock.ledger().pending == ()
    assert [to for to, _ in clock.dms] == (["new-lead"] if cause == "recipient" else [])


def test_cut_off_data_holds_the_retry_until_confirmed(clock: Clock) -> None:
    clock.refuse = ServiceError("fixture")
    assert clock.run() == 0
    clock.pulls, clock.cut, clock.refuse = (), True, None
    assert clock.run() == 0
    assert [n.tries for n in clock.ledger().pending] == [1]
    clock.pulls = (BOT,)
    assert clock.run() == 0
    assert [to for to, _ in clock.dms] == ["lead"]


def test_stored_red_settles_after_disabling_and_suppresses_stuck(clock: Clock) -> None:
    clock.wake = "failed"
    assert clock.run() == 0
    clock.switch.unlink()
    clock.receipts[0]["read_at"] = "2026-01-01T00:00:00Z"
    assert clock.run() == 0
    assert (clock.asked, clock.ledger().pending) == (["cb_0123456789ab"], ())
    clock.wake = "sent"
    clock.switch.write_text(ON)
    clock.pulls = (STUCK,)
    assert clock.run() == 0
    assert len(clock.dms) == 1
    clock.pulls = (replace(STUCK, head=NEXT),)
    clock.now += 3600
    assert clock.run() == 0
    assert len(clock.dms) == 2


def test_pending_and_delivered_choose_the_same_owner(clock: Clock) -> None:
    clock.pulls = (STUCK,)
    clock.config.write_text(OWNERS + 'owners = ["a", "b"]\n')
    clock.refuse = ServiceError("fixture")
    assert clock.run() == 0
    (notice,) = clock.ledger().pending
    clock.config.write_text(OWNERS + 'owners = ["d", "b", "a"]\n')
    clock.refuse = None
    assert [clock.run(), clock.run()] == [0, 0]
    assert [to for to, _ in clock.dms] == [notice.to] == ["a"]
    clock.now += 3600
    clock.pulls = (BOT,)
    assert clock.run() == 0
    assert [to for to, _ in clock.dms] == ["a", "a"]
    clock.config.write_text(OWNERS + 'owners = ["d", "b"]\n')
    assert [clock.run(), clock.run()] == [0, 0]
    assert [to for to, _ in clock.dms] == ["a", "a", "d"]


def test_third_failure_fails_after_ordinary_delivery(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = []

    def fail_summary(*args: str) -> dict[str, object]:
        if "Kind: update-red" in args[-1]:
            attempts.append(args[1])
            raise ServiceError("fixture")
        return clock.board(*args)

    monkeypatch.setattr(Services, "board", staticmethod(fail_summary))
    assert [clock.run(), clock.run()] == [0, 0]
    assert [n.tries for n in clock.ledger().pending] == [2]
    clock.pulls = (BOT, pull())
    assert [clock.run(), clock.run()] == [1, 0]
    assert attempts == ["lead"] * 3
    assert [to for to, _ in clock.dms] == ["enki"]
    assert clock.memory().repos["o/n"].pulls[7].review_head == "h1"
    clock.now += 3600
    clock.pulls = (STUCK,)
    assert clock.run() == 0
    assert "Kind: update-stuck" in clock.dms[-1][1]


@pytest.mark.parametrize("reason", ["paused", "restart-window"])
def test_held_summaries_do_not_count_attempts(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    monkeypatch.setattr(_cmd_common, "held", lambda d, a: reason)
    assert [clock.run(), clock.run()] == [0, 0]
    assert [(n.kind, n.tries) for n in clock.ledger().pending] == [("update-red", 0)]
    assert clock.dms == []
    monkeypatch.setattr(_cmd_common, "held", lambda d, a: None)
    assert clock.run() == 0
    assert len(clock.dms) == 1


@pytest.mark.parametrize(
    "unsafe", ["a\nb", "-a", "../a", "a/./b", "rélease", "bad//path", "topic; hi"]
)
def test_summary_omits_an_invalid_target(clock: Clock, unsafe: str) -> None:
    assert branch_name(unsafe) is None
    clock.pulls = (replace(BOT, base=unsafe),)
    assert clock.run() == 0
    assert clock.dms[0][1].splitlines()[4] == f"Head commit: {HEAD}"


def test_contrary_round_withdraws_retry_but_next_round_can_confirm_a_new_observation(
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock.refuse = ServiceError("fixture")
    assert clock.run() == 0
    clock.pulls = (replace(BOT, head=NEXT),)
    ordinary = clock.fetch("o/n", "fixture")
    monkeypatch.setattr(_cmd_poll, "fetch", lambda *a, **kw: replace(ordinary, pulls=(BOT,)))
    clock.refuse = None
    clock.now += 3600
    assert clock.run() == 0
    assert (clock.ledger().pending, clock.dms) == ((), [])
    monkeypatch.setattr(_cmd_poll, "fetch", lambda *a, **kw: ordinary)
    assert clock.run() == 0
    assert f"Head commit: {NEXT}" in clock.dms[0][1]
    assert clock.queries == [True, True]


def test_failed_hourly_read_holds_until_next_complete_read(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.refuse = ServiceError("fixture")
    assert clock.run() == 0
    clock.refuse = None

    def unread(*args: object, **kwargs: object) -> Snapshot:
        raise ValueError("fixture")

    monkeypatch.setattr(_cmd_poll, "fetch_with_updates", unread)
    clock.now += 3600
    assert [clock.run(), clock.run()] == [0, 0]
    assert (clock.ledger().pending[0].tries, clock.dms) == (1, [])
    monkeypatch.setattr(_cmd_poll, "fetch_with_updates", clock.hourly)
    clock.now += 3600
    assert clock.run() == 0
    assert len(clock.dms) == 1


def test_digest_io_failure_does_not_block_stored_receipt(clock: Clock) -> None:
    clock.wake = "failed"
    assert clock.run() == 0
    clock.switch.unlink()
    path = clock.state / "updates.json"
    path.unlink()
    path.mkdir()
    clock.receipts[0]["read_at"] = "2026-01-01T00:00:00Z"
    assert clock.run() == 0
    assert (clock.asked, clock.ledger().pending) == (["cb_0123456789ab"], ())


def test_corrupt_delivery_ledger_is_untouched_and_fails_after_ordinary_round(clock: Clock) -> None:
    assert clock.run() == 0
    path = clock.state / poll_updates.NAME
    data = json.loads(path.read_text())
    data["told"] = {}
    damaged = json.dumps(data)
    path.write_text(damaged)
    clock.pulls = (BOT, pull())
    assert clock.run() == 1
    assert path.read_text() == damaged
    assert clock.memory().repos["o/n"].pulls[7].review_head == "h1"


def test_task_key_lowercases_the_repository_name(clock: Clock) -> None:
    clock.config.write_text(clock.config.read_text().replace("o/n", "o/MixedCase"))
    assert clock.run() == 0
    text = clock.dms[0][1].splitlines()
    assert (text[1], text[-2]) == (
        "Repository: o/MixedCase",
        f"Task key: dep-mixedcase-42-{HEAD[:12]}",
    )


def test_overlong_dispatch_key_is_omitted_from_the_summary(clock: Clock) -> None:
    name = "long" * 16
    clock.config.write_text(clock.config.read_text().replace("o/n", f"o/{name}"))
    assert clock.run() == 0
    assert clock.dms[0][1].splitlines()[-2:] == [
        f"Checks: https://github.com/o/{name}/commit/{HEAD}/checks",
        "A dependency update with failed checks. Single failing checks are not listed; the checks page has them.",
    ]


def test_adding_an_owner_does_not_restart_an_exhausted_notice(clock: Clock) -> None:
    clock.config.write_text(OWNERS + 'owners = ["a", "b"]\n')
    clock.refuse = ServiceError("fixture")
    assert [clock.run(), clock.run(), clock.run()] == [0, 0, 1]
    clock.config.write_text(OWNERS + 'owners = ["d", "a", "b"]\n')
    clock.refuse = None
    assert clock.run() == 0
    assert (clock.ledger().dropped[0].to, clock.dms) == ("a", [])


@pytest.mark.parametrize("kind", ["update-red", "update-stuck", "red-main"])
def test_error_after_storing_a_summary_settles_by_receipt(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    clock.pulls = ()
    assert clock.run() == 0
    if kind == "red-main":
        clock.main_checks = "FAILURE"
    else:
        clock.pulls = (BOT if kind == "update-red" else STUCK,)
    clock.now += 3600
    written = "cb_123456abcdef"
    error = {
        "schema_version": 1,
        "status": "error",
        "exit_code": 1,
        "error": {
            "code": "store_unavailable",
            "message": f"stored {written}, then failed: receipt read",
        },
        "message": {
            "id": written,
            "conversation": "dm:clock:lead",
            "sender": "clock",
            "created_at": "2026-01-01T00:00:00Z",
            "parent_id": None,
            "attachments": [],
            "receipts": [],
        },
    }
    confirmed = {
        "schema_version": 1,
        "status": "ok",
        "warnings": [],
        "receipts": [{"recipient": "lead", "ping_state": "sent"}],
    }
    sender = tmp_path / "fake_board.py"
    sender.write_text(
        "import sys\nif sys.argv[1] == 'dm':\n"
        f"    print({json.dumps(error)!r})\n    sys.exit(1)\n"
        f"assert sys.argv[1:] == ['receipts', '{written}', '--json']\nprint({json.dumps(confirmed)!r})\n"
    )
    calls = []

    def board(*args: str) -> dict[str, object]:
        calls.append(args)
        return request((sys.executable, str(sender), *args), {}, 5)

    monkeypatch.setattr(Services, "board", staticmethod(board))
    assert clock.run() == 0
    pending = clock.memory().pending if kind == "red-main" else clock.ledger().pending
    assert [(n.kind, n.message, n.tries) for n in pending] == [(kind, written, 1)]
    assert [clock.run(), clock.run()] == [0, 0]
    assert [call[:2] for call in calls] == [("dm", "lead"), ("receipts", written)]
    assert not (clock.memory().pending if kind == "red-main" else clock.ledger().pending)


def test_later_ordinary_round_withdraws_during_an_hourly_read(
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def closing(*args: str, notify: bool) -> Snapshot:
        earlier = clock.hourly(*args, notify=notify)
        clock.pulls = ()
        assert clock.run() == 0
        return earlier

    monkeypatch.setattr(_cmd_poll, "fetch_with_updates", closing)
    assert clock.run() == 0
    assert clock.dms == []
    assert [(n.kind, n.tries) for n in clock.ledger().pending] == [("update-red", 0)]
    assert clock.run() == 0
    assert (clock.ledger().pending, clock.dms) == ((), [])


def test_newer_round_between_summaries_holds_the_remaining_sender(clock: Clock) -> None:
    clock.pulls = (BOT, replace(STUCK, number=43))

    def close_second() -> None:
        clock.pulls = (BOT,)
        assert clock.run() == 0

    clock.on_dm = close_second
    assert clock.run() == 0
    assert len(clock.dms) == 1
    assert "Kind: update-red" in clock.dms[0][1]
    assert [(n.kind, n.tries) for n in clock.ledger().pending] == [("update-stuck", 0)]
    assert clock.run() == 0
    assert (len(clock.dms), clock.ledger().pending) == (1, ())


@pytest.mark.parametrize("state", UNKNOWN)
def test_a_queued_update_notice_is_held_while_the_checks_are_unknown(state: str) -> None:
    item = poll_updates.Observation("o/n", 42, poll_updates.RED, HEAD, "stable/v1.0_rc-2")
    waiting = Notice("lead", poll_updates.RED, "o/n", 42, HEAD)
    ledger = poll_updates.Ledger(("update-bot",), (item,), (waiting,))
    repos = [Repo("o/n", "lead", (), "steward", ())]
    unknown = Snapshot("m", "SUCCESS", None, (replace(BOT, checks=state),), ())
    held = poll_updates.refresh(ledger, "o/n", unknown, NOW)
    assert held.observations == (replace(item, readable=False),)
    after, ready = poll_updates.advance(held, repos, {"o/n": unknown}, "o/n")
    assert (after.pending, ready, after.observations) == ((waiting,), (), held.observations)
    green = Snapshot("m", "SUCCESS", None, (replace(BOT, checks="SUCCESS"),), ())
    cleared = poll_updates.refresh(ledger, "o/n", green, NOW)
    assert poll_updates.advance(cleared, repos, {"o/n": green}, None)[0].pending == ()
    red = Snapshot("m", "SUCCESS", None, (BOT,), ())
    again = poll_updates.refresh(held, "o/n", red, NOW)
    assert poll_updates.advance(again, repos, {"o/n": red}, "o/n")[1] == (waiting,)


@pytest.mark.parametrize("state", UNKNOWN)
def test_unknown_checks_make_no_update_observation(state: str) -> None:
    assert poll_updates.finding("o/n", replace(BOT, checks=state), NOW) is None
    assert poll_updates.finding("o/n", replace(STUCK, checks=state), NOW) is None
