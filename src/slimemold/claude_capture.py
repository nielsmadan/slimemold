import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from slimemold import session_capture, terminal
from slimemold.session_capture import (
    Capture,
    Cut,
    Harness,
    Live,
    Reason,
    Refused,
    inside,
)

MAX_BYTES = 128 * 1024 * 1024
THINKING = ("thinking", "redacted_thinking")
TRANSCRIPT_MESSAGE = "the session has no usable transcript in the Claude home"


def transcript_path(live: Live, home: Path) -> Path:
    name = f"{live.session_id}.jsonl"
    reported = live.transcript
    if reported is None:
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    try:
        path = reported.resolve(strict=True)
        if not (
            reported.is_absolute()
            and reported.name == name == path.name
            and inside(path, home)
            and stat.S_ISREG(os.lstat(path).st_mode)
        ):
            raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE)
    except (OSError, ValueError):
        raise Refused(Reason.TRANSCRIPT_PATH, message=TRANSCRIPT_MESSAGE) from None
    return path


def block_ids(message: terminal.Record, kind: str, key: str) -> set[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return set()
    return {
        value
        for block in content
        if isinstance(block, dict)
        and block.get("type") == kind
        and isinstance(value := block.get(key), str)
    }


# A final message is often a thinking row, then its answer, both already marked end_turn.
def answers(message: terminal.Record) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") not in THINKING for block in content
    )


@dataclass(frozen=True)
class Turn:
    cut: Cut
    unanswered: bool


@dataclass
class Turns:
    ends: dict[str, Turn] = field(default_factory=dict)
    calls: set[str] = field(default_factory=set)

    def follow(self, row: terminal.Record, size: int, sha256: Callable[[], str]) -> None:
        if row.get("isSidechain") is True:
            return
        message = terminal.part(row, "message")
        match row.get("type"):
            case "user":
                self.calls -= block_ids(message, "tool_result", "tool_use_id")
            case "assistant":
                self.calls |= block_ids(message, "tool_use", "id")
                if (turn := terminal.text(message, "id")) is None:
                    return
                # Re-inserting keeps the dict ordered by where each message ends.
                self.ends.pop(turn, None)
                if message.get("stop_reason") == "end_turn" and answers(message):
                    through = terminal.text(row, "timestamp")
                    self.ends[turn] = Turn(Cut(size, sha256(), through), bool(self.calls))

    def cut(self) -> Cut:
        if not self.ends:
            raise Refused(Reason.NO_COMPLETED_TURN)
        last = next(reversed(self.ends.values()))
        if last.cut.size > MAX_BYTES:
            raise Refused(Reason.TOO_LARGE)
        if last.unanswered:
            raise Refused(Reason.UNANSWERED_TOOL_CALL)
        return last.cut


def capture(  # noqa: PLR0913
    agent: str,
    parent: Path,
    homes: Mapping[str, Path],
    *,
    env: Mapping[str, str],
    run: terminal.Run,
    allow: Callable[[str, Path], None],
) -> Capture:
    harness = Harness(
        name="claude",
        wrong_harness=Reason.NOT_CLAUDE,
        transcript_message=TRANSCRIPT_MESSAGE,
        require_transcript_path=True,
        max_bytes=MAX_BYTES,
        locate_transcript=transcript_path,
        tracker=lambda _: Turns(),
    )
    return session_capture.capture(agent, parent, homes, harness, env=env, run=run, allow=allow)
