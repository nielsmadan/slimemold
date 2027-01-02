import re
from collections import Counter
from collections.abc import Mapping, Sequence

UNSORTED = "not sorted"
MAX_KINDS = 10
MAX_LABEL_LEN = 64
LINE_WORDS = 2
BLOCK = re.compile(
    r"^[^\S\n]*(?P<fence>`{3,}|~{3,})[ \t]*kinds[ \t]*\n"
    r"(?P<lines>.*?)"
    r"(?:^[^\S\n]*(?P=fence)[`~]*[ \t]*(?:\n|\Z)|\Z)",
    re.MULTILINE | re.DOTALL,
)

Kinds = tuple[tuple[str, str], ...]


def parse_kinds(data: object) -> Kinds:
    if not isinstance(data, dict):
        raise TypeError("expected a table of names and labels")
    if len(data) > MAX_KINDS:
        raise ValueError(f"expected at most {MAX_KINDS} kinds")
    for name, label in data.items():
        if not name or not name.isprintable() or any(ch.isspace() for ch in name):
            raise ValueError("expected names without spaces")
        if (
            not isinstance(label, str)
            or not label.strip()
            or not label.isprintable()
            or len(label) > MAX_LABEL_LEN
        ):
            raise ValueError(f"{name}: expected a label of 1 to {MAX_LABEL_LEN} characters")
    return tuple(data.items())


def split_result(text: str) -> tuple[str, Mapping[str, str | None] | None]:
    """Take the kinds blocks out of a job result; a key with two kinds maps to None."""
    blocks = [match["lines"] for match in BLOCK.finditer(text)]
    if not blocks:
        return text, None
    found: dict[str, str | None] = {}
    for line in "\n".join(blocks).split("\n"):
        words = line.split()
        if len(words) != LINE_WORDS:
            continue
        key, kind = words
        found[key] = kind if found.get(key, kind) == kind else None
    return BLOCK.sub("", text).strip(), found


def count_kinds(
    kinds: Kinds, keys: Sequence[str], sorting: Mapping[str, str | None] | None
) -> tuple[tuple[str, int], ...]:
    if not kinds or sorting is None:
        return ()
    names = {name for name, _ in kinds}
    counts = Counter(kind if (kind := sorting.get(key)) in names else None for key in keys)
    if counts[None] == len(keys):
        return ()
    rows = [(label, counts[name]) for name, label in kinds] + [(UNSORTED, counts[None])]
    return tuple((label, count) for label, count in rows if count)
