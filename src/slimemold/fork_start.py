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
import unicodedata
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from slimemold import launch
from slimemold.antigravity_origin import publish_record
from slimemold.attempt_origin import unique_fields
from slimemold.clock_io import child_environment
from slimemold.files import acquire_lock, read_file, replace_file
from slimemold.fork_pane import ForkRecord, PaneStart, allowed, pane_environment, read_record
from slimemold.launch_records import check_directory, clock_directory
from slimemold.launcher import StartHeld, check_start, fork_arguments, runtime_python
from slimemold.launcher_file import (
    CALLER_VARIABLES,
    TERMINAL_VARIABLES,
    LauncherFile,
    read_launcher_file,
)
from slimemold.private_terminal import TerminalClient, binary, socket_id, tmux_client
from slimemold.self_exit import ancestors, processes
from slimemold.service_policy import service_home
from slimemold.sync import load_settings

DIRECTORY = "fork-starts"
SYNC_CONFIG = ".config/slimemold/config.toml"
RECEIPT_BYTES = 1024 * 1024
NOTICE_BYTES = 256 * 1024
ORIGINAL_CHARS = 100
NAME_CHARS = 40
LOCK_SECONDS = 30.0
TMUX_SECONDS = 15.0
START_SECONDS = 30.0
SETTLE_SECONDS = 3.0
POLL = 0.2
# Claude runs an unknown level at its default and says nothing.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MARK = "@slimemold_fork"
PANES = f"#{{pane_id}} #{{pane_dead}} #{{pane_pid}} #{{{MARK}}} #{{session_name}}"
PANE_LINE = re.compile(r"(%[0-9]+) ([01]) ([0-9]*) ([0-9a-f]{32}):([1-9][0-9]*) (.+)")
MODEL = re.compile(r"claude-[A-Za-z0-9._-]+(\[1m\])?")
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
NO_SERVER = (b"no server running on ", b"error connecting to ")
RECORD_ERRORS = (OSError, ValueError, RecursionError)
LAUNCHER_ERRORS = (OSError, ValueError, subprocess.SubprocessError)

NOTICE = """\
You are a fork: a copy of the session "{original}", made from its history. The two of you have been \
separate since the copy was made. Where this notice and any other instruction disagree, this \
notice counts.

- You are not {original}. The copied history names the handle that {original} uses towards other \
agents and people. Never join, answer or send as that handle.
- {original} is still doing its own work. Do not carry that work on here unless you are asked to.
- {original} does not hear what is said here. Write down what is decided where {original} will find \
it, such as its task list or a file it reads, and say where you wrote it.
"""
MESSAGE = (
    'You are a fork of "{original}", not {original} itself. Never join, answer or send as its '
    "handle. It does not hear what is said here, so write down what is decided where it will find "
    "it. Reply with one short line and wait for the next message."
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


@dataclass(frozen=True)
class Options:
    original: str
    effort: str
    notice: str
    config: Path
    socket: Path
    message: str


@dataclass(frozen=True)
class ForkPane:
    pane: str
    root: int
    session: str
    dead: bool = False


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    fork = commands.add_parser("fork", help="start a session that was forked from another one")
    actions = fork.add_subparsers(dest="fork_action", required=True)
    start = actions.add_parser(
        "start",
        help="start the forked Claude session of the receipt on standard input in a tmux pane",
    )
    start.add_argument("--original", required=True, help="name of the session that was forked")
    start.add_argument(
        "--effort", required=True, choices=EFFORTS, help="Claude's effort level for the fork"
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


def project_folder(cwd: Path) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "-", unicodedata.normalize("NFC", str(cwd)))


def parse_receipt(raw: bytes) -> Receipt:
    data = json.loads(raw, object_pairs_hook=unique_fields)
    match data:
        case {
            "version": 1,
            "status": "created" | "already_created",
            "operation_id": str(operation),
            "harness": "claude-code",
            "session_id": str(session),
            "destination_provider": "anthropic",
            "destination_model": str(model),
            "omitted_setup": list(),
            "hidden_context": list(),
        } if (
            type(data["version"]) is int
            and re.fullmatch(r"[0-9a-f]{32}", operation)
            and str(UUID(session)) == session
            and MODEL.fullmatch(model)
        ):
            home, cwd, native = (
                canonical(data[key]) for key in ("destination_home", "cwd", "native_path")
            )
        case _:
            raise ValueError("not a complete receipt")
    placed = home / "projects" / project_folder(cwd) / f"{session}.jsonl"
    if not (home.is_dir() and cwd.is_dir() and native.is_file() and native == placed):
        raise ValueError("the receipt's paths do not match")
    # Ringleader reports the same fork as `already_created` when it is asked again.
    bound = json.dumps({key: data[key] for key in RECEIPT_FIELDS}, sort_keys=True)
    return Receipt(operation, session, home, cwd, model, hashlib.sha256(bound.encode()).hexdigest())


def read_receipt(stream: BinaryIO) -> Receipt:
    try:
        raw = stream.read(RECEIPT_BYTES + 1)
        if len(raw) > RECEIPT_BYTES:
            raise ValueError("the receipt is too large")
        return parse_receipt(raw)
    except (*RECORD_ERRORS, KeyError):
        raise Refused(
            "invalid_receipt",
            "expected a complete version 1 receipt of a forked Claude session whose folders and "
            "session file exist and belong together",
        ) from None


def read_options(args: argparse.Namespace, env: Mapping[str, str], account: Path) -> Options:
    original = args.original.strip()
    if not (original and original.isprintable() and len(original) <= ORIGINAL_CHARS):
        raise Refused("invalid_request", "--original: expected one short printable line", 2)
    notice = NOTICE.format(original=original)
    if args.notice_file is not None:
        notice = f"{standing_text(args.notice_file).rstrip()}\n\n{notice}"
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
    message = MESSAGE.format(original=original)
    return Options(original, args.effort, notice, config, socket.resolve(), message)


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


def launcher_file(path: Path, account: Path) -> LauncherFile:
    try:
        return read_launcher_file(path, account)
    except FileNotFoundError:
        reason = (
            f"there is no launcher file at {path}; name yours as launcher_file in ~/{SYNC_CONFIG}"
        )
    except LAUNCHER_ERRORS as error:
        raise unusable_launcher(error) from None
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


def with_tmux(env: Mapping[str, str], config: Path) -> Mapping[str, str]:
    path = env.get("PATH", os.defpath)
    if shutil.which("tmux", path=path):
        return env
    file = launcher_file(config, service_home())
    search = os.pathsep.join((path, *map(str, (*file.path_first, *file.path_last))))
    if shutil.which("tmux", path=search) is None:
        raise Refused(
            "tmux_unavailable",
            "tmux is neither on your PATH nor in a directory the launcher file names",
        )
    return {**env, "PATH": search}


def unusable_launcher(error: Exception) -> Refused:
    return Refused("launcher_unusable", f"the launcher cannot start this fork: {error}")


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


def private_directory(account: Path) -> Path:
    try:
        directory = clock_directory(account / ".local/state") / DIRECTORY
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        check_directory(directory)
    except (OSError, ValueError):
        raise Refused(
            "state_unusable", f"cannot use a private {DIRECTORY} folder in the clock's state"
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


def held(error: StartHeld) -> Refused:
    if error.decision == "paused":
        reason = f"the clock is paused, and no fork starts while it is ({error.reason})"
        return Refused("paused", reason, error.exit_code)
    return Refused("start_unavailable", f"no fork can start: {error.reason}", error.exit_code)


@dataclass(frozen=True)
class Ready:
    python: Path
    names: tuple[str, ...]
    path: str


def ready(config: Path, server: Server, home: Path) -> Ready:
    account = service_home()
    prefix = Path(sys.prefix).resolve()
    try:
        python = runtime_python(prefix, Path(__file__), isolated=True)
        check_start(python, account)
    except StartHeld as error:
        raise held(error) from None
    file = launcher_file(config, account)
    try:
        started = launch.Launch(python, account, config, file, "claude")
        profile = started.profile
        secret_names = (*profile.required_secrets, *profile.optional_secrets)
        wanted = (
            *("HOME", "PATH", *CALLER_VARIABLES, *TERMINAL_VARIABLES, *file.passed),
            *(() if file.injector else secret_names),
        )
        names = tuple(name for name in wanted if allowed(name, wanted))
        env = pane_environment(global_environment(server), names, str(home))
        launch.harness_home(started, env)
        path = launch.process_environment(started, env)["PATH"]
        launch.require_programs("claude", path)
        if file.injector is None:
            launch.secrets(started, "claude", env)
    except LAUNCHER_ERRORS as error:
        raise unusable_launcher(error) from None
    return Ready(python, names, path)


def plan_pane(receipt: Receipt, options: Options, server: Server, notice: Path) -> PaneStart:
    checked = ready(options.config, server, receipt.home)
    arguments = fork_arguments(
        receipt.session, receipt.model, options.effort, notice, options.message
    )
    module = ("-I", "-m", "slimemold.launch", "--config", str(options.config))
    command = (str(checked.python), *module, "claude", *arguments)
    return PaneStart(str(receipt.home), str(receipt.cwd), command, checked.names)


def no_server(socket: Path) -> Refused:
    return Refused("tmux_unavailable", f"no tmux server runs at {socket}")


def launch_path(config: Path, socket: Path, home: Path, env: Mapping[str, str]) -> str:
    try:
        server = running_server(socket, env)
        if server is None:
            raise no_server(socket)
        return ready(config, server, home).path
    except (*RECORD_ERRORS, subprocess.SubprocessError):
        raise Refused("tmux_unavailable", f"tmux at {socket} could not be used") from None


def session_name(original: str, operation: str) -> str:
    return f"fork-{re.sub(r'[^A-Za-z0-9_-]', '-', original)[:NAME_CHARS]}-{operation}"


def open_pane(server: Server, name: str, mark: str, record: Path) -> None:
    pane = (str(Path(sys.prefix).resolve() / "bin/python"), "-I", "-m", "slimemold.fork_pane")
    target = ("-p", "-t", f"={name}:")
    server.ask(
        *("new-session", "-d", "-E", "-s", name, "-x", "200", "-y", "50", "--", *pane, str(record)),
        *(";", "set-option", "-F", *target, MARK, f"{mark}:#{{pane_pid}}"),
        *(";", "set-option", *target, "remain-on-exit", "failed"),
    )


def write_record(directory: Path, receipt: Receipt, options: Options, server: Server) -> ForkRecord:
    notice = directory / f"{receipt.operation}.notice.md"
    record = ForkRecord(
        receipt.digest,
        str(server.socket),
        server.file,
        server.identity,
        secrets.token_hex(16),
        plan_pane(receipt, options, server, notice),
    )
    try:
        replace_file(notice, options.notice, durable=True)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            publish_record(fd, record_path(directory, receipt).name, record.fields())
        finally:
            os.close(fd)
    except OSError:
        raise Refused("state_unusable", "could not write the fork's record") from None
    return record


def failed_start() -> Refused:
    return Refused(
        "start_failed",
        "the fork ended while it was starting; if its tmux session is still there, it shows why. "
        "This fork cannot be started again, so make a new one",
    )


def claudes(root: int) -> dict[tuple[int, datetime], timedelta]:
    table = processes()
    now = datetime.now(UTC)
    return {
        (pid, process.start): now - process.start
        for pid, process in table.items()
        if Path(process.executable).name == "claude" and root in ancestors(pid, table)
    }


def await_claude(
    server: Server, record: ForkRecord, pane: ForkPane, sleep: Callable[[float], None]
) -> None:
    since = time.monotonic()
    deadline = since + START_SECONDS
    seen: Collection[tuple[int, datetime]] = ()
    while True:
        found = claudes(pane.root)
        only_pane(server, record, failed_start())
        now = time.monotonic()
        stayed = any(claude in found for claude in seen)
        if any(age.total_seconds() >= START_SECONDS for age in found.values()):
            return
        if stayed and now - since >= SETTLE_SECONDS:
            return
        if not stayed:
            if now >= deadline:
                raise ValueError("Claude did not stay in the fork's pane")
            seen, since = found, now
        sleep(POLL)


def keep_no_longer(server: Server, pane: ForkPane) -> None:
    server.ask("set-option", "-p", "-t", pane.pane, "remain-on-exit", "off")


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
    record = write_record(directory, receipt, options, server)
    open_pane(server, session_name(options.original, receipt.operation), record.mark, path)
    return "started", server, record, only_pane(server, record, failed_start())


def pane_of(record: ForkRecord, env: Mapping[str, str]) -> ForkPane | None:
    server = running_server(Path(record.socket), env)
    if server is None or (record.socket_file, record.server) != (server.file, server.identity):
        return None
    panes = server.marked_panes(record.mark)
    if len(panes) > 1:
        raise ValueError("more than one pane carries the fork's mark")
    if panes and not panes[0].dead:
        keep_no_longer(server, panes[0])
    return panes[0] if panes else None


def start(receipt: Receipt, options: Options, env: Mapping[str, str]) -> dict[str, object]:
    directory = private_directory(service_home())
    try:
        with start_lock(directory):
            status, server, record, pane = placed(directory, receipt, options, env)
        await_claude(server, record, pane, time.sleep)
        keep_no_longer(server, pane)
    except BlockingIOError:
        raise Refused("busy", "another fork is being started; try again") from None
    except (*RECORD_ERRORS, subprocess.SubprocessError):
        if os.path.lexists(record_path(directory, receipt)):
            raise Refused(
                "unsure",
                "this fork was started, but its pane could not be confirmed; nothing more was "
                f"started. Look for a tmux session that ends in {receipt.operation}",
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
