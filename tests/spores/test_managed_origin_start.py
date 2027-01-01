import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

import slimemold
from runtime.test_self_exit import NOW, binding, store
from slimemold import cli
from slimemold.adapters.antigravity import agy_transcript
from slimemold.commands import common as _cmd_common
from slimemold.config import service_policy
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import (
    attempt_finish,
    attempt_observed,
    attempt_origin,
    attempt_origin_shutdown,
    attempt_start,
    origin_control,
    origin_observer,
    spore_start,
)
from slimemold.spores.attempt_readiness import saved_exchange
from slimemold.spores.attempt_start import ObserveOrigin, recorded_start
from slimemold.spores.dispatch import begin_attempt, transaction
from slimemold.spores.origin_observer import OriginProgram
from slimemold.spores.origin_terminal import Identity, Pane, TerminalWitness
from spores.test_attempt_origin_shutdown import save_finish


@dataclass(frozen=True)
class Observer:
    app_home: Path
    observe: ObserveOrigin

    def __call__(self, argv: tuple[str, ...], inputs: Mapping[str, str], deadline: int) -> object:
        return self.observe(argv, inputs, deadline)


@pytest.fixture
def runtime() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        yield Path(name)


class Site:
    bootstrap: tuple[str, ...] | None = None
    python_image = Path(sys.executable).resolve()
    native_image = Path(sys.executable).resolve()

    def __init__(self, base: Path, runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.app = base / "antigravity"
        self.app.mkdir(mode=0o700)
        self.config = base / "config/slimemold/config.toml"
        self.config.parent.mkdir(parents=True)
        self.directory = base / "state/slimemold/clock"
        self.wrapper = base / "bin/fleet-antigravity"
        self.wrapper.parent.mkdir()
        self.launcher = base / "fleet/launch"
        self.launcher.parent.mkdir()
        self.launcher.symlink_to(sys.executable)
        self.wrapper.symlink_to("../fleet/launch")
        self.agy = self.wrapper.with_name("agy")
        self.agy.symlink_to(sys.executable)
        self.runtime = runtime
        self.launches: list[tuple[str, int, TerminalWitness]] = []
        self.initial_message = "Check a disposable diagnosis."
        self.brief = base / "brief"
        self.brief.write_text(self.initial_message)
        self.session = str(uuid4())
        self.transcript = agy_transcript.transcript_path(self.app, self.session)
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text('{"type":"PLANNER_RESPONSE","source":"MODEL","status":"DONE"}\n')
        self.receipt_id = f"bh_{uuid4().hex[:12]}"
        self.sends: list[tuple[str, ...]] = []
        self.binding_id = f"binding-{uuid4().hex}"
        self.retained: list[str] = []
        self.reported_root = self.session
        self.hls_reads = 0
        self.activity: JSON = {"event": "PreInvocation", "phase": "working"}
        self.swap_root_after: int | None = None
        self.caller_pid = 200
        self.policy = base / "policy/slimemold/clock.toml"
        self.policy.parent.mkdir(parents=True)
        self.policy.write_text('clock_recipients = ["lead"]\n')
        spores = base / "agents/spores"
        spores.mkdir(parents=True)
        (spores.parent / "AGENTS.md").write_text("Fixture fleet role.\n")
        (spores / "AGENTS.md").write_text("Fixture worker role.\n")
        (spores / "profiles.toml").write_text(
            '[native]\nharness="antigravity"\nmodel="example-native"\neffort="medium"\n'
        )
        self.config.write_text(
            f'agents_dir="../../agents"\nprompt_dir="prompts"\nwrapper_dir="../../bin"\n'
            f'bellhop_config="../bellhop/config.toml"\ndefault_cwd={json.dumps(str(base))}\n'
            f"[homes]\n[antigravity_spore]\nhome={json.dumps(str(self.app))}\n"
            f"bootstrap_python={json.dumps(sys.executable)}\nnative_entry={json.dumps(str(self.agy))}\n"
        )
        monkeypatch.setenv("XDG_CONFIG_HOME", str(base / "config"))
        monkeypatch.setenv("XDG_STATE_HOME", str(base / "state"))
        monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(self.runtime))
        bindings = store(
            base / "state" / BINDINGS_FILE, ("lead", *binding(pid=200)[1:]), schema="4"
        )
        bindings.chmod(0o600)
        monkeypatch.setattr(_cmd_common, "processes", self.processes)
        monkeypatch.setattr(
            service_policy,
            "installed_policy",
            lambda: service_policy.read_policy(self.policy.parent.parent, os.getuid()),
        )
        monkeypatch.setattr(spore_start, "host_platform", "darwin")
        monkeypatch.setattr(spore_start, "OriginObserver", self.observer)
        monkeypatch.setattr(spore_start, "native_command", self.call)

    def processes(self) -> dict[int, Process]:
        return {
            os.getpid(): Process(self.caller_pid, NOW, "slimemold"),
            200: Process(1, NOW, "pi"),
            1: Process(0, NOW, "init"),
        }

    def observer(
        self,
        directory: Path,
        cwd: Path,
        env: Mapping[str, str],
        socket: Path,
        program: OriginProgram,
    ) -> Observer:
        assert directory == self.directory and cwd == self.app.parent
        assert env["BELLHOP_RUNTIME_DIR"] == str(self.runtime)
        assert program == OriginProgram(
            self.launcher.resolve(),
            self.bootstrap or (sys.executable, "-I", str(self.wrapper)),
            self.python_image,
            self.native_image,
            self.app,
        )

        def observe(
            argv: tuple[str, ...], inputs: Mapping[str, str], deadline: int
        ) -> TerminalWitness:
            attempt = inputs["SLIMEMOLD_ATTEMPT_ID"]
            name = f"spore-{attempt}"
            assert argv[:3] == ("fleet-antigravity", "example-native", "medium")
            assert argv[4:] == (
                "--",
                (
                    f"{attempt_start.opening(name)}\n"
                    f"Task example/diagnosis from lead:\n{self.initial_message}"
                ),
            )
            assert Path(argv[3]).stem == name
            parent = Identity(38, 24, 99_000_000)
            native = Identity(42, 38, 100_000_003)
            witness = TerminalWitness(
                socket,
                (1, 2),
                98_000_000,
                Pane(b"$0", b"%0", parent, name),
                native,
                str(Path(sys.executable).resolve()),
            )
            record = Path(inputs["SLIMEMOLD_ORIGIN_FILE"])
            record.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "attempt_id": attempt,
                        "handle": name,
                        "harness": "antigravity",
                        "launch_id": attempt,
                        "native_session_id": self.session,
                        "process": asdict(native.generation()),
                    }
                )
            )
            record.chmod(0o600)
            self.launches.append((attempt, deadline, witness))
            return witness

        return Observer(self.app, observe)

    def call(self, _env: Mapping[str, str], args: tuple[str, ...], budget: float) -> JSON:
        assert 0 < budget <= 4
        ((attempt, _, witness),) = self.launches
        envelope: JSON = {"schema_version": 1, "status": "ok", "warnings": []}
        started = "1970-01-01T00:01:40Z"
        match args[:2]:
            case "callboard", "who":
                return envelope | {
                    "participants": [
                        {"handle": f"spore-{attempt}", "kind": "agent", "route": self.session}
                    ]
                }
            case "hooklinesinker", "sessions":
                if len(args) == 5 and args[2] == "retain" and args[4] == "--json":
                    self.retained.append(args[3])
                    return {
                        "protocol": 1,
                        "bindingId": args[3],
                        "retained": True,
                        "problems": [],
                    }
                self.hls_reads += 1
                if self.swap_root_after is not None and self.hls_reads > self.swap_root_after:
                    self.reported_root = str(uuid4())
                return {
                    "protocol": 1,
                    "problems": [],
                    "sessions": [
                        self.activity
                        | {
                            "bindingId": self.binding_id,
                            "agent": "antigravity",
                            "running": True,
                            "remoteHost": None,
                            "process": {"pid": witness.native.pid, "startedAt": started},
                            "session": {
                                "id": self.reported_root,
                                "transcriptPath": str(self.transcript),
                            },
                        }
                    ],
                }
            case "bellhop", "send":
                self.sends.append(args)
            case "bellhop", "status":
                assert args[2] == self.receipt_id
            case _:
                raise AssertionError(args)
        sent = self.sends[-1]
        assert sent[4] == self.session and sent[6:] == (
            "--from",
            "slimemold",
            "--session-only",
            "--json",
        )
        message = {
            "id": self.receipt_id,
            "state": "confirmed",
            "key": sent[3],
            "sender": "slimemold",
            "target": {
                "kind": "session",
                "agent": None,
                "session_id": self.session,
                "harness": "antigravity",
                "process_generation": {
                    "pid": witness.native.pid,
                    "started_at": started,
                },
            },
        }
        return envelope | ({"message": message} if args[1] == "send" else {"messages": [message]})

    def append_reply(self, report: JSON | None = None, *, startup_line: str | None = None) -> None:
        sent = self.sends[-1]
        body = sent[5]
        if report is None:
            reply = startup_line if startup_line is not None else body.splitlines()[-1]
        else:
            attempt, _, _ = self.launches[0]
            challenge = sent[3].rsplit("-", 1)[-1]
            reply = f"FINISH_REPORT {attempt} {challenge} " + json.dumps(report)
        rows = [
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n[bellhop {self.receipt_id} from slimemold] {body}\n</USER_REQUEST>",
            },
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": reply},
        ]
        with self.transcript.open("a") as stream:
            stream.writelines(json.dumps(row) + "\n" for row in rows)

    def dispatch(self, capsys: pytest.CaptureFixture[str]) -> str:
        assert (
            cli.main(
                [
                    "dispatch",
                    "--project",
                    "example",
                    "--task",
                    "diagnosis",
                    "--profile",
                    "native",
                    "--brief",
                    str(self.brief),
                ]
            )
            == 0
        )
        receipt: str = json.loads(capsys.readouterr().out)["receipt"]
        return receipt

    def start_ready(self, capsys: pytest.CaptureFixture[str]) -> str:
        args = ["spore", "start", self.dispatch(capsys)]
        assert cli.main(args) == 0
        first = json.loads(capsys.readouterr().out)
        assert first["state"] == "waiting"
        self.append_reply()
        assert cli.main(args) == 0
        ready = json.loads(capsys.readouterr().out)
        assert (ready["state"], ready["session"]) == ("ready", self.session)
        attempt: str = ready["attempt"]
        return attempt

    def new_exchange(self) -> None:
        self.sends.clear()
        self.receipt_id = f"bh_{uuid4().hex[:12]}"

    def check_exit(
        self,
        args: list[str],
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        attempt: str,
    ) -> None:
        ((_, _, terminal),) = self.launches
        births = {
            terminal.server: terminal.server_birth_us,
            terminal.pane.process.pid: terminal.pane.process.birth_us,
            terminal.native.pid: terminal.native.birth_us,
        }
        gone: set[int] = set()
        unverified: set[int] = set()
        checked: list[int] = []

        def process(pid: int) -> SimpleNamespace:
            with transaction(self.directory, initialize=False, exclusive=True, timeout=0) as db:
                request = db.execute(
                    "SELECT kind FROM attempt_origin_shutdowns WHERE attempt_id=?", (attempt,)
                ).fetchone()
                assert request == (args[1],)
            checked.append(pid)
            if pid in unverified:
                raise PermissionError(pid)
            if pid in gone:
                raise ProcessLookupError(pid)
            return SimpleNamespace(started_us=births[pid])

        monkeypatch.setattr(attempt_origin_shutdown, "read_process", process)
        monkeypatch.setattr(
            attempt_origin_shutdown, "request_quit", lambda *_, **__: pytest.fail("sent input")
        )
        self.activity = {"event": "PreInvocation", "phase": "working"}
        assert cli.main(args) == 0
        pending = json.loads(capsys.readouterr().out)
        assert (pending["state"], pending["queued"], pending["processes"]) == (
            "pending",
            False,
            {"server": "live", "supervisor": "live", "native": "live"},
        )
        assert pending["submission"] == "pending"
        assert "working after PreInvocation" in pending["detail"]
        gone.update((terminal.server, terminal.pane.process.pid))
        unverified.add(terminal.native.pid)
        assert cli.main(args) == 0
        partial = json.loads(capsys.readouterr().out)
        assert (partial["receipt"], partial["state"], partial["processes"]) == (
            pending["receipt"],
            "pending",
            {"server": "gone", "supervisor": "gone", "native": "unverified"},
        )
        unverified.clear()
        gone.add(terminal.native.pid)
        assert cli.main(args) == 0
        exited = json.loads(capsys.readouterr().out)
        assert (exited["receipt"], exited["state"], exited["processes"]) == (
            pending["receipt"],
            "exited",
            {"server": "gone", "supervisor": "gone", "native": "gone"},
        )
        assert (exited["queued"], exited["submission"]) == (False, "pending")
        assert set(checked) == set(births)
        assert cli.main(args) == 0
        assert json.loads(capsys.readouterr().out) == exited


@pytest.mark.parametrize("explicit_launcher", [False, True])
def test_original_reply_only_credits_the_configured_origin(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    explicit_launcher: bool,
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    if explicit_launcher:
        site.launcher = site.launcher.rename(tmp_path.resolve() / "configured-consumer")
        site.wrapper.unlink()
        site.wrapper.symlink_to(site.launcher)
        with site.config.open("a") as config:
            config.write(f"launcher_source = {json.dumps(str(site.launcher))}\n")
    args = ["spore", "start", site.dispatch(capsys)]
    assert cli.main(args) == 0
    attempt, deadline, witness = site.launches[0]
    assert json.loads(capsys.readouterr().out) == {
        "attempt": attempt,
        "state": "waiting",
        "session": None,
        "detail": "waiting for verified startup delivery and reply",
    }
    site.config.unlink()
    site.append_reply()
    site.reported_root = str(uuid4())
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    site.reported_root = site.session
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "attempt": attempt,
        "state": "ready",
        "session": site.session,
        "detail": "original session answered the startup check",
    }
    assert len(site.sends) == 2
    assert site.launches == [(attempt, deadline, witness)]
    with transaction(site.directory, initialize=False, read_only=True) as db:
        origin = attempt_origin.stored(db, attempt)
        assert origin == attempt_origin.OriginStart(
            attempt,
            (f"spore-{attempt}", "antigravity", attempt),
            deadline,
            witness.native.generation(),
            site.session,
        )
        assert attempt_origin.managed_home(db, attempt) == site.app
        assert attempt_origin.saved_terminal(db, attempt) == witness
        assert saved_exchange(db, attempt) is None
        assert recorded_start(db, attempt, initialize=False) is None


def test_an_origin_without_wrappers_starts_through_the_packaged_launcher(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    site.wrapper.unlink()
    launcher_file = site.config.with_name("launcher.toml")
    launcher_file.write_text(f'path_first = ["{site.agy.parent}"]\n[claude]\nhome = "{site.app}"\n')
    launcher_file.chmod(0o600)
    site.config.write_text(
        site.config.read_text().replace(
            'wrapper_dir="../../bin"', f"launcher_file={json.dumps(str(launcher_file))}"
        )
    )
    site.config.write_text(
        site.config.read_text().split("[homes]")[0]
        + f'[homes]\nantigravity = "{site.app}"\n[antigravity_spore]\n'
    )
    site.python_image = Path(shutil.copy("/usr/bin/false", site.app.parent / "python"))
    monkeypatch.setattr(origin_observer, "executable_image", lambda pid: str(site.python_image))
    site.agy.unlink()
    site.native_image = Path(shutil.copy("/usr/bin/true", site.app.parent / "native"))
    site.agy.symlink_to(site.native_image)
    site.launcher = Path(slimemold.__file__).with_name("launch.py")
    module = (sys.executable, "-I", "-m", "slimemold.launch")
    site.bootstrap = (*module, "--config", str(launcher_file), "antigravity")

    assert cli.main(["spore", "start", site.dispatch(capsys)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    assert len(site.launches) == 1


def test_spore_start_honors_explicit_images_for_wrapper_entries(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    site.agy.unlink()
    site.agy.write_text("#!/bin/sh\nexit 1\n")
    site.agy.chmod(0o700)
    site.native_image = Path(shutil.copy("/usr/bin/true", site.app.parent / "native"))
    site.python_image = Path(shutil.copy("/usr/bin/false", site.app.parent / "python"))
    bootstrap = site.app.parent / "bin/python"
    bootstrap.symlink_to(sys.executable)
    site.bootstrap = (str(bootstrap), "-I", str(site.wrapper))
    site.config.write_text(
        site.config.read_text().split("[homes]")[0]
        + f'[homes]\nantigravity = "other"\n[antigravity_spore]\nhome = "{site.app}"\n'
        + f'bootstrap_python = "{bootstrap}"\npython_image = "../../python"\n'
        + 'native_entry = "../../bin/agy"\nnative_image = "../../native"\n'
    )
    assert cli.main(["spore", "start", site.dispatch(capsys)]) == 0
    assert len(site.launches) == 1


@pytest.fixture
def native_site(tmp_path: Path, runtime: Path, monkeypatch: pytest.MonkeyPatch) -> Site:
    return Site(tmp_path.resolve(), runtime, monkeypatch)


@pytest.mark.parametrize("explicit", [True, False], ids=["configured", "account-default"])
def test_legacy_wrapper_uses_its_own_agy_despite_launcher_path_first(
    native_site: Site,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    explicit: bool,
) -> None:
    site = native_site
    home = site.app.parent
    monkeypatch.setenv("HOME", str(home))
    competing = home / "other"
    competing.mkdir()
    (competing / "agy").symlink_to("/usr/bin/false")
    launcher_file = home / ".config/slimemold/launcher.toml"
    launcher_file.parent.mkdir(parents=True)
    launcher_file.write_text(f'path_first = ["{competing}"]\n[claude]\nhome = "{site.app}"\n')
    launcher_file.chmod(0o600)
    if explicit:
        site.config.write_text(f'launcher_file = "{launcher_file}"\n' + site.config.read_text())

    assert cli.main(["spore", "start", site.dispatch(capsys)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    assert len(site.launches) == 1


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        ("runtime", "cannot identify the runtime Python image"),
        ("missing", "requires an executable agy"),
        ("script", "set native_image for an agy script"),
        ("bootstrap_python", "executable bootstrap_python"),
        ("python_image", "executable python_image"),
        ("native_entry", "executable native_entry"),
        ("native_image", "executable native_image"),
    ],
)
def test_spore_start_refuses_unusable_programs(
    native_site: Site,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
    error: str,
) -> None:
    site = native_site
    receipt = site.dispatch(capsys)
    config = site.config.read_text().split("[homes]")[0]
    config += f'[homes]\nantigravity = "{site.app}"\n[antigravity_spore]\n'
    monkeypatch.setattr(origin_observer, "executable_image", lambda pid: str(site.python_image))
    if fault == "runtime":
        monkeypatch.setattr(origin_observer, "executable_image", lambda pid: None)
    elif fault == "missing":
        site.agy.unlink()
        monkeypatch.setenv("PATH", str(site.agy.parent))
    elif fault == "script":
        site.agy.unlink()
        site.agy.write_text("#!/bin/sh\nexit 1\n")
        site.agy.chmod(0o700)
    else:
        config += f'{fault} = "missing"\n'
    site.config.write_text(config)
    monkeypatch.setattr(spore_start, "OriginObserver", lambda *_: pytest.fail("created observer"))
    assert cli.main(["spore", "start", receipt]) == 1
    assert error in capsys.readouterr().err


@pytest.mark.parametrize("reply", ["exact", "miscopied", "silent"])
def test_startup_answer_line_and_deadline_detail(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reply: str,
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    receipt = site.dispatch(capsys)
    args = ["spore", "start", receipt]
    now = float(int(time.time()))
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(
        attempt_observed, "Controller", partial(attempt_observed.Controller, clock=lambda: now)
    )

    assert cli.main(args) == 0
    attempt, deadline, _ = site.launches[0]
    assert json.loads(capsys.readouterr().out)["state"] == "waiting"
    (send,) = site.sends
    challenge = send[3].rsplit("-", 1)[-1]
    assert send[5].splitlines()[-1] == f"STARTUP_ANSWER {challenge}"
    assert f"spore-{attempt}" not in send[5]

    now += 5
    if reply == "exact":
        site.append_reply()
        assert cli.main(args) == 0
        ready = json.loads(capsys.readouterr().out)
        assert (ready["state"], ready["session"]) == ("ready", site.session)
        return
    if reply == "miscopied":
        site.append_reply(startup_line=f"STARTUP_ANSWER {challenge[:18]}{attempt[-12:]}")
    assert cli.main(args) == 0
    pending = json.loads(capsys.readouterr().out)
    assert (pending["state"], pending["session"]) == ("waiting", None)
    if reply == "miscopied":
        with site.transcript.open("a") as stream:
            stream.write(
                '{"type":"USER_INPUT","source":"USER_EXPLICIT","status":"DONE",'
                '"content":"A later turn"}\n'
            )

    now = float(deadline)
    assert cli.main(args) == 1
    failed = json.loads(capsys.readouterr().out)
    failure_detail = {
        "miscopied": "deadline-expired: incorrect startup reply",
        "silent": "deadline-expired",
    }[reply]
    assert (failed["state"], failed["detail"]) == ("failed", failure_detail)
    assert site.sends == [send]


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("unsupported", "unsupported spore start harness: antigravity"),
        ("unconfigured", "requires [antigravity_spore] configuration"),
        ("configured", "the Bellhop runtime path is too long for the Antigravity terminal socket"),
    ],
)
def test_origin_only_validates_socket_when_supported_and_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
    error: str,
) -> None:
    base = tmp_path.resolve()
    runtime = base / ("r" * 104)
    runtime.mkdir(mode=0o700)
    site = Site(base, runtime, monkeypatch)
    if scenario == "unsupported":
        monkeypatch.setattr(spore_start, "host_platform", "linux")
    elif scenario == "unconfigured":
        site.config.write_text(site.config.read_text().split("[antigravity_spore]", 1)[0])
    assert cli.main(["spore", "start", site.dispatch(capsys)]) == 1
    assert error in capsys.readouterr().err
    assert site.launches == []
    with transaction(site.directory, initialize=False, read_only=True) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('attempt_starts', 'attempt_origin_starts')"
            ).fetchall()
            == []
        )


@pytest.mark.parametrize(
    "case",
    [
        ("public-home", "original-session directory is not private"),
        ("linked-home", "expected a canonical dedicated antigravity home"),
        ("other-wrapper", "fleet-antigravity must resolve to the configured launcher source"),
        ("other-agy", "Antigravity launch PATH does not resolve the configured agy entry"),
    ],
)
def test_cli_refuses_untrusted_origin_launch_configuration(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[str, str],
) -> None:
    fault, error = case
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    match fault:
        case "public-home":
            site.app.chmod(0o755)
        case "linked-home":
            backing = site.app.parent / "real"
            backing.mkdir()
            moved = site.app.rename(backing / "antigravity")
            site.app.symlink_to(moved, target_is_directory=True)
        case "other-wrapper":
            site.wrapper.unlink()
            site.wrapper.symlink_to("/usr/bin/false")
        case "other-agy":
            site.agy.unlink()
            site.agy.symlink_to("/usr/bin/false")
            config = site.config.read_text().replace(
                f"native_entry={json.dumps(str(site.agy))}",
                f"native_entry={json.dumps(sys.executable)}",
            )
            site.config.write_text(config)
    monkeypatch.setattr(spore_start, "OriginObserver", lambda *_: pytest.fail("created observer"))
    receipt = site.dispatch(capsys)
    assert cli.main(["spore", "start", receipt]) == 1
    assert error in capsys.readouterr().err
    attempt = begin_attempt(site.directory, receipt).id
    with transaction(site.directory, initialize=False, read_only=True) as db:
        assert attempt_origin.stored(db, attempt) is None


def test_policy_denies_before_an_origin_can_launch(
    marker_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site = Site(marker_dir.parent, marker_dir.parent / "run", monkeypatch)
    marker = marker_dir / "paused"
    marker.touch()
    site.policy.write_text(
        f'pause_marker = {json.dumps(str(marker))}\nclock_recipients = ["lead"]\n'
    )
    assert cli.main(["spore", "start", site.dispatch(capsys)]) == 0
    held = json.loads(capsys.readouterr().out)
    assert (held["state"], held["detail"]) == ("paused", "pause marker present")
    assert site.launches == []
    with transaction(site.directory, initialize=False, read_only=True) as db:
        assert attempt_origin.stored(db, held["attempt"]) is None
        assert saved_exchange(db, held["attempt"]) is None


def test_lost_witness_write_cannot_relaunch_or_rebind(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    args = ["spore", "start", site.dispatch(capsys)]

    def busy(*_args: object) -> attempt_origin.OriginProgress:
        raise sqlite3.OperationalError("fixture: database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(attempt_origin, "remember", busy)
        assert cli.main(args) == 1
    assert "database is locked" in capsys.readouterr().err
    site.config.unlink()
    assert cli.main(args) == 0
    ((attempt, deadline, witness),) = site.launches
    assert json.loads(capsys.readouterr().out) == {
        "attempt": attempt,
        "state": "waiting",
        "session": None,
        "detail": "no observed native generation",
    }
    assert site.sends == []
    with transaction(site.directory, initialize=False, read_only=True) as db:
        origin = attempt_origin.stored(db, attempt)
        assert origin == attempt_origin.OriginStart(
            attempt,
            (f"spore-{attempt}", "antigravity", attempt),
            deadline,
        )
    monkeypatch.setattr(time, "time", lambda: deadline + 1)
    assert cli.main(args) == 1
    assert (
        json.loads(capsys.readouterr().out)["detail"]
        == "no verified original native session by deadline"
    )
    assert site.launches == [(attempt, deadline, witness)]


def test_retire_rechecks_lead_after_observing_original_processes_gone(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    attempt = site.start_ready(capsys)

    def gone(_pid: int) -> None:
        site.caller_pid = 1
        raise ProcessLookupError

    monkeypatch.setattr(attempt_origin_shutdown, "read_process", gone)
    assert cli.main(["spore", "retire", attempt]) == 1
    assert "expected exactly one bound session" in capsys.readouterr().err
    with transaction(site.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT kind, exited_at FROM attempt_origin_shutdowns WHERE attempt_id=?", (attempt,)
        ).fetchone() == ("retire", None)


def test_lead_can_finish_only_after_rechecking_the_staged_original_report(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    attempt = site.start_ready(capsys)
    site.activity = {"event": "Stop", "phase": "idle"}
    site.config.unlink()
    site.new_exchange()
    finish = ["spore", "finish", "--attempt", attempt]
    plain = {
        "outcome": "diagnosed",
        "summary": "Counted names (fixture).",
        "evidence": {"count": "2"},
    }
    assert cli.main(finish) == 0
    prompt = json.loads(capsys.readouterr().out)
    site.append_reply(plain)
    assert cli.main(finish) == 0
    staged = json.loads(capsys.readouterr().out)
    assert (staged["state"], staged["report"], staged["receipt"]) == ("waiting", plain, None)
    assert staged["challenge"] == prompt["challenge"]
    assert (
        cli.main(["spore", "accept", attempt, "--diagnosed", "count", "2", "fixture source"]) == 0
    )
    assert json.loads(capsys.readouterr().out)["accepted_at"] > 0

    site.swap_root_after = site.hls_reads + 1
    assert cli.main(finish) == 0
    race = json.loads(capsys.readouterr().out)
    assert (race["state"], race["detail"]) == (
        "waiting",
        "current original root or report changed during observation",
    )
    with transaction(site.directory, initialize=False, read_only=True) as db:
        assert attempt_finish.origin_finish_receipt(db, attempt) is None
    site.swap_root_after = None
    site.reported_root = site.session
    assert cli.main(finish) == 0
    complete = json.loads(capsys.readouterr().out)
    assert (complete["state"], complete["challenge"]) == ("finished", prompt["challenge"])
    assert len(site.sends) == 1
    site.reported_root = str(uuid4())
    assert cli.main(finish) == 0
    assert json.loads(capsys.readouterr().out) == complete

    site.reported_root = site.session
    site.check_exit(["spore", "close", complete["receipt"]], capsys, monkeypatch, attempt)


def test_early_retire_does_not_send_input_or_certify_a_partial_exit(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    receipt = site.dispatch(capsys)
    start = ["spore", "start", receipt]
    assert cli.main(start) == 0
    attempt = json.loads(capsys.readouterr().out)["attempt"]
    retire = ["spore", "retire", attempt]
    site.caller_pid = 1
    assert cli.main(retire) == 1
    assert "expected exactly one bound session" in capsys.readouterr().err
    site.caller_pid = 200
    site.check_exit(retire, capsys, monkeypatch, attempt)
    assert cli.main(start) == 1
    assert "this attempt has a retirement request" in capsys.readouterr().err
    assert cli.main(["spore", "finish", "--attempt", attempt]) == 1
    assert "finish requires verified original-conversation readiness" in capsys.readouterr().err


@pytest.mark.parametrize("outcome", ["exited", "submitted", "submitting"])
def test_retire_reports_the_sent_quit_and_whether_the_worker_exited(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    attempt = site.start_ready(capsys)
    ((_, _, witness),) = site.launches
    site.activity = {
        "event": "Stop",
        "phase": "idle",
        "observedAt": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    births = {
        witness.server: witness.server_birth_us,
        witness.pane.process.pid: witness.pane.process.birth_us,
        witness.native.pid: witness.native.birth_us,
    }

    def process(pid: int) -> SimpleNamespace:
        if pid not in births:
            raise ProcessLookupError(pid)
        return SimpleNamespace(started_us=births[pid])

    def send(
        target: TerminalWitness,
        _env: Mapping[str, str],
        _deadline: float,
        busy: Callable[[], str | None],
        claim: Callable[[], str | None],
    ) -> origin_control.QuitOutcome:
        assert target == witness
        assert busy() is None and claim() is None
        if outcome == "exited":
            births.clear()
        if outcome == "submitting":
            raise TimeoutError("reply lost")
        return origin_control.QuitOutcome()

    monkeypatch.setattr(attempt_origin_shutdown, "read_process", process)
    monkeypatch.setattr(attempt_origin_shutdown, "request_quit", send)
    monkeypatch.setattr(attempt_origin_shutdown, "EXIT_SECONDS", 0)
    assert cli.main(["spore", "retire", attempt]) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["state"], result["queued"], result["submission"]) == {
        "exited": ("exited", True, "submitted"),
        "submitted": ("pending", True, "submitted"),
        "submitting": ("pending", False, "submitting"),
    }[outcome]


@pytest.mark.parametrize("kind", ["close", "retire"])
def test_post_send_error_still_prints_json(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    attempt = site.start_ready(capsys)
    ((_, _, witness),) = site.launches
    site.activity = {
        "event": "Stop",
        "phase": "idle",
        "observedAt": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if kind == "close":
        command = ["spore", "close", save_finish(site.directory, attempt)]
    else:
        command = ["spore", "retire", attempt]
    births = {
        witness.server: witness.server_birth_us,
        witness.pane.process.pid: witness.pane.process.birth_us,
        witness.native.pid: witness.native.birth_us,
    }

    def process(pid: int) -> SimpleNamespace:
        if pid not in births:
            raise ProcessLookupError(pid)
        return SimpleNamespace(started_us=births[pid])

    def send(
        target: TerminalWitness,
        _env: Mapping[str, str],
        _deadline: float,
        busy: Callable[[], str | None],
        claim: Callable[[], str | None],
    ) -> origin_control.QuitOutcome:
        assert target == witness
        assert busy() is None and claim() is None
        births.clear()
        site.caller_pid = 1
        return origin_control.QuitOutcome()

    monkeypatch.setattr(attempt_origin_shutdown, "read_process", process)
    monkeypatch.setattr(attempt_origin_shutdown, "request_quit", send)
    monkeypatch.setattr(attempt_origin_shutdown, "EXIT_SECONDS", 0)
    assert cli.main(command) == 1
    captured = capsys.readouterr()
    assert captured.err.strip()
    result = json.loads(captured.out)
    assert (result["attempt"], result["state"], result["queued"], result["submission"]) == (
        attempt,
        "pending",
        True,
        "submitted",
    )
    assert "quit was sent" in result["detail"]


@pytest.mark.parametrize("kind", ["close", "retire"])
def test_post_send_commit_failure_prints_json_and_exits_nonzero(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    attempt = site.start_ready(capsys)
    ((_, _, witness),) = site.launches
    site.activity = {
        "event": "Stop",
        "phase": "idle",
        "observedAt": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    command = (
        ["spore", "close", save_finish(site.directory, attempt)]
        if kind == "close"
        else ["spore", "retire", attempt]
    )
    births = {
        witness.server: witness.server_birth_us,
        witness.pane.process.pid: witness.pane.process.birth_us,
        witness.native.pid: witness.native.birth_us,
    }
    sends: list[str] = []
    advance = attempt_origin_shutdown.Request.advance

    def process(pid: int) -> SimpleNamespace:
        if pid not in births:
            raise ProcessLookupError(pid)
        return SimpleNamespace(started_us=births[pid])

    def send(
        target: TerminalWitness,
        _env: Mapping[str, str],
        _deadline: float,
        busy: Callable[[], str | None],
        claim: Callable[[], str | None],
    ) -> origin_control.QuitOutcome:
        assert target == witness
        assert busy() is None and claim() is None
        sends.append("quit")
        return origin_control.QuitOutcome()

    def fail_submitted(
        request: attempt_origin_shutdown.Request,
        before: attempt_origin_shutdown.Submission,
        after: attempt_origin_shutdown.Submission,
        timeout: float,
    ) -> bool:
        if after == "submitted":
            raise sqlite3.OperationalError("database is locked")
        return advance(request, before, after, timeout)

    monkeypatch.setattr(attempt_origin_shutdown, "read_process", process)
    monkeypatch.setattr(attempt_origin_shutdown, "request_quit", send)
    monkeypatch.setattr(attempt_origin_shutdown.Request, "advance", fail_submitted)
    monkeypatch.setattr(attempt_origin_shutdown, "EXIT_SECONDS", 0)
    assert cli.main(command) == 1
    captured = capsys.readouterr()
    assert "database is locked" in captured.err
    result = json.loads(captured.out)
    assert (result["attempt"], result["state"], result["queued"], result["submission"]) == (
        attempt,
        "pending",
        False,
        "submitting",
    )
    assert "may already have been sent" in result["detail"]
    assert cli.main(command) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["submission"] == "submitting" and sends == ["quit"]


def test_origin_wait_exits_unreadable_after_grace_and_recovers_on_retry(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
    receipt = site.dispatch(capsys)
    now = [float(int(time.time()))]
    monkeypatch.setattr(time, "time", lambda: now[0])

    # Run once without --wait to bind origin and send startup check (not yet answered).
    assert cli.main(["spore", "start", receipt]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["state"] == "waiting"

    with transaction(site.directory, initialize=False, read_only=True) as db:
        origin = attempt_origin.stored(db, first["attempt"])
    assert origin is not None

    # Resume past deadline while Hooklinesinker is unreadable: uses UNREADABLE_GRACE, exits 3.
    now[0] = float(origin.deadline + 10)
    unreadable = True
    original_call = site.call

    def flaky_call(env: Mapping[str, str], args: tuple[str, ...], budget: float) -> JSON:
        if unreadable and args == ("hooklinesinker", "sessions", "--json"):
            raise TimeoutError("native session report timed out")
        return original_call(env, args, budget)

    monkeypatch.setattr(spore_start, "native_command", flaky_call)
    sleeps = 0

    def advance(_: float) -> None:
        nonlocal sleeps
        sleeps += 1
        assert sleeps == 1
        now[0] += _cmd_common.UNREADABLE_GRACE

    monkeypatch.setattr(time, "sleep", advance)
    assert cli.main(["spore", "start", "--wait", receipt]) == _cmd_common.UNREADABLE
    assert sleeps == 1
    assert "same receipt" in capsys.readouterr().err

    # Once Hooklinesinker recovers and the worker answers, the same receipt becomes ready.
    unreadable = False
    site.append_reply()
    monkeypatch.setattr(time, "sleep", lambda _: pytest.fail("unexpected poll after ready"))
    assert cli.main(["spore", "start", "--wait", receipt]) == 0
    ready = json.loads(capsys.readouterr().out)
    assert ready["state"] == "ready" and ready["session"] == site.session
