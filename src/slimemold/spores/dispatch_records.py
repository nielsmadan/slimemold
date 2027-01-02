import json
import os
import sqlite3
import stat
from collections.abc import Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path

from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.dispatch import NAME, begin_read, checked_id, table_exists

REQUESTS_DIR = "requests"
ATTEMPTS_DIR = "attempts"
CHECKOUTS_DIR = "checkouts"
BACKFILL_MARKER = ".backfilled"
MAX_RECORD_BYTES = 64 * 1024
IDENTITY_PAIR_LEN = 2
DIR_MODE = 0o700
FILE_MODE = 0o600
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class RequestRecord:
    receipt: str
    project: str
    task: str
    lead: str
    profile: str
    brief: str
    is_job: bool

    def to_payload(self) -> dict[str, object]:
        return {
            "receipt": self.receipt,
            "project": self.project,
            "task": self.task,
            "lead": self.lead,
            "profile": self.profile,
            "brief": self.brief,
            "is_job": self.is_job,
        }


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


def _read_json(directory: Path, folder: str, name: str) -> dict[str, object] | None:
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
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"dispatch record {folder}/{name} is invalid")  # noqa: TRY004
    return parsed


def _write_exclusive(
    directory: Path, folder: str, name: str, payload: dict[str, object] | None
) -> None:
    encoded = (
        b"" if payload is None else (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    )
    fd = _open_dir(directory, folder, create=True)
    if fd is None:
        raise ValueError(f"could not open dispatch record folder {folder}")
    try:
        try:
            file_fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                FILE_MODE,
                dir_fd=fd,
            )
        except FileExistsError:
            if payload is None:
                return
            existing = _read_json(directory, folder, name)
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
        with os.fdopen(file_fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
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
    return f"dispatch {kind} {identifier} has no immutable record; drop it and dispatch again"


def write_request(directory: Path, record: RequestRecord) -> None:
    checked_id(record.receipt, "receipt")
    _write_exclusive(directory, REQUESTS_DIR, f"{record.receipt}.json", record.to_payload())


def write_attempt(directory: Path, attempt: str, receipt: str) -> None:
    checked_id(attempt, "attempt ID")
    checked_id(receipt, "receipt")
    record = AttemptRecord(attempt, receipt)
    _write_exclusive(directory, ATTEMPTS_DIR, f"{attempt}.json", record.to_payload())


def write_checkout(directory: Path, record: CheckoutRecord) -> None:
    checked_id(record.attempt, "attempt ID")
    checked_id(record.receipt, "receipt")
    _write_exclusive(directory, CHECKOUTS_DIR, f"{record.attempt}.json", record.to_payload())


def mark_backfilled(directory: Path) -> None:
    _write_exclusive(directory, REQUESTS_DIR, BACKFILL_MARKER, None)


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


def _collect_backfill(
    db: sqlite3.Connection,
) -> tuple[list[RequestRecord], list[tuple[str, str]], list[CheckoutRecord]]:
    requests: list[RequestRecord] = []
    attempts: list[tuple[str, str]] = []
    checkouts: list[CheckoutRecord] = []
    if table_exists(db, "requests"):
        job_receipts = (
            {row[0] for row in db.execute("SELECT receipt FROM job_run_attempts").fetchall()}
            if table_exists(db, "job_run_attempts")
            else set()
        )
        requests.extend(
            RequestRecord(
                checked_id(receipt, "receipt"),
                str(project),
                str(task),
                str(lead),
                str(profile),
                str(brief),
                receipt in job_receipts,
            )
            for project, task, lead, profile, brief, receipt in db.execute(
                "SELECT project, task, lead, profile, brief, receipt FROM requests"
            )
        )
    if table_exists(db, "attempts"):
        attempts.extend(
            (checked_id(attempt_id, "attempt ID"), checked_id(receipt, "receipt"))
            for attempt_id, receipt in db.execute("SELECT attempt_id, receipt FROM attempts")
        )
    if table_exists(db, "attempt_checkouts") and table_exists(db, "attempts"):
        checkouts.extend(
            CheckoutRecord(
                checked_id(attempt_id, "attempt ID"),
                checked_id(receipt, "receipt"),
                str(root),
                str(repository),
                str(digest),
                (int(root_device), int(root_inode)),
                (int(device), int(inode)),
            )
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
            )
        )
    return requests, attempts, checkouts


def ensure_backfilled(directory: Path) -> None:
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
        write_request(directory, request)
    for attempt_id, receipt in attempts:
        write_attempt(directory, attempt_id, receipt)
    for checkout in checkouts:
        write_checkout(directory, checkout)
    mark_backfilled(directory)


def read_request(directory: Path, receipt: str) -> RequestRecord:
    checked_id(receipt, "receipt")
    data = _read_json(directory, REQUESTS_DIR, f"{receipt}.json")
    if data is None:
        raise ValueError(_missing_message("request", receipt))
    try:
        is_job = data["is_job"]
        if type(is_job) is not bool:
            raise ValueError("invalid is_job")
        return RequestRecord(
            checked_id(data["receipt"], "receipt"),
            str(data["project"]),
            str(data["task"]),
            str(data["lead"]),
            str(data["profile"]),
            str(data["brief"]),
            is_job,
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
    if is_job is not None:
        actual["is_job"] = is_job
        fields = (*fields, "is_job")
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
