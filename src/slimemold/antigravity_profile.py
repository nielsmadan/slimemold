import json
import os
from pathlib import Path

from slimemold.launcher_file import AntigravityProfile


def require_antigravity_profile(home: Path, profile: AntigravityProfile) -> None:
    config = home / ".gemini/config"
    settings = home / ".gemini/antigravity-cli/settings.json"
    for path in (config, settings):
        if path.resolve(strict=True) != path:
            raise ValueError("the Antigravity configuration must stay in the Antigravity home")
    for directory, folders, files in os.walk(config, onerror=_raise):
        if any((Path(directory) / entry).is_symlink() for entry in (*folders, *files)):
            raise ValueError(f"the Antigravity configuration must not hold links: {directory}")
    _require_settings(_json_object(settings), profile)
    _require_hooks(_json_object(config / "hooks.json"), profile)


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


def _require_hooks(hooks: dict[str, object], profile: AntigravityProfile) -> None:
    ingest = f"{profile.hooklinesinker} ingest --agent antigravity --event SessionStart"
    ingest_group = _group_running(hooks, ingest, "Hooklinesinker ingestion")
    startup_group = _group_running(hooks, profile.startup_hook, "startup")
    # Antigravity runs the groups of an event in name order.
    if startup_group <= ingest_group:
        raise ValueError("the Antigravity startup hook must run after Hooklinesinker ingestion")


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
