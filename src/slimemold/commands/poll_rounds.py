import contextlib
import json
import subprocess
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from uuid import uuid4

from slimemold.commands import common as _common
from slimemold.config import recipient_list, service_policy
from slimemold.config.sync import load_settings
from slimemold.diagnostics.alerts import (
    Alert,
    Retained,
    SenderConfigurationError,
)
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.fleet_cycle import (
    restart_record,
)
from slimemold.reviews import claims as pull_claims
from slimemold.reviews import (
    poll_idle,
    poll_memory,
    poll_ready,
    poll_red_reminders,
    poll_releases,
    poll_silent,
    poll_stale,
    poll_stalled,
    poll_tasks,
    poll_updates,
    poll_worker,
    poll_worker_send,
    poll_workflows,
    pull_list,
    stale_pulls,
    stalled_probe,
    task_list,
    work,
)
from slimemold.reviews.poll import Settings as PollSettings
from slimemold.reviews.poll import load_settings as load_poll
from slimemold.reviews.poll_delivery import (
    DONE,
    FAILED,
    ROOM_FAULTS,
    TRIES,
    WAITING,
    Letter,
    letters,
    settled,
    stored,
    unknown,
    wake,
)
from slimemold.reviews.poll_delivery import batch as notice_batch
from slimemold.reviews.poll_memory import Memory, Notice, remember_identity, told
from slimemold.runtime import callboard_routes
from slimemold.runtime.events import STDOUT, Sink, stamp
from slimemold.runtime.layout import load_agents
from slimemold.scheduler import dm_recovery
from slimemold.scheduler.clock_io import (
    BOARD_SECONDS,
    ServiceError,
    Services,
)
from slimemold.scheduler.clock_io import rows as service_rows
from slimemold.scheduler.journal import Journal
from slimemold.scheduler.nudge import (
    restart_near,
)
from slimemold.scheduler.schedule import Job
from slimemold.sessions import terminal
from slimemold.spores.attempt_snapshot import read_version

POLL_SECONDS = 45


POLL_SEND_SECONDS = 60


WORKER_SHARE = 0.25


def update_error(sink: Sink, status: str, error: Exception) -> None:
    sink.write(stamp({"event": "poll", "status": status, "error": str(error)}, time.time()))


RECOVERABLE_KINDS = (*poll_worker.KINDS, "approved")


def recovered_notices(
    ready: Sequence[Notice], initial: poll_memory.Claims, targets: pull_claims.Claims
) -> frozenset[Notice]:
    return frozenset(
        n
        for n in ready
        if n.message is None
        and n.number is not None
        and n.to is not None
        and n.kind in RECOVERABLE_KINDS
        and targets.get(n.repo, {}).get(n.number) == n.to
        and initial.get(n.repo, {}).get(n.number) != n.to
    )


def post_letter(delivery: _common.PollDelivery, letter: Letter) -> tuple[str | None, str]:
    if letter.to is None:
        alert = Alert(letter.key or "", letter.text, 0)
        paths = delivery.paths
        if any(notice.kind in ROOM_FAULTS for notice in letter.notices):
            delivery.faults.append(alert)
        _common.send(delivery.settings.alerts_room, alert, paths.env, command=paths.alert_command)
        return None, DONE
    return direct_message(delivery.services, letter.to, letter.text)


def direct_message(
    services: Services, agent: str, text: str, *flags: str
) -> tuple[str | None, str]:
    services.check_recipient(agent)
    try:
        reply = services.board("dm", agent, text, *flags)
    except ServiceError as exc:
        if message := _common.receipt(exc.payload):
            return message, FAILED
        raise
    written = reply.get("message")
    receipts = written.get("receipts") if isinstance(written, dict) else None
    return _common.receipt(reply), wake(receipts, agent)


def worker_reach(delivery: _common.PollDelivery, until: float) -> poll_worker_send.Reach:
    services, state, env = delivery.services, delivery.paths.state_dir, delivery.paths.env

    def stopped() -> str | None:
        return _common.held(delivery, None) or (
            "out of time" if time.monotonic() >= until else None
        )

    return poll_worker_send.Reach(
        call=poll_worker_send.probe(env),
        send=lambda session, text, key: services.call(
            *("bellhop", "send", "--session-only", session, text),
            *(*services.sender, "--key", key),
            timeout=poll_worker_send.PROBE_SECONDS,
        ),
        status=lambda written: services.call(
            "bellhop", "status", written, timeout=poll_worker_send.PROBE_SECONDS
        ),
        version=lambda: read_version(state),
        roster=lambda: callboard_routes.snapshot(env),
        table=_common.processes,
        stopped=stopped,
        nonce=lambda: uuid4().hex,
        keep=lambda ledger: poll_worker.save(state / poll_worker.NAME, ledger),
    )


Stored = tuple[tuple[str, str], tuple[Notice, ...]]


StaleView = tuple[poll_stale.View, Mapping[str, pull_list.Entry]]


SEND_ERRORS = (Retained, RuntimeError, ValueError, OSError, subprocess.SubprocessError)


@dataclass
class Posting:
    delivery: _common.PollDelivery
    sink: Sink
    pending: tuple[Notice, ...]
    save: Callable[[tuple[Notice, ...], Sequence[Notice]], None]
    now: float
    deadline: float
    failed: bool = False
    late: bool = False
    details: Mapping[str, str] = field(default_factory=dict)
    on_delivered: Callable[[Sequence[Notice]], None] | None = None

    def out_of_time(self) -> bool:
        if time.monotonic() < self.deadline:
            return False
        if not self.late:
            self.note("out-of-time", waiting=len(self.pending))
        self.late = True
        return True

    def unchecked_first(self, groups: Sequence[Stored]) -> None:
        unchecked = [n for _, notices in groups for n in notices if n in self.pending]
        rest = [n for n in self.pending if n not in unchecked]
        self.pending = (*unchecked, *rest)

    def note(self, status: str, **more: object) -> None:
        event = {"event": "poll", "status": status, "apply": True, **more}
        self.sink.write(stamp(event, self.now))

    def settle(
        self, sent: Sequence[Notice], target: str, state: str, message: str | None, error: str
    ) -> None:
        pending, given_up = settled(self.pending, sent, state, message)
        self.pending = pending
        if state == DONE:
            for notice in sent:
                row = {
                    "event": "poll",
                    "status": "sent",
                    "kind": notice.kind,
                    **(
                        {"task": notice.repo, "attempt": poll_idle.attempt(notice)}
                        if notice.kind in (poll_idle.KIND, poll_silent.KIND)
                        else {"task": notice.repo}
                        if notice.kind in (poll_stalled.KIND, poll_ready.KIND)
                        else {"repo": notice.repo, "number": notice.number}
                    ),
                    "target": target,
                    "message": message,
                    "apply": True,
                }
                self.sink.write(stamp(row, self.now), notice.trigger_id)
            if self.on_delivered is not None:
                self.on_delivered(sent)
        elif given_up:
            self.failed = True
            stale = [n for n in given_up if n.kind == poll_stale.KIND]
            refs = [
                *([poll_stale.refs(stale)] if stale else []),
                *(n.repo for n in given_up if n.kind in (poll_stalled.KIND, poll_ready.KIND)),
            ]
            subjects = f" ({', '.join(refs)})" if refs else ""
            reason = (
                f"{len(given_up)} poll notices for {target} were not delivered: {error}{subjects}"
            )
            self.note("gave-up", target=target, error=reason)
        elif state == WAITING:
            self.note("waiting", target=target, message=message)
        else:
            self.note("send-failed", target=target, message=message, reason=error)
        self.save(self.pending, sent if state == DONE else given_up)

    def reconcile(self, groups: Sequence[Stored], until: float) -> Sequence[Stored]:
        for index, ((agent, written), notices) in enumerate(groups):
            if time.monotonic() >= until:
                return groups[index:]
            error = f"stored as {written} but {agent} was not woken"
            try:
                receipts = self.delivery.services.board("receipts", written).get("receipts")
                state = wake(receipts, agent)
            except SEND_ERRORS as exc:
                state, error = FAILED, f"stored as {written}; its receipt could not be read: {exc}"
            if state == DONE or (state == FAILED and _common.held(self.delivery, agent) is None):
                self.settle(notices, agent, state, written, error)
        return ()

    def finish_receipts(self, later: Sequence[Stored]) -> None:
        left = self.reconcile(later, self.deadline)
        if left:
            self.out_of_time()
            self.unchecked_first(left)

    def permitted(self, agent: str | None) -> bool:
        try:
            self.delivery.services.check_recipient(agent or "")
        except ValueError:
            return False
        return True

    def trail(
        self, status: str, notice: Notice, step: poll_worker_send.Step, **more: object
    ) -> None:
        row = {
            "event": "poll",
            "status": status,
            "kind": notice.kind,
            "repo": notice.repo,
            "number": notice.number,
            "apply": True,
            **({} if step.worker is None else {"worker": step.worker}),
            **({"reason": step.reason} if step.reason else {}),
            **more,
        }
        self.sink.write(stamp(row, self.now), notice.trigger_id)

    def keep(self, path: Path, ledger: poll_worker.Ledger) -> None:
        try:
            poll_worker.save(path, ledger)
        except (OSError, ValueError) as exc:
            self.failed = True
            self.note("worker-ledger-unwritten", error=f"{path.name} could not be written: {exc}")

    def workers(self, ready: Sequence[Notice]) -> tuple[Notice, ...]:
        path = self.delivery.paths.state_dir / poll_worker.NAME
        repos = {repo.slug: repo for repo in self.delivery.settings.repos}
        mine = [
            n for n in ready if poll_worker.applies(repos.get(n.repo), n) and self.permitted(n.to)
        ]
        ledger, problem = poll_worker.load(path)
        if problem is not None:
            self.note("worker-ledger-unread", error=problem)
        until = min(self.deadline, time.monotonic() + POLL_SEND_SECONDS * WORKER_SHARE)
        reach = worker_reach(self.delivery, until)
        snapshot = _common.read_snapshot(self.delivery.paths.state_dir) if mine else None
        dispatched = (
            {
                (pull["repo"], pull["number"], row["lead"])
                for row in snapshot["attempts"]
                for pull in row["pulls"]
            }
            if snapshot is not None
            else set()
        )
        mine = [
            n
            for n in mine
            if repos[n.repo].lead
            or (n.repo.lower(), n.number, n.to) in dispatched
            or poll_worker.slot(n) in ledger
        ]
        back: list[Notice] = []
        for index, notice in enumerate(mine):
            if reach.stopped() is not None:
                back.extend(mine[index:])
                break
            before = ledger.get(poll_worker.slot(notice), poll_worker.Entry())
            step, ledger = poll_worker_send.advance(
                reach, snapshot, ledger, notice, detail=self.details.get(notice.trigger_id)
            )
            if step.to == poll_worker.WORKER:
                pending, _ = settled(self.pending, (notice,), DONE)
                self.pending = pending
                self.trail("sent", notice, step, key=step.key)
                if self.on_delivered is not None:
                    self.on_delivered((notice,))
                self.save(self.pending, ())
            elif step.to == poll_worker.LEAD:
                if poll_worker.slot(notice) in ledger and step.reason != poll_worker_send.GIVEN_UP:
                    self.trail("worker-to-lead", notice, step, target=notice.to)
            else:
                back.append(notice)
                runs = ledger.get(poll_worker.slot(notice), before).runs
                if step.to == poll_worker.DEFER:
                    self.trail("worker-deferred", notice, step, runs=runs)
                elif step.to == poll_worker.WAIT and before.told is None:
                    self.trail("worker-waiting", notice, step)
        self.keep(path, poll_worker.kept(ledger, self.pending))
        return tuple(back)

    def forget(self) -> tuple[Notice, ...]:
        path = self.delivery.paths.state_dir / poll_worker.NAME
        ledger, _ = poll_worker.load(path)
        left = poll_worker.kept(ledger, self.pending)
        if left != ledger:
            self.keep(path, left)
        return ()

    def post(self, letter: Letter) -> None:
        target = letter.to or self.delivery.settings.alerts_room
        try:
            message, state = post_letter(self.delivery, letter)
            error = f"stored as {message} but {target} was not woken"
        except SenderConfigurationError as exc:
            self.failed = True
            self.note("send-blocked", target=target, error=str(exc))
            return
        except SEND_ERRORS as exc:
            message, state, error = None, FAILED, str(exc)
        self.settle(letter.notices, target, state, message, error)

    def available[T](self, items: Iterable[T], recipient: Callable[[T], str | None]) -> Iterator[T]:
        for item in items:
            if self.out_of_time():
                break
            target = recipient(item)
            reason = _common.held(self.delivery, target)
            if reason == "paused":
                self.note("paused", waiting=len(self.pending))
                break
            if reason is not None:
                self.note(reason, target=target)
                continue
            if not self.delivery.round_is_current():
                self.note("superseded", waiting=len(self.pending))
                break
            yield item

    def send_due(self, due: Sequence[Notice], branches: Mapping[str, str | None] | None) -> None:
        for letter in self.available(
            letters(due, branches, self.details), lambda letter: letter.to
        ):
            self.post(letter)

    def send_findings(
        self, due: Sequence[Notice], branches: Mapping[str, str | None] | None = None
    ) -> None:
        waiting = self.forget() if _common.held(self.delivery, None) else self.workers(due)
        self.send_due([n for n in due if n in self.pending and n not in waiting], branches)

    def send_recovered(self, memory: Memory, ready: set[Notice]) -> None:
        prior_receipts = {n.trigger_id for n in memory.pending if n.message is not None}
        duplicates = {n for n in ready if n.trigger_id in prior_receipts}
        if duplicates:
            self.pending = tuple(n for n in self.pending if n not in duplicates)
            self.save(self.pending, ())
        ready = ready - duplicates
        if not ready or self.out_of_time():
            return
        state = self.delivery.paths.state_dir
        with contextlib.ExitStack() as locks:
            try:
                locks.enter_context(pull_claims.locked(state, wait=False))
                current = pull_claims.load(state / pull_claims.NAME)
            except BlockingIOError:
                self.note("claims-busy", waiting=len(ready))
                return
            except (OSError, ValueError) as exc:
                self.note("claims-unread", error=str(exc))
                return
            due = tuple(n for n in self.pending if n in ready)
            found = poll_memory.Round(replace(memory, pending=self.pending), (), False, due)
            found = poll_worker.reroute_recovered(found, ready, current)
            for line in found.lines:
                self.sink.write(stamp({**line, "apply": True}, self.now))
            self.pending = found.memory.pending
            self.save(self.pending, ())
            if found.ready:
                self.send_findings(found.ready)


def deliver_poll(  # noqa: PLR0913
    delivery: _common.PollDelivery,
    memory: Memory,
    ready: Sequence[Notice],
    sink: Sink,
    branches: Mapping[str, str | None] | None = None,
    *,
    details: Mapping[str, str] | None = None,
) -> tuple[Memory, bool]:
    odd = unknown(memory.pending)
    kept = replace(memory, pending=tuple(n for n in memory.pending if n not in odd))
    deadline = time.monotonic() + POLL_SEND_SECONDS

    def persist(pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        nonlocal kept
        kept = replace(
            kept,
            pending=tuple(n for n in pending if n.kind != "commit-identity"),
            identity_pending=tuple(
                n for n in pending if n.kind == "commit-identity" and n.message is not None
            ),
        )
        for notice in finished:
            kept = told(kept, notice)
        poll_memory.save(delivery.paths.state_dir / poll_memory.NAME, kept)

    def delivered(sent: Sequence[Notice]) -> None:
        nonlocal kept
        for notice in sent:
            kept = remember_identity(kept, notice)
            if notice.kind in ("red", "conflict"):
                kept = told(kept, notice)

    initial_pending = (*kept.pending, *kept.identity_pending)
    ephemeral = tuple(n for n in ready if n.kind == "commit-identity" and n not in initial_pending)
    posting = Posting(
        delivery,
        sink,
        (*initial_pending, *ephemeral),
        persist,
        time.time(),
        deadline,
        failed=bool(odd),
        details=details or {},
        on_delivered=delivered,
    )
    for notice in odd:
        posting.note("dropped", error=f"no message is known for {notice.trigger_id}; dropped")
    groups = list(stored(posting.pending).items())
    later = posting.reconcile(groups, deadline - POLL_SEND_SECONDS / 2)
    due = [n for n in posting.pending if n in ready and n not in delivery.recovered]
    posting.send_findings(due, branches)
    posting.send_recovered(memory, set(posting.pending) & delivery.recovered)
    posting.finish_receipts(later)
    remaining = tuple(n for n in posting.pending if n.kind != "commit-identity")
    remaining_identity = tuple(
        n for n in posting.pending if n.kind == "commit-identity" and n.message is not None
    )
    return replace(kept, pending=remaining, identity_pending=remaining_identity), posting.failed


def deliver_updates(
    ledger: poll_updates.Ledger,
    ready: Sequence[Notice],
    delivery: _common.PollDelivery,
    sink: Sink,
    deadline: float,
) -> bool:
    def persist(pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        nonlocal ledger
        ledger = poll_updates.remember(ledger, pending, finished)
        poll_updates.save(delivery.paths.state_dir / poll_updates.NAME, ledger)

    posting = Posting(delivery, sink, ledger.pending, persist, time.time(), deadline)
    groups = list(stored(ledger.pending).items())
    later = posting.reconcile(groups, (time.monotonic() + deadline) / 2)
    branches = {n.trigger_id: o.base for o in ledger.observations for n in ready if o.matches(n)}
    posting.send_due(ready, branches)
    posting.finish_receipts(later)
    if posting.pending != ledger.pending:
        persist(posting.pending, ())
    return posting.failed


def idle_recipients(paths: _common.ClockPaths, allowed: frozenset[str] | None) -> frozenset[str]:
    sync = paths.config_home / "slimemold/config.toml"
    configured = recipient_list.listed(sync, load_settings(sync, account_home=paths.home))
    return configured if allowed is None else configured & allowed


def preview_idle(
    config: Path, paths: _common.ClockPaths, allowed: frozenset[str] | None, deadline: float
) -> bool:
    try:
        found = poll_idle.thresholds(config.with_name(poll_idle.CONFIG))
    except (ValueError, OSError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("poll", exc)))
        return True
    if found is None:
        return False
    return _preview_idle(paths, allowed, deadline, found[0]) | _preview_silent(
        config, paths, allowed, deadline, found[1]
    )


def _preview_idle(
    paths: _common.ClockPaths, allowed: frozenset[str] | None, deadline: float, threshold: int
) -> bool:
    try:
        ledger = poll_idle.load(paths.state_dir / poll_idle.NAME)
        recipients = idle_recipients(paths, allowed)
        watch = poll_idle.Watch.open(paths.state_dir, paths.env, deadline)
        samples = watch.observe(recipients, threshold) if watch else None
        if samples is None:
            return False
        waiting = poll_idle.unsent(ledger)
        for key, seen in samples.items():
            if seen.notice and key not in ledger.closed:
                notice = poll_idle.reusable(waiting.get(key), seen.notice)
                STDOUT.write(
                    stamp(
                        {
                            "event": "poll",
                            "status": "preview",
                            "kind": notice.kind,
                            "task": notice.repo,
                            "attempt": key,
                            "idle_minutes": seen.minutes,
                            "to": [notice.to],
                            "trigger": notice.trigger_id,
                            **({"problem": seen.problem} if seen.problem else {}),
                        },
                        time.time(),
                    )
                )
        return False
    except (ValueError, OSError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("poll", exc)))
        return True


def _away_agents(services: Services, deadline: float) -> frozenset[str] | None:
    remaining = deadline - time.monotonic()
    if remaining < poll_worker_send.PROBE_SECONDS:
        return None
    try:
        roster = dm_recovery.callboard_roster(services, min(dm_recovery.READ_SECONDS, remaining))
    except dm_recovery.Unavailable:
        return None
    return frozenset(handle for handle, row in roster.items() if row["away"] is not None)


def _agent_blocked(
    paths: _common.ClockPaths,
    jobs: Sequence[Job],
    away: frozenset[str] | None,
    agent: str,
    now: float,
) -> bool:
    if away is None or agent in away:
        return True
    return (
        _common.any_restarting(paths, jobs, [agent], now)
        or _common.provider_held(paths.config_home / "slimemold", agent) is not None
    )


def _preview_silent(
    config: Path,
    paths: _common.ClockPaths,
    allowed: frozenset[str] | None,
    deadline: float,
    threshold: int,
) -> bool:
    try:
        ledger, problem = poll_silent.load(paths.state_dir / poll_silent.NAME)
        if problem is not None:
            _common.to_stderr(json.dumps(_common.error_event("poll", ValueError(problem))))
        sync = paths.config_home / "slimemold/config.toml"
        workers = poll_silent.ready_workers(paths.state_dir)
        if workers is None:
            return False
        opened_agents = poll_silent.open_agents(sync, paths.home, paths.env)
        agents = {} if opened_agents is None else opened_agents[2]
        targets = {**workers, **agents}
        samples = poll_silent.observe(targets, paths.env, idle_recipients(paths, allowed), deadline)
        if samples is None:
            return False
        if opened_agents is None:
            for k in poll_silent.agent_entries(paths.state_dir, ledger):
                samples[k] = poll_silent.Sample("unknown")
        now = time.time()
        cutoff = now - threshold * 60
        current = poll_silent.with_waits(poll_silent.reconcile(ledger, samples), samples, cutoff)
        full = poll_silent.full_subscriptions(config.parent, paths.state_dir, now)

        def emit(kind: str, task: str, aid: str, since: int, **extra: object) -> None:
            p = samples[aid].problem
            ev = {
                "event": "poll",
                "status": "preview",
                "kind": kind,
                "task": task,
                "attempt": aid,
                "silent_since": poll_silent.iso_utc(since),
                **({k: v for k, v in extra.items() if v is not None}),
                **({"problem": p} if p else {}),
            }
            STDOUT.write(stamp(ev, now))

        worker_due = poll_silent.wakes_due(
            current, workers, samples, cutoff, full, per_subscription=True
        )
        used = {w.subscription for w, _ in worker_due if w.subscription is not None}
        agent_candidates = poll_silent.wakes_due(current, agents, samples, cutoff, full | used)
        jobs = _common.scheduled(load_settings(sync, account_home=paths.home).schedule_file)
        away = _away_agents(Services(paths.env), deadline) if agent_candidates else frozenset()
        agent_pool = {
            k: w for k, w in agents.items() if not _agent_blocked(paths, jobs, away, w.lead, now)
        }
        agent_due = poll_silent.wakes_due(
            current, agent_pool, samples, cutoff, full | used, per_subscription=True
        )
        for w, since in (*worker_due, *agent_due):
            emit(
                poll_silent.WAKE_KIND,
                w.task,
                w.attempt,
                since,
                agent=w.lead if w.permanent else None,
                session=w.session,
                subscription=w.subscription,
            )
        for n in poll_silent.leads_due(current, workers, samples, now)[1]:
            key = poll_silent.attempt(n)
            emit(
                n.kind,
                n.repo,
                key,
                current.entries[key].silent_since,
                to=[n.to],
                trigger=n.trigger_id,
            )
        return False
    except (ValueError, OSError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("poll", exc)))
        return True


def _locked_round(
    state: Path, lock_name: str, error_status: str, sink: Sink, run: Callable[[], bool]
) -> bool:
    try:
        with alerts_lock(state / lock_name):
            return run()
    except BlockingIOError:
        return False
    except (OSError, ValueError) as exc:
        update_error(sink, error_status, exc)
        return True


def run_idle_round(
    config: Path, delivery: _common.PollDelivery, sink: Sink, deadline: float
) -> bool:
    switch, state = config.with_name(poll_idle.CONFIG), delivery.paths.state_dir
    idle_path, silent_path = state / poll_idle.NAME, state / poll_silent.NAME

    def run_idle() -> bool:
        q = IdleQueue(idle_path, poll_idle.load(idle_path), sink, poll_idle.save, poll_idle.settled)
        return deliver_queue(
            q, partial(send_idle, switch, q), delivery, deadline, "worker-idle-error"
        )

    def run_silent() -> bool:
        ledger, problem = poll_silent.load(silent_path)
        if problem is not None:
            update_error(sink, "worker-silent-unread", ValueError(problem))
            poll_silent.save(silent_path, ledger)
        q = IdleQueue(silent_path, ledger, sink, poll_silent.save, poll_silent.settled)
        return deliver_queue(
            q, partial(send_silent, config, switch, q), delivery, deadline, "worker-silent-error"
        )

    idle_failed = (
        _locked_round(state, "worker-idle.lock", "worker-idle-error", sink, run_idle)
        if switch.exists() or idle_path.exists()
        else False
    )
    silent_failed = (
        _locked_round(state, poll_silent.LOCK, "worker-silent-error", sink, run_silent)
        if switch.exists() or silent_path.exists()
        else False
    )
    return idle_failed or silent_failed


@dataclass
class IdleQueue[L: (poll_idle.Ledger, poll_silent.Ledger)]:
    path: Path
    ledger: L
    sink: Sink
    save_fn: Callable[[Path, L], None]
    settle_fn: Callable[[L, tuple[Notice, ...], Sequence[Notice]], L]

    def advance(self, current: L) -> None:
        if current == self.ledger:
            return
        for n in self.ledger.pending:
            if n not in current.pending:
                self.sink.write(
                    stamp(
                        {
                            "event": "poll",
                            "status": "withdrawn",
                            "task": n.repo,
                            "attempt": poll_idle.attempt(n),
                            "trigger": n.trigger_id,
                        },
                        time.time(),
                    )
                )
        self.save_fn(self.path, current)
        self.ledger = current

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        self.ledger = self.settle_fn(self.ledger, pending, finished)
        self.save_fn(self.path, self.ledger)


@dataclass
class StaleQueue:
    path: Path
    ledger: poll_stale.Ledger
    sink: Sink

    def keep(self, current: poll_stale.Ledger) -> None:
        if current == self.ledger:
            return
        triggers = {n.trigger_id for n in current.pending}
        gone = [n for n in self.ledger.pending if n.trigger_id not in triggers]
        poll_stale.save(self.path, current)
        self.ledger = current
        for n in gone:
            self.sink.write(stamp(poll_memory.withdrawn(n), time.time()))

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        now = int(time.time())
        self.ledger = poll_stale.settled(self.ledger, pending, finished, now)
        poll_stale.save(self.path, self.ledger)


@dataclass
class WorkflowQueue:
    path: Path
    ledger: poll_workflows.Ledger
    sink: Sink

    def keep(self, current: poll_workflows.Ledger) -> None:
        if current == self.ledger:
            return
        triggers = {n.trigger_id for n in current.pending}
        gone = [n for n in self.ledger.pending if n.trigger_id not in triggers]
        poll_workflows.save(self.path, current)
        self.ledger = current
        for n in gone:
            self.sink.write(stamp(poll_memory.withdrawn(n), time.time()))

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        self.ledger = poll_workflows.settled(self.ledger, pending, finished)
        poll_workflows.save(self.path, self.ledger)


def deliver_workflows(
    queue: WorkflowQueue,
    ready: Sequence[Notice],
    delivery: _common.PollDelivery,
    deadline: float,
) -> bool:
    def send(posting: Posting) -> None:
        agents = dict.fromkeys(n.to for n in ready if n.to is not None)
        for agent in posting.available(agents, lambda name: name):
            due = [n for n in ready if n in posting.pending and n.to == agent]
            if not due:
                continue
            mine, waiting = notice_batch(due, agent)
            posting.post(Letter(agent, mine, poll_workflows.body(queue.ledger, mine, waiting)))

    return deliver_queue(queue, send, delivery, deadline, "workflows-send-error")


@dataclass
class RedReminderQueue:
    path: Path
    ledger: poll_red_reminders.Ledger
    sink: Sink

    def keep(self, current: poll_red_reminders.Ledger) -> None:
        if current == self.ledger:
            return
        triggers = {n.trigger_id for n in current.pending}
        gone = [n for n in self.ledger.pending if n.trigger_id not in triggers]
        poll_red_reminders.save(self.path, current)
        self.ledger = current
        for n in gone:
            self.sink.write(stamp(poll_memory.withdrawn(n), time.time()))

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        now = int(time.time())
        self.ledger = poll_red_reminders.settled(self.ledger, pending, finished, now)
        poll_red_reminders.save(self.path, self.ledger)


@dataclass
class ReleaseQueue:
    path: Path
    ledger: poll_releases.Ledger
    sink: Sink

    def keep(self, current: poll_releases.Ledger) -> None:
        if current == self.ledger:
            return
        triggers = {n.trigger_id for n in current.pending}
        gone = [n for n in self.ledger.pending if n.trigger_id not in triggers]
        poll_releases.save(self.path, current)
        self.ledger = current
        for n in gone:
            self.sink.write(stamp(poll_memory.withdrawn(n), time.time()))

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        self.ledger = poll_releases.settled(self.ledger, pending, finished, int(time.time()))
        poll_releases.save(self.path, self.ledger)


def deliver_red_reminders(  # noqa: PLR0913
    queue: RedReminderQueue,
    view: poll_red_reminders.View | None,
    ready: Sequence[Notice],
    delivery: _common.PollDelivery,
    *,
    deadline: float,
    now: int,
) -> bool:
    def send(posting: Posting) -> None:
        if view is None:
            return
        agents = dict.fromkeys(n.to for n in ready if n.to is not None)
        for agent in posting.available(agents, lambda name: name):
            due = [n for n in ready if n in posting.pending and n.to == agent]
            if not due:
                continue
            mine, waiting = notice_batch(due, agent)
            text = poll_red_reminders.body(queue.ledger, view, mine, now, waiting)
            posting.post(Letter(agent, mine, text))

    return deliver_queue(queue, send, delivery, deadline, "red-reminders-send-error")


def deliver_queue(
    queue: "IdleQueue[poll_idle.Ledger] | IdleQueue[poll_silent.Ledger] | StaleQueue | OwnerQueue | WorkflowQueue | RedReminderQueue | ReleaseQueue",
    send: Callable[[Posting], None],
    delivery: _common.PollDelivery,
    deadline: float,
    status: str,
) -> bool:
    until = deadline - BOARD_SECONDS
    pending = queue.ledger.pending
    posting = Posting(delivery, queue.sink, pending, queue.persist, time.time(), until)
    later = posting.reconcile(list(stored(pending).items()), (time.monotonic() + until) / 2)
    try:
        send(posting)
    except (OSError, ValueError) as exc:
        update_error(queue.sink, status, exc)
        posting.failed = True
    posting.finish_receipts(later)
    if posting.pending != queue.ledger.pending:
        queue.persist(posting.pending, ())
    return posting.failed


def poll_send_gate(
    delivery: _common.PollDelivery, target: str | None, allowed: frozenset[str]
) -> str | None:
    sync = delivery.paths.config_home / "slimemold/config.toml"
    reason = clock_send_gate(
        sync,
        target,
        allowed,
        delivery.jobs,
        as_clock=delivery.as_clock,
        journal=Journal(delivery.paths.state_dir),
    )
    if reason is not None or target is None:
        return reason
    under_way = restart_record.under_way(delivery.paths.state_dir, target, time.time())
    return "restart-window" if under_way else None


def clock_send_gate(  # noqa: PLR0913
    sync: Path,
    target: str | None,
    allowed: frozenset[str],
    jobs: Sequence[Job],
    *,
    as_clock: bool,
    journal: Journal | None = None,
) -> str | None:
    if as_clock:
        policy = service_policy.installed_policy()
        if service_policy.pause_decision(policy.pause_marker).decision != "allowed":
            return "paused"
        allowed = allowed & recipient_list.ceiling(sync, policy)
    if target is None or target not in allowed:
        return "recipient-removed"
    if restart_near(jobs, [target], time.time(), journal=journal):
        return _common.RESTART_WINDOW
    return _common.provider_held(sync.parent, target)


def send_idle(switch: Path, queue: IdleQueue[poll_idle.Ledger], posting: Posting) -> None:
    delivery = posting.delivery
    paths = delivery.paths
    threshold = poll_idle.settings(switch)
    if threshold is None:
        queue.advance(poll_idle.disabled(queue.ledger))
        posting.pending = queue.ledger.pending
        return
    watch = poll_idle.Watch.open(paths.state_dir, paths.env, posting.deadline)
    if watch is None:
        return
    recipients = idle_recipients(paths, delivery.services.clock_recipients)
    samples = watch.observe(recipients, threshold)
    if samples is None:
        return
    current, ready = poll_idle.advance(queue.ledger, samples)
    queue.advance(current)
    posting.pending = queue.ledger.pending
    for notice in posting.available(ready, lambda n: n.to):
        key = poll_idle.attempt(notice)
        fresh = watch.observe(recipients, threshold, only=key)
        if fresh is None:
            break
        current_threshold = poll_idle.settings(switch)
        if current_threshold != threshold:
            if current_threshold is None:
                queue.advance(poll_idle.disabled(queue.ledger))
                posting.pending = queue.ledger.pending
            break
        allowed = idle_recipients(paths, delivery.services.clock_recipients)
        hold = poll_send_gate(delivery, notice.to, allowed)
        if hold == "paused":
            posting.note(hold, target=notice.to)
            break
        if hold == "recipient-removed":
            fresh[key] = poll_idle.Sample("excluded")
        samples.update(fresh)
        current, still_due = poll_idle.advance(queue.ledger, samples)
        queue.advance(current)
        posting.pending = queue.ledger.pending
        if notice not in still_due or posting.out_of_time():
            continue
        if hold is not None:
            posting.note(hold, target=notice.to)
            continue
        if not watch.current():
            break
        posting.post(
            Letter(
                notice.to,
                (notice,),
                poll_idle.body(notice, fresh[key].minutes, fresh[key].problem),
            )
        )


def _send_wake(
    queue: IdleQueue[poll_silent.Ledger],
    posting: Posting,
    w: poll_silent.Worker,
    since: int,
    now: float,
) -> None:
    services = posting.delivery.services
    entry = poll_silent.Entry(since, int(now))
    queue.advance(replace(queue.ledger, entries={**queue.ledger.entries, w.attempt: entry}))
    key = poll_silent.wake_key(w.attempt, since)
    body = poll_silent.agent_wake_body(since, now) if w.permanent else poll_silent.wake_body(since)
    fields = {
        "kind": poll_silent.WAKE_KIND,
        **({"agent": w.lead} if w.permanent else {"task": w.task, "attempt": w.attempt}),
        "key": key,
    }
    try:
        reply = services.call(
            "bellhop",
            "send",
            "--session-only",
            "--urgency",
            "idle",
            w.session,
            body,
            *services.sender,
            "--key",
            key,
            timeout=poll_worker_send.PROBE_SECONDS,
        )
        msg = reply.get("message")
        posting.note(
            "worker-wake", **fields, state=msg.get("state") if isinstance(msg, dict) else None
        )
    except (ServiceError, OSError, ValueError, subprocess.SubprocessError) as exc:
        posting.note("worker-wake-failed", **fields, reason=str(exc))


def _recheck_silent(
    switch: Path,
    found: tuple[int, int],
    queue: IdleQueue[poll_silent.Ledger],
    posting: Posting,
    target: tuple[str, bool],
) -> (
    tuple[
        Mapping[str, poll_silent.Worker],
        poll_silent.Worker | None,
        poll_silent.Sample | None,
        frozenset[str],
    ]
    | None
):
    delivery, paths = posting.delivery, posting.delivery.paths
    key, permanent = target
    sync = paths.config_home / "slimemold/config.toml"
    if permanent:
        opened_a = poll_silent.open_agents(sync, paths.home, paths.env)
        if opened_a is None:
            return None
        store, bver, workers = opened_a
    else:
        opened_w = poll_silent.open_workers(paths.state_dir)
        if opened_w is None:
            return None
        wver, workers = opened_w
    w = workers.get(key)
    fresh = (
        poll_silent.observe({key: w}, paths.env, frozenset({w.lead}), posting.deadline)
        if w is not None
        else {}
    )
    if fresh is None:
        return None
    if permanent:
        away = _away_agents(delivery.services, posting.deadline) if w is not None else frozenset()
        configured = poll_silent.configured_agents(sync, paths.home)
        valid = False
        if configured is not None and away is not None and terminal.bindings_unchanged(store, bver):
            valid = True
            if w is not None and (w.lead not in configured or w.lead in away):
                w = None
    else:
        valid = read_version(paths.state_dir) == wver
    if not valid:
        return None
    if (now_found := poll_idle.thresholds(switch)) != found:
        if now_found is None:
            queue.advance(poll_silent.disabled(queue.ledger))
            posting.pending = queue.ledger.pending
        return None
    return (
        workers,
        w,
        fresh.get(key) if w is not None else None,
        idle_recipients(paths, delivery.services.clock_recipients),
    )


def _wake_due(
    config: Path,
    found: tuple[int, int],
    queue: IdleQueue[poll_silent.Ledger],
    posting: Posting,
    state: tuple[Sequence[tuple[poll_silent.Worker, int]], set[str], dict[str, poll_silent.Sample]],
) -> bool:
    delivery, paths = posting.delivery, posting.delivery.paths
    switch = config.with_name(poll_idle.CONFIG)
    due, woken_subs, samples = state
    for w, _ in due:
        if posting.out_of_time():
            return True
        if w.subscription is not None and w.subscription in woken_subs:
            continue
        checked = _recheck_silent(switch, found, queue, posting, (w.attempt, w.permanent))
        if checked is None:
            return True
        _, fresh_w, fresh_sample, allowed = checked
        if fresh_w is None or fresh_sample is None:
            continue
        samples[w.attempt] = fresh_sample
        cutoff = time.time() - found[1] * 60
        queue.advance(poll_silent.with_waits(queue.ledger, {w.attempt: fresh_sample}, cutoff))
        hold = _common.held(delivery, fresh_w.lead if fresh_w.permanent else None)
        if hold == "paused":
            posting.note("paused", waiting=len(posting.pending))
            return True
        if hold is not None:
            continue
        if delivery.as_clock:
            allowed &= recipient_list.ceiling(
                paths.config_home / "slimemold/config.toml", service_policy.installed_policy()
            )
        if fresh_w.lead not in allowed or posting.out_of_time():
            continue
        now = time.time()
        full = poll_silent.full_subscriptions(config.parent, paths.state_dir, now) | woken_subs
        still = poll_silent.wakes_due(
            queue.ledger, {w.attempt: fresh_w}, {w.attempt: fresh_sample}, now - found[1] * 60, full
        )
        if not still:
            continue
        fresh_w, since = still[0]
        if fresh_w.subscription is not None:
            woken_subs.add(fresh_w.subscription)
        _send_wake(queue, posting, fresh_w, since, now)
    return False


def _post_silent_leads(
    switch: Path,
    found: tuple[int, int],
    queue: IdleQueue[poll_silent.Ledger],
    posting: Posting,
    state: tuple[Mapping[str, poll_silent.Worker], dict[str, poll_silent.Sample]],
) -> bool:
    delivery = posting.delivery
    workers, samples = state
    current, ready = poll_silent.leads_due(queue.ledger, workers, samples, time.time())
    queue.advance(current)
    posting.pending = queue.ledger.pending
    for notice in posting.available(ready, lambda n: n.to):
        key = poll_silent.attempt(notice)
        checked = _recheck_silent(switch, found, queue, posting, (key, False))
        if checked is None:
            return True
        fresh_workers, fresh_w, fresh_sample, allowed = checked
        hold = poll_send_gate(delivery, notice.to, allowed)
        if hold == "paused":
            posting.note(hold, target=notice.to)
            return True
        if hold == "recipient-removed":
            samples[key] = poll_silent.Sample("excluded")
        elif fresh_w is None or fresh_sample is None:
            samples.pop(key, None)
        else:
            samples[key] = fresh_sample
        now = time.time()
        reconciled = poll_silent.with_waits(
            poll_silent.reconcile(queue.ledger, samples), samples, now - found[1] * 60
        )
        current, still_due = poll_silent.leads_due(reconciled, fresh_workers, samples, now)
        queue.advance(current)
        posting.pending = queue.ledger.pending
        if notice not in still_due or posting.out_of_time():
            continue
        if hold is not None:
            posting.note(hold, target=notice.to)
            continue
        text = poll_silent.lead_body(
            notice.repo, key, queue.ledger.entries[key], samples[key].problem
        )
        posting.post(Letter(notice.to, (notice,), text))
    return False


def send_silent(
    config: Path, switch: Path, queue: IdleQueue[poll_silent.Ledger], posting: Posting
) -> None:
    delivery, paths = posting.delivery, posting.delivery.paths
    found = poll_idle.thresholds(switch)
    if found is None:
        queue.advance(poll_silent.disabled(queue.ledger))
        posting.pending = queue.ledger.pending
        return
    sync = paths.config_home / "slimemold/config.toml"
    workers = poll_silent.ready_workers(paths.state_dir)
    if workers is None:
        return
    opened_agents = poll_silent.open_agents(sync, paths.home, paths.env)
    agents = {} if opened_agents is None else opened_agents[2]
    targets = {**workers, **agents}
    recipients = idle_recipients(paths, delivery.services.clock_recipients)
    samples = poll_silent.observe(targets, paths.env, recipients, posting.deadline)
    if samples is None:
        return
    if opened_agents is None:
        for k in poll_silent.agent_entries(paths.state_dir, queue.ledger):
            samples[k] = poll_silent.Sample("unknown")
    now = time.time()
    cutoff = now - found[1] * 60
    queue.advance(
        poll_silent.with_waits(poll_silent.reconcile(queue.ledger, samples), samples, cutoff)
    )
    posting.pending = queue.ledger.pending
    full = poll_silent.full_subscriptions(config.parent, paths.state_dir, now)
    woken_subs: set[str] = set()
    worker_due = poll_silent.wakes_due(queue.ledger, workers, samples, cutoff, full)
    if _wake_due(config, found, queue, posting, (worker_due, woken_subs, samples)):
        return
    if _post_silent_leads(switch, found, queue, posting, (workers, samples)):
        return
    agent_due = poll_silent.wakes_due(queue.ledger, agents, samples, cutoff, full | woken_subs)
    _wake_due(config, found, queue, posting, (agent_due, woken_subs, samples))
    if poll_idle.thresholds(switch) != found:
        return
    for w in poll_silent.no_effect_due(queue.ledger, agents, samples, time.time()):
        entry = queue.ledger.entries[w.attempt]
        entries = {**queue.ledger.entries, w.attempt: replace(entry, told=True)}
        queue.advance(replace(queue.ledger, entries=entries))
        p = samples[w.attempt].problem
        posting.note(
            "worker-wake-no-effect",
            kind=poll_silent.WAKE_KIND,
            agent=w.lead,
            silent_since=poll_silent.iso_utc(entry.silent_since),
            woke_at=poll_silent.iso_utc(entry.woke_at),
            **({"problem": p} if p else {}),
        )


@dataclass(frozen=True)
class StaleInputs:
    settings: PollSettings
    quiet_days: int
    parked: stale_pulls.Store
    stored: Mapping[str, pull_list.Entry]


def stale_inputs(
    config: Path, state: Path, settings: PollSettings | None = None
) -> StaleInputs | None:
    quiet_days = stale_pulls.load_quiet_days(config.with_name(stale_pulls.CONFIG))
    if quiet_days is None:
        return None
    settings = settings or _common.poll_settings(config)
    parked = stale_pulls.load(state / stale_pulls.NAME)
    return StaleInputs(settings, quiet_days, parked, _common.stored_pulls(settings, state))


def stale_view(inputs: StaleInputs, state: Path) -> poll_stale.View:
    claims = pull_claims.load(state / pull_claims.NAME)
    return poll_stale.view(
        inputs.settings,
        inputs.stored,
        inputs.parked,
        quiet_days=inputs.quiet_days,
        agent_now=poll_worker.agent_now(inputs.settings, claims),
    )


def preview_stale(
    config: Path, settings: PollSettings, paths: _common.ClockPaths, allowed: frozenset[str] | None
) -> bool:
    state = paths.state_dir
    try:
        inputs = stale_inputs(config, state, settings)
        if inputs is None:
            return False
        seen = stale_view(inputs, state)
    except (ValueError, OSError) as exc:
        update_error(STDOUT, "stale-pulls-error", exc)
        return False
    try:
        _, ready = poll_stale.advance(
            poll_stale.load(state / poll_stale.NAME), seen, int(time.time())
        )
        recipients = idle_recipients(paths, allowed) if ready else frozenset()
    except (ValueError, OSError) as exc:
        _common.to_stderr(json.dumps(_common.error_event("poll", exc)))
        return True
    for agent in dict.fromkeys(n.to or "" for n in ready):
        mine, waiting = notice_batch(ready, agent)
        shown = (
            {"status": "preview", "to": [agent], "text": poll_stale.body(seen, mine, waiting)}
            if agent in recipients
            else {"status": "recipient-removed", "target": agent}
        )
        triggers = [n.trigger_id for n in mine]
        line = {"event": "poll", "kind": poll_stale.KIND, **shown, "triggers": triggers}
        STDOUT.write(stamp(line, time.time()))
    return False


def run_stale_round(
    config: Path, delivery: _common.PollDelivery, sink: Sink, deadline: float, *, listed: bool
) -> bool:
    state = delivery.paths.state_dir
    path = state / poll_stale.NAME

    def look() -> StaleView | None:
        try:
            if not listed or load_poll(config) != delivery.settings:
                return None
            inputs = stale_inputs(config, state, delivery.settings)
            return None if inputs is None else (stale_view(inputs, state), inputs.stored)
        except (OSError, ValueError):
            return None

    try:
        looked = look()
        if looked is None:
            needed = poll_stale.awaits_receipt(path)
        else:
            needed = bool(looked[0].sure) or path.exists()
        if not needed:
            return False
        with alerts_lock(state / poll_stale.LOCK):
            queue = StaleQueue(path, poll_stale.load(path), sink)
            send = partial(send_stale, look, queue)
            return deliver_queue(queue, send, delivery, deadline, "stale-nudge-error")
    except BlockingIOError:
        return False
    except (OSError, ValueError) as exc:
        update_error(sink, "stale-nudge-error", exc)
        return True


def send_stale(look: Callable[[], StaleView | None], queue: StaleQueue, posting: Posting) -> None:
    delivery = posting.delivery

    def refresh() -> tuple[poll_stale.View, tuple[Notice, ...]] | None:
        looked = look()
        if looked is None:
            return None
        seen, stored = looked
        told = stale_pulls.remaining(queue.ledger.told, delivery.settings, stored)
        ledger, ready = poll_stale.advance(replace(queue.ledger, told=told), seen, int(time.time()))
        queue.keep(ledger)
        posting.pending = queue.ledger.pending
        return seen, ready

    first = refresh()
    if first is None:
        return
    agents = dict.fromkeys(n.to for n in first[1])
    for agent in posting.available(agents, lambda agent: agent):
        allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
        hold = poll_send_gate(delivery, agent, allowed)
        if hold is not None:
            posting.note(hold, target=agent)
            if hold == "paused":
                break
            continue
        current = refresh()
        if current is None:
            break
        seen, ready = current
        mine, waiting = notice_batch(ready, agent or "")
        if mine and not posting.out_of_time():
            posting.post(Letter(agent, mine, poll_stale.body(seen, mine, waiting)))


TASK_ERRORS = (ValueError, OSError, TypeError, KeyError, RecursionError, OverflowError)


STALLED_ERROR = "stalled-task-error"


READY_ERROR = "ready-task-error"
OwnerLedger = poll_stalled.Ledger | poll_ready.Ledger


def save_owner_ledger(path: Path, ledger: OwnerLedger) -> None:
    if isinstance(ledger, poll_ready.Ledger):
        poll_ready.save(path, ledger)
        return
    poll_stalled.save(path, ledger, poll_stalled.STALLED)


def settle_owner_ledger(
    ledger: OwnerLedger, pending: tuple[Notice, ...], finished: Sequence[Notice], now: int
) -> OwnerLedger:
    if isinstance(ledger, poll_ready.Ledger):
        return poll_ready.settled(ledger, pending, finished, now)
    return poll_stalled.settled(ledger, pending, finished, now)


@dataclass(frozen=True)
class OwnerSample:
    view: poll_stalled.View | poll_ready.View
    observed: stalled_probe.Observation | None

    def advance(self, ledger: OwnerLedger) -> tuple[OwnerLedger, tuple[Notice, ...]]:
        if isinstance(self.view, poll_ready.View) and isinstance(ledger, poll_ready.Ledger):
            return poll_ready.advance(ledger, self.view)
        if isinstance(self.view, poll_stalled.View) and isinstance(ledger, poll_stalled.Ledger):
            return poll_stalled.advance(ledger, self.view)
        raise TypeError("mismatched owner view and ledger")

    def body(self, mine: Sequence[Notice], waiting: int) -> str:
        if isinstance(self.view, poll_ready.View):
            owner = mine[0].to if mine else None
            return poll_ready.body(mine, waiting, running=self.view.is_running(owner))
        return poll_stalled.body(mine, waiting, self.view.now)


@dataclass(frozen=True)
class OwnerRound:
    switch: Path
    paths: _common.ClockPaths
    rule: int | poll_ready.Settings

    @property
    def sync(self) -> Path:
        return self.paths.config_home / "slimemold/config.toml"

    def rule_current(self) -> bool:
        if isinstance(self.rule, poll_ready.Settings):
            return poll_ready.settings(self.switch) == self.rule
        return poll_stalled.settings(self.switch) == self.rule

    def gate(
        self, agents: Sequence[str], agents_dir: Path, now: float
    ) -> poll_ready.PaceGate | poll_ready.RoomGate | None:
        if not isinstance(self.rule, poll_ready.Settings) or self.rule.pace is None:
            return None
        policy, config, state = self.rule.pace, self.sync.parent, self.paths.state_dir
        if isinstance(policy, poll_ready.RoomPolicy):
            return poll_ready.room_gate(policy, agents_dir, config, state, now)
        return poll_ready.pace_gate(policy, config, state, agents, now)

    def look(self, deadline: float) -> OwnerSample | None:
        if time.monotonic() + stalled_probe.READ_SECONDS > deadline:
            return None
        if not self.rule_current():
            return None
        sync = load_settings(self.sync, account_home=self.paths.home)
        recipients = recipient_list.listed(self.sync, sync)
        agents = load_agents(sync.agents_dir)
        if deadline - time.monotonic() < stalled_probe.READ_SECONDS:
            return None
        path = self.sync.with_name(work.CONFIG)
        if isinstance(self.rule, poll_ready.Settings):
            ready = poll_ready.read(self.rule, self.paths.env)
            hours = None
        else:
            listed, settings = work.read_tasks(path, self.paths.env, int(time.time()))
            if listed.value is None:
                raise ValueError(f"{work.CONFIG}: the task list could not be read")
            stalled = poll_stalled.tasks(listed.value)
            hours = self.rule
        observed = stalled_probe.observe(
            agents, self.paths.state_dir, self.paths.env, hours, deadline
        )
        if (
            not self.rule_current()
            or (isinstance(self.rule, int) and work.settings(path) != settings)
            or load_settings(self.sync, account_home=self.paths.home) != sync
            or recipient_list.listed(self.sync, sync) != recipients
            or load_agents(sync.agents_dir) != agents
        ):
            return None
        if observed is not None and not observed.current():
            observed = None
        activity = observed.activity if observed else None
        now = observed.observation_time if observed else int(time.time())
        if isinstance(self.rule, poll_ready.Settings):
            gate = self.gate([agent.name for agent in agents], sync.agents_dir, now)
            return OwnerSample(
                poll_ready.View(ready, recipients, activity, now, self.rule.minutes, pace=gate),
                observed,
            )
        return OwnerSample(
            poll_stalled.View(
                stalled,
                frozenset(a.name for a in agents),
                recipients,
                activity,
                now,
                self.rule,
            ),
            observed,
        )


@dataclass(frozen=True)
class OwnerRule:
    config: str
    name: str
    lock: str
    kind: str
    error: str
    settings: Callable[[Path], int | poll_ready.Settings | None]
    load: Callable[[Path], OwnerLedger]


OWNER_RULES = (
    OwnerRule(
        poll_stalled.CONFIG,
        poll_stalled.NAME,
        poll_stalled.LOCK,
        poll_stalled.KIND,
        STALLED_ERROR,
        poll_stalled.settings,
        poll_stalled.load,
    ),
    OwnerRule(
        poll_ready.CONFIG,
        poll_ready.NAME,
        poll_ready.LOCK,
        poll_ready.KIND,
        READY_ERROR,
        poll_ready.settings,
        poll_ready.load,
    ),
)


def preview_owners(
    config: Path, paths: _common.ClockPaths, allowed: frozenset[str] | None, deadline: float
) -> bool:
    failed = False
    for rule in OWNER_RULES:
        try:
            switch = config.with_name(rule.config)
            settings = rule.settings(switch)
            if (
                settings is None
                or (sample := OwnerRound(switch, paths, settings).look(deadline)) is None
            ):
                continue
            ledger = rule.load(paths.state_dir / rule.name)
            _, ready = sample.advance(ledger)
            if isinstance(sample.view, poll_ready.View) and isinstance(ledger, poll_ready.Ledger):
                for target, reason in poll_ready.pace_errors(ledger, sample.view).items():
                    if allowed is not None and target not in allowed:
                        continue
                    STDOUT.write(
                        stamp(
                            {
                                "event": "poll",
                                "status": rule.error,
                                "target": target,
                                "error": reason,
                            },
                            time.time(),
                        )
                    )
                    failed = True
                for held in poll_ready.held_tasks(ledger, sample.view):
                    if allowed is not None and held.owner not in allowed:
                        continue
                    row: dict[str, object] = {
                        "event": "poll",
                        "status": "held",
                        "kind": rule.kind,
                        "target": held.owner,
                        "task": held.task,
                        "reason": held.reason,
                    }
                    STDOUT.write(stamp(row, time.time()))
            for agent in dict.fromkeys(n.to for n in ready if n.to is not None):
                if allowed is not None and agent not in allowed:
                    continue
                mine, waiting = notice_batch(ready, agent)
                line = {
                    "event": "poll",
                    "status": "preview",
                    "kind": rule.kind,
                    "to": [agent],
                    "text": sample.body(mine, waiting),
                    "triggers": [n.trigger_id for n in mine],
                }
                STDOUT.write(stamp(line, time.time()))
        except TASK_ERRORS as exc:
            update_error(STDOUT, rule.error, exc)
            failed = True
    return failed


@dataclass
class OwnerQueue:
    path: Path
    ledger: OwnerLedger
    sink: Sink

    def keep(self, current: OwnerLedger) -> None:
        if current == self.ledger:
            return
        live = {n.trigger_id for n in current.pending}
        gone = [n for n in self.ledger.pending if n.trigger_id not in live]
        save_owner_ledger(self.path, current)
        self.ledger = current
        for n in gone:
            self.sink.write(
                stamp(
                    {
                        "event": "poll",
                        "status": "withdrawn",
                        "kind": n.kind,
                        "task": n.repo,
                        "trigger": n.trigger_id,
                    },
                    time.time(),
                ),
                n.trigger_id,
            )

    def persist(self, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> None:
        self.ledger = settle_owner_ledger(self.ledger, pending, finished, int(time.time()))
        try:
            save_owner_ledger(self.path, self.ledger)
        except OSError:
            save_owner_ledger(self.path, self.ledger)


def run_owner_rounds(
    config: Path, delivery: _common.PollDelivery, sink: Sink, deadline: float
) -> bool:
    failed = False
    for rule in OWNER_RULES:
        if run_owner_round(rule, config, delivery, sink, deadline):
            failed = True
    return failed


def run_owner_round(
    rule: OwnerRule, config: Path, delivery: _common.PollDelivery, sink: Sink, deadline: float
) -> bool:
    switch = config.with_name(rule.config)
    state = delivery.paths.state_dir
    try:
        if time.monotonic() >= deadline - BOARD_SECONDS:
            return False
        settings = rule.settings(switch)
        if settings is None:
            return False
        with alerts_lock(state / rule.lock):
            path = state / rule.name
            queue = OwnerQueue(path, rule.load(path), sink)
            round_ = OwnerRound(switch, delivery.paths, settings)
            return deliver_queue(
                queue, partial(send_owner, round_, queue), delivery, deadline, rule.error
            )
    except BlockingIOError:
        return False
    except TASK_ERRORS as exc:
        update_error(sink, rule.error, exc)
        return True


PRE_STORAGE_REFUSALS = frozenset(
    {"target_not_found", "no_route", "usage", "invalid_config", "target_ambiguous"}
)
READY_SETTLED_STATES = frozenset({"confirmed", "read"})
READY_WAITING_STATES = frozenset({"pending", "sending"})
UNCONFIRMED, HOLD = "unconfirmed", "hold"


def definite_pre_storage_refusal(payload: Mapping[str, object]) -> bool:
    if payload.get("status") != "error" or payload.get("message") is not None:
        return False
    error = payload.get("error")
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    return isinstance(code, str) and code in PRE_STORAGE_REFUSALS


def ready_key_conflict(reply: Mapping[str, object], asked: str) -> bool:
    message = reply.get("message")
    warnings = reply.get("warnings")
    if not isinstance(message, dict) or not isinstance(warnings, list):
        return False
    written = message.get("id")
    if (
        not isinstance(written, str)
        or poll_ready.BELLHOP_ID.fullmatch(written) is None
        or message.get("key") != asked
    ):
        return False
    expected = f"key '{asked}' is already stored for {written} with another target or text"
    return expected in warnings


def ready_outcome(
    message: object, session: str, asked: str, *, expected_id: str | None = None
) -> tuple[str, str | None, str]:
    if not isinstance(message, dict):
        return HOLD, None, "invalid Bellhop message"
    written, target = message.get("id"), message.get("target")
    if (
        not isinstance(written, str)
        or poll_ready.BELLHOP_ID.fullmatch(written) is None
        or (expected_id is not None and written != expected_id)
        or not isinstance(target, dict)
        or target.get("kind") != "session"
        or target.get("session_id") != session
        or message.get("key") != asked
    ):
        return HOLD, None, "Bellhop message does not match pinned receipt"
    state, detail = message.get("state"), message.get("detail")
    if not isinstance(state, str) or (detail is not None and not isinstance(detail, str)):
        return HOLD, written, f"{written} has malformed state or detail"
    if state in READY_WAITING_STATES:
        result = (WAITING, f"stored as {written}, not pushed yet")
    elif state in READY_SETTLED_STATES:
        result = (DONE, "")
    elif state == "sent":
        result = (
            (UNCONFIRMED, detail)
            if detail is not None and detail.startswith("outcome unknown")
            else (DONE, "")
        )
    elif state == "failed":
        result = (FAILED, f"{written} is failed: {detail or 'no detail'}")
    else:
        result = (HOLD, f"{written} has unrecognized state {state!r}")
    return result[0], written, result[1]


def drop_ready_receipts(queue: OwnerQueue, batch: Sequence[poll_ready.Receipt]) -> None:
    if not isinstance(queue.ledger, poll_ready.Ledger):
        return
    drop = {r.mark for r in batch}
    remaining = tuple(r for r in queue.ledger.receipts if r.mark not in drop)
    queue.ledger = replace(queue.ledger, receipts=remaining)


def settle_ready_unconfirmed(
    queue: OwnerQueue,
    posting: Posting,
    batch: Sequence[poll_ready.Receipt],
    message: str | None,
    reason: str,
) -> None:
    agent = batch[0].to
    notices = tuple(r.notice() for r in batch)
    drop_ready_receipts(queue, batch)
    posting.pending = tuple(n for n in posting.pending if n not in notices)
    for notice in notices:
        row: dict[str, object] = {
            "event": "poll",
            "status": "unconfirmed",
            "kind": notice.kind,
            "task": notice.repo,
            "target": agent,
            "message": message,
            "reason": reason,
            "apply": True,
        }
        posting.sink.write(stamp(row, posting.now), notice.trigger_id)
    queue.persist(posting.pending, notices)


def retain_ready_id(
    queue: OwnerQueue, posting: Posting, batch: Sequence[poll_ready.Receipt], written: str
) -> None:
    if not isinstance(queue.ledger, poll_ready.Ledger):
        return
    updated = {r.mark: replace(r, message=written) for r in batch}
    queue.ledger = replace(
        queue.ledger,
        receipts=tuple(updated.get(r.mark, r) for r in queue.ledger.receipts),
    )
    queue.persist(posting.pending, ())


def fail_ready_batch(
    queue: OwnerQueue, posting: Posting, batch: Sequence[poll_ready.Receipt], error: str
) -> None:
    agent = batch[0].to
    notices = tuple(r.notice() for r in batch)
    drop_ready_receipts(queue, batch)
    posting.pending = (*posting.pending, *notices)
    posting.settle(notices, agent, FAILED, None, error)


def apply_ready_send_outcome(
    queue: OwnerQueue,
    posting: Posting,
    batch: Sequence[poll_ready.Receipt],
    outcome: tuple[str, str | None, str],
    fallback_error: str,
) -> None:
    agent = batch[0].to
    state, written, why = outcome
    if state == DONE:
        drop_ready_receipts(queue, batch)
        posting.settle(tuple(r.notice() for r in batch), agent, DONE, written, "")
    elif state == UNCONFIRMED:
        settle_ready_unconfirmed(queue, posting, batch, written, why)
    elif state == WAITING and written is not None:
        retain_ready_id(queue, posting, batch, written)
        posting.note("waiting", target=agent, message=written)
    elif state == FAILED:
        fail_ready_batch(queue, posting, batch, why or fallback_error)
    else:
        if written is not None:
            retain_ready_id(queue, posting, batch, written)
        posting.note("waiting", target=agent, message=written, reason=why or fallback_error)


def send_running_batch(
    queue: OwnerQueue, posting: Posting, batch: Sequence[poll_ready.Receipt]
) -> None:
    if not batch or not isinstance(queue.ledger, poll_ready.Ledger):
        return
    first = batch[0]
    agent, session, asked, text = first.to, first.session, first.key, first.text
    services = posting.delivery.services
    try:
        reply = services.call(
            "bellhop",
            "send",
            "--session-only",
            session,
            text,
            *services.sender,
            "--key",
            asked,
            timeout=poll_worker_send.PROBE_SECONDS,
        )
        message = reply.get("message")
        reused = ready_key_conflict(reply, asked)
        error = "Bellhop did not store a message"
    except ServiceError as exc:
        message = exc.payload.get("message")
        reused = ready_key_conflict(exc.payload, asked)
        error = str(exc)
        if not reused and not isinstance(message, dict):
            if definite_pre_storage_refusal(exc.payload):
                fail_ready_batch(queue, posting, batch, error)
            else:
                posting.note("waiting", target=agent, reason=error)
            return
    except (*SEND_ERRORS, ValueError, TypeError, KeyError) as exc:
        posting.note("waiting", target=agent, reason=str(exc))
        return
    if reused:
        fail_ready_batch(queue, posting, batch, "Bellhop holds another message under its key")
        return
    apply_ready_send_outcome(queue, posting, batch, ready_outcome(message, session, asked), error)


def reconcile_stored_ready(
    queue: OwnerQueue, posting: Posting, batch: Sequence[poll_ready.Receipt]
) -> None:
    first = batch[0]
    agent, written, session, asked = first.to, first.message, first.session, first.key
    if written is None:
        return
    try:
        reply = posting.delivery.services.call(
            "bellhop", "status", written, timeout=poll_worker_send.PROBE_SECONDS
        )
        all_rows = service_rows(reply, "messages")
    except (*SEND_ERRORS, ValueError, TypeError, KeyError):
        return
    if not all_rows:
        warnings = reply.get("warnings")
        missing = f"unknown message id {written}"
        if reply.get("status") == "ok" and isinstance(warnings, list) and missing in warnings:
            settle_ready_unconfirmed(queue, posting, batch, written, missing)
        return
    if len(all_rows) != 1:
        return
    state, _, error = ready_outcome(all_rows[0], session, asked, expected_id=written)
    if state in (WAITING, HOLD):
        return
    if state == FAILED and _common.held(posting.delivery, agent) is not None:
        return
    if state == DONE:
        drop_ready_receipts(queue, batch)
        posting.settle(tuple(r.notice() for r in batch), agent, DONE, written, "")
    elif state == UNCONFIRMED:
        settle_ready_unconfirmed(queue, posting, batch, written, error)
    else:
        fail_ready_batch(queue, posting, batch, error)


def reconcile_ready_receipts(queue: OwnerQueue, posting: Posting) -> None:
    if not isinstance(queue.ledger, poll_ready.Ledger) or not queue.ledger.receipts:
        return
    groups: dict[tuple[str, str, str, str], list[poll_ready.Receipt]] = {}
    for receipt in queue.ledger.receipts:
        if receipt.message is None:
            continue
        key = (receipt.to, receipt.message, receipt.session, receipt.key)
        groups.setdefault(key, []).append(receipt)
    for batch in groups.values():
        if posting.out_of_time():
            break
        reconcile_stored_ready(queue, posting, batch)


def pinned_batch_eligible(view: poll_ready.View, batch: Sequence[poll_ready.Receipt]) -> str | None:
    agent = batch[0].to
    if agent not in view.recipients:
        return "pinned ready-task request retired: recipient no longer allowed"
    for receipt in batch:
        uid = receipt.mark.partition(".")[0]
        task = view.tasks.get(uid)
        if task is None or task.waiting or not task.linked or task.owner != agent:
            return (
                f"pinned ready-task request retired: {receipt.repo} is no longer eligible "
                f"for {agent}"
            )
    return None


def pinned_groups(ledger: OwnerLedger) -> list[list[poll_ready.Receipt]]:
    if not isinstance(ledger, poll_ready.Ledger):
        return []
    groups: dict[tuple[str, str, str, str], list[poll_ready.Receipt]] = {}
    for receipt in ledger.receipts:
        if receipt.message is None:
            key = (receipt.to, receipt.session, receipt.key, receipt.text)
            groups.setdefault(key, []).append(receipt)
    return list(groups.values())


def ready_replay_hold(delivery: _common.PollDelivery, agent: str, posting: Posting) -> str | None:
    allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
    hold = poll_send_gate(delivery, agent, allowed)
    if hold is not None and hold != "recipient-removed":
        posting.note(hold, target=agent)
    return hold


def replay_pinned_ready(
    round_: OwnerRound,
    queue: OwnerQueue,
    posting: Posting,
    refresh: Callable[[], tuple[OwnerSample, tuple[Notice, ...]] | None],
) -> None:
    groups = pinned_groups(queue.ledger)
    if not groups:
        return
    delivery = posting.delivery
    for batch in posting.available(groups, lambda items: items[0].to):
        agent = batch[0].to
        if (hold := ready_replay_hold(delivery, agent, posting)) not in (None, "recipient-removed"):
            if hold == "paused":
                break
            continue
        if (fresh := refresh()) is None:
            break
        if (hold := ready_replay_hold(delivery, agent, posting)) not in (None, "recipient-removed"):
            if hold == "paused":
                break
            continue
        if not round_.rule_current():
            break
        sample, _ = fresh
        if not isinstance(sample.view, poll_ready.View):
            continue
        problem = (
            "pinned ready-task request retired: recipient no longer allowed"
            if hold == "recipient-removed"
            else pinned_batch_eligible(sample.view, batch)
        )
        if problem is not None:
            settle_ready_unconfirmed(queue, posting, batch, None, problem)
            continue
        if not posting.out_of_time():
            send_running_batch(queue, posting, batch)


def post_running_ready(queue: OwnerQueue, posting: Posting, session: str, letter: Letter) -> None:
    agent = letter.to
    if agent is None or not isinstance(queue.ledger, poll_ready.Ledger):
        return
    try:
        posting.delivery.services.check_recipient(agent)
    except SenderConfigurationError as exc:
        posting.failed = True
        posting.note("send-blocked", target=agent, error=str(exc))
        return
    except SEND_ERRORS as exc:
        posting.settle(letter.notices, agent, FAILED, None, str(exc))
        return
    asked = f"slimemold-ready-{uuid4().hex}"
    pinned = tuple(
        poll_ready.Receipt(agent, n.repo, n.mark, session, asked, None, letter.text, n.tries)
        for n in letter.notices
    )
    queue.ledger = replace(queue.ledger, receipts=(*queue.ledger.receipts, *pinned))
    posting.pending = tuple(n for n in posting.pending if n not in letter.notices)
    queue.persist(posting.pending, ())
    send_running_batch(queue, posting, pinned)


def report_ready_pace_errors(
    queue: OwnerQueue,
    sample: OwnerSample,
    posting: Posting,
    reported: set[tuple[str, str]],
) -> None:
    if not isinstance(sample.view, poll_ready.View) or not isinstance(
        queue.ledger, poll_ready.Ledger
    ):
        return
    for target, reason in poll_ready.pace_errors(queue.ledger, sample.view).items():
        if (target, reason) in reported:
            continue
        reported.add((target, reason))
        posting.failed = True
        posting.sink.write(
            stamp(
                {
                    "event": "poll",
                    "status": READY_ERROR,
                    "target": target,
                    "error": reason,
                },
                time.time(),
            )
        )


def owner_recipients(
    round_: OwnerRound, delivery: _common.PollDelivery, recipients: frozenset[str]
) -> frozenset[str]:
    if delivery.services.clock_recipients is not None:
        recipients &= delivery.services.clock_recipients
    if delivery.as_clock:
        recipients &= recipient_list.ceiling(round_.sync, service_policy.installed_policy())
    return recipients


def pace_recheck_sample(round_: OwnerRound, sample: OwnerSample, agent: str) -> OwnerSample | None:
    if not isinstance(sample.view, poll_ready.View) or sample.view.pace is None:
        return None
    sync = load_settings(round_.sync, account_home=round_.paths.home)
    one = round_.gate((agent,), sync.agents_dir, time.time())
    prior = sample.view.pace
    if isinstance(one, poll_ready.RoomGate):
        return replace(sample, view=replace(sample.view, pace=one))
    if one is None or isinstance(prior, poll_ready.RoomGate):
        return None
    levels = {name: level for name, level in prior.levels.items() if name != agent}
    if agent in one.levels:
        levels[agent] = one.levels[agent]
    held = (prior.held - {agent}) | (one.held & {agent})
    errors = {name: reason for name, reason in prior.errors.items() if name != agent}
    if agent in one.errors:
        errors[agent] = one.errors[agent]
    merged = poll_ready.PaceGate(prior.policy, levels, held, errors)
    return replace(sample, view=replace(sample.view, pace=merged))


@dataclass(frozen=True)
class OwnerBatch:
    agent: str
    mine: tuple[Notice, ...]
    waiting: int
    original: set[str]
    reported: set[tuple[str, str]]


def deliver_owner_batch(
    round_: OwnerRound,
    queue: OwnerQueue,
    sample: OwnerSample,
    posting: Posting,
    batch: OwnerBatch,
) -> bool:
    if (
        isinstance(sample.view, poll_ready.View)
        and (session := sample.view.running_session(batch.agent)) is not None
    ):
        letter = Letter(batch.agent, batch.mine, sample.body(batch.mine, batch.waiting))
        post_running_ready(queue, posting, session, letter)
        return False
    mine, waiting = batch.mine, batch.waiting
    if (rechecked := pace_recheck_sample(round_, sample, batch.agent)) is not None:
        report_ready_pace_errors(queue, rechecked, posting, batch.reported)
        current, still_ready = rechecked.advance(queue.ledger)
        queue.keep(current)
        posting.pending = current.pending
        mine, waiting = notice_batch(
            [n for n in still_ready if n.trigger_id in batch.original], batch.agent
        )
        if not mine:
            return False
        hold = _common.held(posting.delivery, batch.agent)
        if hold is not None:
            posting.note(hold, target=batch.agent)
            return hold == "paused"
        if not (
            round_.rule_current()
            and sample.observed is not None
            and sample.observed.current()
            and not posting.out_of_time()
        ):
            return False
    posting.post(Letter(batch.agent, mine, sample.body(mine, waiting)))
    return False


def send_owner(round_: OwnerRound, queue: OwnerQueue, posting: Posting) -> None:
    reconcile_ready_receipts(queue, posting)
    reported_errors: set[tuple[str, str]] = set()

    def refresh() -> tuple[OwnerSample, tuple[Notice, ...]] | None:
        sample = round_.look(posting.deadline)
        if sample is None:
            return None
        recipients = owner_recipients(round_, posting.delivery, sample.view.recipients)
        sample = replace(sample, view=replace(sample.view, recipients=recipients))
        report_ready_pace_errors(queue, sample, posting, reported_errors)
        current, ready = sample.advance(queue.ledger)
        queue.keep(current)
        posting.pending = current.pending
        return sample, ready

    first = refresh()
    if first is None:
        return
    replay_pinned_ready(round_, queue, posting, refresh)
    delivery = posting.delivery
    agents = dict.fromkeys(n.to for n in first[1] if n.to is not None)
    original = {n.trigger_id for n in first[1]}
    for agent in posting.available(agents, lambda agent: agent):
        allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
        hold = poll_send_gate(delivery, agent, allowed)
        if hold is not None:
            posting.note(hold, target=agent)
            if hold == "paused":
                break
            continue
        fresh = refresh()
        if fresh is None:
            break
        sample, ready = fresh
        observed = sample.observed
        mine, waiting = notice_batch([n for n in ready if n.trigger_id in original], agent)
        allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
        hold = poll_send_gate(delivery, agent, allowed)
        if hold is not None:
            posting.note(hold, target=agent)
            if hold == "paused":
                break
            continue
        if not round_.rule_current():
            break
        if (
            mine
            and observed is not None
            and observed.current()
            and not posting.out_of_time()
            and deliver_owner_batch(
                round_,
                queue,
                sample,
                posting,
                OwnerBatch(agent, mine, waiting, original, reported_errors),
            )
        ):
            break


def task_error(sink: Sink, error: Exception) -> None:
    reason = (
        str(error) if isinstance(error, task_list.ReadError) else "task config or state unavailable"
    )
    sink.write(stamp({"event": "poll", "status": "tasks-unread", "reason": reason}, time.time()))


def task_queue(
    switch: Path, delivery: _common.PollDelivery, deadline: float, *, apply: bool
) -> tuple[task_list.Settings, poll_tasks.Ledger] | None:
    config = task_list.settings(switch)
    if config is None:
        return None
    directory = delivery.paths.state_dir
    ledger = poll_tasks.load(directory / poll_tasks.NAME)
    attempted = poll_tasks.last_attempt(directory)
    now = int(time.time())
    if attempted is not None and 0 <= now - attempted < poll_tasks.INTERVAL:
        return (
            (config, ledger)
            if (ledger.read_at, ledger.config) == (attempted, config.fingerprint)
            else None
        )
    if deadline - time.monotonic() < task_list.SECONDS:
        return None
    if apply:
        poll_tasks.reserve(directory, now)
        if deadline - time.monotonic() < task_list.SECONDS:
            return None
    items = task_list.read(config, delivery.paths.env)
    if task_list.settings(switch) != config:
        return None
    current = poll_tasks.reconcile(ledger, items, config.fingerprint, now)
    if apply:
        poll_tasks.save(directory / poll_tasks.NAME, current)
    return config, current


def task_send_gate(
    switch: Path, config: task_list.Settings, delivery: _common.PollDelivery, target: str
) -> str | None:
    allowed = idle_recipients(delivery.paths, delivery.services.clock_recipients)
    if task_list.settings(switch) != config:
        return "settings-changed"
    return poll_send_gate(delivery, target, allowed)


def task_preview(
    config: Path,
    settings: PollSettings,
    paths: _common.ClockPaths,
    recipients: frozenset[str] | None,
    deadline: float,
) -> None:
    switch = config.with_name(task_list.CONFIG)
    try:
        if not switch.exists():
            return
        sync = load_settings(paths.config_home / "slimemold/config.toml", account_home=paths.home)
        delivery = _common.PollDelivery(
            settings,
            Services(paths.env, recipients, paths.config_home / "slimemold"),
            _common.scheduled(sync.schedule_file),
            paths,
            recipients is not None,
            [],
        )
        queue = task_queue(switch, delivery, deadline, apply=False)
        if queue:
            for target, batch in poll_tasks.batches(queue[1]).items():
                if deadline - time.monotonic() < BOARD_SECONDS:
                    break
                hold = task_send_gate(switch, queue[0], delivery, target)
                if (
                    hold in ("paused", "settings-changed")
                    or deadline - time.monotonic() < BOARD_SECONDS
                ):
                    break
                if hold is None:
                    STDOUT.write(
                        stamp(
                            {
                                "event": "poll",
                                "status": "preview",
                                "kind": "task-pickup",
                                "to": [target],
                                "text": poll_tasks.body(batch),
                            },
                            time.time(),
                        )
                    )
    except TASK_ERRORS as exc:
        task_error(STDOUT, exc)


def task_round(config: Path, delivery: _common.PollDelivery, sink: Sink, deadline: float) -> None:
    switch = config.with_name(task_list.CONFIG)
    try:
        if not switch.exists():
            return
        with alerts_lock(delivery.paths.state_dir / "tasks.lock"):
            queue = task_queue(switch, delivery, deadline, apply=True)
            if queue:
                deliver_tasks(switch, delivery, sink, deadline, queue)
    except BlockingIOError:
        pass
    except TASK_ERRORS as exc:
        task_error(sink, exc)


@dataclass
class TaskOutbox:
    path: Path
    ledger: poll_tasks.Ledger
    sink: Sink

    def keep(self, ledger: poll_tasks.Ledger) -> None:
        poll_tasks.save(self.path, ledger)
        self.ledger = ledger

    def note(self, status: str, target: str, count: int, **more: object) -> None:
        self.sink.write(
            stamp(
                {
                    "event": "poll",
                    "kind": "task-pickup",
                    "status": status,
                    "target": target,
                    "count": count,
                    "apply": True,
                    **more,
                },
                time.time(),
            )
        )

    def settle(self, batch: Sequence[poll_tasks.Entry], state: str, message: str | None) -> None:
        self.keep(poll_tasks.settle(self.ledger, batch, state, message))
        target = batch[0].to
        exhausted = sum(e.tries + 1 == TRIES for e in batch) if state == FAILED else 0
        if exhausted:
            self.note(
                "gave-up", target, exhausted, reason="delivery attempts exhausted", message=message
            )
        if remaining := len(batch) - exhausted:
            status = "sent" if state == DONE else "send-failed" if state == FAILED else "waiting"
            self.note(status, target, remaining, message=message)


def deliver_tasks(
    switch: Path,
    delivery: _common.PollDelivery,
    sink: Sink,
    deadline: float,
    queue: tuple[task_list.Settings, poll_tasks.Ledger],
) -> None:
    config, ledger = queue
    outbox = TaskOutbox(delivery.paths.state_dir / poll_tasks.NAME, ledger, sink)

    groups = deque(poll_tasks.receipts(ledger).items())

    def check_receipts(until: float) -> None:
        while groups and until - time.monotonic() >= BOARD_SECONDS:
            if task_list.settings(switch) != config or until - time.monotonic() < BOARD_SECONDS:
                return
            (target, receipt_id), batch = groups.popleft()
            try:
                state = wake(
                    delivery.services.board("receipts", receipt_id).get("receipts"), target
                )
            except SEND_ERRORS:
                state = FAILED
            if state == DONE or (state == FAILED and _common.held(delivery, target) is None):
                outbox.settle(batch, state, receipt_id)

    batches = poll_tasks.batches(ledger)
    left = deadline - time.monotonic()
    until = deadline - left / 2 if batches else deadline
    if groups and batches and BOARD_SECONDS <= left < 2 * BOARD_SECONDS:
        until = deadline if ledger.receipt_first else until
        outbox.keep(replace(ledger, receipt_first=not ledger.receipt_first))
    check_receipts(until)
    for target, batch in batches.items():
        if deadline - time.monotonic() < BOARD_SECONDS:
            break
        letter = Letter(target, (), poll_tasks.body(batch))
        if _common.held(delivery, target) == "paused":
            break
        hold = task_send_gate(switch, config, delivery, target)
        if hold in ("paused", "settings-changed") or deadline - time.monotonic() < BOARD_SECONDS:
            break
        if hold:
            outbox.note(hold, target, len(batch))
            continue
        try:
            message, state = post_letter(delivery, letter)
        except SEND_ERRORS:
            message, state = None, FAILED
        outbox.settle(batch, state, message)
    check_receipts(deadline)
    if groups and task_list.settings(switch) == config:
        ledger = outbox.ledger
        unchecked = {key for key, _ in groups}
        first = tuple(sorted(ledger.entries, key=lambda e: (e.to, e.message) not in unchecked))
        if first != ledger.entries:
            outbox.keep(replace(ledger, entries=first))
