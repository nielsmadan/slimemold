import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from slimemold.runtime import launch_records as records

CODEX_LAUNCH_ID = "1a2b3c4d"
HARNESS_EXIT = 23
CODEX_ON_FIXTURE_PLATFORM = """
import sys
from types import SimpleNamespace
from slimemold.adapters.codex import codex_host

codex_host.sys = SimpleNamespace(platform="darwin", stderr=sys.stderr)
raise SystemExit(codex_host.main(sys.argv[1:]))
"""
FAKE_HARNESS = r"""#!/bin/sh
if [ "${SLIMEMOLD_LAUNCH_ID+x}" ] || [ "${SLIMEMOLD_LAUNCH_AGENT+x}" ]; then
    printf '%s\n' 'launch metadata leaked to the native command' >&2
    exit 90
fi
if [ "$1" = --version ]; then
    printf '%s\n' "$FIXTURE_CODEX_VERSION"
    exit "${FIXTURE_VERSION_EXIT:-0}"
fi
if [ -n "$FIXTURE_PAYLOAD" ]; then printf payload > "$FIXTURE_PAYLOAD"; fi
if [ "${0##*/}" = claude ] && [ -z "$SLIMEMOLD_EXIT_ADAPTER" ]; then exit 91; fi
if [ -n "$FIXTURE_MEMBER" ]; then
    attempt=0
    while [ "$attempt" -lt 100 ]; do
        set -- "$XDG_STATE_HOME"/slimemold/clock/launches/*."$FIXTURE_MEMBER".*.json
        [ -f "$1" ] && exit 23
        attempt=$((attempt + 1))
        /bin/sleep 0.05
    done
    printf 'no launch record for %s\n' "$FIXTURE_MEMBER" >&2
    exit 92
fi
exit 23
"""


def fixture_env(root: Path, binary_name: str, launch_id: str) -> dict[str, str]:
    binary = root / binary_name
    binary.write_text(FAKE_HARNESS)
    binary.chmod(0o700)
    return {
        "HOME": str(root),
        "PATH": f"{root}:/usr/bin:/bin",
        "XDG_STATE_HOME": str(root),
        records.AGENT: "test-agent",
        records.LAUNCH: launch_id,
    }


def run_adapter(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        [sys.executable, "-I", *args], env=env, capture_output=True, check=False, timeout=9
    )
    assert result.returncode == HARNESS_EXIT, result.stderr
    return result


def ended_member(launch: records.Launch, kind: records.Kind) -> dict[str, object]:
    (path,) = launch.directory.glob(f"*.{kind}.*.json")
    deadline = time.monotonic() + 3
    while (record := records.read_member(path))["ended_at"] is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert isinstance(record["ended_at"], int)
    return record


@pytest.mark.parametrize("recordable", [True, False])
def test_claude_host_recording_does_not_change_child_exit(tmp_path: Path, recordable: bool) -> None:
    kind = records.Kind.CLAUDE
    env = fixture_env(tmp_path, kind.harness, "1" * 32) | {
        "FIXTURE_MEMBER": kind if recordable else "",
        "CLAUDE_CONFIG_DIR": "/homes/claude",
    }
    launch = records.identity(env, kind)
    assert launch is not None
    if not recordable:
        launch.directory.parent.mkdir(parents=True)
        launch.directory.write_text("occupied")
    run_adapter(["-m", "slimemold.claude_host", "--session-id", "native-1"], env)
    if not recordable:
        assert launch.directory.read_text() == "occupied"
        return
    record = ended_member(launch, kind)
    assert record["member"] == "claude"
    assert (record["session_id"], record["home"]) == ("native-1", "/homes/claude")


CLAUDE_WHERE_NAMES_RESOLVE_SLOWLY = """
import socket
import sys
import time
from slimemold.adapters.claude import claude_host


def stalled(name=""):
    time.sleep(30)
    return name


socket.getfqdn = stalled
raise SystemExit(claude_host.launch(sys.argv[1:]))
"""


def test_claude_host_starts_without_resolving_a_host_name(tmp_path: Path) -> None:
    env = fixture_env(tmp_path, "claude", "1" * 32) | {"FIXTURE_MEMBER": ""}
    run_adapter(["-c", CLAUDE_WHERE_NAMES_RESOLVE_SLOWLY, "--session-id", "native-1"], env)


@pytest.mark.parametrize(
    ("version", "untested"),
    [
        pytest.param("codex-cli 0.172.0", False, id="0.172.0"),
        pytest.param("codex-cli 0.179.0", False, id="0.179.0"),
        pytest.param("codex-cli 0.180.0", False, id="0.180.0"),
        pytest.param("codex-cli 0.181.0", True, id="0.181.0"),
    ],
)
def test_codex_hosts_record_two_members_of_one_launch(
    tmp_path: Path, version: str, untested: bool
) -> None:
    env = fixture_env(tmp_path, "codex", CODEX_LAUNCH_ID) | {"FIXTURE_CODEX_VERSION": version}
    server, terminal = records.Kind.CODEX_SERVER, records.Kind.CODEX_TERMINAL
    launch = records.identity(env, server)
    assert launch is not None
    entry = ["-c", CODEX_ON_FIXTURE_PLATFORM]
    with tempfile.TemporaryDirectory(prefix="slimemold-codex-", dir="/tmp") as runtime:
        endpoint = f"unix://{runtime}/codex-test-agent-{CODEX_LAUNCH_ID}.sock"
        server_result = run_adapter(
            [*entry, "app-server", "--listen", endpoint], env | {"FIXTURE_MEMBER": server}
        )
        terminal_result = run_adapter(
            [*entry, "--remote", endpoint], env | {"FIXTURE_MEMBER": terminal}
        )
    expected_stderr = (
        f"slimemold: untested Codex version: {version}; "
        "tested: codex-cli 0.172.0, codex-cli 0.179.0, codex-cli 0.180.0\n".encode()
        if untested
        else b""
    )
    assert server_result.stderr == expected_stderr
    assert terminal_result.stderr == b"slimemold: terminal not paired; self-exit unavailable\n"
    app, tty = ended_member(launch, server), ended_member(launch, terminal)
    assert [(row["member"], row["launch_id"]) for row in (app, tty)] == [
        (server, CODEX_LAUNCH_ID),
        (terminal, CODEX_LAUNCH_ID),
    ]
    assert app["member_id"] != tty["member_id"]
    assert app["owner"] != tty["owner"]


@pytest.mark.parametrize("role", ["server", "terminal"])
@pytest.mark.parametrize(
    ("version", "probe_exit", "detected"),
    [
        pytest.param("codex-cli 0.171.9", "0", "codex-cli 0.171.9", id="0.171.9"),
        pytest.param("codex-cli 0.179.0", "1", "unavailable", id="probe-exit-1"),
        pytest.param("bad\x1b[31m\nforged", "0", "unavailable", id="control-chars"),
    ],
)
def test_unsupported_codex_refuses_before_payload(
    tmp_path: Path, role: str, version: str, probe_exit: str, detected: str
) -> None:
    payload = tmp_path / "payload"
    env = fixture_env(tmp_path, "codex", CODEX_LAUNCH_ID) | {
        "FIXTURE_CODEX_VERSION": version,
        "FIXTURE_VERSION_EXIT": probe_exit,
        "FIXTURE_PAYLOAD": str(payload),
    }
    launch = records.identity(env, records.Kind.CODEX_TERMINAL)
    assert launch is not None
    with tempfile.TemporaryDirectory(prefix="slimemold-codex-", dir="/tmp") as runtime:
        endpoint = f"unix://{runtime}/codex-test-agent-{CODEX_LAUNCH_ID}.sock"
        args = ["app-server", "--listen", endpoint] if role == "server" else ["--remote", endpoint]
        result = subprocess.run(
            [sys.executable, "-I", "-c", CODEX_ON_FIXTURE_PLATFORM, *args],
            env=env,
            capture_output=True,
            check=False,
            timeout=9,
        )
    assert result.returncode == 1
    assert result.stderr.decode() == (
        f"slimemold: unsupported Codex version: {detected}; "
        "minimum: codex-cli 0.172.0; "
        "tested: codex-cli 0.172.0, codex-cli 0.179.0, codex-cli 0.180.0\n"
    )
    assert not payload.exists()
    assert not launch.directory.exists()


def test_terminal_refusal_does_not_write_server_failure_record(tmp_path: Path) -> None:
    attempt = "a" * 32
    env = fixture_env(tmp_path, "codex", attempt[:8]) | {
        records.AGENT: f"spore-{attempt}",
        "FIXTURE_CODEX_VERSION": "codex-cli 0.171.9",
    }
    endpoint = f"unix://{tmp_path}/codex-spore-{attempt}-{attempt[:8]}.sock"
    result = subprocess.run(
        [sys.executable, "-I", "-c", CODEX_ON_FIXTURE_PLATFORM, "--remote", endpoint],
        env=env,
        capture_output=True,
        check=False,
        timeout=9,
    )
    assert result.returncode == 1
    assert b"codex-cli 0.171.9" in result.stderr
    assert not (tmp_path / "slimemold/clock/codex-start-failures").exists()


@pytest.mark.parametrize("role", ["server", "terminal"])
def test_timed_out_version_probe_is_unavailable(tmp_path: Path, role: str) -> None:
    env = fixture_env(tmp_path, "codex", CODEX_LAUNCH_ID)
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\nexec /bin/sleep 8\n")
    binary.chmod(0o700)
    endpoint = f"unix://{tmp_path}/codex-test-agent-{CODEX_LAUNCH_ID}.sock"
    args = ["app-server", "--listen", endpoint] if role == "server" else ["--remote", endpoint]
    result = subprocess.run(
        [sys.executable, "-I", "-c", CODEX_ON_FIXTURE_PLATFORM, *args],
        env=env,
        capture_output=True,
        check=False,
        timeout=9,
    )
    assert result.returncode == 1
    assert result.stderr == (
        b"slimemold: unsupported Codex version: unavailable; "
        b"minimum: codex-cli 0.172.0; "
        b"tested: codex-cli 0.172.0, codex-cli 0.179.0, codex-cli 0.180.0\n"
    )


@pytest.mark.parametrize("role", ["server", "terminal"])
def test_non_ascii_version_probe_is_unavailable(tmp_path: Path, role: str) -> None:
    env = fixture_env(tmp_path, "codex", CODEX_LAUNCH_ID)
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\nprintf '\\377'\n")
    binary.chmod(0o700)
    endpoint = f"unix://{tmp_path}/codex-test-agent-{CODEX_LAUNCH_ID}.sock"
    args = ["app-server", "--listen", endpoint] if role == "server" else ["--remote", endpoint]
    result = subprocess.run(
        [sys.executable, "-I", "-c", CODEX_ON_FIXTURE_PLATFORM, *args],
        env=env,
        capture_output=True,
        check=False,
        timeout=9,
    )
    assert result.returncode == 1
    assert result.stderr == (
        b"slimemold: unsupported Codex version: unavailable; "
        b"minimum: codex-cli 0.172.0; "
        b"tested: codex-cli 0.172.0, codex-cli 0.179.0, codex-cli 0.180.0\n"
    )


def test_direct_codex_does_not_use_adapter(tmp_path: Path) -> None:
    env = fixture_env(tmp_path, "codex", CODEX_LAUNCH_ID)
    env.pop(records.AGENT)
    env.pop(records.LAUNCH)
    payload = tmp_path / "direct-payload"
    env["FIXTURE_PAYLOAD"] = str(payload)
    result = subprocess.run(
        [str(tmp_path / "codex"), "--remote", "example"],
        env=env,
        capture_output=True,
        check=False,
        timeout=9,
    )
    assert result.returncode == HARNESS_EXIT
    assert payload.read_text() == "payload"
