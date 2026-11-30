import json
import os
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

from slimemold.layout import HOME_KEYS, Agent, load_agents, required_string

BEGIN = "# BEGIN slimemold managed agents"
END = "# END slimemold managed agents"


@dataclass(frozen=True)
class Settings:
    agents_dir: Path
    prompt_dir: Path
    wrapper_dir: Path
    bellhop_config: Path
    default_cwd: Path
    homes: dict[str, Path]


def load_settings(path: Path) -> Settings:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    fields = ("agents_dir", "prompt_dir", "wrapper_dir", "bellhop_config", "default_cwd")
    if unknown := data.keys() - {*fields, "homes"}:
        raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
    homes = data.get("homes")
    if not isinstance(homes, dict) or homes.keys() - HOME_KEYS.keys():
        raise ValueError("homes: expected a table keyed by harness")
    base = path.absolute().parent
    paths = {key: base / Path(required_string(data, key)).expanduser() for key in fields}
    resolved_homes = {key: base / Path(required_string(homes, key)).expanduser() for key in homes}
    return Settings(homes=resolved_homes, **paths)


def quoted(value: str | Path) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def render_agent(agent: Agent, settings: Settings) -> str:
    home = settings.homes.get(agent.harness)
    if home is None:
        raise ValueError(f"{agent.name}: missing homes.{agent.harness}")
    command = [
        str(settings.wrapper_dir / f"fleet-{agent.harness}"),
        agent.model,
        agent.effort,
        str(settings.prompt_dir / f"{agent.name}.md"),
    ]
    lines = [
        f"[agents.{agent.name}]",
        f"harness = {quoted(agent.harness)}",
        f"cwd = {quoted(agent.cwd or settings.default_cwd)}",
        f"command = {json.dumps(command, ensure_ascii=False)}",
        f"env = {{ {HOME_KEYS[agent.harness]} = {quoted(home)} }}",
    ]
    if agent.harness == "codex":
        lines.append(f"server_command = {json.dumps([*command, 'app-server'], ensure_ascii=False)}")
    return "\n".join(lines)


def merge_config(existing: str, entries: list[str]) -> str:
    tomllib.loads(existing)
    lines = existing.splitlines(keepends=True)
    markers = [
        (i, s.rstrip("\r\n")) for i, s in enumerate(lines) if s.rstrip("\r\n") in (BEGIN, END)
    ]
    block = "\n\n".join(entries)
    managed = f"{BEGIN}\n{block}\n{END}\n"
    match markers:
        case []:
            prefix = existing + ("\n" if existing and not existing.endswith("\n") else "")
            result = prefix + managed
        case [(start, begin), (finish, end)] if (begin, end) == (BEGIN, END):
            result = "".join([*lines[:start], managed, *lines[finish + 1 :]])
        case _:
            raise ValueError("unpaired or repeated slimemold markers in bellhop config")
    tomllib.loads(result)
    return result


def replace_file(path: Path, contents: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink: {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(contents)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def synchronize(settings: Settings) -> list[str]:
    agents = load_agents(settings.agents_dir)
    path = settings.bellhop_config
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"expected a regular bellhop config: {path}")
    existing = path.read_bytes().decode("utf-8") if path.exists() else ""
    merged = merge_config(existing, [render_agent(a, settings) for a in agents])
    for agent in agents:
        replace_file(settings.prompt_dir / f"{agent.name}.md", agent.prompt)
    if merged != existing:
        replace_file(path, merged)
    return [a.name for a in agents]
