import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from slimemold.providers.provider_record import valid_provider
from slimemold.runtime.files import read_file, replace_file

NAME = "provider-out.engines.json"
LIMIT = 4 * 1024 * 1024
KEPT = 50
# A session that starts this soon after a change may still have been launched from the old entry.
SETTLED = 10

# Since when an agent's Bellhop entry has named which provider; None while it names none or changes.
type Change = tuple[int, str | None]
type History = Mapping[str, Sequence[Change]]


def decode(value: object) -> Change:
    match value:
        case [int(since), None]:
            return since, None
        case [int(since), str(provider)] if valid_provider(provider):
            return since, provider
    raise ValueError("unexpected contents")


def load(directory: Path) -> History:
    try:
        raw = read_file(directory / NAME, LIMIT, private=True)
        data = {} if raw is None else json.loads(raw)
        return {name: list(map(decode, changes)) for name, changes in data.items()}
    except (ValueError, OSError, RecursionError, TypeError, AttributeError):
        return {}


def save(directory: Path, history: History) -> None:
    text = json.dumps({name: changes[-KEPT:] for name, changes in sorted(history.items())})
    replace_file(directory / NAME, text + "\n", durable=True)


@contextmanager
def changing(
    directory: Path, chosen: Mapping[str, str | None], clock: Callable[[], float]
) -> Iterator[None]:
    before = load(directory)
    changed = {
        name: provider
        for name, provider in chosen.items()
        if not before.get(name) or before[name][-1][1] != provider
    }

    def added(history: History, more: Mapping[str, Change]) -> History:
        return {**history, **{name: [*history.get(name, ()), new] for name, new in more.items()}}

    now = int(clock())
    named_so_far = [name for name in changed if not before.get(name) or before[name][-1][1]]
    open_changes = added(before, dict.fromkeys(named_so_far, (now, None)))
    if changed:
        save(directory, open_changes)
    yield
    now = int(clock())
    named = {name: (now, provider) for name, provider in changed.items() if provider is not None}
    if named:
        save(directory, added(open_changes, named))


def provider_at(changes: Sequence[Change], started: float) -> str | None:
    earlier = [change for change in changes if change[0] <= started]
    times = [since for since, _ in changes]
    if times != sorted(times) or not earlier or started <= earlier[-1][0] + SETTLED:
        return None
    return earlier[-1][1]
