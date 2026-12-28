from functools import partial

import pytest

from fixtures.origin_seed import PROCESS, SESSION
from slimemold.scheduler.clock_io import JSON
from slimemold.spores.attempt_origin import OriginStart
from slimemold.spores.attempt_receipt import (
    Exchange,
    Failure,
    JoinMismatch,
    Pin,
    accept_receipt,
    joined,
    key_for,
)

ATTEMPT = "0123456789abcdef0123456789abcdef"
HANDLE = f"spore-{ATTEMPT}"
ORIGIN = OriginStart(
    ATTEMPT, (HANDLE, "antigravity", ATTEMPT), 1_900_000_000, process=PROCESS, session=SESSION
)
FIRST = Exchange("fedcba9876543210fedcba9876543210")
MID = "bh_0123456789ab"
OTHER = "5e0691be-5180-4235-ad21-9dc4841c680f"
STAMP = "2027-01-15T08:00:00"
OK: JSON = {"schema_version": 1, "status": "ok", "warnings": []}

accept = partial(accept_receipt, ORIGIN, PROCESS)


def target() -> JSON:
    return {
        "kind": "session",
        "session_id": SESSION,
        "harness": "antigravity",
        "agent": None,
        "process_generation": {"pid": PROCESS.pid, "started_at": STAMP + "Z"},
    }


def msg(state: str) -> JSON:
    return {"id": MID, "key": key_for(ORIGIN, FIRST), "state": state, "target": target()}


def board(session: str | None = SESSION) -> JSON:
    return OK | {"participants": [{"handle": HANDLE, "route": session, "kind": "agent"}]}


@pytest.mark.parametrize("mode", ["null", "omitted", "malformed"])
def test_legacy_post_push_row_cannot_gain_credit(mode: str) -> None:
    unpinned = target()
    if mode == "omitted":
        del unpinned["process_generation"]
    else:
        unpinned["process_generation"] = (
            None if mode == "null" else {"pid": True, "started_at": STAMP}
        )
    legacy = accept(FIRST, OK | {"message": msg("sent") | {"target": unpinned}})
    assert (legacy.message_id, legacy.pin, legacy.delivered) == (MID, Pin.MISSING, False)
    assert accept(legacy, OK | {"messages": [msg("confirmed")]}) == legacy


def test_pending_null_can_observe_pre_push_pin() -> None:
    unpinned = target() | {"process_generation": None}
    pending = accept(FIRST, OK | {"message": msg("pending") | {"target": unpinned}})
    assert (pending.message_id, pending.pin) == (MID, Pin.UNKNOWN)
    pinned = accept(pending, OK | {"messages": [msg("sent")]})
    assert (pinned.message_id, pinned.pin, pinned.delivered) == (MID, Pin.PRESENT, False)
    assert accept(pinned, OK | {"messages": [msg("confirmed")]}).delivered


@pytest.mark.parametrize(
    "mode", ["legacy-pending", "sending-null", "retry-lost-pin", "retry-kept-pin"]
)
def test_only_known_pre_push_pin_can_confirm(mode: str) -> None:
    first_target = target()
    if mode == "legacy-pending":
        del first_target["process_generation"]
    if mode == "sending-null":
        first_target["process_generation"] = None
    state = "pending" if mode == "legacy-pending" else "sending"
    exchange = accept(FIRST, OK | {"message": msg(state) | {"target": first_target}})
    if mode.startswith("retry-"):
        again = target() | ({"process_generation": None} if mode == "retry-lost-pin" else {})
        exchange = accept(exchange, OK | {"messages": [msg("pending") | {"target": again}]})
        assert (exchange.message_id, exchange.failure) == (MID, None)
    confirmed = accept(exchange, OK | {"messages": [msg("confirmed")]})
    expected = (True, Pin.PRESENT) if mode == "retry-kept-pin" else (False, Pin.MISSING)
    assert (confirmed.delivered, confirmed.pin) == expected


@pytest.mark.parametrize("phase", ["send", "status"])
@pytest.mark.parametrize(
    ("suffix", "pid", "delivered", "failure"),
    [
        ("Z", PROCESS.pid, True, None),
        (".000000000000000Z", PROCESS.pid, True, None),
        (".000+00:00", PROCESS.pid, True, None),
        (".000000000000001Z", PROCESS.pid, False, Failure.GENERATION),
        ("Z", PROCESS.pid + 1, False, Failure.GENERATION),
        ("+01:00", PROCESS.pid, False, None),
    ],
)
def test_exact_generation(
    phase: str, suffix: str, pid: int, delivered: bool, failure: Failure | None
) -> None:
    observed = target() | {"process_generation": {"pid": pid, "started_at": STAMP + suffix}}
    confirmed = msg("confirmed") | {"target": observed}
    if phase == "status":
        sent = accept(FIRST, OK | {"message": msg("pending")})
        result = accept(sent, OK | {"messages": [confirmed]})
    else:
        result = accept(FIRST, OK | {"message": confirmed})
    assert (result.delivered, result.failure) == (delivered, failure)


@pytest.mark.parametrize(
    ("change", "failure"),
    [
        ({"id": "bh_ffffffffffff"}, Failure.ID),
        ({"key": "wrong"}, Failure.TARGET),
        ({"state": "failed"}, Failure.DELIVERY),
        ({"target": {"session_id": OTHER}}, Failure.TARGET),
        ({"target": {"harness": "pi"}}, Failure.TARGET),
        ({"target": {"kind": "agent"}}, Failure.TARGET),
        ({"target": {"agent": "named-agent"}}, Failure.TARGET),
        (
            {
                "target": {
                    "process_generation": {"pid": PROCESS.pid, "started_at": "2027-01-15T08:00:01Z"}
                }
            },
            Failure.GENERATION,
        ),
    ],
)
def test_explicit_mismatch_keeps_first_id(change: JSON, failure: Failure) -> None:
    sent = accept(FIRST, OK | {"message": msg("sent")})
    if "target" in change:
        change = {"target": target() | change["target"]}
    failed = accept(sent, OK | {"messages": [msg("sent") | change]})
    assert (failed.failure, failed.message_id, failed.delivered) == (failure, MID, False)


def test_warning_and_wrong_envelopes_do_not_prove_delivery() -> None:
    confirmed = msg("confirmed")
    warned = OK | {"warnings": ["incomplete evidence"]}
    for wire in (
        OK | {"messages": [confirmed]},
        warned | {"message": confirmed},
        OK | {"message": confirmed | {"id": "x"}},
    ):
        assert accept(FIRST, wire) == FIRST
    sent = accept(FIRST, OK | {"message": msg("sent")})
    for wire in (
        OK | {"message": confirmed},
        warned | {"messages": [confirmed]},
        OK | {"messages": []},
        OK | {"messages": [confirmed, confirmed]},
        OK | {"messages": {}},
    ):
        assert accept(sent, wire) == sent


@pytest.mark.parametrize("field", ["key", "harness"])
@pytest.mark.parametrize("phase", ["send", "status"])
def test_receipt_requires_complete_target(field: str, phase: str) -> None:
    confirmed = msg("confirmed")
    del (confirmed if field == "key" else confirmed["target"])[field]
    before = accept(FIRST, OK | {"message": msg("sent")}) if phase == "status" else FIRST
    wire = {"messages": [confirmed]} if phase == "status" else {"message": confirmed}
    assert accept(before, OK | wire) == before


def test_typed_push_rejection() -> None:
    failed = accept(
        FIRST,
        {
            "schema_version": 1,
            "status": "error",
            "exit_code": 1,
            "error": {"code": "push_rejected"},
            "message": msg("failed"),
        },
    )
    assert (failed.failure, failed.message_id) == (Failure.DELIVERY, MID)


@pytest.mark.parametrize("mode", ["other-root", "duplicate-handle", "duplicate-route", "human"])
def test_conflicting_join_is_a_mismatch(mode: str) -> None:
    report = board(OTHER if mode == "other-root" else SESSION)
    person = report["participants"][0]
    if mode == "duplicate-handle":
        report["participants"].append(person | {"route": OTHER})
    if mode == "duplicate-route":
        report["participants"].append(person | {"handle": "other"})
    if mode == "human":
        person["kind"] = "human"
    with pytest.raises(JoinMismatch):
        joined(ORIGIN, report)


def test_origin_alone_is_not_join() -> None:
    reports: tuple[JSON | None, ...] = (None, {}, board(None), OK | {"participants": []})
    for report in reports:
        assert not joined(ORIGIN, report)
    assert joined(ORIGIN, board())
