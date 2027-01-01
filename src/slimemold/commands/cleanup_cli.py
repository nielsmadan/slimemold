import argparse
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from slimemold.commands import common as _common
from slimemold.config import service_policy
from slimemold.diagnostics import (
    cleanup_github,
    cleanup_run,
    cleanup_store,
    cleanup_use,
)
from slimemold.diagnostics.cleanup_config import (
    APPLY,
    CONFIG,
    ConfigError,
    Mode,
    Settings,
    load_settings,
)
from slimemold.runtime.bounded_run import Deadline
from slimemold.runtime.events import Sink, printable, stamp
from slimemold.runtime.store import NAME as HISTORY
from slimemold.runtime.store import new_run_id

EVENT = "cleanup-run"
NO_POLICY = "the installed service policy cannot be read"
RUN_SECONDS = 4 * 3600
DEFAULT_DAYS = 14
SHOWN = 20
DARWIN_USER_TEMP_DIR = 65537
UNITS = ("B", "KiB", "MiB", "GiB", "TiB")
STEP = 1024
TOKEN = "GH_TOKEN"  # noqa: S105

type Spawner = Callable[[Sequence[str], Mapping[str, str]], object]


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser(
        "cleanup", help="remove finished worktrees and old build output, or report on it"
    )
    actions = parser.add_subparsers(dest="cleanup_command", required=True)
    run = actions.add_parser("run", help="list what would be removed, or remove it with --apply")
    wanted = run.add_mutually_exclusive_group()
    wanted.add_argument("--dry-run", action="store_true", help="only list, whatever mode says")
    wanted.add_argument(
        "--apply", action="store_true", help='remove; refused unless mode = "apply"'
    )
    run.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    run.add_argument("--config", type=Path, help="cleanup config (interactive only)")
    report = actions.add_parser("report", help="summarize recorded runs (read-only)")
    report.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"days to look back (default: {DEFAULT_DAYS})",
    )
    for command in (run, report):
        command.add_argument("--json", action="store_true", help="print one JSON document")
        command.add_argument(
            "--as-clock",
            action="store_true",
            help="use the clock's fixed config and state locations",
        )
        command.add_argument("--state-dir", type=Path, help="clock state (interactive only)")


def config_path(paths: _common.ClockPaths) -> Path:
    return paths.config_home / "slimemold" / CONFIG


def temporary_directories() -> tuple[Path, ...]:
    found = {Path(tempfile.gettempdir()).resolve()}
    if sys.platform == "darwin":
        with suppress(OSError, ValueError):
            found.add(Path(os.confstr(DARWIN_USER_TEMP_DIR) or "/tmp").resolve())  # noqa: S108
    return tuple(sorted(found))


def chosen_mode(settings: Settings, *, dry_run: bool, apply: bool, scheduled: bool) -> Mode:
    if apply and settings.mode != APPLY:
        raise ConfigError(f'--apply needs mode = "{APPLY}" in {CONFIG}')
    if not dry_run and settings.mode == APPLY and (apply or scheduled):
        return "apply"
    return "dry_run"


def paused() -> str | None:
    decision = service_policy.installed_start_decision().decision
    if decision == "unavailable":
        raise OSError(NO_POLICY)
    return None if decision == "allowed" else "service_paused"


def search_path(home: Path, env: Mapping[str, str], system: Path = Path("/etc")) -> str:
    # The clock runs with a short PATH, and people's shells look in more places than that.
    found = [env.get("PATH", os.defpath), str(home / ".local/bin"), str(home / "bin")]
    for listing in (system / "paths", *sorted((system / "paths.d").glob("*"))):
        with suppress(OSError, UnicodeDecodeError):
            found += listing.read_text().split("\n")
    return os.pathsep.join(filter(None, found))


def tools(paths: _common.ClockPaths, settings: Settings, *, as_clock: bool) -> cleanup_run.Tools:
    env = paths.env
    # Records in another state folder must not hide what the clock of this account knows.
    clock = paths.state_dir if as_clock else _common.clock_state_dir(None)
    return cleanup_run.Tools(
        home=paths.home,
        env=env,
        github=cleanup_github.Client(os.environ),
        look=partial(
            cleanup_use.look,
            tuple(dict.fromkeys((paths.state_dir, clock))),
            env,
            cleanup_use.session_reporter(env),
            search_path(paths.home, env),
            cleanup_run.probes(settings),
        ),
        open_names=lambda: cleanup_use.open_files(env, ()).names,
        clock=lambda: datetime.now(UTC),
        halted=paused if as_clock else lambda: None,
        deadline=Deadline(time.monotonic() + RUN_SECONDS),
        temporary=temporary_directories(),
    )


def local_time(value: object) -> str:
    if type(value) is not int:
        return "time unknown"
    return datetime.fromtimestamp(value).astimezone().isoformat(sep=" ", timespec="minutes")


def amount(value: object) -> str:
    if type(value) is not int:
        return "size unknown"
    size, unit = float(value), 0
    while size >= STEP and unit < len(UNITS) - 1:
        size, unit = size / STEP, unit + 1
    return f"{size:.1f} {UNITS[unit]}" if unit else f"{value} B"


def _listing(title: str, rows: object, limit: int | None = None) -> list[str]:
    found = rows if isinstance(rows, list) else []
    lines = [
        f"  {amount(row['allocated_bytes'])}  {row['path']}  {row['reason']}"
        + (f" ({row['detail']})" if row.get("detail") else "")
        + (f", idle {row['idle_hours']} h" if "idle_hours" in row else "")
        for row in found[:limit]
    ]
    more = [f"  … and {len(found) - len(lines)} more"] if len(found) > len(lines) else []
    return [f"{title}: {len(found)}", *lines, *more]


def run_text(record: Mapping[str, object]) -> str:
    applied = record["mode"] == APPLY
    deleted = "Deleted" if applied else "Would delete"
    errors = record["errors"] if isinstance(record["errors"], list) else []
    absent = record["absent_targets"] if isinstance(record["absent_targets"], list) else []
    return "\n".join(
        [
            *_listing(deleted, record["deleted"]),
            *_listing("Kept", record["kept"]),
            f"{deleted} in total: {amount(record['total_deleted_bytes'])}",
            *(f"Already gone: {path}" for path in absent),
            *(f"Error: {error}" for error in errors),
        ]
    )


def report_text(document: Mapping[str, object]) -> str:
    runs, deleted, latest = document["runs"], document["deleted"], document["latest"]
    growing, problems = document["growing"], document["problems"]
    lines = []
    if isinstance(runs, dict) and isinstance(deleted, dict):
        lines += [
            f"Last {document['days']} days: {runs['count']} runs",
            f"  {runs['applied']} applied, {runs['unfinished']} unfinished, "
            + f"{runs['with_errors']} with errors",
            f"Deleted: {deleted['count']} ({amount(deleted['allocated_bytes'])})",
        ]
    if isinstance(growing, list) and growing:
        lines.append(f"Growing: {len(growing)}")
        lines += [
            f"  +{amount(row['growth_bytes'])}  {row['path']}  {row['reason']}"
            for row in growing[:SHOWN]
        ]
    if isinstance(latest, dict):
        lines.append(f"Latest run: {local_time(latest['started_at'])} ({latest['mode']})")
        title = "Deleted" if latest["mode"] == APPLY else "Would delete"
        lines += _listing(title, latest["deleted"], SHOWN)
        lines += _listing("Kept", latest["kept"], SHOWN)
        lines += [f"Error: {error}" for error in latest.get("errors") or []]
    if isinstance(problems, list):
        lines += [f"Problem: {problem}" for problem in problems]
    return "\n".join(lines)


def _failed(command: str, reason: object, *, as_json: bool) -> int:
    text = printable(reason)
    if as_json:
        print(json.dumps({"event": f"cleanup-{command}", "status": "error", "error": text}))
    else:
        print(f"slimemold cleanup {command}: {text}", file=sys.stderr)
    return 1


def _nothing(status: str, *, as_json: bool) -> tuple[int, dict[str, object]]:
    if as_json:
        print(json.dumps({"event": EVENT, "status": status}))
    else:
        print(f"slimemold cleanup run: {status}")
    return 0, {"event": EVENT, "status": status}


def _run(args: argparse.Namespace, paths: _common.ClockPaths) -> tuple[int, dict[str, object]]:
    settings = load_settings(args.config or config_path(paths), home=paths.home)
    if settings is None:
        return _nothing("unconfigured", as_json=args.json)
    mode = chosen_mode(settings, dry_run=args.dry_run, apply=args.apply, scheduled=args.scheduled)
    try:
        with cleanup_store.lock(paths.state_dir):
            started = datetime.now(UTC)
            target = cleanup_store.run_path(paths.state_dir, started, new_run_id())
            record = cleanup_run.execute(
                settings,
                mode,
                tools(paths, settings, as_clock=args.as_clock),
                started=started,
                save=partial(cleanup_store.save, target),
            )
    except BlockingIOError:
        return _nothing("busy", as_json=args.json)
    errors, deleted = record["errors"], record["deleted"]
    failed = isinstance(errors, list) and bool(errors)
    outcome: dict[str, object] = {"event": EVENT, "status": "error" if failed else "ok"}
    print(json.dumps({**outcome, **record}, allow_nan=False) if args.json else run_text(record))
    facts: dict[str, object] = {
        "mode": mode,
        "count": len(deleted) if isinstance(deleted, list) else 0,
        "bytes": record["total_deleted_bytes"],
    }
    if isinstance(errors, list) and errors:
        return 1, {**outcome, "error": errors[0], **facts}
    return 0, {**outcome, **facts}


def _recorded_run(args: argparse.Namespace, paths: _common.ClockPaths) -> int:
    decision = service_policy.installed_start_decision() if args.as_clock else None
    if decision is not None and decision.decision == "paused":
        reason = printable(decision.reason)
        plain = (
            None
            if args.json
            else (
                f"slimemold cleanup run: paused ({reason})"
                if reason
                else "slimemold cleanup run: paused"
            )
        )
        _common.report_pause(EVENT, paths.state_dir / HISTORY, decision, apply=True, plain=plain)
        return 0
    with _common.recorded(paths.state_dir / HISTORY, EVENT, service=args.as_clock) as run:
        try:
            if decision is not None and decision.decision == "unavailable":
                raise ValueError(NO_POLICY)
            code, event = _run(args, paths)
        except (OSError, ValueError) as exc:
            code = _failed("run", exc, as_json=args.json)
            event = {"event": EVENT, "status": "error", "error": printable(exc)}
        Sink(emit=lambda _: None, record=run.record).write(stamp(event, time.time()))
        run.exit = code
    return code


def _report(args: argparse.Namespace, paths: _common.ClockPaths) -> int:
    if not 1 <= args.days <= cleanup_store.RETENTION_DAYS:
        raise ValueError(f"--days must be between 1 and {cleanup_store.RETENTION_DAYS}")
    now = datetime.now(UTC)
    stored = cleanup_store.load(paths.state_dir, now - timedelta(days=args.days))
    document = cleanup_store.report(stored, now=now, days=args.days)
    print(json.dumps(document, allow_nan=False) if args.json else report_text(document))
    return 0


def run(args: argparse.Namespace) -> int:
    try:
        args.config = getattr(args, "config", None)
        paths = _common.clock_paths(args)
        if args.as_clock and args.cleanup_command == "run":
            paths = _common.service_paths(paths)
        if args.cleanup_command == "run":
            return _recorded_run(args, paths)
        return _report(args, paths)
    except (OSError, ValueError) as exc:
        return _failed(args.cleanup_command, exc, as_json=args.json)


def start_due(
    paths: _common.ClockPaths,
    secrets: Mapping[str, str],
    now: datetime,
    spawner: Spawner = _common.spawn_detached,
) -> str:
    try:
        settings = load_settings(config_path(paths), home=paths.home)
    except ConfigError:
        # The run itself fails on this once a day, and a failed run is what alerts report.
        settings = Settings(at=dt_time())
    if settings is None or settings.at is None:
        return "skipped"
    local = now.astimezone(ZoneInfo(settings.zone))
    today = local.date()
    # The poll may skip the last minutes of a day, so a late slot is also served after midnight.
    slot = today if local.time() >= settings.at else today - timedelta(days=1)
    if not cleanup_store.claim_slot(paths.state_dir, slot, today=today):
        return "not-due"
    # Only this child needs GitHub, and it hands the token to no program it runs.
    tokens = {
        name: value
        for name, value in secrets.items()
        if name == TOKEN or name.startswith(f"{TOKEN}_")
    }
    argv = (sys.executable, "-I", "-m", "slimemold", "cleanup", "run", "--as-clock", "--scheduled")
    spawner(argv, {**paths.env, **tokens})
    return "started"
