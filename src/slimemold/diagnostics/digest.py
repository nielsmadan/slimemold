import json
import math
import re
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, time
from pathlib import Path
from typing import cast

from slimemold.diagnostics.usage_aggregate import TOKEN_KEYS, closed_day
from slimemold.reviews import pull_list, task_list
from slimemold.runtime.layout import required_string, valid_name, validate_job_name

MESSAGE_LIMIT = 3500
JOB_TEXT_LIMIT = 2000
TOP_REPOS = 5
MAX_USAGE_GROUPS = 10
MAX_GROUP_NAME_LEN = 64
MAX_LINK_PASSES = 8
MAX_DEST_LEN = 2048
MAX_DEST_STEPS = 8192
MAX_REF_LEN = 256
DAY_SECONDS = 86400
TOP_LEVEL_KEYS = frozenset({"room", "at", "markdown", "text_job", "tasks"})
TOP_LEVEL_OLD_KEYS = ("backlog", "watch", "next", "rate_limit_sessions")
TASK_OLD_KEYS = ("plan_command", "surplus_command", "owner_field", "order_field")
TASK_ALLOWED_KEYS = frozenset({"finished_command", "asked_field", "asked_value"})
TASKS_EXPECTED = (
    "expected a table with finished_command as a list of text, and optional "
    "asked_field and asked_value as text (asked_field and asked_value together)"
)
UNREADABLE_TASKS = "unavailable"
MD_ESCAPED = frozenset("\\*_[]()`~#|!")
_REF_PREFIX = r"(?:[ \t]*(?:>[ \t]*|(?:[-*+]|[0-9]{1,9}[.)])[ \t]+))* {0,3}"
REF_DEF_HEAD = re.compile(rf"^{_REF_PREFIX}\[((?:\\.|[^\[\]\\])+)\]:[ \t]*(.*)$")
REF_DEF_OPEN = re.compile(rf"^{_REF_PREFIX}\[(.*)$")
REF_DEF_CLOSE = re.compile(r"^((?:\\.|[^\[\]\\])*)\]:[ \t]*(.*)$")
FENCE_HEAD = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
BARE_URL = re.compile(
    r"(?i)(?:(?:https?|ftp|file)\\?:(?:\\?/){2}[^\s<>()\"'\]]+"
    r"|(?<![a-z0-9:/\\])(?:\\?/){2}[a-z0-9](?:[a-z0-9-]|\\?\.)*\\?\.[a-z]{2,}(?:[\\/?#:][^\s<>()\"'\]]*)?"
    r"|(?<![a-z0-9])(?:mailto|tg|tel|javascript|data)\\?:[^\s<>()\"'\]]+"
    r"|(?<![a-z0-9])www\\?\.[a-z0-9](?:[a-z0-9-]|\\?\.)*[^\s<>()\"'\]]*)"
)
TRAILING_URL_PUNCT = ".,;:!?"
UNATTRIBUTED = "unattributed"
MISSING_REASON_MESSAGE_LIMIT = "the job result exceeded the message limit"
MISSING_REASON_FAILED = "the latest run failed"
MISSING_REASON_NONE = "no successful run since the last digest"
MISSING_REASON_EMPTY = "the job result is empty"
MISSING_REASON_UNREADABLE = "the job result could not be read"
BILLION_CUTOFF = 999_950_000
MILLION_CUTOFF = 999_950
THOUSAND_CUTOFF = 1_000
SMALL_COST = 0.01
MIN_TRUNCATE_BUDGET = 2
MIN_ENTITY_BACKUP = 5


@dataclass(frozen=True)
class TaskSettings:
    finished: tuple[str, ...]
    asked_field: str | None = None
    asked_value: str | None = None
    ignored_keys: tuple[str, ...] = ()


def task_settings(data: object) -> TaskSettings:
    if not isinstance(data, dict):
        raise TypeError(TASKS_EXPECTED)
    ignored = tuple(key for key in TASK_OLD_KEYS if key in data)
    active = {key: value for key, value in data.items() if key not in TASK_OLD_KEYS}
    extra = sorted(active.keys() - TASK_ALLOWED_KEYS)
    missing = sorted({"finished_command"} - active.keys())
    if extra or missing:
        raise ValueError(f"{TASKS_EXPECTED}; unexpected {extra}, missing {missing}")
    has_field = "asked_field" in active
    has_value = "asked_value" in active
    if has_field != has_value:
        raise ValueError(f"{TASKS_EXPECTED}; asked_field and asked_value must be set together")
    asked_field = required_string(active, "asked_field") if has_field else None
    asked_value = required_string(active, "asked_value") if has_value else None
    return TaskSettings(
        task_list.argv(active["finished_command"], TASKS_EXPECTED),
        asked_field=asked_field,
        asked_value=asked_value,
        ignored_keys=ignored,
    )


@dataclass(frozen=True)
class DigestSettings:
    room: str
    at: time
    markdown: bool = False
    text_job: str | None = None
    tasks: TaskSettings | None = None
    ignored_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class TaskCounts:
    done: int
    asked: int | None = None
    batch: str | None = None
    readable: bool = True


@dataclass(frozen=True)
class MergedRepos:
    total: int
    repos: tuple[tuple[str, int], ...]
    readable: bool = True
    incomplete: bool = False
    through: int | None = None


@dataclass(frozen=True)
class JobText:
    text: str | None = None
    problem: str | None = None


@dataclass(frozen=True)
class GroupUsage:
    group: str
    tokens: int
    cost: float | None
    cost_partial: bool = False


@dataclass(frozen=True)
class UsageSummary:
    status: str
    day: str | None = None
    incomplete: bool = False
    total_tokens: int = 0
    total_cost: float | None = None
    cost_partial: bool = False
    groups: tuple[GroupUsage, ...] = ()


@dataclass(frozen=True)
class Sources:
    tasks: TaskCounts | None = None
    merges: MergedRepos | None = None
    job_text: JobText | None = None
    usage: UsageSummary | None = None


@dataclass(frozen=True)
class Pending:
    date: str
    room: str
    text: str
    seen: Mapping[str, Sequence[str]]
    task_batch: str | None = None
    follow_up: str | None = None
    key_suffix: str = ""
    markdown: bool = False
    drafted_at: int | None = None
    merges_at: int | None = None


@dataclass(frozen=True)
class Progress:
    sent: str | None
    seen: Mapping[str, Sequence[str]]
    pending: Pending | None = None
    last_at: int | None = None
    merges_at: int | None = None


@dataclass
class _GroupBucket:
    tokens: int = 0
    costs: list[float] | None = None
    cost_partial: bool = False


def load_settings(path: Path) -> DigestSettings | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = tomllib.loads(text)
    room, at = data.get("room"), data.get("at")
    markdown = data.get("markdown", False)
    text_job = data.get("text_job")
    lists = data.get("tasks")
    ignored = tuple(key for key in TOP_LEVEL_OLD_KEYS if key in data)
    try:
        when = datetime.strptime(at, "%H:%M").time() if isinstance(at, str) else None
    except ValueError:
        when = None
    unknown = data.keys() - TOP_LEVEL_KEYS - set(TOP_LEVEL_OLD_KEYS)
    if (
        unknown
        or not isinstance(room, str)
        or not valid_name(room)
        or when is None
        or type(markdown) is not bool
    ):
        raise ValueError(
            f"{path}: expected room, at as HH:MM, optional markdown as true/false, "
            "optional text_job as a job name, and optional tasks as a table"
        )
    if text_job is not None:
        if not isinstance(text_job, str):
            raise ValueError(f"{path}: text_job: expected a job name")
        try:
            validate_job_name(text_job)
        except ValueError as exc:
            raise ValueError(f"{path}: text_job: {exc}") from exc
    try:
        tasks = None if lists is None else task_settings(lists)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{path}: tasks: {exc}") from exc
    all_ignored = (*ignored, *(tasks.ignored_keys if tasks is not None else ()))
    return DigestSettings(
        room=room,
        at=when,
        markdown=markdown,
        text_job=text_job,
        tasks=tasks,
        ignored_keys=all_ignored,
    )


def names_by_directory(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(directory, str)
        and isinstance(names, list)
        and all(isinstance(name, str) for name in names)
        for directory, names in value.items()
    )


def valid_epoch(value: object) -> bool:
    return type(value) is int and value >= 0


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
    if batch is not None and not (isinstance(batch, str) and task_list.DIGEST.fullmatch(batch)):
        raise ValueError("invalid pending task batch")
    follow_up = value.get("follow_up")
    if follow_up is not None and not isinstance(follow_up, str):
        raise ValueError("invalid pending follow-up")
    key_suffix = value.get("key_suffix", "")
    if not isinstance(key_suffix, str):
        raise TypeError("invalid pending key suffix")
    markdown = value.get("markdown", False)
    if type(markdown) is not bool:
        raise TypeError("invalid pending markdown flag")
    drafted_at = value.get("drafted_at")
    if drafted_at is not None and not valid_epoch(drafted_at):
        raise ValueError("invalid pending drafted_at")
    merges_at = value.get("merges_at")
    if merges_at is not None and not valid_epoch(merges_at):
        raise ValueError("invalid pending merges_at")
    return Pending(
        value["date"],
        value["room"],
        value["text"],
        value["seen"],
        batch,
        follow_up,
        key_suffix,
        markdown,
        drafted_at,
        merges_at,
    )


def load_progress(path: Path) -> Progress | None:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
        sent, seen = data["sent"], data["seen"]
        last_at = data.get("last_at")
        merges_at = data.get("merges_at")
        if (
            not (sent is None or isinstance(sent, str))
            or not names_by_directory(seen)
            or (last_at is not None and not valid_epoch(last_at))
            or (merges_at is not None and not valid_epoch(merges_at))
        ):
            raise ValueError("invalid digest state")
        return Progress(sent, seen, pending_from(data.get("pending")), last_at, merges_at)
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"{path}: unreadable digest state; nothing sent and the file left alone"
        ) from exc


def save_progress(path: Path, progress: Progress) -> None:
    temporary = path.with_suffix(".tmp")
    data = asdict(progress)
    if progress.last_at is None:
        del data["last_at"]
    if progress.merges_at is None:
        del data["merges_at"]
    if progress.pending:
        if progress.pending.task_batch is None:
            del data["pending"]["task_batch"]
        if progress.pending.follow_up is None:
            del data["pending"]["follow_up"]
        if not progress.pending.key_suffix:
            del data["pending"]["key_suffix"]
        if not progress.pending.markdown:
            del data["pending"]["markdown"]
        if progress.pending.drafted_at is None:
            del data["pending"]["drafted_at"]
        if progress.pending.merges_at is None:
            del data["pending"]["merges_at"]
    temporary.write_text(json.dumps(data) + "\n")
    temporary.replace(path)


def due(settings: DigestSettings, progress: Progress, now: datetime) -> bool:
    return now.time() >= settings.at and progress.sent != f"{now:%Y-%m-%d}"


def digest_since(progress: Progress | None, now: datetime) -> int:
    if progress is not None and progress.last_at is not None:
        return progress.last_at
    return int(now.timestamp()) - DAY_SECONDS


def strip_urls(text: str, replacement: str) -> str:
    def replace_match(match: re.Match[str]) -> str:
        raw = match[0]
        trimmed = raw.rstrip(TRAILING_URL_PUNCT)
        suffix = raw[len(trimmed) :]
        if match.start() > 0 and text[match.start() - 1] == "_" and trimmed.endswith("_"):
            trimmed = trimmed.rstrip("_")
            suffix = raw[len(trimmed) :]
        return replacement + suffix

    return BARE_URL.sub(replace_match, text)


def _normalize_label(raw: str) -> str:
    return " ".join(raw.lower().split())


def _has_unescaped_bracket(text: str) -> bool:
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            i += 2
            continue
        if ch in ("[", "]"):
            return True
        i += 1
    return False


def _match_ref_def(lines: list[str], start: int) -> tuple[str, str, int] | None:
    match = REF_DEF_HEAD.match(lines[start])
    if match is not None:
        return _normalize_label(match[1]), match[2].strip(), start + 1
    opened = REF_DEF_OPEN.match(lines[start])
    if opened is None or _has_unescaped_bracket(opened[1]):
        return None
    parts = [opened[1]]
    size = len(opened[1])
    i = start + 1
    while i < len(lines) and size <= MAX_REF_LEN:
        line = lines[i]
        if not line.strip():
            return None
        closed = REF_DEF_CLOSE.match(line)
        if closed is not None:
            parts.append(closed[1])
            label = _normalize_label(" ".join(parts))
            return (label, closed[2].strip(), i + 1) if label else None
        if _has_unescaped_bracket(line):
            return None
        parts.append(line)
        size += len(line) + 1
        i += 1
    return None


def _is_dest_only(rest: str) -> bool:
    if not rest:
        return False
    if rest.startswith("<"):
        i = 1
        while i < len(rest):
            if rest[i] == "\\":
                i += 2
                continue
            if rest[i] == ">":
                return not rest[i + 1 :].strip()
            i += 1
        return False
    return not any(ch.isspace() for ch in rest)


def _strip_ref_defs(text: str) -> tuple[str, set[str]]:
    lines = text.split("\n")
    kept: list[str] = []
    labels: set[str] = set()
    i = 0
    while i < len(lines):
        found = _match_ref_def(lines, i)
        if found is None:
            kept.append(lines[i])
            i += 1
            continue
        label, rest, next_i = found
        if rest:
            dest = rest
            i = next_i
        elif next_i < len(lines) and lines[next_i].strip():
            dest = lines[next_i].strip()
            i = next_i + 1
        else:
            kept.append(lines[i])
            i += 1
            continue
        labels.add(label)
        if (
            _is_dest_only(dest)
            and i < len(lines)
            and lines[i].lstrip(" ").startswith(('"', "'", "("))
        ):
            i += 1
    return "\n".join(kept), labels


def _flush_plain_parens(stack: list[tuple[int, bool]], matches: dict[int, int]) -> None:
    for open_idx, special in stack:
        if not special:
            matches[open_idx] = -1
    stack.clear()


def _precompute_plain_parens(text: str) -> dict[int, int]:
    matches: dict[int, int] = {}
    stack: list[tuple[int, bool]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "\n" and i + 1 < n and text[i + 1] == "\n":
            _flush_plain_parens(stack, matches)
            i += 2
            continue
        if ch == "(":
            stack.append((i, False))
        elif ch == ")" and stack:
            open_idx, special = stack.pop()
            if not special:
                matches[open_idx] = i if i - open_idx < MAX_DEST_LEN else -1
            if stack and special:
                stack[-1] = (stack[-1][0], True)
        elif ch in ("<", '"', "'") and stack:
            stack[-1] = (stack[-1][0], True)
        i += 1
    _flush_plain_parens(stack, matches)
    return matches


def _find_ref_close(text: str, start: int, limit: int) -> int:
    n = len(text)
    i = start
    while i < limit:
        ch = text[i]
        if ch == "\\" and i + 1 < limit:
            i += 2
            continue
        if ch == "\n" and i + 1 < n and text[i + 1] == "\n":
            return -1
        if ch == "[":
            return -1
        if ch == "]":
            return i
        i += 1
    return -1


def _match_dest_end(text: str, open_paren: int, budget: list[int]) -> int | None:
    if budget[0] <= 0:
        return None
    n = len(text)
    end_limit = min(n, open_paren + MAX_DEST_LEN)
    i = open_paren + 1
    depth = 1
    in_angle = False
    quote: str | None = None
    while i < end_limit and budget[0] > 0:
        budget[0] -= 1
        ch = text[i]
        if ch == "\\" and i + 1 < end_limit:
            i += 2
            continue
        if quote is not None:
            quote = None if ch == quote else quote
        elif in_angle:
            if ch == "\n":
                return None
            in_angle = ch != ">"
        elif ch == "<" and text[open_paren + 1 : i].strip() == "":
            in_angle = True
        elif ch in ('"', "'") and depth == 1 and i > open_paren + 1 and text[i - 1].isspace():
            quote = ch
        elif ch in ("(", ")"):
            depth += 1 if ch == "(" else -1
            if depth == 0:
                return i
        elif ch == "\n" and i + 1 < n and text[i + 1] == "\n":
            return None
        i += 1
    return None


@dataclass
class _LinkScan:
    text: str
    out: list[str]
    ref_labels: set[str]
    budget: list[int]
    paren_matches: dict[int, int]


def _try_consume_link(scan: _LinkScan, pos: int, frame: tuple[int, int]) -> int | None:
    text, out = scan.text, scan.out
    n = len(text)
    start, content_start = frame
    if pos + 1 < n and text[pos + 1] == "(":
        open_paren = pos + 1
        cached = scan.paren_matches.get(open_paren)
        if cached is None:
            end = _match_dest_end(text, open_paren, scan.budget)
        else:
            end = cached if cached >= 0 else None
        if end is not None:
            out[start] = ""
            return end + 1
    if pos + 1 < n and text[pos + 1] == "[":
        ref_end = _find_ref_close(text, pos + 2, min(n, pos + 2 + MAX_REF_LEN))
        if ref_end != -1:
            out[start] = ""
            return ref_end + 1
    if scan.ref_labels and pos - content_start <= MAX_REF_LEN:
        label = _normalize_label(text[content_start:pos])
        if label and label in scan.ref_labels:
            out[start] = ""
            return pos + 1
    return None


def _strip_balanced_links(text: str, ref_labels: set[str]) -> tuple[str, bool]:
    scan = _LinkScan(
        text=text,
        out=[],
        ref_labels=ref_labels,
        budget=[MAX_DEST_STEPS],
        paren_matches=_precompute_plain_parens(text),
    )
    out = scan.out
    stack: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    changed = False
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch == "!" and i + 1 < n and text[i + 1] == "[":
            stack.append((len(out), i + 2))
            out.append("![")
            i += 2
        elif ch == "[":
            stack.append((len(out), i + 1))
            out.append("[")
            i += 1
        elif ch == "]" and stack:
            frame = stack.pop()
            next_pos = _try_consume_link(scan, i, frame)
            if next_pos is not None:
                i = next_pos
                changed = True
            else:
                out.append("]")
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out), changed


def strip_markdown_links(text: str, *, url_replacement: str, break_leftovers: bool = False) -> str:
    cleaned = text
    ref_labels: set[str] = set()
    for _ in range(MAX_LINK_PASSES):
        cleaned, found_labels = _strip_ref_defs(cleaned)
        ref_labels.update(found_labels)
        cleaned, changed = _strip_balanced_links(cleaned, ref_labels)
        if not changed and not found_labels:
            break
    if break_leftovers:
        cleaned = cleaned.replace("](", "] (").replace("![", "! [").replace("][", "] [")
    return strip_urls(cleaned, url_replacement)


def escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_markdown(text: str) -> str:
    escaped = escape_html(text)
    return "".join(f"\\{ch}" if ch in MD_ESCAPED else ch for ch in escaped)


def clean_field(value: str) -> str:
    collapsed = "".join(" " if not ch.isprintable() or ch.isspace() else ch for ch in value)
    without_links = strip_markdown_links(collapsed, url_replacement="")
    return " ".join(without_links.split())


def escape_field(value: str, *, markdown: bool) -> str:
    cleaned = clean_field(value)
    return escape_markdown(cleaned) if markdown else cleaned


def _fence_transition(
    line: str, current: tuple[str, str, int] | None
) -> tuple[str, str, int] | None:
    match = FENCE_HEAD.match(line)
    if match is None:
        return current
    indent, marker, rest = match[1], match[2], match[3]
    char, count = marker[0], len(marker)
    if current is None:
        if char == "`" and "`" in rest:
            return None
        return (indent, char, count)
    if char == current[1] and count >= current[2] and not rest.strip():
        return None
    return current


def _closing_fence(fence: tuple[str, str, int] | None) -> str:
    return "" if fence is None else f"\n{fence[0]}{fence[1] * fence[2]}"


def _close_open_fence(text: str) -> str:
    fence: tuple[str, str, int] | None = None
    for line in text.split("\n"):
        fence = _fence_transition(line, fence)
    return text + _closing_fence(fence)


def _entity_safe_cut(text: str, cut: int) -> int:
    amp = text.rfind("&", max(0, cut - MIN_ENTITY_BACKUP), cut)
    return amp if amp != -1 and ";" not in text[amp:cut] else cut


def _truncate_first_line(text: str, limit: int, *, close_fences: bool) -> str:
    suffix = "\n…"
    if close_fences:
        first_line = text.split("\n", 1)[0]
        first_fence = _fence_transition(first_line, None)
        if first_fence is not None:
            close = _closing_fence(first_fence)
            min_open = len(first_fence[0]) + first_fence[2]
            cut = _entity_safe_cut(first_line, limit - len(close) - len(suffix))
            if cut < min_open:
                return "…"
            return first_line[:cut].rstrip() + close + suffix
    cut = _entity_safe_cut(text, limit - 1)
    return text[:cut].rstrip() + "…"


def truncate_lines(text: str, limit: int, *, close_fences: bool = False) -> str:
    if len(text) <= limit:
        if not close_fences:
            return text
        closed = _close_open_fence(text)
        if len(closed) <= limit:
            return closed
    if limit <= 0:
        return ""
    if limit == 1:
        return "…"
    kept: list[str] = []
    used = 0
    fence: tuple[str, str, int] | None = None
    suffix = "\n…"
    for line in text.split("\n"):
        added = len(line) if not kept else len(line) + 1
        next_fence = _fence_transition(line, fence) if close_fences else None
        close = _closing_fence(next_fence) if close_fences else ""
        if used + added + len(close) + len(suffix) > limit:
            break
        kept.append(line)
        used += added
        fence = next_fence
    while kept and not kept[-1]:
        kept.pop()
    if kept:
        close = _closing_fence(fence) if close_fences else ""
        return "\n".join(kept) + close + suffix
    return _truncate_first_line(text, limit, close_fences=close_fences)


def sanitize_job_text(value: str, *, markdown: bool) -> str:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    filtered = "".join(
        " " if ch == "\t" else ch for ch in normalized if ch == "\n" or ch.isprintable()
    )
    cleaned = strip_markdown_links(
        filtered, url_replacement="(link removed)", break_leftovers=markdown
    )
    if markdown:
        cleaned = escape_html(cleaned)
    stripped = "\n".join(line.rstrip() for line in cleaned.split("\n")).strip()
    if markdown:
        stripped = _close_open_fence(stripped)
    return truncate_lines(stripped, JOB_TEXT_LIMIT, close_fences=markdown)


def display_repo_names(slugs: Sequence[str]) -> dict[str, str]:
    short_names = {slug: slug.partition("/")[2] or slug for slug in slugs}
    counts = Counter(short_names.values())
    return {slug: short if counts[short] == 1 else slug for slug, short in short_names.items()}


def merged_repos(
    stored: Mapping[str, pull_list.Entry],
    since: int,
    now_ts: int,
    *,
    configured: Sequence[str] | None = None,
) -> MergedRepos:
    slugs = list(configured) if configured is not None else sorted(stored)
    names = display_repo_names(slugs)
    present_reads = [
        entry.read_at
        for slug in slugs
        if (entry := stored.get(slug)) is not None and entry.read_at is not None
    ]
    incomplete = any(
        (entry := stored.get(slug)) is None or not entry.complete or entry.read_at is None
        for slug in slugs
    )
    if not present_reads and slugs:
        return MergedRepos(total=0, repos=(), incomplete=True, through=since)
    raw_through = min([*present_reads, now_ts]) if present_reads else now_ts
    if raw_through < since:
        return MergedRepos(total=0, repos=(), incomplete=True, through=since)
    counts: dict[str, int] = {}
    for slug in slugs:
        entry = stored.get(slug)
        if entry is None:
            continue
        merged = sum(
            1
            for item in entry.pulls
            if item.state == "merged"
            and item.merged_at is not None
            and since < item.merged_at <= raw_through
        )
        if merged > 0:
            name = names[slug]
            counts[name] = counts.get(name, 0) + merged
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0].lower(), pair[0]))
    return MergedRepos(
        total=sum(counts.values()),
        repos=tuple(ordered[:TOP_REPOS]),
        incomplete=incomplete,
        through=raw_through,
    )


def job_text_from_row(row: tuple[object, object, object] | None) -> JobText:
    if row is None:
        return JobText(problem=MISSING_REASON_NONE)
    state, finish_outcome, result_text = row
    if state != "succeeded" or finish_outcome != "succeeded":
        return JobText(problem=MISSING_REASON_FAILED)
    if not isinstance(result_text, str):
        return JobText(problem=MISSING_REASON_UNREADABLE)
    stripped = result_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not stripped:
        return JobText(problem=MISSING_REASON_EMPTY)
    return JobText(text=stripped)


def summarize_usage(
    doc: Mapping[str, object],
    *,
    now: datetime,
    incomplete_days: frozenset[str] = frozenset(),
) -> UsageSummary:
    status = doc.get("status")
    zone = doc.get("zone")
    target_day = closed_day(now, zone) if isinstance(zone, str) and zone else None
    if not isinstance(status, str) or status != "ok" or target_day is None:
        return UsageSummary(str(status or "unreadable"), day=target_day)
    days = doc.get("days")
    if not isinstance(days, list) or target_day not in days:
        return UsageSummary("stale", day=target_day)
    raw_rows = doc.get("rows")
    raw_coverage = doc.get("coverage")
    if not isinstance(raw_rows, list) or not isinstance(raw_coverage, list):
        return UsageSummary("unreadable", day=target_day)
    day_rows = [r for r in raw_rows if isinstance(r, dict) and r.get("day") == target_day]
    coverage_incomplete = any(
        isinstance(c, dict) and c.get("day") == target_day and not bool(c.get("complete"))
        for c in raw_coverage
    )
    attr_incomplete = target_day in incomplete_days
    buckets: dict[str, _GroupBucket] = {}
    all_costs: list[float] = []
    any_partial = False
    for row in day_rows:
        raw_group = row.get("group")
        group = raw_group if isinstance(raw_group, str) and raw_group else UNATTRIBUTED
        bucket = buckets.setdefault(group, _GroupBucket())
        row_tokens = sum(cast(int, row.get(key, 0)) for key in TOKEN_KEYS)
        bucket.tokens += row_tokens
        cost = row.get("cost")
        cost_partial = bool(row.get("cost_partial"))
        if isinstance(cost, int | float) and not isinstance(cost, bool) and math.isfinite(cost):
            value = float(cost)
            if bucket.costs is None:
                bucket.costs = []
            bucket.costs.append(value)
            all_costs.append(value)
        elif row_tokens > 0:
            bucket.cost_partial = True
            any_partial = True
        if cost_partial:
            bucket.cost_partial = True
            any_partial = True
    groups = [
        GroupUsage(
            group=name,
            tokens=bucket.tokens,
            cost=math.fsum(bucket.costs) if bucket.costs is not None else None,
            cost_partial=bucket.cost_partial,
        )
        for name, bucket in buckets.items()
    ]
    groups.sort(
        key=lambda g: (
            -(g.cost if g.cost is not None else -1.0),
            -g.tokens,
            g.group.lower(),
            g.group,
        )
    )
    total_tokens = sum(g.tokens for g in groups)
    total_cost = math.fsum(all_costs) if all_costs else None
    return UsageSummary(
        status="ok",
        day=target_day,
        incomplete=coverage_incomplete or attr_incomplete or any_partial,
        total_tokens=total_tokens,
        total_cost=total_cost,
        cost_partial=any_partial,
        groups=tuple(groups),
    )


def format_tokens(count: int) -> str:
    if count >= BILLION_CUTOFF:
        return f"{count / 1_000_000_000:.1f}B"
    if count >= MILLION_CUTOFF:
        return f"{count / 1_000_000:.1f}M"
    if count >= THOUSAND_CUTOFF:
        return f"{count / 1_000:.1f}k"
    return str(count)


def format_cost(cost: float | None, tokens: int) -> str:
    if cost is None:
        return "$0.00" if tokens == 0 else "unpriced"
    if 0 < cost < SMALL_COST:
        return "<$0.01"
    return f"${cost:,.2f}"


def _format_usage_value(tokens: int, cost: float | None, *, partial: bool) -> str:
    price = format_cost(cost, tokens)
    if cost is not None and partial:
        price = f"{price} (partial)"
    return f"{format_tokens(tokens)} tokens, {price}"


def _clip_group_name(name: str) -> str:
    cleaned = clean_field(name)
    if len(cleaned) <= MAX_GROUP_NAME_LEN:
        return cleaned
    return cleaned[: MAX_GROUP_NAME_LEN - 1].rstrip() + "…"


def numbers_section(sources: Sources, *, markdown: bool) -> list[str]:
    heading = "## Numbers" if markdown else "Numbers"
    lines = [heading]
    if tasks := sources.tasks:
        if not tasks.readable:
            value = UNREADABLE_TASKS
        elif tasks.asked is not None:
            value = f"{tasks.done} ({tasks.asked} asked for by operator)"
        else:
            value = str(tasks.done)
        lines.append(f"- **Tasks done:** {value}" if markdown else f"Tasks done: {value}")
    if merges := sources.merges:
        if not merges.readable:
            lines.append(
                "- **Merged pull requests by the agents:** unavailable"
                if markdown
                else "Merged pull requests by the agents: unavailable"
            )
        else:
            suffix = " (incomplete)" if merges.incomplete else ""
            lines.append(
                f"- **Merged pull requests by the agents:** {merges.total}{suffix}"
                if markdown
                else f"Merged pull requests by the agents: {merges.total}{suffix}"
            )
            prefix = "  - " if markdown else "- "
            lines.extend(
                f"{prefix}{escape_field(repo, markdown=markdown)}: {count}"
                for repo, count in merges.repos
            )
    if len(lines) == 1:
        lines.append("No counts configured.")
    return lines


def job_text_section(job_text: JobText | None, *, markdown: bool) -> list[str]:
    if job_text is None:
        return []
    if job_text.text is not None:
        cleaned = sanitize_job_text(job_text.text, markdown=markdown)
        if cleaned:
            return [cleaned]
        return [f"Summary text missing ({MISSING_REASON_EMPTY})."]
    reason = job_text.problem or MISSING_REASON_NONE
    return [f"Summary text missing ({reason})."]


def usage_section(
    usage: UsageSummary | None, *, markdown: bool, max_groups: int = MAX_USAGE_GROUPS
) -> list[str]:
    if usage is None:
        return []
    label = f"Usage ({usage.day})" if usage.day else "Usage"
    if usage.status != "ok":
        heading = f"## {label}" if markdown else label
        detail = (
            "missing (not refreshed yet)"
            if usage.status == "stale"
            else "not configured"
            if usage.status == "unconfigured"
            else f"unavailable ({usage.status})"
        )
        return [f"{heading}: {detail}"]
    suffix = ", incomplete" if usage.incomplete else ""
    heading = f"## Usage ({usage.day}{suffix})" if markdown else f"Usage ({usage.day}{suffix})"
    total_text = _format_usage_value(
        usage.total_tokens, usage.total_cost, partial=usage.cost_partial
    )
    total_line = f"**Total:** {total_text}" if markdown else f"Total: {total_text}"
    shown = usage.groups[:max_groups]
    group_lines = [
        (
            f"- **{escape_markdown(_clip_group_name(item.group))}:** "
            f"{_format_usage_value(item.tokens, item.cost, partial=item.cost_partial)}"
        )
        if markdown
        else (
            f"- {_clip_group_name(item.group)}: "
            f"{_format_usage_value(item.tokens, item.cost, partial=item.cost_partial)}"
        )
        for item in shown
    ]
    overflow = len(usage.groups) - len(shown)
    tail = [f"and {overflow} more {'group' if overflow == 1 else 'groups'}"] if overflow > 0 else []
    return [heading, total_line, *group_lines, *tail]


def compose(sources: Sources, now: datetime, *, markdown: bool = False) -> str:
    title = f"# Slime Mold, {now:%A %Y-%m-%d}" if markdown else f"Slime Mold, {now:%A %Y-%m-%d}"
    numbers = numbers_section(sources, markdown=markdown)
    body = job_text_section(sources.job_text, markdown=markdown)

    def render(job_part: list[str], max_groups: int = MAX_USAGE_GROUPS) -> str:
        sections = [
            [title],
            numbers,
            job_part,
            usage_section(sources.usage, markdown=markdown, max_groups=max_groups),
        ]
        return "\n\n".join("\n".join(part) for part in sections if part)

    text = render(body)
    if (
        len(text) > MESSAGE_LIMIT
        and sources.job_text is not None
        and sources.job_text.text is not None
        and body
    ):
        overhead = len(render(["X"])) - 1
        budget = MESSAGE_LIMIT - overhead
        cut = (
            truncate_lines(body[0], budget, close_fences=markdown)
            if budget >= MIN_TRUNCATE_BUDGET
            else ""
        )
        if cut:
            fitted = render([cut])
            if len(fitted) <= MESSAGE_LIMIT:
                return fitted
        body = [f"Summary text missing ({MISSING_REASON_MESSAGE_LIMIT})."]
        text = render(body)
    if len(text) > MESSAGE_LIMIT and sources.usage is not None and sources.usage.groups:
        for count in range(min(MAX_USAGE_GROUPS, len(sources.usage.groups)) - 1, -1, -1):
            candidate = render(body, max_groups=count)
            if len(candidate) <= MESSAGE_LIMIT:
                return candidate
        text = render(body, max_groups=0)
    if len(text) > MESSAGE_LIMIT:
        return truncate_lines(text, MESSAGE_LIMIT, close_fences=markdown)
    return text


def draft(
    settings: DigestSettings,
    progress: Progress | None,
    sources: Sources,
    now: datetime,
    *,
    force: bool = False,
) -> Progress:
    base = progress if progress is not None else Progress(None, {})
    if not force and not due(settings, base, now):
        return base
    text = compose(sources, now, markdown=settings.markdown)
    batch = sources.tasks.batch if sources.tasks is not None else None
    merges_at = (
        sources.merges.through
        if sources.merges is not None
        and sources.merges.readable
        and sources.merges.through is not None
        else base.merges_at
        if base.merges_at is not None or sources.merges is None
        else digest_since(base, now)
    )
    return Progress(
        base.sent,
        {},
        Pending(
            f"{now:%Y-%m-%d}",
            settings.room,
            text,
            {},
            batch,
            markdown=settings.markdown,
            drafted_at=int(now.timestamp()),
            merges_at=merges_at,
        ),
        last_at=base.last_at,
        merges_at=base.merges_at,
    )
