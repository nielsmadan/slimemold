import ctypes
import json
import os
import select
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from slimemold.adapters.antigravity.antigravity_origin import ACK_FLAG
from slimemold.runtime.resource_sample import ProcessReading
from slimemold.runtime.self_exit import Process
from slimemold.sessions.private_terminal import PrivateTerminalSpawner
from slimemold.spores import origin_observer as observer
from slimemold.spores import origin_terminal
from slimemold.spores.attempt_origin import OriginStart
from spores.test_origin_observer import contents, ready_file

PANE = origin_terminal.Pane(
    b"$1", b"%1", origin_terminal.Identity(711, 710, 1_800_000_000_000_000), "fixture"
)
STAGE = origin_terminal.Identity(712, PANE.process.pid, 1_800_000_001_000_000)


@pytest.fixture
def handoff(tmp_path: Path) -> observer.Handoff:
    tmp_path.chmod(0o700)
    attempt = uuid4().hex
    return observer.Handoff(
        tmp_path / f"{attempt}.json",
        OriginStart(attempt, (f"spore-{attempt}", "antigravity", attempt), 1_900_000_000),
    )


def budget() -> observer.Budget:
    return observer.Budget.until(int(time.time()) + 5)


def test_lost_pane_does_not_wait_for_a_ready_file(
    handoff: observer.Handoff, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = observer.OriginObserver.__new__(observer.OriginObserver)
    elapsed = 0.0

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(time, "sleep", sleep)
    clock = observer.Budget(int(time.time()) + 6, 5)
    pane = Mock(side_effect=[PANE, replace(PANE, pane=b"%2")])
    with handoff.directory() as directory:
        assert app._observe(handoff, directory, (), clock, pane) is None
    assert pane.call_count == 2
    assert clock.remaining() > 4


@pytest.mark.parametrize("mode", ["unique", "ambiguous", "other-image"])
def test_stage_requires_one_candidate_with_the_expected_python_image(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = observer.OriginObserver.__new__(observer.OriginObserver)
    app.python = "/trusted/python"
    app.launcher = Path("/fixture/launch")
    children = (712, 713) if mode == "ambiguous" else (712,)
    table = {
        pid: Process(PANE.process.pid, datetime.fromtimestamp(1_800_000_001, UTC), "python")
        for pid in children
    }
    image = "/other/python" if mode == "other-image" else app.python
    monkeypatch.setattr(observer, "processes", Mock(return_value=table))
    monkeypatch.setattr(observer, "identity", lambda pid: replace(STAGE, pid=pid))
    monkeypatch.setattr(observer, "executable_image", Mock(return_value=image))
    monkeypatch.setattr(observer, "injected_stage", Mock(return_value=True))
    seen = app._stage(PANE, (), budget(), "spore-fixture")
    assert seen == (STAGE if mode == "unique" else None)


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize(
    "field", [None, "model", "effort", "role", "ack-flag", "python", "stage-marker", "source"]
)
def test_injected_stage_requires_the_complete_launch_suffix(
    field: str | None, installed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = Path("/fixture/fleet/launch")
    launch = (
        "fleet-antigravity",
        "fixture-model",
        "medium",
        "/fixture/spore-role.md",
        "--",
        "brief",
    )
    suffix = {
        "model": launch[1],
        "effort": launch[2],
        "role": launch[3],
        "ack-flag": ACK_FLAG,
    }
    if field in suffix:
        assert field is not None
        suffix[field] = "different"
    fields = (
        "/trusted/bin/python" if field != "python" else "/untrusted/bin/python",
        "-I",
        "-B" if installed else "-S",
        str(launcher) if field != "source" else "/unexpected/launcher",
        "--fleet-core-injected" if installed != (field == "stage-marker") else "--fleet-injected",
        "antigravity",
        "/trusted",
        *("",) * 8,
        *suffix.values(),
        "--",
    )
    monkeypatch.setattr(
        ctypes, "CDLL", Mock(return_value=SimpleNamespace(sysctl=Mock(return_value=0)))
    )
    monkeypatch.setattr(
        observer, "injected_arguments", Mock(return_value=tuple(map(os.fsencode, fields)))
    )
    assert observer.injected_stage(712, launcher, launch) is (
        field is None or (not installed and field == "python")
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin kqueue process observation")
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "wrong-deadline",
        "wrong-pid",
        "wrong-birth",
        "pane-before-stage",
        "pane-after-stage",
        "changed-ready",
    ],
)
def test_observer_withholds_ack_without_current_matching_evidence(
    handoff: observer.Handoff, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    app = observer.OriginObserver.__new__(observer.OriginObserver)
    replacement = replace(PANE, pane=b"%2")
    final_pass = False
    checked_stage = False

    def current_pane() -> origin_terminal.Pane:
        changed = fault == ("pane-after-stage" if checked_stage else "pane-before-stage")
        return replacement if final_pass and changed else PANE

    with subprocess.Popen(["/bin/sleep", "10"], env={"PATH": os.defpath}) as child:
        try:
            stage = origin_terminal.identity(child.pid)
            seen = stage.generation()
            record = contents(handoff) | {"process": asdict(seen)}
            if fault == "wrong-deadline":
                record["deadline"] = handoff.start.deadline + 1
            if fault == "wrong-pid":
                record["process"] = asdict(replace(seen, pid=seen.pid + 1))
            if fault == "wrong-birth":
                record["process"] = asdict(replace(seen, started_at=seen.started_at + 1))
            path = ready_file(handoff, json.dumps(record).encode())

            def probe(*_args: object) -> origin_terminal.Identity:
                nonlocal checked_stage
                checked_stage = True
                return stage

            def publish(
                exchange: observer.Handoff,
                directory: int,
                raw: bytes,
                waiting: Callable[[], bool],
            ) -> bool:
                nonlocal final_pass, checked_stage
                final_pass, checked_stage = True, False
                if fault == "changed-ready":
                    path.write_bytes(json.dumps(record | {"phase_nonce": uuid4().hex}).encode())
                return publish_ack(exchange, directory, raw, waiting)

            monkeypatch.setattr(app, "_stage", probe)
            publish_ack = observer.Handoff.publish
            monkeypatch.setattr(observer.Handoff, "publish", publish)
            monkeypatch.setattr(app, "_exec", Mock(return_value=stage))
            with handoff.directory() as directory:
                outcome = app._observe(handoff, directory, (), budget(), current_pane)
            ack = handoff.path.with_name(handoff.ack_name)
            if fault is None:
                assert outcome == stage and ack.read_bytes() == path.read_bytes()
            else:
                assert (outcome, ack.exists()) == (None, False)
        finally:
            child.terminate()
            child.wait(timeout=2)


@pytest.mark.parametrize("fault", [None, "exit-with-exec", "exit-after-image", "changed-birth"])
def test_exec_returns_no_generation_when_the_kernel_witness_is_lost(
    fault: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "darwin":
        pytest.skip("Darwin kqueue process observation")
    app = observer.OriginObserver.__new__(observer.OriginObserver)
    app.native = "/trusted/native"
    first = select.KQ_NOTE_EXEC | (select.KQ_NOTE_EXIT if fault == "exit-with-exec" else 0)
    events = [
        [SimpleNamespace(fflags=first)],
        [SimpleNamespace(fflags=select.KQ_NOTE_EXIT)] if fault == "exit-after-image" else [],
        [],
        [],
    ]
    queue = Mock(spec=select.kqueue)
    queue.control.side_effect = events
    final_reading = (
        replace(STAGE, birth_us=STAGE.birth_us + 1) if fault == "changed-birth" else STAGE
    )
    monkeypatch.setattr(
        observer, "identity", Mock(side_effect=(STAGE, final_reading, STAGE, STAGE))
    )
    monkeypatch.setattr(observer, "executable_image", Mock(return_value=app.native))
    result = app._exec(queue, STAGE, budget(), lambda: True)
    assert result == (STAGE if fault is None else None)


@pytest.mark.parametrize("fault", ["foreign-server", "foreign-parent"])
def test_tmux_pane_must_belong_to_the_owned_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    app = observer.OriginObserver.__new__(observer.OriginObserver)
    app.socket = tmp_path / "owned.sock"
    source = (11, 12)
    server = PANE.process.parent
    listed_server = 999 if fault == "foreign-server" else server
    parent = 999 if fault == "foreign-parent" else server
    output = f"{listed_server}|$1|%1|{PANE.process.pid}|0|1|1|1|fixture\n".encode()
    monkeypatch.setattr(origin_terminal, "socket_id", Mock(return_value=source))
    monkeypatch.setattr(
        app, "_client", Mock(return_value=subprocess.CompletedProcess((), 0, output))
    )
    monkeypatch.setattr(
        origin_terminal, "identity", Mock(return_value=replace(PANE.process, parent=parent))
    )
    with pytest.raises(ValueError, match=r"owned pane|child of the private terminal server"):
        app._pane(server, source, budget())


def test_process_of_another_uid_is_not_a_witness(monkeypatch: pytest.MonkeyPatch) -> None:
    reading = ProcessReading(
        STAGE.pid, STAGE.parent, STAGE.birth_us, 0, 0, "foreign", os.getuid() + 1
    )
    monkeypatch.setattr(origin_terminal, "read_process", Mock(return_value=reading))
    with pytest.raises(ValueError, match="not owned by the observer account"):
        origin_terminal.identity(STAGE.pid)


def test_ready_record_must_be_private(handoff: observer.Handoff) -> None:
    ready_file(handoff, json.dumps(contents(handoff)).encode()).chmod(0o644)
    with (
        handoff.directory() as directory,
        pytest.raises(ValueError, match="ready record is not private"),
    ):
        handoff.read(directory)


@pytest.mark.parametrize("fault", ["expired", "existing-ack"])
def test_bad_admission_does_not_create_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    tmp_path.chmod(0o700)
    app = observer.OriginObserver.__new__(observer.OriginObserver)
    app.directory = tmp_path
    app.socket = tmp_path / "origin.sock"
    app.app_home = tmp_path
    app.bootstrap = ("/unused/launcher",)
    attempt = uuid4().hex
    handle = f"spore-{attempt}"
    deadline = int(time.time()) + (-1 if fault == "expired" else 10)
    start = OriginStart(attempt, (handle, "antigravity", attempt), deadline)
    destination = start.path(tmp_path)
    destination.parent.mkdir(mode=0o700)
    if fault == "existing-ack":
        destination.with_suffix(".ack.json").touch(mode=0o600)
    spawn = Mock(side_effect=OSError("an unexpected spawn was attempted"))
    monkeypatch.setattr(app, "_owned_terminal", spawn)
    launch = (
        "fleet-antigravity",
        "fixture-model",
        "medium",
        str(tmp_path / f"{handle}.md"),
        "--",
        "brief",
    )
    assert app(launch, start.environment(tmp_path), deadline) is None
    spawn.assert_not_called()


def test_owned_terminal_refuses_an_expired_setup_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal = PrivateTerminalSpawner.__new__(PrivateTerminalSpawner)
    terminal._tmux = "/unused/tmux"
    spawn = Mock(side_effect=AssertionError("an unexpected spawn was attempted"))
    monkeypatch.setattr(terminal, "_detached", spawn)
    with pytest.raises(TimeoutError, match="expired before launch"):
        terminal._owned_terminal((), tmp_path / "origin.sock", "fixture", time.monotonic() - 1)
    spawn.assert_not_called()
