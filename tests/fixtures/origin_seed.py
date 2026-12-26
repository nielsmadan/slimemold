import json
import os
from dataclasses import asdict
from pathlib import Path

from slimemold.runtime.leftover_sessions import Generation
from slimemold.spores.attempt_origin import OriginStart, remember, reserve
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.spores.origin_terminal import Identity, Pane, TerminalWitness

SESSION = "37eb86ad-5d06-423f-9ffa-33fc26925d64"
PROCESS = Generation(845, 1_800_000_000)


def witness_for(directory: Path, attempt: str, process: Generation) -> TerminalWitness:
    birth = process.started_at * 1_000_000
    return TerminalWitness(
        directory.resolve() / "origin.sock",
        (1, 2),
        birth,
        Pane(b"$1", b"%1", Identity(process.pid - 1, process.pid - 2, birth), f"spore-{attempt}"),
        Identity(process.pid, process.pid - 1, birth),
        "/fixture/native",
    )


def seed(directory: Path, app_home: Path, deadline: int) -> str:
    receipt = record_request(
        directory, Request("fixture", "receipt", "fixture-lead", "native", "Synthetic origin")
    )
    attempt = begin_attempt(directory, receipt).id
    handle = f"spore-{attempt}"
    origin = OriginStart(attempt, (handle, "antigravity", attempt), deadline)
    with transaction(directory, initialize=False) as db:
        reserve(db, directory, origin, app_home=app_home)
    with open(origin.path(directory), "x", encoding="utf-8", opener=private_open) as stream:
        json.dump(
            {
                "schema_version": 1,
                "attempt_id": attempt,
                "handle": handle,
                "harness": "antigravity",
                "launch_id": attempt,
                "process": asdict(PROCESS),
                "native_session_id": SESSION,
            },
            stream,
        )
    remember(directory, attempt, witness_for(directory, attempt, PROCESS))
    return attempt


def private_open(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
