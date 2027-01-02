import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from uuid import UUID, uuid4

from slimemold.adapters.codex.codex_host import HOOK_TRUST
from slimemold.runtime.files import installed_in
from slimemold.runtime.launch_records import AGENT, LAUNCH
from slimemold.runtime.layout import opencode_attempt, valid_name, validate_opencode_engine
from slimemold.runtime.self_exit import SIDE_SESSION

Role = Literal["claude", "codex", "codex-server", "codex-ui", "pi", "opencode"]
Hold = Literal["paused", "unavailable"]
_CHECK_SECONDS = 15
_CHECK_EXITS: dict[int, Literal["allowed", "paused", "unavailable"]] = {
    0: "allowed",
    75: "paused",
    69: "unavailable",
}
_DISPATCH_HANDLE = re.compile(r"spore-[0-9a-f]{32}")
PI_IGNORE_PROJECT_FILES = "--no-approve"
_CODEX_SOCKET = re.compile(r"codex-([a-z0-9_-]+)-([0-9a-f]{6,64})\.sock")
# A fallbackModel in Claude's settings would send the fork's conversation to another model.
_NO_FALLBACK = ("--fallback-model", "")
_TITLE_CHARS = 200


def _valid_title(value: str) -> bool:
    if not value.isprintable() or len(value) > _TITLE_CHARS:
        return False
    head, sep, tail = value.partition(": ")
    return valid_name(head) and (not sep or bool(tail.strip()))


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
    identity_env: Mapping[str, str]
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


def runtime_python(prefix: Path, origin: Path, *, isolated: bool) -> Path:
    if not (isolated and installed_in(prefix, origin)):
        raise StartHeld(
            "unavailable", "expected an isolated Slime Mold package in the resolved runtime"
        )
    return prefix / "bin/python"


def check_start(python: Path, home: Path) -> None:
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


def _policy_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate policy field")
    return fields


def _require_allowed(code: int, stdout: bytes) -> None:
    try:
        reply = json.loads(stdout, object_pairs_hook=_policy_object)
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


def _session_name(prompt: Path) -> tuple[str, ...]:
    agent = prompt.stem
    if not valid_name(agent) or _DISPATCH_HANDLE.fullmatch(agent):
        return ()
    return ("--name", agent)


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
    options = (
        *("--model", model, "--effort", effort, "--append-system-prompt-file", str(prompt)),
        *_session_name(prompt),
    )
    return _Invocation("claude", (*options, *tail), native)


def fork_arguments(  # noqa: PLR0913
    session: str,
    model: str,
    effort: str,
    notice: Path,
    message: str,
    *,
    name: str | None = None,
) -> tuple[str, ...]:
    named = ("--name", name) if name is not None else ()
    return (
        *("--resume", session, *named, "--model", model, "--effort", effort),
        *("--append-system-prompt-file", str(notice), "--system-prompt-snapshot", "off"),
        *("--", message),
    )


def _claude_pane(args: Sequence[str], runtime_dir: Path | None) -> LaunchPlan:
    match args:
        case (
            "--resume",
            session,
            "--model",
            model,
            "--effort",
            effort,
            "--append-system-prompt-file",
            notice,
            "--system-prompt-snapshot",
            "off",
            "--",
            message,
        ) if message.strip():
            native: UUID | None = _native_uuid(session)
            argv_args: Sequence[str] = args
            identity: Mapping[str, str] = MappingProxyType({})
        case (
            "--resume",
            session,
            "--name",
            name,
            "--model",
            model,
            "--effort",
            effort,
            "--append-system-prompt-file",
            notice,
            "--system-prompt-snapshot",
            "off",
            "--",
            message,
        ) if _valid_title(name) and message.strip():
            native = _native_uuid(session)
            argv_args = args
            identity = MappingProxyType({})
        case (
            "--side",
            "--session-id",
            session,
            "--name",
            name,
            "--model",
            model,
            "--effort",
            effort,
            "--append-system-prompt-file",
            notice,
            "--",
            message,
        ) if _valid_title(name) and message.strip():
            native = _native_uuid(session)
            argv_args = args[1:]
            identity = MappingProxyType({SIDE_SESSION: "1"})
        case (
            "--side",
            "--name",
            name,
            "--model",
            model,
            "--effort",
            effort,
            "--append-system-prompt-file",
            notice,
            "--",
            message,
        ) if _valid_title(name) and message.strip():
            native = None
            argv_args = args[1:]
            identity = MappingProxyType({SIDE_SESSION: "1"})
        case _:
            if args and args[0] == "--side":
                raise ValueError(
                    "expected --side, --name, --model, --effort, --append-system-prompt-file "
                    "and a message for a side session, in this order"
                )
            raise ValueError(
                "expected --resume, optional --name, --model, --effort, "
                "--append-system-prompt-file, --system-prompt-snapshot off and a message "
                "for a fork, in this order"
            )
    _require_model_and_effort(model, effort)
    prompt = _prompt_path(notice)
    _read_prompt(prompt, None)
    return LaunchPlan(
        "claude", ("claude", *_NO_FALLBACK, *argv_args), identity, prompt, native, None, runtime_dir
    )


def claude_side_arguments(  # noqa: PLR0913
    name: str,
    model: str,
    effort: str,
    notice: Path,
    message: str,
    *,
    session_id: str | None = None,
) -> tuple[str, ...]:
    assigned = ("--session-id", session_id) if session_id is not None else ()
    return (
        *("--side", *assigned, "--name", name, "--model", model, "--effort", effort),
        *("--append-system-prompt-file", str(notice), "--", message),
    )


def pi_fork_arguments(  # noqa: PLR0913
    session: Path,
    target: tuple[str, str],
    effort: str,
    notice: Path,
    message: str,
    *,
    name: str | None = None,
) -> tuple[str, ...]:
    provider, model = target
    named = ("--name", name) if name is not None else ()
    return (
        *("--session", str(session), *named, "--provider", provider, "--model", model),
        *("--thinking", effort, "--append-system-prompt", str(notice)),
        *("--", message),
    )


def fork_ready_path(notice: Path) -> Path:
    return notice.with_name(f"{notice.name}.ready")


def pi_side_arguments(  # noqa: PLR0913
    name: str,
    target: tuple[str, str],
    effort: str,
    notice: Path,
    message: str,
    *,
    session_id: str | None = None,
) -> tuple[str, ...]:
    provider, model = target
    assigned = ("--session-id", session_id) if session_id is not None else ()
    return (
        *("--side", *assigned, "--name", name, "--provider", provider, "--model", model),
        *("--thinking", effort, "--append-system-prompt", str(notice), "--", message),
    )


def _pi_pane(python: Path, args: Sequence[str], runtime_dir: Path | None) -> LaunchPlan:
    native: UUID | None = None
    match args:
        case (
            "--session",
            session,
            "--provider",
            provider,
            "--model",
            model,
            "--thinking",
            effort,
            "--append-system-prompt",
            notice,
            "--",
            message,
        ) if message.strip() and not message.startswith("@"):
            session_path = Path(session)
            if (
                not session.isprintable()
                or not session_path.is_absolute()
                or ".." in session_path.parts
                or session_path.suffix != ".jsonl"
            ):
                raise ValueError("expected an absolute Pi session path for a fork")
            argv_args: Sequence[str] = args
            identity: Mapping[str, str] = MappingProxyType({})
        case (
            "--session",
            session,
            "--name",
            name,
            "--provider",
            provider,
            "--model",
            model,
            "--thinking",
            effort,
            "--append-system-prompt",
            notice,
            "--",
            message,
        ) if _valid_title(name) and message.strip() and not message.startswith("@"):
            session_path = Path(session)
            if (
                not session.isprintable()
                or not session_path.is_absolute()
                or ".." in session_path.parts
                or session_path.suffix != ".jsonl"
            ):
                raise ValueError("expected an absolute Pi session path for a fork")
            argv_args = args
            identity = MappingProxyType({})
        case (
            "--side",
            "--session-id",
            session,
            "--name",
            name,
            "--provider",
            provider,
            "--model",
            model,
            "--thinking",
            effort,
            "--append-system-prompt",
            notice,
            "--",
            message,
        ) if _valid_title(name) and message.strip() and not message.startswith("@"):
            native = _native_uuid(session)
            argv_args = args[1:]
            identity = MappingProxyType({SIDE_SESSION: "1"})
        case (
            "--side",
            "--name",
            name,
            "--provider",
            provider,
            "--model",
            model,
            "--thinking",
            effort,
            "--append-system-prompt",
            notice,
            "--",
            message,
        ) if _valid_title(name) and message.strip() and not message.startswith("@"):
            argv_args = args[1:]
            identity = MappingProxyType({SIDE_SESSION: "1"})
        case _:
            if args and args[0] == "--side":
                raise ValueError(
                    "expected --side, --name, --provider, --model, --thinking, "
                    "--append-system-prompt and a message for a side session, in this order"
                )
            raise ValueError(
                "expected --session, optional --name, --provider, --model, --thinking, "
                "--append-system-prompt and a message for a fork, in this order"
            )
    _require_model_and_effort(provider, effort)
    _require_model_and_effort(model, effort)
    if provider.startswith("@"):
        raise ValueError("invalid provider")
    prompt = _prompt_path(notice)
    _read_prompt(prompt, None)
    exact = (
        "--slimemold-exact-model",
        f"{provider}/{model}",
        "--slimemold-fork-ready",
        str(fork_ready_path(prompt)),
    )
    return LaunchPlan(
        "pi",
        (*_adapter("pi", python), *exact, *argv_args),
        identity,
        prompt,
        native,
        None,
        runtime_dir,
    )


@dataclass(frozen=True)
class CodexFork:
    session: str
    provider: str
    model: str
    effort: str
    cwd: Path
    notice: Path
    message: str
    migration_target: str | None = None


def codex_fork_arguments(fork: CodexFork) -> tuple[str, ...]:
    migration = (
        ("--dismiss-migration", fork.migration_target) if fork.migration_target is not None else ()
    )
    return (
        *("resume", fork.session, "--provider", fork.provider, "--model", fork.model),
        *("--effort", fork.effort, "--cd", str(fork.cwd), "--notice-file", str(fork.notice)),
        *migration,
        *("--", fork.message),
    )


@dataclass(frozen=True)
class CodexSide:
    model: str
    effort: str
    cwd: Path
    notice: Path
    message: str
    migration_target: str | None = None


def codex_side_arguments(side: CodexSide) -> tuple[str, ...]:
    migration = (
        ("--dismiss-migration", side.migration_target) if side.migration_target is not None else ()
    )
    return (
        *("--side", "--model", side.model, "--effort", side.effort),
        *("--cd", str(side.cwd), "--notice-file", str(side.notice)),
        *migration,
        *("--", side.message),
    )


def _codex_interactive_plan(  # noqa: PLR0913
    model: str,
    effort: str,
    cwd: str,
    notice: str,
    message: str,
    *,
    migration_target: str | None,
    runtime_dir: Path | None,
    provider: str | None = None,
    session: str | None = None,
) -> LaunchPlan:
    native = _native_uuid(session) if session is not None else None
    if provider is not None:
        _require_model_and_effort(provider, effort)
    _require_model_and_effort(model, effort)
    if migration_target is not None:
        _require_model_and_effort(migration_target, effort)
    cwd_path = Path(cwd)
    if not cwd.isprintable() or not cwd_path.is_absolute() or ".." in cwd_path.parts:
        kind = "side session" if session is None else "fork"
        raise ValueError(f"expected an absolute working directory without traversal for a {kind}")
    prompt = _prompt_path(notice)
    limit = os.sysconf("SC_ARG_MAX")
    if limit <= 0:
        raise ValueError("cannot determine the platform argument size limit")
    prompt_text = _read_prompt(prompt, limit)
    overrides = (
        *(("model_provider", _toml_string(provider)) for _ in (0,) if provider is not None),
        ("model_reasoning_effort", _toml_string(effort)),
        ("developer_instructions", _toml_string(prompt_text)),
        ("check_for_update_on_startup", "false"),
        *(("tui.resume_cwd", _toml_string("current")) for _ in (0,) if session is not None),
        ("notice.hide_rate_limit_model_nudge", "true"),
        *(
            (
                (
                    "notice.model_migrations",
                    f"{{{_toml_string(model)} = {_toml_string(migration_target)}}}",
                ),
            )
            if migration_target is not None
            else ()
        ),
    )
    config_args = tuple(arg for key, value in overrides for arg in ("-c", f"{key}={value}"))
    prefix = ("codex", "resume") if session is not None else ("codex",)
    tail = ("--", session, message) if session is not None else ("--", message)
    argv = (*prefix, HOOK_TRUST, "--no-daemon", "-C", cwd, "-m", model, *config_args, *tail)
    if sum(len(os.fsencode(arg)) + 1 for arg in argv) > limit:
        raise ValueError("Codex launch arguments exceed the platform size limit")
    identity: Mapping[str, str] = (
        MappingProxyType({SIDE_SESSION: "1"}) if session is None else MappingProxyType({})
    )
    return LaunchPlan("codex", argv, identity, prompt, native, None, runtime_dir)


def _codex_pane(args: Sequence[str], runtime_dir: Path | None) -> LaunchPlan:
    session: str | None
    provider: str | None
    match args:
        case ("resume", raw_session, "--provider", raw_provider, *rest):
            session, provider = raw_session, raw_provider
            err = (
                "expected resume, session UUID, --provider, --model, --effort, --cd, "
                "--notice-file, optional --dismiss-migration and a message for a fork, in this order"
            )
        case ("--side", *rest):
            session = provider = None
            err = (
                "expected --side, --model, --effort, --cd, --notice-file, optional "
                "--dismiss-migration and a message for a side session, in this order"
            )
        case _:
            raise ValueError(
                "expected resume, session UUID, --provider, --model, --effort, --cd, "
                "--notice-file, optional --dismiss-migration and a message for a fork, in this order"
            )
    match rest:
        case (
            "--model",
            model,
            "--effort",
            effort,
            "--cd",
            cwd,
            "--notice-file",
            notice,
            "--",
            message,
        ) if message.strip():
            migration_target: str | None = None
        case (
            "--model",
            model,
            "--effort",
            effort,
            "--cd",
            cwd,
            "--notice-file",
            notice,
            "--dismiss-migration",
            migration_target,
            "--",
            message,
        ) if message.strip():
            pass
        case _:
            raise ValueError(err)
    return _codex_interactive_plan(
        model,
        effort,
        cwd,
        notice,
        message,
        migration_target=migration_target,
        runtime_dir=runtime_dir,
        provider=provider,
        session=session,
    )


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
    options = (
        *("--model", model, "--thinking", effort, "--append-system-prompt", str(prompt)),
        *_session_name(prompt),
    )
    return _Invocation("pi", (*options, *tail), native)


def _codex(tail: tuple[str, ...], runtime_dir: Path | None) -> _Invocation:
    match tail:
        case ("app-server", "--listen", uri):
            return _Invocation("codex-server", tail, socket=_socket(uri, runtime_dir))
        case ("--remote", uri, message) if not message.startswith("-"):
            return _Invocation("codex-ui", (HOOK_TRUST, *tail), socket=_socket(uri, runtime_dir))
        case ("--remote", uri, "--", message) if message.strip():
            return _Invocation("codex-ui", (HOOK_TRUST, *tail), socket=_socket(uri, runtime_dir))
        case _:
            raise ValueError("expected a local Codex server or remote UI command from Bellhop")


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def _codex_options(prompt: str, model: str, effort: str) -> tuple[str, ...]:
    settings = (
        ("developer_instructions", prompt),
        ("model", model),
        ("model_reasoning_effort", effort),
    )
    return tuple(arg for key, value in settings for arg in ("-c", f"{key}={_toml_string(value)}"))


def _codex_sandbox_options(sandbox: tuple[Path, Path] | None) -> tuple[str, ...]:
    if sandbox is None:
        return ()
    home, checkout = sandbox
    project = _toml_string(str(checkout))
    trusted = f'projects={{ {project} = {{ trust_level = "trusted" }} }}'
    settings = (
        ("sqlite_home", str(home)),
        ("cli_auth_credentials_store", "file"),
        ("sandbox_mode", "danger-full-access"),
    )
    no_login_shell = ("-c", "allow_login_shell=false") if sys.platform == "darwin" else ()
    return (
        "-c",
        trusted,
        *(arg for key, value in settings for arg in ("-c", f"{key}={_toml_string(value)}")),
        *no_login_shell,
    )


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
    extension = Path(__file__).resolve().parents[1] / "adapters" / "pi.ts"
    if not extension.is_file():
        raise ValueError("the selected Slime Mold package lacks the Pi adapter")
    return ("pi", "-e", str(extension))


def _open_prompt(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _read_prompt(prompt: Path, limit: int | None) -> str:
    try:
        with open(prompt, encoding="utf-8", opener=_open_prompt) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("prompt must be a regular file")
            if limit is None:
                while stream.read(8192):
                    pass
                return ""
            text = stream.read(limit + 1)
            if len(text) > limit:
                raise ValueError("Codex launch arguments exceed the platform size limit")
            return text
    except UnicodeError:
        raise ValueError("expected a UTF-8 prompt file") from None


def _require_model_and_effort(model: str, effort: str) -> None:
    if any(
        not value.strip() or not value.isprintable() or value.startswith("-")
        for value in (model, effort)
    ):
        raise ValueError("invalid model or effort")


def _prompt_path(value: str) -> Path:
    prompt = Path(value)
    if not prompt.is_absolute():
        raise ValueError("prompt must be an absolute path to a regular file")
    return prompt


def prepare_launch(
    harness: str, args: Sequence[str], *, home: Path, runtime_dir: Path | None = None
) -> LaunchPlan:
    python = runtime_python(Path(sys.prefix), Path(__file__), isolated=bool(sys.flags.isolated))
    check_start(python, home)
    return plan_launch(python, harness, args, runtime_dir=runtime_dir)


def _pane_plan(
    python: Path, harness: str, args: Sequence[str], runtime_dir: Path | None
) -> LaunchPlan | None:
    if not args:
        return None
    if harness == "claude" and args[0] in ("--resume", "--side"):
        return _claude_pane(args, runtime_dir)
    if harness == "codex" and args[0] in ("resume", "--side"):
        return _codex_pane(args, runtime_dir)
    if harness == "pi" and args[0] in ("--session", "--side"):
        return _pi_pane(python, args, runtime_dir)
    return None


def _opencode_plan(
    model: str,
    effort: str,
    prompt: Path,
    tail: tuple[str, ...],
    runtime_dir: Path | None,
) -> LaunchPlan:
    validate_opencode_engine(model, effort)
    session_args: tuple[str, ...] = ()
    match tail:
        case ("--session", session, "--cwd", _, "--", _):
            opencode_attempt(prompt, session)
            session_args, tail = tail[:2], tail[2:]
    match tail:
        case ("--", message):
            cwd: str | None = None
        case ("--cwd", cwd, "--", message):
            cwd_path = Path(cwd)
            if (
                not cwd
                or "\0" in cwd
                or not cwd.isprintable()
                or not cwd_path.is_absolute()
                or ".." in cwd_path.parts
            ):
                raise ValueError("expected an absolute working directory without traversal")
        case _:
            raise ValueError("expected optional --cwd DIR and -- MESSAGE for OpenCode")
    if not message.strip() or "\0" in message:
        raise ValueError("expected a non-empty message without NUL bytes for OpenCode")
    _read_prompt(prompt, None)
    model_spec = model if effort == "none" else f"{model}#{effort}"
    argv = (
        "opencode",
        "--standalone",
        "--prompt",
        message,
        *session_args,
        *((cwd,) if cwd is not None else ()),
    )
    identity = MappingProxyType(
        {
            "OPENCODE_CONFIG_CONTENT": json.dumps(
                {"model": model_spec, "instructions": [str(prompt)]}
            ),
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        }
    )
    return LaunchPlan("opencode", argv, identity, prompt, None, None, runtime_dir)


def plan_launch(  # noqa: PLR0913
    python: Path,
    harness: str,
    args: Sequence[str],
    *,
    runtime_dir: Path | None = None,
    codex_sandbox: tuple[Path, Path] | None = None,
    sandboxed: bool = False,
) -> LaunchPlan:
    if harness not in ("claude", "codex", "pi", "opencode"):
        raise ValueError("unknown harness")
    if runtime_dir is not None:
        if not runtime_dir.is_absolute():
            raise ValueError("expected an absolute Bellhop runtime directory")
        runtime_dir = runtime_dir.resolve()
    if (special := _pane_plan(python, harness, args, runtime_dir)) is not None:
        return special
    match args:
        case (model, effort, prompt_arg, *tail):
            pass
        case _:
            raise ValueError("expected MODEL EFFORT PROMPT_FILE and the Bellhop arguments")
    _require_model_and_effort(model, effort)
    prompt = _prompt_path(prompt_arg)
    if harness == "opencode":
        return _opencode_plan(model, effort, prompt, tuple(tail), runtime_dir)
    match harness:
        case "claude":
            invocation = _claude(model, effort, prompt, tuple(tail))
        case "pi":
            invocation = _pi(model, effort, prompt, tuple(tail))
        case _:
            invocation = _codex(tuple(tail), runtime_dir)
    limit = os.sysconf("SC_ARG_MAX") if invocation.role == "codex-server" else None
    if limit is not None and limit <= 0:
        raise ValueError("cannot determine the platform argument size limit")
    prompt_text = _read_prompt(prompt, limit)
    options = _codex_options(prompt_text, model, effort) if limit is not None else ()
    options += _codex_sandbox_options(codex_sandbox)
    options += (PI_IGNORE_PROJECT_FILES,) if sandboxed and harness == "pi" else ()
    argv = (*_adapter(harness, python), *options, *invocation.args)
    if limit is not None and sum(len(os.fsencode(arg)) + 1 for arg in argv) > limit:
        raise ValueError("Codex launch arguments exceed the platform size limit")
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
        argv,
        MappingProxyType(_identity(agent, invocation.socket)),
        prompt,
        invocation.session_id,
        dispatch,
        runtime_dir,
    )
