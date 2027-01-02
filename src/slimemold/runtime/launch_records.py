import argparse
import errno
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from threading import Thread
from uuid import uuid4

from slimemold.runtime.files import REOPEN_PAUSES, read_file, replace_file
from slimemold.runtime.layout import HOME_KEYS, valid_name
from slimemold.runtime.self_exit import Process, processes, startup_processes

AGENT = "SLIMEMOLD_LAUNCH_AGENT"
LAUNCH = "SLIMEMOLD_LAUNCH_ID"
CODEX_PERMANENT = "SLIMEMOLD_CODEX_PERMANENT"
METADATA = frozenset({AGENT, LAUNCH, CODEX_PERMANENT})
MAX_RECORD = 4096
MAX_HOME = 1024
START_WAIT = 5.0
START_NOTES = "spore-start-notes"
PROCESS_LIST_PREFIX = "could not read the process list: "
PROCESS_LIST_REASON = re.compile(
    r"timed out after [0-9]+(?:\.[0-9]+)?(?:e[+-][0-9]+)? seconds"
    r"|ps exited with status -?[0-9]+"
    r"|could not run ps(?: \([A-Z0-9]+\))?"
    r"|invalid ps output"
    r"|ps failed"
)


class Kind(StrEnum):
    CLAUDE = "claude"
    CODEX_SERVER = "codex-server"
    CODEX_TERMINAL = "codex-terminal"
    PI = "pi"
    ANTIGRAVITY = "antigravity"
    OPENCODE = "opencode"

    @property
    def harness(self) -> str:
        return self.value.partition("-")[0]


def dispatch_roles(harness: str) -> set[Kind]:
    if harness == "codex":
        return {Kind.CODEX_SERVER, Kind.CODEX_TERMINAL}
    if harness in ("pi", "claude", "opencode"):
        return {Kind(harness)}
    raise ValueError("invalid dispatch harness")


def launch_roles(harness: str) -> set[Kind]:
    return {Kind.ANTIGRAVITY} if harness == "antigravity" else dispatch_roles(harness)


@dataclass(frozen=True)
class Member:
    kind: Kind
    id: str
    owner: int
    child: int
    session: str | None = None


@dataclass(frozen=True)
class Launch:
    agent: str
    id: str
    directory: Path
    home: str | None = None

    def file(self, member: Member) -> Path:
        return self.directory / f"{self.agent}.{self.id}.{member.kind}.{member.id}.json"


def state_home(env: Mapping[str, str]) -> Path | None:
    if state := env.get("XDG_STATE_HOME"):
        root = Path(state)
    else:
        try:
            home = Path(env["HOME"]) if env.get("HOME") else Path.home()
        except RuntimeError:
            return None
        root = home / ".local/state"
    return root if root.is_absolute() else None


def clock_directory(state: Path) -> Path:
    return state / "slimemold/clock"


def identity(env: Mapping[str, str], kind: Kind) -> Launch | None:
    agent, launch = env.get(AGENT, ""), env.get(LAUNCH, "")
    width = 8 if kind.harness == "codex" else 32
    if not valid_name(agent) or not re.fullmatch(rf"[0-9a-f]{{{width}}}", launch):
        return None
    state = state_home(env)
    if state is None:
        return None
    home = harness_home(env.get(HOME_KEYS.get(kind.harness, "OPENCODE_CONFIG_DIR")))
    return Launch(agent, launch, clock_directory(state) / "launches", home)


def harness_home(value: str | None) -> str | None:
    if value is None or not value.isprintable() or len(json.dumps(value)) > MAX_HOME:
        return None
    path = Path(value)
    return value if path.is_absolute() and ".." not in path.parts else None


def harness_env(env: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in env.items() if name not in METADATA}


def session_id(value: str | None) -> str | None:
    return value if value and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value) else None


def process(pid: int, table: Mapping[int, Process]) -> dict[str, int]:
    return {"pid": pid, "started_at": int(table[pid].start.timestamp())}


def member_identity(launch: Launch, member: Member) -> dict[str, object]:
    return {
        "schema_version": 1,
        "agent": launch.agent,
        "launch_id": launch.id,
        "harness": member.kind.harness,
        "member": member.kind.value,
        "member_id": member.id,
    }


def document(launch: Launch, member: Member, table: Mapping[int, Process]) -> dict[str, object]:
    if member.owner not in table or member.child not in table:
        raise ValueError("launch process not observed")
    if member.kind in (Kind.PI, Kind.ANTIGRAVITY):
        if member.child != member.owner:
            label = "Pi" if member.kind == Kind.PI else "Antigravity"
            raise ValueError(f"{label} launch must name its own process")
    elif member.child == member.owner or table[member.child].parent != member.owner:
        raise ValueError("launch child is not owned by its host")
    return {
        **member_identity(launch, member),
        "owner": process(member.owner, table),
        "child": process(member.child, table) if member.child != member.owner else None,
        "session_id": session_id(member.session),
        "home": launch.home,
        "ended_at": None,
    }


def check_directory(path: Path) -> None:
    check_directory_info(path.lstat())


def check_directory_info(info: os.stat_result) -> None:
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("launch record directory is not private")


@contextmanager
def start_notes(clock: Path, *, create: bool = False) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(clock, flags)
    try:
        if create:
            with suppress(FileExistsError):
                os.mkdir(START_NOTES, 0o700, dir_fd=parent)
        directory = os.open(START_NOTES, flags, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        check_directory_info(os.fstat(directory))
        yield directory
    finally:
        os.close(directory)


def format_process_list_error(
    error: OSError | ValueError | subprocess.SubprocessError,
) -> str:
    match error:
        case subprocess.TimeoutExpired(timeout=limit):
            reason = f"timed out after {limit:.3g} seconds"
        case subprocess.CalledProcessError(returncode=status):
            reason = f"ps exited with status {status}"
        case OSError(errno=number):
            code = errno.errorcode.get(number) if number is not None else None
            reason = f"could not run ps ({code})" if code else "could not run ps"
        case ValueError():
            reason = "invalid ps output"
        case _:
            reason = "ps failed"
    return f"{PROCESS_LIST_PREFIX}{reason}"


def note_process_list_error(
    clock: Path, agent: str, error: OSError | ValueError | subprocess.SubprocessError
) -> None:
    if (match := re.fullmatch(r"spore-([0-9a-f]{32})", agent)) is None:
        return
    detail = format_process_list_error(error)
    with suppress(OSError, ValueError), start_notes(clock, create=True) as directory:
        temporary = f".{match[1]}.note-{uuid4().hex}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(temporary, flags, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(f"{detail}\n")
            os.replace(temporary, f"{match[1]}.txt", src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)


def read_process_list_note(clock: Path, attempt: str) -> str | None:
    if re.fullmatch(r"[0-9a-f]{32}", attempt) is None:
        return None
    with suppress(OSError, ValueError), start_notes(clock) as directory:
        raw = read_file(Path(f"{attempt}.txt"), 128, private=True, dir_fd=directory)
        if raw is not None:
            detail = raw.decode("ascii").removesuffix("\n")
            if detail.startswith(PROCESS_LIST_PREFIX) and PROCESS_LIST_REASON.fullmatch(
                detail.removeprefix(PROCESS_LIST_PREFIX)
            ):
                return detail
    return None


def started(launch: Launch, member: Member, table: Mapping[int, Process]) -> None:
    record = document(launch, member, table)
    launch.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(launch.directory)
    replace_file(launch.file(member), json.dumps(record) + "\n", prefix=f".{launch.agent}.")


def opened(path: Path) -> bytes | None:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_nlink == 0:
            return None
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError("not a private launch record")
        return stream.read(MAX_RECORD + 1)


def read_member(path: Path) -> dict[str, object]:
    # A writer replaces the file by rename, so an open just before it holds an unlinked file.
    for pause in REOPEN_PAUSES:
        if pause:
            time.sleep(pause)
        if (raw := opened(path)) is not None:
            break
    else:
        raise ValueError("launch record replaced while it was read")
    if len(raw) > MAX_RECORD:
        raise ValueError("launch record too large")
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise ValueError("invalid launch record")  # noqa: TRY004
    return record


def owns_open_record(record: Mapping[str, object], launch: Launch, member: Member) -> bool:
    owner, child = record.get("owner"), record.get("child")
    owns = isinstance(owner, dict) and owner.get("pid") == member.owner
    child_matches = (
        child is None
        if member.kind in (Kind.PI, Kind.ANTIGRAVITY)
        else isinstance(child, dict) and child.get("pid") == member.child
    )
    return (
        owns
        and child_matches
        and all(record.get(key) == value for key, value in member_identity(launch, member).items())
        and record.get("ended_at") is None
    )


@contextmanager
def launch_lock(directory: Path) -> Iterator[None]:
    lock_path = directory.parent / "launch.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(lock_path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def record_session(launch: Launch, member: Member) -> None:
    if (sid := session_id(member.session)) is None:
        return
    check_directory(launch.directory)
    path = launch.file(member)
    deadline = time.monotonic() + START_WAIT
    while True:
        try:
            with launch_lock(launch.directory):
                record = read_member(path)
                if not owns_open_record(record, launch, member) or (
                    record.get("session_id") is not None
                ):
                    return
                replace_file(
                    path,
                    json.dumps({**record, "session_id": sid}) + "\n",
                    prefix=f".{launch.agent}.",
                )
                return
        except FileNotFoundError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def ended(launch: Launch, member: Member, at: int) -> None:
    check_directory(launch.directory)
    path = launch.file(member)
    with launch_lock(launch.directory):
        record = read_member(path)
        if owns_open_record(record, launch, member):
            session = record.get("session_id") or session_id(member.session)
            closed = {**record, "session_id": session, "ended_at": at}
            replace_file(path, json.dumps(closed) + "\n", prefix=f".{launch.agent}.")


def reap(worker: subprocess.Popen[bytes]) -> None:
    try:
        worker.wait(timeout=START_WAIT)
    except subprocess.TimeoutExpired:
        worker.kill()
        with suppress(subprocess.TimeoutExpired):
            worker.wait(timeout=1)


def notify(action: str, member: Member, env: Mapping[str, str]) -> None:
    home = HOME_KEYS.get(member.kind.harness, "OPENCODE_CONFIG_DIR")
    kept = (*METADATA, "HOME", "XDG_STATE_HOME", home)
    scoped = {name: env[name] for name in kept if name in env}
    argv = [
        sys.executable,
        "-I",
        "-m",
        "slimemold.launch_records",
        action,
        member.kind.value,
        member.id,
        str(member.owner),
        str(member.child),
    ]
    if (session := session_id(member.session)) is not None:
        argv.append(session)
    with suppress(OSError, ValueError, RuntimeError):
        worker = subprocess.Popen(
            argv,
            env=scoped,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        Thread(target=reap, args=(worker,), daemon=True).start()


@contextmanager
def watch_child(
    kind: Kind,
    child: subprocess.Popen[bytes],
    env: Mapping[str, str],
    session: str | None = None,
    *,
    session_at_end: Callable[[], str | None] = lambda: None,
) -> Iterator[Callable[[str], None]]:
    member = None
    with suppress(OSError, RuntimeError):
        if identity(env, kind) is not None:
            member = Member(kind, uuid4().hex, os.getpid(), child.pid, session)
            notify("start", member, env)

    def update_session(found: str) -> None:
        if member is not None and child.poll() is None and (valid := session_id(found)) is not None:
            notify("session", replace(member, session=valid), env)

    try:
        yield update_session
    finally:
        if member is not None and child.returncode is not None:
            notify("end", replace(member, session=session or session_at_end()), env)


def start_process_table(launch: Launch) -> dict[int, Process]:
    def read(*, timeout: float) -> dict[int, Process]:
        try:
            return processes(timeout=timeout)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            note_process_list_error(launch.directory.parent, launch.agent, error)
            raise

    return startup_processes(read, time.time() + START_WAIT)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "session", "end"))
    parser.add_argument("kind", type=Kind, choices=list(Kind))
    parser.add_argument("member_id")
    parser.add_argument("owner", type=int)
    parser.add_argument("child", type=int)
    parser.add_argument("session", nargs="?")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9a-f]{32}", args.member_id) or min(args.owner, args.child) <= 0:
        return
    member = Member(args.kind, args.member_id, args.owner, args.child, args.session)
    with suppress(OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        if (launch := identity(os.environ, member.kind)) is None:
            return
        if args.action == "end":
            ended(launch, member, int(time.time()))
        elif args.action == "session":
            record_session(launch, member)
        elif os.getppid() == member.owner:
            table = start_process_table(launch)
            if os.getppid() == member.owner:
                started(launch, member, table)


if __name__ == "__main__":
    main()
