import json
import sqlite3
import stat
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from slimemold.providers import pace, pace_config
from slimemold.reviews.poll_delivery import TRIES
from slimemold.reviews.poll_memory import Notice, pending_notice
from slimemold.reviews.poll_worker_send import PROBE_SECONDS, probe
from slimemold.runtime.events import printable
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.clock_io import JSON
from slimemold.scheduler.journal import message_id
from slimemold.spores import spore_list
from slimemold.spores.attempt_readiness import local_rows, report_problems, require_clean
from slimemold.spores.dispatch import checked_id

NAME, LOCK = "poll-worker-silent.json", "worker-silent.lock"
KIND, WAKE_KIND = "worker-silent", "worker-silent-wake"
WAKE_WAIT, WAKE_GRACE = 15 * 60, 120
LEDGER_BYTES, PROBLEM_CHARS = 16 * 1024 * 1024, 120
SILENT_PROBLEMS = frozenset({"rate_limit", "error"})
ACTIVE_PHASES = frozenset({"idle", "compacting", "permission"})
ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, subprocess.SubprocessError)


@dataclass(frozen=True)
class Worker:
    attempt: str
    task: str
    lead: str
    harness: str
    session: str
    subscription: str | None
    has_pulls: bool


@dataclass(frozen=True)
class Sample:
    status: str
    last_activity: float | None = None
    problem: str | None = None


@dataclass(frozen=True)
class Entry:
    silent_since: int
    woke_at: int
    told: bool = False


@dataclass(frozen=True)
class Ledger:
    entries: Mapping[str, Entry] = field(default_factory=dict)
    pending: tuple[Notice, ...] = ()


def attempt(notice: Notice) -> str:
    return notice.mark.partition("-")[0]


def iso_utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def wake_key(attempt_id: str, silent_since: int) -> str:
    return f"slimemold-silent-{attempt_id}-{silent_since}"


def wake_body(silent_since: int) -> str:
    return (
        f"No activity has been observed from this session since {iso_utc(silent_since)}. "
        "If a limit or an error stopped your work, please continue with your task. "
        "If something of yours is still running, keep waiting and ignore this message."
    )


def lead_body(task: str, attempt_id: str, entry: Entry, problem: str | None) -> str:
    text = (
        f"{task} (attempt {attempt_id}) has had no activity since {iso_utc(entry.silent_since)}. "
        f"Slime Mold tried to wake it at {iso_utc(entry.woke_at)}, without effect."
    )
    return f"{text} Reported problem: {problem}." if problem else text


def clean_problem(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TypeError("invalid activity problem")
    return " ".join(printable(raw).split())[:PROBLEM_CHARS] or None


def ready_workers(directory: Path) -> dict[str, Worker] | None:
    try:
        rows = spore_list.list_dispatches(directory)["dispatches"]
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
    workers: dict[str, Worker] = {}
    for r in rows:
        if r.get("kind") == "job" or r.get("outcome") != "ready":
            continue
        aid, sid, project, key = r.get("attempt"), r.get("session"), r.get("project"), r.get("task")
        lead, harness = r.get("caller", {}).get("agent"), r.get("worker", {}).get("harness")
        if all(isinstance(v, str) and v for v in (aid, sid, project, key, lead, harness)) and all(
            valid_name(v) for v in (project, key, lead)
        ):
            try:
                checked_id(aid, "attempt")
            except ValueError:
                continue
            sub = r.get("subscription")
            workers[aid] = Worker(
                aid,
                f"{project}/{key}",
                lead,
                harness,
                sid,
                sub if isinstance(sub, str) and sub else None,
                bool(r.get("pulls")),
            )
    return workers


def matching_row(report: JSON, harness: str, sid: str) -> JSON | None:
    require_clean("hooklinesinker sessions", "problems", report_problems(report))
    matches = [
        r
        for r in local_rows(report, harness)
        if isinstance(s := r.get("session"), dict) and s.get("id") == sid
    ]
    if not matches:
        return None
    if (
        len(matches) != 1
        or type(matches[0].get("protocol")) is not int
        or matches[0]["protocol"] != 1
    ):
        raise ValueError("ambiguous or unsupported native session")
    return matches[0]


def sample(worker: Worker, report: JSON, now: float) -> Sample:
    native = matching_row(report, worker.harness, worker.session)
    if native is None:
        return Sample("absent")
    act, session, phase = native.get("activity"), native.get("session"), native.get("phase")
    if not isinstance(act, dict) or not isinstance(session, dict) or not isinstance(phase, str):
        return Sample("unknown")
    stamp = datetime.fromisoformat(native["observedAt"])
    agents, problem = act["subagents"], clean_problem(act.get("problem"))
    if (
        stamp.tzinfo is None
        or not 0 <= stamp.timestamp() <= now
        or type(agents) is not int
        or agents < 0
        or (phase != "working" and phase not in ACTIVE_PHASES)
    ):
        return Sample("unknown")
    if agents > 0 or not (phase == "working" or (phase == "idle" and problem in SILENT_PROBLEMS)):
        return Sample("active")
    raw_path = session.get("transcriptPath")
    last = stamp.timestamp()
    if raw_path is not None:
        if not isinstance(raw_path, str) or not raw_path or not Path(raw_path).is_absolute():
            raise ValueError("invalid transcript path")
        info = Path(raw_path).lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_mtime <= now:
            raise ValueError("unusable transcript file")
        last = max(last, info.st_mtime)
    return Sample("silent", last, problem)


def observe(
    workers: Mapping[str, Worker],
    env: Mapping[str, str],
    recipients: frozenset[str],
    deadline: float,
) -> dict[str, Sample] | None:
    if deadline - time.monotonic() < PROBE_SECONDS:
        return None
    samples = {k: Sample("excluded") for k, w in workers.items() if w.lead not in recipients}
    candidates = [w for k, w in workers.items() if k not in samples]
    if not candidates:
        return samples
    try:
        report = probe(env)(("hooklinesinker", "sessions", "--json"))
    except ERRORS:
        return None
    if deadline - time.monotonic() < PROBE_SECONDS:
        return None
    now = time.time()
    for w in candidates:
        try:
            samples[w.attempt] = sample(w, report, now)
        except ERRORS:
            samples[w.attempt] = Sample("unknown")
    return samples


def full_subscriptions(config_dir: Path, state_dir: Path, now: float) -> frozenset[str]:
    try:
        settings = pace_config.load_settings(config_dir / pace_config.CONFIG)
        standings = pace.standings(state_dir, settings, now) if settings is not None else {}
    except (OSError, ValueError, TypeError, RecursionError):
        return frozenset()
    return frozenset(
        name
        for name, item in standings.items()
        if (item.full_until is not None and now < item.full_until)
        or (
            item.known
            and item.used is not None
            and item.used >= pace_config.PERCENT
            and item.resets_at is not None
            and now < item.resets_at
        )
    )


def reconcile(ledger: Ledger, samples: Mapping[str, Sample]) -> Ledger:
    entries = {
        k: e
        for k, e in ledger.entries.items()
        if (seen := samples.get(k)) is not None
        and seen.status not in ("absent", "excluded", "active")
        and not (
            seen.status == "silent"
            and seen.last_activity is not None
            and seen.last_activity > e.woke_at + WAKE_GRACE
        )
    }
    return Ledger(entries, tuple(n for n in ledger.pending if n.message or attempt(n) in entries))


def wakes_due(
    ledger: Ledger,
    workers: Mapping[str, Worker],
    samples: Mapping[str, Sample],
    cutoff: float,
    full: frozenset[str],
) -> list[tuple[Worker, int]]:
    ranked = sorted(
        (int(seen.last_activity), k, w)
        for k, w in workers.items()
        if k not in ledger.entries
        and (seen := samples.get(k)) is not None
        and seen.status == "silent"
        and seen.last_activity is not None
        and seen.last_activity <= cutoff
        and w.subscription not in full
    )
    chosen, subs = [], set()
    for since, _, w in ranked:
        if w.subscription is not None and w.subscription in subs:
            continue
        if w.subscription is not None:
            subs.add(w.subscription)
        chosen.append((w, since))
    return chosen


def leads_due(
    ledger: Ledger, workers: Mapping[str, Worker], samples: Mapping[str, Sample], now: float
) -> tuple[Ledger, tuple[Notice, ...]]:
    waiting = {attempt(n): n for n in ledger.pending if not n.message}
    pending = [n for n in ledger.pending if n.message]
    ready: list[Notice] = []
    for k, entry in ledger.entries.items():
        old, seen, w = waiting.get(k), samples.get(k), workers.get(k)
        if seen is None or w is None or seen.status == "unknown":
            if old is not None:
                pending.append(old)
            continue
        if entry.told or now < entry.woke_at + WAKE_WAIT:
            continue
        fresh = Notice(w.lead, KIND, w.task, None, f"{k}-{entry.silent_since}")
        notice = old if old and (old.repo, old.to) == (fresh.repo, fresh.to) else fresh
        pending.append(notice)
        ready.append(notice)
    return Ledger(ledger.entries, tuple(pending)), tuple(ready)


def settled(ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> Ledger:
    unwritten = {n.trigger_id for n in ledger.pending if n.message is None}
    done = {
        attempt(n)
        for n in (*finished, *(p for p in pending if p.message))
        if n.trigger_id in unwritten
    }
    return Ledger(
        {k: replace(e, told=True) if k in done else e for k, e in ledger.entries.items()}, pending
    )


def disabled(ledger: Ledger) -> Ledger:
    return Ledger(
        {k: e for k, e in ledger.entries.items() if e.told},
        tuple(n for n in ledger.pending if n.message),
    )


def load(path: Path) -> tuple[Ledger, str | None]:
    try:
        raw = read_file(path, LEDGER_BYTES)
        if raw is None:
            return Ledger(), None
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or type(data.get("version")) is not int
            or data["version"] != 1
            or not isinstance(data.get("entries"), dict)
            or not isinstance(data.get("pending"), list)
        ):
            raise ValueError("unexpected format")
        entries: dict[str, Entry] = {}
        for k, v in data["entries"].items():
            checked_id(k, "attempt")
            since, woke, told = v["silent_since"], v["woke_at"], v["told"]
            if (
                type(since) is not int
                or type(woke) is not int
                or type(told) is not bool
                or min(since, woke) < 0
            ):
                raise ValueError("invalid silent entry")
            datetime.fromtimestamp(since, UTC)
            datetime.fromtimestamp(woke, UTC)
            entries[k] = Entry(since, woke, told)
        pending = tuple(pending_notice(item) for item in data["pending"])
        for n in pending:
            key, _, stamp = n.mark.partition("-")
            project, sep, task_key = n.repo.partition("/")
            checked_id(key, "attempt")
            if n.message is not None:
                message_id(n.message)
            if (
                n.kind != KIND
                or not (sep and valid_name(project) and valid_name(task_key))
                or not n.to
                or not valid_name(n.to)
                or n.number is not None
                or n.key is not None
                or not (stamp.isascii() and stamp.isdecimal() and 0 <= n.tries < TRIES)
            ):
                raise ValueError("invalid pending notice")
        return Ledger(entries, pending), None
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ) as exc:
        return Ledger(), f"{NAME} could not be read and starts empty: {exc}"


def save(path: Path, ledger: Ledger) -> None:
    if not ledger.entries and not ledger.pending:
        path.unlink(missing_ok=True)
        return
    doc = {
        "version": 1,
        "entries": {k: asdict(e) for k, e in sorted(ledger.entries.items())},
        "pending": [asdict(n) for n in ledger.pending],
    }
    replace_file(path, json.dumps(doc, sort_keys=True) + "\n")
