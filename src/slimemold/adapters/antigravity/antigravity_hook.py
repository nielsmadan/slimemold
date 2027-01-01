import json
import os
import sys
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from slimemold.adapters.antigravity.antigravity_startup import (
    HOLD,
    HOOK_PYTHON,
    NAME_WAIT_SECONDS,
    PERMANENT_HOLD,
    STARTUP_ERRORS,
    STARTUP_FILE,
    consume_slot,
    is_permanent_slot,
    root_startup_event,
    startup_message,
)
from slimemold.scheduler.clock_io import JSON, child_environment
from slimemold.sessions.launcher import StartHeld, runtime_python
from slimemold.spores.attempt_origin import unique_fields
from slimemold.spores.dispatch_observation import REPORT_LIMIT, read_report

REPORT_SECONDS = 5
HOOK_SECONDS = 14.0


def main() -> None:
    if not (slot := os.environ.get(STARTUP_FILE)):
        return
    pinned_is_gone = False
    if os.path.isabs(python := os.environ.get(HOOK_PYTHON, "")):
        # The registered command may name a runtime that a deploy has replaced since the launch.
        pinned = {key: value for key, value in os.environ.items() if key != HOOK_PYTHON}
        try:
            os.execve(python, (python, "-I", "-m", "slimemold.antigravity_hook"), pinned)  # noqa: S606
        except OSError:
            pinned_is_gone = True
    env = child_environment(os.environ)
    note = run(Path(slot), env, usable=not pinned_is_gone)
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


def run(slot: Path, env: Mapping[str, str], *, usable: bool = True) -> str | None:
    event = read_event()
    if not root_startup_event(event):
        return None
    hold = PERMANENT_HOLD if is_permanent_slot(slot) else HOLD
    if not (home_value := env.get("HOME")):
        return f"{hold} Reason: home is missing."
    home = Path(home_value)
    try:
        runtime_python(
            Path(sys.prefix), Path(__file__), isolated=usable and bool(sys.flags.isolated)
        )
    except StartHeld:
        with suppress(*STARTUP_ERRORS):
            consume_slot(home, slot)
        return f"{hold} Reason: startup runtime is unavailable or not isolated."

    hook_deadline = time.monotonic() + HOOK_SECONDS
    whoami_deadline: float | None = None

    def report(args: tuple[str, ...], overrides: Mapping[str, str]) -> JSON:
        nonlocal whoami_deadline
        now = time.monotonic()
        deadline = min(now + REPORT_SECONDS, hook_deadline)
        if args[:2] == ("bellhop", "whoami"):
            if whoami_deadline is None:
                whoami_deadline = now + NAME_WAIT_SECONDS
            deadline = min(deadline, whoami_deadline)
        return read_report(
            args, {**env, **overrides}, lambda: max(0.0, deadline - time.monotonic())
        )

    return startup_message(event, home=home, slot=slot, report=report)


if __name__ == "__main__":
    main()
