import fcntl
import json
import os
import sqlite3
import stat
import time
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.dispatch import NAME, begin_read, checked_id, table_exists

REQUESTS_DIR = "requests"
ATTEMPTS_DIR = "attempts"
CHECKOUTS_DIR = "checkouts"
BACKFILL_MARKER = ".backfilled"
LOCK_FILE = ".lock"
LOCK_TIMEOUT = 10.0
LOCK_POLL_SECONDS = 0.01
MAX_RECORD_BYTES = 64 * 1024
IDENTITY_PAIR_LEN = 2
DIR_MODE = 0o700
FILE_MODE = 0o600
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class JobFields:
    job: str
    run_id: str
    last_result_path: str | None = None
    input_path: str | None = None


@dataclass(frozen=True)
class RequestRecord:
    receipt: str
    project: str
    task: str
    lead: str
    profile: str
    brief: str
    is_job: bool
    job_fields: JobFields | None = None

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "receipt": self.receipt,
            "project": self.project,
            "task": self.task,
            "lead": self.lead,
            "profile": self.profile,
            "brief": self.brief,
            "is_job": self.is_job,
        }
        if self.is_job:
            if self.job_fields is None:
                raise ValueError("job request record requires job fields")
            payload.update(
                {
                    "job": self.job_fields.job,
                    "run_id": self.job_fields.run_id,
                    "last_result_path": self.job_fields.last_result_path,
                    "input_path": self.job_fields.input_path,
                }
            )
        return payload


@dataclass(frozen=True)
class AttemptRecord:
    attempt: str
    receipt: str

    def to_payload(self) -> dict[str, object]:
        return {"attempt": self.attempt, "receipt": self.receipt}


@dataclass(frozen=True)
class CheckoutRecord:
    attempt: str
    receipt: str
    root: str
    repository: str
    launcher_digest: str
    root_identity: tuple[int, int]
    identity: tuple[int, int]

    def to_payload(self) -> dict[str, object]:
        return {
            "attempt": self.attempt,
            "receipt": self.receipt,
            "root": self.root,
            "repository": self.repository,
            "launcher_digest": self.launcher_digest,
            "root_identity": list(self.root_identity),
            "identity": list(self.identity),
        }


def _check_store_directory(info: os.stat_result) -> None:
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("dispatch store directory must be owned and not group or other writable")


def _open_dir(directory: Path, folder: str, *, create: bool) -> int | None:
    if create:
        directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    try:
        # Operators may point clock/ at another disk; record folders stay O_NOFOLLOW below.
        parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return None
    try:
        _check_store_directory(os.fstat(parent))
        if create:
            with suppress(FileExistsError):
                os.mkdir(folder, mode=DIR_MODE, dir_fd=parent)
        try:
            fd = os.open(folder, DIR_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            return None
        try:
            require_private_directory(os.fstat(fd))
        except BaseException:
            os.close(fd)
            raise
        return fd
    finally:
        os.close(parent)


@contextmanager
def _record_lock(
    directory: Path,
    *,
    exclusive: bool,
    create: bool,
    timeout: float = LOCK_TIMEOUT,
) -> Iterator[None]:
    fd = _open_dir(directory, REQUESTS_DIR, create=create)
    if fd is None:
        yield
        return
    flags = (os.O_CREAT | os.O_RDWR) if exclusive else os.O_RDONLY
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                lock_fd = os.open(
                    LOCK_FILE, flags | os.O_NOFOLLOW | os.O_NONBLOCK, FILE_MODE, dir_fd=fd
                )
                break
            except FileNotFoundError:
                if not exclusive:
                    yield
                    return
                if time.monotonic() >= deadline:
                    raise
                time.sleep(LOCK_POLL_SECONDS)
    finally:
        os.close(fd)
    try:
        info = os.fstat(lock_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError("dispatch record lock is not a private regular file")
        mode = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
        while True:
            try:
                fcntl.flock(lock_fd, mode)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out waiting for dispatch record lock") from None
                time.sleep(LOCK_POLL_SECONDS)
        yield
    finally:
        os.close(lock_fd)


def _read_json(
    directory: Path, folder: str, name: str, *, _locked: bool = False
) -> dict[str, object] | None:
    if not _locked:
        with _record_lock(directory, exclusive=False, create=False):
            return _read_json(directory, folder, name, _locked=True)
    fd = _open_dir(directory, folder, create=False)
    if fd is None:
        return None
    try:
        try:
            file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            return None
        with os.fdopen(file_fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise ValueError(f"dispatch record {folder}/{name} is not a private regular file")
            raw = stream.read(MAX_RECORD_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError(f"dispatch record {folder}/{name} exceeds size limit")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"dispatch record {folder}/{name} is invalid") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"dispatch record {folder}/{name} is invalid")  # noqa: TRY004
    return parsed


def _write_exclusive(
    directory: Path,
    folder: str,
    name: str,
    payload: dict[str, object] | None,
    *,
    _locked: bool = False,
) -> None:
    if not _locked:
        with _record_lock(directory, exclusive=True, create=True):
            _write_exclusive(directory, folder, name, payload, _locked=True)
            return
    encoded = (
        b"" if payload is None else (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    )
    fd = _open_dir(directory, folder, create=True)
    if fd is None:
        raise ValueError(f"could not open dispatch record folder {folder}")
    temp_name = f".{name}.{uuid4().hex}.tmp"
    try:
        file_fd = os.open(
            temp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            FILE_MODE,
            dir_fd=fd,
        )
        try:
            with os.fdopen(file_fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(temp_name, name, src_dir_fd=fd, dst_dir_fd=fd)
            else:
                if payload is None:
                    return
                existing = _read_json(directory, folder, name, _locked=True)
                if existing != payload:
                    diffs = sorted(
                        key
                        for key in set(existing or {}) | set(payload)
                        if (existing or {}).get(key) != payload.get(key)
                    )
                    label = "differs" if len(diffs) == 1 else "differ"
                    raise ValueError(
                        f"immutable dispatch record {folder}/{name} already exists: "
                        f"{', '.join(diffs)} {label}"
                    ) from None
                return
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp_name, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def _diff_fields(
    expected: Mapping[str, object], actual: Mapping[str, object], fields: tuple[str, ...]
) -> list[str]:
    return [name for name in fields if expected.get(name) != actual.get(name)]


def _mismatch_message(kind: str, identifier: str, diffs: list[str]) -> str:
    verb = "differs" if len(diffs) == 1 else "differ"
    return f"dispatch record mismatch for {kind} {identifier}: {', '.join(diffs)} {verb}"


def _missing_message(kind: str, identifier: str) -> str:
    return (
        f"dispatch {kind} {identifier} has no immutable record; "
        "if it has an attempt, handle it and ensure no worker is running, "
        "then dispatch under a new task key (for a job, start a new run)"
    )


def job_fields_for_attempt(db: sqlite3.Connection, attempt: str) -> JobFields | None:
    if not table_exists(db, "job_run_attempts"):
        return None
    row = db.execute(
        "SELECT job, run_id, last_result_path, input_path FROM job_run_attempts WHERE attempt_id=?",
        (attempt,),
    ).fetchone()
    if row is None:
        return None
    job, run_id, last_result_path, input_path = row
    return JobFields(job, run_id, last_result_path, input_path)


def write_request(directory: Path, record: RequestRecord, *, _locked: bool = False) -> None:
    checked_id(record.receipt, "receipt")
    _write_exclusive(
        directory, REQUESTS_DIR, f"{record.receipt}.json", record.to_payload(), _locked=_locked
    )


def write_attempt(directory: Path, attempt: str, receipt: str, *, _locked: bool = False) -> None:
    checked_id(attempt, "attempt ID")
    checked_id(receipt, "receipt")
    record = AttemptRecord(attempt, receipt)
    _write_exclusive(
        directory, ATTEMPTS_DIR, f"{attempt}.json", record.to_payload(), _locked=_locked
    )


def write_checkout(directory: Path, record: CheckoutRecord, *, _locked: bool = False) -> None:
    checked_id(record.attempt, "attempt ID")
    checked_id(record.receipt, "receipt")
    _write_exclusive(
        directory, CHECKOUTS_DIR, f"{record.attempt}.json", record.to_payload(), _locked=_locked
    )


def mark_backfilled(directory: Path, *, _locked: bool = False) -> None:
    _write_exclusive(directory, REQUESTS_DIR, BACKFILL_MARKER, None, _locked=_locked)


def _marker_exists(directory: Path) -> bool:
    fd = _open_dir(directory, REQUESTS_DIR, create=False)
    if fd is None:
        return False
    try:
        info = os.stat(BACKFILL_MARKER, dir_fd=fd, follow_symlinks=False)
        return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
    except FileNotFoundError:
        return False
    finally:
        os.close(fd)


def directory_for_connection(db: sqlite3.Connection) -> Path | None:
    row = db.execute("PRAGMA database_list").fetchone()
    if row is None or not isinstance(row[2], str) or not row[2]:
        return None
    return Path(row[2]).parent


def _collect_job_map(db: sqlite3.Connection) -> tuple[dict[str, JobFields], set[str]]:
    job_by_receipt: dict[str, JobFields] = {}
    invalid_job_receipts: set[str] = set()
    if table_exists(db, "job_run_attempts"):
        for receipt, job, run_id, last_result_path, input_path in db.execute(
            "SELECT receipt, job, run_id, last_result_path, input_path FROM job_run_attempts"
        ):
            if (
                isinstance(receipt, str)
                and isinstance(job, str)
                and isinstance(run_id, str)
                and (last_result_path is None or isinstance(last_result_path, str))
                and (input_path is None or isinstance(input_path, str))
            ):
                job_by_receipt[receipt] = JobFields(job, run_id, last_result_path, input_path)
            elif isinstance(receipt, str):
                invalid_job_receipts.add(receipt)
    return job_by_receipt, invalid_job_receipts


def _collect_backfill(  # noqa: PLR0912
    db: sqlite3.Connection,
) -> tuple[list[RequestRecord], list[tuple[str, str]], list[CheckoutRecord]]:
    requests: list[RequestRecord] = []
    attempts: list[tuple[str, str]] = []
    checkouts: list[CheckoutRecord] = []
    if table_exists(db, "requests"):
        job_by_receipt, invalid_job_receipts = _collect_job_map(db)
        for project, task, lead, profile, brief, receipt in db.execute(
            "SELECT project, task, lead, profile, brief, receipt FROM requests"
        ):
            try:
                if receipt in invalid_job_receipts:
                    continue
                if not all(
                    isinstance(value, str) for value in (project, task, lead, profile, brief)
                ):
                    continue
                job_fields = job_by_receipt.get(receipt)
                requests.append(
                    RequestRecord(
                        checked_id(receipt, "receipt"),
                        project,
                        task,
                        lead,
                        profile,
                        brief,
                        job_fields is not None,
                        job_fields,
                    )
                )
            except (TypeError, ValueError):
                continue
    if table_exists(db, "attempts"):
        for attempt_id, receipt in db.execute("SELECT attempt_id, receipt FROM attempts"):
            try:
                attempts.append(
                    (checked_id(attempt_id, "attempt ID"), checked_id(receipt, "receipt"))
                )
            except (TypeError, ValueError):
                continue
    if table_exists(db, "attempt_checkouts") and table_exists(db, "attempts"):
        for (
            attempt_id,
            receipt,
            root,
            repository,
            digest,
            root_device,
            root_inode,
            device,
            inode,
        ) in db.execute(
            "SELECT c.attempt_id, a.receipt, c.root, c.repository, c.launcher_digest, "
            "c.root_device, c.root_inode, c.device, c.inode "
            "FROM attempt_checkouts c JOIN attempts a USING(attempt_id) "
            "WHERE c.state != 'preparing'"
        ):
            try:
                if not all(isinstance(value, str) for value in (root, repository, digest)):
                    continue
                if not all(
                    type(value) is int for value in (root_device, root_inode, device, inode)
                ):
                    continue
                checkouts.append(
                    CheckoutRecord(
                        checked_id(attempt_id, "attempt ID"),
                        checked_id(receipt, "receipt"),
                        root,
                        repository,
                        digest,
                        (root_device, root_inode),
                        (device, inode),
                    )
                )
            except (TypeError, ValueError):
                continue
    return requests, attempts, checkouts


def ensure_backfilled(directory: Path) -> None:
    if _marker_exists(directory):
        return
    if not (directory / NAME).exists(follow_symlinks=False):
        return
    with _record_lock(directory, exclusive=True, create=True):
        if _marker_exists(directory):
            return
        if not (directory / NAME).exists(follow_symlinks=False):
            return
        path = directory / NAME
        os.close(os.open(path, os.O_RDONLY | os.O_NOFOLLOW))
        with closing(
            sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5.0)
        ) as db:
            begin_read(db)
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                return
            if version != 1:
                raise ValueError(f"unsupported dispatch schema {version}")
            requests, attempts, checkouts = _collect_backfill(db)
        for request in requests:
            with suppress(ValueError):
                write_request(directory, request, _locked=True)
        for attempt_id, receipt in attempts:
            with suppress(ValueError):
                write_attempt(directory, attempt_id, receipt, _locked=True)
        for checkout in checkouts:
            with suppress(ValueError):
                write_checkout(directory, checkout, _locked=True)
        mark_backfilled(directory, _locked=True)


def read_request(directory: Path, receipt: str) -> RequestRecord:
    checked_id(receipt, "receipt")
    data = _read_json(directory, REQUESTS_DIR, f"{receipt}.json")
    if data is None:
        raise ValueError(_missing_message("request", receipt))
    try:
        is_job = data["is_job"]
        if type(is_job) is not bool:
            raise ValueError("invalid is_job")
        job_fields: JobFields | None = None
        if is_job:
            job, run_id = data["job"], data["run_id"]
            last_result_path, input_path = data["last_result_path"], data["input_path"]
            if (
                not isinstance(job, str)
                or not isinstance(run_id, str)
                or (last_result_path is not None and not isinstance(last_result_path, str))
                or (input_path is not None and not isinstance(input_path, str))
            ):
                raise ValueError("invalid job fields")
            job_fields = JobFields(job, run_id, last_result_path, input_path)
        return RequestRecord(
            checked_id(data["receipt"], "receipt"),
            str(data["project"]),
            str(data["task"]),
            str(data["lead"]),
            str(data["profile"]),
            str(data["brief"]),
            is_job,
            job_fields,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"dispatch request {receipt} has an invalid immutable record") from exc


def verify_request(  # noqa: PLR0913
    directory: Path,
    receipt: str,
    *,
    project: str,
    task: str,
    lead: str,
    profile: str,
    brief: str,
    is_job: bool | None = None,
    job_fields: JobFields | None = None,
) -> RequestRecord:
    record = read_request(directory, receipt)
    actual: dict[str, object] = {
        "receipt": receipt,
        "project": project,
        "task": task,
        "lead": lead,
        "profile": profile,
        "brief": brief,
    }
    fields: tuple[str, ...] = ("receipt", "project", "task", "lead", "profile", "brief")
    effective_is_job = (job_fields is not None) if is_job is None else is_job
    if is_job is not None or job_fields is not None:
        actual["is_job"] = effective_is_job
        fields = (*fields, "is_job")
    if job_fields is not None and record.is_job and effective_is_job:
        actual.update(
            {
                "job": job_fields.job,
                "run_id": job_fields.run_id,
                "last_result_path": job_fields.last_result_path,
                "input_path": job_fields.input_path,
            }
        )
        fields = (*fields, "job", "run_id", "last_result_path", "input_path")
    diffs = _diff_fields(record.to_payload(), actual, fields)
    if diffs:
        raise ValueError(_mismatch_message("request", receipt, diffs))
    return record


def verify_attempt(directory: Path, attempt: str, receipt: str) -> AttemptRecord:
    checked_id(attempt, "attempt ID")
    checked_id(receipt, "receipt")
    data = _read_json(directory, ATTEMPTS_DIR, f"{attempt}.json")
    if data is None:
        raise ValueError(_missing_message("attempt", attempt))
    expected = {"attempt": attempt, "receipt": receipt}
    diffs = _diff_fields(data, expected, ("attempt", "receipt"))
    if diffs:
        raise ValueError(_mismatch_message("attempt", attempt, diffs))
    return AttemptRecord(attempt, receipt)


def read_checkout(directory: Path, attempt: str) -> CheckoutRecord | None:
    checked_id(attempt, "attempt ID")
    data = _read_json(directory, CHECKOUTS_DIR, f"{attempt}.json")
    if data is None:
        return None
    try:
        root_id = data["root_identity"]
        own_id = data["identity"]
        if (
            not isinstance(root_id, list)
            or len(root_id) != IDENTITY_PAIR_LEN
            or not all(type(v) is int for v in root_id)
            or not isinstance(own_id, list)
            or len(own_id) != IDENTITY_PAIR_LEN
            or not all(type(v) is int for v in own_id)
        ):
            raise ValueError("invalid identity")
        return CheckoutRecord(
            checked_id(data["attempt"], "attempt ID"),
            checked_id(data["receipt"], "receipt"),
            str(data["root"]),
            str(data["repository"]),
            str(data["launcher_digest"]),
            (root_id[0], root_id[1]),
            (own_id[0], own_id[1]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"dispatch checkout {attempt} has an invalid immutable record") from exc


def verify_checkout(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    receipt: str,
    *,
    root: str,
    repository: str,
    launcher_digest: str,
    root_identity: tuple[int, int],
    identity: tuple[int, int],
) -> CheckoutRecord:
    record = read_checkout(directory, attempt)
    if record is None:
        raise ValueError(_missing_message("checkout", attempt))
    actual: dict[str, object] = {
        "attempt": attempt,
        "receipt": receipt,
        "root": root,
        "repository": repository,
        "launcher_digest": launcher_digest,
        "root_identity": list(root_identity),
        "identity": list(identity),
    }
    fields = (
        "attempt",
        "receipt",
        "root",
        "repository",
        "launcher_digest",
        "root_identity",
        "identity",
    )
    diffs = _diff_fields(record.to_payload(), actual, fields)
    if diffs:
        raise ValueError(_mismatch_message("checkout", attempt, diffs))
    return record
