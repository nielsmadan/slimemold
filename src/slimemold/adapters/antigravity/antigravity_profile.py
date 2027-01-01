import json
import os
from pathlib import Path

from slimemold.config.launcher_file import AntigravityProfile, antigravity_hook_command

EXIT_HOOK_EVENTS = ("PreInvocation", "PreToolUse", "Stop")
EXIT_HOOK_MODULE = "slimemold.antigravity_exit_hook"


def hook_definitions() -> dict[str, object]:
    startup = {
        "type": "command",
        "command": antigravity_hook_command(),
        "timeout": 15,
    }
    exit_hook = {
        "type": "command",
        "command": antigravity_hook_command(EXIT_HOOK_MODULE),
        "timeout": 5,
    }
    return {
        "zz-callboard-autojoin": {"SessionStart": [startup]},
        "slimemold-exit": {
            "PreInvocation": [exit_hook],
            "PreToolUse": [{"matcher": ".*", "hooks": [exit_hook]}],
            "Stop": [exit_hook],
        },
    }


def require_antigravity_profile(
    home: Path, profile: AntigravityProfile, *, permanent: bool = False
) -> None:
    config = home / ".gemini/config"
    settings = home / ".gemini/antigravity-cli/settings.json"
    for path in (config, settings):
        if path.resolve(strict=True) != path:
            raise ValueError("the Antigravity configuration must stay in the Antigravity home")
    for directory, folders, files in os.walk(config, onerror=_raise):
        if any((Path(directory) / entry).is_symlink() for entry in (*folders, *files)):
            raise ValueError(f"the Antigravity configuration must not hold links: {directory}")
    _require_settings(_json_object(settings), profile)
    _require_hooks(_json_object(config / "hooks.json"), profile, permanent=permanent)


def _raise(error: OSError) -> None:
    raise error


def _json_object(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict):
        return data
    raise ValueError(f"{path}: expected a JSON object")


def _require_settings(settings: dict[str, object], profile: AntigravityProfile) -> None:
    wrong = [
        key
        for key, value in profile.required_settings.items()
        if _canonical(settings.get(key)) != _canonical(value)
    ]
    if wrong:
        raise ValueError(f"Antigravity settings without the required value: {', '.join(wrong)}")


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, default=repr)


def _require_hooks(
    hooks: dict[str, object], profile: AntigravityProfile, *, permanent: bool = False
) -> None:
    ingest = f"{profile.hooklinesinker} ingest --agent antigravity --event SessionStart"
    ingest_group = _group_running(hooks, ingest, "Hooklinesinker ingestion")
    startup_group = _group_running(hooks, profile.startup_hook, "startup")
    # Antigravity runs the groups of an event in name order.
    if startup_group <= ingest_group:
        raise ValueError("the Antigravity startup hook must run after Hooklinesinker ingestion")
    if permanent:
        for event_name in EXIT_HOOK_EVENTS:
            if not _has_exit_hook(hooks, event_name):
                raise ValueError(f"missing Antigravity {event_name} hook for {EXIT_HOOK_MODULE}")


def _is_exit_command(handler: object) -> bool:
    return (
        isinstance(handler, dict)
        and handler.get("type") == "command"
        and isinstance(command := handler.get("command"), str)
        and EXIT_HOOK_MODULE in command.split()
    )


def _has_exit_hook(hooks: dict[str, object], event_name: str) -> bool:
    for group in hooks.values():
        if (
            not isinstance(group, dict)
            or group.get("enabled") is False
            or not isinstance(entries := group.get(event_name), list)
        ):
            continue
        if event_name == "PreToolUse":
            if any(
                isinstance(entry, dict)
                and entry.get("matcher") in (None, "", "*", ".*")
                and isinstance(nested := entry.get("hooks"), list)
                and any(_is_exit_command(handler) for handler in nested)
                for entry in entries
            ):
                return True
        elif any(_is_exit_command(handler) for handler in entries):
            return True
    return False


def _group_running(hooks: dict[str, object], command: str, label: str) -> str:
    names = [
        name
        for name, group in hooks.items()
        if isinstance(group, dict)
        and group.get("enabled") is not False
        and isinstance(handlers := group.get("SessionStart"), list)
        for handler in handlers
        if isinstance(handler, dict)
        and handler.get("type") == "command"
        and handler.get("command") == command
    ]
    if len(names) != 1:
        raise ValueError(f"expected one Antigravity SessionStart hook for {label}")
    return names[0]
