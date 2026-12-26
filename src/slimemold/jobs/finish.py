import errno
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from slimemold.jobs import store
from slimemold.runtime.files import read_file
from slimemold.spores import (
    attempt_exit,
    attempt_finish,
    attempt_readiness,
    attempt_shutdown,
    job_links,
    retirement_record,
)
from slimemold.spores.attempt_finish import FinishReport
from slimemold.spores.attempt_readiness import Call
from slimemold.spores.dispatch import transaction

MAX_RESULT_BYTES = 512 * 1024


@dataclass(frozen=True)
class FinishResult:
    receipt: str
    run_id: str
    job: str
    outcome: Literal["succeeded", "failed"]


def read_result(path: Path) -> str:
    try:
        raw = read_file(path, MAX_RESULT_BYTES)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("result file must not be a symlink") from None
        raise ValueError(f"cannot read result file: {exc}") from None
    if raw is None:
        raise ValueError("result file does not exist")
    try:
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        raise ValueError("result file must be valid UTF-8") from None
    if not text.strip() or "\0" in text:
        raise ValueError("result file must contain non-empty text without NUL bytes")
    return text


def finish_job(
    directory: Path,
    result_file: Path,
    *,
    failed: bool = False,
    call: Call = attempt_readiness.session_command,
    now: int | None = None,
) -> FinishResult:
    task, session, launch = attempt_finish.ready_caller(directory)
    with transaction(directory, initialize=False, read_only=True) as db:
        if job_links.link_for_attempt(db, task.attempt_id) is None:
            raise ValueError("not a job attempt")
    text = read_result(result_file)
    outcome: Literal["succeeded", "failed"] = "failed" if failed else "succeeded"
    finished_at = int(time.time()) if now is None else now
    with attempt_finish.finish_writer(directory, task, session, launch, call) as db:
        link = job_links.link_for_attempt(db, task.attempt_id)
        if link is None:
            raise ValueError("not a job attempt")
        run = store.get_run(db, link.run_id)
        if run is None:
            raise ValueError(f"unknown job run {link.run_id}")
        if run.job != link.job:
            raise ValueError(f"job run {link.run_id} belongs to {run.job!r}, not {link.job!r}")
        report_outcome = "job_failed" if failed else "job_succeeded"
        summary = f"Job {link.job} {outcome} (run {link.run_id})"
        encoded = attempt_finish.encode_report(
            FinishReport(report_outcome, summary, {"run_id": link.run_id, "job": link.job})
        )
        prior = attempt_finish.prior_receipt(db, task.attempt_id, encoded)
        if prior is not None:
            if run.state != "finishing":
                raise ValueError(f"job run {link.run_id} is no longer active (state={run.state!r})")
            if run.result_text != text:
                raise ValueError("job run already has a different result")
            db.execute(attempt_shutdown.SCHEMA)
            db.execute(attempt_exit.SCHEMA)
            db.execute(
                "INSERT INTO attempt_shutdowns(finish_receipt) VALUES (?) "
                "ON CONFLICT(finish_receipt) DO NOTHING",
                (prior,),
            )
            return FinishResult(prior, link.run_id, link.job, outcome)
        if run.state not in ("starting", "running"):
            raise ValueError(f"job run {link.run_id} is not active (state={run.state!r})")
        retirement_record.require_not_retired(db, task.attempt_id)
        receipt = uuid4().hex
        db.execute(attempt_finish.SCHEMA)
        db.execute(
            "INSERT INTO attempt_finishes(attempt_id, receipt, report) VALUES (?,?,?)",
            (task.attempt_id, receipt, encoded),
        )
        db.execute(attempt_shutdown.SCHEMA)
        db.execute(attempt_exit.SCHEMA)
        db.execute(
            "INSERT INTO attempt_shutdowns(finish_receipt) VALUES (?) "
            "ON CONFLICT(finish_receipt) DO NOTHING",
            (receipt,),
        )
        store.mark_finishing(db, link.run_id, outcome, text)
        if run.input_ids:
            store.record_handed_over_items(db, link.job, link.run_id, run.input_ids, finished_at)
        return FinishResult(receipt, link.run_id, link.job, outcome)
