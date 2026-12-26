"""Fixture-only daily usage projection; not connected to a live reader or CLI."""

import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Europe/Berlin")
BUDGET = 1_000_000
RETENTION = 30
DEADLINE_SECONDS = 5.0
HARNESS = frozenset({"claude", "codex", "pi"})
FIELDS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_read": "cache_read_input_tokens",
    "cache_write": "cache_write_input_tokens",
}
NATIVE = {"claude": "claude_message_usage", "pi": "pi_message_usage"}
State = Literal["eligible", "paused", "refused"]
Reader = Callable[[str, int, float], bytes]


class BatchRefused(Exception):
    pass


@dataclass(frozen=True)
class Scope:
    identity: int
    state: State
    harnesses: frozenset[str]
    agents: frozenset[str]
    projects: frozenset[str]
    models: frozenset[str]


@dataclass(frozen=True)
class Binding:
    harness: str
    session_id: str
    agent: str
    project: str


def _day(now: datetime) -> str:
    if now.utcoffset() is None:
        raise ValueError("clock must be timezone aware")
    return (now.astimezone(ZONE).date() - timedelta(days=1)).isoformat()


def _empty(day: str, scope: Scope, reason: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "zone": str(ZONE),
        "generated_at": None,
        "days": [day],
        "rows": [],
        "coverage": [
            {"day": day, "harness": h, "complete": False, "reason": reason}
            for h in sorted(scope.harnesses & HARNESS)
        ],
        "warnings": ["snapshot_" + reason],
    }


def _scope_valid(scope: Scope) -> bool:
    return (
        type(scope.identity) is int
        and scope.identity >= 0
        and bool(scope.harnesses)
        and scope.harnesses <= HARNESS
        and scope.state in ("eligible", "paused", "refused")
    )


def _save(path: Path, scope: Scope, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"scope": scope.identity, "report": report}, separators=(",", ":"))
    if len(payload.encode("utf-8")) > BUDGET:
        raise OSError("report exceeds fixture budget")
    name = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as file:
            name = file.name
            file.write(payload)
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def _load(path: Path, scope: Scope, day: str) -> dict[str, Any]:
    try:
        with path.open("rb") as file:
            data = file.read(BUDGET + 1)
        if len(data) > BUDGET:
            raise ValueError
        envelope = json.loads(data)
        if not isinstance(envelope, dict) or set(envelope) != {"scope", "report"}:
            raise ValueError
        if type(envelope["scope"]) is not int or envelope["scope"] != scope.identity:
            return _empty(day, scope, "refused")
        report = envelope["report"]
        if not _valid_report(report, scope, day):
            raise ValueError
        return report  # type: ignore[no-any-return]
    except FileNotFoundError:
        return _empty(day, scope, "missing")
    except (OSError, ValueError, TypeError, KeyError, RecursionError, UnicodeDecodeError):
        return _empty(day, scope, "unreadable")


def _valid_report(report: Any, scope: Scope, today: str) -> bool:
    if not isinstance(report, dict) or set(report) != {
        "schema_version",
        "zone",
        "generated_at",
        "days",
        "rows",
        "coverage",
        "warnings",
    }:
        return False
    stamp, days, rows, coverage, warnings = (
        report[k] for k in ("generated_at", "days", "rows", "coverage", "warnings")
    )
    if (
        type(report["schema_version"]) is not int
        or report["schema_version"] != 1
        or report["zone"] != str(ZONE)
        or (stamp is not None and (type(stamp) is not int or stamp < 0))
    ):
        return False
    if (
        not isinstance(days, list)
        or not days
        or len(days) > RETENTION
        or not all(isinstance(d, str) for d in days)
    ):
        return False
    try:
        dates = [date.fromisoformat(d) for d in days]
        end = date.fromisoformat(today)
        valid_dates = all(
            d.isoformat() == s and d <= end for d, s in zip(dates, days, strict=True)
        ) and days == sorted(set(days))
    except ValueError:
        valid_dates = False
    if (
        not isinstance(rows, list)
        or not isinstance(coverage, list)
        or not isinstance(warnings, list)
        or any(
            w
            not in (
                "coverage_partial",
                "snapshot_missing",
                "snapshot_paused",
                "snapshot_refused",
                "snapshot_unreadable",
                "snapshot_stale",
            )
            for w in warnings
        )
    ):
        return False
    return (
        valid_dates
        and (
            (
                stamp is not None
                and len(warnings) == len(set(warnings))
                and all(w in ("coverage_partial", "snapshot_stale") for w in warnings)
                and all(
                    isinstance(c, dict)
                    and c.get("reason") in (None, "partial", "unsupported")
                    and (
                        c.get("harness") in NATIVE
                        or (c.get("complete") is False and c.get("reason") == "unsupported")
                    )
                    for c in coverage
                )
            )
            or (
                stamp is None
                and not rows
                and warnings in (["snapshot_refused"], ["snapshot_unreadable"])
                and all(
                    c.get("complete") is False
                    and c.get("reason") == warnings[0].removeprefix("snapshot_")
                    for c in coverage
                    if isinstance(c, dict)
                )
            )
        )
        and _valid_items(rows, coverage, scope, days)
    )


def _valid_items(rows: list[Any], coverage: list[Any], scope: Scope, days: list[str]) -> bool:
    if not all(_valid_row(row, scope, days) for row in rows):
        return False
    seen = set()
    for item in coverage:
        if not isinstance(item, dict) or set(item) != {"day", "harness", "complete", "reason"}:
            return False
        if (
            item["day"] not in days
            or item["harness"] not in scope.harnesses
            or type(item["complete"]) is not bool
        ):
            return False
        if (item["complete"] and item["reason"] is not None) or (
            not item["complete"]
            and item["reason"]
            not in (
                "partial",
                "missing",
                "paused",
                "refused",
                "unreadable",
                "excluded",
                "unsupported",
            )
        ):
            return False
        key = (item["day"], item["harness"])
        if key in seen:
            return False
        seen.add(key)
    by_day = {(item["day"], item["harness"]): item for item in coverage}
    row_keys = [(r["day"], r["harness"], r["agent"], r["project"], r["model"]) for r in rows]
    return (
        seen == {(d, h) for d in days for h in scope.harnesses}
        and len(row_keys) == len(set(row_keys))
        and all(
            by_day[(r["day"], r["harness"])]["reason"] in (None, "partial")
            and (
                not by_day[(r["day"], r["harness"])]["complete"]
                or all(r[f] is not None for f in FIELDS)
            )
            for r in rows
        )
    )


def _valid_row(row: Any, scope: Scope, days: list[str]) -> bool:
    if not isinstance(row, dict) or set(row) != {
        "day",
        "harness",
        "agent",
        "project",
        "model",
        *FIELDS,
        "cost",
        "cost_partial",
    }:
        return False
    if (
        row["day"] not in days
        or row["harness"] not in scope.harnesses
        or row["agent"] not in scope.agents | {None}
        or row["project"] not in scope.projects | {None}
        or row["model"] not in scope.models | {None}
    ):
        return False
    return (
        row["cost"] is None
        and row["cost_partial"] is False
        and all(v is None or (type(v) is int and v >= 0) for v in (row[f] for f in FIELDS))
    )


def read(path: Path, scope: Scope, now: datetime) -> dict[str, Any]:
    day = _day(now)
    if not _scope_valid(scope) or scope.state == "refused":
        return _empty(day, scope, "refused")
    if scope.state == "paused":
        return _empty(day, scope, "paused")
    return _trim(_load(path, scope, day), scope, now)


def _trim(report: dict[str, Any], scope: Scope, now: datetime) -> dict[str, Any]:
    day = _day(now)
    cutoff = (now.astimezone(ZONE).date() - timedelta(days=RETENTION)).isoformat()
    report["days"] = [d for d in report["days"] if d >= cutoff]
    report["rows"] = [r for r in report["rows"] if r["day"] in report["days"]]
    report["coverage"] = [c for c in report["coverage"] if c["day"] in report["days"]]
    if not report["days"]:
        return _empty(day, scope, "missing")
    if report["generated_at"] is not None:
        stale = "snapshot_stale" in report["warnings"] or day not in report["days"]
        report["warnings"] = (
            ["coverage_partial"] if any(not c["complete"] for c in report["coverage"]) else []
        ) + (["snapshot_stale"] if stale else [])
    return report


def _project(doc: Any, day: str, scope: Scope, bindings: tuple[Binding, ...]) -> dict[str, Any]:
    if (
        not isinstance(doc, dict)
        or type(doc.get("version")) is not int
        or doc.get("version") != 1
        or doc.get("kind") != "usage_daily"
    ):
        raise ValueError
    source_coverage = doc.get("coverage")
    if doc.get("excluded_ids") or (
        isinstance(source_coverage, list)
        and any(isinstance(c, dict) and c.get("admission") != "exclusive" for c in source_coverage)
    ):
        raise BatchRefused
    if (
        doc.get("day") != day
        or doc.get("zone") != str(ZONE)
        or doc.get("filter", "invalid") is not None
    ):
        raise ValueError
    for field in ("coverage", "increments", "observations", "unallocated", "excluded_ids"):
        if not isinstance(doc.get(field), list):
            raise TypeError
    coverage = _source_coverage(doc, scope)
    events = _events(doc, day, coverage)
    rows = _rows(events, day, scope, bindings, coverage)
    return {
        "schema_version": 1,
        "zone": str(ZONE),
        "generated_at": None,
        "days": [day],
        "rows": rows,
        "coverage": [
            {
                "day": day,
                "harness": h,
                "complete": coverage[h],
                "reason": None
                if coverage[h]
                else ("unsupported" if h not in NATIVE else "partial"),
            }
            for h in sorted(coverage)
        ],
        "warnings": [] if all(coverage.values()) else ["coverage_partial"],
    }


def _source_coverage(doc: Any, scope: Scope) -> dict[str, bool]:
    coverage = dict.fromkeys(scope.harnesses, False)
    seen_harnesses: set[str] = set()
    for c in doc["coverage"]:
        if (
            not isinstance(c, dict)
            or c.get("harness") not in scope.harnesses
            or c.get("admission") != "exclusive"
            or type(c.get("complete")) is not bool
        ):
            raise ValueError
        h = c["harness"]
        if h in seen_harnesses:
            raise ValueError
        seen_harnesses.add(h)
        diagnostics = c.get("diagnostics")
        if not isinstance(diagnostics, list):
            raise TypeError
        coverage[h] = c["complete"] and not diagnostics and h in NATIVE
    if seen_harnesses != scope.harnesses:
        raise ValueError
    if (
        type(doc.get("complete")) is not bool
        or type(doc.get("unknown_folder_facts")) is not int
        or doc["unknown_folder_facts"] < 0
    ):
        raise ValueError
    if not doc["complete"] or doc["unknown_folder_facts"]:
        coverage = dict.fromkeys(coverage, False)
    for fact in doc["observations"] + doc["unallocated"]:
        if not isinstance(fact, dict) or fact.get("harness") not in coverage:
            raise ValueError
        coverage[fact["harness"]] = False
    return coverage


def _identities(doc: Any) -> tuple[dict[tuple[str, str], set[str]], set[tuple[str, str]]]:
    owners: dict[tuple[str, str], set[str]] = {}
    unallocated: set[tuple[str, str]] = set()
    for event in doc["increments"] + doc["unallocated"]:
        if not isinstance(event, dict):
            raise TypeError
        h, session, event_id = (
            event.get("harness"),
            event.get("session_id"),
            event.get("native_event_id"),
        )
        if h in NATIVE and isinstance(session, str) and isinstance(event_id, str) and event_id:
            owners.setdefault((h, event_id), set()).add(session)
    for fact in doc["unallocated"]:
        if fact.get("harness") in NATIVE and isinstance(fact.get("native_event_id"), str):
            unallocated.add((fact["harness"], fact["native_event_id"]))
    return owners, unallocated


def _events(
    doc: Any, day: str, coverage: dict[str, bool]
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    events: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    invalid: set[tuple[str, str, str]] = set()
    owners, unallocated = _identities(doc)
    for event in doc["increments"]:
        if not isinstance(event, dict) or event.get("harness") not in coverage:
            raise ValueError
        h = event["harness"]
        if (
            not isinstance(event.get("session_id"), str)
            or not isinstance(event.get("native_event_id"), str)
            or not event["native_event_id"]
        ):
            coverage[h] = False
            continue
        key = (h, event["session_id"], event["native_event_id"])
        identity = (h, event["native_event_id"])
        if identity in unallocated or len(owners.get(identity, set())) > 1:
            coverage[h] = False
            invalid.add(key)
            continue
        if (
            h not in NATIVE
            or event.get("kind") != "incremental"
            or event.get("native_field") != NATIVE[h]
        ):
            coverage[h] = False
            invalid.add(key)
            continue
        timestamp = event.get("timestamp_ms")
        if type(timestamp) is not int:
            coverage[h] = False
            invalid.add(key)
            continue
        try:
            event_day = datetime.fromtimestamp(timestamp / 1000, ZONE).date().isoformat()
        except (ValueError, OverflowError, OSError):
            coverage[h] = False
            invalid.add(key)
            continue
        if event_day != day:
            coverage[h] = False
            invalid.add(key)
            continue
        tokens = event.get("tokens")
        if not isinstance(tokens, dict) or any(
            tokens.get(k) is not None and (type(tokens[k]) is not int or tokens[k] < 0)
            for k in FIELDS.values()
        ):
            raise ValueError
        fingerprint = {
            "timestamp": timestamp,
            "model": event.get("model"),
            "tokens": [tokens.get(k) for k in FIELDS.values()],
            "all_tokens": tokens,
        }
        events.setdefault(key, []).append(fingerprint)
    return {key: copies for key, copies in events.items() if key not in invalid}


def _rows(
    events: dict[tuple[str, str, str], list[dict[str, Any]]],
    day: str,
    scope: Scope,
    bindings: tuple[Binding, ...],
    coverage: dict[str, bool],
) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str | None, str | None, str | None], dict[str, Any]] = {}
    for (h, session, _), copies in events.items():
        if any(c != copies[0] for c in copies[1:]):
            coverage[h] = False
            continue
        matches = {
            (b.agent, b.project) for b in bindings if b.harness == h and b.session_id == session
        }
        agent, project = next(iter(matches)) if len(matches) == 1 else (None, None)
        agent = agent if agent in scope.agents else None
        project = project if project in scope.projects else None
        model = copies[0]["model"]
        model = model if isinstance(model, str) and model in scope.models else None
        row_key = (h, agent, project, model)
        if row_key not in grouped:
            grouped[row_key] = {
                "day": day,
                "harness": h,
                "agent": agent,
                "project": project,
                "model": model,
                **dict.fromkeys(FIELDS),
                "cost": None,
                "cost_partial": False,
            }
            grouped[row_key]["_first"] = True
        row = grouped[row_key]
        for field, value in zip(FIELDS, copies[0]["tokens"], strict=True):
            if row["_first"]:
                row[field] = value
            elif row[field] is None or value is None:
                row[field] = None
            else:
                row[field] += value
            if value is None:
                coverage[h] = False
        row["_first"] = False
    rows = list(grouped.values())
    for row in rows:
        del row["_first"]
    return rows


def _refuse(path: Path, scope: Scope, day: str) -> dict[str, Any]:
    report = _empty(day, scope, "refused")
    try:
        _save(path, scope, report)
    except (OSError, ValueError, TypeError, RecursionError):
        return _empty(day, scope, "unreadable")
    return report


def _restore(path: Path, scope: Scope, now: datetime, previous: dict[str, Any]) -> dict[str, Any]:
    day = _day(now)
    if previous["generated_at"] is None:
        return _empty(day, scope, "unreadable")
    report = _trim(previous, scope, now)
    if report["generated_at"] is None:
        return _empty(day, scope, "unreadable")
    if "snapshot_stale" not in report["warnings"]:
        report["warnings"].append("snapshot_stale")
    try:
        _save(path, scope, report)
    except (OSError, ValueError, TypeError, RecursionError):
        return _empty(day, scope, "unreadable")
    return report


def _read_fixture(reader: Reader, day: str) -> Any:
    try:
        data = reader(day, BUDGET, DEADLINE_SECONDS)
        if not isinstance(data, bytes) or len(data) > BUDGET:
            raise ValueError
        return json.loads(data)
    except Exception:  # noqa: BLE001
        raise ValueError from None


def refresh(
    path: Path, scope: Scope, now: datetime, reader: Reader, bindings: tuple[Binding, ...]
) -> dict[str, Any]:
    day = _day(now)
    if not _scope_valid(scope) or scope.state != "eligible":
        return _empty(day, scope, "paused" if scope.state == "paused" else "refused")
    previous = _load(path, scope, day)
    try:
        _save(path, scope, _empty(day, scope, "unreadable"))
    except (OSError, ValueError, TypeError, RecursionError):
        return _empty(day, scope, "unreadable")
    try:
        report = _project(_read_fixture(reader, day), day, scope, bindings)
    except BatchRefused:
        return _refuse(path, scope, day)
    except Exception:  # noqa: BLE001
        return _restore(path, scope, now, previous)
    report["generated_at"] = int(now.timestamp())
    if previous["generated_at"] is not None:
        cutoff = (now.astimezone(ZONE).date() - timedelta(days=RETENTION)).isoformat()
        retained = [d for d in previous["days"] if cutoff <= d < day]
        report["days"] = sorted([*retained, day])
        report["rows"] = [r for r in previous["rows"] if r["day"] in retained] + report["rows"]
        report["coverage"] = [c for c in previous["coverage"] if c["day"] in retained] + report[
            "coverage"
        ]
        if any(not c["complete"] for c in report["coverage"]):
            report["warnings"] = ["coverage_partial"]
    try:
        _save(path, scope, report)
    except (OSError, ValueError, TypeError, RecursionError):
        return _empty(day, scope, "unreadable")
    return report
