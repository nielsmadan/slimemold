import re
import tomllib
from pathlib import Path

from slimemold.reviews.poll import ReviewAnswers
from slimemold.runtime.layout import required_string

CONFIG = "reviewed-merges.toml"
PREFIX = 8192
MAX_LABEL = 64
MARK = r"(?:✅|⚠️) +\*\*"
CLOSER = "Look closer"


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
    rows = text.replace("\r\n", "\n").split("\n")
    if rows[:2] != ["## Reviewed", ""] or not rows[2:]:
        return None
    first = re.match(MARK + re.escape(f"For {label}") + answer("first"), rows[2])
    if first is None:
        return None
    last: str | None = None
    last_line: str | None = None
    for row in rows[3:]:
        if not row.strip(" \t"):
            break
        closer = re.match(MARK + CLOSER + answer("last"), row)
        if closer is not None:
            last, last_line = closer["last"], closer["last_line"]
            break
        if re.match(MARK + CLOSER + r":\*\*", row) is not None:
            return None
    found = ReviewAnswers(first["first"] == "Yes", None if last is None else last == "Yes")
    return found, written(first["first_line"]), None if last_line is None else written(last_line)


def answer(name: str) -> str:
    return rf":\*\* +(?P<{name}_line>(?P<{name}>Yes|No)(?=[ \t\\]|$)[^\n]*+)"


def written(line: str) -> str:
    return line.strip().removesuffix("\\").rstrip()
