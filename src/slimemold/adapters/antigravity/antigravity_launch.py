import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Never
from uuid import uuid4

from slimemold.adapters.antigravity.antigravity_origin import (
    ACK_FLAG,
    ORIGIN_DEADLINE,
    ORIGIN_KEYS,
    OriginDeadline,
    capture_origin,
    directory_id,
)
from slimemold.adapters.antigravity.antigravity_startup import (
    STARTUP_FILE,
    StartupPaths,
    digest,
    path_field,
    prepare_startup,
    read_role,
)
from slimemold.runtime.child_runs import RUN_LOG, log_path
from slimemold.runtime.files import replace_file
from slimemold.runtime.launch_records import (
    AGENT,
    LAUNCH,
    METADATA,
    Kind,
    Launch,
    Member,
    clock_directory,
    ended,
    started,
)
from slimemold.runtime.layout import valid_name
from slimemold.runtime.self_exit import processes
from slimemold.sessions.launcher import check_start, runtime_python
from slimemold.spores.attempt_origin import unique_fields

EFFORT_LEVELS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
PERMANENT_AGENT_TOOLS = (
    "read_file",
    "edit_file",
    "write_file",
    "run_command",
    "search_web",
    "schedule",
    "send_message",
    "manage_task",
    "generate_image",
    "define_subagent",
    "invoke_subagent",
    "manage_subagents",
)


@dataclass(frozen=True)
class Invocation:
    model: str
    effort: str
    role: Path
    message: str | None
    ack: bool
    dispatched: bool = True
    tail: tuple[str, ...] = ()


def _prompt_interactive_message(tail: tuple[str, ...]) -> str | None:
    for index, arg in enumerate(tail):
        if arg == "--prompt-interactive" and index + 1 < len(tail):
            return tail[index + 1]
    return None


def invocation(args: Sequence[str]) -> Invocation:
    match args:
        case (model, effort, role, *tail_list):
            tail = tuple(tail_list)
        case _:
            raise ValueError("expected a dispatched Antigravity role and one initial message")
    if any(
        not value.strip() or not value.isprintable() or value.startswith("-")
        for value in (model, effort)
    ):
        raise ValueError("invalid model or effort")
    _, sep, suffix = model.rpartition("-")
    if sep and suffix in EFFORT_LEVELS and suffix != effort:
        raise ValueError(f"effort {effort!r} does not match model {model!r}")
    prompt = path_field(role)
    if prompt.parent.parent.name == "spores":
        match tail:
            case ("--", message):
                ack = False
            case (flag, "--", message) if flag == ACK_FLAG:
                ack = True
            case _:
                raise ValueError("expected a dispatched Antigravity role and one initial message")
        if (
            re.fullmatch(r"spore-[a-f0-9]{32}", prompt.stem) is None
            or not message.strip()
            or "\0" in message
        ):
            raise ValueError("expected a dispatched Antigravity role and one initial message")
        return Invocation(model, effort, prompt, message, ack, True, tail)
    if ACK_FLAG in tail or not valid_name(prompt.stem):
        raise ValueError(
            "expected a valid permanent Antigravity agent role without acknowledgement"
        )
    if any("\0" in arg for arg in tail):
        raise ValueError("invalid NUL byte in Antigravity launch arguments")
    prompt_message = _prompt_interactive_message(tail)
    if prompt_message is not None and not prompt_message.strip():
        raise ValueError("empty Antigravity initial prompt")
    return Invocation(model, effort, prompt, prompt_message, False, False, tail)


def app_directory(account: Path, app: Path) -> tuple[int, int]:
    if app.resolve(strict=True) != app or app == account.resolve(strict=True):
        raise ValueError(
            "expected a canonical private Antigravity home, separate from the account home"
        )
    return directory_id(app.lstat())


def args_digest(args: Sequence[str]) -> str:
    return digest(json.dumps(list(args)))


def prepare_antigravity(  # noqa: PLR0913
    args: Sequence[str],
    *,
    account_home: Path,
    app_home: Path,
    state_home: Path,
    fleet_root: Path,
    hooklinesinker: Path,
    origin_env: Mapping[str, str],
    permanent_settings: Mapping[str, object] | None = None,
) -> str:
    python = runtime_python(Path(sys.prefix), Path(__file__), isolated=bool(sys.flags.isolated))
    check_start(python, account_home)
    return origin_handoff(
        python,
        args,
        account_home=account_home,
        app_home=app_home,
        state_home=state_home,
        fleet_root=fleet_root,
        hooklinesinker=hooklinesinker,
        origin_env=origin_env,
        permanent_settings=permanent_settings,
    )


def origin_handoff(  # noqa: PLR0913
    python: Path,
    args: Sequence[str],
    *,
    account_home: Path,
    app_home: Path,
    state_home: Path,
    fleet_root: Path,
    hooklinesinker: Path,
    origin_env: Mapping[str, str],
    permanent_settings: Mapping[str, object] | None = None,
) -> str:
    launch = invocation(args)
    if not all(path.is_absolute() for path in (app_home, state_home, fleet_root, hooklinesinker)):
        raise ValueError("expected absolute Antigravity launch paths")
    app_id = app_directory(account_home, app_home)
    if not hooklinesinker.is_file() or not os.access(hooklinesinker, os.X_OK):
        raise ValueError("expected an explicit executable Hooklinesinker path")
    read_role(launch.role)
    if not launch.dispatched:
        if any(key in origin_env for key in (*ORIGIN_KEYS, ORIGIN_DEADLINE)):
            raise ValueError("permanent Antigravity agent cannot take a dispatch origin")
        assignment: dict[str, str] = {}
        target = None
        deadline = None
    else:
        if permanent_settings is not None:
            raise ValueError("permanent settings cannot be used for a dispatched spore")
        assignment = {key: origin_env[key] for key in ORIGIN_KEYS if key in origin_env}
        target = capture_origin(assignment, launch.role, state_home)
        raw_deadline = origin_env.get(ORIGIN_DEADLINE)
        if launch.ack != (raw_deadline is not None) or (launch.ack and target is None):
            raise ValueError(
                "Antigravity origin acknowledgement requires its assigned origin and deadline"
            )
        deadline = None if raw_deadline is None else OriginDeadline.until(raw_deadline)
        if deadline is not None:
            deadline.remaining_ns()
    return json.dumps(
        {
            "python": str(python),
            "args": args_digest(args),
            "account_home": str(account_home),
            "app_home": str(app_home),
            "app_id": app_id,
            "state_home": str(state_home),
            "fleet_root": str(fleet_root),
            "hooklinesinker": str(hooklinesinker),
            "assignment": assignment,
            "origin_id": list(target.directory_id) if target is not None else None,
            "deadline": [deadline.unix_seconds, deadline.monotonic_limit_ns]
            if deadline is not None
            else None,
            "permanent_settings": dict(permanent_settings)
            if permanent_settings is not None
            else None,
        }
    )


def decode_deadline(raw: object, *, required: bool) -> OriginDeadline | None:
    match raw:
        case None if not required:
            return None
        case [int(unix), int(monotonic)] if (
            required and type(unix) is int and type(monotonic) is int and unix > 0
        ):
            deadline = OriginDeadline(unix, monotonic)
            deadline.remaining_ns()
            return deadline
        case _:
            raise ValueError("invalid Antigravity origin acknowledgement handoff")


def _prepare_permanent_launch(
    launch: Invocation,
    app: Path,
    state: Path,
    env: Mapping[str, str],
) -> tuple[Launch | None, Member | None, dict[str, str] | None]:
    role_text = read_role(launch.role)
    tools = ", ".join(PERMANENT_AGENT_TOOLS)
    agent_markdown = (
        f"---\n"
        f"name: {json.dumps(launch.role.stem)}\n"
        f"description: Fleet agent {launch.role.stem}\n"
        f"subagent: false\n"
        f"tools: [{tools}]\n"
        f"---\n\n"
        f"{role_text.lstrip()}"
    )
    replace_file(app / ".gemini/config/agents" / f"{launch.role.stem}.md", agent_markdown)
    agent_env, launch_id_env = env.get(AGENT, ""), env.get(LAUNCH, "")
    agent_name = agent_env if valid_name(agent_env) else launch.role.stem
    launch_id = launch_id_env if re.fullmatch(r"[0-9a-f]{32}", launch_id_env) else uuid4().hex
    pid = os.getpid()
    launch_rec = Launch(agent_name, launch_id, clock_directory(state) / "launches", str(app))
    member_rec = Member(Kind.ANTIGRAVITY, uuid4().hex, pid, pid)
    try:
        started(launch_rec, member_rec, processes())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"slimemold launch antigravity: could not record launch: {error}", file=sys.stderr)
        return None, None, None
    payload = {
        "agent": agent_name,
        "launch_id": launch_id,
        "member_id": member_rec.id,
        "state_home": str(state),
    }
    return launch_rec, member_rec, payload


def link_fleet_root(app: Path, fleet_root: Path) -> None:
    link = app / fleet_root.name
    try:
        with suppress(FileExistsError):
            link.symlink_to(fleet_root, target_is_directory=True)
        if link.resolve() == fleet_root.resolve():
            return
        problem = "something else is in its place"
    except (OSError, RuntimeError) as error:
        problem = str(error)
    print(
        f"slimemold launch antigravity: no link {link} to {fleet_root}: {problem}", file=sys.stderr
    )


def _antigravity_argv(
    launch: Invocation,
    initial: str | None,
    permanent_settings: Mapping[str, object] | None,
    *,
    sandboxed: bool,
    sandbox_checkout: Path | None = None,
) -> tuple[str, ...]:
    if launch.dispatched:
        if initial is None:
            raise ValueError("dispatched Antigravity spore requires an initial message")
        settings: dict[str, object] = {"enableTerminalSandbox": False}
        if sandbox_checkout is not None:
            settings["trustedWorkspaces"] = [str(sandbox_checkout)]
        return (
            "agy",
            "--model",
            launch.model,
            "--effort",
            launch.effort,
            *(("--no-server",) if sandbox_checkout is not None else ()),
            *(("--settings", json.dumps(settings)) if sandboxed else ()),
            "--prompt-interactive",
            initial,
        )
    return (
        "agy",
        "--agent",
        launch.role.stem,
        "--model",
        launch.model,
        "--effort",
        launch.effort,
        *(("--settings", json.dumps(permanent_settings)) if permanent_settings is not None else ()),
        *launch.tail,
    )


def _run_log(launch: Invocation, record: Launch | None, clock: Path) -> dict[str, str]:
    if launch.dispatched:
        handle = launch.role.stem
        return {RUN_LOG: str(log_path(clock, handle, handle.removeprefix("spore-")))}
    return {} if record is None else {RUN_LOG: str(log_path(clock, record.agent, record.id))}


def _select_app_home(
    account: Path, app: Path, sandbox_app_home: Path | None, *, dispatched: bool
) -> Path:
    if sandbox_app_home is None:
        return app
    if not dispatched:
        raise ValueError("sandboxed Antigravity home is only valid for a dispatched spore")
    app_directory(account, sandbox_app_home)
    return sandbox_app_home


def exec_antigravity(  # noqa: PLR0913, PLR0915
    handoff: str,
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    sandbox: tuple[str, ...] = (),
    sandbox_exec: Callable[[Sequence[str], Mapping[str, str]], Never] | None = None,
    sandbox_app_home: Path | None = None,
    sandbox_checkout: Path | None = None,
) -> Never:
    python = str(
        runtime_python(Path(sys.prefix), Path(__file__), isolated=bool(sys.flags.isolated))
    )
    try:
        data = json.loads(handoff, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("invalid Antigravity launch handoff") from None
    if (
        not isinstance(data, dict)
        or data.get("python") != python
        or data.get("args") != args_digest(args)
    ):
        raise ValueError("Antigravity injection changed the pinned launch")
    launch = invocation(args)
    account, app = path_field(data.get("account_home")), path_field(data.get("app_home"))
    if list(app_directory(account, app)) != data.get("app_id"):
        raise ValueError("the Antigravity home changed during injection")
    app = _select_app_home(account, app, sandbox_app_home, dispatched=launch.dispatched)
    state = path_field(data.get("state_home"))
    assignment = data.get("assignment")
    if not isinstance(assignment, dict):
        raise TypeError("invalid Antigravity origin assignment handoff")
    target = capture_origin(assignment, launch.role, state)
    if (list(target.directory_id) if target is not None else None) != data.get("origin_id"):
        raise ValueError("the Antigravity origin directory changed during injection")
    deadline = decode_deadline(data.get("deadline"), required=launch.ack)
    permanent_settings = data.get("permanent_settings")
    if permanent_settings is not None and (
        launch.dispatched or not isinstance(permanent_settings, dict)
    ):
        raise ValueError("invalid Antigravity permanent settings handoff")
    paths = StartupPaths(
        launch.role, app, path_field(data.get("fleet_root")), path_field(data.get("hooklinesinker"))
    )
    link_fleet_root(app, paths.fleet_root)
    launch_rec: Launch | None = None
    member_rec: Member | None = None
    launch_record_payload: dict[str, str] | None = None
    if not launch.dispatched:
        launch_rec, member_rec, launch_record_payload = _prepare_permanent_launch(
            launch, app, state, env
        )
    initial, slot = prepare_startup(
        paths,
        launch.message,
        target,
        deadline=deadline,
        dispatched=launch.dispatched,
        launch_record=launch_record_payload,
    )
    omit = {*ORIGIN_KEYS, ORIGIN_DEADLINE, "ANTIGRAVITY_CONVERSATION_ID", *METADATA}
    child = {key: value for key, value in env.items() if key not in omit}
    child.update(HOME=str(app), ANTIGRAVITY_HOME=str(app), XDG_STATE_HOME=str(state))
    if not launch.dispatched:
        child.setdefault("XDG_CONFIG_HOME", str(account / ".config"))
        child.setdefault("XDG_DATA_HOME", str(account / ".local/share"))
    child.update(_run_log(launch, launch_rec, clock_directory(state)))
    child[STARTUP_FILE] = str(slot)
    argv = (
        *sandbox,
        *_antigravity_argv(
            launch,
            initial,
            permanent_settings,
            sandboxed=bool(sandbox),
            sandbox_checkout=sandbox_checkout,
        ),
    )
    try:
        if deadline is not None:
            deadline.remaining_ns()
        if sandbox_exec is not None:
            sandbox_exec(argv, child)
        os.execvpe(argv[0], argv, child)  # noqa: S606
    except (OSError, ValueError):
        with suppress(OSError):
            slot.unlink(missing_ok=True)
        if launch_rec is not None and member_rec is not None:
            with suppress(OSError, ValueError, RuntimeError):
                ended(launch_rec, member_rec, int(time.time()))
        raise
