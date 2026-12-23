import json
import os
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from slimemold.antigravity_startup import HOLD, STARTUP_FILE, startup_message
from slimemold.attempt_origin import unique_fields
from slimemold.clock_io import JSON, child_environment
from slimemold.dispatch_observation import REPORT_LIMIT, read_report
from slimemold.launcher import StartHeld, runtime_python

REPORT_SECONDS = 5


def main() -> None:
    if not (slot := os.environ.get(STARTUP_FILE)):
        return
    try:
        runtime_python(Path(sys.prefix), Path(__file__), isolated=bool(sys.flags.isolated))
        note = run(Path(slot), child_environment(os.environ))
    except (StartHeld, KeyError, ValueError):
        note = HOLD
    if note is not None:
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": note}}]}))


def run(slot: Path, env: Mapping[str, str]) -> str | None:
    fallback = {"hookEventName": "SessionStart"}
    try:
        raw = sys.stdin.buffer.read(REPORT_LIMIT + 1)
        event = (
            json.loads(raw, object_pairs_hook=unique_fields)
            if len(raw) <= REPORT_LIMIT
            else fallback
        )
    except (OSError, ValueError, RecursionError):
        event = fallback

    def report(args: tuple[str, ...], overrides: Mapping[str, str]) -> JSON:
        deadline = time.monotonic() + REPORT_SECONDS
        return read_report(args, {**env, **overrides}, lambda: max(0, deadline - time.monotonic()))

    return startup_message(
        event if isinstance(event, dict) else fallback,
        home=Path(env["HOME"]),
        slot=slot,
        report=report,
    )


if __name__ == "__main__":
    main()
