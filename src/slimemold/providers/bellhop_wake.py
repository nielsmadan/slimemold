import json
import os
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from slimemold.scheduler.clock_io import child_environment

Ability = Literal["supported", "unsupported", "unknown"]
PROBE = '[agents.probe]\nharness = "claude"\nwake_command = ["/bin/true"]\n'
WITHIN = 10
HELP_COMMANDS = (
    ("bellhop", "start", "announce", "--help"),
    ("bellhop", "start", "status", "--help"),
    ("bellhop", "start", "complete", "--help"),
    ("bellhop", "start", "fail", "--help"),
    ("bellhop", "codex-start", "--help"),
)


def _probe_env(root: Path, base: Mapping[str, str]) -> dict[str, str]:
    homes = ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME")
    return {
        **child_environment(base),
        **dict.fromkeys(homes, str(root)),
        "HOME": str(root),
        "BELLHOP_RUNTIME_DIR": str(root / "run"),
    }


def _classify_probe(returncode: int, raw_stdout: str) -> tuple[Ability, str]:
    try:
        payload = json.loads(raw_stdout)
    except ValueError:
        return "unknown", f"bellhop launch probe returned invalid JSON (exit {returncode})"
    if not isinstance(payload, dict) or payload.get("status") != "error":
        return "unknown", f"unexpected bellhop launch probe answer (exit {returncode})"
    error = payload.get("error")
    if not isinstance(error, dict):
        return "unknown", f"bellhop launch probe omitted error object (exit {returncode})"
    code = error.get("code")
    message = str(error.get("message") or "")
    if returncode == 1 and code == "wake_command_configured":
        return "supported", "ok"
    if (
        returncode == 2  # noqa: PLR2004
        and code == "invalid_config"
        and "wake_command" in message
        and "unknown key" in message
    ):
        return "unsupported", "installed bellhop does not support wake_command"
    return "unknown", f"unexpected bellhop launch probe error (exit {returncode}, code {code!r})"


def _check_wake_config(env: Mapping[str, str], timeout: float) -> tuple[Ability, str]:
    try:
        answer = subprocess.run(
            ["bellhop", "launch", "probe", "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return "unknown", "bellhop is not on PATH"
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return "unknown", f"could not probe bellhop wake_command: {exc}"
    return _classify_probe(answer.returncode, answer.stdout)


def _check_command(
    command: tuple[str, ...], env: Mapping[str, str], timeout: float
) -> tuple[Ability, str]:
    try:
        answer = subprocess.run(
            list(command),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return "unknown", "bellhop is not on PATH"
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return "unknown", f"could not check {' '.join(command[:-1])}: {exc}"
    if answer.returncode == 0:
        return "supported", "ok"
    if answer.returncode == 2:  # noqa: PLR2004
        return "unsupported", f"installed bellhop lacks {' '.join(command[:-1])}"
    return "unknown", f"{' '.join(command[:-1])} exited {answer.returncode}"


def check_ability(
    env: Mapping[str, str] | None = None, *, timeout: float = WITHIN
) -> tuple[Ability, str]:
    source = os.environ if env is None else env
    deadline = time.monotonic() + timeout

    def remaining() -> float:
        return deadline - time.monotonic()

    with TemporaryDirectory(prefix="slimemold-wake-") as name:
        root = Path(name)
        (root / "bellhop").mkdir()
        (root / "bellhop/config.toml").write_text(PROBE, encoding="utf-8")
        isolated = _probe_env(root, source)
        left = remaining()
        if left <= 0:
            return "unknown", "bellhop wake_command probe timed out"
        status, detail = _check_wake_config(isolated, left)
        if status != "supported":
            return status, detail
        for command in HELP_COMMANDS:
            left = remaining()
            if left <= 0:
                return "unknown", "bellhop capability check timed out"
            status, detail = _check_command(command, isolated, left)
            if status != "supported":
                return status, detail
    return "supported", "ok"
