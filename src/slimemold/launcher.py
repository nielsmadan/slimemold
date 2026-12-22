import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from slimemold.codex_host import HOOK_TRUST
from slimemold.launch_records import AGENT, LAUNCH
from slimemold.layout import valid_name

Role = Literal["claude", "codex-server", "codex-ui", "pi"]
Hold = Literal["paused", "unavailable"]
_CHECK_SECONDS = 5
_CHECK_EXITS: dict[int, Literal["allowed", "paused", "unavailable"]] = {
    0: "allowed",
    75: "paused",
    69: "unavailable",
}
_DISPATCH_HANDLE = re.compile(r"spore-[0-9a-f]{32}")
_CODEX_SOCKET = re.compile(r"codex-([a-z0-9_-]+)-([0-9a-f]{6,64})\.sock")


class StartHeld(Exception):
    def __init__(self, decision: Hold, reason: str) -> None:
        super().__init__(f"fleet start held ({decision}): {reason}")
        self.decision = decision
        self.reason = reason
        self.exit_code = 75 if decision == "paused" else 69


@dataclass(frozen=True)
class LaunchPlan:
    role: Role
    argv: tuple[str, ...] = field(repr=False)
    identity_env: dict[str, str]
    prompt_file: Path
    native_session_id: UUID | None
    dispatch_handle: str | None
    runtime_dir: Path | None


@dataclass(frozen=True)
class _Invocation:
    role: Role
    args: tuple[str, ...] = field(repr=False)
    session_id: UUID | None = None
    socket: Path | None = None


def _runtime_python(prefix: Path, origin: Path, *, isolated: bool) -> Path:
    try:
        pinned = prefix.is_absolute() and prefix.resolve(strict=True) == prefix and prefix.is_dir()
        installed = origin.resolve(strict=True).is_relative_to(prefix)
    except (OSError, ValueError):
        pinned = installed = False
    if not (isolated and pinned and installed):
        raise StartHeld(
            "unavailable", "expected an isolated Slime Mold package in the resolved runtime"
        )
    return prefix / "bin/python"


def _check_start(python: Path, home: Path) -> None:
    if not home.is_absolute():
        raise StartHeld("unavailable", "expected an absolute account home")
    try:
        done = subprocess.run(
            [str(python), "-I", "-m", "slimemold", "policy", "start-check", "--json"],
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_CHECK_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise StartHeld(
            "unavailable", f"start-check gave no answer within {_CHECK_SECONDS}s"
        ) from None
    except OSError:
        raise StartHeld("unavailable", "start-check could not run") from None
    _require_allowed(done.returncode, done.stdout)


def _require_allowed(code: int, stdout: bytes) -> None:
    try:
        reply = json.loads(stdout)
    except (ValueError, RecursionError):
        reply = None
    if not (
        isinstance(reply, dict)
        and type(reply.get("schema_version")) is int
        and reply["schema_version"] == 1
        and isinstance(reason := reply.get("reason"), str)
    ):
        raise StartHeld("unavailable", f"start-check exited {code} without a valid reply")
    decision = _CHECK_EXITS.get(code)
    if decision is None or reply.get("decision") != decision:
        raise StartHeld("unavailable", f"start-check exited {code} with an unexpected decision")
    if decision != "allowed":
        safe_reason = reason if reason.isprintable() else "start-check gave no printable reason"
        raise StartHeld(decision, safe_reason)


def _socket(uri: str, runtime_dir: Path | None) -> Path:
    if not uri.startswith("unix:///") or not uri.isprintable():
        raise ValueError("expected a local Codex endpoint: unix:///path")
    raw = uri.removeprefix("unix://")
    path = Path(raw)
    if raw.startswith("//") or raw.rsplit("/", 1)[-1] in ("", ".", "..") or ".." in path.parts:
        raise ValueError("expected an absolute Codex socket path without traversal")
    if runtime_dir is not None and path.parent.resolve() != runtime_dir:
        raise ValueError("Codex socket is outside the configured Bellhop runtime directory")
    return path


def _native_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise ValueError("expected a native session UUID from Bellhop") from None


def _claude(model: str, effort: str, prompt: Path, tail: tuple[str, ...]) -> _Invocation:
    match tail:
        case ("--session-id", session, "--mcp-config", relay) | (
            "--session-id",
            session,
            "--mcp-config",
            relay,
            "--",
            _,
        ) if Path(relay).is_absolute():
            native = _native_uuid(session)
        case _:
            raise ValueError("expected a Claude session ID and relay from Bellhop")
    options = ("--model", model, "--effort", effort, "--append-system-prompt-file", str(prompt))
    return _Invocation("claude", (*options, *tail), native)


def _pi(model: str, effort: str, prompt: Path, tail: tuple[str, ...]) -> _Invocation:
    match tail:
        case ("--session-id", session):
            native = _native_uuid(session)
        case ("--session-id", session, message) if not message.startswith(("-", "@")):
            native = _native_uuid(session)
        case _:
            raise ValueError("expected a Pi session ID and optional message from Bellhop")
    provider, _, model_id = model.partition("/")
    if not provider.strip() or not model_id.strip():
        raise ValueError("expected a provider/model for Pi")
    options = ("--model", model, "--thinking", effort, "--append-system-prompt", str(prompt))
    return _Invocation("pi", (*options, *tail), native)


def _codex(model: str, effort: str, tail: tuple[str, ...], runtime_dir: Path | None) -> _Invocation:
    match tail:
        case ("app-server", "--listen", uri):
            options = tuple(
                arg
                for key, value in (
                    ("model", model),
                    ("model_reasoning_effort", effort),
                )
                for arg in ("-c", f"{key}={json.dumps(value, ensure_ascii=False)}")
            )
            return _Invocation("codex-server", (*options, *tail), socket=_socket(uri, runtime_dir))
        case ("--remote", uri, message) if not message.startswith("-"):
            return _Invocation("codex-ui", (HOOK_TRUST, *tail), socket=_socket(uri, runtime_dir))
        case _:
            raise ValueError("expected a local Codex server or remote UI command from Bellhop")


def _identity(agent: str, socket: Path | None) -> dict[str, str]:
    if not valid_name(agent):
        return {}
    if socket is None:
        launch_id = uuid4().hex
    else:
        match = _CODEX_SOCKET.fullmatch(socket.name)
        if match is None or match[1] != agent:
            return {}
        launch_id = match[2]
    return {AGENT: agent, LAUNCH: launch_id}


def _adapter(harness: str, python: Path) -> tuple[str, ...]:
    if harness != "pi":
        return (str(python), "-I", "-m", f"slimemold.{harness}_host")
    extension = Path(__file__).resolve().with_name("adapters") / "pi.ts"
    if not extension.is_file():
        raise ValueError("the selected Slime Mold package lacks the Pi adapter")
    return ("pi", "-e", str(extension))


def _open_prompt(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _read_prompt(prompt: Path) -> str:
    try:
        with open(prompt, encoding="utf-8", opener=_open_prompt) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("prompt must be a regular file")
            return stream.read()
    except UnicodeError:
        raise ValueError("expected a UTF-8 prompt file") from None


def prepare_launch(
    harness: str, args: Sequence[str], *, home: Path, runtime_dir: Path | None = None
) -> LaunchPlan:
    python = _runtime_python(Path(sys.prefix), Path(__file__), isolated=bool(sys.flags.isolated))
    _check_start(python, home)
    if harness not in ("claude", "codex", "pi"):
        raise ValueError("unknown harness")
    match args:
        case (model, effort, prompt_arg, *tail):
            pass
        case _:
            raise ValueError("expected MODEL EFFORT PROMPT_FILE and the Bellhop arguments")
    if any(
        not value.strip() or not value.isprintable() or value.startswith("-")
        for value in (model, effort)
    ):
        raise ValueError("invalid model or effort")
    if runtime_dir is not None:
        if not runtime_dir.is_absolute():
            raise ValueError("expected an absolute Bellhop runtime directory")
        runtime_dir = runtime_dir.resolve()
    prompt = Path(prompt_arg)
    if not prompt.is_absolute():
        raise ValueError("prompt must be an absolute path to a regular file")
    match harness:
        case "claude":
            invocation = _claude(model, effort, prompt, tuple(tail))
        case "pi":
            invocation = _pi(model, effort, prompt, tuple(tail))
        case _:
            invocation = _codex(model, effort, tuple(tail), runtime_dir)
    prompt_text = _read_prompt(prompt)
    prompt_options = (
        ("-c", "developer_instructions=" + json.dumps(prompt_text, ensure_ascii=False))
        if invocation.role == "codex-server"
        else ()
    )
    agent = prompt.stem
    dispatch = (
        agent
        if invocation.role in ("pi", "codex-server")
        and prompt.parent.parent.name == "spores"
        and _DISPATCH_HANDLE.fullmatch(agent)
        else None
    )
    return LaunchPlan(
        invocation.role,
        (*_adapter(harness, python), *prompt_options, *invocation.args),
        _identity(agent, invocation.socket),
        prompt,
        invocation.session_id,
        dispatch,
        runtime_dir,
    )
