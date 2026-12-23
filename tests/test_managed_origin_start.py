import json
import os
import sqlite3
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from slimemold import agy_transcript, attempt_origin, cli, service_policy, spore_start
from slimemold.attempt_readiness import saved_exchange
from slimemold.attempt_start import ObserveOrigin, recorded_start
from slimemold.clock_io import JSON
from slimemold.dispatch import transaction
from slimemold.origin_observer import OriginProgram
from slimemold.origin_terminal import Identity, Pane, TerminalWitness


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
        self.reported_root = self.session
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
        monkeypatch.setattr(cli, "calling_agent", lambda: "lead")
        monkeypatch.setattr(
            service_policy,
            "installed_policy",
            lambda: service_policy.read_policy(self.policy.parent.parent, os.getuid()),
        )
        monkeypatch.setattr(spore_start, "OriginObserver", self.observer)
        monkeypatch.setattr(spore_start, "native_command", self.call)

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
            (sys.executable, "-I", str(self.wrapper)),
            Path(sys.executable),
            self.agy,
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
                    f"Your assigned Callboard handle is {name}.\n"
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
                return {
                    "protocol": 1,
                    "problems": [],
                    "sessions": [
                        {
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
        (sent,) = self.sends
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

    def append_reply(self) -> None:
        (sent,) = self.sends
        body = sent[5]
        reply = body[body.index("STARTUP_ANSWER ") :]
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


def test_original_reply_only_credits_the_configured_origin(
    tmp_path: Path,
    runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = Site(tmp_path.resolve(), runtime, monkeypatch)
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
    assert len(site.sends) == 1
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
