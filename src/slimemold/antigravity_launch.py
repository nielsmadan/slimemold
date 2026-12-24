import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from slimemold.antigravity_origin import (
    ACK_FLAG,
    ORIGIN_DEADLINE,
    ORIGIN_KEYS,
    OriginDeadline,
    capture_origin,
    directory_id,
)
from slimemold.antigravity_startup import (
    STARTUP_FILE,
    StartupPaths,
    digest,
    path_field,
    prepare_startup,
    read_role,
)
from slimemold.attempt_origin import unique_fields
from slimemold.launcher import check_start, runtime_python


@dataclass(frozen=True)
class Invocation:
    model: str
    effort: str
    role: Path
    message: str
    ack: bool


def invocation(args: Sequence[str]) -> Invocation:
    match args:
        case (model, effort, role, "--", message):
            ack = False
        case (model, effort, role, flag, "--", message) if flag == ACK_FLAG:
            ack = True
        case _:
            raise ValueError("expected a dispatched Antigravity role and one initial message")
    if any(
        not value.strip() or not value.isprintable() or value.startswith("-")
        for value in (model, effort)
    ):
        raise ValueError("invalid model or effort")
    prompt = path_field(role)
    if (
        prompt.parent.parent.name != "spores"
        or re.fullmatch(r"spore-[a-f0-9]{32}", prompt.stem) is None
        or not message.strip()
        or "\0" in message
    ):
        raise ValueError("expected a dispatched Antigravity role and one initial message")
    return Invocation(model, effort, prompt, message, ack)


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
) -> str:
    launch = invocation(args)
    if not all(path.is_absolute() for path in (app_home, state_home, fleet_root, hooklinesinker)):
        raise ValueError("expected absolute Antigravity launch paths")
    app_id = app_directory(account_home, app_home)
    if not hooklinesinker.is_file() or not os.access(hooklinesinker, os.X_OK):
        raise ValueError("expected an explicit executable Hooklinesinker path")
    read_role(launch.role)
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


def exec_antigravity(handoff: str, args: Sequence[str], *, env: Mapping[str, str]) -> Never:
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
    state = path_field(data.get("state_home"))
    assignment = data.get("assignment")
    if not isinstance(assignment, dict):
        raise TypeError("invalid Antigravity origin assignment handoff")
    target = capture_origin(assignment, launch.role, state)
    if (list(target.directory_id) if target is not None else None) != data.get("origin_id"):
        raise ValueError("the Antigravity origin directory changed during injection")
    deadline = decode_deadline(data.get("deadline"), required=launch.ack)
    paths = StartupPaths(
        launch.role, app, path_field(data.get("fleet_root")), path_field(data.get("hooklinesinker"))
    )
    initial, slot = prepare_startup(paths, launch.message, target, deadline=deadline)
    omit = {*ORIGIN_KEYS, ORIGIN_DEADLINE, "ANTIGRAVITY_CONVERSATION_ID"}
    child = {key: value for key, value in env.items() if key not in omit}
    child.update(HOME=str(app), XDG_STATE_HOME=str(state))
    child[STARTUP_FILE] = str(slot)
    argv = (
        "agy",
        "--model",
        launch.model,
        "--effort",
        launch.effort,
        "--prompt-interactive",
        initial,
    )
    try:
        if deadline is not None:
            deadline.remaining_ns()
        os.execvpe(argv[0], argv, child)  # noqa: S606
    except (OSError, ValueError):
        with suppress(OSError):
            slot.unlink(missing_ok=True)
        raise
