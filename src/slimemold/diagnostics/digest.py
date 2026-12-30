import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from slimemold.diagnostics.alerts import counted
from slimemold.diagnostics.digest_stalled import Overdue
from slimemold.reviews import reviewed_merges, stale_pulls, task_list
from slimemold.reviews.updates import Entry, Leftover
from slimemold.runtime.layout import required_string, valid_name
from slimemold.scheduler.dm_recovery import DIGEST_SEEN
from slimemold.sessions.attached_idle import DIGEST_SEEN as ATTACHED_SEEN

RATE_LIMIT_SESSIONS = 50
RATE_LIMIT_ROOM = 250
MESSAGE_LIMIT = 3500
RECOVERY_ROOM = 250
ATTACHED_ROOM = 700
LINE = 200
NEXT = 400
SHORTEST_NEXT = 95
MORE = 50
DONE_ROOM = 700
SURPLUS_ROOM = 300
OPEN_ROOM = 1000
NEXT_ROOM = 1200
SCALES = (1.0, 0.8, 0.6, 0.45, 0.3)
WAITING_HEADING = "Waiting for you:"
NOTHING_WAITING = "Nothing is waiting for you."
LINKED = 150
SHORTEST_TITLE = 20
DAY_HOURS = 24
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
    "expected a table with finished_command and plan_command (and optional surplus_command) "
    "as lists of text, and owner_field and order_field as text"
)
STALLED_UNREAD = "Stalled tasks could not be read."


@dataclass(frozen=True)
class TaskSettings:
    finished: tuple[str, ...]
    plan: tuple[str, ...]
    owner: str
    order: str
    surplus: tuple[str, ...] | None = None


def task_settings(data: object) -> TaskSettings:
    required = {"finished_command", "plan_command", "owner_field", "order_field"}
    allowed = required | {"surplus_command"}
    table = data if isinstance(data, dict) else {}
    extra, missing = sorted(table.keys() - allowed), sorted(required - table.keys())
    if extra or missing:
        raise ValueError(f"{TASKS_EXPECTED}; unexpected {extra}, missing {missing}")
    return TaskSettings(
        task_list.argv(table["finished_command"], TASKS_EXPECTED),
        task_list.argv(table["plan_command"], TASKS_EXPECTED),
        required_string(table, "owner_field"),
        required_string(table, "order_field"),
        task_list.argv(table["surplus_command"], TASKS_EXPECTED)
        if "surplus_command" in table
        else None,
    )


@dataclass(frozen=True)
class DigestSettings:
    room: str
    at: time
    next: tuple[tuple[str, Path], ...] = ()
    rate_limit_sessions: tuple[str, ...] = ()
    tasks: TaskSettings | None = None
    ignored_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class TaskBoard:
    finished: Sequence[str]
    open: Sequence[str] | None
    batch: str | None = None
    surplus: Sequence[str] = ()


@dataclass(frozen=True)
class Sources:
    notes: Mapping[str, str | None] = field(default_factory=dict)
    updates: Mapping[str, Entry] = field(default_factory=dict)
    maintainer_label: str | None = None
    merges: Mapping[str, reviewed_merges.Repository] = field(default_factory=dict)
    tasks: TaskBoard | None = None
    rate_limited: tuple[str, ...] = ()
    standing: Sequence[stale_pulls.Standing] | None = ()
    stalled: Sequence[Overdue] | None = ()
    recovery_notices: tuple[str, ...] = ()
    recovery_seen: tuple[str, ...] = ()
    attached_notices: tuple[str, ...] = ()
    attached_seen: tuple[str, ...] = ()
    waiting: Mapping[str, Any] | None = None
    outage: str | None = None


@dataclass(frozen=True)
class Pending:
    date: str
    room: str
    text: str
    seen: Mapping[str, Sequence[str]]
    task_batch: str | None = None
    follow_up: str | None = None
    key_suffix: str = ""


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
    room, at = data.get("room"), data.get("at")
    following = data.get("next", {})
    rate_limit_sessions = data.get("rate_limit_sessions", [])
    lists = data.get("tasks")
    ignored = tuple(key for key in ("backlog", "watch") if key in data)
    try:
        when = datetime.strptime(at, "%H:%M").time() if isinstance(at, str) else None
    except ValueError:
        when = None
    if (
        data.keys() - {"room", "at", "backlog", "watch", "next", "rate_limit_sessions", "tasks"}
        or not isinstance(room, str)
        or not valid_name(room)
        or when is None
        or not isinstance(rate_limit_sessions, list)
        or not all(isinstance(name, str) and valid_name(name) for name in rate_limit_sessions)
        or len(rate_limit_sessions) > RATE_LIMIT_SESSIONS
        or len(set(rate_limit_sessions)) != len(rate_limit_sessions)
        or not isinstance(following, dict)
        or not all(valid_name(name) and located(file) for name, file in following.items())
    ):
        raise ValueError(
            f"{path}: expected room, at as HH:MM, "
            "next as a table of files, rate_limit_sessions as a list of up to 50 "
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
        tuple((name, place(file)) for name, file in following.items()),
        tuple(rate_limit_sessions),
        tasks,
        ignored,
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
    follow_up = value.get("follow_up")
    if follow_up is not None and not isinstance(follow_up, str):
        raise ValueError("invalid pending follow-up")
    key_suffix = value.get("key_suffix", "")
    if not isinstance(key_suffix, str):
        raise TypeError("invalid pending key suffix")
    return Pending(
        value["date"], value["room"], value["text"], value["seen"], batch, follow_up, key_suffix
    )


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
    if progress.pending:
        if progress.pending.task_batch is None:
            del data["pending"]["task_batch"]
        if progress.pending.follow_up is None:
            del data["pending"]["follow_up"]
        if not progress.pending.key_suffix:
            del data["pending"]["key_suffix"]
    temporary.write_text(json.dumps(data) + "\n")
    temporary.replace(path)


def due(settings: DigestSettings, progress: Progress, now: datetime) -> bool:
    return now.time() >= settings.at and progress.sent != f"{now:%Y-%m-%d}"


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


def age(since: str | None, now: datetime) -> str:
    if since is None:
        return "age unknown"
    passed = max(now.astimezone() - datetime.fromisoformat(since), timedelta())
    hours = int(passed / timedelta(hours=1))
    if hours < 1:
        return "under 1 hour"
    days = hours // DAY_HOURS
    return counted(days, "day") if days else counted(hours, "hour")


def waiting_line(item: Mapping[str, Any], now: datetime) -> str:
    start = f"- {age(item['since'], now)}: {item['key']}"
    link = item["url"]
    end = f" {link}" if link and len(link) <= LINKED else ""
    reason = f" ({item['reason']})" if item["kind"] == "pull" and item.get("reason") else ""
    room = max(LINE - len(start) - len(reason) - len(end) - 1, SHORTEST_TITLE)
    title = cut(item["title"].replace("`", ""), room)
    return cut(f"{start} {title}{reason}{end}", LINE)


def snoozed_line(snoozed: Sequence[Mapping[str, Any]]) -> str | None:
    if not snoozed:
        return None
    keys = ", ".join(item["key"] for item in snoozed)
    return cut(f"{len(snoozed)} snoozed: {keys}", LINE)


def bots_line(bots: Sequence[Mapping[str, Any]]) -> str | None:
    if not bots:
        return None
    counts: dict[str, int] = {}
    for item in bots:
        counts[item["bot"]] = counts.get(item["bot"], 0) + 1
    if len(counts) == 1:
        ((login, _),) = counts.items()
        text = f"{counted(len(bots), 'update')} by {login}"
    else:
        named = ", ".join(
            f"{count} by {login}"
            for login, count in sorted(counts.items(), key=lambda row: (-row[1], row[0]))
        )
        text = f"{counted(len(bots), 'update')}: {named}"
    links: list[str] = []
    used = len(text) + 2
    for item in bots:
        link = item.get("url")
        if not (isinstance(link, str) and link and len(link) <= LINKED):
            continue
        gap = 0 if not links else 1
        if used + gap + len(link) > LINE:
            continue
        links.append(link)
        used += gap + len(link)
    return cut(f"{text}: {' '.join(links)}" if links else text, LINE)


def waiting_part(listing: Mapping[str, Any], now: datetime, room: int) -> list[str]:
    items, problems = listing["items"], listing["problems"]
    by_bots = [item for item in items if item.get("bot")]
    plain = [item for item in items if not item.get("bot")]
    note = snoozed_line(listing.get("snoozed", ()))
    summary = bots_line(by_bots)
    if listing["complete"] and not items:
        return [NOTHING_WAITING, note] if note else [NOTHING_WAITING]
    head = [WAITING_HEADING, *(cut(f"This may not be the whole list: {p}", LINE) for p in problems)]
    lines = [waiting_line(item, now) for item in plain]
    budget = room - (len(note) + 1 if note else 0) - (len(summary) + 1 if summary else 0)
    shown = part("\n".join(head), lines, budget, "and {count} more waiting")[0]
    return [*shown, *([summary] if summary else []), *([note] if note else [])]


def unlisted_updates(
    listing: Mapping[str, Entry], waiting: Mapping[str, Any] | None
) -> Mapping[str, Entry]:
    if waiting is None:
        return listing
    shown = {item["key"].lower() for item in (*waiting["items"], *waiting.get("snoozed", ()))}

    def others(slug: str, entry: Entry) -> Entry:
        if entry.waiting is None:
            return entry
        left = tuple(u for u in entry.waiting if f"{slug}#{u.number}".lower() not in shown)
        return replace(entry, waiting=left)

    return {slug: others(slug, entry) for slug, entry in listing.items()}


def done_part(titles: Sequence[str], room: int = DONE_ROOM) -> list[str]:
    if not titles:
        return ["No task was closed since the last digest."]
    return part(
        "Tasks closed since the last digest:",
        [f"- {cut(name, LINE)}" for name in titles],
        room,
        "and {count} more",
    )[0]


def surplus_part(titles: Sequence[str], room: int = SURPLUS_ROOM) -> list[str]:
    if not titles:
        return []
    return part(
        "Tasks started because of a surplus:",
        [f"- {cut(name, LINE)}" for name in titles],
        room,
        "and {count} more",
    )[0]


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
    shown = list(notes.items())[: max(room // SHORTEST_NEXT, 0)]
    each = min(NEXT, room // len(shown) - 1) if shown else 0
    more = [f"and {len(notes) - len(shown)} more"] if len(notes) > len(shown) else []
    lines = (f"{name}: {next_steps(text, each - len(name) - 2)}" for name, text in shown)
    return [heading, *lines, *more]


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


def updates_part(
    listing: Mapping[str, Entry], now: datetime, room: int = UPDATES_ROOM
) -> list[str]:
    found = (repository_line(slug, read, now) for slug, read in sorted(listing.items()))
    lines = [cut(line, UPDATE_LINE) for line in found if line is not None]
    if not lines:
        return []
    heading = "Dependency updates waiting for you:"
    return part(heading, lines, room, "and {count} more repositories")[0]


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


OUTAGE_ROOM = 400


def progress_part(sources: Sources, now: datetime, scale: float = 1.0) -> list[str]:
    pulls, tasks = sources.standing, sources.stalled
    pull_part = pulls is None or bool(pulls)
    task_part = tasks is None or bool(tasks)
    mixed = pull_part and task_part
    heading = [PROGRESS_HEADING] if mixed or pulls or tasks else []
    heading_cost = len(PROGRESS_HEADING) if heading else 0
    pull_room = int(((STANDING_SHARE if mixed else STALE_ROOM) - heading_cost) * scale)
    task_room = int((STALE_ROOM - (STANDING_SHARE if mixed else heading_cost)) * scale)
    return [*heading, *standing_lines(pulls, now, pull_room), *stalled_lines(tasks, task_room)]


def merges_part(
    sources: Sources, reported: Sequence[str], room: int = MERGES_ROOM
) -> tuple[list[str], list[str], list[str], int]:
    if sources.maintainer_label is None:
        return [], list(reported), [], 0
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
        return [], kept, [], 0
    heading = f"Merged without review by {sources.maintainer_label} after an independent review"
    lines, shown = [heading], []
    left = room - len(heading) - MORE - 1
    for (repo, unreadable), items in sorted(
        groups.items(), key=lambda pair: (pair[1][0].day, pair[0])
    ):
        name = cut(repo.partition("/")[2], 100)
        prefix = f"{name}: " + ("no readable summary on " if unreadable else "")
        index = 0
        while index < len(items):
            line = prefix
            named: list[str] = []
            while index < len(items):
                fragment = (", " if named else "") + f"#{items[index].number}"
                if len(line) + len(fragment) > min(LINE, left):
                    break
                line += fragment
                named.append(items[index].ref(repo))
                index += 1
            if not named:
                break
            lines.append(line)
            shown.extend(named)
            left -= len(line) + 1
    remaining = sum(map(len, groups.values())) - len(shown)
    if remaining:
        lines.append(f"{remaining} more follow in the next digest.")
    return lines, kept, shown, remaining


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


def attached_part(notices: Sequence[str], room: int) -> str:
    if not notices or room <= 0:
        return ""
    for count in range(min(3, len(notices)), -1, -1):
        more = len(notices) - count
        noun = "notice" if more == 1 else "notices"
        lines = [
            *notices[:count],
            *([f"{more} more idle side-session {noun} (see clock log)."] if more else []),
        ]
        if lines and len(section := "\n".join(lines)) <= room:
            return "\n\n" + section
    return ""


def rate_limit_part(rate_limited: Sequence[str], room: int) -> str:
    notices = [f"{name}: Last Claude turn was rate-limited" for name in rate_limited]
    for count in range(len(notices), 0, -1):
        more = len(notices) - count
        lines = [
            *notices[:count],
            *([f"and {more} more last turns were rate-limited"] if more else []),
        ]
        if lines and len(body := "\n".join(lines)) <= room:
            return "\n\n" + body
    return ""


def fitted_messages(
    sources: Sources,
    merges: list[str],
    now: datetime,
) -> tuple[list[str], list[list[str]], str]:
    updates = unlisted_updates(sources.updates, sources.waiting)

    def build(scale: float) -> list[list[str]]:
        def share(room: int) -> int:
            return int(room * scale)

        standing = progress_part(sources, now, scale)
        given = STALE_ROOM // 2 if standing else 0
        surplus_given = SURPLUS_ROOM // 2 if sources.tasks and sources.tasks.surplus else 0
        room = share(OPEN_ROOM - (200 if merges else 0) - given - surplus_given)
        board: list[list[str]] = []
        if tasks := sources.tasks:
            board.append(list(tasks.finished))
            if tasks.surplus:
                board.append(surplus_part(tasks.surplus, share(SURPLUS_ROOM)))
            if tasks.open is not None:
                board.append(plan_part(tasks.open, room))
        attached_reserve = (
            min(ATTACHED_ROOM, len("\n".join(sources.attached_notices[:2])) + 2)
            if sources.attached_notices
            else 0
        )
        following = next_part(
            sources.notes,
            share(
                max(
                    0,
                    NEXT_ROOM
                    - (250 if merges else 0)
                    - given
                    - surplus_given
                    - (RECOVERY_ROOM if sources.recovery_notices else 0)
                    - attached_reserve,
                )
            ),
        )
        return [
            [] if sources.outage is None else [cut(sources.outage, OUTAGE_ROOM)],
            *board,
            following,
            updates_part(updates, now, share(UPDATES_ROOM)),
            standing,
            merges,
        ]

    if sources.waiting is None:
        parts = build(1.0)
        composed = compose(parts, now)
        room = min(RECOVERY_ROOM, MESSAGE_LIMIT - len(composed) - 2)
        return [], parts, recovery_part(sources.recovery_notices, room)

    recovery = recovery_part(sources.recovery_notices, RECOVERY_ROOM)

    def whole(lead: list[str], parts: Sequence[list[str]]) -> str:
        return compose([lead, *parts], now) + recovery

    waiting_budget = MESSAGE_LIMIT - len(compose([], now)) - 2
    lead = waiting_part(sources.waiting, now, waiting_budget)
    for scale in (1.0, 0.8, 0.6):
        built = build(scale)
        if len(whole(lead, built)) <= MESSAGE_LIMIT:
            return [], [lead, *built], recovery

    smallest = build(SCALES[-1])
    report_fitting = (
        built
        for built in map(build, SCALES)
        if len(compose(built, now) + recovery) <= MESSAGE_LIMIT
    )
    return [compose([lead], now)], next(report_fitting, smallest), recovery


def draft(
    settings: DigestSettings,
    progress: Progress | None,
    sources: Sources,
    now: datetime,
) -> Progress:
    seen = {} if progress is None else progress.seen
    based: dict[str, Sequence[str]] = {}
    previous_refs = seen.get(reviewed_merges.SEEN, [])
    if previous_refs:
        based[reviewed_merges.SEEN] = previous_refs
    if DIGEST_SEEN in seen:
        based[DIGEST_SEEN] = seen[DIGEST_SEEN]
    if ATTACHED_SEEN in seen:
        based[ATTACHED_SEEN] = seen[ATTACHED_SEEN]
    current = Progress(None if progress is None else progress.sent, based)
    if not due(settings, current, now):
        return current
    merges, acknowledged, shown, remaining = merges_part(sources, previous_refs)
    based = {key: value for key, value in based.items() if key != reviewed_merges.SEEN}
    if acknowledged:
        based[reviewed_merges.SEEN] = acknowledged
    prefix_messages, report_parts, recovery = fitted_messages(sources, merges, now)
    report = compose(report_parts, now) + recovery
    attached = attached_part(
        sources.attached_notices, min(ATTACHED_ROOM, MESSAGE_LIMIT - 1 - len(report) - 2)
    )
    report = report + attached
    rate_limit = rate_limit_part(
        sources.rate_limited, min(RATE_LIMIT_ROOM, MESSAGE_LIMIT - 1 - len(report) - 2)
    )
    if remaining:
        free = (MESSAGE_LIMIT - 1) - len(report) - len(rate_limit)
        expanded_room = len("\n".join(merges)) + free
        if expanded_room > MERGES_ROOM:
            merges, acknowledged, shown, _ = merges_part(sources, previous_refs, expanded_room)
            report = compose([*report_parts[:-1], merges], now) + recovery + attached
    messages = [*prefix_messages, report + rate_limit]
    reported: dict[str, Sequence[str]] = dict(based)
    if shown:
        reported[reviewed_merges.SEEN] = [*acknowledged, *shown]
    if sources.recovery_seen:
        reported[DIGEST_SEEN] = sources.recovery_seen
    if sources.attached_seen and (not sources.attached_notices or bool(attached)):
        reported[ATTACHED_SEEN] = sources.attached_seen
    batch = sources.tasks.batch if sources.tasks else None
    follow_up = messages[1] if len(messages) > 1 else None
    return Progress(
        current.sent,
        based,
        Pending(f"{now:%Y-%m-%d}", settings.room, messages[0], reported, batch, follow_up),
    )
