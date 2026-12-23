import argparse
import json
import os
import pwd
import time
from dataclasses import asdict
from pathlib import Path
from typing import cast

from origin_observer_fixture import clock, inside
from slimemold.attempt_origin import (
    OriginStart,
    read_record,
    remember,
    require_private_directory,
    reserve,
)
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
    else:
        progress = replay(
            clock(home)[1],
            args.attempt,
            Evidence(
                time.time(),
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
