import json
import os
import select
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold import cli
from slimemold.adapters.antigravity.agy_transcript import transcript_path
from slimemold.adapters.codex.codex_transport import executable_image
from slimemold.commands import common as command_common
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.scheduler.clock_io import JSON
from slimemold.sessions.private_terminal import PrivateTerminalSpawner, stop_bootstrap
from slimemold.spores import (
    attempt_origin,
    attempt_origin_shutdown,
    origin_control,
    spore_start,
)
from slimemold.spores.attempt_origin_shutdown import Processes, observe
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.spores.origin_terminal import TerminalWitness, identity, read_pane
from spores.test_attempt_origin_shutdown import save_finish
from spores.test_origin_control import (
    Fixture,
    proc_image,
    process_observation,
    wait_for,
)

__all__ = ["process_observation"]

pytestmark = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="requires Darwin or Linux process observation"
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "quota_dialog"
QUOTA_FIXTURES = ("without-wait", "with-wait", "with-wait-cursor-left")

MODEL_DIALOG_SCREEN = (
    f"{'─' * 100}\n"
    "\x1b[94m>\x1b[39m \x1b[90mAuto mode: edits & safe commands auto-approved (shift+tab to cycle)\x1b[39m\n"
    f"{'─' * 100}\n"
    "\x1b[1mSwitch Model\x1b[0m\n"
    "  Search: \x1b[7m \x1b[0m\n"
    "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back\n"
)

DIALOG_STUB = """
import json, os, select, sys, termios, tty
from pathlib import Path

screen_path, cursor_text, mode = sys.argv[1], sys.argv[2], sys.argv[3]
cx, cy, cflag = (int(v) for v in cursor_text.strip().split('|')[:3])
screen = Path(screen_path).read_text(encoding='utf-8').splitlines()

def draw(lines, x, y, visible):
    sys.stdout.write('\\x1b[2J\\x1b[H' + '\\r\\n'.join(lines))
    sys.stdout.write(f'\\x1b[{y + 1};{x + 1}H')
    sys.stdout.write('\\x1b[?25h' if visible else '\\x1b[?25l')
    sys.stdout.flush()

rule = '─' * 100
free_prompt = [
    *([''] * 15),
    rule,
    '\\x1b[94m>\\x1b[39m \\x1b[90mAuto mode: edits & safe commands auto-approved (shift+tab to cycle)\\x1b[39m',
    rule,
    'STATUS LINE',
]
draft_prompt = [
    *([''] * 15),
    rule,
    '\\x1b[94m>\\x1b[39m pending draft',
    rule,
    'STATUS LINE',
]
grey_draft_prompt = [
    *([''] * 15),
    rule,
    '\\x1b[94m>\\x1b[39m \\x1b[90mpending draft text\\x1b[39m',
    rule,
    'STATUS LINE',
]
selection_below_prompt = [
    *([''] * 15),
    rule,
    '\\x1b[94m>\\x1b[39m \\x1b[90mAuto mode: edits & safe commands auto-approved (shift+tab to cycle)\\x1b[39m',
    rule,
    '\\x1b[1mSwitch Model\\x1b[0m',
    'Keyboard: ↑/↓ Navigate  enter Select  esc Go Back',
]

fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
try:
    dialog_open = mode not in (
        'reopen-on-first-cd',
        'draft-before-first-cd',
        'draft-between-cds',
        'grey-draft-between-cds',
        'selection-before-first-cd',
        'selection-between-cds',
        'status-tick-between-cds',
        'shift-between-cds',
    )
    draft_cleared = False
    keys = []
    ctrl_d = 0
    if mode in (
        'reopen-on-first-cd',
        'draft-between-cds',
        'grey-draft-between-cds',
        'selection-between-cds',
        'status-tick-between-cds',
        'shift-between-cds',
    ):
        draw(free_prompt, 2, 16, True)
    elif mode == 'draft-before-first-cd':
        draw(draft_prompt, 2, 16, True)
    elif mode == 'selection-before-first-cd':
        draw(selection_below_prompt, 2, 16, True)
    else:
        draw(screen, cx, cy, bool(cflag))
    Path('ready').touch()
    while True:
        if dialog_open and Path('self-close').is_file():
            dialog_open = False
            draw(free_prompt, 2, 16, True)
        if not dialog_open and Path('open-half-redraw').is_file():
            dialog_open = True
            draw(screen, 2, 15, True)
        if not dialog_open and not draft_cleared and Path('clear-draft').is_file():
            draft_cleared = True
            draw(free_prompt, 2, 16, True)
        if not select.select([fd], [], [], 0.01)[0]:
            continue
        data = os.read(fd, 64)
        if not data:
            break
        for byte in data:
            ch = bytes([byte])
            if ch == b'\\x1b':
                keys.append('Escape')
            elif ch == b'\\x04':
                keys.append('C-d')
            elif ch in (b'\\r', b'\\n'):
                keys.append('Enter')
            else:
                keys.append(ch.decode('latin1'))
            Path('keys.json').write_text(json.dumps(keys))
            if dialog_open:
                if ch != b'\\x1b':
                    if (
                        ch in (b'\\r', b'\\n', b'\\x04')
                        or (65 <= byte <= 90)
                        or (97 <= byte <= 122)
                        or ch == b'/'
                    ):
                        Path('violation').write_text(f'forbidden key while dialog open: {keys!r}')
                        sys.exit(2)
                elif mode == 'close' or (mode == 'stay' and Path('allow-close').is_file()):
                    dialog_open = False
                    draw(free_prompt, 2, 16, True)
                elif mode == 'draft':
                    dialog_open = False
                    draw(draft_prompt, 15, 16, True)
                elif mode == 'stay-visible':
                    draw(screen, 2, 15, True)
            else:
                if ch == b'\\x04':
                    ctrl_d += 1
                    if mode == 'reopen-on-first-cd' and ctrl_d == 1:
                        dialog_open = True
                        draw(screen, cx, cy, bool(cflag))
                        continue
                    if mode == 'draft-between-cds' and ctrl_d == 1:
                        draw(draft_prompt, 2, 16, True)
                        continue
                    if mode == 'grey-draft-between-cds' and ctrl_d == 1:
                        draw(grey_draft_prompt, 2, 16, True)
                        continue
                    if mode == 'selection-between-cds' and ctrl_d == 1:
                        draw(selection_below_prompt, 2, 16, True)
                        continue
                    if mode == 'status-tick-between-cds' and ctrl_d == 1:
                        draw(
                            free_prompt[:-1] + ['STATUS LINE 04:30'],
                            2,
                            16,
                            True,
                        )
                        continue
                    if mode == 'shift-between-cds' and ctrl_d == 1:
                        draw(['', *free_prompt], 2, 17, True)
                        continue
                    if ctrl_d == 1:
                        draw(
                            free_prompt[:-1] + ['press ctrl+d again to exit'],
                            2,
                            16,
                            True,
                        )
                    elif ctrl_d == 2:
                        Path('received').write_text('C-d C-d\\n')
                        sys.exit(0)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
"""


def utc(seconds: float) -> str:
    return datetime.fromtimestamp(int(seconds), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class DialogWorker:
    terminal: Fixture
    state_root: Path
    directory: Path
    attempt: str
    finish: str
    report: JSON
    reads: list[float] = field(default_factory=list)
    on_read: Callable[[int], None] = lambda _: None

    @property
    def row(self) -> JSON:
        row: JSON = self.report["sessions"][0]
        return row

    def keys(self) -> list[str]:
        path = self.terminal.home / "keys.json"
        if not path.is_file():
            return []
        loaded: list[str] = json.loads(path.read_text(encoding="utf-8"))
        return loaded

    def assert_no_violation(self) -> None:
        violation = self.terminal.home / "violation"
        assert not violation.exists(), violation.read_text(encoding="utf-8")

    def close_cli(self, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
        status = cli.main(["spore", "close", self.finish])
        captured = capsys.readouterr()
        assert captured.err == "", captured.err
        payload: dict[str, object] = json.loads(captured.out)
        self.assert_no_violation()
        return status, payload

    def retire_cli(self, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
        status = cli.main(["spore", "retire", self.attempt])
        captured = capsys.readouterr()
        assert captured.err == "", captured.err
        payload: dict[str, object] = json.loads(captured.out)
        self.assert_no_violation()
        return status, payload


def _seed_attempt(
    directory: Path,
    app: Path,
    witness: TerminalWitness,
    attempt: str,
    *,
    with_finish: bool,
) -> tuple[str, str, Path]:
    name, session = f"spore-{attempt}", str(uuid4())
    transcript = transcript_path(app, session)
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n", encoding="utf-8")
    start = attempt_origin.OriginStart(
        attempt, (name, "antigravity", attempt), int(time.time()) + 60
    )
    with transaction(directory, initialize=False) as db:
        attempt_origin.reserve(db, directory, start, app_home=app)
    attempt_origin.remember(directory, attempt, witness)
    with transaction(directory, initialize=False) as db:
        db.execute("UPDATE attempt_origin_starts SET native_session_id=?", (session,))
    finish = save_finish(directory, attempt) if with_finish else ""
    return finish, session, transcript


@contextmanager
def dialog_worker(
    monkeypatch: pytest.MonkeyPatch,
    screen_text: str,
    cursor_text: str,
    mode: str,
    *,
    with_finish: bool = True,
) -> Iterator[DialogWorker]:
    if (tmux := shutil.which("tmux")) is None:
        pytest.skip("private tmux unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        home = Path(temp).resolve()
        state_root = home / "state"
        directory = state_root / "slimemold" / "clock"
        app = home / "antigravity"
        directory.mkdir(parents=True, mode=0o700)
        bindings = state_root / BINDINGS_FILE
        bindings.parent.mkdir(parents=True, mode=0o700)
        bindings.touch(mode=0o600)
        receipt = record_request(directory, Request("example", "quota", "lead", "native", "brief"))
        attempt = begin_attempt(directory, receipt).id
        name = f"spore-{attempt}"
        screen_file = home / "dialog.screen"
        screen_file.write_text(screen_text, encoding="utf-8")
        env = {
            "HOME": str(home),
            "XDG_STATE_HOME": str(state_root),
            "PATH": os.pathsep.join((str(Path(tmux).parent), os.defpath)),
            "TERM": "xterm-256color",
        }
        launcher = PrivateTerminalSpawner(
            directory, home, env, "fixture", executable=sys.executable
        )
        sock = home / "origin.sock"
        terminal = launcher._owned_terminal(
            (sys.executable, "-I", "-c", DIALOG_STUB, str(screen_file), cursor_text, mode),
            sock,
            name,
        )
        root = terminal.root
        try:
            wait_for((home / "ready").is_file)
            pane = read_pane(
                sock, terminal.source, root.pid, launcher._client, time.monotonic() + 1
            )
            image = (
                proc_image(pane.process.pid)
                if sys.platform == "linux"
                else executable_image(pane.process.pid)
            )
            assert image is not None
            witness = TerminalWitness(
                sock, terminal.source, identity(root.pid).birth_us, pane, pane.process, image
            )
            fixture = Fixture(home, tmux, env, launcher, root, witness)
            cx, cy, cflag = (int(v) for v in cursor_text.strip().split("|")[:3])
            expected_cursor = (
                b"2|16|1"
                if mode
                in (
                    "reopen-on-first-cd",
                    "draft-before-first-cd",
                    "draft-between-cds",
                    "grey-draft-between-cds",
                    "selection-before-first-cd",
                    "selection-between-cds",
                    "status-tick-between-cds",
                    "shift-between-cds",
                )
                else f"{cx}|{cy}|{cflag}".encode("ascii")
            )
            wait_for(
                lambda: fixture.fmt("#{cursor_x}|#{cursor_y}|#{cursor_flag}") == expected_cursor
            )
            finish, session, transcript = _seed_attempt(
                directory, app, witness, attempt, with_finish=with_finish
            )
            native = witness.native.generation()
            row: JSON = {
                "agent": "antigravity",
                "running": True,
                "remoteHost": None,
                "event": "Stop",
                "phase": "idle",
                "observedAt": utc(time.time()),
                "session": {"id": session, "transcriptPath": str(transcript)},
                "process": {"pid": native.pid, "startedAt": utc(native.started_at)},
            }
            report: JSON = {"protocol": 1, "problems": [], "sessions": [row]}
            worker = DialogWorker(fixture, state_root, directory, attempt, finish, report)

            def native_command(_env: object, args: tuple[str, ...], timeout: float) -> JSON | None:
                assert args == ("hooklinesinker", "sessions", "--json") and timeout > 0
                worker.reads.append(timeout)
                worker.on_read(len(worker.reads))
                return worker.report

            monkeypatch.setenv("XDG_STATE_HOME", str(state_root))
            monkeypatch.setenv("PATH", env["PATH"])
            monkeypatch.setattr(command_common, "calling_agent", lambda _bindings=None: "lead")
            monkeypatch.setattr(spore_start, "native_command", native_command)
            yield worker
            worker.assert_no_violation()
        finally:
            if root.poll() is None:
                stop_bootstrap(root)


def load_fixture(name: str) -> tuple[str, str]:
    screen = (FIXTURES / f"{name}.screen").read_text(encoding="utf-8")
    cursor = (FIXTURES / f"{name}.cursor").read_text(encoding="utf-8")
    return screen, cursor


@pytest.mark.parametrize("fixture_name", QUOTA_FIXTURES)
def test_spore_close_dismisses_quota_dialog_and_quits_all_real_screens(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fixture_name: str,
) -> None:
    screen, cursor = load_fixture(fixture_name)
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker:
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert set(payload) == {
            "attempt",
            "receipt",
            "state",
            "queued",
            "submission",
            "processes",
            "detail",
        }
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert payload["processes"] == {"server": "gone", "supervisor": "gone", "native": "gone"}
        detail = str(payload["detail"])
        assert "quota dialog" in detail.lower()
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["Escape", "C-d", "C-d"]


def test_spore_retire_dismisses_quota_dialog_and_quits(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close", with_finish=False) as worker:
        status, payload = worker.retire_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert "quota dialog" in str(payload["detail"]).lower()
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["Escape", "C-d", "C-d"]


def test_quota_dialog_staying_open_after_escape_refuses_and_retry_works(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "stay") as worker:
        status, first = worker.close_cli(capsys)
        assert status == 0
        assert (first["state"], first["queued"], first["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "stayed open" in str(first["detail"]).lower()
        assert worker.keys() == ["Escape"]
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")

        (worker.terminal.home / "allow-close").touch()
        status2, second = worker.close_cli(capsys)
        assert status2 == 0
        assert (second["state"], second["queued"], second["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert "quota dialog" in str(second["detail"]).lower()
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["Escape", "Escape", "C-d", "C-d"]


def test_draft_after_escape_refuses_and_retry_works_once_cleared(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("without-wait")
    with dialog_worker(monkeypatch, screen, cursor, "draft") as worker:
        status, first = worker.close_cli(capsys)
        assert status == 0
        assert (first["state"], first["queued"], first["submission"]) == (
            "pending",
            False,
            "pending",
        )
        detail = str(first["detail"])
        assert "quota dialog" in detail.lower()
        assert "holds a draft" in detail
        assert worker.keys() == ["Escape"]
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")

        (worker.terminal.home / "clear-draft").touch()
        wait_for(lambda: worker.terminal.fmt("#{cursor_x}|#{cursor_y}|#{cursor_flag}") == b"2|16|1")
        status2, second = worker.close_cli(capsys)
        assert status2 == 0
        assert (second["state"], second["queued"], second["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["Escape", "C-d", "C-d"]


def test_other_dialog_gets_no_key_at_all(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with dialog_worker(monkeypatch, MODEL_DIALOG_SCREEN, "0|5|0|0", "other") as worker:
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "dialog is open" in str(payload["detail"])
        assert worker.keys() == []
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")


def test_client_attaching_between_read_and_escape_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait-cursor-left")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker, ExitStack() as cleanup:
        original_send = origin_control.Control.send

        def attach_before_escape(self: origin_control.Control, command: str) -> None:
            if "send-keys" in command and "Escape" in command:
                cleanup.enter_context(worker.terminal.attached(b"2"))
            original_send(self, command)

        with monkeypatch.context() as patch:
            patch.setattr(origin_control.Control, "send", attach_before_escape)
            status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "client is attached" in str(payload["detail"])
        assert worker.keys() == []
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")

        cleanup.close()
        wait_for(lambda: worker.terminal.fmt("#{session_attached}") == b"0")
        status2, second = worker.close_cli(capsys)
        assert status2 == 0
        assert (second["state"], second["submission"]) == ("exited", "submitted")
        assert worker.keys() == ["Escape", "C-d", "C-d"]


def test_busy_worker_with_quota_dialog_gets_no_key(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker:
        worker.row.update(event="PreInvocation", phase="working")
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "working after PreInvocation" in str(payload["detail"])
        assert worker.keys() == []
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")


def test_worker_becoming_busy_after_escape_gets_no_quit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker:

        def start_turn_after_escape(reads: int) -> None:
            if reads == 3:
                worker.row.update(event="PreInvocation", phase="working")

        worker.on_read = start_turn_after_escape
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        detail = str(payload["detail"])
        assert "quota dialog" in detail.lower()
        assert "working after PreInvocation" in detail
        assert worker.keys() == ["Escape"]
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")


def test_dialog_closing_by_itself_before_escape_skips_escape(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker:
        original_send = origin_control.Control.send

        def close_before_escape(self: origin_control.Control, command: str) -> None:
            if "send-keys" in command and "Escape" in command:
                (worker.terminal.home / "self-close").touch()
                wait_for(
                    lambda: (
                        worker.terminal.fmt("#{cursor_x}|#{cursor_y}|#{cursor_flag}") == b"2|16|1"
                    )
                )
            original_send(self, command)

        monkeypatch.setattr(origin_control.Control, "send", close_before_escape)
        status, first = worker.close_cli(capsys)
        assert status == 0
        assert (first["state"], first["queued"], first["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "changed during the check" in str(first["detail"])
        assert worker.keys() == []

        status2, second = worker.close_cli(capsys)
        assert status2 == 0
        assert (second["state"], second["queued"], second["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["C-d", "C-d"]


def test_second_spore_close_after_refusal_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("without-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker:
        worker.row.update(event="PreInvocation", phase="working")
        status1, refused = worker.close_cli(capsys)
        assert status1 == 0
        assert (refused["state"], refused["submission"]) == ("pending", "pending")
        assert worker.keys() == []

        worker.row.update(event="Stop", phase="idle")
        status2, closed = worker.close_cli(capsys)
        assert status2 == 0
        assert (closed["state"], closed["queued"], closed["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert "quota dialog" in str(closed["detail"]).lower()
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["Escape", "C-d", "C-d"]


def test_quota_dialog_with_visible_cursor_is_refused_with_no_keys(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, _ = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, "2|15|1|0", "close") as worker:
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "dialog is open" in str(payload["detail"])
        assert worker.keys() == []
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")


def test_quota_dialog_staying_open_with_visible_cursor_after_escape_gets_no_quit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "stay-visible") as worker:
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        detail = str(payload["detail"]).lower()
        assert "stayed open" in detail
        assert "closed the quota dialog" not in detail
        assert worker.keys() == ["Escape"]
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")


def test_quota_dialog_opening_with_visible_cursor_after_claim_gets_no_keys(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "reopen-on-first-cd") as worker:
        advance = attempt_origin_shutdown.Request.advance

        def open_half_redraw_after_claim(
            request: attempt_origin_shutdown.Request,
            before: attempt_origin_shutdown.Submission,
            after: attempt_origin_shutdown.Submission,
            timeout: float,
        ) -> bool:
            done = advance(request, before, after, timeout)
            if after == "submitting":
                (worker.terminal.home / "open-half-redraw").touch()
                wait_for(
                    lambda: (
                        b"quota limit reached"
                        in worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
                        and worker.terminal.fmt("#{cursor_x}|#{cursor_y}|#{cursor_flag}")
                        == b"2|15|1"
                    )
                )
            return done

        monkeypatch.setattr(
            attempt_origin_shutdown.Request, "advance", open_half_redraw_after_claim
        )
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "dialog is open" in str(payload["detail"])
        assert worker.keys() == []
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")


def test_dialog_reopening_after_first_ctrl_d_gets_no_second_press_or_enter(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "reopen-on-first-cd") as worker:

        def wait_for_reopened_dialog(reads: int) -> None:
            if reads == 3:
                wait_for(
                    lambda: (
                        b"quota limit reached"
                        in worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
                    )
                )

        worker.on_read = wait_for_reopened_dialog
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "submitting",
        )
        assert "first Ctrl-D was sent" in str(payload["detail"])
        assert worker.keys() == ["C-d"]
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")

        status2, retry = worker.close_cli(capsys)
        assert status2 == 0
        assert (retry["state"], retry["submission"]) == ("pending", "submitting")
        assert worker.keys() == ["C-d"]


def test_client_attaching_between_ctrl_d_presses_stops_and_stays_submitting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker, ExitStack() as cleanup:
        original_send = origin_control.Control.send

        def attach_before_second_ctrl_d(self: origin_control.Control, command: str) -> None:
            if "send-keys" in command and "C-d" in command and "requested" in command:
                cleanup.enter_context(worker.terminal.attached(b"2"))
            original_send(self, command)

        with monkeypatch.context() as patch:
            patch.setattr(origin_control.Control, "send", attach_before_second_ctrl_d)
            status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "submitting",
        )
        detail = str(payload["detail"])
        assert detail.startswith("closed the quota dialog; ")
        assert "first Ctrl-D was sent" in detail
        assert "client is attached" in detail
        assert worker.keys() == ["Escape", "C-d"]
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")


def test_select_error_before_first_ctrl_d_after_escape_returns_to_pending(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker:
        real_select = select.select
        real_send = origin_control.Control.send
        fail_next_write_select = False

        def intercept_send(self: origin_control.Control, command: str) -> None:
            nonlocal fail_next_write_select
            if "C-d" in command and "pressed" in command:
                fail_next_write_select = True
            real_send(self, command)

        def failing_select(
            rlist: list[int], wlist: list[int], xlist: list[int], timeout: float
        ) -> tuple[list[int], list[int], list[int]]:
            nonlocal fail_next_write_select
            if fail_next_write_select and wlist:
                fail_next_write_select = False
                raise OSError("pipe closed before write")
            readable, writable, exceptional = real_select(rlist, wlist, xlist, timeout)
            return list(readable), list(writable), list(exceptional)

        with monkeypatch.context() as patch:
            patch.setattr(origin_control.Control, "send", intercept_send)
            patch.setattr(select, "select", failing_select)
            status1, first = worker.close_cli(capsys)
        assert status1 == 0
        assert (first["state"], first["queued"], first["submission"]) == (
            "pending",
            False,
            "pending",
        )
        detail = str(first["detail"])
        assert detail.startswith("closed the quota dialog; ")
        assert "could not be verified" in detail
        assert worker.keys() == ["Escape"]

        status2, second = worker.close_cli(capsys)
        assert status2 == 0
        assert (second["state"], second["queued"], second["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["Escape", "C-d", "C-d"]


def test_broken_pipe_before_first_ctrl_d_after_escape_returns_to_pending(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A starved stub can miss the dismiss window under load; the budgets are not this test's subject.
    monkeypatch.setattr(origin_control, "DISMISS_WAIT_SECONDS", 30.0)
    monkeypatch.setattr(attempt_origin_shutdown, "SEND_SECONDS", 60.0)
    monkeypatch.setattr(attempt_origin_shutdown, "EXIT_SECONDS", 30.0)
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker:
        real_send = origin_control.Control.send

        def write_to_closed_pipe(self: origin_control.Control, command: str) -> None:
            if "C-d" in command and "pressed" in command:
                r_fd, w_fd = os.pipe()
                os.close(r_fd)
                os.set_blocking(w_fd, False)
                saved = self.input
                self.input = w_fd
                try:
                    real_send(self, command)
                finally:
                    self.input = saved
                    os.close(w_fd)
                return
            real_send(self, command)

        with monkeypatch.context() as patch:
            patch.setattr(origin_control.Control, "send", write_to_closed_pipe)
            status1, first = worker.close_cli(capsys)
        assert status1 == 0
        assert (first["state"], first["queued"], first["submission"]) == (
            "pending",
            False,
            "pending",
        )
        detail = str(first["detail"])
        assert detail.startswith("closed the quota dialog; ")
        assert "could not be verified" in detail
        assert worker.keys() == ["Escape"]

        status2, second = worker.close_cli(capsys)
        assert status2 == 0
        assert (second["state"], second["queued"], second["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["Escape", "C-d", "C-d"]


def test_broken_pipe_on_second_ctrl_d_stays_submitting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A starved stub can miss the dismiss window under load; the budgets are not this test's subject.
    monkeypatch.setattr(origin_control, "DISMISS_WAIT_SECONDS", 30.0)
    monkeypatch.setattr(attempt_origin_shutdown, "SEND_SECONDS", 60.0)
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "close") as worker:
        real_send = origin_control.Control.send

        def write_to_closed_pipe(self: origin_control.Control, command: str) -> None:
            if "C-d" in command and "requested" in command:
                r_fd, w_fd = os.pipe()
                os.close(r_fd)
                os.set_blocking(w_fd, False)
                saved = self.input
                self.input = w_fd
                try:
                    real_send(self, command)
                finally:
                    self.input = saved
                    os.close(w_fd)
                return
            real_send(self, command)

        with monkeypatch.context() as patch:
            patch.setattr(origin_control.Control, "send", write_to_closed_pipe)
            status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "submitting",
        )
        detail = str(payload["detail"])
        assert detail.startswith("closed the quota dialog; first Ctrl-D was sent")
        assert worker.keys() == ["Escape", "C-d"]


def test_draft_with_cursor_before_first_char_gets_no_ctrl_d(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "draft-before-first-cd") as worker:
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "holds a draft" in str(payload["detail"])
        assert worker.keys() == []
        pane_text = worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
        assert b"> pending draft" in pane_text


def test_draft_appearing_between_ctrl_d_presses_gets_no_second_ctrl_d(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "draft-between-cds") as worker:

        def wait_for_draft(reads: int) -> None:
            if reads == 3:
                wait_for(
                    lambda: (
                        b"pending draft"
                        in worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
                    )
                )

        worker.on_read = wait_for_draft
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "submitting",
        )
        detail = str(payload["detail"])
        assert "first Ctrl-D was sent" in detail
        assert "holds a draft" in detail
        assert worker.keys() == ["C-d"]
        pane_text = worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
        assert b"> pending draft" in pane_text


def test_status_line_changing_between_ctrl_d_presses_still_exits(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "status-tick-between-cds") as worker:

        def wait_for_tick(reads: int) -> None:
            if reads == 3:
                wait_for(
                    lambda: (
                        b"STATUS LINE 04:30"
                        in worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
                    )
                )

        worker.on_read = wait_for_tick
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "exited",
            True,
            "submitted",
        )
        assert worker.terminal.root.wait(timeout=2) == 0
        assert worker.keys() == ["C-d", "C-d"]


def test_prompt_row_shifting_between_ctrl_d_presses_gets_no_second_ctrl_d(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "shift-between-cds") as worker:

        def wait_for_shift(reads: int) -> None:
            if reads == 3:
                wait_for(
                    lambda: (
                        worker.terminal.fmt("#{cursor_x}|#{cursor_y}|#{cursor_flag}") == b"2|17|1"
                    )
                )

        worker.on_read = wait_for_shift
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "submitting",
        )
        assert "first Ctrl-D was sent" in str(payload["detail"])
        assert worker.keys() == ["C-d"]


def test_grey_draft_replacing_hint_between_ctrl_d_presses_gets_no_second_ctrl_d(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "grey-draft-between-cds") as worker:

        def wait_for_grey_draft(reads: int) -> None:
            if reads == 3:
                wait_for(
                    lambda: (
                        b"pending draft text"
                        in worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
                    )
                )

        worker.on_read = wait_for_grey_draft
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "submitting",
        )
        detail = str(payload["detail"])
        assert "first Ctrl-D was sent" in detail
        assert "holds a draft" in detail
        assert worker.keys() == ["C-d"]
        pane_text = worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
        assert b"> pending draft text" in pane_text


def test_selection_dialog_with_visible_cursor_before_first_press_gets_no_keys(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "selection-before-first-cd") as worker:
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "pending",
        )
        assert "dialog is open" in str(payload["detail"])
        assert worker.keys() == []
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")


def test_selection_dialog_with_visible_cursor_between_ctrl_d_presses_gets_no_second_ctrl_d(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    screen, cursor = load_fixture("with-wait")
    with dialog_worker(monkeypatch, screen, cursor, "selection-between-cds") as worker:

        def wait_for_selection(reads: int) -> None:
            if reads == 3:
                wait_for(
                    lambda: (
                        b"Switch Model"
                        in worker.terminal.command("capture-pane", "-p", "-t", worker.terminal.pane)
                    )
                )

        worker.on_read = wait_for_selection
        status, payload = worker.close_cli(capsys)
        assert status == 0
        assert (payload["state"], payload["queued"], payload["submission"]) == (
            "pending",
            False,
            "submitting",
        )
        detail = str(payload["detail"])
        assert "first Ctrl-D was sent" in detail
        assert "dialog is open" in detail
        assert worker.keys() == ["C-d"]
        assert observe(worker.terminal.witness) == Processes("live", "live", "live")
