import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.adapters.codex import codex_start_failure as failure
from slimemold.runtime.launch_records import MAX_RECORD
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process

ATTEMPT = "a" * 32
AGENT = f"spore-{ATTEMPT}"
ROOT = Generation(12, 100)


def test_refusal_is_bound_to_attempt_and_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = {12: Process(0, datetime.fromtimestamp(100, UTC), "fixture")}
    monkeypatch.setattr("slimemold.adapters.codex.codex_start_failure.os.getpid", lambda: 12)
    monkeypatch.setattr(failure, "processes", lambda: table)
    env = {
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path),
        "SLIMEMOLD_LAUNCH_AGENT": AGENT,
        "SLIMEMOLD_LAUNCH_ID": ATTEMPT[:8],
    }
    failure.write_failure(env, "codex-cli 9.9.9")
    directory = tmp_path / "slimemold/clock"
    expected = failure.diagnostic("codex-cli 9.9.9")
    assert failure.read_failure(directory, ATTEMPT, AGENT, ROOT) == expected
    assert failure.read_failure(directory, ATTEMPT, AGENT, Generation(12, 101)) is None
    assert failure.read_failure(directory, ATTEMPT, AGENT, None) is None
    assert failure.read_failure(directory, ATTEMPT, "spore-" + "b" * 32, ROOT) is None
    path = directory / "codex-start-failures" / f"{ATTEMPT}.json"
    assert list((directory / "codex-start-failures").iterdir()) == [path]
    valid = json.loads(path.read_text())
    path.write_text(json.dumps({**valid, "agent": "spore-" + "b" * 32}))
    assert failure.read_failure(directory, ATTEMPT, AGENT, ROOT) is None
    path.write_text(json.dumps({**valid, "message": "unrelated launcher failure"}))
    assert failure.read_failure(directory, ATTEMPT, AGENT, ROOT) is None
    path.write_text('{"attempt":')
    assert failure.read_failure(directory, ATTEMPT, AGENT, ROOT) is None
    path.write_text(json.dumps({"attempt": ATTEMPT}))
    assert failure.read_failure(directory, ATTEMPT, AGENT, ROOT) is None
    path.write_text("[" * 1500 + "]" * 1500)
    assert failure.read_failure(directory, ATTEMPT, AGENT, ROOT) is None
    path.write_text("x" * (MAX_RECORD + 1))
    assert failure.read_failure(directory, ATTEMPT, AGENT, ROOT) is None
    path.write_text("{}")
    path.chmod(0o644)
    assert failure.read_failure(directory, ATTEMPT, AGENT, ROOT) is None


def test_failure_record_ignores_non_dispatch_and_mismatched_metadata(tmp_path: Path) -> None:
    env = {
        "XDG_STATE_HOME": str(tmp_path),
        "SLIMEMOLD_LAUNCH_AGENT": AGENT,
        "SLIMEMOLD_LAUNCH_ID": "b" * 8,
    }
    failure.write_failure(env, "codex-cli 9.9.9")
    assert not (tmp_path / "slimemold").exists()
