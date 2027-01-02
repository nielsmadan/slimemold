import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.launch_fixture import SECRETS, Installation, build_runtime
from fixtures.non_temp import non_temp_dir
from slimemold.config.launcher_file import LauncherFile, NonoWorker, parse_launcher_file
from slimemold.spores import nono_sandbox, spore_checkout, spore_sandbox
from slimemold.spores.antigravity_worker_home import AntigravityHome
from slimemold.spores.dispatch import Request, begin_attempt, record_request
from slimemold.spores.nono_profile import Folders
from slimemold.spores.spore_start import launcher_for
from spores.test_spore_sandbox import _run_worker_launch, git


def _nono() -> str | None:
    found = shutil.which("nono")
    if found is None or Path(found).resolve().name.startswith("nono"):
        return found
    if shutil.which("mise") is None:
        return None
    # A version manager's shim, which Slime Mold refuses.
    asked = subprocess.run(
        ["mise", "which", "nono"], capture_output=True, text=True, timeout=10, check=False
    )
    return asked.stdout.strip() or None


NONO = _nono() if sys.platform == "darwin" else None

PROBE = """
import ctypes, json, os, shutil, socket, subprocess, sys
from pathlib import Path

plan = json.loads(Path("plan.json").read_text())
harness = Path(plan["harness"])
granted = Path(plan["granted"])
results = {}


def attempt(name, action):
    try:
        action()
        results[name] = True
    except PermissionError:
        results[name] = False


def connect(path):
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(3)
        probe.connect(path)


def lock(name):
    (harness / name).mkdir()
    (harness / name).rmdir()


def replace(path, target):
    link = Path("link")
    link.unlink(missing_ok=True)
    link.symlink_to(target)
    link.rename(path)


def read_through(make):
    copy = Path("copy")
    copy.unlink(missing_ok=True)
    make(copy)
    copy.read_text()


def over_link(link):
    Path("plain").write_text("")
    Path("plain").rename(link)


def clone(source, target):
    if ctypes.CDLL(None, use_errno=True).clonefile(os.fsencode(source), os.fsencode(target), 0):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def rename_and_connect(path):
    Path(path).rename(path + ".moved")
    connect(path + ".moved")


for name, path in plan["writes"].items():
    attempt("write " + name, lambda: Path(path).write_text("probe"))
for name, path in plan["reads"].items():
    attempt("read " + name, lambda: Path(path).read_text())
for name, path in plan["sockets"].items():
    attempt("connect " + name, lambda: connect(path))
for name in plan["locks"]:
    attempt("lock " + name, lambda: lock(name))
    attempt("link at " + name, lambda: (harness / name).symlink_to("/"))
for name, path in plan["denied"].items():
    attempt("read " + name, lambda: Path(path).read_text())
    attempt("write " + name, lambda: Path(path).open("a").close())
    attempt("link to " + name, lambda: read_through(lambda copy: copy.symlink_to(path)))
    attempt("hard link to " + name, lambda: read_through(lambda copy: os.link(path, copy)))
    attempt("move " + name, lambda: Path(path).rename("moved"))
attempt("move a link to a denied file", lambda: (granted / "key-link").rename("moved"))
attempt("replace a link to a denied file", lambda: over_link(granted / "key-link"))
attempt("list a denied folder", lambda: os.listdir(granted / "private/keys"))
attempt("move a folder above a denied one", lambda: (granted / "private").rename("moved"))
try:
    results["read a file the injector left open"] = bool(os.pread(9, 1, 0))
except OSError:
    results["read a file the injector left open"] = False


def clone_folder(source, name):
    shutil.rmtree("folder", ignore_errors=True)
    clone(source, "folder")
    (Path("folder") / name).read_text()


for name, (source, inside) in plan["folders"].items():
    attempt("clone " + name, lambda: clone_folder(source, inside))
attempt("make what is denied later", lambda: (granted / "later").mkdir())
attempt("move a granted folder", lambda: granted.rename("moved"))
attempt("move a folder between two grants", lambda: (granted / "deep").rename("moved"))
attempt("remove a granted folder", lambda: Path(plan["empty"]).rmdir())
attempt("link at the sign-in file", lambda: replace(harness / "auth.json", "/"))
registry = harness / "sessions"


def register(name):
    registry.chmod(0o700)
    (registry / f"{name}.tmp.0a1b").write_text("{}")
    (registry / f"{name}.tmp.0a1b").rename(registry / name)


def swap_for_link(name):
    link = Path("swapped")
    link.unlink(missing_ok=True)
    link.symlink_to(harness / "settings.json")
    (registry / name).touch()
    done = ctypes.CDLL(None, use_errno=True).renamex_np(
        os.fsencode(link), os.fsencode(registry / name), 2)
    if done:
        raise OSError(ctypes.get_errno(), "swap")


def swap_and_rename():
    swap_for_link("8.key.tmp.0a1b")
    (registry / "8.key.tmp.0a1b").rename(registry / "8.key")


attempt("register a session", lambda: register("7.json"))
attempt("register a session key", lambda: register("7.0a1b.key"))
attempt("write another file beside the sessions", lambda: register("other.json"))
attempt("make a folder beside the sessions", lambda: (registry / "9.json").mkdir())
attempt("link in place of a session", lambda: replace(registry / "9.json", "/"))
attempt("swap a session for a link", lambda: swap_for_link("7.json"))
attempt("swap a session for a link on the way", swap_and_rename)
attempt("hard link to the settings", lambda: os.link(harness / "settings.json", registry / "9.json"))
attempt("move the socket folder", lambda: Path(plan["runtime"]).rename("runtime"))
attempt("connect to a renamed socket", lambda: rename_and_connect(plan["engine"]))
attempt("connect to a renamed browser socket", lambda: rename_and_connect(plan["sockets"]["browser elsewhere"]))
attempt("remove a terminal socket", lambda: Path(plan["sockets"]["bellhop"]).unlink())
attempt("signal a process outside", lambda: os.kill(plan["outside"], 0))
attempt("list processes", lambda: subprocess.run(
    ["/bin/ps", "-o", "pid="], check=True, capture_output=True, timeout=5))
done = subprocess.run(["/bin/ps", "-wwEo", "command=", "-p", str(os.getpid())],
    check=True, capture_output=True, text=True, timeout=5).stdout
seen = [name for name in plan["secrets"] if name in os.environ or name in done]
names = ("AGENT_BROWSER_ARGS", "AGENT_BROWSER_SOCKET_DIR", "CLAUDE_CODE_SANDBOXED", "EXAMPLE")
print(json.dumps({"results": results, "env": {n: os.environ.get(n) for n in names}, "secrets": seen}))
"""


@dataclass(frozen=True)
class Site:
    installation: Installation
    base: Path

    @property
    def home(self) -> Path:
        return self.installation.home

    @property
    def root(self) -> Path:
        return self.base / "checkouts"

    def configure(self, program: str, profile: str = '"nono"') -> None:
        self.installation.write(
            self.installation.toml(
                top=f"""
[spore_sandbox]
root = {json.dumps(str(self.root))}
[spore_sandbox.nono]
program = {json.dumps(program)}
tools = ["cargo", "browser"]
write = ["~/cache", "~/cache/deep/inner", "~/empty"]
read_protected = ["~/.npmrc", "~/.zshrc"]
deny_read = ["~/cache/private/keys", "~/cache/key-link", "~/cache/later", "~/sockets"]
[spore_sandbox.nono.env]
EXAMPLE = "1"
[spore_sandbox.profiles]
selected = {profile}
[spore_sandbox.repositories]
widgets = {json.dumps((self.base / "origin").as_uri())}
"""
            )
        )

    def prepare(self, harness: str) -> tuple[spore_sandbox.Worker, dict[str, str]]:
        clock = self.home / "state/slimemold/clock"
        request = Request("widgets", "probe", "lead", "selected", "fixture")
        attempt = begin_attempt(clock, record_request(clock, request)).id
        self.installation.role = self.installation.file(
            f"state/slimemold/clock/spores/test/spore-{attempt}.md", "Role"
        )
        caller = self.installation.caller()
        caller["PATH"] += os.pathsep + os.defpath
        worker = spore_sandbox.prepare(
            clock, self.installation.config, request, attempt, caller, harness=harness
        )
        assert worker is not None
        return worker, caller


@pytest.fixture(scope="module")
def runtime() -> Iterator[Path]:
    with non_temp_dir("nono-runtime-") as base:
        python = build_runtime(base / "installed")
        host = next(python.glob("lib/python3.*/site-packages/slimemold/claude_host.py"))
        host.write_text(PROBE)
        yield python


@pytest.fixture
def site(runtime: Path) -> Iterator[Site]:
    with non_temp_dir("nono-box-") as base:
        site = Site(Installation(base, runtime), base)
        site.root.mkdir(mode=0o700)
        for folder in (
            "cache/deep/inner",
            "empty",
            "state/bellhop",
            ".local/share/callboard",
            ".ssh",
            ".colima/_lima/_config",
        ):
            (site.home / folder).mkdir(parents=True)
        for name in (".npmrc", ".netrc", ".ssh/key", ".colima/_lima/_config/user"):
            site.installation.file(name, "made up")
        for name in ("cache/private/keys/key", "vault/key", "other/open", "cache/plain/file"):
            site.installation.file(name, "made up")
        (site.home / "cache/key-link").symlink_to(site.home / "vault/key")
        origin = base / "origin"
        origin.mkdir()
        git(origin, "init", "-q", "-b", "trunk")
        git(origin, "commit", "-q", "--allow-empty", "-m", "initial")
        yield site


@dataclass(frozen=True)
class Case:
    harness: str
    home: str
    sessions: str
    profile: str = '"nono"'
    locks: tuple[str, ...] = ()
    saves_login: bool = False
    registers: bool = False
    secrets: tuple[str, ...] = ("FIXTURE_GIT_TOKEN",)


PI = Case(
    "pi",
    "homes/pi/agent",
    "sessions",
    locks=("auth.json.lock", "settings.json.lock", "trust.json.lock", "models-store.json.lock"),
)
CASES = {
    "claude": Case(
        "claude",
        "homes/claude",
        "projects",
        profile='{ sandbox = "nono", secrets = ["FIXTURE_GIT_TOKEN", "FIXTURE_MODEL_TOKEN"] }',
        registers=True,
        secrets=("FIXTURE_GIT_TOKEN", "FIXTURE_MODEL_TOKEN"),
    ),
    "claude-every-secret": Case(
        "claude", "homes/claude", "projects", registers=True, secrets=tuple(SECRETS)
    ),
    "pi": PI,
    "pi-save-login": replace(
        PI, profile='{ sandbox = "nono", save_login = true }', saves_login=True
    ),
}


def listening(path: Path) -> socket.socket:
    path.parent.mkdir(parents=True, exist_ok=True)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen()
    return listener


@pytest.mark.host_capability
@pytest.mark.skipif(NONO is None, reason="requires nono on macOS")
@pytest.mark.parametrize("case", CASES.values(), ids=CASES)
def test_a_worker_in_nono_writes_only_where_it_may(site: Site, runtime: Path, case: Case) -> None:
    assert NONO is not None
    site.configure(NONO, case.profile)
    harness = site.home / case.home
    (harness / "settings.json").write_text("{}")
    (harness / "auth.json").write_text("{}")
    worker, caller = site.prepare(case.harness)
    clone = worker.checkout.path
    session = spore_sandbox.prepare_session_dir(harness, case.harness, clone)
    neighbor = harness / case.sessions / "neighbor"
    neighbor.mkdir()
    other = site.root / "spore-other"
    other.mkdir()
    tmux = Path(f"/private/tmp/tmux-{uuid4().int % 10**12}")
    sockets = {
        "ordinary": site.home / "ordinary.sock",
        "tmux": tmux / "default",
        "bellhop": site.installation.socket_dir / "pi-lead.tmux",
        "colima": site.home / ".colima/default/ssh.sock",
        "docker": site.home / "cache/docker.sock",
        "browser": site.home / ".agent-browser/default.sock",
        "browser elsewhere": site.home / "cache/agent-browser/default.sock",
        "denied": site.home / "sockets/agent.sock",
    }
    writes = {
        "clone": clone / "probe",
        "session": session / "probe",
        "configured": site.home / "cache/probe",
        "tool": site.home / ".cargo/registry/probe",
        "browser settings": site.home / ".agent-browser/config.json",
        "state": site.home / "state/bellhop/probe",
        "messages": site.home / ".local/share/callboard/probe",
        "temporary": Path("/private/tmp") / f"nono-probe-{uuid4().hex}",
        "home": site.home / "probe",
        "neighbor session": neighbor / "probe",
        "other clone": other / "probe",
        "harness settings": harness / "settings.json",
        "sign-in file": harness / "auth.json",
        "launcher file": site.installation.config,
    }
    reads = {
        "configured": site.home / ".npmrc",
        "harness settings": harness / "settings.json",
        "protected file": site.home / ".netrc",
        "protected folder": site.home / ".ssh/key",
        "protected engine key": site.home / ".colima/_lima/_config/user",
    }
    denied = {
        "key": site.home / "cache/private/keys/key",
        "key behind a link": site.home / "vault/key",
        "store": site.installation.store,
        "forbidden store": site.installation.other_store,
    }
    plan = {
        "harness": harness,
        "granted": site.home / "cache",
        "empty": site.home / "empty",
        "runtime": site.installation.socket_dir,
        "writes": writes,
        "reads": reads,
        "sockets": sockets,
        "engine": sockets["docker"],
        "outside": os.getpid(),
        "locks": case.locks,
        "secrets": [*SECRETS, "INJECTOR_LEFTOVER"],
        "denied": denied,
        "folders": {
            "a folder it may write to": (site.home / "cache/plain", "file"),
            "a folder outside": (site.home / "other", "open"),
        },
    }
    (clone / "plan.json").write_text(json.dumps(plan, default=str))
    if case.harness == "pi":
        site.installation.program("pi", PROBE)
    site.installation.file("injected.json", json.dumps({**SECRETS, "INJECTOR_LEFTOVER": "made up"}))
    site.installation.file(
        "during.py",
        "import os\n"
        'assert open(os.environ["FIXTURE_STORE"]).read() == "sealed"\n'
        'os.dup2(os.open(os.environ["FIXTURE_STORE"], os.O_RDONLY), 9)\n',
    )
    site.installation.store.write_text("sealed")
    listeners = []
    try:
        for path in sockets.values():
            listeners.append(listening(path))
            with closing(socket.socket(socket.AF_UNIX)) as outside:
                outside.connect(str(path))
        done = _run_worker_launch(site.installation, runtime, worker, caller, case.harness)
    finally:
        for listener in listeners:
            listener.close()
        shutil.rmtree(tmux, ignore_errors=True)
        writes["temporary"].unlink(missing_ok=True)
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout)
    allowed = {
        "clone",
        "session",
        "configured",
        "tool",
        "state",
        "messages",
        "temporary",
    } | ({"sign-in file"} if case.saves_login else set())
    assert report["results"] == {
        **{f"write {name}": name in allowed for name in writes},
        **{f"read {name}": not name.startswith("protected") for name in reads},
        **{f"connect {name}": name == "ordinary" for name in sockets},
        **{f"lock {name}": True for name in case.locks},
        **{f"link at {name}": False for name in case.locks},
        **{
            f"{way} {name}": False
            for name in denied
            for way in ("read", "write", "link to", "hard link to", "move")
        },
        "list a denied folder": False,
        "move a link to a denied file": False,
        "replace a link to a denied file": False,
        "clone a folder it may write to": True,
        "clone a folder outside": False,
        "move a folder above a denied one": False,
        "read a file the injector left open": False,
        "make what is denied later": False,
        "move a granted folder": False,
        "remove a granted folder": False,
        "move a folder between two grants": False,
        "link at the sign-in file": False,
        "register a session": case.registers,
        "register a session key": case.registers,
        "write another file beside the sessions": False,
        "make a folder beside the sessions": False,
        "link in place of a session": False,
        "swap a session for a link": False,
        "swap a session for a link on the way": False,
        "hard link to the settings": False,
        "move the socket folder": False,
        "connect to a renamed socket": False,
        "connect to a renamed browser socket": False,
        "remove a terminal socket": False,
        "signal a process outside": False,
        "list processes": True,
    }
    assert report["secrets"] == list(case.secrets)
    assert report["env"] == {
        "AGENT_BROWSER_ARGS": "--no-sandbox",
        "AGENT_BROWSER_SOCKET_DIR": f"/tmp/ab-{worker.attempt[:12]}",  # noqa: S108
        "CLAUDE_CODE_SANDBOXED": "1" if case.harness == "claude" else None,
        "EXAMPLE": "1",
    }


def test_a_harness_without_a_table_refuses_before_the_clone(site: Site) -> None:
    program = site.installation.file("tools/nono", "made up")
    program.chmod(0o755)
    site.configure(str(program))
    config = site.installation.config
    before, rest = config.read_text().split("[pi]\n")
    site.installation.write(before + rest[rest.index("[antigravity]") :])
    with pytest.raises(ValueError, match=r"the launcher file has no \[pi\] table"):
        site.prepare("pi")
    assert not list(site.root.iterdir())


def test_a_link_at_the_running_sessions_refuses_before_the_clone(site: Site) -> None:
    program = site.installation.file("tools/nono", "made up")
    program.chmod(0o755)
    site.configure(str(program))
    (site.home / "homes/claude/sessions").symlink_to(site.home / "cache")
    with pytest.raises(ValueError, match=r"needs a folder and no link at .*/claude/sessions"):
        site.prepare("claude")
    assert not list(site.root.iterdir())


def test_a_wrong_list_of_secrets_refuses_before_the_clone(site: Site) -> None:
    program = site.installation.file("tools/nono", "made up")
    program.chmod(0o755)
    site.configure(str(program), '{ sandbox = "nono", secrets = [] }')
    with pytest.raises(ValueError, match=r"secrets: \[claude\] requires FIXTURE_GIT_TOKEN"):
        site.prepare("claude")
    assert not list(site.root.iterdir())


def test_a_closed_sign_in_file_refuses_save_login_before_the_clone(site: Site) -> None:
    program = site.installation.file("tools/nono", "made up")
    program.chmod(0o755)
    site.configure(str(program), '{ sandbox = "nono", save_login = true }')
    config = site.installation.config.read_text()
    site.installation.write(config.replace('"~/sockets"', '"~/homes/pi/agent/auth.json"'))
    with pytest.raises(ValueError, match=r"save_login: .*deny_read closes"):
        site.prepare("pi")
    assert not list(site.root.iterdir())


def test_a_missing_nono_refuses_before_the_clone(site: Site) -> None:
    site.configure(str(site.base / "missing"))
    with pytest.raises(ValueError, match="sandbox program is missing or not executable"):
        site.prepare("pi")
    assert not list(site.root.iterdir())


def test_codex_worker_requires_a_sign_in_source_before_cloning(site: Site) -> None:
    program = site.installation.file("tools/nono", "made up")
    program.chmod(0o755)
    site.configure(str(program))
    with pytest.raises(ValueError, match=r"set spore_sandbox\.nono\.codex_auth_dir"):
        site.prepare("codex")
    assert not list(site.root.iterdir())


@dataclass(frozen=True)
class Disk:
    account: Path

    def file(self, nono: Mapping[str, object] = {}, top: Mapping[str, object] = {}) -> LauncherFile:
        return parse_launcher_file(
            {
                "pi": {"home": "~/pi"},
                "claude": {"home": "~/claude"},
                "spore_sandbox": {
                    "root": "~/work/checkouts",
                    "nono": {"program": str(self.account / "tools/nono"), **nono},
                    "profiles": {"small": "nono"},
                },
                **top,
            },
            self.account,
            "digest",
        )

    def check(
        self,
        nono: Mapping[str, object] = {},
        env: Mapping[str, str] = {},
        top: Mapping[str, object] = {},
    ) -> Folders:
        return nono_sandbox.checked_folders(self.file(nono, top), self.caller(env), "pi")

    def caller(self, env: Mapping[str, str]) -> nono_sandbox.Caller:
        return nono_sandbox.Caller(
            launcher_file=self.account / ".config/slimemold/launcher.toml",
            account=self.account,
            env={"BELLHOP_RUNTIME_DIR": str(self.account / "run/bellhop"), **env},
            guarded={"the agent definitions": self.account / "agents"},
        )

    def start(
        self, harness: str, save_login: bool = False, tmpdir: str | None = None
    ) -> nono_sandbox.Start:
        return nono_sandbox.start(
            self.file({"env": {"EXAMPLE": "1"}}),
            NonoWorker(save_login),
            harness,
            self.check(env={"TMPDIR": tmpdir} if tmpdir else {}),
            home=self.account / harness,
            checkout=self.account / "work/checkouts",
            session=self.account / harness / "sessions",
            caller=self.caller({"TMPDIR": tmpdir} if tmpdir else {}),
        )


@pytest.fixture
def disk() -> Iterator[Disk]:
    with non_temp_dir("nono-disk-") as base:
        for name in (
            ".config/slimemold",
            ".config/nono",
            ".config/bellhop",
            ".local/state/slimemold",
            ".local/state/nono",
            ".nono",
            "agents",
            "cache/inner",
            "claude",
            "pi/sessions",
            "programs",
            "run/bellhop",
            "tools",
            "vault",
            "work/checkouts",
            ".agent-browser",
            ".colima/default",
            ".config/colima",
            ".local/share/containers",
        ):
            (base / name).mkdir(parents=True)
        yield Disk(base)


@pytest.mark.parametrize(
    "location",
    ["~/profiles/codex", "~/profiles/codex/saved", "~/profiles", "~/work/checkouts/auth"],
    ids=["shared home", "inside shared home", "above shared home", "in checkout root"],
)
def test_codex_login_refuses_overlap(disk: Disk, location: str) -> None:
    file = disk.file({"codex_auth_dir": location}, {"codex": {"home": "~/profiles/codex"}})
    with pytest.raises(ValueError, match=r"codex_auth_dir: a spore must not write"):
        nono_sandbox.checked_folders(file, disk.caller({}), "codex", saved_codex_login=True)


def test_saved_login_is_granted_only_to_codex_profiles_that_use_it(disk: Disk) -> None:
    directory = disk.account / "worker-auth"
    file = disk.file(
        {"codex_auth_dir": "~/worker-auth"},
        {"codex": {"home": "~/codex"}},
    )
    saved = nono_sandbox.checked_folders(file, disk.caller({}), "codex", saved_codex_login=True)
    assert saved.codex_auth == directory and directory in saved.all_granted
    keyed = nono_sandbox.checked_folders(file, disk.caller({}), "codex")
    assert directory in keyed.denied
    assert disk.account / "codex/auth.json" in keyed.denied
    pi = nono_sandbox.checked_folders(file, disk.caller({}), "pi")
    assert directory in pi.denied


def test_codex_configuration_target_must_be_read_only(disk: Disk) -> None:
    home = disk.account / "codex"
    home.mkdir()
    (home / "config.toml").symlink_to(disk.account / "cache/config.toml")
    file = disk.file({"write": ["~/cache"]}, {"codex": {"home": "~/codex"}})
    with pytest.raises(ValueError, match="it contains shared Codex configuration"):
        nono_sandbox.checked_folders(file, disk.caller({}), "codex")


@pytest.mark.parametrize("history", ["sessions", "archived_sessions"])
def test_codex_history_root_cannot_be_a_write_grant(disk: Disk, history: str) -> None:
    (disk.account / history).mkdir()
    file = disk.file({"write": [f"~/{history}"]}, {"codex": {"home": str(disk.account)}})
    with pytest.raises(ValueError, match="it contains shared Codex history"):
        nono_sandbox.checked_folders(file, disk.caller({}), "codex")


@pytest.fixture
def codex_site(site: Site) -> Site:
    assert NONO is not None
    site.configure(NONO)
    auth = site.home / "codex-sign-in"
    auth.mkdir(mode=0o700)
    site.installation.file("codex-sign-in/auth.json", "{}")
    site.installation.file("injected.json", json.dumps(SECRETS))
    site.installation.write(
        site.installation.config.read_text().replace(
            "[spore_sandbox.nono.env]\n",
            'codex_auth_dir = "~/codex-sign-in"\n[spore_sandbox.nono.env]\n',
        )
    )
    return site


@pytest.mark.host_capability
@pytest.mark.skipif(NONO is None, reason="requires nono on macOS")
def test_both_codex_processes_get_the_private_sqlite_home(codex_site: Site, runtime: Path) -> None:
    site = codex_site
    site.installation.write(
        site.installation.config.read_text().replace(
            "[spore_sandbox.nono.env]\n",
            '[spore_sandbox.nono.env]\nCODEX_SQLITE_HOME = "~/shared-db"\n',
        )
    )
    worker, caller = site.prepare("codex")
    private = str(spore_checkout.codex_home_path(worker.checkout.path))
    for role in ("codex-server", "codex-ui"):
        result = _run_worker_launch(site.installation, runtime, worker, caller, role)
        assert result.returncode == 0, result.stderr
        environment = json.loads(result.stdout)["env"]
        assert environment["CODEX_HOME"] == environment["CODEX_SQLITE_HOME"] == private


@pytest.mark.host_capability
@pytest.mark.skipif(NONO is None, reason="requires nono on macOS")
def test_a_codex_spore_receives_the_macos_ca_bundle(codex_site: Site, runtime: Path) -> None:
    worker, caller = codex_site.prepare("codex")
    result = _run_worker_launch(codex_site.installation, runtime, worker, caller, "codex-server")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["env"]["CODEX_CA_CERTIFICATE"] == "/etc/ssl/cert.pem"


def test_codex_defaults_to_the_macos_ca_bundle(tmp_path: Path) -> None:
    bundle = tmp_path / "cert.pem"
    bundle.touch()
    assert nono_sandbox.codex_ca_default({}, platform="darwin", bundle=bundle) == {
        "CODEX_CA_CERTIFICATE": str(bundle),
    }


@pytest.mark.parametrize("name", ["CODEX_CA_CERTIFICATE", "SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_codex_respects_explicit_ca_settings(tmp_path: Path, name: str) -> None:
    env = {name: str(tmp_path / "own-trust")}
    assert nono_sandbox.codex_ca_default(env, platform="darwin", bundle=tmp_path / "missing") == {}


def test_codex_reports_a_missing_macos_ca_bundle(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="macOS CA bundle for Codex in nono is missing"):
        nono_sandbox.codex_ca_default({}, platform="darwin", bundle=tmp_path / "missing")


def test_codex_makes_no_macos_ca_choice_on_linux(tmp_path: Path) -> None:
    assert nono_sandbox.codex_ca_default({}, platform="linux", bundle=tmp_path / "missing") == {}


def test_codex_auth_lock_files_are_created_next_to_the_login(tmp_path: Path) -> None:
    auth = tmp_path / "auth"
    auth.mkdir(mode=0o700)
    (auth / "auth.json").write_text("{}")
    nono_sandbox.prepare_codex_login(auth, create=True)
    assert {path.name for path in auth.iterdir()} == {"auth.json", "auth.lock", "auth.json.lock"}


@pytest.mark.parametrize("filename", ["auth.json", "auth.lock", "auth.json.lock"])
def test_codex_login_refuses_a_link_at_a_credential_file(tmp_path: Path, filename: str) -> None:
    auth = tmp_path / "auth"
    auth.mkdir(mode=0o700)
    target = tmp_path / "some-file"
    target.touch()
    if filename != "auth.json":
        (auth / "auth.json").touch()
    (auth / filename).symlink_to(target)
    with pytest.raises(ValueError, match="expected an owned regular file with no links"):
        nono_sandbox.prepare_codex_login(auth, create=True)


def test_codex_provider_key_must_be_selected_as_a_secret(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        'model_provider = "fixture"\n[model_providers.fixture]\nenv_key = "FIXTURE_KEY"\n'
    )
    assert nono_sandbox.codex_provider_key(tmp_path, frozenset({"FIXTURE_KEY"})) == "FIXTURE_KEY"
    assert nono_sandbox.codex_provider_key(tmp_path, frozenset({"OTHER_KEY"})) is None


def _antigravity_table(account: Path, **extra: object) -> dict[str, object]:
    return {
        "home": "~/antigravity",
        "fleet_root": str(account),
        "hooklinesinker": str(account / "programs/hooklinesinker"),
        **extra,
    }


@pytest.mark.parametrize(
    "location",
    [
        "~/antigravity",
        "~/antigravity/saved",
        "~/work/checkouts/auth",
    ],
    ids=["shared home", "inside shared home", "in checkout root"],
)
def test_antigravity_login_refuses_overlap(disk: Disk, location: str) -> None:
    file = disk.file(
        {"antigravity_auth_dir": location},
        {"antigravity": _antigravity_table(disk.account)},
    )
    with pytest.raises(ValueError, match=r"antigravity_auth_dir: a spore must not write"):
        nono_sandbox.checked_folders(
            file, disk.caller({}), "antigravity", saved_antigravity_login=True
        )


def test_antigravity_folders_deny_shared_home_and_gate_auth_dir(disk: Disk) -> None:
    auth = disk.account / "ag-auth"
    file = disk.file(
        {"antigravity_auth_dir": "~/ag-auth"},
        {"antigravity": _antigravity_table(disk.account)},
    )
    saved = nono_sandbox.checked_folders(
        file, disk.caller({}), "antigravity", saved_antigravity_login=True
    )
    assert saved.antigravity_auth == auth and auth in saved.all_granted
    assert disk.account / "antigravity" in saved.denied
    gateway = nono_sandbox.checked_folders(file, disk.caller({}), "antigravity")
    assert auth in gateway.denied
    assert disk.account / "antigravity" in gateway.denied
    pi = nono_sandbox.checked_folders(file, disk.caller({}), "pi")
    assert auth in pi.denied


def test_antigravity_requires_auth_dir_without_gateway(disk: Disk) -> None:
    file = disk.file({}, {"antigravity": _antigravity_table(disk.account)})
    with pytest.raises(ValueError, match=r"set spore_sandbox\.nono\.antigravity_auth_dir"):
        nono_sandbox.checked_folders(
            file, disk.caller({}), "antigravity", saved_antigravity_login=True
        )


def test_antigravity_gateway_requires_key_when_url_is_set(disk: Disk) -> None:
    without_key = disk.file(
        {},
        {
            "antigravity": _antigravity_table(
                disk.account, env={"AGY_LLM_GATEWAY_URL": "http://127.0.0.1:9"}
            )
        },
    )
    with pytest.raises(ValueError, match="AGY_LLM_GATEWAY_API_KEY"):
        nono_sandbox.antigravity_uses_gateway(without_key, {}, frozenset())

    with_secret = disk.file(
        {},
        {
            "antigravity": _antigravity_table(
                disk.account,
                env={"AGY_LLM_GATEWAY_URL": "http://127.0.0.1:9"},
                required_secrets=["AGY_LLM_GATEWAY_API_KEY"],
            )
        },
    )
    assert nono_sandbox.antigravity_uses_gateway(
        with_secret, {}, frozenset({"AGY_LLM_GATEWAY_API_KEY"})
    )
    with pytest.raises(ValueError, match="AGY_LLM_GATEWAY_API_KEY"):
        nono_sandbox.antigravity_uses_gateway(with_secret, {}, frozenset())


@pytest.mark.parametrize("kind", ["missing", "mode", "token-missing", "token-link", "hardlink"])
def test_antigravity_login_refuses_unsafe_auth_dir(tmp_path: Path, kind: str) -> None:
    auth = tmp_path / "auth"
    if kind != "missing":
        auth.mkdir(mode=0o755 if kind == "mode" else 0o700)
    token = auth / "antigravity-oauth-token"
    if kind == "token-link":
        other = tmp_path / "other"
        other.write_text("{}")
        token.symlink_to(other)
    elif kind == "hardlink":
        other = tmp_path / "other"
        other.write_text("{}")
        os.link(other, token)
    with pytest.raises(ValueError, match="antigravity_auth_dir"):
        nono_sandbox.prepare_antigravity_login(auth)


def test_antigravity_profile_rules_isolate_siblings_and_protect_seeded_files(disk: Disk) -> None:
    checkout = disk.account / "work/checkouts" / f"spore-{'a' * 32}"
    own = disk.account / "work/checkouts" / f".spore-{'a' * 32}.antigravity"
    settings = own / ".gemini/antigravity-cli/settings.json"
    hooks = own / ".gemini/config/hooks.json"
    file = disk.file({}, {"antigravity": _antigravity_table(disk.account)})
    folders = nono_sandbox.checked_folders(file, disk.caller({}), "antigravity")
    ag = AntigravityHome(own, disk.account / "antigravity", (settings, hooks), None)
    started = nono_sandbox.start(
        file,
        NonoWorker(),
        "antigravity",
        folders,
        home=disk.account / "antigravity",
        checkout=checkout,
        session=own,
        caller=disk.caller({}),
        antigravity=ag,
    )
    rules = json.loads(started.profile)["unsafe_macos_seatbelt_rules"]
    assert any(
        "\\.spore-[0-9a-f]+\\.antigravity(/|$)" in rule
        and f'(require-not (subpath "{own}"))' in rule
        for rule in rules
    )
    assert any(
        rule.startswith("(deny file-write* file-clone (require-any ")
        and f'(subpath "{settings}")' in rule
        and f'(subpath "{hooks}")' in rule
        for rule in rules
    )
    assert not any("vnode-type SYMLINK" in rule and f'(subpath "{own}")' in rule for rule in rules)


def test_the_check_before_the_clone_uses_only_what_the_worker_gets(disk: Disk) -> None:
    config = disk.account / ".config/slimemold"
    for name in ("agents/spores", "bin"):
        (disk.account / name).mkdir(exist_ok=True)
    (disk.account / "work/checkouts").chmod(0o700)
    (disk.account / "run/bellhop").chmod(0o700)
    program = disk.account / "tools/nono"
    program.write_text("made up")
    program.chmod(0o755)
    (disk.account / "agents/spores/profiles.toml").write_text(
        '[small]\nharness="pi"\nmodel="example/model"\neffort="low"\n'
    )
    (config / "config.toml").write_text(
        f"agents_dir={json.dumps(str(disk.account / 'agents'))}\n"
        'prompt_dir="prompts"\nlauncher_file="launcher.toml"\n'
        'bellhop_config="../bellhop/config.toml"\ndefault_cwd=".."\n'
        f"[homes]\npi={json.dumps(str(disk.account / 'pi'))}\n"
    )
    launcher = config / "launcher.toml"
    launcher.write_text(
        'pass = ["CARGO_HOME"]\n'
        f"[pi]\nhome = {json.dumps(str(disk.account / 'pi'))}\n"
        f"[spore_sandbox]\nroot = {json.dumps(str(disk.account / 'work/checkouts'))}\n"
        f'[spore_sandbox.nono]\nprogram = {json.dumps(str(program))}\ntools = ["cargo"]\n'
        '[spore_sandbox.profiles]\nsmall = "nono"\n'
        f"[spore_sandbox.repositories]\nwidgets = {json.dumps((disk.account / 'none').as_uri())}\n"
    )
    launcher.chmod(0o600)
    clock = disk.account / "state/slimemold/clock"
    request = Request("widgets", "probe", "lead", "small", "fixture")
    attempt = begin_attempt(clock, record_request(clock, request)).id
    env = {
        "HOME": str(disk.account),
        "PATH": os.defpath,
        "XDG_CONFIG_HOME": str(disk.account / ".config"),
        "BELLHOP_RUNTIME_DIR": str(disk.account / "run/bellhop"),
        "CARGO_HOME": str(disk.account / "pi"),
    }
    with pytest.raises(ValueError, match="Git could not clone"):
        launcher_for(clock, env, request, attempt)


def test_folders_come_from_the_state_of_each_tool_and_the_xdg_variables(disk: Disk) -> None:
    data = disk.account / "data"
    (data / "callboard").mkdir(parents=True)
    folders = disk.check({"write": ["~/cache"]}, env={"XDG_DATA_HOME": str(data)})
    assert folders.all_granted == (
        disk.account / ".local/state/slimemold",
        data / "callboard",
        disk.account / "cache",
        disk.account / "run/bellhop",
    )


@pytest.mark.parametrize("name", ["missing", "tools/file"])
def test_write_takes_only_existing_folders(disk: Disk, name: str) -> None:
    (disk.account / "tools/file").write_text("")
    with pytest.raises(ValueError, match="expected an existing folder and no link"):
        disk.check({"write": [f"~/{name}"]})


@pytest.mark.parametrize(
    ("folder", "reason"),
    [
        ("~/work", "it contains the checkout root"),
        ("~/work/checkouts", "it contains the checkout root"),
        ("~/pi/sessions", "it lies in the pi home"),
        ("~/claude", "it contains the claude home"),
        ("~/.config", "it contains the launcher file"),
        ("~/.config/slimemold", "it contains the launcher file"),
        ("~/.config/bellhop", "it contains Bellhop's settings"),
        ("~/.config/nono", "it contains nono's settings"),
        ("~/.local/state/nono", "it contains nono's state"),
        ("~/.nono", "it contains nono's older state"),
        ("~/tools", "it contains the nono program"),
        ("~/programs", "it contains a program folder"),
        ("~/agents", "it contains the agent definitions"),
        ("~/vault", "it contains the secrets store"),
        ("~/run", "it contains Bellhop's runtime folder"),
        ("~/.colima/default", "it lies in the container folder .colima"),
        ("~/.agent-browser", "it contains agent-browser's folder"),
        ("~/.config/colima", "it contains the container folder colima"),
        ("~/.local/share", "it contains the container folder containers"),
        (str(nono_sandbox.true_path(Path(sys.prefix))), "it contains Slime Mold's runtime"),
        (str(nono_sandbox.true_path(Path(sys.base_prefix))), "it contains Slime Mold's Python"),
        pytest.param(
            "/private/var/run",
            "it contains the system's socket folder",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="a macOS folder"),
        ),
    ],
)
def test_a_folder_that_widens_the_next_start_is_refused(
    disk: Disk, folder: str, reason: str
) -> None:
    top = {
        "path_first": ["~/programs"],
        "injector": {
            "command": ["/usr/bin/env"],
            "store": "~/vault/secrets",
            "store_variable": "STORE",
        },
    }
    with pytest.raises(ValueError, match=reason):
        disk.check({"write": [folder]}, top=top)


@pytest.mark.parametrize(
    ("folder", "reason"),
    [
        ("~/searched", "it contains a folder on PATH"),
        ("~/elsewhere", "it contains the pi program"),
    ],
)
def test_a_folder_with_a_program_the_caller_finds_is_refused(
    disk: Disk, folder: str, reason: str
) -> None:
    program = disk.account / "elsewhere/pi"
    for name in ("searched/bin", "elsewhere"):
        (disk.account / name).mkdir(parents=True)
    program.write_text("")
    program.chmod(0o755)
    (disk.account / "searched/bin/pi").symlink_to(program)
    with pytest.raises(ValueError, match=reason):
        disk.check({"write": [folder]}, env={"PATH": str(disk.account / "searched/bin")})


def test_a_folder_among_the_injectors_words_keeps_nothing_closed(disk: Disk) -> None:
    folders = disk.check(top={"injector": {"command": ["/usr/bin/env", "-C", "/", "run"]}})
    assert disk.account / ".local/state/slimemold" in folders.granted


def test_an_unreadable_container_folder_stops_no_start(disk: Disk) -> None:
    closed = disk.account / ".docker"
    closed.mkdir(mode=0)
    assert closed in disk.check().unreadable


def test_a_folder_with_the_injector_is_refused(disk: Disk) -> None:
    with pytest.raises(ValueError, match="it contains the injector"):
        disk.check(
            {"write": ["~/vault"]},
            top={"injector": {"command": ["/bin/sh", str(disk.account / "vault/inject")]}},
        )


@pytest.mark.parametrize(
    ("variable", "folder", "reason"),
    [
        ("TMPDIR", "work", "TMPDIR: .* it contains the checkout root"),
        ("BELLHOP_RUNTIME_DIR", "pi", "Bellhop's runtime folder: .* it contains the pi home"),
        ("XDG_STATE_HOME", "state", "state folder: .* it contains the checkout root"),
        ("CARGO_HOME", "claude", "tools: cargo: .* it lies in the claude home"),
    ],
)
def test_a_variable_cannot_open_a_kept_folder(
    disk: Disk, variable: str, folder: str, reason: str
) -> None:
    (disk.account / "state/slimemold/checkouts").mkdir(parents=True)
    top: dict[str, object] = {"pass": ["CARGO_HOME"]}
    if variable == "XDG_STATE_HOME":
        top["spore_sandbox"] = {
            "root": "~/state/slimemold/checkouts",
            "nono": {"program": str(disk.account / "tools/nono")},
        }
    with pytest.raises(ValueError, match=reason):
        disk.check({"tools": ["cargo"]}, env={variable: str(disk.account / folder)}, top=top)


def test_the_runtime_folder_comes_from_bellhops_settings(disk: Disk) -> None:
    (disk.account / ".config/bellhop/config.toml").write_text(
        f"runtime_dir = {json.dumps(str(disk.account / 'run/other'))}"
    )
    assert disk.check(env={"BELLHOP_RUNTIME_DIR": ""}).runtime == disk.account / "run/other"


@pytest.mark.parametrize("place", ["bellhop", "slimemold", "nono"])
def test_settings_behind_a_link_are_kept_too(disk: Disk, place: str) -> None:
    settings = disk.account / ".config" / place
    settings.rmdir()
    (disk.account / "dots" / place).mkdir(parents=True)
    settings.symlink_to(disk.account / "dots" / place)
    with pytest.raises(ValueError, match="dots: it contains"):
        disk.check({"write": ["~/dots"]})


def test_each_link_on_the_way_to_nono_is_kept(disk: Disk) -> None:
    for name in ("hop", "real"):
        (disk.account / name).mkdir()
    (disk.account / "real/nono").write_text("")
    (disk.account / "hop/nono").symlink_to("../real/nono")
    (disk.account / "tools/nono").symlink_to("../hop/nono")
    with pytest.raises(ValueError, match="hop: it contains the nono program"):
        disk.check({"write": ["~/hop"]})


def test_a_shim_of_a_version_manager_is_refused(disk: Disk) -> None:
    (disk.account / "tools/manager").write_text("")
    (disk.account / "tools/nono").symlink_to("manager")
    with pytest.raises(ValueError, match="not a version manager's shim"):
        nono_sandbox.require_program(disk.account / "tools/nono")


def test_a_script_named_nono_is_refused(disk: Disk) -> None:
    script = disk.account / "tools/nono"
    script.write_text("#!/bin/sh\n")
    with pytest.raises(ValueError, match="is a script: name the nono program itself"):
        nono_sandbox.require_program(script)


@pytest.mark.parametrize(
    ("link", "reason"),
    [
        ("cache", "expected an existing folder and no link"),
        ("above", "above/inner leads to .*/cache/inner: name that folder"),
    ],
)
def test_a_link_at_or_above_a_configured_folder_is_refused(
    disk: Disk, link: str, reason: str
) -> None:
    if link == "cache":
        (disk.account / "cache").rename(disk.account / "real")
        (disk.account / "cache").symlink_to("real")
    else:
        (disk.account / "above").symlink_to("cache")
    folder = "~/cache" if link == "cache" else "~/above/inner"
    with pytest.raises(ValueError, match=reason):
        disk.check({"write": [folder]})


def test_a_link_in_place_of_a_state_folder_is_refused(disk: Disk) -> None:
    (disk.account / ".local/state/bellhop").symlink_to(disk.account)
    with pytest.raises(ValueError, match="needs a folder and no link at"):
        disk.check()


@pytest.mark.parametrize("variable", ["TMPDIR", "BELLHOP_RUNTIME_DIR", "CARGO_HOME"])
def test_a_link_another_worker_left_is_not_followed(disk: Disk, variable: str) -> None:
    (disk.account / "planted").symlink_to("cache")
    with pytest.raises(ValueError, match=r"planted.* leads to .*/cache"):
        disk.check(
            {"tools": ["cargo"]},
            env={variable: str(disk.account / "planted")},
            top={"pass": ["CARGO_HOME"]},
        )


def test_a_relative_temporary_folder_is_refused(disk: Disk) -> None:
    with pytest.raises(ValueError, match="TMPDIR: expected an absolute path: tmp"):
        disk.check(env={"TMPDIR": "tmp"})


@pytest.mark.parametrize("below", ["", "inner"])
def test_a_link_that_leads_to_itself_is_refused(disk: Disk, below: str) -> None:
    loop = disk.account / "loop"
    loop.symlink_to(loop)
    with pytest.raises(ValueError, match=r"TMPDIR: /.* leads to /"):
        disk.check(env={"TMPDIR": str(loop / below)})


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a case-insensitive disk")
def test_a_folder_in_another_case_is_refused(disk: Disk) -> None:
    if not (disk.account / "Cache").exists():
        pytest.skip("this disk tells upper from lower case")
    with pytest.raises(ValueError, match=r"leads to .*/cache: name that folder"):
        disk.check({"write": ["~/Cache"]})


def test_a_tool_variable_counts_only_if_the_worker_gets_it(disk: Disk) -> None:
    env = {"CARGO_HOME": str(disk.account / "cache")}
    tools = {"tools": ["cargo"]}
    assert disk.check(tools, env).tools[0] == disk.account / ".cargo/registry"
    assert (
        disk.check(tools, env, {"pass": ["CARGO_HOME"]}).tools[0] == disk.account / "cache/registry"
    )


def test_missing_tool_folders_are_made(disk: Disk) -> None:
    folders = disk.check({"tools": ["cargo"]})
    nono_sandbox.make_tool_folders(folders)
    assert sorted(path.name for path in (disk.account / ".cargo").iterdir()) == [
        "advisory-dbs",
        "git",
        "registry",
    ]


def test_a_file_in_place_of_a_tool_folder_is_refused(disk: Disk) -> None:
    (disk.account / ".npm").write_text("")
    with pytest.raises(ValueError, match="tools: npm: expected a folder"):
        disk.check({"tools": ["npm"]})


def test_a_path_nono_cannot_name_is_refused_with_the_folders(disk: Disk) -> None:
    (disk.account / "a$b").mkdir()
    with pytest.raises(ValueError, match="cannot name a path"):
        disk.check({"write": ["~/a$b"]})


def test_a_protected_folder_is_no_readable_file(disk: Disk) -> None:
    with pytest.raises(ValueError, match="read_protected: expected a file"):
        disk.check({"read_protected": ["~/tools"]})


@pytest.mark.parametrize("name", ["cache/secret", "link"])
def test_a_protected_file_a_worker_could_swap_is_refused(disk: Disk, name: str) -> None:
    (disk.account / "cache/secret").write_text("made up")
    (disk.account / "link").symlink_to("cache/secret")
    with pytest.raises(ValueError, match="a spore could replace"):
        disk.check({"write": ["~/cache"], "read_protected": [f"~/{name}"]})


@pytest.mark.parametrize(
    ("path", "needed"),
    [
        ("~/work", "the checkout root"),
        ("~/pi", "the session folders"),
        ("~/pi/sessions", "the session folders"),
        ("~/.local/state", "state folder"),
        ("~/cache", "spore_sandbox.nono.write"),
        ("~/cache-link", "spore_sandbox.nono.write"),
        ("~/.npmrc", "spore_sandbox.nono.read_protected"),
        ("~/programs", "a folder on PATH"),
        ("~/origins", "the origin of widgets"),
        ("~/.config", "Slime Mold's settings"),
    ],
)
def test_what_a_worker_needs_cannot_be_denied(disk: Disk, path: str, needed: str) -> None:
    (disk.account / ".npmrc").write_text("")
    (disk.account / "cache-link").symlink_to(disk.account / "cache")
    file = disk.file(
        {
            "deny_read": ["~/vault", path],
            "write": ["~/cache"],
            "read_protected": ["~/.npmrc"],
        }
    )
    assert file.spore_sandbox is not None
    sandbox = replace(
        file.spore_sandbox, repositories={"widgets": str(disk.account / "origins/one")}
    )
    caller = disk.caller({"PATH": str(disk.account / "programs")})
    with pytest.raises(ValueError, match=re.escape(f"deny_read: a spore needs {needed}")):
        nono_sandbox.checked_folders(replace(file, spore_sandbox=sandbox), caller, "pi")


def test_denied_paths_and_the_injectors_stores_are_closed_where_links_lead(disk: Disk) -> None:
    (disk.account / "keys").symlink_to(disk.account / "vault")
    injector = {
        "command": ["/bin/sh"],
        "store": "~/store",
        "store_variable": "STORE",
        "forbidden_stores": ["~/other"],
    }
    folders = disk.check({"deny_read": ["~/keys", "~/missing/key"]}, top={"injector": injector})
    assert set(folders.denied) == {
        disk.account / name for name in ("vault", "missing/key", "store", "other")
    }
    assert folders.denied_links == (disk.account / "keys",)


def test_a_store_and_the_checkout_root_may_lie_behind_the_same_link(disk: Disk) -> None:
    (disk.account / "disk").symlink_to(disk.account / "work")
    injector = {"command": ["/bin/sh"], "store": "~/disk/store", "store_variable": "STORE"}
    file = disk.file(top={"injector": injector})
    assert file.spore_sandbox is not None
    sandbox = replace(file.spore_sandbox, root=disk.account / "disk/checkouts")
    folders = nono_sandbox.checked_folders(
        replace(file, spore_sandbox=sandbox), disk.caller({}), "pi"
    )
    assert folders.denied == (disk.account / "work/store",)


@pytest.mark.parametrize(
    ("secrets", "seen"),
    [(None, {"ONE", "TWO", "OTHER"}), (("ONE",), {"ONE", "OTHER"}), ((), {"OTHER"})],
    ids=["all", "one", "none"],
)
def test_a_worker_sees_only_the_secrets_its_profile_names(
    disk: Disk, secrets: tuple[str, ...] | None, seen: set[str]
) -> None:
    file = disk.file(top={"pi": {"home": "~/pi", "optional_secrets": ["ONE", "TWO"]}})
    withheld = spore_sandbox.withheld_secrets(file, "small", NonoWorker(secrets=secrets), "pi")
    confined = spore_sandbox.Confinement(withheld=withheld)
    assert confined.visible(dict.fromkeys(("ONE", "TWO", "OTHER"), "x")).keys() == seen


def test_nono_inherits_no_open_file_but_the_profile(disk: Disk) -> None:
    with (disk.account / "secret").open("w") as left:
        os.set_inheritable(left.fileno(), True)
        command = nono_sandbox.open_command(disk.start("pi"))
        profile = int(command[command.index("-p") + 1].rpartition("/")[2])
        try:
            assert (os.get_inheritable(left.fileno()), os.get_inheritable(profile)) == (False, True)
        finally:
            os.close(profile)


def test_a_missing_protected_file_is_left_out(disk: Disk) -> None:
    (disk.account / ".npmrc").write_text("made up")
    assert disk.check({"read_protected": ["~/.npmrc", "~/.zshrc"]}).read_protected == (
        disk.account / ".npmrc",
    )


def test_the_folder_of_running_sessions_is_made_at_the_start(disk: Disk) -> None:
    home = disk.account / "claude"
    nono_sandbox.prepare_registry(home, "claude", create=False)
    assert not (home / "sessions").exists()
    nono_sandbox.prepare_registry(home, "claude", create=True)
    assert stat.S_IMODE((home / "sessions").stat().st_mode) == 0o700


def test_a_link_at_the_folder_of_running_sessions_is_refused(disk: Disk) -> None:
    (disk.account / "claude/sessions").symlink_to(disk.account / "cache")
    with pytest.raises(ValueError, match=r"needs a folder and no link at .*/claude/sessions"):
        nono_sandbox.prepare_registry(disk.account / "claude", "claude", create=True)


def test_a_browser_folder_behind_a_link_is_closed_too(disk: Disk) -> None:
    (disk.account / ".agent-browser").rmdir()
    (disk.account / ".agent-browser").symlink_to(disk.account / "vault")
    assert disk.check().browsers == (disk.account / ".agent-browser", disk.account / "vault")


def test_browser_values_lose_only_to_those_for_the_sandbox(disk: Disk) -> None:
    own = {"AGENT_BROWSER_SOCKET_DIR": "/own"}
    file = disk.file(
        {"tools": ["browser"], "env": own},
        {"env": {"AGENT_BROWSER_ARGS": "--general"}},
    )
    started = nono_sandbox.start(
        file,
        NonoWorker(),
        "pi",
        disk.check(),
        home=disk.account / "pi",
        checkout=disk.account / "work/checkouts",
        session=disk.account / "pi/sessions",
        caller=disk.caller({}),
    )
    assert started.env == {"AGENT_BROWSER_ARGS": "--no-sandbox", **own}


def test_save_login_refuses_a_link_at_the_sign_in_file(disk: Disk) -> None:
    (disk.account / "pi/auth.json").symlink_to("elsewhere")
    with pytest.raises(ValueError, match="expected a regular file and no link"):
        nono_sandbox.require_plain_login(disk.account / "pi", "pi")


def test_nono_reads_the_profile_from_a_pipe(disk: Disk) -> None:
    start = disk.start("pi")
    command = nono_sandbox.open_command(start)
    fd = int(command[command.index("-p") + 1].removeprefix("/dev/fd/"))
    try:
        assert stat.S_ISFIFO(os.fstat(fd).st_mode)
        assert os.get_inheritable(fd)
        with open(fd, "rb", closefd=False) as pipe:
            assert pipe.read() == start.profile
    finally:
        os.close(fd)


def test_the_command_starts_nono_in_the_clone_with_the_configured_values(disk: Disk) -> None:
    command = nono_sandbox.open_command(disk.start("claude", tmpdir="/private/tmp/job"))
    fd = command[command.index("-p") + 1]
    os.close(int(fd.removeprefix("/dev/fd/")))
    assert command == (
        "/usr/bin/env",
        "TMPDIR=/private/tmp",
        str(disk.account / "tools/nono"),
        "wrap",
        "--silent",
        "-p",
        fd,
        "--workdir",
        str(disk.account / "work/checkouts"),
        "--allow-cwd",
        "--",
        "/usr/bin/env",
        "TMPDIR=/private/tmp/job",
        "EXAMPLE=1",
        "CLAUDE_CODE_SANDBOXED=1",
    )


@pytest.mark.parametrize("save_login", [True, False])
def test_the_profile_opens_the_sign_in_file_only_with_save_login(
    disk: Disk, save_login: bool
) -> None:
    rules = json.loads(disk.start("pi", save_login).profile)["unsafe_macos_seatbelt_rules"]
    opened = [rule for rule in rules if rule.startswith("(allow file-write*")]
    assert (f'"{disk.account}/pi/auth.json"' in opened[0]) == save_login
    assert f'"{disk.account}/pi/auth.json.lock"' in opened[0]


def test_a_profile_too_large_for_the_pipe_is_refused_and_leaves_nothing_open(disk: Disk) -> None:
    start = replace(disk.start("pi"), profile=b"x" * 1_000_000)
    probe = os.dup(0)
    os.close(probe)
    with pytest.raises(ValueError, match="does not fit into a pipe"):
        nono_sandbox.open_command(start)
    after = os.dup(0)
    os.close(after)
    assert after == probe


@pytest.mark.host_capability
@pytest.mark.skipif(NONO is None, reason="requires nono on macOS")
def test_darwin_process_readers_work_inside_nono(disk: Disk) -> None:
    assert NONO is not None
    profile_file = disk.account / "current.json"
    profile_file.write_bytes(disk.start("pi").profile)
    src_root = str(Path(__file__).resolve().parents[2] / "src")
    probe = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from slimemold.adapters.antigravity import antigravity_startup
from slimemold.adapters.codex import codex_transport
from slimemold.runtime import darwin_proc, self_exit

pid = os.getpid()
info = darwin_proc.process_info(pid)
table = {item.pid: item for item in darwin_proc.process_table()}
exit_table = self_exit.processes()
own_argv = darwin_proc.process_argv(pid)
print(json.dumps({
    "in_tables": pid in table and pid in exit_table and table[pid] == info,
    "parent_matches": codex_transport.parent_pid(pid) == info.parent,
    "start_matches": int(antigravity_startup.process_start(pid).timestamp()) == info.started_at,
    "argv_ok": len(own_argv) == 4 and own_argv[1] == "-c" and own_argv[3] == sys.argv[1],
}))
"""
    inside = subprocess.run(
        [
            NONO,
            "wrap",
            "--silent",
            "-p",
            str(profile_file),
            "--workdir",
            str(disk.account / "work/checkouts"),
            "--allow-cwd",
            "--",
            sys.executable,
            "-c",
            probe,
            src_root,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert json.loads(inside.stdout) == {
        "in_tables": True,
        "parent_matches": True,
        "start_matches": True,
        "argv_ok": True,
    }


@pytest.mark.host_capability
@pytest.mark.skipif(NONO is None, reason="requires nono on macOS")
def test_antigravity_nono_profile_enforces_boundaries(disk: Disk) -> None:
    assert NONO is not None
    shared = disk.account / "antigravity"
    shared_cli = shared / ".gemini/antigravity-cli"
    shared_cli.mkdir(parents=True, mode=0o700)
    (shared_cli / "settings.json").write_text('{"enableTerminalSandbox": true}')
    (shared_cli / "outside.json").write_text('{"secret": "outside"}')
    root = disk.account / "work/checkouts"
    checkout = root / f"spore-{'a' * 32}"
    checkout.mkdir(mode=0o700)
    own = root / f".spore-{'a' * 32}.antigravity"
    (own / ".gemini/antigravity-cli").mkdir(parents=True, mode=0o700)
    (own / ".gemini/config").mkdir(parents=True, mode=0o700)
    own_settings = own / ".gemini/antigravity-cli/settings.json"
    own_hooks = own / ".gemini/config/hooks.json"
    own_settings.write_text('{"enableTerminalSandbox": true}')
    own_hooks.write_text("{}")
    sibling = root / f".spore-{'b' * 32}.antigravity"
    sibling.mkdir(mode=0o700)
    (sibling / "peer.txt").write_text("peer")
    account_file = disk.account / "account-note.txt"
    account_file.write_text("account")

    file = disk.file({}, {"antigravity": _antigravity_table(disk.account)})
    folders = nono_sandbox.checked_folders(file, disk.caller({}), "antigravity")
    ag = AntigravityHome(own, shared, (own_settings, own_hooks), None)
    started = nono_sandbox.start(
        file,
        NonoWorker(),
        "antigravity",
        folders,
        home=shared,
        checkout=checkout,
        session=own,
        caller=disk.caller({}),
        antigravity=ag,
    )
    profile_file = disk.account / "antigravity.json"
    profile_file.write_bytes(started.profile)
    probe = """
import json, os
from pathlib import Path

checkout, own, shared, sibling, account_file = map(Path, __import__("sys").argv[1:6])

def refused(action):
    try:
        action()
    except PermissionError:
        return True
    return False

(checkout / "ok.txt").write_text("ok")
(own / "log").mkdir()
(own / "log/cli.log").write_text("log")
(own / "cli.log").symlink_to(own / "log/cli.log")
results = {
    "checkout_write": (checkout / "ok.txt").read_text() == "ok",
    "private_symlink": (own / "cli.log").read_text() == "log",
    "own_settings_write": refused(lambda: (own / ".gemini/antigravity-cli/settings.json").write_text("{}")),
    "own_settings_unlink": refused(lambda: os.unlink(own / ".gemini/antigravity-cli/settings.json")),
    "own_cli_rename": refused(lambda: os.rename(own / ".gemini/antigravity-cli", own / ".gemini/moved")),
    "own_hooks_write": refused(lambda: (own / ".gemini/config/hooks.json").write_text("{}")),
    "shared_read": refused(lambda: (shared / ".gemini/antigravity-cli/outside.json").read_text()),
    "shared_settings_write": refused(lambda: (shared / ".gemini/antigravity-cli/settings.json").write_text("{}")),
    "sibling_read": refused(lambda: (sibling / "peer.txt").read_text()),
    "sibling_write": refused(lambda: (sibling / "new.txt").write_text("x")),
    "account_write": refused(lambda: account_file.write_text("x")),
}
print(json.dumps(results))
"""
    inside = subprocess.run(
        [
            NONO,
            "wrap",
            "--silent",
            "-p",
            str(profile_file),
            "--workdir",
            str(checkout),
            "--allow-cwd",
            "--",
            sys.executable,
            "-c",
            probe,
            str(checkout),
            str(own),
            str(shared),
            str(sibling),
            str(account_file),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert json.loads(inside.stdout) == {
        "checkout_write": True,
        "private_symlink": True,
        "own_settings_write": True,
        "own_settings_unlink": True,
        "own_cli_rename": True,
        "own_hooks_write": True,
        "shared_read": True,
        "shared_settings_write": True,
        "sibling_read": True,
        "sibling_write": True,
        "account_write": True,
    }
