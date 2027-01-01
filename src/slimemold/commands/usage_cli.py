import argparse
import contextlib
import errno
import fcntl
import json
import os
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from slimemold import __version__
from slimemold.commands.common import spawn_detached
from slimemold.config import clock_install, service_policy, sync
from slimemold.diagnostics import usage_runner
from slimemold.diagnostics.usage_aggregate import (
    SOURCE_GAP_REASONS,
    ExportError,
    closed_day,
    is_valid_saved_report,
    merge_day,
    project_day,
    project_read,
    saved_attr_incomplete_days,
    validate_target_day,
)
from slimemold.diagnostics.usage_attribution import load_agent_groups, load_attribution
from slimemold.diagnostics.usage_config import CONFIG, ConfigError, Settings, load_settings
from slimemold.diagnostics.usage_runner import RingleaderNotInstalled, RunnerError
from slimemold.runtime._build import ARCHIVED, build_of
from slimemold.runtime.events import render, stamp
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.store import NAME as HISTORY_NAME
from slimemold.runtime.store import (
    STORE_ERRORS,
    Clock,
    Run,
    new_run_id,
    record_observation,
    recording,
)
from slimemold.scheduler.clock_io import child_environment

REPORT_NAME = "usage-report.json"
BACKUP_NAME = "usage-report.unreadable.json"
LOCK_NAME = "usage.lock"
SCHEDULE_STATE_NAME = "usage-refresh.json"
MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_SCHEDULE_BYTES = 4096
RETRY_SECONDS = 3600
MAX_ATTEMPTS_PER_DAY = 3
SLOT_INITIAL = "initial"
SLOT_RECHECK = "recheck"
SLOTS = frozenset({SLOT_INITIAL, SLOT_RECHECK})
BUILD = build_of(__version__, ARCHIVED)

type Now = Callable[[], datetime]
type Spawner = Callable[[Sequence[str], Mapping[str, str]], object]

MESSAGES = {
    "ringleader_not_installed": "ringleader (rl) is not installed",
    "ringleader_timeout": "ringleader timed out",
    "ringleader_output_limit": "ringleader output exceeded the configured byte limit",
    "ringleader_failed": "ringleader failed without producing a daily export",
    "ringleader_malformed": "ringleader returned an invalid daily totals export",
    "ringleader_totals_unsupported": "installed ringleader does not support usage daily --totals",
    "config_unreadable": "usage configuration is unreadable or invalid",
    "report_write_failed": "could not save the usage report",
    "schedule_state_write_failed": (
        "saved the usage report, but could not record refresh schedule state"
    ),
    "schedule_state_unreadable": "usage refresh schedule state is unreadable",
    "invalid_day": "day must be a closed calendar date within the last 30 days",
    "policy_unavailable": "service policy is unavailable",
    "install_unavailable": "clock LaunchAgent configuration is unavailable",
    "invalid_args": "--as-clock uses installed policy and fixed config/state locations",
}


class _UsageArgError(ValueError):
    pass


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    usage = commands.add_parser("usage", help="refresh or read the daily token-usage report")
    actions = usage.add_subparsers(dest="usage_command", required=True)

    refresh = actions.add_parser(
        "refresh", help="aggregate one closed day through rl usage daily and save the report"
    )
    refresh.add_argument(
        "--as-clock",
        action="store_true",
        help="use installed pause policy, LaunchAgent PATH, and fixed config/state locations",
    )
    refresh.add_argument("--config", type=Path, help="usage config (interactive only)")
    refresh.add_argument("--state-dir", type=Path, help="clock state directory (interactive only)")
    refresh.add_argument("--day", metavar="YYYY-MM-DD", help="closed day (default: yesterday)")
    refresh.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    refresh.add_argument("--json", action="store_true", help="write one JSON status object")

    report = actions.add_parser(
        "report", help="print the saved daily token-usage report as versioned JSON (read-only)"
    )
    report.add_argument("--json", action="store_true", help="print one JSON document (always on)")
    report.add_argument(
        "--as-clock",
        action="store_true",
        help="read the clock's own config, pause policy and state",
    )
    report.add_argument("--config", type=Path, help="usage config (interactive only)")
    report.add_argument("--state-dir", type=Path, help="clock state directory (interactive only)")


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


@dataclass(frozen=True)
class _Paths:
    home: Path
    config: Path
    state: Path
    env: dict[str, str]


def _resolve_paths(args: argparse.Namespace, *, include_install: bool) -> _Paths:
    if args.as_clock:
        if args.config is not None or args.state_dir is not None:
            raise _UsageArgError(MESSAGES["invalid_args"])
        home = service_policy.service_home()
        env = {"HOME": str(home), "PATH": os.defpath, "LANG": "en_US.UTF-8"}
        if include_install:
            installation = clock_install.discover(home, os.getuid())
            if installation is not None:
                env["PATH"] = clock_install.service_path(installation.path)
        return _Paths(
            home,
            home / ".config/slimemold" / CONFIG,
            (home / ".local/state/slimemold/clock").absolute(),
            env,
        )
    home = service_policy.account_home(os.environ)
    env = child_environment(os.environ)
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    return _Paths(
        home,
        args.config or config_home / "slimemold" / CONFIG,
        (args.state_dir or state_home / "slimemold/clock").absolute(),
        env,
    )


@contextlib.contextmanager
def _usage_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def load_saved_report(path: Path) -> tuple[dict[str, Any] | None, bool]:
    try:
        raw = read_file(path, MAX_REPORT_BYTES, private=True)
    except (OSError, ValueError):
        return None, True
    if raw is None:
        return None, False
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, True
    if not isinstance(parsed, dict):
        return None, True
    return parsed, False


def _check_archivable(report_path: Path, backup: Path) -> None:
    if not stat.S_ISREG(os.lstat(report_path).st_mode):
        raise ValueError("refusing to archive non-regular report")
    try:
        backup_stat = os.lstat(backup)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(backup_stat.st_mode):
        raise ValueError("refusing to overwrite non-regular backup")


def _archive_unusable_report(report_path: Path, backup: Path) -> None:
    link_temp = report_path.parent / f".{BACKUP_NAME}.{os.getpid()}.{time.monotonic_ns()}"
    try:
        try:
            os.link(report_path, link_temp, follow_symlinks=False)
            os.replace(link_temp, backup)
        except OSError as exc:
            if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK, errno.EXDEV}:
                raise
            os.replace(report_path, backup)
    finally:
        link_temp.unlink(missing_ok=True)


def _save_report(path: Path, report: Mapping[str, object], *, archive_prior: bool = False) -> None:
    payload = json.dumps(report, separators=(",", ":"), allow_nan=False) + "\n"
    if len(payload.encode("utf-8")) > MAX_REPORT_BYTES:
        raise ValueError("report exceeds maximum size")
    if not archive_prior:
        replace_file(path, payload, durable=True)
        return
    backup = path.with_name(BACKUP_NAME)
    _check_archivable(path, backup)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        _archive_unusable_report(path, backup)
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


def _report_store_error(run: Run) -> None:
    event = {"event": "store", "status": "error", "run_id": run.run_id, "error": "store_failed"}
    print(render(event, time.time()), file=sys.stderr)


def _emit_refresh(payload: dict[str, object], *, as_json: bool, error: bool) -> None:
    if as_json:
        print(json.dumps(payload, allow_nan=False))
        return
    status = str(payload.get("status", "error"))
    reason = payload.get("reason")
    if error:
        detail = MESSAGES.get(str(reason), str(reason or "refresh failed"))
        print(f"slimemold usage refresh: {detail}", file=sys.stderr)
    else:
        day = payload.get("day")
        suffix = f" ({day})" if isinstance(day, str) else ""
        print(f"slimemold usage refresh: {status}{suffix}")


def _record_pause(store: Path, decision: service_policy.StartDecision, now: datetime) -> None:
    event = stamp(
        {
            "event": "usage-refresh",
            "status": "paused",
            "decision": decision.decision,
            "apply": True,
        },
        now.timestamp(),
    )
    with contextlib.suppress(*STORE_ERRORS):
        record_observation(store, int(now.timestamp()), event)


@dataclass(frozen=True)
class _ActiveSlot:
    name: str
    cutoff_ts: int | None


@dataclass(frozen=True)
class _ScheduleState:
    day: str | None = None
    last_attempt_at: int | None = None
    attempts: int = 0
    slot: str = SLOT_INITIAL
    zone: str | None = None
    clean_started_at: Mapping[str, int] = field(default_factory=dict)


def _local_cutoff(local_date: date, local_time: dt_time, tz: ZoneInfo) -> datetime:
    base = datetime.combine(local_date, local_time, tzinfo=tz)
    first = base.replace(fold=0).astimezone(UTC)
    round_trip = first.astimezone(tz)
    if round_trip.date() == local_date and round_trip.time() == local_time:
        return first
    lo = int(base.replace(fold=1).timestamp())
    hi = int(first.timestamp())
    lo = min(lo, hi)
    while lo < hi:
        mid = (lo + hi) // 2
        local_mid = datetime.fromtimestamp(mid, UTC).astimezone(tz)
        if (local_mid.date(), local_mid.time()) < (local_date, local_time):
            lo = mid + 1
        else:
            hi = mid
    return datetime.fromtimestamp(lo, UTC)


def _active_slot(settings: Settings, current: datetime) -> _ActiveSlot | None:
    tz = ZoneInfo(settings.zone)
    local_now = current.astimezone(tz)
    if settings.recheck_at is None:
        return None if local_now.time() < settings.at else _ActiveSlot(SLOT_INITIAL, None)
    local_date = local_now.date()
    if current < _local_cutoff(local_date, settings.at, tz):
        return None
    recheck_cutoff = _local_cutoff(local_date, settings.recheck_at, tz)
    if current < recheck_cutoff:
        return _ActiveSlot(SLOT_INITIAL, None)
    return _ActiveSlot(SLOT_RECHECK, int(recheck_cutoff.timestamp()))


class _ScheduleStateUnreadable(ValueError):
    pass


def _parse_attempt_fields(
    data: Mapping[str, object],
) -> tuple[str | None, int | None, int, str] | None:
    attempt_keys = ("day", "last_attempt_at", "attempts")
    present = [k for k in attempt_keys if k in data]
    if not present:
        if "slot" in data:
            return None
        return None, None, 0, SLOT_INITIAL
    if len(present) != len(attempt_keys):
        return None
    day, last_at, attempts = data["day"], data["last_attempt_at"], data["attempts"]
    if (
        not isinstance(day, str)
        or type(last_at) is not int
        or type(attempts) is not int
        or attempts < 0
    ):
        return None
    raw_slot = data.get("slot", SLOT_INITIAL)
    if not isinstance(raw_slot, str) or raw_slot not in SLOTS:
        return None
    return day, last_at, attempts, raw_slot


def _parse_clean_fields(
    data: Mapping[str, object],
) -> tuple[str | None, dict[str, int]] | None:
    has_zone = "zone" in data
    has_clean = "clean_started_at" in data
    if not has_zone and not has_clean:
        return None, {}
    if not (has_zone and has_clean):
        return None
    zone, raw_clean = data["zone"], data["clean_started_at"]
    if not isinstance(zone, str) or not isinstance(raw_clean, dict):
        return None
    if not all(isinstance(k, str) and type(v) is int and v >= 0 for k, v in raw_clean.items()):
        return None
    return zone, dict(raw_clean)


def _load_schedule_state(path: Path) -> tuple[_ScheduleState, bool]:
    try:
        raw = read_file(path, MAX_SCHEDULE_BYTES, private=True)
    except (OSError, ValueError):
        return _ScheduleState(), True
    if raw is None:
        return _ScheduleState(), False
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _ScheduleState(), True
    if not isinstance(data, dict):
        return _ScheduleState(), True
    attempt_fields = _parse_attempt_fields(data)
    clean_fields = _parse_clean_fields(data)
    if attempt_fields is None or clean_fields is None:
        return _ScheduleState(), True
    day, last_attempt_at, attempts, slot = attempt_fields
    zone, clean_started_at = clean_fields
    return (
        _ScheduleState(
            day=day,
            last_attempt_at=last_attempt_at,
            attempts=attempts,
            slot=slot,
            zone=zone,
            clean_started_at=clean_started_at,
        ),
        False,
    )


def _save_schedule_state(path: Path, state: _ScheduleState) -> None:
    data: dict[str, object] = {}
    if state.day is not None and state.last_attempt_at is not None:
        data["day"] = state.day
        data["last_attempt_at"] = state.last_attempt_at
        data["attempts"] = state.attempts
        if state.slot != SLOT_INITIAL:
            data["slot"] = state.slot
    if state.zone is not None and state.clean_started_at:
        data["zone"] = state.zone
        data["clean_started_at"] = dict(sorted(state.clean_started_at.items()))
    payload = json.dumps(data, separators=(",", ":"), allow_nan=False) + "\n"
    replace_file(path, payload, durable=True)


def _record_clean_refresh(
    state_dir: Path,
    settings: Settings,
    target_day: str,
    started_at: int,
    retained_days: Sequence[str],
) -> None:
    sched_path = state_dir / SCHEDULE_STATE_NAME
    prior, unreadable = _load_schedule_state(sched_path)
    if unreadable:
        raise _ScheduleStateUnreadable("schedule state is unreadable")
    retained = frozenset(retained_days)
    clean = (
        {d: ts for d, ts in prior.clean_started_at.items() if d in retained}
        if prior.zone == settings.zone
        else {}
    )
    clean[target_day] = max(clean.get(target_day, 0), started_at)
    _save_schedule_state(
        sched_path,
        _ScheduleState(
            day=prior.day,
            last_attempt_at=prior.last_attempt_at,
            attempts=prior.attempts,
            slot=prior.slot,
            zone=settings.zone,
            clean_started_at=clean,
        ),
    )


def _already_refreshed(report_path: Path, settings: Settings, day: str) -> bool:
    saved, unreadable = load_saved_report(report_path)
    return (
        not unreadable
        and saved is not None
        and is_valid_saved_report(saved)
        and saved["zone"] == settings.zone
        and day in saved["days"]
        and not any(
            c["day"] == day and c["reason"] in SOURCE_GAP_REASONS for c in saved["coverage"]
        )
    )


def _slot_done(
    report_path: Path,
    sched_state: _ScheduleState,
    settings: Settings,
    target_day: str,
    slot: _ActiveSlot,
) -> bool:
    if not _already_refreshed(report_path, settings, target_day):
        return False
    if slot.cutoff_ts is None:
        return True
    if sched_state.zone != settings.zone:
        return False
    started_at = sched_state.clean_started_at.get(target_day)
    return started_at is not None and started_at >= slot.cutoff_ts


def _throttled(state: _ScheduleState, day: str, slot: str, now_ts: int) -> tuple[bool, int]:
    if state.day != day or state.last_attempt_at is None:
        return False, 0
    attempts = state.attempts if state.slot == slot else 0
    if now_ts - state.last_attempt_at < RETRY_SECONDS or attempts >= MAX_ATTEMPTS_PER_DAY:
        return True, attempts
    return False, attempts


def _claim_locked(
    state_dir: Path,
    settings: Settings,
    target_day: str,
    now_ts: int,
    slot: _ActiveSlot,
) -> str | None:
    report_path = state_dir / REPORT_NAME
    sched_path = state_dir / SCHEDULE_STATE_NAME
    if settings.recheck_at is None:
        if _already_refreshed(report_path, settings, target_day):
            return "done"
        prior, _ = _load_schedule_state(sched_path)
    else:
        prior, unreadable = _load_schedule_state(sched_path)
        if unreadable:
            return "schedule_state_unreadable"
        if _slot_done(report_path, prior, settings, target_day, slot):
            return "done"
    wait, attempts = _throttled(prior, target_day, slot.name, now_ts)
    if wait:
        return "throttled"
    _save_schedule_state(
        sched_path,
        _ScheduleState(
            day=target_day,
            last_attempt_at=now_ts,
            attempts=attempts + 1,
            slot=slot.name,
            zone=prior.zone,
            clean_started_at=prior.clean_started_at,
        ),
    )
    return None


def _claim_schedule_slot(
    state_dir: Path,
    settings: Settings,
    target_day: str,
    now_ts: int,
    slot: _ActiveSlot,
) -> str | None:
    report_path = state_dir / REPORT_NAME
    sched_path = state_dir / SCHEDULE_STATE_NAME
    if settings.recheck_at is None:
        if _already_refreshed(report_path, settings, target_day):
            return "done"
    else:
        prior, unreadable = _load_schedule_state(sched_path)
        if unreadable:
            return "schedule_state_unreadable"
        if _slot_done(report_path, prior, settings, target_day, slot):
            return "done"
    try:
        with _usage_lock(state_dir):
            return _claim_locked(state_dir, settings, target_day, now_ts, slot)
    except BlockingIOError:
        return "busy"
    except (OSError, ValueError):
        return "report_write_failed"


def _spawn_error(reason: str, current: datetime) -> str:
    event = stamp(
        {"event": "usage-refresh-spawn", "status": "error", "reason": reason},
        current.timestamp(),
    )
    print(json.dumps(event), file=sys.stderr)
    return "error"


def schedule_refresh(
    config_path: Path,
    state_dir: Path,
    *,
    home: Path,
    env: Mapping[str, str],
    now: datetime | None = None,
) -> str:
    return schedule_refresh_with(
        config_path, state_dir, home=home, env=env, now=now, spawner=spawn_detached
    )


def schedule_refresh_with(  # noqa: PLR0913
    config_path: Path,
    state_dir: Path,
    *,
    home: Path,
    env: Mapping[str, str],
    now: datetime | None = None,
    spawner: Spawner = spawn_detached,
) -> str:
    current = datetime.now(UTC) if now is None else now
    try:
        settings = load_settings(config_path, account_home=home)
    except ConfigError:
        return _spawn_error("config_unreadable", current)
    if settings is None or settings.paused:
        return "skipped"
    active = _active_slot(settings, current)
    if active is None:
        return "not-due"
    target_day = closed_day(current, settings.zone)
    outcome = _claim_schedule_slot(
        state_dir,
        settings,
        target_day,
        int(current.timestamp()),
        active,
    )
    if outcome is not None:
        return (
            _spawn_error(outcome, current)
            if outcome in {"report_write_failed", "schedule_state_unreadable"}
            else outcome
        )
    argv = [
        sys.executable,
        "-I",
        "-m",
        "slimemold",
        "usage",
        "refresh",
        "--as-clock",
    ]
    if settings.recheck_at is not None:
        argv.append("--scheduled")
    argv.extend(["--day", target_day])
    try:
        spawner(argv, env)
    except OSError:
        return _spawn_error("spawn_failed", current)
    return "started"


def _execute_refresh(
    settings: Settings,
    state_dir: Path,
    target_day: str,
    env: Mapping[str, str],
    current: datetime,
) -> tuple[dict[str, object], int]:
    try:
        raw_doc = usage_runner.run_daily(settings, target_day, env=env)
    except RingleaderNotInstalled as exc:
        return {
            "event": "usage-refresh",
            "status": "error",
            "day": target_day,
            "reason": exc.code,
            "message": MESSAGES[exc.code],
        }, 1
    except RunnerError as exc:
        return {
            "event": "usage-refresh",
            "status": "error",
            "day": target_day,
            "reason": exc.code,
        }, 1

    attribution = load_attribution(state_dir)
    try:
        projection = project_day(
            raw_doc,
            day=target_day,
            zone=settings.zone,
            harnesses=settings.harnesses,
            attribution=attribution,
        )
    except ExportError:
        return {
            "event": "usage-refresh",
            "status": "error",
            "day": target_day,
            "reason": "ringleader_malformed",
        }, 1

    report_path = state_dir / REPORT_NAME
    previous, unreadable = load_saved_report(report_path)
    needs_archive = unreadable or (previous is not None and not is_valid_saved_report(previous))
    merged = merge_day(
        None if needs_archive else previous,
        projection,
        now=current,
        attribution_incomplete=attribution.incomplete,
        prior_report_archived=needs_archive,
    )
    has_source_gap = any(c["reason"] in SOURCE_GAP_REASONS for c in projection.coverage)
    try:
        _save_report(report_path, merged, archive_prior=needs_archive)
    except (OSError, ValueError):
        return {
            "event": "usage-refresh",
            "status": "error",
            "day": target_day,
            "reason": "report_write_failed",
        }, 1
    if settings.recheck_at is not None and not has_source_gap:
        merged_days = merged["days"]
        if isinstance(merged_days, list):
            try:
                _record_clean_refresh(
                    state_dir,
                    settings,
                    target_day,
                    int(current.timestamp()),
                    [d for d in merged_days if isinstance(d, str)],
                )
            except (_ScheduleStateUnreadable, OSError, ValueError) as exc:
                reason = (
                    "schedule_state_unreadable"
                    if isinstance(exc, _ScheduleStateUnreadable)
                    else "schedule_state_write_failed"
                )
                return {
                    "event": "usage-refresh",
                    "status": "error",
                    "day": target_day,
                    "reason": reason,
                }, 1

    warnings = merged["warnings"]
    partial = isinstance(warnings, list) and "coverage_partial" in warnings
    payload: dict[str, object] = {
        "event": "usage-refresh",
        "status": "partial" if partial else "ok",
        "day": target_day,
        "warnings": warnings,
    }
    if needs_archive:
        payload["prior_report_archived"] = True
    return payload, 0


def _check_service_pause(as_clock: bool, store: Path, current: datetime) -> str | None:
    if not as_clock:
        return None
    try:
        policy = service_policy.installed_policy()
    except service_policy.POLICY_ERRORS:
        return "policy_unavailable"
    decision = service_policy.pause_decision(policy.pause_marker)
    if decision.decision != "allowed":
        _record_pause(store, decision, current)
        return "paused"
    return None


def _scheduled_skip_outcome(
    settings: Settings, state_dir: Path, target_day: str, current: datetime
) -> tuple[dict[str, object], int, bool] | None:
    if settings.recheck_at is None:
        return {"event": "usage-refresh", "status": "done", "day": target_day}, 0, False
    if target_day != closed_day(current, settings.zone):
        return {"event": "usage-refresh", "status": "done", "day": target_day}, 0, False
    active = _active_slot(settings, current)
    if active is None:
        return {"event": "usage-refresh", "status": "done", "day": target_day}, 0, False
    prior, unreadable = _load_schedule_state(state_dir / SCHEDULE_STATE_NAME)
    if unreadable:
        return (
            {
                "event": "usage-refresh",
                "status": "error",
                "day": target_day,
                "reason": "schedule_state_unreadable",
            },
            1,
            True,
        )
    if _slot_done(state_dir / REPORT_NAME, prior, settings, target_day, active):
        return {"event": "usage-refresh", "status": "done", "day": target_day}, 0, False
    return None


def _refresh_with_settings(
    settings: Settings,
    paths: _Paths,
    raw_day: str | None,
    current: datetime,
    *,
    scheduled: bool = False,
) -> tuple[dict[str, object], int, bool]:
    if settings.paused:
        return {"event": "usage-refresh", "status": "paused"}, 0, False
    try:
        target_day = (
            validate_target_day(raw_day, current, settings.zone)
            if raw_day is not None
            else closed_day(current, settings.zone)
        )
    except ValueError:
        return {"event": "usage-refresh", "status": "error", "reason": "invalid_day"}, 1, False
    try:
        with _usage_lock(paths.state):
            if scheduled:
                skipped = _scheduled_skip_outcome(settings, paths.state, target_day, current)
                if skipped is not None:
                    return skipped
            payload, code = _execute_refresh(settings, paths.state, target_day, paths.env, current)
            return payload, code, True
    except BlockingIOError:
        return {"event": "usage-refresh", "status": "busy", "day": target_day}, 0, False
    except (OSError, ValueError):
        return (
            {
                "event": "usage-refresh",
                "status": "error",
                "day": target_day,
                "reason": "report_write_failed",
            },
            1,
            True,
        )


def _refresh_outcome(
    args: argparse.Namespace, paths: _Paths, current: datetime
) -> tuple[dict[str, object], int, bool]:
    pause_state = _check_service_pause(args.as_clock, paths.state / HISTORY_NAME, current)
    if pause_state == "paused":
        return {"event": "usage-refresh", "status": "paused"}, 0, False
    if pause_state is not None:
        return {"event": "usage-refresh", "status": "error", "reason": pause_state}, 1, False
    try:
        settings = load_settings(paths.config, account_home=paths.home)
    except ConfigError:
        return {"event": "usage-refresh", "status": "error", "reason": "config_unreadable"}, 1, True
    if settings is None:
        return {"event": "usage-refresh", "status": "unconfigured"}, 0, False
    return _refresh_with_settings(
        settings, paths, args.day, current, scheduled=bool(args.scheduled)
    )


def _run_refresh(args: argparse.Namespace, now: Now) -> int:
    current = now()
    try:
        paths = _resolve_paths(args, include_install=True)
    except _UsageArgError:
        _emit_refresh(
            {"event": "usage-refresh", "status": "error", "reason": "invalid_args"},
            as_json=args.json,
            error=True,
        )
        return 1
    except (OSError, ValueError):
        code = "install_unavailable" if args.as_clock else "config_unreadable"
        _emit_refresh(
            {"event": "usage-refresh", "status": "error", "reason": code},
            as_json=args.json,
            error=True,
        )
        return 1
    payload, exit_code, record_run = _refresh_outcome(args, paths, current)
    if record_run:
        _record_refresh_run(
            paths.state / HISTORY_NAME, args.as_clock, payload, exit_code=exit_code, at=current
        )
    _emit_refresh(payload, as_json=args.json, error=exit_code != 0)
    return exit_code


def _record_refresh_run(
    store: Path,
    service: bool,
    payload: Mapping[str, object],
    *,
    exit_code: int,
    at: datetime,
) -> None:
    start = {
        "job": "usage-refresh",
        "version": BUILD.version,
        "service": service,
        "pid": os.getpid(),
    }
    event: dict[str, object] = {
        "event": "usage-refresh",
        "status": payload.get("status", "error"),
    }
    if isinstance(payload.get("day"), str):
        event["day"] = payload["day"]
    if isinstance(payload.get("reason"), str):
        event["error"] = payload["reason"]
    if isinstance(payload.get("warnings"), list):
        event["warnings"] = payload["warnings"]
    if payload.get("prior_report_archived") is True:
        event["prior_report_archived"] = True
    with recording(store, start, new_run_id(), Clock(), _report_store_error) as run:
        run.record(stamp(event, at.timestamp()))
        run.exit = exit_code


def _load_agent_groups(config_path: Path, home: Path) -> dict[str, str]:
    try:
        sync_settings = sync.load_settings(config_path.with_name("config.toml"), account_home=home)
    except (OSError, ValueError, RecursionError):
        return {}
    return load_agent_groups(sync_settings.agents_dir)


def read_report(
    config_path: Path,
    state_dir: Path,
    *,
    home: Path,
    now: datetime,
    as_clock: bool = False,
) -> tuple[dict[str, object], frozenset[str]]:
    try:
        settings = load_settings(config_path, account_home=home)
    except ConfigError:
        return project_read(None, now=now, zone=None, override="unreadable"), frozenset()
    if settings is None:
        return project_read(None, now=now, zone=None, override="unconfigured"), frozenset()
    if settings.paused or (
        as_clock and service_policy.installed_start_decision().decision != "allowed"
    ):
        return project_read(None, now=now, zone=settings.zone, override="paused"), frozenset()
    saved, unreadable = load_saved_report(state_dir / REPORT_NAME)
    if unreadable:
        return project_read(None, now=now, zone=settings.zone, override="unreadable"), frozenset()
    groups: Mapping[str, str] | None = None
    valid_saved = (
        saved is not None and is_valid_saved_report(saved) and saved["zone"] == settings.zone
    )
    if valid_saved:
        groups = {**_load_agent_groups(config_path, home), **settings.agent_groups}
    doc = project_read(saved, now=now, zone=settings.zone, agent_groups=groups)
    incomplete: frozenset[str] = frozenset()
    if valid_saved and saved is not None:
        raw_days = doc.get("days")
        if isinstance(raw_days, list):
            day_set = frozenset(d for d in raw_days if isinstance(d, str))
            incomplete = frozenset(saved_attr_incomplete_days(saved, day_set))
    return doc, incomplete


def _run_report(args: argparse.Namespace, now: Now) -> int:
    current = now()
    try:
        paths = _resolve_paths(args, include_install=False)
    except _UsageArgError as exc:
        print(f"slimemold usage report: {exc}", file=sys.stderr)
        return 1
    doc, _ = read_report(
        paths.config, paths.state, home=paths.home, now=current, as_clock=args.as_clock
    )
    print(json.dumps(doc, allow_nan=False))
    return 0


def run(args: argparse.Namespace, *, now: Now = lambda: datetime.now(UTC)) -> int:
    if args.usage_command == "refresh":
        return _run_refresh(args, now)
    return _run_report(args, now)
