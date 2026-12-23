import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from slimemold.usage_fixture import BUDGET, Binding, Scope, read, refresh

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "usage_daily.json").read_text())
NOW = datetime(2026, 3, 30, 12, tzinfo=UTC)
CANARY = "SYNTHETIC_PRODUCER_CANARY"


def inputs(case: dict[str, Any]) -> tuple[Scope, tuple[Binding, ...]]:
    bindings = tuple(Binding(**b) for b in case["bindings"])
    return Scope(
        1,
        "eligible",
        frozenset(c["harness"] for c in case["document"]["coverage"]),
        frozenset(b.agent for b in bindings),
        frozenset(b.project for b in bindings),
        frozenset(case["approved_models"]),
    ), bindings


def reader_for(document: Any, calls: list[tuple[str, int, float]]) -> Any:
    def reader(day: str, budget: int, deadline: float) -> bytes:
        calls.append((day, budget, deadline))
        return json.dumps(document).encode()

    return reader


@pytest.mark.parametrize("name", FIXTURES)
def test_producer_cases(tmp_path: Path, name: str) -> None:
    case = FIXTURES[name]
    scope, bindings = inputs(case)
    calls: list[tuple[str, int, float]] = []
    path = tmp_path / "snapshot.json"
    report = refresh(path, scope, NOW, reader_for(case["document"], calls), bindings)
    assert report["rows"] == case["expected"]["rows"]
    assert [c["harness"] for c in report["coverage"] if not c["complete"]] == case["expected"][
        "incomplete_harnesses"
    ]
    assert calls == [("2026-03-29", BUDGET, 5.0)]
    assert read(path, scope, NOW) == report
    assert CANARY not in path.read_text()
    assert CANARY not in json.dumps(report)


def test_daylight_saving_boundary(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    berlin = ZoneInfo("Europe/Berlin")
    start = datetime(2026, 3, 29, tzinfo=berlin).astimezone(UTC)
    end = datetime(2026, 3, 30, tzinfo=berlin).astimezone(UTC)
    assert end - start == timedelta(hours=23)
    calls: list[tuple[str, int, float]] = []
    report = refresh(tmp_path / "s", scope, NOW, reader_for(case["document"], calls), bindings)
    assert report["rows"][1]["output"] == 7
    assert calls[0][0] == "2026-03-29"


def forbidden(*args: object) -> bytes:
    raise AssertionError("reader must not run")


def test_denial_and_changed_scope(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    assert refresh(path, replace(scope, state="paused"), NOW, forbidden, bindings)["warnings"] == [
        "snapshot_paused"
    ]
    assert not path.exists()
    report = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    assert report["rows"]
    for changed in (
        replace(scope, state="paused"),
        replace(scope, state="refused"),
        replace(scope, identity=2),
    ):
        result = read(path, changed, NOW)
        assert result["rows"] == []
        assert result["warnings"] in (["snapshot_paused"], ["snapshot_refused"])
    assert refresh(path, replace(scope, state="refused"), NOW, forbidden, bindings)["warnings"] == [
        "snapshot_refused"
    ]


@pytest.mark.parametrize("refusal", ["excluded", "admission"])
def test_explicit_refusal_invalidates_previous(tmp_path: Path, refusal: str) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    doc = json.loads(json.dumps(case["document"]))
    if refusal == "excluded":
        doc["excluded_ids"] = [CANARY]
    else:
        doc["coverage"][0]["admission"] = "refused"
    assert refresh(path, scope, NOW, reader_for(doc, []), bindings)["warnings"] == [
        "snapshot_refused"
    ]
    result = read(path, scope, NOW)
    assert result["warnings"] == ["snapshot_refused"]
    assert result["rows"] == []
    assert CANARY not in path.read_text()


def test_missing_corrupt_stale_and_errors(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    assert read(path, scope, NOW)["warnings"] == ["snapshot_missing"]
    assert not path.exists()
    path.write_text(CANARY)
    assert read(path, scope, NOW)["warnings"] == ["snapshot_unreadable"]

    def fail(day: str, budget: int, deadline: float) -> bytes:
        raise TimeoutError(CANARY)

    for reader in (fail, lambda d, b, t: b"x" * (BUDGET + 1), lambda d, b, t: b"bad"):
        result = refresh(path, scope, NOW, reader, bindings)
        assert result["warnings"] == ["snapshot_unreadable"]
        assert CANARY not in json.dumps(result)
    report = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    stale = read(path, scope, NOW + timedelta(days=1))
    assert stale["warnings"] == ["snapshot_stale"]
    assert stale["coverage"] == report["coverage"]


@pytest.mark.parametrize("field,value", [("filter", {}), ("day", "2026-03-28"), ("zone", "UTC")])
def test_reject_not_whole_requested_day(tmp_path: Path, field: str, value: object) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    doc = {**case["document"], field: value}
    result = refresh(tmp_path / "s", scope, NOW, reader_for(doc, []), bindings)
    assert result["warnings"] == ["snapshot_unreadable"]


def test_retention_and_no_gap_filling(tmp_path: Path) -> None:
    case = FIXTURES["unavailable_source"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    for offset in range(35):
        if offset == 10:
            continue
        now = NOW + timedelta(days=offset)
        day = (now.astimezone(ZoneInfo("Europe/Berlin")).date() - timedelta(days=1)).isoformat()
        doc = {**case["document"], "day": day}
        report = refresh(path, scope, now, reader_for(doc, []), bindings)
    assert len(report["days"]) == 29
    assert "2026-04-08" not in report["days"]
    assert report["days"][0] == "2026-04-03"
    assert read(path, scope, NOW + timedelta(days=34))["days"] == report["days"]


def test_consumer_states(tmp_path: Path) -> None:
    examples = json.loads((Path(__file__).parent / "fixtures" / "usage_report.json").read_text())
    assert examples["complete"]["coverage"][1]["complete"] is True
    assert examples["partial"]["coverage"][0]["reason"] == "missing"
    assert examples["partial"]["rows"][0]["input"] is None
    case = FIXTURES["unattributed_partial"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    report = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    assert report["rows"][0]["input"] == 0
    assert report["rows"][0]["output"] is None
    assert report["coverage"][0]["reason"] == "partial"
    assert read(path, scope, NOW + timedelta(days=1))["warnings"] == [
        "coverage_partial",
        "snapshot_stale",
    ]
    assert read(path, replace(scope, state="refused"), NOW)["warnings"] == ["snapshot_refused"]


def test_conflicting_untimed_duplicate_is_not_counted(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    doc = json.loads(json.dumps(case["document"]))
    doc["increments"][1]["timestamp_ms"] = None
    report = refresh(tmp_path / "s", scope, NOW, reader_for(doc, []), bindings)
    assert report["rows"][0]["input"] == 10
    assert report["coverage"][0]["reason"] == "partial"


def test_unrecognized_codex_event_is_not_counted(tmp_path: Path) -> None:
    case = FIXTURES["ambiguous_counters"]
    scope, bindings = inputs(case)
    doc = json.loads(json.dumps(case["document"]))
    event = doc["increments"][2]
    event["native_event_id"] = "synthetic-id"
    event["native_field"] = None
    report = refresh(tmp_path / "s", scope, NOW, reader_for(doc, []), bindings)
    assert report["rows"] == []
    assert all(not c["complete"] for c in report["coverage"])
