import codecs
import os
import pty
import re
import select
import sys
import termios
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from slimemold.sessions import attach_picker

DEADLINE = 5.0
TOKEN = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z])|(.)", re.DOTALL)


def settled(attrs: list[Any]) -> list[Any]:
    return [*attrs[:3], attrs[3] & ~termios.PENDIN, *attrs[4:]]


@dataclass
class Emulator:
    width: int
    height: int
    grid: list[list[str]] = field(default_factory=list)
    reverse: set[tuple[int, int]] = field(default_factory=set)
    row: int = 0
    col: int = 0
    inverse: bool = False
    saved: tuple[list[list[str]], set[tuple[int, int]]] | None = None

    def __post_init__(self) -> None:
        self.grid = self.blank()

    def blank(self) -> list[list[str]]:
        return [[" "] * self.width for _ in range(self.height)]

    def feed(self, text: str) -> None:
        for match in TOKEN.finditer(text):
            params, final, char = match.groups()
            if char is None:
                self.control(params, final)
            elif char == "\r":
                self.col = 0
            elif char == "\n":
                self.line_feed()
            elif char == "\x1b":
                raise AssertionError(f"unparsed escape at {match.start()}")
            else:
                self.put(char)

    def erase_from(self, row: int, col: int) -> None:
        self.grid[row][col:] = [" "] * (self.width - col)
        self.reverse -= {(row, column) for column in range(col, self.width)}

    def put(self, char: str) -> None:
        cells = attach_picker.cell_width(char)
        if cells == 0:
            assert self.col > 0, f"combining character with nothing before it: {char!r}"
            self.grid[self.row][self.col - 1] += char
            return
        assert self.col + cells <= self.width, f"text wrapped past column {self.width}: {char!r}"
        self.grid[self.row][self.col : self.col + cells] = [char, *[""] * (cells - 1)]
        for column in range(self.col, self.col + cells):
            cell = (self.row, column)
            self.reverse.add(cell) if self.inverse else self.reverse.discard(cell)
        self.col += cells

    def line_feed(self) -> None:
        if self.row + 1 == self.height:
            self.grid = [*self.grid[1:], [" "] * self.width]
            self.reverse = {(row - 1, col) for row, col in self.reverse if row > 0}
        else:
            self.row += 1

    def control(self, params: str, final: str) -> None:
        numbers = [int(part) for part in params.split(";") if part.isdigit()]
        match final, params:
            case "H", _:
                self.row = min(self.height, (numbers or [1])[0]) - 1
                self.col = min(self.width - 1, [*numbers, 1, 1][1] - 1)
            case "K", _:
                self.erase_from(self.row, min(self.col, self.width - 1))
            case "J", _:
                self.erase_from(self.row, min(self.col, self.width - 1))
                for row in range(self.row + 1, self.height):
                    self.erase_from(row, 0)
            case "m", "7":
                self.inverse = True
            case "m", _:
                self.inverse = False
            case "h", "?1049":
                self.saved = ([list(line) for line in self.grid], set(self.reverse))
                self.grid, self.reverse = self.blank(), set()
            case "l", "?1049":
                assert self.saved is not None
                self.grid, self.reverse = self.saved
                self.saved = None
            case "h" | "l", "?7":
                pass
            case _:
                raise AssertionError(f"unknown sequence {params!r} {final!r}")

    def reversed_rows(self) -> set[int]:
        return {row for row, _ in self.reverse}

    def lines(self) -> list[str]:
        return ["".join(line).rstrip() for line in self.grid]

    def text(self) -> str:
        return "\n".join(self.lines()).rstrip()


class Driver:
    def __init__(self, work: Callable[[int], object], width: int = 60, height: int = 12) -> None:
        self.master, self.slave = pty.openpty()
        self.size = (width, height)
        self.before = termios.tcgetattr(self.slave)
        self.output = b""
        self.unfed = ""
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.result: object = None
        self.error: BaseException | None = None
        self.screen = Emulator(width, height)
        self.thread = threading.Thread(target=self.run, args=(work,), daemon=True)
        self.thread.start()

    def run(self, work: Callable[[int], object]) -> None:
        try:
            self.result = work(self.slave)
        except BaseException as exc:  # noqa: BLE001
            self.error = exc

    def pump(self, wait: float = 0.05) -> bool:
        ready, _, _ = select.select([self.master], [], [], wait)
        if ready:
            data = os.read(self.master, 65536)
            self.output += data
            self.unfed += self.decoder.decode(data)
            cut = re.search(r"\x1b(\[[0-9;?]*)?$", self.unfed)
            ready_text = self.unfed[: cut.start()] if cut else self.unfed
            self.unfed = self.unfed[len(ready_text) :]
            self.screen.feed(ready_text)
        return bool(ready)

    def until(self, check: Callable[[], bool]) -> None:
        deadline = time.monotonic() + DEADLINE
        while not check():
            assert self.error is None, f"the work failed: {self.error!r}"
            assert time.monotonic() < deadline, f"timed out; screen:\n{self.screen.text()}"
            self.pump()

    def seen(self, text: str) -> None:
        self.until(lambda: text in self.screen.text())

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def finish(self) -> object:
        deadline = time.monotonic() + DEADLINE
        while self.thread.is_alive():
            assert time.monotonic() < deadline, f"timed out; screen:\n{self.screen.text()}"
            self.pump()
        while self.pump(0.1):
            assert time.monotonic() < deadline, "the output does not end"
        if self.error is not None:
            raise self.error
        return self.result

    def restored(self) -> bool:
        return settled(termios.tcgetattr(self.slave)) == settled(self.before)

    def close(self) -> None:
        os.close(self.master)
        os.close(self.slave)


@contextmanager
def terminal_on(monkeypatch: pytest.MonkeyPatch, fd: int, size: tuple[int, int]) -> Iterator[None]:
    with (
        os.fdopen(os.dup(fd), "r") as reader,
        os.fdopen(os.dup(fd), "w", buffering=1) as writer,
        monkeypatch.context() as patched,
    ):
        patched.setattr(sys, "stdin", reader)
        patched.setattr(sys, "stdout", writer)
        patched.setattr(attach_picker, "terminal_size", lambda _: size)
        yield
