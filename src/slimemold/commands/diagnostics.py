import argparse
import contextlib
import json
import os
import time
from functools import partial
from pathlib import Path

from slimemold.adapters.antigravity import antigravity_ends
from slimemold.commands import common as _common
from slimemold.commands import rules
from slimemold.config import (
    clock_install,
    clock_service,
    recipient_list,
    rule_store,
    service_policy,
)
from slimemold.diagnostics import (
    queries,
    trace_links,
    triggers,
)
from slimemold.diagnostics.health import (
    DAY,
    INTERVAL,
    JOBS,
    RUNNING,
    Launchd,
    Observations,
    document,
    launchd_state,
    start_record_warnings,
    unreadable,
)
from slimemold.diagnostics.selfcheck import (
    ClockSetup,
    attempt,
    clock_setup_evidence,
    config_parses,
    jobs_loaded,
    policy_observation,
    store_opens,
)
from slimemold.diagnostics.selfcheck import document as selfcheck_document
from slimemold.fleet_cycle.restart_health import HOLD_LOOKBACK, read_restart_evidence
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.runtime.store import (
    NAME,
    STORE_ERRORS,
    Page,
    window,
)
from slimemold.scheduler import supervisor_state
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
        if args.command == "log":
            report = queries.log(path, args.limit, args.since, args.before)
        else:
            try:
                with queries.history(path) as db:
                    if args.command == "status":
                        report = triggers.status(db, args.limit)
                    else:
                        report, observed = triggers.trace(db, args.id)
            except queries.MissingHistory:
                if args.command == "trace":
                    raise queries.QueryError("trigger_not_found", "no run history yet") from None
                report = triggers.status(None, args.limit)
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


def _discover_installation(
    explicit: str | None, home: Path, uid: int
) -> tuple[clock_install.ClockInstallation | None, OSError | ValueError | None]:
    try:
        if explicit is not None:
            return clock_install.discover_label(explicit, home, uid), None
        return clock_install.discover(home, uid), None
    except (OSError, ValueError) as exc:
        return None, exc


def _launchd_from_installation(
    explicit: str | None,
    installation: clock_install.ClockInstallation | None,
    exc: OSError | ValueError | None,
    uid: int,
) -> Launchd:
    if exc is not None:
        return Launchd(None, warning=f"launchd evidence unavailable: {exc}")
    if explicit is None:
        if installation is None:
            return Launchd(
                None,
                warning=(
                    "launchd evidence unavailable: clock LaunchAgent not configured;"
                    " pass --launchd-label"
                ),
            )
        return launchd_state(installation.label, uid, supervised=installation.supervised)
    supervised = installation.supervised if installation is not None else False
    return launchd_state(explicit, uid, supervised=supervised)


def launchd_evidence(explicit: str | None, home: Path, uid: int) -> Launchd:
    installation, exc = _discover_installation(explicit, home, uid)
    return _launchd_from_installation(explicit, installation, exc, uid)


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
    uid = os.getuid()
    installation, discovery_error = _discover_installation(args.launchd_label, home, uid)
    launchd = _launchd_from_installation(args.launchd_label, installation, discovery_error, uid)
    supervisor = None
    supervisor_warning: str | None = None
    interval_secs = INTERVAL
    if launchd.supervised:
        try:
            supervisor = supervisor_state.load_state(path.parent)
        except (OSError, ValueError) as exc:
            supervisor_warning = f"supervisor state unavailable: {exc}"
        config_path = (
            installation.service_config
            if installation is not None and installation.service_config is not None
            else clock_service.SERVICE_CONFIG
        )
        with contextlib.suppress(OSError, ValueError):
            interval_secs = clock_service.read_clock_service_config(
                config_path, home, uid=uid, require_protected=True
            ).tick_interval_secs
    restarts = read_restart_evidence(path.parent, now)
    noted.extend(start_record_warnings(path.parent, page.records, now, interval_secs=interval_secs))
    needs_pause_check = (
        launchd.supervised
        and launchd.warning is None
        and launchd.exit in (None, 0)
        and (launchd.unloaded or launchd.state != RUNNING)
    )
    decision = (
        service_policy.installed_start_decision() if restarts.misses or needs_pause_check else None
    )
    report = document(
        Observations(
            page.records,
            launchd,
            noted,
            restarts,
            decision,
            supervisor=supervisor,
            supervisor_warning=supervisor_warning,
            discovery_failure=(
                str(discovery_error)
                if isinstance(discovery_error, clock_install.MultipleClockAgentsError)
                else None
            ),
            interval_secs=interval_secs,
        ),
        now,
        _common.BUILD,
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

    discovered, discovery_error = _discover_installation(args.launchd_label, home, uid)
    policy = policy_observation()
    clock_expected = (
        args.launchd_label is not None
        or discovered is not None
        or discovery_error is not None
        or clock_setup_evidence(home, store, policy)
    )
    service_config = (
        discovered.service_config or clock_service.SERVICE_CONFIG
        if discovered is not None and discovered.supervised
        else None
    )

    def loaded() -> str:
        if discovery_error is not None:
            raise discovery_error
        if args.launchd_label is not None:
            label = args.launchd_label
        elif discovered is not None:
            label = discovered.label
        elif clock_expected:
            raise ValueError("clock LaunchAgent not configured; pass --launchd-label")
        else:
            return "clock not set up"
        return jobs_loaded(label, uid)

    def manifest_expects_recipients() -> bool:
        manifest = rules.current_manifest(config.absolute().parent / rule_store.STORE)
        return recipient_list.CONFIG in manifest.files

    checks = [
        attempt("binary_starts", lambda: f"slimemold {_common.BUILD.version}"),
        attempt(
            "config_parses",
            partial(
                config_parses,
                config,
                home,
                setup=ClockSetup(policy, clock_expected, service_config),
                manifest_expects_recipients=manifest_expects_recipients,
                uid=uid,
            ),
        ),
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
