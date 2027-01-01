import json
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet

from slimemold.runtime import bounded_run
from slimemold.runtime.events import printable

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024
STDERR_TAIL_BYTES = 8 * 1024
STDERR_DETAIL_CHARS = 200
MINIMAL_ENV_KEYS = ("PATH", "HOME", "LANG")


class TriggerError(ValueError):
    pass


class TriggerTimeoutError(TriggerError):
    pass


def _reject_constant(value: str) -> object:
    raise TriggerError(f"trigger output contains invalid JSON constant: {value}")


def _validate_command(command: Sequence[str]) -> list[str]:
    if (
        isinstance(command, (str, bytes))
        or not command
        or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
        or not command[0].strip()
    ):
        raise TriggerError("trigger command must be a non-empty list of strings")
    return list(command)


def _parse_items(raw: bytes) -> list[dict[str, object]]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TriggerError("trigger output is not valid UTF-8") from exc
    try:
        parsed = json.loads(text, parse_constant=_reject_constant)
    except TriggerError:
        raise
    except (ValueError, RecursionError) as exc:
        raise TriggerError("trigger output is not valid JSON") from exc
    if not isinstance(parsed, list):
        raise TriggerError("trigger output must be a JSON list")
    items: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, entry in enumerate(parsed):
        if not isinstance(entry, dict):
            raise TriggerError(f"trigger item {index} must be a JSON object")
        item_id = entry.get("id")
        if (
            not isinstance(item_id, str)
            or not item_id
            or not item_id.strip()
            or not item_id.isprintable()
            or "\0" in item_id
        ):
            raise TriggerError(f"trigger item {index} has an invalid id")
        if item_id in seen:
            raise TriggerError(f"trigger output contains duplicate id {item_id!r}")
        seen.add(item_id)
        items.append(entry)
    return items


def _format_stderr_detail(
    raw: bytes, *, truncated: bool = False, limit: int = STDERR_DETAIL_CHARS
) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    last_line = printable(lines[-1])
    had_prefix = truncated or len(lines) > 1
    if len(last_line) > limit or (had_prefix and len(last_line) > limit - 1):
        prefix = "…" if had_prefix else ""
        body_limit = limit - len(prefix) - 1
        return f"{prefix}{last_line[:body_limit]}…"
    collapsed = printable(text)
    if len(collapsed) <= limit and not truncated:
        return collapsed
    return f"…{collapsed[-(limit - 1) :]}"


def run_trigger(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> list[dict[str, object]]:
    argv = _validate_command(command)
    if timeout_seconds <= 0:
        raise TriggerError("trigger timeout must be positive")
    if max_output_bytes < 1:
        raise TriggerError("trigger output limit must be positive")
    minimal_env = {key: env[key] for key in MINIMAL_ENV_KEYS if key in env}
    try:
        result = bounded_run.run_bounded(
            argv,
            env=minimal_env,
            timeout_seconds=timeout_seconds,
            max_stdout_bytes=max_output_bytes,
            max_stderr_bytes=STDERR_TAIL_BYTES,
            stderr_tail=True,
        )
    except bounded_run.BoundedUnavailableError as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        raise TriggerError(f"trigger command unavailable: {cause}") from exc
    except bounded_run.BoundedTimeoutError:
        raise TriggerTimeoutError("trigger timeout") from None
    except bounded_run.BoundedOutputLimitError:
        raise TriggerError("trigger output too large") from None
    except bounded_run.BoundedRunError as exc:
        raise TriggerError(str(exc)) from exc
    if result.returncode != 0:
        detail = _format_stderr_detail(result.stderr, truncated=result.stderr_truncated)
        suffix = f": {detail}" if detail else ""
        raise TriggerError(f"trigger exited with status {result.returncode}{suffix}")
    return _parse_items(result.stdout)


def filter_new_items(
    items: Sequence[dict[str, object]], handed_over: AbstractSet[str]
) -> list[dict[str, object]]:
    return [item for item in items if item["id"] not in handed_over]
