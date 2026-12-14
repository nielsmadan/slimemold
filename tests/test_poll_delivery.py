from dataclasses import replace

import pytest

from slimemold.poll_delivery import (
    DONE,
    FAILED,
    LINES,
    TRIES,
    WAITING,
    letters,
    settled,
    stored,
    unknown,
    wake,
)
from slimemold.poll_memory import Notice


def notice(to: str | None, kind: str, number: int = 7, key: str | None = None) -> Notice:
    return Notice(to, kind, "o/n", number, "h1", key)


def test_an_agent_gets_one_letter_listing_everything_for_it() -> None:
    pending = [notice("enki", "review"), notice("brigid", "red", 8), notice("enki", "merged", 9)]
    found = letters(pending)
    assert [(sent.to, sent.notices) for sent in found] == [
        ("enki", (pending[0], pending[2])),
        ("brigid", (pending[1],)),
    ]
    assert found[0].text.splitlines() == [
        "From the clock, about pull requests:",
        "- o/n#7 wants your review: https://github.com/o/n/pull/7",
        "- o/n#9 was merged: https://github.com/o/n/pull/9",
    ]


def test_each_kind_has_its_own_words() -> None:
    kinds = ["changes", "conflict", "unclaimed", "red-main"]
    text = letters([notice("enki", kind) for kind in kinds])[0].text
    assert text.splitlines()[1:] == [
        "- o/n#7 has a review asking for changes: https://github.com/o/n/pull/7",
        "- o/n#7 conflicts with its base branch: https://github.com/o/n/pull/7",
        "- o/n#7 has no agent. If you opened it, run: slimemold pr claim https://github.com/o/n/pull/7",
        "- o/n: the default branch has failed checks, and it is yours to look into: https://github.com/o/n/actions",
    ]


def test_what_goes_to_the_room_is_sent_alone_under_its_key() -> None:
    pending = [
        notice(None, "maintainer", 7, "n-pr-7-review"),
        notice(None, "maintainer", 8, "n-pr-8-review"),
    ]
    assert [(sent.to, sent.key, sent.text) for sent in letters(pending)] == [
        (None, "n-pr-7-review", "o/n#7 waits for your review: https://github.com/o/n/pull/7"),
        (None, "n-pr-8-review", "o/n#8 waits for your review: https://github.com/o/n/pull/8"),
    ]


def test_a_stored_message_is_never_written_again() -> None:
    kept = replace(notice("enki", "review"), message="cb_0123456789ab", tries=1)
    fresh = notice("enki", "red", 9)
    (written,) = letters([kept, fresh])
    assert written.notices == (fresh,)
    assert stored([kept, fresh, notice("lead", "red")]) == {("enki", "cb_0123456789ab"): (kept,)}


@pytest.mark.parametrize(
    ("entry", "state"),
    [
        ({"ping": "idle", "ping_state": "failed"}, FAILED),
        ({"ping": "idle", "ping_state": "pending", "bellhop_id": None}, FAILED),
        ({"ping": "idle", "ping_state": "pending", "bellhop_id": "bh_1"}, WAITING),
        ({"ping": "idle", "ping_state": "sent"}, DONE),
        ({"ping": "idle", "ping_state": "confirmed"}, DONE),
        ({"ping": "hold", "ping_state": "pending", "bellhop_id": "bh_1"}, DONE),
        ({"ping": "none", "ping_state": None}, DONE),
        ({"ping": "idle", "ping_state": "failed", "read_at": "2026-01-01T00:00:00Z"}, DONE),
    ],
)
def test_a_wake_is_done_once_handed_on_held_on_purpose_or_read(
    entry: dict[str, object], state: str
) -> None:
    assert wake([{"recipient": "lead", **entry}], "lead") == state


def test_a_receipt_for_someone_else_or_none_at_all_confirms_nothing() -> None:
    assert wake([{"recipient": "other", "ping": "idle", "ping_state": "sent"}], "lead") == FAILED
    assert wake(None, "lead") == FAILED


def test_a_long_letter_is_cut_and_says_how_much_follows() -> None:
    pending = [notice("enki", "red", number) for number in range(1, LINES + 4)]
    (sent,) = letters(pending)
    assert sent.notices == tuple(pending[:LINES])
    assert sent.text.splitlines()[-1] == "3 more follow with the next run."
    left, lost = settled(pending, sent.notices, DONE)
    assert (left, lost) == (tuple(pending[LINES:]), ())


def test_a_failed_letter_is_tried_again_and_then_given_up() -> None:
    pending: tuple[Notice, ...] = (notice("enki", "review"), notice("brigid", "red"))
    for tries in range(1, TRIES):
        pending, lost = settled(pending, letters(pending)[0].notices, FAILED)
        assert ([n.tries for n in pending], lost) == ([tries, 0], ())
    pending, lost = settled(pending, letters(pending)[0].notices, FAILED)
    assert [n.to for n in pending] == ["brigid"]
    assert [(n.to, n.tries) for n in lost] == [("enki", TRIES)]


def test_a_message_still_on_its_way_keeps_its_id_and_costs_no_try() -> None:
    pending = (notice("enki", "review"),)
    left, lost = settled(pending, pending, WAITING, "cb_0123456789ab")
    assert [(n.message, n.tries) for n in left] == [("cb_0123456789ab", 0)]
    assert lost == ()


def test_a_notice_without_words_or_key_is_not_sent() -> None:
    odd = [notice("enki", "later"), notice(None, "review"), notice(None, "maintainer")]
    assert letters(odd) == []
    assert unknown([*odd, notice("enki", "red")]) == tuple(odd)
