import json
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from threading import Thread
from uuid import UUID

from slimemold.runtime.files import replace_file
from slimemold.scheduler.clock_io import child_environment
from slimemold.sessions.private_terminal import PrivateTerminalSpawner, binary


def terminal_socket_name(name: str) -> str:
    return f"claude-{name}.tmux"


def export_relay(role: Path, env: Mapping[str, str], *, timeout: float = 10.0) -> Path:
    if timeout <= 0:
        raise TimeoutError("Claude MCP export deadline expired")
    scoped = child_environment(env)
    with tempfile.TemporaryDirectory(prefix="claude-mcp-", dir=role.parent) as temp:
        relay = Path(temp) / "bellhop-mcp.json"
        result = subprocess.run(
            (binary("bellhop", scoped), "integration", "export", "claude", "--to", temp),
            env=scoped,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        if result.returncode or relay.is_symlink() or not relay.is_file():
            raise ValueError("could not export Bellhop's Claude MCP configuration")
        content = json.loads(relay.read_text())
        if content != {"mcpServers": {"bellhop": {"command": "bellhop", "args": ["_relay"]}}}:
            raise ValueError("unexpected Bellhop Claude MCP configuration")
    target = role.parent / role.stem / "bellhop-mcp.json"
    replace_file(target, json.dumps(content) + "\n", durable=True)
    return target


class ClaudeSpawner(PrivateTerminalSpawner):
    def __init__(
        self,
        directory: Path,
        cwd: Path,
        env: Mapping[str, str],
        *,
        managed: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__(directory, cwd, env, "claude", managed=managed)
        self._runtime = Path(env["BELLHOP_RUNTIME_DIR"])

    def __call__(self, argv: tuple[str, ...]) -> subprocess.Popen[bytes]:
        match argv:
            case (
                "fleet-claude",
                _,
                _,
                role,
                "--session-id",
                session,
                "--mcp-config",
                relay,
                "--",
                _,
            ):
                name = Path(role).stem
                attempt = UUID(session)
                if session != str(attempt) or name != f"spore-{attempt.hex}":
                    raise ValueError("the Claude task role must name its dispatch attempt")
                if not Path(relay).is_absolute():
                    raise ValueError("expected an absolute Bellhop Claude MCP config file")
            case _:
                raise ValueError(
                    "expected a fleet-claude launch with a native session ID and MCP config"
                )
        child = self._terminal(
            (*self._launcher, *argv[1:]), self._runtime / terminal_socket_name(name), name
        )
        Thread(target=child.wait, daemon=True).start()
        return child
