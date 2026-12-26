import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path

from slimemold.reviews.poll import ReviewAnswers, Settings, Snapshot, slug
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import required_string

CONFIG = "reviewed-merges.toml"
LIST = "reviewed-merges.json"
SEEN = "reviewed-merges"
PREFIX = 8192
MAX_LABEL = 64
MARK = r"^(?:✅|⚠️) +\*\*"
MIDDLE = ("What", "Why", "Review", "Findings", "QA")
BLOCK_END = r"[^\n]*+(?=\n[ \t]*+(?:\n|\Z)|\Z)"


def load_label(path: Path) -> str | None:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    label = required_string(data, "maintainer_label")
    if data.keys() != {"maintainer_label"} or label != label.strip() or len(label) > MAX_LABEL:
        raise ValueError(f"{path}: expected only maintainer_label (1-64 printable characters)")
    return label


def summary(body: object, label: str) -> tuple[ReviewAnswers, str, str | None] | None:
    if not isinstance(body, str):
        return None
    prefix = body[: PREFIX + 1].encode("utf-8", errors="replace")
    text = prefix[:PREFIX].decode("utf-8", errors="ignore")
    if len(prefix) > PREFIX:
        text += "…"  # A cut in the middle of an answer is not a word boundary.
    text = text.replace("\r\n", "\n")
    first = MARK + re.escape(f"For {label}") + answer("first")
    seven = (
        first,
        *(MARK + name + r":\*\*" for name in MIDDLE),
        MARK + "Look closer" + answer("last"),
    )
    three = (first, MARK + r"What:\*\*", MARK + r"Checked:\*\*" + BLOCK_END)
    match = opening(seven, text) or opening(three, text)
    if match is None:
        return None
    last, last_line = (match.groupdict().get(name) for name in ("last", "last_line"))
    found = ReviewAnswers(match["first"] == "Yes", None if last is None else last == "Yes")
    return found, written(match["first_line"]), None if last_line is None else written(last_line)


def opening(rows: Sequence[str], text: str) -> re.Match[str] | None:
    return re.match(r"\A## Reviewed\n\n" + r"[^\n]*\n".join(rows), text, re.MULTILINE)


def answer(name: str) -> str:
    return rf":\*\* +(?P<{name}_line>(?P<{name}>Yes|No)(?=[ \t\\]|$)[^\n]*+)"


def answers(body: object, label: str) -> ReviewAnswers | None:
    found = summary(body, label)
    return found[0] if found else None


def written(line: str) -> str:
    return line.strip().removesuffix("\\").rstrip()


@dataclass(frozen=True)
class Item:
    number: int
    day: str
    unreadable: bool

    def ref(self, repo: str) -> str:
        return f"{repo}#{self.number}"


@dataclass(frozen=True)
class Repository:
    label: str
    through: str
    waiting: tuple[Item, ...]


def valid_cursor(value: str) -> bool:
    try:
        return (
            value.endswith("Z")
            and datetime.fromisoformat(value).strftime("%Y-%m-%dT%H:%M:%SZ") == value
        )
    except ValueError:
        return False


def load(path: Path) -> dict[str, Repository]:
    try:
        data = json.loads(path.read_bytes())
        result = {}
        for repo, record in data.items():
            label = required_string(record, "label")
            through = record["through"]
            if not isinstance(through, str) or (through and not valid_cursor(through)):
                raise ValueError
            if not isinstance(record["waiting"], list):
                raise TypeError
            items = tuple(Item(**row) for row in record["waiting"])
            if len({i.number for i in items}) != len(items) or not all(
                type(i.number) is int
                and i.number > 0
                and type(i.unreadable) is bool
                and date.fromisoformat(i.day).isoformat() == i.day
                for i in items
            ):
                raise ValueError
            result[slug(repo)] = Repository(label, through, items)
        return result
    except FileNotFoundError:
        return {}
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError(f"{path}: unreadable reviewed merge list") from None


def refresh(  # noqa: PLR0913
    path: Path,
    settings: Settings,
    snapshots: Mapping[str, Snapshot],
    previous: Mapping[str, str],
    reported: Sequence[str],
    *,
    label: str,
) -> None:
    existing = load(path)
    done = set(reported)
    result = {}
    for repo in settings.repos:
        name = repo.slug
        record = existing.get(name)
        snapshot = snapshots.get(name)
        waiting = (
            ()
            if record is None
            else tuple(
                i if record.label == label else replace(i, unreadable=True)
                for i in record.waiting
                if i.ref(name) not in done
            )
        )
        if snapshot is None or snapshot.merges_cut:
            if record is not None:
                result[name] = Repository(label, record.through, waiting)
            continue
        after = max(record.through if record else "", previous.get(name, ""))
        fresh = [
            Item(m.number, m.at[:10], m.answers is None)
            for m in snapshot.merges
            if record is not None
            and name in previous
            and m.at > after
            and m.author == settings.dev
            and (
                m.answers is None
                or (not m.answers.maintainer and m.answers.look_closer is not False)
            )
        ]
        by_number = {i.number: i for i in (*waiting, *fresh)}
        through = max([after, *(m.at for m in snapshot.merges)])
        if (through and not valid_cursor(through)) or any(
            i.number <= 0 or date.fromisoformat(i.day).isoformat() != i.day for i in fresh
        ):
            raise ValueError("invalid merge date or number")
        result[name] = Repository(label, through, tuple(by_number.values()))
    if existing != result:
        replace_file(path, json.dumps({name: asdict(record) for name, record in result.items()}))
