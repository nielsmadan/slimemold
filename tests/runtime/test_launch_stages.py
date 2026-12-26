import os
import struct
from pathlib import Path

import pytest

from slimemold.runtime.launch_stages import StagePaths, injected_command, parse_injected
from slimemold.spores import origin_observer as observer

PYTHON = Path("/fixture/runtime/bin/python")
SOURCE = Path("/fixture/wrapper.py")
PATHS = StagePaths(
    *(Path("/fixture") / name for name in ("home", "app", "config", "data", "state"))
)
MESSAGE = 'literal; $(exit 4)\nsecond line -- "quoted"'
ARGS = ("example-fast", "medium", "/fixture/role.md", "--require-origin-ack", "--", MESSAGE)


def command(env: dict[str, str]) -> tuple[str, ...]:
    return injected_command(
        PYTHON, SOURCE, "antigravity", paths=PATHS, env=env, handoff="{}", args=ARGS
    )


@pytest.mark.parametrize(
    ("terminal", "complete"),
    [
        ({"TMUX": "/fixture/tmux,1,0", "TMUX_PANE": "%2"}, True),
        ({"TMUX": "/fixture/tmux,1,0"}, False),
        ({"TMUX": "", "TMUX_PANE": "%2"}, False),
        ({}, False),
    ],
)
def test_the_injected_vector_is_read_by_its_stage_and_by_the_observer(
    terminal: dict[str, str], complete: bool
) -> None:
    argv = command(terminal)
    stage = parse_injected(PYTHON, "antigravity", argv[5:])
    assert stage.account_home == PATHS.account_home
    assert stage.terminal_env == (terminal if complete else {})
    assert (stage.handoff, stage.args) == ("{}", ARGS)
    fields = b"".join(os.fsencode(value) + b"\0" for value in argv)
    block = struct.pack("=i", len(argv)) + b"/fixture/python\0\0" + fields
    launch = ("fleet-antigravity", *ARGS[:3], "--", MESSAGE)
    assert observer.matches_injected_stage(observer.injected_arguments(block), SOURCE, launch)


@pytest.mark.parametrize(
    ("index", "value", "message"),
    [
        (0, "codex", "invalid injected launch stage"),
        (1, "/other/runtime", "invalid injected launch stage"),
        *((index, "relative", "absolute injected launch stage paths") for index in range(4, 9)),
    ],
)
def test_a_changed_stage_is_refused(index: int, value: str, message: str) -> None:
    fields = list(command({})[5:])
    fields[index] = value
    with pytest.raises(ValueError, match=message):
        parse_injected(PYTHON, "antigravity", fields)


def test_a_truncated_stage_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid injected launch stage"):
        parse_injected(PYTHON, "antigravity", command({})[5:12])
