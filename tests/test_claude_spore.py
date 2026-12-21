import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from dispatch_cli_fixture import (
    CONTROLLER,
    Fleet,
    dispatch,
    fail_before_join,
    prepare_fleet,
    shim,
    stop_fleet,
    wait_until,
)
from slimemold.attempt_members import recover_launch
from slimemold.attempt_snapshot import read_snapshot
from slimemold.bindings import binding_store
from slimemold.dispatch import transaction
from slimemold.self_exit import processes

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="Claude native HTTP ownership uses macOS lsof"
)


@pytest.fixture
def claude_fleet() -> Iterator[Fleet]:
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("Claude spore fixture needs tmux")
    with tempfile.TemporaryDirectory(prefix="claude-spore-", dir="/tmp") as directory:
        path = Path(directory).resolve()
        f = prepare_fleet(
            path,
            tmux,
            "claude",
            "claude",
            '[claude-high]\nharness="claude"\nmodel="claude-opus-5-5"\neffort="high"\n'
            '[claude-xhigh]\nharness="claude"\nmodel="claude-fable-5-2"\neffort="medium"\n',
        )
        bins = f.path / "bin"
        bindings = binding_store(f.env)
        bindings.parent.mkdir(parents=True)
        bindings.touch(mode=0o600)
        host_entry = path / "fixture-host.py"
        host_entry.write_text(
            "import sys\nfrom pathlib import Path\nfrom slimemold import claude_host, attempt_shutdown\n"
            "if Path('legacy-host').exists():\n"
            "    def legacy(directory, observes, close, **kwargs):\n"
            "        Path('legacy-poll').touch()\n"
            "        kwargs.pop('include_retirements', None)\n"
            "        return attempt_shutdown.accept_pinned_shutdown(directory, observes, close, **kwargs)\n"
            "    claude_host.accept_pinned_shutdown = legacy\n"
            "raise SystemExit(claude_host.launch(sys.argv[1:]))\n"
        )
        fixture = Path(__file__).with_name("claude_spore_fixture.py").resolve()
        shim(bins / "claude", "exec " + shlex.join((sys.executable, str(fixture))) + ' "$@"')
        shim(
            bins / "fleet-claude",
            'printf "launched\\n" >> launches\n'
            "[ ! -f subscription-unavailable ] || exit 1\n"
            "export SLIMEMOLD_LAUNCH_ID=" + uuid4().hex + "\n"
            'export SLIMEMOLD_LAUNCH_AGENT="$(basename "$3" .md)"\n'
            "model=$1; effort=$2; role=$3; shift 3\n"
            "exec "
            + shlex.join((sys.executable, "-I", str(host_entry)))
            + ' --model "$model" --effort "$effort" --fixture-role "$role" "$@"',
        )
        try:
            yield f
        finally:
            stop_fleet(f)


def ready(f: Fleet, profile: str, model: str, effort: str) -> tuple[str, str, int]:
    request = dispatch(f, profile)
    started = f.controller("spore", "start", request)
    assert started["state"] == "waiting"
    attempt = str(started["attempt"])
    sid = str(UUID(attempt))
    wait_until(
        lambda: (
            (f.path / "native.json").exists() and bool(list((f.state / "launches").glob("*.json")))
        )
    )
    info = f.json("native.json")
    assert (info["session"], info["model"], info["effort"]) == (sid, model, effort)
    assert Path(info["home"]).resolve() == f.path / "claude"
    assert info["inherited"] is False
    assert Path(info["relay"]).is_relative_to(f.state / "spores")
    assert Path(info["role"]).stem == "spore-" + attempt
    assert (f.path / "brief.md").read_text() in info["brief"]
    assert f.controller("spore", "start", request)["state"] == "waiting"
    assert f.worker("callboard", "join", "spore-" + attempt)["handle"] == "spore-" + attempt
    unavailable = f.path / "start-unavailable"
    unavailable.touch()
    error = f.controller("spore", "start", request, ok=False)
    unavailable.unlink()
    assert "bellhop" in error["error"]
    delivery = f.json("delivery.json")
    challenge = delivery["body"].split()[-1].removesuffix(".")
    assert f.worker("spore", "answer", attempt, challenge)["state"] == "waiting"
    (f.path / "start-confirmed").touch()
    assert f.controller("spore", "start", request)["state"] == "ready"
    assert f.json("delivery.json") == delivery
    assert f.controller("spore", "start", request)["session"] == sid
    assert (f.path / "launches").read_text() == "launched\n"
    launch = recover_launch(f.state, attempt)
    assert launch is not None
    pid = int(info["pid"])
    assert next(pin.pid for pin in launch.processes if pin.part == "child") == pid
    return attempt, sid, pid


@pytest.mark.parametrize(
    ("profile", "model", "effort"),
    [("claude-high", "claude-opus-5-5", "high"), ("claude-xhigh", "claude-fable-5-2", "medium")],
)
def test_claude_fixture_dispatch_and_verified_close(
    claude_fleet: Fleet, profile: str, model: str, effort: str
) -> None:
    f = claude_fleet
    attempt, sid, pid = ready(f, profile, model, effort)
    # A dropped task can be finished only on its lead's recorded decision.
    decision = f.controller("spore", "drop", attempt, "--reason", "Withdrawn")
    finish = (
        "spore",
        "finish",
        "--dropped",
        str(decision["decision"]),
        "--summary",
        "Fixture finished",
    )
    receipt = str(f.worker(*finish)["receipt"])
    assert (
        "already finished; use spore close"
        in f.controller("spore", "retire", attempt, ok=False)["error"]
    )
    close = ("spore", "close", receipt)
    (f.path / "lead").write_text("other")
    assert "only the dispatching lead" in f.controller(*close, ok=False)["error"]
    (f.path / "lead").unlink()
    assert f.controller(*close)["state"] == "requested"
    assert f.controller(*close)["state"] == "requested"
    (f.path / "ambiguous-report").touch()
    (f.path / "allow-stop").touch()
    wait_until((f.path / "finish-stop").exists)
    assert f.controller(*close)["state"] == "requested"
    (f.path / "allow-idle").touch()
    wait_until((f.path / "ambiguity-observed").exists)
    assert f.controller(*close)["state"] == "requested"
    assert pid in processes()
    (f.path / "ambiguous-report").unlink()
    wait_until(lambda: f.controller(*close)["state"] == "accepted")
    wait_until(
        lambda: (f.path / "shutdowns").exists() and (f.path / "shutdowns").read_text() == sid + "\n"
    )
    assert pid in processes()
    (f.path / "allow-exit").touch()
    wait_until(lambda: f.controller(*close)["state"] == "exited")
    assert f.controller(*close)["state"] == "exited"
    assert (f.path / "shutdowns").read_text() == sid + "\n"


def test_claude_replacement_session_stays_running(claude_fleet: Fleet) -> None:
    f = claude_fleet
    attempt, sid, pid = ready(f, "claude-high", "claude-opus-5-5", "high")
    decision = f.controller("spore", "drop", attempt, "--reason", "Withdrawn")
    finish = (
        "spore",
        "finish",
        "--dropped",
        str(decision["decision"]),
        "--summary",
        "Fixture finished",
    )
    receipt = str(f.worker(*finish)["receipt"])
    replacement = str(uuid4())
    (f.path / "switch").write_text(replacement)
    (f.path / "allow-stop").touch()
    (f.path / "allow-idle").touch()
    wait_until(lambda: f.json("native.json")["session"] == replacement)
    assert f.controller("spore", "close", receipt)["state"] == "requested"
    time.sleep(1.2)
    assert f.controller("spore", "close", receipt)["state"] == "requested"
    assert f.json("native.json")["session"] == replacement != sid
    assert pid in processes()
    assert not (f.path / "shutdowns").exists()


def test_claude_refuses_missing_profile_relay_and_subscription(claude_fleet: Fleet) -> None:
    f = claude_fleet
    request = dispatch(f, "claude-high")
    profiles = f.path / "agents/spores/profiles.toml"
    original = profiles.read_text()
    profiles.write_text("")
    assert (
        "unknown or invalid dispatch profile"
        in f.controller("spore", "start", request, ok=False)["error"]
    )
    profiles.write_text(original)
    (f.path / "relay-unavailable").touch()
    assert "could not export Bellhop" in f.controller("spore", "start", request, ok=False)["error"]
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert (
            db.execute("SELECT name FROM sqlite_schema WHERE name='attempt_starts'").fetchone()
            is None
        )
    (f.path / "relay-unavailable").unlink()
    (f.path / "subscription-unavailable").touch()
    first = f.controller("spore", "start", request)
    assert first["state"] == "waiting"
    assert f.controller("spore", "start", request) == first
    wait_until((f.path / "launches").exists)
    assert (f.path / "launches").read_text() == "launched\n"


@pytest.mark.parametrize("busy", [False, True])
def test_claude_retirement_waits_for_settled_original_idle_and_verifies_exit(
    claude_fleet: Fleet, busy: bool
) -> None:
    f = claude_fleet
    if busy:
        (f.path / "hold-ready").touch()
    attempt, sid, pid = ready(f, "claude-xhigh", "claude-fable-5-2", "medium")
    if not busy:
        wait_until((f.path / "ready-idle").exists)
    retire = ("spore", "retire", attempt)
    delivery = (f.path / "delivery-log").read_text()
    (f.path / "lead").write_text("other")
    assert "only the dispatching lead" in f.controller(*retire, ok=False)["error"]
    (f.path / "lead").unlink()
    if not busy:
        (f.path / "ambiguous-report").touch()
    requested = f.controller(*retire)
    assert requested == {
        "attempt": attempt,
        "receipt": requested["receipt"],
        "state": "requested",
        "queued": False,
    }
    assert f.controller(*retire) == requested
    assert (
        "unknown dispatch finish receipt"
        in f.controller("spore", "close", requested["receipt"], ok=False)["error"]
    )
    assert (
        "this attempt has a retirement request"
        in f.controller("spore", "drop", attempt, "--reason", "fixture", ok=False)["error"]
    )
    if busy:
        assert pid in processes()
        (f.path / "allow-stop").touch()
        wait_until((f.path / "ready-stop").exists)
        assert f.controller(*retire) == requested
        (f.path / "ambiguous-report").touch()
        (f.path / "allow-idle").touch()
    wait_until((f.path / "ambiguity-observed").exists)
    assert f.controller(*retire) == requested
    assert pid in processes()
    (f.path / "ambiguous-report").unlink()
    accepted = {**requested, "state": "accepted", "queued": True}
    wait_until(lambda: f.controller(*retire) == accepted)
    wait_until(
        lambda: (f.path / "shutdowns").exists() and (f.path / "shutdowns").read_text() == sid + "\n"
    )
    assert pid in processes()
    assert (f.path / "delivery-log").read_text() == delivery
    snapshot = read_snapshot(f.state)
    assert snapshot is not None
    assert snapshot["attempts"][0]["retirement"] == "accepted"
    (f.path / "allow-exit").touch()
    exited = {**accepted, "state": "exited"}
    wait_until(lambda: f.controller(*retire) == exited)
    assert f.controller(*retire) == exited
    snapshot = read_snapshot(f.state)
    assert snapshot is not None
    assert snapshot["attempts"][0]["retirement"] == "exited"
    assert snapshot["attempts"][0]["state"] == "live"
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM attempt_finishes").fetchone() == (0,)
    assert (f.path / "shutdowns").read_text() == sid + "\n"


def test_claude_joined_unanswered_timeout_retires_after_idle(claude_fleet: Fleet) -> None:
    f = claude_fleet
    (f.path / "hold-join").touch()
    request = dispatch(f, "claude-xhigh")
    attempt = str(f.controller("spore", "start", request)["attempt"])
    sid = str(UUID(attempt))
    wait_until(
        lambda: (
            (f.path / "native.json").exists() and bool(list((f.state / "launches").glob("*.json")))
        )
    )
    assert f.worker("callboard", "join", "spore-" + attempt)["handle"] == "spore-" + attempt
    assert f.controller("spore", "start", request)["state"] == "waiting"
    with transaction(f.state, initialize=False) as db:
        assert db.execute(
            "SELECT session,answered,failure FROM attempt_readiness WHERE attempt_id=?", (attempt,)
        ).fetchone() == (sid, 0, None)
        db.execute(
            "UPDATE attempt_readiness SET deadline=? WHERE attempt_id=?",
            (int(time.time()) - 1, attempt),
        )
    f.controller("spore", "start", request, ok=False)
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT session,answered,failure FROM attempt_readiness WHERE attempt_id=?", (attempt,)
        ).fetchone() == (sid, 0, "startup reply timed out")
    pid = int(f.json("native.json")["pid"])
    retire = ("spore", "retire", attempt)
    result = subprocess.run(
        [sys.executable, "-I", "-c", CONTROLLER, *retire],
        cwd=f.path,
        env=f.env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0
    requested = json.loads(result.stdout)
    assert requested == {
        "attempt": attempt,
        "receipt": requested["receipt"],
        "state": "requested",
        "queued": False,
    }
    assert result.stderr == (
        "slimemold spore retire: request saved; no close acknowledged or exit verified. "
        "Retry spore retire with the same attempt ID to check progress. "
        "A host-queued close requires retirement support in the original host or adapter.\n"
    )
    assert f.controller(*retire) == requested
    assert pid in processes()
    (f.path / "allow-stop").touch()
    wait_until((f.path / "join-stop").exists)
    assert f.controller(*retire) == requested
    (f.path / "allow-idle").touch()
    accepted = {**requested, "state": "accepted", "queued": True}
    wait_until(lambda: f.controller(*retire) == accepted)
    wait_until((f.path / "shutdowns").exists)
    assert (f.path / "shutdowns").read_text() == sid + "\n"
    assert pid in processes()
    (f.path / "allow-exit").touch()
    exited = {**accepted, "state": "exited"}
    wait_until(lambda: f.controller(*retire) == exited)
    assert f.controller(*retire) == exited


@pytest.mark.parametrize("obstacle", ["legacy-host", "replacement"])
def test_claude_retirement_leaves_old_host_or_replacement_untouched(
    claude_fleet: Fleet, obstacle: str
) -> None:
    f = claude_fleet
    if obstacle == "legacy-host":
        (f.path / "legacy-host").touch()
    attempt, sid, pid = ready(f, "claude-high", "claude-opus-5-5", "high")
    wait_until((f.path / "ready-idle").exists)
    if obstacle == "replacement":
        replacement = str(uuid4())
        assert replacement != sid
        (f.path / "switch").write_text(replacement)
        wait_until(lambda: f.json("native.json")["session"] == replacement)
    retire = ("spore", "retire", attempt)
    requested = f.controller(*retire)
    assert requested["state"] == "requested" and requested["queued"] is False
    if obstacle == "legacy-host":
        marker = f.path / "legacy-poll"
        wait_until(marker.exists)
        previous = marker.stat().st_mtime_ns
        wait_until(lambda: marker.stat().st_mtime_ns > previous)
    assert f.controller(*retire) == requested
    assert pid in processes()
    assert not (f.path / "shutdowns").exists()
    (f.path / "stop").touch()
    wait_until(lambda: f.controller(*retire) == {**requested, "state": "exited"})
    assert not (f.path / "shutdowns").exists()


def test_claude_retires_failed_start_when_original_becomes_idle(claude_fleet: Fleet) -> None:
    f = claude_fleet
    attempt = fail_before_join(f, "claude-xhigh")
    retire = ("spore", "retire", attempt)
    requested = f.controller(*retire)
    assert requested["state"] == "requested"
    assert (
        "this attempt has a retirement request"
        in f.controller("spore", "drop", attempt, "--reason", "withdraw", ok=False)["error"]
    )
    (f.path / "ambiguous-report").touch()
    f.worker("spore", "answer", attempt, "unknown", ok=False)
    wait_until((f.path / "ambiguity-observed").exists)
    assert f.controller(*retire) == requested
    (f.path / "ambiguous-report").unlink()
    wait_until(lambda: f.controller(*retire)["state"] == "accepted")
    (f.path / "allow-exit").touch()
    wait_until(lambda: f.controller(*retire) == {**requested, "state": "exited", "queued": True})
    assert (f.path / "shutdowns").read_text() == str(UUID(attempt)) + "\n"
