import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from slimemold import __version__
from slimemold.cli import main
from slimemold.store import NAME, connect

NAMES = ["binary_starts", "config_parses", "store_opens", "jobs_loaded"]


class Machine:
    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.config = base / "config.toml"
        self.state = base / "state"
        self.loaded = 0
        self.config.write_text(
            'agents_dir = "a"\nprompt_dir = "p"\nwrapper_dir = "w"\nbellhop_config = "b.toml"\n'
            'default_cwd = "c"\n[homes]\n'
        )
        monkeypatch.setattr("slimemold.selfcheck.installed_recipients", self.policy)
        monkeypatch.setattr("slimemold.selfcheck.subprocess.run", self.launchctl)

    def policy(self) -> frozenset[str]:
        return frozenset({"sample"})

    def launchctl(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith("/sample.clock")
        return subprocess.CompletedProcess(argv, self.loaded, "", "")

    def check(self, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, tuple[bool, str]]]:
        code = main(
            [
                "selfcheck",
                "--json",
                "--config",
                str(self.config),
                "--state-dir",
                str(self.state),
                "--launchd-label",
                "sample.clock",
            ]
        )
        report = json.loads(capsys.readouterr().out)
        assert (report["schema_version"], report["version"]) == (1, __version__)
        assert isinstance(report["generated_at"], int)
        assert [c["name"] for c in report["checks"]] == NAMES
        return code, {c["name"]: (c["pass"], c["message"]) for c in report["checks"]}


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    return Machine(tmp_path, monkeypatch)


def test_a_working_install_passes_every_check_and_creates_nothing(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert machine.check(capsys) == (
        0,
        {
            "binary_starts": (True, f"slimemold {__version__}"),
            "config_parses": (True, "config and service policy loaded"),
            "store_opens": (True, "no run history yet; it can be created"),
            "jobs_loaded": (True, "launchd has loaded 1 of 1 jobs"),
        },
    )
    assert not machine.state.exists()


def test_an_existing_history_is_opened_for_writing_and_left_unchanged(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    connect(machine.state / NAME).close()
    before = (machine.state / NAME).read_bytes()
    code, checks = machine.check(capsys)
    assert (code, checks["store_opens"]) == (
        0,
        (True, "run history opened for reading and writing"),
    )
    assert (machine.state / NAME).read_bytes() == before


def failed(machine: Machine, capsys: pytest.CaptureFixture[str], name: str) -> str:
    code, checks = machine.check(capsys)
    assert code == 1
    assert [n for n in NAMES if not checks[n][0]] == [name]
    return checks[name][1]


def test_a_missing_config_fails_only_its_check(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.config.unlink()
    assert "FileNotFoundError" in failed(machine, capsys, "config_parses")


def test_a_refused_service_policy_fails_the_config_check(
    machine: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused() -> frozenset[str]:
        raise ValueError("clock policy must be an administrator-owned regular file")

    monkeypatch.setattr("slimemold.selfcheck.installed_recipients", refused)
    assert "administrator-owned" in failed(machine, capsys, "config_parses")


def test_a_history_that_is_not_a_database_fails_the_store_check(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.state.mkdir()
    (machine.state / NAME).write_text("not a database")
    assert "DatabaseError" in failed(machine, capsys, "store_opens")
    assert (machine.state / NAME).read_text() == "not a database"


def test_a_history_with_an_unknown_schema_fails_the_store_check(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    connect(machine.state / NAME).close()
    with closing(sqlite3.connect(machine.state / NAME)) as connection:
        connection.execute("PRAGMA user_version = 2")
    assert "store schema 2 is not supported" in failed(machine, capsys, "store_opens")


def test_a_history_that_cannot_be_written_fails_the_store_check(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    connect(machine.state / NAME).close()
    (machine.state / NAME).chmod(0o400)
    assert "run history is not writable" in failed(machine, capsys, "store_opens")


def test_a_state_directory_that_cannot_hold_a_history_fails_the_store_check(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.state.mkdir()
    machine.state.chmod(0o500)
    try:
        message = failed(machine, capsys, "store_opens")
    finally:
        machine.state.chmod(0o700)
    assert "cannot be created" in message


def test_an_unloaded_launch_agent_fails_the_jobs_check(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.loaded = 113
    assert "0 of 1 jobs: sample.clock is not loaded" in failed(machine, capsys, "jobs_loaded")


def test_a_launchctl_that_cannot_run_fails_the_jobs_check(
    machine: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("/bin/launchctl")

    monkeypatch.setattr("slimemold.selfcheck.subprocess.run", missing)
    assert "FileNotFoundError" in failed(machine, capsys, "jobs_loaded")
