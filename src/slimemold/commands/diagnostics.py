import argparse
import json
import os
import time
from functools import partial
from pathlib import Path

from slimemold.adapters.antigravity import antigravity_ends
from slimemold.commands import common as _common
from slimemold.config import clock_install, service_policy
from slimemold.diagnostics import (
    queries,
    trace_links,
    triggers,
)
from slimemold.diagnostics.health import (
    DAY,
    JOBS,
    Launchd,
    Observations,
    document,
    launchd_state,
    unreadable,
)
from slimemold.diagnostics.selfcheck import attempt, config_parses, jobs_loaded, store_opens
from slimemold.diagnostics.selfcheck import document as selfcheck_document
from slimemold.fleet_cycle.restart_health import HOLD_LOOKBACK, read_restart_evidence
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.runtime.store import (
    NAME,
    STORE_ERRORS,
    Page,
    window,
)
from slimemold.sessions.leftover_inventory import inspect as leftover_sessions


def add_queries(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    log = commands.add_parser("log", help="page through observed clock history, newest first")
    status = commands.add_parser(
        "status", help="show recent triggers and the latest trigger per agent"
    )
    trace = commands.add_parser("trace", help="follow a trigger through its recorded actions")
    trace.add_argument("id", help="trigger ID from status or log")
    for query in (status, trace, log):
        query.add_argument(
            "--json", action="store_true", help="print one JSON document (always on)"
        )
        query.add_argument("--state-dir", type=Path, help="clock state directory to read")
    status.add_argument(
        "--limit", type=int, default=queries.DEFAULT_LIMIT, help="recent triggers (1-200)"
    )
    log.add_argument(
        "--limit", type=int, default=queries.DEFAULT_LIMIT, help="entries per page (1-200)"
    )
    log.add_argument("--since", type=int, help="include observations from this Unix second onward")
    log.add_argument("--before", help="exclusive event ID from the previous page")


def run_query(args: argparse.Namespace) -> int:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    path = (args.state_dir or state_home / "slimemold/clock") / NAME
    try:
        with queries.history(path) as db:
            if args.command == "status":
                report = triggers.status(db, args.limit)
            elif args.command == "trace":
                report, observed = triggers.trace(db, args.id)
            else:
                report = queries.log_page(db, args.limit, args.since, args.before)
        if args.command == "trace":
            data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            report = trace_links.join(state_home, data_home, observed, report)
    except STORE_ERRORS as exc:
        code = exc.code if isinstance(exc, queries.QueryError) else "store_unreadable"
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": "error",
                    "warnings": [],
                    "error": {"code": code, "message": str(exc)},
                }
            )
        )
        return 2
    print(json.dumps({"schema_version": 1, "status": "ok", **report}))
    return 0


def launchd_evidence(explicit: str | None, home: Path, uid: int) -> Launchd:
    try:
        label = clock_install.launchd_label(explicit, home, uid)
    except (OSError, ValueError) as exc:
        return Launchd(None, warning=f"launchd evidence unavailable: {exc}")
    return launchd_state(label, uid)


def run_health(args: argparse.Namespace) -> int:
    now = int(time.time())
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    clock = (state_home / "slimemold/clock").absolute()
    path = (args.state_dir or clock).absolute() / NAME
    try:
        since = now - DAY
        page = (
            window(path, since, JOBS, events_since=since - HOLD_LOOKBACK)
            if _common.history_exists(path)
            else None
        )
    except STORE_ERRORS as exc:
        print(json.dumps(unreadable(now, _common.BUILD, f"{type(exc).__name__}: {exc}")))
        return 2
    if page is None:
        page, noted = Page([], [], 0), ["no run history yet"]
    else:
        noted = [
            f"history row {p.seq}: {p.message}" for p in page.problems[: _common.PROBLEM_LIMIT]
        ]
        if len(page.problems) > _common.PROBLEM_LIMIT:
            noted.append(
                f"{len(page.problems) - _common.PROBLEM_LIMIT} more unreadable history rows"
            )
    home = service_policy.account_home(os.environ)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    if link_warning := antigravity_ends.health_warning(config_home, home):
        noted.append(link_warning)
    launchd = launchd_evidence(args.launchd_label, home, os.getuid())
    restarts = read_restart_evidence(path.parent, now)
    decision = service_policy.installed_start_decision() if restarts.misses else None
    report = document(
        Observations(page.records, launchd, noted, restarts, decision), now, _common.BUILD
    )
    if path.parent == clock:
        try:
            report["leftover_sessions"] = leftover_sessions(
                clock / "launches", state_home / BINDINGS_FILE, now
            )
        except Exception:  # noqa: BLE001
            report["leftover_sessions"] = {
                "status": "unavailable",
                "issues": ["observation_failed"],
                "findings": [],
            }
    print(json.dumps(report))
    jobs = report["jobs"]
    return int(not all(job["healthy"] for job in jobs)) if isinstance(jobs, list) else 1


def run_selfcheck(args: argparse.Namespace) -> int:
    home = service_policy.account_home(os.environ)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")
    config = args.config or config_home / "slimemold/config.toml"
    store = (args.state_dir or state_home / "slimemold/clock").absolute() / NAME
    uid = os.getuid()

    def loaded() -> str:
        return jobs_loaded(clock_install.launchd_label(args.launchd_label, home, uid), uid)

    checks = [
        attempt("binary_starts", lambda: f"slimemold {_common.BUILD.version}"),
        attempt("config_parses", partial(config_parses, config, home)),
        attempt("store_opens", partial(store_opens, store)),
        attempt("jobs_loaded", loaded),
    ]
    print(json.dumps(selfcheck_document(checks, int(time.time()), _common.BUILD)))
    return int(not all(check["pass"] for check in checks))


def run_start_check() -> int:
    decision = service_policy.installed_start_decision()
    print(
        json.dumps({"schema_version": 1, "decision": decision.decision, "reason": decision.reason})
    )
    return {"allowed": 0, "paused": 75, "unavailable": 69}[decision.decision]
