import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from fixtures.dispatch_fixture import Worker, finish_worker
from fixtures.poll_worker_fixture import (
    ATTEMPT,
    HANDLE,
    KEY,
    NONCE,
    SID,
    START,
    WRITTEN,
    Field,
    message,
    ok,
    row,
    snap,
)
from slimemold.reviews.poll import Repo
from slimemold.reviews.poll_memory import Notice
from slimemold.reviews.poll_worker import (
    DEFER,
    LEAD,
    NAME,
    RUNS,
    SKIP,
    UNHELD,
    WAIT,
    WORKER,
    Entry,
    Ledger,
    Route,
    Told,
    applies,
    kept,
    key,
    load,
    route,
    save,
    slot,
    text,
)
from slimemold.reviews.poll_worker_send import GIVEN_UP, MOVED, Step, advance, probe
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON, ServiceError
from slimemold.spores.attempt_pulls import SCHEMA as PULLS
from slimemold.spores.attempt_snapshot import Snapshot, read_snapshot
from slimemold.spores.dispatch import transaction

RED = Notice("lead", "red", "o/n", 7, "h1")
REPO = Repo("o/n", "lead", (), "rev", ())
KEYED = Entry(0, ATTEMPT, NONCE)
TOLD = Told(WRITTEN, HANDLE, SID)
HELD = Entry(0, ATTEMPT, NONCE, TOLD)


def run(field: Field, ledger: Ledger | None = None) -> tuple[Step, Ledger]:
    return advance(field.reach(), field.snapshot, ledger or {}, RED)


@pytest.mark.parametrize(
    ("repo", "notice", "expected"),
    [
        (REPO, RED, True),
        (REPO, replace(RED, kind="changes"), True),
        (REPO, replace(RED, kind="conflict"), True),
        (None, RED, False),
        (replace(REPO, lead=None), RED, False),
        (replace(REPO, lead=None, owners=("another", "lead")), RED, True),
        (replace(REPO, lead=None, owners=("another",)), RED, False),
        (REPO, replace(RED, to="enki"), False),
        (REPO, replace(RED, kind="review"), False),
        (REPO, replace(RED, kind="merged"), False),
        (REPO, replace(RED, message="cb_1"), False),
        (REPO, replace(RED, number=None), False),
        (replace(REPO, lead=None), replace(RED, to=None), False),
    ],
)
def test_only_unwritten_author_notices_to_a_configured_dispatcher_are_eligible(
    repo: Repo | None, notice: Notice, expected: bool
) -> None:
    assert applies(repo, notice) is expected


def test_a_verified_live_holder_of_the_pull_request_is_found_with_its_pins() -> None:
    found = route(snap(row(pulls=[]), row()), replace(RED, repo="O/N"))
    assert (found.to, found.reason) == (WORKER, "")
    assert found.holder is not None
    assert (found.holder.attempt, found.holder.session) == (ATTEMPT, SID)
    assert (found.holder.handle, found.holder.launch.key) == (HANDLE, (HANDLE, "pi", ATTEMPT))
    assert [(p.pid, p.started_at) for p in found.holder.launch.processes] == [
        (100, int(START.timestamp()))
    ]


UNREAD = "its holder's launch could not be read"


@pytest.mark.parametrize(
    ("rows", "to", "reason"),
    [
        ([], LEAD, UNHELD),
        ([row(pulls=[{"repo": "o/n", "number": 8}])], LEAD, UNHELD),
        ([row(lead="boss")], LEAD, "its holder was dispatched by another lead"),
        ([row(lead="boss", state="unknown")], LEAD, "its holder was dispatched by another lead"),
        ([row(dropped=True)], LEAD, "its holder was dropped"),
        ([row(dropped=True, state="unknown")], LEAD, "its holder was dropped"),
        ([row(state="finish_requested")], LEAD, "its holder has finished"),
        ([row(state="verified_exit")], LEAD, "its holder has finished"),
        ([row(state="unknown")], DEFER, "its holder is not verified ready"),
        ([row(), row()], DEFER, "more than one dispatched attempt holds it"),
        ([row(launch_key=None)], DEFER, UNREAD),
        ([row(launch_key=[HANDLE, "pi"])], DEFER, UNREAD),
        ([row(launch_key=[HANDLE])], DEFER, UNREAD),
        ([row(launch_key=[HANDLE, 7, ATTEMPT])], DEFER, UNREAD),
        ([row(members={})], DEFER, UNREAD),
        ([row(native_session_id=None)], DEFER, UNREAD),
        ([row(readiness="pending")], DEFER, UNREAD),
        ([row(attempt=7)], DEFER, UNREAD),
    ],
)
def test_anything_but_one_ready_holder_of_the_same_lead_stays_away_from_a_worker(
    rows: list[JSON], to: str, reason: str
) -> None:
    found = route(snap(*rows), RED)
    assert (found.to, found.reason, found.holder) == (to, reason, None)


def test_an_unreadable_dispatch_store_holds_the_notice_back() -> None:
    found = route(None, RED)
    assert (found.to, found.reason) == (DEFER, "the dispatch store could not be read")


def test_the_count_file_keeps_each_waiting_finding_and_goes_when_none_waits(
    tmp_path: Path,
) -> None:
    path = tmp_path / NAME
    other = replace(RED, number=8)
    ledger = {slot(RED): replace(HELD, runs=2), slot(other): Entry(1)}
    save(path, ledger)
    assert load(path) == (ledger, None)
    assert kept(ledger, [other]) == {slot(other): Entry(1)}
    save(path, {})
    assert not path.exists()
    assert load(path) == ({}, None)


def stored(**changes: object) -> str:
    told = {"message": WRITTEN, "worker": HANDLE, "session": SID}
    found = {"runs": 1, "attempt": ATTEMPT, "nonce": NONCE, "told": told, **changes}
    return json.dumps({"version": 1, "waiting": {"a": found}})


@pytest.mark.parametrize(
    "content",
    [
        "{",
        "[]",
        '{"version": 2, "waiting": {}}',
        '{"version": 1, "waiting": []}',
        '{"version": 1, "waiting": {"a": []}}',
        '{"version": 1, "waiting": {"a": {"runs": 1, "attempt": null, "nonce": null}}}',
        stored(runs="1"),
        stored(runs=-1),
        stored(runs=True),
        stored(attempt=7),
        stored(nonce="short"),
        stored(nonce=7),
        stored(attempt=None),
        stored(nonce=None),
        stored(told=[]),
        stored(told={"message": "--json", "worker": HANDLE, "session": SID}),
        stored(told={"message": WRITTEN, "worker": None, "session": SID}),
        stored(told={"message": WRITTEN, "worker": "--json", "session": SID}),
        stored(told={"message": WRITTEN, "worker": HANDLE, "session": "--json"}),
        stored(told={"message": WRITTEN, "worker": HANDLE, "session": 7}),
        stored(told={"message": WRITTEN, "worker": HANDLE}),
    ],
)
def test_a_count_file_that_cannot_be_read_starts_empty_and_says_so(
    tmp_path: Path, content: str
) -> None:
    path = tmp_path / NAME
    path.write_text(content)
    ledger, problem = load(path)
    assert ledger == {}
    assert problem is not None
    assert problem.startswith(f"{NAME} could not be read and starts empty: ")


def test_a_count_file_that_is_no_file_starts_empty_and_says_so(tmp_path: Path) -> None:
    (tmp_path / NAME).mkdir()
    ledger, problem = load(tmp_path / NAME)
    assert ledger == {}
    assert problem is not None
    assert problem.startswith(f"{NAME} could not be read and starts empty: ")


def test_a_notice_goes_to_the_exact_session_of_a_holder_seen_alive() -> None:
    field = Field()
    step, ledger = run(field)
    assert step == Step(WORKER, "", HANDLE, KEY)
    line = "- o/n#7 has failed checks: https://github.com/o/n/pull/7"
    assert text(RED) == f"From the clock, about pull requests:\n{line}"
    assert (KEY, key(NONCE)) == (f"slimemold-poll-{NONCE}", KEY)
    assert field.sends == [(SID, text(RED), KEY)]
    assert field.probes == [
        ("hooklinesinker", "sessions", "--json"),
        ("bellhop", "agents", "--read-only", "--json"),
        ("bellhop", "sessions", "--read-only", "--session", SID, "--json"),
    ]
    assert field.kept == [{slot(RED): KEYED}]
    assert ledger == {slot(RED): KEYED}


def test_the_key_is_saved_before_the_send_and_used_again_for_the_same_attempt() -> None:
    field = Field(reply=ServiceError("bellhop send timed out; outcome unknown"))
    order: list[int] = []
    field.on_send = lambda: order.append(len(field.kept))
    step, ledger = run(field)
    assert order == [1]
    assert ledger == {slot(RED): replace(KEYED, runs=1)}
    field.reply = ok(message=message("sent"))
    step, ledger = run(field, ledger)
    assert step == Step(WORKER, "", HANDLE, KEY)
    assert [sent[2] for sent in field.sends] == [KEY, KEY]


def test_another_attempt_holding_the_pull_request_gets_a_key_of_its_own() -> None:
    old = "12" * 16
    field = Field()
    step, ledger = run(field, {slot(RED): Entry(1, "34" * 16, old)})
    assert step == Step(WORKER, "", HANDLE, KEY)
    assert field.sends == [(SID, text(RED), KEY)]
    assert ledger == {slot(RED): Entry(0, ATTEMPT, NONCE)}


def test_a_key_that_cannot_be_saved_gives_the_notice_to_the_lead_unsent() -> None:
    field = Field(unwritable=OSError("read-only"))
    step, ledger = run(field)
    assert step == Step(LEAD, "the count file could not be written: read-only", HANDLE)
    assert field.sends == []
    assert ledger == {slot(RED): Entry(RUNS)}


def test_a_pause_or_the_end_of_the_time_just_before_the_send_holds_it_uncounted() -> None:
    field = Field()
    field.on_probe = lambda: setattr(field, "stop", "paused")
    step, ledger = run(field)
    assert (step, ledger) == (Step(SKIP, "paused", HANDLE), {})
    assert (field.sends, field.kept) == ([], [])


GONE = "a pinned process of its holder has exited"
BORN = int(START.timestamp())
CODEX = row(
    launch_key=[HANDLE, "codex", ATTEMPT[:8]],
    members={
        "codex-server": {
            "member_id": "cd" * 16,
            "owner": {"pid": 100, "started_at": BORN},
            "child": {"pid": 101, "started_at": BORN},
        },
        "codex-terminal": {
            "member_id": "ce" * 16,
            "owner": {"pid": 110, "started_at": BORN},
            "child": {"pid": 111, "started_at": BORN},
        },
    },
)
PARENTS = {100: 1, 101: 100, 110: 1, 111: 110}
CLAUDE = row(
    launch_key=[HANDLE, "claude", ATTEMPT],
    members={
        "claude": {
            "member_id": "cd" * 16,
            "owner": {"pid": 100, "started_at": BORN},
            "child": {"pid": 101, "started_at": BORN},
        }
    },
)


def test_a_claude_holder_is_left_to_its_lead_because_its_harness_names_no_session() -> None:
    field = Field(snapshot=snap(CLAUDE))
    step, ledger = run(field)
    reason = "its holder's harness cannot be written to by session"
    assert (step, ledger) == (Step(LEAD, reason), {slot(RED): Entry(RUNS)})
    assert (field.sends, field.probes) == ([], [])
    for unready in (row(state="unknown"), row(members={})):
        early = {**unready, "launch_key": CLAUDE["launch_key"]}
        assert route(snap(early), RED) == Route(LEAD, reason)
    held = Field(snapshot=snap(CLAUDE))
    step, ledger = run(held, {slot(RED): HELD})
    assert (step, ledger) == (Step(LEAD, reason, HANDLE), {slot(RED): replace(HELD, runs=RUNS)})
    assert (held.asked, held.sends) == ([], [])


def test_a_holder_whose_pinned_process_is_gone_hands_the_notice_to_the_lead() -> None:
    for table in ({}, {100: Process(1, START.replace(year=2027), "pi")}):
        field = Field(table=table)
        step, ledger = run(field)
        assert step == Step(LEAD, GONE, HANDLE)
        assert (field.sends, ledger) == ([], {slot(RED): Entry(RUNS)})
    table = {pid: Process(parent, START, "codex") for pid, parent in PARENTS.items() if pid != 101}
    field = Field(snapshot=snap(CODEX), table=table)
    assert run(field)[0] == Step(LEAD, GONE, HANDLE)
    assert field.sends == []


def test_a_holder_whose_child_changed_parent_is_not_written_to() -> None:
    table = {pid: Process(parent, START, "codex") for pid, parent in {**PARENTS, 111: 1}.items()}
    field = Field(snapshot=snap(CODEX), table=table)
    step, ledger = run(field)
    assert step == Step(DEFER, "a pinned process changed parent", HANDLE)
    assert (field.sends, ledger) == ([], {slot(RED): Entry(1)})


def unsure(reason: str, **changes: object) -> None:
    field = replace(Field(), **changes)  # type: ignore[arg-type]
    step, ledger = run(field)
    assert step == Step(DEFER, reason, HANDLE)
    assert (field.sends, field.kept, ledger) == ([], [], {slot(RED): Entry(1)})


def test_a_holder_callboard_does_not_route_to_its_session_is_not_written_to() -> None:
    unsure("Callboard has no store", routes=None)
    for routes in ({}, {HANDLE: "other"}, {"spore-x": SID}):
        unsure("its handle does not route to its session on Callboard", routes=routes)
    unsure("its session has more than one Callboard handle", routes={HANDLE: SID, "twin": SID})


def test_a_holder_its_harness_or_bellhop_does_not_show_as_expected_is_not_written_to() -> None:
    base = Field()
    unsure("its session is not reported by its harness", native=[])
    unsure("a named Bellhop agent overlaps its handle or session", agents=[{"agent": HANDLE}])
    unsure("a named Bellhop agent overlaps its handle or session", agents=[{"agent": SID}])
    unsure("Bellhop does not list its session exactly once", sessions=[])
    unsure("Bellhop does not list its session exactly once", sessions=base.sessions * 2)
    for change in ({"harness": "claude"}, {"agent": "lead"}):
        unsure(
            "its session has a different Bellhop route", sessions=[{**base.sessions[0], **change}]
        )
    for fault in ({"reachable": False}, {"route": "claude-relay"}):
        unsure(
            "its session is not reachable over its own transport",
            sessions=[{**base.sessions[0], **fault}],
        )


def test_a_holder_reported_under_another_process_is_not_written_to() -> None:
    base = Field()
    moved = {**base.native[0], "process": {"pid": 100, "startedAt": "2027-01-01T00:00:00+00:00"}}
    unsure(
        "its holder could not be checked: native session reports a different process generation",
        native=[moved],
    )


def test_a_store_that_changed_before_the_check_ended_holds_the_notice_back() -> None:
    unsure(MOVED, version=snap(revision=4)["version"])
    unsure(MOVED, version=None)
    unsure(MOVED, same=False)
    for name, value in (("version", snap(revision=4)["version"]), ("same", False)):
        field = Field()
        field.on_probe = lambda field=field, name=name, value=value: setattr(field, name, value)
        assert run(field)[0] == Step(DEFER, MOVED, HANDLE)
        assert field.sends == []


@pytest.mark.parametrize(
    "broken",
    [
        subprocess.CalledProcessError(1, "bellhop"),
        subprocess.TimeoutExpired("bellhop", 5),
        json.JSONDecodeError("bad", "", 0),
        OSError("gone"),
        TypeError("bad shape"),
        KeyError("remoteHost"),
    ],
)
def test_a_check_that_fails_holds_the_notice_back(broken: Exception) -> None:
    for change in ({"broken": broken}, {"lost_roster": broken}, {"lost_table": broken}):
        unsure(f"its holder could not be checked: {broken}", **change)


def refused(code: str, **more: object) -> ServiceError:
    payload = {"status": "error", "error": {"code": code, "candidates": []}, **more}
    return ServiceError(f"bellhop send: {code}", payload)


WAITS = f"stored as {WRITTEN}, not pushed yet"
ELSEWHERE = f"{WRITTEN} is stored for another target or key"


@pytest.mark.parametrize(
    ("reply", "expected", "entry"),
    [
        (ok(message=message("confirmed")), Step(WORKER, "", HANDLE, KEY), KEYED),
        (ok(message=message("pending")), Step(WAIT, WAITS, HANDLE), HELD),
        (ok(message=message("sending")), Step(WAIT, WAITS, HANDLE), HELD),
        (
            ok(message=message("failed", detail="session gone")),
            Step(LEAD, f"{WRITTEN} is failed: session gone", HANDLE),
            replace(KEYED, runs=RUNS),
        ),
        (
            ok(message=message("sent", detail="outcome unknown")),
            Step(LEAD, f"{WRITTEN} is sent: outcome unknown", HANDLE),
            replace(KEYED, runs=RUNS),
        ),
        (
            refused("push_rejected", message=message("failed")),
            Step(LEAD, f"{WRITTEN} is failed: no detail", HANDLE),
            replace(KEYED, runs=RUNS),
        ),
        (
            ok(message=message("sent", target={"kind": "session", "session_id": "other"})),
            Step(LEAD, ELSEWHERE, HANDLE),
            replace(KEYED, runs=RUNS),
        ),
        (
            ok(message=message("sent", target={"kind": "agent", "session_id": SID})),
            Step(LEAD, ELSEWHERE, HANDLE),
            replace(KEYED, runs=RUNS),
        ),
        (
            ok(message=message("sent", key="slimemold-poll-other")),
            Step(LEAD, ELSEWHERE, HANDLE),
            replace(KEYED, runs=RUNS),
        ),
        (
            refused("usage"),
            Step(LEAD, "Bellhop cannot send to one session: bellhop send: usage", HANDLE),
            replace(KEYED, runs=RUNS),
        ),
        (
            refused("target_not_found"),
            Step(DEFER, "Bellhop did not take it: bellhop send: target_not_found", HANDLE),
            replace(KEYED, runs=1),
        ),
        (
            ServiceError("bellhop send timed out; outcome unknown"),
            Step(DEFER, "Bellhop did not take it: bellhop send timed out; outcome unknown", HANDLE),
            replace(KEYED, runs=1),
        ),
        (
            OSError("no bellhop"),
            Step(DEFER, "Bellhop did not answer: no bellhop", HANDLE),
            replace(KEYED, runs=1),
        ),
        (
            ok(message=None),
            Step(DEFER, "Bellhop's answer could not be read: invalid Bellhop message", HANDLE),
            replace(KEYED, runs=1),
        ),
        (
            ok(message=message("sent", id="--json")),
            Step(
                DEFER, "Bellhop's answer could not be read: Bellhop message without an id", HANDLE
            ),
            replace(KEYED, runs=1),
        ),
    ],
)
def test_bellhops_answer_decides_what_becomes_of_the_notice(
    reply: JSON | Exception, expected: Step, entry: Entry
) -> None:
    field = Field(reply=reply)
    step, ledger = run(field)
    assert (step, ledger) == (expected, {slot(RED): entry})
    assert len(field.sends) == 1


def test_a_holder_that_ends_while_it_is_told_is_also_told_to_the_lead() -> None:
    field = Field()
    field.on_send = field.table.clear
    step, ledger = run(field)
    assert step == Step(LEAD, "its holder ended while it was told", HANDLE)
    assert ledger == {slot(RED): replace(KEYED, runs=RUNS)}
    field = Field()
    field.on_send = lambda: setattr(field, "lost_table", OSError("ps"))
    assert run(field)[0] == Step(WORKER, "", HANDLE, KEY)


@pytest.mark.parametrize(
    ("receipt", "expected", "entry"),
    [
        (ok(messages=[message("sent")]), Step(WORKER, "", HANDLE, KEY), HELD),
        (ok(messages=[message("pending")]), Step(WAIT, WAITS, HANDLE), HELD),
        (
            ok(messages=[message("failed", detail="expired")]),
            Step(LEAD, f"{WRITTEN} is failed: expired", HANDLE),
            replace(HELD, runs=RUNS),
        ),
        (
            ok(messages=[message("sent", target={"kind": "agent", "session_id": SID})]),
            Step(LEAD, ELSEWHERE, HANDLE),
            replace(HELD, runs=RUNS),
        ),
        (
            ok(messages=[message("sent", key="slimemold-poll-other")]),
            Step(LEAD, ELSEWHERE, HANDLE),
            replace(HELD, runs=RUNS),
        ),
        (
            ok(messages=[message("sent", id="bh_ffffffffffff")]),
            Step(LEAD, f"Bellhop no longer knows {WRITTEN}", HANDLE),
            replace(HELD, runs=RUNS),
        ),
        (
            ok(messages=[]),
            Step(LEAD, f"Bellhop no longer knows {WRITTEN}", HANDLE),
            replace(HELD, runs=RUNS),
        ),
        (
            ServiceError("bellhop status: failed"),
            Step(
                DEFER,
                f"the receipt of {WRITTEN} could not be read: bellhop status: failed",
                HANDLE,
            ),
            replace(HELD, runs=1),
        ),
    ],
)
def test_a_message_bellhop_already_took_is_settled_by_its_receipt_and_never_sent_again(
    receipt: JSON | Exception, expected: Step, entry: Entry
) -> None:
    field = Field(receipt=receipt)
    step, ledger = run(field, {slot(RED): HELD})
    assert (step, ledger) == (expected, {slot(RED): entry})
    assert (field.asked, field.sends, field.probes) == ([WRITTEN], [], [])


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"snapshot": snap(row(dropped=True))}, "its holder was dropped"),
        ({"snapshot": snap(row(state="finish_requested"))}, "its holder has finished"),
        ({"snapshot": snap()}, UNHELD),
        ({"snapshot": snap(row(attempt="12" * 16))}, "another attempt holds it now"),
        ({"table": {}}, GONE),
    ],
)
def test_a_held_message_whose_holder_ended_goes_to_the_lead_whatever_bellhop_says(
    change: dict[str, object], reason: str
) -> None:
    field = replace(Field(), **change)  # type: ignore[arg-type]
    step, ledger = run(field, {slot(RED): HELD})
    assert (step, ledger) == (Step(LEAD, reason, HANDLE), {slot(RED): replace(HELD, runs=RUNS)})
    assert (field.asked, field.sends) == ([], [])


def test_a_held_message_is_still_settled_when_the_processes_cannot_be_listed() -> None:
    field = Field(lost_table=OSError("ps"))
    assert run(field, {slot(RED): HELD})[0] == Step(WORKER, "", HANDLE, KEY)


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        (None, "the dispatch store could not be read"),
        (snap(row(), row(attempt="12" * 16)), "more than one dispatched attempt holds it"),
        (snap(row(state="unknown")), "its holder is not verified ready"),
    ],
)
def test_a_held_message_whose_holder_cannot_be_named_counts_as_a_doubt(
    snapshot: Snapshot | None, reason: str
) -> None:
    field = Field(snapshot=snapshot)
    step, ledger = run(field, {slot(RED): HELD})
    assert (step, ledger) == (Step(DEFER, reason, HANDLE), {slot(RED): replace(HELD, runs=1)})
    assert field.asked == []


def test_a_held_message_is_not_settled_for_a_holder_under_another_handle_or_session() -> None:
    other = "12345678-1234-1234-1234-123456789abc"
    for receipt in (replace(TOLD, worker="spore-other"), replace(TOLD, session=other)):
        field = Field()
        step, _ = run(field, {slot(RED): replace(HELD, told=receipt)})
        assert step == Step(LEAD, "another attempt holds it now", receipt.worker)
        assert field.asked == []


def test_a_send_that_finds_its_key_taken_by_another_message_goes_to_the_lead() -> None:
    taken = f"key '{KEY}' is already stored for {WRITTEN} with another target or text"
    replies = (
        {**ok(message=message("sent")), "warnings": [taken]},
        refused("push_rejected", message=message("failed"), warnings=[taken]),
    )
    for reply in replies:
        field = Field(reply=reply)
        step, ledger = run(field)
        assert step == Step(LEAD, "Bellhop holds another message under its key", HANDLE)
        assert ledger == {slot(RED): replace(KEYED, runs=RUNS)}
    field = Field(reply={**ok(message=message("sent")), "warnings": ["hooklinesinker is slow", 7]})
    assert run(field)[0] == Step(WORKER, "", HANDLE, KEY)


def test_a_doubt_is_forgotten_once_bellhop_holds_the_message_or_another_attempt_takes_over() -> (
    None
):
    field = Field(reply=ok(message=message("pending")))
    step, ledger = run(field, {slot(RED): Entry(2)})
    assert (step.to, ledger) == (WAIT, {slot(RED): HELD})
    field = Field(routes={})
    step, ledger = run(field, {slot(RED): Entry(2, "34" * 16, "12" * 16)})
    assert (step.to, ledger) == (DEFER, {slot(RED): Entry(1)})
    field = Field(reply=ServiceError("bellhop send timed out; outcome unknown"))
    step, ledger = run(field, {slot(RED): Entry(2, "34" * 16, "12" * 16)})
    assert (step.to, ledger) == (DEFER, {slot(RED): replace(KEYED, runs=1)})


def test_a_message_bellhop_holds_waits_without_counting_while_doubts_count_to_three() -> None:
    field = Field(receipt=ok(messages=[message("pending")]))
    ledger: Ledger = {slot(RED): HELD}
    for _ in range(5):
        step, ledger = run(field, ledger)
        assert (step.to, ledger) == (WAIT, {slot(RED): HELD})
    field = Field(routes={})
    ledger = {}
    for runs in (1, 2):
        step, ledger = run(field, ledger)
        assert (step.to, ledger) == (DEFER, {slot(RED): Entry(runs)})
    step, ledger = run(field, ledger)
    left = "its handle does not route to its session on Callboard"
    assert (step, ledger) == (Step(LEAD, left, HANDLE), {slot(RED): Entry(RUNS)})


def test_a_notice_given_up_on_stays_with_the_lead() -> None:
    field = Field()
    step, ledger = run(field, {slot(RED): Entry(RUNS)})
    assert (step, ledger) == (Step(LEAD, GIVEN_UP), {slot(RED): Entry(RUNS)})
    assert (field.sends, field.probes, field.asked) == ([], [], [])


def test_a_pull_request_nobody_holds_leaves_no_count_and_an_ended_holder_is_remembered() -> None:
    field = Field(snapshot=snap())
    assert run(field) == (Step(LEAD, UNHELD), {})
    field = Field(snapshot=snap(row(dropped=True)))
    step, ledger = run(field)
    assert (step, ledger) == (Step(LEAD, "its holder was dropped"), {slot(RED): Entry(RUNS)})
    assert run(field, ledger) == (Step(LEAD, GIVEN_UP), ledger)


def test_an_ended_attempt_that_kept_its_claim_does_not_stand_in_its_successors_way() -> None:
    old = "12" * 16
    for gone in (row(attempt=old, dropped=True), row(attempt=old, state="verified_exit")):
        found = route(snap(gone, row()), RED)
        assert found.holder is not None
        assert (found.to, found.holder.attempt) == (WORKER, ATTEMPT)
    both = snap(row(attempt=old, dropped=True), row(state="finish_requested"))
    assert route(both, RED) == Route(LEAD, "its holder has finished")


def ready(worker: Worker) -> None:
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"


def claimed(worker: Worker) -> None:
    with transaction(worker.directory, initialize=False) as db:
        db.execute(PULLS)
        db.execute(
            "INSERT INTO attempt_pulls(repo, number, attempt_id) VALUES(?,?,?)",
            ("o/n", 7, worker.attempt),
        )


def around(worker: Worker) -> Field:
    field = Field(
        snapshot=read_snapshot(worker.directory),
        routes={"worker": worker.sid},
        table=worker.table,
        native=[worker.report],
        sessions=worker.routes,
        reply=ok(message=message("sent", target={"kind": "session", "session_id": worker.sid})),
    )
    assert field.snapshot is not None
    field.version = field.snapshot["version"]
    return field


def test_a_real_ready_pi_or_codex_worker_is_told_at_its_own_session(worker: Worker) -> None:
    ready(worker)
    claimed(worker)
    field = around(worker)
    step, ledger = run(field)
    if worker.harness == "claude":
        pytest.skip("a Claude worker is left to its lead")
    assert step == Step(WORKER, "", "worker", KEY)
    assert field.sends == [(worker.sid, text(RED), KEY)]
    assert ledger == {slot(RED): Entry(0, worker.attempt, NONCE)}


def test_a_real_ready_claude_worker_is_left_to_its_lead(worker: Worker) -> None:
    if worker.harness != "claude":
        pytest.skip("Pi and Codex workers are told themselves")
    ready(worker)
    claimed(worker)
    field = around(worker)
    reason = "its holder's harness cannot be written to by session"
    assert run(field) == (Step(LEAD, reason), {slot(RED): Entry(RUNS)})
    assert field.sends == []


def test_a_real_worker_that_finished_leaves_its_pull_request_to_the_lead(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    finish_worker(worker, monkeypatch)
    claimed(worker)
    field = around(worker)
    assert run(field) == (Step(LEAD, "its holder has finished"), {slot(RED): Entry(RUNS)})
    assert field.sends == []


def test_a_check_runs_its_command_in_the_given_environment_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OUTSIDE", "leaked")
    names = "('SEEN', 'OUTSIDE')"
    show = f"import json, os; print(json.dumps({{'seen': [os.environ.get(n) for n in {names}]}}))"
    assert probe({"SEEN": "yes"})((sys.executable, "-c", show)) == {"seen": ["yes", None]}
    with pytest.raises(TypeError, match="returned an invalid response"):
        probe({})((sys.executable, "-c", "print('[]')"))
    with pytest.raises(subprocess.CalledProcessError):
        probe({})((sys.executable, "-c", "print('{}'); raise SystemExit(3)"))


def test_waiting_notice_routes_to_successor_or_its_lead_after_transfer() -> None:
    old = "12" * 16
    old_nonce = "ab" * 16
    old_row = row(attempt=old, pulls=[], dropped=True)
    new_row = row(attempt=ATTEMPT, pulls=[{"repo": "o/n", "number": 7}])
    waiting = {slot(RED): Entry(1, old, old_nonce)}

    field = Field(snapshot=snap(old_row, new_row))
    step, ledger = run(field, waiting)
    assert step == Step(WORKER, "", HANDLE, KEY)
    assert field.sends == [(SID, text(RED), KEY)]
    assert ledger == {slot(RED): Entry(0, ATTEMPT, NONCE)}

    claude_row = {**CLAUDE, "attempt": ATTEMPT, "pulls": [{"repo": "o/n", "number": 7}]}
    unaddressable = Field(snapshot=snap(old_row, claude_row))
    step, ledger = run(unaddressable, waiting)
    assert step == Step(LEAD, "its holder's harness cannot be written to by session")
    assert unaddressable.sends == []
    assert ledger == {slot(RED): Entry(RUNS, old, old_nonce)}


def test_posted_notice_for_prior_or_current_holder_is_never_resent_after_transfer() -> None:
    old = "12" * 16
    old_row = row(attempt=old, pulls=[], dropped=True)
    new_row = row(attempt=ATTEMPT, pulls=[{"repo": "o/n", "number": 7}])

    old_posted = Field(snapshot=snap(old_row, new_row))
    step, _ = run(old_posted, {slot(RED): Entry(0, old, NONCE, Told(WRITTEN, "spore-old", SID))})
    assert step == Step(LEAD, "another attempt holds it now", "spore-old")
    assert (old_posted.asked, old_posted.sends) == ([], [])

    new_posted = Field(snapshot=snap(old_row, new_row), receipt=ok(messages=[message("pending")]))
    step, _ = run(new_posted, {slot(RED): HELD})
    assert step.to == WAIT
    assert (new_posted.asked, new_posted.sends) == ([WRITTEN], [])
