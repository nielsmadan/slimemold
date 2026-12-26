import json
import os
import sys
from pathlib import Path

import pytest

from slimemold.adapters.claude.claude_spawn import export_relay

RELAY = {"mcpServers": {"bellhop": {"command": "bellhop", "args": ["_relay"]}}}


@pytest.mark.parametrize("mode", ["missing", "malformed", "wrong", "valid"])
def test_export_checks_packaged_relay_and_scopes_environment(tmp_path: Path, mode: str) -> None:
    role = tmp_path / "spore-fixture.md"
    role.write_text("Fixture role")
    bellhop = tmp_path / "bellhop"
    fake = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
assert sys.argv[1:4] == ["integration", "export", "claude"]
assert sys.argv[4] == "--to"
assert "FIXTURE_EXTRA" not in os.environ
path = Path(sys.argv[5]) / "bellhop-mcp.json"
if {mode!r} == "malformed":
    path.write_text("{{invalid")
elif {mode!r} == "wrong":
    path.write_text("{{}}")
elif {mode!r} == "valid":
    path.write_text(json.dumps({RELAY!r}))
"""
    bellhop.write_text(fake)
    bellhop.chmod(0o700)
    env = {
        "PATH": str(tmp_path) + os.pathsep + os.defpath,
        "HOME": str(tmp_path),
        "FIXTURE_EXTRA": "fixture canary",
    }
    if mode != "valid":
        with pytest.raises(ValueError):
            export_relay(role, env)
        assert not (role.parent / role.stem).exists()
    else:
        relay = export_relay(role, env)
        assert relay == role.parent / role.stem / "bellhop-mcp.json"
        assert json.loads(relay.read_text()) == RELAY
        assert relay.stat().st_mode & 0o777 == 0o600
