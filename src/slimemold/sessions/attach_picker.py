import codecs
import os
import select
import signal
import termios
import threading
import tty
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Protocol

ESC = "\x1b"
CHROME = 3
DEFAULT_SIZE = (80, 24)
ESCAPE_WAIT = 0.1
SIZE_POLL = 0.25
READ_BYTES = 4096
POINTER, BLANK = "> ", "  "
HINT = "Up/Down move, Enter choose, Esc leave"
ENTER_SCREEN = "\x1b[?1049h\x1b[?7l"
LEAVE_SCREEN = "\x1b[?7h\x1b[?1049l"
ZERO_WIDTH = frozenset(("Mn", "Me", "Cf"))
CSI_PARAMS = frozenset("0123456789:;<=>?")
CSI_INTERMEDIATES = frozenset(" !\"#$%&'()*+,-./")


class Tty(Protocol):
    def isatty(self) -> bool: ...


class Key(Enum):
    UP = auto()
    DOWN = auto()
    PAGE_UP = auto()
    PAGE_DOWN = auto()
    HOME = auto()
    END = auto()
    ENTER = auto()
    LEAVE = auto()
    BACKSPACE = auto()
    CLEAR = auto()


class Outcome(Enum):
    OPEN = auto()
    CHOSEN = auto()
    LEFT = auto()


@dataclass(frozen=True)
class Item:
    key: int
    name: str
    line: str


@dataclass(frozen=True)
class State:
    query: str = ""
    cursor: int = 0
    top: int = 0
    outcome: Outcome = Outcome.OPEN


@dataclass(frozen=True)
class Screen:
    lines: tuple[str, ...]
    selected: int | None
    column: int


CSI_KEYS = {"A": Key.UP, "B": Key.DOWN, "H": Key.HOME, "F": Key.END}
TILDE_KEYS = {
    "1": Key.HOME,
    "7": Key.HOME,
    "4": Key.END,
    "8": Key.END,
    "5": Key.PAGE_UP,
    "6": Key.PAGE_DOWN,
}
CONTROL_KEYS = {
    "\x03": Key.LEAVE,
    "\r": Key.ENTER,
    "\n": Key.ENTER,
    "\x7f": Key.BACKSPACE,
    "\x08": Key.BACKSPACE,
    "\x0e": Key.DOWN,
    "\x10": Key.UP,
    "\x15": Key.CLEAR,
}


MOVES: Mapping[Key, Callable[[int, int, int], int]] = {
    Key.UP: lambda cursor, count, page: cursor - 1,
    Key.DOWN: lambda cursor, count, page: cursor + 1,
    Key.PAGE_UP: lambda cursor, count, page: cursor - page,
    Key.PAGE_DOWN: lambda cursor, count, page: cursor + page,
    Key.HOME: lambda cursor, count, page: 0,
    Key.END: lambda cursor, count, page: count - 1,
}
EDITS: Mapping[Key, Callable[[str], str]] = {
    Key.BACKSPACE: lambda query: query[:-1],
    Key.CLEAR: lambda query: "",
}


def usable(env: Mapping[str, str], stdin: Tty, stdout: Tty) -> bool:
    return stdin.isatty() and stdout.isatty() and env.get("TERM", "") not in ("", "dumb")


def rank(query: str, name: str) -> int | None:
    wanted, text = query.casefold(), name.casefold()
    if wanted == text:
        return 0
    if text.startswith(wanted):
        return 1
    if wanted in text:
        return 2
    letters = iter(text)
    return 3 if all(char in letters for char in wanted) else None


def filtered(query: str, items: Sequence[Item]) -> list[Item]:
    if not query:
        return list(items)
    ranked = [(found, item) for item in items if (found := rank(query, item.name)) is not None]
    return [item for _, item in sorted(ranked, key=lambda pair: pair[0])]


def page_size(height: int) -> int:
    return height - CHROME if height > CHROME else max(1, height - 1)


def fit(state: State, count: int, page: int) -> State:
    cursor = max(0, min(state.cursor, count - 1))
    top = cursor if cursor < state.top else max(state.top, cursor - page + 1)
    return replace(state, cursor=cursor, top=max(0, min(top, count - page)))


def step(state: State, key: Key | str, items: Sequence[Item], page: int) -> State:
    if state.outcome is not Outcome.OPEN:
        return state
    count = len(filtered(state.query, items))
    if isinstance(key, str):
        return retyped(state, state.query + key, items, page)
    if key in MOVES:
        return fit(replace(state, cursor=MOVES[key](state.cursor, count, page)), count, page)
    if key in EDITS:
        return retyped(state, EDITS[key](state.query), items, page)
    if key is Key.LEAVE:
        return replace(state, outcome=Outcome.LEFT)
    return replace(state, outcome=Outcome.CHOSEN) if count else state


def retyped(state: State, query: str, items: Sequence[Item], page: int) -> State:
    return fit(replace(state, query=query, cursor=0, top=0), len(filtered(query, items)), page)


def plain(char: str) -> Key | str | None:
    if char in CONTROL_KEYS:
        return CONTROL_KEYS[char]
    return char if char.isprintable() else None


def csi(rest: str) -> tuple[Key | None, int] | None:
    at = 1
    while at < len(rest) and rest[at] in CSI_PARAMS:
        at += 1
    params = rest[1:at]
    while at < len(rest) and rest[at] in CSI_INTERMEDIATES:
        at += 1
    if at >= len(rest):
        return None
    final = rest[at]
    if not "@" <= final <= "~":
        return None, 2
    key = TILDE_KEYS.get(params.partition(";")[0]) if final == "~" else CSI_KEYS.get(final)
    return key, at + 2


def escape(data: str) -> tuple[Key | None, int] | None:
    rest = data[1:]
    if not rest:
        return None
    if rest[0] == "O":
        return (CSI_KEYS.get(rest[1]), 3) if len(rest) > 1 else None
    if rest[0] == "[":
        return csi(rest)
    if rest[0] == ESC:
        return Key.LEAVE, 1
    return (Key.LEAVE, 2) if rest[0] == "\x03" else (None, 2)


def parse(data: str, *, final: bool) -> tuple[list[Key | str], str]:
    keys: list[Key | str] = []
    at = 0
    while at < len(data):
        if data[at] != ESC:
            if (key := plain(data[at])) is not None:
                keys.append(key)
            at += 1
            continue
        found = escape(data[at:])
        if found is None:
            if not final:
                return keys, data[at:]
            if data[at:] == ESC:
                keys.append(Key.LEAVE)
            return keys, ""
        key, length = found
        if key is not None:
            keys.append(key)
        at += length
    return keys, ""


def cell_width(char: str) -> int:
    if unicodedata.category(char) in ZERO_WIDTH:
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def clip(text: str, room: int) -> str:
    used, kept = 0, []
    for char in text:
        used += cell_width(char)
        if used > room:
            break
        kept.append(char)
    return "".join(kept)


def padded(text: str, room: int) -> str:
    return text + " " * (room - sum(map(cell_width, text)))


def render(state: State, items: Sequence[Item], head: str, width: int, height: int) -> Screen:
    room = max(0, width - 1)
    matches = filtered(state.query, items)
    page = page_size(height)
    framed = height > CHROME
    window = matches[state.top : state.top + (page if height > 1 else 0)]
    prompt = clip(f"> {state.query}", room)
    rows = [
        (POINTER if state.top + n == state.cursor else BLANK) + item.line
        for n, item in enumerate(window)
    ]
    start = 2 if framed else 1
    selected = state.cursor - state.top + start if window else None
    lines = [prompt, *([BLANK + head] if framed else []), *rows]
    lines = [clip(line, room) for line in lines]
    if selected is not None:
        lines[selected] = padded(lines[selected], room)
    if framed:
        count = f"{len(matches)} of {len(items)}"
        if matches and len(window) < len(matches):
            count += f", showing {state.top + 1}-{state.top + len(window)}"
        footer = f"{count}  {HINT}" if matches else f"nothing matches ({len(items)} sessions)"
        lines = [*lines, *[""] * (page - len(rows)), clip(footer, room)]
    return Screen(tuple(lines), selected, sum(map(cell_width, prompt)))


def paint(screen: Screen, height: int) -> str:
    drawn = [
        f"\x1b[{number};1H"
        + (f"\x1b[7m{line}\x1b[0m" if number - 1 == screen.selected else line)
        + "\x1b[K"
        for number, line in enumerate(screen.lines, 1)
    ]
    below = [f"\x1b[{len(screen.lines) + 1};1H\x1b[J"] if len(screen.lines) < height else []
    return "".join([*drawn, *below, f"\x1b[1;{screen.column + 1}H"])


def terminal_size(fd: int) -> tuple[int, int]:
    try:
        columns, lines = os.get_terminal_size(fd)
    except OSError:
        return DEFAULT_SIZE
    return (columns, lines) if columns > 0 and lines > 0 else DEFAULT_SIZE


def interact(
    items: Sequence[Item],
    head: str,
    fd_in: int,
    fd_out: int,
    size: Callable[[], tuple[int, int]],
) -> Item | None:
    state = State()
    decoder = codecs.getincrementaldecoder("utf-8")("ignore")
    pending, painted = "", ""
    while state.outcome is Outcome.OPEN:
        width, height = size()
        state = fit(state, len(filtered(state.query, items)), page_size(height))
        frame = paint(render(state, items, head, width, height), height)
        if frame != painted:
            write_all(fd_out, frame.encode())
            painted = frame
        ready, _, _ = select.select([fd_in], [], [], ESCAPE_WAIT if pending else SIZE_POLL)
        if ready:
            try:
                data = os.read(fd_in, READ_BYTES)
            except OSError:
                return None
            if not data:
                return None
            pending += decoder.decode(data)
        elif not pending:
            continue
        keys, pending = parse(pending, final=not ready)
        for key in keys:
            state = step(state, key, items, page_size(height))
    return filtered(state.query, items)[state.cursor] if state.outcome is Outcome.CHOSEN else None


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def raise_exit(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


def pick(
    items: Sequence[Item],
    head: str,
    fd_in: int,
    fd_out: int,
    size: Callable[[], tuple[int, int]] | None = None,
) -> Item | None:
    try:
        saved = termios.tcgetattr(fd_in)
    except termios.error as exc:
        raise OSError(f"the terminal cannot be read: {exc}") from exc
    measure = size or (lambda: terminal_size(fd_out))
    ending = (
        {signum: signal.signal(signum, raise_exit) for signum in (signal.SIGTERM, signal.SIGHUP)}
        if threading.current_thread() is threading.main_thread()
        else {}
    )
    try:
        try:
            tty.setraw(fd_in)
        except termios.error as exc:
            raise OSError(f"the terminal cannot be set up: {exc}") from exc
        try:
            write_all(fd_out, ENTER_SCREEN.encode())
            return interact(items, head, fd_in, fd_out, measure)
        except KeyboardInterrupt:
            return None
        finally:
            with suppress(OSError):
                write_all(fd_out, LEAVE_SCREEN.encode())
    finally:
        with suppress(termios.error):
            termios.tcsetattr(fd_in, termios.TCSADRAIN, saved)
        for signum, handler in ending.items():
            signal.signal(signum, handler)
