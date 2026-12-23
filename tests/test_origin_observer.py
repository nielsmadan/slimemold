import json
import os
import select
import struct
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold import origin_observer as observer
from slimemold.attempt_origin import OriginStart
from slimemold.leftover_sessions import Generation

GENERATION = Generation(712, 1_800_000_000)


@pytest.fixture
def handoff(tmp_path: Path) -> observer.Handoff:
    tmp_path.chmod(0o700)
    attempt = uuid4().hex
    return observer.Handoff(
        tmp_path / f"{attempt}.json",
        OriginStart(attempt, (f"spore-{attempt}", "antigravity", attempt), 1_900_000_000),
    )


def contents(handoff: observer.Handoff) -> dict[str, object]:
    start = handoff.start
    return {
        "schema_version": 1,
        "attempt_id": start.attempt,
        "handle": start.key[0],
        "harness": "antigravity",
        "launch_id": start.key[2],
        "deadline": start.deadline,
        "process": asdict(GENERATION),
        "phase_nonce": uuid4().hex,
    }


def ready_file(handoff: observer.Handoff, raw: bytes) -> Path:
    path = handoff.path.with_name(handoff.ready_name)
    with path.open("xb") as output:
        output.write(raw)
    path.chmod(0o600)
    return path


def test_exact_ready_is_echoed_without_replacing_an_ack(handoff: observer.Handoff) -> None:
    raw = json.dumps(contents(handoff)).encode()
    ready_file(handoff, raw)
    ack = handoff.path.with_name(handoff.ack_name)
    with handoff.directory() as directory:
        ready = handoff.read(directory)
        assert handoff.matches(ready, GENERATION)
        assert handoff.publish(directory, ready.raw, lambda: handoff.unchanged(directory, ready))
        with pytest.raises(FileExistsError):
            handoff.publish(directory, b"{}", lambda: True)
    assert ack.read_bytes() == raw
    assert ack.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in ack.parent.iterdir()) == [handoff.ack_name, handoff.ready_name]


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": True},
        {"deadline": 1_900_000_001},
        {"phase_nonce": "incomplete"},
        {"process": {"pid": 712.0, "started_at": 1_800_000_000}},
        {"extra": 1},
    ],
)
def test_ready_must_match_the_assignment_and_independent_generation(
    handoff: observer.Handoff,
    change: dict[str, object],
) -> None:
    ready_file(handoff, json.dumps(contents(handoff) | change).encode())
    with handoff.directory() as directory:
        assert not handoff.matches(handoff.read(directory), GENERATION)


def test_replaced_ready_file_does_not_authorize_an_ack(handoff: observer.Handoff) -> None:
    raw = json.dumps(contents(handoff)).encode()
    path = ready_file(handoff, raw)
    with handoff.directory() as directory:
        ready = handoff.read(directory)
        path.rename(path.with_suffix(".old"))
        ready_file(handoff, raw)
        assert not handoff.publish(directory, raw, lambda: handoff.unchanged(directory, ready))
    assert not handoff.path.with_name(handoff.ack_name).exists()


def test_ready_record_never_follows_a_symlink(handoff: observer.Handoff) -> None:
    target = handoff.path.with_suffix(".target")
    target.touch(mode=0o600)
    handoff.path.with_name(handoff.ready_name).symlink_to(target)
    with handoff.directory() as directory, pytest.raises(OSError):
        handoff.read(directory)


def test_duplicate_ready_fields_are_refused(handoff: observer.Handoff) -> None:
    raw = b'{"schema_version":1,' + json.dumps(contents(handoff)).encode()[1:]
    ready_file(handoff, raw)
    with handoff.directory() as directory, pytest.raises(ValueError, match="duplicate"):
        handoff.matches(handoff.read(directory), GENERATION)


def test_injected_stage_reads_empty_argv_slots_but_stops_before_brief() -> None:
    prefix = (
        b"/path/python",
        b"-I",
        b"-S",
        b"/path/fleet/launch",
        b"--fleet-injected",
        b"antigravity",
        b"/runtime",
        b"",
        b"",
        b"/home",
        b"/app",
        b"/config",
        b"/data",
        b"/state",
        b"{}",
        b"test-model",
        b"medium",
        b"/path/role.md",
        b"--require-origin-ack",
        b"--",
    )
    block = struct.pack("=i", 21) + b"/path/python\0\0" + b"\0".join(prefix) + b"\0"
    assert observer.injected_arguments(block + b"synthetic brief\0ENV=test\0") == prefix
    assert observer.injected_arguments(block + b"different brief\0") == prefix


def test_unsupported_platform_refuses_before_terminal_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    program = observer.OriginProgram(tmp_path, (str(tmp_path),), tmp_path, tmp_path, tmp_path)
    with pytest.raises(OSError, match="requires Darwin process events"):
        observer.OriginObserver(tmp_path, tmp_path, {}, tmp_path / "socket", program)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin kqueue process observation")
def test_continuous_exec_waits_through_an_intermediate_image(tmp_path: Path) -> None:
    native = Path("/bin/sleep").resolve(strict=True)
    app = observer.OriginObserver.__new__(observer.OriginObserver)
    app.native = str(native)
    with (
        subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                "import os,sys; input(); os.execv('/bin/sh', ['sh', '-c', 'sleep 0.3; exec /bin/sleep 15'])",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"HOME": str(tmp_path), "PATH": os.defpath},
        ) as child,
        closing(select.kqueue()) as queue,
    ):
        try:
            stage = observer.identity(child.pid)
            queue.control(
                [
                    select.kevent(
                        child.pid,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD,
                        fflags=select.KQ_NOTE_EXEC | select.KQ_NOTE_EXIT,
                    )
                ],
                0,
            )
            assert child.stdin is not None
            child.stdin.write(b"\n")
            child.stdin.flush()
            assert (
                app._exec(queue, stage, observer.Budget.until(int(time.time()) + 5), lambda: True)
                == stage.generation()
            )
        finally:
            child.terminate()
            child.wait(timeout=2)
