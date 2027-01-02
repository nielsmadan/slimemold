import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from uuid import UUID, uuid4

from slimemold.adapters.antigravity.antigravity_origin import (
    OriginDeadline,
    OriginTarget,
    publish_origin,
    wait_for_ack,
)
from slimemold.runtime import darwin_proc
from slimemold.runtime.launch_records import Kind, Launch, Member, clock_directory, record_session
from slimemold.runtime.layout import valid_name
from slimemold.runtime.leftover_sessions import Generation, positive_int
from slimemold.scheduler.clock_io import JSON, rows
from slimemold.spores.attempt_origin import RECORD_MODE, unique_fields

STARTUP_FILE = "SLIMEMOLD_ANTIGRAVITY_STARTUP"
HOOK_PYTHON = "SLIMEMOLD_HOOK_PYTHON"
STARTUP_PREFIX = ".slimemold-antigravity-start-"
PERMANENT_STARTUP_PREFIX = ".slimemold-antigravity-permanent-"
STARTUP_LIMIT = 65536
NAME_WAIT_SECONDS = 6.0


def is_permanent_slot(slot: Path) -> bool:
    return slot.name.startswith(PERMANENT_STARTUP_PREFIX)


HOLD = (
    "Automatic registration could not verify the original Antigravity conversation. "
    "Tell the dispatcher and wait before planning."
)
CLAIM_HOLD = (
    "Automatic Callboard registration could not be confirmed. "
    "Tell the dispatcher and wait before planning."
)
PERMANENT_HOLD = "Automatic registration could not verify the original Antigravity conversation."
PERMANENT_CLAIM_HOLD = (
    "Automatic Callboard registration could not be confirmed. Run `bellhop whoami`; once it shows "
    "your agent name, run `callboard join` with that name."
)
STARTUP_TIMEOUTS = (TimeoutError, subprocess.TimeoutExpired)
STARTUP_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    RecursionError,
    subprocess.SubprocessError,
)
Report = Callable[[tuple[str, ...], Mapping[str, str]], JSON]


class RootFailure(Enum):
    INCOMPLETE = "Hooklinesinker snapshot has an invalid protocol"
    PROBLEMS = "Hooklinesinker snapshot reports a problem"
    MISSING = "no matching Hooklinesinker row for this launch"
    MULTIPLE = "multiple matching Hooklinesinker rows for this launch"
    DIFFERENT = "Hooklinesinker rows identify different sessions"
    EVENT = "Hooklinesinker row has the wrong event"
    ROW = "Hooklinesinker row did not corroborate the startup event"


class StartupRefusal(ValueError):
    def __init__(self, reason: RootFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def process_start(pid: int) -> datetime:
    if sys.platform == "darwin":
        return datetime.fromtimestamp(darwin_proc.process_info(pid).started_at, UTC)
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
    initial_digest: str | None
    role_file: Path
    role_digest: str
    fleet_root: Path
    hooklinesinker: Path
    origin: OriginTarget | None
    dispatched: bool = True
    launch_record: Mapping[str, str] | None = None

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
        payload: dict[str, object] = {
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
        if not self.dispatched:
            payload["dispatched"] = False
        if self.launch_record is not None:
            payload["launch_record"] = dict(self.launch_record)
        return payload

    @classmethod
    def parse(cls, record: object) -> "Startup":
        if not isinstance(record, dict) or not isinstance(process := record.get("process"), dict):
            raise TypeError("invalid Antigravity startup handoff")
        role = path_field(record.get("role_path"))
        dispatched = record.get("dispatched", True)
        if not isinstance(dispatched, bool):
            raise TypeError("invalid Antigravity startup handoff")
        initial_digest, role_digest = record.get("initial_digest"), record.get("role_digest")
        if dispatched:
            valid_role = re.fullmatch(r"spore-[a-f0-9]{32}", role.stem) is not None
            valid_initial = isinstance(initial_digest, str)
        else:
            valid_role = role.parent.parent.name != "spores" and valid_name(role.stem)
            valid_initial = initial_digest is None or isinstance(initial_digest, str)
        if not valid_role or not valid_initial or not isinstance(role_digest, str):
            raise ValueError("invalid Antigravity startup handoff")
        target = None
        if (origin := record.get("origin")) is not None:
            if not dispatched or not isinstance(origin, dict):
                raise ValueError("invalid Antigravity origin handoff")
            path = path_field(origin.get("file"))
            if path.name != f"{role.stem.removeprefix('spore-')}.json":
                raise ValueError("invalid Antigravity origin handoff")
            match origin.get("directory_id"):
                case [int(device), int(inode)] if type(device) is int and type(inode) is int:
                    target = OriginTarget(path, (device, inode))
                case _:
                    raise ValueError("invalid Antigravity origin directory identity")
        launch_record = _parse_launch_record(record.get("launch_record"))
        return cls(
            Generation(positive_int(process.get("pid")), positive_int(process.get("started_at"))),
            initial_digest,
            role,
            role_digest,
            path_field(record.get("fleet_root")),
            path_field(record.get("hooklinesinker")),
            target,
            dispatched=dispatched,
            launch_record=launch_record,
        )


def _parse_launch_record(value: object) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TypeError("invalid Antigravity launch record handoff")
    keys = ("agent", "launch_id", "member_id", "state_home")
    if set(value) != set(keys) or not all(isinstance(value[k], str) and value[k] for k in keys):
        raise ValueError("invalid Antigravity launch record handoff")
    return dict(value)


@dataclass(frozen=True)
class StartupPaths:
    role: Path
    app_home: Path
    fleet_root: Path
    hooklinesinker: Path


def prepare_startup(  # noqa: PLR0913
    paths: StartupPaths,
    message: str | None,
    origin: OriginTarget | None,
    *,
    deadline: OriginDeadline | None = None,
    dispatched: bool = True,
    launch_record: Mapping[str, str] | None = None,
) -> tuple[str | None, Path]:
    if deadline is not None and origin is None:
        raise ValueError("Antigravity acknowledgement requires a managed origin")
    if not dispatched and (origin is not None or deadline is not None):
        raise ValueError("permanent Antigravity agent cannot take a dispatch origin")
    pid = os.getpid()
    if dispatched:
        if message is None:
            raise ValueError("dispatched Antigravity spore requires an initial message")
        initial: str | None = (
            f"[Fleet startup {uuid4().hex}]\n"
            "Wait for the dispatcher's startup check before planning or starting the task.\n\n"
            f"{message}"
        )
    else:
        initial = message
    startup = Startup(
        Generation(pid, positive_int(int(process_start(pid).timestamp()))),
        digest(initial) if initial is not None else None,
        paths.role,
        digest(read_role(paths.role)),
        paths.fleet_root,
        paths.hooklinesinker,
        origin,
        dispatched=dispatched,
        launch_record=launch_record,
    )
    slot = None
    prefix = STARTUP_PREFIX if dispatched else PERMANENT_STARTUP_PREFIX
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=paths.app_home, prefix=prefix, delete=False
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
    ):
        raise ValueError("Antigravity startup event did not match the initial prompt")
    if startup.initial_digest is not None and (
        not isinstance(initial, str) or digest(initial) != startup.initial_digest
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
    if type(snapshot.get("protocol")) is not int or snapshot["protocol"] != 1:
        raise StartupRefusal(RootFailure.INCOMPLETE)
    if snapshot.get("problems") != []:
        raise StartupRefusal(RootFailure.PROBLEMS)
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
    if not roots or not routes:
        raise StartupRefusal(RootFailure.MISSING)
    if len(roots) != 1 or len(routes) != 1:
        raise StartupRefusal(RootFailure.MULTIPLE)
    if roots[0] != routes[0]:
        raise StartupRefusal(RootFailure.DIFFERENT)
    root = roots[0]
    if (
        type(root.get("protocol")) is not int
        or root["protocol"] != 1
        or root["remoteHost"] is not None
    ):
        raise StartupRefusal(RootFailure.ROW)
    if root.get("event") != "SessionStart":
        raise StartupRefusal(RootFailure.EVENT)
    if root["session"].get("transcriptPath") != transcript:
        raise StartupRefusal(RootFailure.ROW)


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


def named(report: Report, handle: str, conversation: str) -> bool:
    deadline = time.monotonic() + NAME_WAIT_SECONDS
    while True:
        with suppress(*STARTUP_ERRORS):
            answer = report(
                ("bellhop", "whoami", "--json"), {"ANTIGRAVITY_CONVERSATION_ID": conversation}
            )
            session = answer.get("session")
            if isinstance(session, dict) and session.get("agent") == handle:
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def claim(report: Report, handle: str, conversation: str, *, dispatched: bool = True) -> bool:
    args = (
        ("callboard", "join", handle, "--native-session", conversation, "--json")
        if dispatched
        else ("callboard", "join", handle, "--json")
    )
    answer = report(args, {"ANTIGRAVITY_CONVERSATION_ID": conversation})
    participant = answer.get("participant")
    expected_route = conversation if dispatched else handle
    return (
        type(answer.get("schema_version")) is int
        and answer["schema_version"] == 1
        and answer.get("status") == "ok"
        and answer.get("displaced") == []
        and isinstance(participant, dict)
        and participant.get("handle") == handle
        and participant.get("kind") == "agent"
        and participant.get("route") == expected_route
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
    if slot.parent != home or not slot.name.startswith((STARTUP_PREFIX, PERMANENT_STARTUP_PREFIX)):
        raise ValueError("invalid Antigravity startup slot")
    return consume_startup(slot)


def _record_launch_session(startup: Startup, home: Path, conversation: str) -> None:
    if startup.launch_record is None:
        return
    with suppress(*STARTUP_ERRORS):
        rec = startup.launch_record
        record_session(
            Launch(
                rec["agent"],
                rec["launch_id"],
                clock_directory(Path(rec["state_home"])) / "launches",
                str(home),
            ),
            Member(
                Kind.ANTIGRAVITY,
                rec["member_id"],
                startup.generation.pid,
                startup.generation.pid,
                conversation,
            ),
        )


def claim_failure(
    report: Report, startup: Startup, conversation: str, dispatched: bool
) -> str | None:
    try:
        if not dispatched and not named(report, startup.handle, conversation):
            return "agent name was not confirmed before timeout"
        if claim(report, startup.handle, conversation, dispatched=dispatched):
            return None
    except STARTUP_TIMEOUTS:
        return "Callboard claim timed out"
    except STARTUP_ERRORS:
        pass
    return "Callboard claim was not confirmed"


def startup_message(event: JSON, *, home: Path, slot: Path, report: Report) -> str | None:
    if not root_startup_event(event):
        return None
    dispatched = not is_permanent_slot(slot)
    reason = "startup handoff could not be read"
    try:
        try:
            startup = consume_slot(home, slot)
        except FileNotFoundError:
            if not dispatched:
                return None
            raise
        dispatched = startup.dispatched
        reason = "startup event did not match the handoff"
        conversation, transcript = original_input(event, startup, home)
        reason = "Hooklinesinker report failed"
        snapshot = report((str(startup.hooklinesinker), "sessions", "--json"), {})
        reason = "Hooklinesinker snapshot could not be verified"
        verify_root(snapshot, startup, conversation, transcript)
        reason = "startup role could not be verified"
        role = read_role(startup.role_file)
        if digest(role) != startup.role_digest:
            raise ValueError("Antigravity startup role changed")
        reason = "startup origin could not be recorded"
        if startup.origin is not None:
            publish_origin(startup.origin, startup.generation, conversation)
        else:
            record_root(slot, startup, conversation)
        _record_launch_session(startup, home, conversation)
    except STARTUP_ERRORS as error:
        if isinstance(error, StartupRefusal):
            reason = error.reason.value
        elif isinstance(error, STARTUP_TIMEOUTS):
            reason = f"{reason}: timeout"
        return f"{HOLD if dispatched else PERMANENT_HOLD} Reason: {reason}."
    if claim_reason := claim_failure(report, startup, conversation, dispatched):
        hold = CLAIM_HOLD if dispatched else PERMANENT_CLAIM_HOLD
        return f"{hold} Reason: {claim_reason}."
    if not dispatched:
        return (
            f"In the fleet role, resolve ~/{startup.fleet_root.name} as {startup.fleet_root}. "
            f"Callboard handle {startup.handle} joined."
        )
    return (
        f"{role}\n\n"
        f"In the fleet role, resolve ~/{startup.fleet_root.name} as {startup.fleet_root}. "
        f"Callboard handle {startup.handle} joined. Wait for the dispatcher's startup check before planning."
    )
