import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, time
from pathlib import Path

from slimemold import reviewed_merges, stale_pulls, task_list
from slimemold.alerts import counted
from slimemold.digest_stalled import Overdue
from slimemold.dm_recovery import DIGEST_SEEN
from slimemold.layout import required_string, valid_name
from slimemold.updates import Entry, Leftover

RATE_LIMIT_SESSIONS = 50
RATE_LIMIT_ROOM = 250
MESSAGE_LIMIT = 3500
RECOVERY_ROOM = 250
NAMES = 5
LINE = 200
DIRECTORY = 40
NEXT = 400
SHORTEST_NEXT = 95
MORE = 50
DONE_ROOM = 700
OPEN_ROOM = 1000
NEXT_ROOM = 1200
FILES_ROOM = 300
UPDATES_ROOM = 250
MERGES_ROOM = 450
STALE_ROOM = 300
STANDING_SHARE = 165
PROGRESS_HEADING = "Open without progress:"
UPDATES_OLD = 26 * 3600
UPDATES_SHOWN = 2
UPDATE_LINE = 80
MORE_OPEN = "more are open than were read"
UPDATE_NAME = 20
WHY = {
    "maintainer path": "your path",
    "major": "major version",
    "no auto-merge": "not auto-merged",
    "no checks": "no checks ran",
}
HEADING = re.compile(r" {0,3}(#{1,2}) +(.*?)\s*$")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
STALE_UNREAD = "Pull requests open without progress could not be read."
TASKS_EXPECTED = (
    "expected a table with only finished_command and plan_command as lists of text, "
    "and owner_field and order_field as text"
)
STALLED_UNREAD = "Stalled tasks could not be read."
UNREADABLE = "The backlog could not be read, so what was finished and the plan are missing."
OPEN_ITEM = re.compile(r"(\d+)\. \*\*(.+?)\*\*(?: (\([^)]*\)))?")


@dataclass(frozen=True)
class TaskSettings:
    finished: tuple[str, ...]
    plan: tuple[str, ...]
    owner: str
    order: str


def task_settings(data: object) -> TaskSettings:
    keys = {"finished_command", "plan_command", "owner_field", "order_field"}
    table = data if isinstance(data, dict) else {}
    if table.keys() != keys:
        extra, missing = sorted(table.keys() - keys), sorted(keys - table.keys())
        raise ValueError(f"{TASKS_EXPECTED}; unexpected {extra}, missing {missing}")
    return TaskSettings(
        task_list.argv(table["finished_command"], TASKS_EXPECTED),
        task_list.argv(table["plan_command"], TASKS_EXPECTED),
        required_string(table, "owner_field"),
        required_string(table, "order_field"),
    )


@dataclass(frozen=True)
class DigestSettings:
    room: str
    at: time
    watch: tuple[Path, ...]
    backlog: Path | None = None
    next: tuple[tuple[str, Path], ...] = ()
    rate_limit_sessions: tuple[str, ...] = ()
    tasks: TaskSettings | None = None


@dataclass(frozen=True)
class Backlog:
    done: tuple[str, ...]
    open: tuple[str, ...]


@dataclass(frozen=True)
class TaskBoard:
    finished: Sequence[str]
    open: Sequence[str] | None
    batch: str | None = None


@dataclass(frozen=True)
class Sources:
    files: Mapping[str, Sequence[str]]
    backlog: Backlog | None
    notes: Mapping[str, str | None]
    updates: Mapping[str, Entry] = field(default_factory=dict)
    maintainer_label: str | None = None
    merges: Mapping[str, reviewed_merges.Repository] = field(default_factory=dict)
    tasks: TaskBoard | None = None
    rate_limited: tuple[str, ...] = ()
    standing: Sequence[stale_pulls.Standing] | None = ()
    stalled: Sequence[Overdue] | None = ()
    recovery_notices: tuple[str, ...] = ()
    recovery_seen: tuple[str, ...] = ()


@dataclass(frozen=True)
class Pending:
    date: str
    room: str
    text: str
    seen: Mapping[str, Sequence[str]]
    task_batch: str | None = None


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
    rate_limit_sessions = data.get("rate_limit_sessions", [])
    lists = data.get("tasks")
    try:
        when = datetime.strptime(at, "%H:%M").time() if isinstance(at, str) else None
    except ValueError:
        when = None
    if (
        data.keys() - {"room", "at", "watch", "backlog", "next", "rate_limit_sessions", "tasks"}
        or not isinstance(room, str)
        or not valid_name(room)
        or when is None
        or not isinstance(watch, list)
        or not all(located(d) for d in watch)
        or not (backlog is None or located(backlog))
        or not isinstance(rate_limit_sessions, list)
        or not all(isinstance(name, str) and valid_name(name) for name in rate_limit_sessions)
        or len(rate_limit_sessions) > RATE_LIMIT_SESSIONS
        or len(set(rate_limit_sessions)) != len(rate_limit_sessions)
        or not isinstance(following, dict)
        or not all(valid_name(name) and located(file) for name, file in following.items())
    ):
        raise ValueError(
            f"{path}: expected room, at as HH:MM, watch as a list of directories, "
            "backlog as a file, next as a table of files, rate_limit_sessions as a list of up to 50 "
            "distinct names, and tasks as a table"
        )
    try:
        tasks = None if lists is None else task_settings(lists)
    except ValueError as exc:
        raise ValueError(f"{path}: tasks: {exc}") from exc

    def place(value: str) -> Path:
        return home / value[2:] if value.startswith("~/") else Path(value)

    return DigestSettings(
        room,
        when,
        tuple(place(d) for d in watch),
        None if backlog is None else place(backlog),
        tuple((name, place(file)) for name, file in following.items()),
        tuple(rate_limit_sessions),
        tasks,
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
    batch = value.get("task_batch")
    if batch is not None and not (isinstance(batch, str) and re.fullmatch(r"[0-9a-f]{64}", batch)):
        raise ValueError("invalid pending task batch")
    return Pending(value["date"], value["room"], value["text"], value["seen"], batch)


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
    data = asdict(progress)
    if progress.pending and progress.pending.task_batch is None:
        del data["pending"]["task_batch"]
    temporary.write_text(json.dumps(data) + "\n")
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


def file_line(directory: str, new: Sequence[str]) -> str:
    label = f"New in {cut(Path(directory).name, DIRECTORY)}: "

    def naming(count: int) -> str:
        rest = len(new) - count
        return f"{label}{', '.join(new[:count])}{f' and {rest} more' if rest else ''}"

    lines = (naming(count) for count in range(min(len(new), NAMES), 0, -1))
    return next((line for line in lines if len(line) <= LINE), f"{label}{len(new)} new files")


def added(seen: Mapping[str, Sequence[str]], found: Mapping[str, Sequence[str]]) -> list[str]:
    news = (
        (directory, fresh(seen.get(directory, names), names)) for directory, names in found.items()
    )
    return [file_line(directory, new) for directory, new in news if new]


def read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def closes(mark: re.Match[str], fence: str) -> bool:
    return mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip()


def section(text: str, heading: str) -> list[str] | None:
    body: list[str] | None = None
    fence: str | None = None
    for line in text.splitlines():
        mark = FENCE.match(line)
        if mark and (fence is None or closes(mark, fence)):
            fence = mark[1] if fence is None else None
            continue
        found = None if fence else HEADING.match(line)
        if found and body is not None:
            break
        if found and (found[1], found[2]) == ("##", heading):
            body = []
        elif body is not None and line.strip():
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


def part(heading: str, lines: Sequence[str], room: int, more: str) -> tuple[list[str], int]:
    left, kept = room - len(heading) - 1 - MORE, 0
    for line in lines:
        left -= len(line) + 1
        if left < 0:
            break
        kept += 1
    rest = [more.format(count=len(lines) - kept)] if kept < len(lines) else []
    return [*([heading] if heading else []), *lines[:kept], *rest], kept


def done_part(titles: Sequence[str]) -> tuple[list[str], list[str]]:
    if not titles:
        return ["No task was closed since the last digest."], []
    lines, kept = part(
        "Tasks closed since the last digest:",
        [f"- {cut(name, LINE)}" for name in titles],
        DONE_ROOM,
        "{count} more follow in the next digest.",
    )
    return lines, list(titles[kept:])


def plan_part(items: Sequence[str], room: int = OPEN_ROOM) -> list[str]:
    if not items:
        return ["Nothing is open in the plan."]
    lines = [cut(item, LINE) for item in items]
    return part("The plan, in order:", lines, room, "and {count} more open items")[0]


def next_part(notes: Mapping[str, str | None], budget: int = NEXT_ROOM) -> list[str]:
    if not notes:
        return []
    heading = "Next:"
    room = budget - len(heading) - 1 - MORE
    shown = list(notes.items())[: room // SHORTEST_NEXT]
    each = min(NEXT, room // len(shown) - 1)
    more = [f"and {len(notes) - len(shown)} more"] if len(notes) > len(shown) else []
    lines = (f"{name}: {next_steps(text, each - len(name) - 2)}" for name, text in shown)
    return [heading, *lines, *more]


def files_part(lines: Sequence[str]) -> list[str]:
    return part("", lines, FILES_ROOM, "and new files in {count} more directories")[0]


def update_words(item: Leftover) -> str:
    why = WHY.get(item.reason, item.reason)
    return f"#{item.number} ({why}{', partly read' if item.incomplete else ''})"


def repository_line(slug: str, read: Entry, now: datetime) -> str | None:
    name = cut(slug.partition("/")[2] or slug, UPDATE_NAME)
    age = int(now.timestamp()) - read.at
    if read.waiting is None:
        return f"{name}: could not be read"
    if not read.waiting and not read.cut:
        return None
    notes = [
        *([MORE_OPEN] if read.cut else []),
        *([f"read {age // 3600}h ago"] if age >= UPDATES_OLD else []),
    ]
    count = len(read.waiting)
    for shown in range(min(UPDATES_SHOWN, count), -1, -1):
        named = [update_words(item) for item in read.waiting[:shown]]
        rest = [f"and {count - shown} more"] if shown and count > shown else []
        bare = [f"{count} waiting"] if not shown and count else []
        line = f"{name}: {', '.join([*named, *rest, *bare, *notes])}"
        if len(line) <= UPDATE_LINE:
            break
    return line


def updates_part(listing: Mapping[str, Entry], now: datetime) -> list[str]:
    found = (repository_line(slug, read, now) for slug, read in sorted(listing.items()))
    lines = [cut(line, UPDATE_LINE) for line in found if line is not None]
    if not lines:
        return []
    heading = "Dependency updates waiting for you:"
    return part(heading, lines, UPDATES_ROOM, "and {count} more repositories")[0]


def standing_line(row: stale_pulls.Standing, now: datetime) -> str:
    age = int(now.timestamp()) - row.read_at
    name = cut(row.repo.partition("/")[2] or row.repo, UPDATE_NAME)
    words = [
        counted(row.days, "day"),
        row.agent or "no agent",
        *([f"read {age // 3600}h ago"] if age >= UPDATES_OLD else []),
        *([] if row.reason is None else [f"parked: {row.reason}"]),
    ]
    return cut(f"{name}#{row.number}: {', '.join(words)}", UPDATE_LINE)


def standing_lines(
    rows: Sequence[stale_pulls.Standing] | None, now: datetime, room: int
) -> list[str]:
    if rows is None:
        return [STALE_UNREAD]
    if not rows:
        return []
    lines = [standing_line(row, now) for row in rows]
    kept = part("", lines, room, "")[1]
    left = [row.reason is None for row in rows[kept:]]
    counts = [
        *([f"{left.count(True)} more"] if left.count(True) else []),
        *([f"{left.count(False)} more parked"] if left.count(False) else []),
    ]
    rest = [f"and {', '.join(counts)}"] if counts else []
    return [*lines[:kept], *rest]


def task_overflow(count: int) -> str:
    return f"and {count} more {'task' if count == 1 else 'tasks'}"


def stalled_lines(rows: Sequence[Overdue] | None, room: int) -> list[str]:
    if rows is None:
        return [STALLED_UNREAD]
    shown: list[str] = []
    for index, row in enumerate(rows):
        line = f"{row.key}: {row.owner}, {counted(row.days, 'day')}"
        remaining = len(rows) - index - 1
        cost = len(line) + 1
        if cost + (len(task_overflow(remaining)) + 1 if remaining else 0) > room:
            return [*shown, task_overflow(remaining + 1)]
        shown.append(line)
        room -= cost
    return shown


def progress_part(sources: Sources, now: datetime) -> list[str]:
    pulls, tasks = sources.standing, sources.stalled
    pull_part = pulls is None or bool(pulls)
    task_part = tasks is None or bool(tasks)
    mixed = pull_part and task_part
    heading = [PROGRESS_HEADING] if mixed or pulls or tasks else []
    heading_cost = len(PROGRESS_HEADING) if heading else 0
    pull_room = (STANDING_SHARE if mixed else STALE_ROOM) - heading_cost
    task_room = STALE_ROOM - (STANDING_SHARE if mixed else heading_cost)
    return [*heading, *standing_lines(pulls, now, pull_room), *stalled_lines(tasks, task_room)]


def merges_part(
    sources: Sources, reported: Sequence[str]
) -> tuple[list[str], list[str], list[str]]:
    if sources.maintainer_label is None:
        return [], list(reported), []
    done = set(reported)
    kept = []
    groups: dict[tuple[str, bool], list[reviewed_merges.Item]] = {}
    for repo, record in sorted(sources.merges.items()):
        for item in sorted(record.waiting, key=lambda i: (i.day, i.number)):
            if (ref := item.ref(repo)) in done:
                kept.append(ref)
            else:
                groups.setdefault(
                    (repo, item.unreadable or record.label != sources.maintainer_label), []
                ).append(item)
    if not groups:
        return [], kept, []
    heading = f"Merged without review by {sources.maintainer_label} after an independent review"
    lines, shown = [heading], []
    room = MERGES_ROOM - len(heading) - MORE - 1
    for (repo, unreadable), items in sorted(
        groups.items(), key=lambda pair: (pair[1][0].day, pair[0])
    ):
        name = cut(repo.partition("/")[2], 100)
        line = f"{name}: " + ("no readable summary on " if unreadable else "")
        named: list[str] = []
        for item in items:
            fragment = (", " if named else "") + f"#{item.number}"
            if len(line) + len(fragment) > min(LINE, room):
                break
            line += fragment
            named.append(item.ref(repo))
        if named:
            lines.append(line)
            shown.extend(named)
            room -= len(line) + 1
    remaining = sum(map(len, groups.values())) - len(shown)
    if remaining:
        lines.append(f"{remaining} more follow in the next digest.")
    return lines, kept, shown


def compose(parts: Sequence[Sequence[str]], now: datetime) -> str:
    title = [f"Slime Mold, {now:%A %Y-%m-%d}"]
    return "\n\n".join("\n".join(part) for part in (title, *parts) if part)


def recovery_part(notices: Sequence[str], room: int) -> str:
    for count in range(min(2, len(notices)), -1, -1):
        more = len(notices) - count
        lines = [
            *notices[:count],
            *([f"{more} more direct-message wake problems (see clock log)."] if more else []),
        ]
        if lines and len(section := "\n".join(lines)) <= room:
            return "\n\n" + section
    return ""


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
    previous_refs = seen.get(reviewed_merges.SEEN, [])
    if previous_refs:
        based[reviewed_merges.SEEN] = previous_refs
    if DIGEST_SEEN in seen:
        based[DIGEST_SEEN] = seen[DIGEST_SEEN]
    current = Progress(None if progress is None else progress.sent, based)
    if not due(settings, current, now):
        return current
    merges, acknowledged, shown = merges_part(sources, previous_refs)
    based = {key: value for key, value in based.items() if key != reviewed_merges.SEEN}
    if acknowledged:
        based[reviewed_merges.SEEN] = acknowledged
    standing = progress_part(sources, now)
    given = STALE_ROOM // 2 if standing else 0
    room = OPEN_ROOM - (200 if merges else 0) - given
    held: list[str] = []
    board: list[list[str]] = []
    if tasks := sources.tasks:
        board.append(list(tasks.finished))
        if tasks.open is not None:
            board.append(plan_part(tasks.open, room))
    elif backlog is not None:
        finished, held = done_part(fresh(based[source], backlog.done))
        board = [finished, plan_part(backlog.open, room)]
    elif settings.backlog:
        board = [[UNREADABLE]]
    text = compose(
        [
            *board,
            next_part(
                sources.notes,
                NEXT_ROOM
                - (250 if merges else 0)
                - given
                - (RECOVERY_ROOM if sources.recovery_notices else 0),
            ),
            updates_part(sources.updates, now),
            standing,
            merges,
            files_part(added(based, files)),
        ],
        now,
    )
    text += recovery_part(
        sources.recovery_notices, min(RECOVERY_ROOM, MESSAGE_LIMIT - len(text) - 2)
    )
    notices = [f"{name}: Last Claude turn was rate-limited" for name in sources.rate_limited]
    room = min(RATE_LIMIT_ROOM, MESSAGE_LIMIT - 1 - len(text) - 2)
    for count in range(len(notices), 0, -1):
        more = len(notices) - count
        lines = [
            *notices[:count],
            *([f"and {more} more last turns were rate-limited"] if more else []),
        ]
        if lines and len("\n".join(lines)) <= room:
            text += "\n\n" + "\n".join(lines)
            break
    reported: dict[str, Sequence[str]] = {
        key: sorted({*names, *found.get(key, [])} - set(held if key == source else []))
        for key, names in based.items()
    }
    if shown:
        reported[reviewed_merges.SEEN] = [*acknowledged, *shown]
    if sources.recovery_seen:
        reported[DIGEST_SEEN] = sources.recovery_seen
    batch = sources.tasks.batch if sources.tasks else None
    return Progress(
        current.sent, based, Pending(f"{now:%Y-%m-%d}", settings.room, text, reported, batch)
    )
