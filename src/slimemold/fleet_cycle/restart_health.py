import json
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from slimemold.config.service_policy import StartDecision
from slimemold.runtime.layout import valid_name
from slimemold.scheduler.clock_io import identifier
from slimemold.scheduler.journal import DAY, STAMP, Intent, issued
from slimemold.scheduler.schedule import WINDOW, recovery_deadline

MAX_RECORD_BYTES = 64 * 1024
HOLD_LOOKBACK = recovery_deadline(0) + WINDOW * 60


@dataclass(frozen=True)
class RestartMiss:
    agent: str
    due_at: int
    deadline_at: int


@dataclass(frozen=True)
class RestartEvidence:
    misses: Sequence[RestartMiss] | None = ()
    warnings: Sequence[str] = ()


def due_time(stamp: str) -> int:
    local = datetime.strptime(stamp, "%Y%m%d-%H%M")
    epochs = {int(local.replace(fold=fold).timestamp()) for fold in (0, 1)}
    matching = [at for at in epochs if datetime.fromtimestamp(at) == local]
    if len(matching) != 1:
        raise ValueError(f"{stamp}: not a unique local minute")
    return matching[0]


def read_record(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("not a regular record")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("record too large")
    return raw.decode("utf-8")


def recorded_fired(path: Path, minute: int) -> bool:
    try:
        raw = read_record(path)
    except FileNotFoundError:
        return False
    record = json.loads(raw)
    target = record.get("target_minute") if isinstance(record, dict) else None
    if type(target) is not int or target != minute:
        raise ValueError("fired record does not identify this slot")
    identifier(record.get("session_id"))
    return True


def read_restart_evidence(root: Path, now: int) -> RestartEvidence:
    try:
        paths = sorted((root / "pending").iterdir())
    except FileNotFoundError:
        return RestartEvidence()
    except OSError as exc:
        return RestartEvidence(None, (f"restart evidence unavailable: {exc}",))
    misses = []
    warnings = []
    for path in paths:
        agent, _, stamp = path.name.rpartition("__")
        if not valid_name(agent) or not STAMP.fullmatch(stamp):
            continue
        try:
            due = due_time(stamp.removesuffix(".json"))
            minute = due // 60
            deadline = recovery_deadline(minute)
            if not now - DAY <= deadline <= now:
                continue
            intent = Intent.decode(read_record(path), path)
            if issued(intent) and not recorded_fired(root / "fired" / path.name, minute):
                misses.append(RestartMiss(agent, due, deadline))
        except FileNotFoundError:
            continue
        except (ValueError, OSError, RecursionError) as exc:
            warnings.append(f"restart evidence unavailable for {path.name}: {exc}")
    return RestartEvidence(misses, warnings)


def diagnose(
    evidence: RestartEvidence, holds: Sequence[int], decision: StartDecision | None
) -> RestartEvidence:
    if decision is not None and decision.decision != "allowed":
        return RestartEvidence(
            None, (*evidence.warnings, f"restart evidence withheld: {decision.reason}")
        )
    if evidence.misses is None:
        return evidence
    misses = []
    warnings = list(evidence.warnings)
    for miss in evidence.misses:
        if any(miss.due_at - WINDOW * 60 <= hold <= miss.deadline_at for hold in holds):
            warnings.append(
                f"restart {miss.agent} due {miss.due_at}: clock hold observed in its slot or recovery window"
            )
        else:
            misses.append(miss)
    return RestartEvidence(misses, warnings)
