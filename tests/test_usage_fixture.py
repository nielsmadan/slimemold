import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from slimemold import usage_fixture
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


@pytest.mark.parametrize("refusal", ["excluded_ids", "excluded", "mixed_or_unknown"])
def test_explicit_refusal_invalidates_previous(tmp_path: Path, refusal: str) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    doc = json.loads(json.dumps(case["document"]))
    if refusal == "excluded_ids":
        doc["excluded_ids"] = [CANARY]
    else:
        doc["coverage"][0]["admission"] = refusal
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


def test_failure_preserves_history_checkpoint_and_gap(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    initial = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    assert initial["rows"]
    seen: list[dict[str, Any]] = []

    def failure(day: str, budget: int, deadline: float) -> bytes:
        seen.append(read(path, scope, NOW + timedelta(days=1)))
        raise TimeoutError(CANARY)

    after_failure = refresh(path, scope, NOW + timedelta(days=1), failure, bindings)
    assert len(seen) == 1
    assert seen[0]["warnings"] == ["snapshot_unreadable"]
    assert seen[0]["rows"] == []
    assert after_failure["days"] == initial["days"]
    assert after_failure["rows"] == initial["rows"]
    assert after_failure["warnings"] == ["snapshot_stale"]
    assert read(path, scope, NOW + timedelta(days=1)) == after_failure
    day = "2026-03-31"
    doc = {**case["document"], "day": day, "increments": []}
    after_success = refresh(path, scope, NOW + timedelta(days=2), reader_for(doc, []), bindings)
    assert after_success["days"] == ["2026-03-29", day]
    assert after_success["rows"] == initial["rows"]
    assert after_success["warnings"] == []


def test_missing_coverage_rejects_batch(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    doc = json.loads(json.dumps(case["document"]))
    doc["coverage"].pop()
    report = refresh(tmp_path / "s", scope, NOW, reader_for(doc, []), bindings)
    assert report["warnings"] == ["snapshot_unreadable"]
    assert report["rows"] == []


def test_unallocated_duplicate_and_cross_session_are_excluded(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    doc = json.loads(json.dumps(case["document"]))
    fact = dict(doc["increments"][0], timestamp_ms=None)
    doc["unallocated"].append(fact)
    report = refresh(tmp_path / "a", scope, NOW, reader_for(doc, []), bindings)
    assert report["rows"][0]["input"] == 10
    assert report["coverage"][0]["reason"] == "partial"
    doc["unallocated"] = []
    doc["increments"].append(dict(doc["increments"][0], session_id="other"))
    report = refresh(tmp_path / "b", scope, NOW, reader_for(doc, []), bindings)
    assert report["rows"][0]["input"] == 10
    assert report["coverage"][0]["reason"] == "partial"


def test_empty_unsupported_harness_is_not_zero(tmp_path: Path) -> None:
    case = FIXTURES["ambiguous_counters"]
    scope, bindings = inputs(case)
    doc = json.loads(json.dumps(case["document"]))
    doc["increments"] = []
    doc["observations"] = []
    report = refresh(tmp_path / "s", scope, NOW, reader_for(doc, []), bindings)
    assert report["rows"] == []
    assert report["coverage"] == [
        {"day": "2026-03-29", "harness": "claude", "complete": True, "reason": None},
        {"day": "2026-03-29", "harness": "codex", "complete": False, "reason": "unsupported"},
    ]


@pytest.mark.parametrize("mutation", ["refused", "duplicate", "label"])
def test_corrupt_saved_report_never_serves_rows(tmp_path: Path, mutation: str) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    envelope = json.loads(path.read_text())
    report = envelope["report"]
    if mutation == "refused":
        report["coverage"][0].update(complete=False, reason="refused")
    elif mutation == "duplicate":
        report["rows"].append(report["rows"][0])
    else:
        report["rows"][0]["agent"] = CANARY
    path.write_text(json.dumps(envelope))
    result = read(path, scope, NOW)
    assert result["warnings"] == ["snapshot_unreadable"]
    assert result["rows"] == []
    assert CANARY not in json.dumps(result)


def test_recursion_error_in_saved_json_can_be_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = FIXTURES["unavailable_source"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    path.write_text("{}")

    def fail(*args: object, **kwargs: object) -> None:
        raise RecursionError(CANARY)

    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", fail)
        assert read(path, scope, NOW)["warnings"] == ["snapshot_unreadable"]
    report = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    assert read(path, scope, NOW) == report


def test_reader_permission_error_is_not_a_refusal(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    initial = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)

    def fail(day: str, budget: int, deadline: float) -> bytes:
        raise PermissionError(CANARY)

    result = refresh(path, scope, NOW, fail, bindings)
    assert result["rows"] == initial["rows"]
    assert result["warnings"] == ["snapshot_stale"]
    assert read(path, scope, NOW) == result


def test_valid_json_larger_than_budget_is_rejected(tmp_path: Path) -> None:
    case = FIXTURES["unavailable_source"]
    scope, bindings = inputs(case)
    payload = json.dumps({**case["document"], "extra": "x" * BUDGET}).encode()
    assert len(payload) > BUDGET
    assert json.loads(payload)["day"] == "2026-03-29"
    result = refresh(tmp_path / "s", scope, NOW, lambda d, b, t: payload, bindings)
    assert result["warnings"] == ["snapshot_unreadable"]


def test_read_trim_recomputes_coverage_warning(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    doc = json.loads(json.dumps(case["document"]))
    doc["coverage"][0]["complete"] = False
    partial = refresh(path, scope, NOW, reader_for(doc, []), bindings)
    assert partial["warnings"] == ["coverage_partial"]
    later = NOW + timedelta(days=29)
    empty = {**case["document"], "day": "2026-04-27", "increments": []}
    result = refresh(path, scope, later, reader_for(empty, []), bindings)
    assert result["warnings"] == ["coverage_partial"]
    trimmed = read(path, scope, later + timedelta(days=1))
    assert trimmed["days"] == ["2026-04-27"]
    assert trimmed["warnings"] == ["snapshot_stale"]


@pytest.mark.parametrize("field,value", [("timestamp_ms", None), ("timestamp_ms", 1)])
def test_invalid_or_outside_event_does_not_count(tmp_path: Path, field: str, value: object) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    doc = json.loads(json.dumps(case["document"]))
    doc["increments"][0][field] = value
    doc["increments"][1][field] = value
    report = refresh(tmp_path / "s", scope, NOW, reader_for(doc, []), bindings)
    assert report["rows"][0]["input"] == 10
    assert report["coverage"][0]["reason"] == "partial"


def test_failure_and_refusal_states_match_consumer_contract(tmp_path: Path) -> None:
    examples = json.loads((Path(__file__).parent / "fixtures" / "usage_report.json").read_text())
    scope = Scope(1, "eligible", frozenset({"codex", "pi"}), frozenset(), frozenset(), frozenset())
    path = tmp_path / "s"
    assert read(path, scope, NOW) == examples["missing"]
    assert read(path, replace(scope, state="paused"), NOW) == examples["paused"]
    assert read(path, replace(scope, state="refused"), NOW) == examples["refused"]


@pytest.mark.parametrize("cause", ["header", "diagnostics", "unallocated", "null"])
def test_individual_partial_evidence(tmp_path: Path, cause: str) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    doc = json.loads(json.dumps(case["document"]))
    if cause == "header":
        doc["coverage"][0]["complete"] = False
    elif cause == "diagnostics":
        doc["coverage"][0]["diagnostics"] = [{"message": CANARY}]
    elif cause == "unallocated":
        doc["unallocated"] = [{"harness": "claude"}]
    else:
        for event in doc["increments"]:
            if event["harness"] == "claude":
                event["tokens"]["output_tokens"] = None
    result = refresh(tmp_path / "s", scope, NOW, reader_for(doc, []), bindings)
    assert result["coverage"][0]["reason"] == "partial"
    assert CANARY not in json.dumps(result)


def test_checkpoint_failure_never_calls_reader_and_keeps_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    previous = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)

    def fail(*args: object) -> None:
        raise OSError(CANARY)

    monkeypatch.setattr(usage_fixture, "_save", fail)
    calls: list[tuple[str, int, float]] = []
    result = refresh(path, scope, NOW, reader_for(case["document"], calls), bindings)
    assert result["warnings"] == ["snapshot_unreadable"]
    assert calls == []
    assert read(path, scope, NOW) == previous


@pytest.mark.parametrize("error", [ValueError, OSError])
def test_final_save_error_leaves_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    assert refresh(path, scope, NOW, reader_for(case["document"], []), bindings)["rows"]
    save = usage_fixture._save
    count = 0

    def fail_second(path: Path, scope: Scope, report: dict[str, Any]) -> None:
        nonlocal count
        count += 1
        if count == 2:
            raise error(CANARY)
        save(path, scope, report)

    monkeypatch.setattr(usage_fixture, "_save", fail_second)
    result = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    assert count == 2
    assert result["rows"] == []
    assert result["warnings"] == ["snapshot_unreadable"]
    assert CANARY not in json.dumps(result)
    assert read(path, scope, NOW) == result


def test_interruption_leaves_checkpoint_without_old_rows(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    assert refresh(path, scope, NOW, reader_for(case["document"], []), bindings)["rows"]

    def interrupted(day: str, budget: int, deadline: float) -> bytes:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        refresh(path, scope, NOW, interrupted, bindings)
    assert read(path, scope, NOW)["warnings"] == ["snapshot_unreadable"]
    assert read(path, scope, NOW)["rows"] == []


def test_large_valid_counts_fail_serialization_safely(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    assert refresh(path, scope, NOW, reader_for(case["document"], []), bindings)["rows"]
    doc = json.loads(json.dumps(case["document"]))
    template = doc["increments"][0]
    template["tokens"]["input_tokens"] = 10**4299
    doc["increments"] = [dict(template, native_event_id=f"large-{n}") for n in range(10)]
    result = refresh(path, scope, NOW, reader_for(doc, []), bindings)
    assert result["warnings"] == ["snapshot_unreadable"]
    assert result["rows"] == []
    assert read(path, scope, NOW) == result


def test_failed_refusal_write_leaves_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    assert refresh(path, scope, NOW, reader_for(case["document"], []), bindings)["rows"]
    doc = json.loads(json.dumps(case["document"]))
    doc["excluded_ids"] = ["synthetic"]
    save = usage_fixture._save
    count = 0

    def fail_second(path: Path, scope: Scope, report: dict[str, Any]) -> None:
        nonlocal count
        count += 1
        if count == 2:
            raise OSError(CANARY)
        save(path, scope, report)

    monkeypatch.setattr(usage_fixture, "_save", fail_second)
    result = refresh(path, scope, NOW, reader_for(doc, []), bindings)
    assert result["warnings"] == ["snapshot_unreadable"]
    assert read(path, scope, NOW)["warnings"] == ["snapshot_unreadable"]
    assert read(path, scope, NOW)["rows"] == []


@pytest.mark.parametrize(
    "variant",
    [
        "excluded_wrong_day",
        "excluded_filtered",
        "excluded_bad_facts",
        "admission_missing",
        "admission_null",
        "admission_other",
        "admission_excluded_bad_facts",
    ],
)
def test_admission_refusal_precedes_other_invalid_fields(tmp_path: Path, variant: str) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    assert refresh(path, scope, NOW, reader_for(case["document"], []), bindings)["rows"]
    doc = json.loads(json.dumps(case["document"]))
    if variant.startswith("excluded_"):
        doc["excluded_ids"] = ["synthetic-private"]
        if variant == "excluded_wrong_day":
            doc["day"] = "2026-03-28"
        elif variant == "excluded_filtered":
            doc["filter"] = {"synthetic": True}
        else:
            doc["increments"] = None
    elif variant == "admission_missing":
        del doc["coverage"][0]["admission"]
    elif variant == "admission_null":
        doc["coverage"][0]["admission"] = None
    elif variant == "admission_excluded_bad_facts":
        doc["coverage"][0]["admission"] = "excluded"
        doc["increments"] = None
    else:
        doc["coverage"][0]["admission"] = "unknown"
        doc["increments"] = None
    result = refresh(path, scope, NOW, reader_for(doc, []), bindings)
    assert result["warnings"] == ["snapshot_refused"]
    assert result["rows"] == []
    assert read(path, scope, NOW) == result


@pytest.mark.parametrize("variant", ["unrecognizable", "malformed_without_refusal"])
def test_malformed_without_admission_evidence_keeps_stale_history(
    tmp_path: Path, variant: str
) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    previous = refresh(path, scope, NOW, reader_for(case["document"], []), bindings)
    doc = json.loads(json.dumps(case["document"]))
    if variant == "unrecognizable":
        doc["version"] = 2
        doc["excluded_ids"] = ["synthetic"]
    else:
        doc["increments"] = None
    result = refresh(path, scope, NOW, reader_for(doc, []), bindings)
    assert result["warnings"] == ["snapshot_stale"]
    assert result["rows"] == previous["rows"]
    assert read(path, scope, NOW) == result


def test_saved_complete_unsupported_day_is_unreadable(tmp_path: Path) -> None:
    case = FIXTURES["ambiguous_counters"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    doc = json.loads(json.dumps(case["document"]))
    doc["increments"] = []
    doc["observations"] = []
    report = refresh(path, scope, NOW, reader_for(doc, []), bindings)
    assert read(path, scope, NOW) == report
    envelope = json.loads(path.read_text())
    codex = envelope["report"]["coverage"][1]
    assert codex["reason"] == "unsupported"
    codex.update(complete=True, reason=None)
    path.write_text(json.dumps(envelope))
    result = read(path, scope, NOW)
    assert result["warnings"] == ["snapshot_unreadable"]
    assert result["rows"] == []


def test_projection_filters_unapproved_binding_labels(tmp_path: Path) -> None:
    case = FIXTURES["closed_day_and_exact_keys"]
    scope, bindings = inputs(case)
    path = tmp_path / "s"
    unapproved = (Binding("claude", "shared-id", "private-agent", "private-project"), bindings[1])
    report = refresh(path, scope, NOW, reader_for(case["document"], []), unapproved)
    assert report["rows"][0]["agent"] is None
    assert report["rows"][0]["project"] is None
    assert "private-agent" not in path.read_text() + json.dumps(report)
    assert "private-project" not in path.read_text() + json.dumps(report)
