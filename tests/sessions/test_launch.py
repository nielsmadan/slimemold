import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import pytest

from fixtures.launch_fixture import (
    HANDLE,
    MESSAGE,
    SECRETS,
    SESSION,
    Installation,
    Result,
    build_runtime,
)
from slimemold.adapters.antigravity.antigravity_launch import (
    _antigravity_argv,
    _select_app_home,
    invocation,
)
from slimemold.config import launcher_file
from slimemold.config.launcher_file import (
    CALLER_VARIABLES,
    NonoSandbox,
    NonoWorker,
    parse_launcher_file,
    read_launcher_file,
)
from slimemold.install.model import COMPLETE_MARKER, InstallPaths
from slimemold.install.ops import SwitchOptions, activate_version
from slimemold.runtime import self_exit
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.sessions import launch as launcher
from slimemold.sessions.launcher import fork_arguments, plan_launch
from slimemold.sessions.private_terminal import OwnedTerminal
from slimemold.spores import origin_observer, spore_checkout
from slimemold.spores.attempt_origin import OriginStart
from slimemold.spores.origin_observer import (
    Budget,
    OriginObserver,
    OriginProgram,
    ProcessQueue,
)
from slimemold.spores.origin_terminal import Identity, Pane

ROOT = Path(__file__).resolve().parents[2]
LAUNCHES = ("claude", "codex-server", "codex-ui", "pi", "antigravity", "opencode")


@pytest.fixture(scope="module")
def runtime(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_runtime(tmp_path_factory.mktemp("runtimes").resolve() / "v1")


@pytest.fixture
def site(tmp_path: Path, runtime: Path) -> Installation:
    return Installation(tmp_path, runtime)


def shared_env(site: Installation) -> dict[str, str]:
    return {
        "HOME": str(site.home),
        "PATH": f"{site.home}/bin:/fixture/caller:/usr/bin:/bin",
        "USER": "fixture",
        "BELLHOP_RUNTIME_DIR": str(site.socket_dir),
        "XDG_STATE_HOME": str(site.home / "state"),
        "TMUX": "/fixture/tmux 'with space',1,0",
        "TMUX_PANE": "%7",
        "LC_ALL": "C.UTF-8",
        "FIXTURE_PASSED": "named under pass",
        "CLAUDE_CONFIG_DIR": str(site.home / "homes/claude"),
        "CODEX_HOME": str(site.home / "homes/codex"),
        "PI_CODING_AGENT_DIR": str(site.home / "homes/pi/agent"),
        "FIXTURE_STORE": str(site.store),
        "FIXTURE_FIXED": "every harness",
        "FIXTURE_GITCONFIG": str(site.home / "gitconfig"),
    }


def host(site: Installation, harness: str) -> list[str]:
    return [str(site.runtime / "bin/python"), "-I", "-m", f"slimemold.{harness}_host"]


def run_log(site: Installation, agent: str, launch_id: str) -> str:
    return str(site.home / f"state/slimemold/clock/child-runs/{agent}.{launch_id}.jsonl")


def secrets(*names: str) -> dict[str, str]:
    return {name: SECRETS[name] for name in names}


def test_claude_gets_its_command_and_environment(site: Installation) -> None:
    result = site.launch("claude")
    assert result.argv == [
        *host(site, "claude"),
        *("--model", "model", "--effort", "high"),
        *("--append-system-prompt-file", str(site.prompt), "--name", "tester"),
        *("--session-id", SESSION, "--mcp-config", str(site.relay), "--", MESSAGE),
    ]
    launch_id = result.env.pop("SLIMEMOLD_LAUNCH_ID")
    assert re.fullmatch(r"[0-9a-f]{32}", launch_id)
    assert result.env == {
        **shared_env(site),
        **SECRETS,
        "SLIMEMOLD_LAUNCH_AGENT": "tester",
        "PRATFALL_RUN_LOG": run_log(site, "tester", launch_id),
    }


def test_the_slimemold_command_starts_a_harness_through_a_link(site: Installation) -> None:
    entry = site.program("versioned", "")
    entry.write_text(
        f"#!{site.runtime}/bin/python\nimport sys\nfrom slimemold.cli import main\nsys.exit(main())\n"
    )
    stable = site.home / "stable/slimemold"
    stable.parent.mkdir()
    stable.symlink_to(entry)
    site.file("injected.json", json.dumps(site.injected))
    done = subprocess.run(
        [str(stable), "launch", "--config", str(site.config), *site.args("claude")],
        env=site.caller(),
        cwd=site.home,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    result = Result(**json.loads(done.stdout))
    assert result.argv[:4] == host(site, "claude")
    assert result.argv[-1] == MESSAGE


def test_a_fork_gets_claudes_environment_and_no_identity(site: Installation) -> None:
    options = fork_arguments(SESSION, "claude-opus-5-6[1m]", "high", site.prompt, MESSAGE)
    done = site.run("claude", *options, env={"SLIMEMOLD_LAUNCH_AGENT": "inherited"})
    assert done.returncode == 0, done.stderr
    result = Result(**json.loads(done.stdout))
    program = str(site.home / "bin/claude")
    assert result.argv[-15:] == [program, "--fallback-model", "", *options]
    assert result.env == {**shared_env(site), **SECRETS}


def test_a_paused_clock_holds_a_fork(site: Installation) -> None:
    site.file("decision", "paused")
    options = fork_arguments(SESSION, "claude-opus-5-6", "high", site.prompt, MESSAGE)
    assert site.run("claude", *options).returncode == 75
    assert not site.was_injected


def test_codex_server_gets_the_prompt_and_its_secrets(site: Installation) -> None:
    result = site.launch("codex-server")
    prompt = json.dumps(site.prompt.read_text(), ensure_ascii=False)
    assert result.argv == [
        *host(site, "codex"),
        *("-c", f"developer_instructions={prompt}"),
        *("-c", 'model="model"', "-c", 'model_reasoning_effort="high"'),
        *("app-server", "--listen", site.socket),
    ]
    assert result.env == {
        **shared_env(site),
        **secrets("FIXTURE_GIT_TOKEN"),
        "SLIMEMOLD_LAUNCH_AGENT": "tester",
        "SLIMEMOLD_LAUNCH_ID": "0123abcd",
        "PRATFALL_RUN_LOG": run_log(site, "tester", "0123abcd"),
        "SLIMEMOLD_CODEX_PERMANENT": "1",
    }


def test_codex_ui_gets_no_secret_and_needs_no_injection(site: Installation) -> None:
    result = site.launch("codex-ui")
    assert result.argv == [
        *host(site, "codex"),
        "--dangerously-bypass-hook-trust",
        *("--remote", site.socket, MESSAGE),
    ]
    assert result.env == {
        **shared_env(site),
        "SLIMEMOLD_LAUNCH_AGENT": "tester",
        "SLIMEMOLD_LAUNCH_ID": "0123abcd",
        "PRATFALL_RUN_LOG": run_log(site, "tester", "0123abcd"),
    }
    assert not site.was_injected


@pytest.mark.parametrize("leg", ["codex-server", "codex-ui"])
def test_confined_codex_trusts_the_checkout_and_keeps_sqlite_private(
    site: Installation, leg: str
) -> None:
    home = site.home / "worker home"
    checkout = site.home / "assigned.checkout"
    args = site.args(leg)[1:]
    plan = plan_launch(
        site.runtime / "bin/python",
        "codex",
        args,
        runtime_dir=site.socket_dir,
        codex_sandbox=(home, checkout),
    )
    assert plan.role == leg
    assert (
        f'projects={{ {json.dumps(str(checkout))} = {{ trust_level = "trusted" }} }}' in plan.argv
    )
    assert f"sqlite_home={json.dumps(str(home))}" in plan.argv
    assert 'cli_auth_credentials_store="file"' in plan.argv
    assert 'sandbox_mode="danger-full-access"' in plan.argv


def test_pi_loads_the_packaged_adapter_and_its_own_fixed_variables(site: Installation) -> None:
    result = site.launch("pi")
    adapter = next(site.runtime.glob("lib/python3.*/site-packages/slimemold/adapters/pi.ts"))
    assert result.argv[-13:] == [
        *("-e", str(adapter), "--model", "provider/model", "--thinking", "high"),
        *("--append-system-prompt", str(site.prompt), "--name", "tester"),
        *("--session-id", SESSION, MESSAGE),
    ]
    launch_id = result.env.pop("SLIMEMOLD_LAUNCH_ID")
    assert result.env == {
        **shared_env(site),
        **secrets("FIXTURE_GIT_TOKEN"),
        "PRATFALL_RUN_LOG": run_log(site, "tester", launch_id),
        "FIXTURE_FIXED": "pi only",
        "SLIMEMOLD_LAUNCH_AGENT": "tester",
    }


@pytest.mark.parametrize(
    ("sandboxed", "expected"), [(True, 1), (False, 0)], ids=["sandboxed", "unsandboxed"]
)
def test_only_a_sandboxed_pi_answers_the_project_trust_prompt_with_no(
    site: Installation, sandboxed: bool, expected: int
) -> None:
    plan = plan_launch(site.runtime / "bin/python", "pi", site.args("pi")[1:], sandboxed=sandboxed)
    assert plan.argv.count("--no-approve") == expected


def test_opencode_gets_its_command_isolation_env_and_db(site: Installation) -> None:
    result = site.launch("opencode")
    assert result.argv[-4:] == [
        str(site.home / "bin/opencode"),
        "--standalone",
        "--prompt",
        MESSAGE,
    ]
    log = Path(result.env.pop("PRATFALL_RUN_LOG"))
    assert re.fullmatch(r"tester\.[0-9a-f]{32}\.jsonl", log.name)
    assert str(log) == run_log(site, "tester", log.name.split(".")[1])
    assert not log.parent.exists()
    assert result.env == {
        **shared_env(site),
        **secrets("FIXTURE_GIT_TOKEN"),
        "OPENCODE_CONFIG_DIR": str(site.home / "homes/opencode"),
        "OPENCODE_DB": str(site.home / "homes/opencode/opencode.db"),
        "OPENCODE_CONFIG_CONTENT": json.dumps(
            {"model": "provider/model#high", "instructions": [str(site.prompt)]}
        ),
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }

    work = site.home / "work"
    done = site.run(
        "opencode", "provider/model", "none", str(site.prompt), "--cwd", str(work), "--", MESSAGE
    )
    assert done.returncode == 0, done.stderr
    with_cwd = Result(**json.loads(done.stdout))
    assert with_cwd.argv[-5:] == [
        str(site.home / "bin/opencode"),
        "--standalone",
        "--prompt",
        MESSAGE,
        str(work),
    ]
    assert json.loads(with_cwd.env["OPENCODE_CONFIG_CONTENT"]) == {
        "model": "provider/model",
        "instructions": [str(site.prompt)],
    }


@pytest.mark.parametrize("launch", LAUNCHES)
def test_only_opencode_gets_its_config_directory_and_database(
    site: Installation, launch: str
) -> None:
    result = site.launch(launch)
    home = site.home / "homes/opencode"
    paired = {"OPENCODE_CONFIG_DIR": str(home), "OPENCODE_DB": str(home / "opencode.db")}
    assert {name: value for name, value in result.env.items() if name in paired} == (
        paired if launch == "opencode" else {}
    )


def test_opencode_identity_env_overrides_harness_env(site: Installation) -> None:
    site.write(site.toml() + 'OPENCODE_DISABLE_AUTOUPDATE = "0"\n')
    result = site.launch("opencode")
    assert result.env["OPENCODE_DISABLE_AUTOUPDATE"] == "1"


def test_antigravity_runs_in_its_own_home_with_the_pinned_hook_interpreter(
    site: Installation,
) -> None:
    result = site.launch("antigravity")
    *options, initial = result.argv[-6:]
    assert options == ["--model", "model", "--effort", "high", "--prompt-interactive"]
    assert initial.startswith("[Fleet startup ") and initial.endswith(MESSAGE)
    slot = Path(result.env.pop("SLIMEMOLD_ANTIGRAVITY_STARTUP"))
    assert slot.parent == site.app
    assert result.env == {
        **shared_env(site),
        **secrets("FIXTURE_GIT_TOKEN"),
        "HOME": str(site.app),
        "ANTIGRAVITY_HOME": str(site.app),
        "XDG_CONFIG_HOME": str(site.home / ".config"),
        "XDG_DATA_HOME": str(site.home / ".local/share"),
        "AGENT_HARNESS": "antigravity",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        "PRATFALL_RUN_LOG": run_log(site, HANDLE, HANDLE.removeprefix("spore-")),
        "SLIMEMOLD_HOOK_PYTHON": str(site.runtime / "bin/python"),
    }


class ObserverWithItsTerminal(OriginObserver):
    def __init__(
        self,
        directory: Path,
        cwd: Path,
        env: dict[str, str],
        socket: Path,
        program: OriginProgram,
    ) -> None:
        super().__init__(directory, cwd, env, socket, program)
        self.terminal: OwnedTerminal | None = None
        self.events: list[str] = []

    def _owned_terminal(
        self, argv: tuple[str, ...], sock: Path, name: str, deadline: float | None = None
    ) -> OwnedTerminal:
        try:
            self.terminal = super()._owned_terminal(argv, sock, name, deadline)
        except Exception as exc:
            self.events.append(f"owned_terminal raised {type(exc).__name__}: {exc}")
            raise
        self.events.append(f"owned_terminal ok (pane_pid={self.terminal.pane_pid})")
        return self.terminal

    def _pane(self, server: int, source: tuple[int, int], budget: Budget) -> Pane:
        try:
            return super()._pane(server, source, budget)
        except Exception as exc:
            self.events.append(f"pane raised {type(exc).__name__}: {exc}")
            raise

    def _stage(
        self, pane: Pane, argv: tuple[str, ...], budget: Budget, agent: str
    ) -> Identity | None:
        stage = super()._stage(pane, argv, budget, agent)
        if stage is None:
            self.events.append(f"stage returned None (remaining={budget.remaining():.2f}s)")
        return stage

    def _exec(
        self, queue: ProcessQueue, stage: Identity, budget: Budget, same_pane: Callable[[], bool]
    ) -> Identity | None:
        found = super()._exec(queue, stage, budget, same_pane)
        if found is None:
            self.events.append(f"exec returned None (remaining={budget.remaining():.2f}s)")
        return found

    def failure_detail(self, origin_path: Path, deadline: int) -> str:
        present = {
            suffix: origin_path.with_suffix(suffix).exists()
            for suffix in (".ready.json", ".ack.json", ".json")
        }
        root_rc = None if self.terminal is None else self.terminal.root.poll()
        return (
            f"remaining={deadline - time.time():.2f}s, "
            f"root_rc={root_rc}, "
            f"files={present}, "
            f"events={self.events}"
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin kqueue process observation")
@pytest.mark.parametrize("built_in", [False, True], ids=["wrapper", "built-in-launcher"])
def test_the_origin_observer_witnesses_an_antigravity_worker(
    runtime: Path, built_in: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if (tmux := shutil.which("tmux")) is None:
        pytest.skip("private tmux unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        site = Installation(Path(temp), runtime)
        site.program("agy", "import os\nos.execv('/bin/cat', ['cat'])\n")
        python = site.current / "bin/python"
        wrapper = site.file(
            "bin/fleet-antigravity",
            "import os, sys\n"
            f"command = ({str(python)!r}, '-I', '-m', 'slimemold.launch', 'antigravity')\n"
            "os.execv(command[0], (*command, *sys.argv[1:]))\n",
        )
        packaged = next(site.runtime.glob("lib/python3.*/site-packages/slimemold/launch.py"))
        module = ("-m", "slimemold.launch", "--config", str(site.config), "antigravity")
        launcher, start_args = (packaged, module) if built_in else (wrapper, (str(wrapper),))
        clock = site.home / "state/slimemold/clock"
        clock.parent.mkdir(parents=True)
        socket = site.home / "o.sock"
        caller = site.caller() | {"PATH": f"{Path(tmux).parent}:{os.defpath}"}
        observer = ObserverWithItsTerminal(
            clock,
            site.home,
            caller,
            socket,
            OriginProgram(
                launcher,
                (str(python), "-I", *start_args),
                Path(sys.executable),
                Path("/bin/cat"),
                site.app,
            ),
        )
        real_processes = self_exit.processes

        def observed_processes(*, timeout: float = 3) -> dict[int, Process]:
            try:
                return real_processes(timeout=timeout)
            except Exception as exc:
                observer.events.append(f"processes raised {type(exc).__name__}: {exc}")
                raise

        monkeypatch.setattr(origin_observer, "processes", observed_processes)
        site.file("injected.json", json.dumps(site.injected))
        attempt = UUID(SESSION).hex
        deadline = int(time.time()) + 60
        start = OriginStart(attempt, (HANDLE, "antigravity", attempt), deadline)
        start.path(clock).parent.mkdir(parents=True, mode=0o700)
        try:
            witness = observer(
                ("fleet-antigravity", "model", "high", str(site.role), "--", MESSAGE),
                start.environment(clock),
                deadline,
            )
            assert witness is not None, observer.failure_detail(start.path(clock), deadline)
            ack = json.loads(start.path(clock).with_suffix(".ack.json").read_bytes())
            assert witness.native.generation() == Generation(**ack["process"])
        finally:
            if (terminal := observer.terminal) is not None and terminal.root.poll() is None:
                terminal.root.terminate()
                terminal.root.wait(timeout=10)


def test_the_startup_hook_registered_through_the_runtime_link_joins(
    site: Installation,
) -> None:
    conversation = "37eb86ad-5d06-423f-9ffa-33fc26925d64"
    site.program("hooklinesinker", "import sys\nprint(open(sys.argv[0] + '.json').read())\n")
    site.program("bellhop", 'import json\nprint(json.dumps({"session": {"agent": "lead-a"}}))\n')
    reply = {
        "schema_version": 1,
        "status": "ok",
        "displaced": [],
        "participant": {"handle": HANDLE, "kind": "agent", "route": conversation},
    }
    site.program("callboard", f"print({json.dumps(json.dumps(reply))})\n")
    logs = site.app / f".gemini/antigravity-cli/brain/{conversation}/.system_generated/logs"
    site.program(
        "agy",
        f"""
import json, os, subprocess, sys
from datetime import UTC, datetime
from pathlib import Path
startup = json.loads(Path(os.environ["SLIMEMOLD_ANTIGRAVITY_STARTUP"]).read_text())
transcript = {str(logs / "transcript.jsonl")!r}
started = datetime.fromtimestamp(startup["process"]["started_at"], UTC)
root = {{
    "running": True, "protocol": 1, "agent": "antigravity", "event": "SessionStart",
    "remoteHost": None, "session": {{"id": {conversation!r}, "transcriptPath": transcript}},
    "process": {{"pid": os.getpid(), "startedAt": started.isoformat().replace("+00:00", "Z")}},
}}
Path({str(site.hls)!r} + ".json").write_text(
    json.dumps({{"protocol": 1, "problems": [], "sessions": [root]}})
)
event = {{
    "hookEventName": "SessionStart", "conversationId": {conversation!r},
    "rootConversationId": {conversation!r}, "lastUserInput": sys.argv[-1],
    "transcriptPath": transcript,
}}
command = ({str(site.current / "bin/python")!r}, "-I", "-m", "slimemold.antigravity_hook")
hook = subprocess.run(command, input=json.dumps(event), text=True, capture_output=True)
print(hook.stdout, hook.stderr)
""",
    )
    done = site.run(*site.args("antigravity"))
    assert done.returncode == 0, done.stderr
    [step] = json.loads(done.stdout)["injectSteps"]
    note = step["systemMessage"]["systemMessage"]
    assert note.startswith("Worker role") and f"{HANDLE} joined" in note


def test_dispatched_workers_get_their_join_hints(site: Installation) -> None:
    site.injected["SLIMEMOLD_CODEX_PERMANENT"] = "1"
    pi = site.launch("pi", dispatched=True).env
    assert (pi["SLIMEMOLD_SPORE_HANDLE"], pi["SLIMEMOLD_SPORE_SESSION"]) == (HANDLE, SESSION)
    assert "SLIMEMOLD_CODEX_SPORE_STARTUP" not in pi
    codex = site.launch("codex-server", dispatched=True).env
    assert codex["SLIMEMOLD_CODEX_SPORE_STARTUP"] == "1"
    assert "SLIMEMOLD_CODEX_PERMANENT" not in codex
    ui = site.launch("codex-ui", dispatched=True).env
    assert not {name for name in ui if "SPORE" in name}


@pytest.mark.parametrize("launch", ["claude", "codex-server", "pi", "opencode"])
def test_a_worker_launch_gets_its_own_run_log_whatever_the_caller_has(
    site: Installation, launch: str
) -> None:
    site.injected["PRATFALL_RUN_LOG"] = "/fixture/injected.jsonl"
    args: tuple[str, ...]
    if launch.startswith("codex"):
        socket = f"unix://{site.socket_dir}/codex-{HANDLE}-0123abcd.sock"
        args = ("codex", "model", "high", str(site.role), "app-server", "--listen", socket)
    else:
        args = site.args(launch, dispatched=True)
    done = site.run(*args, env={"PRATFALL_RUN_LOG": "/fixture/caller.jsonl"})
    assert done.returncode == 0, done.stderr
    log = Path(json.loads(done.stdout)["env"]["PRATFALL_RUN_LOG"])
    assert str(log) == run_log(site, HANDLE, log.name.split(".")[1])


def test_a_launch_whose_id_no_reader_accepts_gets_no_run_log(site: Installation) -> None:
    socket = f"unix://{site.socket_dir}/codex-tester-0123abcd0123.sock"
    args = ("codex", "model", "high", str(site.prompt), "app-server", "--listen", socket)
    done = site.run(*args)
    assert done.returncode == 0, done.stderr
    env = json.loads(done.stdout)["env"]
    assert env["SLIMEMOLD_LAUNCH_ID"] == "0123abcd0123"
    assert "PRATFALL_RUN_LOG" not in env


@pytest.mark.parametrize("role", ["spores/revision/cedar.md", "spore-" + "a" * 32 + ".md"])
def test_ambiguous_codex_origin_does_not_get_permanent_marker(
    site: Installation, role: str
) -> None:
    prompt = site.file(role, "fixture")
    socket = f"unix://{site.socket_dir}/codex-{prompt.stem}-0123abcd.sock"
    site.injected["SLIMEMOLD_CODEX_PERMANENT"] = "1"
    done = site.run("codex", "model", "high", str(prompt), "app-server", "--listen", socket)
    assert done.returncode == 0, done.stderr
    env = json.loads(done.stdout)["env"]
    assert "SLIMEMOLD_CODEX_PERMANENT" not in env


@pytest.mark.parametrize("launch", LAUNCHES)
def test_the_agent_socket_never_reaches_a_harness_or_the_injector(
    site: Installation, launch: str
) -> None:
    site.injected["SSH_AUTH_SOCK"] = "/fixture/injected.sock"
    site.injected["FIXTURE_UNNAMED"] = "injected"
    env = site.launch(launch).env
    assert not {"SSH_AUTH_SOCK", "FIXTURE_UNNAMED"} & env.keys()
    if site.was_injected:
        assert not {"SSH_AUTH_SOCK", "FIXTURE_UNNAMED"} & site.injector_call.env.keys()


def test_the_injector_gets_its_variables_and_no_secret(site: Installation) -> None:
    site.launch("claude")
    call = site.injector_call
    assert call.env["FIXTURE_STORE"] == str(site.store)
    assert call.env["FIXTURE_REQUIRE"] == "1"
    assert not SECRETS.keys() & call.env.keys()
    assert not any(value in "\0".join(call.argv) for value in SECRETS.values())


@pytest.mark.parametrize("launch", ["claude", "codex-server"])
def test_the_injector_cannot_replace_launch_metadata(site: Installation, launch: str) -> None:
    caller = {name: str(site.home / name) for name in CALLER_VARIABLES} | {
        "TMPDIR": str(site.home),
        "BELLHOP_RUNTIME_DIR": str(site.socket_dir),
    }
    expected = {**shared_env(site), **caller}
    replaced = (*CALLER_VARIABLES, "HOME", "PATH", "TMUX", "TMUX_PANE")
    site.file(
        "during.py",
        f"import os\nfor name in {replaced!r}: os.environ[name] = '/fixture/injected'\n",
    )
    env = site.launch(launch, env=caller).env
    assert {name: env[name] for name in replaced} == {name: expected[name] for name in replaced}


def test_the_injector_wins_for_a_variable_under_pass(site: Installation) -> None:
    site.injected["FIXTURE_PASSED"] = "from the injector"
    assert site.launch("claude").env["FIXTURE_PASSED"] == "from the injector"


def test_one_part_of_a_terminal_pair_is_dropped(site: Installation) -> None:
    env = site.launch("claude", env={"TMUX": ""}).env
    assert not {"TMUX", "TMUX_PANE"} & env.keys()


@pytest.mark.parametrize("launch", LAUNCHES)
def test_without_an_injector_the_caller_supplies_the_named_secrets(
    site: Installation, launch: str
) -> None:
    site.write(site.toml(injector=""))
    env = site.launch(launch, env=SECRETS).env
    named = {
        "claude": tuple(SECRETS),
        "codex-ui": (),
    }.get(launch, ("FIXTURE_GIT_TOKEN",))
    assert {name: env[name] for name in SECRETS if name in env} == secrets(*named)
    assert not {"FIXTURE_STORE", "FIXTURE_UNNAMED", "SSH_AUTH_SOCK"} & env.keys()
    assert not site.was_injected


def test_every_stage_uses_the_runtime_resolved_first(site: Installation) -> None:
    elsewhere = site.home / "v2"
    elsewhere.mkdir()
    site.file(
        "during.py",
        f"from pathlib import Path\ncurrent = Path({str(site.current)!r})\n"
        f"current.unlink()\ncurrent.symlink_to({str(elsewhere)!r})\n",
    )
    assert site.launch("claude").argv[0] == str(site.runtime / "bin/python")
    assert (site.home / "checks").read_text().splitlines() == [str(site.runtime)]


@pytest.mark.parametrize("launch", LAUNCHES)
def test_a_paused_clock_holds_every_harness_before_the_injection(
    site: Installation, launch: str
) -> None:
    site.file("decision", "paused")
    done = site.run(*site.args(launch))
    assert done.returncode == 75
    [line] = site.holds()
    assert isinstance(line.pop("at"), int)
    harness = launch.partition("-")[0]
    assert line == {"harness": harness, "decision": "paused", "reason": "fixture policy"}
    assert not site.was_injected


def test_an_unavailable_policy_exits_69(site: Installation) -> None:
    site.file("decision", "unavailable")
    assert site.run(*site.args("claude")).returncode == 69
    assert site.holds()[0]["decision"] == "unavailable"


def damaged_hold(site: Installation) -> str:
    done = site.run(*site.args("claude"))
    assert done.returncode == 69, done.stderr
    log = site.home / "state/slimemold/launch-holds.log"
    [line] = map(json.loads, log.read_text().splitlines())
    assert line["decision"] == "unavailable"
    assert not (site.home / "checks").exists() and not site.was_injected
    return str(line["reason"])


def test_a_file_others_can_write_holds_the_start(site: Installation) -> None:
    site.config.chmod(0o620)
    assert "writable only by its owner" in damaged_hold(site)


def test_an_unknown_key_holds_the_start(site: Installation) -> None:
    site.write(site.toml(top='shell = "/bin/sh"'))
    assert "unknown keys in launcher file: 'shell'" in damaged_hold(site)


def test_a_deeply_nested_file_holds_the_start(site: Installation) -> None:
    site.write("pass = " + "[" * 100_000)
    assert "invalid TOML" in damaged_hold(site)


def test_a_missing_file_holds_the_start(site: Installation) -> None:
    site.config.unlink()
    reason = damaged_hold(site)
    assert "No such file" in reason and str(site.config) in reason


def fake_owners(monkeypatch: pytest.MonkeyPatch, owners: dict[Path, int]) -> None:
    faked = {
        (info.st_dev, info.st_ino): uid for path, uid in owners.items() if (info := path.stat())
    }

    def with_owner(real: Callable[..., os.stat_result]) -> Callable[..., os.stat_result]:
        def call(*args: object, **kwargs: object) -> os.stat_result:
            info = real(*args, **kwargs)
            uid = faked.get((info.st_dev, info.st_ino), info.st_uid)
            return os.stat_result((*info[:4], uid, *info[5:10]))

        return call

    for name in ("stat", "fstat"):
        monkeypatch.setattr(os, name, with_owner(getattr(os, name)))


PACKAGE_OWNER, FOREIGN = 4242, 4343


@pytest.mark.parametrize(
    ("file_owner", "folder_owner", "refused"),
    [
        (None, None, None),
        (0, 0, None),
        (PACKAGE_OWNER, PACKAGE_OWNER, None),
        (0, None, None),
        (FOREIGN, 0, "expected a regular file"),
        (0, FOREIGN, "expected a folder"),
    ],
)
def test_the_file_and_its_folder_need_a_trusted_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    file_owner: int | None,
    folder_owner: int | None,
    refused: str | None,
) -> None:
    path = tmp_path / "launcher.toml"
    path.touch(mode=0o600)
    named = {path: file_owner, tmp_path: folder_owner}
    fake_owners(
        monkeypatch,
        {
            Path(launcher_file.__file__): PACKAGE_OWNER,
            **{place: uid for place, uid in named.items() if uid is not None},
        },
    )
    if refused is None:
        assert read_launcher_file(path, tmp_path).harnesses == {}
    else:
        with pytest.raises(ValueError, match=refused):
            read_launcher_file(path, tmp_path)


@pytest.mark.parametrize("mode", [0o770, 0o707])
def test_a_folder_others_can_write_holds_the_start(site: Installation, mode: int) -> None:
    site.config.parent.chmod(mode)
    assert f"{site.config.parent}: expected a folder" in damaged_hold(site)


def test_a_package_outside_its_environment_holds_the_start_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "prefix", str(tmp_path.resolve()))
    with pytest.raises(SystemExit) as stopped:
        launcher.main(("claude", "model", "high"), {}, tmp_path)
    assert stopped.value.code == 69
    assert "cannot start the installed Slime Mold runtime" in capsys.readouterr().err
    line = json.loads((tmp_path / ".local/state/slimemold/launch-holds.log").read_text())
    assert line["decision"] == "unavailable"
    assert str(Path(launcher.__file__).parents[1] / "launch.py") in line["reason"]


def test_a_stage_outside_isolated_mode_holds_the_start(site: Installation) -> None:
    source = next(site.runtime.glob("lib/python3.*/site-packages/slimemold/launch.py"))
    harness, *rest = site.args("claude")
    stage = ("--fleet-core-prepare", harness, str(site.home), str(site.config), *rest)
    done = subprocess.run(
        (str(site.runtime / "bin/python"), "-P", str(source), *stage),
        env={**site.caller(), "PYTHONPATH": str(source.parents[1])},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 69, done.stderr
    assert "isolated Slime Mold package" in done.stderr
    assert not site.was_injected


def test_a_file_damaged_during_the_injection_is_logged_in_the_callers_state(
    site: Installation,
) -> None:
    site.file(
        "during.py",
        f"import os\nos.chmod({str(site.config)!r}, 0o666)\n"
        "os.environ['XDG_STATE_HOME'] = os.environ['HOME'] + '/injected-state'\n",
    )
    assert site.run(*site.args("claude")).returncode == 69
    log = site.home / "state/slimemold/launch-holds.log"
    assert "writable only by its owner" in json.loads(log.read_text())["reason"]


@pytest.mark.parametrize(
    ("launch", "program"),
    [
        ("claude", "claude"),
        ("codex-ui", "codex"),
        ("pi", "pi"),
        ("antigravity", "agy"),
        ("antigravity", "callboard"),
    ],
)
def test_a_program_the_harness_needs_is_missed_before_the_injection(
    site: Installation, launch: str, program: str
) -> None:
    site.write(site.toml().replace('path_last = ["/usr/bin", "/bin"]', "path_last = []"))
    (site.bins / program).unlink()
    assert f"not on the PATH of the launch: {program}\n" in site.refused(launch)
    assert not site.was_injected


@pytest.mark.parametrize("value", [None, ""])
def test_a_missing_required_secret_is_refused_by_name(
    site: Installation, value: str | None
) -> None:
    del site.injected["FIXTURE_MODEL_TOKEN"]
    if value is not None:
        site.injected["FIXTURE_MODEL_TOKEN"] = value
    error = site.refused()
    assert "missing required secrets: FIXTURE_MODEL_TOKEN\n" in error
    assert not any(secret in error for secret in SECRETS.values())


def test_a_forbidden_store_is_refused_under_another_name(site: Installation) -> None:
    site.store.unlink()
    site.store.hardlink_to(site.other_store)
    assert "must not use" in site.refused()
    assert not site.was_injected


def test_the_callers_own_store_is_refused_when_the_file_says_so(site: Installation) -> None:
    caller = {"FIXTURE_STORE": str(site.store)}
    assert site.launch("claude", env=caller).env["FIXTURE_STORE"] == str(site.store)
    (site.home / "injector.json").unlink()
    site.write(site.toml().replace("[injector]\n", "[injector]\nforbid_caller_store = true\n"))
    for named in (str(site.store), "~/store.enc"):
        assert "must not use" in site.refused(env={"FIXTURE_STORE": named})
    assert "must be an absolute path" in site.refused(env={"FIXTURE_STORE": "store.enc"})
    assert not site.was_injected


def test_a_store_replaced_during_the_injection_by_a_forbidden_one_is_refused(
    site: Installation,
) -> None:
    site.file(
        "during.py",
        f"import os\nos.unlink({str(site.store)!r})\n"
        f"os.link({str(site.other_store)!r}, {str(site.store)!r})\n",
    )
    assert "must not use" in site.refused()


@pytest.mark.parametrize("damage", ["link", "writable"])
def test_an_unsafe_store_is_refused(site: Installation, damage: str) -> None:
    if damage == "link":
        site.store.rename(site.home / "moved.enc")
        site.store.symlink_to(site.home / "moved.enc")
    else:
        site.store.chmod(0o660)
    assert "injector.store must" in site.refused()


def test_a_store_changed_by_the_injector_stops_the_start(site: Installation) -> None:
    site.injected["FIXTURE_STORE"] = str(site.other_store)
    assert "FIXTURE_STORE does not name the configured store" in site.refused()


def test_a_launcher_file_changed_during_the_injection_stops_the_start(
    site: Installation,
) -> None:
    site.file("during.py", f"open({str(site.config)!r}, 'a').write('# later')\n")
    assert "launcher file changed" in site.refused()


def test_arguments_changed_by_the_injector_stop_the_start(site: Installation) -> None:
    site.file("during.py", "import sys\nsys.argv[-1] = 'another message'\n")
    assert "changed the launch arguments" in site.refused()


@pytest.mark.parametrize(
    ("launch", "variable"),
    [
        ("claude", "CLAUDE_CONFIG_DIR"),
        ("codex-server", "CODEX_HOME"),
        ("pi", "PI_CODING_AGENT_DIR"),
        ("antigravity", "ANTIGRAVITY_HOME"),
    ],
)
def test_a_wrong_home_is_refused(site: Installation, launch: str, variable: str) -> None:
    error = site.refused(launch, env={variable: str(site.home)})
    assert f"{variable} names another home" in error
    assert not site.was_injected


def test_an_empty_home_variable_names_no_home(site: Installation) -> None:
    env = site.launch("claude", env={"CLAUDE_CONFIG_DIR": ""}).env
    assert env["CLAUDE_CONFIG_DIR"] == str(site.home / "homes/claude")


def test_a_harness_without_a_table_or_a_home_is_refused(site: Installation) -> None:
    (site.home / "homes/claude").rmdir()
    assert "claude.home must name an existing directory" in site.refused()
    text = site.toml()
    table = text[text.index("[claude]") : text.index("[codex]")]
    site.write(text.replace(table, ""))
    assert "no [claude] table" in site.refused()


def test_a_wrapper_can_name_the_file(site: Installation) -> None:
    other = site.config.rename(site.home / "elsewhere.toml")
    done = site.run("--config", str(other), *site.args("claude"))
    assert done.returncode == 0, done.stderr
    done = site.run("--config", "elsewhere.toml", *site.args("claude"))
    assert done.returncode == 1
    assert "--config: expected an absolute path" in done.stderr


@pytest.mark.parametrize(("language", "launch"), [("sh", "claude"), ("python", "antigravity")])
def test_the_wrappers_in_the_reference_start_their_harness(
    tmp_path: Path, runtime: Path, language: str, launch: str
) -> None:
    site = Installation(tmp_path, runtime)
    blocks = re.findall(
        rf"```{language}\n(.*?)```", (ROOT / "docs/launcher.md").read_text(), re.DOTALL
    )
    [text] = [block for block in blocks if "slimemold.launch" in block]
    link = tmp_path / "current"
    link.symlink_to(runtime)
    wrapper = site.file("wrapper", text.replace("/path/to/slimemold/current", str(link)))
    site.file("injected.json", json.dumps(site.injected))
    interpreter = {"sh": ("/bin/sh",), "python": (sys.executable, "-I")}[language]
    done = subprocess.run(
        (*interpreter, str(wrapper), *site.args(launch)[1:]),
        env=site.caller(),
        cwd=site.home,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["env"]["FIXTURE_FIXED"] == "every harness"


@pytest.mark.parametrize("marker", ["--fleet-core-prepare", "--fleet-core-injected"])
def test_a_wrapper_argument_cannot_select_another_stage(site: Installation, marker: str) -> None:
    harness, *rest = site.args("claude")
    done = site.run(harness, marker, *rest)
    assert done.returncode == 1
    assert "invalid model or effort" in done.stderr
    assert not site.was_injected
    assert "usage:" in site.run("unknown", *rest).stderr


def test_a_hold_that_cannot_be_logged_still_holds(site: Installation) -> None:
    site.file("decision", "paused")
    site.file("logs", "a file where the directory belongs")
    done = site.run(*site.args("claude"))
    assert done.returncode == 75
    assert "could not record the hold" in done.stderr


@pytest.mark.parametrize(
    ("hooks", "message"),
    [
        ({"a": "INGEST"}, "SessionStart hook for startup"),
        ({"b": "HOOK"}, "SessionStart hook for Hooklinesinker"),
        ({"a": "HOOK", "b": "INGEST"}, "after Hooklinesinker"),
    ],
)
def test_antigravity_needs_both_hooks_in_order(
    site: Installation, hooks: dict[str, str], message: str
) -> None:
    commands = {"INGEST": site.ingest, "HOOK": site.hook}
    site.hooks({name: commands[command] for name, command in hooks.items()})
    assert message in site.refused("antigravity")
    assert not site.was_injected


def test_a_disabled_hook_group_does_not_count(site: Installation) -> None:
    path = site.app / ".gemini/config/hooks.json"
    groups = json.loads(path.read_text())
    groups["b-startup"]["enabled"] = False
    path.write_text(json.dumps(groups))
    assert "SessionStart hook for startup" in site.refused("antigravity")


@pytest.mark.parametrize("linked", ["config", "antigravity-cli/settings.json"])
def test_antigravity_configuration_must_not_be_a_link(site: Installation, linked: str) -> None:
    path = site.app / ".gemini" / linked
    path.symlink_to(path.rename(site.home / "elsewhere"))
    assert "must stay in the Antigravity home" in site.refused("antigravity")


def test_a_nested_required_setting_must_have_the_same_type(site: Installation) -> None:
    required = "[antigravity.required_settings.nested]\non = true\n"
    site.write(site.toml() + required)
    name = "homes/antigravity/.gemini/antigravity-cli/settings.json"
    site.file(name, '{"sandbox": true, "nested": {"on": true}}')
    assert site.launch("antigravity").env["AGENT_HARNESS"] == "antigravity"
    site.file(name, '{"sandbox": true, "nested": {"on": 1}}')
    assert "without the required value: nested" in site.refused("antigravity")


def test_antigravity_needs_the_required_settings(site: Installation) -> None:
    site.file("homes/antigravity/.gemini/antigravity-cli/settings.json", '{"sandbox": 1}')
    assert "without the required value: sandbox" in site.refused("antigravity")


def test_antigravity_defaults_require_the_terminal_sandbox(site: Installation) -> None:
    site.write(site.toml(agy_defaults=True))
    assert "without the required value: enableTerminalSandbox" in site.refused("antigravity")


@pytest.mark.parametrize(
    ("table", "settings"),
    [
        ("{}", {}),
        ("{enableTerminalSandbox = true}", {"enableTerminalSandbox": True}),
        ("{other = 1}", {"other": 1}),
    ],
)
def test_antigravity_explicit_settings_replace_defaults(
    site: Installation, table: str, settings: dict[str, object]
) -> None:
    site.write(
        site.toml()
        .replace("sandbox = true", "")
        .replace("[antigravity.env]", f"permanent_settings = {table}\n[antigravity.env]")
    )
    _add_exit_hooks(site)
    prompt = site.file("prompts/lead-a.md", "Permanent role")
    done = site.run("antigravity", "model", "high", str(prompt))
    assert done.returncode == 0, done.stderr
    argv = json.loads(done.stdout)["argv"]
    assert json.loads(argv[argv.index("--settings") + 1]) == settings


def test_antigravity_explicit_env_overrides_defaults(site: Installation) -> None:
    site.write(
        site.toml().replace(
            'AGENT_HARNESS = "antigravity"',
            'AGENT_HARNESS = "custom"\nAGY_CLI_DISABLE_AUTO_UPDATE = "false"',
        )
    )
    env = site.launch("antigravity").env
    assert env["AGENT_HARNESS"] == "custom"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "false"


def test_antigravity_defaults_yield_to_global_and_passed_values(site: Installation) -> None:
    site.write(
        site.toml()
        .replace('AGENT_HARNESS = "antigravity"', "")
        .replace("[env]", '[env]\nAGENT_HARNESS = "global"')
        .replace('pass = ["FIXTURE_PASSED"]', 'pass = ["AGY_CLI_DISABLE_AUTO_UPDATE"]')
    )
    env = site.launch("antigravity", env={"AGY_CLI_DISABLE_AUTO_UPDATE": "false"}).env
    assert env["AGENT_HARNESS"] == "global"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "false"


def test_antigravity_configuration_must_not_hold_links(site: Installation) -> None:
    (site.app / ".gemini/config/linked").symlink_to(site.prompt)
    assert "must not hold links" in site.refused("antigravity")


def test_the_example_file_is_valid(tmp_path: Path) -> None:
    example = tmp_path / "launcher.toml"
    text = (ROOT / "docs/launcher.example.toml").read_text()
    example.write_text(text)
    file = read_launcher_file(example, tmp_path)
    assert file.harnesses.keys() == {"claude", "codex", "pi", "antigravity", "opencode"}
    assert file.harnesses["codex"].trusted_clone_roots == (tmp_path / "example/repos",)

    uncommented = re.sub(r"^# (?=\[|[a-zA-Z_-]+ = )", "", text, flags=re.MULTILINE)
    example.write_text(uncommented)
    with_sandbox = read_launcher_file(example, tmp_path)
    assert with_sandbox.spore_sandbox is not None
    assert with_sandbox.spore_sandbox.nono is not None
    assert with_sandbox.spore_sandbox.nono.codex_auth_dir == tmp_path / "example/codex-worker-auth"
    assert (
        with_sandbox.spore_sandbox.nono.antigravity_auth_dir
        == tmp_path / "example/antigravity-worker-auth"
    )
    assert with_sandbox.spore_sandbox.profiles == {
        "claude-small": NonoWorker(),
        "codex-small": NonoWorker(),
        "antigravity-small": NonoWorker(),
        "pi-small": NonoWorker(save_login=True, secrets=("EXAMPLE_GIT_TOKEN",)),
        "pi-other": (
            "/opt/example/bin/confine",
            "--workdir",
            "{workdir}",
            "--allow",
            "{session_dir}",
            "--",
        ),
    }


@pytest.mark.parametrize("damage", ["link", "hard link", "directory"])
def test_only_a_plain_file_is_read(tmp_path: Path, damage: str) -> None:
    target, path = tmp_path / "target", tmp_path / "launcher.toml"
    target.touch(mode=0o600)
    if damage == "link":
        path.symlink_to(target)
    elif damage == "hard link":
        path.hardlink_to(target)
    else:
        path.mkdir()
    with pytest.raises((OSError, ValueError), match=re.escape(str(path))):
        read_launcher_file(path, tmp_path)


HOME = {"claude": {"home": "/fixture"}}


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"claude": {"home": "relative"}}, "claude.home: expected an absolute path"),
        ({"claude": {}}, "claude.home: expected a non-empty"),
        ({"claude": {"home": "/fixture", "model": "x"}}, "unknown keys in claude: 'model'"),
        ({"pass": ["PRATFALL_RUN_LOG"]}, "PRATFALL_RUN_LOG is not configurable"),
        ({"env": {"PRATFALL_RUN_LOG": "~/runs"}}, "PRATFALL_RUN_LOG is not configurable"),
        (
            {"claude": {"home": "/fixture", "trusted_clone_roots": ["/repos"]}},
            "unknown keys in claude: 'trusted_clone_roots'",
        ),
        (
            {"pi": {"home": "/fixture", "trusted_clone_roots": ["/repos"]}},
            "unknown keys in pi: 'trusted_clone_roots'",
        ),
        (
            {"codex": {"home": "/fixture", "trusted_clone_roots": "/repos"}},
            "trusted_clone_roots: expected a list of strings",
        ),
        (
            {"codex": {"home": "/fixture", "trusted_clone_roots": [""]}},
            "trusted_clone_roots: expected a non-empty printable string",
        ),
        (
            {"codex": {"home": "/fixture", "trusted_clone_roots": [123]}},
            "trusted_clone_roots: expected a non-empty printable string",
        ),
        (
            {"codex": {"home": "/fixture", "trusted_clone_roots": ["relative/repos"]}},
            "codex.trusted_clone_roots: expected an absolute path",
        ),
        (
            {"codex": {"home": "/fixture", "trusted_clone_roots": ["/repos/../other"]}},
            "codex.trusted_clone_roots: path must not contain '..'",
        ),
        (
            {"codex": {"home": "/fixture", "trusted_clone_roots": ["~/../other"]}},
            "codex.trusted_clone_roots: path must not contain '..'",
        ),
        ({"pass": ["SSH_AUTH_SOCK"]}, "SSH_AUTH_SOCK is not configurable"),
        ({"env": {"SLIMEMOLD_LAUNCH_ID": "x"}}, "not configurable"),
        ({"env": {"PATH": "/fixture"}}, "PATH is not configurable"),
        ({"env": {"OPENCODE_CONFIG_CONTENT": "{}"}}, "OPENCODE_CONFIG_CONTENT is not configurable"),
        (
            {"opencode": {"home": "/f", "env": {"OPENCODE_CONFIG_CONTENT": "{}"}}},
            "OPENCODE_CONFIG_CONTENT is not configurable",
        ),
        (
            {"opencode": {"home": "/f", "env": {"OPENCODE_CONFIG_DIR": "/other"}}},
            "OPENCODE_CONFIG_DIR is not configurable",
        ),
        ({"pass": ["OPENCODE_CONFIG_CONTENT"]}, "OPENCODE_CONFIG_CONTENT is not configurable"),
        ({"env": {"NUMBER": 1}}, "env.NUMBER: expected a string"),
        ({"claude": {"home": "/f", "required_secrets": ["LC_KEY"]}}, "always passes"),
        ({"pass": "NAME"}, "pass: expected a list"),
        ({"pass": ["A-B"]}, "invalid variable name"),
        ({"path_first": ["/one:/two"]}, "one directory per entry"),
        ({"injector": {}}, "absolute program"),
        ({"injector": {"command": ["inject"]}}, "absolute program"),
        ({"injector": {"command": ["/inject"], "store": "/s"}}, "belong together"),
        ({"injector": {"command": ["/inject"], "forbidden_stores": ["/s"]}}, "need a store"),
        ({"injector": {"command": ["/i"], "forbid_caller_store": 1}}, "true or false"),
        ({"injector": []}, "injector: expected a table"),
        ({"antigravity": {"home": "/fixture", "required_settings": False}}, "required_settings"),
        (
            {"antigravity": {"home": "/fixture", "required_settings": {}}},
            "antigravity.fleet_root",
        ),
        (
            {"claude": {"home": "/f", "required_secrets": ["A"], "optional_secrets": ["A"]}},
            "both required and optional: A",
        ),
        (
            {"pass": ["A"], "claude": {"home": "/f", "required_secrets": ["A"]}},
            "more than one source: A",
        ),
        (
            {
                "claude": {"home": "/f", "required_secrets": ["A"]},
                "pi": {"home": "/f", "env": {"A": ""}},
            },
            "more than one source: A",
        ),
        (
            {"pass": ["A"], "injector": {"command": ["/i"], "env": {"A": "x"}}},
            "more than one source: A",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "profiles": {"p": ["/bin/box", "{session_dir}"]},
                }
            },
            "expected an absolute program and a {workdir} word",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "profiles": {"p": ["/bin/box", "{workdir}", "{session-dir}"]},
                }
            },
            "spore_sandbox.profiles.p: unknown placeholder: {session-dir}",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "profiles": {"p": ["/bin/box", "{workdir}", "{other}"]},
                }
            },
            "spore_sandbox.profiles.p: unknown placeholder: {other}",
        ),
        (
            {"spore_sandbox": {"root": "/checkouts", "profiles": {"p": "nono"}}},
            "spore_sandbox.profiles.p: nono needs a [spore_sandbox.nono] table",
        ),
        (
            {"spore_sandbox": {"root": "/checkouts", "profiles": {"p": {"sandbox": "other"}}}},
            "spore_sandbox.profiles.p: expected the sandbox",
        ),
        (
            {"spore_sandbox": {"root": "/checkouts", "profiles": {"p": {"save_login": True}}}},
            "spore_sandbox.profiles.p: expected the sandbox",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "profiles": {"p": {"sandbox": "nono", "keys": []}},
                }
            },
            "unknown keys in spore_sandbox.profiles.p: 'keys'",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "profiles": {"p": {"sandbox": "nono", "save_login": 1}},
                }
            },
            "spore_sandbox.profiles.p.save_login: expected true or false",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "nono": {"program": "/n"},
                    "profiles": {"p": {"sandbox": "nono", "secrets": "KEY"}},
                }
            },
            "spore_sandbox.profiles.p.secrets: expected a list of strings",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "nono": {"program": "/n"},
                    "profiles": {"p": {"sandbox": "nono", "secrets": ["KEY", "KYE"]}},
                },
                "pi": {"home": "~/pi", "optional_secrets": ["KEY"]},
            },
            "spore_sandbox.profiles.p.secrets: no harness lists these secrets: KYE",
        ),
        (
            {"spore_sandbox": {"root": "/checkouts", "nono": {}}},
            "spore_sandbox.nono.program: expected a non-empty",
        ),
        (
            {"spore_sandbox": {"root": "/checkouts", "nono": {"program": "nono"}}},
            "spore_sandbox.nono.program: expected an absolute path",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "nono": {"program": "/n", "write": ["cache"]},
                }
            },
            "spore_sandbox.nono.write: expected an absolute path",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "nono": {"program": "/n", "env": {"PATH": "/x"}},
                }
            },
            "spore_sandbox.nono.env: PATH is not configurable",
        ),
        (
            {"spore_sandbox": {"root": "/checkouts", "profiles": {"p": True}}},
            "spore_sandbox.profiles.p: expected the sandbox",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "nono": {"program": "/n", "write": "~/cache"},
                }
            },
            "spore_sandbox.nono.write: expected a list of strings",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "nono": {"program": "/n", "tools": ["cargo", "cargoo"]},
                }
            },
            "spore_sandbox.nono.tools: unknown: cargoo. Known: cargo, npm, pnpm, swift, mise, gh",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "nono": {"program": "/n", "env": {"TMUX_TMPDIR": "/x"}},
                }
            },
            "spore_sandbox.nono.env: set by Slime Mold: TMUX_TMPDIR",
        ),
        (
            {
                "spore_sandbox": {
                    "root": "/checkouts",
                    "nono": {"program": "/n", "env": {"A": "x"}},
                },
                "pass": ["A"],
            },
            "more than one source: A",
        ),
    ],
)
def test_a_wrong_entry_is_named(data: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_launcher_file({**HOME, **data}, Path("/account"), "digest")


def test_nono_worker_profiles_parse_with_their_shared_settings() -> None:
    parsed = parse_launcher_file(
        {
            **HOME,
            "pi": {"home": "~/pi", "optional_secrets": ["ONE", "TWO"]},
            "spore_sandbox": {
                "root": "/checkouts",
                "nono": {
                    "program": "/opt/example/bin/nono",
                    "tools": ["cargo", "browser", "cargo"],
                    "write": ["~/notes"],
                    "read_protected": ["~/.npmrc"],
                    "deny_read": ["~/keys"],
                    "codex_auth_dir": "~/worker-login",
                    "env": {"EXAMPLE": "~/one"},
                },
                "profiles": {
                    "short": "nono",
                    "saves": {"sandbox": "nono", "save_login": True},
                    "some": {"sandbox": "nono", "secrets": ["ONE"]},
                    "none": {"sandbox": "nono", "secrets": []},
                    "other": ["/bin/box", "{workdir}"],
                },
            },
        },
        Path("/account"),
        "digest",
    ).spore_sandbox
    assert parsed is not None
    assert parsed.nono == NonoSandbox(
        program=Path("/opt/example/bin/nono"),
        tools=("cargo", "browser"),
        write=(Path("/account/notes"),),
        read_protected=(Path("/account/.npmrc"),),
        deny_read=(Path("/account/keys"),),
        env={"EXAMPLE": "/account/one"},
        codex_auth_dir=Path("/account/worker-login"),
    )
    assert parsed.profiles == {
        "short": NonoWorker(),
        "saves": NonoWorker(save_login=True),
        "some": NonoWorker(secrets=("ONE",)),
        "none": NonoWorker(secrets=()),
        "other": ("/bin/box", "{workdir}"),
    }


def test_codex_trusted_clone_roots_parses_and_expands_home() -> None:
    parsed = parse_launcher_file(
        {
            "codex": {
                "home": "~/homes/codex",
                "trusted_clone_roots": ["~/repos", "/srv/clones", "~/repos"],
            }
        },
        Path("/account"),
        "digest",
    )
    assert parsed.harnesses["codex"].trusted_clone_roots == (
        Path("/account/repos"),
        Path("/srv/clones"),
    )
    default_parsed = parse_launcher_file(
        {"codex": {"home": "~/homes/codex"}}, Path("/account"), "digest"
    )
    assert default_parsed.harnesses["codex"].trusted_clone_roots == ()


@pytest.mark.parametrize("role", ["codex-server", "codex-ui"])
def test_codex_launch_syncs_trusted_clone_roots(site: Installation, role: str) -> None:
    repos = site.home / "repos"
    repo_a = repos / "alpha"
    (repo_a / ".git").mkdir(parents=True)
    site.write(
        site.toml().replace(
            '[codex]\nhome = "~/homes/codex"\n',
            '[codex]\nhome = "~/homes/codex"\ntrusted_clone_roots = ["~/repos"]\n',
        )
    )
    site.launch(role)
    config_path = site.home / "homes/codex/config.toml"
    assert config_path.is_file()
    text = config_path.read_text(encoding="utf-8")
    assert f'[projects."{repo_a.resolve()}"]\ntrust_level = "trusted"\n' in text


def test_codex_resume_launch_syncs_trusted_clone_roots(site: Installation) -> None:
    repos = site.home / "repos"
    repo_a = repos / "alpha"
    (repo_a / ".git").mkdir(parents=True)
    site.write(
        site.toml().replace(
            '[codex]\nhome = "~/homes/codex"\n',
            '[codex]\nhome = "~/homes/codex"\ntrusted_clone_roots = ["~/repos"]\n',
        )
    )
    done = site.run(
        "codex",
        "--side",
        "--model",
        "model",
        "--effort",
        "high",
        "--cd",
        str(repo_a),
        "--notice-file",
        str(site.prompt),
        "--",
        MESSAGE,
    )
    assert done.returncode == 0, done.stderr
    config_path = site.home / "homes/codex/config.toml"
    assert f'[projects."{repo_a.resolve()}"]\ntrust_level = "trusted"\n' in config_path.read_text(
        encoding="utf-8"
    )


def test_non_codex_launch_does_not_touch_codex_config(site: Installation) -> None:
    repos = site.home / "repos"
    (repos / "alpha" / ".git").mkdir(parents=True)
    site.write(
        site.toml().replace(
            '[codex]\nhome = "~/homes/codex"\n',
            '[codex]\nhome = "~/homes/codex"\ntrusted_clone_roots = ["~/repos"]\n',
        )
    )
    site.launch("claude")
    assert not (site.home / "homes/codex/config.toml").exists()
    assert not (site.home / "homes/codex/.codex-trust.lock").exists()


def test_opencode_env_allows_and_expands_opencode_db() -> None:
    parsed = parse_launcher_file(
        {
            "opencode": {
                "home": "~/homes/opencode",
                "env": {"OPENCODE_DB": "~/homes/opencode/opencode.db"},
            }
        },
        Path("/account"),
        "digest",
    )
    assert parsed.harnesses["opencode"].home == Path("/account/homes/opencode")
    assert parsed.harnesses["opencode"].env == {
        "OPENCODE_DB": "/account/homes/opencode/opencode.db"
    }


def test_sandbox_placeholders_accept_session_dir_and_non_placeholder_braces() -> None:
    parsed = parse_launcher_file(
        {
            **HOME,
            "spore_sandbox": {
                "root": "/checkouts",
                "profiles": {
                    "p": [
                        "/bin/box",
                        "--workdir",
                        "{workdir}",
                        "--allow",
                        "{session_dir}",
                        "--json",
                        '{"ok": true}',
                        "--rule",
                        '(regex #"^/dev/ttys[0-9]{1,3}$")',
                        "--",
                    ]
                },
            },
        },
        Path("/account"),
        "digest",
    )
    assert parsed.spore_sandbox is not None
    command = parsed.spore_sandbox.profiles["p"]
    assert isinstance(command, tuple)
    assert command[4] == "{session_dir}"


@pytest.mark.parametrize("role", LAUNCHES)
def test_sandbox_settings_leave_unselected_launches_unchanged(
    site: Installation, role: str
) -> None:
    baseline = site.launch(role, dispatched=True)
    site.write(
        site.toml(
            top="""
[spore_sandbox]
root = "~/worker-checkouts"
[spore_sandbox.profiles]
selected = ["/missing/sandbox", "{workdir}"]
[spore_sandbox.repositories]
example = "https://git.example.test/team/widgets.git"
"""
        )
    )
    current = site.launch(role, dispatched=True)
    if role == "antigravity":
        for result in (baseline, current):
            slot = Path(result.env.pop("SLIMEMOLD_ANTIGRAVITY_STARTUP"))
            assert slot.parent == site.app
            result.argv[-1] = result.argv[-1].split("\n", 1)[1]
    elif role in {"claude", "pi"}:
        for result in (baseline, current):
            launch_id = result.env.pop("SLIMEMOLD_LAUNCH_ID")
            assert result.env.pop("PRATFALL_RUN_LOG") == run_log(site, HANDLE, launch_id)
    elif role == "opencode":
        for result in (baseline, current):
            log = Path(result.env.pop("PRATFALL_RUN_LOG"))
            assert str(log) == run_log(site, HANDLE, log.name.split(".")[1])
    assert current == baseline


def _reference_exit_hooks(runtime: Path) -> dict[str, object]:
    reference = (Path(__file__).resolve().parents[2] / "docs/user/agent-programs.md").read_text(
        encoding="utf-8"
    )
    marker = '  ```json\n  "slimemold-exit": {'
    start = reference.index(marker) + len("  ```json\n")
    end = reference.index("\n  ```", start)
    block = (
        "{"
        + reference[start:end].replace(
            "/path/to/slimemold/current/bin/python", shlex.quote(str(runtime / "bin/python"))
        )
        + "}"
    )
    parsed: dict[str, dict[str, object]] = json.loads(block)
    return parsed["slimemold-exit"]


def _add_exit_hooks(site: Installation, *, skip: str | None = None) -> None:
    hooks_path = site.app / ".gemini/config/hooks.json"
    hooks = json.loads(hooks_path.read_text())
    group = _reference_exit_hooks(site.runtime)
    if skip is not None:
        group.pop(skip, None)
    hooks["90-exit"] = group
    hooks_path.write_text(json.dumps(hooks))


def _render_antigravity_hooks(
    site: Installation, expected: Path, *, runtime: Path | None = None
) -> None:
    exported = subprocess.run(
        [
            (runtime or site.current) / "bin/python",
            "-I",
            "-m",
            "slimemold",
            "integration",
            "export",
            "antigravity",
        ],
        env=site.caller(),
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    hooks = json.loads(exported.stdout)
    assert set(hooks) == {"zz-callboard-autojoin", "slimemold-exit"}
    assert hooks["slimemold-exit"] == _reference_exit_hooks(expected)
    startup = hooks["zz-callboard-autojoin"]["SessionStart"][0]
    assert shlex.split(startup["command"]) == [
        str(expected / "bin/python"),
        "-I",
        "-m",
        "slimemold.antigravity_hook",
    ]
    hooks["a-ingest"] = {"SessionStart": [{"type": "command", "command": site.ingest}]}
    site.file("homes/antigravity/.gemini/config/hooks.json", json.dumps(hooks))


def _configure_antigravity_defaults(site: Installation) -> None:
    site.write(site.toml(agy_defaults=True))
    site.file(
        "homes/antigravity/.gemini/antigravity-cli/settings.json",
        '{"enableTerminalSandbox": true}',
    )


def test_plain_venv_ignores_an_unrelated_current_link(site: Installation) -> None:
    plain = shutil.copytree(site.runtime, site.home / "1.0.0", symlinks=True)
    other = site.home / "2.0.0"
    (other / "bin").mkdir(parents=True)
    (other / "bin/slimemold").touch()
    site.current.unlink()
    site.current.symlink_to(other.name)
    _configure_antigravity_defaults(site)
    _render_antigravity_hooks(site, plain, runtime=plain)


@pytest.mark.parametrize(
    ("use_previous", "marker"), [(False, COMPLETE_MARKER), (True, ".custom-complete")]
)
def test_antigravity_export_survives_switching_managed_runtimes(
    site: Installation, use_previous: bool, marker: str
) -> None:
    paths = InstallPaths.from_prefix(site.home / "managed", complete_marker_name=marker)
    old, new = "1.0.0", "main-0123456789ab"
    for version in (old, new):
        prefix = shutil.copytree(site.runtime, paths.version_dir(version), symlinks=True)
        paths.complete_marker(version).touch()
        command = paths.command_path(version)
        command.write_text("#!/bin/sh\nexit 0\n")
        command.chmod(0o700)
        package = next(prefix.glob("lib/python*/site-packages/slimemold"))
        with (package / "adapters/antigravity/antigravity_hook.py").open("a") as source:
            source.write(f'\nPath(os.environ["HOME"], "startup-version").write_text({version!r})\n')
        with (package / "antigravity_exit_hook.py").open("a") as source:
            source.write(
                f'\nfrom pathlib import Path\nPath.home().joinpath("exit-version").write_text({version!r})\n'
            )
    options = SwitchOptions(actor="fixture")
    activate_version(paths, old, options)
    site.current = paths.current_link
    _configure_antigravity_defaults(site)
    _render_antigravity_hooks(site, site.current)
    activate_version(paths, new, options)
    _launch_permanent_antigravity(site, paths.version_dir(old) if use_previous else site.current)
    assert (site.app / "startup-version").read_text() == (old if use_previous else new)
    assert (site.app / "exit-version").read_text() == new


def test_launch_permanent_antigravity_passes_permanent_settings_and_records_session(
    site: Installation,
) -> None:
    _configure_antigravity_defaults(site)
    _render_antigravity_hooks(site, site.runtime)
    _launch_permanent_antigravity(site, site.current)


def _launch_permanent_antigravity(site: Installation, runtime: Path) -> None:
    prompt = site.home / "prompts/lead-a.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("Permanent lead role\n", encoding="utf-8")
    conversation = "37eb86ad-5d06-423f-9ffa-33fc26925d64"
    site.program("hooklinesinker", "import sys\nprint(open(sys.argv[0] + '.json').read())\n")
    site.program("bellhop", 'import json\nprint(json.dumps({"session": {"agent": "lead-a"}}))\n')
    reply = {
        "schema_version": 1,
        "status": "ok",
        "displaced": [],
        "participant": {"handle": "lead-a", "kind": "agent", "route": "lead-a"},
    }
    site.program(
        "callboard",
        f"import sys\nassert sys.argv[1:] == ['join', 'lead-a', '--json'], sys.argv[1:]\nprint({json.dumps(json.dumps(reply))})\n",
    )
    logs = site.app / f".gemini/antigravity-cli/brain/{conversation}/.system_generated/logs"
    site.program(
        "agy",
        f"""
import json, os, shlex, subprocess, sys
from datetime import UTC, datetime
from pathlib import Path
assert os.environ["AGENT_HARNESS"] == "antigravity"
assert os.environ["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
print(json.dumps({{"argv": sys.argv[1:], "log": os.environ["PRATFALL_RUN_LOG"]}}))
startup = json.loads(Path(os.environ["SLIMEMOLD_ANTIGRAVITY_STARTUP"]).read_text())
transcript = {str(logs / "transcript.jsonl")!r}
started = datetime.fromtimestamp(startup["process"]["started_at"], UTC)
root = {{
    "running": True, "protocol": 1, "agent": "antigravity", "event": "SessionStart",
    "remoteHost": None, "session": {{"id": {conversation!r}, "transcriptPath": transcript}},
    "process": {{"pid": os.getpid(), "startedAt": started.isoformat().replace("+00:00", "Z")}},
}}
Path({str(site.hls)!r} + ".json").write_text(
    json.dumps({{"protocol": 1, "problems": [], "sessions": [root]}})
)
event = {{
    "hookEventName": "SessionStart", "conversationId": {conversation!r},
    "rootConversationId": {conversation!r}, "lastUserInput": "",
    "transcriptPath": transcript,
}}
hooks = json.loads((Path.home() / ".gemini/config/hooks.json").read_text())
startup = hooks["zz-callboard-autojoin"]["SessionStart"][0]
assert startup["timeout"] == 15
hook = subprocess.run(shlex.split(startup["command"]), input=json.dumps(event),
                      text=True, capture_output=True, check=True)
print(hook.stdout, hook.stderr)
for name, entries in hooks["slimemold-exit"].items():
    handler = entries[0]["hooks"][0] if name == "PreToolUse" else entries[0]
    event["hookEventName"] = name
    done = subprocess.run(shlex.split(handler["command"]), input=json.dumps(event),
                          text=True, capture_output=True, check=True)
    assert done.stdout == done.stderr == ""
""",
    )
    done = site.run("antigravity", "gemini-example", "medium", str(prompt), runtime=runtime)
    assert done.returncode == 0, done.stderr
    lines = done.stdout.strip().splitlines()
    argv = json.loads(lines[0])["argv"]
    assert argv == [
        "--agent",
        "lead-a",
        "--model",
        "gemini-example",
        "--effort",
        "medium",
        "--settings",
        json.dumps({"enableTerminalSandbox": False}),
    ]
    [step] = json.loads(lines[1])["injectSteps"]
    note = step["systemMessage"]["systemMessage"]
    assert "Callboard handle lead-a joined." in note
    assert "dispatcher" not in note.lower()
    launches = list(
        (site.home / "state/slimemold/clock/launches").glob("lead-a.*.antigravity.*.json")
    )
    assert len(launches) == 1
    record = json.loads(launches[0].read_text())
    assert record["session_id"] == conversation
    assert record["child"] is None
    assert record["home"] == str(site.app)
    assert json.loads(lines[0])["log"] == run_log(site, "lead-a", record["launch_id"])


def test_launch_dispatched_antigravity_omits_permanent_settings(site: Installation) -> None:
    config = (
        site.config.read_text()
        + "\n[antigravity.permanent_settings]\nenableTerminalSandbox = false\n"
    )
    site.config.write_text(config)
    seen = site.launch("antigravity")
    assert "--settings" not in seen.argv
    assert "--agent" not in seen.argv


def test_antigravity_sandboxed_argv_and_app_home(site: Installation) -> None:
    private_home = site.home / "private-agy"
    private_home.mkdir(mode=0o700)
    checkout = site.home / "work/checkout"
    checkout.mkdir(parents=True, mode=0o700)
    dispatched = invocation(("model", "high", str(site.role), "--", MESSAGE))
    assert _select_app_home(site.home, site.app, private_home, dispatched=True) == private_home
    with pytest.raises(ValueError, match="only valid for a dispatched spore"):
        _select_app_home(site.home, site.app, private_home, dispatched=False)
    plain = _antigravity_argv(dispatched, "hello", None, sandboxed=False)
    assert "--no-server" not in plain and "--settings" not in plain
    boxed = _antigravity_argv(dispatched, "hello", None, sandboxed=True, sandbox_checkout=checkout)
    assert "--no-server" in boxed
    assert json.loads(boxed[boxed.index("--settings") + 1]) == {
        "enableTerminalSandbox": False,
        "trustedWorkspaces": [str(checkout)],
    }
    assert spore_checkout.antigravity_home_path(checkout) == checkout.with_name(
        f".{checkout.name}.antigravity"
    )


@pytest.mark.parametrize("missing", ["PreInvocation", "PreToolUse", "Stop"])
def test_permanent_antigravity_refuses_missing_exit_hook(site: Installation, missing: str) -> None:
    _add_exit_hooks(site, skip=missing)
    prompt = site.home / "prompts/lead-a.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("Permanent lead role\n", encoding="utf-8")
    done = site.run("antigravity", "gemini-example", "medium", str(prompt))
    assert done.returncode == 1
    assert f"missing Antigravity {missing} hook for slimemold.antigravity_exit_hook" in done.stderr


@pytest.mark.parametrize(
    "bad_pre_tool_use",
    [
        [{"type": "command", "command": "python -I -m slimemold.antigravity_exit_hook"}],
        [
            {
                "matcher": "run_command",
                "hooks": [
                    {"type": "command", "command": "python -I -m slimemold.antigravity_exit_hook"}
                ],
            }
        ],
    ],
    ids=["flat", "narrow-matcher"],
)
def test_permanent_antigravity_refuses_invalid_pre_tool_use_exit_hook(
    site: Installation, bad_pre_tool_use: list[dict[str, object]]
) -> None:
    _add_exit_hooks(site)
    hooks_path = site.app / ".gemini/config/hooks.json"
    hooks = json.loads(hooks_path.read_text())
    hooks["90-exit"]["PreToolUse"] = [
        json.loads(json.dumps(entry).replace("python -I", f"{site.current / 'bin/python'} -I"))
        for entry in bad_pre_tool_use
    ]
    hooks_path.write_text(json.dumps(hooks))
    prompt = site.home / "prompts/lead-a.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("Permanent lead role\n", encoding="utf-8")
    done = site.run("antigravity", "gemini-example", "medium", str(prompt))
    assert done.returncode == 1
    assert "missing Antigravity PreToolUse hook for slimemold.antigravity_exit_hook" in done.stderr
