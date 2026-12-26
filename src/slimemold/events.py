import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass

Recorder = Callable[[Mapping[str, object], str | None], None]
CYCLE_FORCED = "cycle-forced"
STATE_DAMAGED = "state-file-damaged"


def printable(text: object) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


def stamp(event: Mapping[str, object], at: float) -> dict[str, object]:
    return {**event, "at": int(at)}


def render(event: Mapping[str, object], at: float) -> str:
    return json.dumps(stamp(event, at))


def discard(event: Mapping[str, object], trigger_id: str | None) -> None:
    return None


@dataclass(frozen=True)
class Sink:
    emit: Callable[[str], None] = print
    record: Recorder = discard

    def write(self, event: Mapping[str, object], trigger_id: str | None = None) -> None:
        self.record(event, trigger_id)
        self.emit(json.dumps(event))


STDOUT = Sink()
