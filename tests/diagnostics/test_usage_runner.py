import json
import sys
from datetime import time
from pathlib import Path

import pytest

from slimemold.diagnostics.usage_config import Settings
from slimemold.diagnostics.usage_runner import (
    RingleaderFailed,
    RingleaderMalformed,
    RingleaderNotInstalled,
    RingleaderOutputLimit,
    RingleaderTimeout,
    build_argv,
    invoke_argv,
    run_daily,
)


def _settings(ringleader: str = "rl", **overrides: object) -> Settings:
    return Settings(
        at=time(6, 0),
        zone="Europe/Berlin",
        roots={
            "claude": (Path("/synthetic/claude/projects"),),
            "codex": (Path("/synthetic/codex-a"), Path("/synthetic/codex-b")),
        },
        ringleader=ringleader,
        **overrides,  # type: ignore[arg-type]
    )


def test_build_argv_uses_exclusive_and_passes_no_exclusions() -> None:
    argv = build_argv("/synthetic/bin/rl", _settings(), "2026-03-29")
    assert argv == [
        "/synthetic/bin/rl",
        "usage",
        "daily",
        "--zone",
        "Europe/Berlin",
        "--day",
        "2026-03-29",
        "--totals",
        "--source",
        "claude",
        "exclusive",
        "/synthetic/claude/projects",
        "--source",
        "codex",
        "exclusive",
        "/synthetic/codex-a",
        "--source",
        "codex",
        "exclusive",
        "/synthetic/codex-b",
    ]
    assert "--exclude-id" not in argv


def test_run_daily_missing_ringleader_on_path() -> None:
    with pytest.raises(RingleaderNotInstalled) as info:
        run_daily(_settings("definitely-missing-rl-binary"), "2026-03-29", env={"PATH": ""})
    assert info.value.code == "ringleader_not_installed"


def test_run_daily_missing_explicit_ringleader_path(tmp_path: Path) -> None:
    missing = str(tmp_path / "no-such-rl")
    with pytest.raises(RingleaderNotInstalled) as info:
        run_daily(_settings(missing), "2026-03-29", env={})
    assert info.value.code == "ringleader_not_installed"
    assert missing not in str(info.value)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_invoke_exit_0_and_exit_1_with_json_succeed_and_discard_stderr(exit_code: int) -> None:
    payload = {"version": 1, "kind": "usage_daily_totals", "complete": exit_code == 0}
    script = (
        "import json, sys; "
        "sys.stderr.write('SECRET_STDERR_PATH /private/session/123\\n' * 10_000); "
        f"sys.stdout.write(json.dumps({payload!r})); "
        f"sys.exit({exit_code})"
    )
    result = invoke_argv(
        [sys.executable, "-c", script],
        env={},
        timeout_seconds=10,
        max_output_bytes=1024 * 1024,
    )
    assert result == payload


def test_invoke_continuous_stdout_still_enforces_timeout() -> None:
    script = (
        "import sys, time\n"
        "while True:\n"
        "    sys.stdout.write('x' * 1024)\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.01)\n"
    )
    with pytest.raises(RingleaderTimeout):
        invoke_argv(
            [sys.executable, "-c", script],
            env={},
            timeout_seconds=0.3,
            max_output_bytes=50 * 1024 * 1024,
        )


def test_invoke_exit_1_without_json_fails_without_leaking_text() -> None:
    script = (
        "import sys; "
        "sys.stderr.write('CANARY_STDERR_SECRET\\n'); "
        "sys.stdout.write('CANARY_STDOUT_SECRET'); "
        "sys.exit(1)"
    )
    with pytest.raises(RingleaderFailed) as info:
        invoke_argv(
            [sys.executable, "-c", script],
            env={},
            timeout_seconds=10,
            max_output_bytes=1024 * 1024,
        )
    assert info.value.code == "ringleader_failed"
    assert "CANARY" not in str(info.value)


def test_invoke_exit_2_with_json_still_fails() -> None:
    script = f"import sys; sys.stdout.write({json.dumps({'version': 1})!r}); sys.exit(2)"
    with pytest.raises(RingleaderFailed):
        invoke_argv(
            [sys.executable, "-c", script],
            env={},
            timeout_seconds=10,
            max_output_bytes=1024 * 1024,
        )


def test_invoke_exit_0_with_malformed_or_nan_json_raises_malformed() -> None:
    for body in ("", "not-json", '{"x": NaN}', "[1, 2, 3]"):
        script = f"import sys; sys.stdout.write({body!r}); sys.exit(0)"
        with pytest.raises(RingleaderMalformed) as info:
            invoke_argv(
                [sys.executable, "-c", script],
                env={},
                timeout_seconds=10,
                max_output_bytes=1024 * 1024,
            )
        assert info.value.code == "ringleader_malformed"


def test_invoke_timeout_kills_process() -> None:
    script = "import time; time.sleep(30)"
    with pytest.raises(RingleaderTimeout) as info:
        invoke_argv(
            [sys.executable, "-c", script],
            env={},
            timeout_seconds=0.3,
            max_output_bytes=1024 * 1024,
        )
    assert info.value.code == "ringleader_timeout"


def test_invoke_output_limit_kills_process() -> None:
    script = "import sys; sys.stdout.write('a' * 500000); sys.stdout.flush()"
    with pytest.raises(RingleaderOutputLimit) as info:
        invoke_argv(
            [sys.executable, "-c", script],
            env={},
            timeout_seconds=10,
            max_output_bytes=4096,
        )
    assert info.value.code == "ringleader_output_limit"
