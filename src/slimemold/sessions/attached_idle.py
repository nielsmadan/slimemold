import json
import os
import re
import selectors
import shlex
import signal
import socket
import sqlite3
import subprocess
import time
import tomllib
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import ATTACHED_IDLE, Sink, printable, stamp
from slimemold.runtime.files import acquire_lock, read_file, replace_file
from slimemold.runtime.launch_records import session_id as valid_session_id
from slimemold.runtime.leftover_sessions import READ_ERRORS, Generation
from slimemold.runtime.self_exit import Process, ancestors, processes
from slimemold.runtime.store import STORE_ERRORS, named_since
from slimemold.sessions import attached_records, fork_start, side_records, terminal
from slimemold.sessions.attached_records import AttachedRecord, PaneProof
from slimemold.sessions.fork_pane import ForkRecord
from slimemold.sessions.fork_start import ForkPane, Server
from slimemold.sessions.private_terminal import NO_SERVER, socket_id
from slimemold.sessions.terminal import Binding
from slimemold.spores.attempt_origin import unique_fields

CONFIG = "attached-idle.toml"
LEDGER = "attached-idle.json"
LOCK = "attached-idle.lock"
DIGEST_SEEN = "attached-idle-events"
CONFIG_BYTES = 4096
LEDGER_BYTES = 256 * 1024
LOCK_SECONDS = 5.0
STEP_BUDGET = 45.0
PER_SESSION_BUDGET = 10.0
SHORT_WAIT_SECONDS = 5.0
POLL_SECONDS = 0.25
TYPE_VERIFY_SECONDS = 1.5
TYPE_VERIFY_POLL = 0.05
TMUX_CALL_SECONDS = 4.0
REPORTER_SECONDS = 8.0
EXCLUSION_SECONDS = 5.0
EXCLUSION_REAP_SECONDS = 0.5
EXCLUSION_OUTPUT_BYTES = 64 * 1024
SESSION_PLACEHOLDER = "{session}"
CONFIG_KEYS = frozenset({"idle_hours", "exclusion_command"})
MAX_TRIES = 3
STARTUP_GRACE = 120
FUTURE_SLOP_SECONDS = 60.0
PANE_DEAD_INDEX = 1
COPY_MODE_INDEX = 2

SGR = re.compile(r"\x1b\[([0-9;]*)m")
WIDE_COLOUR = re.compile(r"[345]8;(?:5;\d+|2;\d+;\d+;\d+)")
RULE_LINE = re.compile(r"─{20,}")
TITLED_TOP_RULE = re.compile(r"─{10,} \S(?:[^\x00-\x1f─]*\S)? ─{1,4}")
SECOND_RULE_OR_BOX = re.compile(r"[─━═╌╍┄┅]{10,}|[┌┐└┘╭╮╰╯╔╗╚╝]|─{3,}\s*[↑↓]\s+\d+\s+more")
SELECT_OR_CHOICE_LINE = re.compile(r"^\s*(?:[\u276f\u203a>\u2192]\s+\S|\d+[.)]\s+\S)")
OTHER_SLASH_COMPLETION = re.compile(
    r"^\s*(?:[\u276f\u203a>\u2192]\s*)?/[A-Za-z][A-Za-z0-9_-]*\s+\S"
)
EXIT_COMPLETION_LINE = re.compile(r"^\s*(?:[\u276f\u203a>\u2192]\s*)?/exit\s+Exit\b", re.IGNORECASE)
DIALOG_VETO_LINE = re.compile(
    r"\b(?:Esc(?:ape)? to cancel|Enter to select|Enter to confirm|enter confirm|esc close"
    r"|Choose (?:option|how|the text)|Select (?:a |an )"
    r"|Do you want to (?:proceed|allow|continue)|Do you trust|Type to (?:filter|search))\b",
    re.IGNORECASE,
)
CODEX_HINT = re.compile(r"(?:Ask Codex to do anything|Ask a follow-up question)")
MAX_ROWS_BELOW_BOX = 6
PI_MAX_PADDING_X = 3
PROMPT_MARKER: Mapping[str, str] = {
    "claude": "\u276f",
    "codex": "\u203a",
}
EXIT_KEY: Mapping[str, str] = {
    "pi": "C-d",
}
EXIT_COMMAND: Mapping[str, str] = {
    "claude": "/exit",
    "codex": "/exit",
    "pi": "/quit",
}
HARNESS_HOME_VAR: Mapping[str, str] = {
    "claude": "CLAUDE_CONFIG_DIR",
    "codex": "CODEX_HOME",
    "pi": "PI_CODING_AGENT_DIR",
}
PROTECTED_PHASES = frozenset({"working", "permission", "compacting"})

ExitOutcome = Literal["requested", "gone", "check-gone", "unclear", "retry"]
ExclusionResult = Literal["allowed", "excluded", "unknown"]


@dataclass(frozen=True)
class Clock:
    now: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class Settings:
    idle_hours: int
    exclusion_command: tuple[str, ...] | None = None

    @property
    def idle_seconds(self) -> float:
        return float(self.idle_hours * 3600)


@dataclass(frozen=True)
class EntryState:
    tries: int = 0
    reported_stuck: bool = False
    reported_unclear: str | None = None
    reported_excluded: bool = False


@dataclass(frozen=True)
class Snapshot:
    processes: Mapping[int, Process]
    reported: side_records.Reported
    bindings: Mapping[str, Binding]


@dataclass(frozen=True)
class VerifiedCandidate:
    record: AttachedRecord
    proof: PaneProof
    pane: ForkPane
    server: Server
    session_id: str
    process: Generation
    hls_record: Mapping[str, object]


@dataclass(frozen=True)
class Assessment:
    verdict: Literal["due", "protected", "unclear"]
    reason: str
    candidate: VerifiedCandidate | None = None
    pane: ForkPane | None = None
    session_id: str | None = None


@dataclass(frozen=True)
class _StepDeps:
    clock: Path
    env: Mapping[str, str]
    settings: Settings
    timer: Clock
    reporter_factory: Callable[[float], side_records.Reporter]
    bindings_loader: Callable[[], Mapping[str, Binding]]
    processes_loader: Callable[[], Mapping[int, Process]]
    sink: Sink
    apply: bool


def _parse_exclusion_command(raw: object, path: Path) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"{path}: exclusion_command must be a non-empty list of strings")
    program = raw[0]
    if (
        not program
        or program != program.strip()
        or "\0" in program
        or not program.isprintable()
        or SESSION_PLACEHOLDER in program
    ):
        raise ValueError(f"{path}: exclusion_command[0] must be an absolute executable path")
    program_path = Path(program)
    if (
        not program_path.is_absolute()
        or not program_path.name
        or program.endswith("/")
        or ".." in program_path.parts
    ):
        raise ValueError(f"{path}: exclusion_command[0] must be an absolute path without '..'")
    args: list[str] = [os.path.normpath(program)]
    placeholders = 0
    for item in raw[1:]:
        if "\0" in item or not item.isprintable():
            raise ValueError(
                f"{path}: exclusion_command arguments must be printable strings without NUL"
            )
        if item == SESSION_PLACEHOLDER:
            placeholders += 1
        elif SESSION_PLACEHOLDER in item:
            raise ValueError(
                f"{path}: exclusion_command must pass {SESSION_PLACEHOLDER} as its own argument"
            )
        args.append(item)
    if placeholders != 1:
        raise ValueError(
            f"{path}: exclusion_command must contain exactly one {SESSION_PLACEHOLDER} argument"
        )
    return tuple(args)


def load_settings(path: Path) -> Settings | None:
    raw = read_file(path, CONFIG_BYTES, follow=True)
    if raw is None:
        return None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except ValueError:
        raise ValueError(f"{path}: invalid TOML") from None
    if unknown := data.keys() - CONFIG_KEYS:
        raise ValueError(f"{path}: unexpected keys {', '.join(sorted(unknown))}")
    hours = data.get("idle_hours")
    if "idle_hours" not in data or type(hours) is not int or hours < 1:
        raise ValueError(f"{path}: expected idle_hours, a whole number of at least 1")
    exclusion = (
        _parse_exclusion_command(data["exclusion_command"], path)
        if "exclusion_command" in data
        else None
    )
    return Settings(hours, exclusion)


def reopen_command(harness: str, session_id: str, home: str | None) -> str:
    prefix: tuple[str, ...] = ()
    if home is not None and (var := HARNESS_HOME_VAR.get(harness)):
        prefix = ("env", f"{var}={home}")
    if harness == "claude":
        argv = (*prefix, "claude", "--resume", session_id)
    elif harness == "codex":
        argv = (*prefix, "codex", "resume", session_id)
    elif harness == "pi":
        argv = (*prefix, "pi", "--session", session_id)
    else:
        raise ValueError(f"unsupported harness: {harness}")
    return shlex.join(argv)


def load_ledger(path: Path) -> dict[str, EntryState]:
    raw = read_file(path, LEDGER_BYTES, private=True)
    if raw is None:
        return {}
    data = json.loads(raw, object_pairs_hook=unique_fields)
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or not isinstance(data.get("entries"), dict)
    ):
        raise ValueError("invalid attached-idle state")
    parsed: dict[str, EntryState] = {}
    for key, value in data["entries"].items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        tries = value.get("tries", 0)
        stuck = value.get("reported_stuck", False)
        unclear = value.get("reported_unclear")
        excluded = value.get("reported_excluded", False)
        if (
            type(tries) is int
            and tries >= 0
            and type(stuck) is bool
            and type(excluded) is bool
            and (unclear is None or isinstance(unclear, str))
        ):
            parsed[key] = EntryState(tries, stuck, unclear, excluded)
    return parsed


def save_ledger(path: Path, state: Mapping[str, EntryState]) -> None:
    payload = {
        "schema_version": 1,
        "entries": {
            key: {
                "tries": item.tries,
                "reported_stuck": item.reported_stuck,
                "reported_unclear": item.reported_unclear,
                "reported_excluded": item.reported_excluded,
            }
            for key, item in sorted(state.items())
            if (
                item.tries
                or item.reported_stuck
                or item.reported_unclear is not None
                or item.reported_excluded
            )
        },
    }
    replace_file(path, json.dumps(payload) + "\n", durable=True)


@contextmanager
def _ledger_lock(clock: Path, *, wait: float = 0.0) -> Iterator[None]:
    clock.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(clock / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        acquire_lock(fd, wait)
        yield
    finally:
        os.close(fd)


def _hint_state(sgr: str, dimmed: bool, grey: bool) -> tuple[bool, bool]:
    for code in WIDE_COLOUR.sub("38", sgr).split(";"):
        if code in ("", "0"):
            dimmed, grey = False, False
        elif code == "2":
            dimmed = True
        elif code == "22":
            dimmed = False
        elif code == "90":
            grey = True
        elif re.fullmatch(r"3\d|9[1-7]", code):
            grey = False
    return dimmed, grey


def _split_normal_and_hint(
    above: str, line: str, *, dim_only: bool = False
) -> tuple[str, str] | None:
    dimmed, grey = False, False
    for sgr in SGR.findall(above):
        dimmed, grey = _hint_state(sgr, dimmed, grey)
    normal: list[str] = []
    hint: list[str] = []
    seen_hint = False
    for index, part in enumerate(SGR.split(line)):
        if index % 2:
            dimmed, grey = _hint_state(part, dimmed, grey)
        elif dimmed or (not dim_only and grey):
            if part:
                seen_hint = True
                hint.append(part)
        elif part:
            if seen_hint and part.strip(" \u00a0"):
                return None
            normal.append(part)
    return "".join(normal), "".join(hint)


def _empty_prompt_line(harness: str, lines: Sequence[str], row: int) -> bool:
    split = _split_normal_and_hint("\n".join(lines[:row]), lines[row], dim_only=harness == "claude")
    if split is None:
        return False
    normal, hint = split
    if normal.rstrip(" \u00a0") != PROMPT_MARKER[harness]:
        return False
    if harness == "claude":
        return True
    hint_text = hint.strip(" \u00a0")
    return hint_text == "" or CODEX_HINT.fullmatch(hint_text) is not None


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _top_rule_matches(top: str, bottom: str) -> bool:
    if top == bottom:
        return True
    return TITLED_TOP_RULE.fullmatch(top) is not None and _display_width(top) == _display_width(
        bottom
    )


def _below_row_vetoed(plain: str, *, allow_exit_completion: bool) -> bool:
    if SECOND_RULE_OR_BOX.search(plain) is not None or DIALOG_VETO_LINE.search(plain) is not None:
        return True
    if allow_exit_completion and EXIT_COMPLETION_LINE.match(plain) is not None:
        return False
    if SELECT_OR_CHOICE_LINE.match(plain) is not None:
        return True
    return allow_exit_completion and OTHER_SLASH_COMPLETION.match(plain) is not None


def _box_and_below_valid(
    lines: Sequence[str], row: int, *, allow_exit_completion: bool = False
) -> bool:
    if row == 0 or len(lines) <= row + 1:
        return False
    top = SGR.sub("", lines[row - 1]).rstrip(" \u00a0")
    bottom = SGR.sub("", lines[row + 1]).rstrip(" \u00a0")
    if RULE_LINE.fullmatch(bottom) is None or not _top_rule_matches(top, bottom):
        return False
    below = [SGR.sub("", line).rstrip(" \u00a0") for line in lines[row + 2 :]]
    if not (1 <= len(below) <= MAX_ROWS_BELOW_BOX) or not any(below):
        return False
    exit_completions = 0
    for plain in below:
        if allow_exit_completion and EXIT_COMPLETION_LINE.match(plain) is not None:
            exit_completions += 1
            if exit_completions > 1:
                return False
        if _below_row_vetoed(plain, allow_exit_completion=allow_exit_completion):
            return False
    return True


def _parse_cursor(cursor: bytes) -> tuple[int, int, int] | None:
    report = re.fullmatch(rb"([0-9]{1,3})\|([0-9]{1,3})\|([01])\n", cursor)
    if report is None:
        return None
    return int(report[1]), int(report[2]), int(report[3])


def _prompt_is_empty(harness: str, lines: Sequence[str], col: int, row: int, flag: int) -> bool:
    if harness == "pi":
        return (
            col <= PI_MAX_PADDING_X
            and SGR.sub("", lines[row]).strip(" \u00a0") == ""
            and _box_and_below_valid(lines, row)
        )
    return (
        flag == 1
        and col == 2  # noqa: PLR2004
        and _empty_prompt_line(harness, lines, row)
        and _box_and_below_valid(lines, row)
    )


def empty_prompt_cursor(harness: str, screen: bytes, cursor: bytes) -> tuple[int, int] | None:
    parsed = _parse_cursor(cursor)
    if harness not in EXIT_COMMAND or parsed is None:
        return None
    col, row, flag = parsed
    lines = screen.decode("utf-8", errors="replace").splitlines()
    if len(lines) <= row + 1:
        return None
    return (col, row) if _prompt_is_empty(harness, lines, col, row, flag) else None


def typed_command_cursor(
    harness: str, command: str, screen: bytes, cursor: bytes
) -> tuple[int, int] | None:
    parsed = _parse_cursor(cursor)
    marker = PROMPT_MARKER.get(harness)
    if marker is None or not command or parsed is None:
        return None
    col, row, flag = parsed
    if flag != 1 or col != 2 + len(command):
        return None
    lines = screen.decode("utf-8", errors="replace").splitlines()
    if len(lines) <= row + 1:
        return None
    plain = SGR.sub("", lines[row]).rstrip(" \u00a0")
    if plain not in (f"{marker} {command}", f"{marker}\u00a0{command}"):
        return None
    return (col, row) if _box_and_below_valid(lines, row, allow_exit_completion=True) else None


def _tmux_call(
    socket_path: Path,
    argv: tuple[str, ...],
    env: Mapping[str, str],
    deadline: float,
    monotonic: Callable[[], float],
) -> subprocess.CompletedProcess[bytes]:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("tmux call timed out")
    timeout = min(TMUX_CALL_SECONDS, remaining)
    client = fork_start.fork_client(env)
    return client(socket_path, argv, time.monotonic() + timeout)


def _running_server(
    socket_path: Path,
    env: Mapping[str, str],
    deadline: float,
    monotonic: Callable[[], float],
) -> Server | None:
    file = socket_id(socket_path)
    if file is None:
        return None
    done = _tmux_call(
        socket_path, ("display-message", "-p", "#{pid} #{start_time}"), env, deadline, monotonic
    )
    if done.returncode and done.stderr.startswith(NO_SERVER):
        return None
    if done.returncode or re.fullmatch(rb"[1-9][0-9]* [1-9][0-9]*\n", done.stdout) is None:
        raise ValueError("tmux did not identify itself")
    return Server(socket_path, file, done.stdout.decode().strip(), fork_start.fork_client(env))


def _marked_panes(
    server: Server,
    mark: str,
    env: Mapping[str, str],
    deadline: float,
    monotonic: Callable[[], float],
) -> list[ForkPane]:
    done = _tmux_call(
        server.socket, ("list-panes", "-a", "-F", fork_start.PANES), env, deadline, monotonic
    )
    if done.returncode != 0:
        raise ValueError(f"tmux list-panes exited {done.returncode}")
    lines = map(
        fork_start.PANE_LINE.fullmatch, done.stdout.decode("utf-8", errors="replace").splitlines()
    )
    found = {
        line[1]: ForkPane(line[1], int(line[5]), line[6], dead=line[2] == "1")
        for line in lines
        if line and line[4] == mark and line[3] in (line[5], "" if line[2] == "1" else line[5])
    }
    return list(found.values())


def _pane_of_proof(
    proof: PaneProof,
    env: Mapping[str, str],
    deadline: float,
    monotonic: Callable[[], float],
) -> ForkPane | None:
    server = _running_server(Path(proof.socket), env, deadline, monotonic)
    if server is None or (proof.socket_file, proof.server) != (server.file, server.identity):
        return None
    panes = _marked_panes(server, proof.mark, env, deadline, monotonic)
    if len(panes) > 1:
        raise ValueError("more than one pane carries the session mark")
    return panes[0] if panes else None


def _ancestry_overlaps(
    owner: int, gen: Generation, pane: ForkPane, table: Mapping[int, Process]
) -> bool:
    if owner in (gen.pid, pane.root):
        return True
    try:
        if owner in ancestors(gen.pid, table):
            return True
    except ValueError:
        return True
    if owner in table:
        try:
            owner_chain = ancestors(owner, table)
            if gen.pid in owner_chain or pane.root in owner_chain:
                return True
        except ValueError:
            return False
    return False


def _overlaps_binding(
    rec: AttachedRecord,
    sid: str,
    pane: ForkPane,
    gen: Generation,
    snapshot: Snapshot,
) -> bool:
    if rec.pane is None:
        return False
    sock_real = os.path.realpath(rec.pane.socket)
    for item in snapshot.bindings.values():
        if item.harness == rec.harness and item.session_id == sid:
            return True
        if item.owner is not None and _ancestry_overlaps(item.owner, gen, pane, snapshot.processes):
            return True
        if (
            item.target is not None
            and item.target.pane == pane.pane
            and os.path.realpath(item.target.socket) == sock_real
        ):
            return True
    return False


def _matching_hls(
    rec: AttachedRecord,
    proof: PaneProof,
    pane: ForkPane,
    snapshot: Snapshot,
    *,
    hostname: str | None = None,
) -> tuple[str, Generation, Mapping[str, object]] | str:
    host = socket.gethostname() if hostname is None else hostname
    sid, gen = side_records.prove_session_id(
        rec.harness,
        proof,
        pane,
        snapshot.reported,
        snapshot.processes,
        hostname=host,
        pinned=rec.process,
    )
    if sid is None or gen is None:
        return "hooklinesinker did not uniquely match this session"
    if rec.session_id is not None and sid != rec.session_id:
        return "hooklinesinker reported a different session ID than Slime Mold recorded"
    spec = fork_start.LAUNCHER_HARNESSES.get(rec.harness)
    proc_entry = snapshot.processes.get(gen.pid)
    if spec is None or proc_entry is None or Path(proc_entry.executable).name != spec.process_name:
        return "verified process is not the expected harness executable"
    matching = [
        row
        for row in snapshot.reported.get((rec.harness, sid), ())
        if side_records.reported_generation(row) == gen and row.get("running") is True
    ]
    if len(matching) != 1:
        return "hooklinesinker returned ambiguous records for this session"
    return sid, gen, matching[0]


def _parse_prompt_timestamp(raw: object, now: float) -> tuple[float | None, str]:
    if not isinstance(raw, str):
        return None, "lastPromptAt is not a timestamp"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None, "lastPromptAt is not valid RFC 3339"
    if parsed.tzinfo is None:
        return None, "lastPromptAt has no timezone"
    ts = parsed.timestamp()
    if ts <= 0 or ts > now + FUTURE_SLOP_SECONDS:
        return None, "lastPromptAt is out of range"
    return ts, "lastPromptAt"


def _prompt_reference_time(
    hls_rec: Mapping[str, object],
    rec: AttachedRecord,
    gen: Generation,
    now: float,
) -> tuple[float | None, str]:
    if "lastPromptAt" not in hls_rec:
        return None, "hooklinesinker did not report lastPromptAt"
    raw = hls_rec["lastPromptAt"]
    if raw is not None:
        return _parse_prompt_timestamp(raw, now)
    activity = hls_rec.get("activity")
    if (
        hls_rec.get("running") is True
        and isinstance(activity, dict)
        and type(activity.get("turns")) is int
        and activity["turns"] == 0
    ):
        return float(max(rec.started_at, gen.started_at)), "no-prompt-start"
    return None, "lastPromptAt is null without zero-turn proof"


def _check_activity(
    hls_rec: Mapping[str, object],
) -> tuple[Literal["protected", "unclear"], str] | None:
    activity = hls_rec.get("activity")
    if not isinstance(activity, dict):
        return "unclear", "hooklinesinker reported no activity"
    subagents = activity.get("subagents")
    if type(subagents) is not int or subagents < 0:
        return "unclear", "hooklinesinker subagents count is invalid"
    if subagents > 0:
        return "protected", "session has background tasks in progress"
    tool = activity.get("tool")
    if tool is not None:
        if not isinstance(tool, str):
            return "unclear", "hooklinesinker activity.tool is invalid"
        if tool:
            return "protected", f"session has active tool {tool}"
    return None


def _check_phase_and_prompt(
    hls_rec: Mapping[str, object],
) -> tuple[Literal["protected", "unclear"], str] | None:
    phase = hls_rec.get("phase")
    if not isinstance(phase, str):
        return "unclear", "hooklinesinker reported no phase"
    if phase in PROTECTED_PHASES:
        return "protected", f"session phase is {phase}"
    if phase != "idle":
        return "unclear", f"session phase is {phase}"
    awaiting = hls_rec.get("awaitingUser")
    if awaiting is True:
        return "protected", "session is waiting for a user answer"
    if awaiting is not None and type(awaiting) is not bool:
        return "unclear", "hooklinesinker awaitingUser is not a boolean"
    return None


def _check_background_work(
    hls_rec: Mapping[str, object],
) -> tuple[Literal["unclear"], str] | None:
    activity = hls_rec.get("activity")
    if not isinstance(activity, dict):
        return None
    has_bg = False
    has_wake = False
    if "backgroundTasks" in activity:
        bg = activity["backgroundTasks"]
        if type(bg) is not int or bg < 0:
            return "unclear", "hooklinesinker backgroundTasks count is invalid"
        has_bg = bg > 0
    if "scheduledWakeups" in activity:
        wake = activity["scheduledWakeups"]
        if type(wake) is not int or wake < 0:
            return "unclear", "hooklinesinker scheduledWakeups count is invalid"
        has_wake = wake > 0
    reason: str | None = None
    if has_bg and has_wake:
        reason = "session has background tasks and scheduled wakeups in progress"
    elif has_bg:
        reason = "session has background tasks in progress"
    elif has_wake:
        reason = "session has scheduled wakeups in progress"
    return ("unclear", reason) if reason is not None else None


def _evaluate_hls(
    hls_rec: Mapping[str, object],
    rec: AttachedRecord,
    gen: Generation,
    settings: Settings,
    now: float,
) -> tuple[Literal["due", "protected", "unclear"], str]:
    if issue := _check_phase_and_prompt(hls_rec) or _check_activity(hls_rec):
        return issue
    since, source = _prompt_reference_time(hls_rec, rec, gen, now)
    if since is not None and now - since < settings.idle_seconds:
        return "protected", "written to within the idle limit"
    if since is None:
        return "unclear", source
    if background := _check_background_work(hls_rec):
        return background
    return "due", f"idle past {settings.idle_hours}h ({source})"


def _resolve_server(
    proof: PaneProof,
    env: Mapping[str, str],
    deadline: float,
    monotonic: Callable[[], float],
) -> Server | Assessment:
    try:
        server = _running_server(Path(proof.socket), env, deadline, monotonic)
    except (TimeoutError, subprocess.TimeoutExpired):
        return Assessment("unclear", "tmux server check timed out")
    except (*READ_ERRORS, subprocess.SubprocessError) as exc:
        return Assessment("unclear", f"tmux server check failed: {printable(exc)}")
    if server is None or (proof.socket_file, proof.server) != (server.file, server.identity):
        return Assessment("protected", "tmux server is gone or replaced")
    return server


def _resolve_live_pane(
    rec: AttachedRecord,
    env: Mapping[str, str],
    deadline: float,
    monotonic: Callable[[], float],
) -> tuple[PaneProof, Server, ForkPane] | Assessment:
    if rec.kind not in ("side", "fork") or rec.harness not in EXIT_COMMAND or rec.pane is None:
        reason = (
            "record lacks tmux pane proof"
            if rec.kind in ("side", "fork") and rec.harness in EXIT_COMMAND
            else "not a managed side session or fork"
        )
        return Assessment("unclear", reason)
    proof = rec.pane
    server = _resolve_server(proof, env, deadline, monotonic)
    if isinstance(server, Assessment):
        return server
    try:
        panes = _marked_panes(server, proof.mark, env, deadline, monotonic)
    except (TimeoutError, *READ_ERRORS, subprocess.SubprocessError) as exc:
        reason = (
            "tmux pane check timed out"
            if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            else f"tmux pane check failed: {printable(exc)}"
        )
        return Assessment("unclear", reason)
    if len(panes) == 1 and not panes[0].dead:
        return proof, server, panes[0]
    if len(panes) > 1:
        return Assessment("unclear", "more than one pane carries the session mark")
    return Assessment("protected", "pane is already gone" if not panes else "pane is already dead")


def assess_candidate(  # noqa: PLR0913
    rec: AttachedRecord,
    env: Mapping[str, str],
    snapshot: Snapshot,
    settings: Settings,
    now: float,
    *,
    hostname: str | None = None,
    deadline: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> Assessment:
    call_deadline = monotonic() + PER_SESSION_BUDGET if deadline is None else deadline
    resolved = _resolve_live_pane(rec, env, call_deadline, monotonic)
    if isinstance(resolved, Assessment):
        return resolved
    if rec.started_at <= now + FUTURE_SLOP_SECONDS and now - rec.started_at < STARTUP_GRACE:
        return Assessment("protected", "session is still starting")
    proof, server, pane = resolved
    matched = _matching_hls(rec, proof, pane, snapshot, hostname=hostname)
    if isinstance(matched, str):
        return Assessment("unclear", matched, pane=pane)
    sid, gen, hls_rec = matched
    if _overlaps_binding(rec, sid, pane, gen, snapshot):
        return Assessment("protected", "overlaps a live Bellhop agent binding", pane=pane)
    verdict, reason = _evaluate_hls(hls_rec, rec, gen, settings, now)
    if verdict != "due":
        return Assessment(verdict, reason, pane=pane, session_id=sid)
    return Assessment(
        "due",
        reason,
        VerifiedCandidate(rec, proof, pane, server, sid, gen, hls_rec),
        pane=pane,
        session_id=sid,
    )


def _exit_guard(
    proof: PaneProof,
    pane: ForkPane,
    cursor: tuple[int, int],
    *,
    require_visible_cursor: bool,
) -> str:
    server_pid, _, server_start = proof.server.partition(" ")
    cursor_x, cursor_y = cursor
    checks: tuple[tuple[str, str | int], ...] = (
        ("pid", server_pid),
        ("start_time", server_start),
        ("pane_id", pane.pane),
        ("pane_pid", pane.root),
        ("pane_dead", 0),
        ("pane_in_mode", 0),
        ("cursor_x", cursor_x),
        ("cursor_y", cursor_y),
        (fork_start.MARK, f"{proof.mark}:{pane.root}"),
    )
    if require_visible_cursor:
        checks += (("cursor_flag", 1),)
    condition = "1"
    for key, value in checks:
        condition = f"#{{&&:{condition},#{{==:#{{{key}}},{value}}}}}"
    return condition


@dataclass(frozen=True)
class _ExitContext:
    env: Mapping[str, str]
    deadline: float
    monotonic: Callable[[], float]
    sleep: Callable[[float], None] = time.sleep


def _interpret_tmux_reply(
    done: subprocess.CompletedProcess[bytes],
    *,
    expected_reply: str = "requested",
    uncertain_outcome: ExitOutcome = "retry",
) -> tuple[ExitOutcome, str]:
    if done.returncode != 0:
        return (
            "check-gone" if uncertain_outcome == "retry" else uncertain_outcome,
            f"tmux if-shell exited {done.returncode}",
        )
    output = done.stdout.decode("utf-8", errors="replace").strip()
    if output == expected_reply:
        return "requested", expected_reply
    if output.startswith("refused|"):
        parts = output.split("|")
        if len(parts) > PANE_DEAD_INDEX and parts[PANE_DEAD_INDEX] == "1":
            return "gone", "pane already exited"
        if len(parts) > COPY_MODE_INDEX and parts[COPY_MODE_INDEX] == "1":
            return "unclear", "pane is in copy mode"
        return uncertain_outcome, "pane state changed before exit"
    return uncertain_outcome, f"unexpected tmux reply: {printable(output)[:80]}"


def _capture_prompt(
    candidate: VerifiedCandidate,
    ctx: _ExitContext,
    *,
    expected_command: str | None = None,
) -> tuple[int, int] | tuple[ExitOutcome, str]:
    socket_path = Path(candidate.proof.socket)
    pane_id = candidate.pane.pane
    screen = _tmux_call(
        socket_path,
        ("capture-pane", "-p", "-e", "-t", pane_id),
        ctx.env,
        ctx.deadline,
        ctx.monotonic,
    )
    cursor = _tmux_call(
        socket_path,
        (
            "display-message",
            "-p",
            "-t",
            pane_id,
            "#{cursor_x}|#{cursor_y}|#{cursor_flag}|#{pane_in_mode}|#{pane_dead}",
        ),
        ctx.env,
        ctx.deadline,
        ctx.monotonic,
    )
    if screen.returncode != 0 or cursor.returncode != 0:
        return "check-gone", "pane could not be captured before exit"
    parts = cursor.stdout.decode("utf-8", errors="replace").strip().split("|")
    if len(parts) == 5 and parts[4] == "1":  # noqa: PLR2004
        return "gone", "pane already exited"
    if len(parts) == 5 and parts[3] == "1":  # noqa: PLR2004
        return "unclear", "pane is in copy mode"
    cursor_info = (
        f"{parts[0]}|{parts[1]}|{parts[2]}\n".encode() if len(parts) >= 3 else b""  # noqa: PLR2004
    )
    found = (
        empty_prompt_cursor(candidate.record.harness, screen.stdout, cursor_info)
        if expected_command is None
        else typed_command_cursor(
            candidate.record.harness, expected_command, screen.stdout, cursor_info
        )
    )
    if found is not None:
        return found
    reason = (
        "pane input line holds a draft or is not at an empty prompt"
        if expected_command is None
        else "typed exit command could not be verified on the prompt line"
    )
    return "unclear", reason


def _guarded_tmux_send(
    candidate: VerifiedCandidate,
    cursor_pos: tuple[int, int],
    true_branch: str,
    ctx: _ExitContext,
    *,
    require_visible_cursor: bool,
) -> subprocess.CompletedProcess[bytes]:
    proof, pane = candidate.proof, candidate.pane
    guard = _exit_guard(proof, pane, cursor_pos, require_visible_cursor=require_visible_cursor)
    false_branch = (
        f"display-message -p -t {pane.pane} "
        f"'refused|#{{pane_dead}}|#{{pane_in_mode}}|#{{pane_pid}}|#{{{fork_start.MARK}}}'"
    )
    return _tmux_call(
        Path(proof.socket),
        ("if-shell", "-F", "-t", pane.pane, guard, true_branch, false_branch),
        ctx.env,
        ctx.deadline,
        ctx.monotonic,
    )


def _wait_typed_command(
    candidate: VerifiedCandidate, cmd: str, ctx: _ExitContext
) -> tuple[int, int] | tuple[ExitOutcome, str]:
    verify_until = min(ctx.deadline, ctx.monotonic() + TYPE_VERIFY_SECONDS)
    while True:
        captured = _capture_prompt(candidate, ctx, expected_command=cmd)
        if isinstance(captured[0], int) or captured[0] == "gone":
            return captured
        if captured[1] == "pane is in copy mode":
            return captured
        left = verify_until - ctx.monotonic()
        if left <= 0:
            return "unclear", str(captured[1])
        ctx.sleep(min(TYPE_VERIFY_POLL, left))


def _submit_verified_command(
    candidate: VerifiedCandidate, cmd: str, ctx: _ExitContext
) -> tuple[ExitOutcome, str]:
    proof, pane = candidate.proof, candidate.pane
    try:
        verified = _wait_typed_command(candidate, cmd, ctx)
        if not isinstance(verified[0], int):
            return verified[0], str(verified[1])
        if socket_id(Path(proof.socket)) != proof.socket_file:
            return "unclear", "tmux socket changed before sending enter"
        enter_done = _guarded_tmux_send(
            candidate,
            (verified[0], int(verified[1])),
            f"send-keys -t {pane.pane} Enter ; display-message -p requested",
            ctx,
            require_visible_cursor=True,
        )
    except (
        TimeoutError,
        subprocess.TimeoutExpired,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ):
        return "unclear", "tmux failed while verifying or submitting exit"
    return _interpret_tmux_reply(enter_done, uncertain_outcome="unclear")


def _send_two_step_exit(
    candidate: VerifiedCandidate,
    cmd: str,
    empty_cursor: tuple[int, int],
    ctx: _ExitContext,
) -> tuple[ExitOutcome, str]:
    pane = candidate.pane
    try:
        typed_done = _guarded_tmux_send(
            candidate,
            empty_cursor,
            f"send-keys -t {pane.pane} -l {cmd} ; display-message -p typed",
            ctx,
            require_visible_cursor=True,
        )
    except (
        TimeoutError,
        subprocess.TimeoutExpired,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ):
        return "unclear", "exit command write status is uncertain"
    if typed_done.returncode != 0:
        return "unclear", f"tmux if-shell exited {typed_done.returncode} while typing exit"
    reply = typed_done.stdout.decode("utf-8", errors="replace").strip()
    if reply == "typed":
        return _submit_verified_command(candidate, cmd, ctx)
    if reply.startswith("refused|"):
        return _interpret_tmux_reply(typed_done, expected_reply="typed")
    return "unclear", f"unexpected tmux reply while typing exit: {printable(reply)[:80]}"


def send_normal_exit(
    candidate: VerifiedCandidate,
    env: Mapping[str, str],
    deadline: float,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[ExitOutcome, str]:
    harness = candidate.record.harness
    proof, pane = candidate.proof, candidate.pane
    if socket_id(Path(proof.socket)) != proof.socket_file:
        return "unclear", "tmux socket changed before exit"
    if deadline - monotonic() <= 0:
        return "retry", "timed out before sending exit"
    ctx = _ExitContext(env, deadline, monotonic, sleep)
    try:
        captured = _capture_prompt(candidate, ctx)
        if not isinstance(captured[0], int):
            return captured[0], str(captured[1])
        cursor_pos = (captured[0], int(captured[1]))
        if key := EXIT_KEY.get(harness):
            done = _guarded_tmux_send(
                candidate,
                cursor_pos,
                f"send-keys -t {pane.pane} {key} ; display-message -p requested",
                ctx,
                require_visible_cursor=False,
            )
            return _interpret_tmux_reply(done)
        return _send_two_step_exit(candidate, EXIT_COMMAND[harness], cursor_pos, ctx)
    except (
        TimeoutError,
        subprocess.TimeoutExpired,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ):
        return "retry", "tmux failed while sending exit"


def _is_already_gone(candidate: VerifiedCandidate, deps: _StepDeps, deadline: float) -> bool:
    try:
        table = deps.processes_loader()
        proc_live = candidate.process.live(table)
    except (OSError, ValueError, subprocess.SubprocessError):
        proc_live = True
    try:
        pane = _pane_of_proof(candidate.proof, deps.env, deadline, deps.timer.monotonic)
        pane_live = pane is not None and not pane.dead
    except (TimeoutError, *READ_ERRORS, subprocess.SubprocessError):
        pane_live = True
    return not proc_live and not pane_live


def _wait_for_exit(
    candidate: VerifiedCandidate,
    deps: _StepDeps,
    deadline: float,
) -> bool:
    wait_until = min(deadline, deps.timer.monotonic() + SHORT_WAIT_SECONDS)
    while True:
        if _is_already_gone(candidate, deps, wait_until):
            return True
        left = wait_until - deps.timer.monotonic()
        if left <= 0:
            return False
        deps.timer.sleep(min(POLL_SECONDS, left))


def _load_bindings_safe(env: Mapping[str, str]) -> Mapping[str, Binding]:
    store = binding_store(env)
    if not os.path.lexists(store):
        return {}
    return terminal.binding_snapshot(store, include_starting=True)[1]


def _open_candidates(
    clock: Path,
    env: Mapping[str, str],
    snapshot: Snapshot,
    deadline: float,
    monotonic: Callable[[], float],
) -> tuple[list[AttachedRecord], bool]:
    side_files, side_dir_err = side_records.list_side_files(clock)
    fork_files, fork_dir_err = side_records.list_fork_files(clock)
    loaded, loaded_err = attached_records.list_loaded(attached_records.attached_directory(clock))
    open_attached = [item.record for item in loaded if item.record.ended_at is None]
    covered_ids = {item.record.record_id for item in loaded}
    covered_marks = {item.record.pane.mark for item in loaded if item.record.pane is not None}
    older_forks, fork_err = side_records.legacy_forks(clock, covered_ids, files=fork_files)

    def budgeted_pane(record: ForkRecord, call_env: Mapping[str, str]) -> ForkPane | None:
        proof = PaneProof(record.socket, record.socket_file, record.server, record.mark)
        return _pane_of_proof(proof, call_env, deadline, monotonic)

    older_sides, side_err = side_records.legacy_sides(
        clock,
        covered_marks,
        env,
        snapshot.processes,
        snapshot.reported,
        complete=True,
        files=side_files,
        pane_lookup=budgeted_pane,
    )
    had_errors = bool(side_dir_err or fork_dir_err or loaded_err or fork_err or side_err)
    return [*open_attached, *(rec for rec, _ in older_forks), *older_sides], had_errors


def _emit(sink: Sink, now: float, body: Mapping[str, object]) -> None:
    sink.write(stamp({"event": ATTACHED_IDLE, **body}, now))


def _visible_name(rec: AttachedRecord, pane: ForkPane | None) -> str:
    if (
        rec.kind == "fork"
        and pane is not None
        and rec.name == f"fork-{rec.record_id}"
        and pane.session.strip()
        and pane.session.isprintable()
        and len(pane.session) <= attached_records.NAME_CHARS
    ):
        return pane.session
    return rec.name


def _persist_ended(
    verified: VerifiedCandidate, deps: _StepDeps, now: float, deadline: float
) -> None:
    rec = verified.record
    ended = max(int(now), rec.started_at, verified.process.started_at)
    saved_ended = False
    with suppress(*READ_ERRORS):
        actual_rec: AttachedRecord | None
        actual_rec, _, created = attached_records.write_if_missing(
            deps.clock,
            replace(
                rec,
                name=_visible_name(rec, verified.pane),
                session_id=verified.session_id,
                process=verified.process,
                ended_at=ended,
                ended_at_observed=True,
            ),
        )
        if not created:
            path = attached_records.record_path(deps.clock, rec.record_id)
            actual_rec = attached_records.update_record(
                path,
                session_id=verified.session_id,
                process=verified.process,
                ended_at=ended,
                ended_at_observed=True,
            )
        saved_ended = actual_rec is not None and actual_rec.ended_at is not None
    if not saved_ended:
        return
    if rec.kind == "fork":
        marker = (
            deps.clock / fork_start.DIRECTORY / f"{rec.record_id}.{verified.session_id}.recorded"
        )
        with suppress(*READ_ERRORS):
            if not os.path.lexists(marker):
                replace_file(marker, "1\n", durable=True)
    if rec.kind == "side":
        lock_wait = min(LOCK_SECONDS, max(0.5, deadline - deps.timer.monotonic()))
        side_records.prune_ended_side_files(deps.clock, rec, lock_wait=lock_wait)


def _reverify_candidate(
    first: VerifiedCandidate,
    deps: _StepDeps,
    ledger: dict[str, EntryState],
    session_deadline: float,
) -> VerifiedCandidate | None:
    rec = first.record
    if session_deadline - deps.timer.monotonic() <= 0:
        return None
    reported, rep_problems, usable = deps.reporter_factory(session_deadline)()
    table = deps.processes_loader() if usable and not rep_problems else {}
    if not usable or rep_problems or os.getpid() not in table:
        return None
    fresh = Snapshot(table, reported, deps.bindings_loader())
    second = assess_candidate(
        rec,
        deps.env,
        fresh,
        deps.settings,
        deps.timer.now(),
        deadline=session_deadline,
        monotonic=deps.timer.monotonic,
    )
    if second.verdict == "protected":
        ledger.pop(rec.record_id, None)
        return None
    if second.verdict != "due" or second.candidate is None:
        _record_unclear(
            rec,
            second.reason,
            deps,
            ledger,
            pane=second.pane or first.pane,
            session_id=second.session_id or first.session_id,
        )
        return None
    verified = second.candidate
    if (
        verified.session_id != first.session_id
        or verified.process != first.process
        or verified.pane.pane != first.pane.pane
        or verified.pane.root != first.pane.root
    ):
        _record_unclear(
            rec,
            "session identity changed during re-verification",
            deps,
            ledger,
            pane=verified.pane,
            session_id=verified.session_id,
        )
        return None
    return verified


def _handle_non_requested_exit(
    result: tuple[ExitOutcome, str],
    verified: VerifiedCandidate,
    deps: _StepDeps,
    ledger: dict[str, EntryState],
    session_deadline: float,
) -> None:
    outcome, detail = result
    rec = verified.record
    if outcome == "gone" or (
        outcome == "check-gone" and _is_already_gone(verified, deps, session_deadline)
    ):
        ledger.pop(rec.record_id, None)
        return
    if outcome == "unclear":
        _record_unclear(
            rec, detail, deps, ledger, pane=verified.pane, session_id=verified.session_id
        )
    else:
        _record_failed_try(verified, detail, deps, ledger)


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"unexpected JSON constant: {token}")


def _parse_exclusion_output(status: int, raw: bytes) -> tuple[ExclusionResult, str]:
    if status != 0:
        return "unknown", f"exclusion check exited {status}"
    if len(raw) > EXCLUSION_OUTPUT_BYTES:
        return "unknown", "exclusion check output exceeded limit"
    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_fields,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return "unknown", "exclusion check returned invalid JSON"
    if not isinstance(data, dict):
        return "unknown", "exclusion check did not return a JSON object"
    excluded = data.get("excluded")
    if type(excluded) is not bool:
        return "unknown", "exclusion check omitted boolean excluded field"
    return ("excluded", "session is on the exclusion list") if excluded else ("allowed", "ok")


def _run_exclusion_command(
    argv: tuple[str, ...], env: Mapping[str, str], timeout: float
) -> tuple[int, bytes] | tuple[ExclusionResult, str]:
    until = time.monotonic() + timeout
    child = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=dict(env),
        start_new_session=True,
    )
    try:
        if child.stdout is None:
            return "unknown", "exclusion check stdout unavailable"
        with child.stdout, selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            data = bytearray()
            while True:
                left = until - time.monotonic()
                if left <= 0 or not selector.select(left):
                    return "unknown", "exclusion check timed out"
                part = os.read(
                    child.stdout.fileno(), min(65536, EXCLUSION_OUTPUT_BYTES + 1 - len(data))
                )
                if not part:
                    break
                data.extend(part)
                if len(data) > EXCLUSION_OUTPUT_BYTES:
                    return "unknown", "exclusion check output exceeded limit"
        status = child.wait(timeout=max(0.0, until - time.monotonic()))
        return status, bytes(data)
    except subprocess.TimeoutExpired:
        return "unknown", "exclusion check timed out"
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, signal.SIGKILL)
            with suppress(subprocess.TimeoutExpired):
                child.wait(timeout=EXCLUSION_REAP_SECONDS)


def _check_excluded(
    candidate: VerifiedCandidate, deps: _StepDeps, deadline: float
) -> tuple[ExclusionResult, str]:
    command = deps.settings.exclusion_command
    if command is None:
        return "allowed", "no exclusion command"
    remaining = deadline - deps.timer.monotonic()
    if remaining <= 0:
        return "unknown", "exclusion check timed out"
    qualified = f"{candidate.record.harness}:{candidate.session_id}"
    argv = tuple(qualified if arg == SESSION_PLACEHOLDER else arg for arg in command)
    try:
        result = _run_exclusion_command(argv, deps.env, min(EXCLUSION_SECONDS, remaining))
    except (OSError, subprocess.SubprocessError):
        return "unknown", "exclusion check command could not be run"
    if isinstance(result[0], int):
        return _parse_exclusion_output(result[0], bytes(result[1]))
    return result[0], str(result[1])


def _record_excluded(
    verified: VerifiedCandidate,
    deps: _StepDeps,
    ledger: dict[str, EntryState],
) -> None:
    rec = verified.record
    prev = ledger.get(rec.record_id, EntryState())
    ledger[rec.record_id] = EntryState(
        tries=0, reported_stuck=False, reported_unclear=None, reported_excluded=True
    )
    if prev.reported_excluded:
        return
    _emit(
        deps.sink,
        deps.timer.now(),
        {
            "status": "excluded",
            "record_id": rec.record_id,
            "kind": rec.kind,
            "agent": rec.agent,
            "name": _visible_name(rec, verified.pane),
            "harness": rec.harness,
            "session_id": verified.session_id,
        },
    )


def _reverify_and_end(
    first: VerifiedCandidate,
    deps: _StepDeps,
    ledger: dict[str, EntryState],
    session_deadline: float,
) -> None:
    rec = first.record
    key = rec.record_id
    if ledger.get(key, EntryState()).reported_stuck:
        return
    excl_status, excl_reason = _check_excluded(first, deps, session_deadline)
    if excl_status == "excluded":
        _record_excluded(first, deps, ledger)
        return
    if excl_status == "unknown":
        _record_unclear(
            rec, excl_reason, deps, ledger, pane=first.pane, session_id=first.session_id
        )
        return
    verified = _reverify_candidate(first, deps, ledger, session_deadline)
    if verified is None:
        return
    result = send_normal_exit(
        verified,
        deps.env,
        session_deadline,
        deps.timer.monotonic,
        deps.timer.sleep,
    )
    if result[0] != "requested":
        _handle_non_requested_exit(result, verified, deps, ledger, session_deadline)
        return
    if _wait_for_exit(verified, deps, session_deadline):
        now = deps.timer.now()
        _persist_ended(verified, deps, now, session_deadline)
        ledger.pop(key, None)
        reopen = reopen_command(rec.harness, verified.session_id, rec.home)
        _emit(
            deps.sink,
            now,
            {
                "status": "ended",
                "record_id": rec.record_id,
                "kind": rec.kind,
                "agent": rec.agent,
                "name": _visible_name(rec, verified.pane),
                "harness": rec.harness,
                "session_id": verified.session_id,
                "reopen": reopen,
                "idle_hours": deps.settings.idle_hours,
            },
        )
        return
    _record_failed_try(verified, "session did not exit within the wait window", deps, ledger)


def _record_failed_try(
    verified: VerifiedCandidate,
    reason: str,
    deps: _StepDeps,
    ledger: dict[str, EntryState],
) -> None:
    rec = verified.record
    prev = ledger.get(rec.record_id, EntryState())
    tries = prev.tries + 1
    stuck = prev.reported_stuck
    now = deps.timer.now()
    if tries >= MAX_TRIES and not stuck:
        stuck = True
        status = "stuck"
    else:
        status = "still-open"
    _emit(
        deps.sink,
        now,
        {
            "status": status,
            "record_id": rec.record_id,
            "kind": rec.kind,
            "agent": rec.agent,
            "name": _visible_name(rec, verified.pane),
            "harness": rec.harness,
            "session_id": verified.session_id,
            "tries": tries,
            "reason": reason,
        },
    )
    ledger[rec.record_id] = EntryState(tries=tries, reported_stuck=stuck, reported_unclear=None)


def _record_unclear(  # noqa: PLR0913
    rec: AttachedRecord,
    reason: str,
    deps: _StepDeps,
    ledger: dict[str, EntryState],
    *,
    pane: ForkPane | None = None,
    session_id: str | None = None,
) -> None:
    prev = ledger.get(rec.record_id, EntryState())
    if prev.reported_unclear == reason:
        return
    ledger[rec.record_id] = EntryState(
        tries=prev.tries,
        reported_stuck=prev.reported_stuck,
        reported_unclear=reason,
    )
    _emit(
        deps.sink,
        deps.timer.now(),
        {
            "status": "unclear",
            "record_id": rec.record_id,
            "kind": rec.kind,
            "agent": rec.agent,
            "name": _visible_name(rec, pane),
            "harness": rec.harness,
            "session_id": session_id if session_id is not None else rec.session_id,
            "reason": reason,
        },
    )


def _process_candidate(
    rec: AttachedRecord,
    snapshot: Snapshot,
    deps: _StepDeps,
    ledger: dict[str, EntryState],
    session_deadline: float,
) -> None:
    assessment = assess_candidate(
        rec,
        deps.env,
        snapshot,
        deps.settings,
        deps.timer.now(),
        deadline=session_deadline,
        monotonic=deps.timer.monotonic,
    )
    if assessment.verdict == "protected":
        ledger.pop(rec.record_id, None)
        return
    if assessment.verdict == "unclear":
        if deps.apply:
            _record_unclear(
                rec,
                assessment.reason,
                deps,
                ledger,
                pane=assessment.pane,
                session_id=assessment.session_id,
            )
        else:
            _emit(
                deps.sink,
                deps.timer.now(),
                {
                    "status": "preview-unclear",
                    "record_id": rec.record_id,
                    "kind": rec.kind,
                    "agent": rec.agent,
                    "name": _visible_name(rec, assessment.pane),
                    "reason": assessment.reason,
                },
            )
        return
    if assessment.candidate is None:
        return
    if not deps.apply:
        _emit_preview(assessment.candidate, deps, session_deadline)
        return
    _reverify_and_end(assessment.candidate, deps, ledger, session_deadline)


def _emit_preview(candidate: VerifiedCandidate, deps: _StepDeps, session_deadline: float) -> None:
    rec = candidate.record
    visible = _visible_name(rec, candidate.pane)
    excl_status, excl_reason = _check_excluded(candidate, deps, session_deadline)
    if excl_status == "excluded":
        _emit(
            deps.sink,
            deps.timer.now(),
            {
                "status": "preview-excluded",
                "record_id": rec.record_id,
                "kind": rec.kind,
                "agent": rec.agent,
                "name": visible,
                "harness": rec.harness,
                "session_id": candidate.session_id,
            },
        )
        return
    if excl_status == "unknown":
        _emit(
            deps.sink,
            deps.timer.now(),
            {
                "status": "preview-unclear",
                "record_id": rec.record_id,
                "kind": rec.kind,
                "agent": rec.agent,
                "name": visible,
                "reason": excl_reason,
            },
        )
        return
    reopen = reopen_command(rec.harness, candidate.session_id, rec.home)
    _emit(
        deps.sink,
        deps.timer.now(),
        {
            "status": "preview",
            "record_id": rec.record_id,
            "kind": rec.kind,
            "agent": rec.agent,
            "name": visible,
            "harness": rec.harness,
            "session_id": candidate.session_id,
            "reopen": reopen,
        },
    )


def _collect_snapshot(deps: _StepDeps, step_deadline: float) -> Snapshot | None:
    try:
        table = deps.processes_loader()
        if os.getpid() not in table:
            raise ValueError("incomplete process snapshot")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _emit(
            deps.sink,
            deps.timer.now(),
            {"status": "skipped", "reason": f"processes unavailable: {printable(exc)}"},
        )
        return None
    reported, rep_problems, usable = deps.reporter_factory(step_deadline)()
    if not usable or rep_problems:
        _emit(
            deps.sink,
            deps.timer.now(),
            {"status": "skipped", "reason": "hooklinesinker report incomplete"},
        )
        return None
    try:
        bindings = deps.bindings_loader()
    except (OSError, ValueError, sqlite3.Error) as exc:
        _emit(
            deps.sink,
            deps.timer.now(),
            {"status": "skipped", "reason": f"bindings unavailable: {printable(exc)}"},
        )
        return None
    return Snapshot(table, reported, bindings)


def _budgeted_reporter(
    env: Mapping[str, str], deadline: float, monotonic: Callable[[], float]
) -> side_records.Reporter:
    def ask() -> tuple[side_records.Reported, list[str], bool]:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return {}, ["hooklinesinker timed out"], False
        timeout = min(REPORTER_SECONDS, max(0.5, remaining))
        return terminal.reporter_answer(
            lambda argv: terminal.command(argv, timeout=timeout, env=env)
        )

    return ask


def _execute_tick(deps: _StepDeps, ledger: dict[str, EntryState], step_deadline: float) -> None:
    snapshot = _collect_snapshot(deps, step_deadline)
    if snapshot is None:
        return
    candidates, had_errors = _open_candidates(
        deps.clock, deps.env, snapshot, step_deadline, deps.timer.monotonic
    )
    if deps.apply and not had_errors:
        active_ids = {item.record_id for item in candidates}
        for stale in [key for key in ledger if key not in active_ids]:
            ledger.pop(stale, None)
    if not candidates:
        return
    _run_candidates(candidates, snapshot, deps, ledger, step_deadline)


def tick_attached_idle(  # noqa: PLR0913
    config_dir: Path,
    clock: Path,
    env: Mapping[str, str],
    *,
    apply: bool,
    sink: Sink,
    timer: Clock = Clock(),
    reporter: side_records.Reporter | None = None,
    bindings_loader: Callable[[], Mapping[str, Binding]] | None = None,
    processes_loader: Callable[[], Mapping[int, Process]] = processes,
    step_budget: float = STEP_BUDGET,
) -> None:
    settings = load_settings(config_dir / CONFIG)
    if settings is None or not _any_attached_files(clock):
        return
    step_deadline = timer.monotonic() + step_budget
    rep_factory: Callable[[float], side_records.Reporter] = (
        (lambda _deadline: reporter)
        if reporter is not None
        else (lambda deadline: _budgeted_reporter(env, deadline, timer.monotonic))
    )
    bind_load = bindings_loader if bindings_loader is not None else lambda: _load_bindings_safe(env)
    deps = _StepDeps(
        clock, env, settings, timer, rep_factory, bind_load, processes_loader, sink, apply
    )

    if not apply:
        _execute_tick(deps, {}, step_deadline)
        return

    ledger_path = clock / LEDGER
    try:
        with _ledger_lock(clock, wait=0.0):
            try:
                ledger = load_ledger(ledger_path)
            except READ_ERRORS as exc:
                _emit(sink, timer.now(), {"status": "ledger-unreadable", "reason": printable(exc)})
                return
            try:
                _execute_tick(deps, ledger, step_deadline)
            finally:
                save_ledger(ledger_path, ledger)
    except BlockingIOError:
        _emit(sink, timer.now(), {"status": "busy-lock"})


def _any_attached_files(clock: Path) -> bool:
    return any(
        os.path.lexists(folder)
        for folder in (
            attached_records.attached_directory(clock),
            clock / side_records.SIDE_DIRECTORY,
            clock / fork_start.DIRECTORY,
        )
    )


def _run_candidates(
    candidates: Sequence[AttachedRecord],
    snapshot: Snapshot,
    deps: _StepDeps,
    ledger: dict[str, EntryState],
    step_deadline: float,
) -> None:
    for rec in candidates:
        remaining = step_deadline - deps.timer.monotonic()
        if remaining <= 0:
            _emit(deps.sink, deps.timer.now(), {"status": "budget-exhausted"})
            return
        session_deadline = deps.timer.monotonic() + min(PER_SESSION_BUDGET, remaining)
        try:
            _process_candidate(rec, snapshot, deps, ledger, session_deadline)
        except Exception as exc:  # noqa: BLE001
            if deps.apply:
                _record_unclear(rec, f"check failed: {printable(exc)}", deps, ledger)
            else:
                _emit(
                    deps.sink,
                    deps.timer.now(),
                    {
                        "status": "preview-error",
                        "record_id": rec.record_id,
                        "name": rec.name,
                        "error": printable(exc),
                    },
                )


def _format_status(status: str, subject: str, body: Mapping[str, object]) -> str | None:
    line: str | None = None
    if status == "ended":
        reopen = body.get("reopen")
        hours = body.get("idle_hours")
        if isinstance(reopen, str) and type(hours) is int and hours >= 1:
            line = (
                f"Ended idle {subject} after {hours}h without a message. "
                f"Reopen: {printable(reopen)}"
            )
    elif status == "stuck":
        tries = body.get("tries")
        reason = body.get("reason")
        if type(tries) is int and tries >= 1 and isinstance(reason, str):
            line = (
                f"Could not end idle {subject} after {tries} tries "
                f"({printable(reason)}); left running."
            )
    elif status == "unclear":
        reason = body.get("reason")
        if isinstance(reason, str):
            line = f"Left {subject} alone: {printable(reason)}."
    return line


def format_event_line(body: Mapping[str, object]) -> str | None:
    status = body.get("status")
    if status == "ledger-unreadable":
        reason = body.get("reason")
        if isinstance(reason, str):
            return f"Idle side-session state file is unreadable ({printable(reason)}); no sessions ended."
        return None
    kind = body.get("kind")
    agent = body.get("agent")
    name = body.get("name")
    if (
        not isinstance(status, str)
        or kind not in ("side", "fork")
        or not isinstance(agent, str)
        or not isinstance(name, str)
    ):
        return None
    label = "side session" if kind == "side" else "fork"
    sid = body.get("session_id")
    sid_text = f" ({printable(sid)})" if isinstance(sid, str) and valid_session_id(sid) else ""
    subject = f"{label} {printable(name)} of {printable(agent)}{sid_text}"
    return _format_status(status, subject, body)


def digest_notices(
    store: Path, since: int, until: int, seen: Sequence[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    after = int(seen[0]) if len(seen) == 1 and re.fullmatch(r"[0-9]{1,18}", seen[0]) else 0
    try:
        try:
            store.stat()
        except FileNotFoundError:
            return (), tuple(seen)
        page = named_since(store, ATTACHED_IDLE, since, after=after, until=until)
    except STORE_ERRORS:
        return ("Idle side-session history unavailable.",), tuple(seen)
    notices: list[str] = ["Idle side-session history is incomplete."] if page.problems else []
    for row in page.records:
        line = format_event_line(row.entry.body)
        if line is not None:
            notices.append(line)
    return tuple(notices), (str(page.last),) if page.last else ()
