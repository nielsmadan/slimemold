import argparse
import json
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from slimemold.diagnostics import standards_config, standards_runner, standards_store
from slimemold.diagnostics.standards_config import (
    CONFIG,
    DEFAULT_STALE_AFTER_DAYS,
    ConfigError,
    load_settings,
)
from slimemold.diagnostics.standards_runner import RunnerError, run_check
from slimemold.diagnostics.standards_store import (
    RECORD_STATUSES,
    STORE_NAME,
    JudgementRecord,
    StoreError,
    apply_check,
    apply_failure,
    apply_record,
    check_lock,
    is_stale_result,
    load_state,
    project_document,
    save_state,
    store_lock,
)
from slimemold.runtime.events import printable

UNCONFIGURED_PROBLEM = "standards check is not configured"


def add_parsers(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", config_home: Path
) -> None:
    parser = commands.add_parser(
        "standards", help="run, record, or display project standards checks"
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print one JSON document (not accepted by check or record)",
    )
    actions = parser.add_subparsers(dest="standards_action")

    check = actions.add_parser("check", help="run the configured standards check command")
    record = actions.add_parser("record", help="store a judged result for one project and standard")
    record.add_argument("--project", required=True, help="project name")
    record.add_argument("--standard", required=True, help="judged standard id")
    record.add_argument("--status", required=True, choices=RECORD_STATUSES, help="judged status")
    record.add_argument("--detail", default=None, help="short explanation when status is differs")

    for command in (parser, check, record):
        default = None if command is parser else argparse.SUPPRESS
        command.add_argument("--config", type=Path, default=default, help="standards.toml to read")
        command.add_argument(
            "--state-dir", type=Path, default=default, help="clock state directory"
        )
    parser.set_defaults(config=config_home / "slimemold" / CONFIG)


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.command == "standards" and args.standards_action in ("check", "record") and args.json:
        parser.error(f"standards {args.standards_action} does not accept --json")


def _format_utc(timestamp: int | None) -> str:
    if timestamp is None:
        return "never"
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")


def _cell_label(result: Mapping[str, object], *, generated_at: int, stale_days: int) -> str:
    status = str(result["status"])
    label = "n/a" if status == "not_applicable" else status
    checked_at = result.get("checked_at")
    checked = checked_at if type(checked_at) is int else None
    if is_stale_result(status, checked, stale_days, generated_at):
        return f"{label}*"
    return label


def _result_note(project_name: str, result: Mapping[str, object]) -> str | None:
    status = str(result["status"])
    detail = result.get("detail")
    reason = result.get("reason")
    std_id = result["standard"]
    if status == "differs" and isinstance(detail, str):
        return f"  {project_name} / {std_id}: {detail}"
    if status == "exception":
        parts: list[str] = []
        if isinstance(detail, str):
            parts.append(detail)
        if isinstance(reason, str):
            parts.append(f"exception: {reason}")
        if parts:
            return f"  {project_name} / {std_id}: {' — '.join(parts)}"
    if status == "unchecked" and isinstance(detail, str):
        return f"  {project_name} / {std_id} (unchecked): {detail}"
    return None


def _render_matrix(
    standards: list[Mapping[str, object]],
    projects: list[Mapping[str, object]],
    *,
    generated_at: int,
    stale_days: int,
) -> list[str]:
    headers = ["PROJECT", *[str(std["id"]) for std in standards]]
    rows: list[list[str]] = []
    notes: list[str] = []
    any_stale = False
    for proj in projects:
        name = str(proj["name"])
        cells = [name]
        results = proj["results"]
        if isinstance(results, list):
            for res in results:
                cell = _cell_label(res, generated_at=generated_at, stale_days=stale_days)
                any_stale = any_stale or cell.endswith("*")
                cells.append(cell)
                if note := _result_note(name, res):
                    notes.append(note)
        rows.append(cells)

    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
    out = [
        "",
        "  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip(),
        *("  ".join(row[i].ljust(widths[i]) for i in range(len(row))).rstrip() for row in rows),
    ]
    if any_stale:
        out.append("(* older than stale threshold)")
    if notes:
        out.extend(["", "Details:", *notes])
    return out


def format_table(doc: Mapping[str, object]) -> str:
    generated_at = doc["generated_at"] if type(doc["generated_at"]) is int else 0
    stale_days = (
        doc["stale_after_days"]
        if type(doc["stale_after_days"]) is int
        else DEFAULT_STALE_AFTER_DAYS
    )
    checked_at = doc["checked_at"] if type(doc["checked_at"]) is int else None
    standards = doc["standards"] if isinstance(doc["standards"], list) else []
    projects = doc["projects"] if isinstance(doc["projects"], list) else []
    problems = doc["problems"] if isinstance(doc["problems"], list) else []

    lines = [f"Checked: {_format_utc(checked_at)}  Stale after: {stale_days}d"]
    if standards and projects:
        lines.extend(
            _render_matrix(
                standards,
                projects,
                generated_at=generated_at,
                stale_days=stale_days,
            )
        )
    elif standards and not projects:
        lines.append("No projects reported.")
    elif not problems:
        lines.append("No standards results stored yet.")

    if problems:
        lines.extend(["", "Problems:", *(f"  - {problem}" for problem in problems)])
    return "\n".join(lines)


def _run_show(args: argparse.Namespace, state_dir: Path, now: float) -> int:
    generated_at = int(now)
    try:
        settings = load_settings(args.config)
    except ConfigError as exc:
        doc = project_document(
            None,
            now=generated_at,
            stale_after_days=DEFAULT_STALE_AFTER_DAYS,
            extra_problems=[f"standards configuration is unreadable: {printable(exc)}"],
        )
        print(json.dumps(doc, allow_nan=False) if args.json else format_table(doc))
        return 0
    if settings is None:
        doc = project_document(
            None,
            now=generated_at,
            stale_after_days=DEFAULT_STALE_AFTER_DAYS,
            extra_problems=[UNCONFIGURED_PROBLEM],
        )
        print(json.dumps(doc, allow_nan=False) if args.json else format_table(doc))
        return 0

    try:
        state = load_state(state_dir / STORE_NAME)
    except StoreError as exc:
        doc = project_document(
            None,
            now=generated_at,
            stale_after_days=settings.stale_after_days,
            extra_problems=[f"stored standards state is unreadable: {printable(exc)}"],
        )
        print(json.dumps(doc, allow_nan=False) if args.json else format_table(doc))
        return 0

    doc = project_document(state, now=generated_at, stale_after_days=settings.stale_after_days)
    print(json.dumps(doc, allow_nan=False) if args.json else format_table(doc))
    return 0


def _run_check(args: argparse.Namespace, state_dir: Path, now: Callable[[], float]) -> int:
    try:
        settings = load_settings(args.config)
    except ConfigError as exc:
        print(f"slimemold standards check: {printable(exc)}", file=sys.stderr)
        return 1
    if settings is None:
        print(f"slimemold standards check: {UNCONFIGURED_PROBLEM}", file=sys.stderr)
        return 1

    store_path = state_dir / STORE_NAME
    try:
        with check_lock(state_dir):
            try:
                output = run_check(settings.command, timeout_seconds=settings.timeout_seconds)
            except RunnerError as exc:
                problem = printable(exc)
                print(f"slimemold standards check: {problem}", file=sys.stderr)
                try:
                    with store_lock(state_dir):
                        current = load_state(store_path)
                        save_state(store_path, apply_failure(current, problem))
                except (BlockingIOError, StoreError, OSError, ValueError) as store_exc:
                    print(
                        f"slimemold standards check: could not record failure: {printable(store_exc)}",
                        file=sys.stderr,
                    )
                return 1
            with store_lock(state_dir):
                current = load_state(store_path)
                updated = apply_check(current, output, int(now()))
                save_state(store_path, updated)
    except BlockingIOError:
        print(
            "slimemold standards check: another standards check is already running",
            file=sys.stderr,
        )
        return 1
    except (StoreError, OSError, ValueError) as exc:
        print(f"slimemold standards check: {printable(exc)}", file=sys.stderr)
        return 1

    suffix = f" ({len(output.problems)} problems)" if output.problems else ""
    print(
        f"Checked {len(output.projects)} projects against {len(output.standards)} standards{suffix}."
    )
    return 0


def _run_record(args: argparse.Namespace, state_dir: Path, now: float) -> int:
    store_path = state_dir / STORE_NAME
    try:
        with store_lock(state_dir):
            current = load_state(store_path)
            updated = apply_record(
                current,
                JudgementRecord(
                    project=args.project,
                    standard=args.standard,
                    status=args.status,
                    detail=args.detail,
                ),
                int(now),
            )
            save_state(store_path, updated)
    except BlockingIOError:
        print(
            "slimemold standards record: standards store is busy; try again",
            file=sys.stderr,
        )
        return 1
    except (StoreError, OSError, ValueError) as exc:
        print(f"slimemold standards record: {printable(exc)}", file=sys.stderr)
        return 1

    print(f"Recorded {args.status} for {args.project} / {args.standard}.")
    return 0


def run(args: argparse.Namespace, state_dir: Path, now: Callable[[], float] = time.time) -> int:
    if args.standards_action == "check":
        return _run_check(args, state_dir, now)
    if args.standards_action == "record":
        return _run_record(args, state_dir, now())
    return _run_show(args, state_dir, now())


__all__ = [
    "UNCONFIGURED_PROBLEM",
    "add_parsers",
    "format_table",
    "run",
    "standards_config",
    "standards_runner",
    "standards_store",
]
