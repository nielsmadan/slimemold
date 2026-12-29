import stat
import subprocess
import time
from datetime import datetime
from pathlib import Path

from slimemold.adapters.antigravity.agy_transcript import transcript_path
from slimemold.spores.attempt_observed import Call, original_row, report_problem
from slimemold.spores.attempt_origin import OriginStart

CALL_SECONDS = 2.0
ENDS_IT = "typing /quit in its terminal ends it"


def written_after_stop(path: Path, observed: object, now: float) -> str | None:
    try:
        stopped = datetime.fromisoformat(observed) if isinstance(observed, str) else None
        info = path.lstat()
    except (OSError, ValueError) as exc:
        return f"the transcript check could not run ({exc}); {ENDS_IT}"
    if stopped is None or stopped.tzinfo is None or not stat.S_ISREG(info.st_mode):
        return f"the transcript check has no usable Stop time or transcript; {ENDS_IT}"
    if stopped.timestamp() > now:
        return f"the transcript check has a Stop time in the future; {ENDS_IT}"
    # observedAt has whole seconds, so a write in that same second can precede the Stop.
    if info.st_mtime >= int(stopped.timestamp()) + 1:
        return (
            "the transcript check found a write after the worker's last Stop, so a turn may be "
            f"running; retry once a turn completes. If it stays this way, {ENDS_IT}"
        )
    return None


def busy_reason(origin: OriginStart, app_home: Path, call: Call) -> str | None:
    if origin.session is None:
        return f"the worker's original conversation was never identified; {ENDS_IT}"
    path = transcript_path(app_home, origin.session)
    try:
        report = call(("hooklinesinker", "sessions", "--json"), CALL_SECONDS)
        problem = report_problem(report)
        row = original_row(origin, report or {}, path, unique_pid=True)
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        return (
            f"HooklineSinker could not be read ({exc}); retry, and if it stays this way, {ENDS_IT}"
        )
    if problem is not None:
        if problem in ("unsupported protocol", "no problem list"):
            guidance = f"this will not clear by itself, so {ENDS_IT}"
        elif "recent problem(s) on this machine" in problem:
            guidance = (
                f"most problems clear after ten minutes, so retry then. "
                f"If it stays this way, {ENDS_IT}"
            )
        else:
            guidance = f"retry, and if it stays this way, {ENDS_IT}"
        return f"HooklineSinker's report cannot be relied on ({problem}); {guidance}"
    if row is None:
        return (
            "HooklineSinker does not confirm the original conversation as the only one in the "
            f"worker's process; retry, and if it stays this way, {ENDS_IT}"
        )
    event, phase = row.get("event"), row.get("phase")
    if (event, phase) != ("Stop", "idle"):
        return (
            f"HooklineSinker reports the worker as {phase} after {event}; retry once a turn "
            "completes. After an interrupted turn or while the model is unavailable it can stay "
            f"this way: another completed turn settles it, or {ENDS_IT}"
        )
    return written_after_stop(path, row.get("observedAt"), time.time())
