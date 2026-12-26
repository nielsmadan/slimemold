import json
import re
import stat
from collections.abc import Iterator, Sequence
from pathlib import Path

from slimemold.diagnostics.queries import Document, string
from slimemold.runtime.store import Record

TRACE_BYTES = 8 * 1024 * 1024
POLL_KEY = re.compile(r"slimemold-poll-[0-9a-f]{32}")


def trace_rows(path: Path, needles: set[str]) -> Iterator[Document]:
    terms = [json.dumps(value).encode() for value in needles if value]
    available = False
    for part in (path.with_suffix(".jsonl.1"), path):
        try:
            mode = part.lstat().st_mode
        except FileNotFoundError:
            continue
        available = True
        if not stat.S_ISREG(mode):
            raise ValueError(f"{part.name} is not a regular trace file")
        with part.open("rb") as stream:
            block = stream.read(TRACE_BYTES + 1)
        if len(block) > TRACE_BYTES:
            raise ValueError(f"{part.name} exceeds the retained trace size")
        for line in block.splitlines():
            if any(term in line for term in terms):
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict):
                    yield row
    if not available:
        raise FileNotFoundError(f"No retained trace under {path.parent}")


def message_key(row: Record) -> str | None:
    body = row.entry.body
    phase = string(body, "phase")
    if phase == "launch-requested":
        return string(body, "cause")
    attempt = body.get("attempt")
    if (
        phase in ("ring-accepted", "ring-failed")
        and type(attempt) is int
        and (key := string(body, "key"))
    ):
        return f"{key}:notice:{attempt}"
    if body.get("status") == "sent":
        key = string(body, "key")
        return key if key and POLL_KEY.fullmatch(key) else None
    return None


def callboard_links(directory: Path, ids: set[str]) -> list[str]:
    matched = {
        row["message"]
        for row in trace_rows(directory / "callboard/trace.jsonl", ids)
        if row.get("event") == "sent"
        and isinstance(row.get("message"), str)
        and row["message"] in ids
    }
    if matched != ids:
        raise ValueError("recorded notice missing from the retained trace")
    return sorted(matched)


def keyed_messages(directory: Path, keys: set[str]) -> dict[str, tuple[str, str | None]]:
    found = {}
    for row in trace_rows(directory / "bellhop/trace.jsonl", keys):
        key = string(row, "key")
        if row.get("event") != "message" or key is None or key not in keys:
            continue
        mid = string(row, "id")
        target = row.get("target")
        if not mid or not re.fullmatch(r"bh_[0-9a-f]{12}", mid) or not isinstance(target, dict):
            raise ValueError("invalid keyed Bellhop message")
        sid = target.get("session_id")
        if sid is not None and not isinstance(sid, str):
            raise ValueError("invalid Bellhop session ID")
        found[key] = (mid, sid)
    return found


def join(state_home: Path, data_home: Path, rows: Sequence[Record], report: Document) -> Document:
    ids = {mid for row in rows if (mid := string(row.entry.body, "message"))}
    warnings = list(report["warnings"])
    keys = {key for row in rows if (key := message_key(row))}
    fired = {sid for row in rows if (sid := string(row.entry.body, "session_id"))}
    try:
        if any(
            row.entry.body.get("event") == "nudge"
            and row.entry.body.get("status") == "sent"
            and not string(row.entry.body, "message")
            for row in rows
        ):
            raise ValueError("the sent nudge has no recorded Callboard message ID")
        board = callboard_links(data_home, ids) if ids else []
    except (OSError, ValueError, RecursionError) as exc:
        warnings.append(f"Callboard lookup unavailable: {exc}")
        board = None
    matched: dict[str, tuple[str, str | None]] = {}
    messages: list[str] | None
    try:
        if keys:
            matched = keyed_messages(state_home, keys)
        if matched.keys() != keys:
            raise ValueError("some keyed messages are absent from the retained trace")
        messages = sorted({mid for mid, _ in matched.values()})
    except (OSError, ValueError, RecursionError) as exc:
        warnings.append(f"Bellhop lookup unavailable: {exc}")
        messages = None
    known_sessions = sorted(fired | {sid for _, sid in matched.values() if sid is not None})
    sessions = known_sessions if known_sessions or messages is not None else None
    actions = [
        {**action, "bellhop_message_id": matched[key][0]}
        if (key := message_key(row)) is not None and key in matched
        else action
        for action, row in zip(report["actions"], rows, strict=True)
    ]
    return {
        **report,
        "actions": actions,
        "warnings": warnings,
        "links": {
            "bellhop_session_ids": sessions,
            "bellhop_message_ids": messages,
            "callboard_message_ids": board,
        },
    }
