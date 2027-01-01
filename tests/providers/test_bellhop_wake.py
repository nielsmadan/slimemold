import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from slimemold.providers import bellhop_wake


def _install_fake_bellhop(directory: Path, body: str) -> dict[str, str]:
    exe = directory / "bellhop"
    exe.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    os.chmod(exe, stat.S_IRWXU)
    return {"PATH": f"{directory}:/usr/bin:/bin"}


def test_supported_when_wake_config_and_subcommands_exist(tmp_path: Path) -> None:
    env = _install_fake_bellhop(
        tmp_path,
        """import json, sys, os
from pathlib import Path
if sys.argv[1:3] == ["launch", "probe"]:
    cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "bellhop" / "config.toml"
    assert "wake_command" in cfg.read_text()
    print(json.dumps({
        "schema_version": 1,
        "status": "error",
        "exit_code": 1,
        "error": {"code": "wake_command_configured", "message": "cannot launch 'probe'"},
    }))
    sys.exit(1)
if sys.argv[1] == "start" and sys.argv[2] in ("announce", "status", "complete", "fail"):
    sys.exit(0)
if sys.argv[1:] == ["codex-start", "--help"]:
    sys.exit(0)
sys.exit(2)
""",
    )
    assert bellhop_wake.check_ability(env, timeout=60) == ("supported", "ok")


def test_capability_probes_share_one_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    times = iter((0.0, 1.0, 7.0, 11.0))
    seen: list[tuple[str, float]] = []
    monkeypatch.setattr(bellhop_wake, "time", SimpleNamespace(monotonic=lambda: next(times)))

    def probe(env: object, timeout: float) -> tuple[bellhop_wake.Ability, str]:
        seen.append(("probe", timeout))
        return "supported", "ok"

    def command(
        command: tuple[str, ...], env: object, timeout: float
    ) -> tuple[bellhop_wake.Ability, str]:
        seen.append((" ".join(command), timeout))
        return "supported", "ok"

    monkeypatch.setattr(bellhop_wake, "_check_wake_config", probe)
    monkeypatch.setattr(bellhop_wake, "_check_command", command)
    assert bellhop_wake.check_ability({}, timeout=10) == (
        "unknown",
        "bellhop capability check timed out",
    )
    assert seen == [("probe", 9.0), ("bellhop start announce --help", 3.0)]


def test_unsupported_when_bellhop_rejects_wake_command_key(tmp_path: Path) -> None:
    env = _install_fake_bellhop(
        tmp_path,
        """import json, sys
print(json.dumps({
    "schema_version": 1,
    "status": "error",
    "exit_code": 2,
    "error": {"code": "invalid_config", "message": "agents.probe.wake_command: unknown key"},
}))
sys.exit(2)
""",
    )
    status, detail = bellhop_wake.check_ability(env)
    assert status == "unsupported"
    assert "wake_command" in detail


def test_unsupported_when_codex_start_or_start_subcommand_missing(tmp_path: Path) -> None:
    env = _install_fake_bellhop(
        tmp_path,
        """import json, sys
if sys.argv[1:3] == ["launch", "probe"]:
    print(json.dumps({
        "schema_version": 1,
        "status": "error",
        "exit_code": 1,
        "error": {"code": "wake_command_configured", "message": "configured"},
    }))
    sys.exit(1)
if sys.argv[1] == "codex-start":
    sys.exit(2)
sys.exit(0)
""",
    )
    status, detail = bellhop_wake.check_ability(env)
    assert status == "unsupported"
    assert "codex-start" in detail


def test_unknown_when_bellhop_missing_or_returns_unexpected_output(tmp_path: Path) -> None:
    assert bellhop_wake.check_ability({"PATH": str(tmp_path)})[0] == "unknown"

    env = _install_fake_bellhop(tmp_path, 'print("not json")\n')
    status, detail = bellhop_wake.check_ability(env)
    assert status == "unknown"
    assert "invalid JSON" in detail

    env2_dir = tmp_path / "other"
    env2_dir.mkdir()
    env2 = _install_fake_bellhop(
        env2_dir,
        """import json, sys
print(json.dumps({"schema_version": 1, "status": "error", "error": {"code": "store_error"}}))
sys.exit(1)
""",
    )
    assert bellhop_wake.check_ability(env2)[0] == "unknown"
