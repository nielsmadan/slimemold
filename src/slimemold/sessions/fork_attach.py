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
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Protocol
from uuid import uuid4

from slimemold.adapters.claude import claude_capture
from slimemold.adapters.codex import codex_capture
from slimemold.adapters.pi import pi_capture
from slimemold.config import service_policy
from slimemold.config.launcher_file import LauncherFile
from slimemold.config.sync import Settings
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.events import printable
from slimemold.runtime.files import read_file, replace_file
from slimemold.scheduler.clock_io import child_environment
from slimemold.sessions import fork_start, launch, session_capture, terminal
from slimemold.sessions.attach_start import FAILED, INTERRUPTED, PAUSED, REFUSED, UNAVAILABLE, Stop
from slimemold.sessions.fork_pane import read_record
from slimemold.sessions.fork_start import ForkPane, Options, Refused
from slimemold.sessions.private_terminal import binary
from slimemold.sessions.session_capture import Capture, Reason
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
USAGE_ERROR = 2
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
        if not isinstance(harness, str):
            raise TypeError("harness must be a string")
        if harness not in HARNESSES:
            raise Stop(REFUSED, f"it runs on {harness}, and {SUPPORTED_HARNESSES}")
        attach_harness = HARNESSES[harness]
        _, raw_model, effort, prompt = entry["command"][:4]
        if not (isinstance(raw_model, str) and isinstance(effort, str) and isinstance(prompt, str)):
            raise TypeError("command entries must be strings")
        provider, model = attach_harness.parse_target(raw_model)
        codex_sqlite_home = ""
        if "env" in entry:
            raw_env = entry["env"]
            if not isinstance(raw_env, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()
            ):
                raise TypeError("env must be a string table")
            if harness == "codex":
                codex_sqlite_home = raw_env.get("CODEX_SQLITE_HOME", "")
        found = Original(
            agent,
            model,
            effort,
            Path(prompt),
            service_policy.expand_account_home(entry["cwd"]),
            harness,
            provider,
            codex_sqlite_home,
        )
    except (OSError, ValueError, LookupError, TypeError):
        raise Stop(
            REFUSED, "its entry in Bellhop's config has no usable start command; run slimemold sync"
        ) from None
    if effort not in attach_harness.spec.efforts:
        if harness == "codex" and effort == "persistent":
            raise Stop(
                REFUSED,
                "its effort in Bellhop's config is persistent, which is not allowed for a Codex "
                "fork because it lets the fork work on by itself",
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


def _capture_advice(refusal: session_capture.Refused, agent: str) -> str:
    text = str(refusal)
    if text in MESSAGE_ADVICE:
        return MESSAGE_ADVICE[text]
    return ADVICE.get(refusal.reason, "").format(agent=agent)


def captured(
    original: Original,
    file: LauncherFile,
    directory: Path,
    ringleader: "Ringleader",
    edges: Edges,
) -> Capture:
    folder = directory / CAPTURES
    folder.mkdir(mode=0o700, exist_ok=True)
    for left in folder.glob("slimemold-fork-*"):
        shutil.rmtree(left)
    homes = {name: profile.home for name, profile in file.harnesses.items()}
    harness = HARNESSES[original.harness]
    allow = partial(ringleader.check_excluded, harness.spec.receipt_harness)
    try:
        return harness.capture_module.capture(
            original.agent, folder, homes, env=edges.env, run=edges.run, allow=allow
        )
    except session_capture.Refused as refusal:
        advice = _capture_advice(refusal, original.agent)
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

    def _run(self, argv: tuple[str, ...], *, timeout: float) -> subprocess.CompletedProcess[bytes]:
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

    def verify_args(self, agent: str) -> tuple[str, ...]:
        return ("doctor", "--verify-conversion", agent, "--verified", str(self.verified))

    def verify_command(self, agent: str) -> str:
        return shlex.join(
            ("env", f"PATH={self.env['PATH']}", self.program, *self.verify_args(agent))
        )

    def verify(self, agent: str, *, timeout: float) -> subprocess.CompletedProcess[bytes]:
        return self._run((self.program, *self.verify_args(agent)), timeout=timeout)

    def check_excluded(self, agent: str, session_id: str, transcript: Path) -> None:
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


def _ask_fork(
    operation: str, source: Capture, original: Original, home: Path, ringleader: Ringleader
) -> dict[str, object]:
    harness = HARNESSES[original.harness]
    try:
        return ringleader.ask(
            "fork-checkpoint",
            operation,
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
            timeout=RINGLEADER_SECONDS,
        )
    except Interrupted:
        ringleader.settle(operation)
        raise
    except ANSWER_ERRORS:
        answer = ringleader.settle(operation)
        if answer.get("status") != "already_created":
            raise Stop(FAILED, "Ringleader gave no usable answer; try again") from None
        return answer


def request_fork(
    source: Capture, original: Original, home: Path, ringleader: Ringleader
) -> tuple[str, dict[str, object]]:
    operation = uuid4().hex
    answer = _ask_fork(operation, source, original, home, ringleader)
    if answer.get("status") not in {"created", "already_created"}:
        code, _ = error_of(answer)
        if code == "registry_busy":
            answer = _ask_fork(operation, source, original, home, ringleader)
    return operation, answer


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


def forked(
    source: Capture,
    original: Original,
    home: Path,
    ringleader: Ringleader,
    say: Callable[[str], None],
) -> dict[str, object]:
    harness = HARNESSES[original.harness]
    resolved = replace(original, provider=harness.provider_for(original, source))
    ringleader.operations.mkdir(mode=0o700, exist_ok=True)
    operation, answer = request_fork(source, resolved, home, ringleader)
    if answer.get("status") in {"created", "already_created"}:
        return answer
    ringleader.settle(operation)
    code, _ = error_of(answer)
    if code not in UNVERIFIED_WRITER:
        raise _fork_refusal(answer)
    say(f"slimemold attach: verifying {harness.display} with Ringleader")
    warning = verify_harness(ringleader, harness)
    operation, answer = request_fork(source, resolved, home, ringleader)
    if answer.get("status") in {"created", "already_created"}:
        return answer
    ringleader.settle(operation)
    raise _fork_refusal(answer, warning)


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


def make_fork(original: Original, tools: Tools, directory: Path, edges: Edges) -> Opened:
    agent = original.agent
    file = fork_start.launcher_file(tools.launcher, edges.account)
    if original.harness not in file.harnesses:
        raise Stop(REFUSED, f"the launcher file {tools.launcher} has no [{original.harness}] table")
    home = file.harnesses[original.harness].home.resolve()
    socket = original_socket(agent, edges.env)
    path = fork_start.launch_path(tools.launcher, socket, home, edges.env, original.harness)
    sqlite_home = _codex_sqlite_home(original, file, edges.env)
    fork_edges = (
        replace(edges, env={**edges.env, "CODEX_SQLITE_HOME": sqlite_home})
        if sqlite_home
        else edges
    )
    ringleader = find_ringleader(tools, directory / OPERATIONS, fork_edges.env, path)
    notice = notice_text(original)
    edges.say(f"slimemold attach: copying the conversation of {agent}")
    source = captured(original, file, directory, ringleader, fork_edges)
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
