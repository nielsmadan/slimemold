import json
from pathlib import Path

import pytest

from slimemold.fleet_cycle.cycle_request import LIMIT, Request, parsed, refusal

ID = "ab" * 16
NOW = 1_800_000_000
WRITTEN = Path(__file__).parents[2] / "watchdog/tests/fixtures/shutdown_marker.json"


def marker(**changes: object) -> bytes:
    document = {"by": "admin", "at": NOW - 60, "reason": None, "request": "shutdown", "id": ID}
    return json.dumps({**document, **changes}).encode()


def test_a_marker_that_asks_for_a_shutdown_is_a_request_whatever_else_it_holds() -> None:
    assert parsed(marker(), True) == Request(ID, NOW - 60)
    assert parsed(marker(until="boot", later="field"), True) == Request(ID, NOW - 60)


def test_the_marker_slimemold_fleet_writes_is_a_request() -> None:
    raw = WRITTEN.read_bytes()
    assert parsed(raw, len(raw) <= LIMIT) == Request("5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f", NOW)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"held",
        b"\xff\xfe",
        b"[]",
        b'"shutdown"',
        json.dumps({"by": "admin", "at": NOW, "reason": "deploy"}).encode(),
        b"[" * 100_000,
    ],
)
def test_a_marker_that_mentions_no_request_is_a_plain_pause(raw: bytes) -> None:
    assert parsed(raw, True) is None
    assert parsed(raw, False) is None


@pytest.mark.parametrize(
    ("raw", "whole"),
    [
        (marker()[:-1] + b",}", True),
        (b"\xef\xbb\xbf" + marker(), True),
        (b"[" + marker() + b"]", True),
        (marker(), False),
    ],
)
def test_a_marker_that_mentions_a_request_but_cannot_be_read_as_one_says_so(
    raw: bytes, whole: bool
) -> None:
    with pytest.raises(ValueError, match=f"one JSON object of at most {LIMIT} bytes"):
        parsed(raw, whole)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"request": "start"}, "unknown request 'start'"),
        ({"request": None}, "unknown request 'None'"),
        ({"id": "AB" * 16}, "id must be 32 lowercase hexadecimal digits"),
        ({"id": "ab" * 15}, "id must be 32 lowercase hexadecimal digits"),
        ({"id": 7}, "id must be 32 lowercase hexadecimal digits"),
        ({"at": "soon"}, "at must be a time in whole seconds"),
        ({"at": True}, "at must be a time in whole seconds"),
        ({"at": 1.5}, "at must be a time in whole seconds"),
        ({"at": -1}, "at must be a time in whole seconds"),
    ],
)
def test_a_request_that_is_not_well_formed_is_refused_with_the_field_at_fault(
    changes: dict[str, object], reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        parsed(marker(**changes), True)


def test_a_request_without_an_id_or_a_time_is_refused() -> None:
    whole = json.loads(marker())
    for missing, reason in [("id", "id must be"), ("at", "at must be")]:
        raw = json.dumps({k: v for k, v in whole.items() if k != missing}).encode()
        with pytest.raises(ValueError, match=reason):
            parsed(raw, True)


def test_a_request_counts_from_its_marker_for_as_long_as_a_notice_is_valid() -> None:
    assert refusal(Request(ID, NOW), NOW) is None
    assert refusal(Request(ID, NOW - 12 * 60 * 60 + 1), NOW) is None
    assert refusal(Request(ID, NOW - 12 * 60 * 60), NOW) == (
        "the marker is older than a shutdown notice stays valid"
    )
    assert refusal(Request(ID, NOW + 1), NOW) == "the marker is dated in the future"
