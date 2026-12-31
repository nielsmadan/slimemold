import io
import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from types import FrameType
from typing import NoReturn, Protocol
from uuid import uuid4

from slimemold.adapters.claude import claude_capture
from slimemold.adapters.codex import codex_capture
from slimemold.adapters.pi import pi_capture
from slimemold.config import service_policy
from slimemold.config.launcher_file import LauncherFile
from slimemold.config.sync import Settings, launch_operands
from slimemold.runtime.bindings import binding_store, require_binding_schema
from slimemold.runtime.events import printable
from slimemold.runtime.files import read_file, replace_file
from slimemold.runtime.layout import HOME_KEYS, Engine
from slimemold.runtime.leftover_sessions import (
    StoreChangedError,
    readable_store,
    retry_store_read,
    store_version,
)
from slimemold.runtime.process_group import signal_unreaped_group
from slimemold.runtime.self_exit import processes
from slimemold.scheduler.clock_io import child_environment
from slimemold.sessions import earlier_sessions, fork_start, launch, session_capture, terminal
from slimemold.sessions.attach_start import FAILED, INTERRUPTED, PAUSED, REFUSED, UNAVAILABLE, Stop
from slimemold.sessions.earlier_sessions import EarlierSession
from slimemold.sessions.fork_pane import read_record
from slimemold.sessions.fork_start import ForkPane, Options, Refused
from slimemold.sessions.private_terminal import binary
from slimemold.sessions.session_capture import (
    Capture,
    Ended,
    ExcludedSession,
    Locate,
    Located,
    LocatedFile,
    Reason,
)
from slimemold.sessions.terminal import Opened
from slimemold.spores.attempt_origin import unique_fields

SOURCE = ".source"
CAPTURES = "captures"
OPERATIONS = "ringleader"
LOCK = "attach.lock"
SOURCE_BYTES = 1024 * 1024
LOCK_SECONDS = 420.0
RINGLEADER_SECONDS = 180
VERIFY_SECONDS = 180
DISCARD_SECONDS = 30
EXCLUSIONS_SECONDS = 30
LOCATE_SECONDS = 30
MAX_OLDER_SESSIONS = 10
USAGE_ERROR = 2
LONG_MINUTES = 120
ENDINGS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
STOP_WAITS = ((signal.SIGINT, 2.0), (signal.SIGTERM, 1.0))
STOP_POLL_SECONDS = 0.05
KILL_WAIT_SECONDS = 5.0
REAP_WAIT_SECONDS = 0.5
READ_ERRORS = (OSError, ValueError, RecursionError)
ANSWER_ERRORS = (*READ_ERRORS, subprocess.SubprocessError)

NOTICE = """\
- A person opened this fork and sits at this terminal. Ask them directly and wait for the answer. \
Rules for working unattended do not apply here.
- Workers, reminders and messages of {original} are not yours. Leave them to {original}.
"""
MESSAGE = (
    'You are fork "{name}" of "{original}", not {original} itself, opened by the person at this '
    'terminal. Your name towards other agents is "{name}"; never join, answer or send as '
    "{original}'s handle. {age} {original} does not hear what is said here, so write down what is "
    "decided where it will find it. Reply with one short line and wait for the next message."
)
EARLIER_MESSAGE = (
    'You are fork "{name}" of "{original}", not {original} itself, opened by the person at this '
    "terminal from {which_session} (a newer session of {original} may exist). Your name towards "
    'other agents is "{name}"; never join, answer or send as {original}\'s handle. {age} '
    "{original} does not hear what is said here, so write down what is decided where it will find "
    "it. Reply with one short line and wait for the next message."
)
SUPPORTED_HARNESSES = "only agents on Claude Code, Codex and Pi can be forked"
EXCLUDED_MESSAGE = "this session is on Ringleader's exclusion list and cannot be forked"
BUSY_MESSAGE = "Ringleader's registry is busy; run the command again in a moment"
HARNESS_MISMATCH = (
    "its config names another harness than its running session; try again after its next restart"
)
ADVICE = {
    Reason.NOT_RUNNING: "start it with `slimemold attach {agent}`",
    Reason.NOT_CLAUDE: HARNESS_MISMATCH,
    Reason.NOT_CODEX: HARNESS_MISMATCH,
    Reason.NOT_PI: HARNESS_MISMATCH,
    Reason.COMPRESSED_PART: "a fresh session after restarting it can be forked",
    Reason.UNVERIFIED: "check that hooklinesinker and Bellhop agree on the session, then try again",
    Reason.TRANSCRIPT_PATH: "it can be forked again after its next restart",
    Reason.UNREADABLE_ROW: "it can be forked again after its next restart",
    Reason.BROKEN_CHAIN: "it can be forked again after its next restart",
    Reason.NO_COMPLETED_TURN: (
        "it has not answered yet, or its session file is gone — "
        "try again once it has answered for the first time"
    ),
    Reason.UNANSWERED_TOOL_CALL: "try again once it has finished a turn",
    Reason.TOO_LARGE: "a conversation over 128 MiB cannot be forked",
    Reason.SESSION_CHANGED: "try again",
    Reason.TRANSCRIPT_CHANGED: "try again",
    Reason.COPY_FAILED: "try again",
}
MESSAGE_ADVICE = {
    codex_capture.SQLITE_HOME_MESSAGE: (
        "remove sqlite_home and unset CODEX_SQLITE_HOME to use the database in the Codex home"
    ),
    codex_capture.NEWER_DB_MESSAGE: "update Slime Mold",
    codex_capture.UNINITIALIZED_HOME_MESSAGE: "",
    codex_capture.MISSING_PROVIDER_MESSAGE: "it can be forked again after its next restart",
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
FATAL_CAPTURE_REASONS = frozenset({Reason.DESTINATION})
FATAL_CAPTURE_MESSAGES = frozenset(
    {codex_capture.SQLITE_HOME_MESSAGE, codex_capture.NEWER_DB_MESSAGE}
)
LOCATE_STATES = frozenset({"live", "archived", "deleted", "excluded", "unknown"})
RECEIPT_HOME_KEYS = {
    "claude-code": HOME_KEYS["claude"],
    "codex": HOME_KEYS["codex"],
    "pi": HOME_KEYS["pi"],
}


# subprocess.run leaves its child unreaped when it sees a KeyboardInterrupt.
class Interrupted(BaseException):
    pass


class CaptureModule(Protocol):
    def capture(  # noqa: PLR0913
        self,
        agent: str,
        parent: Path,
        homes: Mapping[str, Path],
        *,
        env: Mapping[str, str],
        run: terminal.Run,
        allow: Callable[[str, Path], None],
    ) -> Capture: ...

    def capture_ended(  # noqa: PLR0913
        self,
        ended: Ended,
        parent: Path,
        homes: Iterable[Path],
        *,
        env: Mapping[str, str],
        allow: Callable[[str, Path], None],
        locate: Locate,
    ) -> Capture: ...


@dataclass(frozen=True)
class AttachHarness:
    spec: fork_start.HarnessSpec
    display: str
    parse_target: Callable[[str], tuple[str, str]]
    capture_module: CaptureModule
    provider_for: Callable[["Original", Capture], str]


def _original_provider(original: "Original", _source: Capture) -> str:
    return original.provider


def _claude_target(raw: str) -> tuple[str, str]:
    if not raw:
        raise ValueError("empty model")
    return "anthropic", raw


def _codex_target(raw: str) -> tuple[str, str]:
    spec = fork_start.LAUNCHER_HARNESSES["codex"]
    if not spec.valid_model(raw):
        raise ValueError("expected model")
    return "", raw


def _codex_provider(_original: "Original", source: Capture) -> str:
    spec = fork_start.LAUNCHER_HARNESSES["codex"]
    if source.provider is None or not spec.valid_provider(source.provider):
        raise Stop(REFUSED, codex_capture.MISSING_PROVIDER_MESSAGE)
    return source.provider


def _pi_target(raw: str) -> tuple[str, str]:
    provider, sep, model = raw.partition("/")
    spec = fork_start.LAUNCHER_HARNESSES["pi"]
    if not sep or not spec.valid_provider(provider) or not spec.valid_model(model):
        raise ValueError("expected provider/model")
    return provider, model


HARNESSES: Mapping[str, AttachHarness] = {
    "claude": AttachHarness(
        spec=fork_start.LAUNCHER_HARNESSES["claude"],
        display="Claude Code",
        parse_target=_claude_target,
        capture_module=claude_capture,
        provider_for=_original_provider,
    ),
    "codex": AttachHarness(
        spec=fork_start.LAUNCHER_HARNESSES["codex"],
        display="Codex",
        parse_target=_codex_target,
        capture_module=codex_capture,
        provider_for=_codex_provider,
    ),
    "pi": AttachHarness(
        spec=fork_start.LAUNCHER_HARNESSES["pi"],
        display="Pi",
        parse_target=_pi_target,
        capture_module=pi_capture,
        provider_for=_original_provider,
    ),
}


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
    harness: str = "claude"
    provider: str = "anthropic"
    codex_sqlite_home: str = ""
    engines: tuple[Engine, ...] = ()
    reserved: tuple[str, ...] = ()


@dataclass(frozen=True)
class _LiveFallback:
    why: str
    refusal_head: str
    advice: str = ""
    say_none_found: bool = False


@dataclass
class Skipped:
    excluded: int = 0
    unsupported: Counter[str] = field(default_factory=Counter)
    no_engine: Counter[str] = field(default_factory=Counter)
    unusable: Counter[str] = field(default_factory=Counter)

    def notes(self) -> list[str]:
        items: list[str] = []
        if self.excluded:
            noun = "session" if self.excluded == 1 else "sessions"
            items.append(f"{self.excluded} excluded {noun}")
        for harness, count in sorted(self.unsupported.items()):
            noun = "session" if count == 1 else "sessions"
            items.append(f"{count} {noun} on {harness}")
        for harness, count in sorted(self.no_engine.items()):
            noun = "session" if count == 1 else "sessions"
            items.append(f"{count} {noun} on {harness} with no engine in definition")
        for label, count in sorted(self.unusable.items()):
            noun = "session" if count == 1 else "sessions"
            items.append(f"{count} {noun} {label}")
        return items

    def total(self) -> int:
        return (
            self.excluded
            + sum(self.unsupported.values())
            + sum(self.no_engine.values())
            + sum(self.unusable.values())
        )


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


def _bellhop_codex_sqlite_home(entry: Mapping[str, object]) -> str:
    if "env" not in entry:
        return ""
    raw_env = entry["env"]
    if not isinstance(raw_env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()
    ):
        raise TypeError("env must be a string table")
    value = raw_env.get("CODEX_SQLITE_HOME", "")
    return value if isinstance(value, str) else ""


def original(
    agent: str,
    bellhop_config: Path,
    *,
    engines: tuple[Engine, ...] = (),
    side: bool = False,
) -> Original:
    try:
        entry = tomllib.loads(bellhop_config.read_text(encoding="utf-8"))["agents"][agent]
        harness = entry["harness"]
        if not isinstance(harness, str):
            raise TypeError("harness must be a string")
        codex_sqlite_home = _bellhop_codex_sqlite_home(entry)
        if harness not in HARNESSES:
            if side or not any(item.harness in HARNESSES for item in engines):
                action = (
                    "only agents on Claude Code, Codex and Pi can open a side session"
                    if side
                    else SUPPORTED_HARNESSES
                )
                raise Stop(REFUSED, f"it runs on {harness}, and {action}")
            _, _, prompt_raw = launch_operands(entry["command"])
            return Original(
                agent,
                "",
                "",
                Path(prompt_raw),
                service_policy.expand_account_home(entry["cwd"]),
                harness,
                "",
                codex_sqlite_home,
                engines,
            )
        attach_harness = HARNESSES[harness]
        raw_model, effort, prompt = launch_operands(entry["command"])
        provider, model = attach_harness.parse_target(raw_model)
        found = Original(
            agent,
            model,
            effort,
            Path(prompt),
            service_policy.expand_account_home(entry["cwd"]),
            harness,
            provider,
            codex_sqlite_home,
            engines,
        )
    except (OSError, ValueError, LookupError, TypeError):
        raise Stop(
            REFUSED, "its entry in Bellhop's config has no usable start command; run slimemold sync"
        ) from None
    if effort not in attach_harness.spec.efforts:
        if harness == "codex" and effort == "persistent":
            noun = "side session" if side else "fork"
            raise Stop(
                REFUSED,
                f"its effort in Bellhop's config is persistent, which is not allowed for a Codex "
                f"{noun} because it lets the {noun} work on by itself",
            )
        raise Stop(
            REFUSED,
            f"its effort in Bellhop's config is not one of {attach_harness.spec.label}'s: {effort}",
        )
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


def original_for_harness(base: Original, harness: str) -> tuple[Original | None, str]:
    if harness == base.harness:
        return base, ""
    if harness not in HARNESSES:
        return None, f"on {harness}"
    engine = next((item for item in base.engines if item.harness == harness), None)
    if engine is None:
        return None, "no_engine"
    attach_harness = HARNESSES[harness]
    try:
        provider, model = attach_harness.parse_target(engine.model)
    except ValueError:
        return None, "with an unusable model"
    if engine.effort not in attach_harness.spec.efforts:
        issue = (
            "with persistent Codex effort"
            if harness == "codex" and engine.effort == "persistent"
            else f"with unsupported {attach_harness.spec.label} effort"
        )
        return None, issue
    return (
        Original(
            base.agent,
            model,
            engine.effort,
            base.prompt,
            base.cwd,
            harness,
            provider,
            base.codex_sqlite_home if harness == "codex" else "",
            base.engines,
        ),
        "",
    )


def _is_fatal_capture(refusal: session_capture.Refused) -> bool:
    return refusal.reason in FATAL_CAPTURE_REASONS or str(refusal) in FATAL_CAPTURE_MESSAGES


def _capture_advice(refusal: session_capture.Refused, agent: str) -> str:
    text = str(refusal)
    if text in MESSAGE_ADVICE:
        return MESSAGE_ADVICE[text]
    return ADVICE.get(refusal.reason, "").format(agent=agent)


def _capture_stop(refusal: session_capture.Refused, agent: str) -> Stop:
    advice = _capture_advice(refusal, agent)
    return Stop(REFUSED, f"{refusal}{'; ' if advice else ''}{advice}")


def _live_why(agent: str, refusal: session_capture.Refused) -> str:
    reasons = {
        Reason.NOT_RUNNING: f"{agent} is not running",
        Reason.NO_COMPLETED_TURN: f"{agent} has not completed a turn yet",
        Reason.UNANSWERED_TOOL_CALL: f"{agent} has an unanswered tool call",
        Reason.UNVERIFIED: f"{agent} is still starting or could not be verified",
        Reason.REPORTER_PROBLEMS: (
            f"{agent}'s live session could not be verified (hooklinesinker reported problems)"
        ),
        Reason.SESSION_CHANGED: f"{agent}'s running session ended or changed during the copy",
        Reason.TRANSCRIPT_CHANGED: f"{agent}'s transcript changed during the copy",
        Reason.TOO_LARGE: f"{agent}'s running conversation is too large to copy",
        Reason.COMPRESSED_PART: f"{agent}'s running conversation has a compressed part",
        Reason.NOT_CLAUDE: f"{agent} is running on another harness",
        Reason.NOT_CODEX: f"{agent} is running on another harness",
        Reason.NOT_PI: f"{agent} is running on another harness",
    }
    return reasons.get(refusal.reason, f"{agent}'s running session could not be copied ({refusal})")


def _skip_label(refusal: session_capture.Refused) -> str:
    labels = {
        Reason.NO_COMPLETED_TURN: "without a completed turn",
        Reason.UNANSWERED_TOOL_CALL: "with an unanswered tool call",
        Reason.TOO_LARGE: "over 128 MiB",
        Reason.COMPRESSED_PART: "with a compressed part",
        Reason.SESSION_CHANGED: "that came back to life during the copy",
        Reason.TRANSCRIPT_CHANGED: "whose transcript changed during the copy",
        Reason.UNREADABLE_ROW: "with an unreadable transcript",
        Reason.BROKEN_CHAIN: "with a broken entry chain",
        Reason.TRANSCRIPT_PATH: "without a usable transcript",
        Reason.COPY_FAILED: "that could not be copied",
    }
    return labels.get(refusal.reason, "that could not be copied")


def _prepare_captures_dir(directory: Path) -> Path:
    folder = directory / CAPTURES
    folder.mkdir(mode=0o700, exist_ok=True)
    for left in folder.glob("slimemold-fork-*"):
        shutil.rmtree(left)
    return folder


def captured(
    original: Original,
    file: LauncherFile,
    directory: Path,
    ringleader: "Ringleader",
    edges: Edges,
) -> Capture:
    folder = _prepare_captures_dir(directory)
    homes = {name: profile.home for name, profile in file.harnesses.items()}
    harness = HARNESSES[original.harness]
    allow = partial(ringleader.check_excluded, harness.spec.receipt_harness)
    return harness.capture_module.capture(
        original.agent, folder, homes, env=edges.env, run=edges.run, allow=allow
    )


@contextmanager
def _exclusive_reaping() -> Iterator[None]:
    previous = signal.getsignal(signal.SIGCHLD)
    if previous == signal.SIG_DFL:
        yield
        return
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    except ValueError as exc:
        raise OSError("cannot establish exclusive child reaping") from exc
    try:
        yield
    finally:
        signal.signal(signal.SIGCHLD, previous)


def _direct_child_exited(pid: int) -> bool | None:
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
    except ChildProcessError:
        return None


def _parse_pid_pgid(line: str) -> tuple[int, int] | None:
    match line.split():
        case [raw_pid, raw_pgid]:
            try:
                return int(raw_pid), int(raw_pgid)
            except ValueError:
                return None
        case _:
            return None


def _ps_other_group_member(pid: int, deadline: float) -> bool | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        report = subprocess.run(
            ["/bin/ps", "-axo", "pid=,pgid="],
            env={"LC_ALL": "C"},
            capture_output=True,
            check=True,
            text=True,
            timeout=remaining,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    saw_row = False
    for line in report.stdout.splitlines():
        if time.monotonic() >= deadline:
            return None
        if not line.strip():
            continue
        parsed = _parse_pid_pgid(line)
        if parsed is None:
            return None
        member, pgid = parsed
        saw_row = True
        if member > 0 and member != pid and pgid == pid:
            return True
    return False if saw_row and time.monotonic() < deadline else None


def _other_members_alive(pid: int, deadline: float) -> bool | None:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        if sys.platform == "darwin":
            return False
    else:
        if sys.platform == "darwin":
            return True
    return _ps_other_group_member(pid, deadline)


def _wait_group_exit(pid: int, deadline: float) -> tuple[bool, bool]:
    while True:
        exited = _direct_child_exited(pid)
        if exited is None:
            return False, False
        if exited and _other_members_alive(pid, deadline) is False:
            return True, True
        left = deadline - time.monotonic()
        if left <= 0:
            return False, True
        time.sleep(min(STOP_POLL_SECONDS, left))


def _initial_group_state(pid: int, deadline: float) -> tuple[bool, bool]:
    exited = _direct_child_exited(pid)
    if exited is None:
        return False, False
    if not exited:
        return False, True
    probe_deadline = min(deadline, time.monotonic() + STOP_POLL_SECONDS)
    return _other_members_alive(pid, probe_deadline) is False, True


def _finish_stop_process_group(
    process: subprocess.Popen[bytes], *, owned: bool, stopped: bool
) -> None:
    if not owned:
        return
    reap_deadline = time.monotonic() + REAP_WAIT_SECONDS
    if not stopped:
        reap_deadline = time.monotonic() + KILL_WAIT_SECONDS
        if signal_unreaped_group(process.pid, signal.SIGKILL):
            _, owned = _wait_group_exit(process.pid, reap_deadline)
        else:
            owned = False
    if owned and process.returncode is None:
        with suppress(ChildProcessError, subprocess.TimeoutExpired):
            process.wait(timeout=max(0.0, reap_deadline - time.monotonic()))


def stop_process_group(process: subprocess.Popen[bytes]) -> None:
    if process.returncode is not None or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        return
    owned = True
    stopped = False
    try:
        for index, (signum, wait) in enumerate(STOP_WAITS):
            stage_deadline = time.monotonic() + max(0.0, wait)
            if index == 0:
                stopped, owned = _initial_group_state(process.pid, stage_deadline)
                if stopped or not owned:
                    return
            if not signal_unreaped_group(process.pid, signum):
                owned = False
                return
            stopped, owned = _wait_group_exit(process.pid, stage_deadline)
            if stopped or not owned:
                return
    finally:
        _finish_stop_process_group(process, owned=owned, stopped=stopped)


def _kill_and_wait(process: subprocess.Popen[bytes]) -> None:
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        process.kill()
    process.wait()


def _run_deferring_interrupts(
    argv: tuple[str, ...],
    *,
    timeout: float,
    env: Mapping[str, str],
    stop: Callable[[subprocess.Popen[bytes]], None],
) -> subprocess.CompletedProcess[bytes]:
    def note(signum: int, frame: FrameType | None) -> None:
        noted.append((signum, frame))

    with _exclusive_reaping():
        noted: list[tuple[int, FrameType | None]] = []
        process: subprocess.Popen[bytes] | None = None
        try:
            deferred = [name for name in ENDINGS if signal.getsignal(name) is interrupt]
            for name in deferred:
                signal.signal(name, note)
            try:
                process = subprocess.Popen(
                    argv,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            finally:
                for name in deferred:
                    signal.signal(name, interrupt)
                if noted:
                    interrupt(*noted[0])
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            if process is not None:
                stop(process)
            raise
        finally:
            if process is not None:
                for stream in (process.stdout, process.stderr, process.stdin):
                    if stream is not None:
                        with suppress(OSError):
                            stream.close()
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


@dataclass(frozen=True)
class Ringleader:
    program: str
    verified: Path
    operations: Path
    env: Mapping[str, str]

    def ask_status(
        self, action: str, operation: str, *args: str, timeout: float
    ) -> tuple[int, dict[str, object]]:
        named = ("--operations", str(self.operations), "--operation-id", operation)
        done = _run_deferring_interrupts(
            (self.program, "session", action, *named, *args),
            timeout=timeout,
            env=self.env,
            stop=_kill_and_wait,
        )
        match json.loads(done.stdout, object_pairs_hook=unique_fields):
            case dict(answer):
                return done.returncode, answer
            case _:
                raise ValueError("not a Ringleader answer")

    def ask(self, action: str, operation: str, *args: str, timeout: float) -> dict[str, object]:
        return self.ask_status(action, operation, *args, timeout=timeout)[1]

    def settle(self, operation: str) -> dict[str, object]:
        try:
            return self.ask("fork-checkpoint-discard", operation, timeout=DISCARD_SECONDS)
        except ANSWER_ERRORS:
            return {}

    def _run(
        self,
        argv: tuple[str, ...],
        *,
        timeout: float,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        return _run_deferring_interrupts(
            argv,
            timeout=timeout,
            env=self.env if env is None else env,
            stop=stop_process_group,
        )

    def verify_args(self, agent: str) -> tuple[str, ...]:
        return ("doctor", "--verify-conversion", agent, "--verified", str(self.verified))

    def verify_command(self, agent: str) -> str:
        return shlex.join(
            ("env", f"PATH={self.env['PATH']}", self.program, *self.verify_args(agent))
        )

    def verify(self, agent: str, *, timeout: float) -> subprocess.CompletedProcess[bytes]:
        return self._run((self.program, *self.verify_args(agent)), timeout=timeout)

    def check_excluded(
        self,
        agent: str,
        session_id: str,
        transcript: Path,
        *,
        on_excluded: Callable[[], NoReturn] | None = None,
    ) -> None:
        qualified = f"{agent}:{session_id}"
        try:
            done = self._run(
                (
                    self.program,
                    "data",
                    "exclusions",
                    "--check",
                    qualified,
                    "--path",
                    str(transcript),
                    "--json",
                ),
                timeout=EXCLUSIONS_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise Stop(
                REFUSED,
                f"Ringleader's exclusion check timed out after {EXCLUSIONS_SECONDS:g}s; "
                "nothing was opened",
            ) from None
        except OSError:
            raise Stop(
                REFUSED, "Ringleader could not check its exclusion list; nothing was opened"
            ) from None
        if done.returncode == 0:
            try:
                answer = json.loads(done.stdout, object_pairs_hook=unique_fields)
            except (ValueError, RecursionError):
                answer = None
            match answer:
                case {
                    "version": 1,
                    "kind": "session_exclusion_check",
                    "session": str(seen),
                    "excluded": bool(excluded),
                } if (
                    type(answer["version"]) is int
                    and type(answer["excluded"]) is bool
                    and seen == qualified
                ):
                    if excluded:
                        if on_excluded is not None:
                            on_excluded()
                        raise Stop(REFUSED, EXCLUDED_MESSAGE)
                    return
            raise Stop(
                REFUSED,
                "Ringleader gave no usable answer to the exclusion check; nothing was opened",
            )
        if done.returncode == USAGE_ERROR:
            try:
                help_done = self._run(
                    (self.program, "data", "exclusions", "--help"),
                    timeout=EXCLUSIONS_SECONDS,
                )
            except (subprocess.TimeoutExpired, OSError):
                raise Stop(
                    REFUSED, "Ringleader could not check its exclusion list; nothing was opened"
                ) from None
            help_text = (help_done.stdout + help_done.stderr).decode("utf-8", errors="replace")
            if help_done.returncode == 0 and "--check" not in help_text:
                return
            raise Stop(REFUSED, "Ringleader refused the exclusion check; nothing was opened")
        if detail := _exclusion_error(done.stdout):
            raise Stop(REFUSED, f"Ringleader could not check its exclusion list: {detail}")
        raise Stop(REFUSED, "Ringleader could not check its exclusion list; nothing was opened")

    def locate_session(
        self,
        source_agent: str,
        session_id: str,
        home: Path,
        *,
        exact_session: bool = True,
    ) -> Located | None:
        home_var = RECEIPT_HOME_KEYS[source_agent]
        locate_env = {**self.env, home_var: str(home)}
        try:
            done = self._run(
                (self.program, "session", "locate", "--source", source_agent, session_id, "--json"),
                timeout=LOCATE_SECONDS,
                env=locate_env,
            )
        except subprocess.TimeoutExpired:
            raise Stop(
                REFUSED,
                f"Ringleader's session lookup timed out after {LOCATE_SECONDS:g}s; "
                "nothing was opened",
            ) from None
        except OSError:
            raise Stop(
                REFUSED, "Ringleader could not locate the session; nothing was opened"
            ) from None
        if done.returncode == USAGE_ERROR:
            return None
        if done.returncode == 0:
            return _parse_location(done.stdout, source_agent, session_id, exact_session)
        if detail := _exclusion_error(done.stdout):
            raise Stop(REFUSED, f"Ringleader could not locate the session: {detail}")
        raise Stop(REFUSED, "Ringleader could not locate the session; nothing was opened")


def _parse_location(
    stdout: bytes, source_agent: str, session_id: str, exact_session: bool
) -> Located:
    try:
        answer = json.loads(stdout, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        answer = None
    if not isinstance(answer, dict):
        raise Stop(
            REFUSED,
            "Ringleader gave no usable answer when locating the session; nothing was opened",
        )
    version = answer.get("version")
    kind = answer.get("kind")
    seen = answer.get("session")
    state = answer.get("state")
    archived_at = answer.get("archivedAt")
    raw_files = answer.get("files")
    expected = f"{source_agent}:{session_id}"
    session_ok = isinstance(seen, str) and (
        seen == expected if exact_session else seen.startswith(f"{source_agent}:")
    )
    if not (
        type(version) is int
        and version == 1
        and kind == "session_location"
        and session_ok
        and isinstance(state, str)
        and state in LOCATE_STATES
        and (archived_at is None or isinstance(archived_at, str))
        and isinstance(raw_files, list)
    ):
        raise Stop(
            REFUSED,
            "Ringleader gave no usable answer when locating the session; nothing was opened",
        )
    files: list[LocatedFile] = []
    for entry in raw_files:
        if (
            not isinstance(entry, dict)
            or not isinstance(path := entry.get("path"), str)
            or not path
            or not isinstance(place := entry.get("place"), str)
            or place not in ("live", "archive")
        ):
            raise Stop(
                REFUSED,
                "Ringleader gave no usable answer when locating the session; nothing was opened",
            )
        raw_thread = entry.get("threadId")
        raw_rollout = entry.get("rolloutId")
        thread_id = raw_thread if isinstance(raw_thread, str) and raw_thread else None
        rollout_id = raw_rollout if isinstance(raw_rollout, str) and raw_rollout else None
        files.append(LocatedFile(Path(path), place, thread_id, rollout_id))
    return Located(state, tuple(files), archived_at)


def _exclusion_error(stdout: bytes) -> str:
    try:
        answer = json.loads(stdout, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return ""
    match answer:
        case {"version": 1, "kind": "error", "message": str(message)} if (
            type(answer["version"]) is int and message.strip()
        ):
            return printable(message)
    return ""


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
    # Ringleader must check the harness the fork will run, not one the caller's PATH has first.
    rl_env = {**child_environment(env), "PATH": path}
    if "CODEX_SQLITE_HOME" in env:
        rl_env["CODEX_SQLITE_HOME"] = env["CODEX_SQLITE_HOME"]
    return Ringleader(program, tools.verified, operations, rl_env)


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


def verify_warning(done: subprocess.CompletedProcess[bytes]) -> str | None:
    stdout = verify_lines(done.stdout)
    warnings = [text for line in stdout if line.startswith("! ") and (text := line[2:].strip())]
    return printable(warnings[-1]) if warnings else None


def verify_failure(done: subprocess.CompletedProcess[bytes]) -> str | None:
    if done.returncode == 0:
        return None
    stdout = verify_lines(done.stdout)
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


def verify_harness(ringleader: Ringleader, harness: AttachHarness) -> str | None:
    agent = harness.spec.launcher_harness
    command = ringleader.verify_command(agent)
    try:
        done = ringleader.verify(agent, timeout=VERIFY_SECONDS)
    except subprocess.TimeoutExpired:
        raise Stop(
            REFUSED,
            f"Ringleader's check of the installed {harness.display} timed out after "
            f"{VERIFY_SECONDS:g}s; run `{command}`",
        ) from None
    except OSError as exc:
        raise Stop(
            REFUSED,
            f"Ringleader could not verify the installed {harness.display} ({printable(exc)}); "
            f"run `{command}`",
        ) from None
    if (reason := verify_failure(done)) is not None:
        raise Stop(
            REFUSED,
            f"Ringleader could not verify the installed {harness.display} ({reason}); "
            f"run `{command}`",
        )
    return verify_warning(done)


def _ask_fork(  # noqa: PLR0913
    operation: str,
    source: Capture,
    original: Original,
    home: Path,
    ringleader: Ringleader,
    *,
    title: str | None = None,
) -> tuple[dict[str, object], str | None]:
    harness = HARNESSES[original.harness]
    base_args = (
        *(
            "--source-agent",
            harness.spec.launcher_harness,
            "--source-home",
            str(source.path.parent),
        ),
        *("--source-file", source.path.name, "--source-id", source.session_id),
        *("--source-sha256", source.sha256, "--destination-home", str(home)),
        *("--destination-cwd", str(original.cwd.resolve())),
        *("--destination-provider", original.provider, "--destination-model", original.model),
        *("--verified", str(ringleader.verified)),
    )
    title_args = (f"--title={title}",) if title is not None else ()
    try:
        code, answer = ringleader.ask_status(
            "fork-checkpoint", operation, *base_args, *title_args, timeout=RINGLEADER_SECONDS
        )
        if title is not None and code == USAGE_ERROR and error_of(answer)[0] == "invalid_request":
            _, answer = ringleader.ask_status(
                "fork-checkpoint", operation, *base_args, timeout=RINGLEADER_SECONDS
            )
            return answer, None
        return answer, title
    except Interrupted:
        ringleader.settle(operation)
        raise
    except ANSWER_ERRORS:
        answer = ringleader.settle(operation)
        if answer.get("status") != "already_created":
            raise Stop(FAILED, "Ringleader gave no usable answer; try again") from None
        return answer, title


def request_fork(
    source: Capture,
    original: Original,
    home: Path,
    ringleader: Ringleader,
    *,
    title: str | None = None,
) -> tuple[str, dict[str, object], str | None]:
    operation = uuid4().hex
    answer, used_title = _ask_fork(operation, source, original, home, ringleader, title=title)
    if answer.get("status") not in {"created", "already_created"}:
        code, _ = error_of(answer)
        if code == "registry_busy":
            answer, used_title = _ask_fork(
                operation, source, original, home, ringleader, title=used_title
            )
    return operation, answer, used_title


def _fork_refusal(answer: Mapping[str, object], warning: str | None = None) -> Stop:
    code, _ = error_of(answer)
    if code == "excluded_session":
        return Stop(REFUSED, EXCLUDED_MESSAGE)
    if code == "registry_busy":
        return Stop(REFUSED, BUSY_MESSAGE)
    reason = refusal_of(answer)
    if warning:
        reason = f"{reason}; {warning}"
    return Stop(REFUSED, reason)


def forked(  # noqa: PLR0913
    source: Capture,
    original: Original,
    home: Path,
    ringleader: Ringleader,
    say: Callable[[str], None],
    *,
    title: str | None = None,
) -> dict[str, object]:
    harness = HARNESSES[original.harness]
    resolved = replace(original, provider=harness.provider_for(original, source))
    ringleader.operations.mkdir(mode=0o700, exist_ok=True)
    operation, answer, used_title = request_fork(source, resolved, home, ringleader, title=title)
    if answer.get("status") in {"created", "already_created"}:
        return answer
    ringleader.settle(operation)
    code, _ = error_of(answer)
    if code not in UNVERIFIED_WRITER:
        raise _fork_refusal(answer)
    say(f"slimemold attach: verifying {harness.display} with Ringleader")
    warning = verify_harness(ringleader, harness)
    operation, answer, _ = request_fork(source, resolved, home, ringleader, title=used_title)
    if answer.get("status") in {"created", "already_created"}:
        return answer
    ringleader.settle(operation)
    raise _fork_refusal(answer, warning)


def _standing_role(original: Original) -> str:
    try:
        return fork_start.standing_text(original.prompt).rstrip()
    except Refused:
        raise Stop(
            REFUSED, f"its prompt file {original.prompt} cannot be read; run slimemold sync"
        ) from None


def _all_binding_sockets(store: Path, *, retry: bool = False) -> dict[str, tuple[str, Path | None]]:
    def read() -> list[tuple[object, object, object]]:
        with readable_store(store) as (source, readable, immutable):
            uri = readable.absolute().as_uri() + (
                "?mode=ro&immutable=1" if immutable else "?mode=ro"
            )
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("PRAGMA query_only = ON")
                require_binding_schema(db)
                found = db.execute("SELECT agent, state, tmux_target FROM bindings").fetchall()
            if store_version(store) != source:
                raise StoreChangedError("Bellhop database changed while it was read")
        return found

    found = retry_store_read(read) if retry else read()
    result: dict[str, tuple[str, Path | None]] = {}
    for row_agent, state, raw_target in found:
        if not isinstance(row_agent, str) or not isinstance(state, str) or row_agent in result:
            raise ValueError("unexpected Bellhop binding")
        place = terminal.target(raw_target)
        sock = (
            Path(place.socket).resolve()
            if place is not None and Path(place.socket).is_absolute()
            else None
        )
        result[row_agent] = (state, sock)
    return result


def _server_runs(socket: Path, env: Mapping[str, str]) -> bool:
    try:
        return fork_start.running_server(socket, env) is not None
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def original_socket(agent: str, env: Mapping[str, str], *, kind: str = "fork") -> Path:
    try:
        rows = _all_binding_sockets(binding_store(env))
    except (OSError, ValueError, sqlite3.Error):
        raise Stop(
            REFUSED,
            f"no running tmux server was found for {agent}; {ADVICE[Reason.NOT_RUNNING].format(agent=agent)}",
        ) from None
    mine = rows.get(agent)
    other_live = {
        sock
        for name, (state, sock) in rows.items()
        if name != agent and state == "live" and sock is not None
    }
    if mine is not None and mine[0] == "live":
        if mine[1] is None:
            raise Stop(
                REFUSED,
                f"Bellhop records no tmux pane for its session; a {kind} opens beside it, so "
                f"restart it with `slimemold restart {agent} --apply` first",
            )
        if _server_runs(mine[1], env):
            return mine[1]
        if len(other_live) == 1:
            only = next(iter(other_live))
            if _server_runs(only, env):
                return only
        return mine[1]
    if mine is not None and mine[1] is not None and _server_runs(mine[1], env):
        return mine[1]
    if len(other_live) == 1:
        only = next(iter(other_live))
        if _server_runs(only, env):
            return only
    if len(other_live) > 1:
        raise Stop(
            REFUSED,
            f"{agent} has no running tmux server, and the other live agents use more than one "
            f"tmux server; {ADVICE[Reason.NOT_RUNNING].format(agent=agent)}",
        )
    raise Stop(
        REFUSED,
        f"no running tmux server was found for {agent}; {ADVICE[Reason.NOT_RUNNING].format(agent=agent)}",
    )


def _live_binding_harness(agent: str, env: Mapping[str, str]) -> str | None:
    store_path = binding_store(env)
    if not os.path.lexists(store_path):
        return None
    try:
        binding = terminal.bound_sessions(store_path).get(agent)
    except (OSError, ValueError, sqlite3.Error):
        return None
    if binding is None:
        return None
    try:
        table = processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return binding.harness
    if terminal.process_ended(binding, table, os.getpid()):
        return None
    return binding.harness


def _raise_excluded() -> NoReturn:
    raise ExcludedSession


def _codex_sqlite_home(original: Original, file: LauncherFile, env: Mapping[str, str]) -> str:
    if original.harness != "codex":
        return ""
    sources = (
        env.get("CODEX_SQLITE_HOME", ""),
        file.env.get("CODEX_SQLITE_HOME", ""),
        file.harnesses["codex"].env.get("CODEX_SQLITE_HOME", ""),
        original.codex_sqlite_home,
    )
    return next((value.strip() for value in sources if value.strip()), "")


@dataclass(frozen=True)
class _ForkContext:
    file: LauncherFile
    tools: Tools
    directory: Path
    socket: Path
    edges: Edges
    ringleaders: dict[str, tuple[Ringleader, Edges]]
    reserve_name: Callable[[], str]


def _ringleader_for(target: Original, ctx: _ForkContext) -> tuple[Ringleader, Edges]:
    if target.harness in ctx.ringleaders:
        return ctx.ringleaders[target.harness]
    if target.harness not in ctx.file.harnesses:
        raise Stop(
            REFUSED, f"the launcher file {ctx.tools.launcher} has no [{target.harness}] table"
        )
    home = ctx.file.harnesses[target.harness].home.resolve()
    path = fork_start.launch_path(
        ctx.tools.launcher, ctx.socket, home, ctx.edges.env, target.harness
    )
    sqlite_home = _codex_sqlite_home(target, ctx.file, ctx.edges.env)
    fork_edges = (
        replace(ctx.edges, env={**ctx.edges.env, "CODEX_SQLITE_HOME": sqlite_home})
        if sqlite_home
        else ctx.edges
    )
    ringleader = find_ringleader(ctx.tools, ctx.directory / OPERATIONS, fork_edges.env, path)
    ctx.ringleaders[target.harness] = (ringleader, fork_edges)
    return ringleader, fork_edges


def _fallback_from_refusal(agent: str, refusal: session_capture.Refused) -> _LiveFallback:
    return _LiveFallback(
        why=_live_why(agent, refusal),
        refusal_head=str(refusal),
        advice=_capture_advice(refusal, agent),
        say_none_found=refusal.reason == Reason.NOT_RUNNING,
    )


def _unsupported_fallback(agent: str, harness: str) -> _LiveFallback:
    return _LiveFallback(
        why=f"{agent}'s sessions on {harness} cannot be copied",
        refusal_head=f"it runs on {harness}, and {SUPPORTED_HARNESSES}",
    )


def _mismatch_fallback(original: Original, running_harness: str) -> _LiveFallback:
    wrong_reasons = {
        "claude": Reason.NOT_CLAUDE,
        "codex": Reason.NOT_CODEX,
        "pi": Reason.NOT_PI,
    }
    if original.harness in wrong_reasons:
        return _fallback_from_refusal(
            original.agent, session_capture.Refused(wrong_reasons[original.harness])
        )
    return _LiveFallback(
        why=f"{original.agent} is running on {running_harness} without an engine in its definition",
        refusal_head=f"the agent is running on {running_harness}",
        advice=HARNESS_MISMATCH,
    )


def _earlier_status_line(
    fallback: _LiveFallback, candidate: EarlierSession, skipped: Skipped
) -> tuple[str, str]:
    which = "its previous session" if skipped.total() == 0 else "an earlier session"
    ended_clause = (
        f", which ended at {clock_time(candidate.ended_at)}"
        if candidate.ended_at is not None
        else ""
    )
    notes = skipped.notes()
    skipped_clause = f" (skipped {', '.join(notes)})" if notes else ""
    line = f"slimemold attach: {fallback.why}; copying {which}{ended_clause}{skipped_clause}"
    return which, line


def _none_left_stop(fallback: _LiveFallback, skipped: Skipped, *, tried: int) -> Stop:
    suffix = f"; {fallback.advice}" if fallback.advice else ""
    if tried == 0 and skipped.total() == 0:
        if fallback.say_none_found:
            return Stop(
                REFUSED, f"{fallback.refusal_head}, and no earlier session was found{suffix}"
            )
        return Stop(REFUSED, f"{fallback.refusal_head}{suffix}")
    if tried == 0 and not fallback.advice:
        return Stop(REFUSED, fallback.refusal_head)
    checked = tried if tried > 0 else skipped.total()
    noun = "session" if checked == 1 else "sessions"
    details = ", ".join(skipped.notes())
    detail_clause = f" ({details})" if details else ""
    return Stop(
        REFUSED,
        f"{fallback.refusal_head}, and none of the {checked} earlier {noun} could be copied"
        f"{detail_clause}{suffix}",
    )


@dataclass(frozen=True)
class _Prepared:
    target: Original
    ringleader: Ringleader
    edges: Edges


def _prepare_candidate(
    original: Original, candidate: EarlierSession, skipped: Skipped, ctx: _ForkContext
) -> _Prepared | None:
    if candidate.harness not in HARNESSES:
        skipped.unsupported[candidate.harness] += 1
        return None
    if candidate.session_id is None:
        return None
    target, engine_issue = original_for_harness(original, candidate.harness)
    if target is None:
        if engine_issue == "no_engine":
            skipped.no_engine[candidate.harness] += 1
        else:
            skipped.unusable[engine_issue] += 1
        return None
    if candidate.harness not in ctx.file.harnesses:
        skipped.unusable[f"without a [{candidate.harness}] launcher table"] += 1
        return None
    try:
        ringleader, fork_edges = _ringleader_for(target, ctx)
    except Refused as refusal:
        if refusal.code in ("paused", "start_unavailable", "tmux_unavailable"):
            raise
        skipped.unusable[f"whose {candidate.harness} launcher is unusable"] += 1
        return None
    return _Prepared(target, ringleader, fork_edges)


def _try_earlier(
    prepared: _Prepared,
    fallback: _LiveFallback,
    candidate: EarlierSession,
    skipped: Skipped,
    ctx: _ForkContext,
) -> tuple[Original, dict[str, object], Capture, str, str] | None:
    if candidate.session_id is None:
        return None
    target, ringleader, fork_edges = prepared.target, prepared.ringleader, prepared.edges
    dest_home = ctx.file.harnesses[target.harness].home.resolve()
    source_home = candidate.home.resolve() if candidate.home is not None else dest_home
    all_homes = (*[profile.home for profile in ctx.file.harnesses.values()], source_home)
    harness = HARNESSES[target.harness]
    allow = partial(
        ringleader.check_excluded, harness.spec.receipt_harness, on_excluded=_raise_excluded
    )
    folder = _prepare_captures_dir(ctx.directory)
    ended = Ended(candidate.session_id, source_home, candidate.pins)
    try:
        source = harness.capture_module.capture_ended(
            ended,
            folder,
            all_homes,
            env=fork_edges.env,
            allow=allow,
            locate=ringleader.locate_session,
        )
    except ExcludedSession:
        skipped.excluded += 1
        return None
    except session_capture.Refused as refusal:
        if _is_fatal_capture(refusal):
            raise _capture_stop(refusal, target.agent) from None
        skipped.unusable[_skip_label(refusal)] += 1
        return None
    try:
        try:
            harness.provider_for(target, source)
        except Stop:
            skipped.unusable["without a recorded model provider"] += 1
            return None
        which, status_line = _earlier_status_line(fallback, candidate, skipped)
        ctx.edges.say(status_line)
        reserved_name = ctx.reserve_name()
        try:
            document = forked(
                source, target, dest_home, ringleader, ctx.edges.say, title=reserved_name
            )
        except Stop as stop:
            if str(stop) == EXCLUDED_MESSAGE:
                skipped.excluded += 1
                return None
            raise
    finally:
        session_capture.discard(source)
    return target, document, source, which, reserved_name


def _fork_earlier(
    original: Original, fallback: _LiveFallback, ctx: _ForkContext
) -> tuple[Original, dict[str, object], Capture, str, str]:
    candidates = earlier_sessions.find_earlier(
        original.agent, ctx.edges.account, ctx.edges.env, HARNESSES
    )
    if not candidates:
        raise _none_left_stop(fallback, Skipped(), tried=0)
    skipped = Skipped()
    tried = 0
    for candidate in candidates:
        prepared = _prepare_candidate(original, candidate, skipped, ctx)
        if prepared is None:
            continue
        if tried >= MAX_OLDER_SESSIONS:
            break
        tried += 1
        if (result := _try_earlier(prepared, fallback, candidate, skipped, ctx)) is not None:
            return result
    raise _none_left_stop(fallback, skipped, tried=tried)


def _select_live_target(original: Original, ctx: _ForkContext) -> Original | _LiveFallback:
    live_harness = _live_binding_harness(original.agent, ctx.edges.env)
    if live_harness is not None and live_harness not in HARNESSES:
        return _unsupported_fallback(original.agent, live_harness)
    if live_harness is not None and live_harness != original.harness:
        running_target, _ = original_for_harness(original, live_harness)
        if running_target is None or live_harness not in ctx.file.harnesses:
            return _mismatch_fallback(original, live_harness)
        return running_target
    if original.harness not in HARNESSES:
        return _unsupported_fallback(original.agent, original.harness)
    return original


def _fork_texts(
    role: str, agent: str, name: str, old: str, which_session: str | None
) -> tuple[str, str]:
    notice = f"{role}\n\n{(fork_start.NOTICE + NOTICE).format(original=agent, name=name)}"
    if which_session is None:
        return notice, MESSAGE.format(original=agent, name=name, age=old)
    return notice, EARLIER_MESSAGE.format(
        original=agent, name=name, which_session=which_session, age=old
    )


def make_fork(
    original: Original,
    tools: Tools,
    directory: Path,
    edges: Edges,
) -> Opened:
    agent = original.agent
    file = fork_start.launcher_file(tools.launcher, edges.account)
    if original.harness in HARNESSES and original.harness not in file.harnesses:
        raise Stop(REFUSED, f"the launcher file {tools.launcher} has no [{original.harness}] table")
    socket = original_socket(agent, edges.env)
    reserve_name = partial(
        fork_start.reserve_fork_name, directory, socket, agent, edges.env, original.reserved
    )
    ctx = _ForkContext(file, tools, directory, socket, edges, {}, reserve_name)
    live_choice = _select_live_target(original, ctx)
    role = _standing_role(original)
    which_session: str | None = None
    if isinstance(live_choice, _LiveFallback):
        target, document, source, which_session, reserved_name = _fork_earlier(
            original, live_choice, ctx
        )
    else:
        ringleader, fork_edges = _ringleader_for(live_choice, ctx)
        try:
            source = captured(live_choice, file, directory, ringleader, fork_edges)
        except session_capture.Refused as refusal:
            if _is_fatal_capture(refusal):
                raise _capture_stop(refusal, agent) from None
            target, document, source, which_session, reserved_name = _fork_earlier(
                original, _fallback_from_refusal(agent, refusal), ctx
            )
        else:
            target = live_choice
            home = file.harnesses[live_choice.harness].home.resolve()
            edges.say(f"slimemold attach: copying the conversation of {agent}")
            try:
                reserved_name = reserve_name()
                document = forked(
                    source, live_choice, home, ringleader, edges.say, title=reserved_name
                )
            finally:
                session_capture.discard(source)
    receipt = fork_start.read_receipt(io.BytesIO(json.dumps(document).encode()))
    if receipt.session == source.session_id:
        raise Stop(
            REFUSED,
            "Ringleader returned the original session ID instead of a new fork session ID; "
            "nothing was opened",
        )
    now = edges.now()
    old = age(source.through, now)
    replace_file(
        fork_start.record_path(directory, receipt).with_suffix(SOURCE),
        json.dumps({"schema_version": 1, "agent": agent, "made": now}),
        durable=True,
    )

    notice, message = _fork_texts(role, agent, reserved_name, old, which_session)
    options = Options(
        agent,
        target.effort,
        notice,
        tools.launcher,
        socket,
        message,
        reserved=original.reserved,
        name=reserved_name,
    )
    try:
        result = fork_start.start(receipt, options, edges.env)
    except Refused as refusal:
        record = read_record(fork_start.record_path(directory, receipt))
        pane = record and fork_start.pane_of(record, edges.env)
        if refusal.code == "start_failed" and pane and pane.dead:
            raise did_not_start(agent, str(socket), pane) from None
        raise
    fork_name = str(result["tmux_session"])
    opened_line = (
        f"Fork {fork_name} of {agent}. {old}"
        if which_session is None
        else f"Fork {fork_name} of {agent}, from {which_session}. {old}"
    )
    place = str(socket), f"={fork_name}"
    return Opened(place, opened_line, binary("tmux", edges.env))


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
        f"Back in fork {pane.session} of {agent} made at {clock_time(source.made)}. "
        "--new makes another one."
    )
    return Opened((str(socket), f"={pane.session}"), line, binary("tmux", edges.env))


def open_fork(
    agent: str,
    tools: Tools,
    edges: Edges,
    look: Callable[[], Original],
    *,
    new: bool,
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
