import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from slimemold.antigravity_origin import OriginDeadline, OriginTarget, publish_origin, wait_for_ack
from slimemold.attempt_origin import RECORD_MODE, unique_fields
from slimemold.clock_io import JSON, rows
from slimemold.leftover_sessions import Generation, positive_int

STARTUP_FILE = "SLIMEMOLD_ANTIGRAVITY_STARTUP"
HOOK_PYTHON = "SLIMEMOLD_HOOK_PYTHON"
STARTUP_PREFIX = ".slimemold-antigravity-start-"
STARTUP_LIMIT = 65536
HOLD = (
    "Automatic registration could not verify the original Antigravity conversation. "
    "Tell the dispatcher and wait before planning."
)
CLAIM_HOLD = (
    "Automatic Callboard registration could not be confirmed. "
    "Tell the dispatcher and wait before planning."
)
STARTUP_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    RecursionError,
    subprocess.SubprocessError,
)
Report = Callable[[tuple[str, ...], Mapping[str, str]], JSON]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def process_start(pid: int) -> datetime:
    result = subprocess.run(
        ["/bin/ps", "-o", "lstart=", "-p", str(pid)],
        env={"LC_ALL": "C", "TZ": "UTC0"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=3,
    )
    return datetime.strptime(result.stdout.strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)


def path_field(value: object) -> Path:
    if not isinstance(value, str) or not (path := Path(value)).is_absolute():
        raise ValueError("invalid Antigravity startup path")
    return path


@dataclass(frozen=True)
class Startup:
    generation: Generation
    initial_digest: str
    role_file: Path
    role_digest: str
    fleet_root: Path
    hooklinesinker: Path
    origin: OriginTarget | None

    @property
    def handle(self) -> str:
        return self.role_file.stem

    @property
    def started_at(self) -> str:
        return (
            datetime.fromtimestamp(self.generation.started_at, UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

    def record(self) -> JSON:
        return {
            "process": self.generation.wire(),
            "initial_digest": self.initial_digest,
            "role_path": str(self.role_file),
            "role_digest": self.role_digest,
            "fleet_root": str(self.fleet_root),
            "hooklinesinker": str(self.hooklinesinker),
            "origin": (
                {"file": str(self.origin.path), "directory_id": self.origin.directory_id}
                if self.origin is not None
                else None
            ),
        }

    @classmethod
    def parse(cls, record: object) -> "Startup":
        if not isinstance(record, dict) or not isinstance(process := record.get("process"), dict):
            raise TypeError("invalid Antigravity startup handoff")
        role = path_field(record.get("role_path"))
        initial_digest, role_digest = record.get("initial_digest"), record.get("role_digest")
        if (
            re.fullmatch(r"spore-[a-f0-9]{32}", role.stem) is None
            or not isinstance(initial_digest, str)
            or not isinstance(role_digest, str)
        ):
            raise ValueError("invalid Antigravity startup handoff")
        target = None
        if (origin := record.get("origin")) is not None:
            if not isinstance(origin, dict):
                raise ValueError("invalid Antigravity origin handoff")
            path = path_field(origin.get("file"))
            if path.name != f"{role.stem.removeprefix('spore-')}.json":
                raise ValueError("invalid Antigravity origin handoff")
            match origin.get("directory_id"):
                case [int(device), int(inode)] if type(device) is int and type(inode) is int:
                    target = OriginTarget(path, (device, inode))
                case _:
                    raise ValueError("invalid Antigravity origin directory identity")
        return cls(
            Generation(positive_int(process.get("pid")), positive_int(process.get("started_at"))),
            initial_digest,
            role,
            role_digest,
            path_field(record.get("fleet_root")),
            path_field(record.get("hooklinesinker")),
            target,
        )


@dataclass(frozen=True)
class StartupPaths:
    role: Path
    app_home: Path
    fleet_root: Path
    hooklinesinker: Path


def prepare_startup(
    paths: StartupPaths,
    message: str,
    origin: OriginTarget | None,
    *,
    deadline: OriginDeadline | None = None,
) -> tuple[str, Path]:
    if deadline is not None and origin is None:
        raise ValueError("Antigravity acknowledgement requires a managed origin")
    pid = os.getpid()
    initial = (
        f"[Fleet startup {uuid4().hex}]\n"
        "Wait for the dispatcher's startup check before planning or starting the task.\n\n"
        f"{message}"
    )
    startup = Startup(
        Generation(pid, positive_int(int(process_start(pid).timestamp()))),
        digest(initial),
        paths.role,
        digest(read_role(paths.role)),
        paths.fleet_root,
        paths.hooklinesinker,
        origin,
    )
    slot = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=paths.app_home, prefix=STARTUP_PREFIX, delete=False
        ) as record:
            slot = Path(record.name)
            os.fchmod(record.fileno(), RECORD_MODE)
            json.dump(startup.record(), record)
        if origin is not None and deadline is not None:
            wait_for_ack(origin, startup.generation, deadline)
    except (OSError, ValueError):
        if slot is not None:
            with suppress(OSError):
                slot.unlink(missing_ok=True)
        raise
    return initial, slot


def consume_startup(path: Path) -> Startup:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as record:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != RECORD_MODE
        ):
            raise ValueError("invalid Antigravity startup handoff")
        # Consume even an unverified first root; a replacement cannot inherit its assignment.
        path.unlink()
        raw = record.read(STARTUP_LIMIT + 1)
    if len(raw) > STARTUP_LIMIT:
        raise ValueError("Antigravity startup handoff is too large")
    return Startup.parse(json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields))


def original_input(event: JSON, startup: Startup, home: Path) -> tuple[str, str]:
    conversation, initial = event.get("conversationId"), event.get("lastUserInput")
    if (
        not isinstance(conversation, str)
        or str(UUID(conversation)) != conversation
        or event.get("rootConversationId") != conversation
        or not isinstance(initial, str)
        or digest(initial) != startup.initial_digest
    ):
        raise ValueError("Antigravity startup event did not match the initial prompt")
    transcript = path_field(event.get("transcriptPath"))
    logs = home / ".gemini/antigravity-cli/brain" / conversation / ".system_generated/logs"
    if transcript.parent != logs or transcript.name not in (
        "transcript.jsonl",
        "transcript_full.jsonl",
    ):
        raise ValueError("Antigravity startup event did not match the transcript path")
    return conversation, str(transcript)


def verify_root(snapshot: JSON, startup: Startup, conversation: str, transcript: str) -> None:
    if (
        type(snapshot.get("protocol")) is not int
        or snapshot["protocol"] != 1
        or snapshot.get("problems") != []
    ):
        raise ValueError("incomplete Hooklinesinker snapshot")
    running = [row for row in rows(snapshot, "sessions") if row.get("running") is True]
    routes = []
    roots = []
    for row in running:
        process, session = row.get("process"), row.get("session")
        if isinstance(session, dict) and session.get("id") == conversation:
            routes.append(row)
        if (
            row.get("agent") == "antigravity"
            and isinstance(process, dict)
            and type(process.get("pid")) is int
            and process["pid"] == startup.generation.pid
            and process.get("startedAt") == startup.started_at
        ):
            roots.append(row)
    if len(roots) != 1 or len(routes) != 1 or roots[0] != routes[0]:
        raise ValueError("expected one unambiguous Antigravity root for this launch")
    root = roots[0]
    if (
        type(root.get("protocol")) is not int
        or root["protocol"] != 1
        or root["remoteHost"] is not None
        or root.get("event") != "SessionStart"
        or root["session"].get("transcriptPath") != transcript
    ):
        raise ValueError("Hooklinesinker did not corroborate the Antigravity startup event")


def read_role(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Antigravity role must be a regular file")
        return stream.read()


def record_root(path: Path, startup: Startup, conversation: str) -> None:
    original = {
        "schema_version": 1,
        "handle": startup.handle,
        "native_session_id": conversation,
        "pid": startup.generation.pid,
        "started_at": startup.started_at,
    }
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as record:
        json.dump(original, record)
        record.flush()
        os.link(record.name, path.with_suffix(".root.json"))


def claim(report: Report, handle: str, conversation: str) -> bool:
    answer = report(
        ("callboard", "join", handle, "--native-session", conversation, "--json"),
        {"ANTIGRAVITY_CONVERSATION_ID": conversation},
    )
    participant = answer.get("participant")
    return (
        type(answer.get("schema_version")) is int
        and answer["schema_version"] == 1
        and answer.get("status") == "ok"
        and answer.get("displaced") == []
        and isinstance(participant, dict)
        and participant.get("handle") == handle
        and participant.get("kind") == "agent"
        and participant.get("route") == conversation
    )


def root_startup_event(event: JSON) -> bool:
    root, conversation = event.get("rootConversationId"), event.get("conversationId")
    return event.get("hookEventName") == "SessionStart" and not (
        isinstance(conversation, str)
        and conversation
        and isinstance(root, str)
        and root
        and root != conversation
    )


def consume_slot(home: Path, slot: Path) -> Startup:
    if slot.parent != home or not slot.name.startswith(STARTUP_PREFIX):
        raise ValueError("invalid Antigravity startup slot")
    return consume_startup(slot)


def startup_message(event: JSON, *, home: Path, slot: Path, report: Report) -> str | None:
    if not root_startup_event(event):
        return None
    try:
        startup = consume_slot(home, slot)
        conversation, transcript = original_input(event, startup, home)
        snapshot = report((str(startup.hooklinesinker), "sessions", "--json"), {})
        verify_root(snapshot, startup, conversation, transcript)
        role = read_role(startup.role_file)
        if digest(role) != startup.role_digest:
            raise ValueError("Antigravity startup role changed")
        if startup.origin is not None:
            publish_origin(startup.origin, startup.generation, conversation)
        else:
            record_root(slot, startup, conversation)
    except STARTUP_ERRORS:
        return HOLD
    try:
        joined = claim(report, startup.handle, conversation)
    except STARTUP_ERRORS:
        joined = False
    if not joined:
        return CLAIM_HOLD
    return (
        f"{role}\n\n"
        f"In the fleet role, resolve ~/{startup.fleet_root.name} as {startup.fleet_root}. "
        f"Callboard handle {startup.handle} joined. Wait for the dispatcher's startup check before planning."
    )
