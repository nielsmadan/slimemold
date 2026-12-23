import json
import os
import sys
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from slimemold.antigravity_startup import (
    HOLD,
    STARTUP_ERRORS,
    STARTUP_FILE,
    consume_slot,
    root_startup_event,
    startup_message,
)
from slimemold.attempt_origin import unique_fields
from slimemold.clock_io import JSON, child_environment
from slimemold.dispatch_observation import REPORT_LIMIT, read_report
from slimemold.launcher import StartHeld, runtime_python

REPORT_SECONDS = 5


def main() -> None:
    if not (slot := os.environ.get(STARTUP_FILE)):
        return
    note = run(Path(slot), child_environment(os.environ))
    if note is not None:
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": note}}]}))


def read_event() -> JSON:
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

    return event if isinstance(event, dict) else fallback


def run(slot: Path, env: Mapping[str, str]) -> str | None:
    event = read_event()
    if not root_startup_event(event):
        return None
    if not (home_value := env.get("HOME")):
        return HOLD
    home = Path(home_value)
    try:
        runtime_python(Path(sys.prefix), Path(__file__), isolated=bool(sys.flags.isolated))
    except StartHeld:
        with suppress(*STARTUP_ERRORS):
            consume_slot(home, slot)
        return HOLD

    def report(args: tuple[str, ...], overrides: Mapping[str, str]) -> JSON:
        deadline = time.monotonic() + REPORT_SECONDS
        return read_report(args, {**env, **overrides}, lambda: max(0, deadline - time.monotonic()))

    return startup_message(event, home=home, slot=slot, report=report)


if __name__ == "__main__":
    main()
