import json
import os
import re
import tempfile
from pathlib import Path

from slimemold.runtime.launch_records import MAX_RECORD, Kind, check_directory, identity, opened
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import ancestors, processes

TESTED = ("codex-cli 0.172.0", "codex-cli 0.179.0")
LEGACY_TESTED = ("codex-cli 0.172.0", "codex-cli 0.179.0")
VERSION = r"codex-cli [A-Za-z0-9.+_-]{1,64}"
VERSION_NUMBER = re.compile(r"codex-cli (\d+)\.(\d+)\.(\d+)(?:[-+][A-Za-z0-9.+_-]+)?")
DIRECTORY = "codex-start-failures"
MAX_ANCESTRY = 64
ATTEMPT = re.compile(r"spore-([0-9a-f]{32})")


def parse_version(version: str) -> tuple[int, int, int] | None:
    if not re.fullmatch(VERSION, version):
        return None
    match = VERSION_NUMBER.fullmatch(version)
    if match is None:
        return None
    return (int(match[1]), int(match[2]), int(match[3]))


def _minimum_version() -> tuple[int, int, int]:
    parsed = [value for entry in TESTED if (value := parse_version(entry)) is not None]
    if not parsed:
        raise ValueError("TESTED must contain at least one valid Codex version")
    return min(parsed)


MINIMUM = _minimum_version()
MINIMUM_TEXT = f"codex-cli {'.'.join(str(part) for part in MINIMUM)}"
MESSAGE = re.compile(
    rf"slimemold: unsupported Codex version: (?:unavailable|{VERSION}); "
    rf"minimum: {re.escape(MINIMUM_TEXT)}; "
    rf"tested: {re.escape(', '.join(TESTED))}"
)
LEGACY_MESSAGE = re.compile(
    rf"slimemold: unverified Codex version: (?:unavailable|{VERSION}); "
    rf"tested: {re.escape(', '.join(LEGACY_TESTED))}"
)


def allowed(version: str) -> bool:
    parsed = parse_version(version)
    return parsed is not None and parsed >= MINIMUM


def untested_notice(version: str) -> str:
    return f"slimemold: untested Codex version: {version}; tested: {', '.join(TESTED)}"


def diagnostic(version: str) -> str:
    detected = version if re.fullmatch(VERSION, version) else "unavailable"
    return (
        f"slimemold: unsupported Codex version: {detected}; "
        f"minimum: {MINIMUM_TEXT}; tested: {', '.join(TESTED)}"
    )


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
            or (MESSAGE.fullmatch(message) is None and LEGACY_MESSAGE.fullmatch(message) is None)
            or not isinstance(chain, list)
            or len(chain) > MAX_ANCESTRY
            or [root.pid, root.started_at] not in chain
        ):
            return None
        return message
    except (OSError, ValueError, TypeError, RecursionError):
        return None
