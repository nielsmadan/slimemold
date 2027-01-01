import json
import os
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import closing, suppress
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold.runtime.launch_stages import StagePaths, injected_command
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.resource_sample import read_process
from slimemold.sessions.private_terminal import OwnedTerminal, socket_id
from slimemold.spores import origin_observer as observer
from slimemold.spores.attempt_origin import OriginStart
from slimemold.spores.origin_terminal import Identity, Pane, identity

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
        {"process": {"pid": 713, "started_at": 1_800_000_000}},
        {"process": {"pid": 712, "started_at": 1_800_000_001}},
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


def test_ack_requires_a_directory_that_is_still_private(handoff: observer.Handoff) -> None:
    raw = json.dumps(contents(handoff)).encode()
    ready_file(handoff, raw)
    with handoff.directory() as directory:
        ready = handoff.read(directory)
        handoff.path.parent.chmod(0o755)
        with pytest.raises(ValueError, match="not private"):
            handoff.publish(directory, raw, lambda: handoff.unchanged(directory, ready))
    assert not handoff.path.with_name(handoff.ack_name).exists()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (subprocess.TimeoutExpired("/bin/ps", 2), "timed out after 2 seconds"),
        (
            subprocess.CalledProcessError(7, "/bin/ps", stderr=b"private process information"),
            "ps exited with status 7",
        ),
    ],
    ids=["late", "error"],
)
def test_failing_stage_probe_records_reason_without_witness_or_ack(
    handoff: observer.Handoff,
    monkeypatch: pytest.MonkeyPatch,
    error: subprocess.SubprocessError,
    reason: str,
) -> None:
    def interrupted(*, timeout: float) -> None:
        raise error

    monkeypatch.setattr(observer, "processes", interrupted)
    raw = json.dumps(contents(handoff)).encode()
    ready_file(handoff, raw)
    app = observer.OriginObserver.__new__(observer.OriginObserver)
    app.directory = handoff.path.parent
    pane = Pane(b"$1", b"%1", Identity(711, 710, 1_800_000_000_000_000), "$fixture")
    with handoff.directory() as directory:
        budget = observer.Budget.until(int(time.time()) + 5)
        assert app._observe(handoff, directory, (), budget, lambda: pane) is None
    note = app.directory / "spore-start-notes" / f"{handoff.start.attempt}.txt"
    assert note.read_text() == f"could not read the process list: {reason}\n"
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


@pytest.mark.parametrize(
    ("source", "accepted"),
    [
        ("/runtime/v1/lib/python3.13/site-packages/slimemold/launch.py", True),
        ("/configured/wrapper", True),
        ("/runtime/v2/lib/python3.13/site-packages/slimemold/launch.py", False),
        ("/runtime/v1/lib/python3.13/site-packages/other/launch.py", False),
        ("/runtime/v1/../v2/lib/python3.13/site-packages/slimemold/launch.py", False),
    ],
)
def test_the_injected_stage_runs_the_wrapper_or_the_launcher_of_its_runtime(
    source: str, accepted: bool
) -> None:
    launch = ("fleet-antigravity", "test-model", "medium", "/path/role.md", "--", "brief")
    command = injected_command(
        Path("/runtime/v1/bin/python"),
        Path(source),
        "antigravity",
        paths=StagePaths(*[Path("/fixture")] * 5),
        env={},
        handoff="{}",
        args=(*launch[1:4], "--require-origin-ack", "--"),
    )
    fields = tuple(map(os.fsencode, command))
    wrapper = Path("/configured/wrapper")
    assert observer.matches_injected_stage(fields, wrapper, launch) is accepted


def test_unsupported_platform_refuses_before_terminal_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    program = observer.OriginProgram(tmp_path, (str(tmp_path),), tmp_path, tmp_path, tmp_path)
    with pytest.raises(OSError, match="requires Darwin process events"):
        observer.OriginObserver(tmp_path, tmp_path, {}, tmp_path / "socket", program)


PRODUCER = """import datetime, json, os, subprocess, sys, time
from pathlib import Path
if sys.argv[1] != '--fleet-injected':
    launch = [sys.executable, '-I', '-S', __file__, '--fleet-injected', 'antigravity',
              *[''] * 9, *sys.argv[1:]]
    os.execv(sys.executable, launch)
path = Path(os.environ['SLIMEMOLD_ORIGIN_FILE'])
stamp = subprocess.check_output(['/bin/ps', '-o', 'lstart=', '-p', str(os.getpid())],
                                env={'LC_ALL':'C','TZ':'UTC0'}, text=True).strip()
birth = datetime.datetime.strptime(stamp, '%a %b %d %H:%M:%S %Y').replace(tzinfo=datetime.timezone.utc)
record = dict(schema_version=1, attempt_id=os.environ['SLIMEMOLD_ATTEMPT_ID'], harness='antigravity',
              handle=os.environ['SLIMEMOLD_LAUNCH_AGENT'], launch_id=os.environ['SLIMEMOLD_LAUNCH_ID'],
              deadline=int(os.environ['SLIMEMOLD_ORIGIN_DEADLINE']),
              process=dict(pid=os.getpid(), started_at=int(birth.timestamp())), phase_nonce='1' * 32)
ready = path.with_suffix('.ready.json')
tmp = path.with_suffix('.ready.tmp')
with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as stream:
    json.dump(record, stream)
os.link(tmp, ready)
tmp.unlink()
ack = path.with_suffix('.ack.json')
while time.time() < record['deadline']:
    if ack.is_file():
        if ack.read_bytes() != ready.read_bytes():
            (Path.cwd() / 'rejected-ack').touch()
            sys.exit(12)
        os.execv('/bin/sleep', ['sleep', '8'])
    time.sleep(0.01)
sys.exit(13)
"""


class CapturingObserver(observer.OriginObserver):
    terminal: OwnedTerminal | None = None

    def _owned_terminal(
        self, argv: tuple[str, ...], sock: Path, name: str, deadline: float | None = None
    ) -> OwnedTerminal:
        self.terminal = super()._owned_terminal(argv, sock, name, deadline)
        return self.terminal


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin kqueue process observation")
@pytest.mark.parametrize("mode", ["ordinary", "invalid-ack"])
def test_private_terminal_barrier_with_a_disposable_exec(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if (tmux := shutil.which("tmux")) is None:
        pytest.skip("private tmux unavailable")
    if mode == "invalid-ack":
        publish = observer.Handoff.publish
        monkeypatch.setattr(
            observer.Handoff,
            "publish",
            lambda exchange, directory, _raw, waiting: publish(
                exchange, directory, b"{}\n", waiting
            ),
        )
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        home = Path(temp).resolve()
        launch = home / "launch"
        launch.write_text(PRODUCER, encoding="utf-8")
        directory = home / "state/slimemold/clock"
        attempt = uuid4().hex
        name = f"spore-{attempt}"
        role = home / f"{name}.md"
        socket = home / "o.sock"
        env = {
            "HOME": str(home),
            "XDG_STATE_HOME": str(home / "state"),
            "PATH": os.pathsep.join((str(Path(tmux).parent), os.defpath)),
        }
        app = CapturingObserver(
            directory,
            home,
            env,
            socket,
            observer.OriginProgram(
                launch,
                (sys.executable, "-I", "-S", str(launch)),
                Path(sys.executable),
                Path("/bin/sleep"),
                home,
            ),
        )
        deadline = int(time.time()) + 6
        start = OriginStart(attempt, (name, "antigravity", attempt), deadline)
        origin = start.path(directory)
        origin.parent.mkdir(parents=True, mode=0o700)
        try:
            result = app(
                ("fleet-antigravity", "test", "medium", str(role), "--", "brief"),
                start.environment(directory),
                deadline,
            )
            ack = json.loads(origin.with_suffix(".ack.json").read_bytes())
            terminal = app.terminal
            assert terminal is not None
            if mode == "ordinary":
                assert ack == json.loads(origin.with_suffix(".ready.json").read_bytes())
                assert result is not None
                assert result.native.generation() == Generation(**ack["process"])
                assert read_process(result.native.pid).started_us == result.native.birth_us
                pane = app._pane(
                    terminal.root.pid, terminal.source, observer.Budget.until(int(time.time()) + 2)
                )
                assert pane == result.pane
                assert pane.process == result.native
            else:
                assert (result, ack) == (None, {})
                assert (home / "rejected-ack").is_file()
                assert terminal.root.poll() is not None
                with pytest.raises(ProcessLookupError):
                    read_process(terminal.pane_pid)
        finally:
            if (terminal := app.terminal) is not None and terminal.root.poll() is None:
                with suppress(OSError):
                    if socket_id(socket) == terminal.source:
                        end = time.monotonic() + 1
                        found = app._client(socket, ("display-message", "-p", "#{pid}"), end)
                        if found.stdout.strip() == str(terminal.root.pid).encode():
                            app._client(socket, ("kill-server",), end)
                terminal.root.wait(timeout=10)


@pytest.mark.parametrize("pane_still_owned", [True, False])
def test_exec_requires_the_final_image_and_pane(tmp_path: Path, pane_still_owned: bool) -> None:
    if sys.platform != "darwin":
        pytest.skip("Darwin kqueue process observation")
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
            stage = identity(child.pid)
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
            seen = app._exec(
                queue, stage, observer.Budget.until(int(time.time()) + 5), lambda: pane_still_owned
            )
            assert seen == (stage if pane_still_owned else None)
        finally:
            child.terminate()
            child.wait(timeout=2)
