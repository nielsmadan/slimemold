import json
import os
import re
import tempfile
from pathlib import Path

from slimemold.runtime.launch_records import MAX_RECORD, Kind, check_directory, identity, opened
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import ancestors, processes

TESTED = ("codex-cli 0.172.0", "codex-cli 0.179.0")
VERSION = r"codex-cli [A-Za-z0-9.+_-]{1,64}"
DIRECTORY = "codex-start-failures"
MAX_ANCESTRY = 64
ATTEMPT = re.compile(r"spore-([0-9a-f]{32})")


def diagnostic(version: str) -> str:
    detected = version if re.fullmatch(VERSION, version) else "unavailable"
    return f"slimemold: unverified Codex version: {detected}; tested: {', '.join(TESTED)}"


def write_failure(env: dict[str, str], version: str) -> None:
    launch = identity(env, Kind.CODEX_SERVER)
    if launch is None or (match := ATTEMPT.fullmatch(launch.agent)) is None:
        return
    attempt = match[1]
    if launch.id != attempt[:8]:
        return
    table = processes()
    chain = ancestors(os.getpid(), table)
    if len(chain) > MAX_ANCESTRY:
        return
    path = launch.directory.parent / DIRECTORY
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(path)
    record = {
        "attempt": attempt,
        "agent": launch.agent,
        "launch": launch.id,
        "message": diagnostic(version),
        "ancestry": [[pid, int(table[pid].start.timestamp())] for pid in chain],
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path, delete=False
        ) as file:
            temporary = Path(file.name)
            json.dump(record, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path / f"{attempt}.json")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_failure(directory: Path, attempt: str, agent: str, root: Generation | None) -> str | None:
    if root is None or ATTEMPT.fullmatch(agent) is None or agent != f"spore-{attempt}":
        return None
    path = directory / DIRECTORY
    try:
        check_directory(path)
        raw = opened(path / f"{attempt}.json")
        if raw is None or len(raw) > MAX_RECORD:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {
            "attempt",
            "agent",
            "launch",
            "message",
            "ancestry",
        }:
            return None
        message, chain = data["message"], data["ancestry"]
        if (
            data["attempt"] != attempt
            or data["agent"] != agent
            or data["launch"] != attempt[:8]
            or not isinstance(message, str)
            or not re.fullmatch(
                rf"slimemold: unverified Codex version: (?:unavailable|{VERSION}); "
                rf"tested: {re.escape(', '.join(TESTED))}",
                message,
            )
            or not isinstance(chain, list)
            or len(chain) > MAX_ANCESTRY
            or [root.pid, root.started_at] not in chain
        ):
            return None
        return message
    except (OSError, ValueError, TypeError, RecursionError):
        return None
