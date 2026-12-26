import os
import shutil
from pathlib import Path

import pytest

from conftest import REAL_TOOLS, assert_uncalled
from slimemold.diagnostics.alerts import Alert, send


def test_a_call_to_a_real_tool_is_refused_and_fails_the_test(refusing_tools: Path) -> None:
    stand_ins = [str(refusing_tools.parent / name) for name in REAL_TOOLS]
    assert [shutil.which(name) for name in REAL_TOOLS] == stand_ins
    with pytest.raises(RuntimeError, match="stagedoor send exited 97"):
        send("room", Alert("key", "text", 1), os.environ)
    with pytest.raises(AssertionError, match="called a tool installed"):
        assert_uncalled(refusing_tools)
    refusing_tools.write_text("")


def test_a_test_without_a_home_of_its_own_gets_an_empty_one(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    assert Path.home().is_relative_to(tmp_path_factory.getbasetemp())
    assert not Path.home().exists()
