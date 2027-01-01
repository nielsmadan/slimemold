import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

WRAPPER = Path(__file__).with_name("launcher_wrapper.py").resolve()
UUID = "FC0813C6-0581-4ADD-A42B-2841DA123F04"
HANDLE = "spore-fc0813c605814adda42b2841da123f04"
CODEX_TOKEN = UUID[:8].lower()
MESSAGE = "[Bellhop fixture] literal; $(false)"
PROMPT = 'Synthetic "instructions"\nsecond line 🐈\n'

POLICY = """
import runpy, sys
from slimemold.config import service_policy
which = sys.argv.pop(1)
service_policy.installed_start_decision = lambda: service_policy.StartDecision(which, 'fixture policy')
runpy.run_module('slimemold', run_name='__main__')
"""

PYTHON_SHIM = """
import json, os, sys, time
from pathlib import Path
runtime = Path(sys.argv[0]).parent.parent
python = str(runtime / 'bin/fixture-python')
args = sys.argv[1:]
root = Path(os.environ['HOME']).parent
check = args == ['-I', '-m', 'slimemold', 'policy', 'start-check', '--json']
host = tuple(args[:3]) in (
    ('-I', '-m', 'slimemold.claude_host'), ('-I', '-m', 'slimemold.codex_host')
)
wrapper = args[:3] == ['-I', WRAPPER, str(root)]
if not (check or host or wrapper):
    sys.exit('unexpected fixture Python invocation')
with (root / 'events').open('a') as events:
    if check:
        print('check:' + runtime.name, file=events)
        assert set(os.environ) - {'__CF_USER_TEXT_ENCODING'} == {'HOME', 'PATH', 'LANG'}
        assert os.environ['PATH'] == '/usr/bin:/bin' and os.environ['LANG'] == 'en_US.UTF-8'
        assert sys.stdin.read() == ''
    elif host:
        print('host:' + runtime.name + ':' + args[2], file=events)
        if 'codex' in args[2]:
            expected = json.loads((root / 'expected-inputs').read_text())
            assert os.environ.get('SLIMEMOLD_LAUNCH_ID') == expected['launch_id']
            assert os.environ.get('SLIMEMOLD_LAUNCH_AGENT') == expected['agent']
        else:
            assert len(os.environ['SLIMEMOLD_LAUNCH_ID']) == 32
            assert os.environ['SLIMEMOLD_LAUNCH_AGENT'] == 'tester'
if check:
    decision = (root / 'policy').read_text()
    if decision == 'timeout':
        time.sleep(20)
    if decision == 'invalid':
        sys.exit('invalid reply fixture')
    if decision == 'invalid-zero':
        print('{ malformed fixture')
        sys.exit(0)
    args = ['-I', '-c', POLICY, decision, 'policy', 'start-check', '--json']
os.execve(python, [python, *args], os.environ)
"""

FAKE_HARNESS = """
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
root = Path(os.environ['HOME']).parent
args = sys.argv[1:]
if name == 'codex' and args == ['--version']:
    print('codex-cli 0.0.0' if (root / 'unsupported-codex').is_file() else 'codex-cli 0.179.0')
    sys.exit(0)
assert os.environ['BELLHOP_RUNTIME_DIR'] == str(root / 'runtime')
assert os.environ['XDG_STATE_HOME'] == str(root / 'state')
expected_inputs = json.loads((root / 'expected-inputs').read_text())
assert os.environ['CLAUDE_CONFIG_DIR'] == str(root / 'homes/claude')
assert os.environ['CODEX_HOME'] == str(root / 'homes/codex')
assert os.environ['PI_CODING_AGENT_DIR'] == str(root / 'homes/pi/agent')
opencode_home = root / 'homes/opencode'
paired = {'OPENCODE_CONFIG_DIR': str(opencode_home), 'OPENCODE_DB': str(opencode_home / 'opencode.db')}
assert {key: os.environ[key] for key in paired if key in os.environ} == (
    paired if name == 'opencode' else {}
)
assert os.environ['GIT_CONFIG_GLOBAL'] == str(root / 'gitconfig')
ui = name == 'codex' and '--remote' in args
for key in ('FIXTURE_PROVIDER_TOKEN', 'FIXTURE_GIT_TOKEN'):
    assert os.environ.get(key) == (None if ui else 'synthetic-only')
if name == 'claude':
    assert args[0] == '--settings' and 'hooks' in json.loads(args[1])
    args = args[2:]
    expected = ['--model', 'test-model', '--effort', 'high', '--append-system-prompt-file',
                str(root / 'tester.md'), '--name', 'tester', '--session-id', UUID, '--mcp-config',
                str(root / 'relay file.json'), '--', MESSAGE]
elif name == 'pi':
    assert 'SLIMEMOLD_PYTHON' not in os.environ
    filename = Path(expected_inputs['prompt'])
    dispatch = filename == root / 'spores/attempt' / (HANDLE + '.md')
    expected = ['-e', args[1], '--model', 'test/test-model', '--thinking', 'high',
                '--append-system-prompt', str(filename),
                *(() if dispatch else ('--name', 'tester')), '--session-id', UUID, MESSAGE]
    extension = Path(args[1])
    assert extension.is_file() and extension.is_relative_to(root / 'v1')
    assert extension.parts[-3:] == ('slimemold', 'adapters', 'pi.ts')
    assert os.environ['SLIMEMOLD_LAUNCH_AGENT'] == filename.stem
    if dispatch:
        assert os.environ['AC_PI_SPORE_HANDLE'] == HANDLE
        assert os.environ['AC_PI_SPORE_SESSION'] == UUID.lower()
    else:
        assert 'AC_PI_SPORE_HANDLE' not in os.environ and 'AC_PI_SPORE_SESSION' not in os.environ
elif name == 'opencode':
    assert os.environ['OPENCODE_DISABLE_CLAUDE_CODE'] == '1'
    assert os.environ['OPENCODE_DISABLE_EXTERNAL_SKILLS'] == '1'
    assert os.environ['OPENCODE_DISABLE_AUTOUPDATE'] == '1'
    assert json.loads(os.environ['OPENCODE_CONFIG_CONTENT']) == {
        'model': expected_inputs['model_spec'],
        'instructions': [expected_inputs['prompt']],
    }
    cwd = expected_inputs['cwd']
    expected = ['--standalone', '--prompt', MESSAGE, *([cwd] if cwd is not None else [])]
else:
    uri = expected_inputs['uri']
    assert Path(uri.removeprefix('unix://')).parent.resolve() == root / 'runtime'
    if ui:
        assert 'AC_CODEX_SPORE_STARTUP' not in os.environ
        expected = ['--dangerously-bypass-hook-trust', '--remote', uri, MESSAGE]
    else:
        assert os.environ['AC_CODEX_SPORE_STARTUP'] == '1'
        assert args[-9:-3:2] == ['-c', '-c', '-c']
        keys = [item.partition('=')[0] for item in args[-8:-3:2]]
        assert keys == ['mcp_servers.slimemold.command', 'mcp_servers.slimemold.args',
                        'mcp_servers.slimemold.env.SLIMEMOLD_CODEX_CHANNEL']
        args = args[:-9] + args[-3:]
        expected = ['-c', 'developer_instructions=' + json.dumps(PROMPT, ensure_ascii=False),
                    '-c', 'model="test-model"', '-c', 'model_reasoning_effort="high"',
                    'app-server', '--listen', uri]
if args != expected:
    sys.exit('fixture argv mismatch')
with (root / 'events').open('a') as events:
    print('harness:' + ('codex-ui' if ui else name), file=events)
sys.exit(23)
"""


def executable(path: Path, source: str, **constants: str) -> None:
    definitions = "".join(f"{name} = {value!r}\n" for name, value in constants.items())
    script = shlex.quote(f"import sys\nsys.argv.pop(0)\n{definitions}{source}")
    path.write_text(
        f"#!/bin/sh\nexec /usr/bin/env -u PWD -u SHLVL -u _ "
        f'{shlex.quote(sys.executable)} -c {script} "$0" "$@"\n'
    )
    path.chmod(0o700)


def setup(root: Path, archive: Path) -> None:
    for directory in (
        "runtime",
        "wrong-runtime",
        "home",
        "bin",
        "homes/claude",
        "homes/codex",
        "homes/pi/agent",
        "homes/opencode",
        "spores/attempt",
    ):
        (root / directory).mkdir(parents=True, exist_ok=True)
    (root / "runtime").chmod(0o700)
    (root / ".launcher-fixture").touch()
    (root / "tester.md").write_text(PROMPT)
    (root / "spores/attempt" / f"{HANDLE}.md").write_text(PROMPT)
    (root / "relay file.json").write_text('{"mcpServers": {}}')
    (root / "gitconfig").touch()
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("replay requires uv")
    install_env = {"HOME": str(root / "home"), "PATH": "/usr/bin:/bin"}
    for name in ("v1", "v2"):
        runtime = root / name
        subprocess.run(
            [uv, "venv", "--quiet", "--python", sys.executable, str(runtime)],
            cwd=root,
            env=install_env,
            check=True,
            timeout=30,
        )
        python = runtime / "bin/python"
        subprocess.run(
            [uv, "pip", "install", "--quiet", "--no-deps", "--python", str(python), str(archive)],
            cwd=root,
            env=install_env,
            check=True,
            timeout=90,
        )
        python.rename(python.with_name("fixture-python"))
        executable(python, PYTHON_SHIM, POLICY=POLICY, WRAPPER=str(WRAPPER))
    (root / "current").symlink_to(root / "v1")
    for name in ("claude", "codex", "pi", "opencode"):
        executable(
            root / "bin" / name,
            FAKE_HARNESS,
            HANDLE=HANDLE,
            UUID=UUID,
            MESSAGE=MESSAGE,
            PROMPT=PROMPT,
        )


def expect_inputs(
    root: Path, harness: str, prompt: Path, tail: list[str], *, effort: str = "high"
) -> None:
    uri = (tail[1] if tail[0] == "--remote" else tail[-1]) if harness == "codex" else None
    dispatch = harness == "codex" and prompt.stem == HANDLE
    cwd = tail[1] if harness == "opencode" and len(tail) >= 2 and tail[0] == "--cwd" else None
    model_spec = (
        ("test/test-model" if effort == "none" else f"test/test-model#{effort}")
        if harness == "opencode"
        else None
    )
    (root / "expected-inputs").write_text(
        json.dumps(
            {
                "prompt": str(prompt),
                "uri": uri,
                "agent": HANDLE if dispatch else None,
                "launch_id": CODEX_TOKEN if dispatch else None,
                "cwd": cwd,
                "model_spec": model_spec,
            }
        )
    )


def launch(  # noqa: PLR0913
    root: Path,
    invocation: tuple[str, Path, list[str]],
    decision: str,
    code: int,
    events: list[str],
    *,
    effort: str = "high",
) -> bytes:
    harness, prompt, tail = invocation
    (root / "policy").write_text(decision)
    (root / "events").write_text("")
    expect_inputs(root, harness, prompt, tail, effort=effort)
    python = (root / "current").resolve(strict=True) / "bin/python"
    model = "test/test-model" if harness in {"pi", "opencode"} else "test-model"
    result = subprocess.run(
        [str(python), "-I", str(WRAPPER), str(root), harness, model, effort, str(prompt), *tail],
        cwd=root,
        env={
            "HOME": str(root / "home"),
            "PATH": "/usr/bin:/bin",
            "BELLHOP_RUNTIME_DIR": str(root / "runtime"),
            "XDG_STATE_HOME": str(root / "state"),
            "SLIMEMOLD_LAUNCH_ID": "stale-id",
            "SLIMEMOLD_LAUNCH_AGENT": "stale-agent",
        },
        capture_output=True,
        check=False,
        timeout=20,
    )
    actual = (root / "events").read_text().splitlines()
    if result.returncode != code or actual != events:
        raise SystemExit(
            f"{harness}/{decision}: expected exit {code} and {events}; got {result.returncode} and {actual}"
        )
    if code in (69, 75) and b"fleet start held" not in result.stderr:
        raise SystemExit(f"{harness}/{decision}: the hold was not reported")
    print(f"{harness}/{decision}: exit {code}; {', '.join(actual)}")
    return result.stderr


def replay(root: Path, temp_alias: Path) -> None:
    standing = root / "tester.md"
    dispatch = root / "spores/attempt" / f"{HANDLE}.md"
    claude = ["--session-id", UUID, "--mcp-config", str(root / "relay file.json"), "--", MESSAGE]
    pi = ["--session-id", UUID, MESSAGE]
    opencode = ["--", MESSAGE]
    socket = f"unix://{root}/runtime/codex-{HANDLE}-{CODEX_TOKEN}.sock"
    server = ["app-server", "--listen", socket]
    ui = ["--remote", socket, MESSAGE]
    for harness, prompt, tail, role, host, native in (
        ("claude", standing, claude, "claude", ["host:v1:slimemold.claude_host"], "claude"),
        ("pi", standing, pi, "pi", [], "pi"),
        ("pi", dispatch, pi, "pi", [], "pi"),
        ("codex", dispatch, server, "codex-server", ["host:v1:slimemold.codex_host"], "codex"),
        ("codex", dispatch, ui, "codex-ui", ["host:v1:slimemold.codex_host"], "codex-ui"),
        ("opencode", standing, opencode, "opencode", [], "opencode"),
    ):
        invocation = (harness, prompt, tail)
        launch(root, invocation, "paused", 75, ["check:v1"])
        launch(root, invocation, "unavailable", 69, ["check:v1"])
        launch(
            root,
            invocation,
            "allowed",
            23,
            ["check:v1", f"inject:{role}", *host, f"harness:{native}"],
        )
    launch(
        root,
        ("opencode", dispatch, ["--cwd", str(root / "home"), "--", MESSAGE]),
        "allowed",
        23,
        ["check:v1", "inject:opencode", "harness:opencode"],
        effort="none",
    )
    without_identity = ["--remote", f"unix://{root}/runtime/untracked.sock", MESSAGE]
    launch(
        root,
        ("codex", standing, without_identity),
        "allowed",
        23,
        ["check:v1", "inject:codex-ui", "host:v1:slimemold.codex_host", "harness:codex-ui"],
    )
    oversized = root / "oversized.md"
    oversized.write_bytes(b"x" * (os.sysconf("SC_ARG_MAX") + 1))
    stderr = launch(root, ("codex", oversized, server), "allowed", 1, ["check:v1"])
    assert b"Codex launch arguments exceed the platform size limit" in stderr
    (root / "unsupported-codex").touch()
    for tail, role in ((server, "codex-server"), (ui, "codex-ui")):
        stderr = launch(
            root,
            ("codex", dispatch, tail),
            "allowed",
            1,
            ["check:v1", f"inject:{role}", "host:v1:slimemold.codex_host"],
        )
        assert b"unsupported Codex version: codex-cli 0.0.0" in stderr
    (root / "unsupported-codex").unlink()
    launch(root, ("pi", standing, pi), "invalid", 69, ["check:v1"])
    stderr = launch(root, ("pi", standing, pi), "invalid-zero", 69, ["check:v1"])
    assert b"start-check exited 0 without a valid reply" in stderr
    launch(root, ("pi", standing, pi), "timeout", 69, ["check:v1"])
    launch(
        root,
        ("codex", dispatch, ["--remote", f"unix://{root}/wrong-runtime/x.sock", MESSAGE]),
        "allowed",
        1,
        ["check:v1"],
    )
    alias = root / "endpoint-alias"
    alias.symlink_to(root / "runtime")
    system_alias = temp_alias / "runtime"
    filename = Path(socket.removeprefix("unix://")).name
    for directory in (alias, system_alias):
        alias_ui = ("codex", dispatch, ["--remote", f"unix://{directory / filename}", MESSAGE])
        launch(
            root,
            alias_ui,
            "allowed",
            23,
            ["check:v1", "inject:codex-ui", "host:v1:slimemold.codex_host", "harness:codex-ui"],
        )
    (root / "move-endpoint-alias").touch()
    moved = ("codex", dispatch, ["--remote", f"unix://{alias / filename}", MESSAGE])
    stderr = launch(root, moved, "allowed", 1, ["check:v1", "inject:codex-ui"])
    assert b"Codex endpoint parent changed after preparation" in stderr
    assert alias.resolve() == root / "wrong-runtime"
    (root / "move-endpoint-alias").unlink()
    (root / "rotate").touch()
    launch(root, ("pi", dispatch, pi), "allowed", 23, ["check:v1", "inject:pi", "harness:pi"])
    assert (root / "current").resolve() == root / "v2"
    (root / "current").unlink()
    (root / "current").symlink_to(root / "v1")
    launch(
        root,
        ("codex", dispatch, ui),
        "allowed",
        23,
        ["check:v1", "inject:codex-ui", "host:v1:slimemold.codex_host", "harness:codex-ui"],
    )
    assert (root / "current").resolve() == root / "v2"
    (root / "rotate").unlink()
    launch(
        root,
        ("claude", standing, claude),
        "allowed",
        23,
        ["check:v2", "inject:claude", "host:v2:slimemold.claude_host", "harness:claude"],
    )


if __name__ == "__main__":
    if sys.platform != "darwin" or len(sys.argv) != 2:
        sys.exit("usage on macOS: python tests/fixtures/replay_launcher.py WHEEL_OR_SDIST")
    with tempfile.TemporaryDirectory(prefix="launcher-", dir="/tmp") as temp:
        root = Path(temp).resolve()
        setup(root, Path(sys.argv[1]).resolve(strict=True))
        replay(root, Path(temp))
