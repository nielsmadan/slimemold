from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from slimemold.diagnostics.usage_aggregate import (
    ExportError,
    closed_day,
    merge_day,
    project_day,
    project_read,
    sanitize_model,
    validate_target_day,
)
from slimemold.diagnostics.usage_attribution import Attribution, AttributionTable


def _doc(day: str, totals: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "version": 1,
        "kind": "usage_daily_totals",
        "day": day,
        "zone": "Europe/Berlin",
        "filter": None,
        "complete": True,
        "day_complete": True,
        "excluded_sessions": 0,
        "coverage": [
            {
                "harness": "claude",
                "complete": True,
                "reason": None,
                "day_complete": True,
                "undated_gaps": 0,
                "day_missing_usage": 0,
                "undated_missing_usage": 0,
                "excluded_sessions": 0,
                "gaps": {},
            }
        ],
        "totals": totals or [],
        "excluded_ids": [],
        "unknown_folder_facts": 0,
    }


def _total(
    session_id: str,
    amount: int,
    *,
    root: str | None = None,
    parent: str | None = None,
    model: str | None = "claude-sonnet",
) -> dict[str, object]:
    return {
        "harness": "claude",
        "session_id": session_id,
        "root_session_id": root,
        "parent_session_id": parent,
        "model": model,
        "input": amount,
        "output": amount * 2,
        "cache_read": amount * 3,
        "cache_write": amount * 4,
        "requests": 1,
    }


def test_totals_use_own_then_root_then_parent_and_sum_attributed_rows() -> None:
    day = "2026-03-29"
    doc = _doc(
        day,
        [
            _total("own", 1, root="root", parent="parent"),
            _total("child-a", 2, root="root", parent="parent"),
            _total("child-b", 3, root="root"),
            _total("child-b", 4, root="root", model="claude-opus"),
            _total("child-c", 5, root="pi-root", parent="parent"),
            _total("unknown-a", 6, model=None),
            _total("unknown-b", 7, model="/private/session"),
        ],
    )
    attribution = AttributionTable(
        {
            ("claude", "own"): Attribution("own-agent", None),
            ("claude", "root"): Attribution("root-agent", "root-project"),
            ("claude", "parent"): Attribution("parent-agent", "parent-project"),
            ("pi", "pi-root"): Attribution("pi-agent", None),
        }
    )
    projection = project_day(
        doc, day=day, zone="Europe/Berlin", harnesses=["claude"], attribution=attribution
    )
    assert projection.rows == [
        {
            "day": day,
            "agent": agent,
            "project": project,
            "harness": "claude",
            "model": model,
            "input": amount,
            "output": amount * 2,
            "cache_read": amount * 3,
            "cache_write": amount * 4,
            "cost": None,
            "cost_partial": False,
        }
        for agent, project, model, amount in (
            ("own-agent", None, "claude-sonnet", 1),
            ("parent-agent", "parent-project", "claude-sonnet", 5),
            ("root-agent", "root-project", "claude-opus", 4),
            ("root-agent", "root-project", "claude-sonnet", 5),
            (None, None, None, 13),
        )
    ]


@pytest.mark.parametrize("bad_count", [None, -1, True, 1.5])
def test_totals_reject_invalid_token_counts(bad_count: object) -> None:
    day = "2026-03-29"
    row = _total("child", 1)
    row["input"] = bad_count
    with pytest.raises(ExportError, match="invalid totals token count"):
        project_day(
            _doc(day, [row]),
            day=day,
            zone="Europe/Berlin",
            harnesses=["claude"],
            attribution=AttributionTable({}),
        )


def test_totals_map_unknown_coverage_reason_to_incomplete() -> None:
    day = "2026-03-29"
    doc = _doc(day, [_total("child", 1)])
    doc["complete"] = False
    coverage = doc["coverage"]
    assert isinstance(coverage, list)
    coverage[0].update(complete=False, day_complete=False, reason="/private/unknown-reason")
    projection = project_day(
        doc, day=day, zone="Europe/Berlin", harnesses=["claude"], attribution=AttributionTable({})
    )
    assert projection.rows[0]["input"] == 1
    assert projection.coverage == [
        {
            "day": day,
            "harness": "claude",
            "complete": False,
            "reason": "incomplete",
            "excluded_sessions": 0,
        }
    ]


@pytest.mark.parametrize(("complete", "reason"), [(False, {}), (True, "incomplete")])
def test_totals_reject_invalid_coverage_reason(complete: bool, reason: object) -> None:
    day = "2026-03-29"
    doc = _doc(day)
    coverage = doc["coverage"]
    assert isinstance(coverage, list)
    coverage[0].update(complete=complete, reason=reason)
    with pytest.raises(ExportError, match="invalid coverage entry"):
        project_day(
            doc,
            day=day,
            zone="Europe/Berlin",
            harnesses=["claude"],
            attribution=AttributionTable({}),
        )


@pytest.mark.parametrize(
    ("day_fields", "expected_reason"),
    [
        ({}, None),
        ({"undated_gaps": 2}, None),
        ({"undated_missing_usage": 1}, None),
        ({"undated_gaps": 2, "undated_missing_usage": 1}, None),
        ({"day_missing_usage": 1}, "missing_usage"),
        ({"day_complete": False}, "malformed_record"),
        ({"day_complete": False, "day_missing_usage": 1}, "malformed_record"),
    ],
)
def test_totals_report_coverage_for_requested_day(
    day_fields: dict[str, object], expected_reason: str | None
) -> None:
    day = "2026-03-29"
    doc = _doc(day)
    doc["complete"] = False
    coverage = doc["coverage"]
    assert isinstance(coverage, list)
    coverage[0].update(complete=False, reason="malformed_record", **day_fields)
    projection = project_day(
        doc, day=day, zone="Europe/Berlin", harnesses=["claude"], attribution=AttributionTable({})
    )
    now = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    report = project_read(merge_day(None, projection, now=now), now=now, zone="Europe/Berlin")
    assert report["coverage"] == [
        {
            "day": day,
            "harness": "claude",
            "complete": expected_reason is None,
            "reason": expected_reason,
            "excluded_sessions": 0,
        }
    ]
    assert report["warnings"] == ([] if expected_reason is None else ["coverage_partial"])


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("day_complete", 1),
        ("day_missing_usage", False),
        ("undated_gaps", -1),
        ("undated_missing_usage", None),
    ],
)
def test_totals_reject_invalid_day_coverage_fields(field: str, bad_value: object) -> None:
    day = "2026-03-29"
    doc = _doc(day)
    coverage = doc["coverage"]
    assert isinstance(coverage, list)
    coverage[0][field] = bad_value
    with pytest.raises(ExportError, match="invalid coverage entry"):
        project_day(
            doc,
            day=day,
            zone="Europe/Berlin",
            harnesses=["claude"],
            attribution=AttributionTable({}),
        )


def test_berlin_dst_day_boundary_and_closed_day() -> None:
    # 2026-03-29 is spring-forward DST day in Europe/Berlin (23 hours: UTC+1 -> UTC+2 at 01:00 UTC).
    now_berlin = datetime(2026, 3, 30, 0, 5, tzinfo=ZoneInfo("Europe/Berlin"))
    assert closed_day(now_berlin, "Europe/Berlin") == "2026-03-29"
    # Same instant in UTC is 2026-03-29 22:05 UTC, whose closed day in UTC is 2026-03-28.
    assert closed_day(now_berlin.astimezone(UTC), "Europe/Berlin") == "2026-03-29"
    assert closed_day(now_berlin.astimezone(UTC), "UTC") == "2026-03-28"

    with pytest.raises(ValueError, match="closed"):
        validate_target_day("2026-03-30", now_berlin, "Europe/Berlin")
    with pytest.raises(ValueError, match="retention"):
        validate_target_day("2026-02-27", now_berlin, "Europe/Berlin")
    assert validate_target_day("2026-02-28", now_berlin, "Europe/Berlin") == "2026-02-28"


def test_retention_trim_stale_and_visible_states() -> None:
    now1 = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    proj1 = project_day(
        _doc("2026-03-29"),
        day="2026-03-29",
        zone="Europe/Berlin",
        harnesses=["claude"],
        attribution=AttributionTable({}),
    )
    saved = merge_day(None, proj1, now=now1)
    assert saved["status"] == "ok"
    assert saved["days"] == ["2026-03-29"]
    assert saved["warnings"] == []

    # Next day without a new refresh => stale, preserving retained days
    now2 = datetime(2026, 3, 31, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    stale = project_read(saved, now=now2, zone="Europe/Berlin")
    assert stale["status"] == "stale"
    assert stale["warnings"] == ["snapshot_stale"]
    assert stale["days"] == ["2026-03-29"]

    # 31 days later => aged out => missing, never zeros
    now_old = datetime(2026, 4, 29, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    expired = project_read(saved, now=now_old, zone="Europe/Berlin")
    assert expired["status"] == "missing"
    assert expired["warnings"] == ["snapshot_missing"]
    assert expired["days"] == []
    assert expired["rows"] == []
    assert expired["generated_at"] is None

    # Paused hides rows without losing zone
    paused = project_read(saved, now=now1, zone="Europe/Berlin", override="paused")
    assert paused["status"] == "paused"
    assert paused["warnings"] == ["snapshot_paused"]
    assert paused["rows"] == []

    # Unconfigured
    unconf = project_read(saved, now=now1, zone=None, override="unconfigured")
    assert unconf["status"] == "unconfigured"
    assert unconf["zone"] is None
    assert unconf["warnings"] == ["snapshot_unconfigured"]


def test_sanitize_model_rejects_paths_and_error_text() -> None:
    assert sanitize_model("claude-opus-5-6") == "claude-opus-5-6"
    assert (
        sanitize_model("anthropic/claude-sonnet-4-5:thinking")
        == "anthropic/claude-sonnet-4-5:thinking"
    )
    assert sanitize_model("/Users/secret/model") is None
    assert sanitize_model("Users/alice/private/session.jsonl") is None
    assert sanitize_model("C:/Users/alice/secret") is None
    assert sanitize_model("file:/etc/passwd") is None
    assert sanitize_model("a/b/") is None
    assert sanitize_model("a/./b") is None
    assert sanitize_model("../escape") is None
    assert sanitize_model(f"spore-{'a' * 32}") is None
    assert sanitize_model("a" * 32) is None
    assert sanitize_model("11111111-1111-4111-8111-111111111111") is None
    assert sanitize_model("model with spaces") is None
    assert sanitize_model("a" * 200) is None
    assert sanitize_model(123) is None


def test_attribution_incomplete_clears_on_clean_refresh_and_age_out() -> None:
    day1 = "2026-03-01"
    day2 = "2026-03-02"
    day32 = "2026-04-01"

    p1 = project_day(
        _doc(day1),
        day=day1,
        zone="Europe/Berlin",
        harnesses=["claude"],
        attribution=AttributionTable({}),
    )
    now1 = datetime(2026, 3, 2, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    saved1 = merge_day(None, p1, now=now1, attribution_incomplete=True)
    assert saved1["warnings"] == ["attribution_incomplete"]

    # Clean re-refresh of day1 clears attribution_incomplete
    cleaned = merge_day(saved1, p1, now=now1, attribution_incomplete=False)
    assert cleaned["warnings"] == []

    # Refresh day2 cleanly while day1 is still retained => warning persists for day1
    p2 = project_day(
        _doc(day2),
        day=day2,
        zone="Europe/Berlin",
        harnesses=["claude"],
        attribution=AttributionTable({}),
    )
    now2 = datetime(2026, 3, 3, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    saved2 = merge_day(saved1, p2, now=now2, attribution_incomplete=False)
    assert saved2["warnings"] == ["attribution_incomplete"]

    # Once day1 ages past 30 days, attribution_incomplete clears on both read and merge
    now32 = datetime(2026, 4, 1, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    read32 = project_read(saved2, now=now32, zone="Europe/Berlin")
    assert read32["days"] == [day2]
    assert read32["warnings"] == ["snapshot_stale"]
    assert read32["status"] == "stale"

    p32 = project_day(
        _doc(day32),
        day=day32,
        zone="Europe/Berlin",
        harnesses=["claude"],
        attribution=AttributionTable({}),
    )
    now33 = datetime(2026, 4, 2, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    saved33 = merge_day(saved2, p32, now=now33, attribution_incomplete=False)
    assert saved33["warnings"] == []


def test_unhashable_json_and_spore_agent_are_rejected_without_crashing() -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    bad_docs: list[dict[str, object]] = [
        {
            "schema_version": 1,
            "status": "ok",
            "generated_at": 1700000000,
            "zone": "Europe/Berlin",
            "days": ["2026-03-29"],
            "warnings": [{}],
            "rows": [],
            "coverage": [],
        },
        {
            "schema_version": 1,
            "status": "ok",
            "generated_at": 1700000000,
            "zone": "Europe/Berlin",
            "days": ["2026-03-29"],
            "warnings": [],
            "rows": [
                {
                    "day": ["bad"],
                    "agent": None,
                    "project": None,
                    "harness": "claude",
                    "model": None,
                    "input": 1,
                    "output": 1,
                    "cache_read": 0,
                    "cache_write": 0,
                    "cost": None,
                    "cost_partial": False,
                }
            ],
            "coverage": [],
        },
        {
            "schema_version": 1,
            "status": "ok",
            "generated_at": 1700000000,
            "zone": "Europe/Berlin",
            "days": ["2026-03-29"],
            "warnings": [],
            "rows": [
                {
                    "day": "2026-03-29",
                    "agent": f"spore-{'a' * 32}",
                    "project": None,
                    "harness": "claude",
                    "model": None,
                    "input": 1,
                    "output": 1,
                    "cache_read": 0,
                    "cache_write": 0,
                    "cost": None,
                    "cost_partial": False,
                }
            ],
            "coverage": [],
        },
        {
            "schema_version": 1,
            "status": "ok",
            "generated_at": 1700000000,
            "zone": "Europe/Berlin",
            "days": ["2026-03-29"],
            "warnings": [],
            "rows": [],
            "coverage": [
                {
                    "day": "2026-03-29",
                    "harness": "claude",
                    "complete": False,
                    "reason": {},
                    "excluded_sessions": 0,
                }
            ],
        },
    ]
    for bad in bad_docs:
        out = project_read(bad, now=now, zone="Europe/Berlin")
        assert out["status"] == "unreadable"
        assert out["warnings"] == ["snapshot_unreadable"]


@pytest.mark.parametrize(
    ("cost", "cost_partial"),
    [
        (-1, False),
        (-0.5, False),
        (float("inf"), False),
        (float("nan"), False),
        (True, False),
        ("1.25", False),
        (None, 0),
        (0, None),
    ],
)
def test_saved_report_rejects_invalid_cost_fields(cost: object, cost_partial: object) -> None:
    day = "2026-03-29"
    now = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    projection = project_day(
        _doc(day, [_total("child", 1)]),
        day=day,
        zone="Europe/Berlin",
        harnesses=["claude"],
        attribution=AttributionTable({}),
    )
    projection.rows[0].update(cost=cost, cost_partial=cost_partial)
    saved = merge_day(None, projection, now=now)
    assert project_read(saved, now=now, zone="Europe/Berlin")["status"] == "unreadable"


def test_zone_change_in_merge_day_and_project_read() -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("UTC"))
    berlin = project_day(
        _doc("2026-03-28"),
        day="2026-03-28",
        zone="Europe/Berlin",
        harnesses=["claude"],
        attribution=AttributionTable({}),
    )
    saved = merge_day(None, berlin, now=now)
    assert project_read(saved, now=now, zone="UTC") == {
        "schema_version": 1,
        "status": "missing",
        "generated_at": None,
        "zone": "UTC",
        "days": [],
        "warnings": ["snapshot_missing"],
        "rows": [],
        "coverage": [],
    }
    utc_doc = _doc("2026-03-29")
    utc_doc["zone"] = "UTC"
    utc_proj = project_day(
        utc_doc,
        day="2026-03-29",
        zone="UTC",
        harnesses=["claude"],
        attribution=AttributionTable({}),
    )
    merged = merge_day(saved, utc_proj, now=now)
    assert merged["zone"] == "UTC"
    assert merged["days"] == ["2026-03-29"]
    assert merged["warnings"] == []


def test_totals_aggregate_cost_and_cost_partial() -> None:
    day = "2026-03-29"
    doc = _doc(
        day,
        [
            {**_total("s-priced-1", 10, model="m-priced"), "cost": 0.1, "cost_partial": False},
            {**_total("s-priced-2", 20, model="m-priced"), "cost": 0.2, "cost_partial": False},
            {**_total("s-zero", 5, model="m-zero"), "cost": 0, "cost_partial": False},
            {**_total("s-unpriced", 7, model="m-unpriced"), "cost": None, "cost_partial": False},
            {**_total("s-part-1", 3, model="m-partial"), "cost": 1.25, "cost_partial": False},
            {**_total("s-part-2", 4, model="m-partial"), "cost": None, "cost_partial": False},
            {
                **_total("s-part-flag", 6, model="m-partial-flag"),
                "cost": 0.75,
                "cost_partial": True,
            },
            {**_total("s-zero-unpriced-1", 8, model="m-zero-tok"), "cost": 0.5},
            {**_total("s-zero-unpriced-2", 0, model="m-zero-tok"), "cost": None},
            _total("s-legacy", 9, model="m-legacy"),
        ],
    )
    attribution = AttributionTable(
        {
            ("claude", "s-priced-1"): Attribution("alpha", None),
            ("claude", "s-priced-2"): Attribution("alpha", None),
            ("claude", "s-zero"): Attribution("alpha", None),
            ("claude", "s-unpriced"): Attribution("alpha", None),
            ("claude", "s-part-1"): Attribution("alpha", None),
            ("claude", "s-part-2"): Attribution("alpha", None),
            ("claude", "s-part-flag"): Attribution("alpha", None),
            ("claude", "s-zero-unpriced-1"): Attribution("alpha", None),
            ("claude", "s-zero-unpriced-2"): Attribution("alpha", None),
            ("claude", "s-legacy"): Attribution("alpha", None),
        }
    )
    projection = project_day(
        doc, day=day, zone="Europe/Berlin", harnesses=["claude"], attribution=attribution
    )
    by_model = {row["model"]: row for row in projection.rows}
    assert by_model["m-priced"]["cost"] == pytest.approx(0.3)
    assert by_model["m-priced"]["cost_partial"] is False
    assert by_model["m-zero"]["cost"] == 0.0
    assert by_model["m-zero"]["cost_partial"] is False
    assert by_model["m-unpriced"]["cost"] is None
    assert by_model["m-unpriced"]["cost_partial"] is False
    assert by_model["m-partial"]["cost"] == 1.25
    assert by_model["m-partial"]["cost_partial"] is True
    assert by_model["m-partial-flag"]["cost"] == 0.75
    assert by_model["m-partial-flag"]["cost_partial"] is True
    assert by_model["m-zero-tok"]["cost"] == 0.5
    assert by_model["m-zero-tok"]["cost_partial"] is False
    assert by_model["m-legacy"]["cost"] is None
    assert by_model["m-legacy"]["cost_partial"] is False


@pytest.mark.parametrize(
    "patch",
    [
        {"cost": -0.01},
        {"cost": -1},
        {"cost": True},
        {"cost": False},
        {"cost": "1.5"},
        {"cost": float("nan")},
        {"cost": float("inf")},
        {"cost": float("-inf")},
        {"cost": 10**400},
        {"cost": None, "cost_partial": True},
        {"cost": 0.5, "cost_partial": "yes"},
        {"cost": 0.5, "cost_partial": None},
    ],
)
def test_totals_reject_invalid_cost(patch: dict[str, object]) -> None:
    day = "2026-03-29"
    row = {**_total("s1", 1), **patch}
    with pytest.raises(ExportError, match="invalid totals cost"):
        project_day(
            _doc(day, [row]),
            day=day,
            zone="Europe/Berlin",
            harnesses=["claude"],
            attribution=AttributionTable({}),
        )


def test_totals_reject_cost_sum_overflow() -> None:
    day = "2026-03-29"
    with pytest.raises(ExportError, match="invalid totals cost"):
        project_day(
            _doc(day, [{**_total("s1", 1), "cost": 1e308}, {**_total("s2", 1), "cost": 1e308}]),
            day=day,
            zone="Europe/Berlin",
            harnesses=["claude"],
            attribution=AttributionTable({}),
        )


def test_project_read_attaches_group_and_validates_cost_without_mutating_saved() -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    day = "2026-03-29"
    saved: dict[str, object] = {
        "schema_version": 1,
        "status": "ok",
        "generated_at": 1700000000,
        "zone": "Europe/Berlin",
        "days": [day],
        "warnings": [],
        "rows": [
            {
                "day": day,
                "agent": "alpha-lead",
                "project": "proj-a",
                "harness": "claude",
                "model": "m1",
                "input": 10,
                "output": 5,
                "cache_read": 0,
                "cache_write": 0,
                "cost": 0.42,
                "cost_partial": False,
            },
            {
                "day": day,
                "agent": "alpha-lead",
                "project": None,
                "harness": "claude",
                "model": "m1",
                "input": 20,
                "output": 10,
                "cache_read": 0,
                "cache_write": 0,
                "cost": 0.5,
                "cost_partial": True,
            },
            {
                "day": day,
                "agent": "beta-keeper",
                "project": None,
                "harness": "claude",
                "model": "m1",
                "input": 30,
                "output": 15,
                "cache_read": 0,
                "cache_write": 0,
                "cost": None,
                "cost_partial": False,
            },
            {
                "day": day,
                "agent": "gamma-unlisted",
                "project": None,
                "harness": "claude",
                "model": "m1",
                "input": 4,
                "output": 2,
                "cache_read": 0,
                "cache_write": 0,
                "cost": 0,
                "cost_partial": False,
            },
            {
                "day": day,
                "agent": None,
                "project": None,
                "harness": "claude",
                "model": "m1",
                "input": 1,
                "output": 1,
                "cache_read": 0,
                "cache_write": 0,
                "cost": None,
                "cost_partial": False,
            },
        ],
        "coverage": [],
    }
    out = project_read(
        saved,
        now=now,
        zone="Europe/Berlin",
        agent_groups={"alpha-lead": "leads", "beta-keeper": "keepers"},
    )
    assert out["status"] == "ok"
    rows = out["rows"]
    assert isinstance(rows, list)
    got = {(r["agent"], r["project"]): (r["group"], r["cost"], r["cost_partial"]) for r in rows}
    assert got == {
        ("alpha-lead", "proj-a"): ("spore", 0.42, False),
        ("alpha-lead", None): ("leads", 0.5, True),
        ("beta-keeper", None): ("keepers", None, False),
        ("gamma-unlisted", None): (None, 0, False),
        (None, None): (None, None, False),
    }
    saved_rows = saved["rows"]
    assert isinstance(saved_rows, list)
    assert all("group" not in r for r in saved_rows)


@pytest.mark.parametrize(
    "patch",
    [
        {"cost": -0.1},
        {"cost": 10**400},
        {"cost": True},
        {"cost": None, "cost_partial": True},
        {"cost_partial": "yes"},
        {"group": "leads"},
    ],
)
def test_saved_report_rejects_invalid_cost_or_extra_group_key(patch: dict[str, object]) -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    row: dict[str, object] = {
        "day": "2026-03-29",
        "agent": "alpha",
        "project": None,
        "harness": "claude",
        "model": "m1",
        "input": 1,
        "output": 1,
        "cache_read": 0,
        "cache_write": 0,
        "cost": 0.1,
        "cost_partial": False,
        **patch,
    }
    doc = {
        "schema_version": 1,
        "status": "ok",
        "generated_at": 1700000000,
        "zone": "Europe/Berlin",
        "days": ["2026-03-29"],
        "warnings": [],
        "rows": [row],
        "coverage": [],
    }
    out = project_read(doc, now=now, zone="Europe/Berlin")
    assert out["status"] == "unreadable"
    assert out["warnings"] == ["snapshot_unreadable"]
