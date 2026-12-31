import json
import os
import select
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, nullcontext, suppress
from datetime import datetime
from pathlib import Path

import pytest

from adapters.codex.test_codex_capture import AT_2 as CODEX_AT_2
from adapters.codex.test_codex_capture import FINISHED as CODEX_FINISHED
from adapters.codex.test_codex_capture import ROLLOUT_2 as CODEX_ROLLOUT_2
from adapters.codex.test_codex_capture import ROLLOUT_3 as CODEX_ROLLOUT_3
from adapters.codex.test_codex_capture import complete as codex_complete
from adapters.codex.test_codex_capture import init_state_db as init_codex_db
from adapters.codex.test_codex_capture import lines as codex_lines
from adapters.codex.test_codex_capture import meta as codex_meta
from adapters.codex.test_codex_capture import rollout_filename as codex_rollout_filename
from adapters.codex.test_codex_capture import started as codex_started
from sessions.test_terminal import BEGAN, STARTED, Bound, envelope, record, store
from slimemold.adapters.claude import claude_capture
from slimemold.adapters.codex import codex_capture
from slimemold.adapters.pi import pi_capture
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.layout import Engine
from slimemold.runtime.process_group import signal_unreaped_group
from slimemold.runtime.self_exit import Process
from slimemold.sessions import (
    attach_start,
    earlier_sessions,
    fork_attach,
    fork_start,
    session_capture,
)
from slimemold.sessions.attach_start import Stop
from slimemold.sessions.fork_attach import Edges, Original, Tools
from slimemold.sessions.fork_pane import ForkRecord, PaneStart
from slimemold.sessions.fork_start import (
    ForkPane,
    Options,
    Receipt,
    Refused,
    pi_project_folder,
    project_folder,
)
from slimemold.sessions.session_capture import Capture, Reason
from slimemold.sessions.terminal import Opened

SOCKET = Path("/srv/tmux/fleet")
SESSION = "11111111-2222-4333-8444-555555555555"
THROUGH = "2026-12-20T09:30:00.000Z"
NOW = datetime.fromisoformat(THROUGH).timestamp() + 25 * 60
MODEL = "claude-opus-5-6[1m]"
CODEX_PROVIDER = "openrouter-codex"
CODEX_MODEL = "gpt-6.2-sol"
CODEX_TIMESTAMP = "2026-12-26T09-00-00"
PI_PROVIDER = "openrouter"
PI_MODEL = "anthropic/claude-opus-5-6:free"
PI_TIMESTAMP = "2026-12-26T09-00-00.000Z"
RINGLEADER = """
import json, os, signal, subprocess, sys, time
from pathlib import Path
from uuid import uuid4
here = Path(sys.argv[0]).parent
command = sys.argv[1]
if command == "data":
    sub = sys.argv[2]
    rest = sys.argv[3:]
    seen = {
        "action": "exclusions",
        "argv": [sub, *rest],
        "path": os.environ["PATH"],
        "xdg_data_home": os.environ.get("XDG_DATA_HOME"),
        "codex_sqlite_home": os.environ.get("CODEX_SQLITE_HOME"),
    }
    with (here / "exclusions-calls").open("a") as calls:
        print(json.dumps(seen), file=calls)
    with (here / "all-calls").open("a") as calls:
        print(json.dumps(seen), file=calls)
    plan = json.loads((here / "exclusions").read_text()) if (here / "exclusions").exists() else {}
    if "--help" in rest:
        hp = plan.get("help", {})
        if hp.get("sleep"):
            time.sleep(hp["sleep"])
        if "stdout" in hp:
            sys.stdout.write(hp["stdout"])
        else:
            sys.stdout.write("usage: rl data exclusions [--check AGENT:ID] [--path PATH] [--json]\\n")
        if "stderr" in hp:
            sys.stderr.write(hp["stderr"])
        sys.exit(hp.get("returncode", 0))
    if plan.get("stubborn"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if plan.get("grandchild"):
        ignore = plan.get("grandchild_ignore", [])
        ready_path = plan.get("grandchild_ready")
        done_path = plan.get("grandchild_done")
        child_sleep = plan.get("grandchild_sleep", 60)
        startup_delay = plan.get("grandchild_startup_delay", 0)
        child_code = (
            "import signal, time; from pathlib import Path; "
            + (f"time.sleep({startup_delay!r}); " if startup_delay else "")
            + f"[signal.signal(s, signal.SIG_IGN) for s in {ignore!r}]; "
            + (f"Path({ready_path!r}).write_text('ready'); " if ready_path else "")
            + f"time.sleep({child_sleep!r}); "
            + (f"Path({done_path!r}).write_text('done')" if done_path else "")
        )
        child = subprocess.Popen([sys.executable, "-c", child_code])
        (here / "pids").write_text(json.dumps([os.getpid(), child.pid]))
        if ready_path:
            ready_file = Path(ready_path)
            deadline = time.monotonic() + 10.0
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
    if plan.get("signal"):
        os.kill(os.getppid(), plan["signal"])
    if plan.get("sleep"):
        time.sleep(plan["sleep"])
    if "stdout" in plan:
        sys.stdout.write(plan["stdout"])
    elif plan.get("returncode", 0) == 0:
        check_idx = rest.index("--check") + 1
        checked_session = rest[check_idx]
        excluded_val = plan.get("excluded", False)
        if not excluded_val and "excluded_sessions" in plan:
            excluded_val = checked_session in plan["excluded_sessions"]
        if not excluded_val and plan.get("use_xdg_list"):
            data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            excl_file = data_home / "ringleader/exclusions.json"
            if excl_file.is_file():
                excluded_val = checked_session in json.loads(excl_file.read_text()).get("sessions", [])
        out = {
            "version": plan.get("version", 1),
            "kind": plan.get("kind", "session_exclusion_check"),
            "session": plan.get("session", checked_session),
            "excluded": excluded_val,
        }
        print(json.dumps(out))
    if "stderr" in plan:
        sys.stderr.write(plan["stderr"])
    sys.exit(plan.get("returncode", 0))
if command == "doctor":
    seen = {
        "action": "doctor",
        "argv": sys.argv[2:],
        "path": os.environ["PATH"],
        "caller": os.environ.get("CALLER_ONLY"),
        "xdg_data_home": os.environ.get("XDG_DATA_HOME"),
        "codex_sqlite_home": os.environ.get("CODEX_SQLITE_HOME"),
    }
    with (here / "calls").open("a") as calls:
        print(json.dumps(seen), file=calls)
    with (here / "all-calls").open("a") as calls:
        print(json.dumps(seen), file=calls)
    plan = json.loads((here / "verify").read_text()) if (here / "verify").exists() else {}
    if plan.get("stubborn"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if plan.get("grandchild"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        (here / "pids").write_text(json.dumps([os.getpid(), child.pid]))
    if plan.get("signal"):
        os.kill(os.getppid(), plan["signal"])
    if plan.get("sleep"):
        time.sleep(plan["sleep"])
    if "stdout" in plan:
        sys.stdout.write(plan["stdout"])
    else:
        target = sys.argv[3] if len(sys.argv) > 3 else "claude"
        print(f"verifying {target} with /bin/{target} (offline, about a minute)...")
        print(f"✓ {target} 2.1.355: verified (model-request-capture); recorded in {sys.argv[-1]}")
    if "stderr" in plan:
        sys.stderr.write(plan["stderr"])
    sys.exit(plan.get("returncode", 0))
action, *rest = sys.argv[2:]
if action == "locate":
    seen = {
        "action": "locate",
        "argv": rest,
        "path": os.environ["PATH"],
        "xdg_data_home": os.environ.get("XDG_DATA_HOME"),
        "claude_home": os.environ.get("CLAUDE_CONFIG_DIR"),
        "codex_home": os.environ.get("CODEX_HOME"),
        "pi_home": os.environ.get("PI_CODING_AGENT_DIR"),
    }
    with (here / "locate-calls").open("a") as calls:
        print(json.dumps(seen), file=calls)
    with (here / "all-calls").open("a") as calls:
        print(json.dumps(seen), file=calls)
    plan = json.loads((here / "locate").read_text()) if (here / "locate").exists() else {}
    src = rest[rest.index("--source") + 1]
    sid = rest[rest.index("--source") + 2]
    entry = plan.get(f"{src}:{sid}", plan.get(sid, plan.get("*", {})))
    if entry.get("sleep"):
        time.sleep(entry["sleep"])
    if "stdout" in entry:
        sys.stdout.write(entry["stdout"])
    elif entry.get("returncode", 0) == 0:
        out = {
            "version": entry.get("version", 1),
            "kind": entry.get("kind", "session_location"),
            "session": entry.get("session", f"{src}:{sid}"),
            "state": entry.get("state", "unknown"),
            "archivedAt": entry.get("archivedAt"),
            "files": entry.get("files", []),
            **entry.get("extra", {}),
        }
        print(json.dumps(out))
    if "stderr" in entry:
        sys.stderr.write(entry["stderr"])
    sys.exit(entry.get("returncode", 0))
given = {}
i = 0
while i < len(rest):
    token = rest[i]
    if "=" in token and token.startswith("--"):
        k, v = token.split("=", 1)
        given[k] = v
        i += 1
    elif i + 1 < len(rest):
        given[token] = rest[i + 1]
        i += 2
    else:
        i += 1
modes = (here / "mode").read_text().splitlines() if (here / "mode").exists() else ["created"]
mode = modes[0] if modes else "created"
if action == "fork-checkpoint" and len(modes) > 1:
    (here / "mode").write_text("\\n".join(modes[1:]))
seen = {
    "action": action,
    "argv": rest,
    "given": given,
    "path": os.environ["PATH"],
    "copies": [],
    "xdg_data_home": os.environ.get("XDG_DATA_HOME"),
    "codex_sqlite_home": os.environ.get("CODEX_SQLITE_HOME"),
}
if "--source-home" in given:
    seen["copies"] = os.listdir(given["--source-home"])
with (here / "calls").open("a") as calls:
    print(json.dumps(seen), file=calls)
with (here / "all-calls").open("a") as calls:
    print(json.dumps(seen), file=calls)
def receipt(status):
    home, cwd = Path(given.get("--destination-home", here)), given.get("--destination-cwd")
    if cwd is None:
        return {**json.loads((here / "made").read_text()), "status": status}
    session = str(uuid4())
    source_agent = given.get("--source-agent", "claude")
    if source_agent == "pi":
        native = home / "sessions" / (here / "pi-folder").read_text() / f"2026-12-26T09-00-00.000Z_{session}.jsonl"
        harness_name = "pi"
    elif source_agent == "codex":
        native = home / "sessions/2026/12/26" / f"rollout-2026-12-26T09-00-00-{session}.jsonl"
        harness_name = "codex"
    else:
        native = home / "projects" / (here / "folder").read_text() / f"{session}.jsonl"
        harness_name = "claude-code"
    native.parent.mkdir(parents=True, exist_ok=True)
    native.touch()
    made = {"version": 1, "status": status, "operation_id": given["--operation-id"],
        "harness": harness_name, "session_id": session, "destination_home": str(home), "cwd": cwd,
        "native_path": str(native), "destination_provider": given["--destination-provider"],
        "destination_model": given["--destination-model"], "omitted_setup": [], "hidden_context": []}
    (here / "made").write_text(json.dumps(made))
    return made
if action == "fork-checkpoint-discard":
    print(json.dumps(receipt("already_created") if mode == "answer lost" else {"status": "discarded"}))
elif mode == "created":
    print(json.dumps(receipt("created")))
elif mode == "already_created":
    print(json.dumps(receipt("already_created")))
elif mode == "answer lost":
    receipt("created")
elif mode == "no answer":
    print("Traceback")
elif mode == "old_rl_no_title":
    print(json.dumps({"status": "refused", "error": {"code": "invalid_request", "message": "unrecognized arguments: --title"}}))
    sys.exit(2)
else:
    print(json.dumps({"status": "refused", "error": {"code": mode, "message": "the reason"}}))
"""


class Orchard:
    def __init__(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, *, harness: str = "claude"
    ) -> None:
        self.root = root
        self.harness = harness
        self.home, self.cwd = root / harness, root / "work"
        self.bins, self.first = root / "bins", root / "first"
        for folder in (self.home, self.cwd, self.bins, self.first):
            folder.mkdir()
        if harness == "pi":
            self.transcript = (
                self.home
                / "sessions"
                / pi_project_folder(self.cwd)
                / f"{PI_TIMESTAMP}_{SESSION}.jsonl"
            )
        elif harness == "codex":
            self.transcript = (
                self.home / "sessions/2026/12/26" / f"rollout-{CODEX_TIMESTAMP}-{SESSION}.jsonl"
            )
        else:
            self.transcript = self.home / "projects" / project_folder(self.cwd) / f"{SESSION}.jsonl"
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        self.transcript.write_text("{}\n")
        self.program = self.bins / "rl"
        self.program.write_text(f"#!{sys.executable} -I\n{RINGLEADER}")
        tmux = self.bins / "tmux"
        tmux.touch()
        for program in (self.program, tmux):
            program.chmod(0o700)
        (self.bins / "folder").write_text(project_folder(self.cwd))
        (self.bins / "pi-folder").write_text(pi_project_folder(self.cwd))
        self.launcher = root / "launcher.toml"
        self.launcher.write_text(
            f'path_first = ["{self.first}"]\n[{harness}]\nhome = "{self.home}"\n'
            'required_secrets = ["FIXTURE_TOKEN"]\n'
        )
        self.launcher.chmod(0o600)
        self.prompt = root / "alder.md"
        self.prompt.write_text("You keep the {orchard}.\n")
        if harness == "pi":
            self.original = Original(
                "alder", PI_MODEL, "high", self.prompt, self.cwd, "pi", PI_PROVIDER
            )
        elif harness == "codex":
            self.original = Original(
                "alder", CODEX_MODEL, "high", self.prompt, self.cwd, "codex", ""
            )
        else:
            self.original = Original("alder", MODEL, "high", self.prompt, self.cwd)
        self.captured_provider: str | None = CODEX_PROVIDER if harness == "codex" else None
        self.tools = Tools("rl", root / "a folder/verified.json", self.launcher)
        self.said: list[str] = []
        self.starts: list[tuple[Receipt, Options]] = []
        self.running: dict[str, ForkPane] = {}
        self.captures: list[Path] = []
        self.during_capture: Callable[[], None] = lambda: None
        self.now = NOW
        self.gives_up = False
        path = f"{self.bins}:/usr/bin:/bin"
        self.env = {"HOME": str(root), "PATH": path}
        module = (
            pi_capture
            if harness == "pi"
            else codex_capture
            if harness == "codex"
            else claude_capture
        )
        monkeypatch.setattr(module, "capture", self.capture)
        monkeypatch.setattr(fork_attach, "original_socket", lambda agent, env: SOCKET)
        self.reserved_names: list[str] = []
        monkeypatch.setattr(fork_start, "launch_path", self.launch_path)
        monkeypatch.setattr(fork_start, "reserve_fork_name", self.reserve_fork_name)
        monkeypatch.setattr(fork_start, "start", self.start)
        monkeypatch.setattr(
            fork_start, "pane_of", lambda record, env: self.running.get(record.mark)
        )

    def reserve_fork_name(
        self,
        directory: Path,
        socket: Path,
        original: str,
        env: Mapping[str, str],
        reserved: object = (),
    ) -> str:
        name = f"{original}-fork-{len(self.reserved_names) + 1}"
        self.reserved_names.append(name)
        return name

    @property
    def folder(self) -> Path:
        return self.root / ".local/state/slimemold/clock/fork-starts"

    def launch_path(
        self, config: Path, socket: Path, home: Path, env: object, harness: str = "claude"
    ) -> str:
        assert (config, socket, home, harness) == (
            self.launcher,
            SOCKET,
            self.home,
            self.original.harness,
        )
        return f"{self.first}:/usr/bin:/bin"

    def capture(self, agent: str, parent: Path, homes: object, **more: object) -> Capture:
        assert (agent, homes) == ("alder", {self.harness: self.home})
        allow = more["allow"]
        assert callable(allow)
        allow(SESSION, self.transcript)
        copy = parent / f"slimemold-fork-{len(self.captures)}" / session_capture.COPY_NAME
        copy.parent.mkdir(mode=0o700)
        copy.write_text("{}\n")
        copy.chmod(0o400)
        self.captures.append(copy)
        self.during_capture()
        return Capture(SESSION, copy, "ab" * 32, 3, THROUGH, self.captured_provider)

    def start(
        self, receipt: Receipt, options: Options, env: Mapping[str, str]
    ) -> dict[str, object]:
        self.starts.append((receipt, options))
        mark = f"{len(self.starts):032x}"
        home_var = (
            "PI_CODING_AGENT_DIR"
            if self.harness == "pi"
            else "CODEX_HOME"
            if self.harness == "codex"
            else "CLAUDE_CONFIG_DIR"
        )
        pane = PaneStart(str(self.home), str(self.cwd), (self.harness,), (), home_var)
        record = ForkRecord(receipt.digest, str(SOCKET), (1, 2), "7 8", mark, pane)
        path = fork_start.record_path(self.folder, receipt)
        path.write_text(json.dumps(record.fields()))
        path.chmod(0o600)
        name = f"fork-alder-{len(self.starts)}"
        self.running[mark] = ForkPane("%5", 50, name, dead=self.gives_up)
        if self.gives_up:
            raise fork_start.failed_start()
        return {"tmux_session": name}

    def open(self, *, new: bool = False, hold: Stop | None = None) -> Opened:
        def look() -> Original:
            if hold is not None:
                raise hold
            return self.original

        edges = Edges(self.root, self.env, lambda *a, **k: None, self.said.append, lambda: self.now)  # type: ignore[arg-type]
        return fork_attach.open_fork("alder", self.tools, edges, look, new=new)

    def refused(self, *, new: bool = False, hold: Stop | None = None) -> tuple[int, str]:
        with pytest.raises(Stop) as caught:
            self.open(new=new, hold=hold)
        assert not any(path.exists() for path in self.captures)
        return caught.value.code, str(caught.value)

    def answers(self, *modes: str) -> None:
        (self.bins / "mode").write_text("\n".join(modes))

    def verifies(self, **plan: object) -> None:
        (self.bins / "verify").write_text(json.dumps(plan))

    def excludes(self, **plan: object) -> None:
        (self.bins / "exclusions").write_text(json.dumps(plan))

    def pids(self) -> list[int]:
        found = self.bins / "pids"
        return json.loads(found.read_text()) if found.exists() else []

    def calls(self) -> list[dict[str, object]]:
        calls = self.bins / "calls"
        return (
            [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        )

    def exclusion_calls(self) -> list[dict[str, object]]:
        calls = self.bins / "exclusions-calls"
        return (
            [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        )

    def all_calls(self) -> list[dict[str, object]]:
        calls = self.bins / "all-calls"
        return (
            [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        )


@pytest.fixture
def orchard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Orchard:
    return Orchard(tmp_path.resolve(), monkeypatch)


@pytest.fixture
def pi_orchard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Orchard:
    return Orchard(tmp_path.resolve(), monkeypatch, harness="pi")


def test_a_fork_is_made_beside_the_original_with_its_role_model_and_effort(
    orchard: Orchard,
) -> None:
    opened = orchard.open()

    [(receipt, options)] = orchard.starts
    assert (receipt.model, receipt.home, receipt.cwd) == (MODEL, orchard.home, orchard.cwd)
    assert (options.original, options.effort, options.socket) == ("alder", "high", SOCKET)
    assert options.config == orchard.launcher
    assert opened.place == (str(SOCKET), "=fork-alder-1")
    assert opened.tmux == str(orchard.bins / "tmux")
    assert not orchard.captures[0].parent.exists()


def test_the_notice_follows_the_role_and_says_who_is_at_the_terminal(orchard: Orchard) -> None:
    orchard.open()

    notice = orchard.starts[0][1].notice
    order = [
        "You keep the {orchard}.",
        'You are a fork: a copy of the session "alder"',
        'Your name towards other agents is "alder-fork-1".',
        "A person opened this fork and sits at this terminal. Ask them directly",
        "Rules for working unattended do not apply here.",
        "Workers, reminders and messages of alder are not yours.",
    ]
    places = [notice.find(text) for text in order]
    assert places == sorted(places)
    assert places[0] == 0


def test_the_age_of_the_copy_is_said_to_the_person_and_to_the_fork(orchard: Orchard) -> None:
    opened = orchard.open()

    at = datetime.fromisoformat(THROUGH).astimezone().strftime("%Y-%m-%d %H:%M")
    age = f"The copy ends with the turn completed at {at}, 25 min ago."
    assert opened.line == f"Fork fork-alder-1 of alder. {age}"
    message = orchard.starts[0][1].message
    assert age in message
    assert 'fork "alder-fork-1" of "alder"' in message


@pytest.mark.parametrize(
    ("minutes", "said"),
    [(0, "under a minute ago"), (1, "1 min ago"), (119, "119 min ago"), (120, "2 h ago")],
)
def test_the_age_is_given_in_minutes_and_then_in_hours(minutes: int, said: str) -> None:
    at = datetime.fromisoformat(THROUGH).timestamp()
    assert fork_attach.age(THROUGH, at + minutes * 60).endswith(f", {said}.")


def test_a_turn_without_a_time_is_said_to_have_none() -> None:
    assert fork_attach.age(None, NOW) == "The time of its last completed turn is unknown."


def test_ringleader_gets_the_sealed_copy_and_finds_the_launchers_claude_first(
    orchard: Orchard,
) -> None:
    orchard.open()

    [call] = orchard.calls()
    given = call["given"]
    assert isinstance(given, dict)
    assert call["action"] == "fork-checkpoint"
    assert call["copies"] == [session_capture.COPY_NAME]
    assert (given["--source-id"], given["--source-sha256"]) == (SESSION, "ab" * 32)
    assert (given["--destination-model"], given["--verified"]) == (
        MODEL,
        str(orchard.tools.verified),
    )
    assert call["path"] == f"{orchard.first}:/usr/bin:/bin"


def test_the_same_command_returns_to_the_running_fork(orchard: Orchard) -> None:
    first = orchard.open()
    orchard.now += 3600

    again = orchard.open()

    made = datetime.fromtimestamp(NOW).astimezone().strftime("%Y-%m-%d %H:%M")
    assert (again.place, again.tmux) == (first.place, first.tmux)
    assert (
        again.line == f"Back in fork fork-alder-1 of alder made at {made}. --new makes another one."
    )
    assert (len(orchard.starts), len(orchard.captures)) == (1, 1)


def test_new_makes_another_and_the_command_then_returns_to_the_newest(orchard: Orchard) -> None:
    orchard.open()
    orchard.now += 60

    second = orchard.open(new=True)

    assert second.place == (str(SOCKET), "=fork-alder-2")
    assert orchard.open().place == second.place
    del orchard.running[f"{2:032x}"]
    assert orchard.open().place == (str(SOCKET), "=fork-alder-1")
    assert len(orchard.starts) == 2


def test_a_fork_that_ended_is_forgotten_and_a_new_one_made(orchard: Orchard) -> None:
    orchard.open()
    orchard.running.clear()
    [ended] = orchard.folder.glob("*.source")

    assert orchard.open().place == (str(SOCKET), "=fork-alder-2")
    assert not ended.exists()


def test_a_fork_that_did_not_start_is_shown_and_not_copied_again(orchard: Orchard) -> None:
    orchard.gives_up = True

    first = orchard.refused()

    assert f"`tmux -S {SOCKET} attach -t fork-alder-1` shows why" in first[1]
    assert orchard.refused() == first
    assert (len(orchard.captures), len(orchard.starts)) == (1, 1)

    orchard.gives_up = False
    assert orchard.open(new=True).place[1] == "=fork-alder-2"
    assert orchard.open().place[1] == "=fork-alder-2"


def test_after_a_failed_start_was_closed_the_command_makes_a_new_fork(orchard: Orchard) -> None:
    orchard.gives_up = True
    orchard.refused()
    orchard.running.clear()
    orchard.gives_up = False

    assert orchard.open().place[1] == "=fork-alder-2"


def test_a_failed_second_fork_does_not_hide_the_first(orchard: Orchard) -> None:
    orchard.open()
    orchard.now += 60
    orchard.gives_up = True
    orchard.refused(new=True)

    assert orchard.open().place[1] == "=fork-alder-1"


def test_the_fork_of_another_agent_is_not_returned(orchard: Orchard) -> None:
    orchard.open()
    path = next(orchard.folder.glob("*.source"))
    path.write_text(json.dumps({"schema_version": 1, "agent": "birch", "made": NOW}))
    path.chmod(0o600)

    assert orchard.open().place == (str(SOCKET), "=fork-alder-2")


def test_two_calls_at_the_same_moment_give_one_fork(orchard: Orchard) -> None:
    entered, go_on = threading.Event(), threading.Event()

    def wait() -> None:
        entered.set()
        assert go_on.wait(10)

    orchard.during_capture = wait
    places: list[tuple[str, str]] = []
    calls = [threading.Thread(target=lambda: places.append(orchard.open().place)) for _ in "ab"]
    with pytest.MonkeyPatch.context() as patch:
        # Only the main thread may set signal handlers.
        patch.setattr(fork_attach, "interruptible", nullcontext)
        calls[0].start()
        assert entered.wait(10)
        calls[1].start()
        go_on.set()
        for call in calls:
            call.join(20)
    assert places == [(str(SOCKET), "=fork-alder-1")] * 2
    assert len(orchard.starts) == 1


def test_a_call_that_waits_too_long_for_another_is_refused(
    orchard: Orchard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_attach, "LOCK_SECONDS", 0.05)
    directory = fork_start.private_directory(orchard.root)

    with fork_start.file_lock(directory / fork_attach.LOCK, 0):
        code, reason = orchard.refused()

    assert (code, "another fork is being made" in reason) == (attach_start.REFUSED, True)


def test_a_hold_stops_a_new_fork_and_not_the_way_back(orchard: Orchard) -> None:
    hold = Stop(attach_start.PAUSED, "starts are still paused")
    assert orchard.refused(hold=hold) == (attach_start.PAUSED, "starts are still paused")
    assert orchard.captures == []

    first = orchard.open()

    assert orchard.open(hold=hold).place == first.place
    assert orchard.refused(new=True, hold=hold)[0] == attach_start.PAUSED


def test_an_earlier_fork_that_cannot_be_checked_is_not_doubled_unasked(
    orchard: Orchard, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchard.open()

    def silent(record: ForkRecord, env: Mapping[str, str]) -> ForkPane | None:
        raise ValueError("tmux did not answer")

    monkeypatch.setattr(fork_start, "pane_of", silent)

    code, reason = orchard.refused()

    assert (code, "--new makes another one" in reason) == (attach_start.REFUSED, True)
    assert orchard.open(new=True).place == (str(SOCKET), "=fork-alder-2")


def test_an_answer_that_was_lost_is_asked_for_again(orchard: Orchard) -> None:
    orchard.answers("answer lost")

    orchard.open()

    first, second = orchard.calls()
    assert [first["action"], second["action"]] == ["fork-checkpoint", "fork-checkpoint-discard"]
    assert orchard.starts[0][0].operation == second["given"]["--operation-id"]  # type: ignore[index]


@pytest.mark.parametrize(
    ("mode", "code", "said"),
    [
        ("no answer", attach_start.FAILED, "Ringleader gave no usable answer; try again"),
        ("source_changed", attach_start.REFUSED, "refused the copy (source_changed): the reason"),
    ],
)
def test_a_copy_ringleader_does_not_make_is_discarded_and_explained(
    orchard: Orchard, mode: str, code: int, said: str
) -> None:
    orchard.answers(mode)

    refused = orchard.refused()

    assert (refused[0], said in refused[1]) == (code, True)
    made, dropped = orchard.calls()
    assert dropped["action"] == "fork-checkpoint-discard"
    assert made["given"]["--operation-id"] == dropped["given"]["--operation-id"]  # type: ignore[index]
    assert orchard.starts == []


def test_a_verified_version_runs_no_check(orchard: Orchard) -> None:
    orchard.open()

    assert [call["action"] for call in orchard.calls()] == ["fork-checkpoint"]
    assert orchard.said == ["slimemold attach: copying the conversation of alder"]


@pytest.mark.parametrize("code", ["unsupported_writer", "writer_changed"])
def test_an_unverified_version_is_checked_once_and_retried_with_a_new_operation(
    orchard: Orchard, code: str
) -> None:
    orchard.env["CALLER_ONLY"] = "outside"
    orchard.answers(code, "created")

    opened = orchard.open()

    assert opened.place == (str(SOCKET), "=fork-alder-1")
    assert orchard.said == [
        "slimemold attach: copying the conversation of alder",
        "slimemold attach: verifying Claude Code with Ringleader",
    ]
    first, dropped, check, second = orchard.calls()
    assert [first["action"], dropped["action"], check["action"], second["action"]] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
    ]
    assert first["given"]["--operation-id"] == dropped["given"]["--operation-id"]  # type: ignore[index]
    assert first["given"]["--operation-id"] != second["given"]["--operation-id"]  # type: ignore[index]
    assert check["argv"] == [
        "--verify-conversion",
        "claude",
        "--verified",
        str(orchard.tools.verified),
    ]
    assert check["path"] == f"{orchard.first}:/usr/bin:/bin"
    assert check["caller"] is None
    assert second["copies"] == [session_capture.COPY_NAME]
    assert len(orchard.captures) == 1
    assert not orchard.captures[0].parent.exists()


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (
            {
                "returncode": 1,
                "stdout": (
                    "verifying claude with /bin/claude (offline, about a minute)...\n"
                    "✖ claude: self-verification failed: bad version (evidence kept at /tmp/e)\n"
                ),
            },
            "claude: self-verification failed: bad version (evidence kept at /tmp/e)",
        ),
        (
            {"returncode": 1, "stdout": "- claude: claude is not installed; skipped\n"},
            "claude: claude is not installed; skipped",
        ),
        (
            {"returncode": 2, "stdout": "rl: No self-verification harness for claude\n"},
            "No self-verification harness for claude",
        ),
        (
            {
                "returncode": 1,
                "stdout": "verifying claude with /bin/claude (offline, about a minute)...\n",
                "stderr": "Traceback (most recent call last):\nRuntimeError: boom\n",
            },
            "RuntimeError: boom",
        ),
        (
            {
                "returncode": 1,
                "stdout": "verifying claude with /bin/claude (offline, about a minute)...\n",
            },
            "exited with status 1",
        ),
        (
            {
                "returncode": 1,
                "stdout": "unexpected failure line\n",
            },
            "unexpected failure line",
        ),
    ],
)
def test_a_failed_check_stops_with_its_reason_and_repeat_command(
    orchard: Orchard, plan: dict[str, object], expected: str
) -> None:
    orchard.answers("unsupported_writer", "created")
    orchard.verifies(**plan)

    code, reason = orchard.refused()

    assert (code, "\n" not in reason, expected in reason) == (attach_start.REFUSED, True, True)
    command = shlex.split(reason.split("`")[1])
    assert command == [
        "env",
        f"PATH={orchard.first}:/usr/bin:/bin",
        str(orchard.program),
        "doctor",
        "--verify-conversion",
        "claude",
        "--verified",
        str(orchard.tools.verified),
    ]
    assert [call["action"] for call in orchard.calls()] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
    ]
    assert orchard.starts == []


def process_state(pid: int) -> str:
    """The state `ps` shows for a process, or nothing once it has ended.

    An orphan stays a zombie until launchd or init reaps it, which a busy machine can delay, so it
    counts as ended. A zombie of this process does not: the code under test has to reap it.
    """
    shown = subprocess.run(
        ["/bin/ps", "-o", "ppid=,stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert not shown.stderr, shown.stderr
    if not shown.stdout.strip():
        return ""
    parent, state = shown.stdout.split()
    return "" if state.startswith("Z") and int(parent) != os.getpid() else state


def assert_gone(pids: list[int]) -> None:
    deadline = time.monotonic() + 15.0
    left = {pid: process_state(pid) for pid in pids}
    while any(left.values()) and time.monotonic() < deadline:
        time.sleep(0.05)
        left = {pid: process_state(pid) for pid in pids}
    assert not any(left.values()), left


def test_a_check_that_times_out_is_ended_and_never_forks(
    orchard: Orchard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_attach, "VERIFY_SECONDS", 0.6)
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 0.05), (signal.SIGTERM, 0.05)))
    orchard.answers("unsupported_writer", "created")
    orchard.verifies(sleep=60, grandchild=True, stubborn=True)

    code, reason = orchard.refused()

    assert (code, "\n" not in reason, "timed out after 0.6s" in reason) == (
        attach_start.REFUSED,
        True,
        True,
    )
    command = shlex.split(reason.split("`")[1])
    assert command[:3] == ["env", f"PATH={orchard.first}:/usr/bin:/bin", str(orchard.program)]
    assert command[-2:] == ["--verified", str(orchard.tools.verified)]
    assert [call["action"] for call in orchard.calls()] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
    ]
    assert len(orchard.pids()) == 2
    assert_gone(orchard.pids())
    assert orchard.starts == []


@pytest.mark.parametrize("second_code", ["unsupported_writer", "writer_changed", "source_changed"])
def test_a_second_refusal_stops_without_checking_again(orchard: Orchard, second_code: str) -> None:
    orchard.answers("unsupported_writer", second_code)

    code, reason = orchard.refused()

    assert (code, reason) == (
        attach_start.REFUSED,
        f"Ringleader refused the copy ({second_code}): the reason",
    )
    first, dropped_first, check, second, dropped_second = orchard.calls()
    assert [call["action"] for call in (first, dropped_first, check, second, dropped_second)] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
        "fork-checkpoint-discard",
    ]
    assert first["given"]["--operation-id"] != second["given"]["--operation-id"]  # type: ignore[index]
    assert second["given"]["--operation-id"] == dropped_second["given"]["--operation-id"]  # type: ignore[index]
    assert orchard.starts == []


@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_an_interrupted_check_ends_its_processes_and_leaves_no_copy(
    orchard: Orchard, ending: signal.Signals
) -> None:
    before = signal.getsignal(ending)
    orchard.answers("unsupported_writer", "created")
    orchard.verifies(signal=ending.value, sleep=60, grandchild=True)

    code, _ = orchard.refused()

    assert code == attach_start.INTERRUPTED
    assert [call["action"] for call in orchard.calls()] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
    ]
    assert len(orchard.pids()) == 2
    assert_gone(orchard.pids())
    assert signal.getsignal(ending) == before
    assert orchard.starts == []


def test_a_launch_that_cannot_work_is_refused_before_anything_is_copied(
    orchard: Orchard, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object) -> str:
        raise Refused("launcher_unusable", "a secret is missing")

    monkeypatch.setattr(fork_start, "launch_path", refuse)

    assert orchard.refused() == (attach_start.REFUSED, "a secret is missing")
    assert orchard.captures == []


def test_a_missing_ringleader_is_named_before_anything_is_copied(orchard: Orchard) -> None:
    orchard.program.unlink()

    code, reason = orchard.refused()

    assert (code, "Ringleader (rl) was not found" in reason) == (attach_start.REFUSED, True)
    assert "`ringleader` under [fork]" in reason
    assert orchard.captures == []


def test_a_missing_launcher_file_names_the_setting(orchard: Orchard) -> None:
    orchard.launcher.unlink()

    code, reason = orchard.refused()

    assert (code, "launcher_file" in reason) == (attach_start.REFUSED, True)


def test_a_missing_role_is_refused_before_anything_is_copied(orchard: Orchard) -> None:
    orchard.prompt.unlink()

    code, reason = orchard.refused()

    assert (code, str(orchard.prompt) in reason) == (attach_start.REFUSED, True)
    assert orchard.captures == []


@pytest.mark.parametrize(
    ("reason", "advice"),
    [
        (Reason.NOT_RUNNING, "start it with `slimemold attach alder`"),
        (
            Reason.NOT_CLAUDE,
            (
                "its config names another harness than its running session; "
                "try again after its next restart"
            ),
        ),
        (Reason.NO_COMPLETED_TURN, "try again once it has answered for the first time"),
        (Reason.TOO_LARGE, "over 128 MiB cannot be forked"),
    ],
)
def test_a_conversation_that_cannot_be_copied_says_what_to_do(
    orchard: Orchard, reason: Reason, advice: str
) -> None:
    def refuse() -> None:
        orchard.captures.pop().parent.rename(orchard.root / "moved")
        raise session_capture.Refused(reason)

    orchard.during_capture = refuse

    code, said = orchard.refused()

    assert (code, said.startswith(reason.value), advice in said) == (2, True, True)
    assert orchard.calls() == []


def test_a_copy_left_by_a_killed_call_is_removed_by_the_next(orchard: Orchard) -> None:
    left = fork_start.private_directory(orchard.root) / "captures/slimemold-fork-left"
    left.mkdir(parents=True)
    (left / session_capture.COPY_NAME).touch(mode=0o400)

    orchard.open()

    assert not left.exists()


@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_an_interrupted_call_leaves_no_copy_and_drops_the_operation(
    orchard: Orchard, ending: signal.Signals
) -> None:
    before = signal.getsignal(ending)
    stop = f"import signal, time; os.kill(os.getppid(), {ending.value}); time.sleep(20)"
    program = orchard.program.read_text()
    orchard.program.write_text(
        program.replace("def receipt", f"if action == 'fork-checkpoint':\n    {stop}\ndef receipt")
    )

    code, _ = orchard.refused()

    made, dropped = orchard.calls()
    assert (code, dropped["action"]) == (attach_start.INTERRUPTED, "fork-checkpoint-discard")
    assert made["given"]["--operation-id"] == dropped["given"]["--operation-id"]  # type: ignore[index]
    assert signal.getsignal(ending) == before
    assert orchard.starts == []


@pytest.mark.parametrize(
    ("refusal", "code"),
    [
        ("paused", attach_start.PAUSED),
        ("start_unavailable", attach_start.UNAVAILABLE),
        ("start_failed", attach_start.FAILED),
        ("launcher_unusable", attach_start.REFUSED),
    ],
)
def test_a_refused_start_keeps_its_reason(
    orchard: Orchard, monkeypatch: pytest.MonkeyPatch, refusal: str, code: int
) -> None:
    def refuse(*args: object) -> dict[str, object]:
        raise Refused(refusal, "the reason")

    monkeypatch.setattr(fork_start, "start", refuse)

    assert orchard.refused() == (code, "the reason")


def entry(path: Path, text: str) -> Path:
    config = path / "bellhop.toml"
    config.write_text(f"[agents.alder]\n{text}\n")
    return config


@pytest.mark.parametrize(
    "start",
    [
        pytest.param('"/bin/start"', id="wrapper"),
        pytest.param(
            '"/bin/slimemold", "launch", "--config", "/l.toml", "claude"', id="built-in-launcher"
        ),
    ],
)
def test_the_original_is_read_from_its_bellhop_entry(tmp_path: Path, start: str) -> None:
    command = f'[{start}, "claude-opus-5-6", "high", "/prompts/alder.md"]'
    config = entry(tmp_path, f'harness = "claude"\ncwd = "/work"\ncommand = {command}')

    assert fork_attach.original("alder", config) == Original(
        "alder", "claude-opus-5-6", "high", Path("/prompts/alder.md"), Path("/work")
    )


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (
            'harness = "antigravity"',
            "it runs on antigravity, and only agents on Claude Code, Codex and Pi can be forked",
        ),
        ('harness = "claude"', "has no usable start command; run slimemold sync"),
        ('harness = "claude"\ncwd = "/w"\ncommand = ["/s", "m"]', "no usable start command"),
        ('harness = "claude"\ncwd = "/w"\ncommand = ["/s", "m", "warp", "/p"]', "Claude's: warp"),
        ('harness = "pi"', "has no usable start command; run slimemold sync"),
        (
            'harness = "pi"\ncwd = "/w"\ncommand = ["/s", "no-slash", "high", "/p"]',
            "no usable start command",
        ),
        (
            'harness = "pi"\ncwd = "/w"\ncommand = ["/s", "/model", "high", "/p"]',
            "no usable start command",
        ),
        (
            'harness = "pi"\ncwd = "/w"\ncommand = ["/s", "openrouter/", "high", "/p"]',
            "no usable start command",
        ),
        (
            'harness = "pi"\ncwd = "/w"\ncommand = ["/s", "openrouter/bad model", "high", "/p"]',
            "no usable start command",
        ),
        (
            'harness = "pi"\ncwd = "/w"\ncommand = ["/s", "openrouter/anthropic/claude-opus-5-6", "warp", "/p"]',
            "Pi's: warp",
        ),
    ],
)
def test_an_entry_that_cannot_be_forked_is_refused(tmp_path: Path, text: str, said: str) -> None:
    with pytest.raises(Stop) as caught:
        fork_attach.original("alder", entry(tmp_path, text))

    assert (caught.value.code, said in str(caught.value)) == (attach_start.REFUSED, True)


@pytest.mark.parametrize("effort", ["off", "minimal", "low", "medium", "high", "xhigh", "max"])
def test_a_pi_original_splits_on_first_slash_and_accepts_pi_efforts(
    tmp_path: Path, effort: str
) -> None:
    command = f'["/bin/fleet-pi", "openrouter/anthropic/claude-opus-5-6:free", "{effort}", "/prompts/alder.md"]'
    config = entry(tmp_path, f'harness = "pi"\ncwd = "/work"\ncommand = {command}')

    assert fork_attach.original("alder", config) == Original(
        "alder",
        "anthropic/claude-opus-5-6:free",
        effort,
        Path("/prompts/alder.md"),
        Path("/work"),
        "pi",
        "openrouter",
    )


def test_a_pi_fork_runs_through_capture_ringleader_and_start(pi_orchard: Orchard) -> None:
    opened = pi_orchard.open()

    [(receipt, options)] = pi_orchard.starts
    assert (receipt.harness, receipt.provider, receipt.model, receipt.home, receipt.cwd) == (
        "pi",
        PI_PROVIDER,
        PI_MODEL,
        pi_orchard.home,
        pi_orchard.cwd,
    )
    assert (options.original, options.effort, options.socket) == ("alder", "high", SOCKET)
    assert opened.place == (str(SOCKET), "=fork-alder-1")
    assert pi_orchard.said == ["slimemold attach: copying the conversation of alder"]
    at = datetime.fromisoformat(THROUGH).astimezone().strftime("%Y-%m-%d %H:%M")
    assert (
        opened.line
        == f"Fork fork-alder-1 of alder. The copy ends with the turn completed at {at}, 25 min ago."
    )
    assert not pi_orchard.captures[0].parent.exists()

    [call] = pi_orchard.calls()
    given = call["given"]
    assert isinstance(given, dict)
    assert call["action"] == "fork-checkpoint"
    assert (
        given["--source-agent"],
        given["--destination-provider"],
        given["--destination-model"],
        given["--source-id"],
    ) == ("pi", PI_PROVIDER, PI_MODEL, SESSION)
    assert call["path"] == f"{pi_orchard.first}:/usr/bin:/bin"
    assert [c["action"] for c in pi_orchard.all_calls()] == ["exclusions", "fork-checkpoint"]


def test_a_pi_fork_returns_to_running_and_new_makes_another(pi_orchard: Orchard) -> None:
    first = pi_orchard.open()
    pi_orchard.now += 3600

    again = pi_orchard.open()

    made = datetime.fromtimestamp(NOW).astimezone().strftime("%Y-%m-%d %H:%M")
    assert (again.place, again.tmux) == (first.place, first.tmux)
    assert (
        again.line == f"Back in fork fork-alder-1 of alder made at {made}. --new makes another one."
    )
    assert (len(pi_orchard.starts), len(pi_orchard.captures)) == (1, 1)

    second = pi_orchard.open(new=True)
    assert second.place == (str(SOCKET), "=fork-alder-2")
    assert pi_orchard.open().place == second.place
    assert len(pi_orchard.starts) == 2


def test_a_missing_pi_table_in_launcher_file_is_refused(pi_orchard: Orchard) -> None:
    pi_orchard.launcher.write_text(f'[claude]\nhome = "{pi_orchard.root / "c"}"\n')

    code, reason = pi_orchard.refused()

    assert (code, "has no [pi] table" in reason) == (attach_start.REFUSED, True)
    assert pi_orchard.captures == []


@pytest.mark.parametrize("code", ["unsupported_writer", "writer_changed"])
def test_an_unverified_pi_is_checked_once_and_retried_with_a_new_operation(
    pi_orchard: Orchard, code: str
) -> None:
    pi_orchard.answers(code, "created")

    opened = pi_orchard.open()

    assert opened.place == (str(SOCKET), "=fork-alder-1")
    assert pi_orchard.said == [
        "slimemold attach: copying the conversation of alder",
        "slimemold attach: verifying Pi with Ringleader",
    ]
    first, dropped, check, second = pi_orchard.calls()
    assert [first["action"], dropped["action"], check["action"], second["action"]] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
    ]
    assert first["given"]["--operation-id"] == dropped["given"]["--operation-id"]  # type: ignore[index]
    assert first["given"]["--operation-id"] != second["given"]["--operation-id"]  # type: ignore[index]
    assert check["argv"] == [
        "--verify-conversion",
        "pi",
        "--verified",
        str(pi_orchard.tools.verified),
    ]
    assert check["path"] == f"{pi_orchard.first}:/usr/bin:/bin"
    assert not pi_orchard.captures[0].parent.exists()


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (
            {
                "returncode": 1,
                "stdout": (
                    "verifying pi with /bin/pi (offline, about a minute)...\n"
                    "✖ pi: self-verification failed: node is not on PATH\n"
                ),
            },
            "pi: self-verification failed: node is not on PATH",
        ),
    ],
)
def test_a_failed_pi_verification_names_pi_and_passes_node_missing_reason(
    pi_orchard: Orchard, plan: dict[str, object], expected: str
) -> None:
    pi_orchard.answers("unsupported_writer", "created")
    pi_orchard.verifies(**plan)

    code, reason = pi_orchard.refused()

    assert code == attach_start.REFUSED
    assert "installed Pi" in reason
    assert "Claude" not in reason
    assert expected in reason
    command = shlex.split(reason.split("`")[1])
    assert command == [
        "env",
        f"PATH={pi_orchard.first}:/usr/bin:/bin",
        str(pi_orchard.program),
        "doctor",
        "--verify-conversion",
        "pi",
        "--verified",
        str(pi_orchard.tools.verified),
    ]
    assert pi_orchard.starts == []


def test_a_pi_verification_timeout_names_pi_and_cleans_up(
    pi_orchard: Orchard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_attach, "VERIFY_SECONDS", 0.6)
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 0.05), (signal.SIGTERM, 0.05)))
    pi_orchard.answers("unsupported_writer", "created")
    pi_orchard.verifies(sleep=60, grandchild=True, stubborn=True)

    code, reason = pi_orchard.refused()

    assert code == attach_start.REFUSED
    assert "installed Pi timed out after 0.6s" in reason
    assert "Claude" not in reason
    assert len(pi_orchard.pids()) == 2
    assert_gone(pi_orchard.pids())


def test_a_second_pi_refusal_stops_without_checking_again(pi_orchard: Orchard) -> None:
    pi_orchard.answers("unsupported_writer", "writer_changed")

    code, reason = pi_orchard.refused()

    assert (code, reason) == (
        attach_start.REFUSED,
        "Ringleader refused the copy (writer_changed): the reason",
    )
    assert [c["action"] for c in pi_orchard.calls()] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
        "fork-checkpoint-discard",
    ]


@pytest.mark.parametrize(
    ("reason", "advice"),
    [
        (Reason.NOT_RUNNING, "start it with `slimemold attach alder`"),
        (
            Reason.NOT_PI,
            (
                "its config names another harness than its running session; "
                "try again after its next restart"
            ),
        ),
        (Reason.UNVERIFIED, "hooklinesinker and Bellhop"),
        (Reason.REPORTER_PROBLEMS, "try again shortly"),
        (Reason.TRANSCRIPT_PATH, "it can be forked again after its next restart"),
        (Reason.UNREADABLE_ROW, "it can be forked again after its next restart"),
        (Reason.BROKEN_CHAIN, "it can be forked again after its next restart"),
        (
            Reason.NO_COMPLETED_TURN,
            "it has not answered yet, or its session file is gone",
        ),
        (Reason.TOO_LARGE, "a conversation over 128 MiB cannot be forked"),
        (Reason.SESSION_CHANGED, "try again"),
        (Reason.TRANSCRIPT_CHANGED, "try again"),
        (Reason.COPY_FAILED, "try again"),
        (Reason.DESTINATION, "writable directory outside every harness home"),
    ],
)
def test_every_pi_capture_refusal_gives_advice_and_leaves_nothing(
    pi_orchard: Orchard, reason: Reason, advice: str
) -> None:
    def refuse() -> None:
        pi_orchard.captures.pop().parent.rename(pi_orchard.root / "moved")
        raise session_capture.Refused(reason)

    pi_orchard.during_capture = refuse

    code, said = pi_orchard.refused()

    assert (code, said.startswith(reason.value), advice in said) == (
        attach_start.REFUSED,
        True,
        True,
    )
    assert "slimemold restart" not in said
    assert pi_orchard.calls() == []


@pytest.mark.parametrize(
    ("configured", "running", "expected_reason"),
    [
        ("claude", "pi", Reason.NOT_CLAUDE),
        ("pi", "claude", Reason.NOT_PI),
    ],
    ids=["claude-config-pi-running", "pi-config-claude-running"],
)
def test_config_and_running_harness_mismatch_both_ways_gives_restart_advice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
    running: str,
    expected_reason: Reason,
) -> None:
    root = tmp_path.resolve()
    bins, transcript, tools, edges, orig = _real_capture_setup(root, monkeypatch, configured, False)
    _ = (bins, transcript)
    place = "-S /srv/tmux/fleet alder:%1"
    db = root / "state/bellhop/bellhop.sqlite"
    db.unlink()
    store(db, ("alder", running, SESSION, "live", place, 100, None, STARTED))

    with pytest.raises(Stop) as caught:
        fork_attach.open_fork("alder", tools, edges, lambda: orig, new=False)

    said = str(caught.value)
    assert caught.value.code == attach_start.REFUSED
    assert said.startswith(expected_reason.value)
    assert (
        "its config names another harness than its running session; "
        "try again after its next restart"
    ) in said
    assert "only agents on Claude Code and Pi" not in said


@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_an_interrupted_pi_fork_leaves_no_copy_and_discards(
    pi_orchard: Orchard, ending: signal.Signals
) -> None:
    before = signal.getsignal(ending)
    stop = f"import signal, time; os.kill(os.getppid(), {ending.value}); time.sleep(20)"
    program = pi_orchard.program.read_text()
    pi_orchard.program.write_text(
        program.replace("def receipt", f"if action == 'fork-checkpoint':\n    {stop}\ndef receipt")
    )

    code, _ = pi_orchard.refused()

    made, dropped = pi_orchard.calls()
    assert (code, dropped["action"]) == (attach_start.INTERRUPTED, "fork-checkpoint-discard")
    assert made["given"]["--operation-id"] == dropped["given"]["--operation-id"]  # type: ignore[index]
    assert signal.getsignal(ending) == before
    assert pi_orchard.starts == []


def _make_orchard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str) -> Orchard:
    return Orchard(tmp_path.resolve(), monkeypatch, harness=harness)


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_exclusion_check_passes_expected_args_and_proceeds_when_not_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    expected_agent = "claude-code" if harness == "claude" else harness

    yard.open()

    [check] = yard.exclusion_calls()
    assert check["argv"] == [
        "exclusions",
        "--check",
        f"{expected_agent}:{SESSION}",
        "--path",
        str(yard.transcript),
        "--json",
    ]
    assert [c["action"] for c in yard.all_calls()] == ["exclusions", "fork-checkpoint"]


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_excluded_session_is_refused_with_its_own_text_and_copies_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.excludes(excluded=True)

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert "exclusion list" in reason
    assert yard.captures == []
    assert yard.calls() == []
    assert yard.starts == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
@pytest.mark.parametrize(
    "plan",
    [
        {"version": 2},
        {"version": True},
        {"kind": "other_kind"},
        {"excluded": 1},
        {"excluded": "false"},
        {"session": f"pi:{'0' * 8}-0000-4000-8000-000000000000"},
        {"session": f"claude:{SESSION}"},
        {"stdout": "not json\n"},
        {"stdout": "[]\n"},
        {"stdout": json.dumps({"version": 1, "kind": "session_exclusion_check"})},
    ],
    ids=[
        "version-2",
        "version-bool",
        "wrong-kind",
        "excluded-int",
        "excluded-str",
        "wrong-session-id",
        "wrong-agent-prefix",
        "not-json",
        "json-list",
        "missing-fields",
    ],
)
def test_malformed_or_mismatched_exclusion_answer_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, plan: dict[str, object]
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.excludes(**plan)

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert "nothing was opened" in reason
    assert yard.captures == []
    assert yard.calls() == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_exclusion_exit_2_without_check_in_help_proceeds_for_older_ringleader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.excludes(
        returncode=2,
        help={"returncode": 0, "stdout": "usage: rl data exclusions [--forget] [--json]\n"},
    )

    opened = yard.open()

    assert opened.place == (str(SOCKET), "=fork-alder-1")
    first, second = yard.exclusion_calls()
    assert "--check" in first["argv"]  # type: ignore[operator]
    assert second["argv"] == ["exclusions", "--help"]
    assert [c["action"] for c in yard.all_calls()] == [
        "exclusions",
        "exclusions",
        "fork-checkpoint",
    ]


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
@pytest.mark.parametrize(
    "help_plan",
    [
        {"returncode": 0, "stdout": "usage: rl data exclusions [--check AGENT:ID] [--json]\n"},
        {"returncode": 1, "stdout": "usage: rl data exclusions [--forget]\n"},
        {"returncode": 2, "stderr": "rl: unknown command 'exclusions'\n"},
    ],
    ids=["has-check-flag", "help-exit-1", "help-exit-2"],
)
def test_exclusion_exit_2_refuses_when_check_exists_or_help_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, help_plan: dict[str, object]
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.excludes(returncode=2, help=help_plan)

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert "nothing was opened" in reason
    assert yard.captures == []
    assert yard.calls() == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_exclusion_exit_2_help_timeout_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    monkeypatch.setattr(fork_attach, "EXCLUSIONS_SECONDS", 0.3)
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.excludes(returncode=2, help={"sleep": 10})

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert "nothing was opened" in reason
    assert yard.captures == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (
            {
                "returncode": 1,
                "stdout": json.dumps(
                    {"version": 1, "kind": "error", "message": "exclusion list is unreadable"}
                ),
            },
            "exclusion list is unreadable",
        ),
        ({"returncode": 1, "stdout": "not json\n"}, "nothing was opened"),
        ({"returncode": 3, "stdout": ""}, "nothing was opened"),
    ],
    ids=["exit-1-error-doc", "exit-1-plain", "exit-3"],
)
def test_exclusion_other_exit_codes_refuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    plan: dict[str, object],
    expected: str,
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.excludes(**plan)

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert expected in reason
    assert yard.captures == []
    assert yard.calls() == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_exclusion_check_timeout_kills_process_group_and_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    monkeypatch.setattr(fork_attach, "EXCLUSIONS_SECONDS", 0.5)
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 0.05), (signal.SIGTERM, 0.05)))
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.excludes(sleep=60, grandchild=True, stubborn=True)

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert "timed out after 0.5s" in reason
    assert len(yard.pids()) == 2
    assert_gone(yard.pids())
    assert yard.captures == []
    assert yard.calls() == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_exclusion_check_interrupted_kills_process_group_and_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, ending: signal.Signals
) -> None:
    before = signal.getsignal(ending)
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.excludes(signal=ending.value, sleep=60, grandchild=True)

    code, _ = yard.refused()

    assert code == attach_start.INTERRUPTED
    assert len(yard.pids()) == 2
    assert_gone(yard.pids())
    assert signal.getsignal(ending) == before
    assert yard.captures == []
    assert yard.calls() == []


@pytest.mark.parametrize(
    ("grandchild_ignore", "expected_signals"),
    [
        ([], [signal.SIGINT]),
        ([signal.SIGINT.value], [signal.SIGINT, signal.SIGTERM]),
        (
            [signal.SIGINT.value, signal.SIGTERM.value],
            [signal.SIGINT, signal.SIGTERM, signal.SIGKILL],
        ),
    ],
    ids=["responsive-grandchild", "grandchild-ignores-sigint", "grandchild-ignores-int-and-term"],
)
def test_exclusion_check_interrupted_stops_grandchild_after_parent_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    grandchild_ignore: list[int],
    expected_signals: list[signal.Signals],
) -> None:
    seen_signals: list[signal.Signals] = []

    def record_signal(pid: int, sig: signal.Signals) -> bool:
        seen_signals.append(sig)
        return signal_unreaped_group(pid, sig)

    monkeypatch.setattr(fork_attach, "signal_unreaped_group", record_signal)
    yard = _make_orchard(tmp_path, monkeypatch, "pi")
    ready = tmp_path / "grandchild.ready"
    done = tmp_path / "grandchild.done"
    yard.excludes(
        signal=signal.SIGTERM.value,
        sleep=60,
        grandchild=True,
        grandchild_ignore=grandchild_ignore,
        grandchild_ready=str(ready),
        grandchild_done=str(done),
    )

    code, _ = yard.refused()

    assert code == attach_start.INTERRUPTED
    assert ready.exists()
    assert len(yard.pids()) == 2
    assert_gone(yard.pids())
    assert seen_signals == expected_signals
    assert not done.exists()
    assert yard.captures == []
    assert yard.calls() == []
    assert yard.starts == []


@pytest.mark.parametrize(
    ("grandchild_ignore", "startup_delay", "expected_signals"),
    [
        ([], 0.0, [signal.SIGINT]),
        ([signal.SIGINT.value], 0.0, [signal.SIGINT, signal.SIGTERM]),
        ([signal.SIGINT.value], 1.15, [signal.SIGINT, signal.SIGTERM]),
        (
            [signal.SIGINT.value, signal.SIGTERM.value],
            0.0,
            [signal.SIGINT, signal.SIGTERM, signal.SIGKILL],
        ),
    ],
    ids=[
        "responsive-grandchild",
        "grandchild-ignores-sigint",
        "grandchild-ignores-sigint-delayed-startup",
        "grandchild-ignores-int-and-term",
    ],
)
def test_exclusion_check_timeout_stops_grandchild_after_parent_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    grandchild_ignore: list[int],
    startup_delay: float,
    expected_signals: list[signal.Signals],
) -> None:
    monkeypatch.setattr(fork_attach, "EXCLUSIONS_SECONDS", 0.3)
    seen_signals: list[signal.Signals] = []

    def record_signal(pid: int, sig: signal.Signals) -> bool:
        seen_signals.append(sig)
        return signal_unreaped_group(pid, sig)

    monkeypatch.setattr(fork_attach, "signal_unreaped_group", record_signal)
    yard = _make_orchard(tmp_path, monkeypatch, "pi")
    ready = tmp_path / "grandchild.ready"
    done = tmp_path / "grandchild.done"
    real_communicate = subprocess.Popen.communicate
    synchronized_pids: list[int] = []

    def synced_communicate(
        self: subprocess.Popen[bytes],
        input: bytes | None = None,
        timeout: float | None = None,
    ) -> tuple[bytes, bytes]:
        if (
            isinstance(self.args, (list, tuple))
            and str(yard.program) in self.args
            and "exclusions" in self.args
            and "--check" in self.args
        ):
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline:
                assert self.poll() is None, "check process exited before grandchild became ready"
                time.sleep(0.01)
            assert ready.exists(), "grandchild did not reach readiness barrier"
            synchronized_pids.append(self.pid)
        return real_communicate(self, input=input, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", synced_communicate)
    yard.excludes(
        sleep=60,
        grandchild=True,
        grandchild_ignore=grandchild_ignore,
        grandchild_startup_delay=startup_delay,
        grandchild_ready=str(ready),
        grandchild_done=str(done),
    )

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert "timed out after 0.3s" in reason
    assert ready.exists()
    assert len(yard.pids()) == 2
    assert synchronized_pids == [yard.pids()[0]]
    assert_gone(yard.pids())
    assert seen_signals == expected_signals
    assert not done.exists()
    assert yard.captures == []
    assert yard.calls() == []
    assert yard.starts == []


def _cleanup_spawned(spawned: list[subprocess.Popen[bytes]]) -> None:
    for proc in spawned:
        if proc.returncode is None:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            with suppress(ChildProcessError, subprocess.TimeoutExpired):
                proc.wait(timeout=5.0)
        for stream in (proc.stdout, proc.stderr, proc.stdin):
            if stream is not None:
                with suppress(OSError):
                    stream.close()


def _is_spawn_target(args: tuple[object, ...], target: str) -> bool:
    return (
        bool(args) and isinstance(args[0], (list, tuple)) and bool(args[0]) and args[0][0] == target
    )


@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ringleader_run_stops_child_when_interrupted_before_popen_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: signal.Signals
) -> None:
    before = signal.getsignal(ending)
    seen_signals: list[signal.Signals] = []
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def record_signal(pid: int, sig: signal.Signals) -> bool:
        seen_signals.append(sig)
        return signal_unreaped_group(pid, sig)

    class SignalingPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            if _is_spawn_target(args, sys.executable) and not spawned:
                spawned.append(self)
                assert self.poll() is None
                os.kill(os.getpid(), ending)

    rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(fork_attach, "signal_unreaped_group", record_signal)
            patch.setattr(subprocess, "Popen", SignalingPopen)
            with pytest.raises(fork_attach.Interrupted), fork_attach.interruptible():
                rl._run((sys.executable, "-I", "-c", "import time; time.sleep(60)"), timeout=15.0)
        assert len(spawned) == 1
        assert spawned[0].returncode is not None
        assert_gone([spawned[0].pid])
        assert seen_signals == [signal.SIGINT]
        assert signal.getsignal(ending) == before
    finally:
        _cleanup_spawned(spawned)


@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ringleader_run_stops_child_when_interrupted_between_popen_return_and_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: signal.Signals
) -> None:
    before = signal.getsignal(ending)
    seen_signals: list[signal.Signals] = []
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen
    fired = False
    old_trace = sys.gettrace()

    def record_signal(pid: int, sig: signal.Signals) -> bool:
        seen_signals.append(sig)
        return signal_unreaped_group(pid, sig)

    def wrapped_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        if _is_spawn_target(args, sys.executable) and not spawned:
            spawned.append(proc)
        return proc

    def trace(frame: object, event: str, arg: object) -> Callable[..., object] | None:
        nonlocal fired
        if (
            not fired
            and event == "return"
            and getattr(frame, "f_code", None) is wrapped_popen.__code__
            and spawned
        ):
            fired = True
            os.kill(os.getpid(), ending)
            return None
        return trace if not fired else None

    rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(fork_attach, "signal_unreaped_group", record_signal)
            patch.setattr(subprocess, "Popen", wrapped_popen)
            sys.settrace(trace)  # type: ignore[arg-type]
            try:
                with pytest.raises(fork_attach.Interrupted), fork_attach.interruptible():
                    rl._run(
                        (sys.executable, "-I", "-c", "import time; time.sleep(60)"), timeout=15.0
                    )
            finally:
                sys.settrace(old_trace)
        assert fired
        assert len(spawned) == 1
        assert spawned[0].returncode is not None
        assert_gone([spawned[0].pid])
        assert seen_signals == [signal.SIGINT]
        assert signal.getsignal(ending) == before
    finally:
        _cleanup_spawned(spawned)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_ringleader_run_child_inherits_normal_signals_and_reacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals
) -> None:
    parent_mask = sorted(signal.pthread_sigmask(signal.SIG_BLOCK, ()))
    ready = tmp_path / f"ready-{sig.value}"
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen
    real_communicate = subprocess.Popen.communicate

    def capture_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        if _is_spawn_target(args, sys.executable) and not spawned:
            spawned.append(proc)
        return proc

    def signal_when_ready(
        self: subprocess.Popen[bytes], input: bytes | None = None, timeout: float | None = None
    ) -> tuple[bytes, bytes]:
        if spawned and self is spawned[0]:
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline:
                assert self.poll() is None
                time.sleep(0.01)
            assert ready.exists()
            os.kill(self.pid, sig)
        return real_communicate(self, input=input, timeout=timeout)

    child_code = (
        "import json, signal, time; from pathlib import Path; "
        "print(json.dumps({"
        "'mask': sorted(signal.pthread_sigmask(signal.SIG_BLOCK, ())), "
        "'int_default': signal.getsignal(signal.SIGINT) is signal.default_int_handler, "
        "'hup_default': signal.getsignal(signal.SIGHUP) == signal.SIG_DFL, "
        "'term_default': signal.getsignal(signal.SIGTERM) == signal.SIG_DFL"
        "}), flush=True); "
        f"Path({str(ready)!r}).write_text('ready')\n"
        "while True:\n"
        "    time.sleep(0.05)"
    )
    rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", capture_popen)
            patch.setattr(real_popen, "communicate", signal_when_ready)
            with fork_attach.interruptible():
                result = rl._run((sys.executable, "-I", "-c", child_code), timeout=15.0)
        assert json.loads(result.stdout) == {
            "mask": parent_mask,
            "int_default": True,
            "hup_default": True,
            "term_default": True,
        }
        assert result.returncode == -sig.value
        assert len(spawned) == 1
        assert_gone([spawned[0].pid])
    finally:
        _cleanup_spawned(spawned)


def test_ringleader_run_delivers_deferred_signal_when_child_exits_quickly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = signal.getsignal(signal.SIGTERM)
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    class SignalingPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            if _is_spawn_target(args, sys.executable) and not spawned:
                spawned.append(self)
                os.kill(os.getpid(), signal.SIGTERM)

    rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", SignalingPopen)
            with pytest.raises(fork_attach.Interrupted), fork_attach.interruptible():
                rl._run((sys.executable, "-I", "-c", "pass"), timeout=10.0)
        assert len(spawned) == 1
        assert spawned[0].returncode is not None
        assert_gone([spawned[0].pid])
        assert signal.getsignal(signal.SIGTERM) == before
    finally:
        _cleanup_spawned(spawned)


def test_ringleader_run_popen_failure_preserves_error_and_replays_noted_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped: list[object] = []
    monkeypatch.setattr(fork_attach, "stop_process_group", stopped.append)
    rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, {"PATH": os.defpath})
    missing = str(tmp_path / "does-not-exist")
    before = signal.getsignal(signal.SIGTERM)

    with pytest.raises(FileNotFoundError), fork_attach.interruptible():
        rl._run((missing,), timeout=10.0)
    assert stopped == []
    assert signal.getsignal(signal.SIGTERM) == before

    def failing_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        os.kill(os.getpid(), signal.SIGTERM)
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(subprocess, "Popen", failing_popen)
    with pytest.raises(fork_attach.Interrupted) as exc_info, fork_attach.interruptible():
        rl._run((missing,), timeout=10.0)
    assert isinstance(exc_info.value.__context__, FileNotFoundError)
    assert stopped == []
    assert signal.getsignal(signal.SIGTERM) == before


def _write_fake_rl(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake-rl"
    script.write_text(f"#!{sys.executable} -I\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


@pytest.mark.parametrize("action", ["fork-checkpoint", "fork-checkpoint-discard"])
@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ringleader_ask_status_kills_child_when_interrupted_before_popen_returns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    ending: signal.Signals,
) -> None:
    before = signal.getsignal(ending)
    program = _write_fake_rl(tmp_path, "import time; time.sleep(60)")
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    class SignalingPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            if _is_spawn_target(args, program) and not spawned:
                spawned.append(self)
                assert self.poll() is None
                os.kill(os.getpid(), ending)

    rl = fork_attach.Ringleader(program, tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", SignalingPopen)
            with pytest.raises(fork_attach.Interrupted), fork_attach.interruptible():
                rl.ask_status(action, "op-123", timeout=15.0)
        assert len(spawned) == 1
        assert spawned[0].returncode == -signal.SIGKILL.value
        assert_gone([spawned[0].pid])
        assert signal.getsignal(ending) == before
    finally:
        _cleanup_spawned(spawned)


@pytest.mark.parametrize("action", ["fork-checkpoint", "fork-checkpoint-discard"])
@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ringleader_ask_status_kills_child_when_interrupted_between_popen_return_and_try(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    ending: signal.Signals,
) -> None:
    before = signal.getsignal(ending)
    program = _write_fake_rl(tmp_path, "import time; time.sleep(60)")
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen
    fired = False
    old_trace = sys.gettrace()

    def wrapped_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        if _is_spawn_target(args, program) and not spawned:
            spawned.append(proc)
        return proc

    def trace(frame: object, event: str, arg: object) -> Callable[..., object] | None:
        nonlocal fired
        if (
            not fired
            and event == "return"
            and getattr(frame, "f_code", None) is wrapped_popen.__code__
            and spawned
        ):
            fired = True
            os.kill(os.getpid(), ending)
            return None
        return trace if not fired else None

    rl = fork_attach.Ringleader(program, tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", wrapped_popen)
            sys.settrace(trace)  # type: ignore[arg-type]
            try:
                with pytest.raises(fork_attach.Interrupted), fork_attach.interruptible():
                    rl.ask_status(action, "op-123", timeout=15.0)
            finally:
                sys.settrace(old_trace)
        assert fired
        assert len(spawned) == 1
        assert spawned[0].returncode == -signal.SIGKILL.value
        assert_gone([spawned[0].pid])
        assert signal.getsignal(ending) == before
    finally:
        _cleanup_spawned(spawned)


def test_ringleader_ask_status_kills_child_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _write_fake_rl(tmp_path, "import time; time.sleep(60)")
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def capture_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        if _is_spawn_target(args, program) and not spawned:
            spawned.append(proc)
        return proc

    rl = fork_attach.Ringleader(program, tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        monkeypatch.setattr(subprocess, "Popen", capture_popen)
        with pytest.raises(subprocess.TimeoutExpired) as exc_info:
            rl.ask_status("fork-checkpoint", "op-123", timeout=0.1)
        assert exc_info.value.timeout == 0.1
        assert exc_info.value.cmd[0] == program
        assert len(spawned) == 1
        assert spawned[0].returncode == -signal.SIGKILL.value
        assert_gone([spawned[0].pid])
    finally:
        _cleanup_spawned(spawned)


def _grandchild_rl_script(stop_fifo: Path) -> str:
    grandchild_code = (
        "import os; "
        f"stopper = open({str(stop_fifo)!r}, 'rb'); "
        "print(os.getpid(), flush=True); "
        "stopper.read(1)"
    )
    return (
        "import subprocess, sys\n"
        f"gc = subprocess.Popen([sys.executable, '-I', '-c', {grandchild_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)\n"
        "assert gc.stdout is not None\n"
        "print(gc.stdout.readline().decode().strip(), flush=True)\n"
        "gc.wait()\n"
    )


def _read_pid_from_stdout(proc: subprocess.Popen[bytes]) -> int:
    assert proc.stdout is not None
    readable, _, _ = select.select([proc.stdout], [], [], 10.0)
    assert readable, "stand-in child did not report its grandchild PID"
    return int(proc.stdout.readline().decode().strip())


@pytest.mark.parametrize("send_signal", [True, False], ids=["interrupt", "timeout"])
def test_ringleader_ask_status_kills_grandchild_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, send_signal: bool
) -> None:
    before = signal.getsignal(signal.SIGTERM)
    stop_fifo = tmp_path / "stop.fifo"
    os.mkfifo(stop_fifo)
    stop_fd = os.open(stop_fifo, os.O_RDWR)
    program = _write_fake_rl(tmp_path, _grandchild_rl_script(stop_fifo))
    spawned: list[subprocess.Popen[bytes]] = []
    grandchild_pids: list[int] = []
    real_popen = subprocess.Popen
    real_communicate = subprocess.Popen.communicate

    def capture_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        if _is_spawn_target(args, program) and not spawned:
            spawned.append(proc)
        return proc

    def wait_for_grandchild_then_act(
        self: subprocess.Popen[bytes], input: bytes | None = None, timeout: float | None = None
    ) -> tuple[bytes, bytes]:
        if spawned and self is spawned[0]:
            grandchild_pids.append(_read_pid_from_stdout(self))
            if send_signal:
                os.kill(os.getpid(), signal.SIGTERM)
        return real_communicate(self, input=input, timeout=timeout)

    rl = fork_attach.Ringleader(program, tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", capture_popen)
            patch.setattr(real_popen, "communicate", wait_for_grandchild_then_act)
            if send_signal:
                with pytest.raises(fork_attach.Interrupted), fork_attach.interruptible():
                    rl.ask_status("fork-checkpoint", "op-123", timeout=15.0)
            else:
                with pytest.raises(subprocess.TimeoutExpired):
                    rl.ask_status("fork-checkpoint", "op-123", timeout=0.3)
        assert len(spawned) == 1
        assert len(grandchild_pids) == 1
        assert spawned[0].returncode == -signal.SIGKILL.value
        assert_gone([spawned[0].pid, grandchild_pids[0]])
        assert signal.getsignal(signal.SIGTERM) == before
    finally:
        try:
            _cleanup_spawned(spawned)
        finally:
            os.close(stop_fd)


def test_ringleader_ask_status_delivers_deferred_signal_when_child_exits_quickly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = signal.getsignal(signal.SIGTERM)
    program = _write_fake_rl(tmp_path, "pass")
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    class SignalingPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            if _is_spawn_target(args, program) and not spawned:
                spawned.append(self)
                os.kill(os.getpid(), signal.SIGTERM)

    rl = fork_attach.Ringleader(program, tmp_path, tmp_path, {"PATH": os.defpath})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", SignalingPopen)
            with pytest.raises(fork_attach.Interrupted), fork_attach.interruptible():
                rl.ask_status("fork-checkpoint", "op-123", timeout=10.0)
        assert len(spawned) == 1
        assert spawned[0].returncode is not None
        assert_gone([spawned[0].pid])
        assert signal.getsignal(signal.SIGTERM) == before
    finally:
        _cleanup_spawned(spawned)


def test_ringleader_ask_status_popen_failure_preserves_error_and_replays_noted_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = str(tmp_path / "does-not-exist")
    rl = fork_attach.Ringleader(missing, tmp_path, tmp_path, {"PATH": os.defpath})
    before = signal.getsignal(signal.SIGTERM)

    with pytest.raises(FileNotFoundError), fork_attach.interruptible():
        rl.ask_status("fork-checkpoint", "op-123", timeout=10.0)
    assert signal.getsignal(signal.SIGTERM) == before

    def failing_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        os.kill(os.getpid(), signal.SIGTERM)
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(subprocess, "Popen", failing_popen)
    with pytest.raises(fork_attach.Interrupted) as exc_info, fork_attach.interruptible():
        rl.ask_status("fork-checkpoint", "op-123", timeout=10.0)
    assert isinstance(exc_info.value.__context__, FileNotFoundError)
    assert signal.getsignal(signal.SIGTERM) == before


def test_interrupted_fork_checkpoint_start_kills_child_and_discards(
    orchard: Orchard, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = signal.getsignal(signal.SIGTERM)
    program = orchard.program.read_text()
    orchard.program.write_text(
        program.replace(
            "def receipt",
            "if action == 'fork-checkpoint':\n    import time; time.sleep(60)\ndef receipt",
        )
    )
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    class SignalingPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            if (
                _is_spawn_target(args, str(orchard.program))
                and isinstance(args[0], (list, tuple))
                and "fork-checkpoint" in args[0]
                and not spawned
            ):
                spawned.append(self)
                assert self.poll() is None
                os.kill(os.getpid(), signal.SIGTERM)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", SignalingPopen)
            code, _ = orchard.refused()
        calls = orchard.calls()
        dropped = calls[-1]
        assert all(call["action"] == "fork-checkpoint" for call in calls[:-1])
        assert (code, dropped["action"]) == (attach_start.INTERRUPTED, "fork-checkpoint-discard")
        assert len(spawned) == 1
        spawned_argv = spawned[0].args
        assert isinstance(spawned_argv, (list, tuple))
        op_id = spawned_argv[spawned_argv.index("--operation-id") + 1]
        assert op_id == dropped["given"]["--operation-id"]  # type: ignore[index]
        assert spawned[0].returncode == -signal.SIGKILL.value
        assert_gone([spawned[0].pid])
        assert signal.getsignal(signal.SIGTERM) == before
        assert orchard.starts == []
    finally:
        _cleanup_spawned(spawned)


def test_stop_process_group_kills_grandchild_even_when_direct_child_already_exited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 0.2), (signal.SIGTERM, 0.2)))
    ready = tmp_path / "ready"
    done = tmp_path / "done"
    pid_file = tmp_path / "grandchild.pid"
    child_code = (
        "import os, signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGINT, signal.SIG_IGN); "
        f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        f"Path({str(ready)!r}).write_text('ready'); "
        "time.sleep(10); "
        f"Path({str(done)!r}).write_text('done')"
    )
    parent_code = (
        f"import subprocess, sys, time; from pathlib import Path; "
        f"subprocess.Popen([sys.executable, '-I', '-c', {child_code!r}]); "
        f"ready = Path({str(ready)!r}); "
        "deadline = time.monotonic() + 10.0\n"
        "while not ready.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
    )
    with subprocess.Popen(
        [sys.executable, "-I", "-c", parent_code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        try:
            deadline = time.monotonic() + 10.0
            while (
                os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert ready.exists()
            assert process.returncode is None
            grandchild_pid = int(pid_file.read_text())

            fork_attach.stop_process_group(process)

            assert process.returncode == 0
            assert_gone([process.pid, grandchild_pid])
            assert not done.exists()
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def test_stop_process_group_never_signals_already_reaped_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with subprocess.Popen(
        [sys.executable, "-I", "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        process.wait()
        sent: list[tuple[int, signal.Signals]] = []

        def record_signal(pid: int, sig: signal.Signals) -> bool:
            sent.append((pid, sig))
            return True

        monkeypatch.setattr(fork_attach, "signal_unreaped_group", record_signal)

        fork_attach.stop_process_group(process)

        assert sent == []


def test_stop_process_group_never_signals_when_waitid_reports_ownership_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with subprocess.Popen(
        [sys.executable, "-I", "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        process.wait()
        try:
            process.returncode = None
            sent: list[tuple[int, signal.Signals]] = []

            def record_signal(pid: int, sig: signal.Signals) -> bool:
                sent.append((pid, sig))
                return True

            monkeypatch.setattr(fork_attach, "signal_unreaped_group", record_signal)

            fork_attach.stop_process_group(process)

            assert sent == []
        finally:
            process.returncode = 0


def test_other_members_alive_non_darwin_uses_process_table_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [10.0]
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "killpg", lambda _pid, _sig: None)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def make_ps(stdout: str) -> Callable[..., subprocess.CompletedProcess[str]]:
        def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(["/bin/ps"], 0, stdout=stdout, stderr="")

        return fake_run

    monkeypatch.setattr(subprocess, "run", make_ps("12345 12345\n12346 99999\n"))
    assert fork_attach._other_members_alive(12345, 10.2) is False

    monkeypatch.setattr(subprocess, "run", make_ps("12345 12345\n12346 12345\n"))
    assert fork_attach._other_members_alive(12345, 10.2) is True

    monkeypatch.setattr(subprocess, "run", make_ps(""))
    assert fork_attach._other_members_alive(12345, 10.2) is None

    monkeypatch.setattr(subprocess, "run", make_ps("not-a-pid\n"))
    assert fork_attach._other_members_alive(12345, 10.2) is None

    def fail_ps(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["/bin/ps"], 0.2)

    monkeypatch.setattr(subprocess, "run", fail_ps)
    assert fork_attach._other_members_alive(12345, 10.2) is None

    called = False

    def must_not_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        raise AssertionError("ps should not run when deadline is already spent")

    monkeypatch.setattr(subprocess, "run", must_not_run)
    assert fork_attach._other_members_alive(12345, 10.0) is None
    assert not called

    def raise_esrch(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", raise_esrch)
    assert fork_attach._other_members_alive(12345, 10.2) is False


def test_ringleader_run_handles_non_default_sigchld_and_restores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 0.2), (signal.SIGTERM, 0.2)))
    caller_pid = os.getpid()

    def custom_handler(_sig: int, _frame: object) -> None:
        return None

    for disposition in (signal.SIG_IGN, custom_handler):
        previous = signal.signal(signal.SIGCHLD, disposition)
        try:
            rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, dict(os.environ))
            tag = "ign" if disposition == signal.SIG_IGN else "custom"
            ready = tmp_path / f"ready-{tag}"
            done = tmp_path / f"done-{tag}"
            pid_file = tmp_path / f"grandchild-{tag}.pid"
            child_code = (
                "import os, signal, time; from pathlib import Path; "
                "signal.signal(signal.SIGINT, signal.SIG_IGN); "
                f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
                f"Path({str(ready)!r}).write_text('ready'); "
                "time.sleep(5); "
                f"Path({str(done)!r}).write_text('done')"
            )
            parent_code = (
                "import os, signal, subprocess, sys, time; from pathlib import Path; "
                f"subprocess.Popen([sys.executable, '-I', '-c', {child_code!r}]); "
                f"ready = Path({str(ready)!r}); "
                "deadline = time.monotonic() + 5.0\n"
                "while not ready.exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.01)\n"
                f"if ready.exists() and os.getppid() == {caller_pid}:\n"
                f"    os.kill({caller_pid}, signal.SIGTERM)\n"
                "    time.sleep(5)\n"
            )
            with pytest.raises(fork_attach.Interrupted), fork_attach.interruptible():
                rl._run((sys.executable, "-I", "-c", parent_code), timeout=15.0)
            assert ready.exists()
            assert_gone([int(pid_file.read_text())])
            assert not done.exists()
            assert signal.getsignal(signal.SIGCHLD) == disposition
        finally:
            signal.signal(signal.SIGCHLD, previous)


def test_ringleader_run_refuses_before_spawn_when_exclusive_reaping_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned: list[object] = []

    def fail_spawn(*args: object, **kwargs: object) -> object:
        spawned.append((args, kwargs))
        raise AssertionError("should not spawn when exclusive reaping cannot be established")

    monkeypatch.setattr(subprocess, "Popen", fail_spawn)
    previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    outcome: list[OSError] = []

    def run_in_worker_thread() -> None:
        rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, dict(os.environ))
        try:
            rl._run((sys.executable, "-I", "-c", "pass"), timeout=1.0)
        except OSError as exc:
            outcome.append(exc)

    try:
        worker = threading.Thread(target=run_in_worker_thread)
        worker.start()
        worker.join(timeout=5.0)
        assert not worker.is_alive()
        assert len(outcome) == 1
        assert isinstance(outcome[0], OSError)
        assert spawned == []
        assert signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGCHLD, previous)


def test_stop_process_group_refuses_signaling_when_sigchld_non_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def custom_handler(_sig: int, _frame: object) -> None:
        return None

    class FakeProcess:
        pid = 99997
        returncode: int | None = None

        def wait(self, timeout: float | None = None) -> int:
            raise AssertionError("wait should not be called when signaling is refused")

    for disposition in (signal.SIG_IGN, custom_handler):
        sent: list[tuple[int, signal.Signals]] = []

        def record_signal(
            pid: int, sig: signal.Signals, log: list[tuple[int, signal.Signals]] = sent
        ) -> bool:
            log.append((pid, sig))
            return True

        monkeypatch.setattr(fork_attach, "signal_unreaped_group", record_signal)
        previous = signal.signal(signal.SIGCHLD, disposition)
        try:
            fork_attach.stop_process_group(FakeProcess())  # type: ignore[arg-type]
            assert sent == []
        finally:
            signal.signal(signal.SIGCHLD, previous)


def test_ringleader_run_budgets_non_darwin_probes_and_preserves_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        now[0] += max(0.0, seconds)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "killpg", lambda _pid, _sig: None)
    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 2.0), (signal.SIGTERM, 1.0)))
    monkeypatch.setattr(fork_attach, "KILL_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(fork_attach, "_direct_child_exited", lambda _pid: True)
    seen_timeouts: list[float] = []

    def slow_ps(
        *args: object, timeout: float = 3.0, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        seen_timeouts.append(timeout)
        now[0] += timeout
        raise subprocess.TimeoutExpired(["/bin/ps"], timeout)

    monkeypatch.setattr(subprocess, "run", slow_ps)
    events: list[tuple[signal.Signals, float]] = []

    def record_signal(_pid: int, sig: signal.Signals) -> bool:
        events.append((sig, now[0]))
        return True

    monkeypatch.setattr(fork_attach, "signal_unreaped_group", record_signal)
    wait_timeouts: list[float | None] = []

    class FakeProcess:
        pid = 99996
        returncode: int | None = None
        stdout = None
        stderr = None
        stdin = None

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            raise subprocess.TimeoutExpired(["sample"], timeout or 1.0)

        def wait(self, timeout: float | None = None) -> int:
            wait_timeouts.append(timeout)
            self.returncode = -signal.SIGKILL
            return self.returncode

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, dict(os.environ))

    with pytest.raises(subprocess.TimeoutExpired):
        rl._run(("sample",), timeout=1.0)

    assert [sig for sig, _ in events] == [signal.SIGINT, signal.SIGTERM, signal.SIGKILL]
    assert events[0][1] == pytest.approx(0.05)
    assert events[1][1] == pytest.approx(2.0)
    assert events[2][1] == pytest.approx(3.0)
    assert now[0] == pytest.approx(4.0)
    assert wait_timeouts == [0.0]
    assert seen_timeouts == [
        pytest.approx(0.05),
        pytest.approx(1.95),
        pytest.approx(1.0),
        pytest.approx(1.0),
    ]


def test_ringleader_run_bounds_late_successful_non_darwin_ps_parse_to_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        now[0] += max(0.0, seconds)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "killpg", lambda _pid, _sig: None)
    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 2.0), (signal.SIGTERM, 1.0)))
    monkeypatch.setattr(fork_attach, "KILL_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(fork_attach, "_direct_child_exited", lambda _pid: True)
    populated = "99995 99995\n" + "".join(f"{1000 + i} {1000 + i}\n" for i in range(600))
    real_parse = fork_attach._parse_pid_pgid
    parsed_rows = 0

    def slow_parse(line: str) -> tuple[int, int] | None:
        nonlocal parsed_rows
        parsed_rows += 1
        now[0] += 0.0004
        return real_parse(line)

    def late_ps(
        *args: object, timeout: float = 3.0, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        now[0] += max(0.0, timeout - 0.02)
        return subprocess.CompletedProcess(["/bin/ps"], 0, stdout=populated, stderr="")

    monkeypatch.setattr(fork_attach, "_parse_pid_pgid", slow_parse)
    monkeypatch.setattr(subprocess, "run", late_ps)
    events: list[tuple[signal.Signals, float]] = []

    def record_signal(_pid: int, sig: signal.Signals) -> bool:
        events.append((sig, now[0]))
        return True

    monkeypatch.setattr(fork_attach, "signal_unreaped_group", record_signal)
    wait_timeouts: list[float | None] = []

    class FakeProcess:
        pid = 99995
        returncode: int | None = None
        stdout = None
        stderr = None
        stdin = None

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            raise subprocess.TimeoutExpired(["sample"], timeout or 1.0)

        def wait(self, timeout: float | None = None) -> int:
            wait_timeouts.append(timeout)
            self.returncode = -signal.SIGKILL
            return self.returncode

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, dict(os.environ))

    with pytest.raises(subprocess.TimeoutExpired):
        rl._run(("sample",), timeout=1.0)

    assert [sig for sig, _ in events] == [signal.SIGINT, signal.SIGTERM, signal.SIGKILL]
    assert events[0][1] == pytest.approx(0.05, abs=0.002)
    assert events[1][1] == pytest.approx(2.0, abs=0.002)
    assert events[2][1] == pytest.approx(3.0, abs=0.002)
    assert now[0] == pytest.approx(4.0, abs=0.002)
    assert wait_timeouts == [0.0]
    assert parsed_rows < 250


def test_stop_process_group_non_darwin_early_ps_confirms_member_then_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        now[0] += max(0.0, seconds)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "killpg", lambda _pid, _sig: None)
    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 2.0), (signal.SIGTERM, 1.0)))
    monkeypatch.setattr(fork_attach, "_direct_child_exited", lambda _pid: True)
    signals_sent: list[signal.Signals] = []

    def record_signal(_pid: int, sig: signal.Signals) -> bool:
        signals_sent.append(sig)
        return True

    def staged_ps(
        *args: object, timeout: float = 3.0, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        now[0] += 0.01
        if signal.SIGTERM in signals_sent:
            stdout = "99994 99994\n1 1\n"
        else:
            stdout = "99994 99994\n99999 99994\n1 1\n"
        return subprocess.CompletedProcess(["/bin/ps"], 0, stdout=stdout, stderr="")

    monkeypatch.setattr(fork_attach, "signal_unreaped_group", record_signal)
    monkeypatch.setattr(subprocess, "run", staged_ps)

    class FakeProcess:
        pid = 99994
        returncode: int | None = None

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = 0
            return 0

    proc = FakeProcess()
    fork_attach.stop_process_group(proc)  # type: ignore[arg-type]

    assert signals_sent == [signal.SIGINT, signal.SIGTERM]
    assert proc.returncode == 0
    assert now[0] == pytest.approx(2.01)


def test_ringleader_run_and_stop_process_group_bound_final_reap_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 0.05),))
    monkeypatch.setattr(fork_attach, "KILL_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(fork_attach, "REAP_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(fork_attach, "_direct_child_exited", lambda _pid: False)
    monkeypatch.setattr(fork_attach, "signal_unreaped_group", lambda _pid, _sig: True)
    wait_timeouts: list[float | None] = []
    closed: list[str] = []

    class FakeStream:
        def __init__(self, name: str) -> None:
            self._name = name

        def close(self) -> None:
            closed.append(self._name)

    class StuckProcess:
        pid = 99998
        returncode: int | None = None
        stdout = FakeStream("stdout")
        stderr = FakeStream("stderr")
        stdin = None

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            raise subprocess.TimeoutExpired(["sample"], timeout or 0.1)

        def wait(self, timeout: float | None = None) -> int:
            wait_timeouts.append(timeout)
            if timeout is None:
                raise AssertionError("unbounded wait called")
            raise subprocess.TimeoutExpired(["sample"], timeout)

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: StuckProcess())
    rl = fork_attach.Ringleader("sample", tmp_path, tmp_path, dict(os.environ))

    with pytest.raises(subprocess.TimeoutExpired):
        rl._run(("sample",), timeout=0.1)

    assert len(wait_timeouts) == 1
    assert wait_timeouts[0] is not None and 0.0 <= wait_timeouts[0] <= 0.05
    assert closed == ["stdout", "stderr"]


def _real_capture_setup(
    root: Path, monkeypatch: pytest.MonkeyPatch, harness: str, discover: bool
) -> tuple[Path, Path, Tools, Edges, Original]:
    home, cwd, bins, first = root / harness, root / "work", root / "bins", root / "first"
    for folder in (home, cwd, bins, first):
        folder.mkdir()
    if harness == "pi":
        transcript = home / "sessions" / pi_project_folder(cwd) / f"{PI_TIMESTAMP}_{SESSION}.jsonl"
        rows = [
            {"type": "session", "version": 3, "id": SESSION, "timestamp": THROUGH, "cwd": str(cwd)},
            {
                "type": "message",
                "id": "u1",
                "parentId": None,
                "timestamp": THROUGH,
                "message": {"role": "user", "content": "hi"},
            },
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "timestamp": THROUGH,
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "hello"}],
                },
            },
        ]
    else:
        transcript = home / "projects" / project_folder(cwd) / f"{SESSION}.jsonl"
        rows = [
            {
                "type": "assistant",
                "timestamp": THROUGH,
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "hello"}],
                },
            }
        ]
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("".join(json.dumps(r) + "\n" for r in rows))
    program, tmux = bins / "rl", bins / "tmux"
    program.write_text(f"#!{sys.executable} -I\n{RINGLEADER}")
    tmux.touch()
    for binary_path in (program, tmux):
        binary_path.chmod(0o700)
    (bins / "folder").write_text(project_folder(cwd))
    (bins / "pi-folder").write_text(pi_project_folder(cwd))
    launcher = root / "launcher.toml"
    launcher.write_text(f'path_first = ["{first}"]\n[{harness}]\nhome = "{home}"\n')
    launcher.chmod(0o600)
    prompt = root / "alder.md"
    prompt.write_text("You keep the orchard.\n")
    place = "-S /srv/tmux/fleet alder:%1"
    env = {
        "HOME": str(root),
        "XDG_STATE_HOME": str(root / "state"),
        "PATH": f"{bins}:/usr/bin:/bin",
    }
    store(
        root / "state/bellhop/bellhop.sqlite",
        ("alder", harness, SESSION, "live", place, 100, None, STARTED),
    )
    rec = record(
        harness,
        SESSION,
        running=True,
        remoteHost=None,
        process={"pid": 100, "startedAt": STARTED},
        tmux={"socket": "/srv/tmux/fleet", "sessionName": "alder", "pane": "%1"},
        session={"id": SESSION, "transcriptPath": None if discover else str(transcript)},
    )
    monkeypatch.setattr(session_capture, "processes", lambda: {100: Process(1, BEGAN, harness)})
    monkeypatch.setattr(fork_attach, "original_socket", lambda agent, env: SOCKET)
    monkeypatch.setattr(fork_start, "launch_path", lambda *a: f"{first}:/usr/bin:/bin")
    monkeypatch.setattr(fork_start, "reserve_fork_name", lambda *a, **k: "alder-fork-1")
    monkeypatch.setattr(fork_start, "start", lambda r, o, e: {"tmux_session": "fork-alder-1"})
    monkeypatch.setattr(fork_start, "pane_of", lambda r, e: None)
    orig = (
        Original("alder", PI_MODEL, "high", prompt, cwd, "pi", PI_PROVIDER)
        if harness == "pi"
        else Original("alder", MODEL, "high", prompt, cwd)
    )
    run_hls = lambda argv: subprocess.CompletedProcess(list(argv), 0, envelope(rec), "")  # noqa: E731
    tools = Tools("rl", root / "verified.json", launcher)
    edges = Edges(root, env, run_hls, lambda _: None, lambda: NOW)
    return bins, transcript, tools, edges, orig


@pytest.mark.parametrize(
    ("harness", "discover"),
    [("claude", False), ("pi", False), ("pi", True)],
    ids=["claude", "pi-reported", "pi-discovered"],
)
def test_exclusion_check_runs_before_transcript_file_is_opened_for_real_captures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, discover: bool
) -> None:
    root = tmp_path.resolve()
    bins, transcript, tools, edges, orig = _real_capture_setup(root, monkeypatch, harness, discover)
    real_open = session_capture.open_regular

    (bins / "exclusions").write_text(json.dumps({"excluded": True}))
    opened: list[Path] = []

    def spy_open(path: Path) -> object:
        opened.append(path)
        return real_open(path)

    monkeypatch.setattr(session_capture, "open_regular", spy_open)
    transcript.chmod(0o000)
    try:
        with pytest.raises(Stop) as caught:
            fork_attach.open_fork("alder", tools, edges, lambda: orig, new=False)
        assert (caught.value.code, "exclusion list" in str(caught.value)) == (
            attach_start.REFUSED,
            True,
        )
        assert opened == []
        assert list((fork_start.private_directory(root) / fork_attach.CAPTURES).iterdir()) == []
    finally:
        transcript.chmod(0o600)

    (bins / "exclusions").write_text(json.dumps({"excluded": False}))
    (bins / "exclusions-calls").unlink(missing_ok=True)
    order: list[str] = []
    real_check = fork_attach.Ringleader.check_excluded

    def spy_check(self: fork_attach.Ringleader, agent: str, sid: str, path: Path) -> None:
        order.append("check")
        real_check(self, agent, sid, path)

    def spy_open_order(path: Path) -> object:
        order.append("open")
        return real_open(path)

    monkeypatch.setattr(fork_attach.Ringleader, "check_excluded", spy_check)
    monkeypatch.setattr(session_capture, "open_regular", spy_open_order)

    result = fork_attach.open_fork("alder", tools, edges, lambda: orig, new=True)
    assert result.place == (str(SOCKET), "=fork-alder-1")
    assert order[:2] == ["check", "open"]
    [check_call] = [
        json.loads(line) for line in (bins / "exclusions-calls").read_text().splitlines()
    ]
    expected_agent = "claude-code" if harness == "claude" else "pi"
    assert check_call["argv"] == [
        "exclusions",
        "--check",
        f"{expected_agent}:{SESSION}",
        "--path",
        str(transcript),
        "--json",
    ]


@pytest.fixture
def codex_orchard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Orchard:
    return Orchard(tmp_path.resolve(), monkeypatch, harness="codex")


@pytest.mark.parametrize(
    "effort", ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
)
def test_a_codex_original_reads_model_and_effort_without_provider(
    tmp_path: Path, effort: str
) -> None:
    command = f'["/bin/fleet-codex", "{CODEX_MODEL}", "{effort}", "/prompts/alder.md"]'
    config = entry(tmp_path, f'harness = "codex"\ncwd = "/work"\ncommand = {command}')

    assert fork_attach.original("alder", config) == Original(
        "alder", CODEX_MODEL, effort, Path("/prompts/alder.md"), Path("/work"), "codex", ""
    )


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('harness = "codex"', "has no usable start command; run slimemold sync"),
        (
            'harness = "codex"\ncwd = "/w"\ncommand = ["/s", "", "high", "/p"]',
            "no usable start command",
        ),
        (
            'harness = "codex"\ncwd = "/w"\ncommand = ["/s", "bad model", "high", "/p"]',
            "no usable start command",
        ),
        (
            'harness = "codex"\ncwd = "/w"\ncommand = ["/s", "gpt-6.2-sol", "warp", "/p"]',
            "Codex's: warp",
        ),
        (
            'harness = "codex"\ncwd = "/w"\ncommand = ["/s", "gpt-6.2-sol", "persistent", "/p"]',
            "persistent, which is not allowed for a Codex fork",
        ),
        (
            'harness = "codex"\ncwd = "/w"\ncommand = ["/s", "gpt-6.2-sol", "high", "/p"]\nenv = "bad"',
            "no usable start command",
        ),
        (
            (
                'harness = "codex"\ncwd = "/w"\ncommand = ["/s", "gpt-6.2-sol", "high", "/p"]\n'
                "env = { CODEX_SQLITE_HOME = 42 }"
            ),
            "no usable start command",
        ),
    ],
)
def test_codex_original_refuses_bad_command_effort_or_env(
    tmp_path: Path, text: str, said: str
) -> None:
    with pytest.raises(Stop) as caught:
        fork_attach.original("alder", entry(tmp_path, text))

    assert (caught.value.code, said in str(caught.value)) == (attach_start.REFUSED, True)


def test_codex_original_records_codex_sqlite_home_from_bellhop_env(tmp_path: Path) -> None:
    other_db = str(tmp_path / "other-db")
    config = entry(
        tmp_path,
        (
            f'harness = "codex"\ncwd = "/work"\n'
            f'command = ["/bin/fleet-codex", "{CODEX_MODEL}", "high", "/prompts/alder.md"]\n'
            f'env = {{ CODEX_SQLITE_HOME = "{other_db}" }}'
        ),
    )

    assert fork_attach.original("alder", config) == Original(
        "alder",
        CODEX_MODEL,
        "high",
        Path("/prompts/alder.md"),
        Path("/work"),
        "codex",
        "",
        other_db,
    )


def test_a_codex_fork_runs_end_to_end_with_provider_from_capture(codex_orchard: Orchard) -> None:
    opened = codex_orchard.open()

    assert opened.place == (str(SOCKET), "=fork-alder-1")
    assert opened.line.startswith(
        "Fork fork-alder-1 of alder. The copy ends with the turn completed at "
    )
    assert opened.line.endswith(", 25 min ago.")
    assert codex_orchard.said == ["slimemold attach: copying the conversation of alder"]
    [call] = codex_orchard.calls()
    given = call["given"]
    assert isinstance(given, dict)
    assert given["--source-agent"] == "codex"
    assert given["--destination-provider"] == CODEX_PROVIDER
    assert given["--destination-model"] == CODEX_MODEL
    assert given["--destination-home"] == str(codex_orchard.home)
    assert given["--destination-cwd"] == str(codex_orchard.cwd)
    assert not codex_orchard.captures[0].parent.exists()
    [(receipt, options)] = codex_orchard.starts
    assert (receipt.harness, receipt.provider, receipt.model, options.effort) == (
        "codex",
        CODEX_PROVIDER,
        CODEX_MODEL,
        "high",
    )
    assert "You keep the {orchard}." in options.notice
    assert "You are a fork:" in options.notice
    assert 'Your name towards other agents is "alder-fork-1".' in options.notice


@pytest.mark.parametrize("bad_provider", [None, "", "bad provider"])
def test_a_codex_fork_refuses_missing_or_invalid_captured_provider(
    codex_orchard: Orchard, bad_provider: str | None
) -> None:
    codex_orchard.captured_provider = bad_provider

    code, reason = codex_orchard.refused()

    assert (code, codex_capture.MISSING_PROVIDER_MESSAGE in reason) == (attach_start.REFUSED, True)
    assert codex_orchard.calls() == []
    assert codex_orchard.starts == []


def test_coming_back_and_new_work_for_codex(codex_orchard: Orchard) -> None:
    first = codex_orchard.open()
    again = codex_orchard.open()
    assert again.place == first.place
    assert again.line.startswith("Back in fork fork-alder-1 of alder made at ")
    assert len(codex_orchard.starts) == 1

    codex_orchard.now += 60
    second = codex_orchard.open(new=True)
    assert second.place == (str(SOCKET), "=fork-alder-2")
    assert codex_orchard.open().place == second.place
    assert len(codex_orchard.starts) == 2


def test_a_missing_codex_table_in_launcher_file_is_refused(codex_orchard: Orchard) -> None:
    codex_orchard.launcher.write_text(f'[claude]\nhome = "{codex_orchard.root / "c"}"\n')

    code, reason = codex_orchard.refused()

    assert (code, "has no [codex] table" in reason) == (attach_start.REFUSED, True)
    assert codex_orchard.captures == []


@pytest.mark.parametrize("code", ["unsupported_writer", "writer_changed"])
def test_an_unverified_codex_is_checked_once_and_retried_with_a_new_operation(
    codex_orchard: Orchard, code: str
) -> None:
    codex_orchard.answers(code, "created")

    opened = codex_orchard.open()

    assert opened.place == (str(SOCKET), "=fork-alder-1")
    assert codex_orchard.said == [
        "slimemold attach: copying the conversation of alder",
        "slimemold attach: verifying Codex with Ringleader",
    ]
    first, dropped, check, second = codex_orchard.calls()
    assert [first["action"], dropped["action"], check["action"], second["action"]] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
    ]
    assert check["argv"] == [
        "--verify-conversion",
        "codex",
        "--verified",
        str(codex_orchard.tools.verified),
    ]
    assert first["given"]["--operation-id"] != second["given"]["--operation-id"]  # type: ignore[index]


def test_a_failed_codex_verification_names_codex_and_gives_repeat_command(
    codex_orchard: Orchard,
) -> None:
    codex_orchard.answers("unsupported_writer", "created")
    codex_orchard.verifies(
        returncode=1,
        stdout=(
            "verifying codex with /bin/codex (offline, about a minute)...\n"
            "✖ codex: self-verification failed: schema mismatch\n"
        ),
    )

    code, reason = codex_orchard.refused()

    assert code == attach_start.REFUSED
    assert "installed Codex" in reason
    assert "codex: self-verification failed: schema mismatch" in reason
    command = shlex.split(reason.split("`")[1])
    assert command == [
        "env",
        f"PATH={codex_orchard.first}:/usr/bin:/bin",
        str(codex_orchard.program),
        "doctor",
        "--verify-conversion",
        "codex",
        "--verified",
        str(codex_orchard.tools.verified),
    ]
    assert codex_orchard.starts == []


def test_a_codex_verification_timeout_names_codex_and_cleans_up(
    codex_orchard: Orchard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_attach, "VERIFY_SECONDS", 0.6)
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 0.05), (signal.SIGTERM, 0.05)))
    codex_orchard.answers("unsupported_writer", "created")
    codex_orchard.verifies(sleep=60, grandchild=True, stubborn=True)

    code, reason = codex_orchard.refused()

    assert code == attach_start.REFUSED
    assert "installed Codex timed out after 0.6s" in reason
    assert len(codex_orchard.pids()) == 2
    assert_gone(codex_orchard.pids())


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_verify_passing_with_warning_asks_again_and_succeeds_if_second_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.answers("unsupported_writer", "created")
    yard.verifies(
        returncode=0,
        stdout=(
            f"verifying {harness} with /bin/{harness} (offline, about a minute)...\n"
            f"✓ {harness} 1.0: verified; recorded in /x\n"
            f"! {harness}: non-blocking warning\n"
        ),
    )

    opened = yard.open()

    assert opened.place == (str(SOCKET), "=fork-alder-1")
    assert [c["action"] for c in yard.calls()] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
    ]


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_verify_passing_with_warning_shows_ringleader_reason_and_last_warning_if_second_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.answers("unsupported_writer", "unsupported_writer")
    yard.verifies(
        returncode=0,
        stdout=(
            f"verifying {harness} with /bin/{harness} (offline, about a minute)...\n"
            f"✓ {harness} 1.0: verified; recorded in /x\n"
            f"! {harness}: first warning\n"
            f"! {harness}: fork-checkpoint stays refused, its check did not pass: bad fork\n"
        ),
    )

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert "Ringleader refused the copy (unsupported_writer): the reason" in reason
    assert f"{harness}: fork-checkpoint stays refused, its check did not pass: bad fork" in reason
    assert "first warning" not in reason
    assert [c["action"] for c in yard.calls()] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
        "fork-checkpoint-discard",
    ]
    assert yard.starts == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_excluded_session_code_is_final_and_shows_exclusion_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = _make_orchard(tmp_path, monkeypatch, harness)
    yard.answers("excluded_session", "created")

    code, reason = yard.refused()

    assert code == attach_start.REFUSED
    assert reason == fork_attach.EXCLUDED_MESSAGE
    assert [c["action"] for c in yard.calls()] == ["fork-checkpoint", "fork-checkpoint-discard"]
    assert yard.starts == []


def test_excluded_session_after_verify_shows_exclusion_sentence_and_discards(
    codex_orchard: Orchard,
) -> None:
    codex_orchard.answers("unsupported_writer", "excluded_session")

    code, reason = codex_orchard.refused()

    assert code == attach_start.REFUSED
    assert reason == fork_attach.EXCLUDED_MESSAGE
    assert [c["action"] for c in codex_orchard.calls()] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
        "fork-checkpoint-discard",
    ]


@pytest.mark.parametrize("second_mode", ["already_created", "created"])
def test_registry_busy_repeats_once_with_same_operation_without_discarding(
    codex_orchard: Orchard, second_mode: str
) -> None:
    codex_orchard.answers("registry_busy", second_mode)

    opened = codex_orchard.open()

    assert opened.place == (str(SOCKET), "=fork-alder-1")
    first, second = codex_orchard.calls()
    assert [first["action"], second["action"]] == ["fork-checkpoint", "fork-checkpoint"]
    assert first["given"]["--operation-id"] == second["given"]["--operation-id"]  # type: ignore[index]
    assert first["given"]["--source-sha256"] == second["given"]["--source-sha256"]  # type: ignore[index]
    assert len(codex_orchard.captures) == 1
    assert not codex_orchard.captures[0].parent.exists()


def test_registry_busy_twice_discards_and_tells_person_to_run_again(codex_orchard: Orchard) -> None:
    codex_orchard.answers("registry_busy", "registry_busy", "created")

    code, reason = codex_orchard.refused()

    assert code == attach_start.REFUSED
    assert reason == fork_attach.BUSY_MESSAGE
    first, second, dropped = codex_orchard.calls()
    assert [first["action"], second["action"], dropped["action"]] == [
        "fork-checkpoint",
        "fork-checkpoint",
        "fork-checkpoint-discard",
    ]
    op = first["given"]["--operation-id"]  # type: ignore[index]
    assert second["given"]["--operation-id"] == op  # type: ignore[index]
    assert dropped["given"]["--operation-id"] == op  # type: ignore[index]
    assert codex_orchard.starts == []


def test_registry_busy_after_verify_repeats_once_and_can_succeed_or_refuse(
    codex_orchard: Orchard,
) -> None:
    codex_orchard.answers("unsupported_writer", "registry_busy", "already_created")
    opened = codex_orchard.open()
    assert opened.place == (str(SOCKET), "=fork-alder-1")
    calls = codex_orchard.calls()
    assert [c["action"] for c in calls] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
        "fork-checkpoint",
    ]
    assert calls[3]["given"]["--operation-id"] == calls[4]["given"]["--operation-id"]  # type: ignore[index]

    (codex_orchard.bins / "calls").unlink()
    codex_orchard.answers("unsupported_writer", "registry_busy", "registry_busy")
    code, reason = codex_orchard.refused(new=True)
    assert code == attach_start.REFUSED
    assert reason == fork_attach.BUSY_MESSAGE
    calls2 = codex_orchard.calls()
    assert [c["action"] for c in calls2] == [
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
        "fork-checkpoint",
        "fork-checkpoint-discard",
    ]
    assert calls2[3]["given"]["--operation-id"] == calls2[4]["given"]["--operation-id"]  # type: ignore[index]
    assert calls2[4]["given"]["--operation-id"] == calls2[5]["given"]["--operation-id"]  # type: ignore[index]


@pytest.mark.parametrize(
    ("refusal", "expected", "forbidden"),
    [
        (session_capture.Refused(Reason.NOT_RUNNING), "start it with `slimemold attach alder`", ""),
        (
            session_capture.Refused(Reason.NOT_CODEX),
            "its config names another harness than its running session",
            "",
        ),
        (
            session_capture.Refused(Reason.COMPRESSED_PART),
            "a fresh session after restarting it can be forked",
            "",
        ),
        (session_capture.Refused(Reason.UNVERIFIED), "hooklinesinker and Bellhop", ""),
        (session_capture.Refused(Reason.REPORTER_PROBLEMS), "try again shortly", ""),
        (
            session_capture.Refused(Reason.TRANSCRIPT_PATH),
            "it can be forked again after its next restart",
            "",
        ),
        (
            session_capture.Refused(
                Reason.TRANSCRIPT_PATH, message=codex_capture.SQLITE_HOME_MESSAGE
            ),
            "remove sqlite_home and unset CODEX_SQLITE_HOME",
            "after its next restart",
        ),
        (
            session_capture.Refused(Reason.TRANSCRIPT_PATH, message=codex_capture.NEWER_DB_MESSAGE),
            "update Slime Mold",
            "after its next restart",
        ),
        (
            session_capture.Refused(
                Reason.TRANSCRIPT_PATH, message=codex_capture.UNINITIALIZED_HOME_MESSAGE
            ),
            "start Codex in that home first",
            "after its next restart",
        ),
        (
            session_capture.Refused(Reason.UNREADABLE_ROW),
            "it can be forked again after its next restart",
            "",
        ),
        (
            session_capture.Refused(Reason.BROKEN_CHAIN),
            "it can be forked again after its next restart",
            "",
        ),
        (
            session_capture.Refused(Reason.NO_COMPLETED_TURN),
            "it has not answered yet, or its session file is gone",
            "",
        ),
        (
            session_capture.Refused(Reason.UNANSWERED_TOOL_CALL),
            "try again once it has finished a turn",
            "",
        ),
        (
            session_capture.Refused(Reason.TOO_LARGE),
            "a conversation over 128 MiB cannot be forked",
            "",
        ),
        (session_capture.Refused(Reason.SESSION_CHANGED), "try again", ""),
        (session_capture.Refused(Reason.TRANSCRIPT_CHANGED), "try again", ""),
        (session_capture.Refused(Reason.COPY_FAILED), "try again", ""),
        (
            session_capture.Refused(Reason.DESTINATION),
            "writable directory outside every harness home",
            "",
        ),
    ],
)
def test_every_codex_capture_refusal_gives_right_advice_and_leaves_nothing(
    codex_orchard: Orchard,
    refusal: session_capture.Refused,
    expected: str,
    forbidden: str,
) -> None:
    def fail(*_args: object, **_more: object) -> Capture:
        raise refusal

    codex_orchard.capture = fail  # type: ignore[method-assign]
    codex_orchard.during_capture = lambda: None
    codex_orchard.launcher.write_text(
        f'path_first = ["{codex_orchard.first}"]\n[codex]\nhome = "{codex_orchard.home}"\n'
    )
    codex_orchard.launcher.chmod(0o600)
    monkey_target = fork_attach.HARNESSES["codex"]
    orig_capture = monkey_target.capture_module.capture
    monkey_target.capture_module.capture = fail  # type: ignore[method-assign]
    try:
        code, reason = codex_orchard.refused()
    finally:
        monkey_target.capture_module.capture = orig_capture  # type: ignore[method-assign]

    assert code == attach_start.REFUSED
    assert expected in reason
    if forbidden:
        assert forbidden not in reason
    assert codex_orchard.calls() == []
    assert codex_orchard.starts == []


@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_interrupt_during_codex_ringleader_discards_and_cleans_copy(
    codex_orchard: Orchard, ending: signal.Signals
) -> None:
    before = signal.getsignal(ending)
    stop = f"os.kill(os.getppid(), {ending.value}); time.sleep(5)"
    program = codex_orchard.program.read_text()
    codex_orchard.program.write_text(
        program.replace("def receipt", f"if action == 'fork-checkpoint':\n    {stop}\ndef receipt")
    )

    code, _ = codex_orchard.refused()

    made, dropped = codex_orchard.calls()
    assert (code, dropped["action"]) == (attach_start.INTERRUPTED, "fork-checkpoint-discard")
    assert made["given"]["--operation-id"] == dropped["given"]["--operation-id"]  # type: ignore[index]
    assert signal.getsignal(ending) == before
    assert codex_orchard.starts == []


def test_xdg_data_home_is_passed_to_every_ringleader_call_including_discard(
    codex_orchard: Orchard,
) -> None:
    custom_xdg = str(codex_orchard.root / "custom-data")
    codex_orchard.env["XDG_DATA_HOME"] = custom_xdg
    codex_orchard.answers("unsupported_writer", "unsupported_writer")

    codex_orchard.refused()

    all_calls = codex_orchard.all_calls()
    assert [c["action"] for c in all_calls] == [
        "exclusions",
        "fork-checkpoint",
        "fork-checkpoint-discard",
        "doctor",
        "fork-checkpoint",
        "fork-checkpoint-discard",
    ]
    assert all(c["xdg_data_home"] == custom_xdg for c in all_calls)


def _real_codex_setup(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rows: list[dict[str, object]] | None = None,
    launcher_extra: str = "",
    sqlite_homes: tuple[str, str] = ("", ""),
) -> tuple[Path, Path, Tools, Edges, Original]:
    env_sqlite, bellhop_sqlite = sqlite_homes
    home, cwd, bins, first = root / "codex", root / "work", root / "bins", root / "first"
    for folder in (home, cwd, bins, first):
        folder.mkdir()
    transcript = home / "sessions/2026/12/26" / codex_rollout_filename(SESSION)
    transcript.parent.mkdir(parents=True, exist_ok=True)
    if rows is None:
        raw = CODEX_FINISHED.replace(b"01a2b1fb-c2a9-73d3-ac54-6cd9713db1bb", SESSION.encode())
        transcript.write_bytes(raw)
    else:
        transcript.write_bytes(codex_lines(*rows))
    init_codex_db(home / "state_5.sqlite", [(SESSION, str(transcript), CODEX_PROVIDER)])
    program, tmux = bins / "rl", bins / "tmux"
    program.write_text(f"#!{sys.executable} -I\n{RINGLEADER}")
    tmux.touch()
    for binary_path in (program, tmux):
        binary_path.chmod(0o700)
    (bins / "folder").write_text(project_folder(cwd))
    (bins / "pi-folder").write_text(pi_project_folder(cwd))
    launcher = root / "launcher.toml"
    launcher.write_text(f'path_first = ["{first}"]\n[codex]\nhome = "{home}"\n{launcher_extra}')
    launcher.chmod(0o600)
    prompt = root / "alder.md"
    prompt.write_text("You keep the orchard.\n")
    place = "-S /srv/tmux/fleet alder:%1"
    env = {
        "HOME": str(root),
        "XDG_STATE_HOME": str(root / "state"),
        "PATH": f"{bins}:/usr/bin:/bin",
        **({"CODEX_SQLITE_HOME": env_sqlite} if env_sqlite else {}),
    }
    store(
        root / "state/bellhop/bellhop.sqlite",
        ("alder", "codex", SESSION, "live", place, 7, 100, STARTED),
    )
    rec = record(
        "codex",
        SESSION,
        running=True,
        remoteHost=None,
        process={"pid": 100, "startedAt": STARTED},
        tmux={"socket": "/srv/tmux/fleet", "sessionName": "alder", "pane": "%1"},
        session={"id": SESSION, "transcriptPath": None},
    )
    monkeypatch.setattr(session_capture, "processes", lambda: {100: Process(1, BEGAN, "codex")})
    monkeypatch.setattr(fork_attach, "original_socket", lambda agent, env: SOCKET)
    monkeypatch.setattr(fork_start, "launch_path", lambda *a: f"{first}:/usr/bin:/bin")
    monkeypatch.setattr(fork_start, "reserve_fork_name", lambda *a, **k: "alder-fork-1")
    monkeypatch.setattr(fork_start, "start", lambda r, o, e: {"tmux_session": "fork-alder-1"})
    monkeypatch.setattr(fork_start, "pane_of", lambda r, e: None)
    orig = Original("alder", CODEX_MODEL, "high", prompt, cwd, "codex", "", bellhop_sqlite)
    run_hls = lambda argv: subprocess.CompletedProcess(list(argv), 0, envelope(rec), "")  # noqa: E731
    tools = Tools("rl", root / "verified.json", launcher)
    edges = Edges(root, env, run_hls, lambda _: None, lambda: NOW)
    return bins, transcript, tools, edges, orig


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_exclusion_list_only_under_custom_xdg_data_home_refuses_before_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    root = tmp_path.resolve()
    if harness == "codex":
        bins, transcript, tools, edges, orig = _real_codex_setup(root, monkeypatch)
    else:
        bins, transcript, tools, edges, orig = _real_capture_setup(
            root, monkeypatch, harness, discover=False
        )
    custom_xdg = root / "other-xdg-data"
    (custom_xdg / "ringleader").mkdir(parents=True)
    agent_prefix = "claude-code" if harness == "claude" else harness
    (custom_xdg / "ringleader/exclusions.json").write_text(
        json.dumps({"sessions": [f"{agent_prefix}:{SESSION}"]})
    )
    (bins / "exclusions").write_text(json.dumps({"use_xdg_list": True}))
    edges_with_xdg = Edges(
        edges.account,
        {**edges.env, "XDG_DATA_HOME": str(custom_xdg)},
        edges.run,
        edges.say,
        edges.now,
    )
    real_open = session_capture.open_regular
    opened: list[Path] = []

    def spy_open(path: Path) -> object:
        opened.append(path)
        return real_open(path)

    monkeypatch.setattr(session_capture, "open_regular", spy_open)
    transcript.chmod(0o000)
    try:
        with pytest.raises(Stop) as caught:
            fork_attach.open_fork("alder", tools, edges_with_xdg, lambda: orig, new=False)
        assert (caught.value.code, str(caught.value)) == (
            attach_start.REFUSED,
            fork_attach.EXCLUDED_MESSAGE,
        )
        assert opened == []
        assert list((fork_start.private_directory(root) / fork_attach.CAPTURES).iterdir()) == []
    finally:
        transcript.chmod(0o600)


def test_codex_named_parent_exclusion_refuses_before_copying_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_sid = "22222222-3333-4444-8555-666666666666"
    root = tmp_path.resolve()
    bins, _transcript, tools, edges, orig = _real_codex_setup(
        root,
        monkeypatch,
        rows=[
            codex_meta(SESSION, forked_from_id=parent_sid),
            codex_started("t1", ordinal=1),
            codex_complete("t1", ordinal=2, at=CODEX_AT_2),
        ],
    )
    (bins / "exclusions").write_text(json.dumps({"excluded_sessions": [f"codex:{parent_sid}"]}))

    with pytest.raises(Stop) as caught:
        fork_attach.open_fork("alder", tools, edges, lambda: orig, new=False)
    assert (caught.value.code, str(caught.value)) == (
        attach_start.REFUSED,
        fork_attach.EXCLUDED_MESSAGE,
    )
    calls = [json.loads(line) for line in (bins / "exclusions-calls").read_text().splitlines()]
    assert [c["argv"][2] for c in calls] == [f"codex:{SESSION}", f"codex:{parent_sid}"]
    assert list((fork_start.private_directory(root) / fork_attach.CAPTURES).iterdir()) == []


@pytest.mark.parametrize("source", ["env", "launcher", "bellhop"])
def test_codex_sqlite_home_from_each_of_three_places_refuses_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    root = tmp_path.resolve()
    other_db = str(root / "other-db")
    bins, _transcript, tools, edges, orig = _real_codex_setup(
        root,
        monkeypatch,
        launcher_extra=f'[codex.env]\nCODEX_SQLITE_HOME = "{other_db}"\n'
        if source == "launcher"
        else "",
        sqlite_homes=(
            other_db if source == "env" else "",
            other_db if source == "bellhop" else "",
        ),
    )

    with pytest.raises(Stop) as caught:
        fork_attach.open_fork("alder", tools, edges, lambda: orig, new=False)
    assert caught.value.code == attach_start.REFUSED
    assert codex_capture.SQLITE_HOME_MESSAGE in str(caught.value)
    assert "after its next restart" not in str(caught.value)
    assert not (bins / "calls").exists()


@pytest.mark.parametrize("harness", ["claude", "pi"])
def test_codex_sqlite_home_does_not_stop_claude_or_pi_forks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    root = tmp_path.resolve()
    _bins, _transcript, tools, edges, orig = _real_capture_setup(
        root, monkeypatch, harness, discover=False
    )
    edges_with_sqlite = Edges(
        edges.account,
        {**edges.env, "CODEX_SQLITE_HOME": str(root / "other-db")},
        edges.run,
        edges.say,
        edges.now,
    )

    opened = fork_attach.open_fork("alder", tools, edges_with_sqlite, lambda: orig, new=False)
    assert opened.place == (str(SOCKET), "=fork-alder-1")


OLDER_SESSION = "22222222-3333-4444-8555-666666666666"
OLDEST_SESSION = "33333333-4444-4555-8666-777777777777"
ENDED_TS = int(datetime.fromisoformat("2026-12-26T15:51:00+00:00").timestamp())
OLDER_ENDED_TS = ENDED_TS - 3600
OLDER_THROUGH = "2026-12-26T15:51:00.000Z"
OLDEST_THROUGH = "2026-12-26T14:51:00.000Z"


def _write_launch_record(  # noqa: PLR0913
    launches_dir: Path,
    *,
    agent: str = "alder",
    kind: Kind = Kind.CLAUDE,
    launch_id: str | None = None,
    member_id: str | None = None,
    owner_pid: int = 500,
    child_pid: int = 501,
    started_at: int = ENDED_TS - 300,
    ended_at: int | None = ENDED_TS,
    session_id: str | None = OLDER_SESSION,
    home: Path | None = None,
) -> Path:
    launches_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    launches_dir.chmod(0o700)
    width = 8 if kind.harness == "codex" else 32
    lid = launch_id or (f"{started_at:0{width}x}"[-width:])
    mid = member_id or (f"{owner_pid:016x}{child_pid:016x}")
    record_doc: dict[str, object] = {
        "schema_version": 1,
        "agent": agent,
        "launch_id": lid,
        "harness": kind.harness,
        "member": kind.value,
        "member_id": mid,
        "owner": {"pid": owner_pid, "started_at": started_at},
        "child": None
        if kind in (Kind.PI, Kind.ANTIGRAVITY)
        else {"pid": child_pid, "started_at": started_at},
        "session_id": session_id,
        "home": str(home) if home is not None else None,
        "ended_at": ended_at,
    }
    path = launches_dir / f"{agent}.{lid}.{kind.value}.{mid}.json"
    path.write_text(json.dumps(record_doc) + "\n")
    path.chmod(0o600)
    return path


def _write_claude_transcript(
    home: Path, cwd: Path, sid: str, *, completed: bool = True, through: str = OLDER_THROUGH
) -> Path:
    path = home / "projects" / project_folder(cwd) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    if completed:
        rows: list[dict[str, object]] = [
            {
                "type": "assistant",
                "timestamp": through,
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "hello"}],
                },
            }
        ]
    else:
        rows = [
            {"type": "user", "timestamp": through, "message": {"role": "user", "content": "hi"}}
        ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _write_pi_transcript(
    home: Path, cwd: Path, sid: str, *, completed: bool = True, through: str = OLDER_THROUGH
) -> Path:
    path = home / "sessions" / pi_project_folder(cwd) / f"{PI_TIMESTAMP}_{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, object]] = [
        {"type": "session", "version": 3, "id": sid, "timestamp": through, "cwd": str(cwd)},
        {
            "type": "message",
            "id": "u1",
            "parentId": None,
            "timestamp": through,
            "message": {"role": "user", "content": "hi"},
        },
    ]
    if completed:
        rows.append(
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "timestamp": through,
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "hello"}],
                },
            }
        )
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _write_codex_transcript(  # noqa: PLR0913
    home: Path,
    sid: str,
    *,
    completed: bool = True,
    through: str = OLDER_THROUGH,
    provider: str = CODEX_PROVIDER,
    add_to_db: bool = True,
) -> Path:
    path = home / "sessions/2026/12/26" / codex_rollout_filename(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = codex_meta(sid, at=through)
    payload = header["payload"]
    assert isinstance(payload, dict)
    payload["model_provider"] = provider
    rows = [header, codex_started("t1", ordinal=1, at=through)]
    if completed:
        rows.append(codex_complete("t1", ordinal=2, at=through))
    path.write_bytes(codex_lines(*rows))
    if add_to_db:
        db = home / "state_5.sqlite"
        if db.exists():
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(
                    "INSERT OR REPLACE INTO threads VALUES (?, ?, ?)", (sid, str(path), provider)
                )
        else:
            init_codex_db(db, [(sid, str(path), provider)])
    return path


class FallbackYard:
    def __init__(
        self,
        root: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        harness: str = "claude",
        engines: tuple[Engine, ...] = (),
        now: float | None = None,
    ) -> None:
        self.root = root
        self.harness = harness
        self.cwd = root / "work"
        self.bins = root / "bins"
        self.first = root / "first"
        self.homes = {name: root / name for name in ("claude", "codex", "pi")}
        for folder in (self.cwd, self.bins, self.first, *self.homes.values()):
            folder.mkdir(parents=True, exist_ok=True)
        self.state = root / "state"
        self.launches = self.state / "slimemold/clock/launches"
        self.bellhop_db = self.state / "bellhop/bellhop.sqlite"
        self.program = self.bins / "rl"
        self.program.write_text(f"#!{sys.executable} -I\n{RINGLEADER}")
        tmux = self.bins / "tmux"
        tmux.touch()
        for binary_path in (self.program, tmux):
            binary_path.chmod(0o700)
        (self.bins / "folder").write_text(project_folder(self.cwd))
        (self.bins / "pi-folder").write_text(pi_project_folder(self.cwd))
        self.launcher = root / "launcher.toml"
        self.launcher.write_text(
            f'path_first = ["{self.first}"]\n'
            f'[claude]\nhome = "{self.homes["claude"]}"\n'
            f'[codex]\nhome = "{self.homes["codex"]}"\n'
            f'[pi]\nhome = "{self.homes["pi"]}"\n'
        )
        self.launcher.chmod(0o600)
        self.prompt = root / "alder.md"
        self.prompt.write_text("You keep the orchard.\n")
        if harness == "pi":
            self.original = Original(
                "alder", PI_MODEL, "high", self.prompt, self.cwd, "pi", PI_PROVIDER, engines=engines
            )
        elif harness == "codex":
            self.original = Original(
                "alder", CODEX_MODEL, "high", self.prompt, self.cwd, "codex", "", engines=engines
            )
        elif harness == "claude":
            self.original = Original(
                "alder",
                MODEL,
                "high",
                self.prompt,
                self.cwd,
                "claude",
                "anthropic",
                engines=engines,
            )
        else:
            self.original = Original(
                "alder", "", "", self.prompt, self.cwd, harness, "", engines=engines
            )
        self.now = (
            now if now is not None else datetime.fromisoformat(OLDER_THROUGH).timestamp() + 4 * 3600
        )
        self.env = {
            "HOME": str(root),
            "XDG_STATE_HOME": str(self.state),
            "PATH": f"{self.bins}:/usr/bin:/bin",
        }
        self.table: dict[int, Process] = {os.getpid(): Process(1, BEGAN, "python")}
        self.hls_records: list[dict[str, object]] = []
        self.hls_problems: list[object] = []
        self.said: list[str] = []
        self.starts: list[tuple[Receipt, Options]] = []
        self.running_forks: dict[str, ForkPane] = {}
        self.live_servers: set[Path] = {SOCKET}
        self.tools = Tools("rl", root / "verified.json", self.launcher)
        store(self.bellhop_db)
        monkeypatch.setattr(session_capture, "processes", lambda: dict(self.table))
        monkeypatch.setattr(earlier_sessions, "processes", lambda: dict(self.table))
        monkeypatch.setattr(fork_attach, "processes", lambda: dict(self.table))
        monkeypatch.setattr(
            fork_attach, "_server_runs", lambda sock, _env: sock in self.live_servers
        )
        self._reserved_count = 0
        monkeypatch.setattr(fork_start, "launch_path", self._launch_path)
        monkeypatch.setattr(fork_start, "reserve_fork_name", self._reserve_fork_name)
        monkeypatch.setattr(fork_start, "start", self._start)
        monkeypatch.setattr(
            fork_start, "pane_of", lambda rec, _env: self.running_forks.get(rec.mark)
        )

    def _reserve_fork_name(self, *_a: object, **_k: object) -> str:
        self._reserved_count += 1
        return f"alder-fork-{self._reserved_count}"

    def _launch_path(
        self, _config: Path, _socket: Path, _home: Path, _env: object, _harness: str = "claude"
    ) -> str:
        return f"{self.first}:/usr/bin:/bin"

    def _start(
        self, receipt: Receipt, options: Options, _env: Mapping[str, str]
    ) -> dict[str, object]:
        self.starts.append((receipt, options))
        mark = f"{len(self.starts):032x}"
        home_var = fork_start.HARNESSES[receipt.harness].home_variable
        pane = PaneStart(str(receipt.home), str(receipt.cwd), (receipt.harness,), (), home_var)
        rec = ForkRecord(receipt.digest, str(options.socket), (1, 2), "7 8", mark, pane)
        folder = fork_start.private_directory(self.root)
        path = fork_start.record_path(folder, receipt)
        path.write_text(json.dumps(rec.fields()))
        path.chmod(0o600)
        name = f"fork-alder-{len(self.starts)}"
        self.running_forks[mark] = ForkPane("%5", 50, name, dead=False)
        return {"tmux_session": name}

    def set_bindings(self, *rows: Bound) -> None:
        self.bellhop_db.unlink(missing_ok=True)
        store(self.bellhop_db, *rows)

    def run_hls(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            list(argv),
            0,
            envelope(*self.hls_records, problems=self.hls_problems),
            "",
        )

    def open(self, *, new: bool = False) -> Opened:
        edges = Edges(self.root, self.env, self.run_hls, self.said.append, lambda: self.now)
        return fork_attach.open_fork("alder", self.tools, edges, lambda: self.original, new=new)

    def refused(self, *, new: bool = False) -> tuple[int, str]:
        with pytest.raises(Stop) as caught:
            self.open(new=new)
        return caught.value.code, str(caught.value)

    def locate_calls(self) -> list[dict[str, object]]:
        path = self.bins / "locate-calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def exclusion_calls(self) -> list[dict[str, object]]:
        path = self.bins / "exclusions-calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_running_with_completed_turn_gives_exact_same_answer_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness=harness, now=NOW)
    place = f"-S {SOCKET} alder:%1"
    if harness == "claude":
        tx = _write_claude_transcript(yard.homes["claude"], yard.cwd, SESSION, through=THROUGH)
        yard.set_bindings(("alder", "claude", SESSION, "live", place, 100, None, STARTED))
        yard.table[100] = Process(1, BEGAN, "claude")
        reported_path: str | None = str(tx)
        kind = Kind.CLAUDE
    elif harness == "codex":
        _write_codex_transcript(yard.homes["codex"], SESSION, through=THROUGH)
        yard.set_bindings(("alder", "codex", SESSION, "live", place, 7, 100, STARTED))
        yard.table[100] = Process(1, BEGAN, "codex")
        reported_path = None
        kind = Kind.CODEX_SERVER
    else:
        _write_pi_transcript(yard.homes["pi"], yard.cwd, SESSION, through=THROUGH)
        yard.set_bindings(("alder", "pi", SESSION, "live", place, 100, None, STARTED))
        yard.table[100] = Process(1, BEGAN, "pi")
        reported_path = None
        kind = Kind.PI
    yard.hls_records = [
        record(
            harness,
            SESSION,
            running=True,
            remoteHost=None,
            process={"pid": 100, "startedAt": STARTED},
            tmux={"socket": str(SOCKET), "sessionName": "alder", "pane": "%1"},
            session={"id": SESSION, "transcriptPath": reported_path},
        )
    ]
    # Also place an older ended session in launches/ to prove the live one is taken.
    _write_launch_record(
        yard.launches, kind=kind, session_id=OLDER_SESSION, home=yard.homes[harness]
    )

    opened = yard.open()

    at = datetime.fromisoformat(THROUGH).astimezone().strftime("%Y-%m-%d %H:%M")
    expected_age = f"The copy ends with the turn completed at {at}, 25 min ago."
    assert yard.said == ["slimemold attach: copying the conversation of alder"]
    assert opened.line == f"Fork fork-alder-1 of alder. {expected_age}"
    assert "previous session" not in opened.line
    assert "newer session" not in yard.starts[0][1].message
    assert yard.locate_calls() == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_running_without_completed_turn_falls_back_to_previous_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness=harness)
    place = f"-S {SOCKET} alder:%1"
    if harness == "claude":
        tx = _write_claude_transcript(yard.homes["claude"], yard.cwd, SESSION, completed=False)
        _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDER_SESSION, completed=True)
        yard.set_bindings(("alder", "claude", SESSION, "live", place, 100, None, STARTED))
        yard.table[100] = Process(1, BEGAN, "claude")
        reported_path: str | None = str(tx)
        kind = Kind.CLAUDE
    elif harness == "codex":
        _write_codex_transcript(yard.homes["codex"], SESSION, completed=False)
        _write_codex_transcript(yard.homes["codex"], OLDER_SESSION, completed=True)
        yard.set_bindings(("alder", "codex", SESSION, "live", place, 7, 100, STARTED))
        yard.table[100] = Process(1, BEGAN, "codex")
        reported_path = None
        kind = Kind.CODEX_SERVER
    else:
        _write_pi_transcript(yard.homes["pi"], yard.cwd, SESSION, completed=False)
        _write_pi_transcript(yard.homes["pi"], yard.cwd, OLDER_SESSION, completed=True)
        yard.set_bindings(("alder", "pi", SESSION, "live", place, 100, None, STARTED))
        yard.table[100] = Process(1, BEGAN, "pi")
        reported_path = None
        kind = Kind.PI
    yard.hls_records = [
        record(
            harness,
            SESSION,
            running=True,
            remoteHost=None,
            process={"pid": 100, "startedAt": STARTED},
            tmux={"socket": str(SOCKET), "sessionName": "alder", "pane": "%1"},
            session={"id": SESSION, "transcriptPath": reported_path},
        )
    ]
    _write_launch_record(
        yard.launches,
        kind=kind,
        owner_pid=99,
        child_pid=100,
        started_at=int(BEGAN.timestamp()),
        ended_at=None,
        session_id=SESSION,
        home=yard.homes[harness],
    )
    _write_launch_record(
        yard.launches,
        kind=kind,
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 300,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes[harness],
    )

    opened = yard.open()

    ended_str = fork_attach.clock_time(ENDED_TS)
    assert yard.said == [
        f"slimemold attach: alder has not completed a turn yet; copying its previous session, which ended at {ended_str}"
    ]
    assert opened.line == (
        f"Fork fork-alder-1 of alder, from its previous session. "
        f"The copy ends with the turn completed at {ended_str}, 4 h ago."
    )
    assert (
        "from its previous session (a newer session of alder may exist)"
        in yard.starts[0][1].message
    )
    assert yard.locate_calls() == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_not_running_copies_newest_ended_session_using_failed_binding_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness=harness)
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", harness, OLDER_SESSION, "failed", place, None, None, None))
    if harness == "claude":
        _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDER_SESSION)
        kind = Kind.CLAUDE
    elif harness == "codex":
        _write_codex_transcript(yard.homes["codex"], OLDER_SESSION)
        kind = Kind.CODEX_SERVER
        # Also write codex-terminal and an older unnamed codex-server record: both must be skipped.
        _write_launch_record(
            yard.launches,
            kind=Kind.CODEX_TERMINAL,
            launch_id="00000001",
            owner_pid=600,
            child_pid=601,
            started_at=ENDED_TS + 10,
            ended_at=ENDED_TS + 20,
            session_id=None,
            home=yard.homes["codex"],
        )
        _write_launch_record(
            yard.launches,
            kind=Kind.CODEX_SERVER,
            launch_id="00000002",
            owner_pid=602,
            child_pid=603,
            started_at=ENDED_TS + 5,
            ended_at=ENDED_TS + 6,
            session_id=None,
            home=yard.homes["codex"],
        )
    else:
        _write_pi_transcript(yard.homes["pi"], yard.cwd, OLDER_SESSION)
        kind = Kind.PI
    # Missing home & missing ended_at (crashed launch): still found via launcher home and dead PID.
    _write_launch_record(
        yard.launches,
        kind=kind,
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 300,
        ended_at=None,
        session_id=OLDER_SESSION,
        home=None,
    )

    opened = yard.open()

    assert yard.said == ["slimemold attach: alder is not running; copying its previous session"]
    assert opened.line.startswith("Fork fork-alder-1 of alder, from its previous session.")
    assert opened.place == (str(SOCKET), "=fork-alder-1")
    # Coming back to the running fork still works while original is off.
    again = yard.open()
    assert again.place == opened.place
    assert again.line.startswith("Back in fork fork-alder-1 of alder made at ")
    assert len(yard.starts) == 1


def test_session_ending_during_copy_is_taken_as_newest_ended_even_without_ended_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude")
    place = f"-S {SOCKET} alder:%1"
    tx_live = _write_claude_transcript(
        yard.homes["claude"], yard.cwd, SESSION, completed=True, through=OLDER_THROUGH
    )
    _write_claude_transcript(
        yard.homes["claude"], yard.cwd, OLDER_SESSION, completed=True, through=OLDEST_THROUGH
    )
    yard.set_bindings(("alder", "claude", SESSION, "live", place, 100, None, STARTED))
    yard.table[100] = Process(1, BEGAN, "claude")
    yard.hls_records = [
        record(
            "claude",
            SESSION,
            running=True,
            remoteHost=None,
            process={"pid": 100, "startedAt": STARTED},
            tmux={"socket": str(SOCKET), "sessionName": "alder", "pane": "%1"},
            session={"id": SESSION, "transcriptPath": str(tx_live)},
        )
    ]
    live_started = int(BEGAN.timestamp())
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=99,
        child_pid=100,
        started_at=live_started,
        ended_at=None,
        session_id=SESSION,
        home=yard.homes["claude"],
    )
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=live_started - 3600,
        ended_at=live_started - 3000,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )

    real_seal = session_capture.seal
    ended_once = False

    def exit_during_live_copy(*args: object) -> object:
        nonlocal ended_once
        result = real_seal(*args)  # type: ignore[arg-type]
        if not ended_once:
            ended_once = True
            yard.table.pop(100, None)
            yard.set_bindings(("alder", "claude", SESSION, "failed", place, None, None, None))
            yard.hls_records = []
        return result

    monkeypatch.setattr(session_capture, "seal", exit_during_live_copy)

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from its previous session.")
    assert yard.said == [
        (
            "slimemold attach: alder's running session ended or changed during the copy; "
            "copying its previous session"
        )
    ]
    calls = [json.loads(line) for line in (yard.bins / "calls").read_text().splitlines()]
    assert calls[0]["given"]["--source-id"] == SESSION


def test_newest_ended_without_completed_turn_skips_to_the_one_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude")
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "claude", OLDER_SESSION, "failed", place, None, None, None))
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDER_SESSION, completed=False)
    _write_claude_transcript(
        yard.homes["claude"], yard.cwd, OLDEST_SESSION, completed=True, through=OLDEST_THROUGH
    )
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=500,
        child_pid=501,
        started_at=ENDED_TS - 300,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=OLDER_ENDED_TS - 300,
        ended_at=OLDER_ENDED_TS,
        session_id=OLDEST_SESSION,
        home=yard.homes["claude"],
    )

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")
    assert "skipped 1 session without a completed turn" in yard.said[0]
    calls = [json.loads(line) for line in (yard.bins / "calls").read_text().splitlines()]
    assert calls[0]["given"]["--source-id"] == OLDEST_SESSION


def test_missing_current_codex_rollout_skips_to_an_earlier_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="codex")
    home = yard.homes["codex"]
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "codex", None, "failed", place, None, None, None))
    current = _write_codex_transcript(home, OLDER_SESSION)
    archive = yard.root / codex_rollout_filename(OLDER_SESSION, CODEX_ROLLOUT_2)
    current.rename(archive)
    _write_codex_transcript(home, OLDEST_SESSION, through=OLDEST_THROUGH)
    _write_launch_record(yard.launches, kind=Kind.CODEX_SERVER, session_id=OLDER_SESSION, home=home)
    _write_launch_record(
        yard.launches,
        kind=Kind.CODEX_SERVER,
        owner_pid=400,
        child_pid=401,
        started_at=OLDER_ENDED_TS - 300,
        ended_at=OLDER_ENDED_TS,
        session_id=OLDEST_SESSION,
        home=home,
    )
    (yard.bins / "locate").write_text(
        json.dumps(
            {
                f"codex:{OLDER_SESSION}": {
                    "state": "archived",
                    "files": [
                        {
                            "path": str(archive),
                            "place": "archive",
                            "threadId": OLDER_SESSION,
                            "rolloutId": CODEX_ROLLOUT_2,
                        }
                    ],
                },
            }
        )
    )

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")
    assert "skipped 1 session without a usable transcript" in yard.said[0]
    calls = [json.loads(line) for line in (yard.bins / "calls").read_text().splitlines()]
    assert calls[0]["given"]["--source-id"] == OLDEST_SESSION


def test_unreadable_pi_sessions_directory_skips_to_an_earlier_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="pi")
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "pi", None, "failed", place, None, None, None))
    blocked_home = yard.root / "blocked"
    _write_pi_transcript(blocked_home, yard.cwd, OLDER_SESSION)
    _write_pi_transcript(yard.homes["pi"], yard.cwd, OLDEST_SESSION, through=OLDEST_THROUGH)
    _write_launch_record(yard.launches, kind=Kind.PI, session_id=OLDER_SESSION, home=blocked_home)
    _write_launch_record(
        yard.launches,
        kind=Kind.PI,
        owner_pid=400,
        started_at=OLDER_ENDED_TS - 300,
        ended_at=OLDER_ENDED_TS,
        session_id=OLDEST_SESSION,
        home=yard.homes["pi"],
    )
    lstat = os.lstat

    def inaccessible(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, dir_fd: int | None = None
    ) -> os.stat_result:
        if path == blocked_home / "sessions":
            raise PermissionError
        return lstat(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "lstat", inaccessible)

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")
    assert "skipped 1 session without a usable transcript" in yard.said[0]
    calls = [json.loads(line) for line in (yard.bins / "calls").read_text().splitlines()]
    assert calls[0]["given"]["--source-id"] == OLDEST_SESSION


def test_earlier_session_on_another_harness_uses_agent_engine_and_skips_antigravity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engines = (
        Engine("claude", MODEL, "high"),
        Engine("codex", CODEX_MODEL, "medium"),
        Engine("pi", f"{PI_PROVIDER}/{PI_MODEL}", "low"),
    )
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude", engines=engines)
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "claude", None, "failed", place, None, None, None))
    _write_codex_transcript(yard.homes["codex"], OLDER_SESSION, completed=True)
    # Newest ended is Antigravity (unsupported), next older is Codex (supported via Agent.engines).
    _write_launch_record(
        yard.launches,
        kind=Kind.ANTIGRAVITY,
        owner_pid=600,
        child_pid=600,
        started_at=ENDED_TS + 100,
        ended_at=ENDED_TS + 200,
        session_id="agy-session-1",
        home=yard.root / "antigravity",
    )
    _write_launch_record(
        yard.launches,
        kind=Kind.CODEX_SERVER,
        launch_id="000000aa",
        owner_pid=500,
        child_pid=501,
        started_at=ENDED_TS - 300,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["codex"],
    )

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")
    assert "skipped 1 session on antigravity" in yard.said[0]
    [(receipt, options)] = yard.starts
    assert (receipt.harness, receipt.model, receipt.provider, options.effort) == (
        "codex",
        CODEX_MODEL,
        CODEX_PROVIDER,
        "medium",
    )


def test_earlier_session_without_matching_engine_is_skipped_and_noted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(
        tmp_path.resolve(),
        monkeypatch,
        harness="claude",
        engines=(Engine("claude", MODEL, "high"),),
    )
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "claude", None, "failed", place, None, None, None))
    _write_codex_transcript(yard.homes["codex"], OLDER_SESSION, completed=True)
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDEST_SESSION, completed=True)
    _write_launch_record(
        yard.launches,
        kind=Kind.CODEX_SERVER,
        launch_id="000000bb",
        owner_pid=500,
        child_pid=501,
        started_at=ENDED_TS - 100,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["codex"],
    )
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=OLDER_ENDED_TS - 100,
        ended_at=OLDER_ENDED_TS,
        session_id=OLDEST_SESSION,
        home=yard.homes["claude"],
    )

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")
    assert "1 session on codex with no engine in definition" in yard.said[0]
    assert yard.starts[0][0].harness == "claude-code"


def test_excluded_running_session_is_final_and_excluded_ended_session_is_skipped_unopened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude")
    place = f"-S {SOCKET} alder:%1"
    tx_live = _write_claude_transcript(yard.homes["claude"], yard.cwd, SESSION)
    tx_excl = _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDER_SESSION)
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDEST_SESSION)
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=500,
        child_pid=501,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=OLDER_ENDED_TS - 200,
        ended_at=OLDER_ENDED_TS,
        session_id=OLDEST_SESSION,
        home=yard.homes["claude"],
    )

    # 1) Excluded running session stays final even when older sessions exist.
    yard.set_bindings(("alder", "claude", SESSION, "live", place, 100, None, STARTED))
    yard.table[100] = Process(1, BEGAN, "claude")
    yard.hls_records = [
        record(
            "claude",
            SESSION,
            running=True,
            remoteHost=None,
            process={"pid": 100, "startedAt": STARTED},
            tmux={"socket": str(SOCKET), "sessionName": "alder", "pane": "%1"},
            session={"id": SESSION, "transcriptPath": str(tx_live)},
        )
    ]
    (yard.bins / "exclusions").write_text(
        json.dumps(
            {"excluded_sessions": [f"claude-code:{SESSION}", f"claude-code:{OLDER_SESSION}"]}
        )
    )
    code, reason = yard.refused()
    assert (code, reason) == (attach_start.REFUSED, fork_attach.EXCLUDED_MESSAGE)
    assert yard.starts == []

    # 2) Not running: excluded ended session is skipped WITHOUT opening it, and noted in the line.
    yard.table.pop(100, None)
    yard.hls_records = []
    yard.set_bindings(("alder", "claude", SESSION, "failed", place, None, None, None))
    opened_paths: list[Path] = []
    real_open = session_capture.open_regular

    def spy_open(path: Path) -> object:
        opened_paths.append(path)
        return real_open(path)

    monkeypatch.setattr(session_capture, "open_regular", spy_open)
    tx_excl.chmod(0o000)
    try:
        opened = yard.open()
    finally:
        tx_excl.chmod(0o600)

    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")
    assert "skipped 1 excluded session" in yard.said[0]
    assert tx_excl not in opened_paths
    calls = [json.loads(line) for line in (yard.bins / "calls").read_text().splitlines()]
    assert calls[0]["given"]["--source-id"] == OLDEST_SESSION


def test_reporter_problems_falls_back_to_ended_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude")
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "claude", SESSION, "live", place, 100, None, STARTED))
    yard.table[100] = Process(1, BEGAN, "claude")
    yard.hls_problems = ["stale socket"]
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDER_SESSION)
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from its previous session.")
    assert "hooklinesinker reported problems" in yard.said[0]


def test_archived_session_is_found_via_ringleader_locate_with_home_env_and_exclusion_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="codex")
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "codex", OLDER_SESSION, "failed", place, None, None, None))
    archive_dir = yard.root / "rl-archive"
    archive_dir.mkdir()
    older_part = codex_lines(
        codex_meta(OLDEST_SESSION, ordinal=0, at=OLDEST_THROUGH),
        codex_started("t1", ordinal=1, at=OLDEST_THROUGH),
        codex_complete("t1", ordinal=2, at=OLDEST_THROUGH),
    )
    older_archive = archive_dir / codex_rollout_filename(OLDEST_SESSION, CODEX_ROLLOUT_2)
    older_archive.write_bytes(older_part)
    tip_meta = codex_meta(
        OLDER_SESSION,
        ordinal=3,
        forked_from_id=OLDEST_SESSION,
        history_base={"thread_id": CODEX_ROLLOUT_2, "end_byte_offset": len(older_part)},
        at=OLDER_THROUGH,
    )
    payload = tip_meta["payload"]
    assert isinstance(payload, dict)
    payload["model_provider"] = CODEX_PROVIDER
    tip_part = codex_lines(
        tip_meta,
        codex_started("t2", ordinal=4, at=OLDER_THROUGH),
        codex_complete("t2", ordinal=5, at=OLDER_THROUGH),
    )
    tip_archive = archive_dir / codex_rollout_filename(OLDER_SESSION, CODEX_ROLLOUT_3)
    tip_archive.write_bytes(tip_part)
    _write_launch_record(
        yard.launches,
        kind=Kind.CODEX_SERVER,
        launch_id="000000cc",
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["codex"],
    )
    (yard.bins / "locate").write_text(
        json.dumps(
            {
                f"codex:{OLDER_SESSION}": {
                    "state": "archived",
                    "archivedAt": "2026-12-26T16:00:00Z",
                    "files": [
                        {
                            "path": str(tip_archive),
                            "place": "archive",
                            "threadId": OLDER_SESSION,
                            "rolloutId": CODEX_ROLLOUT_3,
                            "unknownKey": "ignored",
                        }
                    ],
                    "extra": {"futureField": True},
                },
                f"codex:{CODEX_ROLLOUT_2}": {
                    "session": f"codex:{OLDEST_SESSION}",
                    "state": "archived",
                    "files": [
                        {
                            "path": str(older_archive),
                            "place": "archive",
                            "threadId": OLDEST_SESSION,
                            "rolloutId": CODEX_ROLLOUT_2,
                        }
                    ],
                },
            }
        )
    )

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from its previous session.")
    locate_calls = yard.locate_calls()
    assert len(locate_calls) == 2
    assert locate_calls[0]["argv"] == ["--source", "codex", OLDER_SESSION, "--json"]
    assert locate_calls[0]["codex_home"] == str(yard.homes["codex"])
    assert locate_calls[1]["argv"] == ["--source", "codex", CODEX_ROLLOUT_2, "--json"]
    checked_ids = [c["argv"][2] for c in yard.exclusion_calls()]  # type: ignore[index]
    assert f"codex:{OLDER_SESSION}" in checked_ids
    assert f"codex:{OLDEST_SESSION}" in checked_ids


def test_locate_exit_2_continues_without_archive_and_exit_1_refuses_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude")
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "claude", None, "failed", place, None, None, None))
    # Newest ended session is missing from home; older one is in home.
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDEST_SESSION)
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=500,
        child_pid=501,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=OLDER_ENDED_TS - 200,
        ended_at=OLDER_ENDED_TS,
        session_id=OLDEST_SESSION,
        home=yard.homes["claude"],
    )

    # Exit 2 (older rl without session locate): skips archived and copies older local session.
    (yard.bins / "locate").write_text(json.dumps({"*": {"returncode": 2}}))
    opened = yard.open()
    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")

    # Exit 1 with error doc: refuses immediately without opening anything.
    (yard.bins / "locate").write_text(
        json.dumps(
            {
                "*": {
                    "returncode": 1,
                    "stdout": json.dumps(
                        {"version": 1, "kind": "error", "message": "registry unreadable"}
                    ),
                }
            }
        )
    )
    code, reason = yard.refused(new=True)
    assert code == attach_start.REFUSED
    assert "registry unreadable" in reason


def test_caps_older_session_search_at_ten_and_refuses_fatal_errors_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude")
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "claude", None, "failed", place, None, None, None))
    for i in range(12):
        sid = f"{i:08x}-0000-4000-8000-000000000000"
        _write_claude_transcript(yard.homes["claude"], yard.cwd, sid, completed=(i == 0))
        _write_launch_record(
            yard.launches,
            kind=Kind.CLAUDE,
            owner_pid=400 + i * 2,
            child_pid=401 + i * 2,
            started_at=ENDED_TS - (12 - i) * 600,
            ended_at=ENDED_TS - (12 - i) * 600 + 60,
            session_id=sid,
            home=yard.homes["claude"],
        )

    code, reason = yard.refused()
    assert code == attach_start.REFUSED
    assert "none of the 10 earlier sessions could be copied" in reason
    assert "10 sessions without a completed turn" in reason
    assert "start it with `slimemold attach alder`" in reason

    # Fatal Codex sqlite_home error refuses at once without trying 10 sessions.
    codex_root = tmp_path.resolve() / "c"
    codex_root.mkdir()
    yard_codex = FallbackYard(codex_root, monkeypatch, harness="codex")
    yard_codex.set_bindings(("alder", "codex", None, "failed", place, None, None, None))
    yard_codex.env["CODEX_SQLITE_HOME"] = str(yard_codex.root / "outside-db")
    for i in range(5):
        sid = f"{i:08x}-1111-4000-8000-000000000000"
        _write_launch_record(
            yard_codex.launches,
            kind=Kind.CODEX_SERVER,
            launch_id=f"0000000{i}",
            owner_pid=400 + i * 2,
            child_pid=401 + i * 2,
            started_at=ENDED_TS - (5 - i) * 600,
            ended_at=ENDED_TS - (5 - i) * 600 + 60,
            session_id=sid,
            home=yard_codex.homes["codex"],
        )
    code2, reason2 = yard_codex.refused()
    assert code2 == attach_start.REFUSED
    assert codex_capture.SQLITE_HOME_MESSAGE in reason2
    assert yard_codex.exclusion_calls() == []


def test_original_socket_uses_failed_row_then_unique_other_live_server_and_never_starts_tmux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    db = root / "state/bellhop/bellhop.sqlite"
    env = {"HOME": str(root), "XDG_STATE_HOME": str(root / "state")}
    sock_a = Path("/srv/tmux/a")
    sock_b = Path("/srv/tmux/b")
    running: set[Path] = set()
    monkeypatch.setattr(fork_attach, "_server_runs", lambda sock, _env: sock in running)

    # 1) Failed row with a running server -> uses it.
    store(
        db, ("alder", "claude", OLDER_SESSION, "failed", f"-S {sock_a} alder:%1", None, None, None)
    )
    running = {sock_a}
    assert fork_attach.original_socket("alder", env) == sock_a

    # 2) Failed row server is dead, single other live agent has running server -> uses other live.
    db.unlink()
    store(
        db,
        ("alder", "claude", OLDER_SESSION, "failed", f"-S {sock_a} alder:%1", None, None, None),
        ("birch", "claude", SESSION, "live", f"-S {sock_b} birch:%2", 100, None, STARTED),
    )
    running = {sock_b}
    assert fork_attach.original_socket("alder", env) == sock_b

    # 3) No row for alder, two live agents on the same running server -> uses it.
    db.unlink()
    store(
        db,
        ("birch", "claude", SESSION, "live", f"-S {sock_b} birch:%2", 100, None, STARTED),
        ("cedar", "pi", OLDER_SESSION, "live", f"-S {sock_b} cedar:%3", 200, None, STARTED),
    )
    assert fork_attach.original_socket("alder", env) == sock_b

    # 4) Other live agents on two different servers -> refuses clearly.
    db.unlink()
    store(
        db,
        ("birch", "claude", SESSION, "live", f"-S {sock_a} birch:%2", 100, None, STARTED),
        ("cedar", "pi", OLDER_SESSION, "live", f"-S {sock_b} cedar:%3", 200, None, STARTED),
    )
    running = {sock_a, sock_b}
    with pytest.raises(Stop, match="more than one tmux server"):
        fork_attach.original_socket("alder", env)

    # 5) No running server anywhere -> refuses clearly.
    running = set()
    with pytest.raises(Stop, match="no running tmux server"):
        fork_attach.original_socket("alder", env)


def test_locate_excluded_ended_session_is_skipped_unopened_and_noted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude")
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "claude", None, "failed", place, None, None, None))
    # Newest ended is archived & excluded (not in home); older one is in home.
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDEST_SESSION)
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=500,
        child_pid=501,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=OLDER_ENDED_TS - 200,
        ended_at=OLDER_ENDED_TS,
        session_id=OLDEST_SESSION,
        home=yard.homes["claude"],
    )
    (yard.bins / "locate").write_text(
        json.dumps({f"claude-code:{OLDER_SESSION}": {"state": "excluded", "files": []}})
    )

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")
    assert "skipped 1 excluded session" in yard.said[0]
    assert [c["argv"][2] for c in yard.exclusion_calls()] == [f"claude-code:{OLDEST_SESSION}"]  # type: ignore[index]


@pytest.mark.parametrize(
    ("live_reason", "expected_why"),
    [
        (Reason.UNVERIFIED, "alder is still starting or could not be verified"),
        (Reason.TOO_LARGE, "alder's running conversation is too large to copy"),
        (Reason.UNREADABLE_ROW, "alder's running session could not be copied"),
    ],
    ids=["still-starting", "too-large", "damaged"],
)
def test_other_live_capture_failures_fall_back_to_previous_session_on_pi_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_reason: Reason,
    expected_why: str,
) -> None:
    engines = (
        Engine("codex", CODEX_MODEL, "high"),
        Engine("pi", f"{PI_PROVIDER}/{PI_MODEL}", "xhigh"),
    )
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="codex", engines=engines)
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "codex", SESSION, "live", place, 7, 100, STARTED))
    _write_pi_transcript(yard.homes["pi"], yard.cwd, OLDER_SESSION, completed=True)
    _write_launch_record(
        yard.launches,
        kind=Kind.PI,
        owner_pid=400,
        child_pid=400,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["pi"],
    )

    def fail_live(*_args: object, **_kwargs: object) -> Capture:
        raise session_capture.Refused(live_reason)

    monkeypatch.setattr(codex_capture, "capture", fail_live)

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from its previous session.")
    assert expected_why in yard.said[0]
    [(receipt, options)] = yard.starts
    assert (receipt.harness, receipt.provider, receipt.model, options.effort) == (
        "pi",
        PI_PROVIDER,
        PI_MODEL,
        "xhigh",
    )


def test_running_on_another_harness_than_config_copies_live_session_with_its_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engines = (
        Engine("claude", MODEL, "high"),
        Engine("codex", CODEX_MODEL, "medium"),
    )
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude", engines=engines, now=NOW)
    place = f"-S {SOCKET} alder:%1"
    _write_codex_transcript(yard.homes["codex"], SESSION, completed=True, through=THROUGH)
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDER_SESSION, completed=True)
    yard.set_bindings(("alder", "codex", SESSION, "live", place, 7, 100, STARTED))
    yard.table[100] = Process(1, BEGAN, "codex")
    yard.hls_records = [
        record(
            "codex",
            SESSION,
            running=True,
            remoteHost=None,
            process={"pid": 100, "startedAt": STARTED},
            tmux={"socket": str(SOCKET), "sessionName": "alder", "pane": "%1"},
            session={"id": SESSION, "transcriptPath": None},
        )
    ]
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )

    opened = yard.open()

    assert yard.said == ["slimemold attach: copying the conversation of alder"]
    assert opened.line.startswith(
        "Fork fork-alder-1 of alder. The copy ends with the turn completed at "
    )
    [(receipt, options)] = yard.starts
    assert (receipt.harness, receipt.model, receipt.provider, options.effort) == (
        "codex",
        CODEX_MODEL,
        CODEX_PROVIDER,
        "medium",
    )
    calls = [json.loads(line) for line in (yard.bins / "calls").read_text().splitlines()]
    assert calls[0]["given"]["--source-id"] == SESSION


def test_running_on_another_harness_falls_back_when_live_has_no_turn_or_no_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engines = (
        Engine("claude", MODEL, "high"),
        Engine("codex", CODEX_MODEL, "medium"),
    )
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude", engines=engines)
    place = f"-S {SOCKET} alder:%1"
    _write_codex_transcript(yard.homes["codex"], SESSION, completed=False)
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDER_SESSION, completed=True)
    yard.set_bindings(("alder", "codex", SESSION, "live", place, 7, 100, STARTED))
    yard.table[100] = Process(1, BEGAN, "codex")
    yard.hls_records = [
        record(
            "codex",
            SESSION,
            running=True,
            remoteHost=None,
            process={"pid": 100, "startedAt": STARTED},
            tmux={"socket": str(SOCKET), "sessionName": "alder", "pane": "%1"},
            session={"id": SESSION, "transcriptPath": None},
        )
    ]
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )

    opened = yard.open()
    assert opened.line.startswith("Fork fork-alder-1 of alder, from its previous session.")
    assert "has not completed a turn yet" in yard.said[0]
    assert yard.starts[0][0].harness == "claude-code"

    # Without a codex engine in Agent.engines and with no earlier sessions -> HARNESS_MISMATCH.
    yard_no_engine = FallbackYard(
        tmp_path.resolve() / "no-eng",
        monkeypatch,
        harness="claude",
        engines=(Engine("claude", MODEL, "high"),),
    )
    yard_no_engine.set_bindings(("alder", "codex", SESSION, "live", place, 7, 100, STARTED))
    yard_no_engine.table[100] = Process(1, BEGAN, "codex")
    code, reason = yard_no_engine.refused()
    assert code == attach_start.REFUSED
    assert fork_attach.HARNESS_MISMATCH in reason


def test_antigravity_config_or_live_session_falls_back_to_earlier_or_refuses_as_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engines = (
        Engine("antigravity", "gemini-4-neon-high", "high"),
        Engine("claude", MODEL, "high"),
    )
    # 1) original() accepts an Antigravity entry when a supported engine exists, refuses without.
    config = entry(
        tmp_path,
        'harness = "antigravity"\ncwd = "/work"\n'
        'command = ["/bin/fleet-antigravity", "gemini-4-neon-high", "high", "/prompts/alder.md"]',
    )
    parsed = fork_attach.original("alder", config, engines=engines)
    assert (parsed.harness, parsed.prompt, parsed.engines) == (
        "antigravity",
        Path("/prompts/alder.md"),
        engines,
    )
    with pytest.raises(Stop, match="it runs on antigravity"):
        fork_attach.original("alder", config, engines=(engines[0],))

    # 2) Not running on Antigravity config with an earlier Claude session -> copies Claude.
    yard_off = FallbackYard(
        tmp_path.resolve() / "off", monkeypatch, harness="antigravity", engines=engines
    )
    place = f"-S {SOCKET} alder:%1"
    yard_off.set_bindings(("alder", "antigravity", None, "failed", place, None, None, None))
    _write_claude_transcript(yard_off.homes["claude"], yard_off.cwd, OLDER_SESSION, completed=True)
    _write_launch_record(
        yard_off.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard_off.homes["claude"],
    )
    opened = yard_off.open()
    assert opened.line.startswith("Fork fork-alder-1 of alder, from its previous session.")
    assert "alder's sessions on antigravity cannot be copied" in yard_off.said[0]
    assert yard_off.starts[0][0].harness == "claude-code"

    # 3) Live session on Antigravity (even with Claude config) -> falls back to earlier Claude.
    yard_live = FallbackYard(
        tmp_path.resolve() / "live", monkeypatch, harness="claude", engines=engines
    )
    yard_live.set_bindings(("alder", "antigravity", "agy-1", "live", place, 100, None, STARTED))
    yard_live.table[100] = Process(1, BEGAN, "agy")
    _write_claude_transcript(
        yard_live.homes["claude"], yard_live.cwd, OLDER_SESSION, completed=True
    )
    _write_launch_record(
        yard_live.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard_live.homes["claude"],
    )
    opened_live = yard_live.open()
    assert opened_live.line.startswith("Fork fork-alder-1 of alder, from its previous session.")
    assert "alder's sessions on antigravity cannot be copied" in yard_live.said[0]

    # 4) Antigravity config with no earlier Claude/Codex/Pi session -> refuses as today.
    yard_none = FallbackYard(
        tmp_path.resolve() / "none", monkeypatch, harness="antigravity", engines=engines
    )
    yard_none.set_bindings(("alder", "antigravity", None, "failed", place, None, None, None))
    _write_launch_record(
        yard_none.launches,
        kind=Kind.ANTIGRAVITY,
        owner_pid=400,
        child_pid=400,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id="agy-old",
        home=yard_none.root / "antigravity",
    )
    code, reason = yard_none.refused()
    assert (code, reason) == (
        attach_start.REFUSED,
        f"it runs on antigravity, and {fork_attach.SUPPORTED_HARNESSES}",
    )

    # 5) Antigravity config, currently running on Claude -> copies live Claude session.
    yard_agy_live_claude = FallbackYard(
        tmp_path.resolve() / "agy-claude",
        monkeypatch,
        harness="antigravity",
        engines=engines,
        now=NOW,
    )
    tx = _write_claude_transcript(
        yard_agy_live_claude.homes["claude"],
        yard_agy_live_claude.cwd,
        SESSION,
        completed=True,
        through=THROUGH,
    )
    yard_agy_live_claude.set_bindings(
        ("alder", "claude", SESSION, "live", place, 100, None, STARTED)
    )
    yard_agy_live_claude.table[100] = Process(1, BEGAN, "claude")
    yard_agy_live_claude.hls_records = [
        record(
            "claude",
            SESSION,
            running=True,
            remoteHost=None,
            process={"pid": 100, "startedAt": STARTED},
            tmux={"socket": str(SOCKET), "sessionName": "alder", "pane": "%1"},
            session={"id": SESSION, "transcriptPath": str(tx)},
        )
    ]
    opened_agy_live = yard_agy_live_claude.open()
    assert yard_agy_live_claude.said == ["slimemold attach: copying the conversation of alder"]
    assert opened_agy_live.line.startswith("Fork fork-alder-1 of alder. The copy ends with")


def test_ten_session_limit_counts_only_tried_sessions_not_antigravity_or_missing_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engines = (Engine("claude", MODEL, "high"),)
    yard = FallbackYard(tmp_path.resolve(), monkeypatch, harness="claude", engines=engines)
    place = f"-S {SOCKET} alder:%1"
    yard.set_bindings(("alder", "claude", None, "failed", place, None, None, None))
    # 12 Antigravity sessions + 3 Codex (no engine) sessions are newer than 1 good Claude session.
    for i in range(12):
        _write_launch_record(
            yard.launches,
            kind=Kind.ANTIGRAVITY,
            owner_pid=700 + i,
            child_pid=700 + i,
            started_at=ENDED_TS + 2000 - i * 10,
            ended_at=ENDED_TS + 2005 - i * 10,
            session_id=f"agy-{i}",
            home=yard.root / "antigravity",
        )
    for i in range(3):
        _write_launch_record(
            yard.launches,
            kind=Kind.CODEX_SERVER,
            launch_id=f"0000aa0{i}",
            owner_pid=600 + i * 2,
            child_pid=601 + i * 2,
            started_at=ENDED_TS + 1000 - i * 10,
            ended_at=ENDED_TS + 1005 - i * 10,
            session_id=f"{i:08x}-aaaa-4000-8000-000000000000",
            home=yard.homes["codex"],
        )
    _write_claude_transcript(yard.homes["claude"], yard.cwd, OLDER_SESSION, completed=True)
    _write_launch_record(
        yard.launches,
        kind=Kind.CLAUDE,
        owner_pid=400,
        child_pid=401,
        started_at=ENDED_TS - 200,
        ended_at=ENDED_TS,
        session_id=OLDER_SESSION,
        home=yard.homes["claude"],
    )

    opened = yard.open()

    assert opened.line.startswith("Fork fork-alder-1 of alder, from an earlier session.")
    assert "12 sessions on antigravity" in yard.said[0]
    assert "3 sessions on codex with no engine in definition" in yard.said[0]
    assert yard.starts[0][0].harness == "claude-code"


def test_fork_attach_passes_title_flag_as_single_arg_and_falls_back_for_older_ringleader(
    orchard: Orchard,
) -> None:
    orchard.open()
    [first_call] = orchard.calls()
    first_argv = first_call["argv"]
    assert isinstance(first_argv, list)
    assert "--title=alder-fork-1" in first_argv
    assert orchard.starts[0][1].name == "alder-fork-1"

    # Older Ringleader refuses --title=... with exit 2 + invalid_request:
    # retries once with the same operation_id and without --title=...
    orchard.answers("old_rl_no_title", "created")
    orchard.open(new=True)
    calls = orchard.calls()[1:]
    assert len(calls) == 2
    assert isinstance(calls[0]["argv"], list) and "--title=alder-fork-2" in calls[0]["argv"]
    assert isinstance(calls[1]["argv"], list) and not any(
        isinstance(arg, str) and arg.startswith("--title=") for arg in calls[1]["argv"]
    )
    assert isinstance(calls[0]["given"], dict) and isinstance(calls[1]["given"], dict)
    assert calls[0]["given"]["--operation-id"] == calls[1]["given"]["--operation-id"]

    # Older Ringleader + registry_busy after fallback: retry omits --title=... with same op id
    orchard.answers("old_rl_no_title", "registry_busy", "created")
    orchard.open(new=True)
    busy_calls = orchard.calls()[3:]
    assert len(busy_calls) == 3
    assert (
        isinstance(busy_calls[0]["argv"], list) and "--title=alder-fork-3" in busy_calls[0]["argv"]
    )
    for retry in busy_calls[1:]:
        assert isinstance(retry["argv"], list) and not any(
            isinstance(arg, str) and arg.startswith("--title=") for arg in retry["argv"]
        )
    op_ids = [
        item["given"]["--operation-id"] for item in busy_calls if isinstance(item["given"], dict)
    ]
    assert len(op_ids) == 3 and len(set(op_ids)) == 1

    # New Ringleader + registry_busy: retry keeps --title=... with same op id
    orchard.answers("registry_busy", "created")
    orchard.open(new=True)
    new_busy_calls = orchard.calls()[6:]
    assert len(new_busy_calls) == 2
    for item in new_busy_calls:
        assert isinstance(item["argv"], list) and "--title=alder-fork-4" in item["argv"]
    assert isinstance(new_busy_calls[0]["given"], dict) and isinstance(
        new_busy_calls[1]["given"], dict
    )
    assert (
        new_busy_calls[0]["given"]["--operation-id"] == new_busy_calls[1]["given"]["--operation-id"]
    )

    # Non-exit-2 invalid_request does NOT fall back
    orchard.answers("invalid_request")
    code, reason = orchard.refused(new=True)
    assert code == attach_start.REFUSED
    assert "invalid_request" in reason
    # 8 prior calls + 1 checkpoint + 1 discard = 10 (no fallback retry)
    assert len(orchard.calls()) == 10
