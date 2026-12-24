import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

HOME_KEYS = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "pi": "PI_CODING_AGENT_DIR"}
APPROVAL = Path("APPROVAL.md")


@dataclass(frozen=True)
class Agent:
    name: str
    harness: str
    model: str
    effort: str
    cwd: str | None
    prompt: str
    restart: str | None = None
    keepalive: bool = False
    wake: str | None = None
    group: str | None = field(default=None, compare=False)


def valid_name(name: str) -> bool:
    return re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name) is not None


def required_string(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"{key}: expected a non-empty printable string")
    return value


def daily_time(data: Mapping[str, object], key: str) -> str | None:
    if key not in data:
        return None
    value = required_string(data, key)
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError(f"{key}: expected HH:MM")
    return value


def parse_agent(name: str, manifest: str, layers: list[tuple[Path, str]]) -> Agent:
    if not valid_name(name):
        raise ValueError(f"invalid agent name: {name!r}")
    data = tomllib.loads(manifest)
    if unknown := data.keys() - {
        "harness",
        "model",
        "effort",
        "cwd",
        "restart",
        "keepalive",
        "wake",
    }:
        raise ValueError(f"unknown agent keys: {', '.join(sorted(unknown))}")
    harness = required_string(data, "harness")
    if harness not in HOME_KEYS:
        raise ValueError(f"unknown harness: {harness!r}")
    model = required_string(data, "model")
    if harness == "pi" and not re.fullmatch(r"[^/\s]+/\S+", model):
        raise ValueError("Pi model must include provider/model")
    effort = required_string(data, "effort")
    restart, wake = (daily_time(data, key) for key in ("restart", "wake"))
    keepalive = data.get("keepalive", False)
    if keepalive is not True and keepalive is not False:
        raise ValueError("keepalive: expected a boolean")
    if keepalive and wake is not None:
        raise ValueError("wake: keepalive already launches this agent")
    cwd = required_string(data, "cwd") if "cwd" in data else None
    prompt = "\n\n".join(f"# {path.as_posix()}\n\n{body.rstrip()}" for path, body in layers)
    return Agent(
        name, harness, model, effort, cwd, prompt + "\n" if layers else "", restart, keepalive, wake
    )


def read_source(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected a regular file: {path}")
    return path.read_text(encoding="utf-8")


def with_approval(root: Path, paths: Sequence[Path]) -> list[Path]:
    first, *rest = paths
    present = (root / APPROVAL).exists(follow_symlinks=False)
    return [first, *([APPROVAL] if present else []), *rest]


def raise_walk_error(error: OSError) -> None:
    raise error


def load_agents(root: Path) -> list[Agent]:
    agents: dict[str, Agent] = {}
    for folder, dirs, files in root.walk(on_error=raise_walk_error):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        if "agent.toml" not in files:
            continue
        manifest = folder / "agent.toml"
        if folder.name in agents:
            raise ValueError(f"{manifest}: duplicate agent name {folder.name!r}")
        rel = folder.relative_to(root)
        paths = [parent / "AGENTS.md" for parent in [*reversed(rel.parents), rel]]
        layers = [
            (p, read_source(root / p))
            for p in with_approval(root, paths)
            if (root / p).exists(follow_symlinks=False)
        ]
        try:
            agent = parse_agent(folder.name, read_source(manifest), layers)
            agents[folder.name] = replace(agent, group=rel.parent.name or None)
        except ValueError as exc:
            raise ValueError(f"{manifest}: {exc}") from exc
    return sorted(agents.values(), key=lambda a: a.name)
