import subprocess
from unittest.mock import Mock

import pytest

from slimemold.adapters.codex.codex_pane import inventory

SOCKET = "/fixture/tmux"


def listed(monkeypatch: pytest.MonkeyPatch, stdout: str) -> None:
    done = subprocess.CompletedProcess(["tmux"], 0, stdout, "")
    monkeypatch.setattr(
        "slimemold.adapters.codex.codex_pane.subprocess.run", Mock(return_value=done)
    )


def test_a_pane_shown_once_per_linked_window_is_one_pane(monkeypatch: pytest.MonkeyPatch) -> None:
    listed(monkeypatch, "%1 100\n%3 300\n%1 100\n")
    assert inventory(SOCKET, {}) == {"%1": 100, "%3": 300}


@pytest.mark.parametrize("stdout", ["%1 100\n%1 200\n", "%1 100\n%1\n", "%1 0\n", "pane 100\n"])
def test_a_pane_listed_with_two_processes_or_a_malformed_row_is_refused(
    monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    listed(monkeypatch, stdout)
    with pytest.raises(ValueError, match="invalid tmux pane inventory"):
        inventory(SOCKET, {})
