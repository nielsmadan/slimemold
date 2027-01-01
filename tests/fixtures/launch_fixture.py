import compileall
import json
import os
import shutil
import subprocess
import sys
import venv
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import slimemold

SESSION = "fc0813c6-0581-4add-a42b-2841da123f04"
HANDLE = f"spore-{UUID(SESSION).hex}"
MESSAGE = '[Bellhop fixture] literal; $(false)\n"second" line'
SECRETS = {
    "FIXTURE_GIT_TOKEN": "synthetic-git-value",
    "FIXTURE_MODEL_TOKEN": "synthetic-model-value",
    "FIXTURE_SEARCH_KEY": "synthetic-search-value",
}

RECORD = """
import json, os, sys
env = {k: v for k, v in os.environ.items() if k != "__CF_USER_TEXT_ENCODING"}
print(json.dumps({"argv": [sys.executable, *sys.orig_argv[1:]], "env": env}))
sys.exit(0)
"""
POLICY = """

def installed_start_decision():
    home = Path(os.environ["HOME"])
    with (home / "checks").open("a") as calls:
        print(sys.prefix, file=calls)
    decision = home / "decision"
    which = decision.read_text() if decision.exists() else "allowed"
    return StartDecision(which, "fixture policy")


def service_home():
    return Path(os.environ["HOME"])
"""
INJECTOR = """
import json, os, runpy, sys
from pathlib import Path
home = Path(os.environ["HOME"])
(home / "injector.json").write_text(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ)}))
os.environ.update(json.loads((home / "injected.json").read_text()))
if (home / "during.py").exists():
    runpy.run_path(str(home / "during.py"))
args = json.loads((home / "args.json").read_text()) if (home / "args.json").exists() else sys.argv[1:]
os.execve(args[0], args, os.environ)
"""


def build_runtime(target: Path) -> Path:
    venv.create(target, symlinks=True, with_pip=False)
    site = next(target.glob("lib/python3.*/site-packages"))
    package = site / "slimemold"
    source = Path(slimemold.__file__).parent
    shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__"))
    metadata = site / "slimemold-0.0.0.dist-info/METADATA"
    metadata.parent.mkdir()
    metadata.write_text("Metadata-Version: 2.1\nName: slimemold\nVersion: 0.0.0\n")
    with (package / "config/service_policy.py").open("a") as policy:
        policy.write(POLICY)
    (package / "claude_host.py").write_text(RECORD)
    host = package / "codex_host.py"
    recorder = "\n".join(f"    {line}" for line in RECORD.strip().splitlines())
    host.write_text(f'if __name__ == "__main__":\n{recorder}\n{host.read_text()}')
    assert compileall.compile_dir(package, quiet=1)
    return target


@dataclass(frozen=True)
class Result:
    argv: list[str]
    env: dict[str, str]


class Installation:
    def __init__(self, base: Path, runtime: Path) -> None:
        self.home = base.resolve() / "account home"
        self.home.mkdir(mode=0o700)
        self.runtime = runtime.resolve()
        self.current = self.home / "current"
        self.current.symlink_to(self.runtime)
        self.bins = self.home / "bin"
        self.bins.mkdir()
        for name in ("claude", "codex", "pi", "agy", "callboard", "opencode"):
            self.program(name, RECORD)
        self.injector = self.program("inject", INJECTOR)
        self.hls = self.program("hooklinesinker", "")
        for name in ("claude", "codex", "pi/agent", "antigravity", "opencode"):
            (self.home / "homes" / name).mkdir(parents=True)
        self.store = self.file("store.enc", "")
        self.other_store = self.file("other.enc", "")
        self.injected = dict(SECRETS)
        self.prompt = self.file("tester.md", 'Layered "prompt"\nline two 🐈\n')
        self.role = self.file(f"spores/revision/{HANDLE}.md", "Worker role")
        self.relay = self.file("relay.json", "{}")
        self.socket_dir = self.home / "bellhop"
        self.socket_dir.mkdir()
        self.hook = f"{self.current}/bin/python -I -m slimemold.antigravity_hook"
        self.app = self.home / "homes/antigravity"
        self.app.chmod(0o700)
        self.file("homes/antigravity/.gemini/antigravity-cli/settings.json", '{"sandbox": true}')
        self.hooks({"b-startup": self.hook, "a-ingest": self.ingest})
        self.config = self.home / ".config/slimemold/launcher.toml"
        self.write(self.toml())

    @property
    def ingest(self) -> str:
        return f"{self.hls} ingest --agent antigravity --event SessionStart"

    def program(self, name: str, body: str) -> Path:
        path = self.file(f"bin/{name}", f"#!{sys.executable} -I\n{body}")
        path.chmod(0o700)
        return path

    def file(self, name: str, text: str) -> Path:
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o600)
        return path

    def hooks(self, commands: Mapping[str, str]) -> None:
        groups = {
            name: {"SessionStart": [{"type": "command", "command": command}]}
            for name, command in commands.items()
        }
        self.file("homes/antigravity/.gemini/config/hooks.json", json.dumps(groups))

    def write(self, text: str) -> None:
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.unlink(missing_ok=True)
        self.config.write_text(text)
        self.config.chmod(0o600)

    def toml(
        self, *, top: str = "", injector: str | None = None, agy_defaults: bool = False
    ) -> str:
        table = (
            f"""
[injector]
command = [{json.dumps(sys.executable)}, "-I", {json.dumps(str(self.injector))}]
store = "~/store.enc"
store_variable = "FIXTURE_STORE"
forbidden_stores = ["~/other.enc", "~/absent.enc"]
[injector.env]
FIXTURE_REQUIRE = "1"
"""
            if injector is None
            else injector
        )
        agy = (
            ""
            if agy_defaults
            else f"""
startup_hook = {json.dumps(self.hook)}
[antigravity.env]
AGENT_HARNESS = "antigravity"
[antigravity.required_settings]
sandbox = true
"""
        )
        return f"""
hold_log = "~/logs/holds.log"
path_first = ["~/bin"]
path_last = ["/usr/bin", "/bin"]
pass = ["FIXTURE_PASSED"]
{top}
[env]
FIXTURE_FIXED = "every harness"
FIXTURE_GITCONFIG = "~/gitconfig"
{table}
[claude]
home = "~/homes/claude"
required_secrets = ["FIXTURE_GIT_TOKEN", "FIXTURE_MODEL_TOKEN"]
optional_secrets = ["FIXTURE_SEARCH_KEY"]
[codex]
home = "~/homes/codex"
required_secrets = ["FIXTURE_GIT_TOKEN"]
[pi]
home = "~/homes/pi/agent"
required_secrets = ["FIXTURE_GIT_TOKEN"]
[pi.env]
FIXTURE_FIXED = "pi only"
[antigravity]
home = "~/homes/antigravity"
required_secrets = ["FIXTURE_GIT_TOKEN"]
fleet_root = "~/catalog"
hooklinesinker = {json.dumps(str(self.hls))}
{agy}
[opencode]
home = "~/homes/opencode"
required_secrets = ["FIXTURE_GIT_TOKEN"]
[opencode.env]
OPENCODE_DB = "~/homes/opencode/opencode.db"
"""

    @property
    def socket(self) -> str:
        return f"unix://{self.socket_dir}/codex-tester-0123abcd.sock"

    def args(self, launch: str, *, dispatched: bool = False) -> tuple[str, ...]:
        prompt = str(self.role if dispatched else self.prompt)
        tails = {
            "claude": (
                "--session-id",
                SESSION,
                "--mcp-config",
                str(self.relay),
                "--",
                MESSAGE,
            ),
            "codex-server": ("app-server", "--listen", self.socket),
            "codex-ui": ("--remote", self.socket, MESSAGE),
            "pi": ("--session-id", SESSION, MESSAGE),
            "antigravity": ("--", MESSAGE),
            "opencode": ("--", MESSAGE),
        }
        model = "provider/model" if launch in {"pi", "opencode"} else "model"
        role = str(self.role) if launch == "antigravity" else prompt
        return (launch.partition("-")[0], model, "high", role, *tails[launch])

    def caller(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": f".:/fixture/caller::{self.home}/bin",
            "USER": "fixture",
            "BELLHOP_RUNTIME_DIR": str(self.socket_dir),
            "XDG_STATE_HOME": str(self.home / "state"),
            "TMUX": "/fixture/tmux 'with space',1,0",
            "TMUX_PANE": "%7",
            "LC_ALL": "C.UTF-8",
            "FIXTURE_PASSED": "named under pass",
            "SSH_AUTH_SOCK": "/fixture/agent.sock",
            "FIXTURE_UNNAMED": "must not pass",
            "FIXTURE_STORE": str(self.other_store),
            "FIXTURE_GIT_TOKEN": "synthetic-caller-value",
        }

    def run(
        self, *args: str, env: Mapping[str, str] | None = None, runtime: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.file("injected.json", json.dumps(self.injected))
        command = (
            str((runtime or self.current) / "bin/python"),
            "-I",
            "-m",
            "slimemold.launch",
            *args,
        )
        return subprocess.run(
            command,
            env={**self.caller(), **(env or {})},
            cwd=self.home,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def launch(
        self, launch: str, *, dispatched: bool = False, env: Mapping[str, str] | None = None
    ) -> Result:
        identity = (
            {}
            if launch == "antigravity"
            else dict.fromkeys(("SLIMEMOLD_LAUNCH_ID", "SLIMEMOLD_LAUNCH_AGENT"), "inherited")
        )
        done = self.run(*self.args(launch, dispatched=dispatched), env={**identity, **(env or {})})
        assert done.returncode == 0, done.stderr
        return Result(**json.loads(done.stdout))

    def refused(self, launch: str = "claude", *, env: Mapping[str, str] | None = None) -> str:
        done = self.run(*self.args(launch), env=env)
        assert done.returncode == 1, (done.returncode, done.stdout, done.stderr)
        assert done.stdout == ""
        return done.stderr

    @property
    def injector_call(self) -> Result:
        return Result(**json.loads((self.home / "injector.json").read_text()))

    @property
    def was_injected(self) -> bool:
        return os.path.lexists(self.home / "injector.json")

    def holds(self) -> list[dict[str, object]]:
        log = self.home / "logs/holds.log"
        return [json.loads(line) for line in log.read_text().splitlines()]
