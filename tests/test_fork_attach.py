import json
import os
import shlex
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import pytest

from slimemold import attach_start, claude_capture, fork_attach, fork_start, session_capture
from slimemold.attach_start import Stop
from slimemold.fork_attach import Edges, Original, Tools
from slimemold.fork_pane import ForkRecord, PaneStart
from slimemold.fork_start import ForkPane, Options, Receipt, Refused, project_folder
from slimemold.session_capture import Capture, Reason
from slimemold.terminal import Opened

SOCKET = Path("/srv/tmux/fleet")
SESSION = "11111111-2222-4333-8444-555555555555"
THROUGH = "2026-12-20T09:30:00.000Z"
NOW = datetime.fromisoformat(THROUGH).timestamp() + 25 * 60
MODEL = "claude-opus-5-6[1m]"
RINGLEADER = """
import json, os, signal, subprocess, sys, time
from pathlib import Path
from uuid import uuid4
here = Path(sys.argv[0]).parent
command = sys.argv[1]
if command == "doctor":
    seen = {
        "action": "doctor",
        "argv": sys.argv[2:],
        "path": os.environ["PATH"],
        "caller": os.environ.get("CALLER_ONLY"),
    }
    with (here / "calls").open("a") as calls:
        print(json.dumps(seen), file=calls)
    plan = json.loads((here / "verify").read_text()) if (here / "verify").exists() else {}
    if plan.get("stubborn"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if plan.get("grandchild"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        (here / "pids").write_text(json.dumps([os.getpid(), child.pid]))
    if plan.get("signal"):
        os.kill(os.getppid(), plan["signal"])
    if plan.get("sleep"):
        time.sleep(plan["sleep"])
    if "stdout" in plan:
        sys.stdout.write(plan["stdout"])
    else:
        print("verifying claude with /bin/claude (offline, about a minute)...")
        print(f"✓ claude 2.1.355: verified (model-request-capture); recorded in {sys.argv[-1]}")
    if "stderr" in plan:
        sys.stderr.write(plan["stderr"])
    sys.exit(plan.get("returncode", 0))
action, *rest = sys.argv[2:]
given = dict(zip(rest[::2], rest[1::2]))
modes = (here / "mode").read_text().splitlines() if (here / "mode").exists() else ["created"]
mode = modes[0] if modes else "created"
if action == "fork-checkpoint" and len(modes) > 1:
    (here / "mode").write_text("\\n".join(modes[1:]))
seen = {"action": action, "given": given, "path": os.environ["PATH"], "copies": []}
if "--source-home" in given:
    seen["copies"] = os.listdir(given["--source-home"])
with (here / "calls").open("a") as calls:
    print(json.dumps(seen), file=calls)
def receipt(status):
    home, cwd = Path(given.get("--destination-home", here)), given.get("--destination-cwd")
    if cwd is None:
        return {**json.loads((here / "made").read_text()), "status": status}
    session = str(uuid4())
    native = home / "projects" / (here / "folder").read_text() / f"{session}.jsonl"
    native.parent.mkdir(parents=True, exist_ok=True)
    native.touch()
    made = {"version": 1, "status": status, "operation_id": given["--operation-id"],
        "harness": "claude-code", "session_id": session, "destination_home": str(home), "cwd": cwd,
        "native_path": str(native), "destination_provider": "anthropic",
        "destination_model": given["--destination-model"], "omitted_setup": [], "hidden_context": []}
    (here / "made").write_text(json.dumps(made))
    return made
if action == "fork-checkpoint-discard":
    print(json.dumps(receipt("already_created") if mode == "answer lost" else {"status": "discarded"}))
elif mode == "created":
    print(json.dumps(receipt("created")))
elif mode == "answer lost":
    receipt("created")
elif mode == "no answer":
    print("Traceback")
else:
    print(json.dumps({"status": "refused", "error": {"code": mode, "message": "the reason"}}))
"""


class Orchard:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.home, self.cwd = root / "claude", root / "work"
        self.bins, self.first = root / "bins", root / "first"
        for folder in (self.home, self.cwd, self.bins, self.first):
            folder.mkdir()
        self.program = self.bins / "rl"
        self.program.write_text(f"#!{sys.executable} -I\n{RINGLEADER}")
        tmux = self.bins / "tmux"
        tmux.touch()
        for program in (self.program, tmux):
            program.chmod(0o700)
        (self.bins / "folder").write_text(project_folder(self.cwd))
        self.launcher = root / "launcher.toml"
        self.launcher.write_text(
            f'path_first = ["{self.first}"]\n[claude]\nhome = "{self.home}"\n'
            'required_secrets = ["FIXTURE_TOKEN"]\n'
        )
        self.launcher.chmod(0o600)
        self.prompt = root / "alder.md"
        self.prompt.write_text("You keep the {orchard}.\n")
        self.original = Original("alder", MODEL, "high", self.prompt, self.cwd)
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
        monkeypatch.setattr(claude_capture, "capture", self.capture)
        monkeypatch.setattr(fork_attach, "original_socket", lambda agent, env: SOCKET)
        monkeypatch.setattr(fork_start, "launch_path", self.launch_path)
        monkeypatch.setattr(fork_start, "start", self.start)
        monkeypatch.setattr(
            fork_start, "pane_of", lambda record, env: self.running.get(record.mark)
        )

    @property
    def folder(self) -> Path:
        return self.root / ".local/state/slimemold/clock/fork-starts"

    def launch_path(self, config: Path, socket: Path, home: Path, env: object) -> str:
        assert (config, socket, home) == (self.launcher, SOCKET, self.home)
        return f"{self.first}:/usr/bin:/bin"

    def capture(self, agent: str, parent: Path, homes: object, **more: object) -> Capture:
        assert (agent, homes) == ("alder", {"claude": self.home})
        copy = parent / f"slimemold-fork-{len(self.captures)}" / session_capture.COPY_NAME
        copy.parent.mkdir(mode=0o700)
        copy.write_text("{}\n")
        copy.chmod(0o400)
        self.captures.append(copy)
        self.during_capture()
        return Capture(SESSION, copy, "ab" * 32, 3, THROUGH)

    def start(
        self, receipt: Receipt, options: Options, env: Mapping[str, str]
    ) -> dict[str, object]:
        self.starts.append((receipt, options))
        mark = f"{len(self.starts):032x}"
        pane = PaneStart(str(self.home), str(self.cwd), ("claude",), ())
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

    def pids(self) -> list[int]:
        found = self.bins / "pids"
        return json.loads(found.read_text()) if found.exists() else []

    def calls(self) -> list[dict[str, object]]:
        calls = self.bins / "calls"
        return (
            [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        )


@pytest.fixture
def orchard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Orchard:
    return Orchard(tmp_path.resolve(), monkeypatch)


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
    assert opened.line == f"Fork of alder. {age}"
    assert age in orchard.starts[0][1].message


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
    assert again.line == f"Back in the fork of alder made at {made}. --new makes another one."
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
            {
                "returncode": 0,
                "stdout": (
                    "verifying claude with /bin/claude (offline, about a minute)...\n"
                    "✓ claude 2.1.355: verified (model-request-capture); recorded in /x\n"
                    "! claude: fork-checkpoint stays refused, its check did not pass: bad fork\n"
                ),
            },
            "claude: fork-checkpoint stays refused, its check did not pass: bad fork",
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


def assert_gone(pids: list[int]) -> None:
    deadline = time.monotonic() + 5.0
    for pid in pids:
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_a_check_that_times_out_is_ended_and_never_forks(
    orchard: Orchard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_attach, "VERIFY_SECONDS", 0.6)
    monkeypatch.setattr(fork_attach, "STOP_WAITS", ((signal.SIGINT, 0.05), (signal.SIGTERM, 0.05)))
    orchard.answers("unsupported_writer", "created")
    orchard.verifies(sleep=20, grandchild=True, stubborn=True)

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
    orchard.verifies(signal=ending.value, sleep=20, grandchild=True)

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
        (Reason.NOT_CLAUDE, "only agents on Claude Code can be forked"),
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


def test_the_original_is_read_from_its_bellhop_entry(tmp_path: Path) -> None:
    command = '["/bin/start", "claude-opus-5-6", "high", "/prompts/alder.md"]'
    config = entry(tmp_path, f'harness = "claude"\ncwd = "/work"\ncommand = {command}')

    assert fork_attach.original("alder", config) == Original(
        "alder", "claude-opus-5-6", "high", Path("/prompts/alder.md"), Path("/work")
    )


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('harness = "pi"', "it runs on pi, and only agents on Claude Code can be forked"),
        ('harness = "claude"', "has no usable start command; run slimemold sync"),
        ('harness = "claude"\ncwd = "/w"\ncommand = ["/s", "m"]', "no usable start command"),
        ('harness = "claude"\ncwd = "/w"\ncommand = ["/s", "m", "warp", "/p"]', "Claude's: warp"),
    ],
)
def test_an_entry_that_cannot_be_forked_is_refused(tmp_path: Path, text: str, said: str) -> None:
    with pytest.raises(Stop) as caught:
        fork_attach.original("alder", entry(tmp_path, text))

    assert (caught.value.code, said in str(caught.value)) == (attach_start.REFUSED, True)
