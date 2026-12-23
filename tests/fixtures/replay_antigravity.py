import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CONSUMERS = ("antigravity_consumer.py", "antigravity_stages_consumer.py")
ATTEMPT = "a" * 32
SID = "37eb86ad-5d06-423f-9ffa-33fc26925d64"
MODEL, EFFORT = "fixture-native", "medium"
MESSAGE = "literal; $(exit 4)\nsecond line"

POLICY = """
from pathlib import Path
from slimemold import service_policy
path = Path(__file__).resolve().parents[4] / "policy"
service_policy.installed_start_decision = lambda: service_policy.StartDecision(path.read_text().strip(), "private test policy")
"""

INJECT = """
from slimemold.origin_observer import injected_arguments, matches_injected_stage
with (ROOT / 'events').open('a') as log:
    print('injected', file=log)
command = sys.argv[1:]
block = len(command).to_bytes(4, sys.byteorder) + b'python\\0' + b''.join(os.fsencode(a) + b'\\0' for a in command)
role = ROOT / 'spores/revision' / f'spore-{ATTEMPT}.md'
launch = ('fleet-antigravity', MODEL, EFFORT, str(role), '--', MESSAGE)
assert matches_injected_stage(injected_arguments(block), ROOT / 'consumer.py', launch)
(ROOT / 'vector.json').write_text(json.dumps([*command[:14], *command[15:]]))
child = {**os.environ, 'HOME': '/injected', 'XDG_STATE_HOME': '/injected',
         'FIXTURE_CREDENTIAL': 'must-not-reach-native'}
os.execve(sys.argv[1], sys.argv[1:], child)
"""

REPORT = """
name = Path(sys.argv[0]).name
assert 'FIXTURE_CREDENTIAL' not in os.environ
if name == 'hooklinesinker':
    assert sys.argv[1:] == ['sessions', '--json']
    print((ROOT / 'snapshot.json').read_text())
else:
    origin = json.loads((ROOT / 'state/slimemold/clock/attempt-origins' / f'{ATTEMPT}.json').read_text())
    route = origin['native_session_id']
    handle = f'spore-{ATTEMPT}'
    assert sys.argv[1:] == ['join', handle, '--native-session', route, '--json']
    assert os.environ['ANTIGRAVITY_CONVERSATION_ID'] == route
    with (ROOT / 'events').open('a') as log:
        print('claimed', file=log)
    print(json.dumps({'schema_version': 1, 'status': 'ok', 'displaced': [],
                      'participant': {'handle': handle, 'route': route, 'kind': 'agent'}}))
"""

SHIM = """
python = os.environ['AC_ANTIGRAVITY_HOOK_PYTHON']
assert python == str(ROOT / 'runtime/bin/python')
os.execve(python, [python, '-I', '-m', 'slimemold.antigravity_hook'], os.environ)
"""

NATIVE = """
from datetime import datetime, UTC
import subprocess
home = ROOT / 'app'
assert os.environ['HOME'] == str(home)
assert os.environ['XDG_STATE_HOME'] == str(ROOT / 'state')
assert 'FIXTURE_CREDENTIAL' not in os.environ
assert sys.argv[1:-1] == ['--model', MODEL, '--effort', EFFORT, '--prompt-interactive']
initial = sys.argv[-1]
assert initial.endswith(MESSAGE)
slot = Path(os.environ['SLIMEMOLD_ANTIGRAVITY_STARTUP'])
assert slot.parent == home
with (ROOT / 'events').open('a') as log:
    print('native', file=log)
ready = json.loads((ROOT / 'state/slimemold/clock/attempt-origins' / f'{ATTEMPT}.ready.json').read_text())
pid = os.getpid()
assert pid == ready['process']['pid']
started = datetime.fromtimestamp(ready['process']['started_at'], UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')
transcript = str(home / '.gemini/antigravity-cli/brain' / SID / '.system_generated/logs/transcript.jsonl')
(ROOT / 'snapshot.json').write_text(json.dumps({'protocol': 1, 'problems': [], 'sessions': [{
    'running': True, 'protocol': 1, 'agent': 'antigravity', 'event': 'SessionStart', 'remoteHost': None,
    'process': {'pid': pid, 'startedAt': started}, 'session': {'id': SID, 'transcriptPath': transcript},
}]}))
event = {'hookEventName': 'SessionStart', 'conversationId': SID, 'rootConversationId': SID,
         'lastUserInput': initial, 'transcriptPath': transcript}
shim = str(ROOT / 'bin/session-start')
def call(payload, isolated=True):
    argv = [shim] if isolated else [sys.executable, '-m', 'slimemold.antigravity_hook']
    output = subprocess.run(argv, input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=8)
    return json.loads(output.stdout)['injectSteps'][0]['systemMessage']['systemMessage'] if output.stdout else None
if MODE == 'wrong-runtime':
    assert call({**event, 'conversationId': 'child-session'}, isolated=False) is None
    assert slot.is_file()
    first = call(event, isolated=False)
else:
    first = call({**event, 'lastUserInput': 'replacement'} if MODE == 'replacement' else event)
second = call(event)
(ROOT / 'hook.json').write_text(json.dumps([first, second]))
"""


def executable(path: Path, source: str, root: Path, **constants: str) -> None:
    variables = {
        "ATTEMPT": ATTEMPT,
        "SID": SID,
        "MODEL": MODEL,
        "EFFORT": EFFORT,
        "MESSAGE": MESSAGE,
        **constants,
    }
    prefix = "".join(f"{key} = {value!r}\n" for key, value in variables.items())
    path.write_text(
        f"#!{root}/runtime/bin/python\nimport json, os, sys\nfrom pathlib import Path\nROOT = Path({str(root)!r})\n{prefix}{source}"
    )
    path.chmod(0o700)


def install(root: Path, archive: Path) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        raise ValueError("uv is required for the artifact replay")
    runtime = root / "runtime"
    python = runtime / "bin/python"
    commands = (
        [uv, "venv", "--quiet", "--python", sys.executable, str(runtime)],
        [uv, "pip", "install", "--quiet", "--no-deps", "--python", str(python), str(archive)],
    )
    for command in commands:
        subprocess.run(
            command, cwd=root, env={"HOME": str(root), "PATH": os.defpath}, check=True, timeout=90
        )
    (site,) = runtime.glob("lib/python*/site-packages")
    (site / "fixture_policy.py").write_text(POLICY)
    (site / "fixture_policy.pth").write_text("import fixture_policy\n")
    return python


def configure(root: Path, consumer: str, mode: str) -> tuple[Path, Path, Path]:
    for directory in (
        "app",
        "bin",
        "config",
        "data",
        "spores/revision",
        "state/slimemold/clock/attempt-origins",
    ):
        (root / directory).mkdir(mode=0o700, parents=True, exist_ok=True)
    role = root / "spores/revision" / f"spore-{ATTEMPT}.md"
    role.write_text("Synthetic installed role")
    destination = root / "state/slimemold/clock/attempt-origins" / f"{ATTEMPT}.json"
    (root / "policy").write_text("paused" if mode == "hold" else "allowed")
    (root / "events").write_text("")
    source = root / "consumer.py"
    shutil.copyfile(Path(__file__).with_name(consumer), source)
    wrapper = root / "bin/fleet-antigravity"
    if not wrapper.is_symlink():
        wrapper.symlink_to(source)
    (root / "consumer.json").write_text(
        json.dumps(
            {
                "runtime": str(root / "runtime"),
                "account": str(root),
                "app": str(root / "app"),
                "state": str(root / "state"),
                "config": str(root / "config"),
                "data": str(root / "data"),
                "fleet": str(root / "catalog"),
                "hls": str(root / "bin/hooklinesinker"),
                "injector": str(root / "bin/inject"),
                "path": f"{root}/bin:{os.defpath}",
            }
        )
    )
    for name, program in (
        ("inject", INJECT),
        ("agy", NATIVE),
        ("callboard", REPORT),
        ("hooklinesinker", REPORT),
        ("session-start", SHIM),
    ):
        executable(root / "bin" / name, program, root, MODE=mode)
    return role, destination, wrapper


def run(root: Path, python: Path, consumer: str, mode: str) -> None:
    role, destination, wrapper = configure(root, consumer, mode)
    ready, ack = (destination.with_suffix(suffix) for suffix in (".ready.json", ".ack.json"))
    deadline = int(time.time()) + 8
    env = {
        "HOME": str(root),
        "PATH": os.defpath,
        "SLIMEMOLD_ORIGIN_DEADLINE": str(deadline),
        "SLIMEMOLD_ATTEMPT_ID": ATTEMPT,
        "SLIMEMOLD_LAUNCH_ID": ATTEMPT,
        "SLIMEMOLD_LAUNCH_AGENT": role.stem,
        "SLIMEMOLD_ORIGIN_FILE": str(destination),
    }
    command = (
        str(python),
        "-I",
        str(wrapper),
        MODEL,
        EFFORT,
        str(role),
        "--require-origin-ack",
        "--",
        MESSAGE,
    )
    with subprocess.Popen(
        command,
        env=env,
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        try:
            if mode != "hold":
                until = time.monotonic() + 5
                while not ready.is_file() and child.poll() is None and time.monotonic() < until:
                    time.sleep(0.02)
                original = ready.read_bytes()
                record = json.loads(original)
                assert record["process"]["pid"] == child.pid and record["deadline"] == deadline
                staged = ack.with_suffix(".tmp")
                fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(b"{}" if mode == "invalid-ack" else original)
                staged.rename(ack)
            stdout, stderr = child.communicate(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
        assert stdout == b"" and b"must-not-reach-native" not in stderr
        assert child.returncode == {"hold": 75, "invalid-ack": 1}.get(mode, 0), stderr
    expected = {
        "hold": [],
        "invalid-ack": ["injected"],
        "replacement": ["injected", "native"],
        "wrong-runtime": ["injected", "native"],
        "original": ["injected", "native", "claimed"],
    }
    assert (root / "events").read_text().splitlines() == expected[mode]
    if mode in ("original", "replacement", "wrong-runtime"):
        first, replay = json.loads((root / "hook.json").read_bytes())
        assert "could not verify" in replay
        if mode == "original":
            assert (
                first.startswith("Synthetic installed role\n\n") and f"{role.stem} joined" in first
            )
            assert destination.stat().st_mode & 0o777 == 0o600
            receipt = json.loads(destination.read_bytes())
            assert receipt == {
                "schema_version": 1,
                "attempt_id": ATTEMPT,
                "launch_id": ATTEMPT,
                "harness": "antigravity",
                "handle": role.stem,
                "process": record["process"],
                "native_session_id": SID,
            }
        else:
            assert first == replay
    files = {path.name for path in destination.parent.iterdir()}
    expected_files = set() if mode == "hold" else {ready.name, ack.name}
    assert files == (expected_files | {destination.name} if mode == "original" else expected_files)
    print(f"Antigravity installed replay: {consumer}: {mode} passed", flush=True)
    if mode == "original":
        retry = subprocess.run(
            command,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert retry.returncode == 1 and destination.read_bytes() == json.dumps(receipt).encode()
        assert ready.read_bytes() == original and ack.read_bytes() == original
        assert (root / "events").read_text().splitlines() == [*expected[mode], "injected"]
        print("Antigravity installed replay: reserved paths refuse native replay", flush=True)


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: replay_antigravity.py WHEEL_OR_SDIST")
    archive = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="agy-installed-") as temporary:
        root = Path(temporary).resolve()
        python = install(root, archive)
        vectors = []
        for consumer in CONSUMERS:
            for mode in ("hold", "invalid-ack", "replacement", "wrong-runtime", "original"):
                run(root, python, consumer, mode)
                for path in (root / "state/slimemold/clock/attempt-origins").iterdir():
                    path.unlink()
            vectors.append(json.loads((root / "vector.json").read_bytes()))
        assert vectors[0] == vectors[1], vectors
        print("Antigravity installed replay: both consumers inject the same vector", flush=True)


if __name__ == "__main__":
    main()
