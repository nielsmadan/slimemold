import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from fixtures.rules_fixture import install_list, install_policy
from slimemold.cli import main
from slimemold.commands.common import BUILD, recorded
from slimemold.config import clock_install, clock_service, service_policy
from slimemold.config.clock_install import ClockInstallation
from slimemold.config.service_policy import ClockPolicy
from slimemold.runtime.store import NAME, connect

NAMES = ["binary_starts", "config_parses", "store_opens", "jobs_loaded"]
NOT_CONFIGURED = "ValueError: clock LaunchAgent not configured; pass --launchd-label"
RECIPIENTS_NOT_SETUP = "config and service policy loaded; recipients not set up"
MISSING_RECIPIENTS = "Damaged: recipients.toml: missing"


class Machine:
    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.config = base / "config.toml"
        self.state = base / "state"
        self.loaded = 0
        self.domain_codes: dict[str, int] | None = None
        self.pause_marker: Path | None = None
        self.expected_label = "sample.clock"
        self.config.write_text(
            'agents_dir = "a"\nprompt_dir = "p"\nwrapper_dir = "w"\nbellhop_config = "b.toml"\n'
            'default_cwd = "c"\n[homes]\n'
        )
        monkeypatch.setattr("slimemold.config.service_policy.installed_policy", self.policy)
        monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", self.launchctl)

    def policy(self) -> ClockPolicy:
        return ClockPolicy(frozenset({"sample"}), self.pause_marker)

    def launchctl(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith(
            f"/{self.expected_label}"
        )
        domain = argv[2].split("/", 1)[0]
        if self.domain_codes is not None:
            return subprocess.CompletedProcess(
                argv, self.domain_codes[domain], "SECRET_RAW_STDOUT", "SECRET_RAW_STDERR"
            )
        code = (0 if domain == "user" else 113) if self.loaded == 0 else self.loaded
        return subprocess.CompletedProcess(argv, code, "", "")

    def check(
        self, capsys: pytest.CaptureFixture[str], label: str | None = "sample.clock"
    ) -> tuple[int, dict[str, tuple[bool, str]]]:
        code = main(
            [
                "selfcheck",
                "--json",
                "--config",
                str(self.config),
                "--state-dir",
                str(self.state),
                *(["--launchd-label", label] if label is not None else []),
            ]
        )
        report = json.loads(capsys.readouterr().out)
        assert (report["schema_version"], report["version"]) == (1, BUILD.version)
        assert isinstance(report["generated_at"], int)
        assert [c["name"] for c in report["checks"]] == NAMES
        return code, {c["name"]: (c["pass"], c["message"]) for c in report["checks"]}


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    return Machine(tmp_path, monkeypatch)


@pytest.fixture
def pause_only_policy(machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    policy = install_policy(monkeypatch, tmp_path / "policy", ["sample"])
    policy.write_text(f'pause_marker = "{policy.with_name("paused")}"\n')
    return policy


def test_before_clock_setup_both_checks_pass(
    machine: Machine, pause_only_policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, checks = machine.check(capsys, label=None)
    assert code == 0
    assert checks["config_parses"] == (True, RECIPIENTS_NOT_SETUP)
    assert checks["jobs_loaded"] == (True, "clock not set up")
    assert not machine.state.exists()


def test_missing_policy_still_fails_config_before_clock_setup(
    machine: Machine, pause_only_policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pause_only_policy.unlink()
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith("FileNotFoundError:")
    assert checks["jobs_loaded"] == (True, "clock not set up")


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "clock policy requires clock_recipients or pause_marker"),
        ("[", "TOMLDecodeError:"),
    ],
)
def test_damaged_policy_fails_both_checks(
    machine: Machine,
    pause_only_policy: Path,
    capsys: pytest.CaptureFixture[str],
    raw: str,
    message: str,
) -> None:
    pause_only_policy.write_text(raw)
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert message in checks["config_parses"][1]
    assert checks["jobs_loaded"] == (False, NOT_CONFIGURED)


def test_manual_history_does_not_require_clock_or_recipients(
    machine: Machine, pause_only_policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with recorded(machine.state / NAME, "clock-tick", service=False):
        pass
    code, checks = machine.check(capsys, label=None)
    assert code == 0
    assert checks["config_parses"] == (True, RECIPIENTS_NOT_SETUP)
    assert checks["jobs_loaded"] == (True, "clock not set up")


def test_history_from_a_deleted_clock_fails_both_checks(
    machine: Machine, pause_only_policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = machine.state / NAME
    with recorded(path, "clock-tick", service=True):
        pass
    with recorded(path, "clock-tick", service=False):
        pass
    before = path.read_bytes()
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"] == (False, NOT_CONFIGURED)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "body", ["{", '{"job":"clock-tick","version":"sample","service":1,"pid":42}']
)
def test_unjudgeable_run_start_fails_both_checks(
    machine: Machine, pause_only_policy: Path, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    with closing(connect(machine.state / NAME)) as connection:
        connection.execute(
            "INSERT INTO events (at, run_id, kind, body) VALUES (0, 'sample', 'run-start', ?)",
            (body,),
        )
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"] == (False, NOT_CONFIGURED)


def test_an_unreadable_history_format_fails_both_checks(
    machine: Machine, pause_only_policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.state.mkdir()
    (machine.state / NAME).write_text("not a database")
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"] == (False, NOT_CONFIGURED)


def test_explicit_clock_label_requires_recipients_and_a_loaded_job(
    machine: Machine, pause_only_policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.loaded = 113
    code, checks = machine.check(capsys)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"] == (
        False,
        "ValueError: launchd has loaded 0 of 1 jobs: sample.clock is not loaded",
    )


def test_a_discovered_clock_requires_recipients_and_a_loaded_job(
    machine: Machine,
    pause_only_policy: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        clock_install, "discover", lambda _home, _uid: ClockInstallation("sample.clock")
    )
    machine.loaded = 113
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"] == (
        False,
        "ValueError: launchd has loaded 0 of 1 jobs: sample.clock is not loaded",
    )


def test_a_damaged_clock_plist_fails_both_checks(
    machine: Machine,
    pause_only_policy: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock_install.SYSTEM_AGENTS.mkdir(parents=True)
    (clock_install.SYSTEM_AGENTS / "sample.slimemold-clock.plist").symlink_to("missing")
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"][0] is False
    assert "cannot read clock LaunchAgent sample.slimemold-clock.plist" in checks["jobs_loaded"][1]


def test_an_unreadable_launchagent_directory_fails_both_checks(
    machine: Machine,
    pause_only_policy: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable(directory: Path) -> list[Path]:
        raise PermissionError(f"cannot list {directory}")

    monkeypatch.setattr(clock_install, "candidates", unreadable)
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"][0] is False
    assert checks["jobs_loaded"][1].startswith("PermissionError: cannot list")


def test_manifest_remembers_a_deleted_recipient_list(
    machine: Machine,
    pause_only_policy: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = install_list(machine.config.parent, tmp_path, "sample")
    path.unlink()
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"] == (True, "clock not set up")


def test_configured_recipient_key_requires_a_recipient_list(
    machine: Machine,
    pause_only_policy: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    machine.config.write_text(f'clock_recipients = ["sample"]\n{machine.config.read_text()}')
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"] == (True, "clock not set up")


def test_a_damaged_recipient_list_fails_even_without_a_clock(
    machine: Machine,
    pause_only_policy: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    machine.config.with_name("recipients.toml").write_text("clock_recipients = []\n")
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith("Damaged: recipients.toml: expected only")
    assert checks["jobs_loaded"] == (True, "clock not set up")


def test_a_working_install_passes_every_check_and_creates_nothing(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert machine.check(capsys) == (
        0,
        {
            "binary_starts": (True, f"slimemold {BUILD.version}"),
            "config_parses": (True, "config and service policy loaded"),
            "store_opens": (True, "no run history yet; it can be created"),
            "jobs_loaded": (True, "launchd has loaded 1 of 1 jobs"),
        },
    )
    assert not machine.state.exists()


def test_the_installed_label_supplies_jobs_loaded_without_a_flag(
    machine: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation("sample.clock"),
    )
    code, checks = machine.check(capsys, label=None)
    assert (code, checks["jobs_loaded"]) == (0, (True, "launchd has loaded 1 of 1 jobs"))


def test_admin_recipient_policy_without_a_plist_still_requires_a_clock(
    machine: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slimemold.config.clock_install.discover", lambda home, uid: None)
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"] == (True, "config and service policy loaded")
    assert checks["jobs_loaded"] == (False, NOT_CONFIGURED)


def test_an_existing_history_is_opened_for_writing_and_left_unchanged(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    connect(machine.state / NAME).close()
    before = (machine.state / NAME).read_bytes()
    code, checks = machine.check(capsys)
    assert (code, checks["store_opens"]) == (
        0,
        (True, "run history is readable and writable by this user"),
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
    def refused() -> ClockPolicy:
        raise ValueError("clock policy must be an administrator-owned regular file")

    monkeypatch.setattr("slimemold.config.service_policy.installed_policy", refused)
    assert "administrator-owned" in failed(machine, capsys, "config_parses")


def test_a_history_that_is_not_a_database_fails_the_store_check(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.state.mkdir()
    (machine.state / NAME).write_text("not a database")
    assert "not a rollback-journal SQLite database" in failed(machine, capsys, "store_opens")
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


INTERRUPT = """
import os, sqlite3, sys
database = sqlite3.connect(sys.argv[1], isolation_level=None)
database.execute("PRAGMA cache_size=2")
database.execute("BEGIN IMMEDIATE")
database.executemany(
    "INSERT INTO events(at, run_id, kind, body) VALUES (0, ?, 'event', ?)",
    [(f"sample-{n}", "x" * 24000) for n in range(32)],
)
os._exit(0)
"""


def test_an_interrupted_write_is_reported_and_not_recovered(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    store = machine.state / NAME
    journal = Path(f"{store}-journal")
    connect(store).close()
    subprocess.check_call([sys.executable, "-c", INTERRUPT, str(store)], timeout=30)
    before = (store.read_bytes(), journal.read_bytes())
    assert len(before[1]) > 512
    assert "unfinished write" in failed(machine, capsys, "store_opens")
    assert (store.read_bytes(), journal.read_bytes()) == before


def test_a_write_in_progress_is_not_mistaken_for_an_unfinished_one(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    store = machine.state / NAME
    journal = Path(f"{store}-journal")
    with closing(connect(store)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO events (at, run_id, kind, body) VALUES (0, 'run_a', 'event', '{}')"
        )
        assert journal.exists()
        before = (store.read_bytes(), journal.read_bytes())
        code, checks = machine.check(capsys)
        assert (code, checks["store_opens"][0]) == (0, True)
        assert (store.read_bytes(), journal.read_bytes()) == before
        writer.execute("COMMIT")


def test_a_history_in_wal_mode_is_refused_before_it_is_opened(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    store = machine.state / NAME
    connect(store).close()
    with closing(sqlite3.connect(store)) as connection:
        assert connection.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
    assert "not a rollback-journal SQLite database" in failed(machine, capsys, "store_opens")
    assert sorted(p.name for p in machine.state.iterdir()) == [NAME]


def test_a_symlinked_history_fails_the_store_check_as_the_writer_refuses_it(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    real = machine.state / "elsewhere.sqlite3"
    connect(real).close()
    (machine.state / NAME).symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        connect(machine.state / NAME)
    assert "not a regular file" in failed(machine, capsys, "store_opens")


def test_a_launchctl_that_gives_no_answer_is_not_called_unloaded(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.loaded = -15
    uid = os.getuid()
    message = failed(machine, capsys, "jobs_loaded")
    assert message == (
        f"ValueError: could not ask launchd about sample.clock: "
        f"user/{uid}: launchctl exited -15; gui/{uid}: launchctl exited -15"
    )


def test_desktop_only_job_passes_jobs_loaded(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.domain_codes = {"user": 113, "gui": 0}
    code, checks = machine.check(capsys)
    assert (code, checks["jobs_loaded"]) == (0, (True, "launchd has loaded 1 of 1 jobs"))


def test_same_label_in_both_domains_fails_jobs_loaded_even_when_paused(
    machine: Machine, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = os.getuid()
    machine.domain_codes = {"user": 0, "gui": 0}
    machine.pause_marker = marker_dir / "paused"
    machine.pause_marker.write_text("held")
    message = failed(machine, capsys, "jobs_loaded")
    assert message == (
        f"ValueError: launchd has loaded 2 of 1 jobs: "
        f"sample.clock is loaded in both user/{uid} and gui/{uid}"
    )


def test_background_hit_does_not_mask_desktop_domain_error(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = os.getuid()
    machine.domain_codes = {"user": 0, "gui": 125}
    message = failed(machine, capsys, "jobs_loaded")
    assert message == (
        f"ValueError: could not ask launchd about sample.clock: gui/{uid}: launchctl exited 125"
    )
    assert "SECRET_RAW_STDOUT" not in message
    assert "SECRET_RAW_STDERR" not in message


def test_background_hit_does_not_mask_desktop_timeout(
    machine: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = os.getuid()

    def timeout_gui(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[2].startswith("user/"):
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", timeout_gui)
    message = failed(machine, capsys, "jobs_loaded")
    assert f"ValueError: could not ask launchd about sample.clock: gui/{uid}: " in message
    assert "timed out" in message


def test_absent_gui_domain_allows_background_and_retains_paused_semantics(
    machine: Machine,
    marker_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = os.getuid()

    def gui_absent(user_code: int, gui_stderr: str) -> None:
        def fake(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if argv[2].startswith("user/"):
                return subprocess.CompletedProcess(argv, user_code, "", "")
            return subprocess.CompletedProcess(argv, 112, "", gui_stderr)

        monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", fake)

    gui_absent(0, f"Could not find domain for user gui: {uid}\n")
    code, checks = machine.check(capsys)
    assert (code, checks["jobs_loaded"]) == (0, (True, "launchd has loaded 1 of 1 jobs"))

    gui_absent(113, f"Could not find domain for user gui: {uid}\n")
    assert "0 of 1 jobs: sample.clock is not loaded" in failed(machine, capsys, "jobs_loaded")

    machine.pause_marker = marker_dir / "paused"
    machine.pause_marker.write_text("held")
    code, checks = machine.check(capsys)
    assert (code, checks["jobs_loaded"]) == (
        0,
        (True, "sample.clock is not loaded while the pause marker is present"),
    )

    gui_absent(0, f"Could not find domain for user gui: {uid + 1}\n")
    message = failed(machine, capsys, "jobs_loaded")
    assert message == (
        f"ValueError: could not ask launchd about sample.clock: gui/{uid}: launchctl exited 112"
    )
    assert str(uid + 1) not in message


def test_an_unloaded_launch_agent_fails_the_jobs_check(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.loaded = 113
    assert "0 of 1 jobs: sample.clock is not loaded" in failed(machine, capsys, "jobs_loaded")


def test_an_unloaded_launch_agent_is_expected_with_a_confirmed_pause_marker(
    machine: Machine, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.loaded = 113
    machine.pause_marker = marker_dir / "paused"
    machine.pause_marker.write_text("held")
    assert machine.check(capsys)[1]["jobs_loaded"] == (
        True,
        "sample.clock is not loaded while the pause marker is present",
    )
    assert machine.pause_marker.read_text() == "held"


def test_an_unsafe_marker_directory_does_not_explain_an_unloaded_launch_agent(
    machine: Machine, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.loaded = 113
    machine.pause_marker = marker_dir / "unavailable/paused"
    assert "0 of 1 jobs" in failed(machine, capsys, "jobs_loaded")


def test_a_pause_marker_does_not_explain_unavailable_launchd_evidence(
    machine: Machine, marker_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.loaded = -15
    machine.pause_marker = marker_dir / "paused"
    machine.pause_marker.touch()
    assert "could not ask launchd" in failed(machine, capsys, "jobs_loaded")


def test_a_launchctl_that_cannot_run_fails_the_jobs_check(
    machine: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("/bin/launchctl")

    monkeypatch.setattr("slimemold.config.clock_service.subprocess.run", missing)
    assert "FileNotFoundError" in failed(machine, capsys, "jobs_loaded")


def test_selfcheck_says_the_config_key_is_unused_and_fails_on_a_damaged_list(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.config.write_text(f'clock_recipients = ["sample"]\n{machine.config.read_text()}')
    path = install_list(machine.config.parent, tmp_path, "sample")
    code, checks = machine.check(capsys)
    assert (code, checks["config_parses"]) == (
        0,
        (
            True,
            (
                "config and service policy loaded; "
                "clock_recipients in the sync config is unused: recipients.toml decides"
            ),
        ),
    )
    path.write_text("clock_recipients = []\n")
    code, checks = machine.check(capsys)
    passed, message = checks["config_parses"]
    assert (code, passed) == (1, False)
    assert message.startswith("Damaged: recipients.toml: expected only clock_recipients")


def test_selfcheck_fails_on_a_damaged_list_without_a_config_key(
    machine: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    install_list(machine.config.parent, tmp_path, "sample").write_text("clock_recipients = []\n")
    code, checks = machine.check(capsys)
    passed, message = checks["config_parses"]
    assert (code, passed) == (1, False)
    assert message.startswith("Damaged: recipients.toml: ")


@pytest.mark.parametrize("listed", [True, False])
def test_selfcheck_without_an_admin_list_requires_the_installed_one(
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    listed: bool,
) -> None:
    monkeypatch.setattr(
        "slimemold.config.service_policy.installed_policy", lambda: ClockPolicy(None)
    )
    if listed:
        install_list(machine.config.parent, tmp_path, "sample")
    code, checks = machine.check(capsys)
    passed, message = checks["config_parses"]
    assert (code, passed) == ((0, True) if listed else (1, False))
    assert message.startswith(
        "config and service policy loaded" if listed else "Damaged: recipients.toml: missing"
    )


def _stat_owned(attrs: os.stat_result, owner: int, mode: int | None = None) -> os.stat_result:
    fields = list(attrs)
    fields[4] = owner
    if mode is not None:
        fields[0] = mode
    return os.stat_result(fields)


def test_supervised_selfcheck_validates_protected_clock_service_config(
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path.resolve()
    deploy_uid = os.getuid() + 100
    runtime = root / "runtime/clock_install.py"
    runtime.parent.mkdir()
    runtime.touch(mode=0o644)
    svc_cfg = root / "etc/clock-service.toml"
    svc_cfg.parent.mkdir(mode=0o755)
    svc_cfg.write_text('path = ["/usr/bin", "/bin"]\n', encoding="utf-8")
    svc_cfg.chmod(0o644)

    def metadata(path: Path) -> os.stat_result:
        attrs = path.lstat()
        if path.is_relative_to(root):
            return _stat_owned(attrs, deploy_uid)
        return _stat_owned(attrs, 0, attrs.st_mode & ~0o022)

    monkeypatch.setattr(clock_install, "__file__", str(runtime))
    monkeypatch.setattr(clock_install, "lstat", metadata)
    monkeypatch.setattr(clock_install, "fstat", lambda fd: _stat_owned(os.fstat(fd), deploy_uid))
    monkeypatch.setattr(clock_install, "access", lambda path, mode: False)
    monkeypatch.setattr(service_policy, "access", lambda path, mode: False)
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(
            "sample.clock", supervised=True, service_config=svc_cfg
        ),
    )

    code, checks = machine.check(capsys, label=None)
    assert code == 0
    assert checks["config_parses"] == (
        True,
        "config, service policy, and clock service config loaded",
    )
    assert checks["jobs_loaded"] == (True, "launchd has loaded 1 of 1 jobs")

    # Damaged TOML fails config_parses.
    svc_cfg.write_text("unknown_setting = true\n", encoding="utf-8")
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert "unknown keys" in checks["config_parses"][1]

    # Valid TOML owned by the service user fails config_parses.
    svc_cfg.write_text('path = ["/usr/bin", "/bin"]\n', encoding="utf-8")

    def file_owned_by_service(fd: int) -> os.stat_result:
        attrs = os.fstat(fd)
        owner = os.getuid() if stat.S_ISREG(attrs.st_mode) else deploy_uid
        return _stat_owned(attrs, owner)

    monkeypatch.setattr(clock_install, "fstat", file_owned_by_service)
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert "protected regular file" in checks["config_parses"][1]


def test_supervised_selfcheck_fails_when_multiple_clock_launchagents_exist(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def ambiguous(home: Path, uid: int) -> ClockInstallation | None:
        raise ValueError("multiple installed clock LaunchAgents match")

    monkeypatch.setattr("slimemold.config.clock_install.discover", ambiguous)
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is True
    assert checks["jobs_loaded"] == (
        False,
        "ValueError: multiple installed clock LaunchAgents match",
    )


def test_supervised_unloaded_launchagent_passes_with_confirmed_pause_marker(
    machine: Machine,
    marker_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path.resolve()
    deploy_uid = os.getuid() + 100
    runtime = root / "runtime/clock_install.py"
    runtime.parent.mkdir()
    runtime.touch(mode=0o644)
    svc_cfg = root / "etc/clock-service.toml"
    svc_cfg.parent.mkdir(mode=0o755)
    svc_cfg.write_text('path = ["/usr/bin", "/bin"]\n', encoding="utf-8")
    svc_cfg.chmod(0o644)

    def metadata(path: Path) -> os.stat_result:
        attrs = path.lstat()
        if path.is_relative_to(root):
            return _stat_owned(attrs, deploy_uid)
        return _stat_owned(attrs, 0, attrs.st_mode & ~0o022)

    monkeypatch.setattr(clock_install, "__file__", str(runtime))
    monkeypatch.setattr(clock_install, "lstat", metadata)
    monkeypatch.setattr(clock_install, "fstat", lambda fd: _stat_owned(os.fstat(fd), deploy_uid))
    monkeypatch.setattr(clock_install, "access", lambda path, mode: False)
    monkeypatch.setattr(service_policy, "access", lambda path, mode: False)
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(
            "sample.clock", supervised=True, service_config=svc_cfg
        ),
    )

    machine.loaded = 113
    machine.pause_marker = marker_dir / "paused"
    machine.pause_marker.write_text('{"by":"operator","at":1800000000,"reason":null}')
    code, checks = machine.check(capsys, label=None)
    assert code == 0
    assert checks["jobs_loaded"] == (
        True,
        "sample.clock is not loaded while the pause marker is present",
    )


def _setup_protected_service_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    deploy_uid = os.getuid() + 100
    runtime = root / "runtime/clock_install.py"
    runtime.parent.mkdir(exist_ok=True)
    runtime.touch(mode=0o644)
    svc_cfg = root / "etc/clock-service.toml"
    svc_cfg.parent.mkdir(mode=0o755, exist_ok=True)
    svc_cfg.write_text('path = ["/usr/bin", "/bin"]\n', encoding="utf-8")
    svc_cfg.chmod(0o644)

    def metadata(path: Path) -> os.stat_result:
        attrs = path.lstat()
        if path.is_relative_to(root):
            return _stat_owned(attrs, deploy_uid)
        return _stat_owned(attrs, 0, attrs.st_mode & ~0o022)

    monkeypatch.setattr(clock_install, "__file__", str(runtime))
    monkeypatch.setattr(clock_install, "lstat", metadata)
    monkeypatch.setattr(clock_install, "fstat", lambda fd: _stat_owned(os.fstat(fd), deploy_uid))
    monkeypatch.setattr(clock_install, "access", lambda path, mode: False)
    monkeypatch.setattr(service_policy, "access", lambda path, mode: False)
    return svc_cfg


@pytest.mark.parametrize(
    ("location", "raw"),
    [
        pytest.param("administrator", "", id="administrator"),
        pytest.param("user", "invalid_setting = true\n", id="damaged-user"),
    ],
)
@pytest.mark.usefixtures("pause_only_policy")
def test_standalone_service_config_requires_a_clock(
    machine: Machine,
    capsys: pytest.CaptureFixture[str],
    location: str,
    raw: str,
) -> None:
    path = (
        clock_service.SERVICE_CONFIG
        if location == "administrator"
        else Path.home() / clock_service.USER_CONFIG
    )
    path.parent.mkdir(parents=True)
    path.write_text(raw)
    code, checks = machine.check(capsys, label=None)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert checks["config_parses"][1].startswith(MISSING_RECIPIENTS)
    assert checks["jobs_loaded"] == (False, NOT_CONFIGURED)


def test_an_unsupervised_launchagent_does_not_read_an_unused_service_config(
    machine: Machine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = clock_service.SERVICE_CONFIG
    path.parent.mkdir(parents=True)
    path.write_text("invalid_setting = true\n")
    monkeypatch.setattr(
        clock_install, "discover", lambda _home, _uid: ClockInstallation("sample.clock")
    )
    code, checks = machine.check(capsys, label=None)
    assert code == 0
    assert checks["config_parses"] == (True, "config and service policy loaded")


@pytest.mark.parametrize(
    "case",
    [
        ("org.example.slimemold-tick", False),
        ("org.example.slimemold-clock", True),
    ],
)
def test_supervised_selfcheck_resolves_label_endings_and_default_service_config(
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[str, bool],
) -> None:
    label, use_default_config = case
    svc_cfg = _setup_protected_service_config(tmp_path, monkeypatch)
    if use_default_config:
        monkeypatch.setattr(clock_service, "SERVICE_CONFIG", svc_cfg)
    machine.expected_label = label
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover",
        lambda home, uid: ClockInstallation(
            label,
            supervised=True,
            service_config=None if use_default_config else svc_cfg,
        ),
    )

    code, checks = machine.check(capsys, label=None)
    assert code == 0
    assert checks["config_parses"] == (
        True,
        "config, service policy, and clock service config loaded",
    )
    assert checks["jobs_loaded"] == (True, "launchd has loaded 1 of 1 jobs")


def test_supervised_selfcheck_with_explicit_label_validates_service_config(
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    svc_cfg = _setup_protected_service_config(tmp_path, monkeypatch)
    label = "org.example.slimemold-clock"
    machine.expected_label = label
    monkeypatch.setattr(
        "slimemold.config.clock_install.discover_label",
        lambda target, home, uid: ClockInstallation(
            target, supervised=True, service_config=svc_cfg
        ),
    )

    code, checks = machine.check(capsys, label=label)
    assert code == 0
    assert checks["config_parses"] == (
        True,
        "config, service policy, and clock service config loaded",
    )

    svc_cfg.write_text("unknown_setting = true\n", encoding="utf-8")
    code, checks = machine.check(capsys, label=label)
    assert code == 1
    assert checks["config_parses"][0] is False
    assert "unknown keys" in checks["config_parses"][1]


@pytest.mark.parametrize(
    "error_message",
    [
        "cannot read clock LaunchAgent org.example.slimemold-clock.plist: damaged",
        "multiple installed clock LaunchAgents match org.example.slimemold-clock",
    ],
)
def test_selfcheck_with_explicit_label_surfaces_discovery_errors(
    machine: Machine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error_message: str,
) -> None:
    def failing(label: str, home: Path, uid: int) -> ClockInstallation | None:
        raise ValueError(error_message)

    label = "org.example.slimemold-clock"
    machine.expected_label = label
    monkeypatch.setattr("slimemold.config.clock_install.discover_label", failing)
    code, checks = machine.check(capsys, label=label)
    assert code == 1
    assert checks["jobs_loaded"] == (False, f"ValueError: {error_message}")
