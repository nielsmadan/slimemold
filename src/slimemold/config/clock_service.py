import hashlib
import os
import plistlib
import re
import stat
import subprocess
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from os import fstat
from pathlib import Path
from types import MappingProxyType

from slimemold.config import clock_install
from slimemold.config.launcher_file import (
    SYSTEM_PATH,
    Injector,
    Table,
    expand_home,
    parse_injector,
    parse_secret_names,
)
from slimemold.runtime.layout import valid_name

SERVICE_CONFIG = Path("/etc/slimemold/clock-service.toml")
USER_CONFIG = ".config/slimemold/clock-service.toml"
MAX_CONFIG_BYTES = 64 * 1024
VALID_LABEL_ENDINGS = clock_install.LABEL_ENDINGS
BUILTIN_JOBS = ("tick", "nudge", "poll", "resources", "waiting")
DEFAULT_LOG_DIR = Path("Library/Logs/slimemold")
DEFAULT_SESSION_TYPE = "Background"
VALID_SESSION_TYPES = ("Aqua", "Background", "LoginWindow", "StandardIO", "System")
DEFAULT_DRAIN_LIMIT_SECS = 300
DEFAULT_TICK_INTERVAL_SECS = 300
DEFAULT_TICK_TIMEOUT_SECS = 1800
DEFAULT_NUDGE_TIMEOUT_SECS = 300
DEFAULT_POLL_INTERVAL_SECS = 300
DEFAULT_POLL_TIMEOUT_SECS = 180
DEFAULT_POLL_WAIT_FOR_TICK_SECS = 300
DEFAULT_RESOURCES_INTERVAL_SECS = 60
DEFAULT_RESOURCES_TIMEOUT_SECS = 45
DEFAULT_RESOURCES_NICE = 5
DEFAULT_RESOURCES_LOW_PRIORITY_IO = True
DEFAULT_WAITING_ENABLED = True
MODELS_JOB = "models"
DEFAULT_MODELS_INTERVAL_SECS = 86400
DEFAULT_MODELS_TIMEOUT_SECS = 120
MIN_NICE = 0
MAX_NICE = 20
PLIST_THROTTLE_INTERVAL = 5
PLIST_EXIT_TIMEOUT_BUFFER_SECS = 30
PLIST_MODE = 0o644
DOMAIN_NOT_FOUND = 112
NOT_FOUND = 113
LAUNCHD_DOMAINS = ("user", "gui")
LAUNCHCTL_TIMEOUT_SECS = 5
_LAUNCHCTL_LIST_COLUMNS = 3

_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_ENV_VAR_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN_EXTRA_ENV = frozenset({"HOME", "SSH_AUTH_SOCK"})
_TOP_KEYS = frozenset(
    {
        "path",
        "alert_command",
        "log_dir",
        "session_type",
        "drain_limit_secs",
        "replaces",
        "injector",
        "jobs",
        "timed_jobs",
    }
)
_TICK_KEYS = frozenset({"interval_secs", "timeout_secs", "required_secrets", "optional_secrets"})
_NUDGE_KEYS = frozenset({"timeout_secs", "required_secrets", "optional_secrets"})
_POLL_KEYS = frozenset(
    {
        "interval_secs",
        "timeout_secs",
        "wait_for_tick_secs",
        "required_secrets",
        "optional_secrets",
    }
)
_RESOURCES_KEYS = frozenset(
    {
        "interval_secs",
        "timeout_secs",
        "nice",
        "low_priority_io",
        "required_secrets",
        "optional_secrets",
    }
)
_WAITING_KEYS = frozenset({"enabled", "required_secrets", "optional_secrets"})
_MODELS_KEYS = frozenset({"interval_secs", "timeout_secs", "required_secrets", "optional_secrets"})
_EXTRA_JOB_KEYS = frozenset(
    {
        "name",
        "argv",
        "interval_secs",
        "timeout_secs",
        "log_file",
        "nice",
        "low_priority_io",
        "when_exists",
        "env",
        "required_secrets",
        "optional_secrets",
    }
)

type LaunchctlRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class JobSecrets:
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExtraTimedJob:
    name: str
    interval_secs: int
    timeout_secs: int
    argv: tuple[str, ...]
    log_file: str | None = None
    nice: int = 0
    low_priority_io: bool = False
    when_exists: Path | None = None
    env: Mapping[str, str] = MappingProxyType({})
    secrets: JobSecrets = JobSecrets()


@dataclass(frozen=True)
class ModelsJob:
    interval_secs: int
    timeout_secs: int
    secrets: JobSecrets


@dataclass(frozen=True)
class ClockServiceConfig:
    digest: str
    path: tuple[Path, ...]
    alert_command: str | None
    log_dir: Path
    injector: Injector | None
    tick_interval_secs: int
    tick_timeout_secs: int
    nudge_timeout_secs: int
    poll_interval_secs: int
    poll_timeout_secs: int
    poll_wait_for_tick_secs: int
    resources_interval_secs: int
    resources_timeout_secs: int
    resources_nice: int
    resources_low_priority_io: bool
    drain_limit_secs: int
    waiting_enabled: bool
    job_secrets: Mapping[str, JobSecrets]
    extra_jobs: tuple[ExtraTimedJob, ...]
    session_type: str = DEFAULT_SESSION_TYPE
    replaces: tuple[str, ...] = ()
    models: ModelsJob | None = None


def default_config_path(home: Path, *, as_clock: bool) -> Path:
    return SERVICE_CONFIG if as_clock else home / USER_CONFIG


def read_clock_service_config(
    path: Path,
    home: Path,
    *,
    uid: int | None = None,
    require_protected: bool = True,
) -> ClockServiceConfig:
    raw = _read_config_bytes(path, uid=uid, require_protected=require_protected)
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError(f"{path}: invalid TOML") from None
    try:
        return parse_clock_service_config(data, home, hashlib.sha256(raw).hexdigest())
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from None


def _read_config_bytes(path: Path, *, uid: int | None, require_protected: bool) -> bytes:
    if not path.name or path.name in {".", ".."}:
        raise ValueError(f"{path}: expected a regular file path")
    effective_uid = os.getuid() if uid is None else uid
    if require_protected:
        owners = clock_install.installation_owners(Path(clock_install.__file__), effective_uid)
        return clock_install.read_installation_file(
            path,
            effective_uid,
            owners,
            limit=MAX_CONFIG_BYTES,
            single_link=True,
        )
    return _read_unprotected_bytes(path, effective_uid)


def _is_owner_protected(info: os.stat_result, owners: set[int]) -> bool:
    return info.st_uid in owners and not info.st_mode & 0o022


def _read_unprotected_bytes(path: Path, uid: int) -> bytes:
    owners = {uid, 0, Path(__file__).stat().st_uid}
    try:
        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise OSError(error.errno, error.strerror, str(path)) from None
    try:
        if not _is_owner_protected(fstat(folder), owners):
            raise ValueError(
                f"{path.parent}: expected a directory owned by this user, root, or the "
                "installation owner, not group- or world-writable"
            )
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        try:
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
    except OSError as error:
        raise OSError(error.errno, error.strerror, str(path)) from None
    finally:
        os.close(folder)
    with stream:
        info = fstat(stream.fileno())
        if not (
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _is_owner_protected(info, owners)
        ):
            raise ValueError(
                f"{path}: expected a regular file with one hard link owned by this user, root, "
                "or the installation owner, not group- or world-writable"
            )
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError(f"{path}: clock service config exceeds size limit")
    return raw


def _parse_alert_command(value: object) -> str:
    text = _text(value, "alert_command")
    path = Path(text)
    if not path.is_absolute() or not path.name or ".." in path.parts:
        raise ValueError("alert_command: expected an absolute executable path without '..'")
    return text


def parse_clock_service_config(data: Table, home: Path, digest: str) -> ClockServiceConfig:
    _known(data, _TOP_KEYS, "clock service config")
    path = _parse_path_list(data)
    alert_command = _parse_alert_command(data["alert_command"]) if "alert_command" in data else None
    log_dir = (
        _home_path(data["log_dir"], "log_dir", home)
        if "log_dir" in data
        else home / DEFAULT_LOG_DIR
    )
    session_type = _parse_session_type(data)
    drain_limit_secs = _optional_int(data, "drain_limit_secs", DEFAULT_DRAIN_LIMIT_SECS)
    replaces = _parse_replaces(data)
    injector = parse_injector(_table(data, "injector"), home) if "injector" in data else None
    jobs = _table(data, "jobs") if "jobs" in data else {}
    _known(jobs, {*BUILTIN_JOBS, MODELS_JOB}, "jobs")
    tick_interval, tick_timeout, tick_secrets = _parse_tick(_table(jobs, "tick"))
    nudge_timeout, nudge_secrets = _parse_nudge(_table(jobs, "nudge"))
    poll_interval, poll_timeout, poll_wait, poll_secrets = _parse_poll(_table(jobs, "poll"))
    res_interval, res_timeout, res_nice, res_low_io, res_secrets = _parse_resources(
        _table(jobs, "resources")
    )
    waiting_enabled, waiting_secrets = _parse_waiting(_table(jobs, "waiting"))
    models = _parse_models(_table(jobs, MODELS_JOB)) if MODELS_JOB in jobs else None
    # Only a present table reserves the name, so an older timed job called "models" stays valid.
    reserved = BUILTIN_JOBS if models is None else (*BUILTIN_JOBS, MODELS_JOB)
    extra_jobs = _parse_extra_jobs(data, home, reserved)
    job_secrets: dict[str, JobSecrets] = {
        "tick": tick_secrets,
        "nudge": nudge_secrets,
        "poll": poll_secrets,
        "resources": res_secrets,
        "waiting": waiting_secrets,
        **({MODELS_JOB: models.secrets} if models is not None else {}),
        **{job.name: job.secrets for job in extra_jobs},
    }
    _check_secret_collisions(job_secrets, injector, extra_jobs)
    return ClockServiceConfig(
        digest=digest,
        path=path,
        alert_command=alert_command,
        log_dir=log_dir,
        injector=injector,
        tick_interval_secs=tick_interval,
        tick_timeout_secs=tick_timeout,
        nudge_timeout_secs=nudge_timeout,
        poll_interval_secs=poll_interval,
        poll_timeout_secs=poll_timeout,
        poll_wait_for_tick_secs=poll_wait,
        resources_interval_secs=res_interval,
        resources_timeout_secs=res_timeout,
        resources_nice=res_nice,
        resources_low_priority_io=res_low_io,
        drain_limit_secs=drain_limit_secs,
        waiting_enabled=waiting_enabled,
        job_secrets=job_secrets,
        extra_jobs=extra_jobs,
        session_type=session_type,
        replaces=replaces,
        models=models,
    )


def _known(table: Table, allowed: set[str] | frozenset[str], where: str) -> None:
    if unknown := table.keys() - allowed:
        raise ValueError(f"unknown keys in {where}: {', '.join(sorted(map(repr, unknown)))}")


def _table(data: Table, key: str) -> dict[str, object]:
    value = data.get(key, {})
    if isinstance(value, dict):
        return value
    raise ValueError(f"{key}: expected a table")


def _text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"{key}: expected a non-empty printable string")
    return value


def _home_path(value: object, key: str, home: Path) -> Path:
    path = expand_home(_text(value, key), home)
    if not path.is_absolute():
        raise ValueError(f"{key}: expected an absolute path or one that starts with ~/")
    return path


def _bounded_int(value: object, key: str, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        if value < minimum or (maximum is not None and value > maximum):
            bound = f"between {minimum} and {maximum}" if maximum is not None else f">= {minimum}"
            raise ValueError(f"{key}: expected an integer {bound}")
        return value
    raise ValueError(f"{key}: expected an integer")


def _optional_int(
    table: Table,
    key: str,
    default: int,
    *,
    bounds: tuple[int, int | None] = (1, None),
    prefix: str = "",
) -> int:
    if key not in table:
        return default
    label = f"{prefix}.{key}" if prefix else key
    return _bounded_int(table[key], label, bounds[0], bounds[1])


def _optional_bool(table: Table, key: str, default: bool, label: str) -> bool:
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool):
        return value
    raise ValueError(f"{label}: expected true or false")


def _job_secrets(table: Table, section: str) -> JobSecrets:
    required, optional = parse_secret_names(table, section)
    return JobSecrets(tuple(dict.fromkeys(required)), tuple(dict.fromkeys(optional)))


def _parse_path_list(data: Table) -> tuple[Path, ...]:
    if "path" not in data:
        return tuple(Path(part) for part in SYSTEM_PATH)
    raw = data["path"]
    if not isinstance(raw, list) or not raw:
        raise ValueError("path: expected a non-empty list of absolute directories")
    directories: list[Path] = []
    for item in raw:
        entry = _text(item, "path")
        if os.pathsep in entry or not Path(entry).is_absolute():
            raise ValueError("path: expected absolute directories without ':'")
        directories.append(Path(entry))
    return tuple(directories)


def _parse_tick(table: Table) -> tuple[int, int, JobSecrets]:
    _known(table, _TICK_KEYS, "jobs.tick")
    interval = _optional_int(table, "interval_secs", DEFAULT_TICK_INTERVAL_SECS, prefix="jobs.tick")
    timeout = _optional_int(table, "timeout_secs", DEFAULT_TICK_TIMEOUT_SECS, prefix="jobs.tick")
    return interval, timeout, _job_secrets(table, "jobs.tick")


def _parse_nudge(table: Table) -> tuple[int, JobSecrets]:
    _known(table, _NUDGE_KEYS, "jobs.nudge")
    timeout = _optional_int(table, "timeout_secs", DEFAULT_NUDGE_TIMEOUT_SECS, prefix="jobs.nudge")
    return timeout, _job_secrets(table, "jobs.nudge")


def _parse_poll(table: Table) -> tuple[int, int, int, JobSecrets]:
    _known(table, _POLL_KEYS, "jobs.poll")
    interval = _optional_int(table, "interval_secs", DEFAULT_POLL_INTERVAL_SECS, prefix="jobs.poll")
    timeout = _optional_int(table, "timeout_secs", DEFAULT_POLL_TIMEOUT_SECS, prefix="jobs.poll")
    wait = _optional_int(
        table,
        "wait_for_tick_secs",
        DEFAULT_POLL_WAIT_FOR_TICK_SECS,
        bounds=(0, None),
        prefix="jobs.poll",
    )
    return interval, timeout, wait, _job_secrets(table, "jobs.poll")


def _parse_resources(table: Table) -> tuple[int, int, int, bool, JobSecrets]:
    _known(table, _RESOURCES_KEYS, "jobs.resources")
    interval = _optional_int(
        table, "interval_secs", DEFAULT_RESOURCES_INTERVAL_SECS, prefix="jobs.resources"
    )
    timeout = _optional_int(
        table, "timeout_secs", DEFAULT_RESOURCES_TIMEOUT_SECS, prefix="jobs.resources"
    )
    nice = _optional_int(
        table,
        "nice",
        DEFAULT_RESOURCES_NICE,
        bounds=(MIN_NICE, MAX_NICE),
        prefix="jobs.resources",
    )
    low_io = _optional_bool(
        table,
        "low_priority_io",
        DEFAULT_RESOURCES_LOW_PRIORITY_IO,
        "jobs.resources.low_priority_io",
    )
    return interval, timeout, nice, low_io, _job_secrets(table, "jobs.resources")


def _parse_waiting(table: Table) -> tuple[bool, JobSecrets]:
    _known(table, _WAITING_KEYS, "jobs.waiting")
    enabled = _optional_bool(table, "enabled", DEFAULT_WAITING_ENABLED, "jobs.waiting.enabled")
    return enabled, _job_secrets(table, "jobs.waiting")


def _parse_models(table: Table) -> ModelsJob:
    _known(table, _MODELS_KEYS, "jobs.models")
    return ModelsJob(
        interval_secs=_optional_int(
            table, "interval_secs", DEFAULT_MODELS_INTERVAL_SECS, prefix="jobs.models"
        ),
        timeout_secs=_optional_int(
            table, "timeout_secs", DEFAULT_MODELS_TIMEOUT_SECS, prefix="jobs.models"
        ),
        secrets=_job_secrets(table, "jobs.models"),
    )


def _parse_extra_jobs(
    data: Table, home: Path, reserved: tuple[str, ...]
) -> tuple[ExtraTimedJob, ...]:
    if "timed_jobs" not in data:
        return ()
    entries = data["timed_jobs"]
    match entries:
        case list():
            pass
        case _:
            raise ValueError("timed_jobs: expected a list of tables")
    seen: set[str] = set()
    jobs: list[ExtraTimedJob] = []
    for index, raw in enumerate(entries):
        section = f"timed_jobs[{index}]"
        match raw:
            case dict():
                job = _parse_one_extra_job(raw, home, section, seen, reserved)
            case _:
                raise ValueError(f"{section}: expected a table")
        seen.add(job.name)
        jobs.append(job)
    return tuple(jobs)


def _parse_one_extra_job(
    table: Table,
    home: Path,
    section: str,
    seen: set[str],
    reserved: tuple[str, ...],
) -> ExtraTimedJob:
    _known(table, _EXTRA_JOB_KEYS, section)
    name = _text(table.get("name"), f"{section}.name")
    if not valid_name(name):
        raise ValueError(f"{section}.name: expected a lowercase fleet name")
    if name in reserved:
        raise ValueError(f"{section}.name: collides with built-in job {name!r}")
    if name in seen:
        raise ValueError(f"{section}.name: duplicate timed job {name!r}")
    argv = _parse_argv(table.get("argv"), f"{section}.argv")
    if "interval_secs" not in table:
        raise ValueError(f"{section}.interval_secs: required")
    if "timeout_secs" not in table:
        raise ValueError(f"{section}.timeout_secs: required")
    interval_secs = _bounded_int(table["interval_secs"], f"{section}.interval_secs", 1)
    timeout_secs = _bounded_int(table["timeout_secs"], f"{section}.timeout_secs", 1)
    log_file = _parse_log_file(table, section)
    nice = _optional_int(table, "nice", 0, bounds=(MIN_NICE, MAX_NICE), prefix=section)
    low_io = _optional_bool(table, "low_priority_io", False, f"{section}.low_priority_io")
    when_exists = (
        _home_path(table["when_exists"], f"{section}.when_exists", home)
        if "when_exists" in table
        else None
    )
    env = _parse_extra_env(table, f"{section}.env", home)
    return ExtraTimedJob(
        name=name,
        interval_secs=interval_secs,
        timeout_secs=timeout_secs,
        argv=argv,
        log_file=log_file,
        nice=nice,
        low_priority_io=low_io,
        when_exists=when_exists,
        env=env,
        secrets=_job_secrets(table, section),
    )


def _parse_session_type(data: Table) -> str:
    if "session_type" not in data:
        return DEFAULT_SESSION_TYPE
    value = _text(data["session_type"], "session_type")
    if value not in VALID_SESSION_TYPES:
        allowed = ", ".join(VALID_SESSION_TYPES)
        raise ValueError(f"session_type: expected one of {allowed}")
    return value


def _parse_replaces(data: Table) -> tuple[str, ...]:
    if "replaces" not in data:
        return ()
    raw = data["replaces"]
    match raw:
        case list():
            pass
        case _:
            raise ValueError("replaces: expected a list of launchd labels")
    labels: list[str] = []
    for item in raw:
        label = _text(item, "replaces")
        if label.startswith(".") or ".." in label or _LABEL_PATTERN.fullmatch(label) is None:
            raise ValueError(f"replaces: invalid launchd label {label!r}")
        if label not in labels:
            labels.append(label)
    return tuple(labels)


def _parse_extra_env(table: Table, key: str, home: Path) -> Mapping[str, str]:
    if "env" not in table:
        return MappingProxyType({})
    raw = _table(table, "env")
    fixed: dict[str, str] = {}
    for name, value in raw.items():
        if _ENV_VAR_PATTERN.fullmatch(name) is None:
            raise ValueError(f"{key}: invalid variable name {name!r}")
        if name in _FORBIDDEN_EXTRA_ENV or name.startswith("SLIMEMOLD_"):
            raise ValueError(f"{key}: {name} is not configurable")
        if not isinstance(value, str) or "\0" in value:
            raise ValueError(f"{key}.{name}: expected a string")
        fixed[name] = (
            str(home / value[2:]) if value.startswith("~/") and os.pathsep not in value else value
        )
    return MappingProxyType(fixed)


def _parse_argv(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{key}: expected a non-empty list of strings")
    words = tuple(_text(item, key) for item in value)
    if not Path(words[0]).is_absolute():
        raise ValueError(f"{key}: expected an absolute program path")
    return words


def _parse_log_file(table: Table, section: str) -> str | None:
    if "log_file" not in table:
        return None
    value = _text(table["log_file"], f"{section}.log_file")
    if "/" in value or "\\" in value or ".." in value or value == "." or Path(value).name != value:
        raise ValueError(f"{section}.log_file: expected a plain filename without '/' or '..'")
    return value


def _check_secret_collisions(
    job_secrets: Mapping[str, JobSecrets],
    injector: Injector | None,
    extra_jobs: tuple[ExtraTimedJob, ...] = (),
) -> None:
    secrets = {
        name for entry in job_secrets.values() for name in (*entry.required, *entry.optional)
    }
    store_vars = {injector.store_variable} if injector and injector.store_variable else set()
    for extra in extra_jobs:
        extra_env = set(extra.env)
        extra_secrets = {*extra.secrets.required, *extra.secrets.optional}
        overlap = extra_env & (extra_secrets | (store_vars if extra_secrets else set()))
        if overlap:
            raise ValueError(f"variables with more than one source: {', '.join(sorted(overlap))}")
    if injector is None:
        if secrets:
            raise ValueError("required_secrets and optional_secrets require an [injector] table")
        return
    injected = set(injector.env)
    repeated = (secrets & (store_vars | injected)) | (injected & store_vars)
    if repeated:
        raise ValueError(f"variables with more than one source: {', '.join(sorted(repeated))}")


def validate_label(label: str) -> str:
    if (
        not isinstance(label, str)
        or not label
        or label.startswith(".")
        or ".." in label
        or _LABEL_PATTERN.fullmatch(label) is None
        or not any(
            label.endswith(f".{ending}") and len(label) > len(ending) + 1
            for ending in VALID_LABEL_ENDINGS
        )
    ):
        endings = ", ".join(f".{ending}" for ending in VALID_LABEL_ENDINGS)
        raise ValueError(f"label: expected an ASCII domain-style label ending with {endings}")
    return label


def _require_absolute_path(path: Path, key: str) -> str:
    text = str(path)
    if not text or not text.isprintable() or not path.is_absolute():
        raise ValueError(f"{key}: expected an absolute path")
    return text


def plist_payload(
    config: ClockServiceConfig,
    *,
    label: str,
    program: Path,
    config_path: Path,
) -> dict[str, object]:
    checked_label = validate_label(label)
    program_text = _require_absolute_path(program, "program")
    if program.name != "slimemold":
        raise ValueError("program: expected an executable named 'slimemold'")
    config_text = _require_absolute_path(config_path, "config_path")
    env: dict[str, str] = {
        "PATH": os.pathsep.join(str(part) for part in config.path),
        "LANG": "en_US.UTF-8",
    }
    if config.alert_command is not None:
        env[clock_install.ALERT_COMMAND] = config.alert_command
    log_path = str(config.log_dir / "supervisor.log")
    return {
        "Label": checked_label,
        "ProgramArguments": [
            program_text,
            "clock",
            "run",
            "--as-clock",
            "--config",
            config_text,
            "--label",
            checked_label,
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": PLIST_THROTTLE_INTERVAL,
        "LimitLoadToSessionType": config.session_type,
        "ProcessType": "Interactive",
        "ExitTimeOut": config.drain_limit_secs + PLIST_EXIT_TIMEOUT_BUFFER_SECS,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
        "EnvironmentVariables": env,
    }


def render_plist(
    config: ClockServiceConfig,
    *,
    label: str,
    program: Path,
    config_path: Path,
) -> bytes:
    return plistlib.dumps(
        plist_payload(config, label=label, program=program, config_path=config_path),
        fmt=plistlib.FMT_XML,
        sort_keys=True,
    )


def _existing_plist(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"refusing to replace symlink: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"refusing to replace non-file: {path}")
    return info


def _matches_plist(path: Path, info: os.stat_result, data: bytes) -> bool:
    def matches(current: os.stat_result) -> bool:
        return (
            os.path.samestat(info, current)
            and stat.S_ISREG(current.st_mode)
            and current.st_uid == os.geteuid()
            and current.st_nlink == 1
            and stat.S_IMODE(current.st_mode) == PLIST_MODE
            and current.st_size == len(data)
            and current.st_ctime_ns == info.st_ctime_ns
            and current.st_mtime_ns == info.st_mtime_ns
        )

    if not matches(info):
        return False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            return (
                matches(fstat(fd)) and os.read(fd, len(data) + 1) == data and matches(path.lstat())
            )
        finally:
            os.close(fd)
    except OSError:
        return False


def write_plist(path: Path, data: bytes) -> None:
    info = _existing_plist(path)
    if info is not None and _matches_plist(path, info, data):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        try:
            stream = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), PLIST_MODE)
        _existing_plist(path)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _run_launchctl(
    argv: Sequence[str], *, timeout_secs: float = LAUNCHCTL_TIMEOUT_SECS
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=timeout_secs,
        check=False,
    )


def _is_loaded_supervised(stdout: str) -> bool:
    lines = stdout.splitlines()
    program: str | None = None
    args: list[str] | None = None
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if program is None and stripped.startswith("program = "):
            program = stripped.removeprefix("program = ").strip()
        elif args is None and stripped == "arguments = {":
            collected: list[str] = []
            index += 1
            while index < len(lines):
                item = lines[index].strip()
                if item == "}":
                    args = collected
                    break
                if item:
                    collected.append(item)
                index += 1
            else:
                return False
        index += 1
    if not args:
        return False
    if program is not None and Path(program).name != "slimemold":
        return False
    return Path(args[0]).name == "slimemold" and args[1:3] == ["clock", "run"]


def _is_writable_by_service(info: os.stat_result, service_uid: int, service_gid: int) -> bool:
    if info.st_mode & 0o002:
        return True
    if info.st_uid == service_uid:
        return True
    return info.st_gid == service_gid and bool(info.st_mode & 0o020)


def _find_service_writable(path: Path, service_uid: int, service_gid: int) -> Path | None:
    seen: set[Path] = set()
    to_check: list[Path] = [path, *path.parents]
    resolved = path.resolve(strict=False)
    to_check.extend([resolved, *resolved.parents])
    for candidate in to_check:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            info = os.stat(candidate)
        except OSError:
            continue
        if _is_writable_by_service(info, service_uid, service_gid):
            return candidate
    return None


def _keyed_command_paths(
    config: ClockServiceConfig, program: Path | None
) -> list[tuple[str, Path]]:
    paths_to_check: list[tuple[str, Path]] = []
    if config.injector is not None:
        paths_to_check.extend(
            ("[injector].command", Path(word))
            for word in config.injector.command
            if Path(word).is_absolute()
        )
    extra_names = {extra.name for extra in config.extra_jobs}
    if program is not None and any(
        secrets.required or secrets.optional
        for name, secrets in config.job_secrets.items()
        if name not in extra_names
    ):
        paths_to_check.append(("program", program))
    for extra in config.extra_jobs:
        if extra.secrets.required or extra.secrets.optional:
            paths_to_check.extend(
                (f"timed_jobs[{extra.name}].argv", Path(word))
                for word in extra.argv
                if Path(word).is_absolute()
            )
    return paths_to_check


def writable_command_warnings(
    config: ClockServiceConfig,
    *,
    home: Path,
    program: Path | None = None,
) -> tuple[str, ...]:
    try:
        home_info = os.stat(home)
        service_uid, service_gid = home_info.st_uid, home_info.st_gid
    except OSError:
        service_uid, service_gid = os.getuid(), os.getgid()

    warnings: list[str] = []
    seen_paths: set[Path] = set()
    for source, path in _keyed_command_paths(config, program):
        if path in seen_paths:
            continue
        seen_paths.add(path)
        writable = _find_service_writable(path, service_uid, service_gid)
        if writable is None:
            continue
        if writable in (path, path.resolve(strict=False)):
            warnings.append(f"{source} path {path} is writable by the service account")
        else:
            warnings.append(
                f"{source} path {path} has parent directory {writable} writable by the service account"
            )
    return tuple(warnings)


def _parse_launchctl_list(stdout: str) -> set[str]:
    lines = stdout.splitlines()
    if not lines:
        raise ValueError("could not list launchd jobs: empty output")
    header = lines[0].split("\t")
    if (
        len(header) < _LAUNCHCTL_LIST_COLUMNS
        or header[0].strip() != "PID"
        or header[2].strip() != "Label"
    ):
        raise ValueError("could not list launchd jobs: unexpected header")
    loaded: set[str] = set()
    for line in lines[1:]:
        parts = line.split("\t")
        if len(parts) >= _LAUNCHCTL_LIST_COLUMNS and parts[2].strip():
            loaded.add(parts[2].strip())
    return loaded


def _is_clock_label(label: str) -> bool:
    return "." in label and label.rsplit(".", 1)[-1] in VALID_LABEL_ENDINGS


@dataclass(frozen=True)
class LaunchdDomainProbe:
    domain: str
    result: subprocess.CompletedProcess[str] | None = None
    error: OSError | subprocess.SubprocessError | None = None


@dataclass(frozen=True)
class LaunchdLookup:
    label: str
    uid: int
    found: tuple[LaunchdDomainProbe, ...]
    errors: tuple[LaunchdDomainProbe, ...]

    @property
    def conflict(self) -> bool:
        return len(self.found) > 1

    def conflict_domains(self) -> str:
        return " and ".join(f"{probe.domain}/{self.uid}" for probe in self.found)

    def error_summary(self) -> str:
        parts: list[str] = []
        for probe in self.errors:
            if probe.error is not None:
                parts.append(f"{probe.domain}/{self.uid}: {probe.error}")
            elif probe.result is not None:
                parts.append(
                    f"{probe.domain}/{self.uid}: launchctl exited {probe.result.returncode}"
                )
        return "; ".join(parts)


def _is_absent_domain(domain: str, uid: int, result: subprocess.CompletedProcess[str]) -> bool:
    return (
        domain == "gui"
        and result.returncode == DOMAIN_NOT_FOUND
        and f"Could not find domain for user gui: {uid}" in (result.stderr or "").splitlines()
    )


def query_launchd_label(
    label: str,
    uid: int,
    *,
    timeout_secs: float = LAUNCHCTL_TIMEOUT_SECS,
    runner: LaunchctlRunner | None = None,
) -> LaunchdLookup:
    execute: LaunchctlRunner = (
        (lambda argv: _run_launchctl(argv, timeout_secs=timeout_secs)) if runner is None else runner
    )
    found: list[LaunchdDomainProbe] = []
    errors: list[LaunchdDomainProbe] = []
    for domain in LAUNCHD_DOMAINS:
        argv = ["/bin/launchctl", "print", f"{domain}/{uid}/{label}"]
        try:
            result = execute(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(LaunchdDomainProbe(domain=domain, error=exc))
            continue
        if result.returncode == 0:
            found.append(LaunchdDomainProbe(domain=domain, result=result))
        elif result.returncode != NOT_FOUND and not _is_absent_domain(domain, uid, result):
            errors.append(LaunchdDomainProbe(domain=domain, result=result))
    return LaunchdLookup(
        label=label,
        uid=uid,
        found=tuple(found),
        errors=tuple(errors),
    )


def conflicting_launchd_labels(
    uid: int,
    *,
    own_label: str | None = None,
    replaces: Sequence[str] = (),
    timeout_secs: float = LAUNCHCTL_TIMEOUT_SECS,
    runner: LaunchctlRunner | None = None,
) -> tuple[str, ...]:
    execute: LaunchctlRunner = (
        (lambda argv: _run_launchctl(argv, timeout_secs=timeout_secs)) if runner is None else runner
    )
    try:
        listed = execute(["/bin/launchctl", "list"])
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"could not list launchd jobs: {exc}") from exc
    if listed.returncode != 0:
        raise ValueError(f"could not list launchd jobs: launchctl exited {listed.returncode}")
    loaded = _parse_launchctl_list(listed.stdout)

    replaces_set = set(replaces)
    active: set[str] = {
        label
        for label in loaded
        if label != own_label and (_is_clock_label(label) or label in replaces_set)
    }

    if own_label is not None:
        lookup = query_launchd_label(own_label, uid, timeout_secs=timeout_secs, runner=execute)
        if lookup.conflict:
            active.add(own_label)
        elif lookup.found:
            result = lookup.found[0].result
            if result is None or not _is_loaded_supervised(result.stdout):
                active.add(own_label)
        if lookup.errors and not active:
            raise ValueError(
                f"could not ask launchd about conflicting job {own_label}: {lookup.error_summary()}"
            )

    return tuple(sorted(active))
