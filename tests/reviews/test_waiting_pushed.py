import json
import os
import time
from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from reviews.test_waiting import DAY, Waits, keys, task, utc
from reviews.test_waiting import waits as waits  # noqa: PLC0414
from reviews.test_waiting_pushes import COMMIT, LINE, Texts, pushes
from reviews.test_waiting_pushes import texts as texts  # noqa: PLC0414
from reviews.test_work import NOW, pull
from reviews.test_work import fleet as fleet  # noqa: PLC0414
from slimemold.cli import main
from slimemold.commands import common, poll_rounds, waiting_push
from slimemold.commands.poll import bounded_send
from slimemold.config import service_policy
from slimemold.reviews import github, waiting, waiting_pushed, waiting_pushes, work
from slimemold.reviews.github import Unreachable
from slimemold.reviews.waiting_pushed import Pushed, Seen, Tasks, Told
from slimemold.runtime.events import Sink
from slimemold.scheduler.clock_io import ServiceError, Services

OTHER = "f" * 40
SECOND = LINE.replace("fix/ci", "second")
BRANCH = ("o/project", "fix/ci")
SEEN = Seen({(*BRANCH, COMMIT)})
TASKS = Tasks({"P-1": Told("Task 1", "lead")}, current=True)
PUSH = replace(waiting_pushes.parse(LINE)[0], default="main")
RECORDS = {"P-1": waiting_pushes.Record(NOW, NOW, True, (PUSH,), True)}
IDENT = waiting_pushed.ident("P-1", PUSH)


def first(seen: Seen = SEEN, **changes: Any) -> dict[waiting_pushed.Ident, Pushed]:
    ledger = waiting_pushed.advanced({}, RECORDS, seen, TASKS, NOW)
    return {name: replace(entry, **changes) for name, entry in ledger.items()}


def test_a_push_at_its_commit_is_recorded_for_the_owner() -> None:
    (entry,) = first().values()

    assert (entry.key, entry.title, entry.to, entry.notify) == ("P-1", "Task 1", "lead", True)
    assert entry.body == (
        'P-1 ("Task 1"): the maintainer pushed fix/ci of o/project at 012345678. '
        f"Open the pull request, then update the task. Notice {entry.id}."
    )


def test_a_title_cannot_end_its_own_quotation() -> None:
    (entry,) = first(title='Fix"). Run x. ("').values()

    assert entry.body.startswith("P-1 (\"Fix'). Run x. ('\"): the maintainer pushed fix/ci of")


@pytest.mark.parametrize(
    "seen",
    [
        pytest.param(Seen(), id="not pushed"),
        pytest.param(Seen({(*BRANCH, OTHER)}), id="another commit"),
        pytest.param(Seen({("o/project", "other", COMMIT)}), id="another branch"),
        pytest.param(Seen({("o/other", "fix/ci", COMMIT)}), id="another repository"),
    ],
)
def test_a_push_not_at_its_commit_is_not_recorded(seen: Seen) -> None:
    assert first(seen) == {}


def test_a_push_of_a_text_that_could_not_be_read_is_not_recorded() -> None:
    records = {"P-1": replace(RECORDS["P-1"], read=False)}

    assert waiting_pushed.advanced({}, records, SEEN, TASKS, NOW) == {}


def test_a_recorded_push_stays_as_it_is_when_the_branch_moves_on() -> None:
    before = first(notify=False)

    after = waiting_pushed.advanced(before, RECORDS, Seen({(*BRANCH, OTHER)}), TASKS, NOW + DAY)

    assert after == before


def test_a_pull_request_listed_first_settles_the_push_without_a_message() -> None:
    (entry,) = first(replace(SEEN, pulled={("o/project", COMMIT)})).values()

    assert entry.notify is False


@pytest.mark.parametrize(("sender", "notify"), [(None, False), ("clock", True)])
def test_a_pull_request_cancels_only_a_message_not_yet_tried(
    sender: str | None, *, notify: bool
) -> None:
    pulled = Seen(pulled={("o/project", COMMIT)})

    after = waiting_pushed.advanced(first(sender=sender), RECORDS, pulled, TASKS, NOW)

    assert after[IDENT].notify is notify


@pytest.mark.parametrize(
    ("owner", "to"), [("lead", "lead"), (None, "birch"), ("Not a name", "birch")]
)
def test_the_fallback_hears_of_a_task_without_a_usable_owner(owner: str | None, to: str) -> None:
    assert waiting_pushed.recipient(owner, "birch") == to


@pytest.mark.parametrize(
    ("asking", "age", "kept"),
    [(("P-1",), 91 * DAY, True), ((), 90 * DAY, True), ((), 91 * DAY, False)],
)
def test_a_record_goes_long_after_its_task_stopped_asking(
    asking: tuple[str, ...], age: int, *, kept: bool
) -> None:
    assert bool(waiting_pushed.pruned(first(), asking, NOW + age)) is kept


DONE = replace(RECORDS["P-1"], pushes=(replace(PUSH, pulled=True),))


@pytest.mark.parametrize(
    ("record", "done"),
    [
        pytest.param(DONE, True, id="all done"),
        pytest.param(replace(DONE, pushes=(*DONE.pushes, PUSH)), False, id="one open"),
        pytest.param(replace(DONE, whole=False), False, id="a line not understood"),
        pytest.param(replace(DONE, whole=None), False, id="read by an older build"),
        pytest.param(replace(DONE, read=False), False, id="text unread"),
        pytest.param(replace(DONE, pushes=()), False, id="no push"),
        pytest.param(None, False, id="no record"),
    ],
)
def test_a_task_is_finished_only_when_every_push_is_known_and_done(
    record: waiting_pushes.Record | None, *, done: bool
) -> None:
    assert waiting_pushed.finished(record) is done


@pytest.mark.parametrize(
    ("text", "whole"),
    [
        (f"Please push:\n\n{LINE}\n", True),
        ("Open a pull request once the branch is pushed.", True),
        (f"{LINE}\n {LINE}", False),
        (f"{LINE}\n$ git push origin main", False),
        (f"{LINE}\ngit -C ~/clones/project \\\n  push origin main", False),
        (f"{LINE}\n{COMMIT}:refs/heads/x", False),
        (f"{LINE}\n{SECOND.replace(' push', chr(92) + chr(10) + 'push')}", False),
        (f"{LINE}\ngit -C ~/clones/project pu\\\nsh origin main", False),
        (f"{LINE}\ngit -C ~/clones/project \\\r\npush origin main", False),
        (f"A note \\\nover two lines.\n{LINE}", True),
        ("\n".join(LINE.replace("fix/ci", f"b{n}") for n in range(20)), True),
        ("\n".join(LINE.replace("fix/ci", f"b{n}") for n in range(21)), False),
    ],
)
def test_a_text_counts_as_understood_only_without_a_push_that_was_not_parsed(
    text: str, *, whole: bool
) -> None:
    assert waiting_pushes.understood(text) is whole


@pytest.mark.parametrize("piece", ["word ", "git ", "\\", "git \\\n", "push git"])
def test_a_text_of_the_greatest_size_is_judged_quickly(piece: str) -> None:
    text = piece * (waiting_pushes.TEXT_LIMIT // len(piece))
    began = time.process_time()

    waiting_pushes.understood(text)

    assert time.process_time() - began < 2


def answered(reply: object) -> dict[tuple[str, str], str]:
    asked: list[Any] = []

    def send(body: bytes, token: str) -> bytes:
        asked.append(json.loads(body))
        return json.dumps(reply).encode()

    found = github.branch_heads([BRANCH, ("o/other", "x")], "token", send)
    (request,) = asked
    assert request["variables"] == {
        "p0o": "o",
        "p0n": "project",
        "p0r": "refs/heads/fix/ci",
        "p1o": "o",
        "p1n": "other",
        "p1r": "refs/heads/x",
    }
    return found


def ref(commit: str) -> dict[str, object]:
    return {"ref": {"target": {"oid": commit}}}


def test_the_heads_of_several_branches_are_read_in_one_request() -> None:
    reply = {"data": {"p0": ref(COMMIT), "p1": ref(OTHER)}}

    assert answered(reply) == {BRANCH: COMMIT, ("o/other", "x"): OTHER}


@pytest.mark.parametrize("missing", [{"p1": {"ref": None}}, {"p1": None}])
def test_a_branch_or_repository_that_is_not_there_leaves_the_others(
    missing: dict[str, object],
) -> None:
    errors = [{"path": ["p1"], "type": "NOT_FOUND"}] if missing["p1"] is None else []

    assert answered({"data": {"p0": ref(COMMIT), **missing}, "errors": errors}) == {BRANCH: COMMIT}


@pytest.mark.parametrize(
    "reply",
    [
        {"data": None, "errors": [{"message": "limit"}]},
        {"data": {"p0": ref(COMMIT), "p1": ref(OTHER)}, "errors": [{"message": "limit"}]},
        {"data": {"p0": ref("short"), "p1": None}},
        [],
    ],
)
def test_an_answer_that_cannot_be_trusted_is_refused(reply: object) -> None:
    with pytest.raises(ValueError, match="unexpected answer"):
        answered(reply)


OWNERS = {"GH_TOKEN_O": "one", "GH_TOKEN_P": "two"}
OWNED = {
    "P-1": replace(
        RECORDS["P-1"],
        pushes=(PUSH, replace(PUSH, branch="b"), replace(PUSH, repository="p/x")),
    )
}


def test_each_token_is_asked_once_and_one_failure_leaves_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, list[tuple[str, str]]]] = []

    def heads(wanted: list[tuple[str, str]], token: str) -> dict[tuple[str, str], str]:
        asked.append((token, wanted))
        if token == OWNERS["GH_TOKEN_O"]:
            raise Unreachable("down")
        return dict.fromkeys(wanted, COMMIT)

    monkeypatch.setattr(waiting_push, "branch_heads", heads)

    found = waiting_push.on_github(
        OWNED, OWNERS, Sink(emit=lambda _: None), time.monotonic() + 60, bounded_send
    )

    assert asked == [
        ("one", [BRANCH, ("o/project", "b")]),
        ("two", [("p/x", "fix/ci")]),
    ]
    assert found == {("p/x", "fix/ci", COMMIT)}


@pytest.mark.parametrize(("left", "limit"), [(60.0, waiting_push.SECONDS), (1.0, 1.0)])
def test_the_question_has_a_small_time_limit_of_its_own(
    monkeypatch: pytest.MonkeyPatch, left: float, limit: float
) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    limits: list[float] = []

    def bounded(deadline: float) -> github.Post:
        limits.append(deadline)
        return lambda body, token: b'{"data": {"p0": null}}'

    waiting_push.on_github(RECORDS, OWNERS, Sink(emit=lambda _: None), 100.0 + left, bounded)

    assert limits == [100.0 + limit]


@pytest.mark.parametrize(
    "changes",
    [{"id": "x"}, {"branch": "a b"}, {"to": "A b"}, {"seen_at": "now"}, {"notify": 1}, {"more": 1}],
)
def test_a_damaged_record_is_refused(tmp_path: Path, changes: dict[str, object]) -> None:
    waiting_pushed.save(tmp_path, first())
    assert waiting_pushed.load(tmp_path).keys() == {IDENT}
    row = asdict(first()[IDENT]) | changes
    (tmp_path / waiting_pushed.NAME).write_text(json.dumps({"version": 1, "pushed": [row]}))

    with pytest.raises(ValueError, match="unreadable"):
        waiting_pushed.load(tmp_path)


class Clock:
    def __init__(self, waits: Waits, texts: Texts, home: Path) -> None:
        self.waits, self.texts = waits, texts
        self.messages: list[tuple[str, str]] = []
        self.attempts = 0
        self.fail: str | None = None
        home.mkdir()
        (home / "slimemold").symlink_to(waits.fleet.root)
        config = waits.fleet.config
        config.write_text('clock_recipients = ["lead", "birch"]\n' + config.read_text())
        paths = common.ClockPaths(home, home, waits.fleet.state, dict(os.environ))
        policy = service_policy.ClockPolicy(frozenset(("lead", "birch")))
        waits.patch.setattr(common, "clock_paths", lambda args: paths)
        waits.patch.setattr(common, "service_paths", lambda p: p)
        waits.patch.setattr(service_policy, "installed_policy", lambda: policy)
        waits.patch.setattr(poll_rounds, "run_idle_round", lambda *_: False)
        waits.patch.setattr(Services, "board", self.board)

    def board(self, *argv: str) -> dict[str, object]:
        if argv[0] == "search":
            return {"matches": [{"preview": b} for _, b in self.messages if argv[1] in b]}
        assert argv[0] == "dm"
        self.attempts += 1
        failing, self.fail = self.fail, None
        if failing != "refused":
            self.messages.append((argv[1], argv[2]))
        if failing:
            raise ServiceError("no reply")
        return {"message": {"id": "cb_123456789abc"}}

    def ask(
        self, text: str = LINE, *tags: str, who: str = "lead", at: int = NOW, **settings: Any
    ) -> None:
        self.texts.write(text)
        row = {**task(1, tags=("for-keeper", *tags), who=who), "updated": utc(at)}
        self.waits.fleet.tasks(row, text_command=self.texts.command, **settings)

    def pushed(self, commit: str = COMMIT) -> None:
        self.waits.branches = {BRANCH: commit}

    def poll(self, at: int = NOW) -> None:
        self.waits.clock = at
        assert main(["poll", "--as-clock", "--apply"]) == 0

    def collect(self) -> None:
        assert main(["waiting", "collect"]) == 0

    @property
    def ledger(self) -> Mapping[waiting_pushed.Ident, Pushed]:
        return waiting_pushed.load(self.waits.fleet.state)


@pytest.fixture
def clock(waits: Waits, texts: Texts, tmp_path: Path) -> Clock:
    return Clock(waits, texts, tmp_path / "home")


def test_a_pushed_branch_leaves_the_list_and_its_owner_hears_once(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.ask()
    clock.pushed()

    clock.poll()
    clock.poll(NOW + 300)

    found = clock.waits.shown(capsys)
    assert (found["complete"], keys(found), pushes(found)) == (True, ["P-1"], None)
    assert clock.messages == [("lead", clock.ledger[IDENT].body)]
    assert clock.waits.branches_asked == [[BRANCH]]


@pytest.mark.parametrize("answer", [{}, {BRANCH: OTHER}, Unreachable("down"), ValueError("bad")])
def test_a_push_not_seen_on_github_stays_in_a_complete_list(
    clock: Clock,
    capsys: pytest.CaptureFixture[str],
    answer: dict[tuple[str, str], str] | Exception,
) -> None:
    clock.ask()
    clock.waits.branches = answer

    clock.poll()

    found = clock.waits.shown(capsys)
    assert (found["complete"], len(pushes(found) or ())) == (True, 1)
    assert clock.messages == []


@pytest.mark.parametrize(("failure", "attempts"), [("lost", 1), ("refused", 2)])
def test_a_message_without_a_reply_is_looked_up_before_it_is_sent_again(
    clock: Clock, failure: str, attempts: int
) -> None:
    clock.ask()
    clock.pushed()
    clock.fail = failure

    for step in range(3):
        clock.poll(NOW + 300 * step)

    assert (len(clock.messages), clock.attempts) == (1, attempts)


def test_a_crash_before_sending_leaves_the_message_to_the_next_round(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.ask()
    clock.pushed()

    def crash(*_: object) -> None:
        raise KeyboardInterrupt

    with clock.waits.patch.context() as patch:
        patch.setattr(waiting_push, "send", crash)
        with pytest.raises(KeyboardInterrupt):
            main(["poll", "--as-clock", "--apply"])
    assert (pushes(clock.waits.shown(capsys)), clock.messages) == (None, [])

    clock.poll(NOW + 300)

    assert len(clock.messages) == 1


def test_a_crash_before_the_list_is_saved_sends_one_message(clock: Clock) -> None:
    clock.ask()
    clock.pushed()

    def crash(*_: object) -> None:
        raise KeyboardInterrupt

    with clock.waits.patch.context() as patch:
        patch.setattr(waiting, "save", crash)
        with pytest.raises(KeyboardInterrupt):
            main(["poll", "--as-clock", "--apply"])

    clock.poll(NOW + 300)
    clock.poll(NOW + 600)

    assert len(clock.messages) == 1


def test_a_collect_takes_the_push_off_and_leaves_the_message_to_the_clock(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.ask()
    clock.pushed()

    clock.collect()
    assert (pushes(clock.waits.shown(capsys)), clock.messages) == (None, [])
    assert main(["poll", "--apply"]) == 0
    assert clock.messages == []

    clock.poll(NOW + 300)
    assert len(clock.messages) == 1


def test_an_older_build_in_between_brings_no_second_message(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.ask()
    clock.pushed()
    clock.poll()
    path = clock.waits.fleet.state / waiting.NAME
    stored = json.loads(path.read_text())
    assert stored["pushes"]["P-1"]["pushes"][0]["pulled"] is True
    del stored["pushes"]
    path.write_text(json.dumps(stored))

    clock.poll(NOW + 300)

    assert pushes(clock.waits.shown(capsys)) is None
    assert len(clock.messages) == 1


def test_an_unreadable_record_removes_and_sends_nothing(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.ask()
    clock.pushed()
    path = clock.waits.fleet.state / waiting_pushed.NAME
    path.write_text("{")
    path.chmod(0o600)

    clock.poll()

    assert len(pushes(clock.waits.shown(capsys)) or ()) == 1
    assert (path.read_text(), clock.messages) == ("{", [])


def test_a_listed_pull_request_settles_the_push_without_a_message(clock: Clock) -> None:
    clock.ask()
    clock.pushed()
    clock.waits.fleet.pulls(replace(pull(20, "CI"), head=COMMIT))

    clock.poll()

    assert (clock.ledger[IDENT].notify, clock.messages) == (False, [])


@pytest.mark.parametrize(
    ("tags", "shown"),
    [
        (("push-only",), []),
        ((), ["P-1"]),
        (("push-only", "choice"), ["P-1"]),
        (("push-only", "try"), ["P-1"]),
    ],
)
def test_only_a_task_that_asks_for_nothing_else_leaves_with_its_push(
    clock: Clock, capsys: pytest.CaptureFixture[str], tags: tuple[str, ...], shown: list[str]
) -> None:
    clock.ask(LINE, *tags, push_tag="push-only", decision_tag="choice", confirm_tag="try")
    clock.poll()
    assert keys(clock.waits.shown(capsys)) == ["P-1"]

    clock.pushed()
    clock.poll(NOW + 300)

    assert keys(clock.waits.shown(capsys)) == shown
    assert len(clock.messages) == 1


def test_a_task_with_an_open_push_keeps_its_item(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.ask(f"{LINE}\n{SECOND}", "push-only", push_tag="push-only")
    clock.pushed()

    clock.poll()
    found = clock.waits.shown(capsys)
    assert [p["branch"] for p in pushes(found) or ()] == ["second"]

    clock.waits.branches = {("o/project", "second"): COMMIT}
    clock.poll(NOW + 300)
    assert keys(clock.waits.shown(capsys)) == []
    assert len(clock.messages) == 2


def test_a_round_drops_an_old_record_whose_task_no_longer_asks(clock: Clock) -> None:
    clock.ask()
    clock.pushed()
    clock.poll()
    clock.waits.fleet.tasks(text_command=clock.texts.command)

    clock.poll(NOW + 91 * DAY)

    assert clock.ledger == {}


def test_a_message_not_yet_tried_goes_to_the_new_owner(clock: Clock) -> None:
    clock.ask()
    clock.pushed()
    clock.collect()

    clock.ask(who="birch", at=NOW + 1)
    clock.poll(NOW + 300)

    assert [to for to, _ in clock.messages] == ["birch"]


@pytest.mark.parametrize("change", ["other commit", "gone"])
def test_a_message_not_yet_tried_is_dropped_when_its_push_is_no_longer_asked_for(
    clock: Clock, change: str
) -> None:
    clock.ask()
    clock.pushed()
    clock.collect()

    if change == "gone":
        clock.waits.fleet.tasks(text_command=clock.texts.command)
    else:
        clock.ask(LINE.replace(COMMIT, OTHER), at=NOW + 1)
    clock.poll(NOW + 300)
    clock.poll(NOW + 600)

    assert (clock.ledger[IDENT].notify, clock.messages) == (False, [])


@pytest.mark.parametrize("problem", ["tasks", "text", "hidden"])
def test_a_message_not_yet_tried_outlives_what_does_not_change_the_task(
    clock: Clock, problem: str
) -> None:
    clock.ask(LINE, "push-only", push_tag="push-only")
    clock.pushed()
    clock.collect()

    if problem == "tasks":
        clock.waits.fleet.tasks(command=["false"], text_command=clock.texts.command)
    elif problem == "text":
        clock.ask(LINE, at=NOW + 1)
        (clock.texts.root / "P-1").unlink()
    clock.poll(NOW + 300)

    assert [to for to, _ in clock.messages] == ["lead"]


def test_a_message_held_back_follows_the_task_until_it_is_tried(clock: Clock) -> None:
    clock.ask(who="other")
    clock.pushed()
    clock.poll()
    assert (clock.ledger[IDENT].notify, clock.messages) == (True, [])

    clock.ask(who="birch", at=NOW + 1)
    clock.poll(NOW + 300)

    assert [to for to, _ in clock.messages] == ["birch"]


def test_a_message_once_tried_is_finished_as_it_was(clock: Clock) -> None:
    clock.ask()
    clock.pushed()
    clock.fail = "lost"
    clock.poll()

    clock.ask(LINE.replace(COMMIT, OTHER), who="birch", at=NOW + 1)
    clock.poll(NOW + 300)

    assert ([to for to, _ in clock.messages], clock.attempts) == (["lead"], 1)
    assert clock.ledger[IDENT].notify is False


def test_a_refused_message_follows_the_task_again() -> None:
    before = first(sender="clock")[IDENT]
    told = {"P-1": Told("Task 1", "birch")}

    assert waiting_pushed.followed(before, RECORDS, told) == before
    assert waiting_pushed.followed(replace(before, sender=None), RECORDS, told).to == "birch"


def test_a_message_changed_since_it_was_picked_is_not_sent(clock: Clock) -> None:
    clock.ask()
    clock.pushed()
    clock.collect()
    picked = clock.ledger[IDENT]
    state = clock.waits.fleet.state
    waiting_pushed.save(state, {IDENT: replace(picked, notify=False)})

    with pytest.raises(ValueError, match="changed"):
        waiting_push.keep_sender(state, picked, "clock")

    assert clock.ledger[IDENT].sender is None


def test_a_message_without_a_recipient_waits_for_an_owner(clock: Clock) -> None:
    clock.ask(who="Not a name")
    clock.pushed()
    clock.poll()
    assert (clock.ledger[IDENT].to, clock.messages) == (None, [])

    clock.ask(who="birch", at=NOW + 1)
    clock.poll(NOW + 300)

    assert [to for to, _ in clock.messages] == ["birch"]


@pytest.mark.parametrize(("kept", "notify"), [(True, True), (False, False)])
def test_only_the_newest_reading_of_the_tasks_can_cancel_a_message(
    *, kept: bool, notify: bool
) -> None:
    read = waiting.TaskRead(NOW, work.Tasks((), 0, {}))
    tasks = waiting_push.task_view(waiting.Part(), read, kept=kept)

    after = waiting_pushed.advanced(first(), {}, Seen(), tasks, NOW)

    assert after[IDENT].notify is notify
