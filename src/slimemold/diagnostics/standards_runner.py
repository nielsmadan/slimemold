import contextlib
import json
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

SCHEMA_VERSION = 1
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
READ_CHUNK = 65536
KILL_GRACE_SECONDS = 2.0
MAX_ID_LEN = 128
MAX_SHORT_LEN = 256
MAX_TEXT_LEN = 1024
MAX_STANDARDS = 500
MAX_PROJECTS = 1000
MAX_PROBLEMS = 500

TOP_KEYS = frozenset({"schema_version", "standards", "projects", "problems"})
STANDARD_KEYS = frozenset({"id", "title", "kinds", "description", "judged"})
PROJECT_REQUIRED_KEYS = frozenset({"name", "repo", "owner", "kinds", "results"})
PROJECT_ALLOWED_KEYS = PROJECT_REQUIRED_KEYS | {"exceptions"}
RESULT_ALLOWED_KEYS = frozenset({"follows", "detail"})


class RunnerError(ValueError):
    pass


class CommandNotFoundError(RunnerError):
    pass


class CommandTimeoutError(RunnerError):
    pass


class CommandOutputLimitError(RunnerError):
    pass


class CommandFailedError(RunnerError):
    pass


class CommandOutputError(RunnerError):
    pass


@dataclass(frozen=True)
class StandardDef:
    id: str
    title: str
    kinds: tuple[str, ...]
    description: str
    judged: bool


@dataclass(frozen=True)
class RawCheckResult:
    follows: bool
    detail: str | None


@dataclass(frozen=True)
class ProjectCheckOutput:
    name: str
    repo: str
    owner: str
    kinds: tuple[str, ...]
    results: Mapping[str, RawCheckResult]
    exceptions: Mapping[str, str]


@dataclass(frozen=True)
class CheckOutput:
    standards: tuple[StandardDef, ...]
    projects: tuple[ProjectCheckOutput, ...]
    problems: tuple[str, ...]


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def require_printable(
    value: object,
    label: str,
    *,
    max_len: int,
    allow_empty: bool = False,
    exact_strip: bool = False,
) -> str:
    if not isinstance(value, str):
        raise CommandOutputError(f"{label} must be a string")
    if len(value) > max_len:
        raise CommandOutputError(f"{label} exceeds {max_len} characters")
    if not all(ch.isprintable() for ch in value):
        raise CommandOutputError(f"{label} must contain only printable characters")
    if not allow_empty and not value.strip():
        raise CommandOutputError(f"{label} must not be empty")
    if exact_strip and value != value.strip():
        raise CommandOutputError(f"{label} must not have leading or trailing whitespace")
    return value


def _parse_kinds(raw: object, label: str, *, require_non_empty: bool) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise CommandOutputError(f"{label} must be a list of strings")
    if require_non_empty and not raw:
        raise CommandOutputError(f"{label} must not be empty")
    seen: set[str] = set()
    kinds: list[str] = []
    for item in raw:
        kind = require_printable(item, label, max_len=MAX_ID_LEN, exact_strip=True)
        if kind in seen:
            raise CommandOutputError(f"{label} contains duplicate kind {kind!r}")
        seen.add(kind)
        kinds.append(kind)
    return tuple(kinds)


def _parse_standard(raw: object) -> StandardDef:
    if not isinstance(raw, dict) or raw.keys() != STANDARD_KEYS:
        raise CommandOutputError("each standard must have id, title, kinds, description, judged")
    std_id = require_printable(raw["id"], "standard.id", max_len=MAX_ID_LEN, exact_strip=True)
    title = require_printable(raw["title"], f"standard {std_id!r} title", max_len=MAX_SHORT_LEN)
    kinds = _parse_kinds(raw["kinds"], f"standard {std_id!r} kinds", require_non_empty=True)
    description = require_printable(
        raw["description"],
        f"standard {std_id!r} description",
        max_len=MAX_TEXT_LEN,
        allow_empty=True,
    )
    judged = raw["judged"]
    if type(judged) is not bool:
        raise CommandOutputError(f"standard {std_id!r} judged must be a boolean")
    return StandardDef(std_id, title, kinds, description, judged)


def _parse_results(
    raw: object, project_name: str, standards: Mapping[str, StandardDef]
) -> dict[str, RawCheckResult]:
    if not isinstance(raw, dict):
        raise CommandOutputError(f"project {project_name!r} results must be an object")
    parsed: dict[str, RawCheckResult] = {}
    for std_id, entry in raw.items():
        if not isinstance(std_id, str) or std_id not in standards:
            raise CommandOutputError(
                f"project {project_name!r} references unknown standard {std_id!r}"
            )
        if standards[std_id].judged:
            raise CommandOutputError(
                f"project {project_name!r} includes command result for judged standard {std_id!r}"
            )
        if (
            not isinstance(entry, dict)
            or "follows" not in entry
            or entry.keys() - RESULT_ALLOWED_KEYS
        ):
            raise CommandOutputError(
                f"project {project_name!r} result for {std_id!r} must have follows and optional detail"
            )
        follows = entry["follows"]
        if type(follows) is not bool:
            raise CommandOutputError(
                f"project {project_name!r} result for {std_id!r} follows must be a boolean"
            )
        raw_detail = entry.get("detail")
        if raw_detail is None:
            detail: str | None = None
        else:
            text = require_printable(
                raw_detail,
                f"project {project_name!r} result {std_id!r} detail",
                max_len=MAX_TEXT_LEN,
                allow_empty=True,
            )
            detail = text if text.strip() else None
        parsed[std_id] = RawCheckResult(follows=follows, detail=None if follows else detail)
    return parsed


def _parse_exceptions(
    raw: object, project_name: str, standards: Mapping[str, StandardDef]
) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise CommandOutputError(f"project {project_name!r} exceptions must be an object")
    parsed: dict[str, str] = {}
    for std_id, reason in raw.items():
        if not isinstance(std_id, str) or std_id not in standards:
            raise CommandOutputError(
                f"project {project_name!r} exception references unknown standard {std_id!r}"
            )
        parsed[std_id] = require_printable(
            reason, f"project {project_name!r} exception {std_id!r}", max_len=MAX_TEXT_LEN
        )
    return parsed


def _parse_project(raw: object, standards: Mapping[str, StandardDef]) -> ProjectCheckOutput:
    if not isinstance(raw, dict) or not PROJECT_REQUIRED_KEYS <= raw.keys() <= PROJECT_ALLOWED_KEYS:
        raise CommandOutputError(
            "each project must have name, repo, owner, kinds, results and optional exceptions"
        )
    name = require_printable(raw["name"], "project.name", max_len=MAX_ID_LEN, exact_strip=True)
    repo = require_printable(raw["repo"], f"project {name!r} repo", max_len=MAX_SHORT_LEN)
    owner = require_printable(raw["owner"], f"project {name!r} owner", max_len=MAX_SHORT_LEN)
    kinds = _parse_kinds(raw["kinds"], f"project {name!r} kinds", require_non_empty=False)
    if "all" not in kinds:
        kinds = ("all", *kinds)
    results = _parse_results(raw["results"], name, standards)
    exceptions = _parse_exceptions(raw.get("exceptions", {}), name, standards)
    return ProjectCheckOutput(name, repo, owner, kinds, results, exceptions)


def parse_output(raw: bytes) -> CheckOutput:
    if not raw.strip():
        raise CommandOutputError("check command produced empty output")
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise CommandOutputError(f"check command did not print valid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.keys() != TOP_KEYS:
        raise CommandOutputError(
            "check command output must be an object with schema_version, standards, projects, problems"
        )
    version = data["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise CommandOutputError(f"unsupported schema_version: {version!r}")

    raw_standards = data["standards"]
    if not isinstance(raw_standards, list) or len(raw_standards) > MAX_STANDARDS:
        raise CommandOutputError("standards must be a bounded list")
    standards: list[StandardDef] = []
    standards_by_id: dict[str, StandardDef] = {}
    for entry in raw_standards:
        std = _parse_standard(entry)
        if std.id in standards_by_id:
            raise CommandOutputError(f"duplicate standard id {std.id!r}")
        standards_by_id[std.id] = std
        standards.append(std)

    raw_projects = data["projects"]
    if not isinstance(raw_projects, list) or len(raw_projects) > MAX_PROJECTS:
        raise CommandOutputError("projects must be a bounded list")
    projects: list[ProjectCheckOutput] = []
    seen_projects: set[str] = set()
    for entry in raw_projects:
        project = _parse_project(entry, standards_by_id)
        if project.name in seen_projects:
            raise CommandOutputError(f"duplicate project name {project.name!r}")
        seen_projects.add(project.name)
        projects.append(project)

    raw_problems = data["problems"]
    if not isinstance(raw_problems, list) or len(raw_problems) > MAX_PROBLEMS:
        raise CommandOutputError("problems must be a bounded list")
    problems = tuple(
        require_printable(item, "problem", max_len=MAX_TEXT_LEN) for item in raw_problems
    )
    return CheckOutput(tuple(standards), tuple(projects), problems)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    pgid = proc.pid
    with contextlib.suppress(OSError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    if proc.poll() is None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=KILL_GRACE_SECONDS)
    while _group_alive(pgid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if _group_alive(pgid) or proc.poll() is None:
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=KILL_GRACE_SECONDS)


@dataclass(frozen=True)
class _ReadBounds:
    max_bytes: int
    deadline: float
    clock: Callable[[], float]


def _read_available(
    fd: int,
    proc: subprocess.Popen[bytes],
    chunks: list[bytes],
    total: int,
    bounds: _ReadBounds,
) -> tuple[int, bool]:
    while True:
        if bounds.clock() >= bounds.deadline:
            _stop_process(proc)
            raise CommandTimeoutError("check command timed out")
        try:
            chunk = os.read(fd, READ_CHUNK)
        except BlockingIOError:
            return total, False
        if not chunk:
            return total, True
        total += len(chunk)
        if total > bounds.max_bytes:
            _stop_process(proc)
            raise CommandOutputLimitError("check command output exceeded size limit")
        chunks.append(chunk)


def _wait_exit(proc: subprocess.Popen[bytes], deadline: float, clock: Callable[[], float]) -> int:
    remaining = deadline - clock()
    if remaining <= 0 and proc.poll() is None:
        _stop_process(proc)
        raise CommandTimeoutError("check command timed out")
    try:
        return proc.wait(timeout=max(0.0, remaining))
    except subprocess.TimeoutExpired:
        _stop_process(proc)
        raise CommandTimeoutError("check command timed out") from None


def _read_bounded(
    proc: subprocess.Popen[bytes],
    max_bytes: int,
    timeout_seconds: float,
    clock: Callable[[], float],
) -> tuple[int, bytes]:
    if proc.stdout is None:
        raise CommandFailedError("check command stdout unavailable")
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    deadline = clock() + timeout_seconds
    bounds = _ReadBounds(max_bytes, deadline, clock)
    chunks: list[bytes] = []
    total = 0
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                _stop_process(proc)
                raise CommandTimeoutError("check command timed out")
            events = selector.select(timeout=min(remaining, 0.25))
            if not events:
                if proc.poll() is not None:
                    _read_available(fd, proc, chunks, total, bounds)
                    break
                continue
            total, eof = _read_available(fd, proc, chunks, total, bounds)
            if eof:
                break
    return _wait_exit(proc, deadline, clock), b"".join(chunks)


def run_check(
    command: Sequence[str],
    *,
    timeout_seconds: float,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    env: Mapping[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> CheckOutput:
    try:
        proc = subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(env) if env is not None else None,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise CommandNotFoundError(f"check command not found: {command[0]}") from exc
    except OSError as exc:
        raise CommandFailedError(f"check command failed to start: {exc}") from exc
    try:
        returncode, stdout = _read_bounded(proc, max_output_bytes, timeout_seconds, clock)
    except OSError as exc:
        _stop_process(proc)
        raise CommandFailedError(f"check command I/O failed: {exc}") from exc
    except BaseException:
        _stop_process(proc)
        raise
    finally:
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
    if returncode != 0:
        raise CommandFailedError(f"check command exited with status {returncode}")
    return parse_output(stdout)
