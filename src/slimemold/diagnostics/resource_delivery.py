import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from slimemold.diagnostics import resource_cases, resource_history, resource_policy
from slimemold.diagnostics.alerts import lock
from slimemold.runtime.launch_records import check_directory
from slimemold.scheduler.clock_io import CLOCK, JSON, ServiceError, Services, message_object, rows

FRESH_SECONDS = 120
SAMPLE_CLOCK_SKEW = 5
OWNER_WAIT = 15 * 60
OUTAGE_WAIT = 15 * 60
OUTAGE_GAP = 15 * 60
CRITICAL_DISK_COOLDOWN = 60 * 60
DISK_STAGE = "disk-critical-"
DISK_SEVERE_STAGE = f"{DISK_STAGE}severe-"
RETRY_DELAY = 5 * 60
RETRY_WINDOW = 2 * 60 * 60
RETENTION = 3 * 24 * 60 * 60
MAX_ATTEMPTS = 3
MAX_ERRORS = 4
MAX_FRESH_WAKES = 3
MAX_PHASES = 20_000
MAX_REMINDERS = 1_024
MAX_PAGES = 4_096
MAX_NOTICE = 16
DELIVERY_SECONDS = 5.0
FINDING_ID = re.compile(r"resource-[0-9a-f]{32}")
MESSAGE_ID = re.compile(r"bh_[0-9a-f]{12}")
READ_ERRORS = (OSError, sqlite3.Error, ValueError)
SCHEMA = """
    CREATE TABLE IF NOT EXISTS gaps (
        source TEXT PRIMARY KEY, episode TEXT NOT NULL, since INTEGER NOT NULL,
        observed INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS wakes (
        token TEXT PRIMARY KEY, monitor TEXT NOT NULL, body TEXT NOT NULL,
        created INTEGER NOT NULL, due INTEGER NOT NULL, attempt INTEGER NOT NULL DEFAULT 1,
        errors INTEGER NOT NULL DEFAULT 0, message TEXT
    );
    CREATE TABLE IF NOT EXISTS phases (
        monitor TEXT NOT NULL, episode TEXT NOT NULL, stage TEXT NOT NULL,
        token TEXT, accepted INTEGER, seen INTEGER NOT NULL,
        PRIMARY KEY (monitor, episode, stage)
    );
    CREATE TABLE IF NOT EXISTS reminders (
        episode TEXT PRIMARY KEY, due INTEGER NOT NULL, seen INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS phase_token ON phases (token);
    PRAGMA user_version = 1;
"""
ADMISSIONS = """
    CREATE TABLE IF NOT EXISTS admissions (
        id INTEGER PRIMARY KEY CHECK (id = 1), fresh INTEGER NOT NULL
    )
"""
COVERAGE = {
    "sampler": "the minute sampler has no fresh reading",
    "process_inventory": "the process inventory is unavailable",
    "ownership": "process ownership coverage is incomplete",
    "pressure": "memory pressure is unavailable",
    "disk": "disk space, its available figure or its configured limits cannot be read",
    "case_schedule": "the resource case schedule is unavailable",
}
OWNERSHIP_GAPS = frozenset(
    {
        "binding_snapshot_unavailable",
        "dispatch_snapshot_invalid",
        "dispatch_snapshot_unavailable",
        "inventory_changed",
        "launch_records_unavailable",
        "local_inventory_partial",
        "local_inventory_unavailable",
        "process_snapshot_invalid",
        "unreadable_launch_record",
    }
)
DISK_GAPS = frozenset({"disk_unavailable", "disk_policy_unavailable"})
KINDS = {
    "process_cpu": "process CPU",
    "session_cpu": "session CPU",
    "memory_pressure": "memory pressure",
    "counter": "resource limit",
    "disk": "disk space",
}


def monitor_name(path: Path) -> str | None:
    config = resource_policy.load(path)
    return config.monitor if config is not None else None


@dataclass(frozen=True)
class Finding:
    episode: str
    kind: str
    critical: bool
    recovering: bool
    memory_processes_unavailable: bool = False
    critical_since: int | None = None
    disk_severe: bool = False

    @property
    def critical_stage(self) -> str:
        return f"{DISK_STAGE}{self.critical_since or 0}" if self.kind == "disk" else "critical"


@dataclass(frozen=True)
class Observation:
    findings: tuple[Finding, ...]
    tracked: frozenset[str] | None
    coverage: Mapping[str, bool]
    resolved: frozenset[str]


def sample_fresh(latest: object, now: int) -> bool:
    at = latest.get("at") if isinstance(latest, dict) else None
    return type(at) is int and -SAMPLE_CLOCK_SKEW <= now - at <= FRESH_SECONDS


def current_findings(snapshot: Mapping[str, object], now: int) -> tuple[Finding, ...]:
    value = snapshot.get("findings")
    latest = snapshot.get("latest")
    if not sample_fresh(latest, now) or not isinstance(value, list):
        return ()
    disk = latest.get("disk") if isinstance(latest, dict) else None
    return tuple(finding for item in value if (finding := parse_finding(item, disk=disk)))


def confirmed_resolutions(snapshot: Mapping[str, object]) -> frozenset[str]:
    records = snapshot.get("recent_findings")
    if not isinstance(records, list):
        return frozenset()
    return frozenset(
        episode
        for item in records
        if isinstance(item, dict)
        and item.get("status") == "resolved"
        and isinstance(episode := item.get("id"), str)
        and FINDING_ID.fullmatch(episode)
    )


def available_missing(disk: object) -> bool:
    limits = disk.get("thresholds") if isinstance(disk, dict) else None
    return (
        isinstance(disk, dict)
        and disk.get("available_known") is False
        and isinstance(limits, dict)
        and (limits.get("available_warning_bytes") is not None or bool(limits.get("build_tiers")))
    )


def observe(path: Path, now: int) -> Observation:
    try:
        snapshot = resource_history.delivery_report(path)
    except READ_ERRORS:
        snapshot = {}
    latest = snapshot.get("latest")
    fresh = sample_fresh(latest, now)
    coverage = {"sampler": fresh}
    findings = current_findings(snapshot, now)
    resolved = confirmed_resolutions(snapshot)
    if fresh and isinstance(latest, dict):
        issues = latest.get("issues")
        coverage.update(
            process_inventory=isinstance(issues, list)
            and "process_inventory_unavailable" not in issues,
            ownership=isinstance(issues, list)
            and OWNERSHIP_GAPS.isdisjoint(item for item in issues if isinstance(item, str)),
            pressure=latest.get("pressure") in ("normal", "warning", "critical"),
            disk=isinstance(issues, list)
            and DISK_GAPS.isdisjoint(item for item in issues if isinstance(item, str))
            and not available_missing(latest.get("disk")),
        )
    try:
        tracked = resource_cases.tracked_cases(path, tuple(item.episode for item in findings))
    except READ_ERRORS:
        tracked = None
    return Observation(findings, tracked, coverage, resolved)


def _severe_disk(value: Mapping[str, object], disk: object) -> bool:
    source = value if ("free_bytes" in value or "thresholds" in value) else disk
    if not isinstance(source, dict):
        return False
    free_bytes = source.get("free_bytes")
    limits = source.get("thresholds")
    floor_bytes = limits.get("free_floor_bytes") if isinstance(limits, dict) else None
    return (
        type(free_bytes) is int
        and free_bytes >= 0
        and type(floor_bytes) is int
        and floor_bytes > 0
        and free_bytes * 2 < floor_bytes
    )


def parse_finding(value: object, *, disk: object = None) -> Finding | None:
    if not isinstance(value, dict):
        return None
    episode, kind = value.get("id"), value.get("kind")
    if (
        not isinstance(episode, str)
        or not FINDING_ID.fullmatch(episode)
        or not isinstance(kind, str)
        or kind not in KINDS
    ):
        return None
    memory_unavailable = (
        kind == "memory_pressure" and value.get("memory_processes_unavailable") is True
    )
    disk_critical = kind == "disk" and value.get("severity") == "critical"
    return Finding(
        episode,
        kind,
        (kind == "memory_pressure" and value.get("pressure") == "critical") or disk_critical,
        value.get("recovering") is True,
        memory_unavailable,
        since if kind == "disk" and type(since := value.get("critical_since")) is int else None,
        disk_critical and _severe_disk(value, disk),
    )


@dataclass(frozen=True)
class Signal:
    episode: str
    stage: str
    priority: int
    text: str

    @property
    def key(self) -> tuple[str, str]:
        return self.episode, self.stage


@dataclass(frozen=True)
class Phase:
    token: str | None
    accepted: int | None


@dataclass(frozen=True)
class Wake:
    token: str
    monitor: str
    body: str
    created: int
    due: int
    attempt: int = 1
    errors: int = 0
    message: str | None = None

    @property
    def key(self) -> str:
        return f"slimemold-resources-{self.token}-{self.attempt}"


def ledger(path: Path) -> sqlite3.Connection:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError("resource delivery ledger must be a private regular file")
    finally:
        os.close(fd)
    db = sqlite3.connect(path, timeout=0)
    try:
        db.execute("PRAGMA trusted_schema = OFF")
        if db.execute(f"PRAGMA max_page_count = {MAX_PAGES}").fetchone()[0] != MAX_PAGES:
            raise ValueError("resource delivery ledger exceeds its size limit")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(SCHEMA)
        elif version != 1:
            raise ValueError(f"unsupported resource delivery ledger version {version}")
        db.execute(ADMISSIONS)
    except BaseException:
        db.close()
        raise
    return db


def schedule(history_path: Path, finding_id: str, until: int, now: int) -> dict[str, object]:
    if not FINDING_ID.fullmatch(finding_id):
        raise ValueError("invalid resource finding ID")
    if type(until) is not int or not now < until <= 2**63 - 1:
        raise ValueError("resource follow-up requires a future Unix timestamp")
    directory = history_path.parent
    check_directory(directory)
    with lock(directory / "delivery.lock"), closing(ledger(directory / "delivery.sqlite3")) as db:
        snapshot = resource_history.delivery_report(history_path)
        if not any(item.episode == finding_id for item in current_findings(snapshot, now)):
            raise ValueError("resource follow-up requires a fresh active finding")
        with db:
            db.execute("DELETE FROM reminders WHERE due <= ? AND seen < ?", (now, now - RETENTION))
            count = db.execute(
                "SELECT COUNT(*) FROM reminders WHERE episode != ?", (finding_id,)
            ).fetchone()[0]
            if count >= MAX_REMINDERS:
                raise ValueError("resource follow-up schedule is full")
            db.execute(
                "INSERT OR REPLACE INTO reminders VALUES (?, ?, ?)", (finding_id, until, now)
            )
    return {"finding": finding_id, "due_at": until}


def coverage_signals(
    db: sqlite3.Connection, coverage: Mapping[str, bool], now: int
) -> list[Signal]:
    signals = []
    for source, available in coverage.items():
        if available:
            db.execute("DELETE FROM gaps WHERE source = ?", (source,))
            continue
        row = db.execute(
            "SELECT episode, since, observed FROM gaps WHERE source = ?", (source,)
        ).fetchone()
        if row is None:
            episode, since = f"coverage-{uuid4().hex}", now
        else:
            episode, since, observed = row
            if not 0 <= now - observed <= OUTAGE_GAP:
                since = now
        db.execute("INSERT OR REPLACE INTO gaps VALUES (?, ?, ?, ?)", (source, episode, since, now))
        if now - since >= OUTAGE_WAIT:
            signals.append(
                Signal(episode, "coverage", 4, f"Check coverage because {COVERAGE[source]}.")
            )
    return signals


def _memory_summary(finding: Finding) -> str:
    if finding.kind == "memory_pressure" and finding.memory_processes_unavailable:
        return " Machine-wide top memory processes were unavailable."
    return ""


def _critical_target(
    finding: Finding,
    phases: Mapping[tuple[str, str], Phase],
    cooling: bool,
    severe_cooling: bool,
) -> tuple[str, Phase | None, bool]:
    stage = finding.critical_stage
    critical = phases.get((finding.episode, stage))
    if finding.kind != "disk":
        return stage, critical, False
    severe_stage = f"{DISK_SEVERE_STAGE}{finding.critical_since or 0}"
    severe = phases.get((finding.episode, severe_stage))
    if finding.disk_severe:
        if critical is not None and critical.token is not None:
            return stage, critical, False
        return severe_stage, severe, severe_cooling
    if severe is not None:
        return severe_stage, severe, cooling
    return stage, critical, cooling


def finding_signal(  # noqa: PLR0913
    finding: Finding,
    phases: Mapping[tuple[str, str], Phase],
    tracked: frozenset[str] | None,
    now: int,
    *,
    cooling: bool = False,
    severe_cooling: bool = False,
) -> Signal | None:
    if finding.recovering:
        return None
    episode, label = finding.episode, KINDS[finding.kind]
    initial = phases.get((episode, "initial"))
    stage, critical, held_back = _critical_target(finding, phases, cooling, severe_cooling)
    accepted = max(
        (
            phase.accepted
            for (known, name), phase in phases.items()
            if known == episode
            and (name in ("initial", "critical") or name.startswith(DISK_STAGE))
            and phase.accepted is not None
        ),
        default=None,
    )
    critical_pending = critical is not None and critical.token is not None
    summary = _memory_summary(finding)
    if (finding.critical and critical is None and not held_back) or (
        critical_pending and (finding.critical or accepted is None)
    ):
        return Signal(episode, stage, 0, f"Review critical {label} {episode}.{summary}")
    if not finding.critical and accepted is None and (initial is None or initial.token is not None):
        return Signal(
            episode, "initial", 2, f"Review sustained {label} finding {episode}.{summary}"
        )
    if (
        tracked is not None
        and episode not in tracked
        and accepted is not None
        and now - accepted >= OWNER_WAIT
    ):
        return Signal(episode, "followup", 3, f"Check for an owner update on finding {episode}.")
    return None


def disk_cooling(
    db: sqlite3.Connection, monitor: str, now: int, *, prefix: str = DISK_STAGE
) -> bool:
    latest = db.execute(
        "SELECT MAX(COALESCE(phases.accepted, wakes.created)) FROM phases "
        "LEFT JOIN wakes ON wakes.token = phases.token "
        "WHERE phases.monitor = ? AND phases.stage LIKE ? || '%' "
        "AND (phases.accepted IS NOT NULL OR wakes.message IS NOT NULL)",
        (monitor, prefix),
    ).fetchone()[0]
    return latest is not None and 0 <= now - latest < CRITICAL_DISK_COOLDOWN


def prune(db: sqlite3.Connection, now: int) -> None:
    db.execute(
        "DELETE FROM phases WHERE token IN (SELECT token FROM wakes WHERE created < ? "
        "AND attempt = 1 AND errors = 0 AND message IS NULL)",
        (now - RETRY_WINDOW,),
    )
    db.execute(
        "UPDATE phases SET token = NULL WHERE token IN (SELECT token FROM wakes WHERE created < ?)",
        (now - RETRY_WINDOW,),
    )
    db.execute("DELETE FROM wakes WHERE created < ?", (now - RETRY_WINDOW,))
    db.execute("UPDATE wakes SET created = ?, due = ? WHERE created > ?", (now, now, now))


def current_reminders(db: sqlite3.Connection, view: Observation, now: int) -> dict[str, int]:
    db.executemany("DELETE FROM reminders WHERE episode = ?", ((item,) for item in view.resolved))
    db.executemany(
        "UPDATE reminders SET seen = ? WHERE episode = ?",
        ((now, item.episode) for item in view.findings),
    )
    db.execute("DELETE FROM reminders WHERE due <= ? AND seen < ?", (now, now - RETENTION))
    return dict(db.execute("SELECT episode, due FROM reminders"))


def case_signal(check: resource_cases.CaseCheck) -> Signal:
    return Signal(
        check.finding_id,
        f"due-{check.due_at}",
        2 if check.owner_wait else 1,
        f"Review scheduled case {check.finding_id}.",
    )


def due_signals(
    path: Path,
    now: int,
    phases: Mapping[tuple[str, str], Phase],
    ready: Mapping[str, Wake],
    reminders: Mapping[str, int],
) -> tuple[list[Signal], set[tuple[str, str]]]:
    seen: set[tuple[str, str]] = set()
    pending: dict[str, Signal] = {}

    def include(check: resource_cases.CaseCheck) -> bool:
        if not isinstance(check.finding_id, str) or not FINDING_ID.fullmatch(check.finding_id):
            return False
        signal = case_signal(check)
        phase = phases.get(signal.key)
        if phase is not None:
            seen.add(signal.key)
        if check.owner_wait and check.due_at <= reminders.get(check.finding_id, 0):
            return False
        if phase is None:
            return True
        if phase.token is not None and phase.token in ready:
            pending.setdefault(phase.token, signal)
        return False

    new = resource_cases.due_cases(path, now, include=include)
    return [*(case_signal(check) for check in new), *pending.values()], seen


def prepare(
    db: sqlite3.Connection, path: Path, monitor: str, view: Observation, now: int
) -> Wake | None:
    reminders = current_reminders(db, view, now)
    prune(db, now)
    phases = {
        (episode, stage): Phase(token, accepted)
        for episode, stage, token, accepted in db.execute(
            "SELECT episode, stage, token, accepted FROM phases WHERE monitor = ?", (monitor,)
        )
    }
    ready = {
        row[0]: Wake(*row)
        for row in db.execute(
            "SELECT token, monitor, body, created, due, attempt, errors, message FROM wakes "
            "WHERE monitor = ? AND due <= ?",
            (monitor, now),
        )
    }
    tracked = view.tracked.union(reminders) if view.tracked is not None else None
    try:
        checks, seen = due_signals(path, now, phases, ready, reminders)
    except READ_ERRORS:
        checks, seen, tracked = [], set(), None
    coverage = coverage_signals(db, {**view.coverage, "case_schedule": tracked is not None}, now)
    owner_reviews = [
        Signal(
            item.episode, f"owner-{due}", 1, f"Check the owner's update on finding {item.episode}."
        )
        for item in view.findings
        if not item.recovering and (due := reminders.get(item.episode)) is not None and due <= now
    ]
    seen.update(item.key for item in owner_reviews)
    db.executemany(
        "UPDATE phases SET seen = ? WHERE monitor = ? AND episode = ? "
        "AND (stage IN ('initial', 'critical', 'followup') OR stage LIKE ? || '%')",
        ((now, monitor, item.episode, DISK_STAGE) for item in view.findings),
    )
    db.execute(
        "UPDATE phases SET seen = ? WHERE monitor = ? AND episode IN (SELECT episode FROM gaps)",
        (now, monitor),
    )
    db.executemany(
        "UPDATE phases SET seen = ? WHERE monitor = ? AND episode = ? AND stage = ?",
        ((now, monitor, *key) for key in seen),
    )
    db.execute("DELETE FROM phases WHERE token IS NULL AND seen < ?", (now - RETENTION,))
    cooling = disk_cooling(db, monitor, now)
    severe_cooling = disk_cooling(db, monitor, now, prefix=DISK_SEVERE_STAGE)
    findings = [
        signal
        for finding in view.findings
        if (
            signal := finding_signal(
                finding, phases, tracked, now, cooling=cooling, severe_cooling=severe_cooling
            )
        )
        is not None
    ]
    signals = sorted(
        [*coverage, *checks, *owner_reviews, *findings], key=lambda item: item.priority
    )
    return choose(db, monitor, phases, ready, signals, now=now)


def choose(  # noqa: PLR0913
    db: sqlite3.Connection,
    monitor: str,
    phases: Mapping[tuple[str, str], Phase],
    ready: Mapping[str, Wake],
    signals: list[Signal],
    *,
    now: int,
) -> Wake | None:
    new = [signal for signal in signals if signal.key not in phases]
    waiting = (
        (signal.priority, ready[phase.token])
        for signal in signals
        if (phase := phases.get(signal.key)) is not None
        and phase.token is not None
        and phase.token in ready
    )
    pending = min(waiting, key=lambda item: (item[0], item[1].due, item[1].created), default=None)
    if pending is not None:
        priority, wake = pending
        if (
            not new
            or priority < new[0].priority
            or (
                priority == new[0].priority
                and db.execute(
                    "SELECT 1 FROM admissions WHERE fresh >= ?", (MAX_FRESH_WAKES,)
                ).fetchone()
                is not None
            )
        ):
            db.execute("DELETE FROM admissions")
            return wake
    if not new:
        return None
    db.execute(
        "INSERT INTO admissions VALUES (1, 1) ON CONFLICT(id) DO UPDATE SET fresh = min(fresh + 1, ?)",
        (MAX_FRESH_WAKES,),
    )
    return draft(db, monitor, new[:MAX_NOTICE], now)


def draft(db: sqlite3.Connection, monitor: str, signals: list[Signal], now: int) -> Wake:
    count = db.execute("SELECT COUNT(*) FROM phases").fetchone()[0]
    if count + len(signals) > MAX_PHASES:
        raise ValueError("resource delivery ledger is full")
    notice = (
        "Resource review from the Slime Mold clock. Run `slimemold resources status --json` "
        "and check current evidence for the cases below. For an individual finding, run "
        "`slimemold resources status --finding FINDING --json` with its ID.\n"
        + "\n".join(item.text for item in signals)
    )
    wake = Wake(uuid4().hex, monitor, notice, now, now)
    db.execute(
        "INSERT INTO wakes (token, monitor, body, created, due) VALUES (?, ?, ?, ?, ?)",
        (wake.token, monitor, notice, now, now),
    )
    db.executemany(
        "INSERT INTO phases (monitor, episode, stage, token, seen) VALUES (?, ?, ?, ?, ?)",
        ((monitor, signal.episode, signal.stage, wake.token, now) for signal in signals),
    )
    return wake


def exchange(services: Services, wake: Wake, timeout: float, *, managed: bool = False) -> JSON:
    if wake.message is not None:
        messages = rows(
            services.call("bellhop", "status", wake.message, timeout=timeout), "messages"
        )
        if len(messages) == 1:
            return messages[0]
        raise ServiceError("Bellhop could not find the resource wake receipt")
    try:
        if managed:
            reply = services.call(
                "bellhop",
                "send",
                "--wake",
                "--urgency",
                "idle",
                *services.sender,
                "--key",
                wake.key,
                wake.monitor,
                wake.body,
                timeout=timeout,
            )
        else:
            reply = services.call(
                "bellhop",
                "launch",
                wake.monitor,
                *services.sender,
                "--no-wait",
                "--cause",
                wake.key,
                "--key",
                wake.key,
                "--prompt",
                wake.body,
                timeout=timeout,
            )
    except ServiceError as exc:
        if isinstance(exc.payload.get("message"), dict):
            return message_object(exc.payload)
        raise
    warnings = reply.get("warnings", ())
    if isinstance(warnings, list) and any(
        isinstance(warning, str) and warning.startswith(f"key '{wake.key}' is already stored ")
        for warning in warnings
    ):
        raise ServiceError("Bellhop reported a resource idempotency key conflict")
    return message_object(reply)


def receipt(reply: JSON, wake: Wake) -> tuple[str, str]:
    msg, state, target = reply.get("id"), reply.get("state"), reply.get("target")
    if (
        not isinstance(msg, str)
        or not MESSAGE_ID.fullmatch(msg)
        or (wake.message is not None and msg != wake.message)
        or reply.get("key") != wake.key
        or reply.get("sender") != CLOCK
        or not isinstance(target, dict)
        or target.get("kind") != "agent"
        or target.get("agent") != wake.monitor
        or not isinstance(state, str)
        or state not in ("pending", "sending", "sent", "confirmed", "failed")
    ):
        raise ServiceError("Bellhop returned an invalid resource wake receipt")
    return msg, state


def settle(db: sqlite3.Connection, wake: Wake, accepted: int | None) -> None:
    db.execute(
        "UPDATE phases SET token = NULL, accepted = ? WHERE token = ?", (accepted, wake.token)
    )
    db.execute("DELETE FROM wakes WHERE token = ?", (wake.token,))


def delivered_at(value: object, wake: Wake, now: int) -> int:
    if isinstance(value, str):
        try:
            sent_at = datetime.fromisoformat(value)
            if sent_at.tzinfo is not None:
                return max(wake.created, min(now, int(sent_at.timestamp())))
        except (ValueError, OverflowError):
            pass
    return now


def transmit(  # noqa: PLR0913
    db: sqlite3.Connection,
    services: Services,
    wake: Wake,
    now: int,
    timeout: float,
    *,
    managed: bool = False,
) -> None:
    if wake.errors >= MAX_ERRORS:
        with db:
            settle(db, wake, None)
        raise ServiceError(f"resource wake {wake.key} exhausted its receipt retries")
    with db:
        db.execute(
            "UPDATE wakes SET due = ?, errors = errors + 1 WHERE token = ?",
            (now + RETRY_DELAY * 2**wake.errors, wake.token),
        )

    reply = exchange(services, wake, timeout, managed=managed)
    msg, state = receipt(reply, wake)
    with db:
        if state in ("sent", "confirmed"):
            settle(db, wake, delivered_at(reply.get("sent_at"), wake, now))
        elif state in ("pending", "sending"):
            db.execute(
                "UPDATE wakes SET message = ?, due = ?, errors = 0 WHERE token = ?",
                (msg, now + RETRY_DELAY, wake.token),
            )
        elif wake.attempt < MAX_ATTEMPTS:
            db.execute(
                "UPDATE wakes SET message = NULL, due = ?, errors = 0, attempt = attempt + 1 "
                "WHERE token = ?",
                (now + RETRY_DELAY * 2 ** (wake.attempt - 1), wake.token),
            )
        else:
            settle(db, wake, None)
    if state == "failed" and wake.attempt == MAX_ATTEMPTS:
        raise ServiceError(f"resource wake {wake.key} failed after {MAX_ATTEMPTS} attempts")


def deliver(  # noqa: PLR0913
    config_home: Path,
    clock_dir: Path,
    services: Services,
    now: int,
    *,
    allowed: Callable[[str], bool],
    managed: Callable[[str], bool] | None = None,
) -> None:
    deadline = time.monotonic() + DELIVERY_SECONDS
    config = config_home / "slimemold" / resource_policy.CONFIG
    monitor = resource_policy.load_monitor(config)
    if not monitor or not services.clock_recipients or monitor not in services.clock_recipients:
        return
    if not allowed(monitor):
        return
    directory = clock_dir / "resources"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(directory)
    try:
        held = lock(directory / "delivery.lock")
    except BlockingIOError:
        return
    with held, closing(ledger(directory / "delivery.sqlite3")) as db:
        history = directory / "readings.sqlite3"
        view = observe(history, now)
        with db:
            wake = prepare(db, history, monitor, view, now)
        if (
            wake is not None
            and resource_policy.load_monitor(config) == monitor
            and allowed(monitor)
        ):
            timeout = deadline - time.monotonic()
            if timeout > 0:
                transmit(
                    db,
                    services,
                    wake,
                    now,
                    timeout,
                    managed=managed(monitor) if managed is not None else False,
                )
