import os
import re
import select
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from slimemold.runtime.files import read_file
from slimemold.spores.attempt_origin import require_private_directory
from slimemold.spores.dispatch import checked_id

_DIRECTORY = "spore-diagnostics"
_ROLES = ("antigravity", "claude", "codex", "codex-server", "codex-ui", "pi")
_OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_INPUT = 16 * 1024
_MAX_LINE = 1024
_OMITTED = "[stderr line exceeded the size limit]"
_REDACTED = "[redacted]"
_RELAY_VALUE_PREFIX = "SLIMEMOLD_DIAGNOSTIC_SECRET_"
_SECRET_NAME = re.compile(
    r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIALS?|AUTHORIZATION|"
    r"COOKIE|KEY|PAT)(?:_|$)",
    re.IGNORECASE,
)
_URL = re.compile(r"['\"<]?[a-zA-Z][a-zA-Z0-9+.-]{0,31}://\S*")
_HEADER = re.compile(
    r"\b((?:proxy-authorization|authorization|cookie|set-cookie)\s*:)\s*.*", re.IGNORECASE
)
_OPAQUE_RUN = re.compile(r"(?<![A-Za-z0-9_+/=.~-])[A-Za-z0-9_+/=.-]{24,}")
_ESCAPE = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|$)"
    r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|$)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*(?:[@-~]|$)"
    r"|\x1b[ -/]*[0-~]"
)
_RAW_C1 = {0xDC00 + code: code for code in range(0x80, 0xA0)}
_NONBLANK = re.compile(rb"\S")


def _secret_values(env: Mapping[str, str], names: Sequence[str]) -> list[str]:
    return [
        value
        for name, value in env.items()
        if value and (name in names or _SECRET_NAME.search(name))
    ]


def _plain(text: str) -> str:
    return "".join(char for char in _ESCAPE.sub("", text).replace("\t", " ") if char.isprintable())


def _secret_pattern(values: Iterable[str]) -> re.Pattern[str] | None:
    fragments = {
        plain.strip()
        for value in values
        for fragment in value.splitlines()
        if (plain := _plain(fragment)).strip()
    }
    if not fragments:
        return None
    return re.compile("|".join(map(re.escape, sorted(fragments, key=len, reverse=True))))


def _redact_opaque(match: re.Match[str]) -> str:
    token = match[0]
    if token.startswith(("/", "~")):
        return token
    if any(ch.isalpha() for ch in token) and any(ch.isdigit() for ch in token):
        return _REDACTED
    return token


def _line(
    raw: bytes | None, secrets: re.Pattern[str] | None, *, redact_opaque: bool = False
) -> str | None:
    if raw is None:
        return _OMITTED
    line = _plain(raw.decode("utf-8", errors="surrogateescape").translate(_RAW_C1))
    line = _URL.sub("[url]", line)
    line = _HEADER.sub(r"\1 [redacted]", line)
    if secrets is not None:
        line = secrets.sub(_REDACTED, line)
    if redact_opaque:
        line = _OPAQUE_RUN.sub(_redact_opaque, line)
    line = line.strip()
    encoded = line.encode("utf-8")
    if len(encoded) > _MAX_LINE:
        return encoded[: _MAX_LINE - 3].decode("utf-8", errors="ignore").rstrip() + "..."
    return line or None


def last_line(
    output: bytes, env: Mapping[str, str], *, secret_names: Sequence[str] = ()
) -> str | None:
    secrets = _secret_pattern(_secret_values(env, secret_names))
    end = len(output)
    while end > 0:
        start = output.rfind(b"\n", 0, end) + 1
        if end - start > _MAX_INPUT:
            if _NONBLANK.search(output, start, end):
                return _OMITTED
        elif line := _line(output[start:end], secrets):
            return line
        end = start - 1
    return None


def redact_lines(
    output: bytes,
    env: Mapping[str, str],
    *,
    secret_names: Sequence[str] = (),
    max_lines: int = 8,
    max_bytes: int = _MAX_LINE,
) -> str | None:
    if max_lines <= 0 or max_bytes <= 0:
        return None
    secrets = _secret_pattern(_secret_values(env, secret_names))
    collected: list[str] = []
    end = len(output)
    while end > 0 and len(collected) < max_lines:
        start = output.rfind(b"\n", 0, end) + 1
        if end - start > _MAX_INPUT:
            if _NONBLANK.search(output, start, end):
                collected.append(_OMITTED)
        elif line := _line(output[start:end], secrets, redact_opaque=True):
            collected.append(line)
        end = start - 1
    if not collected:
        return None
    text = " | ".join(reversed(collected))
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        return encoded[: max_bytes - 3].decode("utf-8", errors="ignore").rstrip() + "..."
    return text


def _lines(stream: BinaryIO) -> Iterator[bytes | None]:
    while raw := stream.readline(_MAX_INPUT + 1):
        if len(raw) <= _MAX_INPUT or raw.endswith(b"\n"):
            yield raw
            continue
        nonblank = bool(raw.strip())
        while remainder := stream.readline(_MAX_INPUT + 1):
            nonblank |= bool(remainder.strip())
            if remainder.endswith(b"\n"):
                break
        if nonblank:
            yield None


def _record_name(attempt: str, role: str) -> str:
    return f"{attempt}.{role}.txt"


def _open_records(directory: Path) -> int:
    parent = os.open(directory, _OPEN_DIRECTORY)
    try:
        with suppress(FileExistsError):
            os.mkdir(_DIRECTORY, mode=0o700, dir_fd=parent)
        records = os.open(_DIRECTORY, _OPEN_DIRECTORY, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        require_private_directory(os.fstat(records))
    except (OSError, ValueError):
        os.close(records)
        raise
    return records


def _save(records: int, name: str, line: str) -> None:
    temp = uuid4().hex
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=records)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(line + "\n")
        os.replace(temp, name, src_dir_fd=records, dst_dir_fd=records)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=records)


def _private_identity(path: Path) -> str:
    try:
        info = path.lstat()
        require_private_directory(info)
    except (OSError, ValueError):
        return ""
    return f"{info.st_dev}:{info.st_ino}"


def _clean_tmux(path: Path, identity: str) -> None:
    if not identity or _private_identity(path) != identity:
        return
    inner = path / f"tmux-{os.getuid()}"
    if _private_identity(inner):
        with suppress(OSError):
            inner.rmdir()
    with suppress(OSError):
        path.rmdir()


def _clean_claude_tmp(path: Path, identity: str) -> None:
    if not identity or not shutil.rmtree.avoids_symlink_attacks:
        return
    if _private_identity(path) != identity:
        return
    with suppress(OSError):
        shutil.rmtree(path)


def capture(  # noqa: PLR0913
    directory: Path,
    attempt: str,
    role: str,
    env: Mapping[str, str],
    tmux_dir: Path,
    *,
    secret_names: Sequence[str] = (),
    claude_tmp: Path | None = None,
) -> subprocess.Popen[bytes]:
    checked_id(attempt, "sandbox diagnostic attempt ID")
    if role not in _ROLES:
        raise ValueError("invalid sandbox diagnostic role")
    tmux_dir = tmux_dir.absolute()
    claude_dir = claude_tmp.absolute() if claude_tmp is not None else None
    records = None
    with suppress(OSError, ValueError):
        records = _open_records(directory)
    terminal = None
    with suppress(OSError):
        terminal = os.dup(2)
    pass_fds = tuple(fd for fd in (records, terminal) if fd is not None)
    try:
        return subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "slimemold.spores.spore_diagnostics",
                str(records) if records is not None else "",
                attempt,
                role,
                str(tmux_dir),
                _private_identity(tmux_dir),
                str(os.getpid()),
                str(terminal) if terminal is not None else "",
                str(claude_dir) if claude_dir is not None else "",
                _private_identity(claude_dir) if claude_dir is not None else "",
            ],
            env={
                f"{_RELAY_VALUE_PREFIX}{index}": value
                for index, value in enumerate(_secret_values(env, secret_names))
            },
            cwd="/",
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=pass_fds,
            start_new_session=True,
        )
    finally:
        if records is not None:
            os.close(records)
        if terminal is not None:
            os.close(terminal)


def _read_record(path: Path) -> tuple[int, str] | None:
    try:
        info = path.lstat()
        raw = read_file(path, _MAX_LINE + 1, private=True)
        if raw and (line := last_line(raw, os.environ)):
            return info.st_mtime_ns, line
    except (OSError, ValueError):
        return None
    return None


def diagnostic(directory: Path, attempt: str) -> str | None:
    records = directory / _DIRECTORY
    try:
        checked_id(attempt, "sandbox diagnostic attempt ID")
        require_private_directory(records.lstat())
    except (OSError, ValueError):
        return None
    newest = max(
        (
            record
            for role in _ROLES
            if (record := _read_record(records / _record_name(attempt, role))) is not None
        ),
        default=None,
    )
    return newest[1] if newest is not None else None


def _relay(args: Sequence[str]) -> None:
    records, attempt, role, tmux, identity, parent, terminal, *extra = args
    claude_tmp, claude_id = extra if len(extra) == 2 else ("", "")  # noqa: PLR2004
    parent_pid = int(parent)
    terminal_fd = int(terminal) if terminal else None
    checked_id(attempt, "sandbox diagnostic attempt ID")
    if role not in _ROLES:
        raise ValueError("invalid sandbox diagnostic role")
    pattern = _secret_pattern(
        value for key, value in os.environ.items() if key.startswith(_RELAY_VALUE_PREFIX)
    )
    final = None
    try:
        for raw in _lines(sys.stdin.buffer):
            if line := _line(raw, pattern):
                final = line
                if terminal_fd is not None:
                    with suppress(OSError):
                        if select.select([], [terminal_fd], [], 0)[1]:
                            os.write(terminal_fd, (line + "\n").encode("utf-8"))
        if records and final is not None:
            with suppress(OSError, ValueError):
                _save(int(records), _record_name(attempt, role), final)
    finally:
        if terminal_fd is not None:
            with suppress(OSError):
                os.close(terminal_fd)
        while os.getppid() == parent_pid:
            time.sleep(0.25)
        _clean_tmux(Path(tmux), identity)
        if claude_tmp:
            _clean_claude_tmp(Path(claude_tmp), claude_id)


if __name__ == "__main__":
    with suppress(OSError, ValueError):
        _relay(sys.argv[1:])
