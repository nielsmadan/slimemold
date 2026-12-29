import json
import subprocess
import time
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from slimemold.reviews import poll_worker
from slimemold.reviews.poll_delivery import TRIES
from slimemold.reviews.poll_memory import Notice, pending_notice
from slimemold.reviews.poll_worker_live import Gone, running
from slimemold.reviews.poll_worker_send import PROBE_SECONDS, probe
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import valid_name
from slimemold.runtime.self_exit import Process, processes
from slimemold.scheduler.clock_io import JSON
from slimemold.scheduler.journal import message_id
from slimemold.spores.attempt_readiness import generation_row, harness_process
from slimemold.spores.attempt_snapshot import Version, read_snapshot, read_version
from slimemold.spores.dispatch import checked_id

CONFIG = "worker-idle.toml"
NAME = "poll-worker-idle.json"
KIND = "worker-idle"
LEDGER_BYTES = 16 * 1024 * 1024
ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, subprocess.SubprocessError)


def settings(path: Path) -> int | None:
    raw = read_file(path, 4096, follow=True)
    if raw is None:
        return None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except ValueError:
        raise ValueError(f"{path}: invalid TOML") from None
    minutes = data.get("idle_minutes", 15)
    if data.keys() - {"idle_minutes"}:
        raise ValueError(f"{path}: only idle_minutes is supported")
    if type(minutes) is not int or minutes < 1:
        raise ValueError(f"{CONFIG}: expected a positive integer idle_minutes")
    return minutes


@dataclass(frozen=True)
class Sample:
    status: str
    notice: Notice | None = None
    minutes: int = 0


def valid_task(task: str) -> bool:
    project, sep, key = task.partition("/")
    return bool(sep and valid_name(project) and valid_name(key))


def sample(
    row: JSON, report: JSON, table: Mapping[int, Process], threshold: int, now: float
) -> Sample:
    worker = poll_worker.holder(row)
    if running(worker, table):
        return Sample("unknown")
    native = generation_row(
        report, worker.launch.key[1], worker.session, harness_process(worker.launch)
    )
    if native is None:
        return Sample("absent")
    return activity(row, native, threshold, now)


def activity(row: JSON, native: JSON, threshold: int, now: float) -> Sample:
    stamp = datetime.fromisoformat(native["observedAt"])
    agents = native["activity"]["subagents"]
    if (
        stamp.tzinfo is None
        or not 0 <= stamp.timestamp() <= now
        or type(agents) is not int
        or agents < 0
    ):
        return Sample("unknown")
    if native.get("phase") == "working":
        return Sample("working")
    if native.get("phase") != "idle":
        return Sample("unknown")
    minutes = int((now - stamp.timestamp()) // 60)
    if agents or minutes < threshold:
        return Sample("waiting")
    task, lead = row["task"], row["lead"]
    attempt = checked_id(row["attempt"], "attempt")
    if not valid_task(task) or not valid_name(lead):
        return Sample("unknown")
    mark = f"{attempt}-{int(stamp.timestamp() * 1_000_000)}"
    return Sample("idle", Notice(lead, KIND, task, None, mark), minutes)


def eligible(row: JSON) -> bool:
    return (
        row["state"] == "live"
        and row["readiness"] == "verified"
        and row["dropped"] is False
        and "retirement" not in row
        and row["pulls"] == []
    )


@dataclass(frozen=True)
class Watch:
    directory: Path
    env: Mapping[str, str]
    deadline: float
    version: Version
    attempts: Mapping[str, JSON]

    @classmethod
    def open(cls, directory: Path, env: Mapping[str, str], deadline: float) -> "Watch | None":
        if deadline - time.monotonic() < PROBE_SECONDS:
            return None
        snapshot = read_snapshot(directory)
        if snapshot is None or snapshot["version"]["incarnation"] == "absent":
            return None
        return cls(
            directory,
            env,
            deadline,
            snapshot["version"],
            {r["attempt"]: r for r in snapshot["attempts"] if eligible(r)},
        )

    def current(self) -> bool:
        return self.version == read_version(self.directory)

    def observe(
        self,
        recipients: frozenset[str],
        threshold: int,
        *,
        only: str | None = None,
    ) -> dict[str, Sample] | None:
        if self.deadline - time.monotonic() < PROBE_SECONDS or not self.current():
            return None
        attempts = self.attempts if only is None else {only: self.attempts[only]}
        samples = {
            key: Sample("excluded") for key, r in attempts.items() if r["lead"] not in recipients
        }
        candidates = [r for key, r in attempts.items() if key not in samples]
        if candidates:
            live = self.live()
            now = time.time()
            for row in candidates:
                try:
                    result = sample(row, *live, threshold, now) if live else Sample("unknown")
                except Gone:
                    result = Sample("absent")
                except ERRORS:
                    result = Sample("unknown")
                samples[row["attempt"]] = result
        return samples if self.current() else None

    def live(self) -> tuple[JSON, Mapping[int, Process]] | None:
        try:
            report = probe(self.env)(("hooklinesinker", "sessions", "--json"))
            if self.deadline - time.monotonic() < PROBE_SECONDS:
                return None
            return report, processes()
        except ERRORS:
            return None


@dataclass(frozen=True)
class Ledger:
    pending: tuple[Notice, ...] = ()
    closed: frozenset[str] = frozenset()


def attempt(n: Notice) -> str:
    return n.mark.partition("-")[0]


def disabled(ledger: Ledger) -> Ledger:
    return Ledger(tuple(n for n in ledger.pending if n.message), ledger.closed)


def reusable(old: Notice | None, notice: Notice) -> Notice:
    return old if old and (old.repo, old.to) == (notice.repo, notice.to) else notice


def unsent(ledger: Ledger) -> dict[str, Notice]:
    return {attempt(n): n for n in ledger.pending if not n.message}


def advance(ledger: Ledger, samples: Mapping[str, Sample]) -> tuple[Ledger, tuple[Notice, ...]]:
    closed = frozenset(a for a in ledger.closed if a in samples and samples[a].status != "working")
    pending = []
    ready = []
    waiting = unsent(ledger)
    for key, seen in samples.items():
        old = waiting.get(key)
        if seen.status == "unknown" and old:
            pending.append(old)
        if seen.notice and key not in closed:
            notice = reusable(old, seen.notice)
            pending.append(notice)
            ready.append(notice)
    receipts = [n for n in ledger.pending if n.message]
    return Ledger((*receipts, *pending), closed), tuple(ready)


def settled(ledger: Ledger, pending: tuple[Notice, ...], finished: Sequence[Notice]) -> Ledger:
    unwritten = {n.trigger_id for n in ledger.pending if n.message is None}
    handed = [n for n in pending if n.message]
    closed = {attempt(n) for n in (*finished, *handed) if n.trigger_id in unwritten}
    return Ledger(pending, ledger.closed | closed)


def load(path: Path) -> Ledger:
    raw = read_file(path, LEDGER_BYTES)
    if raw is None:
        return Ledger()
    try:
        data = json.loads(raw)
        if (
            data["version"] != 1
            or not isinstance(data["closed"], list)
            or not isinstance(data["pending"], list)
        ):
            raise ValueError
        closed = frozenset(checked_id(key, "attempt") for key in data["closed"])
        pending = tuple(pending_notice(item) for item in data["pending"])
        for n in pending:
            key, _, stamp = n.mark.partition("-")
            checked_id(key, "attempt")
            if n.message is not None:
                message_id(n.message)
            if (
                n.kind != KIND
                or not valid_task(n.repo)
                or not n.to
                or not valid_name(n.to)
                or n.number is not None
                or n.key is not None
                or not stamp.isascii()
                or not stamp.isdecimal()
                or not 0 <= n.tries < TRIES
            ):
                raise ValueError
        return Ledger(pending, closed)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(f"{NAME}: unreadable worker idle notices") from None


def save(path: Path, ledger: Ledger) -> None:
    if ledger == Ledger():
        path.unlink(missing_ok=True)
        return
    replace_file(
        path,
        json.dumps(
            {
                "version": 1,
                "pending": [asdict(n) for n in ledger.pending],
                "closed": sorted(ledger.closed),
            }
        )
        + "\n",
    )


def body(notice: Notice, minutes: int) -> str:
    return f"{notice.repo} (attempt {attempt(notice)}) has been idle for {minutes} minutes."
