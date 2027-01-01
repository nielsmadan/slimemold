import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

HOME_KEYS = {
    "claude": "CLAUDE_CONFIG_DIR",
    "codex": "CODEX_HOME",
    "pi": "PI_CODING_AGENT_DIR",
    "antigravity": "ANTIGRAVITY_HOME",
}
HARNESS_PROVIDERS = {"claude": "anthropic", "codex": "openai", "antigravity": "google"}
APPROVAL = Path("APPROVAL.md")
STRENGTHS = Path("strengths.toml")
LEVELS = Path("spores/levels.toml")

WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")


@dataclass(frozen=True)
class Engine:
    harness: str
    model: str
    effort: str

    @property
    def provider(self) -> str:
        return HARNESS_PROVIDERS.get(self.harness) or self.model.partition("/")[0]

    @property
    def bare_model(self) -> str:
        return self.model.removeprefix(f"{self.provider}/")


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
    wake_days: tuple[int, ...] = ()
    strength: str | None = None
    others: tuple[Engine, ...] = ()
    restart_only_idle: bool = False
    managed_start: bool = False

    @property
    def own(self) -> Engine:
        return Engine(self.harness, self.model, self.effort)

    @property
    def engines(self) -> tuple[Engine, ...]:
        return (self.own, *self.others)

    def on(self, provider: str | None) -> Engine | None:
        return next((engine for engine in self.engines if engine.provider == provider), None)


type Row = dict[str, Engine]


MAX_JOB_NAME_LENGTH = 60


def valid_name(name: str) -> bool:
    return re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name) is not None


def validate_job_name(name: str) -> str:
    if not valid_name(name) or len(name) > MAX_JOB_NAME_LENGTH:
        raise ValueError(
            f"job name must be a lowercase fleet name of at most {MAX_JOB_NAME_LENGTH} characters"
        )
    return name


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


def weekdays(data: Mapping[str, object], key: str) -> tuple[int, ...]:
    if key not in data:
        return ()
    value = data[key]
    if (
        not isinstance(value, list)
        or not value
        or not all(day in WEEKDAYS for day in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"{key}: expected a list of distinct days out of {', '.join(WEEKDAYS)}")
    return tuple(sorted(WEEKDAYS.index(day) for day in value))


def opencode_session(attempt: str) -> str:
    if re.fullmatch(r"[0-9a-f]{32}", attempt) is None:
        raise ValueError("invalid OpenCode dispatch attempt")
    return f"ses_{attempt}"


def opencode_attempt(prompt: Path, session: str) -> str:
    attempt = prompt.stem.removeprefix("spore-")
    if prompt.name != f"spore-{attempt}.md" or session != opencode_session(attempt):
        raise ValueError("the OpenCode task role must name its dispatch attempt")
    return attempt


def validate_opencode_engine(model: str, effort: str) -> None:
    if any(
        not value or not value.isprintable() or value.startswith("-") for value in (model, effort)
    ):
        raise ValueError("invalid model or effort")
    provider, sep, model_id = model.partition("/")
    if (
        not sep
        or not provider
        or not model_id
        or "#" in model
        or any(char.isspace() for char in model)
    ):
        raise ValueError("expected a provider/model for OpenCode")
    if "#" in effort or any(char.isspace() for char in effort):
        raise ValueError("invalid effort for OpenCode")


def parse_engine(
    data: Mapping[str, object], harnesses: Collection[str] = tuple(HOME_KEYS)
) -> Engine:
    harness = required_string(data, "harness")
    if harness not in harnesses:
        raise ValueError(f"unknown harness: {harness!r}")
    model = required_string(data, "model")
    if harness == "pi" and not re.fullmatch(r"[^/\s]+/\S+", model):
        raise ValueError("Pi model must include provider/model")
    effort = required_string(data, "effort")
    if harness == "opencode":
        validate_opencode_engine(model, effort)
    return Engine(harness, model, effort)


def parse_side(provider: str, value: object) -> Engine:
    if not isinstance(value, dict) or value.keys() != {"harness", "model", "effort"}:
        raise ValueError("expected a table of harness, model and effort")
    engine = parse_engine(value)
    if engine.provider != provider:
        raise ValueError(f"its engine is on {engine.provider}")
    return engine


def parse_strengths(text: str) -> dict[str, Row]:
    rows: dict[str, Row] = {}
    for name, sides in tomllib.loads(text).items():
        if not isinstance(sides, dict) or not sides:
            raise ValueError(f"{name}: expected one engine for each provider")
        rows[name] = {}
        for provider, value in sides.items():
            try:
                rows[name][provider] = parse_side(provider, value)
            except ValueError as exc:
                raise ValueError(f"{name}.{provider}: {exc}") from exc
    for name, row in rows.items():
        first = next(iter(rows))
        if row.keys() != rows[first].keys():
            raise ValueError(f"{name}: names other providers than {first}")
    return rows


def fitting_row(agent: Agent, rows: Mapping[str, Row]) -> str | None:
    own = agent.own
    same = [
        name
        for name, row in rows.items()
        if own.provider in row and row[own.provider].bare_model == own.bare_model
    ]
    exact = [name for name in same if rows[name][own.provider].effort == own.effort]
    found = exact if len(same) > 1 else same
    return found[0] if len(found) == 1 else None


def with_strength(agent: Agent, rows: Mapping[str, Row]) -> Agent:
    if agent.strength is not None and agent.strength not in rows:
        raise ValueError(f"strength: {STRENGTHS} has no row {agent.strength!r}")
    name = agent.strength or fitting_row(agent, rows)
    if name is None:
        return agent
    others = tuple(e for provider, e in rows[name].items() if provider != agent.own.provider)
    return replace(agent, strength=name, others=others)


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
        "restart_only_idle",
        "keepalive",
        "wake",
        "wake_days",
        "strength",
        "managed_start",
    }:
        raise ValueError(f"unknown agent keys: {', '.join(sorted(unknown))}")
    own = parse_engine(data)
    restart, wake = (daily_time(data, key) for key in ("restart", "wake"))
    restart_only_idle = data.get("restart_only_idle", False)
    if restart_only_idle is not True and restart_only_idle is not False:
        raise ValueError("restart_only_idle: expected a boolean")
    if "restart_only_idle" in data and restart is None:
        raise ValueError("restart_only_idle: needs restart for the time of day")
    keepalive = data.get("keepalive", False)
    if keepalive is not True and keepalive is not False:
        raise ValueError("keepalive: expected a boolean")
    if keepalive and wake is not None:
        raise ValueError("wake: keepalive already launches this agent")
    wake_days = weekdays(data, "wake_days")
    if wake_days and wake is None:
        raise ValueError("wake_days: needs wake for the time of day")
    managed_start = data.get("managed_start", False)
    if managed_start is not True and managed_start is not False:
        raise ValueError("managed_start: expected a boolean")
    cwd = required_string(data, "cwd") if "cwd" in data else None
    prompt = "\n\n".join(f"# {path.as_posix()}\n\n{body.rstrip()}" for path, body in layers)
    return Agent(
        name,
        own.harness,
        own.model,
        own.effort,
        cwd,
        prompt + "\n" if layers else "",
        restart,
        keepalive,
        wake,
        wake_days=wake_days,
        strength=required_string(data, "strength") if "strength" in data else None,
        restart_only_idle=restart_only_idle,
        managed_start=managed_start,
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


def load_strengths(root: Path) -> dict[str, Row]:
    path = root / STRENGTHS
    if not path.exists(follow_symlinks=False):
        return {}
    try:
        return parse_strengths(read_source(path))
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _load_one_agent(root: Path, folder: Path, rows: Mapping[str, Row] | None) -> Agent:
    manifest = folder / "agent.toml"
    rel = folder.relative_to(root)
    paths = [parent / "AGENTS.md" for parent in [*reversed(rel.parents), rel]]
    layers = [
        (p, read_source(root / p))
        for p in with_approval(root, paths)
        if (root / p).exists(follow_symlinks=False)
    ]
    try:
        parsed = parse_agent(folder.name, read_source(manifest), layers)
        agent = parsed if rows is None else with_strength(parsed, rows)
    except ValueError as exc:
        raise ValueError(f"{manifest}: {exc}") from exc
    return replace(agent, group=rel.parent.name or None)


def load_agents(root: Path, *, ignore_errors: bool = False) -> list[Agent]:
    rows: Mapping[str, Row] | None
    if ignore_errors:
        try:
            if not root.is_dir():
                return []
            rows = load_strengths(root)
        except (OSError, ValueError, RecursionError):
            rows = None
    else:
        rows = load_strengths(root)
    agents: dict[str, Agent] = {}
    seen: set[str] = set()
    on_error = None if ignore_errors else raise_walk_error
    try:
        for folder, dirs, files in root.walk(on_error=on_error):
            dirs[:] = sorted(d for d in dirs if d != ".git")
            if "agent.toml" not in files:
                continue
            manifest = folder / "agent.toml"
            if folder.name in seen:
                if not ignore_errors:
                    raise ValueError(f"{manifest}: duplicate agent name {folder.name!r}")
                agents.pop(folder.name, None)
                continue
            seen.add(folder.name)
            try:
                agents[folder.name] = _load_one_agent(root, folder, rows)
            except (OSError, ValueError, RecursionError):
                if not ignore_errors:
                    raise
    except OSError:
        if not ignore_errors:
            raise
    return sorted(agents.values(), key=lambda a: a.name)
