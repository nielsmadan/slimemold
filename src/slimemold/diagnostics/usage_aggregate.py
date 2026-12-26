import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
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
REASON_PRIORITY = (
    "source_unavailable",
    "invalid_root",
    "unsafe_path",
    "unsupported_harness",
    "unsupported_format",
    "excluded",
    "mixed_or_unknown",
    "conflicting_admission",
    "source_changed",
    "malformed_record",
    "incomplete_record",
    "missing_session_id",
    "invalid_timestamp",
    "invalid_usage",
    "unallocated_facts",
    "cumulative_only",
    "incomplete",
    # Must stay last: any real gap takes precedence over missing_usage ("some answers have no figures").
    "missing_usage",
)
REASONS = frozenset(REASON_PRIORITY)
CLAUDE_FIELDS = frozenset({"claude_message_usage"})
CODEX_INCREMENT_FIELDS = frozenset({"codex_last_token_usage"})
CODEX_CUMULATIVE_FIELDS = frozenset({"codex_total_token_usage"})
PI_FIELDS = frozenset(
    {
        "pi_message_usage",
        "pi_usage_entry",
        "pi_compaction_usage",
        "pi_branch_summary_usage",
        "pi_tool_result_usage",
    }
)
ANTIGRAVITY_FIELDS = frozenset(
    {"antigravity_planner_response_usage", "antigravity_checkpoint_usage"}
)
INCREMENT_FIELDS = {
    "claude": CLAUDE_FIELDS,
    "codex": CODEX_INCREMENT_FIELDS,
    "pi": PI_FIELDS,
    "antigravity": ANTIGRAVITY_FIELDS,
}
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
class _Event:
    harness: str
    session_id: str
    model: str | None
    native_field: str
    native_event_id: str | None
    source: str | None
    record_line: int | None
    timestamp_ms: int
    counts: tuple[int, int, int, int]
    raw_signature: tuple[int | None, ...]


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


def _nonneg_int(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError("invalid token count")
    return value


def _pick_reason(codes: Collection[str]) -> str | None:
    if not codes:
        return None
    for candidate in REASON_PRIORITY:
        if candidate in codes:
            return candidate
    return "incomplete"


def _on_target_day(timestamp_ms: int, target_day: str, tz: ZoneInfo) -> bool:
    try:
        local = (
            datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=timestamp_ms)
        ).astimezone(tz)
    except (OverflowError, OSError, ValueError):
        return False
    return local.date().isoformat() == target_day


def _parse_coverage(
    doc: Mapping[str, object],
    harnesses: frozenset[str],
    root_counts: Mapping[str, int] | None,
) -> tuple[dict[str, set[str]], dict[str, int | None]]:
    raw = doc.get("coverage")
    if not isinstance(raw, list):
        raise ExportError("coverage must be a list")
    reasons: dict[str, set[str]] = {h: set() for h in harnesses}
    excluded: dict[str, int | None] = dict.fromkeys(harnesses, 0)
    counts: Counter[str] = Counter()
    for item in raw:
        if not isinstance(item, dict):
            raise ExportError("coverage entry must be an object")
        harness = item.get("harness")
        complete = item.get("complete")
        diagnostics = item.get("diagnostics")
        if (
            not isinstance(harness, str)
            or harness not in harnesses
            or type(complete) is not bool
            or not isinstance(diagnostics, list)
        ):
            raise ExportError("invalid coverage entry")
        counts[harness] += 1
        count = item.get("excluded_sessions", 0)
        if count is None:
            excluded[harness] = None
        elif type(count) is int and count >= 0:
            current = excluded[harness]
            if current is not None:
                excluded[harness] = current + count
        else:
            raise ExportError("invalid excluded_sessions count")
        diag_codes = _diagnostic_codes(diagnostics)
        reasons[harness].update(diag_codes)
        if not complete and not diag_codes:
            reasons[harness].add("incomplete")
    if counts.keys() != harnesses:
        raise ExportError("coverage does not match configured harnesses")
    if root_counts is not None and any(counts[h] != root_counts[h] for h in harnesses):
        raise ExportError("coverage root count does not match configured roots")
    return reasons, excluded


def _diagnostic_codes(diagnostics: Sequence[object]) -> set[str]:
    codes: set[str] = set()
    for diag in diagnostics:
        if not isinstance(diag, dict):
            raise ExportError("diagnostic must be an object")
        code = diag.get("code")
        if not isinstance(code, str) or not code:
            raise ExportError("diagnostic missing code")
        codes.add(code if code in REASONS else "incomplete")
    return codes


def _raw_token_signature(tokens: Mapping[str, object]) -> tuple[int | None, ...]:
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_write_input_tokens",
        "cache_write_5m_input_tokens",
        "cache_write_1h_input_tokens",
        "reasoning_output_tokens",
        "image_output_tokens",
        "total_tokens",
    )
    return tuple(_nonneg_int(tokens.get(k)) for k in keys)


def _extract_counts(harness: str, tokens: Mapping[str, object]) -> tuple[int, int, int, int]:
    raw_in = _nonneg_int(tokens.get("input_tokens"))
    out = _nonneg_int(tokens.get("output_tokens")) or 0
    cache_read = _nonneg_int(tokens.get("cache_read_input_tokens")) or 0
    cache_write = _nonneg_int(tokens.get("cache_write_input_tokens")) or 0
    if harness == "codex":
        if raw_in is None:
            if cache_read > 0:
                raise ValueError("cached input exceeds input")
            inp = 0
        else:
            if cache_read > raw_in:
                raise ValueError("cached input exceeds input")
            inp = raw_in - cache_read
        return inp, out, cache_read, cache_write
    return (raw_in or 0), out, cache_read, cache_write


def _index_observations(
    observations: Sequence[object],
    harnesses: frozenset[str],
    target_day: str,
    tz: ZoneInfo,
    reasons: dict[str, set[str]],
) -> dict[tuple[str, int], tuple[int | None, ...]]:
    codex_by_line: dict[tuple[str, int], tuple[int | None, ...]] = {}
    for fact in observations:
        if not isinstance(fact, dict):
            raise ExportError("observation must be an object")
        harness = fact.get("harness")
        if not isinstance(harness, str) or harness not in harnesses:
            raise ExportError("observation has unknown harness")
        native_field = fact.get("native_field")
        if (
            harness != "codex"
            or fact.get("kind") != "cumulative"
            or not isinstance(native_field, str)
            or native_field not in CODEX_CUMULATIVE_FIELDS
        ):
            reasons[harness].add("unsupported_format")
            continue
        ts = fact.get("timestamp_ms")
        if type(ts) is not int or not _on_target_day(ts, target_day, tz):
            reasons["codex"].add("invalid_timestamp")
            continue
        source = fact.get("source")
        line = fact.get("record_line")
        tokens = fact.get("tokens")
        if (
            not isinstance(source, str)
            or not source
            or type(line) is not int
            or line < 1
            or not isinstance(tokens, dict)
        ):
            reasons["codex"].add("invalid_usage")
            continue
        try:
            codex_by_line[source, line] = _raw_token_signature(tokens)
        except ValueError:
            reasons["codex"].add("invalid_usage")
    return codex_by_line


def _increment_error(
    fact: Mapping[str, object], harness: str, target_day: str, tz: ZoneInfo
) -> str | None:
    if fact.get("kind") != "incremental":
        return "unsupported_format"
    field = fact.get("native_field")
    if not isinstance(field, str) or field not in INCREMENT_FIELDS[harness]:
        return "unsupported_format"
    session_id = fact.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return "missing_session_id"
    ts = fact.get("timestamp_ms")
    if type(ts) is not int or not _on_target_day(ts, target_day, tz):
        return "invalid_timestamp"
    if not isinstance(fact.get("tokens"), dict):
        return "invalid_usage"
    return None


def _parse_increment(
    fact: object,
    harnesses: frozenset[str],
    target_day: str,
    tz: ZoneInfo,
    reasons: dict[str, set[str]],
) -> _Event | None:
    if not isinstance(fact, dict):
        raise ExportError("increment must be an object")
    harness = fact.get("harness")
    if not isinstance(harness, str) or harness not in harnesses:
        raise ExportError("increment has unknown harness")
    if error := _increment_error(fact, harness, target_day, tz):
        reasons[harness].add(error)
        return None
    tokens = fact["tokens"]
    if not isinstance(tokens, dict):
        reasons[harness].add("invalid_usage")
        return None
    try:
        counts = _extract_counts(harness, tokens)
        sig = _raw_token_signature(tokens)
    except ValueError:
        reasons[harness].add("invalid_usage")
        return None
    raw_source = fact.get("source")
    source = raw_source if isinstance(raw_source, str) and raw_source else None
    raw_line = fact.get("record_line")
    line = raw_line if type(raw_line) is int and raw_line >= 1 else None
    raw_id = fact.get("native_event_id")
    event_id = raw_id if isinstance(raw_id, str) and raw_id else None
    return _Event(
        harness=harness,
        session_id=str(fact["session_id"]),
        model=sanitize_model(fact.get("model")),
        native_field=str(fact["native_field"]),
        native_event_id=event_id,
        source=source,
        record_line=line,
        timestamp_ms=int(fact["timestamp_ms"]),
        counts=counts,
        raw_signature=sig,
    )


def _event_order(event: _Event) -> tuple[str, int]:
    return (event.source or "", event.record_line or 0)


def _dedupe_claude(events: Sequence[_Event]) -> list[_Event]:
    ordered = sorted(events, key=_event_order)
    by_file_event: dict[tuple[str, str], _Event] = {}
    unkeyed: list[_Event] = []
    seen_lines: set[tuple[str, int]] = set()
    for event in ordered:
        if event.native_event_id is not None:
            # Within one file, the last line carries the final block usage for a message.id.
            by_file_event[event.source or "", event.native_event_id] = event
        elif event.source is not None and event.record_line is not None:
            key = (event.source, event.record_line)
            if key not in seen_lines:
                seen_lines.add(key)
                unkeyed.append(event)
        else:
            unkeyed.append(event)
    chosen: dict[str, _Event] = {}
    for (_source, event_id), event in sorted(by_file_event.items()):
        if event_id not in chosen:
            chosen[event_id] = event
    return [*chosen.values(), *unkeyed]


def _dedupe_codex(
    events: Sequence[_Event],
    obs_by_line: Mapping[tuple[str, int], tuple[int | None, ...]],
) -> tuple[list[_Event], set[tuple[str, int]]]:
    ordered = sorted(events, key=_event_order)
    kept: list[_Event] = []
    matched_lines: set[tuple[str, int]] = set()
    seen_cumulative: set[tuple[object, ...]] = set()
    seen_unpaired: set[tuple[object, ...]] = set()
    for event in ordered:
        obs: tuple[int | None, ...] | None = None
        if event.source is not None and event.record_line is not None:
            line_key = (event.source, event.record_line)
            obs = obs_by_line.get(line_key)
            if obs is not None:
                matched_lines.add(line_key)
        if obs is not None:
            cum_key = (event.session_id, obs, event.raw_signature)
            if cum_key in seen_cumulative:
                continue
            seen_cumulative.add(cum_key)
        else:
            unpaired_key = (event.session_id, event.timestamp_ms, event.raw_signature)
            if unpaired_key in seen_unpaired:
                continue
            seen_unpaired.add(unpaired_key)
        kept.append(event)
    return kept, matched_lines


def _dedupe_by_event_id(events: Sequence[_Event]) -> list[_Event]:
    ordered = sorted(events, key=_event_order)
    kept: list[_Event] = []
    seen_ids: set[tuple[str, str, str]] = set()
    seen_lines: set[tuple[str, int, str]] = set()
    for event in ordered:
        if event.native_event_id is not None:
            key = (event.session_id, event.native_field, event.native_event_id)
            if key in seen_ids:
                continue
            seen_ids.add(key)
        elif event.source is not None and event.record_line is not None:
            line_key = (event.source, event.record_line, event.native_field)
            if line_key in seen_lines:
                continue
            seen_lines.add(line_key)
        kept.append(event)
    return kept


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


def _group_events(
    events: Sequence[_Event], day: str, attribution: AttributionTable
) -> list[dict[str, object]]:
    totals: dict[tuple[str, str | None, str | None, str | None], list[int]] = {}
    for event in events:
        attr: Attribution = attribution.lookup(event.harness, event.session_id)
        key = (event.harness, attr.agent, attr.project, event.model)
        bucket = totals.get(key)
        if bucket is None:
            totals[key] = list(event.counts)
        else:
            for idx, amount in enumerate(event.counts):
                bucket[idx] += amount
    rows: list[dict[str, object]] = [
        {
            "day": day,
            "agent": agent,
            "project": project,
            "harness": harness,
            "model": model,
            "input": counts[0],
            "output": counts[1],
            "cache_read": counts[2],
            "cache_write": counts[3],
            "cost": None,
            "cost_partial": False,
        }
        for (harness, agent, project, model), counts in totals.items()
    ]
    rows.sort(key=_row_sort_key)
    return rows


def _dedupe_all(
    by_harness: Mapping[str, Sequence[_Event]],
    codex_obs: Mapping[tuple[str, int], tuple[int | None, ...]],
    reasons: dict[str, set[str]],
) -> list[_Event]:
    deduped: list[_Event] = []
    if "claude" in by_harness:
        deduped.extend(_dedupe_claude(by_harness["claude"]))
    if "codex" in by_harness:
        codex_kept, matched = _dedupe_codex(by_harness["codex"], codex_obs)
        deduped.extend(codex_kept)
        if codex_obs.keys() - matched:
            reasons["codex"].add("cumulative_only")
    for harness in ("antigravity", "pi"):
        if harness in by_harness:
            deduped.extend(_dedupe_by_event_id(by_harness[harness]))
    return deduped


def _mark_unallocated(
    unallocated: Sequence[object], expected: frozenset[str], reasons: dict[str, set[str]]
) -> None:
    for fact in unallocated:
        if not isinstance(fact, dict):
            raise ExportError("invalid unallocated fact")
        harness = fact.get("harness")
        if not isinstance(harness, str) or harness not in expected:
            raise ExportError("invalid unallocated fact")
        reasons[harness].add("unallocated_facts")


def project_day(  # noqa: PLR0913
    doc: Mapping[str, object],
    *,
    day: str,
    zone: str,
    harnesses: Collection[str],
    attribution: AttributionTable,
    root_counts: Mapping[str, int] | None = None,
) -> DayProjection:
    expected = frozenset(harnesses)
    if not expected or not expected <= HARNESSES:
        raise ExportError("invalid configured harnesses")
    if (
        type(doc.get("version")) is not int
        or doc.get("version") != 1
        or doc.get("kind") != "usage_daily"
        or doc.get("day") != day
        or doc.get("zone") != zone
        or doc.get("filter", "invalid") is not None
        or type(doc.get("complete")) is not bool
    ):
        raise ExportError("unexpected usage_daily envelope")
    increments = doc.get("increments")
    observations = doc.get("observations")
    unallocated = doc.get("unallocated")
    if not (
        isinstance(increments, list)
        and isinstance(observations, list)
        and isinstance(unallocated, list)
    ):
        raise ExportError("missing usage_daily fact arrays")

    tz = ZoneInfo(zone)
    reasons, excluded = _parse_coverage(doc, expected, root_counts)
    _mark_unallocated(unallocated, expected, reasons)

    codex_obs = _index_observations(observations, expected, day, tz, reasons)
    by_harness: dict[str, list[_Event]] = {h: [] for h in expected}
    for fact in increments:
        parsed = _parse_increment(fact, expected, day, tz, reasons)
        if parsed is not None:
            by_harness[parsed.harness].append(parsed)

    deduped = _dedupe_all(by_harness, codex_obs, reasons)
    if doc["complete"] is False and all(not reasons[h] for h in expected):
        for h in expected:
            reasons[h].add("incomplete")

    rows = _group_events(deduped, day, attribution)
    coverage: list[dict[str, object]] = [
        {
            "day": day,
            "harness": h,
            "complete": not reasons[h],
            "reason": _pick_reason(reasons[h]),
            "excluded_sessions": excluded[h],
        }
        for h in sorted(expected)
    ]
    return DayProjection(day=day, zone=zone, rows=rows, coverage=coverage)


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
    if (
        not isinstance(day_val, str)
        or day_val not in days
        or not isinstance(harness, str)
        or harness not in HARNESSES
        or row["cost"] is not None
        or row["cost_partial"] is not False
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
    if attribution_incomplete:
        incomplete_days.add(projection.day)
    days = sorted([*retained_days, projection.day])
    rows = sorted([*kept_rows, *projection.rows], key=_row_sort_key)
    coverage = sorted(
        [*kept_coverage, *projection.coverage],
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


def project_read(
    saved: object,
    *,
    now: datetime,
    zone: str | None,
    override: str | None = None,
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
    rows = sorted([r for r in saved["rows"] if r["day"] in day_set], key=_row_sort_key)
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
