import argparse
import contextlib
import hashlib
import json
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from slimemold.config import clock_install, clock_service, service_policy
from slimemold.config.clock_service import ClockServiceConfig, JobSecrets
from slimemold.config.launcher_file import Injector, store_environment
from slimemold.runtime import process_group
from slimemold.scheduler.supervisor_state import EXIT_DESCRIPTORS_CLOSED

_MIN_EXTRA_FD = 3
_INTERACTIVE_PASS_VARS = (
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "TMPDIR",
)
_ALLOWED_BASE_ENV_KEYS = frozenset(
    {
        "HOME",
        "PATH",
        "LANG",
        clock_install.ALERT_COMMAND,
        *_INTERACTIVE_PASS_VARS,
    }
)
_BUILTIN_AS_CLOCK_ARGS: Mapping[str, tuple[str, ...]] = {
    "tick": ("tick", "--as-clock", "--apply"),
    "nudge": ("nudge", "--as-clock", "--apply"),
    "poll": ("poll", "--as-clock", "--apply"),
    "resources": ("resources", "sample"),
    "waiting": ("waiting", "collect", "--as-clock"),
    clock_service.MODELS_JOB: ("models", "refresh", "--scheduled"),
}


class MissingSecretsError(ValueError):
    def __init__(self, job: str, missing: tuple[str, ...]) -> None:
        self.job = job
        self.missing = missing
        super().__init__(f"missing required secrets: {', '.join(missing)}")


@dataclass(frozen=True)
class ExecRequest:
    target_argv: tuple[str, ...]
    nice: int = 0
    low_priority_io: bool = False
    config_path: Path | None = None
    digest: str | None = None
    args_digest: str | None = None
    job_name: str | None = None
    as_clock: bool = False
    base_env: Mapping[str, str] | None = None
    prepare: bool = False
    log_fd: int | None = None
    status_fd: int | None = None


def args_digest(target_argv: Sequence[str]) -> str:
    payload = json.dumps(list(target_argv), separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def installed_slimemold() -> Path:
    candidate = Path(sys.prefix).resolve(strict=True) / "bin/slimemold"
    if process_group.executable_identity(candidate) is None:
        raise ValueError(f"installed slimemold binary not found: {candidate}")
    return candidate.resolve(strict=True)


def runtime_python() -> Path:
    candidate = Path(sys.prefix).resolve(strict=True) / "bin/python"
    if candidate.is_file():
        return candidate
    return Path(sys.executable).absolute()


def clean_base_env(
    config: ClockServiceConfig,
    home: Path,
    *,
    as_clock: bool,
    caller_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    base: dict[str, str] = {
        "HOME": str(home),
        "PATH": os.pathsep.join(str(part) for part in config.path),
        "LANG": "en_US.UTF-8",
    }
    if config.alert_command is not None:
        base[clock_install.ALERT_COMMAND] = config.alert_command
    if not as_clock and caller_env is not None:
        for key in _INTERACTIVE_PASS_VARS:
            value = caller_env.get(key)
            if value and Path(value).is_absolute():
                base[key] = value
    return base


def encode_base_env(env: Mapping[str, str]) -> str:
    return json.dumps(dict(env), separators=(",", ":"), sort_keys=True)


def decode_base_env(text: str) -> dict[str, str]:
    try:
        parsed: object = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid --base-env-json") from exc
    match parsed:
        case dict():
            pass
        case _:
            raise ValueError("invalid --base-env-json: expected a JSON object")
    result: dict[str, str] = {}
    for key, value in parsed.items():
        if (
            not isinstance(key, str)
            or not isinstance(value, str)
            or key not in _ALLOWED_BASE_ENV_KEYS
            or "\0" in value
        ):
            raise ValueError(f"invalid --base-env-json entry: {key!r}")
        result[key] = value
    return result


def trampoline_argv(python: Path, request: ExecRequest) -> tuple[str, ...]:
    words: list[str] = [str(python), "-I", "-B", "-m", "slimemold.commands.clock_exec"]
    if request.prepare:
        words.append("--prepare")
    if request.config_path is not None:
        words.extend(("--config", str(request.config_path)))
    if request.digest is not None:
        words.extend(("--digest", request.digest))
    if request.args_digest is not None:
        words.extend(("--args-digest", request.args_digest))
    if request.job_name is not None:
        words.extend(("--job", request.job_name))
    if request.as_clock:
        words.append("--as-clock")
    if request.base_env is not None:
        words.extend(("--base-env-json", encode_base_env(request.base_env)))
    if request.nice > 0:
        words.extend(("--nice", str(request.nice)))
    if request.low_priority_io:
        words.append("--low-priority-io")
    if request.log_fd is not None:
        words.extend(("--log-fd", str(request.log_fd)))
    if request.status_fd is not None:
        words.extend(("--status-fd", str(request.status_fd)))
    words.append("--")
    words.extend(request.target_argv)
    return tuple(words)


def _verify_store(injector: Injector, home: Path, env: Mapping[str, str]) -> None:
    expected = store_environment(injector, home, {})
    if any(env.get(name) != value for name, value in expected.items()):
        raise ValueError(f"{injector.store_variable} does not name the configured store")


def _select_secrets(
    job_name: str,
    secrets: JobSecrets,
    source_env: Mapping[str, str],
) -> dict[str, str]:
    missing = tuple(name for name in secrets.required if not source_env.get(name))
    if missing:
        raise MissingSecretsError(job_name, missing)
    return {
        name: source_env[name]
        for name in (*secrets.required, *secrets.optional)
        if source_env.get(name)
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="slimemold clock exec",
        description="internal narrow-secret and priority trampoline for clock jobs",
    )
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--digest")
    parser.add_argument("--args-digest")
    parser.add_argument("--job")
    parser.add_argument("--as-clock", action="store_true")
    parser.add_argument("--base-env-json")
    parser.add_argument("--nice", type=int, default=0)
    parser.add_argument("--low-priority-io", action="store_true")
    parser.add_argument("--log-fd", type=int)
    parser.add_argument("--status-fd", type=int)
    return parser


def _split_argv(argv: Sequence[str]) -> tuple[list[str], tuple[str, ...]]:
    try:
        separator = argv.index("--")
    except ValueError:
        raise ValueError("expected -- <command> [args...]") from None
    own = list(argv[:separator])
    target = tuple(argv[separator + 1 :])
    if not target or not target[0]:
        raise ValueError("expected a target command after --")
    return own, target


def _resolve_home(
    base_env: Mapping[str, str] | None, *, as_clock: bool, env: Mapping[str, str]
) -> Path:
    if as_clock:
        return service_policy.service_home()
    if base_env is not None and (home_str := base_env.get("HOME")):
        home = Path(home_str)
        if home.is_absolute():
            return home
    return service_policy.account_home(env)


def _write_status(status_fd: int | None, payload: str) -> None:
    if status_fd is None:
        return
    try:
        os.write(status_fd, payload.encode("ascii"))
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            os.close(status_fd)


@dataclass(frozen=True)
class _ExecOptions:
    nice: int = 0
    low_priority_io: bool = False
    log_fd: int | None = None
    status_fd: int | None = None


def _exec_target(
    target_argv: tuple[str, ...],
    final_env: Mapping[str, str],
    options: _ExecOptions,
) -> Never:
    if options.nice > 0 or options.low_priority_io:
        process_group.apply_low_priority(nice=options.nice, low_priority_io=options.low_priority_io)
    if options.log_fd is not None:
        os.dup2(options.log_fd, 1)
        os.dup2(options.log_fd, 2)
        if options.log_fd not in (1, 2):
            os.close(options.log_fd)
    if options.status_fd is not None:
        os.set_inheritable(options.status_fd, False)
        with contextlib.suppress(OSError):
            os.write(options.status_fd, b"OK\n")
    os.execve(target_argv[0], list(target_argv), dict(final_env))  # noqa: S606


def _validate_target_argv(
    loaded: ClockServiceConfig,
    job_name: str,
    target_argv: tuple[str, ...],
    *,
    as_clock: bool,
) -> tuple[str, ...]:
    program = Path(target_argv[0])
    if not program.is_absolute():
        raise ValueError("target command must use an absolute executable path")
    for extra in loaded.extra_jobs:
        if extra.name == job_name:
            if target_argv != extra.argv:
                raise ValueError(f"target command does not match configured timed job {job_name!r}")
            return target_argv
    if not as_clock:
        return target_argv
    expected_args = _BUILTIN_AS_CLOCK_ARGS.get(job_name)
    if expected_args is None:
        raise ValueError(f"unknown clock job: {job_name}")
    installed = installed_slimemold()
    if program.name != "slimemold":
        raise ValueError("target command must invoke the installed slimemold binary")
    try:
        resolved = program.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"target command cannot be resolved: {program}") from exc
    if resolved != installed:
        raise ValueError("target command must invoke the installed slimemold binary")
    if target_argv[1:] != expected_args:
        raise ValueError(f"target arguments do not match --as-clock contract for {job_name!r}")
    return (str(installed), *expected_args)


def _load_verified_config(
    args: argparse.Namespace,
    home: Path,
    target_argv: tuple[str, ...],
    *,
    require_digest: bool,
) -> tuple[ClockServiceConfig, JobSecrets, tuple[str, ...]]:
    if args.config is None or not args.config.is_absolute():
        raise ValueError("--config must name an absolute clock-service.toml path")
    if not args.job:
        raise ValueError("--job is required")
    if require_digest and not args.digest:
        raise ValueError("--digest is required")
    if require_digest and not args.args_digest:
        raise ValueError("--args-digest is required")
    if args.args_digest is not None and args.args_digest != args_digest(target_argv):
        raise ValueError("target arguments changed during injection")
    loaded = clock_service.read_clock_service_config(
        args.config,
        home,
        require_protected=args.as_clock,
    )
    if args.digest is not None and loaded.digest != args.digest:
        raise ValueError("clock service config changed during injection")
    secrets = loaded.job_secrets.get(args.job)
    if secrets is None:
        raise ValueError(f"unknown clock job: {args.job}")
    verified_argv = _validate_target_argv(loaded, args.job, target_argv, as_clock=args.as_clock)
    return loaded, secrets, verified_argv


def _effective_base_env(
    loaded: ClockServiceConfig,
    home: Path,
    decoded_base: dict[str, str] | None,
    *,
    as_clock: bool,
    env: Mapping[str, str],
) -> dict[str, str]:
    if as_clock:
        return clean_base_env(loaded, home, as_clock=True)
    if decoded_base is not None:
        return dict(decoded_base)
    return clean_base_env(loaded, home, as_clock=False, caller_env=env)


def _job_fixed_env(loaded: ClockServiceConfig, job_name: str) -> Mapping[str, str]:
    for extra in loaded.extra_jobs:
        if extra.name == job_name:
            return extra.env
    return {}


def _run_prepare(
    args: argparse.Namespace,
    target_argv: tuple[str, ...],
    decoded_base: dict[str, str] | None,
    env: Mapping[str, str],
) -> Never:
    home = _resolve_home(decoded_base, as_clock=args.as_clock, env=env)
    loaded, secrets, verified_argv = _load_verified_config(
        args, home, target_argv, require_digest=False
    )
    base_env = _effective_base_env(loaded, home, decoded_base, as_clock=args.as_clock, env=env)
    if loaded.injector is not None:
        verified_store = store_environment(loaded.injector, home, env)
        next_request = ExecRequest(
            target_argv=verified_argv,
            nice=args.nice,
            low_priority_io=args.low_priority_io,
            config_path=args.config,
            digest=loaded.digest,
            args_digest=args_digest(verified_argv),
            job_name=args.job,
            as_clock=args.as_clock,
            base_env=None if args.as_clock else base_env,
            prepare=False,
            log_fd=args.log_fd,
            status_fd=args.status_fd,
        )
        next_argv = (*loaded.injector.command, *trampoline_argv(runtime_python(), next_request))
        next_env = {**base_env, **loaded.injector.env, **verified_store}
        os.execve(next_argv[0], list(next_argv), next_env)  # noqa: S606
    selected = _select_secrets(args.job, secrets, {})
    _exec_target(
        verified_argv,
        {**base_env, **_job_fixed_env(loaded, args.job), **selected},
        _ExecOptions(
            nice=args.nice,
            low_priority_io=args.low_priority_io,
            log_fd=args.log_fd,
            status_fd=args.status_fd,
        ),
    )


def _run_finish(
    args: argparse.Namespace,
    target_argv: tuple[str, ...],
    decoded_base: dict[str, str] | None,
    env: Mapping[str, str],
) -> Never:
    home = _resolve_home(decoded_base, as_clock=args.as_clock, env=env)
    loaded, secrets, verified_argv = _load_verified_config(
        args, home, target_argv, require_digest=True
    )
    base_env = _effective_base_env(loaded, home, decoded_base, as_clock=args.as_clock, env=env)
    if loaded.injector is not None:
        _verify_store(loaded.injector, home, env)
        source_env: Mapping[str, str] = env
    else:
        source_env = {}
    selected = _select_secrets(args.job, secrets, source_env)
    _exec_target(
        verified_argv,
        {**base_env, **_job_fixed_env(loaded, args.job), **selected},
        _ExecOptions(
            nice=args.nice,
            low_priority_io=args.low_priority_io,
            log_fd=args.log_fd,
            status_fd=args.status_fd,
        ),
    )


def _validate_extra_fd(value: int | None, flag: str) -> int | None:
    if value is None:
        return None
    if value < _MIN_EXTRA_FD:
        raise ValueError(f"{flag} must be >= {_MIN_EXTRA_FD}")
    return value


def _is_open_pipe(fd: int) -> bool:
    try:
        info = os.fstat(fd)
    except OSError:
        return False
    return stat.S_ISFIFO(info.st_mode)


def _check_inherited_pipes(log_fd: int | None, status_fd: int | None) -> bool:
    return all(_is_open_pipe(fd) for fd in (log_fd, status_fd) if fd is not None)


def _parse_validated_args(raw_argv: Sequence[str]) -> tuple[argparse.Namespace, tuple[str, ...]]:
    own_argv, target_argv = _split_argv(raw_argv)
    args = _build_parser().parse_args(own_argv)
    args.log_fd = _validate_extra_fd(args.log_fd, "--log-fd")
    args.status_fd = _validate_extra_fd(args.status_fd, "--status-fd")
    if args.log_fd is not None and args.status_fd is not None and args.log_fd == args.status_fd:
        raise ValueError("--log-fd and --status-fd must be distinct")
    return args, target_argv


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv
    source_env = os.environ if env is None else env
    status_fd: int | None = None
    try:
        args, target_argv = _parse_validated_args(raw_argv)
        status_fd = args.status_fd
        if not _check_inherited_pipes(args.log_fd, status_fd):
            return EXIT_DESCRIPTORS_CLOSED
        if args.nice < 0:
            raise ValueError("--nice must be >= 0")
        if args.as_clock and args.base_env_json is not None:
            raise ValueError("--base-env-json cannot be used with --as-clock")
        decoded_base = (
            decode_base_env(args.base_env_json) if args.base_env_json is not None else None
        )
        if args.prepare:
            _run_prepare(args, target_argv, decoded_base, source_env)
        if args.job is not None:
            _run_finish(args, target_argv, decoded_base, source_env)
        if (
            args.config is not None
            or args.digest is not None
            or args.args_digest is not None
            or args.as_clock
        ):
            raise ValueError("--config, --digest, --args-digest, and --as-clock require --job")
        target_env = decoded_base if decoded_base is not None else dict(source_env)
        _exec_target(
            target_argv,
            target_env,
            _ExecOptions(
                nice=args.nice,
                low_priority_io=args.low_priority_io,
                log_fd=args.log_fd,
                status_fd=status_fd,
            ),
        )
    except MissingSecretsError as exc:
        if status_fd is not None:
            _write_status(status_fd, f"MISSING:{','.join(exc.missing)}\n")
        else:
            print(f"slimemold clock exec ({exc.job}): {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        if status_fd is not None:
            _write_status(status_fd, "EXEC_ERROR\n")
        else:
            print(f"slimemold clock exec: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
