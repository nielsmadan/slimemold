import math
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, TypeGuard, cast
from zoneinfo import ZoneInfo

from slimemold.diagnostics.usage_attribution import Attribution, AttributionTable
from slimemold.diagnostics.usage_config import HARNESSES
from slimemold.runtime.layout import valid_name
from slimemold.sessions.recorded_sessions import SPORE

SCHEMA_VERSION = 1
RETENTION_DAYS = 30
STATUSES = frozenset({"ok", "stale", "missing", "paused", "unconfigured", "unreadable"})
WARNINGS = frozenset(
    {
        "coverage_partial",
        "snapshot_stale",
        "snapshot_missing",
        "snapshot_paused",
        "snapshot_unconfigured",
        "snapshot_unreadable",
        "attribution_incomplete",
        "prior_report_archived",
    }
)
SAVED_WARNINGS = frozenset(
    {"coverage_partial", "snapshot_stale", "attribution_incomplete", "prior_report_archived"}
)
SOURCE_GAP_REASONS = ("source_unavailable", "source_changed")
REASONS = frozenset(
    {
        *SOURCE_GAP_REASONS,
        "invalid_root",
        "unsafe_path",
        "unsupported_harness",
        "unsupported_format",
        "excluded",
        "mixed_or_unknown",
        "conflicting_admission",
        "malformed_record",
        "incomplete_record",
        "missing_session_id",
        "invalid_timestamp",
        "invalid_usage",
        "unallocated_facts",
        "cumulative_only",
        "incomplete",
        "missing_usage",
    }
)
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}")
MAX_MODEL_SLASHES = 2
HEX32_PATTERN = re.compile(r"[0-9a-fA-F]{32}")
UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
TOKEN_KEYS = ("input", "output", "cache_read", "cache_write")
ROW_KEYS = frozenset(
    {"day", "agent", "project", "harness", "model", *TOKEN_KEYS, "cost", "cost_partial"}
)
COVERAGE_KEYS = frozenset({"day", "harness", "complete", "reason", "excluded_sessions"})
ENVELOPE_KEYS = frozenset(
    {"schema_version", "status", "generated_at", "zone", "days", "warnings", "rows", "coverage"}
)
SAVED_OPTIONAL_KEYS = frozenset({"attribution_incomplete_days"})


class ExportError(ValueError):
    pass


@dataclass(frozen=True)
class DayProjection:
    day: str
    zone: str
    rows: list[dict[str, object]]
    coverage: list[dict[str, object]]


def _require_aware(now: datetime) -> None:
    if now.utcoffset() is None:
        raise ValueError("clock must be timezone aware")


def closed_day(now: datetime, zone: str) -> str:
    _require_aware(now)
    return (now.astimezone(ZoneInfo(zone)).date() - timedelta(days=1)).isoformat()


def retention_cutoff(now: datetime, zone: str) -> str:
    _require_aware(now)
    return (now.astimezone(ZoneInfo(zone)).date() - timedelta(days=RETENTION_DAYS)).isoformat()


def validate_target_day(day: str, now: datetime, zone: str) -> str:
    _require_aware(now)
    try:
        parsed = date.fromisoformat(day)
    except ValueError as exc:
        raise ValueError("day must be YYYY-MM-DD") from exc
    if parsed.isoformat() != day:
        raise ValueError("day must be YYYY-MM-DD")
    today = now.astimezone(ZoneInfo(zone)).date()
    if parsed >= today:
        raise ValueError("day must be a closed calendar day")
    if parsed < today - timedelta(days=RETENTION_DAYS):
        raise ValueError("day is outside the 30-day retention window")
    return day


def sanitize_model(value: object) -> str | None:
    if not isinstance(value, str) or not MODEL_PATTERN.fullmatch(value):
        return None
    if (
        ".." in value
        or "//" in value
        or ":/" in value
        or "/./" in value
        or value.endswith(("/", "/."))
        or value.count("/") > MAX_MODEL_SLASHES
        or SPORE.fullmatch(value.lower()) is not None
        or HEX32_PATTERN.fullmatch(value) is not None
        or UUID_PATTERN.fullmatch(value) is not None
    ):
        return None
    return value


def _row_sort_key(row: Mapping[str, object]) -> tuple[object, ...]:
    agent = row["agent"]
    project = row["project"]
    model = row["model"]
    return (
        row["day"],
        row["harness"],
        agent is None,
        agent or "",
        project is None,
        project or "",
        model is None,
        model or "",
    )


@dataclass
class _Bucket:
    counts: dict[str, int]
    costs: list[float]
    any_partial: bool = False
    has_unpriced_tokens: bool = False


def _valid_cost(value: object) -> TypeGuard[int | float]:
    if type(value) is not int and type(value) is not float:
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _parse_total_cost(total: Mapping[str, object]) -> tuple[float | None, bool]:
    raw_cost = total.get("cost")
    if raw_cost is None:
        parsed_cost: float | None = None
    elif _valid_cost(raw_cost):
        parsed_cost = float(raw_cost)
    else:
        raise ExportError("invalid totals cost")
    raw_partial = total.get("cost_partial", False)
    if type(raw_partial) is not bool or (parsed_cost is None and raw_partial):
        raise ExportError("invalid totals cost")
    return parsed_cost, raw_partial


def _bucket_cost(bucket: _Bucket) -> tuple[float | None, bool]:
    if not bucket.costs:
        return None, False
    try:
        cost = math.fsum(bucket.costs)
    except OverflowError as exc:
        raise ExportError("invalid totals cost") from exc
    if not math.isfinite(cost):
        raise ExportError("invalid totals cost")
    return cost, bucket.any_partial or bucket.has_unpriced_tokens


def _group_totals(
    totals: list[object], day: str, harnesses: frozenset[str], attribution: AttributionTable
) -> list[dict[str, object]]:
    grouped: dict[tuple[str, Attribution, str | None], _Bucket] = {}
    for total in totals:
        if not isinstance(total, dict):
            raise ExportError("invalid totals row")
        harness = total.get("harness")
        session = total.get("session_id")
        root = total.get("root_session_id")
        parent = total.get("parent_session_id")
        if (
            not isinstance(harness, str)
            or harness not in harnesses
            or not isinstance(session, str)
            or not session
            or (root is not None and (not isinstance(root, str) or not root))
            or (parent is not None and (not isinstance(parent, str) or not parent))
        ):
            raise ExportError("invalid totals attribution")
        parsed_cost, partial = _parse_total_cost(total)
        attr = attribution.lookup(harness, session, root, parent)
        key = (harness, attr, sanitize_model(total.get("model")))
        bucket = grouped.setdefault(key, _Bucket(dict.fromkeys(TOKEN_KEYS, 0), []))
        row_tokens = 0
        for token in TOKEN_KEYS:
            amount = total.get(token)
            if type(amount) is not int or amount < 0:
                raise ExportError("invalid totals token count")
            bucket.counts[token] += amount
            row_tokens += amount
        if parsed_cost is None:
            if row_tokens > 0:
                bucket.has_unpriced_tokens = True
        else:
            bucket.costs.append(parsed_cost)
            bucket.any_partial = bucket.any_partial or partial
    rows: list[dict[str, object]] = []
    for (harness, attr, model), bucket in grouped.items():
        cost, cost_partial = _bucket_cost(bucket)
        rows.append(
            {
                "day": day,
                "agent": attr.agent,
                "project": attr.project,
                "harness": harness,
                "model": model,
                **bucket.counts,
                "cost": cost,
                "cost_partial": cost_partial,
            }
        )
    return sorted(rows, key=_row_sort_key)


def _coverage_reason(item: Mapping[str, object]) -> str | None:
    complete, reason = item.get("complete"), item.get("reason")
    day_complete = item.get("day_complete")
    day_missing_usage = item.get("day_missing_usage")
    counts = (item.get("undated_gaps"), day_missing_usage, item.get("undated_missing_usage"))
    if (
        not (
            (complete is True and reason is None) or (complete is False and isinstance(reason, str))
        )
        or type(day_complete) is not bool
        or any(type(count) is not int or count < 0 for count in counts)
    ):
        raise ExportError("invalid coverage entry")
    gaps = item.get("gaps")
    if isinstance(gaps, dict):
        for gap in SOURCE_GAP_REASONS:
            count = gaps.get(gap)
            if type(count) is int and count > 0:
                return gap
    if day_complete:
        return "missing_usage" if day_missing_usage else None
    return reason if isinstance(reason, str) and reason in REASONS else "incomplete"


def _project_coverage(
    coverage: list[object], day: str, harnesses: frozenset[str]
) -> list[dict[str, object]]:
    by_harness: dict[str, dict[str, object]] = {}
    for item in coverage:
        if not isinstance(item, dict):
            raise ExportError("invalid coverage entry")
        harness = item.get("harness")
        reason = _coverage_reason(item)
        entry = {
            "day": day,
            "harness": harness,
            "complete": reason is None,
            "reason": reason,
            "excluded_sessions": item.get("excluded_sessions"),
        }
        if (
            not isinstance(harness, str)
            or harness not in harnesses
            or harness in by_harness
            or not COVERAGE_KEYS - {"day"} <= item.keys()
            or not _valid_coverage_item(entry, frozenset({day}))
        ):
            raise ExportError("invalid coverage entry")
        by_harness[harness] = entry
    if by_harness.keys() != harnesses:
        raise ExportError("coverage does not match configured harnesses")
    return [by_harness[harness] for harness in sorted(harnesses)]


def project_day(
    doc: Mapping[str, object],
    *,
    day: str,
    zone: str,
    harnesses: Collection[str],
    attribution: AttributionTable,
) -> DayProjection:
    expected = frozenset(harnesses)
    if not expected or not expected <= HARNESSES:
        raise ExportError("invalid configured harnesses")
    if (
        type(doc.get("version")) is not int
        or doc.get("version") != 1
        or doc.get("kind") != "usage_daily_totals"
        or doc.get("day") != day
        or doc.get("zone") != zone
        or doc.get("filter", "invalid") is not None
        or type(doc.get("complete")) is not bool
    ):
        raise ExportError("unexpected usage_daily_totals envelope")
    totals, coverage = doc.get("totals"), doc.get("coverage")
    if not isinstance(totals, list) or not isinstance(coverage, list):
        raise ExportError("missing totals or coverage")
    return DayProjection(
        day=day,
        zone=zone,
        rows=_group_totals(totals, day, expected, attribution),
        coverage=_project_coverage(coverage, day, expected),
    )


def empty_report(status: str, *, zone: str | None) -> dict[str, object]:
    warning = f"snapshot_{status}"
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "generated_at": None,
        "zone": zone,
        "days": [],
        "warnings": [warning],
        "rows": [],
        "coverage": [],
    }


def _valid_row(row: object, days: frozenset[str]) -> bool:
    if not isinstance(row, dict) or row.keys() != ROW_KEYS:
        return False
    day_val, harness = row["day"], row["harness"]
    cost, cost_partial = row["cost"], row["cost_partial"]
    if (
        not isinstance(day_val, str)
        or day_val not in days
        or not isinstance(harness, str)
        or harness not in HARNESSES
        or (cost is not None and not _valid_cost(cost))
        or type(cost_partial) is not bool
        or (cost is None and cost_partial)
    ):
        return False
    agent, project, model = row["agent"], row["project"], row["model"]
    if agent is not None and (
        not isinstance(agent, str) or not valid_name(agent) or SPORE.fullmatch(agent) is not None
    ):
        return False
    if project is not None and (not isinstance(project, str) or not valid_name(project)):
        return False
    if model is not None and sanitize_model(model) != model:
        return False
    return all(type(row[k]) is int and row[k] >= 0 for k in TOKEN_KEYS)


def _valid_coverage_item(item: object, days: frozenset[str]) -> bool:
    if not isinstance(item, dict) or item.keys() != COVERAGE_KEYS:
        return False
    day_val, harness = item["day"], item["harness"]
    complete, reason, excluded = item["complete"], item["reason"], item["excluded_sessions"]
    if (
        not isinstance(day_val, str)
        or day_val not in days
        or not isinstance(harness, str)
        or harness not in HARNESSES
        or type(complete) is not bool
    ):
        return False
    if complete:
        if reason is not None:
            return False
    elif not isinstance(reason, str) or reason not in REASONS:
        return False
    return excluded is None or (type(excluded) is int and excluded >= 0)


def _valid_dates(raw_days: object) -> list[str] | None:
    if (
        not isinstance(raw_days, list)
        or not raw_days
        or len(raw_days) > RETENTION_DAYS
        or not all(isinstance(d, str) for d in raw_days)
    ):
        return None
    try:
        parsed = [date.fromisoformat(d) for d in raw_days]
    except ValueError:
        return None
    if any(p.isoformat() != s for p, s in zip(parsed, raw_days, strict=True)):
        return None
    if raw_days != sorted(set(raw_days)):
        return None
    return raw_days


def _valid_envelope_header(report: dict[str, Any]) -> bool:
    warnings = report["warnings"]
    return (
        type(report["schema_version"]) is int
        and report["schema_version"] == SCHEMA_VERSION
        and report["status"] in ("ok", "stale")
        and type(report["generated_at"]) is int
        and report["generated_at"] >= 0
        and isinstance(report["zone"], str)
        and isinstance(warnings, list)
        and all(isinstance(w, str) and w in SAVED_WARNINGS for w in warnings)
        and len(warnings) == len(set(warnings))
    )


def _valid_attr_incomplete_days(report: dict[str, Any], day_set: frozenset[str]) -> bool:
    if "attribution_incomplete_days" not in report:
        return True
    raw = report["attribution_incomplete_days"]
    return (
        isinstance(raw, list)
        and all(isinstance(d, str) and d in day_set for d in raw)
        and raw == sorted(set(raw))
    )


def is_valid_saved_report(report: object) -> bool:
    if not isinstance(report, dict):
        return False
    if not (ENVELOPE_KEYS <= report.keys() <= ENVELOPE_KEYS | SAVED_OPTIONAL_KEYS):
        return False
    if not _valid_envelope_header(report):
        return False
    days = _valid_dates(report["days"])
    rows, coverage = report["rows"], report["coverage"]
    if days is None or not isinstance(rows, list) or not isinstance(coverage, list):
        return False
    day_set = frozenset(days)
    if (
        not _valid_attr_incomplete_days(report, day_set)
        or not all(_valid_row(r, day_set) for r in rows)
        or not all(_valid_coverage_item(c, day_set) for c in coverage)
    ):
        return False
    cov_keys = [(c["day"], c["harness"]) for c in coverage]
    row_keys = [(r["day"], r["harness"], r["agent"], r["project"], r["model"]) for r in rows]
    return len(cov_keys) == len(set(cov_keys)) and len(row_keys) == len(set(row_keys))


def _compute_warnings(
    coverage: Sequence[Mapping[str, object]],
    *,
    stale: bool,
    attribution_incomplete: bool,
    prior_report_archived: bool = False,
) -> list[str]:
    warnings: list[str] = []
    if any(not bool(c["complete"]) for c in coverage):
        warnings.append("coverage_partial")
    if attribution_incomplete:
        warnings.append("attribution_incomplete")
    if prior_report_archived:
        warnings.append("prior_report_archived")
    if stale:
        warnings.append("snapshot_stale")
    return warnings


def _saved_attr_incomplete_days(saved: Mapping[str, Any], retained: frozenset[str]) -> set[str]:
    raw = saved.get("attribution_incomplete_days")
    if isinstance(raw, list):
        return {d for d in raw if isinstance(d, str) and d in retained}
    if "attribution_incomplete" in saved["warnings"]:
        return set(retained)
    return set()


def _token_totals_by_harness(rows: Sequence[Mapping[str, object]]) -> Counter[object]:
    totals: Counter[object] = Counter()
    for row in rows:
        totals[row["harness"]] += sum(cast(int, row[token]) for token in TOKEN_KEYS)
    return totals


def merge_day(
    previous: dict[str, Any] | None,
    projection: DayProjection,
    *,
    now: datetime,
    attribution_incomplete: bool = False,
    prior_report_archived: bool = False,
) -> dict[str, object]:
    _require_aware(now)
    yesterday = closed_day(now, projection.zone)
    cutoff = retention_cutoff(now, projection.zone)
    today = now.astimezone(ZoneInfo(projection.zone)).date().isoformat()
    retained_days: list[str] = []
    kept_rows: list[dict[str, object]] = []
    kept_coverage: list[dict[str, object]] = []
    incomplete_days: set[str] = set()
    incoming_rows = projection.rows
    incoming_coverage = projection.coverage
    if (
        previous is not None
        and is_valid_saved_report(previous)
        and previous["zone"] == projection.zone
    ):
        retained_days = [d for d in previous["days"] if cutoff <= d < today and d != projection.day]
        retained_set = frozenset(retained_days)
        kept_rows = [r for r in previous["rows"] if r["day"] in retained_set]
        kept_coverage = [c for c in previous["coverage"] if c["day"] in retained_set]
        incomplete_days = _saved_attr_incomplete_days(previous, retained_set)
        source_gap_harnesses = {
            c["harness"] for c in projection.coverage if c["reason"] in SOURCE_GAP_REASONS
        }
        if source_gap_harnesses:
            clean_coverage = [
                c
                for c in previous["coverage"]
                if c["day"] == projection.day
                and c["harness"] in source_gap_harnesses
                and c["reason"] not in SOURCE_GAP_REASONS
            ]
            clean_harnesses = {c["harness"] for c in clean_coverage}
            kept_coverage.extend(clean_coverage)
            incoming_coverage = [
                c for c in incoming_coverage if c["harness"] not in clean_harnesses
            ]
            prior_rows = [r for r in previous["rows"] if r["day"] == projection.day]
            prior_totals = _token_totals_by_harness(prior_rows)
            new_totals = _token_totals_by_harness(incoming_rows)
            keep_harnesses = clean_harnesses | {
                h for h in source_gap_harnesses if prior_totals[h] > new_totals[h]
            }
            kept_rows.extend(r for r in prior_rows if r["harness"] in keep_harnesses)
            incoming_rows = [r for r in incoming_rows if r["harness"] not in keep_harnesses]
            if keep_harnesses:
                incomplete_days.update(
                    _saved_attr_incomplete_days(previous, frozenset({projection.day}))
                )
    if attribution_incomplete:
        incomplete_days.add(projection.day)
    days = sorted([*retained_days, projection.day])
    rows = sorted([*kept_rows, *incoming_rows], key=_row_sort_key)
    coverage = sorted(
        [*kept_coverage, *incoming_coverage],
        key=lambda c: (str(c["day"]), str(c["harness"])),
    )
    stale = yesterday not in days
    warnings = _compute_warnings(
        coverage,
        stale=stale,
        attribution_incomplete=bool(incomplete_days),
        prior_report_archived=prior_report_archived,
    )
    result: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "status": "stale" if stale else "ok",
        "generated_at": int(now.timestamp()),
        "zone": projection.zone,
        "days": days,
        "warnings": warnings,
        "rows": rows,
        "coverage": coverage,
    }
    if incomplete_days:
        result["attribution_incomplete_days"] = sorted(incomplete_days)
    return result


def _row_group(
    row: Mapping[str, object], agent_groups: Mapping[str, str] | None = None
) -> str | None:
    agent = row.get("agent")
    if not isinstance(agent, str):
        return None
    if row.get("project") is not None:
        return "spore"
    return agent_groups.get(agent) if agent_groups is not None else None


def project_read(
    saved: object,
    *,
    now: datetime,
    zone: str | None,
    override: str | None = None,
    agent_groups: Mapping[str, str] | None = None,
) -> dict[str, object]:
    _require_aware(now)
    if override is not None:
        return empty_report(override, zone=None if override == "unconfigured" else zone)
    if saved is None or zone is None:
        return empty_report("missing", zone=zone)
    if not isinstance(saved, dict) or not is_valid_saved_report(saved):
        return empty_report("unreadable", zone=zone)
    if saved["zone"] != zone:
        return empty_report("missing", zone=zone)
    cutoff = retention_cutoff(now, zone)
    today = now.astimezone(ZoneInfo(zone)).date().isoformat()
    yesterday = closed_day(now, zone)
    days = [d for d in saved["days"] if cutoff <= d < today]
    if not days:
        return empty_report("missing", zone=zone)
    day_set = frozenset(days)
    rows = [
        {
            "day": r["day"],
            "agent": r["agent"],
            "group": _row_group(r, agent_groups),
            "project": r["project"],
            "harness": r["harness"],
            "model": r["model"],
            "input": r["input"],
            "output": r["output"],
            "cache_read": r["cache_read"],
            "cache_write": r["cache_write"],
            "cost": r["cost"],
            "cost_partial": r["cost_partial"],
        }
        for r in sorted((r for r in saved["rows"] if r["day"] in day_set), key=_row_sort_key)
    ]
    coverage = sorted(
        [c for c in saved["coverage"] if c["day"] in day_set],
        key=lambda c: (str(c["day"]), str(c["harness"])),
    )
    stale = yesterday not in day_set
    incomplete_days = _saved_attr_incomplete_days(saved, day_set)
    warnings = _compute_warnings(
        coverage,
        stale=stale,
        attribution_incomplete=bool(incomplete_days),
        prior_report_archived="prior_report_archived" in saved["warnings"],
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "stale" if stale else "ok",
        "generated_at": saved["generated_at"],
        "zone": zone,
        "days": days,
        "warnings": warnings,
        "rows": rows,
        "coverage": coverage,
    }
