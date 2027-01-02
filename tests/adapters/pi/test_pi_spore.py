import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from fixtures.dispatch_cli_fixture import (
    Fleet,
    dispatch,
    fail_before_join,
    prepare_fleet,
    shim,
    stop_fleet,
    wait_until,
)
from fixtures.dispatch_fixture import STAMP, Worker, finish_worker, ready_worker, request_shutdown
from slimemold.adapters.pi import pi_shutdown
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.self_exit import processes
from slimemold.spores import attempt_retire
from slimemold.spores.attempt_members import PinnedLaunch, recover_launch
from slimemold.spores.attempt_shutdown import pending
from slimemold.spores.attempt_snapshot import read_snapshot
from slimemold.spores.dispatch import NAME, begin_attempt, transaction

URL = "https://github.com/example/widgets/pull/42"
MERGE = "b" * 40
MODEL = "fixture/provider-model"
EFFORT = "high"


@pytest.fixture
def fleet() -> Iterator[Fleet]:
    node, tmux = shutil.which("node"), shutil.which("tmux")
    if not node or not tmux:
        pytest.skip("Pi spore fixture needs Node and tmux")
    with tempfile.TemporaryDirectory(prefix="pi-spore-", dir="/tmp") as directory:
        path = Path(directory).resolve()
        f = prepare_fleet(
            path,
            tmux,
            "pi",
            "pi/agent",
            f'[normal]\nharness="pi"\nmodel="{MODEL}"\neffort="{EFFORT}"\n',
        )
        bins = f.path / "bin"
        version = subprocess.check_output(
            [node, "--version"], env=f.env, text=True, timeout=30
        ).strip()
        if tuple(map(int, version.removeprefix("v").split(".")[:2])) < (22, 18):
            pytest.skip("Pi spore fixture needs Node 22.18 or newer")
        (f.config / "slimemold/poll.toml").write_text(
            'dev="fixture-dev"\nmaintainer="fixture-maintainer"\nalerts_room="alerts"\n'
            '[repo."example/widgets"]\nlead="lead"\nreview="maintainer"\n'
        )
        shim(
            bins / "fixture-python",
            """
if [ "$2" = "-m" ] && [ "$3" = "slimemold.pi_shutdown" ] && [ "$#" = 7 ]; then
    if [ -e legacy-reload ] && [ -n "$SLIMEMOLD_PI_RETIRE" ]; then exit 1; fi
    touch ack-attempted
    [ -f ack-allowed ] || exit 1
fi
exec """
            + shlex.quote(sys.executable)
            + ' "$@"',
        )
        adapter = Path(__file__).resolve().parents[3] / "src/slimemold/adapters/pi.ts"
        node_fixture = Path(__file__).with_name("pi-spore-fixture.mjs").resolve()
        shim(
            bins / "fleet-pi",
            'printf "launched\\n" >> launches\n'
            "export SLIMEMOLD_LAUNCH_ID=" + uuid4().hex + "\n"
            'export SLIMEMOLD_LAUNCH_AGENT="$(basename "$3" .md)"\n'
            "export SLIMEMOLD_PYTHON=" + shlex.quote(str(bins / "fixture-python")) + "\n"
            "exec " + shlex.join((node, str(node_fixture), str(adapter), sys.executable)) + ' "$@"',
        )
        bindings = binding_store(f.env)
        bindings.parent.mkdir(parents=True)
        bindings.touch(mode=0o600)
        try:
            yield f
        finally:
            stop_fleet(f)


@pytest.mark.parametrize("unsupported", [False, True])
def test_an_unavailable_profile_does_not_spawn(fleet: Fleet, *, unsupported: bool) -> None:
    if unsupported:
        (fleet.path / "agents/spores/profiles.toml").write_text(
            '[normal]\nharness="unknown"\nmodel="example"\neffort="low"\n'
        )
        receipt = dispatch(fleet)
        expected = "unknown harness: 'unknown'"
    else:
        receipt = dispatch(fleet, "missing")
        expected = "unknown or invalid dispatch profile: missing"
    for _ in range(2):
        result = fleet.controller("spore", "start", receipt, ok=False)
        assert expected in result["error"]
    with transaction(fleet.state, initialize=False, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone() == (1,)
        assert (
            db.execute("SELECT name FROM sqlite_schema WHERE name='attempt_starts'").fetchone()
            is None
        )
    assert not (fleet.path / "launches").exists()


def finish_pi(f: Fleet, attempt: str, *, merge: str = MERGE) -> str:
    assert f.worker("spore", "claim", URL) == {
        "attempt": attempt,
        "repo": "example/widgets",
        "number": 42,
        "status": "claimed",
    }
    f.controller("spore", "accept", attempt, "--merged", URL)
    finish = (
        "spore",
        "finish",
        "--merged",
        URL,
        merge,
        "--summary",
        f"Pi fixture {MODEL} {EFFORT}",
    )
    result = f.worker(*finish)
    assert f.worker(*finish) == result
    return str(result["receipt"])


def start_pi(f: Fleet) -> tuple[str, str, int]:
    request = dispatch(f)
    start = f.controller("spore", "start", request)
    assert start["state"] == "waiting"
    attempt = start["attempt"]
    sid = str(UUID(attempt))
    wait_until(
        lambda: (
            (f.path / "native.json").is_file() and bool(list((f.state / "launches").glob("*.json")))
        )
    )
    info = f.json("native.json")
    assert (info["session"], info["model"], info["effort"]) == (sid, MODEL, EFFORT)
    assert (info["tty"], info["inherited"]) == (True, False)
    assert Path(info["home"]).resolve() == f.path / "pi/agent"
    assert Path(info["role"]).name == f"spore-{attempt}.md"
    assert (f.path / "brief.md").read_text() in info["brief"]
    assert "Worker role." in Path(info["role"]).read_text()

    pending = f.controller("spore", "start", request)
    assert (pending["attempt"], pending["state"]) == (attempt, "waiting")
    delivery = f.json("delivery.json")
    assert delivery["session"] == sid

    (f.config / "slimemold/config.toml").unlink()
    unavailable = f.path / "start-unavailable"
    unavailable.touch()
    error = f.controller("spore", "start", request, ok=False)
    unavailable.unlink()
    assert "bellhop" in error["error"]
    assert f.json("delivery.json") == delivery
    challenge = delivery["body"].split()[-1].removesuffix(".")
    assert f.worker("spore", "answer", attempt, challenge)["state"] == "waiting"
    (f.path / "start-confirmed").touch()
    ready = f.controller("spore", "start", request)
    assert (ready["attempt"], ready["state"], ready["session"]) == (attempt, "ready", sid)
    assert f.json("delivery.json") == delivery
    sends = [json.loads(line) for line in (f.path / "delivery-log").read_text().splitlines()]
    *checks, notice = [entry[2] for entry in sends]
    assert (set(checks), notice) == ({delivery["key"]}, f"start-{attempt}")
    assert all(entry[3] == sid for entry in sends)
    assert (f.path / "launches").read_text() == "launched\n"

    return str(attempt), sid, int(info["pid"])


def check_unrelated_parent(f: Fleet, sid: str) -> None:
    with transaction(f.state, initialize=False, read_only=True) as db:
        agent, token = db.execute("SELECT agent, token FROM attempt_starts").fetchone()
        launch_id = db.execute(
            "SELECT launch_id FROM attempt_launches WHERE agent=?", (agent,)
        ).fetchone()[0]
    assert token == UUID(sid).hex
    attempted = subprocess.run(
        [sys.executable, "-I", "-m", "slimemold.pi_shutdown", agent, launch_id, sid],
        cwd=f.path,
        env=f.env,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert attempted.stdout == ""


def queue_stale_close(f: Fleet, pid: int, monkeypatch: pytest.MonkeyPatch) -> str:
    earlier = processes()[pid].start - timedelta(seconds=1)
    with monkeypatch.context() as patch:
        stale = Worker(f.state, "pi", patch, task="stale", first_process=(pid, earlier))
        receipt = finish_worker(stale, patch)
        assert request_shutdown(f.state, receipt) == "requested"
    return receipt


def start_transition(f: Fleet, event: str) -> str:
    for name in ("before.json", "allow-transition", "transition-result.json"):
        (f.path / name).unlink(missing_ok=True)
    target = str(uuid4())
    staged = f.path / "transition.tmp"
    staged.write_text(json.dumps({"event": event, "target": target}))
    staged.replace(f.path / "transition.json")
    wait_until((f.path / "before.json").is_file)
    assert f.json("before.json")["event"] == event
    return target


def allow_transition(f: Fleet) -> dict[str, Any]:
    (f.path / "allow-transition").touch()
    wait_until((f.path / "transition-result.json").is_file)
    return f.json("transition-result.json")


def finish_queued_close(f: Fleet, attempt: str, sid: str, pid: int, close: tuple[str, ...]) -> None:
    assert (f.path / "shutdowns").read_text() == sid + "\n"
    assert f.controller(*close)["state"] == "requested"
    records = set((f.state / "launches").glob(f"spore-{attempt}.*"))
    assert len(records) == 1
    (f.path / "reload").touch()
    wait_until((f.path / "reloaded.json").is_file)
    assert f.json("reloaded.json") == {"session": sid, "agentInEnv": False, "launchIdInEnv": False}
    start_transition(f, "session_before_switch")
    assert allow_transition(f) == {"cancelled": True, "session": sid}
    (f.path / "ack-allowed").touch()
    wait_until(lambda: f.controller(*close)["state"] == "accepted")
    assert pid in processes()
    assert (f.path / "shutdowns").read_text() == sid + "\n"
    assert set((f.state / "launches").glob(f"spore-{attempt}.*")) == records
    (f.path / "allow-exit").touch()


@pytest.mark.parametrize("order", ["close-first", "cancel-first", "unexpected-replacement"])
def test_pi_spore_dispatch_through_verified_close(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, *, order: str
) -> None:
    f = fleet
    attempt, sid, pid = start_pi(f)
    receipt = finish_pi(f, attempt)
    assert (
        "already finished; use spore close"
        in f.controller("spore", "retire", attempt, ok=False)["error"]
    )
    close = ("spore", "close", receipt)
    stale = queue_stale_close(f, pid, monkeypatch)
    (f.path / "lead").write_text("other")
    assert "only the dispatching lead" in f.controller(*close, ok=False)["error"]
    (f.path / "lead").unlink()

    if order == "cancel-first":
        # A reloaded adapter retains the finish-only capability of an older launch.
        (f.path / "legacy-reload").touch()
        (f.path / "reload").touch()
        wait_until((f.path / "reloaded.json").is_file)
        (f.path / "reloaded.json").unlink()

    if order == "unexpected-replacement":
        staged = f.path / "switch.tmp"
        staged.write_text(str(uuid4()))
        staged.replace(f.path / "switch")
    event = "session_before_fork" if order == "close-first" else "session_before_switch"
    target = start_transition(f, event)
    if order == "cancel-first":
        assert allow_transition(f) == {"cancelled": True, "session": sid}
    elif order == "unexpected-replacement":
        assert allow_transition(f) == {"cancelled": False, "session": target}

    assert f.controller(*close)["state"] == "requested"
    check_unrelated_parent(f, sid)
    (f.path / "idle").touch()
    if order == "unexpected-replacement":
        time.sleep(5.5)
        assert f.controller(*close)["state"] == "requested"
        assert not (f.path / "shutdowns").exists()
        (f.path / "stop").touch()
    else:
        wait_until((f.path / "ack-attempted").exists)
        if order == "close-first":
            assert allow_transition(f) == {"cancelled": True, "session": sid}
        assert "must stay in its original native session" in (f.path / "notifications").read_text()
        finish_queued_close(f, attempt, sid, pid, close)

    wait_until(lambda: f.controller(*close)["state"] == "exited")
    assert f.controller(*close)["receipt"] == receipt
    with transaction(f.state, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT accepted FROM attempt_shutdowns WHERE finish_receipt=?", (stale,)
        ).fetchone() == (0,)
    wait_until(lambda: not list(f.runtime.glob("*.tmux")))


def test_a_stale_pi_socket_can_be_cleared_before_launch(fleet: Fleet) -> None:
    receipt = dispatch(fleet)
    attempt = begin_attempt(fleet.state, receipt).id
    fleet.runtime.mkdir(mode=0o700)
    stale = fleet.runtime / f"pi-spore-{attempt}.tmux"
    stale.write_text("fixture obstruction")
    try:
        error = fleet.controller("spore", "start", receipt, ok=False)
        assert "Pi terminal socket already exists" in error["error"]
    finally:
        stale.unlink()
    start = fleet.controller("spore", "start", receipt)
    assert (start["attempt"], start["state"]) == (attempt, "waiting")
    wait_until((fleet.path / "native.json").is_file)
    assert (fleet.path / "launches").read_text() == "launched\n"


def test_pi_retires_when_idle_and_recovers_the_same_receipt(fleet: Fleet) -> None:
    attempt, sid, pid = start_pi(fleet)
    retire = ("spore", "retire", attempt)
    requested = fleet.controller(*retire)
    receipt = requested["receipt"]
    assert retirement_state(fleet) == "requested"
    assert requested == {
        "state": "requested",
        "queued": False,
        "attempt": attempt,
        "receipt": receipt,
    }
    assert (
        "unknown dispatch finish receipt"
        in fleet.controller("spore", "close", receipt, ok=False)["error"]
    )
    refused = fleet.worker(
        "spore", "finish", "--dropped", uuid4().hex, "--summary", "Done", ok=False
    )
    assert "this attempt has a retirement request" in refused["error"]
    assert fleet.controller(*retire) == requested
    (fleet.path / "idle").touch()
    wait_until((fleet.path / "ack-attempted").is_file)
    assert fleet.controller(*retire) == requested
    assert (fleet.path / "shutdowns").read_text() == sid + "\n"
    (fleet.path / "ack-allowed").touch()
    wait_until(
        lambda: fleet.controller(*retire) == {**requested, "state": "accepted", "queued": True}
    )
    assert pid in processes()
    assert retirement_state(fleet) == "accepted"
    (fleet.path / "allow-exit").touch()
    exited = {**requested, "state": "exited", "queued": True}
    wait_until(lambda: fleet.controller(*retire) == exited)
    assert fleet.controller(*retire) == exited
    assert retirement_state(fleet) == "exited"
    assert (fleet.path / "shutdowns").read_text() == sid + "\n"


def test_pi_retires_failed_start_after_drop(fleet: Fleet) -> None:
    attempt = fail_before_join(fleet, "normal")
    retire = ("spore", "retire", attempt)
    (fleet.path / "lead").write_text("another")
    assert "only the dispatching lead" in fleet.controller(*retire, ok=False)["error"]
    (fleet.path / "lead").unlink()
    drop = fleet.controller("spore", "drop", attempt, "--reason", "missed join")
    requested = fleet.controller(*retire)
    assert requested["state"] == "requested"
    assert fleet.controller(*retire) == requested
    assert (
        "unknown dispatch finish receipt"
        in fleet.controller("spore", "close", requested["receipt"], ok=False)["error"]
    )
    (fleet.path / "idle").touch()
    (fleet.path / "ack-allowed").touch()
    wait_until(lambda: fleet.controller(*retire)["state"] == "accepted")
    (fleet.path / "allow-exit").touch()
    exited = {**requested, "state": "exited", "queued": True}
    wait_until(lambda: fleet.controller(*retire) == exited)
    assert fleet.controller(*retire) == exited
    assert fleet.controller("spore", "drop", attempt, "--reason", "missed join") == drop
    snapshot = read_snapshot(fleet.state)
    assert snapshot is not None
    [row] = snapshot["attempts"]
    assert (
        row["readiness"],
        row["native_session_id"],
        row["failed_start_retirement"],
        row["dropped"],
    ) == ("failed", None, "exited", True)
    assert (fleet.path / "shutdowns").read_text() == str(UUID(attempt)) + "\n"


@pytest.mark.parametrize("changed", ["failure", "pins"])
def test_failed_pi_retirement_refuses_inconsistent_evidence(fleet: Fleet, changed: str) -> None:
    attempt = fail_before_join(fleet, "normal")
    retire = ("spore", "retire", attempt)
    requested = fleet.controller(*retire)
    assert requested["state"] == "requested"
    with transaction(fleet.state, initialize=False) as db:
        if changed == "failure":
            db.execute("UPDATE attempt_readiness SET failure=' ' WHERE attempt_id=?", (attempt,))
            expected = "invalid dispatch readiness failure"
        else:
            db.execute(
                "UPDATE attempt_processes SET nonce=? WHERE attempt_id=?", (uuid4().hex, attempt)
            )
            expected = "target changed"
    assert expected in fleet.controller(*retire, ok=False)["error"]
    with transaction(fleet.state, initialize=False, read_only=True) as db:
        with pytest.raises(ValueError, match=expected):
            pending(db, int(fleet.json("native.json")["pid"]), include_retirements=True)
        assert db.execute(
            "SELECT queued_at,exited_at FROM attempt_failed_start_retirements"
        ).fetchone() == (None, None)


def retirement_state(fleet: Fleet) -> object:
    snapshot = read_snapshot(fleet.state)
    assert snapshot is not None
    [attempt] = snapshot["attempts"]
    return attempt["retirement"]


@pytest.fixture
def pi_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Worker, PinnedLaunch, str]:
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, "pi", monkeypatch, first_process=(70, STAMP))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(
        pi_shutdown, "os", SimpleNamespace(getppid=lambda: worker.native, environ=os.environ)
    )
    ready_worker(worker, monkeypatch)
    with transaction(directory, initialize=False) as db:
        db.execute("UPDATE attempt_launches SET agent=?", (f"spore-{worker.attempt}",))
    launch = recover_launch(directory, worker.attempt)
    assert launch is not None
    monkeypatch.setattr(pi_shutdown, "processes", lambda: worker.table)
    first = attempt_retire.retire(directory, worker.attempt, lambda: "lead")
    assert first.state == "requested"
    return worker, launch, first.receipt


@pytest.mark.parametrize("obstacle", ["different-session", "reused-pid", "unreadable-store"])
def test_pi_helper_leaves_unverified_retirement_pending(
    pi_retirement: tuple[Worker, PinnedLaunch, str], obstacle: str
) -> None:
    worker, launch, receipt = pi_retirement
    session = str(uuid4()) if obstacle == "different-session" else worker.sid
    store = worker.directory / NAME
    if obstacle == "reused-pid":
        original = worker.table[worker.native]
        worker.table[worker.native] = replace(original, start=original.start + timedelta(seconds=1))
    if obstacle == "unreadable-store":
        store.rename(store.with_suffix(".offline"))
    for ack in (None, receipt):
        if obstacle == "unreadable-store":
            with pytest.raises(FileNotFoundError):
                pi_shutdown.check(
                    worker.directory, launch.key, session, ack, include_retirements=True
                )
        else:
            assert (
                pi_shutdown.check(
                    worker.directory,
                    launch.key,
                    session,
                    ack,
                    include_retirements=True,
                )
                is None
            )
    if obstacle == "unreadable-store":
        store.with_suffix(".offline").rename(store)
    if obstacle == "reused-pid":
        worker.table[worker.native] = original
    pending = attempt_retire.retire(worker.directory, worker.attempt, lambda: "lead")
    assert (pending.state, pending.receipt, pending.queued_at) == ("requested", receipt, None)
    del worker.table[worker.native]
    exited = attempt_retire.retire(worker.directory, worker.attempt, lambda: "lead")
    assert (exited.state, exited.receipt, exited.queued_at) == ("exited", receipt, None)


def test_only_a_retirement_capable_pi_helper_call_returns_the_receipt(
    pi_retirement: tuple[Worker, PinnedLaunch, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, launch, receipt = pi_retirement
    monkeypatch.setattr(sys, "argv", ["pi_shutdown", launch.key[0], launch.key[2], worker.sid])
    monkeypatch.delenv("SLIMEMOLD_PI_RETIRE", raising=False)
    pi_shutdown.main()
    assert capsys.readouterr().out == ""
    monkeypatch.setenv("SLIMEMOLD_PI_RETIRE", "1")
    pi_shutdown.main()
    assert capsys.readouterr().out.strip() == receipt


def test_snapshot_recovers_both_retirements_in_one_store(
    pi_retirement: tuple[Worker, PinnedLaunch, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pi, _, pi_receipt = pi_retirement
    codex = Worker(pi.directory, "codex", monkeypatch, task="neighbor")
    ready_worker(codex, monkeypatch)
    codex.table[pi.native] = pi.table[pi.native]
    first = attempt_retire.retire(pi.directory, codex.attempt, lambda: "lead")
    assert first.state == "requested"
    assert attempt_retire.retire(pi.directory, pi.attempt, lambda: "lead").receipt == pi_receipt
    del codex.table[pi.native]
    exited = attempt_retire.retire(pi.directory, pi.attempt, lambda: "lead")
    assert (exited.state, exited.receipt, exited.queued_at) == ("exited", pi_receipt, None)
    snapshot = read_snapshot(pi.directory)
    assert snapshot is not None
    assert {row["attempt"]: row["retirement"] for row in snapshot["attempts"]} == {
        pi.attempt: "exited",
        codex.attempt: "requested",
    }
    with transaction(pi.directory, initialize=False) as db:
        assert db.execute("SELECT attempt_id FROM attempt_retirements").fetchall() == [
            (codex.attempt,)
        ]
        for attempt in (pi.attempt, codex.attempt):
            with pytest.raises(
                sqlite3.IntegrityError, match="this attempt has a retirement request"
            ):
                db.execute(
                    "INSERT INTO attempt_finishes VALUES (?,?,?)", (attempt, uuid4().hex, "{}")
                )
