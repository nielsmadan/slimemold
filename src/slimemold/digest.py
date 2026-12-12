import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, time
from pathlib import Path

from slimemold.layout import valid_name

LIMIT = 3500
NAMES = 5
LINE = 200
NEXT = 400
SHORTEST_NEXT = 80
DONE_ROOM = 700
OPEN_ROOM = 1000
NEXT_ROOM = 1000
FILES_ROOM = 300
HEADING = re.compile(r" {0,3}(#{1,2}) +(.*?)\s*$")
FENCE = re.compile(r" {0,3}(```|~~~)")
UNREADABLE = "The backlog could not be read, so what was finished and the plan are missing."
OPEN_ITEM = re.compile(r"(\d+)\. \*\*(.+?)\*\*(?: (\([^)]*\)))?")


@dataclass(frozen=True)
class DigestSettings:
    room: str
    at: time
    watch: tuple[Path, ...]
    backlog: Path | None = None
    next: tuple[tuple[str, Path], ...] = ()


@dataclass(frozen=True)
class Backlog:
    done: tuple[str, ...]
    open: tuple[str, ...]


@dataclass(frozen=True)
class Sources:
    files: Mapping[str, Sequence[str]]
    backlog: Backlog | None
    notes: Mapping[str, str | None]


@dataclass(frozen=True)
class Pending:
    date: str
    room: str
    text: str
    seen: Mapping[str, Sequence[str]]


@dataclass(frozen=True)
class Progress:
    sent: str | None
    seen: Mapping[str, Sequence[str]]
    pending: Pending | None = None


def located(value: object) -> bool:
    return isinstance(value, str) and value.startswith(("/", "~/"))


def load_settings(path: Path, home: Path) -> DigestSettings | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = tomllib.loads(text)
    room, at, watch = data.get("room"), data.get("at"), data.get("watch", [])
    backlog, following = data.get("backlog"), data.get("next", {})
    try:
        when = datetime.strptime(at, "%H:%M").time() if isinstance(at, str) else None
    except ValueError:
        when = None
    if (
        data.keys() - {"room", "at", "watch", "backlog", "next"}
        or not isinstance(room, str)
        or not valid_name(room)
        or when is None
        or not isinstance(watch, list)
        or not all(located(d) for d in watch)
        or not (backlog is None or located(backlog))
        or not isinstance(following, dict)
        or not all(valid_name(name) and located(file) for name, file in following.items())
    ):
        raise ValueError(
            f"{path}: expected room, at as HH:MM, watch as a list of directories, "
            "backlog as a file and next as a table of files"
        )

    def place(value: str) -> Path:
        return home / value[2:] if value.startswith("~/") else Path(value)

    return DigestSettings(
        room,
        when,
        tuple(place(d) for d in watch),
        None if backlog is None else place(backlog),
        tuple((name, place(file)) for name, file in following.items()),
    )


def names_by_directory(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(directory, str)
        and isinstance(names, list)
        and all(isinstance(name, str) for name in names)
        for directory, names in value.items()
    )


def pending_from(value: object) -> Pending | None:
    if value is None:
        return None
    texts = ("date", "room", "text")
    if (
        not isinstance(value, dict)
        or not all(isinstance(value.get(key), str) for key in texts)
        or not names_by_directory(value.get("seen"))
    ):
        raise ValueError("invalid pending digest")
    return Pending(value["date"], value["room"], value["text"], value["seen"])


def load_progress(path: Path) -> Progress | None:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
        sent, seen = data["sent"], data["seen"]
        if not (sent is None or isinstance(sent, str)) or not names_by_directory(seen):
            raise ValueError("invalid digest state")
        return Progress(sent, seen, pending_from(data.get("pending")))
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"{path}: unreadable digest state; nothing sent and the file left alone"
        ) from exc


def save_progress(path: Path, progress: Progress) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(progress)) + "\n")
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


def fresh(reported: Sequence[str], names: Sequence[str]) -> list[str]:
    return [name for name in names if name not in set(reported)]


def added(seen: Mapping[str, Sequence[str]], found: Mapping[str, Sequence[str]]) -> list[str]:
    lines = []
    for directory, names in found.items():
        new = fresh(seen.get(directory, names), names)
        if new:
            more = f" and {len(new) - NAMES} more" if len(new) > NAMES else ""
            lines.append(f"New in {Path(directory).name}: {', '.join(new[:NAMES])}{more}")
    return lines


def read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def section(text: str, heading: str) -> list[str] | None:
    body: list[str] | None = None
    fenced = False
    for line in text.splitlines():
        fence = FENCE.match(line) is not None
        fenced = fenced != fence
        found = None if fenced or fence else HEADING.match(line)
        if found and body is not None:
            break
        if found and (found[1], found[2]) == ("##", heading):
            body = []
        elif body is not None and line.strip() and not fence:
            body.append(line.strip())
    return body


def title(entry: str) -> str:
    head, owner, _ = entry.partition("): ")
    return (f"{head})" if owner else entry.rstrip(".")).replace("`", "")


def backlog_of(text: str | None) -> Backlog | None:
    done, remaining = (None if text is None else section(text, name) for name in ("Done", "Open"))
    if done is None or remaining is None:
        return None
    items = [OPEN_ITEM.match(line) for line in remaining]
    return Backlog(
        tuple(title(line[2:]) for line in done if line.startswith("- ")),
        tuple(
            f"{m[1]}. {m[2].rstrip('.,:')}{' ' + m[3] if m[3] else ''}".replace("`", "")
            for m in items
            if m is not None
        ),
    )


def cut(text: str, room: int) -> str:
    return text if len(text) <= room else text[: room - 1] + "…"


def next_steps(notes: str | None, room: int) -> str:
    if notes is None:
        return "the notes could not be read"
    return cut("\n".join(section(notes, "Next") or []), room) or "nothing written yet"


def fit(lines: Sequence[str], room: int) -> tuple[list[str], list[str]]:
    used, kept = 0, 0
    for line in lines:
        used += min(len(line), LINE) + 1
        if used > room:
            break
        kept += 1
    return list(lines[:kept]), list(lines[kept:])


def done_part(titles: Sequence[str]) -> tuple[list[str], list[str]]:
    if not titles:
        return ["Nothing was finished since the last digest."], []
    shown, held = fit(titles, DONE_ROOM)
    more = [f"{len(held)} more follow in the next digest."] if held else []
    lines = (f"- {cut(name, LINE)}" for name in shown)
    return ["Finished since the last digest:", *lines, *more], held


def plan_part(items: Sequence[str]) -> list[str]:
    if not items:
        return ["Nothing is open in the plan."]
    shown, held = fit(items, OPEN_ROOM)
    more = [f"and {len(held)} more open items"] if held else []
    return ["The plan, in order:", *(cut(item, LINE) for item in shown), *more]


def next_part(notes: Mapping[str, str | None]) -> list[str]:
    if not notes:
        return []
    shown = list(notes.items())[: NEXT_ROOM // SHORTEST_NEXT]
    room = min(NEXT, NEXT_ROOM // len(shown))
    more = [f"and {len(notes) - len(shown)} more"] if len(notes) > len(shown) else []
    return ["Next:", *(f"{name}: {next_steps(text, room)}" for name, text in shown), *more]


def files_part(lines: Sequence[str]) -> list[str]:
    shown, held = fit(lines, FILES_ROOM)
    more = [f"and new files in {len(held)} more directories"] if held else []
    return [*(cut(line, LINE) for line in shown), *more]


def compose(parts: Sequence[Sequence[str]], now: datetime) -> str:
    title = [f"Slime Mold, {now:%A %Y-%m-%d}"]
    return "\n\n".join("\n".join(part) for part in (title, *parts) if part)[:LIMIT]


def draft(
    settings: DigestSettings,
    progress: Progress | None,
    sources: Sources,
    now: datetime,
) -> Progress:
    files, backlog = sources.files, sources.backlog
    source = str(settings.backlog)
    seen = {} if progress is None else progress.seen
    found = {**files} if backlog is None else {**files, source: list(backlog.done)}
    kept = {source: seen[source]} if settings.backlog and backlog is None and source in seen else {}
    based = {**{key: seen.get(key, names) for key, names in found.items()}, **kept}
    current = Progress(None if progress is None else progress.sent, based)
    if not due(settings, current, now):
        return current
    finished, held = ([], []) if backlog is None else done_part(fresh(based[source], backlog.done))
    board = [finished, plan_part(backlog.open)] if backlog else [[UNREADABLE]]
    text = compose(
        [
            *(board if settings.backlog else []),
            next_part(sources.notes),
            files_part(added(based, files)),
        ],
        now,
    )
    reported = {
        key: sorted({*names, *found.get(key, [])} - set(held if key == source else []))
        for key, names in based.items()
    }
    return Progress(current.sent, based, Pending(f"{now:%Y-%m-%d}", settings.room, text, reported))
