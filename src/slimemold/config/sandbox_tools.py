from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

BROWSER = "browser"
WORKER_LETTERS = 12


@dataclass(frozen=True)
class ToolFolder:
    default: str
    moved_by: tuple[tuple[str, str], ...] = ()

    def path(self, account: Path, env: Mapping[str, str]) -> Path:
        for variable, below in self.moved_by:
            if value := env.get(variable):
                if not Path(value).is_absolute():
                    raise ValueError(f"{variable}: expected an absolute path")
                return Path(value) / below
        return account / self.default


def _cargo(name: str) -> ToolFolder:
    return ToolFolder(f".cargo/{name}", (("CARGO_HOME", name),))


def _pnpm(name: str) -> ToolFolder:
    return ToolFolder(
        f"Library/pnpm/{name}", (("PNPM_HOME", name), ("XDG_DATA_HOME", f"pnpm/{name}"))
    )


TOOLS: Mapping[str, tuple[ToolFolder, ...]] = {
    "cargo": (_cargo("registry"), _cargo("git"), _cargo("advisory-dbs")),
    "npm": (
        ToolFolder(".npm", (("npm_config_cache", ""), ("NPM_CONFIG_CACHE", ""))),
        ToolFolder("Library/Caches/node-gyp"),
    ),
    "pnpm": (
        _pnpm("store"),
        _pnpm("package-manager-store"),
        ToolFolder("Library/Caches/pnpm", (("XDG_CACHE_HOME", "pnpm"),)),
    ),
    "swift": (ToolFolder("Library/Caches/org.swift.swiftpm"),),
    "mise": (
        ToolFolder(".local/state/mise", (("MISE_STATE_DIR", ""), ("XDG_STATE_HOME", "mise"))),
        ToolFolder("Library/Caches/mise", (("MISE_CACHE_DIR", ""), ("XDG_CACHE_HOME", "mise"))),
    ),
    "gh": (
        ToolFolder(".local/state/gh", (("XDG_STATE_HOME", "gh"),)),
        ToolFolder(".cache/gh", (("XDG_CACHE_HOME", "gh"),)),
    ),
    "uv": (ToolFolder(".cache/uv", (("UV_CACHE_DIR", ""), ("XDG_CACHE_HOME", "uv"))),),
    BROWSER: (),
    "caches": (ToolFolder(".cache", (("XDG_CACHE_HOME", ""),)), ToolFolder("Library/Caches")),
}

# macOS starts no sandbox inside another, so a tool that brings its own has to leave it off.
TOOL_NOTES: Mapping[str, str] = {
    BROWSER: (
        "Give `agent-browser` a path under `${TMPDIR:-/tmp}` for each screenshot, PDF or other "
        "file it saves: its default folder is read-only here. "
        "Use a path in your clone only for a file that belongs to the result."
    ),
    "swift": (
        "Your commands run in a macOS sandbox, which cannot start another one. "
        "Pass `--disable-sandbox` to `swift build`, `swift package`, `swift run` and `swift test`."
    ),
}


def tool_folders(
    tools: Iterable[str], account: Path, env: Mapping[str, str]
) -> tuple[tuple[str, Path], ...]:
    return tuple((tool, folder.path(account, env)) for tool in tools for folder in TOOLS[tool])


def tool_env(tools: Iterable[str], worker: str) -> dict[str, str]:
    if BROWSER not in tools:
        return {}
    return {
        "AGENT_BROWSER_ARGS": "--no-sandbox",
        # Short, because the path of a socket has to fit into 104 bytes.
        "AGENT_BROWSER_SOCKET_DIR": f"/tmp/ab-{worker.removeprefix('spore-')[:WORKER_LETTERS]}",  # noqa: S108
    }


def tool_notes(tools: Iterable[str]) -> tuple[str, ...]:
    return tuple(TOOL_NOTES[tool] for tool in tools if tool in TOOL_NOTES)
