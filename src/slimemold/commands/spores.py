import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict
from functools import partial
from pathlib import Path

from slimemold.commands import common as _common
from slimemold.config import service_policy
from slimemold.reviews import claims as pull_claims
from slimemold.reviews.poll import Settings as PollSettings
from slimemold.runtime.bindings import BINDINGS_FILE, binding_store
from slimemold.runtime.events import printable
from slimemold.runtime.leftover_sessions import companion, database_file
from slimemold.runtime.store import (
    STORE_ERRORS,
)
from slimemold.scheduler.clock_io import (
    ServiceError,
    child_environment,
)
from slimemold.sessions import terminal
from slimemold.spores import (
    accept_merges,
    attempt_accept,
    attempt_drop,
    attempt_finish,
    attempt_opencode,
    attempt_origin,
    attempt_origin_claim,
    attempt_origin_finish,
    attempt_origin_idle,
    attempt_origin_shutdown,
    attempt_pulls,
    attempt_readiness,
    attempt_retire,
    attempt_shutdown,
    attempt_start,
    dispatch_observation,
    spore_checkout,
    spore_levels,
    spore_list,
    spore_start,
)
from slimemold.spores.dispatch import (
    CallerEngine,
    LevelRequest,
    Request,
    read_brief,
    record_dispatch,
    transaction,
)


def add_dispatch(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    dispatch = commands.add_parser("dispatch", help="record a waiting spore request")
    dispatch.add_argument("--project", required=True, help="project name")
    dispatch.add_argument("--task", required=True, help="stable task key within the project")
    model = dispatch.add_mutually_exclusive_group(required=True)
    model.add_argument("--level", help="spore level in spores/levels.toml")
    model.add_argument("--profile", help="model profile when spores/levels.toml is absent")
    dispatch.add_argument(
        "--priority",
        choices=("normal", "high"),
        default="normal",
        help="allow a level dispatch when all available subscriptions are at slow or stop",
    )
    dispatch.add_argument("--brief", type=Path, required=True, help="UTF-8 task brief")
    dispatch.add_argument("--state-dir", type=Path, help="clock state directory")

    spore = commands.add_parser("spore", help="report on a dispatched task attempt")
    actions = spore.add_subparsers(dest="spore_action", required=True)
    start = actions.add_parser("start", help="advance startup for the calling lead's receipt")
    start.add_argument("--wait", action="store_true", help="advance until ready, failed, or held")
    start.add_argument("receipt", help="receipt returned by slimemold dispatch")
    answer = actions.add_parser("answer", help="answer the startup challenge from this session")
    answer.add_argument("attempt", help="attempt ID in the startup check")
    answer.add_argument("challenge", help="challenge in the startup check")
    drop = actions.add_parser("drop", help="record the dispatching lead's drop decision")
    drop.add_argument("attempt", help="exact dispatch attempt ID")
    drop.add_argument("--reason", required=True, help="reason for dropping the attempt")
    claim = actions.add_parser(
        "claim", help="record a pull request of this task as the calling attempt's"
    )
    claimed = claim.add_mutually_exclusive_group(required=True)
    claimed.add_argument("url", nargs="?", help="https://github.com/<owner>/<repo>/pull/<number>")
    claimed.add_argument("--attempt", help="ask an Antigravity spore, as the dispatching lead")
    claim.add_argument(
        "--retry", metavar="CHALLENGE", help="replace a settled or expired Antigravity exchange"
    )
    accept = actions.add_parser("accept", help="record the dispatching lead's checked result")
    accept.add_argument("attempt", help="exact dispatch attempt ID")
    accepted = accept.add_mutually_exclusive_group(required=True)
    accepted.add_argument(
        "--merged", action="append", metavar="PR_URL", help="repeat for every accepted PR"
    )
    accepted.add_argument(
        "--diagnosed",
        nargs=3,
        action="append",
        metavar=("ID", "RESULT", "SOURCE"),
        help="repeat for every checked finding",
    )
    finish = actions.add_parser("finish", help="report or verify completion of the task")
    outcome = finish.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--dropped", metavar="DECISION", help="lead's drop decision ID")
    outcome.add_argument(
        "--diagnosed",
        nargs=2,
        action="append",
        metavar=("ID", "RESULT"),
        help="repeat for every finding reported by the spore",
    )
    outcome.add_argument(
        "--merged",
        nargs=2,
        action="append",
        metavar=("URL", "SHA"),
        help="repeat for each accepted pull request and its full merge commit",
    )
    outcome.add_argument("--attempt", help="advance an Antigravity finish as the dispatching lead")
    finish.add_argument(
        "--retry", metavar="CHALLENGE", help="replace a failed Antigravity exchange"
    )
    finish.add_argument(
        "--summary",
        help="spore outcome summary including harness, provider and model (required for a spore; forbidden with --attempt)",
    )
    close = actions.add_parser(
        "close",
        help="request and verify a spore's graceful exit",
        description=(
            "Request exit of a finished spore and verify it. For a configured Antigravity or "
            "OpenCode attempt the command itself sends quit input into the idle spore's private "
            "terminal. Retry with the same receipt to check progress."
        ),
    )
    close.add_argument(
        "receipt", metavar="FINISH_RECEIPT", help="receipt returned by slimemold spore finish"
    )
    retire = actions.add_parser(
        "retire",
        help="request and verify exit of an unfinished spore",
        description=(
            "Record retirement for a pinned Codex, Pi or Claude attempt, an unpinned failed "
            "Codex, Pi or Claude start with recorded processes and no joined session, or a "
            "configured Antigravity or "
            "OpenCode attempt, after readiness or terminal startup failure. Recording it blocks "
            "new finish, drop, acceptance and claim records. For a ready attempt (or a pinned "
            "failed Pi or Claude start), the running host or adapter must support retirement to "
            "queue the close. For an unpinned failed start or a failed Codex start "
            "without an assigned thread or joined session, the command closes the verified private "
            "terminal pane with kill-pane (without typing keys) and then sends SIGTERM only to "
            "verified recorded processes before recording the exit. If an unpinned failed start "
            "(or a failed Codex start) has a joined session, retire refuses to end running "
            "processes and records the exit only once they are gone. For a "
            "configured Antigravity or OpenCode attempt the command itself sends quit input into "
            "the spore's private terminal. Retry with the same attempt ID to check progress. "
            "After a verified exit, pass --saved-commit COMMIT to skip older reflog entries once "
            "the named origin commit is verified, while still keeping the checkout for unpushed "
            "HEAD or local refs, stashes, Git operations, dirty or non-ignored untracked files, "
            "submodules, or running processes."
        ),
    )
    retire.add_argument(
        "attempt",
        metavar="ATTEMPT_ID",
        help=(
            "pinned Codex, Pi or Claude, unpinned failed Codex, Pi or Claude, or configured "
            "Antigravity or OpenCode, dispatch attempt ID"
        ),
    )
    retire.add_argument(
        "--saved-commit",
        metavar="COMMIT",
        help=(
            "full lower-case commit ID on the origin holding the saved work; after a verified "
            "retirement exit, skips older reflog entries while still checking HEAD, local refs, "
            "stashes, Git operations, non-ignored untracked and modified files, and running "
            "processes"
        ),
    )
    listed = actions.add_parser("list", help="list recorded dispatches and their outcomes")
    listed.add_argument("--json", action="store_true", help="print one JSON document (always on)")
    listed.add_argument("--state-dir", type=Path, help="clock state directory")


def _spore_start_output(progress: attempt_start.StartupProgress) -> tuple[str, str, str | None]:
    status = progress.status
    state: str
    if isinstance(status, service_policy.StartDecision):
        state, detail, session = status.decision, status.reason, None
    else:
        state, detail, session = status.state, status.detail, status.session
    if progress.notice_failed:
        detail = f"{detail}; spore was not told to begin, write to it"
    if progress.retain_failed:
        detail = f"{detail}; session was not retained ({progress.retain_failed})"
    return state, detail, session


def run_spore_start(args: argparse.Namespace) -> int:
    directory = _common.clock_state_dir(None)
    unreadable_errors = (
        attempt_readiness.UnreadableReport,
        ServiceError,
        subprocess.SubprocessError,
    )
    try:
        lead = _common.calling_agent()
        deadline = int(time.time()) + 300
        grace_until: float | None = None
        env = child_environment(os.environ)
        while True:
            try:
                progress = attempt_start.advance_startup(
                    directory,
                    args.receipt,
                    partial(spore_start.launcher_for, directory, os.environ),
                    attempt_readiness.session_command,
                    deadline=deadline,
                    lead=lead,
                    origin_call=partial(spore_start.native_command, env),
                )
            except unreadable_errors as exc:
                if not args.wait:
                    print(
                        f"slimemold spore start: {printable(exc)}; try again with the same receipt",
                        file=sys.stderr,
                    )
                    return 1
                now = time.time()
                effective_deadline = (
                    attempt_start.saved_deadline(directory, args.receipt) or deadline
                )
                if now < effective_deadline:
                    grace_until = None
                elif grace_until is None:
                    grace_until = max(effective_deadline, now) + _common.UNREADABLE_GRACE
                if grace_until is not None and now >= grace_until:
                    print(
                        f"slimemold spore start: {printable(exc)}; attempt stays waiting, "
                        "try again with the same receipt",
                        file=sys.stderr,
                    )
                    return _common.UNREADABLE
                time.sleep(1)
                lead = _common.calling_agent()
                continue
            if not args.wait or not isinstance(progress.status, attempt_readiness.Readiness):
                break
            if progress.status.state != "waiting":
                break
            time.sleep(1)
            lead = _common.calling_agent()
    except KeyboardInterrupt:
        print("slimemold spore start: interrupted; retry with the same receipt", file=sys.stderr)
        return _common.INTERRUPTED
    except (*STORE_ERRORS, KeyError, TypeError) as exc:
        print(f"slimemold spore start: {printable(exc)}", file=sys.stderr)
        return 1
    state, detail, session = _spore_start_output(progress)
    print(
        json.dumps(
            {"attempt": progress.attempt_id, "state": state, "detail": detail, "session": session}
        )
    )
    return int(state in ("failed", "unavailable"))


def run_spore_answer(args: argparse.Namespace) -> int:
    try:
        result = attempt_readiness.answer_startup(
            _common.clock_state_dir(None),
            args.attempt,
            args.challenge,
            attempt_readiness.session_command,
        )
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"slimemold spore answer: {exc}", file=sys.stderr)
        return 1
    output = {"state": result.state, "detail": result.detail, "session": result.session}
    if result.brief is not None:
        output["brief"] = result.brief
    print(json.dumps(output, ensure_ascii=False))
    return int(result.state == "failed")


def run_spore_drop(args: argparse.Namespace) -> int:
    try:
        decision = attempt_drop.record_drop(
            _common.clock_state_dir(None), args.attempt, args.reason, _common.calling_agent
        )
    except STORE_ERRORS as exc:
        print(f"slimemold spore drop: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"attempt": args.attempt, "decision": decision}))
    return 0


def run_spore_claim(args: argparse.Namespace) -> int:
    if args.attempt is not None:
        return run_origin_claim(args)
    return claim_for_attempt(args.url, "slimemold spore claim")


def claim_settings() -> tuple[PollSettings, Callable[[], bool]]:
    config = _common.poll_config_path()
    settings, revision = accept_merges.scoped_settings(config)

    def config_current() -> bool:
        try:
            return accept_merges.revision(config.stat()) == revision
        except FileNotFoundError:
            return False

    return settings, config_current


ORIGIN_BUSY_EXIT = 3


def run_origin_claim(args: argparse.Namespace) -> int:
    directory = _common.clock_state_dir(None).resolve()
    try:
        lead = managed_lead(directory)()
        home = managed_origin_home(directory, args.attempt)
        if home is None:
            raise ValueError("claim --attempt requires a configured Antigravity attempt")
        settings, config_current = claim_settings()
        controller = attempt_origin_claim.ClaimController(
            directory,
            home,
            partial(spore_start.native_command, child_environment(os.environ)),
            settings=settings,
            config_current=config_current,
        )
        result = controller.step(
            args.attempt, lead, retry=args.retry, warn=partial(print, file=sys.stderr)
        )
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"slimemold spore claim: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"attempt": args.attempt, **asdict(result)}))
    if result.state == "busy":
        return ORIGIN_BUSY_EXIT
    return int(result.state == "failed")


def claim_for_attempt(url: str, said: str) -> int:
    try:
        slug, number = pull_claims.parse(url)
        settings, config_current = claim_settings()
        task, new = attempt_pulls.claim_pull(
            _common.clock_state_dir(None),
            (slug, number),
            settings,
            attempt_readiness.session_command,
            config_current,
        )
    except FileNotFoundError:
        print(f"{said}: no dispatch attempt is on record on this machine", file=sys.stderr)
        return 1
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"{said}: {exc}", file=sys.stderr)
        return 1
    status = "claimed" if new else "already-claimed"
    claim = {"attempt": task.attempt_id, "repo": slug.lower(), "number": number, "status": status}
    print(json.dumps(claim))
    return 0


def managed_origin_home(directory: Path, attempt: str) -> Path | None:
    with transaction(directory, initialize=False, read_only=True) as db:
        return attempt_origin.managed_home(db, attempt)


def run_spore_accept(args: argparse.Namespace) -> int:
    try:
        directory = _common.clock_state_dir(None)
        if managed_origin_home(directory, args.attempt) is not None:
            directory = directory.resolve()
            caller = managed_lead(directory)
            if args.merged is not None:
                when = accept_merges.accept_merges(
                    directory,
                    args.attempt,
                    args.merged,
                    caller,
                    _common.poll_config_path(),
                    store=attempt_origin_finish.MERGES,
                )
            else:
                when = attempt_origin_finish.accept_diagnosis(
                    directory, args.attempt, args.diagnosed, caller()
                )
        elif args.merged is not None:
            when = accept_merges.accept_merges(
                directory,
                args.attempt,
                args.merged,
                _common.calling_agent,
                _common.poll_config_path(),
            )
        else:
            when = attempt_accept.accept_diagnosis(
                directory, args.attempt, args.diagnosed, _common.calling_agent
            )
    except STORE_ERRORS as exc:
        print(f"slimemold spore accept: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"attempt": args.attempt, "accepted_at": when}))
    return 0


def run_origin_finish(args: argparse.Namespace) -> int:
    directory = _common.clock_state_dir(None).resolve()
    try:
        lead = managed_lead(directory)()
        home = managed_origin_home(directory, args.attempt)
        if home is None:
            raise ValueError("finish --attempt requires a configured Antigravity attempt")
        call = partial(spore_start.native_command, child_environment(os.environ))
        controller = attempt_origin_finish.FinishController(directory, home, call)
        result = controller.step(
            args.attempt, lead, retry=args.retry, warn=partial(print, file=sys.stderr)
        )
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"slimemold spore finish: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"attempt": args.attempt, **asdict(result)}))
    if result.state == "busy":
        return ORIGIN_BUSY_EXIT
    return int(result.state == "failed")


def run_spore_finish(args: argparse.Namespace) -> int:
    if args.attempt is not None:
        return run_origin_finish(args)
    directory = _common.clock_state_dir(None)
    observe: (
        Callable[[attempt_finish.Task], attempt_finish.Completion | None]
        | attempt_finish.StoredObservation
    )
    try:
        if args.merged is not None:
            report = attempt_finish.FinishReport(
                "merged", args.summary, attempt_accept.merge_report(args.merged)
            )
            observe = attempt_finish.StoredObservation(attempt_accept.observe_merged_acceptance)
        elif args.diagnosed is not None:
            checked = attempt_accept.findings(args.diagnosed, with_sources=False)
            report = attempt_finish.FinishReport(
                "diagnosed", args.summary, {k: v[0] for k, v in checked.items()}
            )
            observe = attempt_finish.StoredObservation(attempt_accept.observe_diagnosis)
        else:
            report = attempt_finish.FinishReport(
                "dropped", args.summary, {"decision": args.dropped}
            )
            observe = partial(attempt_drop.observe_drop, directory)
        receipt = attempt_finish.finish_attempt(
            directory, report, attempt_readiness.session_command, observe
        )
    except (*STORE_ERRORS, ServiceError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        print(f"slimemold spore finish: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"receipt": receipt}))
    return 0


def run_spore_close(args: argparse.Namespace) -> int:
    directory = _common.clock_state_dir(None)
    try:
        with transaction(directory, initialize=False, read_only=True) as db:
            attempt = attempt_finish.origin_finish_attempt(db, args.receipt)
        if attempt is not None:
            home = managed_origin_home(directory, attempt)
            if home is None:
                raise ValueError("close requires a configured Antigravity attempt")
            action = attempt_origin_shutdown.Action(attempt, "close", args.receipt)
            return run_managed_shutdown(directory.resolve(), home, action)
        refusals: list[str] = []
        state = attempt_shutdown.close_spore(
            directory,
            args.receipt,
            _common.calling_agent,
            env=os.environ,
            on_refusal=refusals.append,
        )
        document: dict[str, object] = {"receipt": args.receipt, "state": state}
        if state == "exited":
            with transaction(directory, initialize=False, read_only=True) as db:
                row = (
                    db.execute(
                        "SELECT attempt_id FROM attempt_finishes WHERE receipt=?", (args.receipt,)
                    ).fetchone()
                    if attempt_pulls.exists(db, "attempt_finishes")
                    else None
                )
                attempt_id = (
                    row[0]
                    if row is not None
                    else attempt_opencode.finish_attempt_for_receipt(db, args.receipt)
                )
            if attempt_id is not None:
                document.update(checkout_report(directory, attempt_id, accepted=True))
    except (*STORE_ERRORS, subprocess.SubprocessError) as exc:
        print(f"slimemold spore close: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(document))
    if refusals:
        for reason in refusals:
            print(f"slimemold spore close: {reason}", file=sys.stderr)
    elif state == "requested":
        print_close_gap("close", directory, args.receipt)
    return 0


def checkout_report(
    directory: Path,
    attempt: str,
    *,
    accepted: bool = False,
    saved_commit: str | None = None,
    exited: Callable[[Path], bool] | None = None,
) -> dict[str, dict[str, str]]:
    try:
        checkout = spore_checkout.cleanup(
            directory,
            attempt,
            os.environ,
            accepted=accepted,
            saved_commit=saved_commit,
            exited=exited,
        )
    except (*STORE_ERRORS, subprocess.SubprocessError) as exc:
        checkout = {
            "state": "retained",
            "detail": f"checkout cleanup could not be verified ({exc})",
        }
    return {"checkout": checkout} if checkout is not None else {}


def print_close_gap(command: str, directory: Path, reference: str) -> None:
    if gap := attempt_shutdown.close_gap(directory, reference, os.environ):
        print(f"slimemold spore {command}: {gap}", file=sys.stderr)


def retirement_caller(directory: Path, bindings: Path) -> Callable[[], str]:
    dispatch = dispatch_observation.store_identity(directory)
    if dispatch is None:
        raise ValueError("dispatch state is missing")

    def binding_identity() -> tuple[int, int]:
        if bindings != bindings.resolve():
            raise ValueError("retirement requires both stores under the same state root")
        source = database_file(bindings)
        if source is None:
            raise ValueError("Bellhop bindings are missing")
        for suffix in ("-wal", "-shm", "-journal"):
            database_file(companion(bindings, suffix))
        return source.device, source.inode

    def lead() -> str:
        before = binding_identity()
        agent = _common.calling_agent(bindings)
        if before != binding_identity() or dispatch != dispatch_observation.store_identity(
            directory
        ):
            raise ValueError("the fleet stores changed while checking the calling lead")
        return agent

    return lead


def managed_lead(directory: Path) -> Callable[[], str]:
    return retirement_caller(directory, directory.parent.parent / BINDINGS_FILE)


def run_managed_shutdown(
    directory: Path, home: Path, action: attempt_origin_shutdown.Action
) -> int:
    env = child_environment(os.environ)
    call = partial(spore_start.native_command, env)
    native = attempt_origin_shutdown.Input(
        env, partial(attempt_origin_idle.busy_reason, app_home=home, call=call)
    )
    status = 0
    try:
        report = attempt_origin_shutdown.shutdown(
            directory, action, managed_lead(directory), native
        )
    except attempt_origin_shutdown.PostSendError as exc:
        report = exc.result
        print(f"slimemold spore {action.kind}: {exc.problem}", file=sys.stderr)
        status = 1
    print(
        json.dumps(
            {
                "attempt": report.attempt_id,
                "receipt": report.receipt,
                "state": "exited" if report.exited else "pending",
                "queued": report.submission == "submitted",
                "submission": report.submission,
                "processes": asdict(report.processes),
                "detail": report.detail,
                **(
                    checkout_report(directory, action.attempt, accepted=action.kind == "close")
                    if report.exited
                    else {}
                ),
            }
        )
    )
    return status


def _retire_with_saved_commit(
    directory: Path, attempt: str, raw_commit: str, *, is_origin: bool
) -> int:
    try:
        saved_commit = spore_checkout.validate_saved_commit(raw_commit)
        lead = managed_lead(directory)()
        if is_origin:
            origin, exited = attempt_origin_shutdown.verified_retire_exit(directory, attempt, lead)
            payload: dict[str, object] = {
                "attempt": origin.attempt_id,
                "receipt": origin.receipt,
                "state": "exited",
                "queued": origin.submission == "submitted",
                "submission": origin.submission,
                "processes": asdict(origin.processes),
                "detail": origin.detail,
            }
        else:
            retirement, exited = attempt_retire.verified_exit(directory, attempt, lead)
            payload = {
                "attempt": retirement.attempt,
                "receipt": retirement.receipt,
                "state": retirement.state,
                "queued": retirement.queued_at is not None,
            }
        with transaction(directory, initialize=False, read_only=True) as db:
            if spore_checkout.recorded(db, attempt) is None:
                raise ValueError(f"attempt {attempt} has no recorded checkout")
    except (*STORE_ERRORS, subprocess.SubprocessError) as exc:
        print(f"slimemold spore retire: {exc}", file=sys.stderr)
        return 1
    payload.update(checkout_report(directory, attempt, saved_commit=saved_commit, exited=exited))
    print(json.dumps(payload))
    return 0


def run_spore_retire(args: argparse.Namespace) -> int:
    status = 0
    refusals: list[str] = []
    try:
        root = _common.clock_state_dir(None).parent.parent.resolve()
        directory = root / "slimemold/clock"
        home = managed_origin_home(directory, args.attempt)
        if args.saved_commit is not None:
            return _retire_with_saved_commit(
                directory, args.attempt, args.saved_commit, is_origin=home is not None
            )
        if home is not None:
            return run_managed_shutdown(
                directory, home, attempt_origin_shutdown.Action(args.attempt, "retire")
            )
        retirement = attempt_retire.retire(
            directory,
            args.attempt,
            managed_lead(directory),
            env=os.environ,
            on_refusal=refusals.append,
        )
    except attempt_retire.ExitUnverified as exc:
        retirement = exc.retirement
        print(f"slimemold spore retire: {exc}", file=sys.stderr)
        status = 1
    except (*STORE_ERRORS, subprocess.SubprocessError) as exc:
        print(f"slimemold spore retire: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "attempt": retirement.attempt,
                "receipt": retirement.receipt,
                "state": retirement.state,
                "queued": retirement.queued_at is not None,
                **(
                    checkout_report(directory, retirement.attempt)
                    if retirement.exited_at is not None
                    else {}
                ),
            }
        )
    )
    if refusals:
        for reason in refusals:
            print(f"slimemold spore retire: {reason}", file=sys.stderr)
    elif status == 0 and retirement.state == "requested":
        print(
            "slimemold spore retire: request saved; no close acknowledged or exit verified. "
            "Retry spore retire with the same attempt ID to check progress. "
            "A host-queued close requires retirement support in the original host or adapter.",
            file=sys.stderr,
        )
    if not refusals and retirement.state == "requested":
        print_close_gap("retire", directory, retirement.attempt)
    return status


def run_spore_list(args: argparse.Namespace) -> int:
    try:
        document = spore_list.list_dispatches(_common.clock_state_dir(args.state_dir))
    except STORE_ERRORS as exc:
        print(f"slimemold spore list: {printable(exc)}", file=sys.stderr)
        return 1
    print(json.dumps(document))
    return 0


def run_spore(args: argparse.Namespace) -> int:
    commands = {
        "start": run_spore_start,
        "answer": run_spore_answer,
        "claim": run_spore_claim,
        "drop": run_spore_drop,
        "finish": run_spore_finish,
        "accept": run_spore_accept,
        "close": run_spore_close,
        "retire": run_spore_retire,
        "list": run_spore_list,
    }
    return commands[args.spore_action](args)


CALLER_PROBE_TIMEOUT = 2.0


def caller_engine(
    lead: str,
    *,
    bindings: Path | None = None,
    run: terminal.Run | None = None,
) -> CallerEngine:
    harness: str | None = None
    try:
        bound = terminal.bound_sessions(bindings or binding_store(os.environ))
        binding = bound.get(lead)
        if binding is None:
            return CallerEngine()
        harness = binding.harness
        probe = run or partial(terminal.command, timeout=CALLER_PROBE_TIMEOUT)
        reported, _, ok = terminal.reporter_answer(probe)
        if not ok:
            return CallerEngine(harness=harness)
        record = terminal.its_record(binding, reported)
        if record is None:
            return CallerEngine(harness=harness)
        session = terminal.part(record, "session")
        return CallerEngine(
            harness=harness,
            model=terminal.text(session, "model"),
            effort=terminal.text(session, "effort"),
        )
    except Exception:  # noqa: BLE001
        return CallerEngine(harness=harness)


def run_dispatch(args: argparse.Namespace) -> int:
    try:
        lead = _common.calling_agent()
        brief = read_brief(args.brief)
        directory = _common.clock_state_dir(args.state_dir)
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "slimemold"
        policy = spore_levels.dispatch_policy(config, args.project, os.environ)
        now = time.time()
        request: Request | LevelRequest
        require_level = False
        if args.level is not None:
            select = spore_levels.selector(
                config, directory, args.level, args.priority, now, policy=policy
            )
            request = LevelRequest(
                args.project,
                args.task,
                lead,
                args.level,
                brief,
                args.priority,
                select,
                check_replay=policy.require if policy.rules is not None else None,
                prepare=select.prepare,
            )
        else:
            if args.priority == "high":
                raise ValueError("--priority high requires --level")
            require_level = spore_levels.require_level(config, args.profile, now, policy)
            request = Request(args.project, args.task, lead, args.profile, brief)
            if not require_level:
                policy.check_repository(request.profile)
        receipt = record_dispatch(
            directory,
            request,
            caller=caller_engine(lead),
            now=int(now),
            require_level=require_level,
        )
    except spore_levels.Deferred as exc:
        print(f"slimemold dispatch: {exc}", file=sys.stderr)
        return 3
    except STORE_ERRORS as exc:
        print(f"slimemold dispatch: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "project": request.project,
                "task": request.task,
                "lead": lead,
                "status": "waiting",
                **receipt,
            }
        )
    )
    return 0
