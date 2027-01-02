import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from reviews.test_poll_send import lines
from reviews.test_poll_workflows import WorkflowWorld, make_run
from slimemold.commands import poll as _cmd_poll
from slimemold.commands import poll_rounds as _cmd_poll_rounds
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.reviews import (
    poll,
    poll_delivery,
    poll_memory,
    poll_red_reminders,
    poll_updates,
    poll_workflows,
    updates,
)
from slimemold.reviews.github import ActionsWithheld, RateLimited, Unreachable
from slimemold.reviews.poll import WITHHELD, Pull, Snapshot

DAY = poll_red_reminders.DAY
NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
HEAD1 = "a" * 40
HEAD2 = "b" * 40
UPD1 = "c" * 40
UPD2 = "d" * 40


class ReminderWorld(WorkflowWorld):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.snapshots: dict[str, Snapshot] = {}
        self.errors: dict[str, Exception] = {}
        self.reminder_config = self.config.with_name(poll_red_reminders.CONFIG)
        self.updates_config = self.config.with_name(updates.NAME)
        self.reminder_ledger = self.state / poll_red_reminders.NAME
        self.set_remind_days(3)
        patch.setattr(_cmd_poll, "fetch", self.read_snapshot)
        patch.setattr(_cmd_poll, "fetch_with_updates", self.read_snapshot)

    def read_snapshot(self, slug: str, token: str, **kw: object) -> Snapshot:
        if slug in self.errors:
            raise self.errors[slug]
        snap = self.snapshots.get(slug)
        if snap is not None:
            listing = bool(kw.get("listing", snap.has_listing))
            return replace(snap, has_listing=listing, releases=() if listing else None)
        return replace(self.fetch(slug, token), branch=self.branches.get(slug, "main"))

    def set_remind_days(self, days: int | None) -> None:
        if days is None:
            self.reminder_config.unlink(missing_ok=True)
        else:
            self.reminder_config.write_text(f"remind_days = {days}\n", encoding="utf-8")

    def enable_updates(self, *, notify: bool = True) -> None:
        self.updates_config.write_text(
            f'bots = ["dependabot"]\nnotify = {"true" if notify else "false"}\n',
            encoding="utf-8",
        )

    def later(self, seconds: int) -> None:
        self.now += seconds

    def reminders(self) -> list[tuple[str, str]]:
        return [
            (to, text) for to, text in self.dms if text.startswith("From the clock (reminder):")
        ]

    def read_ledger(self) -> poll_red_reminders.Ledger:
        return poll_red_reminders.load(self.reminder_ledger)


def bot_pull(number: int = 12, *, head: str = UPD1, checks: str | None = "FAILURE") -> Pull:
    return Pull(
        number=number,
        author="dependabot",
        draft=False,
        head=head,
        checks=checks,
        mergeable="MERGEABLE",
        requested=frozenset(),
        reviews=(),
        complete=True,
        base="main",
        created=float(NOW - 3600),
    )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReminderWorld:
    return ReminderWorld(tmp_path, monkeypatch)


def test_load_remind_days_validation(tmp_path: Path) -> None:
    path = tmp_path / poll_red_reminders.CONFIG
    assert poll_red_reminders.load_remind_days(path) is None
    path.write_text("remind_days = 4\n", encoding="utf-8")
    assert poll_red_reminders.load_remind_days(path) == 4
    for bad in ("remind_days = 0\n", "remind_days = true\n", "remind_days = 2\nextra = 1\n"):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError, match="expected only remind_days"):
            poll_red_reminders.load_remind_days(path)


def test_off_without_setting_creates_no_state_and_sends_no_reminder(world: ReminderWorld) -> None:
    world.set_remind_days(None)
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    world.later(5 * DAY)
    assert world.run() == 0
    assert world.reminders() == []
    assert not world.reminder_ledger.exists()


def test_first_sighting_already_red_at_baseline_reminds_after_period_and_repeats(
    world: ReminderWorld,
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    assert world.dms == []
    assert world.reminder_ledger.exists()

    world.later(3 * DAY - 1)
    assert world.run() == 0
    assert world.reminders() == []

    world.later(1)
    assert world.run() == 0
    rems = world.reminders()
    assert len(rems) == 1
    to, text = rems[0]
    assert to == "lead"
    assert "From the clock (reminder): still red after 3 days or more:" in text
    assert (
        f"o/n: default branch (main) — red since 2027-01-15 (3 days) — https://github.com/o/n/commit/{HEAD1}"
        in text
    )

    world.later(3 * DAY - 1)
    assert world.run() == 0
    assert len(world.reminders()) == 1

    world.later(1)
    assert world.run() == 0
    assert len(world.reminders()) == 2
    assert "(6 days)" in world.reminders()[1][1]


def test_period_counts_from_first_notice_for_red_main_and_not_same_round(
    world: ReminderWorld,
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "SUCCESS", None, (), (), branch="main")
    assert world.run() == 0
    assert world.dms == []

    world.later(DAY)
    world.snapshots["o/n"] = Snapshot(HEAD2, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    assert len(world.dms) == 1
    assert "Kind: red-main" in world.dms[0][1]
    assert world.reminders() == []

    world.later(3 * DAY)
    assert world.run() == 0
    assert len(world.reminders()) == 1
    assert f"https://github.com/o/n/commit/{HEAD2}" in world.reminders()[0][1]


def test_new_red_commit_in_between_resets_period_and_sends_first_notice_only(
    world: ReminderWorld,
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    assert world.dms == []

    world.later(2 * DAY)
    world.snapshots["o/n"] = Snapshot(HEAD2, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    assert len(world.dms) == 1
    assert "Kind: red-main" in world.dms[0][1]
    assert world.reminders() == []

    world.later(2 * DAY)
    assert world.run() == 0
    assert world.reminders() == []

    world.later(DAY)
    assert world.run() == 0
    assert len(world.reminders()) == 1
    text = world.reminders()[0][1]
    assert f"https://github.com/o/n/commit/{HEAD2}" in text
    assert "red since 2027-01-15 (5 days)" in text


def test_green_then_red_again_resets_entry(world: ReminderWorld) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    world.later(2 * DAY)

    world.snapshots["o/n"] = Snapshot(HEAD1, "SUCCESS", None, (), (), branch="main")
    assert world.run() == 0
    assert not world.read_ledger().items

    world.later(DAY)
    world.snapshots["o/n"] = Snapshot(HEAD2, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    assert len(world.dms) == 1
    assert "Kind: red-main" in world.dms[0][1]
    assert world.reminders() == []

    world.later(2 * DAY)
    assert world.run() == 0
    assert world.reminders() == []

    world.later(DAY)
    assert world.run() == 0
    assert len(world.reminders()) == 1
    assert "red since 2027-01-18 (3 days)" in world.reminders()[0][1]


@pytest.mark.parametrize("checks", ["PENDING", "IN_PROGRESS", WITHHELD, None])
def test_unknown_checks_or_unreachable_round_keeps_entry_and_sends_no_reminder(
    world: ReminderWorld, checks: str | None
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0

    world.later(4 * DAY)
    world.snapshots["o/n"] = Snapshot(HEAD1, checks, None, (), (), branch="main")
    assert world.run() == (1 if checks == WITHHELD else 0)
    assert world.reminders() == []
    assert ("red-main", "o/n", "") in world.read_ledger().items

    world.later(DAY)
    world.errors["o/n"] = Unreachable("network down")
    assert world.run() == 0
    assert world.reminders() == []
    assert ("red-main", "o/n", "") in world.read_ledger().items

    world.errors.pop("o/n")
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    assert len(world.reminders()) == 1
    assert "red since 2027-01-15 (5 days)" in world.reminders()[0][1]


def test_update_red_reminder_and_closed_update(world: ReminderWorld) -> None:
    world.enable_updates(notify=True)
    world.snapshots["o/n"] = Snapshot(
        HEAD1, "SUCCESS", None, (bot_pull(12, head=UPD1),), (), branch="main"
    )
    assert world.run() == 0
    assert any("Kind: update-red" in text for _, text in world.dms)
    assert world.reminders() == []

    world.later(3 * DAY)
    assert world.run() == 0
    assert len(world.reminders()) == 1
    text = world.reminders()[0][1]
    assert "o/n: dependency update #12" in text
    assert "https://github.com/o/n/pull/12" in text

    world.later(3 * DAY)
    world.snapshots["o/n"] = Snapshot(HEAD1, "SUCCESS", None, (), (), branch="main")
    assert world.run() == 0
    assert len(world.reminders()) == 1
    assert not world.read_ledger().items


def test_workflow_red_reminder_and_unreadable_workflow_round(world: ReminderWorld) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "SUCCESS", None, (), (), branch="main")
    world.runs_by_repo["o/n"] = (
        make_run(101, slug="o/n", name="Nightly", created_at="2027-01-14T08:00:00Z"),
    )
    assert world.run() == 0
    assert any("Nightly" in text and "failing workflows" in text for _, text in world.dms)
    assert world.reminders() == []

    world.later(3 * DAY)
    world.errors_by_repo["o/n"] = ActionsWithheld("forbidden")
    assert world.run() == 1
    assert world.reminders() == []
    assert ("workflow-red", "o/n", "10") in world.read_ledger().items

    world.errors_by_repo.pop("o/n")
    world.later(3600)
    assert world.run() == 0
    assert len(world.reminders()) == 1
    text = world.reminders()[0][1]
    assert "o/n: workflow Nightly (schedule)" in text
    assert "red since 2027-01-14" in text
    assert "https://github.com/o/n/actions/runs/101" in text


def test_all_three_kinds_combined_in_one_message_per_recipient(world: ReminderWorld) -> None:
    world.enable_updates(notify=True)
    world.snapshots["o/n"] = Snapshot(
        HEAD1, "FAILURE", None, (bot_pull(12, head=UPD1),), (), branch="main"
    )
    world.runs_by_repo["o/n"] = (
        make_run(101, slug="o/n", name="Nightly", created_at="2027-01-14T08:00:00Z"),
    )
    assert world.run() == 0
    assert world.reminders() == []

    world.later(3 * DAY)
    assert world.run() == 0
    rems = world.reminders()
    assert len(rems) == 1
    to, text = rems[0]
    assert to == "lead"
    assert "default branch (main)" in text
    assert "dependency update #12" in text
    assert "workflow Nightly (schedule)" in text


def test_changed_lead_gets_the_reminder(world: ReminderWorld) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    world.runs_by_repo["o/n"] = (
        make_run(101, slug="o/n", name="Nightly", created_at="2027-01-14T08:00:00Z"),
    )
    assert world.run() == 0

    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        '[repo."o/n"]\nlead = "newlead"\nreview = "author"\n',
        encoding="utf-8",
    )
    world.later(3 * DAY)
    assert world.run() == 0
    # red-main sends its first notice to newlead (no duplicate reminder in same round),
    # while the already-told workflow-red reminds newlead immediately.
    assert any(to == "newlead" and "Kind: red-main" in text for to, text in world.dms)
    rems = world.reminders()
    assert len(rems) == 1
    assert rems[0][0] == "newlead"
    assert "workflow Nightly (schedule)" in rems[0][1]
    assert "default branch" not in rems[0][1]

    # 3 days later, newlead gets the reminder for both red-main and workflow-red (never old lead)
    world.later(3 * DAY)
    assert world.run() == 0
    rems = world.reminders()
    assert len(rems) == 2
    assert rems[1][0] == "newlead"
    assert "default branch (main)" in rems[1][1]
    assert "workflow Nightly (schedule)" in rems[1][1]
    assert all(to != "lead" for to, _ in rems)


def test_pending_receipt_never_sends_twice_for_one_period(world: ReminderWorld) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0

    world.later(3 * DAY)
    world.wake = "pending"
    world.handed = "bh_1"
    assert world.run() == 0
    assert len(world.reminders()) == 1
    pending = world.read_ledger().pending
    assert len(pending) == 1
    assert pending[0].message is not None

    world.later(600)
    assert world.run() == 0
    assert len(world.reminders()) == 1

    world.receipts[0]["ping_state"] = "confirmed"
    world.wake = "sent"
    world.handed = None
    world.later(600)
    assert world.run() == 0
    assert len(world.reminders()) == 1
    assert world.read_ledger().pending == ()

    world.later(3 * DAY - 1)
    assert world.run() == 0
    assert len(world.reminders()) == 1

    world.later(1)
    assert world.run() == 0
    assert len(world.reminders()) == 2


def test_pending_receipt_still_settles_after_setting_removed(world: ReminderWorld) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    world.later(3 * DAY)
    world.wake = "pending"
    world.handed = "bh_1"
    assert world.run() == 0
    assert len(world.read_ledger().pending) == 1

    world.set_remind_days(None)
    world.receipts[0]["ping_state"] = "confirmed"
    world.later(600)
    assert world.run() == 0
    assert len(world.reminders()) == 1
    assert world.read_ledger().pending == ()


def test_preview_shows_due_reminder_without_mutating_state(
    world: ReminderWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    before = world.reminder_ledger.read_text(encoding="utf-8")
    capsys.readouterr()

    world.later(3 * DAY)
    assert world.preview() == 0
    out = lines(capsys)
    previews = [row for row in out if row.get("kind") == poll_red_reminders.KIND]
    assert len(previews) == 1
    assert previews[0]["status"] == "preview"
    assert previews[0]["to"] == ["lead"]
    assert "From the clock (reminder):" in str(previews[0]["text"])
    assert f"https://github.com/o/n/commit/{HEAD1}" in str(previews[0]["text"])
    assert world.reminder_ledger.read_text(encoding="utf-8") == before
    assert world.dms == []


def test_older_build_reads_existing_state_files_unchanged(world: ReminderWorld) -> None:
    world.enable_updates(notify=True)
    world.snapshots["o/n"] = Snapshot(
        HEAD1, "FAILURE", None, (bot_pull(12, head=UPD1),), (), branch="main"
    )
    world.runs_by_repo["o/n"] = (make_run(101, slug="o/n"),)
    assert world.run() == 0
    world.later(3 * DAY)
    assert world.run() == 0

    poll_raw = json.loads((world.state / poll_memory.NAME).read_text(encoding="utf-8"))
    assert poll_raw.keys() == poll_memory.MEMORY.keys()
    for repo_data in poll_raw["repos"].values():
        assert repo_data.keys() == poll_memory.REPO.keys()
    assert poll_memory.load(world.state / poll_memory.NAME) is not None

    updates_raw = json.loads((world.state / poll_updates.NAME).read_text(encoding="utf-8"))
    assert updates_raw.keys() == {"version", "bots", "observations", "pending", "told", "dropped"}
    assert poll_updates.load(world.state / poll_updates.NAME) is not None

    wf_raw = json.loads((world.state / poll_workflows.NAME).read_text(encoding="utf-8"))
    assert wf_raw.keys() == {"version", "repos", "pending"}
    assert poll_workflows.load(world.state / poll_workflows.NAME) is not None

    assert poll.load_settings(world.config) is not None


def test_batching_at_most_one_message_per_recipient_per_round(world: ReminderWorld) -> None:
    world.enable_updates(notify=True)
    pulls = tuple(bot_pull(n, head=f"{n:040x}") for n in range(1, poll_delivery.LINES + 3))
    world.snapshots["o/n"] = Snapshot(HEAD1, "SUCCESS", None, pulls, (), branch="main")
    assert world.run() == 0
    world.later(3 * DAY)
    assert world.run() == 0
    rems = world.reminders()
    assert len(rems) == 1
    assert "2 more follow with the next run." in rems[0][1]


def test_unreadable_reminder_ledger_fails_safely_without_sending(
    world: ReminderWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    world.state.mkdir(parents=True, exist_ok=True)
    world.reminder_ledger.write_text("{bad json", encoding="utf-8")
    assert world.run() == 1
    assert world.reminders() == []
    assert any(row.get("status") == "red-reminders-error" for row in lines(capsys))
    assert world.reminder_ledger.read_text(encoding="utf-8") == "{bad json"


def test_workflow_rate_limit_and_busy_locks_keep_entries_unknown(world: ReminderWorld) -> None:
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        '[repo."o/r1"]\nlead = "lead"\nreview = "author"\n'
        '[repo."o/r2"]\nlead = "lead"\nreview = "author"\n',
        encoding="utf-8",
    )
    world.enable_updates(notify=True)
    world.snapshots["o/r1"] = Snapshot(
        HEAD1, "SUCCESS", None, (bot_pull(12, head=UPD1),), (), branch="main"
    )
    world.snapshots["o/r2"] = Snapshot(HEAD1, "SUCCESS", None, (), (), branch="main")
    world.runs_by_repo["o/r1"] = (
        make_run(101, slug="o/r1", name="Nightly1", created_at="2027-01-14T08:00:00Z"),
    )
    world.runs_by_repo["o/r2"] = (
        make_run(102, slug="o/r2", name="Nightly2", created_at="2027-01-14T08:00:00Z"),
    )
    assert world.run() == 0
    assert world.reminders() == []

    # Move past period: RateLimited on r1 also leaves r2's workflow unread, and busy updates.lock
    # leaves update-red unknown -> no reminder sent for either.
    world.later(3 * DAY)
    world.errors_by_repo["o/r1"] = RateLimited("limit")
    with alerts_lock(world.state / "updates.lock"):
        assert world.run() == 0
    assert world.reminders() == []
    assert ("workflow-red", "o/r2", "10") in world.read_ledger().items
    assert ("update-red", "o/r1", "12") in world.read_ledger().items

    # Busy poll-workflows.lock also suppresses workflow reminders
    world.errors_by_repo.pop("o/r1")
    with alerts_lock(world.state / poll_workflows.LOCK):
        assert world.run() == 0
    rems = world.reminders()
    assert len(rems) == 1
    assert "dependency update #12" in rems[0][1]
    assert "Nightly" not in rems[0][1]


@pytest.mark.parametrize("elapsed", [41, 50])
def test_reminders_still_send_when_round_starts_late_in_poll(
    world: ReminderWorld, monkeypatch: pytest.MonkeyPatch, elapsed: int
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    world.later(3 * DAY)

    original = _cmd_poll.red_reminders_round
    clock = [1000.0]

    def late(
        config: Path,
        delivery: object,
        snapshots: object,
        sink: object,
        deadline: float,
        **kw: object,
    ) -> bool:
        poll_start = deadline - _cmd_poll_rounds.POLL_SECONDS
        clock[0] = poll_start + elapsed
        return original(config, delivery, snapshots, sink, deadline, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(_cmd_poll, "red_reminders_round", late)
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    assert world.run() == 0
    assert len(world.reminders()) == 1


def test_a_due_workflow_skipped_by_the_repo_cap_is_unknown(world: ReminderWorld) -> None:
    repos = [f"o/r{i}" for i in range(1, poll_workflows.MAX_REPOS_PER_ROUND + 2)]
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        + "".join(f'[repo."{repo}"]\nlead = "lead"\nreview = "author"\n' for repo in repos),
        encoding="utf-8",
    )
    for i, repo in enumerate(repos, 1):
        world.runs_by_repo[repo] = (make_run(100 + i, slug=repo, name=f"Nightly-{i}"),)
    assert world.run() == 0
    assert world.run() == 0
    assert len(world.read_ledger().items) == len(repos)
    world.later(3 * DAY)
    world.read_calls.clear()
    last = repos[-1]
    world.runs_by_repo[last] = (
        make_run(
            200,
            slug=last,
            name=f"Nightly-{len(repos)}",
            conclusion="success",
            created_at="2027-01-18T07:55:00Z",
        ),
    )

    assert world.run() == 0
    assert [slug for slug, _ in world.read_calls] == repos[:-1]
    first_round = world.reminders()
    skipped_entry = world.read_ledger().items[("workflow-red", last, "10")]
    assert world.run() == 0
    assert ("workflow-red", last, "10") not in world.read_ledger().items

    assert len(first_round) == 1
    assert all(f"{repo}: workflow" in first_round[0][1] for repo in repos[:-1])
    assert f"{last}: workflow" not in first_round[0][1]
    assert skipped_entry.round == 0


def test_failed_workflow_read_stays_unknown_until_observed_again(world: ReminderWorld) -> None:
    world.runs_by_repo["o/n"] = (make_run(101, slug="o/n"),)
    assert world.run() == 0
    original = world.read_ledger().items[("workflow-red", "o/n", "10")]
    world.later(3 * DAY)
    world.errors_by_repo["o/n"] = Unreachable("synthetic Actions connection failure")
    assert world.run() == 0
    assert world.reminders() == []
    assert world.read_ledger().items[original.key] == original

    world.later(60)
    world.read_calls.clear()
    assert world.run() == 0
    assert world.read_calls == []
    assert world.reminders() == []
    assert world.read_ledger().items[original.key] == original


def test_unreachable_repository_does_not_preview_or_send_cached_workflow_reminder(
    world: ReminderWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.runs_by_repo["o/n"] = (make_run(101, slug="o/n"),)
    assert world.run() == 0
    entry = world.read_ledger().items[("workflow-red", "o/n", "10")]
    world.later(3 * DAY - 60)
    assert world.run() == 0
    assert not world.reminders()
    capsys.readouterr()
    world.later(60)
    world.errors["o/n"] = Unreachable("synthetic repo GraphQL connection failure")
    world.read_calls.clear()
    assert world.preview() == 0
    previewed = [row for row in lines(capsys) if row.get("kind") == "red-reminder"]
    assert world.run() == 0
    assert world.read_calls == []
    assert (previewed, world.reminders()) == ([], [])
    assert world.read_ledger().items[entry.key] == entry


@pytest.mark.parametrize("later_check", ["SUCCESS", "PENDING", "WITHHELD", "unreachable"])
def test_dependency_reminder_honors_the_later_updates_observation(
    world: ReminderWorld, monkeypatch: pytest.MonkeyPatch, later_check: str
) -> None:
    world.enable_updates()
    red = Snapshot(HEAD1, "SUCCESS", None, (bot_pull(),), (), branch="main")
    world.snapshots["o/n"] = red
    assert world.run() == 0
    first_notices = [text for _, text in world.dms if "Kind: update-red" in text]
    assert len(first_notices) == 1
    entry = world.read_ledger().items[("update-red", "o/n", "12")]
    world.later(3 * DAY)
    observed: list[str] = []

    def refresh(slug: str, token: str, **kw: object) -> Snapshot:
        observed.append(slug)
        if later_check == "unreachable":
            raise Unreachable("synthetic updates refresh failure")
        return replace(red, pulls=(bot_pull(checks=later_check),))

    monkeypatch.setattr(_cmd_poll, "fetch_with_updates", refresh)
    assert world.run() == 0
    assert observed == ["o/n"]
    assert world.reminders() == []
    items = world.read_ledger().items
    if later_check == "SUCCESS":
        assert entry.key not in items
    else:
        assert items[entry.key] == entry


def test_preview_suppresses_reminder_when_it_previews_a_first_red_main_notice(
    world: ReminderWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    world.later(3 * DAY)
    world.config.write_text(
        'dev = "dev"\nmaintainer = "maintainer"\nalerts_room = "room"\n'
        '[repo."o/n"]\nlead = "newlead"\nreview = "author"\n',
        encoding="utf-8",
    )
    capsys.readouterr()
    assert world.preview() == 0
    previewed = lines(capsys)
    first = [row for row in previewed if row.get("kind") == "red-main"]
    duplicate = [row for row in previewed if row.get("kind") == "red-reminder"]
    assert len(first) == 1 and first[0]["to"] == ["newlead"]
    assert world.run() == 0
    assert [(to, "Kind: red-main" in text) for to, text in world.dms] == [("newlead", True)]
    assert duplicate == []


def test_superseded_red_poll_does_not_send_after_a_newer_green_poll(
    world: ReminderWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.snapshots["o/n"] = Snapshot(HEAD1, "FAILURE", None, (), (), branch="main")
    assert world.run() == 0
    world.later(3 * DAY)
    original = _cmd_poll_rounds.deliver_red_reminders
    ran_newer: list[int] = []

    def interleaved(*args: object, **kwargs: object) -> bool:
        if not ran_newer:
            world.snapshots["o/n"] = Snapshot(HEAD1, "SUCCESS", None, (), (), branch="main")
            ran_newer.append(world.run())
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(_cmd_poll_rounds, "deliver_red_reminders", interleaved)
    assert world.run() == 0
    assert ran_newer == [0]
    assert world.reminders() == []


def test_updates_lock_io_error_does_not_stop_workflow_round_when_reminders_off(
    world: ReminderWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.set_remind_days(None)
    world.enable_updates()
    world.runs_by_repo["o/n"] = (make_run(101, slug="o/n"),)
    old_lock = alerts_lock

    @contextmanager
    def lock(path: Path) -> Iterator[None]:
        if path.name == "updates.lock":
            raise PermissionError("synthetic updates.lock permission error")
        with old_lock(path):
            yield

    monkeypatch.setattr(_cmd_poll, "alerts_lock", lock)
    assert world.run() == 0
    assert world.read_calls == [("o/n", "main")]
    assert any("failing workflows" in text for _, text in world.dms)


def test_workflow_read_with_no_saved_result_does_not_remind_from_old_ledger(
    world: ReminderWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.runs_by_repo["o/n"] = (make_run(101, slug="o/n"),)
    assert world.run() == 0
    stored = world.read_ledger().items[("workflow-red", "o/n", "10")]
    world.later(3 * DAY)
    world.runs_by_repo["o/n"] = (
        make_run(102, slug="o/n", conclusion="success", created_at="2027-01-18T07:55:00Z"),
    )

    def cannot_save(path: Path, ledger: poll_workflows.Ledger) -> None:
        assert path.name == poll_workflows.NAME
        assert not ledger.repos["o/n"].failing
        raise PermissionError("synthetic permission error while saving recovered workflows")

    monkeypatch.setattr(poll_workflows, "save", cannot_save)
    world.read_calls.clear()
    assert world.run() == 1
    assert world.read_calls == [("o/n", "main")]
    assert world.reminders() == []
    assert world.read_ledger().items[stored.key] == stored


def test_actions_success_on_cached_branch_does_not_confirm_current_default_branch(
    world: ReminderWorld,
) -> None:
    world.runs_by_repo["o/n"] = (make_run(101, slug="o/n"),)
    assert world.run() == 0
    stored = world.read_ledger().items[("workflow-red", "o/n", "10")]
    world.later(3 * DAY)
    world.errors["o/n"] = Unreachable("synthetic repo GraphQL connection failure")
    world.read_calls.clear()
    assert world.run() == 0
    assert world.read_calls == [("o/n", "main")]
    assert world.reminders() == []
    assert world.read_ledger().items[stored.key] == stored
