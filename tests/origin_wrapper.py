import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from slimemold.dispatch import checked_id
from slimemold.self_exit import processes


def launch_inputs() -> dict[str, str]:
    attempt = checked_id(os.environ.get("SLIMEMOLD_ATTEMPT_ID"), "attempt")
    launch = os.environ.get("SLIMEMOLD_LAUNCH_ID")
    handle = os.environ.get("SLIMEMOLD_LAUNCH_AGENT")
    origin = os.environ.get("SLIMEMOLD_ORIGIN_FILE")
    state = Path(os.environ["XDG_STATE_HOME"]) / "slimemold/clock"
    expected = state.resolve() / "attempt-origins" / f"{attempt}.json"
    if (launch, handle, origin) != (attempt, f"spore-{attempt}", str(expected)):
        raise ValueError("missing or inconsistent managed origin inputs")
    return {
        "attempt_id": attempt,
        "launch_id": attempt,
        "handle": f"spore-{attempt}",
        "origin": str(expected),
    }


def inner() -> None:
    identity = launch_inputs()
    pid = os.getpid()
    marker = uuid4().hex
    with os.fdopen(
        os.open("initial.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as output:
        json.dump(
            {
                **identity,
                "process": {"pid": pid, "started_at": int(processes()[pid].start.timestamp())},
                "initial_marker": marker,
            },
            output,
        )
    Path("inner-ready").touch()
    for _ in range(500):
        if Path("discard-native").exists():
            return
        if os.environ.get("FIXTURE_UNPAUSED") == "1" or Path("exec-native").exists():
            os.execv("/bin/sh", ("/bin/sh", "native.sh"))  # noqa: S606
        time.sleep(0.02)
    raise SystemExit("fixture did not release inner launcher")


def startup_event() -> None:
    initial_file = Path("initial.json")
    if not initial_file.exists():
        Path("already-consumed").touch()
        return
    event = json.loads(Path("event.json").read_text())
    if event["id"] != event["root"]:
        Path("non-root-ignored").touch()
        return
    initial = json.loads(initial_file.read_text())
    initial_file.unlink()
    if not (
        initial.pop("initial_marker") == event["initial_marker"] and event["corroborated"] is True
    ):
        Path("event-refused").touch()
        return
    path = Path(initial.pop("origin"))
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as output:
        json.dump(
            {
                "schema_version": 1,
                "harness": "antigravity",
                **initial,
                "native_session_id": event["id"],
            },
            output,
        )
        output.flush()
        os.fsync(output.fileno())
        os.link(output.name, path)
    Path("claim-refused").touch()


def main() -> None:
    match sys.argv[1:]:
        case ["supervisor"]:
            raise SystemExit(
                subprocess.run(
                    (
                        "/bin/sh",
                        "-c",
                        'exec "$@"',
                        "fixture-injector",
                        sys.executable,
                        __file__,
                        "inner",
                    ),
                    check=False,
                    timeout=30,
                ).returncode
            )
        case ["inner"]:
            inner()
        case ["event"]:
            startup_event()
        case _:
            raise SystemExit(2)


if __name__ == "__main__":
    main()
