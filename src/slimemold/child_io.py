import select
import signal
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from types import FrameType


def readable(child: subprocess.Popen[bytes], *streams: socket.socket) -> list[socket.socket]:
    if child.poll() is not None:
        return []
    if sys.platform != "darwin":
        return select.select(list(streams), [], [], 0.25)[0]
    with closing(select.kqueue()) as queue:
        watches = [
            select.kevent(s.fileno(), filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)
            for s in streams
        ]
        watches.append(
            select.kevent(
                child.pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD,
                fflags=select.KQ_NOTE_EXIT,
            )
        )
        try:
            events = queue.control(watches, len(watches), None)
        except ProcessLookupError:
            return []
        ready = {event.ident for event in events if event.filter == select.KQ_FILTER_READ}
        return [s for s in streams if s.fileno() in ready]


@contextmanager
def forward_stop(stop: Callable[[], None]) -> Iterator[None]:
    sent = False

    def forward(signum: int, frame: FrameType | None) -> None:
        nonlocal sent
        if not sent:
            sent = True
            stop()

    handlers = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)
