import os
import plistlib
from pathlib import Path

import pytest

from slimemold import clock_install
from slimemold.clock_install import ClockInstallation, discover, launchd_label, service_path

LABEL = "org.example.slimemold-tick"
SERVICE_PATH = "/usr/local/libexec/example:/usr/local/bin:/usr/bin:/bin"
ALERT = "/usr/local/libexec/example/notify"
SERVICE_UID = os.getuid() + 1


def plist(path: Path, label: str, *, program: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "Label": label,
        "ProgramArguments": ["/usr/local/libexec/example/slimemold-clock"],
        "EnvironmentVariables": {"PATH": SERVICE_PATH, clock_install.ALERT_COMMAND: ALERT},
    }
    if program is not None:
        payload["Program"] = program
    path.write_bytes(plistlib.dumps(payload))
    path.chmod(0o644)
    return path


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    system = tmp_path / "system-agents"
    home = tmp_path / "home"
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    monkeypatch.setattr(clock_install, "SYSTEM_AGENTS", system)
    return home, agents, system


@pytest.fixture
def trusted_plists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock_install, "protected_marker_directory", lambda path, uid: path)
    monkeypatch.setattr(clock_install, "access", lambda path, mode: False)


def test_uses_the_installed_wrapper_plist_through_the_launchagents_link(
    layout: tuple[Path, Path, Path], tmp_path: Path, trusted_plists: None
) -> None:
    home, agents, system = layout
    target = plist(tmp_path / "installation" / f"{LABEL}.plist", LABEL)
    (agents / target.name).symlink_to(target)
    plist(
        system / "org.other.slimemold-tick.plist",
        "org.other.slimemold-tick",
        program="/usr/local/libexec/another-wrapper",
    )
    assert discover(home, SERVICE_UID) == ClockInstallation(LABEL, SERVICE_PATH, ALERT)


def test_matching_label_and_program_do_not_make_a_user_writable_plist_trusted(
    layout: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, agents, _ = layout
    target = plist(tmp_path / "untrusted" / f"{LABEL}.plist", LABEL)
    (agents / target.name).symlink_to(target)
    with pytest.raises(ValueError, match="clock LaunchAgent not configured"):
        launchd_label(None, home, os.getuid())


@pytest.mark.parametrize(("uid", "mode"), [(os.getuid(), 0o644), (SERVICE_UID, 0o664)])
def test_a_plist_file_itself_must_be_protected(
    layout: tuple[Path, Path, Path], trusted_plists: None, uid: int, mode: int
) -> None:
    home, _, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    target.chmod(mode)
    with pytest.raises(ValueError, match="clock LaunchAgent not configured"):
        launchd_label(None, home, uid)


def test_discovery_ignores_a_broken_link_and_refuses_a_malformed_environment(
    layout: tuple[Path, Path, Path], trusted_plists: None
) -> None:
    home, agents, system = layout
    target = system / f"{LABEL}.plist"
    (agents / target.name).symlink_to(target)
    assert discover(home, SERVICE_UID) is None
    target.parent.mkdir()
    target.write_bytes(
        plistlib.dumps(
            {
                "Label": LABEL,
                "Program": "/usr/local/libexec/example/slimemold-clock",
                "EnvironmentVariables": "not a dictionary",
            }
        )
    )
    target.chmod(0o644)
    with pytest.raises(ValueError, match="EnvironmentVariables must be a dictionary"):
        discover(home, SERVICE_UID)


def test_two_distinct_installations_require_an_explicit_label(
    layout: tuple[Path, Path, Path], trusted_plists: None
) -> None:
    home, agents, system = layout
    other = "org.other.slimemold-tick"
    plist(agents / f"{LABEL}.plist", LABEL)
    plist(system / f"{other}.plist", other)
    with pytest.raises(ValueError, match="multiple installed clock LaunchAgents"):
        launchd_label(None, home, SERVICE_UID)
    assert launchd_label(other, home, SERVICE_UID) == other


def test_a_listing_in_both_launchagents_directories_can_name_the_same_install(
    layout: tuple[Path, Path, Path], trusted_plists: None
) -> None:
    home, agents, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    (agents / target.name).symlink_to(target)
    assert launchd_label(None, home, SERVICE_UID) == LABEL


@pytest.mark.parametrize("value", ["", ":/bin", "/bin:tools", "/bin:\0", ["/bin"]])
def test_service_path_refuses_relative_or_empty_search_locations(value: object) -> None:
    with pytest.raises(ValueError, match="absolute directories"):
        service_path(value)
