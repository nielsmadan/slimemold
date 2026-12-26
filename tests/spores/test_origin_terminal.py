import socket
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Never

import pytest

from slimemold.spores import origin_terminal
from slimemold.spores.origin_terminal import Ownership, TerminalWitness, probe
from spores.test_origin_control import Fixture, private_terminal, process_observation

__all__ = ["process_observation"]

pytestmark = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="requires Darwin or Linux process observation"
)


def check(terminal: Fixture, witness: TerminalWitness | None = None) -> Ownership:
    return probe(witness or terminal.witness, terminal.launcher._client, time.monotonic() + 2)


def test_probe_requires_every_saved_identity() -> None:
    with private_terminal() as terminal:
        saved = terminal.witness
        assert check(terminal) == "owned"
        for changed in (
            replace(saved, server_birth_us=saved.server_birth_us + 1),
            replace(saved, pane=replace(saved.pane, pane=b"%99999")),
            replace(saved, native=replace(saved.native, birth_us=saved.native.birth_us + 1)),
            replace(saved, image="/bin/false"),
        ):
            assert check(terminal, changed) == "mismatch"

        terminal.command("rename-session", "-t", terminal.pane, "other-attempt")
        assert check(terminal) == "mismatch"
        terminal.command("rename-session", "-t", terminal.pane, saved.pane.name)

        extra = terminal.command("split-window", "-d", "-P", "-F", "#{pane_id}", "/bin/sleep 10")
        assert check(terminal) == "mismatch"
        terminal.command("kill-pane", "-t", extra.decode("ascii"))

        aside = saved.socket.with_name("aside.sock")
        saved.socket.rename(aside)
        assert check(terminal) == "mismatch"
        with socket.socket(socket.AF_UNIX) as replacement:
            replacement.bind(str(saved.socket))
            assert check(terminal) == "mismatch"
        saved.socket.unlink()
        aside.rename(saved.socket)
        assert check(terminal) == "owned"


def fails(error: type[OSError]) -> Callable[..., Never]:
    def read(*_: object) -> Never:
        raise error("synthetic process read")

    return read


def test_probe_reports_what_it_could_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    with private_terminal() as terminal:
        with monkeypatch.context() as patch:
            patch.setattr(origin_terminal, "read_process", fails(PermissionError))
            assert check(terminal) == "unverified"

        def exit_during_probe(*_: object) -> None:
            patch.setattr(origin_terminal, "read_process", fails(ProcessLookupError))

        with monkeypatch.context() as patch:
            patch.setattr(origin_terminal, "socket_id", exit_during_probe)
            assert check(terminal) == "native-exited"
        assert probe(terminal.witness, terminal.launcher._client, time.monotonic()) == "unverified"

        (terminal.home / "exit-stub").touch()
        terminal.command("send-keys", "-t", terminal.pane, "Enter")
        assert terminal.root.wait(timeout=2) == 0
        assert check(terminal) == "native-exited"
