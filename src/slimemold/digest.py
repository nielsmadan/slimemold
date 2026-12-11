import json
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path

from slimemold.layout import valid_name
from slimemold.store import Page

LIMIT = 3500
NAMES = 5
DAY = 24 * 60 * 60


@dataclass(frozen=True)
class DigestSettings:
    room: str
    at: time
    watch: tuple[Path, ...]


@dataclass(frozen=True)
class Progress:
    sent: str | None
    seen: Mapping[str, Sequence[str]]


def load_settings(path: Path, home: Path) -> DigestSettings | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = tomllib.loads(text)
    room, at, watch = data.get("room"), data.get("at"), data.get("watch", [])
    try:
        when = datetime.strptime(at, "%H:%M").time() if isinstance(at, str) else None
    except ValueError:
        when = None
    if (
        data.keys() - {"room", "at", "watch"}
        or not isinstance(room, str)
        or not valid_name(room)
        or when is None
        or not isinstance(watch, list)
        or not all(isinstance(d, str) and (d.startswith(("/", "~/"))) for d in watch)
    ):
        raise ValueError(f"{path}: expected room, at as HH:MM and watch, a list of directories")
    return DigestSettings(
        room, when, tuple(home / d[2:] if d.startswith("~/") else Path(d) for d in watch)
    )


def load_progress(path: Path) -> Progress | None:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
        sent, seen = data["sent"], data["seen"]
    except (ValueError, KeyError, TypeError):
        sent, seen = 0, {}
    readable = (
        (sent is None or isinstance(sent, str))
        and isinstance(seen, dict)
        and all(
            isinstance(names, list) and all(isinstance(n, str) for n in names)
            for names in seen.values()
        )
    )
    if not readable:
        raise ValueError(f"{path}: unreadable digest state; nothing sent and the file left alone")
    return Progress(sent, seen)


def save_progress(path: Path, progress: Progress) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"sent": progress.sent, "seen": progress.seen}) + "\n")
    temporary.replace(path)


def listing(directories: Sequence[Path]) -> dict[str, list[str]]:
    return {
        str(directory): sorted(p.name for p in directory.iterdir() if p.is_file())
        if directory.is_dir()
        else []
        for directory in directories
    }


def due(settings: DigestSettings, progress: Progress, now: datetime) -> bool:
    return now.time() >= settings.at and progress.sent != f"{now:%Y-%m-%d}"


def added(seen: Mapping[str, Sequence[str]], found: Mapping[str, Sequence[str]]) -> list[str]:
    lines = []
    for directory, names in found.items():
        new = [name for name in names if name not in set(seen.get(directory, names))]
        if new:
            more = f" and {len(new) - NAMES} more" if len(new) > NAMES else ""
            lines.append(f"New in {Path(directory).name}: {', '.join(new[:NAMES])}{more}")
    return lines


def counted(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{count} {name}" for name, count in sorted(counts.items())) or "none"


def history_lines(page: Page) -> list[str]:
    bodies = [r.entry.body for r in page.records]
    starts = {
        r.entry.run_id: r.entry.body
        for r in page.records
        if r.entry.kind == "run-start" and r.entry.body.get("service") is True
    }
    failed = Counter(
        str(starts[r.entry.run_id]["job"])
        for r in page.records
        if r.entry.kind == "run-finish" and r.entry.run_id in starts and r.entry.body["exit"] != 0
    )
    runs = Counter(str(body["job"]) for body in starts.values())
    slots = {
        str(b["key"]): str(b.get("status"))
        for b in bodies
        if b.get("event") == "slot" and "key" in b
    }
    unfinished = sorted(key for key, status in slots.items() if status != "fired")
    nudged = Counter(
        str(b.get("target")) for b in bodies if b.get("event") == "nudge" and "message" in b
    )
    holds = sum(b.get("status") == "paused" for b in bodies)
    versions = sorted({str(body["version"]) for body in starts.values()})
    lines = [
        f"Clock runs: {counted(runs)}; failed: {counted(failed)}",
        f"Restarts: {counted(Counter(slots.values()))}"
        + (f" (not fired: {', '.join(unfinished[:NAMES])})" if unfinished else ""),
        f"Nudges sent: {counted(nudged)}",
        f"Builds that ran: {', '.join(versions) or 'none'}",
    ]
    if holds:
        lines.append(f"Pause holds: {holds}")
    if page.problems:
        lines.append(f"Unreadable history rows: {len(page.problems)}")
    return lines


def compose(page: Page, new_files: Sequence[str], now: datetime) -> str:
    title = f"Slime Mold, the 24 hours to {now:%Y-%m-%d %H:%M}"
    return "\n".join([title, *history_lines(page), *new_files])[:LIMIT]
