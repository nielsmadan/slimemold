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
NEXT = 400
OPEN_ITEM = re.compile(r"(\d+)\. \*\*(.+?)\*\*(?: (\([^)]*\)))?")


@dataclass(frozen=True)
class DigestSettings:
    room: str
    at: time
    watch: tuple[Path, ...]
    backlog: Path | None = None
    next: tuple[tuple[str, Path], ...] = ()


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


def known(
    seen: Mapping[str, Sequence[str]], found: Mapping[str, Sequence[str]]
) -> dict[str, list[str]]:
    return {
        directory: sorted({*seen.get(directory, []), *names}) for directory, names in found.items()
    }


def listing(directories: Sequence[Path]) -> dict[str, list[str]]:
    return {
        str(directory): sorted(p.name for p in directory.iterdir() if p.is_file())
        if directory.is_dir()
        else []
        for directory in directories
    }


def due(settings: DigestSettings, progress: Progress, now: datetime) -> bool:
    return now.time() >= settings.at and progress.sent != f"{now:%Y-%m-%d}"


def fresh(seen: Mapping[str, Sequence[str]], source: str, names: Sequence[str]) -> list[str]:
    reported = set(seen.get(source, names))
    return [name for name in names if name not in reported]


def added(seen: Mapping[str, Sequence[str]], found: Mapping[str, Sequence[str]]) -> list[str]:
    lines = []
    for directory, names in found.items():
        new = fresh(seen, directory, names)
        if new:
            more = f" and {len(new) - NAMES} more" if len(new) > NAMES else ""
            lines.append(f"New in {Path(directory).name}: {', '.join(new[:NAMES])}{more}")
    return lines


def text_of(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def section(text: str, heading: str) -> list[str]:
    lines = text.splitlines()
    if f"## {heading}" not in lines:
        return []
    body = lines[lines.index(f"## {heading}") + 1 :]
    end = next((n for n, line in enumerate(body) if line.startswith(("# ", "## "))), len(body))
    return [line.strip() for line in body[:end] if line.strip()]


def finished(backlog: str) -> list[str]:
    return [
        line[2:].split(": ", 1)[0].rstrip(".").replace("`", "")
        for line in section(backlog, "Done")
        if line.startswith("- ")
    ]


def open_items(backlog: str) -> list[str]:
    found = [OPEN_ITEM.match(line) for line in section(backlog, "Open")]
    return [
        f"{m[1]}. {m[2].rstrip('.,:')}{' ' + m[3] if m[3] else ''}".replace("`", "")
        for m in found
        if m is not None
    ]


def next_steps(notes: str) -> str:
    text = "\n".join(section(notes, "Next"))
    return text if len(text) <= NEXT else text[: NEXT - 1] + "…"


def compose(
    done: Sequence[str] | None,
    remaining: Sequence[str],
    following: Mapping[str, str],
    new_files: Sequence[str],
    now: datetime,
) -> str:
    parts = [[f"Slime Mold, {now:%A %Y-%m-%d}"]]
    if done is not None:
        parts.append(
            ["Finished since the last digest:", *(f"- {title}" for title in done)]
            if done
            else ["Nothing was finished since the last digest."]
        )
        parts.append(
            ["The plan, in order:", *remaining] if remaining else ["Nothing is open in the plan."]
        )
    if following:
        parts.append(
            [
                "Next:",
                *(f"{name}: {text or 'nothing written yet'}" for name, text in following.items()),
            ]
        )
    if new_files:
        parts.append(list(new_files))
    return "\n\n".join("\n".join(part) for part in parts)[:LIMIT]
