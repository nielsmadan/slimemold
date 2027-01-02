from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reviews.test_poll_send import lines
from reviews.test_poll_workflows import NOW, WorkflowWorld
from slimemold.commands import release_notices
from slimemold.reviews import poll_releases
from slimemold.reviews.github import Unreachable
from slimemold.reviews.poll import Release, Repo, Snapshot
from slimemold.reviews.poll_memory import Notice
from slimemold.reviews.poll_releases import (
    DAY,
    Count,
    Ledger,
    Seen,
    Settings,
    State,
    advance,
    body,
    due,
    quiet,
    recipient,
    settled,
)
from slimemold.reviews.releases import Known

RULE = Settings(commits=10, days=14, min_days_between=1, remind_days=7, repos=("o/n",))
TEXT = """commits = 10
days = 14
min_days_between = 1
remind_days = 7
repos = ["o/n"]
"""
TAG, NEXT_TAG = "a" * 40, "b" * 40
MAIN = "0000000000000000000000000000000000000004"


def release(age: int, tag: str = "v1.0.0") -> Known:
    return Known(tag, TAG, NOW - age, NOW - age)


def seen(commits: int = 10, *, age: int = 2 * DAY, passed: bool = True, to: str = "lead") -> Seen:
    return Seen(release(age), to, Count(TAG, MAIN, commits), passed)


def after(ledger: Ledger, found: Seen | None, now: int = NOW) -> tuple[Ledger, list[str]]:
    """One round in which every message is delivered, and the triggers of what it sent."""
    current, ready = advance(ledger, RULE, {} if found is None else {"o/n": found}, now)
    left = tuple(n for n in current.pending if n not in ready)
    return settled(current, left, ready, now), [n.trigger_id for n in ready]


def test_the_settings_are_read(tmp_path: Path) -> None:
    path = tmp_path / poll_releases.CONFIG
    assert poll_releases.load_settings(path) is None
    path.write_text(TEXT)
    assert poll_releases.load_settings(path) == RULE


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(TEXT.replace("commits = 10\n", ""), id="missing key"),
        pytest.param(TEXT + "extra = 1\n", id="unknown key"),
        pytest.param(TEXT.replace("= 14", "= 0"), id="zero"),
        pytest.param(TEXT.replace("= 14", "= true"), id="not a number"),
        pytest.param(TEXT.replace('["o/n"]', "[]"), id="no repository"),
        pytest.param(TEXT.replace('["o/n"]', '["o/n", "O/N"]'), id="named twice"),
        pytest.param(TEXT.replace('["o/n"]', '["n"]'), id="no owner"),
        pytest.param(TEXT.replace('["o/n"]', "[1]"), id="not text"),
        pytest.param("commits = ", id="not TOML"),
    ],
)
def test_odd_settings_are_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / poll_releases.CONFIG
    path.write_text(text)
    with pytest.raises(ValueError, match=r"releases\.toml"):
        poll_releases.load_settings(path)


@pytest.mark.parametrize(
    ("commits", "age", "expected"),
    [
        pytest.param(10, 2 * DAY, True, id="exactly ten commits"),
        pytest.param(9, 2 * DAY, False, id="nine commits"),
        pytest.param(1, 14 * DAY, True, id="one commit after exactly 14 days"),
        pytest.param(1, 14 * DAY - 1, False, id="one commit a second before 14 days"),
        pytest.param(0, 30 * DAY, False, id="no commits after 14 days"),
    ],
)
def test_a_release_is_due_by_commits_or_by_age(commits: int, age: int, expected: bool) -> None:
    assert due(RULE, release(age), commits, NOW) is expected


@pytest.mark.parametrize(
    ("age", "state", "expected"),
    [
        pytest.param(DAY - 1, None, True, id="released less than a day ago"),
        pytest.param(DAY, None, False, id="released exactly a day ago"),
        pytest.param(9 * DAY, State("v1.0.0", told_at=NOW - 7 * DAY + 1), True, id="just told"),
        pytest.param(9 * DAY, State("v1.0.0", told_at=NOW - 7 * DAY), False, id="reminder"),
        pytest.param(2 * DAY, State("v0.9.0", told_at=NOW - DAY), False, id="told of another"),
    ],
)
def test_nothing_is_said_too_soon(age: int, state: State | None, expected: bool) -> None:
    assert quiet(RULE, state, release(age), NOW) is expected


def test_a_due_release_is_told_once_and_again_after_the_reminder_days() -> None:
    ledger, sent = after(Ledger(), seen())
    assert sent == ["poll:o/n:release-due:v1.0.0:1"]
    ledger, sent = after(ledger, seen(11), NOW + 7 * DAY - 1)
    assert sent == []
    ledger, sent = after(ledger, seen(12), NOW + 7 * DAY)
    assert sent == ["poll:o/n:release-due:v1.0.0:2"]


def test_a_release_ends_the_notice_and_the_next_due_one_is_told_at_once() -> None:
    ledger, _ = after(Ledger(), seen())
    released = Seen(release(-DAY, "v1.1.0"), "lead", Count(NEXT_TAG, MAIN, 12), True)
    ledger, sent = after(ledger, released, NOW + DAY)
    assert (ledger.repos["o/n"].tag, ledger.repos["o/n"].told_at, sent) == ("v1.1.0", None, [])
    _, sent = after(ledger, released, NOW + 2 * DAY)
    assert sent == ["poll:o/n:release-due:v1.1.0:1"]


def test_a_second_release_on_the_same_day_starts_the_day_again() -> None:
    first = Seen(release(DAY, "v1"), "lead", Count(TAG, MAIN, 10), True)
    second = Seen(release(DAY - 3600, "v2"), "lead", Count(NEXT_TAG, MAIN, 10), True)
    assert after(Ledger(), first)[1] == ["poll:o/n:release-due:v1:1"]
    assert after(Ledger(), second)[1] == []


def test_checks_that_have_not_passed_hold_the_notice_back() -> None:
    ledger, sent = after(Ledger(), seen(passed=False))
    assert sent == []
    assert after(ledger, seen(), NOW + 300)[1] == ["poll:o/n:release-due:v1.0.0:1"]


def test_a_repository_that_was_not_read_keeps_what_it_had() -> None:
    unsent = Notice("lead", poll_releases.KIND, "o/n", None, "v1.0.0:1", tries=1)
    ledger = Ledger({"o/n": State("v1.0.0")}, (unsent,))
    assert advance(ledger, RULE, {}, NOW) == (ledger, ())


def test_a_notice_still_due_keeps_its_tries() -> None:
    unsent = Notice("lead", poll_releases.KIND, "o/n", None, "v1.0.0:1", tries=1)
    ledger = Ledger({"o/n": State("v1.0.0", to="lead")}, (unsent,))
    assert advance(ledger, RULE, {"o/n": seen()}, NOW)[1] == (unsent,)


def test_a_stored_message_is_not_sent_again() -> None:
    stored = Notice("lead", poll_releases.KIND, "o/n", None, "v1.0.0:1", message="cb_1")
    ledger = Ledger({"o/n": State("v1.0.0", to="lead")}, (stored,))
    current, ready = advance(ledger, RULE, {"o/n": seen()}, NOW)
    assert (current.pending, ready) == ((stored,), ())


def test_a_repository_without_a_release_or_out_of_the_list_is_forgotten() -> None:
    ledger = Ledger({"o/n": State("v1.0.0"), "o/gone": State("v1")})
    assert advance(ledger, RULE, {"o/n": Seen(None)}, NOW) == (Ledger(), ())


@pytest.mark.parametrize(
    ("repo", "state", "expected"),
    [
        pytest.param(
            Repo("o/n", "lead", (), "never", ("author",)), State("v1", to="old"), "lead", id="lead"
        ),
        pytest.param(
            Repo("o/n", None, ("a", "b"), "never", ("author",)), None, "b", id="first notice"
        ),
        pytest.param(
            Repo("o/n", None, ("a", "b"), "never", ("author",)), State("v1", to="a"), "a", id="same"
        ),
        pytest.param(
            Repo("o/n", None, ("b",), "never", ("author",)), State("v1", to="a"), "b", id="left"
        ),
    ],
)
def test_the_recipient_stays_the_same_as_long_as_it_answers_for_the_repository(
    repo: Repo, state: State | None, expected: str
) -> None:
    assert recipient(repo, state, "b") == expected


@pytest.mark.parametrize(
    ("turn", "found", "text"),
    [
        pytest.param(
            1,
            seen(12, age=4 * DAY + 5),
            "From the clock: a release of o/n is due: "
            "12 commits since the last one, v1.0.0, 4 days ago.",
            id="first",
        ),
        pytest.param(
            2,
            seen(1, age=DAY),
            "From the clock: a release of o/n is still due: "
            "1 commit since the last one, v1.0.0, 1 day ago.",
            id="reminder",
        ),
    ],
)
def test_the_message_gives_the_facts_in_one_sentence(turn: int, found: Seen, text: str) -> None:
    notice = Notice("lead", poll_releases.KIND, "o/n", None, f"v1.0.0:{turn}")
    assert body([notice], {"o/n": found}, NOW, 0) == text


def test_a_message_about_several_repositories_has_a_sentence_for_each() -> None:
    notices = [
        Notice("lead", poll_releases.KIND, name, None, "v1.0.0:1") for name in ("o/n", "o/m")
    ]
    assert body(notices, {"o/n": seen(10), "o/m": seen(11)}, NOW, 3) == (
        "From the clock:\n"
        "- A release of o/n is due: 10 commits since the last one, v1.0.0, 2 days ago.\n"
        "- A release of o/m is due: 11 commits since the last one, v1.0.0, 2 days ago.\n"
        "3 more follow with the next run."
    )


def test_the_record_reads_back_as_saved(tmp_path: Path) -> None:
    path = tmp_path / poll_releases.NAME
    notice = Notice("lead", poll_releases.KIND, "o/n", None, "go/v1:2", message="cb_0123456789ab")
    ledger = Ledger(
        {"o/n": State("go/v1", Count(TAG, MAIN, 3), "lead", NOW, 1), "o/m": State("v2")}, (notice,)
    )
    poll_releases.save(path, ledger)
    assert poll_releases.load(path) == ledger


class ReleaseWorld(WorkflowWorld):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.config.with_name(poll_releases.CONFIG).write_text(TEXT)
        self.commits: tuple[str, int] | Exception = (MAIN, 12)
        self.counted: list[tuple[str, str]] = []
        patch.setattr(release_notices, "commits_since", self.count)
        patch.setattr(release_notices, "fetch_releases", lambda slug, token: self.releases)
        self.publish("v1.0.0", 2 * DAY)

    def publish(self, tag: str, age: int = 0, commit: str = TAG) -> None:
        published = datetime.fromtimestamp(self.now - age, UTC).isoformat()
        self.releases = (Release(tag, commit, published),)

    def count(self, slug: str, commit: str, token: str) -> tuple[str, int]:
        self.counted.append((slug, commit))
        if isinstance(self.commits, Exception):
            raise self.commits
        return self.commits

    def told(self) -> list[tuple[str, str]]:
        return [dm for dm in self.dms if "release of" in dm[1]]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReleaseWorld:
    return ReleaseWorld(tmp_path, monkeypatch)


SENTENCE = (
    "From the clock: a release of o/n is due: 12 commits since the last one, v1.0.0, 2 days ago."
)


def test_a_round_tells_the_lead_once(world: ReleaseWorld) -> None:
    assert world.run() == 0
    assert world.run() == 0
    assert world.told() == [("lead", SENTENCE)]


def test_one_recipient_gets_one_message_for_all_its_repositories(world: ReleaseWorld) -> None:
    world.config.write_text(world.config.read_text() + '\n[repo."o/m"]\nlead = "lead"\n')
    world.config.with_name(poll_releases.CONFIG).write_text(
        TEXT.replace('["o/n"]', '["o/n", "o/m"]')
    )
    for _ in range(2):
        assert world.run() == 0
    facts = "is due: 12 commits since the last one, v1.0.0, 2 days ago."
    text = f"From the clock:\n- A release of o/n {facts}\n- A release of o/m {facts}"
    assert world.told() == [("lead", text)]


def test_without_the_settings_nothing_is_counted_or_kept(world: ReleaseWorld) -> None:
    world.config.with_name(poll_releases.CONFIG).unlink()
    assert world.run() == 0
    assert (world.counted, world.told()) == ([], [])
    assert not (world.state / poll_releases.NAME).exists()


def test_commits_are_counted_again_only_after_a_new_head_or_release(world: ReleaseWorld) -> None:
    world.commits = (MAIN, 3)
    for _ in range(2):
        assert world.run() == 0
    assert world.counted == [("o/n", TAG)]
    world.publish("v1.0.1", 2 * DAY, NEXT_TAG)
    assert world.run() == 0
    assert world.counted == [("o/n", TAG), ("o/n", NEXT_TAG)]


@pytest.mark.parametrize("checks", ["FAILURE", "PENDING", "WITHHELD"])
def test_the_notice_waits_for_passed_checks(world: ReleaseWorld, checks: str) -> None:
    world.main_checks = checks
    world.run()
    assert (world.counted, world.told()) == ([], [])
    world.main_checks = "SUCCESS"
    world.run()
    assert world.told() == [("lead", SENTENCE)]


def test_a_count_for_a_newer_head_waits_for_its_checks(world: ReleaseWorld) -> None:
    world.commits = ("f" * 40, 12)
    assert world.run() == 0
    assert world.told() == []


def test_a_failed_count_is_logged_and_tells_nobody(
    world: ReleaseWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.commits = Unreachable("GitHub is unreachable: TimeoutError")
    assert world.run() == 0
    uncounted = [line for line in lines(capsys) if line["status"] == "releases-uncounted"]
    assert [(line["repo"], line["error"]) for line in uncounted] == [
        ("o/n", "GitHub is unreachable: TimeoutError")
    ]
    assert world.told() == []


def test_releases_that_were_not_read_leave_the_record_as_it_was(world: ReleaseWorld) -> None:
    world.run()
    before = poll_releases.load(world.state / poll_releases.NAME)
    world.releases = None
    world.now += 8 * DAY
    assert world.run() == 0
    assert poll_releases.load(world.state / poll_releases.NAME) == before
    assert len(world.told()) == 1


def test_a_listed_repository_the_poll_does_not_read_is_logged(
    world: ReleaseWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.config.with_name(poll_releases.CONFIG).write_text(
        TEXT.replace('["o/n"]', '["O/N", "o/other"]')
    )
    assert world.run() == 0
    unwatched = [line for line in lines(capsys) if line["status"] == "releases-unwatched"]
    assert [line["repo"] for line in unwatched] == ["o/other"]
    assert world.told() == [("lead", SENTENCE)]


def test_an_unreadable_record_fails_the_round_and_sends_nothing(world: ReleaseWorld) -> None:
    world.state.mkdir()
    (world.state / poll_releases.NAME).write_text("{")
    assert world.run() == 1
    assert world.told() == []


def test_the_preview_shows_what_is_due_and_keeps_nothing(
    world: ReleaseWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.preview() == 0
    shown = [line for line in lines(capsys) if line.get("kind") == poll_releases.KIND]
    assert [(line["status"], line["to"], line["text"]) for line in shown] == [
        ("preview", ["lead"], SENTENCE)
    ]
    assert not (world.state / poll_releases.NAME).exists()
    assert world.dms == []


def test_an_owner_is_chosen_as_for_a_red_default_branch() -> None:
    repo = Repo("o/n", None, ("a", "b", "c"), "never", ("author",))
    snapshot = Snapshot(MAIN, "SUCCESS", None, (), ())
    context = release_notices.Context(
        settings=None,  # type: ignore[arg-type]
        rule=RULE,
        snapshots={},
        memory=None,
        claims={},
        now=NOW,
        until=0,
        bounded_send=None,  # type: ignore[arg-type]
    )
    picked = {
        release_notices.chosen(context, repo, replace(snapshot, main=head * 40)) for head in "0123"
    }
    assert picked <= set(repo.owners)
    assert len(picked) > 1
