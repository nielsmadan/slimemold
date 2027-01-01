from pathlib import Path

import pytest

from slimemold.config.sandbox_tools import TOOLS, tool_env, tool_folders, tool_notes

ACCOUNT = Path("/account")


@pytest.mark.parametrize(
    ("tool", "env", "expected"),
    [
        ("cargo", {}, "/account/.cargo/registry"),
        ("cargo", {"CARGO_HOME": "/cargo"}, "/cargo/registry"),
        ("npm", {"npm_config_cache": "/npm"}, "/npm"),
        ("pnpm", {"XDG_DATA_HOME": "/data"}, "/data/pnpm/store"),
        ("pnpm", {"PNPM_HOME": "/pnpm", "XDG_DATA_HOME": "/data"}, "/pnpm/store"),
        ("mise", {"XDG_STATE_HOME": "/state"}, "/state/mise"),
        ("mise", {"MISE_STATE_DIR": "/mise", "XDG_STATE_HOME": "/state"}, "/mise"),
        ("gh", {"XDG_STATE_HOME": ""}, "/account/.local/state/gh"),
        ("uv", {"XDG_CACHE_HOME": "/cache"}, "/cache/uv"),
    ],
)
def test_a_tool_keeps_its_files_where_its_variables_say(
    tool: str, env: dict[str, str], expected: str
) -> None:
    assert tool_folders([tool], ACCOUNT, env)[0] == (tool, Path(expected))


def test_every_tool_has_folders_below_the_account_by_default() -> None:
    folders = tool_folders(TOOLS, ACCOUNT, {})
    assert {tool for tool, _ in folders} == set(TOOLS) - {"browser"}
    assert all(ACCOUNT in path.parents for _, path in folders)


def test_a_relative_folder_in_a_variable_is_refused() -> None:
    with pytest.raises(ValueError, match="CARGO_HOME: expected an absolute path"):
        tool_folders(["cargo"], ACCOUNT, {"CARGO_HOME": "cargo"})


def test_the_browser_gets_no_sandbox_and_a_socket_folder_of_its_own() -> None:
    assert tool_env(["cargo", "browser"], "spore-0123456789abcdef") == {
        "AGENT_BROWSER_ARGS": "--no-sandbox",
        "AGENT_BROWSER_SOCKET_DIR": "/tmp/ab-0123456789ab",  # noqa: S108
    }


def test_the_browser_note_falls_back_to_tmp_when_tmpdir_is_unset() -> None:
    (note,) = tool_notes(["browser"])
    assert "`${TMPDIR:-/tmp}`" in note
