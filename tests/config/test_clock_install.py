import errno
import os
import plistlib
import stat
from pathlib import Path

import pytest

from slimemold.config import clock_install, service_policy
from slimemold.config.clock_install import ClockInstallation, discover, launchd_label, service_path

LABEL = "org.example.slimemold-tick"
SERVICE_PATH = "/usr/local/libexec/example:/usr/local/bin:/usr/bin:/bin"
ALERT = "/usr/local/libexec/example/notify"
DEPLOY_UID, SERVICE_UID, UNRELATED_UID = 1234, 1235, 1236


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


def file_info(attrs: os.stat_result, owner: int, mode: int | None = None) -> os.stat_result:
    fields = list(attrs)
    fields[4] = owner
    if mode is not None:
        fields[0] = mode
    return os.stat_result(fields)


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    system = tmp_path / "system-agents"
    home = tmp_path / "home"
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    monkeypatch.setattr(clock_install, "SYSTEM_AGENTS", system)
    return home, agents, system


@pytest.fixture
def installed_owners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[Path, int]:
    root = tmp_path.resolve()
    runtime = root / "runtime/clock_install.py"
    runtime.parent.mkdir()
    runtime.touch(mode=0o644)
    overrides: dict[Path, int] = {}

    def metadata(path: Path) -> os.stat_result:
        attrs = path.lstat()
        if path.is_relative_to(root):
            return file_info(attrs, overrides.get(path, DEPLOY_UID))
        return file_info(attrs, 0, attrs.st_mode & ~0o022)

    monkeypatch.setattr(clock_install, "__file__", str(runtime))
    monkeypatch.setattr(clock_install, "lstat", metadata)
    monkeypatch.setattr(clock_install, "fstat", lambda fd: file_info(os.fstat(fd), DEPLOY_UID))
    monkeypatch.setattr(clock_install, "access", lambda path, mode: False)
    monkeypatch.setattr(service_policy, "access", lambda path, mode: False)
    return overrides


def test_uses_the_installed_wrapper_plist_through_the_launchagents_link(
    layout: tuple[Path, Path, Path], tmp_path: Path, installed_owners: dict[Path, int]
) -> None:
    home, agents, system = layout
    target = plist(tmp_path / "installation" / f"{LABEL}.plist", LABEL)
    (agents / target.name).symlink_to(target)
    plist(system / "org.other-not-slimemold-tick.plist", "org.other-not-slimemold-tick")
    plist(
        system / "org.other.slimemold-tick.plist",
        "org.other.slimemold-tick",
        program="/usr/local/libexec/another-wrapper",
    )
    assert discover(home, SERVICE_UID) == ClockInstallation(LABEL, SERVICE_PATH, ALERT)


@pytest.mark.parametrize("component", ["file", "parent", "runtime_parent"])
def test_only_root_and_the_protected_runtime_owner_can_supply_the_plist(
    layout: tuple[Path, Path, Path],
    installed_owners: dict[Path, int],
    monkeypatch: pytest.MonkeyPatch,
    component: str,
) -> None:
    home, _, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    if component == "file":
        monkeypatch.setattr(
            clock_install, "fstat", lambda fd: file_info(os.fstat(fd), UNRELATED_UID)
        )
    elif component == "parent":
        installed_owners[target.parent.resolve()] = UNRELATED_UID
    else:
        installed_owners[Path(clock_install.__file__).parent] = UNRELATED_UID
    with pytest.raises(ValueError, match="owned by root or the installation owner"):
        launchd_label(None, home, SERVICE_UID)


def test_a_root_owned_plist_does_not_require_a_protected_copy_of_the_cli(
    layout: tuple[Path, Path, Path],
    installed_owners: dict[Path, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    for directory in target.resolve().parents:
        installed_owners[directory] = 0
    installed_owners[Path(clock_install.__file__)] = SERVICE_UID
    monkeypatch.setattr(clock_install, "fstat", lambda fd: file_info(os.fstat(fd), 0))
    assert discover(home, SERVICE_UID) == ClockInstallation(LABEL, SERVICE_PATH, ALERT)


@pytest.mark.parametrize("component", ["file", "directory"])
def test_group_writable_entries_are_rejected_even_with_the_installation_owner(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int], component: str
) -> None:
    home, _, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    if component == "file":
        target.chmod(0o664)
        reason = "protected regular file"
    else:
        target.parent.chmod(0o775)
        reason = "not protected from writes"
    with pytest.raises(ValueError, match=reason):
        launchd_label(None, home, SERVICE_UID)


def test_the_service_account_may_not_write_the_plist(
    layout: tuple[Path, Path, Path],
    installed_owners: dict[Path, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL).resolve()
    monkeypatch.setattr(clock_install, "access", lambda path, mode: path == target)
    with pytest.raises(ValueError, match="protected regular file"):
        launchd_label(None, home, SERVICE_UID)


def test_the_service_account_cannot_own_the_plist(
    layout: tuple[Path, Path, Path],
    installed_owners: dict[Path, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _, system = layout
    plist(system / f"{LABEL}.plist", LABEL)
    monkeypatch.setattr(clock_install, "fstat", lambda fd: file_info(os.fstat(fd), SERVICE_UID))
    with pytest.raises(ValueError, match="protected regular file"):
        launchd_label(None, home, SERVICE_UID)


def test_read_plist_refuses_a_symbolic_link_at_the_resolved_target(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    _, agents, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    link = agents.resolve() / target.name
    link.symlink_to(target)
    with pytest.raises(OSError) as error:
        clock_install.read_plist(link, SERVICE_UID, frozenset({0, DEPLOY_UID}))
    assert error.value.errno == errno.ELOOP


def test_the_plist_must_be_a_regular_file(
    layout: tuple[Path, Path, Path],
    installed_owners: dict[Path, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _, system = layout
    plist(system / f"{LABEL}.plist", LABEL)
    monkeypatch.setattr(
        clock_install, "fstat", lambda fd: file_info(os.fstat(fd), DEPLOY_UID, stat.S_IFIFO | 0o644)
    )
    with pytest.raises(ValueError, match="protected regular file"):
        launchd_label(None, home, SERVICE_UID)


@pytest.mark.parametrize(
    ("reason", "alteration"),
    [
        ("Label must match", {"Label": "org.other.slimemold-tick"}),
        ("absolute program path", {"Program": "slimemold-clock"}),
        ("EnvironmentVariables must be a dictionary", {"EnvironmentVariables": "not a dictionary"}),
    ],
)
def test_a_malformed_candidate_does_not_count_as_absent(
    layout: tuple[Path, Path, Path],
    installed_owners: dict[Path, int],
    reason: str,
    alteration: dict[str, str],
) -> None:
    home, _, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    data = plistlib.loads(target.read_bytes())
    target.write_bytes(plistlib.dumps({**data, **alteration}))
    with pytest.raises(ValueError, match=reason):
        discover(home, SERVICE_UID)


def test_missing_candidates_and_unreadable_candidates_are_distinguished(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, agents, system = layout
    assert discover(home, SERVICE_UID) is None
    target = system / f"{LABEL}.plist"
    (agents / target.name).symlink_to(target)
    with pytest.raises(ValueError, match="cannot read clock LaunchAgent"):
        discover(home, SERVICE_UID)
    plist(target, LABEL).write_bytes(b"not a plist")
    with pytest.raises(ValueError, match="cannot read clock LaunchAgent"):
        discover(home, SERVICE_UID)


def test_a_plist_over_the_limit_is_refused_even_when_it_parses(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, _, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    target.write_bytes(target.read_bytes() + b" " * (64 * 1024))
    with pytest.raises(ValueError, match="plist is too large"):
        discover(home, SERVICE_UID)


def test_two_distinct_installations_require_an_explicit_label(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, agents, system = layout
    other = "org.other.slimemold-tick"
    plist(agents / f"{LABEL}.plist", LABEL)
    plist(system / f"{other}.plist", other)
    with pytest.raises(ValueError, match="multiple installed clock LaunchAgents"):
        launchd_label(None, home, SERVICE_UID)
    assert launchd_label(other, home, SERVICE_UID) == other


def test_a_listing_in_both_launchagents_directories_can_name_the_same_install(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, agents, system = layout
    target = plist(system / f"{LABEL}.plist", LABEL)
    (agents / target.name).symlink_to(target)
    assert launchd_label(None, home, SERVICE_UID) == LABEL


@pytest.mark.parametrize("value", ["", ":/bin", "/bin:tools", "/bin:\0", ["/bin"]])
def test_service_path_refuses_relative_or_empty_search_locations(value: object) -> None:
    with pytest.raises(ValueError, match="absolute directories"):
        service_path(value)


def supervised_plist(
    path: Path,
    label: str,
    *,
    program: str = "/opt/example/slimemold/current/bin/slimemold",
    extra_args: list[object] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    args: list[object] = [program, "clock", "run", "--as-clock"]
    if extra_args is not None:
        args.extend(extra_args)
    payload = {
        "Label": label,
        "ProgramArguments": args,
        "EnvironmentVariables": {"PATH": SERVICE_PATH, clock_install.ALERT_COMMAND: ALERT},
    }
    path.write_bytes(plistlib.dumps(payload))
    path.chmod(0o644)
    return path


def test_discovers_supervised_slimemold_clock_plist_with_service_config(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, _, system = layout
    label = "org.example.slimemold-clock"
    config = Path("/etc/slimemold/clock-service.toml")
    supervised_plist(
        system / f"{label}.plist",
        label,
        extra_args=["--config", str(config), "--label", label],
    )
    assert discover(home, SERVICE_UID) == ClockInstallation(
        label,
        SERVICE_PATH,
        ALERT,
        supervised=True,
        service_config=config,
    )


def test_discovers_supervised_slimemold_tick_plist_for_inplace_switchover(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, agents, _ = layout
    config = Path("/etc/slimemold/clock-service.toml")
    supervised_plist(
        agents / f"{LABEL}.plist",
        LABEL,
        extra_args=[f"--config={config}"],
    )
    assert discover(home, SERVICE_UID) == ClockInstallation(
        LABEL,
        SERVICE_PATH,
        ALERT,
        supervised=True,
        service_config=config,
    )


def test_discovers_supervised_plist_without_explicit_config_flag(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, _, system = layout
    label = "org.example.slimemold-clock"
    supervised_plist(system / f"{label}.plist", label)
    assert discover(home, SERVICE_UID) == ClockInstallation(
        label,
        SERVICE_PATH,
        ALERT,
        supervised=True,
        service_config=None,
    )


def test_ignores_slimemold_plist_running_non_clock_subcommand(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, _, system = layout
    label = "org.example.slimemold-clock"
    target = system / f"{label}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(
        plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": ["/opt/example/bin/slimemold", "health"],
                "EnvironmentVariables": {"PATH": SERVICE_PATH},
            }
        )
    )
    target.chmod(0o644)
    assert discover(home, SERVICE_UID) is None


@pytest.mark.parametrize(
    ("extra_args", "reason"),
    [
        (["--config", "relative/clock-service.toml"], "--config must name an absolute path"),
        (["--config"], "--config must name an absolute path"),
        (["--config=relative.toml"], "--config must name an absolute path"),
        ([123], "ProgramArguments must be strings"),
    ],
)
def test_supervised_plist_rejects_malformed_arguments(
    layout: tuple[Path, Path, Path],
    installed_owners: dict[Path, int],
    extra_args: list[object],
    reason: str,
) -> None:
    home, _, system = layout
    label = "org.example.slimemold-clock"
    supervised_plist(system / f"{label}.plist", label, extra_args=extra_args)
    with pytest.raises(ValueError, match=reason):
        discover(home, SERVICE_UID)


def test_supervised_plist_rejects_nul_in_config_argument() -> None:
    label = "org.example.slimemold-clock"
    payload = {
        "Label": label,
        "ProgramArguments": [
            "/opt/example/slimemold/current/bin/slimemold",
            "clock",
            "run",
            "--config",
            "/etc/slimemold/\0bad.toml",
        ],
    }
    with pytest.raises(ValueError, match="--config must name an absolute path"):
        clock_install.from_plist(payload, label)


def test_legacy_tick_and_supervised_clock_together_are_ambiguous(
    layout: tuple[Path, Path, Path], installed_owners: dict[Path, int]
) -> None:
    home, agents, system = layout
    clock_label = "org.example.slimemold-clock"
    plist(agents / f"{LABEL}.plist", LABEL)
    supervised_plist(system / f"{clock_label}.plist", clock_label)
    with pytest.raises(ValueError, match="multiple installed clock LaunchAgents"):
        discover(home, SERVICE_UID)
    assert launchd_label(clock_label, home, SERVICE_UID) == clock_label


def test_discover_label_verifies_target_only_and_ignores_unrelated_plists(
    layout: tuple[Path, Path, Path],
    installed_owners: dict[Path, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, agents, system = layout
    clock_label = "org.example.slimemold-clock"
    config = Path("/etc/slimemold/clock-service.toml")
    plist(agents / f"{LABEL}.plist", LABEL)
    supervised_plist(
        system / f"{clock_label}.plist",
        clock_label,
        extra_args=["--config", str(config)],
    )

    found = clock_install.discover_label(clock_label, home, SERVICE_UID)
    assert found == ClockInstallation(
        clock_label,
        SERVICE_PATH,
        ALERT,
        supervised=True,
        service_config=config,
    )
    assert clock_install.discover_label("org.missing.slimemold-clock", home, SERVICE_UID) is None

    # Duplicate distinct files with the same label are refused.
    supervised_plist(agents / f"{clock_label}.plist", clock_label)
    with pytest.raises(ValueError, match="multiple installed clock LaunchAgents"):
        clock_install.discover_label(clock_label, home, SERVICE_UID)

    # Unprotected target plist is refused.
    (agents / f"{clock_label}.plist").unlink()
    monkeypatch.setattr(clock_install, "fstat", lambda fd: file_info(os.fstat(fd), SERVICE_UID))
    with pytest.raises(ValueError, match="protected regular file"):
        clock_install.discover_label(clock_label, home, SERVICE_UID)

    # Invalid label names are refused.
    with pytest.raises(ValueError, match="invalid clock LaunchAgent label"):
        clock_install.discover_label("../escape", home, SERVICE_UID)
