import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from slimemold.adapters.antigravity.antigravity_origin import publish_record
from slimemold.config.launcher_file import (
    CALLER_VARIABLES,
    TERMINAL_VARIABLES,
    LauncherFile,
    read_launcher_file,
)
from slimemold.config.service_policy import service_home
from slimemold.config.sync import load_settings
from slimemold.runtime import callboard_routes
from slimemold.runtime.files import acquire_lock, read_file, replace_file
from slimemold.runtime.launch_records import check_directory, clock_directory, state_home
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import ancestors, processes
from slimemold.runtime.session_dirs import (
    claude_project_folder,
)
from slimemold.runtime.session_dirs import (
    pi_project_folder as _pi_project_folder,
)
from slimemold.scheduler.clock_io import child_environment
from slimemold.sessions import attached_records, launch
from slimemold.sessions.fork_pane import (
    ForkRecord,
    PaneStart,
    allowed,
    pane_environment,
    read_record,
)
from slimemold.sessions.launcher import (
    CodexFork,
    StartHeld,
    check_start,
    codex_fork_arguments,
    fork_arguments,
    fork_ready_path,
    pi_fork_arguments,
    runtime_python,
)
from slimemold.sessions.private_terminal import (
    NO_SERVER,
    TerminalClient,
    binary,
    socket_id,
    tmux_client,
)
from slimemold.spores.attempt_origin import unique_fields

DIRECTORY = "fork-starts"
COUNTERS_FILE = "counters.json"
COUNTERS_BYTES = 1024 * 1024
SYNC_CONFIG = ".config/slimemold/config.toml"
RECEIPT_BYTES = 1024 * 1024
NOTICE_BYTES = 256 * 1024
READY_BYTES = 32
READY_PID = re.compile(rb"[1-9][0-9]{0,9}\n")
ORIGINAL_CHARS = 100
AGENT_CAP = 24
LOCK_SECONDS = 30.0
TMUX_SECONDS = 15.0
START_SECONDS = 30.0
PROCESS_SECONDS = 10.0
SETTLE_SECONDS = 3.0
POLL = 0.2
# Claude runs an unknown level at its default and says nothing.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
PI_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
CODEX_MODELS_CACHE_BYTES = 8 * 1024 * 1024
MARK = "@slimemold_fork"
PANES = f"#{{pane_id}} #{{pane_dead}} #{{pane_pid}} #{{{MARK}}} #{{session_name}}"
PANE_LINE = re.compile(r"(%[0-9]+) ([01]) ([0-9]*) ([0-9a-f]{32}):([1-9][0-9]*) (.+)")
MODEL = re.compile(r"claude-[A-Za-z0-9._-]+(\[1m\])?")
PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:/-]{0,255}")
SELECTOR_ID = re.compile(r"[A-Za-z0-9@][A-Za-z0-9_.@:/-]{0,255}")
CODEX_SESSION_FILE = re.compile(
    r"(\d{4})/(\d{2})/(\d{2})/rollout-(\d{4})-(\d{2})-(\d{2})T\d{2}-\d{2}-\d{2}-"
    r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl"
)
PI_SESSION_FILE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}[.-]\d{3}Z_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.jsonl"
)
RECEIPT_FIELDS = (
    "version",
    "operation_id",
    "harness",
    "session_id",
    "destination_home",
    "cwd",
    "native_path",
    "destination_provider",
    "destination_model",
    "omitted_setup",
    "hidden_context",
)
RECORD_ERRORS = (OSError, ValueError, RecursionError)
LAUNCHER_ERRORS = (OSError, ValueError, subprocess.SubprocessError)

NOTICE = """\
You are a fork: a copy of the session "{original}", made from its history. The two of you have been \
separate since the copy was made. Where this notice and any other instruction disagree, this \
notice counts.

- Your name towards other agents is "{name}". Use that name if you join or message other agents, \
and never join, answer or send as {original}.
- You are not {original}. The copied history names the handle that {original} uses towards other \
agents and people. Never join, answer or send as that handle.
- {original} is still doing its own work. Do not carry that work on here unless you are asked to.
- {original} does not hear what is said here. Write down what is decided where {original} will find \
it, such as its task list or a file it reads, and say where you wrote it.
"""
MESSAGE = (
    'You are fork "{name}" of "{original}", not {original} itself. Your name towards other agents '
    'is "{name}"; never join, answer or send as {original}\'s handle. {original} does not hear '
    "what is said here, so write down what is decided where it will find it. Reply with one short "
    "line and wait for the next message."
)


class Refused(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


@dataclass(frozen=True)
class Receipt:
    operation: str
    session: str
    home: Path
    cwd: Path
    model: str
    digest: str
    harness: str = "claude-code"
    provider: str = "anthropic"
    native_path: Path = Path()


@dataclass(frozen=True)
class HarnessSpec:
    receipt_harness: str
    launcher_harness: str
    label: str
    home_variable: str
    process_name: str
    efforts: tuple[str, ...]
    needs_ready: bool
    valid_provider: Callable[[str], bool]
    valid_model: Callable[[str], bool]
    valid_native: Callable[[Path, Path, str, Path], bool]
    arguments: Callable[[Receipt, str, Path, str, str], tuple[str, ...]]


@dataclass(frozen=True)
class Options:
    original: str
    effort: str
    notice: str
    config: Path
    socket: Path
    message: str
    reserved: Collection[str] = ()
    name: str | None = None


@dataclass(frozen=True)
class LiveFork:
    name: str
    harness: str
    record: ForkRecord
    pane: "ForkPane"
    agent: str | None = None


@dataclass(frozen=True)
class ForkPane:
    pane: str
    root: int
    session: str
    dead: bool = False


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    fork = commands.add_parser("fork", help="start a session that was forked from another one")
    actions = fork.add_subparsers(dest="fork_action", required=True)
    start_help = (
        "start the forked Claude, Codex or Pi session of the receipt on standard input in a tmux "
        "pane"
    )
    start = actions.add_parser("start", help=start_help, description=start_help)
    start.add_argument("--original", required=True, help="name of the session that was forked")
    start.add_argument(
        "--effort",
        required=True,
        help=(
            f"effort level for the fork (Claude: {', '.join(EFFORTS)}; "
            f"Codex: {', '.join(CODEX_EFFORTS)}; Pi: {', '.join(PI_EFFORTS)})"
        ),
    )
    start.add_argument(
        "--notice-file",
        type=Path,
        help="text to put before the notice, such as the original's role",
    )
    start.add_argument(
        "--socket", type=Path, help="socket of a running tmux server (default: the caller's)"
    )
    start.add_argument(
        "--config",
        type=Path,
        help=f"launcher file (default: launcher_file in the sync config, else ~/{launch.CONFIG})",
    )


def canonical(value: object) -> Path:
    path = Path(value) if isinstance(value, str) else None
    if path is None or not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("expected an absolute path without links")
    return path


project_folder = claude_project_folder
pi_project_folder = _pi_project_folder


def _claude_native_matches(home: Path, cwd: Path, session: str, native: Path) -> bool:
    return native == home / "projects" / project_folder(cwd) / f"{session}.jsonl"


def _pi_native_matches(home: Path, cwd: Path, session: str, native: Path) -> bool:
    return (
        native.parent == home / "sessions" / pi_project_folder(cwd)
        and PI_SESSION_FILE.fullmatch(native.name) is not None
        and native.name.endswith(f"_{session}.jsonl")
    )


def _codex_native_matches(home: Path, cwd: Path, session: str, native: Path) -> bool:
    try:
        relative = native.relative_to(home / "sessions").as_posix()
    except ValueError:
        return False
    matched = CODEX_SESSION_FILE.fullmatch(relative)
    return (
        matched is not None
        and matched.group(1, 2, 3) == matched.group(4, 5, 6)
        and matched.group(7) == session
    )


def _cached_codex_migration(path: Path, model: str) -> str | None:
    try:
        raw = read_file(path, CODEX_MODELS_CACHE_BYTES, follow=False)
        if raw is None:
            return None
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(models := data.get("models"), list):
        return None
    for item in models:
        if not isinstance(item, dict) or item.get("slug") != model:
            continue
        upgrade = item.get("upgrade")
        if (
            isinstance(upgrade, dict)
            and isinstance(target := upgrade.get("model"), str)
            and target.strip()
            and target.isprintable()
            and not target.startswith("-")
        ):
            return target
        return None
    return None


def codex_migration_target(home: Path, model: str) -> str | None:
    return _cached_codex_migration(home / "models_cache.json", model)


def _claude_args(
    receipt: Receipt, effort: str, notice: Path, message: str, name: str
) -> tuple[str, ...]:
    return fork_arguments(receipt.session, receipt.model, effort, notice, message, name=name)


def _codex_args(
    receipt: Receipt, effort: str, notice: Path, message: str, _name: str
) -> tuple[str, ...]:
    return codex_fork_arguments(
        CodexFork(
            session=receipt.session,
            provider=receipt.provider,
            model=receipt.model,
            effort=effort,
            cwd=receipt.cwd,
            notice=notice,
            message=message,
            migration_target=codex_migration_target(receipt.home, receipt.model),
        )
    )


def _pi_args(
    receipt: Receipt, effort: str, notice: Path, message: str, name: str
) -> tuple[str, ...]:
    return pi_fork_arguments(
        receipt.native_path, (receipt.provider, receipt.model), effort, notice, message, name=name
    )


HARNESSES: Mapping[str, HarnessSpec] = {
    "claude-code": HarnessSpec(
        receipt_harness="claude-code",
        launcher_harness="claude",
        label="Claude",
        home_variable="CLAUDE_CONFIG_DIR",
        process_name="claude",
        efforts=EFFORTS,
        needs_ready=False,
        valid_provider=lambda provider: provider == "anthropic",
        valid_model=lambda model: MODEL.fullmatch(model) is not None,
        valid_native=_claude_native_matches,
        arguments=_claude_args,
    ),
    "codex": HarnessSpec(
        receipt_harness="codex",
        launcher_harness="codex",
        label="Codex",
        home_variable="CODEX_HOME",
        process_name="codex",
        efforts=CODEX_EFFORTS,
        needs_ready=False,
        valid_provider=lambda provider: PROVIDER_ID.fullmatch(provider) is not None,
        valid_model=lambda model: SELECTOR_ID.fullmatch(model) is not None,
        valid_native=_codex_native_matches,
        arguments=_codex_args,
    ),
    "pi": HarnessSpec(
        receipt_harness="pi",
        launcher_harness="pi",
        label="Pi",
        home_variable="PI_CODING_AGENT_DIR",
        process_name="pi",
        efforts=PI_EFFORTS,
        needs_ready=True,
        valid_provider=lambda provider: PROVIDER_ID.fullmatch(provider) is not None,
        valid_model=lambda model: SELECTOR_ID.fullmatch(model) is not None,
        valid_native=_pi_native_matches,
        arguments=_pi_args,
    ),
}
LAUNCHER_HARNESSES: Mapping[str, HarnessSpec] = {
    spec.launcher_harness: spec for spec in HARNESSES.values()
}
HOME_HARNESSES: Mapping[str, str] = {
    spec.home_variable: spec.launcher_harness for spec in HARNESSES.values()
}


def _valid_omitted(items: list[object]) -> bool:
    return all(isinstance(item, str) for item in items)


def _valid_hidden(items: list[object]) -> bool:
    return all(
        isinstance(item, dict)
        and set(item) == {"kind", "count"}
        and isinstance(item["kind"], str)
        and type(item["count"]) is int
        and item["count"] >= 0
        for item in items
    )


def parse_receipt(raw: bytes) -> Receipt:
    data = json.loads(raw, object_pairs_hook=unique_fields)
    match data:
        case {
            "version": 1,
            "status": "created" | "already_created",
            "operation_id": str(operation),
            "harness": str(harness),
            "session_id": str(session),
            "destination_provider": str(provider),
            "destination_model": str(model),
            "omitted_setup": list(omitted),
            "hidden_context": list(hidden),
        } if (
            type(data["version"]) is int
            and harness in HARNESSES
            and re.fullmatch(r"[0-9a-f]{32}", operation)
            and str(UUID(session)) == session
            and _valid_omitted(omitted)
            and _valid_hidden(hidden)
        ):
            spec = HARNESSES[harness]
            if not (spec.valid_provider(provider) and spec.valid_model(model)):
                raise ValueError("not a complete receipt")
            home, cwd, native = (
                canonical(data[key]) for key in ("destination_home", "cwd", "native_path")
            )
        case _:
            raise ValueError("not a complete receipt")
    if not (
        home.is_dir()
        and cwd.is_dir()
        and native.is_file()
        and spec.valid_native(home, cwd, session, native)
    ):
        raise ValueError("the receipt's paths do not match")
    # Ringleader reports the same fork as `already_created` when it is asked again.
    bound = json.dumps({key: data[key] for key in RECEIPT_FIELDS}, sort_keys=True)
    digest = hashlib.sha256(bound.encode()).hexdigest()
    return Receipt(operation, session, home, cwd, model, digest, harness, provider, native)


def read_receipt(stream: BinaryIO) -> Receipt:
    try:
        raw = stream.read(RECEIPT_BYTES + 1)
        if len(raw) > RECEIPT_BYTES:
            raise ValueError("the receipt is too large")
        return parse_receipt(raw)
    except (*RECORD_ERRORS, KeyError):
        raise Refused(
            "invalid_receipt",
            "expected a complete version 1 receipt of a forked Claude, Codex or Pi session whose "
            "folders and session file exist and belong together",
        ) from None


def check_effort(receipt: Receipt, options: Options) -> None:
    spec = HARNESSES[receipt.harness]
    if options.effort not in spec.efforts:
        allowed_levels = ", ".join(spec.efforts)
        if receipt.harness == "codex" and options.effort == "persistent":
            raise Refused(
                "invalid_request",
                "--effort: persistent is not allowed for a Codex fork because it lets the fork "
                f"work on by itself; expected one of {allowed_levels} for {spec.label}",
                2,
            )
        raise Refused(
            "invalid_request",
            f"--effort: expected one of {allowed_levels} for {spec.label}",
            2,
        )


def read_options(args: argparse.Namespace, env: Mapping[str, str], account: Path) -> Options:
    original = args.original.strip()
    if not (original and original.isprintable() and len(original) <= ORIGINAL_CHARS):
        raise Refused("invalid_request", "--original: expected one short printable line", 2)
    standing = standing_text(args.notice_file).rstrip() if args.notice_file is not None else ""
    config = args.config or launcher_path(account)
    if not config.is_absolute():
        raise Refused("invalid_request", "--config: expected an absolute path", 2)
    inherited = env.get("TMUX", "").rsplit(",", 2)[0]
    socket = args.socket or (Path(inherited) if inherited else None)
    if socket is None or not socket.is_absolute():
        raise Refused(
            "invalid_request",
            "run this inside tmux, or name the absolute socket of a running tmux server with "
            "--socket",
            2,
        )
    return Options(original, args.effort, standing, config, socket.resolve(), "")


def launcher_path(account: Path) -> Path:
    config = account / SYNC_CONFIG
    try:
        named = load_settings(config, account_home=account).launcher_file
    except FileNotFoundError:
        named = None
    except (OSError, ValueError) as error:
        raise Refused(
            "launcher_unusable", f"the sync config {config} cannot be read: {error}"
        ) from None
    return named or account / launch.CONFIG


def launcher_file(path: Path, account: Path, kind: str = "fork") -> LauncherFile:
    try:
        return read_launcher_file(path, account)
    except FileNotFoundError:
        reason = (
            f"there is no launcher file at {path}; name yours as launcher_file in ~/{SYNC_CONFIG}"
        )
    except LAUNCHER_ERRORS as error:
        raise unusable_launcher(error, kind) from None
    raise Refused("launcher_unusable", reason)


def standing_text(path: Path) -> str:
    try:
        raw = read_file(path, NOTICE_BYTES, follow=True)
        text = raw.decode("utf-8") if raw is not None else ""
    except (OSError, ValueError):
        text = ""
    if not text.strip() or "\0" in text:
        raise Refused(
            "invalid_request", "--notice-file: expected a UTF-8 text file of at most 256 KiB", 2
        )
    return text


@dataclass(frozen=True)
class Server:
    socket: Path
    file: tuple[int, int]
    identity: str
    client: TerminalClient

    def ask(self, *command: str) -> str:
        if socket_id(self.socket) != self.file:
            raise ValueError("the tmux socket changed")
        done = self.client(self.socket, command, time.monotonic() + TMUX_SECONDS)
        if done.returncode or socket_id(self.socket) != self.file:
            raise ValueError("tmux did not answer")
        return done.stdout.decode()

    def marked_panes(self, mark: str) -> list[ForkPane]:
        lines = map(PANE_LINE.fullmatch, self.ask("list-panes", "-a", "-F", PANES).splitlines())
        found = {
            line[1]: ForkPane(line[1], int(line[5]), line[6], dead=line[2] == "1")
            for line in lines
            # Some versions of tmux give a dead pane no PID.
            if line and line[4] == mark and line[3] in (line[5], "" if line[2] == "1" else line[5])
        }
        return list(found.values())

    def fork_panes(self, mark: str) -> list[ForkPane]:
        return [pane for pane in self.marked_panes(mark) if not pane.dead]


def with_tmux(env: Mapping[str, str], config: Path, kind: str = "fork") -> Mapping[str, str]:
    path = env.get("PATH", os.defpath)
    if shutil.which("tmux", path=path):
        return env
    file = launcher_file(config, service_home(), kind)
    search = os.pathsep.join((path, *map(str, (*file.path_first, *file.path_last))))
    if shutil.which("tmux", path=search) is None:
        raise Refused(
            "tmux_unavailable",
            "tmux is neither on your PATH nor in a directory the launcher file names",
        )
    return {**env, "PATH": search}


def unusable_launcher(error: Exception, kind: str = "fork") -> Refused:
    return Refused("launcher_unusable", f"the launcher cannot start this {kind}: {error}")


def fork_client(env: Mapping[str, str]) -> TerminalClient:
    # tmux gives a new pane its client's PATH, even with -E.
    kept = {name: value for name, value in child_environment(env).items() if name != "PATH"}
    return tmux_client(binary("tmux", env), Path("/"), kept)


def running_server(socket: Path, env: Mapping[str, str]) -> Server | None:
    file = socket_id(socket)
    if file is None:
        return None
    client = fork_client(env)
    asked = ("display-message", "-p", "#{pid} #{start_time}")
    done = client(socket, asked, time.monotonic() + TMUX_SECONDS)
    if done.returncode and done.stderr.startswith(NO_SERVER):
        return None
    if done.returncode or re.fullmatch(rb"[1-9][0-9]* [1-9][0-9]*\n", done.stdout) is None:
        raise ValueError("tmux did not identify itself")
    return Server(socket, file, done.stdout.decode().strip(), client)


@contextmanager
def file_lock(path: Path, wait: float) -> Iterator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        acquire_lock(fd, wait)
        yield
    finally:
        os.close(fd)


def start_lock(directory: Path) -> AbstractContextManager[None]:
    return file_lock(directory / "lock", LOCK_SECONDS)


def private_directory(
    account: Path, name: str = DIRECTORY, *, state_root: Path | None = None
) -> Path:
    try:
        base = account / ".local/state" if state_root is None else state_root
        directory = clock_directory(base) / name
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        check_directory(directory)
    except (OSError, ValueError):
        raise Refused(
            "state_unusable", f"cannot use a private {name} folder in the clock's state"
        ) from None
    return directory


def record_path(directory: Path, receipt: Receipt) -> Path:
    return directory / f"{receipt.operation}.{receipt.session}.json"


def started_before(directory: Path, receipt: Receipt) -> bool:
    path = record_path(directory, receipt)
    known = {
        name
        for name in os.listdir(directory)
        if name.endswith(f".{receipt.session}.json")
        or (name.startswith(f"{receipt.operation}.") and name.endswith(".json"))
    }
    if known - {path.name}:
        raise changed_receipt()
    return bool(known)


def known_record(path: Path) -> ForkRecord:
    record = read_record(path)
    if record is None:
        raise ValueError("the fork's record is gone")
    return record


def changed_receipt() -> Refused:
    return Refused(
        "receipt_changed",
        "this operation or this session was started with another receipt; nothing was started",
    )


def same_server(record: ForkRecord, receipt: Receipt, server: Server | None) -> Server:
    if record.receipt != receipt.digest:
        raise changed_receipt()
    if server is None or (record.socket, record.socket_file, record.server) != (
        str(server.socket),
        server.file,
        server.identity,
    ):
        raise Refused(
            "other_server",
            f"the tmux server this fork was started on, at {record.socket}, has ended or is not "
            "the one asked now; nothing was started",
        )
    return server


def gone() -> Refused:
    return Refused(
        "fork_gone",
        "this fork was started before, and its pane has ended or never opened; a fork cannot be "
        "reopened, so make a new one",
    )


def only_pane(server: Server, record: ForkRecord, missing: Refused) -> ForkPane:
    panes = server.fork_panes(record.mark)
    if not panes:
        raise missing
    if len(panes) > 1:
        raise ValueError("more than one pane carries the fork's mark")
    return panes[0]


def global_environment(server: Server) -> dict[str, str]:
    lines = server.ask("show-environment", "-g").splitlines()
    return {name: value for name, sep, value in (line.partition("=") for line in lines) if sep}


def held(error: StartHeld, kind: str = "fork") -> Refused:
    if error.decision == "paused":
        reason = f"the clock is paused, and no {kind} starts while it is ({error.reason})"
        return Refused("paused", reason, error.exit_code)
    return Refused("start_unavailable", f"no {kind} can start: {error.reason}", error.exit_code)


@dataclass(frozen=True)
class Ready:
    python: Path
    names: tuple[str, ...]
    path: str


def ready(
    config: Path, server: Server, home: Path, harness: str = "claude", *, kind: str = "fork"
) -> Ready:
    spec = LAUNCHER_HARNESSES[harness]
    account = service_home()
    prefix = Path(sys.prefix).resolve()
    try:
        python = runtime_python(prefix, Path(__file__), isolated=True)
        check_start(python, account)
    except StartHeld as error:
        raise held(error, kind) from None
    file = launcher_file(config, account, kind)
    try:
        started = launch.Launch(python, account, config, file, spec.launcher_harness)
        profile = started.profile
        secret_names = (*profile.required_secrets, *profile.optional_secrets)
        wanted = (
            *("HOME", "PATH", *CALLER_VARIABLES, *TERMINAL_VARIABLES, *file.passed),
            *(() if file.injector else secret_names),
        )
        names = tuple(name for name in wanted if allowed(name, wanted))
        env = pane_environment(global_environment(server), names, str(home), spec.home_variable)
        launch.harness_home(started, env)
        path = launch.process_environment(started, env)["PATH"]
        launch.require_programs(spec.launcher_harness, path)
        if file.injector is None:
            launch.secrets(started, spec.launcher_harness, env)
    except LAUNCHER_ERRORS as error:
        raise unusable_launcher(error, kind) from None
    return Ready(python, names, path)


def _notice_for(options: Options, name: str) -> str:
    if options.name is not None or options.message:
        return options.notice
    body = NOTICE.format(original=options.original, name=name)
    return f"{options.notice}\n\n{body}" if options.notice else body


def _message_for(options: Options, name: str) -> str:
    if options.name is not None or options.message:
        return options.message
    return MESSAGE.format(original=options.original, name=name)


def plan_pane(
    receipt: Receipt, options: Options, server: Server, notice: Path, name: str
) -> PaneStart:
    spec = HARNESSES[receipt.harness]
    checked = ready(options.config, server, receipt.home, spec.launcher_harness)
    arguments = spec.arguments(receipt, options.effort, notice, _message_for(options, name), name)
    module = ("-I", "-m", "slimemold.launch", "--config", str(options.config))
    command = (str(checked.python), *module, spec.launcher_harness, *arguments)
    return PaneStart(
        str(receipt.home), str(receipt.cwd), command, checked.names, spec.home_variable
    )


def no_server(socket: Path) -> Refused:
    return Refused("tmux_unavailable", f"no tmux server runs at {socket}")


def launch_path(
    config: Path, socket: Path, home: Path, env: Mapping[str, str], harness: str = "claude"
) -> str:
    try:
        server = running_server(socket, env)
        if server is None:
            raise no_server(socket)
        return ready(config, server, home, harness).path
    except (*RECORD_ERRORS, subprocess.SubprocessError):
        raise Refused("tmux_unavailable", f"tmux at {socket} could not be used") from None


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def agent_counter_key(agent: str) -> str:
    return slug(agent)[:AGENT_CAP].rstrip("-") or "session"


def callboard_names(env: Mapping[str, str] | None, *, require: bool) -> frozenset[str]:
    if env is None:
        return frozenset()
    try:
        handles = callboard_routes.known_handles(env)
    except (OSError, ValueError) as exc:
        if require:
            raise Refused(
                "state_unusable",
                "cannot choose a new name without a counter because Callboard's store could not "
                f"be read: {exc}",
            ) from None
        return frozenset()
    return handles or frozenset()


def read_counters(directory: Path, kind: str) -> dict[str, int]:
    path = directory / COUNTERS_FILE
    try:
        raw = read_file(path, COUNTERS_BYTES, private=True)
    except RECORD_ERRORS as exc:
        raise Refused(
            "state_unusable", f"the {kind} counter file {path} is damaged: {exc}"
        ) from None
    if raw is None:
        return {}
    try:
        data = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise Refused(
            "state_unusable", f"the {kind} counter file {path} is damaged: expected valid JSON"
        ) from None
    if (
        not isinstance(data, dict)
        or set(data) != {"schema_version", "counters"}
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or not isinstance(entries := data["counters"], dict)
        or not all(
            isinstance(key, str) and bool(key) and type(val) is int and val >= 1
            for key, val in entries.items()
        )
    ):
        raise Refused(
            "state_unusable",
            f"the {kind} counter file {path} is damaged: expected schema_version 1 with positive integer counters",
        )
    return dict(entries)


def write_counters(directory: Path, counters: Mapping[str, int], kind: str) -> None:
    path = directory / COUNTERS_FILE
    payload = json.dumps({"schema_version": 1, "counters": dict(counters)}, sort_keys=True)
    try:
        replace_file(path, payload, durable=True)
    except (OSError, ValueError):
        raise Refused("state_unusable", f"could not write the {kind} counter file {path}") from None


def session_name(original: str, number: int) -> str:
    if number < 1:
        raise ValueError("fork number must be positive")
    return f"{agent_counter_key(original)}-fork-{number}"


def _visible_fork_number(original: str, name: str) -> int | None:
    prefix = f"{agent_counter_key(original)}-fork-"
    if not name.startswith(prefix):
        return None
    rest = name.removeprefix(prefix)
    return int(rest) if re.fullmatch(r"[1-9][0-9]*", rest) else None


def fork_name_from_record(record: ForkRecord) -> str | None:
    cmd = record.pane.command
    if not cmd:
        return None
    for i, arg in enumerate(cmd):
        if arg == "--":
            break
        if arg == "--name" and i + 1 < len(cmd):
            return cmd[i + 1]
    matched = re.search(r'You are fork "([a-z0-9-]+)" of ', cmd[-1])
    return matched.group(1) if matched else None


def _fork_name_from_record(record: ForkRecord) -> str | None:
    return fork_name_from_record(record)


def _recorded_fork_names(directory: Path) -> set[str]:
    names: set[str] = set()
    for path in directory.glob("*.json"):
        if path.name == COUNTERS_FILE:
            continue
        try:
            record = read_record(path)
        except RECORD_ERRORS:
            continue
        if record is not None and (found := _fork_name_from_record(record)):
            names.add(found)
    return names


def choose_fork_name(
    directory: Path,
    server: Server,
    original: str,
    reserved: Collection[str] = (),
    env: Mapping[str, str] | None = None,
) -> str:
    counters = read_counters(directory, "fork")
    tmux_names = set(server.ask("list-sessions", "-F", "#{session_name}").splitlines())
    key = agent_counter_key(original)
    cb_names = callboard_names(env, require=key not in counters)
    blocked = tmux_names | _recorded_fork_names(directory) | set(reserved) | cb_names
    if key in counters:
        current = counters[key]
    else:
        visible = [
            num for seen in blocked if (num := _visible_fork_number(original, seen)) is not None
        ]
        current = max(visible, default=0)
    number = current + 1
    for _ in range(1024):
        candidate = session_name(original, number)
        if candidate not in blocked:
            counters[key] = number
            write_counters(directory, counters, "fork")
            return candidate
        number += 1
    raise Refused("state_unusable", "could not pick an unused fork name")


def open_pane(server: Server, name: str, mark: str, record: Path) -> None:
    pane = (str(Path(sys.prefix).resolve() / "bin/python"), "-I", "-m", "slimemold.fork_pane")
    target = ("-p", "-t", f"={name}:")
    server.ask(
        *("new-session", "-d", "-E", "-s", name, "-x", "200", "-y", "50", "--", *pane, str(record)),
        *(";", "set-option", "-F", *target, MARK, f"{mark}:#{{pane_pid}}"),
        *(";", "set-option", *target, "remain-on-exit", "failed"),
    )


def notice_path(directory: Path, receipt: Receipt) -> Path:
    return directory / f"{receipt.operation}.notice.md"


def write_json_record(directory: Path, filename: str, fields: Mapping[str, object]) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        publish_record(fd, filename, fields)
    finally:
        os.close(fd)


def recorded_marker_path(directory: Path, receipt: Receipt) -> Path:
    return record_path(directory, receipt).with_suffix(".recorded")


def write_record(
    directory: Path, receipt: Receipt, options: Options, server: Server, name: str
) -> ForkRecord:
    notice = notice_path(directory, receipt)
    mark = secrets.token_hex(16)
    spec = HARNESSES[receipt.harness]
    attached_path = attached_records.record_path(directory.parent, receipt.operation)
    marker = recorded_marker_path(directory, receipt)
    attached = attached_records.AttachedRecord(
        record_id=receipt.operation,
        kind="fork",
        agent=options.original,
        name=name,
        harness=spec.launcher_harness,
        session_id=receipt.session,
        home=str(receipt.home),
        started_at=max(1, int(time.time())),
        pane=attached_records.make_pane_proof(
            str(server.socket), server.file, server.identity, mark
        ),
        process=None,
        ended_at=None,
    )
    record = ForkRecord(
        receipt.digest,
        str(server.socket),
        server.file,
        server.identity,
        mark,
        plan_pane(receipt, options, server, notice, name),
    )
    try:
        replace_file(notice, _notice_for(options, name), durable=True)
        attached_records.write_record(directory.parent, attached)
        replace_file(marker, "1\n", durable=True)
        write_json_record(directory, record_path(directory, receipt).name, record.fields())
    except (OSError, ValueError):
        attached_records.remove_record(attached_path)
        marker.unlink(missing_ok=True)
        raise Refused("state_unusable", "could not write the fork's record") from None
    return record


def failed_start(kind: str = "fork") -> Refused:
    if kind == "fork":
        message = (
            "the fork ended while it was starting; if its tmux session is still there, it shows "
            "why. This fork cannot be started again, so make a new one"
        )
    else:
        message = f"the {kind} ended while it was starting; if its tmux session is still there, it shows why"
    return Refused("start_failed", message)


def harness_processes(
    root: int, name: str, *, timeout: float = PROCESS_SECONDS
) -> dict[tuple[int, datetime], timedelta]:
    table = processes(timeout=timeout)
    now = datetime.now(UTC)
    return {
        (pid, process.start): now - process.start
        for pid, process in table.items()
        if Path(process.executable).name == name and root in ancestors(pid, table)
    }


def _ready_pid(path: Path) -> int | None:
    try:
        raw = read_file(path, READY_BYTES, follow=False)
    except OSError:
        return None
    if raw is None or READY_PID.fullmatch(raw) is None:
        return None
    return int(raw)


@dataclass(frozen=True)
class RunningCheck:
    spec: HarnessSpec = HARNESSES["claude-code"]
    ready: Path | None = None
    kind: str = "fork"


def _settled_generation(
    found: Mapping[tuple[int, datetime], timedelta],
    seen: Collection[tuple[int, datetime]],
) -> Generation | None:
    stayed = [item for item in found if item in seen]
    chosen = stayed if len(stayed) == 1 else list(found) if len(found) == 1 else []
    if len(chosen) != 1:
        return None
    pid, started = chosen[0]
    return Generation(pid, int(started.timestamp()))


def await_harness(
    server: Server,
    record: ForkRecord,
    pane: ForkPane,
    sleep: Callable[[float], None],
    check: RunningCheck = RunningCheck(),
) -> Generation | None:
    since = time.monotonic()
    deadline = since + START_SECONDS
    seen: Collection[tuple[int, datetime]] = ()
    while True:
        wait = min(PROCESS_SECONDS, max(3.0, deadline - time.monotonic()))
        found = harness_processes(pane.root, check.spec.process_name, timeout=wait)
        if check.ready is not None:
            pid = _ready_pid(check.ready)
            found = {item: age for item, age in found.items() if item[0] == pid}
        only_pane(server, record, failed_start(check.kind))
        now = time.monotonic()
        stayed = any(item in found for item in seen)
        if any(age.total_seconds() >= START_SECONDS for age in found.values()):
            return _settled_generation(found, seen)
        if stayed and now - since >= SETTLE_SECONDS:
            return _settled_generation(found, seen)
        if not stayed:
            if now >= deadline:
                raise ValueError(f"{check.spec.label} did not stay in the {check.kind}'s pane")
            seen, since = found, now
        sleep(POLL)


def await_claude(
    server: Server, record: ForkRecord, pane: ForkPane, sleep: Callable[[float], None]
) -> Generation | None:
    return await_harness(server, record, pane, sleep)


def keep_no_longer(server: Server, pane: ForkPane) -> None:
    server.ask("set-option", "-p", "-t", pane.pane, "remain-on-exit", "off")


def reserve_fork_name(
    directory: Path,
    socket: Path,
    original: str,
    env: Mapping[str, str],
    reserved: Collection[str] = (),
) -> str:
    try:
        with start_lock(directory):
            server = running_server(socket, env)
            if server is None:
                raise no_server(socket)
            return choose_fork_name(directory, server, original, reserved, env)
    except BlockingIOError:
        raise Refused("busy", "another fork is being started; try again") from None
    except (*RECORD_ERRORS, subprocess.SubprocessError):
        raise Refused("tmux_unavailable", f"tmux at {socket} could not be used") from None


def placed(
    directory: Path, receipt: Receipt, options: Options, env: Mapping[str, str]
) -> tuple[str, Server, ForkRecord, ForkPane]:
    path = record_path(directory, receipt)
    known = started_before(directory, receipt)
    server = running_server(options.socket, env)
    if known:
        record = known_record(path)
        server = same_server(record, receipt, server)
        return "already_running", server, record, only_pane(server, record, gone())
    if server is None:
        raise no_server(options.socket)
    name = (
        options.name
        if options.name is not None
        else choose_fork_name(directory, server, options.original, options.reserved, env)
    )
    record = write_record(directory, receipt, options, server, name)
    open_pane(server, name, record.mark, path)
    return "started", server, record, only_pane(server, record, failed_start())


def _fork_source_agent(path: Path) -> str | None:
    try:
        raw = read_file(path.with_suffix(".source"), 1024 * 1024, private=True)
        if raw is None:
            return None
        data = json.loads(raw, object_pairs_hook=unique_fields)
    except RECORD_ERRORS:
        return None
    if (
        isinstance(data, dict)
        and data.get("schema_version") == 1
        and isinstance(agent := data.get("agent"), str)
    ):
        return agent
    return None


def _panes_by_mark(server: Server) -> dict[str, list[ForkPane]]:
    by_mark: dict[str, dict[str, ForkPane]] = {}
    for raw_line in server.ask("list-panes", "-a", "-F", PANES).splitlines():
        line = PANE_LINE.fullmatch(raw_line)
        if not line or line[3] not in (line[5], "" if line[2] == "1" else line[5]):
            continue
        by_mark.setdefault(line[4], {})[line[1]] = ForkPane(
            line[1], int(line[5]), line[6], dead=line[2] == "1"
        )
    return {mark: list(panes.values()) for mark, panes in by_mark.items()}


def live_forks(env: Mapping[str, str]) -> tuple[list[LiveFork], list[str]]:
    root = state_home(env)
    directory = None if root is None else clock_directory(root) / DIRECTORY
    if directory is None or not directory.exists():
        return [], []
    try:
        check_directory(directory)
        files = sorted(path for path in directory.glob("*.json") if path.name != COUNTERS_FILE)
    except (OSError, ValueError) as exc:
        return [], [f"forks unavailable: {exc}"]
    live: list[LiveFork] = []
    problems: list[str] = []
    servers: dict[str, tuple[Server | None, dict[str, list[ForkPane]] | None, str | None]] = {}
    for path in files:
        try:
            record = read_record(path)
        except RECORD_ERRORS as exc:
            problems.append(f"fork {path.stem} unavailable: {exc}")
            continue
        if record is None:
            continue
        if record.socket not in servers:
            try:
                srv = running_server(Path(record.socket), env)
                marks = None if srv is None else _panes_by_mark(srv)
                servers[record.socket] = (srv, marks, None)
            except (*RECORD_ERRORS, subprocess.SubprocessError) as exc:
                servers[record.socket] = (None, None, str(exc))
        srv, marks, err = servers[record.socket]
        if err is not None:
            problems.append(f"fork {path.stem} unavailable: {err}")
            continue
        if (
            srv is None
            or marks is None
            or (record.socket_file, record.server) != (srv.file, srv.identity)
        ):
            continue
        panes = marks.get(record.mark, ())
        if len(panes) > 1:
            problems.append(
                f"fork {path.stem} unavailable: more than one pane carries the fork's mark"
            )
            continue
        if panes and not panes[0].dead:
            harness = HOME_HARNESSES.get(record.pane.home_variable, "unknown")
            live.append(
                LiveFork(panes[0].session, harness, record, panes[0], _fork_source_agent(path))
            )
    return live, problems


def find_live_fork(name: str, env: Mapping[str, str]) -> LiveFork | None:
    live, _ = live_forks(env)
    return next((item for item in live if item.name == name), None)


def pane_of(record: ForkRecord, env: Mapping[str, str], *, release: bool = True) -> ForkPane | None:
    server = running_server(Path(record.socket), env)
    if server is None or (record.socket_file, record.server) != (server.file, server.identity):
        return None
    panes = server.marked_panes(record.mark)
    if len(panes) > 1:
        raise ValueError("more than one pane carries the fork's mark")
    if release and panes and not panes[0].dead:
        keep_no_longer(server, panes[0])
    return panes[0] if panes else None


def start(receipt: Receipt, options: Options, env: Mapping[str, str]) -> dict[str, object]:
    check_effort(receipt, options)
    spec = HARNESSES[receipt.harness]
    directory = private_directory(service_home())
    ready_file = fork_ready_path(notice_path(directory, receipt)) if spec.needs_ready else None
    try:
        with start_lock(directory):
            status, server, record, pane = placed(directory, receipt, options, env)
        pinned = await_harness(server, record, pane, time.sleep, RunningCheck(spec, ready_file))
        keep_no_longer(server, pane)
        if pinned is not None:
            with suppress(*RECORD_ERRORS):
                attached_records.update_record(
                    attached_records.record_path(directory.parent, receipt.operation),
                    process=pinned,
                )
    except BlockingIOError:
        raise Refused("busy", "another fork is being started; try again") from None
    except (*RECORD_ERRORS, subprocess.SubprocessError):
        if os.path.lexists(record_path(directory, receipt)):
            try:
                saved = read_record(record_path(directory, receipt))
            except RECORD_ERRORS:
                saved = None
            saved_name = None if saved is None else _fork_name_from_record(saved)
            label = f"named {saved_name}" if saved_name else f"that ends in {receipt.operation}"
            raise Refused(
                "unsure",
                "this fork was started, but its pane could not be confirmed; nothing more was "
                f"started. Look for a tmux session {label}",
            ) from None
        raise Refused("tmux_unavailable", f"tmux at {options.socket} could not be used") from None
    return {
        "version": 1,
        "status": status,
        "operation_id": receipt.operation,
        "session_id": receipt.session,
        "tmux_socket": str(server.socket),
        "tmux_session": pane.session,
        "tmux_pane": pane.pane,
    }


def run(args: argparse.Namespace, env: Mapping[str, str], receipt: BinaryIO) -> int:
    try:
        options = read_options(args, env, service_home())
        read = read_receipt(receipt)
        print(json.dumps(start(read, options, with_tmux(env, options.config))))
    except Refused as refusal:
        error = {"code": refusal.code, "message": str(refusal)}
        print(json.dumps({"version": 1, "status": "refused", "error": error}))
        return refusal.exit_code
    return 0
