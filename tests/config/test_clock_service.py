import errno
import hashlib
import os
import plistlib
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from slimemold.config import clock_install, clock_service, service_policy
from slimemold.config.clock_service import (
    ClockServiceConfig,
    ExtraTimedJob,
    JobSecrets,
    ModelsJob,
    conflicting_launchd_labels,
    default_config_path,
    parse_clock_service_config,
    read_clock_service_config,
    render_plist,
    validate_label,
    writable_command_warnings,
    write_plist,
)
from slimemold.config.launcher_file import SYSTEM_PATH, Injector

DEPLOY_UID, SERVICE_UID, UNRELATED_UID = 1234, 1235, 1236
LABEL_CLOCK = "org.example.slimemold-clock"
LABEL_TICK = "org.example.slimemold-tick"
PROGRAM = Path("/opt/example/slimemold/current/bin/slimemold")
CONFIG_PATH = Path("/etc/slimemold/clock-service.toml")


def file_info(attrs: os.stat_result, owner: int, mode: int | None = None) -> os.stat_result:
    fields = list(attrs)
    fields[4] = owner
    if mode is not None:
        fields[0] = mode
    return os.stat_result(fields)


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


def write_config(path: Path, content: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["/bin/launchctl"], returncode, stdout, stderr)


def test_default_config_path_switches_on_as_clock() -> None:
    home = Path("/Users/example")
    assert default_config_path(home, as_clock=True) == clock_service.SERVICE_CONFIG
    assert default_config_path(home, as_clock=False) == home / clock_service.USER_CONFIG


def test_empty_config_applies_expected_defaults(tmp_path: Path) -> None:
    home = tmp_path / "home"
    path = write_config(tmp_path / "clock-service.toml", "", mode=0o600)
    cfg = read_clock_service_config(path, home, require_protected=False)
    assert cfg == ClockServiceConfig(
        digest=hashlib.sha256(b"").hexdigest(),
        path=tuple(Path(part) for part in SYSTEM_PATH),
        alert_command=None,
        log_dir=home / "Library/Logs/slimemold",
        injector=None,
        tick_interval_secs=300,
        tick_timeout_secs=1800,
        nudge_timeout_secs=300,
        poll_interval_secs=300,
        poll_timeout_secs=180,
        poll_wait_for_tick_secs=300,
        resources_interval_secs=60,
        resources_timeout_secs=45,
        resources_nice=5,
        resources_low_priority_io=True,
        drain_limit_secs=300,
        waiting_enabled=True,
        job_secrets={
            "tick": JobSecrets(),
            "nudge": JobSecrets(),
            "poll": JobSecrets(),
            "resources": JobSecrets(),
            "waiting": JobSecrets(),
        },
        extra_jobs=(),
    )


def test_full_config_parses_injector_builtin_jobs_and_extra_timed_jobs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    raw = """
path = ["/opt/example/bin", "/usr/bin", "/bin"]
alert_command = "/opt/example/libexec/notify"
log_dir = "~/Logs/clock"
drain_limit_secs = 420

[injector]
command = ["/opt/example/bin/secret-exec", "--"]
store = "/etc/slimemold/secrets.enc"
store_variable = "SECRETS_STORE"
forbidden_stores = ["~/personal/secrets.yaml"]
forbid_caller_store = true

[injector.env]
INJECTOR_KEY_FILE = "/etc/slimemold/age.key"

[jobs.tick]
interval_secs = 120
timeout_secs = 900

[jobs.nudge]
timeout_secs = 180

[jobs.poll]
interval_secs = 240
timeout_secs = 150
wait_for_tick_secs = 0
required_secrets = ["GH_TOKEN"]
optional_secrets = ["GH_TOKEN_ORG"]

[jobs.resources]
interval_secs = 30
timeout_secs = 20
nice = 10
low_priority_io = false

[jobs.waiting]
enabled = false
required_secrets = ["GH_TOKEN"]
optional_secrets = ["GH_TOKEN_ALT"]

[[timed_jobs]]
name = "usage_refresh"
argv = ["/opt/example/bin/slimemold", "usage", "refresh"]
interval_secs = 600
timeout_secs = 90
log_file = "usage.log"
nice = 8
low_priority_io = true
when_exists = "~/.config/slimemold/usage.toml"
required_secrets = ["USAGE_KEY"]
optional_secrets = ["USAGE_FALLBACK"]
"""
    path = write_config(tmp_path / "clock-service.toml", raw, mode=0o600)
    cfg = read_clock_service_config(path, home, require_protected=False)
    assert cfg.digest == hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert cfg.path == (Path("/opt/example/bin"), Path("/usr/bin"), Path("/bin"))
    assert cfg.alert_command == "/opt/example/libexec/notify"
    assert cfg.log_dir == home / "Logs/clock"
    assert cfg.drain_limit_secs == 420
    assert cfg.injector == Injector(
        command=("/opt/example/bin/secret-exec", "--"),
        env={"INJECTOR_KEY_FILE": "/etc/slimemold/age.key"},
        store=Path("/etc/slimemold/secrets.enc"),
        store_variable="SECRETS_STORE",
        forbidden_stores=(home / "personal/secrets.yaml",),
        forbid_caller_store=True,
    )
    assert cfg.tick_interval_secs == 120
    assert cfg.tick_timeout_secs == 900
    assert cfg.nudge_timeout_secs == 180
    assert cfg.poll_interval_secs == 240
    assert cfg.poll_timeout_secs == 150
    assert cfg.poll_wait_for_tick_secs == 0
    assert cfg.resources_interval_secs == 30
    assert cfg.resources_timeout_secs == 20
    assert cfg.resources_nice == 10
    assert cfg.resources_low_priority_io is False
    assert cfg.waiting_enabled is False
    assert cfg.job_secrets["poll"] == JobSecrets(("GH_TOKEN",), ("GH_TOKEN_ORG",))
    assert cfg.job_secrets["waiting"] == JobSecrets(("GH_TOKEN",), ("GH_TOKEN_ALT",))
    assert cfg.job_secrets["usage_refresh"] == JobSecrets(("USAGE_KEY",), ("USAGE_FALLBACK",))
    assert cfg.extra_jobs == (
        ExtraTimedJob(
            name="usage_refresh",
            interval_secs=600,
            timeout_secs=90,
            argv=("/opt/example/bin/slimemold", "usage", "refresh"),
            log_file="usage.log",
            nice=8,
            low_priority_io=True,
            when_exists=home / ".config/slimemold/usage.toml",
            secrets=JobSecrets(("USAGE_KEY",), ("USAGE_FALLBACK",)),
        ),
    )


@pytest.mark.parametrize(
    ("data", "match"),
    [
        ({"injector_from": "/etc/slimemold/launcher.toml"}, "unknown keys in clock service config"),
        ({"extra_key": 1}, "unknown keys in clock service config"),
        ({"path": []}, "non-empty list of absolute directories"),
        ({"path": ["relative/bin"]}, "absolute directories without ':'"),
        ({"path": ["/usr/bin:/bin"]}, "absolute directories without ':'"),
        ({"path": "/usr/bin"}, "non-empty list of absolute directories"),
        ({"alert_command": "   "}, "alert_command: expected a non-empty printable string"),
        (
            {"alert_command": "/bin/notify\0"},
            "alert_command: expected a non-empty printable string",
        ),
        (
            {"alert_command": "notify-room"},
            "alert_command: expected an absolute executable path without '\\.\\.'",
        ),
        (
            {"alert_command": "/"},
            "alert_command: expected an absolute executable path without '\\.\\.'",
        ),
        (
            {"alert_command": "/opt/../bin/notify"},
            "alert_command: expected an absolute executable path without '\\.\\.'",
        ),
        ({"log_dir": "relative/logs"}, "log_dir: expected an absolute path"),
        ({"drain_limit_secs": 0}, "drain_limit_secs: expected an integer >= 1"),
        ({"drain_limit_secs": True}, "drain_limit_secs: expected an integer"),
        ({"injector": {"command": ["relative"]}}, "injector.command: expected a command"),
        ({"injector": {"command": ["/bin/inj"], "store": "/s"}}, "belong together"),
        ({"jobs": {"unknown": {}}}, "unknown keys in jobs"),
        ({"jobs": {"tick": {"interval_secs": 0}}}, "jobs.tick.interval_secs"),
        ({"jobs": {"tick": {"bogus": 1}}}, "unknown keys in jobs.tick"),
        ({"jobs": {"nudge": {"interval_secs": 60}}}, "unknown keys in jobs.nudge"),
        ({"jobs": {"poll": {"wait_for_tick_secs": -1}}}, "jobs.poll.wait_for_tick_secs"),
        ({"jobs": {"resources": {"nice": 21}}}, "jobs.resources.nice"),
        ({"jobs": {"resources": {"nice": -1}}}, "jobs.resources.nice"),
        ({"jobs": {"resources": {"low_priority_io": "yes"}}}, "expected true or false"),
        ({"jobs": {"waiting": {"enabled": 1}}}, "jobs.waiting.enabled: expected true or false"),
        ({"jobs": {"poll": {"required_secrets": ["PATH"]}}}, "PATH is not configurable"),
        ({"jobs": {"poll": {"required_secrets": ["SLIMEMOLD_X"]}}}, "not configurable"),
        ({"jobs": {"poll": {"required_secrets": ["LC_ALL"]}}}, "always passes"),
        (
            {
                "jobs": {
                    "poll": {"required_secrets": ["GH_TOKEN"], "optional_secrets": ["GH_TOKEN"]}
                }
            },
            "both required and optional: GH_TOKEN",
        ),
        (
            {"jobs": {"poll": {"required_secrets": ["GH_TOKEN"]}}},
            "required_secrets and optional_secrets require an \\[injector\\] table",
        ),
        (
            {"jobs": {"waiting": {"optional_secrets": ["GH_TOKEN_ALT"]}}},
            "required_secrets and optional_secrets require an \\[injector\\] table",
        ),
        (
            {
                "timed_jobs": [
                    {
                        "name": "alpha",
                        "argv": ["/bin/true"],
                        "interval_secs": 10,
                        "timeout_secs": 5,
                        "required_secrets": ["API_KEY"],
                    }
                ]
            },
            "required_secrets and optional_secrets require an \\[injector\\] table",
        ),
        (
            {
                "injector": {
                    "command": ["/bin/inj"],
                    "store": "/etc/secrets",
                    "store_variable": "STORE_PATH",
                },
                "jobs": {"poll": {"required_secrets": ["STORE_PATH"]}},
            },
            "variables with more than one source: STORE_PATH",
        ),
        (
            {
                "injector": {"command": ["/bin/inj"], "env": {"SHARED": "/etc/key"}},
                "jobs": {"poll": {"optional_secrets": ["SHARED"]}},
            },
            "variables with more than one source: SHARED",
        ),
        (
            {
                "injector": {
                    "command": ["/bin/inj"],
                    "store": "/etc/secrets",
                    "store_variable": "SHARED",
                    "env": {"SHARED": "/etc/key"},
                }
            },
            "variables with more than one source: SHARED",
        ),
        ({"timed_jobs": "not-a-list"}, "timed_jobs: expected a list of tables"),
        ({"timed_jobs": ["not-a-table"]}, "timed_jobs\\[0\\]: expected a table"),
        (
            {
                "timed_jobs": [
                    {
                        "name": "BadName",
                        "argv": ["/bin/true"],
                        "interval_secs": 10,
                        "timeout_secs": 5,
                    }
                ]
            },
            "lowercase fleet name",
        ),
        (
            {
                "timed_jobs": [
                    {
                        "name": "tick",
                        "argv": ["/bin/true"],
                        "interval_secs": 10,
                        "timeout_secs": 5,
                    }
                ]
            },
            "collides with built-in job",
        ),
        (
            {
                "timed_jobs": [
                    {
                        "name": "alpha",
                        "argv": ["/bin/true"],
                        "interval_secs": 10,
                        "timeout_secs": 5,
                    },
                    {
                        "name": "alpha",
                        "argv": ["/bin/true"],
                        "interval_secs": 10,
                        "timeout_secs": 5,
                    },
                ]
            },
            "duplicate timed job",
        ),
        (
            {
                "timed_jobs": [
                    {"name": "alpha", "argv": ["relative"], "interval_secs": 10, "timeout_secs": 5}
                ]
            },
            "absolute program path",
        ),
        (
            {"timed_jobs": [{"name": "alpha", "argv": [], "interval_secs": 10, "timeout_secs": 5}]},
            "non-empty list of strings",
        ),
        (
            {"timed_jobs": [{"name": "alpha", "argv": ["/bin/true"], "timeout_secs": 5}]},
            "interval_secs: required",
        ),
        (
            {"timed_jobs": [{"name": "alpha", "argv": ["/bin/true"], "interval_secs": 10}]},
            "timeout_secs: required",
        ),
        (
            {
                "timed_jobs": [
                    {
                        "name": "alpha",
                        "argv": ["/bin/true"],
                        "interval_secs": 10,
                        "timeout_secs": 5,
                        "log_file": "../escape.log",
                    }
                ]
            },
            "plain filename without '/' or '..'",
        ),
        (
            {
                "timed_jobs": [
                    {
                        "name": "alpha",
                        "argv": ["/bin/true"],
                        "interval_secs": 10,
                        "timeout_secs": 5,
                        "log_file": "sub/file.log",
                    }
                ]
            },
            "plain filename without '/' or '..'",
        ),
        (
            {
                "timed_jobs": [
                    {
                        "name": "alpha",
                        "argv": ["/bin/true"],
                        "interval_secs": 10,
                        "timeout_secs": 5,
                        "unknown_field": 1,
                    }
                ]
            },
            "unknown keys in timed_jobs\\[0\\]",
        ),
    ],
)
def test_invalid_schema_entries_are_refused(data: dict[str, object], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        parse_clock_service_config(data, Path("/Users/example"), "digest")


def test_protected_config_accepts_installation_owner_and_root_owned_symlink_parent(
    tmp_path: Path, installed_owners: dict[Path, int]
) -> None:
    real_dir = tmp_path.resolve() / "private-etc/slimemold"
    target = write_config(real_dir / "clock-service.toml", 'alert_command = "/bin/notify"\n')
    alias = tmp_path.resolve() / "etc-link"
    alias.symlink_to(tmp_path.resolve() / "private-etc")
    installed_owners[alias] = 0
    cfg = read_clock_service_config(
        alias / "slimemold/clock-service.toml",
        tmp_path / "home",
        uid=SERVICE_UID,
        require_protected=True,
    )
    assert cfg.alert_command == "/bin/notify"
    assert target.exists()


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("service_owns_file", "protected regular file"),
        ("unrelated_owns_file", "protected regular file"),
        ("service_can_write_file", "protected regular file"),
        ("group_writable_file", "protected regular file"),
        ("non_regular_file", "protected regular file"),
        ("service_owns_parent", "not owned by root or the installation owner"),
        ("unrelated_owns_parent", "not owned by root or the installation owner"),
        ("group_writable_parent", "not protected from writes"),
        ("hard_link", "one hard link"),
        ("oversized", "exceeds size limit"),
    ],
)
def test_protected_config_enforces_strict_trust_boundaries(
    tmp_path: Path,
    installed_owners: dict[Path, int],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    reason: str,
) -> None:
    target = write_config(tmp_path.resolve() / "etc/clock-service.toml", "")
    if fault == "service_owns_file":
        monkeypatch.setattr(
            clock_install,
            "fstat",
            lambda fd: file_info(
                os.fstat(fd),
                DEPLOY_UID if stat.S_ISDIR(os.fstat(fd).st_mode) else SERVICE_UID,
            ),
        )
    elif fault == "unrelated_owns_file":
        monkeypatch.setattr(
            clock_install,
            "fstat",
            lambda fd: file_info(
                os.fstat(fd),
                DEPLOY_UID if stat.S_ISDIR(os.fstat(fd).st_mode) else UNRELATED_UID,
            ),
        )
    elif fault == "service_can_write_file":
        monkeypatch.setattr(clock_install, "access", lambda path, mode: path == target)
    elif fault == "group_writable_file":
        target.chmod(0o664)
    elif fault == "non_regular_file":
        monkeypatch.setattr(
            clock_install,
            "fstat",
            lambda fd: file_info(
                os.fstat(fd),
                DEPLOY_UID,
                os.fstat(fd).st_mode
                if stat.S_ISDIR(os.fstat(fd).st_mode)
                else stat.S_IFIFO | 0o644,
            ),
        )
    elif fault == "service_owns_parent":
        installed_owners[target.parent] = SERVICE_UID
    elif fault == "unrelated_owns_parent":
        installed_owners[target.parent] = UNRELATED_UID
    elif fault == "group_writable_parent":
        target.parent.chmod(0o775)
    elif fault == "hard_link":
        (target.parent / "alias.toml").hardlink_to(target)
    elif fault == "oversized":
        target.write_bytes(b" " * (clock_service.MAX_CONFIG_BYTES + 1))

    with pytest.raises(ValueError, match=reason):
        read_clock_service_config(
            target, tmp_path / "home", uid=SERVICE_UID, require_protected=True
        )


def test_protected_config_refuses_symlink_file_and_service_owned_parent_symlink(
    tmp_path: Path, installed_owners: dict[Path, int]
) -> None:
    root = tmp_path.resolve()
    real = write_config(root / "etc/real.toml", "")
    link = root / "etc/clock-service.toml"
    link.symlink_to(real)
    with pytest.raises(OSError) as err:
        read_clock_service_config(link, root / "home", uid=SERVICE_UID, require_protected=True)
    assert err.value.errno == errno.ELOOP

    parent_link = root / "evil-link"
    parent_link.symlink_to(root / "etc")
    installed_owners[parent_link] = SERVICE_UID
    with pytest.raises(ValueError, match="not owned by root or the installation owner"):
        read_clock_service_config(
            parent_link / "real.toml", root / "home", uid=SERVICE_UID, require_protected=True
        )


def test_protected_config_accepts_relative_symlink_and_dotdot_traversal(
    tmp_path: Path, installed_owners: dict[Path, int]
) -> None:
    root = tmp_path.resolve()
    real_dir = root / "private-etc/slimemold"
    write_config(real_dir / "clock-service.toml", 'alert_command = "/bin/notify"\n')
    alias = root / "etc"
    alias.symlink_to(Path("private-etc"))
    installed_owners[alias] = 0
    cfg = read_clock_service_config(
        alias / "slimemold/../slimemold/clock-service.toml",
        tmp_path / "home",
        uid=SERVICE_UID,
        require_protected=True,
    )
    assert cfg.alert_command == "/bin/notify"


def test_protected_config_refuses_symlink_loop_and_service_owned_symlink_target(
    tmp_path: Path, installed_owners: dict[Path, int]
) -> None:
    root = tmp_path.resolve()
    first = root / "loop-a"
    second = root / "loop-b"
    first.symlink_to(second)
    second.symlink_to(first)
    with pytest.raises(ValueError, match="too many directory symlinks"):
        read_clock_service_config(
            first / "clock-service.toml",
            root / "home",
            uid=SERVICE_UID,
            require_protected=True,
        )

    target_dir = root / "service-owned"
    write_config(target_dir / "clock-service.toml", "")
    root_link = root / "root-link"
    root_link.symlink_to(target_dir)
    installed_owners[root_link] = 0
    installed_owners[target_dir] = SERVICE_UID
    with pytest.raises(ValueError, match="not owned by root or the installation owner"):
        read_clock_service_config(
            root_link / "clock-service.toml",
            root / "home",
            uid=SERVICE_UID,
            require_protected=True,
        )


def test_read_installation_file_rejects_root_path_and_same_inode_parent_change(
    tmp_path: Path,
    installed_owners: dict[Path, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="expected a regular file path"):
        clock_install.read_installation_file(
            Path("/"), SERVICE_UID, frozenset({0, DEPLOY_UID}), limit=1024
        )

    target = write_config(tmp_path.resolve() / "etc/clock-service.toml", "")
    monkeypatch.setattr(
        clock_install,
        "fstat",
        lambda fd: file_info(
            os.fstat(fd),
            SERVICE_UID if stat.S_ISDIR(os.fstat(fd).st_mode) else DEPLOY_UID,
        ),
    )
    with pytest.raises(ValueError, match="not owned by root or the installation owner"):
        read_clock_service_config(
            target, tmp_path / "home", uid=SERVICE_UID, require_protected=True
        )


def test_protected_config_refuses_relative_path(
    tmp_path: Path, installed_owners: dict[Path, int]
) -> None:
    with pytest.raises(ValueError, match="expected an absolute path"):
        read_clock_service_config(
            Path("relative/clock-service.toml"),
            tmp_path / "home",
            uid=SERVICE_UID,
            require_protected=True,
        )


@pytest.mark.parametrize(
    "damage",
    [
        "symlink",
        "hard_link",
        "group_writable",
        "other_owner_file",
        "group_writable_parent",
        "other_owner_parent",
        "oversized",
        "bad_toml",
    ],
)
def test_unprotected_config_still_refuses_unsafe_or_damaged_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    target = write_config(tmp_path / "clock-service.toml", "", mode=0o600)
    if damage == "symlink":
        link = tmp_path / "link.toml"
        link.symlink_to(target)
        with pytest.raises(OSError) as err:
            read_clock_service_config(link, tmp_path / "home", require_protected=False)
        assert err.value.errno == errno.ELOOP
        return
    if damage == "hard_link":
        (tmp_path / "other.toml").hardlink_to(target)
    elif damage == "group_writable":
        target.chmod(0o664)
    elif damage == "other_owner_file":
        monkeypatch.setattr(
            clock_service,
            "fstat",
            lambda fd: file_info(
                os.fstat(fd),
                os.getuid() if stat.S_ISDIR(os.fstat(fd).st_mode) else UNRELATED_UID,
            ),
        )
    elif damage == "group_writable_parent":
        parent = tmp_path / "shared"
        nested = write_config(parent / "clock-service.toml", "", mode=0o600)
        parent.chmod(0o775)
        with pytest.raises(ValueError, match="not group- or world-writable"):
            read_clock_service_config(nested, tmp_path / "home", require_protected=False)
        return
    elif damage == "other_owner_parent":
        monkeypatch.setattr(
            clock_service,
            "fstat",
            lambda fd: file_info(
                os.fstat(fd),
                UNRELATED_UID if stat.S_ISDIR(os.fstat(fd).st_mode) else os.getuid(),
            ),
        )
    elif damage == "oversized":
        target.write_bytes(b"#" * (clock_service.MAX_CONFIG_BYTES + 1))
    elif damage == "bad_toml":
        target.write_text("not = [valid toml", encoding="utf-8")

    with pytest.raises(ValueError):
        read_clock_service_config(target, tmp_path / "home", require_protected=False)


def test_render_plist_produces_valid_xml_and_roundtrips_with_clock_install(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    cfg = parse_clock_service_config(
        {
            "path": ["/opt/example/bin", "/usr/bin", "/bin"],
            "alert_command": "/opt/example/libexec/notify",
            "log_dir": "~/Library/Logs/slimemold",
            "drain_limit_secs": 240,
        },
        home,
        "digest",
    )
    rendered = render_plist(cfg, label=LABEL_CLOCK, program=PROGRAM, config_path=CONFIG_PATH)
    loaded = plistlib.loads(rendered)
    assert loaded == {
        "Label": LABEL_CLOCK,
        "ProgramArguments": [
            str(PROGRAM),
            "clock",
            "run",
            "--as-clock",
            "--config",
            str(CONFIG_PATH),
            "--label",
            LABEL_CLOCK,
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "LimitLoadToSessionType": "Background",
        "ProcessType": "Interactive",
        "ExitTimeOut": 270,
        "StandardOutPath": str(home / "Library/Logs/slimemold/supervisor.log"),
        "StandardErrorPath": str(home / "Library/Logs/slimemold/supervisor.log"),
        "EnvironmentVariables": {
            "PATH": "/opt/example/bin:/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
            "SLIMEMOLD_ALERT_COMMAND": "/opt/example/libexec/notify",
        },
    }
    discovered = clock_install.from_plist(loaded, LABEL_CLOCK)
    assert discovered == clock_install.ClockInstallation(
        LABEL_CLOCK,
        "/opt/example/bin:/usr/bin:/bin",
        "/opt/example/libexec/notify",
        supervised=True,
        service_config=CONFIG_PATH,
    )


def test_render_plist_omits_alert_command_when_unset(tmp_path: Path) -> None:
    cfg = parse_clock_service_config({}, tmp_path / "home", "digest")
    loaded = plistlib.loads(
        render_plist(cfg, label=LABEL_TICK, program=PROGRAM, config_path=CONFIG_PATH)
    )
    assert loaded["EnvironmentVariables"] == {
        "PATH": os.pathsep.join(SYSTEM_PATH),
        "LANG": "en_US.UTF-8",
    }


@pytest.mark.parametrize(
    "bad_label",
    [
        "",
        "slimemold-clock",
        ".slimemold-clock",
        "org..example.slimemold-clock",
        "org.example.other",
        "org.example/bad.slimemold-clock",
        "org example.slimemold-clock",
    ],
)
def test_validate_label_rejects_invalid_labels(bad_label: str) -> None:
    with pytest.raises(ValueError, match="ASCII domain-style label"):
        validate_label(bad_label)


def test_render_plist_rejects_relative_program_or_config(tmp_path: Path) -> None:
    cfg = parse_clock_service_config({}, tmp_path / "home", "digest")
    with pytest.raises(ValueError, match="program: expected an absolute path"):
        render_plist(cfg, label=LABEL_CLOCK, program=Path("bin/slimemold"), config_path=CONFIG_PATH)
    with pytest.raises(ValueError, match="program: expected an executable named 'slimemold'"):
        render_plist(
            cfg,
            label=LABEL_CLOCK,
            program=Path("/opt/example/bin/slimemold-clock"),
            config_path=CONFIG_PATH,
        )
    with pytest.raises(ValueError, match="program: expected an executable named 'slimemold'"):
        render_plist(
            cfg,
            label=LABEL_CLOCK,
            program=Path("/opt/example/bin/slimemold-custom"),
            config_path=CONFIG_PATH,
        )
    with pytest.raises(ValueError, match="config_path: expected an absolute path"):
        render_plist(
            cfg, label=LABEL_CLOCK, program=PROGRAM, config_path=Path("clock-service.toml")
        )


def test_write_plist_writes_atomically_with_0644_and_refuses_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "agents" / f"{LABEL_CLOCK}.plist"
    payload = b"<plist>v1</plist>"
    write_plist(target, payload)
    assert target.read_bytes() == payload
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert list(target.parent.iterdir()) == [target]

    updated = b"<plist>v2</plist>"
    original = target.stat()
    write_plist(target, updated)
    assert target.stat().st_ino != original.st_ino
    assert target.read_bytes() == updated
    assert list(target.parent.iterdir()) == [target]

    link = tmp_path / "agents" / "link.plist"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="refusing to replace symlink"):
        write_plist(link, updated)

    directory = tmp_path / "agents" / "dir.plist"
    directory.mkdir()
    with pytest.raises(ValueError, match="refusing to replace non-file"):
        write_plist(directory, updated)


def test_write_plist_replaces_identical_file_with_wrong_mode(tmp_path: Path) -> None:
    target = tmp_path / "clock.plist"
    write_plist(target, b"plist")
    target.chmod(0o600)
    original = target.stat()

    write_plist(target, b"plist")

    assert target.stat().st_ino != original.st_ino
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_write_plist_breaks_hard_link_to_identical_file(tmp_path: Path) -> None:
    target = tmp_path / "clock.plist"
    write_plist(target, b"plist")
    other = tmp_path / "other.plist"
    other.hardlink_to(target)

    write_plist(target, b"plist")

    assert target.stat().st_nlink == 1
    assert other.read_bytes() == b"plist"


def test_write_plist_replaces_identical_file_owned_by_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "clock.plist"
    write_plist(target, b"plist")
    original = target.stat()
    monkeypatch.setattr(os, "geteuid", lambda: original.st_uid + 1)

    write_plist(target, b"plist")

    assert target.stat().st_ino != original.st_ino


def test_write_plist_checks_path_after_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "clock.plist"
    write_plist(target, b"plist")
    other = tmp_path / "other.plist"
    other.write_bytes(b"stale")
    read = os.read

    def replace_during_read(fd: int, size: int) -> bytes:
        data = read(fd, size)
        other.replace(target)
        return data

    monkeypatch.setattr(os, "read", replace_during_read)
    write_plist(target, b"plist")

    assert target.read_bytes() == b"plist"


def test_write_plist_refuses_fifo(tmp_path: Path) -> None:
    target = tmp_path / "clock.plist"
    os.mkfifo(target)

    with pytest.raises(ValueError, match="refusing to replace non-file"):
        write_plist(target, b"plist")
    assert target.is_fifo()


def _write_agent_plist(path: Path, label: str, *, supervised: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    args = (
        [str(PROGRAM), "clock", "run", "--as-clock"]
        if supervised
        else ["/opt/example/slimemold-clock"]
    )
    path.write_bytes(
        plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": args,
                "EnvironmentVariables": {"PATH": "/usr/bin:/bin"},
            }
        )
    )


def _launchctl_supervised_stdout() -> str:
    return (
        f"\tprogram = {PROGRAM}\n"
        "\targuments = {\n"
        f"\t\t{PROGRAM}\n"
        "\t\tclock\n"
        "\t\trun\n"
        "\t\t--as-clock\n"
        "\t}\n"
    )


def _launchctl_legacy_stdout() -> str:
    return (
        "\tprogram = /opt/example/slimemold-clock\n"
        "\targuments = {\n"
        "\t\t/opt/example/slimemold-clock\n"
        "\t}\n"
    )


def _launchctl_list_stdout(*labels: str) -> str:
    rows = ["PID\tStatus\tLabel"]
    for idx, label in enumerate(labels, start=100):
        rows.append(f"{idx}\t0\t{label}")
    return "\n".join(rows) + "\n"


def test_conflicting_launchd_labels_allows_own_supervised_and_unloaded_others() -> None:
    asked: list[Sequence[str]] = []

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        asked.append(argv)
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout("com.apple.Finder", LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        if argv == ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(113)
        return completed(113)

    assert conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=runner) == ()
    assert asked == [
        ["/bin/launchctl", "list"],
        ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"],
        ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_CLOCK}"],
    ]


def test_conflicting_launchd_labels_allows_desktop_only_supervised_clock() -> None:
    asked: list[Sequence[str]] = []

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        asked.append(argv)
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(113)
        if argv == ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        return completed(113)

    assert conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=runner) == ()
    assert asked == [
        ["/bin/launchctl", "list"],
        ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"],
        ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_CLOCK}"],
    ]


@pytest.mark.parametrize("listed_own", [True, False])
def test_conflicting_launchd_labels_detects_same_supervised_label_in_both_domains(
    listed_own: bool,
) -> None:
    labels = (LABEL_CLOCK,) if listed_own else ()

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(*labels))
        if argv in (
            ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"],
            ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_CLOCK}"],
        ):
            return completed(0, stdout=_launchctl_supervised_stdout())
        return completed(113)

    assert conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=runner) == (
        LABEL_CLOCK,
    )


def test_conflicting_launchd_labels_allows_background_when_gui_domain_absent() -> None:
    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        if argv == ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(112, stderr=f"Could not find domain for user gui: {SERVICE_UID}\n")
        return completed(113)

    assert conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=runner) == ()


def test_conflicting_launchd_labels_fails_closed_on_ambiguous_112_or_absent_user_domain() -> None:
    def gui_112_wrong_stderr(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        return completed(112, stderr="SECRET_OTHER_ERROR\n")

    with pytest.raises(ValueError) as exc_info:
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=gui_112_wrong_stderr)
    assert f"gui/{SERVICE_UID}: launchctl exited 112" in str(exc_info.value)
    assert "SECRET_OTHER_ERROR" not in str(exc_info.value)

    def user_112_absent_msg(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(112, stderr=f"Could not find domain for user: {SERVICE_UID}\n")
        return completed(0, stdout=_launchctl_supervised_stdout())

    with pytest.raises(ValueError, match=f"user/{SERVICE_UID}: launchctl exited 112"):
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=user_112_absent_msg)

    def gui_125_with_domain_text(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        return completed(125, stderr=f"Could not find domain for user gui: {SERVICE_UID}\n")

    with pytest.raises(ValueError, match=f"gui/{SERVICE_UID}: launchctl exited 125"):
        conflicting_launchd_labels(
            SERVICE_UID, own_label=LABEL_CLOCK, runner=gui_125_with_domain_text
        )

    def gui_112_wrong_uid(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        return completed(112, stderr=f"Could not find domain for user gui: {SERVICE_UID + 1}\n")

    with pytest.raises(ValueError, match=f"gui/{SERVICE_UID}: launchctl exited 112"):
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=gui_112_wrong_uid)


def test_conflicting_launchd_labels_fails_closed_when_second_domain_errors_after_hit() -> None:
    def gui_unavailable(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        return completed(125, stdout="SECRET_RAW_STDOUT", stderr="SECRET_RAW_STDERR")

    with pytest.raises(ValueError) as exc_info:
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=gui_unavailable)
    message = str(exc_info.value)
    assert f"gui/{SERVICE_UID}: launchctl exited 125" in message
    assert "SECRET_RAW_STDOUT" not in message
    assert "SECRET_RAW_STDERR" not in message

    def gui_timeout(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        raise subprocess.TimeoutExpired(argv, 2.0)

    with pytest.raises(ValueError, match=f"gui/{SERVICE_UID}: .*timed out"):
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=gui_timeout)

    def user_fails_gui_ok(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(9)
        return completed(0, stdout=_launchctl_supervised_stdout())

    with pytest.raises(ValueError, match=f"user/{SERVICE_UID}: launchctl exited 9"):
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=user_fails_gui_ok)


def test_conflicting_launchd_labels_detects_legacy_and_malformed_own_label() -> None:
    def legacy_in_user(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_TICK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_TICK}"]:
            return completed(0, stdout=_launchctl_legacy_stdout())
        return completed(113)

    assert conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_TICK, runner=legacy_in_user) == (
        LABEL_TICK,
    )

    def legacy_in_user_gui_timeout(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_TICK))
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_TICK}"]:
            return completed(0, stdout=_launchctl_legacy_stdout())
        raise subprocess.TimeoutExpired(argv, 2.0)

    assert conflicting_launchd_labels(
        SERVICE_UID, own_label=LABEL_TICK, runner=legacy_in_user_gui_timeout
    ) == (LABEL_TICK,)

    def malformed_in_gui(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout())
        if argv == ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout="arguments = {\n\t/bin/slimemold\n")
        return completed(113)

    assert conflicting_launchd_labels(
        SERVICE_UID, own_label=LABEL_CLOCK, runner=malformed_in_gui
    ) == (LABEL_CLOCK,)


def test_conflicting_launchd_labels_detects_stale_legacy_own_label() -> None:
    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_TICK))
        if argv == ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_TICK}"]:
            return completed(0, stdout=_launchctl_legacy_stdout())
        return completed(113)

    assert conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_TICK, runner=runner) == (
        LABEL_TICK,
    )


def test_conflicting_launchd_labels_detects_loaded_without_plist_and_replaces(
    tmp_path: Path,
) -> None:
    other = "org.other.slimemold-clock"
    replaced = "org.example.slimemold-resources"

    # Notice: no plist files exist anywhere on disk; launchctl list alone finds them.
    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(
                0,
                stdout=_launchctl_list_stdout(
                    "com.apple.Finder",
                    LABEL_CLOCK,
                    LABEL_TICK,
                    other,
                    replaced,
                ),
            )
        if argv == ["/bin/launchctl", "print", f"user/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(113)
        if argv == ["/bin/launchctl", "print", f"gui/{SERVICE_UID}/{LABEL_CLOCK}"]:
            return completed(0, stdout=_launchctl_supervised_stdout())
        return completed(0, stdout=_launchctl_legacy_stdout())

    assert conflicting_launchd_labels(
        SERVICE_UID,
        own_label=LABEL_CLOCK,
        replaces=(replaced, "org.example.unloaded"),
        runner=runner,
    ) == (replaced, LABEL_TICK, other)
    assert conflicting_launchd_labels(
        SERVICE_UID, own_label=None, replaces=(replaced,), runner=runner
    ) == (LABEL_CLOCK, replaced, LABEL_TICK, other)

    cfg = parse_clock_service_config({"replaces": [replaced, replaced]}, tmp_path / "home", "d1")
    assert cfg.replaces == (replaced,)
    with pytest.raises(ValueError, match="replaces: invalid launchd label"):
        parse_clock_service_config({"replaces": ["bad/label"]}, tmp_path / "home", "d2")
    with pytest.raises(ValueError, match="replaces: expected a list"):
        parse_clock_service_config({"replaces": replaced}, tmp_path / "home", "d3")


def test_conflicting_launchd_labels_fails_closed_on_launchctl_error() -> None:
    with pytest.raises(ValueError, match="launchctl exited 3"):
        conflicting_launchd_labels(
            SERVICE_UID,
            own_label=LABEL_CLOCK,
            runner=lambda argv: completed(3),
        )

    with pytest.raises(ValueError, match="empty output"):
        conflicting_launchd_labels(
            SERVICE_UID,
            own_label=LABEL_CLOCK,
            runner=lambda argv: completed(0, stdout=""),
        )

    with pytest.raises(ValueError, match="unexpected header"):
        conflicting_launchd_labels(
            SERVICE_UID,
            own_label=LABEL_CLOCK,
            runner=lambda argv: completed(0, stdout="wrong\theader\n"),
        )

    def broken(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        raise OSError("launchctl missing")

    with pytest.raises(ValueError, match="launchctl missing"):
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=broken)

    def timed_out(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 5)

    with pytest.raises(ValueError, match="could not list launchd jobs"):
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=timed_out)

    def print_fails(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK))
        return completed(9)

    with pytest.raises(ValueError, match="launchctl exited 9"):
        conflicting_launchd_labels(SERVICE_UID, own_label=LABEL_CLOCK, runner=print_fails)

    # Definite conflicts from launchctl list are returned even when own_label print fails or times out.
    replaced = "org.example.resources"

    def replaces_then_timeout(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK, replaced))
        raise subprocess.TimeoutExpired(argv, 2.0)

    assert conflicting_launchd_labels(
        SERVICE_UID,
        own_label=LABEL_CLOCK,
        replaces=(replaced,),
        runner=replaces_then_timeout,
    ) == (replaced,)

    def replaces_then_nonzero(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if argv == ["/bin/launchctl", "list"]:
            return completed(0, stdout=_launchctl_list_stdout(LABEL_CLOCK, replaced))
        return completed(9)

    assert conflicting_launchd_labels(
        SERVICE_UID,
        own_label=LABEL_CLOCK,
        replaces=(replaced,),
        runner=replaces_then_nonzero,
    ) == (replaced,)


def test_writable_command_warnings_checks_injector_program_and_secret_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "service-home"
    home.mkdir()
    inj = tmp_path / "writable-dir" / "inject"
    inj.parent.mkdir()
    inj.write_text("#!/bin/sh\n", encoding="utf-8")
    inj.chmod(0o755)
    prog = tmp_path / "bin" / "slimemold"
    prog.parent.mkdir()
    prog.write_text("#!/bin/sh\n", encoding="utf-8")
    prog.chmod(0o755)
    secret_job = tmp_path / "secret-tool"
    secret_job.write_text("#!/bin/sh\n", encoding="utf-8")
    secret_job.chmod(0o755)
    plain_job = tmp_path / "plain-tool"
    plain_job.write_text("#!/bin/sh\n", encoding="utf-8")
    plain_job.chmod(0o755)

    cfg = parse_clock_service_config(
        {
            "injector": {"command": [str(inj)]},
            "jobs": {"poll": {"required_secrets": ["GH_TOKEN"]}},
            "timed_jobs": [
                {
                    "name": "secret-extra",
                    "argv": [str(secret_job)],
                    "interval_secs": 60,
                    "timeout_secs": 10,
                    "required_secrets": ["EXTRA_TOKEN"],
                },
                {
                    "name": "plain-extra",
                    "argv": [str(plain_job)],
                    "interval_secs": 60,
                    "timeout_secs": 10,
                },
            ],
        },
        home,
        "d1",
    )

    warnings = writable_command_warnings(cfg, home=home, program=prog)
    assert any("[injector].command" in w and str(inj) in w for w in warnings)
    assert any("program" in w and str(prog) in w for w in warnings)
    assert any("timed_jobs[secret-extra].argv" in w and str(secret_job) in w for w in warnings)
    assert not any("plain-extra" in w for w in warnings)

    # When everything is owned by root and not group/world writable, no warnings are emitted.
    real_stat = os.stat
    home_resolved = home.resolve()

    def protected_stat(path: os.PathLike[str] | str) -> os.stat_result:
        p = Path(path)
        info = real_stat(p)
        if p.resolve(strict=False) == home_resolved:
            return file_info(info, SERVICE_UID, info.st_mode & ~0o022)
        return file_info(info, 0, info.st_mode & ~0o022)

    monkeypatch.setattr(os, "stat", protected_stat)
    assert writable_command_warnings(cfg, home=home, program=prog) == ()

    # When only a parent directory of the injector is writable by the service account, warn on it.
    writable_parent = inj.parent.resolve()

    def parent_writable_stat(path: os.PathLike[str] | str) -> os.stat_result:
        p = Path(path)
        info = real_stat(p)
        if p.resolve(strict=False) in (home_resolved, writable_parent):
            return file_info(info, SERVICE_UID, info.st_mode & ~0o022)
        return file_info(info, 0, info.st_mode & ~0o022)

    monkeypatch.setattr(os, "stat", parent_writable_stat)
    parent_warnings = writable_command_warnings(cfg, home=home, program=prog)
    assert len(parent_warnings) == 1
    assert "parent directory" in parent_warnings[0]
    assert str(inj.parent) in parent_warnings[0]


def test_session_type_defaults_to_background_and_validates_overrides(tmp_path: Path) -> None:
    home = tmp_path / "home"
    default_cfg = parse_clock_service_config({}, home, "d1")
    assert default_cfg.session_type == "Background"
    default_plist = plistlib.loads(
        render_plist(default_cfg, label=LABEL_CLOCK, program=PROGRAM, config_path=CONFIG_PATH)
    )
    assert default_plist["LimitLoadToSessionType"] == "Background"

    aqua_cfg = parse_clock_service_config({"session_type": "Aqua"}, home, "d2")
    assert aqua_cfg.session_type == "Aqua"
    aqua_plist = plistlib.loads(
        render_plist(aqua_cfg, label=LABEL_CLOCK, program=PROGRAM, config_path=CONFIG_PATH)
    )
    assert aqua_plist["LimitLoadToSessionType"] == "Aqua"

    with pytest.raises(ValueError, match="session_type: expected one of"):
        parse_clock_service_config({"session_type": "InvalidSession"}, home, "d3")


def test_extra_timed_job_env_and_default_discarded_output(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = parse_clock_service_config(
        {
            "injector": {
                "command": ["/opt/example/bin/inject"],
                "store": "~/secrets.enc",
                "store_variable": "SECRETS_STORE",
            },
            "timed_jobs": [
                {
                    "name": "usage-refresh",
                    "argv": ["/opt/example/bin/usage-refresh"],
                    "interval_secs": 300,
                    "timeout_secs": 60,
                    "env": {
                        "SSH_CONNECTION": "127.0.0.1 1 127.0.0.1 22",
                        "PATH": "/opt/usage/bin:/usr/bin:/bin",
                        "CACHE_DIR": "~/cache/usage",
                    },
                    "required_secrets": ["USAGE_TOKEN"],
                }
            ],
        },
        home,
        "d1",
    )
    assert len(cfg.extra_jobs) == 1
    job = cfg.extra_jobs[0]
    assert job.log_file is None
    assert dict(job.env) == {
        "SSH_CONNECTION": "127.0.0.1 1 127.0.0.1 22",
        "PATH": "/opt/usage/bin:/usr/bin:/bin",
        "CACHE_DIR": str(home / "cache/usage"),
    }

    bad_cases = (
        {"HOME": str(tmp_path)},
        {"SSH_AUTH_SOCK": str(tmp_path / "agent.sock")},
        {"SLIMEMOLD_EXTRA": "1"},
        {"1BAD": "x"},
        {"GOOD": "nul\0byte"},
        {"GOOD": 123},
    )
    for bad_env in bad_cases:
        with pytest.raises(ValueError):
            parse_clock_service_config(
                {
                    "timed_jobs": [
                        {
                            "name": "bad-env",
                            "argv": ["/usr/bin/true"],
                            "interval_secs": 60,
                            "timeout_secs": 10,
                            "env": bad_env,
                        }
                    ]
                },
                home,
                "d2",
            )

    with pytest.raises(ValueError, match="variables with more than one source"):
        parse_clock_service_config(
            {
                "injector": {"command": ["/opt/example/bin/inject"]},
                "timed_jobs": [
                    {
                        "name": "overlap",
                        "argv": ["/usr/bin/true"],
                        "interval_secs": 60,
                        "timeout_secs": 10,
                        "env": {"USAGE_TOKEN": "fixed"},
                        "required_secrets": ["USAGE_TOKEN"],
                    }
                ],
            },
            home,
            "d3",
        )

    with pytest.raises(ValueError, match="variables with more than one source"):
        parse_clock_service_config(
            {
                "injector": {
                    "command": ["/opt/example/bin/inject"],
                    "store": "~/secrets.enc",
                    "store_variable": "SECRETS_STORE",
                },
                "timed_jobs": [
                    {
                        "name": "store-overlap",
                        "argv": ["/usr/bin/true"],
                        "interval_secs": 60,
                        "timeout_secs": 10,
                        "env": {"SECRETS_STORE": str(tmp_path / "other.enc")},
                        "required_secrets": ["USAGE_TOKEN"],
                    }
                ],
            },
            home,
            "d4",
        )


def test_models_table_defaults_and_secrets(tmp_path: Path) -> None:
    cfg = parse_clock_service_config(
        {
            "injector": {"command": ["/opt/example/bin/inject"]},
            "jobs": {"models": {"optional_secrets": ["EXAMPLE_KEY"]}},
        },
        tmp_path,
        "d",
    )
    secrets = JobSecrets((), ("EXAMPLE_KEY",))
    assert cfg.models == ModelsJob(interval_secs=86400, timeout_secs=120, secrets=secrets)
    assert cfg.job_secrets["models"] == secrets


def _timed_job_named_models() -> dict[str, object]:
    return {
        "name": "models",
        "argv": ["/opt/example/bin/slimemold", "models", "refresh"],
        "interval_secs": 86400,
        "timeout_secs": 120,
    }


def test_timed_job_named_models_stays_valid_without_the_table(tmp_path: Path) -> None:
    cfg = parse_clock_service_config({"timed_jobs": [_timed_job_named_models()]}, tmp_path, "d")
    assert [job.name for job in cfg.extra_jobs] == ["models"]


def test_timed_job_named_models_collides_with_the_table(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="collides with built-in job 'models'"):
        parse_clock_service_config(
            {"jobs": {"models": {}}, "timed_jobs": [_timed_job_named_models()]}, tmp_path, "d"
        )
