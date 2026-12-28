import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path

from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import Settings as SyncSettings
from slimemold.runtime.events import Sink, printable, stamp
from slimemold.scheduler.clock_io import (
    BOARD_SECONDS,
    CLOCK,
    JSON,
    ServiceError,
    Services,
    message_object,
    rows,
)
from slimemold.scheduler.journal import Journal
from slimemold.scheduler.nudge import restart_near
from slimemold.scheduler.schedule import Job
from slimemold.watches import checks, config, store
from slimemold.watches.checks import CheckResult, CheckTimeoutError
from slimemold.watches.store import Watch

SEND_ERRORS = (OSError, ValueError, ServiceError, RuntimeError)
CHECK_ISOLATION_ERRORS = (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error)
DELIVERY_STEP_TIMEOUT = BOARD_SECONDS
POLL_WATCH_TAIL_SECONDS = 15.0
BELLHOP_MESSAGE_ID_RE = re.compile(r"bh_[0-9a-f]{12}")
BELLHOP_STATES = frozenset({"pending", "sending", "sent", "confirmed", "read", "failed"})

type CheckFn = Callable[..., CheckResult]
type SendGateFn = Callable[[str], str | None]


def format_notice(watch: Watch, verdict: str, detail: str) -> str:
    target_desc = checks.describe_target(watch.kind, watch.target)
    return "\n".join(
        [
            f"From the clock, about watch {watch.watch_id}:",
            f"Kind: {watch.kind}",
            f"Target: {target_desc}",
            f"Outcome: {verdict}",
            f"Detail: {detail}",
            f"Key: {watch.delivery_key}",
        ]
    )


def _emit(sink: Sink | None, event: Mapping[str, object], now: float) -> dict[str, object]:
    stamped = stamp(dict(event), now)
    if sink is not None:
        sink.write(stamped)
    return stamped


def _is_outcome_unknown(detail: str | None) -> bool:
    return detail is not None and (
        detail == "outcome unknown" or detail.startswith("outcome unknown;")
    )


def _verify_receipt(
    reply: JSON, watch: Watch, *, expect_clock_sender: bool
) -> tuple[str, str, str | None]:
    msg = reply.get("id")
    state = reply.get("state")
    target = reply.get("target")
    detail = reply.get("detail")
    expected_key = watch.attempt_key
    if (
        not isinstance(msg, str)
        or BELLHOP_MESSAGE_ID_RE.fullmatch(msg) is None
        or (watch.delivery_message_id is not None and msg != watch.delivery_message_id)
        or reply.get("key") != expected_key
        or (expect_clock_sender and reply.get("sender") != CLOCK)
        or not isinstance(target, dict)
        or target.get("kind") != "agent"
        or target.get("agent") != watch.owner
        or not isinstance(state, str)
        or state not in BELLHOP_STATES
        or (detail is not None and not isinstance(detail, str))
    ):
        raise ServiceError("Bellhop returned an invalid watch notice receipt")
    return msg, state, detail


def _check_key_conflict(payload: JSON, key: str) -> None:
    warnings = payload.get("warnings", ())
    if isinstance(warnings, list) and any(
        isinstance(warning, str) and warning.startswith(f"key '{key}' is already stored ")
        for warning in warnings
    ):
        raise ServiceError("Bellhop reported a watch idempotency key conflict")


def _exchange_bellhop(services: Services, watch: Watch, timeout: float) -> JSON:
    services.check_recipient(watch.owner)
    if watch.delivery_message_id is not None:
        listed = rows(
            services.call("bellhop", "status", watch.delivery_message_id, timeout=timeout),
            "messages",
        )
        if len(listed) == 1:
            return listed[0]
        raise ServiceError("Bellhop could not find the watch notice receipt")
    if watch.notice_body is None:
        raise ValueError("watch notice body missing before delivery")
    key = watch.attempt_key
    try:
        reply = services.call(
            "bellhop",
            "send",
            watch.owner,
            watch.notice_body,
            "--wake",
            "--key",
            key,
            *services.sender,
            timeout=timeout,
        )
    except ServiceError as exc:
        if isinstance(exc.payload.get("message"), dict):
            _check_key_conflict(exc.payload, key)
            return message_object(exc.payload)
        raise
    _check_key_conflict(reply, key)
    return message_object(reply)


@dataclass(frozen=True)
class _ClockEnv:
    config_path: Path
    state_dir: Path
    settings: SyncSettings
    watch_settings: config.Settings
    services: Services
    service_env: Mapping[str, str]
    token_env: Mapping[str, str] | None
    as_clock: bool
    jobs: Sequence[Job]
    send_gate: SendGateFn
    check_fn: CheckFn
    sink: Sink | None
    clock_now: Callable[[], float]
    monotonic: Callable[[], float]
    start_decision: Callable[[], service_policy.StartDecision]


def _allowed_recipients(
    config_path: Path,
    settings: SyncSettings,
    services: Services,
    *,
    as_clock: bool,
    policy_fn: Callable[[], service_policy.ClockPolicy],
) -> tuple[frozenset[str] | None, str | None]:
    if as_clock:
        try:
            policy = policy_fn()
            if service_policy.pause_decision(policy.pause_marker).decision != "allowed":
                return None, "paused"
            return recipient_list.permitted(config_path, settings, policy), None
        except (OSError, ValueError):
            return None, "policy-unavailable"
    try:
        listed = (
            recipient_list.listed(config_path, settings)
            if services.clock_recipients is None
            else services.clock_recipients
        )
    except (OSError, ValueError):
        return None, "recipient-list-unavailable"
    return listed, None


def default_send_gate(  # noqa: PLR0913
    config_path: Path,
    state_dir: Path,
    settings: SyncSettings,
    services: Services,
    jobs: Sequence[Job],
    *,
    as_clock: bool,
    now_fn: Callable[[], float],
    policy_fn: Callable[[], service_policy.ClockPolicy] | None = None,
) -> SendGateFn:
    journal = Journal(state_dir)

    def gate(owner: str) -> str | None:
        resolve_policy = service_policy.installed_policy if policy_fn is None else policy_fn
        allowed, err = _allowed_recipients(
            config_path, settings, services, as_clock=as_clock, policy_fn=resolve_policy
        )
        if err is not None:
            return err
        if allowed is None or owner not in allowed:
            return "recipient-removed"
        if restart_near(jobs, [owner], now_fn(), journal=journal):
            return "restart-window"
        try:
            if services.provider_hold(owner) is not None:
                return "provider-held"
        except ValueError:
            return "provider-unreadable"
        return None

    return gate


def _persist_terminal_verdict(  # noqa: PLR0913
    ctx: _ClockEnv,
    watch: Watch,
    *,
    verdict: str,
    detail: str,
    now_int: int,
    count_check: bool,
    last_error: str | None = None,
) -> Watch | None:
    notice = format_notice(watch, verdict, detail)
    with store.write_transaction(ctx.state_dir) as db:
        updated = store.persist_verdict(
            db,
            watch,
            verdict=verdict,
            verdict_at=now_int,
            verdict_detail=detail,
            notice_body=notice,
            count_check=count_check,
            last_error=last_error,
        )
    if updated is not None:
        _emit(
            ctx.sink,
            {
                "event": "watch",
                "status": verdict,
                "watch_id": updated.watch_id,
                "owner": updated.owner,
                "kind": updated.kind,
                "detail": detail,
                "apply": True,
            },
            now_int,
        )
    return updated


def _settle_delivered(
    ctx: _ClockEnv, watch: Watch, now_int: int, *, msg_id: str | None = None
) -> dict[str, object]:
    with store.write_transaction(ctx.state_dir) as db:
        settled = store.settle_delivery(
            db,
            watch.watch_id,
            delivery_state="delivered",
            now=now_int,
            max_history=ctx.watch_settings.max_history_entries,
            message_id=msg_id,
        )
    final_msg = settled.delivery_message_id if settled is not None else msg_id
    return _emit(
        ctx.sink,
        {
            "event": "watch-delivery",
            "status": "delivered",
            "watch_id": watch.watch_id,
            "owner": watch.owner,
            "verdict": watch.verdict,
            "message": final_msg,
            "key": watch.attempt_key,
            "apply": True,
        },
        now_int,
    )


def _settle_failed(
    ctx: _ClockEnv,
    watch: Watch,
    now_int: int,
    reason: str,
    *,
    msg_id: str | None = None,
) -> dict[str, object]:
    with store.write_transaction(ctx.state_dir) as db:
        store.settle_delivery(
            db,
            watch.watch_id,
            delivery_state="failed",
            now=now_int,
            max_history=ctx.watch_settings.max_history_entries,
            message_id=msg_id,
            error=reason,
        )
    return _emit(
        ctx.sink,
        {
            "event": "watch-delivery",
            "status": "gave-up",
            "watch_id": watch.watch_id,
            "owner": watch.owner,
            "verdict": watch.verdict,
            "reason": reason,
            "apply": True,
        },
        now_int,
    )


def _settle_unconfirmed(
    ctx: _ClockEnv,
    watch: Watch,
    now_int: int,
    *,
    msg_id: str,
    reason: str = "Bellhop receipt outcome unknown",
) -> dict[str, object]:
    with store.write_transaction(ctx.state_dir) as db:
        store.settle_delivery(
            db,
            watch.watch_id,
            delivery_state="unconfirmed",
            now=now_int,
            max_history=ctx.watch_settings.max_history_entries,
            message_id=msg_id,
            error=reason,
        )
    return _emit(
        ctx.sink,
        {
            "event": "watch-delivery",
            "status": "unconfirmed",
            "watch_id": watch.watch_id,
            "owner": watch.owner,
            "verdict": watch.verdict,
            "message": msg_id,
            "key": watch.attempt_key,
            "reason": reason,
            "apply": True,
        },
        now_int,
    )


def _handle_delivery_state(  # noqa: PLR0913
    ctx: _ClockEnv,
    watch: Watch,
    reserved: Watch,
    *,
    msg_id: str,
    state: str,
    detail: str | None,
    now_int: int,
) -> dict[str, object]:
    cfg = ctx.watch_settings
    ambiguous_sent = state == "sent" and _is_outcome_unknown(detail)
    if state in ("confirmed", "read") or (state == "sent" and not ambiguous_sent):
        return _settle_delivered(ctx, watch, now_int, msg_id=msg_id)
    if state in ("pending", "sending") or ambiguous_sent:
        first_wait = watch.delivery_message_id is None
        if not first_wait and reserved.delivery_errors >= cfg.max_delivery_attempts:
            reason = (
                "Bellhop receipt outcome unknown"
                if ambiguous_sent
                else "Bellhop receipt remained pending past retry limit"
            )
            return _settle_unconfirmed(ctx, reserved, now_int, msg_id=msg_id, reason=reason)
        with store.write_transaction(ctx.state_dir) as db:
            store.mark_delivery_waiting(
                db,
                watch.watch_id,
                message_id=msg_id,
                now=now_int,
                next_due=now_int + cfg.retry_delay_seconds,
                reset_errors=first_wait,
            )
        return _emit(
            ctx.sink,
            {
                "event": "watch-delivery",
                "status": "waiting",
                "watch_id": watch.watch_id,
                "owner": watch.owner,
                "message": msg_id,
                "key": watch.attempt_key,
                "apply": True,
            },
            now_int,
        )
    if watch.delivery_attempt < cfg.max_delivery_attempts:
        next_delay = cfg.retry_delay_seconds * (2 ** min(watch.delivery_attempt - 1, 4))
        with store.write_transaction(ctx.state_dir) as db:
            store.advance_delivery_attempt(
                db,
                watch.watch_id,
                now=now_int,
                next_due=now_int + next_delay,
                error="Bellhop delivery failed",
            )
        return _emit(
            ctx.sink,
            {
                "event": "watch-delivery",
                "status": "retry-scheduled",
                "watch_id": watch.watch_id,
                "owner": watch.owner,
                "key": watch.attempt_key,
                "apply": True,
            },
            now_int,
        )
    return _settle_failed(
        ctx,
        watch,
        now_int,
        f"Bellhop delivery failed after {cfg.max_delivery_attempts} attempts",
        msg_id=msg_id,
    )


_GLOBAL_HOLDS = frozenset({"paused", "policy-unavailable", "recipient-list-unavailable"})


def _wall_time() -> float:
    return time.time()


def _send_with_receipt(
    ctx: _ClockEnv, watch: Watch, reserved: Watch, now_int: int, timeout: float
) -> dict[str, object]:
    next_due = reserved.next_delivery_at or now_int + ctx.watch_settings.retry_delay_seconds
    try:
        raw_reply = _exchange_bellhop(ctx.services, watch, timeout)
        msg_id, state, detail = _verify_receipt(
            raw_reply,
            watch,
            expect_clock_sender=ctx.services.clock_recipients is not None,
        )
    except SEND_ERRORS:
        if reserved.delivery_errors >= ctx.watch_settings.max_delivery_attempts:
            if watch.delivery_message_id is not None:
                return _settle_unconfirmed(
                    ctx,
                    reserved,
                    now_int,
                    msg_id=watch.delivery_message_id,
                    reason="Bellhop receipt lookup retries exhausted",
                )
            return _settle_failed(
                ctx, reserved, now_int, "Bellhop delivery error retries exhausted"
            )
        with store.write_transaction(ctx.state_dir) as db:
            store.record_delivery_error(
                db,
                reserved.watch_id,
                now=now_int,
                next_due=next_due,
                error="Bellhop delivery error",
            )
        return _emit(
            ctx.sink,
            {
                "event": "watch-delivery",
                "status": "retry-scheduled",
                "watch_id": reserved.watch_id,
                "owner": reserved.owner,
                "key": watch.attempt_key,
                "apply": True,
            },
            now_int,
        )
    return _handle_delivery_state(
        ctx, watch, reserved, msg_id=msg_id, state=state, detail=detail, now_int=now_int
    )


def _deliver_watch(
    ctx: _ClockEnv,
    watch: Watch,
    now_int: int,
    timeout: float,
    *,
    gate_reason: str | None,
) -> tuple[dict[str, object], bool]:
    cfg = ctx.watch_settings
    if gate_reason == "recipient-removed":
        return (
            _settle_failed(ctx, watch, now_int, "recipient removed from clock_recipients"),
            False,
        )
    if gate_reason is not None:
        return (
            _emit(
                ctx.sink,
                {
                    "event": "watch-delivery",
                    "status": "held",
                    "watch_id": watch.watch_id,
                    "owner": watch.owner,
                    "reason": gate_reason,
                    "apply": True,
                },
                now_int,
            ),
            False,
        )
    if watch.delivery_errors >= cfg.max_delivery_attempts:
        if watch.delivery_message_id is not None:
            return (
                _settle_unconfirmed(
                    ctx,
                    watch,
                    now_int,
                    msg_id=watch.delivery_message_id,
                    reason="Bellhop receipt lookup retries exhausted",
                ),
                True,
            )
        return _settle_failed(ctx, watch, now_int, "delivery receipt retries exhausted"), True
    backoff = cfg.retry_delay_seconds * (2 ** min(watch.delivery_errors, 4))
    with store.write_transaction(ctx.state_dir) as db:
        reserved = store.reserve_delivery_error(db, watch.watch_id, now_int, now_int + backoff)
    if reserved is None:
        return (
            _emit(
                ctx.sink,
                {"event": "watch-delivery", "status": "skipped", "watch_id": watch.watch_id},
                now_int,
            ),
            False,
        )
    return _send_with_receipt(ctx, watch, reserved, now_int, timeout), True


def _record_check_outcome(
    ctx: _ClockEnv,
    watch: Watch,
    result: CheckResult,
    after_wall: float,
) -> tuple[list[dict[str, object]], Watch | None]:
    after_int = int(after_wall)
    if after_wall >= watch.expires_at:
        expired = _persist_terminal_verdict(
            ctx,
            watch,
            verdict="expired",
            detail="watch expired before condition matched",
            now_int=after_int,
            count_check=True,
        )
        return [], expired
    if result.outcome == "passed":
        notifying = _persist_terminal_verdict(
            ctx,
            watch,
            verdict="passed",
            detail=result.detail,
            now_int=after_int,
            count_check=True,
        )
        return [], notifying
    if result.outcome == "pending":
        with store.write_transaction(ctx.state_dir) as db:
            store.record_pending_check(db, watch, after_int)
        return [
            _emit(
                ctx.sink,
                {
                    "event": "watch",
                    "status": "pending",
                    "watch_id": watch.watch_id,
                    "owner": watch.owner,
                    "kind": watch.kind,
                    "apply": True,
                },
                after_int,
            )
        ], None
    error_code = result.error_code or "check_error"
    next_errors = watch.consecutive_errors + 1
    if next_errors >= ctx.watch_settings.max_consecutive_errors:
        detail = f"watch reached {next_errors} consecutive check errors (last: {error_code})"
        notifying = _persist_terminal_verdict(
            ctx,
            watch,
            verdict="failed",
            detail=detail,
            now_int=after_int,
            count_check=True,
            last_error=error_code,
        )
        return [], notifying
    with store.write_transaction(ctx.state_dir) as db:
        store.record_error_check(db, watch, after_int, error_code)
    return [
        _emit(
            ctx.sink,
            {
                "event": "watch",
                "status": "check-error",
                "watch_id": watch.watch_id,
                "owner": watch.owner,
                "kind": watch.kind,
                "error_code": error_code,
                "consecutive_errors": next_errors,
                "apply": True,
            },
            after_int,
        )
    ], None


def _deferred_authority_event(
    ctx: _ClockEnv, watch: Watch, reason: str, now_int: int
) -> dict[str, object]:
    return _emit(
        ctx.sink,
        {
            "event": "watch",
            "status": "deferred-authority",
            "watch_id": watch.watch_id,
            "owner": watch.owner,
            "kind": watch.kind,
            "reason": reason,
            "apply": True,
        },
        now_int,
    )


def _preflight_token_event(
    ctx: _ClockEnv, watch: Watch, now_int: int, *, enabled: bool
) -> dict[str, object] | None:
    if not enabled or watch.kind not in store.GITHUB_KINDS:
        return None
    issue = checks.github_token_issue_for_target(watch.target, ctx.watch_settings, ctx.token_env)
    return None if issue is None else _deferred_authority_event(ctx, watch, issue, now_int)


def _evaluate_one(
    ctx: _ClockEnv,
    watch: Watch,
    remaining_budget: float,
) -> tuple[list[dict[str, object]], Watch | None, bool, bool]:
    current_wall = ctx.clock_now()
    now_int = int(current_wall)
    if current_wall >= watch.expires_at:
        expired = _persist_terminal_verdict(
            ctx,
            watch,
            verdict="expired",
            detail="watch expired before condition matched",
            now_int=now_int,
            count_check=False,
        )
        return [], expired, False, False
    cfg = ctx.watch_settings
    cfg_timeout = float(cfg.check_timeout_seconds)
    until_expiry = float(watch.expires_at) - current_wall
    timeout = min(cfg_timeout, until_expiry, remaining_budget)
    expiry_limited = until_expiry <= cfg_timeout and until_expiry <= remaining_budget
    budget_limited = remaining_budget < cfg_timeout and remaining_budget < until_expiry
    try:
        result = ctx.check_fn(
            watch.kind,
            watch.target,
            cfg,
            service_env=ctx.service_env,
            token_env=ctx.token_env,
            timeout_seconds=timeout,
        )
    except CheckTimeoutError:
        after_wall = ctx.clock_now()
        after_int = int(after_wall)
        if expiry_limited or after_wall >= watch.expires_at:
            expired = _persist_terminal_verdict(
                ctx,
                watch,
                verdict="expired",
                detail="watch expired before condition matched",
                now_int=after_int,
                count_check=True,
            )
            return [], expired, False, True
        if budget_limited:
            event = _emit(
                ctx.sink,
                {
                    "event": "watch",
                    "status": "deferred-budget",
                    "watch_id": watch.watch_id,
                    "owner": watch.owner,
                    "kind": watch.kind,
                    "apply": True,
                },
                after_int,
            )
            return [event], None, True, True
        result = CheckResult("error", "check timed out", "timeout")
    if result.outcome == "error" and result.error_code in ("missing_token", "invalid_token"):
        event = _deferred_authority_event(ctx, watch, result.error_code, int(ctx.clock_now()))
        return [event], None, False, False
    step_events, notifying = _record_check_outcome(ctx, watch, result, ctx.clock_now())
    return step_events, notifying, False, True


def _preview_tick(
    state_dir: Path,
    now_int: int,
    sink: Sink | None,
    *,
    kinds: AbstractSet[str] | None = None,
) -> list[dict[str, object]]:
    with store.read_transaction(state_dir) as db:
        if db is None:
            return []
        expired = store.active_watches_expired(db, now_int)
        due_checks = store.due_active_watches(db, now_int, kinds=kinds)
        due_deliveries = store.due_notifying_watches(db, now_int)
    events: list[dict[str, object]] = []
    for watch in expired:
        events.append(
            _emit(
                sink,
                {
                    "event": "watch",
                    "status": "expire-planned",
                    "watch_id": watch.watch_id,
                    "owner": watch.owner,
                    "kind": watch.kind,
                    "apply": False,
                },
                now_int,
            )
        )
    for watch in due_checks:
        events.append(
            _emit(
                sink,
                {
                    "event": "watch",
                    "status": "due",
                    "watch_id": watch.watch_id,
                    "owner": watch.owner,
                    "kind": watch.kind,
                    "apply": False,
                },
                now_int,
            )
        )
    for watch in due_deliveries:
        events.append(
            _emit(
                sink,
                {
                    "event": "watch-delivery",
                    "status": "delivery-due",
                    "watch_id": watch.watch_id,
                    "owner": watch.owner,
                    "verdict": watch.verdict,
                    "apply": False,
                },
                now_int,
            )
        )
    return events


def _resolve_clock(now: float | None, now_fn: Callable[[], float] | None) -> Callable[[], float]:
    if now_fn is not None:
        return now_fn
    if now is not None:
        fixed = float(now)

        def _fixed_now() -> float:
            return fixed

        return _fixed_now
    return _wall_time


def tick_watches(  # noqa: PLR0913
    config_path: Path,
    state_dir: Path,
    *,
    services: Services,
    settings: SyncSettings,
    service_env: Mapping[str, str],
    token_env: Mapping[str, str] | None = None,
    as_clock: bool,
    apply: bool,
    jobs: Sequence[Job] = (),
    kinds: AbstractSet[str] | None = None,
    sink: Sink | None = None,
    now: float | None = None,
    now_fn: Callable[[], float] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    check_fn: CheckFn = checks.evaluate_watch,
    send_gate: SendGateFn | None = None,
    start_decision: Callable[[], service_policy.StartDecision] | None = None,
) -> list[dict[str, object]]:
    config_file = config_path.absolute()
    base_dir = state_dir.absolute()
    watch_settings = config.load_settings(config_file.parent / config.CONFIG)
    if watch_settings is None or not watch_settings.enabled:
        return []
    clock_now = _resolve_clock(now, now_fn)
    now_int = int(clock_now())
    if not apply:
        return _preview_tick(base_dir, now_int, sink, kinds=kinds)
    resolve_start = (
        service_policy.installed_start_decision if start_decision is None else start_decision
    )
    if as_clock and resolve_start().decision != "allowed":
        return []
    if not (base_dir / store.DB_NAME).exists(follow_symlinks=False):
        return []
    gate = send_gate or default_send_gate(
        config_file,
        base_dir,
        settings,
        services,
        jobs,
        as_clock=as_clock,
        now_fn=clock_now,
    )
    ctx = _ClockEnv(
        config_path=config_file,
        state_dir=base_dir,
        settings=settings,
        watch_settings=watch_settings,
        services=services,
        service_env=service_env,
        token_env=token_env,
        as_clock=as_clock,
        jobs=jobs,
        send_gate=gate,
        check_fn=check_fn,
        sink=sink,
        clock_now=clock_now,
        monotonic=monotonic,
        start_decision=resolve_start,
    )
    with store.watch_lock(base_dir, wait=0) as acquired:
        if not acquired:
            return [_emit(sink, {"event": "watch", "status": "busy-lock", "apply": True}, now_int)]
        return _tick_locked(ctx, kinds=kinds)


def poll_watches(  # noqa: PLR0913
    config_path: Path,
    state_dir: Path,
    *,
    services: Services,
    settings: SyncSettings,
    service_env: Mapping[str, str],
    token_env: Mapping[str, str] | None,
    as_clock: bool,
    jobs: Sequence[Job] = (),
    sink: Sink | None = None,
    budget_seconds: float | None = None,
    now: float | None = None,
    now_fn: Callable[[], float] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    check_fn: CheckFn = checks.evaluate_watch,
    send_gate: SendGateFn | None = None,
    start_decision: Callable[[], service_policy.StartDecision] | None = None,
) -> list[dict[str, object]]:
    config_file = config_path.absolute()
    base_dir = state_dir.absolute()
    watch_settings = config.load_settings(config_file.parent / config.CONFIG)
    if watch_settings is None or not watch_settings.enabled:
        return []
    resolve_start = (
        service_policy.installed_start_decision if start_decision is None else start_decision
    )
    if as_clock and resolve_start().decision != "allowed":
        return []
    if not (base_dir / store.DB_NAME).exists(follow_symlinks=False):
        return []
    tail_cap = min(float(watch_settings.tick_budget_seconds), POLL_WATCH_TAIL_SECONDS)
    effective_budget = tail_cap if budget_seconds is None else min(tail_cap, float(budget_seconds))
    if effective_budget <= 0:
        return []
    clock_now = _resolve_clock(now, now_fn)
    now_int = int(clock_now())
    gate = send_gate or default_send_gate(
        config_file,
        base_dir,
        settings,
        services,
        jobs,
        as_clock=as_clock,
        now_fn=clock_now,
    )
    ctx = _ClockEnv(
        config_path=config_file,
        state_dir=base_dir,
        settings=settings,
        watch_settings=watch_settings,
        services=services,
        service_env=service_env,
        token_env=token_env,
        as_clock=as_clock,
        jobs=jobs,
        send_gate=gate,
        check_fn=check_fn,
        sink=sink,
        clock_now=clock_now,
        monotonic=monotonic,
        start_decision=resolve_start,
    )
    with store.watch_lock(base_dir, wait=0) as acquired:
        if not acquired:
            return [_emit(sink, {"event": "watch", "status": "busy-lock", "apply": True}, now_int)]
        return _poll_locked(ctx, effective_budget)


def _expire_due(
    ctx: _ClockEnv, expired_list: Sequence[Watch], now_int: int
) -> tuple[list[dict[str, object]], list[Watch]]:
    events: list[dict[str, object]] = []
    notifying: list[Watch] = []
    for watch in expired_list:
        try:
            updated = _persist_terminal_verdict(
                ctx,
                watch,
                verdict="expired",
                detail="watch expired before condition matched",
                now_int=now_int,
                count_check=False,
            )
            if updated is not None:
                notifying.append(updated)
        except CHECK_ISOLATION_ERRORS as exc:
            events.append(
                _emit(
                    ctx.sink,
                    {
                        "event": "watch",
                        "status": "error",
                        "watch_id": watch.watch_id,
                        "error": printable(exc),
                        "apply": True,
                    },
                    now_int,
                )
            )
    return events, notifying


def _deliver_batch(
    ctx: _ClockEnv,
    watches: Sequence[Watch],
    deadline: float,
    limit: int,
) -> tuple[list[dict[str, object]], int]:
    events: list[dict[str, object]] = []
    done = 0
    for watch in watches:
        if done >= limit:
            break
        remaining = deadline - ctx.monotonic()
        if remaining <= 0 or (ctx.as_clock and ctx.start_decision().decision != "allowed"):
            break
        reason = ctx.send_gate(watch.owner)
        if reason in _GLOBAL_HOLDS:
            break
        step_now = int(ctx.clock_now())
        try:
            event, charged = _deliver_watch(
                ctx,
                watch,
                step_now,
                min(float(DELIVERY_STEP_TIMEOUT), remaining),
                gate_reason=reason,
            )
            events.append(event)
            if charged:
                done += 1
        except CHECK_ISOLATION_ERRORS as exc:
            events.append(
                _emit(
                    ctx.sink,
                    {
                        "event": "watch-delivery",
                        "status": "error",
                        "watch_id": watch.watch_id,
                        "error": printable(exc),
                        "apply": True,
                    },
                    step_now,
                )
            )
            done += 1
    return events, done


def _retire_removed_active(ctx: _ClockEnv, watch: Watch, step_now: int) -> dict[str, object]:
    with store.write_transaction(ctx.state_dir) as db:
        store.retire_removed_owner(
            db,
            watch.watch_id,
            step_now,
            max_history=ctx.watch_settings.max_history_entries,
        )
    return _emit(
        ctx.sink,
        {
            "event": "watch",
            "status": "retired-recipient-removed",
            "watch_id": watch.watch_id,
            "owner": watch.owner,
            "apply": True,
        },
        step_now,
    )


def _check_batch(
    ctx: _ClockEnv,
    due_checks: Sequence[Watch],
    deadline: float,
    *,
    expire_overdue: bool = True,
    preflight_token: bool = False,
) -> tuple[list[dict[str, object]], list[Watch]]:
    events: list[dict[str, object]] = []
    notifying: list[Watch] = []
    checks_done = 0
    budget_exhausted = False
    for watch in due_checks:
        if checks_done >= ctx.watch_settings.max_checks_per_tick:
            break
        if ctx.as_clock and ctx.start_decision().decision != "allowed":
            break
        step_wall = ctx.clock_now()
        step_now = int(step_wall)
        owner_gate = ctx.send_gate(watch.owner)
        if owner_gate in _GLOBAL_HOLDS:
            break
        if owner_gate == "recipient-removed":
            events.append(_retire_removed_active(ctx, watch, step_now))
            continue
        if step_wall >= watch.expires_at:
            if expire_overdue:
                expired = _persist_terminal_verdict(
                    ctx,
                    watch,
                    verdict="expired",
                    detail="watch expired before condition matched",
                    now_int=step_now,
                    count_check=False,
                )
                if expired is not None:
                    notifying.append(expired)
            continue
        if deferred := _preflight_token_event(ctx, watch, step_now, enabled=preflight_token):
            events.append(deferred)
            continue
        remaining = 0.0 if budget_exhausted else deadline - ctx.monotonic()
        if remaining <= 0:
            budget_exhausted = True
            events.append(
                _emit(
                    ctx.sink,
                    {
                        "event": "watch",
                        "status": "deferred-budget",
                        "watch_id": watch.watch_id,
                        "owner": watch.owner,
                        "kind": watch.kind,
                        "apply": True,
                    },
                    step_now,
                )
            )
            continue
        try:
            step_events, settled_watch, exhausted, ran_check = _evaluate_one(ctx, watch, remaining)
            events.extend(step_events)
            if settled_watch is not None:
                notifying.append(settled_watch)
            budget_exhausted = budget_exhausted or exhausted
            checks_done += int(ran_check)
        except CHECK_ISOLATION_ERRORS as exc:
            events.append(
                _emit(
                    ctx.sink,
                    {
                        "event": "watch",
                        "status": "error",
                        "watch_id": watch.watch_id,
                        "error": printable(exc),
                        "apply": True,
                    },
                    step_now,
                )
            )
            checks_done += 1
    return events, notifying


def _poll_locked(ctx: _ClockEnv, budget_seconds: float) -> list[dict[str, object]]:
    deadline = ctx.monotonic() + budget_seconds
    start_now = int(ctx.clock_now())
    with store.read_transaction(ctx.state_dir) as db:
        if db is None:
            return []
        due_checks = store.due_active_watches(db, start_now, kinds=store.GITHUB_KINDS)
    events, _ = _check_batch(ctx, due_checks, deadline, expire_overdue=False, preflight_token=True)
    return events


def _tick_locked(
    ctx: _ClockEnv, *, kinds: AbstractSet[str] | None = None
) -> list[dict[str, object]]:
    cfg = ctx.watch_settings
    deadline = ctx.monotonic() + float(cfg.tick_budget_seconds)
    start_now = int(ctx.clock_now())
    with store.read_transaction(ctx.state_dir) as db:
        if db is None:
            return []
        expired_list = store.active_watches_expired(db, start_now)
        due_checks = store.due_active_watches(db, start_now, kinds=kinds)
        due_deliveries = store.due_notifying_watches(db, start_now)
    events, newly_notifying = _expire_due(ctx, expired_list, start_now)
    delivered_events, deliveries_done = _deliver_batch(
        ctx, due_deliveries, deadline, cfg.max_deliveries_per_tick
    )
    events.extend(delivered_events)
    check_events, checked_notifying = _check_batch(ctx, due_checks, deadline, expire_overdue=True)
    events.extend(check_events)
    newly_notifying.extend(checked_notifying)
    final_events, _ = _deliver_batch(
        ctx,
        newly_notifying,
        deadline,
        max(0, cfg.max_deliveries_per_tick - deliveries_done),
    )
    events.extend(final_events)
    return events
