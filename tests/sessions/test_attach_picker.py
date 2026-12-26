import errno
import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from fixtures.pty_driver import Driver, Emulator, terminal_on
from slimemold.sessions import attach_picker, terminal
from slimemold.sessions.attach_picker import (
    Item,
    Key,
    Outcome,
    State,
    filtered,
    parse,
    rank,
    render,
    step,
)
from slimemold.sessions.terminal import Row, ToStart

PAGE = 5
STAMP = datetime.fromtimestamp(time.time() - 3700, UTC).isoformat()


def named(*names: str) -> list[Item]:
    return [Item(n, name, f"{name} line") for n, name in enumerate(names)]


def found(query: str, *names: str) -> list[str]:
    return [item.name for item in filtered(query, named(*names))]


def test_each_rank_matches_in_order_and_empty_query_keeps_the_list() -> None:
    names = ("xalderx", "falder", "alder", "alderman", "a-l-d-e-r", "birch")
    assert found("alder", *names) == ["alder", "alderman", "xalderx", "falder", "a-l-d-e-r"]
    assert found("ald", "a-l-d", "xald") == ["xald", "a-l-d"]
    assert found("", *names) == list(names)


def test_ties_keep_the_lists_own_order() -> None:
    assert found("lead", "z-lead", "a-lead", "m-lead") == ["z-lead", "a-lead", "m-lead"]
    assert found("ab", "xa1b", "a1xb", "a-b") == ["xa1b", "a1xb", "a-b"]


def test_matching_ignores_case_on_both_sides() -> None:
    assert found("ALD", "alder", "Birch") == ["alder"]
    assert found("bir", "alder", "BIRCH") == ["BIRCH"]
    assert rank("Alder", "alder") == 0


def test_fuzzy_needs_the_characters_in_order_and_each_used_once() -> None:
    assert found("ldr", "alder", "radar") == ["alder"]
    assert found("aa", "alder", "banana") == ["banana"]


def test_a_query_that_matches_nothing_gives_an_empty_list() -> None:
    assert found("zzz", "alder", "birch") == []
    assert rank("zzz", "alder") is None


def keys(text: str, *, final: bool = True) -> list[Key | str]:
    return parse(text, final=final)[0]


def test_parse_reads_arrows_in_both_encodings_and_control_keys() -> None:
    assert keys("\x1b[A\x1b[B\x1bOA\x1bOB\x0e\x10") == [
        Key.UP,
        Key.DOWN,
        Key.UP,
        Key.DOWN,
        Key.DOWN,
        Key.UP,
    ]
    assert keys("\r\n\x7f\x08\x15\x03") == [
        Key.ENTER,
        Key.ENTER,
        Key.BACKSPACE,
        Key.BACKSPACE,
        Key.CLEAR,
        Key.LEAVE,
    ]
    assert keys("\x1b[5~\x1b[6~\x1b[H\x1b[F\x1b[1~\x1b[4~\x1b[1;5A") == [
        Key.PAGE_UP,
        Key.PAGE_DOWN,
        Key.HOME,
        Key.END,
        Key.HOME,
        Key.END,
        Key.UP,
    ]


def test_parse_types_printable_text_and_drops_the_rest() -> None:
    assert keys("ab é\x00\x07\t\x1b[3~\x1bx\x1b[200~\x1b[\x01z") == [
        "a",
        "b",
        " ",
        "é",
        "z",
    ]


def test_parse_waits_for_an_escape_to_finish_and_then_calls_it_a_key_press() -> None:
    assert parse("a\x1b", final=False) == (["a"], "\x1b")
    assert parse("\x1b[", final=False) == ([], "\x1b[")
    assert parse("\x1b[1;", final=False) == ([], "\x1b[1;")
    assert parse("\x1bO", final=False) == ([], "\x1bO")
    assert parse("\x1b", final=True) == ([Key.LEAVE], "")
    assert parse("\x1b[1;", final=True) == ([], "")
    assert keys("\x1b\x1b") == [Key.LEAVE, Key.LEAVE]
    assert keys("\x1b\x03") == [Key.LEAVE]
    assert keys("\x1b[1\x01a") == ["1", "a"]


def press(state: State, items: Sequence[Item], *sequence: Key | str, page: int = PAGE) -> State:
    for key in sequence:
        state = step(state, key, items, page)
    return state


def test_typing_narrows_and_moves_the_cursor_back_to_the_first_match() -> None:
    items = named("alder", "birch", "cedar", "alpine")
    state = press(State(), items, Key.DOWN, Key.DOWN)
    assert state.cursor == 2
    state = press(state, items, "a", "l")
    assert (state.query, state.cursor, state.top) == ("al", 0, 0)
    assert press(state, items, Key.BACKSPACE).query == "a"
    assert press(state, items, Key.CLEAR).query == ""


def test_the_cursor_stays_inside_the_matches_and_the_window_follows_it() -> None:
    items = named(*(f"s{n}" for n in range(12)))
    state = press(State(), items, Key.UP)
    assert state.cursor == 0
    state = press(state, items, *[Key.DOWN] * 6)
    assert (state.cursor, state.top) == (6, 2)
    state = press(state, items, Key.PAGE_DOWN)
    assert (state.cursor, state.top) == (11, 7)
    state = press(state, items, Key.DOWN)
    assert state.cursor == 11
    assert press(state, items, Key.HOME).top == 0
    assert press(State(), items, Key.END).cursor == 11
    assert press(state, items, Key.PAGE_UP).cursor == 6
    assert press(state, items, Key.UP).top == 7


def test_enter_chooses_only_when_something_matches() -> None:
    items = named("alder", "birch")
    nothing = press(State(), items, "z")
    assert press(nothing, items, Key.ENTER).outcome is Outcome.OPEN
    assert press(State(), items, Key.ENTER).outcome is Outcome.CHOSEN


def test_leaving_ends_the_picker_and_later_keys_change_nothing() -> None:
    items = named("alder", "birch")
    state = press(State(), items, Key.LEAVE)
    assert state.outcome is Outcome.LEFT
    assert press(state, items, "x", Key.ENTER) == state


def test_a_window_that_grows_after_a_resize_pulls_the_list_back_up() -> None:
    state = attach_picker.fit(State(cursor=11, top=8), 12, 8)
    assert (state.cursor, state.top) == (11, 4)
    assert attach_picker.fit(State(cursor=0, top=0), 12, 3).top == 0


def screen_of(state: State, items: Sequence[Item], width: int, height: int) -> list[str]:
    return list(render(state, items, "HEAD", width, height).lines)


def test_render_lays_out_prompt_header_rows_and_footer_for_the_window() -> None:
    items = named(*(f"s{n}" for n in range(8)))
    state = attach_picker.fit(press(State(), items, *[Key.DOWN] * 5, "s"), 8, 4)
    lines = screen_of(state, items, 60, 7)
    assert len(lines) == 7
    assert lines[:2] == ["> s", "  HEAD"]
    assert lines[2].startswith("> s0 line")
    assert lines[5].startswith("  s3 line")
    assert lines[6].startswith("8 of 8, showing 1-4")


def test_render_never_exceeds_the_window_and_degrades_when_it_is_tiny() -> None:
    items = named(*(f"session-{n}" for n in range(30)))
    for width in (1, 2, 5, 20, 80):
        for height in (1, 2, 3, 4, 6, 24):
            screen = render(State(), items, "HEAD", width, height)
            assert len(screen.lines) <= height
            assert all(
                sum(map(attach_picker.cell_width, line)) < max(2, width) for line in screen.lines
            )
            assert screen.column < max(2, width)
    tiny = render(State(cursor=0), items, "HEAD", 30, 3)
    assert [line.rstrip() for line in tiny.lines[:2]] == [">", "> session-0 line"]
    assert tiny.selected == 1
    assert render(State(), items, "HEAD", 30, 1).lines == ("> ",)


def test_render_counts_wide_characters_as_two_columns_and_cuts_between_them() -> None:
    items = [Item(0, "名前", "名前名前名前")]
    screen = render(State(), items, "H", 11, 6)
    assert screen.lines[2].rstrip() == "> 名前名前"
    assert sum(map(attach_picker.cell_width, screen.lines[2])) == 10
    assert render(State(), items, "H", 10, 6).lines[2].rstrip() == "> 名前名"


WIDE_NAMES = ("名前" * 30, "e\u0301" * 60, "plain-" * 20, "名e\u0301名" * 12)


@pytest.mark.parametrize("width", [1, 2, 3, 11, 31, 32, 79, 80, 99, 100, 101, 120])
@pytest.mark.parametrize("height", [1, 2, 3, 4, 7, 24])
def test_a_painted_frame_never_writes_past_the_last_column_or_row(width: int, height: int) -> None:
    items = [Item(n, name, f"{name} {name}") for n, name in enumerate(WIDE_NAMES * 6)]
    for query in ("", "plain", "zzz"):
        state = attach_picker.fit(
            State(query=query, cursor=5, top=3),
            len(filtered(query, items)),
            attach_picker.page_size(height),
        )
        screen = render(state, items, "H" * 300, width, height)
        emulator = Emulator(width, height)
        emulator.feed(attach_picker.paint(screen, height))
        shown = [line.rstrip() for line in screen.lines]
        assert emulator.lines() == [*shown, *[""] * (height - len(shown))]


def test_render_says_when_nothing_matches() -> None:
    items = named("alder")
    lines = screen_of(press(State(), items, "q"), items, 60, 6)
    assert lines[2:5] == ["", "", ""]
    assert lines[5] == "nothing matches (1 sessions)"


def test_usable_needs_two_terminals_and_a_real_term() -> None:
    class Stream:
        def __init__(self, tty: bool) -> None:
            self.tty = tty

        def isatty(self) -> bool:
            return self.tty

    yes, no = Stream(True), Stream(False)
    assert attach_picker.usable({"TERM": "xterm"}, yes, yes)
    assert not attach_picker.usable({"TERM": "xterm"}, no, yes)
    assert not attach_picker.usable({"TERM": "xterm"}, yes, no)
    assert not attach_picker.usable({"TERM": "dumb"}, yes, yes)
    assert not attach_picker.usable({"TERM": ""}, yes, yes)
    assert not attach_picker.usable({}, yes, yes)


def start_pick(
    driven: list[Driver],
    items: Sequence[Item],
    size: tuple[int, int] = (60, 12),
    *,
    head: str = "HEAD",
) -> Driver:
    driver = Driver(lambda fd: attach_picker.pick(items, head, fd, fd, lambda: size), *size)
    driven.append(driver)
    driver.seen("> ")
    return driver


def left_cleanly(driver: Driver) -> bool:
    return driver.restored() and driver.output.decode().endswith(attach_picker.LEAVE_SCREEN)


def test_pick_returns_the_row_chosen_with_the_arrows_and_restores_the_terminal(
    driven: list[Driver],
) -> None:
    items = named("alder", "birch", "cedar")
    driver = start_pick(driven, items)
    assert "\x1b[?1049h" in driver.output.decode()
    driver.send(b"\x1b[B\x1b[B")
    driver.until(lambda: driver.screen.text().count("> cedar") == 1)
    assert driver.screen.reversed_rows() == {4}
    driver.send(b"\x1b[A\r")
    assert driver.finish() == items[1]
    assert left_cleanly(driver)


def test_pick_narrows_while_typing_and_takes_ctrl_n_and_ctrl_p(driven: list[Driver]) -> None:
    items = named("alder", "birch", "alpine", "calder")
    driver = start_pick(driven, items)
    driver.send(b"AL")
    driver.until(lambda: "> AL" in driver.screen.text() and "birch" not in driver.screen.text())
    assert [line.split()[-2] for line in driver.screen.lines()[2:5]] == [
        "alder",
        "alpine",
        "calder",
    ]
    driver.send(b"\x0e\x0e\x10\r")
    assert driver.finish() == items[2]


def test_pick_leaves_with_escape_without_choosing_and_restores_the_terminal(
    driven: list[Driver],
) -> None:
    driver = start_pick(driven, named("alder", "birch"))
    driver.send(b"\x1b")
    assert driver.finish() is None
    assert left_cleanly(driver)


def test_pick_leaves_with_ctrl_c_and_restores_the_terminal(driven: list[Driver]) -> None:
    driver = start_pick(driven, named("alder", "birch"))
    driver.send(b"b\x03")
    assert driver.finish() is None
    assert left_cleanly(driver)


def test_pick_ignores_enter_while_nothing_matches(driven: list[Driver]) -> None:
    items = named("alder", "birch")
    driver = start_pick(driven, items)
    driver.send(b"zz\r")
    driver.seen("nothing matches")
    driver.send(b"\x7f\x7f\x1b[B\r")
    assert driver.finish() == items[1]


def test_pick_restores_the_terminal_and_leaves_the_screen_when_it_fails(
    driven: list[Driver],
) -> None:
    calls = 0

    def size() -> tuple[int, int]:
        nonlocal calls
        calls += 1
        if calls > 2:
            raise RuntimeError("size failed")
        return (60, 12)

    driver = Driver(lambda fd: attach_picker.pick(named("alder"), "HEAD", fd, fd, size))
    driven.append(driver)
    driver.send(b"a")
    with pytest.raises(RuntimeError, match="size failed"):
        driver.finish()
    assert left_cleanly(driver)


def test_pick_leaves_without_a_choice_when_interrupted_and_restores_the_terminal(
    driven: list[Driver],
) -> None:
    def size() -> tuple[int, int]:
        raise KeyboardInterrupt

    driver = Driver(lambda fd: attach_picker.pick(named("alder"), "HEAD", fd, fd, size))
    driven.append(driver)
    assert driver.finish() is None
    assert left_cleanly(driver)


def test_interact_gives_up_on_an_input_that_has_closed() -> None:
    read, write = os.pipe()
    os.close(write)
    sink = os.open(os.devnull, os.O_WRONLY)
    try:
        assert attach_picker.interact(named("alder"), "HEAD", read, sink, lambda: (60, 12)) is None
    finally:
        os.close(read)
        os.close(sink)


def test_pick_ends_quietly_and_restores_the_terminal_when_reading_fails(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = start_pick(driven, named("alder"))
    real_read = os.read

    def read(fd: int, count: int) -> bytes:
        if fd == driver.slave:
            raise OSError(errno.EIO, "hung up")
        return real_read(fd, count)

    monkeypatch.setattr(os, "read", read)
    driver.send(b"a")
    assert driver.finish() is None
    assert left_cleanly(driver)


ENDED_WHILE_PICKING = """
import os, pty, select, signal, sys, termios, threading
from slimemold.sessions import attach_picker

master, slave = pty.openpty()
before = termios.tcgetattr(slave)
sent_signal = getattr(signal, sys.argv[1])
handler = signal.getsignal(sent_signal)
output = bytearray()
done = threading.Event()


def read_and_signal_once_drawn():
    sent = False
    while not done.is_set():
        if select.select([master], [], [], 0.05)[0]:
            output.extend(os.read(master, 4096))
        if b"> " in output and not sent:
            sent = True
            os.kill(os.getpid(), sent_signal)


reader = threading.Thread(target=read_and_signal_once_drawn, daemon=True)
reader.start()
try:
    attach_picker.pick([attach_picker.Item(0, "alder", "alder")], "HEAD", slave, slave, lambda: (60, 12))
except SystemExit as ended:
    code = ended.code
done.set()
reader.join(5)
while select.select([master], [], [], 0.05)[0]:
    output.extend(os.read(master, 4096))
same = lambda attrs: [*attrs[:3], attrs[3] & ~termios.PENDIN, *attrs[4:]]
print(code, same(termios.tcgetattr(slave)) == same(before), signal.getsignal(sent_signal) == handler,
      bytes(output).endswith(attach_picker.LEAVE_SCREEN.encode()))
"""


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_pick_restores_the_terminal_when_the_process_is_told_to_end(name: str) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-c", ENDED_WHILE_PICKING, name],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (done.returncode, done.stdout.split()) == (
        0,
        [str(128 + getattr(signal, name)), "True", "True", "True"],
    ), done.stderr


def test_write_all_keeps_writing_until_every_byte_is_out(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[bytes] = []

    def one_byte(fd: int, data: bytes) -> int:
        written.append(bytes(data[:1]))
        return 1

    monkeypatch.setattr(os, "write", one_byte)
    attach_picker.write_all(3, b"abc")
    assert written == [b"a", b"b", b"c"]


def test_zero_width_marks_take_no_column() -> None:
    assert [attach_picker.cell_width(char) for char in "a\u0301\u200d\ufe0f名"] == [1, 0, 0, 0, 2]


def test_terminal_size_reads_the_window_and_falls_back_when_it_cannot() -> None:
    master, slave = pty.openpty()
    read, write = os.pipe()
    try:
        assert attach_picker.terminal_size(read) == attach_picker.DEFAULT_SIZE
        assert attach_picker.terminal_size(slave) == attach_picker.DEFAULT_SIZE
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 132, 0, 0))
        assert attach_picker.terminal_size(slave) == (132, 40)
    finally:
        for fd in (master, slave, read, write):
            os.close(fd)


def test_pick_gives_up_when_the_terminal_hangs_up() -> None:
    master, slave = pty.openpty()
    result: list[Item | None] = []
    worker = threading.Thread(
        target=lambda: result.append(
            attach_picker.pick(named("alder"), "HEAD", slave, slave, lambda: (60, 12))
        ),
        daemon=True,
    )
    hung_up = False
    try:
        worker.start()
        deadline = time.monotonic() + 5
        seen = b""
        while b"> " not in seen:
            assert time.monotonic() < deadline, "the picker never drew"
            if select.select([master], [], [], 0.05)[0]:
                seen += os.read(master, 4096)
        os.close(master)
        hung_up = True
        worker.join(5)
        assert not worker.is_alive()
        assert result == [None]
    finally:
        if not hung_up:
            os.close(master)
        os.close(slave)


def test_pick_refuses_a_descriptor_that_is_not_a_terminal() -> None:
    read, write = os.pipe()
    try:
        with pytest.raises(OSError, match="cannot be read"):
            attach_picker.pick(named("alder"), "HEAD", read, write)
    finally:
        os.close(read)
        os.close(write)


def test_pick_follows_a_resize_and_scrolls_a_long_list(driven: list[Driver]) -> None:
    items = named(*(f"session-{n:02d}" for n in range(30)))
    box = [(60, 12)]
    driver = Driver(lambda fd: attach_picker.pick(items, "HEAD", fd, fd, lambda: box[0]), 60, 12)
    driven.append(driver)
    driver.seen("30 of 30, showing 1-9")
    driver.send(b"\x1b[6~\x1b[6~")
    driver.seen("showing 11-19")
    assert driver.screen.lines()[2].startswith("  session-10")
    box[0] = (40, 8)
    driver.seen("showing 15-19")
    assert driver.screen.lines()[2].startswith("  session-14")
    driver.send(b"\x1b")
    assert driver.finish() is None


def test_pick_decodes_utf8_split_across_reads(driven: list[Driver]) -> None:
    items = named("naïve", "birch")
    driver = start_pick(driven, items)
    driver.send("ï".encode()[:1])
    time.sleep(0.1)
    driver.send("ï".encode()[1:])
    driver.seen("> ï")
    driver.send(b"\r")
    assert driver.finish() == items[0]


def row(
    name: str,
    state: str = "idle",
    *,
    task: str | None = None,
    tmux: bool = True,
    managed: bool | None = None,
) -> Row:
    return Row(
        name,
        "claude",
        state,
        tmux if state != "not running" else False,
        observed_at=STAMP,
        task=task,
        managed=task is None if managed is None else managed,
    )


def fleet_rows() -> tuple[list[Row], list[Row]]:
    running = [row(f"agent-{n:02d}") for n in range(14)]
    running.insert(3, row("project/task-a", task="project/task-a"))
    running.append(row("desk"))
    stopped = [row(f"idle-{n:02d}", "not running") for n in range(6)]
    return running, stopped


@pytest.fixture
def real_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")


def start_choice(
    driven: list[Driver],
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int] = (110, 30),
) -> Driver:
    running, stopped = fleet_rows()

    def work(fd: int) -> object:
        with terminal_on(monkeypatch, fd, size):
            return terminal.choice([*running, *stopped], None)

    driver = Driver(work, *size)
    driven.append(driver)
    driver.seen("> ")
    return driver


def test_the_picker_lists_only_configured_agents_and_marks_what_would_be_started(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch, real_terminal: None
) -> None:
    driver = start_choice(driven, monkeypatch)
    driver.seen("21 of 21")
    screen = driver.screen.text()
    assert "project/task-a" not in screen
    assert "SESSION" in screen
    assert [line[2:].split()[0] for line in driver.screen.lines()[2:5]] == [
        "agent-00",
        "agent-01",
        "agent-02",
    ]
    driver.send(b"idle")
    driver.until(lambda: "6 of 21" in driver.screen.text())
    assert driver.screen.lines()[2].startswith("> [start]  idle-00")
    assert "not running" in driver.screen.lines()[2]
    driver.send(b"\x1b")
    assert driver.finish() is None


def test_enter_on_a_running_session_returns_that_row(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch, real_terminal: None
) -> None:
    running, _ = fleet_rows()
    driver = start_choice(driven, monkeypatch)
    driver.send(b"desk\r")
    assert driver.finish() == running[-1]
    assert driver.restored()


def test_enter_on_a_session_that_is_not_running_asks_the_usual_question(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch, real_terminal: None
) -> None:
    driver = start_choice(driven, monkeypatch)
    driver.send(b"idle-03\r")
    driver.seen("idle-03 is not running. Start it and attach? [y/N]")
    assert driver.restored()
    assert "SESSION" not in driver.screen.text()
    driver.send(b"y\n")
    assert driver.finish() == ToStart("idle-03")


def test_any_other_answer_to_the_question_starts_nothing(
    driven: list[Driver],
    monkeypatch: pytest.MonkeyPatch,
    real_terminal: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    driver = start_choice(driven, monkeypatch)
    driver.send(b"idle-01\r")
    driver.seen("Start it and attach? [y/N]")
    driver.send(b"\n")
    assert driver.finish() is None
    assert capsys.readouterr().err == "slimemold attach: idle-01 was not started\n"


@pytest.mark.parametrize("leave", [b"\x1b", b"\x03"])
def test_escape_and_ctrl_c_leave_without_asking_or_starting_anything(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch, real_terminal: None, leave: bytes
) -> None:
    driver = start_choice(driven, monkeypatch)
    driver.send(b"idle-02" + leave)
    assert driver.finish() is None
    assert driver.restored()
    assert "Start it" not in driver.output.decode()


def test_a_window_narrower_and_shorter_than_the_list_scrolls_and_never_wraps(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch, real_terminal: None
) -> None:
    driver = start_choice(driven, monkeypatch, (32, 7))
    driver.seen("21 of 21, show")
    assert len(driver.screen.lines()) == 7
    driver.send(b"\x1b[6~")
    driver.seen("showing 2-5")
    driver.send(b"\x1b[F")
    driver.seen("showing 18-21")
    driver.send(b"\x1b[H\r")
    assert driver.finish() == fleet_rows()[0][0]


def test_names_cannot_move_the_cursor_or_change_the_screen(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch, real_terminal: None
) -> None:
    hostile = row("evil\x1b[2J\x1b[1;1Hname\rX\x07")

    def work(fd: int) -> object:
        with terminal_on(monkeypatch, fd, (100, 10)):
            return terminal.choice([row("alder"), hostile], None)

    driver = Driver(work, 100, 10)
    driven.append(driver)
    driver.seen("evil")
    assert "alder" in driver.screen.text()
    assert "evil [2J [1;1Hname X" in driver.screen.text()
    driver.send(b"\x1b")
    assert driver.finish() is None


def test_a_list_without_a_configured_agent_says_so_and_does_not_open_the_picker(
    monkeypatch: pytest.MonkeyPatch, real_terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        attach_picker, "pick", lambda *args: pytest.fail("the picker opened with nothing to pick")
    )
    assert (
        terminal.choice(
            [row("project/task", task="project/task"), row("ad-hoc", managed=False)], None
        )
        is None
    )
    assert capsys.readouterr().err == (
        "slimemold attach: no session to pick from; name one to attach to it\n"
    )


def test_the_numbered_menu_still_lists_unmanaged_sessions_and_takes_their_number(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "4")
    running, _ = fleet_rows()
    assert running[3].task == "project/task-a"
    assert terminal.choice(running, None) == running[3]


def test_an_unmanaged_session_without_a_task_is_in_the_numbered_menu_but_not_the_picker(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = [row("alder"), row("ad-hoc", managed=False)]
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "2")
    assert terminal.choice(listed, None) == listed[1]

    monkeypatch.setenv("TERM", "xterm-256color")

    def work(fd: int) -> object:
        with terminal_on(monkeypatch, fd, (100, 10)):
            return terminal.choice(listed, None)

    driver = Driver(work, 100, 10)
    driven.append(driver)
    driver.seen("1 of 1")
    assert "alder" in driver.screen.text()
    assert "ad-hoc" not in driver.screen.text()
    driver.send(b"\r")
    assert driver.finish() == listed[0]


def test_the_picker_adds_the_conversation_column_when_names_collide(
    driven: list[Driver], monkeypatch: pytest.MonkeyPatch, real_terminal: None
) -> None:
    twins = [replace(row("twin"), session_id="id-first"), replace(row("twin"), session_id="id-two")]

    def work(fd: int) -> object:
        with terminal_on(monkeypatch, fd, (100, 10)):
            return terminal.choice(twins, None)

    driver = Driver(work, 100, 10)
    driven.append(driver)
    driver.seen("2 of 2")
    text = driver.screen.text()
    assert "CONVERSATION" in text and "id-first" in text and "id-two" in text
    driver.send(b"\x1b[B\r")
    assert driver.finish() == twins[1]


@pytest.mark.parametrize("term", ["dumb", ""])
def test_a_dumb_or_unset_term_keeps_the_numbered_menu(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], term: str
) -> None:
    monkeypatch.setenv("TERM", term)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        attach_picker, "pick", lambda *args: pytest.fail("the picker opened on a dumb terminal")
    )
    monkeypatch.setattr("builtins.input", lambda _: "2")
    running, _ = fleet_rows()
    assert terminal.choice(running, None) == running[1]
    assert capsys.readouterr().out.splitlines()[0].split()[0] == "SESSION"


def test_without_a_terminal_on_stdout_the_numbered_menu_still_takes_a_number(
    monkeypatch: pytest.MonkeyPatch, real_terminal: None
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(
        attach_picker, "pick", lambda *args: pytest.fail("the picker opened without a terminal")
    )
    monkeypatch.setattr("builtins.input", lambda _: "1")
    running, _ = fleet_rows()
    assert terminal.choice(running, None) == running[0]
