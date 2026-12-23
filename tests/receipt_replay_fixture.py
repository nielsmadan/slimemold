import argparse
import json
import os
import pwd
import sqlite3
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import cast

from origin_observer_fixture import clock, inside
from slimemold.attempt_observed import Call, Controller
from slimemold.attempt_origin import (
    OriginStart,
    read_record,
    remember,
    require_private_directory,
    reserve,
)
from slimemold.attempt_origin_finish import FinishController, accept_diagnosis
from slimemold.attempt_readiness import rejected_push
from slimemold.attempt_receipt import Answer, Evidence, replay
from slimemold.clock_io import JSON
from slimemold.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.leftover_sessions import Generation, positive_int

SESSION = "37eb86ad-5d06-423f-9ffa-33fc26925d64"
PROCESS = Generation(845, 1_800_000_000)


def seed(home: Path, deadline: int) -> str:
    directory = clock(home)[1]
    receipt = record_request(
        directory, Request("fixture", "receipt", "fixture-lead", "native", "Synthetic replay")
    )
    attempt = begin_attempt(directory, receipt)
    if not attempt.created:
        raise ValueError("use a new fixture home to seed synthetic origin evidence")
    handle = f"spore-{attempt.id}"
    origin = OriginStart(attempt.id, (handle, "antigravity", attempt.id), deadline)
    with transaction(directory, initialize=False) as db:
        reserve(db, directory, origin)
    with open(origin.path(directory), "x", encoding="utf-8", opener=private_open) as stream:
        json.dump(
            {
                "schema_version": 1,
                "attempt_id": attempt.id,
                "handle": handle,
                "harness": "antigravity",
                "launch_id": attempt.id,
                "process": asdict(PROCESS),
                "native_session_id": SESSION,
            },
            stream,
        )
    remember(directory, attempt.id, PROCESS)
    return attempt.id


def private_open(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def read_input(home: Path, path: Path | None) -> JSON | None:
    if path is None:
        return None
    payload = read_record(inside(home, path))
    if not isinstance(payload, dict):
        raise TypeError("expected a JSON object in fixture input")
    return payload


def read_answer(home: Path, path: Path | None) -> Answer | None:
    raw = read_input(home, path)
    if raw is None:
        return None
    proc = raw.get("process")
    fields = tuple(raw.get(key) for key in ("challenge", "handle", "harness", "session"))
    if not isinstance(proc, dict) or not all(isinstance(field, str) for field in fields):
        raise ValueError("invalid fixture caller evidence")
    return Answer(
        *cast(tuple[str, str, str, str], fields),
        Generation(positive_int(proc.get("pid")), positive_int(proc.get("started_at"))),
    )


def live_commands(home: Path, app: Path, transport_state: Path) -> Call:
    env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "TMPDIR": str(home),
        "TZ": "UTC",
        "XDG_STATE_HOME": str(clock(home)[0]),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "BELLHOP_RUNTIME_DIR": str(home / "bellhop"),
    }
    if not all(Path(path).is_absolute() for path in env["PATH"].split(os.pathsep)):
        raise ValueError("expected an explicit fixture PATH")
    for key, path in env.items():
        if key.startswith("XDG_") or key == "BELLHOP_RUNTIME_DIR":
            env[key] = str(inside(home, Path(path)))

    def run(argv: tuple[str, ...], timeout: float) -> JSON | None:
        service_env = env
        if argv[0] == "hooklinesinker":
            service_env = env | {"HOME": str(app)}
        elif argv[0] == "bellhop":
            service_env = env | {"XDG_STATE_HOME": str(transport_state)}
        try:
            result = subprocess.run(
                argv,
                cwd=home,
                env=service_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            data = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        if isinstance(data, dict) and (
            result.returncode == 0 or (argv[:2] == ("bellhop", "send") and rejected_push(data))
        ):
            return data
        return None

    return run


def native_step(parser: argparse.ArgumentParser, args: argparse.Namespace, home: Path) -> JSON:
    app = inside(home, args.app_home)
    transport = inside(home, args.bellhop_state)
    if app == home or not app.is_dir() or not transport.is_dir():
        parser.error(
            "native observation requires a private app home and Bellhop state within the fixture"
        )
    directory, call = clock(home)[1], live_commands(home, app, transport)
    try:
        if args.command == "observe":
            result = asdict(Controller(directory, app, call).step(args.attempt))
            mode = "observed-answer"
        else:
            result = asdict(
                FinishController(directory, app, call).step(
                    args.attempt, args.lead, retry=args.retry
                )
            )
            mode = "finish"
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    return {"attempt": args.attempt, "mode": mode, **result}


def main() -> None:
    parser = argparse.ArgumentParser(description="Isolated, file-backed startup receipt replay")
    parser.add_argument("--home", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    seed_args = commands.add_parser("seed", help="make synthetic origin evidence in a new home")
    seed_args.add_argument("--seconds", type=int, default=120)
    step = commands.add_parser("step", help="replay one step with supplied JSON files")
    step.add_argument("--attempt", required=True)
    for key in ("board", "receipt", "answer"):
        step.add_argument(f"--{key}", type=Path)
    observe = commands.add_parser("observe", help="observe the original native startup exchange")
    finish = commands.add_parser("finish", help="observe an original native worker finish report")
    finish.add_argument(
        "--retry", metavar="CHALLENGE", help="replace this failed or expired unfinished exchange"
    )
    for native in (observe, finish):
        native.add_argument("--attempt", required=True)
        native.add_argument("--app-home", type=Path, required=True)
        native.add_argument("--bellhop-state", type=Path, required=True)
    accept = commands.add_parser(
        "accept-diagnosis", help="record independently checked fixture evidence"
    )
    accept.add_argument("--attempt", required=True)
    accept.add_argument(
        "--finding", nargs=3, action="append", required=True, metavar=("ID", "RESULT", "SOURCE")
    )
    for lead_only in (finish, accept):
        lead_only.add_argument("--lead", default="fixture-lead")
    args = parser.parse_args()
    require_private_directory(args.home.lstat())
    home = args.home.resolve(strict=True)
    if (
        home != Path(os.environ["HOME"]).resolve()
        or home == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    ):
        parser.error("set HOME to an isolated, private fixture directory")
    payload: JSON
    if args.command == "seed":
        if args.seconds <= 0:
            parser.error("seed needs a positive lifetime")
        attempt = seed(home, int(time.time()) + args.seconds)
        payload = {"attempt": attempt, "origin": "synthetic", "session": SESSION}
    elif args.command in ("observe", "finish"):
        payload = native_step(parser, args, home)
    elif args.command == "accept-diagnosis":
        try:
            when = accept_diagnosis(clock(home)[1], args.attempt, args.finding, args.lead)
        except (OSError, sqlite3.Error, ValueError) as exc:
            parser.error(str(exc))
        payload = {"attempt": args.attempt, "accepted_at": when}
    else:
        progress = replay(
            clock(home)[1],
            args.attempt,
            Evidence(
                board=read_input(home, args.board),
                receipt=read_input(home, args.receipt),
                answer=read_answer(home, args.answer),
            ),
        )
        payload = {
            "attempt": args.attempt,
            "mode": "fixture-replay",
            "evidence": {
                "board": "supplied" if args.board else None,
                "receipt": "supplied" if args.receipt else None,
                "answer": "supplied" if args.answer else None,
            },
            **asdict(progress),
        }
    print(json.dumps(payload))


if __name__ == "__main__":
    main()
