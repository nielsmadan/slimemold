import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import FrameType
from uuid import uuid4

from slimemold import claude_capture, fork_start, launch, service_policy, session_capture, terminal
from slimemold.attach_start import FAILED, INTERRUPTED, PAUSED, REFUSED, UNAVAILABLE, Stop
from slimemold.attempt_origin import unique_fields
from slimemold.bindings import binding_store
from slimemold.clock_io import child_environment
from slimemold.events import printable
from slimemold.files import read_file, replace_file
from slimemold.fork_pane import read_record
from slimemold.fork_start import ForkPane, Options, Refused
from slimemold.launcher_file import LauncherFile
from slimemold.private_terminal import binary
from slimemold.session_capture import Capture, Reason
from slimemold.sync import Settings
from slimemold.terminal import Opened

SOURCE = ".source"
CAPTURES = "captures"
OPERATIONS = "ringleader"
LOCK = "attach.lock"
SOURCE_BYTES = 1024 * 1024
LOCK_SECONDS = 420.0
RINGLEADER_SECONDS = 180
VERIFY_SECONDS = 180
DISCARD_SECONDS = 30
LONG_MINUTES = 120
ENDINGS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
STOP_WAITS = ((signal.SIGINT, 2.0), (signal.SIGTERM, 1.0))
READ_ERRORS = (OSError, ValueError, RecursionError)
ANSWER_ERRORS = (*READ_ERRORS, subprocess.SubprocessError)

NOTICE = """\
- A person opened this fork and sits at this terminal. Ask them directly and wait for the answer. \
Rules for working unattended do not apply here.
- Workers, reminders and messages of {original} are not yours. Leave them to {original}.
"""
MESSAGE = (
    'You are a fork of "{original}", not {original} itself, opened by the person at this '
    "terminal. {age} Never join, answer or send as {original}'s handle. {original} does not hear "
    "what is said here, so write down what is decided where it will find it. Reply with one short "
    "line and wait for the next message."
)
ADVICE = {
    Reason.NOT_RUNNING: "start it with `slimemold attach {agent}`",
    Reason.NOT_CLAUDE: "only agents on Claude Code can be forked so far",
    Reason.NO_COMPLETED_TURN: "try again once it has answered for the first time",
    Reason.UNANSWERED_TOOL_CALL: "try again once it has finished a turn",
    Reason.TOO_LARGE: "a conversation over 128 MiB cannot be forked",
    Reason.SESSION_CHANGED: "try again",
    Reason.TRANSCRIPT_CHANGED: "try again",
}
CODES = {
    "paused": PAUSED,
    "start_unavailable": UNAVAILABLE,
    "start_failed": FAILED,
    "fork_gone": FAILED,
    "unsure": FAILED,
    "invalid_receipt": FAILED,
}
UNVERIFIED_WRITER = ("unsupported_writer", "writer_changed")


# subprocess.run leaves its child unreaped when it sees a KeyboardInterrupt.
class Interrupted(BaseException):
    pass


@dataclass(frozen=True)
class Tools:
    ringleader: str
    verified: Path
    launcher: Path


@dataclass(frozen=True)
class Original:
    agent: str
    model: str
    effort: str
    prompt: Path
    cwd: Path


@dataclass(frozen=True)
class Source:
    agent: str
    made: float


@dataclass(frozen=True)
class Edges:
    account: Path
    env: Mapping[str, str]
    run: terminal.Run
    say: Callable[[str], None]
    now: Callable[[], float] = time.time


def tools(settings: Settings, account: Path, data_home: Path) -> Tools:
    return Tools(
        str(settings.fork.ringleader or "rl"),
        settings.fork.verified or data_home / "ringleader/verified-targets.json",
        settings.launcher_file or account / launch.CONFIG,
    )


def original(agent: str, bellhop_config: Path) -> Original:
    try:
        entry = tomllib.loads(bellhop_config.read_text(encoding="utf-8"))["agents"][agent]
        harness = entry["harness"]
        if harness != "claude":
            raise Stop(REFUSED, f"it runs on {harness}, and {ADVICE[Reason.NOT_CLAUDE]}")
        _, model, effort, prompt = entry["command"][:4]
        found = Original(
            agent,
            model,
            effort,
            Path(prompt),
            service_policy.expand_account_home(entry["cwd"]),
        )
    except (OSError, ValueError, LookupError, TypeError):
        raise Stop(
            REFUSED, "its entry in Bellhop's config has no usable start command; run slimemold sync"
        ) from None
    if effort not in fork_start.EFFORTS:
        raise Stop(REFUSED, f"its effort in Bellhop's config is not one of Claude's: {effort}")
    return found


def interrupt(signum: int, frame: FrameType | None) -> None:
    for name in ENDINGS:
        signal.signal(name, signal.SIG_IGN)
    raise Interrupted


@contextmanager
def interruptible() -> Iterator[None]:
    before = {name: signal.signal(name, interrupt) for name in ENDINGS}
    try:
        yield
    finally:
        for name, handler in before.items():
            signal.signal(name, handler)


def read_source(path: Path) -> Source:
    raw = read_file(path, SOURCE_BYTES, private=True)
    match json.loads(raw or b"null", object_pairs_hook=unique_fields):
        case {
            "schema_version": 1,
            "agent": str(agent),
            "made": int() | float() as made,
        }:
            return Source(agent, made)
        case _:
            raise ValueError("not a usable fork source")


def did_not_start(agent: str, socket: str, pane: ForkPane) -> Stop:
    look = shlex.join(("tmux", "-S", socket, "attach", "-t", pane.session))
    return Stop(
        REFUSED,
        f"its fork ended while it was starting; `{look}` shows why. "
        f"Close that session, or add --new, to make another copy of {agent}",
    )


def running_fork(
    directory: Path, agent: str, env: Mapping[str, str]
) -> tuple[Source, Path, ForkPane] | None:
    failed: Stop | None = None
    sources = [(read_source(path), path) for path in directory.glob(f"*{SOURCE}")]
    mine = [(source, path) for source, path in sources if source.agent == agent]
    for source, path in sorted(mine, key=lambda item: item[0].made, reverse=True):
        record = read_record(path.with_suffix(".json"))
        pane = None if record is None else fork_start.pane_of(record, env)
        if record is None or pane is None:
            path.unlink()
        elif pane.dead:
            failed = failed or did_not_start(agent, record.socket, pane)
        else:
            return source, Path(record.socket), pane
    if failed is not None:
        raise failed
    return None


def clock_time(at: float) -> str:
    return datetime.fromtimestamp(at).astimezone().strftime("%Y-%m-%d %H:%M")


def ago(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    if minutes >= LONG_MINUTES:
        return f"{minutes // 60} h ago"
    return f"{minutes} min ago" if minutes else "under a minute ago"


def age(through: str | None, now: float) -> str:
    try:
        at = datetime.fromisoformat(through or "").timestamp()
    except ValueError:
        return "The time of its last completed turn is unknown."
    return f"The copy ends with the turn completed at {clock_time(at)}, {ago(now - at)}."


def captured(original: Original, file: LauncherFile, directory: Path, edges: Edges) -> Capture:
    folder = directory / CAPTURES
    folder.mkdir(mode=0o700, exist_ok=True)
    for left in folder.glob("slimemold-fork-*"):
        shutil.rmtree(left)
    homes = {name: profile.home for name, profile in file.harnesses.items()}
    try:
        return claude_capture.capture(original.agent, folder, homes, env=edges.env, run=edges.run)
    except session_capture.Refused as refusal:
        advice = ADVICE.get(refusal.reason, "").format(agent=original.agent)
        raise Stop(REFUSED, f"{refusal}{'; ' if advice else ''}{advice}") from None


def stop_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        for signum, wait in STOP_WAITS:
            if process.poll() is not None:
                return
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signum)
            try:
                process.wait(timeout=wait)
                return
            except subprocess.TimeoutExpired:
                pass
    finally:
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


@dataclass(frozen=True)
class Ringleader:
    program: str
    verified: Path
    operations: Path
    env: Mapping[str, str]

    def ask(self, action: str, operation: str, *args: str, timeout: float) -> dict[str, object]:
        named = ("--operations", str(self.operations), "--operation-id", operation)
        done = subprocess.run(
            (self.program, "session", action, *named, *args),
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        match json.loads(done.stdout, object_pairs_hook=unique_fields):
            case dict(answer):
                return answer
            case _:
                raise ValueError("not a Ringleader answer")

    def settle(self, operation: str) -> dict[str, object]:
        try:
            return self.ask("fork-checkpoint-discard", operation, timeout=DISCARD_SECONDS)
        except ANSWER_ERRORS:
            return {}

    def verify_args(self) -> tuple[str, ...]:
        return ("doctor", "--verify-conversion", "claude", "--verified", str(self.verified))

    def verify_command(self) -> str:
        return shlex.join(("env", f"PATH={self.env['PATH']}", self.program, *self.verify_args()))

    def verify(self, *, timeout: float) -> subprocess.CompletedProcess[bytes]:
        argv = (self.program, *self.verify_args())
        with subprocess.Popen(
            argv,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except BaseException:
                stop_process_group(process)
                raise
            return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def find_ringleader(
    tools: Tools, operations: Path, env: Mapping[str, str], path: str
) -> Ringleader:
    program = shutil.which(tools.ringleader, path=os.pathsep.join((env["PATH"], path)))
    if program is None:
        raise Stop(
            REFUSED,
            f"Ringleader ({tools.ringleader}) was not found; install it, or name its program "
            f"as `ringleader` under [fork] in ~/{fork_start.SYNC_CONFIG}",
        )
    # Ringleader must check the claude the fork will run, not one the caller's PATH has first.
    return Ringleader(program, tools.verified, operations, {**child_environment(env), "PATH": path})


def error_of(answer: Mapping[str, object]) -> tuple[str, str]:
    error = answer.get("error")
    if isinstance(error, dict):
        return str(error.get("code", "")), str(error.get("message", ""))
    return "", ""


def refusal_of(answer: Mapping[str, object]) -> str:
    code, message = error_of(answer)
    return f"Ringleader refused the copy ({printable(code)}): {printable(message)}"


def verify_lines(data: bytes) -> list[str]:
    return [
        line.strip() for line in data.decode("utf-8", errors="replace").splitlines() if line.strip()
    ]


def verify_failure(done: subprocess.CompletedProcess[bytes]) -> str | None:
    stdout = verify_lines(done.stdout)
    if done.returncode == 0:
        warnings = [text for line in stdout if line.startswith("! ") and (text := line[2:].strip())]
        return printable(warnings[-1]) if warnings else None
    for prefix in ("✖ ", "! ", "- ", "rl: "):
        matched = [
            text
            for line in stdout
            if line.startswith(prefix) and (text := line.removeprefix(prefix).strip())
        ]
        if matched:
            return printable(matched[-1])
    stderr = verify_lines(done.stderr)
    if stderr:
        return printable(stderr[-1])
    other = [line for line in stdout if not line.startswith("verifying ")]
    if other:
        return printable(other[-1])
    return f"exited with status {done.returncode}"


def verify_claude(ringleader: Ringleader) -> None:
    command = ringleader.verify_command()
    try:
        done = ringleader.verify(timeout=VERIFY_SECONDS)
    except subprocess.TimeoutExpired:
        raise Stop(
            REFUSED,
            f"Ringleader's check of the installed Claude Code timed out after "
            f"{VERIFY_SECONDS:g}s; run `{command}`",
        ) from None
    except OSError as exc:
        raise Stop(
            REFUSED,
            f"Ringleader could not verify the installed Claude Code ({printable(exc)}); "
            f"run `{command}`",
        ) from None
    if (reason := verify_failure(done)) is not None:
        raise Stop(
            REFUSED,
            f"Ringleader could not verify the installed Claude Code ({reason}); run `{command}`",
        )


def request_fork(
    source: Capture, original: Original, home: Path, ringleader: Ringleader
) -> tuple[str, dict[str, object]]:
    operation = uuid4().hex
    try:
        answer = ringleader.ask(
            "fork-checkpoint",
            operation,
            *("--source-agent", "claude", "--source-home", str(source.path.parent)),
            *("--source-file", source.path.name, "--source-id", source.session_id),
            *("--source-sha256", source.sha256, "--destination-home", str(home)),
            *("--destination-cwd", str(original.cwd.resolve())),
            *("--destination-provider", "anthropic", "--destination-model", original.model),
            *("--verified", str(ringleader.verified)),
            timeout=RINGLEADER_SECONDS,
        )
    except Interrupted:
        ringleader.settle(operation)
        raise
    except ANSWER_ERRORS:
        answer = ringleader.settle(operation)
        if answer.get("status") != "already_created":
            raise Stop(FAILED, "Ringleader gave no usable answer; try again") from None
    return operation, answer


def forked(
    source: Capture,
    original: Original,
    home: Path,
    ringleader: Ringleader,
    say: Callable[[str], None],
) -> dict[str, object]:
    ringleader.operations.mkdir(mode=0o700, exist_ok=True)
    operation, answer = request_fork(source, original, home, ringleader)
    if answer.get("status") in {"created", "already_created"}:
        return answer
    ringleader.settle(operation)
    code, _ = error_of(answer)
    if code not in UNVERIFIED_WRITER:
        raise Stop(REFUSED, refusal_of(answer))
    say("slimemold attach: verifying Claude Code with Ringleader")
    verify_claude(ringleader)
    operation, answer = request_fork(source, original, home, ringleader)
    if answer.get("status") in {"created", "already_created"}:
        return answer
    ringleader.settle(operation)
    raise Stop(REFUSED, refusal_of(answer))


def notice_text(original: Original) -> str:
    try:
        role = fork_start.standing_text(original.prompt)
    except Refused:
        raise Stop(
            REFUSED, f"its prompt file {original.prompt} cannot be read; run slimemold sync"
        ) from None
    parts = (fork_start.NOTICE, NOTICE)
    return f"{role.rstrip()}\n\n{''.join(parts).format(original=original.agent)}"


def original_socket(agent: str, env: Mapping[str, str]) -> Path:
    binding = terminal.bound_sessions(binding_store(env)).get(agent)
    if binding is None:
        raise Stop(
            REFUSED, f"it has no live session; {ADVICE[Reason.NOT_RUNNING].format(agent=agent)}"
        )
    if binding.target is None or not Path(binding.target.socket).is_absolute():
        raise Stop(
            REFUSED,
            "Bellhop records no tmux pane for its session; a fork opens beside it, so restart "
            f"it with `slimemold restart {agent} --apply` first",
        )
    return Path(binding.target.socket).resolve()


def make_fork(original: Original, tools: Tools, directory: Path, edges: Edges) -> Opened:
    agent = original.agent
    file = fork_start.launcher_file(tools.launcher, edges.account)
    if "claude" not in file.harnesses:
        raise Stop(REFUSED, f"the launcher file {tools.launcher} has no [claude] table")
    home = file.harnesses["claude"].home.resolve()
    socket = original_socket(agent, edges.env)
    path = fork_start.launch_path(tools.launcher, socket, home, edges.env)
    ringleader = find_ringleader(tools, directory / OPERATIONS, edges.env, path)
    notice = notice_text(original)
    edges.say(f"slimemold attach: copying the conversation of {agent}")
    source = captured(original, file, directory, edges)
    try:
        document = forked(source, original, home, ringleader, edges.say)
    finally:
        session_capture.discard(source)
    receipt = fork_start.read_receipt(io.BytesIO(json.dumps(document).encode()))
    now = edges.now()
    old = age(source.through, now)
    replace_file(
        fork_start.record_path(directory, receipt).with_suffix(SOURCE),
        json.dumps({"schema_version": 1, "agent": agent, "made": now}),
        durable=True,
    )
    message = MESSAGE.format(original=agent, age=old)
    options = Options(agent, original.effort, notice, tools.launcher, socket, message)
    try:
        result = fork_start.start(receipt, options, edges.env)
    except Refused as refusal:
        record = read_record(fork_start.record_path(directory, receipt))
        pane = record and fork_start.pane_of(record, edges.env)
        if refusal.code == "start_failed" and pane and pane.dead:
            raise did_not_start(agent, str(socket), pane) from None
        raise
    place = str(socket), f"={result['tmux_session']}"
    return Opened(place, f"Fork of {agent}. {old}", binary("tmux", edges.env))


def open_again(agent: str, directory: Path, edges: Edges) -> Opened | None:
    try:
        found = running_fork(directory, agent, edges.env)
    except ANSWER_ERRORS:
        raise Stop(
            REFUSED,
            "whether an earlier fork of it still runs cannot be told; --new makes another one",
        ) from None
    if found is None:
        return None
    source, socket, pane = found
    line = (
        f"Back in the fork of {agent} made at {clock_time(source.made)}. --new makes another one."
    )
    return Opened((str(socket), f"={pane.session}"), line, binary("tmux", edges.env))


def open_fork(
    agent: str, tools: Tools, edges: Edges, look: Callable[[], Original], *, new: bool
) -> Opened:
    try:
        edges = replace(edges, env=fork_start.with_tmux(edges.env, tools.launcher))
        directory = fork_start.private_directory(edges.account)
        with interruptible(), fork_start.file_lock(directory / LOCK, LOCK_SECONDS):
            if not new and (opened := open_again(agent, directory, edges)) is not None:
                return opened
            return make_fork(look(), tools, directory, edges)
    except BlockingIOError:
        raise Stop(REFUSED, "another fork is being made; try again in a moment") from None
    except Refused as refusal:
        raise Stop(CODES.get(refusal.code, REFUSED), str(refusal)) from None
    except Interrupted:
        raise Stop(
            INTERRUPTED,
            "interrupted; repeat the command, it returns to the fork if one was started",
        ) from None
