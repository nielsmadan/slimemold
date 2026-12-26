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


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


def _doc(
    coverage: list[dict[str, object]],
    *,
    day: str = "2026-03-29",
    zone: str = "Europe/Berlin",
    increments: list[dict[str, object]] | None = None,
    observations: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "version": 1,
        "kind": "usage_daily",
        "day": day,
        "zone": zone,
        "filter": None,
        "complete": all(bool(c["complete"]) for c in coverage),
        "excluded_sessions": 0,
        "coverage": coverage,
        "excluded_ids": [],
        "increments": increments or [],
        "observations": observations or [],
        "unallocated": [],
        "unknown_folder_facts": 0,
    }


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


def test_codex_dedup_cached_input_and_never_adds_cumulative() -> None:
    day = "2026-03-29"
    ts1 = _ms("2026-03-29T00:30:00+01:00")
    ts1_repeat = _ms("2026-03-29T00:30:01+01:00")
    ts2 = _ms("2026-03-29T23:30:00+02:00")
    src = "/synthetic/codex/sessions/2026/03/29/rollout-a.jsonl"
    src_copy = "/synthetic/codex/archived_sessions/rollout-a.jsonl"

    doc = _doc(
        day=day,
        coverage=[
            {
                "harness": "codex",
                "root": "/synthetic/codex",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 2,
                "diagnostics": [],
            }
        ],
        increments=[
            # Turn 1: input_tokens=1000 includes cached_input_tokens=200 => non-overlapping input=800
            {
                "harness": "codex",
                "session_id": "codex-s1",
                "kind": "incremental",
                "native_field": "codex_last_token_usage",
                "native_event_id": None,
                "source": src,
                "record_line": 5,
                "timestamp_ms": ts1,
                "model": "gpt-6.3-astra",
                "folder": "/synthetic/SECRET_FOLDER",
                "tokens": {
                    "input_tokens": 1000,
                    "output_tokens": 110,
                    "cache_read_input_tokens": 200,
                    "cache_write_input_tokens": None,
                    "reasoning_output_tokens": 40,
                    "total_tokens": 1110,
                },
            },
            # Repeated rate-limit-family snapshot of turn 1 (same cumulative total)
            {
                "harness": "codex",
                "session_id": "codex-s1",
                "kind": "incremental",
                "native_field": "codex_last_token_usage",
                "native_event_id": None,
                "source": src,
                "record_line": 6,
                "timestamp_ms": ts1_repeat,
                "model": "gpt-6.3-astra",
                "tokens": {
                    "input_tokens": 1000,
                    "output_tokens": 110,
                    "cache_read_input_tokens": 200,
                    "cache_write_input_tokens": None,
                    "reasoning_output_tokens": 40,
                    "total_tokens": 1110,
                },
            },
            # Archived copy of turn 1
            {
                "harness": "codex",
                "session_id": "codex-s1",
                "kind": "incremental",
                "native_field": "codex_last_token_usage",
                "native_event_id": None,
                "source": src_copy,
                "record_line": 5,
                "timestamp_ms": ts1,
                "model": "gpt-6.3-astra",
                "tokens": {
                    "input_tokens": 1000,
                    "output_tokens": 110,
                    "cache_read_input_tokens": 200,
                    "cache_write_input_tokens": None,
                    "reasoning_output_tokens": 40,
                    "total_tokens": 1110,
                },
            },
            # Turn 2: cumulative total advances => MUST count
            {
                "harness": "codex",
                "session_id": "codex-s1",
                "kind": "incremental",
                "native_field": "codex_last_token_usage",
                "native_event_id": None,
                "source": src,
                "record_line": 10,
                "timestamp_ms": ts2,
                "model": "gpt-6.3-astra",
                "tokens": {
                    "input_tokens": 500,
                    "output_tokens": 50,
                    "cache_read_input_tokens": 100,
                    "cache_write_input_tokens": 0,
                    "reasoning_output_tokens": 10,
                    "total_tokens": 550,
                },
            },
        ],
        observations=[
            {
                "harness": "codex",
                "session_id": "codex-s1",
                "kind": "cumulative",
                "native_field": "codex_total_token_usage",
                "source": src,
                "record_line": 5,
                "timestamp_ms": ts1,
                "tokens": {
                    "input_tokens": 1000,
                    "output_tokens": 110,
                    "cache_read_input_tokens": 200,
                },
            },
            {
                "harness": "codex",
                "session_id": "codex-s1",
                "kind": "cumulative",
                "native_field": "codex_total_token_usage",
                "source": src,
                "record_line": 6,
                "timestamp_ms": ts1_repeat,
                "tokens": {
                    "input_tokens": 1000,
                    "output_tokens": 110,
                    "cache_read_input_tokens": 200,
                },
            },
            {
                "harness": "codex",
                "session_id": "codex-s1",
                "kind": "cumulative",
                "native_field": "codex_total_token_usage",
                "source": src_copy,
                "record_line": 5,
                "timestamp_ms": ts1,
                "tokens": {
                    "input_tokens": 1000,
                    "output_tokens": 110,
                    "cache_read_input_tokens": 200,
                },
            },
            {
                "harness": "codex",
                "session_id": "codex-s1",
                "kind": "cumulative",
                "native_field": "codex_total_token_usage",
                "source": src,
                "record_line": 10,
                "timestamp_ms": ts2,
                "tokens": {
                    "input_tokens": 1500,
                    "output_tokens": 160,
                    "cache_read_input_tokens": 300,
                },
            },
        ],
    )

    attr = AttributionTable({("codex", "codex-s1"): Attribution("alpha-lead", "proj-a")})
    proj = project_day(doc, day=day, zone="Europe/Berlin", harnesses=["codex"], attribution=attr)
    assert proj.coverage == [
        {
            "day": day,
            "harness": "codex",
            "complete": True,
            "reason": None,
            "excluded_sessions": 2,
        }
    ]
    assert proj.rows == [
        {
            "day": day,
            "agent": "alpha-lead",
            "project": "proj-a",
            "harness": "codex",
            "model": "gpt-6.3-astra",
            "input": 1200,  # (1000 - 200) + (500 - 100)
            "output": 160,  # 110 + 50
            "cache_read": 300,  # 200 + 100
            "cache_write": 0,
            "cost": None,
            "cost_partial": False,
        }
    ]


def test_claude_streaming_and_fork_dedup_plus_pi_and_antigravity_partial() -> None:
    day = "2026-03-29"
    ts = _ms("2026-03-29T12:00:00+02:00")
    doc = _doc(
        day=day,
        coverage=[
            {
                "harness": "antigravity",
                "root": "/synthetic/ag",
                "admission": "exclusive",
                "complete": False,
                "excluded_sessions": None,
                "diagnostics": [
                    {"code": "missing_usage", "source": "/secret/path", "record_line": 3}
                ],
            },
            {
                "harness": "claude",
                "root": "/synthetic/claude",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 1,
                "diagnostics": [],
            },
            {
                "harness": "pi",
                "root": "/synthetic/pi",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 0,
                "diagnostics": [],
            },
        ],
        increments=[
            # Claude streaming block 1 then final block 2 for same message.id
            {
                "harness": "claude",
                "session_id": "cl-1",
                "kind": "incremental",
                "native_field": "claude_message_usage",
                "native_event_id": "msg_1",
                "source": "/synthetic/claude/a.jsonl",
                "record_line": 2,
                "timestamp_ms": ts,
                "model": "claude-opus-5-6",
                "tokens": {
                    "input_tokens": 100,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 40,
                    "cache_write_input_tokens": 20,
                    "cache_write_5m_input_tokens": 15,
                    "cache_write_1h_input_tokens": 5,
                },
            },
            {
                "harness": "claude",
                "session_id": "cl-1",
                "kind": "incremental",
                "native_field": "claude_message_usage",
                "native_event_id": "msg_1",
                "source": "/synthetic/claude/a.jsonl",
                "record_line": 3,
                "timestamp_ms": ts,
                "model": "claude-opus-5-6",
                "tokens": {
                    "input_tokens": 100,
                    "output_tokens": 55,
                    "cache_read_input_tokens": 40,
                    "cache_write_input_tokens": 20,
                },
            },
            # Copied message.id in a forked transcript must NOT double-count
            {
                "harness": "claude",
                "session_id": "cl-fork",
                "kind": "incremental",
                "native_field": "claude_message_usage",
                "native_event_id": "msg_1",
                "source": "/synthetic/claude/b.jsonl",
                "record_line": 2,
                "timestamp_ms": ts,
                "model": "claude-opus-5-6",
                "tokens": {
                    "input_tokens": 100,
                    "output_tokens": 55,
                    "cache_read_input_tokens": 40,
                    "cache_write_input_tokens": 20,
                },
            },
            # Pi message + duplicate entry id + compaction entry
            {
                "harness": "pi",
                "session_id": "pi-1",
                "kind": "incremental",
                "native_field": "pi_message_usage",
                "native_event_id": "e1",
                "source": "/synthetic/pi/p1.jsonl",
                "record_line": 4,
                "timestamp_ms": ts,
                "model": "anthropic/claude-sonnet-4-5",
                "tokens": {
                    "input_tokens": 30,
                    "output_tokens": 12,
                    "cache_read_input_tokens": 90,
                    "cache_write_input_tokens": 10,
                    "cache_write_1h_input_tokens": 10,
                    "reasoning_output_tokens": 4,
                },
            },
            {
                "harness": "pi",
                "session_id": "pi-1",
                "kind": "incremental",
                "native_field": "pi_message_usage",
                "native_event_id": "e1",
                "source": "/synthetic/pi/p2.jsonl",
                "record_line": 4,
                "timestamp_ms": ts,
                "model": "anthropic/claude-sonnet-4-5",
                "tokens": {
                    "input_tokens": 30,
                    "output_tokens": 12,
                    "cache_read_input_tokens": 90,
                    "cache_write_input_tokens": 10,
                },
            },
            # Antigravity keeps valid numbers even when missing_usage marks it incomplete
            {
                "harness": "antigravity",
                "session_id": "ag-unknown",
                "kind": "incremental",
                "native_field": "antigravity_planner_response_usage",
                "native_event_id": "1",
                "source": "/synthetic/ag/brain/ag-unknown/.system_generated/logs/transcript.jsonl",
                "record_line": 2,
                "timestamp_ms": ts,
                "model": "/bad/path/model",
                "tokens": {
                    "input_tokens": 120,
                    "output_tokens": 15,
                    "cache_read_input_tokens": 30,
                    "cache_write_input_tokens": None,
                },
            },
        ],
    )
    attr = AttributionTable({("claude", "cl-1"): Attribution("alpha-lead", None)})
    proj = project_day(
        doc,
        day=day,
        zone="Europe/Berlin",
        harnesses=["antigravity", "claude", "pi"],
        attribution=attr,
    )
    assert proj.coverage == [
        {
            "day": day,
            "harness": "antigravity",
            "complete": False,
            "reason": "missing_usage",
            "excluded_sessions": None,
        },
        {
            "day": day,
            "harness": "claude",
            "complete": True,
            "reason": None,
            "excluded_sessions": 1,
        },
        {
            "day": day,
            "harness": "pi",
            "complete": True,
            "reason": None,
            "excluded_sessions": 0,
        },
    ]
    assert proj.rows == [
        {
            "day": day,
            "agent": None,
            "project": None,
            "harness": "antigravity",
            "model": None,
            "input": 120,
            "output": 15,
            "cache_read": 30,
            "cache_write": 0,
            "cost": None,
            "cost_partial": False,
        },
        {
            "day": day,
            "agent": "alpha-lead",
            "project": None,
            "harness": "claude",
            "model": "claude-opus-5-6",
            "input": 100,
            "output": 55,
            "cache_read": 40,
            "cache_write": 20,
            "cost": None,
            "cost_partial": False,
        },
        {
            "day": day,
            "agent": None,
            "project": None,
            "harness": "pi",
            "model": "anthropic/claude-sonnet-4-5",
            "input": 30,
            "output": 12,
            "cache_read": 90,
            "cache_write": 10,
            "cost": None,
            "cost_partial": False,
        },
    ]


def test_retention_trim_stale_and_visible_states() -> None:
    now1 = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    proj1 = project_day(
        _doc(
            day="2026-03-29",
            coverage=[
                {
                    "harness": "claude",
                    "root": "/synthetic/claude",
                    "admission": "exclusive",
                    "complete": True,
                    "excluded_sessions": 0,
                    "diagnostics": [],
                }
            ],
        ),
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


def test_export_errors_and_codex_invalid_cached_input() -> None:
    day = "2026-03-29"
    ts = _ms("2026-03-29T12:00:00+02:00")
    bad_codex = _doc(
        day=day,
        coverage=[
            {
                "harness": "codex",
                "root": "/synthetic/codex",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 0,
                "diagnostics": [],
            }
        ],
        increments=[
            {
                "harness": "codex",
                "session_id": "c1",
                "kind": "incremental",
                "native_field": "codex_last_token_usage",
                "source": "/synthetic/codex/r.jsonl",
                "record_line": 2,
                "timestamp_ms": ts,
                "tokens": {"input_tokens": 10, "cache_read_input_tokens": 50, "output_tokens": 5},
            }
        ],
    )
    proj = project_day(
        bad_codex,
        day=day,
        zone="Europe/Berlin",
        harnesses=["codex"],
        attribution=AttributionTable({}),
    )
    assert proj.rows == []
    assert proj.coverage[0]["complete"] is False
    assert proj.coverage[0]["reason"] == "invalid_usage"

    with pytest.raises(ExportError):
        project_day(
            {"version": 2, "kind": "usage_daily"},
            day=day,
            zone="Europe/Berlin",
            harnesses=["codex"],
            attribution=AttributionTable({}),
        )


def test_berlin_dst_boundary_in_project_day_and_unallocated_and_cumulative_only() -> None:
    day = "2026-03-29"
    # 2026-03-29T21:59:59Z is 23:59:59+02:00 Berlin (on 2026-03-29)
    # 2026-03-29T22:00:00Z is 00:00:00+02:00 Berlin (on 2026-03-30 -> rejected!)
    in_day = _ms("2026-03-29T21:59:59Z")
    next_day = _ms("2026-03-29T22:00:00Z")
    doc = _doc(
        [
            {
                "harness": "claude",
                "root": "/synthetic/claude",
                "admission": "exclusive",
                "complete": True,
                "diagnostics": [],  # omitted excluded_sessions defaults to 0
            },
            {
                "harness": "codex",
                "root": "/synthetic/codex",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 0,
                "diagnostics": [],
            },
            {
                "harness": "pi",
                "root": "/synthetic/pi",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 0,
                "diagnostics": [],
            },
        ],
        day=day,
        increments=[
            {
                "harness": "claude",
                "session_id": "s1",
                "kind": "incremental",
                "native_field": "claude_message_usage",
                "native_event_id": "m1",
                "source": "/synthetic/claude/a.jsonl",
                "record_line": 2,
                "timestamp_ms": in_day,
                "model": "claude-opus-5-6",
                "tokens": {"input_tokens": 50, "output_tokens": 10},
            },
            {
                "harness": "claude",
                "session_id": "s1",
                "kind": "incremental",
                "native_field": "claude_message_usage",
                "native_event_id": "m2",
                "source": "/synthetic/claude/a.jsonl",
                "record_line": 3,
                "timestamp_ms": next_day,
                "model": "claude-opus-5-6",
                "tokens": {"input_tokens": 999, "output_tokens": 999},
            },
        ],
        observations=[
            {
                "harness": "codex",
                "session_id": "cx1",
                "kind": "cumulative",
                "native_field": "codex_total_token_usage",
                "source": "/synthetic/codex/r.jsonl",
                "record_line": 7,
                "timestamp_ms": in_day,
                "tokens": {"input_tokens": 400, "output_tokens": 20},
            }
        ],
    )
    doc["unallocated"] = [
        {"harness": "pi", "kind": "whole_session", "tokens": {"input_tokens": 77}}
    ]
    proj = project_day(
        doc,
        day=day,
        zone="Europe/Berlin",
        harnesses=["claude", "codex", "pi"],
        attribution=AttributionTable({}),
    )
    assert len(proj.rows) == 1
    assert proj.rows[0]["harness"] == "claude"
    assert proj.rows[0]["input"] == 50
    cov = {c["harness"]: c for c in proj.coverage}
    assert cov["claude"] == {
        "day": day,
        "harness": "claude",
        "complete": False,
        "reason": "invalid_timestamp",
        "excluded_sessions": 0,
    }
    assert cov["codex"]["reason"] == "cumulative_only"
    assert cov["pi"]["reason"] == "unallocated_facts"


def test_top_level_incomplete_multi_root_and_codex_null_input_with_cached() -> None:
    day = "2026-03-29"
    ts = _ms("2026-03-29T12:00:00+02:00")
    # Multi-root coverage merges excluded_sessions (int + None => None) and respects root_counts
    doc = _doc(
        [
            {
                "harness": "codex",
                "root": "/synthetic/codex-1",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 2,
                "diagnostics": [],
            },
            {
                "harness": "codex",
                "root": "/synthetic/codex-2",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": None,
                "diagnostics": [],
            },
        ],
        day=day,
        increments=[
            # input_tokens is None while cache_read > 0 => invalid_usage
            {
                "harness": "codex",
                "session_id": "c1",
                "kind": "incremental",
                "native_field": "codex_last_token_usage",
                "source": "/synthetic/codex-1/r.jsonl",
                "record_line": 2,
                "timestamp_ms": ts,
                "tokens": {"input_tokens": None, "cache_read_input_tokens": 10, "output_tokens": 5},
            }
        ],
    )
    proj = project_day(
        doc,
        day=day,
        zone="Europe/Berlin",
        harnesses=["codex"],
        attribution=AttributionTable({}),
        root_counts={"codex": 2},
    )
    assert proj.rows == []
    assert proj.coverage == [
        {
            "day": day,
            "harness": "codex",
            "complete": False,
            "reason": "invalid_usage",
            "excluded_sessions": None,
        }
    ]

    with pytest.raises(ExportError):
        project_day(
            doc,
            day=day,
            zone="Europe/Berlin",
            harnesses=["codex"],
            attribution=AttributionTable({}),
            root_counts={"codex": 1},
        )

    # Top-level complete=False with clean per-source coverage still fails closed
    incomplete_top = _doc(
        [
            {
                "harness": "claude",
                "root": "/synthetic/claude",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 0,
                "diagnostics": [],
            }
        ],
        day=day,
    )
    incomplete_top["complete"] = False
    proj_top = project_day(
        incomplete_top,
        day=day,
        zone="Europe/Berlin",
        harnesses=["claude"],
        attribution=AttributionTable({}),
    )
    assert proj_top.coverage[0]["complete"] is False
    assert proj_top.coverage[0]["reason"] == "incomplete"


def test_real_gaps_take_precedence_over_missing_usage() -> None:
    day = "2026-03-29"
    ts = _ms("2026-03-29T12:00:00+02:00")
    doc = _doc(
        [
            {
                "harness": "antigravity",
                "root": "/synthetic/ag",
                "admission": "exclusive",
                "complete": False,
                "excluded_sessions": 0,
                "diagnostics": [
                    {"code": "missing_usage", "source": None, "record_line": 2},
                    {"code": "missing_usage", "source": None, "record_line": 3},
                ],
            },
            {
                "harness": "pi",
                "root": "/synthetic/pi",
                "admission": "exclusive",
                "complete": False,
                "excluded_sessions": 0,
                "diagnostics": [{"code": "missing_usage", "source": None, "record_line": 2}],
            },
        ],
        day=day,
        increments=[
            {
                "harness": "antigravity",
                "session_id": "ag-1",
                "kind": "incremental",
                "native_field": "antigravity_planner_response_usage",
                "native_event_id": "1",
                "source": "/synthetic/ag/brain/ag-1/.system_generated/logs/transcript.jsonl",
                "record_line": 1,
                "timestamp_ms": ts,
                "model": "gemini-4-neon-high",
                "tokens": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 10},
            }
        ],
    )
    doc["unallocated"] = [{"harness": "pi", "kind": "whole_session", "tokens": {"input_tokens": 5}}]
    proj = project_day(
        doc,
        day=day,
        zone="Europe/Berlin",
        harnesses=["antigravity", "pi"],
        attribution=AttributionTable({}),
    )
    cov = {c["harness"]: c for c in proj.coverage}
    assert cov["antigravity"] == {
        "day": day,
        "harness": "antigravity",
        "complete": False,
        "reason": "missing_usage",
        "excluded_sessions": 0,
    }
    assert cov["pi"]["reason"] == "unallocated_facts"
    assert proj.rows[0]["input"] == 100


def test_attribution_incomplete_clears_on_clean_refresh_and_age_out() -> None:
    day1 = "2026-03-01"
    day2 = "2026-03-02"
    day32 = "2026-04-01"

    def _cov() -> list[dict[str, object]]:
        return [
            {
                "harness": "claude",
                "root": "/synthetic/claude",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 0,
                "diagnostics": [],
            }
        ]

    p1 = project_day(
        _doc(_cov(), day=day1),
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
        _doc(_cov(), day=day2),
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
        _doc(_cov(), day=day32),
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

    # Unhashable harness in unallocated raises ExportError rather than TypeError
    bad_export = _doc(
        [
            {
                "harness": "claude",
                "root": "/synthetic/claude",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 0,
                "diagnostics": [],
            }
        ],
        day="2026-03-29",
    )
    bad_export["unallocated"] = [{"harness": ["bad"]}]
    with pytest.raises(ExportError):
        project_day(
            bad_export,
            day="2026-03-29",
            zone="Europe/Berlin",
            harnesses=["claude"],
            attribution=AttributionTable({}),
        )


def test_zone_change_in_merge_day_and_project_read() -> None:
    now = datetime(2026, 3, 30, 7, 0, tzinfo=ZoneInfo("UTC"))
    berlin = project_day(
        _doc(
            [
                {
                    "harness": "claude",
                    "root": "/synthetic/claude",
                    "admission": "exclusive",
                    "complete": True,
                    "excluded_sessions": 0,
                    "diagnostics": [],
                }
            ],
            day="2026-03-28",
        ),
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
    utc_doc = _doc(
        [
            {
                "harness": "claude",
                "root": "/synthetic/claude",
                "admission": "exclusive",
                "complete": True,
                "excluded_sessions": 0,
                "diagnostics": [],
            }
        ],
        day="2026-03-29",
    )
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
