import json
import re
import tomllib
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from pathlib import Path

from slimemold.reviews import claims
from slimemold.reviews.poll import Repo, Settings
from slimemold.reviews.pull_list import OPEN, Entry, Facts, Item, Marks, plain, unknown_facts
from slimemold.runtime.files import replace_file
from slimemold.runtime.layout import valid_name

CONFIG = "stale-pulls.toml"
NAME = "parked.json"
LOCK = "parked.lock"
VERSION = 1
DAY = 86400
REASON_LIMIT = 200
SLUG = re.compile(r"[a-z0-9_.-]+/[a-z0-9_.-]+")
NUMBER = re.compile(r"[1-9][0-9]{0,8}")


def parse_quiet_days(text: str) -> int:
    data = tomllib.loads(text)
    days = data.get("quiet_days")
    if data.keys() != {"quiet_days"} or type(days) is not int or days < 1:
        raise ValueError("expected only quiet_days, a whole number of at least 1")
    return days


def load_quiet_days(path: Path) -> int | None:
    try:
        return parse_quiet_days(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


@dataclass(frozen=True)
class Parked:
    reason: str
    at: int
    by: str


Store = Mapping[str, Mapping[int, Parked]]


def parked_of(value: object) -> Parked:
    if not isinstance(value, dict) or value.keys() != {"reason", "at", "by"}:
        raise TypeError("unexpected shape")
    reason, at, by = value["reason"], value["at"], value["by"]
    if (
        not isinstance(reason, str)
        or not reason
        or plain(reason, REASON_LIMIT) != reason
        or type(at) is not int
        or at < 0
        or not isinstance(by, str)
        or not valid_name(by)
    ):
        raise ValueError("unexpected value")
    return Parked(reason, at, by)


def decode_rows[T](
    repos: Mapping[str, Mapping[str, object]], row_of: Callable[[object], T]
) -> dict[str, dict[int, T]]:
    if not all(
        SLUG.fullmatch(slug) and all(NUMBER.fullmatch(number) for number in pulls)
        for slug, pulls in repos.items()
    ):
        raise ValueError("unexpected pull request")
    return {
        slug: {int(number): row_of(value) for number, value in pulls.items()}
        for slug, pulls in repos.items()
    }


def encode_rows(rows: Mapping[str, Mapping[int, object]]) -> dict[str, object]:
    return {
        slug: {str(number): dict(vars(pulls[number])) for number in sorted(pulls)}
        for slug, pulls in rows.items()
        if pulls
    }


def decode(data: object) -> dict[str, dict[int, Parked]]:
    if (
        not isinstance(data, dict)
        or data.keys() != {"version", "repos"}
        or type(data["version"]) is not int
        or data["version"] != VERSION
    ):
        raise ValueError("unexpected version")
    return decode_rows(data["repos"], parked_of)


def load(path: Path) -> dict[str, dict[int, Parked]]:
    try:
        return decode(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise ValueError(
            f"{path}: unreadable parked pull requests; nothing changed and the file left alone"
        ) from None


def encode(held: Store) -> dict[str, object]:
    return {"version": VERSION, "repos": encode_rows(held)}


def save(path: Path, held: Store) -> None:
    if not any(held.values()):
        path.unlink(missing_ok=True)
        return
    replace_file(path, json.dumps(encode(held), sort_keys=True) + "\n")


def locked(directory: Path, *, wait: bool = True) -> AbstractContextManager[None]:
    return claims.locked(directory, wait=wait, name=LOCK)


def reason_text(given: str) -> str:
    text = plain(given, REASON_LIMIT)
    if not text:
        raise ValueError("expected a reason that says what the pull request waits for")
    return text


def find(held: Store, slug: str, number: int) -> Parked | None:
    return held.get(slug.lower(), {}).get(number)


def without_parked(held: Store, slug: str, number: int) -> Store:
    if find(held, slug, number) is None:
        return held
    left = {n: parked for n, parked in held.get(slug.lower(), {}).items() if n != number}
    return {**held, slug.lower(): left}


def with_parked(held: Store, slug: str, number: int, parked: Parked) -> Store:
    before = find(held, slug, number)
    if before is not None and (before.reason, before.by) == (parked.reason, parked.by):
        return held
    return {**held, slug.lower(): {**held.get(slug.lower(), {}), number: parked}}


def listed_open(stored: Mapping[str, Entry], repo: Repo, number: int) -> bool:
    found = stored.get(repo.slug)
    return found is not None and any(p.number == number and p.state in OPEN for p in found.pulls)


def still_open(found: Entry | None, number: int) -> bool:
    if found is None:
        return True
    row = next((p for p in found.pulls if p.number == number), None)
    return row.state in OPEN if row is not None else not found.complete


def remaining[T](
    held: Mapping[str, Mapping[int, T]], settings: Settings, stored: Mapping[str, Entry]
) -> Mapping[str, Mapping[int, T]]:
    slugs = {repo.slug.lower(): repo.slug for repo in settings.repos}
    return {
        slug: {
            number: kept
            for number, kept in pulls.items()
            if still_open(stored.get(slugs[slug]), number)
        }
        for slug, pulls in held.items()
        if slug in slugs
    }


def quiet(days: int, found: Entry, item: Item) -> bool:
    if item.state not in OPEN or found.read_at is None:
        return False
    return found.read_at - item.updated_at >= days * DAY


def stale(days: int, found: Entry, item: Item, parked: Parked | None) -> bool:
    return quiet(days, found, item) and parked is None and item.waiting_for.kind != "maintainer"


def days_quiet(found: Entry, item: Item) -> int:
    return max(0, (found.read_at or 0) - item.updated_at) // DAY


@dataclass(frozen=True)
class Standing:
    repo: str
    number: int
    days: int
    agent: str | None
    read_at: int
    reason: str | None = None


def standing(
    settings: Settings, stored: Mapping[str, Entry], held: Store, quiet_days: int
) -> tuple[Standing, ...]:
    rows: list[tuple[bool, int, Standing]] = []
    for repo in settings.repos:
        found = stored.get(repo.slug, Entry(None, False, ()))
        for item in found.pulls:
            parked = find(held, repo.slug, item.number)
            if item.state in OPEN and (parked or stale(quiet_days, found, item, parked)):
                row = Standing(
                    repo.slug,
                    item.number,
                    days_quiet(found, item),
                    item.agent,
                    found.read_at or 0,
                    None if parked is None else parked.reason,
                )
                rows.append((parked is not None, item.updated_at, row))
    return tuple(
        row for *_, row in sorted(rows, key=lambda r: (r[0], r[1], r[2].repo, r[2].number))
    )


def facts(*, rule: Path, store: Path) -> tuple[Facts, list[str]]:
    try:
        days = load_quiet_days(rule)
        held = {} if days is None else load(store)
    except (ValueError, OSError) as exc:
        return unknown_facts, [plain(str(exc))]
    if days is None:
        return unknown_facts, []

    def known(slug: str, found: Entry, item: Item) -> Marks:
        parked = find(held, slug, item.number)
        return {
            "stale": stale(days, found, item, parked),
            "parked": None if parked is None else asdict(parked),
        }

    return known, []
