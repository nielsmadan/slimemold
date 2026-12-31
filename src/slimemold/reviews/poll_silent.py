import hashlib
import json
import sqlite3
import stat
import subprocess
import time
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from slimemold.config.sync import load_settings
from slimemold.providers import pace, pace_config, provider_plan, provider_started, provider_switch
from slimemold.reviews import poll_worker
from slimemold.reviews.poll_delivery import TRIES
from slimemold.reviews.poll_memory import Notice, pending_notice
from slimemold.reviews.poll_worker_live import Gone, running
from slimemold.reviews.poll_worker_send import PROBE_SECONDS, probe
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import printable
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import Generation, StoreVersion
from slimemold.runtime.self_exit import Process, processes
from slimemold.scheduler.clock_io import JSON, rows
from slimemold.scheduler.journal import message_id
from slimemold.sessions import terminal
from slimemold.spores import spore_list
from slimemold.spores.attempt_readiness import (
    generation_row,
    harness_process,
    report_problems,
    require_clean,
)
from slimemold.spores.attempt_receipt import generation_matches
from slimemold.spores.attempt_snapshot import Snapshot, Version, read_snapshot, read_version
from slimemold.spores.dispatch import checked_id

NAME, LOCK = "poll-worker-silent.json", "worker-silent.lock"
KIND, WAKE_KIND = "worker-silent", "worker-silent-wake"
WAKE_WAIT, WAKE_GRACE = 15 * 60, 120
LEDGER_BYTES, PROBLEM_CHARS = 16 * 1024 * 1024, 120
SILENT_PROBLEMS = frozenset({"rate_limit", "error"})
ACTIVE_PHASES = frozenset({"idle", "compacting", "permission"})
PROMPT_EVENTS = frozenset({"PermissionRequest", "child:PermissionRequest"})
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
    row: JSON | None = None
    origin: Generation | None = None
    permanent: bool = False


@dataclass(frozen=True)
class Sample:
    status: str
    last_activity: float | None = None
    problem: str | None = None
    asked: bool = False
    agents_at: float | None = None


@dataclass(frozen=True)
class Entry:
    silent_since: int
    woke_at: int
    told: bool = False
    prompt: bool = False
    agents: bool = False


@dataclass(frozen=True)
class Ledger:
    entries: Mapping[str, Entry] = field(default_factory=dict)
    pending: tuple[Notice, ...] = ()


def attempt(notice: Notice) -> str:
    return notice.mark.partition("-")[0]


def iso_utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def agent_key(name: str) -> str:
    return hashlib.sha256(f"agent:{name}".encode()).hexdigest()[:32]


def wake_key(attempt_id: str, silent_since: int) -> str:
    return f"slimemold-silent-{attempt_id}-{silent_since}"


def wake_body(silent_since: int) -> str:
    return (
        f"No activity has been observed from this session since {iso_utc(silent_since)}. "
        "If a limit or an error stopped your work, please continue with your task. "
        "If something of yours is still running, keep waiting and ignore this message."
    )


def agent_wake_body(silent_since: int, now: float) -> str:
    minutes = max(1, int((now - silent_since) // 60))
    return (
        f"The clock has seen no activity from you for {minutes} minutes. "
        "If you stopped at a limit or an error, carry on with what you had in hand. "
        "If a command of yours is still running, keep waiting for it. "
        "If nothing is in hand, end your turn."
    )


def lead_body(task: str, attempt_id: str, entry: Entry, problem: str | None) -> str:
    if entry.prompt:
        return (
            f"{task} (attempt {attempt_id}) has been waiting at a permission prompt since "
            f"{iso_utc(entry.silent_since)}. Answer or decline it in the worker's terminal."
        )
    if entry.agents:
        return (
            f"{task} (attempt {attempt_id}) reports a running subagent, but none of its subagents "
            f"has written anything since {iso_utc(entry.silent_since)}. One may be waiting at a "
            "permission prompt or hang. Please look at the worker's terminal."
        )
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


def configured_agents(sync: Path, home: Path) -> frozenset[str] | None:
    try:
        path = load_settings(sync, account_home=home).bellhop_config
        if not path.is_file():
            return None
        raw = read_file(path, LEDGER_BYTES, follow=True)
        if raw is None:
            return None
        agents = tomllib.loads(raw.decode("utf-8")).get("agents", {})
        if not isinstance(agents, dict):
            return None
        return frozenset(k for k in agents if isinstance(k, str) and valid_name(k))
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def open_agents(
    sync: Path, home: Path, env: Mapping[str, str]
) -> tuple[Path, StoreVersion, dict[str, Worker]] | None:
    configured = configured_agents(sync, home)
    store = binding_store(env)
    if configured is None or not store.exists():
        return None
    try:
        version, bindings = terminal.binding_snapshot(store)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
    if not configured:
        return store, version, {}
    history = provider_started.load(sync.parent)
    counts = Counter(b.session_id for b in bindings.values() if b.session_id)
    found: dict[str, Worker] = {}
    for name, b in bindings.items():
        if name not in configured or not b.session_id or counts[b.session_id] != 1:
            continue
        started = provider_plan.started(b.started_at) if b.started_at else None
        if (
            b.owner is None
            or b.owner <= 0
            or started is None
            or not started.is_integer()
            or started <= 0
        ):
            continue
        sub = provider_switch.runs_on(
            provider_plan.Session(b.harness, True, started), history.get(name, ())
        )
        key = agent_key(name)
        found[key] = Worker(
            key,
            name,
            name,
            b.harness,
            b.session_id,
            sub,
            False,
            None,
            Generation(b.owner, int(started)),
            True,
        )
    return store, version, found


def agent_entries(directory: Path, ledger: Ledger) -> set[str]:
    snap = read_snapshot(directory)
    known = {r["attempt"] for r in snap["attempts"]} if snap is not None else set()
    return {k for k in ledger.entries if k not in known}


def open_workers(directory: Path) -> tuple[Version, dict[str, Worker]] | None:
    snap = read_snapshot(directory)
    if snap is None:
        return None
    workers = ready_workers(directory, snapshot=snap)
    if workers is None or (
        snap["version"]["incarnation"] != "absent" and snap["version"] != read_version(directory)
    ):
        return None
    return snap["version"], workers


def ready_workers(directory: Path, snapshot: Snapshot | None = None) -> dict[str, Worker] | None:
    if snapshot is None:
        opened = open_workers(directory)
        return None if opened is None else opened[1]
    if snapshot["version"]["incarnation"] == "absent":
        return {}
    try:
        dispatches = spore_list.list_dispatches(directory)["dispatches"]
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
    by_attempt = {r["attempt"]: r for r in snapshot["attempts"]}
    workers: dict[str, Worker] = {}
    for r in dispatches:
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
            srow = by_attempt.get(aid)
            row = srow if srow is not None and srow.get("launch_key") is not None else None
            orig = srow.get("origin") if srow is not None and row is None else None
            proc = (
                orig.get("process")
                if isinstance(orig, dict) and orig.get("session") == sid
                else None
            )
            origin = (
                Generation(proc["pid"], proc["started_at"])
                if isinstance(proc, dict)
                and type(proc.get("pid")) is int
                and type(proc.get("started_at")) is int
                else None
            )
            sub = r.get("subscription")
            workers[aid] = Worker(
                aid,
                f"{project}/{key}",
                lead,
                harness,
                sid,
                sub if isinstance(sub, str) and sub else None,
                bool(r.get("pulls")),
                row,
                origin,
            )
    return workers


def origin_row(report: JSON, harness: str, sid: str, process: Generation) -> JSON | None:
    require_clean("hooklinesinker sessions", "problems", report_problems(report))
    matches = []
    for row in rows(report, "sessions"):
        session, observed = row.get("session"), row.get("process")
        same_pid = (
            row.get("running") is True
            and isinstance(observed, dict)
            and observed.get("pid") == process.pid
        )
        if not isinstance(session, dict):
            if same_pid:
                raise ValueError("ambiguous native session")
            continue
        if session.get("id") == sid or (same_pid and row.get("agent") == harness):
            matches.append(row)
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("ambiguous native session")
    row = matches[0]
    observed = row.get("process")
    matched = (
        row.get("agent") == harness
        and row.get("running") is True
        and "remoteHost" in row
        and row["remoteHost"] is None
        and type(row.get("protocol")) is int
        and row["protocol"] == 1
        and row["session"].get("id") == sid
        and isinstance(observed, dict)
        and generation_matches(
            {"pid": observed.get("pid"), "started_at": observed.get("startedAt")}, process
        )
        is True
    )
    if not matched:
        raise ValueError("native session does not match origin process")
    return row


def matched_row(worker: Worker, report: JSON, table: Mapping[int, Process]) -> JSON | None:
    if worker.row is not None:
        holder = poll_worker.holder(worker.row)
        if running(holder, table):
            raise ValueError("pinned process mismatch")
        return generation_row(
            report, holder.launch.key[1], holder.session, harness_process(holder.launch)
        )
    if worker.origin is None:
        raise ValueError("missing process pin")
    if not worker.origin.live(table):
        raise Gone("origin process has exited")
    return origin_row(report, worker.harness, worker.session, worker.origin)


def transcript_path(session: JSON) -> Path | None:
    raw = session.get("transcriptPath")
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw or not Path(raw).is_absolute():
        raise ValueError("invalid transcript path")
    return Path(raw)


def written_at(path: Path, now: float) -> float:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_mtime <= now:
        raise ValueError("unusable transcript file")
    return info.st_mtime


def agents_written_at(transcript: Path | None, now: float) -> float | None:
    if transcript is None:
        return None
    files = transcript.with_suffix("").glob("subagents/**/*.jsonl")
    return max((written_at(path, now) for path in files), default=None)


def sample(worker: Worker, report: JSON, table: Mapping[int, Process], now: float) -> Sample:
    native = matched_row(worker, report, table)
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
    if phase == "permission":
        return Sample("prompt", stamp.timestamp(), asked=native.get("event") in PROMPT_EVENTS)
    quiet = phase == "working" or (phase == "idle" and problem in SILENT_PROBLEMS)
    if agents == 0 and not quiet:
        return Sample("active")
    transcript = transcript_path(session)
    agents_at = agents_written_at(transcript, now)
    if agents > 0:
        status, last = "active" if agents_at is None else "agents", agents_at
    else:
        own = 0 if transcript is None else written_at(transcript, now)
        status, last = "silent", max(stamp.timestamp(), own)
    return Sample(status, last, problem if status == "silent" else None, agents_at=agents_at)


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
        if deadline - time.monotonic() < PROBE_SECONDS:
            return None
        table = processes()
    except ERRORS:
        return None
    now = time.time()
    for w in candidates:
        try:
            samples[w.attempt] = sample(w, report, table, now)
        except Gone:
            samples[w.attempt] = Sample("absent")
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


def continues(entry: Entry, seen: Sample) -> bool:
    if seen.status == "unknown":
        return True
    if entry.agents:
        return (
            seen.status in ("agents", "silent")
            and seen.agents_at is not None
            and int(seen.agents_at) <= entry.silent_since
        )
    if seen.status != ("prompt" if entry.prompt else "silent"):
        return False
    if seen.last_activity is None:
        return True
    if entry.prompt:
        return not (seen.asked and int(seen.last_activity) > entry.silent_since)
    return seen.last_activity <= entry.woke_at + WAKE_GRACE


def with_waits(ledger: Ledger, samples: Mapping[str, Sample], cutoff: float) -> Ledger:
    since = {
        k: (int(seen.last_activity), seen.status)
        for k, seen in samples.items()
        if k not in ledger.entries
        and seen.last_activity is not None
        and (seen.status == "prompt" or (seen.status == "agents" and seen.last_activity <= cutoff))
    }
    found = {
        k: Entry(at, at, prompt=status == "prompt", agents=status == "agents")
        for k, (at, status) in since.items()
    }
    return replace(ledger, entries={**ledger.entries, **found})


def reconcile(ledger: Ledger, samples: Mapping[str, Sample]) -> Ledger:
    entries = {
        k: e
        for k, e in ledger.entries.items()
        if (seen := samples.get(k)) is not None and continues(e, seen)
    }
    return Ledger(entries, tuple(n for n in ledger.pending if n.message or attempt(n) in entries))


def wakes_due(  # noqa: PLR0913
    ledger: Ledger,
    workers: Mapping[str, Worker],
    samples: Mapping[str, Sample],
    cutoff: float,
    full: frozenset[str],
    *,
    per_subscription: bool = False,
) -> list[tuple[Worker, int]]:
    ranked = sorted(
        (int(seen.last_activity), k, w)
        for k, w in workers.items()
        if ((entry := ledger.entries.get(k)) is None or entry.agents)
        and (seen := samples.get(k)) is not None
        and seen.status == "silent"
        and seen.last_activity is not None
        and seen.last_activity <= cutoff
        and w.subscription not in full
    )
    if not per_subscription:
        return [(w, since) for since, _, w in ranked]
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
        if (
            seen is None
            or w is None
            or seen.status == "unknown"
            or (entry.agents and seen.status != "agents")
        ):
            if old is not None:
                pending.append(old)
            continue
        if w.permanent or entry.told or now < entry.woke_at + WAKE_WAIT:
            continue
        fresh = Notice(w.lead, KIND, w.task, None, f"{k}-{entry.silent_since}")
        notice = old if old and (old.repo, old.to) == (fresh.repo, fresh.to) else fresh
        pending.append(notice)
        ready.append(notice)
    return Ledger(ledger.entries, tuple(pending)), tuple(ready)


def no_effect_due(
    ledger: Ledger, workers: Mapping[str, Worker], samples: Mapping[str, Sample], now: float
) -> list[Worker]:
    return [
        w
        for k, entry in ledger.entries.items()
        if not (entry.told or entry.agents)
        and now >= entry.woke_at + WAKE_WAIT
        and (w := workers.get(k)) is not None
        and w.permanent
        and (seen := samples.get(k)) is not None
        and seen.status == "silent"
    ]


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
            or not isinstance(data.get("prompts", {}), dict)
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
        for k, v in data.get("prompts", {}).items():
            checked_id(k, "attempt")
            since, told, agents = v["silent_since"], v["told"], v.get("agents", False)
            if (
                type(since) is not int
                or type(told) is not bool
                or type(agents) is not bool
                or since < 0
            ):
                raise ValueError("invalid prompt entry")
            datetime.fromtimestamp(since, UTC)
            entries[k] = Entry(since, since, told, prompt=not agents, agents=agents)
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
    # Earlier builds read every row of "entries" as a wake that was sent.
    prompts = {
        k: {
            "silent_since": e.silent_since,
            "told": e.told,
            **({"agents": True} if e.agents else {}),
        }
        for k, e in sorted(ledger.entries.items())
        if e.prompt or e.agents
    }
    doc = {
        "version": 1,
        "entries": {
            k: {"silent_since": e.silent_since, "woke_at": e.woke_at, "told": e.told}
            for k, e in sorted(ledger.entries.items())
            if not (e.prompt or e.agents)
        },
        "pending": [asdict(n) for n in ledger.pending],
        **({"prompts": prompts} if prompts else {}),
    }
    replace_file(path, json.dumps(doc, sort_keys=True) + "\n")
